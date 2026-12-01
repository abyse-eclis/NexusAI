import asyncio
import itertools

import pytest

from nexusai.api import app as api


@pytest.fixture(autouse=True)
def isolate_gateway_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "_JOB_QUEUE", asyncio.PriorityQueue(api.settings.max_jobs))
    monkeypatch.setattr(api, "_JOB_TASKS", {})
    monkeypatch.setattr(api, "_JOB_PAYLOADS", {})
    monkeypatch.setattr(api, "_JOB_SEQUENCE", itertools.count())
    monkeypatch.setattr(api, "db_path", tmp_path / "nexusai.sqlite3")
    monkeypatch.setattr(api.settings, "data_dir", tmp_path)
    monkeypatch.setattr(api.settings, "admin_api_key", "admin-test-secret")
    monkeypatch.setattr(api.settings, "inference_api_key", "inference-test-secret")
    monkeypatch.setattr(api.settings, "max_request_bytes", 2_097_152)
    monkeypatch.setattr(api.settings, "inference_timeout_seconds", 15)
    yield
