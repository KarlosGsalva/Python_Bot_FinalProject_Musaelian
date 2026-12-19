"""Administrative lookup through the production dispatcher and Marketplace ASGI."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import replace
from functools import partial
from pathlib import Path
from runpy import run_path
from typing import Any, Protocol
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from aiogram.methods import AnswerCallbackQuery
from redis.asyncio import Redis

from telegram_gateway.bot.admin_listings_handlers import AdminListingStates
from telegram_gateway.bot.app import create_gateway_runtime
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.infrastructure.http_client import (
    HttpIdentityGatewayClient,
)
from telegram_gateway.listings.infrastructure.lifecycle_client import (
    HttpListingLifecycleGatewayClient,
)
from telegram_gateway.listings.infrastructure.moderation_client import (
    HttpListingModerationGatewayClient,
)
from telegram_gateway.listings.lifecycle_labels import ERROR_MESSAGES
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
        return self.source.listings.get(KEY)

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
        self.state: Any = None
        self.failure: str | None = None
        self.post_started = asyncio.Event()
        self.resume = asyncio.Event()
        self.resume.set()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "POST" and request.url.path != ENTER[1]:
            assert (
                await self.state.get_state() is None
                and await self.state.get_data() == {}
            )
            self.post_started.set()
            await self.resume.wait()
        assert request.headers["X-Actor-Telegram-User-Id"] == str(self.actor)
        correlation = request.headers["X-Correlation-Id"]
        assert correlation and correlation == active_correlation_id()
        response = await super().handle_async_request(request)
        response.request = request
        assert response.headers["X-Correlation-Id"] == correlation
        await response.aread()
        self.responses.append(response)
        if self.failure and request.method == "POST" and request.url.path != ENTER[1]:
            if self.failure == "legal":
                assert response.status_code == 403
                payload = response.json()
                payload["error"]["code"] = "LEGAL_RECORDS_REQUIRED"
                return httpx.Response(
                    403, json=payload, headers={"X-Correlation-Id": correlation}
                )
            if self.failure == "timeout":
                raise httpx.ReadTimeout(REASON, request=request)
            return httpx.Response(
                200, json={}, headers={"X-Correlation-Id": correlation}
            )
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
        self.http.state = self.chat.state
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
        callbacks = [
            button.callback_data
            for m in self.sent
            if getattr(m, "reply_markup", None)
            for row in m.reply_markup.inline_keyboard
            for button in row
        ]
        assert REASON not in repr([m.model_dump() for m in self.sent]) + logs + admin
        for request in self.http.requests:
            assert REASON not in str(request.url) + repr(dict(request.headers))
            if REASON.encode() in request.content:
                assert (request.method, request.url.path) in {post(op) for op in OPS}
                assert json.loads(request.content) == {"reason": REASON}
        for index, data in enumerate(writes):
            if isinstance(data, dict) and "token" in data:
                token = data["token"]
                assert len(token) == 16 and all(
                    ch in "0123456789abcdef" for ch in token
                )
                assert token not in visible + wire + logs
                assert all(token not in repr(x) or x == data for x in writes)
                if writes[index + 1] == "OwnerListingStates:confirming_action":
                    assert {c for c in callbacks if c and token in c} == {
                        f"olst:cfm:{d}:{token}" for d in ("ok", "no")
                    }
                    continue
                expected = (
                    {f"alst:cfm:{d}:{token}" for d in ("ok", "no")}
                    if "reason" in data
                    else {f"alst:can:{token}"}
                )
                assert {c for c in callbacks if c and token in c} == expected
            if REASON in repr(data):
                assert isinstance(data, dict) and data["reason"] == REASON
                assert writes[index + 1] == AdminListingStates.confirming_action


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
        **(
            {f"alst:act:unpublish:{ID.hex}": "Снять с показа как администратор"}
            if j.market.store.listing.is_active
            else {}
        ),
        f"alst:act:restrict:{ID.hex}": "Ограничить показ",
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
async def test_safety_and_unsupported_actions(journey: Journey) -> None:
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
        f"alst:act:{action}:{ID.hex}" for action in ("delete", "withdraw", "republish")
    ]
    deferred.extend(f"alst:cfm:{answer}:{token}" for answer in ("maybe", "other"))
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
    assert action("unpublish") not in j.buttons
    await j.feed(action("unpublish"), ENTER, READ)
    assert (await j.snapshot())[:2] == (None, {}) and j.button(
        "Открыть как владелец"
    ) == owner
    assert owner == f"olst:open:{ID.hex}"
    await j.feed(owner, ("GET", OWNER))
    await j.feed(j.button("Снять с показа"), ("GET", OWNER))
    confirm = j.button("Подтвердить")
    await j.unavailable(OPEN)
    await j.unavailable(action("restrict"))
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


REASON = "confidential-confirmation-marker"
STALE = "Эта кнопка устарела или недоступна."
OPS = {
    "unpublish": ("ADMIN_UNPUBLISHED", "Показ отключён.", "Показ уже отключён."),
    "restrict": (
        "RESTRICTION_APPLIED",
        "Ограничение установлено.",
        "Ограничение уже действует.",
    ),
    "unrestrict": (
        "RESTRICTION_LIFTED",
        "Ограничение снято.",
        "Ограничение уже отсутствовало.",
    ),
}


def action(op: str) -> str:
    return f"alst:act:{op}:{ID.hex}"


def post(op: str) -> tuple[str, str]:
    return ("POST", (OWNER if op == "unpublish" else ADMIN + str(ID)) + "/" + op)


async def prepare(j: Journey, op: str) -> str:
    await j.feed(OPEN, ENTER, READ)
    assert action(op) in j.buttons
    await j.feed(action(op), ENTER, READ)
    cancel = j.button("Отмена")
    await j.feed(None, text=RAW + "\n")
    assert cancel == j.button("Отмена")
    await j.feed(None, text=f"  {REASON}  ")
    confirm = j.button("Подтвердить")
    prompts = {
        "unpublish": "Снять объявление с публичного показа как администратор?",
        "restrict": "Ограничить публичный показ объявления?",
        "unrestrict": "Снять административное ограничение с объявления?",
    }
    assert j.text == f"Объявление: <code>{ID}</code>\n{prompts[op]}"
    assert j.button("Отмена") == confirm.replace(":ok:", ":no:")
    assert (await j.snapshot())[:2] == (
        AdminListingStates.confirming_action.state,
        {
            "token": confirm.split(":")[-1],
            "listing_id": ID.hex,
            "operation": op,
            "reason": REASON,
        },
    )
    await j.unavailable(cancel, STALE)
    await j.unavailable(confirm[:-16] + "0" * 16, STALE)
    return confirm


@pytest.mark.parametrize("decision", ["ok", "no"])
async def test_consumption(journey: Journey, decision: str) -> None:
    j = journey
    confirm = (await prepare(j, "restrict")).replace(":ok:", f":{decision}:")
    observed = []

    async def fail_ack(bot: object, method: object, **kwargs: object) -> bool:
        if not isinstance(method, AnswerCallbackQuery):
            return True
        observed.append((await j.snapshot())[:2])
        raise RuntimeError(REASON)

    j.chat.request.side_effect = fail_ack
    await j.feed(confirm)
    j.chat.request.side_effect = None
    assert observed == [(None, {})]
    assert j.text == "Сервис временно недоступен. Попробуйте позже."
    assert (await j.snapshot())[:2] == (None, {})
    await j.unavailable(confirm, STALE)


async def submit(j: Journey, op: str, confirm: str, *, changed: bool = True) -> None:
    await j.feed(confirm, post(op))
    response = j.http.responses[-1]
    assert response.status_code == 200
    assert json.loads(j.http.requests[-1].content) == {"reason": REASON}
    result = response.json()
    assert result["changed"] is changed
    if changed:
        audit = j.market.store.audits[-1]
        assert result["audit_id"] == str(audit.audit_id.value)
        assert audit.reason == REASON and audit.action.name == OPS[op][0]
        assert audit.actor_user_id.value.int == j.http.actor
    else:
        assert result["audit_id"] is None
    outcome_text = j.text
    assert list(j.buttons.items()) == [
        (OPEN, "К объявлению"),
        (LOOKUP, "Другое объявление"),
        ("alst:menu", "В главное меню"),
    ]
    assert (await j.snapshot())[:2] == (None, {})
    back = j.button("К объявлению")
    await j.unavailable(confirm, STALE)
    await j.feed(back, ENTER, READ)
    assert j.http.responses[-1].json() == result["listing"]
    summary = j.text.split("\n\n")[-1]
    assert outcome_text == f"{OPS[op][1 if changed else 2]} {summary}"


async def test_unpublish(journey: Journey) -> None:
    j = journey
    await submit(j, "unpublish", await prepare(j, "unpublish"))
    listing = j.market.store.listing
    assert not listing.is_active and not listing.is_public_eligible


@pytest.mark.parametrize(
    "journey",
    [
        (role, status)
        for role in ("MODERATOR", "SAFETY")
        for status in ("approved", "draft", "pending", "rejected")
    ],
    indirect=True,
)
async def test_visibility(journey: Journey) -> None:
    j = journey
    store = j.market.store
    active = store.listing.is_active
    if j.http.actor == MOD["SAFETY"]:
        await j.feed(OPEN, ENTER, READ)
        assert action("unpublish") not in j.buttons
        await j.feed(action("unpublish"), ENTER, READ)
        assert (await j.snapshot())[:2] == (None, {}) and action(
            "restrict"
        ) in j.buttons
    await submit(j, "restrict", await prepare(j, "restrict"))
    assert store.listing.is_restricted and not store.listing.is_public_eligible
    assert store.listing.is_active == active
    if active:
        if j.http.actor == MOD["MODERATOR"]:
            await submit(j, "unpublish", await prepare(j, "unpublish"))
            active = False
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=j.market.app), base_url="http://market"
        ) as client:
            response = await client.post(
                OWNER + "/republish",
                json={},
                headers={
                    "Authorization": f"Bearer {API['TOKEN']}",
                    "X-Actor-Telegram-User-Id": str(MOD["OWNER"]),
                },
            )
            assert response.status_code == 409 and "CONFLICT" in response.text
    await submit(j, "unrestrict", await prepare(j, "unrestrict"))
    assert not store.listing.is_restricted and store.listing.is_active == active


@pytest.mark.parametrize("op", OPS)
async def test_drift_noop(journey: Journey, op: str) -> None:
    j = journey
    store = j.market.store
    store.listing = replace(store.listing, is_restricted=op == "unrestrict")
    confirm = await prepare(j, op)
    original = store.listing = replace(
        store.listing, is_active=op != "unpublish", is_restricted=op == "restrict"
    )
    await submit(j, op, confirm, changed=False)
    store.assert_no_changes(original)


@pytest.mark.parametrize(
    ("op", "failure", "status", "code"),
    [
        *((op, "super", 403, Code.FORBIDDEN) for op in OPS),
        ("restrict", "revoke", 403, Code.FORBIDDEN),
        ("unpublish", "draft", 409, Code.CONFLICT),
        ("restrict", "missing", 404, Code.NOT_FOUND),
        ("restrict", "terms", 403, Code.FORBIDDEN),
    ],
)
async def test_post_denied(
    journey: Journey, op: str, failure: str, status: int, code: Code
) -> None:
    j = journey
    store = j.market.store
    store.listing = replace(store.listing, is_restricted=op == "unrestrict")
    if failure == "super":
        owner = store.listing.owner_user_id
        store.grants[owner] = CORE["supermoderator"](owner)
    confirm = await prepare(j, op)
    if failure == "revoke":
        store.grants.clear()
    elif failure == "terms":
        store.users[MOD["TelegramUserId"](j.http.actor)] = MOD["registered_user"](
            j.http.actor, "old-terms"
        )
    elif failure == "missing":
        del store.source.listings[KEY]
    elif failure == "draft":
        store.listing = Market("draft").store.listing
    original = store.listing
    await j.feed(confirm, post(op))
    response = j.http.responses[-1]
    assert response.status_code == status and code.name in response.text
    assert j.text == ERROR_MESSAGES[code]
    assert (await j.snapshot())[:2] == (None, {})
    store.assert_no_changes(original)
    await j.unavailable(confirm, STALE)


@pytest.mark.parametrize("between", [True, False])
async def test_action_revoked(journey: Journey, between: bool) -> None:
    j = journey
    original = j.market.store.listing
    confirm = await prepare(j, "restrict")
    if between:
        j.http.revoke = True
        await j.feed(action("restrict"), ENTER, READ)
        assert (
            j.http.responses[-1].status_code == 403
            and "FORBIDDEN" in j.http.responses[-1].text
        )
    else:
        j.market.store.grants.clear()
        await j.feed(action("restrict"), ENTER)
        assert j.http.responses[-1].status_code == 200
    assert DENIED in j.text
    assert (await j.snapshot())[:2] == (None, {})
    j.market.store.assert_no_changes(original)
    await j.unavailable(confirm, STALE)


@pytest.mark.parametrize("failure", ["timeout", "invalid"])
async def test_uncertain(journey: Journey, failure: str) -> None:
    j = journey
    confirm = await prepare(j, "restrict")
    j.http.failure = failure
    await j.feed(confirm, post("restrict"))
    assert j.market.store.commit_count == 1
    assert (await j.snapshot())[:2] == (None, {})
    assert (
        j.text
        == ERROR_MESSAGES[Code.UNAVAILABLE]
        == ERROR_MESSAGES[Code.INVALID_RESPONSE]
    )
    assert list(j.buttons) == [LOOKUP, "alst:menu"]
    await j.unavailable(confirm, STALE)


@pytest.mark.parametrize("exit_by", ["cancel", "start", "supersede", "expire"])
async def test_session_cleanup(journey: Journey, exit_by: str) -> None:
    j = journey
    await j.feed(action("restrict"), ENTER, READ)
    await j.feed(j.button("Отмена"), ENTER, READ)
    assert (await j.snapshot())[:2] == (None, {})
    confirm = await prepare(j, "restrict")
    before = await j.snapshot()
    await j.feed(None, text="ignored")
    assert before == await j.snapshot() and not j.chat.methods
    if exit_by == "cancel":
        await j.feed(confirm.replace(":ok:", ":no:"), ENTER, READ)
        assert action("restrict") in j.buttons
    elif exit_by == "start":
        await j.feed(None, ENTER)
    elif exit_by == "expire":
        corrupted = {**before[1], "operation": "unknown"}
        with patch.object(j.storage, "get_data", AsyncMock(return_value=corrupted)):
            await j.feed(confirm)
        assert "Сеанс истёк" in j.text
    else:
        await j.feed(action("restrict"), ENTER, READ)
        assert "reason" not in (await j.snapshot())[1]
        cancel = j.button("Отмена")
        await j.unavailable(confirm, STALE)
        await j.feed(cancel, ENTER, READ)
    assert (await j.snapshot())[:2] == (None, {})
    await j.unavailable(confirm, STALE)
    assert not j.market.store.operations


async def test_concurrent_confirm(journey: Journey) -> None:
    j = journey
    confirm = await prepare(j, "restrict")
    j.http.resume.clear()
    before = len(j.http.requests)
    duplicate_started = asyncio.Event()

    async def duplicate() -> None:
        duplicate_started.set()
        await j.chat.feed(confirm)

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(j.chat.feed(confirm))
        await j.http.post_started.wait()
        second = group.create_task(duplicate())
        await duplicate_started.wait()
        assert not second.done()
        j.http.resume.set()
    j.sent.extend(j.chat.methods)
    assert len(j.http.requests) == before + 1
    assert j.market.store.commit_count == len(j.market.store.audits) == 1
    assert (await j.snapshot())[:2] == (None, {})
    assert any(
        isinstance(m, AnswerCallbackQuery) and m.text == STALE for m in j.chat.methods
    )


async def test_simulated_legal_records_error(journey: Journey) -> None:
    j = journey
    confirm = await prepare(j, "restrict")
    j.market.store.grants.clear()
    j.http.failure = "legal"
    await j.feed(confirm, post("restrict"))
    assert j.text == ERROR_MESSAGES[Code.LEGAL_RECORDS_REQUIRED]
    assert (await j.snapshot())[:2] == (None, {})
    assert not j.market.store.operations
