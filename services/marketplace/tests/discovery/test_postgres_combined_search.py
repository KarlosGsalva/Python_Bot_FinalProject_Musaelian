"""Live PostgreSQL 17 / PostGIS 3.6 integration tests for SRC-07 combined search."""

from __future__ import annotations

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
from typing import cast
from uuid import UUID

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from psycopg.errors import CheckViolation, InFailedSqlTransaction, InsufficientPrivilege
from sqlalchemy import event
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DataError, DBAPIError, IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from marketplace.db.engine import create_database_engine, create_session_factory
from marketplace.db.settings import DatabaseSettings, migration_url_from_env
from marketplace.discovery.domain.criteria import (
    KeywordFilter,
    PriceFilter,
    SearchCriteria,
    normalize_keyword_text,
)
from marketplace.discovery.domain.location import (
    CityId,
    GeoPoint,
    InactiveCityError,
    ListingLocation,
    UnknownCityError,
)
from marketplace.discovery.domain.matching import SearchCandidate, evaluate_listing
from marketplace.discovery.domain.radius_matching import (
    PERMITTED_RADII_KM,
    RadiusFilter,
)
from marketplace.discovery.infrastructure.search_filters import (
    build_combined_search_query,
)
from marketplace.discovery.infrastructure.search_query import (
    CombinedSearchQueryError,
    PostgresCombinedSearchAdapter,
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
from marketplace.listings.application.ports import ConcurrentListingUpdateError
from marketplace.listings.application.submission import ListingSubmissionService
from marketplace.listings.domain.eligibility import (
    ListingAdminActionId,
    ListingAvailabilityState,
    ListingStatus,
)
from marketplace.listings.domain.moderation import ModerationDecisionId
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.submission import SubmissionId
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingContactMode,
    ListingContactPreferences,
    ListingId,
)
from marketplace.listings.infrastructure.lifecycle_repository import (
    PostgresListingLifecycleUnitOfWork,
)
from marketplace.listings.infrastructure.moderation_repository import (
    PostgresModerationUnitOfWork,
)
from marketplace.listings.infrastructure.submission_repository import (
    PostgresListingSubmissionUnitOfWork,
)
from marketplace.listings.infrastructure.tables import listing_photos, listings
from marketplace.listings.infrastructure.uow import PostgresListingDraftUnitOfWork
from marketplace.outbox.domain import OutboxEventId

pytestmark = [pytest.mark.postgres, pytest.mark.postgis]

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
OWNER_ID = UserId(UUID(int=1101))
MOD_ID = UserId(UUID(int=1102))
OWNER_ACTOR = TrustedTelegramIdentity(TelegramUserId(88101))
MOD_ACTOR = TrustedTelegramIdentity(TelegramUserId(88102))
VERSIONS = RequiredLegalVersions("terms-v2", "privacy-v3")

CITY_MOSCOW = CityId(UUID(int=1201))
CITY_DUP_A = CityId(UUID(int=1202))
CITY_DUP_B = CityId(UUID(int=1203))
CITY_RETIRED = CityId(UUID(int=1204))
CITY_MERGED = CityId(UUID(int=1205))

ORIGIN = GeoPoint(Decimal("0"), Decimal("0"))
MOSCOW = GeoPoint(Decimal("55.755800"), Decimal("37.617300"))
NEAR_MOSCOW = GeoPoint(Decimal("55.760000"), Decimal("37.620000"))
MOSCOW_NORTH_EDGE = GeoPoint(Decimal("56.100000"), Decimal("37.617300"))
CROSS_BORDER = GeoPoint(Decimal("56.300000"), Decimal("37.617300"))
COUNTEREXAMPLE = GeoPoint(Decimal("0.000809"), Decimal("0.899320"))


def _straddle_origin(km: int) -> tuple[GeoPoint, GeoPoint]:
    meters_per_degree = ORIGIN.distance_m_to(GeoPoint(Decimal("0"), Decimal("1")))
    microdegrees = int(km * 1_000_000_000 / meters_per_degree)
    inside = GeoPoint(Decimal(0), Decimal(microdegrees).scaleb(-6))
    outside = GeoPoint(Decimal(0), Decimal(microdegrees + 1).scaleb(-6))
    assert km * 1000 - 1 < ORIGIN.distance_m_to(inside) <= km * 1000
    assert km * 1000 < ORIGIN.distance_m_to(outside) < km * 1000 + 1
    return inside, outside


def _alembic_config() -> Config:
    return Config(Path(__file__).resolve().parents[2] / "alembic.ini")


class _AllowSubmission:
    async def consume(
        self, *, key: str, max_requests: int, window_seconds: int
    ) -> RateLimitDecision:
        assert key and (max_requests, window_seconds) == (10, 3600)
        return RateLimitDecision(True, max_requests, max_requests - 1, 0)


@pytest.fixture
def migrator(database_settings: DatabaseSettings) -> Iterator[sa.Engine]:
    command.upgrade(_alembic_config(), "head")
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
                    "VALUES (:id, 88001, 'Owner', :now, :now)"
                ),
                {"id": OWNER_ID.value, "now": NOW},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO marketplace.city_catalog ("
                    "city_id, country_code, name_ru, region_name, status, "
                    "merged_into_city_id, center_latitude, center_longitude, "
                    "max_radius_km, created_at, updated_at"
                    ") VALUES "
                    "(:moscow, 'RU', 'Москва', 'Москва', 'ACTIVE', NULL, 55.755800, 37.617300, 50, :now, :now),"
                    "(:dup_a, 'RU', 'Железногорск', 'Курская область', 'ACTIVE', NULL, 0, 0, NULL, :now, :now),"
                    "(:dup_b, 'RU', 'Железногорск', 'Красноярский край', 'ACTIVE', NULL, NULL, NULL, NULL, :now, :now),"
                    "(:retired, 'RU', 'Старый город', 'Тверская область', 'RETIRED', NULL, NULL, NULL, NULL, :now, :now),"
                    "(:merged, 'RU', 'Посёлок', 'Московская область', 'MERGED', :moscow, NULL, NULL, NULL, :now, :now)"
                ),
                {
                    "moscow": CITY_MOSCOW.value,
                    "dup_a": CITY_DUP_A.value,
                    "dup_b": CITY_DUP_B.value,
                    "retired": CITY_RETIRED.value,
                    "merged": CITY_MERGED.value,
                    "now": NOW,
                },
            )
        yield engine
    finally:
        command.upgrade(_alembic_config(), "head")
        with engine.begin() as conn:
            conn.execute(cleanup)
        engine.dispose()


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


DEFAULT_PRICE = RentalPrice(Decimal("100.00"), Currency.RUB, RentalPeriodUnit.DAY)


