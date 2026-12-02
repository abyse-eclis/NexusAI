from __future__ import annotations

import asyncio
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from nexusai.hardware.discovery import live_metrics


@dataclass
class Admission:
    allowed: bool
    reason: str
    estimated_vram_bytes: int | None
    available_vram_bytes: int | None
    available_ram_bytes: int | None
    non_free_vram_bytes: int | None
    nvidia_present: bool
    estimated_total_vram_bytes: int | None = None


class SchedulerError(Exception):
    def __init__(self, code: str, message: str, admission: Admission | None = None):
        super().__init__(message)
        self.code = code
        self.admission = admission


class ResourceScheduler:
    """Conservative single-flight scheduler; reservations are advisory and NexusAI-owned only."""

    def __init__(
        self,
        reserve_vram_mib: int = 768,
        reserve_ram_mib: int = 2048,
        queue_timeout_seconds: float = 12,
        mode: str = "automatic",
    ):
        self.reserve_vram_bytes = reserve_vram_mib * 1024**2
        self.reserve_ram_bytes = reserve_ram_mib * 1024**2
        self.queue_timeout_seconds = queue_timeout_seconds
        self.mode = mode
        self._gpu_lock = asyncio.Lock()
        self._active: dict[str, float] = {}
        self._waiting = 0
        self.reconcile = None

    @property
    def active_count(self) -> int:
        return len(self._active)

    @property
    def waiting_count(self) -> int:
        return self._waiting

    @staticmethod
    def estimate_vram(model: dict[str, Any], loaded: bool) -> int | None:
        """Estimate weights from parameter count/quantization; never treats file size as RAM."""
        gib = 1024**3
        if loaded:
            return int(0.45 * gib)  # context/KV and execution overhead for one additional request
        details = model.get("details") or {}
        size = details.get("parameter_size")
        if not size:
            return None
        match = re.fullmatch(r"\s*([\d.]+)\s*([BM])\s*", str(size), re.I)
        if not match:
            return None
        parameters = float(match.group(1)) * (1 if match.group(2).upper() == "B" else 0.001)
        quant = str(details.get("quantization_level", "")).upper()
        # Quantized weight estimates include tensor metadata and allocator headroom.
        # Keep context/KV headroom separate so Q4 models on small GPUs are not
        # rejected solely because a conservative multiplier was applied twice.
        bytes_per_param = (
            0.62
            if quant.startswith("Q4")
            else 0.76
            if quant.startswith("Q5")
            else 1.05
            if quant.startswith("Q8")
            else 1.35
        )
        weights_gib = parameters * bytes_per_param / (1024**3) * 1e9
        return int((weights_gib * 1.1 + 0.28) * gib)

    @staticmethod
    def image_profile(width: int, height: int, batch_size: int) -> dict[str, Any]:
        pixels = width * height * batch_size
        return {
            "requires_gpu": True,
            "estimated_vram_bytes": 2 * 1024**3 + pixels * 2048,
            "estimated_ram_bytes": 2 * 1024**3 + pixels * 64,
        }

    def evaluate(self, model: dict[str, Any], loaded: bool) -> Admission:
        if self.mode == "cpu_only":
            return Admission(
                False, "cpu_only_not_enforceable_by_provider", None, None, None, None, False
            )
        snapshot = live_metrics()
        ram_value = snapshot["memory"].get("available_bytes")
        ram_available = int(ram_value) if ram_value is not None else None
        gpus = [gpu for gpu in snapshot["gpus"] if gpu.get("status") == "available"]
        gpu = gpus[0] if gpus else None
        loaded = loaded and len(gpus) == 1
        estimated = (
            model["estimated_vram_bytes"] if "estimated_vram_bytes" in model
            else self.estimate_vram(model, loaded)
        ) if gpu else None
        free_vram = (
            int(gpu["memory_free_bytes"])
            if gpu and gpu.get("memory_free_bytes") is not None
            else None
        )
        total_vram = (
            int(gpu["memory_total_bytes"])
            if gpu and gpu.get("memory_total_bytes") is not None
            else None
        )
        external = (
            max(0, total_vram - free_vram)
            if total_vram is not None and free_vram is not None
            else None
        )
        total = model.get("estimated_vram_bytes") if model.get("requires_gpu") else (
            self.estimate_vram(model, False) if gpu else None
        )
        if ram_available is None:
            return Admission(
                False,
                "system_memory_unavailable",
                estimated,
                free_vram,
                None,
                external,
                gpu is not None,
                total,
            )
        if ram_available < self.reserve_ram_bytes + model.get("estimated_ram_bytes", 0):
            return Admission(
                False,
                "insufficient_system_memory",
                estimated,
                free_vram,
                ram_available,
                external,
                gpu is not None,
                total,
            )
        if gpu:
            if free_vram is None:
                return Admission(
                    False, "gpu_memory_unavailable", estimated, None, ram_available, external, True, total
                )
            if estimated is None:
                return Admission(
                    False, "model_memory_unknown", None, free_vram, ram_available, external, True, total
                )
            reserve = self.reserve_vram_bytes
            if self.mode == "gaming_priority" and total_vram is not None:
                reserve = max(reserve, int(total_vram * 0.35))
            if free_vram < estimated + reserve:
                return Admission(
                    False, "insufficient_vram", estimated, free_vram, ram_available, external, True, total
                )
        else:
            if model.get("requires_gpu"):
                return Admission(False, "gpu_unavailable", estimated, None, ram_available, None, False, total)
            size = model.get("details", {}).get("parameter_size")
            if not size:
                return Admission(
                    False, "model_memory_unknown", None, None, ram_available, None, False, total
                )
        return Admission(
            True, "admitted", estimated, free_vram, ram_available, external, gpu is not None, total
        )

    @asynccontextmanager
    async def maintenance(self) -> AsyncIterator[None]:
        """Serialize operator recovery with provider submissions."""
        async with self._gpu_lock:
            yield

    @asynccontextmanager
    async def reserve(
        self, request_id: str, model: dict[str, Any], loaded: bool, *,
        deadline: float | None = None, refresh_loaded: Callable[[], Awaitable[bool]] | None = None
    ) -> AsyncIterator[Admission]:
        clock = asyncio.get_running_loop().time
        if deadline is None:
            deadline = clock() + self.queue_timeout_seconds
        self._waiting += 1
        acquired = False
        admitted = False
        try:
            remaining = max(0.0, deadline - clock())
            try:
                await asyncio.wait_for(self._gpu_lock.acquire(), timeout=remaining)
                acquired = True
            except TimeoutError as exc:
                raise SchedulerError(
                    "scheduler_queue_timeout", "Timed out waiting for the inference slot"
                ) from exc
            admission = None
            while True:
                try:
                    async with asyncio.timeout_at(deadline):
                        if self.reconcile is not None:
                            await self.reconcile()
                        if refresh_loaded is not None:
                            loaded = await refresh_loaded()
                        admission = await asyncio.to_thread(self.evaluate, model, loaded)
                except TimeoutError as exc:
                    if admission is not None and not admission.allowed:
                        raise SchedulerError(admission.reason, "Resources unavailable", admission) from exc
                    raise SchedulerError("scheduler_queue_timeout", "Timed out checking resources") from exc
                if admission.allowed and clock() < deadline:
                    self._active[request_id] = time.time()
                    admitted = True
                    break
                if clock() >= deadline:
                    code = "scheduler_queue_timeout" if admission.allowed else admission.reason
                    raise SchedulerError(code, "Resource admission deadline expired", admission)
                await asyncio.sleep(min(1.0, max(0.05, deadline - clock())))
            yield admission
        finally:
            self._waiting = max(0, self._waiting - 1)
            if admitted:
                self._active.pop(request_id, None)
            if acquired:
                self._gpu_lock.release()
