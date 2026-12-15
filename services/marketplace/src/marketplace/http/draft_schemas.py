"""Wire models and exact input conversion for the listing draft HTTP contract."""

import re
from decimal import Decimal
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from marketplace.discovery.domain.location import CityId, GeoPoint, ListingLocation
from marketplace.listings.application.drafts import LocationDraftInput
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.values import (
    LISTING_UNSET,
    ListingCategory,
    ListingContactMode,
    ListingContactPreferences,
    ListingUnset,
    ListingValidationError,
)

type Category = Literal[
    "TOOLS",
    "ELECTRONICS",
    "SPORTS_OUTDOOR",
    "HOME_APPLIANCES",
    "EVENTS_PARTY",
    "KIDS_BABY",
    "PHOTO_VIDEO",
    "MUSIC_AUDIO",
    "TRANSPORT_ACCESSORIES",
    "OTHER",
]


def parse_uuid(value: str) -> UUID:
    try:
        parsed = UUID(value)
    except ValueError as exc:
        raise ListingValidationError("Invalid resource ID") from exc
    if value.lower() not in (str(parsed), parsed.hex):
        raise ListingValidationError("Invalid resource ID")
    return parsed


def _decimal(value: str) -> Decimal:
    if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", value):
        raise ListingValidationError("An exact decimal string is required")
    return Decimal(value)


class _StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PriceRequest(_StrictRequest):
    amount: str
    currency: Literal["RUB", "USD", "EUR"]
    period_unit: Literal["HOUR", "DAY", "WEEK", "MONTH"]

    def to_price(self) -> RentalPrice:
        return RentalPrice(
            _decimal(self.amount),
            Currency(self.currency),
            RentalPeriodUnit(self.period_unit),
        )


class CoordinatesRequest(_StrictRequest):
    latitude: str
    longitude: str

    def to_point(self) -> GeoPoint:
        return GeoPoint(_decimal(self.latitude), _decimal(self.longitude))


class LocationRequest(_StrictRequest):
    city_id: str
    coordinates: CoordinatesRequest | None = None

    def to_location(self) -> LocationDraftInput:
        return LocationDraftInput(
            CityId(parse_uuid(self.city_id)),
            self.coordinates.to_point() if self.coordinates else None,
        )


class ContactPreferencesRequest(_StrictRequest):
    mode: Literal["IN_BOT_ONLY", "IN_BOT_AND_DIRECT"]
    share_telegram_username: bool = False
    share_phone: bool = False
    share_email: bool = False

    def to_preferences(self) -> ListingContactPreferences:
        return ListingContactPreferences(
            mode=ListingContactMode(self.mode),
            share_telegram_username=self.share_telegram_username,
            share_phone=self.share_phone,
            share_email=self.share_email,
        )


class _DraftRequest(_StrictRequest):
    description: str | None = None
    rental_terms: str | None = None
    category: Category | None = None
    price: PriceRequest | None = None
    location: LocationRequest | None = None
    contact_preferences: ContactPreferencesRequest | None = None
    claimed_telegram_user_id: int | None = None

    def to_category(self) -> ListingCategory | None:
        return ListingCategory(self.category) if self.category else None

    def to_price(self) -> RentalPrice | None:
        return self.price.to_price() if self.price else None

    def to_location(self) -> LocationDraftInput | None:
        return self.location.to_location() if self.location else None


class CreateDraftRequest(_DraftRequest):
    title: str
    photos: list[str] = Field(default_factory=list)


class EditDraftRequest(_DraftRequest):
    title: str | None = None
    photos: list[str] | None = None

    def change[T](self, field: str, value: T) -> T | ListingUnset:
        return value if field in self.model_fields_set else LISTING_UNSET


class PriceResponse(BaseModel):
    amount: str
    currency: str
    period_unit: str

    @classmethod
    def from_price(cls, price: RentalPrice) -> Self:
        return cls(
            amount=str(price.amount),
            currency=price.currency.value,
            period_unit=price.period_unit.value,
        )


class DraftLocationResponse(BaseModel):
    city_id: str
    has_coordinates: bool

    @classmethod
    def from_location(cls, location: ListingLocation) -> Self:
        return cls(
            city_id=str(location.city_id.value),
            has_coordinates=location.has_coordinates,
        )


class ContactPreferencesResponse(BaseModel):
    mode: str
    share_telegram_username: bool
    share_phone: bool
    share_email: bool

    @classmethod
    def from_preferences(cls, preferences: ListingContactPreferences) -> Self:
        return cls(
            mode=preferences.mode.value,
            share_telegram_username=preferences.share_telegram_username,
            share_phone=preferences.share_phone,
            share_email=preferences.share_email,
        )


class ListingDraftResponse(BaseModel):
    listing_id: str
    owner_user_id: str
    status: Literal["DRAFT"]
    is_public: Literal[False]
    is_ready_for_submission: bool
    missing_submission_fields: list[str]
    title: str
    description: str | None
    rental_terms: str | None
    category: str | None
    price: PriceResponse | None
    location: DraftLocationResponse | None
    contact_preferences: ContactPreferencesResponse
    photos: list[str]
    created_at: str
    updated_at: str


class ListingDraftListResponse(BaseModel):
    drafts: list[ListingDraftResponse]
