"""Slice 2 RED tests for transactional async saved-search in-memory test support.

These tests verify the single-event-loop transactional test fixture contract in
tests/discovery/in_memory.py (shared committed state, snapshot isolation, atomic
pre-publish authoritative rechecks, merge-on-commit, single-rollback cleanup,
cancellation, and ambiguous commit outcomes). They establish no PostgreSQL
concurrency guarantees.
"""

import asyncio
import importlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from types import TracebackType
from typing import Protocol, cast
from uuid import UUID

import pytest

from marketplace.discovery.application.catalog import CityCatalogPort
from marketplace.discovery.application.saved_search_ports import (
    ConcurrentSavedSearchUpdateError,
    SavedSearchAccessDeniedError,
    SavedSearchAccessPolicy,
    SavedSearchCityNames,
    SavedSearchLegalRecordsRequiredError,
    SavedSearchRepository,
    SavedSearchUnavailableError,
    SavedSearchUnitOfWork,
    SavedSearchUnitOfWorkFactory,
    SavedSearchView,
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
    GeoPoint,
    InactiveCityError,
    UnknownCityError,
)
from marketplace.discovery.domain.radius_matching import RadiusFilter
from marketplace.discovery.domain.saved_search import (
    DuplicateSavedSearchError,
    SavedSearch,
    SavedSearchCriteria,
    SavedSearchId,
    SavedSearchQuotaExceededError,
    SavedSearchRadiusNotAuthorizedError,
    SavedSearchValidationError,
    SavedSearchValidity,
)
from marketplace.identity.application.ports import (
    IdentityLookup,
    UnregisteredUserError,
)
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit

_IN_MEMORY_EXPORTS: dict[str, object] = run_path(
    str(Path(__file__).with_name("in_memory.py"))
)

CREATED_AT = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
LATER_AT = CREATED_AT + timedelta(minutes=5)
REQUIRED_LEGAL = RequiredLegalVersions(
    terms_version="2026-01",
    privacy_notice_version="2026-01",
)

OWNER_A_TG = TelegramUserId(1001)
OWNER_B_TG = TelegramUserId(1002)
OWNER_A_ACTOR = TrustedTelegramIdentity(OWNER_A_TG, "owner_a")
OWNER_B_ACTOR = TrustedTelegramIdentity(OWNER_B_TG, "owner_b")
OWNER_A_ID = UserId(UUID(int=101))
OWNER_B_ID = UserId(UUID(int=102))

CITY_ACTIVE_ID = CityId(UUID(int=201))
CITY_TARGET_ID = CityId(UUID(int=202))
CITY_RETIRED_ID = CityId(UUID(int=203))
CITY_ACTIVE = CityCatalogEntry(CITY_ACTIVE_ID, "RU", "Казань", "Татарстан")
CITY_TARGET = CityCatalogEntry(CITY_TARGET_ID, "RU", "Москва", "Москва")
CITY_RETIRED = CityCatalogEntry(
    CITY_RETIRED_ID,
    "RU",
    "Старый город",
    "Регион",
    status=CityStatus.RETIRED,
)


class _SavedSearchStoreContract(Protocol):
    users: dict[TelegramUserId, RegisteredUser]
    access_by_user: dict[UserId, bool]
    cities: dict[CityId, CityCatalogEntry]
    saved_searches: dict[SavedSearchId, SavedSearch]
    required_legal_versions: RequiredLegalVersions | None


class _SavedSearchUowContract(SavedSearchUnitOfWork, Protocol):
    commits: int
    rollbacks: int
    active: bool
    partial_init_cleaned: bool


class _StoreConstructor(Protocol):
    def __call__(
        self,
        *,
        users: dict[TelegramUserId, RegisteredUser] | None = None,
        access_by_user: dict[UserId, bool] | None = None,
        cities: dict[CityId, CityCatalogEntry] | None = None,
        saved_searches: dict[SavedSearchId, SavedSearch] | None = None,
        required_legal_versions: RequiredLegalVersions | None = None,
    ) -> _SavedSearchStoreContract: ...


class _UowConstructor(Protocol):
    def __call__(
        self,
        store: _SavedSearchStoreContract,
        *,
        before_add: Callable[[], Awaitable[None]] | None = None,
        before_commit: Callable[[], Awaitable[None]] | None = None,
        fail_on_enter: BaseException | None = None,
        fail_on_add: BaseException | None = None,
        fail_on_commit: BaseException | None = None,
        ambiguous_commit_error: BaseException | None = None,
        ambiguous_commit_persists: bool = False,
        fail_on_rollback: BaseException | None = None,
        fail_on_exit: BaseException | None = None,
    ) -> _SavedSearchUowContract: ...


def _require_store_cls() -> _StoreConstructor:
    cls = _IN_MEMORY_EXPORTS.get("InMemorySavedSearchStore")
    assert isinstance(cls, type), (
        "tests/discovery/in_memory.py must define InMemorySavedSearchStore"
    )
    return cast(_StoreConstructor, cls)


def _require_uow_cls() -> _UowConstructor:
    cls = _IN_MEMORY_EXPORTS.get("InMemorySavedSearchUnitOfWork")
    assert isinstance(cls, type), (
        "tests/discovery/in_memory.py must define InMemorySavedSearchUnitOfWork"
    )
    return cast(_UowConstructor, cls)


def _sid(number: int) -> SavedSearchId:
    return SavedSearchId(UUID(int=5000 + number))


def _make_user(
    user_id: UserId,
    actor: TrustedTelegramIdentity,
    *,
    terms_version: str | None = REQUIRED_LEGAL.terms_version,
    privacy_version: str | None = REQUIRED_LEGAL.privacy_notice_version,
) -> RegisteredUser:
    terms = (
        None
        if terms_version is None
        else TermsOfServiceAcceptance(terms_version, CREATED_AT)
    )
    privacy = (
        None
        if privacy_version is None
        else PrivacyNoticeAcknowledgment(privacy_version, CREATED_AT)
    )
    return RegisteredUser(
        user_id=user_id,
        telegram_identity=actor,
        display_name="Owner",
        terms_acceptance=terms,
        privacy_notice_acknowledgment=privacy,
    )


def _make_saved(
    number: int,
    *,
    owner_user_id: UserId = OWNER_A_ID,
    keyword: str | None = None,
    city_id: CityId | None = None,
    name: str | None = None,
    removed_at: datetime | None = None,
) -> SavedSearch:
    criteria = SavedSearchCriteria(
        keyword=None if keyword is None else KeywordFilter(keyword),
        city_id=city_id,
    )
    if removed_at is None:
        return SavedSearch.create(
            saved_search_id=_sid(number),
            owner_user_id=owner_user_id,
            criteria=criteria,
            created_at=CREATED_AT,
            name=name,
        )
    return SavedSearch.restore(
        saved_search_id=_sid(number),
        owner_user_id=owner_user_id,
        criteria=criteria,
        name=name,
        alerts_enabled=False,
        created_at=CREATED_AT,
        updated_at=removed_at,
        removed_at=removed_at,
    )


def _make_store(
    *,
    saved_searches: tuple[SavedSearch, ...] = (),
) -> _SavedSearchStoreContract:
    store_cls = _require_store_cls()
    return store_cls(
        users={
            OWNER_A_TG: _make_user(OWNER_A_ID, OWNER_A_ACTOR),
            OWNER_B_TG: _make_user(OWNER_B_ID, OWNER_B_ACTOR),
        },
        access_by_user={OWNER_A_ID: True, OWNER_B_ID: True},
        cities={
            CITY_ACTIVE_ID: CITY_ACTIVE,
            CITY_TARGET_ID: CITY_TARGET,
            CITY_RETIRED_ID: CITY_RETIRED,
        },
        saved_searches={rec.saved_search_id: rec for rec in saved_searches},
        required_legal_versions=REQUIRED_LEGAL,
    )


async def _observe_and_stage(
    uow: _SavedSearchUowContract,
    *,
    actor: TrustedTelegramIdentity,
    owner_user_id: UserId,
    candidate: SavedSearch,
) -> tuple[SavedSearch, ...]:
    user = await uow.identity_lookup.get_by_telegram_user_id(actor.telegram_user_id)
    assert user is not None
    assert await uow.access_policy.can_create_saved_search(owner_user_id) is True
    if candidate.criteria.city_id is not None:
        city = await uow.city_catalog.get_by_id(candidate.criteria.city_id)
        assert city is not None
        await uow.city_catalog.list_active()
    existing = await uow.saved_searches.list_active_by_owner(owner_user_id)
    await uow.saved_searches.add(candidate)
    return existing


def test_in_memory_fixture_exposes_saved_search_store_and_uow_contracts() -> None:
    store = _make_store()
    uow = _require_uow_cls()(store)
    assert uow.commits == 0
    assert uow.rollbacks == 0
    assert uow.active is False

    async def scenario() -> None:
        with pytest.raises(RuntimeError):
            await uow.saved_searches.list_active_by_owner(OWNER_A_ID)
        with pytest.raises(RuntimeError):
            await uow.commit()
        with pytest.raises(RuntimeError):
            await uow.rollback()

    asyncio.run(scenario())


def test_independent_uows_isolate_staged_writes_until_commit() -> None:
    store = _make_store()
    uow_cls = _require_uow_cls()
    candidate = _make_saved(1, keyword="студия", city_id=CITY_ACTIVE_ID)

    async def scenario() -> None:
        uow_a = uow_cls(store)
        async with uow_a:
            existing = await _observe_and_stage(
                uow_a,
                actor=OWNER_A_ACTOR,
                owner_user_id=OWNER_A_ID,
                candidate=candidate,
            )
            assert existing == ()
            async with uow_cls(store) as reader_before:
                before = await reader_before.saved_searches.list_active_by_owner(
                    OWNER_A_ID
                )
                assert before == ()
            await uow_a.commit()

        assert uow_a.commits == 1
        assert uow_a.rollbacks == 0
        async with uow_cls(store) as reader_after:
            after = await reader_after.saved_searches.list_active_by_owner(OWNER_A_ID)
            assert after == (candidate,)

    asyncio.run(scenario())


def test_commit_merges_independent_cross_owner_inserts_without_overwriting() -> None:
    store = _make_store()
    uow_cls = _require_uow_cls()
    rec_a = _make_saved(10, owner_user_id=OWNER_A_ID, keyword="балкон тихий")
    rec_b = _make_saved(11, owner_user_id=OWNER_B_ID, keyword="тихий балкон")

    async def scenario() -> None:
        a_ready = asyncio.Event()
        release_a = asyncio.Event()

        async def pause_a() -> None:
            a_ready.set()
            await release_a.wait()

        uow_a = uow_cls(store, before_commit=pause_a)
        uow_b = uow_cls(store)

        async def run_a() -> None:
            async with uow_a:
                await _observe_and_stage(
                    uow_a,
                    actor=OWNER_A_ACTOR,
                    owner_user_id=OWNER_A_ID,
                    candidate=rec_a,
                )
                await uow_a.commit()

        async def run_b() -> None:
            await a_ready.wait()
            async with uow_b:
                await _observe_and_stage(
                    uow_b,
                    actor=OWNER_B_ACTOR,
                    owner_user_id=OWNER_B_ID,
                    candidate=rec_b,
                )
                await uow_b.commit()
            release_a.set()

        task_a = asyncio.create_task(run_a())
        task_b = asyncio.create_task(run_b())
        await asyncio.gather(task_a, task_b)

        assert uow_a.commits == 1
        assert uow_b.commits == 1
        assert set(store.saved_searches) == {
            rec_a.saved_search_id,
            rec_b.saved_search_id,
        }

    asyncio.run(scenario())


def test_concurrent_quota_race_allows_only_tenth_active_record() -> None:
    seeded = (
        *(_make_saved(i, keyword=f"слово{i}") for i in range(1, 9)),
        _make_saved(9, city_id=CITY_RETIRED_ID, name="Устаревший"),
    )
    store = _make_store(saved_searches=seeded)
    uow_cls = _require_uow_cls()
    cand_1 = _make_saved(10, keyword="десятый")
    cand_2 = _make_saved(11, keyword="одиннадцатый")

    async def scenario() -> None:
        u1_at_commit = asyncio.Event()
        u2_at_commit = asyncio.Event()
        release_u1 = asyncio.Event()
        release_u2 = asyncio.Event()

        async def wait_u1() -> None:
            u1_at_commit.set()
            await release_u1.wait()

        async def wait_u2() -> None:
            u2_at_commit.set()
            await release_u2.wait()

        uow_1 = uow_cls(store, before_commit=wait_u1)
        uow_2 = uow_cls(store, before_commit=wait_u2)

        async def run_u1() -> None:
            async with uow_1:
                existing = await _observe_and_stage(
                    uow_1,
                    actor=OWNER_A_ACTOR,
                    owner_user_id=OWNER_A_ID,
                    candidate=cand_1,
                )
                assert len(existing) == 9
                await uow_1.commit()

        async def run_u2() -> None:
            await u1_at_commit.wait()
            async with uow_2:
                existing = await _observe_and_stage(
                    uow_2,
                    actor=OWNER_A_ACTOR,
                    owner_user_id=OWNER_A_ID,
                    candidate=cand_2,
                )
                assert len(existing) == 9
                await uow_2.commit()

        t1 = asyncio.create_task(run_u1())
        t2 = asyncio.create_task(run_u2())
        await u2_at_commit.wait()
        release_u1.set()
        await t1
        release_u2.set()
        with pytest.raises(SavedSearchQuotaExceededError):
            await t2

        assert uow_1.commits == 1
        assert uow_2.commits == 0
        assert uow_2.rollbacks == 1
        active_owned = [
            rec
            for rec in store.saved_searches.values()
            if rec.owner_user_id == OWNER_A_ID and not rec.is_removed
        ]
        assert len(active_owned) == 10
        assert cand_1.saved_search_id in store.saved_searches
        assert cand_2.saved_search_id not in store.saved_searches

    asyncio.run(scenario())


