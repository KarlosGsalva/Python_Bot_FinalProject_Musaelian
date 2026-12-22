"""Single-snapshot read-only PostgreSQL repository for notification revalidation."""

from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from psycopg import DataError as PsycopgDataError
from psycopg import Error as PsycopgError
from sqlalchemy.exc import (
    DataError,
    MultipleResultsFound,
    SQLAlchemyError,
    StatementError,
)
from sqlalchemy.ext.asyncio import AsyncSession

from marketplace.identity.infrastructure.tables import users
from marketplace.listings.application.revalidation_ports import (
    CorruptedRevalidationStateError,
    ModerationRevalidationSnapshot,
    RevalidationStorageUnavailableError,
    RevalidationValidationError,
)
from marketplace.listings.infrastructure.tables import (
    listing_moderation_decisions as decisions,
)
from marketplace.listings.infrastructure.tables import listing_submissions as subs
from marketplace.listings.infrastructure.tables import listings
from marketplace.outbox.infrastructure.tables import outbox_events as outbox

_UUID_SQL_RE = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
_DECODE_ERRORS = (PsycopgDataError, ValueError, OverflowError, RecursionError)
_CORRUPTED_ERRORS = (MultipleResultsFound, DataError, *_DECODE_ERRORS)
_TRANSIENT_ERRORS = (SQLAlchemyError, PsycopgError, OSError, TimeoutError)


def _json_uuid(key: str) -> sa.ColumnElement[UUID | None]:
    raw = outbox.c.payload.op("->>")(key)
    return sa.case(
        (
            sa.and_(
                sa.func.jsonb_typeof(outbox.c.payload.op("->")(key)) == "string",
                raw.op("~")(_UUID_SQL_RE),
            ),
            sa.cast(raw, sa.Uuid),
        ),
        else_=None,
    )


_SNAPSHOT_QUERY = sa.select(
    outbox.c.event_id.label("outbox_event_id"),
    outbox.c.event_type.label("outbox_event_type"),
    outbox.c.aggregate_type.label("outbox_aggregate_type"),
    outbox.c.aggregate_id.label("outbox_aggregate_id"),
    outbox.c.routing_key.label("outbox_routing_key"),
    outbox.c.payload.label("outbox_payload"),
    decisions.c.decision_id.label("decision_id"),
    decisions.c.submission_id.label("decision_submission_id"),
    decisions.c.listing_id.label("decision_listing_id"),
    decisions.c.content_version.label("decision_content_version"),
    decisions.c.outcome.label("decision_outcome"),
    decisions.c.reason_code.label("decision_reason_code"),
    decisions.c.reason_text.label("decision_reason_text"),
    subs.c.submission_id.label("submission_id"),
    subs.c.listing_id.label("submission_listing_id"),
    subs.c.owner_user_id.label("submission_owner_user_id"),
    subs.c.content_version.label("submission_content_version"),
    subs.c.status.label("submission_status"),
    sa.case(
        (
            sa.func.jsonb_typeof(subs.c.content_snapshot.op("->")("title")) == "string",
            subs.c.content_snapshot.op("->>")("title"),
        ),
        else_=None,
    ).label("submission_title"),
    listings.c.listing_id.label("listing_id"),
    listings.c.owner_user_id.label("listing_owner_user_id"),
    listings.c.title.label("listing_title"),
    listings.c.status.label("listing_status"),
    listings.c.content_version.label("listing_content_version"),
    listings.c.approved_content_version.label("listing_approved_content_version"),
    listings.c.is_active.label("listing_is_active"),
    listings.c.is_restricted.label("listing_is_restricted"),
    users.c.user_id.label("user_id"),
    users.c.telegram_user_id.label("telegram_user_id"),
    users.c.current_terms_version.label("current_terms_version"),
    users.c.current_terms_accepted_at.label("current_terms_accepted_at"),
    users.c.current_privacy_version.label("current_privacy_version"),
    users.c.current_privacy_acknowledged_at.label("current_privacy_acknowledged_at"),
).select_from(
    outbox.outerjoin(decisions, decisions.c.decision_id == _json_uuid("decision_id"))
    .outerjoin(subs, subs.c.submission_id == _json_uuid("submission_id"))
    .outerjoin(listings, listings.c.listing_id == outbox.c.aggregate_id)
    .outerjoin(users, users.c.user_id == _json_uuid("owner_user_id"))
)


def _utc(value: object) -> datetime | None:
    if value is None:
        return None
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise CorruptedRevalidationStateError("Naive persisted timestamp")
    try:
        return value.astimezone(UTC)
    except OverflowError:
        raise CorruptedRevalidationStateError(
            "Out-of-range persisted timestamp"
        ) from None


class PostgresNotificationRevalidationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_moderation_snapshot(
        self, event_id: UUID
    ) -> ModerationRevalidationSnapshot | None:
        if type(event_id) is not UUID:
            raise RevalidationValidationError("Expected UUID event_id")
        stmt = _SNAPSHOT_QUERY.where(outbox.c.event_id == event_id)
        try:
            result = await self._session.execute(stmt)
            row = result.mappings().one_or_none()
        except _CORRUPTED_ERRORS:
            raise CorruptedRevalidationStateError(
                "Corrupted revalidation snapshot"
            ) from None
        except _TRANSIENT_ERRORS as exc:
            if isinstance(exc, StatementError) and isinstance(exc.orig, _DECODE_ERRORS):
                raise CorruptedRevalidationStateError(
                    "Corrupted revalidation snapshot"
                ) from None
            raise RevalidationStorageUnavailableError("Database unavailable") from None
        if row is None:
            return None
        data = dict(row)
        data["current_terms_accepted_at"] = _utc(data["current_terms_accepted_at"])
        data["current_privacy_acknowledged_at"] = _utc(
            data["current_privacy_acknowledged_at"]
        )
        return ModerationRevalidationSnapshot(**data)
