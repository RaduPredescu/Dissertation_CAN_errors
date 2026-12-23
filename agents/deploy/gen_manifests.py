"""Generates the Kubernetes manifests: one namespace per agent plus one for the orchestrator.

  k8s/diag.yaml    car + CAN frames diagnosis flow (current)
  k8s/web.yaml     public web UI + API gateway behind the AKS application-routing ingress

Run: make manifests   (output is committed so changes stay reviewable)
"""
from pathlib import Path

import yaml

IMAGE = 'canlab-agents'  # rewritten to <acr>.azurecr.io/canlab-agents:<tag> by kustomize `images:`
PORT = 8080
SEARXNG_NS = 'search'
SEARXNG_IMAGE = 'docker.io/searxng/searxng:2026.12.12-24d2ed53d'  # amd64 verified; pin a newer dated tag deliberately
SEARXNG_SETTINGS = '''use_default_settings: true
server:
  limiter: false      # internal use only; the limiter needs Redis
  image_proxy: false
search:
  formats: [html, json]   # the forum agents use the JSON API
'''
DNS_EGRESS = {'to': [{'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': 'kube-system'}}}],
              'ports': [{'protocol': 'UDP', 'port': 53}, {'protocol': 'TCP', 'port': 53}]}
INTERNET_EGRESS = {'to': [{'ipBlock': {'cidr': '0.0.0.0/0'}}], 'ports': [{'protocol': 'TCP', 'port': 443}, {'protocol': 'TCP', 'port': 4000}]}

FLOWS = {
    'diag.yaml': {
        'orchestrator': {'role': 'diag-orchestrator', 'ns': 'diag-orchestrator'},
        # llm: needs the `llm` secret; search: needs the `search` secret (SEARCH_PROVIDER + SEARXNG_URL or BRAVE_API_KEY)
        'agents': {'canfilter': {}, 'forum-a': {'llm': True, 'search': True}, 'forum-b': {'llm': True, 'search': True},
                   'symptoms': {'llm': True, 'search': True}, 'validator': {'llm': True}, 'formatter': {},
                   'vehicle': {'llm': True}, 'signals': {'llm': True}, 'scenario': {'llm': True},  # scenario: a sentence -> a validated plan -> frames from the car's DBC
                     # signals: decodes the non-diagnostic bus traffic with the car's DBC; the LLM only relates findings to codes
                   # workshops: last resort when nothing is found; calls Nominatim + Overpass (OpenStreetMap), needs WORKSHOPS_CONTACT in the `workshops` secret
                   'workshops': {'internet': True, 'optional_secrets': ['workshops']}},  # vehicle: signal-map lookup; the LLM is only a constrained fallback for unknown model names
    },
}


def ns_selector(name):
    return {'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': name}}}


WEB_UI_NS, WEB_API_NS, INGRESS_NS = 'web-ui', 'web-api', 'app-routing-system'
INGRESS_CLASS = 'webapprouting.kubernetes.azure.com'  # AKS application routing add-on (enabled in Terraform)


