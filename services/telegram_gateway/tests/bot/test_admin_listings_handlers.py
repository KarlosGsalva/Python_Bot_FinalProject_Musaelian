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

from telegram_gateway.bot import admin_listings_rendering as admin_render
from telegram_gateway.bot.admin_listings_handlers import (
    create_admin_listings_router,
)
from telegram_gateway.bot.admin_listings_rendering import (
    ask_listing_id,
    parse_callback,
    show_detail,
    show_read_error,
)
from telegram_gateway.bot.draft_steps import DraftStates
from telegram_gateway.bot.entry_handlers import RegistrationStates, create_entry_router
from telegram_gateway.bot.listing_moderation_context import ListingModerationStates
from telegram_gateway.bot.middleware import log_update
from telegram_gateway.bot.moderator_handlers import ModeratorAdminStates
from telegram_gateway.bot.owner_edit_context import OwnerEditStates
from telegram_gateway.bot.owner_listings_actions import OwnerListingStates
from telegram_gateway.bot.profile_handlers import ProfileStates
from telegram_gateway.bot.settings import GatewayRuntimeSettings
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
        *(
            (f"alst:act:{op}:{LISTING_ID}", ["act", op, LISTING_ID])
            for op in ("unpublish", "restrict", "unrestrict")
        ),
        *((f"alst:cfm:{d}:{TOKEN}", ["cfm", d, TOKEN]) for d in ("ok", "no")),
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
        f"alst:act:restrict:{LISTING_ID}\n",
        f"alst:act:unpublish:{LISTING_ID} ",
        f"alst:act:unrestrict:{LISTING_ID}:extra",
        f"alst:cfm:no:{TOKEN.upper()}",
        f"alst:cfm:ok:{TOKEN[:-1]}",
        "alst:act:\ud800",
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
        f"alst:act:republish:{LISTING_ID}",
        f"alst:act:delete:{LISTING_ID}",
        f"alst:act:withdraw:{LISTING_ID}",
        f"alst:cfm:maybe:{TOKEN}",
        f"alst:cfm:no:{TOKEN}x",
        f"alst:act:restrict:{LISTING_ID.upper()}",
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
@pytest.mark.parametrize("moderate", [True, False])
@pytest.mark.parametrize("own", [True, False])
@pytest.mark.parametrize("restricted", [True, False])
@pytest.mark.parametrize(
    ("status", "active"), [(s, False) for s in Status] + [(Status.APPROVED, True)]
)
async def test_admin_detail(
    status: Status,
    active: bool,
    restricted: bool,
    own: bool,
    moderate: bool,
) -> None:
    owner_button = own and active
    listing = make_listing_state(status, active=active, restricted=restricted)
    view = nav.admin_actions_view(
        listing,
        can_moderate_listings=moderate,
        can_handle_safety_reports=not moderate,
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
    if active and moderate and not own:
        expected.append(
            ("Снять с показа как администратор", f"alst:act:unpublish:{LISTING_ID}")
        )
    if restricted:
        expected.append(("Снять ограничение", f"alst:act:unrestrict:{LISTING_ID}"))
    else:
        expected.append(("Ограничить показ", f"alst:act:restrict:{LISTING_ID}"))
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
        f"alst:act:restrict:{LISTING_ID}\n",
        f"alst:act:unpublish:{LISTING_ID} ",
        f"alst:act:unrestrict:{LISTING_ID}:extra",
        f"alst:act:republish:{LISTING_ID}",
        f"alst:act:withdraw:{LISTING_ID}",
        f"alst:cfm:no:{TOKEN.upper()}",
        f"alst:cfm:ok:{TOKEN[:-1]}",
        "alst:act:\ud800",
        f"alst:act:delete:{LISTING_ID}",
        f"alst:cfm:maybe:{TOKEN}",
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


@pytest.mark.anyio
async def test_show_expired() -> None:
    message = MagicMock(spec=Message)
    message.answer = AsyncMock()

    await admin_render.show_expired(message)

    message.answer.assert_awaited_once()

    call = message.answer.await_args
    assert call is not None

    assert call.args == ("Сеанс истёк. Откройте объявление заново.",)
    assert call.kwargs["parse_mode"] == "HTML"

    markup = call.kwargs["reply_markup"]
    assert isinstance(markup, InlineKeyboardMarkup)

    assert [
        [(button.text, button.callback_data) for button in row]
        for row in markup.inline_keyboard
    ] == [
        [("Другое объявление", "alst:lookup")],
        [("В главное меню", "alst:menu")],
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "old_state",
    [None, ADMIN_WAITING, UNRELATED_STATE],
)
@pytest.mark.parametrize(
    ("outcome", "expected_text", "expected_button"),
    [
        (
            "registered",
            "С возвращением! Выберите действие.",
            "nav:search",
        ),
        (
            "unregistered",
            "Добро пожаловать!",
            "nav:start_registration",
        ),
        (
            "legal",
            "Вы уже зарегистрированы.",
            "nav:update_legal",
        ),
        (
            "error",
            "Сервис временно недоступен. Попробуйте позже.",
            "nav:retry_entry",
        ),
    ],
)
async def test_admin_menu_navigation(
    admin_chat: AdminChat,
    old_state: str | None,
    outcome: str,
    expected_text: str,
    expected_button: str,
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
            registration=Registration.REGISTERED_REQUIRES_LEGAL_RECORDS
        )
    else:
        chat.identity.enter.return_value = admin_identity()

    await chat.state.set_state(old_state)
    await chat.state.set_data({"token": TOKEN, "previous": "workflow"})

    assert await chat.click("alst:menu") is None

    assert await chat.snapshot() == (None, {})

    chat.identity.enter.assert_awaited_once_with(ACTOR, correlation_id=TRACE)

    assert expected_text in chat.reply.text
    assert expected_button in chat.buttons.values()

    assert "У вас нет доступа" not in chat.reply.text
    assert TOKEN not in chat.reply.text
    assert all(not callback.startswith("alst:") for callback in chat.buttons.values())

    assert not chat.read.mock_calls
    assert not chat.lifecycle.mock_calls


@pytest.mark.anyio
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
@pytest.mark.parametrize("own", [False, True])
@pytest.mark.parametrize("old_state", [None, ADMIN_WAITING])
async def test_admin_open_and_refresh(
    admin_chat: AdminChat,
    permissions: tuple[Permission, ...],
    own: bool,
    old_state: str | None,
) -> None:
    chat = admin_chat
    listing = replace(
        make_listing_state(),
        owner_user_id=ADMIN_ID if own else UUID(int=99),
    )

    chat.identity.enter.return_value = admin_identity(*permissions)
    chat.read.get_admin_listing_state.return_value = listing

    if old_state is not None:
        await chat.state.set_state(old_state)
        await chat.state.set_data({"token": TOKEN})

    callback = f"alst:open:{LISTING_ID}"

    with (
        patch.object(
            ListingLifecycleInteractionService,
            "select_admin_actions",
            wraps=ListingLifecycleInteractionService.select_admin_actions,
        ) as select,
        assert_no_fsm_writes(chat) if old_state is None else nullcontext(),
    ):
        assert await chat.click(callback) is None

    assert await chat.snapshot() == (None, {})

    chat.identity.enter.assert_awaited_once_with(ACTOR, correlation_id=TRACE)
    chat.read.get_admin_listing_state.assert_awaited_once_with(
        ACTOR,
        UUID(LISTING_ID),
        correlation_id=TRACE,
    )

    select.assert_called_once_with(
        listing,
        can_moderate_listings=Permission.MODERATE_LISTINGS in permissions,
        can_handle_safety_reports=(Permission.HANDLE_SAFETY_REPORTS in permissions),
        is_own_listing=own,
    )

    assert str(listing.listing_id) in chat.reply.text
    assert str(listing.owner_user_id) in chat.reply.text
    assert labels.listing_summary(listing) in chat.reply.text
    assert (labels.ADMIN_OWN_LISTING in chat.reply.text) is own
    assert TOKEN not in chat.reply.text

    expected_buttons = {}
    if not own and Permission.MODERATE_LISTINGS in permissions:
        expected_buttons["Снять с показа как администратор"] = (
            f"alst:act:unpublish:{LISTING_ID}"
        )
    expected_buttons["Ограничить показ"] = f"alst:act:restrict:{LISTING_ID}"

    if own:
        expected_buttons["Открыть как владелец"] = f"olst:open:{LISTING_ID}"

    expected_buttons.update(
        {
            "Обновить": callback,
            "Другое объявление": "alst:lookup",
            "В главное меню": "alst:menu",
        }
    )

    assert list(chat.buttons.items()) == list(expected_buttons.items())
    assert not chat.lifecycle.mock_calls

    refreshed = replace(
        listing,
        is_active=False,
        is_public_eligible=False,
    )
    chat.read.get_admin_listing_state.return_value = refreshed

    chat.identity.enter.reset_mock()
    chat.read.get_admin_listing_state.reset_mock()

    with assert_no_fsm_writes(chat):
        assert await chat.click(chat.buttons["Обновить"]) is None

    chat.identity.enter.assert_awaited_once_with(ACTOR, correlation_id=TRACE)
    chat.read.get_admin_listing_state.assert_awaited_once_with(
        ACTOR,
        UUID(LISTING_ID),
        correlation_id=TRACE,
    )

    assert labels.listing_summary(refreshed) in chat.reply.text
    assert "Объявление неактивно." in chat.reply.text
    assert labels.ADMIN_OWN_LISTING not in chat.reply.text

    assert list(chat.buttons.items()) == [
        ("Ограничить показ", f"alst:act:restrict:{LISTING_ID}"),
        ("Обновить", callback),
        ("Другое объявление", "alst:lookup"),
        ("В главное меню", "alst:menu"),
    ]

    assert await chat.snapshot() == (None, {})
    assert not chat.lifecycle.mock_calls


@pytest.mark.anyio
@pytest.mark.parametrize(
    "old_state",
    [
        RegistrationStates.waiting_display_name.state,
        ProfileStates.waiting_phone.state,
        ModeratorAdminStates.waiting_reason.state,
        OwnerListingStates.confirming_action.state,
        OwnerEditStates.waiting_text.state,
        DraftStates.waiting_text.state,
        ListingModerationStates.waiting_rejection_note.state,
    ],
)
async def test_admin_open_preserves_unrelated_workflow(
    admin_chat: AdminChat,
    old_state: str,
) -> None:
    chat = admin_chat

    await chat.state.set_state(old_state)
    await chat.state.set_data({"token": TOKEN, "previous": "workflow"})
    previous = await chat.snapshot()

    with assert_no_fsm_writes(chat):
        assert await chat.click(f"alst:open:{LISTING_ID}") == "Эта кнопка недоступна."

    assert await chat.snapshot() == previous

    assert not any(
        isinstance(call.args[1], SendMessage) for call in chat.session.await_args_list
    )

    assert not chat.identity.mock_calls
    assert not chat.read.mock_calls
    assert not chat.lifecycle.mock_calls


@pytest.mark.anyio
@pytest.mark.parametrize("old_state", [None, ADMIN_WAITING])
@pytest.mark.parametrize(
    "outcome",
    ["denied", "unregistered", "legal", "error"],
)
async def test_admin_open_authorization_denial(
    admin_chat: AdminChat,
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

    if old_state is not None:
        await chat.state.set_state(old_state)
        await chat.state.set_data({"token": TOKEN})

    with assert_no_fsm_writes(chat) if old_state is None else nullcontext():
        assert await chat.click(f"alst:open:{LISTING_ID}") is None

    chat.identity.enter.assert_awaited_once_with(ACTOR, correlation_id=TRACE)

    assert await chat.snapshot() == (None, {})
    assert not chat.read.mock_calls
    assert not chat.lifecycle.mock_calls

    if outcome == "denied":
        assert "У вас нет доступа к этому действию." in chat.reply.text
    elif outcome == "unregistered":
        assert "nav:start_registration" in chat.buttons.values()
    elif outcome == "legal":
        assert "nav:update_legal" in chat.buttons.values()
    else:
        assert "nav:retry_entry" in chat.buttons.values()

    assert TOKEN not in chat.reply.text

    assert all(
        not callback.startswith(("alst:", "olst:"))
        for callback in chat.buttons.values()
    )


@pytest.mark.anyio
@pytest.mark.parametrize("old_state", [None, ADMIN_WAITING])
@pytest.mark.parametrize("code", list(Code))
async def test_admin_open_read_error(
    admin_chat: AdminChat,
    old_state: str | None,
    code: Code,
) -> None:
    chat = admin_chat

    chat.identity.enter.return_value = admin_identity(Permission.MODERATE_LISTINGS)

    chat.read.get_admin_listing_state.side_effect = GatewayContractError(code)

    if old_state is not None:
        await chat.state.set_state(old_state)
        await chat.state.set_data({"token": TOKEN})

    with (
        patch.object(
            ListingLifecycleInteractionService,
            "select_admin_actions",
            wraps=ListingLifecycleInteractionService.select_admin_actions,
        ) as select,
        assert_no_fsm_writes(chat) if old_state is None else nullcontext(),
    ):
        assert await chat.click(f"alst:open:{LISTING_ID}") is None

    chat.identity.enter.assert_awaited_once_with(ACTOR, correlation_id=TRACE)

    chat.read.get_admin_listing_state.assert_awaited_once_with(
        ACTOR,
        UUID(LISTING_ID),
        correlation_id=TRACE,
    )

    select.assert_not_called()

    assert await chat.snapshot() == (None, {})
    assert chat.reply.text == expected_read_error(code)

    assert "Состояние объявления могло измениться" not in chat.reply.text
    assert "Не повторяйте действие" not in chat.reply.text
    assert TOKEN not in chat.reply.text

    assert list(chat.buttons.items()) == [
        ("Другое объявление", "alst:lookup"),
        ("В главное меню", "alst:menu"),
    ]

    assert not chat.lifecycle.mock_calls


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("outcome", "expected_button"),
    [
        ("registered", "nav:search"),
        ("unregistered", "nav:start_registration"),
        ("legal", "nav:update_legal"),
        ("error", "nav:retry_entry"),
    ],
)
async def test_admin_cancel_matching_token(
    admin_chat: AdminChat,
    outcome: str,
    expected_button: str,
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
            registration=Registration.REGISTERED_REQUIRES_LEGAL_RECORDS
        )
    else:
        chat.identity.enter.return_value = admin_identity()

    await chat.state.set_state(ADMIN_WAITING)
    await chat.state.set_data({"token": TOKEN})

    assert await chat.click(f"alst:can:{TOKEN}") is None

    assert await chat.snapshot() == (None, {})

    chat.identity.enter.assert_awaited_once_with(ACTOR, correlation_id=TRACE)

    assert expected_button in chat.buttons.values()
    assert TOKEN not in chat.reply.text
    assert "У вас нет доступа" not in chat.reply.text

    assert all(
        not callback.startswith(("alst:", "olst:"))
        for callback in chat.buttons.values()
    )

    assert not chat.read.mock_calls
    assert not chat.lifecycle.mock_calls


@pytest.mark.anyio
@pytest.mark.parametrize(
    "old_state",
    [
        None,
        RegistrationStates.waiting_display_name.state,
        ProfileStates.waiting_phone.state,
        ModeratorAdminStates.waiting_reason.state,
        OwnerListingStates.confirming_action.state,
        OwnerEditStates.waiting_text.state,
        DraftStates.waiting_text.state,
        ListingModerationStates.waiting_rejection_note.state,
        ADMIN_WAITING,
    ],
)
async def test_admin_cancel_stale_button(
    admin_chat: AdminChat,
    old_state: str | None,
) -> None:
    chat = admin_chat

    stored = "fedcba9876543210" if old_state == ADMIN_WAITING else TOKEN

    await chat.state.set_state(old_state)
    await chat.state.set_data({"token": stored, "previous": "workflow"})

    previous = await chat.snapshot()

    with assert_no_fsm_writes(chat):
        assert (
            await chat.click(f"alst:can:{TOKEN}")
            == "Эта кнопка устарела или недоступна."
        )

    assert await chat.snapshot() == previous

    assert not any(
        isinstance(call.args[1], SendMessage) for call in chat.session.await_args_list
    )

    assert not chat.identity.mock_calls
    assert not chat.read.mock_calls
    assert not chat.lifecycle.mock_calls


@pytest.mark.anyio
@pytest.mark.parametrize(
    "stored_data",
    [
        {},
        {"token": None},
        {"token": True},
        {"token": 123},
        {"token": []},
        {"token": {}},
        {"token": TOKEN.upper()},
        {"token": TOKEN[:-1]},
        {"token": TOKEN + "0"},
        {"token": TOKEN + "\\n"},
        pytest.param({"token": TOKEN + "\n"}, id="trailing-newline"),
        {"token": ""},
    ],
)
async def test_admin_cancel_corrupted_session(
    admin_chat: AdminChat,
    stored_data: dict[str, object],
) -> None:
    chat = admin_chat

    await chat.state.set_state(ADMIN_WAITING)
    await chat.state.set_data(stored_data)

    assert await chat.click(f"alst:can:{TOKEN}") is None

    assert await chat.snapshot() == (None, {})

    assert chat.reply.text == ("Сеанс истёк. Откройте объявление заново.")

    assert list(chat.buttons.items()) == [
        ("Другое объявление", "alst:lookup"),
        ("В главное меню", "alst:menu"),
    ]

    assert TOKEN not in chat.reply.text

    assert not chat.identity.mock_calls
    assert not chat.read.mock_calls
    assert not chat.lifecycle.mock_calls


@pytest.mark.anyio
@pytest.mark.parametrize(
    "value",
    [
        str(UUID(LISTING_ID)),
        LISTING_ID,
        str(UUID(LISTING_ID)).upper(),
        f"  {LISTING_ID}  ",
    ],
)
async def test_admin_uuid_input_valid(
    admin_chat: AdminChat,
    value: str,
) -> None:
    chat = admin_chat

    await chat.state.set_state(ADMIN_WAITING)
    await chat.state.set_data({"token": TOKEN})

    async def enter_after_clear(
        actor: GatewayTelegramActor,
        *,
        correlation_id: str | None = None,
    ) -> GatewayEntryResponse:
        assert actor == ACTOR
        assert correlation_id == TRACE
        assert await chat.snapshot() == (None, {})
        return admin_identity(Permission.MODERATE_LISTINGS)

    chat.identity.enter.side_effect = enter_after_clear

    await chat.feed(text=value)

    assert await chat.snapshot() == (None, {})

    chat.identity.enter.assert_awaited_once_with(ACTOR, correlation_id=TRACE)

    chat.read.get_admin_listing_state.assert_awaited_once_with(
        ACTOR,
        UUID(LISTING_ID),
        correlation_id=TRACE,
    )

    assert str(UUID(LISTING_ID)) in chat.reply.text
    assert TOKEN not in chat.reply.text

    assert list(chat.buttons.items()) == [
        ("Ограничить показ", f"alst:act:restrict:{LISTING_ID}"),
        ("Открыть как владелец", f"olst:open:{LISTING_ID}"),
        ("Обновить", f"alst:open:{LISTING_ID}"),
        ("Другое объявление", "alst:lookup"),
        ("В главное меню", "alst:menu"),
    ]

    assert not chat.lifecycle.mock_calls

    assert not any(
        isinstance(call.args[1], AnswerCallbackQuery)
        for call in chat.session.await_args_list
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "content",
    [
        {"text": "not-a-uuid"},
        {"text": "<script>invalid & unsafe</script>"},
        {"text": LISTING_ID[:-1]},
        {"text": "   "},
        {
            "photo": [
                {
                    "file_id": "photo-id",
                    "file_unique_id": "photo-unique-id",
                    "width": 100,
                    "height": 100,
                }
            ]
        },
        {
            "sticker": {
                "file_id": "sticker-id",
                "file_unique_id": "sticker-unique-id",
                "type": "regular",
                "width": 100,
                "height": 100,
                "is_animated": False,
                "is_video": False,
            }
        },
    ],
    ids=[
        "invalid-text",
        "html-sensitive-text",
        "short-uuid",
        "whitespace",
        "photo",
        "sticker",
    ],
)
async def test_admin_uuid_input_invalid(
    admin_chat: AdminChat,
    content: dict[str, object],
) -> None:
    chat = admin_chat

    await chat.state.set_state(ADMIN_WAITING)
    await chat.state.set_data({"token": TOKEN})

    previous = await chat.snapshot()

    with assert_no_fsm_writes(chat):
        if "text" in content:
            await chat.feed(text=content["text"])
        elif "photo" in content:
            await chat.feed(photo=content["photo"])
        else:
            await chat.feed(sticker=content["sticker"])

    assert await chat.snapshot() == previous

    assert not chat.identity.mock_calls
    assert not chat.read.mock_calls
    assert not chat.lifecycle.mock_calls

    assert (
        sum(
            isinstance(call.args[1], SendMessage)
            for call in chat.session.await_args_list
        )
        == 1
    )

    assert chat.reply.text == ("Введите идентификатор объявления в формате UUID.")

    assert chat.buttons == {"Отмена": f"alst:can:{TOKEN}"}

    assert TOKEN not in chat.reply.text
    assert chat.reply.parse_mode == "HTML"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "stored_data",
    [
        {},
        {"token": None},
        {"token": True},
        {"token": 123},
        {"token": []},
        {"token": {}},
        {"token": TOKEN.upper()},
        {"token": TOKEN[:-1]},
        {"token": TOKEN + "0"},
        {"token": TOKEN + "\\n"},
        {"token": TOKEN + "\n"},
        {"token": ""},
    ],
)
async def test_admin_uuid_input_corrupted_session(
    admin_chat: AdminChat,
    stored_data: dict[str, object],
) -> None:
    chat = admin_chat

    await chat.state.set_state(ADMIN_WAITING)
    await chat.state.set_data(stored_data)

    await chat.feed(text=LISTING_ID)

    assert await chat.snapshot() == (None, {})

    assert not chat.identity.mock_calls
    assert not chat.read.mock_calls
    assert not chat.lifecycle.mock_calls

    assert chat.reply.text == ("Сеанс истёк. Откройте объявление заново.")

    assert list(chat.buttons.items()) == [
        ("Другое объявление", "alst:lookup"),
        ("В главное меню", "alst:menu"),
    ]

    assert TOKEN not in chat.reply.text


