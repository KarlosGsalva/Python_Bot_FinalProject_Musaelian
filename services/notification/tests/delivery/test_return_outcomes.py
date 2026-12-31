"""Focused domain tests for attributable completed-attempt return-outcome intents."""

import asyncio
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta, timezone
from importlib import import_module
from pathlib import Path
from runpy import run_path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from notification.delivery.application import ports, worker
from notification.delivery.application import worker_outcomes as wo
from notification.delivery.application import worker_ports as wp
from notification.delivery.domain import decisions
from notification.delivery.domain import values as v
from notification.delivery.domain.attempt import DeliveryAttemptRecord
from notification.delivery.domain.classification import TelegramFailure
from notification.delivery.domain.lifecycle import NotificationDeliveryJob
from notification.delivery.domain.state import DeliveryState
from notification.delivery.domain.values import DeliveryOutcome as Outcome

ACCEPTED = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
STARTED_1 = ACCEPTED + timedelta(seconds=5)
COMPLETED_1 = STARTED_1 + timedelta(seconds=2)
RETRY_DUE = COMPLETED_1 + timedelta(seconds=30)
STARTED_2 = RETRY_DUE + timedelta(seconds=1)
COMPLETED_2 = STARTED_2 + timedelta(seconds=2)
EXPIRED = ACCEPTED + timedelta(days=1)

EVENT_UUID_1 = UUID(int=101)
EVENT_UUID_2 = UUID(int=102)
SOURCE_EVENT_ID = v.SourceEventId(UUID(int=201))
JOB_ID = v.NotificationJobId(UUID(int=202))
RECIPIENT_ID = v.RecipientUserId(UUID(int=203))
TARGET_ID = v.TargetEntityId(UUID(int=204))
ATT_1 = v.DeliveryAttemptId(UUID(int=205))
ATT_2 = v.DeliveryAttemptId(UUID(int=206))
FOREIGN_ATT = v.DeliveryAttemptId(UUID(int=207))
DEST = v.TelegramDestinationId(777001)
MSG = v.TelegramMessageId(9001)
APPROVED = v.NotificationCategory.LISTING_MODERATION_APPROVED
REJECTED = v.NotificationCategory.LISTING_MODERATION_REJECTED


def _load_return_outcomes() -> tuple[ModuleType, Any]:
    """Import target NTF-20a domain symbols inside tests to avoid collection errors."""
    module = import_module("notification.delivery.domain.return_outcomes")
    event_id_type = getattr(v, "ReturnOutcomeEventId", None)
    if event_id_type is None:
        raise ImportError(
            "cannot import name 'ReturnOutcomeEventId' from "
            "'notification.delivery.domain.values'"
        )
    return module, event_id_type


def _make_intent(
    category: v.NotificationCategory = APPROVED,
    correlation_id: str | None = "corr-ntf-20a",
) -> v.LogicalNotificationIntent:
    return v.LogicalNotificationIntent(
        source_event_id=SOURCE_EVENT_ID,
        source_event_type=category.value,
        category=category,
        recipient_user_id=RECIPIENT_ID,
        target_entity_id=TARGET_ID,
        content_version=1,
        occurred_at=ACCEPTED,
        correlation_id=correlation_id,
    )


def _make_job(
    category: v.NotificationCategory = APPROVED,
    correlation_id: str | None = "corr-ntf-20a",
) -> NotificationDeliveryJob:
    return NotificationDeliveryJob(
        JOB_ID, _make_intent(category, correlation_id), ACCEPTED
    )


class _UUIDSubclass(UUID):
    pass


def test_return_outcome_event_id_validates_strict_uuid_identity() -> None:
    _, event_id_type = _load_return_outcomes()

    first = event_id_type(EVENT_UUID_1)
    same = event_id_type(EVENT_UUID_1)
    other = event_id_type(EVENT_UUID_2)
    assert first.value == EVENT_UUID_1
    assert first == same
    assert hash(first) == hash(same)
    assert first != other
    assert first != v.SourceEventId(EVENT_UUID_1)

    for bad in (None, str(EVENT_UUID_1), 101, _UUIDSubclass(int=101)):
        with pytest.raises(v.NotificationValidationError):
            event_id_type(bad)


