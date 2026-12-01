# Repository guidance

- Keep runtime state and models outside this repository.
- Keep default server binds on loopback.
- Do not download models, kill external processes, or modify global Ollama settings.
- Use adapter boundaries for hardware and inference providers.
- Missing sensor readings are `null` with an explicit status/reason, never fabricated zeroes.
- Do not report estimates as measured compatibility or benchmark results.
- Update documentation and `docs/DEVELOPMENT_REPORT.md` when scope or support claims change.
