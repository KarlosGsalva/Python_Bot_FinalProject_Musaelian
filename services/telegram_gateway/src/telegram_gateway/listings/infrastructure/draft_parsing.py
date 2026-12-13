"""Translate city catalog and private draft data at the LST-09 HTTP boundary."""

from dataclasses import fields, replace
from enum import Enum
from typing import get_args
from uuid import UUID

from telegram_gateway.identity.profile_contract import GATEWAY_UNSET
from telegram_gateway.listings import draft_contract as draft

_DRAFT_KEYS = {
    "listing_id",
    "owner_user_id",
    "status",
    "is_public",
    "is_ready_for_submission",
    "missing_submission_fields",
    "title",
    "description",
    "rental_terms",
    "category",
    "price",
    "location",
    "contact_preferences",
    "photos",
    "created_at",
    "updated_at",
}


def _object(value: object, keys: set[str]) -> dict[str, object]:
    if not isinstance(value, dict) or value.keys() != keys:
        raise ValueError
    return value


def _array(value: object) -> list[object]:
    if not isinstance(value, list):
        raise ValueError
    return value


def _text(value: object, *, nonempty: bool = False) -> str:
    if not isinstance(value, str) or (nonempty and not value):
        raise ValueError
    return value


def _optional_text(value: object) -> str | None:
    return None if value is None else _text(value)


def _uuid(value: object) -> UUID:
    raw = _text(value)
    result = UUID(raw)
    if raw != str(result):
        raise ValueError
    return result


def _boolean(value: object) -> bool:
    if type(value) is not bool:
        raise ValueError
    return value


def _city(value: object) -> draft.City:
    item = _object(
        value, {"city_id", "country_code", "name_ru", "region_name", "label"}
    )
    return draft.City(
        _uuid(item["city_id"]),
        _text(item["country_code"], nonempty=True),
        _text(item["name_ru"], nonempty=True),
        _text(item["region_name"], nonempty=True),
        _text(item["label"], nonempty=True),
    )


def parse_city_catalog(body: object) -> tuple[draft.City, ...]:
    return tuple(_city(city) for city in _array(_object(body, {"cities"})["cities"]))


def _price(value: object) -> draft.GatewayPrice | None:
    if value is None:
        return None
    price = _object(value, {"amount", "currency", "period_unit"})
    amount = _text(price["amount"])
    if "," in amount:
        raise ValueError
    return draft.GatewayPrice(
        amount,
        draft.GatewayCurrency(_text(price["currency"])),
        draft.GatewayRentalPeriodUnit(_text(price["period_unit"])),
    )


def _location(value: object) -> draft.GatewayDraftLocation | None:
    if value is None:
        return None
    location = _object(value, {"city_id", "has_coordinates"})
    return draft.GatewayDraftLocation(
        _uuid(location["city_id"]), _boolean(location["has_coordinates"])
    )


def _contact(value: object) -> draft.GatewayContactPreferences:
    contact = _object(
        value, {"mode", "share_telegram_username", "share_phone", "share_email"}
    )
    return draft.GatewayContactPreferences(
        draft.GatewayContactMode(_text(contact["mode"])),
        _boolean(contact["share_telegram_username"]),
        _boolean(contact["share_phone"]),
        _boolean(contact["share_email"]),
    )


def parse_draft(body: object) -> draft.Draft:
    item = _object(body, _DRAFT_KEYS)
    if _text(item["status"]) != "DRAFT" or item["is_public"] is not False:
        raise ValueError
    _text(item["created_at"], nonempty=True)
    _text(item["updated_at"], nonempty=True)
    category = _optional_text(item["category"])
    return draft.Draft(
        listing_id=_uuid(item["listing_id"]),
        owner_user_id=_uuid(item["owner_user_id"]),
        title=_text(item["title"]),
        is_ready_for_submission=_boolean(item["is_ready_for_submission"]),
        missing_submission_fields=tuple(
            _text(field, nonempty=True)
            for field in _array(item["missing_submission_fields"])
        ),
        description=_optional_text(item["description"]),
        rental_terms=_optional_text(item["rental_terms"]),
        category=None if category is None else draft.GatewayListingCategory(category),
        price=_price(item["price"]),
        location=_location(item["location"]),
        contact_preferences=_contact(item["contact_preferences"]),
        photos=tuple(_text(photo) for photo in _array(item["photos"])),
    )


def parse_draft_list(body: object) -> tuple[draft.Draft, ...]:
    return tuple(
        parse_draft(item) for item in _array(_object(body, {"drafts"})["drafts"])
    )


_NestedValue = (
    draft.GatewayPrice
    | draft.GatewayLocationInput
    | draft.GatewayCoordinates
    | draft.GatewayContactPreferences
)


def _wire_value(value: object) -> object:
    if isinstance(value, _NestedValue):
        if type(value) not in get_args(_NestedValue):
            raise ValueError
        return _fields(replace(value), omit_none=True)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, tuple):
        return list(value)
    return value


def _fields(
    value: draft.Create | draft.Edit | _NestedValue,
    *,
    omit_none: bool,
) -> dict[str, object]:
    payload = {}
    for descriptor in fields(value):
        item = getattr(value, descriptor.name)
        if item is GATEWAY_UNSET or (omit_none and item is None):
            continue
        payload[descriptor.name] = _wire_value(item)
    return payload


def draft_payload(
    method: str, request: draft.Create | draft.Edit | None
) -> dict[str, object] | None:
    if method == "GET":
        return None
    expected = draft.Create if method == "POST" else draft.Edit
    if request is None or type(request) is not expected:
        raise ValueError
    try:
        return _fields(replace(request), omit_none=method == "POST")
    except AttributeError as error:
        raise ValueError from error
