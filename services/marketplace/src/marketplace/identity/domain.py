"""Trusted Telegram identity, registration, and private profile rules."""

import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from unicodedata import category
from uuid import UUID


class IdentityValidationError(ValueError):
    """An identity, profile, or legal record value is invalid."""


class ActorMismatchError(ValueError):
    """The asserted Telegram user ID does not match the trusted actor."""


class DuplicateRegistrationError(ValueError):
    """The Telegram identity already has a registered user."""


class RequiredLegalRecordsError(ValueError):
    """Registration requires both current legal records."""


class Unset(Enum):
    """Distinguish omitted profile fields from explicit values."""

    VALUE = auto()


UNSET = Unset.VALUE


@dataclass(frozen=True, slots=True)
class TelegramUserId:
    value: int

    def __post_init__(self) -> None:
        if type(self.value) is not int or self.value <= 0:
            raise IdentityValidationError("Telegram user ID must be a positive integer")


@dataclass(frozen=True, slots=True)
class UserId:
    value: UUID

    def __post_init__(self) -> None:
        if not isinstance(self.value, UUID):
            raise IdentityValidationError("User ID must be a UUID")


@dataclass(frozen=True, slots=True)
class TrustedTelegramIdentity:
    """Construct from Telegram context authenticated at the service boundary."""

    telegram_user_id: TelegramUserId
    telegram_username: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.telegram_user_id, TelegramUserId):
            raise IdentityValidationError("A validated Telegram user ID is required")
        username = self.telegram_username
        if username is None:
            return
        if not isinstance(username, str):
            raise IdentityValidationError("Telegram username must be a string")
        username = username.strip()
        if username:
            username = username.removeprefix("@")
            if re.fullmatch(r"[A-Za-z0-9_]+", username) is None:
                raise IdentityValidationError("Invalid Telegram username format")
        object.__setattr__(self, "telegram_username", username or None)

    def assert_actor_id(self, claimed_id: int) -> None:
        if type(claimed_id) is not int or claimed_id != self.telegram_user_id.value:
            raise ActorMismatchError("Claimed Telegram user ID does not match actor")


def _legal_version(version: str) -> str:
    if not isinstance(version, str):
        raise IdentityValidationError("Legal document version must be a string")
    version = version.strip()
    if not version:
        raise IdentityValidationError("Legal document version must not be blank")
    return version


def _utc_timestamp(timestamp: datetime) -> datetime:
    if not isinstance(timestamp, datetime) or timestamp.utcoffset() != timedelta(0):
        raise IdentityValidationError("Legal record timestamp must be UTC-aware")
    return timestamp.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class TermsOfServiceAcceptance:
    version: str
    accepted_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "version", _legal_version(self.version))
        object.__setattr__(self, "accepted_at", _utc_timestamp(self.accepted_at))


@dataclass(frozen=True, slots=True)
class PrivacyNoticeAcknowledgment:
    version: str
    acknowledged_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "version", _legal_version(self.version))
        object.__setattr__(
            self, "acknowledged_at", _utc_timestamp(self.acknowledged_at)
        )


@dataclass(frozen=True, slots=True)
class RequiredLegalVersions:
    terms_version: str
    privacy_notice_version: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "terms_version", _legal_version(self.terms_version))
        object.__setattr__(
            self, "privacy_notice_version", _legal_version(self.privacy_notice_version)
        )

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


def _has_control_characters(value: str) -> bool:
    return any(category(character) in {"Cc", "Zl", "Zp"} for character in value)


def _normalize_display_name(display_name: str) -> str:
    if not isinstance(display_name, str):
        raise IdentityValidationError("Display name must be a string")
    if _has_control_characters(display_name):
        raise IdentityValidationError("Display name has a control or line break")
    display_name = display_name.strip()
    if not 1 <= len(display_name) <= 100:
        raise IdentityValidationError("Display name must contain 1 to 100 characters")
    return display_name


def _normalize_phone(phone: str | None) -> str | None:
    if phone is None:
        return None
    if not isinstance(phone, str):
        raise IdentityValidationError("Phone must be a string")
    normalized = re.sub(r"[ ()-]", "", phone)
    if re.fullmatch(r"\+[1-9][0-9]{6,14}", normalized) is None:
        raise IdentityValidationError(
            "Phone must be an international number with 7 to 15 digits"
        )
    return normalized


