#!/usr/bin/env bash
# Creates the Kubernetes secrets the agents need. Values come from environment variables and are streamed to kubectl on
# stdin: they are never written to a file or placed on a command line. Safe to re-run (secrets are updated in place).
#
#   export GROQ_API_KEY=gsk_...  LLM_MODEL=<groq model id>               # Groq Cloud (default)
#   #   or any OpenAI-compatible proxy: export LLM_PROVIDER=litellm LITELLM_BASE_URL=https://<host>/v1 LITELLM_API_KEY=... LLM_MODEL=<alias>
#   export SEARCH_PROVIDER=searxng        # default; uses the in-cluster SearXNG from searxng.yaml
#   #   or: export SEARCH_PROVIDER=brave BRAVE_API_KEY=...
#   export API_KEY=generate               # optional: protect the orchestrator; the API gateway gets the same key
#   export WORKSHOPS_CONTACT=you@example.com   # required by Nominatim's usage policy; enables nearby-workshop search
#   export PUBLIC_API_KEY=generate        # optional: require this key (X-API-Key) on the public API gateway
#   deploy/create_secrets.sh
#
# Optional per-agent models: FORUM_A_MODEL FORUM_B_MODEL SYMPTOMS_MODEL VALIDATOR_MODEL VEHICLE_MODEL.
# Needs: kubectl pointed at the cluster (az aks get-credentials ...).
set -euo pipefail

need() { [[ -n "${!1:-}" ]] || { echo "error: $1 is not set" >&2; exit 1; }; }
LLM_PROVIDER="${LLM_PROVIDER:-groq}"
case "$LLM_PROVIDER" in
  groq)      need GROQ_API_KEY; need LLM_MODEL ;;
  litellm)   need LITELLM_BASE_URL; need LITELLM_API_KEY; need LLM_MODEL
             case "$LITELLM_BASE_URL" in https://*|http://*) ;; *) echo "error: LITELLM_BASE_URL must start with http(s)://" >&2; exit 1 ;; esac ;;
  *) echo "error: LLM_PROVIDER must be groq or litellm" >&2; exit 1 ;;
esac
SEARCH_PROVIDER="${SEARCH_PROVIDER:-searxng}"
case "$SEARCH_PROVIDER" in
  searxng) SEARXNG_URL="${SEARXNG_URL:-http://searxng.search.svc.cluster.local:8080}" ;;
  brave)   need BRAVE_API_KEY ;;
  *) echo "error: SEARCH_PROVIDER must be searxng or brave" >&2; exit 1 ;;
esac

# </dev/null: this helper runs inside pipelines that stream secret data on stdin; it must not read it
ensure_ns() { kubectl create namespace "$1" --dry-run=client -o yaml </dev/null | kubectl apply -f - >/dev/null; }

# put_secret <namespace> <name>   (key=value lines on stdin)
put_secret() {
  ensure_ns "$1"
  kubectl -n "$1" create secret generic "$2" --from-env-file=/dev/stdin --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  echo "ok: secret $2 in namespace $1"
}

declare -A MODEL_VAR=([forum-a]=FORUM_A_MODEL [forum-b]=FORUM_B_MODEL [symptoms]=SYMPTOMS_MODEL [validator]=VALIDATOR_MODEL [vehicle]=VEHICLE_MODEL [signals]=SIGNALS_MODEL [scenario]=SCENARIO_MODEL)
for agent in forum-a forum-b symptoms validator vehicle signals scenario; do
  var="${MODEL_VAR[$agent]}"
  {
    printf 'LLM_MODE=%s\nLLM_MODEL=%s\n' "$LLM_PROVIDER" "$LLM_MODEL"
    if [[ "$LLM_PROVIDER" == groq ]]; then printf 'GROQ_API_KEY=%s\n' "$GROQ_API_KEY"
    else printf 'LITELLM_BASE_URL=%s\nLITELLM_API_KEY=%s\n' "$LITELLM_BASE_URL" "$LITELLM_API_KEY"; fi
    if [[ -n "${!var:-}" ]]; then printf '%s=%s\n' "$var" "${!var}"; fi
  } | put_secret "agent-$agent" llm
done

for agent in forum-a forum-b symptoms; do
  if [[ "$SEARCH_PROVIDER" == brave ]]; then
    printf 'SEARCH_PROVIDER=brave\nBRAVE_API_KEY=%s\n' "$BRAVE_API_KEY"
  else
    printf 'SEARCH_PROVIDER=searxng\nSEARXNG_URL=%s\n' "$SEARXNG_URL"
  fi | put_secret "agent-$agent" search
done

if [[ "$SEARCH_PROVIDER" == searxng ]]; then
  ensure_ns search
  if kubectl -n search get secret searxng >/dev/null 2>&1; then
    echo "ok: secret searxng already exists in namespace search (left unchanged)"
  else
    printf 'SEARXNG_SECRET=%s\n' "$(openssl rand -hex 32)" | put_secret search searxng
  fi
fi

GATEWAY=()
if [[ -n "${API_KEY:-}" ]]; then
  if [[ "$API_KEY" == generate ]]; then API_KEY="$(openssl rand -hex 24)"; fi
  printf 'API_KEY=%s\n' "$API_KEY" | put_secret diag-orchestrator auth
  GATEWAY+=("ORCHESTRATOR_API_KEY=$API_KEY")   # the gateway authenticates to the orchestrator with it; clients never see it
fi
if [[ -n "${PUBLIC_API_KEY:-}" ]]; then
  if [[ "$PUBLIC_API_KEY" == generate ]]; then PUBLIC_API_KEY="$(openssl rand -hex 24)"; GENERATED_PUBLIC=1; fi
  GATEWAY+=("PUBLIC_API_KEY=$PUBLIC_API_KEY")
fi
if [[ ${#GATEWAY[@]} -gt 0 ]]; then
  printf '%s\n' "${GATEWAY[@]}" | put_secret web-api gateway
  if [[ "${GENERATED_PUBLIC:-}" == 1 ]]; then
    echo "generated public API key (shown once; the UI has an API key field, other clients send X-API-Key): $PUBLIC_API_KEY"
  fi
fi
if [[ -n "${WORKSHOPS_CONTACT:-}" ]]; then   # identifies you to OpenStreetMap's Nominatim (usage policy); enables the workshops agent
  printf 'WORKSHOPS_CONTACT=%s\n' "$WORKSHOPS_CONTACT" | put_secret agent-workshops workshops
else
  echo "note: WORKSHOPS_CONTACT not set; the workshops agent stays not-ready until you create its secret (email or URL identifying you)"
fi
echo "done. Restart pods that started before their secret existed: kubectl rollout restart deploy -n <namespace> <name>"
