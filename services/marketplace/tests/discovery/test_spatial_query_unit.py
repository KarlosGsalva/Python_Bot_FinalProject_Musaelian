"""SQL shape, privacy and failure boundaries for GEO-006 and LST-005."""

import asyncio
import logging
import math
import traceback
from dataclasses import fields
from decimal import Decimal
from typing import cast
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from marketplace.db.engine import create_database_engine
from marketplace.db.settings import DatabaseSettings
from marketplace.discovery.domain.location import GeoPoint, LocationValidationError
from marketplace.discovery.domain.radius_matching import (
    DistanceCalculationError,
    RadiusFilter,
)
from marketplace.discovery.infrastructure.spatial import (
    PostgresSpatialRadiusAdapter,
    SpatialRadiusMatch,
    build_eligible_radius_query,
    point_geography,
    public_eligible_predicate,
    radius_match_predicate,
)
from marketplace.listings.domain.values import ListingId

CENTER = GeoPoint(Decimal("55.7558"), Decimal("37.6173"))
FILTER = RadiusFilter(CENTER, 3)
ITEM = ListingId(UUID(int=101))


def test_query_uses_index_literals_and_only_binds_user_input() -> None:
    query = build_eligible_radius_query(FILTER)
    assert list(query.selected_columns.keys()) == [
        "listing_id",
        "distance_m",
        "distance_bucket_km",
    ]
    compiled = query.compile(dialect=postgresql.dialect())
    assert compiled.params == {
        "center_lon": 37.6173,
        "center_lat": 55.7558,
        "radius_m": 3000.0,
    }
    assert all(
        isinstance(compiled.binds[key].type, sa.Double) for key in compiled.params
    )
    sql = " ".join(str(compiled).split()).replace("marketplace.listings.", "")
    assert all(str(value) not in sql for value in compiled.params.values())
    assert (
        "public.ST_SetSRID(public.ST_MakePoint("
        "CAST(private_longitude AS DOUBLE PRECISION), "
        "CAST(private_latitude AS DOUBLE PRECISION)), 4326) AS public.geography" in sql
    )
    assert (
        "public.ST_MakePoint(%(center_lon)s, %(center_lat)s), 4326) AS public.geography"
        in sql
    )
    assert "status = 'APPROVED'" in sql and "is_active = true" in sql
    assert "approved_content_version = content_version" in sql
    assert "is_restricted = false" in sql
    assert (
        "private_latitude IS NOT NULL" in sql and "private_longitude IS NOT NULL" in sql
    )
    assert "public.ST_DWithin(" in sql and "%(radius_m)s, false)" in sql
    assert (
        "AS public.geography) OPERATOR(public.&&) public._ST_Expand("
        "CAST(public.ST_SetSRID(public.ST_MakePoint(%(center_lon)s, %(center_lat)s), "
        "4326) AS public.geography), %(radius_m)s)" in sql
    )
    assert sql.count("public.ST_Distance(") == 1
    assert "false) AS distance_m" in sql and "AS MATERIALIZED" in sql
    assert "distance_m <= %(radius_m)s" in sql
    assert sql.endswith("listing_id ASC")
    for km in (1, 3, 5, 10, 25, 50, 100):
        assert f"distance_m <= {km * 1000}) THEN {km} " in sql


def test_standalone_predicates_keep_city_only_eligibility_separate() -> None:
    assert "private_" not in str(public_eligible_predicate())
    sql = str(radius_match_predicate(FILTER).compile(dialect=postgresql.dialect()))
    assert "private_latitude IS NOT NULL" in sql
    assert "private_longitude IS NOT NULL" in sql
    assert "OPERATOR(public.&&) public._ST_Expand(" in sql
    assert "public.ST_DWithin(" in sql and "public.ST_Distance(" in sql
    assert "false) <= %(radius_m)s" in sql


