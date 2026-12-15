"""Lease-fenced outbox persistence within a caller-owned transaction."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import Select, Update, or_, select
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from marketplace.outbox.application import OutboxRepository
from marketplace.outbox.domain import (
    OutboxEvent,
    OutboxEventId,
    OutboxStatus,
    OutboxValidationError,
    normalize_outbox_label,
    normalize_outbox_timestamp,
    require_outbox_count,
)
from marketplace.outbox.infrastructure.tables import outbox_events


def _json_value(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_json_value(item) for item in value]
    return value


def _restore_claim(row: RowMapping) -> OutboxEvent:
    values = dict(row)
    for name in (
        "occurred_at",
        "created_at",
        "next_attempt_at",
        "lease_expires_at",
    ):
        values[name] = values[name].astimezone(UTC)
    values["event_id"] = OutboxEventId(values["event_id"])
    values["status"] = OutboxStatus(values["status"])
    return OutboxEvent(**values)


def _select_claimable_ids(now: datetime, limit: int) -> Select[tuple[UUID]]:
    columns = outbox_events.c
    return (
        select(columns.event_id)
        .where(
            columns.status == OutboxStatus.PENDING.value,
            columns.next_attempt_at <= now,
            or_(columns.lease_expires_at.is_(None), columns.lease_expires_at <= now),
        )
        .order_by(columns.next_attempt_at, columns.event_id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )


def _fenced_update(event_id: OutboxEventId, worker_id: str, attempt: int) -> Update:
    if not isinstance(event_id, OutboxEventId):
        raise OutboxValidationError("event_id must be an OutboxEventId")
    worker_id = normalize_outbox_label(worker_id, "worker_id", 64)
    require_outbox_count(attempt, "claimed_attempt", 1)
    columns = outbox_events.c
    return (
        outbox_events.update()
        .where(
            columns.event_id == event_id.value,
            columns.status == OutboxStatus.PENDING.value,
            columns.locked_by == worker_id,
            columns.publish_attempts == attempt,
        )
        .values(locked_by=None, lease_expires_at=None)
    )


class PostgresOutboxRepository(OutboxRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, event: OutboxEvent) -> None:
        if (
            not isinstance(event, OutboxEvent)
            or event.status is not OutboxStatus.PENDING
        ):
            raise OutboxValidationError("Outbox add requires a PENDING OutboxEvent")
        values = {
            column.name: getattr(event, column.name) for column in outbox_events.columns
        }
        values.update(
            event_id=event.event_id.value,
            status=event.status.value,
            payload=_json_value(event.payload),
        )
        await self._session.execute(outbox_events.insert().values(values))

    async def claim_pending_batch(
        self, *, worker_id: str, now: datetime, lease_seconds: int, limit: int
    ) -> tuple[OutboxEvent, ...]:
        worker_id = normalize_outbox_label(worker_id, "worker_id", 64)
        now = normalize_outbox_timestamp(now, "now")
        require_outbox_count(lease_seconds, "lease_seconds", 1)
        require_outbox_count(limit, "limit", 1)
        expires_at = now + timedelta(seconds=lease_seconds)
        ids = (await self._session.scalars(_select_claimable_ids(now, limit))).all()
        if not ids:
            return ()
        columns = outbox_events.c
        result = await self._session.execute(
            outbox_events.update()
            .where(columns.event_id.in_(ids))
            .values(
                locked_by=worker_id,
                lease_expires_at=expires_at,
                publish_attempts=columns.publish_attempts + 1,
            )
            .returning(outbox_events)
        )
        # UPDATE RETURNING does not guarantee the order of the locked selection.
        by_id = {row["event_id"]: _restore_claim(row) for row in result.mappings()}
        return tuple(by_id[event_id] for event_id in ids)

    async def mark_published(
        self,
        *,
        event_id: OutboxEventId,
        worker_id: str,
        claimed_attempt: int,
        published_at: datetime,
    ) -> bool:
        published_at = normalize_outbox_timestamp(published_at, "published_at")
        statement = _fenced_update(event_id, worker_id, claimed_attempt).values(
            status=OutboxStatus.PUBLISHED.value,
            published_at=published_at,
            last_error_code=None,
        )
        connection = await self._session.connection()
        result = await connection.execute(statement)
        return result.rowcount == 1

    async def release_lease(
        self,
        *,
        event_id: OutboxEventId,
        worker_id: str,
        claimed_attempt: int,
        next_attempt_at: datetime,
        error_code: str,
    ) -> bool:
        next_attempt_at = normalize_outbox_timestamp(next_attempt_at, "next_attempt_at")
        error_code = normalize_outbox_label(error_code, "error_code", 64)
        statement = _fenced_update(event_id, worker_id, claimed_attempt).values(
            next_attempt_at=next_attempt_at, last_error_code=error_code
        )
        connection = await self._session.connection()
        result = await connection.execute(statement)
        return result.rowcount == 1
