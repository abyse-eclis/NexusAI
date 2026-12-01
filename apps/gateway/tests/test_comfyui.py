import asyncio

import httpx

from nexusai.providers.comfyui import discover


def test_checkpoint_discovery():
    def respond(request):
        bodies = {"/system_stats": {"system": {"comfyui_version": "test"}},
                  "/models/checkpoints": ["local.safetensors"]}
        return httpx.Response(200, json=bodies[request.url.path])

    result = asyncio.run(discover(transport=httpx.MockTransport(respond)))
    assert result["status"] == "connected"
    assert result["checkpoints"] == ["local.safetensors"]


def test_invalid_server_does_not_report_empty_registry():
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=[]))
    result = asyncio.run(discover(transport=transport))
    assert result["status"] == "unavailable"
    assert result["checkpoints"] is None
