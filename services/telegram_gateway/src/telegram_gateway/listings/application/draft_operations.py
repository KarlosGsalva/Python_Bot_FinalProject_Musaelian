"""Actor checks and failure recovery shared by listing draft operations."""

from collections.abc import Awaitable, Callable
from functools import partial
from uuid import UUID

from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.listings.domain import draft_navigation as nav
from telegram_gateway.listings.draft_values import parse_uuid

type Render[T] = Callable[[T], nav.DraftView]
type Call[T] = (
    Callable[[], Awaitable[T]] | tuple[UUID | str, Callable[[UUID], Awaitable[T]]]
)


def _failure(
    code: ErrorCode, field: nav.DraftField | None, listing_id: UUID | None
) -> nav.DraftView:
    if code is ErrorCode.VALIDATION_ERROR and field is not None:
        return nav.build_field_correction_view(field, listing_id=listing_id)
    return nav.build_draft_error_view(code, listing_id=listing_id)


async def run_draft_operation[T](
    actor: Actor, call: Call[T], render: Render[T], field: nav.DraftField | None = None
) -> nav.DraftView:
    if not isinstance(actor, Actor):
        return nav.build_draft_error_view(ErrorCode.ACTOR_MISMATCH)
    listing_id = None
    if isinstance(call, tuple):
        raw_id, prepare = call
        try:
            listing_id = parse_uuid(raw_id)
        except ValueError:
            return nav.build_draft_error_view(ErrorCode.VALIDATION_ERROR)
        call = partial(prepare, listing_id)
    try:
        operation = call()
    except ValueError:
        return _failure(ErrorCode.VALIDATION_ERROR, field, listing_id)
    try:
        view = render(await operation)
    except GatewayContractError as error:
        return _failure(error.code, field, listing_id)
    if listing_id is not None and view.selected_listing_id != listing_id:
        return _failure(ErrorCode.INVALID_RESPONSE, field, listing_id)
    return view
