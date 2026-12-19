"""Read-only listing moderation through Telegram updates and Marketplace."""

from collections.abc import Iterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from html import escape, unescape
from pathlib import Path
from runpy import run_path
from unittest.mock import AsyncMock, MagicMock, call
from uuid import UUID

import httpx
import pytest
from aiogram import Bot, Dispatcher
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.fsm.storage.base import StateType, StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, SendMessage, SendPhoto
from aiogram.types import InlineKeyboardMarkup, Message, Update
from redis.asyncio import Redis

from telegram_gateway.bot.app import create_gateway_runtime
from telegram_gateway.bot.entry_handlers import create_entry_router
from telegram_gateway.bot.listing_moderation_steps import ListingModerationStates
from telegram_gateway.bot.settings import GatewayRuntimeSettings
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import (
    GatewayContractError,
    GatewayEntryResponse,
    GatewayRegistrationState,
)
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.listings import draft_contract as draft
from telegram_gateway.listings import moderation_contract as dto
from telegram_gateway.listings.application.moderation import (
    ListingModerationInteractionService,
)
from telegram_gateway.listings.infrastructure.moderation_client import (
    HttpListingModerationGatewayClient,
)
from telegram_gateway.logging import bind_correlation_id, reset_correlation_id

pytestmark = pytest.mark.anyio
ENTER = "nav:admin_moderate_listings"
MAIN = "lmod:act:main"
QUEUE = "lmod:act:queue"
REFRESH = "lmod:act:refresh"
RETRY = "lmod:act:retry"
TRACE = "mod-12b1-trace"
NOW = datetime(2026, 12, 15, 10, tzinfo=UTC)
TITLE = '<script>"Камера"</script> & чехол'
DESCRIPTION = ("<script>&\"'😀" * 4000)[:4000]
TERMS = ("🧰\n'&\"<b>" * 2000)[:2000]
PHOTOS = tuple(f"opaque-photo-{number}" for number in range(10))
PRICE = "9999999999999999.99"
DIAGNOSTIC = "private Telegram diagnostic"
SETTINGS = GatewayRuntimeSettings.from_env(
    {
        "TELEGRAM_BOT_TOKEN": "42:" + "fake_token_" * 3,
        "GATEWAY_MARKETPLACE_BASE_URL": "http://moderation.test",
        "GATEWAY_MARKETPLACE_SERVICE_TOKEN": "test-moderation-token",
        "GATEWAY_REDIS_URL": "redis://gateway_fsm:disposable@127.0.0.1/0",
        "GATEWAY_TERMS_VERSION": "terms",
        "GATEWAY_PRIVACY_NOTICE_VERSION": "privacy",
    }
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def entry(
    number: int, photos: tuple[str, ...] = PHOTOS
) -> dto.GatewayModerationQueueEntry:
    content = dto.GatewaySubmittedContent(
        title=TITLE,
        description=DESCRIPTION,
        rental_terms=TERMS,
        category=draft.GatewayListingCategory.PHOTO_VIDEO,
        price=draft.GatewayPrice(
            PRICE, draft.GatewayCurrency.EUR, draft.GatewayRentalPeriodUnit.DAY
        ),
        location=draft.GatewayDraftLocation(UUID(int=20), True),
        contact_preferences=draft.GatewayContactPreferences(),
        photos=photos,
    )
    return dto.GatewayModerationQueueEntry(
        dto.GatewayModerationSubmission(
            UUID(int=number),
            UUID(int=number + 100),
            UUID(int=200),
            1,
            dto.GatewayModerationSubmissionStatus.PENDING,
            False,
            NOW,
            content,
        ),
        listing_is_restricted=number == 1,
    )


def open_token(number: int) -> str:
    return f"lmod:open:{UUID(int=number).hex}"


class Chat:
    def __init__(
        self, dispatcher: Dispatcher, bot: Bot, request: AsyncMock, user_id: int = 123
    ) -> None:
        self.dispatcher = dispatcher
        self.bot = bot
        self.request = request
        self.user_id = user_id
        self.state = dispatcher.fsm.get_context(
            bot=bot, chat_id=user_id, user_id=user_id
        )
        self.update_id = 0

    async def feed(
        self,
        token: str | None,
        *,
        text: str = "/start",
        group: bool = False,
        is_bot: bool = False,
    ) -> None:
        self.update_id += 1
        self.request.reset_mock()
        user = {"id": self.user_id, "first_name": "Moderator", "is_bot": is_bot}
        message = {
            "message_id": self.update_id,
            "date": 123,
            "chat": {"type": "group" if group else "private", "id": self.user_id},
            "from": user,
            "text": text,
        }
        event = (
            {"message": message}
            if token is None
            else {
                "callback_query": {
                    "id": "click",
                    "chat_instance": "chat",
                    "from": user,
                    "data": token,
                    "message": message,
                }
            }
        )
        binding = bind_correlation_id(TRACE)
        try:
            update = Update.model_validate({"update_id": self.update_id, **event})
            await self.dispatcher.feed_update(self.bot, update)
        finally:
            reset_correlation_id(binding)

    @property
    def methods(self) -> list[AnswerCallbackQuery | SendMessage | SendPhoto]:
        return [called.args[1] for called in self.request.await_args_list]

    @property
    def texts(self) -> list[SendMessage]:
        return [method for method in self.methods if isinstance(method, SendMessage)]


class ModerationChat(Chat):
    def __init__(self, *, lookup: bool = False) -> None:
        from telegram_gateway.bot.listing_moderation_handlers import (
            create_listing_moderation_router,
        )

        self.marketplace = AsyncMock(spec=dto.ListingModerationGatewayPort)
        self.identity = AsyncMock()
        self.identity.enter.return_value = GatewayEntryResponse(
            GatewayRegistrationState.UNREGISTERED, None
        )
        self.service = ListingModerationInteractionService(self.marketplace)
        entry_service = EntryInteractionService(self.identity)
        dispatcher = Dispatcher(storage=MemoryStorage())
        dispatcher.include_router(
            create_listing_moderation_router(
                self.service, entry_service, enable_admin_lookup=lookup
            )
        )
        dispatcher.include_router(create_entry_router(entry_service, SETTINGS))
        session = AsyncMock()
        super().__init__(dispatcher, Bot(SETTINGS.bot_token, session=session), session)


def buttons(reply: SendMessage) -> dict[str, str]:
    assert isinstance(reply.reply_markup, InlineKeyboardMarkup)
    result = {}
    for row in reply.reply_markup.inline_keyboard:
        for button in row:
            token = button.callback_data
            assert token and len(token.encode("ascii")) <= 64
            result[token] = button.text
    return result


async def test_empty_and_single_page_queue() -> None:
    chat = ModerationChat()
    chat.marketplace.list_queue.side_effect = [(), (entry(1),)]
    await chat.feed(ENTER)
    assert chat.texts[0].text == "Очередь модерации пуста."
    assert buttons(chat.texts[0]) == {
        REFRESH: "Обновить очередь",
        MAIN: "В главное меню",
    }
    await chat.feed(REFRESH)
    assert (
        chat.texts[0].text == "Очередь модерации объявлений (страница 1 из 1, всего 1)."
    )
    assert TITLE in buttons(chat.texts[0])[open_token(1)]
    assert "огранич" in buttons(chat.texts[0])[open_token(1)].lower()
    assert set(buttons(chat.texts[0])) == {open_token(1), REFRESH, MAIN}


async def test_fifo_pages_refresh_clamp_and_no_queue_state() -> None:
    chat = ModerationChat()
    order = (12, 4, 8, 3, 10, 5, 6, 1, 2, 11, 9, 7)
    entries = tuple(map(entry, order))
    chat.marketplace.list_queue.side_effect = [entries, entries, entries, entries[:6]]
    await chat.state.set_state("stale")
    await chat.state.set_data({"stale": True})
    for token, first, last, page in (
        (ENTER, 0, 5, "1 из 3, всего 12"),
        ("lmod:page:2", 5, 10, "2 из 3, всего 12"),
        ("lmod:page:3", 10, 12, "3 из 3, всего 12"),
        ("lmod:page:" + "9" * 54, 5, 6, "2 из 2, всего 6"),
    ):
        await chat.feed(token)
        reply = chat.texts[0]
        assert f"(страница {page})." in reply.text
        navigation = [key for key in buttons(reply) if key.startswith("lmod:page:")]
        assert navigation == {
            ENTER: ["lmod:page:2"],
            "lmod:page:2": ["lmod:page:1", "lmod:page:3"],
            "lmod:page:3": ["lmod:page:2"],
        }.get(token, ["lmod:page:1"])
        assert [key for key in buttons(reply) if key.startswith("lmod:open:")] == [
            open_token(number) for number in order[first:last]
        ]
        assert await chat.state.get_state() is None
        assert await chat.state.get_data() == {}
    assert (
        chat.marketplace.list_queue.await_args_list
        == [call(Actor(123), correlation_id=TRACE)] * 4
    )


def assert_full_inspection(
    chat: Chat, photos: tuple[str, ...], *, warning: str | None = None
) -> None:
    texts = chat.texts
    detail, *fields, summary = texts
    assert escape(TITLE) in detail.text
    assert "недоступна публично" in detail.text
    assert "Фото и видео" in detail.text
    assert f"{PRICE} Евро / день" in detail.text
    assert "только через бота" in detail.text
    assert "координат" in detail.text.lower()
    assert "скрывает объявление" in detail.text
    assert str(len(photos)) in detail.text
    for sent in texts:
        assert sent.parse_mode == ParseMode.HTML
        assert len(sent.text.encode("utf-16-le")) // 2 <= 4096
    section = "description"
    reconstructed: dict[str, list[str]] = {"description": [], "terms": []}
    for sent in fields:
        text = sent.text.removeprefix("<b>Описание</b>\n")
        if text.startswith("<b>Условия аренды</b>\n"):
            section = "terms"
            text = text.removeprefix("<b>Условия аренды</b>\n")
        decoded = unescape(text)
        assert escape(decoded) == text
        reconstructed[section].append(decoded)
    assert "".join(reconstructed["description"]) == DESCRIPTION
    assert "".join(reconstructed["terms"]) == TERMS
    sent_photos = [method for method in chat.methods if isinstance(method, SendPhoto)]
    assert [photo.photo for photo in sent_photos] == list(photos)
    assert [photo.caption for photo in sent_photos] == [
        f"Фото {index}/{len(photos)}" for index in range(1, len(photos) + 1)
    ]
    assert chat.methods[-1] is summary
    summary_buttons = buttons(summary)
    assert summary_buttons.pop(QUEUE) == "К очереди модерации"
    assert summary_buttons.pop(MAIN) == "В главное меню"
    if warning:
        assert warning in summary.text
        assert summary_buttons == {}
    else:
        assert "Осмотр неполный" not in summary.text
        approve, reject = summary_buttons
        token = approve.removeprefix("lmod:approve:")
        assert len(token) == 16 and all(char in "0123456789abcdef" for char in token)
        assert summary_buttons == {
            f"lmod:approve:{token}": "Одобрить",
            f"lmod:reject:{token}": "Отклонить",
        }
    if not photos:
        assert "Фотографии отсутствуют." in summary.text


@pytest.mark.parametrize("count", [0, 1, 10])
async def test_full_submitted_content_and_photos(count: int) -> None:
    photos = PHOTOS[:count]
    chat = ModerationChat(lookup=True)
    chat.marketplace.list_queue.return_value = (entry(1, photos),)
    await chat.feed(open_token(1))
    assert_full_inspection(chat, photos)
    chat.marketplace.list_queue.assert_awaited_once_with(
        Actor(123), correlation_id=TRACE
    )
    await chat.feed(QUEUE)
    assert chat.marketplace.list_queue.await_count == 2


async def test_bad_photo_returns_incomplete_status_and_continues() -> None:
    from telegram_gateway.bot.listing_moderation_rendering import (
        show_inspection,
        show_inspection_summary,
    )

    chat = ModerationChat(lookup=True)
    chat.marketplace.list_queue.return_value = (entry(1),)

    async def send(_bot: Bot, method: object, **_kwargs: object) -> None:
        if isinstance(method, SendPhoto) and method.photo == PHOTOS[4]:
            raise TelegramBadRequest(method, DIAGNOSTIC)

    chat.request.side_effect = send
    view = await chat.service.open_submission(Actor(123), UUID(int=1))
    message = Message.model_validate(
        {"message_id": 1, "date": 123, "chat": {"id": 123, "type": "private"}},
        context={"bot": chat.bot},
    )
    delivery = await show_inspection(message, view)
    await show_inspection_summary(message, view, delivery, None)
    assert (delivery.total_photos, delivery.failed_photos, delivery.is_complete) == (
        10,
        1,
        False,
    )
    warning = "Осмотр неполный: не удалось отобразить 1 из 10 фотографий."
    assert_full_inspection(chat, PHOTOS, warning=warning)
    assert DIAGNOSTIC not in repr(chat.methods)


@pytest.mark.parametrize(
    "error",
    [TelegramBadRequest, TelegramNetworkError, TelegramServerError, TelegramRetryAfter],
)
async def test_transport_errors_stop_inspection(error: type[Exception]) -> None:
    chat = ModerationChat()
    chat.marketplace.list_queue.return_value = (entry(1),)

    async def send(_bot: Bot, method: object, **_kwargs: object) -> None:
        if error is TelegramBadRequest and isinstance(method, SendMessage):
            raise TelegramBadRequest(method, DIAGNOSTIC)
        if isinstance(method, SendPhoto):
            if error is TelegramRetryAfter:
                raise TelegramRetryAfter(method, DIAGNOSTIC, retry_after=11)
            raise error(method, DIAGNOSTIC)

    chat.request.side_effect = send
    with pytest.raises(error):
        await chat.feed(open_token(1))
    method_type = SendMessage if error is TelegramBadRequest else SendPhoto
    assert isinstance(chat.methods[-1], method_type)
    assert sum(isinstance(method, method_type) for method in chat.methods) == 1
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}


