"""Focused RED/regression tests for SRC-11c1 keyword and price filter entry."""

import json
import logging
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from html import escape
from pathlib import Path
from runpy import run_path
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

from telegram_gateway.bot.draft_steps import DraftStates
from telegram_gateway.bot.entry_handlers import RegistrationStates, create_entry_router
from telegram_gateway.bot.listing_moderation_context import ListingModerationStates
from telegram_gateway.bot.owner_edit_context import OwnerEditStates
from telegram_gateway.bot.owner_listings_actions import OwnerListingStates
from telegram_gateway.bot.profile_handlers import ProfileStates
from telegram_gateway.bot.runtime_routers import create_dispatcher
from telegram_gateway.bot.search_context import SearchSession, SearchStates
from telegram_gateway.bot.search_handlers import create_search_router
from telegram_gateway.bot.settings import GatewayRuntimeSettings
from telegram_gateway.discovery.application.deep_link import PublicListingDetailPort
from telegram_gateway.discovery.application.search import SearchInteraction, SearchPort
from telegram_gateway.discovery.domain.criteria import (
    MAX_PRICE,
    SearchDraft,
    SearchSort,
)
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
    GatewayTelegramActor,
    GatewayUserSummary,
    IdentityGatewayPort,
)
from telegram_gateway.identity.contract import (
    GatewayContractErrorCode as Code,
)
from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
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

TESTS_ROOT = Path(__file__).resolve().parents[3]
MARKET_TESTS = TESTS_ROOT / "marketplace/tests"
SEARCH_MOD = run_path(str(MARKET_TESTS / "http/test_discovery_search.py"))

SETTINGS = GatewayRuntimeSettings.from_env(
    {
        "TELEGRAM_BOT_TOKEN": "42:" + "fake_filter_token_" * 2,
        "GATEWAY_MARKETPLACE_BASE_URL": "http://marketplace.test",
        "GATEWAY_MARKETPLACE_SERVICE_TOKEN": "fake-gateway-service-token-c1",
        "GATEWAY_REDIS_URL": "redis://gateway_fsm:disposable-pass@127.0.0.1/0",
        "GATEWAY_TERMS_VERSION": "terms-v1",
        "GATEWAY_PRIVACY_NOTICE_VERSION": "privacy-v1",
    }
)
ACTOR = GatewayTelegramActor(123, "renter")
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
USER_SUMMARY = GatewayUserSummary(UUID(int=1), "Анна", "renter")
CURRENT_ENTRY = GatewayEntryResponse(
    GatewayRegistrationState.REGISTERED_CURRENT, USER_SUMMARY
)
LEGAL_ENTRY = GatewayEntryResponse(
    GatewayRegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS, None
)

FOREIGN_STATES: tuple[State, ...] = (
    RegistrationStates.waiting_display_name,
    ProfileStates.waiting_display_name,
    DraftStates.waiting_text,
    OwnerListingStates.confirming_action,
    OwnerEditStates.choosing_field,
    ListingModerationStates.inspected,
)

ALL_SEARCH_STATE_NAMES: tuple[str, ...] = (
    "active",
    "results",
    "results_error",
    "detail",
    "awaiting_keyword",
    "choosing_currency",
    "choosing_period_rub",
    "choosing_period_usd",
    "choosing_period_eur",
    "price_menu",
    "awaiting_min_price",
    "awaiting_max_price",
    "awaiting_city_query",
    "choosing_city",
    "city_error",
    "choosing_sort",
    "choosing_page_size",
)

PASSIVE_STATE_NAMES: tuple[str, ...] = (
    "active",
    "results",
    "results_error",
    "detail",
    "choosing_currency",
    "choosing_period_rub",
    "choosing_period_usd",
    "choosing_period_eur",
    "price_menu",
    "choosing_city",
    "city_error",
    "choosing_sort",
    "choosing_page_size",
)


def _session_for_state(state_name: str, session: SearchSession) -> SearchSession:
    if state_name == "choosing_city":
        return replace(
            session.with_city_candidates(((CITY_ID, CITY_LABEL),), "Киров"),
            token=session.token,
        )
    if state_name == "city_error":
        return replace(session.with_city_error("Киров"), token=session.token)
    return session


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _search_state(name: str) -> State:
    value = getattr(SearchStates, name)
    assert isinstance(value, State)
    return value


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


def _item(listing_id: UUID = LISTING_ID, *, title: str = "Дрель ударная") -> SearchItem:
    return SearchItem(
        listing_id=listing_id,
        title=title,
        category=Category.TOOLS,
        amount=Decimal("0.00"),
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        city_label=CITY_LABEL,
        photo_count=1,
        created_at=CREATED_AT,
        distance_bucket_km=None,
    )


def _priced_draft(
    *,
    user_id: int = ACTOR.telegram_user_id,
    keyword: str | None = "исходный запрос",
    currency: Currency | None = Currency.RUB,
    period_unit: Unit | None = Unit.DAY,
    min_price: Decimal | None = Decimal("100.00"),
    max_price: Decimal | None = Decimal("500.00"),
    sort: SearchSort = SearchSort.NEWEST,
    with_radius: bool = False,
) -> SearchDraft:
    return SearchDraft(
        telegram_user_id=user_id,
        keyword=keyword,
        city_id=CITY_ID,
        latitude=LAT if with_radius else None,
        longitude=LON if with_radius else None,
        radius_km=10 if with_radius else None,
        currency=currency,
        period_unit=period_unit,
        min_price=min_price,
        max_price=max_price,
        sort=sort,
        limit=5,
    )


class RecordingASGITransport(httpx.ASGITransport):
    """Capture outgoing search payloads and HTTP statuses without consuming streams."""

    def __init__(self, app: FastAPI) -> None:
        super().__init__(app=app)
        self.statuses: list[int] = []
        self.request_bodies: list[dict[str, object]] = []
        self.offsets: list[int] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raw = await request.aread()
        if raw:
            body = json.loads(raw.decode("utf-8"))
            if isinstance(body, dict):
                self.request_bodies.append(body)
                offset = body.get("offset")
                if type(offset) is int:
                    self.offsets.append(offset)
        response = await super().handle_async_request(request)
        self.statuses.append(response.status_code)
        return response


class FakeIdentityPort(IdentityGatewayPort):
    def __init__(self, response: GatewayEntryResponse = CURRENT_ENTRY) -> None:
        self.response = response
        self.calls: list[tuple[GatewayTelegramActor, str | None]] = []

    async def enter(
        self, actor: GatewayTelegramActor, *, correlation_id: str | None = None
    ) -> GatewayEntryResponse:
        self.calls.append((actor, correlation_id))
        return self.response

    async def register(
        self,
        actor: GatewayTelegramActor,
        request: GatewayRegistrationRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayUserSummary:
        return GatewayUserSummary(UUID(int=1), request.display_name)


class FakeSearchPort(SearchPort):
    def __init__(self, *outcomes: SearchPage | Code) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[GatewayTelegramActor, SearchDraft, int]] = []

    async def search(
        self, actor: GatewayTelegramActor, draft: SearchDraft, offset: int
    ) -> SearchPage:
        self.calls.append((actor, draft, offset))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Code):
            raise GatewayContractError(outcome, correlation_id="trace-c1")
        return outcome


class FakeDetailPort(PublicListingDetailPort):
    def __init__(self, *outcomes: PublicListingDetail | None | Code) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[GatewayTelegramActor, UUID, str | None]] = []

    async def get_public_listing_detail(
        self,
        actor: GatewayTelegramActor,
        listing_id: UUID,
        *,
        correlation_id: str | None = None,
    ) -> PublicListingDetail | None:
        self.calls.append((actor, listing_id, correlation_id))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Code):
            raise GatewayContractError(outcome, correlation_id=correlation_id)
        return outcome


