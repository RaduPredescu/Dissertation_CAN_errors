"""Diagnostic-session simulator: a workshop tester reads trouble codes from the simulated Tiguan.

For each scenario it takes the faults the simulator's visible-telemetry detector finds, assigns them to ECUs
and replays what a tester + ECUs would exchange on the bus: OBD-II functional requests (modes 03/07/0A on 0x7DF),
UDS ReadDTCInformation (0x19 0x02) to individual ECUs, ISO-TP multi-frame responses with flow control, and the
normal bus traffic already produced for the scenario. Only NEW files are written:

  output/observations/<scenario>/diag_candump.log   candump -L text, what an analyst would capture
  output/evaluation/<scenario>/expected_dtcs.json   evaluation-only ground truth

Synthetic data: codes marked 'illustrative' are not read from a real Tiguan; ECU request/response IDs other than the
OBD-II 0x7E0-0x7EF range are illustrative too. Never replay these frames onto a real vehicle bus.
"""
from __future__ import annotations
import argparse
import json
import random
from dataclasses import dataclass
from pathlib import Path

from .detector import infer_events
from .runner import EVAL_ROOT, OBS_ROOT
from .scenarios import DT, DURATION, SCENARIOS, vehicle_state

BASE_EPOCH = 1700000000.0
IFACE = 'vcan0'
SESSION_START_S = 51.0
PAD_REQUEST, PAD_RESPONSE = 0x00, 0x55
UDS_STATUS_MASK = 0x08  # confirmedDTC
STATUS_CONFIRMED = 0x09  # testFailed | confirmedDTC
VEHICLE = {'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2025, 'generation': 'III (CT)', 'engine': '2.0 TDI',
           'transmission': 'DSG', 'drivetrain': '4MOTION'}


@dataclass(frozen=True)
class Ecu:
    key: str
    name: str
    request_id: int
    response_id: int
    obd: bool  # answers OBD-II functional requests on 0x7DF
    addressing: str  # 'obd2_standard' or 'illustrative'


ECUS = {e.key: e for e in [
    Ecu('engine', '01 Engine Electronics', 0x7E0, 0x7E8, True, 'obd2_standard'),
    Ecu('transmission', '02 Auto Trans', 0x7E1, 0x7E9, True, 'obd2_standard'),
    Ecu('awd', '22 AWD Electronics', 0x7E2, 0x7EA, False, 'illustrative'),
    Ecu('abs', '03 Brake Electronics', 0x713, 0x77D, False, 'illustrative'),
]}


@dataclass(frozen=True)
class DtcSpec:
    code: str
    ecu: str
    lifecycle: str  # 'confirmed' -> mode 03 + UDS mask 0x08; 'pending' -> mode 07 only
    assignment: str  # 'sae_generic' | 'illustrative'


EVENT_DTCS = {
    'ABS_FR_SIGNAL_LOSS': DtcSpec('C101B', 'abs', 'confirmed', 'illustrative'),
    'ABS_FR_IMPLAUSIBLE': DtcSpec('C101B', 'abs', 'confirmed', 'illustrative'),
    'DPF_DIFFERENTIAL_PRESSURE_HIGH': DtcSpec('P2463', 'engine', 'pending', 'sae_generic'),
    'EGR_FLOW_MISMATCH': DtcSpec('P0401', 'engine', 'confirmed', 'sae_generic'),
    'DSG_OIL_TEMPERATURE_HIGH': DtcSpec('P0218', 'transmission', 'confirmed', 'sae_generic'),
    'AWD_COUPLING_UNDERRESPONSE': DtcSpec('P1800', 'awd', 'confirmed', 'illustrative'),
    'SYSTEM_VOLTAGE_LOW': DtcSpec('P0562', 'engine', 'confirmed', 'sae_generic'),
    'ABS_ECU_TIMEOUT': DtcSpec('U0121', 'engine', 'confirmed', 'sae_generic'),
}


def encode_dtc(code: str) -> bytes:
    letter = 'PCBU'.index(code[0])
    return bytes([(letter << 6) | (int(code[1]) << 4) | int(code[2], 16), int(code[3:5], 16)])


def _pad(data: list[int] | bytes, fill: int) -> bytes:
    return bytes(data) + bytes([fill]) * (8 - len(data))


def iso_tp_frames(payload: bytes, fill: int) -> tuple[list[bytes], bool]:
    """-> (frames, multi_frame). First frame of a multi-frame message is followed by a tester flow control."""
    if len(payload) <= 7:
        return [_pad([len(payload)] + list(payload), fill)], False
    n = len(payload)
    frames = [bytes([0x10 | (n >> 8), n & 0xFF]) + payload[:6]]
    for sn, i in enumerate(range(6, n, 7), start=1):
        chunk = payload[i:i + 7]
        frames.append(_pad([0x20 | (sn & 0x0F)] + list(chunk), fill))
    return frames, True


def dtcs_for_scenario(scenario: str, session_start_s: float = SESSION_START_S) -> tuple[list[DtcSpec], set[str], list[dict]]:
    states = [vehicle_state(i * DT, scenario) for i in range(int(DURATION / DT) + 1)]
    events = [e for e in infer_events(states) if e['t_s'] <= session_start_s]
    specs: dict[tuple[str, str], DtcSpec] = {}
    for e in events:
        spec = EVENT_DTCS[e['type']]
        specs.setdefault((spec.code, spec.ecu), spec)
    at_session = states[min(int(session_start_s / DT), len(states) - 1)]
    offline = set() if at_session['abs_online'] else {'abs'}
    return list(specs.values()), offline, events


