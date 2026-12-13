"""Gateway listing draft wire DTOs and authenticated ports."""

from dataclasses import dataclass, field, fields
from enum import Enum
from types import UnionType
from typing import Protocol, cast
from uuid import UUID

from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.profile_contract import GATEWAY_UNSET, GatewayUnset
from telegram_gateway.listings import draft_values as values

GatewayContactMode = values.GatewayContactMode
GatewayContactPreferences = values.GatewayContactPreferences
GatewayCoordinates = values.GatewayCoordinates
GatewayCurrency = values.GatewayCurrency
GatewayListingCategory = values.GatewayListingCategory
GatewayLocationInput = values.GatewayLocationInput
GatewayPrice = values.GatewayPrice
GatewayRentalPeriodUnit = values.GatewayRentalPeriodUnit


class GatewaySubmissionState(Enum):
    PENDING_MODERATION = "PENDING_MODERATION"
    REJECTED = "REJECTED"
    APPROVED = "APPROVED"


@dataclass(frozen=True, slots=True)
class GatewayCityOption:
    city_id: UUID
    country_code: str
    name_ru: str
    region_name: str
    label: str


@dataclass(frozen=True, slots=True)
class GatewayDraftLocation:
    city_id: UUID
    has_coordinates: bool


@dataclass(frozen=True, slots=True)
class GatewayListingDraft:
    listing_id: UUID
    owner_user_id: UUID
    title: str
    is_public: bool = False
    is_ready_for_submission: bool = False
    missing_submission_fields: tuple[str, ...] = ()
    description: str | None = None
    rental_terms: str | None = None
    category: GatewayListingCategory | None = None
    price: GatewayPrice | None = None
    location: GatewayDraftLocation | None = None
    contact_preferences: GatewayContactPreferences = GatewayContactPreferences()
    photos: tuple[str, ...] = ()


def is_private_draft(draft: object) -> bool:
    if not isinstance(draft, GatewayListingDraft) or draft.is_public is not False:
        return False
    location = draft.location
    return (
        isinstance(draft.listing_id, UUID)
        and isinstance(draft.owner_user_id, UUID)
        and isinstance(draft.title, str)
        and isinstance(draft.is_ready_for_submission, bool)
        and isinstance(draft.missing_submission_fields, tuple)
        and all(isinstance(name, str) for name in draft.missing_submission_fields)
        and (
            location is None
            or (
                isinstance(location, GatewayDraftLocation)
                and isinstance(location.city_id, UUID)
                and isinstance(location.has_coordinates, bool)
            )
        )
    )


def _validate_request(
    request: GatewayCreateDraftRequest | GatewayEditDraftRequest,
) -> None:
    present = False
    for descriptor in fields(request):
        value = getattr(request, descriptor.name)
        if value is GATEWAY_UNSET and isinstance(request, GatewayEditDraftRequest):
            continue
        present = True
        if descriptor.name == "photos":
            valid = isinstance(value, tuple) and all(
                isinstance(item, str) for item in value
            )
        elif descriptor.name == "title":
            valid = isinstance(value, str) and bool(value.strip())
        else:
            valid = isinstance(value, cast("type | UnionType", descriptor.type))
        if not valid:
            raise ValueError(f"Invalid draft field: {descriptor.name}")
    if not present:
        raise ValueError("Expected at least one draft edit")


@dataclass(frozen=True, slots=True)
class GatewayCreateDraftRequest:
    title: str
    description: str | None = None
    rental_terms: str | None = None
    category: GatewayListingCategory | None = None
    price: GatewayPrice | None = None
    location: GatewayLocationInput | None = field(default=None, repr=False)
    contact_preferences: GatewayContactPreferences | None = None
    photos: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _validate_request(self)


@dataclass(frozen=True, slots=True)
class GatewayEditDraftRequest:
    title: str | GatewayUnset = GATEWAY_UNSET
    description: str | None | GatewayUnset = GATEWAY_UNSET
    rental_terms: str | None | GatewayUnset = GATEWAY_UNSET
    category: GatewayListingCategory | None | GatewayUnset = GATEWAY_UNSET
    price: GatewayPrice | None | GatewayUnset = GATEWAY_UNSET
    location: GatewayLocationInput | None | GatewayUnset = field(
        default=GATEWAY_UNSET, repr=False
    )
    contact_preferences: GatewayContactPreferences | GatewayUnset = GATEWAY_UNSET
    photos: tuple[str, ...] | GatewayUnset = GATEWAY_UNSET

    def __post_init__(self) -> None:
        _validate_request(self)


@dataclass(frozen=True, slots=True)
class GatewaySubmissionStatus:
    listing_id: UUID
    state: GatewaySubmissionState
    is_public: bool = False
    rejection_reason: str | None = field(default=None, repr=False)


type Text = str | None
Create = GatewayCreateDraftRequest
Edit = GatewayEditDraftRequest
Draft = GatewayListingDraft
City = GatewayCityOption
Status = GatewaySubmissionStatus


class ListingDraftGatewayPort(Protocol):
    """Raise GatewayContractError for unsuccessful draft and catalog operations."""

    async def list_cities(
        self,
        actor: Actor,
        *,
        country_code: Text = None,
        query: Text = None,
        correlation_id: Text = None,
    ) -> tuple[City, ...]: ...

    async def create_draft(
        self, actor: Actor, request: Create, *, correlation_id: Text = None
    ) -> Draft: ...

    async def list_own_drafts(
        self, actor: Actor, *, correlation_id: Text = None
    ) -> tuple[Draft, ...]: ...

    async def get_own_draft(
        self, actor: Actor, listing_id: UUID, *, correlation_id: Text = None
    ) -> Draft: ...

    async def edit_draft(
        self,
        actor: Actor,
        listing_id: UUID,
        request: Edit,
        *,
        correlation_id: Text = None,
    ) -> Draft: ...


class ListingSubmissionGatewayPort(Protocol):
    """Raise GatewayContractError for unsuccessful submissions."""

    async def submit_draft(
        self, actor: Actor, listing_id: UUID, *, correlation_id: Text = None
    ) -> Status: ...
