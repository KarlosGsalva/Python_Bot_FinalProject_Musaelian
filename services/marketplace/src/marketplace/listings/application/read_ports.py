"""Read-only listing projections and their application ports."""

from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from marketplace.discovery.domain.location import CityId
from marketplace.identity.application.ports import IdentityLookup as IdentityLookup
from marketplace.identity.domain.permissions import AdministrativeAccess
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain import eligibility, values
from marketplace.listings.domain.money import RentalPrice
from marketplace.listings.domain.submission import ModerationListing
from marketplace.listings.domain.values import ListingId, ListingValidationError

OWNER_LISTINGS_DEFAULT_LIMIT = 20
OWNER_LISTINGS_MAX_LIMIT = 50
OWNER_LISTINGS_MAX_OFFSET = 2**63 - 1


def validate_owner_listing_page(limit: int, offset: int) -> None:
    if type(limit) is not int or not 1 <= limit <= OWNER_LISTINGS_MAX_LIMIT:
        raise ListingValidationError("Invalid owner listings limit")
    if type(offset) is not int or not 0 <= offset <= OWNER_LISTINGS_MAX_OFFSET:
        raise ListingValidationError("Invalid owner listings offset")


@dataclass(frozen=True, slots=True, kw_only=True)
class AdminListingState(eligibility.ListingAvailabilityState):
    owner_user_id: UserId
    active_submission_id: values.SubmissionId | None
    updated_at: datetime

    def __post_init__(self) -> None:
        super().__post_init__()
        values.require_listing_utc(self.updated_at)
        if not isinstance(self.owner_user_id, UserId):
            raise ListingValidationError("A validated listing owner is required")
        if self.is_active and self.status is not eligibility.ListingStatus.APPROVED:
            raise ListingValidationError("Only approved listings can be active")
        if self.status is eligibility.ListingStatus.PENDING_MODERATION:
            if not isinstance(self.active_submission_id, values.SubmissionId):
                raise ListingValidationError("Pending listing requires a submission ID")
        elif self.active_submission_id is not None:
            raise ListingValidationError("Only pending listings have a submission ID")

    @property
    def is_public_eligible(self) -> bool:
        return eligibility.is_publicly_eligible(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class OwnerListingSummary(AdminListingState):
    title: str
    is_ready_for_submission: bool
    category: values.ListingCategory | None
    price: RentalPrice | None
    city_id: CityId | None
    created_at: datetime

    def __post_init__(self) -> None:
        super().__post_init__()
        object.__setattr__(self, "title", values.normalize_title(self.title))
        values.require_listing_utc(self.created_at)
        if self.updated_at < self.created_at:
            raise ListingValidationError("Listing update precedes creation")
        if type(self.is_ready_for_submission) is not bool:
            raise ListingValidationError("Submission readiness must be boolean")
        if self.category is not None and not isinstance(
            self.category, values.ListingCategory
        ):
            raise ListingValidationError("A supported listing category is required")
        if self.price is not None and not isinstance(self.price, RentalPrice):
            raise ListingValidationError("A validated rental price is required")
        if self.city_id is not None and not isinstance(self.city_id, CityId):
            raise ListingValidationError("A validated city ID is required")


@dataclass(frozen=True, slots=True)
class OwnerListingPage:
    listings: tuple[OwnerListingSummary, ...]
    has_more: bool
    limit: int
    offset: int

    def __post_init__(self) -> None:
        validate_owner_listing_page(self.limit, self.offset)
        if type(self.listings) is not tuple or not all(
            isinstance(listing, OwnerListingSummary) for listing in self.listings
        ):
            raise ListingValidationError("Invalid listing page")
        if type(self.has_more) is not bool:
            raise ListingValidationError("Pagination continuation must be boolean")
        count = len(self.listings)
        if count > self.limit or (self.has_more and count != self.limit):
            raise ListingValidationError("Listing page size disagrees with pagination")


class AdministrativeAccessLookup(Protocol):
    async def get_by_user_id(
        self, user_id: UserId, /
    ) -> AdministrativeAccess | None: ...


class ListingReadRepository(Protocol):
    async def list_owner_listings(
        self,
        owner_user_id: UserId,
        *,
        status: eligibility.ListingStatus | None,
        limit: int,
        offset: int,
    ) -> tuple[OwnerListingSummary, ...]: ...

    async def get_owner_listing(
        self, owner_user_id: UserId, listing_id: ListingId
    ) -> ModerationListing | None: ...

    async def get_admin_listing_state(
        self, listing_id: ListingId
    ) -> AdminListingState | None: ...


class ListingReadUnitOfWork(
    AbstractAsyncContextManager["ListingReadUnitOfWork", None], Protocol
):
    @property
    def identities(self) -> IdentityLookup: ...
    @property
    def administrative_access(self) -> AdministrativeAccessLookup: ...
    @property
    def reads(self) -> ListingReadRepository: ...
