"""Focused Slice 1 & Slice 2 tests for SRC-11c2 search city filter."""

import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from html import escape
from pathlib import Path
from runpy import run_path
from typing import Protocol, cast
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

from telegram_gateway.bot.entry_handlers import create_entry_router
from telegram_gateway.bot.runtime_routers import create_dispatcher
from telegram_gateway.bot.search_city import CityCatalogPort
from telegram_gateway.bot.search_context import (
    PASSIVE_STATES,
    SEARCH_STATES,
    SearchSession,
    SearchStates,
)
from telegram_gateway.bot.search_filter_rendering import parse_filter_callback
from telegram_gateway.bot.search_handlers import create_search_router
from telegram_gateway.bot.settings import GatewayRuntimeSettings
from telegram_gateway.discovery.application.deep_link import PublicListingDetailPort
from telegram_gateway.discovery.application.search import (
    SearchInteraction,
    SearchPort,
    SearchState,
)
from telegram_gateway.discovery.domain.criteria import SearchDraft, SearchSort
from telegram_gateway.discovery.domain.detail import PublicListingDetail
from telegram_gateway.discovery.domain.results import (
    MAX_CITY_LABEL_LENGTH,
    SearchItem,
    SearchPage,
)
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
from telegram_gateway.listings.infrastructure.draft_client import (
    HttpListingDraftGatewayClient,
)

pytestmark = pytest.mark.anyio

SETTINGS = GatewayRuntimeSettings.from_env(
    {
        "TELEGRAM_BOT_TOKEN": "42:" + "fake_city_token_" * 2,
        "GATEWAY_MARKETPLACE_BASE_URL": "http://marketplace.test",
        "GATEWAY_MARKETPLACE_SERVICE_TOKEN": "fake-gateway-service-token-c2",
        "GATEWAY_REDIS_URL": "redis://gateway_fsm:disposable-pass@127.0.0.1/0",
        "GATEWAY_TERMS_VERSION": "terms-v1",
        "GATEWAY_PRIVACY_NOTICE_VERSION": "privacy-v1",
    }
)
ACTOR = Actor(42, "renter_user")
TOKEN = "0123456789abcdef"
_STALE = "Эта кнопка устарела или недоступна."
CITY_ID = UUID("00000000-0000-4000-8000-0000000000ab")
OTHER_CITY_ID = UUID("00000000-0000-4000-8000-0000000000cd")
UNOFFERED_CITY_ID = UUID("00000000-0000-4000-8000-0000000000ef")
CITY_LABEL = "Киров, Кировская область"
OTHER_CITY_LABEL = "Киров, Калужская область"
LISTING_ID = UUID("550e8400-e29b-41d4-a716-446655440000")
CREATED_AT = datetime(2026, 2, 1, 10, 0, tzinfo=UTC)
UPDATED_AT = datetime(2026, 2, 2, 12, 0, tzinfo=UTC)
USER_SUMMARY = GatewayUserSummary(UUID(int=1), "Анна", "renter_user")
CURRENT_ENTRY = GatewayEntryResponse(
    GatewayRegistrationState.REGISTERED_CURRENT, USER_SUMMARY
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


_OTHER_FIFTEEN_STATE_NAMES: tuple[str, ...] = (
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
    "choosing_sort",
    "choosing_page_size",
)


def _legacy_16_key_payload() -> dict[str, object]:
    """Return an exact SRC-11c1 16-key Redis payload without city transient keys."""
    return {
        "telegram_user_id": ACTOR.telegram_user_id,
        "token": TOKEN,
        "keyword": "дрель",
        "city_id": CITY_ID.hex,
        "city_label": CITY_LABEL,
        "latitude": None,
        "longitude": None,
        "radius_km": None,
        "currency": Currency.RUB.value,
        "period_unit": Unit.DAY.value,
        "min_price": "100.00",
        "max_price": "500.00",
        "sort": SearchSort.NEWEST.value,
        "limit": 5,
        "offset": 5,
        "has_more": True,
    }


def _valid_18_key_payload() -> dict[str, object]:
    return _legacy_16_key_payload() | {
        "city_candidates": [],
        "city_query": None,
    }


def _seeded_session() -> SearchSession:
    draft = SearchDraft(
        telegram_user_id=ACTOR.telegram_user_id,
        keyword="дрель",
        city_id=CITY_ID,
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        min_price=Decimal("100.00"),
        max_price=Decimal("500.00"),
        sort=SearchSort.NEWEST,
        limit=5,
    )
    return SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token=TOKEN,
        draft=draft,
        city_label=CITY_LABEL,
        offset=10,
        has_more=True,
    )


def _state_or_fail(name: str) -> State:
    value = getattr(SearchStates, name, None)
    assert isinstance(value, State), f"Expected SearchStates.{name} to exist"
    return value


# --- Slice 1 Group 1: City callback grammar & 58/64-byte limits ---


@pytest.mark.parametrize(
    ("raw", "expected", "expected_bytes"),
    [
        (f"src:flt:city:{TOKEN}", ["flt", "city", TOKEN], 29),
        (f"src:clr:city:{TOKEN}", ["clr", "city", TOKEN], 29),
        (f"src:city:all:{TOKEN}", ["city", "all", TOKEN], 29),
        (f"src:city:retry:{TOKEN}", ["city", "retry", TOKEN], 31),
        (f"src:city:query:{TOKEN}", ["city", "query", TOKEN], 31),
        (f"src:csel:{CITY_ID.hex}:{TOKEN}", ["csel", CITY_ID.hex, TOKEN], 58),
    ],
)
def test_parse_city_callbacks_valid_and_within_64_bytes(
    raw: str, expected: list[str], expected_bytes: int
) -> None:
    encoded = raw.encode("utf-8")
    assert len(encoded) == expected_bytes
    assert len(encoded) <= 64
    assert parse_filter_callback(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        f"src:csel:{CITY_ID.hex.upper()}:{TOKEN}",
        f"src:csel:{CITY_ID}:{TOKEN}",
        f"src:csel:{CITY_ID.hex[:-1]}:{TOKEN}",
        f"src:csel:{CITY_ID.hex}0:{TOKEN}",
        f"src:csel:{CITY_ID.hex}:{TOKEN.upper()}",
        f"src:csel:{CITY_ID.hex}:{TOKEN[:-1]}",
        f"src:csel:{CITY_ID.hex}:{TOKEN}0",
        f"src:csel:{CITY_ID.hex}",
        f"src:csel:{CITY_ID.hex}:{TOKEN}:extra",
        f"src:csel:{CITY_ID.hex}:{TOKEN}1234567",
        f"src:city:pick:{TOKEN}",
        f"src:city:all:{TOKEN.upper()}",
        f"src:city:all:{TOKEN}\n",
        f"src:city:retry:{TOKEN}:extra",
        f"src:city:query:{TOKEN[:-1]}",
        f"src:flt:city:{TOKEN.upper()}",
        f"src:clr:city:{TOKEN}:1",
        "src:city:all:" + "ё" * 16,
        "src:csel:\ud800",
    ],
)
def test_parse_city_callbacks_rejects_malformed_and_oversized(raw: str) -> None:
    assert parse_filter_callback(raw) is None


# --- Slice 1 Group 2: 16-state / 12-passive search inventory ---


def test_city_states_registered_in_seventeen_total_and_thirteen_passive() -> None:
    awaiting = _state_or_fail("awaiting_city_query")
    choosing = _state_or_fail("choosing_city")
    error = _state_or_fail("city_error")

    assert len(SEARCH_STATES) == 17
    assert len(PASSIVE_STATES) == 13
    assert {awaiting.state, choosing.state, error.state} <= SEARCH_STATES
    assert awaiting not in PASSIVE_STATES
    assert choosing in PASSIVE_STATES
    assert error in PASSIVE_STATES


# --- Slice 1 Group 3: Strict city transient JSON, expiration & cleanup ---


def test_pre_change_16_key_payload_expires_fail_closed() -> None:
    legacy = _legacy_16_key_payload()
    assert len(legacy) == 16
    assert SearchSession.load(ACTOR, legacy) is None


def test_session_storage_roundtrips_city_transient_fields_and_hides_repr() -> None:
    fresh = SearchSession.fresh(ACTOR)
    fresh_storage = fresh.to_storage()
    assert len(fresh_storage) == 18
    assert fresh_storage["city_candidates"] == []
    assert fresh_storage["city_query"] is None

    seeded = _seeded_session()
    with_candidates = getattr(seeded, "with_city_candidates", None)
    with_error = getattr(seeded, "with_city_error", None)
    assert callable(with_candidates), "Expected SearchSession.with_city_candidates"
    assert callable(with_error), "Expected SearchSession.with_city_error"

    candidates = (
        (CITY_ID, CITY_LABEL),
        (OTHER_CITY_ID, OTHER_CITY_LABEL),
    )
    for query in ("Киров", None):
        choosing = cast(SearchSession, with_candidates(candidates, query))
        assert choosing.token != seeded.token
        assert re.fullmatch(r"[0-9a-f]{16}", choosing.token)
        assert choosing.draft == seeded.draft
        assert choosing.city_label == CITY_LABEL
        assert choosing.offset == seeded.offset
        assert choosing.has_more == seeded.has_more
        stored = choosing.to_storage()
        assert stored["city_candidates"] == [
            [CITY_ID.hex, CITY_LABEL],
            [OTHER_CITY_ID.hex, OTHER_CITY_LABEL],
        ]
        assert stored["city_query"] == query
        decoded = cast(dict[str, object], json.loads(json.dumps(stored)))
        loaded = SearchSession.load(ACTOR, decoded)
        assert loaded == choosing
        text_repr = repr(choosing)
        for secret in (CITY_LABEL, OTHER_CITY_LABEL, OTHER_CITY_ID.hex, "Киров"):
            assert secret not in text_repr

    for query in ("Киров %_\\", None):
        errored = cast(SearchSession, with_error(query))
        assert errored.token != seeded.token
        assert errored.draft == seeded.draft
        assert errored.city_label == CITY_LABEL
        assert errored.offset == seeded.offset
        assert errored.has_more == seeded.has_more
        stored = errored.to_storage()
        assert stored["city_candidates"] == []
        assert stored["city_query"] == query
        decoded = cast(dict[str, object], json.loads(json.dumps(stored)))
        assert SearchSession.load(ACTOR, decoded) == errored


