"""Application behavior for returned delivery evidence."""

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from runpy import run_path
from typing import Protocol, cast
from uuid import UUID

import pytest

from marketplace.delivery_evidence.application import (
    ApplyResult,
    AttemptBinding,
    BoundEvidence,
    CallerContext,
    DeliveryEvidenceApplication,
    EvidenceAuthorizationError,
    EvidenceBindingError,
    EvidenceConflictError,
    EvidenceStorageError,
    EvidenceTransaction,
    JobBinding,
    SourceBinding,
)
from marketplace.delivery_evidence.domain import (
    AttemptId,
    DeliveryEvidenceValidationError,
    DeliveryJobId,
    OutcomeEventId,
    OutcomeStatus,
    ReturnedDeliveryEvidence,
    SourceEventId,
)


class _MemoryStore(Protocol):
    source_records: tuple[SourceBinding, ...]
    job_records: tuple[JobBinding, ...]
    attempt_records: tuple[AttemptBinding, ...]
    facts: tuple[BoundEvidence, ...]
    event_index: dict[OutcomeEventId, BoundEvidence]
    attempt_index: dict[AttemptId, BoundEvidence]
    source_job_index: dict[SourceEventId, DeliveryJobId]
    job_source_index: dict[DeliveryJobId, SourceEventId]
    transaction_entries: int
    active_transactions: int
    entry_active_counts: list[int]
    pause_next_commit: bool
    precommit_reached: asyncio.Event
    resume_commit: asyncio.Event
    fail_at: str | None
    report_competition_once: bool

    def transaction(self) -> AbstractAsyncContextManager[EvidenceTransaction]: ...


type _State = tuple[
    tuple[BoundEvidence, ...],
    dict[OutcomeEventId, BoundEvidence],
    dict[AttemptId, BoundEvidence],
    dict[SourceEventId, DeliveryJobId],
    dict[DeliveryJobId, SourceEventId],
]

_MEMORY = run_path(str(Path(__file__).with_name("in_memory.py")))
_Store = cast(
    Callable[[SourceBinding, JobBinding, AttemptBinding], _MemoryStore],
    _MEMORY["InMemoryEvidenceStore"],
)
_EVENT_TYPE = "notification.delivery.outcome.v1"
_CALLER = CallerContext("notification", True)


def _store() -> _MemoryStore:
    return _Store(
        SourceBinding(
            SourceEventId(UUID(int=20)),
            DeliveryJobId(UUID(int=30)),
            UUID(int=60),
            UUID(int=70),
            "synthetic.evidence.v1",
            None,
            True,
        ),
        JobBinding(
            DeliveryJobId(UUID(int=30)),
            SourceEventId(UUID(int=20)),
            UUID(int=60),
            UUID(int=70),
        ),
        AttemptBinding(AttemptId(UUID(int=40)), DeliveryJobId(UUID(int=30))),
    )


def _evidence() -> ReturnedDeliveryEvidence:
    return ReturnedDeliveryEvidence(
        OutcomeEventId(UUID(int=10)),
        SourceEventId(UUID(int=20)),
        DeliveryJobId(UUID(int=30)),
        AttemptId(UUID(int=40)),
        "synthetic.evidence.v1",
        OutcomeStatus.UNKNOWN,
        datetime(2026, 12, 31, 16, tzinfo=UTC),
        None,
    )


def _expected_fact() -> BoundEvidence:
    return BoundEvidence(_evidence(), UUID(int=60), UUID(int=70))


@pytest.mark.anyio
async def test_first_valid_application_records_exact_bound_fact() -> None:
    store = _store()
    result = await DeliveryEvidenceApplication(store.transaction).apply(
        _EVENT_TYPE, _evidence(), _CALLER
    )
    assert store.facts == (_expected_fact(),)
    assert result is ApplyResult.APPLIED
    assert store.transaction_entries == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "caller",
    [
        None,
        CallerContext("gateway", True),
        CallerContext("notification", False),
        {"service": "notification", "authenticated": True},
        replace(_CALLER, authenticated=1),  # type: ignore[arg-type]
    ],
)
@pytest.mark.parametrize("replay", [False, True])
async def test_authorization_required_before_any_transaction(
    caller: object, replay: bool
) -> None:
    store = _store()
    if replay:
        store.facts = (_expected_fact(),)
    before = store.facts
    with pytest.raises(EvidenceAuthorizationError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, _evidence(), cast(CallerContext, caller)
        )
    assert store.facts == before
    assert store.transaction_entries == 0


