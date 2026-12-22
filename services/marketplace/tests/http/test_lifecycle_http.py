"""Authenticated listing lifecycle contracts through ASGI and the real service."""

from __future__ import annotations

import logging
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from typing import Protocol
from unittest.mock import AsyncMock, create_autospec
from uuid import UUID, uuid4

import httpx
import pytest

from marketplace.discovery.domain.location import CityCatalogEntry, CityId
from marketplace.http.app import create_app, create_runtime_app
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.ports import IdentityUnitOfWork
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import TermsOfServiceAcceptance
from marketplace.identity.domain.permissions import (
    AdministrativeAccess,
    AdminPermission,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.listings.application.lifecycle import ListingLifecycleService
from marketplace.listings.application.ports import ConcurrentListingUpdateError
from marketplace.listings.domain.eligibility import (
    ListingAdminAuditRecord,
    ListingLifecycleEventIntent,
    ListingLifecycleEventKind,
    ListingStatus,
)
from marketplace.listings.domain.submission import ModerationListing

pytestmark = pytest.mark.anyio
CORE = run_path(str(Path(__file__).parents[1] / "listings/test_listing_lifecycle.py"))
TOKEN = "fixture-lifecycle-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ACTOR = "X-Actor-Telegram-User-Id"
TRACE = "X-Correlation-Id"
OWNER, MODERATOR = (
    CORE[name].telegram_user_id.value for name in ("OWNER", "MODERATOR")
)
SAFETY, OTHER, OUTDATED, UNKNOWN = range(301, 305)
LISTING = str(CORE["LISTING"].value)
CITY = str(CORE["CITY"].value)
REASON = "Private lifecycle audit reason"
BASE = "/api/v1/listings/{listing_id}"
ADMIN = "/api/v1/moderation/listings/{listing_id}"
ROUTES: dict[str, tuple[str, str, dict[str, object], int]] = {
    "edit": ("PATCH", BASE, {"title": "New title"}, OWNER),
    "unpublish": ("POST", BASE + "/unpublish", {}, OWNER),
    "republish": ("POST", BASE + "/republish", {}, OWNER),
    "restrict": ("POST", ADMIN + "/restrict", {"reason": REASON}, MODERATOR),
    "unrestrict": ("POST", ADMIN + "/unrestrict", {"reason": REASON}, MODERATOR),
}
COMMANDS = tuple(ROUTES)
RESTRICTIONS = COMMANDS[3:]
CONTACT = {"contact_preferences": {"mode": "IN_BOT_AND_DIRECT", "share_email": True}}
NOOP = {"title": "  Cordless drill  "}
DEFAULT = object()
OMITTED = object()


class MemoryLifecycle(Protocol):
    listing: ModerationListing
    users: dict[TelegramUserId, RegisteredUser]
    grants: dict[UserId, AdministrativeAccess]
    catalog: dict[CityId, CityCatalogEntry]
    events: list[ListingLifecycleEventIntent]
    audits: list[ListingAdminAuditRecord]
    city_reads: list[CityId]
    operations: list[str]
    commit_error: Exception | None
    commit_count: int

    def service(self) -> ListingLifecycleService: ...
    def assert_no_changes(self, original: ModerationListing) -> None: ...


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def scenario(
    command: str = "edit",
    *,
    active: bool | None = None,
    restricted: bool | None = None,
    status: ListingStatus = ListingStatus.APPROVED,
) -> MemoryLifecycle:
    listing = CORE["approved"](
        active=command != "republish" if active is None else active,
        restricted=command == "unrestrict" if restricted is None else restricted,
    )
    if status is not ListingStatus.APPROVED:
        listing = CORE["with_status"](listing, status)
    store = CORE["MemoryLifecycle"](listing)
    for number in (SAFETY, OTHER, OUTDATED):
        actor = TrustedTelegramIdentity(TelegramUserId(number))
        user = CORE["registered"](actor, UserId(UUID(int=number)))
        if number == OUTDATED:
            user = replace(
                user, terms_acceptance=TermsOfServiceAcceptance("old", CORE["T0"])
            )
        store.users[actor.telegram_user_id] = user
    safety_id = UserId(UUID(int=SAFETY))
    store.grants[safety_id] = AdministrativeAccess(
        safety_id, permissions=frozenset({AdminPermission.HANDLE_SAFETY_REPORTS})
    )
    return store


def client_for(store: MemoryLifecycle) -> httpx.AsyncClient:
    def identity_uow() -> IdentityUnitOfWork:
        return create_autospec(IdentityUnitOfWork, instance=True)

    identity = IdentityService(
        identity_uow, user_id_factory=lambda: UserId(uuid4()), clock=lambda: CORE["T1"]
    )
    app = create_app(
        settings=MarketplaceHttpSettings(TOKEN, CORE["VERSIONS"]),
        identity_service=identity,
        uow_factory=identity_uow,
        readiness_check=AsyncMock(),
        lifecycle_service=store.service(),
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


async def send(
    store: MemoryLifecycle,
    command: str,
    *,
    body: object = DEFAULT,
    actor: int | str | None = None,
    listing_id: str = LISTING,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    method, path, default_body, default_actor = ROUTES[command]
    request_headers = {
        **AUTH,
        ACTOR: str(default_actor if actor is None else actor),
        TRACE: "req.lifecycle",
    }
    if headers is not None:
        request_headers = headers
    if body is DEFAULT:
        body = default_body
    async with client_for(store) as client:
        url = path.format(listing_id=listing_id)
        if body is None:
            return await client.request(
                method,
                url,
                headers={**request_headers, "Content-Type": "application/json"},
                content=b"null",
            )
        if body is OMITTED:
            return await client.request(method, url, headers=request_headers)
        return await client.request(method, url, headers=request_headers, json=body)


def assert_error(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert error["code"] == code
    assert error["correlation_id"] == response.headers[TRACE]


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("authorization", (None, "Bearer wrong", TOKEN))
async def test_gateway_auth_precedes_actor_and_body(
    command: str, authorization: str | None
) -> None:
    store = scenario(command)
    original = store.listing
    headers = {} if authorization is None else {"Authorization": authorization}
    response = await send(store, command, headers=headers, body=None)
    assert_error(response, 401, "UNAUTHORIZED_SERVICE")
    assert response.headers["WWW-Authenticate"] == "Bearer"
    store.assert_no_changes(original)


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize(
    "actor_headers",
    (
        {},
        {ACTOR: "0"},
        {ACTOR: str(2**63)},
        {ACTOR: str(OWNER), "X-Actor-Telegram-Username": "bad name"},
    ),
)
async def test_trusted_actor_headers(
    command: str, actor_headers: dict[str, str]
) -> None:
    store = scenario(command)
    original = store.listing
    response = await send(store, command, headers={**AUTH, **actor_headers})
    assert_error(response, 400, "VALIDATION_ERROR")
    store.assert_no_changes(original)


@pytest.mark.parametrize("command", COMMANDS)
async def test_listing_id_and_strict_bodies(command: str) -> None:
    store = scenario(command)
    original = store.listing
    default_body = ROUTES[command][2]
    assert_error(
        await send(store, command, listing_id="broken"), 400, "VALIDATION_ERROR"
    )
    for body in (
        None,
        {**default_body, "unexpected": True},
        {**default_body, "claimed_telegram_user_id": str(OWNER)},
        {**default_body, "claimed_telegram_user_id": True},
    ):
        assert_error(await send(store, command, body=body), 422, "VALIDATION_ERROR")
    assert_error(
        await send(
            store, command, body={**default_body, "claimed_telegram_user_id": UNKNOWN}
        ),
        403,
        "ACTOR_MISMATCH",
    )
    store.assert_no_changes(original)


@pytest.mark.parametrize("command", COMMANDS)
async def test_access_and_missing_resource_errors(command: str) -> None:
    store = scenario(command)
    original = store.listing
    assert_error(await send(store, command, actor=UNKNOWN), 404, "UNREGISTERED")
    assert_error(await send(store, command, actor=OUTDATED), 403, "FORBIDDEN")
    assert_error(await send(store, command, actor=OTHER), 403, "FORBIDDEN")
    assert_error(await send(store, command, listing_id=str(uuid4())), 404, "NOT_FOUND")
    store.assert_no_changes(original)


@pytest.mark.parametrize("command", COMMANDS)
async def test_write_conflict_leaves_no_committed_side_effects(command: str) -> None:
    store = scenario(command)
    original = store.listing
    store.commit_error = ConcurrentListingUpdateError("private conflict")
    response = await send(store, command)
    assert_error(response, 409, "CONFLICT")
    assert "private conflict" not in response.text
    assert "save" in store.operations
    assert store.listing is original and store.commit_count == 0
    assert store.audits == store.events == []


@pytest.mark.parametrize("command", ("unpublish", *RESTRICTIONS))
async def test_ordinary_moderator_cannot_target_supermoderator(command: str) -> None:
    store = scenario(command)
    original = store.listing
    store.grants[CORE["OWNER_ID"]] = CORE["supermoderator"](CORE["OWNER_ID"])
    response = await send(store, command, actor=MODERATOR, body={"reason": REASON})
    assert_error(response, 403, "FORBIDDEN")
    store.assert_no_changes(original)


@pytest.mark.parametrize("command", ("edit", "republish"))
@pytest.mark.parametrize("supermoderator", (False, True))
async def test_moderators_cannot_use_owner_only_commands(
    command: str, supermoderator: bool
) -> None:
    store = scenario(command)
    original = store.listing
    if supermoderator:
        moderator_id = CORE["MODERATOR_ID"]
        store.grants[moderator_id] = CORE["supermoderator"](moderator_id)
    assert_error(await send(store, command, actor=MODERATOR), 403, "FORBIDDEN")
    store.assert_no_changes(original)


@pytest.mark.parametrize("active", (True, False))
@pytest.mark.parametrize("restricted", (True, False))
async def test_material_approved_edit_invalidates_approval(
    active: bool, restricted: bool, caplog: pytest.LogCaptureFixture
) -> None:
    store = scenario(active=active, restricted=restricted)
    price = {"amount": "9999999999999999.99", "currency": "EUR", "period_unit": "HOUR"}
    coordinates = {"latitude": "52.339321", "longitude": "35.351123"}
    caplog.set_level(logging.INFO, logger="marketplace.http.access")
    response = await send(
        store,
        "edit",
        body={
            "title": " New camera kit ",
            "price": price,
            "photos": ["replacement"],
            "location": {"city_id": CITY, "coordinates": coordinates},
        },
    )
    assert response.status_code == 200 and response.headers[TRACE] == "req.lifecycle"
    edit = response.json()
    assert edit["is_material_change"] and edit["approval_invalidated"]
    assert edit["listing"] == {
        "listing_id": LISTING,
        "owner_user_id": str(CORE["OWNER_ID"].value),
        "status": "DRAFT",
        "content_version": 4,
        "approved_content_version": None,
        "is_active": False,
        "is_restricted": restricted,
        "is_public_eligible": False,
        "active_submission_id": None,
        "is_ready_for_submission": True,
        "missing_submission_fields": [],
        "title": "New camera kit",
        "description": "Drill with spare battery.",
        "rental_terms": "Collection only.",
        "category": "TOOLS",
        "price": price,
        "location": {"city_id": CITY, "has_coordinates": True},
        "contact_preferences": {
            "mode": "IN_BOT_ONLY",
            "share_telegram_username": False,
            "share_phone": False,
            "share_email": False,
        },
        "photos": ["replacement"],
        "created_at": "2026-12-14T10:00:00Z",
        "updated_at": "2026-12-14T10:01:00Z",
    }
    location = store.listing.draft.location
    assert location is not None
    point = location.coordinates
    assert point is not None
    assert (point.latitude, point.longitude) == tuple(
        map(Decimal, coordinates.values())
    )
    assert [event.kind for event in store.events] == [
        ListingLifecycleEventKind.APPROVAL_INVALIDATED
    ]
    assert store.commit_count == 1
    assert any(record.name == "marketplace.http.access" for record in caplog.records)
    for marker in ("latitude", "longitude", *coordinates.values()):
        assert marker not in response.text + caplog.text


@pytest.mark.parametrize("status", (ListingStatus.DRAFT, ListingStatus.REJECTED))
async def test_material_draft_or_rejected_edit_has_no_event(
    status: ListingStatus,
) -> None:
    store = scenario(status=status)
    response = await send(store, "edit")
    assert response.status_code == 200
    result = response.json()
    assert (
        result["listing"]["status"] == "DRAFT"
        and result["listing"]["content_version"] == 4
    )
    assert (
        result["is_material_change"] is True and result["approval_invalidated"] is False
    )
    assert store.events == [] and store.operations == ["save", "commit"]


async def test_edit_clears_explicitly_nullable_fields_and_updates_readiness() -> None:
    store = scenario()
    missing = ["description", "rental_terms", "category", "price", "location"]
    response = await send(store, "edit", body=dict.fromkeys(missing) | {"photos": []})
    assert response.status_code == 200
    listing = response.json()["listing"]
    assert all(listing[name] is None for name in missing)
    assert listing["photos"] == [] and listing["title"] == "Cordless drill"
    assert listing["contact_preferences"]["mode"] == "IN_BOT_ONLY"
    assert listing["is_ready_for_submission"] is False
    assert listing["missing_submission_fields"] == missing


@pytest.mark.parametrize("merged", (False, True))
async def test_edit_omitting_location_preserves_retired_and_merged_city(
    merged: bool,
) -> None:
    store = scenario()
    city = CORE["CITY"]
    store.catalog[city] = replace(
        store.catalog[city],
        status=CORE["CityStatus"].MERGED if merged else CORE["CityStatus"].RETIRED,
        merged_into_city_id=CORE["OTHER_CITY"] if merged else None,
    )
    response = await send(store, "edit")
    assert response.status_code == 200
    assert response.json()["listing"]["location"] == {
        "city_id": CITY,
        "has_coordinates": True,
    }
    assert store.city_reads == []


@pytest.mark.parametrize(
    "body",
    (
        OMITTED,
        {},
        {"claimed_telegram_user_id": OWNER},
        {"title": None},
        {"contact_preferences": None},
        {"photos": None},
        {"photos": [True]},
        {"price": {"amount": 20, "currency": "EUR", "period_unit": "DAY"}},
        {
            "location": {
                "city_id": CITY,
                "coordinates": {"latitude": 7, "longitude": "8"},
            }
        },
    ),
)
async def test_edit_rejects_invalid_patch_shapes(body: object) -> None:
    store = scenario()
    original = store.listing
    assert_error(await send(store, "edit", body=body), 422, "VALIDATION_ERROR")
    store.assert_no_changes(original)


async def test_edit_claim_mismatch_precedes_patch_guards() -> None:
    store = scenario()
    original = store.listing
    for extra in ({}, {"title": None}):
        body = {"claimed_telegram_user_id": OTHER, **extra}
        assert_error(await send(store, "edit", body=body), 403, "ACTOR_MISMATCH")
    store.assert_no_changes(original)


@pytest.mark.parametrize(
    "active,restricted", ((True, False), (False, False), (True, True), (False, True))
)
@pytest.mark.parametrize("body", (CONTACT, NOOP), ids=("contact", "normalized-no-op"))
async def test_nonmaterial_edits_preserve_eligibility_and_save(
    active: bool, restricted: bool, body: dict[str, object]
) -> None:
    store = scenario(active=active, restricted=restricted)
    response = await send(store, "edit", body=body)
    assert response.status_code == 200
    result = response.json()
    listing = result["listing"]
    assert (
        result["is_material_change"] is False
        and result["approval_invalidated"] is False
    )
    assert (
        listing["status"],
        listing["content_version"],
        listing["approved_content_version"],
    ) == (
        "APPROVED",
        3,
        3,
    )
    assert (
        listing["is_active"],
        listing["is_restricted"],
        listing["is_public_eligible"],
    ) == (
        active,
        restricted,
        active and not restricted,
    )
    assert listing["updated_at"] == "2026-12-14T10:01:00Z"
    assert listing["contact_preferences"]["share_email"] is (body == CONTACT)
    assert store.events == [] and store.operations == ["save", "commit"]


@pytest.mark.parametrize(
    "body",
    (
        *(
            {"price": {"amount": amount, "currency": "RUB", "period_unit": "DAY"}}
            for amount in ("-1", "NaN", "1.001")
        ),
        {
            "location": {
                "city_id": CITY,
                "coordinates": {"latitude": "91", "longitude": "0"},
            }
        },
        {"location": {"city_id": "not-a-uuid"}},
        {"location": {"city_id": str(UUID(int=999))}},
        {"location": {"city_id": str(CORE["OTHER_CITY"].value)}},
    ),
)
async def test_invalid_listing_content_preserves_state(body: dict[str, object]) -> None:
    store = scenario()
    other_city = CORE["OTHER_CITY"]
    store.catalog[other_city] = replace(
        store.catalog[other_city], status=CORE["CityStatus"].RETIRED
    )
    original = store.listing
    assert_error(await send(store, "edit", body=body), 400, "VALIDATION_ERROR")
    store.assert_no_changes(original)


@pytest.mark.parametrize("command", ("unpublish", "republish"))
@pytest.mark.parametrize(
    "status",
    (ListingStatus.DRAFT, ListingStatus.PENDING_MODERATION, ListingStatus.REJECTED),
)
async def test_only_approved_listings_can_unpublish_or_republish(
    command: str, status: ListingStatus
) -> None:
    store = scenario(command, status=status)
    original = store.listing
    assert_error(await send(store, command), 409, "CONFLICT")
    store.assert_no_changes(original)


@pytest.mark.parametrize(
    "command,status,restricted",
    (
        ("edit", ListingStatus.PENDING_MODERATION, False),
        ("republish", ListingStatus.APPROVED, True),
    ),
)
async def test_pending_edit_and_restricted_republish_conflict(
    command: str, status: ListingStatus, restricted: bool
) -> None:
    store = scenario(command, status=status, restricted=restricted)
    original = store.listing
    assert_error(await send(store, command), 409, "CONFLICT")
    store.assert_no_changes(original)


@pytest.mark.parametrize("body", (OMITTED, {}, {"reason": "Ignored\nowner reason"}))
async def test_owner_unpublish_accepts_optional_body_and_ignores_reason(
    body: object,
) -> None:
    store = scenario("unpublish")
    response = await send(store, "unpublish", body=body)
    assert response.status_code == 200
    result = response.json()
    assert result["changed"] is True and result["audit_id"] is None
    assert (
        result["listing"]["is_active"]
        is result["listing"]["is_public_eligible"]
        is False
    )
    assert store.audits == [] and len(store.events) == store.commit_count == 1


@pytest.mark.parametrize("body", (OMITTED, {}))
async def test_owner_republishes_unchanged_approved_content(body: object) -> None:
    store = scenario("republish")
    response = await send(store, "republish", body=body)
    assert response.status_code == 200
    result = response.json()
    assert result["changed"] is True and result["audit_id"] is None
    listing = result["listing"]
    assert listing["is_active"] is listing["is_public_eligible"] is True
    assert listing["content_version"] == listing["approved_content_version"] == 3
    assert store.audits == [] and len(store.events) == store.commit_count == 1


async def test_unpublish_requires_moderation_permission_and_a_strict_body() -> None:
    store = scenario("unpublish")
    original = store.listing
    response = await send(store, "unpublish", actor=SAFETY, body={"reason": REASON})
    assert_error(response, 403, "FORBIDDEN")
    response = await send(store, "unpublish", actor=MODERATOR, body={"reason": 2})
    assert_error(response, 422, "VALIDATION_ERROR")
    store.assert_no_changes(original)


@pytest.mark.parametrize(
    "command,actor,active",
    (
        ("unpublish", MODERATOR, True),
        ("restrict", MODERATOR, True),
        ("restrict", SAFETY, True),
        ("unrestrict", MODERATOR, False),
        ("unrestrict", SAFETY, False),
        ("unrestrict", SAFETY, True),
    ),
)
async def test_administrative_commands_audit_private_reason(
    command: str, actor: int, active: bool, caplog: pytest.LogCaptureFixture
) -> None:
    store = scenario(command, active=active)
    caplog.set_level(logging.INFO, logger="marketplace.http.access")
    response = await send(store, command, actor=actor, body={"reason": f"  {REASON}  "})
    assert response.status_code == 200
    result = response.json()
    assert result["changed"] is True and result["audit_id"] == str(CORE["AUDIT"].value)
    listing = result["listing"]
    assert listing["is_active"] is (active and command != "unpublish")
    assert listing["is_restricted"] is (command == "restrict")
    assert listing["is_public_eligible"] is (active and command == "unrestrict")
    assert len(store.audits) == len(store.events) == store.commit_count == 1
    assert store.audits[0].reason == REASON
    assert any(record.name == "marketplace.http.access" for record in caplog.records)
    assert "reason" not in result and REASON not in response.text + caplog.text


@pytest.mark.parametrize("command", RESTRICTIONS)
@pytest.mark.parametrize("body", (OMITTED, {}, {"reason": 2}, {"reason": None}))
async def test_restriction_requires_a_strict_reason(command: str, body: object) -> None:
    store = scenario(command)
    original = store.listing
    assert_error(await send(store, command, body=body), 422, "VALIDATION_ERROR")
    store.assert_no_changes(original)


@pytest.mark.parametrize("command", ("unpublish", *RESTRICTIONS))
@pytest.mark.parametrize("repeat", (False, True))
async def test_admin_reason_is_validated_even_on_repeats(
    command: str, repeat: bool
) -> None:
    if command == "unpublish":
        store = scenario(command, active=not repeat)
    else:
        store = scenario(command, restricted=(command == "restrict") == repeat)
    original = store.listing
    for reason in ("", "  ", "two\nlines", "x" * 501):
        assert_error(
            await send(store, command, actor=MODERATOR, body={"reason": reason}),
            400,
            "VALIDATION_ERROR",
        )
    if command == "unpublish":
        for body in (OMITTED, {}, {"reason": None}):
            assert_error(
                await send(store, command, actor=MODERATOR, body=body),
                400,
                "VALIDATION_ERROR",
            )
    store.assert_no_changes(original)


@pytest.mark.parametrize(
    "command,actor,active,restricted",
    (
        ("unpublish", OWNER, False, False),
        ("unpublish", MODERATOR, False, False),
        ("republish", OWNER, True, False),
        ("restrict", MODERATOR, True, True),
        ("unrestrict", MODERATOR, True, False),
    ),
)
async def test_repeated_commands_do_not_write(
    command: str, actor: int, active: bool, restricted: bool
) -> None:
    store = scenario(command, active=active, restricted=restricted)
    original = store.listing
    body = {"reason": REASON} if actor == MODERATOR else {}
    response = await send(store, command, actor=actor, body=body)
    assert response.status_code == 200
    result = response.json()
    assert result["changed"] is False and result["audit_id"] is None
    store.assert_no_changes(original)


async def test_runtime_registers_all_lifecycle_commands() -> None:
    app = create_runtime_app(
        {
            "MARKETPLACE_GATEWAY_SERVICE_TOKEN": TOKEN,
            "MARKETPLACE_NOTIFICATION_SERVICE_TOKEN": f"{TOKEN}-ntf",
            "MARKETPLACE_REQUIRED_TERMS_VERSION": "terms",
            "MARKETPLACE_REQUIRED_PRIVACY_NOTICE_VERSION": "privacy",
            "MARKETPLACE_DATABASE_URL": "postgresql+psycopg://app:dummy@localhost/test",
            "MARKETPLACE_REDIS_URL": "redis://marketplace_rl:dummy@localhost/0",
        }
    )
    async with app.router.lifespan_context(app):
        routes = {
            (method, getattr(route, "path", ""))
            for route in app.routes
            for method in getattr(route, "methods", ())
        }
        assert {(method, path) for method, path, _, _ in ROUTES.values()} <= routes
