from dataclasses import dataclass
from enum import Enum, auto
from uuid import UUID

from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.identity.domain.navigation import build_error_view
from telegram_gateway.listings import draft_labels as labels
from telegram_gateway.listings import moderation_contract as dto

ModerationInputField = dto.ModerationInputField


class ModerationScreen(Enum):
    QUEUE = auto()
    SUBMISSION_DETAIL = auto()
    CONFIRM_APPROVAL = auto()
    CONFIRM_REJECTION = auto()
    DECISION_RESULT = auto()
    INPUT_CORRECTION = auto()
    ERROR = auto()


class ModerationAction(Enum):
    REFRESH_QUEUE = "Обновить очередь"
    APPROVE = "Одобрить"
    REJECT = "Отклонить"
    CONFIRM_DECISION = "Подтвердить решение"
    CANCEL = "Отменить"
    BACK_TO_QUEUE = "К очереди модерации"
    BACK_TO_MAIN_MENU = "В главное меню"
    RETRY = "Повторить"


Screen = ModerationScreen
Action = ModerationAction
Reason = dto.GatewayRejectionReasonCode
REJECTION_REASON_LABELS = {
    Reason.INCOMPLETE_OR_UNCLEAR: "Неполное или неясное описание",
    Reason.PROHIBITED_ITEM: "Запрещённый предмет",
    Reason.MISLEADING_OR_DUPLICATE: "Вводит в заблуждение или дублирует объявление",
    Reason.INVALID_PRICE_OR_LOCATION: "Некорректная цена или местоположение",
    Reason.POLICY_VIOLATION: "Нарушение правил",
    Reason.OTHER: "Другая причина",
}
_RETURN = (Action.BACK_TO_QUEUE, Action.BACK_TO_MAIN_MENU)
_REFRESH = (Action.REFRESH_QUEUE, Action.BACK_TO_MAIN_MENU)
_RETRY = (Action.RETRY, Action.BACK_TO_MAIN_MENU)
_HINTS = {
    "submission_id": "Выберите заявку в очереди модерации.",
    "reason_code": "Выберите причину отклонения из списка.",
    "reason_text": "Укажите причину для владельца в одну строку (от 3 до 500 символов).",
    "internal_note": "Исправьте внутреннюю заметку (от 1 до 1000 символов) или удалите её.",
}
_ERRORS = {
    ErrorCode.ACTOR_MISMATCH: "Не удалось подтвердить вашу личность.",
    ErrorCode.DUPLICATE_REGISTRATION: "Не удалось обработать запрос на модерацию.",
    ErrorCode.INVALID_RESPONSE: "Не удалось проверить данные модерации.",
    ErrorCode.LEGAL_RECORDS_REQUIRED: "Ознакомьтесь с актуальными документами в главном меню.",
    ErrorCode.UNAUTHORIZED_SERVICE: "Модерация временно недоступна.",
    ErrorCode.UNREGISTERED: "Для модерации требуется доступ к учётной записи.",
    ErrorCode.VALIDATION_ERROR: "Проверьте данные для модерации.",
}


@dataclass(frozen=True, slots=True)
class ModerationView:
    screen: ModerationScreen
    message: str
    options: tuple[ModerationAction, ...]
    entries: tuple[dto.GatewayModerationQueueEntry, ...] = ()
    entry: dto.GatewayModerationQueueEntry | None = None
    pending_approval: dto.GatewayApproveSubmissionRequest | None = None
    pending_rejection: dto.GatewayRejectSubmissionRequest | None = None
    decision_result: dto.GatewayModerationDecisionResult | None = None
    invalid_field: ModerationInputField | None = None
    error_code: ErrorCode | None = None
    selected_submission_id: UUID | None = None


View = ModerationView


def queue_view(entries: tuple[dto.GatewayModerationQueueEntry, ...]) -> View:
    message = "Очередь модерации объявлений." if entries else "Очередь модерации пуста."
    return View(Screen.QUEUE, message, _REFRESH, entries=entries)


def submission_view(entry: dto.GatewayModerationQueueEntry) -> View:
    content = entry.submission.content
    price = content.price
    message = (
        "Заявка на модерации и недоступна публично.\n"
        f"{content.title} · {labels.CATEGORY_LABELS[content.category]}\n"
        f"{price.amount} {labels.CURRENCY_LABELS[price.currency]} / "
        f"{labels.PERIOD_UNIT_LABELS[price.period_unit].lower()}\n"
        f"Связь — {labels.CONTACT_MODE_LABELS[content.contact_preferences.mode].lower()}."
    )
    if entry.listing_is_restricted:
        message += "\nДействующее ограничение скрывает объявление даже после одобрения."
    return View(
        Screen.SUBMISSION_DETAIL,
        message,
        (Action.APPROVE, Action.REJECT, *_RETURN),
        entry=entry,
        selected_submission_id=entry.submission.submission_id,
    )


def confirmation_view(
    request: dto.GatewayApproveSubmissionRequest | dto.GatewayRejectSubmissionRequest,
) -> View:
    options = (Action.CONFIRM_DECISION, Action.CANCEL)
    if isinstance(request, dto.GatewayRejectSubmissionRequest):
        label = REJECTION_REASON_LABELS[request.reason_code]
        text = f"Подтвердите отклонение объявления.\n{label}\n{request.reason_text}"
        return View(Screen.CONFIRM_REJECTION, text, options, pending_rejection=request)
    text = "Подтвердите одобрение объявления."
    return View(Screen.CONFIRM_APPROVAL, text, options, pending_approval=request)


def decision_view(result: dto.GatewayModerationDecisionResult) -> View:
    listing = result.listing
    if result.decision.outcome is dto.GatewayModerationOutcome.REJECTED:
        message = "Объявление отклонено. Причина отклонения записана."
    elif listing.is_public_eligible:
        message = "Одобрение записано. Объявление доступно для публичного показа."
    elif listing.is_restricted:
        message = "Одобрение записано. Показ закрыт из-за действующего ограничения."
    else:
        message = "Одобрение записано. Показ закрыт до выполнения условий публикации."
    return View(Screen.DECISION_RESULT, message, _RETURN, decision_result=result)


def correction_view(
    field: ModerationInputField, submission_id: UUID | None = None
) -> View:
    return View(
        Screen.INPUT_CORRECTION,
        _HINTS[field],
        (Action.CANCEL,),
        invalid_field=field,
        selected_submission_id=submission_id,
    )


def error_view(code: ErrorCode, *, mutation: bool = False) -> View:
    if code in {ErrorCode.CONFLICT, ErrorCode.NOT_FOUND}:
        message = "Заявка недоступна или уже изменилась. Обновите очередь."
        options = _REFRESH
    elif mutation and code in {ErrorCode.UNAVAILABLE, ErrorCode.INVALID_RESPONSE}:
        message = "Не удалось подтвердить исход решения. Обновите очередь модерации."
        options = _REFRESH
    else:
        message = _ERRORS.get(code) or build_error_view(code).message
        options = _RETURN if mutation else _RETRY
    return View(Screen.ERROR, message, options, error_code=code)