@pytest.mark.anyio
@pytest.mark.parametrize("version", ["notification.delivery.outcome.v2", "", None])
async def test_incompatible_event_version_rejected_before_transaction(
    version: object,
) -> None:
    store = _store()
    with pytest.raises(DeliveryEvidenceValidationError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            cast(str, version), _evidence(), _CALLER
        )
    assert store.facts == ()
    assert store.transaction_entries == 0


@pytest.mark.anyio
@pytest.mark.parametrize("payload", [None, {"attempt_id": UUID(int=40)}])
async def test_unsupported_payload_shape_rejected_before_transaction(
    payload: object,
) -> None:
    store = _store()
    with pytest.raises(DeliveryEvidenceValidationError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, cast(ReturnedDeliveryEvidence, payload), _CALLER
        )
    assert store.facts == ()
    assert store.transaction_entries == 0


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "records", ["source_records", "job_records", "attempt_records"]
)
@pytest.mark.parametrize("ambiguous", [False, True])
async def test_requires_exactly_one_independent_binding(
    records: str, ambiguous: bool
) -> None:
    store = _store()
    original = getattr(store, records)
    setattr(store, records, original * 2 if ambiguous else ())
    with pytest.raises(EvidenceBindingError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, _evidence(), _CALLER
        )
    assert store.facts == ()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("records", "field", "different"),
    [
        ("source_records", "delivery_job_id", DeliveryJobId(UUID(int=31))),
        ("job_records", "source_event_id", SourceEventId(UUID(int=21))),
        ("job_records", "business_reference", UUID(int=61)),
        ("job_records", "recipient_id", UUID(int=71)),
        ("attempt_records", "delivery_job_id", DeliveryJobId(UUID(int=31))),
        ("source_records", "category", "synthetic.other.v1"),
        ("source_records", "correlation_id", "trusted-correlation"),
        ("source_records", "evidence_required", False),
    ],
)
async def test_independent_authority_mismatches_are_rejected(
    records: str, field: str, different: object
) -> None:
    store = _store()
    original = getattr(store, records)[0]
    setattr(store, records, (replace(original, **{field: different}),))
    with pytest.raises(EvidenceBindingError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, _evidence(), _CALLER
        )
    assert store.facts == ()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("field", "different"),
    [
        ("source_event_id", SourceEventId(UUID(int=21))),
        ("delivery_job_id", DeliveryJobId(UUID(int=31))),
        ("attempt_id", AttemptId(UUID(int=41))),
        ("category", "synthetic.other.v1"),
        ("correlation_id", "untrusted-correlation"),
    ],
)
async def test_incoming_identity_cannot_establish_authority(
    field: str, different: object
) -> None:
    store = _store()
    with pytest.raises(EvidenceBindingError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, replace(_evidence(), **{field: different}), _CALLER
        )
    assert store.facts == ()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "category", ["listing.moderation.approved.v1", "listing.moderation.rejected.v1"]
)
@pytest.mark.parametrize("evidence_required", [True, False])
async def test_moderation_categories_remain_forward_only(
    category: str, evidence_required: bool
) -> None:
    store = _store()
    store.source_records = (
        replace(
            store.source_records[0],
            category=category,
            evidence_required=evidence_required,
        ),
    )
    with pytest.raises(EvidenceBindingError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, replace(_evidence(), category=category), _CALLER
        )
    assert store.facts == ()


@pytest.mark.anyio
@pytest.mark.parametrize("incoming", [None, "different-correlation"])
async def test_required_correlation_agreement_including_none(
    incoming: str | None,
) -> None:
    store = _store()
    store.source_records = (
        replace(store.source_records[0], correlation_id="trusted-correlation"),
    )
    with pytest.raises(EvidenceBindingError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, replace(_evidence(), correlation_id=incoming), _CALLER
        )
    assert store.facts == ()


@pytest.mark.anyio
async def test_matching_non_null_correlation_is_valid() -> None:
    store = _store()
    evidence = replace(_evidence(), correlation_id="trusted-correlation")
    store.source_records = (
        replace(store.source_records[0], correlation_id=evidence.correlation_id),
    )
    result = await DeliveryEvidenceApplication(store.transaction).apply(
        _EVENT_TYPE, evidence, _CALLER
    )
    assert result is ApplyResult.APPLIED
    assert store.facts == (BoundEvidence(evidence, UUID(int=60), UUID(int=70)),)


def _state(store: _MemoryStore) -> _State:
    return (
        store.facts,
        store.event_index.copy(),
        store.attempt_index.copy(),
        store.source_job_index.copy(),
        store.job_source_index.copy(),
    )


async def _applied_store() -> _MemoryStore:
    store = _store()
    app = DeliveryEvidenceApplication(store.transaction)
    assert await app.apply(_EVENT_TYPE, _evidence(), _CALLER) is ApplyResult.APPLIED
    return store


