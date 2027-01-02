"""Session, callback grammar, presentation and privacy contracts (SRC-11b1)."""

import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from html import escape, unescape
from typing import cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from aiogram.enums import ParseMode
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import InlineKeyboardMarkup, Message

from telegram_gateway.bot.search_context import SearchSession, SearchStates
from telegram_gateway.bot.search_rendering import (
    MESSAGE_LIMIT,
    parse_callback,
    show_auth_error,
    show_cancelled,
    show_detail_error,
    show_detail_unavailable,
    show_expired,
    show_filter_hub,
    show_public_detail,
    show_search_results,
)
from telegram_gateway.discovery.application.search import SearchState, SearchView
from telegram_gateway.discovery.domain.criteria import SearchDraft, SearchSort
from telegram_gateway.discovery.domain.detail import PublicListingDetail
from telegram_gateway.discovery.domain.results import (
    MAX_CITY_LABEL_LENGTH,
    MAX_TITLE_LENGTH,
    SearchItem,
    SearchPage,
)
from telegram_gateway.identity.contract import (
    GatewayContractErrorCode as Code,
)
from telegram_gateway.identity.contract import (
    GatewayTelegramActor as Actor,
)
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

pytestmark = pytest.mark.anyio

ACTOR = Actor(42, "renter_user")
OTHER_ACTOR = Actor(99, "other_user")
TOKEN = "0123456789abcdef"
LISTING_ID = UUID("550e8400-e29b-41d4-a716-446655440000")
CITY_ID = UUID("00000000-0000-4000-8000-0000000000ab")
CREATED_AT = datetime(2026, 2, 1, 10, 5, tzinfo=UTC)
UPDATED_AT = datetime(2026, 2, 2, 14, 30, tzinfo=UTC)
SECRET_KEYWORD = "секретный_запрос <script>&\"'"
LAT = Decimal("55.751244")
LON = Decimal("37.618423")
CITY_LABEL = 'Киров, Кировская область <script>&"'
INJECTED_TITLE = '<b>"Дрель"</b> & <a href="http://evil.test">x</a>'
_BROKEN_ENTITY_RE = re.compile(r"&(?!amp;|lt;|gt;|quot;|#x27;)")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _make_message() -> tuple[Message, AsyncMock]:
    message = MagicMock(spec=Message)
    answer = AsyncMock()
    message.answer = answer
    return message, answer


def _decode_valid_html_chunk(chunk: str, *, heading: str | None = None) -> str:
    assert _utf16_len(chunk) <= MESSAGE_LIMIT
    chunk.encode("utf-8")
    if heading is not None:
        prefix = f"<b>{heading}</b>\n"
        assert chunk.startswith(prefix)
        body = chunk.removeprefix(prefix)
    else:
        body = chunk
    assert "<" not in body
    assert ">" not in body
    assert '"' not in body
    assert "'" not in body
    assert _BROKEN_ENTITY_RE.search(body) is None
    return unescape(body)


def _sent_messages(answer: AsyncMock) -> list[tuple[str, InlineKeyboardMarkup | None]]:
    sent: list[tuple[str, InlineKeyboardMarkup | None]] = []
    for call in answer.await_args_list:
        assert call.kwargs.get("parse_mode") == ParseMode.HTML
        text = call.args[0]
        assert isinstance(text, str)
        text.encode("utf-8")
        assert _utf16_len(text) <= MESSAGE_LIMIT
        markup = call.kwargs.get("reply_markup")
        assert markup is None or isinstance(markup, InlineKeyboardMarkup)
        sent.append((text, markup))
    return sent


def _buttons(markup: InlineKeyboardMarkup | None) -> list[tuple[str, str]]:
    if markup is None:
        return []
    result: list[tuple[str, str]] = []
    for row in markup.inline_keyboard:
        for button in row:
            data = button.callback_data
            assert isinstance(data, str)
            button.text.encode("utf-8")
            assert len(data.encode("utf-8")) <= 64
            assert _utf16_len(button.text) <= 64
            result.append((button.text, data))
    return result


def _combined_session(
    *,
    offset: int = 10,
    has_more: bool = True,
    token: str = TOKEN,
    limit: int = 5,
) -> SearchSession:
    draft = SearchDraft(
        telegram_user_id=ACTOR.telegram_user_id,
        keyword=SECRET_KEYWORD,
        city_id=CITY_ID,
        latitude=LAT,
        longitude=LON,
        radius_km=10,
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        min_price=Decimal("0.00"),
        max_price=Decimal("1500.50"),
        sort=SearchSort.DISTANCE_ASC,
        limit=limit,
    )
    return SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token=token,
        draft=draft,
        city_label=CITY_LABEL,
        offset=offset,
        has_more=has_more,
    )


