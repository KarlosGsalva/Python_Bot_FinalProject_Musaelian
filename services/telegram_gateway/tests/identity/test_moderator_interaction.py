"""Gateway moderator grant and revocation navigation (ID-005, ID-007, ID-010)."""

import asyncio
import re
from dataclasses import FrozenInstanceError
from typing import cast
from uuid import UUID

import pytest

from telegram_gateway.identity.application.moderators import (
    ModeratorAdminInteractionService,
)
from telegram_gateway.identity.contract import (
    GatewayAdminPermission as Permission,
)
from telegram_gateway.identity.contract import (
    GatewayContractError,
    GatewayEntryResponse,
    GatewayTelegramActor,
    GatewayUserSummary,
)
from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.identity.contract import GatewayRegistrationState as State
from telegram_gateway.identity.domain.moderator_navigation import (
    PERMISSION_LABELS,
    ModeratorAdminView,
    build_confirmation_view,
    build_result_view,
)
from telegram_gateway.identity.domain.moderator_navigation import (
    ModeratorAdminAction as Action,
)
from telegram_gateway.identity.domain.moderator_navigation import (
    ModeratorAdminScreen as Screen,
)
from telegram_gateway.identity.moderator_contract import (
    DELEGABLE_GATEWAY_PERMISSIONS,
    GatewayModeratorAccessResult,
    GatewayModeratorAction,
    GatewayModeratorChangeRequest,
    GatewayModeratorRole,
    parse_target_user_id,
)

OWNER = GatewayTelegramActor(1, "owner")
TARGET_ID = UUID("a1b2c3d4-1234-4abc-9012-abcdef123456")
LISTINGS = Permission.MODERATE_LISTINGS
REVIEWS = Permission.MODERATE_REVIEWS
MANAGE = Permission.MANAGE_MODERATORS
FALLBACK = Permission.PERFORM_DISPUTE_FALLBACK
GRANT = GatewayModeratorAction.GRANT
REVOKE = GatewayModeratorAction.REVOKE
REASON = "Назначение на проверку объявлений"


class FakeEntryPort:
    def __init__(self, response: GatewayEntryResponse) -> None:
        self.response = response
        self.error: ErrorCode | None = None
        self.calls: list[tuple[GatewayTelegramActor, str | None]] = []

    async def enter(
        self, actor: GatewayTelegramActor, *, correlation_id: str | None = None
    ) -> GatewayEntryResponse:
        self.calls.append((actor, correlation_id))
        if self.error:
            raise GatewayContractError(self.error, "internal-entry")
        return self.response

    async def register(
        self,
        actor: GatewayTelegramActor,
        request: object,
        *,
        correlation_id: str | None = None,
    ) -> GatewayUserSummary:
        raise AssertionError("Registration should not be called")


