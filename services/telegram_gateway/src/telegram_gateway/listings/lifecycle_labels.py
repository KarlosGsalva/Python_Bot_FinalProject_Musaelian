"""Russian copy for listing lifecycle navigation and Marketplace outcomes."""

from enum import Enum

from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.listings import draft_labels
from telegram_gateway.listings import moderation_responses as moderation
from telegram_gateway.listings.lifecycle_contract import GatewayEditableListing
from telegram_gateway.listings.lifecycle_contract import LifecycleOperation as Operation

Status = moderation.GatewayListingStatus
State = moderation.GatewayModerationListingState


class LifecycleAction(Enum):
    EDIT = "Редактировать"
    WITHDRAW = "Отозвать заявку"
    OWNER_UNPUBLISH = "Снять с показа"
    ADMIN_UNPUBLISH = "Снять с показа как администратор"
    REPUBLISH = "Вернуть к показу"
    RESTRICT = "Ограничить показ"
    UNRESTRICT = "Снять ограничение"
    CONFIRM_ACTION = "Подтвердить"
    CANCEL = "Отмена"
    BACK_TO_LISTING = "К объявлению"
    BACK_TO_LISTINGS = "К списку объявлений"
    BACK_TO_MAIN_MENU = "В главное меню"


CONFIRMATION_PROMPTS = {
    Operation.WITHDRAW: (
        "Подтверждение отзовёт текущую активную заявку на модерацию объявления. "
        "Объявление вернётся в личный черновик, недоступный для публичного показа. "
        "Вы сможете продолжить редактирование."
    ),
    Operation.OWNER_UNPUBLISH: "Снять объявление с публичного показа?",
    Operation.ADMIN_UNPUBLISH: "Снять объявление с публичного показа как администратор?",
    Operation.REPUBLISH: "Вернуть объявление к публичному показу?",
    Operation.RESTRICT: "Ограничить публичный показ объявления?",
    Operation.UNRESTRICT: "Снять административное ограничение с объявления?",
}

CORRECTION_HINTS = {
    **draft_labels.CORRECTION_HINTS,
    "listing_id": "Откройте список объявлений и выберите нужное объявление.",
    "reason": "Укажите причину одной строкой. Допустимо от 1 до 500 символов.",
}

PRIVATE_DRAFT = "Личный черновик недоступен для публичного просмотра."
OWNER_PENDING = "На модерации, недоступно публично. Для правок отзовите заявку."
OWNER_REJECTED = "Объявление отклонено и недоступно публично."
OWNER_REPUBLICATION_BLOCKED = "Ограничение препятствует повторному показу."
ADMIN_OWN_LISTING = "Своё объявление можно снять с показа как владелец."

EDIT_INVALIDATED = f"{PRIVATE_DRAFT} Одобрение утрачено. Нужна повторная модерация."
EDIT_MATERIAL = f"Изменения сохранены. {PRIVATE_DRAFT}"
EDIT_PRESERVED = "Прежний статус и состояние одобрения сохранены."
WITHDRAWN = (
    "Активная заявка отозвана. Объявление снова в личном черновике. "
    "Черновик недоступен публично. Можно редактировать."
)
AVAILABILITY_MESSAGES = {
    Operation.OWNER_UNPUBLISH: ("Показ отключён.", "Показ уже отключён."),
    Operation.ADMIN_UNPUBLISH: ("Показ отключён.", "Показ уже отключён."),
    Operation.REPUBLISH: ("Показ включён.", "Показ уже включён."),
    Operation.RESTRICT: ("Ограничение установлено.", "Ограничение уже действует."),
    Operation.UNRESTRICT: ("Ограничение снято.", "Ограничение уже отсутствовало."),
}

_UNCERTAIN = (
    "Не удалось подтвердить результат действия. Состояние объявления могло измениться. "
    "Не повторяйте действие. Обновите список объявлений или проверьте состояние позже."
)
_ACCESS = "Не удалось проверить доступ. Вернитесь в главное меню."
_ENTRY = "Откройте главное меню, чтобы проверить доступ к объявлениям."
ERROR_MESSAGES = {
    ErrorCode.VALIDATION_ERROR: "Проверьте данные в карточке объявления.",
    ErrorCode.UNAUTHORIZED_SERVICE: _ACCESS,
    ErrorCode.ACTOR_MISMATCH: _ACCESS,
    ErrorCode.LEGAL_RECORDS_REQUIRED: "Ознакомьтесь с актуальными документами в главном меню.",
    ErrorCode.FORBIDDEN: "У вас нет доступа к этому действию.",
    ErrorCode.UNREGISTERED: _ENTRY,
    ErrorCode.NOT_FOUND: "Объявление недоступно. Откройте список объявлений заново.",
    ErrorCode.DUPLICATE_REGISTRATION: _ENTRY,
    ErrorCode.CONFLICT: "Объявление изменилось. Откройте его заново и проверьте состояние.",
    ErrorCode.RATE_LIMITED: "Слишком много действий. Проверьте состояние объявления позже.",
    ErrorCode.UNAVAILABLE: _UNCERTAIN,
    ErrorCode.INVALID_RESPONSE: _UNCERTAIN,
}

_STATUS_LABELS = {
    Status.DRAFT: "Черновик",
    Status.PENDING_MODERATION: "На модерации",
    Status.APPROVED: "Одобрено",
    Status.REJECTED: "Отклонено",
}


def draft_readiness(listing: GatewayEditableListing) -> str:
    if listing.is_ready_for_submission:
        return "Черновик готов к отправке на модерацию."
    field_labels = draft_labels.SUBMISSION_FIELD_LABELS
    fields = ", ".join(map(field_labels.__getitem__, listing.missing_submission_fields))
    return f"Для отправки заполните поля «{fields}»."


def listing_summary(listing: State) -> str:
    status = _STATUS_LABELS[listing.status]
    activity = "Объявление активно." if listing.is_active else "Объявление неактивно."
    restriction = "действует" if listing.is_restricted else "отсутствует"
    if listing.is_public_eligible:
        visibility = "Объявление доступно для публичного показа."
    elif listing.is_restricted:
        visibility = "Объявление недоступно публично из-за ограничения."
    else:
        step = "активация" if listing.status is Status.APPROVED else "одобрение"
        visibility = f"Объявление недоступно публично. Требуется {step}."
    return f"{status}. {activity} Ограничение {restriction}. {visibility}"
