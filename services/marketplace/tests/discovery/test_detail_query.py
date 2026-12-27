"""Public detail persistence contract, including malformed result sets."""

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from marketplace.discovery.application.detail import (
    DetailUnavailableError,
    ListingDetailQuery,
)
from marketplace.listings.domain.values import ListingId, ListingValidationError

ID = ListingId(UUID(int=100))
CITY = UUID(int=9)
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def row(**overrides: object) -> dict[str, Any]:
    values = dict(
        listing_id=ID.value,
        owner_user_id=UUID(int=7),
        status="APPROVED",
        title="Camera",
        description="Blue camera lens",
        rental_terms="Handle carefully",
        category="PHOTO_VIDEO",
        price_amount=Decimal("3.29"),
        price_currency="EUR",
        price_period_unit="DAY",
        city_id=CITY,
        catalog_id=CITY,
        country_code="RO",
        name_ru="Киров",
        region_name="Область",
        city_status="ACTIVE",
        merged_into_city_id=None,
        duplicate_city_name=False,
        contact_mode="IN_BOT_ONLY",
        share_telegram_username=False,
        share_email=False,
        share_phone=False,
        content_version=1,
        approved_content_version=1,
        is_active=True,
        is_restricted=False,
        active_submission_id=None,
        created_at=NOW,
        updated_at=NOW,
        photo_listing_id=None,
        position=None,
        file_id=None,
    )
    return values | overrides


def query(
    rows: list[dict[str, Any]], *, in_transaction: bool = True
) -> tuple[ListingDetailQuery, AsyncMock]:
    from marketplace.discovery.infrastructure.detail_query import (
        PostgresListingDetailQuery,
    )

    execute = AsyncMock(
        return_value=SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: rows))
    )
    return PostgresListingDetailQuery(
        cast(
            AsyncSession,
            SimpleNamespace(execute=execute, in_transaction=lambda: in_transaction),
        )
    ), execute


def test_single_bound_read_and_current_projection() -> None:
    local = NOW.astimezone(timezone(timedelta(hours=2)))
    adapter, execute = query([row(created_at=local)])
    snap = asyncio.run(adapter.fetch(ID))
    assert snap is not None
    detail = snap.public_detail(ID)
    assert detail is not None and detail.price.amount == Decimal("3.29")
    assert detail.city_label == "Киров" and detail.photo_positions == ()
    assert detail.created_at == NOW and detail.created_at.tzinfo is UTC
    execute.assert_awaited_once()
    assert execute.await_args is not None
    stmt = execute.await_args.args[0]
    compiled = stmt.compile(dialect=postgresql.dialect())
    assert ID.value in compiled.params.values()
    sql = str(compiled).lower()
    assert "outer join" in sql and "order by" in sql and "limit" in sql
    assert "private_latitude" not in sql and "center_longitude" not in sql
    assert "normalized_" not in sql and "location_geog" not in sql


def test_no_rows_and_invalid_request() -> None:
    adapter, execute = query([])
    with pytest.raises(ListingValidationError):
        asyncio.run(adapter.fetch(cast(ListingId, ID.value)))
    execute.assert_not_awaited()
    assert asyncio.run(adapter.fetch(ID)) is None


def test_db_failure_is_sanitized_and_cancellation_propagates() -> None:
    adapter, execute = query([])
    execute.side_effect = RuntimeError("private storage details")
    with pytest.raises(DetailUnavailableError) as caught:
        asyncio.run(adapter.fetch(ID))
    assert str(caught.value) == "Listing detail unavailable"
    assert caught.value.__cause__ is caught.value.__context__ is None
    execute.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(adapter.fetch(ID))


@pytest.mark.parametrize(
    "bad",
    [
        {"listing_id": UUID(int=101)},
        {"catalog_id": UUID(int=111)},
        {"created_at": NOW.replace(tzinfo=None)},
        {"updated_at": NOW.replace(tzinfo=None)},
        {"country_code": None},
        {"city_id": None},
        {"catalog_id": None},
        {"city_status": "MERGED", "merged_into_city_id": CITY},
        {"duplicate_city_name": 1},
        {"price_amount": None},
        {"description": None},
        {"price_period_unit": None},
        {"position": False},
        {"file_id": "unexpected"},
        {"photo_listing_id": ID.value},
        {"photo_listing_id": UUID(int=8), "position": 0, "file_id": "a"},
        {"photo_listing_id": ID.value, "position": 2, "file_id": "a"},
    ],
)
def test_malformed_snapshot_fails_closed(bad: dict[str, Any]) -> None:
    adapter, _ = query([row(**bad)])
    with pytest.raises(DetailUnavailableError) as err:
        asyncio.run(adapter.fetch(ID))
    assert err.value.__context__ is None


@pytest.mark.parametrize(
    "change",
    [
        {"title": "different"},
        {"is_active": 1},
        {"catalog_id": UUID(int=5)},
        {"position": 0},
        {"position": None, "file_id": None, "photo_listing_id": None},
    ],
)
def test_joined_rows_must_belong_to_same_snapshot(change: dict[str, Any]) -> None:
    a = row(photo_listing_id=ID.value, position=0, file_id="a")
    b = row(photo_listing_id=ID.value, position=1, file_id="b") | change
    with pytest.raises(DetailUnavailableError):
        asyncio.run(query([a, b])[0].fetch(ID))


def test_too_many_rows_rejected_not_truncated() -> None:
    rows = [
        row(photo_listing_id=ID.value, position=i, file_id=f"file-{i}")
        for i in range(11)
    ]
    with pytest.raises(DetailUnavailableError):
        asyncio.run(query(rows)[0].fetch(ID))


@pytest.mark.parametrize(
    "state",
    [
        {"status": "DRAFT", "approved_content_version": None, "is_active": False},
        {
            "status": "PENDING_MODERATION",
            "active_submission_id": UUID(int=8),
            "is_active": False,
            "approved_content_version": None,
        },
        {"status": "REJECTED", "approved_content_version": None, "is_active": False},
        {"is_restricted": True},
        {"is_active": False},
        {"content_version": 2},
    ],
)
def test_noneligible_states_have_uniform_public_absence(state: dict[str, Any]) -> None:
    snapshot = asyncio.run(query([row(**state)])[0].fetch(ID))
    assert snapshot is not None and snapshot.public_detail(ID) is None


def test_adapter_does_not_autobegin_outside_caller_transaction() -> None:
    adapter, execute = query([], in_transaction=False)
    with pytest.raises(DetailUnavailableError):
        asyncio.run(adapter.fetch(ID))
    execute.assert_not_awaited()
