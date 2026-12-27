"""Build one ordered, bounded listing read in the caller's statement snapshot."""

from typing import Any

import sqlalchemy as sa

from marketplace.discovery.domain.criteria import SearchCriteriaValidationError
from marketplace.discovery.domain.results import SearchRequest, SearchSort
from marketplace.discovery.infrastructure.search_filters import (
    _ACTIVE_CITY,
    _SHARED_NAMES,
    _projected_columns,
    non_spatial_filter_predicates,
    radius_candidates,
)
from marketplace.discovery.infrastructure.spatial import (
    distance_bucket_km_expression,
    public_eligible_predicate,
)
from marketplace.discovery.infrastructure.tables import city_catalog
from marketplace.listings.infrastructure.tables import listings

_EVIDENCE = (
    "description",
    "status",
    "content_version",
    "approved_content_version",
    "is_active",
    "is_restricted",
)
_SPATIAL = ("private_latitude", "private_longitude")
type _Select = sa.Select[*tuple[Any, ...]]


def _ordering(
    cols: sa.ColumnCollection[Any, Any], sort: SearchSort
) -> tuple[sa.ColumnElement[Any], ...]:
    ties = (cols.created_at.desc(), cols.listing_id.desc())
    if sort is SearchSort.NEWEST:
        return ties
    if sort is SearchSort.PRICE_ASC:
        return (cols.price_amount.asc(), *ties)
    if sort is SearchSort.PRICE_DESC:
        return (cols.price_amount.desc(), *ties)
    return (cols.distance_bucket_km.asc(), *ties)


def _filtered(request: SearchRequest) -> _Select:
    filters = non_spatial_filter_predicates(request.criteria)
    columns: list[sa.ColumnElement[Any]] = [
        listings.c[name] for name in (*_SHARED_NAMES, *_EVIDENCE)
    ]
    radius = request.criteria.radius
    if radius is None:
        return sa.select(
            *columns, sa.cast(sa.null(), sa.Integer).label("distance_bucket_km")
        ).where(public_eligible_predicate(), *filters)
    columns.extend(listings.c[name] for name in _SPATIAL)
    candidates, radius_m = radius_candidates(radius, filters, columns)
    distance = candidates.c.distance_m
    return sa.select(
        candidates, distance_bucket_km_expression(distance).label("distance_bucket_km")
    ).where(distance <= radius_m)


def build_page_query(request: SearchRequest) -> _Select:
    """Slice before joining projection metadata and before the selected-city sentinel."""
    if not isinstance(request, SearchRequest):
        raise SearchCriteriaValidationError("Validated search request is required")
    matched = _filtered(request)
    page = (
        matched.order_by(*_ordering(matched.selected_columns, request.sort))
        .limit(sa.bindparam("page_limit", request.fetch_limit, type_=sa.Integer))
        .offset(sa.bindparam("page_offset", request.offset, type_=sa.Integer))
        .cte("listing_page")
    )
    cols = page.c
    from_clause = page.outerjoin(city_catalog, city_catalog.c.city_id == cols.city_id)
    projection = [
        *_projected_columns(
            page,
            cols.description.is_not(None).label("has_description"),
            cols.distance_bucket_km,
        ),
        *(cols[name] for name in _EVIDENCE),
        city_catalog.c.city_id.label("catalog_id"),
        city_catalog.c.country_code,
        city_catalog.c.status.label("city_status"),
        city_catalog.c.merged_into_city_id,
    ]
    criteria = request.criteria
    if criteria.radius is not None:
        projection.extend(cols[name] for name in (*_SPATIAL, "distance_m"))
    projected = sa.select(*projection).select_from(from_clause)
    if criteria.city_id is None:
        return projected.order_by(*_ordering(cols, request.sort))
    # Null-extend the entire projection, including computed flags and counts.
    # An empty page must not be mistaken for a partially populated listing.
    snapshots = projected.cte("snapshots")
    city = (
        sa.select(city_catalog.c.status.label("selected_city_status"))
        .where(
            city_catalog.c.city_id
            == sa.bindparam("city_id", criteria.city_id.value, type_=sa.Uuid)
        )
        .cte("selected_city")
    )
    return (
        sa.select(city.c.selected_city_status, snapshots)
        .select_from(
            city.outerjoin(snapshots, city.c.selected_city_status == _ACTIVE_CITY)
        )
        .order_by(*_ordering(snapshots.c, request.sort))
    )
