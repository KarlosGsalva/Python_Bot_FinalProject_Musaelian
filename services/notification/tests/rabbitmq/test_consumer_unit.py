"""Unit tests for durable Notification RabbitMQ consumer, settlement, and backoff."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from runpy import run_path
from typing import cast
from uuid import UUID, uuid4

import pytest

from notification.delivery.application.acceptance import (
    AcceptNotificationIntentResult,
    NotificationDeliveryAcceptanceService,
)
from notification.delivery.application.ports import (
    ConcurrentNotificationUpdateError,
    NotificationDeliveryUnitOfWork,
)
from notification.delivery.domain.lifecycle import NotificationDeliveryJob
from notification.delivery.domain.values import (
    LogicalNotificationIntent,
    NotificationJobId,
    NotificationStateError,
)
from notification.delivery.infrastructure.consumer import (
    RabbitMQConsumerError,
    RabbitMQNotificationConsumer,
    process_delivery_message,
)
from notification.delivery.infrastructure.consumer_types import (
    AMBIGUOUS_BROKER_ACK,
    AMBIGUOUS_SETTLEMENT_FAILURE,
    CONFLICTING_NOTIFICATION_INTENT,
    TRANSIENT_BROKER_FAILURE,
    TRANSIENT_STORAGE_FAILURE,
    ConsumeMessageResult,
    ConsumeOutcome,
    ConsumerBackoffPolicy,
    close_pair,
)
from notification.delivery.infrastructure.envelope import (
    MALFORMED_ENVELOPE,
    UNSUPPORTED_EVENT_TYPE,
)
from notification.rabbitmq.settings import (
    NOTIFICATION_LISTING_MODERATION_QUEUE,
    NotificationRabbitMQSettings,
)

Store = run_path(
    str(Path(__file__).resolve().parents[1] / "delivery" / "in_memory.py")
)["Store"]

_URL = "amqp://notification_test_consumer:secretPass123@127.0.0.1:5672/marketplace_test"
_NOW = datetime(2026, 12, 21, 14, 15, 16, 654321, tzinfo=UTC)


@dataclass
class FakeBrokerMessage:
    body: bytes
    exchange: str | None = "marketplace.events"
    routing_key: str | None = "listing.moderation.approved.v1"
    content_type: str | None = "application/json"
    content_encoding: str | None = "utf-8"
    message_id: str | None = None
    correlation_id: str | None = "corr-ntf-12"
    type: str | None = "listing.moderation.approved.v1"
    timestamp: datetime | None = datetime(2026, 12, 21, 14, 15, 16, tzinfo=UTC)
    actions: list[str] = field(default_factory=list)
    fail_ack: BaseException | None = None
    fail_nack: BaseException | None = None
    fail_reject: BaseException | None = None
    ack_gate: asyncio.Event | None = None

    async def ack(self) -> None:
        self.actions.append("ack")
        if self.ack_gate is not None:
            await self.ack_gate.wait()
        if self.fail_ack is not None:
            raise self.fail_ack

    async def nack(self, *, requeue: bool = True) -> None:
        self.actions.append(f"nack:{requeue}")
        if self.fail_nack is not None:
            raise self.fail_nack

    async def reject(self, *, requeue: bool = False) -> None:
        self.actions.append(f"reject:{requeue}")
        if self.fail_reject is not None:
            raise self.fail_reject


class FakeQueue:
    def __init__(
        self, messages: list[FakeBrokerMessage | BaseException | None]
    ) -> None:
        self._messages = list(messages)
        self.get_calls: list[tuple[bool, float | None]] = []

    async def get(
        self, *, no_ack: bool = False, fail: bool = True, timeout: float | None = None
    ) -> FakeBrokerMessage | None:
        assert no_ack is False
        assert fail is False
        self.get_calls.append((fail, timeout))
        if not self._messages:
            return None
        item = self._messages.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeChannel:
    def __init__(self, queue: FakeQueue) -> None:
        self._queue = queue
        self.is_closed = False
        self.close_calls = 0
        self.queue_lookups: list[tuple[str, bool]] = []

    async def get_queue(self, name: str, *, ensure: bool = True) -> FakeQueue:
        self.queue_lookups.append((name, ensure))
        return self._queue

    async def close(self) -> None:
        self.close_calls += 1
        self.is_closed = True


class FakeConnection:
    def __init__(self, channel: FakeChannel) -> None:
        self._channel = channel
        self.is_closed = False
        self.close_calls = 0
        self.channel_kwargs: list[dict[str, object]] = []

    async def channel(self, *, publisher_confirms: bool = True) -> FakeChannel:
        self.channel_kwargs.append({"publisher_confirms": publisher_confirms})
        return self._channel

    async def close(self) -> None:
        self.close_calls += 1
        self.is_closed = True


def _approved_message(
    *,
    event_id: UUID | None = None,
    listing_id: UUID | None = None,
    owner_user_id: UUID | None = None,
    content_version: object = 1,
    correlation_id: str | None = "corr-ntf-12",
) -> FakeBrokerMessage:
    eid = event_id or uuid4()
    payload = {
        "event_id": str(eid),
        "event_type": "listing.moderation.approved.v1",
        "occurred_at": "2026-12-21T14:15:16.654321Z",
        "correlation_id": correlation_id,
        "listing_id": str(listing_id or uuid4()),
        "owner_user_id": str(owner_user_id or uuid4()),
        "content_version": content_version,
        "decision_id": str(uuid4()),
        "submission_id": str(uuid4()),
        "is_public_eligible": True,
    }
    return FakeBrokerMessage(
        body=json.dumps(payload).encode("utf-8"),
        message_id=str(eid),
        correlation_id=correlation_id,
    )


def _service(
    uow_factory: object, clock_box: list[datetime]
) -> NotificationDeliveryAcceptanceService:
    factory = cast(Callable[[], NotificationDeliveryUnitOfWork], uow_factory)
    return NotificationDeliveryAcceptanceService(
        factory,
        clock=lambda: clock_box[0],
        job_id_factory=lambda: NotificationJobId(uuid4()),
    )


def test_backoff_policy_and_result_invariants() -> None:
    policy = ConsumerBackoffPolicy()
    assert [policy.delay_for_failure(n) for n in range(1, 8)] == [
        1.0,
        2.0,
        4.0,
        8.0,
        16.0,
        30.0,
        30.0,
    ]
    with pytest.raises(ValueError):
        ConsumerBackoffPolicy(idle_poll_seconds=0.0)
    with pytest.raises(ValueError):
        ConsumerBackoffPolicy(idle_poll_seconds=10**400)
    with pytest.raises(ValueError):
        ConsumerBackoffPolicy(initial_backoff_seconds=40.0, max_backoff_seconds=30.0)
    with pytest.raises(ValueError):
        ConsumeMessageResult(ConsumeOutcome.ACCEPTED, created=False)
    with pytest.raises(ValueError):
        ConsumeMessageResult(ConsumeOutcome.PERMANENTLY_REJECTED)
    with pytest.raises(ValueError):
        ConsumeMessageResult(ConsumeOutcome.IDLE, outcome_code="UNEXPECTED")


def test_accepts_commits_before_ack_and_deduplicates_without_overwriting_first_ack() -> (
    None
):
    async def exercise() -> None:
        store = Store()
        clock_box = [_NOW]
        svc = _service(store.session, clock_box)
        events: list[str] = []
        msg1 = _approved_message()
        eid = UUID(msg1.message_id or "")

        original_accept = svc.accept_intent

        async def tracked_accept(
            intent: LogicalNotificationIntent,
        ) -> AcceptNotificationIntentResult:
            res = await original_accept(intent)
            events.append("committed")
            return res

        async def tracked_ack() -> None:
            events.append("acked")
            msg1.actions.append("ack")

        svc.accept_intent = tracked_accept  # type: ignore[method-assign]
        msg1.ack = tracked_ack  # type: ignore[method-assign]
        invalidated = 0

        async def invalidate() -> None:
            nonlocal invalidated
            invalidated += 1

        res1 = await process_delivery_message(
            msg1,
            acceptance=svc,
            uow_factory=store.session,
            clock=lambda: clock_box[0],
            timeout_seconds=2.0,
            invalidate=invalidate,
        )
        assert events == ["committed", "acked"]
        assert res1.outcome is ConsumeOutcome.ACCEPTED
        assert res1.created is True
        assert res1.broker_ack_recorded is True
        assert invalidated == 0

        assert res1.job_id is not None
        first_job = store.by_job_id[res1.job_id]
        first_ack_at = first_job.broker_delivery_acknowledged_at
        assert first_ack_at == _NOW

        clock_box[0] = _NOW + timedelta(seconds=25)
        msg2 = FakeBrokerMessage(body=msg1.body, message_id=str(eid))
        res2 = await process_delivery_message(
            msg2,
            acceptance=svc,
            uow_factory=store.session,
            clock=lambda: clock_box[0],
            timeout_seconds=2.0,
            invalidate=invalidate,
        )
        assert res2.outcome is ConsumeOutcome.DUPLICATE
        assert res2.job_id == res1.job_id
        assert res2.created is False
        assert res2.broker_ack_recorded is True
        assert msg2.actions == ["ack"]
        assert (
            store.by_job_id[res1.job_id].broker_delivery_acknowledged_at == first_ack_at
        )

    asyncio.run(exercise())


def test_handles_concurrent_ack_conflicts_retries_and_post_ack_db_failure() -> None:
    async def exercise() -> None:
        store = Store()
        clock_box = [_NOW]
        svc = _service(store.session, clock_box)

        async def invalidate() -> None:
            raise AssertionError("Should not invalidate after successful ack")

        # 1. ConcurrentNotificationUpdateError where winner already recorded ack.
        msg1 = _approved_message()
        real_record = svc.record_broker_acknowledgement

        async def raced_conflict(
            job_id: NotificationJobId, *, acknowledged_at: datetime | None = None
        ) -> NotificationDeliveryJob:
            await real_record(job_id, acknowledged_at=_NOW)
            raise ConcurrentNotificationUpdateError("Stale version")

        svc.record_broker_acknowledgement = raced_conflict  # type: ignore[method-assign]
        res1 = await process_delivery_message(
            msg1,
            acceptance=svc,
            uow_factory=store.session,
            clock=lambda: _NOW + timedelta(seconds=5),
            timeout_seconds=2.0,
            invalidate=invalidate,
        )
        assert res1.outcome is ConsumeOutcome.ACCEPTED
        assert res1.broker_ack_recorded is True
        assert msg1.actions == ["ack"]
        assert res1.job_id is not None
        assert store.by_job_id[res1.job_id].broker_delivery_acknowledged_at == _NOW

        # 2. NotificationStateError where existing ack is preserved via reload.
        msg2 = _approved_message()

        async def raced_state(
            job_id: NotificationJobId, *, acknowledged_at: datetime | None = None
        ) -> NotificationDeliveryJob:
            await real_record(job_id, acknowledged_at=_NOW)
            raise NotificationStateError("Broker ack already recorded")

        svc.record_broker_acknowledgement = raced_state  # type: ignore[method-assign]
        res2 = await process_delivery_message(
            msg2,
            acceptance=svc,
            uow_factory=store.session,
            clock=lambda: _NOW + timedelta(seconds=10),
            timeout_seconds=2.0,
            invalidate=invalidate,
        )
        assert res2.outcome is ConsumeOutcome.ACCEPTED
        assert res2.broker_ack_recorded is True
        assert msg2.actions == ["ack"]

        # 3. Single retry when concurrent worker bumps version without setting ack
        #    must preserve the exact original post-ack timestamp even if clock advances.
        msg3 = _approved_message()
        calls = 0
        ack_clock_box = [_NOW]

        async def conflict_once(
            job_id: NotificationJobId, *, acknowledged_at: datetime | None = None
        ) -> NotificationDeliveryJob:
            nonlocal calls
            calls += 1
            if calls == 1:
                ack_clock_box[0] = _NOW + timedelta(seconds=30)
                raise ConcurrentNotificationUpdateError("Worker bumped version")
            return await real_record(job_id, acknowledged_at=acknowledged_at)

        svc.record_broker_acknowledgement = conflict_once  # type: ignore[method-assign]
        res3 = await process_delivery_message(
            msg3,
            acceptance=svc,
            uow_factory=store.session,
            clock=lambda: ack_clock_box[0],
            timeout_seconds=2.0,
            invalidate=invalidate,
        )
        assert res3.outcome is ConsumeOutcome.ACCEPTED
        assert res3.broker_ack_recorded is True
        assert calls == 2
        assert msg3.actions == ["ack"]
        assert res3.job_id is not None
        assert store.by_job_id[res3.job_id].broker_delivery_acknowledged_at == _NOW

        # 4. Post-ack transient DB failure: durable job intact, zero second settlement.
        msg4 = _approved_message()

        async def failing_record(
            job_id: NotificationJobId, *, acknowledged_at: datetime | None = None
        ) -> NotificationDeliveryJob:
            raise OSError("DB dropped after ack")

        svc.record_broker_acknowledgement = failing_record  # type: ignore[method-assign]
        res4 = await process_delivery_message(
            msg4,
            acceptance=svc,
            uow_factory=store.session,
            clock=lambda: _NOW,
            timeout_seconds=2.0,
            invalidate=invalidate,
        )
        assert res4.outcome is ConsumeOutcome.ACCEPTED
        assert res4.broker_ack_recorded is False
        assert msg4.actions == ["ack"]
        assert res4.job_id is not None
        assert res4.job_id in store.by_job_id

    asyncio.run(exercise())


def test_permanent_rejections_and_sanitized_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def exercise() -> None:
        store = Store()
        clock_box = [_NOW]
        svc = _service(store.session, clock_box)

        async def noop_invalidate() -> None:
            pass

        caplog.set_level(logging.WARNING)
        overflow = _approved_message(content_version=2**31)
        r_overflow = await process_delivery_message(
            overflow,
            acceptance=svc,
            uow_factory=store.session,
            clock=lambda: _NOW,
            timeout_seconds=2.0,
            invalidate=noop_invalidate,
        )
        assert r_overflow == ConsumeMessageResult(
            ConsumeOutcome.PERMANENTLY_REJECTED, outcome_code=MALFORMED_ENVELOPE
        )
        assert overflow.actions == ["reject:False"]
        assert not store.by_job_id

        eid = uuid4()
        unsupported = FakeBrokerMessage(
            body=json.dumps(
                {
                    "event_id": str(eid),
                    "event_type": "listing.availability.changed.v1",
                    "occurred_at": "2026-12-21T14:15:16Z",
                    "correlation_id": None,
                    "listing_id": str(uuid4()),
                    "owner_user_id": str(uuid4()),
                    "content_version": 1,
                }
            ).encode("utf-8"),
            routing_key="listing.availability.changed.v1",
            type="listing.availability.changed.v1",
            message_id=str(eid),
            correlation_id=None,
        )
        r_unsup = await process_delivery_message(
            unsupported,
            acceptance=svc,
            uow_factory=store.session,
            clock=lambda: _NOW,
            timeout_seconds=2.0,
            invalidate=noop_invalidate,
        )
        assert r_unsup == ConsumeMessageResult(
            ConsumeOutcome.PERMANENTLY_REJECTED, outcome_code=UNSUPPORTED_EVENT_TYPE
        )
        assert unsupported.actions == ["reject:False"]

        first = _approved_message(content_version=1)
        r_first = await process_delivery_message(
            first,
            acceptance=svc,
            uow_factory=store.session,
            clock=lambda: _NOW,
            timeout_seconds=2.0,
            invalidate=noop_invalidate,
        )
        assert r_first.outcome is ConsumeOutcome.ACCEPTED

        conflict = _approved_message(
            event_id=UUID(first.message_id or ""), content_version=2
        )
        r_conflict = await process_delivery_message(
            conflict,
            acceptance=svc,
            uow_factory=store.session,
            clock=lambda: _NOW,
            timeout_seconds=2.0,
            invalidate=noop_invalidate,
        )
        assert r_conflict == ConsumeMessageResult(
            ConsumeOutcome.PERMANENTLY_REJECTED,
            outcome_code=CONFLICTING_NOTIFICATION_INTENT,
        )
        assert conflict.actions == ["reject:False"]
        assert "secretPass123" not in caplog.text
        assert (first.message_id or "") not in caplog.text

    asyncio.run(exercise())


def test_transient_db_failure_and_ambiguous_settlements_never_double_settle() -> None:
    async def exercise() -> None:
        store = Store()
        clock_box = [_NOW]
        svc = _service(store.session, clock_box)
        invalidated = 0

        async def invalidate() -> None:
            nonlocal invalidated
            invalidated += 1

        ack_fail_msg = _approved_message()
        ack_fail_msg.fail_ack = TimeoutError("ack timed out")
        res_ack = await process_delivery_message(
            ack_fail_msg,
            acceptance=svc,
            uow_factory=store.session,
            clock=lambda: _NOW,
            timeout_seconds=2.0,
            invalidate=invalidate,
        )
        assert res_ack.outcome is ConsumeOutcome.AMBIGUOUS_SETTLEMENT
        assert res_ack.outcome_code == AMBIGUOUS_BROKER_ACK
        assert res_ack.job_id is not None
        assert res_ack.broker_ack_recorded is False
        assert ack_fail_msg.actions == ["ack"]
        assert invalidated == 1

        async def broken_accept(
            intent: LogicalNotificationIntent,
        ) -> AcceptNotificationIntentResult:
            del intent
            raise ConnectionError("postgres down")

        svc.accept_intent = broken_accept  # type: ignore[method-assign]
        db_fail_msg = _approved_message()
        res_db = await process_delivery_message(
            db_fail_msg,
            acceptance=svc,
            uow_factory=store.session,
            clock=lambda: _NOW,
            timeout_seconds=2.0,
            invalidate=invalidate,
        )
        assert res_db == ConsumeMessageResult(
            ConsumeOutcome.TRANSIENT_FAILURE, outcome_code=TRANSIENT_STORAGE_FAILURE
        )
        assert db_fail_msg.actions == ["nack:True"]

        nack_fail_msg = _approved_message()
        nack_fail_msg.fail_nack = OSError("channel closed")
        res_nack = await process_delivery_message(
            nack_fail_msg,
            acceptance=svc,
            uow_factory=store.session,
            clock=lambda: _NOW,
            timeout_seconds=2.0,
            invalidate=invalidate,
        )
        assert res_nack == ConsumeMessageResult(
            ConsumeOutcome.AMBIGUOUS_SETTLEMENT,
            outcome_code=AMBIGUOUS_SETTLEMENT_FAILURE,
        )
        assert nack_fail_msg.actions == ["nack:True"]
        assert invalidated == 2

        reject_fail_msg = FakeBrokerMessage(body=b"not-json", message_id=str(uuid4()))
        reject_fail_msg.fail_reject = OSError("channel closed")
        res_reject = await process_delivery_message(
            reject_fail_msg,
            acceptance=svc,
            uow_factory=store.session,
            clock=lambda: _NOW,
            timeout_seconds=2.0,
            invalidate=invalidate,
        )
        assert res_reject == ConsumeMessageResult(
            ConsumeOutcome.AMBIGUOUS_SETTLEMENT,
            outcome_code=AMBIGUOUS_SETTLEMENT_FAILURE,
        )
        assert reject_fail_msg.actions == ["reject:False"]
        assert invalidated == 3

    asyncio.run(exercise())


def test_cancellation_before_and_after_commit_invalidates_channel_once() -> None:
    async def exercise() -> None:
        store = Store()
        clock_box = [_NOW]
        svc = _service(store.session, clock_box)
        invalidated = 0

        async def invalidate() -> None:
            nonlocal invalidated
            invalidated += 1

        entered = asyncio.Event()
        gate = asyncio.Event()
        real_accept = svc.accept_intent

        async def blocking_accept(
            intent: LogicalNotificationIntent,
        ) -> AcceptNotificationIntentResult:
            entered.set()
            await gate.wait()
            return await real_accept(intent)

        svc.accept_intent = blocking_accept  # type: ignore[method-assign]
        msg1 = _approved_message()
        task1 = asyncio.create_task(
            process_delivery_message(
                msg1,
                acceptance=svc,
                uow_factory=store.session,
                clock=lambda: _NOW,
                timeout_seconds=2.0,
                invalidate=invalidate,
            )
        )
        await entered.wait()
        task1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task1
        assert msg1.actions == []
        assert invalidated == 1

        svc.accept_intent = real_accept  # type: ignore[method-assign]
        ack_gate = asyncio.Event()
        msg2 = _approved_message()
        msg2.ack_gate = ack_gate
        task2 = asyncio.create_task(
            process_delivery_message(
                msg2,
                acceptance=svc,
                uow_factory=store.session,
                clock=lambda: _NOW,
                timeout_seconds=2.0,
                invalidate=invalidate,
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        task2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task2
        assert invalidated == 2

        msg2_redelivered = FakeBrokerMessage(body=msg2.body, message_id=msg2.message_id)
        res_dup = await process_delivery_message(
            msg2_redelivered,
            acceptance=svc,
            uow_factory=store.session,
            clock=lambda: _NOW,
            timeout_seconds=2.0,
            invalidate=invalidate,
        )
        assert res_dup.outcome is ConsumeOutcome.DUPLICATE
        assert res_dup.broker_ack_recorded is True
        assert msg2_redelivered.actions == ["ack"]

    asyncio.run(exercise())


def test_consumer_polling_backoff_reconnect_and_closed_guard() -> None:
    async def exercise() -> None:
        store = Store()
        clock_box = [_NOW]
        svc = _service(store.session, clock_box)
        msg_ok = _approved_message()

        queues = [
            FakeQueue([OSError("broker lost")]),
            FakeQueue([msg_ok, None]),
        ]
        channels: list[FakeChannel] = []
        connections: list[FakeConnection] = []

        async def fake_connect(url: str, *, timeout: float) -> FakeConnection:
            assert url == _URL
            assert timeout == 2.0
            ch = FakeChannel(queues.pop(0))
            conn = FakeConnection(ch)
            channels.append(ch)
            connections.append(conn)
            return conn

        consumer = RabbitMQNotificationConsumer(
            NotificationRabbitMQSettings(_URL, timeout_seconds=2.0),
            svc,
            store.session,
            clock=lambda: clock_box[0],
            backoff=ConsumerBackoffPolicy(
                idle_poll_seconds=0.5,
                initial_backoff_seconds=1.0,
                max_backoff_seconds=30.0,
            ),
            connect_fn=fake_connect,
        )

        r1 = await consumer.consume_once()
        assert r1 == ConsumeMessageResult(
            ConsumeOutcome.TRANSIENT_FAILURE, outcome_code=TRANSIENT_BROKER_FAILURE
        )
        assert channels[0].is_closed and connections[0].is_closed
        assert channels[0].queue_lookups == [
            (NOTIFICATION_LISTING_MODERATION_QUEUE, True)
        ]
        assert connections[0].channel_kwargs == [{"publisher_confirms": False}]

        r2 = await consumer.consume_once()
        assert r2.outcome is ConsumeOutcome.ACCEPTED
        assert len(connections) == 2

        r3 = await consumer.consume_once()
        assert r3 == ConsumeMessageResult(ConsumeOutcome.IDLE)

        await consumer.aclose()
        assert channels[1].is_closed and connections[1].is_closed
        with pytest.raises(RabbitMQConsumerError):
            await consumer.consume_once()

    asyncio.run(exercise())


def test_run_until_stopped_applies_bounded_backoff_and_resets_on_success() -> None:
    async def exercise() -> None:
        store = Store()
        clock_box = [_NOW]
        svc = _service(store.session, clock_box)
        outcomes = [
            ConsumeMessageResult(
                ConsumeOutcome.TRANSIENT_FAILURE, outcome_code=TRANSIENT_STORAGE_FAILURE
            ),
            ConsumeMessageResult(
                ConsumeOutcome.TRANSIENT_FAILURE, outcome_code=TRANSIENT_STORAGE_FAILURE
            ),
            ConsumeMessageResult(
                ConsumeOutcome.TRANSIENT_FAILURE, outcome_code=TRANSIENT_STORAGE_FAILURE
            ),
            ConsumeMessageResult(
                ConsumeOutcome.ACCEPTED,
                job_id=NotificationJobId(uuid4()),
                created=True,
                broker_ack_recorded=True,
            ),
            ConsumeMessageResult(
                ConsumeOutcome.TRANSIENT_FAILURE, outcome_code=TRANSIENT_BROKER_FAILURE
            ),
            ConsumeMessageResult(ConsumeOutcome.IDLE),
        ]
        recorded_waits: list[float] = []
        stop_event = asyncio.Event()
        consumer = RabbitMQNotificationConsumer(
            NotificationRabbitMQSettings(_URL, timeout_seconds=2.0),
            svc,
            store.session,
            clock=lambda: clock_box[0],
        )

        async def fake_consume_once() -> ConsumeMessageResult:
            return outcomes.pop(0)

        async def fake_wait(delay: float, _stop: asyncio.Event) -> None:
            recorded_waits.append(delay)
            if not outcomes:
                stop_event.set()

        consumer.consume_once = fake_consume_once  # type: ignore[method-assign]
        await consumer.run_until_stopped(stop_event=stop_event, sleep_fn=fake_wait)
        assert recorded_waits == [1.0, 2.0, 4.0, 1.0, 1.0]

    asyncio.run(exercise())


def test_close_pair_handles_suspended_cancel_self_cancel_and_close_error() -> None:
    async def exercise() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        finished: list[str] = []

        class SlowClosable:
            def __init__(
                self, label: str, *, fail: BaseException | None = None
            ) -> None:
                self.label = label
                self.is_closed = False
                self._fail = fail

            async def close(self) -> None:
                started.set()
                await release.wait()
                self.is_closed = True
                finished.append(self.label)
                if self._fail is not None:
                    raise self._fail

        # 1. Caller cancel while close() is suspended and raises RuntimeError.
        ch = SlowClosable("ch", fail=RuntimeError("close boom"))
        conn = SlowClosable("conn")
        task = asyncio.create_task(close_pair(conn, ch, 2.0))
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished == ["ch", "conn"]

        # 2. Underlying close() itself raises CancelledError (no infinite loop).
        class SelfCancelling:
            is_closed = False

            async def close(self) -> None:
                raise asyncio.CancelledError()

        await asyncio.wait_for(close_pair(SelfCancelling(), SelfCancelling(), 1.0), 1.0)

    asyncio.run(exercise())


def test_f10_broker_eof_and_transport_runtime_errors_recover_and_preserve_closed() -> (
    None
):
    async def exercise() -> None:
        store = Store()
        clock_box = [_NOW]
        svc = _service(store.session, clock_box)

        # 1. Real aio_pika immediate TCP EOF during AMQP handshake.
        async def eof_handler(
            _reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(eof_handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        eof_url = f"amqp://notification_test_consumer:secretPass123@127.0.0.1:{port}/marketplace_test"
        eof_consumer = RabbitMQNotificationConsumer(
            NotificationRabbitMQSettings(eof_url, timeout_seconds=2.0),
            svc,
            store.session,
            clock=lambda: clock_box[0],
        )
        try:
            with pytest.raises(RabbitMQConsumerError):
                await eof_consumer.open()
            res = await eof_consumer.consume_once()
            assert res == ConsumeMessageResult(
                ConsumeOutcome.TRANSIENT_FAILURE, outcome_code=TRANSIENT_BROKER_FAILURE
            )
            await eof_consumer.aclose()
        finally:
            server.close()
            await server.wait_closed()

        # 2. StopAsyncIteration + transport RuntimeError recover via run_until_stopped.
        msg_ok = _approved_message()
        attempts = 0

        async def flaky_connect(url: str, *, timeout: float) -> FakeConnection:
            del url, timeout
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise StopAsyncIteration("eof")
            if attempts == 2:
                raise RuntimeError("transport state broken")
            return FakeConnection(FakeChannel(FakeQueue([msg_ok, None])))

        waits: list[float] = []
        stop = asyncio.Event()
        consumer = RabbitMQNotificationConsumer(
            NotificationRabbitMQSettings(_URL, timeout_seconds=2.0),
            svc,
            store.session,
            clock=lambda: clock_box[0],
            connect_fn=flaky_connect,
        )

        async def record_wait(delay: float, _stop: asyncio.Event) -> None:
            waits.append(delay)
            if len(store.by_job_id) == 1:
                stop.set()

        await consumer.run_until_stopped(stop_event=stop, sleep_fn=record_wait)
        assert waits == [1.0, 2.0, 1.0]
        assert len(store.by_job_id) == 1
        await consumer.aclose()
        with pytest.raises(RabbitMQConsumerError, match="closed"):
            await consumer.open()

    asyncio.run(exercise())


def test_f11_simultaneous_close_completion_and_caller_cancel_propagates() -> None:
    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = asyncio.Event()
        closed: list[str] = []

        class CoordinatedClosable:
            def __init__(self, label: str) -> None:
                self._label = label
                self.is_closed = False

            async def close(self) -> None:
                if self._label == "ch":
                    started.set()
                    await release.wait()
                self.is_closed = True
                closed.append(self._label)

        ch = CoordinatedClosable("ch")
        conn = CoordinatedClosable("conn")
        task = asyncio.create_task(close_pair(conn, ch, 2.0))
        await started.wait()
        # Schedule release and caller cancellation on the exact same loop turn.
        loop.call_soon(release.set)
        loop.call_soon(task.cancel)
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed == ["ch", "conn"]

    asyncio.run(exercise())


def test_f11_run_until_stopped_simultaneous_cleanup_cancel_propagates() -> None:
    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        store = Store()
        svc = _service(store.session, [_NOW])
        started2 = asyncio.Event()
        release2 = asyncio.Event()
        waited = 0

        class FailingQueue:
            async def get(
                self,
                *,
                no_ack: bool = False,
                fail: bool = True,
                timeout: float | None = None,
            ) -> FakeBrokerMessage | None:
                del no_ack, fail, timeout
                raise OSError("broker dropped")

        class SyncedCloseChannel:
            is_closed = False

            async def get_queue(
                self, name: str, *, ensure: bool = True
            ) -> FailingQueue:
                del name, ensure
                return FailingQueue()

            async def close(self) -> None:
                started2.set()
                await release2.wait()
                self.is_closed = True

        class SyncedCloseConn:
            is_closed = False

            async def channel(
                self, *, publisher_confirms: bool = True
            ) -> SyncedCloseChannel:
                del publisher_confirms
                return SyncedCloseChannel()

            async def close(self) -> None:
                self.is_closed = True

        async def connect_once(url: str, *, timeout: float) -> SyncedCloseConn:
            del url, timeout
            return SyncedCloseConn()

        async def count_sleep(delay: float, _stop: asyncio.Event) -> None:
            nonlocal waited
            del delay
            waited += 1

        consumer = RabbitMQNotificationConsumer(
            NotificationRabbitMQSettings(_URL, timeout_seconds=2.0),
            svc,
            store.session,
            clock=lambda: _NOW,
            connect_fn=connect_once,
        )
        stop = asyncio.Event()
        runner = asyncio.create_task(
            consumer.run_until_stopped(stop_event=stop, sleep_fn=count_sleep)
        )
        await started2.wait()
        loop.call_soon(release2.set)
        loop.call_soon(runner.cancel)
        with pytest.raises(asyncio.CancelledError):
            await runner
        assert waited == 0

    asyncio.run(exercise())


def test_f13_test_fixture_config_redacts_both_credentials() -> None:
    conftest_ns = run_path(str(Path(__file__).with_name("conftest.py")))
    validate_pair = conftest_ns["validate_test_rabbitmq_pair"]
    pub_secret = "pubSuperSecret999"
    con_secret = "conSuperSecret888"
    cfg = validate_pair(
        {
            "MARKETPLACE_TEST_RABBITMQ_URL": (
                f"amqp://marketplace_test_publisher:{pub_secret}@127.0.0.1:5672/marketplace_test"
            ),
            "NOTIFICATION_TEST_RABBITMQ_URL": (
                f"amqp://notification_test_consumer:{con_secret}@127.0.0.1:5672/marketplace_test"
            ),
        }
    )
    assert cfg is not None
    assert pub_secret not in repr(cfg)
    assert con_secret not in repr(cfg)
    assert pub_secret not in str(cfg)
    assert con_secret not in str(cfg)
