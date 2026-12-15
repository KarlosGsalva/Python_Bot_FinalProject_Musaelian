"""Owner PATCH and resubmission through GatewayRuntime and the real Marketplace API."""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
from runpy import run_path
from typing import Protocol
from unittest.mock import AsyncMock, MagicMock, Mock, create_autospec
from uuid import UUID, uuid4

import httpx
import pytest
from aiogram.methods import AnswerCallbackQuery, SendMessage
from fastapi import FastAPI
from redis.asyncio import Redis

from telegram_gateway.bot.app import create_gateway_runtime
from telegram_gateway.identity.infrastructure.http_client import (
    HttpIdentityGatewayClient,
)
from telegram_gateway.listings.infrastructure.draft_client import (
    HttpListingDraftGatewayClient,
)
from telegram_gateway.listings.infrastructure.lifecycle_client import (
    HttpListingLifecycleGatewayClient,
)
from telegram_gateway.listings.infrastructure.submission_client import (
    HttpListingSubmissionGatewayClient,
)

OWNER = run_path(str(Path(__file__).with_name("test_owner_listings_integration.py")))
INTEROP, MOD, GATEWAY, CORE, DRAFTS = (
    OWNER[name] for name in ("INTEROP", "MOD", "GATEWAY", "CORE", "DRAFTS")
)
anyio_backend = OWNER["anyio_backend"]
pytestmark = pytest.mark.anyio
TOKEN, BASE = INTEROP["TOKEN"], OWNER["BASE"]
CITY = DRAFTS["CITY"]
CATALOG = DRAFTS["memory_catalog"]((CITY,))


Status = MOD["ListingStatus"]
DRAFT_CORE = run_path(str(INTEROP["TESTS"] / "listings/test_draft_service.py"))


class ListingKey(Protocol):
    value: UUID


class Coordinates(Protocol):
    latitude: Decimal
    longitude: Decimal


class Location(Protocol):
    coordinates: Coordinates | None


class DraftRecord(Protocol):
    title: str
    description: str | None
    created_at: datetime
    location: Location | None
    is_ready_for_submission: bool


class ListingRecord(Protocol):
    listing_id: ListingKey
    draft: DraftRecord
    status: object
    active_submission_id: object
    is_restricted: bool
    is_public_eligible: bool


class SharedStore(Protocol):
    listings: dict[object, ListingRecord]
    users: dict[object, object]
    access: dict[object, object]


class LifecycleStore(CORE["MemoryLifecycle"]):
    """Provide the lifecycle test adapter a live view of Marketplace's shared store."""

    def __init__(self, store: SharedStore) -> None:
        self.shared = store
        super().__init__(self.listing)
        self.users = self.shared.users
        self.grants = self.shared.access
        self.catalog = {CITY.city_id: CITY}

    @property
    def listing(self) -> ListingRecord:
        return self.shared.listings[MOD["LISTING"]]

    @listing.setter
    def listing(self, value: ListingRecord) -> None:
        self.shared.listings[value.listing_id] = value


class SharedReads(INTEROP["MemoryReads"]):
    def get(self, listing_id: ListingKey) -> ListingRecord | None:
        return self.store.shared.listings.get(listing_id)

    async def list_owner_listings(
        self, owner_user_id: object, *, status: object, limit: int, offset: int
    ) -> tuple[object, ...]:
        ordered = sorted(
            (
                listing
                for listing in self.store.shared.listings.values()
                if listing.owner_user_id == owner_user_id
                and (status is None or listing.status is status)
            ),
            key=lambda listing: (listing.draft.created_at, listing.listing_id.value),
            reverse=True,
        )
        return tuple(
            INTEROP["READS"]["OwnerListingSummary"](
                **INTEROP["projection"](listing),
                title=listing.draft.title,
                is_ready_for_submission=listing.draft.is_ready_for_submission,
                created_at=listing.draft.created_at,
            )
            for listing in ordered[offset : offset + limit + 1]
        )


