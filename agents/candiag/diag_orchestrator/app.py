"""Orchestrator API. Input: car model + CAN frames. Output: a page model (JSON) and an HTML fragment."""
from __future__ import annotations
import hmac
import os
import uuid
from pathlib import Path

from typing import Annotated

from fastapi import Depends, Header, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, model_validator

from ..common.car import Car
from ..common.location import Location
from ..common.service import create_app
from ..vehicle import synth
from ..vehicle.resolver import engine_options, lookup, vehicle_tree
from .flow import AGENTS, AgentError, DiagFlow, SessionClosed, SessionNotFound, UnknownQuestion, parse_a2a_agents

app = create_app('diag-orchestrator')
app.state.transport = None
app.state.flow = None


def require_api_key(x_api_key: str | None = Header(default=None)):
    """Optional shared-secret auth: enforced only when the API_KEY environment variable is set."""
    expected = os.environ.get('API_KEY')
    if not expected:
        return
    if not x_api_key or not hmac.compare_digest(x_api_key.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail='missing or invalid API key')


def agent_urls() -> dict[str, str]:
    urls = {a: os.environ.get(f'{a.upper().replace("-", "_")}_URL', f'http://{a}.agent-{a}.svc.cluster.local:8080') for a in AGENTS}
    for optional in ('vehicle', 'signals', 'scenario', 'workshops'):  # optional agents: signal-map lookup, bus-traffic interpretation, nearby workshops
        if os.environ.get(f'{optional.upper()}_URL'):
            urls[optional] = os.environ[f'{optional.upper()}_URL']
    return urls


def get_flow() -> DiagFlow:
    if app.state.flow is None:
        app.state.flow = DiagFlow(agent_urls(), transport=app.state.transport, timeout_s=float(os.environ.get('AGENT_TIMEOUT_S', '180')),
                                  a2a_agents=parse_a2a_agents(os.environ.get('A2A_AGENTS', 'vehicle,signals')))  # set A2A_AGENTS= (empty) to use plain HTTP
    return app.state.flow


