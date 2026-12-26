import subprocess
import sys
from dataclasses import replace
from textwrap import dedent
from typing import cast
from uuid import UUID, SafeUUID

import pytest

from notification.publication.domain.desired_state import (
    DesiredDecisionReason,
    DesiredPublicationAction,
    DesiredPublicationDecision,
    decide_publication_action,
)
from notification.publication.domain.values import (
    AuthoritativeDecisionUnavailable,
    AuthoritativePublicationDecision,
    AuthoritativeVisibility,
    ExternalRepresentationState,
    ExternalRepresentationStatus,
    PublicationListingId,
    PublicationStateError,
    PublicationTriggerEvent,
    PublicationTriggerKind,
    PublicationValidationError,
)

LISTING_ID = PublicationListingId(UUID(int=1))
OTHER_LISTING_ID = PublicationListingId(UUID(int=2))


class _UUIDSubclass(UUID):
    pass


class _DecisionSubclass(AuthoritativePublicationDecision):
    pass


class _UnavailableSubclass(AuthoritativeDecisionUnavailable):
    pass


class _RepresentationSubclass(ExternalRepresentationState):
    pass


class _TriggerSubclass(PublicationTriggerEvent):
    pass


class _EqualToDecisionMeta(type):
    def __eq__(cls, other: object) -> bool:
        return other is AuthoritativePublicationDecision


class _SpoofedAuthoritativeDecision(metaclass=_EqualToDecisionMeta):
    listing_id = LISTING_ID
    desired_visibility = AuthoritativeVisibility.AVAILABLE
    is_public_eligible = False
    is_restricted = True
    content_version = 2
    approved_content_version = None
    denial_reason_code = None


class _EqualToUnavailableMeta(type):
    def __eq__(cls, other: object) -> bool:
        return other is AuthoritativeDecisionUnavailable


class _SpoofedAuthoritativeUnavailable(metaclass=_EqualToUnavailableMeta):
    listing_id = LISTING_ID
    reason_code = "SPOOFED"


def _malformed_uuid(**fields: object) -> UUID:
    value = object.__new__(UUID)
    for name, field_value in fields.items():
        object.__setattr__(value, name, field_value)
    return value


def test_publication_listing_id_validates_canonical_uuid() -> None:
    for number in (0, 2**128 - 1):
        value = UUID(int=number)
        assert value.is_safe is SafeUUID.unknown
        assert PublicationListingId(value).value == value

    for invalid in (
        _UUIDSubclass(int=1),
        _malformed_uuid(),
        _malformed_uuid(int=True, is_safe=SafeUUID.unknown),
        _malformed_uuid(int=-1, is_safe=SafeUUID.unknown),
        _malformed_uuid(int=2**128, is_safe=SafeUUID.unknown),
        _malformed_uuid(int=1, is_safe=-1),
        _malformed_uuid(int=1),
        "private listing uuid",
    ):
        with pytest.raises(PublicationValidationError) as error:
            PublicationListingId(cast(UUID, invalid))
        assert "private listing uuid" not in str(error.value)


def test_authoritative_decision_factories_and_allowed_equal_versions() -> None:
    available = AuthoritativePublicationDecision.available(
        LISTING_ID, content_version=2
    )
    assert available.desired_visibility is AuthoritativeVisibility.AVAILABLE
    assert available.is_public_eligible is True
    assert available.is_restricted is False
    assert available.content_version == 2
    assert available.approved_content_version == 2
    assert available.denial_reason_code is None

    unavailable_same_ver = AuthoritativePublicationDecision.unavailable(
        LISTING_ID,
        content_version=2,
        approved_content_version=2,
        denial_reason_code="LISTING_INACTIVE",
    )
    assert (
        unavailable_same_ver.desired_visibility is AuthoritativeVisibility.UNAVAILABLE
    )
    assert unavailable_same_ver.approved_content_version == 2
    assert unavailable_same_ver.denial_reason_code == "LISTING_INACTIVE"

    restricted_same_ver = AuthoritativePublicationDecision.restricted_hidden(
        LISTING_ID,
        content_version=2,
        approved_content_version=2,
        denial_reason_code="PROTECTIVE_RESTRICTION",
    )
    assert (
        restricted_same_ver.desired_visibility
        is AuthoritativeVisibility.RESTRICTED_HIDDEN
    )
    assert restricted_same_ver.is_restricted is True
    assert restricted_same_ver.approved_content_version == 2

    deleted = AuthoritativePublicationDecision.deleted(
        LISTING_ID, denial_reason_code="LISTING_DELETED"
    )
    assert deleted.desired_visibility is AuthoritativeVisibility.DELETED
    assert deleted.content_version is None
    assert deleted.approved_content_version is None