class FakeModeratorAdminPort:
    def __init__(self, result: GatewayModeratorAccessResult | None = None) -> None:
        self.result = result or GatewayModeratorAccessResult(
            target_user_id=TARGET_ID,
            role=GatewayModeratorRole.MODERATOR,
            is_super_moderator=False,
            permissions=frozenset({LISTINGS}),
            changed=True,
            changed_permissions=frozenset({LISTINGS}),
        )
        self.error: ErrorCode | None = None
        self.calls: list[
            tuple[str, GatewayTelegramActor, GatewayModeratorChangeRequest, str | None]
        ] = []

    async def grant_permissions(
        self,
        actor: GatewayTelegramActor,
        request: GatewayModeratorChangeRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayModeratorAccessResult:
        self.calls.append(("grant", actor, request, correlation_id))
        if self.error:
            raise GatewayContractError(self.error, "internal-grant")
        return self.result

    async def revoke_permissions(
        self,
        actor: GatewayTelegramActor,
        request: GatewayModeratorChangeRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayModeratorAccessResult:
        self.calls.append(("revoke", actor, request, correlation_id))
        if self.error:
            raise GatewayContractError(self.error, "internal-revoke")
        return self.result


def make_entry(
    *permissions: Permission, state: State = State.REGISTERED_CURRENT
) -> GatewayEntryResponse:
    if state is not State.REGISTERED_CURRENT:
        return GatewayEntryResponse(state, None)
    return GatewayEntryResponse(
        state,
        GatewayUserSummary(
            UUID(int=1),
            "Владелец",
            "owner",
            is_super_moderator=MANAGE in permissions,
            permissions=frozenset(permissions),
        ),
    )


def make_service(
    entry_response: GatewayEntryResponse | None = None,
    admin_result: GatewayModeratorAccessResult | None = None,
) -> tuple[ModeratorAdminInteractionService, FakeEntryPort, FakeModeratorAdminPort]:
    entry = FakeEntryPort(entry_response or make_entry(*Permission))
    admin = FakeModeratorAdminPort(admin_result)
    return ModeratorAdminInteractionService(entry, admin), entry, admin


def actions(view: ModeratorAdminView) -> set[Action]:
    for text in (view.message, *(option.label for option in view.options)):
        assert re.search("[А-Яа-яЁё]", text)
        assert not re.search("[<>]", text)
    return {option.action for option in view.options}


def assert_error(view: ModeratorAdminView, code: ErrorCode) -> None:
    assert view.screen is Screen.ERROR and view.error_code is code
    assert view.draft is None and view.result is None
    assert actions(view) == {Action.RETRY, Action.BACK_TO_MAIN_MENU}


def test_no_supermoderator_transfer_or_non_delegable_actions() -> None:
    assert set(GatewayModeratorAction) == {GRANT, REVOKE}
    assert DELEGABLE_GATEWAY_PERMISSIONS == frozenset(Permission) - {MANAGE, FALLBACK}
    assert set(PERMISSION_LABELS) == set(Permission)
    forbidden = ("super", "transfer", "appoint", "bootstrap", "elevat")
    for member in (*GatewayModeratorAction, *Action):
        lower = f"{member.name} {member.value}".lower()
        assert all(word not in lower for word in forbidden)


@pytest.mark.parametrize(
    "raw",
    [
        str(TARGET_ID),
        f"  {str(TARGET_ID).upper()}  ",
        TARGET_ID.hex,
        TARGET_ID.hex.upper(),
    ],
)
def test_parse_target_user_id_valid(raw: str) -> None:
    assert parse_target_user_id(raw) == TARGET_ID


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "not-a-uuid",
        TARGET_ID.urn,
        f"{{{TARGET_ID}}}",
        f"{TARGET_ID}\n",
        f"{TARGET_ID}\x00",
        123,
        None,
    ],
)
def test_parse_target_user_id_invalid(raw: object) -> None:
    with pytest.raises(ValueError):
        parse_target_user_id(cast(str, raw))


def test_change_request_is_frozen_and_hides_reason() -> None:
    request = GatewayModeratorChangeRequest(
        TARGET_ID, GRANT, frozenset({LISTINGS}), f"  {REASON}  "
    )
    assert request.reason == REASON
    assert REASON not in repr(request)
    assert not hasattr(request, "__dict__")
    for attribute in ("reason", "action"):
        with pytest.raises(FrozenInstanceError):
            setattr(request, attribute, "other")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"target_user_id": str(TARGET_ID)},
        {"action": "GRANT"},
        {"permissions": set()},
        {"permissions": frozenset()},
        {"permissions": {LISTINGS}},
        {"permissions": frozenset({"MODERATE_LISTINGS"})},
        {"permissions": frozenset({MANAGE})},
        {"permissions": frozenset({LISTINGS, FALLBACK})},
        {"reason": ""},
        {"reason": "   "},
        {"reason": "line1\nline2"},
        {"reason": "x" * 501},
        {"reason": 42},
    ],
)
def test_change_request_validation(kwargs: dict[str, object]) -> None:
    base: dict[str, object] = {
        "target_user_id": TARGET_ID,
        "action": GRANT,
        "permissions": frozenset({LISTINGS}),
        "reason": REASON,
    }
    params = base | kwargs
    with pytest.raises(ValueError):
        GatewayModeratorChangeRequest(
            target_user_id=cast(UUID, params["target_user_id"]),
            action=cast(GatewayModeratorAction, params["action"]),
            permissions=cast(frozenset[Permission], params["permissions"]),
            reason=cast(str, params["reason"]),
        )


def test_revoke_request_allows_any_valid_admin_permission() -> None:
    request = GatewayModeratorChangeRequest(
        TARGET_ID, REVOKE, frozenset({LISTINGS, REVIEWS}), "x" * 500
    )
    assert request.action is REVOKE
    assert len(request.reason) == 500


