from collections.abc import Awaitable, Callable
from dataclasses import replace
from functools import partial
from uuid import UUID

from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.listings import moderation_contract as dto
from telegram_gateway.listings.domain import moderation_navigation as nav

ApproveRequest = dto.GatewayApproveSubmissionRequest
RejectRequest = dto.GatewayRejectSubmissionRequest
Outcome = dto.GatewayModerationOutcome
View = nav.ModerationView


class ListingModerationInteractionService:
    def __init__(self, port: dto.ListingModerationGatewayPort) -> None:
        self._port = port

    async def open_queue(
        self, actor: Actor, *, correlation_id: str | None = None
    ) -> View:
        return await self._open(actor, correlation_id)

    async def open_submission(
        self,
        actor: Actor,
        submission_id: UUID | str,
        *,
        correlation_id: str | None = None,
    ) -> View:
        if not isinstance(actor, Actor):
            return nav.error_view(ErrorCode.ACTOR_MISMATCH)
        try:
            selected = dto.parse_submission_id(submission_id)
        except dto.ModerationInputError:
            return nav.error_view(ErrorCode.VALIDATION_ERROR)
        return await self._open(actor, correlation_id, selected)

    async def _open(
        self, actor: Actor, correlation_id: str | None, selected: UUID | None = None
    ) -> View:
        if not isinstance(actor, Actor):
            return nav.error_view(ErrorCode.ACTOR_MISMATCH)
        try:
            entries = await self._port.list_queue(actor, correlation_id=correlation_id)
        except GatewayContractError as error:
            return nav.error_view(error.code)
        if type(entries) is not tuple or not all(
            map(dto.is_pending_queue_entry, entries)
        ):
            return nav.error_view(ErrorCode.INVALID_RESPONSE)
        if selected is None:
            return nav.queue_view(entries)
        for entry in entries:
            if entry.submission.submission_id == selected:
                return nav.submission_view(entry)
        return nav.error_view(ErrorCode.NOT_FOUND)

    def prepare_approval(
        self, *, submission_id: UUID | str, internal_note: str | None = None
    ) -> View:
        selected = None
        try:
            selected = dto.parse_submission_id(submission_id)
            return nav.confirmation_view(ApproveRequest(selected, internal_note))
        except dto.ModerationInputError as error:
            return nav.correction_view(error.field, selected)

    def prepare_rejection(
        self,
        *,
        submission_id: UUID | str,
        reason_code: dto.GatewayRejectionReasonCode,
        reason_text: str,
        internal_note: str | None = None,
    ) -> View:
        selected = None
        try:
            selected = dto.parse_submission_id(submission_id)
            request = RejectRequest(selected, reason_code, reason_text, internal_note)
            return nav.confirmation_view(request)
        except dto.ModerationInputError as error:
            return nav.correction_view(error.field, selected)

    async def approve_submission(
        self,
        actor: Actor,
        request: ApproveRequest,
        *,
        correlation_id: str | None = None,
    ) -> View:
        approve = partial(self._port.approve_submission, correlation_id=correlation_id)
        return await self._decide(actor, request, ApproveRequest, approve)

    async def reject_submission(
        self,
        actor: Actor,
        request: RejectRequest,
        *,
        correlation_id: str | None = None,
    ) -> View:
        reject = partial(self._port.reject_submission, correlation_id=correlation_id)
        return await self._decide(actor, request, RejectRequest, reject)

    async def _decide[T: (ApproveRequest, RejectRequest)](
        self,
        actor: Actor,
        request: T,
        expected: type[T],
        call: Callable[[Actor, T], Awaitable[dto.GatewayModerationDecisionResult]],
    ) -> View:
        if not isinstance(actor, Actor):
            return nav.error_view(ErrorCode.ACTOR_MISMATCH, mutation=True)
        try:
            valid = type(request) is expected and replace(request) == request
        except ValueError, AttributeError:
            valid = False
        if not valid:
            return nav.error_view(ErrorCode.VALIDATION_ERROR, mutation=True)
        try:
            result = await call(actor, request)
        except GatewayContractError as error:
            return nav.error_view(error.code, mutation=True)
        outcome = Outcome.APPROVED if expected is ApproveRequest else Outcome.REJECTED
        if not dto.is_valid_decision_result(
            result,
            expected_submission_id=request.submission_id,
            expected_outcome=outcome,
        ):
            return nav.error_view(ErrorCode.INVALID_RESPONSE, mutation=True)
        return nav.decision_view(result)
