"""Exact wire values shared by listing draft requests and responses."""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import TypedDict
from uuid import UUID


class GatewayListingCategory(Enum):
    TOOLS = "TOOLS"
    ELECTRONICS = "ELECTRONICS"
    SPORTS_OUTDOOR = "SPORTS_OUTDOOR"
    HOME_APPLIANCES = "HOME_APPLIANCES"
    EVENTS_PARTY = "EVENTS_PARTY"
    KIDS_BABY = "KIDS_BABY"
    PHOTO_VIDEO = "PHOTO_VIDEO"
    MUSIC_AUDIO = "MUSIC_AUDIO"
    TRANSPORT_ACCESSORIES = "TRANSPORT_ACCESSORIES"
    OTHER = "OTHER"


class GatewayCurrency(Enum):
    RUB = "RUB"
    USD = "USD"
    EUR = "EUR"


class GatewayRentalPeriodUnit(Enum):
    HOUR = "HOUR"
    DAY = "DAY"
    WEEK = "WEEK"
    MONTH = "MONTH"


class GatewayContactMode(Enum):
    IN_BOT_ONLY = "IN_BOT_ONLY"
    IN_BOT_AND_DIRECT = "IN_BOT_AND_DIRECT"


def _decimal(value: str) -> str:
    if isinstance(value, str) and re.fullmatch(
        r"[+-]?(?:[0-9]+(?:[.,][0-9]*)?|[.,][0-9]+)", value
    ):
        return value.replace(",", ".")
    raise ValueError("Expected an exact decimal string")


@dataclass(frozen=True, slots=True)
class GatewayPrice:
    amount: str
    currency: GatewayCurrency
    period_unit: GatewayRentalPeriodUnit

    def __post_init__(self) -> None:
        if not isinstance(self.currency, GatewayCurrency) or not isinstance(
            self.period_unit, GatewayRentalPeriodUnit
        ):
            raise ValueError("Invalid price currency or period unit")
        object.__setattr__(self, "amount", _decimal(self.amount))


@dataclass(frozen=True, slots=True)
class GatewayCoordinates:
    latitude: str = field(repr=False)
    longitude: str = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "latitude", _decimal(self.latitude))
        object.__setattr__(self, "longitude", _decimal(self.longitude))


@dataclass(frozen=True, slots=True)
class GatewayLocationInput:
    city_id: UUID
    coordinates: GatewayCoordinates | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.city_id, UUID) or not isinstance(
            self.coordinates, GatewayCoordinates | None
        ):
            raise ValueError("Expected a city ID and optional coordinates")


@dataclass(frozen=True, slots=True)
class GatewayContactPreferences:
    mode: GatewayContactMode = GatewayContactMode.IN_BOT_ONLY
    share_telegram_username: bool = False
    share_phone: bool = False
    share_email: bool = False

    def __post_init__(self) -> None:
        flags = (self.share_telegram_username, self.share_phone, self.share_email)
        if not isinstance(self.mode, GatewayContactMode) or not all(
            type(flag) is bool for flag in flags
        ):
            raise ValueError("Invalid contact mode or sharing flags")


def parse_uuid(value: UUID | str) -> UUID:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        result = UUID(value)
        if value.lower() in (str(result), result.hex):
            return result
    raise ValueError("Invalid resource ID")


def parse_location(
    city_id: UUID | str, lat: str | None, lon: str | None
) -> GatewayLocationInput:
    if lat is None and lon is None:
        return GatewayLocationInput(parse_uuid(city_id))
    if lat is None or lon is None:
        raise ValueError("Expected both coordinates")
    return GatewayLocationInput(parse_uuid(city_id), GatewayCoordinates(lat, lon))


type PhotoReferences = Sequence[str]


def parse_photos(photos: PhotoReferences) -> tuple[str, ...]:
    if not isinstance(photos, Sequence) or isinstance(photos, str | bytes):
        raise ValueError("Expected a sequence of photo references")
    return tuple(photos)


class CityFilters(TypedDict):
    query: str | None
    country_code: str | None


def parse_city_filters(query: str | None, country_code: str | None) -> CityFilters:
    if not isinstance(query, str | None) or not isinstance(country_code, str | None):
        raise ValueError("Invalid city catalog filters")
    return {"query": query, "country_code": country_code}
