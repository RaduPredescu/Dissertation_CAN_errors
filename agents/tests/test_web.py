"""Web UI + API gateway: the browser-facing path UI -> gateway -> orchestrator, and the manifests that expose it."""
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from helpers import DiagRouter
from candiag.api_gateway import app as gateway_mod
from candiag.diag_orchestrator.app import app as orch
from candiag.web_ui import app as ui_mod

CAR = {'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2022}
F_P0133 = '(1.0) can0 7E8#0643010133' + '0000'
K8S = Path(__file__).resolve().parents[1] / 'deploy' / 'k8s'


class ToOrchestrator(httpx.BaseTransport):
    def __init__(self):
        self.client, self.requests = TestClient(orch), []

    def handle_request(self, request):
        self.requests.append(request)
        r = self.client.request(request.method, request.url.path, params=dict(request.url.params), content=request.content, headers=dict(request.headers))
        return httpx.Response(r.status_code, content=r.content, headers={'content-type': r.headers.get('content-type', 'application/json')})


@pytest.fixture
def stack(monkeypatch):
    monkeypatch.setenv('SEARCH_PROVIDER', 'fixture')
    monkeypatch.setenv('SEARCH_FIXTURE_FILE', str(Path(__file__).parent / 'fixtures_search.json'))
    for a in ('canfilter', 'forum-a', 'forum-b', 'symptoms', 'validator', 'formatter'):
        monkeypatch.setenv(f'{a.upper().replace("-", "_")}_URL', f'http://{a}.test')
    monkeypatch.setenv('ORCHESTRATOR_URL', 'http://orchestrator.test')
    orch.state.transport, orch.state.flow = DiagRouter(), None
    t = ToOrchestrator()
    gateway_mod.app.state.transport = t
    yield TestClient(gateway_mod.app), t
    gateway_mod.app.state.transport = orch.state.transport = orch.state.flow = None


def test_end_to_end_through_the_gateway(stack):
    gw, t = stack
    assert gw.get('/api/v1/vehicles').json()['vehicles']['Volkswagen']['Tiguan'] == [[2018, 2024]]
    assert gw.get('/api/v1/vehicles/match', params={'make': 'Volkswagen', 'model': 'Tiguan', 'year': 2025}).json()['trusted'] is False
    r = gw.post('/api/v1/diagnose', json={'car': CAR, 'frames': [F_P0133]})
    assert r.status_code == 200 and r.json()['status'] == 'complete' and r.json()['vehicle'] is None
    assert gw.post('/api/v1/diagnose', json={'car': CAR}).status_code == 422  # orchestrator validation passes through
    q = gw.post('/api/v1/diagnose', json={'car': CAR, 'frames': ['(0.5) can0 123#1122334455667788']}).json()
    assert q['status'] == 'needs_input'
    assert gw.get(f"/api/v1/diagnose/{q['session_id']}").json()['status'] == 'needs_input'
    a = gw.post(f"/api/v1/diagnose/{q['session_id']}/answers", json={'answers': [{'question_id': 'q1', 'answer': 'rough idle'}]})
    assert a.status_code == 200 and a.json()['status'] == 'complete'
    assert gw.post(f"/api/v1/diagnose/{q['session_id']}/answers", json={'answers': [{'question_id': 'q1', 'answer': 'x'}]}).status_code == 409


def test_public_key_protects_diagnosis_but_not_reference_data(stack, monkeypatch):
    gw, _ = stack
    monkeypatch.setenv('PUBLIC_API_KEY', 'pub-key')
    body = {'car': CAR, 'frames': [F_P0133]}
    assert gw.post('/api/v1/diagnose', json=body).status_code == 401
    assert gw.post('/api/v1/diagnose', json=body, headers={'X-API-Key': 'nope'}).status_code == 401
    assert gw.post('/api/v1/diagnose', json=body, headers={'X-API-Key': 'pub-key'}).status_code == 200
    assert gw.get('/api/v1/status').status_code == 401 and gw.get('/api/v1/status', headers={'X-API-Key': 'pub-key'}).status_code == 200 and gw.get('/api/v1/diagnose/' + 'a' * 32).status_code == 401
    assert gw.get('/api/v1/vehicles').status_code == 200


def test_deep_status_is_disabled_without_a_public_key(stack):
    gw, t = stack
    assert gw.get('/api/v1/status').status_code == 404 and not t.requests


def test_orchestrator_key_is_added_server_side_and_clients_cannot_supply_it(stack, monkeypatch):
    gw, t = stack
    monkeypatch.setenv('API_KEY', 'orch-secret')  # orchestrator now requires a key
    body = {'car': CAR, 'frames': [F_P0133]}
    r = gw.post('/api/v1/diagnose', json=body, headers={'X-API-Key': 'orch-secret'})
    assert r.status_code == 401  # the client's header is not forwarded
    assert 'orch-secret' not in str([dict(q.headers) for q in t.requests])
    monkeypatch.setenv('ORCHESTRATOR_API_KEY', 'orch-secret')
    assert gw.post('/api/v1/diagnose', json=body).status_code == 200
    assert t.requests[-1].headers['x-api-key'] == 'orch-secret'


def test_only_the_allow_listed_routes_exist(stack):
    gw, t = stack
    for path in ('/docs', '/redoc', '/openapi.json', '/api/v1/docs', '/api/openapi.json', '/api/v1/demo', '/demo', '/v1/diagnose', '/api/v1/vehicles/%2e%2e/status'):
        assert gw.get(path).status_code == 404, path
    assert gw.get('/api/v1/diagnose/../../status').status_code in (404, 405)
    assert gw.get('/api/v1/diagnose/not-a-session-id').status_code == 404
    assert gw.post('/api/v1/diagnose/..%2F..%2Fstatus/answers', json={}).status_code == 404
    assert all('/status' not in q.url.path for q in t.requests)


def test_oversized_body_is_rejected_before_forwarding(stack, monkeypatch):
    gw, t = stack
    monkeypatch.setattr(gateway_mod, 'MAX_BODY', 200)
    r = gw.post('/api/v1/diagnose', content=b'{"x":"' + b'a' * 500 + b'"}', headers={'content-type': 'application/json'})
    assert r.status_code == 413 and not t.requests


def test_upstream_failures_become_clean_gateway_errors(stack):
    gw, t = stack

    class Down(httpx.BaseTransport):
        def __init__(self, exc):
            self.exc = exc

        def handle_request(self, request):
            raise self.exc

    gateway_mod.app.state.transport = Down(httpx.ConnectError('refused'))
    r = gw.post('/api/v1/diagnose', json={'car': CAR, 'frames': [F_P0133]})
    assert r.status_code == 502 and 'refused' not in r.text and 'orchestrator.test' not in r.text
    gateway_mod.app.state.transport = Down(httpx.ReadTimeout('slow'))
    assert gw.get('/api/v1/vehicles').status_code == 504


def test_cors_is_off_unless_configured(stack):
    gw, _ = stack
    r = gw.get('/api/v1/vehicles', headers={'Origin': 'http://evil.example'})
    assert 'access-control-allow-origin' not in r.headers


def test_ui_page_config_and_headers(monkeypatch):
    c = TestClient(ui_mod.app)
    r = c.get('/')
    assert r.status_code == 200 and '<meta name="api-base" content="/api">' in r.text and '<meta name="ui-mode" content="production">' in r.text
    assert "frame-ancestors 'none'" in r.headers['content-security-policy'] and r.headers['x-content-type-options'] == 'nosniff'
    assert "connect-src 'self';" in r.headers['content-security-policy']
    monkeypatch.setenv('API_BASE', 'http://127.0.0.1:8208/api')
    monkeypatch.setenv('UI_MODE', 'demo')
    r = c.get('/')
    assert 'content="http://127.0.0.1:8208/api"' in r.text and 'content="demo"' in r.text and "connect-src 'self' http://127.0.0.1:8208;" in r.headers['content-security-policy']
    assert c.get('/demo').status_code == 404 and c.get('/v1/diagnose').status_code == 404 and c.get('/docs').status_code == 404 and c.get('/openapi.json').status_code == 404


@pytest.mark.parametrize('bad', ['"><script>alert(1)</script>', 'javascript:alert(1)', '//evil.example', '/api"x', 'http://a b', ''])
def test_ui_refuses_unsafe_api_base(monkeypatch, bad):
    monkeypatch.setenv('API_BASE', bad)
    if bad == '':
        assert ui_mod.api_base() == ''  # empty = same origin, legitimate
    else:
        with pytest.raises(ValueError):
            ui_mod.render()


def docs(name):
    return [d for d in yaml.safe_load_all((K8S / name).read_text()) if d]


def test_manifests_expose_ui_and_gateway_only_through_the_ingress():
    web = docs('web.yaml')
    kinds = lambda k: [d for d in web if d['kind'] == k]
    assert {d['metadata']['name'] for d in kinds('Namespace')} == {'web-ui', 'web-api'}
    paths = {d['metadata']['namespace']: d['spec']['rules'][0]['http']['paths'][0]['path'] for d in kinds('Ingress')}
    assert paths == {'web-ui': '/', 'web-api': '/api'}
    assert all(d['spec']['ingressClassName'] == 'webapprouting.kubernetes.azure.com' for d in kinds('Ingress'))
    for np in kinds('NetworkPolicy'):
        src = [f['namespaceSelector']['matchLabels']['kubernetes.io/metadata.name'] for f in np['spec']['ingress'][0]['from']]
        assert src == ['app-routing-system']
    egress = {np['metadata']['namespace']: str(np['spec']['egress']) for np in kinds('NetworkPolicy')}
    assert 'diag-orchestrator' in egress['web-api'] and 'diag-orchestrator' not in egress['web-ui']
    env = {d['metadata']['namespace']: {e['name']: e['value'] for e in d['spec']['template']['spec']['containers'][0]['env']} for d in kinds('Deployment')}
    assert env['web-ui']['AGENT_ROLE'] == 'web_ui' and env['web-ui']['API_BASE'] == '/api' and env['web-ui']['UI_MODE'] == 'production'
    assert env['web-api']['AGENT_ROLE'] == 'api_gateway' and env['web-api']['ORCHESTRATOR_URL'].startswith('http://diag-orchestrator.diag-orchestrator.svc')


def test_only_the_gateway_may_call_the_orchestrator():
    diag = docs('diag.yaml')
    np = next(d for d in diag if d['kind'] == 'NetworkPolicy' and d['metadata']['namespace'] == 'diag-orchestrator')
    assert [f['namespaceSelector']['matchLabels']['kubernetes.io/metadata.name'] for f in np['spec']['ingress'][0]['from']] == ['web-api']
    dep = next(d for d in diag if d['kind'] == 'Deployment' and d['metadata']['namespace'] == 'diag-orchestrator')
    env = {e['name'] for e in dep['spec']['template']['spec']['containers'][0]['env']}
    assert 'DEMO_UI' not in env
    assert (K8S / 'kustomization.yaml').read_text().count('web.yaml') == 1


def test_vehicles_endpoint_lists_engines():
    from candiag.vehicle.resolver import engine_options, vehicle_tree
    tree, eng = vehicle_tree(), engine_options()
    for make, models in eng.items():
        for model, spans in models.items():
            assert model in tree[make], f'{make} {model} not in catalog'
            assert all(s['from'] <= s['to'] and s['engines'] for s in spans)
