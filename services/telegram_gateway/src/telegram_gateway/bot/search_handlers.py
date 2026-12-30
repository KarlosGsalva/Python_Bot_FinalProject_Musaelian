"""Native aiogram routing for authorized search, pagination and public details."""

from dataclasses import dataclass
from uuid import UUID

from aiogram import F, Router
from aiogram.filters import CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot import search_city as city
from telegram_gateway.bot import search_filter_rendering as filter_render
from telegram_gateway.bot import search_filters as filters
from telegram_gateway.bot import search_rendering as render
from telegram_gateway.bot.search_context import (
    PASSIVE_STATES,
    SearchSession,
    SearchStates,
    is_search_state,
)
from telegram_gateway.discovery.application.deep_link import PublicListingDetailPort
from telegram_gateway.discovery.application.search import (
    Navigation,
    SearchInteraction,
    SearchView,
)
from telegram_gateway.discovery.domain.detail import PublicListingDetail
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.domain.navigation import (
    NavigationAction,
    NavigationScreen,
)
from telegram_gateway.logging import active_correlation_id

_ENTRY = "nav:search"
_UNAVAILABLE = "Эта кнопка недоступна."
_STALE = "Эта кнопка устарела или недоступна."


async def _trusted_message(message: Message) -> bool:
    return ui.extract_trusted_actor(message) is not None


async def _ignore_message(message: Message) -> None:
    """Keep active search controls intact without leaking into other routers."""


def create_search_router(
    search_service: SearchInteraction,
    detail_port: PublicListingDetailPort,
    entry_service: EntryInteractionService,
    *,
    city_catalog: city.CityCatalogPort | None = None,
) -> Router:
    router = Router(name="discovery_search")
    handlers = _SearchHandlers(search_service, detail_port, entry_service, city_catalog)
    router.callback_query.register(
        handlers.callback, (F.data == _ENTRY) | F.data.startswith("src:")
    )
    router.message.register(
        _ignore_message,
        StateFilter(*PASSIVE_STATES),
        ~CommandStart(),
        _trusted_message,
    )
    for st, handler in (
        (SearchStates.awaiting_keyword, handlers.keyword_message),
        (SearchStates.awaiting_min_price, handlers.min_price_message),
        (SearchStates.awaiting_max_price, handlers.max_price_message),
        (SearchStates.awaiting_city_query, handlers.city_query_message),
    ):
        router.message.register(
            handler, StateFilter(st), ~CommandStart(), _trusted_message
        )
    return router


@dataclass(slots=True)
class _Step:
    query: CallbackQuery
    message: Message
    state: FSMContext
    actor: Actor
    raw_state: str | None
    in_search: bool


