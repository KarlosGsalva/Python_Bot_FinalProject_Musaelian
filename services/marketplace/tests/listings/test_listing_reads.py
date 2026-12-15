"""LST-18b read projections, pagination and authorization in the pure core."""

import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from runpy import run_path
from typing import Any, cast
from unittest.mock import Mock, create_autospec
from uuid import UUID

import pytest

from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    UnregisteredUserError,
)
from marketplace.identity.domain.permissions import (
    ALL_ADMIN_PERMISSIONS,
    AdministrativeAccess,
    AdminPermission,
)
from marketplace.identity.domain.values import IdentityValidationError, UserId
from marketplace.listings.application.ports import ListingNotFoundError
from marketplace.listings.application.read_ports import (
    AdminListingState,
    ListingReadUnitOfWork,
    OwnerListingPage,
    OwnerListingSummary,
)
from marketplace.listings.application.reads import ListingReadService
from marketplace.listings.domain.eligibility import ListingStatus
from marketplace.listings.domain.submission import ModerationListing
from marketplace.listings.domain.values import ListingId, ListingValidationError

FIXTURES = run_path(str(Path(__file__).with_name("test_listing_lifecycle.py")))
OWNER = FIXTURES["OWNER"]
OWNER_ID = FIXTURES["OWNER_ID"]
LISTING = FIXTURES["LISTING"]
SUBMISSION = FIXTURES["SUBMISSION"]
VERSIONS = FIXTURES["VERSIONS"]
NOW = FIXTURES["T0"]
OTHER_ID = UserId(UUID(int=999))


def source_listing(status: ListingStatus = ListingStatus.APPROVED) -> ModerationListing:
    listing = FIXTURES["approved"]()
    if status is not ListingStatus.APPROVED:
        return FIXTURES["with_status"](listing, status)
    return listing


def summary(status: ListingStatus = ListingStatus.APPROVED) -> OwnerListingSummary:
    listing = source_listing(status)
    draft = listing.draft
    return OwnerListingSummary(
        listing_id=listing.listing_id,
        owner_user_id=listing.owner_user_id,
        status=listing.status,
        content_version=listing.content_version,
        approved_content_version=listing.approved_content_version,
        is_active=listing.is_active,
        is_restricted=listing.is_restricted,
        active_submission_id=listing.active_submission_id,
        updated_at=draft.updated_at,
        title=draft.title,
        is_ready_for_submission=True,
        created_at=draft.created_at,
    )


def state(status: ListingStatus = ListingStatus.APPROVED) -> AdminListingState:
    listing = source_listing(status)
    return AdminListingState(
        listing_id=listing.listing_id,
        owner_user_id=listing.owner_user_id,
        status=listing.status,
        content_version=listing.content_version,
        approved_content_version=listing.approved_content_version,
        is_active=listing.is_active,
        is_restricted=listing.is_restricted,
        active_submission_id=listing.active_submission_id,
        updated_at=listing.draft.updated_at,
    )


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def uow() -> Mock:
    unit = create_autospec(ListingReadUnitOfWork, instance=True, spec_set=True)
    unit.__aenter__.return_value = unit
    from marketplace.listings.application.read_ports import (
        AdministrativeAccessLookup,
        IdentityLookup,
        ListingReadRepository,
    )

    unit.identities = create_autospec(IdentityLookup, instance=True, spec_set=True)
    unit.identities.get_by_telegram_user_id.return_value = FIXTURES["registered"](
        OWNER, OWNER_ID
    )
    unit.administrative_access = create_autospec(
        AdministrativeAccessLookup, instance=True, spec_set=True
    )
    unit.administrative_access.get_by_user_id.return_value = None
    unit.reads = create_autospec(ListingReadRepository, instance=True, spec_set=True)
    unit.reads.list_owner_listings.return_value = ()
    unit.reads.get_owner_listing.return_value = None
    unit.reads.get_admin_listing_state.return_value = None
    return unit


