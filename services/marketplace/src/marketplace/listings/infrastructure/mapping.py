"""Map PostgreSQL listing and photo rows to and from validated drafts."""

from collections.abc import Iterable
from datetime import UTC
from itertools import groupby

from sqlalchemy import RowMapping

from marketplace.discovery.domain.criteria import normalize_keyword_text
from marketplace.discovery.domain.location import CityId, GeoPoint, ListingLocation
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingContactMode,
    ListingContactPreferences,
    ListingId,
)


def _price(row: RowMapping) -> RentalPrice | None:
    if row["price_amount"] is None:
        return None
    return RentalPrice(
        row["price_amount"],
        Currency(row["price_currency"]),
        RentalPeriodUnit(row["price_period_unit"]),
    )


def _location(row: RowMapping) -> ListingLocation | None:
    city_id = row["city_id"]
    if city_id is None:
        return None
    latitude, longitude = row["private_latitude"], row["private_longitude"]
    return ListingLocation(
        CityId(city_id), GeoPoint(latitude, longitude) if latitude is not None else None
    )


def restore_draft(rows: Iterable[RowMapping]) -> tuple[int, ListingDraft]:
    """Restore one draft from its nonempty, ordered group of joined rows."""
    group = iter(rows)
    row = next(group)
    first_photo = (row["file_id"],) if row["file_id"] is not None else ()
    category = row["category"]
    draft = ListingDraft(
        listing_id=ListingId(row["listing_id"]),
        owner_user_id=UserId(row["owner_user_id"]),
        title=row["title"],
        created_at=row["created_at"].astimezone(UTC),
        updated_at=row["updated_at"].astimezone(UTC),
        description=row["description"],
        rental_terms=row["rental_terms"],
        category=ListingCategory(category) if category is not None else None,
        price=_price(row),
        location=_location(row),
        contact_preferences=ListingContactPreferences(
            ListingContactMode(row["contact_mode"]),
            share_telegram_username=row["share_telegram_username"],
            share_phone=row["share_phone"],
            share_email=row["share_email"],
        ),
        photos=first_photo + tuple(photo["file_id"] for photo in group),
    )
    return row["row_version"], draft


def restore_drafts(rows: Iterable[RowMapping]) -> tuple[tuple[int, ListingDraft], ...]:
    """Restore groups in the order supplied by the listing query."""
    return tuple(
        restore_draft(group)
        for _, group in groupby(rows, key=lambda row: row["listing_id"])
    )


def listing_values(draft: ListingDraft) -> dict[str, object]:
    """Return mutable listing columns shared by inserts and updates."""
    price, location = draft.price, draft.location
    coordinates = location.coordinates if location is not None else None
    contact = draft.contact_preferences
    return {
        "title": draft.title,
        "normalized_title": normalize_keyword_text(draft.title),
        "description": draft.description,
        "normalized_description": (
            normalize_keyword_text(draft.description)
            if draft.description is not None
            else None
        ),
        "rental_terms": draft.rental_terms,
        "category": draft.category.value if draft.category is not None else None,
        "price_amount": price.amount if price is not None else None,
        "price_currency": price.currency.value if price is not None else None,
        "price_period_unit": price.period_unit.value if price is not None else None,
        "city_id": location.city_id.value if location is not None else None,
        "private_latitude": coordinates.latitude if coordinates is not None else None,
        "private_longitude": coordinates.longitude if coordinates is not None else None,
        "contact_mode": contact.mode.value,
        "share_telegram_username": contact.share_telegram_username,
        "share_phone": contact.share_phone,
        "share_email": contact.share_email,
        "updated_at": draft.updated_at,
    }


def photo_rows(draft: ListingDraft) -> list[dict[str, object]]:
    return [
        {"listing_id": draft.listing_id.value, "position": position, "file_id": file_id}
        for position, file_id in enumerate(draft.photos)
    ]
