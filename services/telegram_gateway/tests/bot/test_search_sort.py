"""Focused Cycle 1 & Cycle 2 ASGI tests for SRC-11c3 Telegram search sort controls."""

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from typing import cast
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from aiogram import Bot, Router
from aiogram.enums import ParseMode
from aiogram.fsm.state import State
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import InlineKeyboardMarkup, Message, Update
from fastapi import FastAPI

from telegram_gateway.bot import search_context
from telegram_gateway.bot import search_filter_rendering as filter_render
from telegram_gateway.bot import search_rendering as render
from telegram_gateway.bot.admin_listings_handlers import AdminListingStates
from telegram_gateway.bot.draft_steps import DraftStates
from telegram_gateway.bot.entry_handlers import RegistrationStates, create_entry_router
from telegram_gateway.bot.listing_moderation_context import ListingModerationStates
from telegram_gateway.bot.moderator_handlers import ModeratorAdminStates
from telegram_gateway.bot.owner_edit_context import OwnerEditStates
from telegram_gateway.bot.owner_listings_actions import OwnerListingStates
from telegram_gateway.bot.profile_handlers import ProfileStates
from telegram_gateway.bot.runtime_routers import create_dispatcher
from telegram_gateway.bot.search_city import CityCatalogPort
from telegram_gateway.bot.search_context import (
    PASSIVE_STATES,
    SEARCH_STATES,
    SearchSession,
    SearchStates,
    is_search_state,
)
from telegram_gateway.bot.search_filter_rendering import parse_filter_callback
from telegram_gateway.bot.search_handlers import create_search_router
from telegram_gateway.bot.settings import GatewayRuntimeSettings
from telegram_gateway.discovery.application.deep_link import PublicListingDetailPort
from telegram_gateway.discovery.application.search import SearchInteraction, SearchPort
from telegram_gateway.discovery.domain.criteria import SearchDraft, SearchSort
from telegram_gateway.discovery.domain.detail import PublicListingDetail
from telegram_gateway.discovery.domain.results import SearchItem, SearchPage
from telegram_gateway.discovery.infrastructure.http_client import (
    HttpDiscoveryGatewayClient,
)
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import (
    GatewayContractError,
    GatewayEntryResponse,
    GatewayRegistrationRequest,
    GatewayRegistrationState,
    GatewayUserSummary,
    IdentityGatewayPort,
)
from telegram_gateway.identity.contract import (
    GatewayContractErrorCode as Code,
)
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
from telegram_gateway.listings.draft_contract import GatewayCityOption
from telegram_gateway.listings.draft_values import (
    GatewayContactMode as ContactMode,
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
from telegram_gateway.logging import CorrelationIdFilter

pytestmark = pytest.mark.anyio

SETTINGS = GatewayRuntimeSettings.from_env(
    {
        "TELEGRAM_BOT_TOKEN": "42:" + "fake_sort_token_" * 2,
        "GATEWAY_MARKETPLACE_BASE_URL": "http://marketplace.test",
        "GATEWAY_MARKETPLACE_SERVICE_TOKEN": "fake-gateway-service-token-c3",
        "GATEWAY_REDIS_URL": "redis://gateway_fsm:disposable-pass@127.0.0.1/0",
        "GATEWAY_TERMS_VERSION": "terms-v1",
        "GATEWAY_PRIVACY_NOTICE_VERSION": "privacy-v1",
    }
)
ACTOR = Actor(77, "sort_renter")
TOKEN = "0123456789abcdef"
_STALE = "Эта кнопка устарела или недоступна."
_UNAVAILABLE = "Эта кнопка недоступна."
CITY_ID = UUID("00000000-0000-4000-8000-0000000000ab")
CITY_LABEL = "Киров, Кировская область"
LISTING_ID = UUID("550e8400-e29b-41d4-a716-446655440000")
CREATED_AT = datetime(2026, 2, 1, 10, 0, tzinfo=UTC)
UPDATED_AT = datetime(2026, 2, 2, 12, 0, tzinfo=UTC)
LAT = Decimal("55.751244")
LON = Decimal("37.618423")
SECRET_KW = "приватный_запрос <tag>&\"'"
USER_SUMMARY = GatewayUserSummary(UUID(int=1), "Анна", "sort_renter")
CURRENT_ENTRY = GatewayEntryResponse(
    GatewayRegistrationState.REGISTERED_CURRENT, USER_SUMMARY
)
LEGAL_ENTRY = GatewayEntryResponse(
    GatewayRegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS, None
)

FOREIGN_STATES: tuple[State, ...] = (
    *RegistrationStates.__all_states__,
    *ProfileStates.__all_states__,
    *ModeratorAdminStates.__all_states__,
    *DraftStates.__all_states__,
    *OwnerListingStates.__all_states__,
    *OwnerEditStates.__all_states__,
    *ListingModerationStates.__all_states__,
    *AdminListingStates.__all_states__,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _choosing_sort_state() -> State:
    value = getattr(SearchStates, "choosing_sort", None)
    assert isinstance(value, State), "Expected SearchStates.choosing_sort to exist"
    return value


def _state_by_name(name: str) -> State:
    value = getattr(SearchStates, name, None)
    assert isinstance(value, State), f"Expected SearchStates.{name} to exist"
    return value


def _draft(
    *,
    keyword: str | None = SECRET_KW,
    city_id: UUID | None = CITY_ID,
    currency: Currency | None = None,
    period_unit: Unit | None = None,
    min_price: Decimal | None = None,
    max_price: Decimal | None = None,
    latitude: Decimal | None = None,
    longitude: Decimal | None = None,
    radius_km: int | None = None,
    sort: SearchSort = SearchSort.NEWEST,
) -> SearchDraft:
    return SearchDraft(
        telegram_user_id=ACTOR.telegram_user_id,
        keyword=keyword,
        city_id=city_id,
        latitude=latitude,
        longitude=longitude,
        radius_km=radius_km,
        currency=currency,
        period_unit=period_unit,
        min_price=min_price,
        max_price=max_price,
        sort=sort,
        limit=5,
    )


def _session(
    draft: SearchDraft,
    *,
    offset: int = 10,
    has_more: bool = True,
    token: str = TOKEN,
) -> SearchSession:
    label = CITY_LABEL if draft.city_id is not None else None
    return SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token=token,
        draft=draft,
        city_label=label,
        offset=offset,
        has_more=has_more,
    )


def _detail(listing_id: UUID = LISTING_ID) -> PublicListingDetail:
    return PublicListingDetail(
        listing_id=listing_id,
        title="Дрель ударная",
        description="Исправная дрель в кейсе.",
        rental_terms="Возврат в чистом виде.",
        category=Category.TOOLS,
        amount=Decimal("0.00"),
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        city_label=CITY_LABEL,
        photo_positions=(0,),
        contact_mode=ContactMode.IN_BOT_ONLY,
        created_at=CREATED_AT,
        updated_at=UPDATED_AT,
    )


def _item(listing_id: UUID = LISTING_ID) -> SearchItem:
    return SearchItem(
        listing_id=listing_id,
        title="Дрель ударная",
        category=Category.TOOLS,
        amount=Decimal("0.00"),
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        city_label=CITY_LABEL,
        photo_count=1,
        created_at=CREATED_AT,
        distance_bucket_km=None,
    )


def _make_message() -> tuple[Message, AsyncMock]:
    answer = AsyncMock()
    message = cast(Message, type("_FakeMsg", (), {"answer": answer})())
    return message, answer


def _reply_text(answer: AsyncMock) -> str:
    assert answer.await_count == 1
    assert answer.await_args is not None
    return str(answer.await_args.args[0])


def _reply_buttons(answer: AsyncMock) -> list[tuple[str, str]]:
    assert answer.await_count == 1
    assert answer.await_args is not None
    kwargs = answer.await_args.kwargs
    assert kwargs["parse_mode"] == ParseMode.HTML
    markup = kwargs["reply_markup"]
    assert isinstance(markup, InlineKeyboardMarkup)
    result: list[tuple[str, str]] = []
    for row in markup.inline_keyboard:
        for button in row:
            data = button.callback_data
            assert isinstance(data, str)
            assert len(data.encode("utf-8")) <= 64
            result.append((button.text, data))
    return result


class _FakeIdentityPort(IdentityGatewayPort):
    def __init__(self, response: GatewayEntryResponse = CURRENT_ENTRY) -> None:
        self.response = response
        self.calls: list[tuple[Actor, str | None]] = []

    async def enter(
        self, actor: Actor, *, correlation_id: str | None = None
    ) -> GatewayEntryResponse:
        self.calls.append((actor, correlation_id))
        return self.response

    async def register(
        self,
        actor: Actor,
        request: GatewayRegistrationRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayUserSummary:
        return GatewayUserSummary(UUID(int=1), request.display_name)


class _FakeSearchPort(SearchPort):
    def __init__(self, *outcomes: SearchPage | Code) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[Actor, SearchDraft, int]] = []

    async def search(self, actor: Actor, draft: SearchDraft, offset: int) -> SearchPage:
        self.calls.append((actor, draft, offset))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Code):
            raise GatewayContractError(outcome, correlation_id="trace-sort")
        return outcome