class FilterChat:
    """Isolated dispatcher harness with downstream sentinel proving consumption."""

    def __init__(
        self,
        *,
        search_port: SearchPort | None = None,
        detail_port: PublicListingDetailPort | None = None,
        identity_port: FakeIdentityPort | None = None,
        user_id: int = 123,
        username: str | None = "renter",
    ) -> None:
        self.search_port = search_port or FakeSearchPort()
        self.detail_port = detail_port or FakeDetailPort()
        self.identity = identity_port or FakeIdentityPort()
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
                SearchInteraction(self.search_port), self.detail_port, self.entry
            ),
            create_entry_router(self.entry, SETTINGS),
            sentinel,
        )
        self.user_id = user_id
        self.state = self.dispatcher.fsm.get_context(
            bot=self.bot, chat_id=user_id, user_id=user_id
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

    def buttons(self, message: SendMessage | None = None) -> dict[str, str]:
        target = self.messages[-1] if message is None else message
        markup = target.reply_markup
        assert isinstance(markup, InlineKeyboardMarkup)
        result: dict[str, str] = {}
        for row in markup.inline_keyboard:
            for button in row:
                data = button.callback_data
                assert isinstance(data, str)
                assert len(data.encode("utf-8")) <= 64
                result[data] = button.text
        return result

    async def seed(self, session: SearchSession, state_name: str) -> None:
        await self.state.set_data(session.to_storage())
        await self.state.set_state(_search_state(state_name))


# --- Group 1: Pure SRC-003 keyword validation & normalization helper ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Дрель", "дрель"),
        ("е\u0308жик", "ежик"),
        ("Е\u0308ЖИК", "ежик"),
        ("ё\u0300", "е\u0300"),
        ("йод café", "йод café"),
        ("\u00a0дрель\u2003\u2003бош\u00a0", "дрель бош"),
        ("Straße", "strasse"),
        ("ß" * 50, "ss" * 50),
        ("a b c d e f g h", "a b c d e f g h"),
        ("a a a a a a a a", "a a a a a a a a"),
        ("%_\\*? <tag>&\"'", "%_\\*? <tag>&\"'"),
    ],
)
def test_normalize_keyword_accepts_src003_valid_inputs(raw: str, expected: str) -> None:
    from telegram_gateway.discovery.domain.criteria import normalize_keyword

    normalized = normalize_keyword(raw)
    assert normalized == expected
    assert SearchDraft(telegram_user_id=1, keyword=raw).correction_hint() is None


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "\u00a0\u2003",
        "а",
        "a\nb",
        "a\tb",
        "a\rb",
        "a\u2028b",
        "a\u2029b",
        "\ud800ab",
        "a" * 257,
        "a " * 9,
        "ß" * 51,
        "   a   ",
    ],
)
def test_normalize_keyword_rejects_src003_invalid_inputs(raw: str) -> None:
    from telegram_gateway.discovery.domain.criteria import normalize_keyword

    assert normalize_keyword(raw) is None
    assert SearchDraft(telegram_user_id=1, keyword=raw).correction_hint() is not None


# --- Group 2: Pure SRC-005 exact decimal price parser ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0", Decimal("0.00")),
        ("0.0", Decimal("0.00")),
        ("0.00", Decimal("0.00")),
        ("0,00", Decimal("0.00")),
        ("100", Decimal("100.00")),
        ("100.5", Decimal("100.50")),
        ("100,5", Decimal("100.50")),
        ("100,50", Decimal("100.50")),
        ("9999999999999999.99", MAX_PRICE),
    ],
)
def test_parse_price_input_accepts_exact_non_negative_decimals(
    raw: str, expected: Decimal
) -> None:
    from telegram_gateway.bot.search_filters import parse_price_input

    parsed = parse_price_input(raw)
    assert type(parsed) is Decimal
    assert parsed == expected
    assert parsed.as_tuple().exponent == -2


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "  100  ",
        " 100",
        "100 ",
        "\u00a0100\u00a0",
        "\u2003100.50",
        "100.50\u2003",
        "\t100",
        "-0",
        "-0.00",
        "-1",
        "+10",
        "10.005",
        "0,001",
        "1,000",
        "1 000",
        "1_000",
        "10.",
        ".50",
        "1e2",
        "1E2",
        "NaN",
        "Infinity",
        "-inf",
        "10000000000000000.00",
        "10\n20",
        "0" * 65,
        "abc",
    ],
)
def test_parse_price_input_rejects_invalid_and_ambiguous_inputs(raw: str) -> None:
    from telegram_gateway.bot.search_filters import parse_price_input

    assert parse_price_input(raw) is None


# --- Group 3: Filter callback grammar & 36-byte session limit ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (f"src:flt:kw:{TOKEN}", ["flt", "kw", TOKEN]),
        (f"src:flt:price:{TOKEN}", ["flt", "price", TOKEN]),
        (f"src:flt:city:{TOKEN}", ["flt", "city", TOKEN]),
        (f"src:clr:kw:{TOKEN}", ["clr", "kw", TOKEN]),
        (f"src:clr:price:{TOKEN}", ["clr", "price", TOKEN]),
        (f"src:clr:pmin:{TOKEN}", ["clr", "pmin", TOKEN]),
        (f"src:clr:pmax:{TOKEN}", ["clr", "pmax", TOKEN]),
        (f"src:clr:city:{TOKEN}", ["clr", "city", TOKEN]),
        (f"src:pcur:RUB:{TOKEN}", ["pcur", "RUB", TOKEN]),
        (f"src:pcur:USD:{TOKEN}", ["pcur", "USD", TOKEN]),
        (f"src:pcur:EUR:{TOKEN}", ["pcur", "EUR", TOKEN]),
        (f"src:punit:RUB:HOUR:{TOKEN}", ["punit", "RUB", "HOUR", TOKEN]),
        (f"src:punit:USD:DAY:{TOKEN}", ["punit", "USD", "DAY", TOKEN]),
        (f"src:punit:EUR:WEEK:{TOKEN}", ["punit", "EUR", "WEEK", TOKEN]),
        (f"src:punit:RUB:MONTH:{TOKEN}", ["punit", "RUB", "MONTH", TOKEN]),
        (f"src:pbnd:min:{TOKEN}", ["pbnd", "min", TOKEN]),
        (f"src:pbnd:max:{TOKEN}", ["pbnd", "max", TOKEN]),
        (f"src:pbnd:unit:{TOKEN}", ["pbnd", "unit", TOKEN]),
        (f"src:pbnd:back:{TOKEN}", ["pbnd", "back", TOKEN]),
    ],
)
def test_parse_filter_callback_valid_and_within_36_bytes(
    raw: str, expected: list[str]
) -> None:
    from telegram_gateway.bot.search_filter_rendering import parse_filter_callback

    assert len(raw.encode("utf-8")) <= 36
    assert parse_filter_callback(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        f"src:act:run:{TOKEN}",
        f"src:nav:retry:{TOKEN}",
        f"src:open:{LISTING_ID.hex}",
        "src:exit",
        f"src:flt:radius:{TOKEN}",
        f"src:flt:kw:{TOKEN.upper()}",
        f"src:flt:kw:{TOKEN[:-1]}",
        f"src:pcur:GBP:{TOKEN}",
        f"src:punit:RUB:YEAR:{TOKEN}",
        f"src:punit:GBP:DAY:{TOKEN}",
        f"src:pbnd:step:{TOKEN}",
        f"src:flt:kw:{TOKEN}\n",
        f"src:flt:kw:{TOKEN}:extra",
        "src:flt:" + "a" * 60,
        "src:flt:\ud800",
    ],
)
def test_parse_filter_callback_rejects_malformed_and_unrelated(raw: str) -> None:
    from telegram_gateway.bot.search_filter_rendering import parse_filter_callback

    assert parse_filter_callback(raw) is None


