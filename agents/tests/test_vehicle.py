import pytest
from fastapi.testclient import TestClient

from candiag.common.car import Car
from candiag.vehicle import app as vehicle_mod
from candiag.vehicle.resolver import ROOT, catalog, dbc_summary, lookup

client = TestClient(vehicle_mod.app)


def post(car, **kw):
    r = client.post('/v1/run', json={'car': car, **kw})
    assert r.status_code == 200, r.text
    return r.json()


def test_known_car_in_range_is_verified():
    out = post({'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2022})
    assert out['status'] == 'verified' and out['platform'] == 'VOLKSWAGEN_TIGUAN_MK2'
    assert out['dbc']['name'] == 'vw_mqb' and out['decoder_available'] and out['trusted'] is True
    assert out['signals']['messages'] > 50 and 'Motor_Diesel_MQB' in out['signals']['nodes']
    assert out['source']['commit'] and 'MIT' in out['source']['license']


def test_tiguan_iii_2025_is_not_claimed_as_verified():
    out = post({'make': 'Volkswagen', 'model': 'Tiguan III (CT)', 'year': 2025, 'engine': '2.0 TDI'})
    assert out['status'] == 'year_outside_listed_range' and out['year_gap'] == 1 and out['trusted'] is False
    assert out['matched']['year_to'] == 2024
    assert [c['dbc'] for c in out['candidates']] == ['vw_mqbevo'] and out['candidates'][0]['verified'] is False
    assert any('outside that range' in n for n in out['notes'])
    assert (ROOT / out['candidates'][0]['file']).is_file()


def test_alias_regional_name_and_no_year():
    assert post({'make': 'VW', 'model': 'Golf', 'year': 2019})['status'] == 'verified'
    kuga = post({'make': 'Ford', 'model': 'Kuga', 'year': 2021})
    assert kuga['status'] == 'verified' and kuga['platform'] == 'FORD_ESCAPE_MK4'
    no_year = post({'make': 'Toyota', 'model': 'RAV4'})
    assert no_year['status'] == 'model_only' and no_year['platform']


def test_longest_model_wins_over_shorter_prefix():
    assert lookup(Car(make='Volkswagen', model='Tiguan eHybrid', year=2022))['matched']['model'] == 'Tiguan eHybrid'


def test_unknown_make_and_unknown_model_never_guess():
    out = post({'make': 'Dacia', 'model': 'Duster', 'year': 2022})
    assert out['status'] == 'unsupported_make' and out['platform'] is None and not out['decoder_available'] and out['signals'] is None
    out = post({'make': 'Volkswagen', 'model': 'Zzyzx', 'year': 2022}, use_llm=False)
    assert out['status'] == 'platform_unknown' and out['platform'] is None


def test_search_operators_in_model_are_inert():
    out = post({'make': 'Volkswagen', 'model': 'Tiguan" OR site:evil.com', 'year': 2022})
    assert out['platform'] == 'VOLKSWAGEN_TIGUAN_MK2'
    assert ':' not in out['car'] and '"' not in out['car']


def test_detail_lists_messages():
    out = post({'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2022}, detail=True)
    msgs = {m['name']: m for m in out['signals']['message_list']}
    assert msgs['ESP_19']['id'] == '0xB2' and msgs['ESP_19']['signals'] >= 4


@pytest.mark.parametrize('dbc', sorted({p['dbc'] for p in catalog()['platforms'] if p['dbc']} | {'vw_mqbevo'}))
def test_every_vendored_dbc_loads(dbc):
    dbc_summary.cache_clear()
    s = dbc_summary(dbc)
    assert s['messages'] > 0 and s['signals'] > 0


def test_every_platform_has_a_real_dbc_file_and_cars():
    for p in catalog()['platforms']:
        assert p['cars']
        assert p['dbc'] is None or (ROOT / 'dbc' / f'{p["dbc"]}.dbc').is_file()
        assert all(1990 <= c['year_from'] <= c['year_to'] <= 2035 for c in p['cars'])


def test_catalog_endpoint_and_license_shipped():
    info = client.get('/v1/catalog').json()
    assert info['platforms'] > 100 and info['cars'] > 300 and info['source']['commit']
    assert 'Permission is hereby granted' in (ROOT / 'LICENSE_opendbc.txt').read_text()


class FakeLLM:
    is_mock = False

    def __init__(self, answer, fail=False):
        self.answer, self.fail, self.calls = answer, fail, []

    def config_error(self):
        return None

    def complete_json(self, system, user, **kw):
        self.calls.append(user)
        if self.fail:
            raise vehicle_mod.LLMUnavailable('down')
        return {'platform': self.answer}


def test_llm_fallback_accepts_only_catalog_platforms_of_the_same_make(monkeypatch):
    car = {'make': 'Volkswagen', 'model': 'Zzyzx', 'year': 2022}
    fake = FakeLLM('VOLKSWAGEN_TIGUAN_MK2')
    monkeypatch.setattr(vehicle_mod, 'llm', fake)
    out = post(car)
    assert out['trusted'] is False and out['status'] == 'llm_suggested' and out['platform'] == 'VOLKSWAGEN_TIGUAN_MK2' and out['dbc']['name'] == 'vw_mqb'
    assert 'Ford' not in fake.calls[0] and 'VOLKSWAGEN_TIGUAN_MK2' in fake.calls[0]
    for bad in ('FORD_ESCAPE_MK4', 'MADE_UP', None, 123):
        monkeypatch.setattr(vehicle_mod, 'llm', FakeLLM(bad))
        assert post(car)['status'] == 'platform_unknown'


def test_llm_failure_degrades_with_a_note_and_mock_mode_skips(monkeypatch):
    car = {'make': 'Volkswagen', 'model': 'Zzyzx', 'year': 2022}
    monkeypatch.setattr(vehicle_mod, 'llm', FakeLLM(None, fail=True))
    out = post(car)
    assert out['status'] == 'platform_unknown' and any('LLM fallback unavailable' in n for n in out['notes'])
    monkeypatch.undo()
    assert post(car)['status'] == 'platform_unknown'  # LLM_MODE=mock in tests


def test_ready_and_health():
    assert client.get('/readyz').json()['status'] == 'ready'
    assert client.get('/v1/llm-check').json()['mode'] == 'mock'


def test_real_frame_decodes_with_the_tiguan_dbc():
    from candiag.vehicle.resolver import load_db
    db, _ = load_db('vw_mqb')
    raw = (10000).to_bytes(2, 'little') * 4  # 4 wheels, raw 10000 * 0.0075 = 75 km/h
    sig = db.get_message_by_frame_id(0xB2).decode(raw)
    assert sig['ESP_HL_Radgeschw_02'] == pytest.approx(75.0) and sig['ESP_VR_Radgeschw_02'] == pytest.approx(75.0)


def test_sanitized_dbc_decodes_extended_ids():
    from candiag.vehicle.resolver import load_db
    db, fixes = load_db('vw_mqbevo')
    assert any('extended-id' in f for f in fixes)
    assert all(m.is_extended_frame for m in db.messages if m.frame_id > 0x7FF)
