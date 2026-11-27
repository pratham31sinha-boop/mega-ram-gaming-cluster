"""Honest memory-tier inspection and capacity accounting.

Separates physical DRAM, available local RAM, local swap, network-backed swap,
remote memory pool capacity, virtual address space, and effective usable app RAM
without inflating network swap into fake physical RAM.
"""

from __future__ import annotations

import glob
import os
import platform
import shutil
import subprocess
from dataclasses import asdict, dataclass
from typing import Any, Optional


def _read_proc_meminfo() -> dict[str, int]:
    info: dict[str, int] = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if ":" not in line:
                    continue
                key, rest = line.split(":", 1)
                parts = rest.strip().split()
                if parts and parts[0].isdigit():
                    val = int(parts[0])
                    if len(parts) > 1 and parts[1].lower() == "kb":
                        val *= 1024
                    info[key] = val
    except OSError:
        pass
    return info


def _read_proc_swaps() -> list[dict[str, Any]]:
    swaps: list[dict[str, Any]] = []
    try:
        with open("/proc/swaps", "r", encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip()]
        for ln in lines[1:]:
            cols = ln.split()
            if len(cols) >= 5:
                name, stype, size_kb, used_kb, prio = cols[:5]
                swaps.append(
                    {
                        "name": name,
                        "type": stype,
                        "size_bytes": int(size_kb) * 1024,
                        "used_bytes": int(used_kb) * 1024,
                        "priority": int(prio),
                        "is_network": name.startswith("/dev/nbd") or "nvme" in name,
                        "is_zram": name.startswith("/dev/zram"),
                    }
                )
    except OSError:
        pass
    return swaps


def _read_nic_speeds() -> list[dict[str, Any]]:
    nics: list[dict[str, Any]] = []
    for path in sorted(glob.glob("/sys/class/net/*")):
        iface = os.path.basename(path)
        if iface == "lo":
            continue
        operstate = "unknown"
        speed_mbps: Optional[int] = None
        try:
            with open(os.path.join(path, "operstate"), "r", encoding="utf-8") as f:
                operstate = f.read().strip()
        except OSError:
            pass
        try:
            with open(os.path.join(path, "speed"), "r", encoding="utf-8") as f:
                raw_speed = int(f.read().strip())
                if raw_speed > 0:
                    speed_mbps = raw_speed
        except (OSError, ValueError):
            pass
        nics.append({"interface": iface, "operstate": operstate, "speed_mbps": speed_mbps})
    return nics


def _detect_gpu_summary() -> dict[str, Any]:
    gpus: list[dict[str, Any]] = []
    has_nvidia = shutil.which("nvidia-smi") is not None
    if has_nvidia:
        try:
            out = subprocess.check_output(
                [
                    "nvidia-smi",
                    "--query-gpu=name,memory.total,driver_version",
                    "--format=csv,noheader,nounits",
                ],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            )
            for line in out.strip().splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 3:
                    gpus.append(
                        {
                            "vendor": "NVIDIA",
                            "model": parts[0],
                            "vram_mb": int(float(parts[1])),
                            "driver": parts[2],
                        }
                    )
        except Exception:
            pass

    if not gpus and shutil.which("lspci"):
        try:
            out = subprocess.check_output(["lspci"], text=True, stderr=subprocess.DEVNULL, timeout=3)
            for line in out.splitlines():
                low = line.lower()
                if any(k in low for k in ("vga compatible", "3d controller", "display controller")):
                    gpus.append({"vendor": "PCI", "model": line.split(": ", 1)[-1].strip(), "vram_mb": None, "driver": None})
        except Exception:
            pass

    return {"nvidia_smi_available": has_nvidia, "devices": gpus}


