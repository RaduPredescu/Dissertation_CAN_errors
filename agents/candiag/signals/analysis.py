"""Rule-based analysis of non-diagnostic CAN traffic, decoded with the car's DBC.

Every finding is a plain check on decoded values (thresholds below are heuristics, not manufacturer limits). A check only
runs when the DBC actually contains a signal for its role; nothing is guessed from raw bytes.
"""
from __future__ import annotations
import bisect
import re
import statistics
from collections import defaultdict
from dataclasses import dataclass

from ..canfilter.parse import Frame

MAX_SIGNALS_OUT, MAX_MESSAGES_OUT = 40, 30
PLACEHOLDER_SENDERS = {'XXX', 'Vector__XXX'}  # opendbc uses these where the sending ECU is unknown
MIN_COVERAGE = 0.5  # share of distinct bus ids that must exist in the DBC before an unverified signal map is trusted

_EXCLUDE = re.compile(r'qbit|_qual|valid|status|error|fehler|soll|target|request|limit|grenz|_max$|_min$|offset|_bz$|counter|checksum|crc|anzeige'
                      r'|wunsch|warn|daempf|fault|flag|beeinfl|prio|cruise|desired|filter|ratio|nocken|gradient|leerlauf|anhebung|maxnorm', re.I)
ROLE_PATTERNS = [
    ('wheel', re.compile(r'radgeschw|wheel_?speed|wheel_?spd|whl_?spd|wheel_?vel', re.I)),
    ('vehicle_speed', re.compile(r'(?:^|_)v_signal$|vehicle_?speed|^speed$|xmission_speed|fahrzeuggeschw|^v_fzg', re.I)),
    ('engine_rpm', re.compile(r'drehzahl|engine_?rpm|^rpm$|_rpm$|^rpm_', re.I)),
    ('coolant_temp', re.compile(r'kuehlmittel_temp|coolant_?temp|^ect$|engine_coolant|water_?temp', re.I)),
    ('battery_voltage', re.compile(r'batt(?:erie)?_?(?:volt|spann)|batteriespannung|ubatt|system_?volt|bordnetz_?spann|^vbat|battery_voltage', re.I)),
]
_POS = [('fl', re.compile(r'(?:^|_)(?:vl|fl|lf)(?:_|$)|front_?left|left_?front', re.I)), ('fr', re.compile(r'(?:^|_)(?:vr|fr|rf)(?:_|$)|front_?right|right_?front', re.I)),
        ('rl', re.compile(r'(?:^|_)(?:hl|rl|lr)(?:_|$)|rear_?left|left_?rear', re.I)), ('rr', re.compile(r'(?:^|_)(?:hr|rr)(?:_|$)|rear_?right|right_?rear', re.I))]
POS_LABEL = {'fl': 'front-left', 'fr': 'front-right', 'rl': 'rear-left', 'rr': 'rear-right'}


def classify(name: str) -> tuple[str | None, str | None]:
    if _EXCLUDE.search(name):
        return None, None
    for role, rx in ROLE_PATTERNS:
        if rx.search(name):
            if role == 'wheel':
                pos = next((p for p, prx in _POS if prx.search(name)), None)
                return (role, pos) if pos else (None, None)
            return role, None
    return None, None


def is_diag_id(can_id: int, extended: bool) -> bool:
    if extended:
        return (can_id & 0xFFFF0000) == 0x18DA0000 or (can_id & 0xFFFF0000) == 0x18DB0000
    return can_id == 0x7DF or 0x7E0 <= can_id <= 0x7EF


@dataclass
class Sig:
    message: str
    name: str
    unit: str
    role: str | None
    pos: str | None
    length: int
    values: list[float]
    times: list[float]


def _clean_unit(unit) -> str:
    u = str(unit or '')
    return {'Unit_KiloMeterPerHour': 'km/h', 'Unit_DegreCelsi': '°C', 'Unit_MinutInver': 'rpm', 'Unit_PerCent': '%', 'Unit_NewtoMeter': 'Nm', 'Unit_Volt': 'V',
            'Unit_Amper': 'A', 'Unit_Secon': 's', 'Unit_KiloMeter': 'km', 'Unit_MeterPerSeconSquar': 'm/s²'}.get(u, u.removeprefix('Unit_'))[:12]


def _lookup(db, frame: Frame):
    try:
        return db.get_message_by_frame_id(frame.can_id)
    except KeyError:
        return None


