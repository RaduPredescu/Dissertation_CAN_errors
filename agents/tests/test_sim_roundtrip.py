"""The simulator writes diagnostic sessions; the canfilter agent must recover exactly the DTCs the simulator injected."""
import json

import pytest
from fastapi.testclient import TestClient

from conftest import EVAL, OBS
from candiag.canfilter.app import app

SCENARIOS = ['healthy', 'abs_fr_sensor', 'abs_fr_encoder', 'dpf_restriction', 'egr_flow', 'dsg_overheat', 'awd_clutch', 'low_voltage', 'compound']
client = TestClient(app)
CAR = {'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2025}

pytestmark = pytest.mark.skipif(not (OBS / 'healthy' / 'diag_candump.log').is_file(),
                                reason='run `python -m tiguan_sim.diag_sim` in CAN_Simulator_VW_dashboard_v2 first')


def read(scenario, extra=True):
    text = (OBS / scenario / 'diag_candump.log').read_text(encoding='utf-8')
    expected = json.loads((EVAL / scenario / 'expected_dtcs.json').read_text(encoding='utf-8'))
    ids = [int(x, 16) for x in expected['non_standard_response_ids']] if extra else []
    r = client.post('/v1/run', json={'car': CAR, 'candump': text, 'extra_response_ids': ids})
    assert r.status_code == 200, r.text
    return r.json(), expected


@pytest.mark.parametrize('scenario', SCENARIOS)
def test_agent_recovers_injected_dtcs(scenario):
    out, expected = read(scenario)
    assert {c['code'] for c in out['codes']} == {d['code'] for d in expected['expected_dtcs']}
    assert out['stats']['frames_unparseable'] == 0 and out['stats']['segments_dropped'] == 0


def test_lifecycle_and_service_attribution():
    out, expected = read('dpf_restriction')
    c = out['codes'][0]
    assert c['code'] == 'P2463' and c['services'] == ['obd_pending']  # pending codes appear in mode 07 only
    out, _ = read('dsg_overheat')
    c = out['codes'][0]
    assert c['code'] == 'P0218' and set(c['services']) == {'obd_stored', 'uds_report_dtc_by_status_mask'}
    assert 'transmission' in c['ecus'][0]


def test_multiframe_session_exercises_isotp():
    out, _ = read('compound')
    assert {c['code'] for c in out['codes']} == {'P0562', 'U0121'}
    st = out['stats']
    assert st['messages_reassembled'] == 9 and st['diagnostic_frames'] > st['messages_reassembled']  # >=1 multi-frame message


def test_nonstandard_ecu_id_is_discovered_from_the_tester_request():
    out, _ = read('abs_fr_sensor', extra=False)          # ABS answers on 0x77D, outside the OBD-II window
    assert [c['code'] for c in out['codes']] == ['C101B'] and out['codes'][0]['system'] == 'chassis'
    assert out['stats']['discovered_response_ids'] == ['0x77D']


def test_silent_abs_ecu_in_compound_scenario():
    _, expected = read('compound')
    assert expected['silent_ecus'] == ['03 Brake Electronics']
    text = (OBS / 'compound' / 'diag_candump.log').read_text()
    assert '77D#' not in text.replace('1700000', '')  # no response frames from the offline ABS ECU
