"""Private Telegram profile and consent interactions."""

from dataclasses import dataclass

from aiogram import F, Router
from aiogram.filters import CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from telegram_gateway.bot import profile_rendering as profile_ui
from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.profile_rendering import Withdrawal
from telegram_gateway.bot.settings import GatewayRuntimeSettings
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.application.profile import ProfileInteractionService
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.domain.navigation import NavigationAction
from telegram_gateway.identity.domain.profile_navigation import ProfileAction as Action
from telegram_gateway.identity.domain.profile_navigation import (
    ProfileScreen,
    ProfileView,
)
from telegram_gateway.logging import active_correlation_id


class ProfileStates(StatesGroup):
    waiting_display_name = State()
    waiting_phone = State()
    waiting_email = State()


_EDITS = {
    Action.EDIT_DISPLAY_NAME: ProfileStates.waiting_display_name,
    Action.SET_PHONE: ProfileStates.waiting_phone,
    Action.SET_EMAIL: ProfileStates.waiting_email,
}
_DOCUMENTS = {
    Action.VIEW_TERMS: NavigationAction.VIEW_TERMS,
    Action.VIEW_PRIVACY_NOTICE: NavigationAction.VIEW_PRIVACY_NOTICE,
}
_DISCLOSURE = {
    Action.GRANT_DIRECT_CONTACT_DISCLOSURE: True,
    Action.WITHDRAW_DIRECT_CONTACT_DISCLOSURE: False,
}
_ENTRY = {"nav:my_profile", "nav:update_legal"}
_ACTIONS = profile_ui.ACTIONS | dict.fromkeys(_ENTRY, Action.BACK_TO_PROFILE)


async def _trusted_message(message: Message) -> dict[str, Actor] | bool:
    actor = ui.extract_trusted_actor(message)
    return {"actor": actor} if actor else False


def create_profile_router(
    profile_service: ProfileInteractionService,
    entry_service: EntryInteractionService,
    settings: GatewayRuntimeSettings,
) -> Router:
    router = Router(name="profile")
    handlers = _ProfileHandlers(profile_service, entry_service, settings)
    router.message.filter(StateFilter(ProfileStates), F.text, _trusted_message)
    router.message.register(handlers.edit, ~CommandStart())
    router.callback_query.register(
        handlers.callback, F.data.in_(_ENTRY) | F.data.startswith("prof:")
    )
    return router


@dataclass(slots=True)
class _ProfileHandlers:
    profile: ProfileInteractionService
    entry: EntryInteractionService
    settings: GatewayRuntimeSettings

    async def edit(
        self, message: Message, state: FSMContext, raw_state: str, actor: Actor
    ) -> None:
        if message.text is None:
            return
        updates = {
            ProfileStates.waiting_display_name.state: self.profile.update_display_name,
            ProfileStates.waiting_phone.state: self.profile.update_phone,
            ProfileStates.waiting_email.state: self.profile.update_email,
        }
        view = await updates[raw_state](
            actor, message.text, correlation_id=active_correlation_id()
        )
        if view.screen is not ProfileScreen.FIELD_CORRECTION:
            await state.clear()
        await profile_ui.show_profile_view(message, view)

    async def callback(self, query: CallbackQuery, state: FSMContext) -> None:
        actor = ui.extract_trusted_actor(query)
        message = query.message
        if not actor or not isinstance(message, Message):
            return
        action = _ACTIONS.get(query.data or "")
        if action is None:
            await query.answer("Эта кнопка недоступна.")
            return
        await query.answer()
        await state.clear()
        if action in _EDITS:
            await state.set_state(_EDITS[action])
            await ui.reply(message, profile_ui.PROMPTS[action], profile_ui.BACK)
        elif action in _DOCUMENTS:
            text = ui.overviews(self.settings)[_DOCUMENTS[action]]
            await ui.reply(message, text, profile_ui.BACK)
        elif action is Action.WITHDRAW_LEGAL_RECORDS:
            await profile_ui.ask_withdrawal(message)
        elif action is Action.BACK_TO_MAIN_MENU:
            menu = await self.entry.handle_start(
                actor, correlation_id=active_correlation_id()
            )
            await ui.show_view(message, menu)
        else:
            view = await self.request(actor, action)
            await profile_ui.show_profile_view(message, view)

    async def request(self, actor: Actor, action: Action | Withdrawal) -> ProfileView:
        cid = active_correlation_id()
        if action is Action.CLEAR_PHONE:
            return await self.profile.update_phone(actor, None, correlation_id=cid)
        if action is Action.CLEAR_EMAIL:
            return await self.profile.update_email(actor, None, correlation_id=cid)
        if action in _DISCLOSURE:
            return await self.profile.set_direct_contact_disclosure(
                actor, grant=_DISCLOSURE[action], correlation_id=cid
            )
        if action is Action.RENEW_LEGAL_RECORDS:
            return await self.profile.renew_legal_records(
                actor,
                accepted_terms_version=self.settings.terms_version,
                acknowledged_privacy_notice_version=self.settings.privacy_notice_version,
                correlation_id=cid,
            )
        if isinstance(action, Withdrawal):
            return await self.profile.withdraw_legal_records(
                actor,
                withdraw_terms=action is Withdrawal.TERMS,
                withdraw_privacy=action is Withdrawal.PRIVACY,
                correlation_id=cid,
            )
        return await self.profile.open_profile(actor, correlation_id=cid)
