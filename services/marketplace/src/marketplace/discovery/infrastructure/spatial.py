"""Private PostGIS measurements and composable radius filters for Marketplace."""

from dataclasses import dataclass
from sys import float_info
from typing import NoReturn
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import UserDefinedType

from marketplace.discovery.domain.location import GeoPoint, LocationValidationError
from marketplace.discovery.domain.radius_matching import (
    PERMITTED_RADII_KM,
    DistanceCalculationError,
    RadiusFilter,
)
from marketplace.listings.domain.eligibility import ListingStatus
from marketplace.listings.domain.values import ListingId
from marketplace.listings.infrastructure.tables import listings

_SPHERE = sa.literal_column("false")
_FAILURE = "Distance calculation failed"


class PostGISGeography(UserDefinedType[object]):
    cache_ok = True

    def get_col_spec(self, **kw: object) -> str:
        return "public.geography"


def _geography(
    longitude: sa.ColumnElement[float], latitude: sa.ColumnElement[float]
) -> sa.ColumnElement[object]:
    point = sa.func.public.ST_MakePoint(longitude, latitude)
    return sa.cast(
        sa.func.public.ST_SetSRID(point, sa.literal_column("4326")), PostGISGeography()
    )


def listing_location_geography() -> sa.ColumnElement[object]:
    return _geography(
        sa.cast(listings.c.private_longitude, sa.Double),
        sa.cast(listings.c.private_latitude, sa.Double),
    )


def point_geography(
    point: GeoPoint, prefix: str = "center"
) -> sa.ColumnElement[object]:
    if not isinstance(point, GeoPoint):
        raise LocationValidationError("A validated geographic point is required")
    return _geography(
        sa.bindparam(f"{prefix}_lon", float(point.longitude), type_=sa.Double()),
        sa.bindparam(f"{prefix}_lat", float(point.latitude), type_=sa.Double()),
    )


def public_eligible_predicate() -> sa.ColumnElement[bool]:
    # Keep migration 0009's partial predicate provable even in generic plans.
    approved = sa.literal_column(f"'{ListingStatus.APPROVED.value}'")
    return sa.and_(
        listings.c.status == approved,
        listings.c.is_active == sa.true(),
        listings.c.approved_content_version == listings.c.content_version,
        listings.c.is_restricted == sa.false(),
    )


def public_eligible_with_coordinates_predicate() -> sa.ColumnElement[bool]:
    return sa.and_(
        public_eligible_predicate(),
        listings.c.private_latitude.is_not(None),
        listings.c.private_longitude.is_not(None),
    )


def spherical_distance_m_expression(
    center_geog: sa.ColumnElement[object],
) -> sa.ColumnElement[float]:
    return sa.func.public.ST_Distance(
        listing_location_geography(), center_geog, _SPHERE, type_=sa.Double()
    )


@dataclass(frozen=True, slots=True)
class RadiusSqlExpressions:
    """Reusable PostGIS candidate filter and measurement expressions."""

    bbox: sa.ColumnElement[bool]
    within: sa.ColumnElement[bool]
    distance: sa.ColumnElement[float]
    radius_m: sa.BindParameter[float]


def radius_candidate_expressions(
    radius_filter: RadiusFilter,
) -> RadiusSqlExpressions:
    """Expose GEO-08 spatial expressions for composed search queries."""
    bbox, within, distance, radius_m = _radius_expressions(radius_filter)
    return RadiusSqlExpressions(bbox, within, distance, radius_m)


def _radius_expressions(
    radius_filter: RadiusFilter,
) -> tuple[
    sa.ColumnElement[bool],
    sa.ColumnElement[bool],
    sa.ColumnElement[float],
    sa.BindParameter[float],
]:
    if not isinstance(radius_filter, RadiusFilter):
        raise LocationValidationError("A validated radius filter is required")
    location = listing_location_geography()
    center = point_geography(radius_filter.search_center)
    radius_m = sa.bindparam(
        "radius_m", radius_filter.radius_km * 1000.0, type_=sa.Double()
    )
    # Keep the GiST bounding-box condition explicit so prepared generic plans
    # can select migration 0009's partial spatial index when radius_m is bound.
    bbox = location.op("OPERATOR(public.&&)", return_type=sa.Boolean())(
        sa.func.public._ST_Expand(center, radius_m)
    )
    within = sa.func.public.ST_DWithin(
        location, center, radius_m, _SPHERE, type_=sa.Boolean()
    )
    return bbox, within, spherical_distance_m_expression(center), radius_m


