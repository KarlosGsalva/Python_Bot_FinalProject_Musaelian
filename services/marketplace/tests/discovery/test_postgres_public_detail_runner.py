"""Fake-session unit tests for lazy read-only PostgresPublicDetailRunner."""

import asyncio
import importlib
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from types import ModuleType
from typing import cast
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from marketplace.discovery.application.detail import (
    DetailLegalRecordsRequiredError,
    DetailSnapshot,
    DetailUnavailableError,
)
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    GeoPoint,
    ListingLocation,
)
from marketplace.discovery.infrastructure.detail_query import PostgresListingDetailQuery
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    UnregisteredUserError,
)
from marketplace.identity.application.rate_limits import (
    PreventiveRateLimitService,
    RateLimitBackendError,
    RateLimiterUnavailableError,
    RateLimitExceededError,
    RateLimitStore,
)
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.rate_limits import RateLimitAction
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    ActorMismatchError,
    IdentityValidationError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.identity.infrastructure.repository import PostgresIdentityRepository
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.eligibility import ListingStatus
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.submission import ModerationListing
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingContactMode,
    ListingContactPreferences,
    ListingId,
    ListingValidationError,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
VERSIONS = RequiredLegalVersions("1", "2")
ACTOR = TrustedTelegramIdentity(TelegramUserId(123456), "detail_actor")
USER = RegisteredUser(
    user_id=UserId(UUID("00000000-0000-4000-8000-000000000011")),
    telegram_identity=ACTOR,
    display_name="Alex",
    terms_acceptance=TermsOfServiceAcceptance("1", NOW),
    privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("2", NOW),
)
CITY = CityCatalogEntry(
    CityId(UUID("00000000-0000-4000-8000-000000000022")),
    "RU",
    "Киров",
    "Кировская область",
)
TARGET = ListingId(UUID("00000000-0000-4000-8000-000000000033"))
DRAFT = ListingDraft(
    listing_id=TARGET,
    owner_user_id=UserId(UUID("00000000-0000-4000-8000-000000000044")),
    title="Camera",
    description="Blue digital camera",
    rental_terms="Return with battery",
    category=ListingCategory.PHOTO_VIDEO,
    price=RentalPrice(Decimal("0.00"), Currency.RUB, RentalPeriodUnit.DAY),
    location=ListingLocation(CITY.city_id, GeoPoint(Decimal("58.6"), Decimal("49.6"))),
    contact_preferences=ListingContactPreferences(
        ListingContactMode.IN_BOT_AND_DIRECT, share_phone=True
    ),
    photos=("opaque-file-1", "opaque-file-2"),
    created_at=NOW,
    updated_at=NOW + timedelta(hours=1),
)
LISTING = ModerationListing(DRAFT, ListingStatus.APPROVED, 2, 2, is_active=True)
CURRENT = DetailSnapshot(LISTING, CITY, duplicate_city_name=True)
SECRET = "private_runner_sentinel_991 +79995551122 58.600000"
STORE = run_path(str(Path(__file__).parents[1] / "identity" / "fake_rate_limits.py"))[
    "InMemoryRateLimitStore"
]


def _runner_module() -> ModuleType:
    return importlib.import_module("marketplace.discovery.infrastructure.detail_runner")


class _FakeSession:
    def __init__(
        self,
        *,
        fail_on: set[str] | None = None,
        cancel_on: str | None = None,
        cleanup_gate: asyncio.Event | None = None,
        cleanup_started: asyncio.Event | None = None,
    ) -> None:
        self._fail_on = set() if fail_on is None else set(fail_on)
        self._cancel_on = cancel_on
        self._cleanup_gate = cleanup_gate
        self._cleanup_started = cleanup_started
        self.events: list[str] = []
        self.statements: list[str] = []
        self._active = False
        self.closed = False

    def in_transaction(self) -> bool:
        return self._active

    async def begin(self) -> None:
        self.events.append("begin")
        if self._cancel_on == "begin":
            raise asyncio.CancelledError()
        if "begin" in self._fail_on:
            raise RuntimeError(f"begin leak {SECRET}")
        self._active = True

    async def execute(self, stmt: object) -> None:
        sql = str(stmt)
        self.statements.append(sql)
        if "READ ONLY" in sql:
            self.events.append("isolation")
            if self._cancel_on == "isolation":
                raise asyncio.CancelledError()
            if "isolation" in self._fail_on:
                raise RuntimeError(f"isolation leak {SECRET}")
        elif "search_path" in sql:
            self.events.append("search_path")
            if self._cancel_on == "search_path":
                raise asyncio.CancelledError()
            if "search_path" in self._fail_on:
                raise RuntimeError(f"search_path leak {SECRET}")

    async def rollback(self) -> None:
        self.events.append("rollback")
        if self._cleanup_started is not None:
            self._cleanup_started.set()
        if self._cleanup_gate is not None:
            await self._cleanup_gate.wait()
        self._active = False
        if "rollback" in self._fail_on:
            raise RuntimeError(f"rollback leak {SECRET}")

    async def close(self) -> None:
        self.events.append("close")
        self.closed = True
        if "close" in self._fail_on:
            raise RuntimeError(f"close leak {SECRET}")


