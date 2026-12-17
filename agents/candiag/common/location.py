"""Client location as supplied by the user: free text (a city or address) or coordinates. Free text is sanitized."""
from __future__ import annotations
import re

from pydantic import BaseModel, Field, field_validator, model_validator

_CTRL = re.compile(r'[\x00-\x1f\x7f]')


def clean(value, n: int) -> str:
    return ' '.join(_CTRL.sub(' ', str(value or '')).split())[:n]


class Location(BaseModel):
    query: str | None = Field(default=None, max_length=120)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)

    @field_validator('query')
    @classmethod
    def _q(cls, v):
        return clean(v, 120) or None

    @model_validator(mode='after')
    def _one(self):
        if (self.lat is None) != (self.lon is None):
            raise ValueError('lat and lon must be given together')
        return self
