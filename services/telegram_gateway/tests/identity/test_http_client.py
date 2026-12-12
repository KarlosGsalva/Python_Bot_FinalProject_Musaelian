"""Gateway consumer contract for Identity v1 (S1–S4)."""

import asyncio
import json
from collections.abc import Callable
from dataclasses import FrozenInstanceError
from uuid import UUID

import httpx
import pytest

from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import (
    GatewayAdminPermission,
    GatewayContractError,
    GatewayEntryResponse,
    GatewayRegistrationRequest,
    GatewayTelegramActor,
    GatewayUserSummary,
)
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import GatewayRegistrationState as State
from telegram_gateway.identity.domain.navigation import NavigationScreen
from telegram_gateway.identity.infrastructure.http_client import (
    HttpIdentityGatewayClient,
)
from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings

BASE = "GATEWAY_MARKETPLACE_BASE_URL"
TOKEN = "GATEWAY_MARKETPLACE_SERVICE_TOKEN"
TIMEOUT = "GATEWAY_MARKETPLACE_TIMEOUT_SECONDS"
ENV = {BASE: "https://internal.test:8000///", TOKEN: "!mock-token~"}


def test_settings_are_immutable_and_redacted() -> None:
    settings = MarketplaceClientSettings.from_env(ENV)
    assert settings.base_url == "https://internal.test:8000"
    assert settings.service_token == ENV[TOKEN]
    assert settings.timeout_seconds == 5.0
    assert "internal.test" not in repr(settings)
    assert ENV[TOKEN] not in repr(settings)
    for field in ("base_url", "service_token", "timeout_seconds"):
        with pytest.raises(FrozenInstanceError):
            setattr(settings, field, None)


@pytest.mark.parametrize("timeout", ["0.001", "60"])
def test_explicit_timeout(timeout: str) -> None:
    values = {BASE: "http://[::1]:8080/", TOKEN: ENV[TOKEN], TIMEOUT: timeout}
    assert MarketplaceClientSettings.from_env(values).timeout_seconds == float(timeout)


@pytest.mark.parametrize("timeout", [True, None, "5", float("nan"), 61])
def test_direct_settings_reject_invalid_timeout(timeout: float) -> None:
    with pytest.raises(ValueError) as caught:
        MarketplaceClientSettings(ENV[BASE], ENV[TOKEN], timeout)
    assert caught.value.args == (TIMEOUT,)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        (BASE, None),
        (BASE, ""),
        (BASE, "internal.test"),
        (BASE, "ftp://internal.test"),
        (BASE, "http:///path"),
        (BASE, "https://:80"),
        (BASE, "https://[bad"),
        (BASE, "https://internal.test:65536"),
        (BASE, "https://internal.test:bad"),
        (BASE, "http://user:secret@internal.test"),
        (BASE, "http://@internal.test"),
        (BASE, "https://internal.test?secret"),
        (BASE, "https://internal.test#secret"),
        (BASE, "https://internal.test?"),
        (BASE, "https://internal.test#"),
        (BASE, "https://internal.test/ a"),
        (BASE, "https://internal.test/\n"),
        (BASE, "https://internal.test/\x7f"),
        (TOKEN, None),
        (TOKEN, ""),
        (TOKEN, " "),
        (TOKEN, "a b"),
        (TOKEN, "abc\r\n"),
        (TOKEN, "abc\x7f"),
        (TOKEN, "é"),
        (TIMEOUT, ""),
        (TIMEOUT, "secret"),
        (TIMEOUT, "NaN"),
        (TIMEOUT, "inf"),
        (TIMEOUT, "-inf"),
        (TIMEOUT, "0"),
        (TIMEOUT, "-1"),
        (TIMEOUT, "60.01"),
    ],
)
def test_settings_reject_invalid_values_without_echo(
    key: str, value: str | None
) -> None:
    values = ENV.copy()
    if value is None:
        del values[key]
    else:
        values[key] = value
    with pytest.raises(ValueError) as caught:
        MarketplaceClientSettings.from_env(values)
    assert caught.value.args == (key,)
    assert caught.value.__context__ is None


