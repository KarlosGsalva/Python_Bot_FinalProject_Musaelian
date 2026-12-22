"""Authenticated listing submission and moderation queue ASGI contracts."""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from runpy import run_path
from unittest.mock import AsyncMock, create_autospec, patch
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from redis.exceptions import ConnectionError

from marketplace.discovery.domain.location import CityId, GeoPoint, ListingLocation
from marketplace.http.app import create_app, create_runtime_app
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.ports import IdentityUnitOfWork
from marketplace.identity.application.rate_limits import (
    PreventiveRateLimitService,
    RateLimitStore,
)
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.permissions import (
    ALL_ADMIN_PERMISSIONS,
    AdministrativeAccess,
    AdminPermission,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.listings.application.moderation import ListingModerationService
from marketplace.listings.application.ports import ConcurrentListingUpdateError
from marketplace.listings.application.submission import (
    ListingSubmissionRepository,
    ListingSubmissionService,
    ListingSubmissionUnitOfWork,
)
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.eligibility import ListingStatus
from marketplace.listings.domain.moderation import (
    ModerationDecisionId,
    approve_listing_submission,
    reject_listing_submission,
    withdraw_listing_submission,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.submission import ListingSubmission, ModerationListing
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingId,
    ListingRejectionReasonCode,
    SubmissionId,
)

pytestmark = pytest.mark.anyio
ACTOR = "X-Actor-Telegram-User-Id"
TRACE = "X-Correlation-Id"
TOKEN = "fixture-moderation-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
OWNER, OTHER, MODERATOR, SAFETY, OUTDATED, UNKNOWN = range(42, 48)
QUEUE = "/api/v1/moderation/listings/queue"
LISTING = ListingId(UUID(int=100))
MISSING = ListingId(UUID(int=101))
NOW = datetime(2026, 12, 15, 10, tzinfo=UTC)
STAMP = "2026-12-15T10:00:00Z"
VERSIONS = RequiredLegalVersions("terms", "privacy")
CITY = CityId(UUID(int=200))
LATITUDE, LONGITUDE = "52.339321", "35.351123"
EMAIL, PHONE = "owner@example.test", "+12025550123"
PRICE = {"amount": "9999999999999999.99", "currency": "EUR", "period_unit": "DAY"}
SUBMISSION = SubmissionId(UUID(int=300))
DECISION_COMMANDS = ("approve", "reject")
COMMANDS = (*DECISION_COMMANDS, "withdraw")
REJECTION = {"reason_code": "OTHER", "reason_text": "  Clarify the condition.  "}
NOTE = "Private moderation note"
ADAPTERS = Path(__file__).parents[1]
memory_identity: Callable[..., IdentityUnitOfWork] = run_path(
    str(ADAPTERS / "identity/in_memory.py")
)["InMemoryIdentityUnitOfWork"]
memory_rate_limits = run_path(str(ADAPTERS / "identity/fake_rate_limits.py"))[
    "InMemoryRateLimitStore"
]
moderation_adapters = run_path(str(ADAPTERS / "listings/test_moderation.py"))


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def submission_path(listing_id: ListingId = LISTING) -> str:
    return f"/api/v1/listings/{listing_id.value}/submissions"


def registered_user(number: int, terms: str) -> RegisteredUser:
    return RegisteredUser(
        user_id=UserId(UUID(int=number)),
        telegram_identity=TrustedTelegramIdentity(TelegramUserId(number)),
        display_name="Registered user",
        terms_acceptance=TermsOfServiceAcceptance(terms, NOW),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("privacy", NOW),
        phone=PHONE,
        email=EMAIL,
    )


class Scenario:
    def __init__(self, owner: int = OWNER, *, supermoderator: bool = False) -> None:
        self.owner = owner
        self.store = moderation_adapters["Store"]()
        self.store.users.clear()
        self.store.access.clear()
        for number in (owner, OTHER, MODERATOR, SAFETY, OUTDATED):
            self.store.users[TelegramUserId(number)] = registered_user(
                number, "old-terms" if number == OUTDATED else "terms"
            )
        self.grant(MODERATOR, AdminPermission.MODERATE_LISTINGS)
        self.grant(SAFETY, AdminPermission.HANDLE_SAFETY_REPORTS)
        self.grant(OUTDATED, AdminPermission.MODERATE_LISTINGS)
        if supermoderator:
            user_id = UserId(UUID(int=owner))
            self.store.access[user_id] = AdministrativeAccess(
                user_id, is_super_moderator=True, permissions=ALL_ADMIN_PERMISSIONS
            )
        self.rate_store = memory_rate_limits(lambda: NOW)
        self.conflict = False
        self.save_attempts = 0

    def grant(self, number: int, permission: AdminPermission) -> None:
        user_id = UserId(UUID(int=number))
        self.store.access[user_id] = AdministrativeAccess(
            user_id, permissions=frozenset({permission})
        )

    def add_draft(
        self, listing_id: ListingId = LISTING, *, has_coordinates: bool = True
    ) -> ModerationListing:
        point = GeoPoint(Decimal(LATITUDE), Decimal(LONGITUDE))
        draft = ListingDraft(
            listing_id=listing_id,
            owner_user_id=UserId(UUID(int=self.owner)),
            title="Camera kit",
            description="Camera and lens",
            rental_terms="Pickup at noon",
            category=ListingCategory.PHOTO_VIDEO,
            price=RentalPrice(
                Decimal(PRICE["amount"]), Currency.EUR, RentalPeriodUnit.DAY
            ),
            location=ListingLocation(CITY, point if has_coordinates else None),
            photos=("photo-1", "photo-2"),
            created_at=NOW,
            updated_at=NOW,
        )
        listing = ModerationListing(draft)
        self.store.listings[listing_id] = listing
        return listing

    def identity_uow(self) -> IdentityUnitOfWork:
        return memory_identity(
            self.store.users, administrative_access=self.store.access
        )

    def submission_uow(self) -> ListingSubmissionUnitOfWork:
        identities = self.identity_uow()
        repository = create_autospec(ListingSubmissionRepository, instance=True)
        listings: dict[ListingId, ModerationListing] = {}
        submissions: dict[SubmissionId, ListingSubmission] = {}

        async def save(listing: ModerationListing) -> None:
            self.save_attempts += 1
            if self.conflict:
                raise ConcurrentListingUpdateError("private conflict details")
            self.store.writes += 1
            listings[listing.listing_id] = listing

        async def add(submission: ListingSubmission) -> None:
            self.store.writes += 1
            submissions[submission.submission_id] = submission

        async def commit() -> None:
            self.store.listings.update(listings)
            self.store.submissions.update(submissions)
            self.store.commits += 1

        repository.get_listing.side_effect = self.store.listings.get
        repository.save_listing.side_effect = save
        repository.add_submission.side_effect = add
        uow = create_autospec(ListingSubmissionUnitOfWork, instance=True)
        uow.identities = identities.identities
        uow.submissions = repository
        uow.__aenter__.side_effect = partial(self.enter_submission_uow, identities, uow)
        uow.__aexit__.side_effect = identities.__aexit__
        uow.commit.side_effect = commit
        return uow

    @staticmethod
    async def enter_submission_uow(
        identities: IdentityUnitOfWork, uow: ListingSubmissionUnitOfWork
    ) -> ListingSubmissionUnitOfWork:
        await identities.__aenter__()
        return uow

    def client(self, rate_store: RateLimitStore | None = None) -> httpx.AsyncClient:
        limiter = PreventiveRateLimitService(
            self.rate_store if rate_store is None else rate_store
        )
        service = IdentityService(
            self.identity_uow,
            user_id_factory=lambda: UserId(uuid4()),
            clock=lambda: NOW,
            rate_limiter=limiter,
        )
        app = create_app(
            settings=MarketplaceHttpSettings(TOKEN, VERSIONS),
            identity_service=service,
            uow_factory=self.identity_uow,
            readiness_check=AsyncMock(),
            submission_service=ListingSubmissionService(
                self.submission_uow,
                clock=lambda: NOW,
                submission_id_factory=lambda: SubmissionId(uuid4()),
                rate_limiter=limiter,
            ),
            moderation_service=ListingModerationService(
                partial(moderation_adapters["MemoryUnitOfWork"], self.store),
                clock=lambda: NOW,
                decision_id_factory=lambda: ModerationDecisionId(uuid4()),
            ),
        )
        return http_client(app, AUTH | {ACTOR: str(self.owner), TRACE: "moderation-1"})

    def assert_no_changes(
        self,
        listings: dict[ListingId, ModerationListing],
        submissions: dict[SubmissionId, ListingSubmission] | None = None,
    ) -> None:
        assert self.store.listings == listings
        assert self.store.submissions == (
            submissions if submissions is not None else {}
        )
        assert self.store.writes == self.store.commits == 0
        assert self.store.decisions == self.store.events == []


def http_client(app: FastAPI, headers: dict[str, str]) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
        headers=headers,
    )


