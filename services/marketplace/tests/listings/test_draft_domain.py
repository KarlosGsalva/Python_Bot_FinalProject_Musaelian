import ast
from collections.abc import Callable, Collection
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from sys import stdlib_module_names
from typing import cast
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest

from marketplace.discovery.domain.location import CityId, GeoPoint, ListingLocation
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.values import (
    LISTING_UNSET,
    ListingCategory,
    ListingContactMode,
    ListingContactPreferences,
    ListingId,
    ListingUnset,
    ListingValidationError,
    normalize_description,
    normalize_photos,
    normalize_rental_terms,
    normalize_title,
)

NOW = datetime(2026, 12, 13, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)
PRICE = RentalPrice(Decimal("0"), Currency.RUB, RentalPeriodUnit.DAY)
POINT = GeoPoint(Decimal("52.339321"), Decimal("35.351123"))
LOCATION = ListingLocation(CityId(UUID(int=3)), POINT)
MISSING = ("description", "rental_terms", "category", "price", "location")


@pytest.fixture
def draft() -> ListingDraft:
    return ListingDraft(ListingId(UUID(int=1)), UserId(UUID(int=2)), "Saw", NOW, NOW)


@pytest.mark.parametrize(
    ("normalize", "minimum", "maximum"),
    [
        (normalize_title, 3, 120),
        (normalize_description, 10, 4000),
        (normalize_rental_terms, 1, 2000),
    ],
)
def test_text_limits_apply_after_trimming(
    normalize: Callable[[str], str], minimum: int, maximum: int
) -> None:
    for size in (minimum, maximum):
        assert normalize("  " + "я" * size + "  ") == "я" * size
    for size in (minimum - 1, maximum + 1):
        with pytest.raises(ListingValidationError):
            normalize(" " + "x" * size + " ")
    with pytest.raises(ListingValidationError):
        normalize(cast(str, 12))


@pytest.mark.parametrize(
    "character", ["\r", "\n", "\t", "\0", "\x7f", "\x85", "\u2028", "\u2029", "\ud800"]
)
def test_title_rejects_forbidden_characters_even_at_edges(character: str) -> None:
    with pytest.raises(ListingValidationError):
        normalize_title(character + "Power drill")


@pytest.mark.parametrize("normalize", [normalize_description, normalize_rental_terms])
def test_multiline_text_normalizes_newlines_and_preserves_internal_tabs(
    normalize: Callable[[str], str],
) -> None:
    assert (
        normalize("\r\n First\r\nSecond\rThird\tline\n\t")
        == "First\nSecond\nThird\tline"
    )


@pytest.mark.parametrize("normalize", [normalize_description, normalize_rental_terms])
@pytest.mark.parametrize(
    "character", ["\0", "\v", "\x7f", "\x85", "\u2028", "\u2029", "\udfff"]
)
def test_multiline_text_rejects_other_forbidden_characters(
    normalize: Callable[[str], str], character: str
) -> None:
    with pytest.raises(ListingValidationError):
        normalize("Sufficiently long text" + character)


def test_categories_and_contact_modes_have_approved_values() -> None:
    assert {member.name: member.value for member in ListingCategory} == {
        "TOOLS": "TOOLS",
        "ELECTRONICS": "ELECTRONICS",
        "SPORTS_OUTDOOR": "SPORTS_OUTDOOR",
        "HOME_APPLIANCES": "HOME_APPLIANCES",
        "EVENTS_PARTY": "EVENTS_PARTY",
        "KIDS_BABY": "KIDS_BABY",
        "PHOTO_VIDEO": "PHOTO_VIDEO",
        "MUSIC_AUDIO": "MUSIC_AUDIO",
        "TRANSPORT_ACCESSORIES": "TRANSPORT_ACCESSORIES",
        "OTHER": "OTHER",
    }
    assert {mode.value for mode in ListingContactMode} == {
        "IN_BOT_ONLY",
        "IN_BOT_AND_DIRECT",
    }
    assert LISTING_UNSET is ListingUnset.VALUE


@pytest.mark.parametrize(
    "flag", ["share_telegram_username", "share_phone", "share_email"]
)
def test_direct_contact_requires_at_least_one_explicit_boolean_flag(flag: str) -> None:
    defaults = ListingContactPreferences()
    assert defaults.mode is ListingContactMode.IN_BOT_ONLY
    assert (
        defaults.share_telegram_username,
        defaults.share_phone,
        defaults.share_email,
    ) == (False, False, False)
    direct = ListingContactPreferences(
        ListingContactMode.IN_BOT_AND_DIRECT, **{flag: True}
    )
    assert getattr(direct, flag) is True
    with pytest.raises(ListingValidationError):
        ListingContactPreferences(
            ListingContactMode.IN_BOT_AND_DIRECT, **{flag: cast(bool, 1)}
        )
    with pytest.raises(ListingValidationError):
        ListingContactPreferences(ListingContactMode.IN_BOT_ONLY, **{flag: True})


def test_invalid_contact_mode_and_direct_mode_without_flags_are_rejected() -> None:
    with pytest.raises(ListingValidationError):
        ListingContactPreferences(cast(ListingContactMode, "IN_BOT_ONLY"))
    with pytest.raises(ListingValidationError):
        ListingContactPreferences(ListingContactMode.IN_BOT_AND_DIRECT)


def test_photos_allow_zero_and_ten_preserving_order_and_ascii_boundaries() -> None:
    assert normalize_photos([]) == ()
    photos = ["~", "!" * 256, *map(str, range(8))]
    assert normalize_photos(photos) == tuple(photos)


