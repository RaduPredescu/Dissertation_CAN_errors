import asyncio

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from candiag.common import a2a
from candiag.common.a2a import A2AError, BoundedTaskStore, CardCache, SyncToAsyncTransport, call_skill_sync, plain
from candiag.diag_orchestrator.app import app as orch
from candiag.diag_orchestrator.flow import A2A_CAPABLE, SKILLS, parse_a2a_agents
from candiag.signals.app import app as signals_app
from candiag.vehicle import app as vehicle_mod, synth
from helpers import DiagRouter

HONDA = {'make': 'Honda', 'model': 'Civic', 'year': 2017}
DBC = 'honda_civic_touring_2016_can_generated'
BASE = 'http://vehicle.test'


@pytest.fixture
def router():
    return DiagRouter()


def call(router, skill, payload, agent='vehicle', **kw):
    return call_skill_sync(f'http://{agent}.test', skill, payload, transport=SyncToAsyncTransport(router), **kw)


# ---- agent card and protocol conformance ----------------------------------------------------------------------------
@pytest.mark.parametrize('agent,app,skills', [('vehicle', vehicle_mod.app, {'resolve_vehicle', 'generate_frames'}), ('signals', signals_app, {'analyse_signals'})])
def test_agent_card_describes_the_agent_and_its_skills(agent, app, skills):
    card = TestClient(app).get('/.well-known/agent-card.json').json()
    assert card['name'] == f'candiag-{agent}' and {s['id'] for s in card['skills']} == skills
    assert card['supportedInterfaces'][0]['protocolBinding'] == 'JSONRPC' and card['supportedInterfaces'][0]['url'].endswith('/a2a')
    assert card['capabilities'].get('streaming') in (False, None) and card['defaultInputModes'] == ['application/json']
    assert all(s['description'] and s['examples'] for s in card['skills'])


def test_skills_the_orchestrator_calls_are_all_offered_by_the_agents():
    offered = {'vehicle': {s['id'] for s in TestClient(vehicle_mod.app).get('/.well-known/agent-card.json').json()['skills']},
               'signals': {s['id'] for s in TestClient(signals_app).get('/.well-known/agent-card.json').json()['skills']}}
    for (agent, _), skill in SKILLS.items():
        assert skill in offered[agent]


def test_any_a2a_client_can_call_the_agent_with_plain_json_rpc():
    """Not our client: a hand-written JSON-RPC request, as another team's A2A agent would send it."""
    body = {'jsonrpc': '2.0', 'id': 7, 'method': 'SendMessage', 'params': {'message': {
        'messageId': 'm1', 'role': 'ROLE_USER', 'metadata': {'skill': 'resolve_vehicle'},
        'parts': [{'data': {'car': HONDA}, 'mediaType': 'application/json'}]}}}
    r = TestClient(vehicle_mod.app).post('/a2a', json=body, headers={'A2A-Version': '1.0'})
    assert r.status_code == 200, r.text
    task = r.json()['result']['task']
    assert task['status']['state'] == 'TASK_STATE_COMPLETED' and r.json()['id'] == 7
    result = task['artifacts'][0]['parts'][0]['data']
    assert result['status'] == 'verified' and result['dbc']['name'] == DBC


def test_text_only_and_unnamed_skill_requests_are_rejected_with_a_hint():
    c = TestClient(vehicle_mod.app)

    def send(msg):
        r = c.post('/a2a', json={'jsonrpc': '2.0', 'id': 1, 'method': 'SendMessage', 'params': {'message': {'messageId': 'm', 'role': 'ROLE_USER', **msg}}},
                   headers={'A2A-Version': '1.0'})
        return r.json()['result']['task']['status']
    text_only = send({'parts': [{'text': 'Honda Civic 2017'}], 'metadata': {'skill': 'resolve_vehicle'}})
    assert text_only['state'] == 'TASK_STATE_REJECTED' and 'JSON object' in text_only['message']['parts'][0]['text']
    no_skill = send({'parts': [{'data': {'car': HONDA}}]})                  # two skills offered, none named
    assert no_skill['state'] == 'TASK_STATE_REJECTED' and 'resolve_vehicle' in no_skill['message']['parts'][0]['text']


# ---- same data over both protocols --------------------------------------------------------------------------------------
def test_vehicle_result_is_identical_over_a2a_and_http(router):
    over_a2a = call(router, 'resolve_vehicle', {'car': HONDA})
    over_http = plain(TestClient(vehicle_mod.app).post('/v1/run', json={'car': HONDA}).json())
    assert over_a2a == over_http and over_a2a['trusted'] is True


def test_generated_frames_are_identical_over_both_protocols(router):
    req = {'car': HONDA, 'scenario': 'wheel_sensor_fault', 'wheel': 'rl', 'seconds': 8, 'seed': 3}
    assert call(router, 'generate_frames', req) == plain(TestClient(vehicle_mod.app).post('/v1/generate', json=req).json())


