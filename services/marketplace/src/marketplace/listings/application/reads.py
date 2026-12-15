"""Authorized owner and administrative listing reads."""

from collections.abc import Callable

from marketplace.identity.application import authorization as auth
from marketplace.identity.application import ports
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.permissions import (
    AdminPermission,
    has_administrative_permission,
    is_resource_owner,
)
from marketplace.identity.domain.values import TrustedTelegramIdentity
from marketplace.listings.application import read_ports
from marketplace.listings.application.ports import ListingNotFoundError
from marketplace.listings.application.read_ports import OwnerListingPage
from marketplace.listings.domain.eligibility import ListingStatus
from marketplace.listings.domain.submission import ModerationListing
from marketplace.listings.domain.values import ListingId, ListingValidationError


def _validate_listing_request(
    actor: TrustedTelegramIdentity,
    versions: RequiredLegalVersions,
    listing_id: ListingId,
) -> None:
    auth.validate_authorization_request(actor, versions, claimed_telegram_user_id=None)
    if not isinstance(listing_id, ListingId):
        raise ListingValidationError("A validated listing ID is required")


class ListingReadService:
    def __init__(
        self, uow_factory: Callable[[], read_ports.ListingReadUnitOfWork]
    ) -> None:
        self._uow_factory = uow_factory

    async def list_own_listings(
        self,
        *,
        actor: TrustedTelegramIdentity,
        required_versions: RequiredLegalVersions,
        status: ListingStatus | None = None,
        limit: int = read_ports.OWNER_LISTINGS_DEFAULT_LIMIT,
        offset: int = 0,
    ) -> OwnerListingPage:
        auth.validate_authorization_request(
            actor, required_versions, claimed_telegram_user_id=None
        )
        read_ports.validate_owner_listing_page(limit, offset)
        if status is not None and not isinstance(status, ListingStatus):
            raise ListingValidationError("Invalid listing status")
        async with self._uow_factory() as uow:
            user = await auth.require_current_actor(
                uow.identities, actor, required_versions
            )
            rows = await uow.reads.list_owner_listings(
                user.user_id, status=status, limit=limit, offset=offset
            )
            return OwnerListingPage(rows[:limit], len(rows) > limit, limit, offset)

    async def get_own_listing(
        self,
        *,
        actor: TrustedTelegramIdentity,
        listing_id: ListingId,
        required_versions: RequiredLegalVersions,
    ) -> ModerationListing:
        _validate_listing_request(actor, required_versions, listing_id)
        async with self._uow_factory() as uow:
            user = await auth.require_current_actor(
                uow.identities, actor, required_versions
            )
            owner = user.user_id
            listing = await uow.reads.get_owner_listing(owner, listing_id)
            if listing is None or not is_resource_owner(owner, listing.owner_user_id):
                raise ListingNotFoundError("Listing was not found")
            return listing

    async def get_admin_listing_state(
        self,
        *,
        actor: TrustedTelegramIdentity,
        listing_id: ListingId,
        required_versions: RequiredLegalVersions,
    ) -> read_ports.AdminListingState:
        _validate_listing_request(actor, required_versions, listing_id)
        async with self._uow_factory() as uow:
            user = await auth.require_current_actor(
                uow.identities, actor, required_versions
            )
            user_id = user.user_id
            access = await uow.administrative_access.get_by_user_id(user_id)
            moderates = has_administrative_permission
            if not (
                moderates(user_id, access, AdminPermission.MODERATE_LISTINGS)
                or moderates(user_id, access, AdminPermission.HANDLE_SAFETY_REPORTS)
            ):
                raise ports.AuthorizationDeniedError("Listing read permission denied")
            state = await uow.reads.get_admin_listing_state(listing_id)
            if state is None:
                raise ListingNotFoundError("Listing was not found")
            return state
