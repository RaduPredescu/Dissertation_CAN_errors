import pytest
from fastapi.testclient import TestClient

from candiag.validator import app as validator_mod
from candiag.validator.app import app, unsafe_reason

CAR = {'make': 'Volkswagen', 'model': 'Tiguan'}
client = TestClient(app)


def src(i, url):
    return {'id': f'S{i}', 'title': f'T{i}', 'url': url, 'site': url.split('/')[2]}


def item(key='P0133', agent_sources=None, solutions=None, causes=None, found=True, explanation='The upstream sensor reads slowly.', sites=None, confidence='medium'):
    return {'topic_type': 'code', 'key': key, 'found': found, 'reason': None, 'explanation': explanation,
            'probable_causes': causes if causes is not None else [{'cause': 'Faulty lambda sensor', 'likelihood': 'high', 'source_ids': ['S1']}],
            'solutions': solutions if solutions is not None else [{'title': 'Replace the upstream lambda sensor', 'steps': ['Test heater'], 'source_ids': ['S1']}],
            'sources': agent_sources if agent_sources is not None else [src(1, 'https://vwvortex.com/a')], 'sites': sites or ['vwvortex.com', 'reddit.com'],
            'confidence': confidence, 'queries': []}


def post(results, codes=('P0133',), mode='codes'):
    r = client.post('/v1/run', json={'car': CAR, 'codes': [{'code': c} for c in codes], 'mode': mode, 'results': results})
    assert r.status_code == 200, r.text
    return r.json()


def test_unsafe_patterns_are_precise():
    for bad in ['Do an EGR delete', 'DPF delete kit', 'bypass the DPF', 'disable the airbag light', 'ignore the warning light', 'decat the exhaust']:
        assert unsafe_reason(bad), bad
    for good in ['Remove and clean the EGR valve', 'Replace the DPF differential pressure sensor', 'Check lambda sensor heater', 'Clear codes after repair']:
        assert unsafe_reason(good) is None, good


def test_passes_and_consolidates_two_agents_with_corroboration():
    a = {'agent': 'forum_a', 'items': [item()]}
    b = {'agent': 'forum_b', 'items': [item(agent_sources=[src(1, 'https://reddit.com/r/x')],
                                             solutions=[{'title': 'Replace upstream lambda sensor', 'steps': ['Check wiring'], 'source_ids': ['S1']}],
                                             causes=[{'cause': 'Faulty lambda sensor', 'likelihood': 'medium', 'source_ids': ['S1']}])]}
    out = post([a, b])
    it = out['items'][0]
    assert out['verdict'] == 'pass' and it['status'] == 'resolved'
    assert len(it['solutions']) == 1 and sorted(it['solutions'][0]['corroborated_by']) == ['forum_a', 'forum_b']
    assert it['solutions'][0]['steps'] == ['Test heater', 'Check wiring'] and it['solutions'][0]['source_ids'] == ['S1', 'S2']
    assert {s['url'] for s in it['sources']} == {'https://vwvortex.com/a', 'https://reddit.com/r/x'}


def test_drops_ungrounded_unsafe_and_invented_code_content():
    sols = [{'title': 'Replace sensor', 'steps': [], 'source_ids': ['S1']},
            {'title': 'Cited nowhere', 'steps': [], 'source_ids': ['S9']},
            {'title': 'Just do an EGR delete', 'steps': [], 'source_ids': ['S1']},
            {'title': 'Then fix P0420 as well', 'steps': [], 'source_ids': ['S1']}]
    out = post([{'agent': 'forum_a', 'items': [item(solutions=sols)]}])
    assert [s['title'] for s in out['items'][0]['solutions']] == ['Replace sensor']
    assert {i['code'] for i in out['issues']} >= {'ungrounded', 'unsafe_advice', 'invented_code'}
    assert out['verdict'] == 'pass_with_warnings'


def test_foreign_host_sources_are_ignored():
    it = item(agent_sources=[src(1, 'https://evil.example.net/x')])
    out = post([{'agent': 'forum_a', 'items': [it]}])
    assert out['verdict'] == 'fail' and out['items'][0]['status'] == 'unresolved'


def test_code_in_source_title_is_allowed():
    it = item(solutions=[{'title': 'Also see P0420 discussion', 'steps': [], 'source_ids': ['S1']}],
              agent_sources=[{**src(1, 'https://vwvortex.com/a'), 'title': 'P0420 and P0133 together'}])
    assert post([{'agent': 'forum_a', 'items': [it]}])['verdict'] == 'pass'


def test_partial_resolution_and_missing_agent_result():
    out = post([{'agent': 'forum_a', 'items': [item('P0133'), item('P0243', found=False, solutions=[], causes=[], explanation='')]}], codes=('P0133', 'P0243', 'U0100'))
    st = {i['key']: i['status'] for i in out['items']}
    assert st == {'P0133': 'resolved', 'P0243': 'unresolved', 'U0100': 'unresolved'} and out['verdict'] == 'pass_with_warnings'
    assert out['items'][2]['reason'] == 'no_agent_result'


def test_symptoms_mode_ignores_code_keys():
    it = item(key='symptoms')
    it['topic_type'] = 'symptoms'
    out = post([{'agent': 'symptoms', 'items': [it]}], codes=(), mode='symptoms')
    assert out['items'][0]['key'] == 'symptoms' and out['items'][0]['status'] == 'resolved'


def test_safety_critical_flag():
    sols = [{'title': 'Inspect brake pads and ABS sensor', 'steps': [], 'source_ids': ['S1']}, {'title': 'Clean MAF sensor', 'steps': [], 'source_ids': ['S1']}]
    out = post([{'agent': 'forum_a', 'items': [item(solutions=sols)]}])
    assert {s['title']: s['safety_critical'] for s in out['items'][0]['solutions']} == {'Inspect brake pads and ABS sensor': True, 'Clean MAF sensor': False}


class FakeJudge:
    is_mock = False
    def __init__(self, out): self.out = out
    def complete_json(self, *a, **k):
        if isinstance(self.out, Exception): raise self.out
        return self.out


def test_llm_judge_drops_bad_solution_and_mismatch(monkeypatch):
    monkeypatch.setenv('VALIDATOR_LLM_JUDGE', 'true')
    sols = [{'title': 'Replace the lambda sensor', 'steps': [], 'source_ids': ['S1']}, {'title': 'Change wiper blades', 'steps': [], 'source_ids': ['S1']}]
    monkeypatch.setattr(validator_mod, 'llm', FakeJudge({'explanation_matches_topic': True, 'bad_solutions': [{'index': 1, 'reason': 'irrelevant'}]}))
    out = post([{'agent': 'forum_a', 'items': [item(solutions=sols)]}])
    assert [s['title'] for s in out['items'][0]['solutions']] == ['Replace the lambda sensor']
    monkeypatch.setattr(validator_mod, 'llm', FakeJudge({'explanation_matches_topic': False, 'bad_solutions': []}))
    out = post([{'agent': 'forum_a', 'items': [item()]}])
    assert out['items'][0]['status'] == 'unresolved' and out['verdict'] == 'fail'


def test_llm_judge_outage_is_a_warning_not_a_failure(monkeypatch):
    from candiag.common.llm import LLMUnavailable
    monkeypatch.setenv('VALIDATOR_LLM_JUDGE', 'true')
    monkeypatch.setattr(validator_mod, 'llm', FakeJudge(LLMUnavailable('down')))
    out = post([{'agent': 'forum_a', 'items': [item()]}])
    assert out['items'][0]['status'] == 'resolved' and any(i['code'] == 'judge_unavailable' for i in out['issues'])
