import pytest
from fastapi.testclient import TestClient

from candiag.formatter.app import app as formatter
from candiag.signals import app as sig_mod
from candiag.signals.analysis import classify
from candiag.vehicle.resolver import load_db
from helpers import DiagRouter
from candiag.diag_orchestrator.app import app as orch

CAR = {'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2025}
client = TestClient(sig_mod.app)
DB = load_db('vw_mqb')[0]


def enc(name, values):
    m = DB.get_message_by_name(name)
    full = {sg.name: 0 for sg in m.signals} | values
    return m.frame_id, m.encode(full, strict=False, padding=False)


def make_frames(seconds=20, wheels=(50, 50, 50, 50), rpm=lambda t: 800, coolant=lambda t: 88, stop_esp_at=None, speed=50):
    out = []
    for k in range(int(seconds / 0.02)):
        t = k * 0.02
        if stop_esp_at is None or t < stop_esp_at:
            i, d = enc('ESP_19', {'ESP_VL_Radgeschw_02': wheels[0], 'ESP_VR_Radgeschw_02': wheels[1], 'ESP_HL_Radgeschw_02': wheels[2], 'ESP_HR_Radgeschw_02': wheels[3]})
            out.append((t, i, d))
        if k % 5 == 0:
            i, d = enc('Motor_12', {'MO_Drehzahl_01': rpm(t)})
            out.append((t + 0.001, i, d))
        if k % 50 == 0:
            i, d = enc('Motor_07', {'MO_Kuehlmittel_Temp': coolant(t)})
            out.append((t + 0.002, i, d))
        if k % 5 == 0 and (stop_esp_at is None or t < stop_esp_at):
            i, d = enc('ESP_21', {'ESP_v_Signal': speed})
            out.append((t + 0.003, i, d))
    return [f'({1700000000 + t:.6f}) can0 {i:03X}#{d.hex().upper()}' for t, i, d in sorted(out)]


def run(frames, codes=('P0133',), dbc='vw_mqb', trusted=True, **kw):
    r = client.post('/v1/run', json={'car': CAR, 'dbc': dbc, 'trusted': trusted, 'frames': frames, 'codes': [{'code': c} for c in codes], **kw})
    assert r.status_code == 200, r.text
    return r.json()


def kinds(out):
    return [f['kind'] for f in out['findings']]


def test_classify_roles_by_name():
    assert classify('ESP_VL_Radgeschw_02') == ('wheel', 'fl') and classify('ESP_HR_Radgeschw_02') == ('wheel', 'rr')
    assert classify('MO_Drehzahl_01')[0] == 'engine_rpm' and classify('MO_Kuehlmittel_Temp')[0] == 'coolant_temp'
    assert classify('MO_QBit_Drehzahl_01') == (None, None) and classify('ESP_v_Signal')[0] == 'vehicle_speed'
    assert classify('WHEEL_SPEED_FR') == ('wheel', 'fr') and classify('ENGINE_RPM')[0] == 'engine_rpm'


def test_healthy_traffic_has_no_findings_but_key_signals():
    out = run(make_frames())
    assert out['status'] == 'ok' and out['findings'] == []
    roles = {s['role']: s for s in out['signals'] if s['role']}
    assert roles['engine_rpm']['mean'] == pytest.approx(800, abs=1) and roles['coolant_temp']['max'] == pytest.approx(88, abs=1)


def test_single_bad_wheel_is_blamed_alone_and_linked_to_codes():
    out = run(make_frames(wheels=(50, 0, 50, 50)), codes=['C0035', 'P0133', 'U0100'])
    assert kinds(out) == ['wheel_speed_mismatch']
    f = out['findings'][0]
    assert f['params']['wheel'] == 'front-right' and f['params']['direction'] == 'lower'
    assert f['relates_to_codes'] == ['C0035', 'U0100'] and 'front-right' in f['text']


def test_silent_message_points_at_lost_communication_codes():
    out = run(make_frames(seconds=20, stop_esp_at=5), codes=['U0100', 'P0133'])
    silent = [f for f in out['findings'] if f['kind'] == 'message_silent']
    assert {f['params']['message'] for f in silent} == {'ESP_19', 'ESP_21'} and all(f['relates_to_codes'] == ['U0100'] for f in silent)
    assert silent[0]['params']['period_ms'] == 20 and silent[0]['params']['gap_s'] == pytest.approx(15, abs=0.5)


def test_hot_coolant_and_rpm_zero_while_moving():
    assert kinds(run(make_frames(coolant=lambda t: 115), codes=['P0128']))[0] == 'coolant_hot'
    assert 'rpm_zero_while_moving' in kinds(run(make_frames(rpm=lambda t: 0, speed=60), codes=['P0335']))


def test_unstable_idle_only_for_a_steady_idle_run_not_for_a_ramp():
    wobble = run(make_frames(rpm=lambda t: 800 + (250 if int(t * 10) % 2 else -250)), codes=['P0300'])
    assert 'idle_unstable' in kinds(wobble) and wobble['findings'][0]['relates_to_codes'] == ['P0300']
    ramp = run(make_frames(seconds=10, rpm=lambda t: 400 + 150 * t), codes=['P0300'])
    assert 'idle_unstable' not in kinds(ramp)


def test_no_decoder_no_frames_and_no_traffic():
    assert run(['(1.0) can0 7E8#0643010133'], dbc=None)['status'] == 'no_decoder'
    assert run([], dbc='vw_mqb')['status'] == 'no_frames'
    assert run(['(1.0) can0 7E8#0643010133'])['status'] == 'no_traffic'


def test_unverified_map_is_only_used_when_bus_ids_match_it():
    foreign = [f'({1700000000 + k * 0.01:.2f}) can0 {0x500 + k % 4:03X}#0011223344556677' for k in range(40)]
    assert run(foreign, trusted=False)['status'] == 'map_mismatch'
    assert run(make_frames(), trusted=False)['status'] == 'ok' and run(make_frames(), trusted=False)['map_trusted'] is False


def test_diagnostic_traffic_is_not_counted_as_bus_traffic():
    bus = make_frames(seconds=2)
    out = run(['(1.0) can0 7E8#0643010133', '(1.1) can0 7DF#02010C'] + bus)
    assert out['coverage']['frames_considered'] == len(bus) and out['coverage']['bus_ids'] == 4
    assert all(m['id'] not in ('0x7E8', '0x7DF') for m in out['messages'])


class FakeLLM:
    is_mock, model = False, 'fake'

    def __init__(self, reply):
        self.reply = reply

    def config_error(self):
        return None

    def complete_json(self, system, user, **kw):
        self.user = user
        return self.reply

    def check(self):
        return {'ok': True}


def test_llm_interpretation_is_validated_against_findings_and_codes(monkeypatch):
    fake = FakeLLM({'summary': 'The  front-right wheel reads zero.\n Likely the sensor.', 'links': [
        {'code': 'C0035', 'finding_ids': ['F1', 'F99'], 'text': 'Matches the dead wheel signal.'},
        {'code': 'P9999', 'finding_ids': ['F1'], 'text': 'invented code'},
        {'code': 'C0035', 'finding_ids': ['F42'], 'text': 'unknown finding only'}]})
    monkeypatch.setattr(sig_mod, 'llm', fake)
    out = run(make_frames(wheels=(50, 0, 50, 50)), codes=['C0035'])
    ip = out['interpretation']
    assert ip['summary'] == 'The front-right wheel reads zero. Likely the sensor.' and ip['source'] == 'llm'
    assert ip['links'] == [{'code': 'C0035', 'finding_ids': ['F1'], 'text': 'Matches the dead wheel signal.'}]
    assert 'ignore' not in fake.user.lower() and '"F1"' in fake.user


def test_llm_is_skipped_without_findings_codes_or_when_asked(monkeypatch):
    fake = FakeLLM({'summary': 'x', 'links': []})
    monkeypatch.setattr(sig_mod, 'llm', fake)
    assert run(make_frames())['interpretation'] is None                                       # no findings
    assert run(make_frames(wheels=(50, 0, 50, 50)), codes=[])['interpretation'] is None        # no codes
    assert run(make_frames(wheels=(50, 0, 50, 50)), use_llm=False)['interpretation'] is None
    monkeypatch.setattr(sig_mod.llm, 'complete_json', lambda *a, **k: (_ for _ in ()).throw(sig_mod.LLMUnavailable('down')))
    assert run(make_frames(wheels=(50, 0, 50, 50)))['findings'] and run(make_frames(wheels=(50, 0, 50, 50)))['interpretation'] is None


# ---- formatter and full flow ----
def fmt(signals, lang='en'):
    r = TestClient(formatter).post('/v1/run', json={'kind': 'result', 'car': CAR, 'language': lang, 'signals': signals})
    assert r.status_code == 200, r.text
    return r.json()


def test_formatter_renders_signals_section_escaped_and_localised():
    sig = {'status': 'ok', 'decoder': 'vw_mqb', 'map_trusted': False, 'coverage': {'frames_decoded': 90, 'frames_considered': 100},
           'findings': [{'id': 'F1', 'kind': 'coolant_hot', 'severity': 'warning', 'params': {'max': 115}, 'relates_to_codes': ['P0128', '<b>x</b>']}],
           'signals': [{'name': '<i>n</i>', 'role': 'coolant_temp', 'unit': '°C', 'min': 80, 'max': 115, 'mean': 90}],
           'interpretation': {'summary': '<script>alert(1)</script> hot', 'links': [{'code': 'P0128', 'text': 'bears on it', 'finding_ids': ['F1', 'F9']}]}}
    out = fmt(sig)
    sec = next(s for s in out['page']['sections'] if s['type'] == 'signals')
    assert sec['findings'][0]['text'] == 'Coolant temperature reaches 115 °C.' and sec['links'][0]['finding_ids'] == ['F1']
    assert '<script>' not in out['html'] and '&lt;script&gt;' in out['html'] and '<b>x</b>' not in out['html'] and 'not verified' in out['html']
    assert '90 of 100 bus frames' in out['html']
    assert 'Temperatura lichidului' in fmt(sig, 'ro')['html']


def test_formatter_mismatch_becomes_a_note_and_missing_signals_changes_nothing():
    out = fmt({'status': 'map_mismatch', 'findings': [], 'signals': []})
    assert not [s for s in out['page']['sections'] if s['type'] == 'signals'] and 'does not match the signal map' in out['html']
    assert not [s for s in fmt(None)['page']['sections'] if s['type'] == 'signals']


@pytest.fixture
def flow(monkeypatch):
    for a in ('canfilter', 'forum-a', 'forum-b', 'symptoms', 'validator', 'formatter', 'vehicle', 'signals'):
        monkeypatch.setenv(f'{a.upper().replace("-", "_")}_URL', f'http://{a}.test')
    monkeypatch.setenv('SEARCH_PROVIDER', 'fixture')
    from pathlib import Path
    monkeypatch.setenv('SEARCH_FIXTURE_FILE', str(Path(__file__).parent / 'fixtures_search.json'))

    def _make(overrides=None):
        router = DiagRouter(overrides)
        orch.state.transport, orch.state.flow = router, None
        return TestClient(orch), router
    yield _make
    orch.state.transport = orch.state.flow = None


def test_flow_adds_bus_observations_to_the_report(flow):
    client, router = flow()
    frames = make_frames(seconds=8, wheels=(50, 0, 50, 50)) + ['(9.0) can0 7E8#0643010133' + '0000']
    body = client.post('/v1/diagnose', json={'car': CAR, 'frames': frames}).json()
    assert body['signals']['status'] == 'ok' and 'wheel_speed_mismatch' in [f['kind'] for f in body['signals']['findings']]
    assert any(s['type'] == 'signals' for s in body['page']['sections']) and 'cd-siglist' in body['html']
    assert ('signals', '/a2a') in router.calls and ('signals', '/v1/run') not in router.calls      # vehicle and signals travel over A2A by default
    assert [a for a, _ in router.calls].index('vehicle') < [a for a, _ in router.calls].index('signals')


def test_flow_survives_a_failing_signals_agent_and_skips_it_without_a_signal_map(flow):
    client, router = flow({'signals': lambda body, path: (500, {'detail': 'boom'})})
    body = client.post('/v1/diagnose', json={'car': CAR, 'frames': make_frames(seconds=2) + ['(3.0) can0 7E8#0643010133' + '0000']}).json()
    assert body['status'] == 'complete' and body['signals'] is None and not any(s['type'] == 'signals' for s in body['page']['sections'])
    client, router = flow()
    unknown = {'make': 'Zzyzx', 'model': 'Nope', 'year': 2025}
    r = client.post('/v1/diagnose', json={'car': unknown, 'frames': ['(1.0) can0 7E8#0643010133' + '0000']})
    assert r.status_code == 200 and ('signals', '/v1/run') not in router.calls


def test_formatter_explains_findings_and_names_signals_in_plain_words():
    sig = {'status': 'ok', 'decoder': 'vw_mqb', 'map_trusted': True, 'coverage': {'frames_decoded': 9, 'frames_considered': 9},
           'findings': [{'id': 'F1', 'kind': 'wheel_speed_mismatch', 'severity': 'warning', 'params': {'wheel': 'front-right', 'pct': 100, 'direction': 'lower'}, 'relates_to_codes': []}],
           'signals': [{'name': 'ESP_VR_Radgeschw_02', 'role': 'wheel_fr', 'unit': 'km/h', 'min': 0, 'max': 50, 'mean': 20},
                       {'name': 'MO_Drehzahl_01', 'role': 'engine_rpm', 'unit': 'rpm', 'min': 790, 'max': 2083, 'mean': 1400}],
           'messages': [{'id': '0xB2', 'name': 'ESP_19', 'ecu': 'Gateway_MQB', 'frames': 1000, 'period_ms': 20}]}
    en, ro = fmt(sig), fmt(sig, 'ro')
    sec = next(s for s in en['page']['sections'] if s['type'] == 'signals')
    assert sec['findings'][0]['meaning'].startswith('Each wheel has a speed sensor') and sec['key_signals'][0]['label'] == 'Front-right wheel speed'
    assert 'What this means:' in en['html'] and 'Engine speed' in en['html'] and 'ESP_VR_Radgeschw_02' in en['html'] and 'Bus messages' in en['html'] and '20 ms' in en['html']
    assert 'Ce înseamnă:' in ro['html'] and 'Viteza roții față-dreapta' in ro['html']


# ---- degraded search backend must not read as "nothing on the forums" ----
def test_searxng_reports_blocked_engines_and_the_report_says_so():
    import httpx
    from candiag.common.search import SearxngProvider
    from candiag.forum.core import empty_reason
    body = {'results': [], 'unresponsive_engines': [['duckduckgo', 'access denied'], ['google cse', 'too many requests']]}
    p = SearxngProvider('http://s.test', transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)))
    assert p.search('q', ['reddit.com']) == [] and p.degraded == ['duckduckgo', 'google cse'] and empty_reason(p) == 'search_degraded'
    ok = SearxngProvider('http://s.test', transport=httpx.MockTransport(lambda r: httpx.Response(200, json={'results': []})))
    ok.search('q', []); assert empty_reason(ok) == 'no_results'
    out = TestClient(formatter).post('/v1/run', json={'kind': 'no_solution', 'car': CAR, 'codes': [{'code': 'P0133'}], 'items': [
        {'topic_type': 'code', 'key': 'P0133', 'status': 'unresolved', 'reason': 'forum-a: search_degraded; forum-b: search_degraded'}]}).json()
    assert 'not working properly' in out['html'] and 'No relevant forum threads' not in out['html']


