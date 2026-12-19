"""Telegram listing moderation decisions through the native FSM."""

from dataclasses import replace
from html import escape
from pathlib import Path
from runpy import run_path
from unittest.mock import AsyncMock, MagicMock, call
from uuid import UUID

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.storage.base import StorageKey
from aiogram.methods import AnswerCallbackQuery, SendMessage, SendPhoto
from redis.asyncio import Redis

# Pytest's importlib mode registers the sibling test module.
from services.telegram_gateway.tests.bot.test_listing_moderation_handlers import (  # ty: ignore[import-not-found]
    ENTER,
    MAIN,
    NOW,
    REFRESH,
    SETTINGS,
    TRACE,
    AuditedStorage,
    Chat,
    ModerationChat,
    RecordingTransport,
    buttons,
    entry,
    open_token,
)

from telegram_gateway.bot.app import create_gateway_runtime
from telegram_gateway.bot.listing_moderation_steps import (
    ListingModerationStates as States,
)
from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.listings import moderation_contract as dto
from telegram_gateway.listings.domain import moderation_navigation as nav
from telegram_gateway.listings.infrastructure.moderation_client import (
    HttpListingModerationGatewayClient,
)

pytestmark = pytest.mark.anyio
STALE = "Эта кнопка устарела или недоступна."
EXPIRED = "Сеанс модерации истёк. Откройте заявку заново."
SECRET = "private decision note <&>"
REASON = "Уточните <условия> & состояние."


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.parametrize("operation", ["approve", "reject"])
async def test_decision_requires_completed_inspection(operation: str) -> None:
    chat = ModerationChat()
    await chat.feed(f"lmod:{operation}:0123456789abcdef")
    [answer] = chat.methods
    assert isinstance(answer, AnswerCallbackQuery)
    assert answer.text == STALE
    assert chat.marketplace.mock_calls == []
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}


async def test_inspection_binds_decision_buttons_to_persisted_context() -> None:
    chat = ModerationChat()
    chat.marketplace.list_queue.return_value = (entry(1, ()),)
    await chat.feed(open_token(1))

    data = await chat.state.get_data()
    token = data["inspection_token"]
    assert data == {
        "inspection_token": token,
        "submission_id": "0" * 31 + "1",
        "content_version": 1,
    }
    assert buttons(chat.texts[-1])[f"lmod:approve:{token}"] == "Одобрить"
    assert buttons(chat.texts[-1])[f"lmod:reject:{token}"] == "Отклонить"


def button(chat: Chat, label: str) -> str:
    return next(
        token for token, text in buttons(chat.texts[-1]).items() if text == label
    )


async def snapshot(chat: Chat) -> tuple[str | None, dict[str, object]]:
    return await chat.state.get_state(), await chat.state.get_data()


def assert_stale(chat: Chat) -> None:
    [answer] = chat.methods
    assert isinstance(answer, AnswerCallbackQuery)
    assert answer.text == STALE


async def inspect(chat: Chat, number: int = 1) -> dict[str, str]:
    await chat.feed(open_token(number))
    return {
        "approve": button(chat, "Одобрить"),
        "reject": button(chat, "Отклонить"),
    }


async def start_decision(chat: Chat, operation: str, number: int = 1) -> str:
    inspection = await inspect(chat, number)
    await chat.feed(inspection[operation])
    return button(chat, "Отменить").split(":")[-1]


async def enter_reason(chat: Chat, *, reason: str = REASON) -> None:
    await chat.feed(
        button(chat, nav.REJECTION_REASON_LABELS[dto.GatewayRejectionReasonCode.OTHER])
    )
    await chat.feed(None, text=f"  {reason}  ")


async def confirm_button(chat: Chat, note: str | None = SECRET) -> str:
    if note is None:
        await chat.feed(button(chat, "Без заметки"))
    else:
        await chat.feed(None, text=f"  {note}  ")
    return button(chat, "Подтвердить решение")


