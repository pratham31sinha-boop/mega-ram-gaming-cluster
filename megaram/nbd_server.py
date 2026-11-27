"""Standard Linux NBD (Network Block Device) Newstyle TCP server backed by MemoryCoordinator.

Allows `nbd-client` on Linux (with `nbd` kernel module) to mount the distributed
remote memory pool as `/dev/nbd0` for network-backed swap or block storage,
while also enabling rootless protocol-level verification.
"""

from __future__ import annotations

import logging
import socket
import socketserver
import struct
import threading
from typing import Optional

from .coordinator import MemoryCoordinator
from .protocol import ProtocolError, recv_exact

LOGGER = logging.getLogger("megaram.nbd")

NBD_MAGIC = 0x4E42444D41474943  # "NBDMAGIC"
NBD_IHAVEOPT = 0x49484156454F5054  # "IHAVEOPT"
NBD_REP_MAGIC = 0x0003E889045565A9
NBD_REQUEST_MAGIC = 0x25609513
NBD_SIMPLE_REPLY_MAGIC = 0x67446698

NBD_FLAG_FIXED_NEWSTYLE = 1 << 0
NBD_FLAG_NO_ZEROES = 1 << 1

NBD_FLAG_HAS_FLAGS = 1 << 0
NBD_FLAG_SEND_FLUSH = 1 << 2
NBD_FLAG_SEND_TRIM = 1 << 5

NBD_OPT_EXPORT_NAME = 1
NBD_OPT_ABORT = 2
NBD_OPT_LIST = 3
NBD_OPT_INFO = 6
NBD_OPT_GO = 7

NBD_REP_ACK = 1
NBD_REP_SERVER = 2
NBD_REP_INFO = 3
NBD_REP_ERR_UNSUP = (1 << 31) + 1
NBD_REP_ERR_INVALID = (1 << 31) + 3
NBD_REP_ERR_UNKNOWN = (1 << 31) + 6

NBD_INFO_EXPORT = 0
NBD_INFO_BLOCK_SIZE = 3

NBD_CMD_READ = 0
NBD_CMD_WRITE = 1
NBD_CMD_DISC = 2
NBD_CMD_FLUSH = 3
NBD_CMD_TRIM = 4

EIO = 5
EINVAL = 22
ENOSPC = 28


class _NBDTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


