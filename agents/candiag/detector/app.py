"""Detector agent (deterministic): evaluates the profile's rules over decoded signal rows."""
from __future__ import annotations

from pydantic import BaseModel

from ..common.expr import MissingSignal, evaluate
from ..common.profile import Profile
from ..common.service import create_app, profile_or_404

app = create_app('detector')

BASELINE_LOOKBACK_SAMPLES = 10


class DetectRequest(BaseModel):
    profile_id: str
    rows: list[dict]


def detect(profile: Profile, rows: list[dict]) -> dict:
    found: dict[str, dict] = {}
    not_evaluable: dict[str, str] = {}
    for idx, row in enumerate(rows):
        env = dict(row)
        for name, tree in profile.derived.items():
            try:
                env[name] = evaluate(tree, env)
            except MissingSignal:
                env[name] = None
        suppressed = {s for code in found for s in profile.suppresses.get(code, [])}
        for rule in profile.rules:
            rid = rule['id']
            if rid in suppressed:
                continue
            try:
                active = bool(evaluate(profile.compiled(rid), env))
            except MissingSignal as exc:
                not_evaluable.setdefault(rid, exc.name)
                continue
            if not active:
                continue
            if rid in found:
                found[rid]['active_samples'] += 1
                found[rid]['last_t_s'] = row['t_s']
                continue
            found[rid] = _new_event(profile, rule, rows, idx, env)
    for rid in list(not_evaluable):
        if rid in found:
            del not_evaluable[rid]
    events = sorted(found.values(), key=lambda e: (e['t_s'], e['type']))
    return {'events': events, 'rules_evaluated': len(profile.rules) - len(not_evaluable),
            'rules_not_evaluable': {k: f'missing signal: {v}' for k, v in sorted(not_evaluable.items())}}


def _new_event(profile: Profile, rule: dict, rows: list[dict], idx: int, env: dict) -> dict:
    base_row = rows[max(0, idx - BASELINE_LOOKBACK_SAMPLES)]
    sigs = rule.get('evidence_signals', [])
    evidence = {s: env.get(s) for s in sigs if env.get(s) is not None}
    baseline = {s: base_row.get(s) for s in sigs if base_row.get(s) is not None}
    return {
        'type': rule['id'], 't_s': rows[idx]['t_s'], 'last_t_s': rows[idx]['t_s'], 'active_samples': 1,
        'label': rule['label'], 'zone': rule['zone'], 'module': rule['module'], 'component': rule['component'],
        'severity': rule['severity'], 'rule_condition': rule['condition'], 'rule_reason': rule['why'],
        'evidence': evidence, 'baseline': {'t_s': base_row['t_s'], 'values': baseline},
        'units': {s: profile.signals.get(s, {}).get('unit') for s in sigs},
        'dtc': rule.get('dtc'), 'origin': 'deterministic_rule',
    }


@app.post('/v1/run')
def run(req: DetectRequest):
    profile = profile_or_404(req.profile_id)
    return {'profile_id': profile.id, **detect(profile, req.rows)}