def test_core_imports_without_site_packages() -> None:
    script = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "import marketplace.listings.application.reads; "
        "assert not {'fastapi','pydantic','sqlalchemy','psycopg','redis'}.intersection(sys.modules)"
    )
    subprocess.run(
        [
            sys.executable,
            "-E",
            "-B",
            "-S",
            "-c",
            script,
            str(Path(__file__).resolve().parents[2] / "src"),
        ],
        check=True,
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("listing_id", "bad"),
        ("owner_user_id", "bad"),
        ("status", "APPROVED"),
        ("content_version", True),
        ("approved_content_version", True),
        ("approved_content_version", 100),
        ("is_active", 1),
        ("is_restricted", 1),
        ("active_submission_id", SUBMISSION),
        ("updated_at", datetime(2026, 12, 15)),
    ],
)
@pytest.mark.parametrize("build", [state, summary])
def test_state_validation(
    build: Callable[[], AdminListingState], field: str, value: object
) -> None:
    with pytest.raises(ListingValidationError):
        replace(build(), **{field: value})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("title", ""),
        ("is_ready_for_submission", 1),
        ("created_at", datetime(2026, 12, 15)),
        ("created_at", NOW + timedelta(seconds=1)),
    ],
)
def test_summary_validation(field: str, value: object) -> None:
    with pytest.raises(ListingValidationError):
        replace(summary(), **{field: value})


def test_summary_contract_omits_detail_fields() -> None:
    from dataclasses import fields

    names = {item.name for item in fields(OwnerListingSummary)}
    assert names.isdisjoint({"category", "price", "city_id"})


def test_status_and_eligibility() -> None:
    for build in (state, summary):
        assert build().is_public_eligible
        assert not replace(build(), is_active=False).is_public_eligible
        assert not replace(build(), is_restricted=True).is_public_eligible
        with pytest.raises(ListingValidationError):
            replace(build(), content_version=100)
        with pytest.raises(ListingValidationError):
            replace(build(), approved_content_version=None)
        for status in set(ListingStatus) - {ListingStatus.APPROVED}:
            listing = build(status)
            assert not listing.is_public_eligible
            with pytest.raises(ListingValidationError):
                replace(listing, is_active=True)
            with pytest.raises(ListingValidationError):
                replace(listing, approved_content_version=1)
        for pending_id in (None, "bad"):
            with pytest.raises(ListingValidationError):
                replace(
                    build(ListingStatus.PENDING_MODERATION),
                    active_submission_id=pending_id,
                )


@pytest.mark.parametrize(
    ("listings", "has_more", "limit", "offset"),
    [
        ([], False, 1, 0),
        ((object(),), False, 1, 0),
        ((), 1, 1, 0),
        ((), True, 1, 0),
        ((summary(), summary()), False, 1, 0),
        ((), False, True, 0),
        ((), False, 1, True),
        ((), False, 1, 2**63),
    ],
)
def test_page_validation(
    listings: object, has_more: object, limit: int, offset: int
) -> None:
    with pytest.raises(ListingValidationError):
        OwnerListingPage(
            cast("tuple[OwnerListingSummary, ...]", listings),
            cast("bool", has_more),
            limit,
            offset,
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"actor": object()}, IdentityValidationError),
        ({"required_versions": object()}, IdentityValidationError),
        ({"status": "APPROVED"}, ListingValidationError),
        *[({"limit": limit}, ListingValidationError) for limit in (0, -1, 51, True)],
        *[({"offset": offset}, ListingValidationError) for offset in (-1, True, 2**63)],
    ],
)
async def test_invalid_page_requests_never_open_transaction(
    changes: dict[str, Any], error: type[Exception]
) -> None:
    factory = Mock()
    request = {"actor": OWNER, "required_versions": VERSIONS, **changes}
    with pytest.raises(error):
        await ListingReadService(factory).list_own_listings(**request)
    factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["get_own_listing", "get_admin_listing_state"])
async def test_invalid_listing_id_never_opens_transaction(method: str) -> None:
    factory = Mock()
    with pytest.raises(ListingValidationError):
        await getattr(ListingReadService(factory), method)(
            actor=OWNER, required_versions=VERSIONS, listing_id=LISTING.value
        )
    factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("registered", [False, True])
async def test_current_identity_is_required(uow: Mock, registered: bool) -> None:
    lookup = uow.identities.get_by_telegram_user_id
    lookup.return_value = (
        replace(lookup.return_value, terms_acceptance=None) if registered else None
    )
    with pytest.raises(
        AuthorizationDeniedError if registered else UnregisteredUserError
    ):
        await ListingReadService(lambda: uow).list_own_listings(
            actor=OWNER, required_versions=VERSIONS
        )
    uow.reads.list_owner_listings.assert_not_awaited()