@pytest.mark.anyio
async def test_exact_authorized_replay_preserves_all_committed_state() -> None:
    store = await _applied_store()
    before = _state(store)
    result = await DeliveryEvidenceApplication(store.transaction).apply(
        _EVENT_TYPE, _evidence(), _CALLER
    )
    assert _state(store) == before
    assert result is ApplyResult.DUPLICATE


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("field", "different"),
    [
        ("outcome_status", OutcomeStatus.ACKNOWLEDGED),
        ("recorded_at", datetime(2026, 12, 31, 17, tzinfo=UTC)),
        ("outcome_event_id", OutcomeEventId(UUID(int=11))),
    ],
)
async def test_conflicting_event_or_attempt_identity_rejected(
    field: str, different: object
) -> None:
    store = await _applied_store()
    before = _state(store)
    with pytest.raises(EvidenceConflictError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, replace(_evidence(), **{field: different}), _CALLER
        )
    assert _state(store) == before


@pytest.mark.anyio
@pytest.mark.parametrize("index_name", ["event_index", "attempt_index"])
async def test_missing_one_deduplication_index_is_not_duplicate_success(
    index_name: str,
) -> None:
    store = await _applied_store()
    getattr(store, index_name).clear()
    before = _state(store)
    with pytest.raises(EvidenceConflictError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, _evidence(), _CALLER
        )
    assert _state(store) == before


@pytest.mark.anyio
async def test_divergent_deduplication_indexes_are_not_duplicate_success() -> None:
    store = await _applied_store()
    second = replace(
        _evidence(),
        outcome_event_id=OutcomeEventId(UUID(int=11)),
        attempt_id=AttemptId(UUID(int=41)),
    )
    store.attempt_records += (
        AttemptBinding(AttemptId(UUID(int=41)), DeliveryJobId(UUID(int=30))),
    )
    app = DeliveryEvidenceApplication(store.transaction)
    assert await app.apply(_EVENT_TYPE, second, _CALLER) is ApplyResult.APPLIED
    before = _state(store)
    with pytest.raises(EvidenceConflictError):
        await app.apply(
            _EVENT_TYPE,
            replace(second, outcome_event_id=OutcomeEventId(UUID(int=10))),
            _CALLER,
        )
    assert _state(store) == before


@pytest.mark.anyio
@pytest.mark.parametrize("field", ["business_reference", "recipient_id"])
async def test_replay_rejects_changed_authoritative_association(field: str) -> None:
    store = await _applied_store()
    store.source_records = (replace(store.source_records[0], **{field: UUID(int=80)}),)
    store.job_records = (replace(store.job_records[0], **{field: UUID(int=80)}),)
    before = _state(store)
    with pytest.raises(EvidenceConflictError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, _evidence(), _CALLER
        )
    assert _state(store) == before


@pytest.mark.anyio
async def test_same_source_cannot_be_rebound_to_another_job() -> None:
    store = await _applied_store()
    new_job = DeliveryJobId(UUID(int=31))
    new_attempt = AttemptId(UUID(int=41))
    store.source_records = (replace(store.source_records[0], delivery_job_id=new_job),)
    store.job_records = (replace(store.job_records[0], delivery_job_id=new_job),)
    store.attempt_records = (AttemptBinding(new_attempt, new_job),)
    evidence = replace(
        _evidence(),
        outcome_event_id=OutcomeEventId(UUID(int=11)),
        delivery_job_id=new_job,
        attempt_id=new_attempt,
    )
    before = _state(store)
    with pytest.raises(EvidenceConflictError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, evidence, _CALLER
        )
    assert _state(store) == before


@pytest.mark.anyio
async def test_same_job_cannot_be_rebound_to_another_source() -> None:
    store = await _applied_store()
    new_source = SourceEventId(UUID(int=21))
    new_attempt = AttemptId(UUID(int=41))
    store.source_records = (
        replace(store.source_records[0], source_event_id=new_source),
    )
    store.job_records = (replace(store.job_records[0], source_event_id=new_source),)
    store.attempt_records = (AttemptBinding(new_attempt, DeliveryJobId(UUID(int=30))),)
    evidence = replace(
        _evidence(),
        outcome_event_id=OutcomeEventId(UUID(int=11)),
        source_event_id=new_source,
        attempt_id=new_attempt,
    )
    before = _state(store)
    with pytest.raises(EvidenceConflictError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, evidence, _CALLER
        )
    assert _state(store) == before


