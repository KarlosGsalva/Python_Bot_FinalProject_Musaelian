"""Authenticated listing moderation interactions through a fake Gateway port."""

import asyncio
from copy import copy
from dataclasses import FrozenInstanceError, dataclass, fields, replace
from datetime import UTC, datetime, timedelta, timezone
from typing import cast
from uuid import UUID

import pytest

from telegram_gateway.identity.contract import (
    GatewayContractError,
    GatewayTelegramActor,
)
from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.listings import moderation_contract as dto
from telegram_gateway.listings.application.moderation import (
    ListingModerationInteractionService,
)
from telegram_gateway.listings.domain import moderation_navigation as nav
from telegram_gateway.listings.draft_contract import GatewayDraftLocation
from telegram_gateway.listings.draft_values import (
    GatewayContactPreferences,
    GatewayCurrency,
    GatewayListingCategory,
    GatewayPrice,
    GatewayRentalPeriodUnit,
)

ACTOR = GatewayTelegramActor(42)
SUBMISSION = UUID(int=1)
LISTING = UUID(int=2)
OWNER = UUID(int=3)
MODERATOR = UUID(int=4)
NOW = datetime(2026, 12, 15, tzinfo=UTC)
CID = "request-42"
SECRET = "private-note-421"
REASON = "Уточните описание предмета"
CONTENT = dto.GatewaySubmittedContent(
    "Дрель",
    "Дрель со свёрлами",
    "Самовывоз",
    GatewayListingCategory.TOOLS,
    GatewayPrice("12.30", GatewayCurrency.RUB, GatewayRentalPeriodUnit.DAY),
    GatewayDraftLocation(UUID(int=5), True),
    GatewayContactPreferences(),
    ("photo",),
)
ENTRY = dto.GatewayModerationQueueEntry(
    dto.GatewayModerationSubmission(
        SUBMISSION,
        LISTING,
        OWNER,
        1,
        dto.GatewayModerationSubmissionStatus.PENDING,
        False,
        NOW,
        CONTENT,
    ),
    False,
)


class FakeModerationPort:
    def __init__(self) -> None:
        self.queue: object = (ENTRY,)
        self.error: ErrorCode | None = None
        self.result: object = None
        self.calls: list[tuple[str, GatewayTelegramActor, str | None, object]] = []

    async def list_queue(
        self, actor: GatewayTelegramActor, *, correlation_id: str | None = None
    ) -> tuple[dto.GatewayModerationQueueEntry, ...]:
        self.calls.append(("queue", actor, correlation_id, None))
        self._raise_error()
        return cast("tuple[dto.GatewayModerationQueueEntry, ...]", self.queue)

    async def approve_submission(
        self,
        actor: GatewayTelegramActor,
        request: dto.GatewayApproveSubmissionRequest,
        *,
        correlation_id: str | None = None,
    ) -> dto.GatewayModerationDecisionResult:
        self.calls.append(("approve", actor, correlation_id, request))
        self._raise_error()
        if self.result is not None:
            return cast("dto.GatewayModerationDecisionResult", self.result)
        return decision_result(dto.GatewayModerationOutcome.APPROVED)

    async def reject_submission(
        self,
        actor: GatewayTelegramActor,
        request: dto.GatewayRejectSubmissionRequest,
        *,
        correlation_id: str | None = None,
    ) -> dto.GatewayModerationDecisionResult:
        self.calls.append(("reject", actor, correlation_id, request))
        self._raise_error()
        if self.result is not None:
            return cast("dto.GatewayModerationDecisionResult", self.result)
        return decision_result(
            dto.GatewayModerationOutcome.REJECTED, request.reason_code
        )

    def _raise_error(self) -> None:
        if self.error is not None:
            error = GatewayContractError(self.error, correlation_id=SECRET)
            error.args = (SECRET,)
            raise error


