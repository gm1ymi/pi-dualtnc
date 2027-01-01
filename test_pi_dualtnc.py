#!/usr/bin/env python3
"""Integration & unit tests for pi_dualtnc.py."""

import asyncio
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "jnos"))
from jnos_kiss_bridge import PersistentKissBridge

from pi_dualtnc import (
    DualKissMultiplexer,
    KISS_DATA,
    KissStreamParser,
    ModemBackend,
    PttArbiter,
    kiss_encode,
    parse_ptt_command,
)


class MockRigctld:
    """Minimal mock of Hamlib rigctld recording PTT state transitions."""

    def __init__(self) -> None:
        self.ptt = 0
        self.events = []
        self.server = None
        self.port = 0

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    async def _handle(self, reader, writer):
        try:
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                line = raw.decode("ascii").strip()
                if line.startswith("T "):
                    val = int(line.split()[-1])
                    self.ptt = val
                    self.events.append((time.monotonic(), val))
                    writer.write(b"RPRT 0\n")
                elif line == "t":
                    writer.write(f"{self.ptt}\n".encode("ascii"))
                elif line == "\\dump_state":
                    writer.write(b"1\n1\n0\ndone\n")
                elif line == "+\\get_powerstat":
                    writer.write(b"get_powerstat:\nPower Status: 1\nRPRT 0\n")
                elif line == "+\\chk_vfo":
                    writer.write(b"chk_vfo:\nCHKVFO 0\nRPRT 0\n")
                elif line == "f":
                    writer.write(b"145050000\n")
                else:
                    writer.write(b"RPRT 0\n")
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()


class MockKissServer:
    """Mock Direwolf / Modem73 KISS TCP server."""

    def __init__(self) -> None:
        self.rx_frames = []
        self.rx_event = asyncio.Event()
        self.clients = set()
        self.server = None
        self.port = 0

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for w in list(self.clients):
            w.close()
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    async def send_rx_frame(self, payload: bytes) -> None:
        frame = kiss_encode(0, KISS_DATA, payload)
        for w in list(self.clients):
            w.write(frame)
            await w.drain()

    async def _handle(self, reader, writer):
        self.clients.add(writer)
        parser = KissStreamParser()
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                for frame in parser.feed(data):
                    self.rx_frames.append((time.monotonic(), frame))
                    self.rx_event.set()
        finally:
            self.clients.discard(writer)
            writer.close()
            await writer.wait_closed()


class TestUnitHelpers(unittest.TestCase):
    def test_kiss_roundtrip_with_escapes(self):
        payload = bytes([0x01, 0xC0, 0xDB, 0xDC, 0xDD, 0x42])
        encoded = kiss_encode(1, KISS_DATA, payload)
        parser = KissStreamParser()
        # Feed byte-by-byte to test incremental streaming
        frames = []
        for b in encoded:
            frames.extend(parser.feed(bytes([b])))
        self.assertEqual(frames, [(1, KISS_DATA, payload)])

    def test_parse_ptt_command(self):
        self.assertEqual(parse_ptt_command("T 1\n"), ("set_ptt", 1, False))
        self.assertEqual(parse_ptt_command("T 0\n"), ("set_ptt", 0, False))
        self.assertEqual(parse_ptt_command("T VFOA 1\n"), ("set_ptt", 1, False))
        self.assertEqual(parse_ptt_command("\\set_ptt 1\n"), ("set_ptt", 1, False))
        self.assertEqual(parse_ptt_command("+T 0\n"), ("set_ptt", 0, True))
        self.assertEqual(parse_ptt_command("t\n"), ("get_ptt", None, False))
        self.assertEqual(parse_ptt_command("+t\n"), ("get_ptt", None, True))
        self.assertEqual(parse_ptt_command("\\dump_state\n"), ("other", None, False))
        self.assertEqual(parse_ptt_command("+\\get_powerstat\n"), ("other", None, True))


