# Round 3 — Image Generation Architecture Plan

Round 3B implements an opt-in SD 1.5 image generation slice using the shared
Gateway scheduler and generated asset registry. See the
[image API](guides/image-generation.md) and
[provider acceptance checklist](guides/comfyui-provider.md). Real hardware
validation remains pending.

## Provider boundary

Add a ComfyUI adapter implementing provider discovery, capability reporting,
workflow submission, progress polling, cancellation, and result metadata. Keep
ComfyUI-specific workflow graphs inside the adapter; the gateway should pass a
validated capability request and provider-neutral options.

## Asynchronous image jobs

Extend the persistent job model with an additive migration for `image_generation`
and `image_edit` job types, provider/model IDs, sanitized workflow configuration,
progress, cancellation state, result references, and terminal error metadata. Use
atomic SQLite claims and the same conservative single-worker/resource lock policy
until multi-process coordination has explicit tests. Do not persist source images
or prompts unless the user enables retention.

## API and assets

Implement OpenAI-compatible image generation/edit routes only with an actual
provider. Return asynchronous job references or a documented wait strategy, then
expose asset IDs rather than untrusted filesystem paths. Store generated assets
outside the source tree with size limits, random IDs, content-type checks, and a
retention policy. Validate paths against a configured storage root.

## Catalog and downloads

Keep model catalog metadata separate from installed model state. Each entry needs
source/version, expected download size, runtime memory estimate, quantization,
capabilities, license/commercial terms, storage requirements, and estimated vs
verified compatibility. Download only after explicit confirmation; verify
integrity and available disk space, report progress, and support safe cancellation.

## Scheduler requirements

Image jobs should estimate VRAM/RAM using provider/workflow metadata, queue behind
text inference under the default single-job policy, support progress/cancellation,
and release reservations on every exit path. Do not claim gaming-priority or
multi-GPU support until enforced and tested. No external process may be killed or
unloaded automatically.

## Round 3 gates

Before enabling the UI/API, add mock adapter tests, storage/path security tests,
job recovery tests, license display, explicit download confirmation, and real
ComfyUI end-to-end verification on an exclusive hardware window. Standard CI must
remain CPU-only and must not download model weights.


## Round 3B follow-up

The native job route and OpenAI-compatible wait route are implemented. The
scheduler uses one in-process reservation and fences new work on uncertain
provider state. Reconciliation verifies terminal history without replaying
prompts. Multi-process coordination, automatic asset retention, additional
model families, image editing, catalog management and the full Image Playground
remain future work. The existing benchmark route retains its own metadata.
