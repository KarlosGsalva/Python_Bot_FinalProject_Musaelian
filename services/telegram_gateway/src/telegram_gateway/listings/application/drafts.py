"""Private listing draft interactions through authenticated Gateway ports."""

from collections.abc import Awaitable, Callable
from functools import partial
from uuid import UUID

from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.listings import draft_contract as dto
from telegram_gateway.listings import draft_values as wire
from telegram_gateway.listings.application.draft_operations import run_draft_operation
from telegram_gateway.listings.domain import draft_navigation as nav

Edit = dto.GatewayEditDraftRequest
View = nav.DraftView
Field = nav.DraftField
type Id = UUID | str
type Text = str | None


class ListingDraftInteractionService:
    def __init__(
        self,
        draft_port: dto.ListingDraftGatewayPort,
        *,
        submission_port: dto.ListingSubmissionGatewayPort | None = None,
    ) -> None:
        self._port = draft_port
        self._submission = submission_port
        self._detail = partial(
            nav.build_draft_detail_view, submission_enabled=submission_port is not None
        )

    async def _edit(
        self, actor: Actor, key: Id, field: Field, patch: Callable[[], Edit], cid: Text
    ) -> View:
        def prepare(selected: UUID) -> Awaitable[dto.Draft]:
            return self._port.edit_draft(actor, selected, patch(), correlation_id=cid)

        return await run_draft_operation(actor, (key, prepare), self._detail, field)

    async def open_drafts(self, actor: Actor, *, correlation_id: Text = None) -> View:
        call = partial(self._port.list_own_drafts, actor, correlation_id=correlation_id)
        return await run_draft_operation(actor, call, nav.build_draft_list_view)

    async def open_draft(
        self, actor: Actor, listing_id: Id, *, correlation_id: Text = None
    ) -> View:
        call = partial(self._port.get_own_draft, actor, correlation_id=correlation_id)
        return await run_draft_operation(actor, (listing_id, call), self._detail)

    async def create_draft(
        self, actor: Actor, title: str, *, correlation_id: Text = None
    ) -> View:
        call = partial(self._port.create_draft, actor, correlation_id=correlation_id)
        return await run_draft_operation(
            actor, lambda: call(dto.Create(title)), self._detail, "title"
        )

    async def search_cities(
        self,
        actor: Actor,
        *,
        query: str | None = None,
        country_code: str | None = "RU",
        correlation_id: Text = None,
    ) -> View:
        call = partial(self._port.list_cities, actor, correlation_id=correlation_id)
        render = partial(nav.build_city_results_view, query=query)
        return await run_draft_operation(
            actor,
            lambda: call(**wire.parse_city_filters(query, country_code)),
            render,
            "city_query",
        )

    async def update_title(
        self, actor: Actor, listing_id: Id, title: str, *, correlation_id: Text = None
    ) -> View:
        patch = partial(Edit, title=title)
        return await self._edit(actor, listing_id, "title", patch, correlation_id)

    async def update_description(
        self,
        actor: Actor,
        listing_id: Id,
        description: Text,
        *,
        correlation_id: Text = None,
    ) -> View:
        patch = partial(Edit, description=description)
        return await self._edit(actor, listing_id, "description", patch, correlation_id)

    async def update_rental_terms(
        self,
        actor: Actor,
        listing_id: Id,
        rental_terms: Text,
        *,
        correlation_id: Text = None,
    ) -> View:
        patch = partial(Edit, rental_terms=rental_terms)
        return await self._edit(
            actor, listing_id, "rental_terms", patch, correlation_id
        )

    async def update_category(
        self,
        actor: Actor,
        listing_id: Id,
        category: dto.GatewayListingCategory | None,
        *,
        correlation_id: Text = None,
    ) -> View:
        patch = partial(Edit, category=category)
        return await self._edit(actor, listing_id, "category", patch, correlation_id)

    async def update_price(
        self,
        actor: Actor,
        listing_id: Id,
        *,
        amount: str,
        currency: dto.GatewayCurrency,
        period_unit: dto.GatewayRentalPeriodUnit,
        correlation_id: Text = None,
    ) -> View:
        def patch() -> Edit:
            return Edit(price=dto.GatewayPrice(amount, currency, period_unit))

        return await self._edit(actor, listing_id, "price", patch, correlation_id)

    async def clear_price(
        self, actor: Actor, listing_id: Id, *, correlation_id: Text = None
    ) -> View:
        patch = partial(Edit, price=None)
        return await self._edit(actor, listing_id, "price", patch, correlation_id)

    async def update_location(
        self,
        actor: Actor,
        listing_id: Id,
        *,
        city_id: Id,
        latitude: Text = None,
        longitude: Text = None,
        correlation_id: Text = None,
    ) -> View:
        def patch() -> Edit:
            return Edit(location=wire.parse_location(city_id, latitude, longitude))

        return await self._edit(actor, listing_id, "location", patch, correlation_id)

    async def clear_location(
        self, actor: Actor, listing_id: Id, *, correlation_id: Text = None
    ) -> View:
        patch = partial(Edit, location=None)
        return await self._edit(actor, listing_id, "location", patch, correlation_id)

    async def update_contact_preferences(
        self,
        actor: Actor,
        listing_id: Id,
        preferences: dto.GatewayContactPreferences,
        *,
        correlation_id: Text = None,
    ) -> View:
        patch = partial(Edit, contact_preferences=preferences)
        return await self._edit(
            actor, listing_id, "contact_preferences", patch, correlation_id
        )

    async def update_photos(
        self,
        actor: Actor,
        listing_id: Id,
        photos: wire.PhotoReferences,
        *,
        correlation_id: Text = None,
    ) -> View:
        def patch() -> Edit:
            return Edit(photos=wire.parse_photos(photos))

        return await self._edit(actor, listing_id, "photos", patch, correlation_id)

    async def submit_draft(
        self, actor: Actor, listing_id: Id, *, correlation_id: Text = None
    ) -> View:
        submission, cid = self._submission, correlation_id

        async def send(selected: UUID) -> dto.GatewaySubmissionStatus:
            if submission is None:
                raise GatewayContractError(ErrorCode.UNAVAILABLE)
            return await submission.submit_draft(actor, selected, correlation_id=cid)

        view = nav.build_submission_status_view
        return await run_draft_operation(
            actor, (listing_id, send), view, submitting=True
        )