@pytest.mark.parametrize(
    "kwargs",
    [
        # AVAILABLE contradictions
        {
            "desired_visibility": AuthoritativeVisibility.AVAILABLE,
            "is_public_eligible": False,
            "is_restricted": False,
            "content_version": 2,
            "approved_content_version": 2,
        },
        {
            "desired_visibility": AuthoritativeVisibility.AVAILABLE,
            "is_public_eligible": True,
            "is_restricted": True,
            "content_version": 2,
            "approved_content_version": 2,
        },
        {
            "desired_visibility": AuthoritativeVisibility.AVAILABLE,
            "is_public_eligible": True,
            "is_restricted": False,
            "content_version": None,
            "approved_content_version": None,
        },
        {
            "desired_visibility": AuthoritativeVisibility.AVAILABLE,
            "is_public_eligible": True,
            "is_restricted": False,
            "content_version": 2,
            "approved_content_version": None,
        },
        {
            "desired_visibility": AuthoritativeVisibility.AVAILABLE,
            "is_public_eligible": True,
            "is_restricted": False,
            "content_version": 2,
            "approved_content_version": 1,
        },
        {
            "desired_visibility": AuthoritativeVisibility.AVAILABLE,
            "is_public_eligible": True,
            "is_restricted": False,
            "content_version": 2,
            "approved_content_version": 3,
        },
        {
            "desired_visibility": AuthoritativeVisibility.AVAILABLE,
            "is_public_eligible": True,
            "is_restricted": False,
            "content_version": 2,
            "approved_content_version": 2,
            "denial_reason_code": "UNEXPECTED_DENIAL",
        },
        # UNAVAILABLE contradictions
        {
            "desired_visibility": AuthoritativeVisibility.UNAVAILABLE,
            "is_public_eligible": True,
            "is_restricted": False,
            "content_version": 2,
            "approved_content_version": 2,
        },
        {
            "desired_visibility": AuthoritativeVisibility.UNAVAILABLE,
            "is_public_eligible": False,
            "is_restricted": True,
            "content_version": 2,
            "approved_content_version": 2,
        },
        {
            "desired_visibility": AuthoritativeVisibility.UNAVAILABLE,
            "is_public_eligible": False,
            "is_restricted": False,
            "content_version": None,
            "approved_content_version": None,
        },
        {
            "desired_visibility": AuthoritativeVisibility.UNAVAILABLE,
            "is_public_eligible": False,
            "is_restricted": False,
            "content_version": 2,
            "approved_content_version": 3,
        },
        # RESTRICTED_HIDDEN contradictions
        {
            "desired_visibility": AuthoritativeVisibility.RESTRICTED_HIDDEN,
            "is_public_eligible": True,
            "is_restricted": True,
            "content_version": 2,
            "approved_content_version": 2,
        },
        {
            "desired_visibility": AuthoritativeVisibility.RESTRICTED_HIDDEN,
            "is_public_eligible": False,
            "is_restricted": False,
            "content_version": 2,
            "approved_content_version": 2,
        },
        {
            "desired_visibility": AuthoritativeVisibility.RESTRICTED_HIDDEN,
            "is_public_eligible": False,
            "is_restricted": True,
            "content_version": None,
            "approved_content_version": None,
        },
        {
            "desired_visibility": AuthoritativeVisibility.RESTRICTED_HIDDEN,
            "is_public_eligible": False,
            "is_restricted": True,
            "content_version": 2,
            "approved_content_version": 3,
        },
        # DELETED contradictions
        {
            "desired_visibility": AuthoritativeVisibility.DELETED,
            "is_public_eligible": True,
            "is_restricted": False,
            "content_version": None,
            "approved_content_version": None,
        },
        {
            "desired_visibility": AuthoritativeVisibility.DELETED,
            "is_public_eligible": False,
            "is_restricted": True,
            "content_version": None,
            "approved_content_version": None,
        },
        {
            "desired_visibility": AuthoritativeVisibility.DELETED,
            "is_public_eligible": False,
            "is_restricted": False,
            "content_version": 1,
            "approved_content_version": None,
        },
        {
            "desired_visibility": AuthoritativeVisibility.DELETED,
            "is_public_eligible": False,
            "is_restricted": False,
            "content_version": None,
            "approved_content_version": 1,
        },
        # Type and machine-code violations
        {
            "listing_id": UUID(int=1),
            "desired_visibility": AuthoritativeVisibility.AVAILABLE,
            "is_public_eligible": True,
            "is_restricted": False,
            "content_version": 1,
            "approved_content_version": 1,
        },
        {
            "desired_visibility": "AVAILABLE",
            "is_public_eligible": True,
            "is_restricted": False,
            "content_version": 1,
            "approved_content_version": 1,
        },
        {
            "desired_visibility": AuthoritativeVisibility.AVAILABLE,
            "is_public_eligible": 1,
            "is_restricted": False,
            "content_version": 1,
            "approved_content_version": 1,
        },
        {
            "desired_visibility": AuthoritativeVisibility.AVAILABLE,
            "is_public_eligible": True,
            "is_restricted": 0,
            "content_version": 1,
            "approved_content_version": 1,
        },
        {
            "desired_visibility": AuthoritativeVisibility.AVAILABLE,
            "is_public_eligible": True,
            "is_restricted": False,
            "content_version": True,
            "approved_content_version": 1,
        },
        {
            "desired_visibility": AuthoritativeVisibility.AVAILABLE,
            "is_public_eligible": True,
            "is_restricted": False,
            "content_version": 0,
            "approved_content_version": 0,
        },
        {
            "desired_visibility": AuthoritativeVisibility.UNAVAILABLE,
            "is_public_eligible": False,
            "is_restricted": False,
            "content_version": 2,
            "approved_content_version": True,
        },
        {
            "desired_visibility": AuthoritativeVisibility.UNAVAILABLE,
            "is_public_eligible": False,
            "is_restricted": False,
            "content_version": 2,
            "approved_content_version": -1,
        },
        {
            "desired_visibility": AuthoritativeVisibility.UNAVAILABLE,
            "is_public_eligible": False,
            "is_restricted": False,
            "content_version": 2,
            "approved_content_version": 1,
            "denial_reason_code": "private rejection text\n",
        },
        {
            "desired_visibility": AuthoritativeVisibility.UNAVAILABLE,
            "is_public_eligible": False,
            "is_restricted": False,
            "content_version": 2,
            "approved_content_version": 1,
            "denial_reason_code": "",
        },
        {
            "desired_visibility": AuthoritativeVisibility.UNAVAILABLE,
            "is_public_eligible": False,
            "is_restricted": False,
            "content_version": 2,
            "approved_content_version": 1,
            "denial_reason_code": "X" * 65,
        },
    ],
)
def test_authoritative_decision_rejects_contradictions_and_invalid_types(
    kwargs: dict[str, object],
) -> None:
    params: dict[str, object] = {"listing_id": LISTING_ID}
    params.update(kwargs)
    with pytest.raises(PublicationValidationError) as error:
        AuthoritativePublicationDecision(**params)  # ty: ignore[invalid-argument-type]
    assert "private rejection text" not in str(error.value)


