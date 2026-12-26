"""Role-aware Gateway entry and registration (ID-002, ID-004, ID-005, ID-007)."""

import asyncio
import re
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from typing import cast
from uuid import UUID, SafeUUID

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
    is_valid_user_summary,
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


class _StrSubclass(str):
    pass


class _SpoofedInt(int):
    pass


class _RaisingUuidSubclass(UUID):
    @property
    def int(self) -> object:
        raise AssertionError("UUID subclass .int must not be read")

    @property
    def is_safe(self) -> object:
        raise AssertionError("UUID subclass .is_safe must not be read")


class _RaisingEntryResponseSubclass(GatewayEntryResponse):
    @property
    def state(self) -> State:
        raise AssertionError("EntryResponse subclass .state must not be read")

    @property
    def user(self) -> GatewayUserSummary | None:
        raise AssertionError("EntryResponse subclass .user must not be read")


class _RaisingUserSummarySubclass(GatewayUserSummary):
    @property
    def user_id(self) -> UUID:
        raise AssertionError("UserSummary subclass .user_id must not be read")

    @property
    def display_name(self) -> str:
        raise AssertionError("UserSummary subclass .display_name must not be read")

    @property
    def telegram_username(self) -> str | None:
        raise AssertionError("UserSummary subclass .telegram_username must not be read")

    @property
    def is_super_moderator(self) -> bool:
        raise AssertionError(
            "UserSummary subclass .is_super_moderator must not be read"
        )

    @property
    def permissions(self) -> frozenset[Permission]:
        raise AssertionError("UserSummary subclass .permissions must not be read")


class _PermissionsProbe:
    def __init__(self) -> None:
        self.checks = 0

    def __contains__(self, item: object) -> bool:
        self.checks += 1
        return True

    def __iter__(self) -> Iterator[Permission]:
        self.checks += 1
        return iter(())


class _FrozensetProbe(frozenset[Permission]):
    checks: int

    def __new__(cls, items: tuple[Permission, ...]) -> _FrozensetProbe:
        obj = super().__new__(cls, items)
        obj.checks = 0
        return obj

    def __contains__(self, item: object) -> bool:
        self.checks += 1
        return super().__contains__(item)

    def __iter__(self) -> Iterator[Permission]:
        self.checks += 1
        return super().__iter__()


class _EqProbe:
    def __init__(self) -> None:
        self.checks = 0

    def __hash__(self) -> int:
        return hash(Permission.MODERATE_LISTINGS)

    def __eq__(self, other: object) -> bool:
        self.checks += 1
        return False


def _summary_missing_slot(missing: str) -> GatewayUserSummary:
    summary = object.__new__(GatewayUserSummary)
    defaults: dict[str, object] = {
        "user_id": UUID(int=1),
        "display_name": "Анна",
        "telegram_username": None,
        "is_super_moderator": False,
        "permissions": frozenset(),
    }
    for name, value in defaults.items():
        if name != missing:
            object.__setattr__(summary, name, value)
    return summary


def _response_missing_slot(
    *, state: State | None = None, user: object = None, set_state: bool, set_user: bool
) -> GatewayEntryResponse:
    response = object.__new__(GatewayEntryResponse)
    if set_state:
        object.__setattr__(response, "state", state)
    if set_user:
        object.__setattr__(response, "user", user)
    return response