def test_match_is_private_and_normalizes_negative_zero() -> None:
    match = SpatialRadiusMatch(ITEM, -0.0, 1)
    assert math.copysign(1, match.distance_m) == 1
    assert [field.name for field in fields(match)] == [
        "listing_id",
        "distance_m",
        "distance_bucket_km",
    ]
    assert "1234.56" not in repr(SpatialRadiusMatch(ITEM, 1234.56, 3))


@pytest.mark.parametrize("km", [1, 3, 5, 10, 25, 50, 100])
def test_match_requires_inclusive_smallest_bucket(km: int) -> None:
    assert SpatialRadiusMatch(ITEM, km * 1000, km).distance_bucket_km == km
    with pytest.raises(DistanceCalculationError):
        SpatialRadiusMatch(ITEM, km * 1000 + 0.001, km)


def test_invalid_arguments_rejected_before_io(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = AsyncMock(spec=AsyncSession)
    adapter = PostgresSpatialRadiusAdapter(session)
    point = cast(GeoPoint, object())
    with caplog.at_level(logging.DEBUG, logger="marketplace"):
        with pytest.raises(LocationValidationError):
            point_geography(point)
        with pytest.raises(LocationValidationError):
            asyncio.run(adapter.measure_distance_m(point, CENTER))
        with pytest.raises(LocationValidationError):
            asyncio.run(adapter.measure_distance_m(CENTER, point))
        with pytest.raises(LocationValidationError):
            asyncio.run(adapter.find_eligible_within_radius(cast(RadiusFilter, CENTER)))
    assert not session.mock_calls
    assert "55.7558" not in caplog.text and "37.6173" not in caplog.text


@pytest.mark.parametrize(
    "value", [True, -1, math.inf, math.nan, None, "55.7558", 10**400]
)
def test_invalid_measurement_is_sanitized(
    value: object, caplog: pytest.LogCaptureFixture
) -> None:
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = value
    adapter = PostgresSpatialRadiusAdapter(session)
    with caplog.at_level(logging.DEBUG, logger="marketplace"):
        with pytest.raises(
            DistanceCalculationError, match="^Distance calculation failed$"
        ) as exc:
            asyncio.run(adapter.measure_distance_m(CENTER, CENTER))
    session.scalar.assert_awaited_once()
    assert exc.value.__suppress_context__
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    formatted = "".join(traceback.format_exception(exc.value))
    assert "55.7558" not in formatted and "37.6173" not in formatted
    assert "55.7558" not in caplog.text and "37.6173" not in caplog.text
    with pytest.raises(DistanceCalculationError) as match_exc:
        SpatialRadiusMatch(ITEM, cast(float, value), 1)
    assert match_exc.value.__cause__ is None
    assert match_exc.value.__context__ is None


@pytest.mark.parametrize(
    ("distance", "bucket"),
    [
        (1.0, True),
        (1.0, 1.0),
        (1.0, None),
        (1.0, 2),
        (1.0, 3),
        (1000.1, 1),
        (3000.1, 5),
        (math.nan, 3),
        (-1, 1),
        (False, 1),
    ],
)
def test_corrupt_rows_fail_the_entire_query(
    distance: object, bucket: object, caplog: pytest.LogCaptureFixture
) -> None:
    session = AsyncMock(spec=AsyncSession)
    session.execute.return_value = [
        (ITEM.value, 0.0, 1),
        (UUID(int=102), distance, bucket),
    ]
    adapter = PostgresSpatialRadiusAdapter(session)
    with caplog.at_level(logging.DEBUG, logger="marketplace"):
        with pytest.raises(
            DistanceCalculationError, match="^Distance calculation failed$"
        ) as exc:
            asyncio.run(adapter.find_eligible_within_radius(FILTER))
    session.execute.assert_awaited_once()
    assert exc.value.__suppress_context__
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    assert "55.7558" not in caplog.text and "37.6173" not in caplog.text


def test_database_errors_do_not_expose_sql_or_positions(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = AsyncMock(spec=AsyncSession)
    session.execute.side_effect = session.scalar.side_effect = RuntimeError(
        "SELECT 55.7558 37.6173"
    )
    adapter = PostgresSpatialRadiusAdapter(session)
    with caplog.at_level(logging.DEBUG, logger="marketplace"):
        for operation in (
            lambda: adapter.measure_distance_m(
                CENTER, GeoPoint(Decimal(0), Decimal(-1))
            ),
            lambda: adapter.find_eligible_within_radius(FILTER),
        ):
            with pytest.raises(
                DistanceCalculationError, match="^Distance calculation failed$"
            ) as exc:
                asyncio.run(operation())
            assert exc.value.__suppress_context__
            assert exc.value.__cause__ is None
            assert exc.value.__context__ is None
            formatted = "".join(traceback.format_exception(exc.value))
            for secret in ("55.7558", "37.6173", "SELECT", "RuntimeError"):
                assert secret not in str(exc.value)
                assert secret not in repr(exc.value)
                assert secret not in formatted
                assert secret not in caplog.text
    session.scalar.assert_awaited_once()
    session.execute.assert_awaited_once()
    compiled = session.scalar.await_args.args[0].compile(dialect=postgresql.dialect())
    assert compiled.params == {
        "origin_lon": 37.6173,
        "origin_lat": 55.7558,
        "target_lon": -1.0,
        "target_lat": 0.0,
    }
    assert "public.ST_Distance(" in str(compiled)
    assert "AS public.geography), false)" in str(compiled)


def test_database_engine_retains_hide_parameters() -> None:
    engine = create_database_engine(
        DatabaseSettings("postgresql+psycopg://marketplace_app:test@127.0.0.1/test")
    )
    try:
        assert engine.sync_engine.hide_parameters is True
    finally:
        asyncio.run(engine.dispose())


def test_nested_exception_handler_clears_caller_context(
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_error_session = AsyncMock(spec=AsyncSession)
    db_error_session.execute.side_effect = db_error_session.scalar.side_effect = (
        RuntimeError("SELECT 55.7558 37.6173")
    )
    bad_value_session = AsyncMock(spec=AsyncSession)
    bad_value_session.scalar.return_value = math.nan
    bad_value_session.execute.return_value = [(ITEM.value, 1000.1, 1)]
    error_adapter = PostgresSpatialRadiusAdapter(db_error_session)
    value_adapter = PostgresSpatialRadiusAdapter(bad_value_session)
    sync_calls = (
        lambda: SpatialRadiusMatch(ITEM, math.nan, 1),
        lambda: SpatialRadiusMatch(ITEM, 1000.1, 1),
    )

    def assert_sanitized(exc: DistanceCalculationError, sentinel: str) -> None:
        assert exc.__suppress_context__
        assert exc.__cause__ is None
        assert exc.__context__ is None
        formatted = "".join(traceback.format_exception(exc))
        for secret in (sentinel, "55.7558", "37.6173", "SELECT", "RuntimeError"):
            assert secret not in str(exc)
            assert secret not in repr(exc)
            assert secret not in formatted
            assert secret not in caplog.text

    async def check_async_nested() -> None:
        for coro_call in (
            lambda: error_adapter.measure_distance_m(CENTER, CENTER),
            lambda: error_adapter.find_eligible_within_radius(FILTER),
            lambda: value_adapter.measure_distance_m(CENTER, CENTER),
            lambda: value_adapter.find_eligible_within_radius(FILTER),
        ):
            try:
                raise RuntimeError("async sentinel 55.7558 37.6173")
            except RuntimeError:
                with pytest.raises(
                    DistanceCalculationError, match="^Distance calculation failed$"
                ) as exc:
                    await coro_call()
            assert_sanitized(exc.value, "async sentinel")

    with caplog.at_level(logging.DEBUG, logger="marketplace"):
        for invoke in sync_calls:
            try:
                raise RuntimeError("caller sentinel 55.7558 37.6173")
            except RuntimeError:
                with pytest.raises(
                    DistanceCalculationError, match="^Distance calculation failed$"
                ) as exc:
                    invoke()
            assert_sanitized(exc.value, "caller sentinel")
        asyncio.run(check_async_nested())