def resources_for(role: str, ns: str, *, llm=False, search=False, is_orchestrator=False, agent_namespaces=(), orchestrator_ns='orchestrator',
                  ingress_from=None, egress_namespaces=None, extra_env=(), optional_secrets=(), internet=False):
    labels = {'app.kubernetes.io/name': role, 'app.kubernetes.io/part-of': 'canlab-diag'}
    env = [{'name': 'AGENT_ROLE', 'value': role.replace('-', '_')}, {'name': 'PORT', 'value': str(PORT)}]
    env_from = ([{'secretRef': {'name': 'llm'}}] if llm else []) + ([{'secretRef': {'name': 'search'}}] if search else [])
    env += list(extra_env)
    env_from += [{'secretRef': {'name': n, 'optional': True}} for n in optional_secrets]
    if is_orchestrator and role == 'diag-orchestrator':
        env_from.append({'secretRef': {'name': 'auth', 'optional': True}})  # API_KEY; no auth when the secret is absent
        env.append({'name': 'VEHICLE_URL', 'value': f'http://vehicle.agent-vehicle.svc.cluster.local:{PORT}'})
        env.append({'name': 'A2A_AGENTS', 'value': 'vehicle,signals'})  # these agents are called over A2A; remove a name (or empty the value) to use plain HTTP for it
        env.append({'name': 'SCENARIO_URL', 'value': f'http://scenario.agent-scenario.svc.cluster.local:{PORT}'})
        env.append({'name': 'SIGNALS_URL', 'value': f'http://signals.agent-signals.svc.cluster.local:{PORT}'})
        env.append({'name': 'WORKSHOPS_URL', 'value': f'http://workshops.agent-workshops.svc.cluster.local:{PORT}'})
        env.append({'name': 'AGENT_TIMEOUT_S', 'value': '300'})  # forum agents research several codes, each needing search + LLM calls
    container = {
        'name': role, 'image': IMAGE, 'imagePullPolicy': 'IfNotPresent', 'env': env,
        'ports': [{'containerPort': PORT, 'name': 'http'}],
        'readinessProbe': {'httpGet': {'path': '/readyz', 'port': 'http'}, 'periodSeconds': 5},
        'livenessProbe': {'httpGet': {'path': '/healthz', 'port': 'http'}, 'periodSeconds': 15, 'failureThreshold': 4},
        'resources': {'requests': {'cpu': '50m', 'memory': '128Mi'}, 'limits': {'cpu': '500m', 'memory': '384Mi'}},
        'securityContext': {'allowPrivilegeEscalation': False, 'readOnlyRootFilesystem': True,
                            'runAsNonRoot': True, 'runAsUser': 10001, 'capabilities': {'drop': ['ALL']}},
        'volumeMounts': [{'name': 'tmp', 'mountPath': '/tmp'}],
    }
    volumes = [{'name': 'tmp', 'emptyDir': {}}]
    if env_from:
        container['envFrom'] = env_from
    egress = [DNS_EGRESS]
    if is_orchestrator:
        egress.append({'to': [ns_selector(n) for n in agent_namespaces], 'ports': [{'protocol': 'TCP', 'port': PORT}]})
        ingress_from = ingress_from or [ns_selector(WEB_API_NS)]  # only the API gateway may call the orchestrator
    else:
        ingress_from = ingress_from or [ns_selector(orchestrator_ns)]
        if egress_namespaces:
            egress.append({'to': [ns_selector(n) for n in egress_namespaces], 'ports': [{'protocol': 'TCP', 'port': PORT}]})
    if llm or search or internet:  # LLM / search provider / OSM endpoints / search provider endpoints: tighten to their IPs or namespaces once known
        egress.append(INTERNET_EGRESS)
    if search:  # optional in-cluster SearXNG (searxng.yaml); harmless when it is not deployed
        egress.append({'to': [ns_selector(SEARXNG_NS)], 'ports': [{'protocol': 'TCP', 'port': PORT}]})
    # The diagnosis orchestrator keeps sessions in memory, so it must stay at one replica.
    return [
        {'apiVersion': 'v1', 'kind': 'Namespace',
         'metadata': {'name': ns, 'labels': {**labels, 'pod-security.kubernetes.io/enforce': 'restricted'}}},
        {'apiVersion': 'v1', 'kind': 'ServiceAccount', 'metadata': {'name': role, 'namespace': ns},
         'automountServiceAccountToken': False},
        {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': {'name': role, 'namespace': ns, 'labels': labels},
         'spec': {'replicas': 1, 'selector': {'matchLabels': {'app.kubernetes.io/name': role}},
                  'template': {'metadata': {'labels': labels},
                               'spec': {'serviceAccountName': role, 'automountServiceAccountToken': False,
                                        'securityContext': {'seccompProfile': {'type': 'RuntimeDefault'}},
                                        'containers': [container], 'volumes': volumes}}}},
        {'apiVersion': 'v1', 'kind': 'Service', 'metadata': {'name': role, 'namespace': ns, 'labels': labels},
         'spec': {'selector': {'app.kubernetes.io/name': role}, 'ports': [{'name': 'http', 'port': PORT, 'targetPort': 'http'}]}},
        {'apiVersion': 'networking.k8s.io/v1', 'kind': 'NetworkPolicy', 'metadata': {'name': 'default-deny-allow-pipeline', 'namespace': ns},
         'spec': {'podSelector': {}, 'policyTypes': ['Ingress', 'Egress'],
                  'ingress': [{'from': ingress_from, 'ports': [{'protocol': 'TCP', 'port': PORT}]}], 'egress': egress}},
    ]


