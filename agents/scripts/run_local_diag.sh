#!/usr/bin/env bash
# Starts the diagnosis flow locally: canfilter 8201, forum-a 8202, forum-b 8203, symptoms 8204, validator 8205, formatter 8206, vehicle 8207,
# orchestrator 8200.  Offline demo without LLM/search keys:
#   LLM_MODE=mock SEARCH_PROVIDER=fixture SEARCH_FIXTURE_FILE=tests/fixtures_search.json scripts/run_local_diag.sh
# Real run: export LITELLM_BASE_URL LITELLM_API_KEY LLM_MODEL and SEARCH_PROVIDER (+ SEARXNG_URL or BRAVE_API_KEY).
set -euo pipefail
cd "$(dirname "$0")/.."
PY=${PYTHON:-.venv/bin/python}
export CANFILTER_URL=http://127.0.0.1:8201 FORUM_A_URL=http://127.0.0.1:8202 FORUM_B_URL=http://127.0.0.1:8203
export SYMPTOMS_URL=http://127.0.0.1:8204 VALIDATOR_URL=http://127.0.0.1:8205 FORMATTER_URL=http://127.0.0.1:8206
export VEHICLE_URL=http://127.0.0.1:8207
pids=()
trap 'kill "${pids[@]}" 2>/dev/null || true' EXIT INT TERM
port=8201
for role in canfilter forum_a forum_b symptoms validator formatter vehicle; do
  "$PY" -m uvicorn "candiag.$role.app:app" --port "$port" --log-level warning & pids+=($!)
  port=$((port+1))
done
"$PY" -m uvicorn candiag.diag_orchestrator.app:app --port 8200 --log-level info & pids+=($!)
echo "orchestrator: http://127.0.0.1:8200/docs"
wait
