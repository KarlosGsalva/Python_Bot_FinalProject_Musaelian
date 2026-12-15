"""LST-18b Gateway projections and page consistency."""

import inspect
import subprocess
import sys
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

import pytest

from telegram_gateway.listings import read_contract as read
from telegram_gateway.listings.moderation_responses import (
    GatewayListingStatus as Status,
)

NOW = datetime(2026, 12, 15, tzinfo=UTC)
LATER = NOW + timedelta(seconds=1)
LISTING, OWNER, SUBMISSION = (UUID(int=n) for n in range(1, 4))
SUMMARY = read.GatewayOwnerListingSummary(
    LISTING,
    OWNER,
    Status.DRAFT,
    2,
    None,
    False,
    False,
    False,
    None,
    LATER,
    "Drill",
    False,
    NOW,
)
PAGE = read.GatewayOwnerListingPage((SUMMARY,), False, 20, 0)


def test_stdlib_import_and_read_port() -> None:
    script = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "import telegram_gateway.listings.read_contract; "
        "assert not {'httpx','aiogram','redis','marketplace'}.intersection(sys.modules)"
    )
    subprocess.run(
        [
            sys.executable,
            "-E",
            "-B",
            "-S",
            "-c",
            script,
            str(Path(read.__file__).resolve().parents[2]),
        ],
        check=True,
    )
    port = read.ListingReadGatewayPort
    assert {name for name in vars(port) if not name.startswith("_")} == {
        "list_own_listings",
        "get_own_listing",
        "get_admin_listing_state",
    }
    assert all(
        inspect.iscoroutinefunction(getattr(port, name))
        for name in ("list_own_listings", "get_own_listing", "get_admin_listing_state")
    )
    assert len(fields(SUMMARY)) == 13
    assert not hasattr(SUMMARY, "__dict__")
    assert not hasattr(PAGE, "__dict__")
    assert read.OWNER_LISTINGS_DEFAULT_LIMIT == 20
    assert read.OWNER_LISTINGS_MAX_LIMIT == 50
    assert read.OWNER_LISTINGS_MAX_OFFSET == 2**63 - 1


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {
            "status": Status.APPROVED,
            "approved_content_version": 2,
            "is_active": True,
            "is_public_eligible": True,
        },
        {
            "status": Status.APPROVED,
            "approved_content_version": 2,
            "is_active": True,
            "is_restricted": True,
        },
        {"status": Status.REJECTED, "is_ready_for_submission": True},
        {"status": Status.PENDING_MODERATION, "active_submission_id": SUBMISSION},
        {"created_at": LATER},
    ],
)
def test_valid_summary(changes: dict[str, object]) -> None:
    assert read.is_valid_owner_listing_summary(replace(SUMMARY, **changes))


@pytest.mark.parametrize(
    "changes",
    [
        {"status": Status.APPROVED, "approved_content_version": 1},
        {"status": Status.APPROVED},
        {"approved_content_version": 2},
        {"is_active": True, "is_public_eligible": True},
        {"is_public_eligible": 0},
        {"status": Status.PENDING_MODERATION},
        {"active_submission_id": SUBMISSION},
        {"listing_id": "invalid"},
        {"owner_user_id": "invalid"},
        {"content_version": True},
        {"status": object.__new__(Status)},
        {"created_at": LATER + timedelta(seconds=1)},
        {"created_at": NOW.replace(tzinfo=None)},
        {"created_at": NOW.astimezone(timezone(timedelta(hours=1)))},
        {"created_at": "2026-12-15T00:00:00Z"},
        {"title": " \t"},
        {"title": 42},
        {"is_ready_for_submission": 0},
    ],
)
def test_invalid_summary(changes: dict[str, object]) -> None:
    assert read.is_valid_owner_listing_summary(replace(SUMMARY, **changes)) is False


def test_wrong_or_uninitialized_models() -> None:
    assert read.is_valid_owner_listing_summary(None) is False
    assert read.is_valid_owner_listing_summary(object.__new__(type(SUMMARY))) is False
    assert read.is_valid_owner_listing_page(None) is False
    assert read.is_valid_owner_listing_page(object.__new__(type(PAGE))) is False


def test_valid_pages() -> None:
    second = replace(SUMMARY, listing_id=UUID(int=0))
    assert read.is_valid_owner_listing_page(
        replace(PAGE, listings=(SUMMARY, second), limit=2, has_more=True),
        expected_limit=2,
        expected_offset=0,
        expected_status=Status.DRAFT,
    )
    assert read.is_valid_owner_listing_page(
        replace(PAGE, listings=(), limit=50, offset=2**63 - 1),
        expected_status=Status.REJECTED,
    )
    assert read.is_valid_owner_listing_page(replace(PAGE, limit=1))


@pytest.mark.parametrize(
    "changes",
    [
        {"has_more": 0},
        {"has_more": True},
        {"limit": 0},
        {"limit": 51},
        {"limit": True},
        {"limit": "1"},
        {"offset": -1},
        {"offset": 2**63},
        {"offset": False},
        {"offset": "0"},
        {"listings": [SUMMARY]},
        {"listings": (SUMMARY, SUMMARY), "limit": 1},
        {"listings": (object.__new__(type(SUMMARY)),)},
    ],
)
def test_invalid_page(changes: dict[str, object]) -> None:
    assert read.is_valid_owner_listing_page(replace(PAGE, **changes)) is False


@pytest.mark.parametrize(
    ("limit", "offset", "status"),
    [
        (1, None, None),
        (None, 1, None),
        (None, None, Status.REJECTED),
        (None, None, object.__new__(Status)),
    ],
    ids=("limit", "offset", "status", "forged-status"),
)
def test_page_rejects_mismatched_expectations(
    limit: int | None,
    offset: int | None,
    status: Status | None,
) -> None:
    assert (
        read.is_valid_owner_listing_page(
            PAGE, expected_limit=limit, expected_offset=offset, expected_status=status
        )
        is False
    )


def test_empty_page_rejects_forged_status() -> None:
    assert (
        read.is_valid_owner_listing_page(
            replace(PAGE, listings=()), expected_status=object.__new__(Status)
        )
        is False
    )


@pytest.mark.parametrize(
    "listings",
    [
        (SUMMARY, replace(SUMMARY, created_at=NOW - timedelta(seconds=1))),
        (
            replace(SUMMARY, created_at=LATER),
            replace(SUMMARY, listing_id=UUID(int=2)),
            replace(SUMMARY, created_at=NOW - timedelta(seconds=1)),
        ),
        (SUMMARY, replace(SUMMARY, listing_id=UUID(int=0), owner_user_id=LISTING)),
        (SUMMARY, replace(SUMMARY, listing_id=UUID(int=0), created_at=LATER)),
        (SUMMARY, replace(SUMMARY, listing_id=UUID(int=2))),
    ],
)
def test_page_rejects_duplicate_ids_mixed_owners_and_wrong_order(
    listings: tuple[read.GatewayOwnerListingSummary, ...],
) -> None:
    assert read.is_valid_owner_listing_page(replace(PAGE, listings=listings)) is False
