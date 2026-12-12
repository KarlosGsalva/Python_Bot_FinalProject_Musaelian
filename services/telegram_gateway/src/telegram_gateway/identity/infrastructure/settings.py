"""Validated, explicitly injected Marketplace connection settings."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Self
from urllib.parse import urlsplit

import httpx

_BASE = "GATEWAY_MARKETPLACE_BASE_URL"
_TOKEN = "GATEWAY_MARKETPLACE_SERVICE_TOKEN"
_TIMEOUT = "GATEWAY_MARKETPLACE_TIMEOUT_SECONDS"


def _valid_url(value: str) -> bool:
    if not isinstance(value, str) or re.search(r"[?#\\\s\x00-\x1f\x7f-\x9f]", value):
        return False
    try:
        parts = urlsplit(value)
        return (
            parts.scheme in {"http", "https"}
            and bool(parts.hostname)
            and parts.username is None
            and not parts.netloc.endswith(":")
            and parts.port != 0
            and bool(httpx.URL(value).host)
        )
    except ValueError, httpx.InvalidURL:
        return False


@dataclass(frozen=True, slots=True)
class MarketplaceClientSettings:
    base_url: str = field(repr=False)
    service_token: str = field(repr=False)
    timeout_seconds: float = 5.0

    def __post_init__(self) -> None:
        if not _valid_url(self.base_url):
            raise ValueError(_BASE)
        token = self.service_token
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
            raise ValueError(_TOKEN)
        timeout = self.timeout_seconds
        if type(timeout) not in (int, float) or not 0 < timeout <= 60:
            raise ValueError(_TIMEOUT)
        object.__setattr__(self, "base_url", self.base_url.rstrip("/"))

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Self:
        url, token = environ.get(_BASE, ""), environ.get(_TOKEN, "")
        if _TIMEOUT not in environ:
            return cls(url, token)
        try:
            timeout = float(environ[_TIMEOUT])
        except ValueError, TypeError:
            timeout = 0.0
        return cls(url, token, timeout)
