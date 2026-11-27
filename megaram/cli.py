"""Unified CLI for MEGA RAM GAMING CLUSTER."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.request
from typing import Optional

from .coordinator import MemoryCoordinator
from .http_node import HttpMemoryNodeServer
from .memory_tier import inspect_host_capabilities
from .monitor import MonitorHTTPServer
from .nbd_server import DistributedNBDServer
from .node import MemoryNodeServer


def _configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def _read_secret(secret_env: Optional[str]) -> Optional[bytes]:
    if not secret_env:
        return None
    val = os.environ.get(secret_env, "").strip()
    return val.encode("utf-8") if val else None


def cmd_inspect(_args: argparse.Namespace) -> int:
    print(json.dumps(inspect_host_capabilities(), indent=2))
    return 0


def cmd_coordinator(args: argparse.Namespace) -> int:
    secret = _read_secret(args.secret_env)
    coord = MemoryCoordinator(
        listen_host=args.host,
        listen_port=args.port,
        heartbeat_timeout_s=args.heartbeat_timeout,
        replica_factor=args.replicas,
        secret=secret,
        spill_dir=args.spill_dir,
    )
    coord.start()
    monitor = MonitorHTTPServer(coord, host=args.http_host, port=args.http_port)
    monitor.start()

    nbd: Optional[DistributedNBDServer] = None
    if args.enable_nbd:
        nbd = DistributedNBDServer(
            coordinator=coord,
            listen_host=args.nbd_host,
            listen_port=args.nbd_port,
            export_name=args.nbd_export,
            export_size_bytes=args.nbd_size_mb * 1024 * 1024,
            page_size=args.page_size,
        )
        nbd.start()

    stop_ev = threading.Event()

    def _sig(_s, _f) -> None:
        stop_ev.set()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    try:
        while not stop_ev.is_set():
            time.sleep(0.3)
    finally:
        if nbd is not None:
            nbd.stop()
        monitor.stop()
        coord.stop()
    return 0


def cmd_node(args: argparse.Namespace) -> int:
    secret = _read_secret(args.secret_env)
    node = MemoryNodeServer(
        node_id=args.node_id,
        listen_host=args.host,
        listen_port=args.port,
        advertise_host=args.advertise_host,
        coordinator_host=args.coordinator_host,
        coordinator_port=args.coordinator_port,
        capacity_bytes=args.capacity_mb * 1024 * 1024,
        heartbeat_interval_s=args.heartbeat_interval,
        secret=secret,
        backing=args.backing,
        simulated=args.simulated,
    )
    node.serve_forever_with_signals()
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    url = f"http://{args.http_host}:{args.http_port}/status"
    with urllib.request.urlopen(url, timeout=5) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if args.json:
        print(json.dumps(data, indent=2))
        return 0
    h = data["memory_tiers"]["human"]
    t = data["telemetry"]
    print(f"=== {data['project']} (uptime {data['uptime_s']}s) ===")
    print(f"Physical DRAM       : {h['physical_ram_gib']} GiB")
    print(f"Available Fast DRAM : {h['available_local_ram_gib']} GiB")
    print(f"Local Swap          : {h['local_swap_gib']} GiB")
    print(f"Network Swap        : {h['network_swap_gib']} GiB")
    print(f"Remote Pool         : {h['remote_pool_used_mib']} / {h['remote_pool_capacity_mib']} MiB (simulated={data['memory_tiers']['remote_pool_simulated']})")
    print(f"Effective Fast RAM  : {h['effective_fast_app_ram_gib']} GiB")
    print(f"Nodes Online        : {data['nodes_online']} / {data['nodes_total']}")
    print(f"Pages Tracked       : {data['pages_tracked']} (put={t['put_ops']}, get={t['get_ops']}, migrations={t['migrations']}, lost={t['lost_pages']})")
    print(f"RTT avg / p95       : {t['avg_rtt_ms']} / {t['p95_rtt_ms']} ms")
    for n in data["nodes"]:
        print(
            f"  - {n['node_id']:12s} {n['status']:8s} {n['host']}:{n['port']} "
            f"used={n['used_bytes']//(1024*1024)}/{n['capacity_bytes']//(1024*1024)} MiB pages={n['pages_stored']}"
        )
    return 0


def cmd_drain(args: argparse.Namespace) -> int:
    url = f"http://{args.http_host}:{args.http_port}/nodes/{args.node_id}/drain"
    req = urllib.request.Request(url, method="POST", data=b"{}")
    with urllib.request.urlopen(req, timeout=30) as resp:
        print(resp.read().decode("utf-8"))
    return 0


def cmd_http_node(args: argparse.Namespace) -> int:
    secret_raw = _read_secret(args.secret_env)
    auth_token = secret_raw.decode("utf-8", errors="ignore") if secret_raw else None
    node = HttpMemoryNodeServer(
        node_id=args.node_id,
        listen_host=args.host,
        listen_port=args.port,
        capacity_bytes=args.capacity_mb * 1024 * 1024,
        backing=args.backing,
        auth_token=auth_token,
        simulated=args.simulated,
    )
    node.serve_forever_with_signals()
    return 0


def cmd_attach_http(args: argparse.Namespace) -> int:
    from urllib.parse import urlparse

    parsed = urlparse(args.url)
    transport = parsed.scheme or "https"
    host = parsed.hostname or args.url
    port = parsed.port or (443 if transport == "https" else 80)
    extra_headers: dict[str, str] = {}
    if args.github_token_env:
        tok = os.environ.get(args.github_token_env, "").strip()
        if tok:
            extra_headers["X-Github-Token"] = tok
    payload = {
        "node_id": args.node_id,
        "host": host,
        "port": port,
        "transport": transport,
        "capacity_bytes": args.capacity_mb * 1024 * 1024,
        "backing": "ram",
        "simulated": args.simulated,
        "extra_headers": extra_headers,
    }
    url = f"http://{args.http_host}:{args.http_port}/nodes/register"
    req = urllib.request.Request(
        url,
        method="POST",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        print(resp.read().decode("utf-8"))
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="megaram", description="MEGA RAM GAMING CLUSTER CLI")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    p_insp = sub.add_parser("inspect", help="Inspect host hardware, GPU, NICs, and honest memory tiers")
    p_insp.set_defaults(func=cmd_inspect)

    p_coord = sub.add_parser("coordinator", help="Start central memory coordinator + HTTP dashboard + optional NBD export")
    p_coord.add_argument("--host", default="0.0.0.0")
    p_coord.add_argument("--port", type=int, default=19000)
    p_coord.add_argument("--http-host", default="127.0.0.1")
    p_coord.add_argument("--http-port", type=int, default=18080)
    p_coord.add_argument("--heartbeat-timeout", type=float, default=6.0)
    p_coord.add_argument("--replicas", type=int, default=1)
    p_coord.add_argument("--spill-dir", default=None)
    p_coord.add_argument("--secret-env", default="MEGARAM_SECRET")
    p_coord.add_argument("--enable-nbd", action="store_true")
    p_coord.add_argument("--nbd-host", default="127.0.0.1")
    p_coord.add_argument("--nbd-port", type=int, default=10809)
    p_coord.add_argument("--nbd-export", default="megaram0")
    p_coord.add_argument("--nbd-size-mb", type=int, default=1024)
    p_coord.add_argument("--page-size", type=int, default=65536)
    p_coord.set_defaults(func=cmd_coordinator)

    p_node = sub.add_parser("node", help="Start a remote memory node daemon")
    p_node.add_argument("--node-id", required=True)
    p_node.add_argument("--host", default="0.0.0.0")
    p_node.add_argument("--port", type=int, default=19101)
    p_node.add_argument("--advertise-host", default=None)
    p_node.add_argument("--coordinator-host", default="127.0.0.1")
    p_node.add_argument("--coordinator-port", type=int, default=19000)
    p_node.add_argument("--capacity-mb", type=int, default=256)
    p_node.add_argument("--heartbeat-interval", type=float, default=2.0)
    p_node.add_argument("--backing", choices=["ram", "tmpfs"], default="ram")
    p_node.add_argument("--simulated", action="store_true")
    p_node.add_argument("--secret-env", default="MEGARAM_SECRET")
    p_node.set_defaults(func=cmd_node)

    p_status = sub.add_parser("status", help="Query coordinator status")
    p_status.add_argument("--http-host", default="127.0.0.1")
    p_status.add_argument("--http-port", type=int, default=18080)
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=cmd_status)

    p_drain = sub.add_parser("drain", help="Gracefully drain a node via HTTP API")
    p_drain.add_argument("node_id")
    p_drain.add_argument("--http-host", default="127.0.0.1")
    p_drain.add_argument("--http-port", type=int, default=18080)
    p_drain.set_defaults(func=cmd_drain)

    p_http_node = sub.add_parser("http-node", help="Run HTTP/HTTPS memory supporter node (for Codespaces / NAT)")
    p_http_node.add_argument("--node-id", required=True)
    p_http_node.add_argument("--host", default="0.0.0.0")
    p_http_node.add_argument("--port", type=int, default=19180)
    p_http_node.add_argument("--capacity-mb", type=int, default=12288)
    p_http_node.add_argument("--backing", choices=["ram", "tmpfs"], default="ram")
    p_http_node.add_argument("--simulated", action="store_true")
    p_http_node.add_argument("--secret-env", default="MEGARAM_SECRET")
    p_http_node.set_defaults(func=cmd_http_node)

    p_attach = sub.add_parser("attach-http", help="Attach a remote HTTP/HTTPS supporter node to Coordinator")
    p_attach.add_argument("--node-id", required=True)
    p_attach.add_argument("--url", required=True, help="e.g. https://<codespace>-19180.app.github.dev")
    p_attach.add_argument("--capacity-mb", type=int, default=12288)
    p_attach.add_argument("--github-token-env", default=None)
    p_attach.add_argument("--http-host", default="127.0.0.1")
    p_attach.add_argument("--http-port", type=int, default=18080)
    p_attach.add_argument("--simulated", action="store_true")
    p_attach.set_defaults(func=cmd_attach_http)

    args = parser.parse_args(argv)
    _configure_logging(args.verbose)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