def test_unavailable_representation_and_trigger_validation() -> None:
    unavailable = AuthoritativeDecisionUnavailable(
        LISTING_ID, "REVALIDATION_UNAVAILABLE"
    )
    assert unavailable.reason_code == "REVALIDATION_UNAVAILABLE"
    for bad_code in ("", "x" * 65, "private error payload", 401):
        with pytest.raises(PublicationValidationError) as error:
            AuthoritativeDecisionUnavailable(LISTING_ID, cast(str, bad_code))
        assert "private error payload" not in str(error.value)
    with pytest.raises(PublicationValidationError):
        AuthoritativeDecisionUnavailable(
            cast(PublicationListingId, UUID(int=1)), "SERVICE_AUTH_FAILED"
        )

    assert (
        ExternalRepresentationState(
            LISTING_ID, ExternalRepresentationStatus.AVAILABLE, 1
        ).synchronized_content_version
        == 1
    )
    assert (
        ExternalRepresentationState(
            LISTING_ID, ExternalRepresentationStatus.UNAVAILABLE, None
        ).synchronized_content_version
        is None
    )
    for bad_rep in (
        (LISTING_ID, ExternalRepresentationStatus.AVAILABLE, None),
        (LISTING_ID, ExternalRepresentationStatus.AVAILABLE, True),
        (LISTING_ID, ExternalRepresentationStatus.AVAILABLE, 0),
        (LISTING_ID, ExternalRepresentationStatus.UNAVAILABLE, -1),
        (LISTING_ID, "AVAILABLE", 1),
        (UUID(int=1), ExternalRepresentationStatus.AVAILABLE, 1),
    ):
        with pytest.raises(PublicationValidationError):
            ExternalRepresentationState(
                cast(PublicationListingId, bad_rep[0]),
                cast(ExternalRepresentationStatus, bad_rep[1]),
                cast(int | None, bad_rep[2]),
            )

    assert (
        PublicationTriggerEvent(
            LISTING_ID, PublicationTriggerKind.LISTING_DELETED, None, False
        ).event_content_version
        is None
    )
    assert (
        PublicationTriggerEvent(
            LISTING_ID, PublicationTriggerKind.LISTING_DELETED, 3, False
        ).event_content_version
        == 3
    )
    assert (
        PublicationTriggerEvent(
            LISTING_ID, PublicationTriggerKind.LISTING_MODERATION_APPROVED, 2, False
        ).event_is_public_eligible
        is False
    )
    for bad_trigger in (
        (LISTING_ID, PublicationTriggerKind.LISTING_MODERATION_APPROVED, None, True),
        (LISTING_ID, PublicationTriggerKind.LISTING_AVAILABILITY_CHANGED, None, False),
        (LISTING_ID, PublicationTriggerKind.LISTING_MODERATION_APPROVED, True, True),
        (LISTING_ID, PublicationTriggerKind.LISTING_MODERATION_APPROVED, 0, True),
        (LISTING_ID, PublicationTriggerKind.LISTING_DELETED, None, True),
        (LISTING_ID, PublicationTriggerKind.LISTING_DELETED, 2, True),
        (LISTING_ID, "LISTING_DELETED", None, False),
        (LISTING_ID, PublicationTriggerKind.LISTING_DELETED, None, 0),
        (UUID(int=1), PublicationTriggerKind.LISTING_DELETED, None, False),
    ):
        with pytest.raises(PublicationValidationError):
            PublicationTriggerEvent(
                cast(PublicationListingId, bad_trigger[0]),
                cast(PublicationTriggerKind, bad_trigger[1]),
                cast(int | None, bad_trigger[2]),
                cast(bool, bad_trigger[3]),
            )


