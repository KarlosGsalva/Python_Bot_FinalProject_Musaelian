"""Ephemeral actor-bound search FSM state and strict Redis JSON validation."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from enum import Enum
from secrets import token_hex
from typing import Self
from uuid import UUID

from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from telegram_gateway.bot.draft_rendering import read_id
from telegram_gateway.bot.owner_listings_rendering import valid_token
from telegram_gateway.discovery.application.search import SearchState
from telegram_gateway.discovery.domain.criteria import (
    SearchDraft,
    SearchSort,
    single_line,
)
from telegram_gateway.discovery.domain.results import (
    MAX_CITY_LABEL_LENGTH,
    MAX_WINDOW,
)
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.listings.draft_values import (
    GatewayCurrency,
    GatewayRentalPeriodUnit,
)
from telegram_gateway.listings.lifecycle_contract import is_canonical_uuid

MAX_CITY_CANDIDATES = 50
MAX_CITY_QUERY_LENGTH = 100
type CityCandidate = tuple[UUID, str]

_DEC_RE = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?", re.ASCII)
_KEYS = frozenset(
    "telegram_user_id token keyword city_id city_label city_candidates city_query "
    "latitude longitude radius_km currency period_unit min_price max_price sort "
    "limit offset has_more".split()
)


class SearchStates(StatesGroup):
    active = State()
    results = State()
    results_error = State()
    detail = State()
    awaiting_keyword = State()
    choosing_currency = State()
    choosing_period_rub = State()
    choosing_period_usd = State()
    choosing_period_eur = State()
    price_menu = State()
    awaiting_min_price = State()
    awaiting_max_price = State()
    awaiting_city_query = State()
    choosing_city = State()
    city_error = State()
    choosing_sort = State()
    choosing_page_size = State()


CURRENCY_PERIOD_STATE: dict[GatewayCurrency, State] = {
    GatewayCurrency.RUB: SearchStates.choosing_period_rub,
    GatewayCurrency.USD: SearchStates.choosing_period_usd,
    GatewayCurrency.EUR: SearchStates.choosing_period_eur,
}
PERIOD_STATE_CURRENCY: dict[str, GatewayCurrency] = {
    s.state: cur for cur, s in CURRENCY_PERIOD_STATE.items() if s.state is not None
}
PASSIVE_STATES: tuple[State, ...] = (
    SearchStates.active,
    SearchStates.results,
    SearchStates.results_error,
    SearchStates.detail,
    SearchStates.choosing_currency,
    *CURRENCY_PERIOD_STATE.values(),
    SearchStates.price_menu,
    SearchStates.choosing_city,
    SearchStates.city_error,
    SearchStates.choosing_sort,
    SearchStates.choosing_page_size,
)
_INPUT_STATES = (
    SearchStates.awaiting_keyword,
    SearchStates.awaiting_min_price,
    SearchStates.awaiting_max_price,
    SearchStates.awaiting_city_query,
)
SEARCH_STATES: frozenset[str] = frozenset(
    s.state for s in (*PASSIVE_STATES, *_INPUT_STATES) if s.state is not None
)


def is_search_state(raw_state: str | None) -> bool:
    return raw_state in SEARCH_STATES


def has_price_unit(draft: SearchDraft) -> bool:
    return draft.currency is not None and draft.period_unit is not None


def has_radius(draft: SearchDraft) -> bool:
    return (
        draft.latitude is not None
        and draft.longitude is not None
        and draft.radius_km is not None
    )


def _fmt_dec(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _opt_dec(raw: object) -> Decimal | None:
    if raw is None:
        return None
    if type(raw) is not str or _DEC_RE.fullmatch(raw) is None:
        raise ValueError
    value = Decimal(raw)
    if not value.is_finite():
        raise ValueError
    return value


def _opt_enum[EnumT: Enum](raw: object, enum_cls: type[EnumT]) -> EnumT | None:
    if raw is None:
        return None
    if type(raw) is not str:
        raise ValueError
    return enum_cls(raw)


def valid_city_label(raw: object) -> bool:
    return (
        type(raw) is str
        and single_line(raw)
        and raw == raw.strip()
        and 1 <= len(raw) <= MAX_CITY_LABEL_LENGTH
    )


def _opt_city(raw_id: object, raw_label: object) -> tuple[UUID | None, str | None]:
    city_id = None if raw_id is None else read_id(raw_id)
    if raw_id is not None and city_id is None:
        raise ValueError
    if raw_label is None:
        return city_id, None
    if city_id is None or type(raw_label) is not str or not valid_city_label(raw_label):
        raise ValueError
    return city_id, raw_label


def _parse_city_query(raw: object) -> str | None:
    if raw is None:
        return None
    if (
        type(raw) is not str
        or not single_line(raw)
        or raw != raw.strip()
        or not 1 <= len(raw) <= MAX_CITY_QUERY_LENGTH
    ):
        raise ValueError
    return raw


def _parse_city_candidates(raw: object) -> tuple[CityCandidate, ...]:
    if type(raw) is not list or len(raw) > MAX_CITY_CANDIDATES:
        raise ValueError
    seen: set[UUID] = set()
    parsed: list[CityCandidate] = []
    for entry in raw:
        if type(entry) is not list or len(entry) != 2:
            raise ValueError
        raw_id, raw_label = entry
        cid = read_id(raw_id)
        if (
            cid is None
            or not is_canonical_uuid(cid)
            or cid in seen
            or type(raw_label) is not str
            or not valid_city_label(raw_label)
        ):
            raise ValueError
        seen.add(cid)
        parsed.append((cid, raw_label))
    return tuple(parsed)


def _opt_str(raw: object) -> str | None:
    if raw is None:
        return None
    if type(raw) is not str:
        raise ValueError
    return raw


def _opt_int(raw: object) -> int | None:
    if raw is None:
        return None
    if type(raw) is not int:
        raise ValueError
    return raw


def _parse_draft(
    uid: int, data: Mapping[str, object]
) -> tuple[SearchDraft, str | None]:
    keyword = _opt_str(data["keyword"])
    limit = _opt_int(data["limit"])
    radius = _opt_int(data["radius_km"])
    sort = _opt_enum(data["sort"], SearchSort)
    if sort is None or limit is None:
        raise ValueError
    city_id, city_label = _opt_city(data["city_id"], data["city_label"])
    draft = SearchDraft(
        telegram_user_id=uid,
        keyword=keyword,
        city_id=city_id,
        latitude=_opt_dec(data["latitude"]),
        longitude=_opt_dec(data["longitude"]),
        radius_km=radius,
        currency=_opt_enum(data["currency"], GatewayCurrency),
        period_unit=_opt_enum(data["period_unit"], GatewayRentalPeriodUnit),
        min_price=_opt_dec(data["min_price"]),
        max_price=_opt_dec(data["max_price"]),
        sort=sort,
        limit=limit,
    )
    if draft.correction_hint() is not None:
        raise ValueError
    return draft, city_label


@dataclass(frozen=True, slots=True, repr=False)
class SearchSession:
    """Private TTL-bounded search session; never exposes coordinates in repr."""

    telegram_user_id: int
    token: str
    draft: SearchDraft
    city_label: str | None = None
    offset: int = 0
    has_more: bool = False
    city_candidates: tuple[CityCandidate, ...] = ()
    city_query: str | None = None

    @classmethod
    def fresh(cls, actor: Actor) -> Self:
        draft = SearchDraft(telegram_user_id=actor.telegram_user_id)
        return cls(actor.telegram_user_id, token_hex(8), draft)

    def rotate(self) -> Self:
        return replace(self, token=token_hex(8), city_candidates=(), city_query=None)

    def to_state(self) -> SearchState:
        return SearchState(self.draft, self.offset, self.has_more)

    def with_draft(self, draft: SearchDraft) -> Self:
        return self.with_view_state(SearchState(draft))

    def with_view_state(self, state: SearchState) -> Self:
        label = self.city_label if state.draft.city_id == self.draft.city_id else None
        return replace(
            self,
            token=token_hex(8),
            draft=state.draft,
            city_label=label,
            offset=state.offset,
            has_more=state.has_more,
            city_candidates=(),
            city_query=None,
        )

    def with_city(self, city_id: UUID, city_label: str) -> Self:
        if self.draft.city_id == city_id:
            return replace(
                self,
                token=token_hex(8),
                city_label=city_label,
                city_candidates=(),
                city_query=None,
            )
        return replace(
            self.with_draft(replace(self.draft, city_id=city_id)),
            city_label=city_label,
        )

    def with_city_candidates(
        self, candidates: tuple[CityCandidate, ...], query: str | None
    ) -> Self:
        return replace(
            self,
            token=token_hex(8),
            city_candidates=candidates,
            city_query=query,
        )

    def with_city_error(self, query: str | None) -> Self:
        return replace(
            self,
            token=token_hex(8),
            city_candidates=(),
            city_query=query,
        )

    def is_consistent_with(self, raw_state: str | None) -> bool:
        if raw_state == SearchStates.choosing_city.state:
            return bool(self.city_candidates)
        if raw_state == SearchStates.city_error.state:
            return not self.city_candidates
        return not self.city_candidates and self.city_query is None

    def to_storage(self) -> dict[str, object]:
        d = self.draft
        return {
            "telegram_user_id": self.telegram_user_id,
            "token": self.token,
            "keyword": d.keyword,
            "city_id": None if d.city_id is None else d.city_id.hex,
            "city_label": self.city_label,
            "city_candidates": [
                [cid.hex, label] for cid, label in self.city_candidates
            ],
            "city_query": self.city_query,
            "latitude": _fmt_dec(d.latitude),
            "longitude": _fmt_dec(d.longitude),
            "radius_km": d.radius_km,
            "currency": None if d.currency is None else d.currency.value,
            "period_unit": None if d.period_unit is None else d.period_unit.value,
            "min_price": _fmt_dec(d.min_price),
            "max_price": _fmt_dec(d.max_price),
            "sort": d.sort.value,
            "limit": d.limit,
            "offset": self.offset,
            "has_more": self.has_more,
        }

    async def save(
        self, state: FSMContext, target: State = SearchStates.active
    ) -> None:
        await state.set_data(self.to_storage())
        await state.set_state(target)

    @classmethod
    def has_wrong_actor(cls, actor: Actor, data: Mapping[str, object]) -> bool:
        uid = data.get("telegram_user_id") if isinstance(data, Mapping) else None
        return type(uid) is int and uid != actor.telegram_user_id

    @classmethod
    def load(cls, actor: Actor, data: Mapping[str, object]) -> Self | None:
        if not isinstance(data, Mapping) or data.keys() != _KEYS:
            return None
        uid, tok = data["telegram_user_id"], data["token"]
        offset, has_more = data["offset"], data["has_more"]
        if not (
            type(uid) is int
            and uid == actor.telegram_user_id
            and type(tok) is str
            and valid_token(tok)
            and type(offset) is int
            and 0 <= offset < MAX_WINDOW
            and type(has_more) is bool
        ):
            return None
        try:
            draft, city_label = _parse_draft(uid, data)
            candidates = _parse_city_candidates(data["city_candidates"])
            city_query = _parse_city_query(data["city_query"])
        except ValueError, InvalidOperation:
            return None
        return cls(
            uid, tok, draft, city_label, offset, has_more, candidates, city_query
        )
