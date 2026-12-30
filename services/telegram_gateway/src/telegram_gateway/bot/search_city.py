"""Active curated city catalog lookup, validation and error handling for search."""

from dataclasses import replace
from typing import Protocol
from uuid import UUID

from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot import search_filter_rendering as filter_render
from telegram_gateway.bot import search_filters as filters
from telegram_gateway.bot import search_rendering as render
from telegram_gateway.bot.search_context import (
    MAX_CITY_CANDIDATES,
    MAX_CITY_QUERY_LENGTH,
    CityCandidate,
    SearchSession,
    SearchStates,
    valid_city_label,
)
from telegram_gateway.discovery.domain.criteria import single_line
from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.listings.draft_contract import GatewayCityOption
from telegram_gateway.listings.lifecycle_contract import is_canonical_uuid
from telegram_gateway.logging import active_correlation_id

_CITY_UNAVAILABLE = "Фильтр по городу сейчас недоступен."
_QUERY_ERROR = "Введите название города в одну строку (от 1 до 100 символов)."
_EMPTY_QUERY = (
    "По этому запросу активные города не найдены. "
    "Введите другой запрос или откройте список городов."
)
_EMPTY_CATALOG = (
    "Список доступных городов сейчас пуст. Попробуйте позже или вернитесь к фильтрам."
)
_STALE_CITY_LIST = (
    "Выбранный город больше недоступен. Выберите актуальный город из списка."
)
_STALE_CITY_EMPTY = (
    "Выбранный город больше недоступен, а активных городов по этому запросу "
    "не найдено. Введите другой запрос или откройте список городов."
)
_CITY_FALLBACK = "Не удалось загрузить список городов. Попробуйте ещё раз."
_CITY_ERRORS: dict[Code, str] = {
    Code.UNREGISTERED: "Для поиска объявлений пройдите регистрацию через /start.",
    Code.LEGAL_RECORDS_REQUIRED: (
        "Откройте /start и подтвердите актуальные условия и уведомление "
        "о конфиденциальности."
    ),
    Code.FORBIDDEN: (
        "Нет доступа к списку городов. Откройте /start, чтобы проверить "
        "регистрацию и актуальные условия."
    ),
    Code.ACTOR_MISMATCH: "Не удалось подтвердить вашу личность. Откройте поиск заново.",
    Code.RATE_LIMITED: "Слишком много запросов. Повторите попытку позже.",
}


class CityCatalogPort(Protocol):
    """Narrow active city catalog lookup satisfied by ListingDraftGatewayPort."""

    async def list_cities(
        self,
        actor: Actor,
        *,
        country_code: str | None = None,
        query: str | None = None,
        correlation_id: str | None = None,
    ) -> tuple[GatewayCityOption, ...]: ...


def is_city_callback(parts: list[str]) -> bool:
    kind, action = parts[0], parts[1]
    return (
        (kind == "flt" and action == "city")
        or (kind == "clr" and action == "city")
        or kind in {"city", "csel"}
    )


def parse_city_query(raw: object) -> str | None:
    if type(raw) is not str or not single_line(raw):
        return None
    trimmed = raw.strip()
    if not 1 <= len(trimmed) <= MAX_CITY_QUERY_LENGTH:
        return None
    return trimmed


def _validate_catalog(raw: object) -> tuple[CityCandidate, ...] | None:
    if not isinstance(raw, tuple | list):
        return None
    seen: set[UUID] = set()
    validated: list[CityCandidate] = []
    for item in raw:
        if (
            type(item) is not GatewayCityOption
            or not is_canonical_uuid(item.city_id)
            or item.city_id in seen
            or not valid_city_label(item.label)
        ):
            return None
        seen.add(item.city_id)
        validated.append((item.city_id, item.label))
    return tuple(validated)


async def _handle_catalog_failure(
    message: Message,
    state: FSMContext,
    session: SearchSession,
    code: Code,
    query: str | None,
) -> None:
    text = _CITY_ERRORS.get(code, _CITY_FALLBACK)
    if code in render.AUTH_CODES:
        await state.clear()
        await render.show_auth_error(message, text)
        return
    errored = session.with_city_error(query)
    await errored.save(state, SearchStates.city_error)
    await filter_render.show_city_error(message, errored, text)


