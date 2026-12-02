# ComfyUI provider integration and local acceptance

Round 3B is experimental and disabled by default. Cloud checks use a controlled mock server. Real ComfyUI, GPU memory estimates and generated image quality still require local acceptance.

## Local configuration

- Use a trusted ComfyUI installation with an already installed SD 1.5 checkpoint. Launch ComfyUI on loopback with `--disable-metadata`; NexusAI requires the flag to appear in `/system_stats`. The provider must support submitting a caller-specified UUID as `prompt_id`.
- Configure `NEXUSAI_COMFYUI_URL` with a literal IPv4 or IPv6 loopback address and explicit port, for example `http://127.0.0.1:8188`. Credentials, redirects, hostnames and non-loopback URLs are rejected. Use one Gateway worker and one trusted local ComfyUI endpoint.
- Set `NEXUSAI_COMFYUI_SD15_CHECKPOINTS` to a JSON array of installed checkpoint names whose architecture you have verified. Set `NEXUSAI_IMAGE_GENERATION_ENABLED=true` and restart NexusAI. `NEXUSAI_IMAGE_ASSET_DIR` can point to a private directory outside the checkout. Its default is `generated-assets` under the NexusAI data directory.
- Check `GET /api/v1/providers/comfyui` with an admin key. Create aliases such as `local-image-fast` or `local-image-quality` through `POST /api/v1/aliases` with `provider: "comfyui"` only after the checkpoint is reported installed and compatible.

## Provider contract and limitations

The adapter reads `/system_stats` and `/models/checkpoints`, submits a fixed workflow to `POST /prompt`, observes scoped progress on `/ws?clientId=…`, polls `/history/{prompt_id}` for terminal state, and streams only the matching job’s PNG outputs via `/view`. The workflow uses built-in nodes. Applications cannot submit ComfyUI workflows or select arbitrary nodes. SDXL and image-to-image require separate future workflows.

Cancellation of pending provider work uses the prompt-specific `POST /queue` deletion. Running work can drain. The adapter avoids `/interrupt` because older installations treat it as server-wide and NexusAI does not interrupt other workloads. After timeouts, cancellation, shutdown or an ambiguous submit, a persistent fence blocks new NexusAI reservations until terminal history confirms the previous provider job has stopped. Gateway restarts mark unfinished jobs Interrupted and never replay prompts. If the provider loses the corresponding history, the fence fails closed. Investigate the original provider state before resuming. A timeout alone is insufficient evidence that the GPU is free.

NexusAI coordinates its own text and image jobs only. Existing Ollama cancellation relies on closing the inference request. Ollama does not provide a durable remote job reference for reconciliation. It does not control workloads started outside Gateway. Admission uses sampled free VRAM/RAM, configured reserves, and an estimate for the selected workflow and resolution. Real VRAM use is not yet measured for this image path. Preserve ComfyUI history while NexusAI is reconciling. ComfyUI retains its own history in memory and may retain its own output files on disk even after a NexusAI asset is deleted. The provider needs its own output retention policy. `--disable-metadata` prevents ComfyUI from embedding prompts in its own output PNGs.

API references are available in the [ComfyUI routes documentation](https://docs.comfy.org/development/comfyui-server/comms_routes), [server source](https://github.com/Comfy-Org/ComfyUI/blob/master/server.py), and [official WebSocket example](https://github.com/Comfy-Org/ComfyUI/blob/master/script_examples/websockets_api_example.py).

## Local hardware acceptance checklist

- [ ] Record the ComfyUI version and verify caller-supplied prompt IDs against the installed build using an isolated NexusAI data directory and temporary application keys.
- [ ] Enable the feature for a known installed SD 1.5 checkpoint. Confirm discovery, alias resolution, and clear errors for unavailable ComfyUI and unlisted checkpoints.
- [ ] Generate one 512×512 PNG through the native job route and the OpenAI-compatible route. Inspect decoded content, dimensions, ownership, deletion and metadata privacy on both systems.
- [ ] Observe WebSocket progress, then disconnect it and verify completion through polling. Record observed peak VRAM and RAM separately from scheduler estimates.
- [ ] Queue text → image → text on the same GPU. Verify reservations and orderly execution, plus admission errors while free memory is below the configured thresholds.
- [ ] Cancel pending and running image jobs. Trigger an execution timeout and a Gateway restart during a running job. Confirm a new reservation is rejected until terminal ComfyUI history is available.
- [ ] Verify an unrelated external job continues untouched. Revoke the temporary keys and remove disposable data after validation.

## Recover a fence after lost history

1. As an administrator, list unresolved jobs with `GET /api/v1/admin/image-fences`. Record the job ID, provider reference, and original endpoint.
2. Verify on the provider host that the original ComfyUI process has stopped and cannot finish or accept the earlier submission. If it is still running, let it finish and preserve its history. An empty queue, disconnect, elapsed timeout or missing history alone is insufficient. Coordinate with other users before restarting a shared provider.
3. Bring the verified replacement instance up on the same loopback endpoint and check that it is idle. Use `POST /api/v1/admin/image-fences/{job_id}/recover` with `{"confirm_job_id":"<exact job ID>","evidence":"original_provider_process_stopped"}`. Gateway checks the original endpoint for an empty running and pending queue while holding the shared reservation lock. It rejects offline endpoints, nonempty queues and active Gateway jobs.
4. Check the audit entry through the list route. It records the actor, timestamp, job, provider reference, endpoint and evidence. Recovery releases the reservation fence without replaying the job or changing its terminal result. If the endpoint is temporarily offline, restore it first and retry the check. Keep the Gateway data directory intact across restarts.

## Memory and output retention

The image admission estimate has a 2 GiB base and adds `width × height × batch_size × 2048` bytes for runtime work. A 512×512 batch of one is estimated at 2.5 GiB total and requires 3.25 GiB free with the default 768 MiB reserve. For ComfyUI, the scheduler treats the full estimate as additional demand because the standard API does not confirm checkpoint residency on the selected GPU. A repeated job can therefore be denied when either provider retains allocations. Use a smaller image or batch if the available headroom is low. ComfyUI low-VRAM settings do not change the NexusAI estimate.

For text jobs, Gateway refreshes Ollama `/api/ps` under the reservation lock before granting the lower additional-runtime estimate. The credit applies to an exact model reported fully resident by local Ollama on a host with one observed GPU. The total cold estimate remains separate. Missing, stale, partial, or ambiguous residency uses the cold estimate. Neither provider receives automatic unload or global cache-clear requests. Ollama's per-model unload and ComfyUI's `/free` can affect shared state. Gateway continues to check free VRAM/RAM for each job after the prior reservation ends.

| Store | Retention |
| --- | --- |
| NexusAI assets | Owner or admin deletes the sanitized copy through the asset API. A file deletion failure retains the registry entry for retry. |
| ComfyUI outputs | Standard `/view` retrieves files, and ComfyUI provides no standard per-output deletion contract tied to a NexusAI job. On an instance dedicated to NexusAI, point ComfyUI `--output-directory` to a private directory and apply an operator-managed retention policy after jobs finish. On a shared instance, retain unrelated files and review only NexusAI job-prefixed outputs. |
| ComfyUI workflow history | The provider may keep prompt graphs in memory. Preserve terminal history while a fence is unresolved. Provider history controls are independent of NexusAI asset deletion. |
| NexusAI job metadata | Stores job parameters without prompts, along with job status and references. Recovery audit records are separate from job retention and contain no prompt. |
