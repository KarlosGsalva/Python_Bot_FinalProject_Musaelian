"""Pure listing lifecycle screens based on validated Marketplace snapshots."""

from dataclasses import dataclass, field
from enum import Enum
from functools import partial
from uuid import UUID

from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.listings import lifecycle_contract as dto
from telegram_gateway.listings import lifecycle_labels as labels
from telegram_gateway.listings import lifecycle_validation as validate
from telegram_gateway.listings import moderation_responses as moderation
from telegram_gateway.listings.domain.draft_navigation import DraftField

Operation = dto.LifecycleOperation
Action = LifecycleAction = labels.LifecycleAction
State = moderation.GatewayModerationListingState
Status = moderation.GatewayListingStatus
Editable = dto.GatewayEditableListing
EditResult = dto.GatewayListingEditResult
Withdrawal = dto.GatewaySubmissionWithdrawalResult
Availability = dto.GatewayAvailabilityChangeResult
type InputField = dto.LifecycleInputField | DraftField
LifecycleScreen = Enum(
    "LifecycleScreen",
    "OWNER_ACTIONS ADMIN_ACTIONS CONFIRM_ACTION EDIT_RESULT "
    "WITHDRAWAL_RESULT AVAILABILITY_RESULT INPUT_CORRECTION ERROR",
)


@dataclass(frozen=True, slots=True)
class LifecycleView:
    screen: LifecycleScreen
    message: str
    options: tuple[LifecycleAction, ...]
    operation: Operation | None = None
    editable_listing: Editable | None = field(default=None, repr=False)
    listing_state: State | None = None
    pending_unpublish: dto.Unpublish | None = field(default=None, repr=False)
    pending_restriction: dto.Restrict | None = field(default=None, repr=False)
    edit_result: EditResult | None = field(default=None, repr=False)
    withdrawal_result: Withdrawal | None = field(default=None, repr=False)
    availability_result: Availability | None = None
    invalid_field: InputField | None = None
    error_code: ErrorCode | None = None
    selected_listing_id: UUID | None = None


Screen = LifecycleScreen
View = LifecycleView
_BACK = (Action.BACK_TO_LISTINGS, Action.BACK_TO_MAIN_MENU)
_BACK_TO_LISTING = (Action.BACK_TO_LISTING, *_BACK)
_result_view = partial(View, options=_BACK_TO_LISTING)


def owner_actions_view(listing: Editable) -> View:
    if not validate.is_valid_editable_listing(listing):
        return error_view(ErrorCode.INVALID_RESPONSE)
    message, actions = _owner_actions(listing)
    return _listing_actions(Screen.OWNER_ACTIONS, listing, message, actions)


def _owner_actions(listing: Editable) -> tuple[str, tuple[Action, ...]]:
    edit = (Action.EDIT,)
    if listing.status is Status.DRAFT:
        return f"{labels.PRIVATE_DRAFT} {labels.draft_readiness(listing)}", edit
    if listing.status is Status.PENDING_MODERATION:
        return labels.OWNER_PENDING, (Action.WITHDRAW,)
    if listing.status is Status.REJECTED:
        return labels.OWNER_REJECTED, edit
    status = labels.listing_summary(listing)
    if listing.is_active:
        return status, (*edit, Action.OWNER_UNPUBLISH)
    if listing.is_restricted:
        return f"{status} {labels.OWNER_REPUBLICATION_BLOCKED}", edit
    return status, (*edit, Action.REPUBLISH)


