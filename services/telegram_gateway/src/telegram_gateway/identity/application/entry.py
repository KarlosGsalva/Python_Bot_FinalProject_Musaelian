"""Entry and registration through the Gateway identity port."""

from dataclasses import replace

from telegram_gateway.identity.contract import (
    GatewayContractError,
    GatewayEntryResponse,
    GatewayRegistrationRequest,
    GatewayRegistrationState,
    GatewayTelegramActor,
    GatewayUserSummary,
    IdentityGatewayPort,
)
from telegram_gateway.identity.contract import (
    GatewayContractErrorCode as ErrorCode,
)
from telegram_gateway.identity.domain.navigation import (
    EntryNavigationView,
    build_entry_view,
    build_error_view,
    sanitize_deep_link,
)


class EntryInteractionService:
    def __init__(self, port: IdentityGatewayPort) -> None:
        self._port = port

    async def handle_start(
        self,
        actor: GatewayTelegramActor,
        *,
        pending_deep_link: str | None = None,
        correlation_id: str | None = None,
    ) -> EntryNavigationView:
        link = sanitize_deep_link(pending_deep_link)
        if not isinstance(actor, GatewayTelegramActor):
            return build_error_view(ErrorCode.ACTOR_MISMATCH, pending_deep_link=link)
        try:
            response = await self._port.enter(actor, correlation_id=correlation_id)
        except GatewayContractError as error:
            return build_error_view(error.code, pending_deep_link=link)
        return build_entry_view(response, pending_deep_link=link)

    async def submit_registration(
        self,
        actor: GatewayTelegramActor,
        *,
        display_name: str,
        accepted_terms_version: str,
        acknowledged_privacy_notice_version: str,
        pending_deep_link: str | None = None,
        correlation_id: str | None = None,
    ) -> EntryNavigationView:
        link = sanitize_deep_link(pending_deep_link)
        if not isinstance(actor, GatewayTelegramActor):
            return build_error_view(ErrorCode.ACTOR_MISMATCH, pending_deep_link=link)
        try:
            request = GatewayRegistrationRequest(
                display_name,
                accepted_terms_version,
                acknowledged_privacy_notice_version,
            )
        except ValueError:
            return build_error_view(ErrorCode.VALIDATION_ERROR, pending_deep_link=link)
        try:
            summary = await self._port.register(
                actor, request, correlation_id=correlation_id
            )
        except GatewayContractError as error:
            return build_error_view(error.code, pending_deep_link=link)
        return _registration_view(summary, link)


def _registration_view(
    summary: GatewayUserSummary, link: str | None
) -> EntryNavigationView:
    response = GatewayEntryResponse(
        GatewayRegistrationState.REGISTERED_CURRENT, summary
    )
    view = build_entry_view(response, pending_deep_link=link)
    if view.error_code is not None:
        return view
    return replace(view, message="Регистрация завершена! Выберите действие.")
