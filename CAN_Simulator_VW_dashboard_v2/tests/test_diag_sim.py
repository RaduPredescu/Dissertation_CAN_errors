import json
import tempfile
import unittest
from pathlib import Path

from tiguan_sim.detector import RULES
from tiguan_sim.diag_sim import (ECUS, EVENT_DTCS, VEHICLE, build_session, dtcs_for_scenario, encode_dtc, iso_tp_frames,
                                 run_diag_scenario)
from tiguan_sim.scenarios import GROUND_TRUTH, SCENARIOS


class TestDiagSim(unittest.TestCase):
    def test_vehicle_is_unchanged(self):
        self.assertEqual((VEHICLE['make'], VEHICLE['model'], VEHICLE['year']), ('Volkswagen', 'Tiguan', 2025))

    def test_dtc_encoding_matches_sae_j1979(self):
        self.assertEqual(encode_dtc('P0133').hex(), '0133')
        self.assertEqual(encode_dtc('P2463').hex(), '2463')
        self.assertEqual(encode_dtc('C101B').hex(), '501b')
        self.assertEqual(encode_dtc('B0123').hex(), '8123')
        self.assertEqual(encode_dtc('U0121').hex(), 'c121')

    def test_isotp_single_and_multi_frame(self):
        frames, multi = iso_tp_frames(bytes([0x43, 0x01, 0x01, 0x33]), 0x55)
        self.assertFalse(multi)
        self.assertEqual(frames[0].hex(), '0443010133555555')
        payload = bytes(range(0x40, 0x40 + 20))
        frames, multi = iso_tp_frames(payload, 0x55)
        self.assertTrue(multi and all(len(f) == 8 for f in frames))
        self.assertEqual(frames[0][:2].hex(), '1014')
        self.assertEqual([f[0] for f in frames[1:]], [0x21, 0x22])
        rebuilt = frames[0][2:] + b''.join(f[1:] for f in frames[1:])
        self.assertEqual(rebuilt[:20], payload)

    def test_event_dtcs_agree_with_simulator_rules_where_defined(self):
        for event, spec in EVENT_DTCS.items():
            if RULES[event]['dtc']:
                self.assertEqual(spec.code, RULES[event]['dtc'], event)
        self.assertEqual(set(EVENT_DTCS), set(RULES))

    def test_scenarios_produce_expected_codes(self):
        got = {sc: sorted(s.code for s in dtcs_for_scenario(sc)[0]) for sc in SCENARIOS}
        self.assertEqual(got['healthy'], [])
        self.assertEqual(got['dsg_overheat'], ['P0218'])
        self.assertEqual(got['compound'], ['P0562', 'U0121'])
        for sc, faults in GROUND_TRUTH.items():
            self.assertEqual(bool(got[sc]), bool(faults), sc)

    def test_offline_abs_is_silent_and_session_is_deterministic(self):
        specs, offline, _ = dtcs_for_scenario('compound')
        self.assertEqual(offline, {'abs'})
        a = build_session('compound', specs, offline)
        self.assertEqual(a, build_session('compound', specs, offline))
        self.assertFalse([f for f in a if f[1] == ECUS['abs'].response_id])
        self.assertTrue([f for f in a if f[1] == ECUS['abs'].request_id])  # tester still asks, nobody answers

    def test_files_written_without_touching_existing_outputs(self):
        with tempfile.TemporaryDirectory() as d:
            obs, ev = Path(d) / 'obs', Path(d) / 'ev'
            (obs / 'dpf_restriction').mkdir(parents=True)
            base = '(1700000010.000000) vcan0 107#0011000701000000\n'
            (obs / 'dpf_restriction' / 'candump.log').write_text(base)
            r = run_diag_scenario('dpf_restriction', obs, ev)
            self.assertEqual((obs / 'dpf_restriction' / 'candump.log').read_text(), base)
            lines = (obs / 'dpf_restriction' / 'diag_candump.log').read_text().splitlines()
            self.assertEqual(lines[0], base.strip())
            stamps = [float(l[1:l.index(')')]) for l in lines]
            self.assertEqual(stamps, sorted(stamps))
            truth = json.loads((ev / 'dpf_restriction' / 'expected_dtcs.json').read_text())
            self.assertEqual([d['code'] for d in truth['expected_dtcs']], ['P2463'])
            self.assertEqual(truth['expected_dtcs'][0]['visible_via'], ['obd_mode_07'])
            self.assertEqual(r['codes'], ['P2463'])
            self.assertNotIn('expected', (obs / 'dpf_restriction' / 'diag_candump.log').read_text())

    def test_missing_base_log_is_a_clear_error(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(FileNotFoundError):
                run_diag_scenario('healthy', Path(d), Path(d))


if __name__ == '__main__':
    unittest.main()
