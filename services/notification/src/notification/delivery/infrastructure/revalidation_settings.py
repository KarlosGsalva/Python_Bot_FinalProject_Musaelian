"""Validated environment settings for Notification Marketplace HTTP revalidation."""

import ipaddress
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Self

import httpx

NOTIFICATION_MARKETPLACE_BASE_URL_VAR = "NOTIFICATION_MARKETPLACE_BASE_URL"
NOTIFICATION_MARKETPLACE_SERVICE_TOKEN_VAR = "NOTIFICATION_MARKETPLACE_SERVICE_TOKEN"
NOTIFICATION_MARKETPLACE_TIMEOUT_VAR = "NOTIFICATION_MARKETPLACE_TIMEOUT_SECONDS"

_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_PORT_RE = re.compile(r"^[0-9]{1,5}$")
_TOKEN_RE = re.compile(r"^[!-~]+$")
_MAX_TIMEOUT_SECONDS = 60.0


def _has_bad_chars(value: str) -> bool:
    return any(not ("!" <= ch <= "~") for ch in value)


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
    for label in labels:
        if label.lower().startswith("xn--"):
            try:
                label.encode("ascii").decode("idna")
                _ = httpx.URL(f"https://{label}").host
            except ValueError, UnicodeError, httpx.InvalidURL:
                return False
    return True


def _parse_hostport(raw: str) -> tuple[str, int | None] | None:
    if not raw or raw.endswith(":") or "%" in raw:
        return None
    ipv6 = raw.startswith("[")
    if ipv6:
        end = raw.find("]")
        host, rest = raw[1:end], raw[end + 1 :]
        if end <= 1 or (rest and not rest.startswith(":")):
            return None
        if not rest:
            return (host, None) if _is_valid_host(host, ipv6=True) else None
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


def _hosts_match(parsed_host: str, host: str) -> bool:
    if ":" in host:
        try:
            return ipaddress.IPv6Address(parsed_host) == ipaddress.IPv6Address(host)
        except ValueError:
            return False
    return parsed_host.lower() == host.lower()


def _matches_httpx_url(
    normalized: str, scheme: str, host: str, port: int | None
) -> bool:
    expected_port = None if (scheme, port) in {("http", 80), ("https", 443)} else port
    try:
        parsed = httpx.URL(normalized)
        parsed_host = parsed.host
        raw_host = parsed.raw_host.decode("ascii")
        return (
            parsed.scheme == scheme
            and parsed.port == expected_port
            and parsed.userinfo == b""
            and parsed.raw_path == b"/"
            and parsed.query == b""
            and parsed.fragment == ""
            and bool(parsed_host)
            and _hosts_match(raw_host, host)
        )
    except ValueError, UnicodeError, httpx.InvalidURL:
        return False


def _validate_base_url(value: object) -> str:
    bad = ValueError(NOTIFICATION_MARKETPLACE_BASE_URL_VAR)
    if (
        type(value) is not str
        or _has_bad_chars(value)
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
    parsed_hp = _parse_hostport(rest)
    if parsed_hp is None or not _matches_httpx_url(
        f"{scheme}://{rest}", scheme, parsed_hp[0], parsed_hp[1]
    ):
        raise bad
    return f"{scheme}://{rest}"


def _validate_timeout(value: object) -> float:
    if type(value) is int:
        if not 0 < value <= 60:
            raise ValueError(NOTIFICATION_MARKETPLACE_TIMEOUT_VAR)
        return float(value)
    if (
        type(value) is not float
        or not math.isfinite(value)
        or not 0.0 < value <= _MAX_TIMEOUT_SECONDS
    ):
        raise ValueError(NOTIFICATION_MARKETPLACE_TIMEOUT_VAR)
    return value


@dataclass(frozen=True, slots=True)
class NotificationMarketplaceClientSettings:
    """Validated Marketplace revalidation HTTP settings for Notification."""

    base_url: str = field(repr=False)
    service_token: str = field(repr=False)
    timeout_seconds: float = 5.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "base_url", _validate_base_url(self.base_url))
        if type(self.service_token) is not str or not _TOKEN_RE.fullmatch(
            self.service_token
        ):
            raise ValueError(NOTIFICATION_MARKETPLACE_SERVICE_TOKEN_VAR)
        object.__setattr__(
            self, "timeout_seconds", _validate_timeout(self.timeout_seconds)
        )

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Self:
        url = environ.get(NOTIFICATION_MARKETPLACE_BASE_URL_VAR, "")
        token = environ.get(NOTIFICATION_MARKETPLACE_SERVICE_TOKEN_VAR, "")
        raw_timeout = environ.get(NOTIFICATION_MARKETPLACE_TIMEOUT_VAR, "5.0")
        if type(raw_timeout) is not str or _has_bad_chars(raw_timeout):
            raise ValueError(NOTIFICATION_MARKETPLACE_TIMEOUT_VAR)
        try:
            timeout = float(raw_timeout)
        except ValueError, OverflowError:
            raise ValueError(NOTIFICATION_MARKETPLACE_TIMEOUT_VAR) from None
        return cls(url, token, timeout)
