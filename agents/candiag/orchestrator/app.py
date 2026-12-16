"""Orchestrator: single entry point that drives the decoder -> detector -> analyst -> solutions -> verifier chain."""
from __future__ import annotations
import json
import os
from collections import OrderedDict
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel

from ..common.profile import list_profiles
from ..common.service import create_app, profile_or_404
from .pipeline import AGENTS, AgentError, Pipeline

app = create_app('orchestrator')
app.state.transport = None
_REPORTS: OrderedDict[str, dict] = OrderedDict()
_MAX_REPORTS = 200


def agent_urls() -> dict[str, str]:
    defaults = {a: f'http://{a}.agent-{a}.svc.cluster.local:8080' for a in AGENTS}
    return {a: os.environ.get(f'{a.upper()}_URL', defaults[a]) for a in AGENTS}


class DiagnoseRequest(BaseModel):
    profile_id: str
    telemetry: list[dict] | None = None
    frames: list[dict] | None = None
    candump: str | None = None


@app.get('/v1/profiles')
def profiles():
    return [profile_or_404(p).summary() for p in list_profiles()]


@app.post('/v1/diagnose')
def diagnose(req: DiagnoseRequest):
    profile = profile_or_404(req.profile_id)
    pipe = Pipeline(agent_urls(), transport=app.state.transport,
                    timeout_s=float(os.environ.get('AGENT_TIMEOUT_S', '180')),
                    max_repairs=int(os.environ.get('MAX_REPAIRS', '2')))
    try:
        report = pipe.run(profile, req.model_dump(exclude={'profile_id'}, exclude_none=True))
    except AgentError as exc:
        raise HTTPException(status_code=502, detail={'agent': exc.agent, 'status': exc.status, 'error': exc.detail})
    _REPORTS[report['report_id']] = report
    while len(_REPORTS) > _MAX_REPORTS:
        _REPORTS.popitem(last=False)
    out_dir = os.environ.get('REPORTS_DIR')
    if out_dir:
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        Path(out_dir, f"{report['report_id']}.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding='utf-8')
    return report


@app.get('/v1/reports/{report_id}')
def get_report(report_id: str):
    if report_id not in _REPORTS:
        raise HTTPException(status_code=404, detail='report not found (in-memory store; see REPORTS_DIR for persisted copies)')
    return _REPORTS[report_id]