def decision_result(
    outcome: dto.GatewayModerationOutcome,
    reason: dto.GatewayRejectionReasonCode = dto.GatewayRejectionReasonCode.OTHER,
) -> dto.GatewayModerationDecisionResult:
    approved = outcome is dto.GatewayModerationOutcome.APPROVED
    return dto.GatewayModerationDecisionResult(
        dto.GatewayModerationListingState(
            LISTING,
            OWNER,
            dto.GatewayListingStatus(outcome.value),
            1,
            1 if approved else None,
            approved,
            False,
            approved,
            None,
            NOW,
        ),
        replace(
            ENTRY.submission,
            status=dto.GatewayModerationSubmissionStatus(outcome.value),
        ),
        dto.GatewayModerationDecision(
            UUID(int=6),
            SUBMISSION,
            LISTING,
            1,
            MODERATOR,
            outcome,
            None if approved else reason,
            None if approved else REASON,
            NOW,
        ),
    )


def test_queue_preserves_port_order_and_correlation() -> None:
    fake = FakeModerationPort()
    second = replace(
        ENTRY, submission=replace(ENTRY.submission, submission_id=UUID(int=7))
    )
    fake.queue = (second, ENTRY)
    service = ListingModerationInteractionService(fake)

    view = asyncio.run(service.open_queue(ACTOR, correlation_id=CID))

    assert view.screen is nav.ModerationScreen.QUEUE
    assert view.entries == (second, ENTRY)
    assert fake.calls == [("queue", ACTOR, CID, None)]


def test_rejection_confirmation_keeps_internal_note_private() -> None:
    fake = FakeModerationPort()
    service = ListingModerationInteractionService(fake)
    view = service.prepare_rejection(
        submission_id=str(SUBMISSION),
        reason_code=dto.GatewayRejectionReasonCode.OTHER,
        reason_text=f" {REASON} ",
        internal_note=f" {SECRET}\r\nСведения\tдля модератора ",
    )

    assert view.screen is nav.ModerationScreen.CONFIRM_REJECTION
    assert view.pending_rejection is not None
    assert view.pending_rejection.internal_note == f"{SECRET}\nСведения\tдля модератора"
    assert view.pending_rejection.reason_text == REASON
    assert REASON in view.message
    assert SECRET not in view.message
    assert SECRET not in repr(view)
    assert not fake.calls


APPROVED = dto.GatewayModerationOutcome.APPROVED
REJECTED = dto.GatewayModerationOutcome.REJECTED
OTHER = dto.GatewayRejectionReasonCode.OTHER
APPROVAL = dto.GatewayApproveSubmissionRequest(SUBMISSION, SECRET)
REJECTION = dto.GatewayRejectSubmissionRequest(SUBMISSION, OTHER, REASON, SECRET)
REFRESH = (nav.ModerationAction.REFRESH_QUEUE, nav.ModerationAction.BACK_TO_MAIN_MENU)
RETURN = (nav.ModerationAction.BACK_TO_QUEUE, nav.ModerationAction.BACK_TO_MAIN_MENU)
RETRY = (nav.ModerationAction.RETRY, nav.ModerationAction.BACK_TO_MAIN_MENU)


@pytest.mark.parametrize("restricted", [False, True])
def test_open_submission_uses_fresh_queue(restricted: bool) -> None:
    fake = FakeModerationPort()
    service = ListingModerationInteractionService(fake)
    assert asyncio.run(service.open_queue(ACTOR)).entries == (ENTRY,)
    entry = replace(ENTRY, listing_is_restricted=restricted)
    earlier = replace(
        ENTRY, submission=replace(ENTRY.submission, submission_id=UUID(int=7))
    )
    fake.queue = (earlier, entry)

    view = asyncio.run(
        service.open_submission(ACTOR, SUBMISSION.hex, correlation_id=CID)
    )

    assert view.screen is nav.ModerationScreen.SUBMISSION_DETAIL
    assert view.entry is entry
    assert view.selected_submission_id == SUBMISSION
    assert "недоступна публично" in view.message
    assert ("даже после одобрения" in view.message) is restricted
    assert "Инструменты" in view.message and "Рубли" in view.message
    assert "день" in view.message and "только через бота" in view.message
    assert view.options == (
        nav.ModerationAction.APPROVE,
        nav.ModerationAction.REJECT,
        *RETURN,
    )
    assert fake.calls == [("queue", ACTOR, None, None), ("queue", ACTOR, CID, None)]


