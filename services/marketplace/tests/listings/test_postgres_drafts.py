"""Private listing draft persistence against disposable PostgreSQL."""

import asyncio
import os
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import cast
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from psycopg.errors import (
    CheckViolation,
    ForeignKeyViolation,
    InsufficientPrivilege,
    UniqueViolation,
)
from sqlalchemy import Connection, create_engine, event, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from marketplace.db.engine import create_session_factory
from marketplace.db.settings import DatabaseSettings, migration_url_from_env
from marketplace.discovery.domain.location import (
    CityId,
    GeoPoint,
    InactiveCityError,
    ListingLocation,
)
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import RequiredLegalVersions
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
from marketplace.listings.application.ports import (
    ConcurrentListingUpdateError,
    ListingAccessDeniedError,
    ListingNotFoundError,
)
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingContactMode,
    ListingContactPreferences,
    ListingId,
    ListingValidationError,
)
from marketplace.listings.infrastructure.uow import PostgresListingDraftUnitOfWork

pytestmark = pytest.mark.postgres

NOW = datetime(2026, 12, 13, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)
OWNER = TrustedTelegramIdentity(TelegramUserId(123))
OTHER = TrustedTelegramIdentity(TelegramUserId(456))
REQUIRED = RequiredLegalVersions("terms-v2", "privacy-v3")
CITY = CityId(UUID(int=100))
OTHER_CITY = CityId(UUID(int=101))
POINT = GeoPoint(Decimal("0.000000"), Decimal("35.351123"))
FREE = RentalPrice(Decimal("0.00"), Currency.RUB, RentalPeriodUnit.DAY)
HIGH = RentalPrice(Decimal("9999999999999999.99"), Currency.EUR, RentalPeriodUnit.WEEK)
DIRECT = ListingContactPreferences(
    ListingContactMode.IN_BOT_AND_DIRECT, share_phone=True, share_email=True
)


def migrator_sql(statement: str, **values: object) -> None:
    engine = create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    try:
        with engine.begin() as connection:
            connection.execute(text(statement), values)
    finally:
        engine.dispose()


class DraftDatabase:
    def __init__(self, engine: AsyncEngine, runner: asyncio.Runner) -> None:
        self.engine = engine
        self.run = runner.run
        self.sessions = create_session_factory(engine)
        self.now = NOW
        self.listing_id = ListingId(UUID(int=2))
        self.service = ListingDraftService(
            self.uow, clock=lambda: self.now, listing_id_factory=lambda: self.listing_id
        )

    def uow(self) -> PostgresListingDraftUnitOfWork:
        return PostgresListingDraftUnitOfWork(self.sessions, clock=lambda: self.now)

    async def register(self, actor: TrustedTelegramIdentity) -> None:
        service = IdentityService(
            lambda: PostgresIdentityUnitOfWork(self.sessions, clock=lambda: NOW),
            user_id_factory=lambda: UserId(UUID(int=actor.telegram_user_id.value)),
            clock=lambda: NOW,
        )
        await service.register(
            actor=actor,
            display_name="Registered user",
            accepted_terms_version=REQUIRED.terms_version,
            acknowledged_privacy_notice_version=REQUIRED.privacy_notice_version,
            required_versions=REQUIRED,
        )

    async def create_full(self, price: RentalPrice = FREE) -> ListingDraft:
        return await self.service.create_draft(
            actor=OWNER,
            required_versions=REQUIRED,
            title="Camera kit",
            description="Camera and lens kit",
            rental_terms="Pickup at noon",
            category=ListingCategory.PHOTO_VIDEO,
            price=price,
            location=LocationDraftInput(CITY, POINT),
            contact_preferences=DIRECT,
            photos=["a", "b"],
        )

    async def get(self) -> ListingDraft:
        return await self.service.get_own_draft(
            actor=OWNER, required_versions=REQUIRED, listing_id=self.listing_id
        )

    async def stored(self) -> tuple[object, ...]:
        async with self.engine.connect() as connection:
            row = await connection.execute(
                text(
                    "SELECT l.row_version, l.title, ARRAY("
                    "SELECT p.file_id FROM marketplace.listing_photos AS p "
                    "WHERE p.listing_id = l.listing_id ORDER BY p.position) "
                    "FROM marketplace.listings AS l WHERE l.listing_id = :id"
                ),
                {"id": self.listing_id.value},
            )
            return tuple(row.one())