async def _fetch_catalog(
    message: Message,
    state: FSMContext,
    actor: Actor,
    session: SearchSession,
    catalog: CityCatalogPort,
    query: str | None,
) -> tuple[CityCandidate, ...] | None:
    try:
        raw = await catalog.list_cities(
            actor,
            country_code=None,
            query=query,
            correlation_id=active_correlation_id(),
        )
    except GatewayContractError as error:
        await _handle_catalog_failure(message, state, session, error.code, query)
        return None
    validated = _validate_catalog(raw)
    if validated is None:
        await _handle_catalog_failure(
            message, state, session, Code.INVALID_RESPONSE, query
        )
        return None
    return validated


async def _render_catalog_result(
    message: Message,
    state: FSMContext,
    session: SearchSession,
    validated: tuple[CityCandidate, ...],
    query: str | None,
    *,
    notice: str | None = None,
) -> None:
    if not validated:
        rotated = session.rotate()
        await rotated.save(state, SearchStates.awaiting_city_query)
        empty_notice = notice or (_EMPTY_CATALOG if query is None else _EMPTY_QUERY)
        await filter_render.show_city_query_prompt(
            message, rotated, notice=empty_notice
        )
        return
    truncated = len(validated) > MAX_CITY_CANDIDATES
    choosing = session.with_city_candidates(validated[:MAX_CITY_CANDIDATES], query)
    await choosing.save(state, SearchStates.choosing_city)
    await filter_render.show_city_candidates(
        message, choosing, notice=notice, truncated=truncated
    )


async def _lookup_and_show(
    message: Message,
    state: FSMContext,
    actor: Actor,
    session: SearchSession,
    catalog: CityCatalogPort,
    query: str | None,
) -> None:
    validated = await _fetch_catalog(message, state, actor, session, catalog, query)
    if validated is not None:
        await _render_catalog_result(message, state, session, validated, query)


async def _revalidate_and_commit(
    message: Message,
    state: FSMContext,
    actor: Actor,
    session: SearchSession,
    catalog: CityCatalogPort,
    raw_id: str,
) -> None:
    selected = UUID(hex=raw_id)
    validated = await _fetch_catalog(
        message, state, actor, session, catalog, session.city_query
    )
    if validated is None:
        return
    matched = next((label for cid, label in validated if cid == selected), None)
    if matched is not None:
        updated = session.with_city(selected, matched)
        await updated.save(state, SearchStates.active)
        await render.show_filter_hub(message, updated, city_enabled=True)
        return
    notice = _STALE_CITY_LIST if validated else _STALE_CITY_EMPTY
    await _render_catalog_result(
        message, state, session, validated, session.city_query, notice=notice
    )


async def handle_city_callback(
    message: Message,
    state: FSMContext,
    actor: Actor,
    session: SearchSession,
    parts: list[str],
    catalog: CityCatalogPort,
) -> None:
    kind, action = parts[0], parts[1]
    if (kind == "flt" and action == "city") or (kind == "city" and action == "query"):
        rotated = session.rotate()
        await rotated.save(state, SearchStates.awaiting_city_query)
        await filter_render.show_city_query_prompt(message, rotated)
        return
    if kind == "city" and action == "all":
        await _lookup_and_show(message, state, actor, session, catalog, None)
        return
    if kind == "city" and action == "retry":
        await _lookup_and_show(
            message, state, actor, session, catalog, session.city_query
        )
        return
    if kind == "csel":
        await _revalidate_and_commit(message, state, actor, session, catalog, action)
        return
    if kind == "clr" and action == "city":
        cleared = session.with_draft(replace(session.draft, city_id=None))
        await cleared.save(state, SearchStates.active)
        await render.show_filter_hub(message, cleared, city_enabled=True)


async def handle_city_query_message(
    message: Message, state: FSMContext, catalog: CityCatalogPort | None
) -> None:
    session = await filters.load_message_session(
        message, state, SearchStates.awaiting_city_query.state
    )
    if session is None:
        return
    if catalog is None:
        rotated = session.rotate()
        await rotated.save(state, SearchStates.active)
        await render.show_filter_hub(
            message, rotated, notice=_CITY_UNAVAILABLE, city_enabled=False
        )
        return
    actor = ui.extract_trusted_actor(message)
    if actor is None:
        return
    query = parse_city_query(message.text)
    if query is None:
        rotated = session.rotate()
        await rotated.save(state, SearchStates.awaiting_city_query)
        await filter_render.show_city_query_prompt(message, rotated, error=_QUERY_ERROR)
        return
    await _lookup_and_show(message, state, actor, session, catalog, query)
