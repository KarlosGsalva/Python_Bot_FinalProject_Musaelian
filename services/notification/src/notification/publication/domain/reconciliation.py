"""Reconcile trusted Marketplace decisions against actual Telegram evidence."""

from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum, auto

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
    TelegramChatId,
    TrustedPublicationDestination,
    utc_timestamp,
)
from notification.publication.domain.desired_state import (
    DesiredPublicationAction as Action,
)
from notification.publication.domain.desired_state import (
    DesiredPublicationDecision as Decision,
)
from notification.publication.domain.desired_state import (
    decide_publication_action,
)
from notification.publication.domain.evidence import (
    STATUS,
    Evidence,
    identities,
    witnesses,
)
from notification.publication.domain.operations import PlannedStepSpec
from notification.publication.domain.operations import (
    SynchronizationOperation as Operation,
)
from notification.publication.domain.values import (
    AuthoritativePublicationDecision,
    AuthoritativePublicationRevalidation,
    AuthoritativeVisibility,
    PublicationListingId,
    PublicationStateError,
    PublicationTriggerEvent,
    PublicationValidationError,
    require,
    require_type,
)

type DispatchTarget = (
    TelegramChatId
    | ChannelPostIdentity
    | DiscussionThreadIdentity
    | StatusCommentIdentity
)


@dataclass(frozen=True, slots=True)
class DiscussionAuthorization:
    """Trusted positive capability for precisely one discussion action and target."""

    kind: StepKind
    target: DiscussionThreadIdentity | StatusCommentIdentity

    def __post_init__(self) -> None:
        require_type(self.kind, StepKind)
        require(
            self.kind
            in (StepKind.DISCUSSION_STATUS_COMMENT, StepKind.DISCUSSION_PIN_OPERATION)
        )
        require_type(
            self.target,
            DiscussionThreadIdentity
            if self.kind is StepKind.DISCUSSION_STATUS_COMMENT
            else StatusCommentIdentity,
        )


class Disposition(StrEnum):
    DEFERRED_AUTHORITATIVE_UNAVAILABLE = auto()
    BLOCKED_BY_AMBIGUOUS_OUTCOME = auto()
    AWAITING_IN_FLIGHT_OUTCOME = auto()
    NO_OP = auto()
    REUSED_ACTIVE_OPERATION = auto()
    STARTED_NEW_OPERATION = auto()
    SUPERSEDED_ACTIVE_OPERATION = auto()


def applicable(op: Operation, decision: Decision) -> bool:
    if decision.target_content_version != op.target_content_version:
        return False
    if op.action is decision.action:
        return True
    visibility = decision.authoritative_visibility
    return (
        decision.action is Action.NO_OP
        and op.steps[0].state is StepState.ACKNOWLEDGED
        and visibility is not None
        and STATUS[op.action].value == visibility.value
    )


def disposition(op: Operation | None, decision: Decision) -> Disposition:
    if decision.action is Action.DEFER:
        return Disposition.DEFERRED_AUTHORITATIVE_UNAVAILABLE
    if op:
        if op.has_unknown_outcome:
            return Disposition.BLOCKED_BY_AMBIGUOUS_OUTCOME
        if op.has_in_flight_step:
            return Disposition.AWAITING_IN_FLIGHT_OUTCOME
        if applicable(op, decision):
            return Disposition.REUSED_ACTIVE_OPERATION
    if decision.action is Action.NO_OP:
        return Disposition.NO_OP
    return (
        Disposition.SUPERSEDED_ACTIVE_OPERATION
        if op
        else Disposition.STARTED_NEW_OPERATION
    )