def _listing_row(
    number: int,
    *,
    title: str = "Camera Lens",
    description: str | None = "Full frame digital lens kit",
    category: str | None = "PHOTO_VIDEO",
    price: RentalPrice | None = DEFAULT_PRICE,
    city_id: CityId | None = CITY_MOSCOW,
    point: GeoPoint | None = MOSCOW,
    status: str = "APPROVED",
    content_version: int = 1,
    approved_content_version: int | None = 1,
    is_active: bool = True,
    is_restricted: bool = False,
    active_submission_id: UUID | None = None,
) -> dict[str, object]:
    return {
        "listing_id": UUID(int=number),
        "owner_user_id": OWNER_ID.value,
        "status": status,
        "title": title,
        "normalized_title": normalize_keyword_text(title),
        "description": description,
        "normalized_description": (
            normalize_keyword_text(description) if description is not None else None
        ),
        "rental_terms": "Standard deposit",
        "category": category,
        "price_amount": price.amount if price is not None else None,
        "price_currency": price.currency.value if price is not None else None,
        "price_period_unit": price.period_unit.value if price is not None else None,
        "city_id": city_id.value if city_id is not None else None,
        "private_latitude": point.latitude if point is not None else None,
        "private_longitude": point.longitude if point is not None else None,
        "content_version": content_version,
        "approved_content_version": approved_content_version,
        "is_active": is_active,
        "is_restricted": is_restricted,
        "active_submission_id": active_submission_id,
        "created_at": NOW,
        "updated_at": NOW,
    }


def _to_candidate(row: dict[str, object]) -> SearchCandidate:
    lat = cast(Decimal | None, row["private_latitude"])
    lon = cast(Decimal | None, row["private_longitude"])
    point = GeoPoint(lat, lon) if lat is not None and lon is not None else None
    return SearchCandidate(
        availability=ListingAvailabilityState(
            listing_id=ListingId(cast(UUID, row["listing_id"])),
            status=ListingStatus(cast(str, row["status"])),
            content_version=cast(int, row["content_version"]),
            approved_content_version=cast(int | None, row["approved_content_version"]),
            is_active=cast(bool, row["is_active"]),
            is_restricted=cast(bool, row["is_restricted"]),
        ),
        title=cast(str, row["title"]),
        description=cast(str, row["description"]),
        price=RentalPrice(
            cast(Decimal, row["price_amount"]),
            Currency(cast(str, row["price_currency"])),
            RentalPeriodUnit(cast(str, row["price_period_unit"])),
        ),
        location=ListingLocation(CityId(cast(UUID, row["city_id"])), point),
    )


def test_migration_0010_bounded_backfill_constraints_and_round_trip(
    migrator: sa.Engine,
) -> None:
    cfg = _alembic_config()
    command.downgrade(cfg, "0009")

    max_title_ffi = "\ufb03" * 120
    max_title_music = "\U0001d160" * 120
    max_desc_ffi = "\ufb03" * 4000
    max_desc_music = "\U0001d160" * 4000
    unicode_title = "Е\u0308жик\u00a0Straße İstanbul"
    unicode_desc = "Много\u2003\tпробелов\nﬁlm 100%_\\*? йёé"

    with migrator.begin() as conn:
        # Insert 515 pre-0010 rows (> 500 batch size) to exercise multi-batch backfill.
        conn.execute(
            sa.text(
                "INSERT INTO marketplace.listings ("
                "listing_id, owner_user_id, status, title, description, created_at, updated_at"
                ") SELECT "
                "('00000000-0000-0000-0000-' || lpad(to_hex(g), 12, '0'))::uuid, "
                ":owner, 'DRAFT', 'Batch Item ' || g, "
                "CASE WHEN g % 2 = 0 THEN NULL ELSE 'Description for item ' || g END, "
                ":now, :now FROM generate_series(1, 511) AS g"
            ),
            {"owner": OWNER_ID.value, "now": NOW},
        )
        specials = (
            (UUID(int=9001), unicode_title, unicode_desc),
            (UUID(int=9002), max_title_ffi, max_desc_ffi),
            (UUID(int=9003), max_title_music, max_desc_music),
            (UUID(int=9004), "Draft Only Title", None),
        )
        for lid, title, desc in specials:
            conn.execute(
                sa.text(
                    "INSERT INTO marketplace.listings ("
                    "listing_id, owner_user_id, status, title, description, created_at, updated_at"
                    ") VALUES (:lid, :owner, 'DRAFT', :title, :desc, :now, :now)"
                ),
                {
                    "lid": lid,
                    "owner": OWNER_ID.value,
                    "title": title,
                    "desc": desc,
                    "now": NOW,
                },
            )

    command.upgrade(cfg, "head")

    with migrator.begin() as conn:
        assert conn.scalar(sa.text("SELECT count(*) FROM marketplace.listings")) == 515
        rows = {
            row[0]: (row[1], row[2])
            for row in conn.execute(
                sa.text(
                    "SELECT listing_id, normalized_title, normalized_description "
                    "FROM marketplace.listings WHERE listing_id = ANY(:ids)"
                ),
                {
                    "ids": [
                        UUID(int=9001),
                        UUID(int=9002),
                        UUID(int=9003),
                        UUID(int=9004),
                    ]
                },
            )
        }
        assert rows[UUID(int=9001)] == (
            normalize_keyword_text(unicode_title),
            normalize_keyword_text(unicode_desc),
        )
        assert len(rows[UUID(int=9002)][0]) == 360
        assert len(rows[UUID(int=9002)][1]) == 12000
        assert len(rows[UUID(int=9003)][0]) == 360
        assert len(rows[UUID(int=9003)][1]) == 12000
        assert rows[UUID(int=9004)] == ("draft only title", None)

    # Verify CHECK constraints reject stale/empty/unpaired normalized fields.
    for sql, expected in (
        (
            "UPDATE marketplace.listings SET normalized_title = '' WHERE listing_id = :lid",
            "ck_listings_normalized_title_nonempty",
        ),
        (
            "UPDATE marketplace.listings SET description = NULL WHERE listing_id = :lid",
            "ck_listings_normalized_description_pair",
        ),
        (
            "UPDATE marketplace.listings SET normalized_description = NULL WHERE listing_id = :lid",
            "ck_listings_normalized_description_pair",
        ),
        (
            "UPDATE marketplace.listings SET normalized_description = '' WHERE listing_id = :lid",
            "ck_listings_normalized_description_pair",
        ),
    ):
        with pytest.raises(IntegrityError) as err, migrator.begin() as conn:
            conn.execute(sa.text(sql), {"lid": UUID(int=9001)})
        assert isinstance(err.value.orig, CheckViolation)
        assert err.value.orig.diag.constraint_name == expected

    # Downgrade to 0009 preserves all rows, then fail-closed guard on empty-normalizing row.
    command.downgrade(cfg, "0009")
    bad_id = UUID(int=9999)
    with migrator.begin() as conn:
        assert conn.scalar(sa.text("SELECT count(*) FROM marketplace.listings")) == 515
        conn.execute(
            sa.text(
                "INSERT INTO marketplace.listings ("
                "listing_id, owner_user_id, status, title, description, created_at, updated_at"
                ") VALUES (:lid, :owner, 'DRAFT', :title, NULL, :now, :now)"
            ),
            {
                "lid": bad_id,
                "owner": OWNER_ID.value,
                "title": "\u00a0\u2003\u3000",
                "now": NOW,
            },
        )
    with pytest.raises(RuntimeError) as mig_err:
        command.upgrade(cfg, "head")
    assert str(bad_id) in str(mig_err.value)
    assert "normalized_title" in str(mig_err.value)
    assert "\u00a0" not in str(mig_err.value)

    with migrator.begin() as conn:
        assert (
            conn.scalar(sa.text("SELECT version_num FROM marketplace.alembic_version"))
            == "0009"
        )
        conn.execute(
            sa.text("DELETE FROM marketplace.listings WHERE listing_id = :lid"),
            {"lid": bad_id},
        )
    command.upgrade(cfg, "head")
    with migrator.begin() as conn:
        assert (
            conn.scalar(sa.text("SELECT version_num FROM marketplace.alembic_version"))
            == "0010"
        )


