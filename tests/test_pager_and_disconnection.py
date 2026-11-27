"""Tests for PagedArena user-space virtual memory paging and MemoryTier reporting."""

from __future__ import annotations

import unittest

from megaram.coordinator import MemoryCoordinator
from megaram.memory_tier import compute_memory_tiers, inspect_host_capabilities
from megaram.node import MemoryNodeServer
from megaram.pager import PagedArena, RemotePageFaultError


class TestPagedArenaAndMemoryTiers(unittest.TestCase):
    def test_local_only_exceeds_budget_fails_with_memory_error(self) -> None:
        arena = PagedArena(coordinator=None, local_cache_bytes=256 * 1024, page_size=65536, remote_enabled=False)
        r1 = arena.alloc_region(256 * 1024, "fits")
        self.assertEqual(r1.num_pages, 4)
        with self.assertRaises(MemoryError):
            arena.alloc_region(128 * 1024, "too_big")
        self.assertEqual(arena.stats()["alloc_failures"], 1)

    def test_remote_paging_eviction_and_page_fault_roundtrip(self) -> None:
        coord = MemoryCoordinator(listen_host="127.0.0.1", listen_port=0)
        coord.start()
        nodes = [
            MemoryNodeServer(f"p-{i}", "127.0.0.1", 0, coordinator_port=coord.bound_port, capacity_bytes=8 * 1024 * 1024)
            for i in range(3)
        ]
        for n in nodes:
            n.start()

        try:
            # Local cache is only 256 KiB (4 x 64 KiB pages), while we allocate and touch 1 MiB (16 pages)
            arena = PagedArena(coordinator=coord, local_cache_bytes=256 * 1024, page_size=65536, remote_enabled=True)
            regions = []
            for idx in range(8):
                reg = arena.alloc_region(128 * 1024, f"tex-{idx}")
                pattern = bytes([(idx + 1) * 19 & 0xFF]) * (128 * 1024)
                arena.write_region(reg, 0, pattern)
                regions.append((reg, pattern))

            # Reading all 8 regions back must fault evicted pages back across TCP with exact bytes
            for reg, pattern in regions:
                actual = arena.read_region(reg, 0, len(pattern))
                self.assertEqual(actual, pattern)

            st = arena.stats()
            self.assertGreater(st["page_evictions_out"], 0)
            self.assertGreater(st["page_faults_in"], 0)
            self.assertEqual(st["alloc_failures"], 0)
            self.assertEqual(st["fault_failures"], 0)
        finally:
            for n in nodes:
                n.stop(drain=False)
            coord.stop()

    def test_unreplicated_disconnect_raises_remote_page_fault_error(self) -> None:
        coord = MemoryCoordinator(listen_host="127.0.0.1", listen_port=0, heartbeat_timeout_s=1.0, replica_factor=1)
        coord.start()
        n1 = MemoryNodeServer("node-1", "127.0.0.1", 0, coordinator_port=coord.bound_port, capacity_bytes=8 * 1024 * 1024, heartbeat_interval_s=0.3)
        n2 = MemoryNodeServer("node-2", "127.0.0.1", 0, coordinator_port=coord.bound_port, capacity_bytes=8 * 1024 * 1024, heartbeat_interval_s=0.3)
        n1.start()
        n2.start()
        try:
            arena = PagedArena(coordinator=coord, local_cache_bytes=65536, page_size=65536, remote_enabled=True)
            r1 = arena.alloc_region(65536, "cold")
            r2 = arena.alloc_region(65536, "hot")
            arena.write_region(r1, 0, b"A" * 65536)
            arena.write_region(r2, 0, b"B" * 65536)  # evicts r1 to one of the two nodes
            # Kill both nodes or find which node holds r1 and stop it while keeping n_other alive for r2 eviction
            snap = coord.status_snapshot()
            holder_id = next(n["node_id"] for n in snap["nodes"] if n["pages_stored"] > 0)
            for n in (n1, n2):
                if n.node_id == holder_id:
                    n.stop(drain=False)
            with self.assertRaises(RemotePageFaultError):
                arena.read_region(r1, 0, 65536)
            self.assertGreaterEqual(arena.stats()["fault_failures"], 1)
        finally:
            n1.stop(drain=False)
            n2.stop(drain=False)
            coord.stop()

    def test_honest_memory_tier_reporting_never_inflates_fast_ram(self) -> None:
        tiers = compute_memory_tiers(remote_pool_capacity_bytes=144 * 1024**3, remote_pool_used_bytes=0, remote_pool_simulated=False)
        # Effective fast RAM must equal available local RAM, NEVER local + 144 GiB remote
        self.assertEqual(tiers.effective_fast_app_ram_bytes, tiers.available_local_ram_bytes)
        self.assertLessEqual(tiers.effective_fast_app_ram_bytes, tiers.physical_ram_bytes)
        self.assertGreater(tiers.effective_total_spill_capacity_bytes, tiers.effective_fast_app_ram_bytes)

        host = inspect_host_capabilities()
        self.assertIn("memory_tiers", host)
        self.assertIn("gpu", host)
        self.assertIn("nics", host)


if __name__ == "__main__":
    unittest.main()
