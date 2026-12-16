"""Finds ECU response ids outside the standard OBD-II windows by pairing tester requests with the answers that follow.

A frame counts as a response only if it arrives shortly after a DTC request (mode 03/07/0A or UDS 19 02) and
carries the matching positive-response service id. Captures without timestamps are not searched.
"""
from __future__ import annotations
from typing import Callable

from .parse import Frame

OBD_REQUEST_SIDS = (0x03, 0x07, 0x0A)
WINDOW_S = 0.5
FUNCTIONAL_REQUEST_ID = 0x7DF
MAX_DISCOVERED = 16


def _expected_response(frame: Frame) -> tuple[int, int | None] | None:
    d = frame.data
    if len(d) >= 3 and d[0] == 0x02 and d[1] in OBD_REQUEST_SIDS:
        return d[1] + 0x40, None
    if len(d) >= 4 and d[0] == 0x03 and d[1] == 0x19 and d[2] == 0x02:
        return 0x59, 0x02
    return None


def _is_positive_response(frame: Frame, sid: int, sub: int | None) -> bool:
    d = frame.data
    if not d:
        return False
    kind = d[0] >> 4
    if kind == 0:  # single frame
        body = d[1:1 + (d[0] & 0x0F)]
    elif kind == 1:  # first frame of a multi-frame response
        body = d[2:]
    else:
        return False
    if not body or body[0] != sid:
        return False
    return sub is None or (len(body) > 1 and body[1] == sub)


def discover_response_ids(frames: list[Frame], is_known: Callable[[Frame], bool]) -> set[int]:
    timed = sorted((f for f in frames if f.t_s is not None), key=lambda f: f.t_s)
    found: set[int] = set()
    for i, req in enumerate(timed):
        expected = _expected_response(req)
        if not expected:
            continue
        sid, sub = expected
        for cand in timed[i + 1:]:
            if cand.t_s - req.t_s > WINDOW_S:
                break
            if cand.can_id in (req.can_id, FUNCTIONAL_REQUEST_ID) or is_known(cand):
                continue
            if _is_positive_response(cand, sid, sub):
                found.add(cand.can_id)
                if len(found) >= MAX_DISCOVERED:
                    return found
    return found
