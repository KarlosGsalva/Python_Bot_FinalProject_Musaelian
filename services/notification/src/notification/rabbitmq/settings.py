"""Validated Notification RabbitMQ consumer settings."""

import ipaddress
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Self
from urllib.parse import unquote_to_bytes

from yarl import URL

NOTIFICATION_RABBITMQ_URL_VAR = "NOTIFICATION_RABBITMQ_URL"
NOTIFICATION_RABBITMQ_TIMEOUT_VAR = "NOTIFICATION_RABBITMQ_TIMEOUT_SECONDS"
MARKETPLACE_EVENTS_EXCHANGE = "marketplace.events"
NOTIFICATION_LISTING_MODERATION_QUEUE = "notification.listing_moderation.v1"
_ALLOWED_USER_VHOSTS = frozenset(
    {
        ("notification_consumer", "marketplace_dev"),
        ("notification_test_consumer", "marketplace_test"),
    }
)
_PERCENT_ESCAPE_RE = re.compile(r"%([0-9A-Fa-f]{2})?")
_PORT_RE = re.compile(r"^[0-9]{1,5}$")
_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_MAX_TIMEOUT_SECONDS = 30.0


def _has_bad_chars(value: str) -> bool:
    return any(not ("!" <= ch <= "~") for ch in value)


def _decode_percent_utf8(value: str) -> str | None:
    if any(match.group(1) is None for match in _PERCENT_ESCAPE_RE.finditer(value)):
        return None
    try:
        decoded = unquote_to_bytes(value).decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None
    return None if _has_bad_chars(decoded) else decoded


def _is_valid_host(host: str, *, ipv6: bool) -> bool:
    if ipv6:
        try:
            ipaddress.IPv6Address(host)
            return True
        except ValueError:
            return False
    labels = host.split(".")
    if not (1 <= len(host) <= 253 and all(_HOST_LABEL_RE.fullmatch(x) for x in labels)):
        return False
    if all(label.isdigit() for label in labels):
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return False
    return True


def _parse_hostport(raw: str) -> tuple[str, int | None] | None:
    if not raw or raw.endswith(":") or "%" in raw:
        return None
    ipv6 = raw.startswith("[")
    if ipv6:
        end = raw.find("]")
        if end <= 1:
            return None
        host, rest = raw[1:end], raw[end + 1 :]
        if not rest:
            return (host, None) if _is_valid_host(host, ipv6=True) else None
        if not rest.startswith(":"):
            return None
        port_text = rest[1:]
    elif "]" in raw or raw.count(":") > 1:
        return None
    elif ":" in raw:
        host, port_text = raw.split(":", 1)
    else:
        return (raw, None) if _is_valid_host(raw, ipv6=False) else None
    if not _is_valid_host(host, ipv6=ipv6) or not _PORT_RE.fullmatch(port_text):
        return None
    port = int(port_text)
    return (host, port) if 1 <= port <= 65535 else None


def _split_amqp_url(
    value: str, allowed_user_vhosts: frozenset[tuple[str, str]]
) -> tuple[str, str, str, str, int | None, str] | None:
    if not value or "?" in value or "#" in value or _has_bad_chars(value):
        return None
    if "://" not in value:
        return None
    scheme, rest = value.split("://", 1)
    if scheme not in {"amqp", "amqps"} or "/" not in rest:
        return None
    authority, vhost = rest.split("/", 1)
    if "/" in vhost or authority.count("@") != 1:
        return None
    userinfo, hostport = authority.split("@", 1)
    if userinfo.count(":") != 1:
        return None
    user, raw_password = userinfo.split(":", 1)
    if (user, vhost) not in allowed_user_vhosts:
        return None
    password = _decode_percent_utf8(raw_password)
    parsed_hp = _parse_hostport(hostport)
    if not password or parsed_hp is None:
        return None
    return scheme, user, password, parsed_hp[0], parsed_hp[1], vhost


def _hosts_match(parsed_host: str, host: str) -> bool:
    if ":" in host:
        try:
            return ipaddress.IPv6Address(parsed_host) == ipaddress.IPv6Address(host)
        except ValueError:
            return False
    return parsed_host.lower() == host.lower()


def _matches_yarl_url(
    value: str, parts: tuple[str, str, str, str, int | None, str]
) -> bool:
    scheme, user, password, host, port, vhost = parts
    expected_path = f"/{vhost}"
    parsed = URL(value)
    parsed_host = parsed.host or ""
    return (
        parsed.scheme == scheme
        and parsed.user == user
        and parsed.password == password
        and parsed.raw_path == expected_path
        and parsed.path == expected_path
        and not (parsed.raw_query_string or parsed.raw_fragment)
        and parsed.port == port
        and bool(parsed_host)
        and not _has_bad_chars(parsed_host)
        and _hosts_match(parsed_host, host)
    )


def validate_amqp_url(
    value: object, *, allowed_user_vhosts: frozenset[tuple[str, str]], key: str
) -> str:
    if type(value) is not str:
        raise ValueError(key)
    parts = _split_amqp_url(value, allowed_user_vhosts)
    if parts is None:
        raise ValueError(key)
    try:
        if not _matches_yarl_url(value, parts):
            raise ValueError(key)
    except ValueError, UnicodeError:
        raise ValueError(key) from None
    return value


def _validate_timeout(value: object) -> float:
    if type(value) is int:
        if not 0 < value <= 30:
            raise ValueError(NOTIFICATION_RABBITMQ_TIMEOUT_VAR)
        return float(value)
    if (
        type(value) is not float
        or not math.isfinite(value)
        or not 0.0 < value <= _MAX_TIMEOUT_SECONDS
    ):
        raise ValueError(NOTIFICATION_RABBITMQ_TIMEOUT_VAR)
    return value


@dataclass(frozen=True, slots=True)
class NotificationRabbitMQSettings:
    """Validated AMQP connection settings for the Notification consumer."""

    rabbitmq_url: str = field(repr=False)
    timeout_seconds: float = 5.0

    def __post_init__(self) -> None:
        validate_amqp_url(
            self.rabbitmq_url,
            allowed_user_vhosts=_ALLOWED_USER_VHOSTS,
            key=NOTIFICATION_RABBITMQ_URL_VAR,
        )
        object.__setattr__(
            self, "timeout_seconds", _validate_timeout(self.timeout_seconds)
        )

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Self:
        raw_timeout = environ.get(NOTIFICATION_RABBITMQ_TIMEOUT_VAR, "5.0")
        if type(raw_timeout) is not str or _has_bad_chars(raw_timeout):
            raise ValueError(NOTIFICATION_RABBITMQ_TIMEOUT_VAR)
        try:
            timeout = float(raw_timeout)
        except ValueError:
            raise ValueError(NOTIFICATION_RABBITMQ_TIMEOUT_VAR) from None
        return cls(environ.get(NOTIFICATION_RABBITMQ_URL_VAR, ""), timeout)