class TestAsyncArbiterAndMux(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.rig = MockRigctld()
        await self.rig.start()

        self.dw = MockKissServer()
        self.m73 = MockKissServer()
        await self.dw.start()
        await self.m73.start()

        self.ptt = PttArbiter(
            "127.0.0.1", self.rig.port, tx_guard_sec=0.15, tot_sec=0.50
        )
        self.ptt_srv = await asyncio.start_server(
            self.ptt.handle_client, "127.0.0.1", 0
        )
        self.ptt_port = self.ptt_srv.sockets[0].getsockname()[1]

        self.backends = {
            0: ModemBackend(0, "direwolf", "127.0.0.1", self.dw.port, True),
            1: ModemBackend(1, "modem73", "127.0.0.1", self.m73.port, False),
        }
        self.mux = DualKissMultiplexer(self.ptt, self.backends, tx_lease_sec=0.20)
        self.kiss_srv = await asyncio.start_server(
            self.mux.handle_jnos_client, "127.0.0.1", 0
        )
        self.kiss_port = self.kiss_srv.sockets[0].getsockname()[1]
        self.bg_tasks = self.mux.start_background_tasks()

        await asyncio.wait_for(self.backends[0].connected.wait(), timeout=2.0)
        await asyncio.wait_for(self.backends[1].connected.wait(), timeout=2.0)

    async def asyncTearDown(self):
        self.mux.stop()
        self.ptt_srv.close()
        self.kiss_srv.close()
        for t in self.bg_tasks:
            t.cancel()
        await asyncio.gather(*self.bg_tasks, return_exceptions=True)
        await self.ptt_srv.wait_closed()
        await self.kiss_srv.wait_closed()
        await self.dw.stop()
        await self.m73.stop()
        await self.rig.stop()

    async def test_ptt_passthrough_and_ownership(self):
        r1, w1 = await asyncio.open_connection("127.0.0.1", self.ptt_port)
        r2, w2 = await asyncio.open_connection("127.0.0.1", self.ptt_port)

        # Passthrough non-PTT query (`f` and `\dump_state`)
        w1.write(b"f\n")
        await w1.drain()
        self.assertEqual(await r1.readline(), b"145050000\n")

        w1.write(b"\\dump_state\n")
        await w1.drain()
        lines = []
        while True:
            ln = await r1.readline()
            lines.append(ln)
            if ln.startswith(b"done"):
                break
        self.assertEqual(lines, [b"1\n", b"1\n", b"0\n", b"done\n"])

        # Hamlib 4.6.2 multi-line '+' extended commands must stream all lines to RPRT
        for cmd, expected in (
            (b"+\\get_powerstat\n", [b"get_powerstat:\n", b"Power Status: 1\n", b"RPRT 0\n"]),
            (b"+\\chk_vfo\n", [b"chk_vfo:\n", b"CHKVFO 0\n", b"RPRT 0\n"]),
            (b"+t\n", [b"get_ptt:\n", b"PTT: 0\n", b"RPRT 0\n"]),
        ):
            w1.write(cmd)
            await w1.drain()
            got_lines = []
            while True:
                ln = await asyncio.wait_for(r1.readline(), timeout=1.0)
                got_lines.append(ln)
                if ln.startswith(b"RPRT "):
                    break
            self.assertEqual(got_lines, expected)

        # Client 1 keys PTT
        w1.write(b"T 1\n")
        await w1.drain()
        self.assertEqual(await r1.readline(), b"RPRT 0\n")
        self.assertEqual(self.rig.ptt, 1)

        # Client 2 tries to unkey Client 1 -> MUST BE IGNORED
        w2.write(b"T 0\n")
        await w2.drain()
        self.assertEqual(await r2.readline(), b"RPRT 0\n")
        self.assertEqual(self.rig.ptt, 1)

        # Client 2 requests PTT -> must block until Client 1 releases + guard
        w2.write(b"T 1\n")
        await w2.drain()
        c2_key_task = asyncio.create_task(r2.readline())
        await asyncio.sleep(0.05)
        self.assertFalse(c2_key_task.done())

        t_release = time.monotonic()
        w1.write(b"T 0\n")
        await w1.drain()
        self.assertEqual(await r1.readline(), b"RPRT 0\n")

        resp2 = await asyncio.wait_for(c2_key_task, timeout=1.0)
        elapsed = time.monotonic() - t_release
        self.assertEqual(resp2, b"RPRT 0\n")
        self.assertGreaterEqual(elapsed, 0.13)
        self.assertEqual(self.rig.ptt, 1)

        # Disconnect Client 2 abruptly -> failsafe must unkey PTT
        w2.close()
        await w2.wait_closed()
        await asyncio.sleep(0.05)
        self.assertEqual(self.rig.ptt, 0)

        w1.close()
        await w1.wait_closed()

    async def test_tot_forces_ptt_off(self):
        r1, w1 = await asyncio.open_connection("127.0.0.1", self.ptt_port)
        w1.write(b"T 1\n")
        await w1.drain()
        self.assertEqual(await r1.readline(), b"RPRT 0\n")
        self.assertEqual(self.rig.ptt, 1)

        # Wait past tot_sec (0.50s)
        await asyncio.sleep(0.65)
        self.assertEqual(self.rig.ptt, 0)
        self.assertFalse(self.ptt.is_ptt_active)

        w1.close()
        await w1.wait_closed()

    async def test_dual_port_kiss_routing_and_tx_gating(self):
        jr, jw = await asyncio.open_connection("127.0.0.1", self.kiss_port)
        pr1, pw1 = await asyncio.open_connection("127.0.0.1", self.ptt_port)

        # 1. RX from Direwolf -> arrives at JNOS tagged Port 0
        await self.dw.send_rx_frame(b"AX25-1200-RX")
        # 2. RX from Modem73  -> arrives at JNOS tagged Port 1
        await self.m73.send_rx_frame(b"MODEM73-RX")

        parser = KissStreamParser()
        got = []
        deadline = time.monotonic() + 2.0
        while len(got) < 2 and time.monotonic() < deadline:
            chunk = await asyncio.wait_for(jr.read(4096), timeout=1.0)
            got.extend(parser.feed(chunk))
        self.assertIn((0, KISS_DATA, b"AX25-1200-RX"), got)
        self.assertIn((1, KISS_DATA, b"MODEM73-RX"), got)

        # 3. KISS param frames: forwarded to Direwolf, dropped for Modem73
        jw.write(kiss_encode(0, 0x01, bytes([30])))  # TXDELAY to Port 0
        jw.write(kiss_encode(1, 0x01, bytes([30])))  # TXDELAY to Port 1
        await jw.drain()
        await asyncio.sleep(0.08)
        self.assertEqual(len(self.dw.rx_frames), 1)
        self.assertEqual(self.dw.rx_frames[0][1], (0, 0x01, bytes([30])))
        self.assertEqual(len(self.m73.rx_frames), 0)

        # 4. Half-duplex TX gating: key PTT on behalf of Direwolf, then send
        #    a Port 1 (Modem73) frame from JNOS -> MUST wait until PTT drops + guard
        pw1.write(b"T 1\n")
        await pw1.drain()
        await pr1.readline()

        jw.write(kiss_encode(1, KISS_DATA, b"HELLO-M73"))
        await jw.drain()
        await asyncio.sleep(0.10)
        self.assertEqual(len(self.m73.rx_frames), 0)

        # Release PTT -> Modem73 receives the frame after guard interval
        t_off = time.monotonic()
        pw1.write(b"T 0\n")
        await pw1.drain()
        await pr1.readline()

        await asyncio.wait_for(self.m73.rx_event.wait(), timeout=1.5)
        t_m73, frame_m73 = self.m73.rx_frames[0]
        self.assertEqual(frame_m73, (0, KISS_DATA, b"HELLO-M73"))
        self.assertGreaterEqual(t_m73 - t_off, 0.13)

        pw1.close()
        await pw1.wait_closed()
        jw.close()
        await jw.wait_closed()


class TestPersistentKissBridge(unittest.IsolatedAsyncioTestCase):
    async def test_pty_survives_pi_server_restart(self):
        received = []
        connected_ev = asyncio.Event()
        clients = []

        async def _echo_handler(reader, writer):
            clients.append(writer)
            connected_ev.set()
            try:
                while True:
                    data = await reader.read(4096)
                    if not data:
                        break
                    received.append(data)
                    writer.write(data)
                    await writer.drain()
            finally:
                writer.close()

        srv = await asyncio.start_server(_echo_handler, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]

        with tempfile.TemporaryDirectory() as tmp:
            link_path = os.path.join(tmp, "ttyTNC")
            bridge = PersistentKissBridge(
                host="127.0.0.1",
                port=port,
                link_path=link_path,
                group_name="",
                reconnect_sec=0.1,
            )
            task = asyncio.create_task(bridge.run())
            await asyncio.wait_for(connected_ev.wait(), timeout=2.0)

            # Open the PTY once (simulating JNOS holding open the fd permanently)
            jnos_fd = os.open(link_path, os.O_RDWR | os.O_NONBLOCK)
            try:
                # 1. Roundtrip before Pi restart
                frame1 = kiss_encode(1, KISS_DATA, b"BEFORE-RESTART")
                os.write(jnos_fd, frame1)
                await asyncio.sleep(0.1)
                self.assertEqual(os.read(jnos_fd, 4096), frame1)

                # 2. Simulate Pi dropping TCP connection (e.g. pi-dualtnc restart)
                connected_ev.clear()
                for w in list(clients):
                    w.close()
                    await w.wait_closed()
                clients.clear()

                # Wait for PersistentKissBridge to reconnect automatically
                await asyncio.wait_for(connected_ev.wait(), timeout=2.0)

                # 3. Roundtrip AFTER Pi restart using the EXACT SAME jnos_fd!
                frame2 = kiss_encode(1, KISS_DATA, b"AFTER-RESTART")
                os.write(jnos_fd, frame2)
                await asyncio.sleep(0.1)
                self.assertEqual(os.read(jnos_fd, 4096), frame2)
            finally:
                os.close(jnos_fd)
                bridge.stop()
                await asyncio.wait_for(task, timeout=2.0)
                for w in list(clients):
                    w.close()
                srv.close()
                await srv.wait_closed()


if __name__ == "__main__":
    unittest.main(verbosity=2)
