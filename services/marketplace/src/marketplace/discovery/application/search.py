"""Interactive Marketplace discovery. Worker matching uses the domain directly."""

from typing import NoReturn, Protocol

from marketplace.discovery.application.catalog import CityCatalogService
from marketplace.discovery.domain.criteria import SearchCriteria
from marketplace.discovery.domain.location import InactiveCityError, UnknownCityError
from marketplace.discovery.domain.results import (
    SearchPage,
    SearchRequest,
    SearchRow,
    SearchSort,
)
from marketplace.identity.application.authorization import (
    require_current_actor,
    validate_authorization_request,
)
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    IdentityLookup,
    UnregisteredUserError,
)
from marketplace.identity.application.rate_limits import PreventiveRateLimitService
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.rate_limits import RateLimitAction
from marketplace.identity.domain.values import TrustedTelegramIdentity, UserId


class SearchAccess(Protocol):
    """Check current search permission using the authoritative registered user."""

    async def may_search(self, user_id: UserId) -> bool: ...


class SearchLegalRecordsRequiredError(AuthorizationDeniedError):
    """Registered actor lacks current required Terms or Privacy Notice records."""


class SearchUnavailableError(RuntimeError):
    """The search could not produce a trustworthy current page."""


def raise_sanitized(error: Exception | None = None) -> NoReturn:
    out = SearchUnavailableError("Search unavailable") if error is None else error
    try:
        raise out from None
    except Exception as caught:
        caught.__context__ = None
        raise


class ListingSearchQuery(Protocol):
    """Read unique current matches in one consistent, authoritative query.

    Revalidate any selected city in this read, even for an empty page.
    Raise UnknownCityError or InactiveCityError for an invalid selection.
    Apply eligibility and all filters before ranking. From request.offset,
    return at most request.fetch_limit rows including the lookahead. Include
    the same measurement used for radius filtering only on radius searches.
    Resolve city disambiguation across the catalog, independently of the page.
    """

    async def fetch(self, request: SearchRequest) -> tuple[SearchRow, ...]: ...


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
        sort: SearchSort = SearchSort.NEWEST,
        limit: int = 5,
        offset: int = 0,
        claimed_telegram_user_id: int | None = None,
    ) -> SearchPage:
        """Reauthorize each page independently, even when the offset is unchanged."""
        validate_authorization_request(actor, self._versions, claimed_telegram_user_id)
        request = SearchRequest(criteria, sort, limit, offset)
        action = (
            RateLimitAction.LISTING_RADIUS_SEARCH
            if criteria.radius is not None
            else RateLimitAction.LISTING_SEARCH
        )
        await self._limits.enforce(actor=actor, action=action)
        try:
            try:
                user = await require_current_actor(
                    self._identities, actor, self._versions
                )
            except AuthorizationDeniedError:
                msg = "Current legal records are required"
                raise_sanitized(SearchLegalRecordsRequiredError(msg))
            if await self._access.may_search(user.user_id) is not True:
                raise AuthorizationDeniedError("Search access denied")
            await self._catalog.resolve_city_filter(criteria.city_id)
            rows = await self._listings.fetch(request)
            return request.page(rows)
        except AuthorizationDeniedError, UnregisteredUserError:
            raise
        except UnknownCityError:
            raise_sanitized(UnknownCityError("City is missing from the catalog"))
        except InactiveCityError:
            raise_sanitized(InactiveCityError("City is unavailable for selection"))
        except Exception:
            # Query failures may contain private coordinates or search text.
            raise_sanitized()
