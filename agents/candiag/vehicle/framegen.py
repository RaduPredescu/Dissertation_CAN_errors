"""DBC-driven frame generator: simulator telemetry -> CAN frames in the real opendbc VW MQB layout.

Every frame uses a real message ID, byte layout, scale and offset from vendored `vw_mqb.dbc`. What is NOT real, and is
reported in the generation report: cycle times (the DBC has none), the telemetry values themselves, gear/quality-bit
semantics, and any checksum or counter without a published rule. Telemetry that has no carrier signal in this DBC
(battery voltage, DPF, EGR, DSG temperature, AWD) is listed as unmapped, never invented.

  python -m candiag.vehicle.framegen --scenario all

Writes NEW files only, per scenario: dbc_candump.log, dbc_diag_candump.log (adds the simulated tester session) and
evaluation/<scenario>/dbc_generation.json. Synthetic data: never replay these frames onto a real vehicle bus.
"""
from __future__ import annotations
import argparse
import json
import os
import random
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .resolver import catalog, load_db

BASE_EPOCH = 1700000000.0
IFACE = 'vcan0'
DIAG_IDS = {0x7DF, *range(0x7E0, 0x7F0), 0x713, 0x77D}  # tester requests/responses added by the diagnostic-session simulator
STEP_KEYS = {'gear', 'abs_online'}  # discrete telemetry: hold the previous sample instead of interpolating
_LINE_ID = re.compile(r'^\((\d+\.\d+)\)\s+\S+\s+([0-9A-Fa-f]{3,8})#')


def _crc8h2f_table() -> list[int]:
    table = []
    for i in range(256):
        crc = i
        for _ in range(8):
            crc = ((crc << 1) ^ 0x2F) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
        table.append(crc)
    return table


CRC8H2F = _crc8h2f_table()
# Per-counter "magic" bytes for the VW MQB/MEB CRC, from opendbc/car/volkswagen/mqbcan.py (MIT, comma.ai). Only messages
# listed there have a published rule; the generator computes a CRC for those and refuses to fake one for any other.
VW_CRC_MAGIC: dict[int, list[int]] = {
    0xFD: [0xB4, 0xEF, 0xF8, 0x49, 0x1E, 0xE5, 0xC2, 0xC0, 0x97, 0x19, 0x3C, 0xC9, 0xF1, 0x98, 0xD6, 0x61],  # ESP_21
}


def vw_checksum(frame_id: int, data: bytes | bytearray) -> int:
    crc = 0xFF
    for b in data[1:]:
        crc = CRC8H2F[crc ^ b]
    magic = VW_CRC_MAGIC.get(frame_id)
    if magic:
        crc = CRC8H2F[crc ^ magic[data[1] & 0x0F]]
    return crc ^ 0xFF


@dataclass(frozen=True)
class Carrier:
    message: str
    cycle_ms: float  # ASSUMED: the DBC carries no cycle times
    signals: dict[str, tuple[str, Callable[[float], float] | None]]  # DBC signal -> (telemetry key, transform)
    gate: str | None = None  # telemetry key that must be truthy for the ECU to transmit
    counter: str | None = None
    checksum: str | None = None


VW_MQB_CARRIERS = [
    Carrier('ESP_19', 20, {'ESP_VL_Radgeschw_02': ('wheel_fl', None), 'ESP_VR_Radgeschw_02': ('wheel_fr', None),
                           'ESP_HL_Radgeschw_02': ('wheel_rl', None), 'ESP_HR_Radgeschw_02': ('wheel_rr', None)}, gate='abs_online'),
    Carrier('ESP_21', 20, {'ESP_v_Signal': ('speed', None)}, gate='abs_online', counter='COUNTER', checksum='CHECKSUM'),
    Carrier('Motor_12', 10, {'MO_Drehzahl_01': ('rpm', None)}, counter='Motor_12_BZ'),
    Carrier('Motor_04', 10, {'MO_Istgang': ('gear', None), 'MO_Sollgang': ('gear', None), 'MO_Anzeigedrehz': ('rpm', None)}),
    Carrier('Motor_07', 100, {'MO_Kuehlmittel_Temp': ('coolant', None)}),
]
CARRIERS = {'vw_mqb': VW_MQB_CARRIERS}
ASSUMPTIONS = [
    'Cycle times are assumed (10/20/100 ms); the DBC does not define them.',
    'Telemetry is simulated, not measured. Frame content is plausible for the layout, not captured from a car.',
    'Gear is written as the plain gear number into MO_Istgang/MO_Sollgang; the real encoding is unverified.',
    'All signals not listed as mapped (quality bits, torque limits, ...) are left at their DBC initial value or 0.',
    'The 2025 Tiguan III is not listed for vw_mqb (Tiguan 2018-24); this layout may differ on the real car.',
    'Counters: 4-bit rolling per message. CRC: only ESP_21 uses a published rule (opendbc VW MQB/MEB CRC8H2F); Motor_12 '
    'has a CRC field but no published rule, so it is left at 0.',
]