# --- Group 4: Keyword interactive flow, exact original storage, clearing & safety ---


async def test_keyword_entry_preserves_original_text_resets_offset_and_clears() -> None:
    chat = FilterChat()
    seeded = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token=TOKEN,
        draft=_priced_draft(keyword="старый", with_radius=True),
        city_label=CITY_LABEL,
        offset=10,
        has_more=True,
    )
    await chat.seed(seeded, "active")

    # Enter keyword prompt -> rotates token, transitions to awaiting_keyword.
    await chat.feed(callback=f"src:flt:kw:{TOKEN}")
    enter_answers = chat.answers
    assert len(enter_answers) == 1 and enter_answers[0].text is None
    assert await chat.state.get_state() == _search_state("awaiting_keyword").state
    t1 = str((await chat.state.get_data())["token"])
    assert t1 != TOKEN
    btns = chat.buttons()
    assert f"src:clr:kw:{t1}" in btns
    assert f"src:act:filters:{t1}" in btns
    assert f"src:act:cancel:{t1}" in btns

    # Old hub token is now stale.
    await chat.feed(callback=f"src:flt:kw:{TOKEN}")
    stale_answers = chat.answers
    assert len(stale_answers) == 1 and stale_answers[0].text
    assert "устарела" in stale_answers[0].text

    # Submit non-idempotent combining mark + HTML chars -> stored verbatim!
    raw_kw = "  ё\u0300 <tag>&\"'  "
    await chat.feed(text=raw_kw)
    assert not chat.sentinel_hits
    assert await chat.state.get_state() == SearchStates.active.state
    loaded = SearchSession.load(ACTOR, await chat.state.get_data())
    assert loaded is not None
    assert loaded.draft.keyword == raw_kw
    assert loaded.offset == 0
    assert loaded.has_more is False
    assert loaded.city_label == CITY_LABEL
    assert loaded.draft.city_id == CITY_ID
    assert loaded.draft.latitude == LAT and loaded.draft.longitude == LON
    assert loaded.draft.radius_km == 10
    assert loaded.draft.currency is Currency.RUB
    assert loaded.draft.period_unit is Unit.DAY
    assert loaded.draft.min_price == Decimal("100.00")
    assert loaded.draft.max_price == Decimal("500.00")
    assert loaded.token != t1

    hub_text = chat.all_texts()
    assert escape(raw_kw, quote=True) in hub_text
    assert "<tag>" not in hub_text
    for secret in (str(LAT), str(LON), str(CITY_ID), CITY_ID.hex, t1, loaded.token):
        assert secret not in hub_text
    for cb in chat.buttons():
        assert raw_kw not in cb and "ё" not in cb

    # Re-enter keyword prompt and clear keyword -> keyword=None, offset=0, criteria kept.
    t2 = loaded.token
    await chat.feed(callback=f"src:flt:kw:{t2}")
    t3 = str((await chat.state.get_data())["token"])
    await chat.feed(callback=f"src:clr:kw:{t3}")
    assert await chat.state.get_state() == SearchStates.active.state
    cleared = SearchSession.load(ACTOR, await chat.state.get_data())
    assert cleared is not None
    assert cleared.draft.keyword is None
    assert cleared.offset == 0
    assert cleared.has_more is False
    assert cleared.draft.currency is Currency.RUB
    assert cleared.draft.city_id == CITY_ID
    assert cleared.city_label == CITY_LABEL
    assert cleared.token != t3


@pytest.mark.parametrize(
    ("text_input", "extra_message"),
    [
        ("   ", None),
        ("а", None),
        ("bad\nsecret-kw-999", None),
        ("a " * 9, None),
        ("ß" * 51, None),
        ("x" * 257, None),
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
        (None, {"location": {"latitude": 55.7, "longitude": 37.6}}),
    ],
)
async def test_invalid_or_nontext_keyword_rotates_token_keeps_draft_and_hides_input(
    text_input: str | None,
    extra_message: dict[str, object] | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    chat = FilterChat()
    seeded = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token=TOKEN,
        draft=_priced_draft(keyword="сохранённый запрос"),
        city_label=CITY_LABEL,
        offset=5,
        has_more=True,
    )
    await chat.seed(seeded, "awaiting_keyword")

    caplog.set_level(logging.INFO, logger="telegram_gateway")
    await chat.feed(text=text_input, extra_message=extra_message)

    assert not chat.sentinel_hits
    assert await chat.state.get_state() == _search_state("awaiting_keyword").state
    reloaded = SearchSession.load(ACTOR, await chat.state.get_data())
    assert reloaded is not None
    assert reloaded.draft == seeded.draft
    assert reloaded.offset == 5
    assert reloaded.has_more is True
    assert reloaded.token != TOKEN
    assert f"src:act:filters:{reloaded.token}" in chat.buttons()
    if text_input and "secret-kw-999" in text_input:
        assert "secret-kw-999" not in chat.all_texts()
        assert "secret-kw-999" not in caplog.text

    # Previous prompt token is invalidated after re-prompt rotation.
    await chat.feed(callback=f"src:act:filters:{TOKEN}")
    assert len(chat.answers) == 1 and chat.answers[0].text
    assert "устарела" in chat.answers[0].text


# --- Group 5: Price entry, free offers, identical-unit preservation & sort reset ---


