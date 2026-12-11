"""Versioned legal records and direct-contact disclosure consent."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from typing import Literal

import marketplace.identity.domain.values as values
from marketplace.identity.domain.values import IdentityValidationError


def normalize_policy_version(version: str) -> str:
    if not isinstance(version, str):
        raise IdentityValidationError("Policy version must be a string")
    version = version.strip()
    if not version:
        raise IdentityValidationError("Policy version must not be blank")
    return version


def normalize_utc_timestamp(timestamp: datetime) -> datetime:
    if not isinstance(timestamp, datetime) or timestamp.utcoffset() != timedelta(0):
        raise IdentityValidationError("Record timestamp must be UTC-aware")
    return timestamp.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class TermsOfServiceAcceptance:
    version: str
    accepted_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "version", normalize_policy_version(self.version))
        accepted_at = normalize_utc_timestamp(self.accepted_at)
        object.__setattr__(self, "accepted_at", accepted_at)


@dataclass(frozen=True, slots=True)
class PrivacyNoticeAcknowledgment:
    version: str
    acknowledged_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "version", normalize_policy_version(self.version))
        acknowledged_at = normalize_utc_timestamp(self.acknowledged_at)
        object.__setattr__(self, "acknowledged_at", acknowledged_at)


@dataclass(frozen=True, slots=True)
class RequiredLegalVersions:
    terms_version: str
    privacy_notice_version: str

    def __post_init__(self) -> None:
        terms_version = normalize_policy_version(self.terms_version)
        object.__setattr__(self, "terms_version", terms_version)
        privacy_notice_version = normalize_policy_version(self.privacy_notice_version)
        object.__setattr__(self, "privacy_notice_version", privacy_notice_version)

    def matches(
        self,
        terms_acceptance: TermsOfServiceAcceptance | None,
        privacy_notice_acknowledgment: PrivacyNoticeAcknowledgment | None,
    ) -> bool:
        return (
            isinstance(terms_acceptance, TermsOfServiceAcceptance)
            and terms_acceptance.version == self.terms_version
            and isinstance(privacy_notice_acknowledgment, PrivacyNoticeAcknowledgment)
            and privacy_notice_acknowledgment.version == self.privacy_notice_version
        )


class DirectContactDisclosureAction(Enum):
    GRANTED = auto()
    WITHDRAWN = auto()


@dataclass(frozen=True, slots=True)
class DirectContactDisclosureRecord:
    action: DirectContactDisclosureAction
    version: str
    recorded_at: datetime
    purpose: Literal["DIRECT_CONTACT_DISCLOSURE"] = field(
        default="DIRECT_CONTACT_DISCLOSURE", init=False
    )

    def __post_init__(self) -> None:
        if not isinstance(self.action, DirectContactDisclosureAction):
            raise IdentityValidationError("Invalid direct contact disclosure action")
        object.__setattr__(self, "version", normalize_policy_version(self.version))
        recorded_at = normalize_utc_timestamp(self.recorded_at)
        object.__setattr__(self, "recorded_at", recorded_at)


def apply_legal_record_update[Record](
    current: Record | None,
    history: tuple[Record, ...],
    version: str | None | values.Unset,
    create_record: Callable[[str], Record],
) -> tuple[Record | None, tuple[Record, ...]]:
    if version is values.UNSET:
        return current, history
    updated = None if version is None else create_record(version)
    if current is not None and current != updated:
        history += (current,)
    return updated, history


def stamp_registration_legal_records(
    accepted_terms_version: str | None,
    acknowledged_privacy_notice_version: str | None,
    recorded_at: datetime,
) -> tuple[TermsOfServiceAcceptance | None, PrivacyNoticeAcknowledgment | None]:
    return (
        TermsOfServiceAcceptance(accepted_terms_version, recorded_at)
        if accepted_terms_version is not None
        else None,
        PrivacyNoticeAcknowledgment(acknowledged_privacy_notice_version, recorded_at)
        if acknowledged_privacy_notice_version is not None
        else None,
    )


def validate_record_types(
    terms: TermsOfServiceAcceptance | None,
    privacy: PrivacyNoticeAcknowledgment | None,
    past_terms: tuple[TermsOfServiceAcceptance, ...],
    past_privacy: tuple[PrivacyNoticeAcknowledgment, ...],
    disclosure_history: tuple[DirectContactDisclosureRecord, ...],
) -> None:
    if not isinstance(terms, TermsOfServiceAcceptance | None):
        raise IdentityValidationError("Invalid Terms of Service acceptance record")
    if not isinstance(privacy, PrivacyNoticeAcknowledgment | None):
        raise IdentityValidationError("Invalid Privacy Notice acknowledgment record")
    values.require_record_tuple(
        past_terms,
        TermsOfServiceAcceptance,
        "Terms acceptance history",
    )
    values.require_record_tuple(
        past_privacy,
        PrivacyNoticeAcknowledgment,
        "Privacy Notice acknowledgment history",
    )
    values.require_record_tuple(
        disclosure_history,
        DirectContactDisclosureRecord,
        "direct contact disclosure history",
    )