def _sample_item(
    index: int = 1,
    *,
    amount: Decimal = Decimal("0.00"),
    distance_bucket_km: int | None = None,
    photo_count: int = 2,
    title: str = INJECTED_TITLE,
    city_label: str = CITY_LABEL,
) -> SearchItem:
    return SearchItem(
        listing_id=UUID(int=0x550E8400000000000000000000000000 + index),
        title=title,
        category=Category.TOOLS,
        amount=amount,
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        city_label=city_label,
        photo_count=photo_count,
        created_at=CREATED_AT,
        distance_bucket_km=distance_bucket_km,
    )


def _sample_detail(
    *,
    amount: Decimal = Decimal("0.00"),
    photo_positions: tuple[int, ...] = (0, 1, 2),
    description: str = '<b>Описание</b> & проверка "кавычек"',
    rental_terms: str = "<script>Условия</script> & залог",
) -> PublicListingDetail:
    return PublicListingDetail(
        listing_id=LISTING_ID,
        title=INJECTED_TITLE,
        description=description,
        rental_terms=rental_terms,
        category=Category.PHOTO_VIDEO,
        amount=amount,
        currency=Currency.EUR,
        period_unit=Unit.WEEK,
        city_label=CITY_LABEL,
        photo_positions=photo_positions,
        contact_mode=ContactMode.IN_BOT_AND_DIRECT,
        created_at=CREATED_AT,
        updated_at=UPDATED_AT,
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (f"src:act:run:{TOKEN}", ["act", "run", TOKEN]),
        (f"src:act:reset:{TOKEN}", ["act", "reset", TOKEN]),
        (f"src:act:cancel:{TOKEN}", ["act", "cancel", TOKEN]),
        (f"src:act:filters:{TOKEN}", ["act", "filters", TOKEN]),
        (f"src:act:menu:{TOKEN}", ["act", "menu", TOKEN]),
        (f"src:nav:next:{TOKEN}", ["nav", "next", TOKEN]),
        (f"src:nav:back:{TOKEN}", ["nav", "back", TOKEN]),
        (f"src:nav:retry:{TOKEN}", ["nav", "retry", TOKEN]),
        (f"src:open:{LISTING_ID.hex}", ["open", LISTING_ID.hex]),
        ("src:exit", ["exit"]),
    ],
)
def test_parse_valid_search_callback(raw: str, expected: list[str]) -> None:
    assert len(raw.encode("utf-8")) <= 64
    assert parse_callback(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "nav:search",
        "src",
        "src:",
        "src:menu",
        "src:act:menu",
        "src:act:run",
        f"src:act:kw:{TOKEN}",
        f"src:act:unknown:{TOKEN}",
        f"src:act:run:{TOKEN.upper()}",
        f"src:act:run:{TOKEN[:-1]}",
        f"src:act:run:{TOKEN}0",
        f"src:act:run:{TOKEN}:extra",
        f"src:act:run:{TOKEN}\n",
        f"src:nav:first:{TOKEN}",
        f"src:nav:next:{TOKEN.upper()}",
        "src:nav:next",
        f"src:open:{LISTING_ID}",
        f"src:open:{LISTING_ID.hex.upper()}",
        f"src:open:{LISTING_ID.hex[:-1]}",
        f"src:open:{LISTING_ID.hex}0",
        f"src:open:{LISTING_ID.hex}:{TOKEN}",
        "src:exit:",
        f"src:exit:{TOKEN}",
        "src:exit ",
        " src:exit",
        "SRC:exit",
        "drf:act:back_to_drafts",
        "olst:menu",
        "alst:menu",
        "lmod:act:main",
        "src:" + "a" * 61,
        "src:" + "ё" * 31,
        "src:open:\ud800",
    ],
)
def test_parse_invalid_search_callback(raw: str) -> None:
    assert parse_callback(raw) is None


