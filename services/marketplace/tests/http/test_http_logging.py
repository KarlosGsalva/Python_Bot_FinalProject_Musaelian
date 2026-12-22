"""Marketplace HTTP logging contracts with isolated loggers and ASGI requests."""

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from runpy import run_path
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

import httpx
import pytest

from marketplace.http import logging as http_logging
from marketplace.http.app import create_app, create_runtime_app
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.rate_limits import (
    PreventiveRateLimitService,
    RateLimitBackendError,
)
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.rate_limits import RateLimitDecision
from marketplace.identity.domain.values import UserId

pytestmark = pytest.mark.anyio
LEVEL = "MARKETPLACE_LOG_LEVEL"
ENV = {
    "MARKETPLACE_GATEWAY_SERVICE_TOKEN": "fixture-credential",
    "MARKETPLACE_NOTIFICATION_SERVICE_TOKEN": "fixture-notification-credential",
    "MARKETPLACE_REQUIRED_TERMS_VERSION": "terms-fixture",
    "MARKETPLACE_REQUIRED_PRIVACY_NOTICE_VERSION": "privacy-fixture",
}


ENTER = "/api/v1/identity/enter"
REGISTER = "/api/v1/identity/register"
TRACE = "X-Correlation-Id"
ACCESS = "marketplace.http.access"
HEADERS = {
    "Authorization": "Bearer fixture-credential",
    "X-Actor-Telegram-User-Id": "92736431",
    "X-Actor-Telegram-Username": "private_handle",
    TRACE: "trace_1.A-9",
}
BODY = {
    "display_name": "Private Name",
    "accepted_terms_version": ENV["MARKETPLACE_REQUIRED_TERMS_VERSION"],
    "acknowledged_privacy_notice_version": ENV[
        "MARKETPLACE_REQUIRED_PRIVACY_NOTICE_VERSION"
    ],
}
DATABASE = "postgresql+psycopg://app:private-db@localhost/test"
REDIS = "redis://marketplace_rl:private-redis@localhost/0"


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, logging.INFO),
        ("dEbUg", logging.DEBUG),
        ("INFO", logging.INFO),
        ("warning", logging.WARNING),
        ("Error", logging.ERROR),
        ("CRITICAL", logging.CRITICAL),
    ],
)
def test_level(raw: str | None, expected: int) -> None:
    env = ENV if raw is None else ENV | {LEVEL: raw}
    assert MarketplaceHttpSettings.from_env(env).log_level == expected


@pytest.mark.parametrize("raw", ["", "WARN", "20", "INFO\n", "secret-value"])
def test_invalid_level(raw: str) -> None:
    with pytest.raises(ValueError) as error:
        MarketplaceHttpSettings.from_env(ENV | {LEVEL: raw})
    assert error.value.args == (LEVEL,)


