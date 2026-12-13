"""Private Telegram moderator administration on the native aiogram FSM."""

from dataclasses import dataclass

from aiogram import F, Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from telegram_gateway.bot import moderator_rendering as mod_ui
from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.settings import GatewayRuntimeSettings
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.application.moderators import (
    ModeratorAdminInteractionService,
)
from telegram_gateway.identity.contract import GatewayAdminPermission as Permission
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.domain import moderator_navigation as nav
from telegram_gateway.identity.moderator_contract import (
    DELEGABLE_GATEWAY_PERMISSIONS,
    GatewayModeratorAction,
    GatewayModeratorChangeRequest,
    parse_target_user_id,
)
from telegram_gateway.logging import active_correlation_id


class ModeratorAdminStates(StatesGroup):
    waiting_target_user_id = State()
    selecting_permissions = State()
    waiting_reason = State()
    confirming_change = State()


_OPEN_MENU = "nav:admin_manage_moderators"
_BEGIN = {
    nav.ModeratorAdminAction.START_GRANT: GatewayModeratorAction.GRANT,
    nav.ModeratorAdminAction.START_REVOKE: GatewayModeratorAction.REVOKE,
}


def _available(token: str, step: str | None) -> bool:
    if token in mod_ui.PERMISSION_TOKENS or token == mod_ui.PERMISSIONS_DONE:
        return step == ModeratorAdminStates.selecting_permissions.state
    if mod_ui.ACTIONS.get(token) is nav.ModeratorAdminAction.CONFIRM_CHANGE:
        return step == ModeratorAdminStates.confirming_change.state
    return token in mod_ui.ACTIONS or token == _OPEN_MENU


def _selected(raw: object) -> frozenset[Permission]:
    if not isinstance(raw, list):
        return frozenset()
    try:
        selected = frozenset(Permission(name) for name in raw)
    except ValueError:
        return frozenset()
    return selected if selected <= DELEGABLE_GATEWAY_PERMISSIONS else frozenset()


async def _expired(message: Message, state: FSMContext) -> None:
    await state.clear()
    await ui.reply(message, "Сеанс управления правами истёк. Начните заново с /start.")


async def _trusted_message(message: Message) -> bool:
    return ui.extract_trusted_actor(message) is not None


def create_moderator_router(
    moderator_service: ModeratorAdminInteractionService,
    entry_service: EntryInteractionService,
    settings: GatewayRuntimeSettings,
) -> Router:
    router = Router(name="moderator_admin")
    handlers = _ModeratorHandlers(moderator_service, entry_service)
    router.message.filter(F.text, _trusted_message)
    router.message.register(
        handlers.target, ModeratorAdminStates.waiting_target_user_id, ~CommandStart()
    )
    router.message.register(
        handlers.reason, ModeratorAdminStates.waiting_reason, ~CommandStart()
    )
    router.callback_query.register(
        handlers.callback, (F.data == _OPEN_MENU) | F.data.startswith("mod:")
    )
    return router


@dataclass(slots=True)
class _ModeratorHandlers:
    moderator: ModeratorAdminInteractionService
    entry: EntryInteractionService

    async def callback(
        self, query: CallbackQuery, state: FSMContext, raw_state: str | None
    ) -> None:
        actor = ui.extract_trusted_actor(query)
        message = query.message
        if actor is None or not isinstance(message, Message):
            return
        token = query.data or ""
        if not _available(token, raw_state):
            await query.answer("Эта кнопка недоступна.")
            return
        await query.answer()
        action = mod_ui.ACTIONS.get(token)
        if token in mod_ui.PERMISSION_TOKENS or token == mod_ui.PERMISSIONS_DONE:
            await self.select(message, state, token)
        elif action is nav.ModeratorAdminAction.CONFIRM_CHANGE:
            await self.confirm(message, actor, state)
        elif action is nav.ModeratorAdminAction.BACK_TO_MAIN_MENU:
            await state.clear()
            view = await self.entry.handle_start(
                actor, correlation_id=active_correlation_id()
            )
            await ui.show_view(message, view)
        else:
            await self.open_menu(message, actor, state, action)

    async def open_menu(
        self,
        message: Message,
        actor: Actor,
        state: FSMContext,
        action: nav.ModeratorAdminAction | None,
    ) -> None:
        await state.clear()
        view = await self.moderator.open_menu(
            actor, correlation_id=active_correlation_id()
        )
        if view.screen is nav.ModeratorAdminScreen.ADMIN_MENU and action in _BEGIN:
            await state.set_data({"action": _BEGIN[action].value})
            await state.set_state(ModeratorAdminStates.waiting_target_user_id)
            await mod_ui.ask_target(message)
        else:
            await mod_ui.show_moderator_view(message, view)

    async def target(self, message: Message, state: FSMContext) -> None:
        try:
            target = parse_target_user_id(message.text or "")
        except ValueError:
            view = nav.build_input_correction_view("target_user_id")
            await mod_ui.show_moderator_view(message, view)
            return
        await state.update_data(target_user_id=str(target), permissions=[])
        await state.set_state(ModeratorAdminStates.selecting_permissions)
        await mod_ui.ask_permissions(message, frozenset())

    async def select(self, message: Message, state: FSMContext, token: str) -> None:
        selected = _selected(await state.get_value("permissions"))
        if permission := mod_ui.PERMISSION_TOKENS.get(token):
            selected ^= {permission}
            await state.update_data(permissions=sorted(p.value for p in selected))
            await mod_ui.ask_permissions(message, selected)
        elif not selected:
            view = nav.build_input_correction_view("permissions")
            await mod_ui.show_moderator_view(message, view)
        else:
            await state.set_state(ModeratorAdminStates.waiting_reason)
            await mod_ui.ask_reason(message)

    async def reason(self, message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        try:
            action = GatewayModeratorAction(data["action"])
        except KeyError, ValueError:
            await _expired(message, state)
            return
        view = self.moderator.prepare_change(
            action=action,
            raw_target_user_id=data.get("target_user_id", ""),
            permissions=_selected(data.get("permissions")),
            reason=message.text or "",
        )
        if draft := view.draft:
            await state.update_data(reason=draft.reason)
            await state.set_state(ModeratorAdminStates.confirming_change)
        await mod_ui.show_moderator_view(message, view)

    async def confirm(self, message: Message, actor: Actor, state: FSMContext) -> None:
        data = await state.get_data()
        try:
            request = GatewayModeratorChangeRequest(
                parse_target_user_id(data["target_user_id"]),
                GatewayModeratorAction(data["action"]),
                _selected(data["permissions"]),
                data["reason"],
            )
        except KeyError, ValueError:
            await _expired(message, state)
            return
        try:
            view = await self.moderator.submit_change(
                actor, request, correlation_id=active_correlation_id()
            )
        finally:
            await state.clear()
        await mod_ui.show_moderator_view(message, view)