@pytest.mark.parametrize("operation", ["approve", "reject"])
async def test_failed_photo_invalidates_previous_inspection(operation: str) -> None:
    chat = ModerationChat()
    chat.marketplace.list_queue.return_value = (entry(1),)
    old = await inspect(chat)

    async def send(_bot: Bot, method: object, **_kwargs: object) -> None:
        if isinstance(method, SendPhoto) and method.caption == "Фото 1/10":
            raise TelegramBadRequest(method, "fake private diagnostic")

    chat.request.side_effect = send
    await chat.feed(open_token(1))
    assert "Осмотр неполный" in chat.texts[-1].text
    assert set(buttons(chat.texts[-1]).values()) == {
        "К очереди модерации",
        "В главное меню",
    }
    assert await snapshot(chat) == (None, {})
    chat.marketplace.reset_mock()
    for token in (old[operation], f"lmod:{operation}:0123456789abcdef"):
        await chat.feed(token)
        assert_stale(chat)
        assert await snapshot(chat) == (None, {})
    assert chat.marketplace.mock_calls == []


async def test_inspection_buttons_are_sent_only_after_persistence() -> None:
    chat = ModerationChat()
    chat.marketplace.list_queue.return_value = (entry(1),)

    async def send(_bot: Bot, method: object, **_kwargs: object) -> None:
        if isinstance(method, SendMessage) and method.reply_markup is not None:
            step, data = await snapshot(chat)
            assert step == States.inspected
            assert f"lmod:approve:{data['inspection_token']}" in buttons(method)
        else:
            assert await snapshot(chat) == (None, {})

    chat.request.side_effect = send
    await inspect(chat)


@pytest.mark.parametrize("replacement", ["other", "start", "ttl"])
async def test_old_inspection_token_preserves_newer_or_cleared_state(
    replacement: str,
) -> None:
    chat = ModerationChat()
    chat.marketplace.list_queue.return_value = (entry(1, ()), entry(2, ()))
    old = await inspect(chat)
    if replacement == "other":
        await inspect(chat, 2)
    elif replacement == "start":
        await chat.feed(None)
    else:
        await chat.state.clear()
    current = await snapshot(chat)
    chat.marketplace.reset_mock()
    for token in old.values():
        await chat.feed(token)
        assert_stale(chat)
        assert await snapshot(chat) == current
    assert chat.marketplace.mock_calls == []


async def test_start_revalidates_once_and_consumes_inspection_token() -> None:
    chat = ModerationChat()
    chat.marketplace.list_queue.return_value = (entry(1, ()),)
    inspection = await inspect(chat)
    _, checked = await snapshot(chat)
    await chat.feed(inspection["approve"])
    step, data = await snapshot(chat)
    assert step == States.waiting_approval_note
    token = data["token"]
    assert token != checked["inspection_token"]
    assert data == {
        "token": token,
        "operation": "approve",
        "submission_id": UUID(int=1).hex,
    }
    for old in inspection.values():
        await chat.feed(old)
        assert_stale(chat)
        assert await snapshot(chat) == (step, data)
    assert (
        chat.marketplace.mock_calls
        == [call.list_queue(Actor(123), correlation_id=TRACE)] * 2
    )


@pytest.mark.parametrize("field", ["submission_id", "content_version"])
async def test_fresh_inspection_mismatch_requires_queue_refresh(
    field: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = ModerationChat()
    original = entry(1, ())
    chat.marketplace.list_queue.return_value = (original,)
    inspection = await inspect(chat)
    changed = replace(
        original.submission, **{field: UUID(int=2) if field == "submission_id" else 2}
    )
    fresh = AsyncMock(
        return_value=nav.submission_view(replace(original, submission=changed))
    )
    monkeypatch.setattr(chat.service, "open_submission", fresh)
    chat.marketplace.reset_mock()

    await chat.feed(inspection["approve"])

    fresh.assert_awaited_once_with(Actor(123), UUID(int=1), correlation_id=TRACE)
    assert await snapshot(chat) == (None, {})
    assert chat.texts[-1].text == nav.error_view(Code.CONFLICT).message
    assert set(buttons(chat.texts[-1])) == {REFRESH, MAIN}
    assert chat.marketplace.mock_calls == []


@pytest.mark.parametrize(
    "code", [Code.FORBIDDEN, Code.NOT_FOUND, Code.UNAVAILABLE, Code.INVALID_RESPONSE]
)
async def test_marketplace_error_on_revalidation_clears_session(code: Code) -> None:
    chat = ModerationChat()
    chat.marketplace.list_queue.return_value = (entry(1, ()),)
    inspection = await inspect(chat)
    chat.marketplace.list_queue.side_effect = GatewayContractError(code, TRACE)

    await chat.feed(inspection["reject"])

    assert await snapshot(chat) == (None, {})
    expected = nav.error_view(code)
    assert chat.texts[-1].text == expected.message
    assert set(buttons(chat.texts[-1]).values()) == {
        action.value for action in expected.options
    }
    assert (
        chat.marketplace.mock_calls
        == [call.list_queue(Actor(123), correlation_id=TRACE)] * 2
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("submission_id", "bad"),
        ("content_version", True),
        ("content_version", 0),
        ("content_version", "1"),
    ],
)
async def test_matching_callback_clears_corrupted_inspection(
    field: str, value: object
) -> None:
    chat = ModerationChat()
    chat.marketplace.list_queue.return_value = (entry(1, ()),)
    inspection = await inspect(chat)
    await chat.state.update_data({field: value})
    chat.marketplace.reset_mock()

    await chat.feed(inspection["approve"])

    assert chat.texts[-1].text == EXPIRED
    assert await snapshot(chat) == (None, {})
    assert chat.marketplace.mock_calls == []


