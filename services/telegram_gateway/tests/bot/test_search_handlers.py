"""Dispatcher, FSM isolation and ASGI interoperability tests for SRC-11b2."""

import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from html import escape
from pathlib import Path
from runpy import run_path
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.fsm.state import State
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, SendMessage, SendPhoto
from aiogram.types import InlineKeyboardMarkup, Update
from fastapi import FastAPI

from telegram_gateway.bot.admin_listings_handlers import AdminListingStates
from telegram_gateway.bot.draft_steps import DraftStates
from telegram_gateway.bot.entry_handlers import RegistrationStates, create_entry_router
from telegram_gateway.bot.listing_moderation_context import ListingModerationStates
from telegram_gateway.bot.moderator_handlers import ModeratorAdminStates
from telegram_gateway.bot.owner_edit_context import OwnerEditStates
from telegram_gateway.bot.owner_listings_actions import OwnerListingStates
from telegram_gateway.bot.profile_handlers import ProfileStates
from telegram_gateway.bot.runtime_routers import create_dispatcher
from telegram_gateway.bot.search_context import SearchSession, SearchStates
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
    GatewayTelegramActor,
    GatewayUserSummary,
    IdentityGatewayPort,
)
from telegram_gateway.identity.contract import (
    GatewayContractErrorCode as Code,
)
from telegram_gateway.identity.domain.navigation import (
    EntryNavigationView,
    NavigationAction,
    NavigationOption,
    NavigationScreen,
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
DETAIL_MOD = run_path(str(MARKET_TESTS / "http/test_discovery_detail.py"))
INTEROP_MOD = run_path(
    str(TESTS_ROOT / "telegram_gateway/tests/discovery/test_marketplace_interop.py")
)

SETTINGS = GatewayRuntimeSettings.from_env(
    {
        "TELEGRAM_BOT_TOKEN": "42:" + "fake_search_token_" * 2,
        "GATEWAY_MARKETPLACE_BASE_URL": "http://marketplace.test",
        "GATEWAY_MARKETPLACE_SERVICE_TOKEN": "fake-gateway-service-token-991",
        "GATEWAY_REDIS_URL": "redis://gateway_fsm:disposable-pass@127.0.0.1/0",
        "GATEWAY_TERMS_VERSION": "terms-v1",
        "GATEWAY_PRIVACY_NOTICE_VERSION": "privacy-v1",
    }
)
ACTOR = GatewayTelegramActor(123, "renter")
USER_SUMMARY = GatewayUserSummary(UUID(int=1), "Анна", "renter")
CURRENT_ENTRY = GatewayEntryResponse(
    GatewayRegistrationState.REGISTERED_CURRENT, USER_SUMMARY
)
UNREGISTERED_ENTRY = GatewayEntryResponse(GatewayRegistrationState.UNREGISTERED, None)
LEGAL_ENTRY = GatewayEntryResponse(
    GatewayRegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS, None
)
CITY_ID = UUID("00000000-0000-4000-8000-0000000000ab")
CITY_LABEL = "Киров, Кировская область"
LISTING_ID = UUID("550e8400-e29b-41d4-a716-446655440000")
OTHER_LISTING_ID = UUID("550e8400-e29b-41d4-a716-446655440001")
CREATED_AT = datetime(2026, 2, 1, 10, 0, tzinfo=UTC)
UPDATED_AT = datetime(2026, 2, 2, 12, 30, tzinfo=UTC)
SECRET_DIAG = "private-upstream-diagnostic-555"
SECRET_KEYWORD = "секретная_дрель <tag>&\"'"
RADIUS_LAT = Decimal("55.751244")
RADIUS_LON = Decimal("37.618423")

FOREIGN_STATES: tuple[State, ...] = (
    RegistrationStates.waiting_display_name,
    ProfileStates.waiting_display_name,
    ModeratorAdminStates.waiting_target_user_id,
    DraftStates.waiting_text,
    OwnerListingStates.confirming_action,
    OwnerEditStates.choosing_field,
    ListingModerationStates.inspected,
    AdminListingStates.waiting_listing_id,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _search_state(name: str) -> State:
    value = getattr(SearchStates, name)
    assert isinstance(value, State)
    return value


def _combined_draft(user_id: int = ACTOR.telegram_user_id) -> SearchDraft:
    return SearchDraft(
        telegram_user_id=user_id,
        keyword=SECRET_KEYWORD,
        city_id=CITY_ID,
        latitude=RADIUS_LAT,
        longitude=RADIUS_LON,
        radius_km=10,
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        min_price=Decimal("0.00"),
        max_price=Decimal("500.00"),
        sort=SearchSort.DISTANCE_ASC,
        limit=5,
    )


def _item(
    listing_id: UUID = LISTING_ID,
    *,
    title: str = '<b>Фотоаппарат</b> & "чехол"',
    amount: Decimal = Decimal("0.00"),
    distance_bucket_km: int | None = None,
) -> SearchItem:
    return SearchItem(
        listing_id=listing_id,
        title=title,
        category=Category.PHOTO_VIDEO,
        amount=amount,
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        city_label=CITY_LABEL,
        photo_count=2,
        created_at=CREATED_AT,
        distance_bucket_km=distance_bucket_km,
    )


def _detail(listing_id: UUID = LISTING_ID) -> PublicListingDetail:
    return PublicListingDetail(
        listing_id=listing_id,
        title='<b>Фотоаппарат</b> & "чехол"',
        description="Полный комплект с аккумулятором.",
        rental_terms="Возврат в чистом виде.",
        category=Category.PHOTO_VIDEO,
        amount=Decimal("0.00"),
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        city_label=CITY_LABEL,
        photo_positions=(0, 1),
        contact_mode=ContactMode.IN_BOT_ONLY,
        created_at=CREATED_AT,
        updated_at=UPDATED_AT,
    )


def _stream_json_response(
    status: int, body: dict[str, object], *, trace: str
) -> httpx.Response:
    encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
    return httpx.Response(
        status,
        headers=[
            ("Content-Type", "application/json"),
            ("X-Correlation-Id", trace),
        ],
        stream=httpx.ByteStream(encoded),
    )


def _assert_auth_prompt(code: Code, text: str) -> None:
    lower = text.lower()
    if code is Code.UNREGISTERED:
        assert "/start" in text and "регистрац" in lower
    elif code is Code.LEGAL_RECORDS_REQUIRED:
        assert "/start" in text and "конфиденциальности" in text
    elif code is Code.FORBIDDEN:
        assert "нет доступа" in lower
    else:
        assert "подтвердить" in lower


class _DetailSubclass(PublicListingDetail):
    pass


class RecordingASGITransport(httpx.ASGITransport):
    """Record outgoing JSON search bodies/offsets without consuming responses."""

    def __init__(self, app: FastAPI) -> None:
        super().__init__(app=app)
        self.statuses: list[int] = []
        self.cache_controls: list[str | None] = []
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
        assert response.headers.get_list("x-correlation-id") == [
            request.headers["X-Correlation-Id"]
        ]
        self.statuses.append(response.status_code)
        self.cache_controls.append(response.headers.get("Cache-Control"))
        return response


class _ObservingDiscoveryPort(SearchPort, PublicListingDetailPort):
    """Record mapped GatewayContractError codes before re-raising."""

    def __init__(self, inner: HttpDiscoveryGatewayClient) -> None:
        self._inner = inner
        self.error_codes: list[Code] = []

    async def search(
        self, actor: GatewayTelegramActor, draft: SearchDraft, offset: int
    ) -> SearchPage:
        try:
            return await self._inner.search(actor, draft, offset)
        except GatewayContractError as error:
            self.error_codes.append(error.code)
            raise

    async def get_public_listing_detail(
        self,
        actor: GatewayTelegramActor,
        listing_id: UUID,
        *,
        correlation_id: str | None = None,
    ) -> PublicListingDetail | None:
        try:
            return await self._inner.get_public_listing_detail(
                actor, listing_id, correlation_id=correlation_id
            )
        except GatewayContractError as error:
            self.error_codes.append(error.code)
            raise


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


class RestrictedEntryService(EntryInteractionService):
    """Entry service returning MAIN_MENU without SEARCH_LISTINGS option."""

    async def handle_start(
        self,
        actor: GatewayTelegramActor,
        *,
        pending_deep_link: str | None = None,
        correlation_id: str | None = None,
    ) -> EntryNavigationView:
        return EntryNavigationView(
            NavigationScreen.MAIN_MENU,
            "С возвращением! Выберите действие.",
            (NavigationOption(NavigationAction.VIEW_HELP, "Помощь"),),
            user=USER_SUMMARY,
        )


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
            raise GatewayContractError(outcome, correlation_id="trace-fake")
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


class SearchChat:
    def __init__(
        self,
        *,
        search_port: SearchPort,
        detail_port: PublicListingDetailPort,
        identity_port: FakeIdentityPort | None = None,
        entry_service: EntryInteractionService | None = None,
        user_id: int = 123,
        username: str | None = "renter",
    ) -> None:
        self.identity = identity_port or FakeIdentityPort()
        self.entry = entry_service or EntryInteractionService(self.identity)
        self.session = AsyncMock()
        self.bot = Bot(SETTINGS.bot_token, session=self.session)
        self.dispatcher = create_dispatcher(MemoryStorage())
        self.dispatcher.include_routers(
            create_search_router(
                SearchInteraction(search_port), detail_port, self.entry
            ),
            create_entry_router(self.entry, SETTINGS),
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
        include_sender: bool = True,
        include_callback_message: bool = True,
        inaccessible_callback_message: bool = False,
    ) -> None:
        self.update_id += 1
        self.session.reset_mock()
        message: dict[str, object] = {
            "message_id": self.update_id,
            "date": 123,
            "chat": {"type": self.chat_type, "id": self.user_id},
        }
        if include_sender:
            message["from"] = self.sender
        if text is not None:
            message["text"] = text
        if extra_message:
            message.update(extra_message)
        if callback is None:
            event: dict[str, object] = {"message": message}
        else:
            cb_query: dict[str, object] = {
                "id": f"click-{self.update_id}",
                "chat_instance": "chat",
                "from": self.sender,
                "data": callback,
            }
            if include_callback_message:
                if inaccessible_callback_message:
                    cb_query["message"] = {
                        "message_id": self.update_id,
                        "date": 0,
                        "chat": {"type": self.chat_type, "id": self.user_id},
                    }
                else:
                    cb_query["message"] = message | {
                        "from": {"id": 42, "first_name": "Bot", "is_bot": True}
                    }
            event = {"callback_query": cb_query}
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

    @property
    def photos(self) -> list[SendPhoto]:
        return [
            call.args[1]
            for call in self.session.await_args_list
            if isinstance(call.args[1], SendPhoto)
        ]

    def all_texts(self) -> str:
        return "\n".join(msg.text for msg in self.messages)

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

    async def enter_search(self) -> str:
        await self.feed(callback="nav:search")
        assert len(self.answers) == 1 and self.answers[0].text is None
        assert not self.photos
        data = await self.state.get_data()
        token = data["token"]
        assert isinstance(token, str)
        return token


@pytest.mark.parametrize(
    ("entry_response", "expected_button"),
    [
        (UNREGISTERED_ENTRY, "nav:start_registration"),
        (LEGAL_ENTRY, "nav:update_legal"),
    ],
)
async def test_nav_search_blocks_unregistered_and_stale_legal(
    entry_response: GatewayEntryResponse, expected_button: str
) -> None:
    search_port = FakeSearchPort()
    detail_port = FakeDetailPort()
    chat = SearchChat(
        search_port=search_port,
        detail_port=detail_port,
        identity_port=FakeIdentityPort(entry_response),
    )

    await chat.feed(callback="nav:search")

    assert len(chat.answers) == 1 and chat.answers[0].text is None
    assert not chat.photos
    assert expected_button in chat.buttons()
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}
    assert not search_port.calls and not detail_port.calls


async def test_nav_search_enforces_search_listings_menu_membership() -> None:
    search_port = FakeSearchPort()
    detail_port = FakeDetailPort()
    identity = FakeIdentityPort()
    chat = SearchChat(
        search_port=search_port,
        detail_port=detail_port,
        identity_port=identity,
        entry_service=RestrictedEntryService(identity),
    )

    await chat.feed(callback="nav:search")

    assert len(chat.answers) == 1 and chat.answers[0].text is None
    assert not chat.photos
    assert "У вас нет доступа к этому действию." in chat.messages[0].text
    assert await chat.state.get_state() is None
    assert not search_port.calls


async def test_nav_search_reentry_resets_filters_or_clears_on_revocation() -> None:
    search_port = FakeSearchPort()
    detail_port = FakeDetailPort()
    identity = FakeIdentityPort()
    chat = SearchChat(
        search_port=search_port,
        detail_port=detail_port,
        identity_port=identity,
    )

    seeded = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token="0123456789abcdef",
        draft=_combined_draft(),
        city_label=CITY_LABEL,
        offset=10,
        has_more=True,
    )
    await seeded.save(chat.state)

    # Authorized re-entry discards previous filters/center and rotates token.
    await chat.feed(callback="nav:search")
    assert len(chat.answers) == 1 and chat.answers[0].text is None
    assert not chat.photos
    reloaded = SearchSession.load(ACTOR, await chat.state.get_data())
    assert reloaded is not None
    assert reloaded.draft == SearchDraft(telegram_user_id=ACTOR.telegram_user_id)
    assert reloaded.city_label is None
    assert reloaded.offset == 0
    assert reloaded.has_more is False
    assert reloaded.token != seeded.token

    # Revoked entry while in SearchStates.active clears FSM state cleanly.
    await seeded.save(chat.state)
    identity.response = LEGAL_ENTRY
    await chat.feed(callback="nav:search")
    assert len(chat.answers) == 1 and chat.answers[0].text is None
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}
    assert "nav:update_legal" in chat.buttons()

    # Missing SEARCH_LISTINGS option on re-entry clears SearchStates.active.
    denied_chat = SearchChat(
        search_port=search_port,
        detail_port=detail_port,
        identity_port=FakeIdentityPort(),
        entry_service=RestrictedEntryService(FakeIdentityPort()),
    )
    await seeded.save(denied_chat.state)
    await denied_chat.feed(callback="nav:search")
    assert await denied_chat.state.get_state() is None
    assert await denied_chat.state.get_data() == {}
    assert "У вас нет доступа к этому действию." in denied_chat.messages[0].text
    assert not search_port.calls and not detail_port.calls


