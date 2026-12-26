"""Pure external representation reconciliation policy for Telegram publications."""

from dataclasses import dataclass
from enum import StrEnum, auto

from notification.publication.domain.values import (
    AuthoritativeDecisionUnavailable,
    AuthoritativePublicationDecision,
    AuthoritativePublicationRevalidation,
    AuthoritativeVisibility,
    ExternalRepresentationState,
    ExternalRepresentationStatus,
    PublicationStateError,
    PublicationTriggerEvent,
    PublicationTriggerKind,
    PublicationValidationError,
    require,
    require_machine_code,
    require_positive_int,
    require_type,
)


class DesiredPublicationAction(StrEnum):
    """Target external synchronization action derived from authoritative visibility."""

    NO_OP = auto()
    DEFER = auto()
    INITIAL_PUBLISH = auto()
    REFRESH_AVAILABLE = auto()
    MARK_UNAVAILABLE = auto()
    HIDE_RESTRICTED = auto()
    MARK_DELETED = auto()


class DesiredDecisionReason(StrEnum):
    """Machine-readable reason explaining a desired publication action."""

    ELIGIBLE_INITIAL_PUBLICATION = auto()
    INELIGIBLE_NO_REPRESENTATION = auto()
    APPROVED_CONTENT_UPDATED = auto()
    ELIGIBILITY_RESTORED = auto()
    RESTRICTION_CLEARED_AND_ELIGIBLE = auto()
    ALREADY_SYNCHRONIZED_AVAILABLE = auto()
    LISTING_INELIGIBLE = auto()
    ALREADY_SYNCHRONIZED_UNAVAILABLE = auto()
    PROTECTIVE_RESTRICTION_ACTIVE = auto()
    ALREADY_SYNCHRONIZED_RESTRICTED = auto()
    ALREADY_HIDDEN_WHILE_INELIGIBLE = auto()
    LISTING_DELETED = auto()
    ALREADY_SYNCHRONIZED_DELETED = auto()
    AUTHORITATIVE_DECISION_UNAVAILABLE = auto()


def _build_decision_contracts() -> dict[
    AuthoritativeVisibility,
    tuple[tuple[DesiredPublicationAction, DesiredDecisionReason], ...],
]:
    action = DesiredPublicationAction
    reason = DesiredDecisionReason
    visibility = AuthoritativeVisibility
    return {
        visibility.AVAILABLE: (
            (action.INITIAL_PUBLISH, reason.ELIGIBLE_INITIAL_PUBLICATION),
            (action.REFRESH_AVAILABLE, reason.APPROVED_CONTENT_UPDATED),
            (action.REFRESH_AVAILABLE, reason.ELIGIBILITY_RESTORED),
            (action.REFRESH_AVAILABLE, reason.RESTRICTION_CLEARED_AND_ELIGIBLE),
            (action.NO_OP, reason.ALREADY_SYNCHRONIZED_AVAILABLE),
        ),
        visibility.UNAVAILABLE: (
            (action.MARK_UNAVAILABLE, reason.LISTING_INELIGIBLE),
            (action.NO_OP, reason.INELIGIBLE_NO_REPRESENTATION),
            (action.NO_OP, reason.ALREADY_SYNCHRONIZED_UNAVAILABLE),
            (action.NO_OP, reason.ALREADY_HIDDEN_WHILE_INELIGIBLE),
        ),
        visibility.RESTRICTED_HIDDEN: (
            (action.HIDE_RESTRICTED, reason.PROTECTIVE_RESTRICTION_ACTIVE),
            (action.NO_OP, reason.INELIGIBLE_NO_REPRESENTATION),
            (action.NO_OP, reason.ALREADY_SYNCHRONIZED_RESTRICTED),
        ),
        visibility.DELETED: (
            (action.MARK_DELETED, reason.LISTING_DELETED),
            (action.NO_OP, reason.INELIGIBLE_NO_REPRESENTATION),
            (action.NO_OP, reason.ALREADY_SYNCHRONIZED_DELETED),
        ),
    }


_DECISION_CONTRACTS = _build_decision_contracts()