def test_concurrent_equivalent_criteria_race_allows_single_winner() -> None:
    store = _make_store()
    uow_cls = _require_uow_cls()
    cand_1 = _make_saved(20, keyword="балкон тихий", name="Первый")
    cand_2 = _make_saved(21, keyword="тихий балкон", name="Второй")

    async def scenario() -> None:
        u1_at_commit = asyncio.Event()
        u2_at_commit = asyncio.Event()
        release_u1 = asyncio.Event()
        release_u2 = asyncio.Event()

        async def wait_u1() -> None:
            u1_at_commit.set()
            await release_u1.wait()

        async def wait_u2() -> None:
            u2_at_commit.set()
            await release_u2.wait()

        uow_1 = uow_cls(store, before_commit=wait_u1)
        uow_2 = uow_cls(store, before_commit=wait_u2)

        async def run_u1() -> None:
            async with uow_1:
                await _observe_and_stage(
                    uow_1,
                    actor=OWNER_A_ACTOR,
                    owner_user_id=OWNER_A_ID,
                    candidate=cand_1,
                )
                await uow_1.commit()

        async def run_u2() -> None:
            await u1_at_commit.wait()
            async with uow_2:
                await _observe_and_stage(
                    uow_2,
                    actor=OWNER_A_ACTOR,
                    owner_user_id=OWNER_A_ID,
                    candidate=cand_2,
                )
                await uow_2.commit()

        t1 = asyncio.create_task(run_u1())
        t2 = asyncio.create_task(run_u2())
        await u2_at_commit.wait()
        release_u1.set()
        await t1
        release_u2.set()
        with pytest.raises(DuplicateSavedSearchError):
            await t2

        assert uow_1.commits == 1
        assert uow_2.commits == 0
        assert uow_2.rollbacks == 1
        assert set(store.saved_searches) == {cand_1.saved_search_id}

    asyncio.run(scenario())


def test_duplicate_precedence_over_quota_at_ten_active_records() -> None:
    seeded = tuple(_make_saved(i, keyword=f"поиск{i}") for i in range(1, 10))
    store = _make_store(saved_searches=seeded)
    uow_cls = _require_uow_cls()
    cand_1 = _make_saved(30, keyword="студия центр")
    cand_2 = _make_saved(31, keyword="центр студия")

    async def scenario() -> None:
        u2_staged = asyncio.Event()
        release_u2 = asyncio.Event()

        async def wait_u2() -> None:
            u2_staged.set()
            await release_u2.wait()

        uow_1 = uow_cls(store)
        uow_2 = uow_cls(store, before_commit=wait_u2)

        async def run_u2() -> None:
            async with uow_2:
                await _observe_and_stage(
                    uow_2,
                    actor=OWNER_A_ACTOR,
                    owner_user_id=OWNER_A_ID,
                    candidate=cand_2,
                )
                await uow_2.commit()

        t2 = asyncio.create_task(run_u2())
        await u2_staged.wait()
        async with uow_1:
            await _observe_and_stage(
                uow_1,
                actor=OWNER_A_ACTOR,
                owner_user_id=OWNER_A_ID,
                candidate=cand_1,
            )
            await uow_1.commit()
        release_u2.set()

        with pytest.raises(DuplicateSavedSearchError):
            await t2
        assert uow_2.rollbacks == 1

    asyncio.run(scenario())


def test_logically_removed_record_releases_quota_and_duplicate_slot() -> None:
    removed = _make_saved(40, keyword="балкон", removed_at=LATER_AT)
    active_nine = tuple(_make_saved(i, keyword=f"тема{i}") for i in range(1, 10))
    store = _make_store(saved_searches=(*active_nine, removed))
    uow_cls = _require_uow_cls()
    recreated = _make_saved(41, keyword="балкон")

    async def scenario() -> None:
        uow = uow_cls(store)
        async with uow:
            existing = await _observe_and_stage(
                uow,
                actor=OWNER_A_ACTOR,
                owner_user_id=OWNER_A_ID,
                candidate=recreated,
            )
            assert len(existing) == 9
            assert removed not in existing
            await uow.commit()

        assert uow.commits == 1
        assert removed.saved_search_id in store.saved_searches
        assert recreated.saved_search_id in store.saved_searches

    asyncio.run(scenario())


def test_concurrent_saved_search_id_collision_rejects_without_overwriting() -> None:
    store = _make_store()
    uow_cls = _require_uow_cls()
    first = _make_saved(50, owner_user_id=OWNER_A_ID, keyword="первый")
    colliding = _make_saved(50, owner_user_id=OWNER_B_ID, keyword="второй")

    async def scenario() -> None:
        u2_staged = asyncio.Event()
        release_u2 = asyncio.Event()

        async def wait_u2() -> None:
            u2_staged.set()
            await release_u2.wait()

        uow_1 = uow_cls(store)
        uow_2 = uow_cls(store, before_commit=wait_u2)

        async def run_u2() -> None:
            async with uow_2:
                await _observe_and_stage(
                    uow_2,
                    actor=OWNER_B_ACTOR,
                    owner_user_id=OWNER_B_ID,
                    candidate=colliding,
                )
                await uow_2.commit()

        t2 = asyncio.create_task(run_u2())
        await u2_staged.wait()
        async with uow_1:
            await _observe_and_stage(
                uow_1,
                actor=OWNER_A_ACTOR,
                owner_user_id=OWNER_A_ID,
                candidate=first,
            )
            await uow_1.commit()
        release_u2.set()

        with pytest.raises(ConcurrentSavedSearchUpdateError):
            await t2
        assert uow_2.rollbacks == 1
        assert store.saved_searches[first.saved_search_id] == first

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "drift_kind",
    [
        "user_removed",
        "user_rebound",
        "legal_outdated",
        "access_revoked",
        "city_retired",
        "city_merged",
        "city_removed",
    ],
)
def test_commit_rechecks_authoritative_actor_legal_access_and_city_drift(
    drift_kind: str,
) -> None:
    store = _make_store()
    uow_cls = _require_uow_cls()
    candidate = _make_saved(60, keyword="квартира", city_id=CITY_ACTIVE_ID)

    async def scenario() -> None:
        staged = asyncio.Event()
        release = asyncio.Event()

        async def pause() -> None:
            staged.set()
            await release.wait()

        uow = uow_cls(store, before_commit=pause)

        async def worker() -> None:
            async with uow:
                await _observe_and_stage(
                    uow,
                    actor=OWNER_A_ACTOR,
                    owner_user_id=OWNER_A_ID,
                    candidate=candidate,
                )
                await uow.commit()

        task = asyncio.create_task(worker())
        await staged.wait()
        _apply_store_drift(store, drift_kind)
        release.set()

        with pytest.raises(ConcurrentSavedSearchUpdateError):
            await task
        assert uow.commits == 0
        assert uow.rollbacks == 1
        assert candidate.saved_search_id not in store.saved_searches

    asyncio.run(scenario())


def test_failed_enter_cleans_partial_init_without_rollback() -> None:
    store = _make_store()
    uow = _require_uow_cls()(store, fail_on_enter=RuntimeError("enter-boom"))

    async def scenario() -> None:
        with pytest.raises(RuntimeError, match="enter-boom"):
            async with uow:
                pass

    asyncio.run(scenario())
    assert uow.active is False
    assert uow.partial_init_cleaned is True
    assert uow.commits == 0
    assert uow.rollbacks == 0
    assert store.saved_searches == {}


def test_explicit_rollback_and_exit_avoid_double_rollback_and_allow_retry() -> None:
    store = _make_store()
    uow_cls = _require_uow_cls()
    candidate = _make_saved(70, keyword="парк")

    async def scenario() -> None:
        uow = uow_cls(store)
        async with uow:
            await _observe_and_stage(
                uow,
                actor=OWNER_A_ACTOR,
                owner_user_id=OWNER_A_ID,
                candidate=candidate,
            )
            await uow.rollback()
            await uow.rollback()

        assert uow.commits == 0
        assert uow.rollbacks == 1
        assert store.saved_searches == {}

        retry = uow_cls(store)
        async with retry:
            await _observe_and_stage(
                retry,
                actor=OWNER_A_ACTOR,
                owner_user_id=OWNER_A_ID,
                candidate=candidate,
            )
            await retry.commit()
        assert retry.commits == 1
        assert retry.rollbacks == 0
        assert store.saved_searches == {candidate.saved_search_id: candidate}

    asyncio.run(scenario())


def test_precommit_cancellation_rolls_back_once_and_preserves_state() -> None:
    store = _make_store()
    uow_cls = _require_uow_cls()
    candidate = _make_saved(75, keyword="метро")

    async def scenario() -> None:
        at_commit = asyncio.Event()
        never_released = asyncio.Event()

        async def wait_forever() -> None:
            at_commit.set()
            await never_released.wait()

        uow = uow_cls(store, before_commit=wait_forever)

        async def worker() -> None:
            async with uow:
                await _observe_and_stage(
                    uow,
                    actor=OWNER_A_ACTOR,
                    owner_user_id=OWNER_A_ID,
                    candidate=candidate,
                )
                await uow.commit()

        task = asyncio.create_task(worker())
        await at_commit.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert uow.commits == 0
        assert uow.rollbacks == 1
        assert store.saved_searches == {}

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("exit_error", "expected_type"),
    [
        (RuntimeError("close-boom"), RuntimeError),
        (asyncio.CancelledError(), asyncio.CancelledError),
    ],
)
def test_post_commit_exit_failure_or_cancel_preserves_committed_record(
    exit_error: BaseException, expected_type: type[BaseException]
) -> None:
    store = _make_store()
    uow = _require_uow_cls()(store, fail_on_exit=exit_error)
    candidate = _make_saved(80, keyword="лофт")

    async def scenario() -> None:
        with pytest.raises(expected_type):
            async with uow:
                await _observe_and_stage(
                    uow,
                    actor=OWNER_A_ACTOR,
                    owner_user_id=OWNER_A_ID,
                    candidate=candidate,
                )
                await uow.commit()

    asyncio.run(scenario())
    assert uow.commits == 1
    assert uow.rollbacks == 0
    assert store.saved_searches == {candidate.saved_search_id: candidate}


@pytest.mark.parametrize("persists", [True, False])
def test_ambiguous_commit_outcome_does_not_claim_rollback(persists: bool) -> None:
    store = _make_store()
    uow = _require_uow_cls()(
        store,
        ambiguous_commit_error=RuntimeError("ambiguous-transport-loss"),
        ambiguous_commit_persists=persists,
    )
    candidate = _make_saved(85, keyword="вид")

    async def scenario() -> None:
        with pytest.raises(RuntimeError, match="ambiguous-transport-loss"):
            async with uow:
                await _observe_and_stage(
                    uow,
                    actor=OWNER_A_ACTOR,
                    owner_user_id=OWNER_A_ID,
                    candidate=candidate,
                )
                await uow.commit()

    asyncio.run(scenario())
    assert uow.commits == 0
    assert uow.rollbacks == 0
    if persists:
        assert store.saved_searches == {candidate.saved_search_id: candidate}
    else:
        assert store.saved_searches == {}


def test_definitive_commit_failure_rolls_back_once_and_preserves_state() -> None:
    store = _make_store()
    uow = _require_uow_cls()(
        store, fail_on_commit=ConcurrentSavedSearchUpdateError("injected-conflict")
    )
    candidate = _make_saved(88, keyword="балкон")

    async def scenario() -> None:
        with pytest.raises(ConcurrentSavedSearchUpdateError, match="injected-conflict"):
            async with uow:
                await _observe_and_stage(
                    uow,
                    actor=OWNER_A_ACTOR,
                    owner_user_id=OWNER_A_ID,
                    candidate=candidate,
                )
                await uow.commit()

    asyncio.run(scenario())
    assert uow.commits == 0
    assert uow.rollbacks == 1
    assert store.saved_searches == {}


def test_rollback_failure_still_prevents_double_rollback_on_exit() -> None:
    store = _make_store()
    uow = _require_uow_cls()(store, fail_on_rollback=RuntimeError("rollback-boom"))
    candidate = _make_saved(90, keyword="двор")

    async def scenario() -> None:
        with pytest.raises(RuntimeError, match="rollback-boom"):
            async with uow:
                await _observe_and_stage(
                    uow,
                    actor=OWNER_A_ACTOR,
                    owner_user_id=OWNER_A_ID,
                    candidate=candidate,
                )
                await uow.rollback()

    asyncio.run(scenario())
    assert uow.commits == 0
    assert uow.rollbacks == 1
    assert store.saved_searches == {}


# ---------------------------------------------------------------------------
# Slice 3 RED: Service construction & settled authorization pipeline
# ---------------------------------------------------------------------------


class _SavedSearchServiceContract(Protocol):
    async def create_saved_search(
        self,
        *,
        actor: TrustedTelegramIdentity,
        criteria: SearchCriteria,
        name: str | None = None,
    ) -> SavedSearchView: ...


class _SavedSearchServiceConstructor(Protocol):
    def __call__(
        self,
        uow_factory: SavedSearchUnitOfWorkFactory,
        *,
        required_legal_versions: RequiredLegalVersions,
        clock: Callable[[], datetime],
        id_generator: Callable[[], SavedSearchId],
    ) -> _SavedSearchServiceContract: ...


@dataclass(frozen=True)
class _ActorSub(TrustedTelegramIdentity):
    pass


@dataclass(frozen=True)
class _LegalVersionsSub(RequiredLegalVersions):
    pass


@dataclass(frozen=True)
class _RegisteredUserSub(RegisteredUser):
    pass


def _require_service_cls() -> _SavedSearchServiceConstructor:
    module_name = "marketplace.discovery.application.saved_search_service"
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name == module_name:
            pytest.fail(f"{module_name} must exist and define SavedSearchService")
        raise
    cls = getattr(module, "SavedSearchService", None)
    assert isinstance(cls, type), f"{module_name} must define SavedSearchService"
    return cast(_SavedSearchServiceConstructor, cls)


class _SentinelUnset:
    pass


_UNSET = _SentinelUnset()


class _SpyIdentityLookup(IdentityLookup):
    def __init__(
        self,
        inner: IdentityLookup,
        *,
        override_return: object = _UNSET,
        raise_error: BaseException | None = None,
    ) -> None:
        self._inner = inner
        self._override_return = override_return
        self._raise_error = raise_error
        self.calls = 0

    async def get_by_telegram_user_id(
        self, telegram_user_id: TelegramUserId, /
    ) -> RegisteredUser | None:
        self.calls += 1
        if self._raise_error is not None:
            raise self._raise_error
        if self._override_return is not _UNSET:
            return cast(RegisteredUser | None, self._override_return)
        return await self._inner.get_by_telegram_user_id(telegram_user_id)