def test_open_menu_for_authorized_manager() -> None:
    service, entry, admin = make_service(make_entry(*Permission))
    view = asyncio.run(service.open_menu(OWNER, correlation_id="cid-1"))
    assert entry.calls == [(OWNER, "cid-1")]
    assert not admin.calls
    assert view.screen is Screen.ADMIN_MENU
    assert actions(view) == {
        Action.START_GRANT,
        Action.START_REVOKE,
        Action.BACK_TO_MAIN_MENU,
    }


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (make_entry(), ErrorCode.FORBIDDEN),
        (make_entry(LISTINGS, REVIEWS), ErrorCode.FORBIDDEN),
        (make_entry(state=State.UNREGISTERED), ErrorCode.UNREGISTERED),
        (
            make_entry(state=State.REGISTERED_REQUIRES_LEGAL_RECORDS),
            ErrorCode.LEGAL_RECORDS_REQUIRED,
        ),
        (
            GatewayEntryResponse(State.REGISTERED_CURRENT, None),
            ErrorCode.INVALID_RESPONSE,
        ),
    ],
)
def test_open_menu_denies_ineligible_actors(
    response: GatewayEntryResponse, expected: ErrorCode
) -> None:
    service, _, admin = make_service(response)
    view = asyncio.run(service.open_menu(OWNER))
    assert_error(view, expected)
    assert not admin.calls


def test_open_menu_rejects_untrusted_actor_and_maps_errors() -> None:
    service, entry, _ = make_service()
    assert_error(
        asyncio.run(service.open_menu(cast(GatewayTelegramActor, "not-an-actor"))),
        ErrorCode.ACTOR_MISMATCH,
    )
    assert not entry.calls
    entry.error = ErrorCode.UNAVAILABLE
    assert_error(asyncio.run(service.open_menu(OWNER)), ErrorCode.UNAVAILABLE)


def test_open_menu_rejects_non_entry_response() -> None:
    service, entry, _ = make_service()
    entry.response = cast(GatewayEntryResponse, None)
    assert_error(asyncio.run(service.open_menu(OWNER)), ErrorCode.INVALID_RESPONSE)


@pytest.mark.parametrize("action", [GRANT, REVOKE])
def test_prepare_change_builds_confirmation_without_port_calls(
    action: GatewayModeratorAction,
) -> None:
    service, entry, admin = make_service()
    view = service.prepare_change(
        action=action,
        raw_target_user_id=f" {TARGET_ID.hex} ",
        permissions=[REVIEWS, LISTINGS],
        reason=f" {REASON} ",
    )
    assert not entry.calls and not admin.calls
    assert view.screen is Screen.CONFIRM_CHANGE
    assert view.draft == GatewayModeratorChangeRequest(
        TARGET_ID, action, frozenset({LISTINGS, REVIEWS}), REASON
    )
    assert actions(view) == {Action.CONFIRM_CHANGE, Action.CANCEL}
    assert PERMISSION_LABELS[LISTINGS] in view.message
    assert PERMISSION_LABELS[REVIEWS] in view.message


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"raw_target_user_id": "invalid"}, "target_user_id"),
        ({"raw_target_user_id": TARGET_ID.urn}, "target_user_id"),
        ({"permissions": []}, "permissions"),
        ({"permissions": "MODERATE_LISTINGS"}, "permissions"),
        ({"permissions": ["MODERATE_LISTINGS"]}, "permissions"),
        ({"permissions": [MANAGE]}, "permissions"),
        ({"permissions": [LISTINGS, FALLBACK]}, "permissions"),
        ({"reason": ""}, "reason"),
        ({"reason": "a\nb"}, "reason"),
        ({"reason": "x" * 501}, "reason"),
    ],
)
def test_prepare_change_input_correction(
    changes: dict[str, object], field: str
) -> None:
    service, entry, admin = make_service()
    base: dict[str, object] = {
        "action": GRANT,
        "raw_target_user_id": str(TARGET_ID),
        "permissions": [LISTINGS],
        "reason": REASON,
    }
    params = base | changes
    view = service.prepare_change(
        action=cast(GatewayModeratorAction, params["action"]),
        raw_target_user_id=cast(str, params["raw_target_user_id"]),
        permissions=cast(list[Permission], params["permissions"]),
        reason=cast(str, params["reason"]),
    )
    assert not entry.calls and not admin.calls
    assert view.screen is Screen.INPUT_CORRECTION
    assert view.invalid_field == field
    assert actions(view) == {Action.CANCEL, Action.BACK_TO_MAIN_MENU}