@pytest.mark.parametrize(
    ("operation", "number"), [("reject", 1), ("approve", 2), ("approve", 1)]
)
async def test_old_confirmation_preserves_newer_decision(
    operation: str, number: int
) -> None:
    chat = ModerationChat()
    chat.marketplace.list_queue.return_value = (entry(1, ()), entry(2, ()))
    await start_decision(chat, "approve")
    old = await confirm_button(chat)
    await start_decision(chat, operation, number)
    if operation == "reject":
        await enter_reason(chat)
    await confirm_button(chat, "different internal note")
    current = await snapshot(chat)
    chat.marketplace.reset_mock()

    await chat.feed(old)

    assert_stale(chat)
    assert await snapshot(chat) == current
    assert chat.marketplace.mock_calls == []


@pytest.mark.parametrize(
    ("operation", "callback"),
    [
        ("reject", "reason:{token}:OTHER"),
        ("approve", "skip:{token}"),
        ("approve", "cancel:{token}"),
    ],
)
async def test_stale_step_buttons_preserve_current_state(
    operation: str, callback: str
) -> None:
    chat = ModerationChat()
    chat.marketplace.list_queue.return_value = (entry(1, ()),)
    previous = await start_decision(chat, operation)
    current = await start_decision(chat, operation)
    active = await snapshot(chat)
    chat.marketplace.reset_mock()

    await chat.feed("lmod:" + callback.format(token=previous))
    assert_stale(chat)
    assert await snapshot(chat) == active
    assert current != previous
    assert chat.marketplace.mock_calls == []


async def test_confirmation_with_matching_token_and_wrong_operation_is_stale() -> None:
    chat = ModerationChat()
    chat.marketplace.list_queue.return_value = (entry(1, ()),)
    token = await start_decision(chat, "reject")
    await enter_reason(chat)
    await confirm_button(chat)
    active = await snapshot(chat)
    chat.marketplace.reset_mock()

    await chat.feed(f"lmod:confirm:approve:{token}")

    assert_stale(chat)
    assert await snapshot(chat) == active
    assert chat.marketplace.mock_calls == []


@pytest.mark.parametrize(
    "token",
    [
        "lmod:approve:" + "A" * 16,
        "lmod:skip:" + "a" * 16 + ":extra",
        "lmod:confirm:publish:" + "a" * 16,
        "lmod:reason:" + "a" * 16 + ":UNKNOWN",
        "lmod:reason:" + "a" * 16 + ":" + "A" * 40,
    ],
)
async def test_malformed_decision_button_preserves_current_state(token: str) -> None:
    chat = ModerationChat()
    chat.marketplace.list_queue.return_value = (entry(1, ()),)
    await start_decision(chat, "reject")
    active = await snapshot(chat)
    chat.marketplace.reset_mock()
    await chat.feed(token)
    assert chat.marketplace.mock_calls == []
    assert await snapshot(chat) == active
    assert isinstance(chat.methods[0], AnswerCallbackQuery)


