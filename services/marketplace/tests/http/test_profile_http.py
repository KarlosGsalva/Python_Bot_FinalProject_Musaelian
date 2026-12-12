"""Own-profile and consent contracts through the authenticated ASGI boundary."""

import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path
from typing import Protocol
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import httpx
import pytest

from marketplace.http.app import create_app
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.ports import IdentityUnitOfWork
from marketplace.identity.application.rate_limits import (
    PreventiveRateLimitService,
    RateLimitStore,
)
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import TelegramUserId, UserId

pytestmark = pytest.mark.anyio
ME = "/api/v1/identity/me"
PROFILE = f"{ME}/profile"
LEGAL = f"{ME}/legal-records"
DISCLOSURE = f"{ME}/direct-contact-disclosure"
TERMS = "accepted_terms_version"
PRIVACY = "acknowledged_privacy_notice_version"
CURRENT = "REGISTERED_CURRENT"
RENEW = "REGISTERED_REQUIRES_LEGAL_RECORDS"
TOKEN = "fixture-profile-token"
ACTOR = "X-Actor-Telegram-User-Id"
HEADERS = {"Authorization": f"Bearer {TOKEN}", ACTOR: "42"}
USER_ID = UUID(int=12345)
REGISTRATION = {"display_name": "Ada", TERMS: "t1", PRIVACY: "p1"}
CONTACTS = {"phone": "+12025550123", "email": "Ada@example.test"}
GRANT = {"action": "GRANTED", "version": "v1"}
WITHDRAW = {"action": "WITHDRAWN", "version": "v2"}
MUTATIONS = [
    ("PATCH", PROFILE, CONTACTS),
    ("PUT", LEGAL, {TERMS: None}),
    ("POST", DISCLOSURE, GRANT),
]
ROUTES = [("GET", ME, None), *MUTATIONS]
INITIAL: dict[str, object] = {
    **REGISTRATION,
    "user_id": str(USER_ID),
    "telegram_username": "snapshot",
    "phone": None,
    "email": None,
    "registration_state": CURRENT,
    "direct_contact_disclosure": None,
}
ADAPTERS = Path(__file__).parents[1] / "identity"


class Memory(IdentityUnitOfWork, Protocol):
    committed: dict[TelegramUserId, RegisteredUser]
    commits: int
    saves: int


class Store(RateLimitStore, Protocol):
    calls: list[tuple[str, int, int]]
    unavailable: bool


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Scenario:
    def __init__(self) -> None:
        now = datetime(2026, 1, 1, tzinfo=UTC)
        self.db: Memory = run_path(str(ADAPTERS / "in_memory.py"))[
            "InMemoryIdentityUnitOfWork"
        ]()
        self.store: Store = run_path(str(ADAPTERS / "fake_rate_limits.py"))[
            "InMemoryRateLimitStore"
        ](lambda: now)
        self.factory = Mock(return_value=self.db)
        self.service = IdentityService(
            self.factory,
            user_id_factory=lambda: UserId(USER_ID),
            clock=lambda: now,
            rate_limiter=PreventiveRateLimitService(self.store),
        )

    def client(self, terms: str = "t1") -> httpx.AsyncClient:
        app = create_app(
            settings=MarketplaceHttpSettings(TOKEN, RequiredLegalVersions(terms, "p1")),
            identity_service=self.service,
            uow_factory=self.factory,
            readiness_check=AsyncMock(),
        )
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
            headers=HEADERS,
        )


@pytest.fixture
def scenario() -> Scenario:
    return Scenario()


@pytest.fixture
async def registered(scenario: Scenario) -> AsyncIterator[httpx.AsyncClient]:
    async with scenario.client() as client:
        response = await client.post(
            "/api/v1/identity/register",
            headers={"X-Actor-Telegram-Username": "@snapshot"},
            json=REGISTRATION,
        )
        assert response.status_code == 201
        scenario.store.calls.clear()
        scenario.factory.reset_mock()
        yield client


