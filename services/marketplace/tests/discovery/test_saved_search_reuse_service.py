"""Saved-search interactive reuse application contract."""

from asyncio import CancelledError, run
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from types import TracebackType
from typing import NoReturn, cast
from uuid import UUID

import pytest

import marketplace.discovery.application.search as search_module
from marketplace.discovery.application.catalog import CityCatalogService
from marketplace.discovery.application.saved_search_ports import (
    SavedSearchAccessDeniedError,
    SavedSearchAccessPolicy,
    SavedSearchLegalRecordsRequiredError,
    SavedSearchNotFoundError,
    SavedSearchUnavailableError,
    SavedSearchUnitOfWork,
    SavedSearchUnitOfWorkFactory,
)
from marketplace.discovery.application.search import (
    PublicSearch,
    SavedSearchReuse,
    _ReuseRequest,
    _valid_reuse_decision,
    _valid_reuse_rule,
)
from marketplace.discovery.domain.criteria import (
    KeywordFilter,
    PriceFilter,
    SearchCriteria,
)
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
    InactiveCityError,
    ListingLocation,
    UnknownCityError,
)
from marketplace.discovery.domain.matching import SearchCandidate
from marketplace.discovery.domain.results import (
    InvalidSearchResultError,
    SearchPage,
    SearchRequest,
    SearchRow,
    SearchSort,
)
from marketplace.discovery.domain.saved_search import (
    SavedSearch,
    SavedSearchCriteria,
    SavedSearchId,
    SavedSearchValidationError,
    SavedSearchValidity,
)
from marketplace.identity.application.ports import UnregisteredUserError
from marketplace.identity.application.rate_limits import (
    PreventiveRateLimitService,
    RateLimitBackendError,
    RateLimiterUnavailableError,
    RateLimitExceededError,
)
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.rate_limits import (
    IDENTITY_RATE_LIMIT_RULES,
    RateLimitAction,
    RateLimitDecision,
    RateLimitFailureMode,
    RateLimitRule,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.listings.domain.eligibility import (
    ListingAvailabilityState,
    ListingStatus,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.values import ListingCategory, ListingId

_SEARCH_RULE = IDENTITY_RATE_LIMIT_RULES[RateLimitAction.LISTING_SEARCH]


@pytest.mark.parametrize(
    ("decision", "expected"),
    [
        pytest.param(RateLimitDecision(True, 30, 29, 0), True, id="allowed-first"),
        pytest.param(RateLimitDecision(True, 30, 0, 0), True, id="allowed-last"),
        pytest.param(RateLimitDecision(False, 30, 0, 60), True, id="blocked"),
        pytest.param(RateLimitDecision(True, 30, 29, 0, True), False, id="bypass"),
        pytest.param(RateLimitDecision(False, 31, 0, 1), False, id="wrong-limit"),
        pytest.param(RateLimitDecision(True, 30, 30, 0), False, id="remaining"),
        pytest.param(RateLimitDecision(False, 30, 0, 61), False, id="retry"),
        pytest.param(None, False, id="missing"),
    ],
)
def test_reuse_decision_metadata(decision: object, expected: bool) -> None:
    assert _valid_reuse_decision(decision) is expected


@pytest.mark.parametrize(
    ("rule", "expected"),
    [
        pytest.param(_SEARCH_RULE, True, id="canonical"),
        pytest.param(replace(_SEARCH_RULE, max_requests=31), False, id="limit"),
        pytest.param(replace(_SEARCH_RULE, window_seconds=61), False, id="window"),
        pytest.param(
            replace(_SEARCH_RULE, action=RateLimitAction.LISTING_DETAIL),
            False,
            id="action",
        ),
        pytest.param(
            replace(_SEARCH_RULE, failure_mode=RateLimitFailureMode.FAIL_OPEN),
            False,
            id="mode",
        ),
    ],
)
def test_reuse_rule_metadata(rule: RateLimitRule, expected: bool) -> None:
    assert _valid_reuse_rule(rule) is expected


_ACTOR = TrustedTelegramIdentity(TelegramUserId(123))
_SAVED_ID = SavedSearchId(UUID(int=7))


@pytest.mark.parametrize("invalid", ["actor", "id"])
def test_reuse_request_rejects_invalid_input(invalid: str) -> None:
    actor = cast(TrustedTelegramIdentity, None) if invalid == "actor" else _ACTOR
    sid = cast(SavedSearchId, None) if invalid == "id" else _SAVED_ID
    result: _ReuseRequest | None = None
    error: Exception | None = None
    try:
        result = _ReuseRequest(actor=actor, saved_search_id=sid)
    except Exception as observed:
        error = observed
    accepted = result is not None
    assert not accepted, f"Native request construction accepted missing {invalid}"
    assert type(error) is SavedSearchValidationError
    assert error.args == ("Invalid saved search request",)
    assert error.__cause__ is None
    assert error.__context__ is None
    assert getattr(error, "__notes__", []) == []


def test_reuse_request_preserves_valid_inputs() -> None:
    request = _ReuseRequest(actor=_ACTOR, saved_search_id=_SAVED_ID)
    assert request.actor is _ACTOR
    assert request.saved_search_id is _SAVED_ID


_COUNTER = ("marketplace:rl:listing_search:123", 30, 60)


class _RecordingAdmission:
    """Observe quota attempts without supplying a protected snapshot."""

    def __init__(self) -> None:
        self.attempts: list[tuple[str, int, int]] = []
        self.acquisitions = 0

    async def consume(
        self, *, key: str, max_requests: int, window_seconds: int
    ) -> RateLimitDecision:
        self.attempts.append((key, max_requests, window_seconds))
        return RateLimitDecision(True, 30, 29, 0)

    def no_snapshot(self) -> NoReturn:
        self.acquisitions += 1
        assert self.attempts == [_COUNTER]
        raise RuntimeError("Snapshot unavailable")


@pytest.mark.parametrize("invalid", ["actor", "id"])
def test_reuse_prepare_invalid_input_has_no_interactions(invalid: str) -> None:
    recorder = _RecordingAdmission()
    service = SavedSearchReuse(recorder.no_snapshot, limits=recorder)
    actor = cast(TrustedTelegramIdentity, None) if invalid == "actor" else _ACTOR
    sid = cast(SavedSearchId, None) if invalid == "id" else _SAVED_ID
    result: _ReuseRequest | None = None
    error: Exception | None = None
    try:
        result = run(service._prepare(actor=actor, saved_search_id=sid))
    except Exception as observed:
        error = observed
    assert recorder.attempts == []
    assert recorder.acquisitions == 0
    assert result is None
    assert type(error) is SavedSearchValidationError
    assert error.args == ("Invalid saved search request",)
    assert error.__cause__ is None
    assert error.__context__ is None
    assert getattr(error, "__notes__", []) == []


def test_reuse_prepare_consumes_one_canonical_counter() -> None:
    recorder = _RecordingAdmission()
    service = SavedSearchReuse(recorder.no_snapshot, limits=recorder)
    request = run(service._prepare(actor=_ACTOR, saved_search_id=_SAVED_ID))
    assert request.actor is _ACTOR
    assert request.saved_search_id is _SAVED_ID
    assert recorder.acquisitions == 0
    assert recorder.attempts == [_COUNTER]


class _SnapshotProbe:
    def __init__(self) -> None:
        self.acquisitions = 0

    def unavailable(self) -> NoReturn:
        self.acquisitions += 1
        raise RuntimeError("Snapshot unavailable")


def _prepare_reuse(service: SavedSearchReuse) -> _ReuseRequest:
    return run(service._prepare(actor=_ACTOR, saved_search_id=_SAVED_ID))


def _assert_clean(error: BaseException) -> None:
    assert error.__cause__ is None
    assert error.__context__ is None
    assert getattr(error, "__notes__", []) == []


def test_reuse_shared_window_and_reset() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    store_type = run_path(
        str(Path(__file__).parents[1] / "identity" / "fake_rate_limits.py")
    )["InMemoryRateLimitStore"]
    store = store_type(lambda: now)
    ordinary = PreventiveRateLimitService(store)
    probe = _SnapshotProbe()
    reuse = SavedSearchReuse(probe.unavailable, limits=store)
    for _ in range(29):
        run(ordinary.enforce(actor=_ACTOR, action=RateLimitAction.LISTING_SEARCH))
    first = _prepare_reuse(reuse)
    assert first.actor is _ACTOR and first.saved_search_id is _SAVED_ID
    with pytest.raises(Exception) as caught:
        _prepare_reuse(reuse)
    assert store.calls == [_COUNTER] * 31
    assert probe.acquisitions == 0
    now += timedelta(seconds=60)
    next_window = _prepare_reuse(reuse)
    assert next_window.actor is _ACTOR and next_window.saved_search_id is _SAVED_ID
    assert store.calls == [_COUNTER] * 32
    assert probe.acquisitions == 0
    error = caught.value
    assert type(error) is RateLimitExceededError
    assert (error.action, error.limit, error.retry_after_seconds) == (
        RateLimitAction.LISTING_SEARCH,
        30,
        60,
    )
    _assert_clean(error)


class _OutcomeStore:
    def __init__(self, outcome: RateLimitDecision | BaseException) -> None:
        self.outcome = outcome
        self.attempts: list[tuple[str, int, int]] = []

    async def consume(
        self, *, key: str, max_requests: int, window_seconds: int
    ) -> RateLimitDecision:
        self.attempts.append((key, max_requests, window_seconds))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


@pytest.mark.parametrize("kind", ["outage", "malformed", "forged-denial"])
def test_reuse_store_failures_stop_before_snapshot(kind: str) -> None:
    if kind == "outage":
        outcome = RateLimitBackendError("synthetic private diagnostic")
    elif kind == "malformed":
        outcome = RateLimitDecision(True, 31, 29, 0)
    else:
        outcome = RateLimitExceededError(
            RateLimitAction.LISTING_SEARCH, retry_after_seconds=1, limit=30
        )
    store = _OutcomeStore(outcome)
    probe = _SnapshotProbe()
    service = SavedSearchReuse(probe.unavailable, limits=store)
    with pytest.raises(Exception) as caught:
        _prepare_reuse(service)
    assert store.attempts == [_COUNTER]
    assert probe.acquisitions == 0
    error = caught.value
    if kind == "outage":
        assert type(error) is RateLimiterUnavailableError
        assert error.action is RateLimitAction.LISTING_SEARCH
        assert error.args == ("Preventive rate limiter unavailable",)
    else:
        assert type(error) is SavedSearchUnavailableError
        assert error.args == ("Saved search operation unavailable",)
    _assert_clean(error)


def test_reuse_admission_cancellation() -> None:
    cancelled = CancelledError("synthetic private diagnostic")
    cancelled.add_note("synthetic private note")
    store = _OutcomeStore(cancelled)
    probe = _SnapshotProbe()
    service = SavedSearchReuse(probe.unavailable, limits=store)
    with pytest.raises(CancelledError) as caught:
        _prepare_reuse(service)
    assert store.attempts == [_COUNTER]
    assert probe.acquisitions == 0
    assert caught.value is cancelled
    assert not cancelled.args
    _assert_clean(cancelled)


@pytest.mark.parametrize("invalid", ["actor", "id"])
def test_reuse_invalid_input_stops_before_counter(invalid: str) -> None:
    recorder = _RecordingAdmission()
    service = SavedSearchReuse(recorder.no_snapshot, limits=recorder)
    actor = cast(TrustedTelegramIdentity, None) if invalid == "actor" else _ACTOR
    sid = cast(SavedSearchId, None) if invalid == "id" else _SAVED_ID
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=actor, saved_search_id=sid))
    except Exception as observed:
        error = observed
    assert recorder.attempts == []
    assert recorder.acquisitions == 0
    assert result is None
    assert error is not None
    assert type(error) is SavedSearchValidationError
    assert error.args == ("Invalid saved search request",)
    _assert_clean(error)


