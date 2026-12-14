"""Owner-authorized operations on private listing drafts."""

from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import datetime

from marketplace.discovery.application import catalog
from marketplace.discovery.domain.location import CityId, GeoPoint, ListingLocation
from marketplace.identity.application import authorization
from marketplace.identity.application.ports import AuthorizationDeniedError
from marketplace.identity.domain import permissions, user
from marketplace.identity.domain import values as identity
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.values import TrustedTelegramIdentity, UserId
from marketplace.listings.application import ports
from marketplace.listings.domain import draft, money, values
from marketplace.listings.domain.values import (
    LISTING_UNSET,
    ListingContactPreferences,
    ListingId,
    ListingUnset,
)

type _ActorClaim = tuple[TrustedTelegramIdentity, RequiredLegalVersions, int | None]


@dataclass(frozen=True, slots=True)
class LocationDraftInput:
    city_id: CityId
    coordinates: GeoPoint | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.city_id, CityId):
            raise values.ListingValidationError("A validated city ID is required")
        if self.coordinates is not None and not isinstance(self.coordinates, GeoPoint):
            raise values.ListingValidationError("Validated coordinates are required")


async def _owner(uow: ports.ListingDraftUnitOfWork, claim: _ActorClaim) -> UserId:
    actor, versions, claimed_id = claim
    if not isinstance(actor, TrustedTelegramIdentity) or not isinstance(
        versions, RequiredLegalVersions
    ):
        raise identity.IdentityValidationError("Invalid actor or legal versions")
    authorization.assert_claimed_actor(actor, claimed_id)
    registered = await authorization.require_registered_user(
        uow.identities, actor, reason="Listing drafts require registration"
    )
    state = user.registration_state(actor, registered, versions)
    if state is not user.RegistrationState.REGISTERED_CURRENT:
        raise AuthorizationDeniedError("Current legal records are required")
    return registered.user_id


async def _own_draft(
    uow: ports.ListingDraftUnitOfWork, listing_id: ListingId | None, owner: UserId
) -> draft.ListingDraft:
    if not isinstance(listing_id, ListingId):
        raise values.ListingValidationError("A validated listing ID is required")
    listing = await uow.drafts.get_by_id(listing_id)
    if listing is None:
        raise ports.ListingNotFoundError("Listing draft was not found")
    if not permissions.is_resource_owner(owner, listing.owner_user_id):
        raise ports.ListingAccessDeniedError("Listing draft ownership is required")
    return listing


async def validate_location_input(
    cities: catalog.CityCatalogPort, selection: LocationDraftInput | None | ListingUnset
) -> ListingLocation | None:
    if selection is None:
        return None
    if not isinstance(selection, LocationDraftInput):
        raise values.ListingValidationError("Validated location input is required")
    return await catalog.CityCatalogService(cities).validate_location(
        selection.city_id, selection.coordinates
    )


class ListingDraftService:
    def __init__(
        self,
        uow_factory: Callable[[], ports.ListingDraftUnitOfWork],
        *,
        clock: Callable[[], datetime],
        listing_id_factory: Callable[[], ListingId],
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._listing_id_factory = listing_id_factory

    async def create_draft(
        self,
        *,
        actor: TrustedTelegramIdentity,
        required_versions: RequiredLegalVersions,
        title: str,
        description: str | None = None,
        rental_terms: str | None = None,
        category: values.ListingCategory | None = None,
        price: money.RentalPrice | None = None,
        location: LocationDraftInput | None = None,
        contact_preferences: ListingContactPreferences | None = None,
        photos: Collection[str] = (),
        claimed_telegram_user_id: int | None = None,
    ) -> draft.ListingDraft:
        claim = (actor, required_versions, claimed_telegram_user_id)
        changes = draft.ListingDraftContentUpdates(
            description=description,
            rental_terms=rental_terms,
            category=category,
            price=price,
            photos=photos,
        )
        if contact_preferences is not None:
            changes["contact_preferences"] = contact_preferences
        return await self._write(claim, location, changes, initial_title=title)

    async def get_own_draft(
        self,
        *,
        actor: TrustedTelegramIdentity,
        listing_id: ListingId,
        required_versions: RequiredLegalVersions,
        claimed_telegram_user_id: int | None = None,
    ) -> draft.ListingDraft:
        claim = (actor, required_versions, claimed_telegram_user_id)
        async with self._uow_factory() as uow:
            return await _own_draft(uow, listing_id, await _owner(uow, claim))

    async def list_own_drafts(
        self,
        *,
        actor: TrustedTelegramIdentity,
        required_versions: RequiredLegalVersions,
        claimed_telegram_user_id: int | None = None,
    ) -> tuple[draft.ListingDraft, ...]:
        claim = (actor, required_versions, claimed_telegram_user_id)
        async with self._uow_factory() as uow:
            return await uow.drafts.list_by_owner(await _owner(uow, claim))

    async def edit_draft(
        self,
        *,
        actor: TrustedTelegramIdentity,
        listing_id: ListingId,
        required_versions: RequiredLegalVersions,
        title: str | ListingUnset = LISTING_UNSET,
        description: str | None | ListingUnset = LISTING_UNSET,
        rental_terms: str | None | ListingUnset = LISTING_UNSET,
        category: values.ListingCategory | None | ListingUnset = LISTING_UNSET,
        price: money.RentalPrice | None | ListingUnset = LISTING_UNSET,
        location: LocationDraftInput | None | ListingUnset = LISTING_UNSET,
        contact_preferences: ListingContactPreferences | ListingUnset = LISTING_UNSET,
        photos: Collection[str] | ListingUnset = LISTING_UNSET,
        claimed_telegram_user_id: int | None = None,
    ) -> draft.ListingDraft:
        claim = (actor, required_versions, claimed_telegram_user_id)
        changes = draft.ListingDraftContentUpdates(
            title=title,
            description=description,
            rental_terms=rental_terms,
            category=category,
            price=price,
            contact_preferences=contact_preferences,
            photos=photos,
        )
        return await self._write(claim, location, changes, listing_id=listing_id)

    async def _write(
        self,
        claim: _ActorClaim,
        location: LocationDraftInput | None | ListingUnset,
        changes: draft.ListingDraftContentUpdates,
        *,
        listing_id: ListingId | None = None,
        initial_title: str | ListingUnset = LISTING_UNSET,
    ) -> draft.ListingDraft:
        async with self._uow_factory() as uow:
            owner = await _owner(uow, claim)
            now = self._clock()
            if initial_title is LISTING_UNSET:
                listing = await _own_draft(uow, listing_id, owner)
                persist = uow.drafts.save
            else:
                if any(value is LISTING_UNSET for value in changes.values()):
                    raise values.ListingValidationError("Invalid initial draft content")
                listing = draft.ListingDraft(
                    self._listing_id_factory(), owner, initial_title, now, now
                )
                persist = uow.drafts.add
            selected: ListingLocation | None | ListingUnset = LISTING_UNSET
            if initial_title is not LISTING_UNSET or location is not LISTING_UNSET:
                selected = await validate_location_input(uow.cities, location)
            updated = listing.with_updates(updated_at=now, location=selected, **changes)
            await persist(updated)
            await uow.commit()
            return updated
