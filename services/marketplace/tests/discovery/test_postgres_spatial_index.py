"""Live PostgreSQL/PostGIS verification for revision 0009 listing spatial index."""

import asyncio
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from psycopg.errors import InsufficientPrivilege
from sqlalchemy import create_engine, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.base import Executable
from sqlalchemy.sql.compiler import SQLCompiler
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.types import UserDefinedType

from marketplace.db.engine import create_database_engine, create_session_factory
from marketplace.db.settings import DatabaseSettings, migration_url_from_env
from marketplace.listings.infrastructure.tables import listings

pytestmark = [pytest.mark.postgres, pytest.mark.postgis]

INDEX_NAME = "ix_listings_public_eligible_location"
NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
USER_ID = UUID("00000000-0000-0000-0000-000000000101")
CITY_ID = UUID("00000000-0000-0000-0000-000000000201")
SUBMISSION_ID = UUID("00000000-0000-0000-0000-000000000301")


class _Geography(UserDefinedType[object]):
    cache_ok = True

    def get_col_spec(self, **kw: object) -> str:
        return "public.geography"


class _Geometry(UserDefinedType[object]):
    cache_ok = True

    def get_col_spec(self, **kw: object) -> str:
        return "public.geometry"


class _ExplainJson(Executable, ClauseElement):
    inherit_cache = False

    def __init__(self, statement: sa.Select[UUID]) -> None:
        self.statement = statement


@compiles(_ExplainJson, "postgresql")
def _compile_explain_json(
    element: _ExplainJson, compiler: SQLCompiler, **kw: object
) -> str:
    return "EXPLAIN (FORMAT JSON) " + compiler.process(element.statement, **kw)


def _listing_geography() -> sa.ColumnElement[object]:
    point = sa.func.public.ST_SetSRID(
        sa.func.public.ST_MakePoint(
            sa.cast(listings.c.private_longitude, sa.Double),
            sa.cast(listings.c.private_latitude, sa.Double),
        ),
        sa.literal_column("4326"),
    )
    return sa.cast(point, _Geography())


def _eligible_with_coordinates() -> sa.ColumnElement[bool]:
    return sa.and_(
        listings.c.status == "APPROVED",
        listings.c.is_active == sa.true(),
        listings.c.approved_content_version == listings.c.content_version,
        listings.c.is_restricted == sa.false(),
        listings.c.private_latitude.is_not(None),
        listings.c.private_longitude.is_not(None),
    )


def _radius_query(
    *, center_lat: Decimal, center_lon: Decimal, radius_m: float
) -> sa.Select[UUID]:
    center = sa.cast(
        sa.func.public.ST_SetSRID(
            sa.func.public.ST_MakePoint(
                sa.bindparam("center_lon", float(center_lon), type_=sa.Double),
                sa.bindparam("center_lat", float(center_lat), type_=sa.Double),
            ),
            sa.literal_column("4326"),
        ),
        _Geography(),
    )
    return (
        sa.select(listings.c.listing_id)
        .where(
            _eligible_with_coordinates(),
            sa.func.public.ST_DWithin(
                _listing_geography(),
                center,
                sa.bindparam("radius_m", radius_m, type_=sa.Double),
                sa.literal_column("false"),
            ),
        )
        .order_by(listings.c.listing_id)
    )


def _alembic_config() -> Config:
    return Config(Path(__file__).resolve().parents[2] / "alembic.ini")


def _migrator_sql(statement: str, **values: object) -> list[tuple[object, ...]]:
    engine = create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    try:
        with engine.begin() as connection:
            result = connection.execute(text(statement), values)
            return [tuple(row) for row in result] if result.returns_rows else []
    finally:
        engine.dispose()