def test_session_city_commit_and_transitions_clear_transient_state() -> None:
    seeded = _seeded_session()
    with_candidates = getattr(seeded, "with_city_candidates", None)
    assert callable(with_candidates), "Expected SearchSession.with_city_candidates"
    choosing = cast(
        SearchSession,
        with_candidates(
            ((CITY_ID, CITY_LABEL), (OTHER_CITY_ID, OTHER_CITY_LABEL)),
            "Киров",
        ),
    )

    with_city = getattr(choosing, "with_city", None)
    assert callable(with_city), "Expected SearchSession.with_city"

    # Changing city resets offset/has_more, updates label, keeps other criteria.
    changed = cast(SearchSession, with_city(OTHER_CITY_ID, OTHER_CITY_LABEL))
    assert changed.token != choosing.token
    assert changed.draft == replace(seeded.draft, city_id=OTHER_CITY_ID)
    assert changed.city_label == OTHER_CITY_LABEL
    assert changed.offset == 0
    assert changed.has_more is False
    assert changed.to_storage()["city_candidates"] == []
    assert changed.to_storage()["city_query"] is None

    # Selecting the same committed city preserves pagination and refreshes label.
    refreshed_label = "Киров, Кировская обл."
    same = cast(SearchSession, with_city(CITY_ID, refreshed_label))
    assert same.token != choosing.token
    assert same.draft == seeded.draft
    assert same.city_label == refreshed_label
    assert same.offset == seeded.offset
    assert same.has_more == seeded.has_more
    assert same.to_storage()["city_candidates"] == []
    assert same.to_storage()["city_query"] is None

    # Standard transitions must wipe transient city_candidates and city_query.
    for transitioned in (
        choosing.rotate(),
        choosing.with_view_state(SearchState(seeded.draft, 15, False)),
        choosing.with_draft(replace(seeded.draft, keyword="новая дрель")),
    ):
        assert transitioned.token != choosing.token
        assert transitioned.to_storage()["city_candidates"] == []
        assert transitioned.to_storage()["city_query"] is None


def test_session_load_accepts_boundary_50_candidates_and_100_char_query() -> None:
    max_label = "К" * MAX_CITY_LABEL_LENGTH
    fifty = [
        [UUID(int=0x10000000000040008000000000000000 + i).hex, max_label]
        for i in range(50)
    ]
    max_query = "А" * 97 + "%_\\"
    assert len(max_query) == 100
    payload = _valid_18_key_payload() | {
        "city_candidates": fifty,
        "city_query": max_query,
    }
    loaded = SearchSession.load(ACTOR, payload)
    assert loaded is not None
    assert loaded.to_storage()["city_candidates"] == fifty
    assert loaded.to_storage()["city_query"] == max_query


@pytest.mark.parametrize(
    "mutation",
    [
        {"city_candidates": None},
        {"city_candidates": "bad"},
        {"city_candidates": {}},
        {"city_candidates": 123},
        {"city_candidates": ["not-a-pair"]},
        {"city_candidates": [[CITY_ID.hex]]},
        {"city_candidates": [[CITY_ID.hex, CITY_LABEL, "extra"]]},
        {"city_candidates": [[str(CITY_ID), CITY_LABEL]]},
        {"city_candidates": [[CITY_ID.hex.upper(), CITY_LABEL]]},
        {"city_candidates": [["not-a-uuid", CITY_LABEL]]},
        {"city_candidates": [[123, CITY_LABEL]]},
        {
            "city_candidates": [
                [CITY_ID.hex, CITY_LABEL],
                [CITY_ID.hex, OTHER_CITY_LABEL],
            ]
        },
        {"city_candidates": [[CITY_ID.hex, ""]]},
        {"city_candidates": [[CITY_ID.hex, " Киров "]]},
        {"city_candidates": [[CITY_ID.hex, "Киров\nОбласть"]]},
        {"city_candidates": [[CITY_ID.hex, "Киров\tОбласть"]]},
        {"city_candidates": [[CITY_ID.hex, "Киров\u2028Область"]]},
        {"city_candidates": [[CITY_ID.hex, "\ud800Киров"]]},
        {"city_candidates": [[CITY_ID.hex, "А" * (MAX_CITY_LABEL_LENGTH + 1)]]},
        {"city_candidates": [[CITY_ID.hex, 42]]},
        {
            "city_candidates": [
                [UUID(int=0x20000000000040008000000000000000 + i).hex, f"Город {i}"]
                for i in range(51)
            ]
        },
        {"city_query": ""},
        {"city_query": "   "},
        {"city_query": " Киров "},
        {"city_query": "Киров\n"},
        {"city_query": "Киров\t"},
        {"city_query": "Киров\u2028"},
        {"city_query": "\ud800"},
        {"city_query": "А" * 101},
        {"city_query": 123},
        {"city_query": True},
    ],
)
def test_session_load_rejects_invalid_city_transient_payloads(
    mutation: dict[str, object],
) -> None:
    assert SearchSession.load(ACTOR, _valid_18_key_payload() | mutation) is None


# --- Slice 1 Group 4: City-scoped screen/payload consistency ---


def _check_consistent(session: SearchSession, state_name: str | None) -> bool:
    checker = getattr(session, "is_consistent_with", None)
    assert callable(checker), "Expected SearchSession.is_consistent_with"
    result = checker(state_name)
    assert type(result) is bool
    return result


def test_is_consistent_with_enforces_city_transient_screen_invariants() -> None:
    choosing_state = _state_or_fail("choosing_city").state
    error_state = _state_or_fail("city_error").state
    other_states = [_state_or_fail(name).state for name in _OTHER_FIFTEEN_STATE_NAMES]

    clean = _seeded_session()
    with_candidates = getattr(clean, "with_city_candidates", None)
    with_error = getattr(clean, "with_city_error", None)
    assert callable(with_candidates), "Expected SearchSession.with_city_candidates"
    assert callable(with_error), "Expected SearchSession.with_city_error"

    cand = ((CITY_ID, CITY_LABEL),)
    with_cand_query = cast(SearchSession, with_candidates(cand, "Киров"))
    with_cand_all = cast(SearchSession, with_candidates(cand, None))
    with_err_query = cast(SearchSession, with_error("Киров"))
    with_err_all = cast(SearchSession, with_error(None))

    # choosing_city requires non-empty city_candidates; city_query may be str or None.
    assert _check_consistent(with_cand_query, choosing_state) is True
    assert _check_consistent(with_cand_all, choosing_state) is True
    assert _check_consistent(with_err_query, choosing_state) is False
    assert _check_consistent(with_err_all, choosing_state) is False
    assert _check_consistent(clean, choosing_state) is False

    # city_error requires empty city_candidates; city_query may be str or None.
    assert _check_consistent(with_err_query, error_state) is True
    assert _check_consistent(with_err_all, error_state) is True
    assert _check_consistent(clean, error_state) is True
    assert _check_consistent(with_cand_query, error_state) is False
    assert _check_consistent(with_cand_all, error_state) is False

    # All other 14 search states require empty city_candidates and city_query is None.
    for state_name in other_states:
        assert _check_consistent(clean, state_name) is True
        assert _check_consistent(with_cand_query, state_name) is False
        assert _check_consistent(with_cand_all, state_name) is False
        assert _check_consistent(with_err_query, state_name) is False


def test_is_consistent_with_preserves_unitless_price_menu_contract() -> None:
    unitless_draft = SearchDraft(telegram_user_id=ACTOR.telegram_user_id)
    unitless = SearchSession(ACTOR.telegram_user_id, TOKEN, unitless_draft)
    assert _check_consistent(unitless, SearchStates.price_menu.state) is True


# --- Slice 2 Harness & Doubles ---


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
            raise GatewayContractError(outcome, correlation_id="trace-c2")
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
    def __init__(self, *outcomes: object) -> None:
        self.outcomes = list(outcomes)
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
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Code):
            raise GatewayContractError(outcome, correlation_id=correlation_id)
        return cast(tuple[GatewayCityOption, ...], outcome)