async def test_price_flow_unit_only_free_zero_bounds_and_individual_clears() -> None:
    chat = FilterChat()
    seeded = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token=TOKEN,
        draft=SearchDraft(telegram_user_id=ACTOR.telegram_user_id, keyword="дрель"),
        offset=5,
        has_more=True,
    )
    await chat.seed(seeded, "active")

    # Open price flow (no unit set) -> choosing_currency.
    await chat.feed(callback=f"src:flt:price:{TOKEN}")
    assert await chat.state.get_state() == _search_state("choosing_currency").state
    t1 = str((await chat.state.get_data())["token"])
    assert t1 != TOKEN
    cur_btns = chat.buttons()
    assert f"src:pcur:RUB:{t1}" in cur_btns
    assert f"src:pcur:USD:{t1}" in cur_btns
    assert f"src:pcur:EUR:{t1}" in cur_btns
    assert f"src:clr:price:{t1}" not in cur_btns

    # Pick RUB -> choosing_period_rub (draft still has no partial price!).
    await chat.feed(callback=f"src:pcur:RUB:{t1}")
    assert await chat.state.get_state() == _search_state("choosing_period_rub").state
    t2 = str((await chat.state.get_data())["token"])
    assert t2 != t1
    mid = SearchSession.load(ACTOR, await chat.state.get_data())
    assert mid is not None and mid.draft.currency is None
    period_btns = chat.buttons()
    assert f"src:punit:RUB:DAY:{t2}" in period_btns
    assert f"src:pbnd:unit:{t2}" in period_btns
    assert all("USD" not in cb and "EUR" not in cb for cb in period_btns)

    # Pick DAY -> commits unit-only RUB/DAY, resets offset=0, opens price_menu.
    await chat.feed(callback=f"src:punit:RUB:DAY:{t2}")
    assert await chat.state.get_state() == _search_state("price_menu").state
    unit_only = SearchSession.load(ACTOR, await chat.state.get_data())
    assert unit_only is not None
    assert unit_only.draft.currency is Currency.RUB
    assert unit_only.draft.period_unit is Unit.DAY
    assert unit_only.draft.min_price is None
    assert unit_only.draft.max_price is None
    assert unit_only.offset == 0 and unit_only.has_more is False
    t3 = unit_only.token
    assert t3 != t2
    menu_btns = chat.buttons()
    assert f"src:pbnd:min:{t3}" in menu_btns
    assert f"src:pbnd:max:{t3}" in menu_btns
    assert f"src:clr:pmin:{t3}" not in menu_btns
    assert f"src:clr:pmax:{t3}" not in menu_btns

    # Set explicit zero min_price ("0") -> Decimal("0.00") distinct from None!
    await chat.feed(callback=f"src:pbnd:min:{t3}")
    assert await chat.state.get_state() == _search_state("awaiting_min_price").state
    await chat.feed(text="0")
    assert not chat.sentinel_hits
    assert await chat.state.get_state() == _search_state("price_menu").state
    with_min = SearchSession.load(ACTOR, await chat.state.get_data())
    assert with_min is not None
    assert with_min.draft.min_price == Decimal("0.00")
    assert with_min.draft.max_price is None
    assert "0.00" in chat.all_texts()
    assert f"src:clr:pmin:{with_min.token}" in chat.buttons()

    # Set explicit zero max_price ("0,00") -> 0.00..0.00 free-only range!
    await chat.feed(callback=f"src:pbnd:max:{with_min.token}")
    assert await chat.state.get_state() == _search_state("awaiting_max_price").state
    await chat.feed(text="0,00")
    assert not chat.sentinel_hits
    assert await chat.state.get_state() == _search_state("price_menu").state
    free_only = SearchSession.load(ACTOR, await chat.state.get_data())
    assert free_only is not None
    assert free_only.draft.min_price == Decimal("0.00")
    assert free_only.draft.max_price == Decimal("0.00")

    # Clear min only -> keeps unit and max_price=0.00.
    await chat.feed(callback=f"src:clr:pmin:{free_only.token}")
    after_clr_min = SearchSession.load(ACTOR, await chat.state.get_data())
    assert after_clr_min is not None
    assert after_clr_min.draft.min_price is None
    assert after_clr_min.draft.max_price == Decimal("0.00")
    assert after_clr_min.draft.currency is Currency.RUB

    # Clear max only -> back to unit-only RUB/DAY.
    await chat.feed(callback=f"src:clr:pmax:{after_clr_min.token}")
    after_clr_max = SearchSession.load(ACTOR, await chat.state.get_data())
    assert after_clr_max is not None
    assert after_clr_max.draft.min_price is None
    assert after_clr_max.draft.max_price is None
    assert after_clr_max.draft.currency is Currency.RUB
    assert after_clr_max.draft.period_unit is Unit.DAY


async def test_identical_unit_reselection_preserves_bounds_and_changed_unit_clears() -> (
    None
):
    chat = FilterChat()
    seeded = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token=TOKEN,
        draft=_priced_draft(
            currency=Currency.RUB,
            period_unit=Unit.DAY,
            min_price=Decimal("100.00"),
            max_price=Decimal("500.00"),
        ),
        city_label=CITY_LABEL,
        offset=5,
        has_more=True,
    )
    await chat.seed(seeded, "active")

    # Identical unit re-selection (RUB/DAY -> RUB/DAY) preserves bounds & offset!
    await chat.feed(callback=f"src:flt:price:{TOKEN}")
    assert await chat.state.get_state() == _search_state("price_menu").state
    t1 = str((await chat.state.get_data())["token"])
    await chat.feed(callback=f"src:pbnd:unit:{t1}")
    assert await chat.state.get_state() == _search_state("choosing_currency").state
    t2 = str((await chat.state.get_data())["token"])
    await chat.feed(callback=f"src:pcur:RUB:{t2}")
    assert await chat.state.get_state() == _search_state("choosing_period_rub").state
    t3 = str((await chat.state.get_data())["token"])
    await chat.feed(callback=f"src:punit:RUB:DAY:{t3}")
    assert await chat.state.get_state() == _search_state("price_menu").state

    preserved = SearchSession.load(ACTOR, await chat.state.get_data())
    assert preserved is not None
    assert preserved.draft == seeded.draft
    assert preserved.offset == 5
    assert preserved.has_more is True
    assert preserved.token != t3

    # Changing unit (RUB/DAY -> USD/MONTH) clears old bounds and resets offset=0!
    await chat.feed(callback=f"src:pbnd:unit:{preserved.token}")
    t4 = str((await chat.state.get_data())["token"])
    await chat.feed(callback=f"src:pcur:USD:{t4}")
    assert await chat.state.get_state() == _search_state("choosing_period_usd").state
    t5 = str((await chat.state.get_data())["token"])
    await chat.feed(callback=f"src:punit:USD:MONTH:{t5}")
    assert await chat.state.get_state() == _search_state("price_menu").state

    changed = SearchSession.load(ACTOR, await chat.state.get_data())
    assert changed is not None
    assert changed.draft.currency is Currency.USD
    assert changed.draft.period_unit is Unit.MONTH
    assert changed.draft.min_price is None
    assert changed.draft.max_price is None
    assert changed.offset == 0
    assert changed.has_more is False
    assert changed.draft.keyword == seeded.draft.keyword


@pytest.mark.parametrize(
    ("state_name", "text_input", "extra_message"),
    [
        ("awaiting_min_price", "-1", None),
        ("awaiting_min_price", "-0", None),
        ("awaiting_min_price", "  100  ", None),
        ("awaiting_max_price", "\u00a0100\u00a0", None),
        ("awaiting_min_price", "10.005", None),
        ("awaiting_min_price", "1,000", None),
        ("awaiting_min_price", "1e2", None),
        ("awaiting_min_price", "NaN", None),
        ("awaiting_min_price", "10000000000000000.00", None),
        ("awaiting_min_price", "600.00", None),  # min > max (500.00)
        ("awaiting_max_price", "50.00", None),  # max < min (100.00)
        ("awaiting_max_price", "0", None),  # max 0 < min (100.00)
        ("awaiting_max_price", "secret-price-err-777", None),
        (
            "awaiting_min_price",
            None,
            {"location": {"latitude": 55.7, "longitude": 37.6}},
        ),
    ],
)
async def test_invalid_or_reversed_price_input_keeps_draft_and_rotates_token(
    state_name: str,
    text_input: str | None,
    extra_message: dict[str, object] | None,
) -> None:
    chat = FilterChat()
    seeded = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token=TOKEN,
        draft=_priced_draft(min_price=Decimal("100.00"), max_price=Decimal("500.00")),
        city_label=CITY_LABEL,
        offset=5,
        has_more=True,
    )
    await chat.seed(seeded, state_name)

    await chat.feed(text=text_input, extra_message=extra_message)

    assert not chat.sentinel_hits
    assert await chat.state.get_state() == _search_state(state_name).state
    reloaded = SearchSession.load(ACTOR, await chat.state.get_data())
    assert reloaded is not None
    assert reloaded.draft == seeded.draft
    assert reloaded.offset == 5
    assert reloaded.has_more is True
    assert reloaded.token != TOKEN
    assert f"src:pbnd:back:{reloaded.token}" in chat.buttons()
    if text_input and "secret-price-err-777" in text_input:
        assert "secret-price-err-777" not in chat.all_texts()

    # Old prompt token is stale after re-prompt rotation.
    await chat.feed(callback=f"src:pbnd:back:{TOKEN}")
    assert len(chat.answers) == 1 and chat.answers[0].text
    assert "устарела" in chat.answers[0].text


