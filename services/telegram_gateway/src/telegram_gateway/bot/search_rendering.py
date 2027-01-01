"""Russian HTML presentation, lossless UTF-16 delivery and callback grammar."""

import re
from datetime import UTC, datetime
from decimal import Decimal
from html import escape
from uuid import UUID

from aiogram.types import Message

from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.draft_rendering import Button
from telegram_gateway.bot.search_context import SearchSession
from telegram_gateway.discovery.application.search import SearchView
from telegram_gateway.discovery.domain.criteria import SearchDraft, SearchSort
from telegram_gateway.discovery.domain.detail import PublicListingDetail
from telegram_gateway.discovery.domain.results import SearchItem
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.listings import draft_labels as labels
from telegram_gateway.listings.draft_values import (
    GatewayCurrency,
    GatewayRentalPeriodUnit,
)

MESSAGE_LIMIT = 4096
_BUTTON_LIMIT = 64
_TOKEN, _ID = r"[0-9a-f]{16}", r"[0-9a-f]{32}"
_CALLBACK = re.compile(
    rf"src:(?:act:(?:run|reset|cancel|filters|menu):{_TOKEN}"
    rf"|nav:(?:next|back|retry):{_TOKEN}|open:{_ID}|exit)"
)
SORT_LABELS = {
    SearchSort.NEWEST: "Сначала новые",
    SearchSort.PRICE_ASC: "Сначала дешевле",
    SearchSort.PRICE_DESC: "Сначала дороже",
    SearchSort.DISTANCE_ASC: "Сначала ближе",
}
AUTH_CODES = frozenset(
    (
        Code.UNREGISTERED,
        Code.LEGAL_RECORDS_REQUIRED,
        Code.FORBIDDEN,
        Code.ACTOR_MISMATCH,
    )
)
_DETAIL_ERRORS = {
    Code.UNREGISTERED: "Для просмотра объявления пройдите регистрацию через /start.",
    Code.LEGAL_RECORDS_REQUIRED: (
        "Откройте /start и подтвердите актуальные условия и уведомление "
        "о конфиденциальности."
    ),
    Code.FORBIDDEN: "У вас нет доступа к просмотру объявления.",
    Code.ACTOR_MISMATCH: "Не удалось подтвердить вашу личность. Откройте поиск заново.",
    Code.RATE_LIMITED: "Слишком много запросов. Повторите попытку позже.",
}
_DETAIL_FALLBACK = "Не удалось загрузить объявление. Попробуйте позже."
_MAIN_EXIT: Button = ("В главное меню", "src:exit")
_NEW_SEARCH: Button = ("Новый поиск", "nav:search")


def parse_callback(raw: str) -> list[str] | None:
    if (
        type(raw) is not str
        or len(raw.encode("utf-8", errors="surrogatepass")) > 64
        or _CALLBACK.fullmatch(raw) is None
    ):
        return None
    return raw.split(":")[1:]


def _utf16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def truncate_button(label: str) -> str:
    if _utf16(label) <= _BUTTON_LIMIT:
        return label
    parts, units = [], 0
    for ch in label:
        width = 2 if ord(ch) > 0xFFFF else 1
        if units + width > _BUTTON_LIMIT - 1:
            break
        parts.append(ch)
        units += width
    return "".join(parts).rstrip() + "…"


def _field_chunks(heading: str, text: str) -> list[str]:
    prefix = f"<b>{heading}</b>\n"
    chunks, parts, units = [], [prefix], _utf16(prefix)
    for ch in text:
        escaped = escape(ch, quote=True)
        width = 2 if ord(ch) > 0xFFFF else len(escaped)
        if units + width > MESSAGE_LIMIT:
            chunks.append("".join(parts))
            parts, units = [], 0
        parts.append(escaped)
        units += width
    return [*chunks, "".join(parts)]