@pytest.fixture(autouse=True)
def isolated_logging(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    logger = logging.getLogger("marketplace")
    previous_level = logger.level
    monkeypatch.setattr(logger, "handlers", [])
    monkeypatch.setattr(logger, "propagate", True)
    monkeypatch.setattr(logging.getLogger("uvicorn.access"), "disabled", False)
    try:
        yield
    finally:
        logger.setLevel(previous_level)
        for handler in logger.handlers:
            handler.close()


@pytest.fixture
def stream() -> StringIO:
    output = StringIO()
    http_logging.configure_http_logging(stream=output)
    return output


def test_reconfigure_and_format(
    stream: StringIO, caplog: pytest.LogCaptureFixture
) -> None:
    logger = http_logging.configure_http_logging(stream=stream)
    assert logger.name == "marketplace"
    logger.info("start%sfinish", "".join(map(chr, [*range(32), 127])))
    (line,) = stream.getvalue().splitlines()
    assert re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ INFO marketplace correlation_id=- startfinish",
        line,
    )
    (record,) = caplog.records
    assert record.__dict__["correlation_id"] == "-"
    utc = datetime.fromtimestamp(record.created, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert line.startswith(utc)


def test_formatter_omits_exception_and_stack(
    stream: StringIO, caplog: pytest.LogCaptureFixture
) -> None:
    try:
        raise RuntimeError("private diagnostic")
    except RuntimeError:
        logging.getLogger("marketplace.http").exception("safe", stack_info=True)
    (line,) = stream.getvalue().splitlines()
    assert line.endswith(" ERROR marketplace.http correlation_id=- safe")
    assert "private diagnostic" not in caplog.text
    assert "Stack (most recent call last)" not in caplog.text


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def factory() -> Mock:
    adapter = Path(__file__).parents[1] / "identity" / "in_memory.py"
    memory = run_path(str(adapter))["InMemoryIdentityUnitOfWork"]
    return Mock(return_value=memory(fail_on_audit_add=True))


@pytest.fixture
def store() -> AsyncMock:
    backend = AsyncMock()
    backend.consume.return_value = RateLimitDecision(True, 5, 4, 0)
    return backend


@pytest.fixture
def ready() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
async def client(
    factory: Mock, store: AsyncMock, ready: AsyncMock
) -> AsyncIterator[httpx.AsyncClient]:
    service = IdentityService(
        factory,
        user_id_factory=lambda: UserId(UUID(int=1)),
        clock=lambda: datetime(2026, 1, 1, tzinfo=UTC),
        rate_limiter=PreventiveRateLimitService(store),
    )
    logger = logging.getLogger("marketplace")
    handlers = logger.handlers.copy()
    app = create_app(
        settings=MarketplaceHttpSettings.from_env(ENV),
        identity_service=service,
        uow_factory=factory,
        readiness_check=ready,
    )
    assert logger.handlers == handlers
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest.mark.parametrize(
    "values",
    [[], ["bad id"], ["unsafe\r\nforged"], ["x" * 65], ["first-id", "last-id"]],
)
async def test_replaced_trace(
    client: httpx.AsyncClient,
    stream: StringIO,
    caplog: pytest.LogCaptureFixture,
    values: list[str],
) -> None:
    seen = set()
    for _ in range(2):
        response = await client.get("/healthz", headers=[(TRACE, v) for v in values])
        trace = response.headers[TRACE]
        assert UUID(trace).version == 4
        seen.add(trace)
        assert caplog.records[-1].__dict__["correlation_id"] == trace
        assert f"correlation_id={trace}" in stream.getvalue()
    assert len(seen) == 2
    for raw in [*values, "unsafe", "forged"]:
        assert raw not in caplog.text + stream.getvalue()


async def test_fail_open_correlation(
    client: httpx.AsyncClient,
    stream: StringIO,
    caplog: pytest.LogCaptureFixture,
    store: AsyncMock,
) -> None:
    store.consume.side_effect = RateLimitBackendError(REDIS)
    response = await client.post(ENTER, headers=HEADERS)
    assert response.status_code == 200
    warning, outcome = caplog.records
    assert warning.name == "marketplace.identity.application.rate_limits"
    assert warning.levelno == logging.WARNING
    assert outcome.name == ACCESS
    for record in (warning, outcome):
        assert (
            record.__dict__["correlation_id"]
            == response.headers[TRACE]
            == HEADERS[TRACE]
        )
    assert stream.getvalue().count(f"correlation_id={HEADERS[TRACE]}") == 2
    assert "private-redis" not in stream.getvalue() + caplog.text
    assert http_logging.current_correlation_id() == "-"


async def test_concurrent_probes_restore_outer_context(
    client: httpx.AsyncClient, stream: StringIO, caplog: pytest.LogCaptureFixture
) -> None:
    token = http_logging.bind_correlation_id("outer")
    try:
        await asyncio.gather(
            client.get("/healthz", headers={TRACE: "live"}),
            client.get("/readyz", headers={TRACE: "ready"}),
        )
        assert http_logging.current_correlation_id() == "outer"
        await client.get("/healthz", headers={TRACE: "single"})
        assert http_logging.current_correlation_id() == "outer"
    finally:
        http_logging.reset_correlation_id(token)
    assert {
        r.__dict__["correlation_id"]: r.__dict__["route"] for r in caplog.records
    } == {"live": "/healthz", "ready": "/readyz", "single": "/healthz"}


def test_request_correlation_id_outside_request() -> None:
    assert http_logging.request_correlation_id() is None
    assert http_logging.current_correlation_id() == "-"


async def test_request_correlation_id_isolated_in_overlapping_requests(
    client: httpx.AsyncClient, ready: AsyncMock
) -> None:
    entered: list[str | None] = []
    both_entered = asyncio.Event()

    async def observe_context() -> None:
        trace = http_logging.request_correlation_id()
        entered.append(trace)
        if len(entered) == 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=5)
        assert http_logging.request_correlation_id() == trace
        assert http_logging.current_correlation_id() == trace

    ready.side_effect = observe_context
    traces = ("-", "req.concurrent-2")
    responses = await asyncio.gather(
        *(client.get("/readyz", headers={TRACE: trace}) for trace in traces)
    )
    assert [response.status_code for response in responses] == [200, 200]
    assert [response.headers[TRACE] for response in responses] == list(traces)
    assert set(entered) == set(traces)
    assert http_logging.request_correlation_id() is None


