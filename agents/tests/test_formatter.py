from fastapi.testclient import TestClient

from candiag.formatter.app import app

client = TestClient(app)
CAR = {'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2025}
CODE = {'code': 'P0133', 'system': 'powertrain', 'scope': 'generic', 'ecus': ['engine control module (typical)'],
        'services': ['obd_stored'], 'status': [], 'occurrences': 1}
RESOLVED = {'key': 'P0133', 'topic_type': 'code', 'status': 'resolved', 'reason': None, 'agents_consulted': ['forum_a', 'forum_b'],
            'explanation': 'Sensor reads slowly.', 'confidence': 'medium',
            'probable_causes': [{'cause': 'Bad sensor', 'likelihood': 'high', 'source_ids': ['S1'], 'corroborated_by': ['forum_a', 'forum_b']}],
            'solutions': [{'title': 'Replace sensor', 'steps': ['Test heater'], 'source_ids': ['S1'], 'corroborated_by': ['forum_a', 'forum_b'], 'safety_critical': True}],
            'sources': [{'id': 'S1', 'title': 'Thread', 'url': 'https://vwvortex.com/t', 'site': 'vwvortex.com'}]}
UNRESOLVED = {'key': 'P0243', 'topic_type': 'code', 'status': 'unresolved', 'reason': 'forum_a: no_results; forum_b: no_results',
              'agents_consulted': ['forum_a'], 'explanation': '', 'probable_causes': [], 'solutions': [], 'sources': [], 'confidence': 'low'}


def fmt(**kw):
    r = client.post('/v1/run', json={'car': CAR, **kw})
    assert r.status_code == 200, r.text
    return r.json()


def test_result_page_structure():
    out = fmt(kind='result', codes=[CODE], items=[RESOLVED], verdict='pass')
    page = out['page']
    assert out['schema_version'] == '1.0' and page['status']['level'] == 'ok' and page['vehicle'] == 'Volkswagen Tiguan 2025'
    assert [s['type'] for s in page['sections']] == ['detected_codes', 'diagnosis']
    diag = page['sections'][1]
    assert diag['solutions'][0]['corroborated_by'] == 2 and diag['solutions'][0]['safety_note']
    assert page['disclaimer'] and 'generated_at' in page


def test_partial_result_with_questions_is_action_needed():
    questions = [{'id': 'q1', 'text': 'When?', 'type': 'text', 'options': []}, {'id': 'q2', 'text': 'Which?', 'type': 'choice', 'options': ['a', 'b']}]
    out = fmt(kind='needs_input', codes=[CODE], items=[RESOLVED, UNRESOLVED], questions=questions, session_id='abc123', verdict='pass_with_warnings')
    types = [s['type'] for s in out['page']['sections']]
    assert out['page']['status']['level'] == 'action_needed' and types == ['detected_codes', 'diagnosis', 'unresolved', 'questions']
    q = out['page']['sections'][-1]
    assert q['submit']['path'] == '/v1/diagnose/abc123/answers' and '<select name="q2">' in out['html']
    assert out['page']['sections'][2]['items'][0]['reason'] == 'No relevant forum threads were found.'


def test_no_codes_no_solution_romanian():
    out = fmt(kind='no_solution', language='ro', items=[{**UNRESOLVED, 'key': 'symptoms', 'topic_type': 'symptoms'}])
    page = out['page']
    assert page['status']['level'] == 'warning' and page['title'] == 'Diagnoză vehicul'
    notes = page['sections'][-1]['items']
    assert any('Nu au fost găsite coduri' in n for n in notes)


def test_html_is_escaped_and_links_are_restricted():
    evil = {**RESOLVED, 'explanation': '<script>alert(1)</script>', 'solutions': [{**RESOLVED['solutions'][0], 'title': '"><img src=x onerror=alert(1)>'}],
            'sources': [{'id': 'S1', 'title': '<b>x</b>', 'url': 'javascript:alert(1)', 'site': 'a.com'},
                        {'id': 'S2', 'title': 'ok', 'url': 'https://a.com/?q="x"&y=1', 'site': 'a.com'}]}
    html = fmt(kind='result', items=[evil], verdict='pass')['html']
    assert '<script>' not in html and '<img' not in html and '<b>' not in html
    assert '&lt;script&gt;' in html and 'href="javascript' not in html
    assert 'href="https://a.com/?q=&quot;x&quot;&amp;y=1"' in html
    assert 'rel="noopener noreferrer nofollow"' in html


def test_bad_kind_rejected():
    assert client.post('/v1/run', json={'car': CAR, 'kind': 'weird'}).status_code == 422


def test_summary_evidence_and_agent_attribution():
    code = {**CODE, 'evidence': [{'ecu_id': '0x7E8', 't_s': 1.1, 'service': 'obd_stored', 'payload_hex': '43010133'}]}
    res = {**RESOLVED, 'solutions': [{**RESOLVED['solutions'][0], 'corroborated_by': ['forum_a', 'forum_b']}]}
    out = fmt(kind='needs_input', codes=[code], items=[res, UNRESOLVED], questions=[], session_id='s1', verdict='pass_with_warnings')
    assert out['page']['summary'] == {'codes': 1, 'resolved': 1, 'unresolved': 1}
    assert out['page']['sections'][0]['items'][0]['evidence'][0]['payload_hex'] == '43010133'
    assert out['page']['sections'][1]['solutions'][0]['found_by'] == ['forum_a', 'forum_b']
    assert '<details class="cd-evidence">' in out['html'] and '<code>43010133</code>' in out['html'] and '>forum-a<' in out['html']
