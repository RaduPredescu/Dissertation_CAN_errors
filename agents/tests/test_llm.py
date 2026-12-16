import json

import httpx
import pytest

from candiag.common.llm import LLMClient, LLMUnavailable, extract_json


def client_with(handler, **env):
    c = LLMClient()
    c.mode, c.base_url, c.api_key, c.max_retries = 'litellm', 'http://litellm.test/v1', 'sk-test', 3
    c._transport = httpx.MockTransport(handler)
    return c


def chat(content):
    return httpx.Response(200, json={'choices': [{'message': {'content': content}}]})


def test_extract_json_handles_fences_and_prose():
    assert extract_json('```json\n{"a": 1}\n```') == {'a': 1}
    assert extract_json('Iată rezultatul: {"a": {"b": 2}} gata.') == {'a': {'b': 2}}


def test_sends_bearer_and_model_and_parses():
    seen = {}

    def handler(request):
        seen['auth'] = request.headers['authorization']
        seen['body'] = json.loads(request.content)
        return chat('{"ok": true}')
    c = client_with(handler)
    assert c.complete_json('sys', 'usr') == {'ok': True}
    assert seen['auth'] == 'Bearer sk-test' and seen['body']['temperature'] == 0


def test_retries_without_response_format_on_400():
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append('response_format' in body)
        return httpx.Response(400, text='unsupported') if 'response_format' in body else chat('{"ok": 1}')
    assert client_with(handler).complete_json('s', 'u') == {'ok': 1}
    assert calls == [True, False]


def test_retries_on_429_then_succeeds(monkeypatch):
    monkeypatch.setattr('candiag.common.llm.time.sleep', lambda s: None)
    n = {'i': 0}

    def handler(request):
        n['i'] += 1
        return httpx.Response(429) if n['i'] < 3 else chat('{"ok": 1}')
    assert client_with(handler).complete_json('s', 'u') == {'ok': 1}


def test_unconfigured_is_unavailable():
    c = LLMClient()
    c.mode, c.base_url, c.api_key = 'litellm', '', ''
    with pytest.raises(LLMUnavailable):
        c.complete_json('s', 'u')


def test_gives_up_after_bad_json(monkeypatch):
    monkeypatch.setattr('candiag.common.llm.time.sleep', lambda s: None)
    with pytest.raises(LLMUnavailable):
        client_with(lambda r: chat('not json at all')).complete_json('s', 'u')
