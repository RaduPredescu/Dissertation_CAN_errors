"""Per-car synthetic CAN frames, generated from the car's own DBC.

Real: message ids, byte layouts, scaling and offsets (from the vendored opendbc DBC for that car), the OBD-II/ISO-TP fault-code
frames, and the one published CRC rule for VW ESP_21. NOT real: every value (a scripted drive), send intervals (a DBC carries none),
counters/checksums for any message without a published rule, and the car itself (a DBC is a platform, not necessarily this model/year).
Everything is reported in `report`. Synthetic data: never replay it onto a real vehicle bus.

The generator only drives signals it can identify as speed, engine rpm, wheel speeds, coolant temperature or battery voltage; a
scenario is offered for a car only when the DBC has the signals it needs.
"""
from __future__ import annotations
import math
import random
import re
from dataclasses import dataclass, field

from ..signals.analysis import classify
from .framegen import VW_CRC_MAGIC, vw_checksum
from .resolver import catalog, load_db

BASE_EPOCH = 1700000000.0
MAX_FRAMES = 20000
MAX_SECONDS = 30
DTC_RE = re.compile(r'^[PCBU][0-3][0-9A-F]{3}$')
WHEELS = ('fl', 'fr', 'rl', 'rr')
WHEEL_NAME = {'fl': 'front-left', 'fr': 'front-right', 'rl': 'rear-left', 'rr': 'rear-right'}
WHEEL_DTC = {'fl': 'C0035', 'fr': 'C0040', 'rl': 'C0045', 'rr': 'C0050'}  # SAE J2012 wheel speed sensor circuit codes
CYCLE_MS = {'engine_rpm': 10, 'vehicle_speed': 20, 'wheel': 20, 'coolant_temp': 100, 'battery_voltage': 100}  # ASSUMED
NEED = {'vehicle_speed': (0, 130), 'engine_rpm': (0, 3000), 'wheel': (0, 130), 'coolant_temp': (20, 120), 'battery_voltage': (10, 15)}  # physical range the profile uses
_FLAGGY = re.compile(r'fault|flag|warn|daempf|wunsch|beeinfl|prio|qbit|valid|status|cruise|set_|target|request|limit|_max$|_min$|offset|diff|desired|soll|filter|ratio|error|quality', re.I)
_MSG_BAD = re.compile(r'rough|radar|adas|object|track|lka|acc_|cruise|hud', re.I)
_COUNTER = re.compile(r'counter|_bz$|^cnt|alive|_ctr$|rolling', re.I)
_CHECKSUM = re.compile(r'checksum|crc|_chk$|^chk', re.I)

SCENARIOS = {
    'healthy': {'title': 'Normal drive, no faults', 'needs': [('vehicle_speed', 'wheel')], 'expect': [], 'dtcs': []},
    'wheel_sensor_fault': {'title': 'One wheel speed sensor reads zero', 'needs': ['wheel'], 'expect': ['wheel_speed_mismatch'], 'dtcs': ['<wheel>']},
    'ecu_dropout': {'title': 'The ABS/ESP unit stops transmitting', 'needs': [('wheel', 'vehicle_speed')], 'expect': ['message_silent'], 'dtcs': ['U0121']},
    'overheating': {'title': 'Coolant temperature climbs past 110 °C', 'needs': ['coolant_temp'], 'expect': ['coolant_hot'], 'dtcs': ['P0217']},
    'low_voltage': {'title': 'System voltage sags below 11 V while driving', 'needs': ['battery_voltage'], 'expect': ['battery_low'], 'dtcs': ['P0562']},
    'rpm_signal_loss': {'title': 'Engine speed signal reads zero while the car moves', 'needs': ['engine_rpm', ('vehicle_speed', 'wheel')], 'expect': ['rpm_zero_while_moving'], 'dtcs': ['P0335']},
    'unstable_idle': {'title': 'Idle speed hunts up and down', 'needs': ['engine_rpm'], 'expect': ['idle_unstable'], 'dtcs': ['P0300']},
}


@dataclass
class Carrier:
    message: str
    can_id: int
    extended: bool
    length: int
    roles: dict[str, tuple[str, float]]  # signal -> (role, unit factor)
    cycle_ms: int
    counter: str | None = None
    checksum: str | None = None
    wheel_pos: dict[str, str] = field(default_factory=dict)  # signal -> wheel position