@pytest.mark.anyio
@pytest.mark.parametrize("entry", ["lookup", "refresh"])
@pytest.mark.parametrize(
    ("outcome", "expected_button"),
    [
        ("revoked", "nav:search"),
        ("unregistered", "nav:start_registration"),
        ("legal", "nav:update_legal"),
        ("error", "nav:retry_entry"),
    ],
)
async def test_admin_live_access_loss(
    admin_chat: AdminChat,
    entry: str,
    outcome: str,
    expected_button: str,
) -> None:
    chat = admin_chat

    chat.identity.enter.return_value = admin_identity(Permission.MODERATE_LISTINGS)

    callback = f"alst:open:{LISTING_ID}"
    session_token = None

    if entry == "lookup":
        assert await chat.click("alst:lookup") is None

        current_state, data = await chat.snapshot()
        assert current_state == ADMIN_WAITING

        token = data["token"]
        assert isinstance(token, str)
        session_token = token

        assert chat.buttons["Отмена"] == f"alst:can:{token}"
        assert not chat.read.mock_calls
    else:
        assert await chat.click(callback) is None
        assert chat.buttons["Обновить"] == callback

        chat.read.get_admin_listing_state.assert_awaited_once_with(
            ACTOR,
            UUID(LISTING_ID),
            correlation_id=TRACE,
        )

    chat.identity.enter.assert_awaited_once_with(ACTOR, correlation_id=TRACE)

    chat.identity.reset_mock()
    chat.read.reset_mock()

    responses = {
        "revoked": admin_identity(Permission.MODERATE_REVIEWS),
        "unregistered": admin_identity(registration=Registration.UNREGISTERED),
        "legal": admin_identity(
            Permission.MODERATE_LISTINGS,
            registration=Registration.REGISTERED_REQUIRES_LEGAL_RECORDS,
        ),
    }

    async def enter_after_access_loss(
        actor: GatewayTelegramActor,
        *,
        correlation_id: str | None = None,
    ) -> GatewayEntryResponse:
        assert actor == ACTOR
        assert correlation_id == TRACE
        assert await chat.snapshot() == (None, {})

        if outcome == "error":
            raise GatewayContractError(Code.UNAVAILABLE)

        return responses[outcome]

    chat.identity.enter.side_effect = enter_after_access_loss

    if entry == "lookup":
        await chat.feed(text=LISTING_ID)
    else:
        with assert_no_fsm_writes(chat):
            assert await chat.click(callback) is None

    chat.identity.enter.assert_awaited_once_with(ACTOR, correlation_id=TRACE)

    assert await chat.snapshot() == (None, {})
    assert not chat.read.mock_calls
    assert not chat.lifecycle.mock_calls

    assert expected_button in chat.buttons.values()

    if outcome == "revoked":
        assert "У вас нет доступа" in chat.reply.text

    assert LISTING_ID not in chat.reply.text
    assert str(UUID(LISTING_ID)) not in chat.reply.text

    if session_token is not None:
        assert session_token not in chat.reply.text

    assert all(
        not value.startswith(("alst:", "olst:")) for value in chat.buttons.values()
    )