@dataclass(frozen=True, slots=True)
class DesiredPublicationDecision:
    """Validated output of desired-state external representation reconciliation."""

    action: DesiredPublicationAction
    reason: DesiredDecisionReason
    authoritative_visibility: AuthoritativeVisibility | None
    target_content_version: int | None
    stale_trigger_observed: bool
    authoritative_denial_reason_code: str | None = None

    def __post_init__(self) -> None:
        require_type(self.action, DesiredPublicationAction)
        require_type(self.reason, DesiredDecisionReason)
        require_type(self.stale_trigger_observed, bool)
        if self.authoritative_visibility is not None:
            require_type(self.authoritative_visibility, AuthoritativeVisibility)
        if self.target_content_version is not None:
            require_positive_int(self.target_content_version)
        if self.authoritative_denial_reason_code is not None:
            require_machine_code(self.authoritative_denial_reason_code)
        self._validate_decision_consistency()

    def _validate_decision_consistency(self) -> None:
        if self.action is DesiredPublicationAction.DEFER:
            require(
                self.reason is DesiredDecisionReason.AUTHORITATIVE_DECISION_UNAVAILABLE
                and self.authoritative_visibility is None
                and self.target_content_version is None
                and not self.stale_trigger_observed
                and self.authoritative_denial_reason_code is None,
                "Deferral decision cannot carry authoritative visibility or target data",
            )
            return
        visibility = self.authoritative_visibility
        if visibility is None:
            raise PublicationValidationError(
                "Non-deferral decision requires authoritative_visibility"
            )
        require(
            (self.action, self.reason) in _DECISION_CONTRACTS[visibility],
            "Decision action and reason contradict authoritative_visibility",
        )
        if visibility is AuthoritativeVisibility.AVAILABLE:
            require(
                self.target_content_version is not None
                and self.authoritative_denial_reason_code is None,
                "Available decision requires target_content_version without denial",
            )
            return
        require(
            self.target_content_version is None,
            "Ineligible decision cannot carry target_content_version",
        )


def _validate_inputs(
    authoritative: AuthoritativePublicationRevalidation,
    representation: ExternalRepresentationState | None,
    trigger: PublicationTriggerEvent | None,
) -> None:
    authoritative_type = type(authoritative)
    require(
        authoritative_type is AuthoritativePublicationDecision
        or authoritative_type is AuthoritativeDecisionUnavailable,
        "Expected validated authoritative revalidation outcome",
    )
    if representation is not None:
        require_type(representation, ExternalRepresentationState)
        require(
            representation.listing_id == authoritative.listing_id,
            "Representation listing_id mismatch",
        )
    if trigger is not None:
        require_type(trigger, PublicationTriggerEvent)
        require(
            trigger.listing_id == authoritative.listing_id,
            "Trigger listing_id mismatch",
        )


def _guard_representation_transition(
    authoritative: AuthoritativePublicationDecision,
    representation: ExternalRepresentationState,
) -> None:
    if (
        representation.status is ExternalRepresentationStatus.DELETED
        and authoritative.desired_visibility is not AuthoritativeVisibility.DELETED
    ):
        raise PublicationStateError("Deleted listing cannot be restored or republished")
    if (
        authoritative.content_version is not None
        and representation.synchronized_content_version is not None
        and authoritative.content_version < representation.synchronized_content_version
    ):
        raise PublicationStateError(
            "Authoritative content_version regressed behind representation"
        )


def _reconcile_available(
    authoritative: AuthoritativePublicationDecision,
    representation: ExternalRepresentationState,
) -> tuple[DesiredPublicationAction, DesiredDecisionReason]:
    action = DesiredPublicationAction
    reason = DesiredDecisionReason
    status = representation.status
    if status is ExternalRepresentationStatus.AVAILABLE:
        if authoritative.content_version == representation.synchronized_content_version:
            return (action.NO_OP, reason.ALREADY_SYNCHRONIZED_AVAILABLE)
        return (action.REFRESH_AVAILABLE, reason.APPROVED_CONTENT_UPDATED)
    if status is ExternalRepresentationStatus.UNAVAILABLE:
        return (action.REFRESH_AVAILABLE, reason.ELIGIBILITY_RESTORED)
    return (action.REFRESH_AVAILABLE, reason.RESTRICTION_CLEARED_AND_ELIGIBLE)


