from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlsplit

import httpx


class ProviderError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 502):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class OllamaProvider:
    def __init__(
        self,
        base_url: str,
        timeout_seconds: float = 180,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.transport = transport

    def _timeout(self) -> httpx.Timeout:
        return httpx.Timeout(self.timeout_seconds, connect=5, write=30, pool=5)

    async def get(self, path: str) -> Any:
        try:
            async with httpx.AsyncClient(timeout=5.0, transport=self.transport) as client:
                response = await client.get(f"{self.base_url}{path}")
                response.raise_for_status()
                return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderError(
                "provider_unavailable", "Ollama is unavailable or returned invalid data", 503
            ) from exc

    async def status(self) -> dict[str, Any]:
        try:
            version = await self.get("/api/version")
            tags = await self.get("/api/tags")
            ps = await self.get("/api/ps")
            models = tags.get("models", [])
            loaded = ps.get("models", [])
            if (
                not isinstance(models, list) or not isinstance(loaded, list)
                or not all(isinstance(model, dict) for model in (*models, *loaded))
            ):
                raise ProviderError(
                    "provider_invalid_response", "Ollama returned invalid model registry data"
                )
            model_capabilities = {cap for model in models for cap in model.get("capabilities", [])}
            capabilities = ["chat", "streaming"]
            if "tools" in model_capabilities:
                capabilities.append("tools")
            return {
                "id": "ollama-local",
                "provider": "ollama",
                "endpoint": self.base_url,
                "status": "connected",
                "version": version.get("version"),
                "models": models,
                "loaded_models": loaded,
                "capabilities": capabilities,
            }
        except (ProviderError, AttributeError, TypeError, ValueError) as exc:
            return {
                "id": "ollama-local",
                "provider": "ollama",
                "endpoint": self.base_url,
                "status": "disconnected",
                "error": str(exc),
                "models": [],
                "loaded_models": [],
                "capabilities": [],
            }

    async def model_resident(self, model: str) -> bool:
        """Use Ollama's current /api/ps placement as an estimate input, never as ownership."""
        if urlsplit(self.base_url).hostname not in {"127.0.0.1", "::1"}:
            return False
        try:
            result = await self.get("/api/ps")
        except ProviderError:
            return False
        rows = result.get("models") if isinstance(result, dict) else None
        if not isinstance(rows, list):
            return False
        return any(
            isinstance(row, dict) and (row.get("name") or row.get("model")) == model
            and type(row.get("size")) is int and type(row.get("size_vram")) is int
            and 0 < row["size"] <= row["size_vram"]
            for row in rows
        )

    async def chat_completion(self, payload: dict[str, Any]) -> dict[str, Any]:
        if isinstance(payload.get("think"), bool):
            return await self._native_chat_completion(payload)
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout(), transport=self.transport
            ) as client:
                response = await client.post(f"{self.base_url}/v1/chat/completions", json=payload)
                response.raise_for_status()
                result = response.json()
            choices = result.get("choices") if isinstance(result, dict) else None
            if (
                not isinstance(choices, list)
                or not choices
                or not isinstance(choices[0], dict)
                or not isinstance(choices[0].get("message"), dict)
            ):
                raise ProviderError(
                    "provider_invalid_response", "Ollama returned a malformed completion"
                )
            return result
        except httpx.TimeoutException as exc:
            raise ProviderError("provider_timeout", "Ollama inference timed out", 504) from exc
        except httpx.HTTPStatusError as exc:
            raise ProviderError(
                "provider_error", "Ollama rejected the inference request", 502
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderError("provider_unavailable", "Could not connect to Ollama", 503) from exc
        except ValueError as exc:
            raise ProviderError(
                "provider_invalid_response", "Ollama returned invalid JSON"
            ) from exc

    async def chat_stream(self, payload: dict[str, Any]) -> AsyncIterator[bytes]:
        if isinstance(payload.get("think"), bool):
            async for chunk in self._native_chat_stream(payload):
                yield chunk
            return
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout(), transport=self.transport
            ) as client:
                async with client.stream(
                    "POST", f"{self.base_url}/v1/chat/completions", json=payload
                ) as response:
                    response.raise_for_status()
                    if "text/event-stream" not in response.headers.get("content-type", ""):
                        raise ProviderError(
                            "provider_invalid_response", "Ollama did not return an SSE stream"
                        )
                    async for chunk in response.aiter_raw():
                        if chunk:
                            yield chunk
        except asyncio.CancelledError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderError(
                "provider_timeout", "Ollama streaming request timed out", 504
            ) from exc
        except httpx.HTTPStatusError as exc:
            raise ProviderError(
                "provider_error", "Ollama rejected the streaming request", 502
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderError("provider_unavailable", "Could not connect to Ollama", 503) from exc

    @staticmethod
    def _native_payload(payload: dict[str, Any]) -> dict[str, Any]:
        options = dict(payload.get("options") or {})
        for source, target in (
            ("temperature", "temperature"),
            ("top_p", "top_p"),
            ("seed", "seed"),
            ("max_tokens", "num_predict"),
            ("stop", "stop"),
        ):
            if source in payload:
                options[target] = payload[source]
        if payload.get("context_length") is not None:
            options["num_ctx"] = payload["context_length"]
        native: dict[str, Any] = {
            "model": payload["model"],
            "messages": payload["messages"],
            "think": payload["think"],
            "stream": bool(payload.get("stream", False)),
        }
        if options:
            native["options"] = options
        response_format = payload.get("response_format") or {}
        if response_format.get("type") == "json_object":
            native["format"] = "json"
        elif response_format.get("json_schema"):
            native["format"] = response_format["json_schema"].get("schema", "json")
        if payload.get("tools"):
            native["tools"] = payload["tools"]
        if payload.get("keep_alive") is not None:
            native["keep_alive"] = payload["keep_alive"]
        return native

    @staticmethod
    def _native_result(result: dict[str, Any], model: str) -> dict[str, Any]:
        message = result.get("message") or {}
        prompt_tokens = result.get("prompt_eval_count")
        completion_tokens = result.get("eval_count")
        usage = None
        if prompt_tokens is not None or completion_tokens is not None:
            prompt = int(prompt_tokens or 0)
            completion = int(completion_tokens or 0)
            usage = {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}
        timings = {
            key: result[key]
            for key in ("total_duration", "load_duration", "prompt_eval_duration", "eval_duration")
            if result.get(key) is not None
        }
        completion_message: dict[str, Any] = {"role": message.get("role", "assistant"), "content": message.get("content", "")}
        if message.get("thinking"):
            completion_message["reasoning_content"] = message["thinking"]
        if message.get("tool_calls"):
            completion_message["tool_calls"] = message["tool_calls"]
        output: dict[str, Any] = {
            "id": "chatcmpl-" + str(int(time.time() * 1_000_000)),
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "message": completion_message, "finish_reason": result.get("done_reason") or ("stop" if result.get("done") else None)}],
        }
        if usage is not None:
            output["usage"] = usage
        if timings:
            output["timings"] = timings
        return output

    async def _native_chat_completion(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=self._timeout(), transport=self.transport) as client:
                response = await client.post(f"{self.base_url}/api/chat", json=self._native_payload(payload))
                response.raise_for_status()
                result = response.json()
            if not isinstance(result, dict) or not isinstance(result.get("message"), dict):
                raise ProviderError("provider_invalid_response", "Ollama returned a malformed chat response")
            return self._native_result(result, payload["model"])
        except httpx.TimeoutException as exc:
            raise ProviderError("provider_timeout", "Ollama inference timed out", 504) from exc
        except httpx.HTTPStatusError as exc:
            raise ProviderError("provider_error", "Ollama rejected the inference request", 502) from exc
        except httpx.HTTPError as exc:
            raise ProviderError("provider_unavailable", "Could not connect to Ollama", 503) from exc
        except ValueError as exc:
            raise ProviderError("provider_invalid_response", "Ollama returned invalid JSON") from exc

    async def _native_chat_stream(self, payload: dict[str, Any]) -> AsyncIterator[bytes]:
        request_id = "chatcmpl-nx-" + str(int(time.time() * 1000))
        created = int(time.time())
        model = payload["model"]
        try:
            async with httpx.AsyncClient(timeout=self._timeout(), transport=self.transport) as client:
                async with client.stream("POST", f"{self.base_url}/api/chat", json=self._native_payload(payload)) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if not line:
                            continue
                        try:
                            event = json.loads(line)
                        except json.JSONDecodeError as exc:
                            raise ProviderError("provider_invalid_response", "Ollama returned malformed streaming JSON") from exc
                        message = event.get("message") or {}
                        delta: dict[str, Any] = {}
                        if message.get("content"):
                            delta["content"] = message["content"]
                        if message.get("thinking"):
                            delta["reasoning_content"] = message["thinking"]
                        if message.get("tool_calls"):
                            delta["tool_calls"] = message["tool_calls"]
                        finish = event.get("done_reason") if event.get("done") else None
                        chunk: dict[str, Any] = {"id": request_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                        timing_fields = ("total_duration", "load_duration", "prompt_eval_duration", "eval_duration")
                        timings = {field: event[field] for field in timing_fields if event.get(field) is not None}
                        if timings:
                            chunk["timings"] = timings
                        yield f"data: {json.dumps(chunk, separators=(',', ':'))}\n\n".encode()
                        if event.get("done") and payload.get("stream_options", {}).get("include_usage"):
                            prompt = int(event.get("prompt_eval_count") or 0)
                            completion = int(event.get("eval_count") or 0)
                            usage_chunk = {"id": request_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [], "usage": {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}, "timings": timings}
                            yield f"data: {json.dumps(usage_chunk, separators=(',', ':'))}\n\n".encode()
                        if event.get("done"):
                            yield b"data: [DONE]\n\n"
                            return
        except asyncio.CancelledError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderError("provider_timeout", "Ollama streaming request timed out", 504) from exc
        except httpx.HTTPStatusError as exc:
            raise ProviderError("provider_error", "Ollama rejected the inference request", 502) from exc
        except httpx.HTTPError as exc:
            raise ProviderError("provider_unavailable", "Could not connect to Ollama", 503) from exc
