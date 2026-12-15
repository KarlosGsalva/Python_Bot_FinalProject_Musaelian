"""E1 transaction, constraints and lease fencing against disposable PostgreSQL."""

import asyncio
import os
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from psycopg.errors import CheckViolation, InsufficientPrivilege
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from marketplace.db.engine import create_session_factory
from marketplace.db.settings import DatabaseSettings, migration_url_from_env
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.values import ListingId
from marketplace.listings.infrastructure.repository import (
    PostgresListingDraftRepository,
)
from marketplace.outbox.domain import (
    OutboxEvent,
    OutboxEventId,
    OutboxStatus,
    OutboxValidationError,
    create_pending_outbox_event,
)
from marketplace.outbox.infrastructure.repository import PostgresOutboxRepository

pytestmark = pytest.mark.postgres

NOW = datetime(2026, 12, 15, tzinfo=UTC)
LEASE_END = NOW + timedelta(seconds=30)
RETRY_AT = NOW + timedelta(minutes=5)
LISTING = UUID(int=80)
OWNER = UUID(int=90)
INSERT_EVENT = """
INSERT INTO marketplace.outbox_events (
    event_id, event_type, aggregate_type, aggregate_id, routing_key, payload,
    occurred_at, created_at, next_attempt_at
) VALUES (:id, 'event', 'LISTING', :aggregate, 'event', '{}'::jsonb, :now, :now, :now)
"""


def make_event(number: int = 1, created_at: datetime = NOW) -> OutboxEvent:
    return create_pending_outbox_event(
        event_id=OutboxEventId(UUID(int=number)),
        aggregate_id=LISTING,
        aggregate_type="LISTING",
        event_type="listing.availability.changed.v1",
        routing_key="listing.availability.changed.v1",
        payload={"listing_id": str(LISTING), "details": [{"eligible": True}]},
        occurred_at=NOW,
        created_at=created_at,
        correlation_id="req.ntf-04",
    )