class _CityChat:
    """Isolated search dispatcher harness with optional city_catalog and sentinel."""

    def __init__(
        self,
        *,
        city_catalog: CityCatalogPort | None = None,
        pass_catalog_kwarg: bool = False,
        search_port: SearchPort | None = None,
        detail_port: PublicListingDetailPort | None = None,
        identity_port: _FakeIdentityPort | None = None,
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
        if city_catalog is not None or pass_catalog_kwarg:
            router = create_search_router(
                SearchInteraction(self.search_port),
                self.detail_port,
                self.entry,
                city_catalog=city_catalog,
            )
        else:
            router = create_search_router(
                SearchInteraction(self.search_port),
                self.detail_port,
                self.entry,
            )
        self.dispatcher.include_routers(
            router,
            create_entry_router(self.entry, SETTINGS),
            sentinel,
        )
        self.state = self.dispatcher.fsm.get_context(
            bot=self.bot,
            chat_id=ACTOR.telegram_user_id,
            user_id=ACTOR.telegram_user_id,
        )
        self.sender: dict[str, object] = {
            "id": ACTOR.telegram_user_id,
            "first_name": "Анна",
            "username": ACTOR.telegram_username,
            "is_bot": False,
        }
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
            "chat": {"type": "private", "id": ACTOR.telegram_user_id},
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

    async def seed(self, session: SearchSession, state: State) -> None:
        await self.state.set_data(session.to_storage())
        await self.state.set_state(state)


# --- Slice 2 Group 1: Hub wiring across all return locations ---


@pytest.mark.parametrize("wired", [True, False])
async def test_hub_city_button_consistent_across_all_existing_return_paths(
    wired: bool,
) -> None:
    catalog = _FakeCityCatalog() if wired else None
    chat = _CityChat(city_catalog=catalog, pass_catalog_kwarg=wired)

    def _assert_hub_button() -> str:
        btns = chat.buttons()
        city_cbs = [cb for cb in btns if cb.startswith("src:flt:city:")]
        if wired:
            assert len(city_cbs) == 1
            assert btns[city_cbs[0]] == "Город"
        else:
            assert city_cbs == []
        kw_cb = next(cb for cb in btns if cb.startswith("src:flt:kw:"))
        return kw_cb.rsplit(":", 1)[-1]

    # 1. Initial entry (_enter in search_handlers.py).
    await chat.feed(callback="nav:search")
    t = _assert_hub_button()

    # 2. Keyword save (_show_hub in search_filters.py).
    await chat.feed(callback=f"src:flt:kw:{t}")
    await chat.feed(text="дрель")
    t = _assert_hub_button()

    # 3. Keyword clear (_show_hub in search_filters.py).
    await chat.feed(callback=f"src:flt:kw:{t}")
    t_kw = str((await chat.state.get_data())["token"])
    await chat.feed(callback=f"src:clr:kw:{t_kw}")
    t = _assert_hub_button()

    # 4. Full-price clear (_show_hub in search_filters.py).
    await chat.seed(_seeded_session(), SearchStates.price_menu)
    await chat.feed(callback=f"src:clr:price:{TOKEN}")
    t = _assert_hub_button()

    # 5. Missing-unit price input recovery (_show_hub in search_filters.py).
    unitless = SearchSession(
        ACTOR.telegram_user_id,
        TOKEN,
        SearchDraft(telegram_user_id=ACTOR.telegram_user_id),
    )
    await chat.seed(unitless, SearchStates.awaiting_min_price)
    await chat.feed(text="100")
    _assert_hub_button()

    # 6. Return to filters & reset (_dispatch_session in search_handlers.py).
    await chat.seed(_seeded_session(), SearchStates.results)
    await chat.feed(callback=f"src:act:filters:{TOKEN}")
    t = _assert_hub_button()
    await chat.feed(callback=f"src:act:reset:{t}")
    _assert_hub_button()


# --- Slice 2 Group 2: Explicit city permissions before generic price branches ---


async def test_unwired_city_callbacks_never_fall_through_to_price_branches() -> None:
    chat = _CityChat(city_catalog=None)
    seeded = _seeded_session()

    # src:flt:city on active hub must NOT fall through into price currency/menu.
    await chat.seed(seeded, SearchStates.active)
    await chat.feed(callback=f"src:flt:city:{TOKEN}")
    assert len(chat.answers) == 1 and chat.answers[0].text == _STALE
    assert not chat.messages
    assert await chat.state.get_state() == SearchStates.active.state
    assert await chat.state.get_data() == seeded.to_storage()

    # src:clr:city on price_menu must NOT fall through into clearing max_price.
    await chat.seed(seeded, SearchStates.price_menu)
    await chat.feed(callback=f"src:clr:city:{TOKEN}")
    assert len(chat.answers) == 1 and chat.answers[0].text == _STALE
    assert not chat.messages
    assert await chat.state.get_state() == SearchStates.price_menu.state
    reloaded = SearchSession.load(ACTOR, await chat.state.get_data())
    assert reloaded == seeded
    assert reloaded is not None and reloaded.draft.max_price == Decimal("500.00")


async def test_wired_city_entry_rotates_token_and_preserves_committed_draft() -> None:
    catalog = _FakeCityCatalog()
    search_port = _FakeSearchPort()
    detail_port = _FakeDetailPort()
    chat = _CityChat(
        city_catalog=catalog, search_port=search_port, detail_port=detail_port
    )
    seeded = _seeded_session()
    await chat.seed(seeded, SearchStates.active)

    await chat.feed(callback=f"src:flt:city:{TOKEN}")

    assert len(chat.answers) == 1 and chat.answers[0].text is None
    assert await chat.state.get_state() == SearchStates.awaiting_city_query.state
    loaded = SearchSession.load(ACTOR, await chat.state.get_data())
    assert loaded is not None
    assert loaded.token != TOKEN
    assert loaded.draft == seeded.draft
    assert loaded.city_label == CITY_LABEL
    assert loaded.offset == seeded.offset
    assert loaded.has_more == seeded.has_more
    assert loaded.city_candidates == ()
    assert loaded.city_query is None
    btns = chat.buttons()
    assert f"src:city:all:{loaded.token}" in btns
    assert f"src:clr:city:{loaded.token}" in btns
    assert f"src:act:filters:{loaded.token}" in btns
    assert f"src:act:cancel:{loaded.token}" in btns
    assert not catalog.calls
    assert not search_port.calls
    assert not detail_port.calls
    assert not chat.identity.calls


@pytest.mark.parametrize(
    ("state", "has_city", "callback"),
    [
        # From active: city sub-actions forbidden
        (SearchStates.active, True, f"src:city:all:{TOKEN}"),
        (SearchStates.active, True, f"src:city:retry:{TOKEN}"),
        (SearchStates.active, True, f"src:city:query:{TOKEN}"),
        (SearchStates.active, True, f"src:csel:{CITY_ID.hex}:{TOKEN}"),
        (SearchStates.active, True, f"src:clr:city:{TOKEN}"),
        # From awaiting_city_query: unoffered city/hub/price actions forbidden
        (SearchStates.awaiting_city_query, True, f"src:city:retry:{TOKEN}"),
        (SearchStates.awaiting_city_query, True, f"src:city:query:{TOKEN}"),
        (SearchStates.awaiting_city_query, True, f"src:csel:{CITY_ID.hex}:{TOKEN}"),
        (SearchStates.awaiting_city_query, False, f"src:clr:city:{TOKEN}"),
        (SearchStates.awaiting_city_query, True, f"src:act:run:{TOKEN}"),
        (SearchStates.awaiting_city_query, True, f"src:act:reset:{TOKEN}"),
        (SearchStates.awaiting_city_query, True, f"src:act:menu:{TOKEN}"),
        (SearchStates.awaiting_city_query, True, f"src:nav:retry:{TOKEN}"),
        (SearchStates.awaiting_city_query, True, f"src:flt:kw:{TOKEN}"),
        (SearchStates.awaiting_city_query, True, f"src:flt:price:{TOKEN}"),
        (SearchStates.awaiting_city_query, True, f"src:flt:city:{TOKEN}"),
        (SearchStates.awaiting_city_query, True, f"src:pcur:RUB:{TOKEN}"),
        # From choosing_city: unoffered UUID, wrong verbs, hub/price actions forbidden
        (SearchStates.choosing_city, True, f"src:city:all:{TOKEN}"),
        (SearchStates.choosing_city, True, f"src:city:retry:{TOKEN}"),
        (SearchStates.choosing_city, True, f"src:csel:{UNOFFERED_CITY_ID.hex}:{TOKEN}"),
        (SearchStates.choosing_city, False, f"src:clr:city:{TOKEN}"),
        (SearchStates.choosing_city, True, f"src:act:run:{TOKEN}"),
        (SearchStates.choosing_city, True, f"src:act:reset:{TOKEN}"),
        (SearchStates.choosing_city, True, f"src:act:menu:{TOKEN}"),
        (SearchStates.choosing_city, True, f"src:nav:retry:{TOKEN}"),
        (SearchStates.choosing_city, True, f"src:flt:city:{TOKEN}"),
        (SearchStates.choosing_city, True, f"src:flt:price:{TOKEN}"),
        # From city_error: csel, city:all, clr without city, hub/price forbidden
        (SearchStates.city_error, True, f"src:city:all:{TOKEN}"),
        (SearchStates.city_error, True, f"src:csel:{CITY_ID.hex}:{TOKEN}"),
        (SearchStates.city_error, False, f"src:clr:city:{TOKEN}"),
        (SearchStates.city_error, True, f"src:act:run:{TOKEN}"),
        (SearchStates.city_error, True, f"src:act:reset:{TOKEN}"),
        (SearchStates.city_error, True, f"src:act:menu:{TOKEN}"),
        (SearchStates.city_error, True, f"src:nav:retry:{TOKEN}"),
        (SearchStates.city_error, True, f"src:flt:city:{TOKEN}"),
        # From price_menu / results / results_error / detail: city actions forbidden
        (SearchStates.price_menu, True, f"src:clr:city:{TOKEN}"),
        (SearchStates.price_menu, True, f"src:flt:city:{TOKEN}"),
        (SearchStates.price_menu, True, f"src:csel:{CITY_ID.hex}:{TOKEN}"),
        (SearchStates.results, True, f"src:flt:city:{TOKEN}"),
        (SearchStates.results_error, True, f"src:city:retry:{TOKEN}"),
        (SearchStates.detail, True, f"src:clr:city:{TOKEN}"),
    ],
)
async def test_current_token_forged_and_unoffered_city_callbacks_zero_reads(
    state: State, has_city: bool, callback: str
) -> None:
    catalog = _FakeCityCatalog()
    search_port = _FakeSearchPort(SearchPage((_item(),)))
    detail_port = _FakeDetailPort(_detail())
    chat = _CityChat(
        city_catalog=catalog,
        search_port=search_port,
        detail_port=detail_port,
    )
    base = _seeded_session()
    if not has_city:
        base = replace(
            base,
            draft=replace(base.draft, city_id=None),
            city_label=None,
        )
    if state is SearchStates.choosing_city:
        seeded = replace(
            base.with_city_candidates(((CITY_ID, CITY_LABEL),), "Киров"),
            token=TOKEN,
        )
    elif state is SearchStates.city_error:
        seeded = replace(base.with_city_error("Киров"), token=TOKEN)
    else:
        seeded = base
    await chat.seed(seeded, state)

    await chat.feed(callback=callback)

    assert len(chat.answers) == 1 and chat.answers[0].text == _STALE
    assert not chat.messages
    assert await chat.state.get_state() == state.state
    assert await chat.state.get_data() == seeded.to_storage()
    assert not catalog.calls
    assert not search_port.calls
    assert not detail_port.calls
    assert not chat.identity.calls


# --- Slice 2 Group 3: Persisted city states under city_catalog=None ---


async def test_unwired_persisted_awaiting_city_query_does_not_leak_and_recovers() -> (
    None
):
    chat = _CityChat(city_catalog=None)
    seeded = _seeded_session()

    # Text input in persisted awaiting_city_query returns cleanly to unwired hub.
    await chat.seed(seeded, SearchStates.awaiting_city_query)
    await chat.feed(text="Москва")
    assert not chat.sentinel_hits
    assert await chat.state.get_state() == SearchStates.active.state
    recovered = SearchSession.load(ACTOR, await chat.state.get_data())
    assert recovered is not None
    assert recovered.token != TOKEN
    assert recovered.draft == seeded.draft
    assert recovered.city_label == CITY_LABEL
    assert recovered.offset == seeded.offset
    assert "Фильтр по городу сейчас недоступен." in chat.all_texts()
    assert all(not cb.startswith("src:flt:city:") for cb in chat.buttons())

    # Non-text input in persisted awaiting_city_query also never leaks.
    await chat.seed(seeded, SearchStates.awaiting_city_query)
    await chat.feed(extra_message={"location": {"latitude": 55.7, "longitude": 37.6}})
    assert not chat.sentinel_hits
    assert await chat.state.get_state() == SearchStates.active.state

    # City callbacks fail closed; act:filters and act:cancel recover cleanly.
    await chat.seed(seeded, SearchStates.awaiting_city_query)
    for cb in (f"src:city:all:{TOKEN}", f"src:clr:city:{TOKEN}"):
        await chat.feed(callback=cb)
        assert len(chat.answers) == 1 and chat.answers[0].text == _STALE
        assert await chat.state.get_state() == SearchStates.awaiting_city_query.state

    await chat.feed(callback=f"src:act:filters:{TOKEN}")
    assert await chat.state.get_state() == SearchStates.active.state
    assert all(not cb.startswith("src:flt:city:") for cb in chat.buttons())

    await chat.seed(seeded, SearchStates.awaiting_city_query)
    await chat.feed(callback=f"src:act:cancel:{TOKEN}")
    assert await chat.state.get_state() is None


@pytest.mark.parametrize(
    ("state", "blocked_callbacks"),
    [
        (
            SearchStates.choosing_city,
            (
                f"src:csel:{CITY_ID.hex}:{TOKEN}",
                f"src:city:query:{TOKEN}",
                f"src:clr:city:{TOKEN}",
            ),
        ),
        (
            SearchStates.city_error,
            (
                f"src:city:retry:{TOKEN}",
                f"src:city:query:{TOKEN}",
                f"src:clr:city:{TOKEN}",
            ),
        ),
    ],
)
async def test_unwired_persisted_passive_city_states_isolate_and_escape(
    state: State, blocked_callbacks: tuple[str, ...]
) -> None:
    chat = _CityChat(city_catalog=None)
    base = _seeded_session()
    seeded = (
        replace(
            base.with_city_candidates(((CITY_ID, CITY_LABEL),), "Киров"),
            token=TOKEN,
        )
        if state is SearchStates.choosing_city
        else replace(base.with_city_error("Киров"), token=TOKEN)
    )
    await chat.seed(seeded, state)

    # Free text consumed passively without leaking.
    await chat.feed(text="Киров")
    assert not chat.sentinel_hits
    assert not chat.messages
    assert await chat.state.get_state() == state.state

    # City callbacks rejected with _STALE.
    for cb in blocked_callbacks:
        await chat.feed(callback=cb)
        assert len(chat.answers) == 1 and chat.answers[0].text == _STALE
        assert await chat.state.get_state() == state.state

    # act:filters recovers to unwired hub and clears transient city fields.
    await chat.feed(callback=f"src:act:filters:{TOKEN}")
    assert await chat.state.get_state() == SearchStates.active.state
    recovered = SearchSession.load(ACTOR, await chat.state.get_data())
    assert recovered is not None
    assert recovered.city_candidates == ()
    assert recovered.city_query is None
    assert recovered.draft == base.draft
    assert all(not cb.startswith("src:flt:city:") for cb in chat.buttons())

    # act:cancel clears FSM state.
    await chat.seed(seeded, state)
    await chat.feed(callback=f"src:act:cancel:{TOKEN}")
    assert await chat.state.get_state() is None


# --- Slice 2 Group 4: City-inconsistent Redis recovery vs. stateless detail ---


@pytest.mark.parametrize(
    ("state", "session_kind"),
    [
        (SearchStates.choosing_city, "empty"),
        (SearchStates.city_error, "with_candidates"),
        (SearchStates.active, "with_candidates"),
        (SearchStates.active, "with_query"),
        (SearchStates.awaiting_city_query, "with_candidates"),
        (SearchStates.awaiting_city_query, "with_query"),
    ],
)
async def test_city_inconsistent_session_expires_on_session_bound_control(
    state: State, session_kind: str
) -> None:
    catalog = _FakeCityCatalog()
    search_port = _FakeSearchPort()
    chat = _CityChat(city_catalog=catalog, search_port=search_port)
    base = _seeded_session()
    if session_kind == "empty":
        bad = base
    elif session_kind == "with_candidates":
        bad = replace(
            base.with_city_candidates(((CITY_ID, CITY_LABEL),), "Киров"),
            token=TOKEN,
        )
    else:
        bad = replace(base.with_city_error("Киров"), token=TOKEN)
    await chat.seed(bad, state)

    await chat.feed(callback=f"src:act:filters:{TOKEN}")

    assert len(chat.answers) == 1 and chat.answers[0].text is None
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}
    assert "истёк" in chat.messages[0].text
    assert not catalog.calls
    assert not search_port.calls


