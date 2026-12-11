"""The registered user aggregate and its access policies."""

from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum, auto

import marketplace.identity.domain.legal as legal
import marketplace.identity.domain.values as values
from marketplace.identity.domain.values import UNSET, TrustedTelegramIdentity, Unset


@dataclass(frozen=True, slots=True, kw_only=True)
class RegisteredUser:
    """A completed registration with effective legal records, if any.

    Use register_user for new accounts. An absent effective record can reflect
    withdrawal while the historical record remains intact.
    """

    user_id: values.UserId
    telegram_identity: TrustedTelegramIdentity
    display_name: str
    terms_acceptance: legal.TermsOfServiceAcceptance | None
    privacy_notice_acknowledgment: legal.PrivacyNoticeAcknowledgment | None
    phone: str | None = field(default=None, repr=False)
    email: str | None = field(default=None, repr=False)
    past_terms_acceptances: tuple[legal.TermsOfServiceAcceptance, ...] = ()
    past_privacy_notice_acknowledgments: tuple[
        legal.PrivacyNoticeAcknowledgment, ...
    ] = ()
    direct_contact_disclosure_history: tuple[
        legal.DirectContactDisclosureRecord, ...
    ] = ()

    def __post_init__(self) -> None:
        values.require_user_identity(self.user_id, self.telegram_identity)
        legal.validate_record_types(
            self.terms_acceptance,
            self.privacy_notice_acknowledgment,
            self.past_terms_acceptances,
            self.past_privacy_notice_acknowledgments,
            self.direct_contact_disclosure_history,
        )
        display_name = values.normalize_display_name(self.display_name)
        object.__setattr__(self, "display_name", display_name)
        object.__setattr__(self, "phone", values.normalize_phone(self.phone))
        object.__setattr__(self, "email", values.normalize_email(self.email))

    def sync_telegram_username(self, actor: TrustedTelegramIdentity) -> RegisteredUser:
        actor.assert_actor_id(self.telegram_identity.telegram_user_id.value)
        return replace(self, telegram_identity=actor)

    def update_profile(
        self,
        *,
        actor: TrustedTelegramIdentity,
        display_name: str | Unset = UNSET,
        phone: str | None | Unset = UNSET,
        email: str | None | Unset = UNSET,
    ) -> RegisteredUser:
        """Return a validated profile with only the supplied fields changed."""
        actor.assert_actor_id(self.telegram_identity.telegram_user_id.value)
        return replace(
            self,
            display_name=self.display_name if display_name is UNSET else display_name,
            phone=self.phone if phone is UNSET else phone,
            email=self.email if email is UNSET else email,
        )

    def update_legal_records(
        self,
        *,
        actor: TrustedTelegramIdentity,
        recorded_at: datetime,
        accepted_terms_version: str | None | Unset = UNSET,
        acknowledged_privacy_notice_version: str | None | Unset = UNSET,
    ) -> RegisteredUser:
        """Renew or clear effective legal records, archiving replaced records."""
        actor.assert_actor_id(self.telegram_identity.telegram_user_id.value)
        recorded_at = legal.normalize_utc_timestamp(recorded_at)
        terms, past_terms = legal.apply_legal_record_update(
            self.terms_acceptance,
            self.past_terms_acceptances,
            accepted_terms_version,
            lambda version: legal.TermsOfServiceAcceptance(version, recorded_at),
        )
        privacy, past_privacy = legal.apply_legal_record_update(
            self.privacy_notice_acknowledgment,
            self.past_privacy_notice_acknowledgments,
            acknowledged_privacy_notice_version,
            lambda version: legal.PrivacyNoticeAcknowledgment(version, recorded_at),
        )
        return replace(
            self,
            terms_acceptance=terms,
            privacy_notice_acknowledgment=privacy,
            past_terms_acceptances=past_terms,
            past_privacy_notice_acknowledgments=past_privacy,
        )

    def record_direct_contact_disclosure(
        self,
        *,
        actor: TrustedTelegramIdentity,
        action: legal.DirectContactDisclosureAction,
        version: str,
        recorded_at: datetime,
    ) -> RegisteredUser:
        actor.assert_actor_id(self.telegram_identity.telegram_user_id.value)
        record = legal.DirectContactDisclosureRecord(action, version, recorded_at)
        return replace(
            self,
            direct_contact_disclosure_history=self.direct_contact_disclosure_history
            + (record,),
        )

    def has_current_direct_contact_disclosure(
        self, required_disclosure_consent_version: str
    ) -> bool:
        version = legal.normalize_policy_version(required_disclosure_consent_version)
        if not self.direct_contact_disclosure_history:
            return False
        latest = self.direct_contact_disclosure_history[-1]
        return (
            latest.action is legal.DirectContactDisclosureAction.GRANTED
            and latest.version == version
        )


class RegistrationState(Enum):
    UNREGISTERED = auto()
    REGISTERED_REQUIRES_LEGAL_RECORDS = auto()
    REGISTERED_CURRENT = auto()


def registration_state(
    actor: TrustedTelegramIdentity,
    user: RegisteredUser | None,
    required_versions: legal.RequiredLegalVersions,
) -> RegistrationState:
    if user is None:
        return RegistrationState.UNREGISTERED
    actor.assert_actor_id(user.telegram_identity.telegram_user_id.value)
    if required_versions.matches(
        user.terms_acceptance, user.privacy_notice_acknowledgment
    ):
        return RegistrationState.REGISTERED_CURRENT
    return RegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS


def protected_read_allowed(
    actor: TrustedTelegramIdentity,
    user: RegisteredUser | None,
    required_versions: legal.RequiredLegalVersions,
    *,
    operation_authorized: bool,
) -> bool:
    state = registration_state(actor, user, required_versions)
    return (
        state is RegistrationState.REGISTERED_CURRENT and operation_authorized is True
    )


def register_user(
    *,
    actor: TrustedTelegramIdentity,
    existing_user: RegisteredUser | None,
    user_id: values.UserId,
    display_name: str,
    terms_acceptance: legal.TermsOfServiceAcceptance | None,
    privacy_notice_acknowledgment: legal.PrivacyNoticeAcknowledgment | None,
    required_versions: legal.RequiredLegalVersions,
    claimed_telegram_user_id: int | None = None,
) -> RegisteredUser:
    """Register against the authoritative lookup by the trusted Telegram user ID."""
    if claimed_telegram_user_id is not None:
        actor.assert_actor_id(claimed_telegram_user_id)
    if existing_user is not None:
        values.reject_duplicate_registration(actor, existing_user.telegram_identity)
    if not required_versions.matches(terms_acceptance, privacy_notice_acknowledgment):
        raise values.RequiredLegalRecordsError(
            "Current Terms acceptance and Privacy Notice acknowledgment are required"
        )
    return RegisteredUser(
        user_id=user_id,
        telegram_identity=actor,
        display_name=display_name,
        terms_acceptance=terms_acceptance,
        privacy_notice_acknowledgment=privacy_notice_acknowledgment,
    )
