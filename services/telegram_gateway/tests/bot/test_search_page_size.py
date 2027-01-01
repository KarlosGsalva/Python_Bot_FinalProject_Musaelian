"""Gateway dispatcher contracts for search page-size selection."""

import logging
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from typing import Any, Protocol
from uuid import UUID

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State
from fastapi import FastAPI

from telegram_gateway.bot.search_context import SearchSession, SearchStates
from telegram_gateway.bot.search_filter_rendering import parse_filter_callback
from telegram_gateway.discovery.domain.criteria import SearchDraft, SearchSort
from telegram_gateway.discovery.domain.results import SearchPage
from telegram_gateway.discovery.infrastructure.http_client import (
    HttpDiscoveryGatewayClient,
)
from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
from telegram_gateway.listings.draft_values import (
    GatewayCurrency as Currency,
)
from telegram_gateway.listings.draft_values import (
    GatewayRentalPeriodUnit as Unit,
)
from telegram_gateway.logging import CorrelationIdFilter

pytestmark = pytest.mark.anyio

_SORT_FIXTURES = run_path(str(Path(__file__).with_name("test_search_sort.py")))
ACTOR = _SORT_FIXTURES["ACTOR"]
_FakeCityCatalog = _SORT_FIXTURES["_FakeCityCatalog"]
_FakeDetailPort = _SORT_FIXTURES["_FakeDetailPort"]
_FakeSearchPort = _SORT_FIXTURES["_FakeSearchPort"]
_SortChat = _SORT_FIXTURES["_SortChat"]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.parametrize("wired", [False, True])
async def test_page_size_picker_opens_from_hub_and_returns_without_reads(
    wired: bool,
) -> None:
    catalog = _FakeCityCatalog() if wired else None
    search, details = _FakeSearchPort(), _FakeDetailPort()
    chat = _SortChat(city_catalog=catalog, search_port=search, detail_port=details)
    await chat.feed(callback="nav:search")
    original = SearchSession.load(ACTOR, await chat.state.get_data())
    assert original is not None
    assert await chat.state.get_state() == SearchStates.active.state
    hub = chat.ordered_buttons()
    labels = [label for label, _ in hub]
    entry = ("Размер страницы", f"src:flt:size:{original.token}")
    assert entry in hub, "The active search hub must offer a page-size picker"
    assert labels.index(entry[0]) == labels.index("Сортировка") + 1
    assert ("Город" in labels) is wired
    await chat.feed(callback=entry[1])
    opened = SearchSession.load(ACTOR, await chat.state.get_data())
    assert opened is not None and opened.token != original.token
    assert opened == replace(original, token=opened.token)
    assert await chat.state.get_state() == "SearchStates:choosing_page_size"
    buttons = chat.ordered_buttons()
    choices = [(label, cb) for label, cb in buttons if cb.startswith("src:size:")]
    assert choices == [(str(i), f"src:size:{i}:{opened.token}") for i in range(1, 21)]
    assert f"Текущее значение: {original.draft.limit}" in chat.all_texts()
    assert opened.token not in chat.all_texts()
    back = ("К фильтрам", f"src:act:filters:{opened.token}")
    assert back in buttons
    assert ("Отменить поиск", f"src:act:cancel:{opened.token}") in buttons
    await chat.feed(callback=back[1])
    returned = SearchSession.load(ACTOR, await chat.state.get_data())
    assert returned is not None and returned.token != opened.token
    assert returned == replace(original, token=returned.token)
    assert await chat.state.get_state() == SearchStates.active.state
    assert (
        "Размер страницы",
        f"src:flt:size:{returned.token}",
    ) in chat.ordered_buttons()
    assert ("Город" in chat.buttons().values()) is wired
    await chat.feed(callback=f"src:flt:size:{returned.token}")
    token = str((await chat.state.get_data())["token"])
    await chat.feed(callback=f"src:act:cancel:{token}")
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}
    assert not search.calls and not details.calls
    assert catalog is None or not catalog.calls