class Capture(httpx.ASGITransport):
    def __init__(self, app: FastAPI) -> None:
        super().__init__(app=app)
        self.edits = []
        self.requests = []
        self.lose = False
        self.before_edit: Callable[[], Awaitable[None]] | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(
            (
                request.method,
                request.url.path,
                dict(request.url.params),
                request.content,
            )
        )
        edit = request.method == "PATCH" and "/drafts/" not in request.url.path
        if edit and self.before_edit:
            await self.before_edit()
        response = await super().handle_async_request(request)
        assert (
            response.headers["X-Correlation-Id"] == request.headers["X-Correlation-Id"]
        )
        if edit:
            self.edits.append(
                (response.status_code, json.loads(await response.aread()))
            )
            if self.lose:
                await response.aclose()
                raise httpx.ReadTimeout("Lost PATCH response", request=request)
        return response


class EditJourney:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, status: str) -> None:
        self.scenario = scenario = MOD["Scenario"]()
        MOD["seed_command_listing"](
            scenario,
            {"inactive": "approved", "restricted": "approved"}.get(status, status),
        )
        for key, user in scenario.store.users.items():
            scenario.store.users[key] = CORE["registered"](
                user.telegram_identity, user.user_id
            )
        self.lifecycle = LifecycleStore(scenario.store)
        if status in {"inactive", "restricted"}:
            self.lifecycle.listing = replace(
                scenario.store.listings[MOD["LISTING"]],
                is_active=False,
                is_restricted=status == "restricted",
            )
        self.reads = SharedReads(self.lifecycle)
        self.storage = GATEWAY["AuditedStorage"]()
        self.transport = Capture(self.app())
        self.chat = chat = GATEWAY["SubmissionChat"]()
        actor = scenario.owner
        chat.sender["id"] = chat.chat["id"] = actor
        settings = GATEWAY["SETTINGS"]
        settings = replace(
            settings, marketplace=replace(settings.marketplace, service_token=TOKEN)
        )
        monkeypatch.setattr(
            "telegram_gateway.bot.app.create_fsm_storage", lambda *_: self.storage
        )
        self.sent = []
        chat.session.side_effect = lambda _bot, method, **_: self.sent.append(method)
        client = settings.marketplace
        self.runtime = create_gateway_runtime(
            settings,
            bot=chat.bot,
            redis=MagicMock(spec=Redis),
            identity_client=HttpIdentityGatewayClient(client, transport=self.transport),
            draft_client=HttpListingDraftGatewayClient(
                client, transport=self.transport
            ),
            submission_client=HttpListingSubmissionGatewayClient(
                client, transport=self.transport
            ),
            listing_lifecycle_client=HttpListingLifecycleGatewayClient(
                client, transport=self.transport
            ),
        )
        chat.dispatcher = self.runtime.dispatcher
        chat.state = chat.dispatcher.fsm.get_context(
            bot=chat.bot, chat_id=actor, user_id=actor
        )

    @property
    def listing(self) -> ListingRecord:
        return self.lifecycle.listing

    @property
    def path(self) -> str:
        return f"{BASE}/{self.listing.listing_id.value}"

    def draft_uow(self) -> Mock:
        listings = self.scenario.store.listings
        staged = {}
        uow = create_autospec(DRAFTS["ListingDraftUnitOfWork"], instance=True)
        uow.__aenter__.return_value = uow
        uow.identities = AsyncMock()
        uow.identities.get_by_telegram_user_id.side_effect = (
            self.scenario.store.users.get
        )
        uow.cities = CATALOG
        uow.drafts = draft = AsyncMock()
        draft.get_by_id.side_effect = lambda key: (
            listings[key].draft
            if key in listings and listings[key].status is Status.DRAFT
            else None
        )
        draft.list_by_owner.side_effect = lambda owner: tuple(
            listing.draft
            for listing in listings.values()
            if listing.owner_user_id == owner and listing.status is Status.DRAFT
        )
        draft.add.side_effect = draft.save.side_effect = lambda item: staged.update(
            {item.listing_id: MOD["ModerationListing"](item)}
        )
        uow.commit.side_effect = lambda: listings.update(staged)
        return uow

    def read_uow(self) -> Mock:
        uow = create_autospec(INTEROP["READS"]["ListingReadUnitOfWork"], instance=True)
        uow.__aenter__.return_value = uow
        uow.identities = AsyncMock()
        uow.identities.get_by_telegram_user_id.side_effect = (
            self.scenario.store.users.get
        )
        uow.reads = self.reads
        return uow

    def app(self) -> FastAPI:
        scenario, now = self.scenario, MOD["NOW"]
        limiter = MOD["PreventiveRateLimitService"](scenario.rate_store)
        return MOD["create_app"](
            settings=MOD["MarketplaceHttpSettings"](TOKEN, CORE["VERSIONS"]),
            identity_service=MOD["IdentityService"](
                scenario.identity_uow,
                user_id_factory=lambda: MOD["UserId"](uuid4()),
                clock=lambda: now,
                rate_limiter=limiter,
            ),
            uow_factory=scenario.identity_uow,
            readiness_check=AsyncMock(),
            listing_uow_factory=self.draft_uow,
            listing_draft_service=DRAFT_CORE["ListingDraftService"](
                self.draft_uow,
                clock=lambda: now,
                listing_id_factory=lambda: MOD["ListingId"](uuid4()),
            ),
            listing_read_service=INTEROP["READS"]["ListingReadService"](self.read_uow),
            submission_service=MOD["ListingSubmissionService"](
                scenario.submission_uow,
                clock=lambda: now,
                submission_id_factory=lambda: MOD["SubmissionId"](uuid4()),
                rate_limiter=limiter,
            ),
            moderation_service=MOD["ListingModerationService"](
                partial(MOD["moderation_adapters"]["MemoryUnitOfWork"], scenario.store),
                clock=lambda: now,
                decision_id_factory=lambda: MOD["ModerationDecisionId"](uuid4()),
            ),
            lifecycle_service=CORE["ListingLifecycleService"](
                partial(CORE["MemoryUnitOfWork"], self.lifecycle),
                clock=lambda: now,
                audit_id_factory=self.lifecycle.next_audit_id,
            ),
        )

    async def menu(self) -> None:
        await self.chat.click(token=f"olst:open:{self.listing.listing_id.value.hex}")
        await self.chat.click(label="Редактировать")

    async def edit(self, field: str) -> None:
        await self.menu()
        await self.chat.click(token=self.button("ef", field))

    def button(self, *parts: str) -> str:
        prefix = ":".join(("olst", *parts)) + ":"
        return next(raw for raw in self.chat.buttons.values() if raw.startswith(prefix))

    async def assert_cleared(self) -> None:
        assert await self.chat.state.get_state() is None
        assert await self.chat.state.get_data() == {}

    async def submit(self) -> None:
        previous = set(self.scenario.store.submissions)
        await self.chat.click(label="Отправить на модерацию")
        await self.chat.click(label="Подтвердить")
        listing = self.listing
        assert (
            listing.status is Status.PENDING_MODERATION
            and not listing.is_public_eligible
        )
        assert listing.active_submission_id not in previous
        assert not self.scenario.store.submissions[
            listing.active_submission_id
        ].is_public
        await self.assert_cleared()


