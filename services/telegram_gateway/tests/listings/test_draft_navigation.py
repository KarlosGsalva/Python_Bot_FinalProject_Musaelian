"""LST-10a private draft wire contracts, value parsers, and Russian navigation."""

import ast
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import FrozenInstanceError, fields, replace
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest

from telegram_gateway.identity.contract import (
    GatewayContractErrorCode as ErrorCode,
)
from telegram_gateway.identity.domain.navigation import build_error_view
from telegram_gateway.identity.profile_contract import GATEWAY_UNSET
from telegram_gateway.listings import draft_contract as dto
from telegram_gateway.listings import draft_values as wire
from telegram_gateway.listings.domain import draft_navigation as nav

LISTING = UUID(int=1)
OWNER = UUID(int=2)
CITY_ID = UUID(int=3)
CITY = dto.GatewayCityOption(CITY_ID, "RU", "Москва", "Москва", "Москва")
DRAFT = dto.GatewayListingDraft(LISTING, OWNER, "Дрель")
CATEGORY = dto.GatewayListingCategory.TOOLS
CURRENCY = dto.GatewayCurrency.RUB
PERIOD = dto.GatewayRentalPeriodUnit.DAY
CONTACT = dto.GatewayContactPreferences()
FIELDS = ("description", "rental_terms", "category", "price", "location")
READY = replace(
    DRAFT,
    is_ready_for_submission=True,
    description="Дрель с набором свёрл.",
    rental_terms="Самовывоз",
    category=CATEGORY,
    price=dto.GatewayPrice("12,30", CURRENCY, PERIOD),
    location=dto.GatewayDraftLocation(CITY_ID, True),
    photos=("opaque-id",),
)


def assert_russian(message: str) -> None:
    assert re.search(r"[А-Яа-яЁё]", message)
    assert not re.search(r"[A-Za-z_<>]", message)


def assert_error(view: nav.DraftView, code: ErrorCode, listing: UUID | None) -> None:
    assert view.screen is nav.DraftScreen.ERROR
    assert view.error_code is code
    assert view.selected_listing_id == listing
    assert view.draft is view.submission is None
    assert_russian(view.message)


def assert_correction(view: nav.DraftView, field: str, listing: UUID | None) -> None:
    assert view.screen is nav.DraftScreen.FIELD_CORRECTION
    assert view.invalid_field == field
    assert view.selected_listing_id == listing
    back = nav.DraftAction.BACK_TO_DRAFT if listing else nav.DraftAction.BACK_TO_DRAFTS
    assert back in view.options
    assert_russian(view.message)


def test_listing_core_imports_with_standard_library_and_gateway_only() -> None:
    src = Path(__file__).resolve().parents[2] / "src"
    names = (
        "telegram_gateway.listings.draft_values",
        "telegram_gateway.listings.draft_contract",
        "telegram_gateway.listings.draft_labels",
        "telegram_gateway.listings.domain.draft_navigation",
        "telegram_gateway.listings.application.draft_operations",
        "telegram_gateway.listings.application.drafts",
    )
    subprocess.run(
        [sys.executable, "-E", "-B", "-S", "-c", f"import {', '.join(names)}"],
        cwd=src,
        check=True,
    )
    listings = src / "telegram_gateway/listings"
    http_adapters = {
        "infrastructure/draft_client.py",
        "infrastructure/lifecycle_client.py",
        "infrastructure/lifecycle_transport.py",
        "infrastructure/moderation_client.py",
        "infrastructure/submission_client.py",
    }
    for path in listings.rglob("*.py"):
        forbidden = {"aiogram", "redis", "marketplace"}
        if path.relative_to(listings).as_posix() not in http_adapters:
            forbidden.add("httpx")
        for node in ast.walk(ast.parse(path.read_bytes())):
            if isinstance(node, ast.Import | ast.ImportFrom):
                imports = [alias.name for alias in node.names]
                if isinstance(node, ast.ImportFrom) and node.module:
                    imports.append(node.module)
                for name in imports:
                    assert not forbidden.intersection(name.split(".")), path


