"""Public detail reads through the actual use case and a runtime-role transaction."""

import asyncio
from dataclasses import fields, replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from typing import Protocol
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from marketplace.db.settings import DatabaseSettings
from marketplace.discovery.application import detail as detail_mod
from marketplace.discovery.application.detail import (
    DetailAccess,
    DetailUnavailableError,
    ListingDetail,
    PublicListingDetail,
)
from marketplace.discovery.infrastructure.detail_query import PostgresListingDetailQuery
from marketplace.discovery.infrastructure.tables import city_catalog
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    IdentityLookup,
    UnregisteredUserError,
)
from marketplace.identity.application.rate_limits import (
    PreventiveRateLimitService,
    RateLimiterUnavailableError,
    RateLimitExceededError,
)
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.rate_limits import RateLimitAction
from marketplace.identity.domain.values import ActorMismatchError
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.values import ListingContactMode, ListingId
from marketplace.listings.infrastructure.tables import listing_photos, listings

pytestmark = pytest.mark.postgres
_support = run_path(str(Path(__file__).with_name("test_postgres_combined_search.py")))
_access = run_path(str(Path(__file__).with_name("test_public_detail.py")))
migrator = _support["migrator"]
_reader = _support["_reader"]
_listing = _support["_listing_row"]
NOW = _support["NOW"]
CITY = _support["CITY_MOSCOW"].value
TARGET = _access["TARGET"]
ACTOR = _access["ACTOR"]
VERSIONS = RequiredLegalVersions("1", "2")


class _StoreFlag(Protocol):
    unavailable: bool
    calls: list[tuple[str, int, int]]


class _Permissions(DetailAccess, IdentityLookup, Protocol):
    limits: PreventiveRateLimitService


class _ConfigurablePermissions(_Permissions, Protocol):
    user: object
    allowed: bool
    store: _StoreFlag


def _service(
    session: AsyncSession, permissions: _Permissions | None = None
) -> PublicListingDetail:
    permissions = permissions if permissions is not None else _access["Reads"]()
    return PublicListingDetail(
        listings=PostgresListingDetailQuery(session),
        identities=permissions,
        limits=permissions.limits,
        access=permissions,
        required_versions=VERSIONS,
    )


def _seed(writer: sa.Connection, *, count: int = 0, **changes: object) -> None:
    writer.execute(listings.insert().values(**(_listing(TARGET.value.int) | changes)))
    if count:
        writer.execute(
            listing_photos.insert(),
            [
                {
                    "listing_id": TARGET.value,
                    "position": i,
                    "file_id": f"private-file-{i}",
                }
                for i in reversed(range(count))
            ],
        )


async def _open(
    session: AsyncSession, target: ListingId = TARGET
) -> ListingDetail | None:
    return await _service(session).execute(actor=ACTOR, listing_id=target)


def _assert_current(detail: ListingDetail | None) -> ListingDetail:
    assert detail is not None
    return detail


