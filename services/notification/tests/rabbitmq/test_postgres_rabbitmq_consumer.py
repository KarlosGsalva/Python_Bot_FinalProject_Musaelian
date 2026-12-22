"""Live disposable PostgreSQL + RabbitMQ integration tests for NTF-12b consumer."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol
from uuid import UUID, uuid4

import aio_pika
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncEngine

from notification.db.engine import (
    create_notification_database_engine,
    create_notification_session_factory,
)
from notification.db.settings import (
    NotificationDatabaseSettings,
    notification_migration_url_from_env,
)
from notification.delivery.application.acceptance import (
    AcceptNotificationIntentResult,
    NotificationDeliveryAcceptanceService,
)
from notification.delivery.application.ports import ConcurrentNotificationUpdateError
from notification.delivery.domain import values as v
from notification.delivery.domain.lifecycle import NotificationDeliveryJob
from notification.delivery.infrastructure.consumer import RabbitMQNotificationConsumer
from notification.delivery.infrastructure.consumer_types import (
    CONFLICTING_NOTIFICATION_INTENT,
    ConsumeOutcome,
    ConsumerBackoffPolicy,
)
from notification.delivery.infrastructure.envelope import MALFORMED_ENVELOPE
from notification.delivery.infrastructure.tables import delivery_attempts, delivery_jobs
from notification.delivery.infrastructure.uow import (
    PostgresNotificationDeliveryUnitOfWork,
)
from notification.rabbitmq.settings import (
    MARKETPLACE_EVENTS_EXCHANGE,
    NOTIFICATION_LISTING_MODERATION_QUEUE,
    NotificationRabbitMQSettings,
)

pytestmark = [pytest.mark.postgres, pytest.mark.rabbitmq]

_NOW = datetime(2026, 12, 22, 10, 0, 0, 123456, tzinfo=UTC)


class _RabbitMQTestConfig(Protocol):
    @property
    def publisher_url(self) -> str: ...
    @property
    def consumer(self) -> NotificationRabbitMQSettings: ...


def _prepare_database() -> None:
    alembic_ini = Path(__file__).resolve().parents[2] / "alembic.ini"
    command.upgrade(Config(str(alembic_ini)), "head")
    migrator = create_engine(
        notification_migration_url_from_env(os.environ), hide_parameters=True
    )
    try:
        with migrator.begin() as conn:
            conn.execute(sa.text("TRUNCATE TABLE notification.delivery_jobs CASCADE"))
    finally:
        migrator.dispose()


def _moderation_message(
    *,
    event_id: UUID | None = None,
    approved: bool = True,
    content_version: object = 1,
    correlation_id: str | None = "corr-live-12b",
    raw_body: bytes | None = None,
) -> tuple[UUID, aio_pika.Message, str]:
    eid = event_id or uuid4()
    event_type = (
        "listing.moderation.approved.v1"
        if approved
        else "listing.moderation.rejected.v1"
    )
    details: dict[str, object] = (
        {"is_public_eligible": True}
        if approved
        else {
            "reason_code": "MISSING_PHOTO",
            "reason_text": "Добавьте реальную фотографию",
        }
    )
    payload: dict[str, object] = {
        "event_id": str(eid),
        "event_type": event_type,
        "occurred_at": "2026-12-22T10:00:00.123456Z",
        "correlation_id": correlation_id,
        "listing_id": str(uuid4()),
        "owner_user_id": str(uuid4()),
        "content_version": content_version,
        "decision_id": str(uuid4()),
        "submission_id": str(uuid4()),
        **details,
    }
    body = raw_body if raw_body is not None else json.dumps(payload).encode("utf-8")
    msg = aio_pika.Message(
        body=body,
        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
        content_type="application/json",
        content_encoding="utf-8",
        message_id=str(eid),
        correlation_id=correlation_id,
        type=event_type,
        timestamp=_NOW,
        app_id="marketplace",
    )
    return eid, msg, event_type


async def _publish(publisher_url: str, message: aio_pika.Message, key: str) -> None:
    conn = await aio_pika.connect(publisher_url, timeout=5.0)
    try:
        ch = await conn.channel(publisher_confirms=True, on_return_raises=True)
        exchange = await ch.get_exchange(MARKETPLACE_EVENTS_EXCHANGE, ensure=True)
        await exchange.publish(message, routing_key=key, mandatory=True, timeout=5.0)
    finally:
        await conn.close()


async def _queue_depth(consumer_url: str) -> int:
    conn = await aio_pika.connect(consumer_url, timeout=5.0)
    try:
        ch = await conn.channel(publisher_confirms=False)
        queue = await ch.get_queue(NOTIFICATION_LISTING_MODERATION_QUEUE, ensure=True)
        return queue.declaration_result.message_count or 0
    finally:
        await conn.close()


async def _job_count(engine: AsyncEngine) -> int:
    async with engine.connect() as conn:
        count = await conn.scalar(sa.select(sa.func.count()).select_from(delivery_jobs))
        return int(count or 0)


async def _row_version(engine: AsyncEngine, job_id: UUID) -> int:
    async with engine.connect() as conn:
        ver = await conn.scalar(
            sa.select(delivery_jobs.c.row_version).where(
                delivery_jobs.c.job_id == job_id
            )
        )
        assert ver is not None
        return int(ver)


def _make_uow_factory(
    engine: AsyncEngine,
) -> tuple[NotificationDeliveryAcceptanceService, list[datetime]]:
    sessions = create_notification_session_factory(engine)
    clock_box = [_NOW]
    svc = NotificationDeliveryAcceptanceService(
        lambda: PostgresNotificationDeliveryUnitOfWork(sessions),
        clock=lambda: clock_box[0],
        job_id_factory=lambda: v.NotificationJobId(uuid4()),
    )
    return svc, clock_box


def test_end_to_end_approved_rejected_minimization_and_restart(
    notification_database_settings: NotificationDatabaseSettings,
    notification_rabbitmq_test_config: _RabbitMQTestConfig,
) -> None:
    _prepare_database()
    pub_url = notification_rabbitmq_test_config.publisher_url
    consumer_settings = notification_rabbitmq_test_config.consumer
    assert pub_url not in repr(notification_rabbitmq_test_config)
    assert consumer_settings.rabbitmq_url not in repr(notification_rabbitmq_test_config)

    async def exercise() -> None:
        eid1, msg1, key1 = _moderation_message(approved=True)
        eid2, msg2, key2 = _moderation_message(approved=False, correlation_id=None)
        await _publish(pub_url, msg1, key1)
        await _publish(pub_url, msg2, key2)

        engine = create_notification_database_engine(notification_database_settings)
        try:
            sessions = create_notification_session_factory(engine)
            svc, clock_box = _make_uow_factory(engine)
            async with RabbitMQNotificationConsumer(
                consumer_settings,
                svc,
                lambda: PostgresNotificationDeliveryUnitOfWork(sessions),
                clock=lambda: clock_box[0],
            ) as consumer:
                r1 = await consumer.consume_once()
                r2 = await consumer.consume_once()
                r3 = await consumer.consume_once()
            assert r1.outcome is ConsumeOutcome.ACCEPTED and r1.broker_ack_recorded
            assert r2.outcome is ConsumeOutcome.ACCEPTED and r2.broker_ack_recorded
            assert r3.outcome is ConsumeOutcome.IDLE
            assert await _queue_depth(consumer_settings.rabbitmq_url) == 0
        finally:
            await engine.dispose()

        fresh = create_notification_database_engine(notification_database_settings)
        try:
            sessions = create_notification_session_factory(fresh)
            async with PostgresNotificationDeliveryUnitOfWork(sessions) as uow:
                j1 = await uow.jobs.get_by_source_event_id(v.SourceEventId(eid1))
                j2 = await uow.jobs.get_by_source_event_id(v.SourceEventId(eid2))
                assert j1 is not None and j1.broker_delivery_acknowledged_at == _NOW
                assert j2 is not None and j2.broker_delivery_acknowledged_at == _NOW
                assert j2.intent.correlation_id is None
                assert "Добавьте" not in repr(j2)
        finally:
            await fresh.dispose()

    asyncio.run(exercise())


def test_concurrent_identical_deliveries_and_duplicate_preserves_attempts(
    notification_database_settings: NotificationDatabaseSettings,
    notification_rabbitmq_test_config: _RabbitMQTestConfig,
) -> None:
    _prepare_database()
    pub_url = notification_rabbitmq_test_config.publisher_url
    consumer_settings = notification_rabbitmq_test_config.consumer

    async def exercise() -> None:
        eid, msg, key = _moderation_message(approved=True)
        await _publish(pub_url, msg, key)
        await _publish(pub_url, msg, key)

        engine = create_notification_database_engine(notification_database_settings)
        try:
            sessions = create_notification_session_factory(engine)
            barrier = asyncio.Barrier(2)

            async def worker(offset_seconds: int) -> tuple[ConsumeOutcome, bool | None]:
                at = _NOW + timedelta(seconds=offset_seconds)
                svc = NotificationDeliveryAcceptanceService(
                    lambda: PostgresNotificationDeliveryUnitOfWork(sessions),
                    clock=lambda: at,
                    job_id_factory=lambda: v.NotificationJobId(uuid4()),
                )
                real_accept = svc.accept_intent

                async def synced_accept(
                    intent: v.LogicalNotificationIntent,
                ) -> AcceptNotificationIntentResult:
                    await asyncio.wait_for(barrier.wait(), 5.0)
                    return await real_accept(intent)

                svc.accept_intent = synced_accept  # type: ignore[method-assign]
                async with RabbitMQNotificationConsumer(
                    consumer_settings,
                    svc,
                    lambda: PostgresNotificationDeliveryUnitOfWork(sessions),
                    clock=lambda: at,
                ) as consumer:
                    res = await consumer.consume_once()
                    return res.outcome, res.broker_ack_recorded

            outcomes = await asyncio.wait_for(
                asyncio.gather(worker(0), worker(15)), 15.0
            )
            assert {o[0] for o in outcomes} == {
                ConsumeOutcome.ACCEPTED,
                ConsumeOutcome.DUPLICATE,
            }
            assert all(o[1] is True for o in outcomes)
            assert await _queue_depth(consumer_settings.rabbitmq_url) == 0
            assert await _job_count(engine) == 1

            # Persist a real attempt on the job, then redeliver a duplicate later.
            async with PostgresNotificationDeliveryUnitOfWork(sessions) as uow:
                job = await uow.jobs.get_by_source_event_id(v.SourceEventId(eid))
                assert job is not None
                first_ack = job.broker_delivery_acknowledged_at
                assert first_ack is not None
                assert first_ack in {_NOW, _NOW + timedelta(seconds=15)}
                started = job.start_attempt(
                    attempt_id=v.DeliveryAttemptId(uuid4()),
                    destination_id=v.TelegramDestinationId(123456789),
                    started_at=first_ack + timedelta(seconds=5),
                )
                await uow.jobs.save(started)
                await uow.commit()

            await _publish(pub_url, msg, key)
            later = _NOW + timedelta(seconds=60)
            svc_dup = NotificationDeliveryAcceptanceService(
                lambda: PostgresNotificationDeliveryUnitOfWork(sessions),
                clock=lambda: later,
                job_id_factory=lambda: v.NotificationJobId(uuid4()),
            )
            async with RabbitMQNotificationConsumer(
                consumer_settings,
                svc_dup,
                lambda: PostgresNotificationDeliveryUnitOfWork(sessions),
                clock=lambda: later,
            ) as c_dup:
                dup_res = await c_dup.consume_once()
            assert dup_res.outcome is ConsumeOutcome.DUPLICATE
            assert dup_res.broker_ack_recorded is True

            async with PostgresNotificationDeliveryUnitOfWork(sessions) as uow:
                after = await uow.jobs.get_by_source_event_id(v.SourceEventId(eid))
                assert after is not None
                assert after.broker_delivery_acknowledged_at == first_ack
                assert len(after.attempts) == 1
                assert after.attempts == started.attempts
            async with engine.connect() as conn:
                attempt_rows = await conn.scalar(
                    sa.select(sa.func.count())
                    .select_from(delivery_attempts)
                    .where(delivery_attempts.c.job_id == started.job_id.value)
                )
                assert attempt_rows == 1
        finally:
            await engine.dispose()

    asyncio.run(exercise())


def test_cancellation_before_after_commit_post_ack_failure_and_retry_timestamp(
    notification_database_settings: NotificationDatabaseSettings,
    notification_rabbitmq_test_config: _RabbitMQTestConfig,
) -> None:
    _prepare_database()
    pub_url = notification_rabbitmq_test_config.publisher_url
    consumer_settings = notification_rabbitmq_test_config.consumer

    async def exercise() -> None:
        engine = create_notification_database_engine(notification_database_settings)
        try:
            sessions = create_notification_session_factory(engine)

            def uow_factory() -> PostgresNotificationDeliveryUnitOfWork:
                return PostgresNotificationDeliveryUnitOfWork(sessions)

            # 1. Cancel before DB commit -> unacked message redelivered and accepted.
            eid1, msg1, key1 = _moderation_message(approved=True)
            await _publish(pub_url, msg1, key1)
            entered = asyncio.Event()
            hold = asyncio.Event()
            svc1, clock1 = _make_uow_factory(engine)

            async def pause_before_db(
                intent: v.LogicalNotificationIntent,
            ) -> AcceptNotificationIntentResult:
                del intent
                entered.set()
                await hold.wait()
                raise AssertionError("unreachable")

            svc1.accept_intent = pause_before_db  # type: ignore[method-assign]
            c1 = RabbitMQNotificationConsumer(
                consumer_settings, svc1, uow_factory, clock=lambda: clock1[0]
            )
            task1 = asyncio.create_task(c1.consume_once())
            await asyncio.wait_for(entered.wait(), 5.0)
            task1.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task1
            await c1.aclose()

            async with uow_factory() as uow:
                assert (
                    await uow.jobs.get_by_source_event_id(v.SourceEventId(eid1)) is None
                )

            svc_ok, clock_ok = _make_uow_factory(engine)
            async with RabbitMQNotificationConsumer(
                consumer_settings, svc_ok, uow_factory, clock=lambda: clock_ok[0]
            ) as c_recover:
                rec1 = await c_recover.consume_once()
            assert rec1.outcome is ConsumeOutcome.ACCEPTED and rec1.broker_ack_recorded

            # 2. Cancel after DB commit before ack -> redelivery deduplicates cleanly.
            eid2, msg2, key2 = _moderation_message(approved=True)
            await _publish(pub_url, msg2, key2)
            committed = asyncio.Event()
            svc2, clock2 = _make_uow_factory(engine)
            real_accept2 = svc2.accept_intent

            async def commit_then_block(
                intent: v.LogicalNotificationIntent,
            ) -> AcceptNotificationIntentResult:
                res = await real_accept2(intent)
                committed.set()
                await hold.wait()
                return res

            svc2.accept_intent = commit_then_block  # type: ignore[method-assign]
            c2 = RabbitMQNotificationConsumer(
                consumer_settings, svc2, uow_factory, clock=lambda: clock2[0]
            )
            task2 = asyncio.create_task(c2.consume_once())
            await asyncio.wait_for(committed.wait(), 5.0)
            task2.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task2
            await c2.aclose()

            async with uow_factory() as uow:
                committed_job = await uow.jobs.get_by_source_event_id(
                    v.SourceEventId(eid2)
                )
                assert committed_job is not None
                assert committed_job.broker_delivery_acknowledged_at is None

            async with RabbitMQNotificationConsumer(
                consumer_settings, svc_ok, uow_factory, clock=lambda: clock_ok[0]
            ) as c_dup:
                rec2 = await c_dup.consume_once()
            assert rec2.outcome is ConsumeOutcome.DUPLICATE and rec2.broker_ack_recorded
            assert await _queue_depth(consumer_settings.rabbitmq_url) == 0

            # 3. Post-ack DB failure -> job remains durable, zero second settlement.
            eid3, msg3, key3 = _moderation_message(approved=True)
            await _publish(pub_url, msg3, key3)
            svc3, clock3 = _make_uow_factory(engine)

            async def fail_post_ack(
                job_id: v.NotificationJobId, *, acknowledged_at: datetime | None = None
            ) -> NotificationDeliveryJob:
                del job_id, acknowledged_at
                raise ConnectionError("PostgreSQL dropped post-ack")

            svc3.record_broker_acknowledgement = fail_post_ack  # type: ignore[method-assign]
            async with RabbitMQNotificationConsumer(
                consumer_settings, svc3, uow_factory, clock=lambda: clock3[0]
            ) as c3:
                rec3 = await c3.consume_once()
            assert rec3.outcome is ConsumeOutcome.ACCEPTED
            assert rec3.broker_ack_recorded is False
            assert await _queue_depth(consumer_settings.rabbitmq_url) == 0
            async with uow_factory() as uow:
                saved3 = await uow.jobs.get_by_source_event_id(v.SourceEventId(eid3))
                assert saved3 is not None
                assert saved3.broker_delivery_acknowledged_at is None

            # 4. Post-ack persistence retry preserves exact original ack timestamp (F12).
            eid4, msg4, key4 = _moderation_message(approved=True)
            await _publish(pub_url, msg4, key4)
            svc4, clock4 = _make_uow_factory(engine)
            real_record4 = svc4.record_broker_acknowledgement
            ack_attempts = 0
            t_ack = _NOW + timedelta(seconds=2)
            clock4[0] = t_ack

            async def conflict_once_then_advance(
                job_id: v.NotificationJobId, *, acknowledged_at: datetime | None = None
            ) -> NotificationDeliveryJob:
                nonlocal ack_attempts
                ack_attempts += 1
                if ack_attempts == 1:
                    clock4[0] = t_ack + timedelta(seconds=30)
                    raise ConcurrentNotificationUpdateError("Concurrent version bump")
                return await real_record4(job_id, acknowledged_at=acknowledged_at)

            svc4.record_broker_acknowledgement = conflict_once_then_advance  # type: ignore[method-assign]
            async with RabbitMQNotificationConsumer(
                consumer_settings, svc4, uow_factory, clock=lambda: clock4[0]
            ) as c4:
                rec4 = await c4.consume_once()
            assert rec4.outcome is ConsumeOutcome.ACCEPTED
            assert rec4.broker_ack_recorded is True
            assert ack_attempts == 2
            async with uow_factory() as uow:
                saved4 = await uow.jobs.get_by_source_event_id(v.SourceEventId(eid4))
                assert saved4 is not None
                assert saved4.broker_delivery_acknowledged_at == t_ack
        finally:
            await engine.dispose()

    asyncio.run(exercise())


def test_sustained_db_outage_backoff_invalid_overflow_and_broker_reconnect(
    notification_database_settings: NotificationDatabaseSettings,
    notification_rabbitmq_test_config: _RabbitMQTestConfig,
) -> None:
    _prepare_database()
    pub_url = notification_rabbitmq_test_config.publisher_url
    consumer_settings = notification_rabbitmq_test_config.consumer

    async def exercise() -> None:
        engine = create_notification_database_engine(notification_database_settings)
        try:
            sessions = create_notification_session_factory(engine)

            def uow_factory() -> PostgresNotificationDeliveryUnitOfWork:
                return PostgresNotificationDeliveryUnitOfWork(sessions)

            # 1. Invalid integer overflow + 5000-digit JSON -> permanent reject, 0 DB rows.
            _, msg_ovf, key_ovf = _moderation_message(content_version=2**31)
            eid_big, msg_big, key_big = _moderation_message(approved=True)
            huge_body = (
                msg_big.body.decode("utf-8")
                .replace('"content_version": 1', f'"content_version": {"9" * 5000}')
                .encode("utf-8")
            )
            _, msg_huge, _ = _moderation_message(event_id=eid_big, raw_body=huge_body)
            await _publish(pub_url, msg_ovf, key_ovf)
            await _publish(pub_url, msg_huge, key_big)

            svc, clock_box = _make_uow_factory(engine)
            async with RabbitMQNotificationConsumer(
                consumer_settings, svc, uow_factory, clock=lambda: clock_box[0]
            ) as consumer:
                ro1 = await consumer.consume_once()
                ro2 = await consumer.consume_once()
                assert ro1.outcome is ConsumeOutcome.PERMANENTLY_REJECTED
                assert ro1.outcome_code == MALFORMED_ENVELOPE
                assert ro2.outcome is ConsumeOutcome.PERMANENTLY_REJECTED
                assert ro2.outcome_code == MALFORMED_ENVELOPE
                assert await _job_count(engine) == 0

                # 2. Conflicting intent -> permanent reject; original job & row_version intact.
                eid_ok, msg_ok, key_ok = _moderation_message(content_version=1)
                _, msg_conflict, key_conflict = _moderation_message(
                    event_id=eid_ok, content_version=2
                )
                await _publish(pub_url, msg_ok, key_ok)
                await _publish(pub_url, msg_conflict, key_conflict)
                accepted_ok = await consumer.consume_once()
                assert accepted_ok.outcome is ConsumeOutcome.ACCEPTED
                assert accepted_ok.job_id is not None
                async with uow_factory() as uow:
                    before_job = await uow.jobs.get_by_id(accepted_ok.job_id)
                before_version = await _row_version(engine, accepted_ok.job_id.value)

                rc = await consumer.consume_once()
                assert rc.outcome is ConsumeOutcome.PERMANENTLY_REJECTED
                assert rc.outcome_code == CONFLICTING_NOTIFICATION_INTENT
                assert await _job_count(engine) == 1
                async with uow_factory() as uow:
                    after_job = await uow.jobs.get_by_id(accepted_ok.job_id)
                assert after_job == before_job
                assert (
                    await _row_version(engine, accepted_ok.job_id.value)
                    == before_version
                )

                # 3. Dropped connection -> reconnect and resume processing.
                assert consumer._connection is not None
                await consumer._connection.close()
                eid_rec, msg_rec, key_rec = _moderation_message(approved=True)
                await _publish(pub_url, msg_rec, key_rec)
                rr = await consumer.consume_once()
                assert rr.outcome is ConsumeOutcome.ACCEPTED and rr.broker_ack_recorded
                assert await _queue_depth(consumer_settings.rabbitmq_url) == 0

            # 4. Sustained DB outage -> bounded backoff without tight requeue loop.
            eid_out, msg_out, key_out = _moderation_message(approved=True)
            await _publish(pub_url, msg_out, key_out)
            svc_out, clock_out = _make_uow_factory(engine)
            real_accept = svc_out.accept_intent
            attempts = 0

            async def flaky_accept(
                intent: v.LogicalNotificationIntent,
            ) -> AcceptNotificationIntentResult:
                nonlocal attempts
                attempts += 1
                if attempts <= 5:
                    raise OSError("PostgreSQL unreachable")
                return await real_accept(intent)

            svc_out.accept_intent = flaky_accept  # type: ignore[method-assign]
            waits: list[float] = []
            stop = asyncio.Event()

            async def record_wait(delay: float, _stop: asyncio.Event) -> None:
                waits.append(delay)
                if attempts >= 6:
                    stop.set()

            async with RabbitMQNotificationConsumer(
                consumer_settings,
                svc_out,
                uow_factory,
                clock=lambda: clock_out[0],
                backoff=ConsumerBackoffPolicy(
                    idle_poll_seconds=1.0,
                    initial_backoff_seconds=1.0,
                    max_backoff_seconds=30.0,
                ),
            ) as c_out:
                await c_out.run_until_stopped(stop_event=stop, sleep_fn=record_wait)

            assert waits == [1.0, 2.0, 4.0, 8.0, 16.0, 1.0]
            assert attempts == 6
            assert await _queue_depth(consumer_settings.rabbitmq_url) == 0
            async with uow_factory() as uow:
                assert await uow.jobs.get_by_source_event_id(v.SourceEventId(eid_rec))
                assert await uow.jobs.get_by_source_event_id(v.SourceEventId(eid_out))
        finally:
            await engine.dispose()

    asyncio.run(exercise())
