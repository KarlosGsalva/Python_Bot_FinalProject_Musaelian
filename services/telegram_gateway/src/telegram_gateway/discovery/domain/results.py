"""Validate the public projection and continuation before showing any result."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from uuid import UUID

from telegram_gateway.discovery.domain.criteria import (
    RADII_KM,
    SearchDraft,
    SearchSort,
    single_line,
    valid_amount,
)
from telegram_gateway.listings.draft_values import (
    GatewayCurrency,
    GatewayListingCategory,
    GatewayRentalPeriodUnit,
)
from telegram_gateway.listings.lifecycle_contract import is_canonical_uuid

MAX_WINDOW = 1000
MIN_TITLE_LENGTH = 3
MAX_TITLE_LENGTH = 120
MAX_CITY_LABEL_LENGTH = 100 + len(", ") + 120  # City name and optional region.
MAX_PHOTO_COUNT = 10


@dataclass(frozen=True, slots=True, repr=False)
class SearchItem:
    listing_id: UUID
    title: str
    category: GatewayListingCategory
    amount: Decimal
    currency: GatewayCurrency
    period_unit: GatewayRentalPeriodUnit
    city_label: str
    photo_count: int
    created_at: datetime
    distance_bucket_km: int | None = None

    def _valid_price(self, draft: SearchDraft) -> bool:
        if not (
            valid_amount(self.amount)
            and type(self.currency) is GatewayCurrency
            and type(self.period_unit) is GatewayRentalPeriodUnit
        ):
            return False
        if draft.currency is None:
            return True
        return (
            self.currency is draft.currency
            and self.period_unit is draft.period_unit
            and (draft.min_price is None or self.amount >= draft.min_price)
            and (draft.max_price is None or self.amount <= draft.max_price)
        )

    def _valid_distance(self, radius: int | None) -> bool:
        band = self.distance_bucket_km
        if radius is None:
            return band is None
        return type(band) is int and band in RADII_KM and band <= radius

    def _valid_title(self) -> bool:
        return (
            single_line(self.title)
            and self.title == self.title.strip()
            and MIN_TITLE_LENGTH <= len(self.title) <= MAX_TITLE_LENGTH
        )

    def _valid_city_label(self) -> bool:
        return (
            single_line(self.city_label)
            and 1 <= len(self.city_label) <= MAX_CITY_LABEL_LENGTH
            and self.city_label == self.city_label.strip()
        )

    def _valid_photo_count(self) -> bool:
        return (
            type(self.photo_count) is int and 0 <= self.photo_count <= MAX_PHOTO_COUNT
        )

    def _valid_created_at(self) -> bool:
        if type(self.created_at) is not datetime:
            return False
        return self.created_at.utcoffset() == timedelta(0)

    def valid_for(self, draft: SearchDraft) -> bool:
        return (
            is_canonical_uuid(self.listing_id)
            and type(self.category) is GatewayListingCategory
            and self._valid_title()
            and self._valid_city_label()
            and self._valid_photo_count()
            and self._valid_created_at()
            and self._valid_distance(draft.radius_km)
            and self._valid_price(draft)
        )


def _ordered_tie(first: SearchItem, second: SearchItem) -> bool:
    return (first.created_at, first.listing_id) > (
        second.created_at,
        second.listing_id,
    )


def _ordered_price(first: SearchItem, second: SearchItem, *, descending: bool) -> bool:
    if first.amount == second.amount:
        return _ordered_tie(first, second)
    if descending:
        return first.amount > second.amount
    return first.amount < second.amount


def _ordered_distance(first: SearchItem, second: SearchItem) -> bool:
    first_band, second_band = first.distance_bucket_km, second.distance_bucket_km
    if first_band is None or second_band is None:
        return False
    if first_band != second_band:
        return first_band < second_band
    return _ordered_tie(first, second)


def _ordered_pair(first: SearchItem, second: SearchItem, sort: SearchSort) -> bool:
    if sort is SearchSort.NEWEST:
        return _ordered_tie(first, second)
    if sort is SearchSort.PRICE_ASC:
        return _ordered_price(first, second, descending=False)
    if sort is SearchSort.PRICE_DESC:
        return _ordered_price(first, second, descending=True)
    if sort is SearchSort.DISTANCE_ASC:
        return _ordered_distance(first, second)
    return False


@dataclass(frozen=True, slots=True, repr=False)
class SearchPage:
    items: tuple[SearchItem, ...]
    next_offset: int | None = None
    navigation_limit_reached: bool = False

    def _valid_window(self, draft: SearchDraft, offset: int) -> bool:
        if (
            type(self.items) is not tuple
            or type(self.navigation_limit_reached) is not bool
        ):
            return False
        end = min(offset + draft.limit, MAX_WINDOW)
        full = len(self.items) == end - offset
        if self.navigation_limit_reached:
            return full and end == MAX_WINDOW and self.next_offset is None
        if self.next_offset is None:
            return len(self.items) <= end - offset
        return (
            full
            and type(self.next_offset) is int
            and self.next_offset == end < MAX_WINDOW
        )

    def _valid_order(self, draft: SearchDraft) -> bool:
        if type(draft.sort) is not SearchSort:
            return False
        return all(
            _ordered_pair(first, second, draft.sort)
            for first, second in pairwise(self.items)
        )

    def valid_for(self, draft: SearchDraft, offset: int) -> bool:
        try:
            return (
                self._valid_window(draft, offset)
                and all(
                    type(item) is SearchItem and item.valid_for(draft)
                    for item in self.items
                )
                and len({item.listing_id for item in self.items}) == len(self.items)
                and self._valid_order(draft)
            )
        except AttributeError, TypeError, ValueError, OverflowError:
            # Partial or malformed responses must not expose even a valid prefix.
            return False
