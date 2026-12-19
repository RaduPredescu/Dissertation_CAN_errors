"""Web/forum search providers. Results are untrusted third-party text and are only ever passed to LLMs as data."""
from __future__ import annotations
import json
import os
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx


class SearchError(RuntimeError):
    pass


def host_allowed(url: str, sites: list[str]) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or '').lower()
    return parsed.scheme in ('http', 'https') and any(host == s or host.endswith('.' + s) for s in sites)


def site_query(query: str, sites: list[str]) -> str:
    if not sites:
        return query
    return f"{query} ({' OR '.join('site:' + s for s in sites)})"


class SearchProvider:
    name = 'base'

    def _raw(self, query: str, limit: int) -> list[dict]:
        raise NotImplementedError

    def search(self, query: str, sites: list[str], limit: int = 6) -> list[dict]:
        """Returns [{title,url,snippet,site}] restricted to `sites` (post-filtered; the engine may ignore site:)."""
        out, seen = [], set()
        for r in self._raw(site_query(query, sites), limit * 3):
            url = (r.get('url') or '').strip()
            if not url or url in seen or (sites and not host_allowed(url, sites)):
                continue
            seen.add(url)
            host = (urlparse(url).hostname or '').lower()
            site = next((s for s in sites if host == s or host.endswith('.' + s)), host)
            out.append({'title': (r.get('title') or '')[:200], 'url': url,
                        'snippet': (r.get('snippet') or '')[:600], 'site': site})
            if len(out) >= limit:
                break
        return out


class SearxngProvider(SearchProvider):
    name = 'searxng'

    def __init__(self, base_url: str, transport: httpx.BaseTransport | None = None, timeout: float = 20.0):
        self.base_url, self.transport, self.timeout = base_url.rstrip('/'), transport, timeout
        # DuckDuckGo and Google block cloud IP ranges; Yahoo and Bing answer. Set SEARXNG_ENGINES to a comma list, or empty to use SearXNG's defaults.
        self.engines = os.environ.get('SEARXNG_ENGINES', 'yahoo,bing').strip()
        self.degraded: list[str] = []  # upstream engines SearXNG could not use (blocked, rate-limited); an empty result may then mean "could not search"

    def _raw(self, query: str, limit: int) -> list[dict]:
        try:
            with httpx.Client(timeout=self.timeout, transport=self.transport) as c:
                r = c.get(f'{self.base_url}/search', params={'q': query, 'format': 'json', **({'engines': self.engines} if self.engines else {})})
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SearchError(f'searxng request failed: {exc}') from exc
        for e in data.get('unresponsive_engines') or []:
            name = str(e[0] if isinstance(e, (list, tuple)) and e else e)[:40]
            if name not in self.degraded:
                self.degraded.append(name)
        return [{'title': x.get('title'), 'url': x.get('url'), 'snippet': x.get('content')}
                for x in data.get('results', [])[:limit]]


class BraveProvider(SearchProvider):
    name = 'brave'
    URL = 'https://api.search.brave.com/res/v1/web/search'

    def __init__(self, api_key: str, transport: httpx.BaseTransport | None = None, timeout: float = 20.0):
        self.api_key, self.transport, self.timeout = api_key, transport, timeout

    def _raw(self, query: str, limit: int) -> list[dict]:
        try:
            with httpx.Client(timeout=self.timeout, transport=self.transport) as c:
                for attempt in range(4):  # the free plan allows about 1 request/s and several agents share the key: wait and retry on 429
                    r = c.get(self.URL, params={'q': query, 'count': min(limit, 20)},
                              headers={'X-Subscription-Token': self.api_key, 'Accept': 'application/json'})
                    if r.status_code != 429 or attempt == 3:
                        break
                    try:
                        wait = float(r.headers.get('retry-after', ''))
                    except ValueError:
                        wait = 1.0 + attempt
                    time.sleep(min(max(wait, 0.5), 5.0))
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SearchError(f'brave request failed: {exc}') from exc
        return [{'title': x.get('title'), 'url': x.get('url'), 'snippet': x.get('description')}
                for x in data.get('web', {}).get('results', [])]


class FixtureProvider(SearchProvider):
    """Offline demos/tests: JSON list of {"match": "<substring of query>", "results": [{title,url,snippet}]}."""
    name = 'fixture'

    def __init__(self, path: str | Path):
        self.entries = json.loads(Path(path).read_text(encoding='utf-8'))

    def _raw(self, query: str, limit: int) -> list[dict]:
        q = query.lower()
        for e in self.entries:
            if e['match'].lower() in q:
                return e['results'][:limit]
        return []


def get_provider() -> SearchProvider:
    kind = os.environ.get('SEARCH_PROVIDER', 'searxng')
    if kind == 'searxng':
        url = os.environ.get('SEARXNG_URL')
        if not url:
            raise SearchError('SEARXNG_URL is not configured')
        return SearxngProvider(url)
    if kind == 'brave':
        key = os.environ.get('BRAVE_API_KEY')
        if not key:
            raise SearchError('BRAVE_API_KEY is not configured')
        return BraveProvider(key)
    if kind == 'fixture':
        try:
            return FixtureProvider(os.environ['SEARCH_FIXTURE_FILE'])
        except (KeyError, OSError, ValueError) as exc:
            raise SearchError(f'cannot load search fixture: {exc!r}') from exc
    raise SearchError(f'unknown SEARCH_PROVIDER: {kind}')


def config_error() -> str | None:
    try:
        get_provider()
    except SearchError as exc:
        return str(exc)
    return None