@pytest.mark.anyio
async def test_attempt_cannot_be_rebound_to_another_delivery_with_fresh_event() -> None:
    store = await _applied_store()
    new_source = SourceEventId(UUID(int=21))
    new_job = DeliveryJobId(UUID(int=31))
    store.source_records = (
        replace(
            store.source_records[0], source_event_id=new_source, delivery_job_id=new_job
        ),
    )
    store.job_records = (
        replace(
            store.job_records[0], source_event_id=new_source, delivery_job_id=new_job
        ),
    )
    store.attempt_records = (AttemptBinding(AttemptId(UUID(int=40)), new_job),)
    evidence = replace(
        _evidence(),
        outcome_event_id=OutcomeEventId(UUID(int=11)),
        source_event_id=new_source,
        delivery_job_id=new_job,
    )
    before = _state(store)
    with pytest.raises(EvidenceConflictError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, evidence, _CALLER
        )
    assert _state(store) == before


@pytest.mark.anyio
@pytest.mark.parametrize("index_name", ["source_job_index", "job_source_index"])
async def test_replay_with_incomplete_committed_association_is_rejected(
    index_name: str,
) -> None:
    store = await _applied_store()
    getattr(store, index_name).clear()
    before = _state(store)
    with pytest.raises(EvidenceConflictError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, _evidence(), _CALLER
        )
    assert _state(store) == before


@pytest.mark.anyio
@pytest.mark.parametrize("delta", [timedelta(0), timedelta(hours=-1)])
async def test_distinct_attempt_history_preserves_actual_outcomes(
    delta: timedelta,
) -> None:
    store = await _applied_store()
    original = _expected_fact()
    second = replace(
        _evidence(),
        outcome_event_id=OutcomeEventId(UUID(int=11)),
        attempt_id=AttemptId(UUID(int=41)),
        outcome_status=OutcomeStatus.TERMINAL_FAILURE,
        recorded_at=_evidence().recorded_at + delta,
    )
    store.attempt_records += (
        AttemptBinding(AttemptId(UUID(int=41)), DeliveryJobId(UUID(int=30))),
    )
    app = DeliveryEvidenceApplication(store.transaction)
    assert await app.apply(_EVENT_TYPE, second, _CALLER) is ApplyResult.APPLIED
    assert store.facts == (original, BoundEvidence(second, UUID(int=60), UUID(int=70)))
    assert store.event_index[OutcomeEventId(UUID(int=10))] == original
    assert store.attempt_index[AttemptId(UUID(int=40))] == original
    assert store.source_job_index == {
        SourceEventId(UUID(int=20)): DeliveryJobId(UUID(int=30))
    }
    assert store.job_source_index == {
        DeliveryJobId(UUID(int=30)): SourceEventId(UUID(int=20))
    }


async def _start_precommit(
    store: _MemoryStore, evidence: ReturnedDeliveryEvidence
) -> asyncio.Task[ApplyResult]:
    store.pause_next_commit = True
    task = asyncio.create_task(
        DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, evidence, _CALLER
        )
    )
    await asyncio.wait_for(store.precommit_reached.wait(), timeout=2)
    return task


@pytest.mark.anyio
async def test_concurrent_identical_application_reconciles_after_transaction_exit() -> (
    None
):
    store = _store()
    waiting = await _start_precommit(store, _evidence())
    app = DeliveryEvidenceApplication(store.transaction)
    try:
        assert store.facts == ()
        assert await app.apply(_EVENT_TYPE, _evidence(), _CALLER) is ApplyResult.APPLIED
        winner_state = _state(store)
    finally:
        store.resume_commit.set()
    assert await waiting is ApplyResult.DUPLICATE
    assert _state(store) == winner_state
    assert store.transaction_entries == 3
    assert store.entry_active_counts == [0, 1, 0]
    assert store.active_transactions == 0


@pytest.mark.anyio
@pytest.mark.parametrize("collision", ["event", "attempt"])
@pytest.mark.parametrize("reverse", [False, True])
async def test_concurrent_identity_conflict_preserves_winner(
    collision: str, reverse: bool
) -> None:
    store = _store()
    if collision == "event":
        store.attempt_records += (
            AttemptBinding(AttemptId(UUID(int=41)), DeliveryJobId(UUID(int=30))),
        )
        other = replace(_evidence(), attempt_id=AttemptId(UUID(int=41)))
    else:
        other = replace(_evidence(), outcome_event_id=OutcomeEventId(UUID(int=11)))
    first, second = (other, _evidence()) if reverse else (_evidence(), other)
    waiting = await _start_precommit(store, first)
    app = DeliveryEvidenceApplication(store.transaction)
    try:
        assert await app.apply(_EVENT_TYPE, second, _CALLER) is ApplyResult.APPLIED
        winner_state = _state(store)
    finally:
        store.resume_commit.set()
    with pytest.raises(EvidenceConflictError):
        await waiting
    assert _state(store) == winner_state
    assert store.active_transactions == 0


