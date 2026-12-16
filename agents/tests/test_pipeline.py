import json

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import load_bundle
from candiag.analyst.app import app as analyst_app
from candiag.decoder.app import app as decoder_app
from candiag.detector.app import app as detector_app
from candiag.orchestrator.app import app as orch_app
from candiag.solutions.app import app as solutions_app
from candiag.verifier.app import app as verifier_app

PID = 'vw_tiguan_ct_2025'
APPS = {'decoder': decoder_app, 'detector': detector_app, 'analyst': analyst_app, 'solutions': solutions_app,
        'verifier': verifier_app}


class Router(httpx.BaseTransport):
    """Routes http://<agent>.test/... to the in-process FastAPI app, with optional per-agent overrides."""
    def __init__(self, overrides=None):
        self.clients = {k: TestClient(a) for k, a in APPS.items()}
        self.overrides = overrides or {}
        self.calls = []

    def handle_request(self, request):
        agent = request.url.host.split('.')[0]
        self.calls.append(agent)
        if agent in self.overrides:
            out = self.overrides[agent](json.loads(request.content), len(self.calls))
            if out is not None:
                return httpx.Response(out[0], json=out[1])
        r = self.clients[agent].post(request.url.path, content=request.content,
                                     headers={'content-type': 'application/json'})
        return httpx.Response(r.status_code, content=r.content, headers={'content-type': 'application/json'})


@pytest.fixture
def orch(monkeypatch):
    for a in APPS:
        monkeypatch.setenv(f'{a.upper()}_URL', f'http://{a}.test')
    def make(overrides=None):
        router = Router(overrides)
        orch_app.state.transport = router
        return TestClient(orch_app), router
    yield make
    orch_app.state.transport = None


def test_healthy_short_circuits_llm_agents(orch):
    client, router = orch()
    r = client.post('/v1/diagnose', json={'profile_id': PID, 'telemetry': load_bundle('healthy')['telemetry']})
    assert r.status_code == 200
    body = r.json()
    assert body['mode'] == 'no_anomaly' and body['detection']['events'] == []
    assert router.calls == ['decoder', 'detector']


def test_compound_full_pipeline_verified(orch):
    client, _ = orch()
    b = load_bundle('compound')
    body = client.post('/v1/diagnose', json={'profile_id': PID, 'telemetry': b['telemetry'], 'frames': b['frames']}).json()
    assert body['mode'] == 'llm_verified' and body['verification']['passed'] is True
    assert {f['event_type'] for f in body['analysis']['findings']} == {'SYSTEM_VOLTAGE_LOW', 'ABS_ECU_TIMEOUT'}
    assert body['analysis']['correlations'][0]['primary_event'] == 'SYSTEM_VOLTAGE_LOW'
    assert body['verification']['citations_verified'] > 0
    assert [t['agent'] for t in body['trace']] == ['decoder', 'detector', 'analyst', 'solutions', 'verifier']
    assert client.get(f"/v1/reports/{body['report_id']}").json()['report_id'] == body['report_id']


def test_repair_loop_recovers_from_hallucinated_dtc(orch):
    state = {'n': 0}
    client, router = orch()
    real = router.clients['solutions']

    def solutions(body, _):
        state['n'] += 1
        resp = real.post('/v1/run', json=body).json()
        if state['n'] == 1:
            resp['actions'][0]['detail'] = 'Verifică codul P9999 din memoria de erori.'
        return 200, resp
    router.overrides['solutions'] = solutions
    b = load_bundle('dsg_overheat')
    body = client.post('/v1/diagnose', json={'profile_id': PID, 'telemetry': b['telemetry']}).json()
    assert body['attempts'] == 2 and body['mode'] == 'llm_verified'


def test_verifier_flags_fabricated_evidence(orch):
    client, router = orch()
    real = router.clients['analyst']

    def analyst(body, _):
        resp = real.post('/v1/run', json=body).json()
        resp['findings'][0]['probable_causes'][0]['evidence'][0]['value'] = 999
        return 200, resp
    router.overrides['analyst'] = analyst
    b = load_bundle('low_voltage')
    body = client.post('/v1/diagnose', json={'profile_id': PID, 'telemetry': b['telemetry']}).json()
    assert body['mode'] == 'llm_unverified' and body['attempts'] == 3
    assert any(i['code'] == 'bad_citation' for i in body['verification']['issues'])


def test_llm_outage_degrades_to_rules_only(orch):
    client, _ = orch({'analyst': lambda body, n: (503, {'detail': 'llm_unavailable: no key'})})
    b = load_bundle('egr_flow')
    body = client.post('/v1/diagnose', json={'profile_id': PID, 'telemetry': b['telemetry']}).json()
    assert body['mode'] == 'rules_only' and body['verification']['passed'] is None
    assert body['solutions']['actions']


def test_downstream_failure_is_reported(orch):
    client, _ = orch({'detector': lambda body, n: (500, {'detail': 'boom'})})
    r = client.post('/v1/diagnose', json={'profile_id': PID, 'telemetry': load_bundle('healthy')['telemetry']})
    assert r.status_code == 502 and r.json()['detail']['agent'] == 'detector'


def test_solutions_retrieval_is_grounded():
    from candiag.common.profile import load_profile
    from candiag.solutions.app import retrieve
    ev = [{'type': 'ABS_FR_SIGNAL_LOSS', 'label': 'Semnal ABS față dreapta absent', 'component': 'Senzor viteză roată', 'module': '03'}]
    ids = [c['id'] for c in retrieve(load_profile(PID), ev, {'findings': []})]
    assert 'rule:ABS_FR_SIGNAL_LOSS' in ids and any(i.startswith('kb:abs_wheel_speed') for i in ids)