@pytest.mark.usefixtures("migrator")
def test_write_paths_preserve_normalized_text_across_rollback_and_conflict(
    database_settings: DatabaseSettings,
) -> None:
    event_ids = count(9100)
    listing_id = ListingId(UUID(int=9101))

    async def verify() -> None:
        engine = create_database_engine(database_settings)
        sessions = create_session_factory(engine)
        try:

            async def fetch_norm() -> tuple[str, str | None]:
                async with _reader(database_settings) as s:
                    row = (
                        await s.execute(
                            sa.select(
                                listings.c.normalized_title,
                                listings.c.normalized_description,
                            ).where(listings.c.listing_id == listing_id.value)
                        )
                    ).one()
                    return row[0], row[1]

            # Register owner & supermoderator via real IdentityService.
            for uid, actor in (
                (UserId(UUID(int=9501)), OWNER_ACTOR),
                (MOD_ID, MOD_ACTOR),
            ):
                await IdentityService(
                    lambda: PostgresIdentityUnitOfWork(sessions, clock=lambda: NOW),
                    user_id_factory=lambda uid=uid: uid,
                    clock=lambda: NOW,
                ).register(
                    actor=actor,
                    display_name="User",
                    accepted_terms_version=VERSIONS.terms_version,
                    acknowledged_privacy_notice_version=VERSIONS.privacy_notice_version,
                    required_versions=VERSIONS,
                )
            await SuperModeratorBootstrapService(
                lambda: PostgresIdentityUnitOfWork(sessions, clock=lambda: NOW),
                owner_telegram_user_id=MOD_ACTOR.telegram_user_id,
            ).bootstrap()

            drafts = ListingDraftService(
                lambda: PostgresListingDraftUnitOfWork(sessions),
                clock=lambda: NOW,
                listing_id_factory=lambda: listing_id,
            )
            await drafts.create_draft(
                actor=OWNER_ACTOR,
                required_versions=VERSIONS,
                title="Ёжик Straße",
                description=None,
            )
            assert await fetch_norm() == ("ежик strasse", None)

            await drafts.edit_draft(
                actor=OWNER_ACTOR,
                listing_id=listing_id,
                required_versions=VERSIONS,
                title="Камера\u00a0Е\u0308лка",
                description="Отличный\u2003ﬁlm\nкомплект 100%_\\",
                rental_terms="Deposit",
                category=ListingCategory.PHOTO_VIDEO,
                price=RentalPrice(
                    Decimal("500.00"), Currency.RUB, RentalPeriodUnit.DAY
                ),
                location=LocationDraftInput(CITY_MOSCOW, MOSCOW),
            )
            assert await fetch_norm() == (
                "камера елка",
                "отличный film комплект 100%_\\",
            )

            # Clear description -> normalized_description becomes NULL.
            await drafts.edit_draft(
                actor=OWNER_ACTOR,
                listing_id=listing_id,
                required_versions=VERSIONS,
                description=None,
            )
            assert await fetch_norm() == ("камера елка", None)

            # Restore description, verify rolled-back transaction preserves prior values.
            await drafts.edit_draft(
                actor=OWNER_ACTOR,
                listing_id=listing_id,
                required_versions=VERSIONS,
                description="Новая рабочая камера",
            )
            assert await fetch_norm() == ("камера елка", "новая рабочая камера")

            with pytest.raises(RuntimeError, match="abort"):
                async with PostgresListingDraftUnitOfWork(sessions) as uow:
                    loaded = await uow.drafts.get_by_id(listing_id)
                    assert loaded is not None
                    await uow.drafts.save(
                        loaded.with_updates(
                            updated_at=NOW + timedelta(seconds=1),
                            title="Rolled Back Title",
                        )
                    )
                    raise RuntimeError("abort")
            assert await fetch_norm() == ("камера елка", "новая рабочая камера")

            # Optimistic conflict on stale row_version preserves winning normalized text.
            async with (
                PostgresListingDraftUnitOfWork(sessions) as uow1,
                PostgresListingDraftUnitOfWork(sessions) as uow2,
            ):
                d1 = await uow1.drafts.get_by_id(listing_id)
                d2 = await uow2.drafts.get_by_id(listing_id)
                assert d1 is not None and d2 is not None
                await uow1.drafts.save(
                    d1.with_updates(
                        updated_at=NOW + timedelta(seconds=2),
                        title="Winning Ё Title",
                    )
                )
                await uow1.commit()
                with pytest.raises(ConcurrentListingUpdateError):
                    await uow2.drafts.save(
                        d2.with_updates(
                            updated_at=NOW + timedelta(seconds=3),
                            title="Stale Conflict Title",
                        )
                    )
            assert await fetch_norm() == ("winning е title", "новая рабочая камера")

            # Submit, approve, then verify lifecycle material & non-material edits.
            sub = (
                await ListingSubmissionService(
                    lambda: PostgresListingSubmissionUnitOfWork(sessions),
                    clock=lambda: NOW + timedelta(minutes=1),
                    submission_id_factory=lambda: SubmissionId(UUID(int=9120)),
                    rate_limiter=PreventiveRateLimitService(_AllowSubmission()),
                ).submit_listing(
                    actor=OWNER_ACTOR,
                    listing_id=listing_id,
                    required_versions=VERSIONS,
                )
            ).submission
            await ListingModerationService(
                lambda: PostgresModerationUnitOfWork(
                    sessions,
                    clock=lambda: NOW + timedelta(minutes=2),
                    event_id_factory=lambda: OutboxEventId(UUID(int=next(event_ids))),
                ),
                clock=lambda: NOW + timedelta(minutes=2),
                decision_id_factory=lambda: ModerationDecisionId(UUID(int=9130)),
            ).approve_submission(
                actor=MOD_ACTOR,
                submission_id=sub.submission_id,
                required_versions=VERSIONS,
            )
            assert await fetch_norm() == ("winning е title", "новая рабочая камера")

            lifecycle = ListingLifecycleService(
                lambda: PostgresListingLifecycleUnitOfWork(
                    sessions,
                    clock=lambda: NOW + timedelta(minutes=3),
                    event_id_factory=lambda: OutboxEventId(UUID(int=next(event_ids))),
                ),
                clock=lambda: NOW + timedelta(minutes=3),
                audit_id_factory=lambda: ListingAdminActionId(UUID(int=9140)),
            )
            await lifecycle.edit_own_listing(
                actor=OWNER_ACTOR,
                listing_id=listing_id,
                required_versions=VERSIONS,
                title="Обновлённый Straße",
                description="Новое\u00a0описание İstanbul",
            )
            assert await fetch_norm() == (
                "обновленный strasse",
                "новое описание i\u0307stanbul",
            )
        finally:
            await engine.dispose()

    asyncio.run(verify())