@pytest.mark.anyio
@pytest.mark.parametrize("association", ["source", "job", "attempt"])
async def test_concurrent_reassignment_does_not_publish_stale_binding(
    association: str,
) -> None:
    store = _store()
    waiting = await _start_precommit(store, _evidence())
    source_id = SourceEventId(UUID(int=20 if association == "source" else 21))
    job_id = DeliveryJobId(UUID(int=30 if association == "job" else 31))
    attempt_id = AttemptId(UUID(int=40 if association == "attempt" else 41))
    store.source_records = (
        replace(
            store.source_records[0], source_event_id=source_id, delivery_job_id=job_id
        ),
    )
    store.job_records = (
        replace(
            store.job_records[0], source_event_id=source_id, delivery_job_id=job_id
        ),
    )
    store.attempt_records = (AttemptBinding(attempt_id, job_id),)
    winner = replace(
        _evidence(),
        outcome_event_id=OutcomeEventId(UUID(int=11)),
        source_event_id=source_id,
        delivery_job_id=job_id,
        attempt_id=attempt_id,
    )
    try:
        assert (
            await DeliveryEvidenceApplication(store.transaction).apply(
                _EVENT_TYPE, winner, _CALLER
            )
            is ApplyResult.APPLIED
        )
        winner_state = _state(store)
    finally:
        store.resume_commit.set()
    with pytest.raises((EvidenceBindingError, EvidenceConflictError)):
        await waiting
    assert _state(store) == winner_state
    assert store.active_transactions == 0


@pytest.mark.anyio
@pytest.mark.parametrize("field", ["business_reference", "recipient_id"])
async def test_stale_authority_rejected_at_commit_preserving_history(
    field: str,
) -> None:
    store = await _applied_store()
    evidence = replace(
        _evidence(),
        outcome_event_id=OutcomeEventId(UUID(int=11)),
        attempt_id=AttemptId(UUID(int=41)),
    )
    store.attempt_records += (
        AttemptBinding(AttemptId(UUID(int=41)), DeliveryJobId(UUID(int=30))),
    )
    before = _state(store)
    waiting = await _start_precommit(store, evidence)
    try:
        assert _state(store) == before
        store.source_records = (
            replace(store.source_records[0], **{field: UUID(int=80)}),
        )
        store.job_records = (replace(store.job_records[0], **{field: UUID(int=80)}),)
    finally:
        store.resume_commit.set()
    with pytest.raises((EvidenceBindingError, EvidenceConflictError)):
        await waiting
    assert _state(store) == before
    assert store.active_transactions == 0


@pytest.mark.anyio
@pytest.mark.parametrize("index_name", ["event_index", "attempt_index"])
async def test_competing_committed_winner_with_incomplete_index_rejected(
    index_name: str,
) -> None:
    store = _store()
    waiting = await _start_precommit(store, _evidence())
    try:
        assert (
            await DeliveryEvidenceApplication(store.transaction).apply(
                _EVENT_TYPE, _evidence(), _CALLER
            )
            is ApplyResult.APPLIED
        )
        getattr(store, index_name).clear()
        winner_state = _state(store)
    finally:
        store.resume_commit.set()
    with pytest.raises(EvidenceConflictError):
        await waiting
    assert _state(store) == winner_state
    assert store.active_transactions == 0


def _second_attempt(store: _MemoryStore) -> ReturnedDeliveryEvidence:
    store.attempt_records += (
        AttemptBinding(AttemptId(UUID(int=41)), DeliveryJobId(UUID(int=30))),
    )
    return replace(
        _evidence(),
        outcome_event_id=OutcomeEventId(UUID(int=11)),
        attempt_id=AttemptId(UUID(int=41)),
        outcome_status=OutcomeStatus.ACKNOWLEDGED,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure_at",
    ["source", "job", "attempt", "event_index", "stage", "precommit", "postcommit"],
)
async def test_storage_fault_distinguishable_with_atomic_state_and_retry(
    failure_at: str,
) -> None:
    store = await _applied_store()
    evidence = _second_attempt(store)
    before = _state(store)
    app = DeliveryEvidenceApplication(store.transaction)
    store.fail_at = failure_at
    observed: Exception | None = None
    try:
        await app.apply(_EVENT_TYPE, evidence, _CALLER)
    except (OSError, EvidenceStorageError) as exc:
        observed = exc
    if failure_at == "postcommit":
        fact = BoundEvidence(evidence, UUID(int=60), UUID(int=70))
        assert store.facts == before[0] + (fact,)
        assert store.event_index == before[1] | {evidence.outcome_event_id: fact}
        assert store.attempt_index == before[2] | {evidence.attempt_id: fact}
        assert store.source_job_index == before[3]
        assert store.job_source_index == before[4]
        after_commit = _state(store)
        assert await app.apply(_EVENT_TYPE, evidence, _CALLER) is ApplyResult.DUPLICATE
        assert _state(store) == after_commit
    else:
        assert _state(store) == before
        assert await app.apply(_EVENT_TYPE, evidence, _CALLER) is ApplyResult.APPLIED
        assert len(store.facts) == len(before[0]) + 1
        assert await app.apply(_EVENT_TYPE, evidence, _CALLER) is ApplyResult.DUPLICATE
    assert store.active_transactions == 0
    assert type(observed) is EvidenceStorageError
    assert "private-storage-diagnostic" not in repr(observed)
    assert observed.__cause__ is None