@pytest.mark.parametrize("size", [1, 3, 20])
async def test_changed_page_size_resets_navigation_and_preserves_filters(
    size: int,
) -> None:
    catalog = _FakeCityCatalog()
    search, details = _FakeSearchPort(), _FakeDetailPort()
    chat = _SortChat(city_catalog=catalog, search_port=search, detail_port=details)
    draft = SearchDraft(
        telegram_user_id=ACTOR.telegram_user_id,
        keyword="дрель",
        city_id=_SORT_FIXTURES["CITY_ID"],
        latitude=Decimal("55.751244"),
        longitude=Decimal("37.618423"),
        radius_km=5,
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        min_price=Decimal("0.00"),
        max_price=Decimal("100.01"),
        sort=SearchSort.PRICE_ASC,
        limit=5,
    )
    assert draft.correction_hint() is None
    original = SearchSession(
        ACTOR.telegram_user_id,
        _SORT_FIXTURES["TOKEN"],
        draft,
        city_label=_SORT_FIXTURES["CITY_LABEL"],
        offset=10,
        has_more=True,
    )
    await chat.seed(original, SearchStates.active)
    await chat.feed(callback=f"src:flt:size:{original.token}")
    opened = SearchSession.load(ACTOR, await chat.state.get_data())
    assert opened is not None
    assert opened == replace(original, token=opened.token)
    callback = f"src:size:{size}:{opened.token}"
    assert (str(size), callback) in chat.ordered_buttons()
    await chat.feed(callback=callback)
    changed = SearchSession.load(ACTOR, await chat.state.get_data())
    assert changed is not None
    assert changed.draft.limit == size, "The selected size must be committed"
    assert changed == replace(
        original,
        token=changed.token,
        draft=replace(original.draft, limit=size),
        offset=0,
        has_more=False,
    )
    assert changed.token != opened.token
    assert await chat.state.get_state() == SearchStates.active.state
    assert f"На странице: {size}" in chat.all_texts()
    assert not search.calls and not details.calls and not catalog.calls


@pytest.mark.parametrize("size", range(1, 21))
def test_page_size_callback_grammar_accepts_canonical_range(size: int) -> None:
    token = _SORT_FIXTURES["TOKEN"]
    assert parse_filter_callback(f"src:size:{size}:{token}") == [
        "size",
        str(size),
        token,
    ]


@pytest.mark.parametrize(
    "value",
    ["0", "21", "100", "-1", "+1", "01", "١", "１", " 1", "1 ", "1.0", "1:extra", ""],
)
def test_page_size_callback_grammar_rejects_noncanonical_size(value: str) -> None:
    token = _SORT_FIXTURES["TOKEN"]
    assert parse_filter_callback(f"src:size:{value}:{token}") is None


@pytest.mark.parametrize("size", [1, 5, 20])
async def test_same_page_size_rotates_token_and_preserves_navigation(
    size: int,
) -> None:
    catalog = _FakeCityCatalog()
    search, details = _FakeSearchPort(), _FakeDetailPort()
    chat = _SortChat(city_catalog=catalog, search_port=search, detail_port=details)
    draft = SearchDraft(
        telegram_user_id=ACTOR.telegram_user_id,
        keyword="дрель",
        city_id=_SORT_FIXTURES["CITY_ID"],
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        min_price=Decimal("0.00"),
        max_price=Decimal("100.01"),
        sort=SearchSort.PRICE_DESC,
        limit=size,
    )
    assert draft.correction_hint() is None
    original = SearchSession(
        ACTOR.telegram_user_id,
        _SORT_FIXTURES["TOKEN"],
        draft,
        city_label=_SORT_FIXTURES["CITY_LABEL"],
        offset=40,
        has_more=True,
    )
    await chat.seed(original, SearchStates.active)
    await chat.feed(callback=f"src:flt:size:{original.token}")
    opened = SearchSession.load(ACTOR, await chat.state.get_data())
    assert opened is not None
    assert opened == replace(original, token=opened.token)
    callback = f"src:size:{size}:{opened.token}"
    assert (str(size), callback) in chat.ordered_buttons()
    await chat.feed(callback=callback)
    same = SearchSession.load(ACTOR, await chat.state.get_data())
    assert same is not None
    assert same.token != opened.token, "Same-size selection must rotate the token"
    assert same == replace(original, token=same.token)
    assert await chat.state.get_state() == SearchStates.active.state
    assert f"На странице: {size}" in chat.all_texts()
    assert not search.calls and not details.calls and not catalog.calls


def _seeded() -> SearchSession:
    return _SORT_FIXTURES["_session"](_SORT_FIXTURES["_draft"]())


class _Chat(Protocol):
    state: FSMContext

    async def feed(self, *, callback: str) -> None: ...
    async def seed(self, session: SearchSession, state: State) -> None: ...
    def all_callbacks(self) -> list[str]: ...
    def all_texts(self) -> str: ...
    def buttons(self) -> dict[str, str]: ...


