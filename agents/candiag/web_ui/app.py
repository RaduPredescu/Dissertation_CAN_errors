"""Web UI: serves the single-page app and nothing else. The browser talks to the API gateway (same origin via the ingress)."""
from __future__ import annotations
import os
import re
from html import escape
from pathlib import Path

from fastapi.responses import HTMLResponse

from ..common.service import create_app

app = create_app('web-ui', public=True)
PAGE = Path(__file__).with_name('index.html')
_API_BASE = re.compile(r'^(?:(?:/[A-Za-z0-9._~-]+)*|https?://[A-Za-z0-9.\-:\[\]]+(?:/[A-Za-z0-9._~-]+)*)$')


def api_base() -> str:
    value = os.environ.get('API_BASE', '/api')
    if not _API_BASE.match(value):
        raise ValueError(f'API_BASE must be a path like /api or an http(s) origin, got {value!r}')
    return value


def render() -> tuple[str, str]:
    base, mode = api_base(), 'demo' if os.environ.get('UI_MODE') == 'demo' else 'production'
    html = PAGE.read_text(encoding='utf-8')
    html = html.replace('<meta name="api-base" content="">', f'<meta name="api-base" content="{escape(base, quote=True)}">', 1)
    html = html.replace('<meta name="ui-mode" content="demo">', f'<meta name="ui-mode" content="{mode}">', 1)
    origin = re.match(r'^https?://[^/]+', base)
    csp = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
           f"connect-src 'self'{' ' + origin.group(0) if origin else ''}; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
    return html, csp


@app.get('/', response_class=HTMLResponse, include_in_schema=False)
def index():
    html, csp = render()
    return HTMLResponse(html, headers={'Content-Security-Policy': csp, 'X-Content-Type-Options': 'nosniff',
                                       'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY', 'Cache-Control': 'no-cache'})
