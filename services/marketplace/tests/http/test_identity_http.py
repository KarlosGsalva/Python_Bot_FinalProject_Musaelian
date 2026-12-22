"""Authenticated Marketplace Identity v1 requests without external infrastructure."""

from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path
from typing import Protocol
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from marketplace.http.app import create_app, create_runtime_app
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application import ports
from marketplace.identity.application.rate_limits import (
    PreventiveRateLimitService,
    RateLimitStore,
)
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.permissions import (
    ALL_ADMIN_PERMISSIONS,
    AdministrativeAccess,
    AdminPermission,
    ProtectedSuperModeratorTargetError,
    SuperModeratorAlreadyExistsError,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import TelegramUserId, UserId

TOKEN = "MARKETPLACE_GATEWAY_SERVICE_TOKEN"
NTF_TOKEN = "MARKETPLACE_NOTIFICATION_SERVICE_TOKEN"
TERMS = "MARKETPLACE_REQUIRED_TERMS_VERSION"
PRIVACY = "MARKETPLACE_REQUIRED_PRIVACY_NOTICE_VERSION"
ENV = {
    TOKEN: "test!~",
    NTF_TOKEN: "ntf!~",
    TERMS: "terms-v1",
    PRIVACY: "privacy-v1",
}
pytestmark = pytest.mark.anyio
ENTER = "/api/v1/identity/enter"
REGISTER = "/api/v1/identity/register"
AUTH = ("Authorization", f"Bearer {ENV[TOKEN]}")
ID = "X-Actor-Telegram-User-Id"
USERNAME = "X-Actor-Telegram-Username"
TRACE = "X-Correlation-Id"
HEADERS = dict([AUTH, (ID, "42"), (TRACE, "trace-1")])
BODY = {
    "display_name": " Ada ",
    "accepted_terms_version": ENV[TERMS],
    "acknowledged_privacy_notice_version": ENV[PRIVACY],
}
USER_ID = UserId(UUID(int=1))
SUMMARY = {
    "user_id": str(USER_ID.value),
    "display_name": "Ada",
    "telegram_username": None,
    "is_super_moderator": False,
    "permissions": [],
}
RUNTIME = ENV | {
    "MARKETPLACE_DATABASE_URL": "postgresql+psycopg://app:dummy@localhost/test",
    "MARKETPLACE_REDIS_URL": "redis://marketplace_rl:dummy@localhost/0",
}
PRIVATE = "secret postgresql://private SELECT * FROM users"


def test_settings_normalize_versions_and_hide_token() -> None:
    settings = MarketplaceHttpSettings.from_env(ENV | {TERMS: " terms-v1 "})
    assert settings.gateway_service_token == ENV[TOKEN]
    assert ENV[TOKEN] not in repr(settings)
    assert settings.required_legal_versions == RequiredLegalVersions(
        "terms-v1", "privacy-v1"
    )


@pytest.mark.parametrize("name", ENV)
@pytest.mark.parametrize("value", [None, "", " \t"])
def test_missing_or_blank_setting(name: str, value: str | None) -> None:
    environ = ENV.copy()
    if value is None:
        del environ[name]
    else:
        environ[name] = value
    with pytest.raises(ValueError) as error:
        MarketplaceHttpSettings.from_env(environ)
    assert str(error.value) == name


@pytest.mark.parametrize("value", [" secret", "secret ", "secret\n", "a\x7f", "sécret"])
def test_invalid_token(value: str) -> None:
    with pytest.raises(ValueError) as error:
        MarketplaceHttpSettings.from_env(ENV | {TOKEN: value})
    assert str(error.value) == TOKEN


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Store(RateLimitStore, Protocol):
    calls: list[tuple[str, int, int]]
    unavailable: bool


class Memory(ports.IdentityUnitOfWork, Protocol):
    committed: dict[TelegramUserId, RegisteredUser]
    committed_administrative_access: dict[UserId, AdministrativeAccess]
    administrative_access_lookups: list[UserId]
    lookups: list[TelegramUserId]


# Importlib test mode leaves the existing test adapters off the import path.
IDENTITY = Path(__file__).parents[1] / "identity"
memory: Callable[[], Memory] = run_path(str(IDENTITY / "in_memory.py"))[
    "InMemoryIdentityUnitOfWork"
]
store_factory: Callable[[Callable[[], datetime]], Store] = run_path(
    str(IDENTITY / "fake_rate_limits.py")
)["InMemoryRateLimitStore"]


class Scenario:
    def __init__(self) -> None:
        self.db = memory()
        self.factory = Mock(return_value=self.db)
        self.ready = AsyncMock()
        now = datetime(2026, 1, 1, tzinfo=UTC)
        self.store = store_factory(lambda: now)
        self.service = IdentityService(
            self.factory,
            user_id_factory=lambda: USER_ID,
            clock=lambda: now,
            rate_limiter=PreventiveRateLimitService(self.store),
        )

    def app(self, environ: dict[str, str] = ENV) -> FastAPI:
        return create_app(
            settings=MarketplaceHttpSettings.from_env(environ),
            identity_service=self.service,
            uow_factory=self.factory,
            readiness_check=self.ready,
        )


@pytest.fixture
def scenario() -> Scenario:
    return Scenario()


def http_client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    )