class _FakeDetailPort(PublicListingDetailPort):
    def __init__(self, *outcomes: PublicListingDetail | None | Code) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[Actor, UUID, str | None]] = []

    async def get_public_listing_detail(
        self,
        actor: Actor,
        listing_id: UUID,
        *,
        correlation_id: str | None = None,
    ) -> PublicListingDetail | None:
        self.calls.append((actor, listing_id, correlation_id))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Code):
            raise GatewayContractError(outcome, correlation_id=correlation_id)
        return outcome


class _FakeCityCatalog:
    def __init__(self) -> None:
        self.calls: list[tuple[Actor, str | None, str | None, str | None]] = []

    async def list_cities(
        self,
        actor: Actor,
        *,
        country_code: str | None = None,
        query: str | None = None,
        correlation_id: str | None = None,
    ) -> tuple[GatewayCityOption, ...]:
        self.calls.append((actor, country_code, query, correlation_id))
        return (
            GatewayCityOption(CITY_ID, "RU", "Киров", "Кировская область", CITY_LABEL),
        )


class _SortChat:
    """Isolated search dispatcher harness with downstream message sentinel."""

    def __init__(
        self,
        *,
        city_catalog: CityCatalogPort | None = None,
        search_port: SearchPort | None = None,
        detail_port: PublicListingDetailPort | None = None,
        identity_port: _FakeIdentityPort | None = None,
        user_id: int = ACTOR.telegram_user_id,
        username: str | None = ACTOR.telegram_username,
    ) -> None:
        self.catalog = city_catalog
        self.search_port = search_port or _FakeSearchPort()
        self.detail_port = detail_port or _FakeDetailPort()
        self.identity = identity_port or _FakeIdentityPort()
        self.entry = EntryInteractionService(self.identity)
        self.session = AsyncMock()
        self.bot = Bot(SETTINGS.bot_token, session=self.session)
        self.dispatcher = create_dispatcher(MemoryStorage())
        self.sentinel_hits: list[Message] = []

        sentinel = Router(name="downstream_sentinel")

        async def _catch_all(message: Message) -> None:
            self.sentinel_hits.append(message)

        sentinel.message.register(_catch_all)
        self.dispatcher.include_routers(
            create_search_router(
                SearchInteraction(self.search_port),
                self.detail_port,
                self.entry,
                city_catalog=city_catalog,
            ),
            create_entry_router(self.entry, SETTINGS),
            sentinel,
        )
        self.user_id = user_id
        self.state = self.dispatcher.fsm.get_context(
            bot=self.bot,
            chat_id=user_id,
            user_id=user_id,
        )
        self.sender: dict[str, object] = {
            "id": user_id,
            "first_name": "Анна",
            "is_bot": False,
        }
        if username is not None:
            self.sender["username"] = username
        self.chat_type = "private"
        self.update_id = 0

    async def feed(
        self,
        *,
        callback: str | None = None,
        text: str | None = None,
        extra_message: dict[str, object] | None = None,
    ) -> None:
        self.update_id += 1
        self.session.reset_mock()
        self.sentinel_hits.clear()
        message: dict[str, object] = {
            "message_id": self.update_id,
            "date": 123,
            "chat": {"type": self.chat_type, "id": self.user_id},
            "from": self.sender,
        }
        if text is not None:
            message["text"] = text
        if extra_message:
            message.update(extra_message)
        if callback is None:
            event: dict[str, object] = {"message": message}
        else:
            event = {
                "callback_query": {
                    "id": f"click-{self.update_id}",
                    "chat_instance": "chat",
                    "from": self.sender,
                    "data": callback,
                    "message": message
                    | {"from": {"id": 42, "first_name": "Bot", "is_bot": True}},
                }
            }
        await self.dispatcher.feed_update(
            self.bot, Update.model_validate({"update_id": self.update_id, **event})
        )

    @property
    def answers(self) -> list[AnswerCallbackQuery]:
        return [
            call.args[1]
            for call in self.session.await_args_list
            if isinstance(call.args[1], AnswerCallbackQuery)
        ]

    @property
    def messages(self) -> list[SendMessage]:
        sent = [
            call.args[1]
            for call in self.session.await_args_list
            if isinstance(call.args[1], SendMessage)
        ]
        for item in sent:
            assert item.parse_mode == ParseMode.HTML
        return sent

    def all_texts(self) -> str:
        return "\n".join(msg.text for msg in self.messages)

    def buttons(self) -> dict[str, str]:
        markup = self.messages[-1].reply_markup
        assert isinstance(markup, InlineKeyboardMarkup)
        result: dict[str, str] = {}
        for row in markup.inline_keyboard:
            for button in row:
                data = button.callback_data
                assert isinstance(data, str)
                assert len(data.encode("utf-8")) <= 64
                result[data] = button.text
        return result

    def ordered_buttons(self) -> list[tuple[str, str]]:
        markup = self.messages[-1].reply_markup
        assert isinstance(markup, InlineKeyboardMarkup)
        result: list[tuple[str, str]] = []
        for row in markup.inline_keyboard:
            for button in row:
                data = button.callback_data
                assert isinstance(data, str)
                assert len(data.encode("utf-8")) <= 64
                result.append((button.text, data))
        return result

    def all_callbacks(self) -> list[str]:
        callbacks: list[str] = []
        for msg in self.messages:
            markup = msg.reply_markup
            if isinstance(markup, InlineKeyboardMarkup):
                for row in markup.inline_keyboard:
                    for button in row:
                        data = button.callback_data
                        assert isinstance(data, str)
                        assert len(data.encode("utf-8")) <= 64
                        callbacks.append(data)
        return callbacks

    async def seed(self, session: SearchSession, state: State) -> None:
        await self.state.set_data(session.to_storage())
        await self.state.set_state(state)


# --- Group 1: Sort callback grammar & strict 64-byte bounds ---


@pytest.mark.parametrize(
    ("raw", "expected", "expected_bytes"),
    [
        (f"src:flt:sort:{TOKEN}", ["flt", "sort", TOKEN], 29),
        (f"src:sort:NEWEST:{TOKEN}", ["sort", "NEWEST", TOKEN], 32),
        (f"src:sort:PRICE_ASC:{TOKEN}", ["sort", "PRICE_ASC", TOKEN], 35),
        (f"src:sort:PRICE_DESC:{TOKEN}", ["sort", "PRICE_DESC", TOKEN], 36),
        (f"src:sort:DISTANCE_ASC:{TOKEN}", ["sort", "DISTANCE_ASC", TOKEN], 38),
    ],
)
def test_parse_sort_callbacks_valid_and_within_64_bytes(
    raw: str, expected: list[str], expected_bytes: int
) -> None:
    encoded = raw.encode("utf-8")
    assert len(encoded) == expected_bytes
    assert len(encoded) <= 64
    assert parse_filter_callback(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        f"src:flt:radius:{TOKEN}",
        f"src:flt:sort:{TOKEN.upper()}",
        f"src:flt:sort:{TOKEN[:-1]}",
        f"src:flt:sort:{TOKEN}:extra",
        f"src:sort:OLDEST:{TOKEN}",
        f"src:sort:PRICE:{TOKEN}",
        f"src:sort:newest:{TOKEN}",
        f"src:sort:price_asc:{TOKEN}",
        f"src:sort:DISTANCE_DESC:{TOKEN}",
        f"src:sort:NEWEST:{TOKEN.upper()}",
        f"src:sort:NEWEST:{TOKEN[:-1]}",
        f"src:sort:NEWEST:{TOKEN}0",
        "src:sort:NEWEST",
        f"src:sort:NEWEST:{TOKEN}\n",
        f"src:sort:NEWEST:{TOKEN}:extra",
        "src:sort:NEWEST:" + "ё" * 16,
        "src:sort:\ud800",
        "src:sort:" + "A" * 56,
    ],
)
def test_parse_sort_callbacks_rejects_malformed_unknown_and_radius(raw: str) -> None:
    assert parse_filter_callback(raw) is None


# --- Group 2: State inventory, prerequisite helpers & storage consistency ---


def test_choosing_sort_state_registered_in_seventeen_total_and_thirteen_passive() -> (
    None
):
    choosing_sort = _choosing_sort_state()
    assert len(SEARCH_STATES) == 17
    assert len(PASSIVE_STATES) == 13
    assert choosing_sort.state in SEARCH_STATES
    assert choosing_sort in PASSIVE_STATES
    assert is_search_state(choosing_sort.state) is True


