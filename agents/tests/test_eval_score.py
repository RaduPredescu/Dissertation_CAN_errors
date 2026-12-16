import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location('run_diag_eval', Path(__file__).resolve().parents[1] / 'eval' / 'run_diag_eval.py')
ev = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ev)


def test_score_and_prf():
    assert ev.score({'P0133', 'U0121'}, {'P0133', 'P0300'}) == (1, 1, 1)
    assert ev.prf(0, 0, 0) == (1.0, 1.0, 0.0) or ev.prf(0, 0, 0)[:2] == (1.0, 1.0)
    p, r, f1 = ev.prf(3, 1, 1)
    assert (round(p, 2), round(r, 2), round(f1, 2)) == (0.75, 0.75, 0.75)


def test_codes_in_reads_the_detected_codes_section():
    rep = {'page': {'sections': [{'type': 'detected_codes', 'items': [{'code': 'P0133'}, {'code': 'U0100'}]}, {'type': 'notes', 'items': []}]}}
    assert ev.codes_in(rep) == {'P0133', 'U0100'}