def pack_blocks(header: str, blocks: list[str]) -> list[str]:
    chunks, current, cur_len = [], header, _utf16(header)
    for block in blocks:
        block_len = _utf16(block)
        if cur_len + 2 + block_len > MESSAGE_LIMIT:
            chunks.append(current)
            current, cur_len = block, block_len
        else:
            current, cur_len = f"{current}\n\n{block}", cur_len + 2 + block_len
    return [*chunks, current]


async def deliver(message: Message, chunks: list[str], buttons: list[Button]) -> None:
    for chunk in chunks[:-1]:
        await ui.reply(message, chunk)
    await ui.reply(message, chunks[-1], *buttons)


def _price(
    amount: Decimal, currency: GatewayCurrency, period: GatewayRentalPeriodUnit
) -> str:
    unit = f"{labels.CURRENCY_LABELS[currency]} / {labels.PERIOD_UNIT_LABELS[period]}"
    return (
        f"Бесплатно ({amount:.2f} · {unit})"
        if amount == 0
        else f"{amount:.2f} · {unit}"
    )


def _ts(value: datetime) -> str:
    return f"{value.astimezone(UTC):%Y-%m-%d %H:%M} UTC"


def _price_filter(d: SearchDraft) -> str:
    if d.currency is None or d.period_unit is None:
        return "не задана"
    unit = (
        f"{labels.CURRENCY_LABELS[d.currency]} / "
        f"{labels.PERIOD_UNIT_LABELS[d.period_unit]}"
    )
    parts = [
        *([] if d.min_price is None else [f"от {d.min_price:.2f}"]),
        *([] if d.max_price is None else [f"до {d.max_price:.2f}"]),
    ]
    return f"{' '.join(parts)} · {unit}" if parts else unit


def _common_lines(entry: SearchItem | PublicListingDetail) -> list[str]:
    return [
        f"Категория: {labels.CATEGORY_LABELS[entry.category]}",
        f"Цена: {_price(entry.amount, entry.currency, entry.period_unit)}",
        f"Город: {escape(entry.city_label, quote=True)}",
    ]


def _format_item(index: int, item: SearchItem) -> str:
    photos = (
        f"Фотографий: {item.photo_count}" if item.photo_count else "Фотографий: нет"
    )
    lines = [
        f"{index}. <b>{escape(item.title, quote=True)}</b>",
        *_common_lines(item),
        photos,
        f"Создано: {_ts(item.created_at)}",
    ]
    if item.distance_bucket_km is not None:
        lines.append(f"Расстояние: до {item.distance_bucket_km} км")
    return "\n".join(lines)


def _detail_header(detail: PublicListingDetail) -> str:
    pos = detail.photo_positions
    ordered = ", ".join(str(p + 1) for p in pos)
    photos = (
        f"Фотографии: доступно {len(pos)} (порядок: {ordered})"
        if pos
        else "Фотографии: нет"
    )
    return "\n".join(
        (
            f"<b>{escape(detail.title, quote=True)}</b>",
            f"Идентификатор: <code>{detail.listing_id}</code>",
            *_common_lines(detail),
            photos,
            f"Связь: {labels.CONTACT_MODE_LABELS[detail.contact_mode]}",
            f"Создано: {_ts(detail.created_at)}",
            f"Обновлено: {_ts(detail.updated_at)}",
        )
    )


def _detail_buttons(session: SearchSession | None) -> list[Button]:
    if session is None:
        return [_NEW_SEARCH, _MAIN_EXIT]
    tok = session.token
    return [
        ("К результатам", f"src:nav:retry:{tok}"),
        ("К фильтрам", f"src:act:filters:{tok}"),
        ("В главное меню", f"src:act:menu:{tok}"),
    ]


