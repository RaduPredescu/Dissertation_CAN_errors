"""Car -> vehicle platform -> DBC, resolved from the vendored opendbc catalog (see scripts/build_vehicle_catalog.py).

Nothing here is guessed: a match always names the catalog entry it came from, and `status` says how far to trust it.
"""
from __future__ import annotations
import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

from ..common.car import Car

ROOT = Path(__file__).resolve().parent
MAKE_ALIASES = {'vw': 'volkswagen', 'vag': 'volkswagen', 'mercedes benz': 'mercedes', 'chevy': 'chevrolet'}

# opendbc ships some DBC files that no car platform references yet. They are offered as unverified candidates, never as a match.
UNREFERENCED_CANDIDATES = {
    'volkswagen': [{'dbc': 'vw_mqbevo', 'min_year': 2024,
                    'note': 'MQB Evo layout shipped by opendbc but not referenced by any car platform in the pinned commit; '
                            'fit to this car is not verified.'}],
}


def norm(text: str) -> str:
    text = unicodedata.normalize('NFKD', text).encode('ascii', 'ignore').decode()
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', text.lower()).split())


def norm_make(make: str) -> str:
    n = norm(make)
    return MAKE_ALIASES.get(n, n)


@lru_cache(maxsize=1)
def catalog() -> dict:
    return json.loads((ROOT / 'catalog.json').read_text(encoding='utf-8'))


@lru_cache(maxsize=1)
def _index() -> list[dict]:
    rows = []
    for p in catalog()['platforms']:
        for c in p['cars']:
            rows.append({'make_n': norm_make(c['make']), 'model_t': tuple(norm(c['model']).split()), 'car': c, 'platform': p})
    return rows


@lru_cache(maxsize=1)
def vehicle_tree() -> dict[str, dict[str, list[list[int]]]]:
    """{make: {model: [[year_from, year_to], ...]}} for pickers. Trim notes in parentheses are dropped and touching ranges merged."""
    raw: dict[str, dict[str, list[tuple[int, int]]]] = {}
    for r in _index():
        c = r['car']
        raw.setdefault(c['make'], {}).setdefault(re.sub(r'\s*\(.*?\)', '', c['model']).strip(), []).append((c['year_from'], c['year_to']))
    tree = {}
    for make in sorted(raw, key=norm):
        tree[make] = {}
        for model, spans in sorted(raw[make].items(), key=lambda kv: norm(kv[0])):
            merged: list[list[int]] = []
            for a, b in sorted(spans):
                if merged and a <= merged[-1][1] + 1:
                    merged[-1][1] = max(merged[-1][1], b)
                else:
                    merged.append([a, b])
            tree[make][model] = merged
    return tree


@lru_cache(maxsize=1)
def engine_options() -> dict[str, dict[str, list[dict]]]:
    return json.loads((ROOT / 'engines.json').read_text(encoding='utf-8'))['engines']


def known_makes() -> list[str]:
    return sorted({r['car']['make'] for r in _index()})


def _model_score(wanted: tuple[str, ...], listed: tuple[str, ...]) -> float:
    """Whole-word prefix match. 'tiguan iii ct' matches listed 'tiguan' (1.0); 'golf' matches listed 'golf gti' only weakly (0.5)."""
    if not wanted or not listed:
        return 0.0
    if wanted[:len(listed)] == listed:
        return float(len(listed))
    if listed[:len(wanted)] == wanted:
        return 0.5 * len(wanted)
    return 0.0


def _entry(row: dict) -> dict:
    return dict(row['car'])


def _dbc_block(platform: dict) -> dict:
    main = platform['dbc']
    return {'name': main, 'file': f'dbc/{main}.dbc' if main else None, 'extra': platform['dbc_extra']}


def lookup(car: Car) -> dict:
    make_n = norm_make(car.make)
    rows = [r for r in _index() if r['make_n'] == make_n]
    base = {'car': car.label(), 'make_known': bool(rows), 'candidates': [], 'notes': []}
    if not rows:
        return {**base, 'status': 'unsupported_make', 'platform': None, 'matched': None, 'dbc': None,
                'notes': [f'No catalog entry for make "{car.make}". Known makes: {", ".join(known_makes())}.']}
    wanted = tuple(norm(car.model).split())
    scored = [(s, r) for r in rows if (s := _model_score(wanted, r['model_t'])) > 0]
    if not scored:
        return {**base, 'status': 'platform_unknown', 'platform': None, 'matched': None, 'dbc': None,
                'notes': [f'Make "{car.make}" is in the catalog but model "{car.model}" is not.']}
    best = max(s for s, _ in scored)
    scored = [r for s, r in scored if s == best]
    year = car.year

    def gap(r):
        c = r['car']
        return 0 if year is None or c['year_from'] <= year <= c['year_to'] else min(abs(year - c['year_from']), abs(year - c['year_to']))

    chosen = min(scored, key=gap)
    g = gap(chosen)
    out = {**base, 'platform': chosen['platform']['platform'], 'matched': _entry(chosen), 'dbc': _dbc_block(chosen['platform'])}
    if year is None:
        out['status'] = 'model_only'
        out['notes'].append('No model year given; the platform is a best match by model name only.')
    elif g == 0:
        out['status'] = 'verified'
    else:
        out['status'] = 'year_outside_listed_range'
        c = chosen['car']
        out['year_gap'] = g
        out['notes'].append(f'{c["make"]} {c["model"]} is listed for {c["year_from"]}-{c["year_to"]} only; {year} is outside that range, '
                            'so this may be an older generation with a different bus layout.')
    if out['status'] != 'verified' and year is not None:
        for cand in UNREFERENCED_CANDIDATES.get(make_n, []):
            if year >= cand['min_year']:
                out['candidates'].append({'dbc': cand['dbc'], 'file': f'dbc/{cand["dbc"]}.dbc', 'verified': False, 'note': cand['note']})
    return out


