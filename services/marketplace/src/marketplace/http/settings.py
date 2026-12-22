import hmac
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Self

from marketplace.http.logging import parse_log_level
from marketplace.identity.domain.legal import (
    RequiredLegalVersions,
    normalize_policy_version,
)
from marketplace.identity.domain.values import IdentityValidationError

_TOKEN = "MARKETPLACE_GATEWAY_SERVICE_TOKEN"
_NOTIFICATION_TOKEN = "MARKETPLACE_NOTIFICATION_SERVICE_TOKEN"


def _version(environ: Mapping[str, str], key: str) -> str:
    try:
        return normalize_policy_version(environ.get(key, ""))
    except IdentityValidationError:
        raise ValueError(key) from None


def _validate_token(token: object, key: str) -> str:
    if type(token) is not str or not re.fullmatch(r"[!-~]+", token):
        raise ValueError(key)
    return token


@dataclass(frozen=True, slots=True)
class MarketplaceHttpSettings:
    gateway_service_token: str = field(repr=False)
    required_legal_versions: RequiredLegalVersions
    log_level: int = logging.INFO
    notification_service_token: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        gateway = _validate_token(self.gateway_service_token, _TOKEN)
        if self.notification_service_token is not None:
            notification = _validate_token(
                self.notification_service_token, _NOTIFICATION_TOKEN
            )
            if hmac.compare_digest(gateway, notification):
                raise ValueError(_NOTIFICATION_TOKEN)

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Self:
        return cls(
            environ.get(_TOKEN, ""),
            RequiredLegalVersions(
                _version(environ, "MARKETPLACE_REQUIRED_TERMS_VERSION"),
                _version(environ, "MARKETPLACE_REQUIRED_PRIVACY_NOTICE_VERSION"),
            ),
            log_level=parse_log_level(environ.get("MARKETPLACE_LOG_LEVEL")),
            notification_service_token=environ.get(_NOTIFICATION_TOKEN, ""),
        )
