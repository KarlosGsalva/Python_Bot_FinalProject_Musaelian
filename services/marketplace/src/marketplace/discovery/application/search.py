"""Interactive Marketplace discovery. Worker matching uses the domain directly."""

from typing import Protocol

from marketplace.discovery.application.catalog import CityCatalogService
from marketplace.discovery.domain.criteria import (
    SearchCriteria,
    SearchCriteriaValidationError,
)
from marketplace.discovery.domain.matching import SearchCandidate, matches_listing
from marketplace.identity.application.authorization import (
    require_current_actor,
    validate_authorization_request,
)
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    IdentityLookup,
)
from marketplace.identity.application.rate_limits import PreventiveRateLimitService
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.rate_limits import RateLimitAction
from marketplace.identity.domain.values import TrustedTelegramIdentity, UserId
from marketplace.listings.domain.values import ListingId


class SearchAccess(Protocol):
    """Check current search permission using the authoritative registered user."""

    async def may_search(self, user_id: UserId) -> bool: ...


class ListingSearchQuery(Protocol):
    """Read one current snapshot per candidate, omitting deleted listings.

    Include every possible match. Availability, restrictions and content must
    describe the same revision. Never substitute a previous approved version.
    """

    async def candidates(
        self, criteria: SearchCriteria
    ) -> tuple[SearchCandidate, ...]: ...


class PublicSearch:
    def __init__(
        self,
        *,
        identities: IdentityLookup,
        access: SearchAccess,
        listings: ListingSearchQuery,
        catalog: CityCatalogService,
        limits: PreventiveRateLimitService,
        required_versions: RequiredLegalVersions,
    ) -> None:
        self._identities = identities
        self._access = access
        self._listings = listings
        self._catalog = catalog
        self._limits = limits
        self._versions = required_versions

    async def execute(
        self,
        *,
        actor: TrustedTelegramIdentity,
        criteria: SearchCriteria,
        claimed_telegram_user_id: int | None = None,
    ) -> tuple[ListingId, ...]:
        """Return internal match IDs only, without exposing candidate data."""
        validate_authorization_request(actor, self._versions, claimed_telegram_user_id)
        if not isinstance(criteria, SearchCriteria):
            raise SearchCriteriaValidationError(
                "Validated search criteria are required"
            )
        action = (
            RateLimitAction.LISTING_RADIUS_SEARCH
            if criteria.radius is not None
            else RateLimitAction.LISTING_SEARCH
        )
        await self._limits.enforce(actor=actor, action=action)
        user = await require_current_actor(self._identities, actor, self._versions)
        if await self._access.may_search(user.user_id) is not True:
            raise AuthorizationDeniedError("Search access denied")
        await self._catalog.resolve_city_filter(criteria.city_id)
        candidates = await self._listings.candidates(criteria)
        return tuple(
            row.availability.listing_id
            for row in candidates
            if matches_listing(criteria, row)
        )
