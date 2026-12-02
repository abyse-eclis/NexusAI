# NexusAI

**Your hardware. Your models. Your AI.**

NexusAI is an open-source, local-first AI gateway for discovering host hardware and local inference engines, evaluating resources, and serving installed models through a unified API. It does not train foundation models. Inference stays local unless an external provider is explicitly configured.

> **Alpha status:** NexusAI v0.1.0-alpha remains under active development. Real non-streaming and streaming inference, both official OpenAI SDKs, Playground streaming, and one warm benchmark per installed Qwen model were verified through the gateway in Round 2.2. The job queue persists metadata but interrupts unfinished work after restart. RakUI Fluent/Neumorph integration is partial. This is not a beta release.

## Implemented

- Linux CPU, memory, swap, storage mount, OS, and NVIDIA GPU discovery (NVML with `nvidia-smi` fallback)
- Ollama health/version and installed/loaded model discovery
- SQLite WAL with additive, versioned schema migrations
- `GET /v1/models` and `POST /v1/chat/completions`, with SSE streaming and normalized errors
- Model alias management after checking that the target is installed
- Admin/inference scopes, hashed API keys, expiration, rotation, revocation, per-key/application rate and concurrency limits
- HttpOnly dashboard session cookie bootstrapped from the local admin key
- Conservative resource admission using runtime free VRAM/RAM and one NexusAI inference lock; external GPU use is not controlled by NexusAI
- Persistent background job metadata, idempotency, cancellation and restart reconciliation; prompts/results are not persisted and unfinished jobs are not retried
- Dashboard pages for overview, hardware, models, providers, Playground, applications, API keys, jobs, benchmarks, usage, API docs and settings
- Partial RakUI integration using shipped Fluent/Neumorph styles and real controls; package archives are included for public installs
- Thai mixed-language and English UI, local font assets, responsive design tokens, System/Light/Dark mode, density and text-size preferences
- Bounded warm/cold benchmark API with persisted metrics and cancellation; cold runs refuse already-loaded provider models

## Not implemented or not verified

- **Image generation:** The experimental ComfyUI backend supports SD 1.5 text-to-image jobs with a controlled mock. Real-hardware validation and Image Playground remain pending.
- **RakUI migration:** partial; the app shell, tables, charts and several domain-specific panels remain application-owned. Public immutable upstream package releases are not available, so MIT package archives are vendored.
- **Benchmarks:** current real results are short, one-run warm observations and are not performance guarantees.
- **Model lifecycle:** loading/unloading and model deletion/download controls are unavailable.
- **Scheduler limits:** admission is an estimate and applies only to NexusAI-owned requests; external applications can change GPU availability after checks.
- **Modes:** CPU-only is unavailable because the current provider cannot guarantee CPU placement. Image Generation Priority is configuration-only.
- **Queue recovery:** job metadata persists, but interrupted jobs do not resume because prompts are not stored.
- AMD, Intel and Apple Silicon GPU adapters; Windows/macOS; additional image and audio providers; hardware metrics streaming; production service/installer packaging; full keyboard/screen-reader and WCAG contrast audit.

The experimental backend exposes asynchronous image jobs and an OpenAI-compatible generation subset. Outputs are managed through the generated asset API. See the [image API](docs/guides/image-generation.md) and [ComfyUI provider setup](docs/guides/comfyui-provider.md).

See [RakUI integration](docs/RAKUI_INTEGRATION.md), [Round 2 gap analysis](docs/ROUND2_GAP_ANALYSIS.md), and [development report](docs/DEVELOPMENT_REPORT.md) for evidence and limitations.

## Requirements

- Python 3.12 (the isolated project environment uses this version)
- Node.js 20.9 or newer and pnpm 12
- Ollama is optional; when available at `http://127.0.0.1:11434`, NexusAI discovers it. Setup does not download models.
- NVIDIA support is optional. CPU-only systems can use providers that support CPU execution; the current Ollama scheduler does not claim CPU-only enforcement.

## Quick start

From the repository root:

```bash
./scripts/dev.sh
```

The script prepares an isolated Python environment, then runs the API at `http://127.0.0.1:8000` and dashboard at `http://127.0.0.1:3000`, both bound to loopback. The first start creates an owner-only bootstrap admin key in NexusAI's local data directory. In the dashboard, paste that key once to establish an expiring HttpOnly browser session. The dashboard does not retain the long-lived admin key.

Manual setup:

```bash
cd apps/gateway && uv sync --extra nvidia --extra test
uv run python -m nexusai
```

In another terminal:

```bash
cd apps/dashboard && pnpm install && pnpm dev
```

Open <http://127.0.0.1:3000>. OpenAPI documentation is at <http://127.0.0.1:8000/docs>. Stop services with Ctrl-C. No model is downloaded automatically.

## Configuration and security

See [.env.example](.env.example). Settings use the `NEXUSAI_` prefix. Runtime data is stored outside the source tree. The API binds to `127.0.0.1` by default; LAN/public access is not enabled automatically.

The bootstrap admin key is for local dashboard setup and management. Create application keys with the narrow `inference` scope. Key hashes are stored; the full key is shown once. Keep keys out of source control, frontend bundles, logs, and screenshots. NexusAI records aggregate request metadata but does not persist prompts/generated content by default.

## OpenAI-compatible API

Supported inference endpoints:

- `GET /v1/models`
- `POST /v1/chat/completions` (non-streaming and streaming)

Create an inference key from the dashboard or `POST /api/v1/keys` using admin authentication. Keep the resulting secret in the calling application's local secret store.

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8000/v1",
    api_key="YOUR_NEXUSAI_INFERENCE_KEY",
)

for chunk in client.chat.completions.create(
    model="local-text-fast",
    messages=[{"role": "user", "content": "Hello from GameCast Studio"}],
    stream=True,
    max_tokens=96,
):
    text = chunk.choices[0].delta.content
    if text:
        print(text, end="", flush=True)
```

The same gateway and SDK path was verified against the live local model during Round 2.2; the key shown is only a placeholder. Create an alias only after confirming its target model is installed. Do not edit the GameCast Studio repository as part of connecting it.

See [Application Integration Guide](docs/guides/application-integration.md) for cURL, Python, JavaScript, TypeScript, and official OpenAI SDK examples. Use an application-scoped inference key; never use the dashboard bootstrap/admin key from an application.

## Development and checks

```bash
cd apps/gateway && uv run pytest -q && uv run ruff check nexusai tests
cd apps/dashboard && pnpm lint && pnpm typecheck && pnpm build
```

The SDK test suite includes mock contract tests; separate Round 2.2 validation also exercised both official SDKs against the live local Ollama models. Real hardware discovery and single-run benchmark samples are documented separately. CI runs without a GPU and does not download models or upload local user data.

## Architecture

See [architecture overview](docs/architecture/overview.md), [ADR-0001](docs/adr/0001-local-first-modular-monolith.md), and the [development report](docs/DEVELOPMENT_REPORT.md).

## License

NexusAI is licensed under GNU AGPL-3.0. See [LICENSE](LICENSE). Provider, dependency, font, and model licenses are separate and must be reviewed independently.

The admin API can probe local ComfyUI through `GET /api/v1/providers/comfyui`. The [image generation feature](docs/guides/image-generation.md) is disabled by default.
