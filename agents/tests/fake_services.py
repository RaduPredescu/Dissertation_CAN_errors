"""In-process stand-ins for LiteLLM (OpenAI-compatible) and SearXNG, served over real HTTP on localhost."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

FIXTURES = json.loads((Path(__file__).parent / 'fixtures_search.json').read_text(encoding='utf-8'))


def llm_reply(system: str, user: str) -> dict:
    if 'Reply with exactly this JSON' in system:
        return {'ok': True}
    if 'forum-research agent' in system:
        results = json.JSONDecoder().raw_decode(user)[0]['results']      # tolerate text appended on retries
        if not results:
            return {'relevant': False}
        top = results[:2]
        return {'relevant': True, 'explanation': top[0]['snippet'], 'confidence': 'medium',
                'probable_causes': [{'cause': top[0]['title'], 'likelihood': 'medium', 'source_ids': [top[0]['id']]}],
                'solutions': [{'title': r['title'], 'steps': [r['snippet']], 'source_ids': [r['id']]} for r in top]}
    if 'help a driver describe' in system:
        return {'questions': [{'text': f'Question {i}?', 'type': 'text', 'options': []} for i in range(1, 5)]}
    if "turn a driver's symptom description" in system:
        return {'queries': ['rough idle cold start'], 'suspected_systems': ['fuel']}
    if 'strict reviewer' in system:
        return {'explanation_matches_topic': True, 'bad_solutions': []}
    return {}


class FakeServices:
    """mode: 'ok' | 'unauthorized' | 'garbage_once' | 'no_response_format'."""

    def __init__(self):
        self.mode = 'ok'
        self.llm_requests: list[dict] = []
        self.search_queries: list[str] = []
        self._garbage_sent = False
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header('content-type', 'application/json')
                self.send_header('content-length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                if urlparse(self.path).path != '/v1/chat/completions':
                    return self._send(404, {'error': 'not found'})
                body = json.loads(self.rfile.read(int(self.headers['content-length'])))
                outer.llm_requests.append({'auth': self.headers.get('authorization'), 'model': body.get('model'),
                                           'has_response_format': 'response_format' in body, 'temperature': body.get('temperature')})
                if outer.mode == 'unauthorized' or self.headers.get('authorization') != 'Bearer sk-test':
                    return self._send(401, {'error': {'message': 'invalid api key'}})
                if outer.mode == 'no_response_format' and 'response_format' in body:
                    return self._send(400, {'error': {'message': 'response_format not supported'}})
                system, user = body['messages'][0]['content'], body['messages'][1]['content']
                if outer.mode == 'garbage_once' and not outer._garbage_sent:
                    outer._garbage_sent = True
                    content = 'Sure! Here you go (not JSON)'
                else:
                    content = '```json\n' + json.dumps(llm_reply(system, user)) + '\n```'   # models often fence their JSON
                self._send(200, {'choices': [{'message': {'role': 'assistant', 'content': content}}]})

            def do_GET(self):
                url = urlparse(self.path)
                if url.path != '/search':
                    return self._send(404, {})
                q = parse_qs(url.query).get('q', [''])[0]
                outer.search_queries.append(q)
                hits = []
                for e in FIXTURES:
                    if e['match'].lower() in q.lower():
                        hits += [{'title': r['title'], 'url': r['url'], 'content': r['snippet']} for r in e['results']]
                self._send(200, {'query': q, 'results': hits})

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def base(self):
        return f'http://127.0.0.1:{self.port}'

    def close(self):
        self.server.shutdown()
        self.server.server_close()
