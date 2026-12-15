"""Russian action labels and isolated imports for listing moderation."""

import subprocess
import sys
from pathlib import Path

from telegram_gateway.listings.domain import moderation_navigation as nav
from telegram_gateway.listings.moderation_contract import GatewayRejectionReasonCode


def test_actions_and_rejection_reasons_have_russian_labels() -> None:
    assert {action.name: action.value for action in nav.ModerationAction} == {
        "REFRESH_QUEUE": "Обновить очередь",
        "APPROVE": "Одобрить",
        "REJECT": "Отклонить",
        "CONFIRM_DECISION": "Подтвердить решение",
        "CANCEL": "Отменить",
        "BACK_TO_QUEUE": "К очереди модерации",
        "BACK_TO_MAIN_MENU": "В главное меню",
        "RETRY": "Повторить",
    }
    assert set(nav.REJECTION_REASON_LABELS) == set(GatewayRejectionReasonCode)
    assert len(set(nav.REJECTION_REASON_LABELS.values())) == 6
    assert all(not label.isascii() for label in nav.REJECTION_REASON_LABELS.values())


def test_all_moderation_modules_import_with_only_stdlib_and_gateway() -> None:
    source = Path(__file__).resolve().parents[2] / "src"
    names = (
        "telegram_gateway.listings.moderation_contract",
        "telegram_gateway.listings.moderation_responses",
        "telegram_gateway.listings.domain.moderation_navigation",
        "telegram_gateway.listings.application.moderation",
    )
    subprocess.run(
        [sys.executable, "-E", "-B", "-S", "-c", f"import {', '.join(names)}"],
        cwd=source,
        check=True,
    )
