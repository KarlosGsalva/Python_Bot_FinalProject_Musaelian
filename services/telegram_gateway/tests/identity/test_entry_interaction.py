"""Role-aware Gateway entry and registration (ID-002, ID-004, ID-005, ID-007)."""

import asyncio
import re
import subprocess
import sys
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from uuid import UUID

import pytest

from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import (
    GatewayAdminPermission as Permission,
)
from telegram_gateway.identity.contract import (
    GatewayContractError,
    GatewayEntryResponse,
    GatewayRegistrationRequest,
    GatewayTelegramActor,
    GatewayUserSummary,
)
from telegram_gateway.identity.contract import (
    GatewayContractErrorCode as ErrorCode,
)
from telegram_gateway.identity.contract import (
    GatewayRegistrationState as State,
)
from telegram_gateway.identity.domain.navigation import (
    EntryNavigationView,
    build_entry_view,
    build_error_view,
    sanitize_deep_link,
)
from telegram_gateway.identity.domain.navigation import (
    NavigationAction as Action,
)
from telegram_gateway.identity.domain.navigation import (
    NavigationScreen as Screen,
)

ACTOR = GatewayTelegramActor(42, "user42")
USER = GatewayUserSummary(UUID(int=1), "<b>Имя</b> [тест](url)")
LINK = "listing_42-A"
ORDINARY = (
    Action.SEARCH_LISTINGS,
    Action.MY_LISTINGS,
    Action.MY_INQUIRIES,
    Action.MY_RENTALS,
    Action.MY_PROFILE,
    Action.VIEW_HELP,
)
ADMIN = {
    Permission.MODERATE_LISTINGS: Action.ADMIN_MODERATE_LISTINGS,
    Permission.MODERATE_REVIEWS: Action.ADMIN_MODERATE_REVIEWS,
    Permission.RESOLVE_DISPUTES: Action.ADMIN_RESOLVE_DISPUTES,
    Permission.HANDLE_SAFETY_REPORTS: Action.ADMIN_HANDLE_SAFETY_REPORTS,
    Permission.ACCESS_PRIVATE_BOT_FEEDBACK: Action.ADMIN_PRIVATE_FEEDBACK,
    Permission.PERFORM_DISPUTE_FALLBACK: Action.ADMIN_DISPUTE_FALLBACK,
    Permission.MANAGE_MODERATORS: Action.ADMIN_MANAGE_MODERATORS,
}


def actions(view: EntryNavigationView) -> tuple[Action, ...]:
    for text in (view.message, *(option.label for option in view.options)):
        assert re.search("[А-Яа-яЁё]", text)
        assert not re.search("[a-zA-Z<>_]", text)
    return tuple(option.action for option in view.options)


def assert_error(view: EntryNavigationView, code: ErrorCode) -> None:
    assert view.screen is Screen.ERROR
    assert view.error_code is code
    assert view.user is view.resume_deep_link is None
    assert actions(view) == (Action.RETRY_ENTRY, Action.VIEW_HELP)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("  ", None),
        ("a", "a"),
        ("  " + LINK + "  ", LINK),
        ("a" * 64, "a" * 64),
        ("a" * 65, None),
        ("first\nsecond", None),
        ("a b", None),
        ("a.b", None),
        ("x/1", None),
        ("ссылка", None),
        ("a\x00", None),
        (42, None),
        (b"abc", None),
    ],
)
def test_deep_link_token(raw: str | None, expected: str | None) -> None:
    assert sanitize_deep_link(raw) == expected


@pytest.mark.parametrize(("permission", "action"), ADMIN.items())
def test_each_permission_exposes_only_its_action(
    permission: Permission, action: Action
) -> None:
    user = replace(USER, permissions=frozenset({permission}))
    view = build_entry_view(
        GatewayEntryResponse(State.REGISTERED_CURRENT, user), pending_deep_link="x/y"
    )
    assert actions(view) == (*ORDINARY, action)
    assert view.pending_deep_link is view.resume_deep_link is None


