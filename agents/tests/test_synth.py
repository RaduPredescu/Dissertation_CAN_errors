import pytest
from fastapi.testclient import TestClient

from candiag.canfilter.app import FilterRequest, filter_frames
from candiag.signals.app import app as signals_app
from candiag.vehicle import synth
from candiag.vehicle.app import app as vehicle_app
from candiag.vehicle.framegen import vw_checksum
from candiag.vehicle.resolver import load_db

CAR = {'make': 'Test', 'model': 'Car', 'year': 2024}
BRANDS = ['vw_mqb', 'honda_civic_touring_2016_can_generated', 'toyota_tnga_k_pt_generated', 'hyundai_can_generated',
          'gm_global_a_powertrain_generated', 'subaru_outback_2019_generated']


def decode_codes(frames):
    out = filter_frames(FilterRequest(car=CAR, frames=frames))
    return [c['code'] for c in out['codes']]


@pytest.mark.parametrize('codes', [['P0133'], ['C0040', 'U0121'], ['P0300', 'P0335', 'P0217', 'C0035', 'U0100']])
def test_fault_code_frames_decode_back_through_the_real_canfilter(codes):
    lines = [f'({t:.3f}) can0 {i:03X}#{d.hex()}' for t, i, d in synth.dtc_frames(codes, 1.0)]
    assert decode_codes(lines) == codes
    assert any('#10' in ln for ln in lines) == (len(codes) > 2)          # segmented with ISO-TP only when it does not fit one frame


def test_dtc_encoding_is_standard_and_validated():
    assert synth.dtc_bytes('P0133') == bytes([0x01, 0x33]) and synth.dtc_bytes('C0040') == bytes([0x40, 0x40]) and synth.dtc_bytes('U0121') == bytes([0xC1, 0x21])
    with pytest.raises(ValueError):
        synth.dtc_bytes('X1234')


def test_roles_are_picked_per_car_from_its_own_dbc():
    vw = synth.plan('vw_mqb')['roles']
    assert vw['vehicle_speed'] == 'ESP_21.ESP_v_Signal' and vw['engine_rpm'] == 'Motor_12.MO_Drehzahl_01' and vw['wheel'].startswith('ESP_19')
    hn = synth.plan('honda_civic_touring_2016_can_generated')['roles']
    assert hn['engine_rpm'] == 'ENGINE_DATA.ENGINE_RPM' and hn['wheel'].startswith('WHEEL_SPEEDS') and 'coolant_temp' not in hn   # not the 8-bit ROUGH_WHEEL_SPEED copy
    assert synth.plan('toyota_tnga_k_pt_generated')['roles']['engine_rpm'] == 'ENGINE_RPM.RPM'                                  # not a *_FAULT flag
    ids = {s['id'] for s in synth.supported_scenarios('gm_global_a_powertrain_generated')}
    assert 'overheating' in ids and 'wheel_sensor_fault' not in ids                                                          # no wheel speeds in that DBC


@pytest.mark.parametrize('dbc', BRANDS)
def test_every_scenario_roundtrips_with_the_cars_own_scaling(dbc):
    db, _ = load_db(dbc)
    for sc in synth.supported_scenarios(dbc):
        g = synth.generate(dbc, sc['id'])
        r = g['report']
        assert r['synthetic'] and r['frames']['total'] <= synth.MAX_FRAMES and r['frames']['periodic'] > 100
        for key, err in r['roundtrip_max_abs_error'].items():
            msg, sig = key.split('.', 1)
            assert err <= db.get_message_by_name(msg).get_signal_by_name(sig).scale * 1.01 + 1e-9, (dbc, sc['id'], key, err)


@pytest.mark.parametrize('dbc', BRANDS)
def test_planted_faults_are_found_by_the_signals_agent_and_healthy_runs_stay_clean(dbc):
    client = TestClient(signals_app)
    for sc in synth.supported_scenarios(dbc):
        g = synth.generate(dbc, sc['id'])
        out = client.post('/v1/run', json={'car': CAR, 'dbc': dbc, 'trusted': False, 'candump': g['candump'], 'use_llm': False,
                                           'codes': [{'code': c} for c in g['report']['trouble_codes']]}).json()
        found = sorted(f['kind'] for f in out['findings'])
        assert found == sorted(g['report']['expected_findings']), (dbc, sc['id'], out['status'], found)
        assert decode_codes(g['candump'].splitlines()) == g['report']['trouble_codes']