def _seed_user_and_city() -> None:
    _migrator_sql(
        "INSERT INTO marketplace.users "
        "(user_id, telegram_user_id, display_name, created_at, updated_at) "
        "VALUES (:user_id, 77001, 'Owner', :now, :now)",
        user_id=USER_ID,
        now=NOW,
    )
    _migrator_sql(
        "INSERT INTO marketplace.city_catalog "
        "(city_id, country_code, name_ru, region_name, created_at, updated_at) "
        "VALUES (:city_id, 'RU', 'Москва', 'Москва', :now, :now)",
        city_id=CITY_ID,
        now=NOW,
    )


def _insert_listing(
    listing_id: UUID,
    *,
    latitude: Decimal | None,
    longitude: Decimal | None,
    status: str = "APPROVED",
    is_active: bool = True,
    is_restricted: bool = False,
    content_version: int = 1,
    approved_content_version: int | None = 1,
    active_submission_id: UUID | None = None,
) -> None:
    _migrator_sql(
        "INSERT INTO marketplace.listings ("
        "listing_id, owner_user_id, status, title, normalized_title, city_id, "
        "private_latitude, private_longitude, content_version, "
        "approved_content_version, is_active, is_restricted, "
        "active_submission_id, created_at, updated_at"
        ") VALUES ("
        ":listing_id, :owner_user_id, :status, 'Camera Lens', 'camera lens', :city_id, "
        ":lat, :lon, :content_version, :approved_content_version, "
        ":is_active, :is_restricted, :active_submission_id, :now, :now"
        ")",
        listing_id=listing_id,
        owner_user_id=USER_ID,
        status=status,
        city_id=CITY_ID,
        lat=latitude,
        lon=longitude,
        content_version=content_version,
        approved_content_version=approved_content_version,
        is_active=is_active,
        is_restricted=is_restricted,
        active_submission_id=active_submission_id,
        now=NOW,
    )


def _iter_plan_nodes(node: dict[str, object]) -> Iterator[dict[str, object]]:
    yield node
    children = node.get("Plans")
    if isinstance(children, list):
        for child in children:
            if isinstance(child, dict):
                yield from _iter_plan_nodes(child)


@pytest.fixture
def spatial_database(database_settings: DatabaseSettings) -> Iterator[DatabaseSettings]:
    command.upgrade(_alembic_config(), "head")
    cleanup = (
        "TRUNCATE marketplace.listing_photos, marketplace.listings, "
        "marketplace.city_catalog, marketplace.users CASCADE"
    )
    _migrator_sql(cleanup)
    try:
        yield database_settings
    finally:
        command.upgrade(_alembic_config(), "head")
        _migrator_sql(cleanup)


@pytest.mark.usefixtures("spatial_database")
def test_spatial_index_catalog_metadata_and_predicate() -> None:
    engine = create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    try:
        with engine.begin() as connection:
            connection.execute(text("SET LOCAL search_path = ''"))
            rows = [
                tuple(row)
                for row in connection.execute(
                    text(
                        "SELECT "
                        "  idx.relowner::regrole::text, "
                        "  am.amname, "
                        "  i.indisvalid, "
                        "  i.indisready, "
                        "  i.indisunique, "
                        "  i.indnatts, "
                        "  pg_catalog.pg_get_expr(i.indexprs, i.indrelid), "
                        "  pg_catalog.pg_get_expr(i.indpred, i.indrelid) "
                        "FROM pg_catalog.pg_index i "
                        "JOIN pg_catalog.pg_class idx ON idx.oid = i.indexrelid "
                        "JOIN pg_catalog.pg_class tbl ON tbl.oid = i.indrelid "
                        "JOIN pg_catalog.pg_namespace ns ON ns.oid = tbl.relnamespace "
                        "JOIN pg_catalog.pg_am am ON am.oid = idx.relam "
                        "WHERE ns.nspname = 'marketplace' "
                        "  AND tbl.relname = 'listings' "
                        "  AND idx.relname = :index_name"
                    ),
                    {"index_name": INDEX_NAME},
                )
            ]
    finally:
        engine.dispose()
    assert len(rows) == 1
    owner, access_method, is_valid, is_ready, is_unique, natts, expr, pred = rows[0]
    assert (owner, access_method, is_valid, is_ready, is_unique, natts) == (
        "marketplace_migrator",
        "gist",
        True,
        True,
        False,
        1,
    )
    assert expr == (
        "(public.st_setsrid(public.st_makepoint("
        "(private_longitude)::double precision, "
        "(private_latitude)::double precision"
        "), 4326))::public.geography"
    )
    assert pred == (
        "(((status)::text = 'APPROVED'::text) "
        "AND (is_active = true) "
        "AND (approved_content_version = content_version) "
        "AND (is_restricted = false) "
        "AND (private_latitude IS NOT NULL) "
        "AND (private_longitude IS NOT NULL))"
    )


