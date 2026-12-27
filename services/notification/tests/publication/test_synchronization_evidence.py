"""Reconstruction checks against authentic operation snapshots."""

from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import TypedDict, Unpack, cast
from uuid import UUID

import pytest

from notification.publication.domain import association as a
from notification.publication.domain.desired_state import DesiredPublicationAction as A
from notification.publication.domain.desired_state import decide_publication_action
from notification.publication.domain.evidence import Evidence, Health
from notification.publication.domain.operations import (
    PlannedStepSpec,
    SynchronizationOperation,
)
from notification.publication.domain.values import (
    AuthoritativePublicationDecision,
    AuthoritativeVisibility,
    ExternalRepresentationState,
    PublicationListingId,
    PublicationStateError,
    PublicationValidationError,
)
from notification.publication.domain.values import (
    ExternalRepresentationStatus as Status,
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


def op(
    number: int = 10,
    action: A = A.INITIAL_PUBLISH,
    version: int | None = 7,
    kinds: tuple[a.StepKind, ...] = (CREATE,),
    at: datetime = T,
) -> SynchronizationOperation:
    specs = tuple(
        PlannedStepSpec(a.PublicationStepId(UUID(int=number + i + 1)), k)
        for i, k in enumerate(kinds)
    )
    return SynchronizationOperation.create(
        a.PublicationOperationId(UUID(int=number)), L, action, version, at, specs
    )


def result(
    operation: SynchronizationOperation,
    i: int = 0,
    state: a.StepState = S.ACKNOWLEDGED,
    **fields: Unpack[OutcomeFields],
) -> a.StepOutcomeRecord:
    step = operation.steps[i]
    if state is not S.ACKNOWLEDGED:
        fields.setdefault("error_code", "attempt_failed")
    return a.StepOutcomeRecord(
        step.spec.step_id,
        step.spec.step_kind,
        step.attempt_number,
        state,
        operation.updated_at,
        **fields,
    )


def finish(
    operation: SynchronizationOperation,
    i: int = 0,
    state: a.StepState = S.ACKNOWLEDGED,
    **fields: Unpack[OutcomeFields],
) -> SynchronizationOperation:
    s = operation.steps[i].spec
    started = operation._mark_step_dispatched(
        s.step_id, s.step_kind, operation.updated_at
    )
    return started.apply_outcome(result(started, i, state, **fields))


def test_empty_and_completed_creation() -> None:
    empty = Evidence(L, D)
    assert empty.representation is None and empty.health is Health.SYNCHRONIZED
    created = finish(op(), acknowledged_channel_post=P)
    full = Evidence(L, D, retained=(created,), completion_count=1, last_reconciled_at=T)
    assert full.channel_post == P
    assert full.representation is not None
    assert full.representation.status is Status.AVAILABLE
    assert full.representation.synchronized_content_version == 7
    assert full.last_finalized == created


@pytest.mark.parametrize(
    "changes",
    [
        {"completion_count": True},
        {"completion_count": 1},
        {"retained": []},
        {"last_reconciled_at": T.replace(tzinfo=None)},
        {"thread": THREAD},
        {"active": op(20, A.REFRESH_AVAILABLE, 8, (UPDATE,)), "last_reconciled_at": T},
    ],
)
def test_bad_empty_reconstruction(changes: dict[str, object]) -> None:
    with pytest.raises(PublicationValidationError):
        replace(Evidence(L, D), **changes)


def test_impossible_historical_deletion_cannot_be_masked_by_newer_effect() -> None:
    created = finish(op(), acknowledged_channel_post=P)
    deleted = finish(op(20, A.MARK_DELETED, None, (UPDATE,)))
    refreshed = finish(op(30, A.REFRESH_AVAILABLE, 8, (UPDATE, COMMENT)))
    with pytest.raises(PublicationValidationError):
        Evidence(
            L,
            D,
            retained=(created, deleted),
            active=refreshed,
            completion_count=2,
            last_reconciled_at=T,
        )


def test_history_requires_nonregressing_chronology_and_availability() -> None:
    created = finish(op(at=T + timedelta(seconds=1)), acknowledged_channel_post=P)
    for version, at in ((8, T), (6, created.updated_at)):
        with pytest.raises(PublicationValidationError):
            Evidence(
                L,
                D,
                retained=(created,),
                active=finish(
                    op(20, A.REFRESH_AVAILABLE, version, (UPDATE, COMMENT), at)
                ),
                completion_count=1,
                last_reconciled_at=created.updated_at,
            )


def test_retention_replaces_each_category_independently() -> None:
    from notification.publication.domain.evidence import Evidence

    created = finish(op(), acknowledged_channel_post=P)
    ev = Evidence(
        L,
        D,
        thread=THREAD,
        retained=(created,),
        completion_count=1,
        last_reconciled_at=T,
    )
    a1 = finish(op(20, A.REFRESH_AVAILABLE, 8, (UPDATE, COMMENT)))
    a1 = finish(a1, 1, S.RECOVERABLE_FAILURE)
    limit = a.CapabilityLimitation(
        a1.operation_id, a1.steps[1].spec.step_id, COMMENT, T, "unsupported"
    )
    a1 = a1.record_capability_limitation(limit)
    b = finish(op(30, A.REFRESH_AVAILABLE, 9, (UPDATE, COMMENT)))
    b = finish(b, 1, S.RECOVERABLE_FAILURE)
    c = finish(op(40, A.REFRESH_AVAILABLE, 10, (UPDATE, COMMENT)))
    c = c.record_capability_limitation(
        a.CapabilityLimitation(
            c.operation_id, c.steps[1].spec.step_id, COMMENT, T, "unsupported"
        )
    )
    for item in (a1, b, c):
        ev = replace(ev, active=item)._archive(item)
    assert a1 not in ev.retained and b in ev.retained and c in ev.retained
    assert set(ev.occurrences) == {
        (COMMENT, S.RECOVERABLE_FAILURE, 2),
        (COMMENT, S.UNSUPPORTED, 2),
    }
    assert ev.health is Health.UNRESOLVED_LIMITATION
    assert replace(ev) == ev


@pytest.mark.parametrize(
    "counts",
    [
        [],
        ((COMMENT, S.RECOVERABLE_FAILURE, True),),
        ((COMMENT, S.UNSUPPORTED, -1),),
        ((COMMENT, S.UNSUPPORTED, 1),),
        (("step", "state", 1),),
    ],
)
def test_spurious_or_malformed_counts(counts: object) -> None:
    with pytest.raises(PublicationValidationError):
        Evidence(
            L,
            D,
            occurrences=cast(tuple[tuple[a.StepKind, a.StepState, int], ...], counts),
        )


@pytest.mark.parametrize(
    "action,version", [(A.MARK_UNAVAILABLE, None), (A.HIDE_RESTRICTED, None)]
)
def test_active_cannot_override_acknowledged_restriction_with_noop(
    action: A, version: int | None
) -> None:
    created = finish(op(), acknowledged_channel_post=P)
    hidden = finish(op(20, A.HIDE_RESTRICTED, None, (UPDATE,)))
    invalid = op(30, action, version, (UPDATE,))
    spec = invalid.steps[0].spec
    invalid = invalid._mark_step_dispatched(spec.step_id, spec.step_kind, T)
    with pytest.raises(PublicationValidationError):
        Evidence(
            L,
            D,
            retained=(created, hidden),
            active=invalid,
            completion_count=2,
            last_reconciled_at=T,
        )


def test_completion_count_cannot_precede_first_creation() -> None:
    created = finish(op(), acknowledged_channel_post=P)
    with pytest.raises(PublicationValidationError):
        Evidence(L, D, retained=(created,), completion_count=2, last_reconciled_at=T)


def test_retired_incomplete_evidence_cannot_postdate_reconciliation() -> None:
    created = finish(op(), acknowledged_channel_post=P)
    pending = op(20, A.REFRESH_AVAILABLE, 8, (UPDATE, COMMENT))
    spec = pending.steps[0].spec
    during = pending._mark_step_dispatched(spec.step_id, spec.step_kind, T)
    later = replace(result(during), recorded_at=T + timedelta(seconds=10))
    retired = during.apply_outcome(later)
    with pytest.raises(PublicationValidationError):
        Evidence(
            L, D, retained=(created, retired), completion_count=1, last_reconciled_at=T
        )


def established() -> Evidence:
    created = finish(op(), acknowledged_channel_post=P)
    return Evidence(
        L,
        D,
        thread=THREAD,
        retained=(created,),
        completion_count=1,
        last_reconciled_at=T,
    )


def start_attempt(
    work: SynchronizationOperation, i: int = 0, at: datetime = T
) -> SynchronizationOperation:
    spec = work.steps[i].spec
    return work._mark_step_dispatched(spec.step_id, spec.step_kind, at)


def test_archive_rejects_rebinding_even_when_no_witness_created() -> None:
    ev = established()
    current = op(20, A.REFRESH_AVAILABLE, 8, (UPDATE, COMMENT))
    ev = replace(ev, active=current)
    snapshot = replace(ev)
    variants = (
        replace(current, target_content_version=9),
        replace(current, action=A.MARK_UNAVAILABLE, target_content_version=None),
        replace(current, created_at=T - timedelta(seconds=1)),
        replace(current, listing_id=PublicationListingId(UUID(int=999))),
        replace(current, steps=(current.steps[0],)),
        replace(current, steps=op(30, A.REFRESH_AVAILABLE, 8, (UPDATE, COMMENT)).steps),
        finish(current),
    )
    for substitute in variants:
        with pytest.raises(PublicationValidationError):
            ev._archive(substitute)
        assert ev == snapshot
    assert ev._archive(current).retained == ev.retained


def test_archive_rejects_fabricated_completed_evidence() -> None:
    ev = established()
    current = op(20, A.REFRESH_AVAILABLE, 8, (UPDATE,))
    ev = replace(ev, active=current)
    fabricated = finish(current)
    with pytest.raises(PublicationValidationError):
        ev._archive(fabricated)
    started = start_attempt(current)
    ev = replace(ev, active=started)
    completed = started.apply_outcome(result(started))
    assert ev._archive(completed).last_finalized == completed
    wrong_attempt = replace(
        completed,
        steps=(
            replace(
                completed.steps[0],
                attempt_number=2,
                outcome=replace(result(started), attempt_number=2),
            ),
        ),
    )
    with pytest.raises(PublicationValidationError):
        ev._archive(wrong_attempt)


def test_archive_preserves_existing_acknowledged_evidence() -> None:
    ev = established()
    current = op(20, A.REFRESH_AVAILABLE, 8, (UPDATE, COMMENT, PIN))
    c1 = a.StatusCommentIdentity(THREAD, a.TelegramChannelMessageId(100))
    c2 = replace(c1, message_id=a.TelegramChannelMessageId(101))
    current = finish(current)
    current = finish(current, 1, acknowledged_comment=c1)
    current = start_attempt(current, 2)
    valid = current.apply_outcome(result(current, 2, acknowledged_pin_target=c1))
    ev = replace(ev, active=current)
    assert valid.steps[1].outcome is not None and valid.steps[2].outcome is not None
    bogus_comment = replace(
        valid.steps[1], outcome=replace(valid.steps[1].outcome, acknowledged_comment=c2)
    )
    bogus_pin = replace(
        valid.steps[2],
        outcome=replace(valid.steps[2].outcome, acknowledged_pin_target=c2),
    )
    forged = replace(valid, steps=(valid.steps[0], bogus_comment, bogus_pin))
    with pytest.raises(PublicationValidationError):
        ev._archive(forged)
    assert ev._archive(valid).pinned_comment == c1


def test_late_unknown_resolution_and_completed_timestamp_may_exceed_planning() -> None:
    current = start_attempt(op())
    later = T + timedelta(seconds=10)
    unknown = current.apply_outcome(
        replace(result(current, state=S.UNKNOWN), recorded_at=later)
    )
    ev = Evidence(L, D, active=unknown, last_reconciled_at=T)
    for invalid in (unknown, current):
        with pytest.raises(PublicationValidationError):
            ev._archive(invalid)
    resolved = unknown.resolve_unknown(
        replace(
            result(unknown, acknowledged_channel_post=P),
            recorded_at=later + timedelta(seconds=1),
        )
    )
    done = ev._archive(resolved)
    assert (
        done.channel_post == P
        and done.completion_count == 1
        and done.health is Health.SYNCHRONIZED
    )
    assert done.last_reconciled_at == T and done.last_finalized == resolved
    assert replace(done) == done


def test_invalid_outgoing_collision_cannot_be_compacted_away() -> None:
    ev = established()
    current = op(20, A.REFRESH_AVAILABLE, 8, (UPDATE,))
    candidate = replace(
        current,
        steps=(
            replace(
                current.steps[0],
                spec=PlannedStepSpec(a.PublicationStepId(UUID(int=11)), UPDATE),
            ),
        ),
    )
    with pytest.raises(PublicationValidationError):
        replace(ev, active=candidate)
    ev = replace(ev, active=current)
    with pytest.raises(PublicationValidationError):
        ev._archive(candidate)
    assert ev.active == current


@pytest.mark.parametrize(
    "old_action",
    [None, A.INITIAL_PUBLISH, A.MARK_UNAVAILABLE, A.HIDE_RESTRICTED, A.MARK_DELETED],
)
@pytest.mark.parametrize(
    "new_action",
    [
        A.INITIAL_PUBLISH,
        A.REFRESH_AVAILABLE,
        A.MARK_UNAVAILABLE,
        A.HIDE_RESTRICTED,
        A.MARK_DELETED,
    ],
)
@pytest.mark.parametrize("version", [6, 7, 8])
def test_preceding_state_admissibility_agrees_with_pub02(
    old_action: A | None, new_action: A, version: int
) -> None:
    ev = Evidence(L, D, last_reconciled_at=T) if old_action is None else established()
    if old_action is not None and old_action is not A.INITIAL_PUBLISH:
        final = finish(op(20, old_action, None, (UPDATE,)))
        ev = replace(ev, retained=(*ev.retained, final), completion_count=2)
    visible = {
        A.INITIAL_PUBLISH: AuthoritativeVisibility.AVAILABLE,
        A.REFRESH_AVAILABLE: AuthoritativeVisibility.AVAILABLE,
        A.MARK_UNAVAILABLE: AuthoritativeVisibility.UNAVAILABLE,
        A.HIDE_RESTRICTED: AuthoritativeVisibility.RESTRICTED_HIDDEN,
        A.MARK_DELETED: AuthoritativeVisibility.DELETED,
    }[new_action]
    target = version if visible is AuthoritativeVisibility.AVAILABLE else None
    auth = AuthoritativePublicationDecision(
        L,
        visible,
        visible is AuthoritativeVisibility.AVAILABLE,
        visible is AuthoritativeVisibility.RESTRICTED_HIDDEN,
        None
        if visible is AuthoritativeVisibility.DELETED
        else version
        if target is not None
        else 7,
        target,
    )
    try:
        decision = decide_publication_action(
            authoritative=auth, representation=ev.representation
        )
        allowed = decision.action is new_action
    except PublicationStateError:
        allowed = False
    candidate = op(
        30,
        new_action,
        target,
        (CREATE,) if new_action is A.INITIAL_PUBLISH else (UPDATE, COMMENT),
    )
    if allowed:
        assert replace(ev, active=candidate).active == candidate
    else:
        with pytest.raises(PublicationValidationError):
            replace(ev, active=candidate)


def test_terminal_active_partial_ack_is_admissible_but_later_work_is_not() -> None:
    ev = established()
    deleting = finish(op(20, A.MARK_DELETED, None, (UPDATE, COMMENT)))
    active = replace(ev, active=deleting)
    assert active.representation and active.representation.status is Status.DELETED
    assert active.health is Health.REQUIRES_WORK
    archived = active._archive(deleting)
    assert archived.representation and archived.representation.status is Status.DELETED
    with pytest.raises(PublicationValidationError):
        replace(archived, active=op(30, A.REFRESH_AVAILABLE, 8, (UPDATE,)))


def test_pin_history_survives_new_comment_and_channel_only_compaction() -> None:
    ev = established()
    c1 = a.StatusCommentIdentity(THREAD, a.TelegramChannelMessageId(101))
    c2 = replace(c1, message_id=a.TelegramChannelMessageId(102))
    first = finish(op(20, A.REFRESH_AVAILABLE, 8, (UPDATE, COMMENT, PIN)))
    first = finish(first, 1, acknowledged_comment=c1)
    pending = start_attempt(first, 2)
    ev = replace(ev, active=pending)._archive(
        pending.apply_outcome(result(pending, 2, acknowledged_pin_target=c1))
    )
    second = finish(op(30, A.REFRESH_AVAILABLE, 9, (UPDATE, COMMENT, PIN)))
    second = finish(second, 1, acknowledged_comment=c2)
    second = second.record_capability_limitation(
        a.CapabilityLimitation(
            second.operation_id, second.steps[2].spec.step_id, PIN, T, "unsupported"
        )
    )
    ev = replace(ev, active=second)._archive(second)
    for n in range(10, 40):
        pending = start_attempt(op(n * 10, A.REFRESH_AVAILABLE, n, (UPDATE,)))
        ev = replace(ev, active=pending)._archive(
            pending.apply_outcome(result(pending))
        )
    assert ev.completion_count == 32 and len(ev.retained) <= 18
    assert ev.latest_comment == c2 and ev.pinned_comment == c1
    assert (PIN, S.UNSUPPORTED, 1) in ev.occurrences
    assert ev.health is Health.UNRESOLVED_LIMITATION and replace(ev) == ev


def test_health_precedence_preserves_all_categories() -> None:
    ev = established()
    recoverable = finish(
        op(20, A.REFRESH_AVAILABLE, 8, (UPDATE, COMMENT)), 1, S.RECOVERABLE_FAILURE
    )
    limit = recoverable.record_capability_limitation(
        a.CapabilityLimitation(
            recoverable.operation_id,
            recoverable.steps[1].spec.step_id,
            COMMENT,
            T,
            "unsupported",
        )
    )
    ev = replace(ev, active=limit)._archive(limit)
    failed = finish(
        op(30, A.REFRESH_AVAILABLE, 9, (UPDATE, COMMENT)), 1, S.PERMANENT_FAILURE
    )
    ev = replace(ev, active=failed)._archive(failed)
    assert ev.health is Health.UNRESOLVED_FAILURE
    pending = start_attempt(op(40, A.REFRESH_AVAILABLE, 10, (UPDATE, COMMENT)))
    unknown = pending.apply_outcome(result(pending, state=S.UNKNOWN))
    advanced = replace(ev, active=unknown)
    assert advanced.health is Health.AMBIGUOUS_RECOVERY_REQUIRED
    assert set(advanced.occurrences) == {
        (COMMENT, S.RECOVERABLE_FAILURE, 1),
        (COMMENT, S.UNSUPPORTED, 1),
        (COMMENT, S.PERMANENT_FAILURE, 1),
    }
    assert limit in advanced.retained and failed in advanced.retained


def test_wrong_associations_and_history_identity_are_rejected() -> None:
    ev = established()
    work = finish(
        op(20, A.REFRESH_AVAILABLE, 8, (UPDATE, COMMENT)), 1, S.RECOVERABLE_FAILURE
    )
    with pytest.raises(PublicationValidationError):
        replace(ev, thread=None, active=work)
    with pytest.raises(PublicationValidationError):
        replace(ev, thread=replace(THREAD, discussion_chat=a.TelegramChatId(-999)))
    with pytest.raises(PublicationValidationError):
        replace(
            ev, active=replace(work, listing_id=PublicationListingId(UUID(int=999)))
        )
    with pytest.raises(PublicationValidationError):
        replace(ev, retained=(*ev.retained, ev.retained[0]), completion_count=2)
    normalized = replace(
        ev, last_reconciled_at=T.replace(tzinfo=timezone(timedelta(0), "zero"))
    )
    assert normalized.last_reconciled_at and normalized.last_reconciled_at.tzinfo is UTC


def test_import_isolation_does_not_load_reconciliation() -> None:
    import subprocess
    import sys

    probe = """import sys
import notification.publication.domain.evidence
assert 'notification.publication.domain.reconciliation' not in sys.modules
unexpected={name.partition('.')[0] for name in sys.modules}-sys.stdlib_module_names-{'notification','__main__'}
assert not unexpected, unexpected
"""
    subprocess.run([sys.executable, "-I", "-B", "-c", probe], check=True)


def test_archive_rejects_late_evidence_before_incomplete_snapshot_loses_witness() -> (
    None
):
    ev = established()
    current = op(20, A.REFRESH_AVAILABLE, 8, (UPDATE, COMMENT))
    current = replace(current, updated_at=T + timedelta(seconds=10))
    ev = replace(ev, active=current)
    snapshot = replace(ev)
    with pytest.raises(PublicationValidationError):
        ev._archive(current)
    assert ev == snapshot
    assert (
        replace(ev, last_reconciled_at=current.updated_at)._archive(current).retained
        == ev.retained
    )


def test_archival_requires_current_snapshot_and_matches_identity_and_attempt_chronology() -> (
    None
):
    ev = established()
    pending = start_attempt(op(20, A.REFRESH_AVAILABLE, 8, (UPDATE,)))
    filled = pending.apply_outcome(result(pending))
    with pytest.raises(PublicationValidationError):
        ev._archive(filled)
    ev = replace(ev, active=pending)
    with pytest.raises(PublicationValidationError):
        ev._archive(
            replace(filled, operation_id=a.PublicationOperationId(UUID(int=999)))
        )
    with pytest.raises(PublicationValidationError):
        ev._archive(replace(filled, created_at=T - timedelta(seconds=1)))
    assert ev._archive(filled).completion_count == 2


def hidden_with_pin() -> SynchronizationOperation:
    hidden = finish(op(20, A.HIDE_RESTRICTED, None, (UPDATE, COMMENT, PIN)))
    comment = a.StatusCommentIdentity(THREAD, a.TelegramChannelMessageId(901))
    hidden = finish(hidden, 1, acknowledged_comment=comment)
    return finish(hidden, 2, acknowledged_pin_target=comment)


@pytest.mark.parametrize(
    "action,partial",
    [
        (A.MARK_UNAVAILABLE, False),
        (A.HIDE_RESTRICTED, False),
        (A.MARK_UNAVAILABLE, True),
        (A.HIDE_RESTRICTED, True),
    ],
)
def test_retained_operations_cannot_relabel_or_repeat_hiding_after_latest_available(
    action: A, partial: bool
) -> None:
    ev = established()
    hidden = hidden_with_pin()
    candidate = finish(
        op(30, action, None, (UPDATE, COMMENT) if partial else (UPDATE,))
    )
    with pytest.raises(PublicationValidationError):
        replace(
            ev,
            retained=(*ev.retained, hidden, candidate),
            completion_count=2 if partial else 3,
        )


def test_retained_failure_cannot_evidence_impossible_unavailability_after_hidden() -> (
    None
):
    ev = established()
    hidden = hidden_with_pin()
    failed = finish(
        op(30, A.MARK_UNAVAILABLE, None, (UPDATE,)), state=S.PERMANENT_FAILURE
    )
    with pytest.raises(PublicationValidationError):
        replace(
            ev,
            retained=(*ev.retained, hidden, failed),
            completion_count=2,
            occurrences=((UPDATE, S.PERMANENT_FAILURE, 1),),
        )


def test_compaction_may_remove_restoration_between_earlier_witnesses() -> None:
    ev = established()
    # Real operation sequence: hidden -> restored -> unavailable -> new refresh.
    hidden = hidden_with_pin()
    ev = replace(ev, retained=(*ev.retained, hidden), completion_count=2)
    restored = start_attempt(op(30, A.REFRESH_AVAILABLE, 7, (UPDATE,)))
    ev = replace(ev, active=restored)._archive(restored.apply_outcome(result(restored)))
    assert ev.representation and ev.representation.status is Status.AVAILABLE
    unavailable = finish(op(40, A.MARK_UNAVAILABLE, None, (UPDATE, COMMENT)))
    comment = a.StatusCommentIdentity(THREAD, a.TelegramChannelMessageId(902))
    attempted = start_attempt(unavailable, 1)
    ev = replace(ev, active=attempted)._archive(
        attempted.apply_outcome(result(attempted, 1, acknowledged_comment=comment))
    )
    assert ev.representation and ev.representation.status is Status.UNAVAILABLE
    final = start_attempt(op(50, A.REFRESH_AVAILABLE, 8, (UPDATE,)))
    ev = replace(ev, active=final)._archive(final.apply_outcome(result(final)))
    assert tuple(item.operation_id.value.int for item in ev.retained) == (
        10,
        20,
        40,
        50,
    )
    assert hidden.steps[2].outcome is not None
    assert (
        ev.latest_comment == comment
        and ev.pinned_comment == hidden.steps[2].outcome.acknowledged_pin_target
    )
    assert ev.completion_count == 5 and replace(ev) == ev
    assert ev.representation and ev.representation.status is Status.AVAILABLE
    assert ev.representation.synchronized_content_version == 8


@pytest.mark.parametrize("cross_role", ["operation-to-step", "step-to-operation"])
@pytest.mark.parametrize("retained", [False, True])
def test_cross_role_collision_across_distinct_snapshots(
    cross_role: str, retained: bool
) -> None:
    ev = established()
    candidate = op(20, A.REFRESH_AVAILABLE, 8, (UPDATE,))
    if cross_role == "operation-to-step":
        candidate = replace(
            candidate, operation_id=a.PublicationOperationId(UUID(int=11))
        )
    else:
        step = replace(
            candidate.steps[0],
            spec=PlannedStepSpec(a.PublicationStepId(UUID(int=10)), UPDATE),
        )
        candidate = replace(candidate, steps=(step,))
    snapshot = replace(ev)
    with pytest.raises(PublicationValidationError):
        if retained:
            replace(ev, retained=(*ev.retained, finish(candidate)), completion_count=2)
        else:
            replace(ev, active=candidate)
    assert ev == snapshot


def observed_operation(
    ev: Evidence, number: int, authoritative: AuthoritativePublicationDecision
) -> SynchronizationOperation:
    decision = decide_publication_action(
        authoritative=authoritative, representation=ev.representation
    )
    assert decision.action not in (A.NO_OP, A.DEFER)
    kinds = (CREATE,) if decision.action is A.INITIAL_PUBLISH else (UPDATE,)
    return op(number, decision.action, decision.target_content_version, kinds)


def acknowledge(
    ev: Evidence, work: SynchronizationOperation, **fields: Unpack[OutcomeFields]
) -> Evidence:
    pending = start_attempt(work)
    return replace(ev, active=pending)._archive(
        pending.apply_outcome(result(pending, **fields))
    )


@pytest.mark.parametrize(
    "final_visibility",
    [AuthoritativeVisibility.RESTRICTED_HIDDEN, AuthoritativeVisibility.DELETED],
)
@pytest.mark.parametrize(
    "failure", [S.RECOVERABLE_FAILURE, S.PERMANENT_FAILURE, S.UNSUPPORTED]
)
def test_failed_same_version_restoration_survives_nonavailable_witness_compaction(
    failure: a.StepState, final_visibility: AuthoritativeVisibility
) -> None:
    ev = Evidence(L, D, last_reconciled_at=T)
    initial = observed_operation(
        ev, 10, AuthoritativePublicationDecision.available(L, content_version=7)
    )
    ev = acknowledge(ev, initial, acknowledged_channel_post=P)
    unavailable = observed_operation(
        ev, 20, AuthoritativePublicationDecision.unavailable(L, content_version=7)
    )
    ev = acknowledge(ev, unavailable)
    ev = replace(ev, thread=THREAD)
    assert ev.representation and ev.representation.status is Status.UNAVAILABLE
    restoration = observed_operation(
        ev, 30, AuthoritativePublicationDecision.available(L, content_version=7)
    )
    assert (
        restoration.action is A.REFRESH_AVAILABLE
        and restoration.target_content_version == 7
    )
    failed = finish(restoration, state=failure)
    ev = replace(ev, active=failed)._archive(failed)
    assert ev.representation and ev.representation.status is Status.UNAVAILABLE
    auth = (
        AuthoritativePublicationDecision.restricted_hidden(L, content_version=7)
        if final_visibility is AuthoritativeVisibility.RESTRICTED_HIDDEN
        else AuthoritativePublicationDecision.deleted(L)
    )
    final = observed_operation(ev, 40, auth)
    ev = acknowledge(ev, final)
    assert tuple(item.operation_id.value.int for item in ev.retained) == (10, 30, 40)
    assert ev.channel_post == P and ev.thread == THREAD and ev.active is None
    assert ev.completion_count == 3 and ev.occurrences == ((UPDATE, failure, 1),)
    assert (
        ev.representation and ev.representation.status.value == final_visibility.value
    )
    assert ev.representation.synchronized_content_version == 7
    assert (
        ev.health
        is {
            S.RECOVERABLE_FAILURE: Health.SYNCHRONIZED,
            S.PERMANENT_FAILURE: Health.UNRESOLVED_FAILURE,
            S.UNSUPPORTED: Health.UNRESOLVED_LIMITATION,
        }[failure]
    )
    assert replace(ev) == ev


@pytest.mark.parametrize(
    "failure", [S.RECOVERABLE_FAILURE, S.PERMANENT_FAILURE, S.UNSUPPORTED]
)
def test_failed_restoration_from_hidden_survives_hidden_witness_compaction(
    failure: a.StepState,
) -> None:
    ev = established()
    hidden = observed_operation(
        ev, 20, AuthoritativePublicationDecision.restricted_hidden(L, content_version=7)
    )
    ev = acknowledge(ev, hidden)
    restoration = observed_operation(
        ev, 30, AuthoritativePublicationDecision.available(L, content_version=7)
    )
    failed = finish(restoration, state=failure)
    ev = replace(ev, active=failed)._archive(failed)
    assert ev.representation and ev.representation.status is Status.RESTRICTED_HIDDEN
    final = observed_operation(ev, 40, AuthoritativePublicationDecision.deleted(L))
    ev = acknowledge(ev, final)
    assert tuple(item.operation_id.value.int for item in ev.retained) == (10, 30, 40)
    assert ev.completion_count == 3 and ev.occurrences == ((UPDATE, failure, 1),)
    assert ev.channel_post == P and ev.thread == THREAD
    assert ev.representation and ev.representation.status is Status.DELETED
    assert replace(ev) == ev


@pytest.mark.parametrize("partial_active", [False, True])
def test_same_version_failure_is_impossible_when_latest_channel_witness_still_available(
    partial_active: bool,
) -> None:
    ev = established()
    failed = finish(
        op(20, A.REFRESH_AVAILABLE, 7, (UPDATE,)), state=S.PERMANENT_FAILURE
    )
    # No later retired channel effect exists that could have evicted a real
    # nonavailable witness. An active effect must not act as that witness.
    active = (
        finish(op(30, A.HIDE_RESTRICTED, None, (UPDATE, COMMENT)))
        if partial_active
        else None
    )
    with pytest.raises(PublicationValidationError):
        replace(
            ev,
            retained=(*ev.retained, failed),
            active=active,
            occurrences=((UPDATE, S.PERMANENT_FAILURE, 1),),
        )
    for invalid in (op(20, A.REFRESH_AVAILABLE, 7, (UPDATE,)), failed):
        with pytest.raises(PublicationValidationError):
            replace(ev, active=invalid)


@pytest.mark.parametrize(
    "failure", [S.RECOVERABLE_FAILURE, S.PERMANENT_FAILURE, S.UNSUPPORTED]
)
@pytest.mark.parametrize("partial", [False, True])
def test_same_version_failed_restoration_proves_later_unavailability_impossible(
    failure: a.StepState, partial: bool
) -> None:
    ev = established()
    failed = finish(op(20, A.REFRESH_AVAILABLE, 7, (UPDATE,)), state=failure)
    impossible = finish(
        op(30, A.MARK_UNAVAILABLE, None, (UPDATE, COMMENT) if partial else (UPDATE,))
    )
    with pytest.raises(PublicationValidationError):
        replace(
            ev,
            retained=(*ev.retained, failed, impossible),
            completion_count=1 if partial else 2,
            occurrences=((UPDATE, failure, 1),),
        )


@pytest.mark.parametrize(
    "failure", [S.RECOVERABLE_FAILURE, S.PERMANENT_FAILURE, S.UNSUPPORTED]
)
@pytest.mark.parametrize("partial", [False, True])
def test_newer_version_failure_can_precede_unavailability(
    failure: a.StepState, partial: bool
) -> None:
    ev = established()
    refresh = observed_operation(
        ev, 20, AuthoritativePublicationDecision.available(L, content_version=8)
    )
    failed = finish(refresh, state=failure)
    ev = replace(ev, active=failed)._archive(failed)
    decision = decide_publication_action(
        authoritative=AuthoritativePublicationDecision.unavailable(
            L, content_version=8
        ),
        representation=ev.representation,
    )
    assert decision.action is A.MARK_UNAVAILABLE
    work = op(30, decision.action, None, (UPDATE, COMMENT) if partial else (UPDATE,))
    if partial:
        retired = finish(work)
        ev = replace(ev, active=retired)._archive(retired)
    else:
        ev = acknowledge(ev, work)
    assert ev.completion_count == (1 if partial else 2)
    assert ev.representation and ev.representation.status is Status.UNAVAILABLE
    assert ev.representation.synchronized_content_version == 7
    assert ev.occurrences == ((UPDATE, failure, 1),) and replace(ev) == ev


@pytest.mark.parametrize(
    "failure", [S.RECOVERABLE_FAILURE, S.PERMANENT_FAILURE, S.UNSUPPORTED]
)
def test_unavailability_preceding_same_version_failure_is_valid(
    failure: a.StepState,
) -> None:
    ev = established()
    ev = acknowledge(
        ev,
        observed_operation(
            ev, 20, AuthoritativePublicationDecision.unavailable(L, content_version=7)
        ),
    )
    failed = finish(
        observed_operation(
            ev, 30, AuthoritativePublicationDecision.available(L, content_version=7)
        ),
        state=failure,
    )
    ev = replace(ev, active=failed)._archive(failed)
    assert tuple(item.operation_id.value.int for item in ev.retained) == (10, 20, 30)
    assert ev.completion_count == 2 and ev.occurrences == ((UPDATE, failure, 1),)
    assert ev.representation and ev.representation.status is Status.UNAVAILABLE
    assert ev.representation.synchronized_content_version == 7 and replace(ev) == ev


def test_transitive_incompatibility_survives_additional_failed_observations() -> None:
    ev = established()
    restored = finish(
        op(20, A.REFRESH_AVAILABLE, 7, (UPDATE,)), state=S.RECOVERABLE_FAILURE
    )
    later = finish(
        op(30, A.REFRESH_AVAILABLE, 8, (UPDATE, COMMENT)), 1, S.PERMANENT_FAILURE
    )
    unavailable = finish(op(40, A.MARK_UNAVAILABLE, None, (UPDATE,)))
    with pytest.raises(PublicationValidationError):
        replace(
            ev,
            retained=(*ev.retained, restored, later, unavailable),
            completion_count=2,
            occurrences=(
                (UPDATE, S.RECOVERABLE_FAILURE, 1),
                (COMMENT, S.PERMANENT_FAILURE, 1),
            ),
        )


TRACE_AUTHORITIES = (
    AuthoritativePublicationDecision.available(L, content_version=7),
    AuthoritativePublicationDecision.available(L, content_version=8),
    AuthoritativePublicationDecision.available(L, content_version=9),
    AuthoritativePublicationDecision.unavailable(L, content_version=9),
    AuthoritativePublicationDecision.restricted_hidden(L, content_version=9),
    AuthoritativePublicationDecision.deleted(L),
)
TRACE_MODES = (
    "ack",
    "recoverable",
    "permanent",
    "unsupported-attempt",
    "unsupported-capability",
    "partial-pending",
    "partial-failure",
    "partial-pin-limitation",
    "complete-pin",
    "primary-failure-comment-ack",
)


def trace_outgoing(
    ev: Evidence, action: A, version: int | None, number: int, mode: str
) -> tuple[Evidence, SynchronizationOperation]:
    kinds = (UPDATE,)
    if mode in ("partial-pending", "partial-failure", "primary-failure-comment-ack"):
        kinds = (UPDATE, COMMENT)
    elif mode in ("partial-pin-limitation", "complete-pin"):
        kinds = (UPDATE, COMMENT, PIN)
    current = op(number, action, version, kinds)
    failures = {
        "recoverable": S.RECOVERABLE_FAILURE,
        "permanent": S.PERMANENT_FAILURE,
        "unsupported-attempt": S.UNSUPPORTED,
    }
    if mode == "ack":
        pending = start_attempt(current)
        completed = pending.apply_outcome(result(pending))
        return replace(ev, active=pending)._archive(completed), completed
    if mode in failures:
        current = finish(current, state=failures[mode])
    elif mode == "unsupported-capability":
        current = current.record_capability_limitation(
            a.CapabilityLimitation(
                current.operation_id,
                current.steps[0].spec.step_id,
                UPDATE,
                T,
                "unsupported",
            )
        )
    else:
        primary = (
            S.RECOVERABLE_FAILURE
            if mode == "primary-failure-comment-ack"
            else S.ACKNOWLEDGED
        )
        current = finish(current, state=primary)
        if mode == "partial-failure":
            current = finish(current, 1, S.PERMANENT_FAILURE)
        elif mode != "partial-pending":
            comment = a.StatusCommentIdentity(
                THREAD, a.TelegramChannelMessageId(number + 500)
            )
            current = finish(current, 1, acknowledged_comment=comment)
            if mode == "partial-pin-limitation":
                current = current.record_capability_limitation(
                    a.CapabilityLimitation(
                        current.operation_id,
                        current.steps[2].spec.step_id,
                        PIN,
                        T,
                        "unsupported",
                    )
                )
            elif mode == "complete-pin":
                pending = start_attempt(current, 2)
                completed = pending.apply_outcome(
                    result(pending, 2, acknowledged_pin_target=comment)
                )
                return replace(ev, active=pending)._archive(completed), completed
    return replace(ev, active=current)._archive(current), current


def assert_unbounded_oracle(
    ev: Evidence, history: tuple[SynchronizationOperation, ...]
) -> None:
    statuses = {
        A.INITIAL_PUBLISH: Status.AVAILABLE,
        A.REFRESH_AVAILABLE: Status.AVAILABLE,
        A.MARK_UNAVAILABLE: Status.UNAVAILABLE,
        A.HIDE_RESTRICTED: Status.RESTRICTED_HIDDEN,
        A.MARK_DELETED: Status.DELETED,
    }
    version = None
    status = None
    comment = None
    pin = None
    counts: Counter[tuple[a.StepKind, a.StepState]] = Counter()
    for item in history:
        if item.steps[0].state is S.ACKNOWLEDGED:
            status = statuses[item.action]
            if item.target_content_version is not None:
                version = item.target_content_version
        for step in item.steps:
            if step.state in (S.PERMANENT_FAILURE, S.UNSUPPORTED):
                counts[(step.spec.step_kind, step.state)] += 1
            if step.outcome:
                if step.outcome.outcome is S.RECOVERABLE_FAILURE:
                    counts[(step.spec.step_kind, S.RECOVERABLE_FAILURE)] += 1
                if step.outcome.acknowledged_comment:
                    comment = step.outcome.acknowledged_comment
                if step.outcome.acknowledged_pin_target:
                    pin = step.outcome.acknowledged_pin_target
    assert status and ev.representation and ev.representation.status is status
    assert ev.representation.synchronized_content_version == version
    assert ev.channel_post == P and ev.thread == THREAD
    assert ev.latest_comment == comment and ev.pinned_comment == pin
    assert ev.completion_count == sum(item.is_fully_acknowledged for item in history)
    assert ev.last_finalized == next(
        item for item in reversed(history) if item.is_fully_acknowledged
    )
    assert set(ev.occurrences) == {
        (kind, state, n) for (kind, state), n in counts.items()
    }
    expected_health = (
        Health.UNRESOLVED_FAILURE
        if any(state is S.PERMANENT_FAILURE for _, state in counts)
        else Health.UNRESOLVED_LIMITATION
        if any(state is S.UNSUPPORTED for _, state in counts)
        else Health.SYNCHRONIZED
    )
    assert ev.health is expected_health
    assert len(ev.retained) <= 18 and all(item in history for item in ev.retained)
    assert ev.active is None and replace(ev) == ev


def test_actual_policy_trace_matrix_preserves_compacted_histories() -> None:
    base = established()
    stats: Counter[str] = Counter()

    def visit(
        ev: Evidence, history: tuple[SynchronizationOperation, ...], depth: int
    ) -> None:
        if depth == 0:
            return
        for auth in TRACE_AUTHORITIES:
            try:
                decision = decide_publication_action(
                    authoritative=auth, representation=ev.representation
                )
            except PublicationStateError:
                stats["regression_or_terminal"] += 1
                continue
            if decision.action is A.NO_OP:
                stats["noop"] += 1
                continue
            prior = history[-1]
            if (
                not prior.is_fully_acknowledged
                and prior.action is decision.action
                and prior.target_content_version == decision.target_content_version
            ):
                stats["reuse"] += 1
                continue
            for mode in TRACE_MODES:
                next_ev, outgoing = trace_outgoing(
                    ev,
                    decision.action,
                    decision.target_content_version,
                    len(history) * 10 + 10,
                    mode,
                )
                next_history = (*history, outgoing)
                assert_unbounded_oracle(next_ev, next_history)
                stats["transitions"] += 1
                if len(next_ev.retained) < len(next_history):
                    stats["compacted"] += 1
                visit(next_ev, next_history, depth - 1)

    visit(base, base.retained, 3)
    print("actual PUB02/PUB03a trace matrix", dict(stats))
    assert stats["transitions"] > 1000 and stats["compacted"] > 100


def nonavailable_reachability(initial: set[Status]) -> set[Status]:
    """Independent reachability via actual PUB-02 decisions, no restored availability."""
    reachable = initial.copy()
    frontier = list(initial)
    auths = (
        AuthoritativePublicationDecision.unavailable(L, content_version=7),
        AuthoritativePublicationDecision.restricted_hidden(L, content_version=7),
    )
    effects = {
        A.MARK_UNAVAILABLE: Status.UNAVAILABLE,
        A.HIDE_RESTRICTED: Status.RESTRICTED_HIDDEN,
    }
    while frontier:
        current = frontier.pop()
        for auth in auths:
            decision = decide_publication_action(
                authoritative=auth,
                representation=ExternalRepresentationState(L, current, 7),
            )
            effect = effects.get(decision.action)
            if effect is not None and effect not in reachable:
                reachable.add(effect)
                frontier.append(effect)
    return reachable


@pytest.mark.parametrize("first_auth", TRACE_AUTHORITIES)
@pytest.mark.parametrize(
    "failure", [S.RECOVERABLE_FAILURE, S.PERMANENT_FAILURE, S.UNSUPPORTED, "capability"]
)
@pytest.mark.parametrize("final_auth", TRACE_AUTHORITIES[3:])
@pytest.mark.parametrize("partial", [False, True])
def test_retained_trace_reachability_matches_actual_pub02_policy(
    first_auth: AuthoritativePublicationDecision,
    failure: a.StepState | str,
    final_auth: AuthoritativePublicationDecision,
    partial: bool,
) -> None:
    base = established()
    # Enumerate feasible preceding statuses using actual desired-state decisions
    # rather than duplicating the new production constraint model.
    first_action = {
        AuthoritativeVisibility.AVAILABLE: A.REFRESH_AVAILABLE,
        AuthoritativeVisibility.UNAVAILABLE: A.MARK_UNAVAILABLE,
        AuthoritativeVisibility.RESTRICTED_HIDDEN: A.HIDE_RESTRICTED,
        AuthoritativeVisibility.DELETED: A.MARK_DELETED,
    }[first_auth.desired_visibility]
    final_action = {
        AuthoritativeVisibility.UNAVAILABLE: A.MARK_UNAVAILABLE,
        AuthoritativeVisibility.RESTRICTED_HIDDEN: A.HIDE_RESTRICTED,
        AuthoritativeVisibility.DELETED: A.MARK_DELETED,
    }[final_auth.desired_visibility]
    before_first = nonavailable_reachability({Status.AVAILABLE})
    after_first = {
        state
        for state in before_first
        if decide_publication_action(
            authoritative=first_auth,
            representation=ExternalRepresentationState(L, state, 7),
        ).action
        is first_action
    }
    # The first primary step does not acknowledge, so its possible previous
    # representations remain unchanged until another real effect.
    before_final = nonavailable_reachability(after_first)
    feasible = any(
        decide_publication_action(
            authoritative=final_auth,
            representation=ExternalRepresentationState(L, state, 7),
        ).action
        is final_action
        for state in before_final
    )
    target = first_auth.content_version if first_action is A.REFRESH_AVAILABLE else None
    failed = op(20, first_action, target, (UPDATE,))
    if failure == "capability":
        failed = failed.record_capability_limitation(
            a.CapabilityLimitation(
                failed.operation_id,
                failed.steps[0].spec.step_id,
                UPDATE,
                T,
                "unsupported",
            )
        )
        category = S.UNSUPPORTED
    else:
        assert isinstance(failure, a.StepState)
        failed = finish(failed, state=failure)
        category = failure
    last = finish(
        op(30, final_action, None, (UPDATE, COMMENT) if partial else (UPDATE,))
    )
    retained = (*base.retained, failed, last)
    count = 1 if partial else 2
    occurrences = ((UPDATE, category, 1),)
    if feasible:
        ev = replace(
            base, retained=retained, completion_count=count, occurrences=occurrences
        )
        assert_unbounded_oracle(ev, (*base.retained, failed, last))
    else:
        with pytest.raises(PublicationValidationError):
            replace(
                base, retained=retained, completion_count=count, occurrences=occurrences
            )