def test_empty_queue_and_missing_submission() -> None:
    fake = FakeModerationPort()
    fake.queue = ()
    service = ListingModerationInteractionService(fake)

    empty = asyncio.run(service.open_queue(ACTOR, correlation_id=CID))
    stale = asyncio.run(service.open_submission(ACTOR, SUBMISSION, correlation_id=CID))

    assert empty.screen is nav.ModerationScreen.QUEUE
    assert "пуста" in empty.message
    assert empty.entries == ()
    assert stale.error_code is ErrorCode.NOT_FOUND
    assert empty.options == stale.options == REFRESH
    assert fake.calls == [("queue", ACTOR, CID, None)] * 2


@pytest.mark.parametrize("queue", [[ENTRY], (ENTRY, object())])
def test_bad_queue_invalidates_even_a_matching_entry(queue: object) -> None:
    fake = FakeModerationPort()
    fake.queue = queue
    service = ListingModerationInteractionService(fake)
    for view in (
        asyncio.run(service.open_queue(ACTOR)),
        asyncio.run(service.open_submission(ACTOR, SUBMISSION)),
    ):
        assert view.screen is nav.ModerationScreen.ERROR
        assert view.error_code is ErrorCode.INVALID_RESPONSE
        assert view.options == RETRY
        assert not view.entries and view.entry is None


@pytest.mark.parametrize(
    "active,restricted,eligible,expected",
    [
        (True, False, True, "доступно для публичного показа"),
        (True, True, False, "действующего ограничения"),
        (False, False, False, "до выполнения условий публикации"),
    ],
)
@pytest.mark.parametrize("note", [None, f" {SECRET}\rСведения\tтолько для проверки "])
def test_approval_displays_authoritative_public_eligibility(
    active: bool,
    restricted: bool,
    eligible: bool,
    expected: str,
    note: str | None,
) -> None:
    fake = FakeModerationPort()
    result = decision_result(APPROVED)
    result = replace(
        result,
        listing=replace(
            result.listing,
            is_active=active,
            is_restricted=restricted,
            is_public_eligible=eligible,
        ),
    )
    fake.result = result
    service = ListingModerationInteractionService(fake)

    confirm = service.prepare_approval(
        submission_id=str(SUBMISSION), internal_note=note
    )
    request = confirm.pending_approval
    assert confirm.screen is nav.ModerationScreen.CONFIRM_APPROVAL
    assert request is not None and request.submission_id == SUBMISSION
    assert request.internal_note == (
        f"{SECRET}\nСведения\tтолько для проверки" if note else None
    )
    assert "одобрение" in confirm.message
    assert confirm.options == (
        nav.ModerationAction.CONFIRM_DECISION,
        nav.ModerationAction.CANCEL,
    )
    assert not fake.calls

    view = asyncio.run(service.approve_submission(ACTOR, request, correlation_id=CID))
    assert view.screen is nav.ModerationScreen.DECISION_RESULT
    assert view.options == RETURN and view.decision_result is result
    assert "Одобрение записано" in view.message and expected in view.message
    assert fake.calls == [("approve", ACTOR, CID, request)]
    for value in (
        repr(request),
        repr(confirm),
        repr(view),
        confirm.message,
        view.message,
    ):
        assert SECRET not in value