@pytest.mark.parametrize("headers", [{}, {TRACE: "bad header with spaces"}])
async def test_request_correlation_id_uses_generated_trace(
    client: httpx.AsyncClient, ready: AsyncMock, headers: dict[str, str]
) -> None:
    observed: list[str | None] = []

    async def observe_context() -> None:
        observed.append(http_logging.request_correlation_id())

    ready.side_effect = observe_context
    responses = [await client.get("/readyz", headers=headers) for _ in range(2)]
    assert [response.status_code for response in responses] == [200, 200]
    traces = [response.headers[TRACE] for response in responses]
    assert observed == traces
    assert all(UUID(trace).version == 4 for trace in traces)
    assert traces[0] != traces[1]
    assert http_logging.request_correlation_id() is None


async def test_unknown_method_is_not_reflected(
    client: httpx.AsyncClient, stream: StringIO, caplog: pytest.LogCaptureFixture
) -> None:
    response = await client.request("PRIVATE-VERB", "/healthz")
    assert response.status_code == 405
    assert "method=OTHER" in stream.getvalue()
    assert "PRIVATE-VERB" not in caplog.text + stream.getvalue()


def configure_backends(
    case: str, store: AsyncMock, ready: AsyncMock, factory: Mock
) -> None:
    if case == "quota":
        store.consume.return_value = RateLimitDecision(False, 5, 0, 60)
    if case == "closed":
        store.consume.side_effect = RateLimitBackendError(REDIS)
    if case == "readiness":
        ready.side_effect = ConnectionError(DATABASE)
    if case == "unexpected":
        factory.side_effect = RuntimeError("SELECT private_data Bearer sql-token")


@pytest.fixture
async def outcome_request(
    client: httpx.AsyncClient,
    stream: StringIO,
    caplog: pytest.LogCaptureFixture,
    factory: Mock,
    store: AsyncMock,
    ready: AsyncMock,
    case: str,
) -> httpx.Request:
    headers = HEADERS.copy()
    body = BODY.copy()
    method = "GET" if case in {"method", "readiness"} else "POST"
    path = {
        "enter": ENTER,
        "missing": "/api/v1/secret-path",
        "readiness": "/readyz",
    }.get(case, REGISTER)
    if case == "auth":
        headers["Authorization"] = "Bearer rejected-credential"
    if case == "invalid":
        headers["X-Actor-Telegram-User-Id"] = "invalid-actor"
    if case == "duplicate":
        assert (
            await client.post(REGISTER, headers=headers, json=body)
        ).status_code == 201
        stream.seek(0)
        stream.truncate()
        caplog.clear()
    configure_backends(case, store, ready, factory)
    payload = {
        "enter": {},
        "mismatch": body | {"claimed_telegram_user_id": 823456789},
        "schema": body | {"email": "private@example.test", "phone": "+1234567890"},
    }.get(case, body)
    return client.build_request(
        method, path + "?token=secret", headers=headers, json=payload
    )


