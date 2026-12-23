"""Tests for deterministic in-process Telegram outbound pacing."""

import asyncio
import heapq
from typing import Any, cast

import pytest

from notification.delivery.domain.values import TelegramDestinationId
from notification.delivery.infrastructure.telegram_pacing import LocalTelegramPacer
from notification.delivery.infrastructure.telegram_settings import (
    NotificationTelegramTransportSettings,
)


class _VirtualScheduler:
    """Deterministic virtual clock and sleep scheduler for concurrent pacing tests."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start
        self._seq = 0
        self._waiters: list[tuple[float, int, asyncio.Future[None]]] = []
        self.sleep_calls: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.sleep_calls.append(delay)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        self._seq += 1
        heapq.heappush(self._waiters, (self.now + delay, self._seq, fut))
        try:
            await fut
        finally:
            if not fut.done():
                fut.cancel()

    async def pump(self) -> None:
        while True:
            await asyncio.sleep(0)
            while self._waiters and self._waiters[0][2].cancelled():
                heapq.heappop(self._waiters)
            if not self._waiters:
                return
            wake_at, _, fut = heapq.heappop(self._waiters)
            self.now = max(self.now, wake_at)
            if not fut.done():
                fut.set_result(None)
            await asyncio.sleep(0)


def test_global_pacing_sustained_throttling_across_distinct_chats() -> None:
    async def run() -> None:
        now = 10.0

        async def advance(delay: float) -> None:
            nonlocal now
            now += delay

        pacer = LocalTelegramPacer(
            max_messages_per_second=10.0,
            per_chat_min_interval_seconds=1.1,
            monotonic_clock=lambda: now,
            sleep=advance,
        )
        acquired_at: list[float] = []
        waited: list[float] = []
        for idx in range(1, 11):
            w = await pacer.acquire(TelegramDestinationId(idx))
            waited.append(round(w, 6))
            acquired_at.append(round(now, 6))

        assert waited[0] == 0.0
        assert all(w == pytest.approx(0.1) for w in waited[1:])
        assert acquired_at == [pytest.approx(10.0 + 0.1 * i) for i in range(10)]

    asyncio.run(run())


def test_per_chat_cooldown_does_not_block_other_chats() -> None:
    async def run() -> None:
        sched = _VirtualScheduler(start=0.0)
        pacer = LocalTelegramPacer(
            max_messages_per_second=10.0,
            per_chat_min_interval_seconds=1.1,
            monotonic_clock=sched.clock,
            sleep=sched.sleep,
        )
        chat_a = TelegramDestinationId(101)
        chat_b = TelegramDestinationId(202)
        events: list[tuple[str, float]] = []

        async def send(label: str, dest: TelegramDestinationId) -> float:
            w = await pacer.acquire(dest)
            events.append((label, round(sched.now, 6)))
            return w

        t1 = asyncio.create_task(send("A1", chat_a))
        await asyncio.sleep(0)
        t2 = asyncio.create_task(send("A2", chat_a))
        await asyncio.sleep(0)
        t3 = asyncio.create_task(send("B1", chat_b))
        await sched.pump()
        w1, w2, w3 = await asyncio.gather(t1, t2, t3)

        assert w1 == 0.0
        assert w3 == pytest.approx(0.1)
        assert w2 == pytest.approx(1.1)
        assert events == [
            ("A1", pytest.approx(0.0)),
            ("B1", pytest.approx(0.1)),
            ("A2", pytest.approx(1.1)),
        ]

    asyncio.run(run())


def test_concurrent_same_chat_workers_serialize_without_stampede() -> None:
    async def run() -> None:
        sched = _VirtualScheduler(start=0.0)
        pacer = LocalTelegramPacer(
            max_messages_per_second=10.0,
            per_chat_min_interval_seconds=1.1,
            monotonic_clock=sched.clock,
            sleep=sched.sleep,
        )
        chat = TelegramDestinationId(777)
        acquired: list[float] = []

        async def worker() -> None:
            await pacer.acquire(chat)
            acquired.append(round(sched.now, 6))

        tasks = [asyncio.create_task(worker()) for _ in range(4)]
        await sched.pump()
        await asyncio.gather(*tasks)

        assert acquired == [
            pytest.approx(0.0),
            pytest.approx(1.1),
            pytest.approx(2.2),
            pytest.approx(3.3),
        ]

    asyncio.run(run())


def test_cancellation_during_wait_does_not_poison_future_slots() -> None:
    async def run() -> None:
        sched = _VirtualScheduler(start=0.0)
        pacer = LocalTelegramPacer(
            max_messages_per_second=10.0,
            per_chat_min_interval_seconds=1.1,
            monotonic_clock=sched.clock,
            sleep=sched.sleep,
        )
        chat_a = TelegramDestinationId(1)
        chat_b = TelegramDestinationId(2)

        assert await pacer.acquire(chat_a) == 0.0

        cancelled_task = asyncio.create_task(pacer.acquire(chat_a))
        await asyncio.sleep(0)
        cancelled_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled_task

        other_task = asyncio.create_task(pacer.acquire(chat_b))
        await sched.pump()
        assert await other_task == pytest.approx(0.1)
        assert sched.now == pytest.approx(0.1)

        next_a = asyncio.create_task(pacer.acquire(chat_a))
        await sched.pump()
        assert await next_a == pytest.approx(1.0)
        assert sched.now == pytest.approx(1.1)

    asyncio.run(run())


def test_pruning_expires_old_entries_and_bounds_tracked_chats() -> None:
    async def run() -> None:
        now = 0.0

        async def advance(delay: float) -> None:
            nonlocal now
            now += delay

        pacer = LocalTelegramPacer(
            max_messages_per_second=10.0,
            per_chat_min_interval_seconds=1.0,
            monotonic_clock=lambda: now,
            sleep=advance,
            max_tracked_chats=3,
        )
        for chat_id in range(1, 7):
            await pacer.acquire(TelegramDestinationId(chat_id))
            assert pacer.tracked_chat_count <= 3

        now += 5.0
        await pacer.acquire(TelegramDestinationId(99))
        assert pacer.tracked_chat_count == 1

    asyncio.run(run())


def test_f9_capacity_backpressure_preserves_active_cooldowns_on_revisit() -> None:
    async def run() -> None:
        now = 0.0

        async def advance(delay: float) -> None:
            nonlocal now
            now += delay

        pacer = LocalTelegramPacer(
            max_messages_per_second=10.0,
            per_chat_min_interval_seconds=1.0,
            monotonic_clock=lambda: now,
            sleep=advance,
            max_tracked_chats=3,
        )
        chat_a = TelegramDestinationId(1)
        chat_b = TelegramDestinationId(2)
        chat_c = TelegramDestinationId(3)
        chat_d = TelegramDestinationId(4)

        times: list[tuple[int, float]] = []
        for dest in (chat_a, chat_b, chat_c, chat_d, chat_a):
            await pacer.acquire(dest)
            times.append((dest.value, round(now, 6)))
            assert pacer.tracked_chat_count <= 3

        first_a = times[0][1]
        second_a = times[4][1]
        assert second_a - first_a >= 1.0
        assert times == [
            (1, pytest.approx(0.0)),
            (2, pytest.approx(0.1)),
            (3, pytest.approx(0.2)),
            (4, pytest.approx(1.0)),
            (1, pytest.approx(1.1)),
        ]

    asyncio.run(run())


def test_f9_cancellation_during_capacity_wait_allows_subsequent_acquisition() -> None:
    async def run() -> None:
        sched = _VirtualScheduler(start=0.0)
        pacer = LocalTelegramPacer(
            max_messages_per_second=10.0,
            per_chat_min_interval_seconds=1.0,
            monotonic_clock=sched.clock,
            sleep=sched.sleep,
            max_tracked_chats=2,
        )
        chat_a = TelegramDestinationId(1)
        chat_b = TelegramDestinationId(2)
        chat_c = TelegramDestinationId(3)
        chat_d = TelegramDestinationId(4)

        assert await pacer.acquire(chat_a) == 0.0
        t_b = asyncio.create_task(pacer.acquire(chat_b))
        await sched.pump()
        assert await t_b == pytest.approx(0.1)
        assert sched.now == pytest.approx(0.1)

        # Capacity is full (A due at 1.0, B due at 1.1); C waits for capacity.
        t_c = asyncio.create_task(pacer.acquire(chat_c))
        await asyncio.sleep(0)
        t_c.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_c
        assert pacer.tracked_chat_count == 2

        # Subsequent acquisition for D waits cleanly until A's cooldown expires at 1.0.
        t_d = asyncio.create_task(pacer.acquire(chat_d))
        await sched.pump()
        assert await t_d == pytest.approx(0.9)
        assert sched.now == pytest.approx(1.0)
        assert pacer.tracked_chat_count == 2

    asyncio.run(run())


def test_zero_per_chat_interval_allowed_for_injected_tests_only() -> None:
    async def run() -> None:
        now = 0.0

        async def advance(delay: float) -> None:
            nonlocal now
            now += delay

        pacer = LocalTelegramPacer(
            max_messages_per_second=20.0,
            per_chat_min_interval_seconds=0.0,
            monotonic_clock=lambda: now,
            sleep=advance,
        )
        chat = TelegramDestinationId(55)
        assert await pacer.acquire(chat) == 0.0
        assert await pacer.acquire(chat) == pytest.approx(0.05)
        assert pacer.tracked_chat_count == 0

    asyncio.run(run())


def test_from_settings_preserves_production_bounds() -> None:
    settings = NotificationTelegramTransportSettings.from_env(
        {"TELEGRAM_BOT_TOKEN": "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234"}
    )
    pacer = LocalTelegramPacer.from_settings(settings)
    assert pacer.max_messages_per_second == 10.0
    assert pacer.per_chat_min_interval_seconds == 1.1


@pytest.mark.parametrize(
    "bad_rate", [0, -1, 1e-308, 0.05, 20.1, float("nan"), float("inf"), True]
)
def test_pacer_rejects_invalid_rate(bad_rate: object) -> None:
    with pytest.raises(ValueError):
        LocalTelegramPacer(max_messages_per_second=cast(Any, bad_rate))


@pytest.mark.parametrize("bad_interval", [-0.1, 60.1, float("nan"), float("inf"), True])
def test_pacer_rejects_invalid_per_chat_interval(bad_interval: object) -> None:
    with pytest.raises(ValueError):
        LocalTelegramPacer(per_chat_min_interval_seconds=cast(Any, bad_interval))


def test_pacer_rejects_invalid_destination_and_bad_max_chats() -> None:
    with pytest.raises(ValueError):
        LocalTelegramPacer(max_tracked_chats=0)
    with pytest.raises(ValueError):
        LocalTelegramPacer(max_tracked_chats=cast(Any, True))
    pacer = LocalTelegramPacer()
    with pytest.raises(TypeError):
        asyncio.run(pacer.acquire(cast(Any, 123)))