def test_brave_retries_when_rate_limited(monkeypatch):
    import httpx
    from candiag.common import search
    monkeypatch.setattr(search.time, 'sleep', lambda s: None)
    calls = []

    def handler(r):
        calls.append(1)
        return httpx.Response(429, headers={'retry-after': '1'}) if len(calls) < 3 else httpx.Response(200, json={'web': {'results': [{'title': 't', 'url': 'https://reddit.com/x', 'description': 'd'}]}})
    out = search.BraveProvider('k', transport=httpx.MockTransport(handler)).search('q', ['reddit.com'])
    assert len(calls) == 3 and out[0]['url'] == 'https://reddit.com/x'
    always = search.BraveProvider('k', transport=httpx.MockTransport(lambda r: httpx.Response(429)))
    with pytest.raises(search.SearchError):
        always.search('q', [])


def test_searxng_is_pinned_to_engines_that_work_from_cloud_ips(monkeypatch):
    import httpx
    from candiag.common.search import SearxngProvider
    seen = []
    t = httpx.MockTransport(lambda r: (seen.append(dict(r.url.params)), httpx.Response(200, json={'results': []}))[1])
    SearxngProvider('http://s.test', transport=t).search('q', [])
    monkeypatch.setenv('SEARXNG_ENGINES', 'mojeek')
    SearxngProvider('http://s.test', transport=t).search('q', [])
    monkeypatch.setenv('SEARXNG_ENGINES', '')
    SearxngProvider('http://s.test', transport=t).search('q', [])
    assert seen[0]['engines'] == 'yahoo,bing' and seen[1]['engines'] == 'mojeek' and 'engines' not in seen[2]
