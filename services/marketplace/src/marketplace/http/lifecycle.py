"""Gateway-facing listing lifecycle and availability commands."""

from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError

from marketplace.http.draft_schemas import EditDraftRequest, parse_uuid
from marketplace.http.lifecycle_schemas import (
    ListingAvailabilityChangeResponse,
    ListingEditResponse,
    ListingRestrictionRequest,
    UnpublishListingRequest,
)
from marketplace.http.moderation_schemas import SubmitListingRequest
from marketplace.http.security import trusted_actor
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.authorization import assert_claimed_actor
from marketplace.listings.application.lifecycle import ListingLifecycleService
from marketplace.listings.application.lifecycle_ports import ListingLifecycleRequest
from marketplace.listings.domain.values import LISTING_UNSET, ListingId


def _validate_edit(body: EditDraftRequest) -> None:
    fields = body.model_fields_set - {"claimed_telegram_user_id"}
    if not fields or any(
        getattr(body, field) is None
        for field in fields & {"title", "contact_preferences", "photos"}
    ):
        raise RequestValidationError([])


@dataclass(slots=True)
class LifecycleEndpoints:
    settings: MarketplaceHttpSettings
    service: ListingLifecycleService

    async def edit_listing(
        self, request: Request, listing_id: str, body: EditDraftRequest
    ) -> ListingEditResponse:
        actor = trusted_actor(request.headers)
        assert_claimed_actor(actor, body.claimed_telegram_user_id)
        _validate_edit(body)
        contact = body.contact_preferences
        result = await self.service.edit_own_listing(
            actor=actor,
            listing_id=ListingId(parse_uuid(listing_id)),
            required_versions=self.settings.required_legal_versions,
            title=body.title if body.title is not None else LISTING_UNSET,
            description=body.change("description", body.description),
            rental_terms=body.change("rental_terms", body.rental_terms),
            category=body.change("category", body.to_category()),
            price=body.change("price", body.to_price()),
            location=body.change("location", body.to_location()),
            contact_preferences=contact.to_preferences() if contact else LISTING_UNSET,
            photos=body.photos if body.photos is not None else LISTING_UNSET,
            claimed_telegram_user_id=body.claimed_telegram_user_id,
        )
        return ListingEditResponse.from_result(result)

    async def _availability_request(
        self, request: Request, listing_id: str, body: SubmitListingRequest | None
    ) -> ListingLifecycleRequest:
        actor = trusted_actor(request.headers)
        if body is None and await request.body():
            # FastAPI treats explicit JSON null like an omitted body.
            raise RequestValidationError([])
        return {
            "actor": actor,
            "listing_id": ListingId(parse_uuid(listing_id)),
            "required_versions": self.settings.required_legal_versions,
            "claimed_telegram_user_id": body.claimed_telegram_user_id if body else None,
        }

    async def unpublish_listing(
        self,
        request: Request,
        listing_id: str,
        body: UnpublishListingRequest | None = None,
    ) -> ListingAvailabilityChangeResponse:
        command = await self._availability_request(request, listing_id, body)
        result = await self.service.unpublish_listing(
            **command, reason=body.reason if body is not None else None
        )
        return ListingAvailabilityChangeResponse.from_result(result)

    async def republish_listing(
        self,
        request: Request,
        listing_id: str,
        body: SubmitListingRequest | None = None,
    ) -> ListingAvailabilityChangeResponse:
        command = await self._availability_request(request, listing_id, body)
        result = await self.service.republish_own_listing(**command)
        return ListingAvailabilityChangeResponse.from_result(result)

    async def restrict_listing(
        self, request: Request, listing_id: str, body: ListingRestrictionRequest
    ) -> ListingAvailabilityChangeResponse:
        command = await self._availability_request(request, listing_id, body)
        result = await self.service.apply_restriction(**command, reason=body.reason)
        return ListingAvailabilityChangeResponse.from_result(result)

    async def unrestrict_listing(
        self, request: Request, listing_id: str, body: ListingRestrictionRequest
    ) -> ListingAvailabilityChangeResponse:
        command = await self._availability_request(request, listing_id, body)
        result = await self.service.lift_restriction(**command, reason=body.reason)
        return ListingAvailabilityChangeResponse.from_result(result)


def install_lifecycle_routes(
    app: FastAPI,
    settings: MarketplaceHttpSettings,
    service: ListingLifecycleService | None,
) -> None:
    if service is None:
        return
    endpoints = LifecycleEndpoints(settings, service)
    listings = "/api/v1/listings/{listing_id}"
    moderation = "/api/v1/moderation/listings/{listing_id}"
    app.patch(listings)(endpoints.edit_listing)
    app.post(f"{listings}/unpublish")(endpoints.unpublish_listing)
    app.post(f"{listings}/republish")(endpoints.republish_listing)
    app.post(f"{moderation}/restrict")(endpoints.restrict_listing)
    app.post(f"{moderation}/unrestrict")(endpoints.unrestrict_listing)