@pytest.mark.parametrize(
    ("event", "field", "value"),
    [
        ("reason_text", "submission_id", None),
        ("reason_text", "reason_code", "UNKNOWN"),
        ("reason_text", "token", None),
        ("note", "reason_text", "x"),
        ("skip", "reason_text", "bad\nreason"),
        ("confirm", "submission_id", "invalid"),
        ("confirm", "reason_code", None),
        ("confirm", "reason_text", 42),
        ("confirm", "operation", "approve"),
        ("confirm", "internal_note", "x" * 1001),
        ("confirm", "internal_note", None),
    ],
)
async def test_corrupted_current_decision_is_cleared(
    event: str, field: str, value: object
) -> None:
    chat = ModerationChat()
    chat.marketplace.list_queue.return_value = (entry(1, ()),)
    token = await start_decision(chat, "reject")
    await chat.feed(f"lmod:reason:{token}:OTHER")
    if event != "reason_text":
        await chat.feed(None, text=REASON)
    if event == "confirm":
        await confirm_button(chat)
    _, data = await snapshot(chat)
    if value is None:
        del data[field]
    else:
        data[field] = value
    await chat.state.set_data(data)
    chat.marketplace.reset_mock()

    callbacks = {
        "confirm": f"lmod:confirm:reject:{token}",
        "skip": f"lmod:skip:{token}",
    }
    await chat.feed(callbacks.get(event), text="Текст для проверки")

    assert await snapshot(chat) == (None, {})
    assert chat.texts[-1].text == EXPIRED
    assert SECRET not in repr(chat.methods)
    assert chat.marketplace.mock_calls == []


type Request = dto.GatewayApproveSubmissionRequest | dto.GatewayRejectSubmissionRequest


def result_for(
    request: Request, *, restricted: bool = False
) -> dto.GatewayModerationDecisionResult:
    submitted = entry(1, ()).submission
    approved = isinstance(request, dto.GatewayApproveSubmissionRequest)
    outcome = "APPROVED" if approved else "REJECTED"
    return dto.GatewayModerationDecisionResult(
        dto.GatewayModerationListingState(
            submitted.listing_id,
            submitted.owner_user_id,
            dto.GatewayListingStatus(outcome),
            1,
            1 if approved else None,
            approved,
            restricted,
            approved and not restricted,
            None,
            NOW,
        ),
        replace(submitted, status=dto.GatewayModerationSubmissionStatus(outcome)),
        dto.GatewayModerationDecision(
            UUID(int=3),
            submitted.submission_id,
            submitted.listing_id,
            1,
            UUID(int=4),
            dto.GatewayModerationOutcome(outcome),
            None if approved else request.reason_code,
            None if approved else request.reason_text,
            NOW,
        ),
    )


@pytest.mark.parametrize(
    ("note", "restricted", "message"),
    [
        (None, False, "доступно для публичного показа"),
        (SECRET, True, "из-за действующего ограничения"),
    ],
)
async def test_approval_workflow(
    note: str | None, restricted: bool, message: str
) -> None:
    chat = ModerationChat(lookup=True)
    chat.marketplace.list_queue.return_value = (
        replace(entry(1, ()), listing_is_restricted=restricted),
    )
    token = await start_decision(chat, "approve")
    pending = await snapshot(chat)
    invalid = SECRET * 100
    await chat.feed(None, text=invalid)
    assert "Исправьте внутреннюю заметку" in chat.texts[-1].text
    assert SECRET not in repr(chat.methods)
    assert "alst:lookup" not in repr(chat.methods)
    assert await snapshot(chat) == pending

    confirm = await confirm_button(chat, note)
    assert confirm == f"lmod:confirm:approve:{token}"
    assert SECRET not in repr(chat.methods)
    assert "alst:lookup" not in repr(chat.methods)
    assert (await chat.state.get_data())["internal_note"] == note
    request = dto.GatewayApproveSubmissionRequest(UUID(int=1), note)
    chat.marketplace.approve_submission.return_value = result_for(
        request, restricted=restricted
    )
    await chat.feed(confirm)

    assert message in chat.texts[-1].text
    assert SECRET not in repr(chat.methods)
    assert "alst:lookup" not in repr(chat.methods)
    assert await snapshot(chat) == (None, {})
    chat.marketplace.approve_submission.assert_awaited_once_with(
        Actor(123), request, correlation_id=TRACE
    )
    chat.marketplace.reject_submission.assert_not_awaited()

    await chat.feed(confirm)
    assert_stale(chat)
    assert await snapshot(chat) == (None, {})
    assert chat.marketplace.approve_submission.await_count == 1