@pytest.mark.anyio
async def test_admin_refresh_changed_permissions(
    admin_chat: AdminChat,
) -> None:
    chat = admin_chat

    listing = make_listing_state()
    callback = f"alst:open:{LISTING_ID}"

    chat.read.get_admin_listing_state.return_value = listing
    chat.identity.enter.return_value = admin_identity(Permission.MODERATE_LISTINGS)

    with patch.object(
        ListingLifecycleInteractionService,
        "select_admin_actions",
        wraps=ListingLifecycleInteractionService.select_admin_actions,
    ) as select:
        with assert_no_fsm_writes(chat):
            assert await chat.click(callback) is None

        select.assert_called_once_with(
            listing,
            can_moderate_listings=True,
            can_handle_safety_reports=False,
            is_own_listing=True,
        )

        select.reset_mock()
        chat.identity.enter.reset_mock()
        chat.read.get_admin_listing_state.reset_mock()

        chat.identity.enter.return_value = admin_identity(
            Permission.HANDLE_SAFETY_REPORTS
        )

        with assert_no_fsm_writes(chat):
            assert await chat.click(chat.buttons["Обновить"]) is None

        select.assert_called_once_with(
            listing,
            can_moderate_listings=False,
            can_handle_safety_reports=True,
            is_own_listing=True,
        )

    chat.identity.enter.assert_awaited_once_with(ACTOR, correlation_id=TRACE)

    chat.read.get_admin_listing_state.assert_awaited_once_with(
        ACTOR,
        UUID(LISTING_ID),
        correlation_id=TRACE,
    )

    assert await chat.snapshot() == (None, {})
    assert chat.buttons["Обновить"] == callback
    assert not chat.lifecycle.mock_calls

    assert chat.buttons["Ограничить показ"] == f"alst:act:restrict:{LISTING_ID}"
    assert all(
        not value.startswith(("alst:act:unpublish:", "alst:cfm:"))
        for value in chat.buttons.values()
    )