class _InertSnapshot:
    """Observe lifecycle only; no protected read or write capability."""

    def __init__(self, store: _RecordingAdmission) -> None:
        self.store = store
        self.events: list[str] = []

    def factory(self) -> SavedSearchUnitOfWork:
        assert self.store.attempts == [_COUNTER]
        self.events.append("factory")
        return cast(SavedSearchUnitOfWork, self)

    async def __aenter__(self) -> SavedSearchUnitOfWork:
        self.events.append("enter")
        return cast(SavedSearchUnitOfWork, self)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.events.append("exit")


def test_reuse_acquires_read_snapshot_after_admission() -> None:
    store = _RecordingAdmission()
    probe = _InertSnapshot(store)
    service = SavedSearchReuse(probe.factory, limits=store)
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert store.attempts == [_COUNTER]
    assert probe.events == ["factory", "enter", "exit"]
    assert result is None
    assert error is not None
    assert type(error) is SavedSearchUnavailableError
    assert error.args == ("Saved search operation unavailable",)
    _assert_clean(error)


def test_reuse_acquisition_failure_is_sanitized() -> None:
    store = _RecordingAdmission()
    probe = _SnapshotProbe()
    service = SavedSearchReuse(probe.unavailable, limits=store)
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert store.attempts == [_COUNTER]
    assert probe.acquisitions == 1
    assert result is None
    assert error is not None
    assert type(error) is SavedSearchUnavailableError
    assert error.args == ("Saved search operation unavailable",)
    _assert_clean(error)


_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_OWNER = UserId(UUID(int=8))
_CURRENT_LEGAL = RequiredLegalVersions("terms", "privacy")
_OWNED_USER = RegisteredUser(
    user_id=_OWNER,
    telegram_identity=_ACTOR,
    display_name="Owner",
    terms_acceptance=TermsOfServiceAcceptance("terms", _NOW),
    privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("privacy", _NOW),
)


class _ReadAuthoritySnapshot(_InertSnapshot):
    """Owned synthetic identity and denial-only policy probe, no record content."""

    def __init__(
        self,
        store: _RecordingAdmission,
        user: RegisteredUser | None,
        *,
        read_allowed: bool,
    ) -> None:
        super().__init__(store)
        self.user = user
        self.read_allowed = read_allowed
        self.required_legal_versions = _CURRENT_LEGAL
        self.identity_lookup = self
        self.access_policy = self

    async def get_by_telegram_user_id(
        self, telegram_user_id: TelegramUserId, /
    ) -> RegisteredUser | None:
        self.events.append("identity")
        assert telegram_user_id == _ACTOR.telegram_user_id
        return self.user

    async def can_read_saved_searches(self, owner: UserId) -> bool:
        self.events.append("read")
        assert owner == _OWNER
        return self.read_allowed

    @property
    def saved_searches(self) -> NoReturn:
        self.events.append("target")
        raise RuntimeError("No protected target capability")


