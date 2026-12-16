"""LiteLLM (OpenAI-compatible) client. LLM_MODE=mock makes agents use their rule-based fallbacks."""
from __future__ import annotations
import json
import os
import re
import time

import httpx


class LLMUnavailable(RuntimeError):
    pass


class LLMBadOutput(RuntimeError):
    pass


def extract_json(text: str) -> dict:
    text = text.strip()
    text = re.sub(r'^```(?:json)?\s*|\s*```$', '', text, flags=re.S)
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find('{'), text.rfind('}')
        if start < 0 or end <= start:
            raise LLMBadOutput('no JSON object in model output')
        try:
            value = json.loads(text[start:end + 1])
        except json.JSONDecodeError as exc:
            raise LLMBadOutput(f'invalid JSON from model: {exc}') from exc
    if not isinstance(value, dict):
        raise LLMBadOutput('model output is not a JSON object')
    return value


class LLMClient:
    def __init__(self, model_env: str = 'LLM_MODEL'):
        self.mode = os.environ.get('LLM_MODE', 'litellm')
        self.base_url = os.environ.get('LITELLM_BASE_URL', '').rstrip('/')
        self.api_key = os.environ.get('LITELLM_API_KEY', '')
        self.model = os.environ.get(model_env) or os.environ.get('LLM_MODEL', 'claude-sonnet')
        self.timeout = float(os.environ.get('LLM_TIMEOUT_S', '90'))
        self.max_retries = int(os.environ.get('LLM_MAX_RETRIES', '3'))
        self._transport = None

    @property
    def is_mock(self) -> bool:
        return self.mode == 'mock'

    def config_error(self) -> str | None:
        if self.is_mock:
            return None
        if not self.base_url or not self.api_key:
            return 'LITELLM_BASE_URL / LITELLM_API_KEY are not configured'
        return None

    def check(self) -> dict:
        """Minimal live call used to verify the key, URL and model alias after a deployment."""
        if self.is_mock:
            return {'mode': 'mock', 'model': 'mock', 'ok': True}
        err = self.config_error()
        if err:
            return {'mode': 'litellm', 'model': self.model, 'ok': False, 'error': err}
        start = time.perf_counter()
        try:
            self.complete_json('Reply with exactly this JSON object and nothing else: {"ok": true}', 'ping')
        except (LLMUnavailable, LLMBadOutput) as exc:
            return {'mode': 'litellm', 'model': self.model, 'ok': False, 'error': str(exc)[:300]}
        return {'mode': 'litellm', 'model': self.model, 'ok': True, 'ms': round((time.perf_counter() - start) * 1000)}

    def complete_json(self, system: str, user: str, *, mock=None) -> dict:
        if self.is_mock:
            if mock is None:
                raise LLMUnavailable('LLM_MODE=mock but no mock provided')
            return mock()
        if not self.base_url or not self.api_key:
            raise LLMUnavailable('LITELLM_BASE_URL / LITELLM_API_KEY are not configured')
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                return extract_json(self._chat(system, user))
            except LLMBadOutput as exc:
                last_exc = exc
                user = user + '\n\nPrevious output was not valid JSON. Return ONLY one JSON object.'
            except (httpx.TransportError, _Retryable) as exc:
                last_exc = exc
                time.sleep(min(2 ** attempt, 8))
        raise LLMUnavailable(f'LLM call failed after {self.max_retries} attempts: {last_exc}')

    def _chat(self, system: str, user: str) -> str:
        payload = {'model': self.model, 'temperature': 0,
                   'messages': [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}],
                   'response_format': {'type': 'json_object'}}
        with httpx.Client(timeout=self.timeout, transport=self._transport) as client:
            r = self._post(client, payload)
            if r.status_code == 400:  # some providers reject response_format
                payload.pop('response_format')
                r = self._post(client, payload)
        if r.status_code in (408, 429) or r.status_code >= 500:
            raise _Retryable(f'HTTP {r.status_code}')
        if r.status_code >= 400:
            raise LLMUnavailable(f'LiteLLM returned HTTP {r.status_code}: {r.text[:300]}')
        try:
            return r.json()['choices'][0]['message']['content'] or ''
        except (KeyError, IndexError, ValueError) as exc:
            raise LLMBadOutput(f'unexpected response shape: {exc}') from exc

    def _post(self, client: httpx.Client, payload: dict) -> httpx.Response:
        return client.post(f'{self.base_url}/chat/completions', json=payload,
                           headers={'Authorization': f'Bearer {self.api_key}'})


class _Retryable(RuntimeError):
    pass
