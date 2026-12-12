"""ID-007 moderator administration through the authenticated HTTP boundary."""

import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path
from typing import Protocol
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

import httpx
import pytest

from marketplace.http.app import create_app
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.grants import ModeratorGrantService
from marketplace.identity.application.ports import (
    ConcurrentIdentityUpdateError,
    IdentityUnitOfWork,
)
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.grants import PermissionAuditRecord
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

pytestmark = pytest.mark.anyio
NOW = datetime(2026, 1, 1, tzinfo=UTC)
TOKEN = "fixture-moderator-token"
ACTOR = "X-Actor-Telegram-User-Id"
ROOT = "/api/v1/identity/moderators"
ACTIONS = ("grants", "revocations")
OWNER, MODERATOR, USER, TARGET = (UserId(UUID(int=n)) for n in (1, 2, 3, 0xABC))
MISSING = UserId(UUID(int=5))
LISTINGS = "MODERATE_LISTINGS"
REVIEWS = "MODERATE_REVIEWS"
REASON = "Internal assignment reason"
BODY = {"permissions": [LISTINGS], "reason": REASON}


class Memory(IdentityUnitOfWork, Protocol):
    administrative_access_lookups: list[UserId]
    commits: int


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Scenario:
    def __init__(self) -> None:
        self.users = {
            TelegramUserId(number): RegisteredUser(
                user_id=user_id,
                telegram_identity=TrustedTelegramIdentity(TelegramUserId(number)),
                display_name=f"User {number}",
                terms_acceptance=TermsOfServiceAcceptance("terms", NOW),
                privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
                    "privacy", NOW
                ),
            )
            for number, user_id in enumerate((OWNER, MODERATOR, USER, TARGET), start=1)
        }
        self.access = {
            OWNER: AdministrativeAccess(OWNER, True, ALL_ADMIN_PERMISSIONS),
            MODERATOR: AdministrativeAccess(
                MODERATOR, permissions=frozenset({AdminPermission.MODERATE_REVIEWS})
            ),
        }
        self.audits: list[PermissionAuditRecord] = []
        adapter = Path(__file__).parents[1] / "identity/in_memory.py"
        self.db: Memory = run_path(str(adapter))["InMemoryIdentityUnitOfWork"](
            self.users, administrative_access=self.access, permission_audits=self.audits
        )
        self.factory = Mock(return_value=self.db)

    def client(self, terms: str = "terms") -> httpx.AsyncClient:
        app = create_app(
            settings=MarketplaceHttpSettings(
                TOKEN, RequiredLegalVersions(terms, "privacy")
            ),
            identity_service=Mock(spec=IdentityService),
            moderator_grant_service=ModeratorGrantService(
                self.factory, clock=lambda: NOW
            ),
            uow_factory=self.factory,
            readiness_check=AsyncMock(),
        )
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": f"Bearer {TOKEN}", ACTOR: "1"},
        )


@pytest.fixture
def scenario() -> Scenario:
    return Scenario()


@pytest.fixture
async def client(scenario: Scenario) -> AsyncIterator[httpx.AsyncClient]:
    async with scenario.client() as session:
        yield session


