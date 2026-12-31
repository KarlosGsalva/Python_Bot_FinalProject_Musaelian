"""Independent test authority and in-memory evidence transaction fixture."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from marketplace.delivery_evidence.application import (
    AttemptBinding,
    BoundEvidence,
    EvidenceBindingError,
    EvidenceCommitCompetition,
    EvidenceConflictError,
    JobBinding,
    SourceBinding,
    has_committed_fact,
    resolve_bound_evidence,
)
from marketplace.delivery_evidence.domain import (
    AttemptId,
    DeliveryJobId,
    OutcomeEventId,
    ReturnedDeliveryEvidence,
    SourceEventId,
)


class InMemoryEvidenceStore:
    def __init__(
        self, source: SourceBinding, job: JobBinding, attempt: AttemptBinding
    ) -> None:
        self.source_records = (source,)
        self.job_records = (job,)
        self.attempt_records = (attempt,)
        self.facts: tuple[BoundEvidence, ...] = ()
        self.event_index: dict[OutcomeEventId, BoundEvidence] = {}
        self.attempt_index: dict[AttemptId, BoundEvidence] = {}
        self.source_job_index: dict[SourceEventId, DeliveryJobId] = {}
        self.job_source_index: dict[DeliveryJobId, SourceEventId] = {}
        self.transaction_entries = 0
        self.active_transactions = 0
        self.entry_active_counts: list[int] = []
        self.pause_next_commit = False
        self.precommit_reached = asyncio.Event()
        self.resume_commit = asyncio.Event()
        self.commit_lock = asyncio.Lock()
        self.fail_at: str | None = None
        self.report_competition_once = False
        self.pause_next_stage = False
        self.stage_reached = asyncio.Event()
        self.resume_stage = asyncio.Event()
        self.pause_next_postcommit = False
        self.postcommit_reached = asyncio.Event()
        self.resume_postcommit = asyncio.Event()

    def fail_if_requested(self, point: str) -> None:
        if self.fail_at == point:
            self.fail_at = None
            raise OSError("private-storage-diagnostic")

    @asynccontextmanager
    async def transaction(self) -> AsyncGenerator[InMemoryEvidenceTransaction]:
        self.transaction_entries += 1
        self.entry_active_counts.append(self.active_transactions)
        self.active_transactions += 1
        try:
            yield InMemoryEvidenceTransaction(self)
        finally:
            self.active_transactions -= 1


class InMemoryEvidenceTransaction:
    def __init__(self, store: InMemoryEvidenceStore) -> None:
        self.store = store
        self.staged: list[BoundEvidence] = []

    async def sources(self, source_id: SourceEventId) -> tuple[SourceBinding, ...]:
        self.store.fail_if_requested("source")
        return tuple(
            row for row in self.store.source_records if row.source_event_id == source_id
        )

    async def jobs(self, job_id: DeliveryJobId) -> tuple[JobBinding, ...]:
        self.store.fail_if_requested("job")
        return tuple(
            row for row in self.store.job_records if row.delivery_job_id == job_id
        )

    async def jobs_for_source(self, source_id: SourceEventId) -> tuple[JobBinding, ...]:
        return tuple(
            row for row in self.store.job_records if row.source_event_id == source_id
        )

    async def sources_for_job(self, job_id: DeliveryJobId) -> tuple[SourceBinding, ...]:
        return tuple(
            row for row in self.store.source_records if row.delivery_job_id == job_id
        )

    async def attempts(self, attempt_id: AttemptId) -> tuple[AttemptBinding, ...]:
        self.store.fail_if_requested("attempt")
        return tuple(
            row for row in self.store.attempt_records if row.attempt_id == attempt_id
        )

    async def related_facts(
        self, evidence: ReturnedDeliveryEvidence
    ) -> tuple[BoundEvidence, ...]:
        return tuple(
            fact
            for fact in self.store.facts
            if (
                fact.evidence.outcome_event_id == evidence.outcome_event_id
                or fact.evidence.attempt_id == evidence.attempt_id
                or fact.evidence.source_event_id == evidence.source_event_id
                or fact.evidence.delivery_job_id == evidence.delivery_job_id
            )
        )

    async def by_event(self, event_id: OutcomeEventId) -> BoundEvidence | None:
        self.store.fail_if_requested("event_index")
        return self.store.event_index.get(event_id)

    async def by_attempt(self, attempt_id: AttemptId) -> BoundEvidence | None:
        return self.store.attempt_index.get(attempt_id)

    async def job_for_source(self, source_id: SourceEventId) -> DeliveryJobId | None:
        return self.store.source_job_index.get(source_id)

    async def source_for_job(self, job_id: DeliveryJobId) -> SourceEventId | None:
        return self.store.job_source_index.get(job_id)

    async def stage(self, fact: BoundEvidence) -> None:
        if self.staged:
            raise EvidenceConflictError(
                "Only one delivery evidence fact per transaction"
            )
        self.staged.append(fact)
        self.store.fail_if_requested("stage")
        if self.store.pause_next_stage:
            self.store.pause_next_stage = False
            self.store.stage_reached.set()
            await self.store.resume_stage.wait()

    async def commit(self) -> None:
        if self.store.pause_next_commit:
            self.store.pause_next_commit = False
            self.store.precommit_reached.set()
            await self.store.resume_commit.wait()
        self.store.fail_if_requested("precommit")
        if self.store.report_competition_once:
            self.store.report_competition_once = False
            raise EvidenceCommitCompetition("Reported competing commit")
        async with self.store.commit_lock:
            for fact in self.staged:
                current = await resolve_bound_evidence(self, fact.evidence)
                if current != fact:
                    raise EvidenceBindingError("Delivery evidence binding changed")
                try:
                    duplicate = await has_committed_fact(self, fact)
                except EvidenceConflictError:
                    raise EvidenceCommitCompetition(
                        "Competing delivery evidence"
                    ) from None
                if duplicate:
                    raise EvidenceCommitCompetition("Competing delivery evidence")
            self.store.facts += tuple(self.staged)
            for fact in self.staged:
                evidence = fact.evidence
                self.store.event_index[evidence.outcome_event_id] = fact
                self.store.attempt_index[evidence.attempt_id] = fact
                self.store.source_job_index[evidence.source_event_id] = (
                    evidence.delivery_job_id
                )
                self.store.job_source_index[evidence.delivery_job_id] = (
                    evidence.source_event_id
                )
        self.store.fail_if_requested("postcommit")
        if self.store.pause_next_postcommit:
            self.store.pause_next_postcommit = False
            self.store.postcommit_reached.set()
            await self.store.resume_postcommit.wait()
