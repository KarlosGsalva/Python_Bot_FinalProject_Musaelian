"""Gateway search interaction with fresh, actor-scoped Marketplace reads."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest

from telegram_gateway.discovery.application.search import (
    Navigation,
    SearchInteraction,
    SearchState,
)
from telegram_gateway.discovery.domain.criteria import SearchDraft, SearchSort
from telegram_gateway.discovery.domain.results import SearchItem, SearchPage
from telegram_gateway.identity.contract import (
    GatewayContractError,
    GatewayTelegramActor,
)
from telegram_gateway.identity.contract import (
    GatewayContractErrorCode as Error,
)
from telegram_gateway.listings.draft_values import (
    GatewayCurrency as Currency,
)
from telegram_gateway.listings.draft_values import (
    GatewayListingCategory as Category,
)
from telegram_gateway.listings.draft_values import (
    GatewayRentalPeriodUnit as Unit,
)

ACTOR = GatewayTelegramActor(1)
EMPTY = SearchPage(())
BROWSE = SearchDraft(telegram_user_id=1)
COMBINED = replace(
    BROWSE,
    keyword="Ёлка %_",
    city_id=UUID(int=42),
    latitude=Decimal("0"),
    longitude=Decimal("-13.456789"),
    radius_km=10,
    currency=Currency.RUB,
    period_unit=Unit.DAY,
    min_price=Decimal("0.00"),
    max_price=Decimal("15.50"),
    sort=SearchSort.DISTANCE_ASC,
    limit=1,
)
ITEM = SearchItem(
    listing_id=UUID(int=100),
    title="Ёлка %_",
    category=Category.EVENTS_PARTY,
    amount=Decimal("0.00"),
    currency=Currency.RUB,
    period_unit=Unit.DAY,
    city_label="Киров, Кировская область",
    photo_count=0,
    created_at=datetime(2026, 1, 1, tzinfo=UTC),
    distance_bucket_km=5,
)
FIRST = SearchPage((ITEM,), next_offset=1)


def test_search_item_accepts_inclusive_summary_limits() -> None:
    shortest = replace(ITEM, title="Лот", city_label="А", photo_count=0)
    longest = replace(
        ITEM,
        title="Я" * 120,
        city_label="А" * 100 + ", " + "Б" * 120,
        photo_count=10,
    )
    assert shortest.valid_for(COMBINED)
    assert longest.valid_for(COMBINED)


@pytest.mark.parametrize(
    "item",
    [
        replace(ITEM, title="Я" * 2),
        replace(ITEM, title="Я" * 121),
        replace(ITEM, title=" Лот"),
        replace(ITEM, title=cast(str, None)),
        replace(ITEM, city_label=""),
        replace(ITEM, city_label="А" * 223),
        replace(ITEM, city_label="Киров "),
        replace(ITEM, city_label="Город\nРегион"),
        replace(ITEM, city_label=cast(str, None)),
        replace(ITEM, photo_count=-1),
        replace(ITEM, photo_count=True),
        replace(ITEM, created_at=cast(datetime, None)),
        replace(
            ITEM, created_at=ITEM.created_at.astimezone(timezone(timedelta(hours=3)))
        ),
    ],
)
def test_search_item_rejects_invalid_summary_fields(item: SearchItem) -> None:
    assert item.valid_for(COMBINED) is False


class FakeMarketplace:
    def __init__(self, *responses: SearchPage | Error) -> None:
        self.responses = iter(responses)
        self.calls: list[tuple[GatewayTelegramActor, SearchDraft, int]] = []

    async def search(
        self, actor: GatewayTelegramActor, draft: SearchDraft, offset: int
    ) -> SearchPage:
        self.calls.append((actor, draft, offset))
        response = next(self.responses)
        if isinstance(response, Error):
            raise GatewayContractError(response, correlation_id="internal")
        return response


def test_combined_search_keeps_every_filter_on_next_back_and_empty() -> None:
    market = FakeMarketplace(FIRST, EMPTY, FIRST)
    service = SearchInteraction(market)
    first = asyncio.run(service.submit(ACTOR, COMBINED))
    assert first.items == (ITEM,)
    assert first.state == SearchState(COMBINED, 0, True)
    assert first.state is not None
    changed = GatewayTelegramActor(1, "newname")
    empty = asyncio.run(service.navigate(changed, first.state, Navigation.NEXT))
    assert empty.state == SearchState(COMBINED, 1, False)
    assert empty.state is not None
    assert empty.items == () and empty.error is None
    assert "не найдено" in empty.message
    back = asyncio.run(service.navigate(ACTOR, empty.state, Navigation.BACK))
    assert back == first
    assert market.calls == [
        (ACTOR, COMBINED, 0),
        (changed, COMBINED, 1),
        (ACTOR, COMBINED, 0),
    ]
    for secret in ("Ёлка", "-13.456789", str(COMBINED.city_id)):
        assert (
            secret
            not in repr(first) + repr(COMBINED) + repr(empty.state) + empty.message
        )


def test_editing_requires_fresh_first_page_and_reset_and_cancel_clear_center() -> None:
    market = FakeMarketplace(EMPTY, EMPTY, EMPTY, EMPTY)
    service = SearchInteraction(market)
    state = SearchState(COMBINED, 5, True)
    for draft in (
        replace(state.draft, keyword="Дом"),
        replace(state.draft, sort=SearchSort.PRICE_DESC),
        replace(state.draft, limit=20),
    ):
        result = asyncio.run(service.submit(ACTOR, draft))
        assert result.state == SearchState(draft)
        assert market.calls[-1] == (ACTOR, draft, 0)
    reset = service.start(ACTOR)
    assert reset.state == SearchState(BROWSE)
    assert reset.state is not None
    assert reset.state.draft.limit == 5 and reset.state.draft.sort is SearchSort.NEWEST
    assert asyncio.run(service.submit(ACTOR, reset.state.draft)).error is None
    assert market.calls[-1] == (ACTOR, BROWSE, 0)
    assert service.cancel().state is None


@pytest.mark.parametrize(
    "draft,hint",
    [
        (replace(COMBINED, keyword=text), "слов")
        for text in (
            "",
            " ",
            "я",
            "ab\n",
            "а\u2028",
            "a\ud800",
            "ß" * 51,
            "я " * 9,
            " " * 255 + "да",
        )
    ]
    + [
        (replace(COMBINED, city_id=cast(UUID, "city")), "город"),
        (replace(COMBINED, latitude=None), "координат"),
        (replace(COMBINED, longitude=None), "координат"),
        (replace(COMBINED, longitude=Decimal("180.000001")), "координат"),
        (replace(COMBINED, latitude=Decimal("-90.000001")), "координат"),
        (replace(COMBINED, latitude=Decimal("1.0000000")), "координат"),
        (replace(COMBINED, longitude=cast(Decimal, 0.1)), "координат"),
        (replace(COMBINED, radius_km=None), "радиус"),
        (replace(COMBINED, radius_km=2), "радиус"),
        (replace(COMBINED, radius_km=True), "радиус"),
        (replace(BROWSE, radius_km=10), "координат"),
        (replace(BROWSE, sort=SearchSort.DISTANCE_ASC), "радиус"),
        (replace(BROWSE, sort=SearchSort.PRICE_ASC), "валют"),
        (replace(BROWSE, currency=Currency.RUB), "валют"),
        (replace(BROWSE, max_price=Decimal(0)), "валют"),
        (replace(COMBINED, min_price=Decimal("15.51")), "цен"),
        (replace(COMBINED, min_price=Decimal("0.001")), "цен"),
        (replace(COMBINED, min_price=Decimal("-1")), "цен"),
        (replace(COMBINED, min_price=Decimal("NaN")), "цен"),
        (replace(COMBINED, max_price=Decimal("Infinity")), "цен"),
        (replace(COMBINED, max_price=Decimal("1e16")), "цен"),
        (replace(COMBINED, max_price=cast(Decimal, False)), "цен"),
        (replace(COMBINED, limit=True), "страниц"),
        (replace(COMBINED, limit=21), "страниц"),
        (replace(COMBINED, sort=cast(SearchSort, "NEWEST")), "сортиров"),
    ],
)
def test_invalid_filters_are_correctable_without_broadening(
    draft: SearchDraft, hint: str
) -> None:
    market = FakeMarketplace()
    view = asyncio.run(SearchInteraction(market).submit(ACTOR, draft))
    assert view.error is Error.VALIDATION_ERROR
    assert hint in view.message.lower()
    assert view.state is not None and view.state.draft is draft
    assert view.items == () and not market.calls


@pytest.mark.parametrize(
    "draft",
    [
        replace(BROWSE, city_id=COMBINED.city_id),
        replace(BROWSE, keyword="ß"),
        replace(COMBINED, latitude=Decimal(90), longitude=Decimal(-180), city_id=None),
        replace(COMBINED, min_price=None, max_price=Decimal(0)),
        replace(COMBINED, max_price=None, sort=SearchSort.PRICE_ASC),
        replace(COMBINED, min_price=None, max_price=None, sort=SearchSort.PRICE_DESC),
    ],
)
def test_valid_combinations_reach_marketplace(draft: SearchDraft) -> None:
    market = FakeMarketplace(EMPTY)
    result = asyncio.run(SearchInteraction(market).submit(ACTOR, draft))
    assert result.error is None
    assert market.calls == [(ACTOR, draft, 0)]


@pytest.mark.parametrize(
    "error,hint",
    [
        (Error.VALIDATION_ERROR, "фильтр"),
        (Error.UNREGISTERED, "регистрац"),
        (Error.LEGAL_RECORDS_REQUIRED, "услови"),
        (Error.FORBIDDEN, "доступ"),
        (Error.RATE_LIMITED, "часто"),
        (Error.UNAVAILABLE, "позже"),
        (Error.INVALID_RESPONSE, "позже"),
        (Error.UNAUTHORIZED_SERVICE, "позже"),
    ],
)
def test_failure_never_reuses_results_and_retry_rechecks_page(
    error: Error, hint: str
) -> None:
    market = FakeMarketplace(FIRST, error, EMPTY)
    service = SearchInteraction(market)
    first = asyncio.run(service.submit(ACTOR, COMBINED))
    assert first.state is not None
    failed = asyncio.run(service.navigate(ACTOR, first.state, Navigation.NEXT))
    assert failed.items == () and failed.error is error
    assert hint in failed.message.lower()
    assert "internal" not in repr(failed)
    assert failed.state == SearchState(COMBINED, 1)
    assert failed.state is not None
    retry = asyncio.run(service.navigate(ACTOR, failed.state, Navigation.RETRY))
    assert retry.error is None and "не найдено" in retry.message
    assert market.calls == [
        (ACTOR, COMBINED, 0),
        (ACTOR, COMBINED, 1),
        (ACTOR, COMBINED, 1),
    ]


@pytest.mark.parametrize(
    "actor", [GatewayTelegramActor(2), cast(GatewayTelegramActor, 1)]
)
def test_wrong_actor_receives_no_state(actor: GatewayTelegramActor) -> None:
    market = FakeMarketplace()
    service = SearchInteraction(market)
    for result in (
        asyncio.run(service.submit(actor, COMBINED)),
        asyncio.run(
            service.navigate(actor, SearchState(COMBINED, 0, True), Navigation.NEXT)
        ),
    ):
        assert result.state is None and result.items == ()
        assert result.error is Error.ACTOR_MISMATCH
    assert not market.calls


@pytest.mark.parametrize(
    "state,action",
    [
        (SearchState(BROWSE), Navigation.NEXT),
        (SearchState(BROWSE), Navigation.BACK),
        (SearchState(BROWSE), cast(Navigation, "NEXT")),
        (SearchState(COMBINED, 999, True), Navigation.NEXT),
        (SearchState(COMBINED, -1), Navigation.RETRY),
        (SearchState(COMBINED, True), Navigation.RETRY),
        (SearchState(COMBINED, 1000), Navigation.RETRY),
        (SearchState(BROWSE, 0, cast(bool, 1)), Navigation.NEXT),
    ],
)
def test_reject_invalid_navigation(state: SearchState, action: Navigation) -> None:
    market = FakeMarketplace()
    view = asyncio.run(SearchInteraction(market).navigate(ACTOR, state, action))
    assert view.error is Error.VALIDATION_ERROR
    assert not market.calls and not view.items


def test_partial_final_page_distinguishes_navigation_cap_from_exhaustion() -> None:
    state = SearchState(replace(COMBINED, limit=3), 996, True)
    last = SearchPage((ITEM,), navigation_limit_reached=True)
    market = FakeMarketplace(last, SearchPage((ITEM,)))
    service = SearchInteraction(market)
    capped = asyncio.run(service.navigate(ACTOR, state, Navigation.NEXT))
    assert capped.navigation_limit_reached and "фильтр" in capped.message
    assert capped.state == SearchState(state.draft, 999)
    end = asyncio.run(service.navigate(ACTOR, state, Navigation.NEXT))
    assert not end.navigation_limit_reached and end.message != capped.message
    assert end.items == capped.items == (ITEM,)


@pytest.mark.parametrize(
    "page",
    [
        cast(SearchPage, None),
        SearchPage((ITEM,), navigation_limit_reached=cast(bool, 0)),
        SearchPage(cast(tuple[SearchItem, ...], [ITEM])),
        SearchPage((), next_offset=1),
        SearchPage((ITEM,), next_offset=True),
        SearchPage((ITEM,), next_offset=2),
        SearchPage((ITEM,), navigation_limit_reached=True),
        SearchPage((ITEM,), next_offset=1, navigation_limit_reached=True),
        SearchPage((ITEM, ITEM)),
        SearchPage((cast(SearchItem, object()),)),
        SearchPage((replace(ITEM, distance_bucket_km=None),)),
        SearchPage((replace(ITEM, distance_bucket_km=True),)),
        SearchPage((replace(ITEM, distance_bucket_km=25),)),
        SearchPage((replace(ITEM, distance_bucket_km=4),)),
        SearchPage((replace(ITEM, amount=Decimal("15.51")),)),
        SearchPage((replace(ITEM, amount=Decimal("NaN")),)),
        SearchPage((replace(ITEM, currency=Currency.EUR),)),
        SearchPage((replace(ITEM, period_unit=Unit.MONTH),)),
        SearchPage((replace(ITEM, photo_count=11),)),
        SearchPage((replace(ITEM, city_label=" "),)),
        SearchPage((replace(ITEM, title="bad\ntext"),)),
        SearchPage((replace(ITEM, created_at=datetime(2026, 1, 1)),)),
    ],
)
def test_untrustworthy_pages_fail_closed(page: SearchPage) -> None:
    view = asyncio.run(SearchInteraction(FakeMarketplace(page)).submit(ACTOR, COMBINED))
    assert view.error is Error.INVALID_RESPONSE
    assert view.items == () and not view.navigation_limit_reached
    assert view.state == SearchState(COMBINED)


def test_browsing_allows_mixed_units_but_no_distance_or_duplicates() -> None:
    item = replace(ITEM, distance_bucket_km=None)
    other = replace(
        item, listing_id=UUID(int=99), currency=Currency.USD, period_unit=Unit.HOUR
    )
    market = FakeMarketplace(
        SearchPage((item, other)), SearchPage((ITEM,)), SearchPage((item, item))
    )
    service = SearchInteraction(market)
    assert asyncio.run(service.submit(ACTOR, BROWSE)).items == (item, other)
    for _ in range(2):
        bad = asyncio.run(service.submit(ACTOR, BROWSE))
        assert not bad.items and bad.error is Error.INVALID_RESPONSE


def test_malformed_contract_values_fail_safely() -> None:
    malformed_id = object.__new__(UUID)
    market = FakeMarketplace(
        object.__new__(SearchPage),
        SearchPage((replace(ITEM, listing_id=malformed_id),)),
    )
    service = SearchInteraction(market)
    for _ in range(2):
        bad = asyncio.run(service.submit(ACTOR, COMBINED))
        assert not bad.items and bad.error is Error.INVALID_RESPONSE
    invalid_city = replace(COMBINED, city_id=malformed_id)
    assert (
        asyncio.run(service.submit(ACTOR, invalid_city)).error is Error.VALIDATION_ERROR
    )
    assert len(market.calls) == 2


def test_recheck_edited_state_and_actor_before_retry() -> None:
    market = FakeMarketplace(Error.ACTOR_MISMATCH)
    service = SearchInteraction(market)
    state = SearchState(replace(COMBINED, radius_km=None), 3)
    invalid = asyncio.run(service.navigate(ACTOR, state, Navigation.RETRY))
    assert invalid.error is Error.VALIDATION_ERROR and not market.calls
    assert invalid.state == SearchState(state.draft)
    denied = asyncio.run(service.submit(ACTOR, COMBINED))
    assert denied.error is Error.ACTOR_MISMATCH and denied.state is None
    assert service.start(object.__new__(GatewayTelegramActor)).state is None


def test_exact_price_normalization_and_raw_keyword_at_port() -> None:
    draft = replace(
        COMBINED,
        min_price=Decimal("-0"),
        max_price=Decimal("9999999999999999.99"),
        keyword="Е\u0308лка  %_",
    )
    market = FakeMarketplace(FIRST)
    assert asyncio.run(SearchInteraction(market).submit(ACTOR, draft)).items == (ITEM,)
    sent = market.calls[0][1]
    assert str(sent.min_price) == "0.00"
    assert str(sent.max_price) == "9999999999999999.99"
    assert sent.keyword == draft.keyword


_OLDER = ITEM.created_at
_NEWER = datetime(2026, 1, 1, 0, 1, tzinfo=UTC)
_HIGH_LO = Decimal("9999999999999999.98")
_HIGH_HI = Decimal("9999999999999999.99")
_NEWEST_DRAFT = replace(BROWSE, sort=SearchSort.NEWEST, limit=5)
_PRICE_ASC_DRAFT = replace(
    BROWSE,
    currency=Currency.RUB,
    period_unit=Unit.DAY,
    sort=SearchSort.PRICE_ASC,
    limit=5,
)
_PRICE_DESC_DRAFT = replace(_PRICE_ASC_DRAFT, sort=SearchSort.PRICE_DESC)
_DISTANCE_DRAFT = replace(COMBINED, limit=5)


def _order_item(
    uid: int,
    *,
    created_at: datetime = _OLDER,
    amount: Decimal = Decimal("0.00"),
    currency: Currency = Currency.RUB,
    period_unit: Unit = Unit.DAY,
    distance_bucket_km: int | None = None,
) -> SearchItem:
    return replace(
        ITEM,
        listing_id=UUID(int=uid),
        created_at=created_at,
        amount=amount,
        currency=currency,
        period_unit=period_unit,
        distance_bucket_km=distance_bucket_km,
    )


def _assert_valid_page_prerequisites(
    draft: SearchDraft,
    bad_items: tuple[SearchItem, ...],
    control_items: tuple[SearchItem, ...],
    *,
    offset: int = 0,
    next_offset: int | None = None,
    navigation_limit_reached: bool = False,
) -> None:
    assert draft.correction_hint() is None
    assert all(item.valid_for(draft) for item in bad_items)
    assert len({item.listing_id for item in bad_items}) == len(bad_items)
    assert SearchPage(
        control_items,
        next_offset=next_offset,
        navigation_limit_reached=navigation_limit_reached,
    ).valid_for(draft, offset)


@pytest.mark.parametrize(
    ("bad_items", "control_items"),
    [
        pytest.param(
            (_order_item(200, created_at=_OLDER), _order_item(100, created_at=_NEWER)),
            (_order_item(100, created_at=_NEWER), _order_item(200, created_at=_OLDER)),
            id="a1_older_before_newer",
        ),
        pytest.param(
            (_order_item(100, created_at=_OLDER), _order_item(101, created_at=_OLDER)),
            (_order_item(101, created_at=_OLDER), _order_item(100, created_at=_OLDER)),
            id="a1_equal_time_ascending_uuid",
        ),
        pytest.param(
            (
                _order_item(103, created_at=_OLDER),
                _order_item(101, created_at=_OLDER),
                _order_item(102, created_at=_OLDER),
            ),
            (
                _order_item(103, created_at=_OLDER),
                _order_item(102, created_at=_OLDER),
                _order_item(101, created_at=_OLDER),
            ),
            id="a1_late_inversion_after_valid_prefix",
        ),
    ],
)
def test_a1_newest_rejects_misordered_pages(
    bad_items: tuple[SearchItem, ...],
    control_items: tuple[SearchItem, ...],
) -> None:
    _assert_valid_page_prerequisites(_NEWEST_DRAFT, bad_items, control_items)
    assert SearchPage(bad_items).valid_for(_NEWEST_DRAFT, 0) is False


@pytest.mark.parametrize(
    ("bad_items", "control_items"),
    [
        pytest.param(
            (
                _order_item(200, amount=Decimal("1.00"), created_at=_NEWER),
                _order_item(100, amount=Decimal("0.00"), created_at=_OLDER),
            ),
            (
                _order_item(100, amount=Decimal("0.00"), created_at=_OLDER),
                _order_item(200, amount=Decimal("1.00"), created_at=_NEWER),
            ),
            id="a2_paid_before_free",
        ),
        pytest.param(
            (
                _order_item(200, amount=Decimal("10.02"), created_at=_NEWER),
                _order_item(100, amount=Decimal("10.01"), created_at=_OLDER),
            ),
            (
                _order_item(100, amount=Decimal("10.01"), created_at=_OLDER),
                _order_item(200, amount=Decimal("10.02"), created_at=_NEWER),
            ),
            id="a2_reversed_positive_cents",
        ),
        pytest.param(
            (
                _order_item(200, amount=_HIGH_HI, created_at=_NEWER),
                _order_item(100, amount=_HIGH_LO, created_at=_OLDER),
            ),
            (
                _order_item(100, amount=_HIGH_LO, created_at=_OLDER),
                _order_item(200, amount=_HIGH_HI, created_at=_NEWER),
            ),
            id="a2_high_magnitude_adjacent_cents",
        ),
        pytest.param(
            (
                _order_item(200, amount=Decimal("5.00"), created_at=_OLDER),
                _order_item(100, amount=Decimal("5.00"), created_at=_NEWER),
            ),
            (
                _order_item(100, amount=Decimal("5.00"), created_at=_NEWER),
                _order_item(200, amount=Decimal("5.00"), created_at=_OLDER),
            ),
            id="a2_equal_amount_older_before_newer",
        ),
        pytest.param(
            (
                _order_item(100, amount=Decimal("5.00"), created_at=_OLDER),
                _order_item(101, amount=Decimal("5.00"), created_at=_OLDER),
            ),
            (
                _order_item(101, amount=Decimal("5.00"), created_at=_OLDER),
                _order_item(100, amount=Decimal("5.00"), created_at=_OLDER),
            ),
            id="a2_equal_amount_equal_time_ascending_uuid",
        ),
    ],
)
def test_a2_price_asc_rejects_misordered_pages(
    bad_items: tuple[SearchItem, ...],
    control_items: tuple[SearchItem, ...],
) -> None:
    _assert_valid_page_prerequisites(_PRICE_ASC_DRAFT, bad_items, control_items)
    assert SearchPage(bad_items).valid_for(_PRICE_ASC_DRAFT, 0) is False


@pytest.mark.parametrize(
    ("bad_items", "control_items"),
    [
        pytest.param(
            (
                _order_item(200, amount=Decimal("0.00"), created_at=_NEWER),
                _order_item(100, amount=Decimal("1.00"), created_at=_OLDER),
            ),
            (
                _order_item(100, amount=Decimal("1.00"), created_at=_OLDER),
                _order_item(200, amount=Decimal("0.00"), created_at=_NEWER),
            ),
            id="a3_free_before_paid",
        ),
        pytest.param(
            (
                _order_item(200, amount=Decimal("10.01"), created_at=_NEWER),
                _order_item(100, amount=Decimal("10.02"), created_at=_OLDER),
            ),
            (
                _order_item(100, amount=Decimal("10.02"), created_at=_OLDER),
                _order_item(200, amount=Decimal("10.01"), created_at=_NEWER),
            ),
            id="a3_reversed_positive_cents",
        ),
        pytest.param(
            (
                _order_item(200, amount=_HIGH_LO, created_at=_NEWER),
                _order_item(100, amount=_HIGH_HI, created_at=_OLDER),
            ),
            (
                _order_item(100, amount=_HIGH_HI, created_at=_OLDER),
                _order_item(200, amount=_HIGH_LO, created_at=_NEWER),
            ),
            id="a3_high_magnitude_adjacent_cents",
        ),
        pytest.param(
            (
                _order_item(200, amount=Decimal("5.00"), created_at=_OLDER),
                _order_item(100, amount=Decimal("5.00"), created_at=_NEWER),
            ),
            (
                _order_item(100, amount=Decimal("5.00"), created_at=_NEWER),
                _order_item(200, amount=Decimal("5.00"), created_at=_OLDER),
            ),
            id="a3_equal_amount_older_before_newer",
        ),
        pytest.param(
            (
                _order_item(100, amount=Decimal("5.00"), created_at=_OLDER),
                _order_item(101, amount=Decimal("5.00"), created_at=_OLDER),
            ),
            (
                _order_item(101, amount=Decimal("5.00"), created_at=_OLDER),
                _order_item(100, amount=Decimal("5.00"), created_at=_OLDER),
            ),
            id="a3_equal_amount_equal_time_ascending_uuid",
        ),
    ],
)
def test_a3_price_desc_rejects_misordered_pages(
    bad_items: tuple[SearchItem, ...],
    control_items: tuple[SearchItem, ...],
) -> None:
    _assert_valid_page_prerequisites(_PRICE_DESC_DRAFT, bad_items, control_items)
    assert SearchPage(bad_items).valid_for(_PRICE_DESC_DRAFT, 0) is False


@pytest.mark.parametrize(
    ("bad_items", "control_items"),
    [
        pytest.param(
            (
                _order_item(200, distance_bucket_km=5, created_at=_NEWER),
                _order_item(100, distance_bucket_km=3, created_at=_OLDER),
            ),
            (
                _order_item(100, distance_bucket_km=3, created_at=_OLDER),
                _order_item(200, distance_bucket_km=5, created_at=_NEWER),
            ),
            id="a4_farther_bucket_before_closer",
        ),
        pytest.param(
            (
                _order_item(200, distance_bucket_km=3, created_at=_OLDER),
                _order_item(100, distance_bucket_km=3, created_at=_NEWER),
            ),
            (
                _order_item(100, distance_bucket_km=3, created_at=_NEWER),
                _order_item(200, distance_bucket_km=3, created_at=_OLDER),
            ),
            id="a4_same_bucket_older_before_newer",
        ),
        pytest.param(
            (
                _order_item(100, distance_bucket_km=3, created_at=_OLDER),
                _order_item(101, distance_bucket_km=3, created_at=_OLDER),
            ),
            (
                _order_item(101, distance_bucket_km=3, created_at=_OLDER),
                _order_item(100, distance_bucket_km=3, created_at=_OLDER),
            ),
            id="a4_same_bucket_equal_time_ascending_uuid",
        ),
    ],
)
def test_a4_distance_asc_rejects_misordered_pages(
    bad_items: tuple[SearchItem, ...],
    control_items: tuple[SearchItem, ...],
) -> None:
    _assert_valid_page_prerequisites(_DISTANCE_DRAFT, bad_items, control_items)
    assert SearchPage(bad_items).valid_for(_DISTANCE_DRAFT, 0) is False


@pytest.mark.parametrize(
    ("draft", "offset", "page"),
    [
        pytest.param(
            _NEWEST_DRAFT,
            0,
            SearchPage(
                (
                    _order_item(100, created_at=_NEWER),
                    _order_item(200, created_at=_OLDER),
                )
            ),
            id="newest_primary_overrides_uuid",
        ),
        pytest.param(
            _NEWEST_DRAFT,
            0,
            SearchPage(
                (
                    _order_item(
                        102,
                        amount=Decimal("999.99"),
                        currency=Currency.USD,
                        period_unit=Unit.MONTH,
                    ),
                    _order_item(
                        101,
                        amount=Decimal("0.00"),
                        currency=Currency.EUR,
                        period_unit=Unit.HOUR,
                    ),
                )
            ),
            id="newest_mixed_units_ignores_amount",
        ),
        pytest.param(
            _PRICE_ASC_DRAFT,
            0,
            SearchPage(
                (
                    _order_item(100, amount=Decimal("0.00"), created_at=_OLDER),
                    _order_item(200, amount=Decimal("1.00"), created_at=_NEWER),
                )
            ),
            id="price_asc_primary_overrides_secondary",
        ),
        pytest.param(
            _PRICE_ASC_DRAFT,
            0,
            SearchPage(
                (
                    _order_item(100, amount=_HIGH_LO, created_at=_OLDER),
                    _order_item(200, amount=_HIGH_HI, created_at=_NEWER),
                )
            ),
            id="price_asc_high_magnitude_adjacent",
        ),
        pytest.param(
            _PRICE_ASC_DRAFT,
            0,
            SearchPage(
                (
                    _order_item(101, amount=Decimal("5.00"), created_at=_NEWER),
                    _order_item(200, amount=Decimal("5.00"), created_at=_OLDER),
                    _order_item(199, amount=Decimal("5.00"), created_at=_OLDER),
                )
            ),
            id="price_asc_equal_amount_ties",
        ),
        pytest.param(
            _PRICE_DESC_DRAFT,
            0,
            SearchPage(
                (
                    _order_item(100, amount=Decimal("1.00"), created_at=_OLDER),
                    _order_item(200, amount=Decimal("0.00"), created_at=_NEWER),
                )
            ),
            id="price_desc_primary_overrides_secondary",
        ),
        pytest.param(
            _PRICE_DESC_DRAFT,
            0,
            SearchPage(
                (
                    _order_item(100, amount=_HIGH_HI, created_at=_OLDER),
                    _order_item(200, amount=_HIGH_LO, created_at=_NEWER),
                )
            ),
            id="price_desc_high_magnitude_adjacent",
        ),
        pytest.param(
            _DISTANCE_DRAFT,
            0,
            SearchPage(
                (
                    _order_item(100, distance_bucket_km=3, created_at=_OLDER),
                    _order_item(200, distance_bucket_km=5, created_at=_NEWER),
                )
            ),
            id="distance_asc_primary_overrides_secondary",
        ),
        pytest.param(
            _DISTANCE_DRAFT,
            0,
            SearchPage(
                (
                    _order_item(101, distance_bucket_km=3, created_at=_NEWER),
                    _order_item(200, distance_bucket_km=3, created_at=_OLDER),
                    _order_item(199, distance_bucket_km=3, created_at=_OLDER),
                )
            ),
            id="distance_asc_equal_bucket_ties",
        ),
        pytest.param(
            replace(BROWSE, limit=1),
            0,
            SearchPage(()),
            id="empty_page_limit_1",
        ),
        pytest.param(
            replace(BROWSE, limit=1),
            0,
            SearchPage((_order_item(100),), next_offset=1),
            id="singleton_page_limit_1",
        ),
        pytest.param(
            replace(BROWSE, limit=3),
            0,
            SearchPage(
                (_order_item(103), _order_item(102), _order_item(101)),
                next_offset=3,
            ),
            id="full_page_limit_3",
        ),
        pytest.param(
            replace(BROWSE, limit=20),
            0,
            SearchPage(
                tuple(_order_item(200 - i) for i in range(20)),
                next_offset=20,
            ),
            id="full_page_limit_20",
        ),
        pytest.param(
            replace(BROWSE, limit=5),
            995,
            SearchPage(
                tuple(_order_item(505 - i) for i in range(5)),
                next_offset=None,
                navigation_limit_reached=True,
            ),
            id="capped_page_offset_995_limit_5",
        ),
    ],
)
def test_ordered_page_controls_pass(
    draft: SearchDraft, offset: int, page: SearchPage
) -> None:
    assert draft.correction_hint() is None
    assert page.valid_for(draft, offset) is True


def test_a5_interaction_rejects_misordered_submission() -> None:
    draft = replace(BROWSE, limit=3)
    bad_items = (_order_item(103), _order_item(101), _order_item(102))
    good_items = (_order_item(103), _order_item(102), _order_item(101))
    _assert_valid_page_prerequisites(draft, bad_items, good_items, next_offset=3)
    market = FakeMarketplace(
        SearchPage(bad_items, next_offset=3),
        SearchPage(good_items, next_offset=3),
    )
    service = SearchInteraction(market)

    failed = asyncio.run(service.submit(ACTOR, draft))

    assert failed.error is Error.INVALID_RESPONSE
    assert failed.items == ()
    assert not failed.navigation_limit_reached
    assert failed.state == SearchState(draft, 0, False)
    assert "позже" in failed.message.lower()
    assert failed.state is not None

    recovered = asyncio.run(service.navigate(ACTOR, failed.state, Navigation.RETRY))
    assert recovered.error is None and recovered.items == good_items
    assert recovered.state == SearchState(draft, 0, True)
    assert [offset for _, _, offset in market.calls] == [0, 0]


def test_a5_interaction_rejects_misordered_next_page() -> None:
    draft = replace(BROWSE, limit=3)
    page1 = SearchPage(
        (_order_item(303), _order_item(302), _order_item(301)), next_offset=3
    )
    bad_items = (_order_item(201), _order_item(202), _order_item(200))
    good_items = (_order_item(202), _order_item(201), _order_item(200))
    assert page1.valid_for(draft, 0)
    _assert_valid_page_prerequisites(
        draft, bad_items, good_items, offset=3, next_offset=6
    )
    market = FakeMarketplace(
        page1,
        SearchPage(bad_items, next_offset=6),
        SearchPage(good_items, next_offset=6),
    )
    service = SearchInteraction(market)

    first = asyncio.run(service.submit(ACTOR, draft))
    assert first.error is None and first.items == page1.items
    assert first.state == SearchState(draft, 0, True)
    assert first.state is not None

    failed = asyncio.run(service.navigate(ACTOR, first.state, Navigation.NEXT))

    assert failed.error is Error.INVALID_RESPONSE
    assert failed.items == ()
    assert not failed.navigation_limit_reached
    assert failed.state == SearchState(draft, 3, False)
    assert "позже" in failed.message.lower()
    assert failed.state is not None

    recovered = asyncio.run(service.navigate(ACTOR, failed.state, Navigation.RETRY))
    assert recovered.error is None and recovered.items == good_items
    assert recovered.state == SearchState(draft, 3, True)
    assert [offset for _, _, offset in market.calls] == [0, 3, 3]


def test_a5_interaction_rejects_misordered_capped_page() -> None:
    draft = replace(BROWSE, limit=5)
    prior_state = SearchState(draft, 990, True)
    bad_items = tuple(_order_item(uid) for uid in (505, 504, 503, 501, 502))
    good_items = tuple(_order_item(uid) for uid in (505, 504, 503, 502, 501))
    assert prior_state.destination(Navigation.NEXT) == 995
    _assert_valid_page_prerequisites(
        draft,
        bad_items,
        good_items,
        offset=995,
        next_offset=None,
        navigation_limit_reached=True,
    )
    market = FakeMarketplace(
        SearchPage(bad_items, next_offset=None, navigation_limit_reached=True),
        SearchPage(good_items, next_offset=None, navigation_limit_reached=True),
    )
    service = SearchInteraction(market)

    failed = asyncio.run(service.navigate(ACTOR, prior_state, Navigation.NEXT))

    assert failed.error is Error.INVALID_RESPONSE
    assert failed.items == ()
    assert not failed.navigation_limit_reached
    assert failed.state == SearchState(draft, 995, False)
    assert "1000" not in failed.message
    assert "позже" in failed.message.lower()
    assert failed.state is not None

    recovered = asyncio.run(service.navigate(ACTOR, failed.state, Navigation.RETRY))
    assert recovered.error is None and recovered.items == good_items
    assert recovered.navigation_limit_reached
    assert recovered.state == SearchState(draft, 995, False)
    assert [offset for _, _, offset in market.calls] == [995, 995]