def test_return_outcome_intent_contract_fields_minimization_and_read_separation() -> (
    None
):
    mod, event_id_type = _load_return_outcomes()
    intent_cls = mod.ReturnOutcomeIntent

    assert mod.RETURN_OUTCOME_EVENT_TYPE == "notification.delivery.outcome.v1"
    assert intent_cls.event_type == "notification.delivery.outcome.v1"
    assert mod.COMPLETED_ATTEMPT_RETURN_OUTCOMES == (
        Outcome.ACKNOWLEDGED,
        Outcome.RECOVERABLE_FAILURE,
        Outcome.UNKNOWN,
        Outcome.TERMINAL_FAILURE,
    )
    assert tuple(f.name for f in fields(intent_cls)) == (
        "outcome_event_id",
        "source_event_id",
        "delivery_job_id",
        "attempt_id",
        "category",
        "outcome_status",
        "recorded_at",
        "correlation_id",
    )

    zero_offset = timezone(timedelta(0), "zero")
    intent = intent_cls(
        outcome_event_id=event_id_type(EVENT_UUID_1),
        source_event_id=SOURCE_EVENT_ID,
        delivery_job_id=JOB_ID,
        attempt_id=ATT_1,
        category=APPROVED,
        outcome_status=Outcome.ACKNOWLEDGED,
        recorded_at=COMPLETED_1.astimezone(zero_offset),
    )
    assert intent.recorded_at == COMPLETED_1
    assert intent.recorded_at.tzinfo is UTC
    assert intent.correlation_id is None
    assert intent.proves_user_read is False
    assert intent.read_state_known is False
    assert intent_cls.proves_user_read is False
    assert intent_cls.read_state_known is False
    for forbidden in (
        "destination_id",
        "telegram_message_id",
        "reason_code",
        "listing_title",
        "rejection_reason_text",
    ):
        assert not hasattr(intent, forbidden)


def test_return_outcome_intent_distinguishes_acceptance_failure_and_unknown() -> None:
    mod, event_id_type = _load_return_outcomes()
    intent_cls = mod.ReturnOutcomeIntent
    event_id = event_id_type(EVENT_UUID_1)

    cases = (
        (Outcome.ACKNOWLEDGED, True, False, False, False),
        (Outcome.RECOVERABLE_FAILURE, False, False, True, False),
        (Outcome.TERMINAL_FAILURE, False, False, True, True),
        (Outcome.UNKNOWN, False, True, False, False),
    )
    for status, api_ack, is_unknown, is_failure, is_terminal_fail in cases:
        intent = intent_cls(
            outcome_event_id=event_id,
            source_event_id=SOURCE_EVENT_ID,
            delivery_job_id=JOB_ID,
            attempt_id=ATT_1,
            category=REJECTED,
            outcome_status=status,
            recorded_at=COMPLETED_1,
            correlation_id="corr-1",
        )
        assert intent.outcome_status is status
        assert intent.proves_telegram_api_acceptance is api_ack
        assert intent.is_outcome_unknown is is_unknown
        assert intent.is_known_failure is is_failure
        assert intent.is_terminal_attempt_failure is is_terminal_fail
        assert intent.proves_user_read is False
        assert intent.read_state_known is False


def test_return_outcome_intent_rejects_null_attempt_and_invalid_inputs() -> None:
    mod, event_id_type = _load_return_outcomes()
    intent_cls = mod.ReturnOutcomeIntent
    valid = intent_cls(
        outcome_event_id=event_id_type(EVENT_UUID_1),
        source_event_id=SOURCE_EVENT_ID,
        delivery_job_id=JOB_ID,
        attempt_id=ATT_1,
        category=APPROVED,
        outcome_status=Outcome.ACKNOWLEDGED,
        recorded_at=COMPLETED_1,
        correlation_id="corr-ok",
    )

    invalid_overrides: list[dict[str, Any]] = [
        {"outcome_event_id": SOURCE_EVENT_ID},
        {"source_event_id": JOB_ID},
        {"delivery_job_id": SOURCE_EVENT_ID},
        {"attempt_id": None},
        {"attempt_id": JOB_ID},
        {"category": APPROVED.value},
        {"outcome_status": Outcome.PENDING},
        {"outcome_status": Outcome.IN_PROGRESS},
        {"outcome_status": Outcome.SUPPRESSED},
        {"outcome_status": "acknowledged"},
        {"recorded_at": datetime(2026, 12, 20, 12, 0, 7)},
        {"recorded_at": COMPLETED_1.astimezone(timezone(timedelta(hours=2)))},
        {"correlation_id": ""},
        {"correlation_id": "invalid correlation!"},
        {"correlation_id": 123},
    ]
    for override in invalid_overrides:
        with pytest.raises(v.NotificationValidationError):
            replace(valid, **override)


