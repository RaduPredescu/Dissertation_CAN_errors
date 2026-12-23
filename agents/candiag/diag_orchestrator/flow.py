"""Diagnosis flow.

  car + CAN frames -> canfilter -> vehicle -> [forum-a || forum-b  ||  signals (optional)] -> validator -> formatter
                           \\__ codes missing or unresolved -> symptoms (questions) -> [client answers] -> symptoms (solve) -> validator -> formatter

The symptoms branch needs a second client request, so unresolved work is parked in an in-memory session.
Sessions are per-replica: run the orchestrator with one replica, or swap SessionStore for a shared store (e.g. Redis).
"""
from __future__ import annotations
import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx

from ..common.a2a import A2AError, CardCache, SyncToAsyncTransport, call_skill_sync

# Agent operations that can also travel over A2A: (agent, its /v1 path) -> skill id. Same payloads and results either way.
SKILLS = {('vehicle', '/v1/run'): 'resolve_vehicle', ('vehicle', '/v1/generate'): 'generate_frames', ('signals', '/v1/run'): 'analyse_signals'}
A2A_CAPABLE = frozenset(a for a, _ in SKILLS)
log = logging.getLogger('flow')


def parse_a2a_agents(value: str | None) -> frozenset[str]:
    """'vehicle,signals' -> the agents the orchestrator calls over A2A. Empty means plain HTTP everywhere."""
    names = {x.strip() for x in (value or '').split(',') if x.strip()}
    for unknown in sorted(names - A2A_CAPABLE):
        log.warning('A2A_AGENTS names %r, which has no A2A skills; it keeps using HTTP', unknown)
    return frozenset(names & A2A_CAPABLE)


AGENTS = ('canfilter', 'forum-a', 'forum-b', 'symptoms', 'validator', 'formatter')
LLM_AGENTS = ('forum-a', 'forum-b', 'symptoms', 'validator', 'vehicle', 'signals', 'scenario')


def vehicle_note(v: dict) -> str:
    """One plain sentence for the report; wording follows the agent's `status` so unverified matches are never presented as verified."""
    m, dbc = v.get('matched') or {}, (v.get('dbc') or {}).get('name')
    listed = f'{m.get("make")} {m.get("model")} {m.get("year_from")}-{m.get("year_to")}' if m else ''
    status = v.get('status')
    if status == 'verified':
        return f'Vehicle profile: {listed} matches platform {v["platform"]} (signal map {dbc}).'
    if status in ('year_outside_listed_range', 'model_only', 'llm_suggested'):
        extra = ' Unverified candidate signal map(s): ' + ', '.join(c['dbc'] for c in v['candidates']) + '.' if v.get('candidates') else ''
        return f'Vehicle profile: closest known platform is {v["platform"]} ({listed}, signal map {dbc}), but it is NOT verified for this car.{extra}'
    return 'Vehicle profile: no known signal map for this car; only standard diagnostic codes were decoded.'


class AgentError(RuntimeError):
    def __init__(self, agent: str, status: int | None, detail: str):
        super().__init__(f'{agent} failed ({status}): {detail}')
        self.agent, self.status, self.detail = agent, status, detail


class SessionNotFound(KeyError):
    pass


class SessionClosed(RuntimeError):
    pass


class UnknownQuestion(ValueError):
    pass


class SessionStore:
    def __init__(self, ttl_s: float = 1800, max_sessions: int = 500):
        self.ttl_s, self.max_sessions = ttl_s, max_sessions
        self._data: dict[str, dict] = {}
        self._lock = threading.Lock()

    def _purge(self):
        now = time.monotonic()
        for sid in [k for k, v in self._data.items() if now - v['touched'] > self.ttl_s]:
            del self._data[sid]
        while len(self._data) >= self.max_sessions:
            del self._data[min(self._data, key=lambda k: self._data[k]['touched'])]

    def create(self, state: dict) -> str:
        with self._lock:
            self._purge()
            sid = uuid.uuid4().hex
            self._data[sid] = {**state, 'touched': time.monotonic(), 'done': False}
            return sid

    def get(self, sid: str) -> dict:
        with self._lock:
            self._purge()
            if sid not in self._data:
                raise SessionNotFound(sid)
            self._data[sid]['touched'] = time.monotonic()
            return self._data[sid]


