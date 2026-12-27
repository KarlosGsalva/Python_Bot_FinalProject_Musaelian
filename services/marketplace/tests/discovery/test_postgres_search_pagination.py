"""Live, isolated database checks for the ordered Marketplace search port."""

import asyncio
import logging
import traceback
from collections.abc import Iterator
from dataclasses import fields, replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from typing import Any
from uuid import UUID

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.dialects.postgresql.psycopg import PGDialect_psycopg
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from marketplace.db.engine import create_database_engine, create_session_factory
from marketplace.db.settings import DatabaseSettings
from marketplace.discovery.application.catalog import CityCatalogService
from marketplace.discovery.application.search import PublicSearch
from marketplace.discovery.domain.criteria import (
    KeywordFilter,
    PriceFilter,
    SearchCriteria,
)
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    GeoPoint,
    InactiveCityError,
    UnknownCityError,
)
from marketplace.discovery.domain.radius_matching import RadiusFilter
from marketplace.discovery.domain.results import SearchRequest, SearchRow, SearchSort
from marketplace.discovery.infrastructure.repository import (
    PostgresCityCatalogRepository,
)
from marketplace.discovery.infrastructure.search_pagination import build_page_query
from marketplace.discovery.infrastructure.search_query import CombinedSearchQueryError
from marketplace.discovery.infrastructure.search_rows import PostgresListingSearch
from marketplace.discovery.infrastructure.tables import city_catalog
from marketplace.identity.application.rate_limits import PreventiveRateLimitService
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.values import UserId
from marketplace.identity.infrastructure.repository import PostgresIdentityRepository
from marketplace.identity.infrastructure.uow import PostgresIdentityUnitOfWork
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.values import ListingCategory
from marketplace.listings.infrastructure.tables import listings

pytestmark = [pytest.mark.postgres, pytest.mark.postgis]
# Reuse the same isolated role/transaction setup and listing seed as combined search.
_support = run_path(str(Path(__file__).with_name("test_postgres_combined_search.py")))
migrator = _support["migrator"]
_reader = _support["_reader"]
_listing = _support["_listing_row"]
_candidate = _support["_to_candidate"]
NOW = _support["NOW"]
CITY = CityCatalogEntry(_support["CITY_MOSCOW"], "RU", "Москва", "Москва")
ORIGIN = GeoPoint(Decimal(0), Decimal(0))
PRICE = PriceFilter(Currency.RUB, RentalPeriodUnit.DAY)
RADIUS = RadiusFilter(ORIGIN, 10)
SIZES = (999, 1000, 1001, 1021)
LIMITS = (1, 3, 5, 20)


def _records(count: int) -> list[dict[str, Any]]:
    rows = []
    for i in range(1, count + 1):
        # Even with identical bands, newer/larger IDs can have larger exact distances.
        lon = Decimal(("0.001", "0.007", "0.012", "0.023")[i % 4])
        row = _listing(
            i,
            price=RentalPrice(Decimal(i % 11), Currency.RUB, RentalPeriodUnit.DAY),
            point=GeoPoint(Decimal(0), lon),
        )
        row["created_at"] = NOW + timedelta(seconds=i % 3)
        row["updated_at"] = row["created_at"]
        rows.append(row)
    return rows


def _reference(
    records: list[dict[str, Any]], request: SearchRequest
) -> list[SearchRow]:
    rows = []
    for record in records:
        candidate = _candidate(record)
        distance = (
            ORIGIN.distance_m_to(candidate.location.coordinates)
            if request.criteria.radius
            else None
        )
        rows.append(
            SearchRow(
                candidate,
                ListingCategory.PHOTO_VIDEO,
                record["created_at"],
                CITY,
                False,
                0,
                distance,
            )
        )
    # Rank the immutable complete fixture once, rather than re-sorting it on every page.
    return [row for row, _ in request._rank(rows)]


