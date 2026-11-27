"""User-space Paged Virtual Memory Arena (`PagedArena`) backed by MemoryCoordinator.

Provides rootless paged memory allocation beyond a strict local RAM cache budget:
  - Hot pages live in an in-process LRU RAM cache (fast access).
  - Cold/evicted pages spill across the network via MemoryCoordinator to remote nodes.
  - Accessing an evicted page triggers a deterministic user-space page fault,
    tracks fault latency, throughput, and handles node disconnections cleanly.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Optional

from .coordinator import MemoryCoordinator


class RemotePageFaultError(RuntimeError):
    """Raised when a remote page cannot be retrieved (e.g. unreplicated node lost)."""


@dataclass
class ArenaRegion:
    region_id: int
    name: str
    size_bytes: int
    num_pages: int
    page_base_id: int


class PagedArena:
    """User-space virtual memory arena with bounded local RAM cache + remote paging."""

    def __init__(
        self,
        coordinator: Optional[MemoryCoordinator],
        local_cache_bytes: int,
        page_size: int = 65536,
        remote_enabled: bool = True,
    ) -> None:
        if page_size <= 0:
            raise ValueError("page_size must be > 0")
        self.coordinator = coordinator
        self.local_cache_bytes = max(0, local_cache_bytes)
        self.page_size = page_size
        self.remote_enabled = remote_enabled

        self._lock = threading.RLock()
        self._max_local_pages = max(1, self.local_cache_bytes // self.page_size) if self.local_cache_bytes > 0 else 0
        self._cache: OrderedDict[int, bytearray] = OrderedDict()
        self._dirty: set[int] = set()
        self._remote_resident: set[int] = set()
        self._next_region_id = 1
        self._next_page_id = 1_000_000
        self._regions: dict[int, ArenaRegion] = {}

        # Telemetry
        self.cache_hits = 0
        self.page_faults_in = 0
        self.page_evictions_out = 0
        self.alloc_failures = 0
        self.fault_failures = 0
        self.bytes_paged_out = 0
        self.bytes_paged_in = 0
        self.fault_latencies_ms: list[float] = []

    def alloc_region(self, size_bytes: int, name: str = "region") -> ArenaRegion:
        """Reserve virtual pages for a named asset/buffer region."""
        if size_bytes <= 0:
            raise ValueError("size_bytes must be > 0")
        num_pages = (size_bytes + self.page_size - 1) // self.page_size
        with self._lock:
            if not self.remote_enabled:
                # Strict local-only budget enforcement: refuse allocations exceeding local RAM cap
                current_reserved = sum(r.num_pages * self.page_size for r in self._regions.values())
                if current_reserved + num_pages * self.page_size > self.local_cache_bytes:
                    self.alloc_failures += 1
                    raise MemoryError(
                        f"Local-only RAM limit exceeded: requested={size_bytes}B, "
                        f"reserved={current_reserved}B, local_cap={self.local_cache_bytes}B"
                    )
            rid = self._next_region_id
            self._next_region_id += 1
            base_pid = self._next_page_id
            self._next_page_id += num_pages
            reg = ArenaRegion(
                region_id=rid,
                name=name,
                size_bytes=size_bytes,
                num_pages=num_pages,
                page_base_id=base_pid,
            )
            self._regions[rid] = reg
            return reg

    def free_region(self, region: ArenaRegion) -> None:
        with self._lock:
            self._regions.pop(region.region_id, None)
            for offset_idx in range(region.num_pages):
                pid = region.page_base_id + offset_idx
                self._cache.pop(pid, None)
                self._dirty.discard(pid)
                if pid in self._remote_resident:
                    self._remote_resident.discard(pid)
                    if self.coordinator is not None:
                        self.coordinator.delete_page(pid)

    def write_region(self, region: ArenaRegion, offset: int, data: bytes) -> None:
        if offset < 0 or offset + len(data) > region.size_bytes:
            raise IndexError("write_region out of bounds")
        pos = offset
        cursor = 0
        rem = len(data)
        while rem > 0:
            page_off = pos // self.page_size
            in_page = pos % self.page_size
            take = min(rem, self.page_size - in_page)
            pid = region.page_base_id + page_off
            buf = self._ensure_page_resident(pid, full_overwrite=(take == self.page_size and in_page == 0))
            buf[in_page : in_page + take] = data[cursor : cursor + take]
            with self._lock:
                self._dirty.add(pid)
            pos += take
            cursor += take
            rem -= take

    def read_region(self, region: ArenaRegion, offset: int, length: int) -> bytes:
        if offset < 0 or offset + length > region.size_bytes:
            raise IndexError("read_region out of bounds")
        out = bytearray()
        pos = offset
        rem = length
        while rem > 0:
            page_off = pos // self.page_size
            in_page = pos % self.page_size
            take = min(rem, self.page_size - in_page)
            pid = region.page_base_id + page_off
            buf = self._ensure_page_resident(pid, full_overwrite=False)
            out.extend(buf[in_page : in_page + take])
            pos += take
            rem -= take
        return bytes(out)

    def _ensure_page_resident(self, pid: int, full_overwrite: bool) -> bytearray:
        with self._lock:
            buf = self._cache.get(pid)
            if buf is not None:
                self._cache.move_to_end(pid)
                self.cache_hits += 1
                return buf

        # Evict cold pages if local cache is full
        self._evict_if_needed()

        if not full_overwrite:
            with self._lock:
                is_remote = pid in self._remote_resident
            if is_remote:
                if not self.remote_enabled or self.coordinator is None:
                    self.fault_failures += 1
                    raise RemotePageFaultError(f"Page {pid} was evicted remotely but remote memory is unavailable")
                t0 = time.perf_counter()
                try:
                    raw = self.coordinator.get_page(pid)
                except Exception as exc:
                    self.fault_failures += 1
                    raise RemotePageFaultError(f"Remote page fault failed for page {pid}: {exc}") from exc
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                with self._lock:
                    self.page_faults_in += 1
                    self.bytes_paged_in += len(raw)
                    self.fault_latencies_ms.append(elapsed_ms)
                    if len(self.fault_latencies_ms) > 2048:
                        del self.fault_latencies_ms[:1024]
                    buf = bytearray(raw)
                    self._cache[pid] = buf
                    return buf

        # First-touch zero page
        with self._lock:
            buf = bytearray(self.page_size)
            self._cache[pid] = buf
            return buf

    def _evict_if_needed(self) -> None:
        while True:
            with self._lock:
                if len(self._cache) < self._max_local_pages:
                    return
                evict_pid, evict_buf = self._cache.popitem(last=False)
                is_dirty = evict_pid in self._dirty or evict_pid not in self._remote_resident
                self._dirty.discard(evict_pid)
            if is_dirty:
                if not self.remote_enabled or self.coordinator is None:
                    self.alloc_failures += 1
                    raise MemoryError("Local cache full and remote memory is disabled")
                t0 = time.perf_counter()
                try:
                    self.coordinator.put_page(evict_pid, bytes(evict_buf))
                except Exception as exc:
                    self.alloc_failures += 1
                    raise MemoryError(f"Failed to evict page {evict_pid} to remote memory: {exc}") from exc
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                with self._lock:
                    self._remote_resident.add(evict_pid)
                    self.page_evictions_out += 1
                    self.bytes_paged_out += len(evict_buf)
                    self.fault_latencies_ms.append(elapsed_ms)
                    if len(self.fault_latencies_ms) > 2048:
                        del self.fault_latencies_ms[:1024]

    def stats(self) -> dict[str, object]:
        with self._lock:
            lats = sorted(self.fault_latencies_ms)
            total_virtual = sum(r.size_bytes for r in self._regions.values())
            local_resident = len(self._cache) * self.page_size
            remote_tracked = len(self._remote_resident) * self.page_size
        avg_lat = round(sum(lats) / len(lats), 3) if lats else 0.0
        p95_lat = round(lats[int(0.95 * (len(lats) - 1))], 3) if lats else 0.0
        return {
            "local_cache_budget_bytes": self.local_cache_bytes,
            "local_resident_bytes": local_resident,
            "remote_tracked_bytes": remote_tracked,
            "virtual_allocated_bytes": total_virtual,
            "cache_hits": self.cache_hits,
            "page_faults_in": self.page_faults_in,
            "page_evictions_out": self.page_evictions_out,
            "bytes_paged_in": self.bytes_paged_in,
            "bytes_paged_out": self.bytes_paged_out,
            "alloc_failures": self.alloc_failures,
            "fault_failures": self.fault_failures,
            "avg_fault_latency_ms": avg_lat,
            "p95_fault_latency_ms": p95_lat,
        }
