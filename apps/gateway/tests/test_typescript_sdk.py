import asyncio
import os
import socket
from pathlib import Path

import pytest
import uvicorn
from test_sdk_contract import mock_provider

from nexusai.api import app as api


@pytest.mark.asyncio
async def test_official_openai_typescript_sdk_against_gateway(monkeypatch, tmp_path):
    mock_provider(monkeypatch)
    api.db_path = tmp_path / "nexusai.sqlite3"
    api.settings.data_dir = tmp_path
    api.settings.admin_api_key = "admin-test-secret"
    api.settings.inference_api_key = "inference-test-secret"

    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    config = uvicorn.Config(
        api.app, host="127.0.0.1", port=port, log_level="error", access_log=False
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started
        root = Path(__file__).resolve().parents[3]
        script = root / "apps/dashboard/tests/openai-sdk-integration.mjs"
        env = dict(os.environ)
        env["NEXUSAI_TEST_BASE_URL"] = f"http://127.0.0.1:{port}"
        env["NEXUSAI_TEST_API_KEY"] = "inference-test-secret"
        proc = await asyncio.create_subprocess_exec(
            "node",
            str(script),
            cwd=root / "apps/dashboard",
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
        assert proc.returncode == 0, output.decode(errors="replace")
        assert b"mock integration passed" in output
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=10)
