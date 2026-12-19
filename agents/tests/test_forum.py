import json
from pathlib import Path

from candiag.forum.core import forum_config
import httpx
import pytest
from fastapi.testclient import TestClient

from candiag.common import search as search_mod
from candiag.common.car import Car
from candiag.common.search import BraveProvider, FixtureProvider, SearchError, SearxngProvider, host_allowed, site_query
from candiag.forum import core
from candiag.forum_a.app import app as forum_a
from candiag.forum_b.app import app as forum_b

FIX = Path(__file__).parent / 'fixtures_search.json'
CAR = {'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2025, 'engine': '2.0 TDI'}


@pytest.fixture(autouse=True)
def fixture_search(monkeypatch):
    monkeypatch.setenv('SEARCH_PROVIDER', 'fixture')
    monkeypatch.setenv('SEARCH_FIXTURE_FILE', str(FIX))


def test_car_sanitizes_search_operators():
    c = Car(make='VW"', model='Tiguan (CT) site:evil.com OR x')
    assert ':' not in c.model and '"' not in c.make and '(' not in c.model
    assert c.make_key() == 'volkswagen'
    with pytest.raises(ValueError):
        Car(make='::', model='x')


def test_host_allowlist_and_site_query():
    assert host_allowed('https://forums.vwvortex.com/x', ['vwvortex.com'])
    assert not host_allowed('https://evilvwvortex.com/x', ['vwvortex.com'])
    assert not host_allowed('javascript:alert(1)', ['vwvortex.com'])
    assert site_query('q', ['a.com', 'b.org']) == 'q (site:a.com OR site:b.org)'


def test_searxng_and_brave_parsing_and_filtering():
    def sx(request):
        assert request.url.params['format'] == 'json' and 'site:vwvortex.com' in request.url.params['q']
        return httpx.Response(200, json={'results': [{'title': 't', 'url': 'https://vwvortex.com/a', 'content': 'c'},
                                                     {'title': 'x', 'url': 'https://other.com/b', 'content': 'd'}]})
    res = SearxngProvider('http://sx', transport=httpx.MockTransport(sx)).search('p0133', ['vwvortex.com'])
    assert [r['url'] for r in res] == ['https://vwvortex.com/a'] and res[0]['snippet'] == 'c'

    def br(request):
        assert request.headers['x-subscription-token'] == 'k'
        return httpx.Response(200, json={'web': {'results': [{'title': 't', 'url': 'https://reddit.com/r/x', 'description': 'd'}]}})
    res = BraveProvider('k', transport=httpx.MockTransport(br)).search('p0133', ['reddit.com'])
    assert res[0]['site'] == 'reddit.com' and res[0]['snippet'] == 'd'

    with pytest.raises(SearchError):
        SearxngProvider('http://sx', transport=httpx.MockTransport(lambda r: httpx.Response(500))).search('q', [])


def run(app, codes):
    return TestClient(app).post('/v1/run', json={'car': CAR, 'codes': [{'code': c} for c in codes]})


def test_forum_a_uses_brand_sites_and_drops_foreign_domains():
    body = run(forum_a, ['P0133']).json()
    item = body['items'][0]
    assert body['sites'] == ['vwvortex.com', 'tdiclub.com']
    assert item['found'] and {s['site'] for s in item['sources']} == {'vwvortex.com', 'tdiclub.com'}
    assert all('evil.example.net' not in s['url'] for s in item['sources'])
    assert all(sol['source_ids'] for sol in item['solutions'])


def test_forum_b_uses_general_sites():
    body = run(forum_b, ['P0243']).json()
    assert body['sites'] == forum_config()['general_forums'] and {'reddit.com', 'mechanics.stackexchange.com'} <= set(body['sites']) and body['items'][0]['found']
    assert run(forum_b, ['P0133']).json()['items'][0]['found'] is False  # P0133 fixtures are on brand forums only


def test_unknown_code_is_reported_not_found():
    item = run(forum_a, ['P0999']).json()['items'][0]
    assert item['found'] is False and item['reason'] == 'no_results'


def test_unknown_make_has_no_brand_forums():
    r = TestClient(forum_a).post('/v1/run', json={'car': {'make': 'Dacia', 'model': 'Duster'}, 'codes': [{'code': 'P0133'}]})
    assert r.json()['items'][0]['reason'] == 'no_forums_configured_for_make'


def test_invalid_codes_are_ignored_and_validation():
    assert run(forum_a, ['not-a-code']).json()['items'] == []
    assert TestClient(forum_a).post('/v1/run', json={'car': CAR, 'codes': []}).status_code == 422


def test_search_outage_is_reported(monkeypatch):
    monkeypatch.setenv('SEARCH_FIXTURE_FILE', '/nonexistent')
    assert run(forum_a, ['P0133']).status_code == 503
    monkeypatch.setattr(core, 'get_provider', lambda: type('P', (), {'search': lambda *a, **k: (_ for _ in ()).throw(SearchError('down'))})())
    assert run(forum_a, ['P0133']).status_code == 502


def test_synthesis_discards_uncited_and_hallucinated_sources():
    class FakeLLM:
        is_mock = False
        def complete_json(self, system, user, mock=None):
            return {'relevant': True, 'explanation': 'x', 'probable_causes': [{'cause': 'a', 'source_ids': ['S9']}],
                    'solutions': [{'title': 'good', 'steps': ['s'], 'source_ids': ['S1', 'S7']}, {'title': 'bad', 'steps': [], 'source_ids': []}],
                    'confidence': 'high'}
    results = [{'id': 'S1', 'site': 'a.com', 'title': 't', 'snippet': 's', 'url': 'https://a.com/1'}]
    syn = core.synthesize(FakeLLM(), Car(make='VW', model='Golf'), 'code P0133', results, 'en')
    assert [s['title'] for s in syn['solutions']] == ['good'] and syn['solutions'][0]['source_ids'] == ['S1']
    assert syn['probable_causes'] == []


def test_synthesis_not_relevant_when_no_cited_solution():
    class FakeLLM:
        is_mock = False
        def complete_json(self, system, user, mock=None):
            return {'relevant': True, 'explanation': 'made up', 'solutions': [{'title': 'x', 'steps': [], 'source_ids': []}]}
    syn = core.synthesize(FakeLLM(), Car(make='VW', model='Golf'), 't', [{'id': 'S1', 'site': 'a', 'title': 't', 'snippet': 's', 'url': 'u'}], 'en')
    assert syn['relevant'] is False and syn['explanation'] == ''