@pytest.mark.parametrize(
    "token",
    [
        f"lmod:approve:{UUID(int=1).hex}",
        f"lmod:reject:{UUID(int=1).hex}",
        "lmod:page:0",
        "lmod:page:-1",
        "lmod:page:abc",
        "lmod:page:１",
        "lmod:page:" + "9" * 55,
        "lmod:open:bad",
        f"lmod:open:{UUID(int=10).hex.upper()}",
        "lmod:unknown",
        "lmod:act:approve",
    ],
)
async def test_malformed_callbacks_preserve_active_fsm(token: str) -> None:
    chat = ModerationChat()
    await chat.state.set_state("active")
    await chat.state.set_data({"active": ["draft"]})
    await chat.feed(token)
    [answer] = chat.methods
    assert isinstance(answer, AnswerCallbackQuery)
    assert answer.text == "Эта кнопка недоступна."
    assert chat.marketplace.mock_calls == chat.identity.mock_calls == []
    assert await chat.state.get_state() == "active"
    assert await chat.state.get_data() == {"active": ["draft"]}


@pytest.mark.parametrize(
    ("code", "text"),
    [
        (Code.FORBIDDEN, "У вас нет доступа к этому действию."),
        (Code.UNAVAILABLE, "Сервис временно недоступен. Попробуйте позже."),
        (Code.INVALID_RESPONSE, "Не удалось проверить данные модерации."),
    ],
)
async def test_authoritative_errors_and_read_only_retry(code: Code, text: str) -> None:
    chat = ModerationChat()
    chat.marketplace.list_queue.side_effect = [GatewayContractError(code, TRACE), ()]
    await chat.feed(open_token(1))
    assert chat.texts[0].text == text
    assert set(buttons(chat.texts[0])) == {RETRY, MAIN}
    await chat.feed(RETRY)
    assert chat.texts[0].text == "Очередь модерации пуста."
    assert (
        chat.marketplace.mock_calls
        == [call.list_queue(Actor(123), correlation_id=TRACE)] * 2
    )


