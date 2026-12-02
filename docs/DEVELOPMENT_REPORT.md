# NexusAI Development Report — Round 2.2

**Report date:** 2026-12-01
**Target:** v0.1.0-beta candidate
**Current application version:** v0.1.0-alpha. Beta is not declared ready.

This report records work on the existing `dev` branch starting at `ad35f40`. The original database and installed models were preserved. Runtime validation used an isolated database under temporary storage; no remote push, release, history rewrite, or unrelated project modification was made. This public report omits credentials, prompts, generated responses, host identifiers, and private paths.

## 1. Executive summary

Both installed Ollama models returned real non-streaming and SSE responses through the NexusAI gateway. Official OpenAI Python and TypeScript SDKs succeeded against the live provider; the dashboard Playground produced a real streamed response. A real queued inference job completed. The new benchmark runner produced warm-start measurements for both models and persists provider and system-observed metrics without retaining benchmark prompts.

The dashboard now integrates actual RakUI packages and Fluent/Neumorph styling. Since upstream packages are not publicly versioned on npm, MIT-licensed built package archives are included so fresh public clones do not need private credentials. This remains a **partial** RakUI migration: application shell, tables, charts, and several domain views remain application-owned.

Release remains **not ready**. Background jobs persist metadata but intentionally do not persist prompts and cannot resume after restart. Scheduler decisions remain estimates against external GPU workloads. Accessibility/contrast and full visual viewport coverage are not complete. Public history contains old generic hardware and host-specific storage references; no sensitive credential was identified, but the history remains unmodified and unpushed.

## 2. Recovered repository and initial state

- Existing repository and `dev` branch were retained at `ad35f40` (`Harden scheduler and storage discovery`). No reset, checkout, remote update, or new clone was done.
- At start, the worktree was clean. No stash/worktree was used. `main` was preserved.
- Existing SQLite data, Ollama installation, and model weights were preserved. Runtime tests used a disposable NexusAI data directory.
- Only loopback NexusAI services were started. No unrelated process was stopped and no global Ollama configuration was changed.
- License remains AGPL-3.0.

## 3. Existing implementation audit and changes

The existing modular FastAPI gateway, SQLite additive migrations, hardware/provider adapters, OpenAI-compatible routes, scoped application credentials, single-flight scheduler, job metadata, Next.js dashboard, Thai/English dictionaries, and Round 3 architecture plan were retained.

Round 2.2 changes:

- Added native Ollama `/api/chat` translation when `think` control is supplied. This allows Qwen reasoning to be disabled and visible answer content to pass through consistently while retaining OpenAI response/SSE schemas. Other requests keep the existing OpenAI-compatible provider route.
- Added provider timing/usage conversion, content/reasoning/tool-call chunks, request context option mapping, and stream usage footer support.
- Fixed scheduler admission error normalization to return a retryable OpenAI-style 503 rather than an internal 500.
- Implemented bounded warm/cold benchmark requests (1–3 runs, bounded output/context), cancellation, scheduler admission, SQLite history, provider timings, first-content-token timing, and sampled system metrics. Benchmark prompt text is never stored; only its length is metadata. Cold runs are rejected when provider-managed model state is already loaded.
- Queued inference execution was validated. Job metadata persists; prompt/result payloads remain memory-only. Restart reconciliation marks unfinished work `Interrupted` rather than replaying it.
- Added actual RakUI component/style integration and public install artifacts; details are in [RakUI integration](RAKUI_INTEGRATION.md).
- Added scheduler cancellation/lock-cleanup and durable-job recovery regressions.

## 4. Hardware and provider observations

The live environment was sampled before inference and benchmarks. NVIDIA reported 4 GiB total VRAM; at the final check approximately 1 GiB was free while the NexusAI-tested 4B model remained loaded. System available RAM was approximately 16 GiB. `ollama ps` showed the test-loaded `qwen3:4b-instruct`; no other Ollama model was listed. GPU utilization varied and was not treated as an idle gate. The model remained loaded for manual review; NexusAI did not unload it or remove weights.

Ollama version observed: `0.40.19`. Installed models observed: `qwen3:1.7b` and `qwen3:4b-instruct`. No downloads or model removals occurred. Detailed hardware identifiers and private mounts are intentionally omitted.

## 5. Real inference and SDK evidence

All rows below are live requests through `http://127.0.0.1:8000/v1` against the existing Ollama models. Requests were sequential, small-context, and bounded. Output text and credentials are intentionally omitted.