def _unit_factor(sig) -> tuple[float, bool]:
    u = str(sig.unit or '').lower()
    if 'mph' in u or 'milesperhour' in u:
        return 0.621371, False
    return 1.0, not any(k in u for k in ('kph', 'km/h', 'kilometerperhour', 'c', 'volt', 'rpm', 'minut'))  # (factor, unit_unknown)


def _fits(sig, role: str, factor: float) -> bool:
    lo, hi = NEED[role]
    lo, hi = lo * factor, hi * factor
    raw_max = (1 << (sig.length - (1 if sig.is_signed else 0))) - 1
    raw_min = -(1 << (sig.length - 1)) if sig.is_signed else 0
    reach = sorted([raw_min * sig.scale + sig.offset, raw_max * sig.scale + sig.offset])
    if not (reach[0] <= lo and reach[1] >= hi):
        return False
    if sig.minimum is not None and sig.maximum is not None and sig.minimum < sig.maximum:  # a degenerate declared range (0..0) means "undefined"
        return sig.minimum <= lo and sig.maximum >= hi
    return True


def _score(sig, msg) -> int | None:
    if sig.length < 8 or msg.length > 8 or msg.is_multiplexed():
        return None
    s = 10 if _FLAGGY.search(sig.name) else 0
    s += 3 if re.search(r'(?:2|3|left|right|_vl|_vm)$', sig.name, re.I) else 0
    s -= 2 if re.search(r'motordrehzahl|kurbelwellen|engine_?rpm|^rpm$', sig.name, re.I) else 0
    s += 4 if _MSG_BAD.search(msg.name) else 0
    return s


def plan(dbc: str) -> dict:
    """Pick, for each role, the DBC signals to drive. -> {'carriers': [...], 'roles': {role: 'MSG.SIG'}, 'notes': [...]}"""
    db, _ = load_db(dbc)
    best: dict[str, tuple[int, int, str, object, object, float, bool]] = {}
    wheels: dict[int, dict[str, tuple[int, object, float, bool]]] = {}
    msgs = {}
    for msg in db.messages:
        msgs[msg.name] = msg
        for sig in msg.signals:
            role, pos = classify(sig.name)
            sc = _score(sig, msg) if role else None
            if sc is None or sc >= 10:
                continue
            factor, unknown = _unit_factor(sig)
            if role == 'wheel':
                if _fits(sig, 'wheel', factor):
                    wheels.setdefault(msg.frame_id, {})[pos] = (sc, sig, factor, unknown)
                continue
            if role in NEED and _fits(sig, role, factor):
                key = (sc, msg.frame_id)
                if role not in best or key < best[role][:2]:
                    best[role] = (sc, msg.frame_id, msg.name, msg, sig, factor, unknown)
    chosen: dict[str, tuple] = {r: (m, s, f, u) for r, (_, _, _, m, s, f, u) in best.items()}
    wheel_pick: dict[str, tuple] = {}  # position -> (message, signal, factor)
    full = {fid: v for fid, v in wheels.items() if set(v) == set(WHEELS)}
    if full:  # all four wheels in one message (preferred)
        fid = min(full, key=lambda f: (sum(v[0] for v in full[f].values()) + (4 if _MSG_BAD.search(_msg_by_id(db, f).name) else 0), f))
        wheel_pick = {pos: (_msg_by_id(db, fid), v[1], v[2]) for pos, v in wheels[fid].items()}
    else:  # some cars split front and rear axles over two messages
        for pos in WHEELS:
            cands = [(v[pos][0] + (4 if _MSG_BAD.search(_msg_by_id(db, f).name) else 0), f, v[pos]) for f, v in wheels.items() if pos in v]
            if cands:
                _, f, v = min(cands, key=lambda c: c[:2])
                wheel_pick[pos] = (_msg_by_id(db, f), v[1], v[2])
        if set(wheel_pick) != set(WHEELS):
            wheel_pick = {}
    by_msg: dict[str, Carrier] = {}

    def add(msg, sig, role, factor, pos=None):
        c = by_msg.get(msg.name)
        if c is None:
            counter = next((s.name for s in msg.signals if _COUNTER.search(s.name) and s.length <= 8), None)
            checksum = next((s.name for s in msg.signals if _CHECKSUM.search(s.name) and s.length <= 16), None)
            c = by_msg[msg.name] = Carrier(msg.name, msg.frame_id, msg.is_extended_frame, msg.length, {}, CYCLE_MS[role], counter, checksum)
        c.roles[sig.name] = (role, factor)
        c.cycle_ms = min(c.cycle_ms, CYCLE_MS[role])
        if pos:
            c.wheel_pos[sig.name] = pos
    for role, (msg, sig, factor, _) in chosen.items():
        add(msg, sig, role, factor)
    for pos, (msg, sig, factor) in wheel_pick.items():
        add(msg, sig, 'wheel', factor, pos)
    roles = {r: f'{m.name}.{s.name}' for r, (m, s, _, _) in chosen.items()}
    if wheel_pick:
        names = sorted({m.name for m, _, _ in wheel_pick.values()})
        roles['wheel'] = f'{" + ".join(names)} ({len(WHEELS)} wheels)'
    unknown_unit = sorted({f'{m.name}.{s.name}' for _, (m, s, _, u) in chosen.items() if u})
    return {'carriers': list(by_msg.values()), 'roles': roles, 'unknown_unit': unknown_unit}


