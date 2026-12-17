"""Administrative listing callback and dispatcher behavior."""

import logging
from collections.abc import AsyncIterator, Generator
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import InlineKeyboardMarkup, Message, Update

from telegram_gateway.bot.admin_listings_handlers import (
    create_admin_listings_router,
)
from telegram_gateway.bot.admin_listings_rendering import (
    ask_listing_id,
    parse_callback,
    show_detail,
    show_read_error,
)
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import (
    GatewayAdminPermission as Permission,
)
from telegram_gateway.identity.contract import (
    GatewayContractError,
    GatewayEntryResponse,
    GatewayTelegramActor,
    GatewayUserSummary,
    IdentityGatewayPort,
)
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import (
    GatewayRegistrationState as Registration,
)
from telegram_gateway.listings import lifecycle_labels as labels
from telegram_gateway.listings.application.lifecycle import (
    ListingLifecycleInteractionService,
)
from telegram_gateway.listings.domain import lifecycle_navigation as nav
from telegram_gateway.listings.lifecycle_contract import ListingLifecycleGatewayPort
from telegram_gateway.listings.moderation_responses import (
    GatewayListingStatus as Status,
)
from telegram_gateway.listings.moderation_responses import (
    GatewayModerationListingState as State,
)
from telegram_gateway.listings.read_contract import ListingReadGatewayPort
from telegram_gateway.logging import bind_correlation_id, reset_correlation_id

LISTING_ID = "0123456789abcdef0123456789abcdef"
TOKEN = "0123456789abcdef"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("alst:lookup", ["lookup"]),
        ("alst:menu", ["menu"]),
        (f"alst:open:{LISTING_ID}", ["open", LISTING_ID]),
        (f"alst:can:{TOKEN}", ["can", TOKEN]),
        ("alst:open:" + "0" * 32, ["open", "0" * 32]),
        ("alst:can:" + "f" * 16, ["can", "f" * 16]),
    ],
)
def test_parse_valid_callback(raw: str, expected: list[str]) -> None:
    assert parse_callback(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "alst",
        "alst:",
        "alst:unknown",
        "ALST:lookup",
        "alst:LOOKUP",
        "alst:lookup:",
        "alst:lookup\n",
        " alst:lookup",
        "alst:menu:extra",
        "alst:open:",
        f"alst:open:{LISTING_ID[:-1]}",
        f"alst:open:{LISTING_ID}0",
        f"alst:open:{LISTING_ID.upper()}",
        "alst:open:" + "g" * 32,
        f"alst:open:{LISTING_ID}:extra",
        "alst:can:",
        f"alst:can:{TOKEN[:-1]}",
        f"alst:can:{TOKEN}0",
        f"alst:can:{TOKEN.upper()}",
        "alst:can:" + "g" * 16,
        f"alst:act:unpublish:{LISTING_ID}",
        f"alst:act:restrict:{LISTING_ID}",
        f"alst:act:unrestrict:{LISTING_ID}",
        f"alst:cfm:ok:{TOKEN}",
        f"alst:cfm:no:{TOKEN}",
        f"olst:open:{LISTING_ID}",
        "alst:" + "a" * 60,
        "alst:" + "é" * 30,
        "alst:\ud800",
    ],
)
def test_parse_invalid_callback(raw: str) -> None:
    assert parse_callback(raw) is None


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("safety_entry", "expected"),
    [
        (
            False,
            "Введите идентификатор объявления в формате UUID.",
        ),
        (
            True,
            "Раздел жалоб на нарушения безопасности пока не подключён. "
            "Сейчас здесь доступно управление объявлением по идентификатору.\n"
            "Введите идентификатор объявления в формате UUID.",
        ),
    ],
)
async def test_lookup_prompt(safety_entry: bool, expected: str) -> None:
    message = MagicMock(spec=Message)
    answer = AsyncMock()
    message.answer = answer

    await ask_listing_id(message, TOKEN, safety_entry=safety_entry)

    answer.assert_awaited_once()
    assert answer.await_args is not None

    text = answer.await_args.args[0]
    markup = answer.await_args.kwargs["reply_markup"]

    assert text == expected
    assert TOKEN not in text
    assert len(markup.inline_keyboard) == 1
    assert len(markup.inline_keyboard[0]) == 1

    button = markup.inline_keyboard[0][0]
    assert button.text == "Отмена"
    assert button.callback_data == f"alst:can:{TOKEN}"
    assert len(button.callback_data.encode("utf-8")) <= 64


