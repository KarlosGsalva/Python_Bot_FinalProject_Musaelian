"""Pure validation for search radius coordinates and immutable draft transitions."""

import re
from dataclasses import replace
from decimal import Decimal
from math import isfinite

from aiogram.types import Location

from telegram_gateway.discovery.domain.criteria import (
    RADII_KM,
    SearchDraft,
    SearchSort,
    single_line,
)

_PROBE_USER_ID = 1
_PROBE_RADIUS_KM = RADII_KM[0]
_ZERO = Decimal("0")
_MAX_TEXT_LENGTH = 64
_COORD_TEXT_RE = re.compile(
    r" *([+-]?[0-9]+(?:\.[0-9]{1,6})?)(?: *, *| +)([+-]?[0-9]+(?:\.[0-9]{1,6})?) *",
    re.ASCII,
)


def validate_coordinate_pair(
    latitude: object, longitude: object
) -> tuple[Decimal, Decimal] | None:
    """Validate an exact Decimal (latitude, longitude) pair via SearchDraft rules."""
    if type(latitude) is not Decimal or type(longitude) is not Decimal:
        return None
    probe = SearchDraft(
        telegram_user_id=_PROBE_USER_ID,
        latitude=latitude,
        longitude=longitude,
        radius_km=_PROBE_RADIUS_KM,
    )
    if probe.correction_hint() is not None:
        return None
    return (
        _ZERO if latitude.is_zero() else latitude,
        _ZERO if longitude.is_zero() else longitude,
    )


def _location_axis(raw: object, bound: int) -> Decimal | None:
    if type(raw) is int:
        return Decimal(raw) if -bound <= raw <= bound else None
    if type(raw) is float and isfinite(raw):
        return Decimal(str(raw))
    return None


def _parse_location(location: Location) -> tuple[Decimal, Decimal] | None:
    try:
        live_period = location.live_period
        raw_lat: object = location.latitude
        raw_lon: object = location.longitude
    except AttributeError:
        return None
    if live_period is not None:
        return None
    lat = _location_axis(raw_lat, 90)
    lon = _location_axis(raw_lon, 180)
    return validate_coordinate_pair(lat, lon)


def parse_search_center(
    source: object, *, venue: object = None
) -> tuple[Decimal, Decimal] | None:
    """Canonicalize a validated search center input, rejecting venue metadata."""
    if venue is not None:
        return None
    if type(source) is tuple and len(source) == 2:
        return validate_coordinate_pair(source[0], source[1])
    if (
        type(source) is str
        and len(source) <= _MAX_TEXT_LENGTH
        and single_line(source)
        and (match := _COORD_TEXT_RE.fullmatch(source)) is not None
    ):
        return validate_coordinate_pair(
            Decimal(match.group(1)), Decimal(match.group(2))
        )
    if isinstance(source, Location):
        return _parse_location(source)
    return None


def apply_radius_to_draft(
    draft: SearchDraft, latitude: object, longitude: object, radius_km: object
) -> tuple[SearchDraft, bool] | None:
    """Apply validated coordinates and preset radius immutably onto a draft."""
    if type(draft) is not SearchDraft or type(radius_km) is not int:
        return None
    if draft.correction_hint() is not None:
        return None
    coords = validate_coordinate_pair(latitude, longitude)
    if coords is None:
        return None
    lat, lon = coords
    candidate = replace(draft, latitude=lat, longitude=lon, radius_km=radius_km)
    if candidate.correction_hint() is not None:
        return None
    changed = (
        draft.latitude != lat or draft.longitude != lon or draft.radius_km != radius_km
    )
    return candidate, changed


def clear_radius_from_draft(draft: SearchDraft) -> tuple[SearchDraft, bool] | None:
    """Clear an active radius triple immutably without altering unrelated filters."""
    if type(draft) is not SearchDraft:
        return None
    if draft.latitude is None or draft.longitude is None or draft.radius_km is None:
        return None
    if draft.correction_hint() is not None:
        return None
    next_sort = (
        SearchSort.NEWEST if draft.sort is SearchSort.DISTANCE_ASC else draft.sort
    )
    candidate = replace(
        draft, latitude=None, longitude=None, radius_km=None, sort=next_sort
    )
    if candidate.correction_hint() is not None:
        return None
    return candidate, candidate.sort is not draft.sort
