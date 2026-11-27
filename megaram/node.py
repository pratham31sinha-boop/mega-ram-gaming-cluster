"""Remote Memory Node daemon for MEGA RAM GAMING CLUSTER.

Exposes a capacity-bounded RAM (or tmpfs-backed) slab store over TCP,
registers with the central MemoryCoordinator, sends periodic heartbeats,
and supports graceful draining before disconnection.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import socketserver
import struct
import threading
import time
from typing import Any, Optional

from .protocol import (
    OpCode,
    ProtocolError,
    decode_frame,
    decode_json,
    encode_frame,
    encode_json,
    pack_page_id,
    unpack_page_id,
    unpack_put_page,
)

LOGGER = logging.getLogger("megaram.node")


class SlabMemoryStore:
    """Capacity-bounded page store backed by process RAM slabs or a tmpfs file."""

    def __init__(self, capacity_bytes: int, backing: str = "ram", tmpfs_dir: Optional[str] = None) -> None:
        if capacity_bytes <= 0:
            raise ValueError("capacity_bytes must be > 0")
        self.capacity_bytes = capacity_bytes
        self.backing = backing
        self.tmpfs_dir = tmpfs_dir
        self._lock = threading.RLock()
        self._pages: dict[int, bytes] = {}
        self._slab_index: dict[int, tuple[int, int]] = {}
        self._used_bytes = 0
        self._next_file_off = 0
        self._tmp_fd: Optional[int] = None
        if backing == "tmpfs":
            base_dir = tmpfs_dir or "/dev/shm"
            os.makedirs(base_dir, exist_ok=True)
            path = os.path.join(base_dir, f"megaram_node_{os.getpid()}_{id(self)}.slab")
            self._tmp_fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
            os.unlink(path)

    def put(self, page_id: int, data: bytes) -> tuple[bool, str]:
        with self._lock:
            if self._tmp_fd is not None:
                existing = self._slab_index.get(page_id)
                old_len = existing[1] if existing is not None else 0
                delta = len(data) - old_len
                if self._used_bytes + delta > self.capacity_bytes:
                    return False, f"node_capacity_exceeded: used={self._used_bytes} delta={delta} cap={self.capacity_bytes}"
                if existing is not None and len(data) <= existing[1]:
                    off = existing[0]
                else:
                    off = self._next_file_off
                    self._next_file_off += len(data)
                os.pwrite(self._tmp_fd, data, off)
                self._slab_index[page_id] = (off, len(data))
                self._used_bytes += delta
                return True, "ok"

            existing_bytes = self._pages.get(page_id)
            delta = len(data) - (len(existing_bytes) if existing_bytes is not None else 0)
            if self._used_bytes + delta > self.capacity_bytes:
                return False, f"node_capacity_exceeded: used={self._used_bytes} delta={delta} cap={self.capacity_bytes}"
            self._pages[page_id] = bytes(data)
            self._used_bytes += delta
            return True, "ok"

    def get(self, page_id: int) -> Optional[bytes]:
        with self._lock:
            if self._tmp_fd is not None:
                entry = self._slab_index.get(page_id)
                if entry is None:
                    return None
                return os.pread(self._tmp_fd, entry[1], entry[0])
            return self._pages.get(page_id)

    def delete(self, page_id: int) -> bool:
        with self._lock:
            if self._tmp_fd is not None:
                entry = self._slab_index.pop(page_id, None)
                if entry is not None:
                    self._used_bytes -= entry[1]
                    return True
                return False
            removed = self._pages.pop(page_id, None)
            if removed is not None:
                self._used_bytes -= len(removed)
                return True
            return False

    def list_page_ids(self) -> list[int]:
        with self._lock:
            if self._tmp_fd is not None:
                return list(self._slab_index.keys())
            return list(self._pages.keys())

    def stats(self) -> dict[str, int]:
        with self._lock:
            count = len(self._slab_index) if self._tmp_fd is not None else len(self._pages)
            return {
                "capacity_bytes": self.capacity_bytes,
                "used_bytes": self._used_bytes,
                "free_bytes": max(0, self.capacity_bytes - self._used_bytes),
                "pages_stored": count,
            }

    def close(self) -> None:
        with self._lock:
            if self._tmp_fd is not None:
                try:
                    os.close(self._tmp_fd)
                except OSError:
                    pass
                self._tmp_fd = None


class _ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


class MemoryNodeServer:
    """Networked remote memory node serving pages to the central coordinator."""

    def __init__(
        self,
        node_id: str,
        listen_host: str = "0.0.0.0",
        listen_port: int = 19101,
        advertise_host: Optional[str] = None,
        coordinator_host: str = "127.0.0.1",
        coordinator_port: int = 19000,
        capacity_bytes: int = 256 * 1024 * 1024,
        heartbeat_interval_s: float = 2.0,
        socket_timeout_s: float = 5.0,
        secret: Optional[bytes] = None,
        backing: str = "ram",
        simulated: bool = False,
    ) -> None:
        self.node_id = node_id
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.advertise_host = advertise_host or (listen_host if listen_host != "0.0.0.0" else "127.0.0.1")
        self.coordinator_host = coordinator_host
        self.coordinator_port = coordinator_port
        self.heartbeat_interval_s = heartbeat_interval_s
        self.socket_timeout_s = socket_timeout_s
        self.secret = secret
        self.backing = backing
        self.simulated = simulated

        self.store = SlabMemoryStore(capacity_bytes=capacity_bytes, backing=backing)
        self._seq_lock = threading.Lock()
        self._seq = 1
        self._stop_event = threading.Event()
        self._draining = False
        self._server: Optional[_ThreadedTCPServer] = None
        self._server_thread: Optional[threading.Thread] = None
        self._hb_thread: Optional[threading.Thread] = None
        self._registered = False
        self._ops_put = 0
        self._ops_get = 0
        self._ops_del = 0

    def _next_seq(self) -> int:
        with self._seq_lock:
            val = self._seq
            self._seq += 1
            return val

    @property
    def bound_port(self) -> int:
        if self._server is not None:
            return int(self._server.server_address[1])
        return self.listen_port

    def start(self) -> None:
        node = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                self.request.settimeout(node.socket_timeout_s)
                try:
                    self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                while not node._stop_event.is_set():
                    try:
                        frame = decode_frame(self.request, secret=node.secret)
                    except ProtocolError:
                        break
                    except socket.timeout:
                        continue
                    except OSError:
                        break

                    resp = node._handle_frame(frame)
                    try:
                        self.request.sendall(resp)
                    except OSError:
                        break

        self._server = _ThreadedTCPServer((self.listen_host, self.listen_port), Handler)
        self._server_thread = threading.Thread(target=self._server.serve_forever, name=f"node-srv-{self.node_id}", daemon=True)
        self._server_thread.start()
        LOGGER.info("Node %s listening on %s:%d (advertise=%s:%d)", self.node_id, self.listen_host, self.bound_port, self.advertise_host, self.bound_port)

        self._register_with_coordinator()
        self._hb_thread = threading.Thread(target=self._heartbeat_loop, name=f"node-hb-{self.node_id}", daemon=True)
        self._hb_thread.start()

    def _handle_frame(self, frame) -> bytes:
        if frame.opcode == OpCode.PING:
            return encode_frame(OpCode.PONG, frame.seq, b"pong", secret=self.secret)
        if frame.opcode == OpCode.PUT_PAGE:
            if self._draining:
                return encode_frame(OpCode.ERROR_RESP, frame.seq, encode_json({"error": "node_draining"}), secret=self.secret)
            page_id, data = unpack_put_page(frame.payload)
            ok, msg = self.store.put(page_id, data)
            if ok:
                self._ops_put += 1
                return encode_frame(OpCode.PUT_ACK, frame.seq, pack_page_id(page_id), secret=self.secret)
            return encode_frame(OpCode.ERROR_RESP, frame.seq, encode_json({"error": msg}), secret=self.secret)
        if frame.opcode == OpCode.GET_PAGE:
            page_id = unpack_page_id(frame.payload)
            data = self.store.get(page_id)
            if data is None:
                return encode_frame(OpCode.ERROR_RESP, frame.seq, encode_json({"error": "page_not_found", "page_id": page_id}), secret=self.secret)
            self._ops_get += 1
            return encode_frame(OpCode.GET_ACK, frame.seq, data, secret=self.secret)
        if frame.opcode == OpCode.DEL_PAGE:
            page_id = unpack_page_id(frame.payload)
            existed = self.store.delete(page_id)
            self._ops_del += 1
            return encode_frame(OpCode.DEL_ACK, frame.seq, encode_json({"deleted": existed, "page_id": page_id}), secret=self.secret)
        if frame.opcode == OpCode.LIST_PAGES:
            ids = self.store.list_page_ids()
            return encode_frame(OpCode.LIST_PAGES_ACK, frame.seq, encode_json({"page_ids": ids}), secret=self.secret)
        return encode_frame(OpCode.ERROR_RESP, frame.seq, encode_json({"error": f"unsupported_opcode_{frame.opcode}"}), secret=self.secret)

    def _rpc_coordinator(self, opcode: OpCode, payload: bytes, timeout_s: Optional[float] = None) -> dict[str, Any]:
        t = timeout_s or self.socket_timeout_s
        with socket.create_connection((self.coordinator_host, self.coordinator_port), timeout=t) as sock:
            sock.settimeout(t)
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            sock.sendall(encode_frame(opcode, self._next_seq(), payload, secret=self.secret))
            resp = decode_frame(sock, secret=self.secret)
            if resp.opcode == OpCode.ERROR_RESP:
                err = decode_json(resp.payload)
                raise RuntimeError(f"Coordinator returned error: {err}")
            return decode_json(resp.payload) if resp.payload else {}

    def _register_with_coordinator(self) -> bool:
        st = self.store.stats()
        payload = encode_json(
            {
                "node_id": self.node_id,
                "host": self.advertise_host,
                "port": self.bound_port,
                "capacity_bytes": st["capacity_bytes"],
                "free_bytes": st["free_bytes"],
                "used_bytes": st["used_bytes"],
                "backing": self.backing,
                "simulated": self.simulated,
            }
        )
        try:
            self._rpc_coordinator(OpCode.REGISTER_NODE, payload)
            self._registered = True
            LOGGER.info("Node %s registered with coordinator %s:%d", self.node_id, self.coordinator_host, self.coordinator_port)
            return True
        except Exception as exc:
            self._registered = False
            LOGGER.warning("Node %s registration deferred (%s)", self.node_id, exc)
            return False

    def _heartbeat_loop(self) -> None:
        while not self._stop_event.wait(self.heartbeat_interval_s):
            if self._draining:
                continue
            if not self._registered:
                self._register_with_coordinator()
                continue
            st = self.store.stats()
            payload = encode_json(
                {
                    "node_id": self.node_id,
                    "free_bytes": st["free_bytes"],
                    "used_bytes": st["used_bytes"],
                    "pages_stored": st["pages_stored"],
                    "ops_put": self._ops_put,
                    "ops_get": self._ops_get,
                    "ops_del": self._ops_del,
                }
            )
            try:
                resp = self._rpc_coordinator(OpCode.HEARTBEAT, payload)
                if resp.get("status") == "drained_disconnect":
                    LOGGER.info("Coordinator instructed %s to disconnect after drain.", self.node_id)
                    self._draining = True
                    self._stop_event.set()
                    break
            except Exception as exc:
                LOGGER.warning("Heartbeat failed for %s: %s", self.node_id, exc)
                self._registered = False

    def request_graceful_drain(self, timeout_s: float = 30.0) -> dict[str, Any]:
        """Notify coordinator to migrate all pages before disconnecting."""
        self._draining = True
        LOGGER.info("Node %s initiating graceful drain...", self.node_id)
        try:
            return self._rpc_coordinator(
                OpCode.DRAIN_REQUEST,
                encode_json({"node_id": self.node_id}),
                timeout_s=timeout_s,
            )
        except Exception as exc:
            LOGGER.warning("Graceful drain RPC failed for %s: %s", self.node_id, exc)
            return {"status": "drain_failed", "error": str(exc)}

    def stop(self, drain: bool = True) -> None:
        if drain and self._registered:
            self.request_graceful_drain()
        self._stop_event.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        self.store.close()
        LOGGER.info("Node %s stopped.", self.node_id)

    def serve_forever_with_signals(self) -> None:
        stop_flag = threading.Event()

        def _sig_handler(signum: int, _frame: Any) -> None:
            LOGGER.info("Node %s caught signal %d, draining safely...", self.node_id, signum)
            stop_flag.set()

        signal.signal(signal.SIGTERM, _sig_handler)
        signal.signal(signal.SIGINT, _sig_handler)
        self.start()
        try:
            while not stop_flag.is_set() and not self._stop_event.is_set():
                time.sleep(0.2)
        finally:
            self.stop(drain=True)
