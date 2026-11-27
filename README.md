# MEGA RAM GAMING CLUSTER

A distributed memory pooling, network-backed swap, NBD block bridge, and remote gaming host toolkit designed to connect a central gaming host (`16 GB` target) with up to 9 memory-contributing servers (`16 GB` each = `160 GB` total cluster physical RAM) over a private network, with remote desktop (`xrdp` / Windows RDP) and low-latency GPU game-streaming (`Sunshine` + `Moonlight`) automation.

> **Important Engineering Reality Notice**
> Network-backed memory over TCP/IP (`100 Mbps`–`10 Gbps` Ethernet) is **orders of magnitude slower** than local system DRAM (`15–50 GB/s`, `~50–100 ns`). Remote memory **cannot** replace local RAM or GPU VRAM for high-FPS active frame loops, and **cannot** combine 10 remote NVIDIA T4 GPUs into 10x single-game rendering performance. Instead, this system:
> 1. **Prevents Out-of-Memory (OOM) crashes** when cold/background memory or large open-world assets exceed local physical RAM.
> 2. **Clearly separates memory tiers** (Physical DRAM, Available Fast App RAM, Local Compressed Swap, Remote RAM Pool, Network Swap, and Virtual Address Space) without misrepresenting 160 GB of cluster RAM as 160 GB of fast gaming RAM.
> 3. **Handles node disconnections safely** via graceful `DRAIN_REQUEST` page migration and optional `replica_factor=2` failover without crashing surviving nodes.

---

## Repository Structure

```text
mega-ram-gaming-cluster/
├── configs/
│   ├── cluster.example.json          # Target 1+9 node (160 GB) cluster topology
│   ├── local-sim.json                # Safe rootless multi-container local simulation
│   ├── systemd/                      # Service units for coordinator, node, and NBD swap
│   └── xrdp/                         # Glamor GPU acceleration & secure XRDP configs
├── docker/
│   └── Dockerfile.node               # Minimal Alpine + Python container for memory nodes/coordinator
├── docs/
│   ├── ARCHITECTURE.md               # Memory tiers, wire protocol, failover & deadlock design
│   ├── EXISTING_SOLUTIONS.md         # Research on NBD, nbdkit, Infiniswap, Fastswap, Hermit, AIFM, Leap, FluidMem, zswap, Sunshine, xrdp
│   ├── GAMING_AND_GPU_COMPATIBILITY.md
│   ├── RDP_AND_STREAMING_GUIDE.md
│   ├── SECURITY.md
│   └── TROUBLESHOOTING.md
├── megaram/
│   ├── protocol.py                   # Framed binary TCP protocol (CRC32 + optional HMAC-SHA256)
│   ├── memory_tier.py                # Honest OS + cluster memory tier & capability inspector
│   ├── node.py                       # Remote memory node server (RAM / tmpfs slab store + drain)
│   ├── coordinator.py                # Central coordinator (registry, striping, replication, drain)
│   ├── nbd_server.py                 # Standard NBD Newstyle TCP server backed by Coordinator
│   ├── pager.py                      # Rootless user-space PagedArena (LRU RAM cache + remote paging)
│   ├── monitor.py                    # Stdlib HTTP JSON & live HTML dashboard (:18080)
│   ├── http_node.py                  # NAT-friendly HTTP/HTTPS memory supporter node (:19180)
│   └── cli.py                        # `python3 -m megaram` CLI
├── scripts/
│   ├── check_prereqs.sh              # Inspects OS, CPU, RAM, GPU, NIC speed, privileges, tools
│   ├── backup_memory_config.sh       # Backs up /etc/fstab, /proc/swaps, sysctl, /etc/xrdp
│   ├── install_host.sh               # Installs main host dependencies (sudo)
│   ├── install_node.sh               # Installs memory node dependencies (sudo)
│   ├── setup_rdp_linux.sh            # Configures secure XRDP + Intel/AMD Glamor + UFW (sudo)
│   ├── setup_rdp_windows.ps1         # Configures Windows NLA RDP + firewall + pagefile audit
│   ├── start_network_swap.sh         # Risk-gated kernel NBD swap attachment (`zswap` + `/dev/nbd0`)
│   ├── stop_and_uninstall.sh         # Safely detaches swap, disables services, restores backups
│   ├── start_cluster_local_sim.sh    # Launches 9 Docker memory nodes + coordinator locally (rootless)
│   ├── stop_cluster_local_sim.sh     # Gracefully stops local Docker simulation
│   ├── healthcheck.sh                # Verifies coordinator, online nodes, OpenGL, and XRDP
│   └── status.sh                     # Prints cluster memory tier breakdown
├── benchmarks/
│   ├── gl_game_workload.py           # Real X11/GLX OpenGL 3D world-streaming benchmark
│   ├── run_gaming_benchmark.py       # Compares Scenarios A (local), B (remote), C (disconnects)
│   └── network_memory_microbench.py  # Measures page PUT/GET latency & throughput
└── tests/
    ├── test_protocol_and_cluster.py
    └── test_pager_and_disconnection.py
```