def test_core_parity_matrix_for_all_filters_and_unicode_semantics(
    migrator: sa.Engine, database_settings: DatabaseSettings
) -> None:
    # Verify true outside-city search center (> 50 km catalog max_radius_km)
    # and valid listing inside city sanity bound (< 50 km) yet within 25 km of center.
    assert MOSCOW.distance_km_to(CROSS_BORDER) > 50.0
    assert MOSCOW.distance_km_to(MOSCOW_NORTH_EDGE) < 50.0
    assert CROSS_BORDER.distance_km_to(MOSCOW_NORTH_EDGE) < 25.0

    rows = [
        _listing_row(
            1,
            title="Е\u0308жик Straße",
            description="Бесплатная аренда ﬁlm 100%_\\*? café",
            price=RentalPrice(Decimal("0.00"), Currency.RUB, RentalPeriodUnit.DAY),
            city_id=CITY_MOSCOW,
            point=MOSCOW,
        ),
        _listing_row(
            2,
            title="İstanbul камера",
            description="Дорогой объектив йогурт",
            price=RentalPrice(
                Decimal("9999999999999999.99"), Currency.RUB, RentalPeriodUnit.DAY
            ),
            city_id=CITY_MOSCOW,
            point=NEAR_MOSCOW,
        ),
        _listing_row(
            3,
            title="Городская дрель",
            description="Без координат, только город Москва",
            price=RentalPrice(Decimal("500.00"), Currency.RUB, RentalPeriodUnit.DAY),
            city_id=CITY_MOSCOW,
            point=None,
        ),
        _listing_row(
            4,
            title="Free USD Drill",
            description="Incompatible currency zero price",
            price=RentalPrice(Decimal("0.00"), Currency.USD, RentalPeriodUnit.DAY),
            city_id=CITY_MOSCOW,
            point=MOSCOW,
        ),
        _listing_row(
            5,
            title="Counterexample Item",
            description="Near equator 100km boundary test",
            price=RentalPrice(Decimal("250.50"), Currency.EUR, RentalPeriodUnit.WEEK),
            city_id=CITY_DUP_A,
            point=COUNTEREXAMPLE,
        ),
        _listing_row(
            6,
            title="Origin Item",
            description="Exact zero coordinates item",
            price=RentalPrice(Decimal("100.00"), Currency.RUB, RentalPeriodUnit.HOUR),
            city_id=CITY_DUP_A,
            point=ORIGIN,
        ),
        # Non-eligible LST-005 states must never match any query.
        _listing_row(7, title="Ёжик Straße", is_active=False),
        _listing_row(8, title="Ёжик Straße", is_restricted=True),
        _listing_row(
            9,
            title="Ёжик Straße",
            status="DRAFT",
            is_active=False,
            approved_content_version=None,
        ),
        _listing_row(
            10,
            title="Ёжик Straße",
            status="REJECTED",
            is_active=False,
            approved_content_version=None,
        ),
        _listing_row(
            11,
            title="Ёжик Straße",
            status="PENDING_MODERATION",
            is_active=False,
            approved_content_version=None,
            active_submission_id=UUID(int=8001),
        ),
        # Partial-token negatives (would match broken token-OR, must fail token-AND).
        _listing_row(
            12,
            title="Ёжик один",
            description="Только заголовок без второго слова",
            price=RentalPrice(Decimal("5.00"), Currency.RUB, RentalPeriodUnit.DAY),
            city_id=CITY_MOSCOW,
            point=MOSCOW,
        ),
        _listing_row(
            13,
            title="Аренда камеры",
            description="Только café и ﬁlm без зверька",
            price=RentalPrice(Decimal("5.00"), Currency.RUB, RentalPeriodUnit.DAY),
            city_id=CITY_MOSCOW,
            point=MOSCOW,
        ),
        _listing_row(
            14,
            title="Straße без фильма",
            description="Только улица без зверька",
            price=RentalPrice(Decimal("5.00"), Currency.RUB, RentalPeriodUnit.DAY),
            city_id=CITY_MOSCOW,
            point=MOSCOW,
        ),
        # Literal SQL LIKE metacharacter near-misses (must fail when escaped properly).
        _listing_row(
            15,
            title="Процент тест",
            description="Скидка 100XX\\*? вместо процентов",
            price=RentalPrice(Decimal("50.00"), Currency.RUB, RentalPeriodUnit.DAY),
            city_id=CITY_MOSCOW,
            point=MOSCOW,
        ),
        _listing_row(
            16,
            title="Слеш тест",
            description="Скидка 100%_X*? вместо слеша",
            price=RentalPrice(Decimal("50.00"), Currency.RUB, RentalPeriodUnit.DAY),
            city_id=CITY_MOSCOW,
            point=MOSCOW,
        ),
        _listing_row(
            17,
            title="Подчеркивание тест",
            description="Скидка 100%A\\*? вместо подчеркивания",
            price=RentalPrice(Decimal("50.00"), Currency.RUB, RentalPeriodUnit.DAY),
            city_id=CITY_MOSCOW,
            point=MOSCOW,
        ),
        # Four-filter single-criterion failure candidates (each violates exactly 1).
        _listing_row(
            18,
            title="Другой товар",
            description="Без нужных слов вообще",
            price=RentalPrice(Decimal("5.00"), Currency.RUB, RentalPeriodUnit.DAY),
            city_id=CITY_MOSCOW,
            point=MOSCOW,
        ),
        _listing_row(
            19,
            title="Ёжик Straße",
            description="Уютное café рядом, другой город",
            price=RentalPrice(Decimal("5.00"), Currency.RUB, RentalPeriodUnit.DAY),
            city_id=CITY_DUP_A,
            point=MOSCOW,
        ),
        _listing_row(
            20,
            title="Ёжик Straße",
            description="Уютное café рядом, цена выше",
            price=RentalPrice(Decimal("10.01"), Currency.RUB, RentalPeriodUnit.DAY),
            city_id=CITY_MOSCOW,
            point=MOSCOW,
        ),
        _listing_row(
            21,
            title="Ёжик Straße",
            description="Уютное café на северной окраине Москвы",
            price=RentalPrice(Decimal("5.00"), Currency.RUB, RentalPeriodUnit.DAY),
            city_id=CITY_MOSCOW,
            point=MOSCOW_NORTH_EDGE,
        ),
        _listing_row(
            22,
            title="Ёжик Straße",
            description="Уютное café без координат",
            price=RentalPrice(Decimal("5.00"), Currency.RUB, RentalPeriodUnit.DAY),
            city_id=CITY_MOSCOW,
            point=None,
        ),
        # Wrong-city listing placed directly on the outside-city cross-border center.
        _listing_row(
            23,
            title="Внешний город",
            description="Находится прямо в точке поиска за границей",
            price=RentalPrice(Decimal("5.00"), Currency.RUB, RentalPeriodUnit.DAY),
            city_id=CITY_DUP_A,
            point=CROSS_BORDER,
        ),
    ]

    # Boundary-straddling candidates for all 7 radius presets through combined adapter.
    boundary_ids: dict[int, tuple[ListingId, ListingId]] = {}
    next_id = 100
    for km in PERMITTED_RADII_KM:
        inside_pt, outside_pt = _straddle_origin(km)
        in_id, out_id = next_id, next_id + 1
        next_id += 2
        boundary_ids[km] = (ListingId(UUID(int=in_id)), ListingId(UUID(int=out_id)))
        rows.append(
            _listing_row(
                in_id,
                title=f"Boundary inside {km}",
                description="Combined boundary marker inside",
                price=RentalPrice(
                    Decimal("75.00"), Currency.RUB, RentalPeriodUnit.HOUR
                ),
                city_id=CITY_DUP_A,
                point=inside_pt,
            )
        )
        rows.append(
            _listing_row(
                out_id,
                title=f"Boundary outside {km}",
                description="Combined boundary marker outside",
                price=RentalPrice(
                    Decimal("75.00"), Currency.RUB, RentalPeriodUnit.HOUR
                ),
                city_id=CITY_DUP_A,
                point=outside_pt,
            )
        )

    with migrator.begin() as conn:
        conn.execute(listings.insert(), rows)

    candidates = [_to_candidate(r) for r in rows]
    four_filter = SearchCriteria(
        keyword=KeywordFilter("ёжик café"),
        city_id=CITY_MOSCOW,
        price=PriceFilter(
            Currency.RUB,
            RentalPeriodUnit.DAY,
            min_amount=Decimal("0.00"),
            max_amount=Decimal("10.00"),
        ),
        radius=RadiusFilter(MOSCOW, 1),
    )
    cross_border_city_radius = SearchCriteria(
        city_id=CITY_MOSCOW,
        radius=RadiusFilter(CROSS_BORDER, 25),
    )
    criteria_cases = [
        SearchCriteria(),
        SearchCriteria(city_id=CITY_MOSCOW),
        SearchCriteria(city_id=CITY_DUP_A),
        # Token-AND (excluding partial-token matches 12, 13, 14) and repeated tokens.
        SearchCriteria(keyword=KeywordFilter("ёжик strasse film")),
        SearchCriteria(keyword=KeywordFilter("ёжик café")),
        SearchCriteria(keyword=KeywordFilter("ёжик ёжик ежик café café")),
        # Literal LIKE metacharacters (excluding near-misses 15, 16, 17).
        SearchCriteria(keyword=KeywordFilter("100%_\\*?")),
        SearchCriteria(keyword=KeywordFilter("ежик 100%_\\*?")),
        SearchCriteria(keyword=KeywordFilter("i\u0307stanbul йогурт")),
        SearchCriteria(keyword=KeywordFilter("иогурт")),  # й != и
        SearchCriteria(keyword=KeywordFilter("cafe")),  # é != e
        SearchCriteria(keyword=KeywordFilter("'; DROP TABLE marketplace.listings;")),
        # Price filters: unit-only, max-only (0.00), min-only (500.00 & 0.00), both.
        SearchCriteria(price=PriceFilter(Currency.RUB, RentalPeriodUnit.DAY)),
        SearchCriteria(
            price=PriceFilter(
                Currency.RUB, RentalPeriodUnit.DAY, max_amount=Decimal("0.00")
            )
        ),
        SearchCriteria(
            price=PriceFilter(
                Currency.RUB, RentalPeriodUnit.DAY, min_amount=Decimal("500.00")
            )
        ),
        SearchCriteria(
            price=PriceFilter(
                Currency.RUB, RentalPeriodUnit.DAY, min_amount=Decimal("0.00")
            )
        ),
        SearchCriteria(
            price=PriceFilter(
                Currency.RUB,
                RentalPeriodUnit.DAY,
                min_amount=Decimal("500.00"),
                max_amount=Decimal("9999999999999999.99"),
            )
        ),
        # All 6 pairwise combinations of (keyword, city, price, radius).
        SearchCriteria(keyword=KeywordFilter("ёжик café"), city_id=CITY_MOSCOW),
        SearchCriteria(
            keyword=KeywordFilter("ёжик café"),
            price=PriceFilter(
                Currency.RUB,
                RentalPeriodUnit.DAY,
                min_amount=Decimal("0.00"),
                max_amount=Decimal("10.00"),
            ),
        ),
        SearchCriteria(
            keyword=KeywordFilter("ёжик café"),
            radius=RadiusFilter(MOSCOW, 1),
        ),
        SearchCriteria(
            city_id=CITY_MOSCOW,
            price=PriceFilter(
                Currency.RUB,
                RentalPeriodUnit.DAY,
                min_amount=Decimal("500.00"),
            ),
        ),
        cross_border_city_radius,
        SearchCriteria(
            price=PriceFilter(
                Currency.RUB,
                RentalPeriodUnit.HOUR,
                min_amount=Decimal("50.00"),
                max_amount=Decimal("100.00"),
            ),
            radius=RadiusFilter(ORIGIN, 5),
        ),
        # All 7 radius presets alone and combined with keyword + city + price.
        *(SearchCriteria(radius=RadiusFilter(ORIGIN, km)) for km in PERMITTED_RADII_KM),
        *(
            SearchCriteria(
                keyword=KeywordFilter("boundary marker"),
                city_id=CITY_DUP_A,
                price=PriceFilter(
                    Currency.RUB,
                    RentalPeriodUnit.HOUR,
                    min_amount=Decimal("50.00"),
                    max_amount=Decimal("100.00"),
                ),
                radius=RadiusFilter(ORIGIN, km),
            )
            for km in PERMITTED_RADII_KM
        ),
        four_filter,
    ]

    async def verify() -> None:
        async with _reader(database_settings) as session:
            adapter = PostgresCombinedSearchAdapter(session)
            results_by_criteria: dict[
                SearchCriteria, list[tuple[ListingId, int | None]]
            ] = {}
            for criteria in criteria_cases:
                actual = await adapter.find_matching(criteria)
                actual_pairs = [(m.listing_id, m.distance_bucket_km) for m in actual]
                expected: list[tuple[ListingId, int | None]] = []
                for candidate in candidates:
                    matched = evaluate_listing(
                        criteria, candidate, calculate=GeoPoint.distance_m_to
                    )
                    if matched is not None:
                        expected.append(
                            (
                                candidate.availability.listing_id,
                                matched.distance_bucket_km,
                            )
                        )
                expected.sort(key=lambda item: item[0].value)
                assert actual_pairs == expected
                results_by_criteria[criteria] = actual_pairs

            # Explicit non-trivial assertions guarding against token-OR, LIKE wildcards,
            # dropped criteria, and listing-sanity-bound leaks onto search centers.
            assert [
                lid.value.int
                for lid, _ in results_by_criteria[
                    SearchCriteria(keyword=KeywordFilter("ёжик strasse film"))
                ]
            ] == [1]
            assert [
                lid.value.int
                for lid, _ in results_by_criteria[
                    SearchCriteria(keyword=KeywordFilter("100%_\\*?"))
                ]
            ] == [1]
            assert (
                results_by_criteria[
                    SearchCriteria(keyword=KeywordFilter("ёжик ёжик ежик café café"))
                ]
                == results_by_criteria[
                    SearchCriteria(keyword=KeywordFilter("ёжик café"))
                ]
            )
            assert [
                lid.value.int
                for lid, _ in results_by_criteria[
                    SearchCriteria(keyword=KeywordFilter("ёжик café"))
                ]
            ] == [1, 19, 20, 21, 22]
            assert [
                lid.value.int
                for lid, _ in results_by_criteria[
                    SearchCriteria(
                        price=PriceFilter(
                            Currency.RUB,
                            RentalPeriodUnit.DAY,
                            min_amount=Decimal("500.00"),
                        )
                    )
                ]
            ] == [2, 3]
            assert results_by_criteria[four_filter] == [(ListingId(UUID(int=1)), 1)]
            assert results_by_criteria[cross_border_city_radius] == [
                (ListingId(UUID(int=21)), 25)
            ]
            for km in PERMITTED_RADII_KM:
                in_id, out_id = boundary_ids[km]
                combined_boundary = results_by_criteria[
                    SearchCriteria(
                        keyword=KeywordFilter("boundary marker"),
                        city_id=CITY_DUP_A,
                        price=PriceFilter(
                            Currency.RUB,
                            RentalPeriodUnit.HOUR,
                            min_amount=Decimal("50.00"),
                            max_amount=Decimal("100.00"),
                        ),
                        radius=RadiusFilter(ORIGIN, km),
                    )
                ]
                by_lid = dict(combined_boundary)
                assert by_lid.get(in_id) == km
                assert out_id not in by_lid

    asyncio.run(verify())