def overall_verdict(items: list[dict], issues: list[dict]) -> str:
    resolved = [i for i in items if i['status'] == 'resolved']
    if not resolved:
        return 'fail'
    clean = len(resolved) == len(items) and not any(i['severity'] == 'warning' for i in issues)
    return 'pass' if clean else 'pass_with_warnings'


class DiagFlow:
    def __init__(self, urls: dict[str, str], transport: httpx.BaseTransport | None = None, timeout_s: float = 180.0,
                 sessions: SessionStore | None = None, a2a_agents: frozenset[str] | set[str] = frozenset()):
        self.urls, self.transport, self.timeout_s = urls, transport, timeout_s
        self.sessions = sessions or SessionStore()
        self.a2a_agents = frozenset(a2a_agents)
        self._cards = CardCache()

    def invoke(self, agent: str, path: str, body: dict, rid: str, trace: list[dict]) -> dict:
        """One agent operation: over A2A when that agent is enabled for it, otherwise over its /v1 endpoint."""
        skill = SKILLS.get((agent, path))
        if skill and agent in self.a2a_agents:
            return self._call_a2a(agent, skill, body, rid, trace)
        return self._call(agent, path, body, rid, trace)

    def _call_a2a(self, agent: str, skill: str, body: dict, rid: str, trace: list[dict]) -> dict:
        start = time.perf_counter()
        status = None
        try:
            out = call_skill_sync(self.urls[agent], skill, body, timeout_s=self.timeout_s, cards=self._cards, request_id=rid,
                                  transport=SyncToAsyncTransport(self.transport) if self.transport else None)
            status = 200
            return out
        except A2AError as exc:
            status = exc.status
            raise AgentError(agent, exc.status, exc.detail[:500]) from exc
        finally:
            trace.append({'agent': agent, 'path': f'a2a:{skill}', 'protocol': 'a2a', 'status': status, 'ms': round((time.perf_counter() - start) * 1000)})

    def _call(self, agent: str, path: str, body: dict, rid: str, trace: list[dict]) -> dict:
        start = time.perf_counter()
        status = None
        try:
            with httpx.Client(timeout=self.timeout_s, transport=self.transport) as c:
                r = c.post(f'{self.urls[agent].rstrip("/")}{path}', json=body, headers={'x-request-id': rid})
            status = r.status_code
            if r.status_code >= 400:
                try:
                    detail = r.json().get('detail', r.text)
                except ValueError:
                    detail = r.text
                raise AgentError(agent, r.status_code, str(detail)[:500])
            return r.json()
        except httpx.TransportError as exc:
            raise AgentError(agent, None, f'unreachable: {exc}') from exc
        finally:
            trace.append({'agent': agent, 'path': path, 'protocol': 'http', 'status': status, 'ms': round((time.perf_counter() - start) * 1000)})

    def _vehicle(self, car: dict, rid: str, trace: list[dict]) -> dict | None:
        """Optional step: only runs when a vehicle agent is configured; a failure never blocks the diagnosis."""
        if 'vehicle' not in self.urls:
            return None
        try:
            return self.invoke('vehicle', '/v1/run', {'car': car}, rid, trace)
        except AgentError:
            return None

    def _signals(self, cf: dict, vehicle: dict | None, frames: list, candump: str | None, language: str, rid: str, trace: list[dict]) -> dict | None:
        """Optional step: interpret the non-diagnostic traffic with the vehicle's signal map. A failure never blocks the diagnosis."""
        dbc = ((vehicle or {}).get('dbc') or {}).get('name')
        if 'signals' not in self.urls or not dbc:
            return None
        body = {'car': cf['car'], 'dbc': dbc, 'trusted': bool(vehicle.get('trusted')), 'language': language, 'frames': frames, 'candump': candump,
                'codes': [{'code': c['code'], 'description': c.get('description')} for c in cf['codes']]}
        try:
            return self.invoke('signals', '/v1/run', body, rid, trace)
        except AgentError:
            return None

    def status(self) -> dict:
        """Readiness of every agent plus a live LLM call for the LLM agents (verifies key, URL and model alias)."""
        def probe(agent: str) -> tuple[str, dict]:
            base, out = self.urls[agent].rstrip('/'), {'ready': False}
            try:
                with httpx.Client(timeout=min(self.timeout_s, 60), transport=self.transport) as c:
                    r = c.get(f'{base}/readyz')
                    out['ready'] = r.status_code == 200
                    if not out['ready']:
                        out['reason'] = (r.json().get('reason') if r.headers.get('content-type', '').startswith('application/json') else r.text)[:300]
                    elif agent in LLM_AGENTS:
                        out['llm'] = c.get(f'{base}/v1/llm-check').json()
                    if out['ready'] and agent in self.a2a_agents:  # discovery works and the agent offers what we call
                        card = c.get(f'{base}/.well-known/agent-card.json')
                        offered = sorted(s['id'] for s in card.json().get('skills', [])) if card.status_code == 200 else []
                        needed = sorted(s for (a, _), s in SKILLS.items() if a == agent)
                        out['a2a'] = {'ok': all(s in offered for s in needed), 'skills': offered}
            except (httpx.HTTPError, ValueError) as exc:
                out['reason'] = f'unreachable: {exc}'
            return agent, out

        with ThreadPoolExecutor(max_workers=len(self.urls)) as pool:
            agents = dict(pool.map(probe, self.urls))
        ok = all(a['ready'] and a.get('llm', {}).get('ok', True) and a.get('a2a', {}).get('ok', True) for a in agents.values())
        return {'ok': ok, 'agents': agents}

    def _workshops(self, ctx: dict, rid: str, trace: list[dict]) -> dict | None:
        """Last resort when no solution was found: nearby workshops. Optional agent; a failure never blocks the answer."""
        if 'workshops' not in self.urls:
            return None
        try:
            return self._call('workshops', '/v1/run', {'car': ctx['car'], 'location': ctx.get('location'), 'now': ctx.get('client_time'),
                                                       'language': ctx['language']}, rid, trace)
        except AgentError as exc:
            return {'status': 'unavailable', 'detail': exc.detail[:120], 'workshops': []}

    def _format(self, kind: str, ctx: dict, rid: str, trace: list[dict], items, issues, questions=None, session_id=None, workshops=None) -> dict:
        out = self._call('formatter', '/v1/run', {
            'kind': kind, 'car': ctx['car'], 'language': ctx['language'], 'codes': ctx['codes'],
            'canfilter_notes': ctx['notes'], 'items': items, 'issues': issues, 'verdict': overall_verdict(items, issues),
            'questions': questions or [], 'session_id': session_id, 'workshops': workshops, 'signals': ctx.get('signals')}, rid, trace)
        status = {'result': 'complete', 'needs_input': 'needs_input', 'no_solution': 'no_solution'}[kind]
        return {'request_id': rid, 'status': status, 'session_id': session_id, 'schema_version': out['schema_version'],
                'page': out['page'], 'html': out['html'], 'vehicle': ctx.get('vehicle'), 'signals': ctx.get('signals'), 'workshops': workshops, 'trace': trace}

    def diagnose(self, car: dict, frames: list, candump: str | None, language: str, extra_response_ids: list[int] | None = None,
                 location: dict | None = None, client_time: str | None = None) -> dict:
        rid, trace = uuid.uuid4().hex[:12], []
        cf = self._call('canfilter', '/v1/run', {'car': car, 'frames': frames, 'candump': candump, 'extra_response_ids': extra_response_ids or []}, rid, trace)
        codes = [{**{k: c[k] for k in ('code', 'system', 'scope')}, 'description': c.get('description')} for c in cf['codes']]
        vehicle = self._vehicle(cf['car'], rid, trace)
        sig_pool = ThreadPoolExecutor(max_workers=1)  # decodes the other bus traffic while the forum agents research
        sig_future = sig_pool.submit(self._signals, cf, vehicle, frames, candump, language, rid, trace)
        ctx = {'car': cf['car'], 'language': language, 'codes': cf['codes'], 'vehicle': vehicle, 'location': location, 'client_time': client_time,
               'notes': cf['notes'] + ([vehicle_note(vehicle)] if vehicle else [])}
        items: list[dict] = []
        issues: list[dict] = []
        if codes:
            body = {'car': cf['car'], 'codes': codes, 'language': language}
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = {a: pool.submit(self._call, a, '/v1/run', body, rid, trace) for a in ('forum-a', 'forum-b')}
            results = []
            for agent, fut in futures.items():
                try:
                    results.append(fut.result())
                except AgentError as exc:
                    issues.append({'severity': 'warning', 'code': 'agent_failed', 'key': None, 'agent': agent,
                                   'message': f'{agent} did not respond ({exc.detail[:120]}); results come from the other forum agent only'})
            if not results:
                raise AgentError('forum-a+forum-b', None, '; '.join(i['message'] for i in issues))
            val = self._call('validator', '/v1/run', {'car': cf['car'], 'codes': codes, 'mode': 'codes', 'results': results,
                                                      'language': language}, rid, trace)
            items, issues = val['items'], issues + val['issues']
        ctx['signals'] = sig_future.result()
        sig_pool.shutdown(wait=False)
        resolved_keys = {i['key'] for i in items if i['status'] == 'resolved'}
        unresolved = [c for c in codes if c['code'] not in resolved_keys]
        if codes and not unresolved:
            return self._format('result', ctx, rid, trace, items, issues)
        qs = self._call('symptoms', '/v1/questions', {'car': cf['car'], 'codes': unresolved, 'language': language}, rid, trace)
        sid = self.sessions.create({'ctx': ctx, 'items': items, 'issues': issues, 'unresolved': unresolved,
                                    'questions': qs['questions'], 'final': None})
        response = self._format('needs_input', ctx, rid, trace, items, issues, qs['questions'], sid)
        self.sessions.get(sid)['last'] = response
        return response

    def answer(self, session_id: str, answers: list[dict], free_text: str | None) -> dict:
        s = self.sessions.get(session_id)
        if s['done']:
            raise SessionClosed(session_id)
        by_id = {q['id']: q['text'] for q in s['questions']}
        unknown = [a['question_id'] for a in answers if a['question_id'] not in by_id]
        if unknown:
            raise UnknownQuestion(', '.join(unknown))
        rid, trace = uuid.uuid4().hex[:12], []
        ctx = s['ctx']
        sym = self._call('symptoms', '/v1/run', {
            'car': ctx['car'], 'codes': s['unresolved'], 'language': ctx['language'], 'free_text': free_text,
            'answers': [{'question': by_id[a['question_id']], 'answer': a['answer']} for a in answers]}, rid, trace)
        val = self._call('validator', '/v1/run', {'car': ctx['car'], 'codes': [], 'mode': 'symptoms', 'results': [sym],
                                                  'language': ctx['language']}, rid, trace)
        items = s['items'] + val['items']
        issues = s['issues'] + val['issues']
        any_resolved = any(i['status'] == 'resolved' for i in items)
        symptoms_solved = any(i['topic_type'] == 'symptoms' and i['status'] == 'resolved' for i in val['items'])
        workshops = None if symptoms_solved else self._workshops(ctx, rid, trace)  # nothing found online: point to a workshop
        response = self._format('result' if any_resolved else 'no_solution', ctx, rid, trace, items, issues, workshops=workshops)
        s['done'], s['last'] = True, response
        return response
