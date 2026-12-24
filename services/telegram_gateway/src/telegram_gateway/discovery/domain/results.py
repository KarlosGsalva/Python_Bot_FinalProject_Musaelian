"""Validate the public projection and continuation before showing any result."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from telegram_gateway.discovery.domain.criteria import (
    RADII_KM,
    SearchDraft,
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

    def valid_for(self, draft: SearchDraft) -> bool:
        return (
            is_canonical_uuid(self.listing_id)
            and type(self.category) is GatewayListingCategory
            and single_line(self.title)
            and self.title == self.title.strip()
            and 3 <= len(self.title) <= 120
            and single_line(self.city_label)
            and 1 <= len(self.city_label) <= 222
            and self.city_label == self.city_label.strip()
            and type(self.photo_count) is int
            and 0 <= self.photo_count <= 10
            and type(self.created_at) is datetime
            and self.created_at.utcoffset() == timedelta(0)
            and self._valid_distance(draft.radius_km)
            and self._valid_price(draft)
        )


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

    def valid_for(self, draft: SearchDraft, offset: int) -> bool:
        try:
            return (
                self._valid_window(draft, offset)
                and all(
                    type(item) is SearchItem and item.valid_for(draft)
                    for item in self.items
                )
                and len({item.listing_id for item in self.items}) == len(self.items)
            )
        except AttributeError, TypeError, ValueError, OverflowError:
            # Partial or malformed responses must not expose even a valid prefix.
            return False
