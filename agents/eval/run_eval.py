"""Scores the pipeline against the simulator's ground truth (injection labels are read here only, never by the agents).

Usage: python eval/run_eval.py --url http://127.0.0.1:8100 [--obs DIR] [--eval DIR] [--input telemetry|candump] [--out results.json]
"""
from __future__ import annotations
import argparse
import json
import sys
import time
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
SIM = ROOT.parent / 'CAN_Simulator_VW_dashboard_v2' / 'output'


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text(encoding='utf-8').splitlines() if l.strip()]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--url', default='http://127.0.0.1:8100')
    ap.add_argument('--profile', default='vw_tiguan_ct_2025')
    ap.add_argument('--obs', type=Path, default=SIM / 'observations')
    ap.add_argument('--eval', type=Path, default=SIM / 'evaluation')
    ap.add_argument('--input', choices=['telemetry', 'candump'], default='telemetry',
                    help='telemetry: full simulated vehicle state; candump: only what is visible on the CAN bus')
    ap.add_argument('--out', type=Path)
    a = ap.parse_args()

    profile = yaml.safe_load((ROOT / 'profiles' / a.profile / 'profile.yaml').read_text(encoding='utf-8'))
    fault_map = profile['ground_truth_map']
    rows, tp, fp, fn = [], 0, 0, 0
    for gt_path in sorted(a.eval.glob('*/ground_truth.json')):
        gt = json.loads(gt_path.read_text(encoding='utf-8'))
        name = gt['scenario']
        d = a.obs / name
        body = {'profile_id': a.profile}
        if a.input == 'telemetry':
            body.update(telemetry=read_jsonl(d / 'telemetry.jsonl'), frames=read_jsonl(d / 'frames.jsonl'))
        else:
            body['candump'] = (d / 'candump.log').read_text(encoding='utf-8')
        expected = {r for f in gt['injected_faults'] for r in fault_map.get(f, [])}
        if a.input == 'candump':  # only rules whose signals exist on the bus can be expected
            expected = {r for r in expected if r in ('ABS_FR_SIGNAL_LOSS', 'ABS_FR_IMPLAUSIBLE', 'ABS_ECU_TIMEOUT')}
        t0 = time.perf_counter()
        resp = httpx.post(f'{a.url}/v1/diagnose', json=body, timeout=600)
        dt = time.perf_counter() - t0
        if resp.status_code != 200:
            rows.append({'scenario': name, 'error': f'HTTP {resp.status_code}: {resp.text[:200]}'})
            continue
        rep = resp.json()
        got = {e['type'] for e in rep['detection']['events']}
        tp += len(got & expected); fp += len(got - expected); fn += len(expected - got)
        ver = rep.get('verification') or {}
        rows.append({'scenario': name, 'expected': sorted(expected), 'detected': sorted(got),
                     'exact': got == expected, 'mode': rep['mode'], 'attempts': rep.get('attempts', 0),
                     'verified': ver.get('passed'), 'citations_verified': ver.get('citations_verified', 0),
                     'issues': [i['code'] for i in ver.get('issues', []) if i['severity'] == 'error'],
                     'seconds': round(dt, 1)})
    p = tp / (tp + fp) if tp + fp else 1.0
    r = tp / (tp + fn) if tp + fn else 1.0
    f1 = 2 * p * r / (p + r) if p + r else 0.0
    print(f"{'scenario':<16} {'exact':<6} {'mode':<15} {'att':<4} {'verified':<9} {'cites':<6} {'sec':<6} detected")
    for x in rows:
        if 'error' in x:
            print(f"{x['scenario']:<16} ERROR {x['error']}")
            continue
        print(f"{x['scenario']:<16} {str(x['exact']):<6} {x['mode']:<15} {x['attempts']:<4} {str(x['verified']):<9} "
              f"{x['citations_verified']:<6} {x['seconds']:<6} {','.join(x['detected']) or '-'}")
    print(f'\ndetection  precision={p:.2f} recall={r:.2f} f1={f1:.2f}  (tp={tp} fp={fp} fn={fn})')
    ok = [x for x in rows if 'error' not in x and x['mode'] in ('llm_verified', 'llm_unverified')]
    if ok:
        print(f"verified   {sum(1 for x in ok if x['verified'])}/{len(ok)} LLM reports passed verification")
    if a.out:
        a.out.write_text(json.dumps({'precision': p, 'recall': r, 'f1': f1, 'scenarios': rows}, indent=1, ensure_ascii=False))
    return 0 if all('error' not in x for x in rows) else 1


if __name__ == '__main__':
    sys.exit(main())
