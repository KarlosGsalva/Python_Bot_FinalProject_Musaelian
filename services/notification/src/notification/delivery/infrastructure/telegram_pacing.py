"""Conservative in-process global and per-chat Telegram outbound pacer."""

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from typing import Self

from notification.delivery.domain.values import TelegramDestinationId
from notification.delivery.infrastructure import telegram_settings as ts


def _check_bound(value: float, name: str, low: float, high: float) -> float:
    is_num = type(value) is int or (type(value) is float and math.isfinite(value))
    if not is_num or not low <= value <= high:
        raise ValueError(name)
    return float(value)


class LocalTelegramPacer:
    """In-process outbound pacer shared by Notification workers in one process.

    Running multiple Notification processes multiplies the effective outbound rate.
    """

    def __init__(
        self,
        *,
        max_messages_per_second: float = ts.DEFAULT_MAX_MESSAGES_PER_SECOND,
        per_chat_min_interval_seconds: float = ts.DEFAULT_PER_CHAT_MIN_INTERVAL_SECONDS,
        monotonic_clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_tracked_chats: int = 10_000,
    ) -> None:
        self._rate = _check_bound(
            max_messages_per_second, "max_messages_per_second", 0.1, 20.0
        )
        self._per_chat = _check_bound(
            per_chat_min_interval_seconds, "per_chat_min_interval_seconds", 0.0, 60.0
        )
        if type(max_tracked_chats) is not int or max_tracked_chats <= 0:
            raise ValueError("max_tracked_chats")
        if not callable(monotonic_clock) or not callable(sleep):
            raise TypeError("Expected callable monotonic_clock and sleep")
        self._global_interval = 1.0 / self._rate
        self._clock, self._sleep = monotonic_clock, sleep
        self._max_chats = max_tracked_chats
        self._lock = asyncio.Lock()
        self._global_next: float | None = None
        self._chat_next: dict[int, float] = {}

    @classmethod
    def from_settings(
        cls,
        settings: ts.NotificationTelegramTransportSettings,
        *,
        monotonic_clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> Self:
        if type(settings) is not ts.NotificationTelegramTransportSettings:
            raise TypeError("Expected NotificationTelegramTransportSettings")
        return cls(
            max_messages_per_second=settings.max_messages_per_second,
            per_chat_min_interval_seconds=settings.per_chat_min_interval_seconds,
            monotonic_clock=monotonic_clock,
            sleep=sleep,
        )

    @property
    def max_messages_per_second(self) -> float:
        return self._rate

    @property
    def per_chat_min_interval_seconds(self) -> float:
        return self._per_chat

    @property
    def tracked_chat_count(self) -> int:
        return len(self._chat_next)

    def _read_clock(self) -> float:
        now = self._clock()
        if type(now) not in (int, float) or not math.isfinite(now):
            raise RuntimeError("Monotonic clock returned non-finite timestamp")
        return float(now)

    def _prune_and_grant(self, chat_key: int, now: float) -> float:
        while self._chat_next and next(iter(self._chat_next.values())) <= now:
            self._chat_next.pop(next(iter(self._chat_next)))
        g_due = now if self._global_next is None else self._global_next
        c_due = self._chat_next.get(chat_key, now) if self._per_chat > 0.0 else now
        at_cap = (
            self._per_chat > 0.0
            and chat_key not in self._chat_next
            and len(self._chat_next) >= self._max_chats
        )
        cap_due = next(iter(self._chat_next.values())) if at_cap else now
        earliest = max(now, g_due, c_due, cap_due)
        if earliest > now:
            return earliest - now
        self._global_next = now + self._global_interval
        if self._per_chat > 0.0:
            self._chat_next.pop(chat_key, None)
            self._chat_next[chat_key] = now + self._per_chat
        return 0.0

    async def acquire(self, destination_id: TelegramDestinationId) -> float:
        """Wait until global and per-chat pacing allow dispatch; return waited seconds."""
        if type(destination_id) is not TelegramDestinationId:
            raise TypeError("Expected TelegramDestinationId")
        chat_key, waited = destination_id.value, 0.0
        while True:
            async with self._lock:
                wait = self._prune_and_grant(chat_key, self._read_clock())
                if wait == 0.0:
                    return waited
            await self._sleep(wait)
            waited += wait
