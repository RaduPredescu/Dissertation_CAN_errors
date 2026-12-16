"""Explicit sequential pipeline with a bounded verify-and-repair loop.

An explicit state machine is used instead of a graph framework: the flow is linear with one
conditional back-edge, and every agent is a separate network service, so the extra dependency
would add little over a few lines of control flow.
"""
from __future__ import annotations
import time
import uuid

import httpx

from ..common.profile import Profile

AGENTS = ('decoder', 'detector', 'analyst', 'solutions', 'verifier')


class AgentError(RuntimeError):
    def __init__(self, agent: str, status: int | None, detail: str):
        super().__init__(f'{agent} failed ({status}): {detail}')
        self.agent, self.status, self.detail = agent, status, detail


class Pipeline:
    def __init__(self, urls: dict[str, str], transport: httpx.BaseTransport | None = None,
                 timeout_s: float = 180.0, max_repairs: int = 2):
        self.urls, self.transport, self.timeout_s, self.max_repairs = urls, transport, timeout_s, max_repairs

    def _call(self, agent: str, body: dict, rid: str, trace: list[dict]) -> dict:
        start = time.perf_counter()
        status = None
        try:
            with httpx.Client(timeout=self.timeout_s, transport=self.transport) as c:
                r = c.post(f'{self.urls[agent].rstrip("/")}/v1/run', json=body, headers={'x-request-id': rid})
            status = r.status_code
            if r.status_code >= 400:
                detail = r.json().get('detail', r.text) if r.headers.get('content-type', '').startswith('application/json') else r.text
                raise AgentError(agent, r.status_code, str(detail)[:400])
            return r.json()
        except httpx.TransportError as exc:
            raise AgentError(agent, None, f'unreachable: {exc}') from exc
        finally:
            trace.append({'agent': agent, 'status': status, 'ms': round((time.perf_counter() - start) * 1000)})

    def run(self, profile: Profile, bundle: dict) -> dict:
        rid = uuid.uuid4().hex[:12]
        trace: list[dict] = []
        pid = profile.id
        decoded = self._call('decoder', {'profile_id': pid, **bundle}, rid, trace)
        detected = self._call('detector', {'profile_id': pid, 'rows': decoded['rows']}, rid, trace)
        events = detected['events']
        report = {
            'report_id': rid, 'profile_id': pid, 'vehicle': profile.data.get('vehicle', {}),
            'caveats': profile.caveats,
            'input': {'source': decoded['source'], 'duration_s': decoded['duration_s'],
                      'frames': decoded['frame_count'], 'signals_unavailable': decoded['signals_unavailable']},
            'detection': {'events': events, 'rules_not_evaluable': detected['rules_not_evaluable']},
        }
        if not events:
            report.update(mode='no_anomaly', llm_used=False, analysis=None, solutions=None, verification={'passed': True, 'issues': []})
            report['trace'] = trace
            return report

        feedback = None
        analysis = solutions = verification = None
        attempts = 0
        mode = 'llm_verified'
        try:
            for attempts in range(1, self.max_repairs + 2):
                analysis = self._call('analyst', {'profile_id': pid, 'events': events,
                                                   'signal_stats': decoded['signal_stats'], 'bus_stats': decoded['bus_stats'],
                                                   'rules_not_evaluable': detected['rules_not_evaluable'],
                                                   'feedback': feedback}, rid, trace)
                solutions = self._call('solutions', {'profile_id': pid, 'events': events, 'analysis': analysis,
                                                      'feedback': feedback}, rid, trace)
                verification = self._call('verifier', {'profile_id': pid, 'rows': decoded['rows'], 'events': events,
                                                        'analysis': analysis, 'solutions': solutions}, rid, trace)
                if verification['passed']:
                    break
                feedback = [i for i in verification['issues'] if i['severity'] == 'error'][:10]
            if not verification['passed']:
                mode = 'llm_unverified'
        except AgentError as exc:
            if exc.agent not in ('analyst', 'solutions') or exc.status not in (None, 502, 503):
                raise
            analysis, solutions = rules_only(profile, events)
            verification = {'passed': None, 'issues': [], 'note': f'skipped: {exc.agent} unavailable ({exc.detail})'}
            mode = 'rules_only'
        report.update(mode=mode, llm_used=bool(analysis.get('llm_used')), attempts=attempts, analysis=analysis,
                      solutions=solutions, verification=verification, trace=trace)
        return report


def rules_only(profile: Profile, events: list[dict]) -> tuple[dict, dict]:
    findings, actions = [], []
    for e in events:
        rule = profile.rules_by_id[e['type']]
        findings.append({'event_type': e['type'], 'explanation': rule['hypothesis'],
                         'probable_causes': [{'cause': c, 'likelihood': 'unranked', 'reasoning': rule['why'], 'evidence': []}
                                             for c in rule.get('alternatives', [])]})
        actions += [{'priority': len(actions) + i + 1, 'title': t, 'detail': '', 'for_events': [e['type']],
                     'kb_refs': [f"rule:{e['type']}"], 'safety_note': None} for i, t in enumerate(rule.get('checks', []))]
    analysis = {'summary': 'Analiză LLM indisponibilă; sunt afișate doar ipotezele din regulile profilului.',
                'findings': findings, 'correlations': [], 'confidence': 'low', 'llm_used': False}
    return analysis, {'actions': actions, 'dtc_notes': [], 'escalation': '', 'retrieved': [], 'llm_used': False}