class _SessionFactory:
    def __init__(self, maker: Callable[[], _FakeSession] | None = None) -> None:
        self._maker = _FakeSession if maker is None else maker
        self.sessions: list[_FakeSession] = []

    def __call__(self, *, autobegin: bool = True) -> AsyncSession:
        assert autobegin is False
        session = self._maker()
        self.sessions.append(session)
        return cast(AsyncSession, session)


class _RecordingAccess:
    def __init__(self, allowed: bool = True) -> None:
        self.allowed = allowed
        self.calls: list[tuple[UserId, ListingId]] = []

    async def may_view_detail(self, user_id: UserId, listing_id: ListingId) -> bool:
        self.calls.append((user_id, listing_id))
        return self.allowed


def _patch_repos(
    monkeypatch: pytest.MonkeyPatch,
    *,
    user: RegisteredUser | None = USER,
    snapshot: DetailSnapshot | None = CURRENT,
    fail_stage: str | None = None,
    cancel_stage: str | None = None,
) -> tuple[list[tuple[str, object]], list[Callable[[], datetime]]]:
    observed: list[tuple[str, object]] = []
    clocks: list[Callable[[], datetime]] = []

    async def fake_user(
        self: PostgresIdentityRepository, actor_id: TelegramUserId
    ) -> RegisteredUser | None:
        assert actor_id == ACTOR.telegram_user_id
        assert self._session.in_transaction()
        observed.append(("identity", self._session))
        clocks.append(self._clock)
        if cancel_stage == "identity":
            raise asyncio.CancelledError()
        if fail_stage == "identity":
            raise RuntimeError(f"identity leak {SECRET}")
        return user

    async def fake_fetch(
        self: PostgresListingDetailQuery, listing_id: ListingId
    ) -> DetailSnapshot | None:
        assert listing_id == TARGET
        assert self._session.in_transaction()
        observed.append(("query", self._session))
        if cancel_stage == "query":
            raise asyncio.CancelledError()
        if fail_stage == "query":
            raise RuntimeError(f"query leak {SECRET}")
        return snapshot

    monkeypatch.setattr(
        PostgresIdentityRepository, "get_by_telegram_user_id", fake_user
    )
    monkeypatch.setattr(PostgresListingDetailQuery, "fetch", fake_fetch)
    return observed, clocks


def test_runner_module_exposes_runner_and_registered_access() -> None:
    mod = _runner_module()
    access = mod.CurrentRegisteredDetailAccess()
    bad_user = cast(UserId, "bad")
    bad_listing = cast(ListingId, "bad")
    assert asyncio.run(access.may_view_detail(USER.user_id, TARGET)) is True
    assert asyncio.run(access.may_view_detail(bad_user, TARGET)) is False
    assert asyncio.run(access.may_view_detail(USER.user_id, bad_listing)) is False
    with pytest.raises(TypeError):
        mod.PostgresPublicDetailRunner(
            cast(async_sessionmaker[AsyncSession], "not-callable"),
            limits=PreventiveRateLimitService(STORE(lambda: NOW)),
            required_versions=VERSIONS,
        )


