"""Persistence contract for transactional intent and fenced relay leases."""

from datetime import datetime
from typing import Protocol

from marketplace.outbox.domain import OutboxEvent, OutboxEventId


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