def test_choosing_sort_enforces_clean_city_transient_consistency_and_18_keys() -> None:
    choosing_sort = _choosing_sort_state()
    clean = _session(_draft(currency=Currency.RUB, period_unit=Unit.DAY))
    assert len(clean.to_storage()) == 18
    assert clean.is_consistent_with(choosing_sort.state) is True

    with_candidates = clean.with_city_candidates(((CITY_ID, CITY_LABEL),), "Киров")
    with_error = clean.with_city_error("Киров")
    assert with_candidates.is_consistent_with(choosing_sort.state) is False
    assert with_error.is_consistent_with(choosing_sort.state) is False


def test_sort_prerequisite_helpers_and_exported_labels() -> None:
    has_price_unit = getattr(search_context, "has_price_unit", None)
    has_radius = getattr(search_context, "has_radius", None)
    sort_labels = getattr(render, "SORT_LABELS", None)
    assert callable(has_price_unit), "Expected search_context.has_price_unit"
    assert callable(has_radius), "Expected search_context.has_radius"
    assert sort_labels == {
        SearchSort.NEWEST: "Сначала новые",
        SearchSort.PRICE_ASC: "Сначала дешевле",
        SearchSort.PRICE_DESC: "Сначала дороже",
        SearchSort.DISTANCE_ASC: "Сначала ближе",
    }

    plain = _draft()
    unit_only = _draft(currency=Currency.RUB, period_unit=Unit.DAY)
    zero_price = _draft(
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        min_price=Decimal("0.00"),
        max_price=Decimal("0.00"),
    )
    valid_radius = _draft(latitude=LAT, longitude=LON, radius_km=10)
    zero_coords = _draft(latitude=Decimal("0"), longitude=Decimal("0"), radius_km=1)

    assert has_price_unit(plain) is False
    assert has_price_unit(unit_only) is True
    assert has_price_unit(zero_price) is True
    assert has_radius(plain) is False
    assert has_radius(valid_radius) is True
    assert has_radius(zero_coords) is True


# --- Group 3: Hub & Sort picker rendering (eligibility + privacy) ---


async def test_show_sort_picker_renders_exact_eligible_options_and_hides_secrets() -> (
    None
):
    show_sort_picker = getattr(filter_render, "show_sort_picker", None)
    assert callable(show_sort_picker), "Expected show_sort_picker to exist"
    picker = cast(Callable[[Message, SearchSession], Awaitable[None]], show_sort_picker)

    # 1. Neither price unit nor radius: NEWEST only + Russian unit hint; no radius UI.
    msg1, ans1 = _make_message()
    await picker(msg1, _session(_draft()))
    text1 = _reply_text(ans1)
    assert "<b>Сортировка</b>" in text1
    assert "Сначала новые" in text1
    assert "валют" in text1.lower() and "период" in text1.lower()
    assert "радиус" not in text1.lower()
    assert TOKEN not in text1
    assert _reply_buttons(ans1) == [
        ("Сначала новые", f"src:sort:NEWEST:{TOKEN}"),
        ("К фильтрам", f"src:act:filters:{TOKEN}"),
        ("Отменить поиск", f"src:act:cancel:{TOKEN}"),
    ]

    # 2. Unit-only price, no radius: NEWEST + PRICE_ASC + PRICE_DESC; no DISTANCE_ASC.
    msg2, ans2 = _make_message()
    await picker(msg2, _session(_draft(currency=Currency.RUB, period_unit=Unit.DAY)))
    text2 = _reply_text(ans2)
    assert "валют" not in text2.lower()
    assert "радиус" not in text2.lower()
    assert _reply_buttons(ans2) == [
        ("Сначала новые", f"src:sort:NEWEST:{TOKEN}"),
        ("Сначала дешевле", f"src:sort:PRICE_ASC:{TOKEN}"),
        ("Сначала дороже", f"src:sort:PRICE_DESC:{TOKEN}"),
        ("К фильтрам", f"src:act:filters:{TOKEN}"),
        ("Отменить поиск", f"src:act:cancel:{TOKEN}"),
    ]

    # 3. Valid zero-coordinate radius without unit: NEWEST + DISTANCE_ASC + unit hint.
    msg3, ans3 = _make_message()
    await picker(
        msg3,
        _session(_draft(latitude=Decimal("0"), longitude=Decimal("0"), radius_km=1)),
    )
    text3 = _reply_text(ans3)
    assert "валют" in text3.lower() and "период" in text3.lower()
    assert _reply_buttons(ans3) == [
        ("Сначала новые", f"src:sort:NEWEST:{TOKEN}"),
        ("Сначала ближе", f"src:sort:DISTANCE_ASC:{TOKEN}"),
        ("К фильтрам", f"src:act:filters:{TOKEN}"),
        ("Отменить поиск", f"src:act:cancel:{TOKEN}"),
    ]

    # 4. Both unit + valid radius: all 4 sorts, zero private coordinate/id/token leaks.
    msg4, ans4 = _make_message()
    full_draft = _draft(
        currency=Currency.EUR,
        period_unit=Unit.WEEK,
        min_price=Decimal("0.00"),
        latitude=LAT,
        longitude=LON,
        radius_km=10,
        sort=SearchSort.DISTANCE_ASC,
    )
    await picker(msg4, _session(full_draft))
    text4 = _reply_text(ans4)
    btns4 = _reply_buttons(ans4)
    assert "Текущая сортировка: Сначала ближе" in text4
    assert btns4 == [
        ("Сначала новые", f"src:sort:NEWEST:{TOKEN}"),
        ("Сначала дешевле", f"src:sort:PRICE_ASC:{TOKEN}"),
        ("Сначала дороже", f"src:sort:PRICE_DESC:{TOKEN}"),
        ("Сначала ближе", f"src:sort:DISTANCE_ASC:{TOKEN}"),
        ("К фильтрам", f"src:act:filters:{TOKEN}"),
        ("Отменить поиск", f"src:act:cancel:{TOKEN}"),
    ]
    for secret in (
        str(LAT),
        str(LON),
        str(CITY_ID),
        CITY_ID.hex,
        SECRET_KW,
        TOKEN,
    ):
        assert secret not in text4
    for _, cb in btns4:
        for secret in (str(LAT), str(LON), str(CITY_ID), CITY_ID.hex, SECRET_KW):
            assert secret not in cb


@pytest.mark.parametrize("wired", [True, False])
async def test_hub_sort_button_and_city_enabled_preserved_across_sort_roundtrip(
    wired: bool,
) -> None:
    choosing_sort = _choosing_sort_state()
    chat = _SortChat(city_catalog=_FakeCityCatalog() if wired else None)

    def _assert_hub() -> str:
        btns = chat.ordered_buttons()
        labels = [label for label, _ in btns]
        assert "Сортировка" in labels
        assert labels.index("Цена") < labels.index("Сортировка")
        assert labels.index("Сортировка") < labels.index("Найти объявления")
        city_cbs = [cb for _, cb in btns if cb.startswith("src:flt:city:")]
        assert (len(city_cbs) == 1) is wired
        sort_cb = next(cb for _, cb in btns if cb.startswith("src:flt:sort:"))
        return sort_cb.rsplit(":", 1)[-1]

    await chat.feed(callback="nav:search")
    t0 = _assert_hub()

    # Open sort picker -> select NEWEST -> return to hub preserving city_enabled.
    await chat.feed(callback=f"src:flt:sort:{t0}")
    assert len(chat.answers) == 1 and chat.answers[0].text is None
    assert await chat.state.get_state() == choosing_sort.state
    t1 = str((await chat.state.get_data())["token"])
    assert t1 != t0
    await chat.feed(callback=f"src:sort:NEWEST:{t1}")
    assert await chat.state.get_state() == SearchStates.active.state
    t2 = _assert_hub()
    assert t2 != t1

    # Open sort picker -> escape via "К фильтрам" -> return preserving city_enabled.
    await chat.feed(callback=f"src:flt:sort:{t2}")
    t3 = str((await chat.state.get_data())["token"])
    await chat.feed(callback=f"src:act:filters:{t3}")
    assert await chat.state.get_state() == SearchStates.active.state
    _assert_hub()


# --- Group 4: Sort transitions, no-op vs offset reset & filter interactions ---