def test_closed_wire_enums_and_russian_label_coverage() -> None:
    assert {item.value for item in dto.GatewayListingCategory} == {
        "TOOLS",
        "ELECTRONICS",
        "SPORTS_OUTDOOR",
        "HOME_APPLIANCES",
        "EVENTS_PARTY",
        "KIDS_BABY",
        "PHOTO_VIDEO",
        "MUSIC_AUDIO",
        "TRANSPORT_ACCESSORIES",
        "OTHER",
    }
    assert {item.value for item in dto.GatewayCurrency} == {"RUB", "USD", "EUR"}
    assert {item.value for item in dto.GatewayRentalPeriodUnit} == {
        "HOUR",
        "DAY",
        "WEEK",
        "MONTH",
    }
    assert {item.value for item in dto.GatewayContactMode} == {
        "IN_BOT_ONLY",
        "IN_BOT_AND_DIRECT",
    }
    assert {item.value for item in dto.GatewaySubmissionState} == {
        "PENDING_MODERATION",
        "REJECTED",
        "APPROVED",
    }
    for labels, keys in (
        (nav.CATEGORY_LABELS, dto.GatewayListingCategory),
        (nav.CURRENCY_LABELS, dto.GatewayCurrency),
        (nav.PERIOD_UNIT_LABELS, dto.GatewayRentalPeriodUnit),
        (nav.CONTACT_MODE_LABELS, dto.GatewayContactMode),
        (nav.SUBMISSION_FIELD_LABELS, FIELDS),
    ):
        assert set(labels) == set(keys)
        for label in labels.values():
            assert_russian(label)
    for action in nav.DraftAction:
        assert_russian(action.value)


@pytest.mark.parametrize(
    ("value", "normalized"),
    [
        ("0", "0"),
        ("0,00", "0.00"),
        ("25.010", "25.010"),
        ("-.5", "-.5"),
        ("+4.", "+4."),
        ("99999999999999999999999.000", "99999999999999999999999.000"),
    ],
)
def test_exact_decimal_wire_values(value: str, normalized: str) -> None:
    assert dto.GatewayPrice(value, CURRENCY, PERIOD).amount == normalized
    coordinates = dto.GatewayCoordinates(value, "-123.123456")
    assert coordinates.latitude == normalized
    assert coordinates.longitude == "-123.123456"


@pytest.mark.parametrize(
    "value",
    [
        0.1,
        True,
        3,
        "",
        " ",
        "1e2",
        "NaN",
        "inf",
        "1_0",
        "100 руб.",
        "1,2.3",
        "1,,2",
        "１２",
        " 12",
        "1\n",
    ],
)
def test_non_decimal_wire_values(value: object) -> None:
    with pytest.raises(ValueError):
        dto.GatewayPrice(cast("str", value), CURRENCY, PERIOD)
    for latitude, longitude in ((value, "0"), ("0", value)):
        with pytest.raises(ValueError) as caught:
            dto.GatewayCoordinates(cast("str", latitude), cast("str", longitude))
        assert not any(
            token in str(caught.value) for token in ("latitude=", "longitude=")
        )


def test_wire_parsers_for_uuid_location_photos_and_city_filters() -> None:
    assert wire.parse_uuid(CITY_ID) == CITY_ID
    assert wire.parse_uuid(str(CITY_ID)) == CITY_ID
    assert wire.parse_uuid(CITY_ID.hex) == CITY_ID
    for bad_id in ("bad", 101, f"{{{CITY_ID}}}"):
        with pytest.raises(ValueError):
            wire.parse_uuid(cast("str", bad_id))

    city_only = wire.parse_location(str(CITY_ID), None, None)
    assert city_only == dto.GatewayLocationInput(CITY_ID, None)
    with_coords = wire.parse_location(CITY_ID, "0", "45,123456")
    assert with_coords.city_id == CITY_ID
    assert with_coords.coordinates == dto.GatewayCoordinates("0", "45.123456")
    for pair in (("0", None), (None, "0")):
        with pytest.raises(ValueError):
            wire.parse_location(CITY_ID, *pair)

    assert wire.parse_photos(["a", "b"]) == ("a", "b")
    for bad_photos in ("file_id", b"file_id", iter(("a",))):
        with pytest.raises(ValueError):
            wire.parse_photos(cast("list[str]", bad_photos))

    assert wire.parse_city_filters("Мос", "RU") == {
        "query": "Мос",
        "country_code": "RU",
    }
    assert wire.parse_city_filters(None, None) == {"query": None, "country_code": None}
    for bad_args in ((42, "RU"), ("Мос", True)):
        with pytest.raises(ValueError):
            wire.parse_city_filters(
                cast("str | None", bad_args[0]),
                cast("str | None", bad_args[1]),
            )


def test_coordinate_privacy_and_all_dtos_are_frozen_and_slotted() -> None:
    coordinates = dto.GatewayCoordinates("45.123456", "-12.345678")
    location = dto.GatewayLocationInput(CITY_ID, coordinates)
    create = dto.GatewayCreateDraftRequest("Дрель", location=location)
    edit = dto.GatewayEditDraftRequest(location=location)
    for item in (coordinates, location, create, edit):
        assert "45.123456" not in repr(item)
        assert "-12.345678" not in repr(item)
    assert not fields(coordinates)[0].repr
    assert not fields(coordinates)[1].repr
    assert not fields(location)[1].repr
    assert not hasattr(READY.location, "coordinates")
    status = dto.GatewaySubmissionStatus(LISTING, dto.GatewaySubmissionState.APPROVED)
    for item in (
        CITY,
        READY.price,
        READY.location,
        CONTACT,
        READY,
        status,
        coordinates,
        location,
        create,
        edit,
        nav.build_draft_detail_view(DRAFT),
    ):
        assert not hasattr(item, "__dict__")
        with pytest.raises(FrozenInstanceError):
            setattr(item, fields(item)[0].name, None)