async def test_session_fsm_json_roundtrip_rotation_and_repr_secrecy() -> None:
    storage = MemoryStorage()
    key = StorageKey(bot_id=1, chat_id=ACTOR.telegram_user_id, user_id=42)
    fsm = FSMContext(storage=storage, key=key)

    session = _combined_session(offset=15, has_more=True)
    await session.save(fsm)

    assert await fsm.get_state() == SearchStates.active.state
    stored = await fsm.get_data()
    encoded = json.dumps(stored, ensure_ascii=False)
    decoded = cast(dict[str, object], json.loads(encoded))

    loaded = SearchSession.load(ACTOR, decoded)
    assert loaded == session
    assert loaded is not None
    assert loaded.to_state() == SearchState(session.draft, 15, True)
    assert SearchSession.has_wrong_actor(ACTOR, decoded) is False
    assert SearchSession.has_wrong_actor(OTHER_ACTOR, decoded) is True
    assert SearchSession.load(OTHER_ACTOR, decoded) is None

    rotated = loaded.rotate()
    assert rotated.token != loaded.token
    assert re.fullmatch(r"[0-9a-f]{16}", rotated.token)
    assert rotated.draft == loaded.draft
    assert rotated.city_label == loaded.city_label
    assert rotated.offset == loaded.offset
    assert rotated.has_more == loaded.has_more

    next_state = SearchState(loaded.draft, 20, False)
    updated = loaded.with_view_state(next_state)
    assert updated.token != loaded.token
    assert updated.offset == 20
    assert updated.has_more is False
    assert updated.draft == loaded.draft
    assert updated.city_label == CITY_LABEL

    text_repr = repr(loaded)
    for secret in (SECRET_KEYWORD, str(LAT), str(LON), TOKEN):
        assert secret not in text_repr

    fresh = SearchSession.fresh(ACTOR)
    assert fresh.telegram_user_id == ACTOR.telegram_user_id
    assert fresh.draft == SearchDraft(telegram_user_id=ACTOR.telegram_user_id)
    assert fresh.offset == 0
    assert fresh.has_more is False
    assert fresh.city_label is None
    assert re.fullmatch(r"[0-9a-f]{16}", fresh.token)


@pytest.mark.parametrize(
    "mutation",
    [
        {"telegram_user_id": True},
        {"telegram_user_id": OTHER_ACTOR.telegram_user_id},
        {"telegram_user_id": "42"},
        {"token": "SHORT"},
        {"token": TOKEN.upper()},
        {"token": 123},
        {"offset": -1},
        {"offset": 1000},
        {"offset": True},
        {"offset": "0"},
        {"has_more": 1},
        {"has_more": "true"},
        {"limit": 0},
        {"limit": 21},
        {"limit": True},
        {"sort": "UNKNOWN"},
        {"city_id": "not-a-uuid"},
        {"city_label": "Bad\nLabel"},
        {"latitude": "55.1234567"},
        {"latitude": None, "longitude": "37.6", "radius_km": 10},
        {"latitude": "55.7", "longitude": "37.6", "radius_km": 7},
        {"latitude": "55.7", "longitude": "37.6", "radius_km": True},
        {"currency": "GBP"},
        {"period_unit": "YEAR"},
        {"min_price": "10.005"},
        {"min_price": "2000.00", "max_price": "100.00"},
        {"keyword": "a"},
    ],
)
def test_session_load_rejects_corrupted_or_tampered_payload(
    mutation: dict[str, object],
) -> None:
    base = _combined_session().to_storage()
    tampered = base | mutation
    assert SearchSession.load(ACTOR, tampered) is None


def test_session_has_wrong_actor_ignores_non_int_and_missing() -> None:
    assert SearchSession.has_wrong_actor(ACTOR, {}) is False
    assert SearchSession.has_wrong_actor(ACTOR, {"telegram_user_id": True}) is False
    assert SearchSession.has_wrong_actor(ACTOR, {"telegram_user_id": "99"}) is False
    assert SearchSession.has_wrong_actor(ACTOR, {"telegram_user_id": 42}) is False
    assert SearchSession.has_wrong_actor(ACTOR, {"telegram_user_id": 99}) is True


def test_session_load_key_city_boundaries_and_city_label_clearing() -> None:
    base = _combined_session().to_storage()

    missing = dict(base)
    missing.pop("token")
    assert SearchSession.load(ACTOR, missing) is None
    assert SearchSession.load(ACTOR, base | {"extra": 1}) is None
    assert (
        SearchSession.load(ACTOR, base | {"city_id": None, "city_label": "Москва"})
        is None
    )

    max_city = "А" * MAX_CITY_LABEL_LENGTH
    loaded = SearchSession.load(ACTOR, base | {"city_label": max_city})
    assert loaded is not None
    assert loaded.city_label == max_city
    assert (
        SearchSession.load(
            ACTOR, base | {"city_label": "А" * (MAX_CITY_LABEL_LENGTH + 1)}
        )
        is None
    )

    session = _combined_session()
    other_city = UUID("00000000-0000-4000-8000-0000000000cd")
    other_draft = replace(session.draft, city_id=other_city)
    updated = session.with_view_state(SearchState(other_draft, 0, False))
    assert updated.city_label is None
    assert updated.draft == other_draft
    assert updated.token != session.token