async def test_sort_transitions_noop_preserves_offset_and_change_resets_offset() -> (
    None
):
    choosing_sort = _choosing_sort_state()
    chat = _SortChat()
    unit_draft = _draft(
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        min_price=Decimal("0.00"),
        sort=SearchSort.NEWEST,
    )
    seeded = _session(unit_draft, offset=10, has_more=True)
    await chat.seed(seeded, SearchStates.active)

    # Enter choosing_sort -> rotates token, rejects stale hub token, zero reads.
    await chat.feed(callback=f"src:flt:sort:{TOKEN}")
    assert await chat.state.get_state() == choosing_sort.state
    t1 = str((await chat.state.get_data())["token"])
    assert t1 != TOKEN
    await chat.feed(callback=f"src:flt:sort:{TOKEN}")
    assert len(chat.answers) == 1 and chat.answers[0].text == _STALE

    # Re-selecting identical NEWEST rotates token and preserves offset/has_more.
    await chat.feed(callback=f"src:sort:NEWEST:{t1}")
    assert await chat.state.get_state() == SearchStates.active.state
    same = SearchSession.load(ACTOR, await chat.state.get_data())
    assert same is not None
    assert same.draft == unit_draft
    assert same.city_label == CITY_LABEL
    assert same.offset == 10
    assert same.has_more is True
    assert same.token != t1

    # Changing sort to PRICE_ASC resets offset=0, has_more=False, keeps filters.
    await chat.feed(callback=f"src:flt:sort:{same.token}")
    t2 = str((await chat.state.get_data())["token"])
    await chat.feed(callback=f"src:sort:PRICE_ASC:{t2}")
    assert await chat.state.get_state() == SearchStates.active.state
    asc = SearchSession.load(ACTOR, await chat.state.get_data())
    assert asc is not None
    assert asc.draft == replace(unit_draft, sort=SearchSort.PRICE_ASC)
    assert asc.city_label == CITY_LABEL
    assert asc.offset == 0
    assert asc.has_more is False
    assert asc.token != t2
    assert "Сортировка: Сначала дешевле" in chat.all_texts()

    # Changing sort to PRICE_DESC updates draft and hub display cleanly.
    await chat.feed(callback=f"src:flt:sort:{asc.token}")
    t3 = str((await chat.state.get_data())["token"])
    await chat.feed(callback=f"src:sort:PRICE_DESC:{t3}")
    desc = SearchSession.load(ACTOR, await chat.state.get_data())
    assert desc is not None
    assert desc.draft == replace(unit_draft, sort=SearchSort.PRICE_DESC)
    assert desc.offset == 0
    assert desc.has_more is False
    assert "Сортировка: Сначала дороже" in chat.all_texts()


@pytest.mark.parametrize(
    ("lat", "lon", "radius"),
    [
        (LAT, LON, 10),
        (Decimal("0"), Decimal("0"), 1),
    ],
)
async def test_distance_sort_selectable_for_valid_radius_including_zero_coords(
    lat: Decimal, lon: Decimal, radius: int
) -> None:
    chat = _SortChat()
    rad_draft = _draft(latitude=lat, longitude=lon, radius_km=radius)
    await chat.seed(_session(rad_draft, offset=5, has_more=True), SearchStates.active)

    await chat.feed(callback=f"src:flt:sort:{TOKEN}")
    t1 = str((await chat.state.get_data())["token"])
    assert f"src:sort:DISTANCE_ASC:{t1}" in chat.buttons()
    if lat != 0:
        assert str(lat) not in chat.all_texts() and str(lon) not in chat.all_texts()

    await chat.feed(callback=f"src:sort:DISTANCE_ASC:{t1}")
    assert await chat.state.get_state() == SearchStates.active.state
    updated = SearchSession.load(ACTOR, await chat.state.get_data())
    assert updated is not None
    assert updated.draft == replace(rad_draft, sort=SearchSort.DISTANCE_ASC)
    assert updated.offset == 0
    assert updated.has_more is False
    assert "Сортировка: Сначала ближе" in chat.all_texts()
    if lat != 0:
        assert str(lat) not in chat.all_texts() and str(lon) not in chat.all_texts()


async def test_price_sort_interactions_with_bounds_unit_switch_clear_and_reset() -> (
    None
):
    chat = _SortChat()
    priced = _draft(
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        min_price=Decimal("0.00"),
        max_price=Decimal("500.00"),
        sort=SearchSort.PRICE_ASC,
    )
    await chat.seed(_session(priced), SearchStates.price_menu)

    # Clearing min_price or max_price preserves PRICE_ASC.
    await chat.feed(callback=f"src:clr:pmin:{TOKEN}")
    s1 = SearchSession.load(ACTOR, await chat.state.get_data())
    assert s1 is not None and s1.draft.sort is SearchSort.PRICE_ASC
    await chat.feed(callback=f"src:clr:pmax:{s1.token}")
    s2 = SearchSession.load(ACTOR, await chat.state.get_data())
    assert s2 is not None and s2.draft.sort is SearchSort.PRICE_ASC

    # Switching (RUB, DAY) -> (USD, MONTH) preserves PRICE_ASC and clears bounds.
    await chat.feed(callback=f"src:pbnd:unit:{s2.token}")
    t_cur = str((await chat.state.get_data())["token"])
    await chat.feed(callback=f"src:pcur:USD:{t_cur}")
    t_per = str((await chat.state.get_data())["token"])
    await chat.feed(callback=f"src:punit:USD:MONTH:{t_per}")
    s3 = SearchSession.load(ACTOR, await chat.state.get_data())
    assert s3 is not None
    assert s3.draft.currency is Currency.USD
    assert s3.draft.period_unit is Unit.MONTH
    assert s3.draft.sort is SearchSort.PRICE_ASC

    # Clearing full price resets PRICE_ASC -> NEWEST with explicit Russian notice.
    await chat.feed(callback=f"src:clr:price:{s3.token}")
    s4 = SearchSession.load(ACTOR, await chat.state.get_data())
    assert s4 is not None
    assert s4.draft.sort is SearchSort.NEWEST
    assert "Фильтр цены сброшен, сортировка возвращена к «Сначала новые»." in (
        chat.all_texts()
    )

    # Full filter reset from active hub also resets PRICE_DESC -> NEWEST.
    desc = replace(priced, sort=SearchSort.PRICE_DESC)
    await chat.seed(_session(desc), SearchStates.active)
    await chat.feed(callback=f"src:act:reset:{TOKEN}")
    s5 = SearchSession.load(ACTOR, await chat.state.get_data())
    assert s5 is not None
    assert s5.draft == SearchDraft(telegram_user_id=ACTOR.telegram_user_id)
    assert s5.offset == 0


# --- Group 5: Screen, token, forgery, passive, foreign FSM & auth gating ---


@pytest.mark.parametrize(
    ("draft", "forged_callback"),
    [
        (_draft(), f"src:sort:PRICE_ASC:{TOKEN}"),
        (_draft(), f"src:sort:PRICE_DESC:{TOKEN}"),
        (_draft(), f"src:sort:DISTANCE_ASC:{TOKEN}"),
        (
            _draft(currency=Currency.RUB, period_unit=Unit.DAY),
            f"src:sort:DISTANCE_ASC:{TOKEN}",
        ),
        (
            _draft(
                currency=Currency.RUB,
                period_unit=Unit.DAY,
                sort=SearchSort.PRICE_ASC,
            ),
            f"src:sort:DISTANCE_ASC:{TOKEN}",
        ),
        (
            _draft(
                currency=Currency.RUB,
                period_unit=Unit.DAY,
                sort=SearchSort.PRICE_DESC,
            ),
            f"src:sort:DISTANCE_ASC:{TOKEN}",
        ),
        (
            _draft(latitude=LAT, longitude=LON, radius_km=10),
            f"src:sort:PRICE_ASC:{TOKEN}",
        ),
        (
            _draft(latitude=LAT, longitude=LON, radius_km=10),
            f"src:sort:PRICE_DESC:{TOKEN}",
        ),
        (
            _draft(
                latitude=LAT,
                longitude=LON,
                radius_km=10,
                sort=SearchSort.DISTANCE_ASC,
            ),
            f"src:sort:PRICE_ASC:{TOKEN}",
        ),
        (
            _draft(
                latitude=LAT,
                longitude=LON,
                radius_km=10,
                sort=SearchSort.DISTANCE_ASC,
            ),
            f"src:sort:PRICE_DESC:{TOKEN}",
        ),
    ],
)
async def test_forged_unoffered_sort_callbacks_rejected_without_mutation_or_fallback(
    draft: SearchDraft, forged_callback: str
) -> None:
    choosing_sort = _choosing_sort_state()
    catalog = _FakeCityCatalog()
    search_port = _FakeSearchPort(SearchPage((_item(),)))
    detail_port = _FakeDetailPort(_detail())
    chat = _SortChat(
        city_catalog=catalog, search_port=search_port, detail_port=detail_port
    )
    seeded = _session(draft)
    await chat.seed(seeded, choosing_sort)

    await chat.feed(callback=forged_callback)

    assert len(chat.answers) == 1 and chat.answers[0].text == _STALE
    assert not chat.messages
    assert await chat.state.get_state() == choosing_sort.state
    assert await chat.state.get_data() == seeded.to_storage()
    assert not catalog.calls
    assert not search_port.calls
    assert not detail_port.calls
    assert not chat.identity.calls