def test_is_valid_user_summary_accepts_legitimate_defaults_and_rejects_missing_slots() -> (
    None
):
    legitimate_minimal = GatewayUserSummary(
        UUID(int=1),
        "Анна Смирнова",
        telegram_username=None,
        is_super_moderator=False,
        permissions=frozenset(),
    )
    legitimate_admin = GatewayUserSummary(
        UUID(int=2),
        "<b>Модератор</b>",
        telegram_username="mod_user_1",
        is_super_moderator=True,
        permissions=frozenset(Permission),
    )
    assert is_valid_user_summary(legitimate_minimal) is True
    assert is_valid_user_summary(legitimate_admin) is True

    # Each missing slot fails closed, distinguishing missing slots from legitimate None/False/frozenset().
    assert is_valid_user_summary(object.__new__(GatewayUserSummary)) is False
    for slot in (
        "user_id",
        "display_name",
        "telegram_username",
        "is_super_moderator",
        "permissions",
    ):
        assert is_valid_user_summary(_summary_missing_slot(slot)) is False

    partial_uuid_no_safe = object.__new__(UUID)
    object.__setattr__(partial_uuid_no_safe, "int", 1)
    bad_uuid_int = object.__new__(UUID)
    object.__setattr__(bad_uuid_int, "int", _SpoofedInt(1))
    object.__setattr__(bad_uuid_int, "is_safe", SafeUUID.unknown)
    out_of_range_uuid = object.__new__(UUID)
    object.__setattr__(out_of_range_uuid, "int", -1)
    object.__setattr__(out_of_range_uuid, "is_safe", SafeUUID.unknown)
    bad_uuid_safe = object.__new__(UUID)
    object.__setattr__(bad_uuid_safe, "int", 1)
    object.__setattr__(bad_uuid_safe, "is_safe", "unknown")

    for bad_user in (
        None,
        "invalid",
        object.__new__(_RaisingUserSummarySubclass),
        replace(USER, user_id=object.__new__(UUID)),
        replace(USER, user_id=partial_uuid_no_safe),
        replace(USER, user_id=bad_uuid_int),
        replace(USER, user_id=out_of_range_uuid),
        replace(USER, user_id=bad_uuid_safe),
        replace(USER, user_id=object.__new__(_RaisingUuidSubclass)),
        replace(USER, display_name="   "),
        replace(USER, display_name="А" * 101),
        replace(USER, display_name="А\nБ"),
        replace(USER, display_name="А\ud800Б"),
        replace(USER, display_name=_StrSubclass("Анна")),
        replace(USER, telegram_username=""),
        replace(USER, telegram_username="@user"),
        replace(USER, telegram_username="bad user"),
        replace(USER, telegram_username=_StrSubclass("user42")),
        replace(USER, is_super_moderator=cast(bool, 1)),
        replace(USER, is_super_moderator=cast(bool, None)),
        replace(USER, permissions=cast(frozenset[Permission], None)),
        replace(USER, permissions=cast(frozenset[Permission], 42)),
        replace(USER, permissions=cast(frozenset[Permission], set())),
        replace(
            USER,
            permissions=cast(frozenset[Permission], [Permission.MODERATE_LISTINGS]),
        ),
        replace(
            USER,
            permissions=cast(frozenset[Permission], frozenset({"MODERATE_LISTINGS"})),
        ),
        replace(
            USER,
            permissions=cast(
                frozenset[Permission],
                frozenset({Permission.MODERATE_LISTINGS, None}),
            ),
        ),
    ):
        assert is_valid_user_summary(bad_user) is False


def test_malformed_permissions_never_consumed_by_navigation_or_entry_service() -> None:
    raw_probe = _PermissionsProbe()
    frozenset_probe = _FrozensetProbe((Permission.MODERATE_LISTINGS,))
    eq_probe = _EqProbe()
    cases: list[
        tuple[GatewayUserSummary, _PermissionsProbe | _FrozensetProbe | _EqProbe]
    ] = [
        (replace(USER, permissions=cast(frozenset[Permission], raw_probe)), raw_probe),
        (
            replace(USER, permissions=cast(frozenset[Permission], frozenset_probe)),
            frozenset_probe,
        ),
        (
            replace(
                USER, permissions=cast(frozenset[Permission], frozenset({eq_probe}))
            ),
            eq_probe,
        ),
    ]
    for bad_user, probe in cases:
        direct = build_entry_view(
            GatewayEntryResponse(State.REGISTERED_CURRENT, bad_user),
            pending_deep_link=LINK,
        )
        port = FakeIdentityPort()
        port.response = GatewayEntryResponse(State.REGISTERED_CURRENT, bad_user)
        port.registered_user = bad_user
        service = EntryInteractionService(port)
        started = asyncio.run(service.handle_start(ACTOR, pending_deep_link=LINK))
        registered = submit(service)
        for view in (direct, started, registered):
            assert_error(view, ErrorCode.INVALID_RESPONSE)
            assert view.pending_deep_link == LINK
            assert "Регистрация завершена" not in view.message
        assert probe.checks == 0


