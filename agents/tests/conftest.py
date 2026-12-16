import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault('LLM_MODE', 'mock')
os.environ['PROFILES_DIR'] = str(ROOT / 'profiles')

OBS = ROOT.parent / 'CAN_Simulator_VW_dashboard_v2' / 'output' / 'observations'
EVAL = ROOT.parent / 'CAN_Simulator_VW_dashboard_v2' / 'output' / 'evaluation'


def load_bundle(scenario: str) -> dict:
    d = OBS / scenario
    rd = lambda n: [json.loads(l) for l in (d / n).read_text(encoding='utf-8').splitlines() if l.strip()]
    return {'telemetry': rd('telemetry.jsonl'), 'frames': rd('frames.jsonl'),
            'candump': (d / 'candump.log').read_text(encoding='utf-8')}


import pytest


@pytest.fixture(autouse=True)
def _clear_forum_cache():
    from candiag.forum import core
    core.CACHE.clear()
    yield
    core.CACHE.clear()
