"""Ground-truth check of the signals agent: generate every scenario for every DBC in the catalog, inject a known fault, and see whether
the agent reports it (and nothing else).   python scripts/eval_signals.py [--out evaluation/signals_eval.json] [--dbc vw_mqb]
Synthetic frames only: this measures the analysis rules against planted faults, not against real cars."""
from __future__ import annotations
import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient  # noqa: E402

from candiag.signals.app import app  # noqa: E402
from candiag.vehicle import synth  # noqa: E402
from candiag.vehicle.resolver import catalog  # noqa: E402

CAR = {'make': 'Synthetic', 'model': 'Car', 'year': 2024}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default='evaluation/signals_eval.json')
    ap.add_argument('--dbc', action='append')
    a = ap.parse_args()
    client = TestClient(app)
    dbcs = a.dbc or sorted({p['dbc'] for p in catalog()['platforms'] if p['dbc']})
    rows, errors = [], []
    for dbc in dbcs:
        try:
            scs = synth.supported_scenarios(dbc)
        except Exception as exc:
            errors.append({'dbc': dbc, 'error': f'plan failed: {str(exc)[:100]}'})
            continue
        for sc in scs:
            try:
                g = synth.generate(dbc, sc['id'])
                r = client.post('/v1/run', json={'car': CAR, 'dbc': dbc, 'trusted': False, 'candump': g['candump'],
                                                 'codes': [{'code': c} for c in g['report']['trouble_codes']], 'use_llm': False}).json()
            except Exception as exc:
                errors.append({'dbc': dbc, 'scenario': sc['id'], 'error': str(exc)[:120]})
                continue
            found = sorted({f['kind'] for f in r.get('findings', [])})
            expect = sorted(g['report']['expected_findings'])
            rows.append({'dbc': dbc, 'scenario': sc['id'], 'status': r['status'], 'expected': expect, 'found': found,
                         'detected': all(e in found for e in expect), 'refused_by_map_gate': r['status'] == 'map_mismatch', 'false_positives': [f for f in found if f not in expect],
                         'frames': g['report']['frames']['total']})
    inject = [r for r in rows if r['expected']]
    clean = [r for r in rows if not r['expected']]
    summary = {'dbcs_with_any_scenario': len({r['dbc'] for r in rows}), 'dbcs_total': len(dbcs), 'runs': len(rows),
               'faults_injected': len(inject), 'faults_detected': sum(r['detected'] for r in inject),
               'faults_not_decoded_because_map_gate_refused_a_single_matching_id': sum(r['refused_by_map_gate'] for r in inject),
               'clean_runs': len(clean), 'clean_runs_without_false_findings': sum(not r['false_positives'] for r in clean),
               'runs_with_false_positives': sum(bool(r['false_positives']) for r in rows), 'by_scenario': {}}
    for sid in synth.SCENARIOS:
        sr = [r for r in rows if r['scenario'] == sid]
        if sr:
            summary['by_scenario'][sid] = {'runs': len(sr), 'ok': sum(r['detected'] and not r['false_positives'] for r in sr)}
    out = {'summary': summary, 'errors': errors, 'runs': rows, 'note': 'synthetic frames; real DBC layouts, scripted values'}
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(out, indent=1, ensure_ascii=False), encoding='utf-8')
    print(json.dumps(summary, indent=1))
    for r in rows:
        if not r['detected'] or r['false_positives']:
            print('MISS' if not r['detected'] else 'EXTRA', r['dbc'], r['scenario'], 'expected', r['expected'], 'found', r['found'], r['status'])
    for e in errors:
        print('ERROR', e)


if __name__ == '__main__':
    main()