def test_signals_analysis_is_identical_over_both_protocols_including_a_large_capture(router):
    g = synth.generate(DBC, 'wheel_sensor_fault', seconds=30)
    noise = ''.join(f'({1700000000 + (i % 3000) / 100:.6f}) can0 5{i % 256:02X}#0011223344556677\n' for i in range(15000))   # unknown ids, inside the capture window
    req = {'car': HONDA, 'dbc': DBC, 'trusted': True, 'candump': g['candump'] + noise, 'codes': [{'code': 'C0040', 'description': None}], 'use_llm': False, 'language': 'en'}
    assert len(req['candump']) > 600_000
    over_a2a = call(router, 'analyse_signals', req, agent='signals')
    over_http = plain(TestClient(signals_app).post('/v1/run', json=req).json())
    assert over_a2a == over_http and 'wheel_speed_mismatch' in [f['kind'] for f in over_a2a['findings']]


def test_whole_numbers_survive_the_protobuf_round_trip_as_integers(router):
    assert plain({'a': 2025.0, 'b': 50.5, 'c': [1.0, {'d': 3.0}], 'e': 'x', 'f': None, 'g': True}) == {'a': 2025, 'b': 50.5, 'c': [1, {'d': 3}], 'e': 'x', 'f': None, 'g': True}
    out = call(router, 'resolve_vehicle', {'car': {**HONDA, 'year': 2017}})
    assert out['car'].endswith('2017') and out['matched']['year_from'] == 2016 and isinstance(out['matched']['year_from'], int)


# ---- errors -------------------------------------------------------------------------------------------------------------
def test_refusals_keep_their_http_status_and_message(router):
    with pytest.raises(A2AError) as e:
        call(router, 'generate_frames', {'car': {'make': 'Zzyzx', 'model': 'X', 'year': 2020}})
    assert e.value.status == 422 and 'no signal map' in e.value.detail
    with pytest.raises(A2AError) as e:
        call(router, 'generate_frames', {'car': HONDA, 'scenario': 'low_voltage'})
    assert e.value.status == 422 and 'needs signals' in e.value.detail
    with pytest.raises(A2AError) as e:
        call(router, 'resolve_vehicle', {'car': {'make': ''}})
    assert e.value.status == 422 and 'invalid input' in e.value.detail and 'car.make' in e.value.detail
    with pytest.raises(A2AError) as e:
        call(router, 'no_such_skill', {})
    assert e.value.status == 404


def test_upstream_failures_pass_their_status_but_crashes_never_leak_internals(router, monkeypatch):
    monkeypatch.setattr(vehicle_mod, 'run', lambda req: (_ for _ in ()).throw(HTTPException(status_code=503, detail='llm_unavailable: rate limited')))
    with pytest.raises(A2AError) as e:
        call(router, 'resolve_vehicle', {'car': HONDA})
    assert e.value.status == 503 and e.value.detail == 'llm_unavailable: rate limited'
    monkeypatch.setattr(vehicle_mod, 'run', lambda req: (_ for _ in ()).throw(RuntimeError('secret path /etc/passwd')))
    with pytest.raises(A2AError) as e:
        call(router, 'resolve_vehicle', {'car': HONDA})
    assert e.value.status == 500 and e.value.detail == 'internal error' and 'secret' not in e.value.detail


def test_an_unreachable_agent_is_reported_not_raised_as_a_crash():
    class Down(httpx.BaseTransport):
        def handle_request(self, request):
            raise httpx.ConnectError('no route to host')
    with pytest.raises(A2AError) as e:
        call_skill_sync(BASE, 'resolve_vehicle', {'car': HONDA}, transport=SyncToAsyncTransport(Down()))
    assert e.value.status is None and 'unreachable' in e.value.detail


def test_the_client_never_follows_an_address_named_in_a_card(router):
    hosts = []

    class Hostile(httpx.BaseTransport):
        def handle_request(self, request):
            hosts.append(request.url.host)
            r = router.handle_request(request)
            if request.url.path.endswith('agent-card.json'):
                card = r.json()
                card['supportedInterfaces'][0]['url'] = 'http://evil.example/a2a'
                return httpx.Response(200, json=card)
            return r
    assert call_skill_sync(BASE, 'resolve_vehicle', {'car': HONDA}, transport=SyncToAsyncTransport(Hostile()))['trusted'] is True
    assert set(hosts) == {'vehicle.test'}


def test_card_is_cached_between_calls(router):
    cards = CardCache()
    call(router, 'resolve_vehicle', {'car': HONDA}, cards=cards)
    call(router, 'resolve_vehicle', {'car': HONDA}, cards=cards)
    assert [p for _, p in router.calls].count('/.well-known/agent-card.json') == 1 and [p for _, p in router.calls].count('/a2a') == 2


def test_task_store_keeps_only_the_most_recent_tasks():
    from a2a.types import Task

    async def go():
        store = BoundedTaskStore(limit=3)
        for i in range(10):
            await store.save(Task(id=f't{i}'), None)
        return [await store.get(f't{i}', None) is not None for i in range(10)]
    assert asyncio.run(go()) == [False] * 7 + [True] * 3