@pytest.mark.parametrize("note", [None, SECRET])
async def test_rejection_workflow(note: str | None) -> None:
    chat = ModerationChat(lookup=True)
    chat.marketplace.list_queue.return_value = (entry(1, ()),)
    token = await start_decision(chat, "reject")
    assert buttons(chat.texts[-1]) == {
        f"lmod:reason:{token}:{reason.value}": label
        for reason, label in nav.REJECTION_REASON_LABELS.items()
    } | {f"lmod:cancel:{token}": "Отменить"}
    await chat.feed(f"lmod:reason:{token}:OTHER")
    pending = await snapshot(chat)
    await chat.feed(None, text="x")
    assert await snapshot(chat) == pending
    assert "Укажите причину" in chat.texts[-1].text
    await chat.feed(None, text=f"  {REASON}  ")
    assert (await chat.state.get_data())["reason_text"] == REASON
    pending = await snapshot(chat)
    await chat.feed(None, text=SECRET * 100)
    assert await snapshot(chat) == pending
    assert "Исправьте внутреннюю заметку" in chat.texts[-1].text
    assert SECRET not in repr(chat.methods)
    assert "alst:lookup" not in repr(chat.methods)

    confirm = await confirm_button(chat, note)
    assert confirm == f"lmod:confirm:reject:{token}"
    assert escape(REASON) in chat.texts[-1].text and REASON not in chat.texts[-1].text
    assert SECRET not in repr(chat.methods)
    assert "alst:lookup" not in repr(chat.methods)
    request = dto.GatewayRejectSubmissionRequest(
        UUID(int=1), dto.GatewayRejectionReasonCode.OTHER, REASON, note
    )
    chat.marketplace.reject_submission.return_value = result_for(request)
    await chat.feed(confirm)

    assert "Объявление отклонено" in chat.texts[-1].text
    assert SECRET not in repr(chat.methods)
    assert "alst:lookup" not in repr(chat.methods)
    assert await snapshot(chat) == (None, {})
    chat.marketplace.reject_submission.assert_awaited_once_with(
        Actor(123), request, correlation_id=TRACE
    )
    chat.marketplace.approve_submission.assert_not_awaited()