def test_prerequisites_take_priority_over_an_unexpected_summary() -> None:
    user = replace(USER, permissions=frozenset(Permission))
    view = build_entry_view(
        GatewayEntryResponse(State.UNREGISTERED, user), pending_deep_link="a b"
    )
    assert view.user is view.pending_deep_link is view.resume_deep_link is None
    assert actions(view) == (
        Action.START_REGISTRATION,
        Action.VIEW_TERMS,
        Action.VIEW_PRIVACY_NOTICE,
        Action.VIEW_HELP,
    )


def test_error_view_sanitizes_pending_intent_and_is_immutable() -> None:
    view = build_error_view(ErrorCode.FORBIDDEN, pending_deep_link="x/y")
    assert_error(view, ErrorCode.FORBIDDEN)
    assert view.pending_deep_link is None
    assert isinstance(view.options, tuple)
    for item, field in ((view, "screen"), (view.options[0], "action")):
        with pytest.raises(FrozenInstanceError):
            setattr(item, field, None)


def test_current_without_summary_cannot_resume_or_open_menu() -> None:
    view = build_entry_view(
        GatewayEntryResponse(State.REGISTERED_CURRENT, None),
        pending_deep_link=f" {LINK} ",
    )
    assert_error(view, ErrorCode.INVALID_RESPONSE)
    assert view.pending_deep_link == LINK


def test_registration_state_controls_pending_intent() -> None:
    view = build_entry_view(
        GatewayEntryResponse(State.REGISTERED_REQUIRES_LEGAL_RECORDS, USER),
        pending_deep_link=f" {LINK} ",
    )
    assert view.screen is Screen.LEGAL_UPDATE_REQUIRED
    assert view.pending_deep_link == LINK
    assert view.resume_deep_link is None
    assert actions(view) == (
        Action.UPDATE_LEGAL_RECORDS,
        Action.VIEW_TERMS,
        Action.VIEW_PRIVACY_NOTICE,
        Action.VIEW_HELP,
    )
    current = build_entry_view(
        GatewayEntryResponse(State.REGISTERED_CURRENT, USER),
        pending_deep_link=view.pending_deep_link,
    )
    assert current.screen is Screen.MAIN_MENU
    assert current.resume_deep_link == LINK
    assert current.pending_deep_link is None
    assert actions(current) == ORDINARY


@pytest.mark.parametrize("code", list(ErrorCode))
def test_safe_russian_error_for_each_code(code: ErrorCode) -> None:
    view = build_error_view(code, pending_deep_link=f" {LINK} ")
    assert_error(view, code)
    assert view.pending_deep_link == LINK


