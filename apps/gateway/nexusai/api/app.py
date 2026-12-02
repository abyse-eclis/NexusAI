from __future__ import annotations

import asyncio
import base64
import hashlib
import itertools
import json
import secrets
import time
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from nexusai.auth import Principal, RequestLimiter
from nexusai.core.config import get_settings
from nexusai.hardware.discovery import hardware_snapshot, live_metrics
from nexusai.images import ImageRequest, OpenAIImageRequest
from nexusai.providers.comfyui import ComfyUIProvider, workflow
from nexusai.providers.comfyui import discover as discover_comfyui
from nexusai.providers.ollama import OllamaProvider, ProviderError
from nexusai.scheduler import ResourceScheduler, SchedulerError
from nexusai.storage.database import connect, initialize
from nexusai.storage.images import asset_root, clean_png, delete_asset_file, read_asset, write_asset

settings = get_settings()
db_path = settings.data_dir / "nexusai.sqlite3"
ollama = OllamaProvider(settings.ollama_url, settings.inference_timeout_seconds)
limiter = RequestLimiter()
scheduler = ResourceScheduler(
    settings.reserve_vram_mib,
    settings.reserve_ram_mib,
    settings.queue_timeout_seconds,
    settings.scheduler_mode,
)
SESSION_COOKIE = "nexusai_session"
SESSION_TTL_HOURS = 8
_SHUTTING_DOWN = False


class ReleasingStreamingResponse(StreamingResponse):
    def __init__(self, content, stack: AsyncExitStack, **kwargs):
        super().__init__(content, **kwargs)
        self.stack = stack

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.stack.aclose()


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _SHUTTING_DOWN
    _SHUTTING_DOWN = False
    initialize(db_path)
    with connect(db_path) as db:
        stored = {
            row["key"]: row["value"] for row in db.execute("SELECT key,value FROM app_settings")
        }
    if stored.get("scheduler_mode"):
        settings.scheduler_mode = stored["scheduler_mode"]
        scheduler.mode = settings.scheduler_mode
    settings.reserve_vram_mib = int(stored.get("reserve_vram_mib", settings.reserve_vram_mib))
    settings.reserve_ram_mib = int(stored.get("reserve_ram_mib", settings.reserve_ram_mib))
    scheduler.reserve_vram_bytes = settings.reserve_vram_mib * 1024**2
    scheduler.reserve_ram_bytes = settings.reserve_ram_mib * 1024**2
    if not settings.admin_api_key:
        key_file = settings.data_dir / "admin.key"
        if not key_file.exists():
            settings.data_dir.mkdir(parents=True, exist_ok=True)
            key_file.write_text("nx_admin_" + secrets.token_urlsafe(32) + "\n")
            key_file.chmod(0o600)
        settings.admin_api_key = key_file.read_text().strip()
    with connect(db_path) as db:
        db.execute(
            "UPDATE jobs SET status='Interrupted',error_code='gateway_restarted',completed_at=CURRENT_TIMESTAMP "
            "WHERE status IN ('Pending','Waiting for resources','Loading model','Running')"
        )
        db.execute(
            "UPDATE benchmark_runs SET status='Interrupted',error_code='gateway_restarted',completed_at=CURRENT_TIMESTAMP "
            "WHERE status IN ('Pending','Waiting for resources','Running')"
        )
        db.execute("DELETE FROM web_sessions WHERE expires_at < ?", (_utc_iso(),))
    try:
        await _reconcile_images()
    except SchedulerError:
        # Keep management endpoints available while reservations fail closed.
        pass
    worker = asyncio.create_task(_job_worker())
    try:
        yield
    finally:
        _SHUTTING_DOWN = True
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        active_jobs = list(_JOB_TASKS.values())
        for task in active_jobs:
            task.cancel()
        if active_jobs:
            await asyncio.gather(*active_jobs, return_exceptions=True)
        with connect(db_path) as db:
            db.execute(
                "UPDATE jobs SET status='Interrupted',error_code='gateway_shutdown',completed_at=CURRENT_TIMESTAMP WHERE status IN ('Pending','Waiting for resources','Loading model','Running')"
            )
            db.execute(
                "DELETE FROM jobs WHERE provider_unconfirmed=0 AND status IN ('Completed','Failed','Cancelled','Interrupted') AND completed_at < datetime('now','-30 days')"
            )


app = FastAPI(title="NexusAI Gateway", version="0.1.0-alpha", lifespan=lifespan)
_BROWSER_ORIGINS = {"http://127.0.0.1:3000", "http://localhost:3000"}
app.add_middleware(
    CORSMiddleware,
    allow_origins=sorted(_BROWSER_ORIGINS),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-Request-ID", "Idempotency-Key"],
)


def _utc_iso(value: datetime | None = None) -> str:
    return (value or datetime.now(UTC)).isoformat(timespec="seconds")


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _openai_error(
    code: str, message: str, error_type: str = "invalid_request_error"
) -> dict[str, Any]:
    return {"error": {"message": message, "type": error_type, "code": code, "param": None}}


@app.middleware("http")
async def limit_request_size(request: Request, call_next):
    origin = request.headers.get("origin")
    if (
        request.method in {"POST", "PUT", "PATCH", "DELETE"}
        and origin is not None
        and origin not in _BROWSER_ORIGINS
    ):
        return JSONResponse(
            {"detail": "Origin is not allowed for state-changing requests"}, status_code=403
        )
    size = request.headers.get("content-length")
    if size and size.isdigit() and int(size) > settings.max_request_bytes:
        if request.url.path.startswith("/v1/"):
            return JSONResponse(
                _openai_error(
                    "request_too_large", "Request body exceeds the configured size limit"
                ),
                status_code=413,
            )
        return JSONResponse(
            {"detail": "Request body exceeds the configured size limit"}, status_code=413
        )
    return await call_next(request)


@app.exception_handler(HTTPException)
async def http_error_handler(request: Request, exc: HTTPException):
    if request.url.path.startswith("/v1/"):
        codes = {
            401: "authentication_error",
            403: "permission_denied",
            404: "model_not_found",
            413: "request_too_large",
            429: "rate_limit_exceeded",
        }
        code = codes.get(exc.status_code, "request_error")
        message = str(exc.detail)
        if isinstance(exc.detail, dict):
            message = str(exc.detail.get("message", "Request failed"))
            code = str(exc.detail.get("code", code))
        return JSONResponse(
            _openai_error(code, message), status_code=exc.status_code, headers=exc.headers
        )
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    if request.url.path.startswith("/v1/"):
        return JSONResponse(
            _openai_error("invalid_request_error", "Request validation failed"), status_code=422
        )
    errors = exc.errors()
    if request.url.path == "/api/v1/images/jobs":
        errors = [{key: error[key] for key in ("loc", "type", "msg")} for error in errors]
    return JSONResponse({"detail": errors}, status_code=422)


async def authenticate(
    request: Request,
    authorization: str | None = Header(default=None),
) -> Principal:
    if authorization and authorization.startswith("Bearer "):
        token = authorization[7:].strip()
        if settings.admin_api_key and secrets.compare_digest(token, settings.admin_api_key):
            return Principal(
                "bootstrap-admin",
                frozenset({"admin", "inference"}),
                requests_per_minute=10000,
                concurrency_limit=2,
            )
        if settings.inference_api_key and secrets.compare_digest(token, settings.inference_api_key):
            return Principal(
                "bootstrap-inference",
                frozenset({"inference"}),
                requests_per_minute=settings.default_requests_per_minute,
                concurrency_limit=1,
            )
        if not token:
            raise HTTPException(401, "Invalid API key")
        with connect(db_path) as db:
            row = db.execute(
                "SELECT k.id,k.scopes,k.application_id,k.expires_at,k.requests_per_minute,k.concurrency_limit,"
                "a.enabled,a.requests_per_minute AS app_rpm,a.concurrency_limit AS app_concurrency "
                "FROM api_keys k LEFT JOIN applications a ON a.id=k.application_id "
                "WHERE k.secret_hash=? AND k.revoked=0",
                (_hash(token),),
            ).fetchone()
            if row:
                if row["expires_at"] and row["expires_at"] <= _utc_iso():
                    raise HTTPException(401, "API key expired")
                if row["application_id"] and not row["enabled"]:
                    raise HTTPException(403, "Application is disabled")
                db.execute(
                    "UPDATE api_keys SET last_used_at=CURRENT_TIMESTAMP WHERE id=?", (row["id"],)
                )
                rpm = min(row["requests_per_minute"], row["app_rpm"] or row["requests_per_minute"])
                concurrency = min(
                    row["concurrency_limit"], row["app_concurrency"] or row["concurrency_limit"]
                )
                return Principal(
                    row["id"],
                    frozenset(row["scopes"].split(",")),
                    row["application_id"],
                    rpm,
                    concurrency,
                )
    else:
        token = request.cookies.get(SESSION_COOKIE, "")
        if token:
            with connect(db_path) as db:
                row = db.execute(
                    "SELECT scopes,expires_at FROM web_sessions WHERE token_hash=?", (_hash(token),)
                ).fetchone()
                if row and row["expires_at"] > _utc_iso():
                    return Principal(
                        "web-session",
                        frozenset(row["scopes"].split(",")),
                        requests_per_minute=10000,
                        concurrency_limit=2,
                    )
    raise HTTPException(401, "Bearer API key or authenticated session required")