@pytest.mark.parametrize(
    "bad_summary",
    [
        _summary_missing_slot("permissions"),
        _summary_missing_slot("user_id"),
        _summary_missing_slot("display_name"),
        _summary_missing_slot("telegram_username"),
        _summary_missing_slot("is_super_moderator"),
        object.__new__(GatewayUserSummary),
        object.__new__(_RaisingUserSummarySubclass),
        replace(USER, permissions=cast(frozenset[Permission], None)),
        replace(USER, permissions=cast(frozenset[Permission], 42)),
    ],
)
def test_malformed_current_user_slots_and_permissions_fail_closed_in_entry_service(
    bad_summary: GatewayUserSummary,
) -> None:
    port = FakeIdentityPort()
    port.response = GatewayEntryResponse(State.REGISTERED_CURRENT, bad_summary)
    port.registered_user = bad_summary
    service = EntryInteractionService(port)

    for view in (
        build_entry_view(port.response, pending_deep_link=LINK),
        asyncio.run(service.handle_start(ACTOR, pending_deep_link=LINK)),
        submit(service),
    ):
        assert_error(view, ErrorCode.INVALID_RESPONSE)
        assert view.pending_deep_link == LINK
        assert "Регистрация завершена" not in view.message


def test_malformed_entry_responses_and_missing_slots_distinguished_from_none() -> None:
    # Legitimate None user on prerequisite states still succeeds.
    assert (
        build_entry_view(GatewayEntryResponse(State.UNREGISTERED, None)).screen
        is Screen.REGISTRATION_REQUIRED
    )
    assert (
        build_entry_view(
            GatewayEntryResponse(State.REGISTERED_REQUIRES_LEGAL_RECORDS, None)
        ).screen
        is Screen.LEGAL_UPDATE_REQUIRED
    )

    bad_responses: list[object] = [
        None,
        "bad-response",
        object.__new__(GatewayEntryResponse),
        object.__new__(_RaisingEntryResponseSubclass),
        _response_missing_slot(
            state=State.UNREGISTERED, set_state=True, set_user=False
        ),
        _response_missing_slot(
            state=State.REGISTERED_REQUIRES_LEGAL_RECORDS,
            set_state=True,
            set_user=False,
        ),
        _response_missing_slot(
            state=State.REGISTERED_CURRENT, set_state=True, set_user=False
        ),
        _response_missing_slot(user=None, set_state=False, set_user=True),
        _response_missing_slot(user=USER, set_state=False, set_user=True),
        GatewayEntryResponse(cast(State, None), None),
        GatewayEntryResponse(cast(State, "REGISTERED_CURRENT"), USER),
    ]
    for bad_response in bad_responses:
        port = FakeIdentityPort()
        port.response = cast(GatewayEntryResponse, bad_response)
        service = EntryInteractionService(port)
        for view in (
            build_entry_view(
                cast(GatewayEntryResponse, bad_response), pending_deep_link=LINK
            ),
            asyncio.run(service.handle_start(ACTOR, pending_deep_link=LINK)),
        ):
            assert_error(view, ErrorCode.INVALID_RESPONSE)
            assert view.pending_deep_link == LINK


def test_build_error_view_maps_non_error_code_and_rejects_str_subclass_link() -> None:
    assert sanitize_deep_link(_StrSubclass(LINK)) is None
    for bad_code in (None, "FORBIDDEN", 42):
        view = build_error_view(cast(ErrorCode, bad_code), pending_deep_link=LINK)
        assert_error(view, ErrorCode.INVALID_RESPONSE)
        assert view.pending_deep_link == LINK