def assert_error(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status
    error = response.json()["error"]
    assert error["code"] == code
    assert error["correlation_id"] == response.headers["X-Correlation-Id"]


def assert_change(
    response: httpx.Response, effective: list[str], changed: list[str]
) -> None:
    assert response.status_code == 200
    assert response.json() == {
        "target_user_id": str(TARGET.value),
        "role": "MODERATOR" if effective else "NONE",
        "is_super_moderator": False,
        "permissions": effective,
        "changed": bool(changed),
        "changed_permissions": changed,
    }


def assert_audits(scenario: Scenario, expected: list[tuple[str, list[str]]]) -> None:
    assert scenario.db.commits == len(expected)
    assert [
        (record.action.name, sorted(p.name for p in record.permissions))
        for record in scenario.audits
    ] == expected
    for audit in scenario.audits:
        assert (audit.actor_user_id, audit.target_user_id, audit.reason) == (
            OWNER,
            TARGET,
            REASON,
        )
        assert audit.recorded_at == NOW


async def test_moderator_lifecycle(
    scenario: Scenario, client: httpx.AsyncClient
) -> None:
    both = [LISTINGS, REVIEWS]
    steps = [
        ("grants", [REVIEWS, LISTINGS], both, both),
        ("grants", both, both, []),
        ("revocations", [REVIEWS], [LISTINGS], [REVIEWS]),
        ("revocations", both, [], [LISTINGS]),
        ("revocations", both, [], []),
    ]
    expected_audits = []
    for action, requested, effective, changed in steps:
        response = await client.post(
            f"{ROOT}/{TARGET.value}/{action}",
            json={
                "permissions": requested,
                "reason": f" {REASON} ",
                "claimed_telegram_user_id": 1,
            },
        )
        assert_change(response, effective, changed)
        if changed:
            expected_audits.append(
                ("GRANT" if action == "grants" else "REVOKE", changed)
            )
        assert_audits(scenario, expected_audits)
        assert sorted(p.name for p in scenario.access[TARGET].permissions) == effective


@pytest.mark.parametrize("reason", ["x", "x" * 500])
async def test_delegable_permissions_and_reason_bounds(
    client: httpx.AsyncClient, reason: str
) -> None:
    permissions = [
        LISTINGS,
        REVIEWS,
        "RESOLVE_DISPUTES",
        "HANDLE_SAFETY_REPORTS",
        "ACCESS_PRIVATE_BOT_FEEDBACK",
    ]
    response = await client.post(
        f"{ROOT}/{TARGET.value}/grants",
        json={"permissions": permissions, "reason": reason},
    )
    assert response.status_code == 200
    assert response.json()["permissions"] == sorted(permissions)


@pytest.fixture(params=ACTIONS)
def action(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
async def unchanged(scenario: Scenario) -> AsyncIterator[httpx.AsyncClient]:
    users, access = scenario.users.copy(), scenario.access.copy()
    async with scenario.client() as session:
        yield session
    assert scenario.users == users and scenario.access == access
    assert not scenario.audits and not scenario.db.commits


async def test_auth_precedes_actor_and_body(
    scenario: Scenario, unchanged: httpx.AsyncClient, action: str
) -> None:
    async def unreadable() -> AsyncIterator[bytes]:
        pytest.fail("Unauthenticated body was read")
        yield b""

    path = f"{ROOT}/{TARGET.value}/{action}"
    denied = await unchanged.post(
        path,
        headers={"Authorization": "Bearer wrong", ACTOR: "bad"},
        content=unreadable(),
    )
    assert_error(denied, 401, "UNAUTHORIZED_SERVICE")
    for headers in ({ACTOR: "0"}, {"X-Actor-Telegram-Username": "bad name"}):
        invalid = await unchanged.post(path, headers=headers, json=BODY)
        assert_error(invalid, 400, "VALIDATION_ERROR")
    mismatch = await unchanged.post(path, json=BODY | {"claimed_telegram_user_id": 2})
    assert_error(mismatch, 403, "ACTOR_MISMATCH")
    scenario.factory.assert_not_called()


@pytest.mark.parametrize(
    "target",
    ["invalid", TARGET.value.urn, f"{{{TARGET.value}}}", TARGET.value.hex + "-"],
)
async def test_invalid_target(
    unchanged: httpx.AsyncClient, action: str, target: str
) -> None:
    response = await unchanged.post(f"{ROOT}/{target}/{action}", json=BODY)
    assert_error(response, 400, "VALIDATION_ERROR")


@pytest.mark.parametrize(
    "fields",
    [
        {"role": "SUPER_MODERATOR"},
        {"is_super_moderator": True},
        {"actor_user_id": str(OWNER.value)},
        {"claimed_telegram_user_id": True},
        {"claimed_telegram_user_id": "1"},
        {"permissions": LISTINGS},
        {"permissions": [1]},
        {"reason": 1},
    ],
)
async def test_strict_schema(
    unchanged: httpx.AsyncClient, action: str, fields: dict[str, object]
) -> None:
    response = await unchanged.post(
        f"{ROOT}/{TARGET.value}/{action}", json=BODY | fields
    )
    assert_error(response, 422, "VALIDATION_ERROR")


@pytest.mark.parametrize(
    "fields",
    [
        {"permissions": []},
        {"permissions": [LISTINGS, LISTINGS]},
        {"permissions": ["moderate_listings"]},
        {"permissions": [LISTINGS, "UNKNOWN"]},
        {"reason": ""},
        {"reason": "   "},
        {"reason": "two\nlines"},
        {"reason": "control\x00"},
        {"reason": "x" * 501},
    ],
)
async def test_invalid_change(
    unchanged: httpx.AsyncClient, action: str, fields: dict[str, object]
) -> None:
    response = await unchanged.post(
        f"{ROOT}/{TARGET.value}/{action}", json=BODY | fields
    )
    assert_error(response, 400, "VALIDATION_ERROR")


@pytest.mark.parametrize("reserved", ["MANAGE_MODERATORS", "PERFORM_DISPUTE_FALLBACK"])
async def test_non_delegable_grant(unchanged: httpx.AsyncClient, reserved: str) -> None:
    response = await unchanged.post(
        f"{ROOT}/{TARGET.value}/grants",
        json=BODY | {"permissions": [LISTINGS, reserved]},
    )
    assert_error(response, 400, "VALIDATION_ERROR")


@pytest.mark.parametrize("actor", ["2", "3"])
@pytest.mark.parametrize("target", [TARGET, MISSING, OWNER])
async def test_unauthorized_actor_cannot_probe_targets(
    scenario: Scenario,
    unchanged: httpx.AsyncClient,
    action: str,
    actor: str,
    target: UserId,
) -> None:
    with patch.object(scenario.db.identities, "get_by_user_id") as lookup:
        response = await unchanged.post(
            f"{ROOT}/{target.value}/{action}", headers={ACTOR: actor}, json=BODY
        )
        assert_error(response, 403, "FORBIDDEN")
        lookup.assert_not_called()
    assert scenario.db.administrative_access_lookups == [
        MODERATOR if actor == "2" else USER
    ]


async def test_actor_and_target_prerequisites(
    scenario: Scenario, unchanged: httpx.AsyncClient, action: str
) -> None:
    path = f"{ROOT}/{TARGET.value}/{action}"
    unknown = await unchanged.post(path, headers={ACTOR: "99"}, json=BODY)
    assert_error(unknown, 404, "UNREGISTERED")
    async with scenario.client(terms="new") as renewed:
        assert_error(await renewed.post(path, json=BODY), 403, "FORBIDDEN")
    protected = await unchanged.post(f"{ROOT}/{OWNER.value}/{action}", json=BODY)
    assert_error(protected, 403, "FORBIDDEN")
    missing = await unchanged.post(f"{ROOT}/{MISSING.value}/{action}", json=BODY)
    assert_error(missing, 404, "UNREGISTERED")


@pytest.mark.parametrize(
    "failure,status,code",
    [
        (ConcurrentIdentityUpdateError, 409, "CONFLICT"),
        (PermissionError, 403, "FORBIDDEN"),
    ],
)
async def test_change_failure(
    scenario: Scenario,
    unchanged: httpx.AsyncClient,
    action: str,
    failure: type[Exception],
    status: int,
    code: str,
) -> None:
    with patch.object(scenario.db, "commit", side_effect=failure):
        target = TARGET if action == "grants" else MODERATOR
        response = await unchanged.post(
            f"{ROOT}/{target.value}/{action}", json=BODY | {"permissions": [REVIEWS]}
        )
    assert_error(response, status, code)


async def test_logs_use_templates(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="marketplace"):
        for action in ACTIONS:
            response = await client.post(
                f"{ROOT}/{TARGET.value.hex.upper()}/{action}", json=BODY
            )
            assert response.status_code == 200
            assert response.json()["target_user_id"] == str(TARGET.value)
    messages = "\n".join(
        r.getMessage() for r in caplog.records if r.name.startswith("marketplace.")
    )
    for action in ACTIONS:
        assert f"route={ROOT}/{{target_user_id}}/{action} " in messages
    for private in (str(TARGET.value), TARGET.value.hex.upper(), REASON, TOKEN):
        assert private not in messages


@pytest.mark.parametrize(
    "operation", ["bootstrap", "transfer", "appointment", "elevation"]
)
async def test_no_supermoderator_routes(
    unchanged: httpx.AsyncClient, operation: str
) -> None:
    response = await unchanged.post(
        f"/api/v1/identity/supermoderator/{operation}", json=BODY
    )
    assert response.status_code == 404
    response = await unchanged.post(f"{ROOT}/{TARGET.value}/{operation}", json=BODY)
    assert response.status_code == 404
