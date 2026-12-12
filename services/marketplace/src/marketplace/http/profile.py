"""Authenticated own-profile, legal-record and disclosure operations."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict

from marketplace.http.security import trusted_actor
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application import authorization
from marketplace.identity.application.ports import IdentityUnitOfWork
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import DirectContactDisclosureAction
from marketplace.identity.domain.user import RegisteredUser, registration_state
from marketplace.identity.domain.values import (
    UNSET,
    IdentityValidationError,
    TrustedTelegramIdentity,
    UserId,
)


class _MutationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    target_user_id: str | None = None
    claimed_telegram_user_id: int | None = None


class ProfileUpdateRequest(_MutationRequest):
    display_name: str | None = None
    phone: str | None = None
    email: str | None = None


class LegalRecordsUpdateRequest(_MutationRequest):
    accepted_terms_version: str | None = None
    acknowledged_privacy_notice_version: str | None = None


class DirectContactDisclosureRequest(_MutationRequest):
    action: Literal["GRANTED", "WITHDRAWN"]
    version: str


class DirectContactDisclosureResponse(BaseModel):
    action: Literal["GRANTED", "WITHDRAWN"]
    version: str


class ProfileResponse(BaseModel):
    user_id: str
    display_name: str
    telegram_username: str | None
    phone: str | None
    email: str | None
    registration_state: str
    accepted_terms_version: str | None
    acknowledged_privacy_notice_version: str | None
    direct_contact_disclosure: DirectContactDisclosureResponse | None


def _target(value: str | None) -> UserId | None:
    if value is None:
        return None
    try:
        parsed = UUID(value)
    except ValueError as exc:
        raise IdentityValidationError("Invalid target user ID") from exc
    if value.lower() not in (str(parsed), parsed.hex):
        raise IdentityValidationError("Invalid target user ID")
    return UserId(parsed)


@dataclass(slots=True)
class ProfileEndpoints:
    settings: MarketplaceHttpSettings
    service: IdentityService
    uow_factory: Callable[[], IdentityUnitOfWork]

    def _response(
        self, actor: TrustedTelegramIdentity, user: RegisteredUser
    ) -> ProfileResponse:
        state = registration_state(actor, user, self.settings.required_legal_versions)
        terms = user.terms_acceptance
        privacy = user.privacy_notice_acknowledgment
        disclosure = None
        if history := user.direct_contact_disclosure_history:
            latest = history[-1]
            disclosure = DirectContactDisclosureResponse(
                action=latest.action.name, version=latest.version
            )
        return ProfileResponse(
            user_id=str(user.user_id.value),
            display_name=user.display_name,
            telegram_username=user.telegram_identity.telegram_username,
            phone=user.phone,
            email=user.email,
            registration_state=state.name,
            accepted_terms_version=terms.version if terms else None,
            acknowledged_privacy_notice_version=privacy.version if privacy else None,
            direct_contact_disclosure=disclosure,
        )

    async def me(self, request: Request) -> ProfileResponse:
        actor = trusted_actor(request.headers)
        async with self.uow_factory() as uow:
            user = await authorization.require_registered_user(
                uow.identities, actor, reason="Profile access requires registration"
            )
        return self._response(actor, user)

    async def update_profile(
        self, request: Request, body: ProfileUpdateRequest
    ) -> ProfileResponse:
        actor = trusted_actor(request.headers)
        changes = body.model_dump(include=body.model_fields_set)
        user = await self.service.update_profile(
            actor=actor,
            target_user_id=_target(body.target_user_id),
            claimed_telegram_user_id=body.claimed_telegram_user_id,
            display_name=changes.get("display_name", UNSET),
            phone=changes.get("phone", UNSET),
            email=changes.get("email", UNSET),
        )
        return self._response(actor, user)

    async def update_legal_records(
        self, request: Request, body: LegalRecordsUpdateRequest
    ) -> ProfileResponse:
        actor = trusted_actor(request.headers)
        fields = body.model_fields_set
        if not fields.intersection(
            {"accepted_terms_version", "acknowledged_privacy_notice_version"}
        ):
            raise RequestValidationError([])
        changes = body.model_dump(include=fields)
        user = await self.service.update_legal_records(
            actor=actor,
            target_user_id=_target(body.target_user_id),
            claimed_telegram_user_id=body.claimed_telegram_user_id,
            accepted_terms_version=changes.get("accepted_terms_version", UNSET),
            acknowledged_privacy_notice_version=changes.get(
                "acknowledged_privacy_notice_version", UNSET
            ),
        )
        return self._response(actor, user)

    async def record_disclosure(
        self, request: Request, body: DirectContactDisclosureRequest
    ) -> ProfileResponse:
        actor = trusted_actor(request.headers)
        user = await self.service.record_direct_contact_disclosure(
            actor=actor,
            target_user_id=_target(body.target_user_id),
            claimed_telegram_user_id=body.claimed_telegram_user_id,
            action=DirectContactDisclosureAction[body.action],
            version=body.version,
        )
        return self._response(actor, user)
