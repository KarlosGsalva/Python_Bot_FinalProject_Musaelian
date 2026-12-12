from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Self
from urllib.parse import unquote, urlsplit

_URL = "GATEWAY_REDIS_URL"
_TIMEOUT = "GATEWAY_REDIS_TIMEOUT_SECONDS"
_TTL = "GATEWAY_FSM_TTL_SECONDS"


def _valid_url(value: str) -> bool:
    if not isinstance(value, str):
        return False
    try:
        # Validate before urlsplit strips controls or interprets empty delimiters.
        decoded = unquote(value, errors="strict")
        if not decoded.isprintable() or any(c.isspace() or c in "?#" for c in decoded):
            return False
        url = urlsplit(value)
        host = unquote(url.hostname or "")
        return (
            url.scheme in {"redis", "rediss"}
            and url.username == "gateway_fsm"
            and bool(url.password)
            and bool(host)
            and not any(c in host for c in "/\\@")
            and not url.netloc.endswith(":")
            and (url.port is None or 1 <= url.port <= 65535)
            and url.path in {"", "/0"}
        )
    except ValueError:
        # Parser errors can contain credentials.
        return False


def _parse_timeout(raw: str) -> float:
    if isinstance(raw, str):
        try:
            return float(raw)
        except ValueError:
            pass
    raise ValueError(_TIMEOUT)


def _parse_ttl(raw: str) -> int:
    if isinstance(raw, str) and raw.isascii() and raw.isdigit():
        try:
            return int(raw)
        except ValueError:
            pass
    raise ValueError(_TTL)


@dataclass(frozen=True, slots=True)
class GatewayRedisSettings:
    redis_url: str = field(repr=False)
    timeout_seconds: float = 1.0
    fsm_ttl_seconds: int = 86400
    key_prefix: str = field(default="gateway:fsm", init=False)

    def __post_init__(self) -> None:
        if not _valid_url(self.redis_url):
            raise ValueError(_URL)
        timeout = self.timeout_seconds
        if type(timeout) not in (int, float) or not 0 < timeout <= 10.0:
            raise ValueError(_TIMEOUT)
        ttl = self.fsm_ttl_seconds
        if type(ttl) is not int or not 60 <= ttl <= 604800:
            raise ValueError(_TTL)

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Self:
        return cls(
            redis_url=environ.get(_URL, ""),
            timeout_seconds=_parse_timeout(environ.get(_TIMEOUT, "1.0")),
            fsm_ttl_seconds=_parse_ttl(environ.get(_TTL, "86400")),
        )