@pytest.fixture
async def client(scenario: Scenario) -> AsyncIterator[httpx.AsyncClient]:
    async with http_client(scenario.app()) as client:
        yield client


def assert_error(response: httpx.Response, status: int, code: str) -> str:
    assert response.status_code == status
    message = response.json()["error"]["message"]
    assert isinstance(message, str) and message and message.isascii()
    assert response.json() == {
        "error": {
            "code": code,
            "message": message,
            "correlation_id": response.headers[TRACE],
        }
    }
    for unsafe in ("secret", "private", "SELECT", "://", "Traceback", ENV[TOKEN]):
        assert unsafe not in response.text
    return message


@pytest.mark.parametrize("key", RUNTIME)
def test_runtime_requires_all_settings(key: str) -> None:
    with patch("marketplace.http.app.create_database_engine") as engine:
        with pytest.raises(ValueError, match=key):
            create_runtime_app({k: v for k, v in RUNTIME.items() if k != key})
        engine.assert_not_called()


async def test_runtime_lifespan() -> None:
    with (
        patch("marketplace.http.app.create_database_engine") as engine,
        patch("marketplace.http.app.create_redis_client") as redis,
    ):
        engine.return_value.dispose = AsyncMock()
        redis.return_value.aclose = AsyncMock()
        app = create_runtime_app(RUNTIME)
        async with app.router.lifespan_context(app):
            engine.return_value.dispose.assert_not_awaited()
            redis.return_value.aclose.assert_not_awaited()
        redis.return_value.aclose.assert_awaited_once()
        engine.return_value.dispose.assert_awaited_once()


async def test_probes(client: httpx.AsyncClient, scenario: Scenario) -> None:
    health = await client.get("/healthz")
    assert health.status_code == 200 and health.json() == {"status": "ok"}
    assert UUID(health.headers[TRACE]).version == 4
    scenario.ready.assert_not_awaited()
    ready = await client.get("/readyz", headers={TRACE: "a_9.Z-"})
    assert ready.status_code == 200 and ready.json() == {"status": "ready"}
    assert ready.headers[TRACE] == "a_9.Z-"
    scenario.ready.assert_awaited_once()
    scenario.ready.side_effect = RuntimeError(PRIVATE)
    assert (
        assert_error(await client.get("/readyz"), 503, "UNAVAILABLE")
        == "Service not ready"
    )


@pytest.mark.parametrize(
    "path", ["/docs", "/redoc", "/openapi.json", "/api/v1/identity/unknown"]
)
async def test_missing_routes(client: httpx.AsyncClient, path: str) -> None:
    response = await client.get(path, headers=HEADERS)
    assert response.status_code == 404
    assert (
        response.json()["error"]["correlation_id"]
        == response.headers[TRACE]
        == "trace-1"
    )


async def test_method_error(client: httpx.AsyncClient) -> None:
    response = await client.get(ENTER, headers=HEADERS)
    assert_error(response, 405, "VALIDATION_ERROR")
    assert response.headers["allow"] == "POST"


@pytest.mark.parametrize("path", [ENTER, REGISTER, "/api/v1/other"])
@pytest.mark.parametrize(
    "auth",
    [
        [],
        [AUTH, AUTH],
        [("Authorization", "Bearer wrong")],
        [("Authorization", "bearer test!~")],
        [("Authorization", "Bearer  test!~")],
        [("Authorization", "Bearer test!~ ")],
    ],
)
async def test_auth_first(
    client: httpx.AsyncClient,
    scenario: Scenario,
    path: str,
    auth: list[tuple[str, str]],
) -> None:
    response = await client.post(
        path,
        headers=[*auth, (ID, "bad"), ("Content-Type", "application/json")],
        content=b"{",
    )
    assert_error(response, 401, "UNAUTHORIZED_SERVICE")
    assert UUID(response.headers[TRACE]).version == 4
    assert not scenario.store.calls
    scenario.factory.assert_not_called()


