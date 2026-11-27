# Architecture — MEGA RAM GAMING CLUSTER

## 1. Planned Topology vs. Honest Memory Semantics

Target production topology:
- **1 Main Gaming Host** (`16 GB` physical RAM, GPU, Desktop + RDP/Sunshine, Coordinator + NBD Bridge)
- **9 Remote Memory Nodes** (`16 GB` physical RAM each, running `megaram-node` over private WireGuard/LAN)
- **Total cluster physical RAM**: `10 × 16 GB = 160 GB` across all machines.

### Critical Distinction Between Memory Tiers

**160 GB across 10 networked servers is NOT 160 GB of fast application RAM on the gaming host.** Every tier has fundamentally different latency, bandwidth, and failure semantics:

| Tier | What It Actually Is | Typical Latency | Typical Bandwidth | Safe for Active Frame Loop? |
|---|---|---|---|---|
| **1. Physical Local RAM** | Host DRAM (`MemTotal` in `/proc/meminfo`) | ~50–100 ns | ~15–50 GB/s | **Yes** |
| **2. Available Fast App RAM** | `MemAvailable` on the gaming host | ~50–100 ns | ~15–50 GB/s | **Yes (Actual fast gaming budget)** |
| **3. Local Compressed RAM (`zram`/`zswap`)** | LZ4/Zstd compressed pages inside host DRAM | ~1–10 µs | ~2–8 GB/s | Mostly yes (minor CPU overhead) |
| **4. Remote RAM Pool (`megaram-node`)** | Unallocated RAM/tmpfs exported by connected nodes over TCP | ~0.2–2 ms (1–10GbE) / higher on 100MbE | ~12 MB/s (100MbE) to ~1.1 GB/s (10GbE) | **No for hot textures/physics; usable for cold assets/OOM avoidance** |
| **5. Network-Backed Swap (`/dev/nbd0`)** | Linux virtual memory swap pages routed through Coordinator NBD server -> nodes | ~0.5–10+ ms | Bounded by NIC + TCP stack | **Cold background/idle pages only** |
| **6. Virtual Memory** | Host `Physical RAM + Local Swap + NBD/PagedArena Capacity` | Tier-dependent | Tier-dependent | Addressable space != fast RAM |

## 2. System Components

```
+-------------------------------------------------------------------+
|                   MAIN GAMING HOST (16 GB target)                 |
|                                                                   |
|  [ Game / OpenGL / Proton / App ]                                 |
|         |                         |                               |
|         v                         v                               |
|  Local DRAM + zswap       PagedArena (User-Space)                 |
|         |                         |                               |
|         v (root, approved)        |                               |
|  Linux Kernel nbd (/dev/nbd0)     |                               |
|         |                         |                               |
|         +------------+------------+                               |
|                      v                                            |
|         [ MemoryCoordinator (:19000 / HTTP :18080 / NBD :10809) ] |
|          - Node registry & heartbeats                             |
|          - HMAC-SHA256 frame auth & CRC32 integrity               |
|          - Striped placement & optional replica_factor=2          |
|          - Graceful drain migration & watchdog recovery           |
+----------------------+--------------------------------------------+
                       | Private WireGuard / LAN TCP
      +----------------+----------------+----------------+
      v                v                v                v
 [node-01]        [node-02]   ...  [node-08]        [node-09]
 (16 GB RAM)      (16 GB RAM)      (16 GB RAM)      (16 GB RAM)
```

## 3. Failure & Disconnection Design

1. **Graceful Node Disconnect (`SIGTERM` / `megaram drain <node_id>`)**:
   - Node enters `DRAINING` state, refuses new writes, and notifies Coordinator (`DRAIN_REQUEST`).
   - Coordinator reads every page stored on that node and migrates it to surviving online nodes (or an optional local emergency spill directory) before acknowledging disconnect.
2. **Abrupt Node Crash / Network Cut**:
   - Coordinator's heartbeat watchdog marks the node `OFFLINE` after `heartbeat_timeout_s`.
   - If `replica_factor >= 2`, surviving replica copies are promoted automatically with **0 lost pages**.
   - If `replica_factor == 1` (maximum capacity, zero redundancy), Coordinator cleanly drops lost directory mappings, increments `lost_pages`, and returns explicit read-fault errors (`EIO` on NBD, `RemotePageFaultError` on `PagedArena`) instead of hanging or crashing surviving nodes.
3. **Kernel Swap Deadlock Prevention**:
   - Raw network swap without local buffering can deadlock Linux direct reclaim when TCP socket buffers cannot allocate memory.
   - `scripts/start_network_swap.sh` enables `zswap` front-caching (`max_pool_percent=25`), requires explicit user confirmation, backs up `/etc/fstab` and `sysctl` first, and uses timeout-bounded `nbd-client -t 10`.