def ingress(name: str, ns: str, path: str, annotations: dict | None = None) -> dict:
    return {'apiVersion': 'networking.k8s.io/v1', 'kind': 'Ingress',
            'metadata': {'name': name, 'namespace': ns, 'annotations': annotations or {}},
            'spec': {'ingressClassName': INGRESS_CLASS,
                     'rules': [{'http': {'paths': [{'path': path, 'pathType': 'Prefix',
                                                    'backend': {'service': {'name': name, 'port': {'name': 'http'}}}}]}}]}}


def web_resources() -> list[dict]:
    """Public front: static UI at / and the API gateway at /api behind one ingress. Both only accept traffic from the ingress
    controller; the gateway is the only caller allowed to reach the orchestrator. HTTP only until a domain and certificate exist."""
    ui = resources_for('web-ui', WEB_UI_NS, ingress_from=[ns_selector(INGRESS_NS)],
                       extra_env=[{'name': 'API_BASE', 'value': '/api'}, {'name': 'UI_MODE', 'value': 'production'}])
    api = resources_for('api-gateway', WEB_API_NS, ingress_from=[ns_selector(INGRESS_NS)], egress_namespaces=['diag-orchestrator'],
                        extra_env=[{'name': 'ORCHESTRATOR_URL', 'value': f'http://diag-orchestrator.diag-orchestrator.svc.cluster.local:{PORT}'}],
                        optional_secrets=['gateway'])  # PUBLIC_API_KEY, ORCHESTRATOR_API_KEY
    limits = {'nginx.ingress.kubernetes.io/proxy-body-size': '4m', 'nginx.ingress.kubernetes.io/proxy-read-timeout': '330',
             'nginx.ingress.kubernetes.io/proxy-send-timeout': '330'}
    return ui + api + [ingress('web-ui', WEB_UI_NS, '/'), ingress('api-gateway', WEB_API_NS, '/api', limits)]


