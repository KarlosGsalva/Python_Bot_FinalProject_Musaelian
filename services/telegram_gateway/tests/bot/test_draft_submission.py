"""Token-bound draft submission through the Telegram dispatcher."""

import re
from collections.abc import Mapping
from dataclasses import replace
from html import escape
from pathlib import Path
from runpy import run_path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from aiogram.fsm.state import State
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from redis.asyncio import Redis

from telegram_gateway.bot.app import create_gateway_runtime
from telegram_gateway.bot.draft_handlers import create_draft_router
from telegram_gateway.bot.entry_handlers import create_entry_router
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import (
    GatewayContractError,
    GatewayEntryResponse,
    GatewayRegistrationState,
    GatewayUserSummary,
)
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.listings import draft_contract as dto
from telegram_gateway.listings.application.drafts import ListingDraftInteractionService
from telegram_gateway.listings.domain.draft_navigation import DraftAction as Action
from telegram_gateway.listings.infrastructure.draft_client import (
    HttpListingDraftGatewayClient,
)

pytestmark = pytest.mark.anyio
fixtures = run_path(str(Path(__file__).with_name("test_draft_handlers.py")))
LISTING = fixtures["LISTING"]
ACTOR, OWNER, TITLE, TRACE = (
    fixtures[name] for name in ("ACTOR", "OWNER", "TITLE", "TRACE")
)
SETTINGS = fixtures["SETTINGS"]
OTHER = UUID(int=99)
SUBMIT = Action.SUBMIT_FOR_MODERATION.value
CONFIRM = "Подтвердить отправку"
CANCEL = "Отменить"
STALE = "Эта кнопка устарела или недоступна."
UNAVAILABLE = "Эта кнопка недоступна."
CONFIRMING = "DraftStates:confirming_submission"
CLEARED = (None, {})


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class SubmissionChat(fixtures["Chat"]):
    port: AsyncMock
    submissions: AsyncMock


@pytest.fixture
def chat() -> SubmissionChat:
    chat = SubmissionChat()
    chat.port = AsyncMock(spec=dto.ListingDraftGatewayPort)
    chat.port.get_own_draft.side_effect = lambda _actor, key, **_: ready(key)
    chat.submissions = AsyncMock(spec=dto.ListingSubmissionGatewayPort)
    chat.submissions.submit_draft.side_effect = lambda _actor, key, **_: (
        dto.GatewaySubmissionStatus(
            key, dto.GatewaySubmissionState.PENDING_MODERATION, is_public=False
        )
    )
    chat.identity = AsyncMock()
    chat.identity.enter.return_value = GatewayEntryResponse(
        GatewayRegistrationState.REGISTERED_CURRENT,
        GatewayUserSummary(OWNER, "Владелец"),
    )
    entry = EntryInteractionService(chat.identity)
    service = ListingDraftInteractionService(
        chat.port, submission_port=chat.submissions
    )
    chat.dispatcher.include_router(create_draft_router(service, entry))
    chat.dispatcher.include_router(create_entry_router(entry, SETTINGS))
    return chat


def ready(listing_id: UUID = LISTING) -> dto.Draft:
    return dto.Draft(listing_id, OWNER, TITLE, is_ready_for_submission=True)


async def snapshot(chat: SubmissionChat) -> tuple[str | None, dict[str, object]]:
    return await chat.state.get_state(), await chat.state.get_data()


def submit_button(listing_id: UUID = LISTING) -> str:
    return f"drf:act:submit:{listing_id.hex}"


async def prompt_for(
    chat: SubmissionChat, listing_id: UUID = LISTING
) -> tuple[str, str]:
    assert await chat.click(token=submit_button(listing_id)) is None
    confirm, cancel = chat.buttons[CONFIRM], chat.buttons[CANCEL]
    token = confirm.removeprefix("drf:sub:ok:")
    assert re.fullmatch(r"[a-f0-9]{16}", token)
    assert cancel == f"drf:sub:no:{token}"
    assert len(confirm.encode()) == len(cancel.encode()) == 27
    assert await snapshot(chat) == (
        CONFIRMING,
        {"listing_id": listing_id.hex, "submit_token": token},
    )
    return confirm, cancel


async def test_ready_draft_prompts_after_fresh_read(chat: SubmissionChat) -> None:
    await chat.click(token=f"drf:open:{LISTING.hex}")
    assert chat.buttons[SUBMIT] == submit_button()
    assert len(chat.buttons[SUBMIT].encode()) == 47
    await chat.state.set_data({"leftover": "old data"})
    await prompt_for(chat)
    assert escape(TITLE) in chat.reply.text and TITLE not in chat.reply.text
    assert "недоступно публично до одобрения" in chat.reply.text
    assert "нельзя редактировать" in chat.reply.text
    assert chat.port.get_own_draft.await_count == 2
    chat.port.get_own_draft.assert_awaited_with(ACTOR, LISTING, correlation_id=TRACE)
    chat.submissions.submit_draft.assert_not_awaited()