def test_invalid_inputs_and_quota_failures_never_open_session() -> None:
    mod = _runner_module()
    store = STORE(lambda: NOW)
    factory = _SessionFactory()
    runner = mod.PostgresPublicDetailRunner(
        cast(async_sessionmaker[AsyncSession], factory),
        limits=PreventiveRateLimitService(store),
        required_versions=VERSIONS,
    )

    bad_actor = cast(TrustedTelegramIdentity, 123)
    with pytest.raises(IdentityValidationError):
        asyncio.run(runner.execute(actor=bad_actor, listing_id=TARGET))
    with pytest.raises(ActorMismatchError):
        asyncio.run(
            runner.execute(
                actor=ACTOR,
                listing_id=TARGET,
                claimed_telegram_user_id=ACTOR.telegram_user_id.value + 1,
            )
        )
    bad_id = cast(ListingId, TARGET.value)
    with pytest.raises(ListingValidationError):
        asyncio.run(runner.execute(actor=ACTOR, listing_id=bad_id))
    assert not store.calls and not factory.sessions

    limiter = PreventiveRateLimitService(store)
    for _ in range(30):
        asyncio.run(limiter.enforce(actor=ACTOR, action=RateLimitAction.LISTING_DETAIL))
    with pytest.raises(RateLimitExceededError) as denied:
        asyncio.run(runner.execute(actor=ACTOR, listing_id=TARGET))
    assert denied.value.action is RateLimitAction.LISTING_DETAIL
    assert denied.value.limit == 30
    assert denied.value.retry_after_seconds == 60
    assert not factory.sessions

    outage_store = STORE(lambda: NOW)
    outage_store.unavailable = True
    outage_runner = mod.PostgresPublicDetailRunner(
        cast(async_sessionmaker[AsyncSession], factory),
        limits=PreventiveRateLimitService(outage_store),
        required_versions=VERSIONS,
    )
    with pytest.raises(RateLimiterUnavailableError) as outage:
        asyncio.run(outage_runner.execute(actor=ACTOR, listing_id=TARGET))
    assert type(outage.value) is RateLimiterUnavailableError
    assert outage.value.action is RateLimitAction.LISTING_DETAIL
    assert outage.value.__cause__ is None and outage.value.__context__ is None
    assert "secret" not in str(outage.value)
    assert not factory.sessions

    class _ChainedOutageStore:
        async def consume(
            self, *, key: str, max_requests: int, window_seconds: int
        ) -> object:
            try:
                raise RuntimeError(f"chained {SECRET}")
            except RuntimeError as exc:
                raise RateLimitBackendError(f"backend {SECRET}") from exc

    chained_runner = mod.PostgresPublicDetailRunner(
        cast(async_sessionmaker[AsyncSession], factory),
        limits=PreventiveRateLimitService(cast(RateLimitStore, _ChainedOutageStore())),
        required_versions=VERSIONS,
    )
    with pytest.raises(RateLimiterUnavailableError) as chained:
        asyncio.run(chained_runner.execute(actor=ACTOR, listing_id=TARGET))
    assert type(chained.value) is RateLimiterUnavailableError
    assert chained.value.action is RateLimitAction.LISTING_DETAIL
    assert chained.value.__cause__ is None and chained.value.__context__ is None
    assert SECRET not in str(chained.value) and SECRET not in repr(chained.value)
    assert not factory.sessions

    class _BrokenStore:
        async def consume(
            self, *, key: str, max_requests: int, window_seconds: int
        ) -> object:
            raise RuntimeError(f"limiter leak {SECRET}")

    broken_runner = mod.PostgresPublicDetailRunner(
        cast(async_sessionmaker[AsyncSession], factory),
        limits=PreventiveRateLimitService(cast(RateLimitStore, _BrokenStore())),
        required_versions=VERSIONS,
    )
    with pytest.raises(DetailUnavailableError) as broken:
        asyncio.run(broken_runner.execute(actor=ACTOR, listing_id=TARGET))
    assert broken.value.__cause__ is None and broken.value.__context__ is None
    assert SECRET not in str(broken.value)
    assert not factory.sessions


def test_lazy_single_read_only_transaction_for_actor_access_and_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _runner_module()
    observed, clocks = _patch_repos(monkeypatch)
    factory = _SessionFactory()
    access = _RecordingAccess(allowed=True)

    def clock() -> datetime:
        return NOW

    runner = mod.PostgresPublicDetailRunner(
        cast(async_sessionmaker[AsyncSession], factory),
        limits=PreventiveRateLimitService(STORE(clock)),
        required_versions=VERSIONS,
        access=access,
        clock=clock,
    )

    detail = asyncio.run(runner.execute(actor=ACTOR, listing_id=TARGET))
    assert detail is not None and detail.listing_id == TARGET
    assert detail.city_label == "Киров, Кировская область"
    assert detail.photo_positions == (0, 1)
    assert len(factory.sessions) == 1
    session = factory.sessions[0]
    assert session.statements == [
        "SET TRANSACTION ISOLATION LEVEL READ COMMITTED READ ONLY",
        "SET LOCAL search_path = ''",
    ]
    assert session.events == ["begin", "isolation", "search_path", "rollback", "close"]
    assert not session.in_transaction() and session.closed
    assert observed == [("identity", session), ("query", session)]
    assert clocks == [clock]
    assert access.calls == [(USER.user_id, TARGET)]

    _patch_repos(monkeypatch, snapshot=None)
    assert asyncio.run(runner.execute(actor=ACTOR, listing_id=TARGET)) is None
    assert len(factory.sessions) == 2
    assert factory.sessions[1].events[-2:] == ["rollback", "close"]