@pytest.mark.parametrize("foreign_state", FOREIGN_STATES)
@pytest.mark.parametrize(
    "callback",
    [
        "nav:search",
        "src:act:run:0123456789abcdef",
        "src:act:menu:0123456789abcdef",
        "src:act:cancel:0123456789abcdef",
        "src:nav:next:0123456789abcdef",
        f"src:open:{LISTING_ID.hex}",
        "src:exit",
    ],
)
async def test_foreign_fsm_states_reject_all_search_callbacks(
    foreign_state: State, callback: str
) -> None:
    search_port = FakeSearchPort(SearchPage((_item(),)))
    detail_port = FakeDetailPort(_detail())
    chat = SearchChat(search_port=search_port, detail_port=detail_port)
    await chat.state.set_state(foreign_state)
    await chat.state.set_data({"foreign_key": "keep-me"})

    await chat.feed(callback=callback)

    assert len(chat.answers) == 1
    assert chat.answers[0].text and "недоступна" in chat.answers[0].text
    assert not chat.messages
    assert await chat.state.get_state() == foreign_state.state
    assert await chat.state.get_data() == {"foreign_key": "keep-me"}
    assert not chat.identity.calls
    assert not search_port.calls
    assert not detail_port.calls


async def test_token_rotation_back_detail_roundtrip_reset_and_exit_isolation() -> None:
    combined = _combined_draft()
    page1 = SearchPage(
        (
            _item(LISTING_ID, distance_bucket_km=3),
            *(_item(UUID(int=303 - i), distance_bucket_km=3) for i in range(4)),
        ),
        next_offset=5,
    )
    page2 = SearchPage(
        (_item(OTHER_LISTING_ID, distance_bucket_km=5),), next_offset=None
    )
    search_port = FakeSearchPort(page1, page2, page1, page2, page2)
    detail_port = FakeDetailPort(_detail())
    chat = SearchChat(search_port=search_port, detail_port=detail_port)

    # Enter first, then seed combined filters so preservation/reset discriminate.
    await chat.enter_search()
    seeded = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token="0123456789abcdef",
        draft=combined,
        city_label=CITY_LABEL,
        offset=0,
        has_more=False,
    )
    await seeded.save(chat.state)
    t0 = seeded.token

    # Stateless src:exit is rejected while an active search session exists.
    await chat.feed(callback="src:exit")
    assert len(chat.answers) == 1 and chat.answers[0].text
    assert "устарела" in chat.answers[0].text or "недоступна" in chat.answers[0].text
    assert await chat.state.get_state() == SearchStates.active.state
    assert len(chat.identity.calls) == 1

    # Running search rotates the session token; replaying t0 is rejected.
    await chat.feed(callback=f"src:act:run:{t0}")
    assert not chat.photos
    assert await chat.state.get_state() == _search_state("results").state
    t1 = str((await chat.state.get_data())["token"])
    assert t1 != t0
    await chat.feed(callback=f"src:act:run:{t0}")
    assert len(chat.answers) == 1 and chat.answers[0].text
    assert "устарела" in chat.answers[0].text
    assert len(search_port.calls) == 1

    # Pagination forward rotates token; replaying t1 is rejected.
    await chat.feed(callback=f"src:nav:next:{t1}")
    assert not chat.photos
    assert await chat.state.get_state() == _search_state("results").state
    t2 = str((await chat.state.get_data())["token"])
    assert t2 != t1
    await chat.feed(callback=f"src:nav:next:{t1}")
    assert len(chat.answers) == 1 and chat.answers[0].text
    assert len(search_port.calls) == 2

    # Positive pagination back (offset 5 -> 0) preserves combined filters.
    await chat.feed(callback=f"src:nav:back:{t2}")
    assert not chat.photos
    assert await chat.state.get_state() == _search_state("results").state
    assert search_port.calls[2] == (ACTOR, combined.with_exact_prices(), 0)
    back_state = SearchSession.load(ACTOR, await chat.state.get_data())
    assert back_state is not None
    assert back_state.draft == combined
    assert back_state.city_label == CITY_LABEL
    assert back_state.offset == 0
    assert back_state.has_more is True
    assert back_state.token != t2

    # Return to page 2 (offset=5) and open detail -> token rotates, stale rejected.
    await chat.feed(callback=f"src:nav:next:{back_state.token}")
    t2c = str((await chat.state.get_data())["token"])
    await chat.feed(callback=f"src:open:{LISTING_ID.hex}")
    assert not chat.photos
    assert await chat.state.get_state() == _search_state("detail").state
    t3 = str((await chat.state.get_data())["token"])
    assert t3 != t2c
    assert f"src:nav:retry:{t3}" in chat.buttons()
    assert f"src:act:filters:{t3}" in chat.buttons()
    await chat.feed(callback=f"src:act:filters:{t2c}")
    assert len(chat.answers) == 1 and chat.answers[0].text

    # "К результатам" from detail runs fresh read at offset=5 preserving combined draft.
    await chat.feed(callback=f"src:nav:retry:{t3}")
    assert not chat.photos
    assert await chat.state.get_state() == _search_state("results").state
    assert search_port.calls[4] == (ACTOR, combined.with_exact_prices(), 5)
    after_return = SearchSession.load(ACTOR, await chat.state.get_data())
    assert after_return is not None
    assert after_return.draft == combined
    assert after_return.city_label == CITY_LABEL
    assert after_return.offset == 5
    assert after_return.has_more is False
    t4 = after_return.token
    assert t4 != t3

    # "К фильтрам" renders hub with escaped keyword while hiding coords/city_id/tokens.
    await chat.feed(callback=f"src:act:filters:{t4}")
    assert not chat.photos
    hub_state = SearchSession.load(ACTOR, await chat.state.get_data())
    assert hub_state is not None
    assert hub_state.draft == combined
    assert hub_state.city_label == CITY_LABEL
    t5 = hub_state.token
    assert t5 != t4
    hub_text = chat.all_texts()
    assert escape(SECRET_KEYWORD, quote=True) in hub_text
    assert CITY_LABEL in hub_text
    for forbidden_text in (
        str(RADIUS_LAT),
        str(RADIUS_LON),
        str(CITY_ID),
        CITY_ID.hex,
        t4,
        t5,
    ):
        assert forbidden_text not in hub_text
    hub_callbacks = chat.all_callbacks()
    for forbidden_cb in (
        SECRET_KEYWORD,
        str(RADIUS_LAT),
        str(RADIUS_LON),
        str(CITY_ID),
        CITY_ID.hex,
        t4,
    ):
        assert all(forbidden_cb not in cb for cb in hub_callbacks)
    assert f"src:act:run:{t5}" in hub_callbacks

    # Reset removes prior filters/center & rotates token; stale cancel is rejected.
    await chat.feed(callback=f"src:act:reset:{t5}")
    assert not chat.photos
    reset_state = SearchSession.load(ACTOR, await chat.state.get_data())
    assert reset_state is not None
    assert reset_state.draft == SearchDraft(telegram_user_id=ACTOR.telegram_user_id)
    assert reset_state.city_label is None
    assert reset_state.offset == 0
    assert reset_state.has_more is False
    t6 = reset_state.token
    assert t6 != t5
    await chat.feed(callback=f"src:act:cancel:{t5}")
    assert len(chat.answers) == 1 and chat.answers[0].text
    assert await chat.state.get_state() == SearchStates.active.state

    # Cancel clears FSM; stale active-session control expires with zero search calls.
    await chat.feed(callback=f"src:act:cancel:{t6}")
    assert "отменён" in chat.messages[0].text
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}
    assert {"nav:search", "src:exit"} == set(chat.buttons())

    await chat.feed(callback=f"src:act:run:{t6}")
    assert "истёк" in chat.messages[0].text
    assert len(search_port.calls) == 5


