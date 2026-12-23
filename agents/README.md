# candiag — multi-agent CAN diagnostics on Kubernetes

Input: **car model + CAN frames**. Output: a diagnosis page (JSON model + HTML fragment).

```
car + frames ─► canfilter ─► forum-a ─┐
                 (DTC codes)  forum-b ─┴► validator ─► formatter ─► page
                     │                       ▲
                     └─ no code / unresolved ─► symptoms ─► (client answers) ─► symptoms ─┘
```

| Agent | Namespace | LLM | Role |
| --- | --- | --- | --- |
| canfilter | `agent-canfilter` | no | Keeps diagnostic responses (OBD-II 03/07/0A, UDS 0x19 0x02), reassembles ISO-TP, decodes DTCs → `P0133` etc. (with a short description for common generic codes). Finds ECUs on non-standard ids by pairing tester requests with answers. Discards all other traffic |
| forum-a | `agent-forum-a` | yes | Searches **brand/enthusiast** forums for the car's make; explains the code and extracts solutions with citations |
| forum-b | `agent-forum-b` | yes | Same, over **general** automotive communities |
| symptoms | `agent-symptoms` | yes | When nothing is found: asks the client targeted questions, then searches all forums from the answers |
| validator | `agent-validator` | judge only | Drops uncited/foreign-source/unsafe/invented-code content, merges A+B (marks what both found), optional LLM relevance check |
| vehicle (optional) | `agent-vehicle` | fallback only | Car make/model/year -> platform + signal map (DBC) from vendored opendbc (MIT). `trusted` only for a model+year the catalog lists; otherwise the closest platform is reported as unverified. Orchestrator calls it when `VEHICLE_URL` is set; failures never block a diagnosis. Rebuild the catalog with `scripts/build_vehicle_catalog.py <opendbc checkout>` |
| signals (optional) | `agent-signals` | relates findings only | Decodes the **non-diagnostic** bus traffic with the vehicle's DBC and runs rule checks (silent ECU messages, wheel-speed mismatch, hot coolant, low battery, unstable idle, ...), linking findings to the detected codes so they can be read in context. Decodes only with a trusted map or when most bus ids match it; the optional LLM paragraph is validated against the findings |
| scenario (optional) | `agent-scenario` | plan only | A sentence about a car's behaviour -> a validated scenario plan -> synthetic CAN frames from the car's DBC (see "Sample frames for every car"); keyword parser fallback, so it works without an LLM |
| web-ui | `web-ui` | no | Serves the single-page app (`candiag/web_ui/index.html`) with its API base and CSP; production mode hides the demo banner and simulator picker |
| api-gateway | `web-api` | no | Public API: forwards an allow-list of routes (`/api/v1/...`) to the orchestrator, adds the orchestrator key server-side, optional `PUBLIC_API_KEY`, body-size limit. The only caller the orchestrator accepts |
| workshops (optional) | `agent-workshops` | no | Last resort: when the symptoms search also finds nothing, lists car workshops near the client (OpenStreetMap: Nominatim + Overpass), ranked open now, then unknown hours, then closed, with make match and distance. Needs the client's location (UI field or coordinates) and `WORKSHOPS_CONTACT` (Nominatim usage policy). Hours are evaluated only for simple `opening_hours` patterns; otherwise "not verified". Orchestrator calls it when `WORKSHOPS_URL` is set; failures never block the answer |
| formatter | `agent-formatter` | no | Page model v1.0 (JSON, plain text) + escaped HTML fragment; en/ro |
| diag-orchestrator | `diag-orchestrator` | no | Runs the flow, keeps the symptoms session |

## API (orchestrator)
Optional auth: set the `API_KEY` environment variable and clients must send `X-API-Key` (health probes and the demo page are unaffected). Forum results are cached in memory per car, code and language (`FORUM_CACHE_TTL_S`, default 6 h, `0` disables).

- `POST /v1/diagnose` `{car:{make,model,year?,engine?}, frames:[...]|candump:"...", language:"en"|"ro"}` — frames are candump lines (`(ts) can0 7E8#0643010133`) or `{id, data, t_s?}`.
- `status` in the response: `complete`, `needs_input` (page contains a `questions` section and `session_id`), `no_solution`.
- `POST /v1/diagnose/{session_id}/answers` `{answers:[{question_id, answer}], free_text?}` → final page. `GET /v1/diagnose/{session_id}` re-fetches the last page.
- Every string in `page` is plain text — render as text. `html` is already escaped.

## Simulated diagnostic sessions (VW Tiguan III 2025)
`CAN_Simulator_VW_dashboard_v2` can replay a workshop tester reading codes (OBD-II modes 03/07/0A, UDS 0x19 0x02, ISO-TP multi-frame, flow control) on top of each scenario's normal traffic:
```bash
cd ../CAN_Simulator_VW_dashboard_v2 && ../agents/.venv/bin/python -m tiguan_sim.diag_sim     # writes output/observations/<scenario>/diag_candump.log (+ evaluation/.../expected_dtcs.json)
```
ABS answers on 0x77D, outside the default OBD-II window; it is found automatically because the tester request precedes the answer (you can still pass `extra_response_ids: [2013]`). Codes C101B and P1800 are illustrative and will not be found on forums (that exercises the symptoms path). In the demo UI pick a scenario in the *Simulator scenario* list.

