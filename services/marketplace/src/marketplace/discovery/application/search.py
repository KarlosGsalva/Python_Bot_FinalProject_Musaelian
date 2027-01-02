"""Interactive Marketplace discovery. Worker matching uses the domain directly."""

from asyncio import CancelledError
from dataclasses import dataclass
from typing import NoReturn, Protocol, runtime_checkable

from marketplace.discovery.application.catalog import CityCatalogService
from marketplace.discovery.application.saved_search_boundary_checks import (
    validate_access_decision,
    validate_trusted_actor,
)
from marketplace.discovery.application.saved_search_ports import (
    SavedSearchAccessDeniedError,
    SavedSearchUnitOfWork,
    SavedSearchUnitOfWorkFactory,
)
from marketplace.discovery.application.saved_search_ports import (
    raise_sanitized as raise_saved_search_error,
)
from marketplace.discovery.application.saved_search_read_catalog import (
    resolve_read_cities,
)
from marketplace.discovery.application.saved_search_reads import (
    _authorize,
    _owned_record,
    _raise_clean_cancellation,
    _snapshot,
)
from marketplace.discovery.application.saved_search_validation import (
    validate_saved_search_id,
)
from marketplace.discovery.domain.criteria import SearchCriteria
from marketplace.discovery.domain.location import InactiveCityError, UnknownCityError
from marketplace.discovery.domain.results import (
    SearchPage,
    SearchRequest,
    SearchRow,
    SearchSort,
)
from marketplace.discovery.domain.saved_search import (
    SavedSearch,
    SavedSearchId,
    SavedSearchValidationError,
    SavedSearchValidity,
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
from marketplace.identity.application.rate_limits import (
    PreventiveRateLimitService,
    RateLimitBackendError,
    RateLimiterUnavailableError,
    RateLimitExceededError,
    RateLimitStore,
)
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.rate_limits import (
    IDENTITY_RATE_LIMIT_RULES,
    RateLimitAction,
    RateLimitDecision,
    RateLimitFailureMode,
    RateLimitRule,
)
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


def _valid_reuse_rule(rule: object) -> bool:
    """Only recognize explicitly supported saved-search quota configuration."""
    return (
        type(rule) is RateLimitRule
        and getattr(rule, "action", None) is RateLimitAction.LISTING_SEARCH
        and type(getattr(rule, "max_requests", None)) is int
        and rule.max_requests == 30
        and type(getattr(rule, "window_seconds", None)) is int
        and rule.window_seconds == 60
        and getattr(rule, "failure_mode", None) is RateLimitFailureMode.FAIL_CLOSED
    )


def _valid_reuse_decision(decision: object) -> bool:
    """Recognize only canonical allowed or denied fixed-window decisions."""
    if type(decision) is not RateLimitDecision:
        return False
    if getattr(decision, "bypassed_due_to_backend_failure", None) is not False:
        return False
    limit = getattr(decision, "limit", None)
    remaining = getattr(decision, "remaining", None)
    retry = getattr(decision, "retry_after_seconds", None)
    if type(limit) is not int or limit != 30:
        return False
    if type(remaining) is not int or type(retry) is not int:
        return False
    allowed = getattr(decision, "allowed", None)
    if allowed is True:
        return 0 <= remaining < 30 and retry == 0
    return allowed is False and remaining == 0 and 1 <= retry <= 60


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class _ReuseRequest:
    """Bind the actor and requested saved search before any admission operation."""

    actor: TrustedTelegramIdentity
    saved_search_id: SavedSearchId

    def __post_init__(self) -> None:
        try:
            validate_trusted_actor(self.actor)
            validate_saved_search_id(self.saved_search_id)
        except Exception:
            raise_saved_search_error(
                SavedSearchValidationError("Invalid saved search request")
            )


class _ReuseRateStore:
    """Validate metadata before the preventive service interprets its decision."""

    def __init__(self, store: RateLimitStore) -> None:
        self._store = store
        self.denial: RateLimitDecision | None = None
        self.outage = False

    async def consume(
        self, *, key: str, max_requests: int, window_seconds: int
    ) -> RateLimitDecision:
        try:
            decision = await self._store.consume(
                key=key, max_requests=max_requests, window_seconds=window_seconds
            )
        except RateLimitBackendError:
            self.outage = True
            raise_saved_search_error(
                RateLimitBackendError("Rate limit backend unavailable")
            )
        except CancelledError:
            raise
        except Exception:
            raise_saved_search_error()
        if not _valid_reuse_decision(decision):
            raise_saved_search_error()
        if decision.allowed is False:
            self.denial = decision
        return decision


async def _require_policy(
    uow: SavedSearchUnitOfWork, method: str, owner: UserId, message: str
) -> None:
    try:
        check = getattr(uow.access_policy, method)
        if not callable(check):
            raise_saved_search_error()
        allowed = validate_access_decision(await check(owner))
    except Exception:
        raise_saved_search_error()
    if not allowed:
        raise_saved_search_error(SavedSearchAccessDeniedError(message))


_VALIDITY_CHECK = "criteria_current_for_reuse"


async def _require_current_criteria(
    uow: SavedSearchUnitOfWork, record: SavedSearch
) -> None:
    try:
        check = getattr(uow, _VALIDITY_CHECK)
        if not callable(check):
            raise_saved_search_error()
        current: object = await check(record)
    except Exception:
        raise_saved_search_error()
    if type(current) is not bool:
        raise_saved_search_error()
    if not current:
        raise_saved_search_error(
            SavedSearchValidationError("Saved search criteria require correction")
        )


async def _resolve_reuse_validity(
    uow: SavedSearchUnitOfWork, record: SavedSearch
) -> SavedSearchValidity:
    city_id = record.criteria.city_id
    if city_id is None:
        return SavedSearchValidity.VALID
    projections = await resolve_read_cities(uow, {city_id})
    projection = projections.get(city_id)
    if projection is None:
        raise_saved_search_error()
    validity, _ = projection
    if validity is SavedSearchValidity.INVALIDATED_CITY_UNAVAILABLE:
        raise_saved_search_error(InactiveCityError("City is unavailable for selection"))
    if validity is not SavedSearchValidity.VALID:
        raise_saved_search_error()
    return validity


def _extract_reuse_criteria(
    record: SavedSearch, *, owner: UserId, validity: SavedSearchValidity
) -> SearchCriteria:
    try:
        criteria = record.criteria_for_reuse(
            owner_user_id=owner,
            validity=validity,
            operation_authorized=True,
        )
        if type(criteria) is not SearchCriteria or criteria.radius is not None:
            raise_saved_search_error()
    except Exception:
        raise_saved_search_error()
    return criteria


@runtime_checkable
class _SnapshotListingQuery(Protocol):
    """Typed entered-snapshot capability providing the listing query port."""

    @property
    def listings(self) -> ListingSearchQuery: ...


def _build_reuse_request(criteria: SearchCriteria) -> SearchRequest:
    try:
        return SearchRequest(criteria, SearchSort.NEWEST, limit=5, offset=0)
    except Exception:
        raise_saved_search_error()


async def _fetch_reuse_rows(
    uow: SavedSearchUnitOfWork, request: SearchRequest
) -> tuple[SearchRow, ...]:
    try:
        if not isinstance(uow, _SnapshotListingQuery):
            raise_saved_search_error()
        listings: ListingSearchQuery = uow.listings
        fetch = listings.fetch
        if not callable(fetch):
            raise_saved_search_error()
    except Exception:
        raise_saved_search_error()
    try:
        rows = await fetch(request)
    except UnknownCityError:
        if request.criteria.city_id is None:
            raise_saved_search_error()
        raise_saved_search_error(UnknownCityError("City is missing from the catalog"))
    except InactiveCityError:
        if request.criteria.city_id is None:
            raise_saved_search_error()
        raise_saved_search_error(InactiveCityError("City is unavailable for selection"))
    except Exception:
        raise_saved_search_error()
    if type(rows) is not tuple:
        raise_saved_search_error()
    return rows


def _validate_reuse_page(
    request: SearchRequest, rows: tuple[SearchRow, ...]
) -> SearchPage:
    try:
        page = request.page(rows)
    except InactiveCityError:
        if request.criteria.city_id is None:
            raise_saved_search_error()
        raise_saved_search_error(InactiveCityError("City is unavailable for selection"))
    except Exception:
        raise_saved_search_error()
    if type(page) is not SearchPage:
        raise_saved_search_error()
    return page


class SavedSearchReuse:
    """Prepare a validated owned saved-search reuse operation."""

    def __init__(
        self, uow_factory: SavedSearchUnitOfWorkFactory, *, limits: RateLimitStore
    ) -> None:
        self._factory = uow_factory
        self._store = limits

    async def execute(
        self,
        *,
        actor: TrustedTelegramIdentity,
        saved_search_id: SavedSearchId,
    ) -> SearchPage:
        request = await self._prepare(actor=actor, saved_search_id=saved_search_id)
        async with _snapshot(self._factory) as uow:
            owner = await _authorize(uow, request.actor)
            await _require_policy(uow, "may_search", owner, "Search access is denied")
            await _require_policy(
                uow,
                "can_reuse_saved_searches",
                owner,
                "Saved search reuse is denied",
            )
            record = await _owned_record(uow, owner, request.saved_search_id)
            await _require_current_criteria(uow, record)
            validity = await _resolve_reuse_validity(uow, record)
            criteria = _extract_reuse_criteria(record, owner=owner, validity=validity)
            search_request = _build_reuse_request(criteria)
            rows = await _fetch_reuse_rows(uow, search_request)
            _page = _validate_reuse_page(search_request, rows)
        return _page

    async def _prepare(
        self, *, actor: TrustedTelegramIdentity, saved_search_id: SavedSearchId
    ) -> _ReuseRequest:
        request = _ReuseRequest(actor=actor, saved_search_id=saved_search_id)
        await self._admit(request.actor)
        return request

    async def _admit(self, actor: TrustedTelegramIdentity) -> None:
        store = _ReuseRateStore(self._store)
        try:
            if not _valid_reuse_rule(
                IDENTITY_RATE_LIMIT_RULES.get(RateLimitAction.LISTING_SEARCH)
            ):
                raise_saved_search_error()
            limits = PreventiveRateLimitService(store, rules=IDENTITY_RATE_LIMIT_RULES)
            decision = await limits.enforce(
                actor=actor, action=RateLimitAction.LISTING_SEARCH
            )
            if not _valid_reuse_decision(decision) or decision.allowed is not True:
                raise_saved_search_error()
        except CancelledError as error:
            _raise_clean_cancellation(error)
        except RateLimitExceededError as error:
            denial = store.denial
            if (
                denial is None
                or type(error) is not RateLimitExceededError
                or getattr(error, "action", None) is not RateLimitAction.LISTING_SEARCH
                or type(getattr(error, "limit", None)) is not int
                or error.limit != 30
                or type(getattr(error, "retry_after_seconds", None)) is not int
                or error.retry_after_seconds != denial.retry_after_seconds
            ):
                raise_saved_search_error()
            raise_saved_search_error(
                RateLimitExceededError(
                    RateLimitAction.LISTING_SEARCH,
                    retry_after_seconds=denial.retry_after_seconds,
                    limit=30,
                )
            )
        except RateLimiterUnavailableError as error:
            if (
                not store.outage
                or type(error) is not RateLimiterUnavailableError
                or getattr(error, "action", None) is not RateLimitAction.LISTING_SEARCH
            ):
                raise_saved_search_error()
            raise_saved_search_error(
                RateLimiterUnavailableError(RateLimitAction.LISTING_SEARCH)
            )
        except Exception:
            raise_saved_search_error()