def _msg_by_id(db, frame_id: int):
    return next(m for m in db.messages if m.frame_id == frame_id)


def supported_scenarios(dbc: str) -> list[dict]:
    have = set(plan(dbc)['roles'])
    out = []
    for sid, sc in SCENARIOS.items():
        ok = all((need in have) if isinstance(need, str) else any(n in have for n in need) for need in sc['needs'])
        if ok:
            out.append({'id': sid, 'title': sc['title']})
    return out


# ---- scripted drive and parameterised behaviours --------------------------------------------------------------------
ROLES = tuple(NEED)
BEHAVIORS = ('zero', 'set', 'stuck', 'offset', 'scale', 'ramp_to', 'oscillate', 'noise', 'intermittent_zero', 'dropout')
NEEDS_VALUE = {'set', 'offset', 'scale', 'ramp_to', 'oscillate', 'noise'}
MAX_EVENTS = 8
BASE = {'coolant_temp': 88.0, 'battery_voltage': 14.1}
DRIVE_DEFAULT = {'cruise_kmh': 50.0, 'idle_s': 1.5, 'accel_s': 3.0, 'brake_at_s': None, 'brake_s': 3.0}


def _num(value, lo: float, hi: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f'{name} is not a number')
    try:
        v = float(value)
    except ValueError:
        raise ValueError(f'{name} is not a number') from None
    if not math.isfinite(v) or v < lo or v > hi:
        raise ValueError(f'{name} must be between {lo:g} and {hi:g}')
    return v


def _speed(d: dict, t: float) -> float:
    c, i, a = d['cruise_kmh'], d['idle_s'], d['accel_s']
    v = 0.0 if t < i else c * (t - i) / a if t < i + a else c
    b = d['brake_at_s']
    return min(v, c * max(0.0, 1 - (t - b) / d['brake_s'])) if b is not None and t >= b else v


def _base_at(d: dict, role: str, t: float) -> float:
    s = _speed(d, t)
    return {'vehicle_speed': s, 'wheel': s, 'engine_rpm': min(6000.0, 800.0 + 28.0 * s)}.get(role, BASE.get(role, 0.0))


def _targets(ev: dict) -> list[str | None]:
    return [None] if ev['role'] != 'wheel' else list(WHEELS) if ev['wheel'] == 'all' else [ev['wheel']]


def _active(ev: dict, t: float) -> bool:
    return t >= ev['start_s'] and (ev['duration_s'] is None or t < ev['start_s'] + ev['duration_s'] or ev['behavior'] == 'ramp_to')


