"""Central Memory Coordinator for MEGA RAM GAMING CLUSTER.

Manages remote memory node registration, heartbeats, slab placement,
page directory tracking, persistent node connection pooling, replication,
graceful drain migrations, failure detection, and live cluster telemetry.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import queue
import random
import socket
import socketserver
import ssl
import struct
import threading
import time
import zlib
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from .memory_tier import compute_memory_tiers
from .protocol import (
    Frame,
    OpCode,
    ProtocolError,
    decode_frame,
    decode_json,
    encode_frame,
    encode_json,
    pack_page_id,
    pack_put_page,
    unpack_page_id,
    unpack_put_page,
)

LOGGER = logging.getLogger("megaram.coordinator")


@dataclass
class NodeRecord:
    node_id: str
    host: str
    port: int
    capacity_bytes: int
    free_bytes: int
    used_bytes: int = 0
    backing: str = "ram"
    transport: str = "tcp"  # tcp | http | https
    simulated: bool = False
    status: str = "ONLINE"  # ONLINE | DRAINING | OFFLINE
    manually_drained: bool = False
    registered_at: float = field(default_factory=time.time)
    last_heartbeat: float = field(default_factory=time.time)
    pages_stored: int = 0
    rtt_ms: float = 0.0
    errors: int = 0


@dataclass
class PageLocation:
    page_id: int
    size: int
    primary_node_id: str
    replica_node_ids: list[str] = field(default_factory=list)
    updated_at: float = field(default_factory=time.time)


class _NodeConnPool:
    """Thread-safe persistent TCP socket pool to a single remote node."""

    def __init__(self, host: str, port: int, timeout_s: float, secret: Optional[bytes], max_conns: int = 8) -> None:
        self.host = host
        self.port = port
        self.timeout_s = timeout_s
        self.secret = secret
        self._pool: queue.LifoQueue[socket.socket] = queue.LifoQueue(maxsize=max_conns)
        self._seq = 1
        self._seq_lock = threading.Lock()

    def _next_seq(self) -> int:
        with self._seq_lock:
            val = self._seq
            self._seq += 1
            return val

    def _open_conn(self) -> socket.socket:
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout_s)
        sock.settimeout(self.timeout_s)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        return sock

    def rpc(self, opcode: OpCode, payload: bytes) -> tuple[Any, float]:
        """Execute framed RPC over pooled socket with single stale-socket retry."""
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            sock: Optional[socket.socket] = None
            from_pool = False
            try:
                try:
                    sock = self._pool.get_nowait()
                    from_pool = True
                except queue.Empty:
                    sock = self._open_conn()
                t0 = time.perf_counter()
                sock.sendall(encode_frame(opcode, self._next_seq(), payload, secret=self.secret))
                frame = decode_frame(sock, secret=self.secret)
                rtt_ms = (time.perf_counter() - t0) * 1000.0
                try:
                    self._pool.put_nowait(sock)
                except queue.Full:
                    sock.close()
                return frame, rtt_ms
            except (OSError, ProtocolError) as exc:
                last_exc = exc
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                if attempt == 0 and from_pool:
                    continue
                break
        raise RuntimeError(f"RPC to {self.host}:{self.port} failed: {last_exc}")

    def close_all(self) -> None:
        while True:
            try:
                s = self._pool.get_nowait()
                s.close()
            except queue.Empty:
                break
            except OSError:
                pass


def _resolve_ipv4_with_fallback(host: str) -> str:
    """Resolve host via OS DNS, falling back to UDP A-record lookup on 8.8.8.8."""
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
        if infos:
            return str(infos[0][4][0])
    except OSError:
        pass

    # Build minimal DNS A-query packet cleanly in stdlib for broken ISP CNAME resolvers
    txid = random.randint(0, 65535)
    qname = b"".join(bytes([len(part)]) + part.encode("ascii") for part in host.strip(".").split(".")) + b"\x00"
    packet = struct.pack("!HHHHHH", txid, 0x0100, 1, 0, 0, 0) + qname + struct.pack("!HH", 1, 1)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.settimeout(3.0)
        udp.sendto(packet, ("8.8.8.8", 53))
        resp, _ = udp.recvfrom(1024)
    if len(resp) < 12:
        raise socket.gaierror(f"Short DNS response for {host}")
    ancount = struct.unpack("!H", resp[6:8])[0]
    idx = 12
    while idx < len(resp) and resp[idx] != 0:
        idx += resp[idx] + 1
    idx += 5  # null + qtype + qclass
    for _ in range(ancount):
        if idx >= len(resp):
            break
        if (resp[idx] & 0xC0) == 0xC0:
            idx += 2
        else:
            while idx < len(resp) and resp[idx] != 0:
                idx += resp[idx] + 1
            idx += 1
        if idx + 10 > len(resp):
            break
        rtype, _rclass, _ttl, rdlen = struct.unpack("!HHIH", resp[idx : idx + 10])
        idx += 10
        if rtype == 1 and rdlen == 4 and idx + 4 <= len(resp):
            return socket.inet_ntoa(resp[idx : idx + 4])
        idx += rdlen
    raise socket.gaierror(f"No IPv4 A record returned by fallback DNS for {host}")


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection connecting to a fallback IP while enforcing TLS cert check on `host`."""

    def __init__(self, host: str, port: int, connect_ip: str, timeout: float, context: ssl.SSLContext) -> None:
        super().__init__(host, port=port, timeout=timeout, context=context)
        self._connect_ip = connect_ip

    def connect(self) -> None:
        sock = socket.create_connection((self._connect_ip, self.port), self.timeout, self.source_address)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _HttpNodeConnPool:
    """Thread-safe persistent HTTP/HTTPS connection pool to remote NAT-forwarded nodes."""

    def __init__(
        self,
        host: str,
        port: int,
        use_tls: bool,
        timeout_s: float,
        secret: Optional[bytes],
        extra_headers: Optional[dict[str, str]] = None,
        max_conns: int = 8,
    ) -> None:
        self.host = host
        self.port = port
        self.use_tls = use_tls
        self.timeout_s = max(timeout_s, 15.0 if use_tls else timeout_s)
        self.secret = secret
        self.extra_headers = dict(extra_headers or {})
        self._pool: queue.LifoQueue[http.client.HTTPConnection] = queue.LifoQueue(maxsize=max_conns)
        self._ssl_ctx = ssl.create_default_context() if use_tls else None
        self._resolved_ip: Optional[str] = None
        self._cookie_lock = threading.Lock()
        self._relay_cookie: Optional[str] = None

    def _open_conn(self) -> http.client.HTTPConnection:
        if self.use_tls:
            assert self._ssl_ctx is not None
            if self._resolved_ip is None:
                self._resolved_ip = _resolve_ipv4_with_fallback(self.host)
            return _PinnedHTTPSConnection(self.host, self.port, self._resolved_ip, self.timeout_s, self._ssl_ctx)
        return http.client.HTTPConnection(self.host, self.port, timeout=self.timeout_s)

    def _headers(self, base: Optional[dict[str, str]] = None) -> dict[str, str]:
        hdrs = dict(self.extra_headers)
        with self._cookie_lock:
            if self._relay_cookie:
                hdrs["Cookie"] = self._relay_cookie
        if self.secret:
            hdrs["X-Megaram-Auth"] = self.secret.decode("utf-8", errors="ignore")
        if base:
            hdrs.update(base)
        return hdrs

    def _capture_cookie(self, resp: http.client.HTTPResponse) -> None:
        for hdr_val in resp.headers.get_all("Set-Cookie") or []:
            cookie_kv = hdr_val.split(";", 1)[0].strip()
            if cookie_kv:
                with self._cookie_lock:
                    self._relay_cookie = cookie_kv

    def rpc(self, opcode: OpCode, payload: bytes) -> tuple[Frame, float]:
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            conn: Optional[http.client.HTTPConnection] = None
            from_pool = False
            try:
                try:
                    conn = self._pool.get_nowait()
                    from_pool = True
                except queue.Empty:
                    conn = self._open_conn()

                t0 = time.perf_counter()
                if opcode == OpCode.PUT_PAGE:
                    pid, data = unpack_put_page(payload)
                    crc = f"{(zlib.crc32(data) & 0xFFFFFFFF):08x}"
                    conn.request(
                        "PUT",
                        f"/pages/{pid}",
                        body=data,
                        headers=self._headers({"Content-Length": str(len(data)), "X-Page-CRC32": crc}),
                    )
                    resp = conn.getresponse()
                    self._capture_cookie(resp)
                    raw = resp.read()
                    rtt_ms = (time.perf_counter() - t0) * 1000.0
                    out_frame = (
                        Frame(OpCode.PUT_ACK, 0, 0, pack_page_id(pid))
                        if resp.status == 200
                        else Frame(OpCode.ERROR_RESP, 0, 0, raw)
                    )
                elif opcode == OpCode.GET_PAGE:
                    pid = unpack_page_id(payload)
                    conn.request("GET", f"/pages/{pid}", headers=self._headers())
                    resp = conn.getresponse()
                    self._capture_cookie(resp)
                    raw = resp.read()
                    rtt_ms = (time.perf_counter() - t0) * 1000.0
                    if resp.status == 200:
                        exp_crc = resp.getheader("X-Page-CRC32")
                        if exp_crc and f"{(zlib.crc32(raw) & 0xFFFFFFFF):08x}" != exp_crc.lower():
                            raise ProtocolError("HTTP GET page CRC32 mismatch")
                        out_frame = Frame(OpCode.GET_ACK, 0, 0, raw)
                    else:
                        out_frame = Frame(OpCode.ERROR_RESP, 0, 0, raw)
                elif opcode == OpCode.DEL_PAGE:
                    pid = unpack_page_id(payload)
                    conn.request("DELETE", f"/pages/{pid}", headers=self._headers())
                    resp = conn.getresponse()
                    self._capture_cookie(resp)
                    raw = resp.read()
                    rtt_ms = (time.perf_counter() - t0) * 1000.0
                    out_frame = (
                        Frame(OpCode.DEL_ACK, 0, 0, raw)
                        if resp.status == 200
                        else Frame(OpCode.ERROR_RESP, 0, 0, raw)
                    )
                elif opcode == OpCode.PING:
                    conn.request("GET", "/health", headers=self._headers())
                    resp = conn.getresponse()
                    self._capture_cookie(resp)
                    raw = resp.read()
                    rtt_ms = (time.perf_counter() - t0) * 1000.0
                    out_frame = (
                        Frame(OpCode.PONG, 0, 0, raw)
                        if resp.status == 200
                        else Frame(OpCode.ERROR_RESP, 0, 0, raw)
                    )
                else:
                    raise RuntimeError(f"Unsupported HTTP node opcode {opcode}")

                try:
                    self._pool.put_nowait(conn)
                except queue.Full:
                    conn.close()
                return out_frame, rtt_ms
            except (OSError, http.client.HTTPException, ProtocolError, ssl.SSLError) as exc:
                last_exc = exc
                self._resolved_ip = None
                if conn is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass
                if attempt == 0 and from_pool:
                    continue
                break
        raise RuntimeError(f"HTTP RPC to {self.host}:{self.port} failed: {last_exc}")

    def close_all(self) -> None:
        while True:
            try:
                c = self._pool.get_nowait()
                c.close()
            except queue.Empty:
                break
            except OSError:
                pass


