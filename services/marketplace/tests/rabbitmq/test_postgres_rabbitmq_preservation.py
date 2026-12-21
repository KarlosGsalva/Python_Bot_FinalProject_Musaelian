"""Combined PostgreSQL + RabbitMQ test proving zero business rollback on failure."""

import asyncio
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from socket import socket
from uuid import uuid4

import aio_pika
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import create_async_engine

from marketplace.db.engine import create_session_factory
from marketplace.db.settings import DatabaseSettings, migration_url_from_env
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.values import ListingId
from marketplace.listings.infrastructure.repository import (
    PostgresListingDraftRepository,
)
from marketplace.outbox.application import PublishResult
from marketplace.outbox.domain import (
    OutboxEventId,
    OutboxStatus,
    create_pending_outbox_event,
)
from marketplace.outbox.infrastructure.rabbitmq_publisher import (
    RabbitMQOutboxPublisher,
)
from marketplace.outbox.infrastructure.repository import PostgresOutboxRepository
from marketplace.rabbitmq.settings import MarketplaceRabbitMQSettings

pytestmark = [pytest.mark.postgres, pytest.mark.rabbitmq]

TEST_QUEUE = "notification.listing_moderation.v1"
OCCURRED_AT = datetime(2026, 12, 21, 14, 15, 16, 654321, tzinfo=UTC)


def test_committed_business_and_outbox_survive_broker_failure_then_publish(
    database_settings: DatabaseSettings,
    rabbitmq_test_config: tuple[MarketplaceRabbitMQSettings, str],
) -> None:
    publisher_settings, consumer_url = rabbitmq_test_config
    command.upgrade(Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head")
    migrator = create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    owner_id = uuid4()
    listing_id = uuid4()
    event_id = uuid4()
    event = create_pending_outbox_event(
        event_id=OutboxEventId(event_id),
        event_type="listing.moderation.approved.v1",
        aggregate_type="LISTING",
        aggregate_id=listing_id,
        routing_key="listing.moderation.approved.v1",
        payload={
            "event_id": str(event_id),
            "event_type": "listing.moderation.approved.v1",
            "occurred_at": "2026-12-21T14:15:16.654321Z",
            "correlation_id": "corr.f3-preserve",
            "listing_id": str(listing_id),
            "owner_user_id": str(owner_id),
        },
        occurred_at=OCCURRED_AT,
        correlation_id="corr.f3-preserve",
    )

    async def exercise() -> None:
        engine = create_async_engine(
            database_settings.database_url, hide_parameters=True
        )
        try:
            sessions = create_session_factory(engine)
            # 1. Commit business state and pending outbox event atomically.
            async with sessions() as session:
                await session.execute(
                    text(
                        "INSERT INTO marketplace.users (user_id, telegram_user_id, "
                        "display_name, created_at, updated_at) "
                        "VALUES (:owner, :tg_id, 'Owner', :now, :now)"
                    ),
                    {
                        "owner": owner_id,
                        "tg_id": int(owner_id.int % 1_000_000_000) + 1000,
                        "now": OCCURRED_AT,
                    },
                )
                await PostgresListingDraftRepository(session).add(
                    ListingDraft(
                        ListingId(listing_id),
                        UserId(owner_id),
                        "Drill kit",
                        OCCURRED_AT,
                        OCCURRED_AT,
                    )
                )
                await PostgresOutboxRepository(session).add(event)
                await session.commit()

            # 2. Attempt publication under controlled broker failure.
            with socket() as reserved:
                reserved.bind(("127.0.0.1", 0))
                dead_port = reserved.getsockname()[1]
                dead_settings = MarketplaceRabbitMQSettings(
                    f"amqp://marketplace_test_publisher:dead_pw@127.0.0.1:{dead_port}/marketplace_test",
                    timeout_seconds=0.5,
                )
                dead_pub = RabbitMQOutboxPublisher(dead_settings)
                try:
                    failed = await dead_pub.publish(event)
                    assert failed == PublishResult.unknown("BROKER_UNAVAILABLE")
                finally:
                    await dead_pub.aclose()

            # 3. Reload both records via a fresh database session (zero rollback).
            async with sessions() as fresh:
                draft = await PostgresListingDraftRepository(fresh).get_by_id(
                    ListingId(listing_id)
                )
                assert draft is not None
                assert draft.title == "Drill kit"
                row = (
                    (
                        await fresh.execute(
                            text(
                                "SELECT event_id, status, publish_attempts "
                                "FROM marketplace.outbox_events WHERE event_id = :eid"
                            ),
                            {"eid": event_id},
                        )
                    )
                    .mappings()
                    .one()
                )
                assert row["event_id"] == event_id
                assert row["status"] == OutboxStatus.PENDING.value
                assert row["publish_attempts"] == 0

            # 4. Retry successfully against the healthy broker with original identity.
            async with RabbitMQOutboxPublisher(publisher_settings) as pub:
                assert await pub.publish(event) == PublishResult.accepted()

            conn = await asyncio.wait_for(
                aio_pika.connect(consumer_url, timeout=5.0), 5.0
            )
            try:
                ch = await asyncio.wait_for(conn.channel(), 5.0)
                queue = await asyncio.wait_for(
                    ch.get_queue(TEST_QUEUE, ensure=True), 5.0
                )
                msg = await asyncio.wait_for(queue.get(fail=False, no_ack=False), 5.0)
                assert msg is not None
                await msg.ack()
                assert msg.message_id == str(event_id)
                assert msg.timestamp == OCCURRED_AT.replace(microsecond=0)
                body = json.loads(msg.body.decode("utf-8"))
                assert body["event_id"] == str(event_id)
                assert body["occurred_at"] == "2026-12-21T14:15:16.654321Z"
            finally:
                await asyncio.wait_for(conn.close(), 5.0)
        finally:
            await engine.dispose()

    try:
        asyncio.run(exercise())
    finally:
        try:
            with migrator.begin() as conn:
                conn.execute(
                    text("DELETE FROM marketplace.outbox_events WHERE event_id = :eid"),
                    {"eid": event_id},
                )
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
