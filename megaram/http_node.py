"""HTTP/HTTPS Remote Memory Supporter Node for NAT-traversal / GitHub Codespaces.

Reuses SlabMemoryStore over a lightweight stdlib ThreadingHTTPServer so nodes
running behind cloud NAT (e.g., GitHub Codespaces forwarded ports) can receive
and serve memory pages securely over TLS HTTPS.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import platform
import signal
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional

from .memory_tier import _read_proc_meminfo
from .node import SlabMemoryStore

LOGGER = logging.getLogger("megaram.http_node")


class HttpMemoryNodeServer:
    """HTTP-transport memory supporter wrapping SlabMemoryStore."""

    def __init__(
        self,
        node_id: str,
        listen_host: str = "0.0.0.0",
        listen_port: int = 19180,
        capacity_bytes: int = 12 * 1024 * 1024 * 1024,
        backing: str = "ram",
        auth_token: Optional[str] = None,
        simulated: bool = False,
    ) -> None:
        self.node_id = node_id
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.auth_token = auth_token
        self.simulated = simulated
        self.started_at = time.time()
        self.store = SlabMemoryStore(capacity_bytes=capacity_bytes, backing=backing)
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._ops_put = 0
        self._ops_get = 0
        self._ops_del = 0

    @property
    def bound_port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self.listen_port

    def start(self) -> None:
        srv = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _authorized(self) -> bool:
                if not srv.auth_token:
                    return True
                hdr = self.headers.get("X-Megaram-Auth", "")
                if hmac.compare_digest(hdr, srv.auth_token):
                    return True
                self._send_json(401, {"error": "unauthorized"})
                return False

            def _send_json(self, code: int, obj: dict[str, Any]) -> None:
                body = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _parse_page_id(self) -> Optional[int]:
                if not self.path.startswith("/pages/"):
                    return None
                raw_id = self.path[len("/pages/") :].split("?", 1)[0].strip("/")
                if not raw_id.isdigit():
                    return None
                return int(raw_id)

            def do_GET(self) -> None:
                if not self._authorized():
                    return
                if self.path == "/health":
                    st = srv.store.stats()
                    mem = _read_proc_meminfo()
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "node_id": srv.node_id,
                            "hostname": platform.node(),
                            "cpus": os.cpu_count(),
                            "uptime_s": round(time.time() - srv.started_at, 2),
                            "simulated": srv.simulated,
                            "capacity_bytes": st["capacity_bytes"],
                            "used_bytes": st["used_bytes"],
                            "free_bytes": st["free_bytes"],
                            "pages_stored": st["pages_stored"],
                            "ops_put": srv._ops_put,
                            "ops_get": srv._ops_get,
                            "ops_del": srv._ops_del,
                            "host_mem_total_bytes": mem.get("MemTotal", 0),
                            "host_mem_available_bytes": mem.get("MemAvailable", 0),
                        },
                    )
                    return

                if self.path == "/pages":
                    self._send_json(200, {"page_ids": srv.store.list_page_ids()})
                    return

                pid = self._parse_page_id()
                if pid is None:
                    self._send_json(404, {"error": "not_found"})
                    return
                data = srv.store.get(pid)
                if data is None:
                    self._send_json(404, {"error": "page_not_found", "page_id": pid})
                    return
                srv._ops_get += 1
                crc = zlib.crc32(data) & 0xFFFFFFFF
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("X-Page-CRC32", f"{crc:08x}")
                self.end_headers()
                self.wfile.write(data)

            def do_PUT(self) -> None:
                if not self._authorized():
                    return
                pid = self._parse_page_id()
                if pid is None:
                    self._send_json(404, {"error": "not_found"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._send_json(400, {"error": "invalid_content_length"})
                    return
                if length <= 0 or length > 16 * 1024 * 1024:
                    self._send_json(400, {"error": "invalid_payload_size"})
                    return
                body = self.rfile.read(length)
                if len(body) != length:
                    self._send_json(400, {"error": "incomplete_body"})
                    return
                expected_crc = self.headers.get("X-Page-CRC32")
                if expected_crc:
                    actual_crc = f"{(zlib.crc32(body) & 0xFFFFFFFF):08x}"
                    if actual_crc != expected_crc.lower():
                        self._send_json(400, {"error": "crc_mismatch"})
                        return
                ok, msg = srv.store.put(pid, body)
                if not ok:
                    self._send_json(507, {"error": msg})
                    return
                srv._ops_put += 1
                self._send_json(200, {"ok": True, "page_id": pid, "bytes": len(body)})

            def do_DELETE(self) -> None:
                if not self._authorized():
                    return
                pid = self._parse_page_id()
                if pid is None:
                    self._send_json(404, {"error": "not_found"})
                    return
                deleted = srv.store.delete(pid)
                srv._ops_del += 1
                self._send_json(200, {"deleted": deleted, "page_id": pid})

        self._httpd = ThreadingHTTPServer((self.listen_host, self.listen_port), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, name=f"http-node-{self.node_id}", daemon=True)
        self._thread.start()
        LOGGER.info("HTTP supporter node %s listening on %s:%d (cap=%.1f MiB)", self.node_id, self.listen_host, self.bound_port, self.store.capacity_bytes / (1024 * 1024))

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        self.store.close()
        LOGGER.info("HTTP supporter node %s stopped.", self.node_id)

    def serve_forever_with_signals(self) -> None:
        stop_ev = threading.Event()

        def _sig(_s: int, _f: Any) -> None:
            stop_ev.set()

        signal.signal(signal.SIGTERM, _sig)
        signal.signal(signal.SIGINT, _sig)
        self.start()
        try:
            while not stop_ev.is_set():
                time.sleep(0.3)
        finally:
            self.stop()
