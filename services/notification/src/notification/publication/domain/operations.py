"""Immutable operation snapshots for synchronization; no execution authority."""

from dataclasses import dataclass, replace
from datetime import datetime

from notification.publication.domain.association import (
    CapabilityLimitation,
    PublicationOperationId,
    PublicationStepId,
    StepKind,
    StepOutcomeRecord,
    StepState,
    utc_timestamp,
)
from notification.publication.domain.desired_state import (
    DesiredPublicationAction as Action,
)
from notification.publication.domain.values import (
    PublicationListingId,
    PublicationStateError,
    PublicationValidationError,
    require,
    require_positive_int,
    require_type,
)

_UPDATE_LAYOUT = (
    StepKind.CHANNEL_POST_UPDATE,
    StepKind.DISCUSSION_STATUS_COMMENT,
    StepKind.DISCUSSION_PIN_OPERATION,
)


@dataclass(frozen=True, slots=True)
class PlannedStepSpec:
    step_id: PublicationStepId
    step_kind: StepKind

    def __post_init__(self) -> None:
        require_type(self.step_id, PublicationStepId)
        require_type(self.step_kind, StepKind)


@dataclass(frozen=True, slots=True)
class OperationStepState:
    spec: PlannedStepSpec
    state: StepState = StepState.PENDING
    attempt_number: int = 0
    dispatched_at: datetime | None = None
    outcome: StepOutcomeRecord | None = None
    limitation: CapabilityLimitation | None = None

    def __post_init__(self) -> None:
        require_type(self.spec, PlannedStepSpec)
        require_type(self.state, StepState)
        require_type(self.attempt_number, int)
        require(self.attempt_number >= 0)
        if self.dispatched_at is not None:
            object.__setattr__(self, "dispatched_at", utc_timestamp(self.dispatched_at))
        require((self.dispatched_at is not None) == (self.attempt_number > 0))
        if self.limitation is not None:
            self._validate_limitation(self.limitation)
        elif self.state is StepState.PENDING:
            require(self.attempt_number == 0 and self.outcome is None)
        elif self.state is StepState.IN_PROGRESS:
            require(self.attempt_number > 0 and self.outcome is None)
        else:
            self._validate_outcome(self.state)

    def _validate_outcome(self, expected: StepState) -> None:
        record = self.outcome
        if type(record) is not StepOutcomeRecord or self.dispatched_at is None:
            raise PublicationValidationError("Missing attempt evidence")
        require(
            record.step_id == self.spec.step_id
            and record.step_kind is self.spec.step_kind
        )
        require(
            record.outcome is expected and record.attempt_number == self.attempt_number
        )
        require(self.dispatched_at <= record.recorded_at)

    def _validate_limitation(self, evidence: CapabilityLimitation) -> None:
        require_type(evidence, CapabilityLimitation)
        require(self.state is StepState.UNSUPPORTED)
        require(
            evidence.step_id == self.spec.step_id
            and evidence.step_kind is self.spec.step_kind
        )
        if self.attempt_number:
            self._validate_outcome(StepState.RECOVERABLE_FAILURE)
            require(
                self.outcome is not None
                and self.outcome.recorded_at <= evidence.recorded_at
            )
        else:
            require(self.outcome is None)


