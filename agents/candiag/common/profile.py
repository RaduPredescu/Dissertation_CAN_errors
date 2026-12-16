"""Vehicle profiles: DBC reference, signal vocabulary, detection rules and knowledge pack."""
from __future__ import annotations
import os
import re
from functools import lru_cache
from pathlib import Path

import yaml

from .expr import compile_expr, names_in

DEFAULT_PROFILES_DIR = Path(__file__).resolve().parents[2] / 'profiles'


def profiles_dir() -> Path:
    return Path(os.environ.get('PROFILES_DIR', DEFAULT_PROFILES_DIR))


class ProfileNotFound(KeyError):
    pass


class Profile:
    def __init__(self, root: Path, data: dict):
        self.root = root
        self.data = data
        self.id: str = data['id']
        self.language: str = data.get('language', 'en')
        self.signals: dict = data.get('signals', {})
        self.rules: list[dict] = data.get('rules', [])
        self.rules_by_id = {r['id']: r for r in self.rules}
        self.derived = {k: compile_expr(v) for k, v in data.get('derived', {}).items()}
        self.derived_src: dict = data.get('derived', {})
        self._compiled = {r['id']: compile_expr(r['condition']) for r in self.rules}
        self.suppresses: dict = data.get('suppresses', {})
        self.can_signal_map: dict = data.get('can_signal_map', {})
        self.presence_signals: dict = data.get('presence_signals', {})
        self.sample_period_s: float = float(data.get('sample_period_s', 0.5))
        self.ground_truth_map: dict = data.get('ground_truth_map', {})
        self.caveats: list[str] = data.get('caveats', [])
        self._validate()

    def _validate(self):
        known = set(self.signals) | set(self.derived)
        for rule_id, tree in self._compiled.items():
            unknown = names_in(tree) - known
            if unknown:
                raise ValueError(f'profile {self.id}: rule {rule_id} references unknown signals {sorted(unknown)}')
            for sig in self.rules_by_id[rule_id].get('evidence_signals', []):
                if sig not in known:
                    raise ValueError(f'profile {self.id}: rule {rule_id} evidence signal {sig} is undefined')

    def compiled(self, rule_id: str):
        return self._compiled[rule_id]

    @property
    def dbc_path(self) -> Path | None:
        rel = self.data.get('dbc')
        return (self.root / rel) if rel else None

    def summary(self) -> dict:
        return {'id': self.id, 'vehicle': self.data.get('vehicle', {}), 'language': self.language,
                'rules': [r['id'] for r in self.rules], 'signals': sorted(self.signals)}

    def knowledge_chunks(self) -> list[dict]:
        """Chunks used by RAG: knowledge/*.md split by '## ' headings, plus one chunk per rule."""
        chunks = []
        kdir = self.root / 'knowledge'
        if kdir.is_dir():
            for path in sorted(kdir.glob('*.md')):
                for i, (title, body) in enumerate(_split_markdown(path.read_text(encoding='utf-8'))):
                    chunks.append({'id': f'kb:{path.stem}#{i}', 'title': title, 'text': body, 'source': path.name})
        for r in self.rules:
            lines = [r['hypothesis'], 'Cauze alternative: ' + '; '.join(r.get('alternatives', [])),
                     'Verificări: ' + '; '.join(r.get('checks', []))]
            if r.get('dtc'):
                lines.append(f"DTC asociat: {r['dtc']} ({r.get('dtc_note') or 'nota lipsă'})")
            chunks.append({'id': f"rule:{r['id']}", 'title': r['label'], 'text': '\n'.join(lines), 'source': 'profile.rules'})
        return chunks


def _split_markdown(text: str) -> list[tuple[str, str]]:
    parts, title, buf = [], None, []
    for line in text.splitlines():
        if line.startswith('## '):
            if title and buf:
                parts.append((title, '\n'.join(buf).strip()))
            title, buf = line[3:].strip(), []
        elif line.startswith('# '):
            continue
        elif title is not None:
            buf.append(line)
    if title and buf:
        parts.append((title, '\n'.join(buf).strip()))
    return parts


_ID_RE = re.compile(r'^[A-Za-z0-9_\-]+$')


@lru_cache(maxsize=16)
def load_profile(profile_id: str) -> Profile:
    if not _ID_RE.match(profile_id):
        raise ProfileNotFound(profile_id)
    root = profiles_dir() / profile_id
    path = root / 'profile.yaml'
    if not path.is_file():
        raise ProfileNotFound(profile_id)
    return Profile(root, yaml.safe_load(path.read_text(encoding='utf-8')))


def list_profiles() -> list[str]:
    base = profiles_dir()
    return sorted(p.name for p in base.iterdir() if (p / 'profile.yaml').is_file()) if base.is_dir() else []
