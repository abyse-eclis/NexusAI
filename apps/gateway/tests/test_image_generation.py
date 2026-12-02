import asyncio
import base64
import json
import os
import socket
import struct
import zlib
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request, Response, WebSocket
from fastapi.responses import RedirectResponse
from openai import AsyncOpenAI
from test_sdk_contract import MODEL, mock_provider

from nexusai import scheduler as scheduling
from nexusai.api import app as api
from nexusai.auth import RequestLimiter
from nexusai.providers.comfyui import local_endpoint
from nexusai.storage.database import connect, initialize

MODEL_NAME = "synthetic-sd15.safetensors"
IMAGE = {"model": MODEL_NAME, "prompt": "private synthetic prompt", "width": 128, "height": 128}
ADMIN = {"Authorization": "Bearer admin-test-secret"}
INFERENCE = {"Authorization": "Bearer inference-test-secret"}


def png(width, height):
    def chunk(kind, value):
        return struct.pack(">I", len(value)) + kind + value + struct.pack(">I", zlib.crc32(kind + value))

    pixels = bytes((width * 3 + 1) * height)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"tEXt", b"prompt\0private synthetic prompt")
        + chunk(b"IDAT", zlib.compress(pixels))
        + chunk(b"IEND", b"")
    )


@asynccontextmanager
async def serve(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    port = sock.getsockname()[1]
    config = uvicorn.Config(app, log_level="error", lifespan="on")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(5):
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("Mock server stopped during startup")
                await asyncio.sleep(0.01)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 5)
        sock.close()


class MockComfy:
    def __init__(self):
        self.app = FastAPI()
        self.states = {}
        self.graphs = {}
        self.events = {}
        self.references = []
        self.order = []
        self.submit_state = "done"
        self.output_name = None
        self.output_padding = 0
        self.metadata_disabled = True
        self.start_during_delete = False
        self.queue_offline = False
        self.graph = None
        app = self.app
        app.get("/system_stats")(self.stats)
        app.get("/models/checkpoints")(self.checkpoints)
        app.post("/prompt")(self.submit)
        app.get("/history/{reference}")(self.history)
        app.get("/queue")(self.queue)
        app.post("/queue")(self.delete)
        app.get("/view")(self.view)
        app.websocket("/ws")(self.websocket)

    async def stats(self):
        return {"system": {"comfyui_version": "test",
                           "argv": ["main.py", "--disable-metadata"] if self.metadata_disabled else []}}

    async def checkpoints(self):
        return [MODEL_NAME, "unknown-family.safetensors"]

    async def websocket(self, websocket: WebSocket):
        await websocket.accept()
        reference = websocket.query_params["clientId"]
        event = self.events.setdefault(reference, asyncio.Event())
        await event.wait()
        await websocket.send_json({
            "type": "progress",
            "data": {"prompt_id": reference, "value": 1, "max": 2},
        })
        await websocket.close()

    async def submit(self, request: Request):
        body = await request.json()
        reference = body["prompt_id"]
        assert reference == body["client_id"]
        assert api.scheduler.active_count == 1
        self.graph = self.graphs[reference] = body["prompt"]
        self.states[reference] = self.submit_state
        self.references.append(reference)
        self.order.append("image")
        self.events.setdefault(reference, asyncio.Event()).set()
        return {"prompt_id": reference, "number": 0, "node_errors": {}}

    async def history(self, reference: str):
        state = self.states.get(reference)
        if state not in {"done", "error"}:
            return {}
        return {reference: {
            "status": {"status_str": "success" if state == "done" else "error",
                       "completed": state == "done"},
            "outputs": {"7": {"images": [
                {"filename": self.output_name or self.filename(reference), "subfolder": "", "type": "output"}
            ]}},
        }}

    async def queue(self):
        if self.queue_offline:
            return Response(status_code=503)
        return {
            "queue_running": [[0, ref] for ref, state in self.states.items() if state == "running"],
            "queue_pending": [[0, ref] for ref, state in self.states.items() if state == "queued"],
        }

    async def delete(self, request: Request):
        body = await request.json()
        assert set(body) == {"delete"}
        for ref in body["delete"]:
            if self.states[ref] == "queued":
                if self.start_during_delete:
                    self.states[ref] = "running"
                else:
                    del self.states[ref]
        return Response()

    def filename(self, reference):
        return self.graphs[reference]["7"]["inputs"]["filename_prefix"] + "_00001_.png"

    async def view(self, filename: str, subfolder: str, type: str):
        assert subfolder == "" and type == "output"
        reference = next(ref for ref in self.graphs if self.filename(ref) == filename)
        inputs = self.graphs[reference]["4"]["inputs"]
        content = png(inputs["width"], inputs["height"]) + bytes(self.output_padding)
        return Response(content, media_type="image/png")