def test_single_statement_city_validation_concurrent_transition_and_historical_cities(
    migrator: sa.Engine, database_settings: DatabaseSettings
) -> None:
    with migrator.begin() as conn:
        conn.execute(
            listings.insert(),
            [
                _listing_row(
                    1, title="Moscow Active", city_id=CITY_MOSCOW, point=MOSCOW
                ),
                _listing_row(2, title="Dup A Active", city_id=CITY_DUP_A, point=ORIGIN),
                _listing_row(
                    3, title="Retired City Listing", city_id=CITY_RETIRED, point=None
                ),
                _listing_row(
                    4, title="Merged City Listing", city_id=CITY_MERGED, point=None
                ),
            ],
        )

    async def verify() -> None:
        engine = create_database_engine(database_settings)
        sql_log: list[str] = []

        def on_exec(
            _conn: object,
            _cursor: object,
            statement: str,
            *_rest: object,
        ) -> None:
            if statement.lstrip().upper().startswith(("SELECT", "WITH")):
                sql_log.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", on_exec)
        try:
            async with create_session_factory(engine).begin() as session:
                await session.execute(sa.text("SET TRANSACTION READ ONLY"))
                await session.execute(sa.text("SET LOCAL search_path = ''"))
                adapter = PostgresCombinedSearchAdapter(session)

                # Unknown city fails even with 0 matches in strictly 1 SQL statement.
                sql_log.clear()
                with pytest.raises(UnknownCityError):
                    await adapter.find_matching(
                        SearchCriteria(city_id=CityId(UUID(int=99999)))
                    )
                assert len(sql_log) == 1

                # RETIRED and MERGED cities fail with InactiveCityError (no silent redirect).
                for inactive_city in (CITY_RETIRED, CITY_MERGED):
                    sql_log.clear()
                    with pytest.raises(InactiveCityError):
                        await adapter.find_matching(
                            SearchCriteria(city_id=inactive_city)
                        )
                    assert len(sql_log) == 1

                # Active city with 0 matches returns () cleanly in 1 SQL statement.
                sql_log.clear()
                assert (
                    await adapter.find_matching(SearchCriteria(city_id=CITY_DUP_B))
                    == ()
                )
                assert len(sql_log) == 1

                # Omitted city_id=None includes historical RETIRED/MERGED listings & disambiguates.
                sql_log.clear()
                all_matches = await adapter.find_matching(SearchCriteria())
                assert len(sql_log) == 1
                by_id = {m.listing_id.value.int: m for m in all_matches}
                assert set(by_id) == {1, 2, 3, 4}
                assert by_id[1].city_label == "Москва"
                assert by_id[2].city_label == "Железногорск, Курская область"
                assert by_id[3].city_label == "Старый город"
                assert by_id[4].city_label == "Посёлок"

                # Concurrent retirement in separate migrator transaction:
                # uncommitted retirement stays invisible; committed retirement raises immediately.
                with migrator.connect() as mig_conn:
                    tx = mig_conn.begin()
                    try:
                        mig_conn.execute(
                            sa.text(
                                "UPDATE marketplace.city_catalog "
                                "SET status = 'RETIRED' WHERE city_id = :cid"
                            ),
                            {"cid": CITY_MOSCOW.value},
                        )
                        before_commit = await adapter.find_matching(
                            SearchCriteria(city_id=CITY_MOSCOW)
                        )
                        assert [m.listing_id.value.int for m in before_commit] == [1]
                        tx.commit()
                    except BaseException:
                        tx.rollback()
                        raise

                sql_log.clear()
                with pytest.raises(InactiveCityError):
                    await adapter.find_matching(SearchCriteria(city_id=CITY_MOSCOW))
                assert len(sql_log) == 1
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", on_exec)
            await engine.dispose()

    asyncio.run(verify())


