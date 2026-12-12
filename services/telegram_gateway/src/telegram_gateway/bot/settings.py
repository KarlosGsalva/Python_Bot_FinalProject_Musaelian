import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, Self

from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
from telegram_gateway.redis.settings import GatewayRedisSettings

_TOKEN = "TELEGRAM_BOT_TOKEN"
_MODE = "GATEWAY_UPDATE_MODE"


@dataclass(frozen=True, slots=True)
class GatewayRuntimeSettings:
    bot_token: str = field(repr=False)
    marketplace: MarketplaceClientSettings
    redis: GatewayRedisSettings
    update_mode: Literal["polling"] = "polling"

    def __post_init__(self) -> None:
        if (
            not isinstance(self.bot_token, str)
            or not re.fullmatch(r"[1-9][0-9]{0,18}:[A-Za-z0-9_-]{20,}", self.bot_token)
            or self.bot_token == self.marketplace.service_token
        ):
            raise ValueError(_TOKEN) from None
        if self.update_mode != "polling":
            raise ValueError(_MODE)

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
            update_mode=mode,
        )
