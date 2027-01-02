"""Domain constructor and invariant tests for owner saved-search inspection."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from enum import Enum
from typing import Any, cast
from uuid import UUID, SafeUUID

import pytest

from telegram_gateway.discovery.domain.criteria import MAX_PRICE
from telegram_gateway.discovery.domain.saved_search import (
    MAX_SAVED_SEARCH_NAME_LENGTH,
    MAX_SAVED_SEARCHES_PER_OWNER,
    GatewaySavedSearch,
    SavedSearchActions,
    SavedSearchCriteria,
    SavedSearchScreen,
    SavedSearchState,
    SavedSearchValidity,
    SavedSearchView,
)
from telegram_gateway.identity.contract import GatewayContractErrorCode
from telegram_gateway.listings.draft_values import (
    GatewayCurrency,
    GatewayRentalPeriodUnit,
)

OWNER_ID = UUID(int=1)
OTHER_OWNER_ID = UUID(int=2)
SEARCH_ID_1 = UUID(int=11)
SEARCH_ID_2 = UUID(int=12)
CITY_ID_1 = UUID(int=101)
CITY_ID_2 = UUID(int=102)
NIL_CITY_ID = UUID(int=0)
TELEGRAM_UID = 5500112233
CREATED_AT = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
UPDATED_AT = datetime(2026, 12, 29, 13, 0, tzinfo=UTC)
NON_UTC_TS = datetime(2026, 12, 29, 15, 0, tzinfo=timezone(timedelta(hours=3)))
RUB, USD, EUR = GatewayCurrency.RUB, GatewayCurrency.USD, GatewayCurrency.EUR
HOUR, DAY = GatewayRentalPeriodUnit.HOUR, GatewayRentalPeriodUnit.DAY
WEEK, MONTH = GatewayRentalPeriodUnit.WEEK, GatewayRentalPeriodUnit.MONTH
VALID = SavedSearchValidity.VALID
INVALIDATED = SavedSearchValidity.INVALIDATED_CITY_UNAVAILABLE
Err = GatewayContractErrorCode
Scr = SavedSearchScreen


class _DatetimeSub(datetime):
    pass


class _UuidSub(UUID):
    pass


class _TupleSub(tuple[Any, ...]):
    pass


class _ForeignEnum(Enum):
    VALUE = "VALUE"


class _RaisingOffsetTzInfo(tzinfo):
    def __init__(self, error: BaseException) -> None:
        self._error = error
        self.calls = 0

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        self.calls += 1
        raise self._error

    def dst(self, dt: datetime | None) -> timedelta | None:
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str | None:
        return "BROKEN"


class _InvalidOffsetTypeTzInfo(tzinfo):
    def __init__(self, bad_offset: object) -> None:
        self._bad_offset = bad_offset

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return cast(timedelta | None, self._bad_offset)

    def dst(self, dt: datetime | None) -> timedelta | None:
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str | None:
        return "BADTYPE"


class _StatefulSecondCallTzInfo(tzinfo):
    def __init__(self, error: BaseException) -> None:
        self._error = error
        self.calls = 0

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        self.calls += 1
        if self.calls >= 2:
            raise self._error
        return timedelta(0)

    def dst(self, dt: datetime | None) -> timedelta | None:
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str | None:
        return "STATEFUL2"


class _ChangingOffsetTzInfo(tzinfo):
    def __init__(self) -> None:
        self.calls = 0

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        self.calls += 1
        return timedelta(0) if self.calls == 1 else timedelta(hours=1)

    def dst(self, dt: datetime | None) -> timedelta | None:
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str | None:
        return "DRIFT"


def _undeclared[E: Enum](enum_cls: type[E]) -> E:
    item = object.__new__(enum_cls)
    object.__setattr__(item, "_name_", "UNDECLARED")
    object.__setattr__(item, "_value_", "UNDECLARED")
    assert type(item) is enum_cls and all(item is not m for m in enum_cls)
    return item


def _uninitialized[E: Enum](enum_cls: type[E]) -> E:
    item = object.__new__(enum_cls)
    assert type(item) is enum_cls and all(item is not m for m in enum_cls)
    return item


def _forged_neg_uuid() -> UUID:
    bad = object.__new__(UUID)
    object.__setattr__(bad, "int", -1)
    object.__setattr__(bad, "is_safe", SafeUUID.unknown)
    return bad


def _forge[T](
    cls: type[T], defaults: dict[str, Any], omit: tuple[str, ...], ov: dict[str, Any]
) -> T:
    data = {**defaults, **ov}
    for key in omit:
        data.pop(key, None)
    inst = object.__new__(cls)
    for key, val in data.items():
        object.__setattr__(inst, key, val)
    return inst


def _rec_kw(**ov: object) -> dict[str, Any]:
    return {
        "saved_search_id": SEARCH_ID_1,
        "owner_user_id": OWNER_ID,
        "criteria": SavedSearchCriteria(),
        "name": None,
        "display_title": "Все объявления",
        "alerts_enabled": False,
        "validity": VALID,
        "city_label": None,
        "created_at": CREATED_AT,
        "updated_at": UPDATED_AT,
        **ov,
    }


def _rec(**ov: object) -> GatewaySavedSearch:
    return GatewaySavedSearch(**_rec_kw(**ov))


def _inv(
    alerts: bool = False, label: str | None = "Железногорск, Красноярский край"
) -> GatewaySavedSearch:
    return _rec(
        criteria=SavedSearchCriteria(city_id=CITY_ID_1),
        validity=INVALIDATED,
        city_label=label,
        alerts_enabled=alerts,
    )


def _acts(rec: GatewaySavedSearch) -> SavedSearchActions:
    ok = rec.validity is VALID
    return SavedSearchActions(
        ok, ok and not rec.alerts_enabled, rec.alerts_enabled, not ok, True
    )


def _forge_criteria(*omit: str, **ov: object) -> SavedSearchCriteria:
    base = {
        "keyword_tokens": None,
        "city_id": None,
        "currency": None,
        "period_unit": None,
        "min_price": None,
        "max_price": None,
    }
    return _forge(SavedSearchCriteria, base, omit, ov)


def _forge_record(*omit: str, **ov: object) -> GatewaySavedSearch:
    return _forge(GatewaySavedSearch, _rec_kw(), omit, ov)


def _forge_state(*omit: str, **ov: object) -> SavedSearchState:
    base = {
        "telegram_user_id": TELEGRAM_UID,
        "owner_user_id": OWNER_ID,
        "selected_saved_search_id": None,
    }
    return _forge(SavedSearchState, base, omit, ov)


def _forge_actions(*omit: str, **ov: object) -> SavedSearchActions:
    base = {
        "can_reuse": True,
        "can_enable_alerts": True,
        "can_disable_alerts": False,
        "needs_criteria_correction": False,
        "can_remove": True,
    }
    return _forge(SavedSearchActions, base, omit, ov)


def _price(
    min_p: object = None,
    max_p: object = None,
    cur: object = RUB,
    unit: object = DAY,
) -> dict[str, Any]:
    return {
        "currency": cur,
        "period_unit": unit,
        "min_price": min_p,
        "max_price": max_p,
    }


def _list_kw(**ov: object) -> dict[str, Any]:
    return {
        "screen": Scr.LIST,
        "message": "Список",
        "state": SavedSearchState(TELEGRAM_UID, OWNER_ID),
        "items": (_rec(),),
        **ov,
    }


def _detail_kw(rec: GatewaySavedSearch | None = None, **ov: object) -> dict[str, Any]:
    item = _rec() if rec is None else rec
    return {
        "screen": Scr.DETAIL,
        "message": "Поиск",
        "state": SavedSearchState(TELEGRAM_UID, OWNER_ID, item.saved_search_id),
        "selected": item,
        "actions": _acts(item),
        **ov,
    }


@pytest.mark.parametrize(
    "kw",
    [
        pytest.param({}, id="filterless"),
        pytest.param({"keyword_tokens": ("дрель",)}, id="single_token"),
        pytest.param({"keyword_tokens": ("а",)}, id="single_char_dedup_token"),
        pytest.param(
            {"keyword_tokens": ("е\u0308",)}, id="combining_io_preimage_token"
        ),
        pytest.param(
            {"keyword_tokens": tuple(f"а{i}" for i in range(8))},
            id="eight_tokens_max_count",
        ),
        pytest.param({"keyword_tokens": ("а" * 100,)}, id="hundred_char_token"),
        pytest.param({"city_id": CITY_ID_1}, id="city_only"),
        pytest.param({"city_id": NIL_CITY_ID}, id="nil_uuid_city"),
        pytest.param(_price(), id="unit_only_price"),
        pytest.param(_price(min_p=Decimal("0.00")), id="explicit_zero_min_price"),
        pytest.param(_price(max_p=Decimal("0.00")), id="explicit_zero_max_price"),
        pytest.param(
            _price(Decimal("10.50"), Decimal("99.95"), USD, WEEK),
            id="exact_two_decimal_range",
        ),
        pytest.param(
            _price(min_p=MAX_PRICE, cur=EUR, unit=MONTH), id="max_price_min_bound"
        ),
        pytest.param(
            _price(max_p=MAX_PRICE, cur=EUR, unit=MONTH), id="max_price_max_bound"
        ),
        pytest.param(
            _price(MAX_PRICE, MAX_PRICE, RUB, HOUR), id="max_price_both_bounds"
        ),
    ],
)
def test_pos_01_valid_saved_search_criteria(kw: dict[str, Any]) -> None:
    assert type(SavedSearchCriteria(**kw)) is SavedSearchCriteria


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(lambda: _rec(), id="filterless_valid"),
        pytest.param(lambda: _rec(name="А"), id="name_one_char"),
        pytest.param(
            lambda: _rec(name="А" * MAX_SAVED_SEARCH_NAME_LENGTH),
            id="name_eighty_chars",
        ),
        pytest.param(
            lambda: _rec(display_title="Поиск " + "а" * 100),
            id="long_display_title_over_80",
        ),
        pytest.param(
            lambda: _rec(
                criteria=SavedSearchCriteria(city_id=CITY_ID_1),
                city_label="Город " + "б" * 90,
            ),
            id="city_valid_long_label_over_80",
        ),
        pytest.param(lambda: _inv(alerts=True), id="invalidated_alerts_on_with_label"),
        pytest.param(
            lambda: _inv(alerts=True, label=None),
            id="invalidated_alerts_on_without_label",
        ),
        pytest.param(
            lambda: _inv(alerts=False), id="invalidated_alerts_off_with_label"
        ),
        pytest.param(
            lambda: _inv(alerts=False, label=None),
            id="invalidated_alerts_off_without_label",
        ),
        pytest.param(
            lambda: _rec(created_at=CREATED_AT, updated_at=CREATED_AT),
            id="equal_utc_timestamps",
        ),
    ],
)
def test_pos_02_valid_gateway_saved_search(
    factory: Callable[[], GatewaySavedSearch],
) -> None:
    rec = factory()
    assert (
        type(rec) is GatewaySavedSearch
        and rec.created_at.tzinfo is UTC
        and rec.updated_at.tzinfo is UTC
    )


@pytest.mark.parametrize(
    "rec",
    [
        pytest.param(_rec(alerts_enabled=True), id="valid_alerts_on"),
        pytest.param(_rec(alerts_enabled=False), id="valid_alerts_off"),
        pytest.param(_inv(alerts=True), id="invalidated_alerts_on"),
        pytest.param(_inv(alerts=False, label=None), id="invalidated_alerts_off"),
    ],
)
def test_pos_03_valid_saved_search_actions(rec: GatewaySavedSearch) -> None:
    assert type(_acts(rec)) is SavedSearchActions


@pytest.mark.parametrize(
    "state",
    [
        pytest.param(SavedSearchState(TELEGRAM_UID, OWNER_ID), id="without_selection"),
        pytest.param(
            SavedSearchState(TELEGRAM_UID, OWNER_ID, SEARCH_ID_1), id="with_selection"
        ),
        pytest.param(SavedSearchState(2**63 - 1, OWNER_ID), id="max_signed_64bit_uid"),
    ],
)
def test_pos_04_valid_saved_search_state(state: SavedSearchState) -> None:
    assert type(state) is SavedSearchState


@pytest.mark.parametrize(
    "items_factory",
    [
        pytest.param(
            lambda: (
                _rec(
                    saved_search_id=SEARCH_ID_1,
                    criteria=SavedSearchCriteria(city_id=CITY_ID_1),
                    city_label="Город 1",
                ),
                _rec(
                    saved_search_id=SEARCH_ID_2,
                    criteria=SavedSearchCriteria(city_id=CITY_ID_2),
                    city_label="Город 2",
                ),
            ),
            id="distinct_cities",
        ),
        pytest.param(
            lambda: (
                _rec(
                    saved_search_id=SEARCH_ID_1,
                    criteria=SavedSearchCriteria(**_price(Decimal("100.00"))),
                ),
                _rec(
                    saved_search_id=SEARCH_ID_2,
                    criteria=SavedSearchCriteria(**_price(Decimal("200.00"))),
                ),
            ),
            id="distinct_monetary_bounds",
        ),
        pytest.param(
            lambda: (
                _rec(
                    saved_search_id=SEARCH_ID_1,
                    criteria=SavedSearchCriteria(**_price(min_p=Decimal("0.00"))),
                ),
                _rec(
                    saved_search_id=SEARCH_ID_2,
                    criteria=SavedSearchCriteria(**_price()),
                ),
            ),
            id="zero_min_vs_unit_only_omitted",
        ),
        pytest.param(
            lambda: (
                _rec(
                    saved_search_id=SEARCH_ID_1,
                    criteria=SavedSearchCriteria(**_price(max_p=Decimal("0.00"))),
                ),
                _rec(
                    saved_search_id=SEARCH_ID_2,
                    criteria=SavedSearchCriteria(**_price()),
                ),
            ),
            id="zero_max_vs_unit_only_omitted",
        ),
        pytest.param(
            lambda: (
                _rec(saved_search_id=UUID(int=41)),
                _rec(
                    saved_search_id=UUID(int=42),
                    criteria=SavedSearchCriteria(**_price()),
                ),
                _rec(
                    saved_search_id=UUID(int=43),
                    criteria=SavedSearchCriteria(**_price(cur=USD)),
                ),
                _rec(
                    saved_search_id=UUID(int=44),
                    criteria=SavedSearchCriteria(**_price(unit=MONTH)),
                ),
            ),
            id="unit_only_vs_filterless_vs_currency_period",
        ),
        pytest.param(
            lambda: (
                _rec(
                    saved_search_id=SEARCH_ID_1,
                    criteria=SavedSearchCriteria(city_id=None),
                    city_label=None,
                ),
                _rec(
                    saved_search_id=SEARCH_ID_2,
                    criteria=SavedSearchCriteria(city_id=NIL_CITY_ID),
                    city_label="Тестовый город",
                ),
            ),
            id="filterless_vs_nil_uuid_city",
        ),
        pytest.param(
            lambda: tuple(
                _rec(
                    saved_search_id=UUID(int=30 + i),
                    criteria=SavedSearchCriteria(keyword_tokens=(f"токен{i}",)),
                )
                for i in range(MAX_SAVED_SEARCHES_PER_OWNER)
            ),
            id="max_ten_distinct_items",
        ),
    ],
)
def test_pos_05_valid_list_views(
    items_factory: Callable[[], tuple[GatewaySavedSearch, ...]],
) -> None:
    assert type(SavedSearchView(**_list_kw(items=items_factory()))) is SavedSearchView


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(
            lambda: SavedSearchView(
                Scr.EMPTY_LIST,
                "Нет поисков",
                state=SavedSearchState(TELEGRAM_UID, OWNER_ID),
            ),
            id="empty_list",
        ),
        pytest.param(
            lambda: SavedSearchView(**_detail_kw(_rec(alerts_enabled=True))),
            id="detail_valid_on",
        ),
        pytest.param(
            lambda: SavedSearchView(**_detail_kw(_rec(alerts_enabled=False))),
            id="detail_valid_off",
        ),
        pytest.param(
            lambda: SavedSearchView(**_detail_kw(_inv(alerts=True))),
            id="detail_invalidated_on",
        ),
        pytest.param(
            lambda: SavedSearchView(**_detail_kw(_inv(alerts=False, label=None))),
            id="detail_invalidated_off",
        ),
        pytest.param(
            lambda: SavedSearchView(Scr.NOT_FOUND, "Не найден"), id="not_found_no_state"
        ),
        pytest.param(
            lambda: SavedSearchView(
                Scr.NOT_FOUND,
                "Не найден",
                state=SavedSearchState(TELEGRAM_UID, OWNER_ID),
            ),
            id="not_found_cleared_selection",
        ),
        pytest.param(
            lambda: SavedSearchView(Scr.REGISTRATION_REQUIRED, "Регистрация"),
            id="registration_required",
        ),
        pytest.param(
            lambda: SavedSearchView(Scr.LEGAL_UPDATE_REQUIRED, "Условия"),
            id="legal_update_required",
        ),
        pytest.param(
            lambda: SavedSearchView(
                Scr.ERROR,
                "Недоступно",
                state=SavedSearchState(TELEGRAM_UID, OWNER_ID),
                error_code=Err.UNAVAILABLE,
            ),
            id="error_non_terminal_with_state",
        ),
        pytest.param(
            lambda: SavedSearchView(Scr.ERROR, "Ошибка", error_code=Err.ACTOR_MISMATCH),
            id="error_terminal_actor_mismatch",
        ),
        pytest.param(
            lambda: SavedSearchView(Scr.ERROR, "Запрещено", error_code=Err.FORBIDDEN),
            id="error_terminal_forbidden",
        ),
    ],
)
def test_pos_05_valid_non_list_views(factory: Callable[[], SavedSearchView]) -> None:
    assert type(factory()) is SavedSearchView


def test_pos_06_privacy_repr_hides_sensitive_fields() -> None:
    criteria = SavedSearchCriteria(
        keyword_tokens=("секретный", "запрос"),
        city_id=CITY_ID_1,
        **_price(Decimal("123.45")),
    )
    rec = _rec(
        criteria=criteria,
        name="Личное имя",
        display_title="Личный заголовок",
        city_label="Закрытый город",
    )
    state = SavedSearchState(TELEGRAM_UID, OWNER_ID, SEARCH_ID_1)
    view = SavedSearchView(**_detail_kw(rec, state=state))
    secrets = (
        "секретный",
        "Личное имя",
        "Личный заголовок",
        "Закрытый город",
        str(OWNER_ID),
        str(SEARCH_ID_1),
        str(TELEGRAM_UID),
    )
    for obj in (criteria, rec, state, view):
        rendered = repr(obj)
        assert all(secret not in rendered for secret in secrets)


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(
            lambda: _price(min_p=Decimal("0")), id="noncanonical_zero_int_scale"
        ),
        pytest.param(
            lambda: _price(min_p=Decimal("-0.00")), id="noncanonical_negative_zero"
        ),
        pytest.param(
            lambda: _price(min_p=Decimal("10")), id="noncanonical_integer_decimal"
        ),
        pytest.param(
            lambda: _price(min_p=Decimal("10.5")), id="noncanonical_one_decimal"
        ),
        pytest.param(
            lambda: _price(max_p=Decimal("10.000")), id="noncanonical_three_decimals"
        ),
        pytest.param(
            lambda: _price(min_p=MAX_PRICE + Decimal("0.01")),
            id="min_above_max_price_by_one_cent",
        ),
        pytest.param(
            lambda: _price(max_p=MAX_PRICE + Decimal("0.01")),
            id="max_above_max_price_by_one_cent",
        ),
        pytest.param(lambda: _price(min_p=Decimal("-1.00")), id="negative_min_price"),
        pytest.param(lambda: _price(min_p=Decimal("NaN")), id="nan_min_price"),
        pytest.param(lambda: _price(max_p=Decimal("Infinity")), id="inf_max_price"),
        pytest.param(lambda: _price(min_p=10.0), id="float_min_price"),
        pytest.param(lambda: _price(max_p=10), id="int_max_price"),
        pytest.param(
            lambda: _price(Decimal("20.00"), Decimal("10.00")),
            id="reversed_price_range",
        ),
        pytest.param(lambda: {"currency": RUB}, id="currency_without_period"),
        pytest.param(lambda: {"period_unit": DAY}, id="period_without_currency"),
        pytest.param(
            lambda: {"min_price": Decimal("10.00")},
            id="min_price_without_currency_and_period",
        ),
        pytest.param(
            lambda: {"max_price": Decimal("10.00")},
            id="max_price_without_currency_and_period",
        ),
        pytest.param(
            lambda: _price(cur=_ForeignEnum.VALUE), id="foreign_currency_enum"
        ),
        pytest.param(
            lambda: _price(cur=_undeclared(GatewayCurrency)),
            id="undeclared_currency_enum",
        ),
        pytest.param(
            lambda: _price(cur=_uninitialized(GatewayCurrency)),
            id="uninitialized_currency_enum",
        ),
        pytest.param(lambda: _price(cur="RUB"), id="raw_string_currency"),
        pytest.param(lambda: _price(unit=_ForeignEnum.VALUE), id="foreign_period_enum"),
        pytest.param(
            lambda: _price(unit=_undeclared(GatewayRentalPeriodUnit)),
            id="undeclared_period_enum",
        ),
        pytest.param(
            lambda: _price(unit=_uninitialized(GatewayRentalPeriodUnit)),
            id="uninitialized_period_enum",
        ),
        pytest.param(lambda: _price(unit="DAY"), id="raw_string_period"),
    ],
)
def test_red_01_criteria_rejects_invalid_prices_and_enums(
    factory: Callable[[], dict[str, Any]],
) -> None:
    kw = factory()
    with pytest.raises(ValueError):
        SavedSearchCriteria(**kw)


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(lambda: {"city_id": str(CITY_ID_1)}, id="city_id_string"),
        pytest.param(lambda: {"city_id": _UuidSub(int=101)}, id="city_id_subclass"),
        pytest.param(
            lambda: {"city_id": _forged_neg_uuid()}, id="city_id_forged_negative_int"
        ),
        pytest.param(
            lambda: {"keyword_tokens": ["дрель"]}, id="keyword_tokens_list_not_tuple"
        ),
        pytest.param(
            lambda: {"keyword_tokens": _TupleSub(("дрель",))},
            id="keyword_tokens_tuple_subclass",
        ),
        pytest.param(lambda: {"keyword_tokens": ()}, id="keyword_tokens_empty_tuple"),
        pytest.param(
            lambda: {"keyword_tokens": tuple(f"а{i}" for i in range(9))},
            id="keyword_tokens_nine_tokens",
        ),
        pytest.param(
            lambda: {"keyword_tokens": ("кран", "кран")}, id="keyword_tokens_duplicate"
        ),
        pytest.param(
            lambda: {"keyword_tokens": ("а" * 101,)}, id="keyword_tokens_over_100_chars"
        ),
        pytest.param(lambda: {"keyword_tokens": ("",)}, id="keyword_tokens_empty_str"),
        pytest.param(lambda: {"keyword_tokens": (123,)}, id="keyword_tokens_non_str"),
        pytest.param(
            lambda: {"keyword_tokens": ("Дрель",)}, id="keyword_tokens_uppercase"
        ),
        pytest.param(
            lambda: {"keyword_tokens": ("ёлка",)}, id="keyword_tokens_unfolded_io"
        ),
        pytest.param(
            lambda: {"keyword_tokens": ("кран балка",)}, id="keyword_tokens_whitespace"
        ),
        pytest.param(
            lambda: {"keyword_tokens": ("кран\n",)}, id="keyword_tokens_control_char"
        ),
        pytest.param(
            lambda: {"keyword_tokens": ("кран\ud800",)}, id="keyword_tokens_surrogate"
        ),
    ],
)
def test_red_01_criteria_rejects_invalid_city_and_keywords(
    factory: Callable[[], dict[str, Any]],
) -> None:
    kw = factory()
    with pytest.raises(ValueError):
        SavedSearchCriteria(**kw)


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(
            lambda: _rec_kw(saved_search_id=_UuidSub(int=11)),
            id="saved_search_id_subclass",
        ),
        pytest.param(
            lambda: _rec_kw(saved_search_id=str(SEARCH_ID_1)),
            id="saved_search_id_string",
        ),
        pytest.param(
            lambda: _rec_kw(owner_user_id=_UuidSub(int=1)), id="owner_user_id_subclass"
        ),
        pytest.param(
            lambda: _rec_kw(owner_user_id=str(OWNER_ID)), id="owner_user_id_string"
        ),
        pytest.param(lambda: _rec_kw(criteria=object()), id="criteria_foreign_object"),
        pytest.param(
            lambda: _rec_kw(criteria=_forge_criteria("keyword_tokens")),
            id="criteria_forged_missing_optional_slot",
        ),
        pytest.param(
            lambda: _rec_kw(criteria=_forge_criteria(**_price(Decimal("10")))),
            id="criteria_forged_populated_invalid_price",
        ),
        pytest.param(
            lambda: _rec_kw(
                criteria=_forge_criteria(**_price(Decimal("20.00"), Decimal("10.00")))
            ),
            id="criteria_forged_populated_reversed_price",
        ),
        pytest.param(
            lambda: _rec_kw(criteria=_forge_criteria(keyword_tokens=("Дрель",))),
            id="criteria_forged_populated_invalid_keyword",
        ),
        pytest.param(
            lambda: _rec_kw(
                criteria=_forge_criteria(city_id=_UuidSub(int=101)), city_label="Москва"
            ),
            id="criteria_forged_populated_invalid_city_id",
        ),
        pytest.param(lambda: _rec_kw(name=""), id="name_empty"),
        pytest.param(lambda: _rec_kw(name="   "), id="name_whitespace_only"),
        pytest.param(lambda: _rec_kw(name=" Поиск "), id="name_untrimmed"),
        pytest.param(lambda: _rec_kw(name="А" * 81), id="name_81_chars"),
        pytest.param(lambda: _rec_kw(name="Поиск\n1"), id="name_control_char"),
        pytest.param(lambda: _rec_kw(name="Поиск\u20281"), id="name_line_separator"),
        pytest.param(
            lambda: _rec_kw(name="Поиск\u20291"), id="name_paragraph_separator"
        ),
        pytest.param(lambda: _rec_kw(name="Поиск\ud800"), id="name_surrogate"),
        pytest.param(lambda: _rec_kw(name=123), id="name_non_str"),
        pytest.param(lambda: _rec_kw(display_title=""), id="display_title_empty"),
        pytest.param(
            lambda: _rec_kw(display_title=" Заголовок "), id="display_title_untrimmed"
        ),
        pytest.param(
            lambda: _rec_kw(display_title="Заголовок\t1"),
            id="display_title_control_char",
        ),
        pytest.param(lambda: _rec_kw(display_title=123), id="display_title_non_str"),
        pytest.param(
            lambda: _rec_kw(
                criteria=SavedSearchCriteria(city_id=CITY_ID_1), city_label=""
            ),
            id="city_label_empty",
        ),
        pytest.param(
            lambda: _rec_kw(
                criteria=SavedSearchCriteria(city_id=CITY_ID_1), city_label=" Москва "
            ),
            id="city_label_untrimmed",
        ),
        pytest.param(
            lambda: _rec_kw(
                criteria=SavedSearchCriteria(city_id=CITY_ID_1), city_label="Москва\nРФ"
            ),
            id="city_label_control_char",
        ),
        pytest.param(
            lambda: _rec_kw(
                criteria=SavedSearchCriteria(city_id=CITY_ID_1), city_label=123
            ),
            id="city_label_non_str",
        ),
        pytest.param(lambda: _rec_kw(alerts_enabled=1), id="alerts_enabled_int_one"),
        pytest.param(lambda: _rec_kw(alerts_enabled=0), id="alerts_enabled_int_zero"),
        pytest.param(
            lambda: _rec_kw(validity=_ForeignEnum.VALUE), id="validity_foreign_enum"
        ),
        pytest.param(
            lambda: _rec_kw(validity=_undeclared(SavedSearchValidity)),
            id="validity_undeclared_enum",
        ),
        pytest.param(
            lambda: _rec_kw(validity=_uninitialized(SavedSearchValidity)),
            id="validity_uninitialized_enum",
        ),
        pytest.param(lambda: _rec_kw(validity="VALID"), id="validity_raw_string"),
        pytest.param(
            lambda: _rec_kw(city_label="Москва"), id="non_city_with_city_label"
        ),
        pytest.param(lambda: _rec_kw(validity=INVALIDATED), id="non_city_invalidated"),
        pytest.param(
            lambda: _rec_kw(
                criteria=SavedSearchCriteria(city_id=CITY_ID_1), city_label=None
            ),
            id="valid_city_missing_label",
        ),
    ],
)
def test_red_02_record_rejects_invalid_fields_and_forged_criteria(
    factory: Callable[[], dict[str, Any]],
) -> None:
    kw = factory()
    with pytest.raises(ValueError):
        GatewaySavedSearch(**kw)


def test_red_03_timestamp_normalization_replaces_named_zero_offset_with_utc() -> None:
    zero_tz = timezone(timedelta(0), "test-zero")
    assert zero_tz is not UTC
    rec = _rec(
        created_at=datetime(2026, 12, 29, 12, 0, tzinfo=zero_tz),
        updated_at=datetime(2026, 12, 29, 13, 0, tzinfo=zero_tz),
    )
    assert rec.created_at == CREATED_AT and rec.created_at.tzinfo is UTC
    assert rec.updated_at == UPDATED_AT and rec.updated_at.tzinfo is UTC


def _tz_case(tz: tzinfo, field: str = "created_at") -> tuple[dict[str, Any], Any]:
    return _rec_kw(**{field: datetime(2026, 12, 29, 12, 0, tzinfo=tz)}), tz


@pytest.mark.parametrize(
    ("factory", "min_calls", "secret"),
    [
        pytest.param(lambda: (_rec_kw(created_at=None), None), None, None, id="none"),
        pytest.param(
            lambda: (_rec_kw(created_at="2026-12-29T12:00:00Z"), None),
            None,
            None,
            id="string",
        ),
        pytest.param(
            lambda: (_rec_kw(created_at=datetime(2026, 12, 29, 12, 0)), None),
            None,
            None,
            id="naive",
        ),
        pytest.param(
            lambda: (_rec_kw(created_at=NON_UTC_TS), None),
            None,
            None,
            id="non_zero_offset_created",
        ),
        pytest.param(
            lambda: (_rec_kw(updated_at=NON_UTC_TS), None),
            None,
            None,
            id="non_zero_offset_updated",
        ),
        pytest.param(
            lambda: (
                _rec_kw(created_at=_DatetimeSub(2026, 12, 29, 12, 0, tzinfo=UTC)),
                None,
            ),
            None,
            None,
            id="datetime_subclass",
        ),
        pytest.param(
            lambda: (_rec_kw(created_at=UPDATED_AT, updated_at=CREATED_AT), None),
            None,
            None,
            id="inverted_updated_before_created",
        ),
        pytest.param(
            lambda: _tz_case(_RaisingOffsetTzInfo(RuntimeError("tz-secret"))),
            1,
            "tz-secret",
            id="raising_utcoffset",
        ),
        pytest.param(
            lambda: _tz_case(_RaisingOffsetTzInfo(ValueError("tz-val-impersonated"))),
            1,
            "tz-val-impersonated",
            id="impersonating_value_error_utcoffset",
        ),
        pytest.param(
            lambda: _tz_case(_InvalidOffsetTypeTzInfo("0")),
            None,
            None,
            id="invalid_offset_type",
        ),
        pytest.param(
            lambda: _tz_case(
                _StatefulSecondCallTzInfo(RuntimeError("tz-second-secret"))
            ),
            2,
            "tz-second-secret",
            id="stateful_second_call_raising",
        ),
        pytest.param(
            lambda: _tz_case(_ChangingOffsetTzInfo()),
            2,
            None,
            id="stateful_changing_offset",
        ),
    ],
)
def test_red_03_record_rejects_invalid_and_stateful_timestamps(
    factory: Callable[[], tuple[dict[str, Any], Any]],
    min_calls: int | None,
    secret: str | None,
) -> None:
    kw, tracked = factory()
    with pytest.raises(ValueError) as exc:
        GatewaySavedSearch(**kw)
    assert type(exc.value) is ValueError and exc.value.__cause__ is None
    if min_calls is not None:
        assert tracked.calls >= min_calls
    if secret is not None:
        assert secret not in str(exc.value) and secret not in repr(exc.value)


@pytest.mark.parametrize(
    ("tz_factory", "field", "expected_calls"),
    [
        pytest.param(
            lambda: _RaisingOffsetTzInfo(asyncio.CancelledError()),
            "created_at",
            1,
            id="created_first_call_cancel",
        ),
        pytest.param(
            lambda: _StatefulSecondCallTzInfo(asyncio.CancelledError()),
            "created_at",
            2,
            id="created_second_call_cancel",
        ),
        pytest.param(
            lambda: _RaisingOffsetTzInfo(asyncio.CancelledError()),
            "updated_at",
            1,
            id="updated_first_call_cancel",
        ),
    ],
)
def test_red_03_record_preserves_timezone_cancellation(
    tz_factory: Callable[[], Any], field: str, expected_calls: int
) -> None:
    tz = tz_factory()
    kw = _rec_kw(**{field: datetime(2026, 12, 29, 13, 0, tzinfo=tz)})
    with pytest.raises(asyncio.CancelledError):
        GatewaySavedSearch(**kw)
    assert tz.calls == expected_calls


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        pytest.param("can_reuse", 1, id="can_reuse_int_one"),
        pytest.param("can_enable_alerts", 0, id="can_enable_alerts_int_zero"),
        pytest.param("can_disable_alerts", 1, id="can_disable_alerts_int_one"),
        pytest.param(
            "needs_criteria_correction", 0, id="needs_criteria_correction_int_zero"
        ),
        pytest.param("can_remove", 1, id="can_remove_int_one"),
    ],
)
def test_red_04_actions_rejects_non_bool(field: str, bad: int) -> None:
    kw: dict[str, Any] = {
        "can_reuse": True,
        "can_enable_alerts": True,
        "can_disable_alerts": False,
        "needs_criteria_correction": False,
        "can_remove": True,
        field: bad,
    }
    with pytest.raises(ValueError):
        SavedSearchActions(**kw)


@pytest.mark.parametrize(
    "kw",
    [
        pytest.param({"telegram_user_id": 0, "owner_user_id": OWNER_ID}, id="uid_zero"),
        pytest.param(
            {"telegram_user_id": -1, "owner_user_id": OWNER_ID}, id="uid_negative"
        ),
        pytest.param(
            {"telegram_user_id": 2**63, "owner_user_id": OWNER_ID}, id="uid_at_2_pow_63"
        ),
        pytest.param(
            {"telegram_user_id": True, "owner_user_id": OWNER_ID}, id="uid_bool_true"
        ),
        pytest.param(
            {"telegram_user_id": "5500112233", "owner_user_id": OWNER_ID}, id="uid_str"
        ),
        pytest.param(
            {"telegram_user_id": TELEGRAM_UID, "owner_user_id": _UuidSub(int=1)},
            id="owner_uuid_subclass",
        ),
        pytest.param(
            {"telegram_user_id": TELEGRAM_UID, "owner_user_id": str(OWNER_ID)},
            id="owner_str",
        ),
        pytest.param(
            {
                "telegram_user_id": TELEGRAM_UID,
                "owner_user_id": OWNER_ID,
                "selected_saved_search_id": _UuidSub(int=11),
            },
            id="selected_uuid_subclass",
        ),
        pytest.param(
            {
                "telegram_user_id": TELEGRAM_UID,
                "owner_user_id": OWNER_ID,
                "selected_saved_search_id": str(SEARCH_ID_1),
            },
            id="selected_str",
        ),
    ],
)
def test_red_04_state_rejects_invalid_inputs(kw: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        SavedSearchState(**kw)


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(
            lambda: {"screen": _ForeignEnum.VALUE, "message": "Текст"},
            id="screen_foreign_enum",
        ),
        pytest.param(
            lambda: {"screen": _undeclared(SavedSearchScreen), "message": "Текст"},
            id="screen_undeclared_enum",
        ),
        pytest.param(
            lambda: {"screen": _uninitialized(SavedSearchScreen), "message": "Текст"},
            id="screen_uninitialized_enum",
        ),
        pytest.param(
            lambda: {"screen": "LIST", "message": "Текст"}, id="screen_raw_str"
        ),
        pytest.param(
            lambda: {"screen": Scr.NOT_FOUND, "message": ""}, id="message_empty"
        ),
        pytest.param(
            lambda: {"screen": Scr.NOT_FOUND, "message": " Текст "},
            id="message_untrimmed",
        ),
        pytest.param(
            lambda: {"screen": Scr.NOT_FOUND, "message": "Строка 1\nСтрока 2"},
            id="message_multiline",
        ),
        pytest.param(
            lambda: {"screen": Scr.NOT_FOUND, "message": 123}, id="message_non_str"
        ),
        pytest.param(
            lambda: {"screen": Scr.EMPTY_LIST, "message": "Пусто", "state": object()},
            id="state_foreign_object",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.EMPTY_LIST,
                "message": "Пусто",
                "state": _forge_state("selected_saved_search_id"),
            },
            id="state_forged_missing_optional_slot",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.EMPTY_LIST,
                "message": "Пусто",
                "state": _forge_state(telegram_user_id=0),
            },
            id="state_forged_populated_invalid_uid",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.EMPTY_LIST,
                "message": "Пусто",
                "state": _forge_state(telegram_user_id=True),
            },
            id="state_forged_populated_bool_uid",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.EMPTY_LIST,
                "message": "Пусто",
                "state": _forge_state(owner_user_id=_UuidSub(int=1)),
            },
            id="state_forged_populated_invalid_owner_uuid",
        ),
        pytest.param(
            lambda: _detail_kw(
                state=_forge_state(selected_saved_search_id=_UuidSub(int=11))
            ),
            id="state_forged_populated_invalid_selected_uuid",
        ),
    ],
)
def test_red_05_view_rejects_invalid_header_and_forged_state(
    factory: Callable[[], dict[str, Any]],
) -> None:
    kw = factory()
    with pytest.raises(ValueError):
        SavedSearchView(**kw)


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(
            lambda: {
                "screen": Scr.EMPTY_LIST,
                "message": "Пусто",
                "state": SavedSearchState(TELEGRAM_UID, OWNER_ID),
                "items": [],
            },
            id="empty_list_items_list",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.EMPTY_LIST,
                "message": "Пусто",
                "state": SavedSearchState(TELEGRAM_UID, OWNER_ID),
                "items": _TupleSub(),
            },
            id="empty_list_items_tuple_subclass",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.EMPTY_LIST,
                "message": "Пусто",
                "state": SavedSearchState(TELEGRAM_UID, OWNER_ID),
                "items": (_rec(),),
            },
            id="empty_list_items_non_empty",
        ),
        pytest.param(lambda: _detail_kw(items=[]), id="detail_items_list"),
        pytest.param(lambda: _detail_kw(items=(_rec(),)), id="detail_items_non_empty"),
        pytest.param(
            lambda: {"screen": Scr.NOT_FOUND, "message": "Нет", "items": []},
            id="not_found_items_list",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.REGISTRATION_REQUIRED,
                "message": "Рег",
                "items": [],
            },
            id="reg_required_items_list",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.LEGAL_UPDATE_REQUIRED,
                "message": "Усл",
                "items": [],
            },
            id="legal_required_items_list",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.ERROR,
                "message": "Err",
                "items": [],
                "error_code": Err.UNAVAILABLE,
            },
            id="error_items_list",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.ERROR,
                "message": "Err",
                "items": (_rec(),),
                "error_code": Err.UNAVAILABLE,
            },
            id="error_items_non_empty",
        ),
    ],
)
def test_red_05_view_rejects_non_exact_empty_items_on_non_list(
    factory: Callable[[], dict[str, Any]],
) -> None:
    kw = factory()
    with pytest.raises(ValueError):
        SavedSearchView(**kw)


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(lambda: _list_kw(items=()), id="list_empty_items"),
        pytest.param(
            lambda: _list_kw(
                items=tuple(
                    _rec(
                        saved_search_id=UUID(int=60 + i),
                        criteria=SavedSearchCriteria(keyword_tokens=(f"слово{i}",)),
                    )
                    for i in range(MAX_SAVED_SEARCHES_PER_OWNER + 1)
                )
            ),
            id="list_eleven_items",
        ),
        pytest.param(lambda: _list_kw(items=[_rec()]), id="list_items_list_not_tuple"),
        pytest.param(
            lambda: _list_kw(items=_TupleSub((_rec(),))), id="list_items_tuple_subclass"
        ),
        pytest.param(
            lambda: _list_kw(items=(object(),)), id="list_item_foreign_object"
        ),
        pytest.param(
            lambda: _list_kw(items=(_forge_record("name"),)),
            id="list_item_forged_missing_optional_slot",
        ),
        pytest.param(
            lambda: _list_kw(
                items=(
                    _forge_record(criteria=_forge_criteria(**_price(Decimal("10")))),
                )
            ),
            id="list_item_forged_populated_invalid_criteria",
        ),
        pytest.param(
            lambda: _list_kw(items=(_forge_record(created_at=NON_UTC_TS),)),
            id="list_item_forged_populated_non_utc_ts",
        ),
        pytest.param(
            lambda: _list_kw(
                items=(_forge_record(created_at=UPDATED_AT, updated_at=CREATED_AT),)
            ),
            id="list_item_forged_populated_inverted_ts",
        ),
        pytest.param(
            lambda: _list_kw(items=(_forge_record(name="А" * 81),)),
            id="list_item_forged_populated_invalid_name",
        ),
        pytest.param(
            lambda: _list_kw(items=(_rec(owner_user_id=OTHER_OWNER_ID),)),
            id="list_item_foreign_owner",
        ),
        pytest.param(
            lambda: _list_kw(
                items=(
                    _rec(
                        saved_search_id=SEARCH_ID_1,
                        criteria=SavedSearchCriteria(keyword_tokens=("дрель",)),
                    ),
                    _rec(
                        saved_search_id=SEARCH_ID_1,
                        criteria=SavedSearchCriteria(keyword_tokens=("кран",)),
                    ),
                )
            ),
            id="list_duplicate_saved_search_id",
        ),
        pytest.param(
            lambda: _list_kw(
                items=(
                    _rec(
                        saved_search_id=SEARCH_ID_1,
                        criteria=SavedSearchCriteria(keyword_tokens=("кран", "аренда")),
                        name="А",
                        alerts_enabled=True,
                    ),
                    _rec(
                        saved_search_id=SEARCH_ID_2,
                        criteria=SavedSearchCriteria(keyword_tokens=("аренда", "кран")),
                        name="Б",
                        alerts_enabled=False,
                    ),
                )
            ),
            id="list_canonical_duplicate_reordered_keywords",
        ),
        pytest.param(
            lambda: _list_kw(
                items=(
                    _rec(
                        saved_search_id=SEARCH_ID_1,
                        criteria=SavedSearchCriteria(**_price()),
                    ),
                    _rec(
                        saved_search_id=SEARCH_ID_2,
                        criteria=SavedSearchCriteria(**_price()),
                    ),
                )
            ),
            id="list_canonical_duplicate_unit_only",
        ),
        pytest.param(
            lambda: _list_kw(
                items=(
                    _rec(
                        saved_search_id=SEARCH_ID_1,
                        criteria=SavedSearchCriteria(**_price(Decimal("0.00"))),
                    ),
                    _rec(
                        saved_search_id=SEARCH_ID_2,
                        criteria=SavedSearchCriteria(**_price(Decimal("0.00"))),
                    ),
                )
            ),
            id="list_canonical_duplicate_explicit_zero",
        ),
        pytest.param(
            lambda: _list_kw(
                items=(
                    _rec(saved_search_id=SEARCH_ID_1),
                    _rec(saved_search_id=SEARCH_ID_2),
                )
            ),
            id="list_canonical_duplicate_filterless",
        ),
        pytest.param(lambda: _list_kw(state=None), id="list_missing_state"),
        pytest.param(
            lambda: _list_kw(
                state=SavedSearchState(TELEGRAM_UID, OWNER_ID, SEARCH_ID_1)
            ),
            id="list_state_with_selection",
        ),
        pytest.param(lambda: _list_kw(selected=_rec()), id="list_with_selected"),
        pytest.param(lambda: _list_kw(actions=_acts(_rec())), id="list_with_actions"),
        pytest.param(
            lambda: _list_kw(error_code=Err.UNAVAILABLE), id="list_with_error_code"
        ),
    ],
)
def test_red_05_view_list_rejects_invalid_collections_and_forged_records(
    factory: Callable[[], dict[str, Any]],
) -> None:
    kw = factory()
    with pytest.raises(ValueError):
        SavedSearchView(**kw)


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(lambda: _detail_kw(selected=None), id="detail_missing_selected"),
        pytest.param(
            lambda: _detail_kw(selected=_forge_record("name")),
            id="detail_selected_forged_missing_slot",
        ),
        pytest.param(
            lambda: _detail_kw(
                selected=_forge_record(
                    criteria=_forge_criteria(**_price(Decimal("10")))
                )
            ),
            id="detail_selected_forged_populated_invalid_criteria",
        ),
        pytest.param(
            lambda: _detail_kw(selected=_forge_record(created_at=NON_UTC_TS)),
            id="detail_selected_forged_populated_non_utc_ts",
        ),
        pytest.param(
            lambda: _detail_kw(
                selected=_forge_record(created_at=UPDATED_AT, updated_at=CREATED_AT)
            ),
            id="detail_selected_forged_populated_inverted_ts",
        ),
        pytest.param(lambda: _detail_kw(actions=None), id="detail_missing_actions"),
        pytest.param(
            lambda: _detail_kw(actions=_forge_actions("can_remove")),
            id="detail_actions_forged_missing_slot",
        ),
        pytest.param(
            lambda: _detail_kw(
                actions=_forge_actions(
                    can_reuse=1,
                    can_enable_alerts=1,
                    can_disable_alerts=0,
                    needs_criteria_correction=0,
                    can_remove=1,
                )
            ),
            id="detail_actions_forged_populated_int_bools",
        ),
        pytest.param(
            lambda: _detail_kw(
                _rec(alerts_enabled=True),
                actions=SavedSearchActions(True, True, True, False, True),
            ),
            id="detail_wrong_actions_valid_on",
        ),
        pytest.param(
            lambda: _detail_kw(
                _rec(alerts_enabled=False),
                actions=SavedSearchActions(True, False, False, False, True),
            ),
            id="detail_wrong_actions_valid_off",
        ),
        pytest.param(
            lambda: _detail_kw(
                _inv(alerts=True),
                actions=SavedSearchActions(True, False, True, True, True),
            ),
            id="detail_wrong_actions_invalidated_on_allows_reuse",
        ),
        pytest.param(
            lambda: _detail_kw(
                _inv(alerts=True),
                actions=SavedSearchActions(False, True, True, True, True),
            ),
            id="detail_wrong_actions_invalidated_on_allows_enable",
        ),
        pytest.param(
            lambda: _detail_kw(
                _inv(alerts=True),
                actions=SavedSearchActions(False, False, False, True, True),
            ),
            id="detail_wrong_actions_invalidated_on_blocks_disable",
        ),
        pytest.param(
            lambda: _detail_kw(
                _inv(alerts=False, label=None),
                actions=SavedSearchActions(False, False, True, True, True),
            ),
            id="detail_wrong_actions_invalidated_off_allows_disable",
        ),
        pytest.param(
            lambda: _detail_kw(
                _rec(), actions=SavedSearchActions(True, True, False, False, False)
            ),
            id="detail_wrong_actions_can_remove_false",
        ),
        pytest.param(lambda: _detail_kw(state=None), id="detail_missing_state"),
        pytest.param(
            lambda: _detail_kw(
                state=SavedSearchState(TELEGRAM_UID, OTHER_OWNER_ID, SEARCH_ID_1)
            ),
            id="detail_state_wrong_owner",
        ),
        pytest.param(
            lambda: _detail_kw(
                state=SavedSearchState(TELEGRAM_UID, OWNER_ID, SEARCH_ID_2)
            ),
            id="detail_state_wrong_selected_id",
        ),
        pytest.param(
            lambda: _detail_kw(state=SavedSearchState(TELEGRAM_UID, OWNER_ID)),
            id="detail_state_missing_selected_id",
        ),
        pytest.param(
            lambda: _detail_kw(error_code=Err.UNAVAILABLE), id="detail_with_error_code"
        ),
    ],
)
def test_red_05_view_detail_rejects_forged_records_and_wrong_actions(
    factory: Callable[[], dict[str, Any]],
) -> None:
    kw = factory()
    with pytest.raises(ValueError):
        SavedSearchView(**kw)


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(
            lambda: {"screen": Scr.EMPTY_LIST, "message": "Пусто", "state": None},
            id="empty_list_missing_state",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.EMPTY_LIST,
                "message": "Пусто",
                "state": SavedSearchState(TELEGRAM_UID, OWNER_ID, SEARCH_ID_1),
            },
            id="empty_list_state_with_selection",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.EMPTY_LIST,
                "message": "Пусто",
                "state": SavedSearchState(TELEGRAM_UID, OWNER_ID),
                "selected": _rec(),
            },
            id="empty_list_with_selected",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.EMPTY_LIST,
                "message": "Пусто",
                "state": SavedSearchState(TELEGRAM_UID, OWNER_ID),
                "actions": _acts(_rec()),
            },
            id="empty_list_with_actions",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.EMPTY_LIST,
                "message": "Пусто",
                "state": SavedSearchState(TELEGRAM_UID, OWNER_ID),
                "error_code": Err.UNAVAILABLE,
            },
            id="empty_list_with_error_code",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.REGISTRATION_REQUIRED,
                "message": "Рег",
                "state": SavedSearchState(TELEGRAM_UID, OWNER_ID),
            },
            id="reg_required_with_state",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.REGISTRATION_REQUIRED,
                "message": "Рег",
                "error_code": Err.UNREGISTERED,
            },
            id="reg_required_with_error_code",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.LEGAL_UPDATE_REQUIRED,
                "message": "Усл",
                "state": SavedSearchState(TELEGRAM_UID, OWNER_ID),
            },
            id="legal_required_with_state",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.LEGAL_UPDATE_REQUIRED,
                "message": "Усл",
                "error_code": Err.LEGAL_RECORDS_REQUIRED,
            },
            id="legal_required_with_error_code",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.NOT_FOUND,
                "message": "Нет",
                "state": SavedSearchState(TELEGRAM_UID, OWNER_ID, SEARCH_ID_1),
            },
            id="not_found_with_selected_id_in_state",
        ),
        pytest.param(
            lambda: {"screen": Scr.NOT_FOUND, "message": "Нет", "selected": _rec()},
            id="not_found_with_selected_record",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.NOT_FOUND,
                "message": "Нет",
                "error_code": Err.NOT_FOUND,
            },
            id="not_found_with_error_code",
        ),
        pytest.param(
            lambda: {"screen": Scr.ERROR, "message": "Err", "error_code": None},
            id="error_missing_code",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.ERROR,
                "message": "Err",
                "error_code": _ForeignEnum.VALUE,
            },
            id="error_foreign_code_enum",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.ERROR,
                "message": "Err",
                "error_code": _undeclared(Err),
            },
            id="error_undeclared_code_enum",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.ERROR,
                "message": "Err",
                "error_code": _uninitialized(Err),
            },
            id="error_uninitialized_code_enum",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.ERROR,
                "message": "Err",
                "selected": _rec(),
                "error_code": Err.UNAVAILABLE,
            },
            id="error_with_selected",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.ERROR,
                "message": "Err",
                "actions": _acts(_rec()),
                "error_code": Err.UNAVAILABLE,
            },
            id="error_with_actions",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.ERROR,
                "message": "Err",
                "state": SavedSearchState(TELEGRAM_UID, OWNER_ID),
                "error_code": Err.ACTOR_MISMATCH,
            },
            id="error_terminal_actor_mismatch_retains_state",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.ERROR,
                "message": "Err",
                "state": SavedSearchState(TELEGRAM_UID, OWNER_ID),
                "error_code": Err.FORBIDDEN,
            },
            id="error_terminal_forbidden_retains_state",
        ),
    ],
)
def test_red_05_view_other_screens_reject_invalid_fields(
    factory: Callable[[], dict[str, Any]],
) -> None:
    kw = factory()
    with pytest.raises(ValueError):
        SavedSearchView(**kw)


def _non_list_base(screen: Scr) -> dict[str, Any]:
    if screen is Scr.DETAIL:
        return _detail_kw()
    if screen is Scr.EMPTY_LIST:
        return {
            "screen": Scr.EMPTY_LIST,
            "message": "Пусто",
            "state": SavedSearchState(TELEGRAM_UID, OWNER_ID),
        }
    if screen is Scr.ERROR:
        return {
            "screen": Scr.ERROR,
            "message": "Err",
            "error_code": Err.UNAVAILABLE,
        }
    return {"screen": screen, "message": "Текст"}


@pytest.mark.parametrize(
    ("screen", "items_factory"),
    [
        pytest.param(Scr.EMPTY_LIST, lambda: None, id="empty_list_items_none"),
        pytest.param(Scr.DETAIL, lambda: None, id="detail_items_none"),
        pytest.param(Scr.DETAIL, lambda: _TupleSub(), id="detail_items_tuple_subclass"),
        pytest.param(Scr.NOT_FOUND, lambda: None, id="not_found_items_none"),
        pytest.param(
            Scr.NOT_FOUND, lambda: _TupleSub(), id="not_found_items_tuple_subclass"
        ),
        pytest.param(Scr.NOT_FOUND, lambda: (_rec(),), id="not_found_items_non_empty"),
        pytest.param(
            Scr.REGISTRATION_REQUIRED, lambda: None, id="reg_required_items_none"
        ),
        pytest.param(
            Scr.REGISTRATION_REQUIRED,
            lambda: _TupleSub(),
            id="reg_required_items_tuple_subclass",
        ),
        pytest.param(
            Scr.REGISTRATION_REQUIRED,
            lambda: (_rec(),),
            id="reg_required_items_non_empty",
        ),
        pytest.param(
            Scr.LEGAL_UPDATE_REQUIRED, lambda: None, id="legal_required_items_none"
        ),
        pytest.param(
            Scr.LEGAL_UPDATE_REQUIRED,
            lambda: _TupleSub(),
            id="legal_required_items_tuple_subclass",
        ),
        pytest.param(
            Scr.LEGAL_UPDATE_REQUIRED,
            lambda: (_rec(),),
            id="legal_required_items_non_empty",
        ),
        pytest.param(Scr.ERROR, lambda: None, id="error_items_none"),
        pytest.param(Scr.ERROR, lambda: _TupleSub(), id="error_items_tuple_subclass"),
    ],
)
def test_red_05_view_missing_non_list_invalid_empty_items(
    screen: Scr, items_factory: Callable[[], Any]
) -> None:
    kw = _non_list_base(screen)
    kw["items"] = items_factory()
    with pytest.raises(ValueError):
        SavedSearchView(**kw)


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(
            lambda: {
                "screen": Scr.REGISTRATION_REQUIRED,
                "message": "Рег",
                "selected": _rec(),
            },
            id="reg_required_with_selected",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.REGISTRATION_REQUIRED,
                "message": "Рег",
                "actions": _acts(_rec()),
            },
            id="reg_required_with_actions",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.LEGAL_UPDATE_REQUIRED,
                "message": "Усл",
                "selected": _rec(),
            },
            id="legal_required_with_selected",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.LEGAL_UPDATE_REQUIRED,
                "message": "Усл",
                "actions": _acts(_rec()),
            },
            id="legal_required_with_actions",
        ),
        pytest.param(
            lambda: {
                "screen": Scr.NOT_FOUND,
                "message": "Нет",
                "actions": _acts(_rec()),
            },
            id="not_found_with_actions",
        ),
    ],
)
def test_red_05_view_missing_forbidden_fields_on_prereq_and_not_found(
    factory: Callable[[], dict[str, Any]],
) -> None:
    kw = factory()
    with pytest.raises(ValueError):
        SavedSearchView(**kw)


def _forged_tz_view(screen: Scr, tz: tzinfo) -> tuple[dict[str, Any], Any]:
    rec = _forge_record(created_at=datetime(2026, 12, 29, 12, 0, tzinfo=tz))
    kw = _list_kw(items=(rec,)) if screen is Scr.LIST else _detail_kw(rec)
    return kw, tz


@pytest.mark.parametrize(
    ("factory", "min_calls", "secret"),
    [
        pytest.param(
            lambda: _forged_tz_view(
                Scr.LIST, _RaisingOffsetTzInfo(RuntimeError("nested-list-secret"))
            ),
            1,
            "nested-list-secret",
            id="list_item_forged_raising_tz",
        ),
        pytest.param(
            lambda: _forged_tz_view(Scr.LIST, _ChangingOffsetTzInfo()),
            2,
            None,
            id="list_item_forged_changing_tz",
        ),
        pytest.param(
            lambda: _forged_tz_view(
                Scr.DETAIL, _RaisingOffsetTzInfo(RuntimeError("nested-detail-secret"))
            ),
            1,
            "nested-detail-secret",
            id="detail_selected_forged_raising_tz",
        ),
        pytest.param(
            lambda: _forged_tz_view(Scr.DETAIL, _ChangingOffsetTzInfo()),
            2,
            None,
            id="detail_selected_forged_changing_tz",
        ),
        pytest.param(
            lambda: (_detail_kw(_forge_record(name="А" * 81)), None),
            None,
            None,
            id="detail_selected_forged_populated_invalid_name",
        ),
    ],
)
def test_red_05_view_forged_nested_stateful_timestamps_and_detail_name(
    factory: Callable[[], tuple[dict[str, Any], Any]],
    min_calls: int | None,
    secret: str | None,
) -> None:
    kw, tracked = factory()
    with pytest.raises(ValueError) as exc:
        SavedSearchView(**kw)
    assert type(exc.value) is ValueError and exc.value.__cause__ is None
    if min_calls is not None:
        assert tracked.calls >= min_calls
    if secret is not None:
        assert secret not in str(exc.value) and secret not in repr(exc.value)


@pytest.mark.parametrize(
    "screen",
    [
        pytest.param(Scr.LIST, id="list_item_forged_tz_cancel"),
        pytest.param(Scr.DETAIL, id="detail_selected_forged_tz_cancel"),
    ],
)
def test_red_05_view_forged_nested_timezone_cancellation(screen: Scr) -> None:
    kw, tz = _forged_tz_view(screen, _RaisingOffsetTzInfo(asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        SavedSearchView(**kw)
    assert tz.calls == 1


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(
            lambda: _detail_kw(
                _rec(alerts_enabled=False),
                actions=SavedSearchActions(True, True, False, True, True),
            ),
            id="valid_off_needs_correction_true",
        ),
        pytest.param(
            lambda: _detail_kw(
                _inv(alerts=True),
                actions=SavedSearchActions(False, False, True, False, True),
            ),
            id="invalidated_on_needs_correction_false",
        ),
        pytest.param(
            lambda: _detail_kw(
                _rec(alerts_enabled=True),
                actions=SavedSearchActions(False, False, True, False, True),
            ),
            id="valid_on_blocks_reuse",
        ),
        pytest.param(
            lambda: _detail_kw(
                _rec(alerts_enabled=True),
                actions=SavedSearchActions(True, False, False, False, True),
            ),
            id="valid_on_blocks_disable",
        ),
        pytest.param(
            lambda: _detail_kw(
                _rec(alerts_enabled=False),
                actions=SavedSearchActions(True, True, True, False, True),
            ),
            id="valid_off_allows_disable",
        ),
        pytest.param(
            lambda: _detail_kw(
                _inv(alerts=False, label=None),
                actions=SavedSearchActions(False, True, False, True, True),
            ),
            id="invalidated_off_allows_enable",
        ),
    ],
)
def test_red_05_view_detail_remaining_action_flag_mismatches(
    factory: Callable[[], dict[str, Any]],
) -> None:
    kw = factory()
    with pytest.raises(ValueError):
        SavedSearchView(**kw)


class _DelayedFailureTzInfo(tzinfo):
    def __init__(self, error: BaseException) -> None:
        self._error = error
        self.calls = 0

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        self.calls += 1
        if self.calls >= 3:
            raise self._error
        return timedelta(0)

    def dst(self, dt: datetime | None) -> timedelta | None:
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str | None:
        return "DELAYED_FAIL"


class _DelayedDriftTzInfo(tzinfo):
    def __init__(self) -> None:
        self.calls = 0

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        self.calls += 1
        return timedelta(0) if self.calls <= 2 else timedelta(hours=1)

    def dst(self, dt: datetime | None) -> timedelta | None:
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str | None:
        return "DELAYED_DRIFT"


class _ViewSub(SavedSearchView):
    pass


type _StatefulTz = (
    _RaisingOffsetTzInfo
    | _StatefulSecondCallTzInfo
    | _ChangingOffsetTzInfo
    | _DelayedFailureTzInfo
    | _DelayedDriftTzInfo
)


def _ts_for_field(field: str, tz: tzinfo) -> datetime:
    hour = 12 if field == "created_at" else 13
    return datetime(2026, 12, 29, hour, 0, tzinfo=tz)


def _nested_ts_case(
    screen: Scr, field: str, ts: datetime
) -> tuple[GatewaySavedSearch, dict[str, Any]]:
    rec = _forge_record(**{field: ts})
    kw = _list_kw(items=(rec,)) if screen is Scr.LIST else _detail_kw(rec)
    return rec, kw


@pytest.mark.parametrize(
    ("screen", "field", "tz_factory", "expected_calls", "secret"),
    [
        pytest.param(
            Scr.LIST,
            "created_at",
            lambda: timezone(timedelta(0), "nested-zero"),
            None,
            None,
            id="list_created_named_zero",
        ),
        pytest.param(
            Scr.LIST,
            "created_at",
            lambda: _DelayedFailureTzInfo(RuntimeError("delayed-nested-secret")),
            2,
            "delayed-nested-secret",
            id="list_created_delayed_failure",
        ),
        pytest.param(
            Scr.LIST,
            "created_at",
            lambda: _DelayedDriftTzInfo(),
            2,
            None,
            id="list_created_delayed_drift",
        ),
        pytest.param(
            Scr.LIST,
            "updated_at",
            lambda: timezone(timedelta(0), "nested-zero"),
            None,
            None,
            id="list_updated_named_zero",
        ),
        pytest.param(
            Scr.LIST,
            "updated_at",
            lambda: _DelayedFailureTzInfo(RuntimeError("delayed-nested-secret")),
            2,
            "delayed-nested-secret",
            id="list_updated_delayed_failure",
        ),
        pytest.param(
            Scr.LIST,
            "updated_at",
            lambda: _DelayedDriftTzInfo(),
            2,
            None,
            id="list_updated_delayed_drift",
        ),
        pytest.param(
            Scr.DETAIL,
            "created_at",
            lambda: timezone(timedelta(0), "nested-zero"),
            None,
            None,
            id="detail_created_named_zero",
        ),
        pytest.param(
            Scr.DETAIL,
            "created_at",
            lambda: _DelayedFailureTzInfo(RuntimeError("delayed-nested-secret")),
            2,
            "delayed-nested-secret",
            id="detail_created_delayed_failure",
        ),
        pytest.param(
            Scr.DETAIL,
            "created_at",
            lambda: _DelayedDriftTzInfo(),
            2,
            None,
            id="detail_created_delayed_drift",
        ),
        pytest.param(
            Scr.DETAIL,
            "updated_at",
            lambda: timezone(timedelta(0), "nested-zero"),
            None,
            None,
            id="detail_updated_named_zero",
        ),
        pytest.param(
            Scr.DETAIL,
            "updated_at",
            lambda: _DelayedFailureTzInfo(RuntimeError("delayed-nested-secret")),
            2,
            "delayed-nested-secret",
            id="detail_updated_delayed_failure",
        ),
        pytest.param(
            Scr.DETAIL,
            "updated_at",
            lambda: _DelayedDriftTzInfo(),
            2,
            None,
            id="detail_updated_delayed_drift",
        ),
    ],
)
def test_sav13a_07_view_rejects_nested_noncanonical_utc_timestamps(
    screen: Scr,
    field: str,
    tz_factory: Callable[[], tzinfo],
    expected_calls: int | None,
    secret: str | None,
) -> None:
    tz = tz_factory()
    assert tz is not UTC
    original_ts = _ts_for_field(field, tz)
    rec, kw = _nested_ts_case(screen, field, original_ts)
    if isinstance(tz, (_DelayedFailureTzInfo, _DelayedDriftTzInfo)):
        assert tz.calls == 0
    with pytest.raises(ValueError) as exc:
        SavedSearchView(**kw)
    assert type(exc.value) is ValueError and exc.value.__cause__ is None
    assert getattr(rec, field) is original_ts
    assert original_ts.tzinfo is tz
    if expected_calls is not None and isinstance(
        tz, (_DelayedFailureTzInfo, _DelayedDriftTzInfo)
    ):
        assert tz.calls == expected_calls
    if secret is not None:
        assert secret not in str(exc.value) and secret not in repr(exc.value)


@pytest.mark.parametrize(
    ("target", "field", "tz_factory", "expected_calls", "secret"),
    [
        pytest.param(
            None,
            "created_at",
            lambda: _RaisingOffsetTzInfo(RuntimeError("exact-standalone-secret")),
            1,
            "exact-standalone-secret",
            id="standalone_raising_runtime_error",
        ),
        pytest.param(
            None,
            "created_at",
            lambda: _RaisingOffsetTzInfo(ValueError("exact-val-secret")),
            1,
            "exact-val-secret",
            id="standalone_raising_value_error",
        ),
        pytest.param(
            None,
            "created_at",
            lambda: _StatefulSecondCallTzInfo(RuntimeError("exact-second-secret")),
            2,
            "exact-second-secret",
            id="standalone_second_call_raising",
        ),
        pytest.param(
            None,
            "created_at",
            lambda: _ChangingOffsetTzInfo(),
            2,
            None,
            id="standalone_changing_offset",
        ),
        pytest.param(
            None,
            "updated_at",
            lambda: _ChangingOffsetTzInfo(),
            2,
            None,
            id="standalone_updated_changing_offset",
        ),
        pytest.param(
            Scr.LIST,
            "created_at",
            lambda: _RaisingOffsetTzInfo(RuntimeError("exact-list-secret")),
            1,
            "exact-list-secret",
            id="list_forged_raising_tz",
        ),
        pytest.param(
            Scr.LIST,
            "created_at",
            lambda: _ChangingOffsetTzInfo(),
            2,
            None,
            id="list_forged_changing_tz",
        ),
        pytest.param(
            Scr.LIST,
            "updated_at",
            lambda: _StatefulSecondCallTzInfo(RuntimeError("exact-list-upd-secret")),
            2,
            "exact-list-upd-secret",
            id="list_forged_updated_second_call_raising",
        ),
        pytest.param(
            Scr.DETAIL,
            "created_at",
            lambda: _RaisingOffsetTzInfo(RuntimeError("exact-detail-secret")),
            1,
            "exact-detail-secret",
            id="detail_forged_raising_tz",
        ),
        pytest.param(
            Scr.DETAIL,
            "created_at",
            lambda: _ChangingOffsetTzInfo(),
            2,
            None,
            id="detail_forged_changing_tz",
        ),
        pytest.param(
            Scr.DETAIL,
            "updated_at",
            lambda: _ChangingOffsetTzInfo(),
            2,
            None,
            id="detail_forged_updated_changing_tz",
        ),
    ],
)
def test_sav13a_08_exact_timezone_callback_counts(
    target: Scr | None,
    field: str,
    tz_factory: Callable[[], _StatefulTz],
    expected_calls: int,
    secret: str | None,
) -> None:
    tz = tz_factory()
    ts = _ts_for_field(field, tz)
    assert tz.calls == 0
    if target is None:
        kw = _rec_kw(**{field: ts})
        with pytest.raises(ValueError) as exc:
            GatewaySavedSearch(**kw)
    else:
        _, kw = _nested_ts_case(target, field, ts)
        with pytest.raises(ValueError) as exc:
            SavedSearchView(**kw)
    assert type(exc.value) is ValueError and exc.value.__cause__ is None
    assert tz.calls == expected_calls
    if secret is not None:
        assert secret not in str(exc.value) and secret not in repr(exc.value)


def test_sav13a_existing_view_subclass_rejected() -> None:
    with pytest.raises(ValueError):
        _ViewSub(Scr.NOT_FOUND, "Не найден")


@pytest.mark.parametrize(
    ("alerts", "label"),
    [
        pytest.param(
            True, "Железногорск, Красноярский край", id="invalidated_on_with_label"
        ),
        pytest.param(True, None, id="invalidated_on_without_label"),
        pytest.param(
            False, "Железногорск, Курская область", id="invalidated_off_with_label"
        ),
        pytest.param(False, None, id="invalidated_off_without_label"),
    ],
)
def test_sav13a_existing_invalidated_alerts_preference_preserved(
    alerts: bool, label: str | None
) -> None:
    rec = _inv(alerts=alerts, label=label)
    assert rec.validity is INVALIDATED
    assert rec.alerts_enabled is alerts
    assert rec.city_label == label
    list_view = SavedSearchView(**_list_kw(items=(rec,)))
    assert list_view.items[0].alerts_enabled is alerts
    assert list_view.items[0].validity is INVALIDATED
    detail_view = SavedSearchView(**_detail_kw(rec))
    assert detail_view.selected is rec and detail_view.actions is not None
    assert detail_view.selected.alerts_enabled is alerts
    assert detail_view.actions.can_disable_alerts is alerts
    assert detail_view.actions.can_enable_alerts is False
    assert detail_view.actions.can_reuse is False
    assert detail_view.actions.needs_criteria_correction is True
    assert detail_view.actions.can_remove is True
