"""Exercise reconciliation as the external dispatch authority."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TypedDict, Unpack
from uuid import UUID

import pytest

from notification.publication.domain import association as a
from notification.publication.domain.evidence import Health
from notification.publication.domain.operations import (
    PlannedStepSpec,
)
from notification.publication.domain.reconciliation import (
    DiscussionAuthorization,
    DispatchTarget,
    PublicationRecord,
    ReconciliationPlan,
)
from notification.publication.domain.reconciliation import Disposition as Disp
from notification.publication.domain.values import (
    AuthoritativeDecisionUnavailable,
    AuthoritativePublicationRevalidation,
    PublicationListingId,
    PublicationStateError,
    PublicationTriggerEvent,
    PublicationTriggerKind,
    PublicationValidationError,
)
from notification.publication.domain.values import (
    AuthoritativePublicationDecision as Auth,
)

T = datetime(2026, 1, 1, tzinfo=UTC)
L = PublicationListingId(UUID(int=1))
D = a.TrustedPublicationDestination(a.TelegramChatId(-100), a.TelegramChatId(-200))
P = a.ChannelPostIdentity(D.channel_chat, a.TelegramChannelMessageId(31))
THREAD = a.DiscussionThreadIdentity(
    P, a.TelegramChatId(-200), a.TelegramChannelMessageId(32)
)
CREATE, UPDATE, COMMENT, PIN = tuple(a.StepKind)
S = a.StepState


class OutcomeFields(TypedDict, total=False):
    acknowledged_channel_post: a.ChannelPostIdentity
    acknowledged_comment: a.StatusCommentIdentity
    acknowledged_pin_target: a.StatusCommentIdentity
    error_code: str


def available(n: int = 7) -> Auth:
    return Auth.available(L, content_version=n)


def op_id(n: int) -> a.PublicationOperationId:
    return a.PublicationOperationId(UUID(int=n))


def specs(n: int, kinds: tuple[a.StepKind, ...]) -> tuple[PlannedStepSpec, ...]:
    return tuple(
        PlannedStepSpec(a.PublicationStepId(UUID(int=n + i + 1)), k)
        for i, k in enumerate(kinds)
    )


DEFAULT_AUTH = available()


def plan(
    record: PublicationRecord,
    n: int = 10,
    auth: AuthoritativePublicationRevalidation = DEFAULT_AUTH,
    kinds: tuple[a.StepKind, ...] = (CREATE,),
) -> ReconciliationPlan:
    return record.plan_reconciliation(
        authoritative=auth, operation_id=op_id(n), step_specs=specs(n, kinds), now=T
    )


def empty() -> PublicationRecord:
    return PublicationRecord.empty(L, destination=D)


def test_reconcile_precedence_and_noop() -> None:
    new = empty()
    assert plan(new, auth=Auth.deleted(L)).disposition is Disp.NO_OP
    p = plan(new)
    assert (
        p.disposition is Disp.STARTED_NEW_OPERATION and p.executable == p.record.active
    )
    assert p.executable is not None
    assert p.executable.operation_id == op_id(10)
    repeated = plan(p.record, 20)
    assert (
        repeated.disposition is Disp.REUSED_ACTIVE_OPERATION
        and repeated.record == p.record
    )
    deferred = plan(p.record, auth=AuthoritativeDecisionUnavailable(L, "down"))
    assert (
        deferred.disposition is Disp.DEFERRED_AUTHORITATIVE_UNAVAILABLE
        and deferred.record is p.record
    )
    obsolete = plan(p.record, auth=Auth.deleted(L))
    assert obsolete.disposition is Disp.NO_OP and obsolete.retired == p.executable
    superseded = plan(p.record, 30, available(8))
    assert superseded.disposition is Disp.SUPERSEDED_ACTIVE_OPERATION
    assert superseded.executable is not None
    assert (
        superseded.retired == p.executable
        and superseded.executable.target_content_version == 8
    )


def test_stale_trigger_cannot_restore_previous_version_or_replace_current_bindings() -> (
    None
):
    record = plan(empty(), auth=available(8)).record
    current = record.active
    again = record.plan_reconciliation(
        authoritative=available(8),
        operation_id=op_id(30),
        step_specs=specs(30, (CREATE,)),
        now=T,
        trigger=PublicationTriggerEvent(
            L, PublicationTriggerKind.LISTING_MODERATION_APPROVED, 7, True
        ),
    )
    assert again.decision.stale_trigger_observed and again.executable == current
    with pytest.raises((PublicationValidationError, PublicationStateError)):
        record.plan_reconciliation(
            authoritative=available(8),
            operation_id=op_id(30),
            step_specs=specs(30, (CREATE,)),
            now=T - timedelta(seconds=1),
        )


@pytest.mark.parametrize("number", [1, 9, 10, 11])
def test_pretransition_collisions(number: int) -> None:
    record = plan(empty()).record
    with pytest.raises((PublicationValidationError, PublicationStateError)):
        plan(record, number, available(8))
    assert record.active is not None
    assert record.active.operation_id == op_id(10)


def test_wrong_listing_on_empty_record() -> None:
    with pytest.raises(PublicationValidationError):
        plan(empty(), auth=Auth.deleted(PublicationListingId(UUID(int=2))))


def started_update() -> PublicationRecord:
    initial = plan(empty()).executable
    assert initial is not None
    step = initial.steps[0].spec
    started = initial._mark_step_dispatched(step.step_id, CREATE, T)
    created = started.apply_outcome(
        a.StepOutcomeRecord(
            step.step_id, CREATE, 1, S.ACKNOWLEDGED, T, acknowledged_channel_post=P
        )
    )
    record = PublicationRecord(
        L, D, retained=(created,), completion_count=1, last_reconciled_at=T
    )
    return plan(record, 20, available(8), (UPDATE, COMMENT, PIN)).record


def dispatch(
    record: PublicationRecord,
    i: int,
    auth: Auth,
    *,
    target: DispatchTarget | None = None,
    authorization: DiscussionAuthorization | None = None,
) -> PublicationRecord:
    op = record.active
    assert op is not None
    spec = op.steps[i].spec
    return record.mark_step_dispatched(
        op.operation_id,
        spec.step_id,
        spec.step_kind,
        authoritative=auth,
        at=T,
        target=target,
        authorization=authorization,
    )


def test_trusted_dispatch_and_evidence_barriers() -> None:

    record = started_update()
    with pytest.raises(PublicationStateError):
        dispatch(record, 0, available(9))
    with pytest.raises(PublicationStateError):
        dispatch(record, 1, available(8))
    record = record.bind_discussion_thread(THREAD)
    assert record.bind_discussion_thread(THREAD) is record
    with pytest.raises(PublicationStateError):
        record.bind_discussion_thread(
            replace(THREAD, root_message_id=a.TelegramChannelMessageId(888))
        )
    with pytest.raises(PublicationStateError):
        dispatch(record, 1, available(8))
    with pytest.raises(PublicationStateError):
        dispatch(record, 0, available(8), target=THREAD)
    record = dispatch(record, 0, available(8), target=P)
    assert (
        plan(record, 30, available(9), (UPDATE,)).disposition
        is Disp.AWAITING_IN_FLIGHT_OUTCOME
    )
    record = dispatch(
        record, 1, available(8), authorization=DiscussionAuthorization(COMMENT, THREAD)
    )
    assert record.active is not None
    assert record.active.steps[1].state is S.IN_PROGRESS
    with pytest.raises(PublicationStateError):
        dispatch(
            record,
            2,
            available(8),
            authorization=DiscussionAuthorization(COMMENT, THREAD),
        )


def test_trusted_limitation_is_not_a_dispatch() -> None:
    record = started_update()
    op = record.active
    assert op is not None
    evidence = a.CapabilityLimitation(
        op.operation_id, op.steps[1].spec.step_id, COMMENT, T, "not_supported"
    )
    changed = record.record_capability_limitation(evidence)
    assert changed.active is not None
    assert changed.active.steps[1].attempt_number == 0
    assert changed.active.steps[1].state is S.UNSUPPORTED
    assert changed.record_capability_limitation(evidence) is changed


def outcome(
    record: PublicationRecord,
    i: int,
    state: a.StepState = S.ACKNOWLEDGED,
    **fields: Unpack[OutcomeFields],
) -> a.StepOutcomeRecord:
    op = record.active
    assert op is not None
    step = op.steps[i]
    if state is not S.ACKNOWLEDGED:
        fields.setdefault("error_code", "attempt_failure")
    return a.StepOutcomeRecord(
        step.spec.step_id, step.spec.step_kind, step.attempt_number, state, T, **fields
    )


@pytest.mark.parametrize(
    "auth",
    [
        Auth.unavailable(L, content_version=7),
        Auth.restricted_hidden(L, content_version=7),
        Auth.deleted(L),
        available(8),
    ],
)
def test_late_initial_ack_establishes_association_before_current_reconciliation(
    auth: Auth,
) -> None:
    record = dispatch(plan(empty()).record, 0, available())
    assert record.active is not None
    old = record.active.operation_id
    assert plan(record, 20, auth, (UPDATE,)).record is record
    ack = outcome(record, 0, acknowledged_channel_post=P)
    complete = record.record_step_outcome(old, ack)
    assert (
        complete.active is None
        and complete.channel_post == P
        and complete.completion_count == 1
    )
    assert complete.record_step_outcome(old, ack) is complete
    assert plan(complete, 20, auth, (UPDATE,)).disposition is Disp.STARTED_NEW_OPERATION


def test_evicted_ack_never_completes_new_deletion_even_at_equal_timestamps() -> None:
    rec = started_update()
    # Discard the pending three-step refresh, start a different current target.
    rec = plan(rec, 30, available(9), (UPDATE,)).record
    a1 = dispatch(rec, 0, available(9))
    first = outcome(a1, 0)
    rec = a1.record_step_outcome(op_id(30), first)
    b = dispatch(plan(rec, 40, available(10), (UPDATE,)).record, 0, available(10))
    second = outcome(b, 0)
    rec = b.record_step_outcome(op_id(40), second)
    assert all(o.operation_id != op_id(30) for o in rec.retained)
    c = dispatch(plan(rec, 50, Auth.deleted(L), (UPDATE,)).record, 0, Auth.deleted(L))
    last = outcome(c, 0)
    for oid, invalid in (
        (30, first),
        (50, first),
        (30, last),
        (80, last),
        (40, replace(second, attempt_number=2)),
    ):
        for method in (c.resolve_unknown_step, c.record_step_outcome):
            with pytest.raises(PublicationStateError):
                method(op_id(oid), invalid)
    assert c.record_step_outcome(op_id(40), second) is c
    assert c.active is not None and c.representation is not None
    assert (
        c.active.has_in_flight_step
        and c.representation.synchronized_content_version == 10
        and c.channel_post == P
    )
    done = c.record_step_outcome(op_id(50), last)
    assert done.representation is not None
    assert done.representation.status.value == "deleted" and done.channel_post == P


def test_unknown_requires_explicit_correlated_resolution() -> None:
    pending = dispatch(plan(empty()).record, 0, available())
    assert pending.active is not None
    uid = pending.active.operation_id
    unknown = outcome(pending, 0, S.UNKNOWN)
    blocked = pending.record_step_outcome(uid, unknown)
    assert (
        plan(blocked, 20, Auth.deleted(L), (UPDATE,)).disposition
        is Disp.BLOCKED_BY_AMBIGUOUS_OUTCOME
    )
    with pytest.raises(PublicationStateError):
        dispatch(blocked, 0, available())
    ack = outcome(blocked, 0, acknowledged_channel_post=P)
    with pytest.raises(PublicationStateError):
        blocked.record_step_outcome(uid, ack)
    assert blocked.resolve_unknown_step(uid, ack).completion_count == 1


def test_wrong_channel_evidence_rejected_without_mutation() -> None:
    pending = dispatch(plan(empty()).record, 0, available())
    wrong = replace(P, channel_chat=a.TelegramChatId(-999))
    with pytest.raises(PublicationStateError):
        pending.record_step_outcome(
            op_id(10), outcome(pending, 0, acknowledged_channel_post=wrong)
        )
    assert pending.active is not None
    assert pending.channel_post is None and pending.active.has_in_flight_step


def test_result_rejects_noncanonical_executable_and_retired_complete() -> None:
    p = plan(empty())
    with pytest.raises(PublicationValidationError):
        replace(p, executable="not-an-operation")
    done = started_update()
    p2 = plan(done, 30, available(9), (UPDATE,))
    with pytest.raises(PublicationValidationError):
        replace(p2, retired=done.retained[0])


def test_pending_regressive_refresh_reconstruction() -> None:
    current = started_update()
    assert current.active is not None
    with pytest.raises(PublicationValidationError):
        replace(current, active=replace(current.active, target_content_version=6))


def complete_step(
    rec: PublicationRecord,
    i: int,
    auth: Auth,
    state: a.StepState = S.ACKNOWLEDGED,
    **fields: Unpack[OutcomeFields],
) -> PublicationRecord:
    assert rec.active
    kind = rec.active.steps[i].spec.step_kind
    permission = None
    if kind is COMMENT:
        permission = DiscussionAuthorization(COMMENT, THREAD)
    if kind is PIN:
        previous = rec.active.steps[1].outcome
        assert previous and previous.acknowledged_comment
        permission = DiscussionAuthorization(PIN, previous.acknowledged_comment)
    started = dispatch(rec, i, auth, authorization=permission)
    assert started.active
    return started.record_step_outcome(
        started.active.operation_id, outcome(started, i, state, **fields)
    )


def limit(rec: PublicationRecord, i: int) -> PublicationRecord:
    assert rec.active
    step = rec.active.steps[i].spec
    return rec.record_capability_limitation(
        a.CapabilityLimitation(
            rec.active.operation_id, step.step_id, step.step_kind, T, "unsupported"
        )
    )


def test_restriction_retired_for_ordinary_unavailability_and_later_refresh() -> None:
    rec = started_update().bind_discussion_thread(THREAD)
    restricted = Auth.restricted_hidden(L, content_version=7)
    rec = plan(rec, 30, restricted, (UPDATE, COMMENT)).record
    rec = complete_step(rec, 0, restricted)
    rec = limit(rec, 1)
    assert rec.active and rec.health is Health.UNRESOLVED_LIMITATION
    assert rec.representation and rec.representation.status.value == "restricted_hidden"
    again = plan(rec, 40, restricted, (UPDATE,))
    assert again.disposition is Disp.REUSED_ACTIVE_OPERATION
    ordinary = Auth.unavailable(L, content_version=7)
    result = plan(rec, 40, ordinary, (UPDATE,))
    assert result.disposition is Disp.NO_OP and result.retired == rec.active
    rec = result.record
    assert rec.active is None and rec.channel_post == P and rec.completion_count == 1
    assert rec.representation and rec.representation.synchronized_content_version == 7
    assert rec.health is Health.UNRESOLVED_LIMITATION
    assert (COMMENT, S.UNSUPPORTED, 1) in rec.occurrences
    assert plan(rec, 50, ordinary, (UPDATE,)).record is rec
    rec = complete_step(plan(rec, 50, available(8), (UPDATE,)).record, 0, available(8))
    assert rec.health is Health.UNRESOLVED_LIMITATION and rec.completion_count == 2


def test_pin_history_and_update_without_comment() -> None:
    rec = started_update().bind_discussion_thread(THREAD)
    c1 = a.StatusCommentIdentity(THREAD, a.TelegramChannelMessageId(101))
    c2 = replace(c1, message_id=a.TelegramChannelMessageId(102))
    rec = complete_step(rec, 0, available(8))
    rec = complete_step(rec, 1, available(8), acknowledged_comment=c1)
    with pytest.raises(PublicationStateError):
        dispatch(rec, 2, available(8), authorization=DiscussionAuthorization(PIN, c2))
    rec = complete_step(rec, 2, available(8), acknowledged_pin_target=c1)
    assert rec.latest_comment == c1 and rec.pinned_comment == c1
    rec = plan(rec, 30, available(9), (UPDATE, COMMENT, PIN)).record
    rec = complete_step(rec, 0, available(9))
    rec = complete_step(rec, 1, available(9), acknowledged_comment=c2)
    rec = limit(rec, 2)
    assert rec.latest_comment == c2 and rec.pinned_comment == c1
    rec = plan(rec, 40, available(10), (UPDATE,)).record
    rec = complete_step(rec, 0, available(10))
    assert rec.latest_comment == c2 and rec.pinned_comment == c1
    assert rec.health is Health.UNRESOLVED_LIMITATION and replace(rec) == rec


def test_independent_dual_witnesses_and_compaction() -> None:
    rec = started_update().bind_discussion_thread(THREAD)
    rec = complete_step(rec, 0, available(8))
    rec = complete_step(rec, 1, available(8), S.RECOVERABLE_FAILURE)
    assert rec.active
    original = rec.active.steps[1].outcome
    rec = limit(rec, 1)
    assert rec.active and rec.active.steps[1].outcome == original
    assert (
        original and rec.record_step_outcome(rec.active.operation_id, original) is rec
    )
    a1 = rec.active
    p = plan(rec, 30, available(9), (UPDATE, COMMENT))
    assert p.retired == a1
    rec = complete_step(p.record, 0, available(9))
    rec = complete_step(rec, 1, available(9), S.RECOVERABLE_FAILURE)
    b = rec.active
    rec = plan(rec, 40, available(10), (UPDATE, COMMENT)).record
    assert a1 in rec.retained and b in rec.retained
    rec = complete_step(rec, 0, available(10))
    rec = limit(rec, 1)
    c = rec.active
    rec = plan(rec, 50, available(11), (UPDATE,)).record
    assert a1 not in rec.retained and b in rec.retained and c in rec.retained
    assert (COMMENT, S.RECOVERABLE_FAILURE, 2) in rec.occurrences
    assert (COMMENT, S.UNSUPPORTED, 2) in rec.occurrences
    rec = complete_step(rec, 0, available(11))
    for n in range(12, 40):
        rec = plan(rec, n * 100, available(n), (UPDATE, COMMENT)).record
        rec = complete_step(rec, 0, available(n))
        rec = complete_step(rec, 1, available(n), S.PERMANENT_FAILURE)
    rec = complete_step(
        plan(rec, 5000, available(40), (UPDATE,)).record, 0, available(40)
    )
    assert (
        len(rec.retained) <= 18
        and (COMMENT, S.PERMANENT_FAILURE, 28) in rec.occurrences
    )
    assert rec.health is Health.UNRESOLVED_FAILURE and replace(rec) == rec
    assert plan(rec, 5010, available(40), (UPDATE,)).record is rec


def test_two_unknown_siblings_block_even_equal_time_and_resolve_independently() -> None:
    rec = started_update().bind_discussion_thread(THREAD)
    rec = dispatch(rec, 0, available(8))
    rec = dispatch(
        rec, 1, available(8), authorization=DiscussionAuthorization(COMMENT, THREAD)
    )
    rec = rec.record_step_outcome(op_id(20), outcome(rec, 1, S.UNKNOWN))
    rec = rec.record_step_outcome(op_id(20), outcome(rec, 0, S.UNKNOWN))
    assert rec.health is Health.AMBIGUOUS_RECOVERY_REQUIRED
    rec = rec.resolve_unknown_step(op_id(20), outcome(rec, 0))
    assert rec.health is Health.AMBIGUOUS_RECOVERY_REQUIRED
    assert (
        plan(rec, 30, available(9), (UPDATE,)).disposition
        is Disp.BLOCKED_BY_AMBIGUOUS_OUTCOME
    )
    with pytest.raises(PublicationStateError):
        rec.mark_step_dispatched(
            op_id(20),
            specs(20, (UPDATE, COMMENT, PIN))[2].step_id,
            PIN,
            authoritative=available(8),
            at=T,
        )
    rec = rec.resolve_unknown_step(op_id(20), outcome(rec, 1, S.RECOVERABLE_FAILURE))
    rec = dispatch(
        rec, 1, available(8), authorization=DiscussionAuthorization(COMMENT, THREAD)
    )
    assert rec.active and rec.active.steps[1].attempt_number == 2
    with pytest.raises(PublicationStateError):
        rec.record_step_outcome(
            op_id(20), replace(outcome(rec, 1, S.RECOVERABLE_FAILURE), attempt_number=1)
        )


@pytest.mark.parametrize("kind_index", [0, 1, 2])
@pytest.mark.parametrize(
    "state", [S.PERMANENT_FAILURE, S.UNSUPPORTED, S.RECOVERABLE_FAILURE]
)
def test_failure_categories_across_update_steps(
    kind_index: int, state: a.StepState
) -> None:
    rec = started_update().bind_discussion_thread(THREAD)
    if kind_index == 2:
        rec = complete_step(
            rec,
            1,
            available(8),
            acknowledged_comment=a.StatusCommentIdentity(
                THREAD, a.TelegramChannelMessageId(103)
            ),
        )
    rec = complete_step(rec, kind_index, available(8), state)
    assert rec.active and rec.active.steps[kind_index].state is state
    archived = plan(rec, 30, available(9), (UPDATE,)).record
    assert (
        rec.active.steps[kind_index].spec.step_kind,
        state,
        1,
    ) in archived.occurrences


def test_isolated_imports() -> None:
    import subprocess
    import sys

    command = """import sys
