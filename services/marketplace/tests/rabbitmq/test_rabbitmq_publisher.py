"""Real disposable RabbitMQ contract tests for Marketplace outbox publisher."""

import asyncio
import json
from datetime import UTC, datetime
from socket import socket
from uuid import UUID, uuid4

import aio_pika
import pytest
from aio_pika import DeliveryMode
from aio_pika.abc import AbstractIncomingMessage

from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.moderation import (
    ListingRejectionReasonCode,
    ModerationDecisionId,
    ModerationEventIntent,
    ModerationEventKind,
)
from marketplace.listings.domain.submission import SubmissionId
from marketplace.listings.domain.values import ListingId
from marketplace.listings.infrastructure.outbox_mapping import moderation_outbox_event
from marketplace.outbox.application import PublishResult
from marketplace.outbox.domain import (
    OutboxEvent,
    OutboxEventId,
    create_pending_outbox_event,
)
from marketplace.outbox.infrastructure.rabbitmq_publisher import (
    RabbitMQOutboxPublisher,
    RabbitMQPublisherError,
)
from marketplace.rabbitmq.settings import MarketplaceRabbitMQSettings

pytestmark = pytest.mark.rabbitmq

TEST_QUEUE = "notification.listing_moderation.v1"
OCCURRED_AT = datetime(2026, 12, 21, 12, 34, 56, 123456, tzinfo=UTC)


def make_moderation_event(
    *,
    kind: ModerationEventKind,
    correlation_id: str | None = "corr.ntf-10",
) -> tuple[OutboxEvent, dict[str, object]]:
    event_uid = uuid4()
    listing_uid = uuid4()
    owner_uid = uuid4()
    decision_uid = uuid4()
    submission_uid = uuid4()
    if kind is ModerationEventKind.LISTING_APPROVED:
        intent = ModerationEventIntent(
            kind=kind,
            listing_id=ListingId(listing_uid),
            owner_user_id=UserId(owner_uid),
            content_version=2,
            decision_id=ModerationDecisionId(decision_uid),
            submission_id=SubmissionId(submission_uid),
            occurred_at=OCCURRED_AT,
            is_public_eligible=True,
        )
        expected: dict[str, object] = {
            "event_id": str(event_uid),
            "event_type": "listing.moderation.approved.v1",
            "occurred_at": "2026-12-21T12:34:56.123456Z",
            "correlation_id": correlation_id,
            "listing_id": str(listing_uid),
            "owner_user_id": str(owner_uid),
            "content_version": 2,
            "decision_id": str(decision_uid),
            "submission_id": str(submission_uid),
            "is_public_eligible": True,
        }
    else:
        intent = ModerationEventIntent(
            kind=kind,
            listing_id=ListingId(listing_uid),
            owner_user_id=UserId(owner_uid),
            content_version=3,
            decision_id=ModerationDecisionId(decision_uid),
            submission_id=SubmissionId(submission_uid),
            occurred_at=OCCURRED_AT,
            is_public_eligible=False,
            reason_code=ListingRejectionReasonCode.INCOMPLETE_OR_UNCLEAR,
            reason_text="Укажите комплектацию и условия залога.",
        )
        expected = {
            "event_id": str(event_uid),
            "event_type": "listing.moderation.rejected.v1",
            "occurred_at": "2026-12-21T12:34:56.123456Z",
            "correlation_id": correlation_id,
            "listing_id": str(listing_uid),
            "owner_user_id": str(owner_uid),
            "content_version": 3,
            "decision_id": str(decision_uid),
            "submission_id": str(submission_uid),
            "reason_code": "INCOMPLETE_OR_UNCLEAR",
            "reason_text": "Укажите комплектацию и условия залога.",
        }
    event = moderation_outbox_event(
        intent,
        event_id=OutboxEventId(event_uid),
        created_at=OCCURRED_AT,
        correlation_id=correlation_id,
    )
    return event, expected


def make_custom_event(
    *,
    routing_key: str,
    event_id: UUID | None = None,
    correlation_id: str | None = "corr.ntf-10",
) -> OutboxEvent:
    uid = uuid4() if event_id is None else event_id
    return create_pending_outbox_event(
        event_id=OutboxEventId(uid),
        event_type=routing_key,
        aggregate_type="LISTING",
        aggregate_id=uuid4(),
        routing_key=routing_key,
        payload={
            "event_id": str(uid),
            "event_type": routing_key,
            "occurred_at": "2026-12-21T12:34:56.123456Z",
            "correlation_id": correlation_id,
            "listing_id": str(uuid4()),
        },
        occurred_at=OCCURRED_AT,
        correlation_id=correlation_id,
    )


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