async def test_stateless_open_recovers_city_inconsistent_state_and_blocks_wrong_actor() -> (
    None
):
    detail_port = _FakeDetailPort(_detail(), _detail())
    chat = _CityChat(city_catalog=_FakeCityCatalog(), detail_port=detail_port)

    # Inconsistent choosing_city clears state and fetches statelessly.
    await chat.seed(_seeded_session(), SearchStates.choosing_city)
    await chat.feed(callback=f"src:open:{LISTING_ID.hex}")
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}
    assert f"<code>{LISTING_ID}</code>" in chat.messages[0].text
    assert set(chat.buttons()) == {"nav:search", "src:exit"}
    assert len(detail_port.calls) == 1

    # Valid choosing_city rotates token, clears transient city data, saves detail.
    valid = replace(
        _seeded_session().with_city_candidates(((CITY_ID, CITY_LABEL),), "Киров"),
        token=TOKEN,
    )
    await chat.seed(valid, SearchStates.choosing_city)
    await chat.feed(callback=f"src:open:{LISTING_ID.hex}")
    assert await chat.state.get_state() == SearchStates.detail.state
    loaded = SearchSession.load(ACTOR, await chat.state.get_data())
    assert loaded is not None
    assert loaded.token != TOKEN
    assert loaded.city_candidates == ()
    assert loaded.city_query is None
    assert len(detail_port.calls) == 2

    # Wrong actor in choosing_city blocks detail read and clears state.
    await chat.state.set_state(SearchStates.choosing_city)
    await chat.state.set_data({"telegram_user_id": 999, "token": TOKEN})
    await chat.feed(callback=f"src:open:{LISTING_ID.hex}")
    assert await chat.state.get_state() is None
    assert "подтвердить" in chat.messages[0].text.lower()
    assert set(chat.buttons()) == {"src:exit"}
    assert len(detail_port.calls) == 2


# --- Slice 3 Helpers ---


class _CityOptionSubclass(GatewayCityOption):
    pass


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _city_option(
    city_id: UUID = CITY_ID,
    label: str = CITY_LABEL,
    *,
    country_code: str = "RU",
    name_ru: str = "Киров",
    region_name: str = "Кировская область",
) -> GatewayCityOption:
    return GatewayCityOption(
        city_id=city_id,
        country_code=country_code,
        name_ru=name_ru,
        region_name=region_name,
        label=label,
    )


def _uuid_at(index: int) -> UUID:
    return UUID(int=0x30000000000040008000000000000000 + index)


# --- Slice 3 Group 1: Exact query validation & country_code=None ---


@pytest.mark.parametrize(
    ("raw_text", "expected_query"),
    [
        ("  Киров  ", "Киров"),
        ("  Ёшкар-Ола %_\\  ", "Ёшкар-Ола %_\\"),
        ("Я", "Я"),
        ("  " + "А" * 97 + "%_\\" + "  ", "А" * 97 + "%_\\"),
    ],
)
async def test_city_query_preserves_verbatim_trimmed_and_country_code_none(
    raw_text: str, expected_query: str
) -> None:
    catalog = _FakeCityCatalog((_city_option(CITY_ID, CITY_LABEL),))
    chat = _CityChat(city_catalog=catalog)
    seeded = _seeded_session()
    await chat.seed(seeded, SearchStates.awaiting_city_query)

    await chat.feed(text=raw_text)

    assert not chat.sentinel_hits
    assert len(catalog.calls) == 1
    call_actor, country_code, query, cid = catalog.calls[0]
    assert call_actor == ACTOR
    assert country_code is None
    assert query == expected_query
    assert isinstance(cid, str) and cid

    assert await chat.state.get_state() == SearchStates.choosing_city.state
    loaded = SearchSession.load(ACTOR, await chat.state.get_data())
    assert loaded is not None
    assert loaded.token != TOKEN
    assert loaded.draft == seeded.draft
    assert loaded.city_label == CITY_LABEL
    assert loaded.offset == seeded.offset
    assert loaded.has_more == seeded.has_more
    assert loaded.city_candidates == ((CITY_ID, CITY_LABEL),)
    assert loaded.city_query == expected_query