async def test_menu_returns_propagate_active_correlation_id() -> None:
    search_port = FakeSearchPort()
    detail_port = FakeDetailPort()
    chat = SearchChat(search_port=search_port, detail_port=detail_port)

    # Path 1: token-bound src:act:menu:<token>
    token = await chat.enter_search()
    await chat.feed(callback=f"src:act:menu:{token}")
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}
    assert "nav:search" in chat.buttons()
    assert chat.identity.calls[-1][1] is not None
    menu_cid = chat.identity.calls[-1][1]

    # Path 2: stateless src:exit when raw_state is None
    await chat.feed(callback="src:exit")
    assert "nav:search" in chat.buttons()
    exit_cid = chat.identity.calls[-1][1]
    assert exit_cid is not None
    assert exit_cid != menu_cid


async def test_repeated_stateless_opens_uniform_not_found_and_non_auth_errors() -> None:
    detail_port = FakeDetailPort(
        _detail(LISTING_ID),
        None,
        Code.NOT_FOUND,
        Code.RATE_LIMITED,
        Code.UNAVAILABLE,
        Code.INVALID_RESPONSE,
    )
    chat = SearchChat(search_port=FakeSearchPort(), detail_port=detail_port)

    # First stateless open succeeds with full detail.
    await chat.feed(callback=f"src:open:{LISTING_ID.hex}")
    assert len(chat.answers) == 1 and chat.answers[0].text is None
    assert not chat.photos
    assert f"<code>{LISTING_ID}</code>" in chat.messages[0].text
    assert set(chat.buttons()) == {"nav:search", "src:exit"}

    # Second click (None) and third click (Code.NOT_FOUND) run fresh reads and match.
    await chat.feed(callback=f"src:open:{LISTING_ID.hex}")
    assert len(chat.answers) == 1 and chat.answers[0].text is None
    assert not chat.photos
    none_text = chat.messages[0].text
    none_buttons = set(chat.buttons())
    assert none_text == "Объявление сейчас недоступно."
    assert none_buttons == {"nav:search", "src:exit"}

    await chat.feed(callback=f"src:open:{LISTING_ID.hex}")
    assert len(chat.answers) == 1 and chat.answers[0].text is None
    assert not chat.photos
    assert chat.messages[0].text == none_text
    assert set(chat.buttons()) == none_buttons
    assert len(detail_port.calls) == 3
    cids = [call[2] for call in detail_port.calls]
    assert all(cid is not None for cid in cids)
    assert len(set(cids)) == 3

    # Non-auth detail errors keep active search session intact and offer open retry.
    combined = _combined_draft()
    seeded = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token="0123456789abcdef",
        draft=combined,
        city_label=CITY_LABEL,
        offset=5,
        has_more=True,
    )
    await seeded.save(chat.state)
    prior_tok = seeded.token
    error_texts: dict[Code, str] = {}
    for code in (Code.RATE_LIMITED, Code.UNAVAILABLE, Code.INVALID_RESPONSE):
        await chat.feed(callback=f"src:open:{LISTING_ID.hex}")
        assert len(chat.answers) == 1 and chat.answers[0].text is None
        assert not chat.photos
        assert await chat.state.get_state() == _search_state("detail").state
        reloaded = SearchSession.load(ACTOR, await chat.state.get_data())
        assert reloaded is not None
        assert reloaded.draft == combined
        assert reloaded.city_label == CITY_LABEL
        assert reloaded.offset == 5
        assert reloaded.has_more is True
        assert reloaded.token != prior_tok
        callbacks = chat.all_callbacks()
        assert f"src:open:{LISTING_ID.hex}" in callbacks
        assert f"src:nav:retry:{reloaded.token}" in callbacks
        assert all(prior_tok not in cb for cb in callbacks)
        assert SECRET_KEYWORD not in chat.all_texts()
        error_texts[code] = chat.messages[0].text
        prior_tok = reloaded.token

    assert error_texts[Code.UNAVAILABLE] == error_texts[Code.INVALID_RESPONSE]
    assert error_texts[Code.RATE_LIMITED] != error_texts[Code.UNAVAILABLE]
    assert error_texts[Code.UNAVAILABLE] != none_text


