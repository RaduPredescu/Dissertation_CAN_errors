"""Workshops agent: finds car workshops near the client when no solution could be found online. Deterministic, no LLM.

Data: OpenStreetMap (Nominatim geocoding, Overpass `shop=car_repair`). OSM data is community-edited and may be outdated;
opening hours are evaluated only when they use simple patterns, otherwise `open_now` is null. Names and tags are untrusted text.
"""
from __future__ import annotations
import os
import re
import threading
import time
from datetime import datetime

from pydantic import BaseModel, Field

from ..common.car import Car
from ..common.location import Location, clean
from ..common.service import create_app
from . import providers
from .hours import is_open
from .providers import ProviderError, haversine_km

CLIENT_TIME = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})?$')
app = create_app('workshops', ready_check=lambda: providers.get_provider().config_error())
app.state.transport = None
_cache: dict[str, tuple[float, object]] = {}
_cache_lock = threading.Lock()


class WorkshopRequest(BaseModel):
    car: Car
    location: Location | None = None
    now: str | None = Field(default=None, max_length=40)  # client local time with offset, e.g. 2026-12-17T10:30:00+02:00
    radius_km: float = Field(default=15, gt=0, le=50)
    limit: int = Field(default=8, ge=1, le=20)
    language: str = Field(default='en', pattern=r'^[a-z]{2}$')


def _cached(key: str, ttl: float, fn):
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    value = fn()
    with _cache_lock:
        if len(_cache) > 256:
            _cache.clear()
        _cache[key] = (now + ttl, value)
    return value


def _local_now(raw: str | None) -> datetime | None:
    if not raw or not CLIENT_TIME.match(raw):
        return None
    try:
        return datetime.fromisoformat(raw.replace('Z', '+00:00'))
    except ValueError:
        return None


def _address(tags: dict) -> str:
    street = ' '.join(x for x in (clean(tags.get('addr:street'), 80), clean(tags.get('addr:housenumber'), 12)) if x)
    town = ' '.join(x for x in (clean(tags.get('addr:postcode'), 12), clean(tags.get('addr:city'), 60)) if x)
    return ', '.join(x for x in (street, town) if x)


def _website(tags: dict) -> str | None:
    url = clean(tags.get('website') or tags.get('contact:website'), 200)
    return url if re.match(r'^https?://[^\s<>"\']+$', url) else None


def shape(place: dict, car: Car, center: tuple[float, float], now: datetime | None) -> dict | None:
    tags = place.get('tags') or {}
    try:
        lat, lon = float(place['lat']), float(place['lon'])
    except (KeyError, TypeError, ValueError):
        return None
    hours = clean(tags.get('opening_hours'), 200)
    brand_text = ' '.join(clean(tags.get(k), 80) for k in ('brand', 'name', 'operator', 'service:vehicle:brand')).lower()
    make = car.make.lower()
    return {
        'name': clean(tags.get('name') or tags.get('operator') or tags.get('brand'), 100) or 'Car workshop (unnamed)',
        'distance_km': round(haversine_km(center[0], center[1], lat, lon), 1),
        'address': _address(tags), 'phone': clean(tags.get('phone') or tags.get('contact:phone'), 40) or None,
        'website': _website(tags), 'hours': hours or None,
        'open_now': is_open(hours, now) if hours and now else None,
        'serves_brand': bool(make and len(make) > 2 and make in brand_text),
        'map_url': f'https://www.openstreetmap.org/?mlat={lat:.5f}&mlon={lon:.5f}#map=17/{lat:.5f}/{lon:.5f}',
    }


def rank(items: list[dict]) -> list[dict]:
    # open now, then hours unknown, then known closed; within a group: brand match, then distance
    return sorted(items, key=lambda w: (0 if w['open_now'] is True else 2 if w['open_now'] is False else 1, not w['serves_brand'], w['distance_km']))


@app.post('/v1/run')
def run(req: WorkshopRequest):
    base = {'attribution': '© OpenStreetMap contributors', 'workshops': [], 'location_label': None, 'center': None, 'source': None}
    loc = req.location
    if not loc or (not loc.query and loc.lat is None):
        return {**base, 'status': 'no_location'}
    try:
        provider = providers.get_provider(app.state.transport)
        base['source'] = provider.name
        if provider.config_error():
            return {**base, 'status': 'unavailable', 'detail': provider.config_error()}
        if loc.lat is not None:
            center, label = (loc.lat, loc.lon), 'your position'
        else:
            geo = _cached(f'geo:{loc.query.lower()}', 86400, lambda: provider.geocode(loc.query))
            if not geo:
                return {**base, 'status': 'geocode_failed'}
            center, label = (geo['lat'], geo['lon']), geo['label']
        key = f'places:{center[0]:.3f}:{center[1]:.3f}:{req.radius_km}'
        places = _cached(key, 900, lambda: provider.places(center[0], center[1], req.radius_km))
    except ProviderError as exc:
        return {**base, 'status': 'unavailable', 'detail': str(exc)[:200]}
    now = _local_now(req.now)
    shaped = [w for p in places if (w := shape(p, req.car, center, now)) and w['distance_km'] <= req.radius_km]
    found = rank(shaped)[:req.limit]
    return {**base, 'status': 'ok' if found else 'none_found', 'location_label': label, 'center': {'lat': center[0], 'lon': center[1]},
            'workshops': found, 'open_status_known': now is not None, 'radius_km': req.radius_km}
