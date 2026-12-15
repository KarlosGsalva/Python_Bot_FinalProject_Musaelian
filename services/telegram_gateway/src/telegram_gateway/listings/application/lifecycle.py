"""Validate and execute one Marketplace command per lifecycle interaction."""

from collections.abc import Awaitable
from functools import partial
from typing import cast
from uuid import UUID

from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.listings import lifecycle_contract as dto
from telegram_gateway.listings import lifecycle_validation as validate
from telegram_gateway.listings.domain import lifecycle_navigation as nav
from telegram_gateway.listings.domain.draft_navigation import DraftField
from telegram_gateway.listings.draft_labels import CORRECTION_HINTS
from telegram_gateway.listings.lifecycle_contract import Actor

Op = dto.LifecycleOperation
View = nav.LifecycleView
Unpublish = dto.GatewayUnpublishListingRequest
Restriction = dto.GatewayListingRestrictionRequest
type ListingId = UUID | str
type AvailabilityInput = ListingId | Unpublish | Restriction


def _edit_error(code: ErrorCode, selected: UUID, field: DraftField | None) -> View:
    correctable = type(field) is str and field in CORRECTION_HINTS
    if code is ErrorCode.VALIDATION_ERROR and correctable:
        return nav.correction_view(field, selected)
    return nav.error_view(code, operation=Op.EDIT, listing_id=selected)


def _select(actor: Actor, op: Op, listing_id: ListingId) -> UUID | View:
    if not validate.is_valid_actor(actor):
        return nav.error_view(ErrorCode.ACTOR_MISMATCH, operation=op)
    return nav.listing_selection(listing_id)


class ListingLifecycleInteractionService:
    def __init__(self, port: dto.ListingLifecycleGatewayPort) -> None:
        self._port = port

    select_owner_actions = staticmethod(nav.owner_actions_view)
    select_admin_actions = staticmethod(nav.admin_actions_view)

    def prepare_withdrawal(self, listing_id: ListingId) -> View:
        return nav.confirmation_view(Op.WITHDRAW, listing_id)

    def prepare_owner_unpublish(self, listing_id: ListingId) -> View:
        return nav.confirmation_view(Op.OWNER_UNPUBLISH, listing_id)

    def prepare_admin_unpublish(self, listing_id: ListingId, *, reason: str) -> View:
        return nav.confirmation_view(Op.ADMIN_UNPUBLISH, listing_id, reason)

    def prepare_republish(self, listing_id: ListingId) -> View:
        return nav.confirmation_view(Op.REPUBLISH, listing_id)

    def prepare_restrict(self, listing_id: ListingId, *, reason: str) -> View:
        return nav.confirmation_view(Op.RESTRICT, listing_id, reason)

    def prepare_unrestrict(self, listing_id: ListingId, *, reason: str) -> View:
        return nav.confirmation_view(Op.UNRESTRICT, listing_id, reason)

    async def edit_listing(
        self,
        actor: Actor,
        listing_id: ListingId,
        request: dto.Edit,
        *,
        field: DraftField | None = None,
        correlation_id: str | None = None,
    ) -> View:
        selected = _select(actor, Op.EDIT, listing_id)
        if isinstance(selected, View):
            return selected
        failed = partial(_edit_error, selected=selected, field=field)
        if not validate.is_valid_edit_request(request):
            return failed(ErrorCode.VALIDATION_ERROR)
        try:
            result = await self._port.edit_listing(
                actor, selected, request, correlation_id=correlation_id
            )
        except GatewayContractError as error:
            return failed(error.code)
        if not validate.is_valid_edit_result(result, expected_listing_id=selected):
            return failed(ErrorCode.INVALID_RESPONSE)
        return nav.edit_result_view(result)

    async def withdraw_submission(
        self, actor: Actor, listing_id: ListingId, *, correlation_id: str | None = None
    ) -> View:
        operation = Op.WITHDRAW
        selected = _select(actor, operation, listing_id)
        if isinstance(selected, View):
            return selected
        failed = partial(nav.error_view, operation=operation, listing_id=selected)
        try:
            result = await self._port.withdraw_submission(
                actor, selected, correlation_id=correlation_id
            )
        except GatewayContractError as error:
            return failed(error.code)
        if not validate.is_valid_withdrawal_result(
            result, expected_listing_id=selected
        ):
            return failed(ErrorCode.INVALID_RESPONSE)
        return nav.withdrawal_result_view(result)

    async def unpublish_as_owner(
        self, actor: Actor, listing_id: ListingId, *, correlation_id: str | None = None
    ) -> View:
        return await self._change(Op.OWNER_UNPUBLISH, actor, listing_id, correlation_id)

    async def unpublish_as_admin(
        self, actor: Actor, request: Unpublish, *, correlation_id: str | None = None
    ) -> View:
        return await self._change(Op.ADMIN_UNPUBLISH, actor, request, correlation_id)

    async def republish_listing(
        self, actor: Actor, listing_id: ListingId, *, correlation_id: str | None = None
    ) -> View:
        return await self._change(Op.REPUBLISH, actor, listing_id, correlation_id)

    async def restrict_listing(
        self, actor: Actor, request: Restriction, *, correlation_id: str | None = None
    ) -> View:
        return await self._change(Op.RESTRICT, actor, request, correlation_id)

    async def unrestrict_listing(
        self, actor: Actor, request: Restriction, *, correlation_id: str | None = None
    ) -> View:
        return await self._change(Op.UNRESTRICT, actor, request, correlation_id)

    async def _change(
        self, op: Op, actor: Actor, value: AvailabilityInput, trace: str | None
    ) -> View:
        if not validate.is_valid_actor(actor):
            return nav.error_view(ErrorCode.ACTOR_MISMATCH, operation=op)
        command = self._availability_command(op, actor, value, trace)
        if isinstance(command, View):
            return command
        selected, call = command
        failed = partial(nav.error_view, operation=op, listing_id=selected)
        try:
            result = await call
        except GatewayContractError as error:
            return failed(error.code)
        if not validate.is_valid_availability_result(
            result, expected_listing_id=selected, operation=op
        ):
            return failed(ErrorCode.INVALID_RESPONSE)
        return nav.availability_result_view(op, result)

    def _availability_command(
        self, op: Op, actor: Actor, value: AvailabilityInput, trace: str | None
    ) -> tuple[UUID, Awaitable[dto.GatewayAvailabilityChangeResult]] | View:
        unpublish = partial(self._port.unpublish_listing, actor, correlation_id=trace)
        if op in (Op.OWNER_UNPUBLISH, Op.REPUBLISH):
            selected = nav.listing_selection(cast("ListingId", value))
            if isinstance(selected, View):
                return selected
            if op is Op.OWNER_UNPUBLISH:
                return selected, unpublish(Unpublish(selected))
            return selected, self._port.republish_listing(
                actor, selected, correlation_id=trace
            )
        if op is Op.ADMIN_UNPUBLISH:
            if validate.is_valid_unpublish_request(value, require_reason=True):
                request = cast("Unpublish", value)
                return request.listing_id, unpublish(request)
        elif validate.is_valid_restriction_request(value):
            restriction = cast("Restriction", value)
            mutate = (
                self._port.restrict_listing
                if op is Op.RESTRICT
                else self._port.unrestrict_listing
            )
            selected = restriction.listing_id
            return selected, mutate(actor, restriction, correlation_id=trace)
        return nav.error_view(ErrorCode.VALIDATION_ERROR, operation=op)
