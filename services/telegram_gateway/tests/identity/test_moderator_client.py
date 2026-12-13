"""Moderator administration over the authenticated Marketplace wire contract."""

import json
from dataclasses import replace
from uuid import UUID

import httpx
import pytest

from telegram_gateway.identity.application.moderators import (
    ModeratorAdminInteractionService,
)
from telegram_gateway.identity.contract import GatewayAdminPermission as Permission
from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.domain.moderator_navigation import ModeratorAdminScreen
from telegram_gateway.identity.infrastructure.http_client import (
    HttpIdentityGatewayClient,
)
from telegram_gateway.identity.infrastructure.moderator_client import (
    HttpModeratorAdminGatewayClient,
)
from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
from telegram_gateway.identity.moderator_contract import (
    GatewayModeratorAction as Action,
)
from telegram_gateway.identity.moderator_contract import GatewayModeratorChangeRequest

pytestmark = pytest.mark.anyio
SETTINGS = MarketplaceClientSettings(
    "https://moderators.test", "fake-moderator-token", 2
)
TARGET = UUID("a0c69596-ba98-4694-9dc8-101be7611c10")
REASON = "private audit reason"
PERMISSIONS = frozenset({Permission.MODERATE_REVIEWS, Permission.MODERATE_LISTINGS})
NAMES = ["MODERATE_LISTINGS", "MODERATE_REVIEWS"]
GRANT = GatewayModeratorChangeRequest(TARGET, Action.GRANT, PERMISSIONS, REASON)
ACTOR = Actor(123, "operator")
RESULT = {
    "target_user_id": str(TARGET),
    "role": "MODERATOR",
    "is_super_moderator": False,
    "permissions": NAMES,
    "changed": True,
    "changed_permissions": NAMES,
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.parametrize(
    ("action", "suffix"), [(Action.GRANT, "grants"), (Action.REVOKE, "revocations")]
)
async def test_wire_and_navigation_round_trip(action: Action, suffix: str) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/enter"):
            return httpx.Response(
                200,
                json={
                    "state": "REGISTERED_CURRENT",
                    "user": {
                        "user_id": str(UUID(int=1)),
                        "display_name": "Operator",
                        "telegram_username": "operator",
                        "is_super_moderator": True,
                        "permissions": ["MANAGE_MODERATORS"],
                    },
                },
            )
        assert request.method == "POST"
        assert request.url.path == f"/api/v1/identity/moderators/{TARGET}/{suffix}"
        assert json.loads(request.content) == {"permissions": NAMES, "reason": REASON}
        assert request.headers["Authorization"] == f"Bearer {SETTINGS.service_token}"
        assert request.headers["Accept"] == "application/json"
        assert request.headers["X-Actor-Telegram-User-Id"] == "123"
        assert request.headers["X-Actor-Telegram-Username"] == "operator"
        assert request.headers["X-Correlation-Id"] == "trace.42"
        assert request.extensions["timeout"] == dict.fromkeys(
            ("connect", "read", "write", "pool"), 2
        )
        result = (
            RESULT
            if action is Action.GRANT
            else RESULT
            | {
                "target_user_id": TARGET.hex,
                "role": "NONE",
                "permissions": [],
                "changed": False,
                "changed_permissions": [],
            }
        )
        return httpx.Response(200, json=result)

    transport = httpx.MockTransport(respond)
    async with (
        HttpIdentityGatewayClient(SETTINGS, transport=transport) as entry,
        HttpModeratorAdminGatewayClient(SETTINGS, transport=transport) as admin,
    ):
        service = ModeratorAdminInteractionService(entry, admin)
        assert (
            await service.open_menu(ACTOR)
        ).screen is ModeratorAdminScreen.ADMIN_MENU
        view = await service.submit_change(
            ACTOR, replace(GRANT, action=action), correlation_id="trace.42"
        )
        assert view.screen is ModeratorAdminScreen.RESULT
        assert view.result is not None
        assert view.result.target_user_id == TARGET
        assert view.result.changed is (action is Action.GRANT)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={k: v for k, v in RESULT.items() if k != "role"}),
        httpx.Response(200, json=RESULT | {"extra": True}),
        httpx.Response(200, json=RESULT | {"target_user_id": 42}),
        httpx.Response(200, json=RESULT | {"target_user_id": str(TARGET).upper()}),
        httpx.Response(200, json=RESULT | {"target_user_id": "{" + str(TARGET) + "}"}),
        httpx.Response(200, json=RESULT | {"role": "ADMIN"}),
        httpx.Response(200, json=RESULT | {"is_super_moderator": 0}),
        httpx.Response(200, json=RESULT | {"changed": 1}),
        httpx.Response(200, json=RESULT | {"permissions": "MODERATE_LISTINGS"}),
        httpx.Response(200, json=RESULT | {"permissions": ["UNKNOWN"]}),
        httpx.Response(200, json=RESULT | {"permissions": [NAMES[0], NAMES[0]]}),
        httpx.Response(
            200, json=RESULT | {"changed_permissions": [NAMES[1], NAMES[1]]}
        ),
        httpx.Response(200, json=RESULT | {"changed_permissions": []}),
        httpx.Response(200, json=RESULT | {"changed": False}),
        httpx.Response(200, json=RESULT, headers={"Content-Type": "text/plain"}),
        httpx.Response(
            200,
            content=json.dumps(RESULT)[:-1] + ', "changed": true}',
            headers={
                "Content-Type": "application/json",
                "X-Correlation-Id": "provider-trace",
            },
        ),
        httpx.Response(302, headers={"Location": "https://redirect.test"}),
        httpx.Response(307, headers={"Location": "http://[malformed"}),
    ],
)
async def test_invalid_responses(response: httpx.Response) -> None:
    sent = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return response

    async with HttpModeratorAdminGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(GatewayContractError) as error:
            await client.grant_permissions(ACTOR, GRANT, correlation_id="incoming")
        assert error.value.code is Code.INVALID_RESPONSE
        assert error.value.correlation_id == response.headers.get(
            "X-Correlation-Id", "incoming"
        )
    assert len(sent) == 1


