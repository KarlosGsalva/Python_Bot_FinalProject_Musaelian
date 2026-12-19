"""Administrative lookup through the production dispatcher and Marketplace ASGI."""

import logging
from collections.abc import AsyncIterator
from dataclasses import replace
from functools import partial
from pathlib import Path
from runpy import run_path
from typing import Any, Protocol
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from aiogram.methods import AnswerCallbackQuery
from redis.asyncio import Redis

from telegram_gateway.bot.admin_listings_handlers import AdminListingStates
from telegram_gateway.bot.app import create_gateway_runtime
from telegram_gateway.identity.infrastructure.http_client import (
    HttpIdentityGatewayClient,
)
from telegram_gateway.listings.infrastructure.lifecycle_client import (
    HttpListingLifecycleGatewayClient,
)
from telegram_gateway.listings.infrastructure.moderation_client import (
    HttpListingModerationGatewayClient,
)
from telegram_gateway.logging import active_correlation_id

pytestmark = pytest.mark.anyio
HERE = Path(__file__).parent
BOT = run_path(str(HERE / "test_listing_moderation_handlers.py"))
API = run_path(str(HERE.parent / "listings/test_lifecycle_marketplace_interop.py"))
MOD = API["MODERATION"]
CORE = API["CORE"]
KEY = MOD["LISTING"]
ID = KEY.value
ENTER = ("POST", "/api/v1/identity/enter")
ADMIN = "/api/v1/moderation/listings/"
READ = ("GET", ADMIN + str(ID))
OWNER = f"/api/v1/listings/{ID}"
OPEN = f"alst:open:{ID.hex}"
LOOKUP = "alst:lookup"
SAFETY = "nav:admin_handle_safety_reports"
QUEUE = "nav:admin_moderate_listings"
RAW = "sensitive raw invalid input"
DENIED = "У вас нет доступа к этому действию."
UNAVAILABLE = "Эта кнопка недоступна."


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Records(Protocol):
    listings: dict[Any, Any]
    users: dict[Any, Any]
    access: dict[Any, Any]


class SharedStore(CORE["MemoryLifecycle"]):
    """Expose the moderation dictionaries through the lifecycle adapter."""

    def __init__(self, source: Records) -> None:
        self.source = source
        super().__init__(None)
        self.users = source.users
        self.grants = source.access

    @property
    def listing(self) -> object:
        return self.source.listings[KEY]

    @listing.setter
    def listing(self, value: object) -> None:
        if value is not None:
            self.source.listings[KEY] = value


class Market(API["Marketplace"]):
    def __init__(self, status: str) -> None:
        scenario = self.scenario = MOD["Scenario"]()
        MOD["seed_command_listing"](scenario, status)
        self.store = SharedStore(scenario.store)
        self.reads = API["MemoryReads"](self.store)
        self.app = MOD["create_app"](
            settings=MOD["MarketplaceHttpSettings"](API["TOKEN"], MOD["VERSIONS"]),
            identity_service=MOD["IdentityService"](
                scenario.identity_uow,
                user_id_factory=lambda: MOD["UserId"](uuid4()),
                clock=lambda: MOD["NOW"],
            ),
            uow_factory=scenario.identity_uow,
            readiness_check=AsyncMock(),
            listing_read_service=API["READS"]["ListingReadService"](self.read_uow),
            moderation_service=MOD["ListingModerationService"](
                partial(MOD["moderation_adapters"]["MemoryUnitOfWork"], scenario.store),
                clock=lambda: MOD["NOW"],
                decision_id_factory=lambda: MOD["ModerationDecisionId"](uuid4()),
            ),
            lifecycle_service=CORE["ListingLifecycleService"](
                lambda: CORE["MemoryUnitOfWork"](self.store),
                clock=lambda: MOD["NOW"],
                audit_id_factory=self.store.next_audit_id,
            ),
        )


