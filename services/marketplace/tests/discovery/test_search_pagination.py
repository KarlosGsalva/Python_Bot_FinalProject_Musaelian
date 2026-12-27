"""Check the SQL-facing pagination contract without a database."""

from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy.dialects.postgresql.psycopg import PGDialect_psycopg

from marketplace.discovery.domain.criteria import PriceFilter, SearchCriteria
from marketplace.discovery.domain.location import CityId, GeoPoint
from marketplace.discovery.domain.radius_matching import RadiusFilter
from marketplace.discovery.domain.results import SearchRequest, SearchSort
from marketplace.discovery.infrastructure.search_pagination import build_page_query
from marketplace.listings.domain.money import Currency, RentalPeriodUnit


@pytest.mark.parametrize("sort", list(SearchSort))
@pytest.mark.parametrize("with_city", [False, True])
def test_order_and_private_projection(sort: SearchSort, with_city: bool) -> None:
    radius = RadiusFilter(GeoPoint(Decimal(0), Decimal(0)), 1)
    criteria = SearchCriteria(
        city_id=CityId(UUID(int=3)) if with_city else None,
        price=PriceFilter(Currency.RUB, RentalPeriodUnit.DAY),
        radius=radius if sort is SearchSort.DISTANCE_ASC else None,
    )
    stmt = build_page_query(SearchRequest(criteria, sort, 20, 999))
    compiled = stmt.compile(dialect=PGDialect_psycopg())
    sql = " ".join(str(compiled).split())
    assert compiled.params["page_limit"] == 2 and compiled.params["page_offset"] == 999
    expected = {
        SearchSort.NEWEST: "",
        SearchSort.PRICE_ASC: "price_amount asc",
        SearchSort.PRICE_DESC: "price_amount desc",
        SearchSort.DISTANCE_ASC: "distance_bucket_km asc",
    }[sort]
    final_order = sql.lower().rsplit("order by ", 1)[1]
    assert expected in final_order
    assert "created_at desc" in final_order and "listing_id desc" in final_order
    assert ("private_longitude" in stmt.selected_columns) == (
        criteria.radius is not None
    )
    assert ("distance_m" in stmt.selected_columns) == (criteria.radius is not None)
    assert ("selected_city_status" in stmt.selected_columns) == with_city
    assert "contact" not in sql.lower()


def test_unknown_missing_row_and_cancel_are_distinct() -> None:
    import asyncio
    from typing import cast
    from unittest.mock import AsyncMock, MagicMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from marketplace.discovery.domain.location import UnknownCityError
    from marketplace.discovery.infrastructure.search_rows import PostgresListingSearch

    session = AsyncMock(spec=AsyncSession)
    result = MagicMock()
    result.mappings.return_value.all.return_value = []
    session.execute.return_value = result
    query = PostgresListingSearch(cast(AsyncSession, session))
    with pytest.raises(UnknownCityError):
        asyncio.run(
            query.fetch(SearchRequest(SearchCriteria(city_id=CityId(UUID(int=3)))))
        )
    assert asyncio.run(query.fetch(SearchRequest(SearchCriteria()))) == ()
    session.execute.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(query.fetch(SearchRequest(SearchCriteria())))


def _raw(number: int) -> dict[str, object]:
    from datetime import UTC, datetime

    return {
        "listing_id": UUID(int=number),
        "title": "Lens",
        "description": "Private test description",
        "category": "PHOTO_VIDEO",
        "price_amount": Decimal("1.00"),
        "price_currency": "RUB",
        "price_period_unit": "DAY",
        "city_id": UUID(int=3),
        "catalog_id": UUID(int=3),
        "country_code": "RU",
        "city_name_ru": "Город",
        "city_region_name": "Область",
        "city_status": "ACTIVE",
        "merged_into_city_id": None,
        "duplicate_city_name": False,
        "photo_count": 0,
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
        "has_description": True,
        "distance_bucket_km": None,
        "status": "APPROVED",
        "content_version": 2,
        "approved_content_version": 2,
        "is_active": True,
        "is_restricted": False,
    }


@pytest.mark.parametrize(
    "corrupt",
    [
        {"listing_id": UUID(int=2)},
        {"listing_id": UUID(int=4)},
        {"description": None},
        {"catalog_id": UUID(int=100)},
        {"photo_count": True},
        {"distance_bucket_km": 3},
        {"approved_content_version": 1},
        {"content_version": True},
        {"is_restricted": True},
        {"city_status": "MERGED"},
        {"price_currency": "incorrect-private-marker"},
    ],
)
def test_corrupt_lookahead_rejects_entire_page_without_context(
    corrupt: dict[str, object],
) -> None:
    import asyncio
    from typing import cast
    from unittest.mock import AsyncMock, MagicMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from marketplace.discovery.infrastructure.search_query import (
        CombinedSearchQueryError,
    )
    from marketplace.discovery.infrastructure.search_rows import PostgresListingSearch

    session = AsyncMock(spec=AsyncSession)
    result = MagicMock()
    result.mappings.return_value.all.return_value = [_raw(2), dict(_raw(1), **corrupt)]
    session.execute.return_value = result
    query = PostgresListingSearch(cast(AsyncSession, session))
    with pytest.raises(CombinedSearchQueryError) as caught:
        asyncio.run(query.fetch(SearchRequest(SearchCriteria(), limit=1)))
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert str(caught.value) == "Combined search query failed"


