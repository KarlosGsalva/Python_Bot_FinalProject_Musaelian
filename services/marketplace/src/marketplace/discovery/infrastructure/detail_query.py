"""One current, caller-transaction-owned snapshot for the public detail port."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from marketplace.discovery.application.detail import (
    DetailSnapshot,
    DetailUnavailableError,
)
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
    ListingLocation,
)
from marketplace.discovery.infrastructure.tables import city_catalog
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.eligibility import ListingStatus
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.submission import ModerationListing
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingContactMode,
    ListingContactPreferences,
    ListingId,
    ListingValidationError,
    SubmissionId,
)
from marketplace.listings.infrastructure.tables import listing_photos, listings

_LISTING_FIELDS = (
    "listing_id",
    "owner_user_id",
    "status",
    "title",
    "description",
    "rental_terms",
    "category",
    "price_amount",
    "price_currency",
    "price_period_unit",
    "city_id",
    "contact_mode",
    "share_telegram_username",
    "share_phone",
    "share_email",
    "content_version",
    "approved_content_version",
    "is_active",
    "is_restricted",
    "active_submission_id",
    "created_at",
    "updated_at",
)
_CITY_FIELDS = (
    "catalog_id",
    "country_code",
    "name_ru",
    "region_name",
    "city_status",
    "merged_into_city_id",
)
_PARENT_FIELDS = (*_LISTING_FIELDS, *_CITY_FIELDS, "duplicate_city_name")
_MAX_PHOTOS = 10
type _Row = Mapping[str, Any]


def _statement(listing_id: ListingId) -> sa.Select[*tuple[Any, ...]]:
    city, photo = city_catalog.c, listing_photos.c
    other = city_catalog.alias("same_name_city")
    duplicate = sa.exists().where(
        other.c.name_ru == city.name_ru, other.c.city_id != city.city_id
    )
    return (
        sa.select(
            *(listings.c[name] for name in _LISTING_FIELDS),
            city.city_id.label("catalog_id"),
            city.country_code,
            city.name_ru,
            city.region_name,
            city.status.label("city_status"),
            city.merged_into_city_id,
            duplicate.label("duplicate_city_name"),
            photo.listing_id.label("photo_listing_id"),
            photo.position,
            photo.file_id,
        )
        .select_from(
            listings.outerjoin(
                city_catalog, listings.c.city_id == city.city_id
            ).outerjoin(listing_photos, listings.c.listing_id == photo.listing_id)
        )
        .where(
            listings.c.listing_id
            == sa.bindparam("requested_id", listing_id.value, type_=sa.Uuid)
        )
        .order_by(photo.position)
        # One extra row detects corruption rather than truncating content.
        .limit(_MAX_PHOTOS + 1)
    )


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Invalid timestamp")
    return value.astimezone(UTC)


def _city(row: _Row) -> CityCatalogEntry | None:
    if type(row["duplicate_city_name"]) is not bool:
        raise ValueError("Invalid catalog ambiguity")
    if row["city_id"] is None:
        if (
            any(row[key] is not None for key in _CITY_FIELDS)
            or row["duplicate_city_name"]
        ):
            raise ValueError("Unexpected catalog data")
        return None
    if row["catalog_id"] != row["city_id"]:
        raise ValueError("Inconsistent catalog identity")
    target = row["merged_into_city_id"]
    return CityCatalogEntry(
        CityId(row["catalog_id"]),
        row["country_code"],
        row["name_ru"],
        row["region_name"],
        CityStatus(row["city_status"]),
        CityId(target) if target is not None else None,
    )


def _price(row: _Row) -> RentalPrice | None:
    amount, currency, unit = (
        row["price_amount"],
        row["price_currency"],
        row["price_period_unit"],
    )
    if amount is None and currency is None and unit is None:
        return None
    return RentalPrice(amount, Currency(currency), RentalPeriodUnit(unit))


def _photos(rows: Sequence[_Row], listing_id: ListingId) -> tuple[str, ...]:
    if len(rows) > _MAX_PHOTOS:
        raise ValueError("Too many photos")
    first = rows[0]
    parent = tuple((type(first[key]), first[key]) for key in _PARENT_FIELDS)
    photos = []
    for index, row in enumerate(rows):
        if (
            index
            and tuple((type(row[key]), row[key]) for key in _PARENT_FIELDS) != parent
        ):
            raise ValueError("Inconsistent listing rows")
        owner, position, file_id = (
            row["photo_listing_id"],
            row["position"],
            row["file_id"],
        )
        if len(rows) == 1 and owner is None and position is None and file_id is None:
            return ()
        if owner != listing_id.value or type(position) is not int or position != index:
            raise ValueError("Invalid photo association")
        photos.append(file_id)
    return tuple(photos)


def _snapshot(rows: Sequence[_Row], listing_id: ListingId) -> DetailSnapshot:
    first = rows[0]
    if first["listing_id"] != listing_id.value:
        raise ValueError("Unexpected listing")
    city = _city(first)
    category = first["category"]
    draft = ListingDraft(
        listing_id=listing_id,
        owner_user_id=UserId(first["owner_user_id"]),
        title=first["title"],
        description=first["description"],
        rental_terms=first["rental_terms"],
        category=ListingCategory(category) if category is not None else None,
        price=_price(first),
        location=ListingLocation(city.city_id) if city is not None else None,
        contact_preferences=ListingContactPreferences(
            ListingContactMode(first["contact_mode"]),
            share_telegram_username=first["share_telegram_username"],
            share_phone=first["share_phone"],
            share_email=first["share_email"],
        ),
        photos=_photos(rows, listing_id),
        created_at=_utc(first["created_at"]),
        updated_at=_utc(first["updated_at"]),
    )
    submission = first["active_submission_id"]
    listing = ModerationListing(
        draft,
        ListingStatus(first["status"]),
        first["content_version"],
        first["approved_content_version"],
        first["is_active"],
        first["is_restricted"],
        SubmissionId(submission) if submission is not None else None,
    )
    if listing.is_public_eligible and not draft.is_ready_for_submission:
        raise ValueError("Incomplete eligible listing")
    return DetailSnapshot(listing, city, first["duplicate_city_name"])


class PostgresListingDetailQuery:
    """Read from an explicit read-only READ COMMITTED transaction owned by the caller."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def fetch(self, listing_id: ListingId) -> DetailSnapshot | None:
        if not isinstance(listing_id, ListingId) or not isinstance(
            listing_id.value, UUID
        ):
            raise ListingValidationError("A validated listing ID is required")
        try:
            if not self._session.in_transaction():
                raise ValueError("An explicit transaction is required")
            result = await self._session.execute(_statement(listing_id))
            rows = result.mappings().all()
            return _snapshot(rows, listing_id) if rows else None
        except Exception:
            # Even driver exception context may contain parameters or private content.
            pass
        raise DetailUnavailableError("Listing detail unavailable")