| Path | Model | Result |
|---|---|---|
| cURL non-stream | `qwen3:1.7b` alias | HTTP 200; stop; usage 33 prompt / 7 completion; provider total about 1.15 s |
| cURL SSE | `qwen3:1.7b` | Completed SSE with final usage and `[DONE]`; stop; 23 / 4 tokens |
| cURL non-stream | `qwen3:4b-instruct` alias | HTTP 200; stop; 26 / 5 tokens; provider load about 2.35 s |
| cURL SSE | `qwen3:4b-instruct` | Completed SSE with final usage and `[DONE]`; stop; 16 / 5 tokens |
| OpenAI Python SDK | both models | Native model listing, non-streaming and streaming passed; both 4B stream/non-stream passed |
| OpenAI TypeScript SDK | `qwen3:4b-instruct` | Native model listing, non-streaming and streaming passed; process exited successfully |
| Dashboard Playground | `qwen3:4b-instruct` | Real streamed request completed; browser showed first content token about 3.74 s, total about 3.81 s, observed 71.8 tokens/s |
| Background job API | `local-text-quality` | Real queued request completed; 13 prompt / 24 generated tokens; no prompt persisted |

Error-path checks exposed and fixed an incorrect scheduler error helper invocation; insufficient resources now return normalized HTTP 503 with retry guidance. A short first Qwen stream hit its output-length finish condition as expected, and a malformed test request was corrected before recording the successful cases. Client cancellation/timeout paths are covered by mock/regression tests; live cancellation of an in-progress provider stream was not recorded as a successful real-model case.

## 6. Benchmark results

A one-run warm benchmark was recorded for each model via the benchmark runner. These are single-run observations, not stable performance promises.

| Model | TTFT | Total inference | Observed generation | Provider prompt rate | Provider generation rate | Peak observed VRAM | Peak observed RAM | GPU peak / temperature |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `qwen3:1.7b` | 15.05 ms | 63.54 ms | 144.34 tok/s | 3019.69 tok/s | 145.01 tok/s | 1.63 GiB | 9.27 GiB | 8% / 50 °C |
| `qwen3:4b-instruct` | 23.97 ms | 124.88 ms | 69.37 tok/s | 1005.56 tok/s | 69.47 tok/s | 2.87 GiB | 8.61 GiB | 2% / 53 °C |

The table distinguishes observed end-to-end/gateway values from provider-reported evaluation rates. RAM/VRAM/utilization/temperature are sampled by the system monitor; peaks can miss brief changes between samples. Model-load timing comes from provider warm-up/load metadata and is not included in the compact table because it reflects warm-up behavior rather than a cold-start comparison. No cold-start benchmark was run. No previous benchmark references were reused.

## 7. Scheduler, queue, and model compatibility

- Runtime admission checks available RAM/VRAM and configured reserves; concurrent NexusAI inference is serialized. One inference and one benchmark are tested through the real provider. A no-resource path returns 503, and tests cover release after cancellation/failure.
- External GPU use can change after admission and is not controlled by NexusAI. The scheduler does not kill external processes or unload provider-managed models.
- Queue ordering, cancellation, provider failure and restart reconciliation have mock/regression coverage. A real queued inference completed. **Queue persistence is metadata persistence, not durable execution:** payloads are not stored and restart marks unfinished jobs interrupted.
- Model loaded state is distinct from active request status. Runtime compatibility remains estimated except for models successfully inferred; success proves that bounded configuration worked, not all context/batch settings.
- Model load/unload UI controls are not exposed because ownership cannot be safely guaranteed.

## 8. RakUI migration

RakUI integration status is **Partial**. Actual packaged exports are used: Button, Badge, Card, EmptyState, Input, Select, Textarea, plus shipped tokens/styles. Verified identifiers are style `fluent`, theme `neumorph`, effective mode `light|dark` with System preference, and app-level Comfortable density. Fresh public clone installation uses checked-in MIT package archives and a root pnpm lockfile, without private registry credentials. Density is an application preference because this RakUI release does not expose a global density API. Shell, tables, charts, and some domain components remain custom. See `docs/RAKUI_INTEGRATION.md`.

## 9. UI/browser verification

- The current Next.js production build was served on `127.0.0.1:3000`; Gateway health on `127.0.0.1:8000` returned HTTP 200. Both are loopback-bound.
- Headless Chrome/CDP verified session bootstrap using an HttpOnly cookie (no admin credential persisted in `document.cookie`), model selection, and a real Playground response. The browser UI used RakUI Fluent/Neumorph attributes and the selected model.
- Settings controls are implemented for System/Light/Dark, density, text size, and Thai/English. English and Thai dictionary entries were checked for missing settings strings, and production build passed after the fixes.
- Responsive page rendering and a range of viewport sizes were not exhaustively captured in this continuation. No screenshots containing host data or secrets are committed. Keyboard-only, screen-reader and measured WCAG AA contrast testing remain incomplete.

