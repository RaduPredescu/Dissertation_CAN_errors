from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from helpers import DiagRouter
from candiag.diag_orchestrator.app import app as orch

CAR = {'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2025, 'engine': '2.0 TDI'}
# engine ECU reports P0133 (stored) in one single frame; padding included
F_P0133 = '(1.0) can0 7E8#0643010133' + '0000'
# P0999: valid code but no forum has anything about it
F_P0999 = '(2.0) can0 7E8#0643010999' + '0000'
NOISE = '(0.5) can0 123#1122334455667788'


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv('SEARCH_PROVIDER', 'fixture')
    monkeypatch.setenv('SEARCH_FIXTURE_FILE', str(Path(__file__).parent / 'fixtures_search.json'))
    for a in ('canfilter', 'forum-a', 'forum-b', 'symptoms', 'validator', 'formatter'):
        monkeypatch.setenv(f'{a.upper().replace("-", "_")}_URL', f'http://{a}.test')


@pytest.fixture
def make():
    def _make(overrides=None):
        router = DiagRouter(overrides)
        orch.state.transport, orch.state.flow = router, None
        return TestClient(orch), router
    yield _make
    orch.state.transport = orch.state.flow = None


def diag(client, frames, **kw):
    return client.post('/v1/diagnose', json={'car': CAR, 'frames': frames, **kw})


def test_happy_path_code_found_by_forum_a(make):
    client, router = make()
    r = diag(client, [NOISE, F_P0133])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body['status'] == 'complete' and body['session_id'] is None
    types = [s['type'] for s in body['page']['sections']]
    assert types[:2] == ['detected_codes', 'diagnosis'] and body['page']['status']['level'] == 'ok'
    diag_section = body['page']['sections'][1]
    assert diag_section['key'] == 'P0133' and diag_section['solutions'] and diag_section['sources']
    assert all('evil.example.net' not in s['url'] for s in diag_section['sources'])
    assert '<div class="cd-report' in body['html']
    called = [a for a, _ in router.calls]
    assert called[0] == 'canfilter' and set(called[1:3]) == {'forum-a', 'forum-b'} and called[-2:] == ['validator', 'formatter']
    assert 'symptoms' not in called


def test_no_diagnostic_frames_goes_to_symptoms_then_solves(make):
    client, router = make()
    r = diag(client, [NOISE])
    body = r.json()
    assert body['status'] == 'needs_input' and body['session_id']
    questions = [s for s in body['page']['sections'] if s['type'] == 'questions'][0]['questions']
    assert len(questions) >= 4 and 'forum-a' not in [a for a, _ in router.calls]
    assert any('No trouble codes' in n for s in body['page']['sections'] if s['type'] == 'notes' for n in s['items'])

    sid = body['session_id']
    r2 = client.post(f'/v1/diagnose/{sid}/answers', json={'answers': [{'question_id': 'q3', 'answer': 'rough idle when cold'}]})
    assert r2.status_code == 200, r2.text
    final = r2.json()
    assert final['status'] == 'complete'
    assert [s for s in final['page']['sections'] if s['type'] == 'diagnosis'][0]['key'] == 'symptoms'
    assert client.get(f'/v1/diagnose/{sid}').json()['status'] == 'complete'
    assert client.post(f'/v1/diagnose/{sid}/answers', json={'free_text': 'again'}).status_code == 409


def test_partial_resolution_keeps_found_code_and_asks_about_the_rest(make):
    client, _ = make()
    body = diag(client, [F_P0133, F_P0999]).json()
    assert body['status'] == 'needs_input'
    types = [s['type'] for s in body['page']['sections']]
    assert 'diagnosis' in types and 'unresolved' in types and 'questions' in types
    assert [s for s in body['page']['sections'] if s['type'] == 'unresolved'][0]['items'][0]['key'] == 'P0999'
    final = client.post(f"/v1/diagnose/{body['session_id']}/answers", json={'free_text': 'rough idle on cold start'}).json()
    keys = [s['key'] for s in final['page']['sections'] if s['type'] == 'diagnosis']
    assert keys == ['P0133', 'symptoms'] and final['status'] == 'complete'


def test_symptoms_find_nothing_gives_no_solution(make):
    client, _ = make()
    sid = diag(client, [NOISE]).json()['session_id']
    final = client.post(f'/v1/diagnose/{sid}/answers', json={'free_text': 'zzz nothing matches this'}).json()
    assert final['status'] == 'no_solution' and final['page']['status']['level'] == 'warning'


def test_one_forum_agent_down_is_tolerated_both_down_is_error(make):
    client, _ = make({'forum-b': lambda b, p: (503, {'detail': 'search_unavailable'})})
    body = diag(client, [F_P0133]).json()
    assert body['status'] == 'complete'
    notes = [n for s in body['page']['sections'] if s['type'] == 'notes' for n in s['items']]
    assert any('forum-b did not respond' in n for n in notes)

    client, _ = make({'forum-a': lambda b, p: (503, {'detail': 'x'}), 'forum-b': lambda b, p: (503, {'detail': 'y'})})
    r = diag(client, [F_P0133])
    assert r.status_code == 502 and r.json()['detail']['agent'] == 'forum-a+forum-b'


def test_input_validation_and_error_mapping(make):
    client, _ = make()
    assert client.post('/v1/diagnose', json={'car': CAR}).status_code == 422
    assert client.post('/v1/diagnose', json={'car': {'make': 'VW'}, 'frames': [F_P0133]}).status_code == 422
    assert diag(client, ['not a can frame']).status_code == 422          # canfilter 422 is a client error
    sid = diag(client, [NOISE]).json()['session_id']
    assert client.post(f'/v1/diagnose/{sid}/answers', json={'answers': [{'question_id': 'zz', 'answer': 'x'}]}).status_code == 422
    assert client.post(f'/v1/diagnose/{sid}/answers', json={}).status_code == 422
    assert client.post('/v1/diagnose/deadbeef/answers', json={'free_text': 'x'}).status_code == 404
    client, _ = make({'canfilter': lambda b, p: (500, {'detail': 'boom'})})
    assert diag(client, [F_P0133]).status_code == 502


def test_symptoms_failure_keeps_session_for_retry(make):
    fail = {'on': True}

    def flaky(body, path):
        return (503, {'detail': 'search_unavailable'}) if fail['on'] and path == '/v1/run' else None
    client, _ = make({'symptoms': flaky})
    sid = diag(client, [NOISE]).json()['session_id']
    assert client.post(f'/v1/diagnose/{sid}/answers', json={'free_text': 'rough idle'}).status_code == 502
    fail['on'] = False
    assert client.post(f'/v1/diagnose/{sid}/answers', json={'free_text': 'rough idle'}).json()['status'] == 'complete'


def test_sessions_expire():
    from candiag.diag_orchestrator.flow import SessionNotFound, SessionStore
    store = SessionStore(ttl_s=-1)
    sid = store.create({'x': 1})
    with pytest.raises(SessionNotFound):
        store.get(sid)


F_P2002_P0299 = '(1.0) can0 7E8#06430220020299' + '00'


def test_unsafe_forum_advice_is_dropped_but_diagnosis_survives(make):
    client, _ = make()
    body = diag(client, [F_P2002_P0299]).json()
    assert body['status'] == 'complete'
    diags = {s['key']: s for s in body['page']['sections'] if s['type'] == 'diagnosis'}
    assert set(diags) == {'P2002', 'P0299'}
    titles = [x['title'] for x in diags['P2002']['solutions']]
    assert not any('delete' in t.lower() for t in titles) and titles
    notes = [n for s in body['page']['sections'] if s['type'] == 'notes' for n in s['items']]
    assert any('defeats emissions' in n for n in notes)
    assert body['page']['status']['level'] == 'warning'  # warnings were raised, so not a clean "ok"


def test_demo_page_is_gated_by_env(make, monkeypatch):
    client, _ = make()
    monkeypatch.delenv('DEMO_UI', raising=False)
    assert client.get('/demo').status_code == 404
    monkeypatch.setenv('DEMO_UI', '1')
    r = client.get('/demo')
    assert r.status_code == 200 and 'CAN fault diagnosis' in r.text


def _sim_frames(name):
    from conftest import OBS
    log = OBS / name / 'diag_candump.log'
    if not log.is_file():
        pytest.skip('simulator diagnostic logs not generated')
    return log.read_text().splitlines()


def test_simulator_scenarios_end_to_end(make):
    client, _ = make()
    # dsg_overheat: engine/transmission are standard OBD ids; P0218 has forum fixtures -> complete
    body = diag(client, _sim_frames('dsg_overheat')).json()
    assert body['status'] == 'complete'
    assert [s['key'] for s in body['page']['sections'] if s['type'] == 'diagnosis'] == ['P0218']
    # abs_fr_sensor: C101B is illustrative (no forum has it) and needs the extra response id -> questions
    body = diag(client, _sim_frames('abs_fr_sensor'), extra_response_ids=[0x77D]).json()
    assert body['status'] == 'needs_input'
    assert [c['code'] for s in body['page']['sections'] if s['type'] == 'detected_codes' for c in s['items']] == ['C101B']
    # compound: two codes, both resolved
    body = diag(client, _sim_frames('compound')).json()
    assert [s['key'] for s in body['page']['sections'] if s['type'] == 'diagnosis'] == ['P0562', 'U0121']


def test_demo_scenario_endpoint(make, monkeypatch):
    client, _ = make()
    monkeypatch.setenv('DEMO_UI', '1')
    names = client.get('/demo/scenarios').json()
    if not names:
        pytest.skip('simulator diagnostic logs not generated')
    d = client.get('/demo/scenarios/compound').json()
    assert d['extra_response_ids'] == [0x77D] and len(d['frames']) < 100 and any('7DF#' in f for f in d['frames'])
    assert client.get('/demo/scenarios/..%2Fetc').status_code == 404 and client.get('/demo/scenarios/nope').status_code == 404
    monkeypatch.delenv('DEMO_UI')
    assert client.get('/demo/scenarios').status_code == 404


def test_api_key_protects_v1_routes_when_configured(make, monkeypatch):
    client, _ = make()
    monkeypatch.setenv('API_KEY', 's3cret')
    body = {'car': CAR, 'frames': [NOISE]}
    assert client.post('/v1/diagnose', json=body).status_code == 401
    assert client.post('/v1/diagnose', json=body, headers={'X-API-Key': 'wrong'}).status_code == 401
    ok = client.post('/v1/diagnose', json=body, headers={'X-API-Key': 's3cret'})
    assert ok.status_code == 200
    sid = ok.json()['session_id']
    assert client.get(f'/v1/diagnose/{sid}').status_code == 401
    assert client.get(f'/v1/diagnose/{sid}', headers={'X-API-Key': 's3cret'}).status_code == 200
    assert client.post(f'/v1/diagnose/{sid}/answers', json={'free_text': 'x'}).status_code == 401
    assert client.get('/healthz').status_code == 200                                       # probes stay open
    from fastapi import HTTPException
    from candiag.diag_orchestrator.app import require_api_key
    with pytest.raises(HTTPException):
        require_api_key('wr\u00f6ng')                                                          # non-ASCII must give 401, not crash
    monkeypatch.delenv('API_KEY')
    assert client.post('/v1/diagnose', json=body).status_code == 200                      # off by default


def test_status_reports_agents_and_mock_llm(make):
    client, _ = make()
    body = client.get('/v1/status').json()
    assert body['ok'] is True and set(body['agents']) == {'canfilter', 'forum-a', 'forum-b', 'symptoms', 'validator', 'formatter'}
    assert body['agents']['forum-a']['llm']['mode'] == 'mock' and 'llm' not in body['agents']['canfilter']


def test_status_flags_unconfigured_llm_and_search(make, monkeypatch):
    client, _ = make()
    monkeypatch.setenv('LLM_MODE', 'litellm')                                  # real mode but no URL/key configured
    monkeypatch.delenv('LITELLM_BASE_URL', raising=False)
    monkeypatch.delenv('LITELLM_API_KEY', raising=False)
    from candiag.forum import core
    from candiag.symptoms import app as sym
    from candiag.validator import app as val
    from candiag.forum_a import app as fa
    for llm in (sym.llm, val.llm):
        monkeypatch.setattr(llm, 'mode', 'litellm')
        monkeypatch.setattr(llm, 'base_url', '')
        monkeypatch.setattr(llm, 'api_key', '')
    body = client.get('/v1/status').json()
    assert body['ok'] is False
    assert 'LITELLM_BASE_URL' in body['agents']['symptoms']['reason'] and body['agents']['validator']['ready'] is False
    assert body['agents']['canfilter']['ready'] and body['agents']['formatter']['ready']


def test_vehicle_agent_is_optional_and_never_blocks(make, monkeypatch):
    client, router = make()
    out = diag(client, [F_P0133, NOISE]).json()
    assert out['vehicle'] is None and not any(a == 'vehicle' for a, _ in router.calls)
    monkeypatch.setenv('VEHICLE_URL', 'http://vehicle.test')
    client, router = make()
    out = diag(client, [F_P0133, NOISE]).json()
    assert out['status'] == 'complete' and out['vehicle']['status'] == 'year_outside_listed_range'
    notes = next(s for s in out['page']['sections'] if s['type'] == 'notes')['items']
    assert any('NOT verified' in n and 'vw_mqbevo' in n for n in notes)
    client, router = make({'vehicle': lambda body, path: (500, {'detail': 'boom'})})
    out = diag(client, [F_P0133, NOISE])
    assert out.status_code == 200 and out.json()['vehicle'] is None


def test_verified_vehicle_note(make, monkeypatch):
    monkeypatch.setenv('VEHICLE_URL', 'http://vehicle.test')
    client, _ = make()
    out = client.post('/v1/diagnose', json={'car': {'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2022}, 'frames': [F_P0133, NOISE]}).json()
    assert out['vehicle']['status'] == 'verified'
    assert any('matches platform VOLKSWAGEN_TIGUAN_MK2' in n for s in out['page']['sections'] if s['type'] == 'notes' for n in s['items'])


def test_vehicle_picker_endpoints(make):
    client, _ = make()
    tree = client.get('/v1/vehicles').json()['vehicles']
    assert tree['Volkswagen']['Tiguan'] == [[2018, 2024]] and 'Škoda' in tree and len(tree) > 30
    assert all(' (' not in m for models in tree.values() for m in models)
    ok = client.get('/v1/vehicles/match', params={'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2022}).json()
    assert ok['trusted'] is True and ok['dbc'] == 'vw_mqb'
    new = client.get('/v1/vehicles/match', params={'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2025}).json()
    assert new['trusted'] is False and new['status'] == 'year_outside_listed_range' and new['candidates'][0]['dbc'] == 'vw_mqbevo'
    assert client.get('/v1/vehicles/match', params={'make': 'Dacia', 'model': 'Duster'}).json()['status'] == 'unsupported_make'
    assert client.get('/v1/vehicles/match', params={'make': '', 'model': 'x'}).status_code == 422