class Transport(httpx.ASGITransport):
    def __init__(self, market: Market, actor: int) -> None:
        super().__init__(app=market.app)
        self.market = market
        self.actor = actor
        self.requests: list[httpx.Request] = []
        self.responses: list[httpx.Response] = []
        self.revoke = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.headers["X-Actor-Telegram-User-Id"] == str(self.actor)
        correlation = request.headers["X-Correlation-Id"]
        assert correlation and correlation == active_correlation_id()
        response = await super().handle_async_request(request)
        assert response.headers["X-Correlation-Id"] == correlation
        await response.aread()
        self.responses.append(response)
        if self.revoke and request.url.path == ENTER[1]:
            assert response.status_code == 200
            self.market.store.grants.clear()
        return response


class Journey:
    def __init__(self, patch: pytest.MonkeyPatch, actor: int, status: str) -> None:
        self.market = Market(status)
        self.http = Transport(self.market, actor)
        self.storage = BOT["AuditedStorage"]()
        patch.setattr(
            "telegram_gateway.bot.app.create_fsm_storage", lambda *_: self.storage
        )
        patch.setattr("telegram_gateway.bot.middleware.asyncio.sleep", AsyncMock())
        client = replace(BOT["SETTINGS"].marketplace, service_token=API["TOKEN"])
        self.runtime = create_gateway_runtime(
            replace(BOT["SETTINGS"], marketplace=client),
            redis=MagicMock(spec=Redis),
            identity_client=HttpIdentityGatewayClient(client, transport=self.http),
            listing_moderation_client=HttpListingModerationGatewayClient(
                client, transport=self.http
            ),
            listing_lifecycle_client=HttpListingLifecycleGatewayClient(
                client, transport=self.http
            ),
        )
        request = AsyncMock(return_value=True)
        patch.setattr(self.runtime.bot.session, "make_request", request)
        self.chat = BOT["Chat"](
            self.runtime.dispatcher, self.runtime.bot, request, actor
        )
        self.sent: list[Any] = []

    @property
    def buttons(self) -> dict[str, str]:
        return BOT["buttons"](self.chat.texts[-1])

    @property
    def text(self) -> str:
        return self.chat.texts[-1].text

    def button(self, label: str) -> str:
        return next(key for key, value in self.buttons.items() if value == label)

    async def feed(
        self, key: str | None, *calls: tuple[str, str], text: str = "/start"
    ) -> None:
        before = len(self.http.requests)
        await self.chat.feed(key, text=text)
        self.sent.extend(self.chat.methods)
        assert [(r.method, r.url.path) for r in self.http.requests[before:]] == list(
            calls
        )

    async def snapshot(self) -> tuple[Any, Any, int]:
        state = self.chat.state
        return await state.get_state(), await state.get_data(), len(self.storage.writes)

    async def unavailable(self, key: str, message: str = UNAVAILABLE) -> None:
        before = await self.snapshot()
        await self.feed(key)
        assert before == await self.snapshot()
        (answer,) = self.chat.methods
        assert isinstance(answer, AnswerCallbackQuery) and answer.text == message

    def audit(self, logs: str) -> None:
        writes = self.storage.writes
        output = repr([m.model_dump() for m in self.sent]) + repr(writes) + logs
        wire = repr(
            [(str(r.url), dict(r.headers), r.content) for r in self.http.requests]
        )
        admin = repr(
            [
                r.content
                for r in self.http.responses
                if r.request.url.path.startswith(ADMIN)
            ]
        )
        for secret in (API["TOKEN"], BOT["SETTINGS"].bot_token):
            assert secret not in output
        for private in (MOD["LATITUDE"], MOD["LONGITUDE"], RAW):
            assert private not in output + wire + admin
        visible = repr(
            [
                m.model_dump(
                    exclude={
                        "reply_markup": {
                            "inline_keyboard": {
                                "__all__": {"__all__": {"callback_data"}}
                            }
                        }
                    }
                )
                for m in self.sent
            ]
        )
        for data in writes:
            if isinstance(data, dict) and set(data) == {"token"}:
                token = data["token"]
                assert token not in visible + wire + logs
                assert all(token not in repr(x) or x == data for x in writes)
                assert f"alst:can:{token}" in output


