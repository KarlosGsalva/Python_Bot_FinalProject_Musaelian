"""Authorize and execute listing lifecycle changes in one transaction."""

from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Unpack

from marketplace.identity.application.authorization import (
    require_current_actor,
    validate_authorization_request,
)
from marketplace.identity.application.ports import AuthorizationDeniedError
from marketplace.identity.domain import permissions
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.values import TrustedTelegramIdentity, UserId
from marketplace.listings.application import drafts, ports
from marketplace.listings.application.lifecycle_ports import (
    ListingAvailabilityChangeResult,
    ListingEditResult,
    ListingLifecycleRequest,
    ListingLifecycleUnitOfWork,
)
from marketplace.listings.domain import lifecycle, values
from marketplace.listings.domain.draft import ListingDraftContentUpdates
from marketplace.listings.domain.submission import ModerationListing

_MODERATE = permissions.AdminPermission.MODERATE_LISTINGS
_RESTRICT = (_MODERATE, permissions.AdminPermission.HANDLE_SAFETY_REPORTS)


def _require_owner(actor_id: UserId, listing: ModerationListing) -> None:
    if not permissions.is_resource_owner(actor_id, listing.owner_user_id):
        raise ports.ListingAccessDeniedError("Listing ownership is required")


async def _admin_permission(
    uow: ListingLifecycleUnitOfWork,
    actor_id: UserId,
    owner_id: UserId,
    allowed: tuple[permissions.AdminPermission, ...],
) -> permissions.AdminPermission:
    access = await uow.administrative_access.get_by_user_id(actor_id)
    for permission in allowed:
        if access is not None and permissions.has_administrative_permission(
            actor_id, access, permission
        ):
            if not access.is_super_moderator:
                target = await uow.administrative_access.get_by_user_id(owner_id)
                permissions.assert_not_protected_super_moderator_target(target)
            return permission
    raise AuthorizationDeniedError("Administrative listing permission denied")


async def _commit_availability(
    uow: ListingLifecycleUnitOfWork,
    result: ListingAvailabilityChangeResult,
    actor_id: UserId,
    permission: permissions.AdminPermission | None = None,
) -> ListingAvailabilityChangeResult:
    if result.event_intent is None:
        return result
    await uow.lifecycle.save_listing(result.listing)
    if result.audit_record is not None:
        await uow.lifecycle.add_admin_audit(result.audit_record)
    await uow.lifecycle.add_lifecycle_event(result.event_intent)
    if permission is not None:
        await uow.administrative_access.require_permission_for_commit(
            actor_id, permission
        )
    await uow.commit()
    return result


class ListingLifecycleService:
    def __init__(
        self,
        uow_factory: Callable[[], ListingLifecycleUnitOfWork],
        *,
        clock: Callable[[], datetime],
        audit_id_factory: Callable[[], lifecycle.ListingAdminActionId],
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._audit_id_factory = audit_id_factory

    @asynccontextmanager
    async def _request(
        self,
        actor: TrustedTelegramIdentity,
        listing_id: values.ListingId,
        required_versions: RequiredLegalVersions,
        claimed_telegram_user_id: int | None = None,
    ) -> AsyncGenerator[tuple[ListingLifecycleUnitOfWork, UserId, ModerationListing]]:
        validate_authorization_request(
            actor, required_versions, claimed_telegram_user_id
        )
        if not isinstance(listing_id, values.ListingId):
            raise values.ListingValidationError("A validated listing ID is required")
        async with self._uow_factory() as uow:
            user = await require_current_actor(uow.identities, actor, required_versions)
            listing = await uow.lifecycle.get_listing(listing_id)
            if listing is None:
                raise ports.ListingNotFoundError("Listing was not found")
            yield uow, user.user_id, listing

    async def edit_own_listing(
        self,
        *,
        actor: TrustedTelegramIdentity,
        listing_id: values.ListingId,
        required_versions: RequiredLegalVersions,
        location: drafts.LocationDraftInput
        | None
        | values.ListingUnset = values.LISTING_UNSET,
        claimed_telegram_user_id: int | None = None,
        **changes: Unpack[ListingDraftContentUpdates],
    ) -> ListingEditResult:
        async with self._request(
            actor, listing_id, required_versions, claimed_telegram_user_id
        ) as (uow, actor_id, listing):
            _require_owner(actor_id, listing)
            lifecycle.require_editable_listing(listing)
            resolved = (
                location
                if location is values.LISTING_UNSET
                else await drafts.validate_location_input(uow.cities, location)
            )
            updated, material, event = lifecycle.edit_listing_content(
                listing, updated_at=self._clock(), location=resolved, **changes
            )
            await uow.lifecycle.save_listing(updated)
            if event is not None:
                await uow.lifecycle.add_lifecycle_event(event)
            await uow.commit()
            return ListingEditResult(updated, material, event)

    async def unpublish_listing(
        self, *, reason: str | None = None, **request: Unpack[ListingLifecycleRequest]
    ) -> ListingAvailabilityChangeResult:
        async with self._request(**request) as (uow, actor_id, listing):
            at = self._clock()
            permission = None
            if permissions.is_resource_owner(actor_id, listing.owner_user_id):
                change = lifecycle.unpublish_listing(listing, unpublished_at=at)
            else:
                permission = await _admin_permission(
                    uow, actor_id, listing.owner_user_id, (_MODERATE,)
                )
                change = lifecycle.unpublish_listing(
                    listing,
                    unpublished_at=at,
                    admin_actor_id=actor_id,
                    audit_id=self._audit_id_factory(),
                    reason=reason,
                )
            result = ListingAvailabilityChangeResult(*change)
            return await _commit_availability(uow, result, actor_id, permission)

    async def republish_own_listing(
        self, **request: Unpack[ListingLifecycleRequest]
    ) -> ListingAvailabilityChangeResult:
        async with self._request(**request) as (uow, actor_id, listing):
            _require_owner(actor_id, listing)
            updated, event = lifecycle.republish_listing(
                listing, republished_at=self._clock()
            )
            result = ListingAvailabilityChangeResult(updated, None, event)
            return await _commit_availability(uow, result, actor_id)

    async def apply_restriction(
        self, *, reason: str, **request: Unpack[ListingLifecycleRequest]
    ) -> ListingAvailabilityChangeResult:
        return await self._set_restriction(reason=reason, restricted=True, **request)

    async def lift_restriction(
        self, *, reason: str, **request: Unpack[ListingLifecycleRequest]
    ) -> ListingAvailabilityChangeResult:
        return await self._set_restriction(reason=reason, restricted=False, **request)

    async def _set_restriction(
        self,
        *,
        reason: str,
        restricted: bool,
        **request: Unpack[ListingLifecycleRequest],
    ) -> ListingAvailabilityChangeResult:
        async with self._request(**request) as (uow, actor_id, listing):
            permission = await _admin_permission(
                uow, actor_id, listing.owner_user_id, _RESTRICT
            )
            change = lifecycle.set_listing_restriction(
                listing,
                restricted=restricted,
                audit_id=self._audit_id_factory(),
                moderator_user_id=actor_id,
                reason=reason,
                recorded_at=self._clock(),
            )
            result = ListingAvailabilityChangeResult(*change)
            return await _commit_availability(uow, result, actor_id, permission)
