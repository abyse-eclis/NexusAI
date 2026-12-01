from __future__ import annotations

import os
import platform
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import psutil


def _run(args: list[str], timeout: float = 2.0) -> str | None:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
        return result.stdout.strip() if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _cpu_name() -> str | None:
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.lower().startswith(("model name", "hardware")):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or None


def _cpu_vendor() -> str | None:
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.lower().startswith("vendor_id"):
                vendor = line.split(":", 1)[1].strip()
                return {"AuthenticAMD": "AMD", "GenuineIntel": "Intel"}.get(vendor, vendor)
    except OSError:
        pass
    return None


def _cpu_instructions() -> list[str] | None:
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.lower().startswith(("flags", "features")):
                return line.split(":", 1)[1].split()
    except OSError:
        pass
    return None


def _cpu_temperature() -> float | None:
    try:
        sensors = psutil.sensors_temperatures()
        candidates = [reading.current for entries in sensors.values() for reading in entries]
        return float(candidates[0]) if candidates else None
    except (AttributeError, OSError):
        return None


def discover_gpus() -> list[dict[str, Any]]:
    """Detect NVIDIA devices using NVML, then nvidia-smi; never substitute system RAM for VRAM."""
    try:
        import pynvml  # type: ignore[import-not-found]

        pynvml.nvmlInit()
        devices = []
        for index in range(pynvml.nvmlDeviceGetCount()):
            handle = pynvml.nvmlDeviceGetHandleByIndex(index)
            mem = pynvml.nvmlDeviceGetMemoryInfo(handle)

            def optional(fn: Any) -> Any:
                try:
                    return fn()
                except Exception:
                    return None

            devices.append(
                {
                    "vendor": "NVIDIA",
                    "index": index,
                    "name": pynvml.nvmlDeviceGetName(handle),
                    "uuid": optional(lambda: pynvml.nvmlDeviceGetUUID(handle)),
                    "driver_version": optional(lambda: pynvml.nvmlSystemGetDriverVersion()),
                    "compute_backend": "CUDA",
                    "memory_total_bytes": mem.total,
                    "memory_used_bytes": mem.used,
                    "memory_free_bytes": mem.free,
                    "utilization_percent": optional(
                        lambda: pynvml.nvmlDeviceGetUtilizationRates(handle).gpu
                    ),
                    "temperature_c": optional(
                        lambda: pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)
                    ),
                    "power_watts": optional(lambda: pynvml.nvmlDeviceGetPowerUsage(handle) / 1000),
                    "power_limit_watts": optional(
                        lambda: pynvml.nvmlDeviceGetPowerManagementLimit(handle) / 1000
                    ),
                    "fan_percent": optional(lambda: pynvml.nvmlDeviceGetFanSpeed(handle)),
                    "status": "available",
                }
            )
        pynvml.nvmlShutdown()
        return devices
    except Exception:
        pass

    output = (
        _run(
            [
                "nvidia-smi",
                "--query-gpu=index,name,uuid,driver_version,memory.total,memory.used,memory.free,utilization.gpu,temperature.gpu,power.draw,power.limit",
                "--format=csv,noheader,nounits",
            ]
        )
        if shutil.which("nvidia-smi")
        else None
    )
    if output:
        devices = []
        for line in output.splitlines():
            values = [part.strip() for part in line.split(",")]
            if len(values) != 11:
                continue

            def number(value: str, multiplier: int = 1) -> int | float | None:
                try:
                    return float(value) * multiplier
                except ValueError:
                    return None

            devices.append(
                {
                    "vendor": "NVIDIA",
                    "index": number(values[0]),
                    "name": values[1],
                    "uuid": values[2],
                    "driver_version": values[3],
                    "compute_backend": "CUDA",
                    "memory_total_bytes": number(values[4], 1024**2),
                    "memory_used_bytes": number(values[5], 1024**2),
                    "memory_free_bytes": number(values[6], 1024**2),
                    "utilization_percent": number(values[7]),
                    "temperature_c": number(values[8]),
                    "power_watts": number(values[9]),
                    "power_limit_watts": number(values[10]),
                    "fan_percent": None,
                    "status": "available",
                }
            )
        if devices:
            return devices

    return [
        {
            "vendor": "unknown",
            "status": "not_implemented",
            "reason": "No supported GPU adapter detected",
        }
    ]