@pytest.mark.anyio
async def test_default_page_retains_all_statuses(uow: Mock) -> None:
    rows = tuple(summary(status) for status in ListingStatus)
    uow.reads.list_owner_listings.return_value = rows
    page = await ListingReadService(lambda: uow).list_own_listings(
        actor=OWNER, required_versions=VERSIONS
    )
    assert page == OwnerListingPage(rows, False, 20, 0)
    uow.reads.list_owner_listings.assert_awaited_once_with(
        OWNER_ID, status=None, limit=20, offset=0
    )
    assert not hasattr(uow, "commit")


@pytest.mark.anyio
@pytest.mark.parametrize("status", ListingStatus)
async def test_filtered_page_and_has_more(uow: Mock, status: ListingStatus) -> None:
    service = ListingReadService(lambda: uow)
    load = uow.reads.list_owner_listings
    load.return_value = (summary(status), summary(status))
    query: dict[str, Any] = dict(
        actor=OWNER, required_versions=VERSIONS, limit=1, offset=5, status=status
    )
    assert await service.list_own_listings(**query) == OwnerListingPage(
        (summary(status),), True, 1, 5
    )
    load.assert_awaited_once_with(OWNER_ID, status=status, limit=1, offset=5)
    load.return_value = ()
    assert await service.list_own_listings(**query) == OwnerListingPage((), False, 1, 5)


@pytest.mark.anyio
@pytest.mark.parametrize("status", ListingStatus)
async def test_owner_detail(uow: Mock, status: ListingStatus) -> None:
    listing = source_listing(status)
    uow.reads.get_owner_listing.return_value = listing
    service = ListingReadService(lambda: uow)
    query: dict[str, Any] = dict(
        actor=OWNER, required_versions=VERSIONS, listing_id=LISTING
    )
    assert await service.get_own_listing(**query) is listing
    uow.reads.get_owner_listing.assert_awaited_once_with(OWNER_ID, LISTING)
    for result in (
        None,
        replace(listing, draft=replace(listing.draft, owner_user_id=OTHER_ID)),
    ):
        uow.reads.get_owner_listing.return_value = result
        with pytest.raises(ListingNotFoundError, match="Listing was not found"):
            await service.get_own_listing(**query)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "permission",
    [
        None,
        AdminPermission.MODERATE_REVIEWS,
        AdminPermission.RESOLVE_DISPUTES,
        AdminPermission.ACCESS_PRIVATE_BOT_FEEDBACK,
        AdminPermission.MODERATE_LISTINGS,
        AdminPermission.HANDLE_SAFETY_REPORTS,
        "supermoderator",
    ],
)
async def test_admin_checks_current_grants_before_target_lookup(
    uow: Mock, permission: AdminPermission | str | None
) -> None:
    if permission is not None:
        supermoderator = permission == "supermoderator"
        uow.administrative_access.get_by_user_id.return_value = AdministrativeAccess(
            OWNER_ID,
            supermoderator,
            frozenset({permission})
            if isinstance(permission, AdminPermission)
            else ALL_ADMIN_PERMISSIONS,
        )
    load = uow.reads.get_admin_listing_state
    load.return_value = state()
    service = ListingReadService(lambda: uow)
    query: dict[str, Any] = dict(
        actor=OWNER, required_versions=VERSIONS, listing_id=LISTING
    )
    if permission in (
        AdminPermission.MODERATE_LISTINGS,
        AdminPermission.HANDLE_SAFETY_REPORTS,
        "supermoderator",
    ):
        assert await service.get_admin_listing_state(**query) == state()
        load.assert_awaited_once_with(LISTING)
        load.return_value = None
        with pytest.raises(ListingNotFoundError):
            await service.get_admin_listing_state(**query)
    else:
        for target in (LISTING, ListingId(UUID(int=1234))):
            with pytest.raises(AuthorizationDeniedError):
                await service.get_admin_listing_state(
                    actor=OWNER, required_versions=VERSIONS, listing_id=target
                )
        load.assert_not_awaited()