def assert_error(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.json() == {
        "error": {
            "code": code,
            "message": code.replace("_", " ").capitalize(),
            "correlation_id": response.headers[TRACE],
        }
    }


@pytest.mark.parametrize("method,path", [("POST", submission_path()), ("GET", QUEUE)])
async def test_service_and_actor_boundaries(method: str, path: str) -> None:
    scenario = Scenario()
    scenario.add_draft()
    before = scenario.store.listings.copy()
    async with scenario.client() as client:
        client.headers.clear()
        for token in ({}, {"Authorization": "Bearer wrong"}):
            result = await client.request(method, path, headers=token | {ACTOR: "bad"})
            assert_error(result, 401, "UNAUTHORIZED_SERVICE")
            assert result.headers["WWW-Authenticate"] == "Bearer"
        for actor in ({}, {ACTOR: "0"}, {ACTOR: str(2**63)}, {ACTOR: "abc"}):
            result = await client.request(method, path, headers=AUTH | actor)
            assert_error(result, 400, "VALIDATION_ERROR")
        names = {ACTOR: str(OWNER), "X-Actor-Telegram-Username": "with spaces"}
        assert_error(
            await client.request(method, path, headers=AUTH | names),
            400,
            "VALIDATION_ERROR",
        )
    scenario.assert_no_changes(before)
    assert scenario.store.queue_reads == 0
    assert scenario.rate_store.calls == []


@pytest.mark.parametrize(
    "body,status,code",
    [
        (b'{"claimed_telegram_user_id":43}', 403, "ACTOR_MISMATCH"),
        (b"null", 422, "VALIDATION_ERROR"),
        (b"[]", 422, "VALIDATION_ERROR"),
        (b"{", 422, "VALIDATION_ERROR"),
        (b'{"extra":true}', 422, "VALIDATION_ERROR"),
        (b'{"claimed_telegram_user_id":"42"}', 422, "VALIDATION_ERROR"),
        (b'{"claimed_telegram_user_id":true}', 422, "VALIDATION_ERROR"),
    ],
)
async def test_submit_rejects_bad_body(body: bytes, status: int, code: str) -> None:
    scenario = Scenario()
    scenario.add_draft()
    before = scenario.store.listings.copy()
    async with scenario.client() as client:
        response = await client.post(
            submission_path(),
            headers={"Content-Type": "application/json"},
            content=body,
        )
    assert_error(response, status, code)
    scenario.assert_no_changes(before)
    assert scenario.rate_store.calls == []


async def test_submit_rejects_invalid_listing_id() -> None:
    scenario = Scenario()
    async with scenario.client() as client:
        result = await client.post("/api/v1/listings/invalid/submissions")
    assert_error(result, 400, "VALIDATION_ERROR")
    scenario.assert_no_changes({})
    assert scenario.rate_store.calls == []


def expected_content(has_coordinates: bool) -> dict[str, object]:
    return {
        "title": "Camera kit",
        "description": "Camera and lens",
        "rental_terms": "Pickup at noon",
        "category": "PHOTO_VIDEO",
        "price": PRICE,
        "location": {"city_id": str(CITY.value), "has_coordinates": has_coordinates},
        "contact_preferences": {
            "mode": "IN_BOT_ONLY",
            "share_telegram_username": False,
            "share_phone": False,
            "share_email": False,
        },
        "photos": ["photo-1", "photo-2"],
    }


@pytest.mark.parametrize(
    "body,has_coordinates",
    [
        (None, True),
        ({}, False),
        ({"claimed_telegram_user_id": None}, True),
        ({"claimed_telegram_user_id": OWNER}, True),
    ],
)
async def test_submit_returns_pending_nonpublic_snapshot(
    body: dict[str, int | None] | None,
    has_coordinates: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    scenario = Scenario()
    original = scenario.add_draft(has_coordinates=has_coordinates)
    with caplog.at_level("INFO", logger="marketplace.http"):
        async with scenario.client() as client:
            response = await client.post(submission_path(), json=body)
    assert response.status_code == 201, response.text
    assert response.headers[TRACE] == "moderation-1"
    assert scenario.store.commits == 1
    assert len(scenario.store.submissions) == 1
    saved = next(iter(scenario.store.submissions.values()))
    expected_id = str(saved.submission_id.value)
    listing_id = str(LISTING.value)
    owner = str(original.owner_user_id.value)
    assert response.json() == {
        "listing": {
            "listing_id": listing_id,
            "owner_user_id": owner,
            "status": "PENDING_MODERATION",
            "content_version": 1,
            "approved_content_version": None,
            "is_active": False,
            "is_restricted": False,
            "is_public_eligible": False,
            "active_submission_id": expected_id,
            "updated_at": STAMP,
        },
        "submission": {
            "submission_id": expected_id,
            "listing_id": listing_id,
            "owner_user_id": owner,
            "content_version": 1,
            "status": "PENDING",
            "is_public": False,
            "submitted_at": STAMP,
            "content": expected_content(has_coordinates),
        },
    }
    assert scenario.store.listings[LISTING].status is ListingStatus.PENDING_MODERATION
    assert (
        "route=/api/v1/listings/{listing_id}/submissions status_code=201" in caplog.text
    )
    for private in (LATITUDE, LONGITUDE):
        assert private not in response.text and private not in caplog.text


@pytest.mark.parametrize(
    "case,actor,listing_id,status,code",
    [
        ("incomplete", OWNER, LISTING, 400, "VALIDATION_ERROR"),
        ("non-owner", OTHER, LISTING, 403, "FORBIDDEN"),
        ("unregistered", UNKNOWN, LISTING, 404, "UNREGISTERED"),
        ("missing", OWNER, MISSING, 404, "NOT_FOUND"),
        ("outdated", OUTDATED, LISTING, 403, "FORBIDDEN"),
        ("pending", OWNER, LISTING, 409, "CONFLICT"),
        ("approved", OWNER, LISTING, 409, "CONFLICT"),
        ("concurrent", OWNER, LISTING, 409, "CONFLICT"),
        ("limited", OWNER, LISTING, 429, "RATE_LIMITED"),
        ("unavailable", OWNER, LISTING, 503, "UNAVAILABLE"),
    ],
)
async def test_submit_denial_has_no_business_effect(
    case: str, actor: int, listing_id: ListingId, status: int, code: str
) -> None:
    scenario = Scenario(owner=actor if case == "outdated" else OWNER)
    listing = scenario.add_draft()
    if case == "incomplete":
        listing = replace(listing, draft=replace(listing.draft, rental_terms=None))
    elif case in {"pending", "approved"}:
        listing, submission = listing.submit(
            submission_id=SubmissionId(uuid4()), submitted_at=NOW
        )
        if case == "approved":
            listing, submission, _, _ = approve_listing_submission(
                listing,
                submission,
                decision_id=ModerationDecisionId(uuid4()),
                moderator_user_id=UserId(UUID(int=MODERATOR)),
                decided_at=NOW,
            )
        scenario.store.add(listing, submission)
    scenario.store.listings[LISTING] = listing
    scenario.conflict = case == "concurrent"
    scenario.rate_store.unavailable = case == "unavailable"
    if case == "limited":
        for _ in range(10):
            await scenario.rate_store.consume(
                key=f"marketplace:rl:listing_submit:{OWNER}",
                max_requests=10,
                window_seconds=3600,
            )
    before = scenario.store.listings.copy()
    submissions_before = scenario.store.submissions.copy()
    async with scenario.client() as client:
        result = await client.post(
            submission_path(listing_id), headers={ACTOR: str(actor)}
        )
    assert_error(result, status, code)
    if status == 429:
        assert result.headers["Retry-After"] == "3600"
    scenario.assert_no_changes(before, submissions_before)
    assert scenario.save_attempts == int(case == "concurrent")
    assert scenario.rate_store.calls[-1] == (
        f"marketplace:rl:listing_submit:{actor}",
        10,
        3600,
    )


def seed_queue(scenario: Scenario) -> list[str]:
    for number, seconds, restricted in ((3, 0, False), (2, 1, False), (1, 0, True)):
        draft = scenario.add_draft(ListingId(UUID(int=number)))
        listing, submission = replace(draft, is_restricted=restricted).submit(
            submission_id=SubmissionId(UUID(int=number)),
            submitted_at=NOW + timedelta(seconds=seconds),
        )
        scenario.store.add(listing, submission)
    return [str(UUID(int=n)) for n in (1, 3, 2)]


async def test_moderator_reads_fifo_and_empty_queue(
    caplog: pytest.LogCaptureFixture,
) -> None:
    scenario = Scenario()
    headers = {ACTOR: str(MODERATOR)}
    with caplog.at_level("INFO", logger="marketplace.http"):
        async with scenario.client() as client:
            empty = await client.get(QUEUE, headers=headers)
            expected_ids = seed_queue(scenario)
            result = await client.get(QUEUE, headers=headers)
    assert empty.status_code == 200 and empty.json() == {"entries": []}
    assert result.status_code == 200, result.text
    entries = result.json()["entries"]
    assert [entry["submission"]["submission_id"] for entry in entries] == expected_ids
    for entry, number in zip(entries, (1, 3, 2), strict=True):
        assert entry == {
            "submission": {
                "submission_id": str(UUID(int=number)),
                "listing_id": str(UUID(int=number)),
                "owner_user_id": str(UUID(int=OWNER)),
                "content_version": 1,
                "status": "PENDING",
                "is_public": False,
                "submitted_at": STAMP if number != 2 else "2026-12-15T10:00:01Z",
                "content": expected_content(True),
            },
            "listing_is_restricted": number == 1,
        }
    assert f"route={QUEUE} status_code=200" in caplog.text
    for private in (LATITUDE, LONGITUDE, EMAIL, PHONE, "internal_note"):
        assert private not in result.text and private not in caplog.text
    assert scenario.store.queue_reads == 2
    assert scenario.store.writes == scenario.store.commits == 0


@pytest.mark.parametrize("actor", [OWNER, OTHER, SAFETY, OUTDATED, UNKNOWN])
async def test_denied_queue_does_not_read_or_disclose_entries(actor: int) -> None:
    scenario = Scenario()
    seed_queue(scenario)
    async with scenario.client() as client:
        result = await client.get(QUEUE, headers={ACTOR: str(actor)})
    if actor == UNKNOWN:
        assert_error(result, 404, "UNREGISTERED")
    else:
        assert_error(result, 403, "FORBIDDEN")
    assert (
        scenario.store.queue_reads
        == scenario.store.writes
        == scenario.store.commits
        == 0
    )


async def test_runtime_installs_routes_and_submits_through_production_redis() -> None:
    env = {
        "MARKETPLACE_GATEWAY_SERVICE_TOKEN": TOKEN,
        "MARKETPLACE_NOTIFICATION_SERVICE_TOKEN": f"{TOKEN}-ntf",
        "MARKETPLACE_REQUIRED_TERMS_VERSION": "terms",
        "MARKETPLACE_REQUIRED_PRIVACY_NOTICE_VERSION": "privacy",
        "MARKETPLACE_DATABASE_URL": "postgresql+psycopg://app:dummy@localhost/test",
        "MARKETPLACE_REDIS_URL": "redis://marketplace_rl:dummy@localhost/0",
    }
    with (
        patch("marketplace.http.app.configure_http_logging"),
        patch("marketplace.http.app.create_redis_client") as redis,
    ):
        script = AsyncMock(side_effect=ConnectionError("private Redis details"))
        redis.return_value.register_script.return_value = script
        redis.return_value.aclose = AsyncMock()
        app = create_runtime_app(env)
        routes = [
            (getattr(route, "path", ""), getattr(route, "methods", ()))
            for route in app.routes
        ]
        assert any(
            p == "/api/v1/listings/{listing_id}/submissions" and "POST" in m
            for p, m in routes
        )
        assert any(p == QUEUE and "GET" in m for p, m in routes)
        for path in (
            "/api/v1/moderation/listings/submissions/{submission_id}/approve",
            "/api/v1/moderation/listings/submissions/{submission_id}/reject",
            "/api/v1/listings/{listing_id}/submissions/withdraw",
        ):
            assert any(p == path and "POST" in m for p, m in routes)
        async with (
            app.router.lifespan_context(app),
            http_client(app, AUTH | {ACTOR: str(OWNER)}) as client,
        ):
            assert_error(await client.post(submission_path()), 503, "UNAVAILABLE")
        redis.return_value.aclose.assert_awaited_once()
        redis.return_value.register_script.assert_called_once()
        assert script.await_args is not None
        assert script.await_args.kwargs == {
            "keys": [f"marketplace:rl:listing_submit:{OWNER}"],
            "args": [3600000],
        }


def command_path(command: str, target: str | None = None) -> str:
    if command == "withdraw":
        return f"/api/v1/listings/{target or LISTING.value}/submissions/withdraw"
    return f"/api/v1/moderation/listings/submissions/{target or SUBMISSION.value}/{command}"


def seed_command_listing(scenario: Scenario, state: str = "pending") -> None:
    draft = scenario.add_draft()
    if state == "draft":
        return
    listing, submission = replace(draft, is_restricted=state == "restricted").submit(
        submission_id=SUBMISSION, submitted_at=NOW
    )
    decision_id = ModerationDecisionId(uuid4())
    moderator_id = UserId(UUID(int=MODERATOR))
    if state == "approved":
        listing, submission, _, _ = approve_listing_submission(
            listing,
            submission,
            decision_id=decision_id,
            moderator_user_id=moderator_id,
            decided_at=NOW,
        )
    elif state == "rejected":
        listing, submission, _, _ = reject_listing_submission(
            listing,
            submission,
            decision_id=decision_id,
            moderator_user_id=moderator_id,
            decided_at=NOW,
            reason_code=ListingRejectionReasonCode.OTHER,
            reason_text="Clarify it",
        )
    elif state == "withdrawn":
        listing, submission = withdraw_listing_submission(
            listing, submission, withdrawn_at=NOW
        )
    elif state == "stale":
        listing = replace(listing, content_version=2)
    scenario.store.add(listing, submission)


def command_body(command: str) -> dict[str, str] | None:
    return REJECTION if command == "reject" else None


@pytest.mark.parametrize("command", COMMANDS)
async def test_command_authentication_and_actor_headers(command: str) -> None:
    scenario = Scenario()
    seed_command_listing(scenario)
    before = scenario.store.listings.copy(), scenario.store.submissions.copy()
    path = command_path(command)
    async with scenario.client() as client:
        client.headers.clear()
        for token in ({}, {"Authorization": "Bearer wrong"}):
            denied = await client.post(path, headers=token | {ACTOR: "bad"})
            assert_error(denied, 401, "UNAUTHORIZED_SERVICE")
            assert denied.headers["WWW-Authenticate"] == "Bearer"
        for actor in (
            {},
            {ACTOR: "0"},
            {ACTOR: "abc"},
            {ACTOR: str(2**63)},
            {ACTOR: str(OWNER), "X-Actor-Telegram-Username": "with spaces"},
        ):
            denied = await client.post(
                path, headers=AUTH | actor, json=command_body(command)
            )
            assert_error(denied, 400, "VALIDATION_ERROR")
    scenario.assert_no_changes(*before)


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize(
    "fields,status,code",
    [
        ({"claimed_telegram_user_id": UNKNOWN}, 403, "ACTOR_MISMATCH"),
        ({"claimed_telegram_user_id": "42"}, 422, "VALIDATION_ERROR"),
        ({"claimed_telegram_user_id": True}, 422, "VALIDATION_ERROR"),
        ({"extra": True}, 422, "VALIDATION_ERROR"),
    ],
)
async def test_command_body_boundary(
    command: str, fields: dict[str, object], status: int, code: str
) -> None:
    scenario = Scenario()
    seed_command_listing(scenario)
    before = scenario.store.listings.copy(), scenario.store.submissions.copy()
    actor = OWNER if command == "withdraw" else MODERATOR
    async with scenario.client() as client:
        response = await client.post(
            command_path(command),
            headers={ACTOR: str(actor)},
            json=(command_body(command) or {}) | fields,
        )
    assert_error(response, status, code)
    scenario.assert_no_changes(*before)


@pytest.mark.parametrize("command", COMMANDS)
async def test_command_rejects_null_body_and_invalid_uuid(command: str) -> None:
    scenario = Scenario()
    seed_command_listing(scenario)
    before = scenario.store.listings.copy(), scenario.store.submissions.copy()
    async with scenario.client() as client:
        result = await client.post(
            command_path(command),
            content=b"null",
            headers={"Content-Type": "application/json"},
        )
        assert_error(result, 422, "VALIDATION_ERROR")
        result = await client.post(
            command_path(command, "invalid"), json=command_body(command)
        )
        assert_error(result, 400, "VALIDATION_ERROR")
    scenario.assert_no_changes(*before)


@pytest.mark.parametrize(
    "command,body,restricted",
    [
        ("approve", None, False),
        ("approve", {}, False),
        (
            "approve",
            {"internal_note": f" {NOTE} ", "claimed_telegram_user_id": MODERATOR},
            False,
        ),
        ("approve", None, True),
        ("reject", REJECTION | {"internal_note": f" {NOTE} "}, False),
        ("reject", REJECTION, False),
    ],
)
async def test_decision_returns_safe_result(
    command: str,
    body: dict[str, object] | None,
    restricted: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    scenario = Scenario()
    seed_command_listing(scenario, "restricted" if restricted else "pending")
    with caplog.at_level("INFO", logger="marketplace.http"):
        async with scenario.client() as client:
            response = await client.post(
                command_path(command), headers={ACTOR: str(MODERATOR)}, json=body
            )
    assert response.status_code == 200, response.text
    payload = response.json()
    approved = command == "approve"
    outcome = "APPROVED" if approved else "REJECTED"
    assert payload["listing"]["status"] == outcome
    assert payload["listing"]["is_active"] is approved
    assert payload["listing"]["is_restricted"] is restricted
    assert payload["listing"]["is_public_eligible"] is (approved and not restricted)
    assert payload["listing"]["active_submission_id"] is None
    assert payload["submission"]["status"] == outcome
    assert payload["submission"]["is_public"] is False
    assert payload["submission"]["content"] == expected_content(True)
    (decision,) = scenario.store.decisions
    (event,) = scenario.store.events
    assert event.decision_id == decision.decision_id
    assert decision.internal_note == (
        NOTE if body and "internal_note" in body else None
    )
    assert payload["decision"] == {
        "decision_id": str(decision.decision_id.value),
        "submission_id": str(SUBMISSION.value),
        "listing_id": str(LISTING.value),
        "content_version": 1,
        "moderator_user_id": str(UUID(int=MODERATOR)),
        "outcome": outcome,
        "reason_code": None if approved else "OTHER",
        "reason_text": None if approved else "Clarify the condition.",
        "decided_at": STAMP,
    }
    assert scenario.store.commits == 1
    assert "status_code=200" in caplog.text
    for private in (NOTE, "internal_note", LATITUDE, LONGITUDE):
        assert private not in response.text and private not in caplog.text


@pytest.mark.parametrize("command", DECISION_COMMANDS)
@pytest.mark.parametrize(
    "case,actor,status,code",
    [
        ("self", OWNER, 403, "FORBIDDEN"),
        ("pending", OTHER, 403, "FORBIDDEN"),
        ("pending", SAFETY, 403, "FORBIDDEN"),
        ("pending", OUTDATED, 403, "FORBIDDEN"),
        ("pending", UNKNOWN, 404, "UNREGISTERED"),
        ("missing", MODERATOR, 404, "NOT_FOUND"),
        ("approved", MODERATOR, 409, "CONFLICT"),
        ("rejected", MODERATOR, 409, "CONFLICT"),
        ("withdrawn", MODERATOR, 409, "CONFLICT"),
        ("stale", MODERATOR, 409, "CONFLICT"),
    ],
)
async def test_decision_denial_has_no_business_effect(
    command: str, case: str, actor: int, status: int, code: str
) -> None:
    scenario = Scenario()
    if case == "self":
        scenario.grant(OWNER, AdminPermission.MODERATE_LISTINGS)
    if case != "missing":
        seed_command_listing(scenario, case)
    before = scenario.store.listings.copy(), scenario.store.submissions.copy()
    async with scenario.client() as client:
        denied = await client.post(
            command_path(command),
            headers={ACTOR: str(actor)},
            json=command_body(command),
        )
    assert_error(denied, status, code)
    scenario.assert_no_changes(*before)


@pytest.mark.parametrize(
    "command,body,status",
    [
        ("approve", {"internal_note": " "}, 400),
        ("approve", {"internal_note": "x" * 1001}, 400),
        ("approve", {"internal_note": 123}, 422),
        ("reject", None, 422),
        ("reject", {"reason_text": "Clarify it"}, 422),
        ("reject", {"reason_code": "OTHER"}, 422),
        ("reject", REJECTION | {"reason_code": " other "}, 422),
        ("reject", REJECTION | {"reason_code": 123}, 422),
        ("reject", REJECTION | {"reason_text": False}, 422),
        ("reject", REJECTION | {"reason_text": "  "}, 400),
        ("reject", REJECTION | {"reason_text": "no"}, 400),
        ("reject", REJECTION | {"internal_note": " "}, 400),
    ],
)
async def test_invalid_decision_input(
    command: str, body: dict[str, object] | None, status: int
) -> None:
    scenario = Scenario()
    seed_command_listing(scenario)
    before = scenario.store.listings.copy(), scenario.store.submissions.copy()
    async with scenario.client() as client:
        response = await client.post(
            command_path(command), headers={ACTOR: str(MODERATOR)}, json=body
        )
    assert_error(response, status, "VALIDATION_ERROR")
    scenario.assert_no_changes(*before)


@pytest.mark.parametrize("body", [None, {}, {"claimed_telegram_user_id": OWNER}])
async def test_owner_withdraws_active_submission(body: dict[str, int] | None) -> None:
    scenario = Scenario()
    seed_command_listing(scenario)
    async with scenario.client() as client:
        response = await client.post(command_path("withdraw"), json=body)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert set(payload) == {"listing", "submission"}
    assert payload["listing"]["status"] == "DRAFT"
    assert payload["listing"]["active_submission_id"] is None
    assert payload["listing"]["is_public_eligible"] is False
    assert payload["submission"]["status"] == "WITHDRAWN"
    assert payload["submission"]["submission_id"] == str(SUBMISSION.value)
    assert payload["submission"]["is_public"] is False
    assert scenario.store.listings[LISTING].status is ListingStatus.DRAFT
    assert scenario.store.commits == 1
    assert scenario.store.decisions == scenario.store.events == []


@pytest.mark.parametrize(
    "state,actor,status,code",
    [
        ("pending", OTHER, 403, "FORBIDDEN"),
        ("pending", MODERATOR, 403, "FORBIDDEN"),
        ("pending", OUTDATED, 403, "FORBIDDEN"),
        ("pending", UNKNOWN, 404, "UNREGISTERED"),
        ("missing", OWNER, 404, "NOT_FOUND"),
        ("draft", OWNER, 409, "CONFLICT"),
        ("approved", OWNER, 409, "CONFLICT"),
        ("rejected", OWNER, 409, "CONFLICT"),
    ],
)
async def test_withdrawal_denial_has_no_business_effect(
    state: str, actor: int, status: int, code: str
) -> None:
    scenario = Scenario(owner=OUTDATED if actor == OUTDATED else OWNER)
    if state != "missing":
        seed_command_listing(scenario, state)
    before = scenario.store.listings.copy(), scenario.store.submissions.copy()
    async with scenario.client() as client:
        denied = await client.post(
            command_path("withdraw"), headers={ACTOR: str(actor)}
        )
    assert_error(denied, status, code)
    scenario.assert_no_changes(*before)