def discover_storage() -> list[dict[str, Any]]:
    result = []
    seen = set()
    virtual_filesystems = {
        "autofs", "binfmt_misc", "cgroup", "cgroup2", "configfs", "debugfs", "devpts",
        "devtmpfs", "fusectl", "mqueue", "proc", "pstore", "securityfs", "sysfs",
        "tmpfs", "tracefs",
    }
    for item in psutil.disk_partitions(all=False):
        try:
            # Exclude pseudo/loop-backed mounts from storage capacity summaries. Keep
            # network and removable filesystems because they are user-accessible storage.
            if item.fstype.lower() in virtual_filesystems or item.device.startswith("/dev/loop"):
                continue
            usage = psutil.disk_usage(item.mountpoint)
            # Bind mounts and aliases can expose the same filesystem more than once.
            # Deduplicate by the backing device and capacity; distinct partitions on a
            # physical disk remain separate user-accessible volumes.
            key = (item.device, usage.total)
            if key in seen:
                continue
            seen.add(key)
            result.append(
                {
                    "device": item.device,
                    "mountpoint": item.mountpoint,
                    "filesystem": item.fstype,
                    "options": item.opts,
                    "total_bytes": usage.total,
                    "used_bytes": usage.used,
                    "available_bytes": usage.free,
                    "read_only": "ro" in item.opts.split(","),
                    "writable": os.access(item.mountpoint, os.W_OK),
                }
            )
        except (OSError, PermissionError):
            continue
    return result


def hardware_snapshot() -> dict[str, Any]:
    freq = psutil.cpu_freq()
    vm, swap = psutil.virtual_memory(), psutil.swap_memory()
    try:
        uptime = time.time() - psutil.boot_time()
    except Exception:
        uptime = None
    distro = {}
    try:
        from platform import freedesktop_os_release

        distro = freedesktop_os_release()
    except (AttributeError, OSError):
        pass
    cpu_temperature = _cpu_temperature()
    return {
        "collected_at": time.time(),
        "system": {
            "hostname": platform.node(),
            "os": platform.system(),
            "os_version": platform.version(),
            "distribution": distro.get("PRETTY_NAME"),
            "kernel": platform.release(),
            "architecture": platform.machine(),
            "python_version": platform.python_version(),
            "uptime_seconds": uptime,
            "container": Path("/.dockerenv").exists() or Path("/run/.containerenv").exists(),
        },
        "cpu": {
            "vendor": _cpu_vendor(),
            "model": _cpu_name(),
            "architecture": platform.machine(),
            "physical_cores": psutil.cpu_count(logical=False),
            "logical_cores": psutil.cpu_count(logical=True),
            "frequency_mhz": freq.current if freq else None,
            "max_frequency_mhz": freq.max if freq else None,
            "utilization_percent": psutil.cpu_percent(interval=None),
            "per_core_percent": psutil.cpu_percent(interval=None, percpu=True),
            "supported_instructions": _cpu_instructions(),
            "temperature_c": cpu_temperature,
            "temperature_status": (
                "available" if cpu_temperature is not None else "not_available_from_os_interface"
            ),
        },
        "memory": {
            "total_bytes": vm.total,
            "available_bytes": vm.available,
            "used_bytes": vm.used,
            "free_bytes": vm.free,
            "cached_bytes": getattr(vm, "cached", None),
            "percent": vm.percent,
            "swap_total_bytes": swap.total,
            "swap_used_bytes": swap.used,
            "swap_available_bytes": swap.free,
            "swap_percent": swap.percent,
        },
        "gpus": discover_gpus(),
        "storage": discover_storage(),
    }


def live_metrics() -> dict[str, Any]:
    snapshot = hardware_snapshot()
    return {
        "collected_at": snapshot["collected_at"],
        "cpu": snapshot["cpu"],
        "memory": snapshot["memory"],
        "gpus": snapshot["gpus"],
    }
