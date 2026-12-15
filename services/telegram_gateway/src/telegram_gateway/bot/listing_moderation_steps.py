"""Native listing moderation decision steps."""

from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from telegram_gateway.bot import listing_moderation_context as session
from telegram_gateway.bot import listing_moderation_rendering as moderation_ui
from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.listing_moderation_context import (
    ListingModerationStates as ListingModerationStates,
)
from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.listings import moderation_contract as dto
from telegram_gateway.listings.application.moderation import (
    ListingModerationInteractionService,
)
from telegram_gateway.listings.domain import moderation_navigation as nav
from telegram_gateway.logging import active_correlation_id

States = ListingModerationStates
_STALE = "Эта кнопка устарела или недоступна."


async def _expired(message: Message, state: FSMContext) -> None:
    await state.clear()
    await ui.reply(message, "Сеанс модерации истёк. Откройте заявку заново.")


class ListingModerationSteps:
    def __init__(self, service: ListingModerationInteractionService) -> None:
        self.service = service

    async def callback(
        self,
        query: CallbackQuery,
        message: Message,
        state: FSMContext,
        actor: Actor,
        callback: session.DecisionCallback,
    ) -> None:
        raw_state = await state.get_state()
        if not callback.accepts(raw_state):
            await query.answer(_STALE)
            return
        data = await state.get_data()
        key = "inspection_token" if raw_state == States.inspected.state else "token"
        if callback.is_stale_for(data.get(key)):
            await query.answer(_STALE)
            return
        await query.answer()
        if callback.action in ("approve", "reject"):
            await self._begin(message, state, actor, callback.action, data)
            return
        try:
            context = session.read_decision(raw_state, data)
        except ValueError:
            await _expired(message, state)
            return
        await self._decision_step(message, state, actor, callback, context)

    async def _begin(
        self,
        message: Message,
        state: FSMContext,
        actor: Actor,
        operation: session.Operation,
        data: dict[str, object],
    ) -> None:
        try:
            submission_id, version = session.read_inspection(data)
        except ValueError:
            await _expired(message, state)
            return
        view = await self.service.open_submission(
            actor, submission_id, correlation_id=active_correlation_id()
        )
        if view.screen is nav.Screen.SUBMISSION_DETAIL:
            entry = view.entry
            if entry and (
                entry.submission.submission_id,
                entry.submission.content_version,
            ) == (submission_id, version):
                token = await session.start_decision(state, operation, submission_id)
                await self._prompt_decision(message, operation, token)
                return
            view = nav.error_view(ErrorCode.CONFLICT)
        await state.clear()
        await moderation_ui.show_notice(message, view)

    async def _prompt_decision(
        self, message: Message, operation: session.Operation, token: str
    ) -> None:
        if operation == "approve":
            await moderation_ui.ask_note(message, token)
            return
        await ui.reply(
            message,
            "Выберите причину отклонения.",
            *(
                (nav.REJECTION_REASON_LABELS[reason], f"lmod:reason:{token}:{key}")
                for key, reason in session.REASON_KEYS.items()
            ),
            moderation_ui.cancel_button(token),
        )

    async def _decision_step(
        self,
        message: Message,
        state: FSMContext,
        actor: Actor,
        callback: session.DecisionCallback,
        context: session.DecisionContext,
    ) -> None:
        if callback.reason is not None:
            await state.update_data(reason_code=callback.reason.value)
            await state.set_state(States.waiting_reason_text)
            prompt = "Введите причину отклонения для владельца."
            await ui.reply(message, prompt, moderation_ui.cancel_button(context.token))
        elif callback.action == "skip":
            await self._note(message, state, context, None)
        elif callback.action == "cancel":
            await state.clear()
            trace = active_correlation_id()
            view = await self.service.open_queue(actor, correlation_id=trace)
            await moderation_ui.show_read_view(message, view)
        else:
            assert context.request is not None
            await self._commit(message, state, actor, context.request)

    async def text(self, message: Message, state: FSMContext, raw_state: str) -> None:
        if raw_state not in session.TEXT_STATES or message.text is None:
            return
        try:
            context = session.read_decision(raw_state, await state.get_data())
        except ValueError:
            await _expired(message, state)
            return
        if raw_state == States.waiting_reason_text.state:
            assert context.reason_code is not None
            view = self.service.prepare_rejection(
                submission_id=context.submission_id,
                reason_code=context.reason_code,
                reason_text=message.text,
            )
            if view.pending_rejection is None:
                await moderation_ui.show_step(message, view, context.token)
                return
            await state.update_data(reason_text=view.pending_rejection.reason_text)
            await state.set_state(States.waiting_rejection_note)
            await moderation_ui.ask_note(message, context.token)
        else:
            await self._note(message, state, context, message.text)

    async def _note(
        self,
        message: Message,
        state: FSMContext,
        context: session.DecisionContext,
        note: str | None,
    ) -> None:
        if context.operation == "approve":
            view = self.service.prepare_approval(
                submission_id=context.submission_id, internal_note=note
            )
            request, next_step = view.pending_approval, States.confirming_approval
        else:
            rejection = context.request
            assert isinstance(rejection, dto.GatewayRejectSubmissionRequest)
            view = self.service.prepare_rejection(
                submission_id=context.submission_id,
                reason_code=rejection.reason_code,
                reason_text=rejection.reason_text,
                internal_note=note,
            )
            request, next_step = view.pending_rejection, States.confirming_rejection
        if request is not None:
            await state.update_data(internal_note=request.internal_note)
            await state.set_state(next_step)
        await moderation_ui.show_step(message, view, context.token)

    async def _commit(
        self,
        message: Message,
        state: FSMContext,
        actor: Actor,
        request: session.DecisionRequest,
    ) -> None:
        await state.clear()
        trace = active_correlation_id()
        if isinstance(request, dto.GatewayApproveSubmissionRequest):
            view = await self.service.approve_submission(
                actor, request, correlation_id=trace
            )
        else:
            view = await self.service.reject_submission(
                actor, request, correlation_id=trace
            )
        await moderation_ui.show_notice(message, view)