def test_lifecycle_reapproval_and_isolated_deletion_exclusion(
    migrator: sa.Engine, database_settings: DatabaseSettings
) -> None:
    listing_id = ListingId(UUID(int=9201))
    event_ids = count(9200)
    sub_ids = count(9250)
    dec_ids = count(9260)
    audit_ids = count(9270)

    async def verify() -> None:
        engine = create_database_engine(database_settings)
        sessions = create_session_factory(engine)
        try:
            for uid, actor in (
                (UserId(UUID(int=9601)), OWNER_ACTOR),
                (MOD_ID, MOD_ACTOR),
            ):
                await IdentityService(
                    lambda: PostgresIdentityUnitOfWork(sessions, clock=lambda: NOW),
                    user_id_factory=lambda uid=uid: uid,
                    clock=lambda: NOW,
                ).register(
                    actor=actor,
                    display_name="Actor",
                    accepted_terms_version=VERSIONS.terms_version,
                    acknowledged_privacy_notice_version=VERSIONS.privacy_notice_version,
                    required_versions=VERSIONS,
                )
            await SuperModeratorBootstrapService(
                lambda: PostgresIdentityUnitOfWork(sessions, clock=lambda: NOW),
                owner_telegram_user_id=MOD_ACTOR.telegram_user_id,
            ).bootstrap()

            async def search(criteria: SearchCriteria) -> list[ListingId]:
                async with _reader(database_settings) as s:
                    return [
                        m.listing_id
                        for m in await PostgresCombinedSearchAdapter(s).find_matching(
                            criteria
                        )
                    ]

            clock_step = count(0)

            def next_time() -> datetime:
                return NOW + timedelta(minutes=next(clock_step))

            await ListingDraftService(
                lambda: PostgresListingDraftUnitOfWork(sessions),
                clock=next_time,
                listing_id_factory=lambda: listing_id,
            ).create_draft(
                actor=OWNER_ACTOR,
                required_versions=VERSIONS,
                title="Первая версия Ёлки",
                description="Первое описание комплекта",
                rental_terms="Self pickup",
                category=ListingCategory.EVENTS_PARTY,
                price=RentalPrice(
                    Decimal("300.00"), Currency.RUB, RentalPeriodUnit.DAY
                ),
                location=LocationDraftInput(CITY_MOSCOW, MOSCOW),
                photos=["photo-1", "photo-2"],
            )
            sub_svc = ListingSubmissionService(
                lambda: PostgresListingSubmissionUnitOfWork(sessions),
                clock=next_time,
                submission_id_factory=lambda: SubmissionId(UUID(int=next(sub_ids))),
                rate_limiter=PreventiveRateLimitService(_AllowSubmission()),
            )
            mod_svc = ListingModerationService(
                lambda: PostgresModerationUnitOfWork(
                    sessions,
                    clock=next_time,
                    event_id_factory=lambda: OutboxEventId(UUID(int=next(event_ids))),
                ),
                clock=next_time,
                decision_id_factory=lambda: ModerationDecisionId(
                    UUID(int=next(dec_ids))
                ),
            )
            life_svc = ListingLifecycleService(
                lambda: PostgresListingLifecycleUnitOfWork(
                    sessions,
                    clock=next_time,
                    event_id_factory=lambda: OutboxEventId(UUID(int=next(event_ids))),
                ),
                clock=next_time,
                audit_id_factory=lambda: ListingAdminActionId(
                    UUID(int=next(audit_ids))
                ),
            )

            s1 = (
                await sub_svc.submit_listing(
                    actor=OWNER_ACTOR, listing_id=listing_id, required_versions=VERSIONS
                )
            ).submission
            await mod_svc.approve_submission(
                actor=MOD_ACTOR,
                submission_id=s1.submission_id,
                required_versions=VERSIONS,
            )
            v1_criteria = SearchCriteria(keyword=KeywordFilter("первая елки"))
            assert await search(v1_criteria) == [listing_id]

            # Non-material contact_preferences edit preserves eligibility.
            non_mat = await life_svc.edit_own_listing(
                actor=OWNER_ACTOR,
                listing_id=listing_id,
                required_versions=VERSIONS,
                contact_preferences=ListingContactPreferences(
                    ListingContactMode.IN_BOT_AND_DIRECT, share_telegram_username=True
                ),
            )
            assert non_mat.is_material_change is False
            assert await search(v1_criteria) == [listing_id]

            # Material edit -> transitions to DRAFT -> excluded immediately.
            mat = await life_svc.edit_own_listing(
                actor=OWNER_ACTOR,
                listing_id=listing_id,
                required_versions=VERSIONS,
                title="Вторая версия Straße",
                price=RentalPrice(
                    Decimal("450.00"), Currency.RUB, RentalPeriodUnit.DAY
                ),
            )
            assert mat.is_material_change is True
            assert mat.listing.status is ListingStatus.DRAFT
            assert await search(SearchCriteria()) == []

            # Explicit resubmit and reapprove (v2) before testing unpublish/republish.
            s2 = (
                await sub_svc.submit_listing(
                    actor=OWNER_ACTOR, listing_id=listing_id, required_versions=VERSIONS
                )
            ).submission
            await mod_svc.approve_submission(
                actor=MOD_ACTOR,
                submission_id=s2.submission_id,
                required_versions=VERSIONS,
            )
            v2_criteria = SearchCriteria(
                keyword=KeywordFilter("вторая strasse"),
                price=PriceFilter(
                    Currency.RUB,
                    RentalPeriodUnit.DAY,
                    min_amount=Decimal("400.00"),
                    max_amount=Decimal("500.00"),
                ),
            )
            assert await search(v2_criteria) == [listing_id]
            assert await search(v1_criteria) == []

            # Unpublish -> excluded; republish -> matches again.
            await life_svc.unpublish_listing(
                actor=OWNER_ACTOR, listing_id=listing_id, required_versions=VERSIONS
            )
            assert await search(v2_criteria) == []
            await life_svc.republish_own_listing(
                actor=OWNER_ACTOR, listing_id=listing_id, required_versions=VERSIONS
            )
            assert await search(v2_criteria) == [listing_id]

            # Restriction applied -> excluded; lifted -> matches again.
            await life_svc.apply_restriction(
                actor=MOD_ACTOR,
                listing_id=listing_id,
                reason="Safety check",
                required_versions=VERSIONS,
            )
            assert await search(v2_criteria) == []
            await life_svc.lift_restriction(
                actor=MOD_ACTOR,
                listing_id=listing_id,
                reason="Cleared",
                required_versions=VERSIONS,
            )
            assert await search(v2_criteria) == [listing_id]

            # Runtime role remains denied DELETE; isolated migrator deletion excludes listing.
            with pytest.raises(ProgrammingError) as priv_err:
                async with engine.begin() as conn:
                    await conn.execute(
                        listings.delete().where(
                            listings.c.listing_id == listing_id.value
                        )
                    )
            assert isinstance(priv_err.value.orig, InsufficientPrivilege)

            with migrator.begin() as conn:
                conn.execute(
                    listing_photos.delete().where(
                        listing_photos.c.listing_id == listing_id.value
                    )
                )
                conn.execute(
                    listings.delete().where(listings.c.listing_id == listing_id.value)
                )
            assert await search(SearchCriteria()) == []
        finally:
            await engine.dispose()

    asyncio.run(verify())


