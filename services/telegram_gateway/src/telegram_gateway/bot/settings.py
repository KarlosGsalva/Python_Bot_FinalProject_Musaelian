import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, Self
from unicodedata import category

from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
from telegram_gateway.logging import parse_log_level
from telegram_gateway.redis.settings import GatewayRedisSettings

_TOKEN = "TELEGRAM_BOT_TOKEN"
_MODE = "GATEWAY_UPDATE_MODE"
_TERMS = "GATEWAY_TERMS_VERSION"
_PRIVACY = "GATEWAY_PRIVACY_NOTICE_VERSION"
_DISCLOSURE = "GATEWAY_DISCLOSURE_CONSENT_VERSION"
_DEFAULT_DISCLOSURE = "disclosure-v1"


def _version(value: str, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(key)
    if any(category(char) in {"Cc", "Zl", "Zp", "Cs"} for char in value):
        raise ValueError(key)
    return value.strip()


@dataclass(frozen=True, slots=True)
class GatewayRuntimeSettings:
    bot_token: str = field(repr=False)
    marketplace: MarketplaceClientSettings
    redis: GatewayRedisSettings
    terms_version: str
    privacy_notice_version: str
    update_mode: Literal["polling"] = "polling"
    log_level: int = logging.INFO
    disclosure_consent_version: str = _DEFAULT_DISCLOSURE

    def __post_init__(self) -> None:
        if (
            not isinstance(self.bot_token, str)
            or not re.fullmatch(r"[1-9][0-9]{0,18}:[A-Za-z0-9_-]{20,}", self.bot_token)
            or self.bot_token == self.marketplace.service_token
        ):
            raise ValueError(_TOKEN) from None
        if self.update_mode != "polling":
            raise ValueError(_MODE)
        object.__setattr__(self, "terms_version", _version(self.terms_version, _TERMS))
        privacy = _version(self.privacy_notice_version, _PRIVACY)
        object.__setattr__(self, "privacy_notice_version", privacy)
        disclosure = _version(self.disclosure_consent_version, _DISCLOSURE)
        object.__setattr__(self, "disclosure_consent_version", disclosure)

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Self:
        if not (token := environ.get(_TOKEN)):
            raise ValueError(_TOKEN) from None
        mode = environ.get(_MODE, "polling")
        if mode != "polling":
            raise ValueError(_MODE)
        return cls(
            bot_token=token,
            marketplace=MarketplaceClientSettings.from_env(environ),
            redis=GatewayRedisSettings.from_env(environ),
            terms_version=environ.get(_TERMS, ""),
            privacy_notice_version=environ.get(_PRIVACY, ""),
            disclosure_consent_version=environ.get(_DISCLOSURE, _DEFAULT_DISCLOSURE),
            update_mode=mode,
            log_level=parse_log_level(environ.get("GATEWAY_LOG_LEVEL")),
        )