def searxng_resources() -> list[dict]:
    """Optional in-cluster metasearch backend for the forum/symptoms agents (SEARCH_PROVIDER=searxng)."""
    labels = {'app.kubernetes.io/name': 'searxng', 'app.kubernetes.io/part-of': 'canlab-diag'}
    uid = 977
    container = {
        'name': 'searxng', 'image': SEARXNG_IMAGE, 'imagePullPolicy': 'IfNotPresent',
        'env': [{'name': 'SEARXNG_SETTINGS_PATH', 'value': '/config/settings.yml'}],
        'envFrom': [{'secretRef': {'name': 'searxng'}}],  # SEARXNG_SECRET
        'ports': [{'containerPort': PORT, 'name': 'http'}],
        'readinessProbe': {'httpGet': {'path': '/healthz', 'port': 'http'}, 'periodSeconds': 10},
        'livenessProbe': {'httpGet': {'path': '/healthz', 'port': 'http'}, 'periodSeconds': 20, 'failureThreshold': 4},
        'resources': {'requests': {'cpu': '100m', 'memory': '256Mi'}, 'limits': {'cpu': '500m', 'memory': '512Mi'}},
        'securityContext': {'allowPrivilegeEscalation': False, 'readOnlyRootFilesystem': True, 'runAsNonRoot': True,
                            'runAsUser': uid, 'runAsGroup': uid, 'capabilities': {'drop': ['ALL']}},
        'volumeMounts': [{'name': 'config', 'mountPath': '/config', 'readOnly': True}, {'name': 'etc', 'mountPath': '/etc/searxng'},
                         {'name': 'cache', 'mountPath': '/var/cache/searxng'}, {'name': 'tmp', 'mountPath': '/tmp'}],
    }
    return [
        {'apiVersion': 'v1', 'kind': 'Namespace',
         'metadata': {'name': SEARXNG_NS, 'labels': {**labels, 'pod-security.kubernetes.io/enforce': 'restricted'}}},
        {'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': {'name': 'searxng-settings', 'namespace': SEARXNG_NS},
         'data': {'settings.yml': SEARXNG_SETTINGS}},
        {'apiVersion': 'v1', 'kind': 'ServiceAccount', 'metadata': {'name': 'searxng', 'namespace': SEARXNG_NS}, 'automountServiceAccountToken': False},
        {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': {'name': 'searxng', 'namespace': SEARXNG_NS, 'labels': labels},
         'spec': {'replicas': 1, 'selector': {'matchLabels': {'app.kubernetes.io/name': 'searxng'}},
                  'template': {'metadata': {'labels': labels},
                               'spec': {'serviceAccountName': 'searxng', 'automountServiceAccountToken': False,
                                        'securityContext': {'seccompProfile': {'type': 'RuntimeDefault'}, 'fsGroup': uid},
                                        'containers': [container],
                                        'volumes': [{'name': 'config', 'configMap': {'name': 'searxng-settings'}},
                                                    {'name': 'etc', 'emptyDir': {}}, {'name': 'cache', 'emptyDir': {}}, {'name': 'tmp', 'emptyDir': {}}]}}}},
        {'apiVersion': 'v1', 'kind': 'Service', 'metadata': {'name': 'searxng', 'namespace': SEARXNG_NS, 'labels': labels},
         'spec': {'selector': {'app.kubernetes.io/name': 'searxng'}, 'ports': [{'name': 'http', 'port': PORT, 'targetPort': 'http'}]}},
        {'apiVersion': 'networking.k8s.io/v1', 'kind': 'NetworkPolicy', 'metadata': {'name': 'default-deny-allow-search', 'namespace': SEARXNG_NS},
         'spec': {'podSelector': {}, 'policyTypes': ['Ingress', 'Egress'],
                  'ingress': [{'from': [ns_selector(n) for n in ('agent-forum-a', 'agent-forum-b', 'agent-symptoms')],
                               'ports': [{'protocol': 'TCP', 'port': PORT}]}],
                  'egress': [DNS_EGRESS, {'to': [{'ipBlock': {'cidr': '0.0.0.0/0'}}], 'ports': [{'protocol': 'TCP', 'port': 80}, {'protocol': 'TCP', 'port': 443}]}]}},
    ]


def main():
    for filename, flow in FLOWS.items():
        orch = flow['orchestrator']
        agent_ns = [f'agent-{a}' for a in flow['agents']]
        docs = []
        for role, opts in flow['agents'].items():
            docs += resources_for(role, f'agent-{role}', llm=opts.get('llm', False), search=opts.get('search', False),
                                  internet=opts.get('internet', False), optional_secrets=opts.get('optional_secrets', ()),
                                  orchestrator_ns=orch['ns'])
        docs += resources_for(orch['role'], orch['ns'], is_orchestrator=True, agent_namespaces=agent_ns, orchestrator_ns=orch['ns'])
        out = Path(__file__).parent / 'k8s' / filename
        out.write_text('# GENERATED by deploy/gen_manifests.py - do not edit by hand\n' +
                       yaml.dump_all(docs, sort_keys=False, default_flow_style=False), encoding='utf-8')
        print(f'wrote {out} ({len(docs)} resources)')
    docs = web_resources()
    out = Path(__file__).parent / 'k8s' / 'web.yaml'
    out.write_text('# GENERATED by deploy/gen_manifests.py - do not edit by hand\n' +
                   yaml.dump_all(docs, sort_keys=False, default_flow_style=False), encoding='utf-8')
    print(f'wrote {out} ({len(docs)} resources)')
    docs = searxng_resources()
    out = Path(__file__).parent / 'k8s' / 'searxng.yaml'
    out.write_text('# GENERATED by deploy/gen_manifests.py - do not edit by hand\n' +
                   yaml.dump_all(docs, sort_keys=False, default_flow_style=False), encoding='utf-8')
    print(f'wrote {out} ({len(docs)} resources)')


if __name__ == '__main__':
    main()