async def test_stale_submission_and_clean_entry_navigation() -> None:
    chat = ModerationChat()
    chat.marketplace.list_queue.side_effect = [(entry(1),), ()]
    await chat.feed(ENTER)
    await chat.feed(open_token(1))
    assert "Заявка недоступна" in chat.texts[0].text
    assert set(buttons(chat.texts[0])) == {REFRESH, MAIN}
    for token in (MAIN, None):
        await chat.state.set_state("stale")
        await chat.state.set_data({"stale": True})
        await chat.feed(token)
        assert chat.texts
        assert await chat.state.get_state() is None
        assert await chat.state.get_data() == {}
    assert (
        chat.marketplace.list_queue.await_count == chat.identity.enter.await_count == 2
    )


@pytest.mark.parametrize(("group", "is_bot"), [(True, False), (False, True)])
async def test_group_and_bot_callbacks_are_ignored(group: bool, is_bot: bool) -> None:
    chat = ModerationChat()
    await chat.feed(ENTER, group=group, is_bot=is_bot)
    assert chat.methods == chat.marketplace.mock_calls == chat.identity.mock_calls == []


class AuditedStorage(MemoryStorage):
    def __init__(self) -> None:
        super().__init__()
        self.writes: list[object] = []

    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        self.writes.append(state)
        await super().set_state(key, state)

    async def set_data(self, key: StorageKey, data: Mapping[str, object]) -> None:
        self.writes.append(dict(data))
        await super().set_data(key, data)


