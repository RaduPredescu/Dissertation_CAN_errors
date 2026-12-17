"""Evaluate an OpenStreetMap `opening_hours` value for a given local time. Handles the common subset only.

Supported: 24/7, weekday ranges/lists (Mo-Fr, Sa,Su), one or more time ranges per rule (08:00-12:00,13:00-17:00), `off`/`closed`,
overnight ranges, later rules overriding earlier ones. Anything else (public holidays are ignored; months, weeks, sunrise,
conditions, comments) returns None = unknown, never a guess.
"""
from __future__ import annotations
import re
from datetime import datetime

DAYS = ['Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa', 'Su']
_TIME = r'(?:[01]?\d|2[0-4]):[0-5]\d'
_RANGE = re.compile(rf'^({_TIME})-({_TIME})$')
_DAYSPEC = re.compile(r'^(?:Mo|Tu|We|Th|Fr|Sa|Su)(?:-(?:Mo|Tu|We|Th|Fr|Sa|Su))?(?:,(?:Mo|Tu|We|Th|Fr|Sa|Su)(?:-(?:Mo|Tu|We|Th|Fr|Sa|Su))?)*$')


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(':')
    return int(h) * 60 + int(m)


def _days(spec: str) -> list[int]:
    out: list[int] = []
    for part in spec.split(','):
        if '-' in part:
            a, b = (DAYS.index(x) for x in part.split('-'))
            out += list(range(a, b + 1)) if a <= b else list(range(a, 7)) + list(range(0, b + 1))
        else:
            out.append(DAYS.index(part))
    return out


def parse(value: str) -> list[list[tuple[int, int]]] | None:
    """-> per weekday (Mo=0) a list of (start_min, end_min) intervals; end may exceed 1440 for overnight. None = not understood."""
    value = (value or '').strip()
    if not value:
        return None
    if value == '24/7':
        return [[(0, 1440)] for _ in range(7)]
    week: list[list[tuple[int, int]]] = [[] for _ in range(7)]
    for rule in (r.strip() for r in value.split(';')):
        if not rule:
            continue
        if re.search(r'\bPH\b|\bSH\b', rule):  # holiday rules cannot be evaluated without a holiday calendar: ignore this rule
            continue
        tokens = rule.split(None, 1)
        if _DAYSPEC.match(tokens[0]):
            days, rest = _days(tokens[0]), (tokens[1].strip() if len(tokens) > 1 else '')
        else:
            days, rest = list(range(7)), rule
        if rest.lower() in ('off', 'closed'):
            for d in days:
                week[d] = []
            continue
        intervals = []
        for chunk in rest.split(','):
            m = _RANGE.match(chunk.strip())
            if not m:
                return None
            start, end = _minutes(m.group(1)), _minutes(m.group(2))
            if end <= start:
                end += 1440
            intervals.append((start, end))
        if not intervals:
            return None
        for d in days:
            week[d] = intervals
    return week


def is_open(value: str, now: datetime) -> bool | None:
    week = parse(value)
    if week is None:
        return None
    day, minute = now.weekday(), now.hour * 60 + now.minute
    if any(s <= minute < e for s, e in week[day]):
        return True
    prev = (day - 1) % 7  # overnight spill-over from yesterday
    return any(e > 1440 and minute < e - 1440 for _, e in week[prev])