def test_axis_order_srid_and_boundary_coordinates(
    spatial_database: DatabaseSettings,
) -> None:
    _seed_user_and_city()
    moscow_id = UUID("00000000-0000-0000-0000-000000001001")
    zero_id = UUID("00000000-0000-0000-0000-000000001002")
    city_only_id = UUID("00000000-0000-0000-0000-000000001003")
    bounds = (
        (UUID("00000000-0000-0000-0000-000000001004"), Decimal("-90"), Decimal("-180")),
        (UUID("00000000-0000-0000-0000-000000001005"), Decimal("90"), Decimal("180")),
        (UUID("00000000-0000-0000-0000-000000001006"), Decimal("-90"), Decimal("180")),
        (UUID("00000000-0000-0000-0000-000000001007"), Decimal("90"), Decimal("-180")),
    )
    _insert_listing(
        moscow_id, latitude=Decimal("55.755800"), longitude=Decimal("37.617300")
    )
    _insert_listing(zero_id, latitude=Decimal("0"), longitude=Decimal("0"))
    _insert_listing(city_only_id, latitude=None, longitude=None)
    for listing_id, lat, lon in bounds:
        _insert_listing(listing_id, latitude=lat, longitude=lon)

    async def verify() -> None:
        engine = create_database_engine(spatial_database)
        try:
            async with create_session_factory(engine).begin() as session:
                await session.execute(text("SET TRANSACTION READ ONLY"))
                await session.execute(text("SET LOCAL search_path = ''"))
                geom = sa.cast(_listing_geography(), _Geometry())
                row = (
                    await session.execute(
                        sa.select(
                            sa.func.public.ST_X(geom),
                            sa.func.public.ST_Y(geom),
                            sa.func.public.ST_SRID(geom),
                        ).where(listings.c.listing_id == moscow_id)
                    )
                ).one()
                assert row == (pytest.approx(37.6173), pytest.approx(55.7558), 4326)
                zero_matches = list(
                    await session.scalars(
                        _radius_query(
                            center_lat=Decimal("0"),
                            center_lon=Decimal("0"),
                            radius_m=1000.0,
                        )
                    )
                )
                assert zero_matches == [zero_id]
                eligible_ids = set(
                    await session.scalars(
                        sa.select(listings.c.listing_id).where(
                            _eligible_with_coordinates()
                        )
                    )
                )
                assert city_only_id not in eligible_ids
                assert eligible_ids == {
                    moscow_id,
                    zero_id,
                    *(item[0] for item in bounds),
                }
        finally:
            await engine.dispose()

    asyncio.run(verify())