@pytest.fixture
def database(
    database_settings: DatabaseSettings,
) -> Iterator[tuple[DatabaseSettings, AsyncEngine, asyncio.Runner]]:
    command.upgrade(Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head")
    migrator = create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    engine = create_async_engine(
        database_settings.database_url,
        hide_parameters=True,
        connect_args={"options": "-c timezone=Europe/Bucharest"},
    )
    cleanup = text(
        "TRUNCATE marketplace.outbox_events, marketplace.listing_photos, marketplace.listings"
    )
    with asyncio.Runner() as runner:
        try:
            with migrator.begin() as conn:
                conn.execute(cleanup)
            yield database_settings, engine, runner
        finally:
            runner.run(engine.dispose())
            try:
                with migrator.begin() as conn:
                    conn.execute(cleanup)
                    conn.execute(
                        text("DELETE FROM marketplace.users WHERE user_id = :owner"),
                        {"owner": OWNER},
                    )
            finally:
                migrator.dispose()


type Database = tuple[DatabaseSettings, AsyncEngine, asyncio.Runner]


async def write_draft_and_event(session: AsyncSession) -> None:
    await session.execute(
        text(
            "INSERT INTO marketplace.users (user_id, telegram_user_id, display_name, "
            "created_at, updated_at) VALUES (:owner, 987654321, 'Owner', :now, :now)"
        ),
        {"owner": OWNER, "now": NOW},
    )
    await PostgresListingDraftRepository(session).add(
        ListingDraft(ListingId(LISTING), UserId(OWNER), "Camera kit", NOW, NOW)
    )
    await PostgresOutboxRepository(session).add(make_event())


async def stored_ids(engine: AsyncEngine) -> tuple[list[UUID], list[UUID]]:
    async with engine.connect() as conn:
        drafts = await conn.scalars(text("SELECT listing_id FROM marketplace.listings"))
        outbox = await conn.scalars(
            text("SELECT event_id FROM marketplace.outbox_events")
        )
        return list(drafts), list(outbox)


def test_draft_and_event_rollback_and_commit_together(database: Database) -> None:
    settings, engine, runner = database
    sessions = create_session_factory(engine)

    async def verify() -> None:
        async with sessions() as session:
            await session.begin()
            await write_draft_and_event(session)
            assert await stored_ids(engine) == ([], [])
            await session.rollback()
        assert await stored_ids(engine) == ([], [])

        async with sessions.begin() as session:
            await write_draft_and_event(session)
        await engine.dispose()
        fresh = create_async_engine(settings.database_url, hide_parameters=True)
        try:
            assert await stored_ids(fresh) == ([LISTING], [make_event().event_id.value])
        finally:
            await fresh.dispose()

    runner.run(verify())


def test_runtime_role_can_read_insert_and_update_but_cannot_delete(
    database: Database,
) -> None:
    _, engine, runner = database

    async def verify() -> None:
        async with engine.begin() as conn:
            assert await conn.scalar(text("SELECT current_user")) == "marketplace_app"
            event_id = make_event().event_id.value
            await conn.execute(
                text(INSERT_EVENT), {"id": event_id, "aggregate": LISTING, "now": NOW}
            )
            result = await conn.execute(
                text(
                    "UPDATE marketplace.outbox_events SET last_error_code = 'ROUTE_FAILED' "
                    "RETURNING status, publish_attempts, last_error_code"
                )
            )
            assert result.one() == ("PENDING", 0, "ROUTE_FAILED")
        with pytest.raises(ProgrammingError) as error:
            async with engine.begin() as conn:
                await conn.execute(text("DELETE FROM marketplace.outbox_events"))
        assert isinstance(error.value.orig, InsufficientPrivilege)
        assert await stored_ids(engine) == ([], [event_id])

    runner.run(verify())


@pytest.mark.parametrize(
    ("assignments", "constraint"),
    (
        ("event_type = ' '", "event_type_nonblank"),
        ("aggregate_type = ' '", "aggregate_type_nonblank"),
        ("routing_key = ' '", "routing_key_nonblank"),
        ("payload = '[]'::jsonb", "payload_object"),
        ("payload = 'null'::jsonb", "payload_object"),
        ("status = 'UNKNOWN'", "status"),
        ("publish_attempts = -1", "publish_attempts"),
        ("published_at = :now", "status_fields"),
        ("status = 'PUBLISHED', publish_attempts = 1", "status_fields"),
        ("status = 'PUBLISHED', published_at = :now", "status_fields"),
        (
            "status = 'PUBLISHED', published_at = :now, publish_attempts = 1, "
            "locked_by = 'relay', lease_expires_at = :now",
            "status_fields",
        ),
        ("locked_by = 'relay', publish_attempts = 1", "lease_pair"),
        ("lease_expires_at = :now, publish_attempts = 1", "lease_pair"),
        ("locked_by = 'relay', lease_expires_at = :now", "lease_pair"),
        (
            "locked_by = ' ', lease_expires_at = :now, publish_attempts = 1",
            "lease_pair",
        ),
        ("correlation_id = 'invalid id'", "correlation_id"),
        ("last_error_code = ' '", "last_error_code"),
    ),
)
def test_database_checks_are_null_safe(
    database: Database, assignments: str, constraint: str
) -> None:
    _, engine, runner = database

    async def verify() -> None:
        with pytest.raises(IntegrityError) as error:
            async with engine.begin() as conn:
                await conn.execute(
                    text(INSERT_EVENT),
                    {"id": UUID(int=1), "aggregate": LISTING, "now": NOW},
                )
                await conn.execute(
                    text(f"UPDATE marketplace.outbox_events SET {assignments}"),
                    {"now": NOW},
                )
        assert isinstance(error.value.orig, CheckViolation)
        assert error.value.orig.diag.constraint_name == f"ck_outbox_{constraint}"
        assert await stored_ids(engine) == ([], [])

    runner.run(verify())


def test_overlapping_claims_skip_locked_rows_in_queue_order(database: Database) -> None:
    _, engine, runner = database
    sessions = create_session_factory(engine)

    async def verify() -> None:
        due = [
            make_event(i, NOW if i % 2 else NOW - timedelta(seconds=1))
            for i in range(1, 7)
        ]
        future = make_event(7, RETRY_AT)
        async with sessions.begin() as session:
            for event in [*reversed(due), future]:
                await PostgresOutboxRepository(session).add(event)

        first_has_locks = asyncio.Event()
        second_has_locks = asyncio.Event()

        async def claim(worker: str) -> tuple[OutboxEvent, ...]:
            if worker == "second":
                await first_has_locks.wait()
            async with sessions.begin() as session:
                batch = await PostgresOutboxRepository(session).claim_pending_batch(
                    worker_id=worker, now=NOW, lease_seconds=30, limit=3
                )
                if worker == "first":
                    first_has_locks.set()
                    await second_has_locks.wait()
                else:
                    second_has_locks.set()
                return batch

        first, second = await asyncio.wait_for(
            asyncio.gather(claim("first"), claim("second")), timeout=10
        )
        expected_order = [due[i - 1] for i in (2, 4, 6, 1, 3, 5)]
        assert first == tuple(
            replace(
                event, locked_by="first", lease_expires_at=LEASE_END, publish_attempts=1
            )
            for event in expected_order[:3]
        )
        assert second == tuple(
            replace(
                event,
                locked_by="second",
                lease_expires_at=LEASE_END,
                publish_attempts=1,
            )
            for event in expected_order[3:]
        )
        assert len({event.event_id for event in (*first, *second)}) == 6
        async with sessions.begin() as session:
            assert (
                await PostgresOutboxRepository(session).claim_pending_batch(
                    worker_id="third", now=NOW, lease_seconds=30, limit=7
                )
                == ()
            )

    runner.run(verify())


async def read_lease(session: AsyncSession) -> tuple[object, ...]:
    row = await session.execute(
        text(
            "SELECT event_id, status, locked_by, lease_expires_at, publish_attempts, "
            "published_at, next_attempt_at, last_error_code FROM marketplace.outbox_events"
        )
    )
    return tuple(row.one())


@pytest.mark.parametrize("reclaimer", ("W1", "W2"))
def test_expired_lease_reclaim_fences_stale_publish_and_release(
    database: Database, reclaimer: str
) -> None:
    _, engine, runner = database
    sessions = create_session_factory(engine)
    outbox_event = make_event()
    event_id = outbox_event.event_id

    async def verify() -> None:
        async with sessions.begin() as session:
            await PostgresOutboxRepository(session).add(outbox_event)
        async with sessions.begin() as session:
            (first,) = await PostgresOutboxRepository(session).claim_pending_batch(
                worker_id="W1", now=NOW, lease_seconds=30, limit=1
            )
            assert first == replace(
                outbox_event,
                locked_by="W1",
                lease_expires_at=LEASE_END,
                publish_attempts=1,
            )
        async with sessions.begin() as session:
            repo = PostgresOutboxRepository(session)
            assert (
                await repo.claim_pending_batch(
                    worker_id=reclaimer,
                    now=LEASE_END - timedelta(microseconds=1),
                    lease_seconds=30,
                    limit=1,
                )
                == ()
            )
            (second,) = await repo.claim_pending_batch(
                worker_id=reclaimer, now=LEASE_END, lease_seconds=30, limit=1
            )
            second_expiry = LEASE_END + timedelta(seconds=30)
            assert second == replace(
                first,
                locked_by=reclaimer,
                lease_expires_at=second_expiry,
                publish_attempts=2,
            )
        async with sessions.begin() as session:
            repo = PostgresOutboxRepository(session)
            assert not await repo.mark_published(
                event_id=event_id,
                worker_id="W1",
                claimed_attempt=1,
                published_at=LEASE_END,
            )
            assert not await repo.release_lease(
                event_id=event_id,
                worker_id="W1",
                claimed_attempt=1,
                next_attempt_at=RETRY_AT,
                error_code="STRAY_FAILURE",
            )
            if reclaimer != "W1":
                assert not await repo.mark_published(
                    event_id=event_id,
                    worker_id="W1",
                    claimed_attempt=2,
                    published_at=LEASE_END,
                )
            assert await read_lease(session) == (
                event_id.value,
                "PENDING",
                reclaimer,
                second_expiry,
                2,
                None,
                NOW,
                None,
            )
        async with sessions.begin() as session:
            assert await PostgresOutboxRepository(session).mark_published(
                event_id=event_id,
                worker_id=reclaimer,
                claimed_attempt=2,
                published_at=LEASE_END,
            )
        async with sessions.begin() as session:
            repo = PostgresOutboxRepository(session)
            assert await read_lease(session) == (
                event_id.value,
                "PUBLISHED",
                None,
                None,
                2,
                LEASE_END,
                NOW,
                None,
            )
            assert (
                await repo.claim_pending_batch(
                    worker_id=reclaimer, now=RETRY_AT, lease_seconds=30, limit=1
                )
                == ()
            )
            assert not await repo.mark_published(
                event_id=event_id,
                worker_id=reclaimer,
                claimed_attempt=2,
                published_at=RETRY_AT,
            )

    runner.run(verify())


def test_released_lease_respects_backoff_until_due(database: Database) -> None:
    _, engine, runner = database
    sessions = create_session_factory(engine)
    outbox_event = make_event()
    event_id = outbox_event.event_id

    async def verify() -> None:
        async with sessions.begin() as session:
            await PostgresOutboxRepository(session).add(outbox_event)
        async with sessions.begin() as session:
            (first,) = await PostgresOutboxRepository(session).claim_pending_batch(
                worker_id=" W1 ", now=NOW, lease_seconds=30, limit=1
            )
            assert first.locked_by == "W1"
        async with sessions.begin() as session:
            assert await PostgresOutboxRepository(session).release_lease(
                event_id=event_id,
                worker_id="W1",
                claimed_attempt=1,
                next_attempt_at=RETRY_AT,
                error_code=" ROUTE_FAILED ",
            )
        async with sessions.begin() as session:
            repo = PostgresOutboxRepository(session)
            assert await read_lease(session) == (
                event_id.value,
                "PENDING",
                None,
                None,
                1,
                None,
                RETRY_AT,
                "ROUTE_FAILED",
            )
            assert (
                await repo.claim_pending_batch(
                    worker_id="W2",
                    now=RETRY_AT - timedelta(microseconds=1),
                    lease_seconds=30,
                    limit=1,
                )
                == ()
            )
            (second,) = await repo.claim_pending_batch(
                worker_id="W2", now=RETRY_AT, lease_seconds=30, limit=1
            )
            assert second == replace(
                first,
                locked_by="W2",
                lease_expires_at=RETRY_AT + timedelta(seconds=30),
                next_attempt_at=RETRY_AT,
                publish_attempts=2,
                last_error_code="ROUTE_FAILED",
            )
        async with sessions.begin() as session:
            assert await PostgresOutboxRepository(session).mark_published(
                event_id=event_id,
                worker_id="W2",
                claimed_attempt=2,
                published_at=RETRY_AT,
            )
            assert (await read_lease(session))[-1] is None

    runner.run(verify())


@pytest.mark.parametrize(
    ("method", "field", "bad_value"),
    (
        ("claim_pending_batch", "worker_id", " "),
        ("claim_pending_batch", "worker_id", "x" * 65),
        ("claim_pending_batch", "now", NOW.replace(tzinfo=None)),
        ("claim_pending_batch", "lease_seconds", True),
        ("claim_pending_batch", "lease_seconds", 0),
        ("claim_pending_batch", "limit", 1.5),
        ("claim_pending_batch", "limit", 0),
        ("mark_published", "event_id", UUID(int=1)),
        ("mark_published", "worker_id", " "),
        ("mark_published", "claimed_attempt", False),
        ("mark_published", "claimed_attempt", 0),
        ("mark_published", "published_at", NOW.replace(tzinfo=None)),
        ("release_lease", "event_id", UUID(int=1)),
        ("release_lease", "worker_id", " "),
        ("release_lease", "claimed_attempt", 0),
        ("release_lease", "next_attempt_at", NOW.replace(tzinfo=None)),
        ("release_lease", "error_code", " "),
        ("release_lease", "error_code", "x" * 65),
    ),
)
def test_invalid_relay_input_leaves_pending_work_unmodified(
    database: Database, method: str, field: str, bad_value: object
) -> None:
    _, engine, runner = database
    sessions = create_session_factory(engine)
    outbox_event = make_event()
    fences = {
        "event_id": outbox_event.event_id,
        "worker_id": "W1",
        "claimed_attempt": 1,
    }
    kwargs: dict[str, dict[str, Any]] = {
        "claim_pending_batch": {
            "worker_id": "W1",
            "now": NOW,
            "lease_seconds": 30,
            "limit": 1,
        },
        "mark_published": {**fences, "published_at": NOW},
        "release_lease": {
            **fences,
            "next_attempt_at": RETRY_AT,
            "error_code": "ROUTE_FAILED",
        },
    }
    kwargs[method][field] = bad_value

    async def verify() -> None:
        async with sessions.begin() as session:
            repo = PostgresOutboxRepository(session)
            await repo.add(outbox_event)
            initial = await read_lease(session)
            with pytest.raises(OutboxValidationError, match=field):
                await getattr(repo, method)(**kwargs[method])
            assert await read_lease(session) == initial

    runner.run(verify())


def test_add_rejects_non_events_and_published_events(database: Database) -> None:
    _, engine, runner = database
    sessions = create_session_factory(engine)
    published = replace(
        make_event(),
        status=OutboxStatus.PUBLISHED,
        published_at=NOW,
        publish_attempts=1,
    )

    async def verify() -> None:
        async with sessions.begin() as session:
            repo = PostgresOutboxRepository(session)
            with pytest.raises(OutboxValidationError):
                await repo.add({})  # ty: ignore[invalid-argument-type]
            with pytest.raises(OutboxValidationError, match="PENDING"):
                await repo.add(published)
        assert await stored_ids(engine) == ([], [])

    runner.run(verify())
