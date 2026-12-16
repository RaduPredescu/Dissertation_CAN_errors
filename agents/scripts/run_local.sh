#!/usr/bin/env bash
# Starts all five agents + the orchestrator as local processes (ports 8101-8105, orchestrator on 8100).
# Set LLM_MODE=mock to run without an LLM; otherwise export LITELLM_BASE_URL, LITELLM_API_KEY, LLM_MODEL.
set -euo pipefail
cd "$(dirname "$0")/.."
PY=${PYTHON:-.venv/bin/python}
export DECODER_URL=http://127.0.0.1:8101 DETECTOR_URL=http://127.0.0.1:8102 ANALYST_URL=http://127.0.0.1:8103
export SOLUTIONS_URL=http://127.0.0.1:8104 VERIFIER_URL=http://127.0.0.1:8105
pids=()
trap 'kill "${pids[@]}" 2>/dev/null || true' EXIT INT TERM
i=1
for role in decoder detector analyst solutions verifier; do
  "$PY" -m uvicorn "candiag.$role.app:app" --port "810$i" --log-level warning & pids+=($!)
  i=$((i+1))
done
"$PY" -m uvicorn candiag.orchestrator.app:app --port 8100 --log-level info & pids+=($!)
echo "orchestrator: http://127.0.0.1:8100/docs"
wait
