"""Bounded, ordered publication evidence; durable identity allocation is upstream."""

from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum, auto
from typing import Self
from uuid import UUID

from notification.publication.domain.association import (
    ChannelPostIdentity,
    DiscussionThreadIdentity,
    StatusCommentIdentity,
    StepKind,
    StepState,
    TrustedPublicationDestination,
    utc_timestamp,
)
from notification.publication.domain.desired_state import (
    DesiredPublicationAction as Action,
)
from notification.publication.domain.operations import (
    SynchronizationOperation as Operation,
)
from notification.publication.domain.values import (
    ExternalRepresentationState,
    PublicationListingId,
    PublicationStateError,
    PublicationValidationError,
    require,
    require_type,
)
from notification.publication.domain.values import (
    ExternalRepresentationStatus as Status,
)


class Health(StrEnum):
    AMBIGUOUS_RECOVERY_REQUIRED = auto()
    UNRESOLVED_FAILURE = auto()
    UNRESOLVED_LIMITATION = auto()
    REQUIRES_WORK = auto()
    SYNCHRONIZED = auto()


STATUS = {
    Action.INITIAL_PUBLISH: Status.AVAILABLE,
    Action.REFRESH_AVAILABLE: Status.AVAILABLE,
    Action.MARK_UNAVAILABLE: Status.UNAVAILABLE,
    Action.HIDE_RESTRICTED: Status.RESTRICTED_HIDDEN,
    Action.MARK_DELETED: Status.DELETED,
}
type Category = tuple[StepKind, StepState]


def identities(op: Operation) -> set[UUID]:
    return {op.operation_id.value, *(s.spec.step_id.value for s in op.steps)}


def categories(op: Operation) -> set[Category]:
    result: set[Category] = set()
    for step in op.steps:
        if step.state in (StepState.UNSUPPORTED, StepState.PERMANENT_FAILURE):
            result.add((step.spec.step_kind, step.state))
        if step.outcome and step.outcome.outcome is StepState.RECOVERABLE_FAILURE:
            result.add((step.spec.step_kind, StepState.RECOVERABLE_FAILURE))
    return result


def witnesses(ops: tuple[Operation, ...]) -> tuple[Operation, ...]:
    """Assign each role to its latest representative in logical (not UUID) order."""
    latest: dict[object, Operation] = {}
    for op in ops:
        if op.is_fully_acknowledged:
            latest["completed"] = op
        for category in categories(op):
            latest[category] = op
        for step in op.steps:
            if step.state is StepState.ACKNOWLEDGED:
                latest[step.spec.step_kind] = op
        if op.steps[0].state is StepState.ACKNOWLEDGED:
            latest["channel"] = op
            if op.target_content_version is not None:
                latest["available"] = op
    # Channel-update is not a separate role from latest channel action.
    latest.pop(StepKind.CHANNEL_POST_UPDATE, None)
    selected = set(latest.values())
    return tuple(op for op in ops if op in selected)