async def test_unauthorized_body_is_never_read(client: httpx.AsyncClient) -> None:
    async def stream() -> AsyncIterator[bytes]:
        pytest.fail("Unauthorized request body was read")
        yield b""

    result = await client.post(
        ENTER, content=stream(), headers={b"authorization": b"Bearer \xff"}
    )
    assert_error(result, 401, "UNAUTHORIZED_SERVICE")


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [(ID, "42"), (ID, "42")],
        [(ID, "42"), (USERNAME, "a"), (USERNAME, "a")],
        *[
            [(ID, raw)]
            for raw in ("", "0", "01", "-1", "+1", " 1", "1 ", str(2**63), "1" * 5000)
        ],
        *[[(ID, "42"), (USERNAME, raw)] for raw in ("", "@", "a.b", " a", "a ", "@@a")],
    ],
)
async def test_actor_headers(
    client: httpx.AsyncClient, scenario: Scenario, headers: list[tuple[str, str]]
) -> None:
    result = await client.post(ENTER, headers=[AUTH, *headers], json={})
    assert_error(result, 400, "VALIDATION_ERROR")
    assert not scenario.store.calls
    scenario.factory.assert_not_called()


@pytest.mark.parametrize("value", ["", "a" * 65, "bad id", "unsafe\n", "/", "a" * 64])
async def test_correlation(client: httpx.AsyncClient, value: str) -> None:
    response = await client.post(ENTER, headers={TRACE: value})
    assert_error(response, 401, "UNAUTHORIZED_SERVICE")
    if value == "a" * 64:
        assert response.headers[TRACE] == value
    else:
        assert UUID(response.headers[TRACE]).version == 4


@pytest.mark.parametrize("path,body", [(ENTER, {}), (REGISTER, BODY)])
async def test_mismatch_before_quota(
    client: httpx.AsyncClient, scenario: Scenario, path: str, body: dict[str, str]
) -> None:
    result = await client.post(
        path, headers=HEADERS, json=body | {"claimed_telegram_user_id": 41}
    )
    assert_error(result, 403, "ACTOR_MISMATCH")
    assert not scenario.store.calls
    scenario.factory.assert_not_called()


@pytest.mark.parametrize("path,body", [(ENTER, {}), (REGISTER, BODY)])
@pytest.mark.parametrize(
    "extra",
    [
        {"is_super_moderator": True},
        {"permissions": ["secret"]},
        {"claimed_telegram_user_id": True},
        {"claimed_telegram_user_id": "42"},
    ],
)
async def test_strict_requests(
    client: httpx.AsyncClient,
    scenario: Scenario,
    path: str,
    body: dict[str, str],
    extra: dict[str, object],
) -> None:
    result = await client.post(path, headers=HEADERS, json=body | extra)
    assert_error(result, 422, "VALIDATION_ERROR")
    assert result.headers[TRACE] == "trace-1"
    assert not scenario.store.calls


@pytest.mark.parametrize(
    "path,content",
    [
        (ENTER, b'{"secret":'),
        (ENTER, b"null"),
        (REGISTER, b"{}"),
        (REGISTER, b'{"display_name": "secret"}'),
        (REGISTER, b"[]"),
    ],
)
async def test_invalid_body(
    client: httpx.AsyncClient, path: str, content: bytes
) -> None:
    result = await client.post(
        path, headers=HEADERS | {"Content-Type": "application/json"}, content=content
    )
    assert_error(result, 422, "VALIDATION_ERROR")


async def test_entry_and_username_sync(
    client: httpx.AsyncClient, scenario: Scenario
) -> None:
    headers = HEADERS | {ID: str(2**63 - 1)}
    for body in (None, {}):
        response = await client.post(ENTER, headers=headers, json=body)
        assert response.status_code == 200 and response.headers[TRACE] == "trace-1"
        assert response.json() == {"state": "UNREGISTERED", "user": None}
    result = await client.post(
        REGISTER, headers=headers | {USERNAME: "@first"}, json=BODY
    )
    assert result.status_code == 201 and result.headers[TRACE] == "trace-1"
    assert result.json() == SUMMARY | {"telegram_username": "first"}
    for username in ("new_1", None):
        result = await client.post(
            ENTER,
            headers=headers | ({USERNAME: username} if username else {}),
            json={"claimed_telegram_user_id": 2**63 - 1},
        )
        assert result.json() == {
            "state": "REGISTERED_CURRENT",
            "user": SUMMARY | {"telegram_username": username},
        }
        assert (
            scenario.db.committed[
                TelegramUserId(2**63 - 1)
            ].telegram_identity.telegram_username
            == username
        )
    duplicate = await client.post(REGISTER, headers=headers, json=BODY)
    assert_error(duplicate, 409, "DUPLICATE_REGISTRATION")