def _clamp(sig, value: float) -> float:
    if sig.minimum is not None:
        value = max(value, sig.minimum)
    if sig.maximum is not None:
        value = min(value, sig.maximum)
    return value


def sample(rows: list[dict], t: float, dt: float) -> dict:
    i = min(int(t / dt), len(rows) - 1)
    j = min(i + 1, len(rows) - 1)
    frac = 0.0 if i == j else (t - rows[i]['t_s']) / dt
    return {k: (v if k in STEP_KEYS else v + (rows[j][k] - v) * frac) for k, v in rows[i].items() if k != 't_s'}


def generate(rows: list[dict], scenario: str, dbc: str = 'vw_mqb') -> tuple[list[tuple[float, int, bytes]], dict]:
    if dbc not in CARRIERS:
        raise ValueError(f'no frame mapping for DBC {dbc!r}; supported: {sorted(CARRIERS)}')
    db, _ = load_db(dbc)
    dt = rows[1]['t_s'] - rows[0]['t_s']
    duration = rows[-1]['t_s']
    frames: list[tuple[float, int, bytes]] = []
    per_message: dict[str, int] = {}
    roundtrip: dict[str, dict] = {}
    mapped: set[str] = set()
    gates = {c.gate for c in CARRIERS[dbc] if c.gate}
    for car in CARRIERS[dbc]:
        msg = db.get_message_by_name(car.message)
        rng = random.Random(f'{scenario}-{car.message}')
        phase = rng.uniform(0, car.cycle_ms) / 1000
        sigs = {s.name: s for s in msg.signals}
        missing = [n for n in (*car.signals, car.counter, car.checksum) if n and n not in sigs]
        if missing:
            raise ValueError(f'{car.message}: signals not in {dbc}.dbc: {missing}')
        n_tx, k = 0, 0
        while True:
            t = phase + k * car.cycle_ms / 1000 + max(-0.0006, min(0.0006, rng.gauss(0, 0.0002)))
            k += 1
            if t > duration:
                break
            state = sample(rows, max(t, 0.0), dt)
            if car.gate and not state[car.gate]:
                continue
            values = {n: _clamp(s, s.initial if s.initial is not None else 0) for n, s in sigs.items()}
            wanted = {}
            for name, (key, fn) in car.signals.items():
                wanted[name] = _clamp(sigs[name], fn(state[key]) if fn else state[key])
                mapped.add(key)
            values.update(wanted)
            if car.counter:
                values[car.counter] = n_tx % 16
            data = bytearray(msg.encode(values, scaling=True, padding=False, strict=False))
            if car.checksum:
                data[0] = vw_checksum(msg.frame_id, data)
            decoded = msg.decode(bytes(data), scaling=True, decode_choices=False)
            for name, v in wanted.items():
                r = roundtrip.setdefault(name, {'max_abs_error': 0.0, 'resolution': sigs[name].scale})
                r['max_abs_error'] = max(r['max_abs_error'], abs(float(decoded[name]) - v))
            frames.append((t, msg.frame_id, bytes(data)))
            per_message[car.message] = per_message.get(car.message, 0) + 1
            n_tx += 1
    telemetry_keys = sorted(set(rows[0]) - {'t_s'})
    report = {
        'scenario': scenario, 'platform_dbc': dbc, 'dbc_source': catalog()['source'],
        'frames': {'total': len(frames), 'per_message': per_message},
        'carriers': {c.message: {'can_id': f'0x{db.get_message_by_name(c.message).frame_id:X}', 'cycle_ms_assumed': c.cycle_ms,
                                 'signals': {s: k for s, (k, _) in c.signals.items()}, 'gated_by': c.gate,
                                 'counter': c.counter, 'checksum': c.checksum, 'checksum_rule_published': bool(
                                     c.checksum and db.get_message_by_name(c.message).frame_id in VW_CRC_MAGIC)} for c in CARRIERS[dbc]},
        'mapped_telemetry': sorted(mapped),
        'presence_telemetry': sorted(gates),  # decides whether an ECU transmits at all (a silent ABS sends no ESP frames)
        'unmapped_telemetry': [{'key': k, 'reason': f'no carrier signal in {dbc}.dbc'} for k in telemetry_keys if k not in mapped | gates],
        'roundtrip': roundtrip, 'assumptions': ASSUMPTIONS, 'synthetic': True, 'internal_only': True,
    }
    return sorted(frames), report