@pytest.mark.parametrize(
    ("text_input", "extra_message"),
    [
        ("", None),
        ("   ", None),
        ("\nКиров", None),
        ("Киров\n", None),
        ("Киров\r", None),
        ("\tКиров", None),
        ("Киров\u2028Область", None),
        ("Киров\u2029Область", None),
        ("\ud800Киров", None),
        ("А" * 101, None),
        ("секретный\nгород999", None),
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
async def test_invalid_or_nontext_city_query_rotates_token_and_zero_catalog_calls(
    text_input: str | None, extra_message: dict[str, object] | None
) -> None:
    catalog = _FakeCityCatalog()
    chat = _CityChat(city_catalog=catalog)
    seeded = _seeded_session()
    await chat.seed(seeded, SearchStates.awaiting_city_query)

    await chat.feed(text=text_input, extra_message=extra_message)

    assert not chat.sentinel_hits
    assert not catalog.calls
    assert await chat.state.get_state() == SearchStates.awaiting_city_query.state
    loaded = SearchSession.load(ACTOR, await chat.state.get_data())
    assert loaded is not None
    assert loaded.token != TOKEN
    assert loaded.draft == seeded.draft
    assert loaded.city_label == CITY_LABEL
    assert loaded.offset == seeded.offset
    assert loaded.has_more == seeded.has_more
    assert loaded.city_candidates == ()
    assert loaded.city_query is None
    assert f"src:city:all:{loaded.token}" in chat.buttons()
    if text_input and "город999" in text_input:
        assert "город999" not in chat.all_texts()
        assert "секретный" not in chat.all_texts()

    # Old token is stale after invalid-input re-prompt rotation.
    await chat.feed(callback=f"src:city:all:{TOKEN}")
    assert len(chat.answers) == 1 and chat.answers[0].text == _STALE
    assert not catalog.calls


# --- Slice 3 Group 2: Browse-all & new-query callback transitions ---


async def test_browse_all_and_new_query_use_country_code_none_and_callback_actor() -> (
    None
):
    foreign_id = _uuid_at(99)
    catalog = _FakeCityCatalog(
        (
            _city_option(CITY_ID, CITY_LABEL),
            _city_option(
                foreign_id,
                "Минск",
                country_code="BY",
                name_ru="Минск",
                region_name="Минск",
            ),
        )
    )
    chat = _CityChat(city_catalog=catalog)
    seeded = _seeded_session()
    await chat.seed(seeded, SearchStates.awaiting_city_query)

    await chat.feed(callback=f"src:city:all:{TOKEN}")

    assert len(chat.answers) == 1 and chat.answers[0].text is None
    assert len(catalog.calls) == 1
    call_actor, country_code, query, cid = catalog.calls[0]
    assert call_actor == ACTOR
    assert country_code is None
    assert query is None
    assert isinstance(cid, str) and cid

    assert await chat.state.get_state() == SearchStates.choosing_city.state
    choosing = SearchSession.load(ACTOR, await chat.state.get_data())
    assert choosing is not None
    assert choosing.token != TOKEN
    assert choosing.city_query is None
    assert choosing.city_candidates == ((CITY_ID, CITY_LABEL), (foreign_id, "Минск"))
    assert choosing.draft == seeded.draft

    # Return to query prompt via src:city:query -> wipes candidates, rotates token.
    await chat.feed(callback=f"src:city:query:{choosing.token}")
    assert len(chat.answers) == 1 and chat.answers[0].text is None
    assert await chat.state.get_state() == SearchStates.awaiting_city_query.state
    reprompted = SearchSession.load(ACTOR, await chat.state.get_data())
    assert reprompted is not None
    assert reprompted.token != choosing.token
    assert reprompted.city_candidates == ()
    assert reprompted.city_query is None
    assert reprompted.draft == seeded.draft
    assert len(catalog.calls) == 1


# --- Slice 3 Group 3: Full-container & item validation before 50-item slice ---


@pytest.mark.parametrize(
    "bad_kind",
    [
        "none",
        "str",
        "bytes",
        "dict",
        "generator",
        "wrong_item_type",
        "subclass_item",
        "duplicate_first_two",
        "empty_label",
        "unstripped_label",
        "multiline_label",
        "oversized_label",
        "duplicate_at_index_50",
        "bad_label_at_index_50",
        "wrong_type_at_index_50",
    ],
)
async def test_catalog_validates_full_container_and_items_before_slicing(
    bad_kind: str,
) -> None:
    fifty_valid = tuple(_city_option(_uuid_at(i), f"Город {i + 1}") for i in range(50))
    payloads: dict[str, object] = {
        "none": None,
        "str": "Москва",
        "bytes": b"cities",
        "dict": {"cities": []},
        "generator": (_city_option() for _ in range(1)),
        "wrong_item_type": ("not-an-option",),
        "subclass_item": (
            _CityOptionSubclass(
                CITY_ID, "RU", "Киров", "Кировская область", CITY_LABEL
            ),
        ),
        "duplicate_first_two": (
            _city_option(CITY_ID, CITY_LABEL),
            _city_option(CITY_ID, OTHER_CITY_LABEL),
        ),
        "empty_label": (_city_option(CITY_ID, ""),),
        "unstripped_label": (_city_option(CITY_ID, " Киров "),),
        "multiline_label": (_city_option(CITY_ID, "Киров\nОбласть"),),
        "oversized_label": (_city_option(CITY_ID, "А" * (MAX_CITY_LABEL_LENGTH + 1)),),
        "duplicate_at_index_50": (
            *fifty_valid,
            _city_option(_uuid_at(0), "Дубликат 51"),
        ),
        "bad_label_at_index_50": (
            *fifty_valid,
            _city_option(_uuid_at(50), "Плохой\nГород"),
        ),
        "wrong_type_at_index_50": (*fifty_valid, "bad51"),
    }
    catalog = _FakeCityCatalog(payloads[bad_kind])
    chat = _CityChat(city_catalog=catalog)
    seeded = _seeded_session()
    await chat.seed(seeded, SearchStates.awaiting_city_query)

    await chat.feed(text="Киров")

    assert await chat.state.get_state() == SearchStates.city_error.state
    loaded = SearchSession.load(ACTOR, await chat.state.get_data())
    assert loaded is not None
    assert loaded.token != TOKEN
    assert loaded.draft == seeded.draft
    assert loaded.city_label == CITY_LABEL
    assert loaded.offset == seeded.offset
    assert loaded.has_more == seeded.has_more
    assert loaded.city_candidates == ()
    assert loaded.city_query == "Киров"
    assert f"src:city:retry:{loaded.token}" in chat.buttons()


# --- Slice 3 Group 4: Numbered visible identity, UTF-16 packing & 50-item cap ---


async def test_numbered_candidate_buttons_disambiguate_shared_prefixes_and_html() -> (
    None
):
    shared_prefix = 'Киров, <Регион>&"😀 ' + "Длинноеназваниеобласти" * 3
    label_one = f"{shared_prefix} 1"
    label_two = f"{shared_prefix} 2"
    assert _utf16_len(label_one) > 64
    assert len(label_one) <= MAX_CITY_LABEL_LENGTH

    catalog = _FakeCityCatalog(
        (
            _city_option(CITY_ID, label_one),
            _city_option(OTHER_CITY_ID, label_two),
        )
    )
    chat = _CityChat(city_catalog=catalog)
    await chat.seed(_seeded_session(), SearchStates.awaiting_city_query)

    await chat.feed(text="Киров")

    assert await chat.state.get_state() == SearchStates.choosing_city.state
    loaded = SearchSession.load(ACTOR, await chat.state.get_data())
    assert loaded is not None
    body = chat.all_texts()
    assert f"1. {escape(label_one, quote=True)}" in body
    assert f"2. {escape(label_two, quote=True)}" in body
    assert "<Регион>" not in body

    btns = chat.buttons()
    btn1 = btns[f"src:csel:{CITY_ID.hex}:{loaded.token}"]
    btn2 = btns[f"src:csel:{OTHER_CITY_ID.hex}:{loaded.token}"]
    assert btn1.startswith("1. ") and btn1.endswith("…")
    assert btn2.startswith("2. ") and btn2.endswith("…")
    assert _utf16_len(btn1) <= 64 and _utf16_len(btn2) <= 64
    # Inline button labels are plain Telegram text, never HTML-escaped entities.
    assert "&lt;" not in btn1 and "&amp;" not in btn1
    assert "<Регион>&" in btn1


async def test_55_max_length_unicode_cities_pack_losslessly_cap_50_and_block_51st() -> (
    None
):
    options = tuple(
        _city_option(
            _uuid_at(i),
            f"Г{i + 1:02d} " + ('<&"😀К' * 44)[: MAX_CITY_LABEL_LENGTH - 4],
        )
        for i in range(55)
    )
    for opt in options:
        assert len(opt.label) == MAX_CITY_LABEL_LENGTH

    catalog = _FakeCityCatalog(options)
    chat = _CityChat(city_catalog=catalog)
    await chat.seed(_seeded_session(), SearchStates.awaiting_city_query)

    await chat.feed(callback=f"src:city:all:{TOKEN}")

    assert await chat.state.get_state() == SearchStates.choosing_city.state
    loaded = SearchSession.load(ACTOR, await chat.state.get_data())
    assert loaded is not None
    assert len(loaded.city_candidates) == 50
    assert [cid for cid, _ in loaded.city_candidates] == [
        _uuid_at(i) for i in range(50)
    ]

    sent = chat.messages
    assert len(sent) >= 2
    for msg in sent[:-1]:
        assert msg.reply_markup is None
    for msg in sent:
        assert _utf16_len(msg.text) <= 4096
        msg.text.encode("utf-8")

    combined = chat.all_texts()
    assert "Показаны первые 50 городов" in combined
    assert f"1. {escape(options[0].label, quote=True)}" in combined
    assert f"50. {escape(options[49].label, quote=True)}" in combined
    assert f"51. {escape(options[50].label, quote=True)}" not in combined
    assert '<&"' not in combined

    btns = chat.buttons()
    assert len(btns) == 54  # 50 candidates + query + clr:city + filters + cancel
    for i in range(50):
        cb = f"src:csel:{_uuid_at(i).hex}:{loaded.token}"
        assert cb in btns
        assert btns[cb].startswith(f"{i + 1}. ")
        assert _utf16_len(btns[cb]) <= 64
    assert f"src:csel:{_uuid_at(50).hex}:{loaded.token}" not in btns

    # Forging the valid 51st UUID beyond the offered 50-item slice fails closed.
    await chat.feed(callback=f"src:csel:{_uuid_at(50).hex}:{loaded.token}")
    assert len(chat.answers) == 1 and chat.answers[0].text == _STALE
    assert not chat.messages
    assert await chat.state.get_state() == SearchStates.choosing_city.state
    assert len(catalog.calls) == 1


# --- Slice 3 Group 5: Empty vs. transient/service/auth errors & exact retry ---


@pytest.mark.parametrize("query_text", ["СекретныйГород999", None])
async def test_empty_catalog_distinct_from_error_preserves_draft_and_hides_query(
    query_text: str | None,
) -> None:
    catalog = _FakeCityCatalog(())
    chat = _CityChat(city_catalog=catalog)
    seeded = _seeded_session()
    await chat.seed(seeded, SearchStates.awaiting_city_query)

    if query_text is None:
        await chat.feed(callback=f"src:city:all:{TOKEN}")
    else:
        await chat.feed(text=query_text)

    assert await chat.state.get_state() == SearchStates.awaiting_city_query.state
    loaded = SearchSession.load(ACTOR, await chat.state.get_data())
    assert loaded is not None
    assert loaded.token != TOKEN
    assert loaded.draft == seeded.draft
    assert loaded.city_label == CITY_LABEL
    assert loaded.offset == seeded.offset
    assert loaded.has_more == seeded.has_more
    assert loaded.city_candidates == ()
    assert loaded.city_query is None
    body = chat.all_texts()
    assert "СекретныйГород999" not in body
    assert "не найдены" in body.lower() or "пуст" in body.lower()
    btns = chat.buttons()
    assert f"src:city:all:{loaded.token}" in btns
    assert f"src:clr:city:{loaded.token}" in btns
    assert f"src:act:filters:{loaded.token}" in btns
    assert f"src:act:cancel:{loaded.token}" in btns
    assert all(not cb.startswith("src:city:retry:") for cb in btns)


@pytest.mark.parametrize(
    ("code", "query_text"),
    [
        (Code.UNAVAILABLE, "Киров %_\\"),
        (Code.RATE_LIMITED, "Киров"),
        (Code.VALIDATION_ERROR, "Киров"),
        (Code.INVALID_RESPONSE, None),
        (Code.UNAUTHORIZED_SERVICE, "Киров %_\\"),
    ],
)
async def test_non_auth_and_service_errors_preserve_draft_and_retry_exact_query(
    code: Code, query_text: str | None
) -> None:
    catalog = _FakeCityCatalog(code, (_city_option(CITY_ID, CITY_LABEL),))
    chat = _CityChat(city_catalog=catalog)
    seeded = _seeded_session()
    await chat.seed(seeded, SearchStates.awaiting_city_query)

    if query_text is None:
        await chat.feed(callback=f"src:city:all:{TOKEN}")
    else:
        await chat.feed(text=query_text)

    assert await chat.state.get_state() == SearchStates.city_error.state
    errored = SearchSession.load(ACTOR, await chat.state.get_data())
    assert errored is not None
    assert errored.token != TOKEN
    assert errored.draft == seeded.draft
    assert errored.city_label == CITY_LABEL
    assert errored.offset == seeded.offset
    assert errored.has_more == seeded.has_more
    assert errored.city_candidates == ()
    assert errored.city_query == query_text
    err_text = chat.all_texts()
    if code is Code.RATE_LIMITED:
        assert "слишком много запросов" in err_text.lower()
    else:
        assert "не удалось загрузить список городов" in err_text.lower()
        assert "/start" not in err_text
    btns = chat.buttons()
    assert f"src:city:retry:{errored.token}" in btns
    assert f"src:city:query:{errored.token}" in btns
    assert f"src:clr:city:{errored.token}" in btns
    assert f"src:act:filters:{errored.token}" in btns
    assert f"src:act:cancel:{errored.token}" in btns

    # Retry executes the exact original query with country_code=None & fresh cid.
    await chat.feed(callback=f"src:city:retry:{errored.token}")
    assert len(catalog.calls) == 2
    assert catalog.calls[1][0] == ACTOR
    assert catalog.calls[1][1] is None
    assert catalog.calls[1][2] == query_text
    assert catalog.calls[1][3] is not None
    assert catalog.calls[1][3] != catalog.calls[0][3]
    assert await chat.state.get_state() == SearchStates.choosing_city.state

    # Verify src:city:query from city_error clears city_query and returns to prompt.
    await chat.seed(errored, SearchStates.city_error)
    await chat.feed(callback=f"src:city:query:{errored.token}")
    assert await chat.state.get_state() == SearchStates.awaiting_city_query.state
    reprompted = SearchSession.load(ACTOR, await chat.state.get_data())
    assert reprompted is not None
    assert reprompted.token != errored.token
    assert reprompted.city_query is None
    assert reprompted.city_candidates == ()


@pytest.mark.parametrize(
    "code",
    [
        Code.UNREGISTERED,
        Code.LEGAL_RECORDS_REQUIRED,
        Code.FORBIDDEN,
        Code.ACTOR_MISMATCH,
    ],
)
@pytest.mark.parametrize("trigger", ["query", "all", "retry"])
async def test_auth_errors_on_catalog_lookup_clear_fsm_and_offer_exit_only(
    code: Code, trigger: str
) -> None:
    catalog = _FakeCityCatalog(code)
    chat = _CityChat(city_catalog=catalog)
    seeded = _seeded_session()
    if trigger == "retry":
        err_session = replace(seeded.with_city_error("Киров"), token=TOKEN)
        await chat.seed(err_session, SearchStates.city_error)
        await chat.feed(callback=f"src:city:retry:{TOKEN}")
    elif trigger == "all":
        await chat.seed(seeded, SearchStates.awaiting_city_query)
        await chat.feed(callback=f"src:city:all:{TOKEN}")
    else:
        await chat.seed(seeded, SearchStates.awaiting_city_query)
        await chat.feed(text="Киров")

    assert len(catalog.calls) == 1
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}
    assert set(chat.buttons()) == {"src:exit"}
    msg = chat.messages[0].text
    assert "просмотра объявления" not in msg.lower()
    if code is Code.UNREGISTERED:
        assert "/start" in msg and "регистрац" in msg.lower()
    elif code is Code.LEGAL_RECORDS_REQUIRED:
        assert "/start" in msg and "конфиденциальности" in msg.lower()
    elif code is Code.FORBIDDEN:
        assert "/start" in msg
    else:
        assert "подтвердить" in msg.lower()


# --- Slice 4: Fresh authenticated csel selection revalidation ---


@pytest.mark.parametrize("originating_query", ["Киров", None])
async def test_csel_fresh_revalidation_commits_active_city_and_updates_changed_label(
    originating_query: str | None,
) -> None:
    updated_label = "Киров, Калужская обл. (актуальный)"
    catalog = _FakeCityCatalog(
        (
            _city_option(CITY_ID, CITY_LABEL),
            _city_option(OTHER_CITY_ID, updated_label),
        )
    )
    chat = _CityChat(city_catalog=catalog)
    base = _seeded_session()
    choosing = replace(
        base.with_city_candidates(
            ((CITY_ID, CITY_LABEL), (OTHER_CITY_ID, OTHER_CITY_LABEL)),
            originating_query,
        ),
        token=TOKEN,
    )
    await chat.seed(choosing, SearchStates.choosing_city)

    await chat.feed(callback=f"src:csel:{OTHER_CITY_ID.hex}:{TOKEN}")

    assert len(chat.answers) == 1 and chat.answers[0].text is None
    assert len(catalog.calls) == 1
    call_actor, country_code, query, cid = catalog.calls[0]
    assert call_actor == ACTOR
    assert country_code is None
    assert query == originating_query
    assert isinstance(cid, str) and cid

    assert await chat.state.get_state() == SearchStates.active.state
    committed = SearchSession.load(ACTOR, await chat.state.get_data())
    assert committed is not None
    assert committed.token != TOKEN
    assert committed.draft == replace(base.draft, city_id=OTHER_CITY_ID)
    assert committed.draft.latitude is None
    assert committed.draft.longitude is None
    assert committed.draft.radius_km is None
    assert committed.city_label == updated_label
    assert committed.offset == 0
    assert committed.has_more is False
    assert committed.city_candidates == ()
    assert committed.city_query is None
    hub_text = chat.all_texts()
    assert escape(updated_label, quote=True) in hub_text
    assert OTHER_CITY_ID.hex not in hub_text
    assert f"src:flt:city:{committed.token}" in chat.buttons()


async def test_csel_same_city_reselection_preserves_pagination_and_refreshes_label() -> (
    None
):
    refreshed_label = "Киров, Кировская обл."
    catalog = _FakeCityCatalog((_city_option(CITY_ID, refreshed_label),))
    chat = _CityChat(city_catalog=catalog)
    base = _seeded_session()
    choosing = replace(
        base.with_city_candidates(((CITY_ID, CITY_LABEL),), "Киров"),
        token=TOKEN,
    )
    await chat.seed(choosing, SearchStates.choosing_city)

    await chat.feed(callback=f"src:csel:{CITY_ID.hex}:{TOKEN}")

    assert len(catalog.calls) == 1
    assert await chat.state.get_state() == SearchStates.active.state
    committed = SearchSession.load(ACTOR, await chat.state.get_data())
    assert committed is not None
    assert committed.token != TOKEN
    assert committed.draft == base.draft
    assert committed.city_label == refreshed_label
    assert committed.offset == base.offset
    assert committed.has_more == base.has_more
    assert committed.city_candidates == ()
    assert committed.city_query is None
    assert f"src:flt:city:{committed.token}" in chat.buttons()


@pytest.mark.parametrize("originating_query", ["Киров", None])
@pytest.mark.parametrize("refreshed_non_empty", [True, False])
async def test_csel_missing_retired_or_merged_city_fails_closed_without_substitution(
    originating_query: str | None, refreshed_non_empty: bool
) -> None:
    merge_target_id = _uuid_at(77)
    merge_target_label = "Киров (объединённый), Калужская область"
    fresh_response = (
        (_city_option(merge_target_id, merge_target_label),)
        if refreshed_non_empty
        else ()
    )
    catalog = _FakeCityCatalog(fresh_response)
    chat = _CityChat(city_catalog=catalog)
    base = _seeded_session()
    choosing = replace(
        base.with_city_candidates(
            ((OTHER_CITY_ID, OTHER_CITY_LABEL),), originating_query
        ),
        token=TOKEN,
    )
    await chat.seed(choosing, SearchStates.choosing_city)

    await chat.feed(callback=f"src:csel:{OTHER_CITY_ID.hex}:{TOKEN}")

    assert len(catalog.calls) == 1
    assert catalog.calls[0][:3] == (ACTOR, None, originating_query)
    loaded = SearchSession.load(ACTOR, await chat.state.get_data())
    assert loaded is not None
    assert loaded.token != TOKEN
    # Never commits retired ID and never substitutes merge target!
    assert loaded.draft == base.draft
    assert loaded.draft.city_id == CITY_ID
    assert loaded.city_label == CITY_LABEL
    assert loaded.offset == base.offset
    assert loaded.has_more == base.has_more
    body = chat.all_texts()
    assert "больше недоступен" in body.lower()

    if refreshed_non_empty:
        assert await chat.state.get_state() == SearchStates.choosing_city.state
        assert loaded.city_candidates == ((merge_target_id, merge_target_label),)
        assert loaded.city_query == originating_query
        assert f"src:csel:{merge_target_id.hex}:{loaded.token}" in chat.buttons()
        assert f"src:csel:{OTHER_CITY_ID.hex}:{loaded.token}" not in chat.buttons()
    else:
        assert await chat.state.get_state() == SearchStates.awaiting_city_query.state
        assert loaded.city_candidates == ()
        assert loaded.city_query is None
        btns = chat.buttons()
        assert f"src:city:all:{loaded.token}" in btns
        assert all(not cb.startswith("src:city:retry:") for cb in btns)


@pytest.mark.parametrize(
    "failure",
    [
        Code.UNAVAILABLE,
        Code.RATE_LIMITED,
        Code.UNAUTHORIZED_SERVICE,
        "malformed",
    ],
)
async def test_csel_transient_or_service_error_preserves_draft_and_retries_exact_query(
    failure: Code | str,
) -> None:
    bad_payload: object = ("not-an-option",) if failure == "malformed" else failure
    catalog = _FakeCityCatalog(
        bad_payload, (_city_option(OTHER_CITY_ID, OTHER_CITY_LABEL),)
    )
    chat = _CityChat(city_catalog=catalog)
    base = _seeded_session()
    choosing = replace(
        base.with_city_candidates(((OTHER_CITY_ID, OTHER_CITY_LABEL),), "Киров %_\\"),
        token=TOKEN,
    )
    await chat.seed(choosing, SearchStates.choosing_city)

    await chat.feed(callback=f"src:csel:{OTHER_CITY_ID.hex}:{TOKEN}")

    assert await chat.state.get_state() == SearchStates.city_error.state
    errored = SearchSession.load(ACTOR, await chat.state.get_data())
    assert errored is not None
    assert errored.token != TOKEN
    assert errored.draft == base.draft
    assert errored.city_label == CITY_LABEL
    assert errored.offset == base.offset
    assert errored.has_more == base.has_more
    assert errored.city_candidates == ()
    assert errored.city_query == "Киров %_\\"
    assert f"src:city:retry:{errored.token}" in chat.buttons()

    # Retry re-fetches fresh active candidates with exact query & country_code=None.
    await chat.feed(callback=f"src:city:retry:{errored.token}")
    assert len(catalog.calls) == 2
    assert catalog.calls[1][:3] == (ACTOR, None, "Киров %_\\")
    assert catalog.calls[1][3] != catalog.calls[0][3]
    assert await chat.state.get_state() == SearchStates.choosing_city.state
    refreshed = SearchSession.load(ACTOR, await chat.state.get_data())
    assert refreshed is not None
    assert refreshed.draft == base.draft
    assert refreshed.city_candidates == ((OTHER_CITY_ID, OTHER_CITY_LABEL),)


@pytest.mark.parametrize(
    "code",
    [
        Code.UNREGISTERED,
        Code.LEGAL_RECORDS_REQUIRED,
        Code.FORBIDDEN,
        Code.ACTOR_MISMATCH,
    ],
)
async def test_csel_auth_revocation_clears_fsm_and_offers_exit_only(
    code: Code,
) -> None:
    catalog = _FakeCityCatalog(code)
    chat = _CityChat(city_catalog=catalog)
    base = _seeded_session()
    choosing = replace(
        base.with_city_candidates(((OTHER_CITY_ID, OTHER_CITY_LABEL),), "Киров"),
        token=TOKEN,
    )
    await chat.seed(choosing, SearchStates.choosing_city)

    await chat.feed(callback=f"src:csel:{OTHER_CITY_ID.hex}:{TOKEN}")

    assert len(catalog.calls) == 1
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}
    assert set(chat.buttons()) == {"src:exit"}
    assert "просмотра объявления" not in chat.messages[0].text.lower()