@pytest.mark.anyio
async def test_admin_start_cancels_lookup(
    admin_chat: AdminChat,
) -> None:
    chat = admin_chat

    settings = GatewayRuntimeSettings.from_env(
        {
            "TELEGRAM_BOT_TOKEN": chat.bot.token,
            "GATEWAY_MARKETPLACE_BASE_URL": "http://identity.test",
            "GATEWAY_MARKETPLACE_SERVICE_TOKEN": "fake-service-token",
            "GATEWAY_REDIS_URL": ("redis://gateway_fsm:disposable@127.0.0.1:6380/0"),
            "GATEWAY_TERMS_VERSION": "terms-v1",
            "GATEWAY_PRIVACY_NOTICE_VERSION": "privacy-v1",
        }
    )

    chat.dispatcher.include_router(
        create_entry_router(
            EntryInteractionService(chat.identity),
            settings,
        )
    )

    assert await chat.click("alst:lookup") is None

    current_state, data = await chat.snapshot()
    assert current_state == ADMIN_WAITING

    token = data["token"]
    assert isinstance(token, str)

    chat.identity.enter.reset_mock()

    async def enter_after_start(
        actor: GatewayTelegramActor,
        *,
        correlation_id: str | None = None,
    ) -> GatewayEntryResponse:
        assert actor == ACTOR
        assert correlation_id == TRACE
        assert await chat.snapshot() == (None, {})
        return admin_identity(Permission.MODERATE_LISTINGS)

    chat.identity.enter.side_effect = enter_after_start

    await chat.feed(text="/start")

    assert await chat.snapshot() == (None, {})

    chat.identity.enter.assert_awaited_once_with(ACTOR, correlation_id=TRACE)

    assert "nav:search" in chat.buttons.values()
    assert "С возвращением!" in chat.reply.text
    assert token not in chat.reply.text

    assert not any(callback.startswith("alst:") for callback in chat.buttons.values())

    assert not chat.read.mock_calls
    assert not chat.lifecycle.mock_calls

    assert not any(
        isinstance(call.args[1], AnswerCallbackQuery)
        for call in chat.session.await_args_list
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("chat_type", "chat_id", "user_id", "is_bot"),
    [
        ("group", -100123, 123, False),
        ("private", 123, 123, True),
        ("private", 123, 0, False),
        ("private", 123, -1, False),
        ("private", 123, 2**63, False),
    ],
    ids=[
        "group-chat",
        "bot-sender",
        "zero-actor-id",
        "negative-actor-id",
        "oversized-actor-id",
    ],
)
@pytest.mark.parametrize(
    "callback",
    [
        None,
        LOOKUP_ENTRY,
        SAFETY_ENTRY,
        "alst:menu",
        f"alst:open:{LISTING_ID}",
        f"alst:can:{TOKEN}",
    ],
    ids=[
        "uuid-message",
        "lookup",
        "safety-entry",
        "menu",
        "open",
        "cancel",
    ],
)
async def test_admin_untrusted_update(
    admin_chat: AdminChat,
    chat_type: str,
    chat_id: int,
    user_id: int,
    is_bot: bool,
    callback: str | None,
) -> None:
    chat = admin_chat

    chat.chat["type"] = chat_type
    chat.chat["id"] = chat_id
    chat.sender["id"] = user_id
    chat.sender["is_bot"] = is_bot

    chat.state = chat.dispatcher.fsm.get_context(
        bot=chat.bot,
        chat_id=chat_id,
        user_id=user_id,
    )

    await chat.state.set_state(ADMIN_WAITING)
    await chat.state.set_data({"token": TOKEN})

    previous = await chat.snapshot()

    with assert_no_fsm_writes(chat):
        await chat.feed(callback=callback, text=LISTING_ID)

    assert await chat.snapshot() == previous

    assert not chat.session.await_args_list
    assert not chat.identity.mock_calls
    assert not chat.read.mock_calls
    assert not chat.lifecycle.mock_calls