async def require_admin(principal: Principal = Depends(authenticate)) -> Principal:
    if "admin" not in principal.scopes:
        raise HTTPException(403, "Admin permission required")
    return principal


async def require_inference(principal: Principal = Depends(authenticate)) -> Principal:
    if "inference" not in principal.scopes and "admin" not in principal.scopes:
        raise HTTPException(403, "Inference permission required")
    return principal


def _request_id(request: Request) -> str:
    supplied = request.headers.get("X-Request-ID", "")
    return (
        supplied[:128]
        if supplied and all(ch.isalnum() or ch in "._-" for ch in supplied)
        else str(uuid.uuid4())
    )


def _model_list(provider: dict[str, Any]) -> list[dict[str, Any]]:
    loaded = {item.get("name") or item.get("model") for item in provider.get("loaded_models", [])}
    models = []
    for item in provider.get("models", []):
        native = item.get("name", "")
        models.append(
            {
                "id": native,
                "object": "model",
                "owned_by": "ollama",
                "size_bytes": item.get("size"),
                "details": item.get("details", {}),
                "capabilities": item.get("capabilities", []),
                "status": "loaded" if native in loaded else "installed",
            }
        )
    return models


async def _connected_provider() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    status = await ollama.status()
    if status.get("status") != "connected":
        raise ProviderError("provider_unavailable", "Ollama is not available", 503)
    return status, _model_list(status)


@app.exception_handler(ProviderError)
async def provider_error_handler(_: Request, exc: ProviderError):
    return JSONResponse(
        _openai_error(exc.code, str(exc), "provider_error"), status_code=exc.status_code
    )


@app.exception_handler(SchedulerError)
async def scheduler_error_handler(request: Request, exc: SchedulerError):
    detail = {"code": exc.code, "message": str(exc)}
    if exc.admission:
        detail["resources"] = {
            "estimated_vram_bytes": exc.admission.estimated_vram_bytes,
            "estimated_total_vram_bytes": exc.admission.estimated_total_vram_bytes,
            "available_vram_bytes": exc.admission.available_vram_bytes,
            "available_ram_bytes": exc.admission.available_ram_bytes,
            "non_free_vram_bytes": exc.admission.non_free_vram_bytes,
        }
    if request.url.path.startswith("/v1/"):
        return JSONResponse(
            _openai_error(exc.code, str(exc), "resource_error"),
            status_code=503,
            headers={"Retry-After": "5"},
        )
    return JSONResponse({"detail": detail}, status_code=503, headers={"Retry-After": "5"})


@app.get("/health")
async def health():
    return {"status": "ok", "version": app.version}


@app.get("/ready")
async def ready():
    return {"status": "ready", "database": db_path.exists()}


@app.post("/api/v1/auth/session", status_code=200)
async def create_web_session(
    request: Request, response: Response, _: Principal = Depends(require_admin)
):
    token = "nx_session_" + secrets.token_urlsafe(32)
    expires = _utc_iso(datetime.now(UTC) + timedelta(hours=SESSION_TTL_HOURS))
    with connect(db_path) as db:
        db.execute(
            "INSERT INTO web_sessions(token_hash,scopes,expires_at) VALUES(?,?,?)",
            (_hash(token), "admin,inference", expires),
        )
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_TTL_HOURS * 3600,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="strict",
        path="/",
    )
    response.headers["Cache-Control"] = "no-store"
    return {"authenticated": True, "expires_at": expires}


@app.delete("/api/v1/auth/session", status_code=200)
async def delete_web_session(
    request: Request, response: Response, _: Principal = Depends(require_admin)
):
    token = request.cookies.get(SESSION_COOKIE, "")
    if token:
        with connect(db_path) as db:
            db.execute("DELETE FROM web_sessions WHERE token_hash=?", (_hash(token),))
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="strict")
    return {"authenticated": False}


@app.get("/api/v1/system/hardware")
async def system_hardware(_: Principal = Depends(require_admin)):
    return hardware_snapshot()


@app.get("/api/v1/system/resources")
async def system_resources(_: Principal = Depends(require_admin)):
    data = live_metrics()
    return {
        **data,
        "scheduler": {
            "mode": scheduler.mode,
            "active": scheduler.active_count,
            "waiting": scheduler.waiting_count,
            "max_concurrent": 1,
            "ownership": "NexusAI tracks only its own in-flight requests",
        },
    }


@app.get("/api/v1/providers")
async def list_providers(_: Principal = Depends(require_admin)):
    return {"data": [await ollama.status(), await _image_provider_status()]}


@app.get("/api/v1/providers/comfyui")
async def comfyui_status(port: int | None = None, _: Principal = Depends(require_admin)):
    if port is None:
        return await _image_provider_status()
    if not 1 <= port <= 65535:
        raise HTTPException(422, "Invalid local port")
    return await discover_comfyui(port)


async def _asset_principal(principal: Principal = Depends(authenticate)) -> Principal:
    if not ({"admin", "inference", "image:generate"} & principal.scopes):
        raise HTTPException(403, "Asset permission required")
    return principal


@app.get("/api/v1/assets")
async def generated_assets(principal: Principal = Depends(_asset_principal)):
    with connect(db_path) as db:
        if "admin" in principal.scopes:
            rows = db.execute("SELECT id,job_id,model,mime_type,width,height,size_bytes,created_at,provider,provider_reference FROM generated_assets ORDER BY created_at DESC LIMIT 100").fetchall()
        else:
            rows = db.execute("""SELECT id,job_id,model,mime_type,width,height,size_bytes,created_at,provider,provider_reference FROM generated_assets WHERE application_id=? AND (provider IS NULL OR ?)
                ORDER BY created_at DESC LIMIT 100""", (principal.application_id, "image:generate" in principal.scopes)).fetchall()
    return {"data": [dict(row) for row in rows]}


@app.get("/api/v1/assets/{asset_id}")
async def get_generated_asset(
    asset_id: str, download: bool = True, principal: Principal = Depends(_asset_principal)
):
    with connect(db_path) as db:
        row = db.execute("SELECT * FROM generated_assets WHERE id=?", (asset_id,)).fetchone()
    if not row or ("admin" not in principal.scopes and (
        principal.application_id is None or row["application_id"] != principal.application_id
        or (row["provider"] == "comfyui" and "image:generate" not in principal.scopes)
    )):
        raise HTTPException(404, "Asset not found")
    try:
        content = read_asset(
            asset_root(settings.data_dir, settings.image_asset_dir), row["relative_path"], row["size_bytes"]
        )
    except (OSError, ValueError):
        raise HTTPException(404, "Asset not found") from None
    disposition = "attachment" if download else "inline"
    return Response(content, media_type=row["mime_type"], headers={
        "Content-Disposition": f'{disposition}; filename="{row["id"]}.png"',
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
    })


@app.delete("/api/v1/assets/{asset_id}")
async def delete_generated_asset(asset_id: str, principal: Principal = Depends(_asset_principal)):
    with connect(db_path) as db:
        row = db.execute("SELECT * FROM generated_assets WHERE id=?", (asset_id,)).fetchone()
        if not row or ("admin" not in principal.scopes and (
        principal.application_id is None or row["application_id"] != principal.application_id
        or (row["provider"] == "comfyui" and "image:generate" not in principal.scopes)
    )):
            raise HTTPException(404, "Asset not found")
        try:
            delete_asset_file(asset_root(settings.data_dir, settings.image_asset_dir), row["relative_path"])
        except ValueError:
            # Remove the invalid registry entry without touching its purported target.
            pass
        except OSError as exc:
            raise HTTPException(503, "Asset could not be removed; retry the deletion") from exc
        db.execute("DELETE FROM generated_assets WHERE id=?", (asset_id,))
    return {"id": asset_id, "deleted": True}


@app.post("/api/v1/providers/ollama/test")
async def test_ollama(_: Principal = Depends(require_admin)):
    status = await ollama.status()
    return {
        "status": status.get("status"),
        "version": status.get("version"),
        "model_count": len(status.get("models", [])),
    }


@app.get("/api/v1/models")
async def registry_models(_: Principal = Depends(require_admin)):
    status = await ollama.status()
    image = await _image_provider_status()
    models = _model_list(status) + image["models"]
    with connect(db_path) as db:
        aliases = db.execute("SELECT alias,provider,native_model FROM aliases").fetchall()
    return {"provider": status["id"], "data": models, "aliases": [dict(row) for row in aliases]}