@pytest.mark.parametrize("missing", [False, True])
async def test_stale_submit_entry_renders_authoritative_read(
    chat: SubmissionChat, missing: bool
) -> None:
    await chat.click(token=f"drf:open:{LISTING.hex}")
    token = chat.buttons[SUBMIT]
    incomplete = dto.Draft(LISTING, OWNER, TITLE, missing_submission_fields=("price",))
    chat.port.get_own_draft.side_effect = (
        GatewayContractError(Code.NOT_FOUND) if missing else None
    )
    chat.port.get_own_draft.return_value = incomplete
    await chat.click(token=token)
    assert (
        "Черновик недоступен" if missing else "Для отправки заполните поля"
    ) in chat.reply.text
    assert chat.buttons.keys().isdisjoint({SUBMIT, CONFIRM, CANCEL})
    assert await snapshot(chat) == CLEARED
    chat.submissions.submit_draft.assert_not_awaited()


@pytest.mark.parametrize(
    "next_listing", [LISTING, OTHER], ids=["restart-same-draft", "different-draft"]
)
async def test_old_tokens_preserve_the_new_confirmation(
    chat: SubmissionChat, next_listing: UUID
) -> None:
    old_confirm, old_cancel = await prompt_for(chat)
    await chat.click(token=old_cancel)
    chat.port.get_own_draft.assert_awaited_with(ACTOR, LISTING, correlation_id=TRACE)
    assert chat.buttons[SUBMIT] == submit_button()
    assert await snapshot(chat) == CLEARED
    new_confirm, new_cancel = await prompt_for(chat, next_listing)
    assert new_confirm != old_confirm and new_cancel != old_cancel
    active = await snapshot(chat)
    chat.port.reset_mock()
    for token in (old_confirm, old_cancel):
        assert await chat.click(token=token) == STALE
        assert await snapshot(chat) == active
    assert not chat.port.mock_calls
    chat.submissions.submit_draft.assert_not_awaited()


@pytest.mark.parametrize("exit_by", ["cancel", "start", "ttl", "edit", "back"])
async def test_confirmation_after_exit_is_stale(
    chat: SubmissionChat, exit_by: str
) -> None:
    confirm, cancel = await prompt_for(chat)
    if exit_by in ("cancel", "edit"):
        await chat.click(token=cancel)
        if exit_by == "edit":
            await chat.click(label=Action.EDIT_TITLE.value)
    elif exit_by == "start":
        await chat.feed(text="/start")
    elif exit_by == "back":
        await chat.click(token="drf:act:back_to_drafts")
    else:
        await chat.state.clear()
    active = await snapshot(chat)
    if exit_by != "edit":
        assert active == CLEARED
    chat.port.reset_mock()
    for token in (confirm, cancel):
        assert await chat.click(token=token) == STALE
        assert await snapshot(chat) == active
    assert not chat.port.mock_calls
    chat.submissions.submit_draft.assert_not_awaited()


@pytest.mark.parametrize(
    "field,bad_value",
    [
        ("submit_token", None),
        ("submit_token", "X" * 16),
        ("submit_token", 1),
        ("listing_id", None),
        ("listing_id", "G" * 32),
        ("listing_id", str(UUID(int=12))),
        ("listing_id", 1),
    ],
)
async def test_corrupted_current_confirmation_clears_safely(
    chat: SubmissionChat, field: str, bad_value: object
) -> None:
    confirm, _ = await prompt_for(chat)
    data = await chat.state.get_data()
    if bad_value is None:
        del data[field]
    else:
        data[field] = bad_value
    await chat.state.set_data(data)
    chat.port.reset_mock()
    assert await chat.click(token=confirm) is None
    assert await snapshot(chat) == CLEARED
    assert "истёк" in chat.reply.text and Action.BACK_TO_DRAFTS.value in chat.buttons
    assert not chat.port.mock_calls
    chat.submissions.submit_draft.assert_not_awaited()