def test_derive_attempt_return_outcome_binds_acceptance_and_known_failures() -> None:
    mod, event_id_type = _load_return_outcomes()
    derive = mod.derive_attempt_return_outcome
    event_id = event_id_type(EVENT_UUID_1)

    active = _make_job(APPROVED, "corr-ack").start_attempt(
        ATT_1, destination_id=DEST, started_at=STARTED_1
    )
    acked = active.record_telegram_acknowledgement(
        ATT_1, telegram_message_id=MSG, acknowledged_at=COMPLETED_1
    )
    ack_intent = derive(acked, acked.attempts[-1], event_id)
    assert ack_intent.outcome_event_id == event_id
    assert ack_intent.source_event_id == SOURCE_EVENT_ID
    assert ack_intent.delivery_job_id == JOB_ID
    assert ack_intent.attempt_id == ATT_1
    assert ack_intent.category is APPROVED
    assert ack_intent.outcome_status is Outcome.ACKNOWLEDGED
    assert ack_intent.recorded_at == COMPLETED_1
    assert ack_intent.correlation_id == "corr-ack"
    assert ack_intent.proves_telegram_api_acceptance is True
    assert ack_intent.proves_user_read is False
    assert ack_intent.read_state_known is False
    assert "777001" not in repr(ack_intent)
    assert "9001" not in repr(ack_intent)

    rec = active.record_recoverable_failure(
        ATT_1,
        failed_at=COMPLETED_1,
        error_code=TelegramFailure.CONNECT_BEFORE_SEND.classify().code,
    )
    rec_expired = rec.terminate(terminated_at=EXPIRED, reason_code="DELIVERY_EXPIRED")
    rec_intent = derive(rec_expired, rec_expired.attempts[-1], event_id)
    assert rec_expired.status is Outcome.TERMINAL_FAILURE
    assert rec_intent.attempt_id == ATT_1
    assert rec_intent.outcome_status is Outcome.RECOVERABLE_FAILURE
    assert rec_intent.recorded_at == COMPLETED_1
    assert rec_intent.is_known_failure is True
    assert rec_intent.is_terminal_attempt_failure is False

    perm = active.record_terminal_failure(
        ATT_1,
        failed_at=COMPLETED_1,
        error_code=TelegramFailure.BOT_BLOCKED.classify().code,
    )
    perm_intent = derive(perm, perm.attempts[-1], event_id)
    assert perm_intent.attempt_id == ATT_1
    assert perm_intent.outcome_status is Outcome.TERMINAL_FAILURE
    assert perm_intent.recorded_at == COMPLETED_1
    assert perm_intent.is_known_failure is True
    assert perm_intent.is_terminal_attempt_failure is True


def test_derive_attempt_return_outcome_preserves_unknown_across_exhaustion() -> None:
    mod, event_id_type = _load_return_outcomes()
    derive = mod.derive_attempt_return_outcome
    event_id_1 = event_id_type(EVENT_UUID_1)
    event_id_2 = event_id_type(EVENT_UUID_2)

    active_1 = _make_job(REJECTED, None).start_attempt(
        ATT_1, destination_id=DEST, started_at=STARTED_1
    )
    interrupted = active_1.record_unknown_outcome(
        ATT_1,
        recorded_at=COMPLETED_1,
        reason_code=TelegramFailure.INTERRUPTED.classify().code,
    )
    first_intent = derive(interrupted, interrupted.attempts[-1], event_id_1)
    assert first_intent.attempt_id == ATT_1
    assert first_intent.outcome_status is Outcome.UNKNOWN
    assert first_intent.recorded_at == COMPLETED_1
    assert first_intent.correlation_id is None
    assert first_intent.is_outcome_unknown is True
    assert first_intent.is_known_failure is False
    assert first_intent.proves_telegram_api_acceptance is False

    scheduled = interrupted.schedule_retry(
        next_attempt_at=RETRY_DUE, recorded_at=COMPLETED_1
    )
    active_2 = scheduled.start_retry_attempt(
        ATT_2,
        destination_id=DEST,
        started_at=STARTED_2,
        authorization=_dispatch_auth(scheduled, STARTED_2),
    )
    unknown_2 = active_2.record_unknown_outcome(
        ATT_2,
        recorded_at=COMPLETED_2,
        reason_code=TelegramFailure.TIMEOUT_AFTER_SEND.classify().code,
    )
    exhausted = unknown_2.terminate(
        terminated_at=COMPLETED_2,
        reason_code="UNKNOWN_OUTCOME_BUDGET_EXHAUSTED",
    )
    second_intent = derive(exhausted, exhausted.attempts[-1], event_id_2)
    assert exhausted.status is Outcome.TERMINAL_FAILURE
    assert exhausted.has_ambiguous_attempt is True
    assert exhausted.is_definite_failure is False
    assert second_intent.attempt_id == ATT_2
    assert second_intent.outcome_status is Outcome.UNKNOWN
    assert second_intent.recorded_at == COMPLETED_2
    assert second_intent.is_outcome_unknown is True
    assert second_intent.is_known_failure is False


def _dispatch_auth(
    job: NotificationDeliveryJob, now: datetime
) -> decisions.DispatchAuthorization:
    auth = decisions.dispatch(job, now)
    assert isinstance(auth, decisions.DispatchAuthorization)
    return auth