async def test_stale_picker_token_rejected_on_choosing_sort_without_mutation() -> None:
    choosing_sort = _choosing_sort_state()
    catalog = _FakeCityCatalog()
    search_port = _FakeSearchPort(SearchPage((_item(),)))
    detail_port = _FakeDetailPort(_detail())
    chat = _SortChat(
        city_catalog=catalog, search_port=search_port, detail_port=detail_port
    )
    unit_draft = _draft(
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        min_price=Decimal("0.00"),
        sort=SearchSort.NEWEST,
    )
    await chat.seed(_session(unit_draft, offset=10, has_more=True), SearchStates.active)

    # First picker visit issues t_picker_1 where PRICE_ASC is eligible.
    await chat.feed(callback=f"src:flt:sort:{TOKEN}")
    assert await chat.state.get_state() == choosing_sort.state
    t_picker_1 = await _current_token(chat)
    assert f"src:sort:PRICE_ASC:{t_picker_1}" in chat.buttons()

    # Return to hub and reopen picker -> rotates to t_picker_2 on choosing_sort.
    await chat.feed(callback=f"src:act:filters:{t_picker_1}")
    t_hub = await _current_token(chat)
    await chat.feed(callback=f"src:flt:sort:{t_hub}")
    assert await chat.state.get_state() == choosing_sort.state
    t_picker_2 = await _current_token(chat)
    assert t_picker_2 != t_picker_1
    before_storage = await chat.state.get_data()

    # Replay otherwise eligible PRICE_ASC with previous picker token t_picker_1.
    await chat.feed(callback=f"src:sort:PRICE_ASC:{t_picker_1}")
    assert len(chat.answers) == 1 and chat.answers[0].text == _STALE
    assert not chat.messages
    assert await chat.state.get_state() == choosing_sort.state
    assert await chat.state.get_data() == before_storage
    assert not catalog.calls
    assert not search_port.calls
    assert not detail_port.calls
    assert not chat.identity.calls

    # Current picker token t_picker_2 succeeds on the exact same screen.
    await chat.feed(callback=f"src:sort:PRICE_ASC:{t_picker_2}")
    assert await chat.state.get_state() == SearchStates.active.state
    committed = SearchSession.load(ACTOR, await chat.state.get_data())
    assert committed is not None
    assert committed.draft == replace(unit_draft, sort=SearchSort.PRICE_ASC)
    assert committed.offset == 0


@pytest.mark.parametrize(
    ("state_name", "callback"),
    [
        # src:sort:* forbidden across all 16 other search states even with full draft.
        ("active", f"src:sort:NEWEST:{TOKEN}"),
        ("active", f"src:sort:PRICE_ASC:{TOKEN}"),
        ("active", f"src:sort:DISTANCE_ASC:{TOKEN}"),
        ("results", f"src:sort:NEWEST:{TOKEN}"),
        ("results_error", f"src:sort:NEWEST:{TOKEN}"),
        ("detail", f"src:sort:NEWEST:{TOKEN}"),
        ("awaiting_keyword", f"src:sort:NEWEST:{TOKEN}"),
        ("choosing_currency", f"src:sort:NEWEST:{TOKEN}"),
        ("choosing_period_rub", f"src:sort:NEWEST:{TOKEN}"),
        ("choosing_period_usd", f"src:sort:NEWEST:{TOKEN}"),
        ("choosing_period_eur", f"src:sort:NEWEST:{TOKEN}"),
        ("price_menu", f"src:sort:PRICE_ASC:{TOKEN}"),
        ("awaiting_min_price", f"src:sort:NEWEST:{TOKEN}"),
        ("awaiting_max_price", f"src:sort:NEWEST:{TOKEN}"),
        ("awaiting_city_query", f"src:sort:NEWEST:{TOKEN}"),
        ("choosing_city", f"src:sort:NEWEST:{TOKEN}"),
        ("city_error", f"src:sort:NEWEST:{TOKEN}"),
        ("choosing_page_size", f"src:sort:NEWEST:{TOKEN}"),
        # src:flt:sort forbidden across all 16 non-active search states.
        ("results", f"src:flt:sort:{TOKEN}"),
        ("results_error", f"src:flt:sort:{TOKEN}"),
        ("detail", f"src:flt:sort:{TOKEN}"),
        ("awaiting_keyword", f"src:flt:sort:{TOKEN}"),
        ("choosing_currency", f"src:flt:sort:{TOKEN}"),
        ("choosing_period_rub", f"src:flt:sort:{TOKEN}"),
        ("choosing_period_usd", f"src:flt:sort:{TOKEN}"),
        ("choosing_period_eur", f"src:flt:sort:{TOKEN}"),
        ("price_menu", f"src:flt:sort:{TOKEN}"),
        ("awaiting_min_price", f"src:flt:sort:{TOKEN}"),
        ("awaiting_max_price", f"src:flt:sort:{TOKEN}"),
        ("awaiting_city_query", f"src:flt:sort:{TOKEN}"),
        ("choosing_city", f"src:flt:sort:{TOKEN}"),
        ("city_error", f"src:flt:sort:{TOKEN}"),
        ("choosing_sort", f"src:flt:sort:{TOKEN}"),
        ("choosing_page_size", f"src:flt:sort:{TOKEN}"),
        ("choosing_sort", f"src:flt:size:{TOKEN}"),
        ("choosing_sort", f"src:size:3:{TOKEN}"),
        # Unoffered hub/nav/price/city/exit callbacks forbidden on choosing_sort.
        ("choosing_sort", f"src:act:run:{TOKEN}"),
        ("choosing_sort", f"src:act:reset:{TOKEN}"),
        ("choosing_sort", f"src:act:menu:{TOKEN}"),
        ("choosing_sort", f"src:nav:next:{TOKEN}"),
        ("choosing_sort", f"src:nav:back:{TOKEN}"),
        ("choosing_sort", f"src:nav:retry:{TOKEN}"),
        ("choosing_sort", f"src:flt:kw:{TOKEN}"),
        ("choosing_sort", f"src:flt:price:{TOKEN}"),
        ("choosing_sort", f"src:flt:city:{TOKEN}"),
        ("choosing_sort", f"src:clr:kw:{TOKEN}"),
        ("choosing_sort", f"src:clr:price:{TOKEN}"),
        ("choosing_sort", f"src:pcur:RUB:{TOKEN}"),
        ("choosing_sort", f"src:punit:RUB:DAY:{TOKEN}"),
        ("choosing_sort", f"src:pbnd:min:{TOKEN}"),
        ("choosing_sort", f"src:city:all:{TOKEN}"),
        ("choosing_sort", f"src:csel:{CITY_ID.hex}:{TOKEN}"),
        ("choosing_sort", "src:exit"),
    ],
)
async def test_current_token_cross_screen_sort_forgery_matrix(
    state_name: str, callback: str
) -> None:
    target_state = _state_by_name(state_name)
    catalog = _FakeCityCatalog()
    search_port = _FakeSearchPort(SearchPage((_item(),)))
    detail_port = _FakeDetailPort(_detail())
    chat = _SortChat(
        city_catalog=catalog, search_port=search_port, detail_port=detail_port
    )
    full = _draft(
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        latitude=LAT,
        longitude=LON,
        radius_km=10,
    )
    seeded = _session(full)
    if state_name == "choosing_city":
        seeded = replace(
            seeded.with_city_candidates(((CITY_ID, CITY_LABEL),), "Киров"),
            token=TOKEN,
        )
    elif state_name == "city_error":
        seeded = replace(seeded.with_city_error("Киров"), token=TOKEN)
    await chat.seed(seeded, target_state)

    await chat.feed(callback=callback)

    assert len(chat.answers) == 1 and chat.answers[0].text == _STALE
    assert not chat.messages
    assert await chat.state.get_state() == target_state.state
    assert await chat.state.get_data() == seeded.to_storage()
    assert not catalog.calls
    assert not search_port.calls
    assert not detail_port.calls
    assert not chat.identity.calls


@pytest.mark.parametrize("foreign_state", FOREIGN_STATES)
@pytest.mark.parametrize(
    "callback",
    [f"src:flt:sort:{TOKEN}", f"src:sort:NEWEST:{TOKEN}"],
)
async def test_foreign_fsm_states_reject_sort_callbacks(
    foreign_state: State, callback: str
) -> None:
    assert len(FOREIGN_STATES) == 46
    assert foreign_state.state not in SEARCH_STATES
    catalog = _FakeCityCatalog()
    search_port = _FakeSearchPort(SearchPage((_item(),)))
    detail_port = _FakeDetailPort(_detail())
    chat = _SortChat(
        city_catalog=catalog, search_port=search_port, detail_port=detail_port
    )
    await chat.state.set_state(foreign_state)
    await chat.state.set_data({"foreign": "keep"})

    await chat.feed(callback=callback)

    assert len(chat.answers) == 1 and chat.answers[0].text == _UNAVAILABLE
    assert not chat.messages
    assert await chat.state.get_state() == foreign_state.state
    assert await chat.state.get_data() == {"foreign": "keep"}
    assert not catalog.calls
    assert not search_port.calls
    assert not detail_port.calls
    assert not chat.identity.calls


