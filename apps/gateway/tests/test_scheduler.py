import asyncio

import pytest

from nexusai.scheduler import ResourceScheduler

MODEL = {
    "id": "qwen3:4b-instruct",
    "details": {"parameter_size": "4.0B", "quantization_level": "Q4_K_M"},
}


def test_estimator_uses_parameter_metadata_not_file_size():
    first = {**MODEL, "size_bytes": 100}
    second = {**MODEL, "size_bytes": 99_000_000_000}
    assert ResourceScheduler.estimate_vram(first, False) == ResourceScheduler.estimate_vram(
        second, False
    )
    assert ResourceScheduler.estimate_vram(MODEL, True) < ResourceScheduler.estimate_vram(
        MODEL, False
    )
    assert ResourceScheduler.estimate_vram({"details": {}}, False) is None


def test_q4_four_billion_parameter_model_fits_four_gib_with_default_reserve(monkeypatch):
    monkeypatch.setattr(
        "nexusai.scheduler.live_metrics",
        lambda: {
            "memory": {"available_bytes": 12 * 1024**3},
            "gpus": [
                {
                    "status": "available",
                    "memory_total_bytes": 4 * 1024**3,
                    "memory_used_bytes": 256 * 1024**2,
                    "memory_free_bytes": 4 * 1024**3 - 256 * 1024**2,
                }
            ],
        },
    )
    result = ResourceScheduler(reserve_vram_mib=768, reserve_ram_mib=2048).evaluate(
        MODEL, loaded=False
    )
    assert result.allowed
    assert result.estimated_vram_bytes is not None
    assert result.estimated_vram_bytes < result.available_vram_bytes - 768 * 1024**2


def test_cpu_only_is_explicitly_rejected(monkeypatch):
    monkeypatch.setattr(
        "nexusai.scheduler.live_metrics",
        lambda: {"memory": {"available_bytes": 10**10}, "gpus": []},
    )
    result = ResourceScheduler(mode="cpu_only").evaluate(MODEL, loaded=False)
    assert not result.allowed
    assert result.reason == "cpu_only_not_enforceable_by_provider"


def test_missing_ram_metric_fails_closed_with_explicit_reason(monkeypatch):
    monkeypatch.setattr(
        "nexusai.scheduler.live_metrics",
        lambda: {"memory": {"available_bytes": None}, "gpus": []},
    )
    result = ResourceScheduler().evaluate(MODEL, loaded=False)
    assert not result.allowed
    assert result.reason == "system_memory_unavailable"
    assert result.available_ram_bytes is None


def test_gpu_admission_includes_external_non_free_memory_and_reservation(monkeypatch):
    monkeypatch.setattr(
        "nexusai.scheduler.live_metrics",
        lambda: {
            "memory": {"available_bytes": 12 * 1024**3},
            "gpus": [
                {
                    "status": "available",
                    "memory_total_bytes": 4 * 1024**3,
                    "memory_used_bytes": 2 * 1024**3,
                    "memory_free_bytes": 2 * 1024**3,
                }
            ],
        },
    )
    scheduler = ResourceScheduler(reserve_vram_mib=768, reserve_ram_mib=2048)
    result = scheduler.evaluate(MODEL, loaded=True)
    assert result.allowed
    assert result.non_free_vram_bytes == 2 * 1024**3
    scheduler.reserve_vram_bytes = 3 * 1024**3
    assert scheduler.evaluate(MODEL, loaded=True).reason == "insufficient_vram"


@pytest.mark.asyncio
async def test_gpu_lock_serializes_gateway_requests(monkeypatch):
    monkeypatch.setattr(
        "nexusai.scheduler.live_metrics",
        lambda: {
            "memory": {"available_bytes": 12 * 1024**3},
            "gpus": [
                {
                    "status": "available",
                    "memory_total_bytes": 4 * 1024**3,
                    "memory_used_bytes": 2 * 1024**3,
                    "memory_free_bytes": 2 * 1024**3,
                }
            ],
        },
    )
    scheduler = ResourceScheduler(reserve_vram_mib=768, queue_timeout_seconds=2)
    order = []

    async def run(name):
        async with scheduler.reserve(name, MODEL, loaded=True):
            order.append((name, "start"))
            await asyncio.sleep(0.04)
            order.append((name, "end"))

    await asyncio.gather(run("one"), run("two"))
    assert order in (
        [("one", "start"), ("one", "end"), ("two", "start"), ("two", "end")],
        [("two", "start"), ("two", "end"), ("one", "start"), ("one", "end")],
    )
    assert scheduler.active_count == 0
    assert scheduler.waiting_count == 0


@pytest.mark.asyncio
async def test_cancelled_request_releases_gpu_reservation(monkeypatch):
    monkeypatch.setattr(
        "nexusai.scheduler.live_metrics",
        lambda: {"memory": {"available_bytes": 12 * 1024**3}, "gpus": [{
            "status": "available", "memory_total_bytes": 4 * 1024**3,
            "memory_used_bytes": 256 * 1024**2, "memory_free_bytes": 4 * 1024**3 - 256 * 1024**2,
        }]},
    )
    scheduler = ResourceScheduler(reserve_vram_mib=512, reserve_ram_mib=512)
    entered = asyncio.Event()

    async def hold_slot():
        async with scheduler.reserve("cancel-me", MODEL, loaded=True):
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(hold_slot())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert scheduler.active_count == 0
    assert scheduler.waiting_count == 0
    async with scheduler.reserve("after-cancel", MODEL, loaded=True):
        assert scheduler.active_count == 1