def test_derive_attempt_return_outcome_rejects_invalid_job_or_attempt() -> None:
    mod, event_id_type = _load_return_outcomes()
    derive = mod.derive_attempt_return_outcome
    event_id = event_id_type(EVENT_UUID_1)

    pending = _make_job()
    active_1 = pending.start_attempt(ATT_1, destination_id=DEST, started_at=STARTED_1)
    rec_1 = active_1.record_recoverable_failure(
        ATT_1,
        failed_at=COMPLETED_1,
        error_code=TelegramFailure.CONNECT_BEFORE_SEND.classify().code,
    )
    sched_1 = rec_1.schedule_retry(next_attempt_at=RETRY_DUE, recorded_at=COMPLETED_1)
    active_2 = sched_1.start_retry_attempt(
        ATT_2,
        destination_id=DEST,
        started_at=STARTED_2,
        authorization=_dispatch_auth(sched_1, STARTED_2),
    )
    acked_2 = active_2.record_telegram_acknowledgement(
        ATT_2, telegram_message_id=MSG, acknowledged_at=COMPLETED_2
    )

    bare_state = DeliveryState(
        job_id=acked_2.job_id,
        intent=acked_2.intent,
        accepted_at=acked_2.accepted_at,
        status=acked_2.status,
        attempts=acked_2.attempts,
        acceptance_evidence=acked_2.acceptance_evidence,
        updated_at=acked_2.updated_at,
    )
    foreign_attempt = DeliveryAttemptRecord(
        attempt_id=FOREIGN_ATT,
        attempt_number=1,
        channel=v.DeliveryChannel.TELEGRAM,
        destination_id=DEST,
        started_at=STARTED_1,
        outcome=Outcome.TERMINAL_FAILURE,
        completed_at=COMPLETED_1,
        outcome_code=TelegramFailure.BOT_BLOCKED.classify().code,
    )
    suppressed = pending.suppress(suppressed_at=STARTED_1, reason_code="STALE")

    bad_calls: list[tuple[Any, Any, Any]] = [
        (bare_state, acked_2.attempts[-1], event_id),
        ("not-a-job", acked_2.attempts[-1], event_id),
        (pending, foreign_attempt, event_id),
        (suppressed, foreign_attempt, event_id),
        (active_1, active_1.attempts[-1], event_id),
        (acked_2, acked_2.attempts[0], event_id),
        (acked_2, foreign_attempt, event_id),
        (acked_2, "not-an-attempt", event_id),
        (acked_2, acked_2.attempts[-1], SOURCE_EVENT_ID),
    ]
    for bad_job, bad_attempt, bad_event_id in bad_calls:
        with pytest.raises(v.NotificationValidationError):
            derive(bad_job, bad_attempt, bad_event_id)


class Rig:
    """Three real fake-store transactions; hooks distinguish before/after dispatch."""

    def __init__(self, job: NotificationDeliveryJob | None = None) -> None:
        self.job = job or _make_job()
        self.store = run_path(str(Path(__file__).with_name("in_memory.py")))["Store"]()
        self.store.by_job_id[JOB_ID] = self.job
        self.store.by_source_event_id[SOURCE_EVENT_ID] = self.job
        self.store.attempt_ids.update(a.attempt_id for a in self.job.attempts)
        self.now = STARTED_1
        self.sessions = 0
        self.bad_phase = 0
        self.bad_capability = "missing"
        self.ids = Mock(
            side_effect=[
                v.ReturnOutcomeEventId(EVENT_UUID_1),
                v.ReturnOutcomeEventId(EVENT_UUID_2),
            ]
        )
        self.policy = Mock()
        self.policy.requires_return_outcome.side_effect = [True, False, False]
        self.revalidator = Mock()
        intent = self.job.intent
        context = (
            wp.ModerationContext(intent.category, "Title", is_public_eligible=True)
            if intent.category is APPROVED
            else wp.ModerationContext(
                intent.category,
                "Title",
                rejection_reason_code="REJECTED",
                rejection_reason_text="Reason",
            )
        )
        self.revalidator.revalidate = AsyncMock(
            return_value=wp.RevalidationApproved(
                SOURCE_EVENT_ID, RECIPIENT_ID, TARGET_ID, 1, DEST, context
            )
        )
        self.transport = Mock()
        self.transport.send = AsyncMock(
            return_value=wp.TelegramSendAccepted(MSG, COMPLETED_1)
        )
        self.attempts = Mock(side_effect=[ATT_1, ATT_2, FOREIGN_ATT])

    def session(self) -> ports.NotificationDeliveryUnitOfWork:
        self.sessions += 1
        if self.sessions != self.bad_phase and self.bad_phase != -1:
            return self.store.session()
        legacy = self.store.legacy_session()
        if self.bad_capability == "sync":
            legacy.return_outcomes = SimpleNamespace(add=lambda _: None)
        elif self.bad_capability == "trap":

            class Trap(type(legacy)):
                @property
                def return_outcomes(self) -> object:
                    raise AssertionError("Unexpected forward-only capability access")

            legacy = Trap(self.store)
        return legacy

    def service(self, **overrides: object) -> worker.NotificationDeliveryWorkerService:
        options: dict[str, Any] = dict(
            return_outcome_policy=self.policy, outcome_event_id_factory=self.ids
        )
        options.update(overrides)
        return worker.NotificationDeliveryWorkerService(
            self.session,
            self.revalidator,
            self.transport,
            clock=lambda: self.now,
            attempt_id_factory=self.attempts,
            **options,
        )

    def run(self, **options: object) -> wo.ProcessDeliveryResult:
        return asyncio.run(self.service(**options).process_job(JOB_ID))


