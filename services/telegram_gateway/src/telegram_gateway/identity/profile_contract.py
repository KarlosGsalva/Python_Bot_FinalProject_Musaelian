"""Gateway contract for authenticated /api/v1/identity/me operations."""

import re
from dataclasses import dataclass, field, fields
from enum import Enum, auto
from typing import Protocol
from unicodedata import category
from uuid import UUID

from telegram_gateway.identity.contract import GatewayRegistrationState as State
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor


class GatewayUnset(Enum):
    VALUE = auto()


GATEWAY_UNSET = GatewayUnset.VALUE


class GatewayDisclosureAction(Enum):
    GRANTED = "GRANTED"
    WITHDRAWN = "WITHDRAWN"


@dataclass(frozen=True, slots=True)
class GatewayDirectContactDisclosure:
    action: GatewayDisclosureAction
    version: str


@dataclass(frozen=True, slots=True)
class GatewayProfile:
    user_id: UUID
    display_name: str
    telegram_username: str | None = None
    phone: str | None = field(default=None, repr=False)
    email: str | None = field(default=None, repr=False)
    registration_state: State = State.REGISTERED_CURRENT
    accepted_terms_version: str | None = None
    acknowledged_privacy_notice_version: str | None = None
    direct_contact_disclosure: GatewayDirectContactDisclosure | None = None


def normalize_single_line(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected non-blank text")
    if any(category(char) in {"Cc", "Zl", "Zp"} for char in value):
        raise ValueError("Unexpected control character or line break")
    return value.strip()


def _email(value: str) -> str:
    email = normalize_single_line(value)
    if len(email) > 254 or email.count("@") != 1 or re.search(r"\s", email):
        raise ValueError("Invalid email")
    local, domain = email.split("@")
    pattern = r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"
    if not 1 <= len(local) <= 64 or not re.fullmatch(pattern, domain, re.ASCII | re.I):
        raise ValueError("Invalid email address")
    return f"{local}@{domain.lower()}"


@dataclass(frozen=True, slots=True)
class GatewayProfileUpdateRequest:
    display_name: str | GatewayUnset = GATEWAY_UNSET
    phone: str | None | GatewayUnset = field(default=GATEWAY_UNSET, repr=False)
    email: str | None | GatewayUnset = field(default=GATEWAY_UNSET, repr=False)

    def __post_init__(self) -> None:
        if self.display_name is not GATEWAY_UNSET:
            name = normalize_single_line(self.display_name)
            if len(name) > 100:
                raise ValueError("Display name exceeds 100 characters")
            object.__setattr__(self, "display_name", name)
        if self.phone is not GATEWAY_UNSET and self.phone is not None:
            phone = re.sub(r"[\s()-]", "", normalize_single_line(self.phone))
            if not re.fullmatch(r"\+[1-9][0-9]{6,14}", phone):
                raise ValueError("Invalid international phone number")
            object.__setattr__(self, "phone", phone)
        if self.email is not GATEWAY_UNSET and self.email is not None:
            object.__setattr__(self, "email", _email(self.email))


@dataclass(frozen=True, slots=True)
class GatewayLegalRecordsUpdateRequest:
    accepted_terms_version: str | None | GatewayUnset = GATEWAY_UNSET
    acknowledged_privacy_notice_version: str | None | GatewayUnset = GATEWAY_UNSET

    def __post_init__(self) -> None:
        if all(getattr(self, f.name) is GATEWAY_UNSET for f in fields(self)):
            raise ValueError("Expected at least one legal record")
        for record in fields(self):
            version = getattr(self, record.name)
            if version is not GATEWAY_UNSET and version is not None:
                object.__setattr__(self, record.name, normalize_single_line(version))


@dataclass(frozen=True, slots=True)
class GatewayDisclosureRequest(GatewayDirectContactDisclosure):
    def __post_init__(self) -> None:
        if not isinstance(self.action, GatewayDisclosureAction):
            raise ValueError("Invalid disclosure action")
        object.__setattr__(self, "version", normalize_single_line(self.version))


class ProfileGatewayPort(Protocol):
    """Raise GatewayContractError for failed own-profile operations."""

    async def get_profile(
        self, actor: Actor, *, correlation_id: str | None = None
    ) -> GatewayProfile: ...

    async def update_profile(
        self,
        actor: Actor,
        request: GatewayProfileUpdateRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayProfile: ...

    async def update_legal_records(
        self,
        actor: Actor,
        request: GatewayLegalRecordsUpdateRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayProfile: ...

    async def record_direct_contact_disclosure(
        self,
        actor: Actor,
        request: GatewayDisclosureRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayProfile: ...