@pytest.mark.parametrize(
    ("case", "error_type"),
    [
        ("registration", UnregisteredUserError),
        ("legal", SavedSearchLegalRecordsRequiredError),
        ("read", SavedSearchAccessDeniedError),
    ],
)
def test_reuse_requires_current_read_authority(
    case: str, error_type: type[Exception]
) -> None:
    store = _RecordingAdmission()
    user = None if case == "registration" else _OWNED_USER
    if case == "legal":
        user = replace(_OWNED_USER, terms_acceptance=None)
    probe = _ReadAuthoritySnapshot(store, user, read_allowed=False)
    service = SavedSearchReuse(probe.factory, limits=store)
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert store.attempts == [_COUNTER]
    assert probe.events[:2] == ["factory", "enter"]
    assert probe.events[-1] == "exit"
    assert probe.events == (
        ["factory", "enter", "identity", "read", "exit"]
        if case == "read"
        else ["factory", "enter", "identity", "exit"]
    )
    assert result is None
    assert error is not None
    assert type(error) is error_type
    _assert_clean(error)


class _PermissionSnapshot(_ReadAuthoritySnapshot):
    """Observe both same-owner policies without a target capability."""

    def __init__(
        self, store: _RecordingAdmission, *, search: object, reuse: object
    ) -> None:
        super().__init__(store, _OWNED_USER, read_allowed=True)
        self.search_decision = search
        self.reuse_decision = reuse

    async def may_search(self, owner: UserId) -> bool:
        self.events.append("search")
        assert owner == _OWNER
        return cast(bool, self.search_decision)

    async def can_reuse_saved_searches(self, owner: UserId) -> bool:
        self.events.append("reuse")
        assert owner == _OWNER
        return cast(bool, self.reuse_decision)


@pytest.mark.parametrize(
    ("search", "error_type"),
    [
        pytest.param(False, SavedSearchAccessDeniedError, id="denied"),
        pytest.param(1, SavedSearchUnavailableError, id="malformed"),
    ],
)
def test_reuse_requires_search_permission(
    search: object, error_type: type[Exception]
) -> None:
    store = _RecordingAdmission()
    probe = _PermissionSnapshot(store, search=search, reuse=False)
    service = SavedSearchReuse(probe.factory, limits=store)
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert store.attempts == [_COUNTER]
    assert probe.events[:4] == ["factory", "enter", "identity", "read"]
    assert probe.events[-1] == "exit"
    assert probe.events == ["factory", "enter", "identity", "read", "search", "exit"]
    assert result is None
    assert error is not None
    assert type(error) is error_type
    _assert_clean(error)


@pytest.mark.parametrize(
    ("reuse", "error_type"),
    [
        pytest.param(False, SavedSearchAccessDeniedError, id="denied"),
        pytest.param(1, SavedSearchUnavailableError, id="malformed"),
    ],
)
def test_reuse_requires_independent_reuse_permission(
    reuse: object, error_type: type[Exception]
) -> None:
    store = _RecordingAdmission()
    probe = _PermissionSnapshot(store, search=True, reuse=reuse)
    service = SavedSearchReuse(probe.factory, limits=store)
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert store.attempts == [_COUNTER]
    assert probe.events[:5] == ["factory", "enter", "identity", "read", "search"]
    assert probe.events[-1] == "exit"
    assert probe.events == [
        "factory",
        "enter",
        "identity",
        "read",
        "search",
        "reuse",
        "exit",
    ]
    assert result is None
    assert error is not None
    assert type(error) is error_type
    _assert_clean(error)


_OWNED_RECORD = SavedSearch.create(
    saved_search_id=_SAVED_ID,
    owner_user_id=_OWNER,
    criteria=SavedSearchCriteria(keyword=KeywordFilter("camera")),
    created_at=_NOW,
)


class _OwnedSnapshot(_InertSnapshot):
    """Reuse the earlier authority probes and expose only an owned lookup."""

    def __init__(self, store: _RecordingAdmission, record: SavedSearch | None) -> None:
        super().__init__(store)
        self.authority = _PermissionSnapshot(store, search=True, reuse=True)
        self.authority.events = self.events
        self.required_legal_versions = self.authority.required_legal_versions
        self.identity_lookup = self.authority
        self.access_policy = self.authority
        self.saved_searches = self
        self.record = record

    async def get_by_id(self, saved_search_id: SavedSearchId) -> SavedSearch | None:
        self.events.append("target")
        assert saved_search_id == _SAVED_ID
        return self.record


@pytest.mark.parametrize(
    ("case", "error_type"),
    [
        ("owned", SavedSearchUnavailableError),
        ("absent", SavedSearchNotFoundError),
        ("removed", SavedSearchNotFoundError),
    ],
)
def test_reuse_resolves_requested_owned_record(
    case: str, error_type: type[Exception]
) -> None:
    store = _RecordingAdmission()
    record = None if case == "absent" else _OWNED_RECORD
    if case == "removed":
        record = _OWNED_RECORD.remove(owner_user_id=_OWNER, removed_at=_NOW)
    probe = _OwnedSnapshot(store, record)
    service = SavedSearchReuse(probe.factory, limits=store)
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert store.attempts == [_COUNTER]
    assert probe.events[:6] == [
        "factory",
        "enter",
        "identity",
        "read",
        "search",
        "reuse",
    ]
    assert probe.events[-1] == "exit"
    assert probe.events == [
        "factory",
        "enter",
        "identity",
        "read",
        "search",
        "reuse",
        "target",
        "exit",
    ]
    assert result is None
    assert error is not None
    assert type(error) is error_type
    expected_message = (
        "Saved search operation unavailable"
        if case == "owned"
        else "Saved search not found"
    )
    assert error.args == (expected_message,)
    _assert_clean(error)


class _ValiditySnapshot(_OwnedSnapshot):
    """Supply explicit owned-record validity evidence, never automatic recovery."""

    def __init__(
        self, store: _RecordingAdmission, record: SavedSearch, *, evidence: object
    ) -> None:
        super().__init__(store, record)
        self.evidence = evidence

    async def criteria_current_for_reuse(self, record: SavedSearch) -> bool:
        self.events.append("validity")
        assert record is self.record
        return cast(bool, self.evidence)


@pytest.mark.parametrize(
    ("evidence", "error_type", "expected_message"),
    [
        pytest.param(
            True,
            SavedSearchUnavailableError,
            "Saved search operation unavailable",
            id="clear",
        ),
        pytest.param(
            False,
            SavedSearchValidationError,
            "Saved search criteria require correction",
            id="outstanding",
        ),
        pytest.param(
            None,
            SavedSearchUnavailableError,
            "Saved search operation unavailable",
            id="unknown",
        ),
    ],
)
def test_reuse_requires_authoritative_validity(
    evidence: object, error_type: type[Exception], expected_message: str
) -> None:
    store = _RecordingAdmission()
    probe = _ValiditySnapshot(store, _OWNED_RECORD, evidence=evidence)
    service = SavedSearchReuse(probe.factory, limits=store)
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert store.attempts == [_COUNTER]
    assert probe.events[:7] == [
        "factory",
        "enter",
        "identity",
        "read",
        "search",
        "reuse",
        "target",
    ]
    assert probe.events[-1] == "exit"
    assert probe.events == [
        "factory",
        "enter",
        "identity",
        "read",
        "search",
        "reuse",
        "target",
        "validity",
        "exit",
    ]
    assert result is None
    assert error is not None
    assert type(error) is error_type
    assert error.args == (expected_message,)
    _assert_clean(error)


