"""LST-18b production listing reads against disposable PostgreSQL."""

from collections.abc import Awaitable, Iterator
from pathlib import Path
from runpy import run_path
from typing import Any, Protocol
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from psycopg.errors import ReadOnlySqlTransaction
from sqlalchemy import Connection, RowMapping, event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from marketplace.db.settings import DatabaseSettings
from marketplace.http import app
from marketplace.identity.domain.permissions import AdminPermission
from marketplace.identity.domain.values import UserId
from marketplace.listings.application.moderation import ListingModerationService
from marketplace.listings.domain.submission import ListingSubmission
from marketplace.listings.domain.values import ListingId, ListingRejectionReasonCode
from marketplace.listings.infrastructure.read_repository import (
    PostgresListingReadUnitOfWork,
    build_owner_listings_statement,
)

FIXTURES = run_path(str(Path(__file__).with_name("test_postgres_lifecycle.py")))
db = FIXTURES["db"]
OWNER, MODERATOR, SAFETY, OTHER, SUPER = (
    FIXTURES[name]
    for name in ("OWNER", "MODERATOR", "SAFETY_MOD", "OTHER", "SUPER_MODERATOR")
)
VERSIONS = FIXTURES["VERSIONS"]
BASE, ADMIN = "/api/v1/listings", "/api/v1/moderation/listings"
TRACE = "X-Correlation-Id"
TOKEN = "fixture-lst18b-postgres-token"
ADMIN_KEYS = {
    "listing_id",
    "owner_user_id",
    "status",
    "content_version",
    "approved_content_version",
    "is_active",
    "is_restricted",
    "is_public_eligible",
    "active_submission_id",
    "updated_at",
}

pytestmark = pytest.mark.postgres


class Database(Protocol):
    engine: AsyncEngine
    sessions: async_sessionmaker[AsyncSession]
    moderation: ListingModerationService

    def run[T](self, work: Awaitable[T]) -> T: ...
    async def sql(self, sql: str, **parameters: object) -> list[RowMapping]: ...
    async def create_draft(
        self, listing_id: ListingId, *, owner: UserId = ...
    ) -> None: ...
    async def submit(self, listing_id: ListingId) -> ListingSubmission: ...
    async def approved(self, number: int = ..., *, active: bool = ...) -> ListingId: ...
    async def change_permission(
        self, target: UserId, permission: AdminPermission, *, revoke: bool = False
    ) -> None: ...


@pytest.fixture
def runtime(
    db: Database, database_settings: DatabaseSettings, monkeypatch: pytest.MonkeyPatch
) -> FastAPI:
    monkeypatch.setattr(app, "create_database_engine", lambda _settings: db.engine)
    monkeypatch.setattr(app, "create_redis_client", lambda _settings: AsyncMock())
    return app.create_runtime_app(
        {
            "MARKETPLACE_GATEWAY_SERVICE_TOKEN": TOKEN,
            "MARKETPLACE_NOTIFICATION_SERVICE_TOKEN": f"{TOKEN}-ntf",
            "MARKETPLACE_REQUIRED_TERMS_VERSION": VERSIONS.terms_version,
            "MARKETPLACE_REQUIRED_PRIVACY_NOTICE_VERSION": VERSIONS.privacy_notice_version,
            "MARKETPLACE_DATABASE_URL": database_settings.database_url,
            "MARKETPLACE_REDIS_URL": "redis://marketplace_rl:dummy@localhost/0",
        }
    )


def headers(actor: UserId = OWNER) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {TOKEN}",
        "X-Actor-Telegram-User-Id": str(actor.value.int),
        TRACE: "read-test",
    }


async def seed(db: Database) -> dict[str, ListingId]:
    rows = {
        name: ListingId(UUID(int=value))
        for value, name in enumerate(
            (
                "draft",
                "pending",
                "active",
                "inactive",
                "restricted",
                "rejected",
                "other",
            ),
            101,
        )
    }
    for name in ("draft", "pending", "rejected"):
        await db.create_draft(rows[name])
    await db.create_draft(rows["other"], owner=OTHER)
    await db.submit(rows["pending"])
    rejected = await db.submit(rows["rejected"])
    await db.moderation.reject_submission(
        actor=FIXTURES["actor"](MODERATOR),
        submission_id=rejected.submission_id,
        required_versions=VERSIONS,
        reason_code=ListingRejectionReasonCode.OTHER,
        reason_text="Fixture rejection",
    )
    for name in ("active", "inactive", "restricted"):
        await db.approved(rows[name].value.int, active=name != "inactive")
    await db.sql(
        "UPDATE marketplace.listings SET is_restricted = true WHERE listing_id = :id",
        id=rows["restricted"].value,
    )
    await db.sql(
        "UPDATE marketplace.listings SET description = NULL, "
        "normalized_description = NULL, "
        "created_at = created_at + interval '1 second', "
        "updated_at = updated_at + interval '1 second' WHERE listing_id = :id",
        id=rows["draft"].value,
    )
    return rows


