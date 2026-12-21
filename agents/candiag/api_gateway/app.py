"""API gateway: the only public entry to the diagnosis flow. Forwards an allow-list of routes to the orchestrator.

Browsers never learn the orchestrator address or its key. If PUBLIC_API_KEY is set, protected routes need it as X-API-Key;
the orchestrator's own key (ORCHESTRATOR_API_KEY) is added server-side and never taken from the client.
"""
from __future__ import annotations
import hmac
import os
import re

import httpx
from fastapi import HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from ..common.service import create_app

app = create_app('api-gateway', public=True)
app.state.transport = None  # tests inject an httpx.BaseTransport
SESSION_ID = re.compile(r'^[0-9a-f]{32}$')
MAX_BODY = int(os.environ.get('MAX_BODY_BYTES', '3000000'))

if os.environ.get('CORS_ORIGINS'):  # only for running UI and gateway on different origins locally; same origin needs none
    app.add_middleware(CORSMiddleware, allow_origins=[o.strip() for o in os.environ['CORS_ORIGINS'].split(',') if o.strip()],
                       allow_methods=['GET', 'POST'], allow_headers=['content-type', 'x-api-key'])


def check_key(request: Request) -> None:
    expected = os.environ.get('PUBLIC_API_KEY')
    if not expected:
        return
    given = request.headers.get('x-api-key', '')
    if not hmac.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail='missing or invalid API key')


def forward(request: Request, method: str, path: str, body: bytes | None = None) -> Response:
    base = os.environ.get('ORCHESTRATOR_URL', 'http://diag-orchestrator.diag-orchestrator.svc.cluster.local:8080').rstrip('/')
    headers = {'content-type': request.headers.get('content-type', 'application/json')}
    if request.headers.get('x-request-id'):
        headers['x-request-id'] = request.headers['x-request-id'][:64]
    if os.environ.get('ORCHESTRATOR_API_KEY'):
        headers['x-api-key'] = os.environ['ORCHESTRATOR_API_KEY']
    try:
        with httpx.Client(timeout=float(os.environ.get('UPSTREAM_TIMEOUT_S', '330')), transport=app.state.transport) as c:
            r = c.request(method, f'{base}{path}', params=request.query_params, content=body, headers=headers)
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail='the diagnosis service timed out')
    except httpx.TransportError:
        raise HTTPException(status_code=502, detail='the diagnosis service is unreachable')
    return Response(content=r.content, status_code=r.status_code, media_type=r.headers.get('content-type', 'application/json'))


async def read_body(request: Request) -> bytes:
    if int(request.headers.get('content-length') or 0) > MAX_BODY:
        raise HTTPException(status_code=413, detail='request body too large')
    body = await request.body()
    if len(body) > MAX_BODY:
        raise HTTPException(status_code=413, detail='request body too large')
    return body


@app.get('/api/v1/vehicles')
def vehicles(request: Request):
    return forward(request, 'GET', '/v1/vehicles')


@app.get('/api/v1/vehicles/match')
def vehicle_match(request: Request):
    return forward(request, 'GET', '/v1/vehicles/match')


@app.post('/api/v1/vehicles/sample')
async def vehicle_sample(request: Request):
    check_key(request)
    return forward(request, 'POST', '/v1/vehicles/sample', await read_body(request))


@app.post('/api/v1/vehicles/describe')
async def vehicle_describe(request: Request):
    check_key(request)
    return forward(request, 'POST', '/v1/vehicles/describe', await read_body(request))


@app.post('/api/v1/diagnose')
async def diagnose(request: Request):
    check_key(request)
    return forward(request, 'POST', '/v1/diagnose', await read_body(request))


@app.post('/api/v1/diagnose/{session_id}/answers')
async def answers(session_id: str, request: Request):
    check_key(request)
    if not SESSION_ID.match(session_id):
        raise HTTPException(status_code=404, detail='unknown or expired session')
    return forward(request, 'POST', f'/v1/diagnose/{session_id}/answers', await read_body(request))


@app.get('/api/v1/diagnose/{session_id}')
def session(session_id: str, request: Request):
    check_key(request)
    if not SESSION_ID.match(session_id):
        raise HTTPException(status_code=404, detail='unknown or expired session')
    return forward(request, 'GET', f'/v1/diagnose/{session_id}')


@app.get('/api/v1/status')
def status(request: Request):
    if not os.environ.get('PUBLIC_API_KEY'):  # the deep check makes live LLM calls: never expose it without a key
        raise HTTPException(status_code=404, detail='not found')
    check_key(request)
    return forward(request, 'GET', '/v1/status')