_CITY = CityCatalogEntry(
    city_id=CityId(UUID(int=9)),
    country_code="RU",
    name_ru="Kazan",
    region_name="Tatarstan",
    status=CityStatus.ACTIVE,
)
_CITY_RECORD = SavedSearch.create(
    saved_search_id=_SAVED_ID,
    owner_user_id=_OWNER,
    criteria=SavedSearchCriteria(
        city_id=_CITY.city_id, keyword=KeywordFilter("camera")
    ),
    created_at=_NOW,
)


class _CityEvidence:
    def __init__(self, city: CityCatalogEntry, events: list[str]) -> None:
        self.city = city
        self.events = events

    async def list_active(self) -> tuple[CityCatalogEntry, ...]:
        self.events.append("active-catalog")
        return (self.city,) if self.city.status is CityStatus.ACTIVE else ()

    async def get_by_id(self, city_id: CityId) -> CityCatalogEntry | None:
        self.events.append("selected-city")
        assert city_id == self.city.city_id
        return self.city

    async def list_by_exact_name(self, name_ru: str) -> tuple[CityCatalogEntry, ...]:
        self.events.append("city-name")
        assert name_ru == self.city.name_ru
        return (self.city,)


class _CityValiditySnapshot(_ValiditySnapshot):
    def __init__(
        self, store: _RecordingAdmission, city: CityCatalogEntry, *, evidence: object
    ) -> None:
        super().__init__(store, _CITY_RECORD, evidence=evidence)
        self.city_catalog = _CityEvidence(city, self.events)
        self.city_names = self.city_catalog


@pytest.mark.parametrize(
    ("case", "error_type", "expected_message"),
    [
        pytest.param(
            "active-clear",
            SavedSearchUnavailableError,
            "Saved search operation unavailable",
            id="active-clear",
        ),
        pytest.param(
            "retired-clear",
            InactiveCityError,
            "City is unavailable for selection",
            id="retired-clear",
        ),
        pytest.param(
            "active-outstanding",
            SavedSearchValidationError,
            "Saved search criteria require correction",
            id="active-outstanding",
        ),
    ],
)
def test_reuse_city_and_historical_validity(
    case: str, error_type: type[Exception], expected_message: str
) -> None:
    store = _RecordingAdmission()
    city = (
        replace(_CITY, status=CityStatus.RETIRED) if case == "retired-clear" else _CITY
    )
    probe = _CityValiditySnapshot(store, city, evidence=case != "active-outstanding")
    service = SavedSearchReuse(probe.factory, limits=store)
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert store.attempts == [_COUNTER]
    prefix = [
        "factory",
        "enter",
        "identity",
        "read",
        "search",
        "reuse",
        "target",
        "validity",
    ]
    assert probe.events[:8] == prefix
    assert probe.events[-1] == "exit"
    assert probe.events == (
        prefix + ["exit"]
        if case == "active-outstanding"
        else prefix + ["active-catalog", "selected-city", "city-name", "exit"]
    )
    assert result is None
    assert error is not None
    assert type(error) is error_type
    assert error.args == (expected_message,)
    _assert_clean(error)


def test_reuse_binds_existing_aggregate_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _RecordingAdmission()
    probe = _ValiditySnapshot(store, _OWNED_RECORD, evidence=True)
    service = SavedSearchReuse(probe.factory, limits=store)
    original = SavedSearch.criteria_for_reuse
    converted: list[SearchCriteria] = []

    def observe(
        record: SavedSearch,
        *,
        owner_user_id: UserId,
        validity: SavedSearchValidity,
        operation_authorized: bool,
    ) -> SearchCriteria:
        assert record is _OWNED_RECORD
        assert owner_user_id == _OWNER
        assert validity is SavedSearchValidity.VALID
        assert operation_authorized is True
        probe.events.append("aggregate")
        criteria = original(
            record,
            owner_user_id=owner_user_id,
            validity=validity,
            operation_authorized=operation_authorized,
        )
        converted.append(criteria)
        return criteria

    monkeypatch.setattr(SavedSearch, "criteria_for_reuse", observe)
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert store.attempts == [_COUNTER]
    prefix = [
        "factory",
        "enter",
        "identity",
        "read",
        "search",
        "reuse",
        "target",
        "validity",
    ]
    assert probe.events[:8] == prefix
    assert probe.events[-1] == "exit"
    assert probe.events == prefix + ["aggregate", "exit"]
    assert converted == [_OWNED_RECORD.criteria.to_search_criteria()]
    assert result is None
    assert error is not None
    assert type(error) is SavedSearchUnavailableError
    assert error.args == ("Saved search operation unavailable",)
    _assert_clean(error)


class _QueryProbe(_ValiditySnapshot):
    """Observe the guarded request without supplying any listing results."""

    def __init__(
        self,
        store: _RecordingAdmission,
        record: SavedSearch,
        *,
        city: CityCatalogEntry | None = None,
    ) -> None:
        super().__init__(store, record, evidence=True)
        if city is not None:
            self.city_catalog = _CityEvidence(city, self.events)
            self.city_names = self.city_catalog
        self.listings = self
        self.requests: list[SearchRequest] = []

    async def fetch(self, request: SearchRequest) -> tuple[SearchRow, ...]:
        self.events.append("query")
        self.requests.append(request)
        raise RuntimeError("Owned synthetic query unavailable")