def test_desired_publication_decision_validates_invariants() -> None:
    valid_defer = DesiredPublicationDecision(
        action=DesiredPublicationAction.DEFER,
        reason=DesiredDecisionReason.AUTHORITATIVE_DECISION_UNAVAILABLE,
        authoritative_visibility=None,
        target_content_version=None,
        stale_trigger_observed=False,
    )
    valid_publish = DesiredPublicationDecision(
        action=DesiredPublicationAction.INITIAL_PUBLISH,
        reason=DesiredDecisionReason.ELIGIBLE_INITIAL_PUBLICATION,
        authoritative_visibility=AuthoritativeVisibility.AVAILABLE,
        target_content_version=1,
        stale_trigger_observed=False,
    )
    invalid_replacements: list[tuple[DesiredPublicationDecision, dict[str, object]]] = [
        (valid_defer, {"action": "DEFER"}),
        (valid_defer, {"reason": "AUTHORITATIVE_DECISION_UNAVAILABLE"}),
        (valid_defer, {"stale_trigger_observed": 0}),
        (valid_defer, {"reason": DesiredDecisionReason.LISTING_INELIGIBLE}),
        (valid_defer, {"authoritative_visibility": AuthoritativeVisibility.AVAILABLE}),
        (valid_defer, {"target_content_version": 1}),
        (valid_defer, {"stale_trigger_observed": True}),
        (valid_defer, {"authoritative_denial_reason_code": "SOME_CODE"}),
        (valid_publish, {"authoritative_visibility": None}),
        (valid_publish, {"authoritative_visibility": "AVAILABLE"}),
        (valid_publish, {"target_content_version": None}),
        (valid_publish, {"target_content_version": True}),
        (valid_publish, {"authoritative_denial_reason_code": "DENIED"}),
        (
            valid_publish,
            {
                "action": DesiredPublicationAction.INITIAL_PUBLISH,
                "reason": DesiredDecisionReason.LISTING_INELIGIBLE,
                "authoritative_visibility": AuthoritativeVisibility.UNAVAILABLE,
                "target_content_version": None,
            },
        ),
        (
            valid_publish,
            {
                "action": DesiredPublicationAction.REFRESH_AVAILABLE,
                "reason": DesiredDecisionReason.LISTING_INELIGIBLE,
                "authoritative_visibility": AuthoritativeVisibility.UNAVAILABLE,
                "target_content_version": None,
            },
        ),
        (
            valid_publish,
            {
                "action": DesiredPublicationAction.MARK_UNAVAILABLE,
                "reason": DesiredDecisionReason.LISTING_INELIGIBLE,
                "authoritative_visibility": AuthoritativeVisibility.UNAVAILABLE,
                "target_content_version": 1,
            },
        ),
        (
            valid_publish,
            {
                "action": DesiredPublicationAction.MARK_UNAVAILABLE,
                "reason": DesiredDecisionReason.LISTING_INELIGIBLE,
                "authoritative_visibility": AuthoritativeVisibility.UNAVAILABLE,
                "target_content_version": None,
                "authoritative_denial_reason_code": "private denial\n",
            },
        ),
        (
            valid_publish,
            {
                "action": DesiredPublicationAction.MARK_DELETED,
                "reason": DesiredDecisionReason.LISTING_DELETED,
                "authoritative_visibility": AuthoritativeVisibility.AVAILABLE,
                "target_content_version": 1,
            },
        ),
        (
            valid_publish,
            {
                "action": DesiredPublicationAction.MARK_DELETED,
                "reason": DesiredDecisionReason.ELIGIBLE_INITIAL_PUBLICATION,
                "authoritative_visibility": AuthoritativeVisibility.AVAILABLE,
                "target_content_version": 1,
            },
        ),
        (
            valid_publish,
            {
                "action": DesiredPublicationAction.HIDE_RESTRICTED,
                "reason": DesiredDecisionReason.PROTECTIVE_RESTRICTION_ACTIVE,
                "authoritative_visibility": AuthoritativeVisibility.UNAVAILABLE,
                "target_content_version": None,
            },
        ),
        (
            valid_publish,
            {
                "action": DesiredPublicationAction.MARK_UNAVAILABLE,
                "reason": DesiredDecisionReason.LISTING_INELIGIBLE,
                "authoritative_visibility": AuthoritativeVisibility.RESTRICTED_HIDDEN,
                "target_content_version": None,
            },
        ),
        (
            valid_publish,
            {
                "action": DesiredPublicationAction.NO_OP,
                "reason": DesiredDecisionReason.AUTHORITATIVE_DECISION_UNAVAILABLE,
                "authoritative_visibility": AuthoritativeVisibility.UNAVAILABLE,
                "target_content_version": None,
            },
        ),
        (
            valid_publish,
            {
                "action": DesiredPublicationAction.NO_OP,
                "reason": DesiredDecisionReason.ALREADY_SYNCHRONIZED_AVAILABLE,
                "authoritative_visibility": AuthoritativeVisibility.UNAVAILABLE,
                "target_content_version": None,
            },
        ),
        (
            valid_publish,
            {
                "action": DesiredPublicationAction.NO_OP,
                "reason": DesiredDecisionReason.INELIGIBLE_NO_REPRESENTATION,
                "authoritative_visibility": AuthoritativeVisibility.AVAILABLE,
                "target_content_version": 1,
            },
        ),
        (
            valid_publish,
            {
                "action": DesiredPublicationAction.INITIAL_PUBLISH,
                "reason": DesiredDecisionReason.APPROVED_CONTENT_UPDATED,
                "authoritative_visibility": AuthoritativeVisibility.AVAILABLE,
                "target_content_version": 1,
            },
        ),
        (
            valid_publish,
            {
                "action": DesiredPublicationAction.REFRESH_AVAILABLE,
                "reason": DesiredDecisionReason.ELIGIBLE_INITIAL_PUBLICATION,
                "authoritative_visibility": AuthoritativeVisibility.AVAILABLE,
                "target_content_version": 1,
            },
        ),
    ]
    for base, updates in invalid_replacements:
        with pytest.raises(PublicationValidationError) as error:
            replace(base, **updates)
        assert "private denial" not in str(error.value)