@pytest.mark.parametrize("operation", ["approve", "reject"])
@pytest.mark.parametrize("clear_fails", [False, True])
async def test_mutation_requires_clear_to_finish(
    operation: str, clear_fails: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = ModerationChat()
    chat.marketplace.list_queue.return_value = (entry(1, ()),)
    await start_decision(chat, operation)
    if operation == "reject":
        await enter_reason(chat)
    confirm = await confirm_button(chat)
    calls: list[str] = []
    set_data = chat.state.storage.set_data

    async def clear_data(key: StorageKey, data: dict[str, object]) -> None:
        assert data == {}
        assert await chat.state.get_state() is None
        if clear_fails:
            raise RuntimeError("simulated clear failure")
        await set_data(key, data)
        calls.append("clear finished")

    async def mutate(_actor: Actor, request: Request, *, correlation_id: str) -> object:
        assert await snapshot(chat) == (None, {})
        assert request.internal_note == SECRET and correlation_id == TRACE
        calls.append(operation)
        return result_for(request)

    monkeypatch.setattr(chat.state.storage, "set_data", clear_data)
    mutation = getattr(chat.marketplace, f"{operation}_submission")
    mutation.side_effect = mutate
    if clear_fails:
        with pytest.raises(RuntimeError, match="simulated clear failure"):
            await chat.feed(confirm)
        assert calls == []
        mutation.assert_not_awaited()
    else:
        await chat.feed(confirm)
        assert calls == ["clear finished", operation]
        assert mutation.await_count == 1


@pytest.mark.parametrize("lookup", [False, True])
@pytest.mark.parametrize("route", ["cancel", "start"])
async def test_leaving_a_decision_clears_the_internal_note(
    route: str, lookup: bool
) -> None:
    chat = ModerationChat(lookup=lookup)
    chat.marketplace.list_queue.side_effect = [(entry(1, ()),), (entry(1, ()),), ()]
    token = await start_decision(chat, "approve")
    confirm = await confirm_button(chat)
    await chat.feed(f"lmod:cancel:{token}" if route == "cancel" else None)

    assert await snapshot(chat) == (None, {})
    if route == "cancel":
        assert chat.marketplace.list_queue.await_count == 3
        assert list(buttons(chat.texts[-1])) == [
            "lmod:act:refresh",
            *(["alst:lookup"] if lookup else []),
            "lmod:act:main",
        ]
        assert chat.texts[-1].text == "Очередь модерации пуста."
    else:
        chat.identity.enter.assert_awaited_once()
        assert chat.marketplace.list_queue.await_count == 2
    assert SECRET not in repr(chat.methods)
    await chat.feed(confirm)
    assert_stale(chat)
    chat.marketplace.approve_submission.assert_not_awaited()


@pytest.mark.parametrize(
    "code", [Code.FORBIDDEN, Code.CONFLICT, Code.UNAVAILABLE, Code.INVALID_RESPONSE]
)
async def test_decision_errors_clear_and_prevent_replay(code: Code) -> None:
    chat = ModerationChat()
    chat.marketplace.list_queue.return_value = (entry(1, ()),)
    await start_decision(chat, "approve")
    confirm = await confirm_button(chat)
    chat.marketplace.approve_submission.side_effect = GatewayContractError(code, TRACE)

    await chat.feed(confirm)

    assert await snapshot(chat) == (None, {})
    expected = nav.error_view(code, mutation=True)
    assert chat.texts[-1].text == expected.message
    assert set(buttons(chat.texts[-1]).values()) == {
        action.value for action in expected.options
    }
    if code in (Code.UNAVAILABLE, Code.INVALID_RESPONSE):
        assert set(buttons(chat.texts[-1])) == {REFRESH, MAIN}
    assert SECRET not in repr(chat.methods)
    await chat.feed(confirm)
    assert_stale(chat)
    assert chat.marketplace.approve_submission.await_count == 1
    assert chat.marketplace.list_queue.await_count == 2


@pytest.mark.parametrize(("group", "is_bot"), [(True, False), (False, True)])
async def test_untrusted_text_never_enters_moderation(
    group: bool, is_bot: bool
) -> None:
    chat = ModerationChat()
    chat.marketplace.list_queue.return_value = (entry(1, ()),)
    await start_decision(chat, "approve")
    pending = await snapshot(chat)

    await chat.feed(None, text=SECRET, group=group, is_bot=is_bot)

    assert await snapshot(chat) == pending
    assert not chat.methods
    chat.marketplace.approve_submission.assert_not_awaited()


async def test_runtime_persists_decisions_and_keeps_private_values_out_of_ui_and_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fixtures = run_path(
        str(
            Path(__file__).parents[3] / "marketplace/tests/http/test_moderation_http.py"
        )
    )
    scenario = fixtures["Scenario"]()
    for number in (1, 2, 3):
        draft = scenario.add_draft(fixtures["ListingId"](UUID(int=number)))
        listing, submission = replace(draft, is_restricted=number == 2).submit(
            submission_id=fixtures["SubmissionId"](UUID(int=number)), submitted_at=NOW
        )
        scenario.store.add(listing, submission)

    transport = RecordingTransport(scenario.client())
    settings = replace(
        SETTINGS,
        marketplace=replace(SETTINGS.marketplace, service_token=fixtures["TOKEN"]),
    )
    storage = AuditedStorage()
    monkeypatch.setattr(
        "telegram_gateway.bot.app.create_fsm_storage", lambda *_: storage
    )
    monkeypatch.setattr("telegram_gateway.bot.middleware.asyncio.sleep", AsyncMock())
    client = HttpListingModerationGatewayClient(
        settings.marketplace, transport=transport
    )
    runtime = create_gateway_runtime(
        settings, redis=MagicMock(spec=Redis), listing_moderation_client=client
    )
    sent: list[object] = []

    async def send(_bot: Bot, method: object, **_kwargs: object) -> bool:
        sent.append(method)
        return True

    request = AsyncMock(side_effect=send)
    monkeypatch.setattr(runtime.bot.session, "make_request", request)
    chat = Chat(runtime.dispatcher, runtime.bot, request, fixtures["MODERATOR"])
    notes = (SECRET, None, "private rejection note & detail")
    tokens = []
    try:
        with caplog.at_level("INFO"):
            await chat.feed(ENTER)
            assert {open_token(n) for n in (1, 2, 3)} <= buttons(chat.texts[0]).keys()
            for number, operation in enumerate(
                ("approve", "approve", "reject"), start=1
            ):
                inspection = (await inspect(chat, number))[operation]
                tokens.append(inspection.split(":")[-1])
                assert (
                    sum(isinstance(method, SendPhoto) for method in chat.methods) == 2
                )
                await chat.feed(inspection)
                if operation == "reject":
                    await enter_reason(chat)
                confirmation = await confirm_button(chat, notes[number - 1])
                tokens.append(confirmation.split(":")[-1])
                await chat.feed(confirmation)
                assert (
                    "доступно для публичного",
                    "из-за действующего ограничения",
                    "Объявление отклонено",
                )[number - 1] in chat.texts[-1].text
                assert await snapshot(chat) == (None, {})
                assert storage.writes[-2:] == [None, {}]

                before = len(transport.requests)
                for stale in (confirmation, inspection):
                    await chat.feed(stale)
                    assert_stale(chat)
                    assert await snapshot(chat) == (None, {})
                assert len(transport.requests) == before
    finally:
        await runtime.aclose()

    decisions, events = scenario.store.decisions, scenario.store.events
    assert scenario.store.commits == len(decisions) == len(events) == 3
    assert scenario.store.queue_reads == 7
    assert [request.method for request in transport.requests] == ["GET"] + [
        "GET",
        "GET",
        "POST",
    ] * 3
    assert [decision.internal_note for decision in decisions] == list(notes)
    assert [decision.outcome.value for decision in decisions] == [
        "APPROVED",
        "APPROVED",
        "REJECTED",
    ]
    assert [event.decision_id for event in events] == [
        decision.decision_id for decision in decisions
    ]
    assert [event.kind.value for event in events] == [
        "LISTING_APPROVED",
        "LISTING_APPROVED",
        "LISTING_REJECTED",
    ]
    assert [event.is_public_eligible for event in events] == [True, False, False]
    assert [
        listing.is_public_eligible for listing in scenario.store.listings.values()
    ] == [True, False, False]
    assert [
        submission.status.value for submission in scenario.store.submissions.values()
    ] == ["APPROVED", "APPROVED", "REJECTED"]
    assert decisions[-1].reason_code.value == events[-1].reason_code.value == "OTHER"
    assert decisions[-1].reason_text == events[-1].reason_text == REASON
    assert all(
        write.keys()
        <= {
            "inspection_token",
            "submission_id",
            "content_version",
            "token",
            "operation",
            "reason_code",
            "reason_text",
            "internal_note",
        }
        for write in storage.writes
        if isinstance(write, dict)
    )

    assert "status=handled" in caplog.text
    private = (
        SECRET,
        notes[-1],
        fixtures["LATITUDE"],
        fixtures["LONGITUDE"],
        settings.bot_token,
        settings.marketplace.service_token,
    )
    replies = repr(sent)
    for value in private:
        assert (
            value not in replies
            and value not in caplog.text
            and value not in repr(events)
        )
    for token in tokens:
        assert token not in caplog.text


async def test_text_outside_decision_input_preserves_inspection() -> None:
    from telegram_gateway.bot.listing_moderation_steps import ListingModerationSteps

    chat = ModerationChat(lookup=True)
    chat.marketplace.list_queue.return_value = (entry(1, ()),)
    await inspect(chat)
    before = await snapshot(chat)
    raw_state = before[0]
    assert raw_state is not None
    message = AsyncMock(text=SECRET)
    await ListingModerationSteps(chat.service, enable_admin_lookup=True).text(
        message, chat.state, raw_state
    )
    assert await snapshot(chat) == before
    message.answer.assert_not_awaited()
