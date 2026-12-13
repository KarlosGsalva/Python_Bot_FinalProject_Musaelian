"""Authenticated city selection and owner-only listing draft endpoints."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from unicodedata import category

from fastapi import Request
from fastapi.exceptions import RequestValidationError

from marketplace.discovery.application.catalog import CityCatalogService
from marketplace.discovery.domain.location import (
    ListingLocation,
    LocationValidationError,
)
from marketplace.http.draft_schemas import (
    CityCatalogResponse,
    CityOptionResponse,
    ContactPreferencesResponse,
    CreateDraftRequest,
    DraftLocationResponse,
    EditDraftRequest,
    ListingDraftListResponse,
    ListingDraftResponse,
    PriceResponse,
    parse_uuid,
)
from marketplace.http.security import trusted_actor
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.authorization import (
    assert_claimed_actor,
    require_registered_user,
)
from marketplace.identity.application.ports import AuthorizationDeniedError
from marketplace.identity.domain.user import RegistrationState, registration_state
from marketplace.listings.application.drafts import ListingDraftService
from marketplace.listings.application.ports import ListingDraftUnitOfWork
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.money import RentalPrice
from marketplace.listings.domain.values import LISTING_UNSET, ListingId


def _city_query(query: str | None) -> str | None:
    if query is None:
        return None
    trimmed = query.strip()
    if not 1 <= len(trimmed) <= 100 or any(
        category(char) in {"Cc", "Zl", "Zp", "Cs"} for char in query
    ):
        raise LocationValidationError("Invalid city query")
    return trimmed


def _price(price: RentalPrice | None) -> PriceResponse | None:
    if price is None:
        return None
    return PriceResponse(
        amount=str(price.amount),
        currency=price.currency.value,
        period_unit=price.period_unit.value,
    )


def _location(location: ListingLocation | None) -> DraftLocationResponse | None:
    if location is None:
        return None
    return DraftLocationResponse(
        city_id=str(location.city_id.value), has_coordinates=location.has_coordinates
    )


def _draft_response(draft: ListingDraft) -> ListingDraftResponse:
    contact = draft.contact_preferences
    return ListingDraftResponse(
        listing_id=str(draft.listing_id.value),
        owner_user_id=str(draft.owner_user_id.value),
        status="DRAFT",
        is_public=False,
        is_ready_for_submission=draft.is_ready_for_submission,
        missing_submission_fields=list(draft.missing_submission_fields()),
        title=draft.title,
        description=draft.description,
        rental_terms=draft.rental_terms,
        category=draft.category.value if draft.category else None,
        price=_price(draft.price),
        location=_location(draft.location),
        contact_preferences=ContactPreferencesResponse(
            mode=contact.mode.value,
            share_telegram_username=contact.share_telegram_username,
            share_phone=contact.share_phone,
            share_email=contact.share_email,
        ),
        photos=list(draft.photos),
        created_at=draft.created_at.isoformat().replace("+00:00", "Z"),
        updated_at=draft.updated_at.isoformat().replace("+00:00", "Z"),
    )


@dataclass(slots=True)
class DraftEndpoints:
    settings: MarketplaceHttpSettings
    draft_service: ListingDraftService
    uow_factory: Callable[[], ListingDraftUnitOfWork]

    async def list_cities(
        self,
        request: Request,
        country_code: str | None = None,
        query: str | None = None,
    ) -> CityCatalogResponse:
        actor = trusted_actor(request.headers)
        if country_code is not None and not re.fullmatch(r"[A-Z]{2}", country_code):
            raise LocationValidationError("Invalid country code")
        query = _city_query(query)
        async with self.uow_factory() as uow:
            user = await require_registered_user(
                uow.identities, actor, reason="City selection requires registration"
            )
            state = registration_state(
                actor, user, self.settings.required_legal_versions
            )
            if state is not RegistrationState.REGISTERED_CURRENT:
                raise AuthorizationDeniedError("Current legal records are required")
            cities = await CityCatalogService(uow.cities).list_selectable_cities(
                country_code=country_code, query=query
            )
        return CityCatalogResponse(
            cities=[CityOptionResponse.from_city(city, label) for city, label in cities]
        )

    async def create_draft(
        self, request: Request, body: CreateDraftRequest
    ) -> ListingDraftResponse:
        actor = trusted_actor(request.headers)
        assert_claimed_actor(actor, body.claimed_telegram_user_id)
        contact = body.contact_preferences
        draft = await self.draft_service.create_draft(
            actor=actor,
            required_versions=self.settings.required_legal_versions,
            title=body.title,
            description=body.description,
            rental_terms=body.rental_terms,
            category=body.to_category(),
            price=body.to_price(),
            location=body.to_location(),
            contact_preferences=contact.to_preferences() if contact else None,
            photos=body.photos,
            claimed_telegram_user_id=body.claimed_telegram_user_id,
        )
        return _draft_response(draft)

    async def list_drafts(self, request: Request) -> ListingDraftListResponse:
        drafts = await self.draft_service.list_own_drafts(
            actor=trusted_actor(request.headers),
            required_versions=self.settings.required_legal_versions,
        )
        return ListingDraftListResponse(
            drafts=[_draft_response(draft) for draft in drafts]
        )

    async def get_draft(
        self, request: Request, listing_id: str
    ) -> ListingDraftResponse:
        draft = await self.draft_service.get_own_draft(
            actor=trusted_actor(request.headers),
            listing_id=ListingId(parse_uuid(listing_id)),
            required_versions=self.settings.required_legal_versions,
        )
        return _draft_response(draft)

    async def edit_draft(
        self, request: Request, listing_id: str, body: EditDraftRequest
    ) -> ListingDraftResponse:
        actor = trusted_actor(request.headers)
        assert_claimed_actor(actor, body.claimed_telegram_user_id)
        fields = body.model_fields_set - {"claimed_telegram_user_id"}
        if not fields or any(
            getattr(body, field) is None
            for field in fields & {"title", "contact_preferences", "photos"}
        ):
            raise RequestValidationError([])
        contact = body.contact_preferences
        draft = await self.draft_service.edit_draft(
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
        return _draft_response(draft)