def test_database_enforces_read_only(db: Database) -> None:
    async def exercise() -> None:
        class InspectedReadUnitOfWork(PostgresListingReadUnitOfWork):
            @property
            def session(self) -> AsyncSession:
                return self._session

        async with InspectedReadUnitOfWork(db.sessions) as unit:
            assert not hasattr(unit, "commit")
            assert not hasattr(unit.identities, "save")
            assert not hasattr(unit.administrative_access, "save")
            assert await unit.session.scalar(text("SHOW transaction_read_only")) == "on"
            assert (
                await unit.session.scalar(text("SHOW transaction_isolation"))
                == "read committed"
            )
            with pytest.raises(DBAPIError) as raised:
                await unit.session.execute(
                    text("UPDATE marketplace.listings SET is_active = false")
                )
            assert isinstance(raised.value.orig, ReadOnlySqlTransaction)
        assert not unit.session.in_transaction()

    db.run(exercise())


def test_owner_collection_paginates_parent_rows(db: Database, runtime: FastAPI) -> None:
    async def exercise() -> None:
        rows = await seed(db)
        expected = ["draft", "rejected", "restricted", "inactive", "active", "pending"]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=runtime),
            base_url="http://test",
            headers=headers(),
        ) as client:
            for offset in (0, 2, 4, 6, 2**63 - 1):
                response = await client.get(BASE, params={"limit": 2, "offset": offset})
                assert response.status_code == 200, response.text
                page = response.json()
                subset = expected[offset : offset + 2]
                assert page["limit"] == 2 and page["offset"] == offset
                assert page["has_more"] is (offset + 2 < len(expected))
                for listing, name in zip(page["listings"], subset, strict=True):
                    assert listing["listing_id"] == str(rows[name].value)
                    assert listing["is_public_eligible"] is (name == "active")
                    assert listing["is_ready_for_submission"] is (name != "draft")
                    assert listing["created_at"].endswith("Z") and listing[
                        "updated_at"
                    ].endswith("Z")
                    assert listing.keys().isdisjoint(
                        {"category", "price", "city_id", "photos", "location"}
                    )
            for status, names in [
                ("DRAFT", ["draft"]),
                ("PENDING_MODERATION", ["pending"]),
                ("APPROVED", ["restricted", "inactive", "active"]),
                ("REJECTED", ["rejected"]),
            ]:
                response = await client.get(BASE, params={"status": status})
                assert response.status_code == 200
                assert [item["listing_id"] for item in response.json()["listings"]] == [
                    str(rows[name].value) for name in names
                ]

    db.run(exercise())


def test_owner_and_admin_details_on_real_rows(db: Database, runtime: FastAPI) -> None:
    async def exercise() -> None:
        rows = await seed(db)
        missing = UUID(int=999)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=runtime),
            base_url="http://test",
            headers=headers(),
        ) as client:
            for name in (
                "draft",
                "pending",
                "active",
                "inactive",
                "restricted",
                "rejected",
            ):
                listing_id = rows[name].value
                detail = await client.get(f"{BASE}/{listing_id}")
                assert detail.status_code == 200
                editable = detail.json()
                assert editable["location"] == {
                    "city_id": str(FIXTURES["CITY"].value),
                    "has_coordinates": True,
                }
                assert editable["photos"] == ["second", "first"]
                for actor_id in (MODERATOR, SAFETY, SUPER):
                    state = await client.get(
                        f"{ADMIN}/{listing_id}", headers=headers(actor_id)
                    )
                    assert (
                        state.status_code == 200 and state.json().keys() == ADMIN_KEYS
                    )
                    assert state.json() == {key: editable[key] for key in ADMIN_KEYS}
                    assert state.json()["is_public_eligible"] is (name == "active")
            first = await client.get(f"{BASE}/{missing}")
            second = await client.get(f"{BASE}/{rows['other'].value}")
            assert (
                first.status_code == second.status_code == 404
                and first.content == second.content
            )
            await db.change_permission(
                MODERATOR, AdminPermission.MODERATE_LISTINGS, revoke=True
            )
            existing = await client.get(
                f"{ADMIN}/{rows['active'].value}", headers=headers(MODERATOR)
            )
            absent = await client.get(f"{ADMIN}/{missing}", headers=headers(MODERATOR))
            assert existing.status_code == absent.status_code == 403
            assert existing.content == absent.content

    db.run(exercise())


