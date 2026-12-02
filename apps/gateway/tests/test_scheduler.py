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


def test_four_gib_image_admission_uses_cold_budget_even_with_unknown_cache(monkeypatch):
    mib = 1024**2
    gpu = {"status": "available", "memory_total_bytes": 4096 * mib,
           "memory_free_bytes": 3328 * mib}
    monkeypatch.setattr("nexusai.scheduler.live_metrics", lambda: {
        "memory": {"available_bytes": 12 * 1024**3}, "gpus": [gpu],
    })
    scheduler = ResourceScheduler()
    profile = scheduler.image_profile(512, 512, 1)
    first = scheduler.evaluate(profile, loaded=False)
    assert first.allowed and first.estimated_total_vram_bytes == 2560 * mib
    assert first.estimated_vram_bytes == first.estimated_total_vram_bytes
    # The busy VRAM can be Ollama, ComfyUI cache, or an unrelated application.
    gpu["memory_free_bytes"] -= mib
    repeated = scheduler.evaluate(profile, loaded=True)
    assert repeated.reason == "insufficient_vram"
    assert repeated.estimated_vram_bytes == first.estimated_vram_bytes
    assert scheduler.evaluate(scheduler.image_profile(256, 256, 1), False).allowed
    warm_text = scheduler.evaluate(MODEL, loaded=True)
    assert warm_text.estimated_total_vram_bytes > warm_text.estimated_vram_bytes


async def test_reservation_rechecks_residency_and_enforces_probe_deadline(monkeypatch):
    from nexusai.scheduler import SchedulerError

    monkeypatch.setattr("nexusai.scheduler.live_metrics", lambda: {
        "memory": {"available_bytes": 12 * 1024**3},
        "gpus": [{"status": "available", "memory_total_bytes": 4 * 1024**3,
                  "memory_free_bytes": 2 * 1024**3}],
    })
    scheduler = ResourceScheduler(queue_timeout_seconds=0.1)
    present = False

    async def refresh():
        return present

    with pytest.raises(SchedulerError, match="unavailable") as denied:
        async with scheduler.reserve("stale-cache", MODEL, True, refresh_loaded=refresh):
            pytest.fail("a stale cache hint must not allow a job")
    assert denied.value.code == "insufficient_vram"
    present = True
    async with scheduler.reserve("currently-loaded", MODEL, False, refresh_loaded=refresh):
        assert scheduler.active_count == 1

    async def slow():
        await asyncio.Event().wait()

    with pytest.raises(SchedulerError) as expired:
        async with scheduler.reserve("slow-probe", MODEL, False, refresh_loaded=slow):
            pytest.fail("a slow status check must not extend the queue deadline")
    assert expired.value.code == "scheduler_queue_timeout"
    assert scheduler.active_count == scheduler.waiting_count == 0


async def test_ollama_cache_credit_requires_confirmed_local_full_residency():
    import httpx

    from nexusai.providers.ollama import OllamaProvider

    def snapshot(request):
        assert request.url.path == "/api/ps" and request.method == "GET"
        return httpx.Response(200, json={"models": [
            {"name": "resident", "size": 100, "size_vram": 100},
            {"name": "partial", "size": 100, "size_vram": 10},
            {"name": "unknown", "size": 100},
        ]})

    transport = httpx.MockTransport(snapshot)
    local = OllamaProvider("http://127.0.0.1:11434", transport=transport)
    assert await local.model_resident("resident")
    assert not await local.model_resident("partial")
    assert not await local.model_resident("unknown")
    assert not await local.model_resident("different")
    remote = OllamaProvider("http://example.invalid:11434", transport=transport)
    assert not await remote.model_resident("resident")
