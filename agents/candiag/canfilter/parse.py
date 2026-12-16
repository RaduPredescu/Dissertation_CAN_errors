"""Parsing of CAN frames supplied as candump text lines or JSON objects."""
from __future__ import annotations
import re
from dataclasses import dataclass

MAX_FRAME_BYTES = 64

_LOG = re.compile(r'^\(\s*(?P<ts>[\d.]+)\s*\)\s+\S+\s+(?P<id>[0-9A-Fa-f]{1,8})(?P<sep>##?)(?P<data>R\d?|[0-9A-Fa-f]*)$')
_BARE = re.compile(r'^(?P<id>[0-9A-Fa-f]{1,8})(?P<sep>##?)(?P<data>R\d?|[0-9A-Fa-f]*)$')
_ELM = re.compile(r'^(?P<id>[0-9A-Fa-f]{3}|[0-9A-Fa-f]{8})\s+(?P<data>(?:[0-9A-Fa-f]{2}\s*)+)$')  # ELM327 with AT H1
_SPACED = re.compile(r'^\S+\s+(?P<id>[0-9A-Fa-f]{1,8})\s+\[\d+\]\s+(?P<data>(?:[0-9A-Fa-f]{2}\s*)*)$')


@dataclass(frozen=True)
class Frame:
    t_s: float | None
    can_id: int
    data: bytes
    extended: bool
    rtr: bool = False


class FrameParseError(ValueError):
    pass


def _build(ts, id_text: str, data_hex: str, fd_flags: bool = False, extended: bool | None = None) -> Frame:
    if data_hex.startswith('R'):  # remote transmission request: carries no data
        can_id = int(id_text, 16)
        return Frame(float(ts) if ts is not None else None, can_id, b'', len(id_text) > 3 or can_id > 0x7FF, rtr=True)
    if fd_flags:  # candump '##' format: first nibble is the FD flags
        if not data_hex:
            raise FrameParseError('missing FD flags nibble')
        data_hex = data_hex[1:]
    if len(data_hex) % 2:
        raise FrameParseError('odd number of hex digits')
    data = bytes.fromhex(data_hex)
    if len(data) > MAX_FRAME_BYTES:
        raise FrameParseError('payload too long')
    can_id = int(id_text, 16)
    if extended is None:
        extended = len(id_text) > 3 or can_id > 0x7FF
    if can_id > 0x1FFFFFFF:
        raise FrameParseError('CAN id out of range')
    return Frame(float(ts) if ts is not None else None, can_id, data, extended)


def parse_frame(item) -> Frame:
    """Accepts '(ts) can0 7E8#0643...', '7E8#0643...', 'can0 7E8 [8] 06 43 ...', '7E8 06 43 ...' (ELM327 AT H1) or {id|can_id, data|data_hex, t_s?}."""
    if isinstance(item, str):
        line = item.split('//', 1)[0].strip()  # logs often carry trailing '// note' annotations
        for rx in (_LOG, _BARE):
            m = rx.match(line)
            if m:
                return _build(m.groupdict().get('ts'), m['id'], m['data'], fd_flags=m['sep'] == '##')
        m = _SPACED.match(line)
        if m:
            return _build(None, m['id'], ''.join(m['data'].split()))
        m = _ELM.match(line)
        if m:
            return _build(None, m['id'], ''.join(m['data'].split()))
        raise FrameParseError(f'unrecognized frame line: {line[:60]!r}')
    if isinstance(item, dict):
        raw_id = item.get('id', item.get('can_id'))
        raw_data = item.get('data', item.get('data_hex'))
        if raw_id is None or raw_data is None:
            raise FrameParseError("frame object needs 'id' and 'data'")
        if isinstance(raw_id, int):
            id_text, ext = f'{raw_id:X}', raw_id > 0x7FF
        else:
            id_text = str(raw_id).lower().removeprefix('0x').upper()
            if not re.fullmatch(r'[0-9A-F]{1,8}', id_text):
                raise FrameParseError('bad id')
            ext = None
        if isinstance(raw_data, list):
            if not all(isinstance(b, int) and 0 <= b <= 255 for b in raw_data):
                raise FrameParseError('data list must contain bytes')
            data_hex = bytes(raw_data).hex()
        else:
            data_hex = ''.join(str(raw_data).split()).removeprefix('0x')
            if not re.fullmatch(r'[0-9A-Fa-f]*', data_hex):
                raise FrameParseError('data is not hex')
        ts = item.get('t_s', item.get('timestamp'))
        return _build(ts, id_text, data_hex, extended=ext)
    raise FrameParseError(f'unsupported frame type: {type(item).__name__}')