class DiagnoseRequest(BaseModel):
    car: Car
    frames: list[str | dict] = Field(default_factory=list, max_length=20000)
    candump: str | None = Field(default=None, max_length=2_000_000)
    extra_response_ids: list[int] = Field(default_factory=list, max_length=32)
    language: str = Field(default='en', pattern=r'^[a-z]{2}$')
    location: Location | None = None      # used only to find workshops when no solution is found
    client_time: str | None = Field(default=None, pattern=r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?(Z|[+-]\d{2}:\d{2})?$')

    @model_validator(mode='after')
    def _has_input(self):
        if not self.frames and not (self.candump and self.candump.strip()):
            raise ValueError('provide frames or candump')
        return self


class AnswerIn(BaseModel):
    question_id: str = Field(max_length=20)
    answer: str = Field(max_length=600)


class AnswersRequest(BaseModel):
    answers: list[AnswerIn] = Field(default_factory=list, max_length=12)
    free_text: str | None = Field(default=None, max_length=2000)

    @model_validator(mode='after')
    def _has_content(self):
        if not any(a.answer.strip() for a in self.answers) and not (self.free_text and self.free_text.strip()):
            raise ValueError('provide at least one answer or free_text')
        return self


def _agent_http_error(exc: AgentError) -> HTTPException:
    if exc.agent in ('canfilter', 'vehicle') and exc.status in (413, 422):
        return HTTPException(status_code=exc.status, detail=exc.detail)
    return HTTPException(status_code=502, detail={'agent': exc.agent, 'status': exc.status, 'error': exc.detail})


@app.post('/v1/diagnose', dependencies=[Depends(require_api_key)])
def diagnose(req: DiagnoseRequest):
    try:
        return get_flow().diagnose(req.car.model_dump(), req.frames, req.candump, req.language, req.extra_response_ids,
                                  req.location.model_dump(exclude_none=True) if req.location else None, req.client_time)
    except AgentError as exc:
        raise _agent_http_error(exc)


@app.post('/v1/diagnose/{session_id}/answers', dependencies=[Depends(require_api_key)])
def answers(session_id: str, req: AnswersRequest):
    try:
        return get_flow().answer(session_id, [a.model_dump() for a in req.answers], req.free_text)
    except SessionNotFound:
        raise HTTPException(status_code=404, detail='unknown or expired session')
    except SessionClosed:
        raise HTTPException(status_code=409, detail='this session was already answered')
    except UnknownQuestion as exc:
        raise HTTPException(status_code=422, detail=f'unknown question id(s): {exc}')
    except AgentError as exc:
        raise _agent_http_error(exc)


@app.get('/v1/vehicles')
def vehicles():
    """Cars with a known signal map (opendbc catalog), for pickers. Public reference data; the client may still send any car."""
    return {'vehicles': vehicle_tree(), 'engines': engine_options()}


@app.get('/v1/vehicles/match')
def vehicle_match(car: Annotated[Car, Query()]):
    r = lookup(car)
    name = (r['dbc'] or {}).get('name')
    return {k: r[k] for k in ('status', 'platform', 'matched', 'candidates', 'notes')} | {
        'trusted': r['status'] == 'verified', 'dbc': name, 'scenarios': synth.supported_scenarios(name) if name else []}


class SampleRequest(BaseModel):
    car: Car
    scenario: str = Field(default='healthy', pattern=r'^[a-z_]{1,30}$')
    seconds: float = Field(default=10.0, ge=4, le=30)
    wheel: str = Field(default='fr', pattern='^(fl|fr|rl|rr)$')


@app.post('/v1/vehicles/sample', dependencies=[Depends(require_api_key)])
def vehicle_sample(req: SampleRequest):
    """Synthetic CAN frames for the chosen car (generated by the vehicle agent from the car's DBC)."""
    flow = get_flow()
    if 'vehicle' not in flow.urls:
        raise HTTPException(status_code=503, detail='the vehicle agent is not configured')
    try:
        return flow.invoke('vehicle', '/v1/generate', req.model_dump(), uuid.uuid4().hex[:12], [])
    except AgentError as exc:
        raise _agent_http_error(exc)


class DescribeRequest(BaseModel):
    car: Car
    text: str = Field(min_length=3, max_length=600)
    seed: int = Field(default=1, ge=0, le=10_000)


@app.post('/v1/vehicles/describe', dependencies=[Depends(require_api_key)])
def vehicle_describe(req: DescribeRequest):
    """Synthetic CAN frames for a described situation (planned by the scenario agent, generated from the car's DBC)."""
    flow = get_flow()
    if 'scenario' not in flow.urls:
        raise HTTPException(status_code=503, detail='the scenario agent is not configured')
    try:
        return flow._call('scenario', '/v1/run', req.model_dump(), uuid.uuid4().hex[:12], [])
    except AgentError as exc:
        if exc.agent == 'scenario' and exc.status == 422:
            raise HTTPException(status_code=422, detail=exc.detail)
        raise _agent_http_error(exc)


@app.get('/v1/status', dependencies=[Depends(require_api_key)])
def status():
    """Deep check: every agent's readiness, and a live LLM call for each LLM agent."""
    return get_flow().status()


@app.get('/v1/diagnose/{session_id}', dependencies=[Depends(require_api_key)])
def get_session(session_id: str):
    try:
        return get_flow().sessions.get(session_id)['last']
    except (SessionNotFound, KeyError):
        raise HTTPException(status_code=404, detail='unknown or expired session')


@app.get('/demo', response_class=HTMLResponse, include_in_schema=False)
def demo():
    """Local demo page (candiag/web_ui/index.html, demo mode). Disabled unless DEMO_UI=1."""
    page = Path(__file__).resolve().parents[1] / 'web_ui' / 'index.html'
    if os.environ.get('DEMO_UI') != '1' or not page.is_file():
        raise HTTPException(status_code=404, detail='demo disabled')
    return page.read_text(encoding='utf-8')


SIM_EXTRA_IDS = [0x77D]  # the simulator's ABS response id (outside the OBD-II 0x7E8-0x7EF window)
SIM_SCENARIO = __import__('re').compile(r'^[a-z_]{3,30}$')


def _sim_output() -> Path:
    default = Path(__file__).resolve().parents[3] / 'CAN_Simulator_VW_dashboard_v2' / 'output'
    return Path(os.environ.get('CAN_SIM_OUTPUT', default)) / 'observations'


@app.get('/demo/scenarios', include_in_schema=False)
def demo_scenarios():
    if os.environ.get('DEMO_UI') != '1':
        raise HTTPException(status_code=404, detail='demo disabled')
    return sorted(p.parent.name for p in _sim_output().glob('*/diag_candump.log'))


@app.get('/demo/scenarios/{name}', include_in_schema=False)
def demo_scenario(name: str):
    """Diagnostic session of a simulator scenario (a few background frames + everything from the tester connecting)."""
    log = _sim_output() / name / 'diag_candump.log'
    if os.environ.get('DEMO_UI') != '1' or not SIM_SCENARIO.match(name) or not log.is_file():
        raise HTTPException(status_code=404, detail='unknown scenario')
    lines = [ln for ln in log.read_text(encoding='utf-8').splitlines() if ln.startswith('(')]
    cut = next(i for i, ln in enumerate(lines) if float(ln[1:ln.index(')')]) >= 1700000050.9) if lines else 0
    tail = lines[max(0, cut - 10):]
    diag_ids = {'7DF', '713', '77D'} | {f'7E{i:X}' for i in range(16)}
    is_diag = lambda ln: ln.split(' ')[-1].split('#')[0].upper() in diag_ids
    background = [ln for ln in tail if not is_diag(ln)][:40]  # keep the page responsive; scenarios can carry 1000+ frames
    keep = {id(ln) for ln in background} | {id(ln) for ln in tail if is_diag(ln)}
    return {'name': name, 'car': {'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2025}, 'extra_response_ids': SIM_EXTRA_IDS,
            'frames': [ln for ln in tail if id(ln) in keep]}