@pytest.mark.parametrize(
    "invalid",
    [
        "file",
        b"file",
        None,
        iter(("file",)),
        tuple(map(str, range(11))),
        ("",),
        ("x" * 257,),
        ("x y",),
        ("x\t",),
        ("x\n",),
        ("\x7f",),
        ("Ф",),
        ("\ud800",),
        (123,),
        ("same", "same"),
    ],
)
def test_invalid_photo_collections_and_ids_are_rejected(invalid: object) -> None:
    with pytest.raises(ListingValidationError):
        normalize_photos(cast(Collection[str], invalid))


def test_listing_id_requires_uuid() -> None:
    with pytest.raises(ListingValidationError):
        ListingId(cast(UUID, "00000000-0000-0000-0000-000000000001"))


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("listing_id", UUID(int=1)),
        ("owner_user_id", UUID(int=2)),
        ("category", "TOOLS"),
        ("price", Decimal("10")),
        ("location", LOCATION.city_id),
        ("contact_preferences", {}),
        ("created_at", NOW.replace(tzinfo=None)),
        ("updated_at", NOW.replace(tzinfo=timezone(timedelta(hours=1)))),
        ("updated_at", NOW.replace(tzinfo=ZoneInfo("UTC"))),
        ("updated_at", NOW.isoformat()),
        ("updated_at", NOW - timedelta(seconds=1)),
    ],
)
def test_draft_rejects_invalid_fields(
    draft: ListingDraft, field: str, invalid: object
) -> None:
    with pytest.raises(ListingValidationError):
        replace(draft, **{field: invalid})


def test_draft_normalizes_content_and_becomes_ready_without_becoming_public(
    draft: ListingDraft,
) -> None:
    assert draft.is_public is False
    assert draft.missing_submission_fields() == MISSING
    assert not draft.is_ready_for_submission
    partial = draft.with_updates(
        updated_at=NOW,
        title="  Power saw  ",
        description="  Steel saw\r\nwith case ",
        rental_terms=" Deposit required\rPickup only  ",
        category=ListingCategory.TOOLS,
        photos=["second", "first"],
    )
    assert partial.title == "Power saw"
    assert partial.description == "Steel saw\nwith case"
    assert partial.rental_terms == "Deposit required\nPickup only"
    assert partial.photos == ("second", "first")
    assert partial.missing_submission_fields() == ("price", "location")
    preferences = ListingContactPreferences(
        ListingContactMode.IN_BOT_AND_DIRECT, share_email=True
    )
    ready = partial.with_updates(
        updated_at=LATER,
        price=PRICE,
        location=LOCATION,
        contact_preferences=preferences,
    )
    assert ready.missing_submission_fields() == ()
    assert ready.is_ready_for_submission
    assert ready.is_public is False
    assert ready.contact_preferences is preferences
    assert ready.listing_id is draft.listing_id
    assert ready.owner_user_id is draft.owner_user_id
    assert ready.created_at == NOW
    assert ready.updated_at == LATER
    assert "coordinates" not in repr(ready)
    assert str(POINT.latitude) not in repr(ready)
    assert str(POINT.longitude) not in repr(ready)
    cleared = ready.with_updates(
        updated_at=LATER,
        description=None,
        rental_terms=None,
        category=None,
        price=None,
        location=None,
    )
    assert cleared.missing_submission_fields() == MISSING
    assert not cleared.is_ready_for_submission
    assert cleared.title == ready.title
    assert cleared.photos == ready.photos
    assert cleared.contact_preferences is ready.contact_preferences
    assert ready.is_ready_for_submission


@pytest.mark.parametrize("field", ["title", "contact_preferences", "photos"])
def test_required_fields_cannot_be_cleared(draft: ListingDraft, field: str) -> None:
    with pytest.raises(ListingValidationError):
        cast(Callable[..., ListingDraft], draft.with_updates)(
            updated_at=LATER, **{field: None}
        )
    assert draft.title == "Saw"
    assert draft.contact_preferences == ListingContactPreferences()
    assert draft.photos == ()
    assert draft.updated_at == NOW


def test_invalid_update_keeps_original_immutable_and_requires_monotonic_time(
    draft: ListingDraft,
) -> None:
    newer = draft.with_updates(updated_at=LATER)
    assert newer == replace(draft, updated_at=LATER)
    assert newer is not draft
    with pytest.raises(ListingValidationError):
        newer.with_updates(updated_at=NOW, title="New title")
    with pytest.raises(ListingValidationError):
        newer.with_updates(updated_at=LATER, title="New title", description="short")
    with pytest.raises(ListingValidationError):
        newer.with_updates(updated_at=LATER.replace(tzinfo=None))
    with pytest.raises(FrozenInstanceError):
        newer.title = "New title"  # ty: ignore[invalid-assignment]
    assert newer.title == "Saw"
    assert newer.description is None
    assert newer.updated_at == LATER


def test_listing_core_imports_only_stdlib_and_allowed_marketplace_core() -> None:
    source = Path(__file__).resolve().parents[2] / "src"
    listing_packages = (
        "marketplace.listings.domain",
        "marketplace.listings.application",
    )
    allowed = (
        *listing_packages,
        "marketplace.identity.domain",
        "marketplace.identity.application",
        "marketplace.discovery.domain",
        "marketplace.discovery.application",
    )
    for package in listing_packages:
        paths = tuple(source.joinpath(*package.split(".")).rglob("*.py"))
        assert paths, package
        for path in paths:
            for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    assert node.level == 0, path
                    assert all(
                        not alias.name.startswith("_") for alias in node.names
                    ), path
                    modules = [node.module or ""]
                else:
                    continue
                for module in modules:
                    assert module.split(".")[0] in stdlib_module_names or any(
                        module == prefix or module.startswith(f"{prefix}.")
                        for prefix in allowed
                    ), (path, module)
                    if package.endswith(".domain"):
                        assert ".application" not in module, (path, module)