async def test_choosing_sort_passive_messages_auth_guards_and_escapes() -> None:
    choosing_sort = _choosing_sort_state()
    detail_port = _FakeDetailPort(_detail(), Code.FORBIDDEN)
    identity = _FakeIdentityPort(CURRENT_ENTRY)
    chat = _SortChat(detail_port=detail_port, identity_port=identity)
    seeded = _session(_draft(currency=Currency.RUB, period_unit=Unit.DAY))

    # 1. Non-/start text, photo, and location messages are silently consumed.
    await chat.seed(seeded, choosing_sort)
    non_start_inputs: tuple[tuple[str | None, dict[str, object] | None], ...] = (
        ("случайный текст", None),
        (None, {"location": {"latitude": 55.7, "longitude": 37.6}}),
        (
            None,
            {
                "photo": [
                    {
                        "file_id": "f1",
                        "file_unique_id": "u1",
                        "width": 100,
                        "height": 100,
                    }
                ]
            },
        ),
    )
    for text_in, extra in non_start_inputs:
        await chat.feed(text=text_in, extra_message=extra)
        assert not chat.sentinel_hits
        assert not chat.messages
        assert await chat.state.get_state() == choosing_sort.state
        assert await chat.state.get_data() == seeded.to_storage()

    # 2. Wrong actor & corrupt/expired Redis clear FSM fail-closed.
    await chat.state.set_state(choosing_sort)
    await chat.state.set_data({"telegram_user_id": 999, "token": TOKEN})
    await chat.feed(callback=f"src:sort:NEWEST:{TOKEN}")
    assert await chat.state.get_state() is None
    assert "подтвердить" in chat.messages[0].text.lower()
    assert set(chat.buttons()) == {"src:exit"}

    await chat.state.set_state(choosing_sort)
    await chat.state.set_data({})
    await chat.feed(callback=f"src:sort:NEWEST:{TOKEN}")
    assert await chat.state.get_state() is None
    assert "истёк" in chat.messages[0].text

    # 3. Untrusted bot / group sender is ignored without mutating session.
    await chat.seed(seeded, choosing_sort)
    chat.sender["is_bot"] = True
    await chat.feed(callback=f"src:sort:NEWEST:{TOKEN}")
    assert not chat.answers and not chat.messages
    assert await chat.state.get_state() == choosing_sort.state
    chat.sender["is_bot"] = False
    chat.chat_type = "group"
    await chat.feed(callback=f"src:sort:NEWEST:{TOKEN}")
    assert not chat.answers and not chat.messages
    assert await chat.state.get_state() == choosing_sort.state
    chat.chat_type = "private"

    # 4. Intentional escapes: cancel, /start, nav:search (revoked), src:open.
    await chat.seed(seeded, choosing_sort)
    await chat.feed(callback=f"src:act:cancel:{TOKEN}")
    assert await chat.state.get_state() is None
    assert "отменён" in chat.messages[0].text

    await chat.seed(seeded, choosing_sort)
    await chat.feed(text="/start")
    assert not chat.sentinel_hits
    assert await chat.state.get_state() is None
    assert "nav:search" in chat.buttons()

    await chat.seed(seeded, choosing_sort)
    identity.response = LEGAL_ENTRY
    await chat.feed(callback="nav:search")
    assert await chat.state.get_state() is None
    assert "nav:update_legal" in chat.buttons()
    identity.response = CURRENT_ENTRY

    await chat.seed(seeded, choosing_sort)
    await chat.feed(callback=f"src:open:{LISTING_ID.hex}")
    assert await chat.state.get_state() == SearchStates.detail.state
    assert (await chat.state.get_data())["token"] != TOKEN
    assert f"<code>{LISTING_ID}</code>" in chat.messages[0].text

    await chat.seed(seeded, choosing_sort)
    await chat.feed(callback=f"src:open:{LISTING_ID.hex}")
    assert await chat.state.get_state() is None
    assert set(chat.buttons()) == {"src:exit"}
    assert "нет доступа" in chat.messages[0].text.lower()


# --- Cycle 2 Group 6: Real Marketplace ASGI interoperability (H2) ---

_TESTS_ROOT = Path(__file__).resolve().parents[3]
_SEARCH_MOD = run_path(
    str(_TESTS_ROOT / "marketplace/tests/http/test_discovery_search.py")
)


