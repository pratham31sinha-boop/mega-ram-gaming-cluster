"""Microbenchmark for remote page PUT/GET latency and throughput across node counts."""

from __future__ import annotations

import argparse
import json
import os
import statistics
import time

from megaram.coordinator import MemoryCoordinator
from megaram.node import MemoryNodeServer


def run_microbench(
    num_nodes: int = 9,
    num_pages: int = 512,
    page_size: int = 65536,
    replica_factor: int = 1,
    external_nodes: list[dict] | None = None,
) -> dict:
    coord = MemoryCoordinator(listen_host="127.0.0.1", listen_port=0, replica_factor=replica_factor)
    coord.start()
    nodes: list[MemoryNodeServer] = []
    try:
        if external_nodes:
            for n in external_nodes:
                coord.register_node(n)
        else:
            for idx in range(num_nodes):
                n = MemoryNodeServer(
                    node_id=f"ub-node-{idx+1}",
                    listen_host="127.0.0.1",
                    listen_port=0,
                    coordinator_host="127.0.0.1",
                    coordinator_port=coord.bound_port,
                    capacity_bytes=128 * 1024 * 1024,
                    simulated=True,
                )
                n.start()
                nodes.append(n)

        payload = os.urandom(page_size)
        put_lats: list[float] = []
        t0 = time.perf_counter()
        for pid in range(num_pages):
            p0 = time.perf_counter()
            coord.put_page(pid, payload)
            put_lats.append((time.perf_counter() - p0) * 1000.0)
        put_dt = time.perf_counter() - t0

        get_lats: list[float] = []
        t1 = time.perf_counter()
        for pid in range(num_pages):
            g0 = time.perf_counter()
            got = coord.get_page(pid)
            assert len(got) == page_size
            get_lats.append((time.perf_counter() - g0) * 1000.0)
        get_dt = time.perf_counter() - t1

        total_mb = (num_pages * page_size) / (1024 * 1024)
        put_sorted = sorted(put_lats)
        get_sorted = sorted(get_lats)
        return {
            "nodes_online": coord.status_snapshot()["nodes_online"],
            "replica_factor": replica_factor,
            "num_pages": num_pages,
            "page_size_bytes": page_size,
            "total_payload_mb": round(total_mb, 2),
            "put_throughput_mb_s": round(total_mb / put_dt, 2),
            "get_throughput_mb_s": round(total_mb / get_dt, 2),
            "put_latency_ms": {
                "avg": round(statistics.mean(put_lats), 3),
                "p50": round(put_sorted[len(put_sorted) // 2], 3),
                "p95": round(put_sorted[int(0.95 * (len(put_sorted) - 1))], 3),
                "max": round(put_sorted[-1], 3),
            },
            "get_latency_ms": {
                "avg": round(statistics.mean(get_lats), 3),
                "p50": round(get_sorted[len(get_sorted) // 2], 3),
                "p95": round(get_sorted[int(0.95 * (len(get_sorted) - 1))], 3),
                "max": round(get_sorted[-1], 3),
            },
        }
    finally:
        for n in nodes:
            n.stop(drain=False)
        coord.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--nodes", type=int, default=9)
    parser.add_argument("--pages", type=int, default=512)
    parser.add_argument("--page-size", type=int, default=65536)
    parser.add_argument("--replicas", type=int, default=1)
    args = parser.parse_args()
    print(json.dumps(run_microbench(args.nodes, args.pages, args.page_size, args.replicas), indent=2))