@pytest.mark.parametrize(
    "token",
    [
        "drf:sub",
        "drf:sub:",
        "drf:sub:ok:",
        "drf:sub:yes:1234567890abcdef",
        "drf:sub:ok:" + "A" * 16,
        "drf:sub:no:" + "0" * 15,
        "drf:sub:ok:" + "0" * 16 + ":extra",
        "drf:sub:no:" + "0" * 16 + "\n",
    ],
)
async def test_malformed_callbacks_preserve_active_state(
    chat: SubmissionChat, token: str
) -> None:
    await prompt_for(chat)
    active = await snapshot(chat)
    chat.port.reset_mock()
    assert await chat.click(token=token) == UNAVAILABLE
    assert await snapshot(chat) == active
    assert not chat.port.mock_calls
    chat.submissions.submit_draft.assert_not_awaited()


async def test_edit_prevents_new_confirmation(chat: SubmissionChat) -> None:
    await chat.click(token=f"drf:open:{LISTING.hex}")
    await chat.click(label=Action.EDIT_TITLE.value)
    active = await snapshot(chat)
    chat.port.reset_mock()
    assert await chat.click(token=submit_button()) == UNAVAILABLE
    assert await snapshot(chat) == active
    assert not chat.port.mock_calls


@pytest.mark.parametrize("clear_fails", [False, True])
async def test_clear_finishes_before_mutation(
    chat: SubmissionChat, clear_fails: bool
) -> None:
    confirm, _ = await prompt_for(chat)
    storage = chat.dispatcher.storage
    original = storage.set_data
    finished = False

    async def write(key: StorageKey, data: dict[str, object]) -> None:
        nonlocal finished
        assert data == {}
        if clear_fails:
            raise OSError("FSM data could not be cleared")
        await original(key, data)
        finished = True

    async def submit(*_: object, **kwargs: object) -> dto.GatewaySubmissionStatus:
        assert finished and await snapshot(chat) == CLEARED
        assert kwargs == {"correlation_id": TRACE}
        return dto.GatewaySubmissionStatus(
            LISTING, dto.GatewaySubmissionState.PENDING_MODERATION, False
        )

    chat.submissions.submit_draft.side_effect = submit
    with patch.object(storage, "set_data", side_effect=write):
        if clear_fails:
            with pytest.raises(OSError):
                await chat.click(token=confirm)
            chat.submissions.submit_draft.assert_not_awaited()
        else:
            await chat.click(token=confirm)
            assert "Объявление на модерации" in chat.reply.text
            assert "недоступно публично" in chat.reply.text
            chat.submissions.submit_draft.assert_awaited_once_with(
                ACTOR, LISTING, correlation_id=TRACE
            )
    assert await chat.click(token=confirm) == STALE


@pytest.mark.parametrize(
    "code,text",
    [
        (Code.VALIDATION_ERROR, "обязательные поля"),
        (Code.CONFLICT, "изменился"),
        (Code.NOT_FOUND, "недоступен для отправки"),
        (Code.RATE_LIMITED, "Слишком много попыток"),
        (Code.UNAVAILABLE, "Не удалось подтвердить результат"),
        (Code.INVALID_RESPONSE, "Не удалось подтвердить результат"),
    ],
)
async def test_confirmation_errors_clear_state_without_replay(
    chat: SubmissionChat, code: Code, text: str
) -> None:
    confirm, _ = await prompt_for(chat)
    chat.submissions.submit_draft.side_effect = GatewayContractError(code)
    await chat.click(token=confirm)
    assert text in chat.reply.text
    assert Action.RETRY.value not in chat.buttons
    if code in (Code.UNAVAILABLE, Code.INVALID_RESPONSE):
        assert "Статус объявления мог измениться" in chat.reply.text
        assert "проверьте позже" in chat.reply.text
        assert "отсутств" not in chat.reply.text
    assert await snapshot(chat) == CLEARED
    assert await chat.click(token=confirm) == STALE
    chat.submissions.submit_draft.assert_awaited_once()


@pytest.mark.parametrize("context", ["private", "group", "bot"])
async def test_untrusted_or_stray_updates_do_not_change_confirmation(
    chat: SubmissionChat, context: str
) -> None:
    confirm, _ = await prompt_for(chat)
    active = await snapshot(chat)
    chat.port.reset_mock()
    if context == "group":
        chat.chat["type"] = "group"
    elif context == "bot":
        chat.sender["is_bot"] = True
    if context != "private":
        await chat.feed(callback=confirm)
        chat.session.assert_not_awaited()
        await chat.feed(text="/start")
        chat.session.assert_not_awaited()
    for content in (
        {"text": "Лишний текст"},
        {"location": fixtures["COORDS"]},
        {
            "photo": [
                {"file_id": "id", "file_unique_id": "unique", "width": 1, "height": 1}
            ]
        },
    ):
        await chat.feed(**content)
        chat.session.assert_not_awaited()
        assert await snapshot(chat) == active
    assert not chat.port.mock_calls
    chat.submissions.submit_draft.assert_not_awaited()