@pytest.mark.anyio
@pytest.mark.parametrize(
    "old_state",
    [
        None,
        RegistrationStates.waiting_display_name.state,
        ProfileStates.waiting_phone.state,
        ModeratorAdminStates.waiting_reason.state,
        OwnerListingStates.confirming_action.state,
        OwnerEditStates.waiting_text.state,
        DraftStates.waiting_text.state,
        ListingModerationStates.waiting_rejection_note.state,
    ],
)
async def test_admin_uuid_outside_session(
    admin_chat: AdminChat,
    old_state: str | None,
) -> None:
    chat = admin_chat

    await chat.state.set_state(old_state)
    await chat.state.set_data({"token": TOKEN, "previous": "workflow"})

    previous = await chat.snapshot()

    with assert_no_fsm_writes(chat):
        await chat.feed(text=LISTING_ID)

    assert await chat.snapshot() == previous

    assert not chat.session.await_args_list
    assert not chat.identity.mock_calls
    assert not chat.read.mock_calls
    assert not chat.lifecycle.mock_calls


@pytest.mark.anyio
async def test_admin_operational_log_confidentiality(
    admin_chat: AdminChat,
    caplog: pytest.LogCaptureFixture,
) -> None:
    chat = admin_chat

    chat.dispatcher.update.outer_middleware(log_update)
    caplog.set_level("INFO")
    caplog.clear()

    assert await chat.click("alst:lookup") is None

    current_state, data = await chat.snapshot()
    assert current_state == ADMIN_WAITING

    token = data["token"]
    assert isinstance(token, str)
    assert chat.buttons["Отмена"] == f"alst:can:{token}"

    visible_replies = [chat.reply.text]

    raw_input = "<private-input-canary>"
    await chat.feed(text=raw_input)

    visible_replies.append(chat.reply.text)

    assert await chat.snapshot() == (
        ADMIN_WAITING,
        {"token": token},
    )

    assert await chat.click(f"alst:can:{token}") is None

    visible_replies.append(chat.reply.text)

    assert await chat.snapshot() == (None, {})

    diagnostic_secret = "fake-private-credential-canary"

    chat.read.get_admin_listing_state.side_effect = GatewayContractError(
        Code.UNAVAILABLE,
        correlation_id=diagnostic_secret,
    )

    assert await chat.click(f"alst:open:{LISTING_ID}") is None

    visible_replies.append(chat.reply.text)

    assert chat.reply.text == expected_read_error(Code.UNAVAILABLE)
    assert await chat.snapshot() == (None, {})

    operational_records = [
        record
        for record in caplog.records
        if record.name == "telegram_gateway.bot.updates"
    ]

    assert len(operational_records) == 4

    assert all(
        "status=handled" in record.getMessage() for record in operational_records
    )

    sensitive_values = (
        token,
        chat.bot.token,
        raw_input,
        diagnostic_secret,
    )

    for value in sensitive_values:
        assert value not in caplog.text
        assert all(value not in reply for reply in visible_replies)
        assert value not in str(chat.identity.mock_calls)
        assert value not in str(chat.read.mock_calls)

    assert chat.identity.enter.await_count == 3
    assert chat.read.get_admin_listing_state.await_count == 1
    assert not chat.lifecycle.mock_calls