def test_injectable_access_and_auth_denials_cleanup_single_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _runner_module()
    observed, _ = _patch_repos(monkeypatch, user=USER)
    factory = _SessionFactory()
    access = _RecordingAccess(allowed=False)
    runner = mod.PostgresPublicDetailRunner(
        cast(async_sessionmaker[AsyncSession], factory),
        limits=PreventiveRateLimitService(STORE(lambda: NOW)),
        required_versions=VERSIONS,
        access=access,
    )
    with pytest.raises(AuthorizationDeniedError) as denied:
        asyncio.run(runner.execute(actor=ACTOR, listing_id=TARGET))
    assert type(denied.value) is AuthorizationDeniedError
    assert not isinstance(denied.value, DetailLegalRecordsRequiredError)
    assert denied.value.__cause__ is None and denied.value.__context__ is None
    assert access.calls == [(USER.user_id, TARGET)]
    assert [stage for stage, _ in observed] == ["identity"]
    assert len(factory.sessions) == 1
    assert factory.sessions[0].events[-2:] == ["rollback", "close"]

    for bad_user, expected in (
        (None, UnregisteredUserError),
        (replace(USER, terms_acceptance=None), DetailLegalRecordsRequiredError),
    ):
        observed_bad, _ = _patch_repos(monkeypatch, user=bad_user)
        bad_factory = _SessionFactory()
        bad_access = _RecordingAccess(allowed=True)
        bad_runner = mod.PostgresPublicDetailRunner(
            cast(async_sessionmaker[AsyncSession], bad_factory),
            limits=PreventiveRateLimitService(STORE(lambda: NOW)),
            required_versions=VERSIONS,
            access=bad_access,
        )
        with pytest.raises(expected) as caught:
            asyncio.run(bad_runner.execute(actor=ACTOR, listing_id=TARGET))
        assert type(caught.value) is expected
        assert not bad_access.calls
        assert [stage for stage, _ in observed_bad] == ["identity"]
        assert len(bad_factory.sessions) == 1
        assert bad_factory.sessions[0].events[-2:] == ["rollback", "close"]