@pytest.mark.parametrize(
    ("failure", "status"),
    [
        (None, Outcome.ACKNOWLEDGED),
        (TelegramFailure.CONNECT_BEFORE_SEND, Outcome.RECOVERABLE_FAILURE),
        (TelegramFailure.TIMEOUT_AFTER_SEND, Outcome.UNKNOWN),
        (TelegramFailure.BOT_BLOCKED, Outcome.TERMINAL_FAILURE),
    ],
)
def test_one_policy_decision_and_one_atomic_new_attempt_fact(
    failure: TelegramFailure | None, status: Outcome
) -> None:
    r = Rig()
    if failure:
        r.transport.send.return_value = wp.TelegramSendFailed(failure.classify())
    result = r.run()
    event = result.return_outcome
    assert event and event.outcome_status is status and event.attempt_id == ATT_1
    assert event == r.store.return_outcomes_by_attempt_id[ATT_1]
    assert r.store.return_outcomes_by_event_id == {event.outcome_event_id: event}
    r.policy.requires_return_outcome.assert_called_once_with(r.job.intent)
    r.ids.assert_called_once_with()
    assert r.sessions == 3 and result.job == r.store.by_job_id[JOB_ID]
    assert r.run().return_outcome is None
    r.ids.assert_called_once()


@pytest.mark.parametrize("phase", [1, 2, 3])
@pytest.mark.parametrize("capability", ["missing", "sync"])
def test_required_async_capability_rechecked_in_each_transaction(
    phase: int, capability: str
) -> None:
    r = Rig()
    r.bad_phase, r.bad_capability = phase, capability
    with pytest.raises(ports.ReturnOutcomePortUnavailableError):
        r.run()
    assert r.sessions == phase
    assert r.transport.send.await_count == int(phase == 3)
    assert r.revalidator.revalidate.await_count == int(phase >= 2)
    assert r.store.by_job_id[JOB_ID].attempt_count == int(phase == 3)
    assert not r.store.return_outcomes_by_event_id and not r.ids.called


@pytest.mark.parametrize("category", [APPROVED, REJECTED])
def test_default_and_legacy_no_feedback_access(
    category: v.NotificationCategory,
) -> None:
    r = Rig(_make_job(category))
    r.bad_phase, r.bad_capability = -1, "trap"
    result = asyncio.run(
        worker.NotificationDeliveryWorkerService(
            r.session,
            r.revalidator,
            r.transport,
            clock=lambda: r.now,
            attempt_id_factory=r.attempts,
            outcome_event_id_factory=r.ids,
        ).process_job(JOB_ID)
    )
    assert result.return_outcome is None and not r.ids.called
    assert result.kind is wo.WorkerOutcomeKind.ACKNOWLEDGED


def test_invalid_policy_or_missing_factory_never_sends() -> None:
    for invalid in (1, "yes", None):
        r = Rig()
        r.policy.requires_return_outcome.side_effect = [invalid]
        with pytest.raises(ports.ReturnOutcomePortUnavailableError):
            r.run()
        assert (
            not r.transport.send.called
            and not r.ids.called
            and not r.revalidator.revalidate.called
        )
    r = Rig()
    with pytest.raises(ports.ReturnOutcomePortUnavailableError):
        r.run(outcome_event_id_factory=None)
    assert not r.transport.send.called and not r.revalidator.revalidate.called


@pytest.mark.parametrize(
    "hook",
    ["before_return_outcome_add", "before_commit", "before_save", "after_commit"],
)
@pytest.mark.parametrize("exception", [asyncio.CancelledError, RuntimeError])
def test_outcome_faults_before_or_after_atomic_commit(
    hook: str, exception: type[BaseException]
) -> None:
    r = Rig()

    async def interrupt() -> None:
        if r.sessions == 3:
            raise exception()

    setattr(r.store, hook, interrupt)
    with pytest.raises(exception):
        r.run()
    if hook == "after_commit":
        assert r.store.by_job_id[JOB_ID].status is Outcome.ACKNOWLEDGED
        before = r.store.return_outcomes_by_event_id.copy()
        assert len(before) == 1 and r.run().return_outcome is None
        assert r.store.return_outcomes_by_event_id == before
    else:
        assert r.store.by_job_id[JOB_ID].status is Outcome.IN_PROGRESS
        assert not r.store.return_outcomes_by_event_id
        assert not r.store.return_outcomes_by_attempt_id


def test_invalid_factory_result_cannot_commit_settlement() -> None:
    r = Rig()
    with pytest.raises(v.NotificationValidationError):
        r.run(outcome_event_id_factory=lambda: ATT_1)
    assert r.store.by_job_id[JOB_ID].status is Outcome.IN_PROGRESS
    assert not r.store.return_outcomes_by_event_id


def test_result_binds_seven_fields_and_rejects_noncompleting_kind() -> None:
    r = Rig()
    result = r.run()
    event = result.return_outcome
    assert event is not None
    for changes in [
        {"source_event_id": v.SourceEventId(UUID(int=999))},
        {"delivery_job_id": v.NotificationJobId(UUID(int=999))},
        {"attempt_id": ATT_2},
        {"category": REJECTED},
        {"outcome_status": Outcome.UNKNOWN},
        {"recorded_at": EXPIRED},
        {"correlation_id": "other"},
    ]:
        with pytest.raises(v.NotificationValidationError):
            replace(result, return_outcome=replace(event, **changes))
    replay = r.run()
    with pytest.raises(v.NotificationValidationError):
        replace(replay, return_outcome=event)


