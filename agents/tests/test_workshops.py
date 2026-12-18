"""Workshops agent (hours evaluation, ranking, providers, safety) and its place in the flow: only when nothing was found."""
from datetime import datetime
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from helpers import DiagRouter
from candiag.diag_orchestrator.app import app as orch
from candiag.formatter.app import app as formatter
from candiag.workshops import app as ws_mod, providers
from candiag.workshops.hours import is_open

FIX = str(Path(__file__).parent / 'fixtures_workshops.json')
CAR = {'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2022}
MON_10 = '2026-12-14T10:00:00+02:00'
NOISE = '(0.5) can0 123#1122334455667788'
client = TestClient(ws_mod.app)


@pytest.fixture(autouse=True)
def fixture_provider(monkeypatch):
    monkeypatch.setenv('WORKSHOPS_PROVIDER', 'fixture')
    monkeypatch.setenv('WORKSHOPS_FIXTURE_FILE', FIX)
    ws_mod._cache.clear()


def run(**kw):
    r = client.post('/v1/run', json={'car': CAR, **kw})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize('value,when,expected', [
    ('Mo-Fr 08:00-18:00; Sa 09:00-13:00', datetime(2026, 12, 14, 10, 0), True),
    ('Mo-Fr 08:00-18:00; Sa 09:00-13:00', datetime(2026, 12, 14, 19, 0), False),
    ('Mo-Fr 08:00-18:00; Sa 09:00-13:00', datetime(2026, 12, 19, 12, 0), True),
    ('Mo-Fr 08:00-18:00; Sa 09:00-13:00', datetime(2026, 12, 20, 12, 0), False),
    ('Mo-Fr 08:00-12:00,13:00-17:00', datetime(2026, 12, 14, 12, 30), False),
    ('Mo-Fr 08:00-18:00; We off', datetime(2026, 12, 16, 10, 0), False),
    ('Fr 22:00-02:00', datetime(2026, 12, 18, 23, 0), True), ('Fr 22:00-02:00', datetime(2026, 12, 19, 1, 0), True), ('Fr 22:00-02:00', datetime(2026, 12, 19, 3, 0), False),
    ('24/7', datetime(2026, 12, 20, 3, 0), True), ('Mo-Fr 08:00-18:00; PH off', datetime(2026, 12, 14, 10, 0), True),
    ('sunrise-sunset', datetime(2026, 12, 14, 10, 0), None), ('Jan-Mar Mo 08:00-10:00', datetime(2026, 12, 14, 10, 0), None),
    ('Mo-Fr 8-18', datetime(2026, 12, 14, 10, 0), None), ('', datetime(2026, 12, 14, 10, 0), None), ('Mo-Fr 08:00-18:00 "by appointment"', datetime(2026, 12, 14, 10, 0), None)])
def test_opening_hours(value, when, expected):
    assert is_open(value, when) is expected


def test_ranking_open_first_then_brand_then_distance():
    out = run(location={'query': 'Cluj-Napoca'}, now=MON_10)
    names = [w['name'] for w in out['workshops']]
    assert out['status'] == 'ok' and out['location_label'] == 'Cluj-Napoca, Romania' and out['open_status_known'] is True
    assert names[:3] == ['Auto Service Volkswagen Nord', 'Atelier Central', 'Rapid Auto 24/7']     # all open Monday 10:00: brand match first, then distance
    assert 'Far Away Garage' not in names                                                          # outside the 15 km radius
    by = {w['name']: w for w in out['workshops']}
    assert by['Auto Service Volkswagen Nord']['serves_brand'] is True and by['Rapid Auto 24/7']['serves_brand'] is False
    assert by['Atelier Central']['open_now'] is True and by['Car workshop (unnamed)']['open_now'] is None
    closed = next(n for n in by if 'Weekend' in n)
    assert by[closed]['open_now'] is False and names.index(closed) > names.index('Rapid Auto 24/7')   # closed and unknown-hours places rank after open ones
    assert names.index('Rapid Auto 24/7') < names.index('Car workshop (unnamed)') < names.index(closed)   # open, then unknown hours, then closed


def test_without_client_time_open_status_is_unknown_not_guessed():
    out = run(location={'query': 'cluj-napoca'})
    assert out['open_status_known'] is False and all(w['open_now'] is None for w in out['workshops'])
    assert run(location={'query': 'cluj-napoca'}, now='not-a-time')['open_status_known'] is False


def test_coordinates_radius_and_limit():
    out = run(location={'lat': 46.7712, 'lon': 23.6236}, now=MON_10, radius_km=1, limit=2)
    assert out['status'] == 'ok' and out['location_label'] == 'your position' and len(out['workshops']) <= 2
    assert all(w['distance_km'] <= 1 for w in out['workshops'])
    assert run(location={'lat': 10, 'lon': 10})['status'] == 'none_found'


def test_missing_or_unknown_location():
    assert run()['status'] == 'no_location' and run(location={})['status'] == 'no_location'
    assert run(location={'query': 'nowhere'})['status'] == 'geocode_failed'
    for bad in ({'lat': 95, 'lon': 0}, {'lat': 1}, {'query': 'x' * 300}):
        assert client.post('/v1/run', json={'car': CAR, 'location': bad}).status_code == 422
    assert client.post('/v1/run', json={'car': CAR, 'location': {'query': 'a'}, 'radius_km': 500}).status_code == 422


def test_untrusted_osm_text_is_sanitised():
    by = {w['name']: w for w in run(location={'query': 'cluj-napoca'}, now=MON_10, radius_km=20)['workshops']}
    evil = next(w for n, w in by.items() if 'Weekend' in n)
    assert evil['website'] is None                       # javascript: URL dropped
    assert all(w['map_url'].startswith('https://www.openstreetmap.org/') for w in by.values())
    w = ws_mod.shape({'lat': 1, 'lon': 1, 'tags': {'name': 'A\x00\nB' + 'x' * 500, 'website': 'https://ok.example/a b'}}, ws_mod.Car(make='VW', model='x'), (1, 1), None)
    assert '\x00' not in w['name'] and len(w['name']) <= 100 and w['website'] is None


class FakeOSM(httpx.BaseTransport):
    def __init__(self, geocode=None, overpass=None, fail=None):
        self.geocode, self.overpass, self.fail, self.requests = geocode, overpass, fail, []

    def handle_request(self, request):
        self.requests.append(request)
        if self.fail:
            raise self.fail
        if 'nominatim' in request.url.host:
            return httpx.Response(200, json=self.geocode if self.geocode is not None else [])
        return httpx.Response(200, json={'elements': self.overpass or []})


@pytest.fixture
def osm(monkeypatch):
    monkeypatch.setenv('WORKSHOPS_PROVIDER', 'osm')
    monkeypatch.setenv('WORKSHOPS_CONTACT', 'student@example.org')
    monkeypatch.setattr(providers.time, 'sleep', lambda s: None)
    yield
    ws_mod.app.state.transport = None


def test_osm_provider_sends_identification_and_parses_overpass(osm):
    t = FakeOSM(geocode=[{'lat': '46.77', 'lon': '23.62', 'display_name': 'Cluj-Napoca, Cluj, Romania'}],
                overpass=[{'type': 'way', 'id': 7, 'center': {'lat': 46.78, 'lon': 23.61}, 'tags': {'name': 'Garage 7', 'opening_hours': 'Mo-Fr 08:00-18:00'}},
                          {'type': 'node', 'id': 8, 'lat': 46.76, 'lon': 23.63, 'tags': {'name': 'Garage 8'}}, {'type': 'relation', 'id': 9}])
    ws_mod.app.state.transport = t
    out = run(location={'query': 'Cluj'}, now=MON_10)
    assert out['status'] == 'ok' and out['source'] == 'osm' and {w['name'] for w in out['workshops']} == {'Garage 7', 'Garage 8'}
    assert all('student@example.org' in r.headers['user-agent'] for r in t.requests)
    over = next(r for r in t.requests if 'overpass' in r.url.host)
    assert b'shop' in over.content and b'around%3A15000' in over.content
    n = len(t.requests)
    run(location={'query': 'Cluj'}, now=MON_10)
    assert len(t.requests) == n                         # geocode and places are cached


def test_osm_requires_contact_and_degrades_on_errors(osm, monkeypatch):
    monkeypatch.delenv('WORKSHOPS_CONTACT')
    assert client.get('/readyz').status_code == 503
    out = run(location={'query': 'Cluj'})
    assert out['status'] == 'unavailable' and 'WORKSHOPS_CONTACT' in out['detail']
    monkeypatch.setenv('WORKSHOPS_CONTACT', 'a@b.c')
    for exc in (httpx.ConnectError('refused'), httpx.ReadTimeout('slow')):
        ws_mod._cache.clear()
        ws_mod.app.state.transport = FakeOSM(fail=exc)
        out = run(location={'query': 'Cluj'})
        assert out['status'] == 'unavailable' and out['workshops'] == []
    ws_mod._cache.clear()
    ws_mod.app.state.transport = FakeOSM(geocode=[])
    assert run(location={'query': 'zzzz'})['status'] == 'geocode_failed'


def fmt(workshops, kind='no_solution', lang='en'):
    r = TestClient(formatter).post('/v1/run', json={'kind': kind, 'car': CAR, 'language': lang, 'workshops': workshops})
    assert r.status_code == 200, r.text
    return r.json()


def test_formatter_renders_workshops_escaped_with_safe_links():
    w = run(location={'query': 'cluj-napoca'}, now=MON_10, radius_km=20)
    out = fmt(w)
    sec = next(s for s in out['page']['sections'] if s['type'] == 'workshops')
    assert sec['items'][0]['name'] == 'Auto Service Volkswagen Nord' and sec['items'][0]['brand_label'] == 'Works on Volkswagen'
    assert '<script>' not in out['html'] and '&lt;script&gt;' in out['html'] and 'javascript:' not in out['html']
    assert 'Open now' in out['html'] and 'Closed now' in out['html'] and 'Hours not verified' in out['html'] and 'OpenStreetMap' in out['html']
    assert 'Serviciu' not in fmt(w, lang='ro')['html'] and 'Deschis acum' in fmt(w, lang='ro')['html']


@pytest.mark.parametrize('status,text', [('no_location', 'Enter your location'), ('geocode_failed', 'could not find that place'), ('unavailable', 'unavailable'), ('none_found', 'No car workshops')])
def test_formatter_messages_for_every_status(status, text):
    out = fmt({'status': status, 'workshops': [], 'radius_km': 15})
    assert text in out['html'] and next(s for s in out['page']['sections'] if s['type'] == 'workshops')['items'] == []


@pytest.fixture
def flow(monkeypatch):
    monkeypatch.setenv('SEARCH_PROVIDER', 'fixture')
    monkeypatch.setenv('SEARCH_FIXTURE_FILE', str(Path(__file__).parent / 'fixtures_search.json'))
    for a in ('canfilter', 'forum-a', 'forum-b', 'symptoms', 'validator', 'formatter'):
        monkeypatch.setenv(f'{a.upper().replace("-", "_")}_URL', f'http://{a}.test')

    def make(overrides=None, workshops=True):
        if workshops:
            monkeypatch.setenv('WORKSHOPS_URL', 'http://workshops.test')
        else:
            monkeypatch.delenv('WORKSHOPS_URL', raising=False)
        router = DiagRouter(overrides)
        orch.state.transport, orch.state.flow = router, None
        return TestClient(orch), router
    yield make
    orch.state.transport = orch.state.flow = None


def final_after_nothing_found(c, **extra):
    sid = c.post('/v1/diagnose', json={'car': CAR, 'frames': [NOISE], **extra}).json()['session_id']
    return c.post(f'/v1/diagnose/{sid}/answers', json={'free_text': 'zzz nothing matches this'}).json()


def test_flow_delegates_to_workshops_only_when_nothing_is_found(flow):
    c, router = flow()
    first = c.post('/v1/diagnose', json={'car': CAR, 'frames': [NOISE], 'location': {'query': 'Cluj-Napoca'}, 'client_time': MON_10}).json()
    assert first['status'] == 'needs_input' and first['workshops'] is None and not any(a == 'workshops' for a, _ in router.calls)
    final = c.post(f"/v1/diagnose/{first['session_id']}/answers", json={'free_text': 'zzz nothing matches this'}).json()
    assert final['status'] == 'no_solution' and final['workshops']['status'] == 'ok'
    assert ('workshops', '/v1/run') in router.calls and final['workshops']['workshops'][0]['open_now'] is True
    sec = next(s for s in final['page']['sections'] if s['type'] == 'workshops')
    assert sec['location_label'] == 'Cluj-Napoca, Romania' and 'Auto Service Volkswagen Nord' in final['html']


def test_flow_does_not_call_workshops_when_the_symptoms_search_succeeds(flow):
    c, router = flow()
    sid = c.post('/v1/diagnose', json={'car': CAR, 'frames': [NOISE], 'location': {'query': 'Cluj-Napoca'}}).json()['session_id']
    final = c.post(f'/v1/diagnose/{sid}/answers', json={'free_text': 'rough idle on cold start'}).json()
    assert final['status'] == 'complete' and final['workshops'] is None and not any(a == 'workshops' for a, _ in router.calls)


def test_flow_without_location_tells_the_client_what_to_do(flow):
    c, _ = flow()
    final = final_after_nothing_found(c)
    assert final['workshops']['status'] == 'no_location' and 'Enter your location' in final['html']


def test_flow_survives_a_failing_or_missing_workshops_agent(flow):
    c, _ = flow({'workshops': lambda body, path: (500, {'detail': 'boom'})})
    final = final_after_nothing_found(c, location={'query': 'Cluj-Napoca'})
    assert final['status'] == 'no_solution' and final['workshops']['status'] == 'unavailable' and 'unavailable' in final['html']
    c, router = flow(workshops=False)
    final = final_after_nothing_found(c, location={'query': 'Cluj-Napoca'})
    assert final['status'] == 'no_solution' and final['workshops'] is None and 'workshops' not in str(final['page']['sections'])


def test_orchestrator_validates_location_and_time(flow):
    c, _ = flow()
    body = {'car': CAR, 'frames': [NOISE]}
    for bad in ({'location': {'lat': 999, 'lon': 0}}, {'location': {'query': 'x' * 500}}, {'client_time': 'yesterday'}, {'client_time': MON_10 + '; DROP'}):
        assert c.post('/v1/diagnose', json={**body, **bad}).status_code == 422, bad
    assert c.post('/v1/diagnose', json={**body, 'location': {'lat': 46.7, 'lon': 23.6}, 'client_time': MON_10}).status_code == 200


def test_manifests_add_the_workshops_agent_with_egress_but_no_secrets_mount_required():
    import yaml
    K8S = Path(__file__).resolve().parents[1] / 'deploy' / 'k8s'
    docs = [d for d in yaml.safe_load_all((K8S / 'diag.yaml').read_text()) if d]
    dep = next(d for d in docs if d['kind'] == 'Deployment' and d['metadata']['namespace'] == 'agent-workshops')
    c = dep['spec']['template']['spec']['containers'][0]
    assert {'name': 'AGENT_ROLE', 'value': 'workshops'} in c['env'] and c['envFrom'] == [{'secretRef': {'name': 'workshops', 'optional': True}}]
    np = next(d for d in docs if d['kind'] == 'NetworkPolicy' and d['metadata']['namespace'] == 'agent-workshops')
    assert any(e.get('to') == [{'ipBlock': {'cidr': '0.0.0.0/0'}}] for e in np['spec']['egress'])
    orch_dep = next(d for d in docs if d['kind'] == 'Deployment' and d['metadata']['namespace'] == 'diag-orchestrator')
    assert any(e['name'] == 'WORKSHOPS_URL' for e in orch_dep['spec']['template']['spec']['containers'][0]['env'])


def test_overpass_falls_back_to_next_mirror(osm):
    class Flaky(FakeOSM):
        def handle_request(self, request):
            self.requests.append(request)
            if 'nominatim' in request.url.host:
                return httpx.Response(200, json=[{'lat': '46.77', 'lon': '23.62', 'display_name': 'Cluj'}])
            if request.url.host == 'overpass-api.de':
                return httpx.Response(502)
            return httpx.Response(200, json={'elements': [{'type': 'node', 'id': 1, 'lat': 46.76, 'lon': 23.63, 'tags': {'name': 'Garage 1'}}]})
    t = Flaky()
    ws_mod.app.state.transport = t
    out = run(location={'query': 'Cluj'}, now=MON_10)
    assert out['status'] == 'ok' and [w['name'] for w in out['workshops']] == ['Garage 1']
    assert [r.url.host for r in t.requests if 'overpass' in r.url.host][:2] == ['overpass-api.de', 'overpass.private.coffee']