def make_listing_state(
    status: Status = Status.APPROVED,
    *,
    active: bool = True,
    restricted: bool = False,
) -> State:
    return State(
        listing_id=UUID(LISTING_ID),
        owner_user_id=UUID(int=42),
        status=status,
        content_version=3,
        approved_content_version=3 if status is Status.APPROVED else None,
        is_active=active,
        is_restricted=restricted,
        is_public_eligible=active and not restricted,
        active_submission_id=(
            UUID(int=43) if status is Status.PENDING_MODERATION else None
        ),
        updated_at=datetime(2026, 12, 15, tzinfo=UTC),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "active", "restricted", "own", "owner_button"),
    [
        (Status.APPROVED, True, False, False, False),
        (Status.APPROVED, True, False, True, True),
        (Status.APPROVED, True, True, True, True),
        (Status.APPROVED, False, False, True, False),
        (Status.DRAFT, False, False, True, False),
        (Status.PENDING_MODERATION, False, False, True, False),
        (Status.REJECTED, False, False, True, False),
    ],
)
async def test_admin_detail(
    status: Status,
    active: bool,
    restricted: bool,
    own: bool,
    owner_button: bool,
) -> None:
    listing = make_listing_state(status, active=active, restricted=restricted)
    view = nav.admin_actions_view(
        listing,
        can_moderate_listings=True,
        can_handle_safety_reports=False,
        is_own_listing=own,
    )
    assert view.screen is nav.Screen.ADMIN_ACTIONS

    view = replace(view, message=f"{view.message} <b>unsafe & text</b>")

    message = MagicMock(spec=Message)
    answer = AsyncMock()
    message.answer = answer

    await show_detail(message, view, own)

    answer.assert_awaited_once()
    assert answer.await_args is not None

    text = answer.await_args.args[0]
    markup = answer.await_args.kwargs["reply_markup"]

    assert f"Объявление: <code>{listing.listing_id}</code>" in text
    owner = f"Владелец: <code>{listing.owner_user_id}</code>"
    assert owner in text
    assert ("(ваше объявление)" in text) is own
    assert "Версия: 3" in text

    approved = "3" if status is Status.APPROVED else "—"
    assert f"Одобренная версия: {approved}" in text

    assert labels.listing_summary(listing) in text
    assert (labels.ADMIN_OWN_LISTING in text) is owner_button
    assert "&lt;b&gt;unsafe &amp; text&lt;/b&gt;" in text
    assert "<b>unsafe & text</b>" not in text

    buttons = [
        (button.text, button.callback_data)
        for row in markup.inline_keyboard
        for button in row
    ]

    expected = []
    if owner_button:
        expected.append(("Открыть как владелец", f"olst:open:{LISTING_ID}"))
    expected.extend(
        [
            ("Обновить", f"alst:open:{LISTING_ID}"),
            ("Другое объявление", "alst:lookup"),
            ("В главное меню", "alst:menu"),
        ]
    )

    assert buttons == expected
    assert all(len(callback.encode("utf-8")) <= 64 for _, callback in buttons)


READ_FAILURE = "Не удалось загрузить состояние объявления. Попробуйте позже."


def expected_read_error(code: Code) -> str:
    if code in (Code.UNAVAILABLE, Code.INVALID_RESPONSE):
        return READ_FAILURE
    return labels.ERROR_MESSAGES[code]


