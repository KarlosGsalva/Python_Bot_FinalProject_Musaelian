"""Unit tests for OutboxRelayRunner 2-tx protocol, fencing, F2/F3/F4 and polling."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Self
from uuid import UUID

import pytest

from marketplace.outbox.application import (
    OutboxRelayBatchResult,
    OutboxRelayPolicy,
    PublishResult,
)
from marketplace.outbox.domain import (
    OutboxEvent,
    OutboxEventId,
    OutboxStatus,
    OutboxValidationError,
    create_pending_outbox_event,
)
from marketplace.outbox.infrastructure.relay import OutboxRelayRunner

T0 = datetime(2026, 12, 21, 15, 0, 0, tzinfo=UTC)


def claimed_event(
    number: int,
    *,
    worker_id: str = "relay-1",
    attempts: int = 1,
    lease_expires_at: datetime = T0 + timedelta(seconds=30),
    status: OutboxStatus = OutboxStatus.PENDING,
) -> OutboxEvent:
    base = create_pending_outbox_event(
        event_id=OutboxEventId(UUID(int=number)),
        event_type="listing.moderation.approved.v1",
        aggregate_type="LISTING",
        aggregate_id=UUID(int=100 + number),
        routing_key="listing.moderation.approved.v1",
        payload={"event_id": str(UUID(int=number))},
        occurred_at=T0,
    )
    if status is OutboxStatus.PUBLISHED:
        return replace(
            base,
            status=OutboxStatus.PUBLISHED,
            published_at=T0,
            publish_attempts=attempts,
        )
    return replace(
        base,
        locked_by=worker_id,
        lease_expires_at=lease_expires_at,
        publish_attempts=attempts,
    )


class FakeState:
    def __init__(self, batches: list[tuple[OutboxEvent, ...]]) -> None:
        self.batches = list(batches)
        self.active_uows = 0
        self.uow_commits = 0
        self.mark_calls: list[tuple[OutboxEventId, str, int, datetime]] = []
        self.release_calls: list[tuple[OutboxEventId, str, int, datetime, str]] = []
        self.mark_results: list[bool] = []
        self.release_results: list[bool] = []
        self.commit_errors: list[Exception | None] = []


class FakeOutboxRepo:
    def __init__(self, state: FakeState) -> None:
        self._state = state

    async def add(self, event: OutboxEvent) -> None:
        raise NotImplementedError

    async def claim_pending_batch(
        self, *, worker_id: str, now: datetime, lease_seconds: int, limit: int
    ) -> tuple[OutboxEvent, ...]:
        return self._state.batches.pop(0) if self._state.batches else ()

    async def mark_published(
        self,
        *,
        event_id: OutboxEventId,
        worker_id: str,
        claimed_attempt: int,
        published_at: datetime,
    ) -> bool:
        self._state.mark_calls.append(
            (event_id, worker_id, claimed_attempt, published_at)
        )
        return self._state.mark_results.pop(0) if self._state.mark_results else True

    async def release_lease(
        self,
        *,
        event_id: OutboxEventId,
        worker_id: str,
        claimed_attempt: int,
        next_attempt_at: datetime,
        error_code: str,
    ) -> bool:
        self._state.release_calls.append(
            (event_id, worker_id, claimed_attempt, next_attempt_at, error_code)
        )
        return (
            self._state.release_results.pop(0) if self._state.release_results else True
        )


class FakeUoW:
    def __init__(self, state: FakeState) -> None:
        self._state = state
        self.outbox = FakeOutboxRepo(state)

    async def __aenter__(self) -> Self:
        self._state.active_uows += 1
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._state.active_uows -= 1

    async def commit(self) -> None:
        err = self._state.commit_errors.pop(0) if self._state.commit_errors else None
        if err is not None:
            raise err
        self._state.uow_commits += 1

    async def rollback(self) -> None:
        return None


class FakePublisher:
    def __init__(self, handler: Callable[[OutboxEvent], Awaitable[object]]) -> None:
        self._handler = handler
        self.published_ids: list[OutboxEventId] = []

    async def publish(self, event: OutboxEvent) -> PublishResult:
        self.published_ids.append(event.event_id)
        return await self._handler(event)  # ty: ignore[invalid-explicit-return]


def test_two_tx_isolation_outcomes_and_per_event_commit() -> None:
    async def exercise() -> None:
        e1, e2, e3 = claimed_event(1), claimed_event(2, attempts=2), claimed_event(3)
        state = FakeState([(e1, e2, e3)])
        now = T0 + timedelta(seconds=1)
        results = [
            PublishResult.accepted(),
            PublishResult.unroutable(),
            PublishResult.unknown("BROKER_UNAVAILABLE"),
        ]

        async def handle(_event: OutboxEvent) -> PublishResult:
            # Zero active UoW / DB locks during RabbitMQ I/O.
            assert state.active_uows == 0
            return results.pop(0)

        pub = FakePublisher(handle)
        runner = OutboxRelayRunner(
            uow_factory=lambda: FakeUoW(state),
            publisher=pub,
            worker_id="relay-1",
            clock=lambda: now,
        )
        summary = await runner.relay_once()
        assert summary == OutboxRelayBatchResult(
            claimed=3, published=1, unroutable=1, unknown=1, stale_fenced=0
        )
        assert state.uow_commits == 4  # 1 claim + 3 independent Tx 2 commits
        assert state.mark_calls == [(e1.event_id, "relay-1", 1, now)]
        assert state.release_calls == [
            (
                e2.event_id,
                "relay-1",
                2,
                now + timedelta(seconds=15),
                "BROKER_UNROUTABLE",
            ),
            (
                e3.event_id,
                "relay-1",
                1,
                now + timedelta(seconds=5),
                "BROKER_UNAVAILABLE",
            ),
        ]

        # Per-event Tx 2 isolation: Event 1 stays committed when Event 2 Tx 2 fails.
        e4, e5 = claimed_event(4), claimed_event(5)
        state2 = FakeState([(e4, e5)])
        state2.commit_errors = [None, None, RuntimeError("tx2 boom")]

        async def ok(_event: OutboxEvent) -> PublishResult:
            return PublishResult.accepted()

        runner2 = OutboxRelayRunner(
            uow_factory=lambda: FakeUoW(state2),
            publisher=FakePublisher(ok),
            worker_id="relay-1",
            clock=lambda: now,
        )
        with pytest.raises(RuntimeError, match="tx2 boom"):
            await runner2.relay_once()
        assert state2.uow_commits == 2  # Claim + Event 4 committed

    asyncio.run(exercise())


def test_f2_sequential_batch_expiry_skips_later_claims_without_publish_or_tx2() -> None:
    async def exercise() -> None:
        e1, e2 = claimed_event(1), claimed_event(2)
        state = FakeState([(e1, e2)])
        clock_now = T0

        async def slow_first(_event: OutboxEvent) -> PublishResult:
            nonlocal clock_now
            clock_now = T0 + timedelta(seconds=31)  # Past shared lease_expires_at!
            return PublishResult.accepted()

        pub = FakePublisher(slow_first)
        runner = OutboxRelayRunner(
            uow_factory=lambda: FakeUoW(state),
            publisher=pub,
            worker_id="relay-1",
            clock=lambda: clock_now,
        )
        summary = await runner.relay_once()
        # F4: e1 started before expiry and finished after expiry without reclaim -> succeeds.
        # F2: e2 was already expired before publish -> zero publish, zero Tx 2 mutation.
        assert summary == OutboxRelayBatchResult(claimed=2, published=1, stale_fenced=1)
        assert pub.published_ids == [e1.event_id]
        assert len(state.mark_calls) == 1
        assert state.release_calls == []

    asyncio.run(exercise())


def test_f3_rejects_bad_claimed_ownership_and_invalid_publisher_result() -> None:
    async def exercise() -> None:
        async def ok(_event: OutboxEvent) -> PublishResult:
            return PublishResult.accepted()

        for bad in [
            claimed_event(1, worker_id="other-worker"),
            claimed_event(2, status=OutboxStatus.PUBLISHED),
        ]:
            state = FakeState([(bad,)])
            pub = FakePublisher(ok)
            runner = OutboxRelayRunner(
                uow_factory=lambda s=state: FakeUoW(s),
                publisher=pub,
                worker_id="relay-1",
                clock=lambda: T0,
            )
            with pytest.raises(OutboxValidationError):
                await runner.relay_once()
            assert pub.published_ids == []

        async def bad_return(_event: OutboxEvent) -> object:
            return "not-a-publish-result"

        state3 = FakeState([(claimed_event(3),)])
        runner3 = OutboxRelayRunner(
            uow_factory=lambda: FakeUoW(state3),
            publisher=FakePublisher(bad_return),
            worker_id="relay-1",
            clock=lambda: T0,
        )
        with pytest.raises(OutboxValidationError):
            await runner3.relay_once()
        assert state3.mark_calls == []

    asyncio.run(exercise())


def test_f4_fenced_completion_and_cancellation_during_publish() -> None:
    async def exercise() -> None:
        e1, e2 = claimed_event(1), claimed_event(2)
        state = FakeState([(e1, e2)])
        state.mark_results = [False]
        state.release_results = [False]
        outcomes = [PublishResult.accepted(), PublishResult.unroutable()]

        async def handle(_event: OutboxEvent) -> PublishResult:
            return outcomes.pop(0)

        runner = OutboxRelayRunner(
            uow_factory=lambda: FakeUoW(state),
            publisher=FakePublisher(handle),
            worker_id="relay-1",
            clock=lambda: T0 + timedelta(seconds=1),
        )
        assert await runner.relay_once() == OutboxRelayBatchResult(
            claimed=2, stale_fenced=2
        )

        # CancelledError propagates cleanly without marking published.
        state_cancel = FakeState([(claimed_event(3),)])

        async def cancel_pub(_event: OutboxEvent) -> PublishResult:
            raise asyncio.CancelledError()

        runner_c = OutboxRelayRunner(
            uow_factory=lambda: FakeUoW(state_cancel),
            publisher=FakePublisher(cancel_pub),
            worker_id="relay-1",
            clock=lambda: T0,
        )
        with pytest.raises(asyncio.CancelledError):
            await runner_c.relay_once()
        assert state_cancel.mark_calls == []

    asyncio.run(exercise())


def test_run_until_stopped_drains_full_batches_and_validates_interval() -> None:
    async def exercise() -> None:
        e1, e2, e3 = claimed_event(1), claimed_event(2), claimed_event(3)
        # Full batch (2) -> immediate next claim (partial batch 1) -> idle wait ->
        # empty batch (0) -> idle wait interrupted promptly by stop_event.
        state = FakeState([(e1, e2), (e3,), ()])
        stop = asyncio.Event()
        wait_timeouts: list[float | None] = []
        batches_seen: list[int] = []

        async def handle(_event: OutboxEvent) -> PublishResult:
            return PublishResult.accepted()

        runner = OutboxRelayRunner(
            uow_factory=lambda: FakeUoW(state),
            publisher=FakePublisher(handle),
            worker_id="relay-1",
            policy=OutboxRelayPolicy(batch_size=2),
            clock=lambda: T0,
        )
        for bad_interval in [
            0,
            -1.0,
            60.1,
            True,
            float("nan"),
            float("inf"),
            10**400,
        ]:
            with pytest.raises(OutboxValidationError):
                await runner.run_until_stopped(stop, poll_interval_seconds=bad_interval)

        real_relay_once = runner.relay_once
        real_wait_for = asyncio.wait_for

        async def spy_relay_once() -> OutboxRelayBatchResult:
            res = await real_relay_once()
            batches_seen.append(res.claimed)
            return res

        async def spy_wait_for(
            awaitable: Coroutine[object, object, object],
            *,
            timeout: float | None = None,
        ) -> object:
            wait_timeouts.append(timeout)
            if len(wait_timeouts) == 1:
                awaitable.close()
                raise TimeoutError
            stop.set()
            return await real_wait_for(awaitable, timeout=timeout)

        runner.relay_once = spy_relay_once
        orig_wait_for = asyncio.wait_for
        asyncio.wait_for = spy_wait_for  # ty: ignore[invalid-assignment]
        try:
            await orig_wait_for(
                runner.run_until_stopped(stop, poll_interval_seconds=30.0),
                timeout=1.0,
            )
        finally:
            asyncio.wait_for = orig_wait_for

        # Full batch (2) drained immediately with ZERO wait; waits occurred ONLY
        # after partial batch (1) and empty batch (0), then stopped promptly.
        assert batches_seen == [2, 1, 0]
        assert wait_timeouts == [30.0, 30.0]

    asyncio.run(exercise())