async def test_failed_page_retry_targets_intended_offset_and_keeps_filters() -> None:
    combined = _combined_draft()
    page1 = SearchPage(
        tuple(_item(UUID(int=104 - i), distance_bucket_km=3) for i in range(5)),
        next_offset=5,
    )
    page2 = SearchPage((_item(UUID(int=200), distance_bucket_km=5),), next_offset=None)
    search_port = FakeSearchPort(page1, Code.UNAVAILABLE, page2)
    chat = SearchChat(search_port=search_port, detail_port=FakeDetailPort())

    seeded = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token="0123456789abcdef",
        draft=combined,
        city_label=CITY_LABEL,
        offset=0,
        has_more=False,
    )
    await seeded.save(chat.state)

    await chat.feed(callback=f"src:act:run:{seeded.token}")
    assert not chat.photos
    assert await chat.state.get_state() == _search_state("results").state
    t1 = str((await chat.state.get_data())["token"])
    assert search_port.calls[0] == (ACTOR, combined.with_exact_prices(), 0)

    # Next page fails at offset=5 -> preserves filters & intended offset=5.
    await chat.feed(callback=f"src:nav:next:{t1}")
    assert not chat.photos
    assert await chat.state.get_state() == _search_state("results_error").state
    t2 = str((await chat.state.get_data())["token"])
    assert "временно недоступен" in chat.messages[0].text
    assert SECRET_KEYWORD not in chat.all_texts()
    assert f"src:nav:retry:{t2}" in chat.buttons()
    assert search_port.calls[1] == (ACTOR, combined.with_exact_prices(), 5)
    failed_state = SearchSession.load(ACTOR, await chat.state.get_data())
    assert failed_state is not None
    assert failed_state.draft == combined
    assert failed_state.city_label == CITY_LABEL
    assert failed_state.offset == 5

    # Explicit retry re-runs at the failed intended offset=5 (not offset=0).
    await chat.feed(callback=f"src:nav:retry:{t2}")
    assert not chat.photos
    assert await chat.state.get_state() == _search_state("results").state
    assert search_port.calls[2] == (ACTOR, combined.with_exact_prices(), 5)
    assert "Найденные объявления" in chat.messages[0].text
    reloaded = SearchSession.load(ACTOR, await chat.state.get_data())
    assert reloaded is not None
    assert reloaded.draft == combined
    assert reloaded.city_label == CITY_LABEL
    assert reloaded.offset == 5
    assert reloaded.has_more is False


async def test_empty_page_cap_and_invalid_transitions_preserve_filters() -> None:
    filtered = SearchDraft(
        telegram_user_id=ACTOR.telegram_user_id,
        keyword=SECRET_KEYWORD,
        city_id=CITY_ID,
        latitude=RADIUS_LAT,
        longitude=RADIUS_LON,
        radius_km=10,
        sort=SearchSort.DISTANCE_ASC,
        limit=5,
    )
    cap_page = SearchPage(
        tuple(_item(UUID(int=504 - i), distance_bucket_km=3) for i in range(5)),
        next_offset=None,
        navigation_limit_reached=True,
    )
    search_port = FakeSearchPort(SearchPage(()), cap_page)
    chat = SearchChat(search_port=search_port, detail_port=FakeDetailPort())

    seeded = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token="0123456789abcdef",
        draft=filtered,
        city_label=CITY_LABEL,
        offset=0,
        has_more=False,
    )
    await seeded.save(chat.state)

    # Empty page keeps exact filters/city/center intact and omits Next/Back.
    await chat.feed(callback=f"src:act:run:{seeded.token}")
    assert not chat.photos
    empty_state = SearchSession.load(ACTOR, await chat.state.get_data())
    assert empty_state is not None
    assert empty_state.draft == filtered
    assert empty_state.city_label == CITY_LABEL
    assert empty_state.offset == 0
    assert empty_state.has_more is False
    t1 = empty_state.token
    assert "не найдено" in chat.messages[0].text.lower()
    assert f"src:nav:next:{t1}" not in chat.buttons()
    assert f"src:nav:back:{t1}" not in chat.buttons()

    # Unoffered pagination (next when has_more=False, back at offset=0) is rejected
    # as stale with unchanged token/filters and zero Marketplace calls.
    assert await chat.state.get_state() == _search_state("results").state
    await chat.feed(callback=f"src:nav:next:{t1}")
    assert len(chat.answers) == 1 and chat.answers[0].text
    assert "устарела" in chat.answers[0].text or "недоступна" in chat.answers[0].text
    assert not chat.messages
    assert (await chat.state.get_data())["token"] == t1
    await chat.feed(callback=f"src:nav:back:{t1}")
    assert len(chat.answers) == 1 and chat.answers[0].text
    assert "устарела" in chat.answers[0].text or "недоступна" in chat.answers[0].text
    assert not chat.messages
    assert len(search_port.calls) == 1
    after_invalid = SearchSession.load(ACTOR, await chat.state.get_data())
    assert after_invalid is not None
    assert after_invalid.draft == filtered
    assert after_invalid.city_label == CITY_LABEL
    assert after_invalid.offset == 0
    assert after_invalid.has_more is False
    assert after_invalid.token == t1

    # 1,000-result cap (valid 3 km buckets within 10 km radius) omits Next.
    near_cap = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token="abcdef0123456789",
        draft=filtered,
        city_label=CITY_LABEL,
        offset=995,
        has_more=False,
    )
    await near_cap.save(chat.state, _search_state("results"))
    await chat.feed(callback=f"src:nav:retry:{near_cap.token}")
    assert not chat.photos
    assert await chat.state.get_state() == _search_state("results").state
    cap_state = SearchSession.load(ACTOR, await chat.state.get_data())
    assert cap_state is not None
    assert cap_state.draft == filtered
    assert cap_state.city_label == CITY_LABEL
    assert cap_state.offset == 995
    assert cap_state.has_more is False
    t3 = cap_state.token
    assert "1000" in chat.messages[0].text
    assert f"src:nav:next:{t3}" not in chat.buttons()
    assert f"src:nav:back:{t3}" in chat.buttons()