@pytest.fixture
async def journey(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> AsyncIterator[EditJourney]:
    journey = EditJourney(monkeypatch, request.param)
    try:
        yield journey
    finally:
        await journey.runtime.aclose()


@pytest.mark.parametrize(
    "journey", ["approved", "inactive", "restricted"], indirect=True
)
async def test_approval_preserved_or_invalidated_by_authoritative_result(
    journey: EditJourney,
) -> None:
    chat = journey.chat
    original = journey.listing
    await journey.edit("contact")
    await chat.click(label="Через бота и напрямую")
    await chat.click(token=journey.button("ec", "flag"))
    await chat.click(label="Сохранить")
    await journey.edit("title")
    await chat.feed(text=f"  {original.draft.title}  ")
    for code, result in journey.transport.edits:
        assert (
            code == 200
            and result["is_material_change"] is result["approval_invalidated"] is False
        )
        assert result["listing"]["status"] == "APPROVED"
        assert result["listing"]["is_public_eligible"] is original.is_public_eligible
    assert (
        len(journey.transport.edits) == 2 and journey.listing.status is Status.APPROVED
    )
    await journey.edit("title")
    await chat.feed(text="Revised camera kit")
    code, result = journey.transport.edits[-1]
    assert (
        code == 200
        and result["is_material_change"] is result["approval_invalidated"] is True
    )
    assert "Одобрение утрачено" in chat.reply.text
    assert (
        journey.listing.status is Status.DRAFT
        and not journey.listing.is_public_eligible
    )
    assert journey.listing.is_restricted is original.is_restricted
    assert result["listing"]["is_restricted"] is original.is_restricted
    await chat.click(label="К объявлению")
    if original.is_public_eligible:
        await journey.submit()


@pytest.mark.parametrize("journey", ["approved"], indirect=True)
async def test_required_field_clear_blocks_submission_until_restored(
    journey: EditJourney,
) -> None:
    chat = journey.chat
    await journey.menu()
    await chat.click(token=journey.button("clr", "desc"))
    await chat.click(label="К объявлению")
    assert journey.listing.draft.description is None
    assert "Отправить на модерацию" not in chat.buttons
    await chat.click(token=f"olst:act:submit:{journey.listing.listing_id.value.hex}")
    assert "Подтвердить" not in chat.buttons
    await journey.edit("desc")
    await chat.feed(text="Restored description")
    await chat.click(label="К объявлению")
    await journey.submit()


@pytest.mark.parametrize("journey", ["rejected"], indirect=True)
async def test_rejected_receives_new_submission_after_edit(
    journey: EditJourney,
) -> None:
    await journey.edit("title")
    await journey.chat.feed(text="Corrected camera kit")
    assert journey.listing.status is Status.DRAFT
    await journey.chat.click(label="К объявлению")
    await journey.submit()


@pytest.mark.parametrize("journey", ["draft"], indirect=True)
async def test_marketplace_conflict_after_eligibility_read(
    journey: EditJourney,
) -> None:
    chat = journey.chat
    await journey.menu()

    async def submit_between_read_and_patch() -> None:
        await journey.assert_cleared()
        scenario = journey.scenario
        service = MOD["ListingSubmissionService"](
            scenario.submission_uow,
            clock=lambda: MOD["NOW"],
            submission_id_factory=lambda: MOD["SubmissionId"](uuid4()),
            rate_limiter=MOD["PreventiveRateLimitService"](scenario.rate_store),
        )
        await service.submit_listing(
            actor=scenario.store.users[
                MOD["TelegramUserId"](scenario.owner)
            ].telegram_identity,
            listing_id=journey.listing.listing_id,
            required_versions=CORE["VERSIONS"],
        )

    journey.transport.before_edit = submit_between_read_and_patch
    await chat.click(token=journey.button("clr", "desc"))
    [(code, result)] = journey.transport.edits
    assert code == 409 and result["error"]["code"] == "CONFLICT"
    assert journey.lifecycle.commit_count == 0 and journey.lifecycle.operations == []
    assert journey.scenario.store.commits == 1
    assert journey.listing.draft.description == "Camera and lens"
    assert "Объявление изменилось" in chat.reply.text
    await journey.assert_cleared()


@pytest.mark.parametrize("journey", ["approved"], indirect=True)
@pytest.mark.parametrize("lost", [False, True])
async def test_duplicate_and_lost_response_clear(
    journey: EditJourney, lost: bool
) -> None:
    chat = journey.chat
    await journey.menu()
    raw = journey.button("clr", "desc")
    journey.transport.lose = lost
    paused, release = asyncio.Event(), asyncio.Event()

    async def hold_first_patch() -> None:
        await journey.assert_cleared()
        paused.set()
        await release.wait()

    journey.transport.before_edit = hold_first_patch
    journey.sent.clear()
    first = asyncio.create_task(chat.feed(callback=raw))
    ready = asyncio.create_task(paused.wait())
    try:
        done, _ = await asyncio.wait(
            (first, ready), return_when=asyncio.FIRST_COMPLETED
        )
        if first in done:
            await first
            pytest.fail("The clear callback did not reach Marketplace")
        duplicate = asyncio.create_task(chat.feed(callback=raw))
        await asyncio.sleep(0)
    finally:
        release.set()
        ready.cancel()
    await asyncio.gather(first, duplicate)
    assert journey.lifecycle.commit_count == 1 and len(journey.transport.edits) == 1
    assert [
        call.text for call in journey.sent if isinstance(call, AnswerCallbackQuery)
    ] == [None, OWNER["STALE"]]
    [reply] = [call.text for call in journey.sent if isinstance(call, SendMessage)]
    assert (
        "Не удалось подтвердить результат действия" if lost else "Одобрение утрачено"
    ) in reply
    assert journey.listing.draft.description is None
    await journey.assert_cleared()
    requests, writes = list(journey.transport.requests), list(journey.storage.writes)
    assert await chat.click(token=raw) == OWNER["STALE"]
    assert journey.transport.requests == requests and journey.storage.writes == writes


@pytest.mark.parametrize("journey", ["draft"], indirect=True)
async def test_city_gps_stays_inside_marketplace_request(
    journey: EditJourney, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="telegram_gateway")
    chat = journey.chat
    await journey.edit("loc")
    await chat.feed(text="Киров")
    await chat.click(token=journey.button("ec", "c"))
    await chat.feed(location={"latitude": 55.75123349, "longitude": 37.61234591})
    assert (
        "GET",
        "/api/v1/discovery/cities",
        {"country_code": "RU", "query": "Киров"},
        b"",
    ) in journey.transport.requests
    location = journey.listing.draft.location
    assert location and location.coordinates
    point = location.coordinates
    assert (point.latitude, point.longitude) == (
        Decimal("55.751233"),
        Decimal("37.612346"),
    )
    visible = repr(
        [call.text for call in journey.sent if isinstance(call, SendMessage)]
    )
    keyboard = repr(
        [call.reply_markup for call in journey.sent if isinstance(call, SendMessage)]
    )
    audit = repr(journey.storage.writes)
    for secret in ("55.751233", "37.612346", TOKEN, "Bearer", chat.bot.token):
        assert secret not in visible + keyboard + audit + caplog.text
    tokens = {
        entry["token"]
        for entry in journey.storage.writes
        if isinstance(entry, dict) and "token" in entry
    }
    for token in tokens:
        assert token not in visible + caplog.text + repr(journey.transport.requests)
    await journey.assert_cleared()


@pytest.mark.parametrize("journey", ["draft"], indirect=True)
async def test_runtime_keeps_legacy_draft_creation_and_owner_back(
    journey: EditJourney,
) -> None:
    chat = journey.chat
    await chat.click(token="nav:my_listings")
    await chat.click(token="drf:act:create_draft")
    await chat.feed(text="Another listing")
    assert any(
        listing.draft.title == "Another listing"
        for listing in journey.scenario.store.listings.values()
    )
    await chat.click(token="drf:act:back_to_drafts")
    assert "[Черновик] Another listing" in chat.buttons
    await journey.assert_cleared()
