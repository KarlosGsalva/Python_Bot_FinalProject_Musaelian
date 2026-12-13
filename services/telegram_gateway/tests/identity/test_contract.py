"""Gateway identity v1 contract and service isolation."""

import ast
import asyncio
import subprocess
import sys
from dataclasses import FrozenInstanceError
from pathlib import Path
from uuid import UUID

import pytest

from telegram_gateway.identity.contract import (
    GatewayAdminPermission,
    GatewayContractError,
    GatewayContractErrorCode,
    GatewayEntryResponse,
    GatewayRegistrationRequest,
    GatewayRegistrationState,
    GatewayTelegramActor,
    GatewayUserSummary,
    IdentityGatewayPort,
)

SERVICE = Path(__file__).resolve().parents[2]


def test_imports_with_only_standard_library_and_gateway_source() -> None:
    subprocess.run(
        [
            sys.executable,
            "-E",
            "-B",
            "-S",
            "-c",
            "import telegram_gateway, telegram_gateway.identity.contract",
        ],
        cwd=SERVICE / "src",
        check=True,
    )


@pytest.mark.parametrize("directory", ["src", "tests"])
def test_no_marketplace_imports(directory: str) -> None:
    for path in (SERVICE / directory).rglob("*.py"):
        tree = ast.parse(path.read_bytes(), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Import | ast.ImportFrom):
                continue
            names = [alias.name for alias in node.names]
            if isinstance(node, ast.ImportFrom) and node.module:
                names.append(node.module)
            for name in names:
                assert "marketplace" not in name.split("."), f"{path}:{node.lineno}"


@pytest.mark.parametrize("user_id", [True, 0, -1, 1 << 63, 1.5, "1"])
def test_invalid_actor_id(user_id: int) -> None:
    with pytest.raises(ValueError):
        GatewayTelegramActor(user_id)


def test_actor_normalizes_optional_username() -> None:
    assert GatewayTelegramActor(1).telegram_username is None
    assert GatewayTelegramActor(1, "  ").telegram_username is None
    actor = GatewayTelegramActor(2**63 - 1, " @Test_User1 ")
    assert actor.telegram_username == "Test_User1"


@pytest.mark.parametrize("username", ["@", "@@user", "a b", "usér", "a\nb", 42])
def test_invalid_username(username: str) -> None:
    with pytest.raises(ValueError):
        GatewayTelegramActor(1, username)


@pytest.mark.parametrize(
    ("name", "terms", "privacy"),
    [
        ("  ", "v1", "v2"),
        ("a" * 101, "v1", "v2"),
        ("A\nB", "v1", "v2"),
        ("A\u2028B", "v1", "v2"),
        (None, "v1", "v2"),
        ("Name", " ", "v2"),
        ("Name", "v1", ""),
        ("Name", "v1", 2),
    ],
)
def test_invalid_registration(name: str, terms: str, privacy: str) -> None:
    with pytest.raises(ValueError):
        GatewayRegistrationRequest(name, terms, privacy)


def test_registration_trims_fields() -> None:
    request = GatewayRegistrationRequest(" " + "a" * 100, " v1 ", " v2 ")
    assert request.display_name == "a" * 100
    assert request.accepted_terms_version == "v1"
    assert request.acknowledged_privacy_notice_version == "v2"


def test_contract_data_is_frozen() -> None:
    user = GatewayUserSummary(UUID(int=1), "Name")
    assert isinstance(user.permissions, frozenset)
    assert user.permissions == frozenset()
    assert not user.is_super_moderator
    entry = GatewayEntryResponse(GatewayRegistrationState.REGISTERED_CURRENT, user)
    request = GatewayRegistrationRequest("Name", "v1", "v2")
    for dto, field in (
        (GatewayTelegramActor(1), "telegram_user_id"),
        (user, "permissions"),
        (entry, "state"),
        (request, "display_name"),
    ):
        with pytest.raises(FrozenInstanceError):
            setattr(dto, field, None)


def test_v1_states_and_permissions() -> None:
    assert {state.value for state in GatewayRegistrationState} == {
        "UNREGISTERED",
        "REGISTERED_REQUIRES_LEGAL_RECORDS",
        "REGISTERED_CURRENT",
    }
    assert {permission.value for permission in GatewayAdminPermission} == {
        "MODERATE_LISTINGS",
        "MODERATE_REVIEWS",
        "RESOLVE_DISPUTES",
        "HANDLE_SAFETY_REPORTS",
        "ACCESS_PRIVATE_BOT_FEEDBACK",
        "PERFORM_DISPUTE_FALLBACK",
        "MANAGE_MODERATORS",
    }


@pytest.mark.parametrize(
    "machine_code",
    [
        "VALIDATION_ERROR",
        "UNAUTHORIZED_SERVICE",
        "ACTOR_MISMATCH",
        "LEGAL_RECORDS_REQUIRED",
        "FORBIDDEN",
        "UNREGISTERED",
        "DUPLICATE_REGISTRATION",
        "NOT_FOUND",
        "CONFLICT",
        "RATE_LIMITED",
        "UNAVAILABLE",
        "INVALID_RESPONSE",
    ],
)
def test_error_carries_machine_code_and_optional_correlation(
    machine_code: str,
) -> None:
    code = GatewayContractErrorCode(machine_code)
    assert GatewayContractError(code).correlation_id is None
    error = GatewayContractError(code, correlation_id="request-1")
    assert error.code is code
    assert error.correlation_id == "request-1"
    assert str(error) == code.value == code.name


class FakeIdentity:
    def __init__(self) -> None:
        self.users: dict[int, GatewayUserSummary] = {}

    async def enter(
        self, actor: GatewayTelegramActor, *, correlation_id: str | None = None
    ) -> GatewayEntryResponse:
        user = self.users.get(actor.telegram_user_id)
        if user is None:
            return GatewayEntryResponse(GatewayRegistrationState.UNREGISTERED, None)
        return GatewayEntryResponse(GatewayRegistrationState.REGISTERED_CURRENT, user)

    async def register(
        self,
        actor: GatewayTelegramActor,
        request: GatewayRegistrationRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayUserSummary:
        if actor.telegram_user_id in self.users:
            raise GatewayContractError(
                GatewayContractErrorCode.DUPLICATE_REGISTRATION, correlation_id
            )
        user = GatewayUserSummary(
            UUID(int=actor.telegram_user_id),
            request.display_name,
            actor.telegram_username,
        )
        self.users[actor.telegram_user_id] = user
        return user


def test_identity_port_round_trip() -> None:
    async def exercise(port: IdentityGatewayPort) -> None:
        actor = GatewayTelegramActor(1, "@Test_User")
        request = GatewayRegistrationRequest("Name", "v1", "v2")
        assert await port.enter(actor) == GatewayEntryResponse(
            GatewayRegistrationState.UNREGISTERED, None
        )
        user = await port.register(actor, request)
        assert user == GatewayUserSummary(UUID(int=1), "Name", "Test_User")
        assert await port.enter(actor, correlation_id="return") == GatewayEntryResponse(
            GatewayRegistrationState.REGISTERED_CURRENT, user
        )
        with pytest.raises(GatewayContractError) as caught:
            await port.register(actor, request, correlation_id="retry")
        assert caught.value.code is GatewayContractErrorCode.DUPLICATE_REGISTRATION
        assert caught.value.correlation_id == "retry"

    asyncio.run(exercise(FakeIdentity()))