class DistributedNBDServer:
    """Exposes MemoryCoordinator distributed pages as a standard NBD block export."""

    def __init__(
        self,
        coordinator: MemoryCoordinator,
        listen_host: str = "127.0.0.1",
        listen_port: int = 10809,
        export_name: str = "megaram0",
        export_size_bytes: int = 1024 * 1024 * 1024,
        page_size: int = 65536,
    ) -> None:
        self.coordinator = coordinator
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.export_name = export_name
        self.export_size_bytes = export_size_bytes
        self.page_size = page_size
        self._allocated_lock = threading.RLock()
        self._allocated_pages: set[int] = set()
        self._server: Optional[_NBDTCPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def bound_port(self) -> int:
        if self._server is not None:
            return int(self._server.server_address[1])
        return self.listen_port

    def start(self) -> None:
        srv_ref = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                try:
                    self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                srv_ref._handle_client(self.request)

        self._server = _NBDTCPServer((self.listen_host, self.listen_port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, name="megaram-nbd", daemon=True)
        self._thread.start()
        LOGGER.info(
            "NBD server listening on %s:%d (export=%s, size=%d MiB, page_size=%d)",
            self.listen_host,
            self.bound_port,
            self.export_name,
            self.export_size_bytes // (1024 * 1024),
            self.page_size,
        )

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        LOGGER.info("NBD server stopped.")

    def _send_opt_reply(self, sock: socket.socket, opt: int, rep_type: int, data: bytes = b"") -> None:
        hdr = struct.pack("!QIII", NBD_REP_MAGIC, opt, rep_type, len(data))
        sock.sendall(hdr + data)

    def _handle_client(self, sock: socket.socket) -> None:
        try:
            hs_flags = NBD_FLAG_FIXED_NEWSTYLE | NBD_FLAG_NO_ZEROES
            sock.sendall(struct.pack("!QQH", NBD_MAGIC, NBD_IHAVEOPT, hs_flags))
            client_flags = struct.unpack("!I", recv_exact(sock, 4))[0]
            no_zeroes = bool(client_flags & NBD_FLAG_NO_ZEROES)
            tx_flags = NBD_FLAG_HAS_FLAGS | NBD_FLAG_SEND_FLUSH | NBD_FLAG_SEND_TRIM

            # Option negotiation loop
            while True:
                magic, opt, length = struct.unpack("!QII", recv_exact(sock, 16))
                if magic != NBD_IHAVEOPT:
                    return
                opt_data = recv_exact(sock, length) if length else b""

                if opt == NBD_OPT_EXPORT_NAME:
                    name = opt_data.decode("utf-8", errors="replace")
                    if name and name != self.export_name:
                        return
                    sock.sendall(struct.pack("!QH", self.export_size_bytes, tx_flags))
                    if not no_zeroes:
                        sock.sendall(b"\x00" * 124)
                    break

                if opt in (NBD_OPT_GO, NBD_OPT_INFO):
                    if len(opt_data) < 4:
                        self._send_opt_reply(sock, opt, NBD_REP_ERR_INVALID)
                        continue
                    name_len = struct.unpack_from("!I", opt_data, 0)[0]
                    name = opt_data[4 : 4 + name_len].decode("utf-8", errors="replace")
                    if name and name != self.export_name:
                        self._send_opt_reply(sock, opt, NBD_REP_ERR_UNKNOWN, b"unknown export")
                        continue
                    self._send_opt_reply(
                        sock,
                        opt,
                        NBD_REP_INFO,
                        struct.pack("!HQH", NBD_INFO_EXPORT, self.export_size_bytes, tx_flags),
                    )
                    self._send_opt_reply(
                        sock,
                        opt,
                        NBD_REP_INFO,
                        struct.pack("!HIII", NBD_INFO_BLOCK_SIZE, 4096, self.page_size, 4 * 1024 * 1024),
                    )
                    self._send_opt_reply(sock, opt, NBD_REP_ACK)
                    if opt == NBD_OPT_GO:
                        break
                    continue

                if opt == NBD_OPT_LIST:
                    name_b = self.export_name.encode("utf-8")
                    self._send_opt_reply(sock, opt, NBD_REP_SERVER, struct.pack("!I", len(name_b)) + name_b)
                    self._send_opt_reply(sock, opt, NBD_REP_ACK)
                    continue

                if opt == NBD_OPT_ABORT:
                    self._send_opt_reply(sock, opt, NBD_REP_ACK)
                    return

                self._send_opt_reply(sock, opt, NBD_REP_ERR_UNSUP)

            # Transmission phase
            while True:
                req_hdr = recv_exact(sock, 28)
                magic, _flags, cmd_type, handle, offset, length = struct.unpack("!IHHQQI", req_hdr)
                if magic != NBD_REQUEST_MAGIC:
                    return
                if cmd_type == NBD_CMD_DISC:
                    return
                if cmd_type == NBD_CMD_FLUSH:
                    sock.sendall(struct.pack("!IIQ", NBD_SIMPLE_REPLY_MAGIC, 0, handle))
                    continue
                if offset + length > self.export_size_bytes:
                    if cmd_type == NBD_CMD_WRITE and length:
                        recv_exact(sock, length)
                    sock.sendall(struct.pack("!IIQ", NBD_SIMPLE_REPLY_MAGIC, EINVAL, handle))
                    continue

                if cmd_type == NBD_CMD_READ:
                    try:
                        data = self._read_range(offset, length)
                        sock.sendall(struct.pack("!IIQ", NBD_SIMPLE_REPLY_MAGIC, 0, handle) + data)
                    except Exception as exc:
                        LOGGER.warning("NBD READ error at off=%d len=%d: %s", offset, length, exc)
                        sock.sendall(struct.pack("!IIQ", NBD_SIMPLE_REPLY_MAGIC, EIO, handle) + (b"\x00" * length))
                elif cmd_type == NBD_CMD_WRITE:
                    payload = recv_exact(sock, length)
                    try:
                        self._write_range(offset, payload)
                        sock.sendall(struct.pack("!IIQ", NBD_SIMPLE_REPLY_MAGIC, 0, handle))
                    except MemoryError:
                        sock.sendall(struct.pack("!IIQ", NBD_SIMPLE_REPLY_MAGIC, ENOSPC, handle))
                    except Exception as exc:
                        LOGGER.warning("NBD WRITE error at off=%d len=%d: %s", offset, length, exc)
                        sock.sendall(struct.pack("!IIQ", NBD_SIMPLE_REPLY_MAGIC, EIO, handle))
                elif cmd_type == NBD_CMD_TRIM:
                    self._trim_range(offset, length)
                    sock.sendall(struct.pack("!IIQ", NBD_SIMPLE_REPLY_MAGIC, 0, handle))
                else:
                    sock.sendall(struct.pack("!IIQ", NBD_SIMPLE_REPLY_MAGIC, EINVAL, handle))
        except (ProtocolError, OSError):
            return

    def _get_page_or_zero(self, page_idx: int) -> bytes:
        with self._allocated_lock:
            present = page_idx in self._allocated_pages
        if not present:
            return b"\x00" * self.page_size
        return self.coordinator.get_page(page_idx)

    def _read_range(self, offset: int, length: int) -> bytes:
        out = bytearray()
        pos = offset
        rem = length
        while rem > 0:
            page_idx = pos // self.page_size
            in_page = pos % self.page_size
            take = min(rem, self.page_size - in_page)
            page_bytes = self._get_page_or_zero(page_idx)
            out.extend(page_bytes[in_page : in_page + take])
            pos += take
            rem -= take
        return bytes(out)

    def _write_range(self, offset: int, data: bytes) -> None:
        pos = offset
        cursor = 0
        rem = len(data)
        while rem > 0:
            page_idx = pos // self.page_size
            in_page = pos % self.page_size
            take = min(rem, self.page_size - in_page)
            if take == self.page_size and in_page == 0:
                page_buf = data[cursor : cursor + take]
            else:
                existing = bytearray(self._get_page_or_zero(page_idx))
                existing[in_page : in_page + take] = data[cursor : cursor + take]
                page_buf = bytes(existing)
            self.coordinator.put_page(page_idx, page_buf)
            with self._allocated_lock:
                self._allocated_pages.add(page_idx)
            pos += take
            cursor += take
            rem -= take

    def _trim_range(self, offset: int, length: int) -> None:
        start_page = (offset + self.page_size - 1) // self.page_size
        end_page = (offset + length) // self.page_size
        for page_idx in range(start_page, end_page):
            with self._allocated_lock:
                if page_idx not in self._allocated_pages:
                    continue
                self._allocated_pages.discard(page_idx)
            self.coordinator.delete_page(page_idx)
