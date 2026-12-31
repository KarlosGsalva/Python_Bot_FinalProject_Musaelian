"""Application boundaries for Marketplace delivery evidence."""

from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from enum import Enum
from typing import Protocol
from uuid import UUID

from marketplace.delivery_evidence.domain import (
    AttemptId,
    DeliveryEvidenceValidationError,
    DeliveryJobId,
    OutcomeEventId,
    ReturnedDeliveryEvidence,
    SourceEventId,
)


class EvidenceAuthorizationError(PermissionError):
    """The trusted notification caller is not authorized."""


class EvidenceBindingError(ValueError):
    """Authoritative delivery evidence bindings do not agree."""


class EvidenceConflictError(ValueError):
    """Conflicting or incomplete committed delivery evidence."""


class EvidenceCommitCompetition(RuntimeError):
    """A competing commit requires fresh-view reconciliation."""


class EvidenceStorageError(RuntimeError):
    """Delivery evidence storage operation unavailable."""


@dataclass(frozen=True, slots=True)
class CallerContext:
    service: str
    authenticated: bool


@dataclass(frozen=True, slots=True)
class SourceBinding:
    source_event_id: SourceEventId
    delivery_job_id: DeliveryJobId
    business_reference: UUID
    recipient_id: UUID
    category: str
    correlation_id: str | None
    evidence_required: bool


@dataclass(frozen=True, slots=True)
class JobBinding:
    delivery_job_id: DeliveryJobId
    source_event_id: SourceEventId
    business_reference: UUID
    recipient_id: UUID


@dataclass(frozen=True, slots=True)
class AttemptBinding:
    attempt_id: AttemptId
    delivery_job_id: DeliveryJobId


@dataclass(frozen=True, slots=True)
class BoundEvidence:
    evidence: ReturnedDeliveryEvidence
    business_reference: UUID
    recipient_id: UUID


class ApplyResult(Enum):
    APPLIED = "applied"
    DUPLICATE = "duplicate"


class EvidenceTransaction(Protocol):
    async def sources(self, source_id: SourceEventId) -> tuple[SourceBinding, ...]: ...

    async def jobs(self, job_id: DeliveryJobId) -> tuple[JobBinding, ...]: ...

    async def jobs_for_source(
        self, source_id: SourceEventId
    ) -> tuple[JobBinding, ...]: ...

    async def sources_for_job(
        self, job_id: DeliveryJobId
    ) -> tuple[SourceBinding, ...]: ...

    async def attempts(self, attempt_id: AttemptId) -> tuple[AttemptBinding, ...]: ...

    async def related_facts(
        self, evidence: ReturnedDeliveryEvidence
    ) -> tuple[BoundEvidence, ...]: ...

    async def by_event(self, event_id: OutcomeEventId) -> BoundEvidence | None: ...

    async def by_attempt(self, attempt_id: AttemptId) -> BoundEvidence | None: ...

    async def job_for_source(
        self, source_id: SourceEventId
    ) -> DeliveryJobId | None: ...

    async def source_for_job(self, job_id: DeliveryJobId) -> SourceEventId | None: ...

    async def stage(self, fact: BoundEvidence) -> None: ...

    async def commit(self) -> None: ...


class TransactionFactory(Protocol):
    def __call__(self) -> AbstractAsyncContextManager[EvidenceTransaction]: ...


_FORWARD_ONLY_CATEGORIES = frozenset(
    {"listing.moderation.approved.v1", "listing.moderation.rejected.v1"}
)


def _one[T](bindings: tuple[T, ...]) -> T:
    if len(bindings) != 1:
        raise EvidenceBindingError("Delivery evidence binding unavailable")
    return bindings[0]


def _require_binding(condition: bool) -> None:
    if not condition:
        raise EvidenceBindingError("Delivery evidence binding mismatch")


def _valid_authority_uuid(value: object) -> bool:
    if type(value) is not UUID:
        return False
    number = getattr(value, "int", None)
    return type(number) is int and 0 <= number < 2**128