def _normalize_email(email: str | None) -> str | None:
    if email is None:
        return None
    if not isinstance(email, str) or _has_control_characters(email):
        raise IdentityValidationError(
            "Email must be a string without control characters"
        )
    email = email.strip(" ")
    if len(email) > 254 or email.count("@") != 1 or re.search(r"\s", email):
        raise IdentityValidationError("Invalid email format")
    local, domain = email.split("@")
    if not 1 <= len(local) <= 64:
        raise IdentityValidationError(
            "Email local part must contain 1 to 64 characters"
        )
    domain_pattern = r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"
    if re.fullmatch(domain_pattern, domain, re.IGNORECASE | re.ASCII) is None:
        raise IdentityValidationError("Invalid email domain")
    return f"{local}@{domain.lower()}"


@dataclass(frozen=True, slots=True, kw_only=True)
class RegisteredUser:
    """A completed registration with effective legal records, if any.

    Use register_user for new accounts. An absent effective record can reflect
    withdrawal while the historical record remains intact.
    """

    user_id: UserId
    telegram_identity: TrustedTelegramIdentity
    display_name: str
    terms_acceptance: TermsOfServiceAcceptance | None
    privacy_notice_acknowledgment: PrivacyNoticeAcknowledgment | None
    phone: str | None = field(default=None, repr=False)
    email: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.user_id, UserId):
            raise IdentityValidationError("A validated internal user ID is required")
        if not isinstance(self.telegram_identity, TrustedTelegramIdentity):
            raise IdentityValidationError("A trusted Telegram identity is required")
        if self.terms_acceptance is not None and not isinstance(
            self.terms_acceptance, TermsOfServiceAcceptance
        ):
            raise IdentityValidationError("Invalid Terms of Service acceptance record")
        if self.privacy_notice_acknowledgment is not None and not isinstance(
            self.privacy_notice_acknowledgment, PrivacyNoticeAcknowledgment
        ):
            raise IdentityValidationError(
                "Invalid Privacy Notice acknowledgment record"
            )
        display_name = _normalize_display_name(self.display_name)
        object.__setattr__(self, "display_name", display_name)
        object.__setattr__(self, "phone", _normalize_phone(self.phone))
        object.__setattr__(self, "email", _normalize_email(self.email))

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


class RegistrationState(Enum):
    UNREGISTERED = auto()
    REGISTERED_REQUIRES_LEGAL_RECORDS = auto()
    REGISTERED_CURRENT = auto()


def registration_state(
    actor: TrustedTelegramIdentity,
    user: RegisteredUser | None,
    required_versions: RequiredLegalVersions,
) -> RegistrationState:
    if user is None:
        return RegistrationState.UNREGISTERED
    actor.assert_actor_id(user.telegram_identity.telegram_user_id.value)
    if required_versions.matches(
        user.terms_acceptance, user.privacy_notice_acknowledgment
    ):
        return RegistrationState.REGISTERED_CURRENT
    return RegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS


def register_user(
    *,
    actor: TrustedTelegramIdentity,
    existing_user: RegisteredUser | None,
    user_id: UserId,
    display_name: str,
    terms_acceptance: TermsOfServiceAcceptance | None,
    privacy_notice_acknowledgment: PrivacyNoticeAcknowledgment | None,
    required_versions: RequiredLegalVersions,
    claimed_telegram_user_id: int | None = None,
) -> RegisteredUser:
    """Register against the authoritative lookup by the trusted Telegram user ID."""
    if claimed_telegram_user_id is not None:
        actor.assert_actor_id(claimed_telegram_user_id)
    if existing_user is not None:
        actor.assert_actor_id(existing_user.telegram_identity.telegram_user_id.value)
        raise DuplicateRegistrationError("Telegram user ID is already registered")
    if not required_versions.matches(terms_acceptance, privacy_notice_acknowledgment):
        raise RequiredLegalRecordsError(
            "Current Terms acceptance and Privacy Notice acknowledgment are required"
        )
    return RegisteredUser(
        user_id=user_id,
        telegram_identity=actor,
        display_name=display_name,
        terms_acceptance=terms_acceptance,
        privacy_notice_acknowledgment=privacy_notice_acknowledgment,
    )
