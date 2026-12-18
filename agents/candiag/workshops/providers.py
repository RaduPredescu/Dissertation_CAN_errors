"""Geocoding + workshop lookup. `osm` uses Nominatim and Overpass (public services, fair use); `fixture` reads a local file."""
from __future__ import annotations
import json
import math
import os
import threading
import time
from pathlib import Path

import httpx

NOMINATIM = 'https://nominatim.openstreetmap.org/search'
OVERPASS = ('https://overpass-api.de/api/interpreter,https://overpass.private.coffee/api/interpreter,'
            'https://overpass.kumi.systems/api/interpreter')


class ProviderError(RuntimeError):
    pass


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 6371.0088 * 2 * math.asin(math.sqrt(a))


class Fixture:
    name = 'fixture'

    def __init__(self):
        self.path = os.environ.get('WORKSHOPS_FIXTURE_FILE', '')

    def config_error(self) -> str | None:
        return None if self.path and Path(self.path).is_file() else 'WORKSHOPS_FIXTURE_FILE is not set or missing'

    def _data(self) -> dict:
        try:
            return json.loads(Path(self.path).read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise ProviderError(f'fixture unreadable: {exc}') from exc

    def geocode(self, query: str) -> dict | None:
        hit = self._data().get('geocode', {}).get(query.strip().lower())
        return dict(hit) if hit else None

    def places(self, lat: float, lon: float, radius_km: float) -> list[dict]:
        return [dict(p) for p in self._data().get('places', [])]


class OSM:
    name = 'osm'
    _lock = threading.Lock()
    _last = 0.0

    def __init__(self, transport: httpx.BaseTransport | None = None):
        self.contact = os.environ.get('WORKSHOPS_CONTACT', '')
        self.timeout = float(os.environ.get('WORKSHOPS_TIMEOUT_S', '25'))
        self.transport = transport
        self.nominatim = os.environ.get('NOMINATIM_URL', NOMINATIM)
        self.overpass = [u.strip() for u in os.environ.get('OVERPASS_URL', OVERPASS).split(',') if u.strip()]

    def config_error(self) -> str | None:
        if not self.contact:
            return 'WORKSHOPS_CONTACT (an email or URL identifying you) is required by the Nominatim usage policy'
        return None

    def _client(self) -> httpx.Client:
        return httpx.Client(timeout=self.timeout, transport=self.transport, headers={'User-Agent': f'candiag-dissertation/1.0 ({self.contact})'})

    def _throttle(self):  # Nominatim policy: at most one request per second
        with OSM._lock:
            wait = OSM._last + 1.1 - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            OSM._last = time.monotonic()

    def geocode(self, query: str) -> dict | None:
        self._throttle()
        try:
            with self._client() as c:
                r = c.get(self.nominatim, params={'q': query, 'format': 'jsonv2', 'limit': 1})
            r.raise_for_status()
            rows = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderError(f'geocoding failed: {exc}') from exc
        if not rows:
            return None
        try:
            return {'lat': float(rows[0]['lat']), 'lon': float(rows[0]['lon']), 'label': str(rows[0].get('display_name', query))[:160]}
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderError(f'unexpected geocoding response: {exc}') from exc

    def places(self, lat: float, lon: float, radius_km: float) -> list[dict]:
        q = f'[out:json][timeout:20];nwr["shop"="car_repair"](around:{int(radius_km * 1000)},{lat:.5f},{lon:.5f});out center 80;'
        errors = []
        elements = None
        with self._client() as c:
            for url in self.overpass:  # public mirrors fail often (502/429); try the next one
                try:
                    r = c.post(url, data={'data': q})
                    r.raise_for_status()
                    elements = r.json().get('elements', [])
                    break
                except (httpx.HTTPError, ValueError, AttributeError) as exc:
                    errors.append(f'{url}: {exc}')
        if elements is None:
            raise ProviderError(f'workshop search failed on all Overpass endpoints: {"; ".join(errors)}')
        out = []
        for e in elements:
            c = e.get('center') or e
            if 'lat' in c and 'lon' in c:
                out.append({'id': f"{e.get('type', 'n')}/{e.get('id')}", 'lat': c['lat'], 'lon': c['lon'], 'tags': e.get('tags') or {}})
        return out


def get_provider(transport: httpx.BaseTransport | None = None):
    kind = os.environ.get('WORKSHOPS_PROVIDER', 'osm')
    if kind == 'fixture':
        return Fixture()
    if kind == 'osm':
        return OSM(transport)
    raise ProviderError(f'unknown WORKSHOPS_PROVIDER {kind!r}')
