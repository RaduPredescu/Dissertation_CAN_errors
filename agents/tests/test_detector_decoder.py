import pytest
from fastapi.testclient import TestClient

from conftest import OBS, load_bundle
from candiag.decoder.app import app as decoder_app
from candiag.detector.app import app as detector_app

PID = 'vw_tiguan_ct_2025'
EXPECTED = {
    'healthy': set(), 'abs_fr_sensor': {'ABS_FR_SIGNAL_LOSS'}, 'abs_fr_encoder': {'ABS_FR_IMPLAUSIBLE'},
    'dpf_restriction': {'DPF_DIFFERENTIAL_PRESSURE_HIGH'}, 'egr_flow': {'EGR_FLOW_MISMATCH'},
    'dsg_overheat': {'DSG_OIL_TEMPERATURE_HIGH'}, 'awd_clutch': {'AWD_COUPLING_UNDERRESPONSE'},
    'low_voltage': {'SYSTEM_VOLTAGE_LOW'}, 'compound': {'SYSTEM_VOLTAGE_LOW', 'ABS_ECU_TIMEOUT'},
}


def run_pipeline(bundle):
    dec = TestClient(decoder_app).post('/v1/run', json={'profile_id': PID, **bundle}).json()
    return dec, TestClient(detector_app).post('/v1/run', json={'profile_id': PID, 'rows': dec['rows']}).json()


@pytest.mark.parametrize('scenario,expected', EXPECTED.items())
def test_detector_matches_simulator_rules(scenario, expected):
    b = load_bundle(scenario)
    _, det = run_pipeline({'telemetry': b['telemetry'], 'frames': b['frames']})
    assert {e['type'] for e in det['events']} == expected


def test_detector_agrees_with_simulator_detector_output():
    import json
    for scenario in EXPECTED:
        b = load_bundle(scenario)
        _, det = run_pipeline({'telemetry': b['telemetry']})
        sim = [json.loads(l) for l in (OBS / scenario / 'events.jsonl').read_text().splitlines() if l.strip()]
        assert [(e['type'], e['t_s']) for e in det['events']] == [(e['type'], e['t_s']) for e in sim]


def test_candump_only_path_detects_can_visible_faults():
    b = load_bundle('abs_fr_sensor')
    dec, det = run_pipeline({'candump': b['candump']})
    assert dec['source'] == 'can_frames_only'
    assert 'ABS_FR_SIGNAL_LOSS' in {e['type'] for e in det['events']}
    assert 'SYSTEM_VOLTAGE_LOW' in det['rules_not_evaluable']


def test_candump_only_detects_abs_ecu_timeout():
    b = load_bundle('compound')
    _, det = run_pipeline({'candump': b['candump']})
    assert 'ABS_ECU_TIMEOUT' in {e['type'] for e in det['events']}


def test_requires_input():
    assert TestClient(decoder_app).post('/v1/run', json={'profile_id': PID}).status_code == 422


def test_unknown_profile():
    assert TestClient(decoder_app).post('/v1/run', json={'profile_id': 'nope', 'telemetry': [{'t_s': 0}]}).status_code == 404