Score the flow against the simulator's ground truth (stack running, e.g. `make run-diag-mock`):
```bash
.venv/bin/python eval/run_diag_eval.py --url http://127.0.0.1:8200   # code recovery precision/recall; no extra response ids passed
```

## Frames in the real VW layout (DBC-driven)

`make gen-dbc-frames` encodes the simulator's telemetry with the real `vw_mqb.dbc` (real IDs, byte layouts, scales; ESP_21 also gets the published VW CRC and a rolling counter) and writes **new** files next to the simulator output: `dbc_candump.log`, `dbc_diag_candump.log` (adds the simulated tester session) and `evaluation/<scenario>/dbc_generation.json`. Carried: wheel speeds, vehicle speed, RPM, coolant, gear, ABS silence. Not carried (no signal in this DBC): battery voltage, DPF, EGR, DSG temperature, AWD, so those faults appear only as diagnostic codes. Cycle times are assumed and the layout is verified for Tiguan 2018-24, not the 2025 car. Synthetic: never replay onto a vehicle bus.

## Agent-to-agent protocol (A2A)

The `vehicle` and `signals` agents speak the open [Agent2Agent protocol](https://a2a-protocol.org) (JSON-RPC over HTTP, `a2a-sdk` 1.x) in addition to their plain `/v1/...` routes, and the orchestrator calls them that way by default.

- **Discovery:** each serves an Agent Card at `/.well-known/agent-card.json` (name, skills, input/output modes). `vehicle` offers `resolve_vehicle` and `generate_frames`, `signals` offers `analyse_signals`. `/v1/status` fetches the cards and fails if a skill the orchestrator needs is missing.
- **Calls:** `SendMessage` to `/a2a`. The input is one JSON data part with the skill id in the message metadata; the result comes back as one JSON data artifact of a finished task. The skill functions are the very ones behind the `/v1` routes, so both protocols return the same data (a test compares them).
- **Errors:** a refusal (no signal map, bad input) ends the task as `REJECTED`, a bug or upstream failure as `FAILED`, both with `{status, detail}` as the HTTP error would carry. Unexpected exceptions never leak their text, it stays in the pod log.
- **Safety:** the orchestrator never follows an address written in a card; the card says what an agent can do, the address always comes from `*_URL`. The agents stay unreachable from outside the cluster (network policies), so the cards declare no authentication. Finished tasks are kept in a small bounded store, so large capture analyses do not pile up in memory.
- **Switch:** `A2A_AGENTS` on the orchestrator (default `vehicle,signals`) lists the agents called over A2A. Empty it, or drop a name, and that agent is called over HTTP again with no other change. Each trace entry records its `protocol`, and the UI timeline marks A2A calls.
- **Not covered:** streaming, push notifications and authentication (not needed for short synchronous calls inside the cluster); the other agents (`canfilter`, forum, symptoms, validator, formatter, workshops, scenario) still use HTTP. Health probes stay plain HTTP.

## Sample frames for every car (generated from its own DBC)

`POST /api/v1/vehicles/sample` (UI: **Generate sample frames** under Recorded data) writes a synthetic candump for the selected car. The car's DBC supplies the **real** message ids, byte layouts, scaling and offsets; the generator finds the speed, engine rpm, wheel-speed, coolant and battery signals by name, drives them with a scripted drive (idle, accelerate to 50 km/h, cruise), injects one fault, and appends standard OBD-II mode-03 fault-code frames. A scenario is offered for a car only when its DBC has the signals it needs, so the list differs per car (313 of the 372 catalog cars get fault scenarios; Ford and a few others get none because their signals are not recognisable).

Scenarios: `healthy`, `wheel_sensor_fault`, `ecu_dropout`, `overheating`, `low_voltage`, `rpm_signal_loss`, `unstable_idle`. Every run returns a `report` saying what is real (ids, layouts, scales, fault-code frames, VW ESP_21 CRC) and what is invented (all values, send intervals, counters/checksums without a published rule, the exact model/year). Never replay these frames onto a real vehicle bus.

**Describe a situation instead** (`POST /api/v1/vehicles/describe`, the `scenario` agent): "front-left wheel sensor fails while braking at 80 km/h on a Honda". The sentence is turned into a *plan*, not into frames: events on signal roles (`zero`, `stuck`, `offset`, `scale`, `ramp_to`, `oscillate`, `noise`, `intermittent_zero`, `dropout`) plus a drive profile. An LLM writes the plan when one is configured, otherwise (or if it fails) a keyword parser does; either way the plan is validated against fixed ranges and against the signals the car's DBC really has, and the deterministic generator produces the frames. Unsupported parts are skipped and reported, trouble codes are only ever ones the user wrote or ones derived from the planted fault (and labelled so), and the report lists which findings the signal rules then observe in the generated data.

Because the fault is planted, the signals agent can be scored against ground truth: `make eval-signals` generates every scenario for every DBC in the catalog and writes `evaluation/signals_eval.json` (currently 124 of 125 planted faults found, no findings on the 32 healthy runs; the miss is a single-message DBC that the agent's map-trust gate refuses to decode).

## Run locally (tests need no network)
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
make test
make run-diag-mock      # no LLM/search keys: rule-based stand-ins + tests/fixtures_search.json; demo UI at http://127.0.0.1:8200/demo
# real: export LLM_MODE=groq GROQ_API_KEY LLM_MODEL SEARCH_PROVIDER=searxng SEARXNG_URL=...   then: make run-diag
```
Forum domains are in [candiag/forum/forums.yaml](candiag/forum/forums.yaml) — starting defaults, verify them for your cars.

## Public web front (UI + API gateway)

```
browser ──► ingress (AKS application routing, public IP) ──┬─ /     ► web-ui      (static page)
                                                            └─ /api  ► api-gateway ──► diag-orchestrator ──► agents
```
Terraform enables the ingress (`enable_web_app_routing`, default true); `deploy/k8s/web.yaml` holds the two workloads and their ingresses. NetworkPolicies let only the ingress controller reach the UI and gateway, and only the gateway reach the orchestrator. After `make deploy`, the public address is `kubectl get svc -n app-routing-system` (EXTERNAL-IP of the controller service); open `http://<ip>/`. It is **HTTP only**: add a domain and a certificate before sharing it. `PUBLIC_API_KEY=generate deploy/create_secrets.sh` requires a key on the diagnosis routes (the UI has an API key field); without it anyone who finds the IP can run diagnoses and spend LLM tokens. Locally, `make run-diag-mock` also starts the UI on :8209 and the gateway on :8208.

## Deploy to AKS (nothing here runs automatically)
The Azure foundation (resource group, VNet, ACR, AKS) is in [../infra/](../infra/) and is applied once, separately. This folder deploys the agents onto it.
`deploy/k8s/diag.yaml` and `searxng.yaml` are generated by `make manifests`. Pods are non-root with a read-only filesystem and NetworkPolicies (enforced only if the cluster has a policy engine, see `aks_network_policy` in `infra/terraform`). Keep the orchestrator at **1 replica** (in-memory sessions).
```bash
az aks get-credentials -g rg-canlab-dev -n aks-canlab-dev
make image ACR=<acr_name> TAG=<tag>            # az acr build, no local Docker needed

export GROQ_API_KEY=gsk_... LLM_MODEL=<groq model id>   # Groq Cloud. Other OpenAI-compatible proxy: LLM_PROVIDER=litellm LITELLM_BASE_URL=... LITELLM_API_KEY=... LLM_MODEL=...
export SEARCH_PROVIDER=searxng API_KEY=generate  # or brave + BRAVE_API_KEY; API_KEY is optional
make secrets                                    # creates the namespaces + secrets; values never touch a file or command line
make deploy ACR=<acr_name> TAG=<tag>

kubectl -n diag-orchestrator port-forward svc/diag-orchestrator 8200:8080
curl -s -H "X-API-Key: $KEY" localhost:8200/v1/status    # readiness + a live LLM call per LLM agent
```
`/v1/status` reports `ok: true` only when every agent is ready and each LLM agent completed a real call with your key and model alias. An agent whose secret is missing or incomplete reports not-ready. If you use Brave Search, remove `searxng.yaml` from `deploy/k8s/kustomization.yaml`.
LiteLLM reachability: the agents may connect to any address on TCP 443 or 4000. If your LiteLLM listens elsewhere or runs inside the cluster, adjust the egress rules in `deploy/gen_manifests.py`.

## Limits
- A raw frame does not contain "P0133"; codes only exist in diagnostic **responses**. If the capture has none, the flow goes to the symptoms questions.
- ISO-TP: normal/fixed addressing only. Automatic ECU-id discovery needs timestamps and a tester request within 0.5 s before the answer. UDS 3-byte DTCs are shown in SAE format; VAG 5-digit codes are not translated. DTC byte-count handling tolerates a missing count byte heuristically.
- Forum content is untrusted and may be wrong; the validator guarantees grounding (citations, hosts, codes, unsafe-advice patterns), not correctness. Safety-critical items are flagged.
- Search provider APIs (SearXNG JSON, Brave) are implemented from their documented shapes and tested against mocks only — not against live services.
- Unit tests cover the real LLM/search client code against local fake servers over HTTP, but never a real model: quality and your actual LiteLLM/SearXNG behaviour are untested. Search runs through snippets only (threads are not fetched).
