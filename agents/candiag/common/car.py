"""Car identity supplied by the client. Free-text fields end up in web-search queries, so they are sanitized."""
from __future__ import annotations
import re

from pydantic import BaseModel, Field, field_validator

# Drops quotes, colons, parentheses etc. so a value cannot inject search operators such as site: or OR groups.
_UNSAFE = re.compile(r'[^\w\s\-./+]', re.UNICODE)

MAKE_ALIASES = {'vw': 'volkswagen', 'mercedes-benz': 'mercedes', 'mercedes benz': 'mercedes', 'merc': 'mercedes'}


def clean_term(value: str, max_len: int = 80) -> str:
    return ' '.join(_UNSAFE.sub(' ', value).split())[:max_len]


class Car(BaseModel):
    make: str = Field(min_length=1, max_length=40)
    model: str = Field(min_length=1, max_length=60)
    year: int | None = Field(default=None, ge=1950, le=2100)
    engine: str | None = Field(default=None, max_length=60)

    @field_validator('make', 'model', 'engine', mode='before')
    @classmethod
    def _clean(cls, v, info):
        if v is None:
            return v
        if not isinstance(v, str):
            raise ValueError('must be a string')
        cleaned = clean_term(v, 60)
        if not cleaned and info.field_name != 'engine':
            raise ValueError('must contain letters or digits')
        return cleaned or None

    def label(self) -> str:
        return ' '.join(str(p) for p in (self.make, self.model, self.year, self.engine) if p)

    def make_key(self) -> str:
        key = self.make.lower().strip()
        return MAKE_ALIASES.get(key, key)

    def query_prefix(self) -> str:
        return f'{self.make} {self.model}' + (f' {self.year}' if self.year else '')