async def test_filter_hub_escapes_html_and_hides_coordinates_city_id_and_token() -> (
    None
):
    message, answer = _make_message()
    session = _combined_session()

    await show_filter_hub(message, session)

    sent = _sent_messages(answer)
    assert len(sent) == 1
    text, markup = sent[0]
    assert escape(SECRET_KEYWORD, quote=True) in text
    assert escape(CITY_LABEL, quote=True) in text
    assert "10 км" in text
    assert "0.00" in text and "1500.50" in text
    for forbidden in (
        str(CITY_ID),
        CITY_ID.hex,
        str(LAT),
        str(LON),
        TOKEN,
        "<script>",
    ):
        assert forbidden not in text

    btns = _buttons(markup)
    assert btns == [
        ("Ключевые слова", f"src:flt:kw:{TOKEN}"),
        ("Цена", f"src:flt:price:{TOKEN}"),
        ("Сортировка", f"src:flt:sort:{TOKEN}"),
        ("Размер страницы", f"src:flt:size:{TOKEN}"),
        ("Найти объявления", f"src:act:run:{TOKEN}"),
        ("Сбросить фильтры", f"src:act:reset:{TOKEN}"),
        ("Отменить поиск", f"src:act:cancel:{TOKEN}"),
        ("В главное меню", f"src:act:menu:{TOKEN}"),
    ]


async def test_filter_hub_renders_city_button_only_when_city_enabled() -> None:
    session = _combined_session()

    msg_wired, ans_wired = _make_message()
    await show_filter_hub(msg_wired, session, city_enabled=True)
    wired_sent = _sent_messages(ans_wired)
    assert len(wired_sent) == 1
    assert _buttons(wired_sent[0][1]) == [
        ("Ключевые слова", f"src:flt:kw:{TOKEN}"),
        ("Город", f"src:flt:city:{TOKEN}"),
        ("Цена", f"src:flt:price:{TOKEN}"),
        ("Сортировка", f"src:flt:sort:{TOKEN}"),
        ("Размер страницы", f"src:flt:size:{TOKEN}"),
        ("Найти объявления", f"src:act:run:{TOKEN}"),
        ("Сбросить фильтры", f"src:act:reset:{TOKEN}"),
        ("Отменить поиск", f"src:act:cancel:{TOKEN}"),
        ("В главное меню", f"src:act:menu:{TOKEN}"),
    ]

    msg_unwired, ans_unwired = _make_message()
    await show_filter_hub(msg_unwired, session, city_enabled=False)
    unwired_sent = _sent_messages(ans_unwired)
    assert len(unwired_sent) == 1
    assert all(cb != f"src:flt:city:{TOKEN}" for _, cb in _buttons(unwired_sent[0][1]))


async def test_filter_hub_escapes_notice_and_renders_city_without_label() -> None:
    message, answer = _make_message()
    session = replace(_combined_session(), city_label=None)
    notice = 'Проверьте фильтры: <min> & "max"'

    await show_filter_hub(message, session, notice=notice)

    sent = _sent_messages(answer)
    assert len(sent) == 1
    text, _ = sent[0]
    assert escape(notice, quote=True) in text
    assert "<min>" not in text
    assert "Город: выбран" in text
    for forbidden in (str(CITY_ID), CITY_ID.hex, str(LAT), str(LON), TOKEN):
        assert forbidden not in text


async def test_search_results_render_complete_src007_summary_and_radius_band() -> None:
    message, answer = _make_message()
    session = _combined_session(offset=5, has_more=True, limit=2)
    free_item = _sample_item(1, amount=Decimal("0.00"), distance_bucket_km=3)
    paid_item = _sample_item(
        2,
        amount=Decimal("250.50"),
        distance_bucket_km=10,
        photo_count=0,
        title="Велосипед городской",
    )
    page = SearchPage(
        (free_item, paid_item), next_offset=7, navigation_limit_reached=False
    )
    assert page.valid_for(session.draft, session.offset)
    view = SearchView(
        "Найденные объявления",
        session.to_state(),
        items=page.items,
        navigation_limit_reached=page.navigation_limit_reached,
    )

    await show_search_results(message, session, view)

    sent = _sent_messages(answer)
    assert len(sent) == 1
    text, markup = sent[0]
    assert escape(INJECTED_TITLE, quote=True) in text
    assert "<a href=" not in text
    assert "Инструменты" in text
    assert "Бесплатно" in text and "0.00" in text
    assert "250.50" in text
    assert "Рубли" in text and "День" in text
    assert escape(CITY_LABEL, quote=True) in text
    assert "Фотографий: 2" in text
    assert "Фотографий: нет" in text
    assert "Создано: 2026-02-01 10:05 UTC" in text
    assert "Опубликовано" not in text
    assert "до 3 км" in text
    assert "до 10 км" in text
    for forbidden in (str(CITY_ID), CITY_ID.hex, str(LAT), str(LON), TOKEN):
        assert forbidden not in text

    callbacks = [cb for _, cb in _buttons(markup)]
    assert callbacks[:2] == [
        f"src:open:{free_item.listing_id.hex}",
        f"src:open:{paid_item.listing_id.hex}",
    ]
    assert f"src:nav:back:{TOKEN}" in callbacks
    assert f"src:nav:next:{TOKEN}" in callbacks
    assert f"src:nav:retry:{TOKEN}" in callbacks
    assert f"src:act:filters:{TOKEN}" in callbacks
    assert f"src:act:reset:{TOKEN}" in callbacks
    assert f"src:act:menu:{TOKEN}" in callbacks


