"""Scores the diagnosis flow against the simulator's expected_dtcs.json (read here only, never by the agents).

Usage: python eval/run_diag_eval.py --url http://127.0.0.1:8200 [--extra-ids 2013] [--api-key KEY] [--out results.json]
By default no extra response ids are passed, so ECUs on non-standard ids must be auto-discovered.
"""
from __future__ import annotations
import argparse
import json
import sys
from pathlib import Path

import httpx

SIM = Path(__file__).resolve().parents[2] / 'CAN_Simulator_VW_dashboard_v2' / 'output'


def score(expected: set[str], got: set[str]) -> tuple[int, int, int]:
    return len(expected & got), len(got - expected), len(expected - got)


def prf(tp: int, fp: int, fn: int) -> tuple[float, float, float]:
    p = tp / (tp + fp) if tp + fp else 1.0
    r = tp / (tp + fn) if tp + fn else 1.0
    return p, r, (2 * p * r / (p + r) if p + r else 0.0)


def codes_in(report: dict) -> set[str]:
    return {i['code'] for s in report['page']['sections'] if s['type'] == 'detected_codes' for i in s['items']}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--url', default='http://127.0.0.1:8200')
    ap.add_argument('--obs', type=Path, default=SIM / 'observations')
    ap.add_argument('--eval', type=Path, default=SIM / 'evaluation')
    ap.add_argument('--extra-ids', type=lambda s: [int(x, 0) for x in s.split(',')], default=[])
    ap.add_argument('--api-key')
    ap.add_argument('--out', type=Path)
    a = ap.parse_args()
    headers = {'X-API-Key': a.api_key} if a.api_key else {}
    rows, tp = [], [0, 0, 0]
    for gt_path in sorted(a.eval.glob('*/expected_dtcs.json')):
        gt = json.loads(gt_path.read_text(encoding='utf-8'))
        name = gt['scenario']
        v = gt['vehicle']
        body = {'car': {'make': v['make'], 'model': v['model'], 'year': v['year'], 'engine': v.get('engine')},
                'candump': (a.obs / name / 'diag_candump.log').read_text(encoding='utf-8'), 'extra_response_ids': a.extra_ids}
        r = httpx.post(f'{a.url}/v1/diagnose', json=body, headers=headers, timeout=300)
        if r.status_code != 200:
            rows.append({'scenario': name, 'error': f'HTTP {r.status_code}: {r.text[:200]}'})
            continue
        rep = r.json()
        want, got = {d['code'] for d in gt['expected_dtcs']}, codes_in(rep)
        t = score(want, got)
        tp = [x + y for x, y in zip(tp, t)]
        diagnosed = [s['key'] for s in rep['page']['sections'] if s['type'] == 'diagnosis']
        rows.append({'scenario': name, 'expected': sorted(want), 'found': sorted(got), 'exact': want == got,
                     'status': rep['status'], 'diagnosed': diagnosed})
    print(f"{'scenario':<16} {'exact':<6} {'status':<12} {'expected':<18} found / diagnosed")
    for x in rows:
        if 'error' in x:
            print(f"{x['scenario']:<16} ERROR  {x['error']}")
            continue
        print(f"{x['scenario']:<16} {str(x['exact']):<6} {x['status']:<12} {','.join(x['expected']) or '-':<18} "
              f"{','.join(x['found']) or '-'} / {','.join(x['diagnosed']) or '-'}")
    p, rc, f1 = prf(*tp)
    print(f'\ncode recovery  precision={p:.2f} recall={rc:.2f} f1={f1:.2f}  (tp={tp[0]} fp={tp[1]} fn={tp[2]})')
    if a.out:
        a.out.write_text(json.dumps({'precision': p, 'recall': rc, 'f1': f1, 'scenarios': rows}, indent=1))
    return 0 if all('error' not in x and x['exact'] for x in rows) else 1


if __name__ == '__main__':
    sys.exit(main())