def _apply(ev: dict, cur: float, t: float, d: dict, rng: random.Random) -> float:
    b, v, s = ev['behavior'], ev.get('value'), ev['start_s']
    if b == 'zero':
        return 0.0
    if b == 'set':
        return v
    if b == 'stuck':
        return _base_at(d, ev['role'], s)
    if b == 'offset':
        return cur + v
    if b == 'scale':
        return cur * v
    if b == 'ramp_to':
        frac = 1.0 if not ev['duration_s'] else min(1.0, (t - s) / ev['duration_s'])
        start = _base_at(d, ev['role'], s)
        return start + (v - start) * frac
    if b == 'oscillate':
        return cur + v * math.sin(2 * math.pi * (t - s) / ev['period_s'])
    if b == 'noise':
        return cur + v * rng.uniform(-1, 1)
    if b == 'intermittent_zero':
        return 0.0 if ((t - s) % ev['period_s']) < ev['duty'] * ev['period_s'] else cur
    return cur


def telemetry(drive: dict, events: list[dict], t: float, rng: random.Random) -> dict:
    spd = _speed(drive, t)
    out = {'vehicle_speed': spd, 'engine_rpm': _base_at(drive, 'engine_rpm', t), **BASE}
    wheels = {p: spd * (1.0 + rng.uniform(-0.003, 0.003)) for p in WHEELS}
    for ev in events:
        if ev['behavior'] == 'dropout' or not _active(ev, t):
            continue
        for pos in _targets(ev):
            if pos:
                wheels[pos] = max(0.0, _apply(ev, wheels[pos], t, drive, rng))
            else:
                v = _apply(ev, out[ev['role']], t, drive, rng)
                out[ev['role']] = max(0.0, v) if ev['role'] in ('vehicle_speed', 'engine_rpm') else v
    return {**out, 'wheels': wheels}


def _dropped(events: list[dict], car: 'Carrier', t: float) -> bool:
    """A dropout silences the whole message that carries the role; for wheels, only messages carrying the named wheel (or any, for 'all')."""
    carried = {r for r, _ in car.roles.values()}
    pos = set(car.wheel_pos.values())
    return any(e['behavior'] == 'dropout' and e['role'] in carried and _active(e, t) and (e['role'] != 'wheel' or e['wheel'] == 'all' or e['wheel'] in pos)
               for e in events)


def normalise_plan(raw: dict, available: set[str]) -> tuple[dict, list[str]]:
    """Untrusted plan (from a user or an LLM) -> a clean plan. Anything out of range or unsupported is dropped and reported in `notes`."""
    if not isinstance(raw, dict):
        raise ValueError('plan must be an object')
    notes: list[str] = []

    def num(src, key, lo, hi, default):
        if src.get(key) in (None, ''):
            return default
        try:
            return _num(src[key], lo, hi, key)
        except ValueError as exc:
            notes.append(f'{exc}' + (f'; using {default:g}' if default is not None else '; ignored'))
            return default
    T = num(raw, 'seconds', 4, MAX_SECONDS, 12.0)
    dr = raw.get('drive') if isinstance(raw.get('drive'), dict) else {}
    drive = {'cruise_kmh': num(dr, 'cruise_kmh', 0, 130, DRIVE_DEFAULT['cruise_kmh']), 'idle_s': num(dr, 'idle_s', 0, T / 2, DRIVE_DEFAULT['idle_s']),
             'accel_s': num(dr, 'accel_s', 0.5, 10, DRIVE_DEFAULT['accel_s']), 'brake_s': num(dr, 'brake_s', 0.5, 10, DRIVE_DEFAULT['brake_s']), 'brake_at_s': None}
    if dr.get('brake_at_s') not in (None, ''):
        drive['brake_at_s'] = num(dr, 'brake_at_s', drive['idle_s'] + drive['accel_s'], T - 1, None) if T - 1 > drive['idle_s'] + drive['accel_s'] else None
    events = []
    for ev in (raw.get('events') if isinstance(raw.get('events'), list) else []):
        if len(events) >= MAX_EVENTS:
            notes.append(f'only the first {MAX_EVENTS} events are used')
            break
        if not isinstance(ev, dict) or ev.get('role') not in ROLES or ev.get('behavior') not in BEHAVIORS:
            notes.append('an event with an unknown signal or behaviour was ignored')
            continue
        role, beh = ev['role'], ev['behavior']
        if role not in available:
            notes.append(f'this car\'s signal map has no {role.replace("_", " ")} signal, so "{beh}" on it was skipped')
            continue
        try:
            e = {'role': role, 'behavior': beh, 'wheel': None, 'value': None, 'duration_s': None, 'period_s': 1.0, 'duty': 0.5,
                 'start_s': _num(ev.get('start_s', 0), 0, T - 0.5, 'start_s')}
            if role == 'wheel':
                e['wheel'] = ev.get('wheel') if ev.get('wheel') in (*WHEELS, 'all') else 'all'
            if ev.get('duration_s') not in (None, ''):
                e['duration_s'] = _num(ev['duration_s'], 0.2, T, 'duration_s')
            lo, hi = NEED[role]
            if beh in NEEDS_VALUE:
                if ev.get('value') in (None, ''):
                    raise ValueError(f'{beh} needs a value')
                e['value'] = _num(ev['value'], 0, 3, 'scale factor') if beh == 'scale' else _num(ev['value'], lo, hi, 'value') if beh in ('set', 'ramp_to') \
                    else _num(ev['value'], -(hi - lo), hi - lo, 'value')
            if beh in ('oscillate', 'intermittent_zero'):
                e['period_s'] = _num(ev.get('period_s', 1.0), 0.2, 10, 'period_s')
            if beh == 'intermittent_zero':
                e['duty'] = _num(ev.get('duty', 0.5), 0.05, 0.95, 'duty')
        except ValueError as exc:
            notes.append(f'{role} {beh}: {exc}; event skipped')
            continue
        events.append(e)
    return {'seconds': T, 'drive': drive, 'events': events}, notes