@pytest.mark.parametrize(
    (
        "authoritative",
        "representation",
        "expected_action",
        "expected_reason",
        "expected_version",
    ),
    [
        # No existing representation
        (
            AuthoritativePublicationDecision.available(LISTING_ID, content_version=1),
            None,
            DesiredPublicationAction.INITIAL_PUBLISH,
            DesiredDecisionReason.ELIGIBLE_INITIAL_PUBLICATION,
            1,
        ),
        (
            AuthoritativePublicationDecision.unavailable(
                LISTING_ID,
                content_version=1,
                approved_content_version=1,
                denial_reason_code="LISTING_INACTIVE",
            ),
            None,
            DesiredPublicationAction.NO_OP,
            DesiredDecisionReason.INELIGIBLE_NO_REPRESENTATION,
            None,
        ),
        (
            AuthoritativePublicationDecision.restricted_hidden(
                LISTING_ID,
                content_version=1,
                approved_content_version=1,
                denial_reason_code="PROTECTIVE_RESTRICTION",
            ),
            None,
            DesiredPublicationAction.NO_OP,
            DesiredDecisionReason.INELIGIBLE_NO_REPRESENTATION,
            None,
        ),
        (
            AuthoritativePublicationDecision.deleted(
                LISTING_ID, denial_reason_code="LISTING_DELETED"
            ),
            None,
            DesiredPublicationAction.NO_OP,
            DesiredDecisionReason.INELIGIBLE_NO_REPRESENTATION,
            None,
        ),
        # Existing AVAILABLE representation
        (
            AuthoritativePublicationDecision.available(LISTING_ID, content_version=2),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.AVAILABLE, 2
            ),
            DesiredPublicationAction.NO_OP,
            DesiredDecisionReason.ALREADY_SYNCHRONIZED_AVAILABLE,
            2,
        ),
        (
            AuthoritativePublicationDecision.available(LISTING_ID, content_version=3),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.AVAILABLE, 2
            ),
            DesiredPublicationAction.REFRESH_AVAILABLE,
            DesiredDecisionReason.APPROVED_CONTENT_UPDATED,
            3,
        ),
        (
            AuthoritativePublicationDecision.unavailable(
                LISTING_ID,
                content_version=2,
                approved_content_version=2,
                denial_reason_code="OWNER_UNPUBLISHED",
            ),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.AVAILABLE, 2
            ),
            DesiredPublicationAction.MARK_UNAVAILABLE,
            DesiredDecisionReason.LISTING_INELIGIBLE,
            None,
        ),
        (
            AuthoritativePublicationDecision.restricted_hidden(
                LISTING_ID,
                content_version=2,
                approved_content_version=2,
                denial_reason_code="PROTECTIVE_RESTRICTION",
            ),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.AVAILABLE, 2
            ),
            DesiredPublicationAction.HIDE_RESTRICTED,
            DesiredDecisionReason.PROTECTIVE_RESTRICTION_ACTIVE,
            None,
        ),
        (
            AuthoritativePublicationDecision.deleted(LISTING_ID),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.AVAILABLE, 2
            ),
            DesiredPublicationAction.MARK_DELETED,
            DesiredDecisionReason.LISTING_DELETED,
            None,
        ),
        # Existing UNAVAILABLE representation
        (
            AuthoritativePublicationDecision.available(LISTING_ID, content_version=2),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.UNAVAILABLE, 2
            ),
            DesiredPublicationAction.REFRESH_AVAILABLE,
            DesiredDecisionReason.ELIGIBILITY_RESTORED,
            2,
        ),
        (
            AuthoritativePublicationDecision.available(LISTING_ID, content_version=3),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.UNAVAILABLE, None
            ),
            DesiredPublicationAction.REFRESH_AVAILABLE,
            DesiredDecisionReason.ELIGIBILITY_RESTORED,
            3,
        ),
        (
            AuthoritativePublicationDecision.unavailable(
                LISTING_ID, content_version=2, denial_reason_code="PENDING_MODERATION"
            ),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.UNAVAILABLE, 2
            ),
            DesiredPublicationAction.NO_OP,
            DesiredDecisionReason.ALREADY_SYNCHRONIZED_UNAVAILABLE,
            None,
        ),
        (
            AuthoritativePublicationDecision.restricted_hidden(
                LISTING_ID,
                content_version=2,
                denial_reason_code="PROTECTIVE_RESTRICTION",
            ),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.UNAVAILABLE, 2
            ),
            DesiredPublicationAction.HIDE_RESTRICTED,
            DesiredDecisionReason.PROTECTIVE_RESTRICTION_ACTIVE,
            None,
        ),
        (
            AuthoritativePublicationDecision.deleted(LISTING_ID),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.UNAVAILABLE, 2
            ),
            DesiredPublicationAction.MARK_DELETED,
            DesiredDecisionReason.LISTING_DELETED,
            None,
        ),
        # Existing RESTRICTED_HIDDEN representation
        (
            AuthoritativePublicationDecision.available(LISTING_ID, content_version=2),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.RESTRICTED_HIDDEN, 2
            ),
            DesiredPublicationAction.REFRESH_AVAILABLE,
            DesiredDecisionReason.RESTRICTION_CLEARED_AND_ELIGIBLE,
            2,
        ),
        (
            AuthoritativePublicationDecision.available(LISTING_ID, content_version=3),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.RESTRICTED_HIDDEN, None
            ),
            DesiredPublicationAction.REFRESH_AVAILABLE,
            DesiredDecisionReason.RESTRICTION_CLEARED_AND_ELIGIBLE,
            3,
        ),
        (
            AuthoritativePublicationDecision.unavailable(
                LISTING_ID,
                content_version=2,
                approved_content_version=1,
                denial_reason_code="REQUIRES_MODERATION",
            ),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.RESTRICTED_HIDDEN, 2
            ),
            DesiredPublicationAction.NO_OP,
            DesiredDecisionReason.ALREADY_HIDDEN_WHILE_INELIGIBLE,
            None,
        ),
        (
            AuthoritativePublicationDecision.restricted_hidden(
                LISTING_ID, content_version=2
            ),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.RESTRICTED_HIDDEN, 2
            ),
            DesiredPublicationAction.NO_OP,
            DesiredDecisionReason.ALREADY_SYNCHRONIZED_RESTRICTED,
            None,
        ),
        (
            AuthoritativePublicationDecision.deleted(LISTING_ID),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.RESTRICTED_HIDDEN, 2
            ),
            DesiredPublicationAction.MARK_DELETED,
            DesiredDecisionReason.LISTING_DELETED,
            None,
        ),
        # Existing DELETED representation
        (
            AuthoritativePublicationDecision.deleted(
                LISTING_ID, denial_reason_code="LISTING_DELETED"
            ),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.DELETED, 2
            ),
            DesiredPublicationAction.NO_OP,
            DesiredDecisionReason.ALREADY_SYNCHRONIZED_DELETED,
            None,
        ),
    ],
)
def test_reconciliation_matrix(
    authoritative: AuthoritativePublicationDecision,
    representation: ExternalRepresentationState | None,
    expected_action: DesiredPublicationAction,
    expected_reason: DesiredDecisionReason,
    expected_version: int | None,
) -> None:
    decision = decide_publication_action(
        authoritative=authoritative, representation=representation
    )
    assert decision.action is expected_action
    assert decision.reason is expected_reason
    assert decision.authoritative_visibility is authoritative.desired_visibility
    assert decision.target_content_version == expected_version
    assert decision.stale_trigger_observed is False
    assert decision.authoritative_denial_reason_code == authoritative.denial_reason_code


@pytest.mark.parametrize(
    "authoritative",
    [
        AuthoritativePublicationDecision.available(LISTING_ID, content_version=3),
        AuthoritativePublicationDecision.unavailable(LISTING_ID, content_version=3),
        AuthoritativePublicationDecision.restricted_hidden(
            LISTING_ID, content_version=3
        ),
    ],
)
def test_deleted_representation_is_irreversible(
    authoritative: AuthoritativePublicationDecision,
) -> None:
    deleted_rep = ExternalRepresentationState(
        LISTING_ID, ExternalRepresentationStatus.DELETED, 2
    )
    with pytest.raises(PublicationStateError):
        decide_publication_action(
            authoritative=authoritative, representation=deleted_rep
        )


@pytest.mark.parametrize(
    "status",
    [
        ExternalRepresentationStatus.AVAILABLE,
        ExternalRepresentationStatus.UNAVAILABLE,
        ExternalRepresentationStatus.RESTRICTED_HIDDEN,
    ],
)
@pytest.mark.parametrize(
    "authoritative",
    [
        AuthoritativePublicationDecision.available(LISTING_ID, content_version=2),
        AuthoritativePublicationDecision.unavailable(LISTING_ID, content_version=2),
        AuthoritativePublicationDecision.restricted_hidden(
            LISTING_ID, content_version=2
        ),
    ],
)
def test_content_version_regression_raises_state_error(
    status: ExternalRepresentationStatus,
    authoritative: AuthoritativePublicationDecision,
) -> None:
    representation = ExternalRepresentationState(LISTING_ID, status, 3)
    with pytest.raises(PublicationStateError):
        decide_publication_action(
            authoritative=authoritative, representation=representation
        )