---

## Quick Start

### 1. Inspect Your Hardware & Prerequisites

```bash
./scripts/check_prereqs.sh
python3 -m megaram inspect
```

### 2. Run Automated Tests

```bash
python3 -m unittest discover -s tests -v
```

### 3. Rootless Multi-Node Local Cluster Simulation (Docker, 9 Nodes)

Simulates a 1-coordinator + 9-node networked cluster on an isolated Docker bridge (`172.29.0.0/24`) without requiring `sudo` or kernel swap modifications:

```bash
./scripts/start_cluster_local_sim.sh 9 64 2
./scripts/healthcheck.sh
# View live dashboard at http://127.0.0.1:18080/
```

Benchmark OpenGL 3D asset streaming across Scenarios A (local RAM only), B (network-backed remote memory), and C (graceful & abrupt node disconnects):

```bash
vblank_mode=0 python3 -m benchmarks.run_gaming_benchmark \
  --docker-url http://127.0.0.1:18080/status \
  --chunks 96 --local-budget-mb 32 --frames 96
```

Tear down cleanly:

```bash
./scripts/stop_cluster_local_sim.sh
```

### 4. Production Multi-Machine Deployment (Requires `sudo` & Private Network / WireGuard)

On the **Main Gaming Host**:
```bash
sudo ./scripts/install_host.sh
# Set a strong random MEGARAM_SECRET in /etc/megaram/megaram.env (openssl rand -hex 32)
sudo ./scripts/setup_rdp_linux.sh 10.10.0.0/24 127.0.0.1
sudo systemctl enable --now megaram-coordinator
```

On each of the **9 Memory Nodes**:
```bash
sudo ./scripts/install_node.sh <coordinator_private_ip> <this_node_private_ip> 14336
# Copy matching MEGARAM_SECRET into /etc/megaram/megaram.env
sudo systemctl enable --now megaram-node
```

Optional kernel-level NBD swap (reads risk warning and requires explicit `YES` confirmation):
```bash
sudo ./scripts/start_network_swap.sh 127.0.0.1 10809 megaram0 /dev/nbd0 10
```

### 5. Attaching NAT-Forwarded HTTP/HTTPS Supporter Nodes (e.g., 2× 16 GB GitHub Codespaces)

On remote containers behind NAT (like GitHub Codespaces via `.devcontainer/devcontainer.json`):
```bash
python3 -m megaram http-node --node-id cs-node-01 --port 19180 --capacity-mb 12288
```
On the main coordinator host (with GitHub token kept in an env var, never in files):
```bash
python3 -m megaram attach-http \
  --node-id cs-node-01 \
  --url https://<codespace-name>-19180.app.github.dev \
  --capacity-mb 12288 \
  --github-token-env GH_TOKEN
```

Safe stop & rollback:
```bash
sudo ./scripts/stop_and_uninstall.sh
```

---

## Documentation Index

- [Architecture & Memory Tiers](docs/ARCHITECTURE.md)
- [Research & Evaluation of Existing Solutions](docs/EXISTING_SOLUTIONS.md)
- [Gaming & GPU Compatibility (NVIDIA T4 vs. Consumer GPUs vs. Integrated Intel)](docs/GAMING_AND_GPU_COMPATIBILITY.md)
- [RDP & Low-Latency Game Streaming](docs/RDP_AND_STREAMING_GUIDE.md)
- [Security Guide](docs/SECURITY.md)
- [Troubleshooting Guide](docs/TROUBLESHOOTING.md)