class RecordingTransport(httpx.AsyncBaseTransport):
    def __init__(self, upstream: httpx.AsyncClient) -> None:
        self.upstream = upstream
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return await self.upstream.send(request, stream=True)

    async def aclose(self) -> None:
        await self.upstream.aclose()


@pytest.fixture
def no_pacing_delay(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    delay = AsyncMock()
    monkeypatch.setattr("telegram_gateway.bot.middleware.asyncio.sleep", delay)
    return delay


@pytest.fixture
def log_moderation(
    caplog: pytest.LogCaptureFixture,
) -> Iterator[pytest.LogCaptureFixture]:
    with caplog.at_level("INFO"):
        yield caplog


async def test_runtime_to_marketplace_fifo_and_private_inspection(
    monkeypatch: pytest.MonkeyPatch,
    no_pacing_delay: AsyncMock,
    log_moderation: pytest.LogCaptureFixture,
) -> None:
    fixtures = run_path(
        str(
            Path(__file__).parents[3] / "marketplace/tests/http/test_moderation_http.py"
        )
    )
    scenario = fixtures["Scenario"]()
    for number in reversed(range(1, 8)):
        listing = scenario.add_draft(fixtures["ListingId"](UUID(int=number)))
        content = replace(
            listing.draft,
            title=TITLE,
            description=DESCRIPTION,
            rental_terms=TERMS,
            photos=PHOTOS,
        )
        listing, submission = replace(
            listing, draft=content, is_restricted=True
        ).submit(
            submission_id=fixtures["SubmissionId"](UUID(int=number)),
            submitted_at=NOW + timedelta(seconds=number),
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
    client = HttpListingModerationGatewayClient(
        settings.marketplace, transport=transport
    )
    async with client:
        runtime = create_gateway_runtime(
            settings, redis=MagicMock(spec=Redis), listing_moderation_client=client
        )
        request = AsyncMock(return_value=True)
        monkeypatch.setattr(runtime.bot.session, "make_request", request)
        chat = Chat(runtime.dispatcher, runtime.bot, request, fixtures["MODERATOR"])
        try:
            await chat.feed(ENTER)
            assert "alst:lookup" in buttons(chat.texts[0])
            assert list(buttons(chat.texts[0]))[:5] == [
                open_token(n) for n in range(1, 6)
            ]
            await chat.feed("lmod:page:2")
            assert list(buttons(chat.texts[0]))[:2] == [open_token(6), open_token(7)]
            await chat.feed(open_token(6))
            assert_full_inspection(chat, PHOTOS)
            assert no_pacing_delay.await_count == len(chat.texts) + len(PHOTOS) + 2
            assert scenario.store.queue_reads == len(transport.requests) == 3
            for sent in transport.requests:
                assert sent.method == "GET" and sent.url.path == fixtures["QUEUE"]
                assert sent.headers["X-Correlation-Id"]
                assert sent.headers["X-Actor-Telegram-User-Id"] == str(
                    fixtures["MODERATOR"]
                )
            data = await chat.state.get_data()
            assert storage.writes == [None, {}] * 3 + [
                ListingModerationStates.inspected,
                {
                    "inspection_token": data["inspection_token"],
                    "submission_id": UUID(int=6).hex,
                    "content_version": 1,
                },
            ]
            exposed = repr(chat.methods) + repr(storage.writes) + log_moderation.text
            for private in (
                fixtures["LATITUDE"],
                fixtures["LONGITUDE"],
                settings.bot_token,
                settings.marketplace.service_token,
            ):
                assert private not in exposed
            assert DESCRIPTION not in log_moderation.text
        finally:
            await runtime.aclose()


@pytest.mark.parametrize("failure", ["over_limit", "second_limit", "network", "server"])
async def test_runtime_logs_interruption_without_sending_again(
    failure: str,
    no_pacing_delay: AsyncMock,
    log_moderation: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = AuditedStorage()
    monkeypatch.setattr(
        "telegram_gateway.bot.app.create_fsm_storage", lambda *_: storage
    )
    runtime = create_gateway_runtime(SETTINGS, redis=MagicMock(spec=Redis))
    monkeypatch.setattr(
        runtime.listing_moderation_client,
        "list_queue",
        AsyncMock(return_value=(entry(1),)),
    )

    async def send(_bot: Bot, method: object, **_kwargs: object) -> bool:
        if isinstance(method, SendPhoto):
            if failure == "network":
                raise TelegramNetworkError(method, DIAGNOSTIC)
            if failure == "server":
                raise TelegramServerError(method, DIAGNOSTIC)
            raise TelegramRetryAfter(
                method, DIAGNOSTIC, retry_after=11 if failure == "over_limit" else 3
            )
        return True

    request = AsyncMock(side_effect=send)
    monkeypatch.setattr(runtime.bot.session, "make_request", request)
    chat = Chat(runtime.dispatcher, runtime.bot, request)
    try:
        await chat.feed(open_token(1))
        attempts = 2 if failure == "second_limit" else 1
        assert [
            method.photo for method in chat.methods if isinstance(method, SendPhoto)
        ] == [PHOTOS[0]] * attempts
        assert all(isinstance(method, SendPhoto) for method in chat.methods[-attempts:])
        assert no_pacing_delay.await_args_list == [call(1)] * len(chat.texts) + (
            [call(3)] if attempts == 2 else []
        )
        assert DIAGNOSTIC not in log_moderation.text
        assert "status=error" in log_moderation.text
    finally:
        await runtime.aclose()


@pytest.mark.parametrize("lookup", [False, True])
@pytest.mark.parametrize("size", [0, 11])
async def test_lookup_queue_navigation(lookup: bool, size: int) -> None:
    chat = ModerationChat(lookup=lookup)
    chat.marketplace.list_queue.return_value = tuple(
        entry(i, ()) for i in range(1, size + 1)
    )
    for token in (ENTER, "lmod:page:2", REFRESH, QUEUE):
        await chat.feed(token)
        actual = buttons(chat.texts[-1])
        second = token == "lmod:page:2"
        expected = []
        if size:
            expected.extend(
                open_token(i) for i in (range(6, 11) if second else range(1, 6))
            )
            expected.extend(
                ["lmod:page:1", "lmod:page:3"] if second else ["lmod:page:2"]
            )
        expected.append(REFRESH)
        if lookup:
            expected.append("alst:lookup")
        assert list(actual) == [*expected, MAIN]
        if lookup:
            assert actual["alst:lookup"] == "Управление объявлением"


@pytest.mark.parametrize(
    "code",
    [
        Code.FORBIDDEN,
        Code.CONFLICT,
        Code.NOT_FOUND,
        Code.UNAVAILABLE,
        Code.INVALID_RESPONSE,
    ],
)
async def test_lookup_excluded_on_error(code: Code) -> None:
    chat = ModerationChat(lookup=True)
    chat.marketplace.list_queue.side_effect = GatewayContractError(code, TRACE)
    await chat.feed(ENTER)
    assert "alst:lookup" not in repr(chat.methods)


async def test_read_only_inspection_without_decision_context() -> None:
    from telegram_gateway.bot import listing_moderation_rendering as render
    from telegram_gateway.listings.domain import moderation_navigation as nav

    message = AsyncMock(spec=Message, answer=AsyncMock())
    view = nav.submission_view(entry(1, ()))
    with pytest.raises(ValueError, match="requires an entry"):
        await render.show_inspection(message, replace(view, entry=None))
    message.answer.assert_not_awaited()
    await render.show_read_view(message, view, enable_admin_lookup=True)
    keyboard = message.answer.await_args.kwargs["reply_markup"]
    assert [b.callback_data for row in keyboard.inline_keyboard for b in row] == [
        QUEUE,
        MAIN,
    ]


async def test_long_queue_title_keeps_navigation() -> None:
    chat = ModerationChat(lookup=True)
    item = entry(2, ())
    content = replace(item.submission.content, title="Я" * 49)
    chat.marketplace.list_queue.return_value = (
        replace(item, submission=replace(item.submission, content=content)),
    )
    await chat.feed(ENTER)
    actual = buttons(chat.texts[-1])
    assert actual[open_token(2)] == "Я" * 48 + "…"
    assert list(actual) == [open_token(2), REFRESH, "alst:lookup", MAIN]
