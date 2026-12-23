"""Tests for Russian moderation notification rendering and HTML escaping."""

from typing import Any, cast

import pytest

from notification.delivery.application.worker_ports import ModerationContext
from notification.delivery.domain.values import NotificationCategory as Category
from notification.delivery.infrastructure.telegram_rendering import (
    MAX_TELEGRAM_TEXT_LENGTH,
    REJECTION_REASON_LABELS,
    RenderedTelegramMessage,
    render_moderation_notice,
)


def test_render_approved_publicly_eligible_notice() -> None:
    ctx = ModerationContext(
        category=Category.LISTING_MODERATION_APPROVED,
        listing_title="Перфоратор Bosch GBH 2-26",
        is_public_eligible=True,
    )
    rendered = render_moderation_notice(ctx)
    assert isinstance(rendered, RenderedTelegramMessage)
    assert rendered.parse_mode == "HTML"
    assert rendered.disable_link_preview is True
    assert "<b>Объявление одобрено модерацией</b>" in rendered.text
    assert "Перфоратор Bosch GBH 2-26" in rendered.text
    assert "доступно другим пользователям" in rendered.text
    assert "Перфоратор" not in repr(rendered)


def test_render_approved_not_publicly_eligible_does_not_imply_visibility() -> None:
    ctx = ModerationContext(
        category=Category.LISTING_MODERATION_APPROVED,
        listing_title="Дрель ударная",
        is_public_eligible=False,
    )
    rendered = render_moderation_notice(ctx)
    assert "<b>Объявление одобрено модерацией</b>" in rendered.text
    assert "Дрель ударная" in rendered.text
    assert "доступно другим пользователям" not in rendered.text
    assert "не отображается в публичном поиске" in rendered.text


@pytest.mark.parametrize(
    ("code", "expected_label"),
    [
        ("INCOMPLETE_OR_UNCLEAR", "Неполное или неясное описание"),
        ("PROHIBITED_ITEM", "Запрещённый предмет"),
        ("MISLEADING_OR_DUPLICATE", "Вводит в заблуждение или дублирует объявление"),
        ("INVALID_PRICE_OR_LOCATION", "Некорректная цена или местоположение"),
        ("POLICY_VIOLATION", "Нарушение правил"),
        ("OTHER", "Другая причина"),
    ],
)
def test_render_rejected_maps_all_canonical_reason_codes(
    code: str, expected_label: str
) -> None:
    assert REJECTION_REASON_LABELS[code] == expected_label
    ctx = ModerationContext(
        category=Category.LISTING_MODERATION_REJECTED,
        listing_title="Палатка 4-местная",
        rejection_reason_code=code,
        rejection_reason_text="Добавьте реальные фотографии товара.",
    )
    rendered = render_moderation_notice(ctx)
    assert "<b>Объявление отклонено модерацией</b>" in rendered.text
    assert "Палатка 4-местная" in rendered.text
    assert f"Причина: {expected_label}" in rendered.text
    assert "Добавьте реальные фотографии товара." in rendered.text
    assert code not in rendered.text
    assert "Палатка" not in repr(rendered)
    assert "фотографии" not in repr(rendered)


def test_render_rejected_unknown_future_code_uses_safe_russian_fallback() -> None:
    ctx = ModerationContext(
        category=Category.LISTING_MODERATION_REJECTED,
        listing_title="Велосипед",
        rejection_reason_code="FUTURE_MODERATION_CODE",
        rejection_reason_text="Уточните условия аренды.",
    )
    rendered = render_moderation_notice(ctx)
    assert "FUTURE_MODERATION_CODE" not in rendered.text
    assert "Причина уточнена модератором" in rendered.text
    assert "Уточните условия аренды." in rendered.text


def test_render_escapes_injected_html_markup_and_links() -> None:
    malicious_title = '<script>alert(1)</script> & <a href="https://evil.example">x</a>'
    malicious_reason = "<b>Подделка</b> <tg-spoiler>secret</tg-spoiler> & *md* [link](https://evil.example)"
    ctx = ModerationContext(
        category=Category.LISTING_MODERATION_REJECTED,
        listing_title=malicious_title,
        rejection_reason_code="POLICY_VIOLATION",
        rejection_reason_text=malicious_reason,
    )
    rendered = render_moderation_notice(ctx)
    assert rendered.disable_link_preview is True
    assert "<script>" not in rendered.text
    assert "<a " not in rendered.text
    assert "<tg-spoiler>" not in rendered.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered.text
    assert '&lt;a href="https://evil.example"&gt;x&lt;/a&gt;' in rendered.text
    assert "&lt;b&gt;Подделка&lt;/b&gt;" in rendered.text
    assert "&amp;" in rendered.text


def test_render_supports_worst_case_marketplace_lengths_and_rejects_oversized() -> None:
    ctx_ok = ModerationContext(
        category=Category.LISTING_MODERATION_REJECTED,
        listing_title="&" * 120,
        rejection_reason_code="OTHER",
        rejection_reason_text="&" * 500,
    )
    rendered = render_moderation_notice(ctx_ok)
    assert len(rendered.text) <= MAX_TELEGRAM_TEXT_LENGTH

    ctx_huge = ModerationContext(
        category=Category.LISTING_MODERATION_REJECTED,
        listing_title="A" * 2000,
        rejection_reason_code="OTHER",
        rejection_reason_text="&" * 1000,
    )
    with pytest.raises(ValueError) as exc_info:
        render_moderation_notice(ctx_huge)
    assert exc_info.value.args == ("rendered_message_too_long",)
    assert "AAAA" not in str(exc_info.value)


def test_render_rejects_invalid_context_type() -> None:
    with pytest.raises(TypeError):
        render_moderation_notice(cast(Any, "not-a-context"))