@pytest.mark.parametrize(
    ("initial_sort", "expect_notice"),
    [
        (SearchSort.NEWEST, False),
        (SearchSort.PRICE_ASC, True),
        (SearchSort.PRICE_DESC, True),
    ],
)
async def test_clear_full_price_resets_price_sort_with_explicit_notice(
    initial_sort: SearchSort, expect_notice: bool
) -> None:
    chat = FilterChat()
    seeded = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token=TOKEN,
        draft=_priced_draft(sort=initial_sort),
        city_label=CITY_LABEL,
        offset=10,
        has_more=True,
    )
    await chat.seed(seeded, "price_menu")

    await chat.feed(callback=f"src:clr:price:{TOKEN}")

    assert await chat.state.get_state() == SearchStates.active.state
    loaded = SearchSession.load(ACTOR, await chat.state.get_data())
    assert loaded is not None
    assert loaded.draft.currency is None
    assert loaded.draft.period_unit is None
    assert loaded.draft.min_price is None
    assert loaded.draft.max_price is None
    assert loaded.draft.sort is SearchSort.NEWEST
    assert loaded.offset == 0
    assert loaded.has_more is False
    assert loaded.token != TOKEN
    notice = "Фильтр цены сброшен, сортировка возвращена к «Сначала новые»."
    assert (notice in chat.all_texts()) is expect_notice


# --- Group 6: F11c1-01 current-token cross-screen & currency-substitution matrix ---


@pytest.mark.parametrize(
    ("state_name", "callback_template", "offset", "has_more", "has_kw", "has_price"),
    [
        # From active (Filter Hub): nav:* and act:filters and sub-screen actions forbidden
        ("active", f"src:nav:retry:{TOKEN}", 5, True, True, True),
        ("active", f"src:nav:next:{TOKEN}", 0, True, True, True),
        ("active", f"src:nav:back:{TOKEN}", 5, True, True, True),
        ("active", f"src:act:filters:{TOKEN}", 0, False, True, True),
        ("active", f"src:clr:kw:{TOKEN}", 0, False, True, True),
        ("active", f"src:clr:price:{TOKEN}", 0, False, True, True),
        ("active", f"src:pcur:RUB:{TOKEN}", 0, False, True, True),
        ("active", f"src:punit:RUB:DAY:{TOKEN}", 0, False, True, True),
        ("active", f"src:pbnd:min:{TOKEN}", 0, False, True, True),
        ("active", f"src:pbnd:back:{TOKEN}", 0, False, True, True),
        # From results: hub/filter/cancel actions and unoffered nav forbidden
        ("results", f"src:act:run:{TOKEN}", 0, True, True, True),
        ("results", f"src:act:cancel:{TOKEN}", 0, True, True, True),
        ("results", f"src:flt:kw:{TOKEN}", 0, True, True, True),
        ("results", f"src:flt:price:{TOKEN}", 0, True, True, True),
        ("results", f"src:nav:back:{TOKEN}", 0, True, True, True),
        ("results", f"src:nav:next:{TOKEN}", 5, False, True, True),
        ("results", f"src:punit:RUB:DAY:{TOKEN}", 0, True, True, True),
        # From results_error: nav:back and nav:next forbidden even with offset>0 & has_more
        ("results_error", f"src:nav:back:{TOKEN}", 5, True, True, True),
        ("results_error", f"src:nav:next:{TOKEN}", 5, True, True, True),
        ("results_error", f"src:act:run:{TOKEN}", 5, True, True, True),
        ("results_error", f"src:act:cancel:{TOKEN}", 5, True, True, True),
        ("results_error", f"src:flt:kw:{TOKEN}", 5, True, True, True),
        ("results_error", f"src:flt:price:{TOKEN}", 5, True, True, True),
        # From detail: flt:*, act:reset, act:run, act:cancel, nav:next/back forbidden
        ("detail", f"src:flt:kw:{TOKEN}", 5, True, True, True),
        ("detail", f"src:flt:price:{TOKEN}", 5, True, True, True),
        ("detail", f"src:act:reset:{TOKEN}", 5, True, True, True),
        ("detail", f"src:act:run:{TOKEN}", 5, True, True, True),
        ("detail", f"src:act:cancel:{TOKEN}", 5, True, True, True),
        ("detail", f"src:nav:next:{TOKEN}", 5, True, True, True),
        ("detail", f"src:nav:back:{TOKEN}", 5, True, True, True),
        ("detail", f"src:pbnd:min:{TOKEN}", 5, True, True, True),
        # From awaiting_keyword: price/run/reset/menu/nav/clr-when-none forbidden
        ("awaiting_keyword", f"src:punit:USD:MONTH:{TOKEN}", 5, True, True, True),
        ("awaiting_keyword", f"src:pcur:RUB:{TOKEN}", 5, True, True, True),
        ("awaiting_keyword", f"src:act:run:{TOKEN}", 5, True, True, True),
        ("awaiting_keyword", f"src:act:reset:{TOKEN}", 5, True, True, True),
        ("awaiting_keyword", f"src:act:menu:{TOKEN}", 5, True, True, True),
        ("awaiting_keyword", f"src:nav:retry:{TOKEN}", 5, True, True, True),
        ("awaiting_keyword", f"src:flt:price:{TOKEN}", 5, True, True, True),
        ("awaiting_keyword", f"src:clr:kw:{TOKEN}", 0, False, False, True),
        # From choosing_currency: punit/pbnd/run/reset/menu/nav/clr-when-none forbidden
        ("choosing_currency", f"src:punit:RUB:DAY:{TOKEN}", 5, True, True, True),
        ("choosing_currency", f"src:pbnd:min:{TOKEN}", 5, True, True, True),
        ("choosing_currency", f"src:pbnd:unit:{TOKEN}", 5, True, True, True),
        ("choosing_currency", f"src:act:run:{TOKEN}", 5, True, True, True),
        ("choosing_currency", f"src:act:reset:{TOKEN}", 5, True, True, True),
        ("choosing_currency", f"src:nav:retry:{TOKEN}", 5, True, True, True),
        ("choosing_currency", f"src:clr:price:{TOKEN}", 0, False, True, False),
        # Currency substitution on period pickers!
        ("choosing_period_rub", f"src:punit:USD:MONTH:{TOKEN}", 5, True, True, True),
        ("choosing_period_rub", f"src:punit:EUR:DAY:{TOKEN}", 5, True, True, True),
        ("choosing_period_rub", f"src:pcur:USD:{TOKEN}", 5, True, True, True),
        ("choosing_period_rub", f"src:act:run:{TOKEN}", 5, True, True, True),
        ("choosing_period_rub", f"src:nav:retry:{TOKEN}", 5, True, True, True),
        ("choosing_period_usd", f"src:punit:RUB:DAY:{TOKEN}", 5, True, True, True),
        ("choosing_period_usd", f"src:punit:EUR:DAY:{TOKEN}", 5, True, True, True),
        ("choosing_period_eur", f"src:punit:RUB:DAY:{TOKEN}", 5, True, True, True),
        ("choosing_period_eur", f"src:punit:USD:MONTH:{TOKEN}", 5, True, True, True),
        # From price_menu: hub/results/currency/back actions forbidden
        ("price_menu", f"src:act:run:{TOKEN}", 5, True, True, True),
        ("price_menu", f"src:act:reset:{TOKEN}", 5, True, True, True),
        ("price_menu", f"src:act:menu:{TOKEN}", 5, True, True, True),
        ("price_menu", f"src:nav:retry:{TOKEN}", 5, True, True, True),
        ("price_menu", f"src:flt:kw:{TOKEN}", 5, True, True, True),
        ("price_menu", f"src:pcur:RUB:{TOKEN}", 5, True, True, True),
        ("price_menu", f"src:punit:RUB:DAY:{TOKEN}", 5, True, True, True),
        ("price_menu", f"src:pbnd:back:{TOKEN}", 5, True, True, True),
        # From awaiting_min_price / awaiting_max_price: run/reset/nav/punit/pbnd:min forbidden
        ("awaiting_min_price", f"src:act:run:{TOKEN}", 5, True, True, True),
        ("awaiting_min_price", f"src:act:reset:{TOKEN}", 5, True, True, True),
        ("awaiting_min_price", f"src:nav:retry:{TOKEN}", 5, True, True, True),
        ("awaiting_min_price", f"src:punit:USD:MONTH:{TOKEN}", 5, True, True, True),
        ("awaiting_min_price", f"src:pbnd:max:{TOKEN}", 5, True, True, True),
        ("awaiting_max_price", f"src:act:run:{TOKEN}", 5, True, True, True),
        ("awaiting_max_price", f"src:clr:price:{TOKEN}", 5, True, True, True),
        ("awaiting_max_price", f"src:pbnd:min:{TOKEN}", 5, True, True, True),
    ],
)
async def test_current_token_cross_screen_forgery_rejected_without_reads_or_mutation(
    state_name: str,
    callback_template: str,
    offset: int,
    has_more: bool,
    has_kw: bool,
    has_price: bool,
) -> None:
    search_port = FakeSearchPort(SearchPage((_item(),)))
    detail_port = FakeDetailPort(_detail())
    chat = FilterChat(search_port=search_port, detail_port=detail_port)
    draft = _priced_draft(
        keyword="дрель" if has_kw else None,
        currency=Currency.RUB if has_price else None,
        period_unit=Unit.DAY if has_price else None,
        min_price=Decimal("100.00") if has_price else None,
        max_price=Decimal("500.00") if has_price else None,
    )
    seeded = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token=TOKEN,
        draft=draft,
        city_label=CITY_LABEL,
        offset=offset,
        has_more=has_more,
    )
    await chat.seed(seeded, state_name)

    await chat.feed(callback=callback_template)

    assert len(chat.answers) == 1
    assert chat.answers[0].text == _STALE
    assert not chat.messages
    assert await chat.state.get_state() == _search_state(state_name).state
    assert await chat.state.get_data() == seeded.to_storage()
    assert not search_port.calls
    assert not detail_port.calls
    assert not chat.identity.calls


