"""Strict wire models and exact lexical validation for discovery search and detail."""

import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, field_validator

from marketplace.discovery.application import detail as discovery_detail
from marketplace.discovery.domain import criteria, location, radius_matching, results
from marketplace.http.draft_schemas import PriceResponse
from marketplace.listings.domain.money import Currency, RentalPeriodUnit
from marketplace.listings.domain.values import (
    ListingContactMode,
    ListingId,
    ListingValidationError,
)

type _ContactModeWire = Literal["IN_BOT_ONLY", "IN_BOT_AND_DIRECT"]
_CONTACT_MODES: dict[ListingContactMode, _ContactModeWire] = {
    ListingContactMode.IN_BOT_ONLY: "IN_BOT_ONLY",
    ListingContactMode.IN_BOT_AND_DIRECT: "IN_BOT_AND_DIRECT",
}

_COORD_RE = re.compile(r"[+-]?[0-9]+(?:\.[0-9]{1,6})?", re.ASCII)
_AMOUNT_RE = re.compile(r"[0-9]+(?:\.[0-9]{1,2})?", re.ASCII)


def _dec(raw: str, pattern: re.Pattern[str]) -> Decimal:
    if pattern.fullmatch(raw) is not None:
        try:
            return Decimal(raw)
        except InvalidOperation, ValueError:
            pass
    raise criteria.SearchCriteriaValidationError("Exact decimal string is required")


def _city_id(raw: str) -> location.CityId:
    try:
        parsed = UUID(raw)
    except ValueError:
        parsed = None
    if parsed is None or str(parsed) != raw:
        raise criteria.SearchCriteriaValidationError("Canonical city UUID is required")
    return location.CityId(parsed)


def parse_listing_id(raw: str) -> ListingId:
    if not isinstance(raw, str) or not raw.isascii() or len(raw) != 36:
        raise ListingValidationError("Canonical listing UUID is required")
    try:
        parsed = UUID(raw)
    except ValueError:
        parsed = None
    if parsed is None or str(parsed) != raw:
        raise ListingValidationError("Canonical listing UUID is required")
    return ListingId(parsed)


def _utc_iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _StrictRequest(_StrictModel):
    def __repr__(self) -> str:
        return f"{type(self).__name__}(<redacted>)"

    def __str__(self) -> str:
        return self.__repr__()


class RadiusFilterRequest(_StrictRequest):
    latitude: str
    longitude: str
    radius_km: int

    def to_filter(self) -> radius_matching.RadiusFilter:
        lat, lon = _dec(self.latitude, _COORD_RE), _dec(self.longitude, _COORD_RE)
        return radius_matching.RadiusFilter(location.GeoPoint(lat, lon), self.radius_km)


class PriceFilterRequest(_StrictRequest):
    currency: Literal["RUB", "USD", "EUR"]
    period_unit: Literal["HOUR", "DAY", "WEEK", "MONTH"]
    min_amount: str | None = None
    max_amount: str | None = None

    def to_filter(self) -> criteria.PriceFilter:
        lo = None if self.min_amount is None else _dec(self.min_amount, _AMOUNT_RE)
        hi = None if self.max_amount is None else _dec(self.max_amount, _AMOUNT_RE)
        return criteria.PriceFilter(
            Currency(self.currency),
            RentalPeriodUnit(self.period_unit),
            min_amount=lo,
            max_amount=hi,
        )


class DiscoverySearchRequest(_StrictRequest):
    keyword: str | None = None
    city_id: str | None = None
    radius: RadiusFilterRequest | None = None
    price: PriceFilterRequest | None = None
    sort: Literal["NEWEST", "PRICE_ASC", "PRICE_DESC", "DISTANCE_ASC"] = "NEWEST"
    limit: int = 5
    offset: int = 0
    claimed_telegram_user_id: int | None = None

    def to_criteria(self) -> criteria.SearchCriteria:
        kw = criteria.KeywordFilter(self.keyword) if self.keyword is not None else None
        cid = _city_id(self.city_id) if self.city_id is not None else None
        return criteria.SearchCriteria(
            keyword=kw,
            city_id=cid,
            radius=self.radius.to_filter() if self.radius is not None else None,
            price=self.price.to_filter() if self.price is not None else None,
        )


class DiscoverySearchItemResponse(_StrictModel):
    listing_id: str
    title: str
    category: str
    price: PriceResponse
    city_label: str
    photo_count: int
    created_at: str
    distance_bucket_km: int | None

    @classmethod
    def from_item(cls, item: results.SearchItem) -> Self:
        return cls(
            listing_id=str(item.listing_id.value),
            title=item.title,
            category=item.category.value,
            price=PriceResponse.from_price(item.price),
            city_label=item.city_label,
            photo_count=item.photo_count,
            created_at=item.created_at.isoformat().replace("+00:00", "Z"),
            distance_bucket_km=item.distance_bucket_km,
        )


class DiscoverySearchResponse(_StrictModel):
    items: list[DiscoverySearchItemResponse]
    has_more: bool
    next_offset: int | None
    navigation_limit_reached: bool
    limit: int
    offset: int

    @classmethod
    def from_page(cls, page: results.SearchPage, *, limit: int, offset: int) -> Self:
        return cls(
            items=[DiscoverySearchItemResponse.from_item(i) for i in page.items],
            has_more=page.has_more,
            next_offset=page.next_offset,
            navigation_limit_reached=page.navigation_limit_reached,
            limit=limit,
            offset=offset,
        )


class DiscoveryDetailResponse(_StrictModel):
    listing_id: str
    title: str
    description: str
    rental_terms: str
    category: str
    price: PriceResponse
    city_label: str
    photo_positions: list[int]
    contact_mode: _ContactModeWire
    created_at: str
    updated_at: str

    @field_validator("photo_positions")
    @classmethod
    def _validate_photo_positions(cls, value: list[int]) -> list[int]:
        if len(value) > 10 or value != list(range(len(value))):
            raise ValueError("Photo positions must be contiguous from 0 to 10 items")
        return value

    @classmethod
    def from_detail(cls, item: discovery_detail.ListingDetail) -> Self:
        return cls(
            listing_id=str(item.listing_id.value),
            title=item.title,
            description=item.description,
            rental_terms=item.rental_terms,
            category=item.category.value,
            price=PriceResponse.from_price(item.price),
            city_label=item.city_label,
            photo_positions=list(item.photo_positions),
            contact_mode=_CONTACT_MODES[item.contact_mode],
            created_at=_utc_iso(item.created_at),
            updated_at=_utc_iso(item.updated_at),
        )
