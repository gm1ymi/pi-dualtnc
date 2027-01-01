#!/usr/bin/env python3
"""
pi_dualtnc.py - Dual-Port KISS Multiplexer & Half-Duplex PTT Arbiter

Allows Direwolf (1200 bd AX.25) and Modem73 (OFDM/RDM/MFSK) to share one
half-duplex transceiver (Yaesu FT-2600M + Masters Communications DRA-45)
and presents a single standard multi-port KISS TNC over TCP (port 8001) to a
separate JNOS host:
  - KISS Port 0 (0x00) <-> Direwolf (default 127.0.0.1:8101)
  - KISS Port 1 (0x10) <-> Modem73  (default 127.0.0.1:8102)

PTT Arbitration:
  - Listens on 127.0.0.1:4532 as a rigctld-compatible proxy for both modems.
  - Proxies non-PTT Hamlib commands transparently to the real rigctld
    (default 127.0.0.1:4533 driving CM108/CM119A GPIO3 on /dev/dra45-ptt).
  - Enforces strict per-client PTT ownership, half-duplex KISS TX gating
    with turnaround guard time, disconnect failsafe, and software TOT.
"""

import argparse
import asyncio
import logging
import signal
import time
from dataclasses import dataclass, field
from typing import Dict, Optional, Set, Tuple

FEND = 0xC0
FESC = 0xDB
TFEND = 0xDC
TFESC = 0xDD

KISS_DATA = 0x00

LOG = logging.getLogger("pi-dualtnc")


def kiss_encode(port: int, cmd: int, payload: bytes) -> bytes:
    """Encode a KISS frame with standard FEND/FESC escaping."""
    type_byte = ((port & 0x0F) << 4) | (cmd & 0x0F)
    out = bytearray([FEND])
    for b in (type_byte, *payload):
        if b == FEND:
            out.extend((FESC, TFEND))
        elif b == FESC:
            out.extend((FESC, TFESC))
        else:
            out.append(b)
    out.append(FEND)
    return bytes(out)