@pytest.fixture
async def journey(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> AsyncIterator[Journey]:
    for name in ("httpx", "httpcore", "aiogram.event"):
        caplog.set_level(logging.WARNING, logger=name)
    caplog.set_level(logging.INFO, logger="telegram_gateway")
    actor, status = getattr(request, "param", ("MODERATOR", "approved"))
    j = Journey(monkeypatch, MOD[actor], status)
    try:
        yield j
    finally:
        await j.runtime.aclose()
    records = [
        r for r in caplog.get_records("call") if r.name.startswith("telegram_gateway")
    ]
    assert any(getattr(r, "status", None) == "handled" for r in records)
    j.audit(repr([vars(r) for r in records]))


@pytest.mark.parametrize(
    "journey", [("MODERATOR", "pending"), ("MODERATOR", "approved")], indirect=True
)
async def test_queue(journey: Journey) -> None:
    j = journey
    await j.feed(None, ENTER)
    assert QUEUE in j.buttons
    await j.feed(next(k for k in j.buttons if k == QUEUE), ("GET", ADMIN + "queue"))
    assert list(j.buttons.items())[-3:] == [
        ("lmod:act:refresh", "Обновить очередь"),
        (LOOKUP, "Управление объявлением"),
        ("lmod:act:main", "В главное меню"),
    ]
    assert (
        (len(j.buttons) == 3) == ("пуста" in j.text) == j.market.store.listing.is_active
    )
    await j.feed(j.button("Управление объявлением"), ENTER)
    await j.feed(None, text=RAW)
    await j.feed(None, ENTER, READ, text=f"  {ID}  ")
    assert str(ID) in j.text
    assert j.buttons == {
        OPEN: "Обновить",
        LOOKUP: "Другое объявление",
        "alst:menu": "В главное меню",
    }
    before = j.text
    store = j.market.store
    store.listing = replace(store.listing, is_restricted=True)
    j.market.scenario.grant(
        MOD["MODERATOR"], MOD["AdminPermission"].HANDLE_SAFETY_REPORTS
    )
    await j.feed(j.button("Обновить"), ENTER, READ)
    assert j.text != before and str(ID) in j.text and "действует" in j.text
    assert j.market.reads.admin_lookups == [ID, ID]


@pytest.mark.parametrize("journey", [("SAFETY", "approved")], indirect=True)
async def test_safety_and_deferred_actions(journey: Journey) -> None:
    j = journey
    await j.feed(None, ENTER)
    await j.feed(next(k for k in j.buttons if k == SAFETY), ENTER)
    assert "Раздел жалоб на нарушения безопасности пока не подключён." in j.text
    assert "Введите идентификатор объявления в формате UUID." in j.text
    token = j.button("Отмена").split(":")[-1]
    assert (await j.snapshot())[:2] == (
        AdminListingStates.waiting_listing_id.state,
        {"token": token},
    )
    deferred = [
        f"alst:act:{action}:{ID.hex}"
        for action in ("unpublish", "restrict", "unrestrict")
    ]
    deferred.extend(f"alst:cfm:{answer}:{token}" for answer in ("ok", "no"))
    for waiting in (True, False):
        if not waiting:
            await j.feed(None, ENTER, READ, text=str(ID))
            assert str(ID) in j.text and j.button("Обновить") == OPEN
        for key in deferred * 2:
            await j.unavailable(key)


@pytest.mark.parametrize("journey", [("OWNER", "approved")], indirect=True)
async def test_owner_handoff(journey: Journey) -> None:
    j = journey
    j.market.scenario.grant(MOD["OWNER"], MOD["AdminPermission"].MODERATE_LISTINGS)
    await j.feed(LOOKUP, ENTER)
    await j.feed(None, ENTER, READ, text=str(ID))
    assert "(ваше объявление)" in j.text
    refresh = j.button("Обновить")
    owner = j.button("Открыть как владелец")
    assert owner == f"olst:open:{ID.hex}"
    await j.feed(owner, ("GET", OWNER))
    await j.feed(j.button("Снять с показа"), ("GET", OWNER))
    assert (await j.snapshot())[0] == "OwnerListingStates:confirming_action"
    confirm = j.button("Подтвердить")
    await j.unavailable(OPEN)
    await j.feed(confirm, ("POST", OWNER + "/unpublish"))
    result = j.http.responses[-1].json()
    assert result["changed"] is True and result["audit_id"] is None
    assert j.market.store.audits == [] and j.market.store.commit_count == 1
    await j.feed(refresh, ENTER, READ)
    for state in (result["listing"], j.http.responses[-1].json()):
        assert state["is_active"] is state["is_public_eligible"] is False
    assert "Объявление неактивно." in j.text
    assert "Открыть как владелец" not in j.buttons.values()


@pytest.mark.parametrize(
    "journey",
    [("OTHER", "approved"), ("UNKNOWN", "approved"), ("OUTDATED", "approved")],
    indirect=True,
)
async def test_ineligible(journey: Journey) -> None:
    j = journey
    for key in (SAFETY, LOOKUP, OPEN):
        await j.feed(key, ENTER)
        if j.http.actor == MOD["UNKNOWN"]:
            assert "nav:start_registration" in j.buttons
        elif j.http.actor == MOD["OUTDATED"]:
            assert "nav:update_legal" in j.buttons
        else:
            assert DENIED in j.text
        assert str(ID) not in j.text
    assert j.market.reads.admin_lookups == []


@pytest.mark.parametrize("between", [False, True])
async def test_revocation(journey: Journey, between: bool) -> None:
    j = journey
    await j.feed(LOOKUP, ENTER)
    assert (await j.snapshot())[0] == AdminListingStates.waiting_listing_id.state
    if between:
        j.http.revoke = True
        await j.feed(None, ENTER, READ, text=str(ID))
        response = j.http.responses[-1]
        assert response.status_code == 403 and "FORBIDDEN" in response.text
    else:
        j.market.store.grants.clear()
        await j.feed(None, ENTER, text=str(ID))
    assert (await j.snapshot())[:2] == (None, {})
    assert DENIED in j.text and str(ID) not in j.text
    j.http.revoke = False
    await j.feed(OPEN, ENTER)
    assert DENIED in j.text and str(ID) not in j.text
    assert j.market.reads.admin_lookups == []


async def test_missing(journey: Journey) -> None:
    j = journey
    missing = uuid4()
    await j.feed(LOOKUP, ENTER)
    await j.feed(None, ENTER, ("GET", ADMIN + str(missing)), text=str(missing))
    response = j.http.responses[-1]
    assert response.status_code == 404 and "NOT_FOUND" in response.text
    assert j.market.reads.admin_lookups == [missing]
    assert "Объявление недоступно." in j.text
    assert list(j.buttons.values()) == ["Другое объявление", "В главное меню"]


async def test_superseded_and_restart(journey: Journey) -> None:
    j = journey
    await j.feed(LOOKUP, ENTER)
    old = j.button("Отмена")
    await j.feed(LOOKUP, ENTER)
    assert old != j.button("Отмена")
    assert (await j.snapshot())[:2] == (
        AdminListingStates.waiting_listing_id.state,
        {"token": j.button("Отмена").split(":")[-1]},
    )
    await j.unavailable(old, "Эта кнопка устарела или недоступна.")
    await j.feed(None, ENTER)
    assert (await j.snapshot())[:2] == (None, {})
    assert QUEUE in j.buttons
