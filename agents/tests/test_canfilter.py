import pytest
from fastapi.testclient import TestClient

from candiag.canfilter.app import app
from candiag.canfilter.dtc import classify, dtc_from_bytes

client = TestClient(app)
CAR = {'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2025}


def run(frames=None, **kw):
    r = client.post('/v1/run', json={'car': CAR, 'frames': frames or [], **kw})
    assert r.status_code == 200, r.text
    return r.json()


def test_dtc_byte_encoding():
    assert dtc_from_bytes(0x01, 0x33) == 'P0133'
    assert dtc_from_bytes(0x43, 0x00) == 'C0300'
    assert dtc_from_bytes(0x81, 0x23) == 'B0123'
    assert dtc_from_bytes(0xC1, 0x00) == 'U0100'
    assert dtc_from_bytes(0x2A, 0xFF) == 'P2AFF'


def test_classify():
    assert classify('P0133') == {'system': 'powertrain', 'scope': 'generic'}
    assert classify('P1234')['scope'] == 'manufacturer'
    assert classify('P3400')['scope'] == 'generic' and classify('P3000')['scope'] == 'manufacturer'
    assert classify('U0100')['system'] == 'network'


def test_single_frame_mode03_with_count_and_padding():
    out = run(['(1.0) can0 7E8#0643010133' + '0000'])
    assert [c['code'] for c in out['codes']] == ['P0133']
    c = out['codes'][0]
    assert c['services'] == ['obd_stored'] and c['system'] == 'powertrain' and 'engine' in c['ecus'][0]


def test_multiframe_mode03_two_ecus_and_noise_filtered():
    # engine ECU answers with 8 bytes: 43 03 | 0133 0243 0300  -> First Frame + Consecutive Frame
    frames = [
        '(1.0) can0 123#1122334455667788',          # ordinary traffic
        '(1.1) can0 7E8#1008430301330243',          # FF (8 bytes total), first 6 bytes
        '(1.2) can0 7E8#210300AAAAAAAAAA',          # CF sn=1, remaining 2 bytes + padding
        '(1.3) can0 7E9#044301C1000000',            # transmission ECU: U0100
        '(1.4) can0 7DF#0203000000000000',          # tester request, ignored
    ]
    out = run(frames)
    assert [c['code'] for c in out['codes']] == ['P0133', 'P0243', 'P0300', 'U0100']
    assert out['codes'][3]['ecus'] == ['transmission control module (typical)']
    assert out['stats']['frames_discarded_non_diagnostic'] == 2 and out['stats']['messages_reassembled'] == 2


def test_multiframe_out_of_sequence_is_dropped():
    out = run(['7E8#100843020133', '7E8#220243'])
    assert out['codes'] == [] and out['stats']['segments_dropped'] >= 1


def test_uds_report_filters_inactive():
    # 59 02 FF | P0133 FTB 11 status 0x09 (testFailed+confirmed) | P0300 FTB 00 status 0x00 (inactive)
    out = run([{'id': '0x7E8', 'data': '10 0D 59 02 FF 01 33 11'}, {'id': '0x7E8', 'data': '21 09 03 00 00 00 00 00'}])
    assert [c['code'] for c in out['codes']] == ['P0133']
    assert out['codes'][0]['status'] == ['testFailed', 'confirmedDTC'] and out['codes'][0]['failure_type_bytes'] == ['11']
    assert out['stats']['inactive_dtcs_ignored'] == 1


def test_negative_response_is_noted_not_a_code():
    out = run(['7E8#037F0311'])
    assert out['codes'] == [] and 'rejected the DTC request' in out['notes'][0]


def test_extended_29bit_response_and_candump_text_and_dedupe():
    text = '(1.0) can0 18DAF110#0443010133\n(2.0) can0 18DAF110#0443010133\n'
    out = client.post('/v1/run', json={'car': CAR, 'candump': text}).json()
    assert out['codes'][0]['code'] == 'P0133' and out['codes'][0]['occurrences'] == 2
    assert out['codes'][0]['ecus'] == ['ECU source address 0x10']


def test_no_diag_frames_returns_empty_codes():
    out = run(['123#1122334455667788'])
    assert out['codes'] == [] and out['stats']['diagnostic_frames'] == 0


def test_validation_errors():
    assert client.post('/v1/run', json={'car': CAR}).status_code == 422
    assert client.post('/v1/run', json={'car': CAR, 'frames': ['garbage']}).status_code == 422
    assert client.post('/v1/run', json={'car': {'make': '::', 'model': 'x'}, 'frames': ['7E8#0643010133']}).status_code == 422


def test_real_world_log_formats():
    from candiag.canfilter.parse import parse_frame
    for line in ['(1700000000.123456) can0 7E8#06430101330000', '  can0  7E8   [8]  06 43 01 01 33 00 00 00',
                 '7E8#06430101330000', '7E8 06 43 01 01 33 00 00', '(1.0) can0 7E8##006430101330000']:
        f = parse_frame(line)
        assert f.can_id == 0x7E8 and f.data[:5].hex() == '0643010133', line


def test_elm327_lines_and_fd_frames_decode_end_to_end():
    out = client.post('/v1/run', json={'car': CAR, 'candump': '7E8 06 43 01 01 33 00 00\n(1.0) can0 7E9##006430101340000'}).json()
    assert [c['code'] for c in out['codes']] == ['P0133', 'P0134']


def test_extra_response_ids_for_non_standard_ecus():
    frame = '(1.0) can0 77A#06430101330000'
    assert run([frame])['codes'] == []
    assert [c['code'] for c in run([frame], extra_response_ids=[0x77A])['codes']] == ['P0133']


def test_real_log_quirks_rtr_inline_comments_and_header_lines():
    from candiag.canfilter.parse import parse_frame
    assert parse_frame('(1591150404.671832) can1 3BC#R8').rtr is True
    assert parse_frame('(1.0) can1 3B0#0D00000000000000 // Key inserted').data[0] == 0x0D
    text = '\\\\\\\\RASPBERRYPI\\\\PiShare\\\\x.log\n// 2011 Ford F350\n(1.0) can1 3BC#R8\n(1.1) can1 3B0#0D00000000000000 // note\n(1.2) can1 7E8#0443010133\n(1.3) can1 50C# 00C0100\n'
    out = client.post('/v1/run', json={'car': CAR, 'candump': text}).json()
    assert out['stats']['comment_lines_ignored'] == 2 and out['stats']['frames_unparseable'] == 1
    assert [c['code'] for c in out['codes']] == ['P0133']


def test_codes_carry_raw_payload_evidence():
    out = run(['(1.0) can0 7E8#0643010133' + '0000', '(2.0) can0 7E8#0643010133' + '0000'])
    ev = out['codes'][0]['evidence']
    assert len(ev) == 2 and ev[0] == {'ecu_id': '0x7E8', 't_s': 1.0, 'service': 'obd_stored', 'payload_hex': '430101330000'}
