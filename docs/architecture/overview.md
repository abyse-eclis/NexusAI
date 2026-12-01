# Architecture overview

NexusAI is a local-first modular monolith. The FastAPI process owns the management and inference APIs, hardware adapters, provider adapters, and SQLite persistence. The Next.js dashboard is a local browser client and stores the administrator key in browser local storage only after the user enters it.

## Request flow

1. The API validates a bearer key and scope.
2. Management calls read real host metrics, local provider status, or SQLite state.
3. Inference calls resolve a registered alias, confirm the target model is installed in Ollama, then proxy the OpenAI-compatible request to Ollama.
4. Streaming bytes are forwarded as SSE without collecting the full response.

## Current boundaries

- Hardware adapter: Linux CPU/memory/storage via psutil and procfs; NVIDIA via NVML, falling back to `nvidia-smi`.
- Provider adapter: Ollama over HTTP. Other providers are not advertised as ready.
- Persistence: SQLite with WAL mode, keys stored as SHA-256 hashes, model files and runtime data kept outside the repository.
- API permissions: inference keys authorize `/v1/*`; admin keys authorize management endpoints.
- Default network binding is loopback.

A persistent scheduler, jobs worker, and actual model compatibility estimator remain future work. Job table presence does not imply job execution support.
