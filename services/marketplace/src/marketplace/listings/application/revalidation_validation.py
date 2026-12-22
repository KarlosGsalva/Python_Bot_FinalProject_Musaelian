"""Authoritative snapshot validation helpers for moderation revalidation."""

from collections.abc import Mapping
from datetime import datetime
from uuid import UUID

from marketplace.listings.application import revalidation_ports as rp
from marketplace.listings.domain.eligibility import (
    ListingAvailabilityState,
    ListingStatus,
)
from marketplace.listings.domain.values import ListingId, ListingValidationError


def _payload_uuid(payload: Mapping[str, object], key: str) -> UUID:
    raw = payload.get(key)
    if type(raw) is not str:
        raise rp.CorruptedRevalidationStateError(f"Missing UUID field {key}")
    try:
        parsed = UUID(raw)
    except ValueError:
        raise rp.CorruptedRevalidationStateError(f"Invalid UUID field {key}") from None
    if str(parsed) != raw:
        raise rp.CorruptedRevalidationStateError(f"Non-canonical UUID field {key}")
    return parsed


def validate_outbox_payload(
    snap: rp.ModerationRevalidationSnapshot,
) -> tuple[UUID, UUID, UUID, int]:
    payload = snap.outbox_payload
    if (
        snap.outbox_aggregate_type != "LISTING"
        or snap.outbox_routing_key != snap.outbox_event_type
        or not isinstance(payload, Mapping)
        or _payload_uuid(payload, "event_id") != snap.outbox_event_id
        or payload.get("event_type") != snap.outbox_event_type
        or _payload_uuid(payload, "listing_id") != snap.outbox_aggregate_id
    ):
        raise rp.CorruptedRevalidationStateError("Inconsistent outbox envelope")
    ver = payload.get("content_version")
    if type(ver) is not int or not 1 <= ver <= rp.MAX_INT32:
        raise rp.CorruptedRevalidationStateError("Invalid outbox content_version")
    return (
        _payload_uuid(payload, "owner_user_id"),
        _payload_uuid(payload, "decision_id"),
        _payload_uuid(payload, "submission_id"),
        ver,
    )


def _validate_decision_reason(
    snap: rp.ModerationRevalidationSnapshot, expected: str
) -> None:
    if expected == "REJECTED":
        if (
            not rp.is_valid_rejection_code(snap.decision_reason_code)
            or rp.validate_rejection_text(snap.decision_reason_text) is None
        ):
            raise rp.CorruptedRevalidationStateError(
                "Invalid persisted rejection reason"
            )
    elif snap.decision_reason_code is not None or snap.decision_reason_text is not None:
        raise rp.CorruptedRevalidationStateError("Unexpected approved decision reason")


def _validate_decision(
    snap: rp.ModerationRevalidationSnapshot,
    expected: str,
    dec_id: UUID,
    sub_id: UUID,
    ver: int,
) -> None:
    dec = (
        snap.decision_id,
        snap.decision_submission_id,
        snap.decision_listing_id,
        snap.decision_content_version,
        snap.decision_outcome,
    )
    if type(snap.decision_content_version) is not int or dec != (
        dec_id,
        sub_id,
        snap.outbox_aggregate_id,
        ver,
        expected,
    ):
        raise rp.CorruptedRevalidationStateError("Inconsistent moderation decision")
    _validate_decision_reason(snap, expected)


def validate_decision_and_submission(
    snap: rp.ModerationRevalidationSnapshot,
    expected: str,
    ids: tuple[UUID, UUID, UUID, int],
) -> str:
    owner_id, dec_id, sub_id, ver = ids
    _validate_decision(snap, expected, dec_id, sub_id, ver)
    sub = (
        snap.submission_id,
        snap.submission_listing_id,
        snap.submission_owner_user_id,
        snap.submission_content_version,
        snap.submission_status,
    )
    if type(snap.submission_content_version) is not int or sub != (
        sub_id,
        snap.outbox_aggregate_id,
        owner_id,
        ver,
        expected,
    ):
        raise rp.CorruptedRevalidationStateError("Inconsistent listing submission")
    title = rp.validate_listing_title(snap.submission_title)
    if title is None:
        raise rp.CorruptedRevalidationStateError("Missing or invalid submitted title")
    return title


def _valid_legal_pair(version: object, recorded_at: object) -> bool:
    if version is None and recorded_at is None:
        return True
    return (
        type(version) is str
        and bool(version.strip())
        and "\x00" not in version
        and isinstance(recorded_at, datetime)
        and recorded_at.tzinfo is not None
        and recorded_at.utcoffset() is not None
    )


def validate_recipient_integrity(
    snap: rp.ModerationRevalidationSnapshot, expected_user_id: UUID
) -> int:
    tg_id = snap.telegram_user_id
    if (
        snap.user_id != expected_user_id
        or type(tg_id) is not int
        or not 1 <= tg_id <= rp.MAX_INT64
        or not _valid_legal_pair(
            snap.current_terms_version, snap.current_terms_accepted_at
        )
        or not _valid_legal_pair(
            snap.current_privacy_version, snap.current_privacy_acknowledged_at
        )
    ):
        raise rp.CorruptedRevalidationStateError("Invalid persisted recipient record")
    return tg_id


def build_listing_state(
    snap: rp.ModerationRevalidationSnapshot, *, min_version: int
) -> tuple[ListingAvailabilityState, str]:
    lid, ver = snap.listing_id, snap.listing_content_version
    title = rp.validate_listing_title(snap.listing_title)
    active, restricted = snap.listing_is_active, snap.listing_is_restricted
    if (
        lid is None
        or title is None
        or type(ver) is not int
        or type(active) is not bool
        or type(restricted) is not bool
    ):
        raise rp.CorruptedRevalidationStateError("Invalid persisted listing fields")
    try:
        state = ListingAvailabilityState(
            ListingId(lid),
            ListingStatus(snap.listing_status),
            ver,
            snap.listing_approved_content_version,
            active,
            restricted,
        )
    except ValueError, ListingValidationError:
        raise rp.CorruptedRevalidationStateError("Invalid listing state") from None
    if state.content_version < min_version:
        raise rp.CorruptedRevalidationStateError("Listing version regressed")
    return state, title