def _reconcile_non_available(
    visibility: AuthoritativeVisibility,
    status: ExternalRepresentationStatus,
) -> tuple[DesiredPublicationAction, DesiredDecisionReason]:
    action = DesiredPublicationAction
    reason = DesiredDecisionReason
    if visibility is AuthoritativeVisibility.DELETED:
        if status is ExternalRepresentationStatus.DELETED:
            return (action.NO_OP, reason.ALREADY_SYNCHRONIZED_DELETED)
        return (action.MARK_DELETED, reason.LISTING_DELETED)
    if visibility is AuthoritativeVisibility.RESTRICTED_HIDDEN:
        if status is ExternalRepresentationStatus.RESTRICTED_HIDDEN:
            return (action.NO_OP, reason.ALREADY_SYNCHRONIZED_RESTRICTED)
        return (action.HIDE_RESTRICTED, reason.PROTECTIVE_RESTRICTION_ACTIVE)
    if status is ExternalRepresentationStatus.AVAILABLE:
        return (action.MARK_UNAVAILABLE, reason.LISTING_INELIGIBLE)
    if status is ExternalRepresentationStatus.UNAVAILABLE:
        return (action.NO_OP, reason.ALREADY_SYNCHRONIZED_UNAVAILABLE)
    return (action.NO_OP, reason.ALREADY_HIDDEN_WHILE_INELIGIBLE)


def _reconcile_action_and_reason(
    authoritative: AuthoritativePublicationDecision,
    representation: ExternalRepresentationState | None,
) -> tuple[DesiredPublicationAction, DesiredDecisionReason]:
    visibility = authoritative.desired_visibility
    if representation is None:
        action = DesiredPublicationAction
        reason = DesiredDecisionReason
        if visibility is AuthoritativeVisibility.AVAILABLE:
            return (action.INITIAL_PUBLISH, reason.ELIGIBLE_INITIAL_PUBLICATION)
        return (action.NO_OP, reason.INELIGIBLE_NO_REPRESENTATION)
    if visibility is AuthoritativeVisibility.AVAILABLE:
        return _reconcile_available(authoritative, representation)
    return _reconcile_non_available(visibility, representation.status)


def _is_stale_trigger(
    authoritative: AuthoritativePublicationDecision,
    trigger: PublicationTriggerEvent | None,
) -> bool:
    if trigger is None:
        return False
    if authoritative.desired_visibility is AuthoritativeVisibility.DELETED:
        return trigger.kind is not PublicationTriggerKind.LISTING_DELETED
    return (
        trigger.kind is PublicationTriggerKind.LISTING_DELETED
        or trigger.event_is_public_eligible is not authoritative.is_public_eligible
        or trigger.event_content_version != authoritative.content_version
    )


_DEFER_DECISION = DesiredPublicationDecision(
    DesiredPublicationAction.DEFER,
    DesiredDecisionReason.AUTHORITATIVE_DECISION_UNAVAILABLE,
    None,
    None,
    False,
)


def decide_publication_action(
    *,
    authoritative: AuthoritativePublicationRevalidation,
    representation: ExternalRepresentationState | None = None,
    trigger: PublicationTriggerEvent | None = None,
) -> DesiredPublicationDecision:
    """Reconcile external publication state from Marketplace's authoritative data."""
    _validate_inputs(authoritative, representation, trigger)
    if isinstance(authoritative, AuthoritativeDecisionUnavailable):
        return _DEFER_DECISION
    if representation is not None:
        _guard_representation_transition(authoritative, representation)
    action, reason = _reconcile_action_and_reason(authoritative, representation)
    target_version = (
        authoritative.content_version
        if authoritative.desired_visibility is AuthoritativeVisibility.AVAILABLE
        else None
    )
    return DesiredPublicationDecision(
        action=action,
        reason=reason,
        authoritative_visibility=authoritative.desired_visibility,
        target_content_version=target_version,
        stale_trigger_observed=_is_stale_trigger(authoritative, trigger),
        authoritative_denial_reason_code=authoritative.denial_reason_code,
    )