def _assert_page(
    req: SearchRequest, rows: tuple[SearchRow, ...], reference: list[SearchRow]
) -> None:
    page = req.page(rows)
    start, stop = req.offset, req.offset + req.fetch_limit - 1
    expected = reference[start:stop]
    assert [item.listing_id for item in page.items] == [
        r.candidate.availability.listing_id for r in expected
    ]
    assert [row.candidate.availability.listing_id for row in rows] == [
        row.candidate.availability.listing_id for row in reference[start : stop + 1]
    ]
    assert [item.distance_bucket_km for item in page.items] == [
        item.distance_bucket_km
        for r in expected
        if (item := r.summary(req.criteria)) is not None
    ]
    assert page.next_offset == (stop if stop < min(1000, len(reference)) else None)
    assert page.navigation_limit_reached is (stop == 1000 and len(reference) > 1000)


@pytest.mark.parametrize("size", SIZES)
def test_ordered_navigation_against_reference(
    migrator: sa.Engine, database_settings: DatabaseSettings, size: int
) -> None:
    records = _records(size)
    with migrator.begin() as writer:
        writer.execute(listings.insert(), records)

    async def verify() -> None:
        async with _reader(database_settings) as session:
            query = PostgresListingSearch(session)
            completed = set()
            for sort in SearchSort:
                criteria = SearchCriteria(
                    price=PRICE
                    if sort in (SearchSort.PRICE_ASC, SearchSort.PRICE_DESC)
                    else None,
                    radius=RADIUS if sort is SearchSort.DISTANCE_ASC else None,
                )
                reference = _reference(records, SearchRequest(criteria, sort))
                assert len(reference) == size
                for limit in LIMITS:
                    req = SearchRequest(criteria, sort, limit)
                    for offset in (*range(0, min(size, 1000), limit), 1, 997, 999):
                        current = replace(req, offset=offset)
                        _assert_page(current, await query.fetch(current), reference)
                    completed.add((limit, sort))
            assert completed == {
                (limit, sort) for limit in LIMITS for sort in SearchSort
            }

    asyncio.run(verify())


class _AllowOwnerSearch:
    async def may_search(self, user_id: UserId) -> bool:
        return user_id == _OWN_USER


_OWN_USER = UserId(UUID(int=92401))
_OWN_ACTOR = _support["OWNER_ACTOR"]
_VERSIONS = _support["VERSIONS"]
_STORE = run_path(str(Path(__file__).parents[1] / "identity" / "fake_rate_limits.py"))[
    "InMemoryRateLimitStore"
]
_PRIVATE_POINT = GeoPoint(Decimal("0.001234"), Decimal("0.005678"))
_PRIVATE_CENTER = GeoPoint(Decimal("0.002345"), Decimal("0.006789"))
_KEYWORD = "ёлка %_ private query marker"


async def _register_search_owner(settings: DatabaseSettings) -> None:
    engine = create_database_engine(settings)
    try:
        sessions = create_session_factory(engine)
        await IdentityService(
            lambda: PostgresIdentityUnitOfWork(sessions, clock=lambda: NOW),
            user_id_factory=lambda: _OWN_USER,
            clock=lambda: NOW,
        ).register(
            actor=_OWN_ACTOR,
            display_name="Search owner",
            accepted_terms_version=_VERSIONS.terms_version,
            acknowledged_privacy_notice_version=_VERSIONS.privacy_notice_version,
            required_versions=_VERSIONS,
        )
    finally:
        await engine.dispose()


