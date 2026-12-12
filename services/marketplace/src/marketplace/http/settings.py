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


def _version(environ: Mapping[str, str], key: str) -> str:
    try:
        return normalize_policy_version(environ.get(key, ""))
    except IdentityValidationError:
        raise ValueError(key) from None


@dataclass(frozen=True, slots=True)
class MarketplaceHttpSettings:
    gateway_service_token: str = field(repr=False)
    required_legal_versions: RequiredLegalVersions
    log_level: int = logging.INFO

    def __post_init__(self) -> None:
        token = self.gateway_service_token
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
            raise ValueError(_TOKEN)

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Self:
        return cls(
            environ.get(_TOKEN, ""),
            RequiredLegalVersions(
                _version(environ, "MARKETPLACE_REQUIRED_TERMS_VERSION"),
                _version(environ, "MARKETPLACE_REQUIRED_PRIVACY_NOTICE_VERSION"),
            ),
            log_level=parse_log_level(environ.get("MARKETPLACE_LOG_LEVEL")),
        )
