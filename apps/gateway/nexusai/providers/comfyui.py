"""Read-only discovery of a local ComfyUI server."""

import httpx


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
