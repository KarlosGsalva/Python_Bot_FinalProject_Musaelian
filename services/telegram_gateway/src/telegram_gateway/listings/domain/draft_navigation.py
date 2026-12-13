"""Russian navigation for private drafts and listing submission."""

from dataclasses import dataclass
from enum import Enum, auto
from typing import Literal
from uuid import UUID

from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.identity.domain.navigation import build_error_view
from telegram_gateway.listings import draft_contract as dto
from telegram_gateway.listings import draft_labels as labels

State = dto.GatewaySubmissionState
Draft = dto.GatewayListingDraft
City = dto.GatewayCityOption
Status = dto.GatewaySubmissionStatus
type DraftField = Literal[
    "title",
    "description",
    "rental_terms",
    "category",
    "price",
    "location",
    "contact_preferences",
    "photos",
    "city_query",
]

CATEGORY_LABELS = labels.CATEGORY_LABELS
CURRENCY_LABELS = labels.CURRENCY_LABELS
PERIOD_UNIT_LABELS = labels.PERIOD_UNIT_LABELS
CONTACT_MODE_LABELS = labels.CONTACT_MODE_LABELS
SUBMISSION_FIELD_LABELS = labels.SUBMISSION_FIELD_LABELS


class DraftScreen(Enum):
    DRAFT_LIST = auto()
    DRAFT_DETAIL = auto()
    CITY_RESULTS = auto()
    SUBMISSION_STATUS = auto()
    FIELD_CORRECTION = auto()
    ERROR = auto()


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


@dataclass(frozen=True, slots=True)
class DraftView:
    screen: DraftScreen
    message: str
    options: tuple[DraftAction, ...]
    draft: Draft | None = None
    drafts: tuple[Draft, ...] = ()
    cities: tuple[City, ...] = ()
    submission: Status | None = None
    invalid_field: DraftField | None = None
    error_code: ErrorCode | None = None
    selected_listing_id: UUID | None = None


Action = DraftAction
Screen = DraftScreen


def build_draft_list_view(drafts: tuple[Draft, ...]) -> DraftView:
    if not isinstance(drafts, tuple) or not all(map(dto.is_private_draft, drafts)):
        return build_draft_error_view(ErrorCode.INVALID_RESPONSE)
    message = (
        f"Мои черновики ({len(drafts)})." if drafts else "У вас пока нет черновиков."
    )
    options = (Action.CREATE_DRAFT, Action.BACK_TO_MAIN_MENU)
    return DraftView(Screen.DRAFT_LIST, message, options, drafts=drafts)


def _draft_options(draft: Draft, submission_enabled: bool) -> tuple[Action, ...]:
    options = [Action.EDIT_TITLE, Action.EDIT_CONTACT_PREFERENCES]
    for value, edit, clear in (
        (draft.description, Action.EDIT_DESCRIPTION, Action.CLEAR_DESCRIPTION),
        (draft.rental_terms, Action.EDIT_RENTAL_TERMS, Action.CLEAR_RENTAL_TERMS),
        (draft.category, Action.EDIT_CATEGORY, Action.CLEAR_CATEGORY),
        (draft.price, Action.EDIT_PRICE, Action.CLEAR_PRICE),
        (draft.location, Action.EDIT_LOCATION, Action.CLEAR_LOCATION),
        (draft.photos, Action.EDIT_PHOTOS, Action.CLEAR_PHOTOS),
    ):
        options.append(edit)
        if value:
            options.append(clear)
    if submission_enabled and draft.is_ready_for_submission:
        options.append(Action.SUBMIT_FOR_MODERATION)
    return (*options, Action.BACK_TO_DRAFTS, Action.BACK_TO_MAIN_MENU)


def build_draft_detail_view(
    draft: Draft, *, notice: str | None = None, submission_enabled: bool = False
) -> DraftView:
    if not dto.is_private_draft(draft):
        return build_draft_error_view(ErrorCode.INVALID_RESPONSE)
    if draft.is_ready_for_submission:
        status = "Черновик готов к отправке на модерацию."
    elif draft.missing_submission_fields:
        required = [
            SUBMISSION_FIELD_LABELS.get(name, "обязательное поле")
            for name in draft.missing_submission_fields
        ]
        status = f"Для отправки заполните поля: {', '.join(required)}."
    else:
        status = "Перед отправкой проверьте заполнение черновика."
    message = f"Черновик недоступен для публичного просмотра. {status}"
    if notice:
        message = f"{notice}\n{message}"
    options = _draft_options(draft, submission_enabled)
    return DraftView(
        Screen.DRAFT_DETAIL,
        message,
        options,
        draft=draft,
        selected_listing_id=draft.listing_id,
    )


def build_city_results_view(
    cities: tuple[City, ...], *, query: str | None = None
) -> DraftView:
    if not isinstance(cities, tuple) or not all(
        isinstance(city, City) for city in cities
    ):
        return build_draft_error_view(ErrorCode.INVALID_RESPONSE)
    if cities:
        text = "Выберите город из списка."
    elif query:
        text = "Города не найдены. Измените запрос и попробуйте снова."
    else:
        text = "Список городов пуст."
    return DraftView(Screen.CITY_RESULTS, text, (Action.BACK_TO_DRAFTS,), cities=cities)


def build_submission_status_view(status: Status) -> DraftView:
    if (
        not isinstance(status, Status)
        or not isinstance(status.listing_id, UUID)
        or not isinstance(status.state, State)
        or type(status.is_public) is not bool
        or not isinstance(status.rejection_reason, str | None)
        or (status.is_public and status.state is not State.APPROVED)
    ):
        return build_draft_error_view(ErrorCode.INVALID_RESPONSE)
    rejected = status.state is State.REJECTED
    back = Action.BACK_TO_DRAFT if rejected else Action.BACK_TO_DRAFTS
    return DraftView(
        Screen.SUBMISSION_STATUS,
        labels.SUBMISSION_MESSAGES[status.state],
        (back,),
        submission=status,
        selected_listing_id=status.listing_id,
    )


def build_field_correction_view(
    field: DraftField, *, listing_id: UUID | None = None
) -> DraftView:
    back = Action.BACK_TO_DRAFT if listing_id is not None else Action.BACK_TO_DRAFTS
    return DraftView(
        Screen.FIELD_CORRECTION,
        labels.CORRECTION_HINTS[field],
        (back,),
        invalid_field=field,
        selected_listing_id=listing_id,
    )


def build_draft_error_view(
    code: ErrorCode, *, listing_id: UUID | None = None
) -> DraftView:
    text = labels.ERROR_MESSAGES.get(code) or build_error_view(code).message
    options = (Action.RETRY, Action.BACK_TO_DRAFTS)
    return DraftView(
        Screen.ERROR, text, options, error_code=code, selected_listing_id=listing_id
    )