async def _assert_own_listing(settings: DatabaseSettings) -> None:
    # Actual persisted identity, catalog and listing repositories; permission
    # and rate-limit storage use controlled in-memory test doubles.
    async with _reader(settings) as session:
        identities = PostgresIdentityRepository(session, clock=lambda: NOW)
        user = await identities.get_by_telegram_user_id(_OWN_ACTOR.telegram_user_id)
        assert user is not None and user.user_id == _OWN_USER
        result = await session.execute(
            sa.select(listings.c.listing_id, listings.c.owner_user_id)
        )
        owners = {row.listing_id: row.owner_user_id for row in result.all()}
        assert owners[UUID(int=2)] == user.user_id.value
        assert owners[UUID(int=3)] != user.user_id.value
        service = PublicSearch(
            identities=identities,
            access=_AllowOwnerSearch(),
            listings=PostgresListingSearch(session),
            catalog=CityCatalogService(PostgresCityCatalogRepository(session)),
            limits=PreventiveRateLimitService(_STORE(lambda: NOW)),
            required_versions=_VERSIONS,
        )
        result = await service.execute(actor=_OWN_ACTOR, criteria=SearchCriteria())
        ids = {item.listing_id.value for item in result.items}
        assert ids == set(owners)
        assert UUID(int=2) in ids and UUID(int=3) in ids


def _assert_private_absence(secrets: tuple[str, ...], *texts: str) -> None:
    for secret in secrets:
        assert all(secret not in text for text in texts)


async def _assert_radius_failure(
    session: AsyncSession,
    query: PostgresListingSearch,
    req: SearchRequest,
    caplog: pytest.LogCaptureFixture,
    secrets: tuple[str, ...],
) -> None:
    with pytest.raises(DBAPIError):
        await session.execute(sa.text("SELECT 1 / 0"))
    with pytest.raises(CombinedSearchQueryError) as caught:
        await query.fetch(req)
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert str(caught.value) == "Combined search query failed"
    formatted = "".join(traceback.format_exception(caught.value))
    _assert_private_absence(
        secrets + ("InFailedSqlTransaction", "SELECT", "psycopg.errors"), formatted
    )
    _assert_private_absence(secrets, caplog.text)