def derive_codes(events: list[dict]) -> list[str]:
    """Trouble codes a technician would expect for the planted faults (SAE J2012 generic codes). Heuristic, labelled as such in the report."""
    out: list[str] = []
    for e in events:
        r, b, v = e['role'], e['behavior'], e.get('value')
        if r == 'wheel' and b == 'dropout' or r == 'vehicle_speed' and b == 'dropout':
            out.append('U0121')
        elif b == 'dropout':
            out.append('U0100')
        elif r == 'wheel' and b in ('zero', 'stuck', 'intermittent_zero', 'offset', 'scale'):
            out += [WHEEL_DTC[p] for p in _targets(e)]
        elif r == 'coolant_temp' and (b == 'ramp_to' or b == 'set') and v is not None and v >= 110:
            out.append('P0217')
        elif r == 'battery_voltage' and b in ('ramp_to', 'set') and v is not None and v < 11.5:
            out.append('P0562')
        elif r == 'engine_rpm' and b == 'zero':
            out.append('P0335')
        elif r == 'engine_rpm' and b in ('oscillate', 'noise'):
            out.append('P0300')
        elif r == 'vehicle_speed' and b in ('zero', 'stuck'):
            out.append('P0500')
    return list(dict.fromkeys(out))[:6]


def scenario_plan(scenario: str, available: set[str], wheel: str, T: float) -> dict:
    ev = {'healthy': [], 'wheel_sensor_fault': [{'role': 'wheel', 'wheel': wheel, 'behavior': 'zero', 'start_s': 1.0}],
          'ecu_dropout': [{'role': 'wheel' if 'wheel' in available else 'vehicle_speed', 'wheel': 'fl', 'behavior': 'dropout', 'start_s': round(T * 0.45, 3)}],
          'overheating': [{'role': 'coolant_temp', 'behavior': 'ramp_to', 'value': 120, 'start_s': 0, 'duration_s': round(T * 0.8, 3)}],
          'low_voltage': [{'role': 'battery_voltage', 'behavior': 'ramp_to', 'value': 10.7, 'start_s': 2.0, 'duration_s': round(T * 0.5, 3)}],
          'rpm_signal_loss': [{'role': 'engine_rpm', 'behavior': 'zero', 'start_s': 0}],
          'unstable_idle': [{'role': 'engine_rpm', 'behavior': 'oscillate', 'value': 250, 'period_s': 0.8, 'start_s': 0}]}[scenario]
    return {'seconds': T, 'drive': {**DRIVE_DEFAULT, 'cruise_kmh': 0.0 if scenario == 'unstable_idle' else 50.0}, 'events': ev}