ACT = f"alst:act:restrict:{LISTING_ID}"
STALE = "Эта кнопка устарела или недоступна."


@pytest.mark.anyio
async def test_action_start(admin_chat: AdminChat) -> None:
    chat = admin_chat
    for op in ("unpublish", "unrestrict"):
        assert await chat.click(f"alst:act:{op}:{LISTING_ID}") is None
        assert await chat.snapshot() == (None, {})
        assert chat.buttons["Ограничить показ"] == ACT
    assert await chat.click(ACT) is None
    token = chat.buttons["Отмена"].split(":")[-1]
    assert parse_callback(f"alst:can:{token}") == ["can", token]
    assert await chat.snapshot() == (
        "AdminListingStates:waiting_reason",
        {"operation": "restrict", "listing_id": LISTING_ID, "token": token},
    )
    assert chat.reply.text == labels.CORRECTION_HINTS["reason"]
    assert (
        chat.identity.enter.await_count
        == chat.read.get_admin_listing_state.await_count
        == 3
    )
    chat.identity.enter.return_value = admin_identity()
    await chat.click(ACT)
    assert await chat.snapshot() == (None, {})
    assert chat.read.get_admin_listing_state.await_count == 3
    assert not chat.lifecycle.mock_calls


@pytest.mark.anyio
async def test_action_isolation(admin_chat: AdminChat) -> None:
    chat = admin_chat
    for group in (
        RegistrationStates,
        ProfileStates,
        ModeratorAdminStates,
        OwnerListingStates,
        OwnerEditStates,
        DraftStates,
        ListingModerationStates,
    ):
        for state in group.__all_states__:
            await chat.state.set_state(state)
            with assert_no_fsm_writes(chat):
                assert await chat.click(ACT) == "Эта кнопка недоступна."
                for callback in ("can", "cfm:ok", "cfm:no"):
                    assert await chat.click(f"alst:{callback}:{TOKEN}") == STALE
    assert (
        not chat.identity.mock_calls
        and not chat.read.mock_calls
        and not chat.lifecycle.mock_calls
    )