async def resolve_bound_evidence(
    transaction: EvidenceTransaction, evidence: ReturnedDeliveryEvidence
) -> BoundEvidence:
    source = _one(await transaction.sources(evidence.source_event_id))
    job = _one(await transaction.jobs(evidence.delivery_job_id))
    attempt = _one(await transaction.attempts(evidence.attempt_id))
    _require_binding(
        all(
            _valid_authority_uuid(identity)
            for identity in (
                source.business_reference,
                source.recipient_id,
                job.business_reference,
                job.recipient_id,
            )
        )
    )
    reverse_job = _one(await transaction.jobs_for_source(evidence.source_event_id))
    reverse_source = _one(await transaction.sources_for_job(evidence.delivery_job_id))
    _require_binding(reverse_job == job and reverse_source == source)
    _require_binding(
        source.source_event_id == evidence.source_event_id
        and source.delivery_job_id == evidence.delivery_job_id
        and job.delivery_job_id == evidence.delivery_job_id
        and job.source_event_id == evidence.source_event_id
    )
    _require_binding(
        attempt.attempt_id == evidence.attempt_id
        and attempt.delivery_job_id == evidence.delivery_job_id
        and source.business_reference == job.business_reference
        and source.recipient_id == job.recipient_id
    )
    _require_binding(
        source.category == evidence.category
        and source.correlation_id == evidence.correlation_id
        and source.evidence_required is True
        and evidence.category not in _FORWARD_ONLY_CATEGORIES
    )
    return BoundEvidence(evidence, source.business_reference, source.recipient_id)


def _logical_delivery(fact: BoundEvidence) -> tuple[object, ...]:
    evidence = fact.evidence
    return (
        evidence.source_event_id,
        evidence.delivery_job_id,
        fact.business_reference,
        fact.recipient_id,
        evidence.category,
        evidence.correlation_id,
    )


async def has_committed_fact(
    transaction: EvidenceTransaction, fact: BoundEvidence
) -> bool:
    evidence = fact.evidence
    related = await transaction.related_facts(evidence)
    if any(_logical_delivery(prior) != _logical_delivery(fact) for prior in related):
        raise EvidenceConflictError("Inconsistent historical delivery association")
    matching_identity = tuple(
        prior
        for prior in related
        if (
            prior.evidence.outcome_event_id == evidence.outcome_event_id
            or prior.evidence.attempt_id == evidence.attempt_id
        )
    )
    by_event = await transaction.by_event(evidence.outcome_event_id)
    by_attempt = await transaction.by_attempt(evidence.attempt_id)
    known_job = await transaction.job_for_source(evidence.source_event_id)
    known_source = await transaction.source_for_job(evidence.delivery_job_id)
    association_matches = (
        known_job == evidence.delivery_job_id
        and known_source == evidence.source_event_id
    )
    if related and not association_matches:
        raise EvidenceConflictError("Missing or inconsistent committed association")
    if not matching_identity and by_event is None and by_attempt is None:
        if (known_job is None and known_source is None) or association_matches:
            return False
    elif (
        matching_identity == (fact,)
        and by_event == fact
        and by_attempt == fact
        and association_matches
    ):
        return True
    raise EvidenceConflictError("Inconsistent committed delivery evidence")


class DeliveryEvidenceApplication:
    def __init__(self, transaction: TransactionFactory) -> None:
        self._transaction = transaction

    async def apply(
        self,
        event_type: str,
        evidence: ReturnedDeliveryEvidence,
        caller: CallerContext,
    ) -> ApplyResult:
        if (
            type(caller) is not CallerContext
            or type(caller.service) is not str
            or caller.service != "notification"
            or caller.authenticated is not True
        ):
            raise EvidenceAuthorizationError("Delivery evidence caller denied")
        if (
            type(event_type) is not str
            or event_type != "notification.delivery.outcome.v1"
            or type(evidence) is not ReturnedDeliveryEvidence
        ):
            raise DeliveryEvidenceValidationError(
                "Unsupported delivery evidence contract"
            )
        try:
            return await self._apply_evidence(evidence)
        except OSError:
            pass
        raise EvidenceStorageError("Delivery evidence storage unavailable")

    async def _apply_evidence(self, evidence: ReturnedDeliveryEvidence) -> ApplyResult:
        fact: BoundEvidence | None = None
        try:
            async with self._transaction() as transaction:
                fact = await resolve_bound_evidence(transaction, evidence)
                if await has_committed_fact(transaction, fact):
                    return ApplyResult.DUPLICATE
                await transaction.stage(fact)
                await transaction.commit()
        except EvidenceCommitCompetition:
            async with self._transaction() as transaction:
                winner = await resolve_bound_evidence(transaction, evidence)
                if winner == fact and await has_committed_fact(transaction, winner):
                    return ApplyResult.DUPLICATE
                raise EvidenceConflictError(
                    "No matching committed delivery evidence"
                ) from None
        return ApplyResult.APPLIED
