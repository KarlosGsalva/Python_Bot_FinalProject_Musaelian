"""Identity value objects and profile field validation."""

import re
from dataclasses import dataclass
from enum import Enum, auto
from typing import Never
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


def require_user_identity(
    user_id: UserId, telegram_identity: TrustedTelegramIdentity
) -> None:
    if not isinstance(user_id, UserId):
        raise IdentityValidationError("A validated internal user ID is required")
    if not isinstance(telegram_identity, TrustedTelegramIdentity):
        raise IdentityValidationError("A trusted Telegram identity is required")


def reject_duplicate_registration(
    actor: TrustedTelegramIdentity, registered_identity: TrustedTelegramIdentity
) -> Never:
    actor.assert_actor_id(registered_identity.telegram_user_id.value)
    raise DuplicateRegistrationError("Telegram user ID is already registered")


def require_record_tuple(
    records: tuple[object, ...], record_type: type[object], description: str
) -> None:
    if not isinstance(records, tuple) or not all(
        isinstance(record, record_type) for record in records
    ):
        raise IdentityValidationError(f"Invalid {description}")


def _has_control_characters(value: str) -> bool:
    return any(category(character) in {"Cc", "Zl", "Zp"} for character in value)


def normalize_display_name(display_name: str) -> str:
    if not isinstance(display_name, str):
        raise IdentityValidationError("Display name must be a string")
    if _has_control_characters(display_name):
        raise IdentityValidationError("Display name has a control or line break")
    display_name = display_name.strip()
    if not 1 <= len(display_name) <= 100:
        raise IdentityValidationError("Display name must contain 1 to 100 characters")
    return display_name


def normalize_phone(phone: str | None) -> str | None:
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


def normalize_email(email: str | None) -> str | None:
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
