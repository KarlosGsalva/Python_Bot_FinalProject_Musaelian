"""Saved-search application errors, sanitization, and validated read model."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from types import TracebackType
from typing import NoReturn, Protocol

from marketplace.discovery.application.catalog import CityCatalogPort
from marketplace.discovery.application.saved_search_validation import (
    require_declared_enum,
    validate_saved_criteria,
    validate_saved_search_id,
    validate_stored_record,
    validate_trimmed_single_line,
    validate_user_id,
    validate_utc_timestamp,
)
from marketplace.discovery.domain.location import CityCatalogEntry
from marketplace.discovery.domain.saved_search import (
    SavedSearch,
    SavedSearchCriteria,
    SavedSearchId,
    SavedSearchValidationError,
    SavedSearchValidity,
    format_saved_search_summary,
    normalize_saved_search_name,
)
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    IdentityLookup,
)
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.values import UserId


class SavedSearchLegalRecordsRequiredError(AuthorizationDeniedError):
    """Registered actor lacks current required Terms or Privacy Notice records."""


class SavedSearchAccessDeniedError(AuthorizationDeniedError):
    """Actor lacks permission to manage saved searches."""


class SavedSearchNotFoundError(LookupError):
    """Requested saved search is absent, foreign, or logically removed."""


class ConcurrentSavedSearchUpdateError(RuntimeError):
    """A saved-search write conflicted with a concurrent state change."""


class SavedSearchUnavailableError(RuntimeError):
    """The operation could not establish a trustworthy result."""


def raise_sanitized(error: Exception | None = None) -> NoReturn:
    """Raise a sanitized application error with no chained cause or context."""
    out = (
        SavedSearchUnavailableError("Saved search operation unavailable")
        if error is None
        else error
    )
    try:
        raise out from None
    except Exception as caught:
        caught.__context__ = None
        raise


def _validate_view_city_and_validity(
    criteria: SavedSearchCriteria, validity: object, city_label: object
) -> None:
    checked = require_declared_enum(
        validity, SavedSearchValidity, "Exact SavedSearchValidity is required"
    )
    if criteria.city_id is None:
        if city_label is not None or checked is not SavedSearchValidity.VALID:
            raise SavedSearchValidationError(
                "Non-city saved search must be valid without a city label"
            )
        return
    if city_label is None:
        if checked is SavedSearchValidity.VALID:
            raise SavedSearchValidationError(
                "Valid city saved search requires a city label"
            )
        return
    validate_trimmed_single_line(city_label, "City label")


@dataclass(frozen=True, slots=True, repr=False)
class SavedSearchView:
    """Privacy-safe validated read model for an owner's non-coordinate search."""

    saved_search_id: SavedSearchId
    owner_user_id: UserId
    criteria: SavedSearchCriteria
    name: str | None
    display_title: str
    alerts_enabled: bool
    validity: SavedSearchValidity
    city_label: str | None
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        if type(self) is not SavedSearchView:
            raise SavedSearchValidationError("Exact SavedSearchView type is required")
        validate_saved_search_id(self.saved_search_id)
        validate_user_id(self.owner_user_id)
        criteria = validate_saved_criteria(self.criteria)
        if self.name is not None:
            if (
                type(self.name) is not str
                or normalize_saved_search_name(self.name) != self.name
            ):
                raise SavedSearchValidationError("Saved search view name is invalid")
        validate_trimmed_single_line(self.display_title, "Display title")
        if type(self.alerts_enabled) is not bool:
            raise SavedSearchValidationError("Alerts flag must be a bool")
        _validate_view_city_and_validity(criteria, self.validity, self.city_label)
        created = validate_utc_timestamp(self.created_at, "Created timestamp")
        updated = validate_utc_timestamp(self.updated_at, "Updated timestamp")
        if updated < created:
            raise SavedSearchValidationError(
                "Updated timestamp cannot precede created timestamp"
            )
        object.__setattr__(self, "created_at", created)
        object.__setattr__(self, "updated_at", updated)

    @classmethod
    def from_saved_search(
        cls,
        record: SavedSearch,
        *,
        validity: SavedSearchValidity,
        city_label: str | None = None,
    ) -> SavedSearchView:
        """Convert an active SavedSearch and resolved city state into a view."""
        if cls is not SavedSearchView:
            raise SavedSearchValidationError("Exact SavedSearchView type is required")
        valid_record = validate_stored_record(record)
        if valid_record.is_removed:
            raise SavedSearchValidationError("Removed saved search cannot be viewed")
        _validate_view_city_and_validity(valid_record.criteria, validity, city_label)
        city_unavailable = validity is SavedSearchValidity.INVALIDATED_CITY_UNAVAILABLE
        title = (
            valid_record.name
            if valid_record.name is not None
            else format_saved_search_summary(
                valid_record.criteria,
                city_label=city_label,
                city_unavailable=city_unavailable,
            )
        )
        return cls(
            saved_search_id=valid_record.saved_search_id,
            owner_user_id=valid_record.owner_user_id,
            criteria=valid_record.criteria,
            name=valid_record.name,
            display_title=title,
            alerts_enabled=valid_record.alerts_enabled,
            validity=validity,
            city_label=city_label,
            created_at=valid_record.created_at,
            updated_at=valid_record.updated_at,
        )


