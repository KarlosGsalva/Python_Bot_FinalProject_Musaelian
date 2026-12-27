"""Parameterized SQL filters and spatial composition for combined search."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import sqlalchemy as sa

from marketplace.discovery.domain.criteria import (
    KeywordFilter,
    PriceFilter,
    SearchCriteria,
    SearchCriteriaValidationError,
)
from marketplace.discovery.domain.location import CityStatus
from marketplace.discovery.domain.radius_matching import RadiusFilter
from marketplace.discovery.infrastructure.spatial import (
    distance_bucket_km_expression,
    public_eligible_predicate,
    public_eligible_with_coordinates_predicate,
    radius_candidate_expressions,
)
from marketplace.discovery.infrastructure.tables import city_catalog
from marketplace.listings.infrastructure.tables import listing_photos, listings

_ACTIVE_CITY = sa.literal_column(f"'{CityStatus.ACTIVE.value}'")
_SHARED_NAMES = (
    "listing_id",
    "title",
    "category",
    "price_amount",
    "price_currency",
    "price_period_unit",
    "city_id",
    "created_at",
)
type _AnySelect = sa.Select[*tuple[Any, ...]]


def escape_like_literal(token: str) -> str:
    """Escape SQL LIKE metacharacters for ESCAPE '\\' literal matching."""
    return token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def price_match_predicate(price: PriceFilter) -> sa.ColumnElement[bool]:
    cols = listings.c
    clauses: list[sa.ColumnElement[bool]] = [
        # psycopg's SQLAlchemy dialect renders CHAR binds as VARCHAR. Let the
        # explicit RHS casts supply PostgreSQL's native types, never cast the columns.
        cols.price_currency
        == sa.cast(
            sa.bindparam(
                "price_currency", price.currency.value, type_=sa.types.NullType()
            ),
            sa.CHAR(3),
        ),
        cols.price_period_unit
        == sa.cast(
            sa.bindparam(
                "price_period_unit", price.period_unit.value, type_=sa.types.NullType()
            ),
            sa.String(16),
        ),
    ]
    if price.min_amount is not None:
        clauses.append(
            cols.price_amount
            >= sa.bindparam("price_min", price.min_amount, type_=sa.Numeric(18, 2))
        )
    if price.max_amount is not None:
        clauses.append(
            cols.price_amount
            <= sa.bindparam("price_max", price.max_amount, type_=sa.Numeric(18, 2))
        )
    return sa.and_(*clauses)


def keyword_match_predicate(keyword: KeywordFilter) -> sa.ColumnElement[bool]:
    cols = listings.c
    clauses: list[sa.ColumnElement[bool]] = []
    for index, token in enumerate(keyword.tokens):
        pat = sa.bindparam(
            f"kw_{index}", f"%{escape_like_literal(token)}%", type_=sa.Text()
        )
        clauses.append(
            sa.or_(
                cols.normalized_title.collate("C").like(pat, escape="\\"),
                sa.and_(
                    cols.normalized_description.is_not(None),
                    cols.normalized_description.collate("C").like(pat, escape="\\"),
                ),
            )
        )
    return sa.and_(*clauses)


def non_spatial_filter_predicates(
    criteria: SearchCriteria,
    *,
    city_param: sa.BindParameter[UUID] | None = None,
) -> tuple[sa.ColumnElement[bool], ...]:
    predicates: list[sa.ColumnElement[bool]] = []
    if city_param is not None:
        predicates.append(listings.c.city_id == city_param)
    elif criteria.city_id is not None:
        predicates.append(
            listings.c.city_id
            == sa.bindparam("city_id", criteria.city_id.value, type_=sa.Uuid())
        )
    if criteria.price is not None:
        predicates.append(price_match_predicate(criteria.price))
    if criteria.keyword is not None:
        predicates.append(keyword_match_predicate(criteria.keyword))
    return tuple(predicates)


def _projected_columns(
    relation: sa.FromClause,
    has_description: sa.ColumnElement[bool],
    bucket: sa.ColumnElement[int],
) -> tuple[sa.ColumnElement[Any], ...]:
    src = relation.c
    other = city_catalog.alias("other_city")
    dup_name = sa.exists(
        sa.select(sa.literal_column("1"))
        .select_from(other)
        .where(
            other.c.name_ru == city_catalog.c.name_ru,
            other.c.city_id != city_catalog.c.city_id,
        )
    ).label("duplicate_city_name")
    photos = (
        sa.select(sa.func.count())
        .select_from(listing_photos)
        .where(listing_photos.c.listing_id == src.listing_id)
        .scalar_subquery()
        .label("photo_count")
    )
    return (
        *(src[name] for name in _SHARED_NAMES),
        has_description,
        city_catalog.c.name_ru.label("city_name_ru"),
        city_catalog.c.region_name.label("city_region_name"),
        dup_name,
        photos,
        bucket,
    )


def radius_candidates(
    radius: RadiusFilter,
    filters: tuple[sa.ColumnElement[bool], ...],
    columns: list[sa.ColumnElement[Any]],
) -> tuple[sa.CTE, sa.BindParameter[float]]:
    spatial = radius_candidate_expressions(radius)
    # New price indexes can otherwise displace the selective spatial scan
    # under generic estimates. Materialize eligible spatial hits before the
    # independent price/text/city tests, then recover only needed columns.
    hits = (
        sa.select(listings.c.listing_id, spatial.distance.label("distance_m"))
        .where(
            public_eligible_with_coordinates_predicate(), spatial.bbox, spatial.within
        )
        .cte("spatial_hits")
        .prefix_with("MATERIALIZED")
    )
    candidates = (
        sa.select(*columns, hits.c.distance_m)
        .select_from(listings.join(hits, listings.c.listing_id == hits.c.listing_id))
        .where(*filters)
        .cte("candidates")
    )
    return candidates, spatial.radius_m


def _build_radius_query(
    criteria: SearchCriteria, filters: tuple[sa.ColumnElement[bool], ...]
) -> _AnySelect:
    assert criteria.radius is not None
    columns: list[sa.ColumnElement[Any]] = [listings.c[name] for name in _SHARED_NAMES]
    columns.append(listings.c.description.is_not(None).label("has_description"))
    candidates, radius_m = radius_candidates(criteria.radius, filters, columns)
    src = candidates.c
    bucket = distance_bucket_km_expression(src.distance_m).label("distance_bucket_km")
    return (
        sa.select(*_projected_columns(candidates, src.has_description, bucket))
        .select_from(
            candidates.outerjoin(city_catalog, city_catalog.c.city_id == src.city_id)
        )
        .where(src.distance_m <= radius_m)
    )


def _build_plain_query(filters: tuple[sa.ColumnElement[bool], ...]) -> _AnySelect:
    bucket = sa.cast(sa.null(), sa.Integer()).label("distance_bucket_km")
    has_desc = listings.c.description.is_not(None).label("has_description")
    return (
        sa.select(*_projected_columns(listings, has_desc, bucket))
        .select_from(
            listings.outerjoin(
                city_catalog, city_catalog.c.city_id == listings.c.city_id
            )
        )
        .where(public_eligible_predicate(), *filters)
    )


def build_combined_search_query(criteria: SearchCriteria) -> _AnySelect:
    """Build a single-statement combined filter query with atomic city validation."""
    if not isinstance(criteria, SearchCriteria):
        raise SearchCriteriaValidationError("Validated search criteria are required")
    city_param = (
        sa.bindparam("city_id", criteria.city_id.value, type_=sa.Uuid())
        if criteria.city_id is not None
        else None
    )
    filters = non_spatial_filter_predicates(criteria, city_param=city_param)
    matched = (
        _build_radius_query(criteria, filters)
        if criteria.radius is not None
        else _build_plain_query(filters)
    )
    if city_param is None:
        return matched.order_by(matched.selected_columns.listing_id.asc())

    selected_city = (
        sa.select(city_catalog.c.status.label("selected_city_status"))
        .where(city_catalog.c.city_id == city_param)
        .cte("selected_city")
    )
    matched_cte = matched.cte("matched_listings")
    return (
        sa.select(selected_city.c.selected_city_status, matched_cte)
        .select_from(
            selected_city.outerjoin(
                matched_cte,
                selected_city.c.selected_city_status == _ACTIVE_CITY,
            )
        )
        .order_by(matched_cte.c.listing_id.asc())
    )