class _SpyAccessPolicy(SavedSearchAccessPolicy):
    async def can_read_saved_searches(self, user_id: UserId) -> bool:
        raise AssertionError("Creation requested read permission")

    def __init__(
        self,
        inner: SavedSearchAccessPolicy,
        *,
        override_return: object = _UNSET,
        raise_error: BaseException | None = None,
    ) -> None:
        self._inner = inner
        self._override_return = override_return
        self._raise_error = raise_error
        self.calls = 0

    async def can_create_saved_search(self, user_id: UserId) -> bool:
        self.calls += 1
        if self._raise_error is not None:
            raise self._raise_error
        if self._override_return is not _UNSET:
            return cast(bool, self._override_return)
        return await self._inner.can_create_saved_search(user_id)


class _SpyCityCatalog(CityCatalogPort):
    def __init__(self, inner: CityCatalogPort) -> None:
        self._inner = inner
        self.calls = 0

    async def get_by_id(self, city_id: CityId) -> CityCatalogEntry | None:
        self.calls += 1
        return await self._inner.get_by_id(city_id)

    async def list_active(
        self, *, country_code: str | None = None, query: str | None = None
    ) -> tuple[CityCatalogEntry, ...]:
        self.calls += 1
        return await self._inner.list_active(country_code=country_code, query=query)


class _SpySavedSearchRepository(SavedSearchRepository):
    async def get_by_id(self, saved_search_id: SavedSearchId) -> SavedSearch | None:
        raise AssertionError("Creation requested saved-search get")

    def __init__(self, inner: SavedSearchRepository) -> None:
        self._inner = inner
        self.calls = 0

    async def list_active_by_owner(
        self, owner_user_id: UserId
    ) -> tuple[SavedSearch, ...]:
        self.calls += 1
        return await self._inner.list_active_by_owner(owner_user_id)

    async def add(self, saved_search: SavedSearch) -> None:
        self.calls += 1
        await self._inner.add(saved_search)


class _SpyUnitOfWork(SavedSearchUnitOfWork):
    @property
    def required_legal_versions(self) -> RequiredLegalVersions:
        raise AssertionError("Creation requested read-side legal versions")

    @property
    def city_names(self) -> SavedSearchCityNames:
        raise AssertionError("Creation requested historical catalog")

    def __init__(
        self,
        inner: _SavedSearchUowContract,
        *,
        identity_override: object = _UNSET,
        identity_error: BaseException | None = None,
        access_override: object = _UNSET,
        access_error: BaseException | None = None,
    ) -> None:
        self.inner = inner
        self.identity_spy = _SpyIdentityLookup(
            inner.identity_lookup,
            override_return=identity_override,
            raise_error=identity_error,
        )
        self.access_spy = _SpyAccessPolicy(
            inner.access_policy,
            override_return=access_override,
            raise_error=access_error,
        )
        self.city_spy = _SpyCityCatalog(inner.city_catalog)
        self.repo_spy = _SpySavedSearchRepository(inner.saved_searches)

    @property
    def identity_lookup(self) -> IdentityLookup:
        return self.identity_spy

    @property
    def access_policy(self) -> SavedSearchAccessPolicy:
        return self.access_spy

    @property
    def city_catalog(self) -> CityCatalogPort:
        return self.city_spy

    @property
    def saved_searches(self) -> SavedSearchRepository:
        return self.repo_spy

    async def __aenter__(self) -> _SpyUnitOfWork:
        await self.inner.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.inner.__aexit__(exc_type, exc_value, traceback)

    async def commit(self) -> None:
        await self.inner.commit()

    async def rollback(self) -> None:
        await self.inner.rollback()


def _assert_sanitized(error: BaseException, *forbidden_secrets: str) -> None:
    assert error.__cause__ is None
    assert error.__context__ is None
    for secret in forbidden_secrets:
        assert secret not in str(error)
        assert secret not in repr(error)


def _default_clock() -> datetime:
    return CREATED_AT


def _default_id_generator() -> SavedSearchId:
    return _sid(500)


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        pytest.param({"uow_factory": "not-callable"}, id="bad_uow_factory"),
        pytest.param({"required_legal_versions": None}, id="none_legal_versions"),
        pytest.param(
            {"required_legal_versions": _LegalVersionsSub("2026-01", "2026-01")},
            id="subclass_legal_versions",
        ),
        pytest.param({"clock": 123}, id="bad_clock"),
        pytest.param({"id_generator": None}, id="bad_id_generator"),
    ],
)
def test_service_constructor_rejects_invalid_dependencies(
    bad_kwargs: dict[str, object],
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    uow_cls = _require_uow_cls()
    valid_kwargs: dict[str, object] = {
        "uow_factory": lambda: uow_cls(store),
        "required_legal_versions": REQUIRED_LEGAL,
        "clock": _default_clock,
        "id_generator": _default_id_generator,
        **bad_kwargs,
    }
    with pytest.raises(SavedSearchValidationError):
        service_cls(
            cast(SavedSearchUnitOfWorkFactory, valid_kwargs["uow_factory"]),
            required_legal_versions=valid_kwargs["required_legal_versions"],
            clock=cast(Callable[[], datetime], valid_kwargs["clock"]),
            id_generator=cast(
                Callable[[], SavedSearchId], valid_kwargs["id_generator"]
            ),
        )


def _make_tampered_actor() -> TrustedTelegramIdentity:
    actor = TrustedTelegramIdentity(OWNER_A_TG, "owner_a")
    object.__setattr__(actor, "telegram_username", "bad username!")
    return actor


@pytest.mark.parametrize(
    "bad_actor_factory",
    [
        pytest.param(lambda: None, id="none"),
        pytest.param(lambda: "owner_a", id="string"),
        pytest.param(lambda: OWNER_A_TG, id="telegram_id_only"),
        pytest.param(lambda: _ActorSub(OWNER_A_TG, "owner_a"), id="actor_subclass"),
        pytest.param(_make_tampered_actor, id="tampered_username"),
    ],
)
def test_service_rejects_malformed_actor_before_opening_uow(
    bad_actor_factory: Callable[[], object],
) -> None:
    service_cls = _require_service_cls()
    factory_calls = 0
    store = _make_store()
    uow_cls = _require_uow_cls()

    def uow_factory() -> SavedSearchUnitOfWork:
        nonlocal factory_calls
        factory_calls += 1
        return uow_cls(store)

    service = service_cls(
        uow_factory,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(SavedSearchValidationError) as caught:
            await service.create_saved_search(
                actor=cast(TrustedTelegramIdentity, bad_actor_factory()),
                criteria=SearchCriteria(),
            )
        assert type(caught.value) is SavedSearchValidationError

    asyncio.run(scenario())
    assert factory_calls == 0


def test_service_sanitizes_uow_factory_and_enter_failures_and_preserves_cancel() -> (
    None
):
    service_cls = _require_service_cls()
    store = _make_store()
    uow_cls = _require_uow_cls()

    def raising_factory() -> SavedSearchUnitOfWork:
        raise RuntimeError("secret-factory-dsn")

    def bad_object_factory() -> SavedSearchUnitOfWork:
        return cast(SavedSearchUnitOfWork, object())

    enter_fail_uow = uow_cls(store, fail_on_enter=RuntimeError("secret-enter-dsn"))
    enter_cancel_uow = uow_cls(store, fail_on_enter=asyncio.CancelledError())

    async def scenario() -> None:
        svc_raise = service_cls(
            raising_factory,
            required_legal_versions=REQUIRED_LEGAL,
            clock=_default_clock,
            id_generator=_default_id_generator,
        )
        with pytest.raises(SavedSearchUnavailableError) as exc1:
            await svc_raise.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria()
            )
        _assert_sanitized(exc1.value, "secret-factory-dsn")

        svc_bad = service_cls(
            bad_object_factory,
            required_legal_versions=REQUIRED_LEGAL,
            clock=_default_clock,
            id_generator=_default_id_generator,
        )
        with pytest.raises(SavedSearchUnavailableError) as exc2:
            await svc_bad.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria()
            )
        _assert_sanitized(exc2.value)

        svc_enter_fail = service_cls(
            lambda: enter_fail_uow,
            required_legal_versions=REQUIRED_LEGAL,
            clock=_default_clock,
            id_generator=_default_id_generator,
        )
        with pytest.raises(SavedSearchUnavailableError) as exc3:
            await svc_enter_fail.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria()
            )
        _assert_sanitized(exc3.value, "secret-enter-dsn")

        svc_enter_cancel = service_cls(
            lambda: enter_cancel_uow,
            required_legal_versions=REQUIRED_LEGAL,
            clock=_default_clock,
            id_generator=_default_id_generator,
        )
        with pytest.raises(asyncio.CancelledError):
            await svc_enter_cancel.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria()
            )

    asyncio.run(scenario())
    assert enter_fail_uow.partial_init_cleaned is True
    assert enter_fail_uow.rollbacks == 0
    assert enter_fail_uow.commits == 0
    assert enter_cancel_uow.partial_init_cleaned is True
    assert enter_cancel_uow.rollbacks == 0


