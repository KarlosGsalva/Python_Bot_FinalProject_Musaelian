"""Private Telegram entry and registration on the native aiogram FSM."""

from aiogram import Router
from aiogram.filters import CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.settings import GatewayRuntimeSettings
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.domain.navigation import EntryNavigationView
from telegram_gateway.identity.domain.navigation import NavigationAction as Action
from telegram_gateway.identity.domain.navigation import NavigationScreen as Screen
from telegram_gateway.logging import active_correlation_id


class RegistrationStates(StatesGroup):
    waiting_display_name = State()
    waiting_terms_acceptance = State()
    waiting_privacy_acknowledgment = State()


_STEPS = {
    "reg:use_suggested": RegistrationStates.waiting_display_name,
    "reg:accept_terms": RegistrationStates.waiting_terms_acceptance,
    "reg:ack_privacy": RegistrationStates.waiting_privacy_acknowledgment,
}


async def _trusted_message(message: Message) -> dict[str, Actor] | bool:
    actor = ui.extract_trusted_actor(message)
    return {"actor": actor} if actor else False


def create_entry_router(
    entry_service: EntryInteractionService, settings: GatewayRuntimeSettings
) -> Router:
    router = Router(name="entry")
    handlers = _EntryHandlers(entry_service, settings)
    router.message.filter(_trusted_message)
    router.message.register(handlers.start, CommandStart())
    router.message.register(handlers.name, RegistrationStates.waiting_display_name)
    router.callback_query.register(handlers.callback)
    return router


async def _expired(message: Message, state: FSMContext) -> None:
    await state.clear()
    await ui.reply(message, "Сеанс регистрации истёк. Начните заново с /start.")


class _EntryHandlers:
    def __init__(
        self, service: EntryInteractionService, settings: GatewayRuntimeSettings
    ) -> None:
        self.service = service
        self.settings = settings
        self.info = ui.overviews(settings)

    async def restart(
        self, actor: Actor, state: FSMContext, link: str | None
    ) -> EntryNavigationView:
        await state.clear()
        view = await self.service.handle_start(
            actor, pending_deep_link=link, correlation_id=active_correlation_id()
        )
        if view.pending_deep_link:
            await state.set_data({"pending_deep_link": view.pending_deep_link})
        return view

    async def start(
        self,
        message: Message,
        command: CommandObject,
        state: FSMContext,
        actor: Actor,
    ) -> None:
        view = await self.restart(actor, state, command.args)
        await ui.show_view(message, view)

    async def callback(self, query: CallbackQuery, state: FSMContext) -> None:
        actor = ui.extract_trusted_actor(query)
        message = query.message
        if not actor or not isinstance(message, Message):
            return
        token = query.data or ""
        action = ui.NAVIGATION.get(token)
        if not action and token != "reg:cancel":
            await self.registration(query, message, state, actor)
            return
        await query.answer()
        if action is None:
            await state.clear()
            await ui.reply(message, "Регистрация отменена.", ui.RETRY)
        elif action in self.info:
            await ui.reply(message, self.info[action])
        elif action in (Action.START_REGISTRATION, Action.RETRY_ENTRY):
            link = await state.get_value("pending_deep_link")
            view = await self.restart(actor, state, link)
            if (
                action == Action.START_REGISTRATION
                and view.screen == Screen.REGISTRATION_REQUIRED
            ):
                await self.begin(message, state, query.from_user.full_name)
            else:
                await ui.show_view(message, view)
        else:
            await self.protected(message, actor, action)

    async def begin(self, message: Message, state: FSMContext, full_name: str) -> None:
        suggested = ui.valid_name(full_name, self.settings)
        if suggested:
            await state.update_data(suggested_name=suggested)
        await state.set_state(RegistrationStates.waiting_display_name)
        await ui.ask_name(message, suggested)

    async def protected(self, message: Message, actor: Actor, action: Action) -> None:
        view = await self.service.handle_start(
            actor, correlation_id=active_correlation_id()
        )
        if view.screen != Screen.MAIN_MENU:
            await ui.show_view(message, view)
        elif action not in {option.action for option in view.options}:
            await ui.show_view(message, view, denied=True)
        else:
            await ui.reply(message, "Этот раздел пока не подключён.")

    async def name(self, message: Message, state: FSMContext) -> None:
        await self.choose_name(message, state, message.text)

    async def choose_name(
        self, message: Message, state: FSMContext, raw: str | None
    ) -> None:
        name = ui.valid_name(raw, self.settings)
        if not name:
            await ui.ask_name(message, None)
            return
        data = {"display_name": name}
        if link := await state.get_value("pending_deep_link"):
            data["pending_deep_link"] = link
        await state.set_data(data)
        await state.set_state(RegistrationStates.waiting_terms_acceptance)
        await ui.ask_terms(message, name, self.info[Action.VIEW_TERMS])

    async def registration(
        self,
        query: CallbackQuery,
        message: Message,
        state: FSMContext,
        actor: Actor,
    ) -> None:
        step = await state.get_state()
        token = query.data or ""
        if token not in _STEPS or (step and step != _STEPS[token]):
            await query.answer("Эта кнопка недоступна. Проверьте текущий шаг.")
            return
        await query.answer()
        if not step:
            await _expired(message, state)
        elif token == "reg:use_suggested":
            suggested = await state.get_value("suggested_name")
            await self.choose_name(message, state, suggested)
        elif token == "reg:accept_terms":
            if not await state.get_value("display_name"):
                await _expired(message, state)
                return
            await state.update_data(accepted_terms_version=self.settings.terms_version)
            await state.set_state(RegistrationStates.waiting_privacy_acknowledgment)
            await ui.ask_privacy(message, self.info[Action.VIEW_PRIVACY_NOTICE])
        else:
            await self.submit(message, state, actor)

    async def submit(self, message: Message, state: FSMContext, actor: Actor) -> None:
        data = await state.get_data()
        name = data.get("display_name")
        if (
            not name
            or data.get("accepted_terms_version") != self.settings.terms_version
        ):
            await _expired(message, state)
            return
        view = await self.service.submit_registration(
            actor,
            display_name=name,
            accepted_terms_version=self.settings.terms_version,
            acknowledged_privacy_notice_version=self.settings.privacy_notice_version,
            pending_deep_link=data.get("pending_deep_link"),
            correlation_id=active_correlation_id(),
        )
        await state.clear()
        await ui.show_view(message, view)