def decode_traffic(db, frames: list[Frame]) -> dict:
    """Decode every non-diagnostic frame whose id is in the DBC. -> raw material for the rules."""
    msgs: dict[int, dict] = {}
    unknown_ids: set[int] = set()
    known_ids: set[int] = set()
    sigs: dict[tuple[str, str], Sig] = {}
    total = decoded = 0
    has_ts = any(f.t_s is not None for f in frames)
    for i, f in enumerate(frames):
        if f.rtr or is_diag_id(f.can_id, f.extended):
            continue
        total += 1
        msg = _lookup(db, f)
        if msg is None:
            unknown_ids.add(f.can_id)
            continue
        known_ids.add(f.can_id)
        t = f.t_s if f.t_s is not None else float(i)
        try:
            values = msg.decode(f.data, decode_choices=False, scaling=True, allow_truncated=True)
        except Exception:
            continue
        decoded += 1
        m = msgs.setdefault(f.can_id, {'name': msg.name, 'senders': list(msg.senders), 'times': []})
        m['times'].append(t)
        by_name = {s.name: s for s in msg.signals}
        for name, v in values.items():
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                continue
            key = (msg.name, name)
            if key not in sigs:
                role, pos = classify(name) if by_name[name].length >= 8 else (None, None)  # a 1-bit flag is never a measurement
                sigs[key] = Sig(msg.name, name, _clean_unit(by_name[name].unit), role, pos, by_name[name].length, [], [])
            sigs[key].values.append(float(v))
            sigs[key].times.append(t)
    return {'msgs': msgs, 'sigs': list(sigs.values()), 'total': total, 'decoded': decoded, 'known_ids': known_ids, 'unknown_ids': unknown_ids, 'has_ts': has_ts}


def coverage(raw: dict) -> dict:
    ids = len(raw['known_ids']) + len(raw['unknown_ids'])
    return {'frames_considered': raw['total'], 'frames_decoded': raw['decoded'], 'bus_ids': ids, 'bus_ids_in_map': len(raw['known_ids']),
            'ratio': round(len(raw['known_ids']) / ids, 3) if ids else 0.0, 'has_timestamps': raw['has_ts']}


def _by_role(sigs: list[Sig], role: str) -> list[Sig]:
    """Signals of a role, the most alive first: DBCs often carry several copies (XMISSION_SPEED, XMISSION_SPEED2) and some never change."""
    found = [s for s in sigs if s.role == role and len(s.values) >= 3]
    return sorted(found, key=lambda s: -(max(s.values) - min(s.values)))