@pytest.mark.parametrize(
    ("fail_on", "expected_events"),
    [
        ({"begin"}, ["begin", "close"]),
        ({"isolation"}, ["begin", "isolation", "rollback", "close"]),
        ({"search_path"}, ["begin", "isolation", "search_path", "rollback", "close"]),
        (
            {"search_path", "rollback", "close"},
            ["begin", "isolation", "search_path", "rollback", "close"],
        ),
    ],
)
def test_init_failure_cleans_up_partial_session_and_sanitizes(
    fail_on: set[str],
    expected_events: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _runner_module()
    observed, _ = _patch_repos(monkeypatch)
    factory = _SessionFactory(lambda: _FakeSession(fail_on=fail_on))
    runner = mod.PostgresPublicDetailRunner(
        cast(async_sessionmaker[AsyncSession], factory),
        limits=PreventiveRateLimitService(STORE(lambda: NOW)),
        required_versions=VERSIONS,
    )
    msg = "Listing detail unavailable"
    with pytest.raises(DetailUnavailableError, match=msg) as caught:
        asyncio.run(runner.execute(actor=ACTOR, listing_id=TARGET))
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert SECRET not in str(caught.value) and SECRET not in repr(caught.value)
    assert not observed and len(factory.sessions) == 1
    session = factory.sessions[0]
    assert session.closed and not session.in_transaction()
    assert session.events == expected_events


@pytest.mark.parametrize("fail_on", [{"rollback"}, {"close"}, {"rollback", "close"}])
def test_cleanup_failure_after_success_closes_and_sanitizes(
    fail_on: set[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _runner_module()
    _patch_repos(monkeypatch)
    factory = _SessionFactory(lambda: _FakeSession(fail_on=fail_on))
    runner = mod.PostgresPublicDetailRunner(
        cast(async_sessionmaker[AsyncSession], factory),
        limits=PreventiveRateLimitService(STORE(lambda: NOW)),
        required_versions=VERSIONS,
    )
    msg = "Listing detail unavailable"
    with pytest.raises(DetailUnavailableError, match=msg) as caught:
        asyncio.run(runner.execute(actor=ACTOR, listing_id=TARGET))
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert SECRET not in str(caught.value) and SECRET not in repr(caught.value)
    assert len(factory.sessions) == 1
    assert factory.sessions[0].events[-2:] == ["rollback", "close"]


def test_cleanup_failure_does_not_mask_original_application_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _runner_module()
    _patch_repos(monkeypatch, user=None)
    factory = _SessionFactory(lambda: _FakeSession(fail_on={"rollback", "close"}))
    runner = mod.PostgresPublicDetailRunner(
        cast(async_sessionmaker[AsyncSession], factory),
        limits=PreventiveRateLimitService(STORE(lambda: NOW)),
        required_versions=VERSIONS,
    )
    with pytest.raises(UnregisteredUserError) as caught:
        asyncio.run(runner.execute(actor=ACTOR, listing_id=TARGET))
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert SECRET not in str(caught.value)
    assert len(factory.sessions) == 1
    assert factory.sessions[0].events[-2:] == ["rollback", "close"]


@pytest.mark.parametrize("stage", ["begin", "search_path", "identity", "query"])
def test_cancellation_propagates_and_runs_session_cleanup(
    stage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _runner_module()
    repo_cancel = stage if stage in ("identity", "query") else None
    init_cancel = stage if stage in ("begin", "search_path") else None
    _patch_repos(monkeypatch, cancel_stage=repo_cancel)
    factory = _SessionFactory(lambda: _FakeSession(cancel_on=init_cancel))
    runner = mod.PostgresPublicDetailRunner(
        cast(async_sessionmaker[AsyncSession], factory),
        limits=PreventiveRateLimitService(STORE(lambda: NOW)),
        required_versions=VERSIONS,
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runner.execute(actor=ACTOR, listing_id=TARGET))
    assert len(factory.sessions) == 1
    session = factory.sessions[0]
    assert session.closed and not session.in_transaction()
    if stage == "begin":
        assert session.events == ["begin", "close"]
    else:
        assert session.events[-2:] == ["rollback", "close"]


def test_cancellation_during_cleanup_still_finishes_rollback_and_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _runner_module()
    _patch_repos(monkeypatch)

    async def exercise() -> _FakeSession:
        gate = asyncio.Event()
        started = asyncio.Event()
        factory = _SessionFactory(
            lambda: _FakeSession(cleanup_gate=gate, cleanup_started=started)
        )
        runner = mod.PostgresPublicDetailRunner(
            cast(async_sessionmaker[AsyncSession], factory),
            limits=PreventiveRateLimitService(STORE(lambda: NOW)),
            required_versions=VERSIONS,
        )
        task = asyncio.create_task(runner.execute(actor=ACTOR, listing_id=TARGET))
        await asyncio.wait_for(started.wait(), timeout=2.0)
        task.cancel()
        await asyncio.sleep(0)
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(factory.sessions) == 1
        return factory.sessions[0]

    session = asyncio.run(exercise())
    assert session.closed and not session.in_transaction()
    assert session.events == ["begin", "isolation", "search_path", "rollback", "close"]


@pytest.mark.parametrize("stage", ["access", "query"])
@pytest.mark.parametrize("kind", ["exceeded", "unavailable"])
def test_downstream_quota_shaped_error_is_sanitized_and_cleans_up(
    stage: str, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _runner_module()
    _patch_repos(monkeypatch)
    injected: Exception = (
        RateLimitExceededError(
            RateLimitAction.LISTING_DETAIL, retry_after_seconds=60, limit=30
        )
        if kind == "exceeded"
        else RateLimiterUnavailableError(RateLimitAction.LISTING_DETAIL)
    )
    access = _RecordingAccess(allowed=True)
    if stage == "access":

        async def spoof_access(user_id: UserId, listing_id: ListingId) -> bool:
            raise injected

        monkeypatch.setattr(access, "may_view_detail", spoof_access)
    else:

        async def spoof_fetch(
            self: PostgresListingDetailQuery, listing_id: ListingId
        ) -> DetailSnapshot | None:
            raise injected

        monkeypatch.setattr(PostgresListingDetailQuery, "fetch", spoof_fetch)

    factory = _SessionFactory()
    runner = mod.PostgresPublicDetailRunner(
        cast(async_sessionmaker[AsyncSession], factory),
        limits=PreventiveRateLimitService(STORE(lambda: NOW)),
        required_versions=VERSIONS,
        access=access,
    )
    with pytest.raises(DetailUnavailableError) as caught:
        asyncio.run(runner.execute(actor=ACTOR, listing_id=TARGET))
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert len(factory.sessions) == 1
    assert factory.sessions[0].events[-2:] == ["rollback", "close"]
