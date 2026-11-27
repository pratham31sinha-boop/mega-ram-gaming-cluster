"""End-to-end gaming benchmark comparing Scenarios A, B, and C:
  A1: Local RAM only (working set fits in local budget)
  A2: Local RAM only (working set exceeds local budget -> OOM / alloc failure)
  B : Network-backed remote memory enabled (coordinator + remote nodes)
  C1: Graceful node drain mid-run (pages migrate to surviving nodes)
  C2: Abrupt node kill without replication vs with replica_factor=2
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from typing import Any, Optional

from megaram.coordinator import MemoryCoordinator
from megaram.memory_tier import inspect_host_capabilities
from megaram.node import MemoryNodeServer
from megaram.pager import PagedArena
from .gl_game_workload import run_gl_game_workload


def _connect_external_nodes_to_coordinator(coord: MemoryCoordinator, nodes_json_url: Optional[str]) -> list[dict[str, Any]]:
    if not nodes_json_url:
        return []
    with urllib.request.urlopen(nodes_json_url, timeout=5) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    registered = []
    for n in data.get("nodes", []):
        if n.get("status") == "ONLINE":
            coord.register_node(n)
            registered.append(n)
    return registered


def run_benchmark_suite(
    working_set_chunks: int = 96,
    local_budget_mb: int = 32,
    tex_dim: int = 512,
    frames: int = 96,
    use_gl: bool = True,
    docker_mode: bool = False,
    docker_nodes: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    host_info = inspect_host_capabilities()
    chunk_bytes = tex_dim * tex_dim * 4
    fit_chunks = max(4, (local_budget_mb * 1024 * 1024) // chunk_bytes // 2)
    local_budget_bytes = local_budget_mb * 1024 * 1024

    results: dict[str, Any] = {
        "host_capabilities": host_info,
        "parameters": {
            "working_set_chunks": working_set_chunks,
            "working_set_mb": round((working_set_chunks * chunk_bytes) / (1024 * 1024), 2),
            "local_budget_mb": local_budget_mb,
            "texture_resolution": f"{tex_dim}x{tex_dim} RGBA",
            "frames_per_scenario": frames,
            "docker_networked_nodes": docker_mode,
        },
        "scenarios": {},
    }

    # --- Scenario A1: Local RAM Only (Fits) ---
    arena_a1 = PagedArena(coordinator=None, local_cache_bytes=local_budget_bytes, page_size=65536, remote_enabled=False)
    res_a1 = run_gl_game_workload(
        scenario="A1_local_only_fits",
        arena=arena_a1,
        num_chunks=fit_chunks,
        tex_w=tex_dim,
        tex_h=tex_dim,
        num_frames=frames,
        use_gl=use_gl,
    )
    results["scenarios"]["A1_local_only_fits"] = res_a1.to_dict()

    # --- Scenario A2: Local RAM Only (Exceeds Budget -> OOM) ---
    arena_a2 = PagedArena(coordinator=None, local_cache_bytes=local_budget_bytes, page_size=65536, remote_enabled=False)
    res_a2 = run_gl_game_workload(
        scenario="A2_local_only_exceeds_ram",
        arena=arena_a2,
        num_chunks=working_set_chunks,
        tex_w=tex_dim,
        tex_h=tex_dim,
        num_frames=frames,
        use_gl=use_gl,
    )
    results["scenarios"]["A2_local_only_exceeds_ram"] = res_a2.to_dict()

    # --- Scenario B: Network-Backed Remote Memory Enabled ---
    coord_b = MemoryCoordinator(listen_host="127.0.0.1", listen_port=0, heartbeat_timeout_s=60.0 if docker_mode else 8.0, replica_factor=1)
    coord_b.start()
    local_nodes_b: list[MemoryNodeServer] = []
    try:
        if docker_mode and docker_nodes:
            for n in docker_nodes:
                coord_b.register_node(n)
        else:
            for idx in range(9):
                node = MemoryNodeServer(
                    node_id=f"sim-node-{idx+1:02d}",
                    listen_host="127.0.0.1",
                    listen_port=0,
                    coordinator_host="127.0.0.1",
                    coordinator_port=coord_b.bound_port,
                    capacity_bytes=64 * 1024 * 1024,
                    heartbeat_interval_s=1.0,
                    simulated=True,
                )
                node.start()
                local_nodes_b.append(node)
            time.sleep(0.25)

        arena_b = PagedArena(coordinator=coord_b, local_cache_bytes=local_budget_bytes, page_size=65536, remote_enabled=True)
        t0 = time.perf_counter()
        res_b = run_gl_game_workload(
            scenario="B_remote_memory_enabled",
            arena=arena_b,
            num_chunks=working_set_chunks,
            tex_w=tex_dim,
            tex_h=tex_dim,
            num_frames=frames,
            chunk_stride_per_frame=3,
            use_gl=use_gl,
        )
        dt_b = max(1e-6, time.perf_counter() - t0)
        b_dict = res_b.to_dict()
        b_dict["network_throughput_mb_s"] = round(res_b.remote_bytes_transferred_mb / dt_b, 2)
        b_dict["coordinator_snapshot"] = coord_b.status_snapshot()["telemetry"]
        results["scenarios"]["B_remote_memory_enabled"] = b_dict

        # --- Scenario C1: Graceful Node Drain Mid-Session ---
        online_ids = [n["node_id"] for n in coord_b.status_snapshot()["nodes"] if n["status"] == "ONLINE"]
        drain_reports = []
        for target_id in online_ids[:2]:
            drain_reports.append(coord_b.drain_node(target_id))
        # Read across all chunks after graceful disconnect to prove zero data loss
        res_c1 = run_gl_game_workload(
            scenario="C1_after_graceful_2node_drain",
            arena=arena_b,
            num_chunks=working_set_chunks // 2,
            tex_w=tex_dim,
            tex_h=tex_dim,
            num_frames=min(48, frames),
            chunk_stride_per_frame=3,
            use_gl=use_gl,
        )
        c1_dict = res_c1.to_dict()
        c1_dict["drain_reports"] = drain_reports
        results["scenarios"]["C1_after_graceful_2node_drain"] = c1_dict
    finally:
        for n in local_nodes_b:
            n.stop(drain=False)
        coord_b.stop()

    # --- Scenario C2: Abrupt Node Disconnect (Unreplicated failure vs Replicated survival) ---
    for replicas in (1, 2):
        coord_c2 = MemoryCoordinator(listen_host="127.0.0.1", listen_port=0, heartbeat_timeout_s=1.0, replica_factor=replicas)
        coord_c2.start()
        nodes_c2 = [
            MemoryNodeServer(
                node_id=f"c2-node-{i+1}",
                listen_host="127.0.0.1",
                listen_port=0,
                coordinator_host="127.0.0.1",
                coordinator_port=coord_c2.bound_port,
                capacity_bytes=64 * 1024 * 1024,
                heartbeat_interval_s=0.3,
                simulated=True,
            )
            for i in range(4)
        ]
        for n in nodes_c2:
            n.start()
        try:
            arena_c2 = PagedArena(coordinator=coord_c2, local_cache_bytes=8 * 1024 * 1024, page_size=65536, remote_enabled=True)
            # Load 24 MiB (> 8 MiB local cache) so 16 MiB spills across nodes
            regs = []
            for idx in range(24):
                reg = arena_c2.alloc_region(1024 * 1024, f"c2_chunk_{idx}")
                arena_c2.write_region(reg, 0, bytes([(idx + 5) & 0xFF]) * (1024 * 1024))
                regs.append(reg)
            # Abruptly kill first node without drain
            nodes_c2[0].stop(drain=False)
            time.sleep(1.5)
            # Run frames over remaining chunks
            res_c2 = run_gl_game_workload(
                scenario=f"C2_abrupt_kill_replicas_{replicas}",
                arena=arena_c2,
                num_chunks=12,
                tex_w=tex_dim,
                tex_h=tex_dim,
                num_frames=32,
                chunk_stride_per_frame=1,
                use_gl=use_gl,
            )
            # Also explicitly probe reading all original 24 spilled chunks
            read_ok = 0
            read_err = 0
            for reg in regs:
                try:
                    _ = arena_c2.read_region(reg, 0, 1024 * 1024)
                    read_ok += 1
                except Exception:
                    read_err += 1
            c2_dict = res_c2.to_dict()
            c2_dict["spilled_chunks_probed"] = len(regs)
            c2_dict["spilled_chunks_readable_after_kill"] = read_ok
            c2_dict["spilled_chunks_lost_after_kill"] = read_err
            c2_dict["coordinator_telemetry"] = coord_c2.status_snapshot()["telemetry"]
            results["scenarios"][f"C2_abrupt_kill_replicas_{replicas}"] = c2_dict
        finally:
            for n in nodes_c2[1:]:
                n.stop(drain=False)
            coord_c2.stop()

    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Run MEGA RAM GAMING CLUSTER A/B/C benchmarks")
    parser.add_argument("--chunks", type=int, default=96, help="Total 1 MiB world chunks (default 96 MiB)")
    parser.add_argument("--local-budget-mb", type=int, default=32, help="Local RAM cache cap in MiB")
    parser.add_argument("--frames", type=int, default=96, help="Rendered frames per scenario")
    parser.add_argument("--headless", action="store_true", help="Disable X11/OpenGL window")
    parser.add_argument("--docker-url", default=None, help="Live coordinator status URL for Docker networked nodes (e.g. http://127.0.0.1:18080/status)")
    parser.add_argument("--out", default="benchmarks/last_benchmark_results.json")
    args = parser.parse_args()

    docker_nodes = None
    if args.docker_url:
        with urllib.request.urlopen(args.docker_url, timeout=5) as resp:
            st = json.loads(resp.read().decode("utf-8"))
        docker_nodes = [n for n in st.get("nodes", []) if n.get("status") == "ONLINE"]

    res = run_benchmark_suite(
        working_set_chunks=args.chunks,
        local_budget_mb=args.local_budget_mb,
        frames=args.frames,
        use_gl=not args.headless,
        docker_mode=bool(docker_nodes),
        docker_nodes=docker_nodes,
    )
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(res, f, indent=2)
    print(f"Wrote benchmark report to {args.out}")
    for name, s in res["scenarios"].items():
        print(
            f"- {name:34s} | frames={s['frames_completed']}/{s['frames_target']} | "
            f"avg_fps={s['avg_fps']:6.2f} | 1%low={s['one_percent_low_fps']:6.2f} | "
            f"avg_ft={s['avg_frame_ms']:6.2f}ms | p95_ft={s['p95_frame_ms']:6.2f}ms | "
            f"faults_in={s['remote_page_faults_in']} | alloc_err={s['alloc_failures']} | fault_err={s['page_fault_failures']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