class KissStreamParser:
    """Incremental KISS frame decoder."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._in_frame = False
        self._escape = False

    def feed(self, data: bytes):
        """Yield (port, cmd, payload) tuples for each complete frame in data."""
        frames = []
        for b in data:
            if b == FEND:
                if self._in_frame and len(self._buf) > 0:
                    type_byte = self._buf[0]
                    port = (type_byte >> 4) & 0x0F
                    cmd = type_byte & 0x0F
                    payload = bytes(self._buf[1:])
                    frames.append((port, cmd, payload))
                self._buf.clear()
                self._in_frame = True
                self._escape = False
                continue

            if not self._in_frame:
                continue

            if self._escape:
                if b == TFEND:
                    self._buf.append(FEND)
                elif b == TFESC:
                    self._buf.append(FESC)
                else:
                    # Malformed escape sequence; preserve literal byte
                    self._buf.append(b)
                self._escape = False
            elif b == FESC:
                self._escape = True
            else:
                self._buf.append(b)
        return frames


def parse_ptt_command(line: str) -> Tuple[str, Optional[int], bool]:
    """
    Identify Hamlib rigctld PTT commands.
    Returns (kind, value, extended):
      ("get_ptt", None, ext)   for `t`, `+t`, `\\get_ptt`, `+\\get_ptt`
      ("set_ptt", 0|1, ext)    for `T <val>`, `+T <val>`, `T <vfo> <val>`, `\\set_ptt ...`
      ("other", None, ext)     for all other rigctld commands
    """
    stripped = line.strip()
    if not stripped:
        return ("other", None, False)

    extended = stripped[0] == "+"
    core = stripped[1:].strip() if stripped[0] in "+;," else stripped
    parts = core.split()
    if not parts:
        return ("other", None, extended)

    cmd = parts[0]
    if cmd in ("t", "\\get_ptt"):
        return ("get_ptt", None, extended)

    if cmd in ("T", "\\set_ptt") and len(parts) >= 2:
        # Handle both "T 1" and VFO-prefixed "T VFOA 1"
        val_tok = parts[-1]
        try:
            val = int(val_tok)
            return ("set_ptt", 1 if val != 0 else 0, extended)
        except ValueError:
            return ("other", None, extended)

    return ("other", None, extended)


class PttArbiter:
    """
    rigctld-compatible PTT proxy enforcing single-client ownership,
    turnaround guard time, disconnect cleanup, and software TOT.
    """

    def __init__(
        self,
        backend_host: str,
        backend_port: int,
        tx_guard_sec: float = 0.30,
        tot_sec: float = 45.0,
    ) -> None:
        self.backend_host = backend_host
        self.backend_port = backend_port
        self.tx_guard_sec = tx_guard_sec
        self.tot_sec = tot_sec

        self._lock = asyncio.Lock()
        self._state_changed = asyncio.Event()
        self._state_changed.set()

        self._owner_id: Optional[int] = None
        self._owner_writer: Optional[asyncio.StreamWriter] = None
        self._owner_reader: Optional[asyncio.StreamReader] = None
        self._last_tx_end: float = 0.0
        self._tot_task: Optional[asyncio.Task] = None
        self._next_client_id = 1
        self._active_clients: Set[asyncio.StreamWriter] = set()

        # Optional pending-TX lease for KISS gating before PTT actually asserts
        self._pending_port: Optional[int] = None
        self._pending_until: float = 0.0

    @property
    def is_ptt_active(self) -> bool:
        return self._owner_id is not None

    def seconds_until_clear(self, for_port: Optional[int] = None) -> float:
        """Return seconds to wait before `for_port` may safely queue a TX frame."""
        now = time.monotonic()
        if self._owner_id is not None:
            return 0.05  # Poll/wait on event while PTT is actively held

        if (
            self._pending_port is not None
            and self._pending_port != for_port
            and now < self._pending_until
        ):
            return max(0.02, self._pending_until - now)

        rem_guard = self.tx_guard_sec - (now - self._last_tx_end)
        if rem_guard > 0:
            return rem_guard
        return 0.0

    def mark_tx_dispatched(self, port: int, lease_sec: float = 0.60) -> None:
        """Reserve brief half-duplex lease while a modem prepares to key PTT."""
        self._pending_port = port
        self._pending_until = time.monotonic() + lease_sec

    async def wait_until_clear(self, for_port: int) -> None:
        """Block until the radio is idle and turnaround guard has elapsed."""
        while True:
            wait_s = self.seconds_until_clear(for_port)
            if wait_s <= 0:
                return
            self._state_changed.clear()
            try:
                await asyncio.wait_for(self._state_changed.wait(), timeout=wait_s)
            except asyncio.TimeoutError:
                pass

    async def _send_backend_ptt(
        self,
        b_reader: asyncio.StreamReader,
        b_writer: asyncio.StreamWriter,
        state: int,
    ) -> bytes:
        b_writer.write(f"T {state}\n".encode("ascii"))
        await b_writer.drain()
        resp = await asyncio.wait_for(b_reader.readline(), timeout=3.0)
        return resp or b"RPRT 0\n"

    async def _tot_watchdog(
        self,
        client_id: int,
        b_reader: asyncio.StreamReader,
        b_writer: asyncio.StreamWriter,
    ) -> None:
        try:
            await asyncio.sleep(self.tot_sec)
            async with self._lock:
                if self._owner_id == client_id:
                    LOG.error(
                        "TOT EXPIRED (%.1fs) for PTT client #%d! Forcing PTT OFF.",
                        self.tot_sec,
                        client_id,
                    )
                    try:
                        await self._send_backend_ptt(b_reader, b_writer, 0)
                    except Exception as exc:
                        LOG.error("Failed to send TOT PTT OFF: %s", exc)
                    self._release_locked()
        except asyncio.CancelledError:
            pass

    def close_all_clients(self) -> None:
        for w in list(self._active_clients):
            try:
                w.close()
            except Exception:
                pass

    def _release_locked(self) -> None:
        self._owner_id = None
        self._owner_reader = None
        self._owner_writer = None
        self._pending_port = None
        self._pending_until = 0.0
        self._last_tx_end = time.monotonic()
        if self._tot_task and not self._tot_task.done():
            self._tot_task.cancel()
        self._tot_task = None
        self._state_changed.set()

    async def acquire_ptt(
        self,
        client_id: int,
        b_reader: asyncio.StreamReader,
        b_writer: asyncio.StreamWriter,
    ) -> bytes:
        while True:
            async with self._lock:
                if self._owner_id is None:
                    now = time.monotonic()
                    guard_rem = self.tx_guard_sec - (now - self._last_tx_end)
                    if guard_rem > 0:
                        pass  # Sleep outside lock
                    else:
                        LOG.info("PTT ON  (client #%d)", client_id)
                        resp = await self._send_backend_ptt(b_reader, b_writer, 1)
                        self._owner_id = client_id
                        self._owner_reader = b_reader
                        self._owner_writer = b_writer
                        self._pending_port = None
                        self._pending_until = 0.0
                        if self.tot_sec > 0:
                            self._tot_task = asyncio.create_task(
                                self._tot_watchdog(client_id, b_reader, b_writer)
                            )
                        self._state_changed.clear()
                        return resp
                elif self._owner_id == client_id:
                    # Idempotent re-key by current owner
                    return b"RPRT 0\n"
                else:
                    guard_rem = 0.05

            if guard_rem > 0 and self._owner_id is None:
                await asyncio.sleep(guard_rem)
            else:
                try:
                    await asyncio.wait_for(self._state_changed.wait(), timeout=0.1)
                except asyncio.TimeoutError:
                    pass

    async def release_ptt(
        self,
        client_id: int,
        b_reader: asyncio.StreamReader,
        b_writer: asyncio.StreamWriter,
        reason: str = "request",
    ) -> bytes:
        async with self._lock:
            if self._owner_id != client_id:
                LOG.debug(
                    "Ignoring PTT OFF from non-owner client #%d (owner=%s)",
                    client_id,
                    self._owner_id,
                )
                return b"RPRT 0\n"

            LOG.info("PTT OFF (client #%d, %s)", client_id, reason)
            try:
                resp = await self._send_backend_ptt(b_reader, b_writer, 0)
            finally:
                self._release_locked()
            return resp

    async def handle_client(
        self, c_reader: asyncio.StreamReader, c_writer: asyncio.StreamWriter
    ) -> None:
        client_id = self._next_client_id
        self._next_client_id += 1
        peer = c_writer.get_extra_info("peername")
        LOG.info("PTT proxy client #%d connected from %s", client_id, peer)
        self._active_clients.add(c_writer)

        try:
            b_reader, b_writer = await asyncio.open_connection(
                self.backend_host, self.backend_port
            )
        except Exception as exc:
            LOG.error(
                "Cannot connect to backend rigctld %s:%d: %s",
                self.backend_host,
                self.backend_port,
                exc,
            )
            c_writer.close()
            await c_writer.wait_closed()
            return

        async def _forward_unknown(raw_line: bytes, extended: bool) -> None:
            """
            Forward non-PTT rigctld commands transparently to real rigctld.
            - Extended commands (`+...`, used heavily by Hamlib 4.5+/4.6+ during
              rig_open) always terminate with a line starting with `RPRT `.
            - Non-extended `\\dump_state` / `\\dump_caps` return multiple lines
              ending with `done` or a brief idle.
            - Other non-extended commands return 1+ lines (e.g., `m` returns 2);
              read first line immediately, then drain any extra lines ready
              within 20 ms.
            """
            b_writer.write(raw_line)
            await b_writer.drain()

            text = raw_line.decode("ascii", errors="ignore").strip()
            LOG.debug("PTT client #%d forward: %r (ext=%s)", client_id, text, extended)
            if extended:
                while True:
                    line = await asyncio.wait_for(b_reader.readline(), timeout=3.0)
                    if not line:
                        break
                    c_writer.write(line)
                    await c_writer.drain()
                    if line.startswith(b"RPRT "):
                        break
                return

            multiline = any(
                text.startswith(pfx) for pfx in ("\\dump_state", "\\dump_caps")
            )
            if multiline:
                while True:
                    try:
                        line = await asyncio.wait_for(b_reader.readline(), timeout=0.15)
                    except asyncio.TimeoutError:
                        break
                    if not line:
                        break
                    c_writer.write(line)
                    await c_writer.drain()
                    if line.startswith(b"done") or line.startswith(b"RPRT "):
                        break
                return

            line = await asyncio.wait_for(b_reader.readline(), timeout=3.0)
            if line:
                c_writer.write(line)
                await c_writer.drain()
                # Drain any immediate 2nd line (e.g. `m` mode+passband) without blocking
                while True:
                    try:
                        extra = await asyncio.wait_for(b_reader.readline(), timeout=0.02)
                    except asyncio.TimeoutError:
                        break
                    if not extra:
                        break
                    c_writer.write(extra)
                    await c_writer.drain()

        try:
            while True:
                raw_line = await c_reader.readline()
                if not raw_line:
                    break

                line_str = raw_line.decode("ascii", errors="ignore")
                kind, val, extended = parse_ptt_command(line_str)

                if kind == "set_ptt":
                    if val == 1:
                        resp = await self.acquire_ptt(client_id, b_reader, b_writer)
                    else:
                        resp = await self.release_ptt(client_id, b_reader, b_writer)
                    if extended:
                        c_writer.write(f"set_ptt: {val}\n".encode("ascii") + resp)
                    else:
                        c_writer.write(resp)
                    await c_writer.drain()
                elif kind == "get_ptt":
                    state = 1 if self.is_ptt_active else 0
                    if extended:
                        c_writer.write(
                            f"get_ptt:\nPTT: {state}\nRPRT 0\n".encode("ascii")
                        )
                    else:
                        c_writer.write(f"{state}\n".encode("ascii"))
                    await c_writer.drain()
                elif line_str.strip() in ("q", "\\quit", "+q", "+\\quit"):
                    break
                else:
                    await _forward_unknown(raw_line, extended)
        except (ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError):
            pass
        except Exception as exc:
            LOG.warning("PTT client #%d error: %s", client_id, exc)
        finally:
            self._active_clients.discard(c_writer)
            # Failsafe: always release PTT if this client died while keyed
            if self._owner_id == client_id:
                try:
                    await self.release_ptt(
                        client_id, b_reader, b_writer, reason="disconnect-failsafe"
                    )
                except Exception as exc:
                    LOG.error("Failsafe PTT release failed: %s", exc)
                    async with self._lock:
                        if self._owner_id == client_id:
                            self._release_locked()
            b_writer.close()
            c_writer.close()
            try:
                await b_writer.wait_closed()
            except Exception:
                pass
            try:
                await c_writer.wait_closed()
            except Exception:
                pass
            LOG.info("PTT proxy client #%d disconnected", client_id)


@dataclass
class ModemBackend:
    port_num: int
    name: str
    host: str
    tcp_port: int
    forward_kiss_params: bool = False
    tx_queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    writer: Optional[asyncio.StreamWriter] = None
    connected: asyncio.Event = field(default_factory=asyncio.Event)


class DualKissMultiplexer:
    """
    Exposes a single multi-port KISS TCP server for JNOS and bridges:
      - KISS Port 0 <-> Direwolf
      - KISS Port 1 <-> Modem73
    Coordinating half-duplex TX gating through PttArbiter.
    """

    def __init__(
        self,
        ptt: PttArbiter,
        backends: Dict[int, ModemBackend],
        tx_lease_sec: float = 0.60,
    ) -> None:
        self.ptt = ptt
        self.backends = backends
        self.tx_lease_sec = tx_lease_sec
        self._jnos_clients: Set[asyncio.StreamWriter] = set()
        self._stop = asyncio.Event()

    async def broadcast_to_jnos(self, port_num: int, cmd: int, payload: bytes) -> None:
        frame = kiss_encode(port_num, cmd, payload)
        dead = []
        for writer in list(self._jnos_clients):
            try:
                writer.write(frame)
                await writer.drain()
            except Exception:
                dead.append(writer)
        for writer in dead:
            self._jnos_clients.discard(writer)

    async def handle_jnos_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peer = writer.get_extra_info("peername")
        LOG.info("JNOS KISS client connected from %s", peer)
        self._jnos_clients.add(writer)
        parser = KissStreamParser()
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                for port, cmd, payload in parser.feed(chunk):
                    backend = self.backends.get(port)
                    if backend is None:
                        LOG.warning(
                            "Dropping KISS frame for unmapped port %d (cmd=%d)",
                            port,
                            cmd,
                        )
                        continue
                    if cmd != KISS_DATA and not backend.forward_kiss_params:
                        LOG.debug(
                            "Ignoring KISS param cmd=%d for %s (port %d)",
                            cmd,
                            backend.name,
                            port,
                        )
                        continue
                    await backend.tx_queue.put((cmd, payload))
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            self._jnos_clients.discard(writer)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            LOG.info("JNOS KISS client disconnected (%s)", peer)

    async def _run_backend_rx(self, backend: ModemBackend) -> None:
        """Maintain persistent TCP KISS connection to a modem backend."""
        while not self._stop.is_set():
            try:
                LOG.info(
                    "Connecting to %s KISS backend at %s:%d...",
                    backend.name,
                    backend.host,
                    backend.tcp_port,
                )
                reader, writer = await asyncio.open_connection(
                    backend.host, backend.tcp_port
                )
                backend.writer = writer
                backend.connected.set()
                LOG.info(
                    "Connected to %s (KISS Port %d)", backend.name, backend.port_num
                )
                parser = KissStreamParser()
                while not self._stop.is_set():
                    chunk = await reader.read(4096)
                    if not chunk:
                        raise ConnectionError("EOF from backend")
                    for _orig_port, cmd, payload in parser.feed(chunk):
                        if cmd == KISS_DATA:
                            LOG.debug(
                                "RX [%s -> JNOS Port %d] %d bytes",
                                backend.name,
                                backend.port_num,
                                len(payload),
                            )
                            await self.broadcast_to_jnos(
                                backend.port_num, KISS_DATA, payload
                            )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                LOG.warning("%s backend disconnected: %s", backend.name, exc)
            finally:
                backend.connected.clear()
                if backend.writer is not None:
                    backend.writer.close()
                    try:
                        await backend.writer.wait_closed()
                    except Exception:
                        pass
                    backend.writer = None

            if not self._stop.is_set():
                await asyncio.sleep(2.0)

    async def _run_backend_tx(self, backend: ModemBackend) -> None:
        """Drain outbound KISS frames for one modem with half-duplex gating."""
        while not self._stop.is_set():
            try:
                cmd, payload = await backend.tx_queue.get()
            except asyncio.CancelledError:
                break

            try:
                await backend.connected.wait()
                if cmd == KISS_DATA:
                    # Wait until the OTHER modem is not transmitting + guard time
                    await self.ptt.wait_until_clear(for_port=backend.port_num)
                    self.ptt.mark_tx_dispatched(
                        backend.port_num, lease_sec=self.tx_lease_sec
                    )
                    LOG.debug(
                        "TX [JNOS Port %d -> %s] %d bytes",
                        backend.port_num,
                        backend.name,
                        len(payload),
                    )
                frame = kiss_encode(0, cmd, payload)
                if backend.writer is not None:
                    backend.writer.write(frame)
                    await backend.writer.drain()
            except Exception as exc:
                LOG.warning("TX send failed for %s: %s", backend.name, exc)
            finally:
                backend.tx_queue.task_done()

    def start_background_tasks(self):
        tasks = []
        for backend in self.backends.values():
            tasks.append(asyncio.create_task(self._run_backend_rx(backend)))
            tasks.append(asyncio.create_task(self._run_backend_tx(backend)))
        return tasks

    def stop(self) -> None:
        self._stop.set()
        for w in list(self._jnos_clients):
            try:
                w.close()
            except Exception:
                pass


async def run_daemon(args: argparse.Namespace) -> None:
    ptt = PttArbiter(
        backend_host=args.rigctld_host,
        backend_port=args.rigctld_port,
        tx_guard_sec=args.tx_guard,
        tot_sec=args.tot,
    )

    backends = {
        0: ModemBackend(
            port_num=0,
            name="direwolf",
            host=args.direwolf_host,
            tcp_port=args.direwolf_port,
            forward_kiss_params=True,
        ),
        1: ModemBackend(
            port_num=1,
            name="modem73",
            host=args.modem73_host,
            tcp_port=args.modem73_port,
            forward_kiss_params=args.forward_m73_params,
        ),
    }

    mux = DualKissMultiplexer(
        ptt=ptt, backends=backends, tx_lease_sec=args.tx_lease
    )

    ptt_server = await asyncio.start_server(
        ptt.handle_client, args.ptt_listen_host, args.ptt_listen_port
    )
    kiss_server = await asyncio.start_server(
        mux.handle_jnos_client, args.kiss_listen_host, args.kiss_listen_port
    )

    LOG.info(
        "PTT arbiter listening on %s:%d -> rigctld %s:%d (guard=%.2fs, TOT=%.0fs)",
        args.ptt_listen_host,
        args.ptt_listen_port,
        args.rigctld_host,
        args.rigctld_port,
        args.tx_guard,
        args.tot,
    )
    LOG.info(
        "Dual-Port KISS server listening on %s:%d (Port 0=%s:%d, Port 1=%s:%d)",
        args.kiss_listen_host,
        args.kiss_listen_port,
        args.direwolf_host,
        args.direwolf_port,
        args.modem73_host,
        args.modem73_port,
    )

    bg_tasks = mux.start_background_tasks()
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    await stop_event.wait()
    LOG.info("Shutting down pi-dualtnc...")
    mux.stop()
    ptt.close_all_clients()
    ptt_server.close()
    kiss_server.close()
    for t in bg_tasks:
        t.cancel()
    await asyncio.gather(*bg_tasks, return_exceptions=True)
    try:
        await asyncio.wait_for(
            asyncio.gather(ptt_server.wait_closed(), kiss_server.wait_closed()),
            timeout=2.0,
        )
    except asyncio.TimeoutError:
        pass


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Dual-Port KISS Multiplexer & Half-Duplex PTT Arbiter"
    )
    p.add_argument("--kiss-listen-host", default="0.0.0.0")
    p.add_argument("--kiss-listen-port", type=int, default=8001)
    p.add_argument("--direwolf-host", default="127.0.0.1")
    p.add_argument("--direwolf-port", type=int, default=8101)
    p.add_argument("--modem73-host", default="127.0.0.1")
    p.add_argument("--modem73-port", type=int, default=8102)
    p.add_argument(
        "--forward-m73-params",
        action="store_true",
        help="Forward KISS parameter frames (TXDELAY/PERSIST) to Modem73",
    )
    p.add_argument("--ptt-listen-host", default="127.0.0.1")
    p.add_argument("--ptt-listen-port", type=int, default=4532)
    p.add_argument("--rigctld-host", default="127.0.0.1")
    p.add_argument("--rigctld-port", type=int, default=4533)
    p.add_argument(
        "--tx-guard",
        type=float,
        default=0.30,
        help="Turnaround guard seconds after PTT release before other modem keys",
    )
    p.add_argument(
        "--tx-lease",
        type=float,
        default=0.60,
        help="Seconds to gate other modem after dispatching a KISS TX frame",
    )
    p.add_argument(
        "--tot",
        type=float,
        default=45.0,
        help="Software TX timeout (seconds) forcing PTT OFF if a modem hangs",
    )
    p.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    return p


def main() -> None:
    args = build_arg_parser().parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    asyncio.run(run_daemon(args))


if __name__ == "__main__":
    main()
