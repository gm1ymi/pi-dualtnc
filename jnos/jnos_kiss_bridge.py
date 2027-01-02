#!/usr/bin/env python3
"""
jnos_kiss_bridge.py - Persistent-PTY TCP-KISS Bridge for a Separate JNOS Host

Unlike `socat`, which exits and recreates `/dev/ttyTNC` (leaving JNOS holding a
dead PTY file descriptor whenever the Raspberry Pi restarts), this daemon:
  1. Creates ONE permanent raw PTY (`/dev/ttyTNC`) at startup and keeps it open.
  2. Automatically reconnects the TCP link to `<pi-ip>:8001` in the background.

Result: Restarting `pi-dualtnc` or rebooting the Raspberry Pi never breaks
JNOS's open `attach asy ttyTNC` port.
"""

import argparse
import asyncio
import grp
import logging
import os
import pty
import signal
import socket
import termios
import tty
from typing import Optional

LOG = logging.getLogger("jnos-kiss-bridge")


def configure_tcp_keepalive(sock: socket.socket) -> None:
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for opt_name, val in (
        ("TCP_KEEPIDLE", 15),
        ("TCP_KEEPINTVL", 5),
        ("TCP_KEEPCNT", 3),
    ):
        opt = getattr(socket, opt_name, None)
        if opt is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, opt, val)
            except OSError:
                pass


def create_persistent_pty(link_path: str, group_name: str, mode: int):
    master_fd, slave_fd = pty.openpty()
    slave_path = os.ttyname(slave_fd)

    # Put slave end into pure raw 8-bit clean binary mode (required for KISS)
    tty.setraw(slave_fd)
    attrs = termios.tcgetattr(slave_fd)
    attrs[3] &= ~(termios.ECHO | termios.ICANON | termios.ISIG | termios.IEXTEN)
    attrs[0] &= ~(termios.IXON | termios.IXOFF | termios.ICRNL | termios.INLCR)
    attrs[1] &= ~termios.OPOST
    termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)

    os.set_blocking(master_fd, False)

    if group_name:
        try:
            gid = grp.getgrnam(group_name).gr_gid
            os.chown(slave_path, -1, gid)
        except (KeyError, OSError) as exc:
            LOG.warning("Could not set group '%s' on %s: %s", group_name, slave_path, exc)

    try:
        os.chmod(slave_path, mode)
    except OSError as exc:
        LOG.warning("Could not chmod %o on %s: %s", mode, slave_path, exc)

    if os.path.lexists(link_path):
        os.unlink(link_path)
    os.symlink(slave_path, link_path)

    LOG.info("Persistent PTY ready: %s -> %s", link_path, slave_path)
    return master_fd, slave_fd, slave_path


class PersistentKissBridge:
    def __init__(
        self,
        host: str,
        port: int,
        link_path: str,
        group_name: str = "dialout",
        mode: int = 0o660,
        reconnect_sec: float = 2.0,
    ) -> None:
        self.host = host
        self.port = port
        self.link_path = link_path
        self.group_name = group_name
        self.mode = mode
        self.reconnect_sec = reconnect_sec

        self.master_fd: Optional[int] = None
        self.slave_fd: Optional[int] = None
        self.slave_path: Optional[str] = None
        self._tcp_writer: Optional[asyncio.StreamWriter] = None
        self._stopped: bool = False
        self._stop: Optional[asyncio.Event] = None

    def _on_pty_readable(self) -> None:
        assert self.master_fd is not None
        try:
            data = os.read(self.master_fd, 4096)
        except BlockingIOError:
            return
        except OSError as exc:
            LOG.warning("PTY read error: %s", exc)
            return

        if not data:
            return

        writer = self._tcp_writer
        if writer is None or writer.is_closing():
            LOG.debug("TCP offline; dropping %d bytes from JNOS PTY", len(data))
            return

        try:
            writer.write(data)
        except Exception as exc:
            LOG.warning("TCP write failed: %s", exc)

    async def _write_pty(self, data: bytes) -> None:
        assert self.master_fd is not None
        view = memoryview(data)
        written = 0
        while written < len(data) and not self._stopped:
            try:
                n = os.write(self.master_fd, view[written:])
                written += n
            except BlockingIOError:
                await asyncio.sleep(0.005)
            except OSError as exc:
                LOG.warning("PTY write error: %s", exc)
                break

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        # Create asyncio.Event inside the active loop (required for Python 3.9)
        self._stop = asyncio.Event()
        if self._stopped:
            self._stop.set()

        self.master_fd, self.slave_fd, self.slave_path = create_persistent_pty(
            self.link_path, self.group_name, self.mode
        )
        loop.add_reader(self.master_fd, self._on_pty_readable)

        try:
            while not self._stopped:
                try:
                    LOG.info("Connecting to Pi TNC at %s:%d...", self.host, self.port)
                    reader, writer = await asyncio.open_connection(self.host, self.port)
                    sock = writer.get_extra_info("socket")
                    if sock is not None:
                        configure_tcp_keepalive(sock)
                    self._tcp_writer = writer
                    LOG.info("Connected to Pi TNC at %s:%d", self.host, self.port)

                    while not self._stopped:
                        chunk = await reader.read(4096)
                        if not chunk:
                            raise ConnectionError("EOF from Pi TNC")
                        await self._write_pty(chunk)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    LOG.warning("Pi TNC link lost (%s); keeping %s open", exc, self.link_path)
                finally:
                    w = self._tcp_writer
                    self._tcp_writer = None
                    if w is not None:
                        w.close()
                        try:
                            await w.wait_closed()
                        except Exception:
                            pass

                if not self._stopped:
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=self.reconnect_sec)
                    except asyncio.TimeoutError:
                        pass
        finally:
            loop.remove_reader(self.master_fd)
            for fd in (self.master_fd, self.slave_fd):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            if os.path.islink(self.link_path):
                try:
                    os.unlink(self.link_path)
                except OSError:
                    pass
            LOG.info("jnos-kiss-bridge stopped.")

    def stop(self) -> None:
        self._stopped = True
        if self._stop is not None:
            self._stop.set()
        if self._tcp_writer is not None:
            try:
                self._tcp_writer.close()
            except Exception:
                pass


def main() -> None:
    p = argparse.ArgumentParser(
        description="Persistent-PTY TCP-KISS bridge for JNOS"
    )
    p.add_argument("--host", required=True, help="Raspberry Pi IP or hostname")
    p.add_argument("--port", type=int, default=8001, help="Pi TCP-KISS port (default: 8001)")
    p.add_argument("--link", default="/dev/ttyTNC", help="PTY symlink path (default: /dev/ttyTNC)")
    p.add_argument("--group", default="dialout", help="PTY group owner (default: dialout)")
    p.add_argument("--reconnect", type=float, default=2.0, help="Reconnect delay seconds")
    p.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = p.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    async def _runner() -> None:
        bridge = PersistentKissBridge(
            host=args.host,
            port=args.port,
            link_path=args.link,
            group_name=args.group,
            reconnect_sec=args.reconnect,
        )
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, bridge.stop)
            except NotImplementedError:
                pass
        await bridge.run()

    asyncio.run(_runner())


if __name__ == "__main__":
    main()