def assert_read_error_reply(answer: AsyncMock, expected: str) -> None:
    answer.assert_awaited_once()
    assert answer.await_args is not None

    text = answer.await_args.args[0]
    markup = answer.await_args.kwargs["reply_markup"]

    assert text == expected
    assert "Состояние объявления могло измениться" not in text
    assert "Не повторяйте действие" not in text

    buttons = [
        (button.text, button.callback_data)
        for row in markup.inline_keyboard
        for button in row
    ]

    assert buttons == [
        ("Другое объявление", "alst:lookup"),
        ("В главное меню", "alst:menu"),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("code", list(Code))
async def test_read_error(code: Code) -> None:
    message = MagicMock(spec=Message)
    answer = AsyncMock()
    message.answer = answer

    await show_read_error(message, code)

    assert_read_error_reply(answer, expected_read_error(code))


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("screen", "has_listing", "code", "expected_code"),
    [
        (
            nav.Screen.ERROR,
            False,
            Code.FORBIDDEN,
            Code.FORBIDDEN,
        ),
        (
            nav.Screen.ADMIN_ACTIONS,
            False,
            None,
            Code.INVALID_RESPONSE,
        ),
        (
            nav.Screen.OWNER_ACTIONS,
            True,
            None,
            Code.INVALID_RESPONSE,
        ),
    ],
)
async def test_invalid_admin_detail_view(
    screen: nav.Screen,
    has_listing: bool,
    code: Code | None,
    expected_code: Code,
) -> None:
    view = nav.View(
        screen=screen,
        message="<b>unsafe internal message</b>",
        options=(),
        listing_state=(make_listing_state() if has_listing else None),
        error_code=code,
    )

    message = MagicMock(spec=Message)
    answer = AsyncMock()
    message.answer = answer

    await show_detail(message, view, False)

    assert_read_error_reply(answer, expected_read_error(expected_code))


ADMIN_WAITING = "AdminListingStates:waiting_listing_id"
UNRELATED_STATE = "DraftStates:editing"
SAFETY_ENTRY = "nav:admin_handle_safety_reports"
LOOKUP_ENTRY = "alst:lookup"
TRACE = "admin-listings-dispatcher-test"
ACTOR = GatewayTelegramActor(123, "admin")
ADMIN_ID = UUID(int=42)


def admin_identity(
    *permissions: Permission,
    registration: Registration = Registration.REGISTERED_CURRENT,
) -> GatewayEntryResponse:
    user = GatewayUserSummary(
        ADMIN_ID, "Администратор", permissions=frozenset(permissions)
    )
    return GatewayEntryResponse(
        registration,
        None if registration is Registration.UNREGISTERED else user,
    )


class AdminChat:
    def __init__(self) -> None:
        self.session = AsyncMock()
        self.bot = Bot("42:" + "fake_token_" * 3, session=self.session)
        self.storage = MemoryStorage()
        self.dispatcher = Dispatcher(storage=self.storage)
        self.state = self.dispatcher.fsm.get_context(
            bot=self.bot, chat_id=123, user_id=123
        )
        self.identity = AsyncMock(spec=IdentityGatewayPort)
        self.identity.enter.return_value = admin_identity(Permission.MODERATE_LISTINGS)
        self.read = AsyncMock(spec=ListingReadGatewayPort)
        self.read.get_admin_listing_state.return_value = make_listing_state()
        self.lifecycle = AsyncMock(spec=ListingLifecycleGatewayPort)
        self.dispatcher.include_router(
            create_admin_listings_router(
                self.read,
                ListingLifecycleInteractionService(self.lifecycle),
                EntryInteractionService(self.identity),
            )
        )
        self.sender = {
            "id": 123,
            "first_name": "Администратор",
            "username": "admin",
            "is_bot": False,
        }
        self.chat = {"type": "private", "id": 123}
        self.update_id = 0

    async def feed(self, *, callback: str | None = None, **content: object) -> None:
        self.update_id += 1
        self.session.reset_mock()
        message = {
            "message_id": self.update_id,
            "date": 123,
            "chat": self.chat,
            "from": self.sender,
            **content,
        }
        event = (
            {"message": message}
            if callback is None
            else {
                "callback_query": {
                    "id": "click",
                    "chat_instance": "chat",
                    "from": self.sender,
                    "data": callback,
                    "message": message,
                }
            }
        )
        binding = bind_correlation_id(TRACE)
        try:
            await self.dispatcher.feed_update(
                self.bot,
                Update.model_validate({"update_id": self.update_id, **event}),
            )
        finally:
            reset_correlation_id(binding)

    @property
    def reply(self) -> SendMessage:
        [reply] = [
            call.args[1]
            for call in self.session.await_args_list
            if isinstance(call.args[1], SendMessage)
        ]
        return reply

    @property
    def buttons(self) -> dict[str, str]:
        markup = self.reply.reply_markup
        assert isinstance(markup, InlineKeyboardMarkup)
        result = {}
        for row in markup.inline_keyboard:
            for button in row:
                assert button.callback_data is not None
                result[button.text] = button.callback_data
        return result

    async def click(self, token: str) -> str | None:
        await self.feed(callback=token)
        [answer] = [
            call.args[1]
            for call in self.session.await_args_list
            if isinstance(call.args[1], AnswerCallbackQuery)
        ]
        return answer.text

    async def snapshot(self) -> tuple[str | None, dict[str, object]]:
        return await self.state.get_state(), await self.state.get_data()


