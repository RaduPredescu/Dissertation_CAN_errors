"""Sentence -> scenario plan. The plan is data (events on signal roles); it never contains frames or bytes.

`heuristic_plan` is a keyword parser that works offline and is the fallback when no LLM is configured. The LLM planner (app.py)
produces the same plan shape. Either way the plan goes through synth.normalise_plan before anything is generated.
"""
from __future__ import annotations
import re

_NUM = r'(\d+(?:[.,]\d+)?)'
_POS = [('fl', r'front[\s-]*left|left[\s-]*front|\bfl\b|\bvl\b'), ('fr', r'front[\s-]*right|right[\s-]*front|\bfr\b|\bvr\b'),
        ('rl', r'rear[\s-]*left|left[\s-]*rear|back[\s-]*left|\brl\b|\bhl\b'), ('rr', r'rear[\s-]*right|right[\s-]*rear|back[\s-]*right|\brr\b|\bhr\b')]


def _f(text: str) -> float:
    return float(text.replace(',', '.'))


def heuristic_plan(text: str) -> tuple[dict, list[str]]:
    t = ' '.join(text.lower().split())
    plan: dict = {'seconds': 12, 'drive': {}, 'events': []}
    notes: list[str] = []
    m = re.search(_NUM + r'\s*(?:km/?h|kph)', t)
    if m:
        plan['drive']['cruise_kmh'] = _f(m.group(1))
    elif re.search(r'\bidl(?:e|ing)\b|stationary|standing still|parked', t) and not re.search(r'while driving|at speed|moving', t):
        plan['drive']['cruise_kmh'] = 0
    m = re.search(r'(?:for|over|during)\s+' + _NUM + r'\s*(?:s|sec|seconds)\b', t)
    if m:
        plan['seconds'] = _f(m.group(1))
    start = 1.0
    m = re.search(r'after\s+' + _NUM + r'\s*(?:s|sec|seconds)\b', t)
    if m:
        start = _f(m.group(1))
    if 'brak' in t:
        plan['drive']['brake_at_s'] = max(plan['seconds'] * 0.6, 6.0)
    wheels = [p for p, rx in _POS if re.search(rx, t)]
    wheel = wheels[0] if wheels else ('all' if re.search(r'all (?:four )?wheels', t) else None)
    ev = plan['events']
    if wheel or re.search(r'wheel[\s-]*speed|abs sensor|wheel sensor', t):
        beh = 'stuck' if re.search(r'\bstuck|frozen|constant', t) else 'intermittent_zero' if re.search(r'intermittent|flicker|on and off|sporadic', t) else 'zero'
        if not re.search(r'drop ?out|stops? transmitting|goes silent|lost communication', t):
            ev.append({'role': 'wheel', 'wheel': wheel or 'all', 'behavior': beh, 'start_s': start, **({'period_s': 1.5, 'duty': 0.4} if beh == 'intermittent_zero' else {})})
    m = re.search(r'drop ?out|stops? transmitting|goes silent|drops off|lost communication|no (?:abs|esp) (?:signal|data)', t)
    if m:  # decide what dropped from the words right around the phrase, not from the whole sentence
        near = t[max(0, m.start() - 35):m.end() + 25]
        role = 'wheel' if re.search(r'\babs\b|\besp\b|wheel|brake', near) else 'engine_rpm' if re.search(r'engine|ecm|ecu|rpm', near) else 'wheel'
        ev.append({'role': role, 'wheel': wheel or 'fl', 'behavior': 'dropout', 'start_s': max(start, plan['seconds'] * 0.4)})
    if re.search(r'overheat|too hot|running hot|coolant', t):
        ev.append({'role': 'coolant_temp', 'behavior': 'ramp_to', 'value': 118, 'start_s': 0, 'duration_s': plan['seconds'] * 0.8})
    if re.search(r'low voltage|battery|voltage (?:drop|sag)|undervoltage|alternator', t):
        ev.append({'role': 'battery_voltage', 'behavior': 'ramp_to', 'value': 10.6, 'start_s': 2, 'duration_s': plan['seconds'] * 0.5})
    if re.search(r'rpm (?:signal|sensor)|tach|crank(?:shaft)? sensor|engine speed (?:signal|sensor)', t) and re.search(r'lost|loss|zero|dead|fail|missing', t):
        ev.append({'role': 'engine_rpm', 'behavior': 'zero', 'start_s': 0})
    elif re.search(r'unstable idle|rough idle|hunting|hunts|misfire|surging|fluctuat', t):
        ev.append({'role': 'engine_rpm', 'behavior': 'oscillate', 'value': 250, 'period_s': 0.8, 'start_s': 0})
        plan['drive'].setdefault('cruise_kmh', 0)
    if not ev:
        notes.append('no fault was recognised in the description, so this is a normal drive')
    return plan, notes
