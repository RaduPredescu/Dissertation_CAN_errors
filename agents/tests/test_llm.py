import json

import httpx
import pytest

from candiag.common.llm import LLMClient, LLMUnavailable, extract_json


def client_with(handler, **env):
    c = LLMClient()
    c.mode, c.base_url, c.api_key, c.max_retries, c.model = 'litellm', 'http://litellm.test/v1', 'sk-test', 3, c.model or 'test-model'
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


def test_groq_mode_and_qwen_think_blocks(monkeypatch):
    monkeypatch.setenv('LLM_MODE', 'groq')
    monkeypatch.setenv('GROQ_API_KEY', 'gsk-test')
    monkeypatch.setenv('LLM_MODEL', 'qwen/qwen3-32b')
    seen = []

    def handler(request):
        seen.append(request)
        text = '<think>maybe {"x": 1} first</think>\n{"ok": true}'
        return httpx.Response(200, json={'choices': [{'message': {'content': text}}]})

    c = LLMClient()
    c._transport = httpx.MockTransport(handler)
    assert c.complete_json('sys', 'hi') == {'ok': True}
    r = seen[0]
    assert str(r.url) == 'https://api.groq.com/openai/v1/chat/completions' and r.headers['authorization'] == 'Bearer gsk-test'
    assert json.loads(r.content)['model'] == 'qwen/qwen3-32b' and c.check()['mode'] == 'groq'
    monkeypatch.setenv('LLM_REASONING_FORMAT', 'hidden')
    c2 = LLMClient()
    c2._transport = httpx.MockTransport(handler)
    c2.complete_json('s', 'u')
    assert json.loads(seen[-1].content)['reasoning_format'] == 'hidden'
    monkeypatch.delenv('GROQ_API_KEY')
    assert 'GROQ_API_KEY' in LLMClient().config_error()
    monkeypatch.setenv('GROQ_API_KEY', 'k')
    monkeypatch.delenv('LLM_MODEL')
    assert LLMClient().config_error() == 'LLM_MODEL is not set'


def test_429_waits_for_retry_after_and_keeps_the_providers_reason(monkeypatch):
    sleeps = []
    monkeypatch.setattr('candiag.common.llm.time.sleep', lambda s: sleeps.append(s))
    n = {'i': 0}

    def handler(request):
        n['i'] += 1
        body = {'error': {'message': 'Rate limit reached for model on tokens per minute (TPM): Limit 8000'}}
        return httpx.Response(429, json=body, headers={'retry-after': '7'}) if n['i'] < 3 else chat('{"ok": 1}')
    assert client_with(handler).complete_json('s', 'u') == {'ok': 1} and sleeps == [7.0, 7.0]
    with pytest.raises(LLMUnavailable, match='tokens per minute'):
        client_with(lambda r: httpx.Response(429, json={'error': {'message': 'Rate limit reached for model on tokens per minute (TPM)'}})).complete_json('s', 'u')
