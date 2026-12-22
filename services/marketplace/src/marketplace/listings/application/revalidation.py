"""Authoritative Marketplace pre-attempt revalidation for listing moderation."""

from collections.abc import Callable
from uuid import UUID

from marketplace.listings.application import revalidation_ports as rp
from marketplace.listings.application import revalidation_validation as rv
from marketplace.listings.domain.eligibility import (
    ListingStatus,
    evaluate_public_eligibility,
)

_SUPPORTED = {
    rp.NotificationCategory.LISTING_MODERATION_APPROVED.value: "APPROVED",
    rp.NotificationCategory.LISTING_MODERATION_REJECTED.value: "REJECTED",
}


def _decision(
    req: rp.RevalidationRequest,
    *,
    deliverable: bool,
    reason_code: str | None = None,
    telegram_user_id: int | None = None,
    context: rp.ModerationRevalidationContext | None = None,
) -> rp.RevalidationDecision:
    return rp.RevalidationDecision(
        req.event_id,
        req.notification_category,
        req.recipient_user_id,
        req.target_entity_id,
        req.content_version,
        deliverable=deliverable,
        reason_code=reason_code,
        telegram_user_id=telegram_user_id,
        context=context,
    )


def _deny(req: rp.RevalidationRequest, code: str) -> rp.RevalidationDecision:
    return _decision(req, deliverable=False, reason_code=code)


def _check_recipient(
    req: rp.RevalidationRequest, snap: rp.ModerationRevalidationSnapshot
) -> int | rp.RevalidationDecision:
    if snap.user_id is None:
        return _deny(req, "RECIPIENT_NOT_FOUND")
    tg_id = rv.validate_recipient_integrity(snap, req.recipient_user_id)
    if snap.current_terms_version is None or snap.current_privacy_version is None:
        return _deny(req, "LEGAL_RECORDS_REQUIRED")
    return tg_id


def _evaluate_category(
    req: rp.RevalidationRequest,
    snap: rp.ModerationRevalidationSnapshot,
    submitted_title: str,
    tg_id: int,
) -> rp.RevalidationDecision:
    state, current_title = rv.build_listing_state(snap, min_version=req.content_version)
    if req.notification_category is rp.NotificationCategory.LISTING_MODERATION_APPROVED:
        if (
            state.status is not ListingStatus.APPROVED
            or state.approved_content_version != req.content_version
            or state.content_version != req.content_version
        ):
            return _deny(req, "SUPERSEDED_BY_LISTING_CHANGE")
        ctx = rp.ModerationRevalidationContext(
            listing_title=current_title,
            is_public_eligible=evaluate_public_eligibility(state).is_eligible,
        )
    else:
        ctx = rp.ModerationRevalidationContext(
            listing_title=submitted_title,
            rejection_reason_code=snap.decision_reason_code,
            rejection_reason_text=snap.decision_reason_text,
        )
    return _decision(req, deliverable=True, telegram_user_id=tg_id, context=ctx)


def _resolve_event_title(
    request: rp.RevalidationRequest,
    snap: rp.ModerationRevalidationSnapshot,
) -> str | rp.RevalidationDecision:
    if snap.outbox_event_id != request.event_id:
        raise rp.CorruptedRevalidationStateError("Snapshot event_id mismatch")
    expected = _SUPPORTED.get(snap.outbox_event_type)
    if expected is None:
        return _deny(request, "REQUEST_EVENT_MISMATCH")
    ids = rv.validate_outbox_payload(snap)
    title = rv.validate_decision_and_submission(snap, expected, ids)
    if (snap.outbox_event_type, snap.outbox_aggregate_id, ids[0], ids[3]) != (
        request.notification_category.value,
        request.target_entity_id,
        request.recipient_user_id,
        request.content_version,
    ):
        return _deny(request, "REQUEST_EVENT_MISMATCH")
    return title


class ModerationNotificationRevalidationService:
    def __init__(
        self, uow_factory: Callable[[], rp.NotificationRevalidationUnitOfWork]
    ) -> None:
        if not callable(uow_factory):
            raise TypeError("uow_factory must be callable")
        self._uow_factory = uow_factory

    async def revalidate(
        self, request: rp.RevalidationRequest
    ) -> rp.RevalidationDecision:
        if not isinstance(request, rp.RevalidationRequest):
            raise rp.RevalidationValidationError("Expected RevalidationRequest")
        async with self._uow_factory() as uow:
            snap = await uow.revalidation.get_moderation_snapshot(request.event_id)
        if snap is None:
            return _deny(request, "EVENT_NOT_FOUND")
        title = _resolve_event_title(request, snap)
        if isinstance(title, rp.RevalidationDecision):
            return title
        if snap.listing_id is None:
            return _deny(request, "LISTING_DELETED")
        if (
            type(snap.listing_id) is not UUID
            or snap.listing_id != snap.outbox_aggregate_id
        ):
            raise rp.CorruptedRevalidationStateError("Live listing identity mismatch")
        if type(snap.listing_owner_user_id) is not UUID:
            raise rp.CorruptedRevalidationStateError("Missing persisted listing owner")
        if snap.listing_owner_user_id != request.recipient_user_id:
            return _deny(request, "RECIPIENT_MISMATCH")
        recipient = _check_recipient(request, snap)
        if isinstance(recipient, rp.RevalidationDecision):
            return recipient
        return _evaluate_category(request, snap, title, recipient)