@pytest.fixture
async def image_env(monkeypatch):
    mock_provider(monkeypatch)
    monkeypatch.setattr(api, "limiter", RequestLimiter())
    monkeypatch.setattr(api, "scheduler", scheduling.ResourceScheduler(queue_timeout_seconds=1))
    api.scheduler.reconcile = api._reconcile_images
    fake_hardware = {
        "memory": {"available_bytes": 16 * 1024**3},
        "gpus": [{"status": "available", "memory_free_bytes": 8 * 1024**3,
                  "memory_total_bytes": 8 * 1024**3}],
    }
    monkeypatch.setattr(scheduling, "live_metrics", lambda: fake_hardware)
    monkeypatch.setattr(api.settings, "image_generation_enabled", True)
    monkeypatch.setattr(api.settings, "comfyui_sd15_checkpoints", [MODEL_NAME])
    monkeypatch.setattr(api.settings, "queue_timeout_seconds", 1.0)
    monkeypatch.setattr(api.settings, "image_timeout_seconds", 2.0)
    mock = MockComfy()
    async with serve(mock.app) as endpoint:
        monkeypatch.setattr(api.settings, "comfyui_url", endpoint)
        yield mock, fake_hardware


@asynccontextmanager
async def gateway():
    async with api.app.router.lifespan_context(api.app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api.app), base_url="http://gateway.test"
    ) as client:
        yield client


async def key(client, name, scope="image:generate", application=None):
    if application is None:
        response = await client.post("/api/v1/applications", headers=ADMIN, json={"name": name})
        application = response.json()["id"]
    response = await client.post("/api/v1/keys", headers=ADMIN, json={
        "application_id": application, "label": name, "scopes": [scope],
    })
    assert response.status_code == 201, response.text
    return {"Authorization": "Bearer " + response.json()["api_key"]}, application


async def submit(client, auth, **kwargs):
    response = await client.post("/api/v1/images/jobs", headers=auth, json=IMAGE | kwargs)
    assert response.status_code == 202, response.text
    return response.json()["id"]


async def job(client, auth, job_id, predicate):
    async with asyncio.timeout(7):
        while True:
            response = await client.get(f"/api/v1/jobs/{job_id}", headers=auth)
            assert response.status_code == 200, response.text
            data = response.json()
            if predicate(data):
                return data
            await asyncio.sleep(0.025)


def terminal(data):
    return data["status"] in {"Completed", "Failed", "Cancelled", "Interrupted"}


