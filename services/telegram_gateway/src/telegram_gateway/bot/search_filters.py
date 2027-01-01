"""Per-screen callback permissions and structured keyword/price filter entry."""

import re
from dataclasses import replace
from decimal import Context, Decimal

from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot import search_filter_rendering as filter_render
from telegram_gateway.bot import search_rendering as render
from telegram_gateway.bot.draft_rendering import read_id
from telegram_gateway.bot.search_context import (
    CURRENCY_PERIOD_STATE,
    PERIOD_STATE_CURRENCY,
    SEARCH_STATES,
    SearchSession,
    SearchStates,
    has_price_unit,
    has_radius,
)
from telegram_gateway.discovery.domain.criteria import (
    SearchDraft,
    SearchSort,
    single_line,
    valid_amount,
)
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.listings.draft_values import (
    GatewayCurrency,
    GatewayRentalPeriodUnit,
)

S = SearchStates
_PRICE_RE = re.compile(r"[0-9]+(?:[.,][0-9]{1,2})?", re.ASCII)
_PRICE_CTX = Context(prec=18)
_KW_ERROR = "Введите до 8 слов в одну строку, от 2 до 100 символов после обработки."
_PRICE_ERROR = (
    "Проверьте цену. Укажите сумму от нуля с точностью до двух знаков после запятой."
)
_NEED_UNIT = "Сначала выберите валюту и период аренды."
_PRICE_SORT_RESET = "Фильтр цены сброшен, сортировка возвращена к «Сначала новые»."

_PERIOD_STATES = frozenset(PERIOD_STATE_CURRENCY)
_CITY_STATES = frozenset(
    (S.awaiting_city_query.state, S.choosing_city.state, S.city_error.state)
)
_CORE_STATES = frozenset(
    (S.active.state, S.results.state, S.results_error.state, S.detail.state)
)
_SUB_STATES = SEARCH_STATES - _CORE_STATES
_ACT_ALLOWED: dict[str, frozenset[str | None]] = {
    "run": frozenset((S.active.state,)),
    "reset": frozenset((S.active.state, S.results.state, S.results_error.state)),
    "filters": SEARCH_STATES - frozenset((S.active.state,)),
    "cancel": _SUB_STATES | frozenset((S.active.state,)),
    "menu": _CORE_STATES,
}


def _allowed_nav(raw_state: str | None, session: SearchSession, action: str) -> bool:
    if action == "retry":
        return raw_state in (S.results.state, S.results_error.state, S.detail.state)
    if raw_state != S.results.state:
        return False
    return session.offset > 0 if action == "back" else session.has_more


def _allowed_clear(
    raw_state: str | None,
    draft: SearchDraft,
    target: str,
    *,
    city_enabled: bool = False,
) -> bool:
    if target == "kw":
        return raw_state == S.awaiting_keyword.state and draft.keyword is not None
    if target == "city":
        return city_enabled and raw_state in _CITY_STATES and draft.city_id is not None
    if not has_price_unit(draft):
        return False
    if target == "price":
        return raw_state in (S.choosing_currency.state, S.price_menu.state)
    if raw_state != S.price_menu.state:
        return False
    if target == "pmin":
        return draft.min_price is not None
    if target == "pmax":
        return draft.max_price is not None
    return False


def _allowed_city(raw_state: str | None, action: str) -> bool:
    if action == "all":
        return raw_state == S.awaiting_city_query.state
    if action == "retry":
        return raw_state == S.city_error.state
    if action == "query":
        return raw_state in (S.choosing_city.state, S.city_error.state)
    return False


def _allowed_csel(raw_state: str | None, session: SearchSession, raw_id: str) -> bool:
    if raw_state != S.choosing_city.state:
        return False
    selected = read_id(raw_id)
    return selected is not None and any(
        cid == selected for cid, _ in session.city_candidates
    )


def _allowed_flt(raw_state: str | None, action: str, *, city_enabled: bool) -> bool:
    if raw_state != S.active.state:
        return False
    return action in {"kw", "price", "sort", "size"} or (
        city_enabled and action == "city"
    )


def _allowed_sort(raw_state: str | None, draft: SearchDraft, action: str) -> bool:
    if raw_state != S.choosing_sort.state:
        return False
    if action == SearchSort.NEWEST.value:
        return True
    if action in (SearchSort.PRICE_ASC.value, SearchSort.PRICE_DESC.value):
        return has_price_unit(draft)
    if action == SearchSort.DISTANCE_ASC.value:
        return has_radius(draft)
    return False


def _allowed_pbnd(raw_state: str | None, draft: SearchDraft, target: str) -> bool:
    if target == "unit":
        return raw_state in _PERIOD_STATES or raw_state == S.price_menu.state
    if not has_price_unit(draft):
        return False
    if target == "back":
        return raw_state in (S.awaiting_min_price.state, S.awaiting_max_price.state)
    return raw_state == S.price_menu.state