# ---- OBD-II fault code frames (car independent) -----------------------------------------------------------------------
def dtc_bytes(code: str) -> bytes:
    if not DTC_RE.match(code):
        raise ValueError(f'not a trouble code: {code!r}')
    return bytes([('PCBU'.index(code[0]) << 6) | (int(code[1]) << 4) | int(code[2], 16), (int(code[3], 16) << 4) | int(code[4], 16)])


def dtc_frames(codes: list[str], t: float, ecu_id: int = 0x7E8) -> list[tuple[float, int, bytes]]:
    """Tester request (mode 03) on 0x7DF and the ECU's answer, ISO-TP segmented when it does not fit one frame."""
    out = [(t, 0x7DF, bytes([0x02, 0x03, 0, 0, 0, 0, 0, 0]))]
    payload = bytes([0x43, len(codes)]) + b''.join(dtc_bytes(c) for c in codes)
    if len(payload) <= 7:
        out.append((t + 0.004, ecu_id, (bytes([len(payload)]) + payload).ljust(8, b'\x00')))
        return out
    out.append((t + 0.004, ecu_id, bytes([0x10 | (len(payload) >> 8), len(payload) & 0xFF]) + payload[:6]))
    out.append((t + 0.006, ecu_id - 8, bytes([0x30, 0, 0, 0, 0, 0, 0, 0])))  # flow control from the tester (0x7E0)
    rest, n = payload[6:], 1
    for i in range(0, len(rest), 7):
        out.append((t + 0.008 + 0.002 * n, ecu_id, (bytes([0x20 | (n & 0xF)]) + rest[i:i + 7]).ljust(8, b'\x00')))
        n += 1
    return out


# ---- generation -----------------------------------------------------------------------------------------------------
def _clamp(sig, v: float) -> float:
    if sig.minimum is not None and sig.maximum is not None and sig.minimum < sig.maximum:
        return min(max(v, sig.minimum), sig.maximum)
    return v