@pytest.fixture
async def admin_chat() -> AsyncIterator[AdminChat]:
    chat = AdminChat()
    try:
        yield chat
    finally:
        await chat.storage.close()
        await chat.session.close()


@pytest.mark.anyio
@pytest.mark.parametrize("entry", [LOOKUP_ENTRY, SAFETY_ENTRY])
@pytest.mark.parametrize(
    "permissions",
    [
        (Permission.MODERATE_LISTINGS,),
        (Permission.HANDLE_SAFETY_REPORTS,),
        (
            Permission.MODERATE_LISTINGS,
            Permission.HANDLE_SAFETY_REPORTS,
        ),
    ],
)
async def test_authorized_admin_entry(
    admin_chat: AdminChat,
    entry: str,
    permissions: tuple[Permission, ...],
    caplog: pytest.LogCaptureFixture,
) -> None:
    chat = admin_chat
    caplog.set_level(logging.DEBUG)
    chat.identity.enter.return_value = admin_identity(*permissions)
    await chat.state.set_state(UNRELATED_STATE)
    await chat.state.set_data({"previous": "draft"})

    await chat.feed(callback=entry)

    chat.identity.enter.assert_awaited_once_with(ACTOR, correlation_id=TRACE)
    state, data = await chat.snapshot()
    assert state == ADMIN_WAITING
    assert set(data) == {"token"}

    token = data["token"]
    assert isinstance(token, str)
    assert len(token) == 16
    assert all(char in "0123456789abcdef" for char in token)

    assert chat.buttons == {"Отмена": f"alst:can:{token}"}
    assert "Введите идентификатор объявления в формате UUID." in chat.reply.text
    assert ("пока не подключён" in chat.reply.text) is (entry == SAFETY_ENTRY)
    assert token not in chat.reply.text
    assert not chat.read.mock_calls
    assert not chat.lifecycle.mock_calls

    await chat.feed(callback=entry)

    _, new_data = await chat.snapshot()
    assert new_data["token"] != token
    assert chat.identity.enter.await_count == 2
    new_token = new_data["token"]
    assert isinstance(new_token, str)
    assert token not in caplog.text
    assert new_token not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("entry", [LOOKUP_ENTRY, SAFETY_ENTRY])