@pytest.mark.anyio
async def test_reason_input(admin_chat: AdminChat) -> None:
    chat = admin_chat
    await chat.click(ACT)
    old = chat.buttons["Отмена"]
    before = await chat.snapshot()
    for text in ("", "  ", "abc\n", "bad\x00", "r" * 501, None):
        with assert_no_fsm_writes(chat):
            if text is None:
                await chat.feed(
                    photo=[
                        {"file_id": "x", "file_unique_id": "x", "width": 1, "height": 1}
                    ]
                )
            else:
                await chat.feed(text=text)
        assert chat.reply.text == labels.CORRECTION_HINTS["reason"]
        assert chat.buttons == {"Отмена": old}
        assert await chat.snapshot() == before
    reason = "x" * 500
    await chat.feed(text=f" {reason} ")
    token = chat.buttons["Подтвердить"].split(":")[-1]
    assert token != before[1]["token"]
    assert (
        chat.reply.text
        == f"Объявление: <code>{UUID(LISTING_ID)}</code>\nОграничить публичный показ объявления?"
    )
    after = await chat.snapshot()
    assert after == (
        "AdminListingStates:confirming_action",
        {**before[1], "reason": reason, "token": token},
    )
    assert await chat.click(old) == STALE
    await chat.feed(text="ignored")
    assert await chat.snapshot() == after
    assert (
        chat.identity.enter.await_count
        == chat.read.get_admin_listing_state.await_count
        == 1
    )
    assert not chat.lifecycle.mock_calls


