"""Russian HTML prompts and strict callback grammar for keyword and price filters."""

import re
from html import escape

from aiogram.types import Message

from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot import search_rendering as render
from telegram_gateway.bot.draft_rendering import Button
from telegram_gateway.bot.search_context import (
    MAX_CITY_CANDIDATES,
    SearchSession,
    has_price_unit,
    has_radius,
)
from telegram_gateway.discovery.domain.criteria import SearchDraft, SearchSort
from telegram_gateway.listings import draft_labels as labels
from telegram_gateway.listings.draft_values import (
    GatewayCurrency,
    GatewayRentalPeriodUnit,
)

_TOKEN, _ID = r"[0-9a-f]{16}", r"[0-9a-f]{32}"
_FILTER_CALLBACK = re.compile(
    rf"src:(?:flt:(?:kw|price|city|sort|size):{_TOKEN}"
    rf"|clr:(?:kw|price|pmin|pmax|city):{_TOKEN}"
    rf"|city:(?:all|retry|query):{_TOKEN}"
    rf"|csel:{_ID}:{_TOKEN}"
    rf"|sort:(?:NEWEST|PRICE_ASC|PRICE_DESC|DISTANCE_ASC):{_TOKEN}"
    rf"|size:(?:[1-9]|1[0-9]|20):{_TOKEN}"
    rf"|pcur:(?:RUB|USD|EUR):{_TOKEN}"
    rf"|punit:(?:RUB|USD|EUR):(?:HOUR|DAY|WEEK|MONTH):{_TOKEN}"
    rf"|pbnd:(?:min|max|unit|back):{_TOKEN})"
)


def parse_filter_callback(raw: str) -> list[str] | None:
    if (
        type(raw) is not str
        or len(raw.encode("utf-8", errors="surrogatepass")) > 64
        or _FILTER_CALLBACK.fullmatch(raw) is None
    ):
        return None
    return raw.split(":")[1:]


def _escape_controls(tok: str) -> tuple[Button, Button]:
    return (
        ("К фильтрам", f"src:act:filters:{tok}"),
        ("Отменить поиск", f"src:act:cancel:{tok}"),
    )


def _unit_label(d: SearchDraft) -> str:
    if d.currency is None or d.period_unit is None:
        return ""
    return (
        f"{labels.CURRENCY_LABELS[d.currency]} / "
        f"{labels.PERIOD_UNIT_LABELS[d.period_unit]}"
    )


async def show_keyword_prompt(
    message: Message, session: SearchSession, *, error: str | None = None
) -> None:
    kw, tok = session.draft.keyword, session.token
    lines = [
        *([] if not error else [escape(error, quote=True)]),
        "<b>Ключевые слова</b>",
        *([] if kw is None else [f"Текущее значение: {escape(kw, quote=True)}"]),
        "Введите до 8 слов в одну строку (от 2 до 100 символов после обработки).",
    ]
    clear = [] if kw is None else [("Очистить ключевые слова", f"src:clr:kw:{tok}")]
    await ui.reply(message, "\n".join(lines), *clear, *_escape_controls(tok))


async def show_currency_picker(message: Message, session: SearchSession) -> None:
    tok = session.token
    buttons: list[Button] = [
        (labels.CURRENCY_LABELS[cur], f"src:pcur:{cur.value}:{tok}")
        for cur in GatewayCurrency
    ]
    if _unit_label(session.draft):
        buttons.append(("Сбросить фильтр цены", f"src:clr:price:{tok}"))
    await ui.reply(
        message,
        "<b>Фильтр цены</b>\nВыберите валюту:",
        *buttons,
        *_escape_controls(tok),
    )


async def show_period_picker(
    message: Message, session: SearchSession, currency: GatewayCurrency
) -> None:
    tok = session.token
    buttons: list[Button] = [
        (
            labels.PERIOD_UNIT_LABELS[unit],
            f"src:punit:{currency.value}:{unit.value}:{tok}",
        )
        for unit in GatewayRentalPeriodUnit
    ]
    text = (
        f"<b>Фильтр цены</b>\n"
        f"Валюта: {labels.CURRENCY_LABELS[currency]}\n"
        "Выберите период аренды:"
    )
    await ui.reply(
        message,
        text,
        *buttons,
        ("Изменить валюту", f"src:pbnd:unit:{tok}"),
        *_escape_controls(tok),
    )


async def show_price_menu(message: Message, session: SearchSession) -> None:
    d, tok = session.draft, session.token
    low = "не задана" if d.min_price is None else f"{d.min_price:.2f}"
    high = "не задана" if d.max_price is None else f"{d.max_price:.2f}"
    text = "\n".join(
        (
            "<b>Фильтр цены</b>",
            f"Валюта и период: {_unit_label(d)}",
            f"Минимальная цена: {low}",
            f"Максимальная цена: {high}",
        )
    )
    buttons: list[Button] = [
        ("Минимальная цена", f"src:pbnd:min:{tok}"),
        ("Максимальная цена", f"src:pbnd:max:{tok}"),
        *([] if d.min_price is None else [("Сбросить минимум", f"src:clr:pmin:{tok}")]),
        *(
            []
            if d.max_price is None
            else [("Сбросить максимум", f"src:clr:pmax:{tok}")]
        ),
        ("Изменить валюту и период", f"src:pbnd:unit:{tok}"),
        ("Сбросить фильтр цены", f"src:clr:price:{tok}"),
        *_escape_controls(tok),
    ]
    await ui.reply(message, text, *buttons)


