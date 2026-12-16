"""Diagnostic trouble code (DTC) decoding for OBD-II (SAE J1979 / ISO 15031-5) and UDS ReadDTCInformation (ISO 14229-1)."""
from __future__ import annotations

SYSTEMS = {'P': 'powertrain', 'C': 'chassis', 'B': 'body', 'U': 'network'}

# UDS statusOfDTC bits (ISO 14229-1)
STATUS_BITS = ['testFailed', 'testFailedThisOperationCycle', 'pendingDTC', 'confirmedDTC',
               'testNotCompletedSinceLastClear', 'testFailedSinceLastClear', 'testNotCompletedThisOperationCycle',
               'warningIndicatorRequested']
ACTIVE_MASK = 0b00001101  # testFailed | pendingDTC | confirmedDTC


def dtc_from_bytes(hi: int, lo: int) -> str:
    return f"{'PCBU'[hi >> 6]}{(hi >> 4) & 0x3}{hi & 0xF:X}{lo:02X}"


def classify(code: str) -> dict:
    """SAE-defined ('generic') vs manufacturer-specific, from the second character. Informational only."""
    letter, d = code[0], code[1]
    if letter == 'P':
        scope = {'0': 'generic', '1': 'manufacturer', '2': 'generic'}.get(d)
        if d == '3':
            scope = 'manufacturer' if int(code[2], 16) <= 3 else 'generic'
    else:
        scope = {'0': 'generic', '1': 'manufacturer', '2': 'manufacturer'}.get(d, 'reserved')
    return {'system': SYSTEMS[letter], 'scope': scope}


def status_flags(status: int) -> list[str]:
    return [name for bit, name in enumerate(STATUS_BITS) if status & (1 << bit)]


def decode_obd_list(payload: bytes) -> list[str]:
    """Body of a mode 03/07/0A response (after the SID). ISO 15765-4 inserts a DTC-count byte; tolerate its absence."""
    rest = payload[1:]
    if not rest:
        return []
    count, body = rest[0], rest[1:]
    if count * 2 <= len(body) and all(b in (0x00, 0x55, 0xAA) for b in body[count * 2:]):
        pairs = body[:count * 2]
    else:
        pairs = rest
    return [dtc_from_bytes(pairs[i], pairs[i + 1]) for i in range(0, len(pairs) - 1, 2) if pairs[i] or pairs[i + 1]]


def decode_uds_report(payload: bytes) -> tuple[list[dict], int]:
    """59 02 <availabilityMask> {DTCHigh DTCMid DTCLow status}*  ->  (active records, inactive count)."""
    body = payload[3:]
    out, inactive = [], 0
    for i in range(0, len(body) - 3, 4):
        hi, mid, low, status = body[i:i + 4]
        if not status & ACTIVE_MASK:
            inactive += 1
            continue
        out.append({'code': dtc_from_bytes(hi, mid), 'failure_type_byte': f'{low:02X}', 'status': status_flags(status)})
    return out, inactive