@pytest.mark.parametrize("code", list(dto.GatewayRejectionReasonCode))
@pytest.mark.parametrize("note", [None, SECRET])
def test_rejection_uses_structured_reason(
    code: dto.GatewayRejectionReasonCode, note: str | None
) -> None:
    fake = FakeModerationPort()
    service = ListingModerationInteractionService(fake)

    confirm = service.prepare_rejection(
        submission_id=SUBMISSION,
        reason_code=code,
        reason_text=f" {REASON} ",
        internal_note=note,
    )
    request = confirm.pending_rejection
    assert request == dto.GatewayRejectSubmissionRequest(SUBMISSION, code, REASON, note)
    assert request is not None
    assert confirm.screen is nav.ModerationScreen.CONFIRM_REJECTION
    assert (
        nav.REJECTION_REASON_LABELS[code] in confirm.message
        and REASON in confirm.message
    )
    assert confirm.options == (
        nav.ModerationAction.CONFIRM_DECISION,
        nav.ModerationAction.CANCEL,
    )
    assert not fake.calls

    view = asyncio.run(service.reject_submission(ACTOR, request, correlation_id=CID))
    assert view.screen is nav.ModerationScreen.DECISION_RESULT
    assert view.options == RETURN and view.decision_result == decision_result(
        REJECTED, code
    )
    assert "Причина отклонения записана" in view.message
    assert fake.calls == [("reject", ACTOR, CID, request)]
    for value in (
        repr(request),
        repr(confirm),
        repr(view),
        confirm.message,
        view.message,
    ):
        assert SECRET not in value


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("submission_id", "not-a-uuid"),
        ("reason_code", "OTHER"),
        ("reason_text", "  "),
        ("reason_text", "ab"),
        ("reason_text", "я" * 501),
        ("reason_text", 123),
        ("reason_text", f"{SECRET}\tтекст"),
        ("reason_text", "отказ\n"),
        ("reason_text", "отказ\r"),
        ("reason_text", "отказ\x00"),
        ("reason_text", "отказ\u2028"),
        ("reason_text", "отказ\u2029"),
        ("reason_text", "отказ\ud800"),
        ("internal_note", " \r\n\t "),
        ("internal_note", "я" * 1001),
        ("internal_note", 123),
        ("internal_note", f"{SECRET}\x00"),
        ("internal_note", f"{SECRET}\u2028"),
        ("internal_note", f"{SECRET}\u2029"),
        ("internal_note", f"{SECRET}\ud800"),
    ],
)
def test_preparation_corrects_specific_input(field: str, value: object) -> None:
    fake = FakeModerationPort()
    service = ListingModerationInteractionService(fake)
    values: dict[str, object] = {
        "submission_id": SUBMISSION,
        "reason_code": OTHER,
        "reason_text": REASON,
        "internal_note": None,
    }
    values[field] = value
    views = [
        service.prepare_rejection(
            submission_id=cast("UUID | str", values["submission_id"]),
            reason_code=cast("dto.GatewayRejectionReasonCode", values["reason_code"]),
            reason_text=cast("str", values["reason_text"]),
            internal_note=cast("str | None", values["internal_note"]),
        )
    ]
    if field in {"submission_id", "internal_note"}:
        views.append(
            service.prepare_approval(
                submission_id=cast("UUID | str", values["submission_id"]),
                internal_note=cast("str | None", values["internal_note"]),
            )
        )
    for view in views:
        assert view.screen is nav.ModerationScreen.INPUT_CORRECTION
        assert view.invalid_field == field
        assert view.selected_submission_id == (
            None if field == "submission_id" else SUBMISSION
        )
        assert not view.pending_approval and not view.pending_rejection
        assert SECRET not in view.message and SECRET not in repr(view)
    assert not fake.calls


@pytest.mark.parametrize("reason_len,note_len", [(3, 1), (500, 1000)])
def test_request_length_limits_are_inclusive(reason_len: int, note_len: int) -> None:
    request = dto.GatewayRejectSubmissionRequest(
        SUBMISSION,
        OTHER,
        f" {'я' * reason_len} ",
        f" {'я' * note_len} ",
    )
    assert request.reason_text == "я" * reason_len
    assert request.internal_note == "я" * note_len


