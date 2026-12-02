"""Loopback ComfyUI transport and built-in SD 1.5 workflow."""

import asyncio
import json
import re
from urllib.parse import urlsplit, urlunsplit

import httpx
from websockets.asyncio.client import connect as WebSocketConnect
from websockets.exceptions import WebSocketException

from nexusai.images import ImageRequest
from nexusai.providers.ollama import ProviderError


async def discover(port: int = 8188, transport=None) -> dict:
    endpoint = f"http://127.0.0.1:{port}"
    result = {
        "provider": "comfyui",
        "endpoint": endpoint,
        "status": "offline",
        "version": None,
        "checkpoints": None,
    }
    async with httpx.AsyncClient(
        base_url=endpoint, timeout=3, trust_env=False, transport=transport
    ) as client:
        try:
            stats = (await client.get("/system_stats")).raise_for_status().json()
            if not isinstance(stats, dict) or not isinstance(stats.get("system"), dict):
                raise ValueError("Invalid system information")
            result.update(status="connected", version=stats["system"].get("comfyui_version"))
            models = (await client.get("/models/checkpoints")).raise_for_status().json()
            if not isinstance(models, list) or not all(isinstance(m, str) for m in models):
                raise ValueError("Invalid checkpoint list")
            result["checkpoints"] = models
        except httpx.ConnectError:
            result["status"] = "offline"
        except (httpx.HTTPError, ValueError):
            result["status"] = "unavailable"
    return result


def local_endpoint(value: str) -> str:
    try:
        url = urlsplit(value)
        if (
            url.scheme != "http" or url.hostname not in {"127.0.0.1", "::1"}
            or url.username is not None or url.password is not None
            or not url.port or url.path not in {"", "/"} or url.query or url.fragment
            or any(char.isspace() for char in value)
        ):
            raise ValueError
    except ValueError:
        raise ValueError("ComfyUI must use an explicit HTTP loopback address and port") from None
    return urlunsplit((url.scheme, url.netloc, "", "", ""))


def output_prefix(reference: str) -> str:
    return "NexusAI_" + reference.replace("-", "")


def workflow(checkpoint: str, options: ImageRequest, seed: int, reference: str) -> dict:
    def node(kind, **inputs):
        return {"class_type": kind, "inputs": inputs}

    return {
        "1": node("CheckpointLoaderSimple", ckpt_name=checkpoint),
        "2": node("CLIPTextEncode", clip=["1", 1], text=options.prompt),
        "3": node("CLIPTextEncode", clip=["1", 1], text=options.negative_prompt),
        "4": node("EmptyLatentImage", width=options.width, height=options.height,
                  batch_size=options.batch_size),
        "5": node("KSampler", model=["1", 0], positive=["2", 0], negative=["3", 0],
                  latent_image=["4", 0], seed=seed, steps=options.steps,
                  cfg=options.cfg_scale, sampler_name=options.sampler,
                  scheduler=options.scheduler, denoise=1.0),
        "6": node("VAEDecode", samples=["5", 0], vae=["1", 2]),
        "7": node("SaveImage", images=["6", 0], filename_prefix=output_prefix(reference)),
    }


class _LoopbackWebSocket(WebSocketConnect):
    def process_redirect(self, exc: Exception) -> Exception:
        # A local provider must not redirect the gateway to another service.
        return exc


