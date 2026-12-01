# Development Round 2 gap analysis

## Audit state

- Working tree was clean on local branch `dev`; `main` and `origin/main` remain at the original initial commit.
- Previous local MVP commits and the alpha development report were reviewed.
- Existing gateway has FastAPI routes, SQLite WAL schema creation, Ollama discovery, host metrics, and a one-page Next.js dashboard.
- Existing tests cover hardware snapshot shape, schema/WAL initialization, key scope/revocation and alias validation. They do not exercise chat requests, streaming, provider failures, scheduler behavior, migrations, or real inference.
- No Alembic migrations exist. SQLite schema is currently initialized with `CREATE TABLE IF NOT EXISTS`.
- Listening services: NexusAI API `127.0.0.1:8000`, dashboard `127.0.0.1:3000`, Ollama `127.0.0.1:11434`, plus unrelated local listeners. Other projects/services are left untouched.
- Current provider observation: a local Ollama service and previously installed models were discovered. A model server process and a loaded model were present during inspection. A point-in-time GPU utilization sample does not prove the provider is idle or establish that an inference test will not contend with another application. Exact model names and host details are omitted from this public-facing report.

## Priority gaps

| Priority | Gap | Round 2 action |
|---|---|---|
| P0 | Chat contract and provider errors lack integration coverage; request validation and scopes are incomplete | Validate fields, isolate inference scope, normalize provider status/errors, add SDK contract tests with a mocked Ollama transport |
| P0 | No admission/concurrency controls or cancellation ownership | Add conservative single-flight scheduler and configurable resource gate; hold/release locks around actual provider calls |
| P1 | Jobs table has no lifecycle or restart recovery | Add versioned SQLite migrations, durable job creation/claim/state transitions/cancel/recovery APIs; do not persist prompts/results |
| P1 | API key/app authorization lacks rate, expiry, rotation and application ownership enforcement | Add database-backed key metadata and local rate/concurrency limits; expose only implemented controls |
| P1 | Dashboard navigation implies unsupported pages; one page contains manual quick playground only | Replace misleading navigation with functional screens/actions for available API surfaces and explicit disabled future features |
| P1 | Benchmark and verified compatibility are absent | Provide explicit benchmark job interface and history schema; do not run benchmark under current external GPU uncertainty |
| P2 | Installation and repository docs claim several controls without complete implementation | Reconcile README, API docs, support matrix, and round report to measured state |

## Safe-test decision

The host has an Ollama `llama-server` process and a loaded 4B model; a single zero-utilization GPU sample is insufficient to establish that no external request is active. No real inference or benchmark is run until repeated process/provider observations support a safe window. SDK tests against a controlled mock upstream are kept separate and will not be described as real inference.