@pytest.mark.anyio
@pytest.mark.parametrize("barrier", ["stage", "precommit", "postcommit"])
async def test_actual_task_cancellation_preserves_transaction_boundary(
    barrier: str,
) -> None:
    store = await _applied_store()
    evidence = _second_attempt(store)
    before = _state(store)
    app = DeliveryEvidenceApplication(store.transaction)
    setattr(
        store, f"pause_next_{'commit' if barrier == 'precommit' else barrier}", True
    )
    reached = getattr(store, f"{barrier}_reached")
    waiting = asyncio.create_task(app.apply(_EVENT_TYPE, evidence, _CALLER))
    await asyncio.wait_for(reached.wait(), timeout=2)
    if barrier == "postcommit":
        fact = BoundEvidence(evidence, UUID(int=60), UUID(int=70))
        assert store.facts == before[0] + (fact,)
        assert store.event_index == before[1] | {evidence.outcome_event_id: fact}
        assert store.attempt_index == before[2] | {evidence.attempt_id: fact}
        assert store.source_job_index == before[3]
        assert store.job_source_index == before[4]
    else:
        assert _state(store) == before
    checkpoint = _state(store)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert _state(store) == checkpoint
    assert store.active_transactions == 0
    result = await app.apply(_EVENT_TYPE, evidence, _CALLER)
    assert result is (
        ApplyResult.DUPLICATE if barrier == "postcommit" else ApplyResult.APPLIED
    )
    assert len(store.facts) == len(before[0]) + 1
    assert await app.apply(_EVENT_TYPE, evidence, _CALLER) is ApplyResult.DUPLICATE


@pytest.mark.anyio
async def test_reported_commit_competition_without_winner_rejects_reconciliation() -> (
    None
):
    store = await _applied_store()
    evidence = _second_attempt(store)
    before = _state(store)
    store.report_competition_once = True
    with pytest.raises(EvidenceConflictError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, evidence, _CALLER
        )
    assert _state(store) == before
    assert store.entry_active_counts[-2:] == [0, 0]
    assert store.active_transactions == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("field", "different"),
    [
        ("business_reference", UUID(int=80)),
        ("recipient_id", UUID(int=80)),
        ("category", "synthetic.changed.v1"),
        ("correlation_id", "changed-correlation"),
    ],
)
async def test_new_attempt_rejects_changed_logical_delivery_authority(
    field: str, different: object
) -> None:
    store = await _applied_store()
    evidence = _second_attempt(store)
    store.source_records = (replace(store.source_records[0], **{field: different}),)
    if field in {"business_reference", "recipient_id"}:
        store.job_records = (replace(store.job_records[0], **{field: different}),)
    else:
        evidence = replace(evidence, **{field: different})
    before = _state(store)
    with pytest.raises(EvidenceConflictError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, evidence, _CALLER
        )
    assert _state(store) == before


@pytest.mark.anyio
async def test_both_missing_deduplication_indexes_cannot_hide_prior_fact() -> None:
    store = await _applied_store()
    store.event_index.clear()
    store.attempt_index.clear()
    before = _state(store)
    with pytest.raises(EvidenceConflictError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, _evidence(), _CALLER
        )
    assert _state(store) == before


@pytest.mark.anyio
async def test_indexes_pointing_to_absent_committed_fact_cannot_prove_duplicate() -> (
    None
):
    store = await _applied_store()
    store.facts = ()
    before = _state(store)
    with pytest.raises(EvidenceConflictError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, _evidence(), _CALLER
        )
    assert _state(store) == before


@pytest.mark.anyio
async def test_missing_both_association_indexes_cannot_hide_prior_delivery() -> None:
    store = await _applied_store()
    evidence = _second_attempt(store)
    store.source_job_index.clear()
    store.job_source_index.clear()
    before = _state(store)
    with pytest.raises(EvidenceConflictError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, evidence, _CALLER
        )
    assert _state(store) == before