import notification.publication.domain.evidence
import notification.publication.domain.reconciliation
assert not {n.split('.')[0] for n in sys.modules} - sys.stdlib_module_names - {'notification','__main__'}
"""
    subprocess.run([sys.executable, "-I", "-B", "-c", command], check=True)


def test_retired_result_cannot_mask_unstored_acknowledgement() -> None:
    rec = started_update()
    rec = complete_step(rec, 0, available(8))
    new = plan(rec, 30, available(9), (UPDATE,))
    assert new.retired and new.retired in new.record.retained
    with pytest.raises(PublicationValidationError):
        replace(new, retired=replace(new.retired, operation_id=op_id(9000)))


@pytest.mark.parametrize("oid", [10, 11, 20, 21, 22, 23])
def test_candidate_collisions_against_retained_and_active_roles(oid: int) -> None:
    rec = started_update()
    with pytest.raises(PublicationValidationError):
        plan(rec, oid, available(9), (UPDATE,))
    with pytest.raises(PublicationValidationError):
        rec.plan_reconciliation(
            authoritative=available(9),
            operation_id=op_id(9000),
            step_specs=(PlannedStepSpec(a.PublicationStepId(UUID(int=oid)), UPDATE),),
            now=T,
        )


def test_actual_timestamp_guard_after_attempt_and_wrong_destination() -> None:
    rec = started_update()
    assert rec.active
    step = rec.active.steps[0].spec
    changed = rec.mark_step_dispatched(
        rec.active.operation_id,
        step.step_id,
        UPDATE,
        authoritative=available(8),
        at=T + timedelta(seconds=1),
    )
    with pytest.raises(PublicationStateError):
        plan(changed, 30, available(9), (UPDATE,))
    with pytest.raises(PublicationValidationError):
        rec.plan_reconciliation(
            authoritative=available(9),
            operation_id=op_id(30),
            step_specs=specs(30, (UPDATE,)),
            now=T,
            destination=replace(D, channel_chat=a.TelegramChatId(-999)),
        )
    assert (
        rec.plan_reconciliation(
            authoritative=available(8),
            operation_id=op_id(30),
            step_specs=specs(30, (UPDATE,)),
            now=T,
            destination=D,
        ).record
        == rec
    )


def test_missing_or_mismatched_target_and_wrong_channel_permission() -> None:
    with pytest.raises(PublicationStateError):
        empty().bind_discussion_thread(THREAD)
    rec = started_update()
    with pytest.raises(PublicationStateError):
        rec.bind_discussion_thread(
            replace(THREAD, discussion_chat=a.TelegramChatId(-999))
        )
    with pytest.raises(PublicationStateError):
        dispatch(
            rec, 0, available(8), authorization=DiscussionAuthorization(COMMENT, THREAD)
        )
    with pytest.raises(PublicationValidationError):
        DiscussionAuthorization(UPDATE, THREAD)
    rec = rec.bind_discussion_thread(THREAD)
    assert rec.latest_comment is None and rec.pinned_comment is None


@pytest.mark.parametrize("kind_index", [0, 1, 2])
def test_explicit_unsupported_without_attempt(kind_index: int) -> None:
    rec = started_update().bind_discussion_thread(THREAD)
    if kind_index == 2:
        rec = complete_step(
            rec,
            1,
            available(8),
            acknowledged_comment=a.StatusCommentIdentity(
                THREAD, a.TelegramChannelMessageId(888)
            ),
        )
    rec = limit(rec, kind_index)
    assert rec.active and rec.active.steps[kind_index].attempt_number == 0
    assert rec.active.steps[kind_index].state is S.UNSUPPORTED
    assert rec.health is Health.UNRESOLVED_LIMITATION


def test_forged_wrong_thread_comment_and_mismatched_pin() -> None:
    rec = started_update().bind_discussion_thread(THREAD)
    rec = complete_step(rec, 0, available(8))
    rec = dispatch(
        rec, 1, available(8), authorization=DiscussionAuthorization(COMMENT, THREAD)
    )
    wrong = a.StatusCommentIdentity(
        replace(THREAD, root_message_id=a.TelegramChannelMessageId(800)),
        a.TelegramChannelMessageId(801),
    )
    with pytest.raises(PublicationStateError):
        rec.record_step_outcome(op_id(20), outcome(rec, 1, acknowledged_comment=wrong))
    c = a.StatusCommentIdentity(THREAD, a.TelegramChannelMessageId(900))
    rec = rec.record_step_outcome(op_id(20), outcome(rec, 1, acknowledged_comment=c))
    rec = dispatch(rec, 2, available(8), authorization=DiscussionAuthorization(PIN, c))
    with pytest.raises(PublicationStateError):
        rec.record_step_outcome(
            op_id(20),
            outcome(
                rec,
                2,
                acknowledged_pin_target=replace(
                    c, message_id=a.TelegramChannelMessageId(901)
                ),
            ),
        )
    assert (
        rec.record_step_outcome(
            op_id(20), outcome(rec, 2, acknowledged_pin_target=c)
        ).completion_count
        == 2
    )


def test_noop_cannot_retain_obsolete_active_execution() -> None:
    obsolete = plan(empty()).record
    good = plan(empty(), auth=Auth.deleted(L))
    with pytest.raises(PublicationValidationError):
        replace(good, record=obsolete)


def test_supersession_cannot_retire_matching_operation() -> None:
    old = started_update()
    newer = plan(old, 30, available(9), (UPDATE,))
    assert newer.retired
    matching = replace(newer.retired, target_content_version=9)
    with pytest.raises(PublicationValidationError):
        replace(newer, retired=matching)


def test_retirement_cannot_collide_with_retained_step() -> None:
    old = started_update()
    newer = plan(old, 30, available(9), (UPDATE,))
    assert newer.retired
    collision = replace(newer.retired, operation_id=op_id(11))
    with pytest.raises(PublicationValidationError):
        replace(newer, retired=collision)


def test_decision_cannot_claim_synchronized_for_empty_record() -> None:
    established = started_update()
    same = plan(established, 30, available(7), (UPDATE,))
    assert same.record.active is None
    with pytest.raises(PublicationValidationError):
        replace(same, record=empty(), retired=None)


def test_evicted_result_recovery_requires_true_unknown_and_preserves_state() -> None:
    rec = started_update()
    first = complete_step(
        plan(rec, 30, available(9), (UPDATE,)).record, 0, available(9)
    )
    assert first.last_finalized
    stale = first.last_finalized.steps[0].outcome
    assert stale
    rec = complete_step(
        plan(first, 40, available(10), (UPDATE,)).record, 0, available(10)
    )
    assert all(o.operation_id != op_id(30) for o in rec.retained)
    pending = dispatch(
        plan(rec, 50, Auth.deleted(L), (UPDATE,)).record, 0, Auth.deleted(L)
    )
    ambiguous = pending.record_step_outcome(op_id(50), outcome(pending, 0, S.UNKNOWN))
    assert ambiguous.active and ambiguous.active.has_unknown_outcome
    known = outcome(ambiguous, 0)
    snapshot = replace(ambiguous)
    for oid, bad in ((30, stale), (50, stale), (30, known), (80, known)):
        with pytest.raises(PublicationStateError):
            ambiguous.resolve_unknown_step(op_id(oid), bad)
        assert ambiguous == snapshot
    assert ambiguous.resolve_unknown_step(op_id(50), known).active is None


def test_pin_fully_authorized_but_blocked_by_sibling_unknown() -> None:
    rec = started_update().bind_discussion_thread(THREAD)
    rec = dispatch(rec, 0, available(8))
    comment = a.StatusCommentIdentity(THREAD, a.TelegramChannelMessageId(202))
    rec = complete_step(rec, 1, available(8), acknowledged_comment=comment)
    permission = DiscussionAuthorization(PIN, comment)
    authorized = dispatch(
        rec, 2, available(8), target=comment, authorization=permission
    )
    assert authorized.active
    assert authorized.active.steps[2].state is S.IN_PROGRESS
    assert authorized.active.steps[2].attempt_number == 1
    unknown = rec.record_step_outcome(op_id(20), outcome(rec, 0, S.UNKNOWN))
    snapshot = replace(unknown)
    with pytest.raises(PublicationStateError, match="Step cannot enter progress"):
        dispatch(unknown, 2, available(8), target=comment, authorization=permission)
    assert unknown == snapshot
    resolved = unknown.resolve_unknown_step(op_id(20), outcome(unknown, 0))
    authorized_after = dispatch(
        resolved, 2, available(8), target=comment, authorization=permission
    )
    assert authorized_after.active
    assert authorized_after.active.steps[2].state is S.IN_PROGRESS
    assert authorized_after.active.steps[2].attempt_number == 1


@pytest.mark.parametrize(
    "auth",
    [
        Auth.unavailable(L, content_version=7),
        Auth.restricted_hidden(L, content_version=7),
        Auth.deleted(L),
    ],
)
def test_late_confirmed_initial_failure_after_authoritative_change(auth: Auth) -> None:
    record = dispatch(plan(empty()).record, 0, available())
    waiting = plan(record, 20, auth, (CREATE,))
    assert waiting.disposition is Disp.AWAITING_IN_FLIGHT_OUTCOME
    failure = outcome(record, 0, S.PERMANENT_FAILURE)
    confirmed = record.record_step_outcome(op_id(10), failure)
    archived = plan(confirmed, 20, auth, (CREATE,))
    assert archived.disposition is Disp.NO_OP and archived.retired == confirmed.active
    assert archived.record.active is None and archived.record.channel_post is None
    assert archived.record.health is Health.UNRESOLVED_FAILURE
    assert archived.record.completion_count == 0


def test_new_candidate_must_start_at_exact_reconciliation_time() -> None:
    result = plan(empty())
    with pytest.raises(PublicationValidationError):
        replace(
            result,
            record=replace(result.record, last_reconciled_at=T + timedelta(seconds=1)),
        )


def test_witnessless_retirement_must_fit_predecessor_history() -> None:
    result = plan(started_update(), 30, available(9), (UPDATE,))
    assert result.retired
    before = T - timedelta(seconds=1)
    forged = replace(result.retired, created_at=before)
    with pytest.raises(PublicationValidationError):
        replace(result, retired=forged)


def test_witnessless_retirement_cannot_follow_deletion() -> None:
    old = started_update()
    assert old.active
    deletion = plan(old, 30, Auth.deleted(L), (UPDATE,))
    completed = complete_step(deletion.record, 0, Auth.deleted(L))
    noop = plan(completed, 40, Auth.deleted(L), (UPDATE,))
    with pytest.raises(PublicationValidationError):
        replace(noop, retired=old.active)


def deletion_after_eviction() -> tuple[
    PublicationRecord, a.StepOutcomeRecord, a.StepOutcomeRecord
]:
    rec = complete_step(
        plan(empty()).record, 0, available(), acknowledged_channel_post=P
    )
    rec = rec.bind_discussion_thread(THREAD)
    first, last = None, None
    for oid, version in ((20, 8), (30, 9)):
        auth = available(version)
        rec = complete_step(plan(rec, oid, auth, (UPDATE,)).record, 0, auth)
        assert rec.last_finalized
        if version == 8:
            first = rec.last_finalized.steps[0].outcome
        else:
            last = rec.last_finalized.steps[0].outcome
    assert first and last and rec.last_finalized
    assert all(op.operation_id != op_id(20) for op in rec.retained)
    assert rec.last_finalized.operation_id == op_id(30) and rec.active is None
    assert rec.channel_post == P and rec.representation
    assert rec.representation.synchronized_content_version == 9
    assert rec.representation.status.value == "available" and rec.completion_count == 3
    c = plan(rec, 40, Auth.deleted(L), (UPDATE,)).record
    return dispatch(c, 0, Auth.deleted(L), target=P), first, last


def assert_completed_deletion(rec: PublicationRecord, ack: a.StepOutcomeRecord) -> None:
    assert rec.active is None and rec.representation and rec.last_finalized
    assert rec.representation.status.value == "deleted"
    assert rec.representation.synchronized_content_version == 9
    assert rec.channel_post == P and rec.thread == THREAD and rec.completion_count == 4
    assert rec.last_finalized.operation_id == op_id(40)
    assert rec.last_finalized.steps[0].outcome == ack
    assert rec.record_step_outcome(op_id(40), ack) is rec
    assert rec.resolve_unknown_step(op_id(40), ack) is rec


@pytest.mark.parametrize("unknown", [False, True])
@pytest.mark.parametrize("retry", [False, True])
def test_eviction_and_real_attempt_correlation(unknown: bool, retry: bool) -> None:
    rec, first, last = deletion_after_eviction()
    uid = op_id(40)
    assert rec.active and rec.active.steps[0].attempt_number == 1
    if retry:
        failure = outcome(rec, 0, S.RECOVERABLE_FAILURE)
        rec = rec.record_step_outcome(uid, failure)
        assert rec.active and rec.active.steps[0].outcome == failure
        assert rec.active.steps[0].state is S.RECOVERABLE_FAILURE
        assert (
            rec.completion_count == 3 and rec.record_step_outcome(uid, failure) is rec
        )
        rec = dispatch(rec, 0, Auth.deleted(L), target=P)
    ack = outcome(rec, 0)
    assert rec.active and rec.active.steps[0].state is S.IN_PROGRESS
    assert rec.active.steps[0].outcome is None and ack.attempt_number == 1 + retry
    assert replace(first, step_id=ack.step_id, attempt_number=ack.attempt_number) == ack
    wrong_attempts = (1, 3) if retry else (2,)
    invalid = [
        (20, first),
        (40, first),
        (20, ack),
        (80, ack),
        (30, replace(last, attempt_number=2)),
        (40, replace(ack, step_kind=CREATE, acknowledged_channel_post=P)),
    ]
    invalid.extend((40, replace(ack, attempt_number=n)) for n in wrong_attempts)
    uncertain = outcome(rec, 0, S.UNKNOWN)
    if unknown:
        rec = rec.record_step_outcome(uid, uncertain)
        assert rec.record_step_outcome(uid, uncertain) is rec
        assert rec.health is Health.AMBIGUOUS_RECOVERY_REQUIRED
        assert rec.active and rec.active.steps[0].outcome == uncertain
        competing = plan(rec, 50, available(10), (UPDATE,))
        assert competing.disposition is Disp.BLOCKED_BY_AMBIGUOUS_OUTCOME
        assert competing.record is rec
        snapshot = replace(rec)
        with pytest.raises(PublicationStateError):
            dispatch(rec, 0, Auth.deleted(L), target=P)
        assert rec == snapshot
        with pytest.raises(PublicationStateError):
            rec.record_step_outcome(uid, ack)
        assert rec == snapshot
        invalid.append((40, uncertain))
    record = rec.resolve_unknown_step if unknown else rec.record_step_outcome
    snapshot = replace(rec)
    assert record(op_id(30), last) is rec
    for n, wrong in invalid:
        with pytest.raises(PublicationStateError):
            record(op_id(n), wrong)
        assert rec == snapshot and rec.last_finalized and rec.representation
        assert (
            rec.completion_count == 3 and rec.channel_post == P and rec.thread == THREAD
        )
        assert rec.representation.synchronized_content_version == 9
        assert rec.representation.status.value == "available"
        assert rec.last_finalized.operation_id == op_id(30)
        assert rec.active and rec.active.steps[0].outcome == (
            uncertain if unknown else None
        )
    completed = record(uid, ack)
    assert_completed_deletion(completed, ack)
    after = replace(completed)
    for n in wrong_attempts:
        wrong = replace(ack, attempt_number=n)
        with pytest.raises(PublicationStateError):
            completed.record_step_outcome(uid, wrong)
        assert completed == after


def test_late_confirmed_initial_failure_after_newer_eligible_version() -> None:
    pending = dispatch(plan(empty()).record, 0, available())
    waiting = plan(pending, 20, available(8))
    assert (
        waiting.disposition is Disp.AWAITING_IN_FLIGHT_OUTCOME
        and waiting.record is pending
    )
    failure = outcome(pending, 0, S.PERMANENT_FAILURE)
    old = pending.record_step_outcome(op_id(10), failure)
    assert old.record_step_outcome(op_id(10), failure) is old
    revised = plan(old, 20, available(8))
    assert revised.disposition is Disp.SUPERSEDED_ACTIVE_OPERATION
    assert revised.record.active and revised.record.active.steps[0].state is S.PENDING
    assert revised.retired == old.active and revised.record.retained[-1] == old.active
    assert revised.record.channel_post is None and revised.record.completion_count == 0
    assert revised.record.health is Health.UNRESOLVED_FAILURE


def advance_step(
    rec: PublicationRecord, i: int, auth: Auth, at: datetime
) -> tuple[PublicationRecord, a.StepOutcomeRecord]:
    assert rec.active
    op = rec.active
    spec = op.steps[i].spec
    kind = spec.step_kind
    comment = a.StatusCommentIdentity(THREAD, a.TelegramChannelMessageId(113))
    permission = None
    target: DispatchTarget = P
    fields: OutcomeFields = {}
    if kind is CREATE:
        target = D.channel_chat
        fields["acknowledged_channel_post"] = P
    if kind is COMMENT:
        target = THREAD
        permission = DiscussionAuthorization(COMMENT, THREAD)
        fields["acknowledged_comment"] = comment
    if kind is PIN:
        target = comment
        permission = DiscussionAuthorization(PIN, comment)
        fields["acknowledged_pin_target"] = comment
    running = rec.mark_step_dispatched(
        op.operation_id,
        spec.step_id,
        kind,
        authoritative=auth,
        at=at,
        target=target,
        authorization=permission,
    )
    return running, replace(outcome(running, i, **fields), recorded_at=at)


@pytest.mark.parametrize(
    "layout,order",
    [
        ((CREATE,), (0,)),
        ((UPDATE,), (0,)),
        ((UPDATE, COMMENT), (0, 1)),
        ((UPDATE, COMMENT), (1, 0)),
        ((UPDATE, COMMENT, PIN), (0, 1, 2)),
        ((UPDATE, COMMENT, PIN), (1, 0, 2)),
        ((UPDATE, COMMENT, PIN), (1, 2, 0)),
    ],
)
@pytest.mark.parametrize("recover", [False, True])
@pytest.mark.parametrize("increasing", [False, True])
def test_acknowledgement_order(
    layout: tuple[a.StepKind, ...],
    order: tuple[int, ...],
    recover: bool,
    increasing: bool,
) -> None:
    initial = layout == (CREATE,)
    base = empty()
    auth = available()
    if not initial:
        base = complete_step(plan(base).record, 0, auth, acknowledged_channel_post=P)
        base = base.bind_discussion_thread(THREAD)
        auth = available(8)
    uid = op_id(20)
    rec = plan(base, 20, auth, layout).record
    seen: list[a.StepOutcomeRecord] = []
    at = T
    for index, step in enumerate(order):
        at += timedelta(seconds=int(increasing))
        rec, ack = advance_step(rec, step, auth, at)
        for previous in seen:
            assert rec.record_step_outcome(uid, previous) is rec
        if index == len(order) - 1 and recover:
            uncertainty = replace(outcome(rec, step, S.UNKNOWN), recorded_at=at)
            rec = rec.record_step_outcome(uid, uncertainty)
            assert rec.active and rec.active.has_unknown_outcome
            at += timedelta(seconds=int(increasing))
            ack = replace(ack, recorded_at=at)
            rec = rec.resolve_unknown_step(uid, ack)
        else:
            rec = rec.record_step_outcome(uid, ack)
        seen.append(ack)
        assert rec.record_step_outcome(uid, ack) is rec
    assert rec.active is None and rec.completion_count == 1 + (not initial)
    assert rec.last_finalized and rec.last_finalized.operation_id == uid
    assert rec.channel_post == P
    rec = rec.plan_reconciliation(
        authoritative=available(12),
        operation_id=op_id(50),
        step_specs=specs(50, (UPDATE,)),
        now=at,
    ).record
    assert rec.active and rec.active.operation_id == op_id(50)
    for ack in seen:
        assert rec.record_step_outcome(uid, ack) is rec
        assert rec.resolve_unknown_step(uid, ack) is rec


def test_partial_deletion_finishes_own_discussion_work() -> None:
    rec = complete_step(
        plan(empty()).record, 0, available(), acknowledged_channel_post=P
    )
    auth = Auth.deleted(L)
    rec = plan(
        rec.bind_discussion_thread(THREAD), 20, auth, (UPDATE, COMMENT, PIN)
    ).record
    for i in range(3):
        rec, ack = advance_step(rec, i, auth, T)
        rec = rec.record_step_outcome(op_id(20), ack)
        assert rec.representation and rec.representation.status.value == "deleted"
        if i < 2:
            assert (
                plan(rec, 40, auth, (UPDATE,)).disposition
                is Disp.REUSED_ACTIVE_OPERATION
            )
    assert rec.active is None and rec.latest_comment == rec.pinned_comment
    assert rec.latest_comment and rec.channel_post == P and rec.completion_count == 2


def test_constructor_disposition_and_retirement_exclusions() -> None:
    start = plan(empty())
    old = start.record
    assert start.executable
    changed = plan(old, 30, available(8))
    assert changed.executable and changed.retired
    with pytest.raises(PublicationValidationError):
        replace(changed, retired=None)
    with pytest.raises(PublicationValidationError):
        replace(changed, executable=start.executable)
    with pytest.raises(PublicationValidationError):
        replace(start, executable=None)
    waiting = dispatch(old, 0, available())
    ambiguous = waiting.record_step_outcome(op_id(10), outcome(waiting, 0, S.UNKNOWN))
    for mode in (
        start,
        plan(old),
        plan(waiting),
        plan(ambiguous),
        plan(old, auth=AuthoritativeDecisionUnavailable(L, "offline")),
    ):
        with pytest.raises(PublicationValidationError):
            replace(mode, retired=changed.retired)
    for candidate in (
        waiting.active,
        ambiguous.active,
        replace(changed.retired, listing_id=PublicationListingId(UUID(int=999))),
    ):
        with pytest.raises(PublicationValidationError):
            replace(changed, retired=candidate)
    with pytest.raises(PublicationValidationError):
        replace(changed, record=waiting, executable=waiting.active)
    future = T + timedelta(seconds=1)
    with pytest.raises(PublicationValidationError):
        replace(changed, retired=replace(changed.retired, updated_at=future))


def test_retired_diagnostic_must_be_final_logical_witness_even_at_equal_time() -> None:
    rec = started_update().bind_discussion_thread(THREAD)
    rec = limit(rec, 1)
    earlier = rec.active
    assert earlier
    next_op = plan(rec, 30, available(9), (UPDATE, COMMENT))
    rec = complete_step(next_op.record, 0, available(9), S.PERMANENT_FAILURE)
    latest = plan(rec, 40, available(10), (UPDATE,))
    assert latest.retired and latest.record.retained[-1] == latest.retired
    assert (
        earlier in latest.record.retained
        and earlier.updated_at == latest.retired.updated_at
    )
    with pytest.raises(PublicationValidationError):
        replace(latest, retired=earlier)
    substituted = replace(latest.retired, operation_id=op_id(500))
    with pytest.raises(PublicationValidationError):
        replace(latest, retired=substituted)


@pytest.mark.parametrize(
    "final_authority", [Auth.restricted_hidden(L, content_version=7), Auth.deleted(L)]
)
def test_compacted_nonavailable_then_failed_restoration_is_reachable(
    final_authority: Auth,
) -> None:
    rec = complete_step(
        plan(empty()).record, 0, available(), acknowledged_channel_post=P
    )
    ordinary = Auth.unavailable(L, content_version=7)
    rec = complete_step(plan(rec, 20, ordinary, (UPDATE,)).record, 0, ordinary)
    rec = complete_step(
        plan(rec, 30, available(), (UPDATE,)).record,
        0,
        available(),
        S.PERMANENT_FAILURE,
    )
    assert rec.active
    failed = rec.active
    action = plan(rec, 40, final_authority, (UPDATE,))
    assert action.retired == failed
    rec = complete_step(action.record, 0, final_authority)
    assert failed in rec.retained and all(
        op.operation_id != op_id(20) for op in rec.retained
    )
    assert replace(rec) == rec and rec.health is Health.UNRESOLVED_FAILURE
    assert rec.channel_post == P and rec.representation
    assert rec.representation.synchronized_content_version == 7


def test_predecessor_constraints_on_witnessless_nonavailable_retirement() -> None:
    rec = complete_step(
        plan(empty()).record, 0, available(), acknowledged_channel_post=P
    )
    hide = Auth.restricted_hidden(L, content_version=7)
    ordinary = Auth.unavailable(L, content_version=7)
    pending = plan(rec, 20, ordinary, (UPDATE,)).record.active
    hidden_pending = plan(rec, 30, hide, (UPDATE,)).record.active
    rec = complete_step(plan(rec, 40, hide, (UPDATE,)).record, 0, hide)
    noop = plan(rec, 50, ordinary, (UPDATE,))
    assert noop.disposition is Disp.NO_OP
    for invalid in (pending, hidden_pending):
        assert invalid
        with pytest.raises(PublicationValidationError):
            replace(noop, retired=invalid)


def test_incompatible_observable_reason_is_not_an_authorization() -> None:
    available_record = started_update()
    newer = plan(available_record, 30, available(9), (UPDATE,))
    down = Auth.unavailable(L, content_version=7)
    unavailable = complete_step(
        plan(available_record, 40, down, (UPDATE,)).record, 0, down
    )
    restoring = plan(unavailable, 50, available(9), (UPDATE,))
    assert newer.decision.action is restoring.decision.action
    assert newer.decision.reason is not restoring.decision.reason
    with pytest.raises(PublicationValidationError):
        replace(newer, decision=restoring.decision)
    with pytest.raises(PublicationValidationError):
        replace(restoring, decision=newer.decision)


def test_result_requires_new_execution_and_rejects_regressive_or_post_deletion_authority() -> (
    None
):
    initial = plan(empty())
    with pytest.raises(PublicationValidationError, match="New operation is missing"):
        replace(initial, record=empty(), executable=None)
    rec = complete_step(initial.record, 0, available(), acknowledged_channel_post=P)
    refresh = plan(rec, 20, available(8), (UPDATE,))
    done = complete_step(plan(rec, 30, available(9), (UPDATE,)).record, 0, available(9))
    deleted = complete_step(
        plan(done, 40, Auth.deleted(L), (UPDATE,)).record, 0, Auth.deleted(L)
    )
    for impossible in (done, deleted):
        with pytest.raises(
            PublicationValidationError, match="contradicts representation"
        ):
            replace(refresh, record=impossible)


def test_failed_same_version_restoration_does_not_authorize_another_unavailability() -> (
    None
):
    rec = complete_step(
        plan(empty()).record, 0, available(), acknowledged_channel_post=P
    )
    down = Auth.unavailable(L, content_version=7)
    rec = complete_step(plan(rec, 20, down, (UPDATE,)).record, 0, down)
    rec = complete_step(
        plan(rec, 30, available(), (UPDATE,)).record,
        0,
        available(),
        S.RECOVERABLE_FAILURE,
    )
    noop = plan(rec, 40, down, (UPDATE,))
    assert noop.disposition is Disp.NO_OP and noop.retired == rec.active
    assert (
        noop.record.representation
        and noop.record.representation.status.value == "unavailable"
    )
    assert noop.record.completion_count == 2 and noop.record.active is None
    assert noop.record.retained[-1] == rec.active
    assert plan(noop.record, 50, down, (UPDATE,)).disposition is Disp.NO_OP


def test_newer_version_failure_can_precede_real_unavailability() -> None:
    rec = complete_step(
        plan(empty()).record, 0, available(), acknowledged_channel_post=P
    )
    rec = complete_step(
        plan(rec, 20, available(8), (UPDATE,)).record,
        0,
        available(8),
        S.RECOVERABLE_FAILURE,
    )
    failed = rec.active
    auth = Auth.unavailable(L, content_version=7)
    down = plan(rec, 30, auth, (UPDATE,))
    assert down.retired == failed
    final = complete_step(down.record, 0, auth)
    assert final.representation and final.representation.status.value == "unavailable"
    assert final.representation.synchronized_content_version == 7
    assert (
        final.channel_post == P
        and failed in final.retained
        and final.completion_count == 2
    )


def test_candidate_collision_is_checked_before_duplicate_diagnostic_eviction() -> None:
    first = complete_step(plan(empty()).record, 0, available(), S.PERMANENT_FAILURE)
    earlier = first.active
    assert earlier
    next_plan = plan(first, 20, available(8))
    assert next_plan.retired == earlier and next_plan.record.retained == (earlier,)
    before = complete_step(next_plan.record, 0, available(8), S.PERMANENT_FAILURE)
    assert before.active and before.retained == (earlier,)
    assert before.active.steps[0].state == earlier.steps[0].state == S.PERMANENT_FAILURE
    assert (
        before.active.steps[0].spec.step_kind
        == earlier.steps[0].spec.step_kind
        == CREATE
    )
    control = plan(before, 30, available(9))
    assert control.disposition is Disp.SUPERSEDED_ACTIVE_OPERATION
    assert control.retired == before.active
    assert control.record.retained == (before.active,)
    assert earlier not in control.record.operations
    assert control.executable and control.executable.steps[0].state is S.PENDING
    snapshot = replace(before)
    # These four valid candidate layouts would be collision-free *after* the
    # retiring B replaces A's sole diagnostic witness.
    for retired_identity in (
        earlier.operation_id.value,
        earlier.steps[0].spec.step_id.value,
    ):
        for operation_role in (True, False):
            candidate_id = (
                a.PublicationOperationId(retired_identity)
                if operation_role
                else op_id(30)
            )
            step_id = (
                a.PublicationStepId(retired_identity)
                if not operation_role
                else specs(30, (CREATE,))[0].step_id
            )
            candidate_specs = (PlannedStepSpec(step_id, CREATE),)
            # Validate candidate shape independently without attempting to
            # allocate a historical identity against the actual record.
            forged = type(control.executable).create(
                candidate_id, L, control.executable.action, 9, T, candidate_specs
            )
            assert all(
                forged.operation_id.value != op.operation_id.value
                for op in control.record.retained
            )
            assert forged.steps[0].spec.step_id != before.active.steps[0].spec.step_id
            with pytest.raises(PublicationValidationError):
                before.plan_reconciliation(
                    authoritative=available(9),
                    operation_id=candidate_id,
                    step_specs=candidate_specs,
                    now=T,
                )
            assert before == snapshot and before.retained == (earlier,)


def test_matching_nonpending_operation_is_not_fresh_execution() -> None:
    start = plan(empty())
    failed = complete_step(start.record, 0, available(), S.RECOVERABLE_FAILURE)
    assert failed.active and failed.active.steps[0].state is S.RECOVERABLE_FAILURE
    assert (
        failed.active.created_at
        == failed.active.updated_at
        == failed.last_reconciled_at
        == T
    )
    reused = plan(failed)
    assert reused.disposition is Disp.REUSED_ACTIVE_OPERATION
    assert reused.decision == start.decision and reused.executable == failed.active
    # Only the claimed fresh disposition is wrong; the executable and every
    # other observable relationship match the already valid reuse result.
    with pytest.raises(PublicationValidationError):
        replace(reused, disposition=Disp.STARTED_NEW_OPERATION)


@pytest.mark.parametrize(
    "auth",
    [
        Auth.unavailable(L, content_version=7),
        Auth.restricted_hidden(L, content_version=7),
        Auth.deleted(L),
        available(8),
    ],
)
@pytest.mark.parametrize("success", [True, False])
def test_initial_result_first_then_authoritative_change(
    auth: Auth, success: bool
) -> None:
    pending = dispatch(plan(empty()).record, 0, available(), target=D.channel_chat)
    evidence = (
        outcome(pending, 0, acknowledged_channel_post=P)
        if success
        else outcome(pending, 0, S.PERMANENT_FAILURE)
    )
    old = pending.record_step_outcome(op_id(10), evidence)
    assert old.record_step_outcome(op_id(10), evidence) is old
    if success:
        assert (
            old.active is None and old.channel_post == P and old.completion_count == 1
        )
        updated = plan(old, 20, auth, (UPDATE,))
        assert updated.disposition is Disp.STARTED_NEW_OPERATION
        assert updated.record.channel_post == P and updated.record.completion_count == 1
        assert (
            updated.executable and updated.executable.steps[0].spec.step_kind is UPDATE
        )
        assert updated.record.record_step_outcome(op_id(10), evidence) is updated.record
    else:
        assert old.active and old.active.steps[0].outcome == evidence
        assert old.channel_post is None and old.completion_count == 0
        updated = plan(old, 20, auth, (CREATE,))
        assert (
            updated.retired == old.active and updated.record.retained[-1] == old.active
        )
        assert (
            updated.record.channel_post is None and updated.record.completion_count == 0
        )
        assert updated.record.health is Health.UNRESOLVED_FAILURE
        if auth == available(8):
            assert updated.disposition is Disp.SUPERSEDED_ACTIVE_OPERATION
            assert updated.executable and updated.executable.steps[0].state is S.PENDING
        else:
            assert updated.disposition is Disp.NO_OP and updated.record.active is None


def test_revalidation_target_and_duplicate_dispatch_guards_then_late_sibling_outcome() -> (
    None
):
    rec = started_update().bind_discussion_thread(THREAD)
    uid = op_id(20)
    auth = available(8)
    wrong = replace(P, message_id=a.TelegramChannelMessageId(999))
    snapshot = replace(rec)
    with pytest.raises(
        PublicationStateError, match="Missing or incorrect dispatch target"
    ):
        dispatch(rec, 0, auth, target=wrong)
    assert rec == snapshot
    assert rec.active
    primary = rec.active.steps[0].spec
    unavailable = AuthoritativeDecisionUnavailable(L, "offline")
    with pytest.raises(
        PublicationStateError, match="Dispatch lacks current authoritative eligibility"
    ):
        rec.mark_step_dispatched(
            uid, primary.step_id, UPDATE, authoritative=unavailable, at=T, target=P
        )
    assert rec == snapshot
    started = dispatch(rec, 0, auth, target=P)
    assert started.active and started.active.steps[0].state is S.IN_PROGRESS
    assert started.active.steps[0].attempt_number == 1
    snapshot = replace(started)
    with pytest.raises(PublicationStateError, match="Step cannot enter progress"):
        dispatch(started, 0, auth, target=P)
    assert started == snapshot
    # The sibling is genuinely dispatched before the primary uncertainty.
    both = dispatch(
        started,
        1,
        auth,
        target=THREAD,
        authorization=DiscussionAuthorization(COMMENT, THREAD),
    )
    assert both.active and both.active.steps[1].state is S.IN_PROGRESS
    unknown = outcome(both, 0, S.UNKNOWN)
    blocked = both.record_step_outcome(uid, unknown)
    comment = a.StatusCommentIdentity(THREAD, a.TelegramChannelMessageId(202))
    ack = replace(
        outcome(blocked, 1, acknowledged_comment=comment),
        recorded_at=T + timedelta(seconds=1),
    )
    accepted = blocked.record_step_outcome(uid, ack)
    assert accepted.active and accepted.active.steps[0].outcome == unknown
    assert (
        accepted.active.steps[1].outcome == ack and accepted.latest_comment == comment
    )
    assert (
        accepted.active.has_unknown_outcome
        and accepted.health is Health.AMBIGUOUS_RECOVERY_REQUIRED
    )
    assert accepted.completion_count == blocked.completion_count
    assert accepted.record_step_outcome(uid, ack) is accepted
    assert blocked.active and blocked.active.steps[1].state is S.IN_PROGRESS