@dataclass(frozen=True, slots=True)
class Evidence:
    listing_id: PublicationListingId
    destination: TrustedPublicationDestination
    thread: DiscussionThreadIdentity | None = None
    retained: tuple[Operation, ...] = ()
    active: Operation | None = None
    completion_count: int = 0
    last_reconciled_at: datetime | None = None
    occurrences: tuple[tuple[StepKind, StepState, int], ...] = ()

    def __post_init__(self) -> None:
        require_type(self.listing_id, PublicationListingId)
        require_type(self.destination, TrustedPublicationDestination)
        require_type(self.retained, tuple)
        require(len(self.retained) <= 18)
        if self.thread is not None:
            require_type(self.thread, DiscussionThreadIdentity)
        if self.active is not None:
            require_type(self.active, Operation)
            require(not self.active.is_fully_acknowledged)
        if self.last_reconciled_at is not None:
            object.__setattr__(
                self, "last_reconciled_at", utc_timestamp(self.last_reconciled_at)
            )
        self._validate_history()
        self._validate_counts()
        require(self.retained == witnesses(self.retained))
        require_type(self.completion_count, int)
        completed = sum(op.is_fully_acknowledged for op in self.retained)
        require(
            self.completion_count >= completed
            and bool(completed) == bool(self.completion_count)
        )
        last = self.last_finalized
        if last is not None and last.action is Action.INITIAL_PUBLISH:
            require(self.completion_count == 1)
        if self.thread:
            require(self.thread.channel_post == self.channel_post)
            require(self.thread.discussion_chat == self.destination.discussion_chat)

    @property
    def operations(self) -> tuple[Operation, ...]:
        return self.retained if self.active is None else (*self.retained, self.active)

    def _latest_channel_witness_indexes(self) -> tuple[int, int]:
        """Return the latest available and latest channel acknowledgement indexes."""
        latest_available = latest_channel = -1
        for index, operation in enumerate(self.retained):
            require_type(operation, Operation)
            if operation.steps[0].state is StepState.ACKNOWLEDGED:
                latest_channel = index
                if operation.target_content_version is not None:
                    latest_available = index
        return latest_available, latest_channel

    @staticmethod
    def _constrain_predecessors(
        operation: Operation,
        possible: set[Status | None],
        version: int,
        *,
        allow_compacted_effects: bool,
    ) -> set[Status | None]:
        """Narrow feasible visibility without fabricating a missing witness."""
        candidates = possible.copy()
        if allow_compacted_effects:
            # There is no missing availability acknowledgement after the latest
            # availability witness. Missing nonavailable effects can move only
            # AVAILABLE -> UNAVAILABLE -> RESTRICTED_HIDDEN (or hide directly).
            # A deletion cannot be missing before another operation.
            if Status.AVAILABLE in candidates:
                candidates.add(Status.UNAVAILABLE)
            if Status.UNAVAILABLE in candidates:
                candidates.add(Status.RESTRICTED_HIDDEN)
        if operation.action is Action.MARK_UNAVAILABLE:
            candidates.intersection_update({Status.AVAILABLE})
        elif operation.action is Action.HIDE_RESTRICTED:
            candidates.intersection_update({Status.AVAILABLE, Status.UNAVAILABLE})
        elif (
            operation.action is Action.REFRESH_AVAILABLE
            and operation.target_content_version == version
        ):
            candidates.discard(Status.AVAILABLE)
        require(bool(candidates))
        return candidates

    def _validate_history(self, outgoing: Operation | None = None) -> None:
        seen = {self.listing_id.value}
        post: ChannelPostIdentity | None = None
        version = 0
        status = None
        possible: set[Status | None] = {None}
        previous = None
        operations = self.operations if outgoing is None else (*self.retained, outgoing)
        latest_available, latest_channel = self._latest_channel_witness_indexes()
        for index, op in enumerate(operations):
            require_type(op, Operation)
            require(
                op.listing_id == self.listing_id and seen.isdisjoint(identities(op))
            )
            seen.update(identities(op))
            require(previous is None or previous <= op.created_at)
            previous = op.updated_at
            require(
                self.last_reconciled_at is not None
                and op.created_at <= self.last_reconciled_at
            )
            if index < len(self.retained):
                require(not op.has_unknown_outcome and not op.has_in_flight_step)
                require(
                    op.is_fully_acknowledged
                    or (
                        self.last_reconciled_at is not None
                        and op.updated_at <= self.last_reconciled_at
                    )
                )
            # After the latest availability witness, no acknowledged restoration
            # can be missing. A nonavailable effect can still be compacted away
            # by a newer channel acknowledgement. Only after the latest channel
            # witness (including current/outgoing work) is the predecessor exact.
            if index > latest_available:
                possible = self._constrain_predecessors(
                    op,
                    possible,
                    version,
                    allow_compacted_effects=index <= latest_channel,
                )
            require(status is not Status.DELETED)
            require((op.action is Action.INITIAL_PUBLISH) == (post is None))
            self._validate_discussion(op, post)
            if op.target_content_version is not None:
                require(op.target_content_version >= version)
            first = op.steps[0]
            if first.state is StepState.ACKNOWLEDGED and first.outcome:
                if first.outcome.acknowledged_channel_post:
                    post = first.outcome.acknowledged_channel_post
                    require(post.channel_chat == self.destination.channel_chat)
                if op.target_content_version is not None:
                    version = op.target_content_version
                status = STATUS[op.action]
                possible = {status}

    def _validate_discussion(
        self, op: Operation, post: ChannelPostIdentity | None
    ) -> None:
        for step in op.steps[1:]:
            if step.attempt_number:
                require(self.thread is not None and self.thread.channel_post == post)
            outcome = step.outcome
            if outcome:
                for target in (
                    outcome.acknowledged_comment,
                    outcome.acknowledged_pin_target,
                ):
                    if target is not None:
                        require(target.thread == self.thread)

    @property
    def last_finalized(self) -> Operation | None:
        return next(
            (op for op in reversed(self.retained) if op.is_fully_acknowledged), None
        )

    @property
    def channel_post(self) -> ChannelPostIdentity | None:
        for op in self.operations:
            outcome = op.steps[0].outcome
            if outcome and outcome.acknowledged_channel_post:
                return outcome.acknowledged_channel_post
        return None

    @property
    def representation(self) -> ExternalRepresentationState | None:
        version = None
        state = None
        for op in self.operations:
            if op.steps[0].state is StepState.ACKNOWLEDGED:
                version = op.target_content_version or version
                state = ExternalRepresentationState(
                    self.listing_id, STATUS[op.action], version
                )
        return state

    def _comment(self, pinned: bool) -> StatusCommentIdentity | None:
        for op in reversed(self.operations):
            for step in op.steps[1:]:
                if step.outcome:
                    target = (
                        step.outcome.acknowledged_pin_target
                        if pinned
                        else step.outcome.acknowledged_comment
                    )
                    if target:
                        return target
        return None

    @property
    def latest_comment(self) -> StatusCommentIdentity | None:
        return self._comment(False)

    @property
    def pinned_comment(self) -> StatusCommentIdentity | None:
        return self._comment(True)

    @property
    def health(self) -> Health:
        if self.active and self.active.has_unknown_outcome:
            return Health.AMBIGUOUS_RECOVERY_REQUIRED
        if any(op.has_permanent_failure for op in self.operations):
            return Health.UNRESOLVED_FAILURE
        if any(op.has_limitation for op in self.operations):
            return Health.UNRESOLVED_LIMITATION
        return Health.REQUIRES_WORK if self.active else Health.SYNCHRONIZED

    def _validate_counts(self) -> None:
        require_type(self.occurrences, tuple)
        observed = Counter(key for op in self.retained for key in categories(op))
        totals = {}
        for entry in self.occurrences:
            require_type(entry, tuple)
            require(len(entry) == 3)
            kind, state, n = entry
            require_type(kind, StepKind)
            require_type(state, StepState)
            require_type(n, int)
            key = kind, state
            require(key not in totals and n >= observed[key] > 0)
            totals[key] = n
        require(totals.keys() == observed.keys())

    def _validate_archival_transition(self, outgoing: Operation) -> None:
        """Only retire the current snapshot or finalize its actual last attempt."""
        require_type(outgoing, Operation)
        current = self.active
        if current is None:
            raise PublicationValidationError("No current operation to archive")
        if outgoing == current:
            require(not current.has_unknown_outcome and not current.has_in_flight_step)
            require(
                self.last_reconciled_at is not None
                and current.updated_at <= self.last_reconciled_at
            )
            return
        require(outgoing.is_fully_acknowledged)
        require(len(current.steps) == len(outgoing.steps))
        changed = [
            (before, after)
            for before, after in zip(current.steps, outgoing.steps, strict=True)
            if before != after
        ]
        require(len(changed) == 1)
        before, after = changed[0]
        if after.outcome is None:
            raise PublicationValidationError("Missing final outcome")
        try:
            expected = (
                current.resolve_unknown(after.outcome)
                if before.state is StepState.UNKNOWN
                else current.apply_outcome(after.outcome)
            )
        except PublicationStateError as exc:
            raise PublicationValidationError("Invalid archival transition") from exc
        # The existing transition verifies the exact attempt and preserves every
        # other step, identity, action, version and creation timestamp.
        require(expected == outgoing)

    def _archive(self, op: Operation) -> Self:
        """Compact an outgoing validated snapshot, without authorizing execution."""
        self._validate_archival_transition(op)
        self._validate_history(outgoing=op)
        totals = Counter({(k, s): n for k, s, n in self.occurrences})
        totals.update(categories(op))
        return replace(
            self,
            retained=witnesses((*self.retained, op)),
            active=None,
            completion_count=self.completion_count + int(op.is_fully_acknowledged),
            occurrences=tuple((k, s, n) for (k, s), n in sorted(totals.items())),
        )