@pytest.mark.anyio
async def test_storage_exception_surfaces_no_private_exception_context() -> None:
    store = _store()
    store.fail_at = "source"
    with pytest.raises(EvidenceStorageError) as caught:
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, _evidence(), _CALLER
        )
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert store.facts == ()


def _unbound_delivery(store: _MemoryStore) -> ReturnedDeliveryEvidence:
    source = SourceEventId(UUID(int=120))
    job = DeliveryJobId(UUID(int=130))
    attempt = AttemptId(UUID(int=140))
    store.source_records += (
        SourceBinding(
            source,
            job,
            UUID(int=160),
            UUID(int=170),
            "synthetic.separate.v1",
            "other-correlation",
            True,
        ),
    )
    store.job_records += (JobBinding(job, source, UUID(int=160), UUID(int=170)),)
    store.attempt_records += (AttemptBinding(attempt, job),)
    return ReturnedDeliveryEvidence(
        OutcomeEventId(UUID(int=110)),
        source,
        job,
        attempt,
        "synthetic.separate.v1",
        OutcomeStatus.RECOVERABLE_FAILURE,
        _evidence().recorded_at,
        "other-correlation",
    )


def _introduce_reverse_ambiguity(
    store: _MemoryStore, evidence: ReturnedDeliveryEvidence, direction: str
) -> None:
    if direction == "job":
        authoritative_job = next(
            row
            for row in store.job_records
            if row.delivery_job_id == evidence.delivery_job_id
        )
        store.job_records += (
            replace(authoritative_job, delivery_job_id=DeliveryJobId(UUID(int=131))),
        )
    else:
        authoritative_source = next(
            row
            for row in store.source_records
            if row.source_event_id == evidence.source_event_id
        )
        store.source_records += (
            replace(authoritative_source, source_event_id=SourceEventId(UUID(int=121))),
        )


@pytest.mark.anyio
@pytest.mark.parametrize("direction", ["source", "job"])
async def test_review_f1_reverse_authority_ambiguity_cannot_apply(
    direction: str,
) -> None:
    store = await _applied_store()
    evidence = _unbound_delivery(store)
    _introduce_reverse_ambiguity(store, evidence, direction)
    before = _state(store)
    with pytest.raises(EvidenceBindingError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, evidence, _CALLER
        )
    assert _state(store) == before


@pytest.mark.anyio
@pytest.mark.parametrize("direction", ["source", "job"])
async def test_review_f1_reverse_authority_ambiguity_at_commit_rejected(
    direction: str,
) -> None:
    store = await _applied_store()
    evidence = _unbound_delivery(store)
    before = _state(store)
    waiting = await _start_precommit(store, evidence)
    try:
        assert _state(store) == before
        _introduce_reverse_ambiguity(store, evidence, direction)
    finally:
        store.resume_commit.set()
    with pytest.raises(EvidenceBindingError):
        await waiting
    assert _state(store) == before
    assert store.active_transactions == 0


def _set_matching_malformed_binding(
    store: _MemoryStore, evidence: ReturnedDeliveryEvidence, field: str, invalid: object
) -> None:
    store.source_records = tuple(
        replace(row, **{field: invalid})
        if row.source_event_id == evidence.source_event_id
        else row
        for row in store.source_records
    )
    store.job_records = tuple(
        replace(row, **{field: invalid})
        if row.delivery_job_id == evidence.delivery_job_id
        else row
        for row in store.job_records
    )


@pytest.mark.anyio
@pytest.mark.parametrize("field", ["business_reference", "recipient_id"])
@pytest.mark.parametrize("invalid", [None, "not-a-uuid", 42])
async def test_review_f2_matching_malformed_identity_cannot_bind(
    field: str, invalid: object
) -> None:
    store = await _applied_store()
    evidence = _unbound_delivery(store)
    _set_matching_malformed_binding(store, evidence, field, invalid)
    before = _state(store)
    with pytest.raises(EvidenceBindingError):
        await DeliveryEvidenceApplication(store.transaction).apply(
            _EVENT_TYPE, evidence, _CALLER
        )
    assert _state(store) == before
    assert store.active_transactions == 0


@pytest.mark.anyio
@pytest.mark.parametrize("field", ["business_reference", "recipient_id"])
@pytest.mark.parametrize("invalid", [None, "not-a-uuid", 42])
async def test_review_f2_matching_malformed_identity_at_commit_cannot_bind(
    field: str, invalid: object
) -> None:
    store = await _applied_store()
    evidence = _unbound_delivery(store)
    before = _state(store)
    waiting = await _start_precommit(store, evidence)
    try:
        assert _state(store) == before
        _set_matching_malformed_binding(store, evidence, field, invalid)
    finally:
        store.resume_commit.set()
    with pytest.raises(EvidenceBindingError):
        await waiting
    assert _state(store) == before
    assert store.active_transactions == 0


