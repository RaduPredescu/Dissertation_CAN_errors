"""Decoder agent (deterministic): raw capture -> normalized signal rows + bus statistics."""
from __future__ import annotations
import re
from statistics import mean

from pydantic import BaseModel

from ..common.profile import Profile
from ..common.service import create_app, profile_or_404

app = create_app('decoder')

_CANDUMP_RE = re.compile(r'^\((?P<ts>[\d.]+)\)\s+\S+\s+(?P<id>[0-9A-Fa-f]+)(?P<sep>##?)(?P<data>[0-9A-Fa-f]*)\s*$')


class DecodeRequest(BaseModel):
    profile_id: str
    telemetry: list[dict] | None = None
    frames: list[dict] | None = None
    candump: str | None = None


def frames_from_candump(profile: Profile, text: str) -> list[dict]:
    import cantools
    if not profile.dbc_path or not profile.dbc_path.is_file():
        raise ValueError(f'profile {profile.id} has no DBC; cannot decode a raw candump')
    db = cantools.database.load_file(str(profile.dbc_path), strict=False)
    frames, t0 = [], None
    for line in text.splitlines():
        m = _CANDUMP_RE.match(line.strip())
        if not m:
            continue
        ts = float(m['ts'])
        t0 = ts if t0 is None else t0
        data_hex = m['data'][1:] if m['sep'] == '##' else m['data']  # CAN FD: first nibble = flags
        try:
            msg = db.get_message_by_frame_id(int(m['id'], 16))
            signals = msg.decode(bytes.fromhex(data_hex), decode_choices=False, scaling=True,
                                 allow_truncated=True, allow_excess=True)
        except Exception:  # unknown ID or undecodable payload: keep as an opaque frame
            frames.append({'t_s': round(ts - t0, 3), 'can_id': f"0x{int(m['id'], 16):X}", 'message': None,
                           'signals': {}})
            continue
        frames.append({'t_s': round(ts - t0, 3), 'can_id': f"0x{msg.frame_id:X}", 'message': msg.name,
                       'ecu': (msg.senders or [None])[0], 'signals': {k: float(v) for k, v in signals.items()}})
    return frames


def rows_from_frames(profile: Profile, frames: list[dict], duration: float) -> list[dict]:
    """Resample CAN-visible signals to a fixed grid. Only signals mapped in the profile appear."""
    dt = profile.sample_period_s
    n = int(duration / dt) + 1
    rows = [{'t_s': round(i * dt, 3)} for i in range(n)]
    ordered = sorted(frames, key=lambda f: f['t_s'])
    last_seen: dict[str, float] = {}
    idx = 0
    latest: dict[str, float] = {}
    for row in rows:
        t = row['t_s']
        while idx < len(ordered) and ordered[idx]['t_s'] <= t + 1e-9:
            f = ordered[idx]
            for sig, key in profile.can_signal_map.get(f.get('message'), {}).items():
                if sig in f.get('signals', {}):
                    latest[key] = f['signals'][sig]
            if f.get('message') in profile.presence_signals:
                last_seen[profile.presence_signals[f['message']]] = f['t_s']
            idx += 1
        row.update(latest)
        for key, seen in last_seen.items():
            row[key] = (t - seen) <= 3 * dt + 1e-9
    return rows


def bus_stats(frames: list[dict]) -> dict:
    by_msg: dict[str, list[float]] = {}
    for f in frames:
        by_msg.setdefault(f.get('message') or f.get('can_id'), []).append(f['t_s'])
    out = {}
    for name, times in by_msg.items():
        times.sort()
        gaps = [b - a for a, b in zip(times, times[1:]) if b > a]
        out[name] = {'frames': len(times), 'first_s': times[0], 'last_s': times[-1],
                     'max_gap_s': round(max(gaps), 3) if gaps else 0.0}
    return out


def signal_stats(rows: list[dict]) -> dict:
    keys = sorted({k for r in rows for k in r if k != 't_s'})
    out = {}
    for k in keys:
        vals = [r[k] for r in rows if k in r and isinstance(r[k], (int, float)) and not isinstance(r[k], bool)]
        if vals:
            out[k] = {'min': round(min(vals), 3), 'max': round(max(vals), 3), 'mean': round(mean(vals), 3),
                      'last': vals[-1]}
        else:
            flags = [r[k] for r in rows if isinstance(r.get(k), bool)]
            if flags:
                out[k] = {'true_ratio': round(sum(flags) / len(flags), 3), 'last': flags[-1]}
    return out


@app.post('/v1/run')
def run(req: DecodeRequest):
    profile = profile_or_404(req.profile_id)
    if not (req.telemetry or req.frames or req.candump):
        from fastapi import HTTPException
        raise HTTPException(status_code=422, detail='provide telemetry, frames or candump')
    frames = req.frames
    if frames is None and req.candump:
        frames = frames_from_candump(profile, req.candump)
    duration = max([r['t_s'] for r in (req.telemetry or [])] + [f['t_s'] for f in (frames or [])] + [0.0])
    if req.telemetry:
        rows, source = req.telemetry, 'telemetry'
    else:
        rows, source = rows_from_frames(profile, frames or [], duration), 'can_frames_only'
    unmapped = sorted(s for s in profile.signals if not any(s in r for r in rows))
    return {'profile_id': profile.id, 'source': source, 'duration_s': duration, 'rows': rows,
            'bus_stats': bus_stats(frames) if frames else {}, 'signal_stats': signal_stats(rows),
            'signals_unavailable': unmapped, 'frame_count': len(frames or [])}