@app.get("/v1/models")
async def public_models(principal: Principal = Depends(_asset_principal)):
    await limiter.consume(principal)
    text_allowed = bool({"admin", "inference"} & principal.scopes)
    image_allowed = "admin" in principal.scopes or (
        principal.application_id is not None and "image:generate" in principal.scopes
    )
    models_by_provider = {}
    if text_allowed:
        text = await ollama.status()
        if text["status"] == "connected":
            models_by_provider["ollama"] = _model_list(text)
    if image_allowed and settings.image_generation_enabled:
        image = await _image_provider_status()
        if image["status"] == "connected" and image["metadata_disabled"]:
            models_by_provider["comfyui"] = [
                model for model in image["models"] if "image_generation" in model["capabilities"]
            ]
    data = []
    with connect(db_path) as db:
        for provider, models in models_by_provider.items():
            data.extend(models)
            installed = {model["id"]: model for model in models}
            for row in db.execute("SELECT alias,native_model FROM aliases WHERE provider=?", (provider,)):
                native = installed.get(row["native_model"])
                if native is not None:
                    data.append({
                        **native, "id": row["alias"], "owned_by": "nexusai",
                        "native_model": row["native_model"],
                    })
    result = {"object": "list", "data": data}
    if "ollama" in models_by_provider:
        result["provider"] = text["id"]
    return result


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="allow", str_max_length=1_000_000)
    model: str = Field(min_length=1, max_length=200)
    messages: list[dict[str, Any]] = Field(min_length=1, max_length=2048)
    stream: bool = False
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=1, le=8192)
    top_p: float | None = Field(default=None, ge=0, le=1)
    presence_penalty: float | None = Field(default=None, ge=-2, le=2)
    frequency_penalty: float | None = Field(default=None, ge=-2, le=2)
    stop: str | list[str] | None = None
    seed: int | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    response_format: dict[str, Any] | None = None
    stream_options: dict[str, Any] | None = None
    think: bool | None = None


async def resolve_model(name: str) -> tuple[str, dict[str, Any]]:
    with connect(db_path) as db:
        row = db.execute("SELECT native_model FROM aliases WHERE alias=? AND provider='ollama'", (name,)).fetchone()
    native = row["native_model"] if row else name
    _, models = await _connected_provider()
    model = next((item for item in models if item["id"] == native), None)
    if not model:
        raise HTTPException(
            404, {"code": "model_not_found", "message": f"Model '{name}' is not installed"}
        )
    return native, model


def _record_usage(
    principal: Principal,
    model: str,
    status: int,
    started: float,
    usage: dict[str, Any] | None = None,
) -> None:
    try:
        with connect(db_path) as db:
            db.execute(
                "INSERT INTO api_usage(key_id,application_id,model,status_code,latency_ms,prompt_tokens,completion_tokens) VALUES(?,?,?,?,?,?,?)",
                (
                    principal.id if principal.id.startswith("key_") else None,
                    principal.application_id,
                    model,
                    status,
                    (time.perf_counter() - started) * 1000,
                    usage.get("prompt_tokens") if usage else None,
                    usage.get("completion_tokens") if usage else None,
                ),
            )
    except Exception:
        # Usage metadata must never turn a successful inference into a failed response.
        return


@app.post("/v1/chat/completions")
async def chat_completions(
    body: ChatRequest, request: Request, principal: Principal = Depends(require_inference)
):
    request_id = _request_id(request)
    native, model_info = await resolve_model(body.model)
    if body.tools and "tools" not in model_info.get("capabilities", []):
        raise HTTPException(
            400,
            {
                "code": "tools_unsupported",
                "message": "The selected model does not declare tool support",
            },
        )
    payload = body.model_dump(exclude_none=True)
    payload["model"] = native
    started = time.perf_counter()
    async def refresh_loaded():
        return await ollama.model_resident(native)

    if body.stream:
        stack = AsyncExitStack()
        try:
            await stack.enter_async_context(limiter.request(principal))
            await stack.enter_async_context(scheduler.reserve(request_id, model_info, False, refresh_loaded=refresh_loaded))
        except BaseException:
            await stack.aclose()
            raise

        async def stream():
            outcome = 200
            try:
                async for chunk in ollama.chat_stream(payload):
                    yield chunk
            except asyncio.CancelledError:
                outcome = 499
                raise
            except HTTPException as exc:
                outcome = exc.status_code
                yield f"data: {json.dumps(_openai_error('request_rejected', str(exc.detail)))}\n\n".encode()
                yield b"data: [DONE]\n\n"
            except SchedulerError as exc:
                outcome = 503
                yield f"data: {json.dumps(_openai_error(exc.code, str(exc), 'server_error'))}\n\n".encode()
                yield b"data: [DONE]\n\n"
            except ProviderError as exc:
                outcome = exc.status_code
                yield f"data: {json.dumps(_openai_error(exc.code, str(exc), 'provider_error'))}\n\n".encode()
                yield b"data: [DONE]\n\n"
            finally:
                _record_usage(principal, body.model, outcome, started)

        return ReleasingStreamingResponse(
            stream(), stack,
            media_type="text/event-stream",
            headers={
                "X-Request-ID": request_id,
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )
    usage = None
    status_code = 200
    try:
        async with limiter.request(principal):
            async with scheduler.reserve(request_id, model_info, False, refresh_loaded=refresh_loaded):
                result = await asyncio.wait_for(
                    ollama.chat_completion(payload), timeout=settings.inference_timeout_seconds + 1
                )
        usage = result.get("usage") if isinstance(result.get("usage"), dict) else None
        result["model"] = body.model
        return JSONResponse(result, headers={"X-Request-ID": request_id})
    except TimeoutError as exc:
        status_code = 504
        raise HTTPException(
            504,
            {"code": "inference_timeout", "message": "Inference timed out"},
            headers={"X-Request-ID": request_id},
        ) from exc
    except (ProviderError, SchedulerError, HTTPException) as exc:
        status_code = exc.status_code if isinstance(exc, (ProviderError, HTTPException)) else 503
        raise
    finally:
        _record_usage(principal, body.model, status_code, started, usage)


class AliasRequest(BaseModel):
    alias: str = Field(min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9._-]+$")
    model: str = Field(min_length=1, max_length=200)
    provider: Literal["ollama", "comfyui"] = "ollama"


@app.post("/api/v1/aliases", status_code=201)
async def create_alias(body: AliasRequest, _: Principal = Depends(require_admin)):
    if body.provider == "comfyui":
        provider = await _image_provider_status()
        if provider["status"] != "connected" or not provider["metadata_disabled"]:
            raise HTTPException(503, "ComfyUI is unavailable or metadata is enabled")
        candidates = {model["id"] for model in provider["models"] if model["capabilities"]}
    else:
        _, models = await _connected_provider()
        candidates = {model["id"] for model in models}
    if body.model not in candidates:
        raise HTTPException(404, "Target model is not installed or compatible")
    with connect(db_path) as db:
        db.execute(
            "INSERT INTO aliases(alias,provider,native_model) VALUES(?,?,?) ON CONFLICT(alias) DO UPDATE SET provider=excluded.provider,native_model=excluded.native_model",
            (body.alias, body.provider, body.model),
        )
    return {"alias": body.alias, "provider": body.provider, "model": body.model}


@app.delete("/api/v1/aliases/{alias}")
async def delete_alias(alias: str, _: Principal = Depends(require_admin)):
    with connect(db_path) as db:
        cursor = db.execute("DELETE FROM aliases WHERE alias=?", (alias,))
    if cursor.rowcount == 0:
        raise HTTPException(404, "Alias not found")
    return {"alias": alias, "deleted": True}


class ApplicationRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    priority: int = Field(default=0, ge=0, le=100)
    requests_per_minute: int = Field(default=60, ge=1, le=10000)
    concurrency_limit: int = Field(default=1, ge=1, le=16)


@app.post("/api/v1/applications", status_code=201)
async def create_application(body: ApplicationRequest, _: Principal = Depends(require_admin)):
    app_id = "app_" + uuid.uuid4().hex[:16]
    with connect(db_path) as db:
        db.execute(
            "INSERT INTO applications(id,name,description,priority,requests_per_minute,concurrency_limit) VALUES(?,?,?,?,?,?)",
            (
                app_id,
                body.name,
                body.description,
                body.priority,
                body.requests_per_minute,
                body.concurrency_limit,
            ),
        )
    return {"id": app_id, **body.model_dump(), "enabled": True}


@app.get("/api/v1/applications")
async def applications(_: Principal = Depends(require_admin)):
    with connect(db_path) as db:
        return {
            "data": [
                dict(row)
                for row in db.execute("SELECT * FROM applications ORDER BY created_at DESC")
            ]
        }


@app.patch("/api/v1/applications/{application_id}")
async def update_application(
    application_id: str,
    enabled: bool | None = None,
    priority: int | None = None,
    _: Principal = Depends(require_admin),
):
    changes = {}
    if enabled is not None:
        changes["enabled"] = int(enabled)
    if priority is not None:
        if not 0 <= priority <= 100:
            raise HTTPException(422, "Priority must be between 0 and 100")
        changes["priority"] = priority
    if not changes:
        raise HTTPException(422, "No application settings supplied")
    with connect(db_path) as db:
        db.execute(
            "UPDATE applications SET " + ",".join(f"{key}=?" for key in changes) + " WHERE id=?",
            (*changes.values(), application_id),
        )
        row = db.execute(
            "SELECT id,name,enabled,priority FROM applications WHERE id=?", (application_id,)
        ).fetchone()
    if not row:
        raise HTTPException(404, "Application not found")
    return dict(row)


class KeyRequest(BaseModel):
    label: str = Field(min_length=1, max_length=100)
    application_id: str | None = None
    scopes: list[str] = ["inference"]
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)
    requests_per_minute: int = Field(default=60, ge=1, le=10000)
    concurrency_limit: int = Field(default=1, ge=1, le=16)