def test_all_filters_and_public_projection(
    migrator: sa.Engine,
    database_settings: DatabaseSettings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    price = RentalPrice(Decimal(0), Currency.RUB, RentalPeriodUnit.DAY)
    city = _support["CITY_DUP_A"]
    matched = _listing(
        2,
        title="Ёлка %_ Lens",
        description="private query marker",
        price=price,
        city_id=city,
        point=_PRIVATE_POINT,
    )
    asyncio.run(_register_search_owner(database_settings))
    matched["owner_user_id"] = _OWN_USER.value
    rows = [
        matched,
        _listing(
            3,
            title="Елка XX Lens",
            description="private query marker",
            price=price,
            city_id=city,
            point=ORIGIN,
        ),
        _listing(
            4,
            title="Елка %_ Lens",
            description="private query marker",
            city_id=city,
            point=ORIGIN,
        ),
        _listing(
            5,
            title="Елка %_ Lens",
            description="private query marker",
            price=price,
            city_id=city,
            point=None,
        ),
        _listing(
            6,
            title="Елка %_ Lens",
            description="private query marker",
            price=price,
            city_id=_support["CITY_MERGED"],
            point=ORIGIN,
        ),
    ]
    with migrator.begin() as writer:
        writer.execute(listings.insert(), rows)
    criteria = SearchCriteria(
        city_id=city,
        keyword=KeywordFilter(_KEYWORD),
        price=replace(PRICE, max_amount=Decimal(0)),
        radius=RadiusFilter(_PRIVATE_CENTER, 10),
    )

    async def verify() -> None:
        async with _reader(database_settings) as session:
            query = PostgresListingSearch(session)
            req = SearchRequest(criteria)
            (row,) = await query.fetch(req)
            (public,) = req.page((row,)).items
            assert (
                public.listing_id.value == UUID(int=2)
                and public.distance_bucket_km == 1
            )
            assert public.city_label == "Железногорск, Курская область"
            assert {f.name for f in fields(public)} == {
                "listing_id",
                "title",
                "category",
                "price",
                "city_label",
                "photo_count",
                "created_at",
                "distance_bucket_km",
            }
            assert row.candidate.location.coordinates == _PRIVATE_POINT
            assert row.distance_m is not None and row.distance_m > 0
            secrets = (
                str(_PRIVATE_POINT.latitude),
                str(_PRIVATE_POINT.longitude),
                str(_PRIVATE_CENTER.latitude),
                str(_PRIVATE_CENTER.longitude),
                str(row.distance_m),
                _KEYWORD,
                "private query marker",
                str(city.value),
                str(_OWN_USER.value),
            )
            _assert_private_absence(
                secrets, repr(public), repr(req.page((row,))), repr(row), caplog.text
            )
            plain = await query.fetch(SearchRequest(SearchCriteria()))
            assert len(plain) == len(rows) and all(
                r.distance_m is None and r.candidate.location.coordinates is None
                for r in plain
            )
            assert not await query.fetch(replace(req, offset=999))
            for city_id, error in (
                (_support["CITY_RETIRED"], InactiveCityError),
                (CityId(UUID(int=99999)), UnknownCityError),
            ):
                with pytest.raises(error):
                    await query.fetch(
                        SearchRequest(SearchCriteria(city_id=city_id), offset=999)
                    )
            await _assert_radius_failure(session, query, req, caplog, secrets)

    with (
        caplog.at_level(logging.DEBUG, logger="marketplace"),
        caplog.at_level(logging.INFO, logger="sqlalchemy.engine"),
    ):
        asyncio.run(verify())
    assert "[SQL parameters hidden due to hide_parameters=True]" in caplog.text
    asyncio.run(_assert_own_listing(database_settings))


def test_visibility_and_catalog_transitions(
    migrator: sa.Engine, database_settings: DatabaseSettings
) -> None:
    with migrator.begin() as conn:
        conn.execute(listings.insert(), [_listing(i) for i in (1, 2, 3)])

    async def verify() -> None:
        async with _reader(database_settings) as reader:
            query = PostgresListingSearch(reader)
            req = SearchRequest(SearchCriteria(city_id=CITY.city_id), limit=1, offset=1)

            async def ids() -> list[int]:
                return [
                    item.listing_id.value.int
                    for item in req.page(await query.fetch(req)).items
                ]

            edit = listings.update().where(listings.c.listing_id == UUID(int=2))
            assert await ids() == [2]
            for change in (
                {"is_active": False},
                {"is_restricted": True},
                {
                    "content_version": 2,
                    "approved_content_version": None,
                    "status": "DRAFT",
                    "title": "Edited camera",
                    "normalized_title": "edited camera",
                    "is_active": False,
                },
            ):
                with migrator.connect() as writer:
                    writer.execute(edit.values(**change))
                    assert await ids() == [2]
                    writer.rollback()
                assert await ids() == [2]
                with migrator.begin() as writer:
                    writer.execute(edit.values(**change))
                assert await ids() == [1]
                with migrator.begin() as writer:
                    writer.execute(
                        edit.values(
                            status="APPROVED",
                            is_active=True,
                            is_restricted=False,
                            approved_content_version=listings.c.content_version,
                        )
                    )
                assert await ids() == [2]
            with migrator.begin() as writer:
                writer.execute(
                    listings.delete().where(listings.c.listing_id == UUID(int=2))
                )
            assert await ids() == [1]
            for status, target in (
                ("RETIRED", None),
                ("MERGED", _support["CITY_DUP_A"].value),
            ):
                with migrator.begin() as writer:
                    writer.execute(
                        city_catalog.update()
                        .where(city_catalog.c.city_id == CITY.city_id.value)
                        .values(status=status, merged_into_city_id=target)
                    )
                with pytest.raises(InactiveCityError):
                    await query.fetch(replace(req, offset=999))

    asyncio.run(verify())


_SUFFIXES = ("newest", "city_newest", "price_asc", "price_desc")
_INDEXES = tuple("ix_listings_public_" + name for name in _SUFFIXES)


def _protected_state(conn: sa.Connection) -> tuple[object, ...]:
    return (
        conn.execute(
            sa.text(
                "SELECT listing_id, title, normalized_title, description, normalized_description FROM marketplace.listings ORDER BY listing_id"
            )
        ).all(),
        conn.execute(
            sa.text(
                "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid='marketplace.listings'::regclass ORDER BY conname"
            )
        ).all(),
        conn.execute(
            sa.text(
                "SELECT relowner::regrole::text, relacl FROM pg_class WHERE oid='marketplace.listings'::regclass"
            )
        ).one(),
        conn.execute(
            sa.text(
                "SELECT pg_get_indexdef('marketplace.ix_listings_public_eligible_location'::regclass), pg_get_indexdef('marketplace.ix_listings_public_eligible'::regclass)"
            )
        ).one(),
    )


def _ordering_metadata(conn: sa.Connection) -> list[sa.Row[*tuple[Any, ...]]]:
    return list(
        conn.execute(
            sa.text("""
        SELECT c.relname, c.relowner::regrole::text, am.amname,
               i.indisvalid, i.indisready, i.indisunique,
               pg_get_expr(i.indpred, i.indrelid),
               ARRAY(SELECT pg_get_indexdef(i.indexrelid,n,true)
                     FROM generate_series(1,i.indnkeyatts) n),
               i.indoption::smallint[]
        FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
        JOIN pg_am am ON am.oid=c.relam
        WHERE i.indrelid='marketplace.listings'::regclass AND c.relname=ANY(:names)
        ORDER BY c.relname
    """),
            {"names": list(_INDEXES)},
        )
    )


def _assert_indexes(conn: sa.Connection) -> None:
    metadata = _ordering_metadata(conn)
    assert len(metadata) == 4
    predicate = conn.scalar(
        sa.text(
            "SELECT pg_get_expr(indpred,indrelid) FROM pg_index WHERE indexrelid='marketplace.ix_listings_public_eligible'::regclass"
        )
    )
    for name, owner, am, valid, ready, unique, pred, keys, opts in metadata:
        assert (owner, am, valid, ready, unique, pred) == (
            "marketplace_migrator",
            "btree",
            True,
            True,
            False,
            predicate,
        )
        leading = ["city_id"] if name.endswith("city_newest") else []
        if "price" in name:
            leading = ["price_currency", "price_period_unit", "price_amount"]
        assert keys == leading + ["created_at", "listing_id"]
        # DESC has bit 0 set (and the default NULLS FIRST bit).
        expected = [False] * len(leading) + [True, True]
        if name.endswith("price_desc"):
            expected[2] = True
        assert [bool(int(option) & 1) for option in opts] == expected


def test_populated_ordering_index_migration(migrator: sa.Engine) -> None:
    cfg = _support["_alembic_config"]()
    command.downgrade(cfg, "0010")
    with migrator.begin() as writer:
        writer.execute(listings.insert(), _records(6))
        before = _protected_state(writer)
        assert not _ordering_metadata(writer)
    for rev in ("0011", "0010", "0011"):
        (command.upgrade if rev == "0011" else command.downgrade)(cfg, rev)
        with migrator.begin() as conn:
            assert _protected_state(conn) == before
            if rev == "0011":
                _assert_indexes(conn)
            else:
                assert not _ordering_metadata(conn)


def _index_cases() -> Iterator[tuple[str, SearchRequest]]:
    yield _INDEXES[0], SearchRequest(SearchCriteria())
    yield _INDEXES[1], SearchRequest(SearchCriteria(city_id=CITY.city_id))
    for name, sort in zip(
        _INDEXES[2:], (SearchSort.PRICE_ASC, SearchSort.PRICE_DESC), strict=True
    ):
        yield name, SearchRequest(SearchCriteria(price=PRICE), sort)


def _plan_fixture(migrator: sa.Engine) -> None:
    with migrator.begin() as writer:
        # Heterogeneous units and catalog membership make binding index keys observable.
        records = _records(16000)
        for i, record in enumerate(records):
            if i % 17:
                record["city_id"] = _support["CITY_DUP_A"].value
            if i % 13:
                record["price_currency"] = Currency.EUR.value
            if i % 3:
                record["price_period_unit"] = RentalPeriodUnit.HOUR.value
        writer.execute(listings.insert(), records)
        writer.execute(sa.text("ANALYZE marketplace.listings"))


def _explain(conn: sa.Connection, req: SearchRequest, generic: bool) -> dict[str, Any]:
    stmt = build_page_query(req)
    compiled = stmt.compile(dialect=PGDialect_psycopg(paramstyle="numeric_dollar"))
    assert compiled.positiontup
    stmt_name = "ordered_plan"
    conn.exec_driver_sql(f"PREPARE {stmt_name} AS {compiled}")
    names = compiled.positiontup
    # EXECUTE only synthetic, fixed test parameters; no runtime string interpolation.
    sql_values = [
        sa.literal(compiled.params[name])
        .compile(dialect=PGDialect_psycopg(), compile_kwargs={"literal_binds": True})
        .string
        for name in names
    ]
    args = ", ".join(sql_values)
    payload = conn.exec_driver_sql(
        f"EXPLAIN (FORMAT JSON) EXECUTE {stmt_name}({args})"
    ).scalar_one()
    types, g, c = conn.exec_driver_sql(
        "SELECT parameter_types::text[],generic_plans,custom_plans FROM pg_prepared_statements WHERE name='ordered_plan'"
    ).one()
    assert (g, c) == ((1, 0) if generic else (0, 1))
    by_name = dict(zip(names, types, strict=True))
    if req.criteria.price:
        assert by_name["price_currency"] == "character"
        assert by_name["price_period_unit"] == "character varying"
    conn.exec_driver_sql(f"DEALLOCATE {stmt_name}")
    return payload[0]["Plan"]


@pytest.mark.parametrize("generic", [False, True], ids=["default", "generic"])
def test_bound_ordering_plans(
    migrator: sa.Engine, database_settings: DatabaseSettings, generic: bool
) -> None:
    _plan_fixture(migrator)
    engine = sa.create_engine(database_settings.database_url, hide_parameters=True)
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("SET TRANSACTION READ ONLY"))
            conn.execute(sa.text("SET LOCAL search_path=''"))
            assert conn.scalar(sa.text("SELECT current_user")) == "marketplace_app"
            if generic:
                conn.execute(sa.text("SET LOCAL plan_cache_mode=force_generic_plan"))
            for name, req in _index_cases():
                root = _explain(conn, req, generic)
                nodes = list(_support["_plan_nodes"](root))
                _assert_index_order(nodes, name, req)
    finally:
        engine.dispose()


def _assert_index_order(
    nodes: list[dict[str, Any]], name: str, req: SearchRequest
) -> None:
    # Sorting already bounded rows for final presentation is legitimate.
    # An unbounded sort below LIMIT would not demonstrate index-backed ordering.
    (limit,) = [node for node in nodes if node["Node Type"] == "Limit"]
    below = list(_support["_plan_nodes"](limit))
    scans = [n for n in below if n.get("Index Name") == name]
    assert len(scans) == 1, (
        name,
        [(n["Node Type"], n.get("Index Name")) for n in below],
    )
    assert scans[0]["Node Type"] in {"Index Scan", "Index Only Scan"}
    assert scans[0]["Scan Direction"] == "Forward"
    assert not any(n["Node Type"] in {"Sort", "Incremental Sort"} for n in below)
    cond = scans[0].get("Index Cond", "")
    if req.criteria.price:
        assert "price_currency" in cond and "price_period_unit" in cond
    if req.criteria.city_id:
        assert "city_id" in cond