def _plan_nodes(plan: dict[str, object]) -> Iterator[dict[str, object]]:
    yield plan
    children = plan.get("Plans", [])
    assert isinstance(children, list)
    for child in children:
        assert isinstance(child, dict)
        yield from _plan_nodes(child)


@pytest.mark.parametrize("generic", [False, True], ids=["default", "generic"])
def test_combined_radius_plan_uses_partial_gist_index(
    migrator: sa.Engine, database_settings: DatabaseSettings, generic: bool
) -> None:
    with migrator.begin() as conn:
        conn.execute(
            listings.insert(),
            _listing_row(
                1,
                title="Moscow Camera Ёжик",
                description="Combined spatial query target",
                price=RentalPrice(
                    Decimal("200.00"), Currency.RUB, RentalPeriodUnit.DAY
                ),
                city_id=CITY_MOSCOW,
                point=MOSCOW,
            ),
        )
        conn.execute(
            sa.text(
                "INSERT INTO marketplace.listings ("
                "listing_id, owner_user_id, status, title, normalized_title, "
                "description, normalized_description, category, "
                "price_amount, price_currency, price_period_unit, city_id, "
                "private_latitude, private_longitude, content_version, "
                "approved_content_version, is_active, is_restricted, "
                "created_at, updated_at"
                ") SELECT "
                "gen_random_uuid(), :owner, 'APPROVED', 'Item ' || g, 'item ' || g, "
                "'Far listing description ' || g, 'far listing description ' || g, "
                "'TOOLS', 200.00, 'RUB', 'DAY', :city, "
                "(-50.0 + ((g * 37) % 1000) * 0.1)::numeric(8, 6), "
                "(-160.0 + ((g * 73) % 3000) * 0.1)::numeric(9, 6), "
                "1, 1, TRUE, FALSE, :now, :now "
                "FROM generate_series(1, 3000) AS g"
            ),
            {"owner": OWNER_ID.value, "city": CITY_MOSCOW.value, "now": NOW},
        )
        conn.execute(sa.text("ANALYZE marketplace.listings"))

    criteria = SearchCriteria(
        keyword=KeywordFilter("moscow ежик"),
        city_id=CITY_MOSCOW,
        price=PriceFilter(
            Currency.RUB,
            RentalPeriodUnit.DAY,
            min_amount=Decimal("100.00"),
            max_amount=Decimal("300.00"),
        ),
        radius=RadiusFilter(MOSCOW, 5),
    )

    async def verify() -> None:
        async with _reader(database_settings) as session:
            if generic:
                await session.execute(
                    sa.text("SET LOCAL plan_cache_mode = force_generic_plan")
                )
            query = build_combined_search_query(criteria)
            compiled = query.compile(
                dialect=postgresql.dialect(paramstyle="numeric_dollar")
            )
            positiontup = compiled.positiontup
            assert positiontup is not None
            assert set(positiontup) == {
                "city_id",
                "center_lon",
                "center_lat",
                "radius_m",
                "price_currency",
                "price_period_unit",
                "price_min",
                "price_max",
                "kw_0",
                "kw_1",
            }
            assert set(positiontup) == set(compiled.params)

            def _pg_type_and_literal(value: object) -> tuple[str, str]:
                if isinstance(value, UUID):
                    return "uuid", f"'{value}'::uuid"
                if isinstance(value, Decimal):
                    return "numeric", f"{value}::numeric"
                if type(value) is float:
                    return "float8", f"{value}::float8"
                if type(value) is int:
                    return "integer", f"{value}::integer"
                if isinstance(value, str):
                    escaped = value.replace("'", "''")
                    return "text", f"'{escaped}'::text"
                raise AssertionError(f"Unexpected bound parameter type: {type(value)}")

            typed_params = [
                _pg_type_and_literal(compiled.params[name]) for name in positiontup
            ]
            sig = ", ".join(pg_type for pg_type, _ in typed_params)
            vals = ", ".join(pg_lit for _, pg_lit in typed_params)
            await session.execute(
                sa.text(f"PREPARE combined_plan ({sig}) AS {compiled}")
            )
            payload = await session.scalar(
                sa.text(f"EXPLAIN (FORMAT JSON, VERBOSE) EXECUTE combined_plan({vals})")
            )
            plan_counts = (
                await session.execute(
                    sa.text(
                        "SELECT generic_plans, custom_plans "
                        "FROM pg_catalog.pg_prepared_statements "
                        "WHERE name = 'combined_plan'"
                    )
                )
            ).one()
            assert plan_counts == ((1, 0) if generic else (0, 1))
            (prepared_row,) = (
                await session.execute(sa.text(f"EXECUTE combined_plan({vals})"))
            ).all()
            exec_counts = (
                await session.execute(
                    sa.text(
                        "SELECT generic_plans, custom_plans "
                        "FROM pg_catalog.pg_prepared_statements "
                        "WHERE name = 'combined_plan'"
                    )
                )
            ).one()
            assert exec_counts == ((2, 0) if generic else (0, 2))
            assert prepared_row == (await session.execute(query)).one()
            assert prepared_row.listing_id == UUID(int=1)
            await session.execute(sa.text("DEALLOCATE combined_plan"))

            assert isinstance(payload, list)
            nodes = list(_plan_nodes(payload[0]["Plan"]))
            spatial_nodes = [
                n
                for n in nodes
                if n.get("Index Name") == "ix_listings_public_eligible_location"
                and n.get("Node Type") in {"Index Scan", "Bitmap Index Scan"}
                and isinstance(cond := n.get("Index Cond"), str)
                and "&&" in cond
                and "_st_expand" in cond.lower()
            ]
            assert spatial_nodes, f"Expected partial GiST scan: {payload}"
            if generic:
                lon_idx = positiontup.index("center_lon") + 1
                lat_idx = positiontup.index("center_lat") + 1
                rad_idx = positiontup.index("radius_m") + 1
                assert any(
                    f"${lon_idx}" in str(n.get("Index Cond"))
                    and f"${lat_idx}" in str(n.get("Index Cond"))
                    and f"${rad_idx}" in str(n.get("Index Cond"))
                    and "55.7558" not in str(n.get("Index Cond"))
                    and "37.6173" not in str(n.get("Index Cond"))
                    for n in spatial_nodes
                ), (
                    f"Expected generic parameter placeholders in Index Cond: "
                    f"{spatial_nodes}"
                )

    asyncio.run(verify())