class _RegisteredUserView(Protocol):
    @property
    def phone(self) -> object: ...
    @property
    def email(self) -> object: ...
    @property
    def direct_contact_disclosure_history(self) -> tuple[object, ...]: ...


class _AccessDouble(Protocol):
    user: _RegisteredUserView | None
    allowed: object


class _AccessHarness(Protocol):
    double: _AccessDouble


async def _token(chat: _Chat) -> str:
    token = (await chat.state.get_data())["token"]
    assert isinstance(token, str)
    return token


async def _choose_size(chat: _Chat, size: int) -> None:
    await chat.feed(callback=f"src:flt:size:{await _token(chat)}")
    assert await chat.state.get_state() == SearchStates.choosing_page_size.state
    await chat.feed(callback=f"src:size:{size}:{await _token(chat)}")
    assert await chat.state.get_state() == SearchStates.active.state
    assert (await chat.state.get_data())["limit"] == size


@pytest.mark.parametrize(
    "raw",
    [
        "src:size:3:0123456789abcdeF",
        "src:size:3:0123456789abcde",
        "src:size:3:0123456789abcdef0",
        "src:size:3:0123456789abcdef:extra",
        "src:size:3:0123456789abcdef\n",
        "src:flt:size:0123456789abcdeF",
        "src:flt:size:0123456789abcdef:extra",
        "src:size:3:" + "a" * 54,
        "src:size:3:" + "я" * 30,
    ],
)
def test_page_size_callback_grammar_rejects_bad_token_and_suffix(raw: str) -> None:
    assert parse_filter_callback(raw) is None


async def test_page_size_callback_grammar_and_screen_permissions() -> None:
    chat = _SortChat(city_catalog=_FakeCityCatalog())
    seeded = _seeded()
    token = seeded.token
    assert parse_filter_callback(f"src:flt:size:{token}") == ["flt", "size", token]
    for state in SearchStates.__all_states__:
        session = seeded
        if state is SearchStates.choosing_city:
            session = seeded.with_city_candidates(
                ((_SORT_FIXTURES["CITY_ID"], _SORT_FIXTURES["CITY_LABEL"]),), "Киров"
            )
        elif state is SearchStates.city_error:
            session = seeded.with_city_error("Киров")
        await chat.seed(session, state)
        callbacks = []
        if state is not SearchStates.active:
            callbacks.append(f"src:flt:size:{session.token}")
        if state is not SearchStates.choosing_page_size:
            callbacks.append(f"src:size:3:{session.token}")
        for callback in callbacks:
            await chat.feed(callback=callback)
            assert chat.answers and chat.answers[0].text
            assert not chat.messages
            assert await chat.state.get_data() == session.to_storage()
            assert await chat.state.get_state() == state.state
    await chat.seed(seeded, SearchStates.active)
    await chat.feed(callback=f"src:flt:size:{token}")
    opened = await _token(chat)
    picker_data = await chat.state.get_data()
    for callback in (
        f"src:size:3:{token}",
        f"src:size:03:{opened}",
        f"src:size:21:{opened}",
        f"src:act:run:{opened}",
        f"src:nav:next:{opened}",
        f"src:act:reset:{opened}",
        f"src:sort:NEWEST:{opened}",
        f"src:flt:city:{opened}",
        f"src:flt:price:{opened}",
    ):
        await chat.feed(callback=callback)
        assert chat.answers and chat.answers[0].text
        assert not chat.messages
        assert await chat.state.get_data() == picker_data
        assert await chat.state.get_state() == SearchStates.choosing_page_size.state
    await chat.feed(callback=f"src:size:3:{opened}")
    committed = await chat.state.get_data()
    await chat.feed(callback=f"src:size:3:{opened}")
    assert chat.answers and chat.answers[0].text
    assert await chat.state.get_data() == committed
    assert not chat.search_port.calls and not chat.detail_port.calls
    assert not chat.catalog.calls


@pytest.mark.parametrize("foreign", _SORT_FIXTURES["FOREIGN_STATES"])
async def test_page_size_callbacks_preserve_foreign_state(foreign: State) -> None:
    chat = _SortChat(city_catalog=_FakeCityCatalog())
    await chat.state.set_state(foreign)
    await chat.state.set_data({"foreign": "keep"})
    for callback in (
        f"src:flt:size:{_SORT_FIXTURES['TOKEN']}",
        f"src:size:3:{_SORT_FIXTURES['TOKEN']}",
    ):
        await chat.feed(callback=callback)
        assert chat.answers and chat.answers[0].text
        assert not chat.messages
        assert await chat.state.get_state() == foreign.state
        assert await chat.state.get_data() == {"foreign": "keep"}
    assert not chat.identity.calls and not chat.search_port.calls
    assert not chat.detail_port.calls and not chat.catalog.calls