def test_actor_and_submission_id_validation_precede_port_calls() -> None:
    fake = FakeModerationPort()
    service = ListingModerationInteractionService(fake)
    actor = cast("GatewayTelegramActor", object())
    views = (
        asyncio.run(service.open_queue(actor)),
        asyncio.run(service.open_submission(actor, SUBMISSION)),
        asyncio.run(service.approve_submission(actor, APPROVAL)),
        asyncio.run(service.reject_submission(actor, REJECTION)),
    )
    assert all(view.error_code is ErrorCode.ACTOR_MISMATCH for view in views)
    view = asyncio.run(service.open_submission(ACTOR, "invalid uuid"))
    assert view.error_code is ErrorCode.VALIDATION_ERROR
    assert not fake.calls


@pytest.mark.parametrize("code", list(ErrorCode))
def test_codes_have_safe_russian_read_and_decision_recovery(code: ErrorCode) -> None:
    fake = FakeModerationPort()
    fake.error = code
    service = ListingModerationInteractionService(fake)

    reads = (
        asyncio.run(service.open_queue(ACTOR, correlation_id=CID)),
        asyncio.run(service.open_submission(ACTOR, SUBMISSION, correlation_id=CID)),
    )
    decisions = (
        asyncio.run(service.approve_submission(ACTOR, APPROVAL, correlation_id=CID)),
        asyncio.run(service.reject_submission(ACTOR, REJECTION, correlation_id=CID)),
    )
    assert fake.calls == [
        ("queue", ACTOR, CID, None),
        ("queue", ACTOR, CID, None),
        ("approve", ACTOR, CID, APPROVAL),
        ("reject", ACTOR, CID, REJECTION),
    ]
    stale = code in {ErrorCode.CONFLICT, ErrorCode.NOT_FOUND}
    uncertain = code in {ErrorCode.UNAVAILABLE, ErrorCode.INVALID_RESPONSE}
    for view in reads + decisions:
        assert view.screen is nav.ModerationScreen.ERROR and view.error_code is code
        assert not view.entries and view.entry is None and view.decision_result is None
        assert view.pending_approval is view.pending_rejection is None
        assert any("а" <= char.lower() <= "я" for char in view.message)
        assert not any(char.isascii() and char.isalpha() for char in view.message)
        assert SECRET not in repr(view)
        assert "регистр" not in view.message.lower()
        if code is ErrorCode.FORBIDDEN:
            assert "нет доступа" in view.message
    for view in reads:
        assert view.options == (REFRESH if stale else RETRY)
        assert ("Обновите очередь" in view.message) is stale
    for view in decisions:
        assert view.options == (REFRESH if stale or uncertain else RETURN)
        assert "Повторить" not in {option.value for option in view.options}
        assert ("Обновите очередь" in view.message) is (stale or uncertain)
        assert ("Не удалось подтвердить исход решения" in view.message) is uncertain


def changed(value: object, path: str, replacement: object) -> object:
    """Bypass construction to exercise validation of malformed port values."""
    parent = copy(value)
    field, separator, remainder = path.partition(".")
    if separator:
        replacement = changed(getattr(parent, field), remainder, replacement)
    object.__setattr__(parent, field, replacement)
    return parent


