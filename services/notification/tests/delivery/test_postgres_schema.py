"""Revision 0003 checks exercised through the restricted runtime role."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from psycopg import errors
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from notification.db.engine import (
    create_notification_database_engine,
    create_notification_session_factory,
)
from notification.db.settings import NotificationDatabaseSettings
from notification.delivery.domain import values as v
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.infrastructure import mapping
from notification.delivery.infrastructure.tables import delivery_attempts as attempts
from notification.delivery.infrastructure.tables import delivery_jobs as jobs

pytestmark = pytest.mark.postgres

NOW = datetime(2026, 12, 21, 12, 30, 45, 654321, tzinfo=UTC)
LATER = NOW + timedelta(seconds=1)
LATE_ACK = NOW + timedelta(days=2)
CATEGORY = v.NotificationCategory.LISTING_MODERATION_APPROVED
INTENT = v.LogicalNotificationIntent(
    v.SourceEventId(UUID(int=1)),
    CATEGORY.value,
    CATEGORY,
    v.RecipientUserId(UUID(int=2)),
    v.TargetEntityId(UUID(int=3)),
    1,
    LATER,
    "trace.moderation_1",
)
JOB = Job(v.NotificationJobId(UUID(int=4)), INTENT, NOW)
ID = v.DeliveryAttemptId(UUID(int=5))
ACTIVE = JOB.start_attempt(
    ID, destination_id=v.TelegramDestinationId(2**63 - 1), started_at=NOW
)
ACK = ACTIVE.record_telegram_acknowledgement(
    ID, telegram_message_id=v.TelegramMessageId(2**63 - 1), acknowledged_at=LATER
)
FAILED = ACTIVE.record_recoverable_failure(
    ID,
    failed_at=LATER,
    error_code="TELEGRAM_RATE_LIMITED",
    retry_after=timedelta(seconds=57, microseconds=19),
)
UNKNOWN = ACTIVE.record_unknown_outcome(ID, recorded_at=LATER, reason_code="timeout")
SUPPRESSED = JOB.suppress(
    suppressed_at=LATER, reason_code="superseded"
).record_broker_delivery_acknowledgement(acknowledged_at=LATE_ACK)
DEFERRED = replace(
    JOB,
    consecutive_revalidation_deferrals=5,
    deferral_until=NOW + timedelta(hours=2),
    next_attempt_at=NOW + timedelta(hours=3),
    updated_at=NOW + timedelta(hours=1),
)
TERMINATED = DEFERRED.terminate(
    terminated_at=NOW + timedelta(hours=3),
    reason_code="REVALIDATION_UNAVAILABLE_EXHAUSTED",
)


SECOND_ID = v.DeliveryAttemptId(UUID(int=6))
SECOND_START = NOW + timedelta(minutes=2)
RETRIED = replace(
    ACTIVE,
    attempts=(
        *UNKNOWN.attempts,
        replace(
            ACTIVE.attempts[0],
            attempt_number=2,
            attempt_id=SECOND_ID,
            started_at=SECOND_START,
            destination_id=v.TelegramDestinationId(99),
        ),
    ),
    updated_at=SECOND_START,
).record_telegram_acknowledgement(
    SECOND_ID,
    telegram_message_id=v.TelegramMessageId(11),
    acknowledged_at=SECOND_START + timedelta(seconds=1),
)


@pytest.fixture
def database(
    notification_database_settings: NotificationDatabaseSettings,
) -> NotificationDatabaseSettings:
    command.upgrade(Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head")
    return notification_database_settings


@asynccontextmanager
async def transaction(
    settings: NotificationDatabaseSettings,
) -> AsyncGenerator[AsyncSession]:
    engine = create_notification_database_engine(settings)
    try:
        async with create_notification_session_factory(engine)() as session:
            await session.begin()
            try:
                yield session
            finally:
                await session.rollback()
    finally:
        await engine.dispose()


async def reject(
    session: AsyncSession,
    table: sa.Table,
    data: dict[str, object],
    constraint: str,
    violation: type[errors.IntegrityError] = errors.CheckViolation,
) -> None:
    with pytest.raises(IntegrityError) as caught:
        async with session.begin_nested():
            await session.execute(table.insert(), data)
    error = caught.value.orig
    assert isinstance(error, violation)
    assert error.diag.constraint_name == constraint


def test_job_constraints(database: NotificationDatabaseSettings) -> None:
    async def check() -> None:
        async with transaction(database) as session:
            for job, suffix, changes in [
                (JOB, "claim_version", {"claim_version": -1}),
                (JOB, "lease_pair", {"locked_by": "x"}),
                (JOB, "lease_pair", {"lease_expires_at": NOW}),
                (JOB, "lease_pair", {"locked_by": "x", "lease_expires_at": NOW}),
                (
                    JOB,
                    "lease_pair",
                    {
                        "locked_by": "bad id",
                        "lease_expires_at": NOW,
                        "claim_version": 1,
                    },
                ),
                (
                    ACK,
                    "terminal_unleased",
                    {"locked_by": "x", "lease_expires_at": NOW, "claim_version": 1},
                ),
                (JOB, "category_event", {"category": "LISTING_MODERATION_REJECTED"}),
                (JOB, "content_version", {"content_version": 0}),
                (JOB, "correlation_id", {"correlation_id": "bad code"}),
                # Multiple checks reject unknown enum names. PostgreSQL reports
                # the first failing constraint in alphabetical order.
                (JOB, "schedule", {"status": "UNSUPPORTED"}),
                (SUPPRESSED, "terminal_reason", {"terminal_reason_code": None}),
                (TERMINATED, "terminal_reason", {"terminal_reason_code": "bad code"}),
                (JOB, "terminal_reason", {"terminal_reason_code": "unexpected"}),
                (SUPPRESSED, "suppressed_at", {"suppressed_at": None}),
                (TERMINATED, "terminated_at", {"terminated_at": None}),
                (SUPPRESSED, "terminal_at", {"terminal_at": LATE_ACK}),
                (TERMINATED, "terminal_at", {"terminal_at": NOW}),
                (ACK, "terminal_at", {"terminal_at": None}),
                (JOB, "terminal_at", {"terminal_at": NOW}),
                (
                    TERMINATED,
                    "deferral_count",
                    {"consecutive_revalidation_deferrals": -1},
                ),
                (DEFERRED, "schedule", {"deferral_until": None}),
                (DEFERRED, "schedule", {"next_attempt_at": None}),
                (DEFERRED, "schedule", {"next_attempt_at": NOW}),
                (ACTIVE, "schedule", {"next_attempt_at": LATER}),
                (SUPPRESSED, "timestamps", {"updated_at": LATER}),
                (JOB, "row_version", {"row_version": 0}),
            ]:
                await reject(
                    session,
                    jobs,
                    mapping.job_insert_values(job) | changes,
                    f"ck_delivery_jobs_{suffix}",
                )
            data = mapping.job_insert_values(JOB)
            await session.execute(jobs.insert(), data)
            await reject(
                session,
                jobs,
                data | {"job_id": UUID(int=7)},
                "uq_delivery_jobs_source_event_id",
                errors.UniqueViolation,
            )

    asyncio.run(check())


def attempt_data(job: Job) -> dict[str, object]:
    return mapping.attempt_insert_values(job.job_id, job.attempts[0])


def test_attempt_constraints(database: NotificationDatabaseSettings) -> None:
    async def check() -> None:
        async with transaction(database) as session:
            await session.execute(jobs.insert(), mapping.job_insert_values(JOB))
            for job, suffix, changes in [
                (ACTIVE, "number", {"attempt_number": 0}),
                (ACTIVE, "channel", {"channel": "SMS"}),
                (ACTIVE, "destination_id", {"destination_id": 0}),
                (
                    ACTIVE,
                    "completion",
                    {
                        "outcome": "PENDING",
                        "completed_at": LATER,
                        "outcome_code": "bad",
                    },
                ),
                (ACTIVE, "completion", {"completed_at": LATER}),
                (ACK, "completion", {"completed_at": None}),
                (ACK, "completion", {"telegram_message_id": None}),
                (ACK, "completion", {"telegram_message_id": 0}),
                (FAILED, "completion", {"completed_at": None}),
                (FAILED, "completion", {"outcome_code": None}),
                (UNKNOWN, "completion", {"outcome_code": "raw text"}),
                (FAILED, "completion", {"retry_after_microseconds": -1}),
                (FAILED, "completion", {"outcome_code": "TELEGRAM_REJECTED_5XX"}),
                (UNKNOWN, "completion", {"retry_after_microseconds": 1}),
            ]:
                await reject(
                    session,
                    attempts,
                    attempt_data(job) | changes,
                    f"ck_delivery_attempts_{suffix}",
                )
            await reject(
                session,
                attempts,
                attempt_data(ACTIVE) | {"job_id": UUID(int=12)},
                "delivery_attempts_job_id_fkey",
                errors.ForeignKeyViolation,
            )

    asyncio.run(check())


@pytest.mark.parametrize(("job", "index"), [(ACTIVE, "active"), (ACK, "acknowledged")])
def test_unique_attempts(
    database: NotificationDatabaseSettings, job: Job, index: str
) -> None:
    async def check() -> None:
        async with transaction(database) as session:
            data = mapping.job_insert_values(job)
            await session.execute(jobs.insert(), data)
            other = UUID(int=7)
            await session.execute(
                jobs.insert(), data | {"job_id": other, "source_event_id": UUID(int=8)}
            )
            attempt = attempt_data(job)
            await session.execute(attempts.insert(), attempt)
            await reject(
                session,
                attempts,
                attempt | {"job_id": other},
                "delivery_attempts_pkey",
                errors.UniqueViolation,
            )
            await reject(
                session,
                attempts,
                attempt_data(UNKNOWN) | {"attempt_id": UUID(int=9)},
                "uq_delivery_attempts_job_number",
                errors.UniqueViolation,
            )
            await reject(
                session,
                attempts,
                attempt | {"attempt_id": UUID(int=9), "attempt_number": 2},
                f"uq_delivery_attempts_one_{index}_per_job",
                errors.UniqueViolation,
            )

    asyncio.run(check())


def test_physical_columns_and_retention_index(
    database: NotificationDatabaseSettings,
) -> None:
    async def check() -> None:
        async with transaction(database) as session:
            for table in (jobs, attempts):
                columns = await session.scalars(
                    sa.text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema='notification' AND table_name=:name"
                    ),
                    {"name": table.name},
                )
                assert set(columns) == set(table.c.keys())
            assert "destination_id" not in jobs.c
            for suffix, expression, status in [
                ("claimable_due", "next_attempt_at, accepted_at", "PENDING"),
                ("in_progress_recovery", "lease_expires_at, updated_at", "IN_PROGRESS"),
            ]:
                ddl = await session.scalar(
                    sa.text("SELECT pg_get_indexdef(cast(:name as regclass))"),
                    {"name": "notification.ix_delivery_jobs_" + suffix},
                )
                assert f"COALESCE({expression}), job_id) WHERE" in ddl and status in ddl
            checks = await session.scalars(
                sa.text(
                    "SELECT conname FROM pg_constraint WHERE contype='c' "
                    "AND connamespace='notification'::regnamespace"
                )
            )
            assert {"ck_delivery_jobs_status", "ck_delivery_attempts_outcome"} <= set(
                checks
            )
            definition = await session.scalar(
                sa.text(
                    "SELECT pg_get_indexdef('notification.ix_delivery_jobs_terminal_retention'::regclass)"
                )
            )
            assert "(terminal_at, job_id) WHERE (terminal_at IS NOT NULL)" in definition

    asyncio.run(check())


def assert_utc(job: Job) -> None:
    timestamps = [
        job.accepted_at,
        job.intent.occurred_at,
        job.updated_at,
        job.broker_delivery_acknowledged_at,
        job.suppressed_at,
        job.terminated_at,
        job.next_attempt_at,
        job.deferral_until,
    ]
    for attempt in job.attempts:
        timestamps.extend((attempt.started_at, attempt.completed_at))
        if attempt.acceptance_evidence:
            timestamps.append(attempt.acceptance_evidence.acknowledged_at)
    if job.acceptance_evidence:
        timestamps.append(job.acceptance_evidence.acknowledged_at)
    for timestamp in timestamps:
        if timestamp is not None:
            assert timestamp.tzinfo is UTC
            assert timestamp.utcoffset() == timedelta(0)


@pytest.mark.parametrize(
    "job",
    [JOB, ACTIVE, ACK, FAILED, UNKNOWN, SUPPRESSED, TERMINATED, DEFERRED, RETRIED],
    ids=lambda job: job.status.name,
)
def test_non_utc_round_trip(database: NotificationDatabaseSettings, job: Job) -> None:
    async def check() -> None:
        async with transaction(database) as session:
            await session.execute(jobs.insert(), mapping.job_insert_values(job))
            for attempt in job.attempts:
                await session.execute(
                    attempts.insert(),
                    mapping.attempt_insert_values(job.job_id, attempt),
                )
            await session.execute(sa.text("SET LOCAL TIME ZONE 'Europe/Bucharest'"))
            result = await session.execute(
                sa.select(jobs, attempts)
                .select_from(jobs.outerjoin(attempts))
                .where(jobs.c.job_id == job.job_id.value)
                .order_by(attempts.c.attempt_number)
            )
            batch = result.mappings().all()
            row = batch[0]
            assert row["accepted_at"].utcoffset() != timedelta(0)
            assert row["occurred_at"] > row["accepted_at"]
            if job.attempts:
                assert row["started_at"].utcoffset() != timedelta(0)
            if job is SUPPRESSED:
                assert row["terminal_at"] == row["suppressed_at"] < row["updated_at"]
            if job is TERMINATED:
                assert row["consecutive_revalidation_deferrals"] == 5
            version, restored = mapping.restore_job(batch)
            assert version == 1
            assert restored == job
            assert_utc(restored)

    asyncio.run(check())


def test_mutable_column_updates(database: NotificationDatabaseSettings) -> None:
    async def check() -> None:
        async with transaction(database) as session:
            await session.execute(jobs.insert(), mapping.job_insert_values(ACTIVE))
            await session.execute(attempts.insert(), attempt_data(ACTIVE))
            await session.execute(
                attempts.update()
                .where(attempts.c.attempt_id == ID.value)
                .values(mapping.attempt_completion_values(ACK.attempts[0]))
            )
            await session.execute(
                jobs.update()
                .where(jobs.c.job_id == JOB.job_id.value)
                .values(mapping.job_update_values(ACK) | {"row_version": 2})
            )
            result = await session.execute(
                sa.select(jobs, attempts)
                .select_from(jobs.join(attempts))
                .where(jobs.c.job_id == JOB.job_id.value)
            )
            assert mapping.restore_job(result.mappings().all()) == (2, ACK)

    asyncio.run(check())
