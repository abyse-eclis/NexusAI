# ADR-0001: Local-first modular monolith

- Status: Accepted
- Date: 2026-11-30

## Decision

Use FastAPI and provider/hardware adapters in one Python service, a separate Next.js dashboard, and SQLite in WAL mode for initial state. Bind the API and dashboard to loopback by default. Integrate installed Ollama through its existing local API.

## Context

The initial product is a self-hosted gateway on a resource-limited machine. Separating services or introducing Redis/PostgreSQL would add operational cost without helping the first supported use case. Ollama already owns model loading and inference, so NexusAI should discover and proxy rather than duplicate model management.

## Consequences

The first release is straightforward to run locally and preserves the boundary between NexusAI and external inference processes. SQLite limits concurrent write throughput; a single process and conservative serialized GPU policy are suitable initial constraints. The dashboard must authenticate against the API and must not receive server secrets from a bundled environment variable.