@pytest.mark.parametrize(
    ("min_amount", "max_amount"),
    [
        pytest.param(Decimal("0"), None, id="zero-min-omitted-max"),
        pytest.param(None, Decimal("0"), id="omitted-min-zero-max"),
    ],
)
def test_reuse_requests_current_first_page(
    monkeypatch: pytest.MonkeyPatch,
    min_amount: Decimal | None,
    max_amount: Decimal | None,
) -> None:
    record = SavedSearch.create(
        saved_search_id=_SAVED_ID,
        owner_user_id=_OWNER,
        criteria=SavedSearchCriteria(
            city_id=_CITY.city_id,
            keyword=KeywordFilter("  Camera   Lens  camera  "),
            price=PriceFilter(
                currency=Currency.RUB,
                period_unit=RentalPeriodUnit.DAY,
                min_amount=min_amount,
                max_amount=max_amount,
            ),
        ),
        created_at=_NOW,
    )
    store = _RecordingAdmission()
    probe = _QueryProbe(store, record, city=_CITY)
    service = SavedSearchReuse(probe.factory, limits=store)
    original = SavedSearch.criteria_for_reuse
    converted: list[SearchCriteria] = []

    def observe(
        candidate: SavedSearch,
        *,
        owner_user_id: UserId,
        validity: SavedSearchValidity,
        operation_authorized: bool,
    ) -> SearchCriteria:
        assert candidate is record
        assert owner_user_id == _OWNER
        assert validity is SavedSearchValidity.VALID
        assert operation_authorized is True
        probe.events.append("aggregate")
        criteria = original(
            candidate,
            owner_user_id=owner_user_id,
            validity=validity,
            operation_authorized=operation_authorized,
        )
        converted.append(criteria)
        return criteria

    monkeypatch.setattr(SavedSearch, "criteria_for_reuse", observe)
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert store.attempts == [_COUNTER]
    prefix = [
        "factory",
        "enter",
        "identity",
        "read",
        "search",
        "reuse",
        "target",
        "validity",
        "active-catalog",
        "selected-city",
        "city-name",
        "aggregate",
    ]
    assert probe.events[:12] == prefix
    assert probe.events[-1] == "exit"
    assert converted == [record.criteria.to_search_criteria()]
    assert probe.events == prefix + ["query", "exit"]
    assert len(probe.requests) == 1
    request = probe.requests[0]
    expected_criteria = record.criteria.to_search_criteria()
    assert request.criteria == expected_criteria
    assert request.criteria.city_id == _CITY.city_id
    assert request.criteria.keyword == KeywordFilter("camera lens")
    assert request.criteria.price is not None
    if min_amount is None:
        assert request.criteria.price.min_amount is None
        assert request.criteria.price.max_amount == Decimal("0.00")
    else:
        assert request.criteria.price.min_amount == Decimal("0.00")
        assert request.criteria.price.max_amount is None
    assert request.criteria.radius is None
    assert request.sort is SearchSort.NEWEST
    assert (request.limit, request.offset, request.fetch_limit) == (5, 0, 6)
    assert result is None
    assert error is not None
    assert type(error) is SavedSearchUnavailableError
    assert error.args == ("Saved search operation unavailable",)
    _assert_clean(error)


class _QueryOutcomeProbe(_ValiditySnapshot):
    """Control query outcomes on the entered snapshot with synthetic data only."""

    def __init__(
        self,
        store: _RecordingAdmission,
        record: SavedSearch,
        *,
        city: CityCatalogEntry | None = None,
        outcome: BaseException | tuple[SearchRow, ...],
    ) -> None:
        super().__init__(store, record, evidence=True)
        if city is not None:
            self.city_catalog = _CityEvidence(city, self.events)
            self.city_names = self.city_catalog
        self.listings = self
        self.outcome = outcome
        self.requests: list[SearchRequest] = []

    async def fetch(self, request: SearchRequest) -> tuple[SearchRow, ...]:
        self.events.append("query")
        self.requests.append(request)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return request.fetch_matches(self.outcome)


@pytest.mark.parametrize(
    ("query_error", "error_type", "expected_message"),
    [
        pytest.param(
            UnknownCityError("synthetic private catalog detail"),
            UnknownCityError,
            "City is missing from the catalog",
            id="disappeared",
        ),
        pytest.param(
            InactiveCityError("synthetic private city detail"),
            InactiveCityError,
            "City is unavailable for selection",
            id="inactive-empty",
        ),
    ],
)
def test_reuse_query_city_failures(
    query_error: Exception,
    error_type: type[Exception],
    expected_message: str,
) -> None:
    store = _RecordingAdmission()
    probe = _QueryOutcomeProbe(store, _CITY_RECORD, city=_CITY, outcome=query_error)
    service = SavedSearchReuse(probe.factory, limits=store)
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert store.attempts == [_COUNTER]
    assert probe.events == [
        "factory",
        "enter",
        "identity",
        "read",
        "search",
        "reuse",
        "target",
        "validity",
        "active-catalog",
        "selected-city",
        "city-name",
        "query",
        "exit",
    ]
    assert len(probe.requests) == 1
    assert result is None
    assert error is not None
    assert error is not query_error
    assert type(error) is error_type
    assert error.args == (expected_message,)
    _assert_clean(error)


def test_reuse_query_unexpected_failure_is_sanitized() -> None:
    store = _RecordingAdmission()
    failure = RuntimeError("synthetic private query diagnostic")
    failure.add_note("synthetic private query note")
    probe = _QueryOutcomeProbe(store, _OWNED_RECORD, outcome=failure)
    service = SavedSearchReuse(probe.factory, limits=store)
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert store.attempts == [_COUNTER]
    assert probe.events == [
        "factory",
        "enter",
        "identity",
        "read",
        "search",
        "reuse",
        "target",
        "validity",
        "query",
        "exit",
    ]
    assert len(probe.requests) == 1
    assert result is None
    assert error is not None
    assert type(error) is SavedSearchUnavailableError
    assert error.args == ("Saved search operation unavailable",)
    _assert_clean(error)


def test_reuse_query_cancellation_preserves_identity() -> None:
    store = _RecordingAdmission()
    cancelled = CancelledError("synthetic private query cancellation")
    cancelled.add_note("synthetic private cancellation note")
    probe = _QueryOutcomeProbe(store, _OWNED_RECORD, outcome=cancelled)
    service = SavedSearchReuse(probe.factory, limits=store)
    result: object = None
    error: BaseException | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except BaseException as observed:
        error = observed
    assert store.attempts == [_COUNTER]
    assert probe.events == [
        "factory",
        "enter",
        "identity",
        "read",
        "search",
        "reuse",
        "target",
        "validity",
        "query",
        "exit",
    ]
    assert len(probe.requests) == 1
    assert result is None
    assert error is cancelled
    assert not cancelled.args
    _assert_clean(cancelled)


def test_reuse_invokes_search_request_page_validator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _RecordingAdmission()
    probe = _QueryOutcomeProbe(store, _OWNED_RECORD, outcome=())
    service = SavedSearchReuse(probe.factory, limits=store)
    original_page = SearchRequest.page
    validated: list[SearchPage] = []

    def observe_page(
        request: SearchRequest, fetched: tuple[SearchRow, ...]
    ) -> SearchPage:
        assert len(probe.requests) == 1
        assert request == probe.requests[0]
        assert fetched == ()
        probe.events.append("page")
        page = original_page(request, fetched)
        validated.append(page)
        return page

    monkeypatch.setattr(SearchRequest, "page", observe_page)
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert store.attempts == [_COUNTER]
    prefix = [
        "factory",
        "enter",
        "identity",
        "read",
        "search",
        "reuse",
        "target",
        "validity",
    ]
    assert probe.events[:9] == prefix + ["query"]
    assert probe.events[-1] == "exit"
    assert probe.events == prefix + ["query", "page", "exit"]
    assert validated == [
        SearchPage(items=(), next_offset=None, navigation_limit_reached=False)
    ]
    if error is not None:
        assert result is None
        assert type(error) is SavedSearchUnavailableError
        assert error.args == ("Saved search operation unavailable",)
        _assert_clean(error)
    else:
        assert result == validated[0]


def _synthetic_row(
    seq: int,
    *,
    city: CityCatalogEntry = _CITY,
    title: str = "Camera rental",
    description: str = "Synthetic camera listing for discovery tests",
    created_offset_seconds: int = 0,
    distance_m: float | None = None,
) -> SearchRow:
    return SearchRow(
        candidate=SearchCandidate(
            availability=ListingAvailabilityState(
                listing_id=ListingId(UUID(int=100 + seq)),
                status=ListingStatus.APPROVED,
                content_version=1,
                approved_content_version=1,
                is_active=True,
                is_restricted=False,
            ),
            title=title,
            description=description,
            price=RentalPrice(Decimal("100"), Currency.RUB, RentalPeriodUnit.DAY),
            location=ListingLocation(city.city_id),
        ),
        category=ListingCategory.PHOTO_VIDEO,
        created_at=_NOW + timedelta(seconds=created_offset_seconds),
        city=city,
        duplicate_city_name=False,
        photo_count=1,
        distance_m=distance_m,
    )