@dataclass(frozen=True)
class MemoryTierBreakdown:
    physical_ram_bytes: int
    available_local_ram_bytes: int
    local_swap_bytes: int
    local_swap_used_bytes: int
    network_swap_bytes: int
    network_swap_used_bytes: int
    remote_pool_capacity_bytes: int
    remote_pool_used_bytes: int
    remote_pool_simulated: bool
    virtual_address_space_bytes: int
    effective_fast_app_ram_bytes: int
    effective_total_spill_capacity_bytes: int
    swaps: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        mb = 1024 * 1024
        gb = 1024 * 1024 * 1024
        d["human"] = {
            "physical_ram_gib": round(self.physical_ram_bytes / gb, 2),
            "available_local_ram_gib": round(self.available_local_ram_bytes / gb, 2),
            "local_swap_gib": round(self.local_swap_bytes / gb, 2),
            "network_swap_gib": round(self.network_swap_bytes / gb, 2),
            "remote_pool_capacity_mib": round(self.remote_pool_capacity_bytes / mb, 2),
            "remote_pool_used_mib": round(self.remote_pool_used_bytes / mb, 2),
            "virtual_address_space_gib": round(self.virtual_address_space_bytes / gb, 2),
            "effective_fast_app_ram_gib": round(self.effective_fast_app_ram_bytes / gb, 2),
            "effective_total_spill_capacity_gib": round(self.effective_total_spill_capacity_bytes / gb, 2),
        }
        return d


def compute_memory_tiers(
    remote_pool_capacity_bytes: int = 0,
    remote_pool_used_bytes: int = 0,
    remote_pool_simulated: bool = False,
) -> MemoryTierBreakdown:
    """Collect real OS memory tiers and combine honestly with coordinator pool state."""
    mem = _read_proc_meminfo()
    swaps = _read_proc_swaps()

    phys_ram = mem.get("MemTotal", 0)
    avail_ram = mem.get("MemAvailable", mem.get("MemFree", 0))

    local_swap = sum(s["size_bytes"] for s in swaps if not s["is_network"])
    local_swap_used = sum(s["used_bytes"] for s in swaps if not s["is_network"])
    net_swap = sum(s["size_bytes"] for s in swaps if s["is_network"])
    net_swap_used = sum(s["used_bytes"] for s in swaps if s["is_network"])

    # Virtual memory visible to kernel processes = physical RAM + configured swap
    # Plus user-space PagedArena capacity if remote pool is mounted via PagedArena rather than kernel swap.
    virtual_space = phys_ram + local_swap + net_swap
    if net_swap == 0 and remote_pool_capacity_bytes > 0:
        virtual_space += remote_pool_capacity_bytes

    # Honest rule: fast low-latency RAM suitable for hot game loop frames is strictly local DRAM.
    effective_fast = avail_ram
    effective_spill = avail_ram + max(0, local_swap - local_swap_used) + net_swap + (
        remote_pool_capacity_bytes if net_swap == 0 else 0
    )

    return MemoryTierBreakdown(
        physical_ram_bytes=phys_ram,
        available_local_ram_bytes=avail_ram,
        local_swap_bytes=local_swap,
        local_swap_used_bytes=local_swap_used,
        network_swap_bytes=net_swap,
        network_swap_used_bytes=net_swap_used,
        remote_pool_capacity_bytes=remote_pool_capacity_bytes,
        remote_pool_used_bytes=remote_pool_used_bytes,
        remote_pool_simulated=remote_pool_simulated,
        virtual_address_space_bytes=virtual_space,
        effective_fast_app_ram_bytes=effective_fast,
        effective_total_spill_capacity_bytes=effective_spill,
        swaps=swaps,
    )


def inspect_host_capabilities() -> dict[str, Any]:
    """Return full host capability snapshot for diagnostics and pre-flight checks."""
    tiers = compute_memory_tiers()
    return {
        "hostname": platform.node(),
        "os": platform.platform(),
        "kernel": platform.release(),
        "arch": platform.machine(),
        "cpu_logical_cores": os.cpu_count(),
        "nics": _read_nic_speeds(),
        "gpu": _detect_gpu_summary(),
        "memory_tiers": tiers.to_dict(),
        "userfaultfd_unprivileged": _read_sysctl("/proc/sys/vm/unprivileged_userfaultfd"),
        "fuse_device_rw": os.access("/dev/fuse", os.R_OK | os.W_OK),
    }


def _read_sysctl(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None