def test_presend_paths_do_not_emit_or_require_tx2_capability() -> None:
    from notification.delivery.domain.classification import RevalidationFailure

    for response, kind in (
        (wp.RevalidationDenied("STALE"), wo.WorkerOutcomeKind.SUPPRESSED),
        (
            wp.RevalidationUnavailable(RevalidationFailure.TIMEOUT.classify()),
            wo.WorkerOutcomeKind.DEFERRED,
        ),
    ):
        r = Rig()
        r.bad_phase = 2
        r.bad_capability = "trap"
        r.revalidator.revalidate.return_value = response
        result = r.run()
        assert result.kind is kind and result.return_outcome is None
        assert not r.ids.called and not r.transport.send.called

    active = _make_job().start_attempt(ATT_1, destination_id=DEST, started_at=STARTED_1)
    historical = active.record_unknown_outcome(
        ATT_1,
        recorded_at=COMPLETED_1,
        reason_code=TelegramFailure.TIMEOUT_AFTER_SEND.classify().code,
    )
    for job, now, kind in (
        (active, COMPLETED_1, wo.WorkerOutcomeKind.ALREADY_IN_PROGRESS),
        (historical, COMPLETED_1, wo.WorkerOutcomeKind.UNKNOWN_SCHEDULED),
        (_make_job(), EXPIRED, wo.WorkerOutcomeKind.TERMINAL_FAILURE),
    ):
        r = Rig(job)
        r.bad_phase, r.bad_capability = -1, "trap"
        r.now = now
        result = r.run()
        assert result.kind is kind and result.return_outcome is None
        assert not r.policy.requires_return_outcome.called and not r.ids.called


@pytest.mark.parametrize(
    "failure", [TelegramFailure.CONNECT_BEFORE_SEND, TelegramFailure.TIMEOUT_AFTER_SEND]
)
def test_expiry_after_send_preserves_actual_attempt_fact(
    failure: TelegramFailure,
) -> None:
    r = Rig()

    async def expire(_: object) -> wp.TelegramSendFailed:
        r.now = EXPIRED
        return wp.TelegramSendFailed(failure.classify())

    r.transport.send.side_effect = expire
    result = r.run()
    assert result.job.status is Outcome.TERMINAL_FAILURE and result.return_outcome
    assert result.return_outcome.outcome_status is failure.classify().outcome


def test_replay_then_due_retry_gets_distinct_event_for_actual_attempt() -> None:
    r = Rig()
    r.policy.requires_return_outcome.side_effect = [True, True]
    r.transport.send.return_value = wp.TelegramSendFailed(
        TelegramFailure.TIMEOUT_AFTER_SEND.classify()
    )
    first = r.run()
    assert first.return_outcome and first.next_attempt_at
    assert r.run().return_outcome is None
    r.now = first.next_attempt_at
    second = r.run()
    assert second.job.status is Outcome.TERMINAL_FAILURE
    assert (
        second.return_outcome
        and second.return_outcome.outcome_status is Outcome.UNKNOWN
    )
    assert (
        second.return_outcome.attempt_id == ATT_2
        and first.return_outcome.attempt_id == ATT_1
    )
    assert len(r.store.return_outcomes_by_event_id) == 2
    assert r.ids.call_count == 2


def test_duplicate_ids_at_stage_and_commit_and_mismatched_target() -> None:
    r = Rig()
    job = r.job.start_attempt(
        ATT_1, destination_id=DEST, started_at=STARTED_1
    ).record_telegram_acknowledgement(
        ATT_1, telegram_message_id=MSG, acknowledged_at=COMPLETED_1
    )
    r = Rig(job)
    domain, _ = _load_return_outcomes()
    event = domain.derive_attempt_return_outcome(
        job, job.attempts[-1], v.ReturnOutcomeEventId(EVENT_UUID_1)
    )
    other = replace(event, outcome_event_id=v.ReturnOutcomeEventId(EVENT_UUID_2))

    async def verify() -> None:
        async with r.store.session() as a, r.store.session() as b:
            await a.return_outcomes.add(event)
            await b.return_outcomes.add(event)
            await a.commit()
            with pytest.raises(ports.DuplicateReturnOutcomeEventError):
                await b.commit()
        for candidate, exc in (
            (event, ports.DuplicateReturnOutcomeEventError),
            (
                replace(event, correlation_id="conflict"),
                ports.DuplicateReturnOutcomeEventError,
            ),
            (other, ports.ConcurrentNotificationUpdateError),
        ):
            async with r.store.session() as u:
                with pytest.raises(exc):
                    await u.return_outcomes.add(candidate)
        assert r.store.return_outcomes_by_event_id == {event.outcome_event_id: event}
        fresh = Rig(job)
        for candidate in [
            replace(event, attempt_id=ATT_2),
            replace(event, correlation_id=None),
        ]:
            async with fresh.store.session() as u:
                with pytest.raises(ports.ConcurrentNotificationUpdateError):
                    await u.return_outcomes.add(candidate)
        assert not fresh.store.return_outcomes_by_attempt_id

    asyncio.run(verify())