@pytest.mark.parametrize(
    ("count", "amount", "with_coordinates"),
    [(0, "0.00", False), (1, "7.05", True), (10, "99.99", True)],
)
def test_exact_public_projection(
    migrator: sa.Engine,
    database_settings: DatabaseSettings,
    count: int,
    amount: str,
    with_coordinates: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with migrator.begin() as writer:
        _seed(
            writer,
            count=count,
            price_amount=Decimal(amount),
            private_latitude=Decimal("3.000001") if with_coordinates else None,
            private_longitude=Decimal("4.000001") if with_coordinates else None,
        )

    async def verify() -> None:
        async with _reader(database_settings) as session:
            detail = _assert_current(await _open(session))
            actual = {f.name: getattr(detail, f.name) for f in fields(detail)}
            assert actual == {
                "listing_id": TARGET,
                "title": "Camera Lens",
                "description": "Full frame digital lens kit",
                "rental_terms": "Standard deposit",
                "category": _support["ListingCategory"].PHOTO_VIDEO,
                "price": RentalPrice(
                    Decimal(amount), Currency.RUB, RentalPeriodUnit.DAY
                ),
                "city_label": "Москва",
                "photo_positions": tuple(range(count)),
                "contact_mode": ListingContactMode.IN_BOT_ONLY,
                "created_at": NOW,
                "updated_at": NOW,
            }
            public = str(actual)
            for hidden in (
                "private-file-",
                str(_support["OWNER_ID"].value),
                str(CITY),
                "3.000001",
                "4.000001",
            ):
                assert hidden not in public and hidden not in caplog.text
            assert (
                await PostgresListingDetailQuery(session).fetch(
                    ListingId(UUID(int=999))
                )
                is None
            )

    asyncio.run(verify())


def test_each_open_sees_current_catalog_and_lifecycle(
    migrator: sa.Engine,
    database_settings: DatabaseSettings,
) -> None:
    with migrator.begin() as writer:
        _seed(writer, count=1)

    async def verify() -> None:
        async with _reader(database_settings) as session:
            assert _assert_current(await _open(session)).city_label == "Москва"
            with migrator.begin() as writer:
                writer.execute(
                    city_catalog.update()
                    .where(city_catalog.c.city_id == _support["CITY_RETIRED"].value)
                    .values(name_ru="Москва")
                )
            assert _assert_current(await _open(session)).city_label == "Москва, Москва"
            for status, target in [
                ("RETIRED", None),
                ("MERGED", _support["CITY_DUP_A"].value),
            ]:
                with migrator.begin() as writer:
                    writer.execute(
                        city_catalog.update()
                        .where(city_catalog.c.city_id == CITY)
                        .values(
                            status=status,
                            name_ru="Старое имя",
                            merged_into_city_id=target,
                            center_latitude=None,
                            center_longitude=None,
                            max_radius_km=None,
                        )
                    )
                assert _assert_current(await _open(session)).city_label == "Старое имя"
            update = listings.update().where(listings.c.listing_id == TARGET.value)
            with migrator.begin() as writer:
                writer.execute(
                    update.values(
                        contact_mode="IN_BOT_AND_DIRECT",
                        share_phone=True,
                        updated_at=NOW + timedelta(seconds=1),
                    )
                )
            detail = _assert_current(await _open(session))
            assert detail.contact_mode is ListingContactMode.IN_BOT_AND_DIRECT
            assert detail.updated_at == NOW + timedelta(seconds=1)
            for restrict in (False, True):
                with migrator.begin() as writer:
                    writer.execute(
                        update.values(is_restricted=restrict, is_active=restrict)
                    )
                assert await _open(session) is None
            with migrator.begin() as writer:
                writer.execute(
                    update.values(
                        status="DRAFT",
                        is_active=False,
                        is_restricted=False,
                        approved_content_version=None,
                        content_version=2,
                        title="Revised camera",
                        normalized_title="revised camera",
                    )
                )
            assert await _open(session) is None
            with migrator.begin() as writer:
                writer.execute(
                    update.values(
                        status="APPROVED", is_active=True, approved_content_version=2
                    )
                )
            assert _assert_current(await _open(session)).title == "Revised camera"
            with migrator.begin() as writer:
                writer.execute(
                    listing_photos.delete().where(
                        listing_photos.c.listing_id == TARGET.value
                    )
                )
                writer.execute(
                    listings.delete().where(listings.c.listing_id == TARGET.value)
                )
            assert await _open(session) is None

    asyncio.run(verify())


@pytest.mark.parametrize("writer_first", [False, True])
def test_one_snapshot_across_photo_catalog_and_listing(
    migrator: sa.Engine, database_settings: DatabaseSettings, writer_first: bool
) -> None:
    with migrator.begin() as writer:
        _seed(writer, count=1)

    async def verify() -> None:
        async with _reader(database_settings) as session, asyncio.timeout(10):
            # Two independent database connections. The reader's read-only transaction
            # stays open across commit, showing READ COMMITTED, not connection caching.
            with migrator.connect() as writer, writer.begin() as tx:
                assert writer.scalar(
                    sa.text("select pg_backend_pid()")
                ) != await session.scalar(sa.text("select pg_backend_pid()"))
                writer.execute(
                    listings.update()
                    .where(listings.c.listing_id == TARGET.value)
                    .values(title="Revised camera", normalized_title="revised camera")
                )
                writer.execute(
                    city_catalog.update()
                    .where(city_catalog.c.city_id == CITY)
                    .values(name_ru="Новое имя")
                )
                writer.execute(
                    listing_photos.insert().values(
                        listing_id=TARGET.value, position=1, file_id="private-file-new"
                    )
                )
                if not writer_first:
                    seen = _assert_current(await _open(session))
                    assert (seen.title, seen.city_label, seen.photo_positions) == (
                        "Camera Lens",
                        "Москва",
                        (0,),
                    )
                tx.commit()
                seen = _assert_current(await _open(session))
                assert (seen.title, seen.city_label, seen.photo_positions) == (
                    "Revised camera",
                    "Новое имя",
                    (0, 1),
                )

    asyncio.run(verify())


async def _configure_denial(
    reason: str, perms: _ConfigurablePermissions
) -> tuple[type[Exception], int]:
    legal_err = getattr(detail_mod, "DetailLegalRecordsRequiredError", None)
    assert isinstance(legal_err, type)
    assert issubclass(legal_err, AuthorizationDeniedError)
    claim = ACTOR.telegram_user_id.value
    if reason == "rate":
        detail_action = getattr(RateLimitAction, "LISTING_DETAIL", None)
        assert isinstance(detail_action, RateLimitAction)
        for _ in range(30):
            await perms.limits.enforce(actor=ACTOR, action=detail_action)
        return RateLimitExceededError, claim
    if reason == "rate_outage":
        perms.store.unavailable = True
        return RateLimiterUnavailableError, claim
    if reason == "unregistered":
        perms.user = None
        return UnregisteredUserError, claim
    if reason == "terms":
        perms.user = replace(_access["USER"], terms_acceptance=None)
        return legal_err, claim
    if reason == "access":
        perms.allowed = False
        return AuthorizationDeniedError, claim
    assert reason == "actor"
    return ActorMismatchError, claim + 1


@pytest.mark.parametrize(
    "reason", ["rate", "rate_outage", "unregistered", "terms", "access", "actor"]
)
def test_authorization_stops_before_query(
    migrator: sa.Engine,
    database_settings: DatabaseSettings,
    reason: str,
) -> None:
    with migrator.begin() as writer:
        _seed(writer)

    async def verify() -> None:
        async with _reader(database_settings) as session:
            reads: list[str] = []

            def capture(
                conn: object,
                cursor: object,
                sql: str,
                params: object,
                ctx: object,
                many: bool,
            ) -> None:
                reads.append(sql)

            conn = await session.connection()
            event.listen(conn.sync_connection, "before_cursor_execute", capture)
            perms = _access["Reads"]()
            error, claim = await _configure_denial(reason, perms)
            with pytest.raises(error) as caught:
                await _service(session, perms).execute(
                    actor=ACTOR, listing_id=TARGET, claimed_telegram_user_id=claim
                )
            assert type(caught.value) is error
            if reason == "actor":
                assert not perms.store.calls
            assert not reads
            event.remove(conn.sync_connection, "before_cursor_execute", capture)

    asyncio.run(verify())


def test_aborted_transaction_is_sanitized_and_rolled_back_by_caller(
    migrator: sa.Engine,
    database_settings: DatabaseSettings,
) -> None:
    with migrator.begin() as writer:
        _seed(writer)

    async def verify() -> None:
        async with _reader(database_settings) as session:
            with pytest.raises(DBAPIError):
                await session.execute(sa.text("SELECT 1 / 0"))
            with pytest.raises(DetailUnavailableError) as err:
                await PostgresListingDetailQuery(session).fetch(TARGET)
            assert err.value.__context__ is err.value.__cause__ is None
            assert str(err.value) == "Listing detail unavailable"
            assert session.in_transaction()
            await session.rollback()
        async with _reader(database_settings) as session:
            assert await _open(session) is not None

    asyncio.run(verify())


def test_cancel_waiting_detail_read_then_open_in_new_transaction(
    migrator: sa.Engine,
    database_settings: DatabaseSettings,
) -> None:
    with migrator.begin() as writer:
        _seed(writer)

    async def verify() -> None:
        async with _reader(database_settings) as session, asyncio.timeout(10):
            reader_pid = await session.scalar(sa.text("select pg_backend_pid()"))
            with migrator.connect() as blocker, blocker.begin():
                blocker_pid = blocker.scalar(sa.text("select pg_backend_pid()"))
                blocker.execute(
                    sa.text("LOCK TABLE marketplace.listings IN ACCESS EXCLUSIVE MODE")
                )
                reading = asyncio.create_task(_open(session))
                try:
                    while not blocker.scalar(
                        sa.text("select :writer = ANY(pg_blocking_pids(:reader))"),
                        {"writer": blocker_pid, "reader": reader_pid},
                    ):
                        await asyncio.sleep(0.01)
                    reading.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await reading
                finally:
                    if not reading.done():
                        reading.cancel()
                        await asyncio.gather(reading, return_exceptions=True)
            await session.rollback()
        async with _reader(database_settings) as session:
            assert _assert_current(await _open(session)).title == "Camera Lens"

    asyncio.run(verify())