async def test_csel_forged_and_replayed_callbacks_cause_zero_upstream_reads() -> None:
    catalog = _FakeCityCatalog(
        (_city_option(OTHER_CITY_ID, OTHER_CITY_LABEL),),
        (_city_option(CITY_ID, CITY_LABEL),),
    )
    chat = _CityChat(city_catalog=catalog)
    base = _seeded_session()
    choosing = replace(
        base.with_city_candidates(((OTHER_CITY_ID, OTHER_CITY_LABEL),), "Киров"),
        token=TOKEN,
    )
    await chat.seed(choosing, SearchStates.choosing_city)

    # 1. Forged unoffered UUID with current token -> zero upstream reads.
    await chat.feed(callback=f"src:csel:{UNOFFERED_CITY_ID.hex}:{TOKEN}")
    assert len(chat.answers) == 1 and chat.answers[0].text == _STALE
    assert not catalog.calls

    # 2. Legitimate commit rotates token; replaying old token causes zero reads.
    await chat.feed(callback=f"src:csel:{OTHER_CITY_ID.hex}:{TOKEN}")
    assert len(catalog.calls) == 1
    assert await chat.state.get_state() == SearchStates.active.state
    await chat.feed(callback=f"src:csel:{OTHER_CITY_ID.hex}:{TOKEN}")
    assert len(chat.answers) == 1 and chat.answers[0].text == _STALE
    assert len(catalog.calls) == 1

    # 3. Stale-city refresh rotates token; replaying old token causes zero reads.
    await chat.seed(choosing, SearchStates.choosing_city)
    await chat.feed(callback=f"src:csel:{OTHER_CITY_ID.hex}:{TOKEN}")
    assert len(catalog.calls) == 2
    assert await chat.state.get_state() == SearchStates.choosing_city.state
    await chat.feed(callback=f"src:csel:{OTHER_CITY_ID.hex}:{TOKEN}")
    assert len(chat.answers) == 1 and chat.answers[0].text == _STALE
    assert len(catalog.calls) == 2

    # 4. Wrong actor in Redis clears state with zero upstream reads.
    await chat.state.set_state(SearchStates.choosing_city)
    await chat.state.set_data({"telegram_user_id": 999, "token": TOKEN})
    await chat.feed(callback=f"src:csel:{OTHER_CITY_ID.hex}:{TOKEN}")
    assert await chat.state.get_state() is None
    assert "подтвердить" in chat.messages[0].text.lower()
    assert len(catalog.calls) == 2