@pytest.mark.parametrize("mutate", [False, True])
def test_late_broker_ack_is_tolerated_but_mutated_intent_is_stale(mutate: bool) -> None:
    r = Rig()

    async def race(_: object) -> wp.TelegramSendAccepted:
        async with r.store.session() as other:
            job = await other.jobs.get_by_id(JOB_ID)
            await other.jobs.save(
                job.record_broker_delivery_acknowledgement(acknowledged_at=STARTED_1)
            )
            await other.commit()
        if mutate:
            current = r.store.by_job_id[JOB_ID]
            r.store.by_job_id[JOB_ID] = replace(
                current, intent=replace(current.intent, correlation_id="unexpected")
            )
        return wp.TelegramSendAccepted(MSG, COMPLETED_1)

    r.transport.send.side_effect = race
    if mutate:
        with pytest.raises(ports.ConcurrentNotificationUpdateError):
            r.run()
        assert r.store.by_job_id[JOB_ID].status is Outcome.IN_PROGRESS
        assert not r.store.return_outcomes_by_attempt_id
    else:
        result = r.run()
        assert result.job.has_broker_delivery_acknowledgement and result.return_outcome
        assert r.store.return_outcomes_by_attempt_id == {ATT_1: result.return_outcome}


def test_precommit_result_validation_cannot_publish_mismatched_fact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Validate that an invalid enriched result cannot reach jobs.save/add/commit.
    r = Rig()
    domain, _ = _load_return_outcomes()
    derive = domain.derive_attempt_return_outcome

    def bad(*args: object) -> object:
        return replace(derive(*args), correlation_id="wrong")

    monkeypatch.setattr(worker, "derive_attempt_return_outcome", bad)
    with pytest.raises(v.NotificationValidationError):
        r.run()
    assert r.store.by_job_id[JOB_ID].status is Outcome.IN_PROGRESS
    assert not r.store.return_outcomes_by_event_id


def test_post_terminal_broker_ack_and_replay_leave_feedback_identity_intact() -> None:
    from notification.delivery.application.acceptance import (
        NotificationDeliveryAcceptanceService,
    )

    r = Rig()
    result = r.run()
    assert result.return_outcome is not None
    service = NotificationDeliveryAcceptanceService(
        r.store.session, clock=lambda: COMPLETED_2, job_id_factory=lambda: JOB_ID
    )
    for _ in range(2):
        ack = asyncio.run(service.record_broker_acknowledgement(JOB_ID))
        assert ack.status is Outcome.ACKNOWLEDGED
        assert ack.broker_delivery_acknowledged_at == COMPLETED_2
        assert ack.attempts == result.job.attempts
        assert r.store.return_outcomes_by_attempt_id == {ATT_1: result.return_outcome}
    assert r.run().return_outcome is None and r.ids.call_count == 1


def test_competing_workers_split_one_claim_and_one_completed_fact() -> None:
    r = Rig()
    ready = asyncio.Event()
    entered = 0
    approved = r.revalidator.revalidate.return_value

    async def synchronize(_: object) -> wp.RevalidationApproved:
        nonlocal entered
        entered += 1
        if entered == 2:
            ready.set()
        await ready.wait()
        return approved

    r.revalidator.revalidate.side_effect = synchronize
    r.policy.requires_return_outcome.side_effect = [True, True]

    async def compete() -> None:
        responses = await asyncio.gather(
            r.service().process_job(JOB_ID),
            r.service().process_job(JOB_ID),
            return_exceptions=True,
        )
        assert (
            sum(
                isinstance(x, ports.ConcurrentNotificationUpdateError)
                for x in responses
            )
            == 1
        )
        (winner,) = [x for x in responses if isinstance(x, wo.ProcessDeliveryResult)]
        assert (
            winner.return_outcome is not None
            and winner.job.status is Outcome.ACKNOWLEDGED
        )
        assert r.store.return_outcomes_by_event_id == {
            winner.return_outcome.outcome_event_id: winner.return_outcome
        }

    asyncio.run(compete())
    r.transport.send.assert_awaited_once()
    r.ids.assert_called_once()


