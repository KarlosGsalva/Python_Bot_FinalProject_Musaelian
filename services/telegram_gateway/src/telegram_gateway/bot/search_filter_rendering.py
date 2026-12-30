"""Russian HTML prompts and strict callback grammar for keyword and price filters."""

import re
from html import escape

from aiogram.types import Message

from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.draft_rendering import Button
from telegram_gateway.bot.search_context import SearchSession
from telegram_gateway.discovery.domain.criteria import SearchDraft
from telegram_gateway.listings import draft_labels as labels
from telegram_gateway.listings.draft_values import (
    GatewayCurrency,
    GatewayRentalPeriodUnit,
)

_TOKEN = r"[0-9a-f]{16}"
_FILTER_CALLBACK = re.compile(
    rf"src:(?:flt:(?:kw|price):{_TOKEN}"
    rf"|clr:(?:kw|price|pmin|pmax):{_TOKEN}"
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