def _rules(raw: dict) -> list[dict]:
    sigs, out = raw['sigs'], []

    def add(kind, severity, params, signals, relates):
        out.append({'kind': kind, 'severity': severity, 'params': params, 'signals': signals, 'relates': relates})

    all_times = [t for m in raw['msgs'].values() for t in m['times']]
    end = max(all_times) if all_times else 0.0
    if raw['has_ts']:  # message stopped before the capture ended
        for cid, m in sorted(raw['msgs'].items()):
            ts = sorted(m['times'])
            if len(ts) < 10:
                continue
            period = statistics.median(b - a for a, b in zip(ts, ts[1:]))
            if period <= 0:
                continue
            gap = end - ts[-1]
            if gap > max(10 * period, 0.5):
                add('message_silent', 'warning', {'message': m['name'], 'id': f'0x{cid:X}', 'ecu': ', '.join(x for x in m['senders'] if x not in PLACEHOLDER_SENDERS)[:60] or '?', 'gap_s': round(gap, 1),
                                                  'period_ms': round(period * 1000)}, [m['name']], [r'^U'])
    wheels = [s for s in _by_role(sigs, 'wheel') if s.pos]
    if len(wheels) >= 3:
        n = min(len(w.values) for w in wheels)
        rows = [{w.pos: w.values[k] for w in wheels} for k in range(n)]
        moving = [r for r in rows if statistics.mean(r.values()) > 10]
        if len(moving) >= 5:
            for pos in sorted({w.pos for w in wheels}):  # one wheel against the median of the others, so a single bad wheel is not blamed on its neighbours
                devs, spread = [], []
                for r in moving:
                    others = [v for k, v in r.items() if k != pos]
                    ref = statistics.median(others)
                    if ref > 5 and len(others) >= 2:
                        devs.append((r[pos] - ref) / ref)
                        spread.append((max(others) - min(others)) / ref)
                if len(devs) >= 5 and abs(statistics.median(devs)) > 0.10 and statistics.median(spread) < 0.10:
                    med = statistics.median(devs)
                    add('wheel_speed_mismatch', 'warning', {'wheel': POS_LABEL[pos], 'pct': round(abs(med) * 100), 'direction': 'lower' if med < 0 else 'higher'},
                        [w.name for w in wheels if w.pos == pos], [r'^C', r'^P050[0-3]$', r'^U'])
    rpm, speed = _by_role(sigs, 'engine_rpm'), _by_role(sigs, 'vehicle_speed') or _by_role(sigs, 'wheel')  # some DBCs only carry wheel speeds
    if rpm and speed and raw['has_ts']:  # engine speed dead while the car is moving, judged at the moments the car was moving
        r_t, r_v = rpm[0].times, rpm[0].values
        moving = [t for t, v in zip(speed[0].times, speed[0].values) if v > 20]
        if len(moving) >= 10:
            at = [r_v[min(bisect.bisect_left(r_t, t), len(r_v) - 1)] for t in moving]
            if sum(v < 50 for v in at) / len(at) >= 0.8:
                add('rpm_zero_while_moving', 'warning', {'speed': round(max(speed[0].values))}, [rpm[0].name, speed[0].name], [r'^P033[0-9]', r'^P0500', r'^P0A', r'^U'])
    if rpm and raw['has_ts']:  # steady idle: longest run inside the idle band, judged around its own trend so a slow ramp is not "unstable"
        s = rpm[0]
        best: list[tuple[float, float]] = []
        run: list[tuple[float, float]] = []
        for t, v in zip(s.times, s.values):
            if 300 <= v <= 1100:
                run.append((t, v))
                if run[-1][0] - run[0][0] >= 2 and len(run) > len(best):
                    best = list(run)
            else:
                run = []
        if len(best) >= 20:
            ts, vs = [p[0] for p in best], [p[1] for p in best]
            slope, icpt = statistics.linear_regression(ts, vs)
            sd = statistics.pstdev([v - (slope * t + icpt) for t, v in best])
            if sd > 100:
                add('idle_unstable', 'warning', {'stdev': round(sd), 'low': round(min(vs)), 'high': round(max(vs)), 'duration_s': round(ts[-1] - ts[0], 1)}, [s.name],
                    [r'^P030[0-9]', r'^P0505', r'^P050[67]', r'^P01[0-9]{2}'])
    cool = _by_role(sigs, 'coolant_temp')
    if cool:
        mx = max(max(s.values) for s in cool)
        if mx >= 110:
            add('coolant_hot', 'warning', {'max': round(mx)}, [cool[0].name], [r'^P011[5-9]', r'^P012[58]', r'^P0217', r'^P048', r'^P0117', r'^P0118'])
    bat = _by_role(sigs, 'battery_voltage')
    if bat:
        v = bat[0].values
        running = bool(rpm) and max(rpm[0].values) > 500
        if min(v) < 11.5 or (running and statistics.median(v) < 12.6):
            add('battery_low', 'warning', {'min': round(min(v), 1), 'median': round(statistics.median(v), 1), 'running': running}, [bat[0].name], [r'^P056[0-9]', r'^P062[0-2]', r'^U'])
        elif max(v) > 15.2:
            add('battery_high', 'warning', {'max': round(max(v), 1)}, [bat[0].name], [r'^P0563'])
    return out


def analyse(raw: dict, codes: list[str]) -> list[dict]:
    findings = _rules(raw)
    for n, f in enumerate(findings, 1):
        f['id'] = f'F{n}'
        patterns = f.pop('relates')
        f['relates_to_codes'] = [c for c in codes if any(re.search(rx, c) for rx in patterns)]
    return findings


def summarise(raw: dict) -> tuple[list[dict], list[dict]]:
    msgs = []
    for cid, m in sorted(raw['msgs'].items(), key=lambda kv: -len(kv[1]['times']))[:MAX_MESSAGES_OUT]:
        ts = sorted(m['times'])
        period = statistics.median(b - a for a, b in zip(ts, ts[1:])) if len(ts) > 2 and raw['has_ts'] else None
        msgs.append({'id': f'0x{cid:X}', 'name': m['name'], 'ecu': ', '.join(x for x in m['senders'] if x not in PLACEHOLDER_SENDERS)[:60], 'frames': len(ts), 'period_ms': round(period * 1000) if period else None})
    sigs = sorted(raw['sigs'], key=lambda s: (s.role is None, len(set(s.values)) <= 1, -(max(s.values) - min(s.values))))
    seen, kept = set(), []
    for s in sigs:  # DBCs carry several copies of one measurement: show the most informative one per role
        key = (s.role, s.pos)
        if s.role and key in seen:
            continue
        seen.add(key)
        kept.append(s)
    sigs = kept
    out = []
    for s in sigs[:MAX_SIGNALS_OUT]:
        out.append({'name': s.name, 'message': s.message, 'unit': s.unit, 'role': s.role if s.role != 'wheel' else f'wheel_{s.pos}', 'samples': len(s.values),
                    'min': round(min(s.values), 2), 'max': round(max(s.values), 2), 'mean': round(statistics.mean(s.values), 2), 'last': round(s.values[-1], 2),
                    'constant': len(set(s.values)) <= 1})
    return msgs, out