@pytest.mark.parametrize(
    "representation",
    [
        None,
        ExternalRepresentationState(
            LISTING_ID, ExternalRepresentationStatus.AVAILABLE, 2
        ),
        ExternalRepresentationState(
            LISTING_ID, ExternalRepresentationStatus.UNAVAILABLE, 2
        ),
        ExternalRepresentationState(
            LISTING_ID, ExternalRepresentationStatus.RESTRICTED_HIDDEN, 2
        ),
        ExternalRepresentationState(
            LISTING_ID, ExternalRepresentationStatus.DELETED, 2
        ),
    ],
)
@pytest.mark.parametrize(
    "trigger",
    [
        None,
        PublicationTriggerEvent(
            LISTING_ID, PublicationTriggerKind.LISTING_MODERATION_APPROVED, 2, True
        ),
        PublicationTriggerEvent(
            LISTING_ID, PublicationTriggerKind.LISTING_AVAILABILITY_CHANGED, 2, False
        ),
        PublicationTriggerEvent(
            LISTING_ID, PublicationTriggerKind.LISTING_DELETED, None, False
        ),
    ],
)
def test_unavailable_authoritative_decision_always_defers_fail_closed(
    representation: ExternalRepresentationState | None,
    trigger: PublicationTriggerEvent | None,
) -> None:
    unavailable = AuthoritativeDecisionUnavailable(
        LISTING_ID, "REVALIDATION_UNAVAILABLE"
    )
    decision = decide_publication_action(
        authoritative=unavailable, representation=representation, trigger=trigger
    )
    assert decision == DesiredPublicationDecision(
        action=DesiredPublicationAction.DEFER,
        reason=DesiredDecisionReason.AUTHORITATIVE_DECISION_UNAVAILABLE,
        authoritative_visibility=None,
        target_content_version=None,
        stale_trigger_observed=False,
        authoritative_denial_reason_code=None,
    )


@pytest.mark.parametrize(
    ("authoritative", "trigger", "expected_stale"),
    [
        # Authoritative AVAILABLE (v=2)
        (
            AuthoritativePublicationDecision.available(LISTING_ID, content_version=2),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_MODERATION_APPROVED, 2, True
            ),
            False,
        ),
        (
            AuthoritativePublicationDecision.available(LISTING_ID, content_version=2),
            PublicationTriggerEvent(
                LISTING_ID,
                PublicationTriggerKind.LISTING_AVAILABILITY_CHANGED,
                2,
                True,
            ),
            False,
        ),
        (
            AuthoritativePublicationDecision.available(LISTING_ID, content_version=2),
            PublicationTriggerEvent(
                LISTING_ID,
                PublicationTriggerKind.LISTING_MODERATION_APPROVED,
                2,
                False,
            ),
            True,
        ),
        (
            AuthoritativePublicationDecision.available(LISTING_ID, content_version=2),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_MODERATION_APPROVED, 1, True
            ),
            True,
        ),
        (
            AuthoritativePublicationDecision.available(LISTING_ID, content_version=2),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_DELETED, 2, False
            ),
            True,
        ),
        # Authoritative UNAVAILABLE (v=2, approved_content_version=2)
        (
            AuthoritativePublicationDecision.unavailable(
                LISTING_ID,
                content_version=2,
                approved_content_version=2,
                denial_reason_code="LISTING_INACTIVE",
            ),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_MODERATION_APPROVED, 2, True
            ),
            True,
        ),
        (
            AuthoritativePublicationDecision.unavailable(
                LISTING_ID, content_version=2, approved_content_version=2
            ),
            PublicationTriggerEvent(
                LISTING_ID,
                PublicationTriggerKind.LISTING_AVAILABILITY_CHANGED,
                2,
                False,
            ),
            False,
        ),
        # Live ineligible listing + LISTING_DELETED trigger with matching version & False eligibility => STALE (PUB02-P02)
        (
            AuthoritativePublicationDecision.unavailable(
                LISTING_ID, content_version=2, approved_content_version=2
            ),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_DELETED, 2, False
            ),
            True,
        ),
        (
            AuthoritativePublicationDecision.unavailable(LISTING_ID, content_version=2),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_DELETED, None, False
            ),
            True,
        ),
        # Authoritative RESTRICTED_HIDDEN (v=2)
        # Legitimate restricted approval carrying event_is_public_eligible=False => NOT stale (PUB02-P02)
        (
            AuthoritativePublicationDecision.restricted_hidden(
                LISTING_ID, content_version=2, approved_content_version=2
            ),
            PublicationTriggerEvent(
                LISTING_ID,
                PublicationTriggerKind.LISTING_MODERATION_APPROVED,
                2,
                False,
            ),
            False,
        ),
        (
            AuthoritativePublicationDecision.restricted_hidden(
                LISTING_ID, content_version=2, approved_content_version=2
            ),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_MODERATION_APPROVED, 2, True
            ),
            True,
        ),
        (
            AuthoritativePublicationDecision.restricted_hidden(
                LISTING_ID, content_version=2, approved_content_version=2
            ),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_DELETED, 2, False
            ),
            True,
        ),
        # Authoritative DELETED
        (
            AuthoritativePublicationDecision.deleted(LISTING_ID),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_DELETED, None, False
            ),
            False,
        ),
        (
            AuthoritativePublicationDecision.deleted(LISTING_ID),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_DELETED, 2, False
            ),
            False,
        ),
        (
            AuthoritativePublicationDecision.deleted(LISTING_ID),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_MODERATION_APPROVED, 2, True
            ),
            True,
        ),
        (
            AuthoritativePublicationDecision.deleted(LISTING_ID),
            PublicationTriggerEvent(
                LISTING_ID,
                PublicationTriggerKind.LISTING_AVAILABILITY_CHANGED,
                2,
                False,
            ),
            True,
        ),
    ],
)
def test_advisory_triggers_report_staleness_without_altering_action(
    authoritative: AuthoritativePublicationDecision,
    trigger: PublicationTriggerEvent,
    expected_stale: bool,
) -> None:
    baseline = decide_publication_action(authoritative=authoritative)
    with_trigger = decide_publication_action(
        authoritative=authoritative, trigger=trigger
    )
    assert with_trigger.action is baseline.action
    assert with_trigger.reason is baseline.reason
    assert with_trigger.target_content_version == baseline.target_content_version
    assert with_trigger.stale_trigger_observed is expected_stale