def test_request_defaults_omission_and_explicit_null() -> None:
    create = dto.GatewayCreateDraftRequest("X")
    assert create.title == "X"
    assert create.photos == ()
    assert create.contact_preferences is None
    patch = dto.GatewayEditDraftRequest(**cast("dict[str, Any]", dict.fromkeys(FIELDS)))
    for name in FIELDS:
        assert getattr(patch, name) is None
    for name in ("title", "contact_preferences", "photos"):
        assert getattr(patch, name) is GATEWAY_UNSET
        with pytest.raises(ValueError):
            dto.GatewayEditDraftRequest(**cast("dict[str, Any]", {name: None}))
    with pytest.raises(ValueError):
        dto.GatewayEditDraftRequest()
    assert dto.GatewayEditDraftRequest(photos=()).photos == ()
    assert not CONTACT.share_telegram_username and not CONTACT.share_phone
    assert (
        not CONTACT.share_email and CONTACT.mode is dto.GatewayContactMode.IN_BOT_ONLY
    )
    assert dto.GatewayContactPreferences(share_phone=True).share_phone
    assert dto.GatewayContactPreferences(dto.GatewayContactMode.IN_BOT_AND_DIRECT)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("title", " "),
        ("title", 42),
        ("description", 42),
        ("rental_terms", True),
        ("category", "TOOLS"),
        ("price", "1"),
        ("location", CITY_ID),
        ("contact_preferences", {}),
        ("photos", "file_id"),
        ("photos", ["id"]),
        ("photos", (True,)),
    ],
)
def test_requests_reject_bad_wire_types(field: str, value: object) -> None:
    data: dict[str, Any] = {"title": "Дрель", field: value}
    patch: dict[str, Any] = {field: value}
    with pytest.raises(ValueError):
        dto.GatewayCreateDraftRequest(**data)
    with pytest.raises(ValueError):
        dto.GatewayEditDraftRequest(**patch)


@pytest.mark.parametrize(
    ("factory", "args"),
    [
        (dto.GatewayPrice, ("1", "RUB", PERIOD)),
        (dto.GatewayPrice, ("1", CURRENCY, "DAY")),
        (dto.GatewayLocationInput, (str(CITY_ID),)),
        (dto.GatewayLocationInput, (CITY_ID, ("1", "0"))),
        (dto.GatewayContactPreferences, ("IN_BOT_ONLY",)),
        (dto.GatewayContactPreferences, (dto.GatewayContactMode.IN_BOT_ONLY, 1)),
    ],
)
def test_nested_input_types(
    factory: Callable[..., object], args: tuple[object, ...]
) -> None:
    with pytest.raises(ValueError):
        factory(*args)


def test_draft_list_and_detail_are_private() -> None:
    empty = nav.build_draft_list_view(())
    listed = nav.build_draft_list_view((DRAFT, READY))
    assert empty.screen is listed.screen is nav.DraftScreen.DRAFT_LIST
    assert empty.drafts == () and listed.drafts == (DRAFT, READY)
    assert empty.message != listed.message
    for view in (empty, listed):
        assert_russian(view.message)
        assert nav.DraftAction.CREATE_DRAFT in view.options
    draft = replace(DRAFT, missing_submission_fields=(*FIELDS, "internal_flag"))
    incomplete = nav.build_draft_detail_view(draft, submission_enabled=True)
    ready = nav.build_draft_detail_view(
        READY,
        notice="Изменения сохранены.",
        submission_enabled=True,
    )
    clear_actions = {
        nav.DraftAction.CLEAR_DESCRIPTION,
        nav.DraftAction.CLEAR_RENTAL_TERMS,
        nav.DraftAction.CLEAR_CATEGORY,
        nav.DraftAction.CLEAR_PRICE,
        nav.DraftAction.CLEAR_LOCATION,
        nav.DraftAction.CLEAR_PHOTOS,
    }
    assert not clear_actions.intersection(incomplete.options)
    assert clear_actions <= set(ready.options)
    assert nav.DraftAction.SUBMIT_FOR_MODERATION not in incomplete.options
    assert (
        nav.DraftAction.SUBMIT_FOR_MODERATION
        not in nav.build_draft_detail_view(READY).options
    )
    assert nav.DraftAction.SUBMIT_FOR_MODERATION in ready.options
    assert all(
        label in incomplete.message for label in nav.SUBMISSION_FIELD_LABELS.values()
    )
    assert "Изменения сохранены." in ready.message
    for view in (incomplete, ready, nav.build_draft_detail_view(DRAFT)):
        assert "публич" in view.message.lower()
        assert_russian(view.message)
        assert view.selected_listing_id == LISTING
        assert view.screen is nav.DraftScreen.DRAFT_DETAIL


