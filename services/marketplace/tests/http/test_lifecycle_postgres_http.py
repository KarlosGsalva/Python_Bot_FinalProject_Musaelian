"""Lifecycle HTTP commands through the production app and PostgreSQL."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable
from contextlib import asynccontextmanager
from datetime import UTC
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from typing import Protocol
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from sqlalchemy import RowMapping

from marketplace.db.settings import DatabaseSettings
from marketplace.http import app
from marketplace.listings.application.lifecycle import ListingLifecycleService
from marketplace.listings.application.moderation import ListingModerationService
from marketplace.listings.domain.submission import ListingSubmission
from marketplace.listings.domain.values import ListingId, ListingRejectionReasonCode

pytestmark = pytest.mark.postgres
FIXTURES = run_path(
    str(Path(__file__).parents[1] / "listings/test_postgres_lifecycle.py")
)
db = FIXTURES["db"]
OWNER = FIXTURES["OWNER"]
MODERATOR = FIXTURES["MODERATOR"]
VERSIONS = FIXTURES["VERSIONS"]
ACTOR = "X-Actor-Telegram-User-Id"
TRACE = "X-Correlation-Id"
TOKEN = "fixture-lifecycle-postgres-token"
REASON = "Internal availability verification"
EVENT_TYPE = "listing.availability.changed.v1"
CONTACT = {"contact_preferences": {"mode": "IN_BOT_AND_DIRECT", "share_email": True}}
NOOP = {"title": "  Camera kit  "}


class Database(Protocol):
    lifecycle: ListingLifecycleService
    moderation: ListingModerationService

    def run[T](self, work: Awaitable[T]) -> T: ...
    async def approved(
        self, number: int = 101, *, active: bool = True
    ) -> ListingId: ...
    async def create_draft(self, listing_id: ListingId) -> None: ...
    async def submit(self, listing_id: ListingId) -> ListingSubmission: ...
    async def sql(self, sql: str, **parameters: object) -> list[RowMapping]: ...


@pytest.fixture
def runtime_env(
    database_settings: DatabaseSettings, monkeypatch: pytest.MonkeyPatch
) -> dict[str, str]:
    redis = AsyncMock()
    monkeypatch.setattr(app, "create_redis_client", lambda _settings: redis)
    return {
        "MARKETPLACE_GATEWAY_SERVICE_TOKEN": TOKEN,
        "MARKETPLACE_NOTIFICATION_SERVICE_TOKEN": f"{TOKEN}-ntf",
        "MARKETPLACE_REQUIRED_TERMS_VERSION": VERSIONS.terms_version,
        "MARKETPLACE_REQUIRED_PRIVACY_NOTICE_VERSION": VERSIONS.privacy_notice_version,
        "MARKETPLACE_DATABASE_URL": database_settings.database_url,
        "MARKETPLACE_REDIS_URL": "redis://marketplace_rl:dummy@localhost/0",
    }


@asynccontextmanager
async def production_client(
    runtime_env: dict[str, str],
) -> AsyncGenerator[httpx.AsyncClient]:
    runtime = app.create_runtime_app(runtime_env)
    async with (
        runtime.router.lifespan_context(runtime),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=runtime),
            base_url="http://test",
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        yield client


async def edit(
    client: httpx.AsyncClient,
    listing_id: ListingId,
    patch: dict[str, object],
    trace: str = "-",
) -> httpx.Response:
    return await client.patch(
        f"/api/v1/listings/{listing_id.value}",
        headers={ACTOR: str(OWNER.value.int), TRACE: trace},
        json=patch,
    )


async def query_listing(db: Database, listing_id: ListingId) -> RowMapping:
    (row,) = await db.sql(
        "SELECT *, status = 'APPROVED' AND is_active AND NOT is_restricted "
        "AND approved_content_version = content_version AS is_public_eligible "
        "FROM marketplace.listings WHERE listing_id = :listing_id",
        listing_id=listing_id.value,
    )
    return row


async def query_events(db: Database, listing_id: ListingId) -> list[RowMapping]:
    return await db.sql(
        "SELECT * FROM marketplace.outbox_events WHERE aggregate_id = :listing_id "
        "ORDER BY event_id",
        listing_id=listing_id.value,
    )


async def age_listing(db: Database, listing_id: ListingId) -> None:
    # The shared fixtures use fixed times. The runtime clock uses wall time.
    await db.sql(
        "UPDATE marketplace.listings SET created_at = now() - interval '2 days', "
        "updated_at = now() - interval '1 day' WHERE listing_id = :listing_id",
        listing_id=listing_id.value,
    )


def assert_event(row: RowMapping, response: httpx.Response, kind: str) -> None:
    result = response.json()
    listing = result["listing"]
    assert row["event_type"] == row["routing_key"] == EVENT_TYPE
    assert row["aggregate_id"] == UUID(listing["listing_id"])
    assert row["correlation_id"] == response.headers[TRACE]
    assert row["payload"] == {
        "event_id": str(row["event_id"]),
        "event_type": EVENT_TYPE,
        "occurred_at": row["occurred_at"]
        .astimezone(UTC)
        .isoformat()
        .replace("+00:00", "Z"),
        "correlation_id": response.headers[TRACE],
        "listing_id": listing["listing_id"],
        "owner_user_id": listing["owner_user_id"],
        "content_version": listing["content_version"],
        "change_kind": kind,
        "is_public_eligible": listing["is_public_eligible"],
        "audit_id": result.get("audit_id"),
    }


def test_material_edit_persists_approval_invalidation_with_dash_correlation(
    db: Database, runtime_env: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    async def exercise() -> None:
        listing_id = await db.approved()
        await age_listing(db, listing_id)
        before = await query_listing(db, listing_id)
        latitude, longitude = "54.123456", "36.654321"
        async with production_client(runtime_env) as client:
            response = await edit(
                client,
                listing_id,
                {
                    "location": {
                        "city_id": str(FIXTURES["CITY"].value),
                        "coordinates": {
                            "latitude": latitude,
                            "longitude": longitude,
                        },
                    },
                },
            )
        assert response.status_code == 200 and response.headers[TRACE] == "-"
        result = response.json()
        assert result["approval_invalidated"] is result["is_material_change"] is True
        assert result["listing"]["location"] == {
            "city_id": str(FIXTURES["CITY"].value),
            "has_coordinates": True,
        }
        row = await query_listing(db, listing_id)
        assert row["status"] == "DRAFT" and row["approved_content_version"] is None
        assert row["is_active"] is row["is_public_eligible"] is False
        assert row["row_version"] == before["row_version"] + 1
        assert row["content_version"] == before["content_version"] + 1
        assert (row["private_latitude"], row["private_longitude"]) == (
            Decimal(latitude),
            Decimal(longitude),
        )
        (event,) = [
            row
            for row in await query_events(db, listing_id)
            if row["event_type"] == EVENT_TYPE
        ]
        assert_event(event, response, "APPROVAL_INVALIDATED")
        assert any(
            record.name == "marketplace.http.access" for record in caplog.records
        )
        for marker in ("latitude", "longitude", latitude, longitude):
            assert marker not in response.text + caplog.text + str(event["payload"])

    db.run(exercise())


@pytest.mark.parametrize("eligible", (True, False))
@pytest.mark.parametrize("patch", (CONTACT, NOOP), ids=("contact", "normalized-no-op"))
def test_nonmaterial_edit_preserves_eligibility_and_advances_row_version(
    db: Database, runtime_env: dict[str, str], eligible: bool, patch: dict[str, object]
) -> None:
    async def exercise() -> None:
        listing_id = await db.approved(active=eligible)
        if not eligible:
            await db.lifecycle.apply_restriction(
                actor=FIXTURES["actor"](MODERATOR),
                listing_id=listing_id,
                required_versions=VERSIONS,
                reason="Set up restricted inactive listing",
            )
        await age_listing(db, listing_id)
        before = await query_listing(db, listing_id)
        events = await query_events(db, listing_id)
        async with production_client(runtime_env) as client:
            response = await edit(client, listing_id, patch)
        assert response.status_code == 200
        result = response.json()
        assert result["is_material_change"] is result["approval_invalidated"] is False
        assert result["listing"]["is_public_eligible"] is eligible
        after = await query_listing(db, listing_id)
        assert after["updated_at"] > before["updated_at"]
        assert after["row_version"] == before["row_version"] + 1
        for field in (
            "status",
            "content_version",
            "approved_content_version",
            "is_active",
            "is_restricted",
            "is_public_eligible",
        ):
            assert after[field] == before[field]
        assert after["share_email"] is (patch == CONTACT)
        assert {event["event_id"] for event in await query_events(db, listing_id)} == {
            event["event_id"] for event in events
        }

    db.run(exercise())


@pytest.mark.parametrize("rejected", (False, True), ids=("draft", "rejected"))
def test_material_edit_of_unapproved_content_produces_no_availability_event(
    db: Database, runtime_env: dict[str, str], rejected: bool
) -> None:
    async def exercise() -> None:
        listing_id = ListingId(UUID(int=101))
        await db.create_draft(listing_id)
        if rejected:
            submission = await db.submit(listing_id)
            await db.moderation.reject_submission(
                actor=FIXTURES["actor"](MODERATOR),
                submission_id=submission.submission_id,
                required_versions=VERSIONS,
                reason_code=ListingRejectionReasonCode.OTHER,
                reason_text="Clarify pickup conditions",
            )
        await age_listing(db, listing_id)
        before = await query_listing(db, listing_id)
        async with production_client(runtime_env) as client:
            response = await edit(client, listing_id, {"title": "Updated camera kit"})
        assert response.status_code == 200
        result = response.json()
        assert (
            result["is_material_change"] is True
            and result["approval_invalidated"] is False
        )
        row = await query_listing(db, listing_id)
        assert row["title"] == "Updated camera kit" and row["status"] == "DRAFT"
        assert row["content_version"] == before["content_version"] + 1
        assert all(
            event["event_type"] != EVENT_TYPE
            for event in await query_events(db, listing_id)
        )

    db.run(exercise())


@pytest.mark.parametrize(
    "incoming_trace", (None, "invalid trace"), ids=("missing", "invalid")
)
def test_availability_commands_persist_correlation_and_audit_and_replay_without_writes(
    db: Database,
    runtime_env: dict[str, str],
    caplog: pytest.LogCaptureFixture,
    incoming_trace: str | None,
) -> None:
    async def exercise() -> None:
        listing_id = await db.approved()
        await age_listing(db, listing_id)
        traces = set()
        commands = (
            ("unpublish", "LISTING_UNPUBLISHED", (False, False, False)),
            ("republish", "LISTING_REPUBLISHED", (True, False, True)),
            ("restrict", "RESTRICTION_APPLIED", (True, True, False)),
            ("unrestrict", "RESTRICTION_LIFTED", (True, False, True)),
        )
        async with production_client(runtime_env) as client:
            for index, (command, kind, expected) in enumerate(commands):
                is_admin = command != "republish"
                actor = MODERATOR if is_admin else OWNER
                scope = "moderation/" if command in ("restrict", "unrestrict") else ""
                url = f"/api/v1/{scope}listings/{listing_id.value}/{command}"
                headers = {ACTOR: str(actor.value.int)}
                if incoming_trace is not None:
                    headers[TRACE] = incoming_trace
                body = {"reason": REASON} if is_admin else {}
                before = await query_listing(db, listing_id)
                response = await client.post(url, headers=headers, json=body)
                assert response.status_code == 200, response.text
                trace = response.headers[TRACE]
                assert UUID(trace).version == 4 and trace not in traces
                traces.add(trace)
                listing, audits, events = await assert_command_persisted(
                    db,
                    listing_id,
                    response,
                    kind,
                    expected,
                    is_admin=is_admin,
                )
                assert listing["row_version"] == before["row_version"] + 1
                assert len(events) == index + 2
                assert len(audits) == (1, 1, 2, 3)[index]
                repeated = await client.post(url, headers=headers, json=body)
                assert repeated.status_code == 200
                assert repeated.json() == {
                    **response.json(),
                    "changed": False,
                    "audit_id": None,
                }
                assert await query_listing(db, listing_id) == listing
                assert await query_audits(db, listing_id) == audits
                assert await query_events(db, listing_id) == events
        assert any(
            record.name == "marketplace.http.access" for record in caplog.records
        )
        assert REASON not in caplog.text

    db.run(exercise())


async def query_audits(db: Database, listing_id: ListingId) -> list[RowMapping]:
    return await db.sql(
        "SELECT * FROM marketplace.listing_admin_audit_records "
        "WHERE listing_id = :listing_id ORDER BY audit_id",
        listing_id=listing_id.value,
    )


async def assert_command_persisted(
    db: Database,
    listing_id: ListingId,
    response: httpx.Response,
    kind: str,
    expected: tuple[bool, bool, bool],
    *,
    is_admin: bool,
) -> tuple[RowMapping, list[RowMapping], list[RowMapping]]:
    fields = ("is_active", "is_restricted", "is_public_eligible")
    result = response.json()
    row = await query_listing(db, listing_id)
    assert tuple(row[field] for field in fields) == expected
    assert tuple(result["listing"][field] for field in fields) == expected
    assert result["changed"] is True
    assert REASON not in response.text
    audits = await query_audits(db, listing_id)
    audit_id = result["audit_id"]
    events = await query_events(db, listing_id)
    (event,) = [
        record
        for record in events
        if record["correlation_id"] == response.headers[TRACE]
    ]
    assert_event(event, response, kind)
    if is_admin:
        (audit,) = [record for record in audits if str(record["audit_id"]) == audit_id]
        assert audit["reason"] == REASON and audit["actor_user_id"] == MODERATOR.value
        assert audit["action"] == (
            "ADMIN_UNPUBLISHED" if kind == "LISTING_UNPUBLISHED" else kind
        )
        assert event["occurred_at"] == audit["recorded_at"]
    else:
        assert audit_id is None and len(audits) == 1
    return row, audits, events


def test_concurrent_lifecycle_requests_keep_distinct_correlation_ids(
    db: Database, runtime_env: dict[str, str]
) -> None:
    async def exercise() -> None:
        first_id = await db.approved(101)
        second_id = await db.approved(102)
        await age_listing(db, first_id)
        await age_listing(db, second_id)
        async with production_client(runtime_env) as client:
            responses = await asyncio.gather(
                edit(client, first_id, {"title": "First concurrent edit"}, "-"),
                edit(
                    client,
                    second_id,
                    {"title": "Second concurrent edit"},
                    "req.lifecycle-2",
                ),
            )
        for listing_id, response, trace in zip(
            (first_id, second_id),
            responses,
            ("-", "req.lifecycle-2"),
            strict=True,
        ):
            assert response.status_code == 200
            assert response.headers[TRACE] == trace
            (event,) = [
                row
                for row in await query_events(db, listing_id)
                if row["event_type"] == EVENT_TYPE
            ]
            assert_event(event, response, "APPROVAL_INVALIDATED")

    db.run(exercise())
