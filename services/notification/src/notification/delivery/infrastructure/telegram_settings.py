"""Validated environment settings for Notification Telegram Bot API transport."""

import ipaddress
import logging
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Self

import httpx

from notification.logging import NOTIFICATION_LOG_LEVEL_VAR, parse_log_level

TELEGRAM_BOT_TOKEN_VAR = "TELEGRAM_BOT_TOKEN"
NOTIFICATION_TELEGRAM_API_BASE_URL_VAR = "NOTIFICATION_TELEGRAM_API_BASE_URL"
NOTIFICATION_TELEGRAM_TIMEOUT_VAR = "NOTIFICATION_TELEGRAM_TIMEOUT_SECONDS"
NOTIFICATION_TELEGRAM_MAX_MESSAGES_PER_SECOND_VAR = (
    "NOTIFICATION_TELEGRAM_MAX_MESSAGES_PER_SECOND"
)
NOTIFICATION_TELEGRAM_PER_CHAT_MIN_INTERVAL_VAR = (
    "NOTIFICATION_TELEGRAM_PER_CHAT_MIN_INTERVAL_SECONDS"
)
DEFAULT_TELEGRAM_API_BASE_URL = "https://api.telegram.org"
DEFAULT_TELEGRAM_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_MESSAGES_PER_SECOND = 10.0
DEFAULT_PER_CHAT_MIN_INTERVAL_SECONDS = 1.1

_OTHER_TOKENS = (
    "NOTIFICATION_MARKETPLACE_SERVICE_TOKEN",
    "MARKETPLACE_NOTIFICATION_SERVICE_TOKEN",
)
_BOT_TOKEN_RE = re.compile(r"^[1-9][0-9]{0,18}:[A-Za-z0-9_-]{20,}$")
_LOOPBACK_RE = re.compile(
    r"^(?i:(localhost|127\.0\.0\.1|\[[0-9a-f:]+\]))(?::([1-9][0-9]{0,4}))?$"
)
_VALID_LEVELS = frozenset({10, 20, 30, 40, 50})
_T = NOTIFICATION_TELEGRAM_TIMEOUT_VAR
_R = NOTIFICATION_TELEGRAM_MAX_MESSAGES_PER_SECOND_VAR
_C = NOTIFICATION_TELEGRAM_PER_CHAT_MIN_INTERVAL_VAR
_SPECS = (
    ("timeout_seconds", _T, 10.0, 0.0, 60.0, False),
    ("max_messages_per_second", _R, 10.0, 0.1, 20.0, True),
    ("per_chat_min_interval_seconds", _C, 1.1, 1.0, 60.0, True),
)


def _bad_chars(value: str) -> bool:
    return any(not ("!" <= ch <= "~") for ch in value)


def _check_httpx_loopback(
    candidate: str, scheme: str, host: str, port: int | None
) -> bool:
    exp_port = None if (scheme, port) in {("http", 80), ("https", 443)} else port
    try:
        p = httpx.URL(candidate)
        raw_host = p.raw_host.decode("ascii")
        if host.startswith("["):
            addr = ipaddress.IPv6Address(host[1:-1])
            host_ok = addr.is_loopback and addr == ipaddress.IPv6Address(raw_host)
        else:
            host_ok = raw_host.lower() == host.lower()
    except ValueError, UnicodeError, httpx.InvalidURL:
        return False
    parts = (p.scheme, p.port, p.userinfo, p.raw_path, p.query, p.fragment)
    return host_ok and bool(p.host) and parts == (scheme, exp_port, b"", b"/", b"", "")


def _validate_api_base_url(value: object) -> str:
    bad = ValueError(NOTIFICATION_TELEGRAM_API_BASE_URL_VAR)
    if (
        type(value) is not str
        or _bad_chars(value)
        or "://" not in value
        or any(ch in value for ch in "?#\\@%")
    ):
        raise bad
    scheme, rest = value.split("://", 1)
    if scheme not in {"http", "https"} or (
        "/" in rest and not (rest.endswith("/") and rest.count("/") == 1)
    ):
        raise bad
    rest = rest.removesuffix("/")
    if rest.lower() in {"api.telegram.org", "api.telegram.org:443"}:
        if scheme == "https":
            return DEFAULT_TELEGRAM_API_BASE_URL
        raise bad
    if (match := _LOOPBACK_RE.fullmatch(rest)) is None:
        raise bad
    host, port_s = match.group(1), match.group(2)
    port = int(port_s) if port_s is not None else None
    candidate = f"{scheme}://{rest}"
    if (port is not None and port > 65535) or not _check_httpx_loopback(
        candidate, scheme, host, port
    ):
        raise bad
    return candidate


def _bounded(value: object, var: str, low: float, high: float, *, inc: bool) -> float:
    is_num = type(value) is int or (type(value) is float and math.isfinite(value))
    if not is_num or not (low <= value <= high if inc else low < value <= high):
        raise ValueError(var)
    return float(value)


def _env_float(environ: Mapping[str, str], var: str, default: float) -> float:
    if var not in environ:
        return default
    raw = environ[var]
    if type(raw) is not str or not raw or _bad_chars(raw):
        raise ValueError(var)
    try:
        return float(raw)
    except ValueError, OverflowError:
        raise ValueError(var) from None


@dataclass(frozen=True, slots=True)
class NotificationTelegramTransportSettings:
    """Validated settings for Notification outbound Telegram Bot API calls."""

    bot_token: str = field(repr=False)
    api_base_url: str = field(default=DEFAULT_TELEGRAM_API_BASE_URL, repr=False)
    timeout_seconds: float = DEFAULT_TELEGRAM_TIMEOUT_SECONDS
    max_messages_per_second: float = DEFAULT_MAX_MESSAGES_PER_SECOND
    per_chat_min_interval_seconds: float = DEFAULT_PER_CHAT_MIN_INTERVAL_SECONDS
    log_level: int = logging.INFO

    def __post_init__(self) -> None:
        if type(self.bot_token) is not str or not _BOT_TOKEN_RE.fullmatch(
            self.bot_token
        ):
            raise ValueError(TELEGRAM_BOT_TOKEN_VAR) from None
        object.__setattr__(
            self, "api_base_url", _validate_api_base_url(self.api_base_url)
        )
        for attr, var, _, low, high, inc in _SPECS:
            object.__setattr__(
                self, attr, _bounded(getattr(self, attr), var, low, high, inc=inc)
            )
        if type(self.log_level) is not int or self.log_level not in _VALID_LEVELS:
            raise ValueError(NOTIFICATION_LOG_LEVEL_VAR)

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Self:
        token = environ.get(TELEGRAM_BOT_TOKEN_VAR, "")
        if (
            type(token) is not str
            or not token
            or token in {environ.get(v) for v in _OTHER_TOKENS}
        ):
            raise ValueError(TELEGRAM_BOT_TOKEN_VAR) from None
        t_sec, rate, per_chat = (
            _env_float(environ, var, d) for _, var, d, _, _, _ in _SPECS
        )
        url = environ.get(
            NOTIFICATION_TELEGRAM_API_BASE_URL_VAR, DEFAULT_TELEGRAM_API_BASE_URL
        )
        return cls(
            token,
            url,
            t_sec,
            rate,
            per_chat,
            parse_log_level(environ.get(NOTIFICATION_LOG_LEVEL_VAR)),
        )