@pytest.mark.anyio
@pytest.mark.parametrize("field", ["token", "operation", "listing_id"])
async def test_bad_reason_session(admin_chat: AdminChat, field: str) -> None:
    chat = admin_chat
    await chat.click(ACT)
    data = await chat.state.get_data()
    data[field] = []
    await chat.state.set_data(data)
    await chat.feed(text="private")
    assert await chat.snapshot() == (None, {})
    assert "Сеанс истёк" in chat.reply.text


@pytest.mark.anyio
@pytest.mark.parametrize("corrupt", [None, "listing_id", "token"])
async def test_cancel_reason(admin_chat: AdminChat, corrupt: str | None) -> None:
    chat = admin_chat
    await chat.click(ACT)
    assert await chat.click(f"alst:can:{TOKEN}") == STALE
    data = await chat.state.get_data()
    if corrupt:
        del data[corrupt]
        await chat.state.set_data(data)
    assert await chat.click(f"alst:can:{data.get('token', TOKEN)}") is None
    assert await chat.snapshot() == (None, {})
    assert ("Сеанс истёк" in chat.reply.text) == bool(corrupt)
    assert (
        chat.identity.enter.await_count
        == chat.read.get_admin_listing_state.await_count
        == (1 if corrupt else 2)
    )


@pytest.mark.anyio
@pytest.mark.parametrize("op", ["unpublish", "restrict", "unrestrict"])
@pytest.mark.parametrize("decision", ["ok", "no"])
@pytest.mark.parametrize(
    "bad",
    [
        {},
        *({"reason": r} for r in (None, 42, "", " ", "x" * 501, "x\ny", "a\x01")),
        {"reason": "private", "operation": []},
        {"reason": "private", "listing_id": "bad"},
        {"reason": "private", "token": None},
    ],
)
async def test_corrupt_confirmation(
    admin_chat: AdminChat, op: str, decision: str, bad: dict[str, object]
) -> None:
    chat = admin_chat
    await chat.state.set_state("AdminListingStates:confirming_action")
    await chat.state.set_data(
        {"token": TOKEN, "listing_id": LISTING_ID, "operation": op, **bad}
    )
    key = f"alst:cfm:{decision}:{TOKEN}"
    assert await chat.click(key) is None
    assert "Сеанс истёк" in chat.reply.text
    assert await chat.snapshot() == (None, {})
    assert await chat.click(key) == STALE
    assert (
        not chat.identity.mock_calls
        and not chat.read.mock_calls
        and not chat.lifecycle.mock_calls
    )


@pytest.mark.anyio
async def test_result_only_offers_selected_navigation() -> None:
    view = replace(
        nav.error_view(Code.FORBIDDEN),
        message="<private &>",
        options=(labels.LifecycleAction.BACK_TO_LISTING,),
        selected_listing_id=UUID(LISTING_ID),
    )
    message = MagicMock(spec=Message)
    message.answer = AsyncMock()
    await admin_render.show_action_result(message, view)
    reply = message.answer.await_args
    assert reply is not None
    assert reply.args[0] == "&lt;private &amp;&gt;"
    [[button]] = reply.kwargs["reply_markup"].inline_keyboard
    assert (button.text, button.callback_data) == (
        "К объявлению",
        f"alst:open:{LISTING_ID}",
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("active", "restricted", "op"),
    [
        (False, False, "unpublish"),
        (True, True, "restrict"),
        (True, False, "unrestrict"),
    ],
)
async def test_action_rechecks_availability(
    admin_chat: AdminChat, active: bool, restricted: bool, op: str
) -> None:
    chat = admin_chat
    listing = replace(make_listing_state(), owner_user_id=UUID(int=99))
    chat.read.get_admin_listing_state.return_value = listing
    await chat.click(ACT)
    chat.read.get_admin_listing_state.return_value = replace(
        listing,
        is_active=active,
        is_restricted=restricted,
        is_public_eligible=active and not restricted,
    )
    key = f"alst:act:{op}:{LISTING_ID}"
    assert await chat.click(key) is None
    assert key not in chat.buttons.values() and "Обновить" in chat.buttons
    assert await chat.snapshot() == (None, {})
    assert chat.read.get_admin_listing_state.await_count == 2
    assert not chat.lifecycle.mock_calls