## 10. Security and privacy audit

- Temporary validation application key was revoked after testing, and its application was disabled. No credential is included here.
- Gateway binds to loopback. No external telemetry, prompt logging, cloud fallback, or automatic model downloads were introduced.
- Current tree scan/context review found no actual secret. Generic placeholder strings in integration docs/tests are examples.
- Historical commits `6948781` and `b23c8cb` contain generic hardware specifications, driver/runtime values, capacity/mount counts, and private filesystem mount references in prior tracked report text. Review did not find a credential, serial number, UUID value, or API secret. The history is not rewritten; those commits remain reachable on local `dev` and are not pushed in this work. Generic CPU/GPU/RAM reference values are not themselves credentials, but private path details should be sanitized before any future publication of those commits.
- Runtime database, model weights and screenshots remain outside tracked source.

## 11. License and public distribution

AGPL-3.0 is unchanged. The vendored RakUI package archives include MIT notices, retained in `THIRD_PARTY_NOTICES.md`; this is an engineering compatibility review, not legal advice. Model licenses remain separate. Public npm packages were unavailable at inspection time; local package archives and a lockfile allow a fresh clone/build without RakUI credentials. CI install should not require secrets. A full dependency license/advisory audit remains future work.

## 12. Verification results

- Backend: **29 passed**, one upstream Starlette/httpx TestClient deprecation warning.
- Ruff: passed.
- Python `compileall`: passed.
- Frontend ESLint: passed.
- Frontend TypeScript: passed.
- Next.js production build: passed.
- Real cURL, Python SDK and TypeScript SDK inference: passed as listed above.
- Real Playground streaming: passed.
- Real warm benchmarks: completed for both existing models.
- Database original: preserved; tests cover additive migration/integrity. Disposable runtime database was used for real validation.
- Standard CI and clean public GitHub Actions were not run remotely.

## 13. Acceptance matrix

| Criterion | Status | Evidence / limitation |
|---|---|---|
| Existing repository/database/models preserved | Verified | Existing branch and runtime untouched; isolated NexusAI DB used |
| Hardware/provider/model discovery | Verified | Live local hardware and Ollama/model check |
| Real non-stream and streaming inference | Verified | Both installed models through gateway |
| Python/TypeScript official SDK | Verified | Real Ollama-backed gateway requests |
| Playground real streaming | Verified | Headless Chrome session and actual 4B response |
| Benchmarks/history | Verified | One warm run per model; metrics persisted and shown in dashboard |
| Authentication and temporary key revocation | Verified | HttpOnly session; scoped test key revoked after tests |
| Scheduler resource admission | Partial | Resource gate and lock tests plus real serial inference; external GPU race remains |
| Durable background job execution | Partial | Real queued execution; restart recovery marks unfinished jobs interrupted |
| RakUI Fluent + Neumorph | Partial | Real packages/tokens/styles; some shell/data components remain app-owned |
| Public fresh clone RakUI installation | Verified | Vendored licensed archives and frozen pnpm lockfile; installed offline |
| Browser visual/accessibility matrix | Partial | Production browser and Playground verified; all viewport/accessibility combinations not completed |
| Git history privacy | Partial | No credential found; old host-specific path text remains in reachable history |
| AGPL-3.0 | Verified | License retained |
| v0.1.0-beta | **Not ready** | Queue durability semantics, full visual/accessibility review, history publication decision, and other alpha gaps remain |

## 14. Known limitations and next work

- The job queue cannot replay interrupted requests because privacy defaults prohibit prompt retention.
- Scheduler is single-process/single-flight and cannot lock out external Ollama or GPU workloads globally.
- Benchmark runs are short, warm, and single sample; they do not validate cold-start or long-run thermal behavior.
- RakUI package versions are inconsistent (`0.0.0` packages) until upstream publishes immutable semantic releases; integration is partial.
- Public historical report commits retain old host-specific filesystem references; no rewrite/push was performed.
- Full WCAG, keyboard, mobile/tablet, and language/theme visual matrix remains incomplete.
- Model lifecycle operations, richer app capability allowlists, and additional provider/hardware adapters remain incomplete.

## 15. Round 3 readiness

