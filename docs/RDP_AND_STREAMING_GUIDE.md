# RDP & Low-Latency Game Streaming Guide

## 1. Reality Check: RDP vs. Hardware-Accelerated Gaming

| OS / Stack | What Works Over Standard RDP | Critical Gaming Limitation |
|---|---|---|
| **Linux (`xrdp` + `xorgxrdp` Glamor)** | Desktop (`xfce4` / Zorin Lite), terminal, admin tools, and Mesa OpenGL 2D/3D on **Intel (`i915`)** and **AMD (`amdgpu`)** when `DRMAllowList` is configured. | **Proprietary NVIDIA drivers do NOT work with `xorgxrdp` Glamor** (often black screen or CPU `llvmpipe` fallback). Also RDP over TCP adds high frame latency on fast 3D games. |
| **Windows (Built-in RDP)** | Smooth desktop, NLA authentication, audio/clipboard redirection. | Native RDP uses *Microsoft Remote Display Adapter* and frequently breaks or software-renders DirectX/Vulkan games unless GPU redirection policies + modern encoding are active. |

**Recommended Production Pattern**:
- Use **XRDP (Linux)** or **Windows RDP** (strictly over WireGuard/SSH tunnel, never exposed directly on `0.0.0.0` to the public internet) for login, desktop management, and cluster administration.
- For high-FPS GPU-accelerated 3D games (especially on an NVIDIA T4 vWS host), layer **[LizardByte/Sunshine](https://github.com/LizardByte/Sunshine)** on the host + **Moonlight** on your client device over the same private VPN!

## 2. Linux Setup (`xrdp` + `xorgxrdp` Glamor)

1. Install packages and back up existing configs:
   ```bash
   sudo ./scripts/install_host.sh
   ```
2. Configure XRDP securely (binds to `127.0.0.1` by default for SSH/VPN tunneling, restricts UFW to private subnet, enables Intel/AMD Glamor):
   ```bash
   sudo ./scripts/setup_rdp_linux.sh 10.10.0.0/24 127.0.0.1
   ```
3. **Never create weak passwords**: Ensure your Linux user has a strong password (`passwd`) or SSH key + tunnel.
4. Connect safely via SSH local tunnel from your client PC:
   ```bash
   ssh -L 3389:127.0.0.1:3389 <username>@<main-host-ip>
   ```
   Then point your RDP client (`Remmina`, `xfreerdp`, or Windows `mstsc.exe`) to `127.0.0.1:3389`.
5. **Audio & Input over XRDP**:
   - Modern Ubuntu/Zorin uses PipeWire (`pipewire-pulse`). For RDP audio redirection on Ubuntu 24.04+, install `pipewire-module-xrdp` if packaged for your release, or route audio via Moonlight/Sunshine when gaming.
   - Standard mouse/keyboard input works natively over RDP; USB gamepads require Moonlight/Sunshine or VirtualHere/USBIP passthrough.

## 3. Windows Gaming Host Setup

Run an elevated PowerShell terminal on the Windows main host:
```powershell
.\scripts\setup_rdp_windows.ps1 -AllowedSubnet "10.10.0.0/24"
```
This enables RDP with **Network Level Authentication (NLA)**, creates a subnet-scoped firewall rule, and validates that `pagefile.sys` remains on fast local storage rather than iSCSI.
