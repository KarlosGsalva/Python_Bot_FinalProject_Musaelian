"""One current Marketplace read per search, navigation step or explicit retry."""

from dataclasses import dataclass, replace
from enum import Enum
from typing import Protocol

from telegram_gateway.discovery.domain.criteria import SearchDraft
from telegram_gateway.discovery.domain.results import MAX_WINDOW, SearchItem, SearchPage
from telegram_gateway.identity.contract import (
    GatewayContractError,
    GatewayTelegramActor,
)
from telegram_gateway.identity.contract import (
    GatewayContractErrorCode as Error,
)


class SearchPort(Protocol):
    """Require current access, limits and eligible matches for every actor and page.

    Translate Marketplace failures to GatewayContractError. Never serve cached rows.
    """

    async def search(
        self, actor: GatewayTelegramActor, draft: SearchDraft, offset: int
    ) -> SearchPage: ...


class Navigation(Enum):
    NEXT = "next"
    BACK = "back"
    RETRY = "retry"


@dataclass(frozen=True, slots=True, repr=False)
class SearchState:
    """Private, ephemeral editing and paging context, never a public result."""

    draft: SearchDraft
    offset: int = 0
    has_more: bool = False

    def destination(self, action: Navigation) -> int | None:
        if type(self.offset) is not int or not 0 <= self.offset < MAX_WINDOW:
            return None
        if type(self.has_more) is not bool:
            return None
        if action is Navigation.RETRY:
            return self.offset
        if action is Navigation.BACK and self.offset > 0:
            return max(0, self.offset - self.draft.limit)
        if action is Navigation.NEXT and self.has_more:
            target = self.offset + self.draft.limit
            if target < MAX_WINDOW:
                return target
        return None


@dataclass(frozen=True, slots=True)
class SearchView:
    message: str
    state: SearchState | None = None
    items: tuple[SearchItem, ...] = ()
    navigation_limit_reached: bool = False
    error: Error | None = None


_MESSAGES = {
    Error.ACTOR_MISMATCH: "Не удалось подтвердить пользователя. Откройте поиск заново.",
    Error.VALIDATION_ERROR: "Проверьте выбранные фильтры и повторите поиск.",
    Error.UNREGISTERED: "Для поиска пройдите регистрацию через /start.",
    Error.LEGAL_RECORDS_REQUIRED: "Откройте /start и подтвердите актуальные условия и уведомление о конфиденциальности.",
    Error.FORBIDDEN: "У вас нет доступа к поиску.",
    Error.RATE_LIMITED: "Вы ищете слишком часто. Повторите попытку позже.",
}


def _failure(error: Error, state: SearchState | None = None) -> SearchView:
    if error is Error.ACTOR_MISMATCH:
        state = None
    message = _MESSAGES.get(
        error, "Поиск временно недоступен. Повторите попытку позже."
    )
    return SearchView(message, state, error=error)


def _valid_actor(actor: GatewayTelegramActor) -> bool:
    try:
        return type(actor) is GatewayTelegramActor and replace(actor) == actor
    except AttributeError, TypeError, ValueError:
        return False


def _belongs_to(actor: GatewayTelegramActor, draft: SearchDraft) -> bool:
    return (
        _valid_actor(actor)
        and type(draft) is SearchDraft
        and type(getattr(draft, "telegram_user_id", None)) is int
        and draft.telegram_user_id == actor.telegram_user_id
    )


def _results(state: SearchState, page: SearchPage) -> SearchView:
    if type(page) is not SearchPage or not page.valid_for(state.draft, state.offset):
        return _failure(Error.INVALID_RESPONSE, state)
    if page.navigation_limit_reached:
        message = (
            "Показаны первые 1000 объявлений. Уточните фильтры, чтобы продолжить поиск."
        )
    elif page.items:
        message = "Найденные объявления"
    else:
        message = "На этой странице объявлений не найдено. Попробуйте изменить фильтры."
    return SearchView(
        message,
        replace(state, has_more=page.next_offset is not None),
        page.items,
        page.navigation_limit_reached,
    )


class SearchInteraction:
    def __init__(self, port: SearchPort) -> None:
        self._port = port

    @staticmethod
    def start(actor: GatewayTelegramActor) -> SearchView:
        """Start or reset the active search, discarding any previous center."""
        if not _valid_actor(actor):
            return _failure(Error.ACTOR_MISMATCH)
        draft = SearchDraft(telegram_user_id=actor.telegram_user_id)
        return SearchView(
            "Задайте фильтры или начните поиск по всем объявлениям.", SearchState(draft)
        )

    @staticmethod
    def cancel() -> SearchView:
        return SearchView("Поиск отменён.")

    async def submit(
        self, actor: GatewayTelegramActor, draft: SearchDraft
    ) -> SearchView:
        """All edits, including sort and page size changes, start at offset zero."""
        if not _belongs_to(actor, draft):
            return _failure(Error.ACTOR_MISMATCH)
        state = SearchState(draft)
        if hint := draft.correction_hint():
            return SearchView(hint, state, error=Error.VALIDATION_ERROR)
        return await self._read(actor, state)

    async def navigate(
        self, actor: GatewayTelegramActor, state: SearchState, action: Navigation
    ) -> SearchView:
        if type(state) is not SearchState or not _belongs_to(actor, state.draft):
            return _failure(Error.ACTOR_MISMATCH)
        if hint := state.draft.correction_hint():
            return SearchView(
                hint, SearchState(state.draft), error=Error.VALIDATION_ERROR
            )
        offset = state.destination(action)
        if offset is None:
            return SearchView(
                "Эта страница недоступна. Повторите поиск.",
                state,
                error=Error.VALIDATION_ERROR,
            )
        return await self._read(actor, SearchState(state.draft, offset))

    async def _read(
        self, actor: GatewayTelegramActor, state: SearchState
    ) -> SearchView:
        try:
            page = await self._port.search(
                actor, state.draft.with_exact_prices(), state.offset
            )
        except GatewayContractError as error:
            return _failure(error.code, state)
        return _results(state, page)