ACTOR = GatewayTelegramActor(42, "@user_42")
REGISTRATION = GatewayRegistrationRequest("Имя", "t1", "p2")
SUMMARY = GatewayUserSummary(
    UUID(int=1),
    "Имя",
    "user_42",
    False,
    frozenset({GatewayAdminPermission.MODERATE_REVIEWS}),
)
USER: dict[str, object] = {
    "user_id": str(SUMMARY.user_id),
    "display_name": "Имя",
    "telegram_username": "user_42",
    "is_super_moderator": False,
    "permissions": ["MODERATE_REVIEWS"],
}
NEW = {"state": "UNREGISTERED", "user": None}
CURRENT = {"state": "REGISTERED_CURRENT", "user": USER}
TRACE = "Trace_42.a-b"


def make_client(
    handler: Callable[[httpx.Request], httpx.Response],
) -> HttpIdentityGatewayClient:
    settings = MarketplaceClientSettings.from_env({**ENV, TIMEOUT: "2.5"})
    return HttpIdentityGatewayClient(settings, transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    ("state", "user"),
    [
        (State.UNREGISTERED, None),
        (State.REGISTERED_REQUIRES_LEGAL_RECORDS, USER),
        (State.REGISTERED_CURRENT, USER),
    ],
)
def test_enter(state: State, user: dict[str, object] | None) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url == "https://internal.test:8000/api/v1/identity/enter"
        assert request.headers["Authorization"] == f"Bearer {ENV[TOKEN]}"
        assert request.headers["Accept"] == "application/json"
        assert request.headers["X-Actor-Telegram-User-Id"] == "42"
        assert request.headers["X-Actor-Telegram-Username"] == "user_42"
        assert request.headers["X-Correlation-Id"] == TRACE
        assert request.extensions["timeout"]["read"] == 2.5
        assert json.loads(request.content) == {}
        return httpx.Response(200, json={"state": state.value, "user": user})

    async def run() -> GatewayEntryResponse:
        async with make_client(respond) as client:
            return await client.enter(ACTOR, correlation_id=TRACE)

    assert asyncio.run(run()) == GatewayEntryResponse(state, SUMMARY if user else None)


@pytest.mark.parametrize("trace", [None, "", "unsafe id", "a\n", "a" * 65, "é"])
def test_register_omits_username_and_generates_correlation(trace: str | None) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url == "https://internal.test:8000/api/v1/identity/register"
        assert request.headers["Authorization"] == f"Bearer {ENV[TOKEN]}"
        assert request.headers["Accept"] == "application/json"
        assert request.headers["X-Actor-Telegram-User-Id"] == "43"
        assert "X-Actor-Telegram-Username" not in request.headers
        assert UUID(request.headers["X-Correlation-Id"]).version == 4
        assert json.loads(request.content) == {
            "display_name": "Имя",
            "accepted_terms_version": "t1",
            "acknowledged_privacy_notice_version": "p2",
        }
        return httpx.Response(
            201, json={**USER, "telegram_username": None, "permissions": []}
        )

    async def run() -> GatewayUserSummary:
        client = make_client(respond)
        try:
            return await client.register(
                GatewayTelegramActor(43), REGISTRATION, correlation_id=trace
            )
        finally:
            await client.aclose()

    assert asyncio.run(run()) == GatewayUserSummary(SUMMARY.user_id, "Имя")


def test_entry_service_registration_round_trip() -> None:
    replies = iter([(200, NEW), (201, USER), (200, CURRENT), (503, {})])
    traces: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        traces.append(request.headers["X-Correlation-Id"])
        status, body = next(replies)
        return httpx.Response(status, json=body)

    async def run() -> None:
        async with make_client(respond) as client:
            service = EntryInteractionService(client)
            start = await service.handle_start(ACTOR, pending_deep_link="listing_42")
            assert start.screen is NavigationScreen.REGISTRATION_REQUIRED
            menu = await service.submit_registration(
                ACTOR,
                display_name="Имя",
                accepted_terms_version="t1",
                acknowledged_privacy_notice_version="p2",
                pending_deep_link=start.pending_deep_link,
            )
            assert menu.screen is NavigationScreen.MAIN_MENU
            assert menu.resume_deep_link == "listing_42"
            assert menu.user == (await service.handle_start(ACTOR)).user == SUMMARY
            assert (await service.handle_start(ACTOR)).error_code is Code.UNAVAILABLE

    asyncio.run(run())
    assert len(set(traces)) == 4