async def test_current_grants_only(
    client: httpx.AsyncClient, scenario: Scenario
) -> None:
    assert (await client.post(REGISTER, headers=HEADERS, json=BODY)).status_code == 201
    grants = frozenset(
        {AdminPermission.RESOLVE_DISPUTES, AdminPermission.MODERATE_LISTINGS}
    )
    for access in (
        AdministrativeAccess(USER_ID, permissions=grants),
        AdministrativeAccess(USER_ID, True, ALL_ADMIN_PERMISSIONS),
    ):
        scenario.db.committed_administrative_access[USER_ID] = access
        response = await client.post(ENTER, headers=HEADERS)
        assert response.json() == {
            "state": "REGISTERED_CURRENT",
            "user": SUMMARY
            | {
                "is_super_moderator": access.is_super_moderator,
                "permissions": sorted(p.name for p in access.permissions),
            },
        }
    async with http_client(scenario.app(ENV | {TERMS: "terms-v2"})) as updated:
        response = await updated.post(ENTER, headers=HEADERS)
        assert response.json() == {
            "state": "REGISTERED_REQUIRES_LEGAL_RECORDS",
            "user": None,
        }
    assert scenario.db.administrative_access_lookups == [USER_ID, USER_ID]


@pytest.mark.parametrize(
    "changes,status,code",
    [
        ({"display_name": "  "}, 400, "VALIDATION_ERROR"),
        ({"display_name": 123}, 422, "VALIDATION_ERROR"),
        ({"accepted_terms_version": None}, 403, "LEGAL_RECORDS_REQUIRED"),
        (
            {"acknowledged_privacy_notice_version": "expired"},
            403,
            "LEGAL_RECORDS_REQUIRED",
        ),
    ],
)
async def test_registration_rejected(
    client: httpx.AsyncClient,
    scenario: Scenario,
    changes: dict[str, object],
    status: int,
    code: str,
) -> None:
    response = await client.post(REGISTER, headers=HEADERS, json=BODY | changes)
    assert_error(response, status, code)
    assert not scenario.db.committed


async def test_boundaries_and_outage(
    client: httpx.AsyncClient, scenario: Scenario
) -> None:
    for _ in range(30):
        assert (await client.post(ENTER, headers=HEADERS)).status_code == 200
    for _ in range(5):
        result = await client.post(
            REGISTER, headers=HEADERS, json=BODY | {"display_name": ""}
        )
        assert_error(result, 400, "VALIDATION_ERROR")
    for path, body in [(ENTER, {}), (REGISTER, BODY)]:
        result = await client.post(path, headers=HEADERS, json=body)
        assert_error(result, 429, "RATE_LIMITED")
        assert result.headers["Retry-After"] == "60"
    assert len(scenario.db.lookups) == 35
    scenario.store.unavailable = True
    assert (await client.post(ENTER, headers=HEADERS)).status_code == 200
    result = await client.post(REGISTER, headers=HEADERS, json=BODY)
    assert_error(result, 503, "UNAVAILABLE")
    assert len(scenario.db.lookups) == 36 and not scenario.db.committed


@pytest.mark.parametrize(
    "error,status,code",
    [
        (ports.AuthorizationDeniedError, 403, "FORBIDDEN"),
        (ports.ProfileAccessDeniedError, 403, "FORBIDDEN"),
        (ports.ProtectedReadAccessDeniedError, 403, "FORBIDDEN"),
        (ProtectedSuperModeratorTargetError, 403, "FORBIDDEN"),
        (ports.UnregisteredUserError, 404, "UNREGISTERED"),
        (ports.ConcurrentIdentityUpdateError, 409, "CONFLICT"),
        (SuperModeratorAlreadyExistsError, 409, "CONFLICT"),
        (RuntimeError, 500, "UNAVAILABLE"),
    ],
)
async def test_application_failures(
    client: httpx.AsyncClient,
    scenario: Scenario,
    error: type[Exception],
    status: int,
    code: str,
) -> None:
    scenario.factory.side_effect = error(PRIVATE)
    response = await client.post(ENTER, headers=HEADERS)
    message = assert_error(response, status, code)
    assert response.headers[TRACE] == "trace-1"
    if status == 500:
        assert message == "Internal service error"


@pytest.mark.parametrize(
    "root,path", [("/api/v", ENTER), ("/internal", "/internal" + ENTER)]
)
async def test_auth_with_root_path(scenario: Scenario, root: str, path: str) -> None:
    transport = httpx.ASGITransport(
        app=scenario.app(), root_path=root, raise_app_exceptions=False
    )
    async with httpx.AsyncClient(base_url="http://test", transport=transport) as client:
        response = await client.post(path, headers={ID: "42"}, json={})
        assert_error(response, 401, "UNAUTHORIZED_SERVICE")
        assert not scenario.store.calls