@pytest.mark.parametrize(
    "kind",
    [ModerationEventKind.LISTING_APPROVED, ModerationEventKind.LISTING_REJECTED],
)
def test_accepted_publish_preserves_full_ntf01_envelope_and_whole_second_amqp_ts(
    rabbitmq_test_config: tuple[MarketplaceRabbitMQSettings, str],
    kind: ModerationEventKind,
) -> None:
    publisher_settings, consumer_url = rabbitmq_test_config

    async def exercise() -> None:
        event, expected_body = make_moderation_event(kind=kind)
        async with RabbitMQOutboxPublisher(publisher_settings) as pub:
            assert await pub.publish(event) == PublishResult.accepted()
            assert await pub.publish(event) == PublishResult.accepted()

        first = await fetch_one(consumer_url)
        second = await fetch_one(consumer_url)
        assert first is not None and second is not None
        for delivered in (first, second):
            assert delivered.delivery_mode is DeliveryMode.PERSISTENT
            assert delivered.message_id == str(event.event_id.value)
            assert delivered.correlation_id == "corr.ntf-10"
            assert delivered.type == event.event_type
            assert delivered.content_type == "application/json"
            assert delivered.content_encoding == "utf-8"
            assert delivered.app_id == "marketplace"
            assert delivered.timestamp == OCCURRED_AT.replace(microsecond=0)
            decoded = json.loads(delivered.body.decode("utf-8"))
            assert decoded == expected_body
            assert "internal_note" not in decoded
        assert await fetch_one(consumer_url) is None

    asyncio.run(exercise())


def test_unroutable_availability_returns_unroutable_and_enqueues_nothing(
    rabbitmq_test_config: tuple[MarketplaceRabbitMQSettings, str],
) -> None:
    publisher_settings, consumer_url = rabbitmq_test_config

    async def exercise() -> None:
        event = make_custom_event(routing_key="listing.availability.changed.v1")
        follow_up, expected_body = make_moderation_event(
            kind=ModerationEventKind.LISTING_APPROVED
        )
        async with RabbitMQOutboxPublisher(publisher_settings) as pub:
            assert await pub.publish(event) == PublishResult.unroutable()
            assert await pub.publish(follow_up) == PublishResult.accepted()

        delivered = await fetch_one(consumer_url)
        assert delivered is not None
        assert delivered.message_id == str(follow_up.event_id.value)
        assert json.loads(delivered.body.decode("utf-8")) == expected_body
        assert await fetch_one(consumer_url) is None

    asyncio.run(exercise())


def test_unauthorized_routing_key_returns_access_refused_and_recovers(
    rabbitmq_test_config: tuple[MarketplaceRabbitMQSettings, str],
) -> None:
    publisher_settings, consumer_url = rabbitmq_test_config

    async def exercise() -> None:
        bad = make_custom_event(routing_key="evil.event.v1")
        good, expected_body = make_moderation_event(
            kind=ModerationEventKind.LISTING_REJECTED
        )
        async with RabbitMQOutboxPublisher(publisher_settings) as pub:
            assert await pub.publish(bad) == PublishResult.unknown(
                "BROKER_ACCESS_REFUSED"
            )
            assert await pub.publish(good) == PublishResult.accepted()

        delivered = await fetch_one(consumer_url)
        assert delivered is not None
        assert delivered.message_id == str(good.event_id.value)
        assert json.loads(delivered.body.decode("utf-8")) == expected_body
        assert await fetch_one(consumer_url) is None

    asyncio.run(exercise())


def test_unreachable_broker_and_dropped_transport_return_unknown_and_recover(
    rabbitmq_test_config: tuple[MarketplaceRabbitMQSettings, str],
) -> None:
    publisher_settings, consumer_url = rabbitmq_test_config

    async def exercise() -> None:
        with socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
            dead_settings = MarketplaceRabbitMQSettings(
                f"amqp://marketplace_test_publisher:dead_secret@127.0.0.1:{port}/marketplace_test",
                timeout_seconds=0.5,
            )
            dead_pub = RabbitMQOutboxPublisher(dead_settings)
            with pytest.raises(RabbitMQPublisherError) as exc_info:
                await dead_pub.open()
            assert "dead_secret" not in str(exc_info.value)
            event, _ = make_moderation_event(kind=ModerationEventKind.LISTING_APPROVED)
            assert await dead_pub.publish(event) == PublishResult.unknown(
                "BROKER_UNAVAILABLE"
            )
            await dead_pub.aclose()

        async with RabbitMQOutboxPublisher(publisher_settings) as pub:
            assert pub._connection is not None
            await pub._connection.close()
            event, expected_body = make_moderation_event(
                kind=ModerationEventKind.LISTING_APPROVED
            )
            assert await pub.publish(event) == PublishResult.accepted()

        delivered = await fetch_one(consumer_url)
        assert delivered is not None
        assert delivered.message_id == str(event.event_id.value)
        assert json.loads(delivered.body.decode("utf-8")) == expected_body

    asyncio.run(exercise())
