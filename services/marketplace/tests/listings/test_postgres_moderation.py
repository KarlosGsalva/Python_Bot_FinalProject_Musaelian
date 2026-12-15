"""MOD-001–009 and DB3/DB9–DB11 through the real moderation transaction."""

import asyncio
import os
from collections.abc import Awaitable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
from pathlib import Path
from typing import TypedDict
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, RowMapping, create_engine, event, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from marketplace.db.engine import create_session_factory
from marketplace.db.settings import DatabaseSettings, migration_url_from_env
from marketplace.discovery.domain.location import CityId, GeoPoint
from marketplace.identity.application.bootstrap import SuperModeratorBootstrapService
from marketplace.identity.application.grants import ModeratorGrantService
from marketplace.identity.application.ports import AuthorizationDeniedError
from marketplace.identity.application.rate_limits import PreventiveRateLimitService
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.permissions import AdminPermission
from marketplace.identity.domain.rate_limits import RateLimitDecision
from marketplace.identity.domain.values import (
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.identity.infrastructure.uow import PostgresIdentityUnitOfWork
from marketplace.listings.application.drafts import (
    ListingDraftService,
    LocationDraftInput,
)
from marketplace.listings.application.moderation import ListingModerationService
from marketplace.listings.application.moderation_ports import (
    ModerationDecisionResult,
    SubmissionWithdrawalResult,
)
from marketplace.listings.application.submission import ListingSubmissionService
from marketplace.listings.domain.eligibility import ListingStatus
from marketplace.listings.domain.moderation import (
    ListingRejectionReasonCode,
    ModerationConflictError,
    ModerationDecisionId,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.submission import (
    ListingSubmission,
    ModerationListing,
    SubmissionId,
)
from marketplace.listings.domain.values import ListingCategory, ListingId
from marketplace.listings.infrastructure.moderation_repository import (
    PostgresModerationRepository,
    PostgresModerationUnitOfWork,
)
from marketplace.listings.infrastructure.submission_repository import (
    PostgresListingSubmissionUnitOfWork,
)
from marketplace.listings.infrastructure.uow import PostgresListingDraftUnitOfWork
from marketplace.outbox.domain import OutboxEvent, OutboxEventId
from marketplace.outbox.infrastructure.repository import PostgresOutboxRepository

pytestmark = pytest.mark.postgres

START = datetime(2026, 12, 15, 9, tzinfo=UTC)
NOW = START + timedelta(hours=1)
CREATED = NOW + timedelta(seconds=1)
VERSIONS = RequiredLegalVersions("terms-v2", "privacy-v3")
OWNER, MODERATOR, OTHER, SUPER_MODERATOR = (UserId(UUID(int=i)) for i in range(1, 5))
PERMISSION = AdminPermission.MODERATE_LISTINGS
CITY = CityId(UUID(int=20))
POINT = GeoPoint(Decimal("55.755800"), Decimal("37.617300"))
CORRELATION = "moderation.test-01"
NOTE = "Check against a prior report."
REASON = ListingRejectionReasonCode.INVALID_PRICE_OR_LOCATION
REASON_TEXT = "Confirm the rental location."
TABLES = (
    "listings",
    "listing_submissions",
    "listing_moderation_decisions",
    "outbox_events",
)
CLEANUP = text(
    "TRUNCATE marketplace.outbox_events, marketplace.listing_admin_audit_records, "
    "marketplace.listing_moderation_decisions, marketplace.listing_submissions, "
    "marketplace.listing_photos, marketplace.listings, marketplace.city_catalog, "
    "marketplace.permission_audit_records, marketplace.administrative_access_permissions, "
    "marketplace.administrative_access, marketplace.direct_contact_disclosure_events, "
    "marketplace.user_legal_record_events, marketplace.users"
)


def actor(user_id: UserId) -> TrustedTelegramIdentity:
    return TrustedTelegramIdentity(TelegramUserId(user_id.value.int))


class DecisionArguments(TypedDict):
    actor: TrustedTelegramIdentity
    submission_id: SubmissionId
    required_versions: RequiredLegalVersions
    internal_note: str


class AllowSubmission:
    async def consume(
        self, *, key: str, max_requests: int, window_seconds: int
    ) -> RateLimitDecision:
        assert key and (max_requests, window_seconds) == (10, 3600)
        return RateLimitDecision(True, max_requests, max_requests - 1, 0)


class Database:
    def __init__(self, engine: AsyncEngine, runner: asyncio.Runner) -> None:
        self.engine = engine
        self.run = runner.run
        self.sessions = create_session_factory(engine)
        self.event_ids = count(1000)
        self.decision_ids = count(2000)
        self.moderation = ListingModerationService(
            self.moderation_uow,
            clock=lambda: NOW,
            decision_id_factory=lambda: ModerationDecisionId(
                UUID(int=next(self.decision_ids))
            ),
        )

    def identity_uow(self) -> PostgresIdentityUnitOfWork:
        return PostgresIdentityUnitOfWork(self.sessions, clock=lambda: START)

    def moderation_uow(self) -> PostgresModerationUnitOfWork:
        return PostgresModerationUnitOfWork(
            self.sessions,
            clock=lambda: CREATED,
            correlation_id=CORRELATION,
            event_id_factory=lambda: OutboxEventId(UUID(int=next(self.event_ids))),
        )

    async def initialize(self) -> None:
        for user_id in (OWNER, MODERATOR, OTHER, SUPER_MODERATOR):
            identity = IdentityService(
                self.identity_uow,
                user_id_factory=lambda user_id=user_id: user_id,
                clock=lambda: START,
            )
            await identity.register(
                actor=actor(user_id),
                display_name="Registered user",
                accepted_terms_version=VERSIONS.terms_version,
                acknowledged_privacy_notice_version=VERSIONS.privacy_notice_version,
                required_versions=VERSIONS,
            )
        await SuperModeratorBootstrapService(
            self.identity_uow,
            owner_telegram_user_id=actor(SUPER_MODERATOR).telegram_user_id,
        ).bootstrap()
        await self.change_permission(MODERATOR)
        await self.change_permission(OTHER)

    async def change_permission(self, target: UserId, *, revoke: bool = False) -> None:
        service = ModeratorGrantService(self.identity_uow, clock=lambda: NOW)
        change = service.revoke_permissions if revoke else service.grant_permissions
        await change(
            actor=actor(SUPER_MODERATOR),
            target_user_id=target,
            permissions=frozenset({PERMISSION}),
            reason="Listing queue",
            required_versions=VERSIONS,
        )

    async def draft(self, listing_id: ListingId) -> None:
        service = ListingDraftService(
            lambda: PostgresListingDraftUnitOfWork(self.sessions),
            clock=lambda: START,
            listing_id_factory=lambda: listing_id,
        )
        await service.create_draft(
            actor=actor(OWNER),
            required_versions=VERSIONS,
            title="Camera kit",
            description="Camera and lens kit",
            rental_terms="Pickup at noon",
            category=ListingCategory.PHOTO_VIDEO,
            price=RentalPrice(Decimal("20.00"), Currency.EUR, RentalPeriodUnit.DAY),
            location=LocationDraftInput(CITY, POINT),
            photos=["second", "first"],
        )

    async def submit(
        self, listing_id: ListingId, number: int, *, at: datetime = START
    ) -> ListingSubmission:
        service = ListingSubmissionService(
            lambda: PostgresListingSubmissionUnitOfWork(self.sessions),
            clock=lambda: at,
            submission_id_factory=lambda: SubmissionId(UUID(int=number)),
            rate_limiter=PreventiveRateLimitService(AllowSubmission()),
        )
        result = await service.submit_listing(
            actor=actor(OWNER), listing_id=listing_id, required_versions=VERSIONS
        )
        return result.submission

    async def pending(
        self, number: int = 101, *, at: datetime = START
    ) -> ListingSubmission:
        listing_id = ListingId(UUID(int=number))
        await self.draft(listing_id)
        return await self.submit(listing_id, number, at=at)

    async def decide(
        self,
        submission: ListingSubmission,
        *,
        reject: bool = False,
        by: UserId = MODERATOR,
    ) -> ModerationDecisionResult:
        args: DecisionArguments = {
            "actor": actor(by),
            "submission_id": submission.submission_id,
            "required_versions": VERSIONS,
            "internal_note": f" {NOTE} ",
        }
        if reject:
            return await self.moderation.reject_submission(
                **args, reason_code=REASON, reason_text=f" {REASON_TEXT} "
            )
        return await self.moderation.approve_submission(**args)

    async def withdraw(
        self, submission: ListingSubmission
    ) -> SubmissionWithdrawalResult:
        return await self.moderation.withdraw_own_submission(
            actor=actor(OWNER),
            listing_id=submission.listing_id,
            required_versions=VERSIONS,
        )

    async def sql(self, sql: str, **parameters: object) -> list[RowMapping]:
        async with self.engine.begin() as connection:
            rows = await connection.execute(text(sql), parameters)
            return list(rows.mappings()) if rows.returns_rows else []

    async def snapshot(self) -> list[list[RowMapping]]:
        return [
            await self.sql(f"SELECT xmin, * FROM marketplace.{table} ORDER BY 2")
            for table in TABLES
        ]


@pytest.fixture
def db(database_settings: DatabaseSettings) -> Iterator[Database]:
    command.upgrade(Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head")
    migrator = create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    engine = create_async_engine(
        database_settings.database_url,
        hide_parameters=True,
        isolation_level="SERIALIZABLE",
        connect_args={"options": "-c timezone=Europe/Bucharest"},
    )
    try:
        with migrator.begin() as connection:
            connection.execute(CLEANUP)
            connection.execute(
                text(
                    "INSERT INTO marketplace.city_catalog "
                    "(city_id, country_code, name_ru, region_name, created_at, updated_at) "
                    "VALUES (:id, 'RU', 'Город', 'Регион', :at, :at)"
                ),
                {"id": CITY.value, "at": START},
            )
        with asyncio.Runner() as runner:
            database = Database(engine, runner)
            try:
                runner.run(database.initialize())
                yield database
            finally:
                runner.run(engine.dispose())
    finally:
        try:
            with migrator.begin() as connection:
                connection.execute(CLEANUP)
        finally:
            migrator.dispose()


async def stale_queue_rows(db: Database) -> None:
    for number, update, value in (
        (201, "status = 'DRAFT', active_submission_id = NULL", None),
        (202, "active_submission_id = :value", UUID(int=999)),
        (203, "content_version = :value", 2),
        (204, "owner_user_id = :value", OTHER.value),
    ):
        stale = await db.pending(number)
        await db.sql(
            f"UPDATE marketplace.listings SET {update} WHERE listing_id = :id",
            id=stale.listing_id.value,
            value=value,
        )


def test_queue_reads_current_submissions_in_one_fifo_query(db: Database) -> None:
    statements: list[str] = []

    def record(connection: Connection, _: object, sql: str, *args: object) -> None:
        assert connection.get_isolation_level() == "READ COMMITTED"
        if sql.startswith("SELECT ") and (
            "marketplace.listings" in sql or "marketplace.listing_submissions" in sql
        ):
            statements.append(sql)

    async def verify() -> None:
        assert (await db.sql("SHOW timezone"))[0]["TimeZone"] == "Europe/Bucharest"
        assert (await db.sql("SHOW server_version_num"))[0][
            "server_version_num"
        ].startswith("17")
        late = await db.pending(100, at=START + timedelta(minutes=1))
        second = await db.pending(102)
        first = await db.pending(101)
        await db.sql(
            "UPDATE marketplace.listings SET is_restricted = TRUE WHERE listing_id = :id",
            id=first.listing_id.value,
        )
        await stale_queue_rows(db)
        event.listen(db.engine.sync_engine, "before_cursor_execute", record)
        try:
            queue = await db.moderation.list_pending_queue(
                actor=actor(MODERATOR), required_versions=VERSIONS
            )
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", record)
        (sql,) = statements
        assert "JOIN marketplace.listings" in sql and "listing_photos" not in sql
        assert (
            "ORDER BY marketplace.listing_submissions.submitted_at ASC, marketplace.listing_submissions.submission_id ASC"
            in sql
        )
        assert tuple(entry.submission for entry in queue) == (first, second, late)
        assert [entry.listing_is_restricted for entry in queue] == [True, False, False]

    db.run(verify())


@pytest.mark.parametrize("authorized", [True, False])
def test_queue_empty_or_denied(db: Database, authorized: bool) -> None:
    queue_queries: list[str] = []

    def record(_: Connection, __: object, sql: str, *args: object) -> None:
        if "marketplace.listings" in sql or "marketplace.listing_submissions" in sql:
            queue_queries.append(sql)

    async def verify() -> None:
        if not authorized:
            await db.pending()
        event.listen(db.engine.sync_engine, "before_cursor_execute", record)
        try:
            if authorized:
                assert (
                    await db.moderation.list_pending_queue(
                        actor=actor(MODERATOR), required_versions=VERSIONS
                    )
                    == ()
                )
            else:
                with pytest.raises(AuthorizationDeniedError):
                    await db.moderation.list_pending_queue(
                        actor=actor(OWNER), required_versions=VERSIONS
                    )
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", record)
        assert len(queue_queries) == int(authorized)

    db.run(verify())


def assert_closed_listing(
    listing: RowMapping,
    closed: RowMapping,
    target: ListingSubmission,
    *,
    status: str,
    restricted: bool = False,
) -> None:
    assert listing["listing_id"] == target.listing_id.value
    assert listing["status"] == ("DRAFT" if status == "WITHDRAWN" else status)
    assert listing["is_active"] is (status == "APPROVED")
    assert listing["is_restricted"] is restricted
    assert listing["content_version"] == target.content_version
    assert listing["approved_content_version"] == (
        target.content_version if status == "APPROVED" else None
    )
    assert listing["active_submission_id"] is None
    assert listing["updated_at"] == NOW
    assert listing["row_version"] == 3
    assert (closed["submission_id"], closed["status"], closed["row_version"]) == (
        target.submission_id.value,
        status,
        2,
    )
    assert closed["submitted_at"] == target.submitted_at


def assert_decision(
    row: RowMapping,
    result: ModerationDecisionResult,
    target: ListingSubmission,
    *,
    rejected: bool,
) -> None:
    assert row["decision_id"] == result.decision.decision_id.value
    assert row["listing_id"] == target.listing_id.value
    assert row["submission_id"] == target.submission_id.value
    assert row["moderator_user_id"] == result.decision.moderator_user_id.value
    assert row["content_version"] == target.content_version
    assert row["outcome"] == ("REJECTED" if rejected else "APPROVED")
    assert row["decided_at"] == NOW
    assert row["internal_note"] == NOTE
    assert row["reason_code"] == (REASON.value if rejected else None)
    assert row["reason_text"] == (REASON_TEXT if rejected else None)


def assert_outbox(
    row: RowMapping,
    result: ModerationDecisionResult,
    target: ListingSubmission,
    *,
    rejected: bool,
    restricted: bool,
) -> None:
    event_type = f"listing.moderation.{'rejected' if rejected else 'approved'}.v1"
    assert row["event_type"] == row["routing_key"] == event_type
    assert row["aggregate_type"] == "LISTING"
    assert row["aggregate_id"] == target.listing_id.value
    assert row["event_id"] == UUID(int=1000)
    assert row["status"] == "PENDING" and row["publish_attempts"] == 0
    assert row["correlation_id"] == CORRELATION
    assert row["occurred_at"] == NOW
    assert row["created_at"] == row["next_attempt_at"] == CREATED
    details = (
        {"reason_code": REASON.value, "reason_text": REASON_TEXT}
        if rejected
        else {"is_public_eligible": not restricted}
    )
    assert row["payload"] == {
        "event_id": str(row["event_id"]),
        "event_type": event_type,
        "occurred_at": "2026-12-15T10:00:00Z",
        "correlation_id": CORRELATION,
        "listing_id": str(target.listing_id.value),
        "owner_user_id": str(OWNER.value),
        "content_version": target.content_version,
        "decision_id": str(result.decision.decision_id.value),
        "submission_id": str(target.submission_id.value),
        **details,
    }


@pytest.mark.parametrize(
    ("reject", "restricted"), [(False, False), (False, True), (True, False)]
)
def test_decision_is_durable_and_outbox_payload_is_exact(
    db: Database, reject: bool, restricted: bool
) -> None:
    target = db.run(db.pending())
    if restricted:
        db.run(db.sql("UPDATE marketplace.listings SET is_restricted = TRUE"))
    result = db.run(db.decide(target, reject=reject))
    assert result.listing.draft.photos == ("second", "first")
    db.run(db.engine.dispose())
    (listing,), (closed,), (decision,), (outbox,) = db.run(db.snapshot())
    assert_closed_listing(
        listing,
        closed,
        target,
        status="REJECTED" if reject else "APPROVED",
        restricted=restricted,
    )
    assert closed["content_snapshot"]["location"]["coordinates"] == {
        "latitude": "55.755800",
        "longitude": "37.617300",
    }
    assert_decision(decision, result, target, rejected=reject)
    assert_outbox(outbox, result, target, rejected=reject, restricted=restricted)
    assert (
        db.run(
            db.sql("SELECT file_id FROM marketplace.listing_photos ORDER BY position")
        )[1]["file_id"]
        == "first"
    )


def test_owner_withdrawal_leaves_no_decision_or_event(db: Database) -> None:
    target = db.run(db.pending())
    db.run(db.withdraw(target))
    state = db.run(db.snapshot())
    (listing,), (closed,), decisions, events = state
    assert_closed_listing(listing, closed, target, status="WITHDRAWN")
    assert decisions == events == []
    with pytest.raises(ModerationConflictError):
        db.run(db.decide(target))
    assert db.run(db.snapshot()) == state


@pytest.mark.parametrize("reject", [False, True])
def test_resubmission_retains_history_and_rejects_stale_decisions(
    db: Database, reject: bool
) -> None:
    target = db.run(db.pending())
    db.run(db.decide(target, reject=True) if reject else db.withdraw(target))
    _, (original,), decisions, outbox = db.run(db.snapshot())
    current = db.run(db.submit(target.listing_id, 102, at=NOW))
    state = db.run(db.snapshot())
    (listing,), (historical, pending), retained_decisions, retained_outbox = state
    assert historical == original
    assert pending["submission_id"] == current.submission_id.value
    assert pending["status"] == "PENDING"
    assert listing["active_submission_id"] == current.submission_id.value
    assert retained_decisions == decisions and retained_outbox == outbox
    with pytest.raises(ModerationConflictError):
        db.run(db.decide(target))
    assert db.run(db.snapshot()) == state


def synchronize_listing_saves(
    monkeypatch: pytest.MonkeyPatch, *, first: ListingStatus | None = None
) -> None:
    save = PostgresModerationRepository.save_listing
    barrier = asyncio.Barrier(2)
    first_saved = asyncio.Event()

    async def synchronized(
        repo: PostgresModerationRepository, listing: ModerationListing
    ) -> None:
        await barrier.wait()
        if first is not None and listing.status is not first:
            await first_saved.wait()
        await save(repo, listing)
        if listing.status is first:
            first_saved.set()

    monkeypatch.setattr(PostgresModerationRepository, "save_listing", synchronized)


async def race[T, U](
    left: Awaitable[T], right: Awaitable[U]
) -> tuple[T | BaseException, U | BaseException]:
    async with asyncio.timeout(10):
        first, second = await asyncio.gather(left, right, return_exceptions=True)
    return first, second


def test_competing_moderators_commit_one_decision(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = db.run(db.pending())
    synchronize_listing_saves(monkeypatch)
    results = db.run(race(db.decide(target), db.decide(target, reject=True, by=OTHER)))
    (winner,) = [item for item in results if isinstance(item, ModerationDecisionResult)]
    (loser,) = [item for item in results if item is not winner]
    assert isinstance(loser, ModerationConflictError)
    (listing,), (closed,), (decision,), (outbox,) = db.run(db.snapshot())
    rejected = winner.listing.status is ListingStatus.REJECTED
    assert_closed_listing(
        listing, closed, target, status=winner.submission.status.value
    )
    assert_decision(decision, winner, target, rejected=rejected)
    assert_outbox(outbox, winner, target, rejected=rejected, restricted=False)


@pytest.mark.parametrize("first", [ListingStatus.DRAFT, ListingStatus.APPROVED])
def test_withdrawal_racing_decision_has_one_winner(
    db: Database, monkeypatch: pytest.MonkeyPatch, first: ListingStatus
) -> None:
    target = db.run(db.pending())
    synchronize_listing_saves(monkeypatch, first=first)
    withdrawal, approval = db.run(race(db.withdraw(target), db.decide(target)))
    (listing,), (closed,), decisions, events = db.run(db.snapshot())
    if first is ListingStatus.DRAFT:
        assert isinstance(withdrawal, SubmissionWithdrawalResult)
        assert isinstance(approval, ModerationConflictError)
        assert_closed_listing(listing, closed, target, status="WITHDRAWN")
        assert decisions == events == []
    else:
        assert isinstance(withdrawal, ModerationConflictError)
        assert isinstance(approval, ModerationDecisionResult)
        assert_closed_listing(listing, closed, target, status="APPROVED")
        (decision,), (outbox,) = decisions, events
        assert_decision(decision, approval, target, rejected=False)
        assert_outbox(outbox, approval, target, rejected=False, restricted=False)


async def wait_for_blocked_gate(engine: AsyncEngine) -> None:
    async with engine.connect() as observer:
        while not await observer.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                "WHERE datname = current_database() AND usename = current_user "
                "AND query LIKE 'SELECT%administrative_access%FOR SHARE%' "
                "AND cardinality(pg_blocking_pids(pid)) > 0)"
            )
        ):
            await observer.rollback()
            await asyncio.sleep(0)


async def observe_revocation_race(
    db: Database,
    target: ListingSubmission,
    *,
    reject: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    locked = asyncio.Event()
    release = asyncio.Event()
    commit = PostgresIdentityUnitOfWork.commit

    async def pause_before_commit(uow: PostgresIdentityUnitOfWork) -> None:
        locked.set()
        await release.wait()
        await commit(uow)

    monkeypatch.setattr(PostgresIdentityUnitOfWork, "commit", pause_before_commit)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        revoke = tasks.create_task(db.change_permission(MODERATOR, revoke=True))
        await locked.wait()
        decision = asyncio.ensure_future(db.decide(target, reject=reject))
        try:
            await wait_for_blocked_gate(db.engine)
            assert not decision.done()
        finally:
            release.set()
            await revoke
            with pytest.raises(AuthorizationDeniedError):
                await decision


@pytest.mark.parametrize("reject", [False, True])
def test_supermoderator_revocation_rolls_back_moderation_at_commit_gate(
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
    reject: bool,
) -> None:
    target = db.run(db.pending())
    before = db.run(db.snapshot())
    writes: list[str] = []

    def record(_: Connection, __: object, sql: str, *args: object) -> None:
        if sql.startswith(("UPDATE ", "INSERT ")) and any(
            f"marketplace.{table} " in sql for table in TABLES
        ):
            writes.append(sql)

    event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        db.run(
            observe_revocation_race(db, target, reject=reject, monkeypatch=monkeypatch)
        )
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    assert [sql.split()[1 if sql.startswith("UPDATE") else 2] for sql in writes] == [
        f"marketplace.{table}" for table in TABLES
    ]
    assert db.run(db.snapshot()) == before
    (audit,) = db.run(
        db.sql(
            "SELECT * FROM marketplace.permission_audit_records WHERE action = 'REVOKE'"
        )
    )
    assert audit["actor_user_id"] == SUPER_MODERATOR.value
    assert audit["target_user_id"] == MODERATOR.value
    assert audit["permissions"] == [PERMISSION.name]


@pytest.mark.parametrize("fail_at", ["outbox", "commit"])
def test_failed_transaction_rolls_back_every_moderation_write(
    db: Database, monkeypatch: pytest.MonkeyPatch, fail_at: str
) -> None:
    target = db.run(db.pending())
    before = db.run(db.snapshot())
    add = PostgresOutboxRepository.add
    written: list[OutboxEventId] = []

    async def write(repo: PostgresOutboxRepository, event: OutboxEvent) -> None:
        await add(repo, event)
        written.append(event.event_id)
        if fail_at == "outbox":
            raise RuntimeError("Injected outbox failure")

    async def abort(_: PostgresModerationUnitOfWork) -> None:
        raise RuntimeError("Injected commit failure")

    monkeypatch.setattr(PostgresOutboxRepository, "add", write)
    if fail_at == "commit":
        monkeypatch.setattr(PostgresModerationUnitOfWork, "commit", abort)
    with pytest.raises(RuntimeError, match=f"Injected {fail_at} failure"):
        db.run(db.decide(target))
    assert written == [OutboxEventId(UUID(int=1000))]
    assert db.run(db.snapshot()) == before


@pytest.mark.parametrize("duplicate", ["submission", "decision"])
def test_decision_unique_conflicts_are_translated(
    db: Database,
    duplicate: str,
) -> None:
    first = db.run(db.pending())
    decision = db.run(db.decide(first)).decision
    second = db.run(db.pending(102))
    repeated = (
        replace(decision, decision_id=ModerationDecisionId(UUID(int=9999)))
        if duplicate == "submission"
        else replace(
            decision, submission_id=second.submission_id, listing_id=second.listing_id
        )
    )
    before = db.run(db.snapshot())

    async def verify() -> None:
        async with db.moderation_uow() as uow:
            await uow.moderation.add_decision(repeated)

    with pytest.raises(ModerationConflictError):
        db.run(verify())
    assert db.run(db.snapshot()) == before
