from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from candiag.symptoms import app as symptoms_mod
from candiag.symptoms.app import app

CAR = {'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2025, 'engine': '2.0 TDI'}
client = TestClient(app)


@pytest.fixture(autouse=True)
def fixture_search(monkeypatch):
    monkeypatch.setenv('SEARCH_PROVIDER', 'fixture')
    monkeypatch.setenv('SEARCH_FIXTURE_FILE', str(Path(__file__).parent / 'fixtures_search.json'))


def test_static_questions_in_mock_mode_and_language():
    en = client.post('/v1/questions', json={'car': CAR}).json()
    assert en['source'] == 'static' and 4 <= len(en['questions']) <= 6 and en['questions'][0]['id'] == 'q1'
    ro = client.post('/v1/questions', json={'car': CAR, 'language': 'ro'}).json()
    assert ro['questions'][0]['text'] != en['questions'][0]['text']


def test_llm_questions_are_normalized_and_fall_back(monkeypatch):
    class L:
        is_mock = False
        def __init__(self, out): self.out = out
        def complete_json(self, *a, **k):
            if isinstance(self.out, Exception): raise self.out
            return self.out
    monkeypatch.setattr(symptoms_mod, 'llm', L({'questions': [{'text': 'Q1?', 'type': 'choice', 'options': ['a', 'b']},
                                                              {'text': 'Q2?', 'type': 'bogus'}, {'text': ''}]}))
    out = client.post('/v1/questions', json={'car': CAR}).json()
    assert out['source'] == 'llm' and [q['type'] for q in out['questions']] == ['choice', 'text']
    from candiag.common.llm import LLMUnavailable
    monkeypatch.setattr(symptoms_mod, 'llm', L(LLMUnavailable('down')))
    assert client.post('/v1/questions', json={'car': CAR}).json()['source'] == 'static'


def test_run_finds_solution_from_answers():
    body = {'car': CAR, 'answers': [{'question': 'When?', 'answer': 'rough idle on cold start'}], 'language': 'en'}
    out = client.post('/v1/run', json=body).json()
    item = out['items'][0]
    assert item['topic_type'] == 'symptoms' and item['found'] and item['solutions'][0]['source_ids'] == ['S1']
    assert ':' not in ' '.join(item['queries']).replace('->', '')  # no search operators leaked


def test_run_not_found_and_validation():
    out = client.post('/v1/run', json={'car': CAR, 'free_text': 'completely unrelated gibberish zzz'}).json()
    assert out['items'][0]['found'] is False and out['items'][0]['reason'] == 'no_results'
    assert client.post('/v1/run', json={'car': CAR}).status_code == 422
    assert client.post('/v1/run', json={'car': CAR, 'answers': [{'question': 'q', 'answer': '   '}]}).status_code == 422