@dataclass(frozen=True, slots=True)
class SynchronizationOperation:
    operation_id: PublicationOperationId
    listing_id: PublicationListingId
    action: Action
    target_content_version: int | None
    created_at: datetime
    updated_at: datetime
    steps: tuple[OperationStepState, ...]

    @classmethod
    def create(
        cls,
        operation_id: PublicationOperationId,
        listing_id: PublicationListingId,
        action: Action,
        target_content_version: int | None,
        created_at: datetime,
        specs: tuple[PlannedStepSpec, ...],
    ) -> SynchronizationOperation:
        require_type(specs, tuple)
        require(1 <= len(specs) <= 3)
        when = utc_timestamp(created_at)
        return cls(
            operation_id,
            listing_id,
            action,
            target_content_version,
            when,
            when,
            tuple(OperationStepState(spec) for spec in specs),
        )

    def __post_init__(self) -> None:
        require_type(self.operation_id, PublicationOperationId)
        require_type(self.listing_id, PublicationListingId)
        require_type(self.action, Action)
        object.__setattr__(self, "created_at", utc_timestamp(self.created_at))
        object.__setattr__(self, "updated_at", utc_timestamp(self.updated_at))
        require(self.created_at <= self.updated_at)
        require_type(self.steps, tuple)
        require(1 <= len(self.steps) <= 3)
        for step in self.steps:
            require_type(step, OperationStepState)
            self._validate_lifetime(step)
        ids = (
            self.operation_id.value,
            self.listing_id.value,
            *(s.spec.step_id.value for s in self.steps),
        )
        require(len(set(ids)) == len(ids))
        self._validate_layout()
        self._validate_uncertainty()
        if len(self.steps) == 3:
            self._validate_pin(self.steps[1], self.steps[2])

    @staticmethod
    def _validate_pin(comment: OperationStepState, pin: OperationStepState) -> None:
        if pin.state is StepState.PENDING:
            return
        if comment.state is not StepState.ACKNOWLEDGED or comment.outcome is None:
            raise PublicationValidationError(
                "Pin requires the acknowledged operation comment"
            )
        since = pin.dispatched_at
        if since is None and pin.limitation is not None:
            since = pin.limitation.recorded_at
        require(since is not None and comment.outcome.recorded_at <= since)
        if pin.state is StepState.ACKNOWLEDGED:
            require(
                pin.outcome is not None
                and pin.outcome.acknowledged_pin_target
                == comment.outcome.acknowledged_comment
            )

    def _validate_uncertainty(self) -> None:
        earliest = min(
            (
                s.outcome.recorded_at
                for s in self.steps
                if s.state is StepState.UNKNOWN and s.outcome is not None
            ),
            default=None,
        )
        if earliest is not None:
            require(
                all(
                    s.dispatched_at is None or s.dispatched_at <= earliest
                    for s in self.steps
                )
            )

    def _validate_layout(self) -> None:
        action = self.action
        require(action not in (Action.NO_OP, Action.DEFER))
        if action in (
            Action.INITIAL_PUBLISH,
            Action.REFRESH_AVAILABLE,
        ):
            require_positive_int(self.target_content_version)
        else:
            require(self.target_content_version is None)
        expected = (
            (StepKind.CHANNEL_POST_CREATE,)
            if action is Action.INITIAL_PUBLISH
            else _UPDATE_LAYOUT[: len(self.steps)]
        )
        require(tuple(s.spec.step_kind for s in self.steps) == expected)

    def _validate_lifetime(self, step: OperationStepState) -> None:
        if step.dispatched_at is not None:
            require(self.created_at <= step.dispatched_at <= self.updated_at)
        if step.outcome is not None:
            require(step.outcome.recorded_at <= self.updated_at)
        if step.limitation is not None:
            require(step.limitation.operation_id == self.operation_id)
            require(self.created_at <= step.limitation.recorded_at <= self.updated_at)

    @property
    def has_in_flight_step(self) -> bool:
        return any(s.state is StepState.IN_PROGRESS for s in self.steps)

    @property
    def has_unknown_outcome(self) -> bool:
        return any(s.state is StepState.UNKNOWN for s in self.steps)

    @property
    def has_permanent_failure(self) -> bool:
        return any(s.state is StepState.PERMANENT_FAILURE for s in self.steps)

    @property
    def has_limitation(self) -> bool:
        return any(s.state is StepState.UNSUPPORTED for s in self.steps)

    @property
    def is_fully_acknowledged(self) -> bool:
        return all(s.state is StepState.ACKNOWLEDGED for s in self.steps)

    def _bound_step(
        self, step_id: PublicationStepId, kind: StepKind
    ) -> OperationStepState:
        require_type(step_id, PublicationStepId)
        require_type(kind, StepKind)
        for step in self.steps:
            if step.spec.step_id == step_id and step.spec.step_kind is kind:
                return step
        raise PublicationStateError("Unplanned step binding")

    def _change(
        self, step: OperationStepState, at: datetime, **fields: object
    ) -> SynchronizationOperation:
        if at < self.updated_at:
            raise PublicationStateError("Evidence time regressed")
        try:
            new_step = replace(step, **fields)
            return replace(
                self,
                updated_at=at,
                steps=tuple(new_step if old is step else old for old in self.steps),
            )
        except PublicationValidationError:
            pass
        raise PublicationStateError("Contradictory operation transition")

    def _mark_step_dispatched(
        self, step_id: PublicationStepId, kind: StepKind, at: datetime
    ) -> SynchronizationOperation:
        when = utc_timestamp(at)
        step = self._bound_step(step_id, kind)
        if self.has_unknown_outcome or step.state not in (
            StepState.PENDING,
            StepState.RECOVERABLE_FAILURE,
        ):
            raise PublicationStateError("Step cannot enter progress")
        return self._change(
            step,
            when,
            state=StepState.IN_PROGRESS,
            attempt_number=step.attempt_number + 1,
            dispatched_at=when,
            outcome=None,
        )

    def apply_outcome(self, record: StepOutcomeRecord) -> SynchronizationOperation:
        return self._record_outcome(record, expected=StepState.IN_PROGRESS)

    def resolve_unknown(self, record: StepOutcomeRecord) -> SynchronizationOperation:
        require_type(record, StepOutcomeRecord)
        if record.outcome is StepState.UNKNOWN:
            raise PublicationStateError("Resolution needs a known outcome")
        return self._record_outcome(record, expected=StepState.UNKNOWN)

    def _record_outcome(
        self, record: StepOutcomeRecord, *, expected: StepState
    ) -> SynchronizationOperation:
        require_type(record, StepOutcomeRecord)
        step = self._bound_step(record.step_id, record.step_kind)
        if step.outcome == record:
            return self
        if step.state is not expected or step.attempt_number != record.attempt_number:
            raise PublicationStateError("Outcome does not match the current attempt")
        return self._change(
            step, record.recorded_at, state=record.outcome, outcome=record
        )

    def record_capability_limitation(
        self, evidence: CapabilityLimitation
    ) -> SynchronizationOperation:
        require_type(evidence, CapabilityLimitation)
        step = self._bound_step(evidence.step_id, evidence.step_kind)
        if evidence.operation_id != self.operation_id:
            raise PublicationStateError("Limitation belongs to a different operation")
        if step.limitation == evidence:
            return self
        if step.state not in (StepState.PENDING, StepState.RECOVERABLE_FAILURE):
            raise PublicationStateError("Limitation cannot replace the current result")
        return self._change(
            step, evidence.recorded_at, state=StepState.UNSUPPORTED, limitation=evidence
        )