@pytest.fixture
def db(database_settings: DatabaseSettings) -> Iterator[DraftDatabase]:
    command.upgrade(Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head")
    cleanup = (
        "TRUNCATE marketplace.listing_moderation_decisions, "
        "marketplace.listing_admin_audit_records, marketplace.listing_submissions, "
        "marketplace.listing_photos, marketplace.listings, "
        "marketplace.city_catalog, marketplace.permission_audit_records, "
        "marketplace.administrative_access_permissions, marketplace.administrative_access, "
        "marketplace.direct_contact_disclosure_events, "
        "marketplace.user_legal_record_events, marketplace.users"
    )
    migrator_sql(cleanup)
    engine = create_async_engine(
        database_settings.database_url,
        hide_parameters=True,
        isolation_level="SERIALIZABLE",
        connect_args={"options": "-c timezone=Europe/Bucharest"},
    )
    with asyncio.Runner() as runner:
        database = DraftDatabase(engine, runner)
        try:
            database.run(database.register(OWNER))
            migrator_sql(
                "INSERT INTO marketplace.city_catalog "
                "(city_id, country_code, name_ru, region_name, created_at, updated_at) "
                "VALUES (:city, 'RU', 'Город', 'Регион', :now, :now), "
                "(:other, 'RU', 'Другой город', 'Регион', :now, :now)",
                city=CITY.value,
                other=OTHER_CITY.value,
                now=NOW,
            )
            yield database
        finally:
            runner.run(engine.dispose())
            migrator_sql(cleanup)


@contextmanager
def record_sql(db: DraftDatabase) -> Generator[list[tuple[Connection, str, str]]]:
    statements: list[tuple[Connection, str, str]] = []

    def record(
        connection: Connection, _: object, statement: str, *args: object
    ) -> None:
        statements.append((connection, statement, connection.get_isolation_level()))

    event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", record)


def test_service_round_trip_and_order(db: DraftDatabase) -> None:
    async def verify() -> None:
        with pytest.raises(ListingNotFoundError):
            await db.get()
        minimal = await db.service.create_draft(
            actor=OWNER, required_versions=REQUIRED, title="Tripod"
        )
        assert not minimal.is_public and not minimal.is_ready_for_submission
        assert minimal.photos == () and minimal.location is None
        assert await db.get() == minimal

        db.listing_id = ListingId(UUID(int=1))
        with record_sql(db) as create_queries:
            full = await db.create_full()
        assert len({connection for connection, _, _ in create_queries}) == 1
        assert {level for _, _, level in create_queries} == {"READ COMMITTED"}
        sql = " ".join(query for _, query, _ in create_queries)
        for table in ("users", "city_catalog", "listings", "listing_photos"):
            assert f"marketplace.{table}" in sql
        with record_sql(db) as get_queries:
            loaded = await db.get()
        assert loaded == full and full.is_ready_for_submission and not full.is_public
        assert loaded.created_at.tzinfo is UTC and loaded.updated_at.tzinfo is UTC
        assert loaded.price and str(loaded.price.amount) == "0.00"
        assert loaded.location == ListingLocation(CITY, POINT)
        assert loaded.contact_preferences == DIRECT and loaded.photos == ("a", "b")
        assert_single_listing_join(get_queries)

        db.now = LATER
        db.listing_id = ListingId(UUID(int=0))
        high = await db.service.create_draft(
            actor=OWNER,
            required_versions=REQUIRED,
            title="Cinema kit",
            price=HIGH,
            location=LocationDraftInput(OTHER_CITY),
        )
        loaded = await db.get()
        assert loaded == high and loaded.location == ListingLocation(OTHER_CITY)
        assert loaded.price and str(loaded.price.amount) == "9999999999999999.99"
        with record_sql(db) as list_queries:
            assert await db.service.list_own_drafts(
                actor=OWNER, required_versions=REQUIRED
            ) == (full, minimal, high)
        assert_single_listing_join(list_queries)
        async with db.engine.connect() as connection:
            assert (
                await connection.scalar(text("SELECT current_user"))
                == "marketplace_app"
            )

    db.run(verify())


def assert_single_listing_join(
    queries: list[tuple[Connection, str, str]],
) -> None:
    listing_queries = [sql for _, sql, _ in queries if "marketplace.listings" in sql]
    assert len(listing_queries) == 1
    assert "LEFT OUTER JOIN marketplace.listing_photos" in listing_queries[0]


def test_edit_replace_reorder_and_clear(db: DraftDatabase) -> None:
    async def verify() -> None:
        await db.create_full()
        db.now = LATER
        edited = await db.service.edit_draft(
            actor=OWNER,
            required_versions=REQUIRED,
            listing_id=db.listing_id,
            title="Video kit",
            description="Updated video kit",
            rental_terms="Return by noon",
            category=ListingCategory.ELECTRONICS,
            price=HIGH,
            location=LocationDraftInput(OTHER_CITY),
            contact_preferences=ListingContactPreferences(),
            photos=["b", "a"],
        )
        assert await db.get() == edited
        assert edited.title == "Video kit"
        assert edited.description == "Updated video kit"
        assert edited.rental_terms == "Return by noon"
        assert edited.category is ListingCategory.ELECTRONICS
        assert edited.photos == ("b", "a")
        assert edited.location == ListingLocation(OTHER_CITY)
        assert edited.price == HIGH and edited.updated_at == LATER
        assert edited.contact_preferences == ListingContactPreferences()

        with record_sql(db) as queries:
            unchanged_photos = await db.service.edit_draft(
                actor=OWNER,
                required_versions=REQUIRED,
                listing_id=db.listing_id,
                title="Video kit with case",
            )
        assert unchanged_photos.photos == ("b", "a")
        assert not photo_writes(queries)

        cleared = await db.service.edit_draft(
            actor=OWNER,
            required_versions=REQUIRED,
            listing_id=db.listing_id,
            description=None,
            rental_terms=None,
            category=None,
            price=None,
            location=None,
            photos=[],
        )
        assert await db.get() == cleared
        assert cleared.photos == ()
        assert (
            cleared.description,
            cleared.rental_terms,
            cleared.category,
            cleared.price,
            cleared.location,
        ) == (None,) * 5

    db.run(verify())


def photo_writes(queries: list[tuple[Connection, str, str]]) -> list[str]:
    return [
        sql
        for _, sql, _ in queries
        if sql.startswith(("INSERT ", "UPDATE ", "DELETE "))
        and "marketplace.listing_photos" in sql
    ]


@pytest.mark.parametrize("status", ["RETIRED", "MERGED"])
def test_edit_omitting_inactive_city_preserves_existing_reference(
    db: DraftDatabase, status: str
) -> None:
    original = db.run(db.create_full())
    migrator_sql(
        "UPDATE marketplace.city_catalog SET status = :status, "
        "merged_into_city_id = :target WHERE city_id = :city",
        status=status,
        target=OTHER_CITY.value if status == "MERGED" else None,
        city=CITY.value,
    )

    async def verify() -> None:
        with pytest.raises(InactiveCityError):
            await db.service.edit_draft(
                actor=OWNER,
                required_versions=REQUIRED,
                listing_id=db.listing_id,
                location=LocationDraftInput(CITY),
                photos=["discarded"],
            )
        assert await db.get() == original
        assert await db.stored() == (1, original.title, ["a", "b"])
        edited = await db.service.edit_draft(
            actor=OWNER,
            required_versions=REQUIRED,
            listing_id=db.listing_id,
            title="Updated camera kit",
        )
        assert await db.get() == edited
        assert edited.location == original.location and edited.photos == original.photos

    db.run(verify())


@pytest.mark.parametrize("moderator", [False, True])
def test_non_owner_cannot_read_or_edit(db: DraftDatabase, moderator: bool) -> None:
    original = db.run(db.create_full())
    db.run(db.register(OTHER))
    if moderator:
        migrator_sql(
            "INSERT INTO marketplace.administrative_access (user_id, updated_at) "
            "SELECT user_id, :now FROM marketplace.users WHERE telegram_user_id = :id",
            now=NOW,
            id=OTHER.telegram_user_id.value,
        )
        migrator_sql(
            "INSERT INTO marketplace.administrative_access_permissions (user_id, permission) "
            "SELECT user_id, 'MODERATE_LISTINGS' FROM marketplace.users WHERE telegram_user_id = :id",
            id=OTHER.telegram_user_id.value,
        )

    async def verify() -> None:
        with pytest.raises(ListingAccessDeniedError):
            await db.service.get_own_draft(
                actor=OTHER, required_versions=REQUIRED, listing_id=db.listing_id
            )
        with pytest.raises(ListingAccessDeniedError):
            await db.service.edit_draft(
                actor=OTHER,
                required_versions=REQUIRED,
                listing_id=db.listing_id,
                title="Forbidden edit",
                photos=["discarded"],
            )
        assert (
            await db.service.list_own_drafts(actor=OTHER, required_versions=REQUIRED)
            == ()
        )
        assert await db.get() == original
        assert await db.stored() == (1, original.title, ["a", "b"])

    db.run(verify())


def test_failed_validation_and_rollback_preserve_draft(db: DraftDatabase) -> None:
    async def verify() -> None:
        original = await db.create_full()
        for bad_price in (Decimal("-1"), Decimal("NaN"), Decimal("Infinity")):
            with pytest.raises(ListingValidationError):
                await db.service.edit_draft(
                    actor=OWNER,
                    required_versions=REQUIRED,
                    listing_id=db.listing_id,
                    price=cast("RentalPrice", bad_price),
                    photos=["discarded"],
                )
        with pytest.raises(ListingValidationError):
            await db.service.edit_draft(
                actor=OWNER,
                required_versions=REQUIRED,
                listing_id=db.listing_id,
                title="x",
                photos=["discarded"],
            )
        assert await db.stored() == (1, original.title, ["a", "b"])

        for explicit in (True, False):
            async with db.uow() as uow:
                loaded = await uow.drafts.get_by_id(db.listing_id)
                assert loaded == original
                changed = original.with_updates(
                    updated_at=LATER, title="Uncommitted edit", photos=["discarded"]
                )
                await uow.drafts.save(changed)
                revised = changed.with_updates(updated_at=LATER, photos=["revised"])
                await uow.drafts.save(revised)
                assert await uow.drafts.get_by_id(db.listing_id) == revised
                if explicit:
                    await uow.rollback()
            assert await db.get() == original
            assert await db.stored() == (1, original.title, ["a", "b"])

    db.run(verify())


@pytest.mark.parametrize("blocked", [False, True])
def test_optimistic_lock_race(db: DraftDatabase, blocked: bool) -> None:
    async def verify() -> None:
        original = await db.create_full()
        async with db.uow() as winner, db.uow() as loser:
            first = await winner.drafts.get_by_id(db.listing_id)
            (second,) = await loser.drafts.list_by_owner(original.owner_user_id)
            assert first == second == original
            assert await db.stored() == (1, original.title, ["a", "b"])
            winning = original.with_updates(
                updated_at=LATER, title="Winning title", photos=["winner", "a"]
            )
            losing = second.with_updates(
                updated_at=LATER, title="Losing title", photos=["loser"]
            )
            await winner.drafts.save(winning)
            with record_sql(db) as loser_queries:
                if blocked:
                    task = asyncio.create_task(loser.drafts.save(losing))
                    try:
                        await wait_for_blocked_update(db)
                        assert not task.done()
                        await winner.commit()
                        with pytest.raises(ConcurrentListingUpdateError):
                            await asyncio.wait_for(task, timeout=5)
                    finally:
                        if not task.done():
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
                else:
                    await winner.commit()
                    with pytest.raises(ConcurrentListingUpdateError):
                        await loser.drafts.save(losing)
            assert not photo_writes(loser_queries)
            assert await db.get() == winning
            assert await db.stored() == (2, "Winning title", ["winner", "a"])

    db.run(verify())


async def wait_for_blocked_update(db: DraftDatabase) -> None:
    statement = text(
        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
        "WHERE datname = current_database() AND usename = current_user "
        "AND query LIKE 'UPDATE marketplace.listings %' "
        "AND cardinality(pg_blocking_pids(pid)) > 0)"
    )
    async with asyncio.timeout(5), db.engine.connect() as observer:
        while not await observer.scalar(statement):
            await observer.rollback()
            await asyncio.sleep(0.01)


def test_duplicate_insert_and_save_without_snapshot(db: DraftDatabase) -> None:
    original = db.run(db.create_full())
    with pytest.raises(ConcurrentListingUpdateError):
        db.run(db.create_full(HIGH))

    async def verify() -> None:
        async with db.uow() as uow:
            with record_sql(db) as queries, pytest.raises(ConcurrentListingUpdateError):
                await uow.drafts.save(original)
        assert queries == []
        assert await db.get() == original
        assert await db.stored() == (1, original.title, ["a", "b"])

    db.run(verify())


@pytest.mark.parametrize(
    "change",
    [
        "status = 'ACTIVE'",
        "price_amount = -1",
        "price_currency = NULL",
        "city_id = NULL",
        "private_latitude = NULL",
        "private_latitude = 91",
        "private_longitude = 181",
        "contact_mode = 'IN_BOT_ONLY'",
        "share_phone = false, share_email = false",
    ],
)
def test_listing_check_constraints(db: DraftDatabase, change: str) -> None:
    original = db.run(db.create_full())
    with pytest.raises(IntegrityError) as error:
        migrator_sql(
            f"UPDATE marketplace.listings SET {change} WHERE listing_id = :id",
            id=db.listing_id.value,
        )
    assert isinstance(error.value.orig, CheckViolation)
    assert db.run(db.get()) == original


@pytest.mark.parametrize(
    ("position", "file_id", "violation"),
    [(10, "new", CheckViolation), (2, "a", UniqueViolation)],
)
def test_photo_constraints(
    db: DraftDatabase, position: int, file_id: str, violation: type[Exception]
) -> None:
    original = db.run(db.create_full())
    with pytest.raises(IntegrityError) as error:
        migrator_sql(
            "INSERT INTO marketplace.listing_photos (listing_id, position, file_id) "
            "VALUES (:id, :position, :file_id)",
            id=db.listing_id.value,
            position=position,
            file_id=file_id,
        )
    assert isinstance(error.value.orig, violation)
    assert db.run(db.get()) == original


@pytest.mark.parametrize("table", ["users", "city_catalog", "listings"])
def test_listing_foreign_keys_are_restrictive(db: DraftDatabase, table: str) -> None:
    original = db.run(db.create_full())
    statements = {
        "users": (
            "DELETE FROM marketplace.user_legal_record_events WHERE user_id = :id",
            "DELETE FROM marketplace.users WHERE user_id = :id",
        ),
        "city_catalog": ("DELETE FROM marketplace.city_catalog WHERE city_id = :id",),
        "listings": ("DELETE FROM marketplace.listings WHERE listing_id = :id",),
    }
    ids = {
        "users": original.owner_user_id.value,
        "city_catalog": CITY.value,
        "listings": original.listing_id.value,
    }
    constraints = {
        "users": "listings_owner_user_id_fkey",
        "city_catalog": "listings_city_id_fkey",
        "listings": "listing_photos_listing_id_fkey",
    }
    # Isolate each FK without persisting any of the attempted deletes.
    engine = create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    try:
        with pytest.raises(IntegrityError) as error, engine.begin() as connection:
            for statement in statements[table]:
                connection.execute(text(statement), {"id": ids[table]})
        assert isinstance(error.value.orig, ForeignKeyViolation)
        assert error.value.orig.diag.constraint_name == constraints[table]
    finally:
        engine.dispose()
    assert db.run(db.get()) == original


def test_runtime_cannot_delete_listing(db: DraftDatabase) -> None:
    async def verify() -> None:
        original = await db.create_full()
        with pytest.raises(ProgrammingError) as error:
            async with db.engine.begin() as connection:
                await connection.execute(text("DELETE FROM marketplace.listings"))
        assert isinstance(error.value.orig, InsufficientPrivilege)
        assert await db.get() == original

    db.run(verify())


def set_non_draft_state(draft: ListingDraft, status: str) -> None:
    migrator_sql(
        "UPDATE marketplace.listings SET status = :status, "
        "approved_content_version = :approved, active_submission_id = :submission "
        "WHERE listing_id = :id",
        id=draft.listing_id.value,
        status=status,
        approved=1 if status == "APPROVED" else None,
        submission=UUID(int=300) if status == "PENDING_MODERATION" else None,
    )


@pytest.mark.parametrize("status", ["PENDING_MODERATION", "APPROVED", "REJECTED"])
def test_draft_reads_exclude_non_drafts(db: DraftDatabase, status: str) -> None:
    original = db.run(db.create_full())
    set_non_draft_state(original, status)

    async def verify() -> None:
        async with db.uow() as uow:
            assert await uow.drafts.get_by_id(original.listing_id) is None
            assert await uow.drafts.list_by_owner(original.owner_user_id) == ()

    db.run(verify())


def test_draft_save_checks_status_even_when_row_version_matches(
    db: DraftDatabase,
) -> None:
    async def verify() -> None:
        original = await db.create_full()
        async with db.uow() as uow:
            assert await uow.drafts.get_by_id(original.listing_id) == original
            set_non_draft_state(original, "PENDING_MODERATION")
            changed = original.with_updates(updated_at=LATER, photos=["new"])
            with record_sql(db) as queries, pytest.raises(ConcurrentListingUpdateError):
                await uow.drafts.save(changed)
            assert not photo_writes(queries)
        assert await db.stored() == (1, original.title, ["a", "b"])

    db.run(verify())


def test_draft_content_version_tracks_material_edits(db: DraftDatabase) -> None:
    async def verify() -> None:
        original = await db.create_full()
        version = text("SELECT content_version FROM marketplace.listings")
        async with db.engine.connect() as observer:
            assert await observer.scalar(version) == 1
        changed = original.with_updates(updated_at=LATER, photos=["b", "a"])
        private = changed.with_updates(
            updated_at=LATER, contact_preferences=ListingContactPreferences()
        )
        noop = private.with_updates(updated_at=LATER, title=" Camera kit ")
        for draft in (changed, private, noop):
            async with db.uow() as uow:
                await uow.drafts.get_by_id(db.listing_id)
                await uow.drafts.save(draft)
                await uow.commit()
            async with db.engine.connect() as observer:
                assert await observer.scalar(version) == 2

    db.run(verify())