async def test_page_size_session_isolation_and_recovery() -> None:
    chat = _SortChat()
    seeded = _seeded()
    state = SearchStates.choosing_page_size
    callback = f"src:size:3:{seeded.token}"
    await chat.seed(seeded, state)
    for text, extra in (
        ("обычный текст", None),
        (None, {"location": {"latitude": 55.7, "longitude": 37.6}}),
    ):
        await chat.feed(text=text, extra_message=extra)
        assert not chat.sentinel_hits and not chat.messages
        assert await chat.state.get_state() == state.state
        assert await chat.state.get_data() == seeded.to_storage()
    chat.sender["is_bot"] = True
    await chat.feed(callback=callback)
    assert not chat.answers and not chat.messages
    assert await chat.state.get_data() == seeded.to_storage()
    chat.sender["is_bot"] = False
    chat.chat_type = "group"
    await chat.feed(callback=callback)
    assert not chat.answers and not chat.messages
    assert await chat.state.get_data() == seeded.to_storage()
    chat.chat_type = "private"

    for invalid in (
        {},
        seeded.to_storage() | {"limit": 21},
        seeded.to_storage() | {"city_query": "Киров"},
        seeded.to_storage() | {"telegram_user_id": 999},
    ):
        await chat.state.set_state(state)
        await chat.state.set_data(invalid)
        await chat.feed(callback=callback)
        assert await chat.state.get_state() is None
        assert await chat.state.get_data() == {}
        assert chat.messages
    await chat.seed(seeded, state)
    await chat.feed(text="/start")
    assert await chat.state.get_state() is None
    assert "nav:search" in chat.buttons()
    await chat.feed(callback="nav:search")
    await _choose_size(chat, 3)
    await chat.feed(callback=f"src:act:reset:{await _token(chat)}")
    data = await chat.state.get_data()
    assert data["limit"] == 5 and len(data) == 18
    await chat.feed(callback=f"src:flt:size:{await _token(chat)}")
    await chat.feed(callback=f"src:act:cancel:{await _token(chat)}")
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}
    assert not chat.search_port.calls and not chat.detail_port.calls


_SEARCH_MOD = _SORT_FIXTURES["_SEARCH_MOD"]
_DETAIL_MOD = run_path(
    str(
        Path(__file__).resolve().parents[3]
        / "marketplace/tests/http/test_discovery_detail.py"
    )
)


def _search_client(app: FastAPI) -> tuple[HttpDiscoveryGatewayClient, Any]:
    transport = _SORT_FIXTURES["_RecordingSortASGITransport"](app)
    settings = MarketplaceClientSettings(
        "http://marketplace.test", _SEARCH_MOD["GW_TOKEN"], 2.0
    )
    return HttpDiscoveryGatewayClient(settings, transport=transport), transport


def _search_chat(client: HttpDiscoveryGatewayClient) -> _Chat:
    return _SortChat(
        search_port=client,
        detail_port=client,
        user_id=_SEARCH_MOD["ACTOR_ID"],
        username="search_actor",
    )


def _ids(chat: _Chat) -> list[str]:
    return [
        cb.removeprefix("src:open:")
        for cb in chat.all_callbacks()
        if cb.startswith("src:open:")
    ]


def _combined_rows() -> tuple[Any, ...]:
    mod = _SEARCH_MOD
    row = mod["ROW"]
    point = mod["GeoPoint"](Decimal("55.712345"), Decimal("37.654329"))
    distant = mod["GeoPoint"](Decimal("56.712345"), Decimal("37.654329"))

    def candidate(
        ident: int,
        amount: str,
        *,
        coords: object = point,
        title: str = "Фотоаппарат тестовый",
        restricted: bool = False,
        unit: object = mod["RentalPeriodUnit"].DAY,
        city: object = mod["CITY"].city_id,
    ) -> object:
        return replace(
            row,
            availability=replace(
                row.availability,
                listing_id=mod["ListingId"](UUID(int=ident)),
                is_restricted=restricted,
            ),
            title=title,
            price=mod["RentalPrice"](Decimal(amount), mod["Currency"].RUB, unit),
            location=mod["ListingLocation"](city, coords),
        )

    return (
        candidate(3001, "0.00"),
        candidate(3002, "10.00"),
        candidate(3003, "5.00", coords=None),
        candidate(3004, "0.00", restricted=True),
        candidate(3005, "12.00"),
        candidate(3006, "0.00", title="Другой лот"),
        candidate(3007, "0.00", unit=mod["RentalPeriodUnit"].HOUR),
        candidate(3008, "0.00", coords=distant),
        candidate(
            3009,
            "0.00",
            city=mod["CityId"](UUID("00000000-0000-4000-8000-0000000000cd")),
        ),
    )