def radius_match_predicate(radius_filter: RadiusFilter) -> sa.ColumnElement[bool]:
    """Spatial condition only. Apply public eligibility separately."""
    bbox, within, distance, radius_m = _radius_expressions(radius_filter)
    return sa.and_(
        listings.c.private_latitude.is_not(None),
        listings.c.private_longitude.is_not(None),
        bbox,
        within,
        distance <= radius_m,
    )


def distance_bucket_km_expression(
    distance_m_expr: sa.ColumnElement[float],
) -> sa.ColumnElement[int]:
    bands = [
        (
            distance_m_expr <= sa.literal_column(str(km * 1000)),
            sa.literal_column(str(km), sa.Integer),
        )
        for km in PERMITTED_RADII_KM
    ]
    return sa.case(*bands)


def build_eligible_radius_query(
    radius_filter: RadiusFilter,
) -> sa.Select[UUID, float, int]:
    bbox, within, distance, radius_m = _radius_expressions(radius_filter)
    # Materialize after GiST filtering to share a single measurement per row.
    candidates = (
        sa.select(listings.c.listing_id, distance.label("distance_m"))
        .where(public_eligible_with_coordinates_predicate(), bbox, within)
        .cte("candidates")
        .prefix_with("MATERIALIZED")
    )
    columns = candidates.c
    bucket = distance_bucket_km_expression(columns.distance_m)
    return (
        sa.select(
            columns.listing_id, columns.distance_m, bucket.label("distance_bucket_km")
        )
        .where(columns.distance_m <= radius_m)
        .order_by(columns.listing_id.asc())
    )


def _raise_calculation_error() -> NoReturn:
    # Clear __context__ after Python attaches any active inner or caller exception.
    try:
        raise DistanceCalculationError(_FAILURE) from None
    except DistanceCalculationError as error:
        error.__context__ = None
        raise


def _measurement(value: object) -> float:
    if (type(value) is int or type(value) is float) and 0 <= value <= float_info.max:
        return float(value) or 0.0
    _raise_calculation_error()


@dataclass(frozen=True, slots=True, repr=False)
class SpatialRadiusMatch:
    listing_id: ListingId
    distance_m: float
    distance_bucket_km: int

    def __post_init__(self) -> None:
        distance = _measurement(self.distance_m)
        expected = next(
            (km for km in PERMITTED_RADII_KM if distance <= km * 1000), None
        )
        if (
            not isinstance(self.listing_id, ListingId)
            or type(self.distance_bucket_km) is not int
            or self.distance_bucket_km != expected
        ):
            _raise_calculation_error()
        object.__setattr__(self, "distance_m", distance)


class PostgresSpatialRadiusAdapter:
    """Caller owns the read-only transaction. Never expose raw database errors."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def measure_distance_m(self, origin: GeoPoint, target: GeoPoint) -> float:
        distance = sa.func.public.ST_Distance(
            point_geography(origin, "origin"),
            point_geography(target, "target"),
            _SPHERE,
            type_=sa.Double(),
        )
        try:
            raw = await self._session.scalar(sa.select(distance))
        except Exception:
            _raise_calculation_error()
        return _measurement(raw)

    async def find_eligible_within_radius(
        self, radius_filter: RadiusFilter
    ) -> tuple[SpatialRadiusMatch, ...]:
        query = build_eligible_radius_query(radius_filter)
        try:
            rows = await self._session.execute(query)
            matches: list[SpatialRadiusMatch] = []
            for listing_id, distance, bucket in rows:
                match = SpatialRadiusMatch(ListingId(listing_id), distance, bucket)
                if match.distance_bucket_km > radius_filter.radius_km:
                    _raise_calculation_error()
                matches.append(match)
            return tuple(matches)
        except Exception:
            _raise_calculation_error()
