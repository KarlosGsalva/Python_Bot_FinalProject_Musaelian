"""Moderator grant and revocation interactions through Gateway ports."""

from collections.abc import Collection
from dataclasses import replace

from telegram_gateway.identity.contract import (
    GatewayAdminPermission as Permission,
)
from telegram_gateway.identity.contract import (
    GatewayContractError,
    GatewayEntryResponse,
    IdentityGatewayPort,
)
from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.identity.contract import GatewayRegistrationState as State
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.domain import moderator_navigation as nav
from telegram_gateway.identity.moderator_contract import (
    DELEGABLE_GATEWAY_PERMISSIONS,
    GatewayModeratorAction,
    GatewayModeratorChangeRequest,
    ModeratorAdminGatewayPort,
    parse_target_user_id,
)


def _validated_permissions(
    action: GatewayModeratorAction, permissions: Collection[Permission]
) -> frozenset[Permission] | None:
    if isinstance(permissions, str | bytes) or not isinstance(permissions, Collection):
        return None
    if not permissions or not all(isinstance(p, Permission) for p in permissions):
        return None
    selected = frozenset(permissions)
    if (
        action is GatewayModeratorAction.GRANT
        and not selected <= DELEGABLE_GATEWAY_PERMISSIONS
    ):
        return None
    return selected


def _valid_request(request: GatewayModeratorChangeRequest) -> bool:
    if type(request) is not GatewayModeratorChangeRequest:
        return False
    try:
        return replace(request) == request
    except ValueError:
        return False


class ModeratorAdminInteractionService:
    def __init__(
        self,
        entry_port: IdentityGatewayPort,
        admin_port: ModeratorAdminGatewayPort,
    ) -> None:
        self._entry = entry_port
        self._admin = admin_port

    async def open_menu(
        self, actor: Actor, *, correlation_id: str | None = None
    ) -> nav.ModeratorAdminView:
        if not isinstance(actor, Actor):
            return nav.build_moderator_error_view(ErrorCode.ACTOR_MISMATCH)
        try:
            response = await self._entry.enter(actor, correlation_id=correlation_id)
        except GatewayContractError as error:
            return nav.build_moderator_error_view(error.code)
        if not isinstance(response, GatewayEntryResponse):
            return nav.build_moderator_error_view(ErrorCode.INVALID_RESPONSE)
        if response.state is State.UNREGISTERED:
            return nav.build_moderator_error_view(ErrorCode.UNREGISTERED)
        if response.state is State.REGISTERED_REQUIRES_LEGAL_RECORDS:
            return nav.build_moderator_error_view(ErrorCode.LEGAL_RECORDS_REQUIRED)
        if response.user is None:
            return nav.build_moderator_error_view(ErrorCode.INVALID_RESPONSE)
        if Permission.MANAGE_MODERATORS not in response.user.permissions:
            return nav.build_moderator_error_view(ErrorCode.FORBIDDEN)
        return nav.build_admin_menu_view()

    def prepare_change(
        self,
        *,
        action: GatewayModeratorAction,
        raw_target_user_id: str,
        permissions: Collection[Permission],
        reason: str,
    ) -> nav.ModeratorAdminView:
        if not isinstance(action, GatewayModeratorAction):
            return nav.build_moderator_error_view(ErrorCode.VALIDATION_ERROR)
        try:
            target = parse_target_user_id(raw_target_user_id)
        except ValueError:
            return nav.build_input_correction_view("target_user_id")
        selected = _validated_permissions(action, permissions)
        if selected is None:
            return nav.build_input_correction_view("permissions")
        try:
            draft = GatewayModeratorChangeRequest(target, action, selected, reason)
        except ValueError:
            return nav.build_input_correction_view("reason")
        return nav.build_confirmation_view(draft)

    async def submit_change(
        self,
        actor: Actor,
        request: GatewayModeratorChangeRequest,
        *,
        correlation_id: str | None = None,
    ) -> nav.ModeratorAdminView:
        if not isinstance(actor, Actor):
            return nav.build_moderator_error_view(ErrorCode.ACTOR_MISMATCH)
        if not _valid_request(request):
            return nav.build_moderator_error_view(ErrorCode.VALIDATION_ERROR)
        call = (
            self._admin.grant_permissions
            if request.action is GatewayModeratorAction.GRANT
            else self._admin.revoke_permissions
        )
        try:
            result = await call(actor, request, correlation_id=correlation_id)
        except GatewayContractError as error:
            return nav.build_moderator_error_view(error.code)
        return nav.build_result_view(result)