@pytest.mark.parametrize("state_name", ALL_SEARCH_STATE_NAMES)
async def test_stateless_exit_rejected_across_all_seventeen_search_states(
    state_name: str,
) -> None:
    chat = FilterChat()
    seeded = _session_for_state(
        state_name, SearchSession(ACTOR.telegram_user_id, TOKEN, _priced_draft())
    )
    await chat.seed(seeded, state_name)

    await chat.feed(callback="src:exit")

    assert len(chat.answers) == 1
    assert chat.answers[0].text == _STALE
    assert not chat.messages
    assert await chat.state.get_state() == _search_state(state_name).state
    assert not chat.identity.calls


# --- Group 7: Missing-unit price-state guards & passive message consumption ---


@pytest.mark.parametrize(
    ("state_name", "callback"),
    [
        ("price_menu", f"src:pbnd:min:{TOKEN}"),
        ("price_menu", f"src:pbnd:max:{TOKEN}"),
        ("price_menu", f"src:pbnd:unit:{TOKEN}"),
        ("price_menu", f"src:clr:pmin:{TOKEN}"),
        ("price_menu", f"src:clr:pmax:{TOKEN}"),
        ("price_menu", f"src:clr:price:{TOKEN}"),
        ("price_menu", f"src:act:filters:{TOKEN}"),
        ("price_menu", f"src:act:cancel:{TOKEN}"),
        ("awaiting_min_price", f"src:pbnd:back:{TOKEN}"),
        ("awaiting_max_price", f"src:pbnd:back:{TOKEN}"),
    ],
)
async def test_price_states_without_unit_reject_price_callbacks_cleanly(
    state_name: str, callback: str
) -> None:
    search_port = FakeSearchPort()
    detail_port = FakeDetailPort()
    chat = FilterChat(search_port=search_port, detail_port=detail_port)
    unitless = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token=TOKEN,
        draft=_priced_draft(
            currency=None, period_unit=None, min_price=None, max_price=None
        ),
        city_label=CITY_LABEL,
    )
    await chat.seed(unitless, state_name)

    await chat.feed(callback=callback)

    assert len(chat.answers) == 1
    assert chat.answers[0].text == _STALE
    assert not chat.messages
    assert await chat.state.get_state() == _search_state(state_name).state
    assert await chat.state.get_data() == unitless.to_storage()
    assert not search_port.calls
    assert not detail_port.calls
    assert not chat.identity.calls


async def test_tampered_unitless_price_menu_preserves_global_escapes() -> None:
    detail_port = FakeDetailPort(_detail())
    chat = FilterChat(detail_port=detail_port)
    unitless = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token=TOKEN,
        draft=_priced_draft(
            currency=None, period_unit=None, min_price=None, max_price=None
        ),
        city_label=CITY_LABEL,
    )

    await chat.seed(unitless, "price_menu")
    await chat.feed(text="/start")
    assert not chat.sentinel_hits
    assert await chat.state.get_state() is None
    assert "nav:search" in chat.buttons()

    await chat.seed(unitless, "price_menu")
    await chat.feed(callback="nav:search")
    assert await chat.state.get_state() == SearchStates.active.state
    assert (await chat.state.get_data())["token"] != TOKEN

    await chat.seed(unitless, "price_menu")
    await chat.feed(callback=f"src:open:{LISTING_ID.hex}")
    assert await chat.state.get_state() == _search_state("detail").state
    assert (await chat.state.get_data())["token"] != TOKEN
    assert f"<code>{LISTING_ID}</code>" in chat.messages[0].text


@pytest.mark.parametrize("state_name", ["awaiting_min_price", "awaiting_max_price"])
async def test_price_text_input_without_unit_recovers_to_hub_without_mutation(
    state_name: str,
) -> None:
    search_port = FakeSearchPort()
    chat = FilterChat(search_port=search_port)
    unitless = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token=TOKEN,
        draft=_priced_draft(
            currency=None, period_unit=None, min_price=None, max_price=None
        ),
        city_label=CITY_LABEL,
        offset=5,
        has_more=True,
    )
    await chat.seed(unitless, state_name)

    await chat.feed(text="250.00")

    assert not chat.sentinel_hits
    assert not search_port.calls
    assert await chat.state.get_state() == SearchStates.active.state
    reloaded = SearchSession.load(ACTOR, await chat.state.get_data())
    assert reloaded is not None
    assert reloaded.draft == unitless.draft
    assert reloaded.token != TOKEN
    assert "Сначала выберите валюту и период аренды." in chat.all_texts()


@pytest.mark.parametrize("state_name", PASSIVE_STATE_NAMES)
async def test_passive_search_states_consume_non_start_messages_without_leaking(
    state_name: str,
) -> None:
    chat = FilterChat()
    seeded = _session_for_state(
        state_name, SearchSession(ACTOR.telegram_user_id, TOKEN, _priced_draft())
    )
    await chat.seed(seeded, state_name)

    await chat.feed(text="случайный текст")

    assert not chat.sentinel_hits
    assert not chat.messages
    assert await chat.state.get_state() == _search_state(state_name).state
    assert await chat.state.get_data() == seeded.to_storage()


# --- Group 8: Authorization, wrong-actor/expired Redis, foreign FSM & escapes ---