def test_revalidation_exhaustion_and_post_revalidation_expiry_have_no_feedback() -> (
    None
):
    from notification.delivery.domain.classification import RevalidationFailure

    r = Rig()
    r.policy.requires_return_outcome.side_effect = None
    r.policy.requires_return_outcome.return_value = True
    r.revalidator.revalidate.return_value = wp.RevalidationUnavailable(
        RevalidationFailure.TIMEOUT.classify()
    )
    for _ in range(20):
        result = r.run()
        assert result.return_outcome is None
        if result.kind is wo.WorkerOutcomeKind.TERMINAL_FAILURE:
            break
        assert result.kind is wo.WorkerOutcomeKind.DEFERRED and result.next_attempt_at
        r.now = result.next_attempt_at
    else:
        pytest.fail("Deferrals did not terminate")
    assert (
        result.job.attempt_count == 0
        and not r.ids.called
        and not r.transport.send.called
    )
    r = Rig()
    approval = r.revalidator.revalidate.return_value

    async def expire(_: object) -> wp.RevalidationApproved:
        r.now = EXPIRED
        return approval

    r.revalidator.revalidate.side_effect = expire
    r.bad_phase, r.bad_capability = 2, "trap"
    result = r.run()
    assert (
        result.kind is wo.WorkerOutcomeKind.TERMINAL_FAILURE
        and result.return_outcome is None
    )
    assert (
        result.job.attempt_count == 0
        and not r.ids.called
        and not r.transport.send.called
    )


def test_recoverable_retry_budget_preserves_last_attempt_status_and_unique_facts() -> (
    None
):
    r = Rig()
    r.policy.requires_return_outcome.side_effect = None
    r.policy.requires_return_outcome.return_value = True
    serial = iter(range(1000, 1200))
    r.ids.side_effect = lambda: v.ReturnOutcomeEventId(UUID(int=next(serial)))
    r.attempts.side_effect = lambda: v.DeliveryAttemptId(UUID(int=next(serial)))
    r.transport.send.return_value = wp.TelegramSendFailed(
        TelegramFailure.CONNECT_BEFORE_SEND.classify()
    )
    for _ in range(20):
        result = r.run()
        assert (
            result.return_outcome
            and result.return_outcome.outcome_status is Outcome.RECOVERABLE_FAILURE
        )
        if result.job.is_terminal:
            break
        assert result.next_attempt_at
        r.now = result.next_attempt_at
    else:
        pytest.fail("Retry budget did not terminate")
    assert result.job.terminal_reason_code == "RETRY_BUDGET_EXHAUSTED"
    assert (
        len(r.store.return_outcomes_by_event_id)
        == result.job.attempt_count
        == r.ids.call_count
    )


def test_duplicate_event_on_next_attempt_never_partially_commits_settlement() -> None:
    r = Rig()
    r.policy.requires_return_outcome.side_effect = [True, True]
    r.ids.side_effect = None
    r.ids.return_value = v.ReturnOutcomeEventId(EVENT_UUID_1)
    r.transport.send.return_value = wp.TelegramSendFailed(
        TelegramFailure.TIMEOUT_AFTER_SEND.classify()
    )
    first = r.run()
    assert first.return_outcome and first.next_attempt_at
    r.now = first.next_attempt_at
    with pytest.raises(ports.DuplicateReturnOutcomeEventError):
        r.run()
    persisted = r.store.by_job_id[JOB_ID]
    assert persisted.status is Outcome.IN_PROGRESS
    assert (
        persisted.attempts[0] == first.job.attempts[0]
        and persisted.attempts[1].attempt_id == ATT_2
    )
    assert r.store.return_outcomes_by_attempt_id == {ATT_1: first.return_outcome}
    assert r.store.return_outcomes_by_event_id == {
        first.return_outcome.outcome_event_id: first.return_outcome
    }


def test_failure_between_two_retry_saves_rolls_back_both_steps_and_fact() -> None:
    r = Rig()
    r.transport.send.return_value = wp.TelegramSendFailed(
        TelegramFailure.CONNECT_BEFORE_SEND.classify()
    )
    saves = 0

    async def interrupt_second_save() -> None:
        nonlocal saves
        if r.sessions == 3:
            saves += 1
            if saves == 2:
                raise RuntimeError("interrupted between two saves")

    r.store.before_save = interrupt_second_save
    with pytest.raises(RuntimeError, match="between two saves"):
        r.run()
    assert saves == 2
    assert r.store.by_job_id[JOB_ID].status is Outcome.IN_PROGRESS
    assert (
        not r.store.return_outcomes_by_event_id
        and not r.store.return_outcomes_by_attempt_id
    )


def test_after_commit_interruption_retry_replay_preserves_id_and_schedule() -> None:
    r = Rig()
    r.transport.send.return_value = wp.TelegramSendFailed(
        TelegramFailure.TIMEOUT_AFTER_SEND.classify()
    )

    async def lost_response() -> None:
        if r.sessions == 3:
            raise RuntimeError("lost commit response")

    r.store.after_commit = lost_response
    with pytest.raises(RuntimeError, match="lost commit response"):
        r.run()
    before = r.store.return_outcomes_by_event_id.copy()
    job = r.store.by_job_id[JOB_ID]
    result = r.run()
    assert result.job == job and result.kind is wo.WorkerOutcomeKind.NOT_DUE_YET
    assert (
        result.return_outcome is None and r.store.return_outcomes_by_event_id == before
    )
    assert (
        len(before) == 1 and r.ids.call_count == 1 and r.transport.send.await_count == 1
    )