@pytest.mark.parametrize(
    "code",
    [
        Code.UNREGISTERED,
        Code.LEGAL_RECORDS_REQUIRED,
        Code.FORBIDDEN,
        Code.ACTOR_MISMATCH,
    ],
)
@pytest.mark.parametrize("mode", ["submit", "next"])
async def test_mid_session_authorization_revocation_submit_and_next(
    code: Code, mode: str
) -> None:
    page1 = SearchPage(
        tuple(_item(UUID(int=604 - i), title=f"Лот #{i + 1}") for i in range(5)),
        next_offset=5,
    )
    search_port = (
        FakeSearchPort(code) if mode == "submit" else FakeSearchPort(page1, code)
    )
    chat = SearchChat(search_port=search_port, detail_port=FakeDetailPort())

    t0 = await chat.enter_search()
    if mode == "submit":
        control = f"src:act:run:{t0}"
        expected_offset = 0
        expected_calls = 1
    else:
        await chat.feed(callback=f"src:act:run:{t0}")
        assert "Лот #1" in chat.all_texts()
        t1 = str((await chat.state.get_data())["token"])
        control = f"src:nav:next:{t1}"
        assert control in chat.buttons()
        expected_offset = 5
        expected_calls = 2

    await chat.feed(callback=control)

    assert len(chat.answers) == 1 and chat.answers[0].text is None
    assert not chat.photos
    assert len(search_port.calls) == expected_calls
    assert search_port.calls[-1][2] == expected_offset
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}
    assert set(chat.buttons()) == {"src:exit"}
    _assert_auth_prompt(code, chat.messages[0].text)
    assert "Лот #" not in chat.all_texts()

    # Replaying expired session-bound control issues zero additional upstream calls.
    await chat.feed(callback=control)
    assert "истёк" in chat.messages[0].text
    assert len(search_port.calls) == expected_calls


@pytest.mark.parametrize(
    ("action", "code", "expected_offset"),
    [
        ("back", Code.LEGAL_RECORDS_REQUIRED, 0),
        ("retry", Code.FORBIDDEN, 5),
    ],
)
async def test_mid_session_authorization_revocation_back_and_retry(
    action: str, code: Code, expected_offset: int
) -> None:
    search_port = FakeSearchPort(code)
    chat = SearchChat(search_port=search_port, detail_port=FakeDetailPort())
    seeded = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token="0123456789abcdef",
        draft=SearchDraft(telegram_user_id=ACTOR.telegram_user_id, limit=5),
        offset=5,
        has_more=True,
    )
    await seeded.save(chat.state, _search_state("results"))
    control = f"src:nav:{action}:{seeded.token}"

    await chat.feed(callback=control)

    assert len(chat.answers) == 1 and chat.answers[0].text is None
    assert not chat.photos
    assert len(search_port.calls) == 1
    assert search_port.calls[0][2] == expected_offset
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}
    assert set(chat.buttons()) == {"src:exit"}
    _assert_auth_prompt(code, chat.messages[0].text)

    await chat.feed(callback=control)
    assert "истёк" in chat.messages[0].text
    assert len(search_port.calls) == 1


@pytest.mark.parametrize(
    "code",
    [
        Code.UNREGISTERED,
        Code.LEGAL_RECORDS_REQUIRED,
        Code.FORBIDDEN,
        Code.ACTOR_MISMATCH,
    ],
)
async def test_mid_session_detail_revocation_after_results_and_stateless_replay(
    code: Code,
) -> None:
    page1 = SearchPage((_item(LISTING_ID, title="Шуруповёрт Bosch"),))
    search_port = FakeSearchPort(page1)
    detail_port = FakeDetailPort(code, code)
    chat = SearchChat(search_port=search_port, detail_port=detail_port)

    t0 = await chat.enter_search()
    await chat.feed(callback=f"src:act:run:{t0}")
    assert "Шуруповёрт Bosch" in chat.all_texts()
    t1 = str((await chat.state.get_data())["token"])
    open_cb = f"src:open:{LISTING_ID.hex}"
    filters_cb = f"src:act:filters:{t1}"
    assert open_cb in chat.buttons()
    assert filters_cb in chat.buttons()

    # Authorization revoked before opening the returned listing.
    await chat.feed(callback=open_cb)
    assert len(chat.answers) == 1 and chat.answers[0].text is None
    assert not chat.photos
    assert len(detail_port.calls) == 1
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}
    assert set(chat.buttons()) == {"src:exit"}
    _assert_auth_prompt(code, chat.messages[0].text)
    assert "Шуруповёрт Bosch" not in chat.all_texts()

    # Replaying previously issued session-bound control expires with zero calls.
    await chat.feed(callback=filters_cb)
    assert "истёк" in chat.messages[0].text
    assert len(search_port.calls) == 1
    assert len(detail_port.calls) == 1

    # Replaying stateless src:open:<id> performs a fresh detail authorization read.
    await chat.feed(callback=open_cb)
    assert len(chat.answers) == 1 and chat.answers[0].text is None
    assert len(detail_port.calls) == 2
    assert await chat.state.get_state() is None
    assert set(chat.buttons()) == {"src:exit"}
    _assert_auth_prompt(code, chat.messages[0].text)


@pytest.mark.parametrize(
    ("revocation", "expected_code"),
    [
        ("legal", Code.LEGAL_RECORDS_REQUIRED),
        ("forbidden", Code.FORBIDDEN),
    ],
)
async def test_asgi_pagination_revocation_records_offsets_and_clears_fsm(
    revocation: str, expected_code: Code
) -> None:
    harness = SEARCH_MOD["_Harness"]()
    harness.double.rows = tuple(
        replace(
            SEARCH_MOD["ROW"],
            title=f"Камера #{i + 1}",
            availability=replace(
                SEARCH_MOD["STATE"],
                listing_id=SEARCH_MOD["ListingId"](UUID(int=900 + i)),
            ),
        )
        for i in range(6)
    )
    transport = RecordingASGITransport(harness.app)
    client_settings = MarketplaceClientSettings(
        "http://marketplace.test", SEARCH_MOD["GW_TOKEN"], 2.0
    )
    actor_id: int = SEARCH_MOD["ACTOR_ID"]

    async with HttpDiscoveryGatewayClient(
        client_settings, transport=transport
    ) as client:
        chat = SearchChat(
            search_port=client,
            detail_port=client,
            user_id=actor_id,
            username="search_actor",
        )
        t0 = await chat.enter_search()
        await chat.feed(callback=f"src:act:run:{t0}")
        assert not chat.photos
        assert "Камера #" in chat.all_texts()
        assert transport.offsets == [0]
        assert transport.statuses == [200]
        t1 = str((await chat.state.get_data())["token"])
        next_cb = f"src:nav:next:{t1}"
        assert next_cb in chat.buttons()

        if revocation == "legal":
            harness.double.user = replace(
                SEARCH_MOD["USER"],
                terms_acceptance=SEARCH_MOD["TermsOfServiceAcceptance"](
                    "terms-old", SEARCH_MOD["NOW"]
                ),
            )
        else:
            harness.double.allowed = False

        await chat.feed(callback=next_cb)
        assert len(chat.answers) == 1 and chat.answers[0].text is None
        assert not chat.photos
        assert transport.offsets == [0, 5]
        assert transport.statuses == [200, 403]
        assert await chat.state.get_state() is None
        assert await chat.state.get_data() == {}
        assert set(chat.buttons()) == {"src:exit"}
        _assert_auth_prompt(expected_code, chat.messages[0].text)
        assert "Камера #" not in chat.all_texts()

        # Expired replay produces zero additional HTTP requests.
        await chat.feed(callback=next_cb)
        assert "истёк" in chat.messages[0].text
        assert transport.offsets == [0, 5]
        assert transport.statuses == [200, 403]