@pytest.mark.parametrize(
    "state_name", ["awaiting_keyword", "awaiting_min_price", "awaiting_max_price"]
)
async def test_awaiting_text_enforces_wrong_actor_expired_and_untrusted_guards(
    state_name: str,
) -> None:
    search_port = FakeSearchPort()
    chat = FilterChat(search_port=search_port)

    # Wrong actor in Redis clears FSM and shows ACTOR_MISMATCH.
    await chat.state.set_state(_search_state(state_name))
    await chat.state.set_data({"telegram_user_id": 999, "token": TOKEN})
    await chat.feed(text="100")
    assert not chat.sentinel_hits
    assert await chat.state.get_state() is None
    assert "подтвердить" in chat.messages[0].text.lower()
    assert set(chat.buttons()) == {"src:exit"}

    # Expired/corrupted data clears FSM and shows expired view.
    await chat.state.set_state(_search_state(state_name))
    await chat.state.set_data({})
    await chat.feed(text="100")
    assert not chat.sentinel_hits
    assert await chat.state.get_state() is None
    assert "истёк" in chat.messages[0].text

    # Untrusted bot sender is ignored without mutating valid session.
    seeded = SearchSession(ACTOR.telegram_user_id, TOKEN, _priced_draft())
    await chat.seed(seeded, state_name)
    chat.sender["is_bot"] = True
    await chat.feed(text="100")
    assert not chat.messages
    assert await chat.state.get_state() == _search_state(state_name).state
    assert await chat.state.get_data() == seeded.to_storage()
    assert not search_port.calls


@pytest.mark.parametrize("foreign_state", FOREIGN_STATES)
@pytest.mark.parametrize(
    "callback",
    [
        f"src:flt:kw:{TOKEN}",
        f"src:flt:price:{TOKEN}",
        f"src:flt:city:{TOKEN}",
        f"src:pcur:RUB:{TOKEN}",
        f"src:punit:RUB:DAY:{TOKEN}",
        f"src:pbnd:min:{TOKEN}",
        f"src:clr:kw:{TOKEN}",
        f"src:clr:city:{TOKEN}",
        f"src:city:all:{TOKEN}",
        f"src:csel:{CITY_ID.hex}:{TOKEN}",
    ],
)
async def test_foreign_fsm_states_reject_filter_callbacks(
    foreign_state: State, callback: str
) -> None:
    chat = FilterChat()
    await chat.state.set_state(foreign_state)
    await chat.state.set_data({"foreign": "keep"})

    await chat.feed(callback=callback)

    assert len(chat.answers) == 1
    assert chat.answers[0].text == _UNAVAILABLE
    assert not chat.messages
    assert await chat.state.get_state() == foreign_state.state
    assert await chat.state.get_data() == {"foreign": "keep"}


@pytest.mark.parametrize(
    "state_name",
    [
        "awaiting_keyword",
        "choosing_period_rub",
        "price_menu",
        "awaiting_min_price",
        "awaiting_city_query",
        "choosing_city",
        "city_error",
    ],
)
async def test_intentional_escapes_start_nav_search_and_stateless_open(
    state_name: str,
) -> None:
    detail_port = FakeDetailPort(_detail(), Code.FORBIDDEN)
    identity = FakeIdentityPort(CURRENT_ENTRY)
    chat = FilterChat(detail_port=detail_port, identity_port=identity)
    seeded = _session_for_state(
        state_name, SearchSession(ACTOR.telegram_user_id, TOKEN, _priced_draft())
    )

    # 1. /start escapes cleanly to entry router.
    await chat.seed(seeded, state_name)
    await chat.feed(text="/start")
    assert not chat.sentinel_hits
    assert await chat.state.get_state() is None
    assert "nav:search" in chat.buttons()

    # 2. nav:search re-authorizes freshly (revoked -> clears state).
    await chat.seed(seeded, state_name)
    identity.response = LEGAL_ENTRY
    await chat.feed(callback="nav:search")
    assert await chat.state.get_state() is None
    assert "nav:update_legal" in chat.buttons()
    identity.response = CURRENT_ENTRY

    # 3. src:open:<id> runs fresh detail auth, rotates token, clears transient city
    #    data, saves detail state; auth failure clears FSM cleanly.
    await chat.seed(seeded, state_name)
    await chat.feed(callback=f"src:open:{LISTING_ID.hex}")
    assert await chat.state.get_state() == _search_state("detail").state
    detail_data = await chat.state.get_data()
    assert detail_data["token"] != TOKEN
    assert detail_data["city_candidates"] == []
    assert detail_data["city_query"] is None
    assert f"<code>{LISTING_ID}</code>" in chat.messages[0].text

    await chat.feed(callback=f"src:open:{LISTING_ID.hex}")
    assert await chat.state.get_state() is None
    assert set(chat.buttons()) == {"src:exit"}
    assert "нет доступа" in chat.messages[0].text.lower()


# --- Group 9: Real Marketplace ASGI interop (Unicode parity, price, offset reset) ---

_ASGI_COMBINING_ID = UUID(int=1201).hex
_ASGI_DECOMPOSED_ID = UUID(int=1202).hex
_ASGI_DELETED_ID = UUID(int=1209).hex


def _returned_listing_ids(chat: FilterChat) -> list[str]:
    return [
        cb.removeprefix("src:open:")
        for cb in chat.buttons()
        if cb.startswith("src:open:")
    ]


def _build_asgi_rows() -> tuple[object, ...]:
    candidate_cls = SEARCH_MOD["SearchCandidate"]
    state_cls = SEARCH_MOD["ListingAvailabilityState"]
    status_enum = SEARCH_MOD["ListingStatus"]
    listing_id_cls = SEARCH_MOD["ListingId"]
    location_cls = SEARCH_MOD["ListingLocation"]
    price_cls = SEARCH_MOD["RentalPrice"]
    currency_enum = SEARCH_MOD["Currency"]
    unit_enum = SEARCH_MOD["RentalPeriodUnit"]
    city = SEARCH_MOD["CITY"]

    def _row(
        idx: int,
        title: str,
        desc: str,
        amount: str,
        cur: object = currency_enum.RUB,
        unit: object = unit_enum.DAY,
        *,
        status: object = status_enum.APPROVED,
        approved_version: int | None = 1,
        restricted: bool = False,
        active: bool = True,
    ) -> object:
        return candidate_cls(
            state_cls(
                listing_id_cls(UUID(int=1200 + idx)),
                status,
                1,
                approved_version,
                active,
                is_restricted=restricted,
            ),
            title,
            desc,
            price_cls(Decimal(amount), cur, unit),
            location_cls(city.city_id, None),
        )

    return (
        _row(1, "Лот ё\u0300 бесплатный", "Проверка combining mark", "0.00"),
        _row(2, "Е\u0308жик %_\\ Straße", "Платный подходящий лот", "250.50"),
        _row(3, "Ежик %_\\ strasse", "Слишком дорогой", "900.00"),
        _row(4, "Ежик %_\\ strasse", "В долларах", "100.00", currency_enum.USD),
        _row(5, "Ежик %_\\ strasse", "Аренда за час", "100.00", unit=unit_enum.HOUR),
        _row(6, "Лот ё\u0300 скрытый", "Ограниченный лот", "0.00", restricted=True),
        _row(7, "Лот ё\u0300 неактивный", "Неактивный лот", "0.00", active=False),
        _row(
            8,
            "Лот ё\u0300 черновик",
            "Черновик объявления",
            "0.00",
            status=status_enum.DRAFT,
            approved_version=None,
            active=False,
        ),
        _row(9, "Лот ё\u0300 удаляемый", "Удаляемое объявление", "0.00"),
        *(
            _row(10 + i, f"Общий лот #{i + 1}", "Для пагинации", "150.00")
            for i in range(6)
        ),
    )