def test_invalid_local_input_never_reaches_transport() -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("Unexpected HTTP request")

    async def run() -> None:
        async with make_client(unexpected) as client:
            bad_actor = GatewayTelegramActor(123)
            object.__setattr__(bad_actor, "telegram_user_id", True)
            with pytest.raises(GatewayContractError) as actor_error:
                await client.enter(bad_actor, correlation_id=TRACE)
            assert actor_error.value.code is Code.ACTOR_MISMATCH
            assert actor_error.value.correlation_id == TRACE
            bad_request = GatewayRegistrationRequest("Имя", "t1", "p2")
            object.__setattr__(bad_request, "display_name", " ")
            with pytest.raises(GatewayContractError) as input_error:
                await client.register(ACTOR, bad_request)
            assert input_error.value.code is Code.VALIDATION_ERROR

    asyncio.run(run())


def check_failure(
    handler: Callable[[httpx.Request], httpx.Response],
    code: Code,
    *,
    expected_trace: str = TRACE,
    register: bool = False,
) -> None:
    async def run() -> None:
        async with make_client(handler) as client:
            with pytest.raises(GatewayContractError) as caught:
                if register:
                    await client.register(ACTOR, REGISTRATION, correlation_id=TRACE)
                else:
                    await client.enter(ACTOR, correlation_id=TRACE)
        error = caught.value
        assert error.code is code
        assert error.correlation_id == expected_trace
        assert error.args == (code.value,)
        assert error.__cause__ is error.__context__ is None

    asyncio.run(run())


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, Code.VALIDATION_ERROR),
        (401, Code.UNAUTHORIZED_SERVICE),
        (403, Code.FORBIDDEN),
        (404, Code.UNREGISTERED),
        (409, Code.CONFLICT),
        (422, Code.VALIDATION_ERROR),
        (429, Code.RATE_LIMITED),
        (500, Code.UNAVAILABLE),
        (503, Code.UNAVAILABLE),
        (418, Code.INVALID_RESPONSE),
    ],
)
def test_status_fallback(status: int, code: Code) -> None:
    check_failure(
        lambda _: httpx.Response(status, content=b"private diagnostics"), code
    )


@pytest.mark.parametrize(
    ("status", "machine_code", "expected"),
    [
        (403, "ACTOR_MISMATCH", Code.ACTOR_MISMATCH),
        (403, "LEGAL_RECORDS_REQUIRED", Code.LEGAL_RECORDS_REQUIRED),
        (409, "DUPLICATE_REGISTRATION", Code.DUPLICATE_REGISTRATION),
        (409, "INVALID_RESPONSE", Code.CONFLICT),
        (403, "UNKNOWN", Code.FORBIDDEN),
        (401, [], Code.UNAUTHORIZED_SERVICE),
        (200, "DUPLICATE_REGISTRATION", Code.INVALID_RESPONSE),
    ],
)
def test_error_code_and_correlation(
    status: int, machine_code: object, expected: Code
) -> None:
    body = {
        "error": {
            "code": machine_code,
            "message": ENV[TOKEN],
            "correlation_id": "server",
        }
    }
    check_failure(
        lambda _: httpx.Response(
            status, json=body, headers={"X-Correlation-Id": "unsafe id"}
        ),
        expected,
        expected_trace="server",
        register=True,
    )


