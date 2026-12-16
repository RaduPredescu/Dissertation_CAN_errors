from fastapi.testclient import TestClient

from candiag.canfilter.app import app as canfilter
from candiag.canfilter.descriptions import DESCRIPTIONS
from candiag.canfilter.discover import discover_response_ids
from candiag.canfilter.parse import parse_frame
from candiag.forum import core
from candiag.forum_a.app import app as forum_a

CAR = {'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2025}
cf = TestClient(canfilter)


def post(lines):
    return cf.post('/v1/run', json={'car': CAR, 'candump': '\n'.join(lines)}).json()


def test_discovery_pairs_request_with_nearby_positive_response():
    out = post(['(1.000) can0 713#0319020800000000', '(1.020) can0 77D#075902FF501B0009'])
    assert out['stats']['discovered_response_ids'] == ['0x77D'] and [c['code'] for c in out['codes']] == ['C101B']


def test_discovery_needs_a_request_and_a_close_timestamp():
    noise = '(1.020) can0 77D#075902FF501B0009'                       # looks like an answer, but nobody asked
    assert post([noise])['codes'] == []
    late = post(['(1.000) can0 713#0319020800000000', '(2.000) can0 77D#075902FF501B0009'])  # 1 s later
    assert late['codes'] == []
    untimed = post(['713#0319020800000000', '77D#075902FF501B0009'])  # no timestamps
    assert untimed['codes'] == []


def test_discovery_ignores_wrong_service_and_flow_control():
    out = post(['(1.000) can0 713#0319020800000000', '(1.010) can0 77D#0362020000000000',    # not a 0x59 response
                '(1.020) can0 77E#3000000000000000'])                                       # flow control
    assert out['stats']['discovered_response_ids'] == []


def test_discovery_function_skips_known_ids_and_caps_results():
    frames = [parse_frame('(1.0) can0 7DF#0203000000000000')] + [parse_frame(f'(1.0{i:02d}) can0 {0x600 + i:X}#024300') for i in range(30)]
    found = discover_response_ids(frames, lambda f: False)
    assert len(found) == 16
    assert discover_response_ids([parse_frame('(1.0) can0 7DF#0203000000000000'), parse_frame('(1.01) can0 7E8#024300')], lambda f: f.can_id == 0x7E8) == set()


def test_descriptions_for_common_generic_codes_only():
    out = post(['(1.0) can0 7E8#0643020133C100'] )  # P0133 and U0100 in one response
    by = {c['code']: c['description'] for c in out['codes']}
    assert by['P0133'] == DESCRIPTIONS['P0133'] and 'slow response' in by['P0133'] and by['U0100'].startswith('Lost communication')
    assert all(c.startswith(('P0', 'P2', 'U0')) for c in DESCRIPTIONS)           # generic ranges only
    out = post(['(1.0) can0 7E8#0443011234'])                                   # P1234 is manufacturer-specific
    assert out['codes'][0]['description'] is None


def test_forum_results_are_cached_per_car_and_code(monkeypatch, tmp_path):
    import json
    calls = []
    fixture = tmp_path / 's.json'
    fixture.write_text(json.dumps([{'match': 'P0133', 'results': [{'title': 'P0133 sensor', 'url': 'https://vwvortex.com/x', 'snippet': 'Replace the sensor.'}]}]))
    monkeypatch.setenv('SEARCH_PROVIDER', 'fixture')
    monkeypatch.setenv('SEARCH_FIXTURE_FILE', str(fixture))
    real = core.search_topic
    monkeypatch.setattr(core, 'search_topic', lambda *a, **k: (calls.append(1), real(*a, **k))[1])
    c = TestClient(forum_a)
    body = {'car': CAR, 'codes': [{'code': 'P0133', 'description': DESCRIPTIONS['P0133']}]}
    r1 = c.post('/v1/run', json=body).json()
    r2 = c.post('/v1/run', json=body).json()
    assert len(calls) == 1 and r1['items'] == r2['items'] and r1['items'][0]['found']
    assert any('slow response' in q for q in r1['items'][0]['queries'])           # description used in a search query
    c.post('/v1/run', json={'car': {**CAR, 'model': 'Golf'}, 'codes': [{'code': 'P0133'}]})
    assert len(calls) == 2                                                        # different car -> new search
    monkeypatch.setenv('FORUM_CACHE_TTL_S', '0')
    core.CACHE.clear()
    c.post('/v1/run', json=body); c.post('/v1/run', json=body)
    assert len(calls) == 4                                                        # ttl 0 disables caching


def test_search_failures_are_not_cached(monkeypatch):
    from candiag.common.search import SearchError
    n = {'i': 0}

    def flaky(*a, **k):
        n['i'] += 1
        raise SearchError('down')
    monkeypatch.setattr(core, 'search_topic', flaky)
    monkeypatch.setenv('SEARCH_PROVIDER', 'fixture')
    monkeypatch.setenv('SEARCH_FIXTURE_FILE', __import__('pathlib').Path(__file__).with_name('fixtures_search.json').as_posix())
    c = TestClient(forum_a)
    for _ in range(2):
        c.post('/v1/run', json={'car': CAR, 'codes': [{'code': 'P0133'}]})
    assert n['i'] == 2
