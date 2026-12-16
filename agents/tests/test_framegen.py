"""DBC-driven frame generator: real vw_mqb layout, honest about what it cannot carry."""
import json
import shutil

import pytest
from fastapi.testclient import TestClient

from conftest import EVAL, OBS
from candiag.canfilter.app import app as canfilter
from candiag.vehicle import framegen
from candiag.vehicle.resolver import load_db

SCENARIOS = ['healthy', 'abs_fr_sensor', 'abs_fr_encoder', 'dpf_restriction', 'egr_flow', 'dsg_overheat', 'awd_clutch', 'low_voltage', 'compound']
pytestmark = pytest.mark.skipif(not (OBS / 'healthy' / 'telemetry.jsonl').is_file(), reason='simulator output missing')
CAR = {'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2025}


@pytest.fixture(scope='module')
def root(tmp_path_factory):
    """Copy simulator telemetry + diagnostic sessions to a temp tree so the repo's output stays untouched."""
    tmp = tmp_path_factory.mktemp('sim')
    for name in SCENARIOS:
        (tmp / 'observations' / name).mkdir(parents=True)
        for f in ('telemetry.jsonl', 'diag_candump.log'):
            shutil.copy(OBS / name / f, tmp / 'observations' / name / f)
        framegen.run_scenario(name, tmp)
    return tmp


def frames(root, scenario, name='dbc_candump.log'):
    out = []
    for line in (root / 'observations' / scenario / name).read_text().splitlines():
        if line.startswith('#'):
            continue
        ts, _, rest = line.split(' ')
        cid, data = rest.split('#')
        out.append((float(ts[1:-1]), int(cid, 16), bytes.fromhex(data)))
    return out


def report(root, scenario):
    return json.loads((root / 'evaluation' / scenario / 'dbc_generation.json').read_text())


def test_ids_and_layout_come_from_the_real_dbc(root):
    db, _ = load_db('vw_mqb')
    fs = frames(root, 'healthy')
    assert {i for _, i, _ in fs} == {0xB2, 0xFD, 0xA8, 0x107, 0x640}
    assert all(len(d) == 8 for _, _, d in fs) and [t for t, _, _ in fs] == sorted(t for t, _, _ in fs)
    for _, cid, data in fs[:200]:
        db.get_message_by_frame_id(cid).decode(data)


def test_values_round_trip_within_half_a_bit(root):
    r = report(root, 'healthy')
    for name, rt in r['roundtrip'].items():
        assert rt['max_abs_error'] <= rt['resolution'] / 2 + 1e-9, name
    db, _ = load_db('vw_mqb')
    rows = [json.loads(l) for l in (OBS / 'healthy' / 'telemetry.jsonl').read_text().splitlines()]
    at_10s = next(r for r in rows if r['t_s'] == 10.0)
    near = [(t, d) for t, i, d in frames(root, 'healthy') if i == 0xB2 and abs(t - 1700000010.0) < 0.03][0][1]
    wheels = db.get_message_by_name('ESP_19').decode(near)
    assert wheels['ESP_VL_Radgeschw_02'] == pytest.approx(at_10s['wheel_fl'], abs=1.0)


def test_esp21_counter_rolls_and_checksum_follows_the_published_rule(root):
    esp = [d for _, i, d in frames(root, 'healthy') if i == 0xFD]
    assert [d[1] & 0x0F for d in esp[:34]] == [n % 16 for n in range(34)]
    assert all(d[0] == framegen.vw_checksum(0xFD, d) for d in esp)
    assert len({d[0] for d in esp}) > 8


def test_known_crc_vector():
    # independent re-derivation: CRC8 poly 0x2F over bytes 1..7, init 0xFF, per-counter magic, xorout 0xFF
    data = bytes([0, 0xD3, 0x1F, 0, 0, 0, 0, 0])
    crc = 0xFF
    for b in data[1:]:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x2F) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    crc ^= framegen.VW_CRC_MAGIC[0xFD][3]
    for _ in range(8):
        crc = ((crc << 1) ^ 0x2F) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    assert framegen.vw_checksum(0xFD, data) == crc ^ 0xFF


def test_unmappable_telemetry_is_reported_not_invented(root):
    r = report(root, 'healthy')
    unmapped = {u['key'] for u in r['unmapped_telemetry']}
    assert {'voltage', 'dpf_pressure', 'soot', 'egr_actual', 'dsg_temp', 'awd_actual'} <= unmapped
    assert set(r['mapped_telemetry']) == {'coolant', 'gear', 'rpm', 'speed', 'wheel_fl', 'wheel_fr', 'wheel_rl', 'wheel_rr'}
    assert r['presence_telemetry'] == ['abs_online'] and 'abs_online' not in unmapped
    assert any('Cycle times are assumed' in a for a in r['assumptions']) and r['carriers']['Motor_12']['checksum_rule_published'] is False
    assert r['carriers']['ESP_21']['checksum_rule_published'] is True


def test_silent_abs_stops_esp_frames(root):
    rows = [json.loads(l) for l in (OBS / 'compound' / 'telemetry.jsonl').read_text().splitlines()]
    off_from = next((r['t_s'] for r in rows if not r['abs_online']), None)
    assert off_from is not None
    esp_after = [t for t, i, _ in frames(root, 'compound') if i in (0xB2, 0xFD) and t - 1700000000.0 > off_from + 0.1]
    assert not esp_after
    assert any(i == 0xA8 for t, i, _ in frames(root, 'compound') if t - 1700000000.0 > off_from + 1)  # engine ECU keeps talking
    assert any(i in (0xB2, 0xFD) for t, i, _ in frames(root, 'healthy') if t - 1700000000.0 > 50)


def test_generation_is_deterministic(root, tmp_path):
    (tmp_path / 'observations' / 'healthy').mkdir(parents=True)
    shutil.copy(OBS / 'healthy' / 'telemetry.jsonl', tmp_path / 'observations' / 'healthy')
    framegen.run_scenario('healthy', tmp_path)
    a = (tmp_path / 'observations' / 'healthy' / 'dbc_candump.log').read_text()
    assert a == (root / 'observations' / 'healthy' / 'dbc_candump.log').read_text()
    assert not (tmp_path / 'observations' / 'healthy' / 'dbc_diag_candump.log').exists()  # no diag session -> no merged file


@pytest.mark.parametrize('scenario', SCENARIOS)
def test_canfilter_still_recovers_the_codes_from_the_real_layout_log(root, scenario):
    expected = json.loads((EVAL / scenario / 'expected_dtcs.json').read_text())
    ids = [int(x, 16) for x in expected['non_standard_response_ids']]
    text = (root / 'observations' / scenario / 'dbc_diag_candump.log').read_text()
    r = TestClient(canfilter).post('/v1/run', json={'car': CAR, 'candump': text, 'extra_response_ids': ids})
    assert r.status_code == 200, r.text
    out = r.json()
    assert {c['code'] for c in out['codes']} == {d['code'] for d in expected['expected_dtcs']}
    assert out['stats']['segments_dropped'] == 0


def test_unsupported_dbc_is_refused():
    with pytest.raises(ValueError, match='no frame mapping'):
        framegen.generate([{'t_s': 0.0}, {'t_s': 0.5}], 'x', dbc='toyota_nodsu_pt_generated')
