from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from openai import AsyncOpenAI

from nexusai.api import app as api

MODEL = {
    "id": "qwen3:1.7b",
    "object": "model",
    "owned_by": "ollama",
    "details": {"parameter_size": "2.0B", "quantization_level": "Q4_K_M"},
    "capabilities": ["completion", "tools"],
    "status": "loaded",
}


class MockScheduler:
    @asynccontextmanager
    async def reserve(self, *_args, **_kwargs):
        yield SimpleNamespace(allowed=True)


def mock_provider(monkeypatch):
    async def status():
        return {
            "id": "ollama-local",
            "provider": "ollama",
            "endpoint": "http://mock",
            "status": "connected",
            "version": "test",
            "models": [
                {
                    "name": MODEL["id"],
                    "size": 10,
                    "details": MODEL["details"],
                    "capabilities": MODEL["capabilities"],
                }
            ],
            "loaded_models": [{"name": MODEL["id"]}],
            "capabilities": ["chat", "streaming", "tools"],
        }

    async def completion(payload):
        completion.last_payload = payload
        return {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "created": 1,
            "model": payload["model"],
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "Mock provider reply"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7},
        }

    async def stream(_payload):
        import json

        event = {
            "id": "chatcmpl-test",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": MODEL["id"],
            "choices": [{"index": 0, "delta": {"content": "Mock "}, "finish_reason": None}],
        }
        yield f"data: {json.dumps(event)}\n\n".encode()
        event["choices"][0]["delta"]["content"] = "stream"
        yield f"data: {json.dumps(event)}\n\n".encode()
        event["choices"][0]["delta"] = {}
        event["choices"][0]["finish_reason"] = "stop"
        yield f"data: {json.dumps(event)}\n\n".encode()
        yield b"data: [DONE]\n\n"

    monkeypatch.setattr(api.ollama, "status", status)
    monkeypatch.setattr(api.ollama, "chat_completion", completion)
    monkeypatch.setattr(api.ollama, "chat_stream", stream)
    monkeypatch.setattr(api, "scheduler", MockScheduler())
    return completion


@pytest.mark.asyncio
async def test_official_openai_python_sdk_nonstream_and_stream(monkeypatch):
    completion = mock_provider(monkeypatch)
    async with api.app.router.lifespan_context(api.app):
        transport = httpx.ASGITransport(app=api.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://nexusai.test"
        ) as http_client:
            client = AsyncOpenAI(
                api_key="inference-test-secret",
                base_url="http://nexusai.test/v1",
                http_client=http_client,
            )
            models = await client.models.list()
            assert MODEL["id"] in {model.id for model in models.data}
            result = await client.chat.completions.create(
                model=MODEL["id"],
                messages=[
                    {"role": "system", "content": "Be concise"},
                    {"role": "user", "content": "Say hello"},
                ],
                temperature=0.2,
                max_tokens=12,
            )
            assert result.choices[0].message.content == "Mock provider reply"
            assert result.usage.total_tokens == 7
            assert completion.last_payload["temperature"] == 0.2
            assert completion.last_payload["max_tokens"] == 12
            stream = await client.chat.completions.create(
                model=MODEL["id"],
                messages=[{"role": "user", "content": "Stream hello"}],
                stream=True,
            )
            chunks = [chunk async for chunk in stream]
            assert (
                "".join(chunk.choices[0].delta.content or "" for chunk in chunks) == "Mock stream"
            )
            await client.close()


@pytest.mark.asyncio
async def test_openai_errors_for_auth_and_invalid_model(monkeypatch):
    mock_provider(monkeypatch)
    async with api.app.router.lifespan_context(api.app):
        transport = httpx.ASGITransport(app=api.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://nexusai.test"
        ) as http_client:
            invalid_key = AsyncOpenAI(
                api_key="invalid", base_url="http://nexusai.test/v1", http_client=http_client
            )
            with pytest.raises(Exception) as error:
                await invalid_key.models.list()
            assert getattr(error.value, "status_code", None) == 401
            client = AsyncOpenAI(
                api_key="inference-test-secret",
                base_url="http://nexusai.test/v1",
                http_client=http_client,
            )
            with pytest.raises(Exception) as error:
                await client.chat.completions.create(
                    model="missing:model", messages=[{"role": "user", "content": "x"}]
                )
            assert getattr(error.value, "status_code", None) == 404
            await client.close()
            await invalid_key.close()
