import json

import httpx
from fastapi.testclient import TestClient

from candiag.canfilter.app import app as canfilter
from candiag.formatter.app import app as formatter
from candiag.forum_a.app import app as forum_a
from candiag.forum_b.app import app as forum_b
from candiag.scenario.app import app as scenario
from candiag.signals.app import app as signals
from candiag.symptoms.app import app as symptoms
from candiag.validator.app import app as validator
from candiag.vehicle.app import app as vehicle
from candiag.workshops.app import app as workshops

DIAG_APPS = {'canfilter': canfilter, 'forum-a': forum_a, 'forum-b': forum_b, 'symptoms': symptoms,
             'validator': validator, 'formatter': formatter, 'vehicle': vehicle, 'workshops': workshops, 'signals': signals, 'scenario': scenario}


class DiagRouter(httpx.BaseTransport):
    """Routes http://<agent>.test/... to the in-process FastAPI app. overrides: {agent: fn(body, path) -> (status, json) | None}."""

    def __init__(self, overrides=None):
        self.clients = {k: TestClient(a) for k, a in DIAG_APPS.items()}
        self.overrides = overrides or {}
        self.calls: list[tuple[str, str]] = []

    def handle_request(self, request):
        agent = request.url.host.split('.')[0]
        self.calls.append((agent, request.url.path))
        if agent in self.overrides and request.method == 'POST':
            out = self.overrides[agent](json.loads(request.content), request.url.path)
            if out is not None:
                return httpx.Response(out[0], json=out[1])
        if request.method == 'GET':
            r = self.clients[agent].get(request.url.path)
        else:
            fwd = {k: v for k, v in request.headers.items() if k.lower() in ('content-type', 'a2a-version', 'a2a-extensions', 'x-request-id')}
            r = self.clients[agent].post(request.url.path, content=request.content, headers={'content-type': 'application/json', **fwd})
        return httpx.Response(r.status_code, content=r.content, headers={'content-type': 'application/json'})
