"""Russian labels and messages for listing drafts."""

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