@pytest.mark.anyio
@pytest.mark.parametrize("collision", ["duplicate", "event", "attempt"])
async def test_review_f3_conflicting_staged_facts_rollback_entire_transaction(
    collision: str,
) -> None:
    store = await _applied_store()
    evidence = _unbound_delivery(store)
    second = evidence
    if collision == "event":
        attempt = AttemptId(UUID(int=141))
        store.attempt_records += (AttemptBinding(attempt, evidence.delivery_job_id),)
        second = replace(evidence, attempt_id=attempt)
    elif collision == "attempt":
        second = replace(evidence, outcome_event_id=OutcomeEventId(UUID(int=111)))
    before = _state(store)
    with pytest.raises(EvidenceConflictError):
        async with store.transaction() as txn:
            await txn.stage(BoundEvidence(evidence, UUID(int=160), UUID(int=170)))
            await txn.stage(BoundEvidence(second, UUID(int=160), UUID(int=170)))
            await txn.commit()
    assert _state(store) == before
    assert store.active_transactions == 0
    app = DeliveryEvidenceApplication(store.transaction)
    assert await app.apply(_EVENT_TYPE, evidence, _CALLER) is ApplyResult.APPLIED
    assert await app.apply(_EVENT_TYPE, evidence, _CALLER) is ApplyResult.DUPLICATE
    assert len(store.facts) == len(before[0]) + 1


@pytest.mark.anyio
@pytest.mark.parametrize("barrier", ["stage", "precommit"])
async def test_review_f4_unbound_delivery_cancellation_preserves_unrelated_history(
    barrier: str,
) -> None:
    store = await _applied_store()
    evidence = _unbound_delivery(store)
    before = _state(store)
    assert evidence.source_event_id not in before[3]
    assert evidence.delivery_job_id not in before[4]
    app = DeliveryEvidenceApplication(store.transaction)
    setattr(
        store, f"pause_next_{'commit' if barrier == 'precommit' else barrier}", True
    )
    waiting = asyncio.create_task(app.apply(_EVENT_TYPE, evidence, _CALLER))
    reached = getattr(store, f"{barrier}_reached")
    await asyncio.wait_for(reached.wait(), timeout=2)
    assert _state(store) == before
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert _state(store) == before
    assert store.active_transactions == 0
    assert await app.apply(_EVENT_TYPE, evidence, _CALLER) is ApplyResult.APPLIED
    fact = BoundEvidence(evidence, UUID(int=160), UUID(int=170))
    assert store.facts == before[0] + (fact,)
    assert store.event_index == before[1] | {evidence.outcome_event_id: fact}
    assert store.attempt_index == before[2] | {evidence.attempt_id: fact}
    assert store.source_job_index == before[3] | {
        evidence.source_event_id: evidence.delivery_job_id
    }
    assert store.job_source_index == before[4] | {
        evidence.delivery_job_id: evidence.source_event_id
    }
    after = _state(store)
    assert await app.apply(_EVENT_TYPE, evidence, _CALLER) is ApplyResult.DUPLICATE
    assert _state(store) == after


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "representation"),
    [
        (OutcomeStatus.ACKNOWLEDGED, "acknowledged"),
        (OutcomeStatus.RECOVERABLE_FAILURE, "recoverable_failure"),
        (OutcomeStatus.UNKNOWN, "unknown"),
        (OutcomeStatus.TERMINAL_FAILURE, "terminal_failure"),
    ],
)
async def test_review_f5_all_four_completed_outcomes_preserved_through_replay(
    status: OutcomeStatus, representation: str
) -> None:
    store = _store()
    evidence = replace(_evidence(), outcome_status=status)
    app = DeliveryEvidenceApplication(store.transaction)
    assert await app.apply(_EVENT_TYPE, evidence, _CALLER) is ApplyResult.APPLIED
    fact = BoundEvidence(evidence, UUID(int=60), UUID(int=70))
    assert store.facts == (fact,)
    assert fact.evidence.outcome_status is status
    assert fact.evidence.outcome_status.value == representation
    assert store.event_index[evidence.outcome_event_id] == fact
    assert store.attempt_index[evidence.attempt_id] == fact
    before = _state(store)
    assert await app.apply(_EVENT_TYPE, evidence, _CALLER) is ApplyResult.DUPLICATE
    assert _state(store) == before