def test_planner_uses_spatial_gist_index_with_bound_parameters(
    spatial_database: DatabaseSettings,
) -> None:
    _seed_user_and_city()
    in_radius_id = UUID("00000000-0000-0000-0000-000000002001")
    far_id = UUID("00000000-0000-0000-0000-000000002002")
    city_only_id = UUID("00000000-0000-0000-0000-000000002003")
    draft_id = UUID("00000000-0000-0000-0000-000000002004")
    pending_id = UUID("00000000-0000-0000-0000-000000002005")
    rejected_id = UUID("00000000-0000-0000-0000-000000002006")
    inactive_id = UUID("00000000-0000-0000-0000-000000002007")
    restricted_id = UUID("00000000-0000-0000-0000-000000002008")

    near_lat, near_lon = Decimal("55.760000"), Decimal("37.620000")
    _insert_listing(in_radius_id, latitude=near_lat, longitude=near_lon)
    _insert_listing(
        far_id, latitude=Decimal("59.937500"), longitude=Decimal("30.308600")
    )
    _migrator_sql(
        "INSERT INTO marketplace.listings ("
        "listing_id, owner_user_id, status, title, normalized_title, city_id, "
        "private_latitude, private_longitude, content_version, "
        "approved_content_version, is_active, is_restricted, created_at, updated_at"
        ") SELECT "
        "gen_random_uuid(), :owner_user_id, 'APPROVED', 'Far Item ' || g, "
        "'far item ' || g, :city_id, "
        "(50.0 + (g % 15) * 0.2)::numeric(8, 6), "
        "(30.0 + (g / 15) * 0.2)::numeric(9, 6), "
        "1, 1, TRUE, FALSE, :now, :now "
        "FROM generate_series(1, 250) AS g",
        owner_user_id=USER_ID,
        city_id=CITY_ID,
        now=NOW,
    )
    _insert_listing(city_only_id, latitude=None, longitude=None)
    _insert_listing(
        draft_id,
        latitude=near_lat,
        longitude=near_lon,
        status="DRAFT",
        is_active=False,
        approved_content_version=None,
    )
    _insert_listing(
        pending_id,
        latitude=near_lat,
        longitude=near_lon,
        status="PENDING_MODERATION",
        is_active=False,
        approved_content_version=None,
        active_submission_id=SUBMISSION_ID,
    )
    _insert_listing(
        rejected_id,
        latitude=near_lat,
        longitude=near_lon,
        status="REJECTED",
        is_active=False,
        approved_content_version=None,
    )
    _insert_listing(inactive_id, latitude=near_lat, longitude=near_lon, is_active=False)
    _insert_listing(
        restricted_id, latitude=near_lat, longitude=near_lon, is_restricted=True
    )
    _migrator_sql("ANALYZE marketplace.listings")

    statement = _radius_query(
        center_lat=Decimal("55.755800"),
        center_lon=Decimal("37.617300"),
        radius_m=5000.0,
    )
    compiled = statement.compile(dialect=postgresql.dialect())
    assert ":center_lon" not in str(compiled)
    assert compiled.params == {
        "center_lon": 37.6173,
        "center_lat": 55.7558,
        "radius_m": 5000.0,
        "status_1": "APPROVED",
    }

    async def verify() -> None:
        engine = create_database_engine(spatial_database)
        try:
            async with create_session_factory(engine).begin() as session:
                await session.execute(text("SET TRANSACTION READ ONLY"))
                await session.execute(text("SET LOCAL search_path = ''"))
                await session.execute(text("SET LOCAL enable_seqscan = off"))
                plan_payload = (
                    await session.execute(_ExplainJson(statement))
                ).scalar_one()
                assert isinstance(plan_payload, list) and len(plan_payload) == 1
                root_plan = plan_payload[0]["Plan"]
                assert isinstance(root_plan, dict)
                all_nodes = list(_iter_plan_nodes(root_plan))
                spatial_nodes = [
                    node for node in all_nodes if node.get("Index Name") == INDEX_NAME
                ]
                assert spatial_nodes, f"Expected {INDEX_NAME} in plan: {plan_payload}"
                assert any(
                    node.get("Node Type") in {"Index Scan", "Bitmap Index Scan"}
                    and isinstance(index_cond := node.get("Index Cond"), str)
                    and "&&" in index_cond
                    and "_st_expand" in index_cond.lower()
                    for node in spatial_nodes
                ), f"Expected spatial Index Cond on {INDEX_NAME}: {spatial_nodes}"
                assert any(
                    isinstance(plan_filter := node.get("Filter"), str)
                    and "st_dwithin" in plan_filter.lower()
                    and "false)" in plan_filter.lower()
                    for node in all_nodes
                ), f"Expected spherical ST_DWithin recheck in plan: {plan_payload}"

                matched = list(await session.scalars(statement))
                assert matched == [in_radius_id]
        finally:
            await engine.dispose()

    asyncio.run(verify())


