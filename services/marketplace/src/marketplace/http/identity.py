"""Identity v1 transport schemas and entry operations."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict

from marketplace.http.moderators import ModeratorEndpoints
from marketplace.http.profile import ProfileEndpoints
from marketplace.http.security import trusted_actor
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.grants import ModeratorGrantService
from marketplace.identity.application.ports import IdentityUnitOfWork
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.permissions import AdministrativeAccess
from marketplace.identity.domain.user import RegisteredUser, RegistrationState


class EnterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    claimed_telegram_user_id: int | None = None


class RegisterRequest(EnterRequest):
    display_name: str
    accepted_terms_version: str | None
    acknowledged_privacy_notice_version: str | None


class UserSummaryResponse(BaseModel):
    user_id: str
    display_name: str
    telegram_username: str | None
    is_super_moderator: bool
    permissions: list[str]


class EntryResponse(BaseModel):
    state: str
    user: UserSummaryResponse | None


def _summary(
    user: RegisteredUser, access: AdministrativeAccess | None = None
) -> UserSummaryResponse:
    return UserSummaryResponse(
        user_id=str(user.user_id.value),
        display_name=user.display_name,
        telegram_username=user.telegram_identity.telegram_username,
        is_super_moderator=access.is_super_moderator if access else False,
        permissions=sorted(p.name for p in access.permissions) if access else [],
    )


@dataclass(slots=True)
class IdentityEndpoints:
    settings: MarketplaceHttpSettings
    service: IdentityService
    uow_factory: Callable[[], IdentityUnitOfWork]

    async def enter(
        self, request: Request, body: EnterRequest | None = None
    ) -> EntryResponse:
        if body is None:
            # FastAPI treats explicit JSON null like an omitted body.
            if await request.body():
                raise RequestValidationError([])
            body = EnterRequest()
        result = await self.service.enter(
            actor=trusted_actor(request.headers),
            required_versions=self.settings.required_legal_versions,
            claimed_telegram_user_id=body.claimed_telegram_user_id,
        )
        user = result.user
        if result.state is not RegistrationState.REGISTERED_CURRENT or user is None:
            return EntryResponse(state=result.state.name, user=None)
        async with self.uow_factory() as uow:
            access = await uow.administrative_access.get_by_user_id(user.user_id)
        return EntryResponse(state=result.state.name, user=_summary(user, access))

    async def register(
        self, request: Request, body: RegisterRequest
    ) -> UserSummaryResponse:
        user = await self.service.register(
            actor=trusted_actor(request.headers),
            display_name=body.display_name,
            accepted_terms_version=body.accepted_terms_version,
            acknowledged_privacy_notice_version=body.acknowledged_privacy_notice_version,
            required_versions=self.settings.required_legal_versions,
            claimed_telegram_user_id=body.claimed_telegram_user_id,
        )
        return _summary(user)


def install_identity_routes(
    app: FastAPI,
    settings: MarketplaceHttpSettings,
    identity_service: IdentityService,
    uow_factory: Callable[[], IdentityUnitOfWork],
    moderator_grant_service: ModeratorGrantService | None,
) -> None:
    identity = IdentityEndpoints(settings, identity_service, uow_factory)
    app.post("/api/v1/identity/enter")(identity.enter)
    app.post("/api/v1/identity/register", status_code=201)(identity.register)
    profile = ProfileEndpoints(settings, identity_service, uow_factory)
    app.get("/api/v1/identity/me")(profile.me)
    app.patch("/api/v1/identity/me/profile")(profile.update_profile)
    app.put("/api/v1/identity/me/legal-records")(profile.update_legal_records)
    app.post("/api/v1/identity/me/direct-contact-disclosure")(profile.record_disclosure)

    if moderator_grant_service is None:
        moderator_grant_service = ModeratorGrantService(
            uow_factory, clock=lambda: datetime.now(UTC)
        )
    moderators = ModeratorEndpoints(settings, moderator_grant_service)
    app.post("/api/v1/identity/moderators/{target_user_id}/grants")(moderators.grant)
    app.post("/api/v1/identity/moderators/{target_user_id}/revocations")(
        moderators.revoke
    )
