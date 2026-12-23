"""Safe Russian Telegram message rendering for listing moderation notices."""

import html
import json
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

from notification.delivery.application.worker_ports import ModerationContext
from notification.delivery.domain.values import NotificationCategory as Category
from notification.delivery.domain.values import TelegramDestinationId

MAX_TELEGRAM_TEXT_LENGTH = 4096
REJECTION_REASON_LABELS = MappingProxyType(
    {
        "INCOMPLETE_OR_UNCLEAR": "Неполное или неясное описание",
        "PROHIBITED_ITEM": "Запрещённый предмет",
        "MISLEADING_OR_DUPLICATE": "Вводит в заблуждение или дублирует объявление",
        "INVALID_PRICE_OR_LOCATION": "Некорректная цена или местоположение",
        "POLICY_VIOLATION": "Нарушение правил",
        "OTHER": "Другая причина",
    }
)
_FALLBACK_REJECTION_LABEL = "Причина уточнена модератором"


@dataclass(frozen=True, slots=True)
class RenderedTelegramMessage:
    """Rendered Telegram text with escaping and preview restrictions enforced."""

    text: str = field(repr=False)
    parse_mode: Literal["HTML"] = "HTML"
    disable_link_preview: bool = True

    def __post_init__(self) -> None:
        if type(self.text) is not str or not self.text.strip():
            raise ValueError("rendered_message_empty")
        if len(self.text) > MAX_TELEGRAM_TEXT_LENGTH:
            raise ValueError("rendered_message_too_long")


def _render_approved(title: str, *, is_public_eligible: bool) -> str:
    if is_public_eligible:
        return (
            "<b>Объявление одобрено модерацией</b>\n\n"
            f"Объявление «{title}» прошло проверку и доступно другим пользователям."
        )
    return (
        "<b>Объявление одобрено модерацией</b>\n\n"
        f"Объявление «{title}» прошло проверку, но сейчас оно скрыто или ограничено "
        "и не отображается в публичном поиске."
    )


def render_moderation_notice(context: ModerationContext) -> RenderedTelegramMessage:
    """Render a plain informational Russian moderation notice without inline actions."""
    if type(context) is not ModerationContext:
        raise TypeError("Expected ModerationContext")
    title = html.escape(context.listing_title.strip(), quote=False)
    if context.category is Category.LISTING_MODERATION_APPROVED:
        assert context.is_public_eligible is not None
        return RenderedTelegramMessage(
            text=_render_approved(title, is_public_eligible=context.is_public_eligible)
        )
    assert context.rejection_reason_code is not None
    assert context.rejection_reason_text is not None
    label = REJECTION_REASON_LABELS.get(
        context.rejection_reason_code, _FALLBACK_REJECTION_LABEL
    )
    reason = html.escape(context.rejection_reason_text.strip(), quote=False)
    text = (
        "<b>Объявление отклонено модерацией</b>\n\n"
        f"Объявление: «{title}»\n"
        f"Причина: {label}\n"
        f"Комментарий модератора: {reason}"
    )
    return RenderedTelegramMessage(text=text)


def encode_send_message_payload(
    destination_id: TelegramDestinationId, rendered: RenderedTelegramMessage
) -> bytes:
    """Serialize a rendered moderation notice to a Telegram sendMessage JSON body."""
    if type(destination_id) is not TelegramDestinationId:
        raise TypeError("Expected TelegramDestinationId")
    if type(rendered) is not RenderedTelegramMessage:
        raise TypeError("Expected RenderedTelegramMessage")
    return json.dumps(
        {
            "chat_id": destination_id.value,
            "text": rendered.text,
            "parse_mode": rendered.parse_mode,
            "link_preview_options": {"is_disabled": rendered.disable_link_preview},
        }
    ).encode("utf-8")