async def test_non_radius_summary_omits_distance_and_cap_omits_next() -> None:
    message, answer = _make_message()
    draft = SearchDraft(telegram_user_id=ACTOR.telegram_user_id, limit=5)
    session = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token=TOKEN,
        draft=draft,
        offset=995,
        has_more=False,
    )
    items = tuple(_sample_item(i, distance_bucket_km=None) for i in range(5, 0, -1))
    page = SearchPage(items, next_offset=None, navigation_limit_reached=True)
    assert page.valid_for(draft, session.offset)
    view = SearchView(
        "Показаны первые 1000 объявлений. Уточните фильтры, чтобы продолжить поиск.",
        session.to_state(),
        items=page.items,
        navigation_limit_reached=page.navigation_limit_reached,
    )

    await show_search_results(message, session, view)

    sent = _sent_messages(answer)
    assert len(sent) == 1
    text, markup = sent[-1]
    assert "1000" in text
    assert "Расстояние" not in text and " км" not in text
    callbacks = [cb for _, cb in _buttons(markup)]
    assert callbacks[:5] == [f"src:open:{item.listing_id.hex}" for item in items]
    assert f"src:nav:next:{TOKEN}" not in callbacks
    assert f"src:nav:back:{TOKEN}" in callbacks


async def test_search_results_error_view_and_emoji_button_truncation() -> None:
    message, answer = _make_message()
    session = _combined_session(offset=5, has_more=True)
    err_view = SearchView(
        "Поиск временно недоступен. Повторите попытку позже.",
        session.to_state(),
        error=Code.UNAVAILABLE,
    )

    await show_search_results(message, session, err_view)

    sent = _sent_messages(answer)
    assert len(sent) == 1
    btns = _buttons(sent[0][1])
    assert btns == [
        ("Повторить", f"src:nav:retry:{TOKEN}"),
        ("Фильтры", f"src:act:filters:{TOKEN}"),
        ("Сбросить фильтры", f"src:act:reset:{TOKEN}"),
        ("В главное меню", f"src:act:menu:{TOKEN}"),
    ]

    msg2, ans2 = _make_message()
    draft = SearchDraft(telegram_user_id=ACTOR.telegram_user_id, limit=2)
    sess2 = SearchSession(ACTOR.telegram_user_id, TOKEN, draft)
    item1 = _sample_item(2, title="A" * 59 + "😀😀", distance_bucket_km=None)
    item2 = _sample_item(1, title="A" * 58 + "😀😀", distance_bucket_km=None)
    page = SearchPage((item1, item2), next_offset=None)
    assert page.valid_for(draft, 0)
    ok_view = SearchView("Найденные объявления", sess2.to_state(), items=page.items)

    await show_search_results(msg2, sess2, ok_view)

    open_buttons = _buttons(_sent_messages(ans2)[-1][1])[:2]
    assert open_buttons[0][0].endswith("…")
    assert _utf16_len(open_buttons[0][0]) == 63
    assert open_buttons[1][0].endswith("😀…")
    assert _utf16_len(open_buttons[1][0]) == 64