@dataclass(slots=True)
class _SearchHandlers:
    search: SearchInteraction
    detail: PublicListingDetailPort
    entry: EntryInteractionService
    city_catalog: city.CityCatalogPort | None = None

    @property
    def _city_enabled(self) -> bool:
        return self.city_catalog is not None

    async def keyword_message(self, message: Message, state: FSMContext) -> None:
        await filters.handle_keyword_message(
            message, state, city_enabled=self._city_enabled
        )

    async def min_price_message(self, message: Message, state: FSMContext) -> None:
        await filters.handle_min_price_message(
            message, state, city_enabled=self._city_enabled
        )

    async def max_price_message(self, message: Message, state: FSMContext) -> None:
        await filters.handle_max_price_message(
            message, state, city_enabled=self._city_enabled
        )

    async def city_query_message(self, message: Message, state: FSMContext) -> None:
        await city.handle_city_query_message(message, state, self.city_catalog)

    async def callback(
        self, query: CallbackQuery, state: FSMContext, raw_state: str | None
    ) -> None:
        actor, message = ui.extract_trusted_actor(query), query.message
        if actor is None or not isinstance(message, Message):
            return
        raw = query.data or ""
        in_search = is_search_state(raw_state)
        if raw_state is not None and not in_search:
            await query.answer(_UNAVAILABLE)
            return
        step = _Step(query, message, state, actor, raw_state, in_search)
        if raw == _ENTRY:
            await query.answer()
            await self._enter(step)
            return
        parts = render.parse_callback(raw) or filter_render.parse_filter_callback(raw)
        if parts is None:
            await query.answer(_UNAVAILABLE)
            return
        await self._route_src(step, parts)

    async def _route_src(self, step: _Step, parts: list[str]) -> None:
        if parts[0] == "exit":
            if step.in_search:
                await step.query.answer(_STALE)
                return
            await step.query.answer()
            await self._show_main_menu(step)
        elif parts[0] == "open":
            await step.query.answer()
            await self._open_detail(step, UUID(hex=parts[1]))
        else:
            await self._session_step(step, parts)

    async def _show_main_menu(self, step: _Step) -> None:
        view = await self.entry.handle_start(
            step.actor, correlation_id=active_correlation_id()
        )
        await ui.show_view(step.message, view)

    async def _enter(self, step: _Step) -> None:
        view = await self.entry.handle_start(
            step.actor, correlation_id=active_correlation_id()
        )
        denied = view.screen is NavigationScreen.MAIN_MENU and (
            NavigationAction.SEARCH_LISTINGS not in {o.action for o in view.options}
        )
        if view.screen is not NavigationScreen.MAIN_MENU or denied:
            if step.in_search:
                await step.state.clear()
            await ui.show_view(step.message, view, denied=denied)
            return
        started = self.search.start(step.actor)
        if started.state is None:
            if step.in_search:
                await step.state.clear()
            await render.show_auth_error(step.message, started.message)
            return
        session = SearchSession.fresh(step.actor)
        await session.save(step.state)
        await render.show_filter_hub(
            step.message, session, city_enabled=self._city_enabled
        )

    async def _load_active(self, step: _Step) -> tuple[bool, SearchSession | None]:
        """Return (wrong_actor, session); clears wrong-actor/corrupt/inconsistent."""
        data = await step.state.get_data()
        if SearchSession.has_wrong_actor(step.actor, data):
            await step.state.clear()
            return True, None
        session = SearchSession.load(step.actor, data)
        if session is None or not session.is_consistent_with(step.raw_state):
            await step.state.clear()
            return False, None
        return False, session

    async def _session_step(self, step: _Step, parts: list[str]) -> None:
        if not step.in_search:
            await step.query.answer()
            await render.show_expired(step.message)
            return
        wrong_actor, session = await self._load_active(step)
        if wrong_actor:
            await step.query.answer()
            await render.show_detail_error(step.message, Code.ACTOR_MISMATCH)
            return
        if session is None:
            await step.query.answer()
            await render.show_expired(step.message)
            return
        if session.token != parts[-1] or not filters.is_allowed_callback(
            step.raw_state, session, parts, city_enabled=self._city_enabled
        ):
            await step.query.answer(_STALE)
            return
        await step.query.answer()
        if parts[0] in {"act", "nav"}:
            await self._dispatch_session(step, session, parts[0], parts[1])
        elif city.is_city_callback(parts) and self.city_catalog is not None:
            await city.handle_city_callback(
                step.message,
                step.state,
                step.actor,
                session,
                parts,
                self.city_catalog,
            )
        else:
            await filters.handle_filter_callback(
                step.message,
                step.state,
                session,
                parts,
                city_enabled=self._city_enabled,
            )

    async def _dispatch_session(
        self, step: _Step, session: SearchSession, kind: str, action: str
    ) -> None:
        if kind == "nav":
            view = await self.search.navigate(
                step.actor, session.to_state(), Navigation(action)
            )
            await self._finish_search(step, session, view)
        elif action == "run":
            view = await self.search.submit(step.actor, session.draft)
            await self._finish_search(step, session, view)
        elif action in {"filters", "reset"}:
            nxt = (
                SearchSession.fresh(step.actor)
                if action == "reset"
                else session.rotate()
            )
            await nxt.save(step.state)
            await render.show_filter_hub(
                step.message, nxt, city_enabled=self._city_enabled
            )
        elif action == "cancel":
            await step.state.clear()
            await render.show_cancelled(step.message, self.search.cancel().message)
        else:
            await step.state.clear()
            await self._show_main_menu(step)

    async def _finish_search(
        self, step: _Step, session: SearchSession, view: SearchView
    ) -> None:
        if view.error in render.AUTH_CODES or view.state is None:
            await step.state.clear()
            await render.show_auth_error(step.message, view.message)
            return
        updated = session.with_view_state(view.state)
        target = (
            SearchStates.results if view.error is None else SearchStates.results_error
        )
        await updated.save(step.state, target)
        await render.show_search_results(step.message, updated, view)

    async def _open_detail(self, step: _Step, listing_id: UUID) -> None:
        session: SearchSession | None = None
        if step.in_search:
            wrong_actor, session = await self._load_active(step)
            if wrong_actor:
                await render.show_detail_error(step.message, Code.ACTOR_MISMATCH)
                return
            if session is not None:
                session = session.rotate()
                await session.save(step.state, SearchStates.detail)
        try:
            item = await self.detail.get_public_listing_detail(
                step.actor, listing_id, correlation_id=active_correlation_id()
            )
        except GatewayContractError as error:
            await self._handle_detail_error(step, error.code, session, listing_id)
            return
        if item is None:
            await render.show_detail_unavailable(step.message, session=session)
        elif type(item) is not PublicListingDetail or not item.valid_for(listing_id):
            await render.show_detail_error(
                step.message,
                Code.INVALID_RESPONSE,
                session=session,
                listing_id=listing_id,
            )
        else:
            await render.show_public_detail(step.message, item, session=session)

    async def _handle_detail_error(
        self,
        step: _Step,
        code: Code,
        session: SearchSession | None,
        listing_id: UUID,
    ) -> None:
        if code in render.AUTH_CODES:
            await step.state.clear()
            await render.show_detail_error(step.message, code)
        elif code is Code.NOT_FOUND:
            await render.show_detail_unavailable(step.message, session=session)
        else:
            await render.show_detail_error(
                step.message, code, session=session, listing_id=listing_id
            )