@pytest.mark.parametrize("radius", [True, False])
async def test_asgi_selected_size_preserves_combined_matching(
    radius: bool, caplog: pytest.LogCaptureFixture
) -> None:
    mod = _SEARCH_MOD
    harness = mod["_Harness"]()
    harness.double.rows = _combined_rows()
    client, transport = _search_client(harness.app)
    actor_id = mod["ACTOR_ID"]
    lat, lon = mod["PRIVATE_CENTER_LAT"], mod["PRIVATE_CENTER_LON"]
    draft = SearchDraft(
        telegram_user_id=actor_id,
        keyword="Фотоаппарат",
        city_id=mod["CITY_UUID"],
        latitude=Decimal(lat) if radius else None,
        longitude=Decimal(lon) if radius else None,
        radius_km=5 if radius else None,
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        min_price=Decimal("0.00"),
        max_price=Decimal("10.00"),
        sort=SearchSort.PRICE_ASC,
        limit=5,
    )
    actor_cls = type(ACTOR)
    actor = actor_cls(actor_id, "search_actor")
    original = SearchSession(
        actor_id,
        _SORT_FIXTURES["TOKEN"],
        draft,
        city_label=_SORT_FIXTURES["CITY_LABEL"],
        offset=10,
        has_more=True,
    )
    trace_filter = CorrelationIdFilter()
    caplog.handler.addFilter(trace_filter)
    caplog.set_level(logging.INFO, logger="telegram_gateway")
    try:
        async with client:
            chat = _search_chat(client)
            await chat.seed(original, SearchStates.active)
            await _choose_size(chat, 3)
            chosen = SearchSession.load(actor, await chat.state.get_data())
            assert chosen is not None
            assert chosen == replace(
                original,
                token=chosen.token,
                draft=replace(draft, limit=3),
                offset=0,
                has_more=False,
            )
            assert not transport.statuses
            await chat.feed(callback=f"src:act:run:{await _token(chat)}")
            first = _ids(chat)
            texts, callbacks = [chat.all_texts()], chat.all_callbacks()
            if not radius:
                await chat.feed(callback=f"src:nav:next:{await _token(chat)}")
                first.extend(_ids(chat))
                texts.append(chat.all_texts())
                callbacks.extend(chat.all_callbacks())
            assert first == [
                UUID(int=i).hex
                for i in ((3001, 3002) if radius else (3008, 3001, 3003, 3002))
            ]
            assert transport.statuses == ([200] if radius else [200, 200])
            body = transport.request_bodies[0]
            assert body["limit"] == 3 and body["offset"] == 0
            assert body["keyword"] == draft.keyword
            assert body["city_id"] == str(draft.city_id)
            assert body["sort"] == "PRICE_ASC"
            assert body["price"] == {
                "currency": "RUB",
                "period_unit": "DAY",
                "min_amount": "0.00",
                "max_amount": "10.00",
            }
            assert body["radius"] == (
                {"latitude": lat, "longitude": lon, "radius_km": 5} if radius else None
            )
            assert "Бесплатно" in "\n".join(texts)
            for resp in transport.response_json:
                for item in resp["items"]:
                    assert item["distance_bucket_km"] == (1 if radius else None)
            disclosure = "\n".join(
                [*texts, *callbacks, caplog.text, harness.logs.getvalue()]
            )
            for sentinel in (
                lat,
                lon,
                str(mod["PRIVATE_LISTING_LAT"]),
                str(mod["PRIVATE_LISTING_LON"]),
                mod["SECRET_DESC"],
                mod["SECRET_PHONE"],
                mod["SECRET_EMAIL"],
            ):
                assert sentinel not in disclosure
    finally:
        caplog.handler.removeFilter(trace_filter)


