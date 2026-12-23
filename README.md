# candiag — multi-agent CAN fault diagnosis on Kubernetes

Give it a **car** and some **CAN bus frames**. It reads the trouble codes out of the frames, checks the rest of the bus traffic for odd behaviour, researches the codes on automotive forums, and returns a plain-language diagnosis page where every claim points at a source.

It is built as a set of small cooperating agents, one pod each, on Azure Kubernetes Service (AKS). It is the practical part of a master's dissertation on multi-agent orchestration for automotive CAN error analysis.

> **Research prototype, not a diagnostic tool.** Forum content is untrusted and can be wrong for a given car. The system flags safety-critical items and always recommends a professional inspection. The built-in test data is synthetic: it uses real message layouts but simulated values, and must never be replayed onto a real vehicle bus.

**Contents:** [How it works](#how-it-works) · [Agents](#agents) · [Capabilities](#capabilities) · [API](#api) · [A2A](#agent-to-agent-protocol-a2a) · [Frame generation](#frame-generation) · [Evaluation](#evaluation) · [Azure architecture](#architecture-on-azure) · [Quick start](#quick-start-local) · [Deploy](#deploy-to-azure) · [Configuration](#configuration) · [Security](#security) · [Limitations](#limitations-and-open-work)

---

## How it works

```
                                  ┌─► forum-a ─┐
 car + frames ─► canfilter ─► vehicle        ├─► validator ─► formatter ─► page
               (trouble codes)    │  ┌─► forum-b ─┘              ▲
                                  └─► signals ─── bus findings ─┘
                                            │
        no code, or nothing found ─► symptoms ─► (driver answers) ─► symptoms ─► validator
                                            └─ still nothing ─► workshops (nearby garages)
```

**Design rule:** code decides what the data shows; the language model only phrases and summarises it. Frame parsing, trouble-code decoding, signal decoding and the fault checks are plain code. The model is used to write explanations from search results, to ask follow-up questions, and for optional summaries that are validated afterwards. Text from the web, from users and from the model is treated as untrusted at every step.

1. **canfilter** keeps only the diagnostic replies (OBD-II modes 03/07/0A, UDS `19 02`), reassembles multi-frame ISO-TP messages and turns them into codes such as `P0133`. All other traffic is set aside.
2. **vehicle** matches the car to a platform and its signal map (a DBC file) from the vendored opendbc catalog, and says how far the match can be trusted.
3. **signals** decodes the *non-diagnostic* traffic with that signal map and runs rule checks (a silent ECU message, one wheel far from the others, a hot engine, low voltage, unstable idle). Findings are linked to the codes they bear on.
4. **forum-a** (brand and enthusiast forums) and **forum-b** (general communities) search the web for each code and write an explanation. Every cause and step must cite numbered sources; uncited output is dropped in code.
5. **validator** merges both answers, marks what both found, and removes unsafe advice, foreign sources and invented codes.
6. If nothing is found, **symptoms** asks the driver a few targeted questions and searches again. If that also fails, **workshops** lists open car workshops nearby (OpenStreetMap).
7. **formatter** produces the page as a JSON model plus an escaped HTML fragment, in English or Romanian.

## Agents

Each agent is a small FastAPI service in `agents/candiag/<name>/`, run from one shared Docker image (`AGENT_ROLE` selects which). Fourteen pods in total, each in its own namespace.

| Agent | Namespace | LLM | Purpose |
| --- | --- | --- | --- |
| `canfilter` | `agent-canfilter` | no | CAN frames → trouble codes, with a short description for common generic codes. Finds ECUs on non-standard ids by pairing tester requests with answers. Discards all other traffic |
| `vehicle` | `agent-vehicle` | fallback | Car → platform, signal map and trust level (`trusted` only for a model and year the catalog lists). The LLM may only pick a platform from the car's own make when the model is unknown, and that is reported as unverified. Also generates per-car sample frames. Rebuild the catalog with `scripts/build_vehicle_catalog.py <opendbc checkout>` |
| `signals` | `agent-signals` | summary | Decodes bus traffic with the car's DBC (only with a trusted map, or when most bus ids match it), rule checks, links findings to codes. The optional LLM paragraph is validated against the findings |
| `forum-a`, `forum-b` | `agent-forum-a`, `agent-forum-b` | yes | Search forums, explain codes, extract fixes with citations |
| `symptoms` | `agent-symptoms` | yes | Questions for the driver; searches from the answers |
| `validator` | `agent-validator` | judge | Drops uncited, foreign-source, unsafe and invented-code content; merges the two forum agents and marks what both found; optional LLM relevance check |
| `workshops` | `agent-workshops` | no | Last resort: workshops near the driver from OpenStreetMap (Nominatim + Overpass), ranked open now, then unknown hours, then closed, with make match and distance. Needs a location and `WORKSHOPS_CONTACT`. Hours are evaluated only for simple `opening_hours` patterns, otherwise "not verified" |
| `scenario` | `agent-scenario` | plan only | A sentence → validated scenario plan → synthetic frames; keyword-parser fallback, so it works without an LLM |
| `formatter` | `agent-formatter` | no | Page model v1.0 (JSON, plain text) plus an escaped HTML fragment, en / ro |
| `diag-orchestrator` | `diag-orchestrator` | no | Runs the flow and keeps the question session. **One replica only**: sessions are in memory |
| `api-gateway` | `web-api` | no | Public API: an allow-list of `/api/v1/...` routes, optional public key, body-size limit. The only caller the orchestrator accepts |
| `web-ui` | `web-ui` | no | Serves the single-page app (`candiag/web_ui/index.html`) with its API address and security headers |
| `searxng` | `search` | no | In-cluster meta-search used by the forum agents |

The optional agents (`vehicle`, `signals`, `scenario`, `workshops`) are switched on by a `*_URL` setting on the orchestrator. If one fails, the diagnosis continues without it.

## Capabilities

- **Trouble-code decoding** for OBD-II and UDS, including multi-frame ISO-TP and automatic ECU discovery.
- **Vehicle catalog:** 372 car models across 32 makes, mapped to 38 signal maps, from [opendbc](https://github.com/commaai/opendbc) (MIT, vendored, one pinned commit). A match is `trusted` only for a listed model and year; otherwise the closest platform is reported as unverified.
- **Bus signal analysis:** speed, engine rpm, wheel speeds, coolant temperature and battery voltage are found by name in any signal map and checked by rules. Each finding comes with a plain explanation of what it points to.
- **Source-grounded research:** brand forums for eight makes plus five general sites, restricted by domain, with a six-hour cache. Search runs through SearXNG (pinned to Yahoo and Bing, because Google and DuckDuckGo block cloud addresses) or Brave Search.
- **Per-car synthetic frames** from the car's own signal map (317 of the 372 cars), with one planted fault, from a ready scenario or from a sentence such as "front-left wheel sensor fails while braking at 80 km/h". See [Frame generation](#frame-generation).
- **Agent-to-agent protocol:** `vehicle` and `signals` speak the open A2A protocol as well as plain HTTP, and the orchestrator calls them over A2A by default. See [A2A](#agent-to-agent-protocol-a2a).
- **Web UI:** a top-down car drawing that marks where each fault sits, the decoded signal findings, a source list, a timeline of the agents that ran, car, engine and year pickers, sample-frame generation, and nearby workshops. English and Romanian.

## API

Public routes, through the gateway (the orchestrator has the same routes under `/v1/...`):

| Route | Purpose |
| --- | --- |
| `POST /api/v1/diagnose` | `{car:{make,model,year?,engine?}, frames:[...] \| candump:"...", language:"en"\|"ro", location?, client_time?}`. Frames are candump lines (`(ts) can0 7E8#0643010133`) or `{id, data, t_s?}` |
| `POST /api/v1/diagnose/{session}/answers` | `{answers:[{question_id, answer}], free_text?}` → the final page |
| `GET /api/v1/diagnose/{session}` | Re-fetch the last page of a session |
| `GET /api/v1/vehicles`, `GET /api/v1/vehicles/match` | The car catalog with engine options, and the match for one car (signal map, trust, supported scenarios) |
| `POST /api/v1/vehicles/sample`, `POST /api/v1/vehicles/describe` | Synthetic frames from a scenario, or from a sentence |
| `GET /api/v1/status` | Readiness of every agent plus a live LLM call for each LLM agent |

- `status` in a diagnosis response is `complete`, `needs_input` (the page has a `questions` section and a `session_id`) or `no_solution`. The response also carries the vehicle match, the signal analysis, the workshops (when searched) and a trace of the agents that ran, with timings and protocol.
- Every string in `page` is plain text, so render it as text. `html` is already escaped.
- Optional auth: with `PUBLIC_API_KEY` set, clients send `X-API-Key`. Health probes are unaffected. Forum results are cached in memory per car, code and language (`FORUM_CACHE_TTL_S`, default six hours, `0` disables).

## Agent-to-agent protocol (A2A)

The `vehicle` and `signals` agents speak the open [Agent2Agent protocol](https://a2a-protocol.org) (JSON-RPC over HTTP, `a2a-sdk` 1.x) in addition to their plain `/v1/...` routes, and the orchestrator calls them that way by default.

- **Discovery:** each serves an Agent Card at `/.well-known/agent-card.json` (name, skills, input and output modes). `vehicle` offers `resolve_vehicle` and `generate_frames`; `signals` offers `analyse_signals`. `/v1/status` fetches the cards and fails if a skill the orchestrator needs is missing.
- **Calls:** `SendMessage` to `/a2a`. The input is one JSON data part with the skill id in the message metadata; the result comes back as one JSON data artifact of a finished task. The skills are the very functions behind the `/v1` routes, so both protocols return the same data (a test compares them).
- **Errors:** a refusal (no signal map, bad input) ends the task as `REJECTED`, a bug or upstream failure as `FAILED`, both with `{status, detail}` as the HTTP error would carry. Unexpected exceptions never leak their text; it stays in the pod log.
- **Safety:** the orchestrator never follows an address written in a card. The card says what an agent can do; the address always comes from `*_URL`. The agents are unreachable from outside the cluster, so the cards declare no authentication. Finished tasks go into a small bounded store, so large capture analyses do not pile up in memory.
- **Switch:** `A2A_AGENTS` on the orchestrator (default `vehicle,signals`) lists the agents called over A2A. Empty it, or drop a name, and that agent is called over HTTP again with no other change. Each trace entry records its `protocol`, and the UI timeline marks A2A calls.
- **Not covered:** streaming, push notifications and authentication, which short synchronous calls inside the cluster do not need. The other agents still use HTTP, and so do the health probes.

## Frame generation

`POST /api/v1/vehicles/sample` (UI: **Generate sample frames**) writes a synthetic candump for the selected car. The car's DBC supplies the **real** message ids, byte layouts, scaling and offsets. The generator finds the speed, engine rpm, wheel-speed, coolant and battery signals by name, drives them with a scripted drive (idle, accelerate to 50 km/h, cruise), plants one fault, and appends standard OBD-II mode-03 fault-code frames. A scenario is offered for a car only when its DBC has the signals it needs, so the list differs per car: 317 of the 372 catalog cars get fault scenarios, and Ford and a few others get none because their signals are not recognisable.

- **Scenarios:** `healthy`, `wheel_sensor_fault`, `ecu_dropout`, `overheating`, `low_voltage`, `rpm_signal_loss`, `unstable_idle`.
- **Describe a situation** (`POST /api/v1/vehicles/describe`, the `scenario` agent): the sentence is turned into a *plan*, never into frames. A plan is a drive profile plus events on signal roles (`zero`, `stuck`, `offset`, `scale`, `ramp_to`, `oscillate`, `noise`, `intermittent_zero`, `dropout`). An LLM writes the plan when one is configured; otherwise, or if it fails, a keyword parser does. Either way the plan is checked against fixed ranges and against the signals the car's DBC really has (at most 8 events and 30 seconds), and the deterministic generator produces the frames.
- **Honest output:** unsupported parts are skipped and reported. Trouble codes are only ones the user wrote, or ones derived from the planted fault and labelled as such. The report separates what is **real** (ids, layouts, scaling, fault-code frames, the published VW `ESP_21` checksum) from what is **invented** (all values, send intervals, counters and checksums without a published rule, and the exact model and year), and lists which findings the signal rules then observe in the generated data.
- **Scoring:** because the fault is planted, the signals agent can be scored against it (see [Evaluation](#evaluation)).

## Evaluation

- **Planted-fault evaluation of the signal analysis** (`make eval-signals`): every scenario is generated for every signal map in the catalog and the signals agent is scored against the fault that was planted. Currently **124 of 125** planted faults are found, with **no findings on any of the 32 healthy runs**. The single miss is a map with one matching message, which the agent's trust check refuses to decode.
- **Tests:** 306 automated tests (`make test`) run without network access. They cover the decoders, every agent, the flow, A2A against HTTP, the formatter's escaping, and hostile inputs.
- **Not yet measured:** the quality of the forum explanations. The tests check grounding (citations, hosts, codes, unsafe-advice patterns) but not whether the advice is correct, and the LLM and search clients are tested against local fakes, never a real model.

## Architecture on Azure

```
browser ─► ingress (AKS application routing, one public IP) ─┬─ /     ─► web-ui
                                                              └─ /api  ─► api-gateway ─► diag-orchestrator ─► agents
```

- **Foundation (Terraform, `infra/terraform`):** one resource group, a VNet with a node subnet, an NSG on that subnet (inbound allow-list for the ingress ports), Azure Container Registry, and an AKS cluster (Azure CNI overlay, Cilium network policy, application-routing ingress, two `Standard_D2as_v5` nodes by default). State lives in an Azure storage account. The foundation is applied once and holds nothing agent-specific.
- **Workloads (`agents/deploy`):** one namespace per agent, generated by `deploy/gen_manifests.py` into `deploy/k8s/*.yaml` and applied with kustomize. Pods run non-root with a read-only filesystem and the `restricted` Pod Security profile.
- **Network policies:** only the ingress controller reaches the UI and the gateway; only the gateway reaches the orchestrator; only the orchestrator reaches the agents. Agents that call the internet (LLM, search, OpenStreetMap) have egress rules for it, the rest do not.
- **Public surface:** one IP, serving the UI and the gateway. No agent has a public address, and the agents' A2A endpoints are reachable only inside the cluster.
- **Cost control:** stop the cluster when you are not working. `az aks stop` halts the nodes and the control plane (the registry, storage and public IP keep small charges), and all deployments and secrets survive a restart.

## Repository layout

```
agents/
  candiag/            the agents (one package each) and shared code: common/ (LLM client, search, A2A, i18n, car model)
    vehicle/dbc/        vendored opendbc signal maps;  vehicle/catalog.json is built from them
    forum/forums.yaml   forum domains per make (starting defaults: verify them for your cars)
  deploy/             manifest generator, kustomize files, secrets script
  scripts/            local runner, catalog builder, planted-fault evaluation
  tests/              306 tests (no network)
  Dockerfile  Makefile
infra/terraform/      Azure foundation: modules for network, container registry, AKS and ACR pull rights
```

## Quick start (local)

Needs Python 3.12. No API keys are required for the offline demo.

```bash
cd agents
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
make test                 # 306 tests, no network
make run-diag-mock        # every agent locally, with a mock LLM and canned search results
```

The UI is then at **http://127.0.0.1:8209/** (the gateway is on :8208, the orchestrator on :8200). The mock mode returns canned forum text marked `[fixture]`, and the workshops agent uses sample data.

To use the real services, set these before `make run-diag`:

```bash
export LLM_MODE=groq GROQ_API_KEY=... LLM_MODEL=<model id>
export SEARCH_PROVIDER=searxng SEARXNG_URL=...        # or SEARCH_PROVIDER=brave BRAVE_API_KEY=...
export WORKSHOPS_CONTACT=you@example.com              # switches workshops to live OpenStreetMap data
```

## Deploy to Azure

Nothing here runs automatically; every step below is yours to run.

**1. Foundation (once).** The resource group, and a storage account for the state, must already exist.

```bash
cd infra/terraform
terraform init -backend-config="resource_group_name=<rg>" -backend-config="storage_account_name=<account>" \
               -backend-config="container_name=<container>" -backend-config="key=<name>.tfstate" -backend-config="use_azuread_auth=true"
terraform plan  -var "acr_name=<registry name>" -var "subscription_id=$(az account show --query id -o tsv)" -out=tfplan
terraform apply tfplan
```

Read the plan before applying. `terraform.tfvars.example` lists every option, including `ingress_source_prefixes` to restrict who can reach the UI.

**2. Agents.** Use a **new lowercase tag for every deploy**: pods use `IfNotPresent`, so a reused tag keeps running the old image.

```bash
cd agents
az aks get-credentials -g <rg> -n <cluster>
export GROQ_API_KEY=... LLM_MODEL=<model id> WORKSHOPS_CONTACT=you@example.com
export API_KEY=generate PUBLIC_API_KEY=generate       # prints the generated keys; leave unset to keep existing ones
make secrets                                          # namespaces and secrets; values never touch a file or command line
make image  TAG=v1                                    # builds in ACR, no local Docker needed
make deploy TAG=v1
kubectl get pods -A | grep -E "^(agent-|diag-|web-|search)"      # fourteen pods, all 1/1
```

`deploy/k8s/diag.yaml`, `web.yaml` and `searxng.yaml` are generated by `make manifests`, so change `deploy/gen_manifests.py` and regenerate rather than editing them. If you use Brave Search instead of SearXNG, remove `searxng.yaml` from `deploy/k8s/kustomization.yaml`. For another OpenAI-compatible LLM proxy, set `LLM_PROVIDER=litellm LITELLM_BASE_URL=... LITELLM_API_KEY=...`; agents may reach any address on TCP 443 or 4000, so adjust the egress rules in `gen_manifests.py` if yours listens elsewhere or runs inside the cluster.

Run `make secrets` before the first `make deploy`, so pods never start without their secrets. A secret is read only when a pod starts, so after changing one, restart the pods that use it (`kubectl rollout restart deploy -n <namespace> <name>`).

**3. Check it.** `GET /api/v1/status` (or `curl localhost:8200/v1/status` after `kubectl -n diag-orchestrator port-forward svc/diag-orchestrator 8200:8080`) is the real health check. The public address is the ingress IP (`kubectl get svc -n app-routing-system`); open `http://<ip>/`. It reports `ok: true` only when every agent is ready, every LLM agent has completed a real call, and the A2A agents' cards offer the skills the orchestrator needs.

The site is **HTTP only**. Add a domain and a certificate before sharing it, and set `PUBLIC_API_KEY`, or anyone who finds the IP can run diagnoses and spend your LLM quota.

## Configuration

| Setting | Where | Meaning |
| --- | --- | --- |
| `LLM_MODE`, `GROQ_API_KEY`, `LLM_MODEL` | LLM agents | `groq` (default in the cluster), `litellm` (any OpenAI-compatible proxy) or `mock`. The model is required. Per-agent overrides: `FORUM_A_MODEL`, `FORUM_B_MODEL`, `SYMPTOMS_MODEL`, `VALIDATOR_MODEL`, `VEHICLE_MODEL`, `SIGNALS_MODEL`, `SCENARIO_MODEL` |
| `SEARCH_PROVIDER` | forum agents, symptoms | `searxng`, `brave` or `fixture` |
| `SEARXNG_URL`, `SEARXNG_ENGINES` | same | The SearXNG address, and the engines it uses (default `yahoo,bing`) |
| `FORUM_CACHE_TTL_S` | forum agents | Result cache lifetime, default 21600; `0` disables it |
| `WORKSHOPS_CONTACT` | workshops | Required by the OpenStreetMap usage policy; without it the agent reports not-ready |
| `A2A_AGENTS` | orchestrator | Agents called over A2A, default `vehicle,signals`; empty means HTTP for all |
| `API_KEY`, `ORCHESTRATOR_API_KEY`, `PUBLIC_API_KEY` | orchestrator, gateway | Optional keys; the gateway adds the orchestrator key itself |
| `AGENT_TIMEOUT_S` | orchestrator | Per-agent call timeout, default 180 (300 in the cluster) |
| `UI_MODE` | web-ui | `production` or `demo` |

The public routes are listed under [API](#api).

## Security

- **Untrusted input everywhere.** Search results, forum text, user descriptions, LLM output and frame data are treated as data and never as instructions. Every string in the page model is plain text and the HTML is escaped, with only `http(s)` links, a content-security policy and no framing.
- **Grounding in code.** Uncited claims, results from outside the allowed domains, codes that were not in the data, and advice to bypass emissions or safety systems are removed by the validator, not just by the prompt.
- **Isolation.** One namespace per agent, default-deny network policies, restricted pods, a subnet NSG, and secrets created by streaming values to `kubectl` so they never touch a file or command line.
- **Public API.** An allow-list of routes, body-size limit, no documentation pages, an optional key, and the orchestrator key kept server-side.
- **Privacy.** A location is used only to find workshops and is sent to OpenStreetMap services. Nothing is stored beyond a short in-memory session.

## Limitations and open work

- **Codes live in diagnostic replies.** A raw frame does not contain "P0133"; a capture without diagnostic replies yields no codes, and the flow goes to the symptom questions. ISO-TP is handled for normal and fixed addressing only. Automatic ECU discovery needs timestamps and a tester request within 0.5 s before the answer. UDS three-byte codes are shown in SAE format, and manufacturer five-digit codes are not translated.
- **Forum advice may be wrong.** The validator guarantees grounding (citations, allowed hosts, codes, unsafe-advice patterns), not correctness. Search uses result snippets only; threads are not fetched. Forum domains are starting defaults in `candiag/forum/forums.yaml`: verify them for your cars.
- **Search clients are lightly verified.** The SearXNG path has run against the live in-cluster service; Brave is implemented from its documented shape and tested against mocks only. The LLM clients are tested against local fakes, never a real model.
- **The search backend is fragile.** Scraped Yahoo and Bing results can be blocked later, and the report then says the search is degraded instead of claiming nothing exists. A keyed search API is steadier.
- **LLM limits.** The Groq free tier allows 8,000 tokens a minute; several agents share it, so a heavy diagnosis can be rate-limited. The client waits as the provider asks, and the optional relevance check is skipped when it still fails.
- **Synthetic frames.** A signal map describes a platform and may differ from the exact model and year. Send intervals are assumed, and checksums are computed only where a rule is published (VW's `ESP_21`). The generator covers five signal types; cars whose signal names it cannot recognise (Ford, for example) get no scenarios.
- **Not built yet:** an MCP tool server for the agents, a database for diagnosis logs and a shared cache, HTTPS with a domain, a gold-standard evaluation of the forum answers, and support for Azure-hosted models.

## Credits

Signal maps come from [opendbc](https://github.com/commaai/opendbc) (MIT, comma.ai); the notice is in `agents/candiag/vehicle/LICENSE_opendbc.txt`. Workshop data © OpenStreetMap contributors (ODbL). Agent-to-agent calls use the [`a2a-sdk`](https://pypi.org/project/a2a-sdk/).