@pytest.mark.parametrize("old_state", [None, UNRELATED_STATE, ADMIN_WAITING])
@pytest.mark.parametrize(
    "outcome",
    ["denied", "unregistered", "legal", "error"],
)
async def test_unauthorized_admin_entry(
    admin_chat: AdminChat,
    entry: str,
    old_state: str | None,
    outcome: str,
) -> None:
    chat = admin_chat
    if outcome == "error":
        chat.identity.enter.side_effect = GatewayContractError(Code.UNAVAILABLE)
    elif outcome == "unregistered":
        chat.identity.enter.return_value = admin_identity(
            registration=Registration.UNREGISTERED
        )
    elif outcome == "legal":
        chat.identity.enter.return_value = admin_identity(
            Permission.MODERATE_LISTINGS,
            registration=Registration.REGISTERED_REQUIRES_LEGAL_RECORDS,
        )
    else:
        chat.identity.enter.return_value = admin_identity(Permission.MODERATE_REVIEWS)

    await chat.state.set_state(old_state)
    await chat.state.set_data({"token": TOKEN} if old_state is not None else {})
    previous = await chat.snapshot()

    with nullcontext() if old_state == ADMIN_WAITING else assert_no_fsm_writes(chat):
        await chat.feed(callback=entry)

    chat.identity.enter.assert_awaited_once_with(ACTOR, correlation_id=TRACE)
    expected = (None, {}) if old_state == ADMIN_WAITING else previous
    assert await chat.snapshot() == expected
    assert not chat.read.mock_calls
    assert not chat.lifecycle.mock_calls
    assert "Отмена" not in chat.buttons

    if outcome == "denied":
        assert "У вас нет доступа к этому действию." in chat.reply.text
    elif outcome == "unregistered":
        assert "nav:start_registration" in chat.buttons.values()
    elif outcome == "legal":
        assert "nav:update_legal" in chat.buttons.values()
    else:
        assert "nav:retry_entry" in chat.buttons.values()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "callback",
    [
        "alst:unknown",
        "alst:menu",
        f"alst:open:{LISTING_ID}",
        f"alst:can:{TOKEN}",
        f"alst:act:restrict:{LISTING_ID}",
        f"alst:cfm:ok:{TOKEN}",
        f"alst:open:{LISTING_ID.upper()}",
        "alst:" + "é" * 30,
    ],
)
async def test_invalid_admin_dispatch(admin_chat: AdminChat, callback: str) -> None:
    chat = admin_chat
    await chat.state.set_state(UNRELATED_STATE)
    await chat.state.set_data({"previous": "draft"})
    previous = await chat.snapshot()

    with assert_no_fsm_writes(chat):
        assert await chat.click(callback) == "Эта кнопка недоступна."
    assert await chat.snapshot() == previous
    assert not chat.identity.mock_calls
    assert not chat.read.mock_calls
    assert not chat.lifecycle.mock_calls


@contextmanager
def assert_no_fsm_writes(chat: AdminChat) -> Generator[None]:
    with (
        patch.object(
            chat.storage, "set_state", wraps=chat.storage.set_state
        ) as set_state,
        patch.object(chat.storage, "set_data", wraps=chat.storage.set_data) as set_data,
        patch.object(
            chat.storage, "update_data", wraps=chat.storage.update_data
        ) as update_data,
    ):
        yield
        set_state.assert_not_awaited()
        set_data.assert_not_awaited()
        update_data.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("entry", [LOOKUP_ENTRY, SAFETY_ENTRY])
@pytest.mark.parametrize("untrusted", ["group", "bot"])
async def test_untrusted_admin_callback(
    admin_chat: AdminChat,
    entry: str,
    untrusted: str,
) -> None:
    chat = admin_chat
    if untrusted == "group":
        chat.chat["type"] = "group"
        chat.chat["id"] = -123
        chat.state = chat.dispatcher.fsm.get_context(
            bot=chat.bot, chat_id=-123, user_id=123
        )
    else:
        chat.sender["is_bot"] = True

    await chat.state.set_state(UNRELATED_STATE)
    await chat.state.set_data({"previous": "draft"})
    previous = await chat.snapshot()

    with assert_no_fsm_writes(chat):
        await chat.feed(callback=entry)

    chat.session.assert_not_awaited()
    assert await chat.snapshot() == previous
    assert not chat.identity.mock_calls
    assert not chat.read.mock_calls
    assert not chat.lifecycle.mock_calls


@pytest.mark.anyio
async def test_token_stored_before_waiting_state(
    admin_chat: AdminChat,
) -> None:
    chat = admin_chat
    writes = MagicMock()

    with (
        patch.object(
            chat.storage, "set_state", wraps=chat.storage.set_state
        ) as set_state,
        patch.object(chat.storage, "set_data", wraps=chat.storage.set_data) as set_data,
    ):
        writes.attach_mock(set_state, "set_state")
        writes.attach_mock(set_data, "set_data")
        await chat.feed(callback=LOOKUP_ENTRY)

    state, data = await chat.snapshot()
    assert state == ADMIN_WAITING
    assert set(data) == {"token"}

    operations = [call[0] for call in writes.mock_calls]
    assert operations[-2:] == ["set_data", "set_state"]