async def show_filter_hub(
    message: Message,
    session: SearchSession,
    *,
    notice: str | None = None,
    city_enabled: bool = False,
) -> None:
    d, tok = session.draft, session.token
    kw = escape(d.keyword, quote=True) if d.keyword is not None else "не задано"
    city = (
        escape(session.city_label, quote=True)
        if session.city_label is not None
        else ("выбран" if d.city_id is not None else "не задан")
    )
    rad = f"задан, до {d.radius_km} км" if d.radius_km is not None else "не задан"
    lines = [
        *([] if not notice else [escape(notice, quote=True)]),
        "<b>Поиск объявлений</b>",
        f"Ключевые слова: {kw}",
        f"Город: {city}",
        f"Радиус: {rad}",
        f"Цена: {_price_filter(d)}",
        f"Сортировка: {SORT_LABELS[d.sort]}",
        f"На странице: {d.limit}",
    ]
    city_btn = [("Город", f"src:flt:city:{tok}")] if city_enabled else []
    await ui.reply(
        message,
        "\n".join(lines),
        ("Ключевые слова", f"src:flt:kw:{tok}"),
        *city_btn,
        ("Цена", f"src:flt:price:{tok}"),
        ("Сортировка", f"src:flt:sort:{tok}"),
        ("Размер страницы", f"src:flt:size:{tok}"),
        ("Найти объявления", f"src:act:run:{tok}"),
        ("Сбросить фильтры", f"src:act:reset:{tok}"),
        ("Отменить поиск", f"src:act:cancel:{tok}"),
        ("В главное меню", f"src:act:menu:{tok}"),
    )


async def show_search_results(
    message: Message, session: SearchSession, view: SearchView
) -> None:
    tok = session.token
    blocks = [_format_item(i, item) for i, item in enumerate(view.items, start=1)]
    buttons: list[Button] = [
        (truncate_button(f"{i}. {item.title}"), f"src:open:{item.listing_id.hex}")
        for i, item in enumerate(view.items, start=1)
    ]
    if view.error is None:
        if session.offset > 0:
            buttons.append(("Назад", f"src:nav:back:{tok}"))
        if session.has_more and not view.navigation_limit_reached:
            buttons.append(("Вперёд", f"src:nav:next:{tok}"))
        buttons.append(("Обновить", f"src:nav:retry:{tok}"))
    else:
        buttons.append(("Повторить", f"src:nav:retry:{tok}"))
    buttons.extend(
        (
            ("Фильтры", f"src:act:filters:{tok}"),
            ("Сбросить фильтры", f"src:act:reset:{tok}"),
            ("В главное меню", f"src:act:menu:{tok}"),
        )
    )
    await deliver(
        message, pack_blocks(escape(view.message, quote=True), blocks), buttons
    )


async def show_public_detail(
    message: Message,
    detail: PublicListingDetail,
    *,
    session: SearchSession | None = None,
) -> None:
    chunks = [
        _detail_header(detail),
        *_field_chunks("Описание", detail.description),
        *_field_chunks("Условия аренды", detail.rental_terms),
    ]
    await deliver(message, chunks, _detail_buttons(session))


async def show_detail_unavailable(
    message: Message, *, session: SearchSession | None = None
) -> None:
    await ui.reply(message, "Объявление сейчас недоступно.", *_detail_buttons(session))


async def show_detail_error(
    message: Message,
    code: Code,
    *,
    session: SearchSession | None = None,
    listing_id: UUID | None = None,
) -> None:
    text = _DETAIL_ERRORS.get(code, _DETAIL_FALLBACK)
    if code in AUTH_CODES:
        await ui.reply(message, text, _MAIN_EXIT)
        return
    retry = [] if listing_id is None else [("Повторить", f"src:open:{listing_id.hex}")]
    await ui.reply(message, text, *retry, *_detail_buttons(session))


async def show_auth_error(message: Message, text: str) -> None:
    await ui.reply(message, escape(text, quote=True), _MAIN_EXIT)


async def show_cancelled(message: Message, text: str) -> None:
    await ui.reply(message, escape(text, quote=True), _NEW_SEARCH, _MAIN_EXIT)


async def show_expired(message: Message) -> None:
    await ui.reply(
        message, "Сеанс поиска истёк. Откройте поиск заново.", _NEW_SEARCH, _MAIN_EXIT
    )
