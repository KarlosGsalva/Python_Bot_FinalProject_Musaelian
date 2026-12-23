"""Current public details for direct opens and historical listing links."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from marketplace.discovery.domain.location import CityCatalogEntry
from marketplace.identity.application.authorization import (
    require_current_actor,
    validate_authorization_request,
)
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    IdentityLookup,
    UnregisteredUserError,
)
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.values import TrustedTelegramIdentity, UserId
from marketplace.listings.domain.money import RentalPrice
from marketplace.listings.domain.submission import (
    ModerationListing,
    SubmittedListingContent,
)
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingContactMode,
    ListingId,
    ListingValidationError,
)


class DetailUnavailableError(RuntimeError):
    """The operation could not establish a trustworthy current result."""


class DetailLimits(Protocol):
    """Apply the actor's preventive policy before any protected reads."""

    async def allow_detail(self, actor: TrustedTelegramIdentity) -> bool: ...


class DetailAccess(Protocol):
    """Check current actor permission independently of listing existence."""

    async def may_view_detail(self, user_id: UserId, listing_id: ListingId) -> bool: ...


@dataclass(frozen=True, slots=True, repr=False)
class ListingDetail:
    """Photo positions follow the listing's zero-based order.

    Contact mode describes the listing preference only. Actual disclosure
    requires a separate authorized operation.
    """

    listing_id: ListingId
    title: str
    description: str
    rental_terms: str
    category: ListingCategory
    price: RentalPrice
    city_label: str
    photo_positions: tuple[int, ...]
    contact_mode: ListingContactMode
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True, repr=False)
class DetailSnapshot:
    listing: ModerationListing
    city: CityCatalogEntry | None
    duplicate_city_name: bool

    def public_detail(self, requested: ListingId) -> ListingDetail | None:
        if (
            not isinstance(self.listing, ModerationListing)
            or self.listing.listing_id != requested
        ):
            raise ValueError("Unexpected listing")
        if not self.listing.is_public_eligible:
            return None

        draft = self.listing.draft
        content = SubmittedListingContent.from_draft(draft)
        if (
            not isinstance(self.city, CityCatalogEntry)
            or self.city.city_id != content.location.city_id
            or type(self.duplicate_city_name) is not bool
        ):
            raise ValueError("Inconsistent catalog data")
        return ListingDetail(
            listing_id=requested,
            title=content.title,
            description=content.description,
            rental_terms=content.rental_terms,
            category=content.category,
            price=content.price,
            city_label=self.city.disambiguated_label(
                duplicate_name=self.duplicate_city_name
            ),
            photo_positions=tuple(range(len(content.photos))),
            contact_mode=content.contact_preferences.mode,
            created_at=draft.created_at,
            updated_at=draft.updated_at,
        )


class ListingDetailQuery(Protocol):
    """Read current content, eligibility and catalog data in one consistent snapshot.

    Resolve duplicate names across the catalog, including historical references.
    Return None for a missing listing. Never substitute a previous approval.
    """

    async def fetch(self, listing_id: ListingId) -> DetailSnapshot | None: ...


class PublicListingDetail:
    def __init__(
        self,
        *,
        identities: IdentityLookup,
        access: DetailAccess,
        listings: ListingDetailQuery,
        limits: DetailLimits,
        required_versions: RequiredLegalVersions,
    ) -> None:
        self._identities = identities
        self._access = access
        self._listings = listings
        self._limits = limits
        self._versions = required_versions

    async def execute(
        self,
        *,
        actor: TrustedTelegramIdentity,
        listing_id: ListingId,
        claimed_telegram_user_id: int | None = None,
    ) -> ListingDetail | None:
        """Return the same absence for missing and nonpublic listings."""
        validate_authorization_request(actor, self._versions, claimed_telegram_user_id)
        if not isinstance(listing_id, ListingId):
            raise ListingValidationError("A validated listing ID is required")
        try:
            if await self._limits.allow_detail(actor) is not True:
                raise AuthorizationDeniedError("Detail request denied")
            user = await require_current_actor(self._identities, actor, self._versions)
            if await self._access.may_view_detail(user.user_id, listing_id) is not True:
                raise AuthorizationDeniedError("Detail access denied")
            snapshot = await self._listings.fetch(listing_id)
            if snapshot is None:
                return None
            if not isinstance(snapshot, DetailSnapshot):
                raise ValueError("Unexpected detail result")
            return snapshot.public_detail(listing_id)
        except UnregisteredUserError:
            raise UnregisteredUserError("Registration required") from None
        except AuthorizationDeniedError:
            raise AuthorizationDeniedError("Detail access denied") from None
        except Exception:
            # Port errors can contain private listing or identity data.
            raise DetailUnavailableError("Listing detail unavailable") from None