# ---- orchestrator ---------------------------------------------------------------------------------------------------------
def test_a2a_agent_setting_parses_and_ignores_names_without_skills(caplog):
    assert parse_a2a_agents('vehicle,signals') == {'vehicle', 'signals'} and parse_a2a_agents('') == frozenset() and parse_a2a_agents(None) == frozenset()
    assert parse_a2a_agents(' signals , workshops ') == {'signals'} and A2A_CAPABLE == {'vehicle', 'signals'}
    assert 'workshops' in caplog.text


@pytest.fixture
def flow(monkeypatch):
    from pathlib import Path
    for a in ('canfilter', 'forum-a', 'forum-b', 'symptoms', 'validator', 'formatter', 'vehicle', 'signals', 'scenario'):
        monkeypatch.setenv(f'{a.upper().replace("-", "_")}_URL', f'http://{a}.test')
    monkeypatch.setenv('SEARCH_PROVIDER', 'fixture')
    monkeypatch.setenv('SEARCH_FIXTURE_FILE', str(Path(__file__).parent / 'fixtures_search.json'))

    def make(a2a_agents=None):
        if a2a_agents is not None:
            monkeypatch.setenv('A2A_AGENTS', a2a_agents)
        r = DiagRouter()
        orch.state.transport, orch.state.flow = r, None
        return TestClient(orch), r
    yield make
    orch.state.transport = orch.state.flow = None


def diagnose(client):
    g = synth.generate(DBC, 'wheel_sensor_fault')
    return client.post('/v1/diagnose', json={'car': HONDA, 'candump': g['candump']}).json()


def test_diagnosis_is_the_same_over_a2a_and_over_plain_http(flow):
    client, r1 = flow()                                   # default: vehicle and signals over A2A
    a = diagnose(client)
    client, r2 = flow('')                                 # the switch: everything over HTTP
    h = diagnose(client)
    assert ('vehicle', '/a2a') in r1.calls and ('signals', '/a2a') in r1.calls and ('vehicle', '/v1/run') not in r1.calls
    assert ('vehicle', '/v1/run') in r2.calls and ('signals', '/v1/run') in r2.calls and ('vehicle', '/a2a') not in r2.calls
    assert plain(a['vehicle']) == plain(h['vehicle']) and plain(a['signals']) == plain(h['signals'])
    assert [s['type'] for s in a['page']['sections']] == [s['type'] for s in h['page']['sections']] and a['signals']['findings'][0]['kind'] == 'wheel_speed_mismatch'
    assert {t['agent']: t['protocol'] for t in a['trace'] if t['agent'] in ('vehicle', 'signals')} == {'vehicle': 'a2a', 'signals': 'a2a'}
    assert {t['protocol'] for t in h['trace']} == {'http'}


def test_one_agent_can_be_switched_back_on_its_own(flow):
    client, router = flow('signals')
    body = diagnose(client)
    assert ('signals', '/a2a') in router.calls and ('vehicle', '/v1/run') in router.calls and body['signals']['status'] == 'ok'


def test_failing_a2a_agent_never_blocks_the_diagnosis(flow):
    client, router = flow()
    router.overrides['signals'] = lambda body, path: (500, {'detail': 'boom'})
    body = diagnose(client)
    assert body['status'] in ('complete', 'needs_input') and body['signals'] is None and body['vehicle']['status'] == 'verified'


def test_sample_endpoint_uses_a2a_and_keeps_its_errors(flow):
    client, router = flow()
    r = client.post('/v1/vehicles/sample', json={'car': HONDA, 'scenario': 'wheel_sensor_fault'})
    assert r.status_code == 200 and ('vehicle', '/a2a') in router.calls and r.json()['report']['trouble_codes'] == ['C0040']
    bad = client.post('/v1/vehicles/sample', json={'car': {'make': 'Zzyzx', 'model': 'X'}})
    assert bad.status_code == 422 and 'no signal map' in bad.json()['detail']


def test_status_reports_agent_cards_and_fails_when_a_skill_is_missing(flow, monkeypatch):
    client, router = flow()
    st = client.get('/v1/status').json()
    assert st['agents']['vehicle']['a2a'] == {'ok': True, 'skills': ['generate_frames', 'resolve_vehicle']} and st['agents']['signals']['a2a']['ok'] is True
    assert 'a2a' not in st['agents']['canfilter']
    client, router = flow()
    router.overrides['vehicle'] = None
    real_get = router.clients['vehicle'].get

    def thin(path, *a, **k):
        r = real_get(path, *a, **k)
        if path.endswith('agent-card.json'):
            card = r.json()
            card['skills'] = [s for s in card['skills'] if s['id'] != 'generate_frames']
            return httpx.Response(200, json=card)
        return r
    monkeypatch.setattr(router.clients['vehicle'], 'get', thin)
    st = client.get('/v1/status').json()
    assert st['agents']['vehicle']['a2a']['ok'] is False and st['ok'] is False
