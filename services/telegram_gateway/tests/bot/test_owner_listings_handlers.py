"""Owner listing callbacks through a real dispatcher and audited FSM."""

import re
from dataclasses import fields, replace
from html import escape
from pathlib import Path
from runpy import run_path
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest

from telegram_gateway.bot.entry_handlers import create_entry_router
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import (
    GatewayContractError,
    GatewayEntryResponse,
    GatewayRegistrationState,
    GatewayUserSummary,
)
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.listings import draft_contract as draft
from telegram_gateway.listings import lifecycle_contract as lifecycle
from telegram_gateway.listings.application.drafts import ListingDraftInteractionService
from telegram_gateway.listings.application.lifecycle import (
    ListingLifecycleInteractionService,
)
from telegram_gateway.listings.domain import lifecycle_navigation as nav
from telegram_gateway.listings.moderation_responses import (
    GatewayListingStatus as Status,
)
from telegram_gateway.listings.moderation_responses import (
    GatewayModerationListingState as ListingState,
)
from telegram_gateway.listings.read_contract import (
    OWNER_LISTINGS_MAX_OFFSET,
    GatewayOwnerListingPage,
    GatewayOwnerListingSummary,
)

pytestmark = pytest.mark.anyio
TESTS = Path(__file__).parents[1]
DRAFTS = run_path(str(TESTS / "bot/test_draft_submission.py"))
CORE = run_path(str(TESTS / "listings/test_lifecycle_interaction.py"))
LISTING, OWNER, TRACE = CORE["LISTING"], CORE["OWNER"], DRAFTS["TRACE"]
TITLE = "A & B <test>"
DRAFT, APPROVED, ACTIVE = (CORE[key] for key in ("DRAFT", "APPROVED", "ACTIVE"))
PENDING = replace(
    DRAFT, status=Status.PENDING_MODERATION, active_submission_id=CORE["SUBMISSION"]
)
REJECTED = replace(DRAFT, status=Status.REJECTED)
RESTRICTED = replace(APPROVED, is_restricted=True)
OPEN = f"olst:open:{LISTING.hex}"
LIST = "olst:list:all:0"
MENU = "olst:menu"
UNAVAILABLE = "Эта кнопка недоступна."
STALE = "Эта кнопка устарела или недоступна."
CONFIRMING = "OwnerListingStates:confirming_action"
BACK = "К объявлению"
BACK_LIST = "К списку объявлений"
MAIN = "В главное меню"
SUBMIT = "Отправить на модерацию"
EDIT = "Редактировать"
FILTERS = [
    ("all", "Все", None),
    ("draft", "Черновики", Status.DRAFT),
    ("pending", "На модерации", Status.PENDING_MODERATION),
    ("approved", "Одобрено", Status.APPROVED),
    ("rejected", "Отклонено", Status.REJECTED),
]
ACTIONS = {
    "withdraw": (PENDING, "Отозвать заявку", "withdraw_submission"),
    "unpublish": (ACTIVE, "Снять с показа", "unpublish_listing"),
    "republish": (APPROVED, "Вернуть к показу", "republish_listing"),
    "submit": (DRAFT, SUBMIT, "submit_draft"),
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class OwnerChat(DRAFTS["SubmissionChat"]):
    async def prompt(self, op: str) -> tuple[str, str]:
        assert await self.click(token=f"olst:act:{op}:{LISTING.hex}") is None
        confirm, cancel = self.buttons["Подтвердить"], self.buttons["Отмена"]
        token = confirm.removeprefix("olst:cfm:ok:")
        assert re.fullmatch("[0-9a-f]{16}", token)
        assert cancel == f"olst:cfm:no:{token}"
        assert token not in self.reply.text
        assert await self.state.get_state() == CONFIRMING
        assert await self.state.get_data() == {
            "listing_id": LISTING.hex,
            "operation": op,
            "token": token,
        }
        return confirm, cancel


def editable(
    state: ListingState = DRAFT, *, complete: bool = True
) -> lifecycle.GatewayEditableListing:
    return replace(CORE["editable"](state, complete=complete), title=TITLE)


def summary(state: ListingState = DRAFT) -> GatewayOwnerListingSummary:
    values = {field.name: getattr(state, field.name) for field in fields(state)}
    return GatewayOwnerListingSummary(
        **values, title=TITLE, is_ready_for_submission=True, created_at=state.updated_at
    )


@pytest.fixture
def chat() -> OwnerChat:
    from telegram_gateway.bot.owner_listings_handlers import (
        create_owner_listings_router,
    )

    chat = OwnerChat()
    chat.storage = DRAFTS["AuditedStorage"]()
    chat.dispatcher.fsm.storage = chat.storage
    chat.state = chat.dispatcher.fsm.get_context(bot=chat.bot, chat_id=123, user_id=123)
    chat.read = AsyncMock()
    chat.read.get_own_listing.return_value = editable()
    chat.read.list_own_listings.side_effect = lambda _actor, **kwargs: (
        GatewayOwnerListingPage((summary(),), False, kwargs["limit"], kwargs["offset"])
    )
    chat.port = AsyncMock(spec=lifecycle.ListingLifecycleGatewayPort)
    chat.draft_port = AsyncMock(spec=draft.ListingDraftGatewayPort)
    chat.submissions = AsyncMock(spec=draft.ListingSubmissionGatewayPort)
    chat.identity = AsyncMock()
    chat.identity.enter.return_value = GatewayEntryResponse(
        GatewayRegistrationState.REGISTERED_CURRENT,
        GatewayUserSummary(OWNER, "Владелец"),
    )
    entry = EntryInteractionService(chat.identity)
    chat.dispatcher.include_router(
        create_owner_listings_router(
            chat.read,
            ListingLifecycleInteractionService(chat.port),
            ListingDraftInteractionService(
                chat.draft_port, submission_port=chat.submissions
            ),
            entry,
        )
    )
    chat.dispatcher.include_router(create_entry_router(entry, DRAFTS["SETTINGS"]))
    return chat


@pytest.mark.parametrize("entry", ["nav:my_listings", "drf:act:back_to_drafts"])
async def test_entry_opens_owner_hub(chat: OwnerChat, entry: str) -> None:
    await chat.state.set_state("DraftStates:editing")
    await chat.state.set_data({"active": True})
    assert await chat.click(token=entry) is None
    chat.read.list_own_listings.assert_awaited_once_with(
        CORE["ACTOR"], status=None, limit=5, offset=0, correlation_id=TRACE
    )
    assert chat.buttons["[Черновик] " + TITLE] == OPEN
    assert chat.buttons["Создать объявление"] == "drf:act:create_draft"
    assert chat.buttons[MAIN] == MENU
    assert chat.buttons["Обновить"] == LIST
    assert "Все" in chat.reply.text and "1" in chat.reply.text
    assert await chat.state.get_state() is None and await chat.state.get_data() == {}
    await chat.click(token=OPEN)
    assert escape(TITLE) in chat.reply.text and TITLE not in chat.reply.text


@pytest.mark.parametrize("key,label,status", FILTERS)
async def test_filter_refresh_and_expired_page(
    chat: OwnerChat, key: str, label: str, status: Status | None
) -> None:
    listing = summary(
        DRAFT
        if status is None
        else next(
            state
            for state in (DRAFT, PENDING, APPROVED, REJECTED)
            if state.status is status
        )
    )
    chat.read.list_own_listings.side_effect = [
        GatewayOwnerListingPage((), False, 5, 5),
        GatewayOwnerListingPage((listing,), False, 5, 0),
        GatewayOwnerListingPage((), False, 5, 0),
    ]
    await chat.click(token=f"olst:list:{key}:5")
    assert [
        call.kwargs["offset"] for call in chat.read.list_own_listings.await_args_list
    ] == [5, 0]
    assert chat.buttons["Обновить"] == f"olst:list:{key}:0"
    assert all(
        chat.buttons[name] == f"olst:list:{filter_key}:0"
        for filter_key, name, _ in FILTERS
    )
    assert label in chat.reply.text and "Назад" not in chat.buttons
    await chat.click(label="Обновить")
    assert (
        "У вас пока нет объявлений" if key == "all" else "с таким статусом"
    ) in chat.reply.text
    assert [
        call.kwargs["status"] for call in chat.read.list_own_listings.await_args_list
    ] == [status] * 3


@pytest.mark.parametrize(
    "offset,forward",
    [
        (0, True),
        (5, True),
        (OWNER_LISTINGS_MAX_OFFSET - 5, True),
        (OWNER_LISTINGS_MAX_OFFSET - 4, False),
        (OWNER_LISTINGS_MAX_OFFSET, False),
    ],
)
async def test_pagination_callback_boundaries(
    chat: OwnerChat, offset: int, forward: bool
) -> None:
    long_title = "🧰" * 120
    chat.read.list_own_listings.side_effect = [
        GatewayOwnerListingPage(
            tuple(
                replace(
                    summary(), title=long_title + str(index), listing_id=UUID(int=index)
                )
                for index in range(5, 0, -1)
            ),
            True,
            5,
            offset,
        ),
        GatewayOwnerListingPage((summary(),), False, 5, offset + 5),
    ]
    await chat.click(token=f"olst:list:all:{offset}")
    listing_buttons = [
        button
        for row in chat.reply.reply_markup.inline_keyboard
        for button in row
        if button.callback_data.startswith("olst:open:")
    ]
    assert len(listing_buttons) == 5
    assert all(
        len(button.text.encode("utf-16-le")) // 2 <= 64 for button in listing_buttons
    )
    assert chat.buttons.get("Назад") == (
        f"olst:list:all:{max(0, offset - 5)}" if offset else None
    )
    if forward:
        assert chat.buttons["Вперёд"] == f"olst:list:all:{offset + 5}"
        await chat.click(label="Вперёд")
        assert "Вперёд" not in chat.buttons
        assert chat.buttons["Назад"] == f"olst:list:all:{offset}"
    else:
        assert "Вперёд" not in chat.buttons


@pytest.mark.parametrize(
    "state,complete,buttons",
    [
        (DRAFT, False, {EDIT}),
        (DRAFT, True, {EDIT, SUBMIT}),
        (PENDING, True, {"Отозвать заявку"}),
        (ACTIVE, True, {EDIT, "Снять с показа"}),
        (APPROVED, True, {EDIT, "Вернуть к показу"}),
        (RESTRICTED, True, {EDIT}),
        (REJECTED, False, {EDIT}),
        (REJECTED, True, {EDIT, SUBMIT}),
    ],
)
async def test_detail_actions(
    chat: OwnerChat, state: ListingState, complete: bool, buttons: set[str]
) -> None:
    chat.read.get_own_listing.return_value = editable(state, complete=complete)
    await chat.click(token=OPEN)
    chat.read.get_own_listing.assert_awaited_once_with(
        CORE["ACTOR"], LISTING, correlation_id=TRACE
    )
    assert chat.buttons.keys() == buttons | {BACK_LIST, MAIN}
    assert "координаты сохранены" in chat.reply.text
    assert chat.buttons[BACK_LIST] == LIST and chat.buttons[MAIN] == MENU
    if EDIT in buttons:
        assert chat.buttons[EDIT] == f"olst:edit:{LISTING.hex}"
    for op, (_, label, _) in ACTIONS.items():
        if label in buttons:
            assert chat.buttons[label] == f"olst:act:{op}:{LISTING.hex}"
    assert not chat.draft_port.mock_calls


@pytest.mark.parametrize("chunk", ["<>&\"'", "🧰", "<🧰>&\"'"])
async def test_maximum_content_fits_escaped_utf16_limit(
    chat: OwnerChat, chunk: str
) -> None:
    def maximum(size: int) -> str:
        return (chunk * size)[:size]

    chat.read.get_own_listing.return_value = replace(
        editable(RESTRICTED),
        title=maximum(120),
        description=maximum(4000),
        rental_terms=maximum(2000),
    )
    await chat.click(token=OPEN)
    text = chat.reply.text
    assert escape(maximum(120)) in text
    assert escape(chunk * 3) in text and "…" in text
    assert len(text.encode("utf-16-le")) // 2 < 4096
    assert "Ограничение препятствует" in text


@pytest.mark.parametrize("code", list(Code))
@pytest.mark.parametrize(
    "callback,method",
    [
        (LIST, "list_own_listings"),
        (OPEN, "get_own_listing"),
        (f"olst:act:submit:{LISTING.hex}", "get_own_listing"),
    ],
)
async def test_read_failures_are_safe(
    chat: OwnerChat, code: Code, callback: str, method: str
) -> None:
    getattr(chat.read, method).side_effect = GatewayContractError(code)
    await chat.click(token=callback)
    assert "могло измениться" not in chat.reply.text
    assert "результат действия" not in chat.reply.text
    assert chat.buttons == {BACK_LIST: LIST, MAIN: MENU}
    assert not chat.port.mock_calls and not chat.submissions.mock_calls


@pytest.mark.parametrize(
    "callback",
    [
        "olst:bad",
        "olst:menu:extra",
        "olst:" + "я" * 31,
        "olst:open:" + "F" * 32,
        "olst:open:" + "a" * 31,
        "olst:list:invalid:0",
        "olst:list:all:-1",
        "olst:list:all:01",
        "olst:list:all:١",
        "olst:list:all:9223372036854775808",
        f"olst:act:edit:{LISTING.hex}",
        f"olst:act:submit:{LISTING.hex}\n",
        "olst:cfm:ok:invalid",
        "olst:cfm:maybe:0123456789abcdef",
    ],
)
async def test_malformed_callbacks(chat: OwnerChat, callback: str) -> None:
    assert await chat.click(token=callback) == UNAVAILABLE
    assert not chat.read.mock_calls and not chat.storage.writes


@pytest.mark.parametrize(
    "state",
    [
        "RegistrationStates:waiting_display_name",
        "ProfileStates:waiting_name",
        "DraftStates:waiting_title",
        "ModerationStates:waiting_reason",
    ],
)
async def test_unrelated_state_survives_owner_callbacks(
    chat: OwnerChat, state: str
) -> None:
    await chat.state.set_state(state)
    await chat.state.set_data({"keep": "active session"})
    chat.storage.writes.clear()
    for callback in (OPEN, LIST, f"olst:act:submit:{LISTING.hex}"):
        assert await chat.click(token=callback) == UNAVAILABLE
    assert await chat.state.get_data() == {"keep": "active session"}
    assert await chat.state.get_state() == state
    assert not chat.storage.writes and not chat.read.mock_calls


@pytest.mark.parametrize("kind", ["group", "bot", "private"])
async def test_messages_and_untrusted_updates(chat: OwnerChat, kind: str) -> None:
    confirm, _ = await chat.prompt("submit")
    if kind == "group":
        chat.chat["type"] = "group"
    elif kind == "bot":
        chat.sender["is_bot"] = True
    chat.read.reset_mock()
    chat.storage.writes.clear()
    if kind != "private":
        for callback in (LIST, OPEN, confirm):
            await chat.feed(callback=callback)
            chat.session.assert_not_awaited()
        await chat.feed(text="/start")
        chat.session.assert_not_awaited()
    await chat.feed(text="Лишний текст")
    chat.session.assert_not_awaited()
    assert await chat.state.get_state() == CONFIRMING
    assert not chat.storage.writes and not chat.read.mock_calls
    assert not chat.identity.mock_calls


@pytest.mark.parametrize("path", ["/start", MENU, LIST, OPEN])
async def test_navigation_clears_active_confirmation(
    chat: OwnerChat, path: str
) -> None:
    confirm, _ = await chat.prompt("submit")
    if path == "/start":
        await chat.feed(text=path)
    else:
        await chat.click(token=path)
    assert await chat.state.get_state() is None and await chat.state.get_data() == {}
    assert await chat.click(token=confirm) == STALE


@pytest.mark.parametrize(
    "op,state,complete",
    [
        ("withdraw", DRAFT, True),
        ("republish", RESTRICTED, True),
        ("unpublish", APPROVED, True),
        ("submit", DRAFT, False),
        ("submit", ACTIVE, True),
    ],
)
async def test_ineligible_action_reloads_detail_without_mutating(
    chat: OwnerChat, op: str, state: ListingState, complete: bool
) -> None:
    await chat.prompt("submit")
    chat.read.reset_mock()
    chat.read.get_own_listing.return_value = editable(state, complete=complete)
    await chat.click(token=f"olst:act:{op}:{LISTING.hex}")
    assert escape(TITLE) in chat.reply.text
    assert chat.buttons.keys().isdisjoint({"Подтвердить", "Отмена"})
    chat.read.get_own_listing.assert_awaited_once()
    assert not chat.port.mock_calls and not chat.submissions.mock_calls
    assert await chat.state.get_state() is None and await chat.state.get_data() == {}


async def test_stale_token_preserves_new_confirmation(chat: OwnerChat) -> None:
    with patch("secrets.token_hex", side_effect=["ab" * 8, "cd" * 8]):
        first, _ = await chat.prompt("submit")
        second, _ = await chat.prompt("submit")
    chat.storage.writes.clear()
    chat.read.reset_mock()
    assert await chat.click(token=first) == STALE
    assert not chat.storage.writes and not chat.read.mock_calls
    assert (await chat.state.get_data())["token"] == second.split(":")[-1]
    assert not chat.port.mock_calls and not chat.submissions.mock_calls


@pytest.mark.parametrize(
    "changes",
    [
        {"listing_id": None},
        {"listing_id": "bad"},
        {"operation": []},
        {"operation": "admin"},
        {"token": None},
        {"token": "malformed"},
    ],
)
async def test_corrupted_current_confirmation_is_cleared(
    chat: OwnerChat, changes: dict[str, object]
) -> None:
    confirm, _ = await chat.prompt("submit")
    await chat.state.update_data(changes)
    chat.read.reset_mock()
    chat.storage.writes.clear()
    await chat.click(token=confirm)
    assert "Сеанс подтверждения истёк" in chat.reply.text
    assert chat.buttons == {BACK_LIST: LIST}
    assert chat.storage.writes == [None, {}]
    assert (
        not chat.read.mock_calls
        and not chat.port.mock_calls
        and not chat.submissions.mock_calls
    )


async def test_clear_failure_aborts_mutation(chat: OwnerChat) -> None:
    confirm, _ = await chat.prompt("submit")
    chat.read.reset_mock()
    with patch.object(
        chat.storage, "set_data", side_effect=RuntimeError("storage failure")
    ):
        with pytest.raises(RuntimeError, match="storage failure"):
            await chat.click(token=confirm)
    assert not chat.read.mock_calls and not chat.submissions.mock_calls


@pytest.mark.parametrize(
    "op,state",
    [("submit", REJECTED)] + [(op, state) for op, (state, _, _) in ACTIONS.items()],
)
async def test_cancel_reloads_authoritative_detail(
    chat: OwnerChat, op: str, state: ListingState
) -> None:
    chat.read.get_own_listing.return_value = editable(state)
    confirm, cancel = await chat.prompt(op)
    await chat.click(token=cancel)
    assert escape(TITLE) in chat.reply.text
    assert chat.read.get_own_listing.await_count == 2
    assert chat.storage.writes[-2:] == [None, {}]
    assert await chat.click(token=confirm) == STALE
    assert (
        not chat.draft_port.mock_calls
        and not chat.port.mock_calls
        and not chat.submissions.mock_calls
    )


@pytest.mark.parametrize("op", ACTIONS)
@pytest.mark.parametrize(
    "code", [Code.UNAVAILABLE, Code.INVALID_RESPONSE, Code.RATE_LIMITED]
)
async def test_mutation_outcomes_clear_first_and_never_replay(
    chat: OwnerChat, op: str, code: Code
) -> None:
    state, _, method = ACTIONS[op]
    chat.read.get_own_listing.return_value = editable(state)
    confirm, _ = await chat.prompt(op)
    mutation = getattr(chat.submissions if op == "submit" else chat.port, method)
    chat.storage.writes.clear()
    token = confirm.split(":")[-1]

    async def fail(*args: object, **kwargs: object) -> None:
        assert chat.storage.writes == [None, {}]
        assert (
            await chat.state.get_state() is None and await chat.state.get_data() == {}
        )
        assert token not in repr((args, kwargs))
        raise GatewayContractError(code)

    mutation.side_effect = fail
    await chat.click(token=confirm)
    expected = (
        "Слишком много"
        if code is Code.RATE_LIMITED
        else "Не удалось подтвердить результат"
    )
    assert expected in chat.reply.text
    if op == "submit":
        assert chat.buttons == {BACK: OPEN, BACK_LIST: LIST}
    assert await chat.click(token=confirm) == STALE
    mutation.assert_awaited_once()
    chat.read.get_own_listing.assert_awaited_once()


@pytest.mark.parametrize(
    "source",
    [
        "selected_listing_id",
        "edit_result",
        "withdrawal_result",
        "availability_result",
        "editable_listing",
        "listing_state",
        None,
    ],
)
def test_back_to_listing_resolves_validated_result(source: str | None) -> None:
    from telegram_gateway.bot.owner_listings_rendering import resolve_view_listing_id

    options = (nav.Action.BACK_TO_LISTING,)
    view = nav.LifecycleView(nav.Screen.EDIT_RESULT, "", options)
    candidates = {
        "selected_listing_id": LISTING,
        "edit_result": lifecycle.GatewayListingEditResult(editable(), True, False),
        "withdrawal_result": lifecycle.GatewaySubmissionWithdrawalResult(
            DRAFT, CORE["SUBMITTED"]
        ),
        "availability_result": lifecycle.GatewayAvailabilityChangeResult(
            APPROVED, True, None
        ),
        "editable_listing": editable(),
        "listing_state": DRAFT,
    }
    assert resolve_view_listing_id(
        replace(view, **{source: candidates[source]} if source else {})
    ) == (LISTING if source else None)
    other = UUID(int=456)
    assert (
        resolve_view_listing_id(
            replace(view, **(candidates | {"selected_listing_id": other}))
        )
        == other
    )


@pytest.mark.parametrize("callback", [OPEN, f"olst:act:submit:{LISTING.hex}"])
async def test_invalid_detail_projection_does_not_render_content_or_actions(
    chat: OwnerChat, callback: str
) -> None:
    chat.read.get_own_listing.return_value = replace(editable(), is_active=True)
    await chat.click(token=callback)
    assert "Не удалось загрузить" in chat.reply.text
    assert escape(TITLE) not in chat.reply.text
    assert chat.buttons == {BACK_LIST: LIST, MAIN: MENU}
    assert not chat.storage.writes


async def test_lifecycle_result_without_identifier_omits_detail_button(
    chat: OwnerChat,
) -> None:
    from aiogram.types import Message

    from telegram_gateway.bot.owner_listings_rendering import show_lifecycle_result

    message = Message.model_validate(
        {"message_id": 1, "date": 123, "chat": chat.chat},
        context={"bot": chat.bot},
    )
    view = nav.LifecycleView(
        nav.Screen.ERROR,
        "Проверьте <объявление>",
        (
            nav.Action.BACK_TO_LISTING,
            nav.Action.BACK_TO_LISTINGS,
            nav.Action.BACK_TO_MAIN_MENU,
        ),
    )
    await show_lifecycle_result(message, view)
    assert chat.reply.text == "Проверьте &lt;объявление&gt;"
    assert chat.buttons == {BACK_LIST: LIST, MAIN: MENU}


async def test_explicit_menu_cancels_an_unrelated_session(chat: OwnerChat) -> None:
    await chat.state.set_state("RegistrationStates:waiting_display_name")
    await chat.state.set_data({"keep": "registration session"})
    assert await chat.click(token=MENU) is None
    assert chat.storage.writes[-2:] == [None, {}]
    chat.identity.enter.assert_awaited_once()
    assert not chat.read.mock_calls


async def test_start_rechecks_authoritative_state_before_replacing_confirmation(
    chat: OwnerChat,
) -> None:
    confirm, _ = await chat.prompt("submit")
    active = await chat.state.get_data()

    async def newly_ineligible(
        *args: object, **kwargs: object
    ) -> lifecycle.GatewayEditableListing:
        assert await chat.state.get_data() == active
        return editable(PENDING)

    chat.read.get_own_listing.side_effect = newly_ineligible
    await chat.click(token=f"olst:act:submit:{LISTING.hex}")
    assert chat.buttons["Отозвать заявку"] == f"olst:act:withdraw:{LISTING.hex}"
    assert await chat.click(token=confirm) == STALE