async def test_asgi_keyword_combining_mark_and_lst005_eligibility() -> None:
    harness = SEARCH_MOD["_Harness"]()
    rows = _build_asgi_rows()
    harness.double.rows = rows
    transport = RecordingASGITransport(harness.app)
    client_settings = MarketplaceClientSettings(
        "http://marketplace.test", SEARCH_MOD["GW_TOKEN"], 2.0
    )
    async with HttpDiscoveryGatewayClient(
        client_settings, transport=transport
    ) as client:
        chat = FilterChat(
            search_port=client,
            detail_port=client,
            user_id=SEARCH_MOD["ACTOR_ID"],
            username="search_actor",
        )
        await chat.feed(callback="nav:search")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:flt:kw:{t}")
        await chat.feed(text="ё\u0300")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:act:run:{t}")
        assert transport.statuses[-1] == 200
        assert transport.request_bodies[-1]["keyword"] == "ё\u0300"
        # Eligible combining-mark listings only; restricted/inactive/draft excluded.
        assert _returned_listing_ids(chat) == [_ASGI_DELETED_ID, _ASGI_COMBINING_ID]
        body = chat.all_texts()
        assert "Лот ё\u0300 бесплатный" in body
        assert "Лот ё\u0300 удаляемый" in body
        assert "Лот ё\u0300 скрытый" not in body
        assert "Лот ё\u0300 неактивный" not in body
        assert "Лот ё\u0300 черновик" not in body
        assert "Е\u0308жик" not in body

        # Permanently delete the second match -> absent on current refresh read.
        harness.double.rows = tuple(r for idx, r in enumerate(rows) if idx != 8)
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:nav:retry:{t}")
        assert transport.statuses[-1] == 200
        assert _returned_listing_ids(chat) == [_ASGI_COMBINING_ID]
        refreshed = chat.all_texts()
        assert "Лот ё\u0300 бесплатный" in refreshed
        assert "Лот ё\u0300 удаляемый" not in refreshed
        assert "Лот ё\u0300 скрытый" not in refreshed
        assert "Лот ё\u0300 неактивный" not in refreshed
        assert "Лот ё\u0300 черновик" not in refreshed


async def test_asgi_decomposed_keyword_exact_price_zero_min_and_free_only() -> None:
    harness = SEARCH_MOD["_Harness"]()
    rows = _build_asgi_rows()
    harness.double.rows = tuple(r for idx, r in enumerate(rows) if idx != 8)
    transport = RecordingASGITransport(harness.app)
    client_settings = MarketplaceClientSettings(
        "http://marketplace.test", SEARCH_MOD["GW_TOKEN"], 2.0
    )
    async with HttpDiscoveryGatewayClient(
        client_settings, transport=transport
    ) as client:
        chat = FilterChat(
            search_port=client,
            detail_port=client,
            user_id=SEARCH_MOD["ACTOR_ID"],
            username="search_actor",
        )
        await chat.feed(callback="nav:search")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:flt:kw:{t}")
        await chat.feed(text="  Е\u0308ЖИК\u00a0%_\\  STRAßE  ")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:flt:price:{t}")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:pcur:RUB:{t}")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:punit:RUB:DAY:{t}")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:pbnd:min:{t}")
        await chat.feed(text="0")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:pbnd:max:{t}")
        await chat.feed(text="300,00")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:act:filters:{t}")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:act:run:{t}")
        assert transport.statuses[-1] == 200
        assert transport.request_bodies[-1]["price"] == {
            "currency": "RUB",
            "period_unit": "DAY",
            "min_amount": "0.00",
            "max_amount": "300.00",
        }
        # Only exact RUB/DAY match within [0.00, 300.00]; 900/USD/HOUR excluded.
        assert _returned_listing_ids(chat) == [_ASGI_DECOMPOSED_ID]
        paid_body = chat.all_texts()
        assert escape("Е\u0308жик %_\\ Straße", quote=True) in paid_body
        assert "250.50" in paid_body
        assert "900.00" not in paid_body
        assert "100.00" not in paid_body

        # Clear keyword and set max="0" -> serialized 0.00..0.00 returns free only.
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:act:filters:{t}")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:flt:kw:{t}")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:clr:kw:{t}")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:flt:price:{t}")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:pbnd:max:{t}")
        await chat.feed(text="0")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:act:filters:{t}")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:act:run:{t}")
        assert transport.statuses[-1] == 200
        assert transport.request_bodies[-1]["price"] == {
            "currency": "RUB",
            "period_unit": "DAY",
            "min_amount": "0.00",
            "max_amount": "0.00",
        }
        assert _returned_listing_ids(chat) == [_ASGI_COMBINING_ID]
        free_body = chat.all_texts()
        assert "Лот ё\u0300 бесплатный" in free_body
        assert "Бесплатно" in free_body and "0.00" in free_body
        assert "250.50" not in free_body
        assert "900.00" not in free_body
        assert "150.00" not in free_body
        assert "100.00" not in free_body
        assert "Лот ё\u0300 скрытый" not in free_body
        assert "Лот ё\u0300 неактивный" not in free_body
        assert "Лот ё\u0300 черновик" not in free_body


async def test_asgi_filter_edit_resets_pagination_offset_and_revocation_clears_fsm(
    caplog: pytest.LogCaptureFixture,
) -> None:
    harness = SEARCH_MOD["_Harness"]()
    harness.double.rows = _build_asgi_rows()
    transport = RecordingASGITransport(harness.app)
    client_settings = MarketplaceClientSettings(
        "http://marketplace.test", SEARCH_MOD["GW_TOKEN"], 2.0
    )
    trace_filter = CorrelationIdFilter()
    caplog.handler.addFilter(trace_filter)
    caplog.set_level(logging.INFO, logger="telegram_gateway")
    try:
        async with HttpDiscoveryGatewayClient(
            client_settings, transport=transport
        ) as client:
            chat = FilterChat(
                search_port=client,
                detail_port=client,
                user_id=SEARCH_MOD["ACTOR_ID"],
                username="search_actor",
            )
            await chat.feed(callback="nav:search")
            t = str((await chat.state.get_data())["token"])
            await chat.feed(callback=f"src:act:run:{t}")
            t = str((await chat.state.get_data())["token"])
            await chat.feed(callback=f"src:nav:next:{t}")
            t = str((await chat.state.get_data())["token"])
            await chat.feed(callback=f"src:act:filters:{t}")
            t = str((await chat.state.get_data())["token"])
            await chat.feed(callback=f"src:flt:kw:{t}")
            await chat.feed(text="Общий лот")
            t = str((await chat.state.get_data())["token"])
            await chat.feed(callback=f"src:act:run:{t}")
            assert transport.offsets == [0, 5, 0]

            harness.double.user = replace(
                SEARCH_MOD["USER"],
                terms_acceptance=SEARCH_MOD["TermsOfServiceAcceptance"](
                    "terms-old", SEARCH_MOD["NOW"]
                ),
            )
            t = str((await chat.state.get_data())["token"])
            await chat.feed(callback=f"src:nav:retry:{t}")
            assert transport.statuses[-1] == 403
            assert await chat.state.get_state() is None
            assert await chat.state.get_data() == {}
            assert "Общий лот" not in chat.all_texts()
            assert "конфиденциальности" in chat.messages[0].text
            assert "Общий лот" not in caplog.text
            assert SEARCH_MOD["GW_TOKEN"] not in caplog.text
    finally:
        caplog.handler.removeFilter(trace_filter)