def test_stale_eligible_trigger_cannot_override_authoritative_denial() -> None:
    stale_eligible_trigger = PublicationTriggerEvent(
        LISTING_ID, PublicationTriggerKind.LISTING_MODERATION_APPROVED, 2, True
    )
    denied = AuthoritativePublicationDecision.unavailable(
        LISTING_ID,
        content_version=2,
        approved_content_version=2,
        denial_reason_code="LISTING_INACTIVE",
    )
    no_rep_decision = decide_publication_action(
        authoritative=denied, representation=None, trigger=stale_eligible_trigger
    )
    assert no_rep_decision.action is DesiredPublicationAction.NO_OP
    assert no_rep_decision.reason is DesiredDecisionReason.INELIGIBLE_NO_REPRESENTATION
    assert no_rep_decision.stale_trigger_observed is True

    existing_unavailable = ExternalRepresentationState(
        LISTING_ID, ExternalRepresentationStatus.UNAVAILABLE, 2
    )
    existing_decision = decide_publication_action(
        authoritative=denied,
        representation=existing_unavailable,
        trigger=stale_eligible_trigger,
    )
    assert existing_decision.action is DesiredPublicationAction.NO_OP
    assert (
        existing_decision.reason
        is DesiredDecisionReason.ALREADY_SYNCHRONIZED_UNAVAILABLE
    )
    assert existing_decision.stale_trigger_observed is True


@pytest.mark.parametrize(
    (
        "authoritative",
        "representation",
        "trigger",
        "expected_action",
        "expected_reason",
    ),
    [
        # Stale eligible approval & availability-change against authoritative RESTRICTED_HIDDEN
        (
            AuthoritativePublicationDecision.restricted_hidden(
                LISTING_ID,
                content_version=2,
                approved_content_version=2,
                denial_reason_code="PROTECTIVE_RESTRICTION",
            ),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.RESTRICTED_HIDDEN, 2
            ),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_MODERATION_APPROVED, 2, True
            ),
            DesiredPublicationAction.NO_OP,
            DesiredDecisionReason.ALREADY_SYNCHRONIZED_RESTRICTED,
        ),
        (
            AuthoritativePublicationDecision.restricted_hidden(
                LISTING_ID,
                content_version=2,
                approved_content_version=2,
                denial_reason_code="PROTECTIVE_RESTRICTION",
            ),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.RESTRICTED_HIDDEN, 2
            ),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_AVAILABILITY_CHANGED, 2, True
            ),
            DesiredPublicationAction.NO_OP,
            DesiredDecisionReason.ALREADY_SYNCHRONIZED_RESTRICTED,
        ),
        (
            AuthoritativePublicationDecision.restricted_hidden(
                LISTING_ID,
                content_version=2,
                approved_content_version=2,
                denial_reason_code="PROTECTIVE_RESTRICTION",
            ),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.UNAVAILABLE, 2
            ),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_MODERATION_APPROVED, 2, True
            ),
            DesiredPublicationAction.HIDE_RESTRICTED,
            DesiredDecisionReason.PROTECTIVE_RESTRICTION_ACTIVE,
        ),
        (
            AuthoritativePublicationDecision.restricted_hidden(
                LISTING_ID,
                content_version=2,
                approved_content_version=2,
                denial_reason_code="PROTECTIVE_RESTRICTION",
            ),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.AVAILABLE, 2
            ),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_AVAILABILITY_CHANGED, 2, True
            ),
            DesiredPublicationAction.HIDE_RESTRICTED,
            DesiredDecisionReason.PROTECTIVE_RESTRICTION_ACTIVE,
        ),
        # Stale eligible approval & availability-change against authoritative DELETED
        (
            AuthoritativePublicationDecision.deleted(
                LISTING_ID, denial_reason_code="LISTING_DELETED"
            ),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.DELETED, 2
            ),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_MODERATION_APPROVED, 2, True
            ),
            DesiredPublicationAction.NO_OP,
            DesiredDecisionReason.ALREADY_SYNCHRONIZED_DELETED,
        ),
        (
            AuthoritativePublicationDecision.deleted(
                LISTING_ID, denial_reason_code="LISTING_DELETED"
            ),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.DELETED, 2
            ),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_AVAILABILITY_CHANGED, 2, True
            ),
            DesiredPublicationAction.NO_OP,
            DesiredDecisionReason.ALREADY_SYNCHRONIZED_DELETED,
        ),
        (
            AuthoritativePublicationDecision.deleted(
                LISTING_ID, denial_reason_code="LISTING_DELETED"
            ),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.RESTRICTED_HIDDEN, 2
            ),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_MODERATION_APPROVED, 2, True
            ),
            DesiredPublicationAction.MARK_DELETED,
            DesiredDecisionReason.LISTING_DELETED,
        ),
        (
            AuthoritativePublicationDecision.deleted(
                LISTING_ID, denial_reason_code="LISTING_DELETED"
            ),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.UNAVAILABLE, 2
            ),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_AVAILABILITY_CHANGED, 2, True
            ),
            DesiredPublicationAction.MARK_DELETED,
            DesiredDecisionReason.LISTING_DELETED,
        ),
        (
            AuthoritativePublicationDecision.deleted(
                LISTING_ID, denial_reason_code="LISTING_DELETED"
            ),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.AVAILABLE, 2
            ),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_MODERATION_APPROVED, 2, True
            ),
            DesiredPublicationAction.MARK_DELETED,
            DesiredDecisionReason.LISTING_DELETED,
        ),
        # Older eligible availability-change against current authoritative UNAVAILABLE
        (
            AuthoritativePublicationDecision.unavailable(
                LISTING_ID,
                content_version=2,
                approved_content_version=2,
                denial_reason_code="LISTING_INACTIVE",
            ),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.UNAVAILABLE, 2
            ),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_AVAILABILITY_CHANGED, 1, True
            ),
            DesiredPublicationAction.NO_OP,
            DesiredDecisionReason.ALREADY_SYNCHRONIZED_UNAVAILABLE,
        ),
        (
            AuthoritativePublicationDecision.unavailable(
                LISTING_ID,
                content_version=2,
                approved_content_version=1,
                denial_reason_code="PENDING_MODERATION",
            ),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.RESTRICTED_HIDDEN, 2
            ),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_AVAILABILITY_CHANGED, 1, True
            ),
            DesiredPublicationAction.NO_OP,
            DesiredDecisionReason.ALREADY_HIDDEN_WHILE_INELIGIBLE,
        ),
        (
            AuthoritativePublicationDecision.unavailable(
                LISTING_ID,
                content_version=2,
                approved_content_version=2,
                denial_reason_code="OWNER_UNPUBLISHED",
            ),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.AVAILABLE, 2
            ),
            PublicationTriggerEvent(
                LISTING_ID, PublicationTriggerKind.LISTING_AVAILABILITY_CHANGED, 1, True
            ),
            DesiredPublicationAction.MARK_UNAVAILABLE,
            DesiredDecisionReason.LISTING_INELIGIBLE,
        ),
    ],
)
def test_stale_eligible_triggers_cannot_restore_existing_representation(
    authoritative: AuthoritativePublicationDecision,
    representation: ExternalRepresentationState,
    trigger: PublicationTriggerEvent,
    expected_action: DesiredPublicationAction,
    expected_reason: DesiredDecisionReason,
) -> None:
    decision = decide_publication_action(
        authoritative=authoritative, representation=representation, trigger=trigger
    )
    assert decision.action is expected_action
    assert decision.reason is expected_reason
    assert decision.authoritative_visibility is authoritative.desired_visibility
    assert decision.target_content_version is None
    assert decision.stale_trigger_observed is True
    assert decision.authoritative_denial_reason_code == authoritative.denial_reason_code