class AuditedStorage(MemoryStorage):
    def __init__(self) -> None:
        super().__init__()
        self.writes: list[object] = []

    async def set_data(self, key: StorageKey, data: Mapping[str, Any]) -> None:
        self.writes.append(dict(data))
        await super().set_data(key, data)

    async def set_state(
        self, key: StorageKey, state: str | State | None = None
    ) -> None:
        self.writes.append(state.state if isinstance(state, State) else state)
        await super().set_state(key, state)


@pytest.mark.parametrize(
    "case,status,text",
    [
        ("ready", 201, "недоступно публично до одобрения"),
        ("lost", 201, "Не удалось подтвердить результат"),
        ("limited", 429, "Слишком много попыток"),
    ],
)
async def test_real_gateway_runtime_submission(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    case: str,
    status: int,
    text: str,
) -> None:
    from telegram_gateway.listings.infrastructure.submission_client import (
        HttpListingSubmissionGatewayClient,
    )

    tests = Path(__file__).parents[1]
    wire = run_path(str(tests / "listings/test_submission_client.py"))
    marketplace, scenario, app = await wire["marketplace_submission"](case)
    transport = wire["RecordingTransport"](app, lose_submission_response=case == "lost")
    settings = replace(
        SETTINGS,
        marketplace=replace(SETTINGS.marketplace, service_token=marketplace["TOKEN"]),
    )
    listing_key = marketplace["LISTING"]
    listing_id = listing_key.value
    chat = SubmissionChat()
    chat.sender["id"] = scenario.owner
    chat.chat["id"] = scenario.owner
    storage = AuditedStorage()
    monkeypatch.setattr(
        "telegram_gateway.bot.app.create_fsm_storage", lambda *_: storage
    )
    traces = iter(("rt-open", "rt-prompt", "rt-confirm", "rt-repeat"))
    monkeypatch.setattr(
        "telegram_gateway.logging.new_correlation_id", lambda: next(traces)
    )
    runtime = create_gateway_runtime(
        settings,
        bot=chat.bot,
        redis=MagicMock(spec=Redis),
        draft_client=HttpListingDraftGatewayClient(
            settings.marketplace, transport=transport
        ),
        submission_client=HttpListingSubmissionGatewayClient(
            settings.marketplace, transport=transport
        ),
    )
    chat.dispatcher = runtime.dispatcher
    chat.state = runtime.dispatcher.fsm.get_context(
        bot=runtime.bot, user_id=scenario.owner, chat_id=scenario.owner
    )
    sent = []
    caplog.set_level("INFO", logger="telegram_gateway")
    chat.session.side_effect = lambda _bot, method, **_: sent.append(method)
    try:
        await chat.click(token=f"drf:open:{listing_id.hex}")
        assert chat.buttons[SUBMIT] == submit_button(listing_id)
        confirm, _ = await prompt_for(chat, listing_id)
        await chat.click(token=confirm)
        assert text in chat.reply.text and Action.RETRY.value not in chat.buttons
        if case == "lost":
            assert "Статус объявления мог измениться" in chat.reply.text
            assert "отсутств" not in chat.reply.text
        assert await snapshot(chat) == CLEARED
        assert storage.writes[-2:] == [None, {}]
        writes = storage.writes.copy()
        assert await chat.click(token=confirm) == STALE
        assert await snapshot(chat) == CLEARED
        assert storage.writes == writes
    finally:
        await runtime.aclose()

    assert transport.requests == [
        ("GET", f"/api/v1/listings/drafts/{listing_id}", "rt-open", 200),
        ("GET", f"/api/v1/listings/drafts/{listing_id}", "rt-prompt", 200),
        ("POST", marketplace["submission_path"](), "rt-confirm", status),
    ]
    listing = scenario.store.listings[listing_key]
    assert listing.is_public_eligible is False
    if case == "limited":
        assert listing.status.value == "DRAFT"
        assert not scenario.store.submissions and scenario.store.commits == 0
    else:
        assert listing.status.value == "PENDING_MODERATION"
        [submission] = scenario.store.submissions.values()
        assert submission.status.value == "PENDING" and submission.is_public is False
        assert scenario.store.commits == 1
    token = confirm.split(":")[-1]
    assert [data for data in writes if isinstance(data, dict) and data] == [
        {"listing_id": listing_id.hex, "submit_token": token}
    ]
    for secret in (
        marketplace["LATITUDE"],
        marketplace["LONGITUDE"],
        settings.bot_token,
        settings.marketplace.service_token,
    ):
        assert all(
            secret not in output for output in (str(sent), str(writes), caplog.text)
        )
    assert token not in caplog.text
