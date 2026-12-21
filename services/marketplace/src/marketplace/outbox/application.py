"""Persistence and publication ports for transactional Marketplace outbox intent."""

import re
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Protocol, Self

from marketplace.outbox.domain import (
    OutboxEvent,
    OutboxEventId,
    OutboxValidationError,
)

BROKER_UNROUTABLE_ERROR_CODE = "BROKER_UNROUTABLE"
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
