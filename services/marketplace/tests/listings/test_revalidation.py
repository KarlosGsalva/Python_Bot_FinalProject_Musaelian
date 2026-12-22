"""Core unit tests for Marketplace moderation notification revalidation."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta, tzinfo
from types import MappingProxyType, TracebackType
from typing import Any, Self, cast
from uuid import UUID, uuid4

import pytest

from marketplace.listings.application.revalidation import (
    ModerationNotificationRevalidationService,
)
from marketplace.listings.application.revalidation_ports import (
    CorruptedRevalidationStateError,
    ModerationRevalidationContext,
    ModerationRevalidationSnapshot,
    NotificationCategory,
    RevalidationDecision,
    RevalidationRequest,
    RevalidationStorageUnavailableError,
    RevalidationValidationError,
)

_NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
_NAIVE = datetime(2026, 12, 22, 12, 0, 0)


class _NullOffsetTz(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, dt: datetime | None) -> str | None:
        return "NULL"


_NULL_OFFSET_DT = datetime(2026, 12, 22, 12, 0, 0, tzinfo=_NullOffsetTz())


class _FakeUoW:
    def __init__(
        self,
        snapshots: dict[UUID, ModerationRevalidationSnapshot],
        *,
        error: Exception | None = None,
    ) -> None:
        self._snapshots = snapshots
        self._error = error

    @property
    def revalidation(self) -> Self:
        return self

    async def __aenter__(self) -> Self:
        if self._error is not None:
            raise self._error
        return self

    async def __aexit__(
        self,
        _et: type[BaseException] | None,
        _e: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        return None

    async def get_moderation_snapshot(
        self, event_id: UUID
    ) -> ModerationRevalidationSnapshot | None:
        return self._snapshots.get(event_id)


def _approved_fixture() -> tuple[RevalidationRequest, ModerationRevalidationSnapshot]:
    event_id, listing_id, owner_id, decision_id, sub_id = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    req = RevalidationRequest(
        event_id=event_id,
        notification_category=NotificationCategory.LISTING_MODERATION_APPROVED,
        recipient_user_id=owner_id,
        target_entity_id=listing_id,
        content_version=2,
    )
    snap = ModerationRevalidationSnapshot(
        outbox_event_id=event_id,
        outbox_event_type="listing.moderation.approved.v1",
        outbox_aggregate_type="LISTING",
        outbox_aggregate_id=listing_id,
        outbox_routing_key="listing.moderation.approved.v1",
        outbox_payload={
            "event_id": str(event_id),
            "event_type": "listing.moderation.approved.v1",
            "listing_id": str(listing_id),
            "owner_user_id": str(owner_id),
            "content_version": 2,
            "decision_id": str(decision_id),
            "submission_id": str(sub_id),
            "is_public_eligible": True,
        },
        decision_id=decision_id,
        decision_submission_id=sub_id,
        decision_listing_id=listing_id,
        decision_content_version=2,
        decision_outcome="APPROVED",
        decision_reason_code=None,
        decision_reason_text=None,
        submission_id=sub_id,
        submission_listing_id=listing_id,
        submission_owner_user_id=owner_id,
        submission_content_version=2,
        submission_status="APPROVED",
        submission_title="Submitted Drill",
        listing_id=listing_id,
        listing_owner_user_id=owner_id,
        listing_title="Current Drill",
        listing_status="APPROVED",
        listing_content_version=2,
        listing_approved_content_version=2,
        listing_is_active=True,
        listing_is_restricted=False,
        user_id=owner_id,
        telegram_user_id=777001,
        current_terms_version="terms-v1",
        current_terms_accepted_at=_NOW,
        current_privacy_version="privacy-v1",
        current_privacy_acknowledged_at=_NOW,
    )
    return req, snap


def _rejected_fixture() -> tuple[RevalidationRequest, ModerationRevalidationSnapshot]:
    req, snap = _approved_fixture()
    req = replace(
        req, notification_category=NotificationCategory.LISTING_MODERATION_REJECTED
    )
    payload = dict(snap.outbox_payload)
    payload["event_type"] = "listing.moderation.rejected.v1"
    payload.pop("is_public_eligible", None)
    payload["reason_code"] = "INCOMPLETE_OR_UNCLEAR"
    payload["reason_text"] = "Уточните комплектацию товара"
    snap = replace(
        snap,
        outbox_event_type="listing.moderation.rejected.v1",
        outbox_routing_key="listing.moderation.rejected.v1",
        outbox_payload=payload,
        decision_outcome="REJECTED",
        decision_reason_code="INCOMPLETE_OR_UNCLEAR",
        decision_reason_text="Уточните комплектацию товара",
        submission_status="REJECTED",
        listing_status="REJECTED",
        listing_approved_content_version=None,
        listing_is_active=False,
    )
    return req, snap


def _run(
    req: RevalidationRequest,
    snap: ModerationRevalidationSnapshot | None,
    *,
    lookup_id: UUID | None = None,
) -> RevalidationDecision:
    key = lookup_id if lookup_id is not None else req.event_id
    snapshots = {key: snap} if snap is not None else {}
    svc = ModerationNotificationRevalidationService(lambda: _FakeUoW(snapshots))
    return asyncio.run(svc.revalidate(req))


def test_request_context_and_decision_validation_guards() -> None:
    eid, uid, lid = uuid4(), uuid4(), uuid4()
    approved_ctx = ModerationRevalidationContext(
        listing_title="Drill", is_public_eligible=True
    )
    rejected_ctx = ModerationRevalidationContext(
        listing_title="Drill",
        rejection_reason_code="INCOMPLETE_OR_UNCLEAR",
        rejection_reason_text="Уточните комплектацию",
    )
    assert "Drill" not in repr(rejected_ctx)
    assert "Уточните" not in repr(rejected_ctx)

    for bad_ver in (0, -1, True, 2**31):
        with pytest.raises(RevalidationValidationError):
            RevalidationRequest(
                eid,
                NotificationCategory.LISTING_MODERATION_APPROVED,
                uid,
                lid,
                bad_ver,
            )
    with pytest.raises(RevalidationValidationError):
        RevalidationRequest(
            cast(Any, str(eid)),
            NotificationCategory.LISTING_MODERATION_APPROVED,
            uid,
            lid,
            1,
        )
    with pytest.raises(RevalidationValidationError):
        RevalidationRequest(
            eid, cast(Any, "listing.moderation.approved.v1"), uid, lid, 1
        )

    for bad_ctx_kwargs in (
        {"listing_title": "   ", "is_public_eligible": True},
        {"listing_title": "Ok", "is_public_eligible": True},
        {"listing_title": "A" * 121, "is_public_eligible": True},
        {"listing_title": "Drill\nLine2", "is_public_eligible": True},
        {"listing_title": "Drill\x00", "is_public_eligible": True},
        {
            "listing_title": "Drill",
            "is_public_eligible": True,
            "rejection_reason_code": "OTHER",
        },
        {
            "listing_title": "Drill",
            "is_public_eligible": cast(Any, 1),
        },
        {
            "listing_title": "Drill",
            "rejection_reason_code": "BOGUS",
            "rejection_reason_text": "Valid reason",
        },
        {
            "listing_title": "Drill",
            "rejection_reason_code": "OTHER",
            "rejection_reason_text": "x",
        },
        {
            "listing_title": "Drill",
            "rejection_reason_code": "OTHER",
            "rejection_reason_text": "Line 1\nLine 2",
        },
        {
            "listing_title": "Drill",
            "rejection_reason_code": "OTHER",
            "rejection_reason_text": "R" * 501,
        },
        {
            "listing_title": "Drill",
            "rejection_reason_code": "OTHER",
            "rejection_reason_text": "   ",
        },
        {
            "listing_title": "Drill",
            "rejection_reason_code": "OTHER",
            "rejection_reason_text": "Text\x00",
        },
    ):
        with pytest.raises(RevalidationValidationError):
            ModerationRevalidationContext(**cast(dict[str, Any], bad_ctx_kwargs))

    bad_decisions: list[dict[str, Any]] = [
        {"content_version": 0, "deliverable": False, "reason_code": "DENIED"},
        {"deliverable": 1, "reason_code": "DENIED"},
        {
            "deliverable": True,
            "reason_code": "UNEXPECTED",
            "telegram_user_id": 123,
            "context": approved_ctx,
        },
        {"deliverable": True, "telegram_user_id": 0, "context": approved_ctx},
        {"deliverable": True, "telegram_user_id": True, "context": approved_ctx},
        {"deliverable": True, "telegram_user_id": 2**63, "context": approved_ctx},
        {"deliverable": True, "telegram_user_id": 123, "context": rejected_ctx},
        {
            "notification_category": NotificationCategory.LISTING_MODERATION_REJECTED,
            "deliverable": True,
            "telegram_user_id": 123,
            "context": approved_ctx,
        },
        {"deliverable": False, "reason_code": "BAD CODE"},
        {"deliverable": False, "reason_code": "DENIED", "telegram_user_id": 123},
        {"deliverable": False, "reason_code": "DENIED", "context": approved_ctx},
    ]
    for overrides in bad_decisions:
        params: dict[str, Any] = {
            "event_id": eid,
            "notification_category": NotificationCategory.LISTING_MODERATION_APPROVED,
            "recipient_user_id": uid,
            "target_entity_id": lid,
            "content_version": 1,
        }
        params.update(overrides)
        with pytest.raises(RevalidationValidationError):
            RevalidationDecision(**params)


def test_service_guards_and_storage_outage_propagation() -> None:
    with pytest.raises(TypeError):
        ModerationNotificationRevalidationService(cast(Any, "not-callable"))

    req, _ = _approved_fixture()
    svc = ModerationNotificationRevalidationService(lambda: _FakeUoW({}))
    with pytest.raises(RevalidationValidationError):
        asyncio.run(svc.revalidate(cast(Any, "bad-request")))

    outage = ModerationNotificationRevalidationService(
        lambda: _FakeUoW({}, error=RevalidationStorageUnavailableError("db down"))
    )
    with pytest.raises(RevalidationStorageUnavailableError):
        asyncio.run(outage.revalidate(req))


def test_approved_returns_live_public_eligibility_and_accepts_mapping_payload() -> None:
    req, snap = _approved_fixture()
    readonly_payload = MappingProxyType(dict(snap.outbox_payload))
    res_active = _run(req, replace(snap, outbox_payload=readonly_payload))
    assert res_active.deliverable is True
    assert res_active.telegram_user_id == 777001
    assert res_active.context == ModerationRevalidationContext(
        listing_title="Current Drill", is_public_eligible=True
    )
    assert "777001" not in repr(res_active)
    assert "Current Drill" not in repr(res_active)

    res_inactive = _run(req, replace(snap, listing_is_active=False))
    assert res_inactive.deliverable is True
    assert res_inactive.context is not None
    assert res_inactive.context.is_public_eligible is False

    res_restricted = _run(req, replace(snap, listing_is_restricted=True))
    assert res_restricted.deliverable is True
    assert res_restricted.context is not None
    assert res_restricted.context.is_public_eligible is False


def test_approved_superseded_on_change_and_hard_delete_suppresses_both() -> None:
    req_a, snap_a = _approved_fixture()
    for changed in (
        replace(
            snap_a,
            listing_status="DRAFT",
            listing_content_version=3,
            listing_approved_content_version=None,
            listing_is_active=False,
        ),
        replace(
            snap_a,
            listing_status="PENDING_MODERATION",
            listing_content_version=2,
            listing_approved_content_version=None,
            listing_is_active=False,
        ),
        replace(
            snap_a,
            listing_status="APPROVED",
            listing_content_version=2,
            listing_approved_content_version=1,
        ),
        replace(
            snap_a,
            listing_status="APPROVED",
            listing_content_version=3,
            listing_approved_content_version=3,
        ),
    ):
        res = _run(req_a, changed)
        assert res.deliverable is False
        assert res.reason_code == "SUPERSEDED_BY_LISTING_CHANGE"
        assert res.telegram_user_id is None and res.context is None

    req_r, snap_r = _rejected_fixture()
    for req, snap in ((req_a, snap_a), (req_r, snap_r)):
        deleted = replace(
            snap,
            listing_id=None,
            listing_owner_user_id=None,
            listing_title=None,
            listing_status=None,
            listing_content_version=None,
            listing_approved_content_version=None,
            listing_is_active=None,
            listing_is_restricted=None,
        )
        res = _run(req, deleted)
        assert res.deliverable is False
        assert res.reason_code == "LISTING_DELETED"
        assert res.telegram_user_id is None


def test_rejected_preserved_across_edits_resubmission_and_subsequent_approval() -> None:
    req_r, snap_r = _rejected_fixture()
    edited_and_approved = replace(
        snap_r,
        listing_title="Brand New Title After Edit",
        listing_status="APPROVED",
        listing_content_version=5,
        listing_approved_content_version=5,
        listing_is_active=True,
    )
    res = _run(req_r, edited_and_approved)
    assert res.deliverable is True
    assert res.telegram_user_id == 777001
    assert res.context == ModerationRevalidationContext(
        listing_title="Submitted Drill",
        rejection_reason_code="INCOMPLETE_OR_UNCLEAR",
        rejection_reason_text="Уточните комплектацию товара",
    )

    for status, ver, approved_ver, active in (
        ("DRAFT", 3, None, False),
        ("PENDING_MODERATION", 2, None, False),
        ("REJECTED", 2, None, False),
        ("APPROVED", 2, 2, True),
    ):
        later = replace(
            snap_r,
            listing_title="Later Title",
            listing_status=status,
            listing_content_version=ver,
            listing_approved_content_version=approved_ver,
            listing_is_active=active,
        )
        res_later = _run(req_r, later)
        assert res_later.deliverable is True
        assert res_later.context == res.context


def test_denies_missing_event_request_mismatch_owner_mismatch_and_legal_records() -> (
    None
):
    req, snap = _approved_fixture()
    assert _run(req, None).reason_code == "EVENT_NOT_FOUND"

    for bad_req in (
        replace(req, content_version=99),
        replace(req, recipient_user_id=uuid4()),
        replace(req, target_entity_id=uuid4()),
        replace(
            req, notification_category=NotificationCategory.LISTING_MODERATION_REJECTED
        ),
    ):
        res = _run(bad_req, snap, lookup_id=req.event_id)
        assert res.deliverable is False
        assert res.reason_code == "REQUEST_EVENT_MISMATCH"
        assert res.telegram_user_id is None

    avail_snap = replace(
        snap,
        outbox_event_type="listing.availability.changed.v1",
        outbox_routing_key="listing.availability.changed.v1",
    )
    assert _run(req, avail_snap).reason_code == "REQUEST_EVENT_MISMATCH"

    assert (
        _run(req, replace(snap, listing_owner_user_id=uuid4())).reason_code
        == "RECIPIENT_MISMATCH"
    )
    assert (
        _run(req, replace(snap, user_id=None, telegram_user_id=None)).reason_code
        == "RECIPIENT_NOT_FOUND"
    )

    # Scoped Option B (OQ-027): missing or withdrawn required legal records suppress;
    # older recorded Terms/Privacy versions remain deliverable.
    assert (
        _run(
            req,
            replace(snap, current_terms_version=None, current_terms_accepted_at=None),
        ).reason_code
        == "LEGAL_RECORDS_REQUIRED"
    )
    assert (
        _run(
            req,
            replace(
                snap, current_privacy_version=None, current_privacy_acknowledged_at=None
            ),
        ).reason_code
        == "LEGAL_RECORDS_REQUIRED"
    )
    older_versions = replace(
        snap,
        current_terms_version="terms-v0",
        current_privacy_version="privacy-v0",
    )
    assert _run(req, older_versions).deliverable is True


def test_corrupted_persisted_state_raises_instead_of_permanent_suppression() -> None:
    req, snap = _approved_fixture()
    base_payload = dict(snap.outbox_payload)

    def _with_payload(**updates: object) -> ModerationRevalidationSnapshot:
        payload = dict(base_payload)
        payload.update(updates)
        return replace(snap, outbox_payload=payload)

    corrupted_cases = [
        replace(snap, outbox_event_id=uuid4()),
        replace(snap, outbox_aggregate_type="USER"),
        replace(snap, outbox_routing_key="wrong.key"),
        replace(snap, outbox_payload=cast(Any, ["not", "a", "mapping"])),
        _with_payload(event_id=123),
        _with_payload(event_id="not-a-uuid"),
        _with_payload(event_id=str(req.event_id).upper()),
        _with_payload(event_id=str(uuid4())),
        _with_payload(event_type="listing.moderation.rejected.v1"),
        _with_payload(listing_id=str(uuid4())),
        _with_payload(content_version=0),
        _with_payload(content_version=True),
        _with_payload(content_version=2**31),
        _with_payload(content_version="2"),
        replace(snap, decision_id=None),
        replace(snap, decision_content_version=cast(Any, True)),
        replace(snap, decision_outcome="REJECTED"),
        replace(snap, decision_reason_code="UNEXPECTED"),
        replace(snap, decision_reason_text="Unexpected note"),
        replace(snap, submission_id=None),
        replace(snap, submission_content_version=cast(Any, True)),
        replace(snap, submission_status="PENDING"),
        replace(snap, submission_owner_user_id=uuid4()),
        replace(snap, submission_title=None),
        replace(snap, submission_title="   "),
        replace(snap, submission_title="Bad\x00Title"),
        replace(snap, listing_owner_user_id=None),
        replace(snap, user_id=uuid4()),
        replace(snap, telegram_user_id=0),
        replace(snap, telegram_user_id=cast(Any, True)),
        replace(snap, telegram_user_id=2**63),
        replace(snap, current_terms_version="terms-v1", current_terms_accepted_at=None),
        replace(snap, current_terms_version="   ", current_terms_accepted_at=_NOW),
        replace(
            snap, current_terms_version="terms-v1", current_terms_accepted_at=_NAIVE
        ),
        replace(
            snap,
            current_privacy_version=None,
            current_privacy_acknowledged_at=_NOW,
        ),
        replace(
            snap,
            current_privacy_version="privacy-v1",
            current_privacy_acknowledged_at=_NAIVE,
        ),
        replace(snap, listing_title=None),
        replace(snap, listing_title="   "),
        replace(snap, listing_content_version=0),
        replace(snap, listing_content_version=cast(Any, True)),
        replace(snap, listing_approved_content_version=99),
        replace(snap, listing_is_active=cast(Any, None)),
        replace(snap, listing_is_restricted=cast(Any, 0)),
        replace(snap, listing_status="UNKNOWN_STATUS"),
    ]
    for bad in corrupted_cases:
        with pytest.raises(CorruptedRevalidationStateError):
            _run(req, bad)

    req_r, snap_r = _rejected_fixture()
    for bad_rejected in (
        replace(snap_r, decision_reason_code=None),
        replace(snap_r, decision_reason_code="INVALID CODE"),
        replace(snap_r, decision_reason_code="BOGUS"),
        replace(snap_r, decision_reason_text="   "),
        replace(snap_r, decision_reason_text="x"),
        replace(snap_r, decision_reason_text="Line 1\nLine 2"),
        replace(snap_r, decision_reason_text="R" * 501),
        replace(snap_r, decision_reason_text="Bad\x00Reason"),
    ):
        with pytest.raises(CorruptedRevalidationStateError):
            _run(req_r, bad_rejected)


def test_f7_live_listing_id_mismatch_raises_corrupted_for_both_categories() -> None:
    req_a, snap_a = _approved_fixture()
    req_r, snap_r = _rejected_fixture()
    for req, snap in ((req_a, snap_a), (req_r, snap_r)):
        mismatched = replace(snap, listing_id=uuid4(), listing_title="Other Listing")
        with pytest.raises(CorruptedRevalidationStateError):
            _run(req, mismatched)


def test_f8_version_regression_below_decision_raises_corrupted_for_both() -> None:
    req_a, snap_a = _approved_fixture()
    req_r, snap_r = _rejected_fixture()
    for req, snap in ((req_a, snap_a), (req_r, snap_r)):
        regressed = replace(
            snap,
            listing_content_version=1,
            listing_approved_content_version=None,
        )
        with pytest.raises(CorruptedRevalidationStateError):
            _run(req, regressed)


def test_f9_domain_title_and_reason_validation_on_persisted_snapshots() -> None:
    req_a, snap_a = _approved_fixture()
    for bad_title in ("Ok", "A" * 121, "Line 1\nLine 2", "Tab\tTitle"):
        with pytest.raises(CorruptedRevalidationStateError):
            _run(req_a, replace(snap_a, submission_title=bad_title))
        with pytest.raises(CorruptedRevalidationStateError):
            _run(req_a, replace(snap_a, listing_title=bad_title))


def test_f10_snapshot_repr_redacts_all_sensitive_fields() -> None:
    _, snap_r = _rejected_fixture()
    rendered = repr(snap_r)
    for secret in (
        str(snap_r.outbox_event_id),
        "777001",
        "Submitted Drill",
        "Current Drill",
        "Уточните комплектацию товара",
        "INCOMPLETE_OR_UNCLEAR",
    ):
        assert secret not in rendered


def test_f11_null_utcoffset_legal_timestamps_raise_corrupted() -> None:
    req, snap = _approved_fixture()
    with pytest.raises(CorruptedRevalidationStateError):
        _run(req, replace(snap, current_terms_accepted_at=_NULL_OFFSET_DT))
    with pytest.raises(CorruptedRevalidationStateError):
        _run(req, replace(snap, current_privacy_acknowledged_at=_NULL_OFFSET_DT))


def test_f12_context_and_service_store_normalized_trimmed_title_and_reason() -> None:
    max_title = "T" * 120
    max_reason = "R" * 500

    approved_ctx = ModerationRevalidationContext(
        listing_title=f"  {max_title}  ", is_public_eligible=True
    )
    assert approved_ctx.listing_title == max_title
    assert len(approved_ctx.listing_title) == 120

    rejected_ctx = ModerationRevalidationContext(
        listing_title="  Drill  ",
        rejection_reason_code="OTHER",
        rejection_reason_text=f" {max_reason} ",
    )
    assert rejected_ctx.listing_title == "Drill"
    assert rejected_ctx.rejection_reason_text == max_reason
    assert len(rejected_ctx.rejection_reason_text) == 500

    req_a, snap_a = _approved_fixture()
    res_a = _run(req_a, replace(snap_a, listing_title=f"  {max_title}  "))
    assert res_a.deliverable is True
    assert res_a.context is not None
    assert res_a.context.listing_title == max_title

    req_r, snap_r = _rejected_fixture()
    res_r = _run(
        req_r,
        replace(
            snap_r,
            submission_title="  Submitted Drill  ",
            decision_reason_text="  Owner message  ",
        ),
    )
    assert res_r.deliverable is True
    assert res_r.context == ModerationRevalidationContext(
        listing_title="Submitted Drill",
        rejection_reason_code="INCOMPLETE_OR_UNCLEAR",
        rejection_reason_text="Owner message",
    )
    assert res_r.context.rejection_reason_text == "Owner message"
