"""Shared FastAPI scaffolding for every agent pod."""
from __future__ import annotations
import logging
import os
import time

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse



def create_app(role: str, ready_check=None, public: bool = False) -> FastAPI:
    logging.basicConfig(level=os.environ.get('LOG_LEVEL', 'INFO'),
                        format=f'%(asctime)s {role} %(levelname)s %(message)s')
    # public=True: no /docs, /redoc or /openapi.json on services reachable from the internet
    app = FastAPI(title=f'candiag-{role}', version='0.1.0', **({'docs_url': None, 'redoc_url': None, 'openapi_url': None} if public else {}))
    log = logging.getLogger(role)

    @app.middleware('http')
    async def timing(request: Request, call_next):
        start = time.perf_counter()
        response = await call_next(request)
        if request.url.path not in ('/healthz', '/readyz'):
            log.info('%s %s -> %s in %.0f ms rid=%s', request.method, request.url.path, response.status_code,
                     (time.perf_counter() - start) * 1000, request.headers.get('x-request-id', '-'))
        return response

    @app.get('/healthz')
    def healthz():
        return {'status': 'ok', 'role': role}

    @app.get('/readyz')
    def readyz():
        problem = ready_check() if ready_check else None
        if problem:
            return JSONResponse(status_code=503, content={'status': 'not_ready', 'role': role, 'reason': problem})
        return {'status': 'ready', 'role': role}

    return app

