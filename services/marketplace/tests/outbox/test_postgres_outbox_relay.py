"""PostgreSQL-only outbox relay concurrency, fencing, F2 and F4 recovery tests."""

import asyncio
import os
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from marketplace.db.engine import create_session_factory
from marketplace.db.settings import DatabaseSettings, migration_url_from_env
from marketplace.outbox.application import (
    OutboxRelayBatchResult,
    OutboxRelayPolicy,
    PublishResult,
)
from marketplace.outbox.domain import (
    OutboxEvent,
    OutboxEventId,
    OutboxStatus,
    create_pending_outbox_event,
)
from marketplace.outbox.infrastructure.relay import OutboxRelayRunner
from marketplace.outbox.infrastructure.uow import PostgresOutboxUnitOfWork

pytestmark = pytest.mark.postgres

T0 = datetime(2026, 12, 21, 16, 0, 0, tzinfo=UTC)


def make_event(number: int, *, occurred_at: datetime = T0) -> OutboxEvent:
    uid = UUID(int=9000 + number)
    return create_pending_outbox_event(
        event_id=OutboxEventId(uid),
        event_type="listing.moderation.approved.v1",
        aggregate_type="LISTING",
        aggregate_id=uuid4(),
        routing_key="listing.moderation.approved.v1",
        payload={"event_id": str(uid)},
        occurred_at=occurred_at,
        created_at=occurred_at,
    )


class CallbackPublisher:
    def __init__(
        self, handler: Callable[[OutboxEvent], Awaitable[PublishResult]]
    ) -> None:
        self._handler = handler
        self.published: list[OutboxEventId] = []

    async def publish(self, event: OutboxEvent) -> PublishResult:
        self.published.append(event.event_id)
        return await self._handler(event)


