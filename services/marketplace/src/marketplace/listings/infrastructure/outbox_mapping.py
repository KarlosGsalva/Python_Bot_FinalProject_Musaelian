"""Translate listing moderation and lifecycle intent into durable event envelopes."""

from datetime import datetime

from marketplace.listings.domain.eligibility import ListingLifecycleEventIntent
from marketplace.listings.domain.moderation import (
    ModerationEventIntent,
    ModerationEventKind,
)
from marketplace.listings.domain.values import ListingValidationError
from marketplace.outbox.domain import (
    OutboxEvent,
    OutboxEventId,
    create_pending_outbox_event,
)


def _event_details(intent: ModerationEventIntent) -> tuple[str, dict[str, object]]:
    if intent.kind is ModerationEventKind.LISTING_APPROVED:
        return "listing.moderation.approved.v1", {
            "is_public_eligible": intent.is_public_eligible,
        }
    if intent.reason_code is None or intent.reason_text is None:
        raise ListingValidationError("A rejection event requires a reason")
    return "listing.moderation.rejected.v1", {
        "reason_code": intent.reason_code.value,
        "reason_text": intent.reason_text,
    }


def moderation_outbox_event(
    intent: ModerationEventIntent,
    *,
    event_id: OutboxEventId,
    created_at: datetime,
    correlation_id: str | None,
) -> OutboxEvent:
    event_type, details = _event_details(intent)
    return create_pending_outbox_event(
        event_id=event_id,
        event_type=event_type,
        aggregate_type="LISTING",
        aggregate_id=intent.listing_id.value,
        routing_key=event_type,
        payload={
            "event_id": str(event_id.value),
            "event_type": event_type,
            "occurred_at": intent.occurred_at.isoformat().replace("+00:00", "Z"),
            "correlation_id": correlation_id,
            "listing_id": str(intent.listing_id.value),
            "owner_user_id": str(intent.owner_user_id.value),
            "content_version": intent.content_version,
            "decision_id": str(intent.decision_id.value),
            "submission_id": str(intent.submission_id.value),
            **details,
        },
        occurred_at=intent.occurred_at,
        created_at=created_at,
        correlation_id=correlation_id,
    )


_AVAILABILITY_EVENT = "listing.availability.changed.v1"


def lifecycle_outbox_event(
    intent: ListingLifecycleEventIntent,
    *,
    event_id: OutboxEventId,
    created_at: datetime,
    correlation_id: str | None,
) -> OutboxEvent:
    return create_pending_outbox_event(
        event_id=event_id,
        event_type=_AVAILABILITY_EVENT,
        aggregate_type="LISTING",
        aggregate_id=intent.listing_id.value,
        routing_key=_AVAILABILITY_EVENT,
        payload={
            "event_id": str(event_id.value),
            "event_type": _AVAILABILITY_EVENT,
            "occurred_at": intent.occurred_at.isoformat().replace("+00:00", "Z"),
            "correlation_id": correlation_id,
            "listing_id": str(intent.listing_id.value),
            "owner_user_id": str(intent.owner_user_id.value),
            "content_version": intent.content_version,
            "change_kind": intent.kind.value,
            "is_public_eligible": intent.is_public_eligible,
            "audit_id": str(intent.audit_id.value) if intent.audit_id else None,
        },
        occurred_at=intent.occurred_at,
        created_at=created_at,
        correlation_id=correlation_id,
    )