class SavedSearchAccessPolicy(Protocol):
    """Check current saved-search creation permission for a registered user."""

    async def can_create_saved_search(self, user_id: UserId) -> bool: ...

    async def can_read_saved_searches(self, user_id: UserId) -> bool: ...


class SavedSearchCityNames(Protocol):
    """Enumerate all exact current-name matches, including retired and merged cities."""

    async def list_by_exact_name(
        self, name_ru: str
    ) -> tuple[CityCatalogEntry, ...]: ...


class SavedSearchRepository(Protocol):
    """Access owner saved searches within the active unit of work."""

    async def list_active_by_owner(
        self, owner_user_id: UserId
    ) -> tuple[SavedSearch, ...]: ...

    async def get_by_id(self, saved_search_id: SavedSearchId) -> SavedSearch | None: ...

    async def add(self, saved_search: SavedSearch) -> None: ...


class SavedSearchUnitOfWork(Protocol):
    """Coordinate authoritative authorization, catalog, and saved-search writes."""

    @property
    def identity_lookup(self) -> IdentityLookup: ...

    @property
    def access_policy(self) -> SavedSearchAccessPolicy: ...

    @property
    def city_catalog(self) -> CityCatalogPort: ...

    @property
    def required_legal_versions(self) -> RequiredLegalVersions: ...

    @property
    def city_names(self) -> SavedSearchCityNames: ...

    @property
    def saved_searches(self) -> SavedSearchRepository: ...

    async def __aenter__(self) -> SavedSearchUnitOfWork: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Roll back uncommitted work and propagate any exception."""
        ...

    async def commit(self) -> None:
        """Commit staged writes atomically after authoritative rechecks.

        Verifies matching actor-owner binding, current legal eligibility,
        affirmative feature access, active city validity, and owner invariants
        against current committed state before publishing.
        """
        ...

    async def rollback(self) -> None: ...


type SavedSearchUnitOfWorkFactory = Callable[[], SavedSearchUnitOfWork]


class SavedSearchRemovalAccessPolicy(Protocol):
    """Observe the independent current permission to remove saved searches."""

    async def can_remove_saved_searches(self, user_id: UserId) -> bool: ...


class SavedSearchRemovalLookup(Protocol):
    """Observe the requested saved search without mutation."""

    async def get_by_id(self, saved_search_id: SavedSearchId) -> SavedSearch | None: ...


class SavedSearchRemovalStageAck(Enum):
    """Identity token for one accepted private replacement, not a commit."""

    STAGED = "STAGED"


class SavedSearchRemovalCommitAck(Enum):
    """Distinct acknowledgment value for a confirmed removal commit."""

    COMMITTED = "COMMITTED"


class SavedSearchRemovalSession(Protocol):
    """Observe removal eligibility and requested target without mutation."""

    @property
    def required_legal_versions(self) -> RequiredLegalVersions: ...

    @property
    def identity_lookup(self) -> IdentityLookup: ...

    @property
    def removal_access_policy(self) -> SavedSearchRemovalAccessPolicy: ...

    @property
    def saved_searches(self) -> SavedSearchRemovalLookup: ...

    async def stage_removal(
        self, expected: SavedSearch, replacement: SavedSearch
    ) -> SavedSearchRemovalStageAck: ...

    async def commit(self) -> SavedSearchRemovalCommitAck:
        """Request the transaction's guarded commit."""


class SavedSearchRemovalManager(Protocol):
    """Acquire and close a removal-specific session."""

    async def __aenter__(self) -> SavedSearchRemovalSession: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...


type SavedSearchRemovalFactory = Callable[[], SavedSearchRemovalManager]
