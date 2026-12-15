"""Confirm a fresh private draft with a single-use Telegram callback token."""

import re
import secrets
from html import escape
from uuid import UUID

from aiogram.types import CallbackQuery

from telegram_gateway.bot import draft_rendering as render
from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.draft_steps import DraftStates, DraftStep
from telegram_gateway.listings.domain.draft_navigation import DraftAction as Action
from telegram_gateway.listings.domain.draft_navigation import DraftScreen as Screen
from telegram_gateway.logging import active_correlation_id

_TOKEN = re.compile(r"[0-9a-f]{16}")
_UNAVAILABLE = "Эта кнопка недоступна."
_STALE = "Эта кнопка устарела или недоступна."


def submission_confirmation_text(title: str) -> str:
    return (
        f"Отправить на модерацию <b>{escape(title)}</b>?\n\n"
        "Объявление будет недоступно публично до одобрения. "
        "Во время модерации его нельзя редактировать напрямую."
    )


async def start_submission(step: DraftStep, listing_id: UUID) -> None:
    view = await step.service.open_draft(
        step.actor, listing_id, correlation_id=active_correlation_id()
    )
    draft = view.draft
    if (
        view.screen is not Screen.DRAFT_DETAIL
        or draft is None
        or not draft.is_ready_for_submission
        or Action.SUBMIT_FOR_MODERATION not in view.options
    ):
        await render.show_draft_view(step.message, view)
        return
    token = secrets.token_hex(8)
    await step.state.set_data({"listing_id": listing_id.hex, "submit_token": token})
    await step.state.set_state(DraftStates.confirming_submission)
    await ui.reply(
        step.message,
        submission_confirmation_text(draft.title),
        ("Подтвердить отправку", f"drf:sub:ok:{token}"),
        ("Отменить", f"drf:sub:no:{token}"),
    )


async def finish_submission(query: CallbackQuery, step: DraftStep, value: str) -> None:
    action, _, token = value.partition(":")
    if action not in {"ok", "no"} or not _TOKEN.fullmatch(token):
        await query.answer(_UNAVAILABLE)
        return
    if step.raw_state != DraftStates.confirming_submission.state:
        await query.answer(_STALE)
        return
    current = step.data.get("submit_token")
    valid = isinstance(current, str) and _TOKEN.fullmatch(current) is not None
    if valid and current != token:
        await query.answer(_STALE)
        return
    await query.answer()
    listing_id = step.listing_id
    await step.state.clear()
    if not valid or listing_id is None:
        await ui.reply(
            step.message,
            "Сеанс подтверждения истёк. Откройте «Мои черновики» заново.",
            render.action_button(Action.BACK_TO_DRAFTS),
        )
        return
    operation = step.service.submit_draft if action == "ok" else step.service.open_draft
    view = await operation(
        step.actor, listing_id, correlation_id=active_correlation_id()
    )
    await render.show_draft_view(step.message, view, listing_id=listing_id)