def assert_error(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status
    error = response.json()["error"]
    assert error["code"] == code
    assert error["correlation_id"] == response.headers["X-Correlation-Id"]


@pytest.mark.parametrize("method,path,body", ROUTES)
async def test_auth_then_actor_before_access(
    scenario: Scenario, method: str, path: str, body: object
) -> None:
    async def unreadable() -> AsyncIterator[bytes]:
        pytest.fail("Unauthenticated body was read")
        yield b""

    async with scenario.client() as client:
        denied = await client.request(
            method,
            path,
            headers={"Authorization": "Bearer wrong", ACTOR: "bad"},
            content=unreadable(),
        )
        assert_error(denied, 401, "UNAUTHORIZED_SERVICE")
        invalid = await client.request(method, path, headers={ACTOR: "bad"}, json=body)
        assert_error(invalid, 400, "VALIDATION_ERROR")
        scenario.factory.assert_not_called()
        assert not scenario.store.calls
        result = await client.request(method, path, json=body)
        assert_error(result, 404, "UNREGISTERED")


@pytest.mark.parametrize("method,path,body", MUTATIONS)
@pytest.mark.parametrize(
    "extra,status,code",
    [
        ({"claimed_telegram_user_id": 41}, 403, "ACTOR_MISMATCH"),
        ({"claimed_telegram_user_id": "42"}, 422, "VALIDATION_ERROR"),
        ({"claimed_telegram_user_id": True}, 422, "VALIDATION_ERROR"),
        ({"target_user_id": "bad"}, 400, "VALIDATION_ERROR"),
        ({"target_user_id": USER_ID.urn}, 400, "VALIDATION_ERROR"),
        ({"target_user_id": "{" + str(USER_ID) + "}"}, 400, "VALIDATION_ERROR"),
        ({"user_id": str(USER_ID)}, 422, "VALIDATION_ERROR"),
        ({"telegram_username": "new"}, 422, "VALIDATION_ERROR"),
        ({"is_super_moderator": True}, 422, "VALIDATION_ERROR"),
        ({"permissions": []}, 422, "VALIDATION_ERROR"),
    ],
)
async def test_reject_before_quota(
    registered: httpx.AsyncClient,
    scenario: Scenario,
    method: str,
    path: str,
    body: dict[str, object],
    extra: dict[str, object],
    status: int,
    code: str,
) -> None:
    response = await registered.request(method, path, json=body | extra)
    assert_error(response, status, code)
    assert not scenario.store.calls
    scenario.factory.assert_not_called()


@pytest.mark.parametrize("method,path,body", MUTATIONS)
async def test_ownership_after_quota(
    registered: httpx.AsyncClient,
    scenario: Scenario,
    method: str,
    path: str,
    body: dict[str, object],
) -> None:
    before = scenario.db.committed.copy()
    foreign = {"target_user_id": str(UUID(int=2))}
    result = await registered.request(method, path, json=body | foreign)
    assert_error(result, 403, "FORBIDDEN")
    assert len(scenario.store.calls) == 1
    assert scenario.db.committed == before
    for target in (str(USER_ID), USER_ID.hex):
        own = {"target_user_id": target, "claimed_telegram_user_id": 42}
        result = await registered.request(method, path, json=body | own)
        assert result.status_code == 200 and result.json()["user_id"] == str(USER_ID)


async def test_read_and_noop_skip_writes(
    registered: httpx.AsyncClient, scenario: Scenario
) -> None:
    response = await registered.get(ME)
    assert response.status_code == 200 and response.json() == INITIAL
    assert not scenario.store.calls
    for body in ({}, {"display_name": " Ada "}):
        response = await registered.patch(PROFILE, json=body)
        assert response.status_code == 200 and response.json() == INITIAL
    assert scenario.db.saves == 0 and scenario.db.commits == 1


async def test_partial_profile_and_private_contacts(
    registered: httpx.AsyncClient,
) -> None:
    expected = INITIAL.copy()
    for changes, normalized in [
        ({"phone": "+1 (202) 555-0123", "email": " Ada@Example.TEST "}, CONTACTS),
        ({"display_name": " New "}, {"display_name": "New"}),
        ({"phone": "+12025550199"}, {"phone": "+12025550199"}),
        ({"email": "new@example.test"}, {"email": "new@example.test"}),
        ({"phone": None}, {"phone": None}),
        ({"email": None}, {"email": None}),
    ]:
        response = await registered.patch(PROFILE, json=changes)
        expected.update(normalized)
        assert response.status_code == 200 and response.json() == expected
        assert (await registered.get(ME)).json() == expected


@pytest.mark.parametrize(
    "body", [{"display_name": None}, {"phone": "123"}, {"email": "bad"}]
)
async def test_invalid_profile_is_atomic(
    registered: httpx.AsyncClient, scenario: Scenario, body: dict[str, object]
) -> None:
    result = await registered.patch(PROFILE, json=CONTACTS | body)
    assert_error(result, 400, "VALIDATION_ERROR")
    assert scenario.store.calls == [
        ("marketplace:rl:identity_profile_update:42", 10, 60)
    ]
    assert (await registered.get(ME)).json() == INITIAL


@pytest.mark.parametrize("field", [TERMS, PRIVACY])
async def test_withdraw_and_renew_independently(
    registered: httpx.AsyncClient, scenario: Scenario, field: str
) -> None:
    assert (await registered.patch(PROFILE, json=CONTACTS)).status_code == 200
    assert (await registered.post(DISCLOSURE, json=GRANT)).status_code == 200
    profile = INITIAL | CONTACTS | {"direct_contact_disclosure": GRANT}
    for version, state in [(None, RENEW), (REGISTRATION[field], CURRENT)]:
        response = await registered.put(LEGAL, json={field: version})
        expected = profile | {field: version, "registration_state": state}
        assert response.status_code == 200 and response.json() == expected
        assert (await registered.get(ME)).json() == expected
    user = scenario.db.committed[TelegramUserId(42)]
    assert len(user.past_terms_acceptances) == int(field == TERMS)
    assert len(user.past_privacy_notice_acknowledgments) == int(field == PRIVACY)


async def test_outdated_records_and_latest_disclosure_without_contacts(
    registered: httpx.AsyncClient, scenario: Scenario
) -> None:
    async with scenario.client(terms="t2") as updated:
        expected = INITIAL | {"registration_state": RENEW}
        assert (await updated.get(ME)).json() == expected
        for event in (GRANT, WITHDRAW):
            result = await updated.post(DISCLOSURE, json=event)
            expected["direct_contact_disclosure"] = event
            assert result.status_code == 200 and result.json() == expected
            assert (await updated.get(ME)).json() == expected
        renewed = await updated.put(LEGAL, json={TERMS: "t2"})
        assert renewed.json() == expected | {TERMS: "t2", "registration_state": CURRENT}
    history = scenario.db.committed[
        TelegramUserId(42)
    ].direct_contact_disclosure_history
    assert [(r.action.name, r.version) for r in history] == [
        ("GRANTED", "v1"),
        ("WITHDRAWN", "v2"),
    ]


@pytest.mark.parametrize(
    "method,path,body,status",
    [
        ("PUT", LEGAL, {}, 422),
        ("PUT", LEGAL, {"claimed_telegram_user_id": 42}, 422),
        ("PUT", LEGAL, {TERMS: None, PRIVACY: " "}, 400),
        ("POST", DISCLOSURE, {"action": "GRANTED"}, 422),
        ("POST", DISCLOSURE, {"version": "v1"}, 422),
        ("POST", DISCLOSURE, GRANT | {"action": "unknown"}, 422),
        ("POST", DISCLOSURE, GRANT | {"version": " "}, 400),
    ],
)
async def test_invalid_consent(
    registered: httpx.AsyncClient, method: str, path: str, body: object, status: int
) -> None:
    assert_error(
        await registered.request(method, path, json=body), status, "VALIDATION_ERROR"
    )
    assert (await registered.get(ME)).json() == INITIAL


@pytest.mark.parametrize("method,path,body", MUTATIONS)
async def test_denial_and_outage_leave_state_unchanged(
    registered: httpx.AsyncClient,
    scenario: Scenario,
    method: str,
    path: str,
    body: object,
) -> None:
    for i in range(10):
        if path == PROFILE:
            result = await registered.patch(PROFILE, json={"display_name": str(i)})
        elif i % 2:
            result = await registered.put(LEGAL, json={TERMS: f"t{i}"})
        else:
            result = await registered.post(DISCLOSURE, json=WITHDRAW)
        assert result.status_code == 200
    action = "identity_profile_update" if path == PROFILE else "identity_consent_update"
    assert scenario.store.calls == [(f"marketplace:rl:{action}:42", 10, 60)] * 10
    before = scenario.db.committed.copy()
    scenario.factory.reset_mock()
    denied = await registered.request(method, path, json=body)
    assert_error(denied, 429, "RATE_LIMITED")
    assert denied.headers["Retry-After"] == "60"
    scenario.store.unavailable = True
    failed = await registered.request(method, path, json=body)
    assert_error(failed, 503, "UNAVAILABLE")
    scenario.factory.assert_not_called()
    assert scenario.db.committed == before


async def test_access_logs_omit_private_values(
    registered: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    logger = "marketplace.http.access"
    private = CONTACTS | {"display_name": "Private Name"}
    with caplog.at_level(logging.INFO, logger=logger):
        assert (await registered.patch(PROFILE, json=private)).status_code == 200
        assert (await registered.get(ME)).status_code == 200
        assert (await registered.put(LEGAL, json={TERMS: None})).status_code == 200
        assert (await registered.post(DISCLOSURE, json=GRANT)).status_code == 200
    records = [r for r in caplog.records if r.name == logger]
    assert [r.__dict__["route"] for r in records] == [PROFILE, ME, LEGAL, DISCLOSURE]
    for value in (*private.values(), TOKEN, "Bearer"):
        assert value not in repr([vars(record) for record in records])