@dataclass(frozen=True, slots=True)
class ReconciliationPlan:
    disposition: Disposition
    record: PublicationRecord
    decision: Decision
    executable: Operation | None = None
    retired: Operation | None = None

    def __post_init__(self) -> None:
        require_type(self.disposition, Disposition)
        require_type(self.record, PublicationRecord)
        require_type(self.decision, Decision)
        active = self.record.active
        self._validate_decision()
        require(self.disposition is not Disposition.NO_OP or active is None)
        expected = disposition(active, self.decision)
        if self.disposition in (
            Disposition.STARTED_NEW_OPERATION,
            Disposition.SUPERSEDED_ACTIVE_OPERATION,
        ):
            self._validate_fresh(active, expected)
        else:
            require(expected is self.disposition)
        if self.executable is not None:
            require_type(self.executable, Operation)
        require(
            self.executable
            == (active if expected is Disposition.REUSED_ACTIVE_OPERATION else None)
        )
        if self.disposition is Disposition.SUPERSEDED_ACTIVE_OPERATION:
            require(self.retired is not None)
        if self.retired is not None:
            self._validate_retired(self.retired)

    def _validate_fresh(self, active: Operation | None, expected: Disposition) -> None:
        if active is None:
            raise PublicationValidationError("New operation is missing")
        require(
            expected is Disposition.REUSED_ACTIVE_OPERATION
            and active.created_at == active.updated_at == self.record.last_reconciled_at
            and active.action is self.decision.action
            and all(s.state is StepState.PENDING for s in active.steps)
        )

    def _validate_retired(self, retired: Operation) -> None:
        require_type(retired, Operation)
        require(
            self.disposition
            in (Disposition.NO_OP, Disposition.SUPERSEDED_ACTIVE_OPERATION)
        )
        require(
            retired.listing_id == self.record.listing_id
            and all(
                op == retired or identities(retired).isdisjoint(identities(op))
                for op in self.record.operations
            )
            and not applicable(retired, self.decision)
        )
        require(
            not retired.is_fully_acknowledged
            and not retired.has_in_flight_step
            and not retired.has_unknown_outcome
        )
        if witnesses((retired,)):
            require(self.record.retained[-1:] == (retired,))
        else:
            # A retirement with no retained witness must still have been
            # a possible active operation immediately before this decision.
            replace(self.record, active=retired)
        require(
            self.record.last_reconciled_at is not None
            and retired.updated_at <= self.record.last_reconciled_at
        )

    def _validate_decision(self) -> None:
        visibility = self.decision.authoritative_visibility
        if visibility is None:
            return
        representation = self.record.representation
        target = self.decision.target_content_version
        version = representation.synchronized_content_version if representation else 1
        authoritative = AuthoritativePublicationDecision(
            self.record.listing_id,
            visibility,
            visibility is AuthoritativeVisibility.AVAILABLE,
            visibility is AuthoritativeVisibility.RESTRICTED_HIDDEN,
            None
            if visibility is AuthoritativeVisibility.DELETED
            else target or version,
            target,
        )
        try:
            expected = decide_publication_action(
                authoritative=authoritative, representation=representation
            )
        except PublicationStateError as exc:
            raise PublicationValidationError(
                "Decision contradicts representation"
            ) from exc
        require(
            (expected.action, expected.reason)
            == (self.decision.action, self.decision.reason)
        )