def test_eligibility_transitions_and_populated_round_trip(
    spatial_database: DatabaseSettings,
) -> None:
    _seed_user_and_city()
    listing_id = UUID("00000000-0000-0000-0000-000000003001")
    city_only_id = UUID("00000000-0000-0000-0000-000000003002")
    lat, lon = Decimal("55.755800"), Decimal("37.617300")
    _insert_listing(listing_id, latitude=lat, longitude=lon)
    _insert_listing(city_only_id, latitude=None, longitude=None)

    query = _radius_query(center_lat=lat, center_lon=lon, radius_m=1000.0)

    async def fetch_ids() -> list[UUID]:
        engine = create_database_engine(spatial_database)
        try:
            async with create_session_factory(engine).begin() as session:
                await session.execute(text("SET TRANSACTION READ ONLY"))
                await session.execute(text("SET LOCAL search_path = ''"))
                return list(await session.scalars(query))
        finally:
            await engine.dispose()

    assert asyncio.run(fetch_ids()) == [listing_id]
    _migrator_sql(
        "UPDATE marketplace.listings SET is_restricted = TRUE "
        "WHERE listing_id = :listing_id",
        listing_id=listing_id,
    )
    assert asyncio.run(fetch_ids()) == []
    _migrator_sql(
        "UPDATE marketplace.listings SET is_restricted = FALSE, is_active = FALSE "
        "WHERE listing_id = :listing_id",
        listing_id=listing_id,
    )
    assert asyncio.run(fetch_ids()) == []
    _migrator_sql(
        "UPDATE marketplace.listings SET is_active = TRUE "
        "WHERE listing_id = :listing_id",
        listing_id=listing_id,
    )
    assert asyncio.run(fetch_ids()) == [listing_id]

    before_rows = _migrator_sql(
        "SELECT listing_id, private_latitude, private_longitude "
        "FROM marketplace.listings ORDER BY listing_id"
    )
    config = _alembic_config()
    command.downgrade(config, "0008")
    assert (
        _migrator_sql(
            "SELECT indexname FROM pg_indexes "
            "WHERE schemaname = 'marketplace' AND indexname = :index_name",
            index_name=INDEX_NAME,
        )
        == []
    )
    assert (
        _migrator_sql(
            "SELECT listing_id, private_latitude, private_longitude "
            "FROM marketplace.listings ORDER BY listing_id"
        )
        == before_rows
    )
    command.upgrade(config, "head")
    assert _migrator_sql(
        "SELECT indexname FROM pg_indexes "
        "WHERE schemaname = 'marketplace' AND indexname = :index_name",
        index_name=INDEX_NAME,
    ) == [(INDEX_NAME,)]
    assert asyncio.run(fetch_ids()) == [listing_id]


@pytest.mark.parametrize(
    "statement",
    [
        f"DROP INDEX marketplace.{INDEX_NAME}",
        f"ALTER INDEX marketplace.{INDEX_NAME} RENAME TO forbidden_index",
        "DELETE FROM marketplace.listings",
        "CREATE TABLE public.forbidden_spatial (id integer)",
        "DROP EXTENSION postgis",
    ],
)
def test_runtime_role_cannot_alter_or_drop_spatial_index(
    spatial_database: DatabaseSettings, statement: str
) -> None:
    async def execute_as_runtime() -> None:
        engine = create_database_engine(spatial_database)
        try:
            async with engine.begin() as connection:
                await connection.execute(text(statement))
                pytest.fail("Unauthorized statement unexpectedly succeeded")
        finally:
            await engine.dispose()

    with pytest.raises(ProgrammingError) as error:
        asyncio.run(execute_as_runtime())
    assert isinstance(error.value.orig, InsufficientPrivilege)
