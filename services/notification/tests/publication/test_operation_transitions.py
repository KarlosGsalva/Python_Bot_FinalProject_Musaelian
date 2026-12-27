"""Reconstruction and evidence transitions of a single synchronization operation."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

import pytest

from notification.publication.domain.association import (
    CapabilityLimitation,
    ChannelPostIdentity,
    DiscussionThreadIdentity,
    PublicationOperationId,
    PublicationStepId,
    StatusCommentIdentity,
    StepKind,
    StepOutcomeRecord,
    StepState,
    TelegramChannelMessageId,
    TelegramChatId,
)
from notification.publication.domain.desired_state import (
    DesiredPublicationAction as Action,
)
from notification.publication.domain.operations import (
    OperationStepState,
    PlannedStepSpec,
    SynchronizationOperation,
)
from notification.publication.domain.values import (
    PublicationListingId,
    PublicationStateError,
    PublicationValidationError,
)

OP = PublicationOperationId(UUID(int=4))
LISTING = PublicationListingId(UUID(int=5))
CREATE, UPDATE, COMMENT, PIN = tuple(StepKind)
PENDING, BUSY, ACK, RETRY, FAILED, UNSUPPORTED, UNKNOWN = tuple(StepState)
NOW = datetime(2026, 1, 1, 10, tzinfo=UTC)
POST = ChannelPostIdentity(TelegramChatId(-3), TelegramChannelMessageId(4))
THREAD = DiscussionThreadIdentity(
    POST, TelegramChatId(-30), TelegramChannelMessageId(8)
)
COMMENT_ID = StatusCommentIdentity(THREAD, TelegramChannelMessageId(10))


def at(t: int) -> datetime:
    return NOW + timedelta(minutes=t)


def spec(kind: StepKind) -> PlannedStepSpec:
    return PlannedStepSpec(
        PublicationStepId(UUID(int=10 + list(StepKind).index(kind))), kind
    )


def record(
    kind: StepKind, state: StepState, t: int, attempt: int = 1, **overrides: object
) -> StepOutcomeRecord:
    base = StepOutcomeRecord(
        spec(kind).step_id,
        kind,
        attempt,
        state,
        at(t),
        POST if state is ACK and kind is CREATE else None,
        COMMENT_ID if state is ACK and kind is COMMENT else None,
        COMMENT_ID if state is ACK and kind is PIN else None,
        None if state is ACK else "transport.classified",
    )
    return replace(base, **overrides) if overrides else base


def limit(kind: StepKind, t: int) -> CapabilityLimitation:
    return CapabilityLimitation(
        OP, spec(kind).step_id, kind, at(t), "missing_capability"
    )


def snapshot(
    kind: StepKind,
    state: StepState,
    dispatched: int = 0,
    recorded: int = 3,
    *,
    limited: bool = False,
) -> OperationStepState:
    binding = spec(kind)
    if state is PENDING:
        return OperationStepState(binding)
    if state is BUSY:
        return OperationStepState(binding, state, 1, at(dispatched))
    return OperationStepState(
        binding,
        state,
        1,
        at(dispatched),
        record(kind, RETRY if limited else state, recorded),
        limit(kind, recorded + 1) if limited else None,
    )


def fresh(
    kinds: tuple[StepKind, ...] = (UPDATE, COMMENT, PIN),
    action: Action = Action.HIDE_RESTRICTED,
    version: int | None = None,
) -> SynchronizationOperation:
    return SynchronizationOperation.create(
        OP, LISTING, action, version, NOW, tuple(map(spec, kinds))
    )


def reconstruct(*steps: OperationStepState, end: int = 9) -> SynchronizationOperation:
    return SynchronizationOperation(
        OP, LISTING, Action.HIDE_RESTRICTED, None, NOW, at(end), steps
    )


@pytest.mark.parametrize("action", list(Action))
@pytest.mark.parametrize(
    "kinds",
    [
        (),
        (CREATE,),
        (UPDATE,),
        (UPDATE, COMMENT),
        (UPDATE, COMMENT, PIN),
        (PIN,),
        (COMMENT, UPDATE),
        (UPDATE, PIN),
        (CREATE, COMMENT),
        (UPDATE, UPDATE),
        (UPDATE, COMMENT, PIN, CREATE),
    ],
)
def test_exact_action_layouts(action: Action, kinds: tuple[StepKind, ...]) -> None:
    version = (
        1 if action in (Action.INITIAL_PUBLISH, Action.REFRESH_AVAILABLE) else None
    )
    valid = (action is Action.INITIAL_PUBLISH and kinds == (CREATE,)) or (
        action not in (Action.INITIAL_PUBLISH, Action.NO_OP, Action.DEFER)
        and kinds in ((UPDATE,), (UPDATE, COMMENT), (UPDATE, COMMENT, PIN))
    )
    if valid:
        op = fresh(kinds, action, version)
        assert tuple(s.spec for s in op.steps) == tuple(map(spec, kinds))
        assert op.created_at == op.updated_at and all(
            s.state is PENDING for s in op.steps
        )
    else:
        with pytest.raises(PublicationValidationError):
            fresh(kinds, action, version)


@pytest.mark.parametrize(
    "action,kind,version",
    [
        (Action.INITIAL_PUBLISH, CREATE, None),
        (Action.REFRESH_AVAILABLE, UPDATE, True),
        (Action.REFRESH_AVAILABLE, UPDATE, 0),
        (Action.MARK_DELETED, UPDATE, 1),
        (Action.MARK_UNAVAILABLE, UPDATE, 1),
        (Action.HIDE_RESTRICTED, UPDATE, 1),
    ],
)
def test_target_version(action: Action, kind: StepKind, version: int | None) -> None:
    with pytest.raises(PublicationValidationError):
        fresh((kind,), action, version)


@pytest.mark.parametrize(
    "field,bad",
    [
        ("operation_id", LISTING),
        ("listing_id", OP),
        ("operation_id", PublicationOperationId(LISTING.value)),
        ("listing_id", PublicationListingId(spec(UPDATE).step_id.value)),
        ("steps", []),
        ("steps", (spec(UPDATE),)),
        ("updated_at", at(-1)),
        ("action", "mark_deleted"),
    ],
)
def test_bad_operation_values(field: str, bad: object) -> None:
    with pytest.raises(PublicationValidationError):
        replace(fresh(), **{field: bad})


def test_step_bindings_unique_across_types_and_steps() -> None:
    u, c, _ = fresh().steps
    for colliding in (OP.value, u.spec.step_id.value):
        other = replace(c, spec=replace(c.spec, step_id=PublicationStepId(colliding)))
        with pytest.raises(PublicationValidationError):
            reconstruct(u, other)


@pytest.mark.parametrize(
    "changes",
    [
        {"state": "pending"},
        {"attempt_number": True},
        {"attempt_number": -1},
        {"attempt_number": 1},
        {"dispatched_at": NOW},
        {"state": BUSY},
        {"outcome": record(UPDATE, RETRY, 1)},
        {"limitation": limit(UPDATE, 1)},
        {"spec": UPDATE},
    ],
)
def test_pending_contradictions(changes: dict[str, object]) -> None:
    with pytest.raises(PublicationValidationError):
        replace(snapshot(UPDATE, PENDING), **changes)


@pytest.mark.parametrize("state", [ACK, RETRY, FAILED, UNKNOWN, UNSUPPORTED])
@pytest.mark.parametrize(
    "bad",
    [
        "wrong_step",
        "wrong_kind",
        "wrong_attempt",
        "no_record",
        "time",
        "wrong_state",
        "limitation",
    ],
)
def test_attempt_state_rejects_bad_evidence(state: StepState, bad: str) -> None:
    step = snapshot(UPDATE, state)
    assert step.outcome is not None
    changes = {
        "wrong_step": {"outcome": replace(step.outcome, step_id=spec(COMMENT).step_id)},
        "wrong_kind": {"outcome": record(COMMENT, state, 3)},
        "wrong_attempt": {"outcome": replace(step.outcome, attempt_number=2)},
        "no_record": {"outcome": None},
        "time": {"dispatched_at": at(4)},
        "wrong_state": {"state": BUSY},
        "limitation": {"limitation": limit(UPDATE, 4)},
    }
    with pytest.raises(PublicationValidationError):
        replace(step, **changes[bad])


@pytest.mark.parametrize(
    "step,end",
    [
        (snapshot(UPDATE, BUSY, -1), 5),
        (snapshot(UPDATE, BUSY, 2), 1),
        (snapshot(UPDATE, ACK, 1, 4), 3),
        (
            OperationStepState(spec(UPDATE), UNSUPPORTED, limitation=limit(UPDATE, -1)),
            4,
        ),
        (OperationStepState(spec(UPDATE), UNSUPPORTED, limitation=limit(UPDATE, 5)), 4),
        (snapshot(UPDATE, UNSUPPORTED, limited=True), 3),
        (
            OperationStepState(
                spec(UPDATE),
                UNSUPPORTED,
                limitation=replace(
                    limit(UPDATE, 1), operation_id=PublicationOperationId(UUID(int=20))
                ),
            ),
            5,
        ),
    ],
)
def test_operation_lifetime_and_ownership(step: OperationStepState, end: int) -> None:
    with pytest.raises(PublicationValidationError):
        reconstruct(step, end=end)


@pytest.mark.parametrize(
    "sibling,limited",
    [
        (BUSY, False),
        (ACK, False),
        (RETRY, False),
        (FAILED, False),
        (UNSUPPORTED, False),
        (UNKNOWN, False),
        (UNSUPPORTED, True),
    ],
)
def test_r01_to_r04_reject_late_dispatch_in_every_sibling_state(
    sibling: StepState, limited: bool
) -> None:
    with pytest.raises(PublicationValidationError):
        reconstruct(
            snapshot(UPDATE, UNKNOWN, 0, 1),
            snapshot(COMMENT, sibling, 2, 3, limited=limited),
        )


@pytest.mark.parametrize("dispatched", [1, 2])
def test_r05_r06_prior_or_simultaneous_dispatch_may_receive_later_result(
    dispatched: int,
) -> None:
    op = reconstruct(
        snapshot(UPDATE, UNKNOWN, 0, 2), snapshot(COMMENT, ACK, dispatched, 3)
    )
    assert op.steps[1].outcome == record(COMMENT, ACK, 3)


@pytest.mark.parametrize("dispatched,accepted", [(3, False), (1, True)])
def test_r07_r08_minimum_uncertainty_not_tuple_order(
    dispatched: int, accepted: bool
) -> None:
    steps = snapshot(UPDATE, UNKNOWN, dispatched, 4), snapshot(COMMENT, UNKNOWN, 0, 2)
    if accepted:
        assert reconstruct(*steps).steps == steps
    else:
        with pytest.raises(PublicationValidationError):
            reconstruct(*steps)


@contextmanager
def rejected_change(op: SynchronizationOperation) -> Generator[None]:
    before = deepcopy(op)
    with pytest.raises(PublicationStateError):
        yield
    assert op == before


def dispatch(
    op: SynchronizationOperation, kind: StepKind, t: int
) -> SynchronizationOperation:
    return op._mark_step_dispatched(spec(kind).step_id, kind, at(t))


@pytest.mark.parametrize("when", [1, 2])
def test_r09_r10_unknown_blocks_equal_or_later_new_dispatch(when: int) -> None:
    op = dispatch(fresh(), UPDATE, 0).apply_outcome(record(UPDATE, UNKNOWN, 1))
    with rejected_change(op):
        dispatch(op, COMMENT, when)
    assert op.steps[1] == OperationStepState(spec(COMMENT))


def test_r11_late_sibling_evidence_and_exact_replay_after_advance() -> None:
    op = dispatch(dispatch(fresh(), UPDATE, 0), COMMENT, 1)
    unknown, late = record(UPDATE, UNKNOWN, 2), record(COMMENT, ACK, 3)
    partial = op.apply_outcome(unknown)
    assert partial.has_unknown_outcome and partial.has_in_flight_step
    current = partial.apply_outcome(late)
    assert current.has_unknown_outcome and not current.has_in_flight_step
    assert current.apply_outcome(unknown) is current
    assert current.apply_outcome(late) is current


def test_r12_to_r15_resolving_one_does_not_authorize_redispatch() -> None:
    op = dispatch(dispatch(fresh(), UPDATE, 0), COMMENT, 1)
    first, second = record(COMMENT, UNKNOWN, 2), record(UPDATE, UNKNOWN, 3)
    op = op.apply_outcome(first).apply_outcome(second)
    assert op.apply_outcome(first) is op
    resolved = record(UPDATE, RETRY, 4)
    one = op.resolve_unknown(resolved)
    assert one.steps[1].outcome == first and one.has_unknown_outcome
    with rejected_change(one):
        dispatch(one, UPDATE, 5)
    two = one.resolve_unknown(record(COMMENT, ACK, 5))
    assert not two.has_unknown_outcome and two.resolve_unknown(resolved) is two
    retry = dispatch(two, UPDATE, 5)
    assert retry.steps[0] == OperationStepState(spec(UPDATE), BUSY, 2, at(5))
    assert retry.steps[1:] == two.steps[1:]


@pytest.mark.parametrize("state", [ACK, RETRY, FAILED, UNSUPPORTED])
def test_unknown_resolution_only_with_new_known_evidence(state: StepState) -> None:
    op = dispatch(fresh(), UPDATE, 0)
    unknown, known = record(UPDATE, UNKNOWN, 1), record(UPDATE, state, 2)
    with rejected_change(op):
        op.resolve_unknown(known)
    uncertain = op.apply_outcome(unknown)
    with rejected_change(uncertain):
        uncertain.resolve_unknown(unknown)
    with rejected_change(uncertain):
        uncertain.apply_outcome(known)
    resolved = uncertain.resolve_unknown(known)
    assert resolved.steps[0].dispatched_at == op.steps[0].dispatched_at
    assert resolved.steps[0].attempt_number == 1
    assert resolved.resolve_unknown(known) is resolved


@pytest.mark.parametrize(
    "bad",
    [
        replace(record(UPDATE, ACK, 2), step_id=PublicationStepId(UUID(int=999))),
        replace(record(UPDATE, ACK, 2), step_id=spec(COMMENT).step_id),
        record(UPDATE, ACK, 2, attempt=2),
        record(UPDATE, ACK, 0),
    ],
)
def test_correlation_and_chronology_guard_replacement(bad: StepOutcomeRecord) -> None:
    op = dispatch(fresh(), UPDATE, 1)
    with rejected_change(op):
        op.apply_outcome(bad)
    assert op.steps[0].state is BUSY


def test_conflicting_outcome_replays_and_retry_attempt_correlation() -> None:
    failed = record(UPDATE, RETRY, 2)
    op = dispatch(fresh(), UPDATE, 1).apply_outcome(failed)
    assert op.apply_outcome(failed) is op
    for bad in (
        replace(failed, error_code="other"),
        replace(failed, recorded_at=at(3)),
    ):
        with rejected_change(op):
            op.apply_outcome(bad)
    retry = dispatch(op, UPDATE, 3)
    with rejected_change(retry):
        retry.apply_outcome(failed)
    assert retry.apply_outcome(record(UPDATE, ACK, 4, attempt=2)).steps[0].state is ACK


@pytest.mark.parametrize("state", [BUSY, ACK, FAILED, UNKNOWN, UNSUPPORTED])
def test_cannot_repeat_dispatch_except_recoverable(state: StepState) -> None:
    op = reconstruct(snapshot(UPDATE, state))
    with rejected_change(op):
        dispatch(op, UPDATE, 10)


def test_wrong_binding_and_regressing_dispatch() -> None:
    op = fresh()
    with rejected_change(op):
        op._mark_step_dispatched(spec(COMMENT).step_id, UPDATE, at(0))
    with rejected_change(op):
        dispatch(op, UPDATE, -1)
    with rejected_change(op):
        op.apply_outcome(record(UPDATE, ACK, 2))


def test_create_uncertainty_requires_explicit_same_attempt_confirmation() -> None:
    fresh_create = fresh((CREATE,), Action.INITIAL_PUBLISH, 7)
    uncertain = dispatch(fresh_create, CREATE, 0).apply_outcome(
        record(CREATE, UNKNOWN, 1)
    )
    ack = record(CREATE, ACK, 2)
    for prohibited in (
        lambda: dispatch(uncertain, CREATE, 3),
        lambda: uncertain.apply_outcome(ack),
    ):
        with rejected_change(uncertain):
            prohibited()
    accepted = uncertain.resolve_unknown(ack)
    assert accepted.is_fully_acknowledged and not accepted.has_unknown_outcome
    assert accepted.operation_id == OP and accepted.steps[0].attempt_number == 1
    assert accepted.resolve_unknown(ack) is accepted
    with rejected_change(accepted):
        accepted.resolve_unknown(
            replace(
                ack,
                acknowledged_channel_post=replace(
                    POST, message_id=TelegramChannelMessageId(31)
                ),
            )
        )


@pytest.mark.parametrize(
    "pin_state", [BUSY, ACK, RETRY, FAILED, UNSUPPORTED, UNKNOWN, "undispatched"]
)
@pytest.mark.parametrize(
    "comment_state", [PENDING, BUSY, RETRY, FAILED, UNSUPPORTED, UNKNOWN]
)
def test_pin_requires_same_operation_acknowledged_comment_for_any_nonpending_state(
    pin_state: StepState | Literal["undispatched"], comment_state: StepState
) -> None:
    pin = (
        OperationStepState(spec(PIN), UNSUPPORTED, limitation=limit(PIN, 2))
        if pin_state == "undispatched"
        else snapshot(PIN, pin_state, 1, 2)
    )
    with pytest.raises(PublicationValidationError):
        reconstruct(snapshot(UPDATE, ACK), snapshot(COMMENT, comment_state), pin)


@pytest.mark.parametrize("undispatched", [True, False])
@pytest.mark.parametrize("pin_time,valid", [(2, False), (3, True), (4, True)])
def test_pin_correlates_comment_evidence_to_real_dispatch_or_limitation(
    undispatched: bool, pin_time: int, valid: bool
) -> None:
    pin = (
        OperationStepState(spec(PIN), UNSUPPORTED, limitation=limit(PIN, pin_time))
        if undispatched
        else snapshot(PIN, ACK, pin_time, 6)
    )
    steps = snapshot(UPDATE, ACK), snapshot(COMMENT, ACK, 1, 3), pin
    if valid:
        assert reconstruct(*steps).steps == steps
    else:
        with pytest.raises(PublicationValidationError):
            reconstruct(*steps)


@pytest.mark.parametrize(
    "target",
    [
        replace(COMMENT_ID, message_id=TelegramChannelMessageId(99)),
        replace(
            COMMENT_ID, thread=replace(THREAD, discussion_chat=TelegramChatId(-36))
        ),
        replace(
            COMMENT_ID,
            thread=replace(THREAD, root_message_id=TelegramChannelMessageId(12)),
        ),
        replace(
            COMMENT_ID,
            thread=replace(
                THREAD, channel_post=replace(POST, channel_chat=TelegramChatId(-100))
            ),
        ),
        replace(
            COMMENT_ID,
            thread=replace(
                THREAD,
                channel_post=replace(POST, message_id=TelegramChannelMessageId(99)),
            ),
        ),
    ],
)
def test_pin_full_target_equality_on_mutation_and_reconstruction(
    target: StatusCommentIdentity,
) -> None:
    op = reconstruct(
        snapshot(UPDATE, ACK), snapshot(COMMENT, ACK), snapshot(PIN, BUSY, 4)
    )
    bad = record(PIN, ACK, 10, acknowledged_pin_target=target)
    with rejected_change(op):
        op.apply_outcome(bad)
    with pytest.raises(PublicationValidationError):
        replace(
            op,
            steps=(*op.steps[:2], replace(op.steps[2], state=ACK, outcome=bad)),
            updated_at=at(10),
        )
    assert op.apply_outcome(record(PIN, ACK, 10)).is_fully_acknowledged


def test_acknowledged_channel_update_unsupported_comment_keeps_pin_pending() -> None:
    after_update = dispatch(fresh(), UPDATE, 0).apply_outcome(record(UPDATE, ACK, 1))
    limitation = limit(COMMENT, 2)
    partial = after_update.record_capability_limitation(limitation)
    assert partial.steps[0] == after_update.steps[0]
    assert partial.steps[1] == OperationStepState(
        spec(COMMENT), UNSUPPORTED, limitation=limitation
    )
    assert partial.steps[2] == OperationStepState(spec(PIN))
    assert partial.has_limitation and not partial.is_fully_acknowledged
    assert partial.record_capability_limitation(limitation) is partial
    with rejected_change(partial):
        dispatch(partial, PIN, 3)
    with rejected_change(partial):
        partial.record_capability_limitation(limit(PIN, 3))


@pytest.mark.parametrize("attempted", [True, False])
def test_partial_success_pin_unsupported_forms_remain_distinct(attempted: bool) -> None:
    op = reconstruct(
        snapshot(UPDATE, ACK), snapshot(COMMENT, ACK), snapshot(PIN, PENDING)
    )
    after = (
        dispatch(op, PIN, 9).apply_outcome(record(PIN, UNSUPPORTED, 10))
        if attempted
        else op.record_capability_limitation(limit(PIN, 10))
    )
    u, c, pin = after.steps
    assert (u, c) == op.steps[:2] and pin.state is UNSUPPORTED
    assert (
        pin.dispatched_at is not None,
        pin.outcome is not None,
        pin.limitation is None,
    ) == (attempted,) * 3
    assert pin.attempt_number == int(attempted)
    assert after.has_limitation and not after.is_fully_acknowledged


def test_limitation_after_real_failure_keeps_attempt_and_replay_cannot_weaken() -> None:
    failure = record(COMMENT, RETRY, 1)
    op = dispatch(fresh(), COMMENT, 0).apply_outcome(failure)
    lim = limit(COMMENT, 2)
    after = op.record_capability_limitation(lim)
    assert after.steps[1] == OperationStepState(
        spec(COMMENT), UNSUPPORTED, 1, at(0), failure, lim
    )
    later = dispatch(after, UPDATE, 3)
    assert later.record_capability_limitation(lim) is later
    assert later.apply_outcome(failure) is later
    assert later.resolve_unknown(failure) is later
    for attempt in (
        lambda: dispatch(later, COMMENT, 4),
        lambda: later.record_capability_limitation(
            replace(lim, reason_code="different")
        ),
        lambda: later.apply_outcome(record(COMMENT, ACK, 4)),
    ):
        with rejected_change(later):
            attempt()


@pytest.mark.parametrize("state", [BUSY, ACK, FAILED, UNKNOWN, UNSUPPORTED])
def test_established_limitation_cannot_replace_other_states(state: StepState) -> None:
    op = reconstruct(snapshot(UPDATE, state))
    with rejected_change(op):
        op.record_capability_limitation(limit(UPDATE, 10))
    assert op.has_permanent_failure == (state is FAILED)


@pytest.mark.parametrize(
    "bad",
    [
        replace(limit(UPDATE, 1), operation_id=PublicationOperationId(UUID(int=20))),
        replace(limit(UPDATE, 1), step_kind=PIN),
        replace(limit(UPDATE, 1), step_id=spec(CREATE).step_id),
        limit(UPDATE, -1),
    ],
)
def test_limitation_rejects_bad_binding_or_time(bad: CapabilityLimitation) -> None:
    op = fresh()
    with rejected_change(op):
        op.record_capability_limitation(bad)


@pytest.mark.parametrize(
    "make",
    [
        lambda: replace(
            snapshot(UPDATE, UNSUPPORTED, limited=True), limitation=limit(UPDATE, 2)
        ),
        lambda: replace(
            snapshot(UPDATE, UNSUPPORTED, limited=True),
            outcome=record(UPDATE, UNKNOWN, 3),
        ),
        lambda: replace(
            snapshot(UPDATE, UNSUPPORTED, limited=True), limitation=limit(COMMENT, 4)
        ),
        lambda: replace(snapshot(UPDATE, UNSUPPORTED, limited=True), outcome=None),
        lambda: OperationStepState(
            spec(UPDATE), UNSUPPORTED, 0, at(0), limitation=limit(UPDATE, 2)
        ),
        lambda: OperationStepState(
            spec(UPDATE),
            UNSUPPORTED,
            outcome=record(UPDATE, RETRY, 1),
            limitation=limit(UPDATE, 2),
        ),
    ],
)
def test_invalid_capability_reconstruction(
    make: Callable[[], OperationStepState],
) -> None:
    with pytest.raises(PublicationValidationError):
        make()


def test_internal_dispatch_returns_only_state_and_no_public_execution_surface() -> None:
    op = fresh()
    public_calls = {
        name
        for name in dir(op)
        if not name.startswith("_") and callable(getattr(op, name))
    }
    assert public_calls == {
        "create",
        "apply_outcome",
        "resolve_unknown",
        "record_capability_limitation",
    }
    sent = dispatch(op, UPDATE, 0)
    assert type(sent) is SynchronizationOperation
    assert sent.steps[0] == OperationStepState(spec(UPDATE), BUSY, 1, at(0))


@pytest.mark.parametrize(
    "method", ["apply_outcome", "resolve_unknown", "record_capability_limitation"]
)
def test_mutations_require_exact_evidence_type(method: str) -> None:
    op = fresh()
    before = deepcopy(op)
    with pytest.raises(PublicationValidationError):
        getattr(op, method)(object())
    assert op == before