def _issue_key(db, body: KeyRequest, key_id: str | None = None):
    token = "nx_" + secrets.token_urlsafe(32)
    key_id = key_id or "key_" + uuid.uuid4().hex[:16]
    expires = (
        _utc_iso(datetime.now(UTC) + timedelta(days=body.expires_in_days))
        if body.expires_in_days
        else None
    )
    db.execute(
        "INSERT INTO api_keys(id,application_id,label,prefix,secret_hash,scopes,expires_at,requests_per_minute,concurrency_limit) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            key_id,
            body.application_id,
            body.label,
            token[:10],
            _hash(token),
            ",".join(body.scopes),
            expires,
            body.requests_per_minute,
            body.concurrency_limit,
        ),
    )
    return {
        "id": key_id,
        "prefix": token[:10],
        "api_key": token,
        "expires_at": expires,
        "warning": "Copy this key now; it will not be shown again.",
    }


@app.post("/api/v1/keys", status_code=201)
async def create_key(body: KeyRequest, _: Principal = Depends(require_admin)):
    allowed = {"inference", "admin", "image:generate"}
    if not body.scopes or set(body.scopes) - allowed:
        raise HTTPException(422, "Scopes must be inference, admin, or image:generate")
    if "image:generate" in body.scopes and not body.application_id:
        raise HTTPException(422, "Image generation keys require an application")
    if body.application_id and "admin" in body.scopes:
        raise HTTPException(422, "Application keys cannot have admin scope")
    with connect(db_path) as db:
        if (
            body.application_id
            and not db.execute(
                "SELECT 1 FROM applications WHERE id=?", (body.application_id,)
            ).fetchone()
        ):
            raise HTTPException(404, "Application not found")
        return _issue_key(db, body)