INVALID_ID = "00000000-0000-0000-0000-000000000001"
OTHER_ID = UUID(int=99)
NON_UTC = NOW.astimezone(timezone(timedelta(hours=2)))
NAIVE = NOW.replace(tzinfo=None)
CONTENT_FAILURES = [
    ("content", "raw payload"),
    ("content.title", " "),
    ("content.description", 23),
    ("content.rental_terms", ""),
    ("content.category", "TOOLS"),
    ("content.price", "12.30"),
    ("content.price.amount", "nan"),
    ("content.price.amount", "12,30"),
    ("content.price.currency", "RUB"),
    ("content.price.period_unit", "DAY"),
    ("content.location", {"city_id": OTHER_ID, "latitude": "13.37"}),
    ("content.location.city_id", str(OTHER_ID)),
    ("content.location.has_coordinates", 1),
    ("content.contact_preferences", "IN_BOT_ONLY"),
    ("content.contact_preferences.mode", "IN_BOT_ONLY"),
    ("content.contact_preferences.share_telegram_username", 0),
    ("content.contact_preferences.share_phone", 0),
    ("content.contact_preferences.share_email", 0),
    ("content.photos", ["photo"]),
    ("content.photos", ("photo", None)),
]
SUBMISSION_FAILURES = [
    ("submission_id", INVALID_ID),
    ("listing_id", INVALID_ID),
    ("owner_user_id", INVALID_ID),
    ("content_version", True),
    ("content_version", 0),
    ("content_version", 1.0),
    ("is_public", True),
    ("is_public", 0),
    ("submitted_at", NAIVE),
    ("submitted_at", NON_UTC),
    ("submitted_at", str(NOW)),
    *CONTENT_FAILURES,
]


@pytest.mark.parametrize(
    "path,value",
    [
        ("listing_is_restricted", 0),
        ("submission", object()),
        ("submission.status", "PENDING"),
        ("submission.status", dto.GatewayModerationSubmissionStatus.APPROVED),
        *((f"submission.{field}", value) for field, value in SUBMISSION_FAILURES),
    ],
)
def test_pending_queue_validator_rejects_malformed_entries(
    path: str, value: object
) -> None:
    assert dto.is_pending_queue_entry(ENTRY)
    assert dto.is_pending_queue_entry(replace(ENTRY, listing_is_restricted=True))
    assert not dto.is_pending_queue_entry(changed(ENTRY, path, value))


def test_validators_reject_wrong_and_uninitialized_top_level_dtos() -> None:
    for entry in ("payload", object.__new__(dto.GatewayModerationQueueEntry)):
        assert not dto.is_pending_queue_entry(entry)
    for result in ("payload", object.__new__(dto.GatewayModerationDecisionResult)):
        assert not dto.is_valid_decision_result(
            result,
            expected_submission_id=SUBMISSION,
            expected_outcome=APPROVED,
        )


def test_validators_reject_uninitialized_enum_members() -> None:
    status = object.__new__(dto.GatewayModerationSubmissionStatus)
    currency = object.__new__(GatewayCurrency)
    outcome = object.__new__(dto.GatewayModerationOutcome)
    assert not dto.is_pending_queue_entry(changed(ENTRY, "submission.status", status))
    assert not dto.is_pending_queue_entry(
        changed(ENTRY, "submission.content.price.currency", currency)
    )
    assert not dto.is_valid_decision_result(
        changed(decision_result(APPROVED), "decision.outcome", outcome),
        expected_submission_id=SUBMISSION,
        expected_outcome=APPROVED,
    )


