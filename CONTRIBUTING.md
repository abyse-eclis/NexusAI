# Contributing

Thanks for helping improve NexusAI. Please open an issue before large changes and keep pull requests focused.

- Preserve the GNU AGPL-3.0 license and required notices.
- Never commit secrets, model weights, databases, generated media, or private prompts.
- Use mock hardware in standard tests. Real hardware checks must be optional and must not load models automatically.
- Run backend tests and frontend lint/type/build checks for the areas changed.
- Document meaningful architecture decisions in `docs/adr/`.
- Do not claim support for a provider or platform until its adapter is implemented and verified.