async def test_twenty_max_length_summaries_split_losslessly_with_order_and_controls() -> (
    None
):
    message, answer = _make_message()
    draft = SearchDraft(telegram_user_id=ACTOR.telegram_user_id, limit=20)
    session = SearchSession(
        telegram_user_id=ACTOR.telegram_user_id,
        token=TOKEN,
        draft=draft,
        offset=0,
        has_more=True,
    )
    items = tuple(
        _sample_item(
            21 - idx,
            title=f"M{idx:02d} " + '<&"😀' * 29,
            city_label=f"C{idx:02d} " + ('<&"😀' * 55)[:218],
            distance_bucket_km=None,
        )
        for idx in range(1, 21)
    )
    for item in items:
        assert len(item.title) == MAX_TITLE_LENGTH == 120
        assert len(item.city_label) == MAX_CITY_LABEL_LENGTH == 222
        assert item.valid_for(draft)
    page = SearchPage(items, next_offset=20, navigation_limit_reached=False)
    assert page.valid_for(draft, session.offset)
    view = SearchView(
        "Найденные объявления",
        session.to_state(),
        items=page.items,
        navigation_limit_reached=page.navigation_limit_reached,
    )

    await show_search_results(message, session, view)

    sent = _sent_messages(answer)
    assert len(sent) >= 2
    for _, markup in sent[:-1]:
        assert markup is None
    final_markup = sent[-1][1]
    assert final_markup is not None

    blocks = "\n\n".join(text for text, _ in sent).split("\n\n")
    assert len(blocks) == 21
    assert _decode_valid_html_chunk(blocks[0]) == view.message
    for idx, (block, item) in enumerate(zip(blocks[1:], items, strict=True), start=1):
        lines = block.split("\n")
        assert len(lines) == 6
        title_prefix = f"{idx}. <b>"
        assert lines[0].startswith(title_prefix) and lines[0].endswith("</b>")
        escaped_title = lines[0].removeprefix(title_prefix).removesuffix("</b>")
        assert _decode_valid_html_chunk(escaped_title) == item.title
        assert lines[1] == "Категория: Инструменты"
        assert lines[2] == "Цена: Бесплатно (0.00 · Рубли / День)"
        assert lines[3].startswith("Город: ")
        escaped_city = lines[3].removeprefix("Город: ")
        assert _decode_valid_html_chunk(escaped_city) == item.city_label
        assert lines[4] == "Фотографий: 2"
        assert lines[5] == "Создано: 2026-02-01 10:05 UTC"
    assert "<&" not in "\n".join(text for text, _ in sent)

    callbacks = [cb for _, cb in _buttons(final_markup)]
    assert callbacks[:20] == [f"src:open:{item.listing_id.hex}" for item in items]
    assert f"src:nav:next:{TOKEN}" in callbacks
    assert f"src:nav:back:{TOKEN}" not in callbacks


async def test_public_detail_renders_all_13_fields_and_splits_max_length_losslessly() -> (
    None
):
    message, answer = _make_message()
    session = _combined_session()
    max_desc = "".join(f"D{i:03d}<&\"'😀" for i in range(444)) + "DEND"
    max_terms = "".join(f"T{i:03d}<&\"'😀" for i in range(222)) + "TE"
    assert len(max_desc) == 4000
    assert len(max_terms) == 2000

    detail = _sample_detail(
        amount=Decimal("0.00"),
        photo_positions=(0, 1, 2),
        description=max_desc,
        rental_terms=max_terms,
    )
    assert detail.valid_for(LISTING_ID)

    await show_public_detail(message, detail, session=session)

    sent = _sent_messages(answer)
    assert len(sent) >= 5
    for _, markup in sent[:-1]:
        assert markup is None
    header = sent[0][0]
    assert escape(INJECTED_TITLE, quote=True) in header
    assert f"<code>{LISTING_ID}</code>" in header
    assert "Фото и видео" in header
    assert "Бесплатно" in header and "0.00" in header
    assert "Евро" in header and "Неделя" in header
    assert escape(CITY_LABEL, quote=True) in header
    assert "3" in header and "1, 2, 3" in header
    assert "Через бота и напрямую" in header
    assert "Создано: 2026-02-01 10:05 UTC" in header
    assert "Обновлено: 2026-02-02 14:30 UTC" in header
    assert "Расстояние" not in header and " км" not in header
    for forbidden in (str(CITY_ID), CITY_ID.hex, str(LAT), str(LON), TOKEN):
        assert forbidden not in "\n".join(text for text, _ in sent)

    # Validate each chunk independently as intact HTML before decoding.
    body_messages = [text for text, _ in sent[1:]]
    desc_start = next(
        i for i, chunk in enumerate(body_messages) if "<b>Описание</b>" in chunk
    )
    terms_start = next(
        i for i, chunk in enumerate(body_messages) if "<b>Условия аренды</b>" in chunk
    )
    assert desc_start == 0
    desc_chunks = body_messages[desc_start:terms_start]
    terms_chunks = body_messages[terms_start:]
    assert len(desc_chunks) >= 2
    assert len(terms_chunks) >= 2

    decoded_desc = "".join(
        _decode_valid_html_chunk(chunk, heading="Описание" if i == 0 else None)
        for i, chunk in enumerate(desc_chunks)
    )
    decoded_terms = "".join(
        _decode_valid_html_chunk(chunk, heading="Условия аренды" if i == 0 else None)
        for i, chunk in enumerate(terms_chunks)
    )
    assert decoded_desc == max_desc
    assert decoded_terms == max_terms

    callbacks = [cb for _, cb in _buttons(sent[-1][1])]
    assert callbacks == [
        f"src:nav:retry:{TOKEN}",
        f"src:act:filters:{TOKEN}",
        f"src:act:menu:{TOKEN}",
    ]


