#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
command -v uv >/dev/null || { echo "uv is required" >&2; exit 1; }
command -v pnpm >/dev/null || { echo "pnpm is required" >&2; exit 1; }
(cd "$ROOT/apps/gateway" && uv sync --extra nvidia)
(cd "$ROOT/apps/dashboard" && pnpm install)
(cd "$ROOT/apps/gateway" && uv run python -m nexusai) &
API_PID=$!
(cd "$ROOT/apps/dashboard" && pnpm dev) &
WEB_PID=$!
trap 'kill "$API_PID" "$WEB_PID" 2>/dev/null || true' EXIT INT TERM
wait