@pytest.mark.parametrize(
    "case,status,code,level,failure",
    [
        ("enter", 200, "none", logging.INFO, None),
        ("register", 201, "none", logging.INFO, None),
        ("invalid", 400, "VALIDATION_ERROR", logging.INFO, None),
        ("auth", 401, "UNAUTHORIZED_SERVICE", logging.WARNING, None),
        ("mismatch", 403, "ACTOR_MISMATCH", logging.WARNING, None),
        ("missing", 404, "VALIDATION_ERROR", logging.INFO, None),
        ("method", 405, "VALIDATION_ERROR", logging.INFO, None),
        ("duplicate", 409, "DUPLICATE_REGISTRATION", logging.INFO, None),
        ("schema", 422, "VALIDATION_ERROR", logging.INFO, None),
        ("quota", 429, "RATE_LIMITED", logging.WARNING, None),
        ("unexpected", 500, "UNAVAILABLE", logging.ERROR, "RuntimeError"),
        ("readiness", 503, "UNAVAILABLE", logging.WARNING, "ConnectionError"),
        ("closed", 503, "UNAVAILABLE", logging.WARNING, "RateLimiterUnavailableError"),
    ],
)
async def test_safe_outcome(
    client: httpx.AsyncClient,
    outcome_request: httpx.Request,
    stream: StringIO,
    caplog: pytest.LogCaptureFixture,
    case: str,
    status: int,
    code: str,
    level: int,
    failure: str | None,
) -> None:
    response = await client.send(outcome_request)
    assert response.status_code == status
    (record,) = caplog.records
    (line,) = stream.getvalue().splitlines()
    assert record.name == ACCESS and record.levelno == level
    assert (
        record.__dict__["correlation_id"] == response.headers[TRACE] == HEADERS[TRACE]
    )
    assert record.exc_info is None and record.stack_info is None
    assert http_logging.current_correlation_id() == "-"
    route = "unmatched" if case in {"auth", "missing"} else response.request.url.path
    caller = "anonymous" if case in {"auth", "readiness"} else "telegram_gateway"
    fields = dict(
        method=response.request.method,
        route=route,
        status_code=status,
        caller=caller,
        error_code=code,
    )
    if failure:
        fields["failure_type"] = failure
    else:
        assert "failure_type" not in line
    for key, value in fields.items():
        assert record.__dict__[key] == value
        assert f"{key}={value}" in line
    assert record.__dict__["duration_ms"] >= 0
    assert "duration_ms=" in line
    assert_sanitized(line + caplog.text + repr(record.__dict__))


def assert_sanitized(output: str) -> None:
    for unsafe in (
        "Bearer",
        "credential",
        "92736431",
        "private_handle",
        "invalid-actor",
        "Private Name",
        "terms-fixture",
        "privacy-fixture",
        "823456789",
        "private@example.test",
        "+1234567890",
        "token=secret",
        "secret-path",
        "://",
        "private-db",
        "private-redis",
        "SELECT",
        "sql-token",
        "Traceback",
    ):
        assert unsafe not in output


async def test_runtime_configures_logging_without_audit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = ENV | {
        LEVEL: "wArNiNg",
        "MARKETPLACE_DATABASE_URL": DATABASE,
        "MARKETPLACE_REDIS_URL": REDIS,
    }
    with patch(
        "marketplace.identity.infrastructure.tables.permission_audit_records"
    ) as audit:
        app = create_runtime_app(env)
        assert logging.getLogger("marketplace").level == logging.WARNING
        assert logging.getLogger("uvicorn.access").disabled
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            assert (await client.get("/healthz")).status_code == 200
            assert (await client.post(ENTER)).status_code == 401
        assert not audit.mock_calls
    (record,) = caplog.records
    assert record.name == ACCESS and record.levelno == logging.WARNING
