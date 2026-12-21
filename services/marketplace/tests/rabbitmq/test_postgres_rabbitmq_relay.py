"""End-to-end PostgreSQL + RabbitMQ outbox relay, F1 crash and F5 outage tests."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from socket import socket
from uuid import UUID, uuid4

import aio_pika
import pytest
from aio_pika.abc import AbstractIncomingMessage
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from marketplace.db.engine import create_session_factory
from marketplace.db.settings import DatabaseSettings, migration_url_from_env
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.eligibility import (
    ListingLifecycleEventIntent,
    ListingLifecycleEventKind,
)
from marketplace.listings.domain.moderation import (
    ListingRejectionReasonCode,
    ModerationDecisionId,
    ModerationEventIntent,
    ModerationEventKind,
)
from marketplace.listings.domain.submission import SubmissionId
from marketplace.listings.domain.values import ListingId
from marketplace.listings.infrastructure.outbox_mapping import (
    lifecycle_outbox_event,
    moderation_outbox_event,
)
from marketplace.listings.infrastructure.repository import (
    PostgresListingDraftRepository,
)
from marketplace.outbox.application import OutboxRelayBatchResult, OutboxRelayPolicy
from marketplace.outbox.domain import (
    OutboxEvent,
    OutboxEventId,
    OutboxStatus,
)
from marketplace.outbox.infrastructure.rabbitmq_publisher import (
    RabbitMQOutboxPublisher,
)
from marketplace.outbox.infrastructure.relay import OutboxRelayRunner
from marketplace.outbox.infrastructure.repository import PostgresOutboxRepository
from marketplace.outbox.infrastructure.uow import PostgresOutboxUnitOfWork
from marketplace.rabbitmq.settings import MarketplaceRabbitMQSettings

pytestmark = [pytest.mark.postgres, pytest.mark.rabbitmq]

TEST_QUEUE = "notification.listing_moderation.v1"
T0 = datetime(2026, 12, 21, 17, 0, 0, 123456, tzinfo=UTC)


async def fetch_one(consumer_url: str) -> AbstractIncomingMessage | None:
    conn = await asyncio.wait_for(aio_pika.connect(consumer_url, timeout=5.0), 5.0)
    try:
        ch = await asyncio.wait_for(conn.channel(), 5.0)
        queue = await asyncio.wait_for(ch.get_queue(TEST_QUEUE, ensure=True), 5.0)
        msg = await asyncio.wait_for(queue.get(fail=False, no_ack=False), 5.0)
        if msg is not None:
            await msg.ack()
        return msg
    finally:
        await asyncio.wait_for(conn.close(), 5.0)


def make_moderation(
    kind: ModerationEventKind, listing_id: UUID, owner_id: UUID
) -> tuple[OutboxEvent, dict[str, object]]:
    event_uid, decision_uid, sub_uid = uuid4(), uuid4(), uuid4()
    if kind is ModerationEventKind.LISTING_APPROVED:
        intent = ModerationEventIntent(
            kind=kind,
            decision_id=ModerationDecisionId(decision_uid),
            submission_id=SubmissionId(sub_uid),
            listing_id=ListingId(listing_id),
            owner_user_id=UserId(owner_id),
            content_version=1,
            occurred_at=T0,
            is_public_eligible=True,
        )
        expected: dict[str, object] = {
            "event_id": str(event_uid),
            "event_type": "listing.moderation.approved.v1",
            "occurred_at": "2026-12-21T17:00:00.123456Z",
            "correlation_id": "corr.ntf-11",
            "listing_id": str(listing_id),
            "owner_user_id": str(owner_id),
            "content_version": 1,
            "decision_id": str(decision_uid),
            "submission_id": str(sub_uid),
            "is_public_eligible": True,
        }
    else:
        intent = ModerationEventIntent(
            kind=kind,
            decision_id=ModerationDecisionId(decision_uid),
            submission_id=SubmissionId(sub_uid),
            listing_id=ListingId(listing_id),
            owner_user_id=UserId(owner_id),
            content_version=2,
            occurred_at=T0,
            is_public_eligible=False,
            reason_code=ListingRejectionReasonCode.POLICY_VIOLATION,
            reason_text="Добавьте реальное описание товара.",
        )
        expected = {
            "event_id": str(event_uid),
            "event_type": "listing.moderation.rejected.v1",
            "occurred_at": "2026-12-21T17:00:00.123456Z",
            "correlation_id": "corr.ntf-11",
            "listing_id": str(listing_id),
            "owner_user_id": str(owner_id),
            "content_version": 2,
            "decision_id": str(decision_uid),
            "submission_id": str(sub_uid),
            "reason_code": "POLICY_VIOLATION",
            "reason_text": "Добавьте реальное описание товара.",
        }
    event = moderation_outbox_event(
        intent,
        event_id=OutboxEventId(event_uid),
        created_at=T0,
        correlation_id="corr.ntf-11",
    )
    return event, expected


async def insert_business_and_events(
    engine: AsyncEngine,
    owner_id: UUID,
    listing_id: UUID,
    events: list[OutboxEvent],
) -> None:
    sessions = create_session_factory(engine)
    async with sessions() as session:
        await session.execute(
            text(
                "INSERT INTO marketplace.users (user_id, telegram_user_id, "
                "display_name, created_at, updated_at) "
                "VALUES (:owner, :tg, 'Owner', :now, :now)"
            ),
            {
                "owner": owner_id,
                "tg": int(owner_id.int % 1_000_000_000) + 5000,
                "now": T0,
            },
        )
        await PostgresListingDraftRepository(session).add(
            ListingDraft(ListingId(listing_id), UserId(owner_id), "Saw kit", T0, T0)
        )
        repo = PostgresOutboxRepository(session)
        for ev in events:
            await repo.add(ev)
        await session.commit()


async def read_outbox(engine: AsyncEngine, event_id: UUID) -> dict[str, object]:
    async with engine.connect() as conn:
        row = (
            (
                await conn.execute(
                    text(
                        "SELECT * FROM marketplace.outbox_events WHERE event_id = :eid"
                    ),
                    {"eid": event_id},
                )
            )
            .mappings()
            .one()
        )
        return dict(row)


def test_relay_end_to_end_unroutable_f1_post_confirm_crash_and_f5_outage(
    database_settings: DatabaseSettings,
    rabbitmq_test_config: tuple[MarketplaceRabbitMQSettings, str],
) -> None:
    publisher_settings, consumer_url = rabbitmq_test_config
    command.upgrade(Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head")
    migrator = create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    owner_id, listing_id = uuid4(), uuid4()
    ev_app, exp_app = make_moderation(
        ModerationEventKind.LISTING_APPROVED, listing_id, owner_id
    )
    ev_rej, exp_rej = make_moderation(
        ModerationEventKind.LISTING_REJECTED, listing_id, owner_id
    )
    ev_unroutable = lifecycle_outbox_event(
        ListingLifecycleEventIntent(
            kind=ListingLifecycleEventKind.LISTING_UNPUBLISHED,
            listing_id=ListingId(listing_id),
            owner_user_id=UserId(owner_id),
            content_version=1,
            is_public_eligible=False,
            occurred_at=T0,
        ),
        event_id=OutboxEventId(uuid4()),
        created_at=T0,
        correlation_id="corr.ntf-11",
    )
    assert ev_unroutable.payload["event_id"] == str(ev_unroutable.event_id.value)
    ev_crash, exp_crash = make_moderation(
        ModerationEventKind.LISTING_APPROVED, listing_id, owner_id
    )
    ev_outage, exp_outage = make_moderation(
        ModerationEventKind.LISTING_REJECTED, listing_id, owner_id
    )

    async def exercise() -> None:
        engine = create_async_engine(
            database_settings.database_url, hide_parameters=True
        )
        sessions = create_session_factory(engine)
        try:
            # 1. Relay approved, rejected, and unroutable availability events.
            await insert_business_and_events(
                engine, owner_id, listing_id, [ev_app, ev_rej, ev_unroutable]
            )
            async with RabbitMQOutboxPublisher(publisher_settings) as pub:
                relay = OutboxRelayRunner(
                    uow_factory=lambda: PostgresOutboxUnitOfWork(sessions),
                    publisher=pub,
                    worker_id="relay-e2e",
                    clock=lambda: T0,
                )
                assert await relay.relay_once() == OutboxRelayBatchResult(
                    claimed=3, published=2, unroutable=1
                )

            got = [await fetch_one(consumer_url), await fetch_one(consumer_url)]
            assert all(m is not None for m in got)
            bodies = {
                m.message_id: json.loads(m.body.decode("utf-8"))
                for m in got
                if m is not None
            }
            assert bodies == {
                str(ev_app.event_id.value): exp_app,
                str(ev_rej.event_id.value): exp_rej,
            }
            assert await fetch_one(consumer_url) is None

            row_unr = await read_outbox(engine, ev_unroutable.event_id.value)
            assert row_unr["status"] == OutboxStatus.PENDING.value
            assert row_unr["last_error_code"] == "BROKER_UNROUTABLE"
            assert row_unr["next_attempt_at"] == T0 + timedelta(seconds=5)

            # 2. F1: Post-confirm crash window (RabbitMQ accepts, Tx 2 fails before commit).
            async with PostgresOutboxUnitOfWork(sessions) as uow:
                await uow.outbox.add(ev_crash)
                await uow.commit()

            class FailTx2UoW(PostgresOutboxUnitOfWork):
                calls = 0

                async def commit(self) -> None:
                    FailTx2UoW.calls += 1
                    if FailTx2UoW.calls == 2:
                        raise RuntimeError("simulated crash before Tx 2 commit")
                    await super().commit()

            async with RabbitMQOutboxPublisher(publisher_settings) as pub:
                worker_a = OutboxRelayRunner(
                    uow_factory=lambda: FailTx2UoW(sessions),
                    publisher=pub,
                    worker_id="worker-a",
                    policy=OutboxRelayPolicy(lease_seconds=30),
                    clock=lambda: T0,
                )
                with pytest.raises(RuntimeError, match="simulated crash"):
                    await worker_a.relay_once()

                pending_row = await read_outbox(engine, ev_crash.event_id.value)
                assert pending_row["status"] == OutboxStatus.PENDING.value
                assert pending_row["publish_attempts"] == 1

                # Advance clock to lease expiry: Worker B reclaims and republishes.
                worker_b = OutboxRelayRunner(
                    uow_factory=lambda: PostgresOutboxUnitOfWork(sessions),
                    publisher=pub,
                    worker_id="worker-b",
                    policy=OutboxRelayPolicy(lease_seconds=30),
                    clock=lambda: T0 + timedelta(seconds=30),
                )
                # Unroutable event is also due at T0+30s -> unroutable=1, ev_crash -> published=1
                assert await worker_b.relay_once() == OutboxRelayBatchResult(
                    claimed=2, published=1, unroutable=1
                )

            pub_row = await read_outbox(engine, ev_crash.event_id.value)
            assert pub_row["status"] == OutboxStatus.PUBLISHED.value
            assert pub_row["publish_attempts"] == 2
            m1, m2 = await fetch_one(consumer_url), await fetch_one(consumer_url)
            assert m1 is not None and m2 is not None
            assert m1.message_id == m2.message_id == str(ev_crash.event_id.value)
            assert json.loads(m1.body.decode("utf-8")) == exp_crash
            assert json.loads(m2.body.decode("utf-8")) == exp_crash
            assert await fetch_one(consumer_url) is None

            # 3. F5: Controlled broker outage using lazy publisher (no eager open()).
            async with PostgresOutboxUnitOfWork(sessions) as uow:
                await uow.outbox.add(ev_outage)
                await uow.commit()

            t_outage = T0 + timedelta(seconds=60)
            with socket() as reserved:
                reserved.bind(("127.0.0.1", 0))
                dead_port = reserved.getsockname()[1]
                dead_settings = MarketplaceRabbitMQSettings(
                    f"amqp://marketplace_test_publisher:dead_pw@127.0.0.1:{dead_port}/marketplace_test",
                    timeout_seconds=0.5,
                )
                dead_pub = RabbitMQOutboxPublisher(dead_settings)
                try:
                    outage_relay = OutboxRelayRunner(
                        uow_factory=lambda: PostgresOutboxUnitOfWork(sessions),
                        publisher=dead_pub,
                        worker_id="worker-outage",
                        clock=lambda: t_outage,
                    )
                    # Both ev_unroutable (due at T0+30+15=T0+45) and ev_outage are due.
                    res_outage = await outage_relay.relay_once()
                    assert res_outage == OutboxRelayBatchResult(claimed=2, unknown=2)
                finally:
                    await dead_pub.aclose()

            row_o = await read_outbox(engine, ev_outage.event_id.value)
            assert row_o["status"] == OutboxStatus.PENDING.value
            assert row_o["last_error_code"] == "BROKER_UNAVAILABLE"
            assert row_o["next_attempt_at"] == t_outage + timedelta(seconds=5)

            # Advance clock 5s -> recover ev_outage cleanly against healthy broker.
            async with RabbitMQOutboxPublisher(publisher_settings) as pub:
                recover_relay = OutboxRelayRunner(
                    uow_factory=lambda: PostgresOutboxUnitOfWork(sessions),
                    publisher=pub,
                    worker_id="worker-recover",
                    clock=lambda: t_outage + timedelta(seconds=5),
                )
                assert await recover_relay.relay_once() == OutboxRelayBatchResult(
                    claimed=1, published=1
                )

            done_o = await read_outbox(engine, ev_outage.event_id.value)
            assert done_o["status"] == OutboxStatus.PUBLISHED.value
            assert done_o["last_error_code"] is None
            assert done_o["publish_attempts"] == 2
            delivered = await fetch_one(consumer_url)
            assert delivered is not None
            assert delivered.message_id == str(ev_outage.event_id.value)
            assert json.loads(delivered.body.decode("utf-8")) == exp_outage
        finally:
            await engine.dispose()

    try:
        asyncio.run(exercise())
    finally:
        try:
            with migrator.begin() as conn:
                conn.execute(text("TRUNCATE marketplace.outbox_events"))
                conn.execute(
                    text("DELETE FROM marketplace.listings WHERE listing_id = :lid"),
                    {"lid": listing_id},
                )
                conn.execute(
                    text("DELETE FROM marketplace.users WHERE user_id = :uid"),
                    {"uid": owner_id},
                )
        finally:
            migrator.dispose()