def _allowed_price(
    raw_state: str | None, draft: SearchDraft, kind: str, action: str
) -> bool:
    if kind == "pcur":
        return raw_state == S.choosing_currency.state
    if kind == "punit":
        expected = PERIOD_STATE_CURRENCY.get(raw_state or "")
        return expected is not None and action == expected.value
    if kind == "pbnd":
        return _allowed_pbnd(raw_state, draft, action)
    return False


def _allowed_subscreen(
    raw_state: str | None,
    session: SearchSession,
    kind: str,
    action: str,
    *,
    city_enabled: bool,
) -> bool:
    if kind == "city":
        return city_enabled and _allowed_city(raw_state, action)
    if kind == "csel":
        return city_enabled and _allowed_csel(raw_state, session, action)
    if kind == "sort":
        return _allowed_sort(raw_state, session.draft, action)
    if kind == "size":
        return raw_state == S.choosing_page_size.state
    return _allowed_price(raw_state, session.draft, kind, action)


def is_allowed_callback(
    raw_state: str | None,
    session: SearchSession,
    parts: list[str],
    *,
    city_enabled: bool = False,
) -> bool:
    if raw_state == S.price_menu.state and not has_price_unit(session.draft):
        return False
    kind, action = parts[0], parts[1]
    if kind == "act":
        return raw_state in _ACT_ALLOWED.get(action, frozenset())
    if kind == "nav":
        return _allowed_nav(raw_state, session, action)
    if kind == "flt":
        return _allowed_flt(raw_state, action, city_enabled=city_enabled)
    if kind == "clr":
        return _allowed_clear(
            raw_state, session.draft, action, city_enabled=city_enabled
        )
    return _allowed_subscreen(
        raw_state, session, kind, action, city_enabled=city_enabled
    )


def parse_price_input(raw: str) -> Decimal | None:
    if type(raw) is not str or len(raw) > 64 or not single_line(raw):
        return None
    if _PRICE_RE.fullmatch(raw) is None:
        return None
    value = Decimal(raw.replace(",", "."))
    if not valid_amount(value):
        return None
    if value.is_zero():
        return Decimal("0.00")
    return value.quantize(Decimal("0.01"), context=_PRICE_CTX)


async def _show_hub(
    message: Message,
    state: FSMContext,
    session: SearchSession,
    notice: str | None = None,
    *,
    city_enabled: bool = False,
) -> None:
    await session.save(state, S.active)
    await render.show_filter_hub(
        message, session, notice=notice, city_enabled=city_enabled
    )


async def _show_price(
    message: Message, state: FSMContext, session: SearchSession
) -> None:
    await session.save(state, S.price_menu)
    await filter_render.show_price_menu(message, session)


async def _handle_clear(
    message: Message,
    state: FSMContext,
    session: SearchSession,
    target: str,
    *,
    city_enabled: bool = False,
) -> None:
    if target == "kw":
        await _show_hub(
            message,
            state,
            session.with_draft(replace(session.draft, keyword=None)),
            city_enabled=city_enabled,
        )
        return
    if target == "price":
        reset_sort = session.draft.sort in (SearchSort.PRICE_ASC, SearchSort.PRICE_DESC)
        draft = replace(
            session.draft,
            currency=None,
            period_unit=None,
            min_price=None,
            max_price=None,
            sort=SearchSort.NEWEST if reset_sort else session.draft.sort,
        )
        notice = _PRICE_SORT_RESET if reset_sort else None
        await _show_hub(
            message,
            state,
            session.with_draft(draft),
            notice,
            city_enabled=city_enabled,
        )
        return
    if target == "pmin":
        draft = replace(session.draft, min_price=None)
    elif target == "pmax":
        draft = replace(session.draft, max_price=None)
    else:
        return
    await _show_price(message, state, session.with_draft(draft))


async def _handle_pbnd(
    message: Message, state: FSMContext, session: SearchSession, target: str
) -> None:
    rotated = session.rotate()
    if target == "unit":
        await rotated.save(state, S.choosing_currency)
        await filter_render.show_currency_picker(message, rotated)
    elif target == "back":
        await _show_price(message, state, rotated)
    else:
        is_max = target == "max"
        await rotated.save(
            state, S.awaiting_max_price if is_max else S.awaiting_min_price
        )
        await filter_render.show_price_bound_prompt(message, rotated, is_max=is_max)


async def _handle_flt(
    message: Message, state: FSMContext, session: SearchSession, target: str
) -> None:
    if target == "kw":
        rotated = session.rotate()
        await rotated.save(state, S.awaiting_keyword)
        await filter_render.show_keyword_prompt(message, rotated)
    elif target == "price":
        pbnd = "back" if has_price_unit(session.draft) else "unit"
        await _handle_pbnd(message, state, session, pbnd)
    elif target == "sort":
        rotated = session.rotate()
        await rotated.save(state, S.choosing_sort)
        await filter_render.show_sort_picker(message, rotated)
    elif target == "size":
        rotated = session.rotate()
        await rotated.save(state, S.choosing_page_size)
        await filter_render.show_page_size_picker(message, rotated)


