"""HTTP monitoring dashboard and JSON telemetry server for MEGA RAM GAMING CLUSTER."""

from __future__ import annotations

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from .coordinator import MemoryCoordinator
from .pager import PagedArena

LOGGER = logging.getLogger("megaram.monitor")


class MonitorHTTPServer:
    """Lightweight stdlib HTTP server exposing cluster health, metrics, and node drain API."""

    def __init__(self, coordinator: MemoryCoordinator, host: str = "127.0.0.1", port: int = 18080) -> None:
        self.coordinator = coordinator
        self.host = host
        self.port = port
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def bound_port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self.port

    def start(self) -> None:
        coord = self.coordinator

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:
                return

            def _send_json(self, code: int, obj: dict) -> None:
                body = json.dumps(obj, indent=2).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                snap = coord.status_snapshot()
                if self.path in ("/status", "/metrics.json"):
                    self._send_json(200, snap)
                elif self.path == "/healthz":
                    ok = snap["nodes_online"] > 0
                    self._send_json(200 if ok else 503, {"healthy": ok, "nodes_online": snap["nodes_online"]})
                elif self.path == "/nodes":
                    self._send_json(200, {"nodes": snap["nodes"]})
                elif self.path == "/memory":
                    self._send_json(200, snap["memory_tiers"])
                elif self.path == "/":
                    html = _render_dashboard_html(snap).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)
                else:
                    self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:
                if self.path.startswith("/nodes/") and self.path.endswith("/drain"):
                    parts = self.path.strip("/").split("/")
                    if len(parts) == 3:
                        res = coord.drain_node(parts[1])
                        self._send_json(200, res)
                        return
                if self.path == "/nodes/register":
                    try:
                        length = int(self.headers.get("Content-Length", "0"))
                        raw = self.rfile.read(length) if length > 0 else b"{}"
                        info = json.loads(raw.decode("utf-8"))
                        res = coord.register_node(info)
                        self._send_json(200, res)
                    except Exception as exc:
                        self._send_json(400, {"error": str(exc)})
                    return
                if self.path == "/selftest":
                    try:
                        length = int(self.headers.get("Content-Length", "0"))
                        raw = self.rfile.read(length) if length > 0 else b"{}"
                        params = json.loads(raw.decode("utf-8")) if raw.strip() else {}
                        total_mb = min(64, max(1, int(params.get("total_mb", 4))))
                        local_cache_mb = min(16, max(1, int(params.get("local_cache_mb", 1))))
                        page_size = 65536
                        arena = PagedArena(
                            coordinator=coord,
                            local_cache_bytes=local_cache_mb * 1024 * 1024,
                            page_size=page_size,
                            remote_enabled=True,
                        )
                        reg = arena.alloc_region(total_mb * 1024 * 1024, "cloud_selftest")
                        chunk = bytes([(i * 19) & 0xFF for i in range(page_size)])
                        t0 = time.perf_counter()
                        for off in range(0, total_mb * 1024 * 1024, page_size):
                            arena.write_region(reg, off, chunk)
                        # Read back cold spilled portion from start of region
                        got = arena.read_region(reg, 0, page_size)
                        verified = got == chunk
                        dt = max(1e-6, time.perf_counter() - t0)
                        st = arena.stats()
                        arena.free_region(reg)
                        self._send_json(
                            200,
                            {
                                "ok": verified,
                                "elapsed_s": round(dt, 3),
                                "total_mb": total_mb,
                                "local_cache_mb": local_cache_mb,
                                "pager_stats": st,
                                "cluster": coord.status_snapshot(),
                            },
                        )
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})
                    return
                self._send_json(404, {"error": "not_found"})

        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="megaram-http", daemon=True)
        self._thread.start()
        LOGGER.info("Monitor dashboard listening at http://%s:%d/", self.host, self.bound_port)

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


def _render_dashboard_html(snap: dict) -> str:
    h = snap["memory_tiers"]["human"]
    t = snap["telemetry"]
    rows = "\n".join(
        f"<tr><td>{n['node_id']}</td><td>{n['host']}:{n['port']}</td><td>{n['status']}</td>"
        f"<td>{n['used_bytes'] // (1024*1024)} / {n['capacity_bytes'] // (1024*1024)} MiB</td>"
        f"<td>{n['pages_stored']}</td><td>{n['rtt_ms']:.2f} ms</td><td>{n['simulated']}</td></tr>"
        for n in snap["nodes"]
    )
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><meta http-equiv="refresh" content="3">
<title>MEGA RAM GAMING CLUSTER</title>
<style>body{{font-family:monospace;background:#0e1117;color:#e6edf3;padding:20px}}
table{{border-collapse:collapse;width:100%;margin-top:12px}}
th,td{{border:1px solid #30363d;padding:6px 10px;text-align:left}}
th{{background:#161b22}}.card{{background:#161b22;padding:12px;border:1px solid #30363d;margin:10px 0}}</style>
</head><body>
<h1>MEGA RAM GAMING CLUSTER — Telemetry</h1>
<div class="card">
<b>Physical DRAM:</b> {h['physical_ram_gib']} GiB |
<b>Available Fast DRAM:</b> {h['available_local_ram_gib']} GiB |
<b>Local Swap:</b> {h['local_swap_gib']} GiB |
<b>Network Swap:</b> {h['network_swap_gib']} GiB |
<b>Remote Pool:</b> {h['remote_pool_used_mib']} / {h['remote_pool_capacity_mib']} MiB (simulated={snap['memory_tiers']['remote_pool_simulated']}) |
<b>Effective Fast App RAM:</b> {h['effective_fast_app_ram_gib']} GiB
</div>
<div class="card">
<b>Online Nodes:</b> {snap['nodes_online']} / {snap['nodes_total']} |
<b>Pages Tracked:</b> {snap['pages_tracked']} |
<b>PUT/GET:</b> {t['put_ops']}/{t['get_ops']} |
<b>Migrations:</b> {t['migrations']} |
<b>Replica Fallbacks:</b> {t['replica_fallbacks']} |
<b>Avg/P95 RTT:</b> {t['avg_rtt_ms']} / {t['p95_rtt_ms']} ms
</div>
<table><thead><tr><th>Node</th><th>Address</th><th>Status</th><th>Used / Cap</th><th>Pages</th><th>RTT</th><th>Simulated</th></tr></thead>
<tbody>{rows}</tbody></table>
</body></html>"""