@pytest.mark.parametrize(
    "path,value",
    [
        ("listing", object()),
        ("submission", object()),
        ("decision", object()),
        ("listing.listing_id", str(LISTING)),
        ("listing.listing_id", OTHER_ID),
        ("listing.owner_user_id", str(OWNER)),
        ("listing.owner_user_id", OTHER_ID),
        ("listing.content_version", 2),
        ("listing.content_version", True),
        ("listing.content_version", 0),
        ("listing.status", dto.GatewayListingStatus.REJECTED),
        ("listing.status", "APPROVED"),
        ("listing.approved_content_version", True),
        ("listing.approved_content_version", 1.0),
        ("listing.approved_content_version", 2),
        ("listing.approved_content_version", None),
        ("listing.is_active", 1),
        ("listing.is_restricted", 0),
        ("listing.is_public_eligible", 1),
        ("listing.active_submission_id", SUBMISSION),
        ("listing.updated_at", NON_UTC),
        ("listing.updated_at", NAIVE),
        ("listing.is_restricted", True),
        ("listing.is_active", False),
        ("listing.is_public_eligible", False),
        ("submission.status", dto.GatewayModerationSubmissionStatus.WITHDRAWN),
        ("submission.status", "APPROVED"),
        ("submission.submission_id", OTHER_ID),
        ("submission.listing_id", OTHER_ID),
        ("submission.owner_user_id", OTHER_ID),
        ("submission.content_version", 2),
        ("decision.submission_id", str(SUBMISSION)),
        ("decision.submission_id", OTHER_ID),
        ("decision.listing_id", str(LISTING)),
        ("decision.listing_id", OTHER_ID),
        ("decision.content_version", 2),
        ("decision.content_version", True),
        ("decision.content_version", 0),
        ("decision.moderator_user_id", str(MODERATOR)),
        ("decision.moderator_user_id", OWNER),
        ("decision.decision_id", str(OTHER_ID)),
        ("decision.decided_at", NON_UTC),
        ("decision.decided_at", NAIVE),
        ("decision.outcome", REJECTED),
        ("decision.outcome", "APPROVED"),
        ("decision.reason_code", OTHER),
        ("decision.reason_text", REASON),
        *((f"submission.{field}", value) for field, value in SUBMISSION_FAILURES),
    ],
)
def test_approval_validator_rejects_inconsistent_results(
    path: str, value: object
) -> None:
    result = decision_result(APPROVED)
    assert dto.is_valid_decision_result(
        result, expected_submission_id=SUBMISSION, expected_outcome=APPROVED
    )
    assert not dto.is_valid_decision_result(
        changed(result, path, value),
        expected_submission_id=SUBMISSION,
        expected_outcome=APPROVED,
    )


def test_decision_validator_requires_the_requested_submission_and_outcome() -> None:
    result = decision_result(APPROVED)
    assert not dto.is_valid_decision_result(
        result, expected_submission_id=OTHER_ID, expected_outcome=APPROVED
    )
    assert not dto.is_valid_decision_result(
        result, expected_submission_id=SUBMISSION, expected_outcome=REJECTED
    )


@pytest.mark.parametrize(
    "path,value",
    [
        ("listing.status", dto.GatewayListingStatus.APPROVED),
        ("submission.status", dto.GatewayModerationSubmissionStatus.APPROVED),
        ("listing.approved_content_version", 1),
        ("listing.is_active", True),
        ("listing.is_public_eligible", True),
        ("decision.reason_code", None),
        ("decision.reason_code", "OTHER"),
        ("decision.reason_text", None),
        ("decision.reason_text", 23),
        ("decision.reason_text", "  "),
        ("decision.reason_text", "отказ\n"),
    ],
)
def test_rejection_validator_rejects_inconsistent_results(
    path: str, value: object
) -> None:
    result = decision_result(REJECTED)
    assert dto.is_valid_decision_result(
        result, expected_submission_id=SUBMISSION, expected_outcome=REJECTED
    )
    assert not dto.is_valid_decision_result(
        changed(result, path, value),
        expected_submission_id=SUBMISSION,
        expected_outcome=REJECTED,
    )


def test_invalid_decision_payloads_show_uncertain_outcomes() -> None:
    fake = FakeModerationPort()
    service = ListingModerationInteractionService(fake)
    fake.result = changed(
        decision_result(APPROVED), "listing.is_public_eligible", False
    )
    approval = asyncio.run(
        service.approve_submission(ACTOR, APPROVAL, correlation_id=CID)
    )
    fake.result = changed(
        decision_result(REJECTED), "decision.reason_text", f"{SECRET}\x00"
    )
    rejection = asyncio.run(
        service.reject_submission(ACTOR, REJECTION, correlation_id=CID)
    )
    assert fake.calls == [
        ("approve", ACTOR, CID, APPROVAL),
        ("reject", ACTOR, CID, REJECTION),
    ]
    for view in (approval, rejection):
        assert view.error_code is ErrorCode.INVALID_RESPONSE
        assert view.options == REFRESH and view.decision_result is None
        assert "Не удалось подтвердить исход решения" in view.message
        assert SECRET not in view.message and SECRET not in repr(view)