def test_public_search_authorizes_before_using_adapter() -> None:
    import asyncio
    from pathlib import Path
    from runpy import run_path
    from typing import cast
    from unittest.mock import AsyncMock, MagicMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from marketplace.discovery.application.catalog import CityCatalogService
    from marketplace.discovery.application.search import (
        ListingSearchQuery,
        PublicSearch,
    )
    from marketplace.discovery.infrastructure.search_rows import PostgresListingSearch
    from marketplace.identity.application.ports import AuthorizationDeniedError
    from marketplace.identity.application.rate_limits import (
        PreventiveRateLimitService,
        RateLimitExceededError,
    )

    support = run_path(str(Path(__file__).with_name("test_public_search.py")))
    ctx = support["Scenario"]()
    session = AsyncMock(spec=AsyncSession)
    result = MagicMock()
    result.mappings.return_value.all.return_value = [_raw(1)]
    session.execute.return_value = result
    query: ListingSearchQuery = PostgresListingSearch(cast(AsyncSession, session))
    service = PublicSearch(
        identities=ctx.reads,
        access=ctx.reads,
        listings=query,
        catalog=CityCatalogService(ctx.reads),
        limits=PreventiveRateLimitService(ctx.store),
        required_versions=support["RequiredLegalVersions"]("1", "1"),
    )
    criteria = SearchCriteria()

    async def verify() -> None:
        ctx.reads.allowed = False
        with pytest.raises(AuthorizationDeniedError):
            await service.execute(actor=support["ACTOR"], criteria=criteria)
        session.execute.assert_not_awaited()
        ctx.reads.allowed = True
        for _ in range(29):
            page = await service.execute(actor=support["ACTOR"], criteria=criteria)
            assert page.items[0].listing_id.value == UUID(int=1)
        with pytest.raises(RateLimitExceededError):
            await service.execute(actor=support["ACTOR"], criteria=criteria)
        assert session.execute.await_count == 29

    asyncio.run(verify())


@pytest.mark.parametrize(
    "corrupt",
    [
        {"distance_bucket_km": 3},
        {"distance_m": float("nan")},
        {"distance_m": float("inf")},
        {"distance_m": -1.0},
        {"distance_m": None},
        {"distance_m": 10001.0},
        {"private_latitude": None},
        {"private_longitude": None},
        {"private_longitude": "bad-private-coordinate"},
    ],
)
def test_corrupt_radius_lookahead_rejects_complete_result(
    corrupt: dict[str, object], caplog: pytest.LogCaptureFixture
) -> None:
    import asyncio
    import logging
    import traceback
    from typing import cast
    from unittest.mock import AsyncMock, MagicMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.infrastructure.search_query import (
        CombinedSearchQueryError,
    )
    from marketplace.discovery.infrastructure.search_rows import PostgresListingSearch

    session = AsyncMock(spec=AsyncSession)
    result = MagicMock()
    evidence = dict(
        distance_bucket_km=1,
        distance_m=612.345678901,
        private_latitude=Decimal("12.345678"),
        private_longitude=Decimal("23.456789"),
    )
    first = dict(_raw(2), **evidence)
    second = dict(dict(_raw(1), **evidence), **corrupt)
    result.mappings.return_value.all.return_value = [first, second]
    session.execute.return_value = result
    query = PostgresListingSearch(cast(AsyncSession, session))
    criteria = SearchCriteria(
        keyword=KeywordFilter("Private test description"),
        radius=RadiusFilter(GeoPoint(Decimal("12.341234"), Decimal("23.451234")), 10),
    )
    with caplog.at_level(logging.DEBUG, logger="marketplace"):
        with pytest.raises(CombinedSearchQueryError) as caught:
            asyncio.run(query.fetch(SearchRequest(criteria, limit=1)))
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert str(caught.value) == "Combined search query failed"
    formatted = "".join(traceback.format_exception(caught.value))
    for value in (
        "12.345678",
        "23.456789",
        "12.341234",
        "23.451234",
        "612.345678901",
        "private test description",
        "Private test description",
        str(UUID(int=3)),
        "bad-private-coordinate",
    ):
        assert value not in formatted and value not in caplog.text
    session.execute.assert_awaited_once()