class _CoordinatorTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


class MemoryCoordinator:
    """Central coordinator managing remote memory nodes and page operations."""

    def __init__(
        self,
        listen_host: str = "0.0.0.0",
        listen_port: int = 19000,
        heartbeat_timeout_s: float = 6.0,
        rpc_timeout_s: float = 3.0,
        replica_factor: int = 1,
        secret: Optional[bytes] = None,
        spill_dir: Optional[str] = None,
    ) -> None:
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.heartbeat_timeout_s = heartbeat_timeout_s
        self.rpc_timeout_s = rpc_timeout_s
        self.replica_factor = max(1, replica_factor)
        self.secret = secret
        self.spill_dir = spill_dir

        self._lock = threading.RLock()
        self._nodes: dict[str, NodeRecord] = {}
        self._pools: dict[str, _NodeConnPool] = {}
        self._pages: dict[int, PageLocation] = {}
        self._spill_pages: set[int] = set()
        self._rr_idx = 0

        self._stop_event = threading.Event()
        self._server: Optional[_CoordinatorTCPServer] = None
        self._server_thread: Optional[threading.Thread] = None
        self._watchdog_thread: Optional[threading.Thread] = None

        # Telemetry counters
        self.started_at = time.time()
        self.put_ops = 0
        self.get_ops = 0
        self.del_ops = 0
        self.migrations = 0
        self.replica_fallbacks = 0
        self.lost_pages = 0
        self.allocation_failures = 0
        self.bytes_written = 0
        self.bytes_read = 0
        self.disconnect_events = 0
        self._recent_rtts_ms: list[float] = []

        if self.spill_dir:
            os.makedirs(self.spill_dir, exist_ok=True)

    @property
    def bound_port(self) -> int:
        if self._server is not None:
            return int(self._server.server_address[1])
        return self.listen_port

    def start(self) -> None:
        coord = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                self.request.settimeout(coord.rpc_timeout_s)
                while not coord._stop_event.is_set():
                    try:
                        frame = decode_frame(self.request, secret=coord.secret)
                    except (ProtocolError, socket.timeout, OSError):
                        break
                    resp = coord._handle_control_frame(frame)
                    try:
                        self.request.sendall(resp)
                    except OSError:
                        break

        self._server = _CoordinatorTCPServer((self.listen_host, self.listen_port), Handler)
        self._server_thread = threading.Thread(target=self._server.serve_forever, name="megaram-coord", daemon=True)
        self._server_thread.start()

        self._watchdog_thread = threading.Thread(target=self._watchdog_loop, name="megaram-watchdog", daemon=True)
        self._watchdog_thread.start()
        LOGGER.info("Coordinator listening on %s:%d (replica_factor=%d)", self.listen_host, self.bound_port, self.replica_factor)

    def stop(self) -> None:
        self._stop_event.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        with self._lock:
            for pool in self._pools.values():
                pool.close_all()
            self._pools.clear()
        LOGGER.info("Coordinator stopped.")

    def _handle_control_frame(self, frame) -> bytes:
        try:
            if frame.opcode == OpCode.REGISTER_NODE:
                info = decode_json(frame.payload)
                ack = self.register_node(info)
                return encode_frame(OpCode.REGISTER_ACK, frame.seq, encode_json(ack), secret=self.secret)
            if frame.opcode == OpCode.HEARTBEAT:
                info = decode_json(frame.payload)
                ack = self.record_heartbeat(info)
                return encode_frame(OpCode.HEARTBEAT_ACK, frame.seq, encode_json(ack), secret=self.secret)
            if frame.opcode == OpCode.DRAIN_REQUEST:
                info = decode_json(frame.payload)
                res = self.drain_node(str(info["node_id"]))
                return encode_frame(OpCode.DRAIN_ACK, frame.seq, encode_json(res), secret=self.secret)
            if frame.opcode == OpCode.PING:
                return encode_frame(OpCode.PONG, frame.seq, b"pong", secret=self.secret)
            return encode_frame(OpCode.ERROR_RESP, frame.seq, encode_json({"error": f"unsupported_opcode_{frame.opcode}"}), secret=self.secret)
        except Exception as exc:
            return encode_frame(OpCode.ERROR_RESP, frame.seq, encode_json({"error": str(exc)}), secret=self.secret)

    def register_node(self, info: dict[str, Any]) -> dict[str, Any]:
        node_id = str(info["node_id"])
        host = str(info["host"])
        transport = str(info.get("transport", "tcp")).lower()
        default_port = 443 if transport == "https" else (80 if transport == "http" else 19101)
        port = int(info.get("port", default_port))
        cap = int(info["capacity_bytes"])
        free = int(info.get("free_bytes", cap))
        used = int(info.get("used_bytes", 0))
        backing = str(info.get("backing", "ram"))
        simulated = bool(info.get("simulated", False))
        extra_headers = info.get("extra_headers") if isinstance(info.get("extra_headers"), dict) else None

        with self._lock:
            old_pool = self._pools.pop(node_id, None)
            if old_pool is not None:
                old_pool.close_all()
            if transport in ("http", "https"):
                self._pools[node_id] = _HttpNodeConnPool(
                    host=host,
                    port=port,
                    use_tls=(transport == "https"),
                    timeout_s=self.rpc_timeout_s,
                    secret=self.secret,
                    extra_headers=extra_headers,
                )
            else:
                self._pools[node_id] = _NodeConnPool(host, port, self.rpc_timeout_s, self.secret)
            self._nodes[node_id] = NodeRecord(
                node_id=node_id,
                host=host,
                port=port,
                capacity_bytes=cap,
                free_bytes=free,
                used_bytes=used,
                backing=backing,
                transport=transport,
                simulated=simulated,
                status="ONLINE",
            )
        LOGGER.info(
            "Registered node %s (%s://%s:%d, cap=%.1f MiB, simulated=%s)",
            node_id,
            transport,
            host,
            port,
            cap / (1024 * 1024),
            simulated,
        )
        return {"status": "registered", "node_id": node_id, "transport": transport}

    def record_heartbeat(self, info: dict[str, Any]) -> dict[str, Any]:
        node_id = str(info["node_id"])
        with self._lock:
            rec = self._nodes.get(node_id)
            if rec is None:
                return {"status": "unknown_node"}
            if rec.manually_drained or rec.status == "DRAINING":
                return {"status": "drained_disconnect"}
            if rec.status == "OFFLINE":
                rec.status = "ONLINE"
                if node_id not in self._pools:
                    self._pools[node_id] = _NodeConnPool(rec.host, rec.port, self.rpc_timeout_s, self.secret)
            rec.free_bytes = int(info.get("free_bytes", rec.free_bytes))
            rec.used_bytes = int(info.get("used_bytes", rec.used_bytes))
            rec.pages_stored = int(info.get("pages_stored", rec.pages_stored))
            rec.last_heartbeat = time.time()
        return {"status": "ok"}

    def _watchdog_loop(self) -> None:
        interval = max(0.1, min(1.0, self.heartbeat_timeout_s / 2.0))
        while not self._stop_event.wait(interval):
            # Poll remote HTTP/HTTPS supporter nodes proactively so NAT-forwarded nodes stay fresh
            with self._lock:
                http_nodes = [
                    (nid, rec, self._pools.get(nid))
                    for nid, rec in self._nodes.items()
                    if rec.transport in ("http", "https") and not rec.manually_drained and rec.status != "DRAINING"
                ]
            for nid, rec, pool in http_nodes:
                if pool is None:
                    continue
                if (time.time() - rec.last_heartbeat) < max(2.0, self.heartbeat_timeout_s / 2.0):
                    continue
                try:
                    resp, rtt_ms = pool.rpc(OpCode.PING, b"")
                    if resp.opcode == OpCode.PONG:
                        hdata = json.loads(resp.payload.decode("utf-8"))
                        with self._lock:
                            rec.status = "ONLINE"
                            rec.last_heartbeat = time.time()
                            rec.rtt_ms = rtt_ms
                            rec.free_bytes = int(hdata.get("free_bytes", rec.free_bytes))
                            rec.used_bytes = int(hdata.get("used_bytes", rec.used_bytes))
                            rec.pages_stored = int(hdata.get("pages_stored", rec.pages_stored))
                except Exception:
                    pass

            now = time.time()
            stale_ids: list[str] = []
            with self._lock:
                for nid, rec in self._nodes.items():
                    if rec.status == "ONLINE" and (now - rec.last_heartbeat) > self.heartbeat_timeout_s:
                        rec.status = "OFFLINE"
                        stale_ids.append(nid)
            for nid in stale_ids:
                self._handle_abrupt_node_loss(nid)

    def _handle_abrupt_node_loss(self, node_id: str) -> None:
        self.disconnect_events += 1
        LOGGER.warning("Node %s missed heartbeat timeout (>%.1fs); marked OFFLINE.", node_id, self.heartbeat_timeout_s)
        with self._lock:
            affected = [loc for loc in self._pages.values() if loc.primary_node_id == node_id or node_id in loc.replica_node_ids]
        recovered = 0
        lost = 0
        for loc in affected:
            if loc.primary_node_id != node_id:
                with self._lock:
                    if node_id in loc.replica_node_ids:
                        loc.replica_node_ids.remove(node_id)
                continue
            # Primary died; check if a surviving replica has the page
            surviving_replicas = [r for r in loc.replica_node_ids if self._is_node_online(r)]
            if surviving_replicas:
                new_primary = surviving_replicas[0]
                with self._lock:
                    loc.primary_node_id = new_primary
                    loc.replica_node_ids = surviving_replicas[1:]
                recovered += 1
                self.migrations += 1
            else:
                with self._lock:
                    self._pages.pop(loc.page_id, None)
                lost += 1
                self.lost_pages += 1
        if affected:
            LOGGER.warning("Node %s loss handled: recovered_via_replica=%d lost_unreplicated=%d", node_id, recovered, lost)

    def _is_node_online(self, node_id: str) -> bool:
        with self._lock:
            rec = self._nodes.get(node_id)
            return rec is not None and rec.status == "ONLINE"

    def _select_target_nodes(self, needed_bytes: int, exclude: Optional[set[str]] = None) -> list[NodeRecord]:
        excl = exclude or set()
        with self._lock:
            candidates = [
                rec
                for rec in self._nodes.values()
                if rec.status == "ONLINE" and rec.node_id not in excl and rec.free_bytes >= needed_bytes
            ]
            if not candidates:
                return []
            # Rotate start index for balanced striping, tie-broken by most free bytes
            candidates.sort(key=lambda r: (-r.free_bytes, r.node_id))
            if len(candidates) > 1:
                shift = self._rr_idx % len(candidates)
                candidates = candidates[shift:] + candidates[:shift]
                self._rr_idx += 1
            return candidates

    def _record_rtt(self, rtt_ms: float) -> None:
        self._recent_rtts_ms.append(rtt_ms)
        if len(self._recent_rtts_ms) > 512:
            del self._recent_rtts_ms[:256]

    def put_page(self, page_id: int, data: bytes) -> bool:
        """Store or overwrite a page across online remote memory nodes."""
        size = len(data)
        with self._lock:
            existing = self._pages.get(page_id)

        exclude: set[str] = set()
        if existing and self._is_node_online(existing.primary_node_id):
            # Reuse existing placement if same/sufficient capacity
            candidates = [self._nodes[existing.primary_node_id]]
            for r in existing.replica_node_ids:
                if self._is_node_online(r):
                    candidates.append(self._nodes[r])
        else:
            candidates = self._select_target_nodes(size, exclude=exclude)

        if not candidates:
            if self.spill_dir:
                self._write_spill(page_id, data)
                return True
            self.allocation_failures += 1
            raise MemoryError(f"No remote memory nodes available with {size} bytes free for page {page_id}")

        stored_nodes: list[str] = []
        payload = pack_put_page(page_id, data)
        for rec in candidates:
            if len(stored_nodes) >= self.replica_factor:
                break
            pool = self._pools.get(rec.node_id)
            if pool is None:
                continue
            try:
                resp, rtt_ms = pool.rpc(OpCode.PUT_PAGE, payload)
                if resp.opcode == OpCode.PUT_ACK:
                    stored_nodes.append(rec.node_id)
                    self._record_rtt(rtt_ms)
                    with self._lock:
                        rec.rtt_ms = rtt_ms
                        if existing is None or rec.node_id != existing.primary_node_id:
                            rec.used_bytes += size
                            rec.free_bytes = max(0, rec.capacity_bytes - rec.used_bytes)
                            rec.pages_stored += 1
                else:
                    with self._lock:
                        rec.errors += 1
            except Exception as exc:
                LOGGER.warning("PUT_PAGE %d failed on node %s: %s", page_id, rec.node_id, exc)
                with self._lock:
                    rec.errors += 1

        # If we needed replicas beyond existing placement, pick extra nodes
        if len(stored_nodes) < self.replica_factor:
            more = self._select_target_nodes(size, exclude=set(stored_nodes))
            for rec in more:
                if len(stored_nodes) >= self.replica_factor:
                    break
                pool = self._pools.get(rec.node_id)
                if pool is None:
                    continue
                try:
                    resp, rtt_ms = pool.rpc(OpCode.PUT_PAGE, payload)
                    if resp.opcode == OpCode.PUT_ACK:
                        stored_nodes.append(rec.node_id)
                        self._record_rtt(rtt_ms)
                except Exception:
                    pass

        if not stored_nodes:
            if self.spill_dir:
                self._write_spill(page_id, data)
                return True
            self.allocation_failures += 1
            raise MemoryError(f"All remote memory nodes rejected PUT_PAGE {page_id}")

        with self._lock:
            self._pages[page_id] = PageLocation(
                page_id=page_id,
                size=size,
                primary_node_id=stored_nodes[0],
                replica_node_ids=stored_nodes[1:],
            )
            self._spill_pages.discard(page_id)
        self.put_ops += 1
        self.bytes_written += size
        return True

    def get_page(self, page_id: int) -> bytes:
        """Retrieve a page from primary remote node, falling back to replicas on failure."""
        with self._lock:
            if page_id in self._spill_pages and self.spill_dir:
                return self._read_spill(page_id)
            loc = self._pages.get(page_id)
            if loc is None:
                raise KeyError(f"Remote page {page_id} is missing (not allocated or lost on node failure)")
            try_order = [loc.primary_node_id] + list(loc.replica_node_ids)

        req_payload = pack_page_id(page_id)
        for idx, nid in enumerate(try_order):
            pool = self._pools.get(nid)
            if pool is None or not self._is_node_online(nid):
                continue
            try:
                resp, rtt_ms = pool.rpc(OpCode.GET_PAGE, req_payload)
                if resp.opcode == OpCode.GET_ACK:
                    self._record_rtt(rtt_ms)
                    with self._lock:
                        if nid in self._nodes:
                            self._nodes[nid].rtt_ms = rtt_ms
                    if idx > 0:
                        self.replica_fallbacks += 1
                    self.get_ops += 1
                    self.bytes_read += len(resp.payload)
                    return resp.payload
            except Exception as exc:
                LOGGER.warning("GET_PAGE %d failed on node %s: %s", page_id, nid, exc)
                with self._lock:
                    if nid in self._nodes:
                        self._nodes[nid].errors += 1

        if page_id in self._spill_pages and self.spill_dir:
            return self._read_spill(page_id)
        self.lost_pages += 1
        raise ConnectionError(f"Failed to retrieve remote page {page_id} from nodes {try_order}")

    def delete_page(self, page_id: int) -> bool:
        with self._lock:
            loc = self._pages.pop(page_id, None)
            was_spill = page_id in self._spill_pages
            self._spill_pages.discard(page_id)
        if was_spill and self.spill_dir:
            p = os.path.join(self.spill_dir, f"page_{page_id}.bin")
            if os.path.exists(p):
                os.remove(p)
        if loc is None:
            return was_spill
        payload = pack_page_id(page_id)
        for nid in [loc.primary_node_id] + loc.replica_node_ids:
            pool = self._pools.get(nid)
            if pool is None:
                continue
            try:
                pool.rpc(OpCode.DEL_PAGE, payload)
                with self._lock:
                    if nid in self._nodes:
                        rec = self._nodes[nid]
                        rec.used_bytes = max(0, rec.used_bytes - loc.size)
                        rec.free_bytes = min(rec.capacity_bytes, rec.free_bytes + loc.size)
                        rec.pages_stored = max(0, rec.pages_stored - 1)
            except Exception:
                pass
        self.del_ops += 1
        return True

    def drain_node(self, node_id: str) -> dict[str, Any]:
        """Gracefully migrate all pages off node_id onto surviving nodes or local spill."""
        with self._lock:
            rec = self._nodes.get(node_id)
            if rec is None:
                return {"status": "not_found", "node_id": node_id}
            rec.status = "DRAINING"
            pool = self._pools.get(node_id)
            pages_to_move = [
                loc for loc in self._pages.values() if loc.primary_node_id == node_id or node_id in loc.replica_node_ids
            ]

        migrated = 0
        failed = 0
        for loc in pages_to_move:
            data: Optional[bytes] = None
            if pool is not None:
                try:
                    resp, _ = pool.rpc(OpCode.GET_PAGE, pack_page_id(loc.page_id))
                    if resp.opcode == OpCode.GET_ACK:
                        data = resp.payload
                except Exception:
                    pass
            if data is None:
                # Try any replica
                for rep in loc.replica_node_ids:
                    if rep == node_id:
                        continue
                    rpool = self._pools.get(rep)
                    if rpool:
                        try:
                            resp, _ = rpool.rpc(OpCode.GET_PAGE, pack_page_id(loc.page_id))
                            if resp.opcode == OpCode.GET_ACK:
                                data = resp.payload
                                break
                        except Exception:
                            pass
            if data is None:
                failed += 1
                self.lost_pages += 1
                continue

            # Place onto surviving nodes
            targets = self._select_target_nodes(len(data), exclude={node_id})
            placed = False
            for tgt in targets:
                tpool = self._pools.get(tgt.node_id)
                if tpool is None:
                    continue
                try:
                    resp, _ = tpool.rpc(OpCode.PUT_PAGE, pack_put_page(loc.page_id, data))
                    if resp.opcode == OpCode.PUT_ACK:
                        with self._lock:
                            loc.primary_node_id = tgt.node_id
                            loc.replica_node_ids = [r for r in loc.replica_node_ids if r != node_id and r != tgt.node_id]
                            tgt.used_bytes += len(data)
                            tgt.free_bytes = max(0, tgt.capacity_bytes - tgt.used_bytes)
                            tgt.pages_stored += 1
                        placed = True
                        migrated += 1
                        self.migrations += 1
                        break
                except Exception:
                    pass
            if not placed and self.spill_dir:
                self._write_spill(loc.page_id, data)
                with self._lock:
                    self._pages.pop(loc.page_id, None)
                migrated += 1
                self.migrations += 1
                placed = True
            if not placed:
                failed += 1
                self.lost_pages += 1

            # Delete old copy on draining node
            if pool is not None:
                try:
                    pool.rpc(OpCode.DEL_PAGE, pack_page_id(loc.page_id))
                except Exception:
                    pass

        with self._lock:
            rec.status = "OFFLINE"
            rec.manually_drained = True
            rec.used_bytes = 0
            rec.pages_stored = 0
            rec.free_bytes = rec.capacity_bytes
            old_pool = self._pools.pop(node_id, None)
            if old_pool:
                old_pool.close_all()
        self.disconnect_events += 1
        LOGGER.info("Graceful drain completed for %s: migrated=%d failed=%d", node_id, migrated, failed)
        return {"status": "drained", "node_id": node_id, "migrated": migrated, "failed": failed}

    def _write_spill(self, page_id: int, data: bytes) -> None:
        assert self.spill_dir is not None
        p = os.path.join(self.spill_dir, f"page_{page_id}.bin")
        with open(p, "wb") as f:
            f.write(data)
        with self._lock:
            self._spill_pages.add(page_id)

    def _read_spill(self, page_id: int) -> bytes:
        assert self.spill_dir is not None
        p = os.path.join(self.spill_dir, f"page_{page_id}.bin")
        with open(p, "rb") as f:
            return f.read()

    def status_snapshot(self) -> dict[str, Any]:
        with self._lock:
            nodes_list = [asdict(n) for n in self._nodes.values()]
            online = [n for n in self._nodes.values() if n.status == "ONLINE"]
            remote_cap = sum(n.capacity_bytes for n in online)
            remote_used = sum(n.used_bytes for n in online)
            any_sim = any(n.simulated for n in self._nodes.values())
            pages_tracked = len(self._pages) + len(self._spill_pages)
            rtts = sorted(self._recent_rtts_ms)

        avg_rtt = round(sum(rtts) / len(rtts), 3) if rtts else 0.0
        p95_rtt = round(rtts[int(0.95 * (len(rtts) - 1))], 3) if rtts else 0.0
        tiers = compute_memory_tiers(
            remote_pool_capacity_bytes=remote_cap,
            remote_pool_used_bytes=remote_used,
            remote_pool_simulated=any_sim,
        )
        return {
            "project": "MEGA RAM GAMING CLUSTER",
            "uptime_s": round(time.time() - self.started_at, 2),
            "coordinator_port": self.bound_port,
            "replica_factor": self.replica_factor,
            "nodes_total": len(nodes_list),
            "nodes_online": len(online),
            "nodes": nodes_list,
            "pages_tracked": pages_tracked,
            "telemetry": {
                "put_ops": self.put_ops,
                "get_ops": self.get_ops,
                "del_ops": self.del_ops,
                "migrations": self.migrations,
                "replica_fallbacks": self.replica_fallbacks,
                "lost_pages": self.lost_pages,
                "allocation_failures": self.allocation_failures,
                "bytes_written": self.bytes_written,
                "bytes_read": self.bytes_read,
                "avg_rtt_ms": avg_rtt,
                "p95_rtt_ms": p95_rtt,
                "disconnect_events": self.disconnect_events,
            },
            "memory_tiers": tiers.to_dict(),
        }