async def show_price_bound_prompt(
    message: Message,
    session: SearchSession,
    *,
    is_max: bool,
    error: str | None = None,
) -> None:
    tok = session.token
    heading = "Максимальная цена" if is_max else "Минимальная цена"
    unit = _unit_label(session.draft)
    lines = [
        *([] if not error else [escape(error, quote=True)]),
        f"<b>{heading}</b>",
        *([] if not unit else [f"Валюта и период: {unit}"]),
        "Введите сумму от 0 с точностью до двух знаков после запятой (0 — бесплатно).",
    ]
    await ui.reply(
        message,
        "\n".join(lines),
        ("К фильтру цены", f"src:pbnd:back:{tok}"),
        *_escape_controls(tok),
    )


def _current_city_line(session: SearchSession) -> list[str]:
    if session.draft.city_id is None:
        return []
    label = (
        escape(session.city_label, quote=True)
        if session.city_label is not None
        else "выбран"
    )
    return [f"Текущий город: {label}"]


async def show_city_query_prompt(
    message: Message,
    session: SearchSession,
    *,
    error: str | None = None,
    notice: str | None = None,
) -> None:
    tok = session.token
    lines = [
        *([] if not error else [escape(error, quote=True)]),
        *([] if not notice else [escape(notice, quote=True)]),
        "<b>Фильтр города</b>",
        *_current_city_line(session),
        "Введите название города для поиска по каталогу или откройте список городов.",
    ]
    buttons: list[Button] = [
        ("Показать список городов", f"src:city:all:{tok}"),
        *(
            []
            if session.draft.city_id is None
            else [("Сбросить город", f"src:clr:city:{tok}")]
        ),
        *_escape_controls(tok),
    ]
    await ui.reply(message, "\n".join(lines), *buttons)


async def show_city_candidates(
    message: Message,
    session: SearchSession,
    *,
    notice: str | None = None,
    truncated: bool = False,
) -> None:
    tok = session.token
    header = [
        *([] if not notice else [escape(notice, quote=True)]),
        "<b>Выберите город</b>",
        *_current_city_line(session),
        *(
            [
                f"Показаны первые {MAX_CITY_CANDIDATES} городов. "
                "Уточните запрос, чтобы сузить список."
            ]
            if truncated
            else []
        ),
    ]
    blocks = [
        f"{idx}. {escape(label, quote=True)}"
        for idx, (_, label) in enumerate(session.city_candidates, start=1)
    ]
    buttons: list[Button] = [
        (render.truncate_button(f"{idx}. {label}"), f"src:csel:{cid.hex}:{tok}")
        for idx, (cid, label) in enumerate(session.city_candidates, start=1)
    ]
    buttons.append(("Новый поиск города", f"src:city:query:{tok}"))
    if session.draft.city_id is not None:
        buttons.append(("Сбросить город", f"src:clr:city:{tok}"))
    buttons.extend(_escape_controls(tok))
    await render.deliver(
        message, render.pack_blocks("\n".join(header), blocks), buttons
    )


async def show_city_error(message: Message, session: SearchSession, text: str) -> None:
    tok = session.token
    lines = [escape(text, quote=True), *_current_city_line(session)]
    buttons: list[Button] = [
        ("Повторить", f"src:city:retry:{tok}"),
        ("Новый поиск города", f"src:city:query:{tok}"),
        *(
            []
            if session.draft.city_id is None
            else [("Сбросить город", f"src:clr:city:{tok}")]
        ),
        *_escape_controls(tok),
    ]
    await ui.reply(message, "\n".join(lines), *buttons)


async def show_sort_picker(message: Message, session: SearchSession) -> None:
    d, tok = session.draft, session.token
    unit_ok, radius_ok = has_price_unit(d), has_radius(d)
    lines = [
        "<b>Сортировка</b>",
        f"Текущая сортировка: {render.SORT_LABELS[d.sort]}",
        *(
            []
            if unit_ok
            else [
                "Сортировка по цене доступна после выбора валюты и периода "
                "в фильтре «Цена»."
            ]
        ),
    ]
    options: list[SearchSort] = [SearchSort.NEWEST]
    if unit_ok:
        options.extend((SearchSort.PRICE_ASC, SearchSort.PRICE_DESC))
    if radius_ok:
        options.append(SearchSort.DISTANCE_ASC)
    buttons: list[Button] = [
        (render.SORT_LABELS[opt], f"src:sort:{opt.value}:{tok}") for opt in options
    ]
    await ui.reply(message, "\n".join(lines), *buttons, *_escape_controls(tok))


async def show_page_size_picker(message: Message, session: SearchSession) -> None:
    tok = session.token
    buttons: list[Button] = [
        (str(size), f"src:size:{size}:{tok}") for size in range(1, 21)
    ]
    await ui.reply(
        message,
        f"<b>Размер страницы</b>\nТекущее значение: {session.draft.limit}\n"
        "Выберите количество объявлений на странице:",
        *buttons,
        *_escape_controls(tok),
    )
