"""Validation at the immutable submitted-content boundary."""

from dataclasses import replace
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest

from marketplace.discovery.domain.location import CityId, ListingLocation
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.submission import SubmittedListingContent
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingContactPreferences,
    ListingValidationError,
)

CONTENT = SubmittedListingContent(
    title="Camera kit",
    description="Camera and lens kit",
    rental_terms="Pickup at noon",
    category=ListingCategory.PHOTO_VIDEO,
    price=RentalPrice(Decimal("25.10"), Currency.EUR, RentalPeriodUnit.DAY),
    location=ListingLocation(CityId(UUID(int=100))),
    contact_preferences=ListingContactPreferences(),
    photos=("a", "b"),
)


def test_submission_content_normalizes_direct_construction() -> None:
    normalized = replace(
        CONTENT,
        title=" Camera kit ",
        description=" Camera and lens\r\nkit ",
        rental_terms=" Pickup at noon\rReturn at six ",
        photos=["b", "a"],
    )
    assert normalized.title == "Camera kit"
    assert normalized.description == "Camera and lens\nkit"
    assert normalized.rental_terms == "Pickup at noon\nReturn at six"
    assert normalized.photos == ("b", "a")


@pytest.mark.parametrize(
    "change",
    [
        {"title": "a"},
        {"description": None},
        {"rental_terms": " "},
        {"photos": ("a", "a")},
        {"category": "PHOTO_VIDEO"},
        {"price": "25.10"},
        {"location": None},
        {"contact_preferences": {}},
    ],
)
def test_submission_content_rejects_invalid_fields(change: dict[str, Any]) -> None:
    with pytest.raises(ListingValidationError):
        replace(CONTENT, **change)
