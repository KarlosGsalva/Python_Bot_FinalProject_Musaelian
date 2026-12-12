"""Private Telegram context and Russian HTML replies for entry."""

from html import escape

from aiogram.enums import ChatType, ParseMode
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from telegram_gateway.bot.settings import GatewayRuntimeSettings
from telegram_gateway.identity.contract import (
    GatewayRegistrationRequest,
    GatewayTelegramActor,
)
from telegram_gateway.identity.domain.navigation import EntryNavigationView
from telegram_gateway.identity.domain.navigation import NavigationAction as Action

_TOKENS = {
    Action.START_REGISTRATION: "nav:start_registration",
    Action.UPDATE_LEGAL_RECORDS: "nav:update_legal",
    Action.VIEW_TERMS: "nav:view_terms",
    Action.VIEW_PRIVACY_NOTICE: "nav:view_privacy",
    Action.VIEW_HELP: "nav:view_help",
    Action.RETRY_ENTRY: "nav:retry_entry",
    Action.SEARCH_LISTINGS: "nav:search",
    Action.MY_LISTINGS: "nav:my_listings",
    Action.MY_INQUIRIES: "nav:my_inquiries",
    Action.MY_RENTALS: "nav:my_rentals",
    Action.MY_PROFILE: "nav:my_profile",
    Action.ADMIN_MODERATE_LISTINGS: "nav:admin_moderate_listings",
    Action.ADMIN_MODERATE_REVIEWS: "nav:admin_moderate_reviews",
    Action.ADMIN_RESOLVE_DISPUTES: "nav:admin_resolve_disputes",
    Action.ADMIN_HANDLE_SAFETY_REPORTS: "nav:admin_handle_safety_reports",
    Action.ADMIN_PRIVATE_FEEDBACK: "nav:admin_private_feedback",
    Action.ADMIN_DISPUTE_FALLBACK: "nav:admin_dispute_fallback",
    Action.ADMIN_MANAGE_MODERATORS: "nav:admin_manage_moderators",
}
NAVIGATION = {token: action for action, token in _TOKENS.items()}
CANCEL = ("Отменить регистрацию", "reg:cancel")
RETRY = ("Повторить вход", _TOKENS[Action.RETRY_ENTRY])
NAME_PROMPT = (
    "Введите имя в одну строку (от 1 до 100 символов, без управляющих символов). "
    "Телефон и электронная почта необязательны."
)


def extract_trusted_actor(
    event: Message | CallbackQuery,
) -> GatewayTelegramActor | None:
    message = event if isinstance(event, Message) else event.message
    user = event.from_user
    if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
        return None
    if not user or user.is_bot:
        return None
    try:
        return GatewayTelegramActor(user.id, user.username)
    except ValueError:
        return None


async def reply(message: Message, text: str, *buttons: tuple[str, str]) -> None:
    rows = [
        [InlineKeyboardButton(text=label, callback_data=token)]
        for label, token in buttons
    ]
    markup = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
    await message.answer(text, reply_markup=markup, parse_mode=ParseMode.HTML)


async def show_view(
    message: Message, view: EntryNavigationView, *, denied: bool = False
) -> None:
    lines = [escape(view.message)]
    if denied:
        lines.insert(0, "У вас нет доступа к этому действию.")
    if view.user:
        lines.append(f"Ваше имя: <code>{escape(view.user.display_name)}</code>")
    if view.resume_deep_link:
        lines.append(f"Код ссылки: <code>{escape(view.resume_deep_link)}</code>")
    buttons = [(option.label, _TOKENS[option.action]) for option in view.options]
    await reply(message, "\n".join(lines), *buttons)


def valid_name(raw: str | None, settings: GatewayRuntimeSettings) -> str | None:
    if not raw:
        return None
    try:
        return GatewayRegistrationRequest(
            raw, settings.terms_version, settings.privacy_notice_version
        ).display_name
    except ValueError:
        return None


async def ask_name(message: Message, suggested: str | None) -> None:
    if suggested:
        text = f"{NAME_PROMPT}\nИмя из Telegram: <code>{escape(suggested)}</code>"
        await reply(
            message, text, ("Использовать это имя", "reg:use_suggested"), CANCEL
        )
    else:
        await reply(message, NAME_PROMPT, CANCEL)


def overviews(settings: GatewayRuntimeSettings) -> dict[Action, str]:
    return {
        Action.VIEW_HELP: (
            "Здесь можно искать вещи в аренду и предлагать свои. "
            "Чтобы зарегистрироваться или вернуться в меню, отправьте /start."
        ),
        Action.VIEW_TERMS: (
            f"<b>Условия использования</b> (версия {escape(settings.terms_version)})\n"
            "Бот помогает владельцам и арендаторам находить друг друга. "
            "Для доступа к объявлениям нужно зарегистрироваться, принять условия "
            "и ознакомиться с уведомлением о конфиденциальности."
        ),
        Action.VIEW_PRIVACY_NOTICE: (
            "<b>Уведомление о конфиденциальности</b> "
            f"(версия {escape(settings.privacy_notice_version)})\n"
            "Для регистрации используются ваш идентификатор Telegram и выбранное имя. "
            "Телефон и электронная почта необязательны и по умолчанию скрыты. "
            "Уполномоченные представители администрации могут использовать их для "
            "разрешённой связи с вами, например для сообщения решения по спору. "
            "Для передачи контактов другим пользователям нужно отдельное согласие, "
            "которое можно отозвать. Подтверждение ознакомления не даёт такого согласия."
        ),
    }


async def ask_terms(message: Message, name: str, terms: str) -> None:
    text = f"Ваше имя: <code>{escape(name)}</code>\n\n{terms}\n\nПринимаете условия?"
    await reply(message, text, ("Принимаю условия", "reg:accept_terms"), CANCEL)


async def ask_privacy(message: Message, notice: str) -> None:
    await reply(
        message, notice, ("Подтверждаю ознакомление", "reg:ack_privacy"), CANCEL
    )