class _RecordingSortASGITransport(httpx.ASGITransport):
    """Capture requests and responses while preserving an unconsumed response stream."""

    def __init__(self, app: FastAPI) -> None:
        super().__init__(app=app)
        self.statuses: list[int] = []
        self.request_bodies: list[dict[str, object]] = []
        self.offsets: list[int] = []
        self.response_bodies: list[bytes] = []
        self.response_json: list[dict[str, object]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raw_req = await request.aread()
        if raw_req:
            req_body = json.loads(raw_req.decode("utf-8"))
            if isinstance(req_body, dict):
                self.request_bodies.append(req_body)
                offset = req_body.get("offset")
                if type(offset) is int:
                    self.offsets.append(offset)
        upstream = await super().handle_async_request(request)
        assert upstream.headers.get_list("x-correlation-id") == [
            request.headers["X-Correlation-Id"]
        ]
        raw_resp = await upstream.aread()
        headers = upstream.headers.multi_items()
        status = upstream.status_code
        await upstream.aclose()
        self.statuses.append(status)
        self.response_bodies.append(raw_resp)
        if raw_resp:
            parsed = json.loads(raw_resp.decode("utf-8"))
            if isinstance(parsed, dict):
                self.response_json.append(parsed)
        return httpx.Response(
            status,
            headers=headers,
            stream=httpx.ByteStream(raw_resp),
            request=request,
        )


def _open_ids(chat: _SortChat) -> list[str]:
    return [
        cb.removeprefix("src:open:")
        for _, cb in chat.ordered_buttons()
        if cb.startswith("src:open:")
    ]


async def _current_token(chat: _SortChat) -> str:
    tok = (await chat.state.get_data())["token"]
    assert isinstance(tok, str)
    return tok


async def _set_unit_only_rub_day(chat: _SortChat) -> None:
    t = await _current_token(chat)
    await chat.feed(callback=f"src:flt:price:{t}")
    t = await _current_token(chat)
    await chat.feed(callback=f"src:pcur:RUB:{t}")
    t = await _current_token(chat)
    await chat.feed(callback=f"src:punit:RUB:DAY:{t}")
    t = await _current_token(chat)
    await chat.feed(callback=f"src:act:filters:{t}")


async def _choose_sort(chat: _SortChat, sort_value: str) -> str:
    t_hub = await _current_token(chat)
    await chat.feed(callback=f"src:flt:sort:{t_hub}")
    t_sort = await _current_token(chat)
    await chat.feed(callback=f"src:sort:{sort_value}:{t_sort}")
    return t_sort


def _build_price_asgi_rows() -> tuple[object, ...]:
    candidate_cls = _SEARCH_MOD["SearchCandidate"]
    state_cls = _SEARCH_MOD["ListingAvailabilityState"]
    status_enum = _SEARCH_MOD["ListingStatus"]
    listing_id_cls = _SEARCH_MOD["ListingId"]
    location_cls = _SEARCH_MOD["ListingLocation"]
    price_cls = _SEARCH_MOD["RentalPrice"]
    currency_enum = _SEARCH_MOD["Currency"]
    unit_enum = _SEARCH_MOD["RentalPeriodUnit"]
    city = _SEARCH_MOD["CITY"]

    def _row(
        ident: int,
        title: str,
        amount: str,
        cur: object = currency_enum.RUB,
        unit: object = unit_enum.DAY,
        *,
        status: object = status_enum.APPROVED,
        approved_version: int | None = 1,
        active: bool = True,
        restricted: bool = False,
    ) -> object:
        return candidate_cls(
            state_cls(
                listing_id_cls(UUID(int=ident)),
                status,
                1,
                approved_version,
                active,
                is_restricted=restricted,
            ),
            title,
            "Описание тестового объявления",
            price_cls(Decimal(amount), cur, unit),
            location_cls(city.city_id, None),
        )

    # 7 eligible RUB/DAY rows (free 0.00 at middle idx 1), 2 mixed-unit, 3 ineligible.
    return (
        _row(2101, "Лот 300 руб", "300.00"),
        _row(2102, "Лот бесплатный", "0.00"),
        _row(2103, "Лот 500 руб", "500.00"),
        _row(2104, "Лот 100 руб", "100.00"),
        _row(2105, "Лот 400 руб", "400.00"),
        _row(2106, "Лот 200 руб", "200.00"),
        _row(2107, "Лот 600 руб", "600.00"),
        _row(2108, "Лот в долларах", "50.00", currency_enum.USD),
        _row(2109, "Лот за час", "10.00", unit=unit_enum.HOUR),
        _row(2110, "Лот скрытый", "0.00", restricted=True),
        _row(2111, "Лот неактивный", "0.00", active=False),
        _row(
            2112,
            "Лот черновик",
            "0.00",
            status=status_enum.DRAFT,
            approved_version=None,
            active=False,
        ),
    )


def _build_distance_asgi_rows() -> tuple[object, ...]:
    candidate_cls = _SEARCH_MOD["SearchCandidate"]
    state_cls = _SEARCH_MOD["ListingAvailabilityState"]
    status_enum = _SEARCH_MOD["ListingStatus"]
    listing_id_cls = _SEARCH_MOD["ListingId"]
    location_cls = _SEARCH_MOD["ListingLocation"]
    geo_point_cls = _SEARCH_MOD["GeoPoint"]
    price_cls = _SEARCH_MOD["RentalPrice"]
    currency_enum = _SEARCH_MOD["Currency"]
    unit_enum = _SEARCH_MOD["RentalPeriodUnit"]
    city = _SEARCH_MOD["CITY"]
    secret_desc = _SEARCH_MOD["SECRET_DESC"]

    def _row(
        ident: int,
        title: str,
        lat: str | None,
        lon: str | None,
        *,
        restricted: bool = False,
    ) -> object:
        point = (
            None
            if lat is None or lon is None
            else geo_point_cls(Decimal(lat), Decimal(lon))
        )
        return candidate_cls(
            state_cls(
                listing_id_cls(UUID(int=ident)),
                status_enum.APPROVED,
                1,
                1,
                True,
                is_restricted=restricted,
            ),
            title,
            secret_desc,
            price_cls(Decimal("100.00"), currency_enum.RUB, unit_enum.DAY),
            location_cls(city.city_id, point),
        )

    # Center: (55.712349, 37.654321), radius_km=10.
    # _LazySearchDouble assigns strictly increasing timestamps NOW + idx seconds
    # (test_discovery_search.py:192). Equal-timestamp UUID tie-breaking is credited
    # to services/marketplace/tests/discovery/test_pagination.py:95-133.
    return (
        # idx 0 (older): ~11 m from center -> band 1 km (closer in raw meters).
        _row(2201, "Лот 1км старый ближний", "55.712449", "37.654321"),
        # idx 1 (newer): ~667 m from center -> SAME band 1 km (further raw meters).
        # Bucketed DISTANCE_ASC MUST rank 2202 BEFORE 2201 (recency inversion).
        _row(2202, "Лот 1км новый дальний", "55.718349", "37.654321"),
        # idx 2: ~2.22 km -> band 3 km.
        _row(2203, "Лот 3км", "55.732349", "37.654321"),
        # idx 3: ~4.45 km -> band 5 km.
        _row(2204, "Лот 5км", "55.752349", "37.654321"),
        # idx 4: missing coordinates -> excluded from radius search.
        _row(2205, "Лот без координат", None, None),
        # idx 5: ~16.7 km -> outside 10 km radius -> excluded.
        _row(2206, "Лот за радиусом", "55.862349", "37.654321"),
        # idx 6: ~11 m but restricted -> excluded by LST-005.
        _row(2207, "Лот скрытый рядом", "55.712449", "37.654321", restricted=True),
    )


async def test_asgi_newest_multipage_price_sort_free_last_on_desc_and_price_clear() -> (
    None
):
    harness = _SEARCH_MOD["_Harness"]()
    harness.double.rows = _build_price_asgi_rows()
    transport = _RecordingSortASGITransport(harness.app)
    client_settings = MarketplaceClientSettings(
        "http://marketplace.test", _SEARCH_MOD["GW_TOKEN"], 2.0
    )
    async with HttpDiscoveryGatewayClient(
        client_settings, transport=transport
    ) as client:
        # Simulated entry auth (_FakeIdentityPort) vs real Marketplace search auth.
        chat = _SortChat(
            search_port=client,
            detail_port=client,
            user_id=_SEARCH_MOD["ACTOR_ID"],
            username="search_actor",
        )
        await chat.feed(callback="nav:search")

        # 1. Unfiltered NEWEST across mixed units (2 pages: offsets 0, 5).
        seq1_start = len(transport.offsets)
        await chat.feed(callback=f"src:act:run:{await _current_token(chat)}")
        newest_ids = _open_ids(chat)
        await chat.feed(callback=f"src:nav:next:{await _current_token(chat)}")
        newest_ids.extend(_open_ids(chat))
        assert transport.offsets[seq1_start:] == [0, 5]
        assert transport.statuses[-2:] == [200, 200]
        assert transport.request_bodies[-2]["sort"] == "NEWEST"
        assert transport.request_bodies[-2]["price"] is None
        assert newest_ids == [UUID(int=i).hex for i in range(2109, 2100, -1)]
        for forbidden_id in (UUID(int=2110), UUID(int=2111), UUID(int=2112)):
            assert forbidden_id.hex not in newest_ids

        # 2. Unit-only (RUB, DAY) + PRICE_ASC (resets offset 5 -> 0, traverses 2 pages).
        await chat.feed(callback=f"src:act:filters:{await _current_token(chat)}")
        await _set_unit_only_rub_day(chat)
        await _choose_sort(chat, "PRICE_ASC")
        seq2_start = len(transport.offsets)
        await chat.feed(callback=f"src:act:run:{await _current_token(chat)}")
        asc_page1_text = chat.all_texts()
        asc_ids = _open_ids(chat)
        await chat.feed(callback=f"src:nav:next:{await _current_token(chat)}")
        asc_ids.extend(_open_ids(chat))
        assert transport.offsets[seq2_start:] == [0, 5]
        assert transport.request_bodies[-2]["sort"] == "PRICE_ASC"
        assert transport.request_bodies[-2]["price"] == {
            "currency": "RUB",
            "period_unit": "DAY",
            "min_amount": None,
            "max_amount": None,
        }
        expected_asc = [
            UUID(int=i).hex for i in (2102, 2104, 2106, 2101, 2105, 2103, 2107)
        ]
        assert asc_ids == expected_asc
        assert asc_ids[0] == UUID(int=2102).hex
        assert "Бесплатно" in asc_page1_text and "0.00" in asc_page1_text

        # 3. Switch to PRICE_DESC from page 2 -> resets offset 5 -> 0, traverses 2 pages
        #    and verifies free 0.00 offer is LAST across the complete descending order.
        await chat.feed(callback=f"src:act:filters:{await _current_token(chat)}")
        await _choose_sort(chat, "PRICE_DESC")
        seq3_start = len(transport.offsets)
        await chat.feed(callback=f"src:act:run:{await _current_token(chat)}")
        desc_ids = _open_ids(chat)
        assert UUID(int=2102).hex not in desc_ids
        await chat.feed(callback=f"src:nav:next:{await _current_token(chat)}")
        desc_page2_text = chat.all_texts()
        desc_ids.extend(_open_ids(chat))
        assert transport.offsets[seq3_start:] == [0, 5]
        assert transport.request_bodies[-2]["sort"] == "PRICE_DESC"
        assert desc_ids == list(reversed(expected_asc))
        assert desc_ids[-1] == UUID(int=2102).hex
        assert "Бесплатно" in desc_page2_text and "0.00" in desc_page2_text

        # 4. Clear full price -> resets sort to NEWEST with notice; search succeeds 200.
        await chat.feed(callback=f"src:act:filters:{await _current_token(chat)}")
        await chat.feed(callback=f"src:flt:price:{await _current_token(chat)}")
        await chat.feed(callback=f"src:clr:price:{await _current_token(chat)}")
        assert "Фильтр цены сброшен, сортировка возвращена к «Сначала новые»." in (
            chat.all_texts()
        )
        seq4_start = len(transport.offsets)
        await chat.feed(callback=f"src:act:run:{await _current_token(chat)}")
        assert transport.offsets[seq4_start:] == [0]
        assert transport.statuses[-1] == 200
        assert transport.request_bodies[-1]["sort"] == "NEWEST"
        assert transport.request_bodies[-1]["price"] is None
        assert _open_ids(chat) == [UUID(int=i).hex for i in range(2109, 2104, -1)]


def _assert_screen_tokens(
    text: str,
    callbacks: list[str],
    *,
    active_token: str,
    stale_tokens: tuple[str, ...],
    allow_stateless_open: bool = False,
) -> None:
    assert text.strip()
    assert callbacks
    assert active_token not in text
    for cb in callbacks:
        valid_open = allow_stateless_open and cb.startswith("src:open:")
        assert valid_open or cb.endswith(f":{active_token}")
    for stale_tok in stale_tokens:
        assert all(stale_tok not in cb for cb in callbacks)


def _assert_disclosure_clean(
    *,
    all_tokens: tuple[str, ...],
    secrets: tuple[str, ...],
    texts: tuple[str, ...],
    callbacks: tuple[str, ...],
    gw_logs: str,
    mp_logs: str,
    resp_text: str,
) -> None:
    for tok in all_tokens:
        assert all(tok not in text for text in texts)
        assert tok not in gw_logs and tok not in mp_logs
        assert tok not in resp_text
    for secret in secrets:
        assert all(secret not in text for text in texts)
        assert secret not in gw_logs and secret not in mp_logs
        assert secret not in resp_text
        assert all(secret not in cb for cb in callbacks)


def _assert_gateway_and_marketplace_logs(
    caplog: pytest.LogCaptureFixture,
    mp_logs: str,
    *,
    min_gateway_records: int,
    status_code: int,
    client_error_code: str | None = None,
) -> None:
    gw_records = [r for r in caplog.records if r.name.startswith("telegram_gateway.")]
    assert len(gw_records) >= min_gateway_records
    assert any(
        r.name == "telegram_gateway.bot.updates" and "status=handled" in r.getMessage()
        for r in gw_records
    )
    assert any(vars(r).get("correlation_id", "-") != "-" for r in gw_records)
    assert bool(caplog.text.strip())
    assert "marketplace.http.access" in mp_logs
    assert "route=/api/v1/discovery/search" in mp_logs
    assert f"status_code={status_code}" in mp_logs
    if client_error_code is not None:
        assert any(
            r.name == "telegram_gateway.identity.client"
            and f"error_code={client_error_code}" in r.getMessage()
            for r in gw_records
        )
        assert f"error_code={client_error_code}" in mp_logs


async def test_asgi_distance_asc_bands_recency_inversion_and_disclosure_audit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    harness = _SEARCH_MOD["_Harness"]()
    harness.double.rows = _build_distance_asgi_rows()
    transport = _RecordingSortASGITransport(harness.app)
    client_settings = MarketplaceClientSettings(
        "http://marketplace.test", _SEARCH_MOD["GW_TOKEN"], 2.0
    )
    center_lat = _SEARCH_MOD["PRIVATE_CENTER_LAT"]
    center_lon = _SEARCH_MOD["PRIVATE_CENTER_LON"]
    city_uuid: UUID = _SEARCH_MOD["CITY_UUID"]
    actor_id: int = _SEARCH_MOD["ACTOR_ID"]

    trace_filter = CorrelationIdFilter()
    caplog.handler.addFilter(trace_filter)
    caplog.set_level(logging.INFO, logger="telegram_gateway")
    try:
        async with HttpDiscoveryGatewayClient(
            client_settings, transport=transport
        ) as client:
            chat = _SortChat(
                search_port=client,
                detail_port=client,
                user_id=actor_id,
                username="search_actor",
            )
            seeded = SearchSession(
                telegram_user_id=actor_id,
                token=TOKEN,
                draft=SearchDraft(
                    telegram_user_id=actor_id,
                    latitude=Decimal(center_lat),
                    longitude=Decimal(center_lon),
                    radius_km=10,
                    sort=SearchSort.NEWEST,
                    limit=5,
                ),
                offset=5,
                has_more=True,
            )
            await chat.seed(seeded, SearchStates.active)

            # Capture picker, hub, and result screens separately before next feed.
            await chat.feed(callback=f"src:flt:sort:{TOKEN}")
            t_picker = await _current_token(chat)
            picker_text, picker_cbs = chat.all_texts(), chat.all_callbacks()
            assert "<b>Сортировка</b>" in picker_text

            await chat.feed(callback=f"src:sort:DISTANCE_ASC:{t_picker}")
            t_hub = await _current_token(chat)
            hub_text, hub_cbs = chat.all_texts(), chat.all_callbacks()
            assert t_hub != t_picker and t_hub != TOKEN
            assert "Сортировка: Сначала ближе" in hub_text

            await chat.feed(callback=f"src:act:run:{t_hub}")
            t_res = await _current_token(chat)
            res_text, res_cbs = chat.all_texts(), chat.all_callbacks()

            assert transport.statuses == [200]
            assert transport.offsets == [0]
            assert transport.request_bodies[-1]["sort"] == "DISTANCE_ASC"
            assert _open_ids(chat) == [
                UUID(int=2202).hex,
                UUID(int=2201).hex,
                UUID(int=2203).hex,
                UUID(int=2204).hex,
            ]
            # Captured response stream agrees with coarse bands & excludes absent/far.
            resp_items = transport.response_json[-1]["items"]
            assert isinstance(resp_items, list)
            assert [
                item["distance_bucket_km"]
                for item in resp_items
                if isinstance(item, dict)
            ] == [1, 1, 3, 5]
            assert "до 1 км" in res_text
            assert "до 3 км" in res_text
            assert "до 5 км" in res_text
            for excluded_title in (
                "Лот без координат",
                "Лот за радиусом",
                "Лот скрытый рядом",
            ):
                assert excluded_title not in res_text

            # Verify non-empty Gateway and Marketplace operational log records.
            mp_logs = harness.logs.getvalue()
            _assert_gateway_and_marketplace_logs(
                caplog, mp_logs, min_gateway_records=3, status_code=200
            )

            # Verify each screen's token placement and absence of stale/sensitive data.
            _assert_screen_tokens(
                picker_text, picker_cbs, active_token=t_picker, stale_tokens=(TOKEN,)
            )
            _assert_screen_tokens(
                hub_text,
                hub_cbs,
                active_token=t_hub,
                stale_tokens=(TOKEN, t_picker),
            )
            _assert_screen_tokens(
                res_text,
                res_cbs,
                active_token=t_res,
                stale_tokens=(TOKEN, t_picker, t_hub),
                allow_stateless_open=True,
            )
            _assert_disclosure_clean(
                all_tokens=(TOKEN, t_picker, t_hub, t_res),
                secrets=(
                    SETTINGS.bot_token,
                    _SEARCH_MOD["GW_TOKEN"],
                    center_lat,
                    center_lon,
                    "55.712449",
                    "55.718349",
                    "55.732349",
                    "55.752349",
                    "55.862349",
                    str(city_uuid),
                    city_uuid.hex,
                    _SEARCH_MOD["SECRET_DESC"],
                ),
                texts=(picker_text, hub_text, res_text),
                callbacks=(*picker_cbs, *hub_cbs, *res_cbs),
                gw_logs=caplog.text,
                mp_logs=mp_logs,
                resp_text=transport.response_bodies[-1].decode("utf-8"),
            )
    finally:
        caplog.handler.removeFilter(trace_filter)


async def test_asgi_sort_real_marketplace_403_revocation_clears_fsm(
    caplog: pytest.LogCaptureFixture,
) -> None:
    harness = _SEARCH_MOD["_Harness"]()
    harness.double.rows = _build_price_asgi_rows()
    transport = _RecordingSortASGITransport(harness.app)
    client_settings = MarketplaceClientSettings(
        "http://marketplace.test", _SEARCH_MOD["GW_TOKEN"], 2.0
    )
    trace_filter = CorrelationIdFilter()
    caplog.handler.addFilter(trace_filter)
    caplog.set_level(logging.INFO, logger="telegram_gateway")
    try:
        async with HttpDiscoveryGatewayClient(
            client_settings, transport=transport
        ) as client:
            # Simulated entry port still allows nav:search; Marketplace enforces 403.
            chat = _SortChat(
                search_port=client,
                detail_port=client,
                user_id=_SEARCH_MOD["ACTOR_ID"],
                username="search_actor",
            )
            await chat.feed(callback="nav:search")
            await _set_unit_only_rub_day(chat)
            await _choose_sort(chat, "PRICE_ASC")

            harness.double.user = replace(
                _SEARCH_MOD["USER"],
                terms_acceptance=_SEARCH_MOD["TermsOfServiceAcceptance"](
                    "terms-old", _SEARCH_MOD["NOW"]
                ),
            )
            await chat.feed(callback=f"src:act:run:{await _current_token(chat)}")

            assert transport.statuses == [403]
            assert transport.request_bodies[-1]["sort"] == "PRICE_ASC"
            err = transport.response_json[-1]["error"]
            assert isinstance(err, dict) and err["code"] == "LEGAL_RECORDS_REQUIRED"
            assert await chat.state.get_state() is None
            assert await chat.state.get_data() == {}
            assert set(chat.buttons()) == {"src:exit"}
            assert "/start" in chat.messages[0].text
            assert "конфиденциальности" in chat.messages[0].text
            assert "Лот бесплатный" not in chat.all_texts()
            mp_logs = harness.logs.getvalue()
            _assert_gateway_and_marketplace_logs(
                caplog,
                mp_logs,
                min_gateway_records=1,
                status_code=403,
                client_error_code="LEGAL_RECORDS_REQUIRED",
            )
            assert _SEARCH_MOD["GW_TOKEN"] not in caplog.text
            assert _SEARCH_MOD["GW_TOKEN"] not in mp_logs
            assert SETTINGS.bot_token not in caplog.text
            assert SETTINGS.bot_token not in mp_logs
    finally:
        caplog.handler.removeFilter(trace_filter)