async def test_public_detail_empty_photos_and_stateless_buttons() -> None:
    message, answer = _make_message()
    detail = _sample_detail(amount=Decimal("45.00"), photo_positions=())
    assert detail.valid_for(LISTING_ID)

    await show_public_detail(message, detail, session=None)

    sent = _sent_messages(answer)
    header = sent[0][0]
    assert "45.00" in header and "Бесплатно" not in header
    assert "Фотографии: нет" in header
    assert [cb for _, cb in _buttons(sent[-1][1])] == ["nav:search", "src:exit"]


async def test_detail_unavailable_and_sanitized_error_views() -> None:
    message, answer = _make_message()
    session = _combined_session()
    await show_detail_unavailable(message, session=session)
    text, markup = _sent_messages(answer)[0]
    assert text == "Объявление сейчас недоступно."
    assert [cb for _, cb in _buttons(markup)] == [
        f"src:nav:retry:{TOKEN}",
        f"src:act:filters:{TOKEN}",
        f"src:act:menu:{TOKEN}",
    ]

    texts: dict[Code, str] = {}
    for code in (
        Code.UNREGISTERED,
        Code.LEGAL_RECORDS_REQUIRED,
        Code.FORBIDDEN,
        Code.ACTOR_MISMATCH,
        Code.RATE_LIMITED,
        Code.UNAVAILABLE,
        Code.INVALID_RESPONSE,
    ):
        msg, ans = _make_message()
        retryable = code in {Code.RATE_LIMITED, Code.UNAVAILABLE, Code.INVALID_RESPONSE}
        await show_detail_error(
            msg,
            code,
            session=session if retryable else None,
            listing_id=LISTING_ID if retryable else None,
        )
        rendered, reply_markup = _sent_messages(ans)[0]
        texts[code] = rendered
        cbs = [cb for _, cb in _buttons(reply_markup)]
        if retryable:
            assert f"src:open:{LISTING_ID.hex}" in cbs
            assert f"src:act:menu:{TOKEN}" in cbs
        else:
            assert cbs == ["src:exit"]

    assert texts[Code.UNAVAILABLE] == texts[Code.INVALID_RESPONSE]
    assert (
        len(
            {
                texts[Code.UNREGISTERED],
                texts[Code.LEGAL_RECORDS_REQUIRED],
                texts[Code.FORBIDDEN],
                texts[Code.ACTOR_MISMATCH],
                texts[Code.RATE_LIMITED],
                texts[Code.UNAVAILABLE],
            }
        )
        == 6
    )

    auth_text = "Откройте /start & подтвердите <документы>."
    msg_auth, ans_auth = _make_message()
    await show_auth_error(msg_auth, auth_text)
    rendered_auth, markup_auth = _sent_messages(ans_auth)[0]
    assert _decode_valid_html_chunk(rendered_auth) == auth_text
    assert [cb for _, cb in _buttons(markup_auth)] == ["src:exit"]

    cancel_text = "Поиск <отменён>."
    msg_cancel, ans_cancel = _make_message()
    await show_cancelled(msg_cancel, cancel_text)
    rendered_cancel, markup_cancel = _sent_messages(ans_cancel)[0]
    assert _decode_valid_html_chunk(rendered_cancel) == cancel_text
    assert [cb for _, cb in _buttons(markup_cancel)] == ["nav:search", "src:exit"]

    expired_text = "Сеанс поиска истёк. Откройте поиск заново."
    msg_exp, ans_exp = _make_message()
    await show_expired(msg_exp)
    rendered_exp, markup_exp = _sent_messages(ans_exp)[0]
    assert _decode_valid_html_chunk(rendered_exp) == expired_text
    assert [cb for _, cb in _buttons(markup_exp)] == ["nav:search", "src:exit"]


