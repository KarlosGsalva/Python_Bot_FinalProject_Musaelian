from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Self
from urllib.parse import unquote, urlsplit

_URL = "MARKETPLACE_REDIS_URL"
_TIMEOUT = "MARKETPLACE_REDIS_TIMEOUT_SECONDS"


def _valid_url(value: str) -> bool:
    if not isinstance(value, str) or "?" in value or "#" in value:
        return False
    try:
        # Check before parsing because urlsplit strips some control characters.
        decoded = unquote(value, errors="strict")
        if not decoded.isprintable() or any(char.isspace() for char in decoded):
            return False
        url = urlsplit(value)
        host = unquote(url.hostname or "")
        return (
            url.scheme in {"redis", "rediss"}
            and url.username == "marketplace_rl"
            and bool(url.password)
            and bool(host)
            and not any(char in host for char in "/\\?#@")
            and not url.netloc.endswith(":")
            and (url.port is None or 1 <= url.port <= 65535)
            and url.path in {"", "/0"}
        )
    except ValueError:
        # Parser exceptions can contain credentials.
        return False


@dataclass(frozen=True, slots=True)
class RedisSettings:
    redis_url: str = field(repr=False)
    timeout_seconds: float = 1.0

    def __post_init__(self) -> None:
        if not _valid_url(self.redis_url):
            raise ValueError(_URL)
        timeout = self.timeout_seconds
        if type(timeout) not in (int, float) or not 0 < timeout <= 10.0:
            raise ValueError(_TIMEOUT)

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Self:
        raw = environ.get(_TIMEOUT, "1.0")
        try:
            timeout = float(raw) if isinstance(raw, str) else None
        except ValueError:
            timeout = None
        if timeout is None:
            raise ValueError(_TIMEOUT)
        return cls(environ.get(_URL, ""), timeout)
