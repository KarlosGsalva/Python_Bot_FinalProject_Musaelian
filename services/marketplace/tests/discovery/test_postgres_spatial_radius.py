"""GEO-006, GEO-007, AC-GEO-09 and AC-SRC-05 against real PostGIS."""

import asyncio
import logging
import os
import traceback
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from psycopg.errors import CheckViolation, InFailedSqlTransaction
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DataError, DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from marketplace.db.engine import create_database_engine, create_session_factory
from marketplace.db.settings import DatabaseSettings, migration_url_from_env
from marketplace.discovery.domain.location import CityId, GeoPoint, ListingLocation
from marketplace.discovery.domain.radius_matching import (
    PERMITTED_RADII_KM,
    DistanceCalculationError,
    RadiusFilter,
)
from marketplace.discovery.infrastructure.spatial import (
    PostgresSpatialRadiusAdapter,
    build_eligible_radius_query,
    point_geography,
    public_eligible_predicate,
    public_eligible_with_coordinates_predicate,
    radius_match_predicate,
    spherical_distance_m_expression,
)
from marketplace.identity.application.bootstrap import SuperModeratorBootstrapService
from marketplace.identity.application.rate_limits import PreventiveRateLimitService
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.rate_limits import RateLimitDecision
from marketplace.identity.domain.values import (
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.identity.infrastructure.uow import PostgresIdentityUnitOfWork
from marketplace.listings.application.drafts import (
    ListingDraftService,
    LocationDraftInput,
)
from marketplace.listings.application.lifecycle import ListingLifecycleService
from marketplace.listings.application.moderation import ListingModerationService
from marketplace.listings.application.submission import ListingSubmissionService
from marketplace.listings.domain.eligibility import ListingAdminActionId, ListingStatus
from marketplace.listings.domain.moderation import ModerationDecisionId
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.submission import SubmissionId
from marketplace.listings.domain.values import ListingCategory, ListingId
from marketplace.listings.infrastructure.lifecycle_repository import (
    PostgresListingLifecycleUnitOfWork,
)
from marketplace.listings.infrastructure.moderation_repository import (
    PostgresModerationUnitOfWork,
)
from marketplace.listings.infrastructure.submission_repository import (
    PostgresListingSubmissionUnitOfWork,
)
from marketplace.listings.infrastructure.tables import listings
from marketplace.listings.infrastructure.uow import PostgresListingDraftUnitOfWork
from marketplace.outbox.domain import OutboxEventId

pytestmark = [pytest.mark.postgres, pytest.mark.postgis]

NOW = datetime(2026, 12, 25, tzinfo=UTC)
CITY = CityId(UUID(int=201))
OWNER = UUID(int=101)


def _point(latitude: str, longitude: str) -> GeoPoint:
    return GeoPoint(Decimal(latitude), Decimal(longitude))


ORIGIN = _point("0", "0")
MOSCOW = _point("55.755800", "37.617300")
COUNTEREXAMPLE = _point("0.000809", "0.899320")
EAST = _point("55", "179.990000")
WEST = _point("55", "-179.990000")
NORTH = _point("10", "0")
ANTIPODE = _point("-10", "180")


@pytest.fixture
def migrator(database_settings: DatabaseSettings) -> Iterator[sa.Engine]:
    # The shared fixture validates both local test URLs before any DDL or cleanup.
    command.upgrade(Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head")
    engine = sa.create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    cleanup = sa.text(
        "TRUNCATE marketplace.outbox_events, marketplace.users, "
        "marketplace.city_catalog CASCADE"
    )
    try:
        with engine.begin() as conn:
            conn.execute(cleanup)
            conn.execute(
                sa.text(
                    "INSERT INTO marketplace.users "
                    "(user_id, telegram_user_id, display_name, created_at, updated_at) "
                    "VALUES (:id, 77001, 'Owner', :now, :now)"
                ),
                {"id": OWNER, "now": NOW},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO marketplace.city_catalog "
                    "(city_id, country_code, name_ru, region_name, center_latitude, "
                    "center_longitude, created_at, updated_at) "
                    "VALUES (:city, 'RU', 'Город', 'Регион', 0, 0, :now, :now)"
                ),
                {"city": CITY.value, "now": NOW},
            )
        yield engine
    finally:
        with engine.begin() as conn:
            conn.execute(cleanup)
        engine.dispose()


def _row(number: int, point: GeoPoint | None, **state: object) -> dict[str, object]:
    return {
        "listing_id": UUID(int=number),
        "owner_user_id": OWNER,
        "title": "Camera Lens",
        "normalized_title": "camera lens",
        "city_id": CITY.value,
        "private_latitude": point.latitude if point else None,
        "private_longitude": point.longitude if point else None,
        "status": "APPROVED",
        "content_version": 1,
        "approved_content_version": 1,
        "is_active": True,
        "is_restricted": False,
        "active_submission_id": None,
        "created_at": NOW,
        "updated_at": NOW,
        **state,
    }


@asynccontextmanager
async def _reader(settings: DatabaseSettings) -> AsyncGenerator[AsyncSession]:
    engine = create_database_engine(settings)
    try:
        async with create_session_factory(engine).begin() as session:
            await session.execute(sa.text("SET TRANSACTION READ ONLY"))
            await session.execute(sa.text("SET LOCAL search_path = ''"))
            assert (
                await session.scalar(sa.text("SELECT current_user"))
                == "marketplace_app"
            )
            assert (
                await session.scalar(sa.text("SHOW transaction_isolation"))
                == "read committed"
            )
            assert await session.scalar(sa.text("SHOW transaction_read_only")) == "on"
            yield session
    finally:
        await engine.dispose()


def test_mean_sphere_agrees_with_domain_within_one_millimeter(
    database_settings: DatabaseSettings,
) -> None:
    pairs = [
        (ORIGIN, ORIGIN),
        (MOSCOW, MOSCOW),
        (_point("-90", "-180"), _point("-90", "180")),
        (ORIGIN, _point("0", "0.001")),
        (MOSCOW, _point("55.760000", "37.620000")),
        (ORIGIN, COUNTEREXAMPLE),
        (_point("60", "0"), _point("60", "1")),
        (_point("64.539911", "40.515753"), _point("64.549911", "40.535753")),
        (EAST, WEST),
        (NORTH, ANTIPODE),
        (_point("90", "0"), _point("89.991000", "180")),
    ]

    async def verify() -> None:
        async with _reader(database_settings) as session:
            adapter = PostgresSpatialRadiusAdapter(session)
            for origin, target in pairs:
                actual = await adapter.measure_distance_m(origin, target)
                assert abs(actual - origin.distance_m_to(target)) <= 1e-3
                if origin == target:
                    assert actual == 0.0

    asyncio.run(verify())


def _straddle(km: int) -> tuple[GeoPoint, GeoPoint]:
    # One microdegree along the equator is about 0.111 m.
    meters_per_degree = ORIGIN.distance_m_to(_point("0", "1"))
    microdegrees = int(km * 1_000_000_000 / meters_per_degree)
    inside = GeoPoint(Decimal(0), Decimal(microdegrees).scaleb(-6))
    outside = GeoPoint(Decimal(0), Decimal(microdegrees + 1).scaleb(-6))
    assert km * 1000 - 1 < ORIGIN.distance_m_to(inside) <= km * 1000
    assert km * 1000 < ORIGIN.distance_m_to(outside) < km * 1000 + 1
    return inside, outside


async def _authoritative_ids(session: AsyncSession, radius: RadiusFilter) -> list[UUID]:
    distance = spherical_distance_m_expression(point_geography(radius.search_center))
    statement = (
        sa.select(listings.c.listing_id)
        .where(
            public_eligible_with_coordinates_predicate(),
            distance <= radius.radius_km * 1000.0,
        )
        .order_by(listings.c.listing_id.asc())
    )
    return list(await session.scalars(statement))


def test_all_boundaries_and_same_point(
    migrator: sa.Engine, database_settings: DatabaseSettings
) -> None:
    points = [ORIGIN]
    for km in PERMITTED_RADII_KM:
        points.extend(_straddle(km))
    with migrator.begin() as conn:
        conn.execute(
            listings.insert(),
            [_row(i, point) for i, point in reversed(list(enumerate(points, 1)))],
        )

    async def verify() -> None:
        async with _reader(database_settings) as session:
            adapter = PostgresSpatialRadiusAdapter(session)
            for point in points:
                measured = await adapter.measure_distance_m(ORIGIN, point)
                assert abs(measured - ORIGIN.distance_m_to(point)) <= 1e-3
            for index, km in enumerate(PERMITTED_RADII_KM):
                radius = RadiusFilter(ORIGIN, km)
                matches = await adapter.find_eligible_within_radius(radius)
                # Candidate ST_DWithin + _ST_Expand must never drop inclusive matches.
                assert [m.listing_id.value for m in matches] == (
                    await _authoritative_ids(session, radius)
                )
                # All smaller pairs, then the inside point only, in listing ID order.
                assert [m.listing_id.value.int for m in matches] == list(
                    range(1, 2 * index + 3)
                )
                assert (matches[0].distance_m, matches[0].distance_bucket_km) == (
                    0.0,
                    1,
                )
                assert matches[-1].distance_bucket_km == km
                for match in matches:
                    point = points[match.listing_id.value.int - 1]
                    assert abs(match.distance_m - ORIGIN.distance_m_to(point)) <= 1e-3
                    assert match.distance_bucket_km == radius.matching_bucket_km(
                        ListingLocation(CITY, point), GeoPoint.distance_m_to
                    )
                if index:
                    assert matches[-2].distance_bucket_km == km

    asyncio.run(verify())


def test_spheroid_counterexample_and_composable_predicate(
    migrator: sa.Engine, database_settings: DatabaseSettings
) -> None:
    with migrator.begin() as conn:
        conn.execute(listings.insert(), _row(1, COUNTEREXAMPLE))

    async def verify() -> None:
        async with _reader(database_settings) as session:
            ellipsoidal = sa.func.public.ST_Distance(
                point_geography(ORIGIN),
                point_geography(COUNTEREXAMPLE, "target"),
                sa.true(),
            )
            assert (
                await session.execute(sa.select(ellipsoidal))
            ).scalar_one() > 100_000
            adapter = PostgresSpatialRadiusAdapter(session)
            for km in (50, 100):
                radius = RadiusFilter(ORIGIN, km)
                ids = await session.scalars(
                    sa.select(listings.c.listing_id).where(
                        public_eligible_predicate(), radius_match_predicate(radius)
                    )
                )
                matches = await adapter.find_eligible_within_radius(radius)
                assert list(ids) == [m.listing_id.value for m in matches]
                assert [m.listing_id.value for m in matches] == (
                    await _authoritative_ids(session, radius)
                )
                if km == 50:
                    assert matches == ()
                    continue
                (match,) = matches
                assert match.listing_id == ListingId(UUID(int=1))
                assert match.distance_bucket_km == 100
                assert (
                    abs(match.distance_m - ORIGIN.distance_m_to(COUNTEREXAMPLE)) <= 1e-3
                )
                assert [f.name for f in fields(match)] == [
                    "listing_id",
                    "distance_m",
                    "distance_bucket_km",
                ]
                assert all(
                    value not in repr(match)
                    for value in ("0.000809", "0.89932", str(match.distance_m))
                )

    asyncio.run(verify())


def test_date_line_and_antipodes(
    migrator: sa.Engine, database_settings: DatabaseSettings
) -> None:
    with migrator.begin() as conn:
        conn.execute(listings.insert(), [_row(1, WEST), _row(2, ANTIPODE)])

    async def verify() -> None:
        async with _reader(database_settings) as session:
            find = PostgresSpatialRadiusAdapter(session).find_eligible_within_radius
            assert await find(RadiusFilter(EAST, 1)) == ()
            (match,) = await find(RadiusFilter(EAST, 3))
            assert match.listing_id == ListingId(UUID(int=1))
            assert match.distance_bucket_km == 3
            assert abs(match.distance_m - EAST.distance_m_to(WEST)) <= 1e-3
            for km in PERMITTED_RADII_KM:
                assert await find(RadiusFilter(NORTH, km)) == ()

    asyncio.run(verify())


def test_only_current_public_listings_with_coordinates(
    migrator: sa.Engine, database_settings: DatabaseSettings
) -> None:
    with migrator.begin() as conn:
        conn.execute(
            listings.insert(),
            [
                _row(1, ORIGIN),
                _row(2, None),
                _row(3, ORIGIN, is_active=False),
                _row(4, ORIGIN, is_restricted=True),
                _row(
                    5,
                    ORIGIN,
                    status="DRAFT",
                    is_active=False,
                    approved_content_version=None,
                ),
                _row(
                    6,
                    ORIGIN,
                    status="REJECTED",
                    is_active=False,
                    approved_content_version=None,
                ),
                _row(
                    7,
                    ORIGIN,
                    status="PENDING_MODERATION",
                    is_active=False,
                    approved_content_version=None,
                    active_submission_id=UUID(int=301),
                ),
            ],
        )
    # Revision 0008 forbids persisting a stale approval even for an instant.
    with pytest.raises(IntegrityError) as error, migrator.begin() as conn:
        conn.execute(listings.insert(), _row(8, ORIGIN, content_version=2))
    assert isinstance(error.value.orig, CheckViolation)
    assert error.value.orig.diag.constraint_name == "ck_listings_approval_state"

    async def verify() -> None:
        async with _reader(database_settings) as session:
            adapter = PostgresSpatialRadiusAdapter(session)
            (match,) = await adapter.find_eligible_within_radius(
                RadiusFilter(ORIGIN, 1)
            )
            assert match.listing_id == ListingId(UUID(int=1))

    asyncio.run(verify())


class _AllowSubmission:
    async def consume(
        self, *, key: str, max_requests: int, window_seconds: int
    ) -> RateLimitDecision:
        assert key and (max_requests, window_seconds) == (10, 3600)
        return RateLimitDecision(True, max_requests, max_requests - 1, 0)


@pytest.mark.usefixtures("migrator")
def test_material_coordinate_edit_invalidates_approval_and_excludes_listing(
    database_settings: DatabaseSettings,
) -> None:
    versions = RequiredLegalVersions("terms-v2", "privacy-v3")
    owner_id = UserId(UUID(int=901))
    moderator_id = UserId(UUID(int=902))
    owner_actor = TrustedTelegramIdentity(TelegramUserId(77901))
    moderator_actor = TrustedTelegramIdentity(TelegramUserId(77902))
    listing_id = ListingId(UUID(int=910))
    moved_in_radius = _point("0.001000", "0.001000")
    event_ids = count(9000)

    async def verify() -> None:
        engine = create_database_engine(database_settings)
        sessions = create_session_factory(engine)
        try:
            for user_id, actor in (
                (owner_id, owner_actor),
                (moderator_id, moderator_actor),
            ):
                identity = IdentityService(
                    lambda: PostgresIdentityUnitOfWork(sessions, clock=lambda: NOW),
                    user_id_factory=lambda user_id=user_id: user_id,
                    clock=lambda: NOW,
                )
                await identity.register(
                    actor=actor,
                    display_name="Registered user",
                    accepted_terms_version=versions.terms_version,
                    acknowledged_privacy_notice_version=versions.privacy_notice_version,
                    required_versions=versions,
                )
            await SuperModeratorBootstrapService(
                lambda: PostgresIdentityUnitOfWork(sessions, clock=lambda: NOW),
                owner_telegram_user_id=moderator_actor.telegram_user_id,
            ).bootstrap()
            await ListingDraftService(
                lambda: PostgresListingDraftUnitOfWork(sessions),
                clock=lambda: NOW,
                listing_id_factory=lambda: listing_id,
            ).create_draft(
                actor=owner_actor,
                required_versions=versions,
                title="Camera kit",
                description="Camera and lens kit",
                rental_terms="Pickup at noon",
                category=ListingCategory.PHOTO_VIDEO,
                price=RentalPrice(Decimal("20.00"), Currency.EUR, RentalPeriodUnit.DAY),
                location=LocationDraftInput(CITY, ORIGIN),
                photos=["photo-1"],
            )
            submission = (
                await ListingSubmissionService(
                    lambda: PostgresListingSubmissionUnitOfWork(sessions),
                    clock=lambda: NOW + timedelta(minutes=1),
                    submission_id_factory=lambda: SubmissionId(UUID(int=920)),
                    rate_limiter=PreventiveRateLimitService(_AllowSubmission()),
                ).submit_listing(
                    actor=owner_actor,
                    listing_id=listing_id,
                    required_versions=versions,
                )
            ).submission
            await ListingModerationService(
                lambda: PostgresModerationUnitOfWork(
                    sessions,
                    clock=lambda: NOW + timedelta(minutes=2),
                    event_id_factory=lambda: OutboxEventId(UUID(int=next(event_ids))),
                ),
                clock=lambda: NOW + timedelta(minutes=2),
                decision_id_factory=lambda: ModerationDecisionId(UUID(int=930)),
            ).approve_submission(
                actor=moderator_actor,
                submission_id=submission.submission_id,
                required_versions=versions,
            )

            async with _reader(database_settings) as session:
                adapter = PostgresSpatialRadiusAdapter(session)
                (before_edit,) = await adapter.find_eligible_within_radius(
                    RadiusFilter(ORIGIN, 1)
                )
                assert before_edit.listing_id == listing_id
                assert before_edit.distance_m == 0.0

            edit = await ListingLifecycleService(
                lambda: PostgresListingLifecycleUnitOfWork(
                    sessions,
                    clock=lambda: NOW + timedelta(minutes=3),
                    event_id_factory=lambda: OutboxEventId(UUID(int=next(event_ids))),
                ),
                clock=lambda: NOW + timedelta(minutes=3),
                audit_id_factory=lambda: ListingAdminActionId(UUID(int=940)),
            ).edit_own_listing(
                actor=owner_actor,
                listing_id=listing_id,
                required_versions=versions,
                location=LocationDraftInput(CITY, moved_in_radius),
            )
            assert edit.is_material_change is True
            assert edit.listing.status is ListingStatus.DRAFT
            assert edit.listing.content_version == 2
            assert edit.listing.approved_content_version is None
            assert edit.listing.is_active is False

            # Independently reload persisted coordinates and approval state in a
            # fresh read-only transaction before verifying spatial exclusion.
            async with _reader(database_settings) as session:
                persisted = (
                    await session.execute(
                        sa.select(
                            listings.c.private_latitude,
                            listings.c.private_longitude,
                            listings.c.status,
                            listings.c.content_version,
                            listings.c.approved_content_version,
                            listings.c.is_active,
                        ).where(listings.c.listing_id == listing_id.value)
                    )
                ).one()
                assert persisted == (
                    moved_in_radius.latitude,
                    moved_in_radius.longitude,
                    ListingStatus.DRAFT.value,
                    2,
                    None,
                    False,
                )

            async with _reader(database_settings) as session:
                adapter = PostgresSpatialRadiusAdapter(session)
                assert (
                    await adapter.find_eligible_within_radius(RadiusFilter(ORIGIN, 1))
                    == ()
                )
                assert (
                    await adapter.find_eligible_within_radius(
                        RadiusFilter(moved_in_radius, 1)
                    )
                    == ()
                )
        finally:
            await engine.dispose()

    asyncio.run(verify())


def test_permanent_deletion_excludes_listing(
    migrator: sa.Engine, database_settings: DatabaseSettings
) -> None:
    listing_id = UUID(int=1)
    with migrator.begin() as conn:
        conn.execute(listings.insert(), _row(1, ORIGIN))

    async def fetch() -> tuple[ListingId, ...]:
        async with _reader(database_settings) as session:
            matches = await PostgresSpatialRadiusAdapter(
                session
            ).find_eligible_within_radius(RadiusFilter(ORIGIN, 1))
            return tuple(match.listing_id for match in matches)

    assert asyncio.run(fetch()) == (ListingId(listing_id),)
    with migrator.begin() as conn:
        conn.execute(listings.delete().where(listings.c.listing_id == listing_id))
    assert asyncio.run(fetch()) == ()


def _nodes(plan: dict[str, object]) -> Iterator[dict[str, object]]:
    yield plan
    children = plan.get("Plans", [])
    assert isinstance(children, list)
    for child in children:
        assert isinstance(child, dict)
        yield from _nodes(child)


async def _check_plan(session: AsyncSession, generic: bool) -> None:
    if generic:
        await session.execute(sa.text("SET LOCAL plan_cache_mode = force_generic_plan"))
    query = build_eligible_radius_query(RadiusFilter(MOSCOW, 5))
    compiled = query.compile(dialect=postgresql.dialect(paramstyle="numeric_dollar"))
    assert compiled.positiontup == ["center_lon", "center_lat", "radius_m"]
    assert compiled.params == {
        "center_lon": 37.6173,
        "center_lat": 55.7558,
        "radius_m": 5000.0,
    }
    # EXPLAIN of an unprepared statement would not exercise the cached plan.
    await session.execute(
        sa.text("PREPARE spatial_check (float8, float8, float8) AS " + str(compiled))
    )
    payload = await session.scalar(
        sa.text(
            "EXPLAIN (FORMAT JSON, VERBOSE) EXECUTE "
            "spatial_check(37.6173, 55.7558, 5000.0)"
        )
    )
    plan_counts = (
        await session.execute(
            sa.text(
                "SELECT generic_plans, custom_plans FROM pg_catalog.pg_prepared_statements "
                "WHERE name = 'spatial_check'"
            )
        )
    ).one()
    assert plan_counts == ((1, 0) if generic else (0, 1))
    # Verify actual prepared execution and subsequent planner counters before
    # inspecting plan nodes so execution correctness is established independently.
    prepared = await session.execute(
        sa.text("EXECUTE spatial_check(37.6173, 55.7558, 5000.0)")
    )
    exec_counts = (
        await session.execute(
            sa.text(
                "SELECT generic_plans, custom_plans FROM pg_catalog.pg_prepared_statements "
                "WHERE name = 'spatial_check'"
            )
        )
    ).one()
    assert exec_counts == ((2, 0) if generic else (0, 2))
    (row,) = (await session.execute(query)).all()
    assert prepared.one() == row
    assert row.listing_id == UUID(int=1)
    await session.execute(sa.text("DEALLOCATE spatial_check"))

    assert isinstance(payload, list)
    nodes = list(_nodes(payload[0]["Plan"]))
    spatial_nodes = [
        node
        for node in nodes
        if node.get("Index Name") == "ix_listings_public_eligible_location"
        and node.get("Node Type") in {"Index Scan", "Bitmap Index Scan"}
        and isinstance(cond := node.get("Index Cond"), str)
        and "&&" in cond
        and "_st_expand" in cond.lower()
    ]
    assert spatial_nodes, f"Expected partial GiST spatial scan: {payload}"
    if generic:
        assert any(
            isinstance(cond := node.get("Index Cond"), str)
            and "$1" in cond
            and "$2" in cond
            and "$3" in cond
            and "37.6173" not in cond
            and "55.7558" not in cond
            for node in spatial_nodes
        ), f"Expected generic parameter placeholders in Index Cond: {spatial_nodes}"
    assert any(
        isinstance(condition := node.get("Filter"), str)
        and "st_dwithin" in condition.lower()
        and "false)" in condition.lower()
        for node in nodes
    )


@pytest.mark.parametrize("generic", [False, True], ids=["default", "generic"])
def test_production_plan_uses_partial_gist(
    migrator: sa.Engine, database_settings: DatabaseSettings, generic: bool
) -> None:
    with migrator.begin() as conn:
        conn.execute(listings.insert(), _row(1, MOSCOW))
        # Seed 3,000 distributed eligible rows outside Moscow so planner costing
        # reflects realistic spatial selectivity without disabling seqscan.
        conn.execute(
            sa.text(
                "INSERT INTO marketplace.listings ("
                "listing_id, owner_user_id, status, title, normalized_title, city_id, "
                "private_latitude, private_longitude, content_version, "
                "approved_content_version, is_active, is_restricted, "
                "created_at, updated_at"
                ") SELECT "
                "gen_random_uuid(), :owner, 'APPROVED', 'Item ' || g, "
                "'item ' || g, :city, "
                "(-50.0 + ((g * 37) % 1000) * 0.1)::numeric(8, 6), "
                "(-160.0 + ((g * 73) % 3000) * 0.1)::numeric(9, 6), "
                "1, 1, TRUE, FALSE, :now, :now "
                "FROM generate_series(1, 3000) AS g"
            ),
            {"owner": OWNER, "city": CITY.value, "now": NOW},
        )
        conn.execute(sa.text("ANALYZE marketplace.listings"))

    async def verify() -> None:
        async with _reader(database_settings) as session:
            await _check_plan(session, generic)

    asyncio.run(verify())


def test_aborted_transaction_is_not_an_empty_search(
    migrator: sa.Engine,
    database_settings: DatabaseSettings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    near_moscow = _point("55.760000", "37.620000")
    with migrator.begin() as conn:
        conn.execute(listings.insert(), _row(1, near_moscow))

    async def verify() -> None:
        with caplog.at_level(logging.DEBUG, logger="marketplace"):
            async with _reader(database_settings) as session:
                adapter = PostgresSpatialRadiusAdapter(session)
                (match,) = await adapter.find_eligible_within_radius(
                    RadiusFilter(MOSCOW, 5)
                )
                assert match.listing_id == ListingId(UUID(int=1))
                assert match.distance_m > 0.0
                measured = await adapter.measure_distance_m(MOSCOW, ORIGIN)
                assert measured > 0.0
                distance_markers = (
                    str(match.distance_m),
                    f"{match.distance_m:.1f}",
                    str(int(match.distance_m)),
                    str(measured),
                    f"{measured:.1f}",
                    str(int(measured)),
                )
                for secret in (
                    "55.7558",
                    "37.6173",
                    "55.76",
                    "37.62",
                    *distance_markers,
                ):
                    assert secret not in caplog.text

                with pytest.raises(DataError):
                    await session.execute(sa.text("SELECT 1 / 0"))
                # Separately verify SQLAlchemy hide_parameters=True conceals bindings.
                with pytest.raises(DBAPIError) as raw_error:
                    await session.execute(
                        build_eligible_radius_query(RadiusFilter(MOSCOW, 5))
                    )
                assert isinstance(raw_error.value.orig, InFailedSqlTransaction)
                raw_text = str(raw_error.value)
                assert "[SQL parameters hidden due to hide_parameters=True]" in raw_text
                for secret in ("55.7558", "37.6173", "5000.0"):
                    assert secret not in raw_text

                operations = (
                    lambda: adapter.find_eligible_within_radius(
                        RadiusFilter(MOSCOW, 5)
                    ),
                    lambda: adapter.measure_distance_m(MOSCOW, ORIGIN),
                )
                for nested in (False, True):
                    for operation in operations:
                        if nested:
                            try:
                                raise RuntimeError("live sentinel 55.7558 37.6173")
                            except RuntimeError:
                                with pytest.raises(
                                    DistanceCalculationError,
                                    match="^Distance calculation failed$",
                                ) as exc:
                                    await operation()
                        else:
                            with pytest.raises(
                                DistanceCalculationError,
                                match="^Distance calculation failed$",
                            ) as exc:
                                await operation()
                        assert exc.value.__suppress_context__
                        assert exc.value.__cause__ is None
                        assert exc.value.__context__ is None
                        formatted = "".join(traceback.format_exception(exc.value))
                        for secret in (
                            "live sentinel",
                            "55.7558",
                            "37.6173",
                            "55.76",
                            "37.62",
                            "SELECT",
                            "InFailedSqlTransaction",
                            *distance_markers,
                        ):
                            assert secret not in str(exc.value)
                            assert secret not in repr(exc.value)
                            assert secret not in formatted
                            assert secret not in caplog.text

    asyncio.run(verify())