class _RawRowsProbe(_ValiditySnapshot):
    """Supply controlled raw rows directly so filtering cannot erase negative cases."""

    def __init__(
        self,
        store: _RecordingAdmission,
        record: SavedSearch,
        rows: tuple[SearchRow, ...],
        *,
        city: CityCatalogEntry | None = None,
    ) -> None:
        super().__init__(store, record, evidence=True)
        if city is not None:
            self.city_catalog = _CityEvidence(city, self.events)
            self.city_names = self.city_catalog
        self.listings = self
        self.rows = rows
        self.requests: list[SearchRequest] = []

    async def fetch(self, request: SearchRequest) -> tuple[SearchRow, ...]:
        self.events.append("query")
        self.requests.append(request)
        return self.rows


@pytest.mark.parametrize(
    ("case", "validation_error_type", "error_type", "expected_message"),
    [
        pytest.param(
            "inactive-lookahead",
            InactiveCityError,
            InactiveCityError,
            "City is unavailable for selection",
            id="inactive-lookahead",
        ),
        pytest.param(
            "inconsistent-sixth",
            InvalidSearchResultError,
            SavedSearchUnavailableError,
            "Saved search operation unavailable",
            id="inconsistent-sixth",
        ),
    ],
)
def test_reuse_lookahead_row_validation(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    validation_error_type: type[Exception],
    error_type: type[Exception],
    expected_message: str,
) -> None:
    first_five = tuple(
        _synthetic_row(index, created_offset_seconds=60 - index * 10)
        for index in range(1, 6)
    )
    sixth = (
        _synthetic_row(
            6,
            city=replace(_CITY, status=CityStatus.RETIRED),
            created_offset_seconds=0,
        )
        if case == "inactive-lookahead"
        else _synthetic_row(
            6,
            title="Bicycle rental",
            description="Synthetic bicycle listing without keyword",
            created_offset_seconds=0,
        )
    )
    raw_rows = first_five + (sixth,)
    store = _RecordingAdmission()
    probe = _RawRowsProbe(store, _CITY_RECORD, raw_rows, city=_CITY)
    service = SavedSearchReuse(probe.factory, limits=store)
    original_page = SearchRequest.page
    validation_errors: list[type[BaseException]] = []

    def observe_page(
        request: SearchRequest, fetched: tuple[SearchRow, ...]
    ) -> SearchPage:
        assert fetched == raw_rows
        probe.events.append("page")
        try:
            return original_page(request, fetched)
        except BaseException as exc:
            validation_errors.append(type(exc))
            raise

    monkeypatch.setattr(SearchRequest, "page", observe_page)
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert store.attempts == [_COUNTER]
    assert probe.events == [
        "factory",
        "enter",
        "identity",
        "read",
        "search",
        "reuse",
        "target",
        "validity",
        "active-catalog",
        "selected-city",
        "city-name",
        "query",
        "page",
        "exit",
    ]
    assert len(probe.requests) == 1
    assert validation_errors == [validation_error_type]
    assert result is None
    assert error is not None
    assert type(error) is error_type
    assert error.args == (expected_message,)
    _assert_clean(error)


_IN_MEMORY_DISCOVERY = run_path(str(Path(__file__).with_name("in_memory.py")))
_IN_MEMORY_RATE_LIMITS = run_path(
    str(Path(__file__).parents[1] / "identity" / "fake_rate_limits.py")
)


def _observe_prepared_pages(monkeypatch: pytest.MonkeyPatch) -> list[SearchPage]:
    original_page = SearchRequest.page
    prepared: list[SearchPage] = []

    def observe(request: SearchRequest, fetched: tuple[SearchRow, ...]) -> SearchPage:
        page = original_page(request, fetched)
        prepared.append(page)
        return page

    monkeypatch.setattr(SearchRequest, "page", observe)
    return prepared


class _ScenarioPolicy:
    def __init__(
        self,
        base_policy: SavedSearchAccessPolicy,
        search_access: dict[UserId, bool],
        reuse_access: dict[UserId, bool],
    ) -> None:
        self._base = base_policy
        self._search = search_access
        self._reuse = reuse_access

    async def can_read_saved_searches(self, user_id: UserId) -> bool:
        return await self._base.can_read_saved_searches(user_id)

    async def may_search(self, user_id: UserId) -> bool:
        return self._search.get(user_id, False)

    async def can_reuse_saved_searches(self, user_id: UserId) -> bool:
        return self._reuse.get(user_id, False)


class _ScenarioPublicAdapter:
    def __init__(self, scenario: _OwnedReuseScenario) -> None:
        self._scenario = scenario

    async def get_by_telegram_user_id(
        self, telegram_user_id: TelegramUserId, /
    ) -> RegisteredUser | None:
        return self._scenario.store.users.get(telegram_user_id)

    async def may_search(self, user_id: UserId) -> bool:
        return self._scenario.search_access.get(user_id, False)

    async def fetch(self, request: SearchRequest) -> tuple[SearchRow, ...]:
        return request.fetch_matches(self._scenario.rows)


class _ScenarioReuseUow:
    """In-memory read snapshot with entry-captured state and recorded exit args."""

    def __init__(
        self,
        scenario: _OwnedReuseScenario,
        *,
        on_fetch: Callable[[], None] | None = None,
        fail_on_exit: BaseException | None = None,
    ) -> None:
        self._scenario = scenario
        self._base = _IN_MEMORY_DISCOVERY["InMemorySavedSearchUnitOfWork"](
            scenario.store, fail_on_exit=fail_on_exit
        )
        self._on_fetch = on_fetch
        self._search_snapshot: dict[UserId, bool] = {}
        self._reuse_snapshot: dict[UserId, bool] = {}
        self._validity_snapshot: dict[tuple[SavedSearchId, datetime], bool] = {}
        self._rows_snapshot: tuple[SearchRow, ...] = ()
        self._cities_snapshot: dict[CityId, CityCatalogEntry] = {}

    @property
    def identity_lookup(self) -> object:
        return self._base.identity_lookup

    @property
    def access_policy(self) -> _ScenarioPolicy:
        return _ScenarioPolicy(
            self._base.access_policy, self._search_snapshot, self._reuse_snapshot
        )

    @property
    def city_catalog(self) -> object:
        return self._base.city_catalog

    @property
    def city_names(self) -> object:
        return self._base.city_names

    @property
    def required_legal_versions(self) -> RequiredLegalVersions:
        return self._base.required_legal_versions

    @property
    def saved_searches(self) -> object:
        return self._base.saved_searches

    @property
    def listings(self) -> _ScenarioReuseUow:
        return self

    async def criteria_current_for_reuse(self, record: SavedSearch) -> bool | None:
        return self._validity_snapshot.get((record.saved_search_id, record.updated_at))

    async def fetch(self, request: SearchRequest) -> tuple[SearchRow, ...]:
        if self._on_fetch is not None:
            self._on_fetch()
        if request.criteria.city_id is not None:
            city = self._cities_snapshot.get(request.criteria.city_id)
            if city is None:
                raise UnknownCityError("City is missing from the catalog")
            if city.status is not CityStatus.ACTIVE:
                raise InactiveCityError("City is unavailable for selection")
        return request.fetch_matches(self._rows_snapshot)

    async def __aenter__(self) -> SavedSearchUnitOfWork:
        await self._base.__aenter__()
        self._search_snapshot = dict(self._scenario.search_access)
        self._reuse_snapshot = dict(self._scenario.reuse_access)
        self._validity_snapshot = dict(self._scenario.validity_by_version)
        self._rows_snapshot = tuple(self._scenario.rows)
        self._cities_snapshot = dict(self._scenario.store.cities)
        return cast(SavedSearchUnitOfWork, self)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._scenario.exit_args.append((exc_type, exc_value, traceback))
        await self._base.__aexit__(exc_type, exc_value, traceback)