@pytest.mark.parametrize("size", [1, 3, 5, 20])
async def test_asgi_selected_size_pagination_and_window(size: int) -> None:
    harness = _SEARCH_MOD["_Harness"]()
    harness.double.rows = _SORT_FIXTURES["_build_price_asgi_rows"]()
    client, transport = _search_client(harness.app)
    expected = [UUID(int=i).hex for i in range(2109, 2100, -1)]
    async with client:
        chat = _search_chat(client)
        await chat.feed(callback="nav:search")
        assert (await chat.state.get_data())["limit"] == 5
        await _choose_size(chat, size)
        await chat.feed(callback=f"src:act:run:{await _token(chat)}")
        found = _ids(chat)
        assert found == expected[:size]
        if len(expected) > size:
            await chat.feed(callback=f"src:nav:next:{await _token(chat)}")
            assert _ids(chat) == expected[size : size * 2]
            await chat.feed(callback=f"src:nav:back:{await _token(chat)}")
            assert _ids(chat) == found
            await chat.feed(callback=f"src:nav:retry:{await _token(chat)}")
            assert _ids(chat) == found
            assert transport.offsets == [0, size, 0, 0]
        walked = list(found)
        while f"src:nav:next:{await _token(chat)}" in chat.buttons():
            await chat.feed(callback=f"src:nav:next:{await _token(chat)}")
            walked.extend(_ids(chat))
        assert walked == expected
        assert len(walked) == len(set(walked))
        assert all(body["limit"] == size for body in transport.request_bodies)
        assert all(status == 200 for status in transport.statuses)
        assert not transport.response_json[-1]["has_more"]
        assert not transport.response_json[-1]["navigation_limit_reached"]
        assert (
            len(transport.response_json[-1]["items"]) == (len(expected) - 1) % size + 1
        )


@pytest.mark.parametrize("count", [1000, 1001])
async def test_asgi_selected_size_partial_window_at_999(count: int) -> None:
    mod = _SEARCH_MOD
    harness = mod["_Harness"]()
    row = mod["ROW"]
    harness.double.rows = tuple(
        replace(
            row,
            availability=replace(
                row.availability, listing_id=mod["ListingId"](UUID(int=i))
            ),
        )
        for i in range(1, count + 1)
    )
    client, transport = _search_client(harness.app)
    async with client:
        chat = _search_chat(client)
        await chat.feed(callback="nav:search")
        await _choose_size(chat, 20)
        actor = type(ACTOR)(mod["ACTOR_ID"], "search_actor")
        session = SearchSession.load(actor, await chat.state.get_data())
        assert session is not None
        await chat.seed(
            replace(session, offset=999, has_more=False), SearchStates.results
        )
        await chat.feed(callback=f"src:nav:retry:{await _token(chat)}")
        assert transport.statuses == [200]
        assert transport.offsets == [999]
        assert transport.request_bodies[0]["limit"] == 20
        assert len(_ids(chat)) == 1
        assert _ids(chat) == [UUID(int=count - 999).hex]
        response = transport.response_json[-1]
        assert response["navigation_limit_reached"] is (count > 1000)
        assert not response["has_more"]
        assert response["next_offset"] is None
        assert ("1000" in chat.all_texts()) is (count > 1000)
        assert f"src:nav:next:{await _token(chat)}" not in chat.buttons()


_DENIALS = (
    "unregistered",
    "terms_missing",
    "terms_outdated",
    "privacy_missing",
    "privacy_outdated",
    "permission_denied",
)


def _set_denial(
    harness: _AccessHarness, mod: dict[str, Any], denial: str
) -> tuple[int, str]:
    user = mod["USER"]
    harness.double.user = user
    harness.double.allowed = True
    if denial == "unregistered":
        harness.double.user = None
        return 404, "UNREGISTERED"
    if denial == "permission_denied":
        harness.double.allowed = False
        return 403, "FORBIDDEN"
    legal = {
        "terms_missing": {"terms_acceptance": None},
        "terms_outdated": {
            "terms_acceptance": mod["TermsOfServiceAcceptance"]("old", mod["NOW"])
        },
        "privacy_missing": {"privacy_notice_acknowledgment": None},
        "privacy_outdated": {
            "privacy_notice_acknowledgment": mod["PrivacyNoticeAcknowledgment"](
                "old", mod["NOW"]
            )
        },
    }
    harness.double.user = replace(user, **legal[denial])
    return 403, "LEGAL_RECORDS_REQUIRED"


def _restore_access(harness: _AccessHarness, mod: dict[str, Any]) -> None:
    harness.double.user = mod["USER"]
    harness.double.allowed = True
    assert harness.double.user is not None
    assert harness.double.user.phone is None
    assert harness.double.user.email is None
    assert not harness.double.user.direct_contact_disclosure_history