def test_owner_detail_matches_patch_projection(db: Database, runtime: FastAPI) -> None:
    async def exercise() -> None:
        listing = await db.approved()
        await db.sql(
            "UPDATE marketplace.listings SET created_at = now() - interval '2 days', "
            "updated_at = now() - interval '1 day' WHERE listing_id = :id",
            id=listing.value,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=runtime),
            base_url="http://test",
            headers=headers(),
        ) as client:
            path = f"{BASE}/{listing.value}"
            patched = await client.patch(path, json={"title": "Camera kit"})
            detail = await client.get(path)
        assert detail.status_code == patched.status_code == 200
        assert detail.json() == patched.json()["listing"]

    db.run(exercise())


def test_production_reads_never_commit_or_query_denied_targets(
    db: Database, runtime: FastAPI
) -> None:
    async def exercise() -> None:
        listing = await db.approved()
        missing = UUID(int=999)
        outcomes = []
        sql = []

        def commit(_connection: Connection) -> None:
            outcomes.append("commit")

        def rollback(_connection: Connection) -> None:
            outcomes.append("rollback")

        def observe(
            _conn: Connection,
            _cursor: object,
            statement: str,
            _params: object,
            _context: object,
            _executemany: bool,
        ) -> None:
            sql.append(statement)

        engine = db.engine.sync_engine
        listeners = [
            ("commit", commit),
            ("rollback", rollback),
            ("before_cursor_execute", observe),
        ]
        for name, listener in listeners:
            event.listen(engine, name, listener)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=runtime), base_url="http://test"
            ) as client:
                for path, actor_id, status in [
                    (BASE, OWNER, 200),
                    (f"{BASE}/{listing.value}", OWNER, 200),
                    (f"{BASE}/{listing.value}", OTHER, 404),
                    (f"{ADMIN}/{listing.value}", MODERATOR, 200),
                    (f"{ADMIN}/{missing}", MODERATOR, 404),
                    (f"{ADMIN}/{listing.value}", OTHER, 403),
                    (f"{ADMIN}/{missing}", OTHER, 403),
                ]:
                    outcomes.clear()
                    sql.clear()
                    response = await client.get(path, headers=headers(actor_id))
                    assert response.status_code == status, response.text
                    assert "rollback" in outcomes and "commit" not in outcomes
                    assert all(
                        stmt.startswith(("SELECT", "SET TRANSACTION READ ONLY"))
                        for stmt in sql
                    )
                    listing_queries = [
                        stmt for stmt in sql if "marketplace.listings" in stmt
                    ]
                    assert len(listing_queries) == (0 if status == 403 else 1)
                    if path == BASE or (path.startswith(ADMIN) and status != 403):
                        assert "listing_photos" not in listing_queries[0]
        finally:
            for name, listener in listeners:
                event.remove(engine, name, listener)

    db.run(exercise())


def plan_nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield plan
    for child in plan.get("Plans", []):
        yield from plan_nodes(child)


def test_collection_statement_uses_backward_owner_index(db: Database) -> None:
    async def exercise() -> None:
        await seed(db)
        statement = build_owner_listings_statement(
            OWNER, status=None, limit=20, offset=0
        )
        async with db.engine.connect() as connection:
            await connection.execute(text("SET LOCAL enable_seqscan = off"))
            query = statement.compile(
                dialect=db.engine.dialect, compile_kwargs={"literal_binds": True}
            )
            (plan,) = (
                await connection.exec_driver_sql(f"EXPLAIN (FORMAT JSON) {query}")
            ).scalar_one()
            nodes = tuple(plan_nodes(plan["Plan"]))
            assert any(
                node["Node Type"] == "Index Scan"
                and node["Scan Direction"] == "Backward"
                and node["Index Name"] == "ix_listings_owner_created"
                for node in nodes
            ), nodes
            assert all(node.get("Relation Name") != "listing_photos" for node in nodes)
            await connection.rollback()

    db.run(exercise())