@dataclass(frozen=True, slots=True)
class PublicationRecord(Evidence):
    @classmethod
    def empty(
        cls,
        listing_id: PublicationListingId,
        *,
        destination: TrustedPublicationDestination,
    ) -> PublicationRecord:
        return cls(listing_id, destination)

    def _time(self, value: datetime) -> datetime:
        now = utc_timestamp(value)
        if self.last_reconciled_at and now < self.last_reconciled_at:
            raise PublicationStateError("Reconciliation time regressed")
        if any(now < op.updated_at for op in self.operations):
            raise PublicationStateError("Time predates operation evidence")
        return now

    def _decision(
        self,
        authoritative: AuthoritativePublicationRevalidation,
        trigger: PublicationTriggerEvent | None = None,
    ) -> Decision:
        result = decide_publication_action(
            authoritative=authoritative,
            representation=self.representation,
            trigger=trigger,
        )
        require(authoritative.listing_id == self.listing_id)
        return result

    def plan_reconciliation(
        self,
        *,
        authoritative: AuthoritativePublicationRevalidation,
        operation_id: PublicationOperationId,
        step_specs: tuple[PlannedStepSpec, ...],
        now: datetime,
        destination: TrustedPublicationDestination | None = None,
        trigger: PublicationTriggerEvent | None = None,
    ) -> ReconciliationPlan:
        """New allocations must be lifetime-fresh, including after witness eviction."""
        now = self._time(now)
        if destination is not None:
            require_type(destination, TrustedPublicationDestination)
            require(destination == self.destination)
        require_type(operation_id, PublicationOperationId)
        require_type(step_specs, tuple)
        for spec in step_specs:
            require_type(spec, PlannedStepSpec)
        decision = self._decision(authoritative, trigger)
        mode = disposition(self.active, decision)
        if mode is Disposition.REUSED_ACTIVE_OPERATION:
            return ReconciliationPlan(mode, self, decision, self.active)
        if mode not in (
            Disposition.STARTED_NEW_OPERATION,
            Disposition.SUPERSEDED_ACTIVE_OPERATION,
            Disposition.NO_OP,
        ):
            return ReconciliationPlan(mode, self, decision)
        candidate = None
        if decision.action is not Action.NO_OP:
            candidate = Operation.create(
                operation_id,
                self.listing_id,
                decision.action,
                decision.target_content_version,
                now,
                step_specs,
            )
            require(
                all(
                    identities(candidate).isdisjoint(identities(op))
                    for op in self.operations
                )
            )
        if not candidate and not self.active:
            return ReconciliationPlan(mode, self, decision)
        prior = replace(self, last_reconciled_at=now)
        if self.active:
            prior = prior._archive(self.active)
        updated = replace(prior, active=candidate, last_reconciled_at=now)
        return ReconciliationPlan(mode, updated, decision, candidate, self.active)

    def bind_discussion_thread(
        self, thread: DiscussionThreadIdentity
    ) -> PublicationRecord:
        require_type(thread, DiscussionThreadIdentity)
        if (
            thread.channel_post != self.channel_post
            or thread.discussion_chat != self.destination.discussion_chat
        ):
            raise PublicationStateError("Thread does not belong to this publication")
        if self.thread is None:
            return replace(self, thread=thread)
        if self.thread != thread:
            raise PublicationStateError(
                "Cannot replace the established discussion thread"
            )
        return self

    def _active(self, operation_id: PublicationOperationId) -> Operation:
        require_type(operation_id, PublicationOperationId)
        if self.active is None or self.active.operation_id != operation_id:
            raise PublicationStateError("No matching active operation")
        return self.active

    def _dispatch_target(self, op: Operation, kind: StepKind) -> DispatchTarget | None:
        if kind is StepKind.CHANNEL_POST_CREATE:
            return self.destination.channel_chat
        if kind is StepKind.CHANNEL_POST_UPDATE:
            return self.channel_post
        if kind is StepKind.DISCUSSION_STATUS_COMMENT:
            return self.thread
        comment = op.steps[1].outcome
        return comment.acknowledged_comment if comment else None

    def mark_step_dispatched(
        self,
        operation_id: PublicationOperationId,
        step_id: PublicationStepId,
        kind: StepKind,
        *,
        authoritative: AuthoritativePublicationRevalidation,
        at: datetime,
        target: DispatchTarget | None = None,
        authorization: DiscussionAuthorization | None = None,
    ) -> PublicationRecord:
        op = self._active(operation_id)
        op._bound_step(step_id, kind)
        when = self._time(at)
        if not applicable(op, self._decision(authoritative)):
            raise PublicationStateError(
                "Dispatch lacks current authoritative eligibility"
            )
        expected = self._dispatch_target(op, kind)
        if expected is None or (
            target is not None
            and (type(target) is not type(expected) or target != expected)
        ):
            raise PublicationStateError("Missing or incorrect dispatch target")
        if kind in (
            StepKind.DISCUSSION_STATUS_COMMENT,
            StepKind.DISCUSSION_PIN_OPERATION,
        ):
            if (
                type(authorization) is not DiscussionAuthorization
                or authorization.kind is not kind
                or authorization.target != expected
            ):
                raise PublicationStateError(
                    "Missing target-specific discussion permission"
                )
        elif authorization is not None:
            raise PublicationStateError("Unexpected discussion permission")
        return replace(self, active=op._mark_step_dispatched(step_id, kind, when))

    def record_capability_limitation(
        self, evidence: CapabilityLimitation
    ) -> PublicationRecord:
        require_type(evidence, CapabilityLimitation)
        op = self._active(evidence.operation_id)
        updated = op.record_capability_limitation(evidence)
        if updated == op:
            return self
        self._time(evidence.recorded_at)
        return replace(self, active=updated)

    def record_step_outcome(
        self, operation_id: PublicationOperationId, outcome: StepOutcomeRecord
    ) -> PublicationRecord:
        return self._outcome(operation_id, outcome, resolve=False)

    def resolve_unknown_step(
        self, operation_id: PublicationOperationId, outcome: StepOutcomeRecord
    ) -> PublicationRecord:
        return self._outcome(operation_id, outcome, resolve=True)

    def _outcome(
        self,
        operation_id: PublicationOperationId,
        outcome: StepOutcomeRecord,
        *,
        resolve: bool,
    ) -> PublicationRecord:
        """Caller supplies the original dispatch binding, never the latest guessed ID."""
        require_type(operation_id, PublicationOperationId)
        require_type(outcome, StepOutcomeRecord)
        last = self.last_finalized
        if last and last.operation_id == operation_id:
            if any(step.outcome == outcome for step in last.steps):
                return self
            raise PublicationStateError("Conflicting finalized evidence")
        op = self._active(operation_id)
        updated = op.resolve_unknown(outcome) if resolve else op.apply_outcome(outcome)
        if updated == op:
            return self
        self._time(outcome.recorded_at)
        try:
            if updated.is_fully_acknowledged:
                return self._archive(updated)
            return replace(self, active=updated)
        except PublicationValidationError:
            pass
        raise PublicationStateError("Outcome contradicts publication evidence")
