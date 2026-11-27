# Gaming & GPU Compatibility Guide

## 1. Inspected Local Host Hardware vs. Target NVIDIA T4 Hardware

### Local Inspected Machine (`Pratham-desktop`)
- **OS**: Zorin OS 18.1 (Ubuntu 24.04 `noble` base, kernel `7.0.0-44-generic` x86_64)
- **CPU**: Intel Core i3-2120 @ 3.30 GHz (2 physical cores / 4 threads, Sandy Bridge)
- **RAM**: 5.67 GiB physical DRAM (`~1.6–2.4 GiB` available under desktop session) + `2.0 GiB` `/swapfile`
- **GPU**: **Intel HD Graphics 2000 (SNB GT1)** integrated graphics (`i915` kernel driver, Mesa `25.2.8`)
  - **OpenGL**: 3.3 Core / Compatibility, OpenGL ES 3.0 (hardware-accelerated)
  - **Vulkan**: **Not supported** by Sandy Bridge HD 2000 hardware (`vulkaninfo` absent; DXVK / VKD3D-Proton cannot run)
  - **Wine / Proton**: `wine-10.0` is installed, limited to OpenGL `<= 3.3` via WineD3D (DirectX 9 / older indie titles only)
  - **Display / Audio / Input**: HDMI-1 `1366x768 @ 59.79 Hz` (max `1920x1080`), PipeWire PulseAudio (`alsa_output.usb-CSCTEK...` + HDMI audio), `/dev/input/event*`
- **Network**: Single NIC `enp2s0` (`100 Mbps` full-duplex = `~12.5 MB/s` max)

### Target Production Server GPU (NVIDIA T4, if available)
An **NVIDIA T4** is a Turing-generation **datacenter inference/virtual workstation GPU** (16 GB GDDR6, no physical display ports), **not** a consumer GeForce gaming card:
1. **Driver & License Requirement**:
   - Standard headless Tesla/Compute drivers often expose CUDA only or put the card in TCC/headless mode without DirectX/Vulkan presentation.
   - Full DirectX 12 (Feature Level 12_1) and Vulkan presentation on cloud/virtualized T4s requires **NVIDIA RTX Virtual Workstation (vWS, formerly GRID)** drivers and a valid vWS license (or cloud provider GRID-enabled image).
2. **Virtual Display Requirement**:
   - Because T4 has no HDMI/DP outputs, headless Linux/Windows VMs must configure a virtual display topology (or dummy Xorg `ConnectedMonitor` / vWS virtual display) so DirectX/Vulkan swapchain creation succeeds.
3. **Gaming Performance Expectations**:
   - T4 is 70W low-profile (~RTX 2060 compute tier minus higher boost clocks and consumer display engine; weak ray-tracing throughput).
   - **Why 10 T4s across 10 servers do NOT combine into 10x game FPS**: Consumer games do not scale across 10 network-separated GPUs (`NVLink`/`SLI` does not exist over Ethernet, and modern DX12/Vulkan games run on a single primary GPU). The 9 remote servers can only contribute backup storage/memory pools, not extra GPU rendering power!

## 2. Game Compatibility Checklist

Before attempting to launch a title on the main gaming host:
1. Verify OpenGL / Vulkan support (`glxinfo -B`, `vulkaninfo --summary`).
2. Verify hardware rendering is active (renderer is **not** `llvmpipe`, `softpipe`, or `Microsoft Basic Render Driver`).
3. Verify an active X11/Wayland display or virtual display output exists (`xrandr --query`).
4. Verify PipeWire/PulseAudio sink and controller (`/dev/input/js*` or `event*`) permissions.
5. Keep active hot game assets (VRAM + active scene working set) inside **local physical DRAM + VRAM**; rely on network-backed memory only as an OOM safety net for background OS pages or cold zone assets.