async def test_corrupted_wrong_actor_detail_type_non_text_and_start_preemption() -> (
    None
):
    bad_subclass = _DetailSubclass(
        listing_id=LISTING_ID,
        title="Подменённый тип",
        description="Описание объявления здесь.",
        rental_terms="Условия аренды.",
        category=Category.OTHER,
        amount=Decimal("10.00"),
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        city_label="Киров",
        photo_positions=(),
        contact_mode=ContactMode.IN_BOT_ONLY,
        created_at=CREATED_AT,
        updated_at=UPDATED_AT,
    )
    wrong_id = replace(_detail(), listing_id=OTHER_LISTING_ID)
    search_port = FakeSearchPort()
    detail_port = FakeDetailPort(_detail(), bad_subclass, wrong_id)
    chat = SearchChat(search_port=search_port, detail_port=detail_port)

    # Corrupted data in SearchStates.active on src:open clears garbage & reads fresh.
    await chat.state.set_state(SearchStates.active)
    await chat.state.set_data({"token": "bad"})
    await chat.feed(callback=f"src:open:{LISTING_ID.hex}")
    assert await chat.state.get_state() is None
    assert f"<code>{LISTING_ID}</code>" in chat.messages[0].text

    # Wrong actor in SearchStates.active blocks detail read and clears state.
    await chat.state.set_state(SearchStates.active)
    await chat.state.set_data({"telegram_user_id": 999, "token": "0123456789abcdef"})
    await chat.feed(callback=f"src:open:{LISTING_ID.hex}")
    assert await chat.state.get_state() is None
    assert "подтвердить" in chat.messages[0].text.lower()
    assert set(chat.buttons()) == {"src:exit"}
    assert len(detail_port.calls) == 1

    # Wrong actor in SearchStates.active blocks session-bound search control.
    await chat.state.set_state(SearchStates.active)
    await chat.state.set_data({"telegram_user_id": 999, "token": "0123456789abcdef"})
    await chat.feed(callback="src:act:run:0123456789abcdef")
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}
    assert "подтвердить" in chat.messages[0].text.lower()
    assert set(chat.buttons()) == {"src:exit"}
    assert not search_port.calls

    # Subclass and mismatched listing_id from detail port are rejected.
    for _ in range(2):
        await chat.feed(callback=f"src:open:{LISTING_ID.hex}")
        assert "Не удалось загрузить объявление" in chat.messages[0].text
        assert "Подменённый тип" not in chat.messages[0].text

    # Missing data on session-bound control expires cleanly.
    await chat.state.set_state(SearchStates.active)
    await chat.state.set_data({})
    await chat.feed(callback="src:act:run:0123456789abcdef")
    assert await chat.state.get_state() is None
    assert "истёк" in chat.messages[0].text

    # Non-/start text, location and photo messages in SearchStates.active are ignored.
    token = await chat.enter_search()
    await chat.feed(text="случайный текст")
    assert not chat.messages
    assert await chat.state.get_state() == SearchStates.active.state
    await chat.feed(extra_message={"location": {"latitude": 55.7, "longitude": 37.6}})
    assert not chat.messages
    assert (await chat.state.get_data())["token"] == token
    await chat.feed(
        extra_message={
            "photo": [
                {
                    "file_id": "f1",
                    "file_unique_id": "u1",
                    "width": 100,
                    "height": 100,
                }
            ]
        }
    )
    assert not chat.messages
    assert await chat.state.get_state() == SearchStates.active.state
    assert (await chat.state.get_data())["token"] == token

    # /start preempts active search and clears FSM state cleanly.
    await chat.feed(text="/start")
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}
    assert "nav:search" in chat.buttons()


async def test_untrusted_senders_and_malformed_callbacks_are_safe() -> None:
    search_port = FakeSearchPort()
    detail_port = FakeDetailPort()
    for mutation in (
        {"is_bot": True},
        {"id": 0},
        {"id": 2**63},
        {"username": "bad\nname"},
        {},
    ):
        chat = SearchChat(search_port=search_port, detail_port=detail_port)
        if mutation:
            chat.sender.update(mutation)
        else:
            chat.chat_type = "group"
        await chat.feed(callback="nav:search")
        assert not chat.answers and not chat.messages
        await chat.feed(callback=f"src:open:{LISTING_ID.hex}")
        assert not chat.answers and not chat.messages

    # Missing callback message and InaccessibleMessage (date=0) are silently ignored.
    chat = SearchChat(search_port=search_port, detail_port=detail_port)
    await chat.feed(callback="nav:search", include_callback_message=False)
    assert not chat.answers and not chat.messages
    await chat.feed(
        callback=f"src:open:{LISTING_ID.hex}", include_callback_message=False
    )
    assert not chat.answers and not chat.messages
    await chat.feed(callback="nav:search", inaccessible_callback_message=True)
    assert not chat.answers and not chat.messages
    await chat.feed(
        callback=f"src:open:{LISTING_ID.hex}", inaccessible_callback_message=True
    )
    assert not chat.answers and not chat.messages
    assert not search_port.calls and not detail_port.calls

    await chat.feed(callback="src:malformed:payload")
    assert len(chat.answers) == 1
    assert chat.answers[0].text and "недоступна" in chat.answers[0].text
    assert not chat.messages