class _OwnedReuseScenario:
    """Single cohesive owned synthetic scenario over the in-memory read store."""

    def __init__(
        self,
        *,
        record: SavedSearch = _OWNED_RECORD,
        rows: tuple[SearchRow, ...] = (),
        validity: bool = True,
        on_fetch: Callable[[], None] | None = None,
        fail_on_exit: BaseException | None = None,
    ) -> None:
        self.now = _NOW
        self.store = _IN_MEMORY_DISCOVERY["InMemorySavedSearchStore"](
            users={_ACTOR.telegram_user_id: _OWNED_USER},
            read_access_by_user={_OWNER: True},
            cities={_CITY.city_id: _CITY},
            saved_searches={record.saved_search_id: record},
            required_legal_versions=_CURRENT_LEGAL,
        )
        self.search_access: dict[UserId, bool] = {_OWNER: True}
        self.reuse_access: dict[UserId, bool] = {_OWNER: True}
        self.validity_by_version: dict[tuple[SavedSearchId, datetime], bool] = {
            (record.saved_search_id, record.updated_at): validity
        }
        self.rows: tuple[SearchRow, ...] = rows
        self.rate_store = _IN_MEMORY_RATE_LIMITS["InMemoryRateLimitStore"](
            lambda: self.now
        )
        self.exit_args: list[
            tuple[
                type[BaseException] | None,
                BaseException | None,
                TracebackType | None,
            ]
        ] = []
        self._on_fetch = on_fetch
        self._fail_on_exit = fail_on_exit

    def uow_factory(self) -> SavedSearchUnitOfWork:
        return cast(
            SavedSearchUnitOfWork,
            _ScenarioReuseUow(
                self,
                on_fetch=self._on_fetch,
                fail_on_exit=self._fail_on_exit,
            ),
        )

    def reuse_service(self) -> SavedSearchReuse:
        return SavedSearchReuse(self.uow_factory, limits=self.rate_store)

    def public_search(self) -> PublicSearch:
        adapter = _ScenarioPublicAdapter(self)
        catalog = _IN_MEMORY_DISCOVERY["InMemoryCityCatalog"](
            tuple(self.store.cities.values())
        )
        return PublicSearch(
            identities=adapter,
            access=adapter,
            listings=adapter,
            catalog=CityCatalogService(catalog),
            limits=PreventiveRateLimitService(self.rate_store),
            required_versions=_CURRENT_LEGAL,
        )


def test_reuse_returns_empty_first_page_after_normal_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenario = _OwnedReuseScenario(record=_OWNED_RECORD, rows=())
    service = scenario.reuse_service()
    prepared = _observe_prepared_pages(monkeypatch)
    original_snapshot = search_module._snapshot
    completed_lifecycles = 0

    @asynccontextmanager
    async def observe_snapshot(
        factory: SavedSearchUnitOfWorkFactory,
    ) -> AsyncGenerator[SavedSearchUnitOfWork]:
        nonlocal completed_lifecycles
        async with original_snapshot(factory) as uow:
            yield uow
        completed_lifecycles += 1

    monkeypatch.setattr(search_module, "_snapshot", observe_snapshot)
    expected = SearchPage(items=(), next_offset=None, navigation_limit_reached=False)
    delivered: list[SearchPage] = []
    result: SearchPage | None = None
    error: Exception | None = None
    try:
        returned = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
        delivered.append(returned)
        result = returned
    except Exception as observed:
        error = observed
    assert scenario.rate_store.calls == [_COUNTER]
    assert prepared == [expected]
    assert scenario.store.saved_searches[_SAVED_ID] == _OWNED_RECORD
    assert scenario.store.saved_searches[_SAVED_ID].alerts_enabled is False
    assert scenario.exit_args == [(None, None, None)]
    assert completed_lifecycles == 1
    assert delivered == [expected]
    assert error is None
    assert result == expected
    assert isinstance(result, SearchPage)
    assert result.has_more is False


def test_reuse_returns_ordered_five_item_page_and_reflects_listing_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row_101 = _synthetic_row(1, created_offset_seconds=30)
    row_102 = _synthetic_row(2, created_offset_seconds=50)
    row_103 = _synthetic_row(3, created_offset_seconds=50)
    row_104 = _synthetic_row(4, created_offset_seconds=40)
    row_105 = _synthetic_row(5, created_offset_seconds=20)
    row_106 = _synthetic_row(6, created_offset_seconds=10)
    ineligible = _synthetic_row(7, created_offset_seconds=90)
    ineligible = replace(
        ineligible,
        candidate=replace(
            ineligible.candidate,
            availability=replace(ineligible.candidate.availability, is_active=False),
        ),
    )
    non_matching = _synthetic_row(
        8,
        title="Bicycle rental",
        description="Synthetic bicycle listing without keyword",
        created_offset_seconds=95,
    )
    scenario = _OwnedReuseScenario(
        record=_CITY_RECORD,
        rows=(
            row_101,
            row_102,
            row_103,
            row_104,
            row_105,
            row_106,
            ineligible,
            non_matching,
        ),
    )
    service = scenario.reuse_service()
    prepared = _observe_prepared_pages(monkeypatch)
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert len(prepared) == 1
    first_expected = prepared[0]
    assert [item.listing_id.value for item in first_expected.items] == [
        UUID(int=103),
        UUID(int=102),
        UUID(int=104),
        UUID(int=101),
        UUID(int=105),
    ]
    assert first_expected.next_offset == 5
    assert first_expected.has_more is True
    assert first_expected.navigation_limit_reached is False
    assert all(item.distance_bucket_km is None for item in first_expected.items)
    assert scenario.exit_args == [(None, None, None)]
    assert error is None
    assert result == first_expected
    assert scenario.store.saved_searches[_SAVED_ID] == _CITY_RECORD
    assert scenario.store.saved_searches[_SAVED_ID].alerts_enabled is False

    deactivated_103 = replace(
        row_103,
        candidate=replace(
            row_103.candidate,
            availability=replace(row_103.candidate.availability, is_active=False),
        ),
    )
    row_109 = _synthetic_row(9, created_offset_seconds=80)
    scenario.rows = (
        row_101,
        row_102,
        deactivated_103,
        row_104,
        row_105,
        row_106,
        row_109,
    )
    second = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    assert [item.listing_id.value for item in second.items] == [
        UUID(int=109),
        UUID(int=102),
        UUID(int=104),
        UUID(int=101),
        UUID(int=105),
    ]
    assert second.next_offset == 5
    assert all(item.distance_bucket_km is None for item in second.items)
    assert scenario.exit_args == [(None, None, None), (None, None, None)]
    assert scenario.store.saved_searches[_SAVED_ID] == _CITY_RECORD