# --- Slice 5 Group 1: Clear city across all 3 screens & global escapes ---


@pytest.mark.parametrize(
    "state",
    [
        SearchStates.awaiting_city_query,
        SearchStates.choosing_city,
        SearchStates.city_error,
    ],
)
async def test_clear_city_from_all_three_screens_preserves_criteria_and_resets_offset(
    state: State,
) -> None:
    catalog = _FakeCityCatalog()
    chat = _CityChat(city_catalog=catalog)
    priced_sorted = SearchDraft(
        telegram_user_id=ACTOR.telegram_user_id,
        keyword="дрель",
        city_id=CITY_ID,
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        min_price=Decimal("100.00"),
        max_price=Decimal("500.00"),
        sort=SearchSort.PRICE_ASC,
        limit=5,
    )
    base = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token=TOKEN,
        draft=priced_sorted,
        city_label=CITY_LABEL,
        offset=10,
        has_more=True,
    )
    if state is SearchStates.choosing_city:
        seeded = replace(
            base.with_city_candidates(((CITY_ID, CITY_LABEL),), "Киров"),
            token=TOKEN,
        )
    elif state is SearchStates.city_error:
        seeded = replace(base.with_city_error("Киров"), token=TOKEN)
    else:
        seeded = base
    await chat.seed(seeded, state)

    await chat.feed(callback=f"src:clr:city:{TOKEN}")

    assert len(chat.answers) == 1 and chat.answers[0].text is None
    assert not catalog.calls
    assert await chat.state.get_state() == SearchStates.active.state
    cleared = SearchSession.load(ACTOR, await chat.state.get_data())
    assert cleared is not None
    assert cleared.token != TOKEN
    assert cleared.draft == replace(priced_sorted, city_id=None)
    assert cleared.city_label is None
    assert cleared.offset == 0
    assert cleared.has_more is False
    assert cleared.city_candidates == ()
    assert cleared.city_query is None
    assert "Город: не задан" in chat.all_texts()
    assert f"src:flt:city:{cleared.token}" in chat.buttons()

    # Old clear token is stale after rotation.
    await chat.feed(callback=f"src:clr:city:{TOKEN}")
    assert len(chat.answers) == 1 and chat.answers[0].text == _STALE

    # Re-entering city prompt offers no clear button and rejects forged clr:city.
    await chat.feed(callback=f"src:flt:city:{cleared.token}")
    t2 = str((await chat.state.get_data())["token"])
    assert f"src:clr:city:{t2}" not in chat.buttons()
    await chat.feed(callback=f"src:clr:city:{t2}")
    assert len(chat.answers) == 1 and chat.answers[0].text == _STALE
    assert not catalog.calls


async def test_clear_city_preserves_global_escapes_start_nav_search_and_open() -> None:
    detail_port = _FakeDetailPort(_detail())
    chat = _CityChat(city_catalog=_FakeCityCatalog(), detail_port=detail_port)
    base = _seeded_session()
    choosing = replace(
        base.with_city_candidates(((CITY_ID, CITY_LABEL),), "Киров"),
        token=TOKEN,
    )

    # Clear city -> /start global escape clears FSM cleanly.
    await chat.seed(choosing, SearchStates.choosing_city)
    await chat.feed(callback=f"src:clr:city:{TOKEN}")
    assert await chat.state.get_state() == SearchStates.active.state
    await chat.feed(text="/start")
    assert await chat.state.get_state() is None
    assert "nav:search" in chat.buttons()

    # Clear city -> stateless src:open preserves cleared draft and rotates token.
    await chat.seed(choosing, SearchStates.choosing_city)
    await chat.feed(callback=f"src:clr:city:{TOKEN}")
    t_hub = str((await chat.state.get_data())["token"])
    await chat.feed(callback=f"src:open:{LISTING_ID.hex}")
    assert await chat.state.get_state() == SearchStates.detail.state
    opened = SearchSession.load(ACTOR, await chat.state.get_data())
    assert opened is not None
    assert opened.token != t_hub
    assert opened.draft.city_id is None
    assert opened.draft.keyword == base.draft.keyword

    # Clear city -> nav:search starts fresh session.
    await chat.seed(choosing, SearchStates.choosing_city)
    await chat.feed(callback=f"src:clr:city:{TOKEN}")
    t_hub2 = str((await chat.state.get_data())["token"])
    await chat.feed(callback="nav:search")
    assert await chat.state.get_state() == SearchStates.active.state
    assert (await chat.state.get_data())["token"] != t_hub2


# --- Slice 5 Group 2: Real Marketplace ASGI test-only integration ---

_MARKET_TESTS = Path(__file__).resolve().parents[3] / "marketplace/tests"
_CITY_ASGI_FIXTURE = run_path(
    str(_MARKET_TESTS / "http/discovery_city_search_fixture.py")
)

_FOREIGN_CITY_ID = UUID("00000000-0000-4000-8000-0000000000f1")
_RETIRED_CITY_ID = UUID("00000000-0000-4000-8000-0000000000f2")
_MERGED_CITY_ID = UUID("00000000-0000-4000-8000-0000000000f3")
_ASGI_LISTING_KIROV_RU = UUID(int=4101)
_ASGI_LISTING_KIROV_KALUGA = UUID(int=4102)
_ASGI_LISTING_KIROV_EXPENSIVE = UUID(int=4103)
_ASGI_LISTING_MINSK = UUID(int=4104)
_ASGI_LISTING_KIROV_SAW = UUID(int=4105)

type _SubmittedPrice = tuple[str, str, Decimal | None, Decimal | None]


class _AsgiCityScenario(Protocol):
    app: FastAPI
    service_token: str
    submitted_city_ids: list[UUID | None]
    submitted_keywords: list[tuple[str, ...] | None]
    submitted_prices: list[_SubmittedPrice | None]

    @property
    def fetch_calls(self) -> int: ...

    def retire_city(self, city_id: UUID) -> None: ...

    def merge_city(self, city_id: UUID, target_id: UUID) -> None: ...

    def restore_city(self, city_id: UUID) -> None: ...

    def set_stale_legal(self, telegram_user_id: int) -> None: ...

    def remove_user(self, telegram_user_id: int) -> None: ...


class _AsgiScenarioFactory(Protocol):
    def __call__(
        self,
        actor_id: int,
        username: str | None,
        *,
        kirov_ru_id: UUID,
        kirov_kaluga_id: UUID,
        minsk_by_id: UUID,
        retired_id: UUID,
        merged_id: UUID,
        listing_kirov_ru: UUID,
        listing_kirov_saw: UUID,
        listing_kirov_kaluga: UUID,
        listing_kirov_expensive: UUID,
        listing_minsk: UUID,
    ) -> _AsgiCityScenario: ...


class _AsgiRecord:
    def __init__(
        self,
        method: str,
        path: str,
        query: str,
        body: dict[str, object] | None,
        status: int,
        error_code: str | None,
    ) -> None:
        self.method = method
        self.path = path
        self.query = query
        self.body = body
        self.status = status
        self.error_code = error_code


class _RecordingCityTransport(httpx.ASGITransport):
    def __init__(self, app: FastAPI) -> None:
        super().__init__(app=app, raise_app_exceptions=False)
        self.records: list[_AsgiRecord] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raw = await request.aread()
        body: dict[str, object] | None = None
        if raw:
            parsed = json.loads(raw.decode("utf-8"))
            if isinstance(parsed, dict):
                body = parsed
        response = await super().handle_async_request(request)
        raw_response = await response.aread()
        error_code: str | None = None
        if response.status_code >= 400 and raw_response:
            err_body = json.loads(raw_response.decode("utf-8"))
            if isinstance(err_body, dict) and isinstance(err_body.get("error"), dict):
                code_val = err_body["error"].get("code")
                if isinstance(code_val, str):
                    error_code = code_val
        self.records.append(
            _AsgiRecord(
                request.method,
                request.url.path,
                request.url.query.decode("utf-8"),
                body,
                response.status_code,
                error_code,
            )
        )
        return httpx.Response(
            status_code=response.status_code,
            headers=response.headers,
            stream=httpx.ByteStream(raw_response),
            extensions=response.extensions,
            request=request,
        )


def _build_asgi_scenario() -> tuple[
    _AsgiCityScenario, _RecordingCityTransport, MarketplaceClientSettings
]:
    factory = cast(
        _AsgiScenarioFactory, _CITY_ASGI_FIXTURE["DiscoveryCitySearchScenario"]
    )
    scenario = factory(
        ACTOR.telegram_user_id,
        ACTOR.telegram_username,
        kirov_ru_id=CITY_ID,
        kirov_kaluga_id=OTHER_CITY_ID,
        minsk_by_id=_FOREIGN_CITY_ID,
        retired_id=_RETIRED_CITY_ID,
        merged_id=_MERGED_CITY_ID,
        listing_kirov_ru=_ASGI_LISTING_KIROV_RU,
        listing_kirov_saw=_ASGI_LISTING_KIROV_SAW,
        listing_kirov_kaluga=_ASGI_LISTING_KIROV_KALUGA,
        listing_kirov_expensive=_ASGI_LISTING_KIROV_EXPENSIVE,
        listing_minsk=_ASGI_LISTING_MINSK,
    )
    transport = _RecordingCityTransport(scenario.app)
    settings = MarketplaceClientSettings(
        "http://marketplace.test", scenario.service_token, 2.0
    )
    return scenario, transport, settings


