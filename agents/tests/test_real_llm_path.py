"""Runs the whole flow with LLM_MODE=litellm and SEARCH_PROVIDER=searxng against local fake servers over real HTTP.

This exercises the same client code that talks to a real LiteLLM proxy and a real SearXNG, apart from the model's quality.
"""
import pytest
from fastapi.testclient import TestClient

from fake_services import FakeServices
from helpers import DiagRouter
from candiag.diag_orchestrator.app import app as orch
from candiag.forum_a.app import app as forum_a
from candiag.forum_b.app import app as forum_b
from candiag.symptoms import app as symptoms_mod
from candiag.validator import app as validator_mod

CAR = {'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2025, 'engine': '2.0 TDI'}
F_P0133 = '(1.0) can0 7E8#0643010133' + '0000'
F_P2002 = '(1.0) can0 7E8#0643012002' + '0000'            # has results on brand AND general forums in the fixtures
NOISE = '(0.5) can0 123#1122334455667788'


@pytest.fixture
def stack(monkeypatch):
    fake = FakeServices()
    monkeypatch.setenv('SEARCH_PROVIDER', 'searxng')
    monkeypatch.setenv('SEARXNG_URL', fake.base)
    for name, llm in (('forum_a', forum_a.state.llm), ('forum_b', forum_b.state.llm), ('symptoms', symptoms_mod.llm), ('validator', validator_mod.llm)):
        monkeypatch.setattr(llm, 'mode', 'litellm')
        monkeypatch.setattr(llm, 'base_url', fake.base + '/v1')
        monkeypatch.setattr(llm, 'api_key', 'sk-test')
        monkeypatch.setattr(llm, 'model', 'test-model')
        monkeypatch.setattr(llm, 'max_retries', 2)
        monkeypatch.setattr(llm, 'timeout', 10)
    monkeypatch.setattr('candiag.common.llm.time.sleep', lambda s: None)
    for a in ('canfilter', 'forum-a', 'forum-b', 'symptoms', 'validator', 'formatter'):
        monkeypatch.setenv(f'{a.upper().replace("-", "_")}_URL', f'http://{a}.test')
    router = DiagRouter()
    orch.state.transport, orch.state.flow = router, None
    yield fake, TestClient(orch)
    orch.state.transport = orch.state.flow = None
    fake.close()


def diag(client, frames):
    return client.post('/v1/diagnose', json={'car': CAR, 'frames': frames})


def test_full_flow_uses_litellm_and_searxng_over_http(stack):
    fake, client = stack
    body = diag(client, [F_P0133]).json()
    assert body['status'] == 'complete'
    section = [s for s in body['page']['sections'] if s['type'] == 'diagnosis'][0]
    assert section['key'] == 'P0133' and section['solutions'] and section['sources'] and section['explanation']
    assert {r['auth'] for r in fake.llm_requests} == {'Bearer sk-test'} and {r['model'] for r in fake.llm_requests} == {'test-model'}
    assert all(r['has_response_format'] and r['temperature'] == 0 for r in fake.llm_requests)
    assert any('site:vwvortex.com' in q for q in fake.search_queries) and any('slow response' in q for q in fake.search_queries)
    assert len(fake.llm_requests) == 2                      # forum-a synthesis + validator relevance check (forum-b has no results for P0133)


def test_symptoms_branch_uses_llm_for_questions_and_queries(stack):
    fake, client = stack
    body = diag(client, [NOISE]).json()
    assert body['status'] == 'needs_input'
    qs = [s for s in body['page']['sections'] if s['type'] == 'questions'][0]['questions']
    assert [q['text'] for q in qs[:2]] == ['Question 1?', 'Question 2?']          # LLM-written, not the static set
    final = client.post(f"/v1/diagnose/{body['session_id']}/answers", json={'free_text': 'rough idle when cold'}).json()
    assert final['status'] == 'complete' and any('rough idle' in q for q in fake.search_queries)


def test_model_output_in_code_fences_and_a_garbage_reply_are_tolerated(stack):
    fake, client = stack
    fake.mode = 'garbage_once'
    assert diag(client, [F_P0133]).json()['status'] == 'complete'
    assert len(fake.llm_requests) == 3                      # the normal 2 calls plus exactly one retry after the non-JSON reply


def test_provider_without_response_format_support_is_handled(stack):
    fake, client = stack
    fake.mode = 'no_response_format'
    assert diag(client, [F_P0133]).json()['status'] == 'complete'
    assert any(not r['has_response_format'] for r in fake.llm_requests)


def test_bad_api_key_surfaces_as_502_with_the_reason(stack):
    fake, client = stack
    fake.mode = 'unauthorized'
    r = diag(client, [F_P2002])
    assert r.status_code == 502 and r.json()['detail']['agent'] == 'forum-a+forum-b'
    assert 'llm_unavailable' in r.json()['detail']['error']


def test_status_does_a_live_llm_call_per_llm_agent(stack):
    fake, client = stack
    body = client.get('/v1/status').json()
    assert body['ok'] is True
    for a in ('forum-a', 'forum-b', 'symptoms', 'validator'):
        assert body['agents'][a]['llm']['mode'] == 'litellm' and body['agents'][a]['llm']['ok'] and body['agents'][a]['llm']['model'] == 'test-model'
    fake.mode = 'unauthorized'
    body = client.get('/v1/status').json()
    assert body['ok'] is False and body['agents']['forum-a']['llm']['ok'] is False
