from aiogram.types import WebAppInfo, ChatMemberLeft, ChatMemberBanned
from aiogram.utils.keyboard import (InlineKeyboardButton, InlineKeyboardMarkup,
                                    InlineKeyboardBuilder, ReplyKeyboardBuilder,
                                    ReplyKeyboardMarkup, KeyboardButton)

from typing import Iterable

from bot_settings.config_reader import config


async def create_subscribe_keyboard(bot, user_id):
    channels = [
        {"name": "PopTon [News]",
         "link": f"https://t.me/{config.channel_one}", "chat_id": f"@{config.channel_one}"},

        {"name": "TON Crypto Journey",
         "link": f"https://t.me/{config.channel_two}", "chat_id": f"@{config.channel_two}"},

        {"name": "Ton Crypto Journey chat",
         "link": f"https://t.me/{config.channel_three}", "chat_id": f"@{config.channel_three}"},
    ]
    buttons = []

    for channel in channels:
        member = await bot.get_chat_member(chat_id=channel["chat_id"], user_id=user_id)
        if isinstance(member, (ChatMemberLeft, ChatMemberBanned)):
            buttons.append(InlineKeyboardButton(text=f"❌ {channel['name']}", url=channel["link"]))

    if buttons:
        buttons.append(check_subscribe_btn)

    return buttons_maker(buttons, width=1)

back_btn = KeyboardButton(text="◀️ Назад")
back_to_main_menu_btn = InlineKeyboardButton(text="Назад", callback_data="to_main_menu")
back_to_choose_type_of_action_btn = InlineKeyboardButton(text="Назад", callback_data="add_admin_promotion")
back_to_admin_menu_btn = InlineKeyboardButton(text="Назад", callback_data="admin_menu")
to_admin_menu_btn = InlineKeyboardButton(text="В меню", callback_data="admin_menu")
back_to_promo_list_btn = InlineKeyboardButton(text="Назад", callback_data="to_promo_list")
back_to_requests_btn = InlineKeyboardButton(text="Назад", callback_data="withdrawn_requests_admin")

yes_btn = InlineKeyboardButton(text="✔️ Да", callback_data="yes")
no_btn = InlineKeyboardButton(text="❌ Нет", callback_data="no")


check_subscribe_btn = InlineKeyboardButton(text="Проверить", callback_data="check_subscribe")

bind_address_btn = KeyboardButton(text="🛠 Привязать адрес")
change_lang_btn = KeyboardButton(text="🌎 Сменить язык")

admin_btn = KeyboardButton(text="👨‍💻 Админ")
admin_requests_btn = InlineKeyboardButton(text="📜 Заявки на вывод TON", callback_data="withdrawn_requests_admin")

add_promotion_admin_btn = InlineKeyboardButton(text="➕ Добавить акцию", callback_data="add_admin_promotion")
show_promotions_admin_btn = InlineKeyboardButton(text="📝 Просмотреть акции", callback_data="show_admin_promotions")
show_promotions_btn = InlineKeyboardButton(text="📝 Просмотреть акции", callback_data="show_user_promotions")

chanel_type_promotion_btn = InlineKeyboardButton(text="📱 Канал", callback_data="channel")
chat_type_promotion_btn = InlineKeyboardButton(text="📜 Чат", callback_data="chat")
link_type_promotion_btn = InlineKeyboardButton(text="☄ Ссылка", callback_data="link")

approve_promotion_btn = InlineKeyboardButton(text="✔️ Добавить акцию", callback_data="approve_promotion")
decline_promotion_btn = InlineKeyboardButton(text="❌ Отклонить", callback_data="decline_promotion")

profile_btn = KeyboardButton(text="👤 Профиль")
farm_btn = KeyboardButton(text="⛏ Фарм")
statistic_btn = KeyboardButton(text="📊 Статистика")
withdrown_btn = KeyboardButton(text="💰 Вывод TON")
promotions_btn = KeyboardButton(text="🎁 Акции")

ru_btn = KeyboardButton(text="🇷🇺 RU")
en_btn = KeyboardButton(text="🇺🇸 EN")

greeting_btns: tuple[KeyboardButton, ...] = (profile_btn, farm_btn, statistic_btn, withdrown_btn, promotions_btn)
admin_btns: tuple[KeyboardButton, ...] = (profile_btn, farm_btn, statistic_btn, withdrown_btn, promotions_btn,admin_btn)
address_lang_btns: tuple[KeyboardButton, ...] = (bind_address_btn, back_btn)
language_btns: tuple[KeyboardButton, ...] = (ru_btn, en_btn)

promotion_type_btns: tuple[InlineKeyboardButton, ...] = (
    chanel_type_promotion_btn, chat_type_promotion_btn, link_type_promotion_btn, back_to_admin_menu_btn
)
admin_menu_btns: tuple[InlineKeyboardButton, ...] = (
    add_promotion_admin_btn, show_promotions_admin_btn, admin_requests_btn, back_to_main_menu_btn
)
confirm_promotion_btns: tuple[InlineKeyboardButton, ...] = (approve_promotion_btn, decline_promotion_btn,
                                                            back_to_choose_type_of_action_btn)


def one_btn_inline_kb(btn: InlineKeyboardButton,
                      add_button: InlineKeyboardButton = None):
    kb: list[InlineKeyboardButton] = [btn]
    if add_button is not None:
        kb.append(add_button)
    return InlineKeyboardMarkup(inline_keyboard=[kb])


def buttons_maker(buttons: Iterable, width: int = 2):
    ikb_builder = InlineKeyboardBuilder()
    ikb_builder.row(*buttons, width=width)
    return ikb_builder.as_markup()


def reply_kb_builder(buttons: Iterable, width: int = 3):
    kb_builder = ReplyKeyboardBuilder()
    kb_builder.row(*buttons[:3], width=width)
    kb_builder.row(*buttons[3:], width=2)
    return kb_builder.as_markup(resize_keyboard=True)