def build_session(scenario: str, specs: list[DtcSpec], offline: set[str], start_s: float = SESSION_START_S) -> list[tuple[float, int, bytes]]:
    rng = random.Random(f'diag-{scenario}')
    out: list[tuple[float, int, bytes]] = []

    def send_response(t: float, ecu: Ecu, payload: bytes) -> float:
        frames, multi = iso_tp_frames(payload, PAD_RESPONSE)
        t += rng.uniform(0.008, 0.030)
        out.append((t, ecu.response_id, frames[0]))
        if multi:
            t += rng.uniform(0.001, 0.003)
            out.append((t, ecu.request_id, _pad([0x30, 0x00, 0x00], PAD_REQUEST)))  # tester: clear to send
            for f in frames[1:]:
                t += 0.001
                out.append((t, ecu.response_id, f))
        return t

    def codes_for(ecu: Ecu, lifecycle: str) -> list[DtcSpec]:
        return sorted((s for s in specs if s.ecu == ecu.key and s.lifecycle == lifecycle), key=lambda s: s.code)

    t = start_s
    for sid, lifecycle in ((0x03, 'confirmed'), (0x07, 'pending'), (0x0A, 'permanent')):
        out.append((t, 0x7DF, _pad([0x02, sid], PAD_REQUEST)))
        for ecu in sorted((e for e in ECUS.values() if e.obd and e.key not in offline), key=lambda e: e.response_id):
            found = codes_for(ecu, lifecycle)
            payload = bytes([sid + 0x40, len(found)]) + b''.join(encode_dtc(s.code) for s in found)
            send_response(t, ecu, payload)
        t += 0.4
    for ecu in ECUS.values():
        out.append((t, ecu.request_id, _pad([0x03, 0x19, 0x02, UDS_STATUS_MASK], PAD_REQUEST)))
        if ecu.key not in offline:
            records = b''.join(encode_dtc(s.code) + bytes([0x00, STATUS_CONFIRMED]) for s in codes_for(ecu, 'confirmed'))
            send_response(t, ecu, bytes([0x59, 0x02, 0xFF]) + records)
        t += 0.25
    return sorted(out)


def _line(t: float, can_id: int, data: bytes) -> str:
    return f'({BASE_EPOCH + t:.6f}) {IFACE} {can_id:03X}#{data.hex().upper()}\n'


def _ts(line: str) -> float:
    return float(line[1:line.index(')')])


def run_diag_scenario(scenario: str, obs_root: Path = OBS_ROOT, eval_root: Path = EVAL_ROOT,
                      session_start_s: float = SESSION_START_S) -> dict:
    if scenario not in SCENARIOS:
        raise ValueError(f'unknown scenario: {scenario}')
    base = obs_root / scenario / 'candump.log'
    if not base.is_file():
        raise FileNotFoundError(f'{base} not found; run `python -m tiguan_sim --scenario {scenario}` first')
    specs, offline, _ = dtcs_for_scenario(scenario, session_start_s)
    session = build_session(scenario, specs, offline, session_start_s)
    diag_lines = [_line(t, i, d) for t, i, d in session]
    merged = sorted(base.read_text(encoding='utf-8').splitlines(keepends=True) + diag_lines, key=_ts)
    (obs_root / scenario / 'diag_candump.log').write_text(''.join(merged), encoding='utf-8')
    expected = {
        'scenario': scenario, 'vehicle': VEHICLE, 'session_start_s': session_start_s,
        'expected_dtcs': [{'code': s.code, 'ecu': ECUS[s.ecu].name, 'request_id': f'0x{ECUS[s.ecu].request_id:X}',
                           'response_id': f'0x{ECUS[s.ecu].response_id:X}', 'lifecycle': s.lifecycle, 'assignment': s.assignment,
                           'visible_via': (['obd_mode_03', 'uds_19_02'] if s.lifecycle == 'confirmed' and ECUS[s.ecu].obd else
                                           ['obd_mode_07'] if s.lifecycle == 'pending' else ['uds_19_02'])} for s in specs],
        'non_standard_response_ids': sorted(f'0x{e.response_id:X}' for e in ECUS.values() if not 0x7E8 <= e.response_id <= 0x7EF),
        'silent_ecus': sorted(ECUS[k].name for k in offline),
        'note': 'Synthetic. Codes marked illustrative and non-OBD-II ECU ids are placeholders, not Tiguan 2025 data.',
        'internal_only': True,
    }
    out = eval_root / scenario
    out.mkdir(parents=True, exist_ok=True)
    (out / 'expected_dtcs.json').write_text(json.dumps(expected, ensure_ascii=False, indent=2), encoding='utf-8')
    return {'scenario': scenario, 'frames_in_log': len(merged), 'diag_frames': len(diag_lines), 'codes': [s.code for s in specs]}


def main():
    p = argparse.ArgumentParser(description='Simulate a trouble-code read session on the Tiguan scenarios (writes new files only)')
    p.add_argument('--scenario', choices=[*SCENARIOS, 'all'], default='all')
    p.add_argument('--session-start', type=float, default=SESSION_START_S, help='seconds into the drive cycle when the tester connects')
    a = p.parse_args()
    for sc in (SCENARIOS if a.scenario == 'all' else [a.scenario]):
        r = run_diag_scenario(sc, session_start_s=a.session_start)
        print(f"{sc}: {r['diag_frames']} diagnostic frames, {r['frames_in_log']} total; DTCs={r['codes']}")


if __name__ == '__main__':
    main()
