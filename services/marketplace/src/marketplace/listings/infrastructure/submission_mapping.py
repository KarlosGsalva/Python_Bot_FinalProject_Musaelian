"""Translate moderation listing rows and immutable JSONB submission content."""

from collections.abc import Sequence
from datetime import UTC
from decimal import Decimal, InvalidOperation
from typing import cast
from uuid import UUID

from sqlalchemy import RowMapping

from marketplace.discovery.domain.location import CityId, GeoPoint, ListingLocation
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.eligibility import ListingStatus
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.submission import (
    ListingSubmission,
    ModerationListing,
    SubmissionId,
    SubmissionStatus,
    SubmittedListingContent,
)
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingContactMode,
    ListingContactPreferences,
    ListingId,
    ListingValidationError,
)
from marketplace.listings.infrastructure.mapping import restore_draft


def restore_moderation_listing(
    rows: Sequence[RowMapping],
) -> tuple[int, ModerationListing]:
    version, draft = restore_draft(rows)
    row = rows[0]
    submission_id = row["active_submission_id"]
    return version, ModerationListing(
        draft=draft,
        status=ListingStatus(row["status"]),
        content_version=row["content_version"],
        approved_content_version=row["approved_content_version"],
        is_active=row["is_active"],
        is_restricted=row["is_restricted"],
        active_submission_id=SubmissionId(submission_id) if submission_id else None,
    )


def _serialize_location(location: ListingLocation) -> dict[str, object]:
    point = location.coordinates
    return {
        "city_id": str(location.city_id.value),
        "coordinates": (
            {
                "latitude": format(point.latitude, "f"),
                "longitude": format(point.longitude, "f"),
            }
            if point is not None
            else None
        ),
    }


def serialize_submitted_content(content: SubmittedListingContent) -> dict[str, object]:
    contact = content.contact_preferences
    return {
        "title": content.title,
        "description": content.description,
        "rental_terms": content.rental_terms,
        "category": content.category.value,
        "price": {
            "amount": format(content.price.amount, "f"),
            "currency": content.price.currency.value,
            "period_unit": content.price.period_unit.value,
        },
        "location": _serialize_location(content.location),
        "contact_preferences": {
            "mode": contact.mode.value,
            "share_telegram_username": contact.share_telegram_username,
            "share_phone": contact.share_phone,
            "share_email": contact.share_email,
        },
        "photos": list(content.photos),
    }


def _fields(value: object, *keys: str) -> dict[str, object]:
    if type(value) is not dict or value.keys() != set(keys):
        raise ListingValidationError("Invalid submission snapshot fields")
    return cast("dict[str, object]", value)


def _primitive[T: (str, bool, list[object])](value: object, expected: type[T]) -> T:
    if type(value) is not expected:
        raise ListingValidationError("Invalid submission snapshot value type")
    return cast("T", value)


def _restore_price(value: object) -> RentalPrice:
    data = _fields(value, "amount", "currency", "period_unit")
    return RentalPrice(
        Decimal(_primitive(data["amount"], str)),
        Currency(_primitive(data["currency"], str)),
        RentalPeriodUnit(_primitive(data["period_unit"], str)),
    )


def _restore_location(value: object) -> ListingLocation:
    data = _fields(value, "city_id", "coordinates")
    city = CityId(UUID(_primitive(data["city_id"], str)))
    if data["coordinates"] is None:
        return ListingLocation(city)
    point = _fields(data["coordinates"], "latitude", "longitude")
    return ListingLocation(
        city,
        GeoPoint(
            Decimal(_primitive(point["latitude"], str)),
            Decimal(_primitive(point["longitude"], str)),
        ),
    )


def _restore_contact(value: object) -> ListingContactPreferences:
    data = _fields(
        value, "mode", "share_telegram_username", "share_phone", "share_email"
    )
    return ListingContactPreferences(
        ListingContactMode(_primitive(data["mode"], str)),
        share_telegram_username=_primitive(data["share_telegram_username"], bool),
        share_phone=_primitive(data["share_phone"], bool),
        share_email=_primitive(data["share_email"], bool),
    )


def restore_submitted_content(value: object) -> SubmittedListingContent:
    data = _fields(
        value,
        "title",
        "description",
        "rental_terms",
        "category",
        "price",
        "location",
        "contact_preferences",
        "photos",
    )
    try:
        return SubmittedListingContent(
            title=_primitive(data["title"], str),
            description=_primitive(data["description"], str),
            rental_terms=_primitive(data["rental_terms"], str),
            category=ListingCategory(_primitive(data["category"], str)),
            price=_restore_price(data["price"]),
            location=_restore_location(data["location"]),
            contact_preferences=_restore_contact(data["contact_preferences"]),
            photos=tuple(
                _primitive(photo, str) for photo in _primitive(data["photos"], list)
            ),
        )
    except (InvalidOperation, ValueError) as error:
        if type(error) in (InvalidOperation, ValueError):
            raise ListingValidationError("Invalid submission snapshot value") from None
        raise


def restore_submission(row: RowMapping) -> ListingSubmission:
    return ListingSubmission(
        submission_id=SubmissionId(row["submission_id"]),
        listing_id=ListingId(row["listing_id"]),
        owner_user_id=UserId(row["owner_user_id"]),
        content_version=row["content_version"],
        content=restore_submitted_content(row["content_snapshot"]),
        status=SubmissionStatus(row["status"]),
        submitted_at=row["submitted_at"].astimezone(UTC),
    )