@pytest.mark.parametrize("denial", _DENIALS)
@pytest.mark.parametrize("phase", ["submit", "next"])
async def test_asgi_selected_size_search_and_page_access(
    denial: str, phase: str
) -> None:
    mod = _SEARCH_MOD
    harness = mod["_Harness"]()
    harness.double.rows = _SORT_FIXTURES["_build_price_asgi_rows"]()
    client, transport = _search_client(harness.app)
    async with client:
        chat = _search_chat(client)
        await chat.feed(callback="nav:search")
        await _choose_size(chat, 3)
        if phase == "next":
            await chat.feed(callback=f"src:act:run:{await _token(chat)}")
            assert transport.statuses[-1] == 200 and len(_ids(chat)) == 3
        status, code = _set_denial(harness, mod, denial)
        harness.double.calls.clear()
        action = "act:run" if phase == "submit" else "nav:next"
        await chat.feed(callback=f"src:{action}:{await _token(chat)}")
        assert transport.statuses[-1] == status
        assert transport.response_json[-1]["error"]["code"] == code
        assert transport.request_bodies[-1]["limit"] == 3
        assert transport.offsets[-1] == (0 if phase == "submit" else 3)
        assert not _ids(chat)
        assert "Лот" not in chat.all_texts()
        assert "query" not in harness.double.calls
        assert await chat.state.get_state() is None
        assert await chat.state.get_data() == {}
        _restore_access(harness, mod)
        await chat.feed(callback="nav:search")
        await _choose_size(chat, 3)
        await chat.feed(callback=f"src:act:run:{await _token(chat)}")
        assert transport.statuses[-1] == 200
        assert len(_ids(chat)) == 3
        if phase == "next":
            await chat.feed(callback=f"src:nav:next:{await _token(chat)}")
            assert transport.statuses[-1] == 200
            assert len(_ids(chat)) == 3 and transport.offsets[-1] == 3


@pytest.mark.parametrize("denial", _DENIALS)
async def test_asgi_detail_access_after_page_size_selection(denial: str) -> None:
    mod = _DETAIL_MOD
    harness = mod["_Harness"]()
    transport = _SORT_FIXTURES["_RecordingSortASGITransport"](harness.app)
    settings = MarketplaceClientSettings(
        "http://marketplace.test", mod["GW_TOKEN"], 2.0
    )
    listing_id = mod["LISTING_UUID"]
    search = _FakeSearchPort(SearchPage((_SORT_FIXTURES["_item"](listing_id),)))
    async with HttpDiscoveryGatewayClient(settings, transport=transport) as detail:
        chat = _SortChat(
            search_port=search,
            detail_port=detail,
            user_id=mod["ACTOR_ID"],
            username="detail_actor",
        )
        await chat.feed(callback="nav:search")
        await _choose_size(chat, 3)
        await chat.feed(callback=f"src:act:run:{await _token(chat)}")
        assert _ids(chat) == [listing_id.hex]
        assert search.calls[-1][1].limit == 3
        opener = f"src:open:{listing_id.hex}"
        assert opener in chat.buttons()
        status, code = _set_denial(harness, mod, denial)
        await chat.feed(callback=opener)
        assert transport.statuses == [status]
        assert transport.response_json[-1]["error"]["code"] == code
        assert mod["DRAFT"].title not in chat.all_texts()
        assert "query" not in harness.double.calls
        assert await chat.state.get_state() is None
        assert await chat.state.get_data() == {}
        _restore_access(harness, mod)
        await chat.feed(callback=opener)
        assert transport.statuses == [status, 200]
        assert f"<code>{listing_id}</code>" in chat.all_texts()
        assert len(search.calls) == 1
        harness.double.snapshot = None
        await chat.feed(callback=opener)
        assert transport.statuses[-1] == 404
        assert "Объявление сейчас недоступно." in chat.all_texts()
        assert mod["DRAFT"].title not in chat.all_texts()
        disclosure = chat.all_texts() + harness.logs.getvalue()
        for sentinel in (
            str(mod["PRIVATE_LAT"]),
            str(mod["PRIVATE_LON"]),
            mod["SECRET_FILE_ID"],
            mod["SECRET_PHONE"],
            mod["SECRET_EMAIL"],
        ):
            assert sentinel not in disclosure


