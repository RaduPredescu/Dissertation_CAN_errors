"""Verifier agent (deterministic): checks the LLM agents' claims against the actual data and knowledge base."""
from __future__ import annotations
import json
import re

from pydantic import BaseModel

from ..common.expr import MissingSignal, evaluate
from ..common.profile import Profile
from ..common.service import create_app, profile_or_404

app = create_app('verifier')

DTC_RE = re.compile(r'\b[PCBU](?=[0-9A-F]*\d)[0-9A-F]{4}\b')


class VerifyRequest(BaseModel):
    profile_id: str
    rows: list[dict]
    events: list[dict]
    analysis: dict
    solutions: dict


def _row_env(profile: Profile, row: dict) -> dict:
    env = dict(row)
    for name, tree in profile.derived.items():
        try:
            env[name] = evaluate(tree, env)
        except MissingSignal:
            env[name] = None
    return env


def _close(a, b) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return bool(a) == bool(b)
    return abs(a - b) <= max(0.05, 0.02 * abs(b))


def check_citation(profile: Profile, rows: list[dict], cite: dict) -> str | None:
    sig, t, val = cite.get('signal'), cite.get('t_s'), cite.get('value')
    if not isinstance(t, (int, float)) or not isinstance(val, (int, float, bool)) or not sig:
        return 'malformed citation'
    row = min(rows, key=lambda r: abs(r['t_s'] - t))
    if abs(row['t_s'] - t) > profile.sample_period_s:
        return f'no sample near t={t}'
    actual = _row_env(profile, row).get(sig)
    if actual is None:
        return f'signal {sig} not available at t={t}'
    return None if _close(val, actual) else f'{sig}@{t}: cited {val}, data says {actual}'


def verify(profile: Profile, req: VerifyRequest) -> dict:
    issues: list[dict] = []

    def add(severity, code, msg, where=None):
        issues.append({'severity': severity, 'code': code, 'message': msg, 'where': where})

    event_types = {e['type'] for e in req.events}
    findings = req.analysis.get('findings', [])
    seen = set()
    checks = verified_cites = 0
    for f in findings:
        et = f.get('event_type')
        seen.add(et)
        checks += 1
        if et not in event_types:
            add('error', 'unknown_event', f'analysis discusses event {et!r} which was not detected', et)
            continue
        cites = [c for pc in f.get('probable_causes', []) for c in pc.get('evidence', [])]
        if f.get('probable_causes') and not cites:
            add('error', 'no_evidence', 'probable causes carry no evidence citations', et)
        for pc in f.get('probable_causes', []):
            if not pc.get('evidence'):
                add('warning', 'cause_without_evidence', f"cause without evidence: {pc.get('cause', '')[:60]}", et)
            for cite in pc.get('evidence', []):
                checks += 1
                problem = check_citation(profile, req.rows, cite)
                if problem:
                    add('error', 'bad_citation', problem, et)
                else:
                    verified_cites += 1
    for missing in sorted(event_types - seen):
        add('error', 'event_not_analyzed', f'detected event {missing} has no analysis finding', missing)

    kb_ids = {c['id'] for c in profile.knowledge_chunks()}
    retrieved = {r['id'] for r in req.solutions.get('retrieved', [])} or kb_ids
    covered = set()
    for a in req.solutions.get('actions', []):
        checks += 1
        refs = a.get('kb_refs') or []
        if not refs:
            add('error', 'ungrounded_action', f"action has no kb_refs: {str(a.get('title'))[:60]}")
        for r in refs:
            if r not in kb_ids:
                add('error', 'unknown_kb_ref', f'kb_ref {r!r} does not exist')
            elif r not in retrieved:
                add('warning', 'kb_ref_not_retrieved', f'kb_ref {r!r} was not in the retrieved set')
        covered.update(a.get('for_events') or [])
    for missing in sorted(event_types - covered):
        add('error', 'event_without_action', f'no recommended action covers {missing}', missing)

    allowed_dtc = {r['dtc'] for r in profile.rules if r.get('dtc')}
    for c in profile.knowledge_chunks():
        allowed_dtc.update(DTC_RE.findall(c['text']))
    text = json.dumps({'a': req.analysis, 's': {k: v for k, v in req.solutions.items() if k != 'retrieved'}},
                      ensure_ascii=False)
    for code in sorted(set(DTC_RE.findall(text)) - allowed_dtc):
        add('error', 'invented_dtc', f'DTC {code} is not in the knowledge base')

    errors = [i for i in issues if i['severity'] == 'error']
    return {'passed': not errors, 'issues': issues, 'checks_run': checks, 'citations_verified': verified_cites,
            'error_count': len(errors), 'warning_count': len(issues) - len(errors)}


@app.post('/v1/run')
def run(req: VerifyRequest):
    return verify(profile_or_404(req.profile_id), req)
