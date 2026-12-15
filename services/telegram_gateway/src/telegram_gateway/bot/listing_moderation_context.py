"""Closed moderation callbacks and validation of ephemeral FSM data."""

import re
import secrets
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from telegram_gateway.listings import moderation_contract as dto

type Operation = Literal["approve", "reject"]
type DecisionRequest = (
    dto.GatewayApproveSubmissionRequest | dto.GatewayRejectSubmissionRequest
)
Reason = dto.GatewayRejectionReasonCode
REASON_KEYS = {reason.value: reason for reason in Reason}


class ListingModerationStates(StatesGroup):
    inspected = State()
    waiting_approval_note = State()
    confirming_approval = State()
    selecting_reason_code = State()
    waiting_reason_text = State()
    waiting_rejection_note = State()
    confirming_rejection = State()


States = ListingModerationStates
NOTE_STATES = (States.waiting_approval_note, States.waiting_rejection_note)
TEXT_STATES = (*NOTE_STATES, States.waiting_reason_text)
_OPERATIONS: dict[str | None, Operation] = {
    States.waiting_approval_note.state: "approve",
    States.confirming_approval.state: "approve",
    States.selecting_reason_code.state: "reject",
    States.waiting_reason_text.state: "reject",
    States.waiting_rejection_note.state: "reject",
    States.confirming_rejection.state: "reject",
}
_CALLBACK_STATES = {
    "approve": (States.inspected.state,),
    "reject": (States.inspected.state,),
    "reason": (States.selecting_reason_code.state,),
    "skip": tuple(step.state for step in NOTE_STATES),
    "confirm:approve": (States.confirming_approval.state,),
    "confirm:reject": (States.confirming_rejection.state,),
    "cancel": tuple(_OPERATIONS),
}
_TOKEN = re.compile(r"[a-f0-9]{16}")
_SUBMISSION = re.compile(r"[a-f0-9]{32}")
_CALLBACK = re.compile(
    r"lmod:(approve|reject|reason|skip|confirm:approve|confirm:reject|cancel):"
    r"([a-f0-9]{16})(?::([A-Z_]+))?"
)


def _valid_token(value: object) -> bool:
    return isinstance(value, str) and _TOKEN.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class DecisionCallback:
    action: str
    token: str
    reason: Reason | None

    def accepts(self, raw_state: str | None) -> bool:
        return raw_state in _CALLBACK_STATES[self.action]

    def is_stale_for(self, token: object) -> bool:
        return _valid_token(token) and token != self.token


def parse_callback(value: str) -> DecisionCallback | None:
    match = _CALLBACK.fullmatch(value) if len(value) <= 64 else None
    if match is None:
        return None
    action, token, key = match.groups()
    if action == "reason":
        if key not in REASON_KEYS:
            return None
        return DecisionCallback(action, token, REASON_KEYS[key])
    return DecisionCallback(action, token, None) if key is None else None


def _submission_id(data: dict[str, object]) -> UUID:
    value = data.get("submission_id")
    if not isinstance(value, str) or _SUBMISSION.fullmatch(value) is None:
        raise ValueError("Invalid moderation submission ID")
    return UUID(hex=value)


def read_inspection(data: dict[str, object]) -> tuple[UUID, int]:
    version = data.get("content_version")
    if not _valid_token(data.get("inspection_token")):
        raise ValueError("Invalid inspection token")
    if type(version) is not int or version <= 0:
        raise ValueError("Invalid inspection version")
    return _submission_id(data), version


async def start_decision(
    state: FSMContext, operation: Operation, submission_id: UUID
) -> str:
    token = secrets.token_hex(8)
    step = (
        States.waiting_approval_note
        if operation == "approve"
        else States.selecting_reason_code
    )
    await state.set_data(
        {"token": token, "operation": operation, "submission_id": submission_id.hex}
    )
    await state.set_state(step)
    return token


@dataclass(frozen=True, slots=True)
class DecisionContext:
    token: str
    operation: Operation
    submission_id: UUID
    reason_code: Reason | None = None
    request: DecisionRequest | None = None


def read_decision(raw_state: str | None, data: dict[str, object]) -> DecisionContext:
    token, operation = data.get("token"), _OPERATIONS[raw_state]
    if not isinstance(token, str) or not _valid_token(token):
        raise ValueError("Invalid decision token")
    if data.get("operation") != operation:
        raise ValueError("Invalid moderation operation")
    submission = _submission_id(data)
    if raw_state in (
        States.waiting_approval_note.state,
        States.selecting_reason_code.state,
    ):
        return DecisionContext(token, operation, submission)
    if raw_state == States.confirming_approval.state:
        request = dto.GatewayApproveSubmissionRequest(submission, _note(data))
        return DecisionContext(token, operation, submission, request=request)
    key = data.get("reason_code")
    if not isinstance(key, str) or key not in REASON_KEYS:
        raise ValueError("Invalid rejection reason code")
    reason = REASON_KEYS[key]
    if raw_state == States.waiting_reason_text.state:
        return DecisionContext(token, operation, submission, reason)
    text = data.get("reason_text")
    if not isinstance(text, str):
        raise ValueError("Invalid rejection reason text")
    note = _note(data) if raw_state == States.confirming_rejection.state else None
    rejection = dto.GatewayRejectSubmissionRequest(submission, reason, text, note)
    return DecisionContext(token, operation, submission, reason, rejection)


def _note(data: dict[str, object]) -> str | None:
    if "internal_note" not in data:
        raise ValueError("Missing internal note field")
    value = data["internal_note"]
    if value is not None and not isinstance(value, str):
        raise ValueError("Invalid internal note")
    return value