class ComfyUIProvider:
    def __init__(self, endpoint: str, transport=None):
        self.endpoint = local_endpoint(endpoint)
        self.transport = transport

    def client(self):
        return httpx.AsyncClient(
            base_url=self.endpoint, timeout=5, trust_env=False, transport=self.transport
        )

    async def request(self, method, path, **kwargs):
        try:
            async with asyncio.timeout(5), self.client() as client:
                async with client.stream(method, path, **kwargs) as response:
                    rejection = method == "POST" and path == "/prompt" and response.status_code == 400
                    if not rejection:
                        response.raise_for_status()
                    data = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        if len(data) + len(chunk) > 4 * 1024**2:
                            raise ProviderError("provider_response_invalid", "ComfyUI response exceeds limit")
                        data.extend(chunk)
                    body = json.loads(data) if data else None
                    if rejection:
                        error = body.get("error") if isinstance(body, dict) else None
                        if (
                            isinstance(error, dict) and isinstance(error.get("type"), str)
                            and isinstance(body.get("node_errors"), dict) and "prompt_id" not in body
                        ):
                            raise ProviderError("workflow_rejected", "ComfyUI rejected the workflow")
                        response.raise_for_status()
                    return body
        except (httpx.HTTPError, TimeoutError, ValueError) as exc:
            raise ProviderError("provider_unavailable", "ComfyUI request failed", 503) from exc

    async def status(self):
        stats = await self.request("GET", "/system_stats")
        system = stats.get("system") if isinstance(stats, dict) else None
        if not isinstance(system, dict):
            raise ProviderError("provider_response_invalid", "Invalid ComfyUI system information")
        args = system.get("argv")
        return {
            "id": "comfyui",
            "endpoint": self.endpoint,
            "status": "connected",
            "version": system.get("comfyui_version"),
            "metadata_disabled": isinstance(args, list) and "--disable-metadata" in args,
            "checkpoints": await self.checkpoints(),
        }

    async def checkpoints(self):
        items = await self.request("GET", "/models/checkpoints")
        if not isinstance(items, list) or any(not isinstance(item, str) for item in items):
            raise ProviderError("provider_response_invalid", "Invalid ComfyUI checkpoint list")
        return items

    async def submit(self, reference, graph):
        result = await self.request(
            "POST", "/prompt", json={"prompt_id": reference, "client_id": reference, "prompt": graph}
        )
        if not isinstance(result, dict) or result.get("prompt_id") != reference:
            raise ProviderError("provider_reference_unknown", "ComfyUI did not confirm the job ID")

    async def history(self, reference):
        result = await self.request("GET", f"/history/{reference}")
        if not isinstance(result, dict):
            raise ProviderError("provider_response_invalid", "Invalid ComfyUI history")
        entry = result.get(reference)
        if entry is None:
            return None
        status = entry.get("status") if isinstance(entry, dict) else None
        if (
            not isinstance(status, dict)
            or (status.get("status_str"), status.get("completed")) not in (
                ("success", True), ("error", False),
            )
            or type(status.get("completed")) is not bool
        ):
            raise ProviderError("provider_response_invalid", "Invalid ComfyUI job status")
        return entry

    async def queue_snapshot(self) -> dict[str, list[str]]:
        result = await self.request("GET", "/queue")
        if not isinstance(result, dict):
            raise ProviderError("provider_response_invalid", "Invalid ComfyUI queue")
        snapshot = {}
        for key in ("queue_running", "queue_pending"):
            rows = result.get(key)
            if not isinstance(rows, list) or any(
                not isinstance(row, list) or len(row) < 2 or not isinstance(row[1], str)
                for row in rows
            ):
                raise ProviderError("provider_response_invalid", "Invalid ComfyUI queue")
            snapshot[key] = [row[1] for row in rows]
        return snapshot

    async def queue(self, reference):
        for key, ids in (await self.queue_snapshot()).items():
            if reference in ids:
                return key
        return None

    async def cancel_pending(self, reference):
        if await self.queue(reference) != "queue_pending":
            return False
        await self.request("POST", "/queue", json={"delete": [reference]})
        return await self.queue(reference) is None

    async def progress(self, reference, ready, update):
        if self.transport is not None:
            ready.set()
            return
        try:
            async with _LoopbackWebSocket(
                self.endpoint.replace("http:", "ws:", 1) + f"/ws?clientId={reference}",
                open_timeout=1, close_timeout=1, proxy=None, max_size=1024**2,
            ) as socket:
                ready.set()
                async for event in socket:
                    if isinstance(event, str):
                        message = json.loads(event)
                        data = message.get("data", {})
                        if message.get("type") == "progress" and data.get("prompt_id") == reference:
                            value, maximum = data.get("value"), data.get("max")
                            if isinstance(value, int) and isinstance(maximum, int) and maximum > 0:
                                update(0.25 + 0.65 * max(0, min(1, value / maximum)))
        except (OSError, TimeoutError, WebSocketException, ValueError, AttributeError):
            pass
        finally:
            ready.set()

    async def output(self, reference, image, limit):
        if not isinstance(image, dict) or image.get("type") != "output":
            raise ProviderError("invalid_image_output", "Invalid ComfyUI output reference")
        name, directory = image.get("filename"), image.get("subfolder")
        if (
            not isinstance(name, str) or not re.fullmatch(re.escape(output_prefix(reference)) + r"_\d+_\.png", name)
            or directory != ""
        ):
            raise ProviderError("invalid_image_output", "Invalid ComfyUI output path")
        try:
            async with self.client() as client:
                async with client.stream(
                    "GET", "/view", params={"filename": name, "type": "output", "subfolder": ""}
                ) as response:
                    response.raise_for_status()
                    if response.headers.get("content-type", "").split(";")[0] != "image/png":
                        raise ProviderError("invalid_image_output", "Expected a PNG image")
                    contents = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        if len(contents) + len(chunk) > limit:
                            raise ProviderError("image_output_too_large", "ComfyUI output exceeds limit")
                        contents.extend(chunk)
                    return bytes(contents)
        except httpx.HTTPError as exc:
            raise ProviderError("provider_unavailable", "ComfyUI output could not be retrieved") from exc