def _open_ids(chat: _CityChat) -> list[str]:
    return [
        cb.removeprefix("src:open:")
        for cb in chat.buttons()
        if cb.startswith("src:open:")
    ]


async def test_asgi_multi_country_city_select_combined_search_and_clear_city() -> None:
    scenario, transport, settings = _build_asgi_scenario()
    async with (
        HttpListingDraftGatewayClient(settings, transport=transport) as catalog_client,
        HttpDiscoveryGatewayClient(settings, transport=transport) as discovery_client,
    ):
        chat = _CityChat(
            city_catalog=catalog_client,
            search_port=discovery_client,
            detail_port=discovery_client,
        )

        # 1. Enter search -> browse all (multi-country; retired/merged absent).
        await chat.feed(callback="nav:search")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:flt:city:{t}")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:city:all:{t}")
        assert transport.records[-1].method == "GET"
        assert transport.records[-1].path == "/api/v1/discovery/cities"
        assert transport.records[-1].query == ""
        assert transport.records[-1].status == 200
        browse_btns = chat.buttons()
        t_browse = str((await chat.state.get_data())["token"])
        assert f"src:csel:{CITY_ID.hex}:{t_browse}" in browse_btns
        assert f"src:csel:{OTHER_CITY_ID.hex}:{t_browse}" in browse_btns
        assert f"src:csel:{_FOREIGN_CITY_ID.hex}:{t_browse}" in browse_btns
        assert f"src:csel:{_RETIRED_CITY_ID.hex}:{t_browse}" not in browse_btns
        assert f"src:csel:{_MERGED_CITY_ID.hex}:{t_browse}" not in browse_btns

        # 2. Query "Киров" -> select KIROV_RU -> fresh GET cities revalidates & commits.
        await chat.feed(callback=f"src:city:query:{t_browse}")
        await chat.feed(text="Киров")
        t_choose = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:csel:{CITY_ID.hex}:{t_choose}")
        assert await chat.state.get_state() == SearchStates.active.state
        assert "Киров, Кировская область" in chat.all_texts()

        # 3. Combine keyword + price + city -> POST search matches LST-005.
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:flt:kw:{t}")
        await chat.feed(text="дрель")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:flt:price:{t}")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:pcur:RUB:{t}")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:punit:RUB:DAY:{t}")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:pbnd:max:{t}")
        await chat.feed(text="300.00")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:act:filters:{t}")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:act:run:{t}")

        expected_price = {
            "currency": "RUB",
            "period_unit": "DAY",
            "min_amount": None,
            "max_amount": "300.00",
        }
        expected_executor_price = ("RUB", "DAY", None, Decimal("300.00"))
        search_rec = transport.records[-1]
        assert search_rec.method == "POST"
        assert search_rec.path == "/api/v1/discovery/search"
        assert search_rec.status == 200
        assert search_rec.body is not None
        assert search_rec.body["keyword"] == "дрель"
        assert search_rec.body["city_id"] == str(CITY_ID)
        assert search_rec.body["price"] == expected_price
        assert search_rec.body["radius"] is None
        assert scenario.submitted_city_ids[-1] == CITY_ID
        assert scenario.submitted_keywords[-1] == ("дрель",)
        assert scenario.submitted_prices[-1] == expected_executor_price
        assert _open_ids(chat) == [_ASGI_LISTING_KIROV_RU.hex]

        # 4. Clear city -> POST search omits city_id and matches across cities.
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:act:filters:{t}")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:flt:city:{t}")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:clr:city:{t}")
        assert await chat.state.get_state() == SearchStates.active.state
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:act:run:{t}")

        cleared_rec = transport.records[-1]
        assert cleared_rec.method == "POST"
        assert cleared_rec.path == "/api/v1/discovery/search"
        assert cleared_rec.status == 200
        assert cleared_rec.body is not None
        assert cleared_rec.body["keyword"] == "дрель"
        assert cleared_rec.body["city_id"] is None
        assert cleared_rec.body["price"] == expected_price
        assert cleared_rec.body["radius"] is None
        assert scenario.submitted_city_ids[-1] is None
        assert scenario.submitted_keywords[-1] == ("дрель",)
        assert scenario.submitted_prices[-1] == expected_executor_price
        assert set(_open_ids(chat)) == {
            _ASGI_LISTING_KIROV_RU.hex,
            _ASGI_LISTING_KIROV_KALUGA.hex,
            _ASGI_LISTING_MINSK.hex,
        }


async def test_asgi_multi_country_foreign_city_selection_and_search() -> None:
    scenario, transport, settings = _build_asgi_scenario()
    async with (
        HttpListingDraftGatewayClient(settings, transport=transport) as catalog_client,
        HttpDiscoveryGatewayClient(settings, transport=transport) as discovery_client,
    ):
        chat = _CityChat(
            city_catalog=catalog_client,
            search_port=discovery_client,
            detail_port=discovery_client,
        )
        await chat.feed(callback="nav:search")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:flt:city:{t}")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:city:all:{t}")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:csel:{_FOREIGN_CITY_ID.hex}:{t}")
        t = str((await chat.state.get_data())["token"])
        await chat.feed(callback=f"src:act:run:{t}")

        rec = transport.records[-1]
        assert rec.method == "POST"
        assert rec.path == "/api/v1/discovery/search"
        assert rec.status == 200
        assert rec.body is not None
        assert rec.body["city_id"] == str(_FOREIGN_CITY_ID)
        assert scenario.submitted_city_ids[-1] == _FOREIGN_CITY_ID
        assert _open_ids(chat) == [_ASGI_LISTING_MINSK.hex]


async def test_asgi_inactive_city_contract_revalidation_200_vs_search_400() -> None:
    scenario, transport, settings = _build_asgi_scenario()
    async with (
        HttpListingDraftGatewayClient(settings, transport=transport) as catalog_client,
        HttpDiscoveryGatewayClient(settings, transport=transport) as discovery_client,
    ):
        chat = _CityChat(
            city_catalog=catalog_client,
            search_port=discovery_client,
            detail_port=discovery_client,
        )

        # Part A: Retired/merged city absent in HTTP 200 GET /api/v1/discovery/cities.
        for transition in ("retire", "merge"):
            scenario.restore_city(OTHER_CITY_ID)
            await chat.seed(_seeded_session(), SearchStates.awaiting_city_query)
            await chat.feed(text="Киров")
            t_choose = str((await chat.state.get_data())["token"])
            # Retire/merge KIROV_KALUGA before user taps csel.
            if transition == "retire":
                scenario.retire_city(OTHER_CITY_ID)
            else:
                scenario.merge_city(OTHER_CITY_ID, CITY_ID)
            await chat.feed(callback=f"src:csel:{OTHER_CITY_ID.hex}:{t_choose}")
            reval_rec = transport.records[-1]
            assert reval_rec.method == "GET"
            assert reval_rec.path == "/api/v1/discovery/cities"
            assert reval_rec.status == 200
            assert await chat.state.get_state() == SearchStates.choosing_city.state
            loaded = SearchSession.load(ACTOR, await chat.state.get_data())
            assert loaded is not None
            assert loaded.draft.city_id == CITY_ID  # previous city preserved
            assert "больше недоступен" in chat.all_texts().lower()

        # Part B: Unknown, retired, merged city on POST /api/v1/discovery/search ->
        # HTTP 400 VALIDATION_ERROR BEFORE listing fetch, no unfiltered fallback.
        for bad_city_id in (UNOFFERED_CITY_ID, _RETIRED_CITY_ID, _MERGED_CITY_ID):
            bad_draft = SearchDraft(
                telegram_user_id=ACTOR.telegram_user_id,
                keyword="дрель",
                city_id=bad_city_id,
            )
            bad_session = SearchSession(ACTOR.telegram_user_id, TOKEN, bad_draft)
            await chat.seed(bad_session, SearchStates.active)
            await chat.feed(callback=f"src:act:run:{TOKEN}")

            rec = transport.records[-1]
            assert rec.method == "POST"
            assert rec.path == "/api/v1/discovery/search"
            assert rec.status == 400
            assert rec.error_code == "VALIDATION_ERROR"
            assert rec.body is not None and rec.body["city_id"] == str(bad_city_id)
            assert scenario.submitted_city_ids[-1] == bad_city_id
            assert scenario.fetch_calls == 0
            assert await chat.state.get_state() == SearchStates.results_error.state
            assert not _open_ids(chat)
            errored = SearchSession.load(ACTOR, await chat.state.get_data())
            assert errored is not None and errored.draft == bad_draft


async def test_asgi_endpoint_specific_stale_legal_and_unregistered_revocation() -> None:
    scenario, transport, settings = _build_asgi_scenario()
    async with (
        HttpListingDraftGatewayClient(settings, transport=transport) as catalog_client,
        HttpDiscoveryGatewayClient(settings, transport=transport) as discovery_client,
    ):
        chat = _CityChat(
            city_catalog=catalog_client,
            search_port=discovery_client,
            detail_port=discovery_client,
        )
        # Downgrade legal acceptance to stale terms-v0.
        scenario.set_stale_legal(ACTOR.telegram_user_id)

        # 1. Catalog stale legal -> HTTP 403 FORBIDDEN, FSM cleared.
        await chat.seed(_seeded_session(), SearchStates.awaiting_city_query)
        await chat.feed(text="Киров")
        cat_rec = transport.records[-1]
        assert cat_rec.method == "GET"
        assert cat_rec.path == "/api/v1/discovery/cities"
        assert cat_rec.status == 403
        assert cat_rec.error_code == "FORBIDDEN"
        assert await chat.state.get_state() is None
        assert set(chat.buttons()) == {"src:exit"}

        # 2. Search stale legal -> HTTP 403 LEGAL_RECORDS_REQUIRED, fetch_calls == 0.
        await chat.seed(_seeded_session(), SearchStates.active)
        await chat.feed(callback=f"src:act:run:{TOKEN}")
        src_rec = transport.records[-1]
        assert src_rec.method == "POST"
        assert src_rec.path == "/api/v1/discovery/search"
        assert src_rec.status == 403
        assert src_rec.error_code == "LEGAL_RECORDS_REQUIRED"
        assert scenario.fetch_calls == 0
        assert await chat.state.get_state() is None
        assert set(chat.buttons()) == {"src:exit"}

        # 3. Unregistered actor fails closed (HTTP 404 UNREGISTERED) on both.
        scenario.remove_user(ACTOR.telegram_user_id)
        await chat.seed(_seeded_session(), SearchStates.awaiting_city_query)
        await chat.feed(callback=f"src:city:all:{TOKEN}")
        assert transport.records[-1].status == 404
        assert transport.records[-1].error_code == "UNREGISTERED"
        assert await chat.state.get_state() is None

        await chat.seed(_seeded_session(), SearchStates.active)
        await chat.feed(callback=f"src:act:run:{TOKEN}")
        assert transport.records[-1].status == 404
        assert transport.records[-1].error_code == "UNREGISTERED"
        assert scenario.fetch_calls == 0
        assert await chat.state.get_state() is None
