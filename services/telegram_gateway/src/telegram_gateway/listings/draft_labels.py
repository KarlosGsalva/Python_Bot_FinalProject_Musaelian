"""Russian labels and messages for listing drafts."""

from enum import Enum

from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.listings import draft_contract as dto

Category = dto.GatewayListingCategory
State = dto.GatewaySubmissionState

CATEGORY_LABELS = {
    Category.TOOLS: "Инструменты",
    Category.ELECTRONICS: "Электроника",
    Category.SPORTS_OUTDOOR: "Спорт и туризм",
    Category.HOME_APPLIANCES: "Бытовая техника",
    Category.EVENTS_PARTY: "Праздники и мероприятия",
    Category.KIDS_BABY: "Детские товары",
    Category.PHOTO_VIDEO: "Фото и видео",
    Category.MUSIC_AUDIO: "Музыка и звук",
    Category.TRANSPORT_ACCESSORIES: "Транспортные аксессуары",
    Category.OTHER: "Другое",
}
CURRENCY_LABELS = dict(
    zip(dto.GatewayCurrency, ("Рубли", "Доллары США", "Евро"), strict=True)
)
PERIOD_UNIT_LABELS = dict(
    zip(dto.GatewayRentalPeriodUnit, ("Час", "День", "Неделя", "Месяц"), strict=True)
)
CONTACT_MODE_LABELS = {
    dto.GatewayContactMode.IN_BOT_ONLY: "Только через бота",
    dto.GatewayContactMode.IN_BOT_AND_DIRECT: "Через бота и напрямую",
}
SUBMISSION_FIELD_LABELS: dict[str, str] = {
    "description": "описание",
    "rental_terms": "условия аренды",
    "category": "категория",
    "price": "цена",
    "location": "местоположение",
}
SUBMISSION_MESSAGES = {
    State.PENDING_MODERATION: "Объявление на модерации. Оно недоступно публично до одобрения.",
    State.REJECTED: "Объявление отклонено. Исправьте черновик и отправьте его снова.",
    State.APPROVED: "Объявление одобрено. Видимость зависит от условий публикации.",
}
CORRECTION_HINTS = {
    "title": "Проверьте название объявления и введите его снова.",
    "description": "Проверьте описание предмета и введите его снова.",
    "rental_terms": "Укажите условия получения и использования предмета.",
    "category": "Выберите категорию из списка.",
    "price": "Укажите цену числом, выберите валюту и период аренды.",
    "location": "Выберите город и проверьте обе координаты, если указали их.",
    "contact_preferences": "Проверьте способ связи и данные для передачи.",
    "photos": "Проверьте фотографии и отправьте их снова.",
    "city_query": "Проверьте название города и повторите поиск.",
}
ERROR_MESSAGES = {
    ErrorCode.NOT_FOUND: "Черновик недоступен. Откройте список черновиков заново.",
    ErrorCode.CONFLICT: "Черновик изменился. Откройте его заново и проверьте данные.",
    ErrorCode.LEGAL_RECORDS_REQUIRED: "Ознакомьтесь с актуальными документами.",
    ErrorCode.VALIDATION_ERROR: "Проверьте данные объявления и повторите попытку.",
    ErrorCode.INVALID_RESPONSE: "Не удалось получить данные объявления.",
}


class DraftAction(Enum):
    CREATE_DRAFT = "Создать черновик"
    EDIT_TITLE = "Изменить название"
    EDIT_DESCRIPTION = "Изменить описание"
    CLEAR_DESCRIPTION = "Удалить описание"
    EDIT_RENTAL_TERMS = "Изменить условия аренды"
    CLEAR_RENTAL_TERMS = "Удалить условия аренды"
    EDIT_CATEGORY = "Выбрать категорию"
    CLEAR_CATEGORY = "Удалить категорию"
    EDIT_PRICE = "Изменить цену"
    CLEAR_PRICE = "Удалить цену"
    EDIT_LOCATION = "Выбрать местоположение"
    CLEAR_LOCATION = "Удалить местоположение"
    EDIT_CONTACT_PREFERENCES = "Настроить связь"
    EDIT_PHOTOS = "Изменить фотографии"
    CLEAR_PHOTOS = "Удалить фотографии"
    SUBMIT_FOR_MODERATION = "Отправить на модерацию"
    BACK_TO_DRAFT = "К черновику"
    BACK_TO_DRAFTS = "К моим черновикам"
    BACK_TO_MAIN_MENU = "В главное меню"
    RETRY = "Повторить"


_SUBMISSION_UNCERTAIN = (
    "Не удалось подтвердить результат отправки. Статус объявления мог "
    "измениться. Вернитесь в «Мои черновики» или проверьте позже."
)
_SUBMISSION_STALE = (
    "Черновик изменился или больше недоступен для отправки. "
    "Откройте «Мои черновики» заново."
)
_SUBMISSION_ACCESS = (
    "Не удалось проверить доступ. Вернитесь в главное меню или попробуйте позже."
)
_SUBMISSION_ENTRY = "Войдите через главное меню, чтобы проверить доступ к отправке."
SUBMISSION_ERROR_MESSAGES = {
    ErrorCode.UNAVAILABLE: _SUBMISSION_UNCERTAIN,
    ErrorCode.INVALID_RESPONSE: _SUBMISSION_UNCERTAIN,
    ErrorCode.VALIDATION_ERROR: (
        "Черновик нельзя отправить. Заполните или исправьте обязательные поля."
    ),
    ErrorCode.CONFLICT: _SUBMISSION_STALE,
    ErrorCode.NOT_FOUND: _SUBMISSION_STALE,
    ErrorCode.RATE_LIMITED: "Слишком много попыток отправки. Подождите и попробуйте позже.",
    ErrorCode.FORBIDDEN: "У вас нет доступа к отправке этого черновика.",
    ErrorCode.UNREGISTERED: _SUBMISSION_ENTRY,
    ErrorCode.DUPLICATE_REGISTRATION: _SUBMISSION_ENTRY,
    ErrorCode.LEGAL_RECORDS_REQUIRED: "Ознакомьтесь с актуальными документами в главном меню.",
    ErrorCode.ACTOR_MISMATCH: _SUBMISSION_ACCESS,
    ErrorCode.UNAUTHORIZED_SERVICE: _SUBMISSION_ACCESS,
}