def test_wheel_fault_targets_the_requested_wheel_and_code():
    g = synth.generate('honda_civic_touring_2016_can_generated', 'wheel_sensor_fault', wheel='rl')
    out = TestClient(signals_app).post('/v1/run', json={'car': CAR, 'dbc': 'honda_civic_touring_2016_can_generated', 'trusted': True, 'candump': g['candump'],
                                                          'use_llm': False, 'codes': [{'code': 'C0045'}]}).json()
    assert g['report']['trouble_codes'] == ['C0045'] and out['findings'][0]['params']['wheel'] == 'rear-left' and out['findings'][0]['relates_to_codes'] == ['C0045']


def test_vw_published_checksum_is_applied_and_other_checksums_are_reported_unset():
    g = synth.generate('vw_mqb', 'healthy')
    esp21 = [ln for ln in g['candump'].splitlines() if ' 0FD#' in ln]
    data = bytes.fromhex(esp21[5].split('#')[1])
    assert data[0] == vw_checksum(0xFD, data) and 'ESP_21' in g['report']['carriers'][0]['message'] + ' '.join(c['message'] for c in g['report']['carriers'])
    assert synth.generate('honda_civic_touring_2016_can_generated', 'healthy')['report']['checksums_left_unset']


def test_generation_is_deterministic_and_refuses_bad_requests():
    a, b = synth.generate('vw_mqb', 'overheating', seed=3), synth.generate('vw_mqb', 'overheating', seed=3)
    assert a['candump'] == b['candump'] and a['candump'] != synth.generate('vw_mqb', 'overheating', seed=4)['candump']
    assert a['candump'].startswith('(1700000000.')
    with pytest.raises(ValueError, match='needs signals'):
        synth.generate('honda_civic_touring_2016_can_generated', 'overheating')
    with pytest.raises(ValueError, match='unknown scenario'):
        synth.generate('vw_mqb', 'nope')
    with pytest.raises(ValueError):
        synth.generate('vw_mqb', 'healthy', seconds=500)


def test_vehicle_agent_generates_for_a_car_and_reports_what_is_real():
    c = TestClient(vehicle_app)
    r = c.post('/v1/generate', json={'car': {'make': 'Honda', 'model': 'Civic', 'year': 2017}, 'scenario': 'unstable_idle'})
    assert r.status_code == 200
    rep = r.json()['report']
    assert rep['vehicle_match']['status'] == 'verified' and rep['trouble_codes'] == ['P0300'] and rep['assumptions'] and rep['synthetic']
    assert c.post('/v1/generate', json={'car': {'make': 'Zzyzx', 'model': 'X', 'year': 2020}}).status_code == 422
    assert c.post('/v1/generate', json={'car': {'make': 'Honda', 'model': 'Civic', 'year': 2017}, 'scenario': 'low_voltage'}).status_code == 422
    run = c.post('/v1/run', json={'car': {'make': 'Honda', 'model': 'Civic', 'year': 2017}}).json()
    assert 'wheel_sensor_fault' in [s['id'] for s in run['sample_scenarios']]


def test_orchestrator_lists_scenarios_per_car_and_proxies_generation(monkeypatch):
    from helpers import DiagRouter
    from candiag.diag_orchestrator.app import app as orch
    for a in ('canfilter', 'forum-a', 'forum-b', 'symptoms', 'validator', 'formatter', 'vehicle', 'signals'):
        monkeypatch.setenv(f'{a.upper().replace("-", "_")}_URL', f'http://{a}.test')
    orch.state.transport, orch.state.flow = DiagRouter(), None
    try:
        c = TestClient(orch)
        m = c.get('/v1/vehicles/match', params={'make': 'Toyota', 'model': 'Corolla', 'year': 2021}).json()
        assert m['dbc'] and 'wheel_sensor_fault' in [s['id'] for s in m['scenarios']]
        r = c.post('/v1/vehicles/sample', json={'car': {'make': 'Toyota', 'model': 'Corolla', 'year': 2021}, 'scenario': 'wheel_sensor_fault', 'wheel': 'fl'})
        assert r.status_code == 200 and r.json()['report']['trouble_codes'] == ['C0035'] and r.json()['candump'].count('\n') > 100
        assert c.post('/v1/vehicles/sample', json={'car': {'make': 'Zzyzx', 'model': 'X'}}).status_code == 422
        assert c.get('/v1/vehicles/match', params={'make': 'Zzyzx', 'model': 'X'}).json()['scenarios'] == []
    finally:
        orch.state.transport = orch.state.flow = None