@pytest.mark.parametrize("bad", [object(), replace(DRAFT, is_public=True)])
def test_bad_draft_response_never_reaches_a_view(bad: object) -> None:
    assert_error(
        nav.build_draft_detail_view(cast("dto.GatewayListingDraft", bad)),
        ErrorCode.INVALID_RESPONSE,
        None,
    )
    assert_error(
        nav.build_draft_list_view((DRAFT, cast("dto.GatewayListingDraft", bad))),
        ErrorCode.INVALID_RESPONSE,
        None,
    )


def test_draft_location_response_cannot_carry_private_coordinates() -> None:
    requested = dto.GatewayLocationInput(
        CITY_ID, dto.GatewayCoordinates("45.123456", "0")
    )
    malformed = replace(DRAFT, location=cast("dto.GatewayDraftLocation", requested))
    assert_error(
        nav.build_draft_detail_view(malformed), ErrorCode.INVALID_RESPONSE, None
    )
    assert_error(
        nav.build_draft_list_view((malformed,)), ErrorCode.INVALID_RESPONSE, None
    )


def test_city_results_are_curated_and_query_is_never_echoed() -> None:
    empty = nav.build_city_results_view((), query="<input_name>")
    results = nav.build_city_results_view((CITY,))
    assert empty.screen is results.screen is nav.DraftScreen.CITY_RESULTS
    assert empty.cities == () and results.cities == (CITY,)
    assert empty.message != results.message
    assert_russian(empty.message)
    assert_russian(results.message)
    assert_russian(nav.build_city_results_view(()).message)
    bad = cast("dto.GatewayCityOption", "Москва")
    assert_error(nav.build_city_results_view((bad,)), ErrorCode.INVALID_RESPONSE, None)


@pytest.mark.parametrize("state", list(dto.GatewaySubmissionState))
def test_submission_status_uses_safe_russian_copy(
    state: dto.GatewaySubmissionState,
) -> None:
    status = dto.GatewaySubmissionStatus(
        LISTING,
        state,
        rejection_reason="<sql_error>",
        is_public=False,
    )
    view = nav.build_submission_status_view(status)
    assert view.screen is nav.DraftScreen.SUBMISSION_STATUS
    assert view.submission == status
    assert view.selected_listing_id == LISTING
    assert (nav.DraftAction.BACK_TO_DRAFT in view.options) == (
        state is dto.GatewaySubmissionState.REJECTED
    )
    assert_russian(view.message)


@pytest.mark.parametrize(
    "bad",
    [
        object(),
        dto.GatewaySubmissionStatus(
            LISTING, cast("dto.GatewaySubmissionState", "APPROVED")
        ),
        dto.GatewaySubmissionStatus(
            cast("UUID", "bad"), dto.GatewaySubmissionState.APPROVED
        ),
        dto.GatewaySubmissionStatus(
            LISTING, dto.GatewaySubmissionState.PENDING_MODERATION, True
        ),
        dto.GatewaySubmissionStatus(LISTING, dto.GatewaySubmissionState.REJECTED, True),
        dto.GatewaySubmissionStatus(
            LISTING, dto.GatewaySubmissionState.APPROVED, cast("bool", 1)
        ),
    ],
)
def test_malformed_submission_status(bad: object) -> None:
    assert_error(
        nav.build_submission_status_view(cast("dto.GatewaySubmissionStatus", bad)),
        ErrorCode.INVALID_RESPONSE,
        None,
    )


@pytest.mark.parametrize(
    "field", (*FIELDS, "title", "photos", "contact_preferences", "city_query")
)
@pytest.mark.parametrize("listing", (None, LISTING))
def test_all_field_corrections(field: nav.DraftField, listing: UUID | None) -> None:
    assert_correction(
        nav.build_field_correction_view(field, listing_id=listing), field, listing
    )


@pytest.mark.parametrize("code", list(ErrorCode))
def test_all_errors_have_russian_feedback_and_preserve_context(code: ErrorCode) -> None:
    assert_russian(build_error_view(code).message)
    assert_error(nav.build_draft_error_view(code, listing_id=LISTING), code, LISTING)
    assert_error(nav.build_draft_error_view(code), code, None)