async def test_selected_size_current_visibility_empty_retry_and_privacy(
    caplog: pytest.LogCaptureFixture,
) -> None:
    mod = _SEARCH_MOD
    harness = mod["_Harness"]()
    rows = _SORT_FIXTURES["_build_price_asgi_rows"]()
    harness.double.rows = rows
    client, transport = _search_client(harness.app)
    trace_filter = CorrelationIdFilter()
    caplog.handler.addFilter(trace_filter)
    caplog.set_level(logging.INFO, logger="telegram_gateway")
    try:
        async with client:
            chat = _search_chat(client)
            await chat.feed(callback="nav:search")
            await _choose_size(chat, 3)
            await chat.feed(callback=f"src:act:run:{await _token(chat)}")
            first = _ids(chat)
            assert first == [UUID(int=i).hex for i in [2109, 2108, 2107]]
            harness.double.rows = tuple(
                replace(row, availability=replace(row.availability, is_restricted=True))
                if row.availability.listing_id.value == UUID(int=2106)
                else row
                for row in rows
            )
            harness.double.failure = "query"
            await chat.feed(callback=f"src:nav:next:{await _token(chat)}")
            assert transport.statuses[-1] == 503
            assert not _ids(chat) and "временно недоступен" in chat.all_texts()
            assert await chat.state.get_state() == SearchStates.results_error.state
            assert (await chat.state.get_data())["offset"] == 3
            harness.double.failure = None
            await chat.feed(callback=f"src:nav:retry:{await _token(chat)}")
            assert transport.statuses[-1] == 200
            assert _ids(chat) == [UUID(int=i).hex for i in [2105, 2104, 2103]]
            assert transport.offsets == [0, 3, 3]
            harness.double.rows = rows[:2]
            await chat.feed(callback=f"src:nav:retry:{await _token(chat)}")
            assert transport.statuses[-1] == 200
            assert not _ids(chat) and "не найдено" in chat.all_texts()
            assert (await chat.state.get_data())["offset"] == 3
            harness.store.unavailable = True
            await chat.feed(callback=f"src:nav:retry:{await _token(chat)}")
            assert transport.statuses[-1] == 503
            assert not _ids(chat) and "временно недоступен" in chat.all_texts()
            harness.store.unavailable = False
            # Explicitly exhaust the ordinary request quota under the controlled clock.
            for _ in range(26):
                await chat.feed(callback=f"src:nav:retry:{await _token(chat)}")
                assert transport.statuses[-1] == 200
            await chat.feed(callback=f"src:nav:retry:{await _token(chat)}")
            assert transport.statuses[-1] == 429
            assert "слишком часто" in chat.all_texts()
            assert not _ids(chat)
            harness.now += timedelta(seconds=60)
            await chat.feed(callback=f"src:nav:retry:{await _token(chat)}")
            assert transport.statuses[-1] == 200 and "не найдено" in chat.all_texts()
            assert all(body["limit"] == 3 for body in transport.request_bodies)
            assert all(offset == 3 for offset in transport.offsets[1:])
            disclosure = chat.all_texts() + caplog.text + harness.logs.getvalue()
            for sentinel in (
                mod["SECRET_DESC"],
                mod["PRIVATE_CENTER_LON"],
                str(mod["PRIVATE_LISTING_LAT"]),
                mod["SECRET_EMAIL"],
                mod["SECRET_PHONE"],
            ):
                assert sentinel not in disclosure
    finally:
        caplog.handler.removeFilter(trace_filter)


async def test_selected_size_validation_failure_is_not_empty_result() -> None:
    mod = _SEARCH_MOD
    harness = mod["_Harness"]()
    client, transport = _search_client(harness.app)
    actor = type(ACTOR)(mod["ACTOR_ID"], "search_actor")
    async with client:
        chat = _search_chat(client)
        initial = SearchSession(
            actor.telegram_user_id,
            _SORT_FIXTURES["TOKEN"],
            SearchDraft(
                telegram_user_id=actor.telegram_user_id, city_id=mod["CITY_UUID"]
            ),
            city_label=_SORT_FIXTURES["CITY_LABEL"],
        )
        await chat.seed(initial, SearchStates.active)
        await _choose_size(chat, 3)
        harness.double.city = None
        await chat.feed(callback=f"src:act:run:{await _token(chat)}")
        assert transport.statuses == [400]
        assert transport.response_json[-1]["error"]["code"] == "VALIDATION_ERROR"
        assert not _ids(chat)
        assert "проверьте" in chat.all_texts().lower()
        assert "не найдено" not in chat.all_texts()
        assert await chat.state.get_state() == SearchStates.results_error.state
        stored = SearchSession.load(actor, await chat.state.get_data())
        assert stored is not None
        assert stored.draft == replace(initial.draft, limit=3)
        assert stored.city_label == initial.city_label and stored.offset == 0