def test_privacy_read_only_aborted_transaction_and_corrupted_approved_rows(
    migrator: sa.Engine,
    database_settings: DatabaseSettings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with migrator.begin() as conn:
        conn.execute(
            listings.insert(), _listing_row(1, title="Secret Camera", point=NEAR_MOSCOW)
        )
        conn.execute(
            listing_photos.insert(),
            [
                {"listing_id": UUID(int=1), "position": 0, "file_id": "secret-file-0"},
                {"listing_id": UUID(int=1), "position": 1, "file_id": "secret-file-1"},
            ],
        )

    criteria = SearchCriteria(
        keyword=KeywordFilter("secret camera"),
        radius=RadiusFilter(MOSCOW, 5),
    )

    async def verify() -> None:
        with caplog.at_level(logging.DEBUG, logger="marketplace"):
            async with _reader(database_settings) as session:
                adapter = PostgresCombinedSearchAdapter(session)
                (match,) = await adapter.find_matching(criteria)
                assert [f.name for f in fields(match)] == [
                    "listing_id",
                    "title",
                    "category",
                    "price",
                    "city_label",
                    "photo_count",
                    "created_at",
                    "distance_bucket_km",
                ]
                assert match.photo_count == 2
                assert match.distance_bucket_km == 1
                assert "secret-file" not in repr(match)
                for secret in ("55.7558", "37.6173", "55.76", "37.62", "secret-file"):
                    assert secret not in caplog.text

                with pytest.raises(DataError):
                    await session.execute(sa.text("SELECT 1 / 0"))
                with pytest.raises(DBAPIError) as raw_err:
                    await session.execute(build_combined_search_query(criteria))
                assert isinstance(raw_err.value.orig, InFailedSqlTransaction)
                assert "[SQL parameters hidden due to hide_parameters=True]" in str(
                    raw_err.value
                )

                with pytest.raises(
                    CombinedSearchQueryError, match="^Combined search query failed$"
                ) as exc:
                    await adapter.find_matching(criteria)
                assert exc.value.__cause__ is None
                assert exc.value.__context__ is None
                formatted = "".join(traceback.format_exception(exc.value))
                for secret in (
                    "55.7558",
                    "37.6173",
                    "secret",
                    "InFailedSqlTransaction",
                ):
                    assert secret not in formatted
                    assert secret not in caplog.text

    asyncio.run(verify())

    # Corrupted APPROVED rows with NULL city_id / description / category / price fail closed.
    corrupted_rows = (
        _listing_row(10, city_id=None, point=None),
        _listing_row(10, description=None),
        _listing_row(10, category=None),
        _listing_row(10, price=None),
    )
    for bad_row in corrupted_rows:
        with migrator.begin() as conn:
            conn.execute(sa.text("DELETE FROM marketplace.listing_photos"))
            conn.execute(sa.text("DELETE FROM marketplace.listings"))
            conn.execute(listings.insert(), bad_row)

        async def verify_corrupt() -> None:
            async with _reader(database_settings) as session:
                with pytest.raises(
                    CombinedSearchQueryError, match="^Combined search query failed$"
                ) as exc:
                    await PostgresCombinedSearchAdapter(session).find_matching(
                        SearchCriteria()
                    )
                assert exc.value.__cause__ is None
                assert exc.value.__context__ is None

        asyncio.run(verify_corrupt())