async def test_asgi_search_free_restricted_radius_and_rate_limits(
    caplog: pytest.LogCaptureFixture,
) -> None:
    harness = SEARCH_MOD["_Harness"]()
    assert harness.double.user.phone is None and harness.double.user.email is None

    candidate_cls = SEARCH_MOD["SearchCandidate"]
    state_cls = SEARCH_MOD["ListingAvailabilityState"]
    status_enum = SEARCH_MOD["ListingStatus"]
    listing_id_cls = SEARCH_MOD["ListingId"]
    location_cls = SEARCH_MOD["ListingLocation"]
    price_cls = SEARCH_MOD["RentalPrice"]
    currency_enum = SEARCH_MOD["Currency"]
    unit_enum = SEARCH_MOD["RentalPeriodUnit"]
    city = SEARCH_MOD["CITY"]

    free_no_coords = candidate_cls(
        state_cls(
            listing_id_cls(INTEROP_MOD["NO_COORDS_ID"]),
            status_enum.APPROVED,
            1,
            1,
            True,
        ),
        "Самокат без координат",
        "Отличный самокат в центре",
        price_cls(Decimal("0.00"), currency_enum.RUB, unit_enum.DAY),
        location_cls(city.city_id, None),
    )
    restricted = candidate_cls(
        state_cls(
            listing_id_cls(INTEROP_MOD["RESTRICTED_ID"]),
            status_enum.APPROVED,
            1,
            1,
            True,
            is_restricted=True,
        ),
        "Скрытый ограниченный лот",
        "Не должен появляться в выдаче",
        price_cls(Decimal("0.00"), currency_enum.RUB, unit_enum.DAY),
        location_cls(city.city_id, None),
    )
    harness.double.rows = (*harness.double.rows, free_no_coords, restricted)

    client, transport = INTEROP_MOD["search_client"](harness)
    actor_id: int = SEARCH_MOD["ACTOR_ID"]

    trace_filter = CorrelationIdFilter()
    caplog.handler.addFilter(trace_filter)
    caplog.set_level(logging.INFO, logger="telegram_gateway")
    try:
        async with client:
            chat = SearchChat(
                search_port=client,
                detail_port=client,
                user_id=actor_id,
                username="search_actor",
            )
            token = await chat.enter_search()
            await chat.feed(callback=f"src:act:run:{token}")
            assert not chat.photos
            rendered = chat.all_texts()
            assert "Самокат без координат" in rendered
            assert "Фотоаппарат Sony" in rendered
            assert "Бесплатно" in rendered and "0.00" in rendered
            assert "Скрытый ограниченный лот" not in rendered
            assert "Создано:" in rendered
            assert "Опубликовано" not in rendered
            assert "Расстояние" not in rendered
            assert str(city.city_id.value) not in rendered
            assert all(
                str(city.city_id.value) not in cb and city.city_id.value.hex not in cb
                for cb in chat.all_callbacks()
            )

            # Non-radius LISTING_SEARCH hits 30/60s fail-closed without retries
            # (1 already consumed -> 29 succeed via results refresh, 31st 429).
            assert await chat.state.get_state() == _search_state("results").state
            tok = str((await chat.state.get_data())["token"])
            for _ in range(29):
                await chat.feed(callback=f"src:nav:retry:{tok}")
                assert transport.statuses[-1] == 200
                tok = str((await chat.state.get_data())["token"])
            before_search_limit = len(transport.statuses)
            await chat.feed(callback=f"src:nav:retry:{tok}")
            assert len(transport.statuses) == before_search_limit + 1
            assert transport.statuses[-1] == 429
            assert "слишком часто" in chat.messages[0].text.lower()
            assert await chat.state.get_state() == _search_state("results_error").state

            # Same-window quota independence (no clock advance): radius quota 5/60s
            # remains available after plain LISTING_SEARCH exhaustion.
            radius_lat = Decimal(SEARCH_MOD["PRIVATE_CENTER_LAT"])
            radius_lon = Decimal(SEARCH_MOD["PRIVATE_CENTER_LON"])
            radius_draft = SearchDraft(
                telegram_user_id=actor_id,
                latitude=radius_lat,
                longitude=radius_lon,
                radius_km=5,
                sort=SearchSort.DISTANCE_ASC,
                limit=5,
            )
            radius_session = SearchSession(
                telegram_user_id=actor_id,
                token="1111222233334444",
                draft=radius_draft,
            )
            await radius_session.save(chat.state)

            rad_tok = radius_session.token
            for attempt in range(5):
                cb = (
                    f"src:act:run:{rad_tok}"
                    if attempt == 0
                    else f"src:nav:retry:{rad_tok}"
                )
                await chat.feed(callback=cb)
                assert transport.statuses[-1] == 200
                assert not chat.photos
                assert await chat.state.get_state() == _search_state("results").state
                body = chat.all_texts()
                assert "Фотоаппарат Sony" in body
                assert "Самокат без координат" not in body
                assert "до 1 км" in body
                assert str(radius_lat) not in body and str(radius_lon) not in body
                assert all(
                    str(radius_lat) not in cb and str(radius_lon) not in cb
                    for cb in chat.all_callbacks()
                )
                rad_tok = str((await chat.state.get_data())["token"])

            before_count = len(transport.statuses)
            await chat.feed(callback=f"src:nav:retry:{rad_tok}")
            assert len(transport.statuses) == before_count + 1
            assert transport.statuses[-1] == 429
            assert "слишком часто" in chat.messages[0].text.lower()
            assert await chat.state.get_state() == _search_state("results_error").state

            # Advance window once, trigger limiter outage -> verify BOTH radius 503
            # and ordinary non-radius search 503 without retries or cached items.
            harness.now += timedelta(seconds=60)
            harness.store.unavailable = True

            rad_outage_tok = str((await chat.state.get_data())["token"])
            before_rad_outage = len(transport.statuses)
            await chat.feed(callback=f"src:nav:retry:{rad_outage_tok}")
            assert len(transport.statuses) == before_rad_outage + 1
            assert transport.statuses[-1] == 503
            assert not chat.photos
            assert await chat.state.get_state() == _search_state("results_error").state
            assert "временно недоступен" in chat.messages[0].text
            rad_outage_text = chat.all_texts()
            assert "Фотоаппарат Sony" not in rad_outage_text
            assert "Самокат" not in rad_outage_text
            rad_after_tok = str((await chat.state.get_data())["token"])
            assert rad_after_tok != rad_outage_tok
            assert all(rad_outage_tok not in cb for cb in chat.all_callbacks())

            plain_session = SearchSession(
                telegram_user_id=actor_id,
                token="2222333344445555",
                draft=SearchDraft(telegram_user_id=actor_id),
            )
            await plain_session.save(chat.state)
            before_plain_outage = len(transport.statuses)
            await chat.feed(callback=f"src:act:run:{plain_session.token}")
            assert len(transport.statuses) == before_plain_outage + 1
            assert transport.statuses[-1] == 503
            assert not chat.photos
            assert "временно недоступен" in chat.messages[0].text
            plain_outage_text = chat.all_texts()
            assert "Фотоаппарат Sony" not in plain_outage_text
            assert "Самокат без координат" not in plain_outage_text
            plain_after_tok = str((await chat.state.get_data())["token"])
            assert plain_after_tok != plain_session.token
            assert all(plain_session.token not in cb for cb in chat.all_callbacks())

            # Operational logs carry correlation_id and leak zero secrets/tokens.
            records = [
                r for r in caplog.records if r.name.startswith("telegram_gateway.")
            ]
            assert any(vars(r).get("correlation_id", "-") != "-" for r in records)
            for forbidden in (
                SETTINGS.bot_token,
                SEARCH_MOD["GW_TOKEN"],
                str(radius_lat),
                str(radius_lon),
                rad_outage_tok,
                rad_after_tok,
                plain_session.token,
                plain_after_tok,
            ):
                assert forbidden not in caplog.text
    finally:
        caplog.handler.removeFilter(trace_filter)


