# Troubleshooting Guide

## 1. `sudo` Password Required / Package Installation Fails
- Run system setup scripts explicitly with `sudo`:
  ```bash
  sudo ./scripts/install_host.sh
  ```
- If `apt-get` reports broken dependencies: `sudo apt --fix-broken install` and retry.

## 2. Node Fails to Register with Coordinator
- Check `MEGARAM_SECRET` matches identically on coordinator and node (`/etc/megaram/megaram.env`).
- Verify private network reachability (`nc -zv <coordinator_ip> 19000`) and UFW rules (`sudo ufw status verbose`).
- Check coordinator logs (`journalctl -u megaram-coordinator -f` or `.runtime/coordinator.log`).

## 3. System Freezes or Hangs During Network Swap (`D`-State)
- Cause: Kernel direct reclaim ran out of local RAM while allocating TCP buffers to swap out over `/dev/nbd0`.
- Prevention & Fix:
  1. Ensure `zswap` front-cache is enabled (`cat /sys/module/zswap/parameters/enabled` -> `Y`).
  2. Cap game cgroup memory or avoid loading assets vastly exceeding physical DRAM on slow 100 Mbps links.
  3. Detach cleanly when responsive: `sudo ./scripts/stop_and_uninstall.sh`.

## 4. XRDP Black Screen or Slow Software Rendering
- Verify user `.xsession` exists (`echo "startxfce4" > ~/.xsession`) and you are not simultaneously logged into the same X11 local desktop session on `:0` with conflicting session locks.
- Check `~/.xorgxrdp.*.log` for `glamor_init ok`.
- On **NVIDIA GPUs**: `xorgxrdp` Glamor is unsupported with proprietary drivers; install **LizardByte Sunshine** + **Moonlight** for hardware-accelerated GPU streaming.

## 5. Vulkan / Proton Games Fail to Launch
- On **Intel HD Graphics 2000 (SNB GT1)** or legacy GPUs: Sandy Bridge hardware lacks Vulkan support (`vulkaninfo` fails); only native OpenGL (`<= 3.3`) or WineD3D OpenGL games can run.
- On **NVIDIA T4**: Verify NVIDIA vWS/GRID driver is installed (`nvidia-smi` shows driver & WDDM/GLX/Vulkan ICD) and a virtual display is active.