def test_callback_byte_limits_session_36_stateless_41_and_telegram_64() -> None:
    from telegram_gateway.bot.search_filter_rendering import parse_filter_callback

    stateless_open = f"src:open:{LISTING_ID.hex}"
    assert len(stateless_open.encode("utf-8")) == 41
    assert parse_callback(stateless_open) == ["open", LISTING_ID.hex]

    session_callbacks = (
        f"src:act:filters:{TOKEN}",
        f"src:nav:retry:{TOKEN}",
        f"src:flt:price:{TOKEN}",
        f"src:clr:price:{TOKEN}",
        f"src:pcur:RUB:{TOKEN}",
        f"src:punit:RUB:MONTH:{TOKEN}",
        f"src:pbnd:back:{TOKEN}",
    )
    for raw in session_callbacks:
        assert len(raw.encode("utf-8")) <= 36
    assert len(f"src:punit:RUB:MONTH:{TOKEN}".encode()) == 36
    assert parse_filter_callback(f"src:punit:RUB:MONTH:{TOKEN}") == [
        "punit",
        "RUB",
        "MONTH",
        TOKEN,
    ]
    sort_callbacks = (
        (f"src:flt:sort:{TOKEN}", ["flt", "sort", TOKEN], 29),
        (f"src:sort:NEWEST:{TOKEN}", ["sort", "NEWEST", TOKEN], 32),
        (f"src:sort:PRICE_ASC:{TOKEN}", ["sort", "PRICE_ASC", TOKEN], 35),
        (f"src:sort:PRICE_DESC:{TOKEN}", ["sort", "PRICE_DESC", TOKEN], 36),
        (f"src:sort:DISTANCE_ASC:{TOKEN}", ["sort", "DISTANCE_ASC", TOKEN], 38),
    )
    for raw, parsed, byte_len in sort_callbacks:
        encoded = raw.encode("utf-8")
        assert len(encoded) == byte_len <= 64
        assert parse_filter_callback(raw) == parsed
    oversized = "src:flt:" + "a" * 57
    assert len(oversized.encode("utf-8")) == 65
    assert parse_callback(oversized) is None
    assert parse_filter_callback(oversized) is None


async def test_seventeen_search_states_and_session_with_draft_resets_offset() -> None:
    from aiogram.fsm.state import State

    from telegram_gateway.bot.search_context import (
        CURRENCY_PERIOD_STATE,
        PASSIVE_STATES,
        PERIOD_STATE_CURRENCY,
        SEARCH_STATES,
        is_search_state,
    )

    expected_names = (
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
        "choosing_city",
        "city_error",
        "choosing_sort",
        "choosing_page_size",
    )
    resolved: dict[str, State] = {}
    for name in expected_names:
        state_obj = getattr(SearchStates, name, None)
        assert isinstance(state_obj, State), f"Missing SearchStates.{name}"
        resolved[name] = state_obj
    all_states = set(resolved.values())
    assert len(SEARCH_STATES) == 17
    assert SEARCH_STATES == frozenset(state.state for state in all_states)
    assert len(PASSIVE_STATES) == 13
    assert {
        resolved["awaiting_keyword"],
        resolved["awaiting_min_price"],
        resolved["awaiting_max_price"],
        resolved["awaiting_city_query"],
    }.isdisjoint(PASSIVE_STATES)
    assert {
        resolved["choosing_city"],
        resolved["city_error"],
        resolved["choosing_sort"],
        resolved["choosing_page_size"],
    } <= set(PASSIVE_STATES)
    assert set(CURRENCY_PERIOD_STATE) == {Currency.RUB, Currency.USD, Currency.EUR}
    assert {
        state.state: cur for cur, state in CURRENCY_PERIOD_STATE.items()
    } == PERIOD_STATE_CURRENCY
    for state in all_states:
        assert is_search_state(state.state) is True
    assert is_search_state(None) is False
    assert is_search_state("DraftStates:waiting_text") is False

    storage = MemoryStorage()
    key = StorageKey(bot_id=1, chat_id=ACTOR.telegram_user_id, user_id=42)
    fsm = FSMContext(storage=storage, key=key)
    session = _combined_session(offset=15, has_more=True)
    expected_keys = set(session.to_storage())

    await session.save(fsm, SearchStates.detail)
    assert await fsm.get_state() == SearchStates.detail.state
    assert set(await fsm.get_data()) == expected_keys

    same_city_draft = replace(session.draft, keyword="новая дрель")
    updated = session.with_draft(same_city_draft)
    assert updated.token != session.token
    assert updated.draft == same_city_draft
    assert updated.city_label == CITY_LABEL
    assert updated.offset == 0
    assert updated.has_more is False

    other_city = UUID("00000000-0000-4000-8000-0000000000ef")
    cleared_city = session.with_draft(replace(session.draft, city_id=other_city))
    assert cleared_city.city_label is None
    assert cleared_city.offset == 0
    assert cleared_city.has_more is False