@pytest.mark.parametrize(
    ("status", "wire_code", "code"),
    [
        (400, None, Code.VALIDATION_ERROR),
        (401, None, Code.UNAUTHORIZED_SERVICE),
        (403, "ACTOR_MISMATCH", Code.ACTOR_MISMATCH),
        (403, None, Code.FORBIDDEN),
        (404, None, Code.UNREGISTERED),
        (409, None, Code.CONFLICT),
        (422, None, Code.VALIDATION_ERROR),
        (429, None, Code.RATE_LIMITED),
        (500, "INTERNAL_ERROR", Code.UNAVAILABLE),
        (503, None, Code.UNAVAILABLE),
    ],
)
async def test_error_mapping_and_sanitized_logging(
    status: int, wire_code: str | None, code: Code, caplog: pytest.LogCaptureFixture
) -> None:
    private = f"{SETTINGS.base_url}/{TARGET} {REASON} {SETTINGS.service_token}"
    response = httpx.Response(
        status,
        json={
            "error": {
                "code": wire_code,
                "message": private,
                "correlation_id": "provider",
            }
        },
    )
    async with HttpModeratorAdminGatewayClient(
        SETTINGS, transport=httpx.MockTransport(lambda _: response)
    ) as client:
        with pytest.raises(GatewayContractError) as error:
            await client.revoke_permissions(ACTOR, replace(GRANT, action=Action.REVOKE))
    assert error.value.code is code
    assert error.value.correlation_id == "provider"
    assert f"operation=revoke_permissions error_code={code.value}" in caplog.text
    for secret in SETTINGS.base_url, str(TARGET), REASON, SETTINGS.service_token:
        assert secret not in caplog.text


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        ("timeout", Code.UNAVAILABLE),
        ("encoding", Code.VALIDATION_ERROR),
    ],
)
async def test_transport_failure(
    failure: str, code: Code, caplog: pytest.LogCaptureFixture
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert "X-Actor-Telegram-Username" not in request.headers
        trace = request.headers["X-Correlation-Id"]
        assert str(UUID(trace)) == trace
        raise httpx.ReadTimeout(f"{request.url} {REASON}", request=request)

    request = GRANT if failure == "timeout" else replace(GRANT, reason="\ud800")
    async with HttpModeratorAdminGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(GatewayContractError) as error:
            await client.grant_permissions(
                Actor(123), request, correlation_id="unsafe\n"
            )
    assert error.value.code is code
    assert f"operation=grant_permissions error_code={code.value}" in caplog.text
    for secret in SETTINGS.base_url, str(TARGET), REASON, SETTINGS.service_token:
        assert secret not in caplog.text


async def test_action_and_revalidated_contracts_rejected_before_io() -> None:
    def unexpected(_: httpx.Request) -> httpx.Response:
        pytest.fail("Invalid actor or request was sent")

    actor = Actor(123)
    object.__setattr__(actor, "telegram_username", "@noncanonical")
    invalid = replace(GRANT)
    object.__setattr__(invalid, "reason", " ")
    client = HttpModeratorAdminGatewayClient(
        SETTINGS, transport=httpx.MockTransport(unexpected)
    )
    try:
        cases = [
            (client.grant_permissions, actor, GRANT, Code.ACTOR_MISMATCH),
            (client.grant_permissions, ACTOR, invalid, Code.VALIDATION_ERROR),
            (
                client.grant_permissions,
                ACTOR,
                replace(GRANT, action=Action.REVOKE),
                Code.VALIDATION_ERROR,
            ),
            (client.revoke_permissions, ACTOR, GRANT, Code.VALIDATION_ERROR),
        ]
        for method, supplied, request, code in cases:
            with pytest.raises(GatewayContractError) as error:
                await method(supplied, request, correlation_id="invalid-input")
            assert error.value.code is code
            assert error.value.correlation_id == "invalid-input"
    finally:
        await client.aclose()


async def test_client_closes_transport() -> None:
    class Transport(httpx.MockTransport):
        closed = False

        async def aclose(self) -> None:
            self.closed = True

    for use_context in (True, False):
        transport = Transport(lambda _: httpx.Response(200, json=RESULT))
        client = HttpModeratorAdminGatewayClient(SETTINGS, transport=transport)
        if use_context:
            async with client as entered:
                assert entered is client
                assert not transport.closed
        else:
            await client.aclose()
        assert transport.closed