@pytest.fixture
def relay_db(
    database_settings: DatabaseSettings,
) -> Iterator[tuple[AsyncEngine, asyncio.Runner]]:
    command.upgrade(Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head")
    migrator = create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    engine = create_async_engine(database_settings.database_url, hide_parameters=True)
    cleanup = text("TRUNCATE marketplace.outbox_events")
    with asyncio.Runner() as runner:
        with migrator.begin() as conn:
            conn.execute(cleanup)
        try:
            yield engine, runner
        finally:
            runner.run(engine.dispose())
            try:
                with migrator.begin() as conn:
                    conn.execute(cleanup)
            finally:
                migrator.dispose()


async def seed_events(engine: AsyncEngine, events: list[OutboxEvent]) -> None:
    sessions = create_session_factory(engine)
    async with PostgresOutboxUnitOfWork(sessions) as uow:
        for event in events:
            await uow.outbox.add(event)
        await uow.commit()


async def fetch_row(engine: AsyncEngine, event_id: UUID) -> dict[str, object]:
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


def test_concurrent_relays_claim_disjoint_rows_with_skip_locked(
    relay_db: tuple[AsyncEngine, asyncio.Runner],
) -> None:
    engine, runner = relay_db
    events = [make_event(i) for i in range(1, 5)]

    async def exercise() -> None:
        await seed_events(engine, events)
        sessions = create_session_factory(engine)
        barrier = asyncio.Barrier(2)

        async def ok(_event: OutboxEvent) -> PublishResult:
            return PublishResult.accepted()

        pub_a, pub_b = CallbackPublisher(ok), CallbackPublisher(ok)
        policy = OutboxRelayPolicy(batch_size=2, lease_seconds=30)

        class SyncedUoW(PostgresOutboxUnitOfWork):
            async def commit(self) -> None:
                await super().commit()

        async def run_worker(
            worker_id: str, pub: CallbackPublisher
        ) -> OutboxRelayBatchResult:
            await barrier.wait()
            relay = OutboxRelayRunner(
                uow_factory=lambda: SyncedUoW(sessions),
                publisher=pub,
                worker_id=worker_id,
                policy=policy,
                clock=lambda: T0,
            )
            return await relay.relay_once()

        res_a, res_b = await asyncio.gather(
            run_worker("relay-a", pub_a), run_worker("relay-b", pub_b)
        )
        assert res_a.published + res_b.published == 4
        assert set(pub_a.published).isdisjoint(set(pub_b.published))
        assert set(pub_a.published) | set(pub_b.published) == {
            e.event_id for e in events
        }

    runner.run(exercise())


def test_f2_sequential_batch_expiry_and_reclaim_in_postgres(
    relay_db: tuple[AsyncEngine, asyncio.Runner],
) -> None:
    engine, runner = relay_db
    e1, e2 = make_event(10), make_event(11)

    async def exercise() -> None:
        await seed_events(engine, [e1, e2])
        sessions = create_session_factory(engine)
        now = T0

        async def slow_first(_event: OutboxEvent) -> PublishResult:
            nonlocal now
            now = T0 + timedelta(seconds=31)
            return PublishResult.accepted()

        pub1 = CallbackPublisher(slow_first)
        relay1 = OutboxRelayRunner(
            uow_factory=lambda: PostgresOutboxUnitOfWork(sessions),
            publisher=pub1,
            worker_id="relay-1",
            policy=OutboxRelayPolicy(lease_seconds=30, batch_size=2),
            clock=lambda: now,
        )
        first = await relay1.relay_once()
        assert first == OutboxRelayBatchResult(claimed=2, published=1, stale_fenced=1)
        assert pub1.published == [e1.event_id]

        row2 = await fetch_row(engine, e2.event_id.value)
        assert row2["status"] == OutboxStatus.PENDING.value
        assert row2["publish_attempts"] == 1

        async def ok(_event: OutboxEvent) -> PublishResult:
            return PublishResult.accepted()

        pub2 = CallbackPublisher(ok)
        relay2 = OutboxRelayRunner(
            uow_factory=lambda: PostgresOutboxUnitOfWork(sessions),
            publisher=pub2,
            worker_id="relay-2",
            policy=OutboxRelayPolicy(lease_seconds=30, batch_size=2),
            clock=lambda: now,
        )
        second = await relay2.relay_once()
        assert second == OutboxRelayBatchResult(claimed=1, published=1)
        assert pub2.published == [e2.event_id]
        final2 = await fetch_row(engine, e2.event_id.value)
        assert final2["status"] == OutboxStatus.PUBLISHED.value
        assert final2["publish_attempts"] == 2

    runner.run(exercise())


def test_f4_late_confirm_without_reclaim_and_fencing_against_other_and_same_worker(
    relay_db: tuple[AsyncEngine, asyncio.Runner],
) -> None:
    engine, runner = relay_db
    e_late, e_other, e_same = make_event(20), make_event(21), make_event(22)

    async def exercise() -> None:
        await seed_events(engine, [e_late])
        sessions = create_session_factory(engine)
        clock_now = T0

        # (a) Finishes after lease expiry with NO competing reclaim -> succeeds.
        async def slow_ok(_event: OutboxEvent) -> PublishResult:
            nonlocal clock_now
            clock_now = T0 + timedelta(seconds=45)
            return PublishResult.accepted()

        relay = OutboxRelayRunner(
            uow_factory=lambda: PostgresOutboxUnitOfWork(sessions),
            publisher=CallbackPublisher(slow_ok),
            worker_id="relay-a",
            policy=OutboxRelayPolicy(lease_seconds=30, batch_size=1),
            clock=lambda: clock_now,
        )
        assert await relay.relay_once() == OutboxRelayBatchResult(
            claimed=1, published=1
        )
        row_a = await fetch_row(engine, e_late.event_id.value)
        assert row_a["status"] == OutboxStatus.PUBLISHED.value
        assert row_a["publish_attempts"] == 1

        # (b) Other worker reclaims after expiry -> first worker fenced.
        # (c) Same worker ID reclaims after expiry -> earlier attempt fenced.
        for event, reclaimer in [(e_other, "relay-b"), (e_same, "relay-a")]:
            await seed_events(engine, [event])
            in_publish = asyncio.Event()
            resume_first = asyncio.Event()

            async def paused_publish(
                _ev: OutboxEvent,
                started: asyncio.Event = in_publish,
                gate: asyncio.Event = resume_first,
            ) -> PublishResult:
                started.set()
                await gate.wait()
                return PublishResult.accepted()

            async def fast_publish(_ev: OutboxEvent) -> PublishResult:
                return PublishResult.accepted()

            first_relay = OutboxRelayRunner(
                uow_factory=lambda: PostgresOutboxUnitOfWork(sessions),
                publisher=CallbackPublisher(paused_publish),
                worker_id="relay-a",
                policy=OutboxRelayPolicy(lease_seconds=30, batch_size=1),
                clock=lambda: T0,
            )
            reclaim_relay = OutboxRelayRunner(
                uow_factory=lambda: PostgresOutboxUnitOfWork(sessions),
                publisher=CallbackPublisher(fast_publish),
                worker_id=reclaimer,
                policy=OutboxRelayPolicy(lease_seconds=30, batch_size=1),
                clock=lambda: T0 + timedelta(seconds=31),
            )
            task1 = asyncio.create_task(first_relay.relay_once())
            await in_publish.wait()
            assert await reclaim_relay.relay_once() == OutboxRelayBatchResult(
                claimed=1, published=1
            )
            resume_first.set()
            assert await task1 == OutboxRelayBatchResult(claimed=1, stale_fenced=1)
            row = await fetch_row(engine, event.event_id.value)
            assert row["status"] == OutboxStatus.PUBLISHED.value
            assert row["publish_attempts"] == 2

    runner.run(exercise())


def test_crash_after_claim_and_backoff_recovery_in_postgres(
    relay_db: tuple[AsyncEngine, asyncio.Runner],
) -> None:
    engine, runner = relay_db
    e_crash, e_fail = make_event(30), make_event(31)

    async def exercise() -> None:
        await seed_events(engine, [e_crash])
        sessions = create_session_factory(engine)
        # Simulate crash after Tx 1 claim.
        async with PostgresOutboxUnitOfWork(sessions) as uow:
            claimed = await uow.outbox.claim_pending_batch(
                worker_id="crashed-worker", now=T0, lease_seconds=30, limit=5
            )
            await uow.commit()
        assert len(claimed) == 1

        async def ok(_ev: OutboxEvent) -> PublishResult:
            return PublishResult.accepted()

        # Before lease expiry: nothing claimable.
        early = OutboxRelayRunner(
            uow_factory=lambda: PostgresOutboxUnitOfWork(sessions),
            publisher=CallbackPublisher(ok),
            worker_id="relay-2",
            clock=lambda: T0 + timedelta(seconds=29),
        )
        assert await early.relay_once() == OutboxRelayBatchResult()

        # At lease expiry: reclaimed and published.
        recovered = OutboxRelayRunner(
            uow_factory=lambda: PostgresOutboxUnitOfWork(sessions),
            publisher=CallbackPublisher(ok),
            worker_id="relay-2",
            clock=lambda: T0 + timedelta(seconds=30),
        )
        assert await recovered.relay_once() == OutboxRelayBatchResult(
            claimed=1, published=1
        )
        assert (await fetch_row(engine, e_crash.event_id.value))[
            "publish_attempts"
        ] == 2

        # Failed publish schedules 5s backoff and is not reclaimed early.
        await seed_events(engine, [e_fail])

        async def fail(_ev: OutboxEvent) -> PublishResult:
            return PublishResult.unknown("BROKER_CONFIRM_TIMEOUT")

        failing = OutboxRelayRunner(
            uow_factory=lambda: PostgresOutboxUnitOfWork(sessions),
            publisher=CallbackPublisher(fail),
            worker_id="relay-1",
            clock=lambda: T0,
        )
        assert await failing.relay_once() == OutboxRelayBatchResult(
            claimed=1, unknown=1
        )
        row = await fetch_row(engine, e_fail.event_id.value)
        assert row["status"] == OutboxStatus.PENDING.value
        assert row["last_error_code"] == "BROKER_CONFIRM_TIMEOUT"
        assert row["next_attempt_at"] == T0 + timedelta(seconds=5)

        too_soon = OutboxRelayRunner(
            uow_factory=lambda: PostgresOutboxUnitOfWork(sessions),
            publisher=CallbackPublisher(ok),
            worker_id="relay-2",
            clock=lambda: T0 + timedelta(seconds=4),
        )
        assert await too_soon.relay_once() == OutboxRelayBatchResult()

        due = OutboxRelayRunner(
            uow_factory=lambda: PostgresOutboxUnitOfWork(sessions),
            publisher=CallbackPublisher(ok),
            worker_id="relay-2",
            clock=lambda: T0 + timedelta(seconds=5),
        )
        assert await due.relay_once() == OutboxRelayBatchResult(claimed=1, published=1)
        done = await fetch_row(engine, e_fail.event_id.value)
        assert done["status"] == OutboxStatus.PUBLISHED.value
        assert done["last_error_code"] is None
        assert done["publish_attempts"] == 2

    runner.run(exercise())
