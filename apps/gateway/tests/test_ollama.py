import httpx
import pytest

from nexusai.providers.ollama import OllamaProvider, ProviderError


@pytest.mark.asyncio
async def test_status_lists_loaded_separately_from_installed():
    def handler(request):
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "test"})
        if request.url.path == "/api/tags":
            return httpx.Response(
                200, json={"models": [{"name": "qwen3:4b-instruct", "capabilities": ["tools"]}]}
            )
        return httpx.Response(200, json={"models": []})

    provider = OllamaProvider("http://ollama.test", transport=httpx.MockTransport(handler))
    status = await provider.status()
    assert status["status"] == "connected"
    assert status["capabilities"] == ["chat", "streaming", "tools"]
    assert status["models"][0]["name"] == "qwen3:4b-instruct"
    assert status["loaded_models"] == []


@pytest.mark.asyncio
async def test_nonstreaming_adapter_rejects_malformed_response():
    provider = OllamaProvider(
        "http://ollama.test",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"choices": []})),
    )
    with pytest.raises(ProviderError, match="malformed"):
        await provider.chat_completion({"model": "test", "messages": []})


@pytest.mark.asyncio
async def test_streaming_adapter_requires_sse_content_type():
    provider = OllamaProvider(
        "http://ollama.test",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"choices": []})),
    )
    with pytest.raises(ProviderError, match="SSE"):
        async for _ in provider.chat_stream({"model": "test", "messages": []}):
            pass


@pytest.mark.asyncio
async def test_thinking_control_uses_native_api_and_normalizes_openai_response():
    def handler(request):
        assert request.url.path == "/api/chat"
        body = request.read().decode()
        assert '"think":false' in body
        assert '"num_predict":16' in body
        return httpx.Response(200, json={
            "model": "qwen3:1.7b", "message": {"role": "assistant", "content": "OK"},
            "done": True, "done_reason": "stop", "prompt_eval_count": 4, "eval_count": 1,
            "load_duration": 1000,
        })

    provider = OllamaProvider("http://ollama.test", transport=httpx.MockTransport(handler))
    result = await provider.chat_completion({
        "model": "qwen3:1.7b", "messages": [{"role": "user", "content": "hi"}],
        "think": False, "max_tokens": 16,
    })
    assert result["choices"][0]["message"]["content"] == "OK"
    assert result["choices"][0]["finish_reason"] == "stop"
    assert result["usage"] == {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5}
    assert result["timings"]["load_duration"] == 1000


@pytest.mark.asyncio
async def test_thinking_control_stream_is_normalized_to_openai_sse():
    def handler(request):
        assert request.url.path == "/api/chat"
        return httpx.Response(
            200,
            content=(
                b'{"message":{"role":"assistant","content":"OK"},"done":false}\n'
                b'{"message":{"role":"assistant","content":""},"done":true,"done_reason":"stop","prompt_eval_count":2,"eval_count":1}\n'
            ),
            headers={"content-type": "application/x-ndjson"},
        )

    provider = OllamaProvider("http://ollama.test", transport=httpx.MockTransport(handler))
    chunks = [chunk async for chunk in provider.chat_stream({
        "model": "qwen3:1.7b", "messages": [{"role": "user", "content": "hi"}],
        "think": False, "stream": True, "stream_options": {"include_usage": True},
    })]
    assert b'"content":"OK"' in chunks[0]
    assert b'"finish_reason":"stop"' in chunks[1]
    assert b'"completion_tokens":1' in chunks[2]
    assert chunks[-1] == b"data: [DONE]\n\n"