def generate_plan(dbc: str, raw_plan: dict, seed: int = 1, codes: list[str] | None = None, name: str = 'custom', expect: list[str] | None = None) -> dict:
    """Frames for a plan (see normalise_plan). Unsupported or out-of-range events are dropped and listed in report['plan_notes']."""
    p = plan(dbc)
    db, _ = load_db(dbc)
    clean, plan_notes = normalise_plan(raw_plan, set(p['roles']))
    T, drive, events = clean['seconds'], clean['drive'], clean['events']
    rng = random.Random(f'{dbc}-{name}-{seed}')
    explicit = codes is not None
    codes = [c.upper() for c in codes] if explicit else derive_codes(events)
    for c in codes:
        dtc_bytes(c)
    if len(codes) > 6:
        raise ValueError('at most 6 trouble codes')
    n_est = sum(int(T * 1000 / c.cycle_ms) for c in p['carriers'])
    if n_est > MAX_FRAMES - 20:
        raise ValueError(f'{n_est} frames would exceed the {MAX_FRAMES} frame limit; use fewer seconds')
    frames: list[tuple[float, int, bytes, bool]] = []
    per_message: dict[str, int] = {}
    roundtrip: dict[str, float] = {}
    unset_checksum: list[str] = []
    for car in p['carriers']:
        msg = db.get_message_by_name(car.message)
        sigs = {s.name: s for s in msg.signals}
        crng = random.Random(f'{dbc}-{name}-{seed}-{car.message}')
        phase = crng.uniform(0, car.cycle_ms) / 1000
        has_rule = bool(car.checksum and dbc.startswith('vw_') and msg.frame_id in VW_CRC_MAGIC)
        if car.checksum and not has_rule:
            unset_checksum.append(f'{car.message}.{car.checksum}')
        k, n_tx = 0, 0
        while True:
            t = phase + k * car.cycle_ms / 1000 + max(-0.0006, min(0.0006, crng.gauss(0, 0.0002)))
            k += 1
            if t > T:
                break
            if _dropped(events, car, t):
                continue
            tel = telemetry(drive, events, max(t, 0.0), rng)
            values = {n: _clamp(s, s.initial if s.initial is not None else 0) for n, s in sigs.items()}
            wanted = {}
            for sname, (role, factor) in car.roles.items():
                v = tel['wheels'][car.wheel_pos[sname]] if role == 'wheel' else tel[role]
                wanted[sname] = _clamp(sigs[sname], v * factor if role in ('wheel', 'vehicle_speed') else v)
            values.update(wanted)
            if car.counter:
                values[car.counter] = n_tx % (1 << sigs[car.counter].length)
            data = bytearray(msg.encode(values, scaling=True, padding=True, strict=False))
            if has_rule:
                data[0] = vw_checksum(msg.frame_id, data)
            dec = msg.decode(bytes(data), scaling=True, decode_choices=False)
            for sname, v in wanted.items():
                key = f'{car.message}.{sname}'
                roundtrip[key] = max(roundtrip.get(key, 0.0), abs(float(dec[sname]) - v))
            frames.append((t, car.can_id, bytes(data), car.extended))
            per_message[car.message] = per_message.get(car.message, 0) + 1
            n_tx += 1
    diag = dtc_frames(codes, T - 0.6) if codes else []
    lines = sorted(frames + [(t, i, d, False) for t, i, d in diag], key=lambda x: x[0])
    candump = ''.join(f'({BASE_EPOCH + t:.6f}) vcan0 {format(i, "08X") if ext else format(i, "03X")}#{d.hex().upper()}\n' for t, i, d, ext in lines)
    report = {
        'synthetic': True, 'internal_only': True, 'dbc': dbc, 'dbc_source': catalog()['source'], 'scenario': name, 'seconds': T, 'seed': seed,
        'drive': drive, 'events': events, 'plan_notes': plan_notes,
        'roles_driven': p['roles'], 'roles_missing': sorted(set(NEED) - set(p['roles'])),
        'carriers': [{'message': c.message, 'can_id': f'0x{c.can_id:X}', 'cycle_ms_assumed': c.cycle_ms, 'signals': {n: r for n, (r, _) in c.roles.items()},
                      'counter': c.counter, 'checksum_field': c.checksum} for c in p['carriers']],
        'frames': {'total': len(lines), 'periodic': len(frames), 'diagnostic': len(diag), 'per_message': per_message},
        'trouble_codes': codes, 'trouble_codes_source': 'requested' if explicit else 'derived from the planted faults (heuristic)',
        'expected_findings': list(expect or []), 'roundtrip_max_abs_error': roundtrip, 'checksums_left_unset': unset_checksum,
        'assumptions': ['Cycle times are assumed (10/20/100 ms by signal role); a DBC defines none.',
                        'Values come from a scripted drive plus the planted events, not from a measurement.',
                        'Engine speed follows the baseline drive; events on vehicle speed do not change it.',
                        'Every other signal in each message stays at its DBC initial value (or 0).',
                        'Counters roll over; checksums are computed only for VW ESP_21 (published rule), otherwise left unset and a real receiver would reject them.',
                        'Fault-code frames use standard OBD-II mode 03 on 0x7DF/0x7E8, the same for every car.',
                        'The DBC describes a platform, not necessarily this exact model and year.'] + (
                       [f'Unit of {", ".join(p["unknown_unit"])} is not stated in the DBC; km/h or degrees C is assumed.'] if p['unknown_unit'] else []),
    }
    return {'candump': candump, 'report': report}


def generate(dbc: str, scenario: str = 'healthy', seconds: float = 12.0, wheel: str = 'fr', dtcs: list[str] | None = None, seed: int = 1) -> dict:
    if scenario not in SCENARIOS:
        raise ValueError(f'unknown scenario {scenario!r}; choose from {sorted(SCENARIOS)}')
    if wheel not in WHEELS:
        raise ValueError(f'wheel must be one of {WHEELS}')
    if not 4 <= seconds <= MAX_SECONDS:
        raise ValueError(f'seconds must be between 4 and {MAX_SECONDS}')
    if scenario not in {s['id'] for s in supported_scenarios(dbc)}:
        raise ValueError(f'scenario {scenario!r} needs signals that the {dbc} signal map does not have')
    available = set(plan(dbc)['roles'])
    codes = [WHEEL_DTC[wheel] if c == '<wheel>' else c for c in SCENARIOS[scenario]['dtcs']] if dtcs is None else dtcs
    return generate_plan(dbc, scenario_plan(scenario, available, wheel, float(seconds)), seed, codes, scenario, SCENARIOS[scenario]['expect'])