class ApproveSubclass(dto.GatewayApproveSubmissionRequest):
    pass


@pytest.mark.parametrize(
    "approve,request_value",
    [
        (True, REJECTION),
        (True, ApproveSubclass(SUBMISSION)),
        (True, object.__new__(dto.GatewayApproveSubmissionRequest)),
        (True, changed(APPROVAL, "submission_id", INVALID_ID)),
        (True, changed(APPROVAL, "internal_note", f" {SECRET} ")),
        (True, changed(APPROVAL, "internal_note", f"{SECRET}\x00")),
        (False, APPROVAL),
        (False, object.__new__(dto.GatewayRejectSubmissionRequest)),
        (False, changed(REJECTION, "submission_id", INVALID_ID)),
        (False, changed(REJECTION, "reason_text", "")),
        (False, changed(REJECTION, "reason_code", "OTHER")),
        (False, changed(REJECTION, "internal_note", f"{SECRET}\x00")),
    ],
)
def test_direct_decision_calls_revalidate_requests(
    approve: bool, request_value: object
) -> None:
    fake = FakeModerationPort()
    service = ListingModerationInteractionService(fake)
    if approve:
        view = asyncio.run(
            service.approve_submission(
                ACTOR,
                cast("dto.GatewayApproveSubmissionRequest", request_value),
            )
        )
    else:
        view = asyncio.run(
            service.reject_submission(
                ACTOR,
                cast("dto.GatewayRejectSubmissionRequest", request_value),
            )
        )
    assert view.error_code is ErrorCode.VALIDATION_ERROR
    assert view.options == RETURN and not fake.calls
    assert SECRET not in repr(view)


@dataclass(frozen=True, slots=True)
class LocationWithCoordinates(GatewayDraftLocation):
    latitude: str = "13.37"


@dataclass(frozen=True, slots=True)
class DecisionWithInternalNote(dto.GatewayModerationDecision):
    internal_note: str = SECRET


def test_response_validators_reject_subclasses_with_private_fields() -> None:
    fake = FakeModerationPort()
    service = ListingModerationInteractionService(fake)
    location = LocationWithCoordinates(CONTENT.location.city_id, True)
    fake.queue = (changed(ENTRY, "submission.content.location", location),)
    result = decision_result(APPROVED)
    private_decision = DecisionWithInternalNote(
        result.decision.decision_id,
        SUBMISSION,
        LISTING,
        1,
        MODERATOR,
        APPROVED,
        None,
        None,
        NOW,
    )
    fake.result = replace(result, decision=private_decision)
    queue = asyncio.run(service.open_queue(ACTOR))
    approval = asyncio.run(service.approve_submission(ACTOR, APPROVAL))
    for view in (queue, approval):
        assert view.error_code is ErrorCode.INVALID_RESPONSE
        assert SECRET not in repr(view) and location.latitude not in repr(view)


def test_dtos_and_view_are_frozen_slotted_and_locations_hide_coordinates() -> None:
    result = decision_result(APPROVED)
    view = nav.decision_view(result)
    for record in (
        CONTENT,
        ENTRY.submission,
        ENTRY,
        result.listing,
        result.decision,
        result,
        APPROVAL,
        REJECTION,
        view,
    ):
        assert not hasattr(record, "__dict__")
        assert record.__dataclass_params__.frozen
        attribute = fields(record)[0].name
        with pytest.raises(FrozenInstanceError):
            setattr(record, attribute, None)

    assert {field.name for field in fields(CONTENT.location)} == {
        "city_id",
        "has_coordinates",
    }
    assert CONTENT.location.has_coordinates is True
    assert not hasattr(result.decision, "internal_note")
