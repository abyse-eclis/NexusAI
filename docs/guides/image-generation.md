# Experimental image generation API

Round 3B adds an opt-in SD 1.5 text-to-image path. It is verified on CPU-only CI-style infrastructure using a controlled HTTP/WebSocket ComfyUI server and synthetic hardware readings. See the [provider setup and hardware checklist](comfyui-provider.md) before enabling it on a local machine.

## Authentication

Create an application and issue an application key with the `image:generate` scope using the existing admin APIs. Use that application key as a bearer token for image submission, job access, and generated assets. Other keys on the same application with this scope can access the application’s image jobs and assets. Administrators can inspect and cancel jobs and manage assets. Keep admin credentials in the management workflow.

## OpenAI SDK subset

Send `POST /v1/images/generations` with the following parameters.

| Field | Accepted values |
| --- | --- |
| `model` | Allowlisted, installed ComfyUI checkpoint or its NexusAI alias |
| `prompt` | 1–8192 characters |
| `size` | `WIDTHxHEIGHT`, default `512x512` |
| `n` | Default 1, capped by the batch policy (2 by default) |
| `response_format` | `b64_json` only, also the default |

Width and height must each be multiples of 64 between 128 and 1024, with a configurable total pixel cap. Unsupported fields and sizes return a validation error. The response is `{"created": <unix seconds>, "data": [{"b64_json": "<PNG>"}]}`. A synchronous request waits for the queued job up to the configured queue and execution limits. Queue or provider timeouts can be handled by inspecting native job state when using the native API. Use the asynchronous API for longer operations and when the caller needs a job ID.

## Native asynchronous API

1. Submit `POST /api/v1/images/jobs`. HTTP 202 returns a job ID and `Pending`.
2. Poll `GET /api/v1/jobs/{id}` for state, progress, provider reference and terminal error. Successful `result_metadata` is a JSON string containing `asset_ids`.
3. Use `POST /api/v1/jobs/{id}/cancel` to request cancellation. A cancelled NexusAI job can still have `provider_unconfirmed: 1` while its provider execution drains.
4. Use `GET /api/v1/assets` to list assets, `GET /api/v1/assets/{id}` to download, or pass `?download=false` for inline preview. `DELETE /api/v1/assets/{id}` removes the NexusAI copy.

| Native field | Policy |
| --- | --- |
| `model`, `prompt` | Required and validated as above |
| `negative_prompt` | Defaults to empty, up to 8192 characters |
| `width`, `height` | Default 512 each, with the same dimension policy |
| `seed` | Unsigned 64-bit integer, randomized when omitted |
| `steps` | 1–50, default 20 |
| `cfg_scale` | 1–20, default 7 |
| `sampler` | `euler` (default), `euler_ancestral`, `dpmpp_2m` |
| `scheduler` | `normal` (default), `karras` |
| `batch_size` | 1 by default, up to 4 when policy permits |
| `priority` | 0–100, default 0, higher pending jobs are chosen first |

States include Pending, Waiting for resources, Running, Completed, Failed, Cancelled and Interrupted. Prompts are in memory only. Jobs are never replayed after restart. Persisted data includes application ownership, checkpoint, sanitized options, progress, timestamps, provider state, result asset IDs and normalized errors. NexusAI validates PNGs and strips text and EXIF metadata before saving them. It never publishes on-disk paths in this API. Delete images through the asset API when no longer needed.

Provider unavailable and feature-disabled responses use HTTP 503. Missing checkpoints return 404, permissions return 403, and unsupported requests return 422. Native failures expose stable codes including `image_timeout`, `image_execution_failed`, `provider_reconciliation_required` and `invalid_image_output`. An OpenAI-compatible execution timeout returns HTTP 504.

## Model discovery

`GET /v1/models` returns text models and aliases to keys with `inference`, and compatible installed image models and aliases to application keys with `image:generate` when the image feature is enabled. Keys with both scopes see both sets. Each provider is evaluated independently. Offline providers contribute no entries, and aliases appear only while their target is discoverable.
