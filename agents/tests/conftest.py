import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault('LLM_MODE', 'mock')

OBS = ROOT.parent / 'CAN_Simulator_VW_dashboard_v2' / 'output' / 'observations'
EVAL = ROOT.parent / 'CAN_Simulator_VW_dashboard_v2' / 'output' / 'evaluation'


import pytest


@pytest.fixture(autouse=True)
def _clear_forum_cache():
    from candiag.forum import core
    core.CACHE.clear()
    yield
    core.CACHE.clear()