async def test_asgi_detail_auth_revocation_visibility_and_30_per_60s_limit() -> None:
    harness = DETAIL_MOD["_Harness"]()
    assert harness.double.user.phone is None and harness.double.user.email is None
    client, transport = INTEROP_MOD["detail_client"](harness)
    actor_id: int = DETAIL_MOD["ACTOR_ID"]
    listing_id: UUID = DETAIL_MOD["LISTING_UUID"]

    snapshot_cls = DETAIL_MOD["DetailSnapshot"]
    mod_listing_cls = DETAIL_MOD["ModerationListing"]
    status_enum = DETAIL_MOD["ListingStatus"]
    sub_id_cls = DETAIL_MOD["SubmissionId"]
    draft_val = DETAIL_MOD["DRAFT"]
    listing_val = DETAIL_MOD["LISTING"]
    current_val = DETAIL_MOD["CURRENT"]
    city_val = DETAIL_MOD["CITY"]

    fake_search = FakeSearchPort(SearchPage((_item(listing_id),)))

    async with client:
        chat = SearchChat(
            search_port=fake_search,
            detail_port=client,
            user_id=actor_id,
            username="detail_actor",
        )
        # Complete a results page first and open the returned listing button.
        t0 = await chat.enter_search()
        await chat.feed(callback=f"src:act:run:{t0}")
        assert not chat.photos
        t1 = str((await chat.state.get_data())["token"])
        open_cb = f"src:open:{listing_id.hex}"
        assert open_cb in chat.buttons()

        await chat.feed(callback=open_cb)
        assert not chat.photos
        assert await chat.state.get_state() == _search_state("detail").state
        header = chat.messages[0].text
        assert f"<code>{listing_id}</code>" in header
        assert "Создано:" in header and "Обновлено:" in header
        assert "Расстояние" not in header and " км" not in header
        assert transport.statuses[-1] == 200
        t2 = str((await chat.state.get_data())["token"])
        assert t2 != t1
        assert f"src:nav:retry:{t2}" in chat.buttons()

        # Post-results legal revocation -> 403 LEGAL_RECORDS_REQUIRED clears FSM.
        harness.double.user = replace(
            DETAIL_MOD["USER"],
            terms_acceptance=DETAIL_MOD["TermsOfServiceAcceptance"](
                "terms-old", DETAIL_MOD["NOW"]
            ),
        )
        await chat.feed(callback=open_cb)
        assert not chat.photos
        assert transport.statuses[-1] == 403
        assert await chat.state.get_state() is None
        assert await chat.state.get_data() == {}
        assert set(chat.buttons()) == {"src:exit"}
        assert "конфиденциальности" in chat.messages[0].text
        assert escape(draft_val.title) not in chat.all_texts()

        # Session-bound replay expires with zero extra calls; stateless open re-reads.
        statuses_after_revoke = len(transport.statuses)
        await chat.feed(callback=f"src:nav:retry:{t2}")
        assert "истёк" in chat.messages[0].text
        assert len(transport.statuses) == statuses_after_revoke
        assert len(fake_search.calls) == 1

        await chat.feed(callback=open_cb)
        assert len(transport.statuses) == statuses_after_revoke + 1
        assert transport.statuses[-1] == 403
        assert "конфиденциальности" in chat.messages[0].text

        # Restore authorized user and exercise full 8-state Marketplace visibility.
        harness.double.user = DETAIL_MOD["USER"]
        harness.now += timedelta(seconds=60)
        unavailable_snapshots = (
            None,
            snapshot_cls(
                mod_listing_cls(replace(draft_val, location=None)), None, False
            ),
            snapshot_cls(
                mod_listing_cls(
                    draft_val,
                    status_enum.PENDING_MODERATION,
                    active_submission_id=sub_id_cls(UUID(int=5)),
                ),
                city_val,
                True,
            ),
            snapshot_cls(
                mod_listing_cls(draft_val, status_enum.REJECTED), city_val, True
            ),
            replace(current_val, listing=replace(listing_val, is_active=False)),
            replace(current_val, listing=replace(listing_val, is_restricted=True)),
            replace(
                current_val, listing=replace(listing_val, approved_content_version=1)
            ),
            replace(
                current_val, listing=replace(listing_val, approved_content_version=None)
            ),
        )
        for snap in unavailable_snapshots:
            harness.double.snapshot = snap
            await chat.feed(callback=open_cb)
            assert transport.statuses[-1] == 404
            assert not chat.photos
            assert chat.messages[0].text == "Объявление сейчас недоступно."
            assert set(chat.buttons()) == {"nav:search", "src:exit"}

        # Restore CURRENT & fresh 0/30 window -> verify 30/60s fail-closed quota.
        harness.double.snapshot = current_val
        harness.now += timedelta(seconds=60)
        for _ in range(30):
            await chat.feed(callback=open_cb)
            assert transport.statuses[-1] == 200
            assert not chat.photos

        before_limit = len(transport.statuses)
        await chat.feed(callback=open_cb)
        assert len(transport.statuses) == before_limit + 1
        assert transport.statuses[-1] == 429
        assert "слишком много" in chat.messages[0].text.lower()

        # Limiter outage -> 503 UNAVAILABLE with zero cached disclosure.
        harness.now += timedelta(seconds=60)
        harness.store.unavailable = True
        before_outage = len(transport.statuses)
        await chat.feed(callback=open_cb)
        assert len(transport.statuses) == before_outage + 1
        assert transport.statuses[-1] == 503
        assert not chat.photos
        assert "Не удалось загрузить объявление" in chat.messages[0].text
        outage_text = chat.all_texts()
        assert escape(draft_val.title) not in outage_text
        assert escape(draft_val.description) not in outage_text


async def test_mock_transport_detail_and_search_503_map_unavailable_without_leaks(
    caplog: pytest.LogCaptureFixture,
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        trace = request.headers["X-Correlation-Id"]
        return _stream_json_response(
            503,
            {
                "error": {
                    "code": "UNAVAILABLE",
                    "message": SECRET_DIAG,
                    "correlation_id": trace,
                }
            },
            trace=trace,
        )

    client_settings = MarketplaceClientSettings(
        "https://marketplace.test", SETTINGS.marketplace.service_token, 2.0
    )
    trace_filter = CorrelationIdFilter()
    caplog.handler.addFilter(trace_filter)
    caplog.set_level(logging.INFO, logger="telegram_gateway")
    try:
        async with HttpDiscoveryGatewayClient(
            client_settings, transport=httpx.MockTransport(respond)
        ) as client:
            observer = _ObservingDiscoveryPort(client)
            chat = SearchChat(search_port=observer, detail_port=observer)

            # (a) Detail 503 maps to Code.UNAVAILABLE without leaking diagnostics.
            await chat.feed(callback=f"src:open:{LISTING_ID.hex}")
            assert len(requests) == 1
            assert observer.error_codes == [Code.UNAVAILABLE]
            assert not chat.photos
            assert (
                chat.messages[0].text
                == "Не удалось загрузить объявление. Попробуйте позже."
            )
            detail_cbs = chat.all_callbacks()
            assert f"src:open:{LISTING_ID.hex}" in detail_cbs
            assert set(chat.buttons()) == {
                f"src:open:{LISTING_ID.hex}",
                "nav:search",
                "src:exit",
            }
            detail_text = chat.all_texts()
            for secret in (
                SECRET_DIAG,
                SETTINGS.marketplace.service_token,
                SETTINGS.bot_token,
            ):
                assert secret not in detail_text
                assert all(secret not in cb for cb in detail_cbs)
                assert secret not in caplog.text

            # (b) Search 503 maps to Code.UNAVAILABLE, rotates token, hides old token.
            combined = _combined_draft()
            old_tok = "abcdef0123456789"
            seeded = SearchSession(
                telegram_user_id=ACTOR.telegram_user_id,
                token=old_tok,
                draft=combined,
                city_label=CITY_LABEL,
                offset=0,
                has_more=False,
            )
            await seeded.save(chat.state)

            before_reqs = len(requests)
            await chat.feed(callback=f"src:act:run:{old_tok}")
            assert len(requests) == before_reqs + 1
            assert observer.error_codes == [Code.UNAVAILABLE, Code.UNAVAILABLE]
            assert not chat.photos
            assert await chat.state.get_state() == _search_state("results_error").state
            assert (
                chat.messages[0].text
                == "Поиск временно недоступен. Повторите попытку позже."
            )
            reloaded = SearchSession.load(ACTOR, await chat.state.get_data())
            assert reloaded is not None
            assert reloaded.draft == combined
            assert reloaded.city_label == CITY_LABEL
            assert reloaded.offset == 0
            new_tok = reloaded.token
            assert new_tok != old_tok

            search_text = chat.all_texts()
            search_cbs = chat.all_callbacks()
            assert set(chat.buttons()) == {
                f"src:nav:retry:{new_tok}",
                f"src:act:filters:{new_tok}",
                f"src:act:reset:{new_tok}",
                f"src:act:menu:{new_tok}",
            }
            assert all(old_tok not in cb for cb in search_cbs)
            for secret in (old_tok, new_tok):
                assert secret not in search_text
                assert secret not in caplog.text
            for secret in (
                SECRET_DIAG,
                SECRET_KEYWORD,
                SETTINGS.marketplace.service_token,
                SETTINGS.bot_token,
                str(RADIUS_LAT),
                str(RADIUS_LON),
                str(CITY_ID),
                CITY_ID.hex,
            ):
                assert secret not in search_text
                assert all(secret not in cb for cb in search_cbs)
                assert secret not in caplog.text

            records = [
                r for r in caplog.records if r.name.startswith("telegram_gateway.")
            ]
            assert any(vars(r).get("correlation_id", "-") != "-" for r in records)
    finally:
        caplog.handler.removeFilter(trace_filter)
