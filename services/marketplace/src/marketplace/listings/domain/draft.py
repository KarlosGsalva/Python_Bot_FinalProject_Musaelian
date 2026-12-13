"""Private listing drafts and incremental content validation."""

from collections.abc import Collection
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TypedDict

from marketplace.discovery.domain.location import ListingLocation
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.money import RentalPrice
from marketplace.listings.domain.values import (
    LISTING_UNSET,
    ListingCategory,
    ListingContactPreferences,
    ListingId,
    ListingUnset,
    ListingValidationError,
    normalize_description,
    normalize_photos,
    normalize_rental_terms,
    normalize_title,
)

_SUBMISSION_FIELDS = ("description", "rental_terms", "category", "price", "location")


def _require_utc(timestamp: datetime) -> None:
    if not isinstance(timestamp, datetime) or timestamp.tzinfo is not UTC:
        raise ListingValidationError("Listing timestamps must use UTC")


def _require_update_time(updated_at: datetime, earliest: datetime) -> None:
    _require_utc(updated_at)
    if updated_at < earliest:
        raise ListingValidationError("Listing update precedes the existing timestamp")


class ListingDraftContentUpdates(TypedDict, total=False):
    """Draft field changes whose validation does not require the city catalog."""

    title: str | ListingUnset
    description: str | None | ListingUnset
    rental_terms: str | None | ListingUnset
    category: ListingCategory | None | ListingUnset
    price: RentalPrice | None | ListingUnset
    contact_preferences: ListingContactPreferences | ListingUnset
    photos: Collection[str] | ListingUnset


@dataclass(frozen=True, slots=True)
class ListingDraft:
    listing_id: ListingId
    owner_user_id: UserId
    title: str
    created_at: datetime
    updated_at: datetime
    description: str | None = None
    rental_terms: str | None = None
    category: ListingCategory | None = None
    price: RentalPrice | None = None
    location: ListingLocation | None = None
    contact_preferences: ListingContactPreferences = field(
        default_factory=ListingContactPreferences
    )
    photos: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.listing_id, ListingId):
            raise ListingValidationError("A validated listing ID is required")
        if not isinstance(self.owner_user_id, UserId):
            raise ListingValidationError("A validated listing owner ID is required")
        _require_utc(self.created_at)
        _require_update_time(self.updated_at, self.created_at)
        if self.category is not None and not isinstance(self.category, ListingCategory):
            raise ListingValidationError("A supported listing category is required")
        if self.price is not None and not isinstance(self.price, RentalPrice):
            raise ListingValidationError("A validated rental price is required")
        if self.location is not None and not isinstance(self.location, ListingLocation):
            raise ListingValidationError("A validated listing location is required")
        if not isinstance(self.contact_preferences, ListingContactPreferences):
            raise ListingValidationError("Validated contact preferences are required")
        object.__setattr__(self, "title", normalize_title(self.title))
        if self.description is not None:
            object.__setattr__(
                self, "description", normalize_description(self.description)
            )
        if self.rental_terms is not None:
            object.__setattr__(
                self, "rental_terms", normalize_rental_terms(self.rental_terms)
            )
        object.__setattr__(self, "photos", normalize_photos(self.photos))

    @property
    def is_public(self) -> bool:
        return False

    def missing_submission_fields(self) -> tuple[str, ...]:
        return tuple(name for name in _SUBMISSION_FIELDS if getattr(self, name) is None)

    @property
    def is_ready_for_submission(self) -> bool:
        return not self.missing_submission_fields()

    def with_updates(
        self,
        *,
        updated_at: datetime,
        title: str | ListingUnset = LISTING_UNSET,
        description: str | None | ListingUnset = LISTING_UNSET,
        rental_terms: str | None | ListingUnset = LISTING_UNSET,
        category: ListingCategory | None | ListingUnset = LISTING_UNSET,
        price: RentalPrice | None | ListingUnset = LISTING_UNSET,
        location: ListingLocation | None | ListingUnset = LISTING_UNSET,
        contact_preferences: ListingContactPreferences | ListingUnset = LISTING_UNSET,
        photos: Collection[str] | ListingUnset = LISTING_UNSET,
    ) -> ListingDraft:
        _require_update_time(updated_at, self.updated_at)
        changes = ListingDraftContentUpdates(
            title=title,
            description=description,
            rental_terms=rental_terms,
            category=category,
            price=price,
            contact_preferences=contact_preferences,
            photos=photos,
        )
        supplied = {
            name: value for name, value in changes.items() if value is not LISTING_UNSET
        }
        selected = self.location if location is LISTING_UNSET else location
        return replace(self, updated_at=updated_at, location=selected, **supplied)