def admin_actions_view(
    listing: State | Editable,
    *,
    can_moderate_listings: bool,
    can_handle_safety_reports: bool,
    is_own_listing: bool,
) -> View:
    flags = can_moderate_listings, can_handle_safety_reports, is_own_listing
    if set(map(type, flags)) != {bool}:
        return error_view(ErrorCode.VALIDATION_ERROR)
    if not (can_moderate_listings or can_handle_safety_reports):
        return error_view(ErrorCode.FORBIDDEN)
    valid_state = validate.is_valid_listing_state(listing)
    if not (valid_state or validate.is_valid_editable_listing(listing)):
        return error_view(ErrorCode.INVALID_RESPONSE)
    message = labels.listing_summary(listing)
    actions: list[Action] = []
    if listing.status is Status.APPROVED and listing.is_active:
        if is_own_listing:
            message = f"{message} {labels.ADMIN_OWN_LISTING}"
        elif can_moderate_listings:
            actions.append(Action.ADMIN_UNPUBLISH)
    actions.append(Action.UNRESTRICT if listing.is_restricted else Action.RESTRICT)
    return _listing_actions(Screen.ADMIN_ACTIONS, listing, message, tuple(actions))


def _listing_actions(
    screen: Screen, listing: State, message: str, actions: tuple[Action, ...]
) -> View:
    editable = isinstance(listing, Editable)
    return View(
        screen,
        message,
        (*actions, *_BACK),
        editable_listing=listing if editable else None,
        listing_state=None if editable else listing,
        selected_listing_id=listing.listing_id,
    )


def listing_selection(listing_id: UUID | str) -> UUID | View:
    try:
        return dto.parse_listing_id(listing_id)
    except dto.LifecycleInputError as error:
        return correction_view(error.field)


def confirmation_view(
    op: Operation, listing_id: UUID | str, reason: str | None = None
) -> View:
    selected = listing_selection(listing_id)
    if isinstance(selected, View):
        return selected
    if op is Operation.ADMIN_UNPUBLISH and reason is None:
        return correction_view("reason", selected)
    unpublish, restriction = None, None
    try:
        if op in (Operation.OWNER_UNPUBLISH, Operation.ADMIN_UNPUBLISH):
            unpublish = dto.Unpublish(selected, reason)
        elif op in (Operation.RESTRICT, Operation.UNRESTRICT):
            restriction = dto.Restrict(selected, "" if reason is None else reason)
    except dto.LifecycleInputError as error:
        return correction_view(error.field, selected)
    return View(
        Screen.CONFIRM_ACTION,
        labels.CONFIRMATION_PROMPTS[op],
        (Action.CONFIRM_ACTION, Action.CANCEL),
        operation=op,
        pending_unpublish=unpublish,
        pending_restriction=restriction,
        selected_listing_id=selected,
    )


def edit_result_view(result: EditResult) -> View:
    listing = result.listing
    if result.approval_invalidated:
        message = labels.EDIT_INVALIDATED
    elif result.is_material_change:
        message = f"{labels.EDIT_MATERIAL} {labels.draft_readiness(listing)}"
    else:
        message = f"{labels.EDIT_PRESERVED} {labels.listing_summary(listing)}"
    return _result_view(Screen.EDIT_RESULT, message, edit_result=result)


def withdrawal_result_view(result: Withdrawal) -> View:
    message = labels.WITHDRAWN
    return _result_view(Screen.WITHDRAWAL_RESULT, message, withdrawal_result=result)


def availability_result_view(operation: Operation, result: Availability) -> View:
    changed, unchanged = labels.AVAILABILITY_MESSAGES[operation]
    outcome = changed if result.changed else unchanged
    text = f"{outcome} {labels.listing_summary(result.listing)}"
    screen = Screen.AVAILABILITY_RESULT
    return _result_view(screen, text, operation=operation, availability_result=result)


def correction_view(field: InputField, listing_id: UUID | None = None) -> View:
    return View(
        Screen.INPUT_CORRECTION,
        labels.CORRECTION_HINTS[field],
        _BACK if listing_id is None else _BACK_TO_LISTING,
        invalid_field=field,
        selected_listing_id=listing_id,
    )


def error_view(
    code: ErrorCode,
    *,
    operation: Operation | None = None,
    listing_id: UUID | None = None,
) -> View:
    return View(
        Screen.ERROR,
        labels.ERROR_MESSAGES[code],
        _BACK,
        operation=operation,
        error_code=code,
        selected_listing_id=listing_id,
    )