def platform_by_id(platform_id: str) -> dict | None:
    return next((p for p in catalog()['platforms'] if p['platform'] == platform_id), None)


def platform_choices(make: str) -> list[dict]:
    """Compact list handed to the LLM fallback: only platforms of the car's own make."""
    make_n = norm_make(make)
    seen: dict[str, dict] = {}
    for r in _index():
        if r['make_n'] == make_n:
            seen.setdefault(r['platform']['platform'], {'platform': r['platform']['platform'], 'cars': []})['cars'].append(
                f'{r["car"]["model"]} {r["car"]["year_from"]}-{r["car"]["year_to"]}')
    return list(seen.values())


_COMMENT = re.compile(r'^CM_[ \t]+(?:(?:BO_|SG_|BU_|EV_)[ \t]+\S+[ \t]+(?:\S+[ \t]+)?|\d+[ \t]+)?"(?:[^"\\]|\\.)*"[ \t]*;?', re.M)
_ATTR = re.compile(r'^BA(_DEF|_DEF_DEF)?_\s.*$', re.M)
_BARE_DECIMAL = re.compile(r'(?<=[(\[|,])(-?)\.(?=\d)')
_BO = re.compile(r'^BO_ (\d+) (\w+)', re.M)
_VAL = re.compile(r'^VAL_ (\d+) (\w+)', re.M)
_SG = re.compile(r'^( SG_ )(\d\w*)', re.M)


def _sanitize(text: str) -> tuple[str, list[str]]:
    """opendbc DBCs target comma.ai's own parser. Apply the small, behaviour-neutral fixes cantools needs; files on disk stay untouched."""
    fixes = []

    def sub(label, pattern, repl, t):
        out, n = pattern.subn(repl, t)
        if n:
            fixes.append(f'{label} x{n}')
        return out

    text = sub('dropped comments and attributes', _COMMENT, '', text)
    text = sub('dropped attributes', _ATTR, '', text)
    text = sub('bare decimals', _BARE_DECIMAL, r'\g<1>0.', text)
    ext = lambda m: f'{m.group(0).split()[0]} {int(m.group(1)) | 0x80000000 if int(m.group(1)) > 0x7FF else m.group(1)} {m.group(2)}'
    text = sub('extended-id flag', _BO, ext, text)
    text = _VAL.sub(ext, text)
    text = sub('names starting with a digit', re.compile(r'^(BO_ \d+ )(\d\w*)', re.M), r'\g<1>_\2', text)
    text = _SG.sub(r'\1_\2', text)
    return text, fixes


@lru_cache(maxsize=64)
def load_db(name: str):
    import cantools
    path = ROOT / 'dbc' / f'{name}.dbc'
    try:
        return cantools.database.load_file(str(path), strict=False), []
    except Exception:
        text, fixes = _sanitize(path.read_text(encoding='utf-8', errors='replace'))
    try:
        return cantools.database.load_string(text, 'dbc', strict=False), fixes
    except Exception:
        text, n = re.subn(r'^VAL(_TABLE)?_[ \t].*$', '', text, flags=re.M)
        return cantools.database.load_string(text, 'dbc', strict=False), [*fixes, f'dropped value tables x{n}']


@lru_cache(maxsize=64)
def dbc_summary(name: str, detail: bool = False) -> dict:
    db, fixes = load_db(name)
    messages = [{'id': f'0x{m.frame_id:X}', 'name': m.name, 'length': m.length, 'senders': list(m.senders), 'signals': len(m.signals)}
                for m in db.messages]
    out = {'name': name, 'messages': len(messages), 'signals': sum(m['signals'] for m in messages),
           'nodes': sorted({n.name for n in db.nodes}), 'load_fixes': fixes}
    if detail:
        out['message_list'] = messages
    return out