def test_prepare_change_invalid_action() -> None:
    service, _, _ = make_service()
    view = service.prepare_change(
        action=cast(GatewayModeratorAction, "TRANSFER"),
        raw_target_user_id=str(TARGET_ID),
        permissions=[LISTINGS],
        reason=REASON,
    )
    assert_error(view, ErrorCode.VALIDATION_ERROR)


def test_build_confirmation_rejects_invalid_draft() -> None:
    assert_error(
        build_confirmation_view(cast(GatewayModeratorChangeRequest, "invalid")),
        ErrorCode.VALIDATION_ERROR,
    )


@pytest.mark.parametrize(
    ("action", "method", "role", "perms", "changed", "changed_perms"),
    [
        (
            GRANT,
            "grant",
            GatewayModeratorRole.MODERATOR,
            frozenset({LISTINGS}),
            True,
            frozenset({LISTINGS}),
        ),
        (
            GRANT,
            "grant",
            GatewayModeratorRole.MODERATOR,
            frozenset({LISTINGS}),
            False,
            frozenset(),
        ),
        (
            REVOKE,
            "revoke",
            GatewayModeratorRole.NONE,
            frozenset(),
            True,
            frozenset({LISTINGS}),
        ),
        (
            REVOKE,
            "revoke",
            GatewayModeratorRole.NONE,
            frozenset(),
            False,
            frozenset(),
        ),
    ],
)
def test_submit_change_success_and_noop(
    action: GatewayModeratorAction,
    method: str,
    role: GatewayModeratorRole,
    perms: frozenset[Permission],
    changed: bool,
    changed_perms: frozenset[Permission],
) -> None:
    result = GatewayModeratorAccessResult(
        target_user_id=TARGET_ID,
        role=role,
        is_super_moderator=False,
        permissions=perms,
        changed=changed,
        changed_permissions=changed_perms,
    )
    service, _, admin = make_service(admin_result=result)
    request = GatewayModeratorChangeRequest(
        TARGET_ID, action, frozenset({LISTINGS}), REASON
    )
    view = asyncio.run(service.submit_change(OWNER, request, correlation_id="cid-2"))
    assert admin.calls == [(method, OWNER, request, "cid-2")]
    assert view.screen is Screen.RESULT and view.result is result
    assert actions(view) == {
        Action.START_GRANT,
        Action.START_REVOKE,
        Action.BACK_TO_MAIN_MENU,
    }
    if changed:
        assert "обновлены" in view.message
    else:
        assert "не изменились" in view.message


@pytest.mark.parametrize("code", list(ErrorCode))
def test_submit_change_maps_all_contract_errors(code: ErrorCode) -> None:
    service, _, admin = make_service()
    admin.error = code
    request = GatewayModeratorChangeRequest(
        TARGET_ID, GRANT, frozenset({LISTINGS}), REASON
    )
    view = asyncio.run(service.submit_change(OWNER, request))
    assert_error(view, code)


def test_submit_change_rejects_untrusted_actor_tampered_request_and_bad_result() -> (
    None
):
    service, _, admin = make_service()
    request = GatewayModeratorChangeRequest(
        TARGET_ID, GRANT, frozenset({LISTINGS}), REASON
    )
    assert_error(
        asyncio.run(service.submit_change(cast(GatewayTelegramActor, None), request)),
        ErrorCode.ACTOR_MISMATCH,
    )
    assert_error(
        asyncio.run(
            service.submit_change(OWNER, cast(GatewayModeratorChangeRequest, "bad"))
        ),
        ErrorCode.VALIDATION_ERROR,
    )
    tampered = GatewayModeratorChangeRequest(
        TARGET_ID, GRANT, frozenset({LISTINGS}), REASON
    )
    object.__setattr__(tampered, "permissions", frozenset({MANAGE}))
    assert_error(
        asyncio.run(service.submit_change(OWNER, tampered)), ErrorCode.VALIDATION_ERROR
    )
    assert not admin.calls

    admin.result = cast(GatewayModeratorAccessResult, "invalid")
    assert_error(
        asyncio.run(service.submit_change(OWNER, request)), ErrorCode.INVALID_RESPONSE
    )
    assert_error(
        build_result_view(cast(GatewayModeratorAccessResult, None)),
        ErrorCode.INVALID_RESPONSE,
    )