async def test_native_image_workflow_progress_assets_and_application_isolation(image_env):
    mock, _ = image_env
    mock.submit_state = "running"
    async with gateway() as client:
        auth, app_id = await key(client, "owner")
        second_key, _ = await key(client, "owner-second", application=app_id)
        stranger, _ = await key(client, "stranger")
        text_key, _ = await key(client, "text", "inference", app_id)
        provider = (await client.get("/api/v1/providers/comfyui", headers=ADMIN)).json()
        assert provider["capabilities"] == ["image_generation"]
        assert provider["checkpoints"] == [MODEL_NAME, "unknown-family.safetensors"]
        alias = await client.post("/api/v1/aliases", headers=ADMIN, json={
            "alias": "local-image-fast", "model": MODEL_NAME, "provider": "comfyui",
        })
        assert alias.status_code == 201
        job_id = await submit(client, auth, model="local-image-fast", negative_prompt="negative",
                              seed=42, cfg_scale=5.5, sampler="euler_ancestral")
        running = await job(client, auth, job_id, lambda entry: entry["progress"] > 0.4)
        reference = running["provider_reference"]
        assert running["status"] == "Running"
        assert running["provider_unconfirmed"] == 1
        assert mock.graph["1"]["inputs"]["ckpt_name"] == MODEL_NAME
        assert mock.graph["3"]["inputs"]["text"] == "negative"
        assert mock.graph["5"]["inputs"]["seed"] == 42
        response = await client.post(f"/api/v1/jobs/{job_id}/cancel", headers=stranger)
        assert response.status_code == 403
        assert (await client.get(f"/api/v1/jobs/{job_id}", headers=text_key)).status_code == 403
        mock.states[reference] = "done"
        result = await job(client, second_key, job_id, terminal)
        assert result["status"] == "Completed"
        asset_id, = json.loads(result["result_metadata"])["asset_ids"]
        asset_url = f"/api/v1/assets/{asset_id}"
        response = await client.get(asset_url + "?download=false", headers=auth)
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert response.headers["content-disposition"].startswith("inline")
        assert IMAGE["prompt"].encode() not in response.content
        assert (await client.get(asset_url, headers=text_key)).status_code == 404
        assert (await client.delete(asset_url, headers=stranger)).status_code == 404
        assets = (await client.get("/api/v1/assets", headers=auth)).json()["data"]
        assert assets[0]["provider_reference"] == reference
        assert "relative_path" not in assets[0]
        with connect(api.db_path) as db:
            assert IMAGE["prompt"] not in db.execute("SELECT details FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
        assert (await client.delete(asset_url, headers=auth)).status_code == 200
        assert (await client.get(asset_url, headers=auth)).status_code == 404


async def test_sdk_images_python_and_typescript(image_env):
    async with serve(api.app) as endpoint, httpx.AsyncClient(base_url=endpoint) as http_client:
        auth, _ = await key(http_client, "sdk")
        token = auth["Authorization"].split()[1]
        async with AsyncOpenAI(api_key=token, base_url=f"{endpoint}/v1") as client:
            result = await client.images.generate(
                model=MODEL_NAME, prompt="sdk image", size="512x512", response_format="b64_json",
            )
            assert result.created > 0
            assert base64.b64decode(result.data[0].b64_json).startswith(b"\x89PNG")
        dashboard = Path(__file__).resolve().parents[3] / "apps/dashboard"
        script = """
            import OpenAI from 'openai';
            import assert from 'node:assert/strict';
            const sdk = new OpenAI({apiKey: process.env.TEST_IMAGE_KEY,
                                    baseURL: process.env.TEST_IMAGE_BASE});
            const result = await sdk.images.generate({
                model: process.env.TEST_IMAGE_MODEL, prompt: 'sdk image',
                size: '512x512', response_format: 'b64_json'
            });
            assert.equal(result.data.length, 1);
            assert.equal(Buffer.from(result.data[0].b64_json, 'base64').subarray(1,4).toString(), 'PNG');
        """
        process = await asyncio.create_subprocess_exec(
            "node", "--input-type=module", "-e", script, cwd=dashboard,
            env={**os.environ, "TEST_IMAGE_KEY": token, "TEST_IMAGE_BASE": f"{endpoint}/v1",
                 "TEST_IMAGE_MODEL": MODEL_NAME},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await asyncio.wait_for(process.communicate(), 15)
        assert process.returncode == 0, output.decode()


async def test_cross_provider_jobs_share_queue_and_reservation(image_env, monkeypatch):
    mock, _ = image_env
    gate = asyncio.Event()
    started = asyncio.Event()

    async def complete(_payload):
        assert api.scheduler.active_count == 1
        mock.order.append("text")
        started.set()
        await gate.wait()
        return {}

    monkeypatch.setattr(api.ollama, "chat_completion", complete)
    async with gateway() as client:
        auth, _ = await key(client, "images")

        async def text(priority):
            response = await client.post("/api/v1/jobs", headers=INFERENCE, json={
                "model": MODEL["id"], "messages": [{"role": "user", "content": "test"}],
                "priority": priority,
            })
            assert response.status_code == 202
            return response.json()["id"]

        first = await text(0)
        await asyncio.wait_for(started.wait(), 2)
        image = await submit(client, auth, priority=10)
        last = await text(5)
        assert mock.order == ["text"]
        gate.set()
        for owner, job_id in [(INFERENCE, first), (auth, image), (INFERENCE, last)]:
            assert (await job(client, owner, job_id, terminal))["status"] == "Completed"
        assert mock.order == ["text", "image", "text"]
        assert api.scheduler.active_count == api.scheduler.waiting_count == 0
        assert (await client.get("/api/v1/assets", headers=auth)).json()["data"]


@pytest.mark.parametrize("mode", ["queued", "running", "starts_during_delete"])
async def test_cancel_is_scoped_and_uncertain_execution_fences_scheduler(image_env, mode):
    mock, _ = image_env
    mock.start_during_delete = mode == "starts_during_delete"
    mock.submit_state = "queued" if mock.start_during_delete else mode
    async with gateway() as client:
        auth, _ = await key(client, "owner")
        job_id = await submit(client, auth)
        running = await job(client, auth, job_id, lambda entry: entry["progress"] > 0.4)
        reference = running["provider_reference"]
        assert (await client.post(f"/api/v1/jobs/{job_id}/cancel", headers=auth)).status_code == 200
        final = await job(client, auth, job_id, terminal)
        assert final["status"] == "Cancelled" and final["cancel_requested"]
        assert final["provider_unconfirmed"] == int(mode != "queued")
        if mode != "queued":
            blocked = await submit(client, auth)
            assert (await job(client, auth, blocked, terminal))["error_code"] == "provider_reconciliation_required"
            mock.states[reference] = "error"
        else:
            assert reference not in mock.states
        mock.submit_state = "done"
        recovered = await submit(client, auth)
        assert (await job(client, auth, recovered, terminal))["status"] == "Completed"


async def test_timeout_and_restart_reconcile_without_replay(image_env, monkeypatch):
    mock, _ = image_env
    mock.submit_state = "running"
    monkeypatch.setattr(api.settings, "image_timeout_seconds", 1.0)
    async with gateway() as client:
        auth, application = await key(client, "owner")
        first = await submit(client, auth)
        timed_out = await job(client, auth, first, terminal)
        assert timed_out["error_code"] == "image_timeout" and timed_out["provider_unconfirmed"]
        ref = timed_out["provider_reference"]
    with connect(api.db_path) as db:
        db.execute("UPDATE jobs SET status='Running' WHERE id=?", (first,))
    async with gateway() as client:
        auth, _ = await key(client, "after-restart", application=application)
        previous = await job(client, auth, first, terminal)
        assert previous["status"] == "Interrupted"
        blocked = await submit(client, auth)
        assert (await job(client, auth, blocked, terminal))["error_code"] == "provider_reconciliation_required"
        assert mock.references == [ref]
        mock.states[ref] = "error"
        mock.submit_state = "done"
        last = await submit(client, auth)
        assert (await job(client, auth, last, terminal))["status"] == "Completed"
        assert len(mock.references) == 2


@pytest.mark.parametrize(("state", "filename", "padding", "code"), [
    ("error", None, 0, "image_execution_failed"),
    ("done", "../secret.png", 0, "invalid_image_output"),
    ("done", None, 2048, "image_output_too_large"),
])
async def test_provider_failure_cleanup_and_output_validation(image_env, monkeypatch, state, filename, padding, code):
    mock, _ = image_env
    mock.submit_state = state
    mock.output_name = filename
    mock.output_padding = padding
    monkeypatch.setattr(api.settings, "image_max_output_bytes", 1024)
    async with gateway() as client:
        auth, _ = await key(client, "owner")
        first = await submit(client, auth)
        row = await job(client, auth, first, terminal)
        assert row["error_code"] == code and not row["provider_unconfirmed"]
        assert api.scheduler.active_count == api.scheduler.waiting_count == 0
        assert not (await client.get("/api/v1/assets", headers=auth)).json()["data"]


async def test_protection_against_invalid_parameters_and_missing_models(image_env):
    mock, _ = image_env
    async with gateway() as client:
        auth, _ = await key(client, "owner")
        for bad in [{"width": 2048}, {"batch_size": 4}, {"cfg_scale": 50}, {"workflow": {}}]:
            response = await client.post("/api/v1/images/jobs", headers=auth, json=IMAGE | bad)
            assert response.status_code == 422 and IMAGE["prompt"] not in response.text
        for name, code in [("missing.safetensors", 404), ("unknown-family.safetensors", 422)]:
            response = await client.post("/api/v1/images/jobs", headers=auth, json=IMAGE | {"model": name})
            assert response.status_code == code
        for unauthorized in [ADMIN, INFERENCE]:
            response = await client.post("/api/v1/images/jobs", headers=unauthorized, json=IMAGE)
            assert response.status_code == 403
        response = await client.post("/v1/images/generations", headers=auth, json={
            "model": MODEL_NAME, "prompt": "test", "response_format": "url",
        })
        assert response.status_code == 422 and "error" in response.json()
        mock.metadata_disabled = False
        response = await client.post("/api/v1/images/jobs", headers=auth, json=IMAGE)
        assert response.status_code == 503
        assert mock.references == []


@pytest.mark.parametrize("endpoint", [
    "http://169.254.169.254:80", "http://localhost:8188", "http://127.0.0.1:8188@evil.test",
    "http://evil.test:8188", "https://127.0.0.1:8188", "http://[::ffff:127.0.0.1]:8188",
    "http://127.0.0.1:8188/redirect", "http://127.0.0.1:8188?unsafe=1",
])
def test_endpoint_blocks_ssrf(endpoint):
    with pytest.raises(ValueError, match="loopback"):
        local_endpoint(endpoint)


def test_image_admission_distinguishes_vram_ram_and_unavailable_gpu(image_env):
    _, hardware = image_env
    profile = {"requires_gpu": True, "estimated_vram_bytes": 2 * 1024**3,
               "estimated_ram_bytes": 2 * 1024**3}
    assert api.scheduler.evaluate(profile, False).allowed
    hardware["gpus"][0]["memory_free_bytes"] = 1024**3
    assert api.scheduler.evaluate(profile, False).reason == "insufficient_vram"
    hardware["memory"]["available_bytes"] = 1024**3
    assert api.scheduler.evaluate(profile, False).reason == "insufficient_system_memory"
    hardware["memory"]["available_bytes"] = 16 * 1024**3
    hardware["gpus"] = []
    assert api.scheduler.evaluate(profile, False).reason == "gpu_unavailable"


async def test_asset_symlink_and_database_traversal_are_rejected(image_env, tmp_path):
    initialize(api.db_path)
    outside = tmp_path / "private.txt"
    outside.write_text("private")
    root = api.settings.data_dir / "generated-assets"
    root.mkdir()
    (root / "symlink.png").symlink_to(outside)
    with connect(api.db_path) as db:
        for asset_id, filename in [("link", "symlink.png"), ("traversal", "../private.txt")]:
            db.execute("""INSERT INTO generated_assets(id,model,relative_path,mime_type,width,height,size_bytes)
                VALUES(?,'test',?,'image/png',128,128,7)""", (asset_id, filename))
    async with gateway() as client:
        for asset_id in ["link", "traversal"]:
            assert (await client.get(f"/api/v1/assets/{asset_id}", headers=ADMIN)).status_code == 404
            assert (await client.delete(f"/api/v1/assets/{asset_id}", headers=ADMIN)).status_code == 200
    assert outside.read_text() == "private"


async def test_provider_request_timeout_and_redirect_rejection():
    from nexusai.providers.comfyui import ComfyUIProvider
    from nexusai.providers.ollama import ProviderError

    async def timeout(request):
        raise httpx.ReadTimeout("synthetic timeout", request=request)

    provider = ComfyUIProvider("http://127.0.0.1:8188", transport=httpx.MockTransport(timeout))
    with pytest.raises(ProviderError) as error:
        await provider.checkpoints()
    assert error.value.status_code == 503

    paths = []

    def redirect(request):
        paths.append(request.url.path)
        return httpx.Response(302, headers={"location": "http://169.254.169.254/private"})

    provider = ComfyUIProvider("http://127.0.0.1:8188", transport=httpx.MockTransport(redirect))
    with pytest.raises(ProviderError) as error:
        await provider.checkpoints()
    assert error.value.status_code == 503
    assert paths == ["/models/checkpoints"]

    app = FastAPI()
    followed = asyncio.Event()
    redirected = asyncio.Event()

    @app.websocket("/ws")
    async def redirect_socket(websocket: WebSocket):
        await websocket.send_denial_response(RedirectResponse("/unexpected"))
        redirected.set()

    @app.websocket("/unexpected")
    async def unexpected(websocket: WebSocket):
        followed.set()
        await websocket.close()

    async with serve(app) as endpoint:
        provider = ComfyUIProvider(endpoint)
        ready = asyncio.Event()
        await asyncio.wait_for(provider.progress("test", ready, lambda value: None), 3)
        assert ready.is_set() and redirected.is_set() and not followed.is_set()


async def test_model_discovery_is_scope_and_provider_isolated(image_env, monkeypatch):
    async with gateway() as client:
        image, _ = await key(client, "image-models")
        text, _ = await key(client, "text-models", "inference")
        for alias, model, provider in [
            ("local-img", MODEL_NAME, "comfyui"),
            ("local-txt", MODEL["id"], "ollama"),
        ]:
            assert (await client.post("/api/v1/aliases", headers=ADMIN, json={
                "alias": alias, "model": model, "provider": provider,
            })).status_code == 201

        async def models(auth):
            response = await client.get("/v1/models", headers=auth)
            assert response.status_code == 200
            return {item["id"] for item in response.json()["data"]}

        assert await models(text) == {MODEL["id"], "local-txt"}
        assert await models(image) == {MODEL_NAME, "local-img"}
        assert (await client.post("/v1/chat/completions", headers=image, json={
            "model": MODEL["id"], "messages": [{"role": "user", "content": "test"}],
        })).status_code == 403
        assert (await client.post("/v1/images/generations", headers=text, json={
            "model": MODEL_NAME, "prompt": "test",
        })).status_code == 403
        status = api.ollama.status

        async def offline():
            return {"id": "ollama-local", "status": "disconnected"}

        monkeypatch.setattr(api.ollama, "status", offline)
        assert await models(image) == {MODEL_NAME, "local-img"}
        assert await models(ADMIN) == {MODEL_NAME, "local-img"}
        monkeypatch.setattr(api.ollama, "status", status)
        monkeypatch.setattr(api.settings, "comfyui_url", "http://127.0.0.1:1")
        assert await models(ADMIN) == {MODEL["id"], "local-txt"}
        assert await models(image) == set()


async def test_admin_recovers_lost_history_with_evidence_and_persistent_audit(image_env):
    mock, _ = image_env
    mock.submit_state = "running"
    async with gateway() as client:
        auth, _ = await key(client, "recover-owner")
        job_id = await submit(client, auth)
        running = await job(client, auth, job_id, lambda entry: entry["progress"] > 0.4)
        ref = running["provider_reference"]
        assert (await client.post(f"/api/v1/jobs/{job_id}/cancel", headers=auth)).status_code == 200
        await job(client, auth, job_id, terminal)
        route = f"/api/v1/admin/image-fences/{job_id}/recover"
        evidence = {"confirm_job_id": job_id, "evidence": "original_provider_process_stopped"}
        assert (await client.post(route, headers=auth, json=evidence)).status_code == 403
        assert (await client.post(route, headers=ADMIN, json=evidence | {
            "confirm_job_id": "job_" + "0" * 32,
        })).status_code == 422
        assert (await client.post(route, headers=ADMIN, json=evidence)).status_code == 409
        mock.states.clear()  # Original process stopped. Restart lost both queue and history.
        mock.queue_offline = True
        assert (await client.post(route, headers=ADMIN, json=evidence)).status_code == 503
        assert (await client.get("/api/v1/admin/image-fences", headers=ADMIN)).json()["data"]
        mock.queue_offline = False
        assert (await client.post(route, headers=ADMIN, json=evidence)).status_code == 200
        assert (await client.post(route, headers=ADMIN, json=evidence)).status_code == 404
        result = (await client.get("/api/v1/admin/image-fences", headers=ADMIN)).json()
        assert result["data"] == []
        recovered, = result["recoveries"]
        assert recovered["actor_id"] == "bootstrap-admin" and recovered["provider_reference"] == ref
        assert recovered["recovered_at"] and recovered["evidence"].endswith("empty_queue_verified")
        mock.submit_state = "done"
        next_id = await submit(client, auth)
        assert (await job(client, auth, next_id, terminal))["status"] == "Completed"
        initialize(api.db_path)
        with connect(api.db_path) as db:
            assert db.execute("SELECT count(*) FROM image_fence_recoveries").fetchone()[0] == 1


@pytest.mark.parametrize("invalidate", ["revoke", "expire", "deadline"])
async def test_image_text_image_queue_revalidates_credentials_and_deadlines(image_env, invalidate):
    mock, _ = image_env
    mock.submit_state = "running"
    async with gateway() as client:
        owner, _ = await key(client, "first")
        queued_key, _ = await key(client, "queued")
        first = await submit(client, owner)
        running = await job(client, owner, first, lambda entry: entry["progress"] > 0.4)
        response = await client.post("/api/v1/jobs", headers=INFERENCE, json={
            "model": MODEL["id"], "messages": [{"role": "user", "content": "queued text"}],
        })
        assert response.status_code == 202
        text = response.json()["id"]
        pending = await submit(client, queued_key)
        with connect(api.db_path) as db:
            owner_id = db.execute("SELECT owner_key_id FROM jobs WHERE id=?", (pending,)).fetchone()[0]
            if invalidate == "revoke":
                db.execute("UPDATE api_keys SET revoked=1 WHERE id=?", (owner_id,))
            elif invalidate == "expire":
                db.execute("UPDATE api_keys SET expires_at='2000-01-01T00:00:00Z' WHERE id=?", (owner_id,))
            else:
                provider, model, body, _ = api._JOB_PAYLOADS[pending]["image"]
                api._JOB_PAYLOADS[pending]["image"] = (provider, model, body, 0.0)
        mock.states[running["provider_reference"]] = "done"
        assert (await job(client, owner, first, terminal))["status"] == "Completed"
        assert (await job(client, INFERENCE, text, terminal))["status"] == "Completed"
        expected = "scheduler_queue_timeout" if invalidate == "deadline" else "job_authorization_expired"
        assert (await job(client, ADMIN, pending, terminal))["error_code"] == expected
        assert len(mock.references) == 1
        mock.submit_state = "done"
        last = await submit(client, owner)
        assert (await job(client, owner, last, terminal))["status"] == "Completed"
        assert api.scheduler.active_count == api.scheduler.waiting_count == 0


async def test_malformed_comfy_responses_are_not_confirmation():
    from nexusai.providers.comfyui import ComfyUIProvider
    from nexusai.providers.ollama import ProviderError

    reference = "synthetic"
    replies = [
        httpx.Response(400, json={"message": "proxy error"}),
        httpx.Response(200, json={"prompt_id": "different-reference"}),
        httpx.Response(200, json={reference: {"status": {"status_str": "success"}}}),
        httpx.Response(200, json={"queue_running": [[0, None]], "queue_pending": []}),
        httpx.Response(400, json={"error": {"type": "invalid_prompt"}, "node_errors": {}}),
    ]
    provider = ComfyUIProvider("http://127.0.0.1:8188", httpx.MockTransport(lambda _: replies.pop(0)))
    for action, code in [
        (provider.submit(reference, {}), "provider_unavailable"),
        (provider.submit(reference, {}), "provider_reference_unknown"),
        (provider.history(reference), "provider_response_invalid"),
        (provider.queue_snapshot(), "provider_response_invalid"),
        (provider.submit(reference, {}), "workflow_rejected"),
    ]:
        with pytest.raises(ProviderError) as exc:
            await action
        assert exc.value.code == code


def test_asset_batch_failure_rolls_back_registry_and_files(tmp_path, monkeypatch):
    from nexusai.auth import Principal
    from nexusai.images import ImageRequest

    initialize(api.db_path)
    original = api.write_asset
    writes = []

    def fail_second_write(root, filename, content):
        if writes:
            raise OSError("synthetic disk write failure")
        path = original(root, filename, content)
        writes.append(path)
        return path

    monkeypatch.setattr(api, "write_asset", fail_second_write)
    principal = Principal("key_synthetic", frozenset({"image:generate"}), "app_synthetic")
    with pytest.raises(OSError, match="synthetic"):
        api._save_images("job_synthetic", principal, MODEL_NAME, "provider-ref", ImageRequest(**IMAGE),
                         [b"one", b"two"])
    assert len(writes) == 1 and not writes[0].exists()
    with connect(api.db_path) as db:
        assert db.execute("SELECT count(*) FROM generated_assets").fetchone()[0] == 0