@app.post("/api/v1/keys/{key_id}/rotate", status_code=201)
async def rotate_key(key_id: str, _: Principal = Depends(require_admin)):
    with connect(db_path) as db:
        row = db.execute(
            "SELECT label,application_id,scopes,expires_at,requests_per_minute,concurrency_limit FROM api_keys WHERE id=? AND revoked=0",
            (key_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Active API key not found")
        db.execute("UPDATE api_keys SET revoked=1 WHERE id=?", (key_id,))
        days = None
        if row["expires_at"]:
            remaining = datetime.fromisoformat(row["expires_at"]) - datetime.now(UTC)
            days = max(1, remaining.days)
        body = KeyRequest(
            label=row["label"],
            application_id=row["application_id"],
            scopes=row["scopes"].split(","),
            expires_in_days=days,
            requests_per_minute=row["requests_per_minute"],
            concurrency_limit=row["concurrency_limit"],
        )
        return _issue_key(db, body)


@app.get("/api/v1/keys")
async def keys(_: Principal = Depends(require_admin)):
    with connect(db_path) as db:
        return {
            "data": [
                dict(row)
                for row in db.execute(
                    "SELECT id,application_id,label,prefix,scopes,revoked,expires_at,requests_per_minute,concurrency_limit,created_at,last_used_at FROM api_keys ORDER BY created_at DESC"
                )
            ]
        }


@app.delete("/api/v1/keys/{key_id}")
async def revoke_key(key_id: str, _: Principal = Depends(require_admin)):
    with connect(db_path) as db:
        cursor = db.execute("UPDATE api_keys SET revoked=1 WHERE id=?", (key_id,))
    if cursor.rowcount == 0:
        raise HTTPException(404, "API key not found")
    return {"id": key_id, "revoked": True}


class JobRequest(BaseModel):
    model: str = Field(min_length=1, max_length=200)
    messages: list[dict[str, Any]] = Field(min_length=1, max_length=2048)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int = Field(default=256, ge=1, le=8192)
    priority: int = Field(default=0, ge=0, le=100)
    context_length: int = Field(default=512, ge=256, le=8192)
    think: bool = False


@app.get("/api/v1/jobs")
async def jobs(principal: Principal = Depends(_asset_principal)):
    with connect(db_path) as db:
        query = "SELECT id,status,provider,model,priority,job_type,created_at,started_at,completed_at,progress,error_code,retry_count,result_metadata FROM jobs"
        if "admin" not in principal.scopes:
            if principal.application_id:
                query += " WHERE application_id=? AND (job_type!='image_generation' OR ?)"
                rows = db.execute(
                    query + " ORDER BY created_at DESC LIMIT 100",
                    (principal.application_id, "image:generate" in principal.scopes),
                )
            else:
                query += " WHERE owner_key_id=?"
                rows = db.execute(query + " ORDER BY created_at DESC LIMIT 100", (principal.id,))
        else:
            rows = db.execute(query + " ORDER BY created_at DESC LIMIT 100")
        return {"data": [dict(row) for row in rows]}


@app.post("/api/v1/jobs", status_code=202)
async def create_job(
    body: JobRequest, request: Request, principal: Principal = Depends(require_inference)
):
    await limiter.consume(principal)
    status, _ = await _connected_provider()
    native_model, model_info = await resolve_model(body.model)
    idempotency = request.headers.get("Idempotency-Key")
    if idempotency and (
        len(idempotency) > 128 or not all(c.isalnum() or c in "._-" for c in idempotency)
    ):
        raise HTTPException(400, "Invalid Idempotency-Key")
    job_id = "job_" + uuid.uuid4().hex
    with connect(db_path) as db:
        active = db.execute(
            "SELECT count(*) FROM jobs WHERE status IN ('Pending','Waiting for resources','Running')"
        ).fetchone()[0]
        if active >= settings.max_jobs:
            raise HTTPException(429, "Job queue is full")
        if idempotency:
            existing = db.execute(
                "SELECT id,status FROM jobs WHERE application_id IS ? AND idempotency_key=?",
                (principal.application_id, idempotency),
            ).fetchone()
            if existing:
                return {
                    "id": existing["id"],
                    "status": existing["status"],
                    "idempotent_replay": True,
                }
        db.execute(
            "INSERT INTO jobs(id,status,provider,model,application_id,priority,job_type,idempotency_key,progress,owner_key_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                job_id,
                "Pending",
                status["id"],
                body.model,
                principal.application_id,
                body.priority,
                "text_inference",
                idempotency,
                0,
                principal.id if principal.id.startswith("key_") else None,
            ),
        )
        _JOB_PAYLOADS[job_id] = {
            "principal": principal,
            "model": native_model,
            "model_info": model_info,
            "payload": body.model_dump(),
            "deadline": asyncio.get_running_loop().time() + settings.queue_timeout_seconds,
        }
        try:
            _JOB_QUEUE.put_nowait((-body.priority, next(_JOB_SEQUENCE), job_id))
        except asyncio.QueueFull as exc:
            _JOB_PAYLOADS.pop(job_id, None)
            db.execute("DELETE FROM jobs WHERE id=?", (job_id,))
            raise HTTPException(429, "Job queue is full") from exc
    return {"id": job_id, "status": "Pending", "model": body.model}


_JOB_TASKS: dict[str, asyncio.Task] = {}
_JOB_PAYLOADS: dict[str, dict[str, Any]] = {}
_JOB_QUEUE: asyncio.PriorityQueue[tuple[int, int, str]] = asyncio.PriorityQueue(settings.max_jobs)
_JOB_SEQUENCE = itertools.count()
_BENCHMARK_TASKS: dict[str, asyncio.Task] = {}


async def _job_worker():
    while True:
        _, _, job_id = await _JOB_QUEUE.get()
        try:
            item = _JOB_PAYLOADS.get(job_id)
            if item is None:
                continue
            if "image" in item:
                operation = _run_image_job(job_id, item["principal"], *item["image"])
            else:
                operation = _run_job(
                    job_id, item["principal"], item["model"], item["model_info"], item["payload"], item["deadline"]
                )
            task = asyncio.create_task(operation)
            _JOB_TASKS[job_id] = task
            await task
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
        finally:
            _JOB_TASKS.pop(job_id, None)
            _JOB_PAYLOADS.pop(job_id, None)
            _JOB_QUEUE.task_done()


def _check_queued_key(principal: Principal, scope: str) -> None:
    if not principal.id.startswith("key_"):
        return
    with connect(db_path) as db:
        row = db.execute(
            """SELECT k.revoked,k.expires_at,k.scopes,k.application_id,a.enabled
            FROM api_keys k LEFT JOIN applications a ON a.id=k.application_id
            WHERE k.id=?""",
            (principal.id,),
        ).fetchone()
    if (
        row is None or row["revoked"]
        or (row["expires_at"] and row["expires_at"] <= _utc_iso())
        or row["application_id"] != principal.application_id
        or (row["application_id"] is not None and not row["enabled"])
        or not ({scope, "admin"} & set(row["scopes"].split(",")))
    ):
        raise SchedulerError("job_authorization_expired", "Queued job authorization is no longer valid")


async def _run_job(
    job_id: str,
    principal: Principal,
    requested_model: str,
    model_info: dict[str, Any],
    payload: dict[str, Any],
    deadline: float,
):
    started = time.perf_counter()
    try:
        with connect(db_path) as db:
            claimed = db.execute(
                """UPDATE jobs SET status='Waiting for resources',started_at=CURRENT_TIMESTAMP,
                progress=0.1 WHERE id=? AND status='Pending'""",
                (job_id,),
            ).rowcount
        if not claimed:
            return
        _check_queued_key(principal, "inference")

        async def refresh_loaded():
            return await ollama.model_resident(requested_model)

        async with AsyncExitStack() as resources:
            try:
                async with asyncio.timeout_at(deadline):
                    await resources.enter_async_context(limiter.request(principal, wait=True, charge=False))
            except TimeoutError as exc:
                raise SchedulerError("scheduler_queue_timeout", "Text job timed out in the queue") from exc
            await resources.enter_async_context(
                scheduler.reserve(job_id, model_info, False, deadline=deadline, refresh_loaded=refresh_loaded)
            )
            _check_queued_key(principal, "inference")
            with connect(db_path) as db:
                db.execute(
                    "UPDATE jobs SET status='Running',progress=0.25 WHERE id=?", (job_id,)
                )
            result = await asyncio.wait_for(
                ollama.chat_completion({**payload, "model": requested_model}),
                timeout=settings.inference_timeout_seconds,
            )
        usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
        metadata = {
            "usage": usage,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "finish_reason": (result.get("choices") or [{}])[0].get("finish_reason"),
        }
        with connect(db_path) as db:
            db.execute(
                "UPDATE jobs SET status='Completed',progress=1,completed_at=CURRENT_TIMESTAMP,result_metadata=? WHERE id=?",
                (json.dumps(metadata), job_id),
            )
    except asyncio.CancelledError:
        with connect(db_path) as db:
            status = "Interrupted" if _SHUTTING_DOWN else "Cancelled"
            code = "gateway_shutdown" if _SHUTTING_DOWN else "cancelled"
            db.execute(
                "UPDATE jobs SET status=?,completed_at=CURRENT_TIMESTAMP,error_code=? WHERE id=?",
                (status, code, job_id),
            )
        raise
    except SchedulerError as exc:
        with connect(db_path) as db:
            db.execute(
                "UPDATE jobs SET status='Failed',completed_at=CURRENT_TIMESTAMP,error_code=? WHERE id=?",
                (exc.code, job_id),
            )
    except ProviderError as exc:
        with connect(db_path) as db:
            db.execute(
                "UPDATE jobs SET status='Failed',completed_at=CURRENT_TIMESTAMP,error_code=? WHERE id=?",
                (exc.code, job_id),
            )
    except Exception:
        with connect(db_path) as db:
            db.execute(
                "UPDATE jobs SET status='Failed',completed_at=CURRENT_TIMESTAMP,error_code='inference_failed' WHERE id=?",
                (job_id,),
            )
    finally:
        _JOB_TASKS.pop(job_id, None)
        _JOB_PAYLOADS.pop(job_id, None)


def _authorize_job(row, principal: Principal) -> None:
    if not row:
        raise HTTPException(404, "Job not found")
    if row["job_type"] == "image_generation" and not ({"admin", "image:generate"} & principal.scopes):
        raise HTTPException(403, "Image generation permission required")
    if (
        row["application_id"]
        and row["application_id"] != principal.application_id
        and "admin" not in principal.scopes
    ):
        raise HTTPException(403, "Job belongs to another application")
    if (
        row["job_type"] != "image_generation"
        and row["owner_key_id"]
        and row["owner_key_id"] != principal.id
        and "admin" not in principal.scopes
    ):
        raise HTTPException(403, "Job belongs to another API key")


@app.get("/api/v1/jobs/{job_id}")
async def get_job(job_id: str, principal: Principal = Depends(authenticate)):
    with connect(db_path) as db:
        row = db.execute(
            "SELECT id,status,provider,model,application_id,owner_key_id,priority,job_type,created_at,started_at,completed_at,progress,error_code,retry_count,result_metadata,provider_reference,cancel_requested,provider_unconfirmed FROM jobs WHERE id=?",
            (job_id,),
        ).fetchone()
    _authorize_job(row, principal)
    return dict(row)


@app.post("/api/v1/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, principal: Principal = Depends(authenticate)):
    with connect(db_path) as db:
        row = db.execute(
            "SELECT application_id,owner_key_id,status,job_type FROM jobs WHERE id=?", (job_id,)
        ).fetchone()
    _authorize_job(row, principal)
    if row["status"] == "Pending":
        _JOB_PAYLOADS.pop(job_id, None)
        with connect(db_path) as db:
            db.execute(
                """UPDATE jobs SET status='Cancelled',cancel_requested=1,
                completed_at=CURRENT_TIMESTAMP,error_code='cancelled' WHERE id=? AND status='Pending'""",
                (job_id,),
            )
        return {"id": job_id, "status": "Cancelled"}
    task = _JOB_TASKS.get(job_id)
    if task and not task.done():
        with connect(db_path) as db:
            changed = db.execute(
                "UPDATE jobs SET cancel_requested=1 WHERE id=? AND cancel_requested=0", (job_id,)
            ).rowcount
        if changed:
            task.cancel()
        return {"id": job_id, "status": "cancellation_requested"}
    raise HTTPException(409, "Job can no longer be cancelled")


def _comfyui(endpoint: str | None = None) -> ComfyUIProvider:
    try:
        return ComfyUIProvider(endpoint or settings.comfyui_url)
    except ValueError as exc:
        raise ProviderError("invalid_provider_endpoint", str(exc), 503) from exc


async def _image_provider_status():
    try:
        status = await _comfyui().status()
    except ProviderError:
        return {"id": "comfyui", "provider": "comfyui", "status": "unavailable",
                "models": [], "checkpoints": None, "capabilities": []}
    status["provider"] = "comfyui"
    status["experimental"] = True
    status["capabilities"] = ["image_generation"] if settings.image_generation_enabled else []
    with connect(db_path) as db:
        running = {
            row["model"] for row in db.execute(
                "SELECT model FROM jobs WHERE provider='comfyui' AND status='Running'"
            )
        }
    status["models"] = []
    for checkpoint in status["checkpoints"]:
        supported = checkpoint in settings.comfyui_sd15_checkpoints
        model_status = "installed"
        if checkpoint in running:
            model_status = "running"
        elif supported and settings.image_generation_enabled and status["metadata_disabled"]:
            model_status = "available"
        status["models"].append({
            "id": checkpoint, "owned_by": "comfyui", "object": "model", "status": model_status,
            "capabilities": ["image_generation"] if supported else [],
        })
    return status


async def _image_principal(principal: Principal = Depends(authenticate)) -> Principal:
    if not principal.application_id or "image:generate" not in principal.scopes:
        raise HTTPException(403, "An application key with image:generate scope is required")
    return principal


def _clear_image_fence(job_id: str) -> None:
    with connect(db_path) as db:
        db.execute("UPDATE jobs SET provider_unconfirmed=0 WHERE id=?", (job_id,))


async def _reconcile_images() -> None:
    with connect(db_path) as db:
        rows = db.execute(
            "SELECT id,provider_reference,provider_endpoint FROM jobs WHERE provider_unconfirmed=1"
        ).fetchall()
    for row in rows:
        try:
            terminal = (
                await _comfyui(row["provider_endpoint"]).history(row["provider_reference"])
                if row["provider_endpoint"] and row["provider_reference"] else None
            )
        except ProviderError:
            terminal = None
        if terminal is None:
            raise SchedulerError("provider_reconciliation_required", "Previous image job is not confirmed stopped")
        _clear_image_fence(row["id"])


class ImageFenceRecoveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm_job_id: str = Field(pattern=r"^job_[0-9a-f]{32}$")
    evidence: Literal["original_provider_process_stopped"]


@app.get("/api/v1/admin/image-fences")
async def image_fences(_: Principal = Depends(require_admin)):
    with connect(db_path) as db:
        pending = db.execute("""
            SELECT id,status,provider_reference,provider_endpoint,error_code FROM jobs
            WHERE provider_unconfirmed=1 ORDER BY created_at
        """).fetchall()
        recovered = db.execute("""
            SELECT * FROM image_fence_recoveries ORDER BY recovered_at DESC LIMIT 100
        """).fetchall()
    return {"data": [dict(row) for row in pending], "recoveries": [dict(row) for row in recovered]}


@app.post("/api/v1/admin/image-fences/{job_id}/recover")
async def recover_image_fence(
    job_id: str, body: ImageFenceRecoveryRequest, principal: Principal = Depends(require_admin)
):
    if body.confirm_job_id != job_id:
        raise HTTPException(422, "Confirmation must match the fenced job ID")
    try:
        async with asyncio.timeout(10), scheduler.maintenance():
            with connect(db_path) as db:
                row = db.execute("""
                    SELECT status,provider_reference,provider_endpoint FROM jobs
                    WHERE id=? AND job_type='image_generation' AND provider_unconfirmed=1
                """, (job_id,)).fetchone()
            if row is None:
                raise HTTPException(404, "No unresolved image fence for this job")
            if row["status"] not in {"Failed", "Cancelled", "Interrupted"}:
                raise HTTPException(409, "The Gateway job is still active")
            if not row["provider_endpoint"]:
                raise HTTPException(409, "The original provider endpoint is missing")
            provider = _comfyui(row["provider_endpoint"])
            if any((await provider.queue_snapshot()).values()):
                raise HTTPException(409, "The original provider endpoint must report an empty queue")
            with connect(db_path) as db:
                db.execute("""
                    INSERT INTO image_fence_recoveries(job_id,provider_reference,provider_endpoint,actor_id,evidence)
                    VALUES(?,?,?,?,?)
                """, (job_id, row["provider_reference"], row["provider_endpoint"], principal.id,
                      body.evidence + ":empty_queue_verified"))
                db.execute("UPDATE jobs SET provider_unconfirmed=0 WHERE id=?", (job_id,))
    except TimeoutError as exc:
        raise HTTPException(503, "Timed out obtaining the recovery lock or checking the provider") from exc
    return {"id": job_id, "recovered": True}


scheduler.reconcile = _reconcile_images


async def _prepare_image(body: ImageRequest):
    if not settings.image_generation_enabled:
        raise HTTPException(503, "Experimental image generation is disabled")
    if body.width * body.height > settings.image_max_pixels or body.batch_size > settings.image_max_batch:
        raise HTTPException(422, "Image resolution or batch exceeds the configured policy")
    with connect(db_path) as db:
        alias = db.execute(
            "SELECT native_model FROM aliases WHERE alias=? AND provider='comfyui'", (body.model,)
        ).fetchone()
    checkpoint = alias["native_model"] if alias else body.model
    provider = _comfyui()
    status = await provider.status()
    if not status["metadata_disabled"]:
        raise HTTPException(503, "Start ComfyUI with --disable-metadata")
    if checkpoint not in status["checkpoints"]:
        raise HTTPException(404, "Checkpoint is not installed")
    if checkpoint not in settings.comfyui_sd15_checkpoints:
        raise HTTPException(422, "Checkpoint is not configured as SD 1.5 compatible")
    return provider, checkpoint


def _image_status(job_id: str, status: str, error: str | None = None):
    with connect(db_path) as db:
        db.execute(
            "UPDATE jobs SET status=?,error_code=?,completed_at=CURRENT_TIMESTAMP WHERE id=?",
            (status, error, job_id),
        )


def _save_images(job_id, principal, model, reference, body, images):
    root = asset_root(settings.data_dir, settings.image_asset_dir)
    files = []
    try:
        with connect(db_path) as db:
            ids = []
            for content in images:
                asset_id = "asset_" + uuid.uuid4().hex
                filename = asset_id + ".png"
                files.append(write_asset(root, filename, content))
                ids.append(asset_id)
                db.execute(
                    """INSERT INTO generated_assets
                    (id,application_id,job_id,model,relative_path,mime_type,width,height,size_bytes,provider,provider_reference)
                    VALUES(?,?,?,?,?,'image/png',?,?,?,'comfyui',?)""",
                    (asset_id, principal.application_id, job_id, model, filename,
                     body.width, body.height, len(content), reference),
                )
            db.execute(
                """UPDATE jobs SET status='Completed',progress=1,completed_at=CURRENT_TIMESTAMP,
                result_metadata=? WHERE id=?""",
                (json.dumps({"asset_ids": ids}), job_id),
            )
    except BaseException:
        for path in files:
            delete_asset_file(root, path.name)
        raise


async def _collect_images(job_id, principal, provider, checkpoint, body, deadline):
    reference = str(uuid.uuid4())
    seed = body.seed if body.seed is not None else secrets.randbits(64)
    graph = workflow(checkpoint, body, seed, reference)

    def progress(value):
        with connect(db_path) as db:
            db.execute("UPDATE jobs SET progress=max(progress,?) WHERE id=?", (value, job_id))

    ready = asyncio.Event()
    events = asyncio.create_task(provider.progress(reference, ready, progress))
    submitted = False
    try:
        async with asyncio.timeout(settings.image_timeout_seconds):
            try:
                async with asyncio.timeout_at(deadline):
                    await ready.wait()
            except TimeoutError as exc:
                raise SchedulerError("scheduler_queue_timeout", "Image submission exceeded the queue deadline") from exc
            if asyncio.get_running_loop().time() >= deadline:
                raise SchedulerError("scheduler_queue_timeout", "Image submission exceeded the queue deadline")
            _check_queued_key(principal, "image:generate")
            with connect(db_path) as db:
                db.execute(
                    """UPDATE jobs SET status='Running',progress=0.25,provider_reference=?,
                    provider_endpoint=?,provider_unconfirmed=1 WHERE id=?""",
                    (reference, provider.endpoint, job_id),
                )
            submitted = True
            try:
                await provider.submit(reference, graph)
            except ProviderError as exc:
                if exc.code == "workflow_rejected":
                    _clear_image_fence(job_id)
                raise
            while (entry := await provider.history(reference)) is None:
                await asyncio.sleep(0.2)
            _clear_image_fence(job_id)
            submitted = False
            if entry["status"]["status_str"] != "success":
                raise ProviderError("image_execution_failed", "ComfyUI reported a failed job")
            outputs = entry.get("outputs")
            output = outputs.get("7") if isinstance(outputs, dict) else None
            images = output.get("images") if isinstance(output, dict) else None
            if not isinstance(images, list) or len(images) != body.batch_size:
                raise ProviderError("invalid_image_output", "Unexpected ComfyUI output count")
            return reference, [
                clean_png(await provider.output(reference, image, settings.image_max_output_bytes),
                          body.width, body.height)
                for image in images
            ]
    except (asyncio.CancelledError, TimeoutError):
        if submitted:
            try:
                async with asyncio.timeout(5):
                    if await provider.cancel_pending(reference) or await provider.history(reference):
                        _clear_image_fence(job_id)
            except (ProviderError, TimeoutError):
                pass
        raise
    finally:
        events.cancel()
        await asyncio.gather(events, return_exceptions=True)


async def _run_image_job(job_id, principal, provider, checkpoint, body, deadline):
    try:
        with connect(db_path) as db:
            claimed = db.execute(
                """UPDATE jobs SET status='Waiting for resources',started_at=CURRENT_TIMESTAMP,
                progress=0.1 WHERE id=? AND status='Pending'""",
                (job_id,),
            ).rowcount
        if not claimed:
            return
        if asyncio.get_running_loop().time() >= deadline:
            raise SchedulerError("scheduler_queue_timeout", "Image job expired in the queue")
        _check_queued_key(principal, "image:generate")
        profile = ResourceScheduler.image_profile(body.width, body.height, body.batch_size)
        async with AsyncExitStack() as resources:
            try:
                async with asyncio.timeout_at(deadline):
                    await resources.enter_async_context(limiter.request(principal, wait=True, charge=False))
            except TimeoutError as exc:
                raise SchedulerError("scheduler_queue_timeout", "Image job timed out in the queue") from exc
            await resources.enter_async_context(scheduler.reserve(job_id, profile, False, deadline=deadline))
            try:
                async with asyncio.timeout_at(deadline):
                    fresh_status = await provider.status()
            except TimeoutError as exc:
                raise SchedulerError("scheduler_queue_timeout", "Image provider check exceeded the queue deadline") from exc
            if not fresh_status["metadata_disabled"]:
                raise ProviderError("provider_metadata_enabled", "Start ComfyUI with --disable-metadata", 503)
            if checkpoint not in fresh_status["checkpoints"]:
                raise ProviderError("model_not_found", "Checkpoint is no longer installed", 404)
            _check_queued_key(principal, "image:generate")
            reference, images = await _collect_images(job_id, principal, provider, checkpoint, body, deadline)
            _save_images(job_id, principal, body.model, reference, body, images)
    except asyncio.CancelledError:
        _image_status(job_id, "Interrupted" if _SHUTTING_DOWN else "Cancelled",
                      "gateway_shutdown" if _SHUTTING_DOWN else "cancelled")
        raise
    except TimeoutError:
        _image_status(job_id, "Failed", "image_timeout")
    except (ProviderError, SchedulerError) as exc:
        _image_status(job_id, "Failed", exc.code)
    except HTTPException:
        _image_status(job_id, "Failed", "image_rate_limited")
    except Exception:
        _image_status(job_id, "Failed", "image_generation_failed")
    finally:
        _JOB_TASKS.pop(job_id, None)
        _JOB_PAYLOADS.pop(job_id, None)


async def _enqueue_image(body, principal):
    provider, checkpoint = await _prepare_image(body)
    job_id = "job_" + uuid.uuid4().hex
    configuration = body.model_dump(exclude={"prompt", "negative_prompt"})
    configuration["checkpoint"] = checkpoint
    with connect(db_path) as db:
        if _JOB_QUEUE.full():
            raise HTTPException(429, "Job queue is full")
        db.execute(
            """INSERT INTO jobs(id,status,provider,model,application_id,priority,job_type,
            progress,owner_key_id,details) VALUES(?,'Pending','comfyui',?,?,?,
            'image_generation',0,?,?)""",
            (job_id, body.model, principal.application_id, body.priority,
             principal.id, json.dumps(configuration)),
        )
    deadline = asyncio.get_running_loop().time() + settings.queue_timeout_seconds
    _JOB_PAYLOADS[job_id] = {
        "principal": principal, "image": (provider, checkpoint, body, deadline)
    }
    _JOB_QUEUE.put_nowait((-body.priority, next(_JOB_SEQUENCE), job_id))
    return job_id


@app.post("/api/v1/images/jobs", status_code=202)
async def create_image_job(body: ImageRequest, principal: Principal = Depends(_image_principal)):
    await limiter.consume(principal)
    job_id = await _enqueue_image(body, principal)
    return {"id": job_id, "status": "Pending", "model": body.model}


@app.post("/v1/images/generations")
async def generate_image(body: OpenAIImageRequest, request: Request,
                         principal: Principal = Depends(_image_principal)):
    await limiter.consume(principal)
    width, height = map(int, body.size.split("x"))
    try:
        options = ImageRequest(
            model=body.model, prompt=body.prompt, width=width, height=height, batch_size=body.n
        )
    except ValidationError as exc:
        raise HTTPException(422, "Unsupported image size") from exc
    job_id = await _enqueue_image(options, principal)
    try:
        async with asyncio.timeout(settings.image_timeout_seconds + settings.queue_timeout_seconds):
            while True:
                if await request.is_disconnected():
                    raise asyncio.CancelledError
                with connect(db_path) as db:
                    row = db.execute(
                        "SELECT status,result_metadata,error_code FROM jobs WHERE id=?", (job_id,)
                    ).fetchone()
                if row["status"] == "Completed":
                    break
                if row["status"] in {"Failed", "Cancelled", "Interrupted"}:
                    code = row["error_code"] or "image_failed"
                    status = 504 if code == "image_timeout" else 502
                    raise ProviderError(code, "Image generation failed", status)
                await asyncio.sleep(0.1)
    except (TimeoutError, asyncio.CancelledError) as exc:
        try:
            await cancel_job(job_id, principal)
        except HTTPException:
            pass
        if isinstance(exc, TimeoutError):
            raise ProviderError("image_timeout", "Image generation timed out", 504) from exc
        raise
    root = asset_root(settings.data_dir, settings.image_asset_dir)
    data = []
    with connect(db_path) as db:
        for asset_id in json.loads(row["result_metadata"])["asset_ids"]:
            asset = db.execute(
                "SELECT relative_path,size_bytes FROM generated_assets WHERE id=? AND job_id=?",
                (asset_id, job_id),
            ).fetchone()
            if asset is None:
                raise ProviderError("asset_unavailable", "Generated asset is unavailable")
            try:
                content = read_asset(root, asset["relative_path"], asset["size_bytes"])
            except (OSError, ValueError) as exc:
                raise ProviderError("asset_unavailable", "Generated asset is unavailable") from exc
            data.append({"b64_json": base64.b64encode(content).decode("ascii")})
    return JSONResponse(
        {"created": int(time.time()), "data": data}, headers={"Cache-Control": "no-store"}
    )


@app.get("/api/v1/metrics")
async def metrics(_: Principal = Depends(require_admin)):
    return {
        **live_metrics(),
        "scheduler": {
            "mode": scheduler.mode,
            "active": scheduler.active_count,
            "waiting": scheduler.waiting_count,
        },
    }


class SchedulerSettingsRequest(BaseModel):
    mode: Literal["automatic", "gaming_priority", "image_generation_priority", "cpu_only", "manual"]
    reserve_vram_mib: int = Field(default=768, ge=256, le=65536)
    reserve_ram_mib: int = Field(default=2048, ge=256, le=1048576)


@app.get("/api/v1/settings/scheduler")
async def get_scheduler_settings(_: Principal = Depends(require_admin)):
    with connect(db_path) as db:
        values = {
            row["key"]: row["value"] for row in db.execute("SELECT key,value FROM app_settings")
        }
    return {
        "mode": values.get("scheduler_mode", settings.scheduler_mode),
        "reserve_vram_mib": int(values.get("reserve_vram_mib", settings.reserve_vram_mib)),
        "reserve_ram_mib": int(values.get("reserve_ram_mib", settings.reserve_ram_mib)),
        "max_concurrent": 1,
        "cpu_only_supported": False,
        "image_generation_available": False,
    }


@app.patch("/api/v1/settings/scheduler")
async def update_scheduler_settings(
    body: SchedulerSettingsRequest, _: Principal = Depends(require_admin)
):
    if body.mode == "cpu_only":
        raise HTTPException(
            409,
            {
                "code": "cpu_only_unavailable",
                "message": "Ollama CPU-only execution is not enforced by the current adapter",
            },
        )
    scheduler.mode = body.mode
    scheduler.reserve_vram_bytes = body.reserve_vram_mib * 1024**2
    scheduler.reserve_ram_bytes = body.reserve_ram_mib * 1024**2
    settings.scheduler_mode = body.mode
    settings.reserve_vram_mib = body.reserve_vram_mib
    settings.reserve_ram_mib = body.reserve_ram_mib
    with connect(db_path) as db:
        db.executemany(
            "INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP",
            [
                ("scheduler_mode", body.mode),
                ("reserve_vram_mib", str(body.reserve_vram_mib)),
                ("reserve_ram_mib", str(body.reserve_ram_mib)),
            ],
        )
    return await get_scheduler_settings(_)


@app.get("/api/v1/analytics/usage")
async def usage_analytics(_: Principal = Depends(require_admin)):
    with connect(db_path) as db:
        rows = db.execute(
            "SELECT model,count(*) AS requests,avg(latency_ms) AS average_latency_ms,"
            "sum(prompt_tokens) AS prompt_tokens,sum(completion_tokens) AS completion_tokens "
            "FROM api_usage WHERE created_at >= datetime('now','-7 days') "
            "GROUP BY model ORDER BY requests DESC"
        ).fetchall()
        totals = db.execute(
            "SELECT count(*) AS requests,sum(status_code>=400) AS errors FROM api_usage "
            "WHERE created_at >= datetime('now','-7 days')"
        ).fetchone()
    return {
        "window": "7d",
        "requests": totals["requests"],
        "errors": totals["errors"] or 0,
        "models": [dict(row) for row in rows],
    }


@app.get("/api/v1/benchmarks")
async def benchmarks(_: Principal = Depends(require_admin)):
    with connect(db_path) as db:
        rows = db.execute(
            "SELECT * FROM benchmark_runs ORDER BY created_at DESC LIMIT 100"
        ).fetchall()
    data = []
    for row in rows:
        item = dict(row)
        for field in ("configuration", "metrics"):
            try:
                item[field] = json.loads(item[field] or "{}")
            except (TypeError, json.JSONDecodeError):
                item[field] = {}
        data.append(item)
    return {"data": data, "available": True}


class BenchmarkRequest(BaseModel):
    model: str = Field(min_length=1, max_length=200)
    prompt: str = Field(default="Reply with exactly: NexusAI benchmark complete.", min_length=1, max_length=500)
    max_tokens: int = Field(default=32, ge=1, le=64)
    runs: int = Field(default=1, ge=1, le=3)
    context_length: int = Field(default=512, ge=256, le=8192)
    mode: Literal["warm", "cold"] = "warm"


def _benchmark_row(run_id: str) -> dict[str, Any] | None:
    with connect(db_path) as db:
        row = db.execute("SELECT * FROM benchmark_runs WHERE id=?", (run_id,)).fetchone()
    if not row:
        return None
    result = dict(row)
    for field in ("configuration", "metrics"):
        try:
            result[field] = json.loads(result[field] or "{}")
        except (TypeError, json.JSONDecodeError):
            result[field] = {}
    return result


def _save_benchmark(run_id: str, *, status: str, metrics: dict[str, Any] | None = None, error: str | None = None):
    with connect(db_path) as db:
        db.execute(
            "UPDATE benchmark_runs SET status=?,metrics=?,error_code=?,completed_at=CASE WHEN ? IN ('Completed','Failed','Cancelled','Interrupted') THEN CURRENT_TIMESTAMP ELSE completed_at END WHERE id=?",
            (status, json.dumps(metrics or {}), error, status, run_id),
        )


async def _benchmark_stream(payload: dict[str, Any], telemetry: dict[str, Any]) -> dict[str, Any]:
    started = time.perf_counter()
    first_token_at: float | None = None
    finish_reason = None
    usage = None
    provider_timings: dict[str, Any] = {}
    text_parts: list[str] = []
    buffer = ""
    async for raw in ollama.chat_stream(payload):
        now = time.perf_counter()
        buffer += raw.decode("utf-8", errors="replace")
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            if not line.startswith("data:"):
                continue
            value = line[5:].strip()
            if not value or value == "[DONE]":
                continue
            try:
                event = json.loads(value)
            except json.JSONDecodeError:
                continue
            choices = event.get("choices") or []
            if choices:
                choice = choices[0]
                delta = choice.get("delta") or {}
                content = delta.get("content")
                if isinstance(content, str) and content:
                    if first_token_at is None:
                        first_token_at = now
                    text_parts.append(content)
                finish_reason = choice.get("finish_reason") or finish_reason
            if isinstance(event.get("usage"), dict):
                usage = event["usage"]
            if isinstance(event.get("timings"), dict):
                provider_timings.update(event["timings"])
    total_ms = (time.perf_counter() - started) * 1000
    generated = (usage or {}).get("completion_tokens")
    generation_seconds = max(0.001, total_ms / 1000 - (first_token_at - started if first_token_at else total_ms / 1000)) if first_token_at is not None else None
    prompt_tokens = (usage or {}).get("prompt_tokens")
    prompt_eval_ns = provider_timings.get("prompt_eval_duration")
    eval_ns = provider_timings.get("eval_duration")
    return {
        "time_to_first_token_ms": round((first_token_at - started) * 1000, 2)
        if first_token_at is not None
        else None,
        "total_inference_ms": round(total_ms, 2),
        "generation_tokens_per_second_observed": round(generated / generation_seconds, 2)
        if generated and generation_seconds
        else None,
        "prompt_evaluation_tokens_per_second_provider": round(prompt_tokens * 1e9 / prompt_eval_ns, 2)
        if prompt_tokens and prompt_eval_ns
        else None,
        "generation_tokens_per_second_provider": round(generated * 1e9 / eval_ns, 2)
        if generated and eval_ns
        else None,
        "generated_text_chars": sum(len(part) for part in text_parts),
        "usage": usage,
        "finish_reason": finish_reason,
        "provider_timings": provider_timings,
    }


async def _sample_benchmark_hardware(stop: asyncio.Event, peaks: dict[str, Any]):
    while not stop.is_set():
        try:
            snapshot = await asyncio.to_thread(live_metrics)
            memory = snapshot.get("memory", {})
            available = memory.get("available_bytes")
            total = memory.get("total_bytes")
            used_ram = total - available if total is not None and available is not None else None
            if used_ram is not None:
                peaks["peak_ram_bytes_observed"] = max(peaks.get("peak_ram_bytes_observed") or 0, used_ram)
            for gpu in snapshot.get("gpus", []):
                used = gpu.get("memory_used_bytes")
                util = gpu.get("utilization_percent")
                temp = gpu.get("temperature_c")
                if used is not None:
                    peaks["peak_vram_bytes_observed"] = max(peaks.get("peak_vram_bytes_observed") or 0, used)
                if util is not None:
                    peaks["peak_gpu_utilization_percent_observed"] = max(peaks.get("peak_gpu_utilization_percent_observed") or 0, util)
                if temp is not None:
                    peaks["peak_gpu_temperature_c_observed"] = max(peaks.get("peak_gpu_temperature_c_observed") or 0, temp)
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop.wait(), timeout=1)
        except TimeoutError:
            pass


async def _run_benchmark(run_id: str, body: BenchmarkRequest, model_info: dict[str, Any]):
    task = asyncio.current_task()
    if task:
        _BENCHMARK_TASKS[run_id] = task
    metrics: dict[str, Any] = {"runs": [], "provider_reported": {}, "system_observed": {}}
    stop = asyncio.Event()
    peaks: dict[str, Any] = {}
    sampler = asyncio.create_task(_sample_benchmark_hardware(stop, peaks))
    try:
        _save_benchmark(run_id, status="Waiting for resources", metrics=metrics)
        initially_loaded = model_info.get("status") == "loaded"
        if body.mode == "cold" and initially_loaded:
            raise SchedulerError("cold_benchmark_model_loaded", "Cold benchmark requires an unloaded model; NexusAI will not unload externally managed models")
        if body.mode == "warm" and not initially_loaded:
            warm_payload = {
                "model": model_info["id"],
                "messages": [{"role": "user", "content": body.prompt}],
                "max_tokens": min(body.max_tokens, 16),
                "stream": False,
                "temperature": 0,
                "think": False,
                "options": {"num_ctx": body.context_length},
            }
            async with scheduler.reserve(f"{run_id}-warmup", model_info, False):
                warmup = await asyncio.wait_for(ollama.chat_completion(warm_payload), timeout=settings.inference_timeout_seconds)
            load_ns = (warmup.get("timings") or {}).get("load_duration")
            metrics["model_loading_duration_ms"] = round(load_ns / 1_000_000, 2) if load_ns is not None else None
        else:
            metrics["model_loading_duration_ms"] = 0.0
        for index in range(body.runs):
            _save_benchmark(run_id, status="Running", metrics={**metrics, "completed_runs": index})
            payload = {
                "model": model_info["id"],
                "messages": [{"role": "user", "content": body.prompt}],
                "max_tokens": body.max_tokens,
                "stream": True,
                "stream_options": {"include_usage": True},
                "temperature": 0,
                "think": False,
                "options": {"num_ctx": body.context_length},
            }
            async with scheduler.reserve(f"{run_id}-{index}", model_info, initially_loaded or body.mode == "warm"):
                run = await asyncio.wait_for(_benchmark_stream(payload, peaks), timeout=settings.inference_timeout_seconds)
            metrics["runs"].append(run)
            if index == 0:
                load_ns = (run.get("provider_timings") or {}).get("load_duration")
                if load_ns is not None and (metrics["model_loading_duration_ms"] in (None, 0, 0.0) or load_ns > metrics["model_loading_duration_ms"] * 1_000_000):
                    metrics["model_loading_duration_ms"] = round(load_ns / 1_000_000, 2)
        total_prompt_tokens = sum((run.get("usage") or {}).get("prompt_tokens", 0) for run in metrics["runs"])
        total_completion_tokens = sum((run.get("usage") or {}).get("completion_tokens", 0) for run in metrics["runs"])
        total_prompt_ns = sum((run.get("provider_timings") or {}).get("prompt_eval_duration", 0) for run in metrics["runs"])
        total_eval_ns = sum((run.get("provider_timings") or {}).get("eval_duration", 0) for run in metrics["runs"])
        metrics["provider_reported"] = {
            "prompt_tokens": total_prompt_tokens,
            "completion_tokens": total_completion_tokens,
            "timings": [run.get("provider_timings") or {} for run in metrics["runs"]],
            "model_loading_duration_ms": metrics["model_loading_duration_ms"],
            "prompt_evaluation_tokens_per_second": round(total_prompt_tokens * 1e9 / total_prompt_ns, 2) if total_prompt_ns else None,
            "generation_tokens_per_second": round(total_completion_tokens * 1e9 / total_eval_ns, 2) if total_eval_ns else None,
        }
        metrics["system_observed"] = peaks
        metrics["estimated"] = {"note": "No estimated benchmark values are substituted for provider-reported or system-observed measurements."}
        _save_benchmark(run_id, status="Completed", metrics=metrics)
    except asyncio.CancelledError:
        _save_benchmark(run_id, status="Cancelled", metrics=metrics, error="cancelled")
        raise
    except SchedulerError as exc:
        _save_benchmark(run_id, status="Failed", metrics=metrics, error=exc.code)
    except (ProviderError, TimeoutError) as exc:
        code = exc.code if isinstance(exc, ProviderError) else "benchmark_timeout"
        _save_benchmark(run_id, status="Failed", metrics=metrics, error=code)
    except Exception:
        _save_benchmark(run_id, status="Failed", metrics=metrics, error="benchmark_failed")
    finally:
        stop.set()
        sampler.cancel()
        await asyncio.gather(sampler, return_exceptions=True)
        _BENCHMARK_TASKS.pop(run_id, None)


@app.post("/api/v1/benchmarks", status_code=202)
async def start_benchmark(body: BenchmarkRequest, _: Principal = Depends(require_admin)):
    status, models = await _connected_provider()
    native, model_info = await resolve_model(body.model)
    model_info = {**model_info, "id": native}
    if body.mode == "cold" and model_info.get("status") == "loaded":
        raise HTTPException(409, {"code": "cold_benchmark_model_loaded", "message": "Model is already loaded; cold run would require unloading provider-managed state."})
    run_id = str(uuid.uuid4())
    config = {"mode": body.mode, "max_tokens": body.max_tokens, "context_length": body.context_length, "runs": body.runs, "prompt_characters": len(body.prompt), "provider": status["provider"]}
    with connect(db_path) as db:
        db.execute("INSERT INTO benchmark_runs(id,model,provider,status,configuration,metrics) VALUES(?,?,?,?,?,?)", (run_id, body.model, status["provider"], "Pending", json.dumps(config), "{}"))
    task = asyncio.create_task(_run_benchmark(run_id, body, model_info))
    _BENCHMARK_TASKS[run_id] = task
    return {"id": run_id, "status": "Pending", "model": body.model}


@app.post("/api/v1/benchmarks/{run_id}/cancel")
async def cancel_benchmark(run_id: str, _: Principal = Depends(require_admin)):
    record = _benchmark_row(run_id)
    if not record:
        raise HTTPException(404, "Benchmark not found")
    task = _BENCHMARK_TASKS.get(run_id)
    if task and not task.done():
        task.cancel()
        return {"id": run_id, "status": "cancellation_requested"}
    if record["status"] in {"Pending", "Waiting for resources", "Running"}:
        _save_benchmark(run_id, status="Cancelled", metrics=record["metrics"], error="cancelled")
        return {"id": run_id, "status": "Cancelled"}
    raise HTTPException(409, "Benchmark can no longer be cancelled")
