"""Build candiag/vehicle/catalog.json and vendor DBC files from a local opendbc checkout (MIT, comma.ai).

  git clone --depth 1 https://github.com/commaai/opendbc.git /tmp/opendbc
  python scripts/build_vehicle_catalog.py /tmp/opendbc

For every brand the script walks opendbc/car/<brand>/values.py with `ast`, reads the CarDocs names ("Volkswagen Tiguan 2018-24")
and the DBC names the platform config points to. The *_generated DBCs are built first with opendbc's own
generator (dbc/generator/generator.py), then every DBC a platform points to is vendored. Platforms whose main DBC is not
available stay in the catalog with `dbc: null`, so lookups still name the platform but never claim a decoder.
"""
from __future__ import annotations
import ast
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / 'candiag' / 'vehicle'
TWO_WORD_MAKES = {'land rover', 'alfa romeo', 'aston martin', 'rolls royce'}
YEARS = re.compile(r'\s(\d{4})(?:-(\d{2,4}))?$')


def _consts(node: ast.AST) -> list[str]:
    return [n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _class_dbcs(tree: ast.Module) -> dict[str, list[str]]:
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    own: dict[str, list[str]] = {}
    for name, node in classes.items():
        names = []
        for stmt in ast.walk(node):
            if isinstance(stmt, ast.AnnAssign) and getattr(stmt.target, 'id', '') == 'dbc_dict' and stmt.value is not None:
                names += _consts(stmt.value)
            if isinstance(stmt, ast.Assign) and any(getattr(t, 'attr', '') == 'dbc_dict' for t in stmt.targets):
                names += _consts(stmt.value)
        own[name] = names

    def resolve(name: str, seen=()) -> list[str]:
        if name in seen or name not in classes:
            return []
        if own[name]:
            return own[name]
        for base in classes[name].bases:
            b = base.id if isinstance(base, ast.Name) else getattr(base, 'value', None) and getattr(base.value, 'id', None)
            found = resolve(b, (*seen, name)) if b else []
            if found:
                return found
        return []

    return {n: resolve(n) for n in classes}


def split_name(text: str) -> dict | None:
    m = YEARS.search(text)
    if not m:
        return None
    y0 = int(m.group(1))
    y1 = m.group(2)
    y1 = y0 if not y1 else (int(y1) if len(y1) == 4 else int(str(y0)[:2] + y1))
    head = text[:m.start()].strip()
    words = head.split()
    n = 2 if ' '.join(words[:2]).lower() in TWO_WORD_MAKES else 1
    if len(words) <= n:
        return None
    return {'make': ' '.join(words[:n]), 'model': ' '.join(words[n:]), 'year_from': y0, 'year_to': y1}


def brand_platforms(values_py: Path, dbc_files: set[str]) -> list[dict]:
    tree = ast.parse(values_py.read_text(encoding='utf-8'))
    class_dbcs = _class_dbcs(tree)
    cars = next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'CAR'), None)
    if cars is None:
        return []
    out = []
    for stmt in cars.body:
        if not (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call) and isinstance(stmt.targets[0], ast.Name)):
            continue
        call = stmt.value
        cfg = call.func.id if isinstance(call.func, ast.Name) else ''
        docs = []
        for node in ast.walk(call):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id.endswith('Docs') and node.args \
                    and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                parsed = split_name(node.args[0].value)
                if parsed:
                    docs.append(parsed)
        if not docs:
            continue
        referenced = [c for kw in call.keywords if kw.arg == 'dbc_dict' for c in _consts(kw.value)]
        referenced += [c for a in call.args[2:] for c in _consts(a)]
        referenced = referenced or class_dbcs.get(cfg, [])
        names = [d for d in dict.fromkeys(referenced) if f'{d}.dbc' in dbc_files]
        main = names[0] if names else None  # first entry of dbc_dict is the powertrain bus
        generated = [d for d in dict.fromkeys(referenced) if d.endswith('_generated')]
        out.append({'platform': stmt.targets[0].id, 'config': cfg, 'cars': docs,
                    'dbc': main if main and f'{main}.dbc' in dbc_files else None,
                    'dbc_extra': [d for d in names[1:] if f'{d}.dbc' in dbc_files], 'generated_dbc': generated})
    return out


def main(repo: Path) -> None:
    dbc_dir = repo / 'opendbc' / 'dbc'
    subprocess.run([sys.executable, str(dbc_dir / 'generator' / 'generator.py')], cwd=repo, env={'PYTHONPATH': str(repo), 'PATH': ''}, check=True)
    dbc_files = {p.name for p in dbc_dir.glob('*.dbc')}
    commit = subprocess.run(['git', '-C', str(repo), 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
    platforms = []
    for values in sorted((repo / 'opendbc' / 'car').glob('*/values.py')):
        for p in brand_platforms(values, dbc_files):
            platforms.append({'brand_module': values.parent.name, **p})
    used = sorted({p['dbc'] for p in platforms if p['dbc']} | {e for p in platforms for e in p['dbc_extra']})
    # Unreferenced files that matter for the 2025 Tiguan III question stay available as explicit candidates.
    used = sorted(set(used) | {'vw_mqbevo'})
    out_dbc = OUT / 'dbc'
    shutil.rmtree(out_dbc, ignore_errors=True)
    out_dbc.mkdir(parents=True)
    for name in used:
        shutil.copy(dbc_dir / f'{name}.dbc', out_dbc / f'{name}.dbc')
    (OUT / 'catalog.json').write_text(json.dumps({
        'source': {'repo': 'https://github.com/commaai/opendbc', 'commit': commit, 'license': 'MIT (c) 2020 Comma.ai, Inc.'},
        'platforms': platforms}, indent=1, ensure_ascii=False), encoding='utf-8')
    shutil.copy(repo / 'LICENSE', OUT / 'LICENSE_opendbc.txt')
    n_cars = sum(len(p['cars']) for p in platforms)
    print(f'{len(platforms)} platforms, {n_cars} car entries, {len(used)} DBC files vendored, '
          f'{sum(1 for p in platforms if not p["dbc"])} platforms without a plain DBC')


if __name__ == '__main__':
    main(Path(sys.argv[1]))
