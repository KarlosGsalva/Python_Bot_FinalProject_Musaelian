"""Service-local publication domain types and fail-closed validation."""

import re
from dataclasses import dataclass
from enum import StrEnum, auto
from uuid import UUID, SafeUUID

_MACHINE_CODE_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,64}")


class PublicationValidationError(ValueError):
    """Invalid publication domain input or contradictory authoritative data."""


class PublicationStateError(RuntimeError):
    """Illegal publication reconciliation state transition."""


def require(condition: bool, message: str = "Invalid publication data") -> None:
    if not condition:
        raise PublicationValidationError(message)


def require_type(value: object, expected: type) -> None:
    require(type(value) is expected)


def require_positive_int(value: object) -> None:
    require(type(value) is int and value > 0, "Expected a positive integer")


def require_machine_code(value: object) -> None:
    """Validate machine-code syntax; callers must supply controlled codes only."""
    if type(value) is not str or _MACHINE_CODE_PATTERN.fullmatch(value) is None:
        raise PublicationValidationError("Invalid machine code")


@dataclass(frozen=True, slots=True)
class PublicationListingId:
    """Validated canonical listing identifier for publication reconciliation."""

    value: UUID

    def __post_init__(self) -> None:
        require_type(self.value, UUID)
        number = getattr(self.value, "int", None)
        require(type(number) is int and 0 <= number < 2**128, "Invalid UUID integer")
        require_type(getattr(self.value, "is_safe", None), SafeUUID)


class AuthoritativeVisibility(StrEnum):
    """Marketplace's authoritative desired visibility for external publication."""

    AVAILABLE = auto()
    UNAVAILABLE = auto()
    RESTRICTED_HIDDEN = auto()
    DELETED = auto()


@dataclass(frozen=True, slots=True)
class AuthoritativePublicationDecision:
    """Validated representation of Marketplace's authoritative eligibility decision."""

    listing_id: PublicationListingId
    desired_visibility: AuthoritativeVisibility
    is_public_eligible: bool
    is_restricted: bool
    content_version: int | None
    approved_content_version: int | None = None
    denial_reason_code: str | None = None

    def __post_init__(self) -> None:
        require_type(self.listing_id, PublicationListingId)
        require_type(self.desired_visibility, AuthoritativeVisibility)
        require_type(self.is_public_eligible, bool)
        require_type(self.is_restricted, bool)
        if self.content_version is not None:
            require_positive_int(self.content_version)
        if self.approved_content_version is not None:
            require_positive_int(self.approved_content_version)
        if self.denial_reason_code is not None:
            require_machine_code(self.denial_reason_code)
        self._validate_visibility_consistency()

    def _validate_visibility_consistency(self) -> None:
        visibility = self.desired_visibility
        if visibility is AuthoritativeVisibility.DELETED:
            require(
                not self.is_public_eligible
                and not self.is_restricted
                and self.content_version is None
                and self.approved_content_version is None,
                "Deleted decision cannot carry eligibility, restriction or versions",
            )
            return
        version = self.content_version
        if version is None:
            raise PublicationValidationError("Live decision requires content_version")
        if visibility is AuthoritativeVisibility.AVAILABLE:
            require(
                self.is_public_eligible
                and not self.is_restricted
                and self.approved_content_version == version
                and self.denial_reason_code is None,
                "Available decision must be eligible, unrestricted and approved",
            )
            return
        expected_restricted = visibility is AuthoritativeVisibility.RESTRICTED_HIDDEN
        approved = self.approved_content_version
        require(
            not self.is_public_eligible
            and self.is_restricted is expected_restricted
            and (approved is None or approved <= version),
            "Ineligible decision contradicts visibility or content version invariants",
        )

    @classmethod
    def available(
        cls, listing_id: PublicationListingId, *, content_version: int
    ) -> AuthoritativePublicationDecision:
        vis = AuthoritativeVisibility.AVAILABLE
        return cls(listing_id, vis, True, False, content_version, content_version)

    @classmethod
    def unavailable(
        cls,
        listing_id: PublicationListingId,
        *,
        content_version: int,
        approved_content_version: int | None = None,
        denial_reason_code: str | None = None,
    ) -> AuthoritativePublicationDecision:
        return cls(
            listing_id,
            AuthoritativeVisibility.UNAVAILABLE,
            False,
            False,
            content_version,
            approved_content_version,
            denial_reason_code,
        )

    @classmethod
    def restricted_hidden(
        cls,
        listing_id: PublicationListingId,
        *,
        content_version: int,
        approved_content_version: int | None = None,
        denial_reason_code: str | None = None,
    ) -> AuthoritativePublicationDecision:
        return cls(
            listing_id,
            AuthoritativeVisibility.RESTRICTED_HIDDEN,
            False,
            True,
            content_version,
            approved_content_version,
            denial_reason_code,
        )

    @classmethod
    def deleted(
        cls, listing_id: PublicationListingId, *, denial_reason_code: str | None = None
    ) -> AuthoritativePublicationDecision:
        vis = AuthoritativeVisibility.DELETED
        return cls(listing_id, vis, False, False, None, None, denial_reason_code)


@dataclass(frozen=True, slots=True)
class AuthoritativeDecisionUnavailable:
    """Unavailable, failed or inconclusive Marketplace revalidation outcome."""

    listing_id: PublicationListingId
    reason_code: str

    def __post_init__(self) -> None:
        require_type(self.listing_id, PublicationListingId)
        require_machine_code(self.reason_code)


type AuthoritativePublicationRevalidation = (
    AuthoritativePublicationDecision | AuthoritativeDecisionUnavailable
)


class ExternalRepresentationStatus(StrEnum):
    """Current externally synchronized representation status for a listing."""

    AVAILABLE = auto()
    UNAVAILABLE = auto()
    RESTRICTED_HIDDEN = auto()
    DELETED = auto()


@dataclass(frozen=True, slots=True)
class ExternalRepresentationState:
    """Current external publication representation state without transport IDs."""

    listing_id: PublicationListingId
    status: ExternalRepresentationStatus
    synchronized_content_version: int | None = None

    def __post_init__(self) -> None:
        require_type(self.listing_id, PublicationListingId)
        require_type(self.status, ExternalRepresentationStatus)
        if self.synchronized_content_version is not None:
            require_positive_int(self.synchronized_content_version)
        if self.status is ExternalRepresentationStatus.AVAILABLE:
            require(
                self.synchronized_content_version is not None,
                "Available representation requires synchronized_content_version",
            )


class PublicationTriggerKind(StrEnum):
    """Advisory trigger categories prompting publication reconciliation."""

    LISTING_MODERATION_APPROVED = auto()
    LISTING_AVAILABILITY_CHANGED = auto()
    LISTING_DELETED = auto()


@dataclass(frozen=True, slots=True)
class PublicationTriggerEvent:
    """Strictly advisory trigger metadata used only for staleness diagnostics."""

    listing_id: PublicationListingId
    kind: PublicationTriggerKind
    event_content_version: int | None
    event_is_public_eligible: bool

    def __post_init__(self) -> None:
        require_type(self.listing_id, PublicationListingId)
        require_type(self.kind, PublicationTriggerKind)
        require_type(self.event_is_public_eligible, bool)
        if self.event_content_version is not None:
            require_positive_int(self.event_content_version)
        if self.kind is PublicationTriggerKind.LISTING_DELETED:
            require(
                not self.event_is_public_eligible,
                "Deleted trigger cannot claim public eligibility",
            )
        else:
            require(
                self.event_content_version is not None,
                "Live trigger requires event_content_version",
            )