async def _handle_sort(
    message: Message,
    state: FSMContext,
    session: SearchSession,
    chosen: SearchSort,
    *,
    city_enabled: bool = False,
) -> None:
    if session.draft.sort is chosen:
        updated = session.rotate()
    else:
        candidate = replace(session.draft, sort=chosen)
        if candidate.correction_hint() is not None:
            return
        updated = session.with_draft(candidate)
    await _show_hub(message, state, updated, city_enabled=city_enabled)


async def _handle_page_size(
    message: Message,
    state: FSMContext,
    session: SearchSession,
    chosen: int,
    *,
    city_enabled: bool = False,
) -> None:
    if chosen == session.draft.limit:
        updated = session.rotate()
    else:
        candidate = replace(session.draft, limit=chosen)
        if candidate.correction_hint() is not None:
            return
        updated = session.with_draft(candidate)
    await _show_hub(message, state, updated, city_enabled=city_enabled)


async def handle_filter_callback(
    message: Message,
    state: FSMContext,
    session: SearchSession,
    parts: list[str],
    *,
    city_enabled: bool = False,
) -> None:
    kind, action = parts[0], parts[1]
    if kind == "flt":
        await _handle_flt(message, state, session, action)
    elif kind == "sort":
        await _handle_sort(
            message, state, session, SearchSort(action), city_enabled=city_enabled
        )
    elif kind == "size":
        await _handle_page_size(
            message, state, session, int(action), city_enabled=city_enabled
        )
    elif kind == "clr":
        await _handle_clear(message, state, session, action, city_enabled=city_enabled)
    elif kind == "pcur":
        currency = GatewayCurrency(action)
        rotated = session.rotate()
        await rotated.save(state, CURRENCY_PERIOD_STATE[currency])
        await filter_render.show_period_picker(message, rotated, currency)
    elif kind == "punit":
        cur, unit = GatewayCurrency(action), GatewayRentalPeriodUnit(parts[2])
        if session.draft.currency is cur and session.draft.period_unit is unit:
            updated = session.rotate()
        else:
            updated = session.with_draft(
                replace(
                    session.draft,
                    currency=cur,
                    period_unit=unit,
                    min_price=None,
                    max_price=None,
                )
            )
        await _show_price(message, state, updated)
    elif kind == "pbnd":
        await _handle_pbnd(message, state, session, action)


async def load_message_session(
    message: Message, state: FSMContext, expected_state: str | None = None
) -> SearchSession | None:
    actor = ui.extract_trusted_actor(message)
    if actor is None:
        return None
    data = await state.get_data()
    if SearchSession.has_wrong_actor(actor, data):
        await state.clear()
        await render.show_detail_error(message, Code.ACTOR_MISMATCH)
        return None
    session = SearchSession.load(actor, data)
    if session is None or (
        expected_state is not None and not session.is_consistent_with(expected_state)
    ):
        await state.clear()
        await render.show_expired(message)
        return None
    return session


async def handle_keyword_message(
    message: Message, state: FSMContext, *, city_enabled: bool = False
) -> None:
    session = await load_message_session(message, state, S.awaiting_keyword.state)
    if session is None:
        return
    raw = message.text
    candidate = None if raw is None else replace(session.draft, keyword=raw)
    error = _KW_ERROR if candidate is None else candidate.correction_hint()
    if candidate is None or error is not None:
        rotated = session.rotate()
        await rotated.save(state, S.awaiting_keyword)
        await filter_render.show_keyword_prompt(message, rotated, error=error)
        return
    await _show_hub(
        message, state, session.with_draft(candidate), city_enabled=city_enabled
    )


async def _handle_price_message(
    message: Message,
    state: FSMContext,
    *,
    is_max: bool,
    city_enabled: bool = False,
) -> None:
    expected = S.awaiting_max_price.state if is_max else S.awaiting_min_price.state
    session = await load_message_session(message, state, expected)
    if session is None:
        return
    if not has_price_unit(session.draft):
        await _show_hub(
            message,
            state,
            session.rotate(),
            _NEED_UNIT,
            city_enabled=city_enabled,
        )
        return
    amount = None if message.text is None else parse_price_input(message.text)
    if amount is None:
        candidate, error = None, _PRICE_ERROR
    else:
        d = session.draft
        candidate = (
            replace(d, max_price=amount) if is_max else replace(d, min_price=amount)
        )
        error = candidate.correction_hint()
    if candidate is None or error is not None:
        rotated = session.rotate()
        await rotated.save(
            state, S.awaiting_max_price if is_max else S.awaiting_min_price
        )
        await filter_render.show_price_bound_prompt(
            message, rotated, is_max=is_max, error=error
        )
        return
    await _show_price(message, state, session.with_draft(candidate))


async def handle_min_price_message(
    message: Message, state: FSMContext, *, city_enabled: bool = False
) -> None:
    await _handle_price_message(message, state, is_max=False, city_enabled=city_enabled)


async def handle_max_price_message(
    message: Message, state: FSMContext, *, city_enabled: bool = False
) -> None:
    await _handle_price_message(message, state, is_max=True, city_enabled=city_enabled)
