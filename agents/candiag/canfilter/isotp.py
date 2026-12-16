"""Minimal ISO 15765-2 (ISO-TP) receive-side reassembly with normal/fixed addressing, per CAN id."""
from __future__ import annotations
from dataclasses import dataclass

from .parse import Frame


@dataclass
class Message:
    can_id: int
    extended: bool
    t_s: float | None
    payload: bytes


def reassemble(frames: list[Frame]) -> tuple[list[Message], int]:
    """Returns (messages, dropped_segments). Flow-control frames are ignored (they travel on the request id)."""
    messages: list[Message] = []
    pending: dict[int, dict] = {}
    dropped = 0
    for f in frames:
        if not f.data:
            continue
        kind = f.data[0] >> 4
        if kind == 0:  # single frame
            length = f.data[0] & 0x0F
            if length == 0 and len(f.data) > 1:  # CAN FD escape
                length, body = f.data[1], f.data[2:]
            else:
                body = f.data[1:]
            if length == 0 or length > len(body):
                dropped += 1
                continue
            messages.append(Message(f.can_id, f.extended, f.t_s, bytes(body[:length])))
            pending.pop(f.can_id, None)
        elif kind == 1:  # first frame
            if len(f.data) < 3:
                dropped += 1
                continue
            total = ((f.data[0] & 0x0F) << 8) | f.data[1]
            if total < 8:
                dropped += 1
                continue
            pending[f.can_id] = {'total': total, 'buf': bytearray(f.data[2:]), 'sn': 1, 't': f.t_s, 'ext': f.extended}
        elif kind == 2:  # consecutive frame
            st = pending.get(f.can_id)
            if st is None:
                dropped += 1
                continue
            if (f.data[0] & 0x0F) != st['sn']:
                del pending[f.can_id]
                dropped += 1
                continue
            st['sn'] = (st['sn'] + 1) & 0x0F
            st['buf'].extend(f.data[1:])
            if len(st['buf']) >= st['total']:
                messages.append(Message(f.can_id, st['ext'], st['t'], bytes(st['buf'][:st['total']])))
                del pending[f.can_id]
    dropped += len(pending)  # unfinished multi-frame messages
    return messages, dropped