def test_service_rejects_unregistered_actor_before_downstream_ports() -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    del store.users[OWNER_A_TG]
    spy_uow = _SpyUnitOfWork(_require_uow_cls()(store))
    service = service_cls(
        lambda: spy_uow,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(UnregisteredUserError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria(city_id=CITY_ACTIVE_ID)
            )
        _assert_sanitized(caught.value)

    asyncio.run(scenario())
    assert spy_uow.identity_spy.calls == 1
    assert spy_uow.access_spy.calls == 0
    assert spy_uow.city_spy.calls == 0
    assert spy_uow.repo_spy.calls == 0
    assert spy_uow.inner.commits == 0
    assert spy_uow.inner.rollbacks == 1


@pytest.mark.parametrize(
    ("terms_version", "privacy_version"),
    [
        pytest.param(None, REQUIRED_LEGAL.privacy_notice_version, id="missing_terms"),
        pytest.param(REQUIRED_LEGAL.terms_version, None, id="missing_privacy"),
        pytest.param(
            "2025-01", REQUIRED_LEGAL.privacy_notice_version, id="outdated_terms"
        ),
        pytest.param(REQUIRED_LEGAL.terms_version, "2025-01", id="outdated_privacy"),
    ],
)
def test_service_rejects_missing_or_outdated_legal_records(
    terms_version: str | None, privacy_version: str | None
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    store.users[OWNER_A_TG] = _make_user(
        OWNER_A_ID,
        OWNER_A_ACTOR,
        terms_version=terms_version,
        privacy_version=privacy_version,
    )
    spy_uow = _SpyUnitOfWork(_require_uow_cls()(store))
    service = service_cls(
        lambda: spy_uow,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(SavedSearchLegalRecordsRequiredError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria(city_id=CITY_ACTIVE_ID)
            )
        _assert_sanitized(caught.value)

    asyncio.run(scenario())
    assert spy_uow.identity_spy.calls == 1
    assert spy_uow.access_spy.calls == 0
    assert spy_uow.city_spy.calls == 0
    assert spy_uow.repo_spy.calls == 0
    assert spy_uow.inner.commits == 0
    assert spy_uow.inner.rollbacks == 1


def test_service_rejects_denied_access_before_catalog_or_repository() -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    store.access_by_user[OWNER_A_ID] = False
    spy_uow = _SpyUnitOfWork(_require_uow_cls()(store))
    service = service_cls(
        lambda: spy_uow,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(SavedSearchAccessDeniedError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria(city_id=CITY_ACTIVE_ID)
            )
        _assert_sanitized(caught.value)

    asyncio.run(scenario())
    assert spy_uow.identity_spy.calls == 1
    assert spy_uow.access_spy.calls == 1
    assert spy_uow.city_spy.calls == 0
    assert spy_uow.repo_spy.calls == 0
    assert spy_uow.inner.commits == 0
    assert spy_uow.inner.rollbacks == 1


@pytest.mark.parametrize(
    ("identity_override", "identity_error", "secret"),
    [
        pytest.param(
            _make_user(OWNER_B_ID, OWNER_B_ACTOR),
            None,
            None,
            id="mismatched_telegram_user",
        ),
        pytest.param({"user_id": OWNER_A_ID}, None, None, id="wrong_type"),
        pytest.param(
            _RegisteredUserSub(
                user_id=OWNER_A_ID,
                telegram_identity=OWNER_A_ACTOR,
                display_name="Sub",
                terms_acceptance=TermsOfServiceAcceptance(
                    REQUIRED_LEGAL.terms_version, CREATED_AT
                ),
                privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
                    REQUIRED_LEGAL.privacy_notice_version, CREATED_AT
                ),
            ),
            None,
            None,
            id="registered_user_subclass",
        ),
        pytest.param(
            _UNSET,
            RuntimeError("secret-id-sql"),
            "secret-id-sql",
            id="raising_runtime",
        ),
        pytest.param(
            _UNSET,
            UnregisteredUserError("secret-id-impersonated"),
            "secret-id-impersonated",
            id="raising_unregistered_impersonation",
        ),
    ],
)
def test_service_sanitizes_malformed_or_failing_identity_lookup(
    identity_override: object,
    identity_error: BaseException | None,
    secret: str | None,
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    spy_uow = _SpyUnitOfWork(
        _require_uow_cls()(store),
        identity_override=identity_override,
        identity_error=identity_error,
    )
    service = service_cls(
        lambda: spy_uow,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(SavedSearchUnavailableError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria()
            )
        if secret is not None:
            _assert_sanitized(caught.value, secret)
        else:
            _assert_sanitized(caught.value)

    asyncio.run(scenario())
    assert spy_uow.access_spy.calls == 0
    assert spy_uow.city_spy.calls == 0
    assert spy_uow.repo_spy.calls == 0
    assert spy_uow.inner.commits == 0
    assert spy_uow.inner.rollbacks == 1


@pytest.mark.parametrize(
    ("access_override", "access_error", "secret"),
    [
        pytest.param(None, None, None, id="none_decision"),
        pytest.param(1, None, None, id="int_truthy_decision"),
        pytest.param("yes", None, None, id="str_truthy_decision"),
        pytest.param(
            _UNSET,
            RuntimeError("secret-acl-sql"),
            "secret-acl-sql",
            id="raising_runtime",
        ),
        pytest.param(
            _UNSET,
            SavedSearchAccessDeniedError("secret-acl-impersonated"),
            "secret-acl-impersonated",
            id="raising_denied_impersonation",
        ),
    ],
)
def test_service_sanitizes_malformed_or_failing_access_policy(
    access_override: object,
    access_error: BaseException | None,
    secret: str | None,
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    spy_uow = _SpyUnitOfWork(
        _require_uow_cls()(store),
        access_override=access_override,
        access_error=access_error,
    )
    service = service_cls(
        lambda: spy_uow,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(SavedSearchUnavailableError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria()
            )
        if secret is not None:
            _assert_sanitized(caught.value, secret)
        else:
            _assert_sanitized(caught.value)

    asyncio.run(scenario())
    assert spy_uow.city_spy.calls == 0
    assert spy_uow.repo_spy.calls == 0
    assert spy_uow.inner.commits == 0
    assert spy_uow.inner.rollbacks == 1


@pytest.mark.parametrize("stage", ["identity", "access"])
def test_service_preserves_cancellation_during_authorization_ports(stage: str) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    spy_uow = _SpyUnitOfWork(
        _require_uow_cls()(store),
        identity_error=asyncio.CancelledError() if stage == "identity" else None,
        access_error=asyncio.CancelledError() if stage == "access" else None,
    )
    service = service_cls(
        lambda: spy_uow,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(asyncio.CancelledError):
            await service.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria()
            )

    asyncio.run(scenario())
    assert spy_uow.inner.commits == 0
    assert spy_uow.inner.rollbacks == 1


@pytest.mark.parametrize(
    ("case_kind", "expected_error"),
    [
        ("unregistered", UnregisteredUserError),
        ("legal_required", SavedSearchLegalRecordsRequiredError),
        ("access_denied", SavedSearchAccessDeniedError),
        ("cancel_during_auth", asyncio.CancelledError),
    ],
)
def test_service_cleanup_failure_does_not_mask_auth_error_or_cancellation(
    case_kind: str, expected_error: type[BaseException]
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    identity_error: BaseException | None = None
    if case_kind == "unregistered":
        del store.users[OWNER_A_TG]
    elif case_kind == "legal_required":
        store.users[OWNER_A_TG] = _make_user(
            OWNER_A_ID, OWNER_A_ACTOR, terms_version=None
        )
    elif case_kind == "access_denied":
        store.access_by_user[OWNER_A_ID] = False
    else:
        identity_error = asyncio.CancelledError()

    inner_uow = _require_uow_cls()(
        store,
        fail_on_exit=RuntimeError("secret-cleanup-leak"),
    )
    spy_uow = _SpyUnitOfWork(inner_uow, identity_error=identity_error)
    service = service_cls(
        lambda: spy_uow,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(expected_error) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria()
            )
        if expected_error is not asyncio.CancelledError:
            _assert_sanitized(caught.value, "secret-cleanup-leak")

    asyncio.run(scenario())
    assert inner_uow.commits == 0
    assert inner_uow.rollbacks == 1


def test_service_cleanup_cancellation_propagates_over_auth_error() -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    store.access_by_user[OWNER_A_ID] = False
    inner_uow = _require_uow_cls()(store, fail_on_exit=asyncio.CancelledError())
    spy_uow = _SpyUnitOfWork(inner_uow)
    service = service_cls(
        lambda: spy_uow,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(asyncio.CancelledError):
            await service.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria()
            )

    asyncio.run(scenario())
    assert inner_uow.commits == 0
    assert inner_uow.rollbacks == 1


# ---------------------------------------------------------------------------
# Slice 4 RED: Candidate/name/city/factory validation & atomic creation flow
# ---------------------------------------------------------------------------

_UNAVAILABLE_MSG = "Saved search operation unavailable"
_PRIVATE_LAT = "59.937512"
_PRIVATE_LON = "30.308611"
_PRIVATE_POINT = GeoPoint(Decimal(_PRIVATE_LAT), Decimal(_PRIVATE_LON))
_CITY_HOMONYM_A_ID = CityId(UUID(int=211))
_CITY_HOMONYM_B_ID = CityId(UUID(int=212))
_CITY_MERGED_ID = CityId(UUID(int=213))
_CITY_HOMONYM_A = CityCatalogEntry(
    _CITY_HOMONYM_A_ID, "RU", "Железногорск", "Курская область"
)
_CITY_HOMONYM_B = CityCatalogEntry(
    _CITY_HOMONYM_B_ID, "RU", "Железногорск", "Красноярский край"
)
_CITY_MERGED = CityCatalogEntry(
    _CITY_MERGED_ID,
    "RU",
    "Старый пригород",
    "Московская область",
    status=CityStatus.MERGED,
    merged_into_city_id=CITY_TARGET_ID,
)


class _StrSub(str):
    pass


class _DecimalSub(Decimal):
    pass


class _UuidSub(UUID):
    pass


class _DatetimeSub(datetime):
    pass


@dataclass(frozen=True)
class _SearchCriteriaSub(SearchCriteria):
    pass


@dataclass(frozen=True)
class _SavedSearchIdSub(SavedSearchId):
    def __post_init__(self) -> None:
        pass


class _TraceIdentityLookup(IdentityLookup):
    def __init__(self, inner: IdentityLookup, events: list[str]) -> None:
        self._inner = inner
        self._events = events

    async def get_by_telegram_user_id(
        self, telegram_user_id: TelegramUserId, /
    ) -> RegisteredUser | None:
        self._events.append("identity")
        return await self._inner.get_by_telegram_user_id(telegram_user_id)


class _TraceAccessPolicy(SavedSearchAccessPolicy):
    async def can_read_saved_searches(self, user_id: UserId) -> bool:
        raise AssertionError("Creation requested read permission")

    def __init__(self, inner: SavedSearchAccessPolicy, events: list[str]) -> None:
        self._inner = inner
        self._events = events

    async def can_create_saved_search(self, user_id: UserId) -> bool:
        self._events.append("access")
        return await self._inner.can_create_saved_search(user_id)


class _TraceCityCatalog(CityCatalogPort):
    def __init__(
        self,
        inner: CityCatalogPort,
        events: list[str],
        *,
        get_override: object = _UNSET,
        get_error: BaseException | None = None,
        list_override: object = _UNSET,
        list_error: BaseException | None = None,
    ) -> None:
        self._inner = inner
        self._events = events
        self._get_override = get_override
        self._get_error = get_error
        self._list_override = list_override
        self._list_error = list_error
        self.calls = 0

    async def get_by_id(self, city_id: CityId) -> CityCatalogEntry | None:
        self.calls += 1
        self._events.append("city_get")
        if self._get_error is not None:
            raise self._get_error
        if self._get_override is not _UNSET:
            return cast(CityCatalogEntry | None, self._get_override)
        return await self._inner.get_by_id(city_id)

    async def list_active(
        self, *, country_code: str | None = None, query: str | None = None
    ) -> tuple[CityCatalogEntry, ...]:
        self.calls += 1
        self._events.append("city_list_active")
        if self._list_error is not None:
            raise self._list_error
        if self._list_override is not _UNSET:
            return cast(tuple[CityCatalogEntry, ...], self._list_override)
        return await self._inner.list_active(country_code=country_code, query=query)


class _TraceRepository(SavedSearchRepository):
    async def get_by_id(self, saved_search_id: SavedSearchId) -> SavedSearch | None:
        raise AssertionError("Creation requested saved-search get")

    def __init__(
        self,
        inner: SavedSearchRepository,
        events: list[str],
        *,
        list_override: object = _UNSET,
        list_error: BaseException | None = None,
    ) -> None:
        self._inner = inner
        self._events = events
        self._list_override = list_override
        self._list_error = list_error
        self.list_calls = 0
        self.add_calls = 0

    async def list_active_by_owner(
        self, owner_user_id: UserId
    ) -> tuple[SavedSearch, ...]:
        self.list_calls += 1
        self._events.append("list_active_by_owner")
        if self._list_error is not None:
            raise self._list_error
        if self._list_override is not _UNSET:
            return cast(tuple[SavedSearch, ...], self._list_override)
        return await self._inner.list_active_by_owner(owner_user_id)

    async def add(self, saved_search: SavedSearch) -> None:
        self.add_calls += 1
        self._events.append("add")
        await self._inner.add(saved_search)


class _TraceUnitOfWork(SavedSearchUnitOfWork):
    @property
    def required_legal_versions(self) -> RequiredLegalVersions:
        raise AssertionError("Creation requested read-side legal versions")

    @property
    def city_names(self) -> SavedSearchCityNames:
        raise AssertionError("Creation requested historical catalog")

    def __init__(
        self,
        inner: _SavedSearchUowContract,
        *,
        city_get_override: object = _UNSET,
        city_get_error: BaseException | None = None,
        city_list_override: object = _UNSET,
        city_list_error: BaseException | None = None,
        repo_list_override: object = _UNSET,
        repo_list_error: BaseException | None = None,
    ) -> None:
        self.inner = inner
        self.events: list[str] = []
        self.identity = _TraceIdentityLookup(inner.identity_lookup, self.events)
        self.access = _TraceAccessPolicy(inner.access_policy, self.events)
        self.city = _TraceCityCatalog(
            inner.city_catalog,
            self.events,
            get_override=city_get_override,
            get_error=city_get_error,
            list_override=city_list_override,
            list_error=city_list_error,
        )
        self.repo = _TraceRepository(
            inner.saved_searches,
            self.events,
            list_override=repo_list_override,
            list_error=repo_list_error,
        )

    @property
    def identity_lookup(self) -> IdentityLookup:
        return self.identity

    @property
    def access_policy(self) -> SavedSearchAccessPolicy:
        return self.access

    @property
    def city_catalog(self) -> CityCatalogPort:
        return self.city

    @property
    def saved_searches(self) -> SavedSearchRepository:
        return self.repo

    async def __aenter__(self) -> _TraceUnitOfWork:
        await self.inner.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.events.append("exit")
        await self.inner.__aexit__(exc_type, exc_value, traceback)

    async def commit(self) -> None:
        self.events.append("commit")
        await self.inner.commit()

    async def rollback(self) -> None:
        self.events.append("rollback")
        await self.inner.rollback()


def _make_tampered_price_criteria(kind: str) -> SearchCriteria:
    price = PriceFilter(
        Currency.RUB, RentalPeriodUnit.DAY, Decimal("10.00"), Decimal("20.00")
    )
    if kind == "negative_price_slot":
        object.__setattr__(price, "min_amount", Decimal("-1.00"))
    elif kind == "nan_price_slot":
        object.__setattr__(price, "max_amount", Decimal("NaN"))
    elif kind == "reversed_price_slot":
        object.__setattr__(price, "min_amount", Decimal("30.00"))
    else:
        object.__setattr__(price, "min_amount", _DecimalSub("10.00"))
    criteria = SearchCriteria()
    object.__setattr__(criteria, "price", price)
    return criteria


def test_create_filterless_unnamed_saved_search_succeeds_with_alerts_off() -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    trace = _TraceUnitOfWork(_require_uow_cls()(store))
    service = service_cls(
        lambda: trace,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    view = asyncio.run(
        service.create_saved_search(actor=OWNER_A_ACTOR, criteria=SearchCriteria())
    )

    assert type(view) is SavedSearchView
    assert view.saved_search_id == _sid(500)
    assert view.owner_user_id == OWNER_A_ID
    assert view.criteria == SavedSearchCriteria()
    assert view.name is None
    assert view.display_title == "Все объявления"
    assert view.alerts_enabled is False
    assert view.validity is SavedSearchValidity.VALID
    assert view.city_label is None
    assert view.created_at == CREATED_AT
    assert view.updated_at == CREATED_AT
    assert trace.city.calls == 0
    assert trace.events == [
        "identity",
        "access",
        "list_active_by_owner",
        "add",
        "commit",
        "exit",
    ]
    assert trace.inner.commits == 1
    assert trace.inner.rollbacks == 0
    persisted = store.saved_searches[_sid(500)]
    assert persisted.owner_user_id == OWNER_A_ID
    assert persisted.alerts_enabled is False


@pytest.mark.parametrize(
    (
        "criteria",
        "raw_name",
        "expected_name",
        "expected_title",
        "expected_city_label",
    ),
    [
        pytest.param(
            SearchCriteria(
                keyword=KeywordFilter("ё\u0306x балкон"),
                price=PriceFilter(
                    Currency.RUB,
                    RentalPeriodUnit.DAY,
                    Decimal("0"),
                    Decimal("500"),
                ),
                city_id=CITY_ACTIVE_ID,
            ),
            f"  {'а' * 80}  ",
            "а" * 80,
            "а" * 80,
            "Казань",
            id="explicit_zero_unicode_named_unique_city",
        ),
        pytest.param(
            SearchCriteria(
                price=PriceFilter(Currency.USD, RentalPeriodUnit.MONTH),
            ),
            None,
            None,
            "USD/месяц",
            None,
            id="unit_only_unnamed",
        ),
        pytest.param(
            SearchCriteria(
                price=PriceFilter(
                    Currency.EUR,
                    RentalPeriodUnit.HOUR,
                    Decimal("0"),
                    Decimal("0"),
                ),
            ),
            None,
            None,
            "0.00–0.00 EUR/час",
            None,
            id="zero_to_zero_unnamed",
        ),
        pytest.param(
            SearchCriteria(city_id=_CITY_HOMONYM_A_ID),
            None,
            None,
            "Железногорск, Курская область",
            "Железногорск, Курская область",
            id="homonym_city_unnamed",
        ),
    ],
)
def test_create_combined_unicode_money_and_named_or_unnamed_criteria(
    criteria: SearchCriteria,
    raw_name: str | None,
    expected_name: str | None,
    expected_title: str,
    expected_city_label: str | None,
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    store.cities[_CITY_HOMONYM_A_ID] = _CITY_HOMONYM_A
    store.cities[_CITY_HOMONYM_B_ID] = _CITY_HOMONYM_B
    trace = _TraceUnitOfWork(_require_uow_cls()(store))
    service = service_cls(
        lambda: trace,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    view = asyncio.run(
        service.create_saved_search(
            actor=OWNER_A_ACTOR, criteria=criteria, name=raw_name
        )
    )

    expected_saved_criteria = SavedSearchCriteria.from_search_criteria(criteria)
    persisted = store.saved_searches[view.saved_search_id]
    assert view.criteria == expected_saved_criteria
    assert persisted.criteria == expected_saved_criteria
    assert persisted.owner_user_id == OWNER_A_ID
    assert persisted.name == expected_name
    assert persisted.alerts_enabled is False
    if criteria.keyword is not None:
        assert view.criteria.keyword is not None
        assert persisted.criteria.keyword is not None
        assert view.criteria.keyword.tokens == ("е\u0306x", "балкон")
        assert persisted.criteria.keyword.tokens == ("е\u0306x", "балкон")
    if criteria.price is not None:
        assert view.criteria.price == criteria.price
        assert persisted.criteria.price == criteria.price
        assert view.criteria.price is not None
        assert persisted.criteria.price is not None
        assert view.criteria.price.currency is criteria.price.currency
        assert view.criteria.price.period_unit is criteria.price.period_unit
        assert view.criteria.price.min_amount == criteria.price.min_amount
        assert view.criteria.price.max_amount == criteria.price.max_amount
        assert persisted.criteria.price.min_amount == criteria.price.min_amount
        assert persisted.criteria.price.max_amount == criteria.price.max_amount
    assert view.criteria.city_id == criteria.city_id
    assert persisted.criteria.city_id == criteria.city_id
    assert view.name == expected_name
    assert view.display_title == expected_title
    assert view.city_label == expected_city_label
    assert view.alerts_enabled is False
    assert view.validity is SavedSearchValidity.VALID
    assert trace.inner.commits == 1
    assert trace.inner.rollbacks == 0
    if criteria.city_id is not None:
        assert trace.events == [
            "identity",
            "access",
            "city_get",
            "city_list_active",
            "list_active_by_owner",
            "add",
            "commit",
            "exit",
        ]
    else:
        assert trace.city.calls == 0


def test_create_rejects_radius_criteria_without_leaking_coordinates() -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    trace = _TraceUnitOfWork(_require_uow_cls()(store))
    service = service_cls(
        lambda: trace,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )
    radius_criteria = SearchCriteria(radius=RadiusFilter(_PRIVATE_POINT, 5))

    async def scenario() -> None:
        with pytest.raises(SavedSearchRadiusNotAuthorizedError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=radius_criteria
            )
        _assert_sanitized(caught.value, _PRIVATE_LAT, _PRIVATE_LON)

    asyncio.run(scenario())
    assert trace.city.calls == 0
    assert trace.repo.list_calls == 0
    assert trace.repo.add_calls == 0
    assert trace.inner.commits == 0
    assert trace.inner.rollbacks == 1
    assert store.saved_searches == {}


@pytest.mark.parametrize(
    "bad_criteria_factory",
    [
        pytest.param(lambda: None, id="none_criteria"),
        pytest.param(lambda: {"keyword": "дом"}, id="dict_criteria"),
        pytest.param(lambda: _SearchCriteriaSub(), id="criteria_subclass"),
        pytest.param(
            lambda: _make_tampered_price_criteria("negative_price_slot"),
            id="negative_price_slot",
        ),
        pytest.param(
            lambda: _make_tampered_price_criteria("nan_price_slot"),
            id="nan_price_slot",
        ),
        pytest.param(
            lambda: _make_tampered_price_criteria("reversed_price_slot"),
            id="reversed_price_slot",
        ),
        pytest.param(
            lambda: _make_tampered_price_criteria("decimal_subclass_bound"),
            id="decimal_subclass_bound",
        ),
    ],
)
def test_create_rejects_malformed_or_hostile_criteria(
    bad_criteria_factory: Callable[[], object],
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    trace = _TraceUnitOfWork(_require_uow_cls()(store))
    service = service_cls(
        lambda: trace,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(SavedSearchValidationError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR,
                criteria=cast(SearchCriteria, bad_criteria_factory()),
            )
        assert type(caught.value) is SavedSearchValidationError

    asyncio.run(scenario())
    assert trace.city.calls == 0
    assert trace.repo.list_calls == 0
    assert trace.repo.add_calls == 0
    assert trace.inner.commits == 0
    assert trace.inner.rollbacks == 1


@pytest.mark.parametrize(
    "bad_name",
    [
        pytest.param("", id="empty"),
        pytest.param("   ", id="spaces_only"),
        pytest.param("а" * 81, id="too_long_81"),
        pytest.param("а\nб", id="newline"),
        pytest.param("а\tб", id="tab"),
        pytest.param("а\x00б", id="nul_char"),
        pytest.param("а\u2028б", id="line_sep"),
        pytest.param("а\ud800б", id="surrogate"),
        pytest.param(_StrSub("Казань"), id="str_subclass"),
    ],
)
def test_create_rejects_invalid_or_subclass_name(bad_name: object) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    trace = _TraceUnitOfWork(_require_uow_cls()(store))
    service = service_cls(
        lambda: trace,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(SavedSearchValidationError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR,
                criteria=SearchCriteria(city_id=CITY_ACTIVE_ID),
                name=cast(str | None, bad_name),
            )
        assert type(caught.value) is SavedSearchValidationError

    asyncio.run(scenario())
    assert trace.city.calls == 0
    assert trace.repo.list_calls == 0
    assert trace.repo.add_calls == 0
    assert trace.inner.commits == 0
    assert trace.inner.rollbacks == 1


def test_create_rejects_unknown_city_with_sanitized_unknown_city_error() -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    trace = _TraceUnitOfWork(_require_uow_cls()(store))
    service = service_cls(
        lambda: trace,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(UnknownCityError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR,
                criteria=SearchCriteria(city_id=CityId(UUID(int=9999))),
            )
        assert type(caught.value) is UnknownCityError
        _assert_sanitized(caught.value)

    asyncio.run(scenario())
    assert trace.city.calls == 2
    assert trace.repo.list_calls == 0
    assert trace.repo.add_calls == 0
    assert trace.inner.commits == 0
    assert trace.inner.rollbacks == 1


@pytest.mark.parametrize(
    ("city_id", "seed_merged"),
    [
        pytest.param(CITY_RETIRED_ID, False, id="retired"),
        pytest.param(_CITY_MERGED_ID, True, id="merged"),
    ],
)
def test_create_rejects_retired_and_merged_cities_without_redirect(
    city_id: CityId, seed_merged: bool
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    if seed_merged:
        store.cities[_CITY_MERGED_ID] = _CITY_MERGED
    trace = _TraceUnitOfWork(_require_uow_cls()(store))
    service = service_cls(
        lambda: trace,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(InactiveCityError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria(city_id=city_id)
            )
        assert type(caught.value) is InactiveCityError
        _assert_sanitized(caught.value)

    asyncio.run(scenario())
    assert trace.city.calls == 2
    assert trace.repo.list_calls == 0
    assert trace.repo.add_calls == 0
    assert trace.inner.commits == 0
    assert trace.inner.rollbacks == 1
    assert store.saved_searches == {}


@pytest.mark.parametrize(
    (
        "city_get_override",
        "city_get_error",
        "city_list_override",
        "city_list_error",
        "secret",
    ),
    [
        pytest.param(None, None, (CITY_ACTIVE,), None, None, id="none_in_active"),
        pytest.param(CITY_ACTIVE, None, (), None, None, id="active_missing_from_list"),
        pytest.param(
            CITY_ACTIVE,
            None,
            (replace(CITY_ACTIVE, region_name="Другой регион"),),
            None,
            None,
            id="active_mismatch_in_list",
        ),
        pytest.param(
            CITY_RETIRED,
            None,
            (CITY_RETIRED,),
            None,
            None,
            id="retired_present_in_active",
        ),
        pytest.param(
            _UNSET,
            RuntimeError("secret-geo-sql"),
            _UNSET,
            None,
            "secret-geo-sql",
            id="get_raises_runtime",
        ),
        pytest.param(
            _UNSET,
            UnknownCityError("secret-unknown-leak"),
            _UNSET,
            None,
            "secret-unknown-leak",
            id="get_impersonates_unknown",
        ),
        pytest.param(
            CITY_ACTIVE,
            None,
            [CITY_ACTIVE],
            None,
            None,
            id="list_active_returns_list",
        ),
    ],
)
def test_create_sanitizes_contradictory_or_failing_city_catalog(
    city_get_override: object,
    city_get_error: BaseException | None,
    city_list_override: object,
    city_list_error: BaseException | None,
    secret: str | None,
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    trace = _TraceUnitOfWork(
        _require_uow_cls()(store),
        city_get_override=city_get_override,
        city_get_error=city_get_error,
        city_list_override=city_list_override,
        city_list_error=city_list_error,
    )
    service = service_cls(
        lambda: trace,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(SavedSearchUnavailableError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria(city_id=CITY_ACTIVE_ID)
            )
        assert str(caught.value) == _UNAVAILABLE_MSG
        if secret is not None:
            _assert_sanitized(caught.value, secret)
        else:
            _assert_sanitized(caught.value)

    asyncio.run(scenario())
    assert trace.city.calls >= 1
    assert trace.repo.list_calls == 0
    assert trace.repo.add_calls == 0
    assert trace.inner.commits == 0
    assert trace.inner.rollbacks == 1


def test_create_normalizes_zero_offset_utc_clock() -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    trace = _TraceUnitOfWork(_require_uow_cls()(store))
    zero_tz = timezone(timedelta(0), "zero-offset")
    service = service_cls(
        lambda: trace,
        required_legal_versions=REQUIRED_LEGAL,
        clock=lambda: datetime(2026, 12, 30, 12, 0, tzinfo=zero_tz),
        id_generator=_default_id_generator,
    )

    view = asyncio.run(
        service.create_saved_search(actor=OWNER_A_ACTOR, criteria=SearchCriteria())
    )

    assert view.created_at == CREATED_AT
    assert view.created_at.tzinfo is UTC
    assert view.updated_at.tzinfo is UTC
    assert trace.inner.commits == 1


def _make_uuid_subclass_sid() -> SavedSearchId:
    sid = _sid(501)
    object.__setattr__(sid, "value", _UuidSub(int=5501))
    return sid


def _raise_runtime(message: str) -> Callable[[], object]:
    def _boom() -> object:
        raise RuntimeError(message)

    return _boom


@pytest.mark.parametrize(
    ("target", "factory", "secret"),
    [
        pytest.param("id", lambda: None, None, id="none_id"),
        pytest.param("id", lambda: UUID(int=502), None, id="raw_uuid_id"),
        pytest.param(
            "id", lambda: _SavedSearchIdSub(UUID(int=503)), None, id="id_subclass"
        ),
        pytest.param("id", _make_uuid_subclass_sid, None, id="uuid_subclass_id"),
        pytest.param(
            "id",
            _raise_runtime("secret-idgen"),
            "secret-idgen",
            id="id_raises_secret",
        ),
        pytest.param("clock", lambda: None, None, id="none_clock"),
        pytest.param(
            "clock", lambda: datetime(2026, 12, 30, 12, 0), None, id="naive_clock"
        ),
        pytest.param(
            "clock",
            lambda: datetime(2026, 12, 30, 15, 0, tzinfo=timezone(timedelta(hours=3))),
            None,
            id="plus3_clock",
        ),
        pytest.param(
            "clock",
            lambda: _DatetimeSub(2026, 12, 30, 12, 0, tzinfo=UTC),
            None,
            id="datetime_subclass_clock",
        ),
        pytest.param(
            "clock",
            _raise_runtime("secret-clock"),
            "secret-clock",
            id="clock_raises_secret",
        ),
    ],
)
def test_create_sanitizes_malformed_id_generator_and_clock(
    target: str, factory: Callable[[], object], secret: str | None
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    trace = _TraceUnitOfWork(_require_uow_cls()(store))
    calls = 0

    def tracked_bad_factory() -> object:
        nonlocal calls
        calls += 1
        return factory()

    service = service_cls(
        lambda: trace,
        required_legal_versions=REQUIRED_LEGAL,
        clock=(
            cast(Callable[[], datetime], tracked_bad_factory)
            if target == "clock"
            else _default_clock
        ),
        id_generator=(
            cast(Callable[[], SavedSearchId], tracked_bad_factory)
            if target == "id"
            else _default_id_generator
        ),
    )

    async def scenario() -> None:
        with pytest.raises(SavedSearchUnavailableError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria()
            )
        assert str(caught.value) == _UNAVAILABLE_MSG
        if secret is not None:
            _assert_sanitized(caught.value, secret)
        else:
            _assert_sanitized(caught.value)

    asyncio.run(scenario())
    assert calls == 1
    assert trace.repo.add_calls == 0
    assert trace.inner.commits == 0
    assert trace.inner.rollbacks == 1


def test_create_rejects_same_owner_duplicate_before_add() -> None:
    service_cls = _require_service_cls()
    existing = _make_saved(1, keyword="балкон тихий", name="Старое")
    store = _make_store(saved_searches=(existing,))
    trace = _TraceUnitOfWork(_require_uow_cls()(store))
    service = service_cls(
        lambda: trace,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(DuplicateSavedSearchError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR,
                criteria=SearchCriteria(keyword=KeywordFilter("тихий балкон")),
                name="Новое",
            )
        _assert_sanitized(caught.value)

    asyncio.run(scenario())
    assert trace.repo.list_calls == 1
    assert trace.repo.add_calls == 0
    assert trace.inner.commits == 0
    assert trace.inner.rollbacks == 1


def test_create_rejects_eleventh_active_search_counting_opted_out_and_invalidated() -> (
    None
):
    service_cls = _require_service_cls()
    seeded = (
        *(_make_saved(i, keyword=f"слово{i}") for i in range(1, 10)),
        _make_saved(10, city_id=CITY_RETIRED_ID, name="Устаревший"),
    )
    store = _make_store(saved_searches=seeded)
    trace = _TraceUnitOfWork(_require_uow_cls()(store))
    service = service_cls(
        lambda: trace,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(SavedSearchQuotaExceededError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR,
                criteria=SearchCriteria(keyword=KeywordFilter("одиннадцатый")),
            )
        _assert_sanitized(caught.value)

    asyncio.run(scenario())
    assert trace.repo.list_calls == 1
    assert trace.repo.add_calls == 0
    assert trace.inner.commits == 0
    assert trace.inner.rollbacks == 1


def test_create_checks_duplicate_before_quota_at_ten_active_searches() -> None:
    service_cls = _require_service_cls()
    seeded = tuple(_make_saved(i, keyword=f"поиск{i}") for i in range(1, 11))
    store = _make_store(saved_searches=seeded)
    trace = _TraceUnitOfWork(_require_uow_cls()(store))
    service = service_cls(
        lambda: trace,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(DuplicateSavedSearchError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR,
                criteria=SearchCriteria(keyword=KeywordFilter("поиск1")),
            )
        _assert_sanitized(caught.value)

    asyncio.run(scenario())
    assert trace.repo.add_calls == 0
    assert trace.inner.commits == 0
    assert trace.inner.rollbacks == 1


def test_create_allows_removed_slot_reuse_and_cross_owner_identical_criteria() -> None:
    service_cls = _require_service_cls()
    removed = _make_saved(20, keyword="балкон", removed_at=LATER_AT)
    active_nine = tuple(_make_saved(i, keyword=f"слот{i}") for i in range(1, 10))
    store = _make_store(saved_searches=(*active_nine, removed))
    uow_cls = _require_uow_cls()
    next_ids = iter((_sid(510), _sid(511)))
    service = service_cls(
        lambda: uow_cls(store),
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=lambda: next(next_ids),
    )

    async def scenario() -> tuple[SavedSearchView, SavedSearchView]:
        view_a = await service.create_saved_search(
            actor=OWNER_A_ACTOR,
            criteria=SearchCriteria(keyword=KeywordFilter("балкон")),
        )
        view_b = await service.create_saved_search(
            actor=OWNER_B_ACTOR,
            criteria=SearchCriteria(keyword=KeywordFilter("балкон")),
        )
        return view_a, view_b

    view_a, view_b = asyncio.run(scenario())
    assert view_a.owner_user_id == OWNER_A_ID
    assert view_b.owner_user_id == OWNER_B_ID
    assert view_a.alerts_enabled is False
    assert view_b.alerts_enabled is False
    assert _sid(510) in store.saved_searches
    assert _sid(511) in store.saved_searches


@pytest.mark.parametrize(
    ("repo_override", "repo_error", "secret"),
    [
        pytest.param([_make_saved(1)], None, None, id="list_instead_of_tuple"),
        pytest.param(
            tuple(_make_saved(i, keyword=f"к{i}") for i in range(1, 12)),
            None,
            None,
            id="over_quota_11",
        ),
        pytest.param(
            (_make_saved(1, owner_user_id=OWNER_B_ID),),
            None,
            None,
            id="foreign_record",
        ),
        pytest.param(
            (_make_saved(1, removed_at=LATER_AT),),
            None,
            None,
            id="removed_record",
        ),
        pytest.param(
            (_make_saved(1, keyword="дубль"), _make_saved(2, keyword="дубль")),
            None,
            None,
            id="duplicate_key_in_store",
        ),
        pytest.param(
            _UNSET,
            RuntimeError("secret-repo-sql"),
            "secret-repo-sql",
            id="repo_raises_secret",
        ),
    ],
)
def test_create_sanitizes_malformed_or_failing_repository_reads(
    repo_override: object, repo_error: BaseException | None, secret: str | None
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    trace = _TraceUnitOfWork(
        _require_uow_cls()(store),
        repo_list_override=repo_override,
        repo_list_error=repo_error,
    )
    service = service_cls(
        lambda: trace,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(SavedSearchUnavailableError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria()
            )
        assert str(caught.value) == _UNAVAILABLE_MSG
        if secret is not None:
            _assert_sanitized(caught.value, secret)
        else:
            _assert_sanitized(caught.value)

    asyncio.run(scenario())
    assert trace.repo.list_calls == 1
    assert trace.repo.add_calls == 0
    assert trace.inner.commits == 0
    assert trace.inner.rollbacks == 1


@pytest.mark.parametrize(
    ("where", "injected", "expected_type", "secret"),
    [
        pytest.param(
            "add",
            ConcurrentSavedSearchUpdateError("secret-add-conflict"),
            ConcurrentSavedSearchUpdateError,
            "secret-add-conflict",
            id="add_conflict",
        ),
        pytest.param(
            "commit",
            DuplicateSavedSearchError("secret-commit-dup"),
            DuplicateSavedSearchError,
            "secret-commit-dup",
            id="commit_duplicate",
        ),
        pytest.param(
            "commit",
            SavedSearchQuotaExceededError("secret-commit-quota"),
            SavedSearchQuotaExceededError,
            "secret-commit-quota",
            id="commit_quota",
        ),
        pytest.param(
            "commit",
            ConcurrentSavedSearchUpdateError("secret-commit-race"),
            ConcurrentSavedSearchUpdateError,
            "secret-commit-race",
            id="commit_conflict",
        ),
    ],
)
def test_create_sanitizes_staged_add_and_definitive_commit_conflicts(
    where: str,
    injected: BaseException,
    expected_type: type[BaseException],
    secret: str,
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    inner = _require_uow_cls()(
        store,
        fail_on_add=injected if where == "add" else None,
        fail_on_commit=injected if where == "commit" else None,
    )
    trace = _TraceUnitOfWork(inner)
    service = service_cls(
        lambda: trace,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(expected_type) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria()
            )
        _assert_sanitized(caught.value, secret)

    asyncio.run(scenario())
    assert trace.repo.add_calls == 1
    assert inner.commits == 0
    assert inner.rollbacks == 1
    assert store.saved_searches == {}


# ---------------------------------------------------------------------------
# Slice 5: Service-level lifecycle matrix, cancellation & async concurrency
# (Single-event-loop fixture tests only; no PostgreSQL concurrency guarantees.)
# ---------------------------------------------------------------------------


def _apply_store_drift(store: _SavedSearchStoreContract, drift_kind: str) -> None:
    if drift_kind == "user_removed":
        del store.users[OWNER_A_TG]
    elif drift_kind == "user_rebound":
        store.users[OWNER_A_TG] = _make_user(UserId(UUID(int=999)), OWNER_A_ACTOR)
    elif drift_kind == "legal_outdated":
        store.users[OWNER_A_TG] = _make_user(
            OWNER_A_ID, OWNER_A_ACTOR, terms_version="2025-01"
        )
    elif drift_kind == "access_revoked":
        store.access_by_user[OWNER_A_ID] = False
    elif drift_kind == "city_retired":
        store.cities[CITY_ACTIVE_ID] = replace(CITY_ACTIVE, status=CityStatus.RETIRED)
    elif drift_kind == "city_merged":
        store.cities[CITY_ACTIVE_ID] = replace(
            CITY_ACTIVE,
            status=CityStatus.MERGED,
            merged_into_city_id=CITY_TARGET_ID,
        )
    else:
        del store.cities[CITY_ACTIVE_ID]


def test_service_precommit_view_failure_aborts_before_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    inner = _require_uow_cls()(store)
    trace = _TraceUnitOfWork(inner)
    service = service_cls(
        lambda: trace,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    def broken_view(*_args: object, **_kwargs: object) -> SavedSearchView:
        raise RuntimeError("secret-view-boom")

    monkeypatch.setattr(SavedSearchView, "from_saved_search", staticmethod(broken_view))

    async def scenario() -> None:
        with pytest.raises(SavedSearchUnavailableError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria()
            )
        assert str(caught.value) == _UNAVAILABLE_MSG
        _assert_sanitized(caught.value, "secret-view-boom")

    asyncio.run(scenario())
    assert "add" in trace.events
    assert "commit" not in trace.events
    assert inner.commits == 0
    assert inner.rollbacks == 1
    assert store.saved_searches == {}


@pytest.mark.parametrize("stage", ["during_add", "during_commit"])
def test_service_precommit_cancellation_during_add_or_commit_rolls_back_and_recovers(
    stage: str,
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    uow_cls = _require_uow_cls()
    next_ids = iter((_sid(601), _sid(602)))

    async def scenario() -> None:
        paused = asyncio.Event()
        never_released = asyncio.Event()

        async def wait_forever() -> None:
            paused.set()
            await never_released.wait()

        uow_cancel = uow_cls(
            store,
            before_add=wait_forever if stage == "during_add" else None,
            before_commit=wait_forever if stage == "during_commit" else None,
        )
        uow_retry = uow_cls(store)
        uows = iter((uow_cancel, uow_retry))
        service = service_cls(
            lambda: next(uows),
            required_legal_versions=REQUIRED_LEGAL,
            clock=_default_clock,
            id_generator=lambda: next(next_ids),
        )

        task = asyncio.create_task(
            service.create_saved_search(
                actor=OWNER_A_ACTOR,
                criteria=SearchCriteria(keyword=KeywordFilter("метро")),
            )
        )
        await paused.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert uow_cancel.commits == 0
        assert uow_cancel.rollbacks == 1
        assert store.saved_searches == {}

        view = await service.create_saved_search(
            actor=OWNER_A_ACTOR,
            criteria=SearchCriteria(keyword=KeywordFilter("метро")),
        )
        assert view.saved_search_id == _sid(602)
        assert uow_retry.commits == 1
        assert uow_retry.rollbacks == 0
        assert set(store.saved_searches) == {_sid(602)}

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("exit_error", "expected_type", "secret"),
    [
        pytest.param(
            RuntimeError("secret-post-close"),
            SavedSearchUnavailableError,
            "secret-post-close",
            id="exit_runtime",
        ),
        pytest.param(
            asyncio.CancelledError(),
            asyncio.CancelledError,
            None,
            id="exit_cancel",
        ),
    ],
)
def test_service_post_commit_cleanup_failure_or_cancel_preserves_committed_record(
    exit_error: BaseException,
    expected_type: type[BaseException],
    secret: str | None,
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    inner = _require_uow_cls()(store, fail_on_exit=exit_error)
    trace = _TraceUnitOfWork(inner)
    service = service_cls(
        lambda: trace,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(expected_type) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR,
                criteria=SearchCriteria(keyword=KeywordFilter("лофт")),
            )
        if secret is not None:
            assert str(caught.value) == _UNAVAILABLE_MSG
            _assert_sanitized(caught.value, secret)

    asyncio.run(scenario())
    assert trace.events.count("commit") == 1
    assert inner.commits == 1
    assert inner.rollbacks == 0
    assert _sid(500) in store.saved_searches


@pytest.mark.parametrize(
    ("commit_error", "expected_type", "persists", "secret"),
    [
        pytest.param(
            RuntimeError("secret-ambiguous-dsn"),
            SavedSearchUnavailableError,
            True,
            "secret-ambiguous-dsn",
            id="runtime_persisted",
        ),
        pytest.param(
            RuntimeError("secret-ambiguous-dsn"),
            SavedSearchUnavailableError,
            False,
            "secret-ambiguous-dsn",
            id="runtime_not_persisted",
        ),
        pytest.param(
            asyncio.CancelledError(),
            asyncio.CancelledError,
            True,
            None,
            id="cancel_persisted",
        ),
        pytest.param(
            asyncio.CancelledError(),
            asyncio.CancelledError,
            False,
            None,
            id="cancel_not_persisted",
        ),
    ],
)
def test_service_ambiguous_commit_outcome_no_blind_retry_or_rollback_assumption(
    commit_error: BaseException,
    expected_type: type[BaseException],
    persists: bool,
    secret: str | None,
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    inner = _require_uow_cls()(
        store,
        ambiguous_commit_error=commit_error,
        ambiguous_commit_persists=persists,
    )
    trace = _TraceUnitOfWork(inner)
    service = service_cls(
        lambda: trace,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(expected_type) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR,
                criteria=SearchCriteria(keyword=KeywordFilter("вид")),
            )
        if secret is not None:
            assert str(caught.value) == _UNAVAILABLE_MSG
            _assert_sanitized(caught.value, secret)

    asyncio.run(scenario())
    assert trace.events.count("commit") == 1
    assert inner.commits == 0
    assert inner.rollbacks == 0
    if persists:
        assert set(store.saved_searches) == {_sid(500)}
    else:
        assert store.saved_searches == {}


@pytest.mark.parametrize(
    ("case_kind", "expected_type"),
    [
        ("duplicate_exit_fail", DuplicateSavedSearchError),
        ("quota_exit_fail", SavedSearchQuotaExceededError),
        ("commit_conflict_exit_fail", ConcurrentSavedSearchUpdateError),
        ("cancel_commit_exit_fail", asyncio.CancelledError),
        ("duplicate_rollback_fail", DuplicateSavedSearchError),
    ],
)
def test_service_cleanup_failure_never_masks_business_write_error_or_cancellation(
    case_kind: str, expected_type: type[BaseException]
) -> None:
    service_cls = _require_service_cls()
    seeded: tuple[SavedSearch, ...] = ()
    if case_kind in {"duplicate_exit_fail", "duplicate_rollback_fail"}:
        seeded = (_make_saved(1, keyword="дубль"),)
    elif case_kind == "quota_exit_fail":
        seeded = tuple(_make_saved(i, keyword=f"квота{i}") for i in range(1, 11))
    store = _make_store(saved_searches=seeded)

    fail_commit: BaseException | None = None
    if case_kind == "commit_conflict_exit_fail":
        fail_commit = ConcurrentSavedSearchUpdateError("secret-commit-conflict")
    elif case_kind == "cancel_commit_exit_fail":
        fail_commit = asyncio.CancelledError()

    cleanup_secret = "secret-cleanup-leak"
    inner = _require_uow_cls()(
        store,
        fail_on_commit=fail_commit,
        fail_on_exit=(
            RuntimeError(cleanup_secret)
            if case_kind != "duplicate_rollback_fail"
            else None
        ),
        fail_on_rollback=(
            RuntimeError(cleanup_secret)
            if case_kind == "duplicate_rollback_fail"
            else None
        ),
    )
    service = service_cls(
        lambda: inner,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )
    keyword = "дубль" if "duplicate" in case_kind else "новый"

    async def scenario() -> None:
        with pytest.raises(expected_type) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR,
                criteria=SearchCriteria(keyword=KeywordFilter(keyword)),
            )
        if expected_type is not asyncio.CancelledError:
            _assert_sanitized(caught.value, cleanup_secret, "secret-commit-conflict")

    asyncio.run(scenario())
    assert inner.commits == 0
    assert inner.rollbacks == 1


def test_service_cleanup_cancellation_propagates_over_business_write_error() -> None:
    service_cls = _require_service_cls()
    store = _make_store(saved_searches=(_make_saved(1, keyword="дубль"),))
    inner = _require_uow_cls()(store, fail_on_exit=asyncio.CancelledError())
    service = service_cls(
        lambda: inner,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(asyncio.CancelledError):
            await service.create_saved_search(
                actor=OWNER_A_ACTOR,
                criteria=SearchCriteria(keyword=KeywordFilter("дубль")),
            )

    asyncio.run(scenario())
    assert inner.commits == 0
    assert inner.rollbacks == 1


def test_service_concurrent_quota_race_allows_only_tenth_active_search() -> None:
    service_cls = _require_service_cls()
    seeded = (
        *(_make_saved(i, keyword=f"слово{i}") for i in range(1, 9)),
        _make_saved(9, city_id=CITY_RETIRED_ID, name="Устаревший"),
    )
    store = _make_store(saved_searches=seeded)
    uow_cls = _require_uow_cls()
    next_ids = iter((_sid(610), _sid(611)))

    async def scenario() -> None:
        u1_ready = asyncio.Event()
        u2_ready = asyncio.Event()
        release_u1 = asyncio.Event()
        release_u2 = asyncio.Event()

        async def wait_u1() -> None:
            u1_ready.set()
            await release_u1.wait()

        async def wait_u2() -> None:
            u2_ready.set()
            await release_u2.wait()

        uow_1 = uow_cls(store, before_commit=wait_u1)
        uow_2 = uow_cls(store, before_commit=wait_u2)
        uows = iter((uow_1, uow_2))
        service = service_cls(
            lambda: next(uows),
            required_legal_versions=REQUIRED_LEGAL,
            clock=_default_clock,
            id_generator=lambda: next(next_ids),
        )

        async def run_first() -> SavedSearchView:
            return await service.create_saved_search(
                actor=OWNER_A_ACTOR,
                criteria=SearchCriteria(keyword=KeywordFilter("десятый")),
            )

        async def run_second() -> SavedSearchView:
            await u1_ready.wait()
            return await service.create_saved_search(
                actor=OWNER_A_ACTOR,
                criteria=SearchCriteria(keyword=KeywordFilter("одиннадцатый")),
            )

        t1 = asyncio.create_task(run_first())
        t2 = asyncio.create_task(run_second())
        await u2_ready.wait()
        release_u1.set()
        view = await t1
        release_u2.set()
        with pytest.raises(SavedSearchQuotaExceededError) as caught:
            await t2
        _assert_sanitized(caught.value)

        assert view.saved_search_id == _sid(610)
        assert view.alerts_enabled is False
        assert uow_1.commits == 1
        assert uow_1.rollbacks == 0
        assert uow_2.commits == 0
        assert uow_2.rollbacks == 1
        active_owned = [
            rec
            for rec in store.saved_searches.values()
            if rec.owner_user_id == OWNER_A_ID and not rec.is_removed
        ]
        assert len(active_owned) == 10

    asyncio.run(scenario())


def test_service_concurrent_equivalent_criteria_race_allows_single_winner() -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    uow_cls = _require_uow_cls()
    next_ids = iter((_sid(620), _sid(621)))

    async def scenario() -> None:
        u1_ready = asyncio.Event()
        u2_ready = asyncio.Event()
        release_u1 = asyncio.Event()
        release_u2 = asyncio.Event()

        async def wait_u1() -> None:
            u1_ready.set()
            await release_u1.wait()

        async def wait_u2() -> None:
            u2_ready.set()
            await release_u2.wait()

        uow_1 = uow_cls(store, before_commit=wait_u1)
        uow_2 = uow_cls(store, before_commit=wait_u2)
        uows = iter((uow_1, uow_2))
        service = service_cls(
            lambda: next(uows),
            required_legal_versions=REQUIRED_LEGAL,
            clock=_default_clock,
            id_generator=lambda: next(next_ids),
        )

        async def run_first() -> SavedSearchView:
            return await service.create_saved_search(
                actor=OWNER_A_ACTOR,
                criteria=SearchCriteria(keyword=KeywordFilter("балкон тихий")),
                name="Первый",
            )

        async def run_second() -> SavedSearchView:
            await u1_ready.wait()
            return await service.create_saved_search(
                actor=OWNER_A_ACTOR,
                criteria=SearchCriteria(keyword=KeywordFilter("тихий балкон")),
                name="Второй",
            )

        t1 = asyncio.create_task(run_first())
        t2 = asyncio.create_task(run_second())
        await u2_ready.wait()
        release_u1.set()
        view = await t1
        release_u2.set()
        with pytest.raises(DuplicateSavedSearchError) as caught:
            await t2
        _assert_sanitized(caught.value)

        assert view.saved_search_id == _sid(620)
        assert uow_1.commits == 1
        assert uow_2.commits == 0
        assert uow_2.rollbacks == 1
        assert set(store.saved_searches) == {_sid(620)}

    asyncio.run(scenario())


def test_service_concurrent_duplicate_precedence_over_quota_at_ten() -> None:
    service_cls = _require_service_cls()
    seeded = tuple(_make_saved(i, keyword=f"поиск{i}") for i in range(1, 10))
    store = _make_store(saved_searches=seeded)
    uow_cls = _require_uow_cls()
    next_ids = iter((_sid(630), _sid(631)))

    async def scenario() -> None:
        u2_ready = asyncio.Event()
        release_u2 = asyncio.Event()

        async def wait_u2() -> None:
            u2_ready.set()
            await release_u2.wait()

        uow_2 = uow_cls(store, before_commit=wait_u2)
        uow_1 = uow_cls(store)
        uows = iter((uow_2, uow_1))
        service = service_cls(
            lambda: next(uows),
            required_legal_versions=REQUIRED_LEGAL,
            clock=_default_clock,
            id_generator=lambda: next(next_ids),
        )

        t2 = asyncio.create_task(
            service.create_saved_search(
                actor=OWNER_A_ACTOR,
                criteria=SearchCriteria(keyword=KeywordFilter("центр студия")),
            )
        )
        await u2_ready.wait()
        view_1 = await service.create_saved_search(
            actor=OWNER_A_ACTOR,
            criteria=SearchCriteria(keyword=KeywordFilter("студия центр")),
        )
        release_u2.set()

        with pytest.raises(DuplicateSavedSearchError) as caught:
            await t2
        _assert_sanitized(caught.value)
        assert view_1.saved_search_id == _sid(631)
        assert uow_1.commits == 1
        assert uow_2.commits == 0
        assert uow_2.rollbacks == 1

    asyncio.run(scenario())


def test_service_concurrent_cross_owner_identical_criteria_merges_both() -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    uow_cls = _require_uow_cls()
    next_ids = iter((_sid(640), _sid(641)))

    async def scenario() -> None:
        a_ready = asyncio.Event()
        release_a = asyncio.Event()

        async def pause_a() -> None:
            a_ready.set()
            await release_a.wait()

        uow_a = uow_cls(store, before_commit=pause_a)
        uow_b = uow_cls(store)
        uows = iter((uow_a, uow_b))
        service = service_cls(
            lambda: next(uows),
            required_legal_versions=REQUIRED_LEGAL,
            clock=_default_clock,
            id_generator=lambda: next(next_ids),
        )

        task_a = asyncio.create_task(
            service.create_saved_search(
                actor=OWNER_A_ACTOR,
                criteria=SearchCriteria(keyword=KeywordFilter("балкон тихий")),
            )
        )
        await a_ready.wait()
        view_b = await service.create_saved_search(
            actor=OWNER_B_ACTOR,
            criteria=SearchCriteria(keyword=KeywordFilter("тихий балкон")),
        )
        release_a.set()
        view_a = await task_a

        assert view_a.owner_user_id == OWNER_A_ID
        assert view_b.owner_user_id == OWNER_B_ID
        assert uow_a.commits == 1
        assert uow_b.commits == 1
        assert set(store.saved_searches) == {_sid(640), _sid(641)}

    asyncio.run(scenario())


def test_service_concurrent_saved_search_id_collision_preserves_winner() -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    uow_cls = _require_uow_cls()

    async def scenario() -> None:
        u2_ready = asyncio.Event()
        release_u2 = asyncio.Event()

        async def wait_u2() -> None:
            u2_ready.set()
            await release_u2.wait()

        uow_2 = uow_cls(store, before_commit=wait_u2)
        uow_1 = uow_cls(store)
        uows = iter((uow_2, uow_1))
        service = service_cls(
            lambda: next(uows),
            required_legal_versions=REQUIRED_LEGAL,
            clock=_default_clock,
            id_generator=lambda: _sid(700),
        )

        t2 = asyncio.create_task(
            service.create_saved_search(
                actor=OWNER_B_ACTOR,
                criteria=SearchCriteria(keyword=KeywordFilter("второй")),
            )
        )
        await u2_ready.wait()
        winner = await service.create_saved_search(
            actor=OWNER_A_ACTOR,
            criteria=SearchCriteria(keyword=KeywordFilter("первый")),
        )
        release_u2.set()

        with pytest.raises(ConcurrentSavedSearchUpdateError) as caught:
            await t2
        _assert_sanitized(caught.value)
        assert winner.owner_user_id == OWNER_A_ID
        assert uow_1.commits == 1
        assert uow_2.commits == 0
        assert uow_2.rollbacks == 1
        assert store.saved_searches[_sid(700)].owner_user_id == OWNER_A_ID

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("drift_kind", "retry_error_type"),
    [
        ("user_removed", UnregisteredUserError),
        ("user_rebound", SavedSearchAccessDeniedError),
        ("legal_outdated", SavedSearchLegalRecordsRequiredError),
        ("access_revoked", SavedSearchAccessDeniedError),
        ("city_retired", InactiveCityError),
        ("city_merged", InactiveCityError),
        ("city_removed", UnknownCityError),
    ],
)
def test_service_concurrent_authoritative_drift_conflicts_and_fresh_retry_enforces(
    drift_kind: str, retry_error_type: type[BaseException]
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    uow_cls = _require_uow_cls()
    next_ids = iter((_sid(710), _sid(711)))

    async def scenario() -> None:
        staged = asyncio.Event()
        release = asyncio.Event()

        async def pause() -> None:
            staged.set()
            await release.wait()

        uow_conflict = uow_cls(store, before_commit=pause)
        uow_retry = uow_cls(store)
        uows = iter((uow_conflict, uow_retry))
        service = service_cls(
            lambda: next(uows),
            required_legal_versions=REQUIRED_LEGAL,
            clock=_default_clock,
            id_generator=lambda: next(next_ids),
        )

        task = asyncio.create_task(
            service.create_saved_search(
                actor=OWNER_A_ACTOR,
                criteria=SearchCriteria(city_id=CITY_ACTIVE_ID),
            )
        )
        await staged.wait()
        _apply_store_drift(store, drift_kind)
        release.set()

        with pytest.raises(ConcurrentSavedSearchUpdateError) as conflict_exc:
            await task
        _assert_sanitized(conflict_exc.value)
        assert uow_conflict.commits == 0
        assert uow_conflict.rollbacks == 1
        assert store.saved_searches == {}

        with pytest.raises(retry_error_type) as retry_exc:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR,
                criteria=SearchCriteria(city_id=CITY_ACTIVE_ID),
            )
        _assert_sanitized(retry_exc.value)
        assert uow_retry.commits == 0
        assert uow_retry.rollbacks == 1
        assert store.saved_searches == {}

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Final-review HOLD regression tests (F1-F6)
# ---------------------------------------------------------------------------


class _ThrowingDescriptorEntered:
    @property
    def identity_lookup(self) -> IdentityLookup:
        raise RuntimeError("secret-prop-boom")

    @property
    def access_policy(self) -> SavedSearchAccessPolicy:
        raise RuntimeError("secret-prop-boom")

    @property
    def city_catalog(self) -> CityCatalogPort:
        raise RuntimeError("secret-prop-boom")

    @property
    def saved_searches(self) -> SavedSearchRepository:
        raise RuntimeError("secret-prop-boom")

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


class _LazyPortsUnitOfWork(SavedSearchUnitOfWork):
    @property
    def required_legal_versions(self) -> RequiredLegalVersions:
        raise AssertionError("Creation requested read-side legal versions")

    @property
    def city_names(self) -> SavedSearchCityNames:
        raise AssertionError("Creation requested historical catalog")

    def __init__(
        self,
        inner: _SavedSearchUowContract,
        *,
        override_entered: object = _UNSET,
    ) -> None:
        self.inner = inner
        self._override_entered = override_entered
        self._entered = False
        self.enters = 0
        self.exits = 0

    def _require_entered(self) -> None:
        if not self._entered:
            raise RuntimeError("UoW ports are initialized during __aenter__")

    @property
    def identity_lookup(self) -> IdentityLookup:
        self._require_entered()
        return self.inner.identity_lookup

    @property
    def access_policy(self) -> SavedSearchAccessPolicy:
        self._require_entered()
        return self.inner.access_policy

    @property
    def city_catalog(self) -> CityCatalogPort:
        self._require_entered()
        return self.inner.city_catalog

    @property
    def saved_searches(self) -> SavedSearchRepository:
        self._require_entered()
        return self.inner.saved_searches

    async def __aenter__(self) -> SavedSearchUnitOfWork:
        await self.inner.__aenter__()
        self._entered = True
        self.enters += 1
        if self._override_entered is not _UNSET:
            return cast(SavedSearchUnitOfWork, self._override_entered)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.exits += 1
        self._entered = False
        await self.inner.__aexit__(exc_type, exc_value, traceback)

    async def commit(self) -> None:
        self._require_entered()
        await self.inner.commit()

    async def rollback(self) -> None:
        self._require_entered()
        await self.inner.rollback()


class _BadAckRepository(SavedSearchRepository):
    async def get_by_id(self, saved_search_id: SavedSearchId) -> SavedSearch | None:
        raise AssertionError("Creation requested saved-search get")

    def __init__(
        self,
        inner: SavedSearchRepository,
        *,
        bad_add_return: object = _UNSET,
    ) -> None:
        self._inner = inner
        self._bad_add_return = bad_add_return

    async def list_active_by_owner(
        self, owner_user_id: UserId
    ) -> tuple[SavedSearch, ...]:
        return await self._inner.list_active_by_owner(owner_user_id)

    async def add(self, saved_search: SavedSearch) -> None:
        if self._bad_add_return is not _UNSET:
            return cast(None, self._bad_add_return)
        await self._inner.add(saved_search)


class _BadAckUnitOfWork(SavedSearchUnitOfWork):
    @property
    def required_legal_versions(self) -> RequiredLegalVersions:
        raise AssertionError("Creation requested read-side legal versions")

    @property
    def city_names(self) -> SavedSearchCityNames:
        raise AssertionError("Creation requested historical catalog")

    def __init__(
        self,
        inner: _SavedSearchUowContract,
        *,
        bad_add_return: object = _UNSET,
        bad_commit_return: object = _UNSET,
        commit_persists: bool = False,
    ) -> None:
        self.inner = inner
        self._bad_commit_return = bad_commit_return
        self._commit_persists = commit_persists
        self._repo = _BadAckRepository(
            inner.saved_searches, bad_add_return=bad_add_return
        )
        self.commit_calls = 0

    @property
    def identity_lookup(self) -> IdentityLookup:
        return self.inner.identity_lookup

    @property
    def access_policy(self) -> SavedSearchAccessPolicy:
        return self.inner.access_policy

    @property
    def city_catalog(self) -> CityCatalogPort:
        return self.inner.city_catalog

    @property
    def saved_searches(self) -> SavedSearchRepository:
        return self._repo

    async def __aenter__(self) -> _BadAckUnitOfWork:
        await self.inner.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.inner.__aexit__(exc_type, exc_value, traceback)

    async def commit(self) -> None:
        self.commit_calls += 1
        if self._bad_commit_return is not _UNSET:
            if self._commit_persists:
                await self.inner.commit()
            return cast(None, self._bad_commit_return)
        await self.inner.commit()

    async def rollback(self) -> None:
        await self.inner.rollback()


def test_service_accepts_lazy_uow_ports_initialized_in_aenter() -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    inner = _require_uow_cls()(store)
    lazy_uow = _LazyPortsUnitOfWork(inner)
    service = service_cls(
        lambda: lazy_uow,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    view = asyncio.run(
        service.create_saved_search(
            actor=OWNER_A_ACTOR,
            criteria=SearchCriteria(city_id=CITY_ACTIVE_ID),
        )
    )

    assert view.saved_search_id == _sid(500)
    assert view.city_label == "Казань"
    assert lazy_uow.enters == 1
    assert lazy_uow.exits == 1
    assert inner.commits == 1
    assert inner.rollbacks == 0


@pytest.mark.parametrize(
    ("entered_obj", "secret"),
    [
        pytest.param(object(), None, id="missing_ports_on_entered"),
        pytest.param(
            _ThrowingDescriptorEntered(),
            "secret-prop-boom",
            id="throwing_descriptor_on_entered",
        ),
    ],
)
def test_service_sanitizes_malformed_entered_uow_and_throwing_descriptor(
    entered_obj: object, secret: str | None
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    inner = _require_uow_cls()(store)
    lazy_uow = _LazyPortsUnitOfWork(inner, override_entered=entered_obj)
    service = service_cls(
        lambda: lazy_uow,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(SavedSearchUnavailableError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria()
            )
        assert str(caught.value) == _UNAVAILABLE_MSG
        if secret is not None:
            _assert_sanitized(caught.value, secret)
        else:
            _assert_sanitized(caught.value)

    asyncio.run(scenario())
    assert lazy_uow.enters == 1
    assert lazy_uow.exits == 1
    assert inner.commits == 0
    assert inner.rollbacks == 1
    assert store.saved_searches == {}


@pytest.mark.parametrize("case_kind", ["no_observations", "missing_access_observation"])
def test_fixture_commit_rejects_omitted_owner_observations(case_kind: str) -> None:
    store = _make_store()
    uow = _require_uow_cls()(store)
    candidate = _make_saved(720, owner_user_id=OWNER_A_ID, keyword="балкон")

    async def scenario() -> None:
        with pytest.raises(ConcurrentSavedSearchUpdateError):
            async with uow:
                if case_kind == "missing_access_observation":
                    await uow.identity_lookup.get_by_telegram_user_id(OWNER_A_TG)
                await uow.saved_searches.add(candidate)
                await uow.commit()

    asyncio.run(scenario())
    assert uow.commits == 0
    assert uow.rollbacks == 1
    assert store.saved_searches == {}


def test_fixture_commit_rejects_wrong_owner_staging() -> None:
    store = _make_store()
    uow = _require_uow_cls()(store)
    candidate = _make_saved(721, owner_user_id=OWNER_A_ID, keyword="студия")

    async def scenario() -> None:
        with pytest.raises(ConcurrentSavedSearchUpdateError):
            async with uow:
                user_b = await uow.identity_lookup.get_by_telegram_user_id(OWNER_B_TG)
                assert user_b is not None
                assert (
                    await uow.access_policy.can_create_saved_search(OWNER_B_ID) is True
                )
                await uow.saved_searches.add(candidate)
                await uow.commit()

    asyncio.run(scenario())
    assert uow.commits == 0
    assert uow.rollbacks == 1
    assert store.saved_searches == {}


def test_fixture_commit_rejects_unchanged_denied_access() -> None:
    store = _make_store()
    store.access_by_user[OWNER_A_ID] = False
    uow = _require_uow_cls()(store)
    candidate = _make_saved(722, owner_user_id=OWNER_A_ID, keyword="парк")

    async def scenario() -> None:
        with pytest.raises(ConcurrentSavedSearchUpdateError):
            async with uow:
                user_a = await uow.identity_lookup.get_by_telegram_user_id(OWNER_A_TG)
                assert user_a is not None
                assert (
                    await uow.access_policy.can_create_saved_search(OWNER_A_ID) is False
                )
                await uow.saved_searches.add(candidate)
                await uow.commit()

    asyncio.run(scenario())
    assert uow.commits == 0
    assert uow.rollbacks == 1
    assert store.saved_searches == {}


@pytest.mark.parametrize(
    "case_kind", ["missing_required_versions", "required_versions_drifted"]
)
def test_fixture_commit_rejects_missing_or_drifted_required_legal_versions(
    case_kind: str,
) -> None:
    store = _make_store()
    if case_kind == "missing_required_versions":
        store.required_legal_versions = None
    uow_cls = _require_uow_cls()
    candidate = _make_saved(723, owner_user_id=OWNER_A_ID, keyword="вид")

    async def scenario() -> None:
        staged = asyncio.Event()
        release = asyncio.Event()

        async def pause() -> None:
            staged.set()
            await release.wait()

        uow = uow_cls(
            store,
            before_commit=pause if case_kind == "required_versions_drifted" else None,
        )

        async def worker() -> None:
            async with uow:
                await _observe_and_stage(
                    uow,
                    actor=OWNER_A_ACTOR,
                    owner_user_id=OWNER_A_ID,
                    candidate=candidate,
                )
                await uow.commit()

        if case_kind == "required_versions_drifted":
            task = asyncio.create_task(worker())
            await staged.wait()
            store.required_legal_versions = RequiredLegalVersions("2026-02", "2026-01")
            release.set()
            with pytest.raises(ConcurrentSavedSearchUpdateError):
                await task
        else:
            with pytest.raises(ConcurrentSavedSearchUpdateError):
                await worker()

        assert uow.commits == 0
        assert uow.rollbacks == 1
        assert store.saved_searches == {}

    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["cancel_during_auth", "cancel_during_commit"])
def test_service_preserves_original_cancellation_instance_over_cleanup_cancel(
    stage: str,
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    original_cancel = asyncio.CancelledError("original-cancel")
    cleanup_cancel = asyncio.CancelledError("cleanup-cancel")
    assert original_cancel is not cleanup_cancel

    inner = _require_uow_cls()(
        store,
        fail_on_commit=original_cancel if stage == "cancel_during_commit" else None,
        fail_on_exit=cleanup_cancel,
    )
    spy_uow = _SpyUnitOfWork(
        inner,
        identity_error=original_cancel if stage == "cancel_during_auth" else None,
    )
    service = service_cls(
        lambda: spy_uow,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(asyncio.CancelledError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria()
            )
        assert caught.value is original_cancel
        assert caught.value is not cleanup_cancel

    asyncio.run(scenario())
    assert inner.commits == 0
    assert inner.rollbacks == 1


@pytest.mark.parametrize(
    "case_kind",
    [
        "ctor_missing_legal_slot",
        "create_missing_actor_slot",
        "create_mutated_missing_legal_slot",
    ],
)
def test_service_constructor_and_pre_uow_validation_clear_exception_chains(
    case_kind: str,
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    uow_cls = _require_uow_cls()
    factory_calls = 0

    def uow_factory() -> SavedSearchUnitOfWork:
        nonlocal factory_calls
        factory_calls += 1
        return uow_cls(store)

    if case_kind == "ctor_missing_legal_slot":
        with pytest.raises(SavedSearchValidationError) as ctor_exc:
            service_cls(
                uow_factory,
                required_legal_versions=object.__new__(RequiredLegalVersions),
                clock=_default_clock,
                id_generator=_default_id_generator,
            )
        _assert_sanitized(ctor_exc.value)
        assert factory_calls == 0
        return

    service = service_cls(
        uow_factory,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )
    actor = (
        object.__new__(TrustedTelegramIdentity)
        if case_kind == "create_missing_actor_slot"
        else OWNER_A_ACTOR
    )
    if case_kind == "create_mutated_missing_legal_slot":
        object.__setattr__(
            service, "_required_legal_versions", object.__new__(RequiredLegalVersions)
        )

    async def scenario() -> None:
        with pytest.raises(SavedSearchValidationError) as caught:
            await service.create_saved_search(actor=actor, criteria=SearchCriteria())
        _assert_sanitized(caught.value)

    asyncio.run(scenario())
    assert factory_calls == 0


@pytest.mark.parametrize("bad_return", [False, "ok"])
def test_service_rejects_malformed_non_none_add_acknowledgment(
    bad_return: object,
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    inner = _require_uow_cls()(store)
    bad_uow = _BadAckUnitOfWork(inner, bad_add_return=bad_return)
    service = service_cls(
        lambda: bad_uow,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(SavedSearchUnavailableError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria()
            )
        assert str(caught.value) == _UNAVAILABLE_MSG
        _assert_sanitized(caught.value)

    asyncio.run(scenario())
    assert bad_uow.commit_calls == 0
    assert inner.commits == 0
    assert inner.rollbacks == 1
    assert store.saved_searches == {}


@pytest.mark.parametrize(
    ("bad_return", "persisted"),
    [
        pytest.param(False, False, id="false_uncommitted"),
        pytest.param("ok", False, id="str_uncommitted"),
        pytest.param(False, True, id="false_after_commit"),
    ],
)
def test_service_rejects_malformed_non_none_commit_acknowledgment(
    bad_return: object, persisted: bool
) -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    inner = _require_uow_cls()(store)
    bad_uow = _BadAckUnitOfWork(
        inner, bad_commit_return=bad_return, commit_persists=persisted
    )
    service = service_cls(
        lambda: bad_uow,
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=_default_id_generator,
    )

    async def scenario() -> None:
        with pytest.raises(SavedSearchUnavailableError) as caught:
            await service.create_saved_search(
                actor=OWNER_A_ACTOR, criteria=SearchCriteria()
            )
        assert str(caught.value) == _UNAVAILABLE_MSG
        _assert_sanitized(caught.value)

    asyncio.run(scenario())
    assert bad_uow.commit_calls == 1
    if persisted:
        assert inner.rollbacks == 0
        assert _sid(500) in store.saved_searches
    else:
        assert inner.commits == 0
        assert inner.rollbacks == 1
        assert store.saved_searches == {}


def test_create_distinguishes_explicit_zero_from_omitted_lower_bound() -> None:
    service_cls = _require_service_cls()
    store = _make_store()
    uow_cls = _require_uow_cls()
    next_ids = iter((_sid(730), _sid(731)))
    service = service_cls(
        lambda: uow_cls(store),
        required_legal_versions=REQUIRED_LEGAL,
        clock=_default_clock,
        id_generator=lambda: next(next_ids),
    )
    explicit_zero = SearchCriteria(
        price=PriceFilter(
            Currency.RUB, RentalPeriodUnit.DAY, Decimal("0"), Decimal("500")
        )
    )
    omitted_lower = SearchCriteria(
        price=PriceFilter(Currency.RUB, RentalPeriodUnit.DAY, None, Decimal("500"))
    )

    async def scenario() -> tuple[SavedSearchView, SavedSearchView]:
        view_zero = await service.create_saved_search(
            actor=OWNER_A_ACTOR, criteria=explicit_zero
        )
        view_omitted = await service.create_saved_search(
            actor=OWNER_A_ACTOR, criteria=omitted_lower
        )
        return view_zero, view_omitted

    view_zero, view_omitted = asyncio.run(scenario())
    persisted_zero = store.saved_searches[_sid(730)]
    persisted_omitted = store.saved_searches[_sid(731)]

    assert view_zero.criteria.price is not None
    assert persisted_zero.criteria.price is not None
    assert view_zero.criteria.price.min_amount == Decimal("0.00")
    assert persisted_zero.criteria.price.min_amount == Decimal("0.00")
    assert view_zero.criteria.price.max_amount == Decimal("500.00")
    assert persisted_zero.criteria.price.max_amount == Decimal("500.00")
    assert view_zero.display_title == "0.00–500.00 ₽/день"

    assert view_omitted.criteria.price is not None
    assert persisted_omitted.criteria.price is not None
    assert view_omitted.criteria.price.min_amount is None
    assert persisted_omitted.criteria.price.min_amount is None
    assert view_omitted.criteria.price.max_amount == Decimal("500.00")
    assert persisted_omitted.criteria.price.max_amount == Decimal("500.00")
    assert view_omitted.display_title == "до 500.00 ₽/день"