def _line(t: float, can_id: int, data: bytes) -> str:
    return f'({BASE_EPOCH + t:.6f}) {IFACE} {can_id:03X}#{data.hex().upper()}\n'


def diag_lines(path: Path) -> list[str]:
    if not path.is_file():
        return []
    keep = []
    for line in path.read_text(encoding='utf-8').splitlines(keepends=True):
        m = _LINE_ID.match(line)
        if m and int(m.group(2), 16) in DIAG_IDS:
            keep.append(line)
    return keep


HEADER = ('# SYNTHETIC frames: real vw_mqb.dbc layout, simulated values, assumed cycle times. Not captured from a car.\n'
          '# Never replay onto a real vehicle bus.\n')


def sim_output_root() -> Path:
    default = Path(__file__).resolve().parents[3] / 'CAN_Simulator_VW_dashboard_v2' / 'output'
    return Path(os.environ.get('CAN_SIM_OUTPUT', default))


def run_scenario(scenario: str, root: Path, dbc: str = 'vw_mqb') -> dict:
    obs = root / 'observations' / scenario
    tele = obs / 'telemetry.jsonl'
    if not tele.is_file():
        raise FileNotFoundError(f'{tele} not found; run `python -m tiguan_sim --scenario {scenario}` first')
    rows = [json.loads(line) for line in tele.read_text(encoding='utf-8').splitlines() if line.strip()]
    frames, report = generate(rows, scenario, dbc)
    periodic = [_line(t, i, d) for t, i, d in frames]
    (obs / 'dbc_candump.log').write_text(HEADER + ''.join(periodic), encoding='utf-8')
    diag = diag_lines(obs / 'diag_candump.log')
    if diag:
        merged = sorted(periodic + diag, key=lambda s: float(s[1:s.index(')')]))
        (obs / 'dbc_diag_candump.log').write_text(HEADER + ''.join(merged), encoding='utf-8')
    report['diagnostic_frames_added'] = len(diag)
    out = root / 'evaluation' / scenario
    out.mkdir(parents=True, exist_ok=True)
    (out / 'dbc_generation.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    return report


def main():
    p = argparse.ArgumentParser(description='Generate DBC-layout CAN frames from simulator telemetry (writes new files only)')
    p.add_argument('--scenario', default='all')
    p.add_argument('--sim-output', type=Path, default=None)
    a = p.parse_args()
    root = a.sim_output or sim_output_root()
    names = sorted(d.name for d in (root / 'observations').iterdir() if (d / 'telemetry.jsonl').is_file()) if a.scenario == 'all' else [a.scenario]
    for name in names:
        r = run_scenario(name, root)
        print(f"{name}: {r['frames']['total']} frames {r['frames']['per_message']} + {r['diagnostic_frames_added']} diagnostic; "
              f"unmapped: {[u['key'] for u in r['unmapped_telemetry']]}")


if __name__ == '__main__':
    main()