def test_reuse_shares_fixed_window_with_ordinary_public_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _synthetic_row(1, created_offset_seconds=10)
    scenario = _OwnedReuseScenario(record=_OWNED_RECORD, rows=(row,))
    ordinary = scenario.public_search()
    reuse = scenario.reuse_service()
    criteria = _OWNED_RECORD.criteria.to_search_criteria()
    for _ in range(29):
        ordinary_page = run(ordinary.execute(actor=_ACTOR, criteria=criteria))
        assert len(ordinary_page.items) == 1
    prepared = _observe_prepared_pages(monkeypatch)
    result: object = None
    error: Exception | None = None
    try:
        result = run(reuse.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert len(prepared) == 1
    assert len(prepared[0].items) == 1
    assert scenario.rate_store.calls == [_COUNTER] * 30
    assert scenario.exit_args == [(None, None, None)]
    assert error is None
    assert result == prepared[0]
    with pytest.raises(RateLimitExceededError) as caught:
        run(ordinary.execute(actor=_ACTOR, criteria=criteria))
    assert scenario.rate_store.calls == [_COUNTER] * 31
    assert (
        caught.value.action,
        caught.value.limit,
        caught.value.retry_after_seconds,
    ) == (RateLimitAction.LISTING_SEARCH, 30, 60)


def test_reuse_entry_snapshot_barrier_and_post_removal_denial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _synthetic_row(1, created_offset_seconds=15)
    mutated = False

    def barrier() -> None:
        nonlocal mutated
        if mutated:
            return
        mutated = True
        scenario.store.saved_searches[_SAVED_ID] = _CITY_RECORD.remove(
            owner_user_id=_OWNER, removed_at=_NOW + timedelta(seconds=5)
        )
        scenario.rows = ()

    scenario = _OwnedReuseScenario(record=_CITY_RECORD, rows=(row,), on_fetch=barrier)
    service = scenario.reuse_service()
    prepared = _observe_prepared_pages(monkeypatch)
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert mutated is True
    assert len(prepared) == 1
    assert [item.listing_id.value for item in prepared[0].items] == [UUID(int=101)]
    assert scenario.exit_args == [(None, None, None)]
    assert error is None
    assert result == prepared[0]

    second_result: object = None
    second_error: Exception | None = None
    try:
        second_result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        second_error = observed
    assert second_result is None
    assert second_error is not None
    assert type(second_error) is SavedSearchNotFoundError
    assert second_error.args == ("Saved search not found",)
    _assert_clean(second_error)


def test_reuse_blocks_recovered_city_until_explicit_accepted_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _synthetic_row(1, created_offset_seconds=20)
    scenario = _OwnedReuseScenario(record=_CITY_RECORD, rows=(row,), validity=False)
    service = scenario.reuse_service()
    first_result: object = None
    first_error: Exception | None = None
    try:
        first_result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        first_error = observed
    assert first_result is None
    assert first_error is not None
    assert type(first_error) is SavedSearchValidationError
    assert first_error.args == ("Saved search criteria require correction",)
    _assert_clean(first_error)

    replaced = replace(_CITY_RECORD, updated_at=_NOW + timedelta(seconds=30))
    scenario.store.saved_searches[_SAVED_ID] = replaced
    scenario.validity_by_version[(_SAVED_ID, replaced.updated_at)] = True
    prepared = _observe_prepared_pages(monkeypatch)
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert len(prepared) == 1
    assert [item.listing_id.value for item in prepared[0].items] == [UUID(int=101)]
    assert scenario.exit_args[-1] == (None, None, None)
    assert error is None
    assert result == prepared[0]


def test_reuse_withholds_prepared_page_when_successful_cleanup_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _synthetic_row(1, created_offset_seconds=25)
    scenario = _OwnedReuseScenario(
        record=_OWNED_RECORD,
        rows=(row,),
        fail_on_exit=RuntimeError("synthetic private cleanup diagnostic"),
    )
    service = scenario.reuse_service()
    prepared = _observe_prepared_pages(monkeypatch)
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert scenario.rate_store.calls == [_COUNTER]
    assert len(prepared) == 1
    assert [item.listing_id.value for item in prepared[0].items] == [UUID(int=101)]
    assert scenario.exit_args == [(None, None, None)]
    assert result is None
    assert error is not None
    assert type(error) is SavedSearchUnavailableError
    assert error.args == ("Saved search operation unavailable",)
    _assert_clean(error)


class _FetchDescriptorFailure:
    """Expose a failing fetch descriptor without ever invoking a query."""

    def __init__(self, events: list[str], failure: Exception) -> None:
        self._events = events
        self._failure = failure

    @property
    def fetch(self) -> NoReturn:
        self._events.append("capability")
        raise self._failure


class _CapabilityFailureSnapshot(_CityValiditySnapshot):
    """Raise a typed city error while resolving snapshot query capability."""

    def __init__(
        self,
        store: _RecordingAdmission,
        *,
        stage: str,
        failure: Exception,
    ) -> None:
        super().__init__(store, _CITY, evidence=True)
        self._stage = stage
        self._failure = failure
        self.query_calls = 0

    @property
    def listings(self) -> _FetchDescriptorFailure:
        if self._stage == "listings":
            self.events.append("capability")
            raise self._failure
        return _FetchDescriptorFailure(self.events, self._failure)


@pytest.mark.parametrize(
    ("stage", "failure"),
    [
        pytest.param(
            "listings",
            UnknownCityError("synthetic private listings unknown city"),
            id="listings-unknown",
        ),
        pytest.param(
            "listings",
            InactiveCityError("synthetic private listings inactive city"),
            id="listings-inactive",
        ),
        pytest.param(
            "fetch",
            UnknownCityError("synthetic private fetch unknown city"),
            id="fetch-unknown",
        ),
        pytest.param(
            "fetch",
            InactiveCityError("synthetic private fetch inactive city"),
            id="fetch-inactive",
        ),
    ],
)
def test_reuse_capability_city_errors_fail_closed(
    stage: str, failure: Exception
) -> None:
    store = _RecordingAdmission()
    probe = _CapabilityFailureSnapshot(store, stage=stage, failure=failure)
    service = SavedSearchReuse(probe.factory, limits=store)
    result: object = None
    error: Exception | None = None
    try:
        result = run(service.execute(actor=_ACTOR, saved_search_id=_SAVED_ID))
    except Exception as observed:
        error = observed
    assert store.attempts == [_COUNTER]
    assert probe.events == [
        "factory",
        "enter",
        "identity",
        "read",
        "search",
        "reuse",
        "target",
        "validity",
        "active-catalog",
        "selected-city",
        "city-name",
        "capability",
        "exit",
    ]
    assert probe.query_calls == 0
    assert result is None
    assert error is not None
    assert type(error) is SavedSearchUnavailableError
    assert error.args == ("Saved search operation unavailable",)
    _assert_clean(error)
