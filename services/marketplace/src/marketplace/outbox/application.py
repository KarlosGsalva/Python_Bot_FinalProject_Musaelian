"""Persistence and publication ports for transactional Marketplace outbox intent."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from types import TracebackType
from typing import Protocol, Self

from marketplace.outbox.domain import (
    OutboxEvent,
    OutboxEventId,
    OutboxValidationError,
    normalize_outbox_timestamp,
    require_outbox_count,
)

BROKER_UNROUTABLE_ERROR_CODE = "BROKER_UNROUTABLE"
DEFAULT_RELAY_BACKOFF_SECONDS: tuple[int, ...] = (5, 15, 60, 300, 900)
_ERROR_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


class PublishOutcomeStatus(Enum):
    """Explicit broker outcome classes for a single outbox publish attempt."""

    ACCEPTED = "ACCEPTED"
    UNROUTABLE = "UNROUTABLE"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class PublishResult:
    """Validated, sanitized result of publishing one outbox event."""

    status: PublishOutcomeStatus
    error_code: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.status, PublishOutcomeStatus):
            raise OutboxValidationError("status must be a PublishOutcomeStatus")
        if self.status is PublishOutcomeStatus.ACCEPTED:
            if self.error_code is not None:
                raise OutboxValidationError("ACCEPTED publish cannot carry error_code")
            return
        if self.status is PublishOutcomeStatus.UNROUTABLE:
            if self.error_code != BROKER_UNROUTABLE_ERROR_CODE:
                raise OutboxValidationError("UNROUTABLE requires BROKER_UNROUTABLE")
            return
        if not isinstance(self.error_code, str) or not _ERROR_CODE_RE.fullmatch(
            self.error_code
        ):
            raise OutboxValidationError("UNKNOWN publish requires a valid error_code")

    @classmethod
    def accepted(cls) -> Self:
        return cls(PublishOutcomeStatus.ACCEPTED)

    @classmethod
    def unroutable(cls) -> Self:
        return cls(PublishOutcomeStatus.UNROUTABLE, BROKER_UNROUTABLE_ERROR_CODE)

    @classmethod
    def unknown(cls, error_code: str) -> Self:
        return cls(PublishOutcomeStatus.UNKNOWN, error_code)


@dataclass(frozen=True, slots=True)
class OutboxRelayPolicy:
    """Bounded claim and capped backoff policy for outbox relay recovery."""

    lease_seconds: int = 30
    batch_size: int = 20
    backoff_seconds: tuple[int, ...] = DEFAULT_RELAY_BACKOFF_SECONDS

    def __post_init__(self) -> None:
        if type(self.lease_seconds) is not int or not 1 <= self.lease_seconds <= 3600:
            raise OutboxValidationError("lease_seconds must be in 1..3600")
        if type(self.batch_size) is not int or not 1 <= self.batch_size <= 100:
            raise OutboxValidationError("batch_size must be in 1..100")
        if not isinstance(self.backoff_seconds, tuple) or not self.backoff_seconds:
            raise OutboxValidationError("backoff_seconds must be a nonempty tuple")
        previous = 0
        for delay in self.backoff_seconds:
            if type(delay) is not int or not 1 <= delay <= 86400 or delay < previous:
                raise OutboxValidationError(
                    "backoff_seconds must be non-decreasing integers in 1..86400"
                )
            previous = delay

    def next_attempt_at(self, *, now: datetime, publish_attempts: int) -> datetime:
        utc_now = normalize_outbox_timestamp(now, "now")
        require_outbox_count(publish_attempts, "publish_attempts", 1)
        index = min(publish_attempts - 1, len(self.backoff_seconds) - 1)
        return utc_now + timedelta(seconds=self.backoff_seconds[index])


@dataclass(frozen=True, slots=True)
class OutboxRelayBatchResult:
    """Accounted outcomes for one relay_once() execution."""

    claimed: int = 0
    published: int = 0
    unroutable: int = 0
    unknown: int = 0
    stale_fenced: int = 0

    def __post_init__(self) -> None:
        counts = (
            ("claimed", self.claimed),
            ("published", self.published),
            ("unroutable", self.unroutable),
            ("unknown", self.unknown),
            ("stale_fenced", self.stale_fenced),
        )
        for name, value in counts:
            require_outbox_count(value, name, 0)
        total = self.published + self.unroutable + self.unknown + self.stale_fenced
        if total != self.claimed:
            raise OutboxValidationError("Relay outcome counts must equal claimed")


class OutboxPublisher(Protocol):
    """Publish one committed outbox event and classify its broker outcome."""

    async def publish(self, event: OutboxEvent) -> PublishResult: ...


class OutboxRepository(Protocol):
    """Persist outbox changes within the caller's transaction."""

    async def add(self, event: OutboxEvent) -> None: ...

    async def claim_pending_batch(
        self, *, worker_id: str, now: datetime, lease_seconds: int, limit: int
    ) -> tuple[OutboxEvent, ...]: ...

    async def mark_published(
        self,
        *,
        event_id: OutboxEventId,
        worker_id: str,
        claimed_attempt: int,
        published_at: datetime,
    ) -> bool: ...

    async def release_lease(
        self,
        *,
        event_id: OutboxEventId,
        worker_id: str,
        claimed_attempt: int,
        next_attempt_at: datetime,
        error_code: str,
    ) -> bool: ...


class OutboxRelayUnitOfWork(Protocol):
    """Short explicit transaction boundary for outbox claim and completion."""

    @property
    def outbox(self) -> OutboxRepository: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


type OutboxRelayUnitOfWorkFactory = Callable[[], OutboxRelayUnitOfWork]
