import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

from fastapi.testclient import TestClient

from nexusai.api import app as api


async def test_benchmark_stream_records_gateway_observed_metrics(monkeypatch):
    frames = [
        b'data: {"choices":[{"delta":{"content":"hello"},"finish_reason":null}]}\n\n',
        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":4,"completion_tokens":2}}\n\ndata: [DONE]\n\n',
    ]

    async def stream(_payload):
        for frame in frames:
            yield frame

    monkeypatch.setattr(api.ollama, "chat_stream", stream)
    result = await api._benchmark_stream({"model": "test"}, {})

    assert result["time_to_first_token_ms"] is not None
    assert result["total_inference_ms"] >= result["time_to_first_token_ms"]
    assert result["generated_text_chars"] == 5
    assert result["usage"] == {"prompt_tokens": 4, "completion_tokens": 2}
    assert result["finish_reason"] == "stop"


def test_admin_permissions_and_key_revocation(monkeypatch):
    async def provider_status():
        return {
            "id": "ollama-local",
            "provider": "ollama",
            "endpoint": "http://127.0.0.1:11434",
            "status": "connected",
            "version": "test",
            "models": [
                {
                    "name": "qwen3:1.7b",
                    "size": 1000,
                    "details": {"parameter_size": "2B"},
                    "capabilities": ["completion"],
                }
            ],
            "loaded_models": [],
            "capabilities": ["chat", "streaming"],
        }

    monkeypatch.setattr(api.ollama, "status", provider_status)
    with TestClient(api.app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/api/v1/system/hardware").status_code == 401
        admin = {"Authorization": "Bearer admin-test-secret"}
        assert (
            client.get("/api/v1/providers", headers=admin).json()["data"][0]["status"]
            == "connected"
        )
        response = client.post(
            "/api/v1/keys", headers=admin, json={"label": "test client", "scopes": ["inference"]}
        )
        assert response.status_code == 201
        key_data = response.json()
        inference = {"Authorization": f"Bearer {key_data['api_key']}"}
        assert client.get("/v1/models", headers=inference).status_code == 200
        assert client.get("/api/v1/providers", headers=inference).status_code == 403
        assert client.delete(f"/api/v1/keys/{key_data['id']}", headers=admin).status_code == 200
        assert client.get("/v1/models", headers=inference).status_code == 401


def test_alias_requires_installed_model(monkeypatch):
    async def provider_status():
        return {
            "id": "ollama-local",
            "provider": "ollama",
            "endpoint": "http://127.0.0.1:11434",
            "status": "connected",
            "version": "test",
            "models": [{"name": "qwen3:1.7b", "size": 1000}],
            "loaded_models": [],
            "capabilities": ["chat"],
        }

    monkeypatch.setattr(api.ollama, "status", provider_status)
    with TestClient(api.app) as client:
        headers = {"Authorization": "Bearer admin-test-secret"}
        missing = client.post(
            "/api/v1/aliases",
            headers=headers,
            json={"alias": "local-missing", "model": "missing:latest"},
        )
        assert missing.status_code == 404
        created = client.post(
            "/api/v1/aliases",
            headers=headers,
            json={"alias": "local-text-fast", "model": "qwen3:1.7b"},
        )
        assert created.status_code == 201


def test_bootstrap_session_is_http_only_and_logout_revokes_it():
    with TestClient(api.app) as client:
        response = client.post(
            "/api/v1/auth/session", headers={"Authorization": "Bearer admin-test-secret"}
        )
        assert response.status_code == 200
        cookie = response.headers["set-cookie"].lower()
        assert "httponly" in cookie
        assert "samesite=strict" in cookie
        assert "nx_session" in cookie
        assert client.get("/api/v1/providers").status_code == 200
        assert client.delete("/api/v1/auth/session").status_code == 200
        assert client.get("/api/v1/providers").status_code == 401


def test_application_key_rate_limit_and_disabled_application(monkeypatch):
    async def provider_status():
        return {"id": "ollama-local", "provider": "ollama", "status": "connected",
                "version": "test", "models": [{"name": "qwen3:1.7b", "details": {}}],
                "loaded_models": [], "capabilities": ["chat"]}

    monkeypatch.setattr(api.ollama, "status", provider_status)
    with TestClient(api.app) as client:
        admin = {"Authorization": "Bearer admin-test-secret"}
        app = client.post("/api/v1/applications", headers=admin,
                          json={"name": "test integration", "requests_per_minute": 10})
        assert app.status_code == 201
        app_id = app.json()["id"]
        issued = client.post("/api/v1/keys", headers=admin, json={
            "label": "scoped", "application_id": app_id, "scopes": ["inference"],
            "requests_per_minute": 1, "concurrency_limit": 1,
        })
        assert issued.status_code == 201
        token = {"Authorization": f"Bearer {issued.json()['api_key']}"}
        assert client.get("/v1/models", headers=token).status_code == 200
        assert client.get("/v1/models", headers=token).status_code == 429
        assert client.get("/api/v1/providers", headers=token).status_code == 403
        assert client.patch(f"/api/v1/applications/{app_id}?enabled=false", headers=admin).status_code == 200
        assert client.get("/v1/models", headers=token).status_code == 403


def test_expired_key_and_admin_scope_cannot_be_assigned_to_application():
    with TestClient(api.app) as client:
        admin = {"Authorization": "Bearer admin-test-secret"}
        app = client.post("/api/v1/applications", headers=admin, json={"name": "scope test"})
        bad = client.post("/api/v1/keys", headers=admin, json={
            "label": "invalid admin app key", "application_id": app.json()["id"],
            "scopes": ["admin"],
        })
        assert bad.status_code == 422
        issued = client.post("/api/v1/keys", headers=admin, json={
            "label": "expires", "scopes": ["inference"], "expires_in_days": 1,
        })
        key = issued.json()
        with api.connect(api.db_path) as db:
            db.execute("UPDATE api_keys SET expires_at='2000-01-01T00:00:00+00:00' WHERE id=?", (key["id"],))
        assert client.get("/v1/models", headers={"Authorization": f"Bearer {key['api_key']}"}).status_code == 401


def test_disallowed_browser_origin_cannot_mutate_session():
    with TestClient(api.app) as client:
        response = client.post(
            "/api/v1/auth/session",
            headers={
                "Authorization": "Bearer admin-test-secret",
                "Origin": "https://attacker.example",
            },
        )
        assert response.status_code == 403
        allowed = client.post(
            "/api/v1/auth/session",
            headers={"Origin": "http://127.0.0.1:3000"},
        )
        assert allowed.status_code == 401


def test_scheduler_admission_failure_is_normalized_to_openai_503(monkeypatch):
    async def provider_status():
        return {
            "id": "ollama-local", "provider": "ollama", "endpoint": "http://127.0.0.1:11434",
            "status": "connected", "version": "test",
            "models": [{"name": "qwen3:1.7b", "details": {"parameter_size": "2.0B", "quantization_level": "Q4_K_M"}}],
            "loaded_models": [], "capabilities": ["chat", "streaming"],
        }

    class RejectingScheduler:
        @asynccontextmanager
        async def reserve(self, *_args, **_kwargs):
            raise api.SchedulerError("insufficient_vram", "Not enough free VRAM")
            yield

    monkeypatch.setattr(api.ollama, "status", provider_status)
    monkeypatch.setattr(api, "scheduler", RejectingScheduler())
    with TestClient(api.app) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer inference-test-secret"},
            json={"model": "qwen3:1.7b", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    assert response.json()["error"]["code"] == "insufficient_vram"


def test_background_job_executes_and_persists_metadata_without_prompt(monkeypatch):
    async def provider_status():
        return {
            "id": "ollama-local", "provider": "ollama", "endpoint": "http://127.0.0.1:11434",
            "status": "connected", "version": "test",
            "models": [{"name": "qwen3:1.7b", "details": {"parameter_size": "2.0B", "quantization_level": "Q4_K_M"}}],
            "loaded_models": [], "capabilities": ["chat", "streaming"],
        }

    async def completion(payload):
        completion.payload = payload
        return {"choices": [{"message": {"content": "queued reply"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4}}

    monkeypatch.setattr(api.ollama, "status", provider_status)
    monkeypatch.setattr(api.ollama, "chat_completion", completion)
    monkeypatch.setattr(api.scheduler, "evaluate", lambda *_: SimpleNamespace(allowed=True))
    with TestClient(api.app) as client:
        created = client.post("/api/v1/jobs", headers={"Authorization": "Bearer admin-test-secret"}, json={
            "model": "qwen3:1.7b", "messages": [{"role": "user", "content": "private test prompt"}],
            "max_tokens": 8, "context_length": 512,
        })
        assert created.status_code == 202
        job_id = created.json()["id"]
        for _ in range(50):
            row = client.get(f"/api/v1/jobs/{job_id}", headers={"Authorization": "Bearer admin-test-secret"}).json()
            if row["status"] in {"Completed", "Failed"}:
                break
            time.sleep(0.02)
        assert row["status"] == "Completed"
        assert row["result_metadata"]
        assert completion.payload["think"] is False
        assert completion.payload["context_length"] == 512
        with api.connect(api.db_path) as db:
            stored = db.execute("SELECT details,result_metadata FROM jobs WHERE id=?", (job_id,)).fetchone()
        assert "private test prompt" not in (stored["details"] or "")
        assert "private test prompt" not in (stored["result_metadata"] or "")


def test_lifespan_recovers_active_persistent_jobs_as_interrupted():
    api.initialize(api.db_path)
    with api.connect(api.db_path) as db:
        db.execute("INSERT INTO jobs(id,status) VALUES('job-before-restart','Running')")
    with TestClient(api.app) as client:
        recovered = client.get("/api/v1/jobs/job-before-restart", headers={
            "Authorization": "Bearer admin-test-secret",
        })
    assert recovered.status_code == 200
    assert recovered.json()["status"] == "Interrupted"
    assert recovered.json()["error_code"] == "gateway_restarted"