class FakeIdentityPort:
    def __init__(self) -> None:
        self.response = GatewayEntryResponse(State.UNREGISTERED, None)
        self.error: ErrorCode | None = None
        self.registered_user = USER
        self.entries: list[tuple[GatewayTelegramActor, str | None]] = []
        self.submissions: list[
            tuple[GatewayTelegramActor, GatewayRegistrationRequest, str | None]
        ] = []

    async def enter(
        self, actor: GatewayTelegramActor, *, correlation_id: str | None = None
    ) -> GatewayEntryResponse:
        self.entries.append((actor, correlation_id))
        if self.error is not None:
            raise GatewayContractError(self.error, correlation_id)
        return self.response

    async def register(
        self,
        actor: GatewayTelegramActor,
        request: GatewayRegistrationRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayUserSummary:
        self.submissions.append((actor, request, correlation_id))
        if self.error is not None:
            raise GatewayContractError(self.error, correlation_id)
        return self.registered_user


@pytest.mark.parametrize(
    ("raw", "pending"), [(None, None), (f" {LINK} ", LINK), ("a/b", None), (7, None)]
)
def test_start_before_registration(raw: str | None, pending: str | None) -> None:
    port = FakeIdentityPort()
    service = EntryInteractionService(port)
    view = asyncio.run(
        service.handle_start(ACTOR, pending_deep_link=raw, correlation_id="start-1")
    )
    assert port.entries == [(ACTOR, "start-1")]
    assert view.screen is Screen.REGISTRATION_REQUIRED
    assert "регистрации" in view.message
    assert "примите условия" in view.message
    assert "подтвердите ознакомление с уведомлением" in view.message
    assert "необязательны" in view.message
    assert view.pending_deep_link == pending
    assert view.resume_deep_link is view.user is view.error_code is None
    assert actions(view) == (
        Action.START_REGISTRATION,
        Action.VIEW_TERMS,
        Action.VIEW_PRIVACY_NOTICE,
        Action.VIEW_HELP,
    )


def test_returning_moderator_needs_current_legal_records() -> None:
    port = FakeIdentityPort()
    user = replace(USER, permissions=frozenset({Permission.MODERATE_REVIEWS}))
    port.response = GatewayEntryResponse(State.REGISTERED_REQUIRES_LEGAL_RECORDS, user)
    service = EntryInteractionService(port)
    view = asyncio.run(service.handle_start(ACTOR, pending_deep_link=LINK))
    assert view.screen is Screen.LEGAL_UPDATE_REQUIRED
    assert "уже зарегистрированы" in view.message
    assert "примите обновлённые условия" in view.message
    assert "подтвердите ознакомление" in view.message
    assert view.pending_deep_link == LINK
    assert view.resume_deep_link is view.user is view.error_code is None
    assert actions(view) == (
        Action.UPDATE_LEGAL_RECORDS,
        Action.VIEW_TERMS,
        Action.VIEW_PRIVACY_NOTICE,
        Action.VIEW_HELP,
    )


@pytest.mark.parametrize(
    ("super_moderator", "permissions", "extra"),
    [
        (False, frozenset(), ()),
        (
            False,
            frozenset({Permission.RESOLVE_DISPUTES, Permission.MODERATE_LISTINGS}),
            (Action.ADMIN_MODERATE_LISTINGS, Action.ADMIN_RESOLVE_DISPUTES),
        ),
        (True, frozenset(Permission), tuple(ADMIN.values())),
        (True, frozenset(), ()),
    ],
)
def test_current_user_menu(
    super_moderator: bool,
    permissions: frozenset[Permission],
    extra: tuple[Action, ...],
) -> None:
    port = FakeIdentityPort()
    user = replace(USER, is_super_moderator=super_moderator, permissions=permissions)
    port.response = GatewayEntryResponse(State.REGISTERED_CURRENT, user)
    service = EntryInteractionService(port)
    view = asyncio.run(service.handle_start(ACTOR, pending_deep_link=f" {LINK} "))
    assert view.screen is Screen.MAIN_MENU
    assert view.user == user
    assert view.resume_deep_link == LINK
    assert view.pending_deep_link is view.error_code is None
    assert actions(view) == (*ORDINARY, *extra)


def test_next_start_reflects_revocation_and_registration_changes() -> None:
    port = FakeIdentityPort()
    service = EntryInteractionService(port)
    moderator = replace(USER, permissions=frozenset({Permission.MODERATE_REVIEWS}))
    port.response = GatewayEntryResponse(State.REGISTERED_CURRENT, moderator)
    first = asyncio.run(service.handle_start(ACTOR, pending_deep_link=LINK))
    assert Action.ADMIN_MODERATE_REVIEWS in actions(first)
    port.response = GatewayEntryResponse(State.REGISTERED_CURRENT, USER)
    second = asyncio.run(service.handle_start(ACTOR))
    assert actions(second) == ORDINARY
    assert second.resume_deep_link is None
    port.response = GatewayEntryResponse(State.REGISTERED_CURRENT, None)
    assert_error(asyncio.run(service.handle_start(ACTOR)), ErrorCode.INVALID_RESPONSE)
    port.response = GatewayEntryResponse(State.REGISTERED_REQUIRES_LEGAL_RECORDS, USER)
    assert (
        asyncio.run(service.handle_start(ACTOR)).screen is Screen.LEGAL_UPDATE_REQUIRED
    )
    assert port.entries == [(ACTOR, None)] * 4


def submit(
    service: EntryInteractionService,
    actor: GatewayTelegramActor = ACTOR,
    name: str = USER.display_name,
    terms: str = "terms-1",
    privacy: str = "privacy-2",
) -> EntryNavigationView:
    return asyncio.run(
        service.submit_registration(
            actor,
            display_name=name,
            accepted_terms_version=terms,
            acknowledged_privacy_notice_version=privacy,
            pending_deep_link=f" {LINK} ",
            correlation_id="register-1",
        )
    )


@pytest.mark.parametrize("summary", [None, "invalid"])
def test_malformed_registration_summary_never_signals_success(
    summary: GatewayUserSummary,
) -> None:
    port = FakeIdentityPort()
    port.registered_user = summary
    view = submit(EntryInteractionService(port))
    assert_error(view, ErrorCode.INVALID_RESPONSE)
    assert view.pending_deep_link == LINK
    assert "Регистрация завершена" not in view.message


def test_registration_without_contacts_resumes_intent_with_plain_greeting() -> None:
    port = FakeIdentityPort()
    view = submit(EntryInteractionService(port), name=f" {USER.display_name} ")
    request = GatewayRegistrationRequest(USER.display_name, "terms-1", "privacy-2")
    assert port.submissions == [(ACTOR, request, "register-1")]
    assert not port.entries
    assert view.screen is Screen.MAIN_MENU
    assert "Регистрация завершена" in view.message
    assert USER.display_name not in view.message
    assert view.resume_deep_link == LINK
    assert view.pending_deep_link is view.error_code is None
    assert view.user == USER
    assert actions(view) == ORDINARY


@pytest.mark.parametrize(
    ("name", "terms", "privacy"),
    [
        (" ", "v1", "v2"),
        ("а" * 101, "v1", "v2"),
        ("а\nб", "v1", "v2"),
        ("Имя", " ", "v2"),
        ("Имя", "v1", ""),
    ],
)
def test_invalid_registration_stays_local(name: str, terms: str, privacy: str) -> None:
    port = FakeIdentityPort()
    view = submit(EntryInteractionService(port), ACTOR, name, terms, privacy)
    assert_error(view, ErrorCode.VALIDATION_ERROR)
    assert "имя" in view.message and "условия" in view.message
    assert view.pending_deep_link == LINK
    assert not port.submissions and not port.entries


@pytest.mark.parametrize("actor", [None, 42, "user42"])
def test_untrusted_actor_never_reaches_port(actor: GatewayTelegramActor) -> None:
    port = FakeIdentityPort()
    service = EntryInteractionService(port)
    assert_error(asyncio.run(service.handle_start(actor)), ErrorCode.ACTOR_MISMATCH)
    assert_error(submit(service, actor), ErrorCode.ACTOR_MISMATCH)
    assert not port.entries and not port.submissions


@pytest.mark.parametrize("code", list(ErrorCode))
def test_contract_errors_keep_only_retry_and_help(code: ErrorCode) -> None:
    port = FakeIdentityPort()
    port.error = code
    service = EntryInteractionService(port)
    start = asyncio.run(
        service.handle_start(ACTOR, pending_deep_link=LINK, correlation_id="entry-1")
    )
    registration = submit(service)
    for view in (start, registration):
        assert_error(view, code)
        assert view.pending_deep_link == LINK
    assert port.entries == [(ACTOR, "entry-1")]
    assert len(port.submissions) == 1


def test_core_imports_without_site_packages() -> None:
    subprocess.run(
        [
            sys.executable,
            "-E",
            "-B",
            "-S",
            "-c",
            "import telegram_gateway.identity.domain.navigation, "
            "telegram_gateway.identity.application.entry",
        ],
        cwd=Path(__file__).resolve().parents[2] / "src",
        check=True,
    )