def test_restricted_approval_after_restriction_lift_does_not_block_restoration() -> (
    None
):
    restricted_approval = PublicationTriggerEvent(
        LISTING_ID, PublicationTriggerKind.LISTING_MODERATION_APPROVED, 2, False
    )
    authoritative = AuthoritativePublicationDecision.available(
        LISTING_ID, content_version=2
    )
    representation = ExternalRepresentationState(
        LISTING_ID, ExternalRepresentationStatus.RESTRICTED_HIDDEN, 2
    )
    decision = decide_publication_action(
        authoritative=authoritative,
        representation=representation,
        trigger=restricted_approval,
    )
    assert decision.action is DesiredPublicationAction.REFRESH_AVAILABLE
    assert decision.reason is DesiredDecisionReason.RESTRICTION_CLEARED_AND_ELIGIBLE
    assert decision.target_content_version == 2
    assert decision.stale_trigger_observed is True


def test_cross_listing_id_and_type_tampering_fail_closed() -> None:
    authoritative = AuthoritativePublicationDecision.available(
        LISTING_ID, content_version=2
    )
    unavailable = AuthoritativeDecisionUnavailable(
        LISTING_ID, "REVALIDATION_UNAVAILABLE"
    )
    other_rep = ExternalRepresentationState(
        OTHER_LISTING_ID, ExternalRepresentationStatus.AVAILABLE, 2
    )
    other_trigger = PublicationTriggerEvent(
        OTHER_LISTING_ID, PublicationTriggerKind.LISTING_MODERATION_APPROVED, 2, True
    )

    for kwargs in (
        {"authoritative": authoritative, "representation": other_rep},
        {"authoritative": unavailable, "representation": other_rep},
        {"authoritative": authoritative, "trigger": other_trigger},
        {"authoritative": unavailable, "trigger": other_trigger},
        {"authoritative": "invalid"},
        {
            "authoritative": _DecisionSubclass(
                LISTING_ID, AuthoritativeVisibility.AVAILABLE, True, False, 2, 2
            )
        },
        {"authoritative": _UnavailableSubclass(LISTING_ID, "REVALIDATION_UNAVAILABLE")},
        {
            "authoritative": authoritative,
            "representation": _RepresentationSubclass(
                LISTING_ID, ExternalRepresentationStatus.AVAILABLE, 2
            ),
        },
        {
            "authoritative": authoritative,
            "trigger": _TriggerSubclass(
                LISTING_ID,
                PublicationTriggerKind.LISTING_MODERATION_APPROVED,
                2,
                True,
            ),
        },
    ):
        with pytest.raises(PublicationValidationError):
            decide_publication_action(**cast(dict[str, object], kwargs))  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize(
    ("authoritative", "representation"),
    [
        (_SpoofedAuthoritativeDecision(), None),
        (
            _SpoofedAuthoritativeDecision(),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.RESTRICTED_HIDDEN, 2
            ),
        ),
        (_SpoofedAuthoritativeUnavailable(), None),
        (
            _SpoofedAuthoritativeUnavailable(),
            ExternalRepresentationState(
                LISTING_ID, ExternalRepresentationStatus.AVAILABLE, 2
            ),
        ),
    ],
)
def test_metaclass_equality_spoofed_authoritative_fails_closed(
    authoritative: object,
    representation: ExternalRepresentationState | None,
) -> None:
    with pytest.raises(PublicationValidationError):
        decide_publication_action(
            authoritative=cast(AuthoritativePublicationDecision, authoritative),
            representation=representation,
        )


def test_publication_domain_import_is_isolated() -> None:
    probe = dedent(
        """
        import sys

        import notification.publication
        import notification.publication.domain
        import notification.publication.domain.values
        import notification.publication.domain.desired_state

        imported = {name.partition(".")[0] for name in sys.modules}
        unexpected = imported - sys.stdlib_module_names - {"notification", "__main__"}
        assert not unexpected, unexpected
        """
    )
    subprocess.run([sys.executable, "-I", "-B", "-c", probe], check=True)