@pytest.mark.parametrize(
    ("header", "body", "expected"),
    [("first", "second", "first"), ("", "b" * 64, "b" * 64), ("x" * 65, "a\n", TRACE)],
)
def test_safe_response_correlation(header: str, body: str, expected: str) -> None:
    error = {"code": "FORBIDDEN", "message": "denied", "correlation_id": body}
    check_failure(
        lambda _: httpx.Response(
            403, json={"error": error}, headers={"X-Correlation-Id": header}
        ),
        Code.FORBIDDEN,
        expected_trace=expected,
    )


@pytest.mark.parametrize(
    "location", ["https://other.test/", "https://other.test:invalid"]
)
def test_redirect_is_never_followed(location: str) -> None:
    calls: list[str] = []

    def redirect(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(
            302,
            headers={"Location": location, "X-Correlation-Id": "redirect"},
            json={
                "error": {
                    "code": "FORBIDDEN",
                    "message": "denied",
                    "correlation_id": "other",
                }
            },
        )

    check_failure(redirect, Code.INVALID_RESPONSE, expected_trace="redirect")
    assert calls == ["https://internal.test:8000/api/v1/identity/enter"]


@pytest.mark.parametrize(
    "failure", [httpx.ReadTimeout, httpx.ConnectError, httpx.HTTPError]
)
def test_transport_errors_are_sanitized(failure: type[httpx.HTTPError]) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise failure(f"{request.url} {request.headers['Authorization']}")

    check_failure(fail, Code.UNAVAILABLE)


@pytest.mark.parametrize(
    "body",
    [
        [],
        {},
        {"state": "UNREGISTERED"},
        {**NEW, "extra": 1},
        {**NEW, "state": "UNKNOWN"},
        {**NEW, "state": 1},
        {**CURRENT, "user": None},
        {**CURRENT, "user": []},
        {**CURRENT, "user": {"user_id": USER["user_id"]}},
    ],
)
def test_invalid_entry(body: object) -> None:
    check_failure(lambda _: httpx.Response(200, json=body), Code.INVALID_RESPONSE)


@pytest.mark.parametrize(
    "changes",
    [
        {"extra": 1},
        {"user_id": "bad"},
        {"user_id": "0" * 30 + "_0"},
        {"user_id": 1},
        {"display_name": ""},
        {"display_name": " "},
        {"display_name": "x" * 101},
        {"display_name": "line\nbreak"},
        {"display_name": "a\u2028b"},
        {"display_name": "a\x00b"},
        {"display_name": 1},
        {"telegram_username": "@alias"},
        {"telegram_username": ""},
        {"telegram_username": 1},
        {"is_super_moderator": 1},
        {"is_super_moderator": "true"},
        {"permissions": "MODERATE_REVIEWS"},
        {"permissions": [1]},
        {"permissions": ["UNKNOWN"]},
        {"permissions": ["MODERATE_REVIEWS"] * 2},
    ],
)
def test_invalid_user(changes: dict[str, object]) -> None:
    check_failure(
        lambda _: httpx.Response(201, json=USER | changes),
        Code.INVALID_RESPONSE,
        register=True,
    )


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="private"),
        httpx.Response(200, text=json.dumps(NEW)),
        httpx.Response(
            200, content=b"private", headers={"Content-Type": "application/json"}
        ),
        httpx.Response(
            200,
            content=b'{"state":"UNKNOWN","state":"UNREGISTERED","user":null}',
            headers={"Content-Type": "application/json"},
        ),
        httpx.Response(201, json=CURRENT),
        httpx.Response(204),
    ],
)
def test_incompatible_success(response: httpx.Response) -> None:
    check_failure(lambda _: response, Code.INVALID_RESPONSE)


def test_wrong_registration_status() -> None:
    check_failure(
        lambda _: httpx.Response(200, json=USER), Code.INVALID_RESPONSE, register=True
    )


def test_error_code_and_correlation_can_fall_back_independently() -> None:
    check_failure(
        lambda _: httpx.Response(
            409, json={"error": {"code": "DUPLICATE_REGISTRATION"}}
        ),
        Code.DUPLICATE_REGISTRATION,
    )
    check_failure(
        lambda _: httpx.Response(403, json={"error": {"correlation_id": "server"}}),
        Code.FORBIDDEN,
        expected_trace="server",
    )
