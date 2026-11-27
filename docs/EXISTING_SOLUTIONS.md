# Research & Evaluation of Existing Solutions

Before building custom tooling for **MEGA RAM GAMING CLUSTER**, we evaluated existing open-source projects, Linux/Windows kernel subsystems, and remote desktop / game-streaming stacks.

## 1. Remote Memory, Distributed Shared Memory (DSM), & Network Swap

| Project / Technology | Mechanism | Maintained / Status | Practicality for Commodity TCP Gaming Host |
|---|---|---|---|
| **[NetworkBlockDevice/nbd](https://github.com/NetworkBlockDevice/nbd)** (`nbd-server` / `nbd-client`) | Kernel `nbd` block device over TCP + `swapon` | Actively maintained; shipped in Ubuntu/Debian repos | **High (for spill/swap)**: Zero custom kernel modules needed (`nbd.ko` ships in mainline Linux). Risk: abrupt disconnect of raw `nbd-server` breaks active swap unless fronted by a redundant coordinator or `zswap`. |
| **nbdkit** (`--swap` / `memory` / `file`) | Userspace NBD server with `mlockall(2)` `--swap` safety flag | Actively maintained (`1.36.x` in Ubuntu 24.04) | **High**: Clean modular NBD backend; `--swap` avoids server-side swap deadlock when exporting RAM/files. |
| **[SymbioticLab/Infiniswap](https://github.com/SymbioticLab/Infiniswap)** | RDMA-based decentralized memory paging | Academic research (NSDI '17) | **Low here**: Requires RDMA NICs (InfiniBand / RoCEv2) and older kernel modules; does not run on standard 100M/1G/10G Ethernet without RDMA hardware. |
| **[fastswap/fastswap](https://github.com/fastswap/fastswap)** | Kernel swap patches + RDMA far memory | Research prototype (EuroSys '20, Linux 4.11 patches) | **Low**: Invasive out-of-tree kernel patches tied to legacy kernels and RDMA. |
| **[uclasystem/hermit](https://github.com/uclasystem/hermit)** | Asynchronous RDMA swap subsystem | Research (NSDI '23) | **Low**: Requires custom kernel & RDMA fabric. |
| **[SymbioticLab/Leap](https://github.com/SymbioticLab/Leap)** | Majority-based swap prefetcher over RDMA | Research (USENIX ATC '20) | **Low**: Custom kernel prefetch patches + RDMA. |
| **[AIFM-sys/AIFM](https://github.com/AIFM-sys/AIFM)** | C++ far-memory pointers/containers | Research (OSDI '20) | **Not applicable to closed-source games**: Requires rewriting applications in C++ using AIFM smart pointers. |
| **[blakecaldwell/fluidmem](https://github.com/blakecaldwell/fluidmem)** | KVM + `userfaultfd` VM memory disaggregation | Research prototype | **Moderate for VMs**: Requires KVM + privileged `userfaultfd` + key-value backend; adds VM hypervisor overhead. |
| **Linux `zram` & `zswap`** | Compressed in-RAM swap device (`zram`) or front-cache (`zswap`) | Upstream Linux kernel | **Essential buffer**: Absorbs hot swapped pages in local compressed RAM before hitting slow TCP network swap. |
| **NVMe-oF TCP (`nvme-tcp` + [linux-nvme/nvme-cli](https://github.com/linux-nvme/nvme-cli) / [spdk/spdk](https://github.com/spdk/spdk))** | NVMe over Fabrics over TCP | Upstream Linux (`nvme_tcp.ko`) | **Moderate-High on 10GbE+**: Faster block path than NBD on multi-queue 10GbE+ NICs, requires root + target setup (`nvmet`). |
| **CXL Memory Pooling / [multikernel/daxfs](https://github.com/multikernel/daxfs)** | Hardware cache-coherent PCIe/CXL memory switches | Emerging enterprise hardware | **Unavailable on commodity VMs/desktops**: Requires physical CXL 2.0/3.0 servers and switches. |
| **Classic SSI (`openMosix`, `Kerrighed`, `ScaleMP`)** | Single System Image kernel clustering | Historic / discontinued (`openMosix` closed 2008; `ScaleMP` commercial) | **Not practical**: Obsolete kernels or commercial-only appliances. |
| **Windows Virtual Memory / Pagefile over iSCSI** | Windows `pagefile.sys` on iSCSI target | Built-in Windows feature | **Strongly discouraged for gaming**: Network stall causes severe DirectX texture-streaming hitches, BSOD/dump hazards if target drops. Keep `pagefile.sys` on local NVMe/SSD. |

## 2. Remote Desktop & GPU Gaming Streaming

| Project | Protocol / Transport | GPU Acceleration | Verdict for Gaming |
|---|---|---|---|
| **[neutrinolabs/xrdp](https://github.com/neutrinolabs/xrdp) + `xorgxrdp`** | Microsoft RDP (`3389/tcp`) | **Glamor** works on Mesa Intel (`i915`) and AMD (`amdgpu`); **breaks/falls back to software on proprietary NVIDIA drivers** | Works for desktop access & light OpenGL on Intel/AMD when `--enable-glamor` + `DRMAllowList` are configured. Not ideal for high-FPS 3D gaming over WAN. |
| **Windows Native RDP** | Microsoft RDP | Uses *Microsoft Remote Display Adapter* by default; DirectX/Vulkan often fail or fall back to CPU | Poor for 3D games unless paired with GPU-capture streamer. |
| **[LizardByte/Sunshine](https://github.com/LizardByte/Sunshine) + Moonlight** | Hardware video stream (NVENC / VAAPI / QuickSync over UDP) | **Full native GPU + hardware encode** | **Recommended for real 3D gaming**: Pair XRDP (for initial session management/admin) with Sunshine + Moonlight (for 60+ FPS low-latency game video/audio/controller streaming). |
| **[VirtualGL/virtualgl](https://github.com/VirtualGL/virtualgl) + TurboVNC** | Intercepts GLX/OpenGL calls and streams frames | Full OpenGL 3D GPU acceleration | Best for workstation CAD/Blender; less suited for FPS mouse-capture and anti-cheat games. |
| **`x11vnc`** | VNC framebuffer polling | CPU software screen scrape | Unusable for gaming (single-digit FPS). |

## 3. Conclusion for MEGA RAM GAMING CLUSTER

1. **No custom kernel module is warranted or safe** for commodity nodes.
2. **Two complementary layers give the safest practical architecture**:
   - **OS Swap Layer (Requires root + explicit approval)**: Coordinator exports a **standard Newstyle NBD endpoint** (`10809/tcp`) striped across all connected `megaram-node` servers, fronted by local `zswap`/`zram` to mitigate network latency and TCP reclaim deadlocks.
   - **User-Space Paged Arena (`PagedArena`)**: Works **100% rootlessly** on any Linux machine (no `userfaultfd` privilege or kernel module needed) for custom/instrumented workloads, benchmarks, graceful node draining, and replica-backed failover.
3. **Honest Physics Constraint**: Network memory over TCP (especially 100 Mbps = ~12.5 MB/s or 1 Gbps = ~125 MB/s) is **3–4 orders of magnitude slower** than local DDR3/DDR4/DDR5 RAM (~15–50 GB/s). It can **prevent OOM crashes** for cold assets, NOT turn 16 GB RAM into 160 GB of fast gaming RAM.
