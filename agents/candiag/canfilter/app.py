"""CAN filter + analysis agent (deterministic).

Keeps only diagnostic responses that carry trouble codes (OBD-II modes 03/07/0A, UDS 0x19 0x02),
reassembles multi-frame ISO-TP messages and converts them to DTC strings such as P0133.
All other bus traffic is discarded. No LLM is involved.
"""
from __future__ import annotations
from collections import OrderedDict

from fastapi import HTTPException
from pydantic import BaseModel, Field

from ..common.car import Car
from ..common.service import create_app
from .descriptions import DESCRIPTIONS
from .discover import discover_response_ids
from .dtc import classify, decode_obd_list, decode_uds_report
from .isotp import Message, reassemble
from .parse import FrameParseError, parse_frame

app = create_app('canfilter')

OBD_SIDS = {0x43: 'stored', 0x47: 'pending', 0x4A: 'permanent'}
MAX_FRAMES = 20000
ECU_HINTS = {0x7E8: 'engine control module (typical)', 0x7E9: 'transmission control module (typical)'}


class FilterRequest(BaseModel):
    car: Car
    frames: list[str | dict] = Field(default_factory=list, max_length=MAX_FRAMES)
    candump: str | None = Field(default=None, max_length=2_000_000)
    extra_response_ids: list[int] = Field(default_factory=list, max_length=32)


def is_diag_response(can_id: int, extended: bool, extra: set[int]) -> bool:
    if can_id in extra:
        return True
    if not extended:
        return 0x7E8 <= can_id <= 0x7EF
    return (can_id & 0xFFFFFF00) == 0x18DAF100  # ISO 15765-4 29-bit physical responses to the tester


def ecu_label(can_id: int, extended: bool) -> str:
    if extended:
        return f'ECU source address 0x{can_id & 0xFF:02X}'
    return ECU_HINTS.get(can_id, f'ECU response id 0x{can_id:03X}')


def decode_message(msg: Message) -> tuple[list[dict], list[str], int]:
    """-> (records, notes, inactive_count)."""
    p = msg.payload
    sid = p[0]
    base = {'ecu_id': f'0x{msg.can_id:X}', 'ecu': ecu_label(msg.can_id, msg.extended), 't_s': msg.t_s,
            'payload_hex': p.hex().upper()}
    if sid in OBD_SIDS:
        return [{**base, 'code': c, 'service': f'obd_{OBD_SIDS[sid]}', 'status': []} for c in decode_obd_list(p)], [], 0
    if sid == 0x59 and len(p) >= 3 and p[1] == 0x02:
        recs, inactive = decode_uds_report(p)
        return [{**base, **r, 'service': 'uds_report_dtc_by_status_mask'} for r in recs], [], inactive
    if sid == 0x7F and len(p) >= 3 and p[1] in (0x03, 0x07, 0x0A, 0x19):
        return [], [f"{base['ecu']} rejected the DTC request (service 0x{p[1]:02X}, negative response code 0x{p[2]:02X})"], 0
    return [], [], 0


def filter_frames(req: FilterRequest) -> dict:
    raw: list = list(req.frames)
    comment_lines = 0
    if req.candump:
        for ln in req.candump.splitlines():
            stripped = ln.strip()
            if not stripped:
                continue
            if stripped.startswith(('//', '#', '\\\\')):  # annotations / file path headers in shared logs
                comment_lines += 1
                continue
            raw.append(ln)
    if not raw:
        raise HTTPException(status_code=422, detail='provide frames or candump')
    if len(raw) > MAX_FRAMES:
        raise HTTPException(status_code=413, detail=f'too many frames (max {MAX_FRAMES})')
    parsed, bad = [], []
    for item in raw:
        try:
            parsed.append(parse_frame(item))
        except FrameParseError as exc:
            bad.append(str(exc))
    if not parsed:
        raise HTTPException(status_code=422, detail=f'no frame could be parsed (e.g. {bad[0]})')

    extra = set(req.extra_response_ids)
    discovered = discover_response_ids(parsed, lambda g: is_diag_response(g.can_id, g.extended, extra))
    extra |= discovered
    diag = [f for f in parsed if is_diag_response(f.can_id, f.extended, extra)]
    messages, dropped = reassemble(diag)

    codes: OrderedDict[str, dict] = OrderedDict()
    notes: list[str] = []
    inactive_total = records_total = 0
    for msg in messages:
        records, msg_notes, inactive = decode_message(msg)
        notes += [n for n in msg_notes if n not in notes]
        inactive_total += inactive
        for r in records:
            records_total += 1
            entry = codes.setdefault(r['code'], {
                'code': r['code'], **classify(r['code']), 'description': DESCRIPTIONS.get(r['code']), 'ecus': [], 'services': [], 'status': [],
                'failure_type_bytes': [], 'occurrences': 0, 'first_seen_s': r['t_s'], 'evidence': []})
            entry['occurrences'] += 1
            if len(entry['evidence']) < 3:
                entry['evidence'].append({'ecu_id': r['ecu_id'], 't_s': r['t_s'], 'service': r['service'], 'payload_hex': r['payload_hex']})
            for key, val in (('ecus', r['ecu']), ('services', r['service'])):
                if val not in entry[key]:
                    entry[key].append(val)
            for s in r.get('status', []):
                if s not in entry['status']:
                    entry['status'].append(s)
            ftb = r.get('failure_type_byte')
            if ftb and ftb not in entry['failure_type_bytes']:
                entry['failure_type_bytes'].append(ftb)
    return {
        'car': req.car.model_dump(),
        'codes': list(codes.values()),
        'notes': notes,
        'stats': {'frames_received': len(raw), 'frames_unparseable': len(bad), 'comment_lines_ignored': comment_lines, 'discovered_response_ids': [f'0x{i:X}' for i in sorted(discovered)], 'frames_discarded_non_diagnostic': len(parsed) - len(diag),
                  'diagnostic_frames': len(diag), 'messages_reassembled': len(messages), 'segments_dropped': dropped,
                  'dtc_records': records_total, 'inactive_dtcs_ignored': inactive_total},
        'limitations': ['Only normal/fixed ISO-TP addressing is handled.',
                        'ECU ids outside the standard OBD-II windows are found only when a timestamped tester request precedes the answer within 0.5 s; otherwise pass extra_response_ids.',
                        'UDS 3-byte DTCs are rendered in SAE format; manufacturer-specific 5-digit codes are not translated.'],
    }


@app.post('/v1/run')
def run(req: FilterRequest):
    return filter_frames(req)