The real text gateway and provider boundary are verified and suitable to begin isolated ComfyUI/image-provider design work. Image inference is not implemented. Round 3 should add the adapter, explicit async image-job semantics, asset storage, cancellation/progress, storage limits, license metadata, and user-confirmed downloads per `docs/ROUND_3_PLAN.md`. No image model weights were downloaded.

## 16. Services for manual review

- Dashboard: <http://127.0.0.1:3000>
- Gateway: <http://127.0.0.1:8000>
- OpenAI API base: <http://127.0.0.1:8000/v1>
- API docs: <http://127.0.0.1:8000/docs>

The dashboard and API are left available on loopback for manual review. Application version remains `0.1.0-alpha`; no beta release is claimed.

## 18. GameCast Studio integration example

Use a scoped inference key stored in GameCast Studio’s local secret configuration. Do not edit the GameCast Studio repository as part of this integration example.

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8000/v1",
    api_key="YOUR_NEXUSAI_INFERENCE_KEY",
)

for chunk in client.chat.completions.create(
    model="local-text-fast",
    messages=[{"role": "user", "content": "Summarize the current match."}],
    stream=True,
    max_tokens=96,
):
    text = chunk.choices[0].delta.content
    if text:
        print(text, end="", flush=True)
```

This SDK path was exercised with a live local model during Round 2.2; the example key is a placeholder and is not a credential.

## 19. Storage consumption

The repository source diff adds no model weights, runtime database, generated images/audio, screenshots, or secrets. Dependency/build storage is environment-local and excluded from Git; no public report of private disk paths or device IDs is included.

## 20. Recommended next phase

1. Define whether durable jobs may opt in to encrypted, expiring payload persistence; otherwise retain Interrupted-on-restart semantics.
2. Complete keyboard, screen-reader, contrast and full viewport verification for RakUI Light/Dark and Thai/English.
3. Replace vendored RakUI artifacts after immutable public package releases and supported density APIs are available.
4. Review a sanitized public-history remediation plan before any future publication of local commits.
5. Continue Round 3 with ComfyUI provider and image-job architecture; do not download model weights without explicit confirmation.

## Round 3.0 local provider discovery

The authenticated discovery route `GET /api/v1/providers/comfyui` checks the local server on port 8188. An optional integer port selects another loopback port. Discovery reads system information and checkpoint names using the [ComfyUI server routes](https://docs.comfy.org/development/comfyui-server/comms_routes). Missing or malformed responses leave the checkpoint list unknown. No listener was found on the default port. The backend suite passed 31 tests including two mock discovery tests, and Ruff passed. Image submission, downloads, assets, image scheduling and dashboard integration remain pending. No image benchmark was recorded.

## Round 3.0 current checkpoint

Asset metadata migration 7 and authenticated list/retrieve/delete routes are committed. Backend tests and Ruff passed after this change. ComfyUI discovery exists, but the service is not installed and no image model is present. Image Generation API and Playground are incomplete. Historical commits 6948781 and b23c8cb contain private mount path data in the development report. They are ancestors of local dev and are not present on origin/main. Publishing this branch would expose that data. Push is therefore blocked until a history remediation approach is explicitly authorized. No rewrite or force push was performed.


## Round 3B experimental image backend

CPU-only verification passed 53 backend tests, Ruff, Python compilation,
ESLint, TypeScript and the Dashboard production build. Automated integration
exercises a loopback ComfyUI test server,
WebSocket progress and history polling, scoped cancellation, timeout and
restart fencing, cross-provider scheduling, and registered PNG assets. The
official OpenAI Python and TypeScript SDKs exercise the image generation
subset with synthetic outputs. The provider requires a confirmed SD 1.5
checkpoint and metadata-disabled mode. The feature remains off by default.
See the [image API](guides/image-generation.md) and
[local hardware acceptance checklist](guides/comfyui-provider.md). Real
ComfyUI, GPU image generation, memory measurements, and image quality have
not been verified in Round 3B.

### Round 3B final hardening

- Separate total VRAM estimates from additional reservation demand. Recheck Ollama residency at admission and conservatively budget ComfyUI requests without assuming cache ownership.
- Add audited admin recovery for image fences after provider restart or missing history. Recovery requires an attestation that the original process stopped and verifies the original endpoint reports an empty queue.
- Scope model discovery by provider and application permission. Recheck queued key authorization and deadlines, reject malformed provider confirmation, and retain asset records when deletion fails.
- Real GPU admission, provider cache behavior and image quality remain pending the local hardware acceptance checklist.
