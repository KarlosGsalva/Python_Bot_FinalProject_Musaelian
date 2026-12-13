"""Gateway profile and consent interactions (ID-002, ID-003, ID-004, ID-006)."""

import asyncio
import re
from dataclasses import FrozenInstanceError, replace
from uuid import UUID

import pytest

from telegram_gateway.identity.application.profile import ProfileInteractionService
from telegram_gateway.identity.contract import (
    GatewayContractError,
    GatewayTelegramActor,
)
from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.identity.contract import GatewayRegistrationState as State
from telegram_gateway.identity.domain.profile_navigation import ProfileAction as Action
from telegram_gateway.identity.domain.profile_navigation import ProfileScreen as Screen
from telegram_gateway.identity.domain.profile_navigation import (
    ProfileView,
    build_profile_view,
)
from telegram_gateway.identity.profile_contract import (
    GATEWAY_UNSET,
    GatewayDirectContactDisclosure,
    GatewayDisclosureAction,
    GatewayDisclosureRequest,
    GatewayLegalRecordsUpdateRequest,
    GatewayProfile,
    GatewayProfileUpdateRequest,
)

PROFILE = GatewayProfile(
    UUID(int=1),
    "Анна",
    accepted_terms_version="t1",
    acknowledged_privacy_notice_version="p1",
)
PHONE = "+1234567"
EMAIL = "User+test@example.org"
ACTOR = GatewayTelegramActor(42, "user42")
GRANTED = GatewayDisclosureAction.GRANTED
WITHDRAWN = GatewayDisclosureAction.WITHDRAWN
GRANT = Action.GRANT_DIRECT_CONTACT_DISCLOSURE
WITHDRAW = Action.WITHDRAW_DIRECT_CONTACT_DISCLOSURE
REQUIRED = State.REGISTERED_REQUIRES_LEGAL_RECORDS
type Request = (
    GatewayProfileUpdateRequest
    | GatewayLegalRecordsUpdateRequest
    | GatewayDisclosureRequest
)


def test_patch_distinguishes_omission_from_clearing_and_hides_contacts() -> None:
    patch = GatewayProfileUpdateRequest(phone=None)
    assert patch.display_name is patch.email is GATEWAY_UNSET
    assert patch.phone is None
    contact = GatewayProfileUpdateRequest(
        "  Анна  ", "+1 (234) 56-7", " User+test@EXAMPLE.Org "
    )
    assert contact == GatewayProfileUpdateRequest("Анна", PHONE, EMAIL)
    for record in (contact, replace(PROFILE, phone=PHONE, email=EMAIL)):
        assert PHONE not in repr(record) and EMAIL not in repr(record)
        assert not hasattr(record, "__dict__")
        for attribute in ("phone", "email"):
            with pytest.raises(FrozenInstanceError):
                setattr(record, attribute, None)


def test_profile_field_limits() -> None:
    name = "я" * 100
    email = "A" * 64 + "@" + "a" * 63 + "." + "b" * 61 + "." + "c" * 63
    assert len(email) == 254
    patch = GatewayProfileUpdateRequest(f" {name} ", "+1 234 567 890 123 45", email)
    assert (patch.display_name, patch.phone, patch.email) == (
        name,
        "+123456789012345",
        email,
    )
    with pytest.raises(ValueError):
        GatewayProfileUpdateRequest(email=email.replace("b.", "bb."))


@pytest.mark.parametrize("action", ["GRANTED", None, True])
def test_invalid_disclosure_action(action: GatewayDisclosureAction) -> None:
    with pytest.raises(ValueError):
        GatewayDisclosureRequest(action, "v1")


def test_legal_record_omissions_and_explicit_withdrawals() -> None:
    with pytest.raises(ValueError):
        GatewayLegalRecordsUpdateRequest()
    patch = GatewayLegalRecordsUpdateRequest(acknowledged_privacy_notice_version=None)
    assert patch.accepted_terms_version is GATEWAY_UNSET
    assert patch.acknowledged_privacy_notice_version is None
    assert GatewayLegalRecordsUpdateRequest(
        " t1 ", " p1 "
    ) == GatewayLegalRecordsUpdateRequest("t1", "p1")
    assert (
        GatewayDisclosureRequest(GatewayDisclosureAction.GRANTED, " v1 ").version
        == "v1"
    )


@pytest.mark.parametrize("version", ["", "  ", "t\n", "a\x00b", "v\u20281", 42])
def test_invalid_versions(version: str) -> None:
    with pytest.raises(ValueError):
        GatewayLegalRecordsUpdateRequest(version)
    with pytest.raises(ValueError):
        GatewayLegalRecordsUpdateRequest(None, version)
    with pytest.raises(ValueError):
        GatewayDisclosureRequest(GatewayDisclosureAction.WITHDRAWN, version)


class FakeProfilePort:
    def __init__(self, response: GatewayProfile = PROFILE) -> None:
        self.response = response
        self.error: ErrorCode | None = None
        self.calls: list[tuple[GatewayTelegramActor, Request | None, str | None]] = []

    def respond(
        self,
        actor: GatewayTelegramActor,
        request: Request | None,
        correlation_id: str | None,
    ) -> GatewayProfile:
        self.calls.append((actor, request, correlation_id))
        if self.error:
            raise GatewayContractError(self.error, "internal-diagnostic")
        return self.response

    async def get_profile(
        self, actor: GatewayTelegramActor, *, correlation_id: str | None = None
    ) -> GatewayProfile:
        return self.respond(actor, None, correlation_id)

    async def update_profile(
        self,
        actor: GatewayTelegramActor,
        request: GatewayProfileUpdateRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayProfile:
        assert isinstance(request, GatewayProfileUpdateRequest)
        return self.respond(actor, request, correlation_id)

    async def update_legal_records(
        self,
        actor: GatewayTelegramActor,
        request: GatewayLegalRecordsUpdateRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayProfile:
        assert isinstance(request, GatewayLegalRecordsUpdateRequest)
        return self.respond(actor, request, correlation_id)

    async def record_direct_contact_disclosure(
        self,
        actor: GatewayTelegramActor,
        request: GatewayDisclosureRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayProfile:
        assert isinstance(request, GatewayDisclosureRequest)
        return self.respond(actor, request, correlation_id)


def service(port: FakeProfilePort) -> ProfileInteractionService:
    return ProfileInteractionService(port, required_disclosure_version=" v2 ")


def actions(view: ProfileView) -> set[Action]:
    for text in (view.message, *(option.label for option in view.options)):
        assert re.search("[А-Яа-яЁё]", text)
        assert not re.search("[a-zA-Z<>_]", text)
        assert PHONE not in text and EMAIL not in text
    return {option.action for option in view.options}


def assert_error(view: ProfileView, code: ErrorCode) -> None:
    assert view.screen is Screen.ERROR and view.error_code is code
    assert view.profile is None and not view.can_continue_marketplace
    assert actions(view) == {Action.RETRY_PROFILE}


def test_current_profile_without_optional_data_can_continue() -> None:
    port = FakeProfilePort()
    view = asyncio.run(service(port).open_profile(ACTOR, correlation_id="open"))
    assert port.calls == [(ACTOR, None, "open")]
    assert view.profile is PROFILE and view.can_continue_marketplace
    assert view.screen is Screen.PROFILE_OVERVIEW
    assert "необязательн" in view.message and "отдельн" in view.message
    assert {
        Action.BACK_TO_MAIN_MENU,
        Action.EDIT_DISPLAY_NAME,
        Action.SET_PHONE,
        Action.SET_EMAIL,
        Action.WITHDRAW_LEGAL_RECORDS,
        GRANT,
    } <= actions(view)
    assert actions(view).isdisjoint({Action.CLEAR_PHONE, Action.CLEAR_EMAIL, WITHDRAW})


def test_edits_forward_only_requested_fields_and_use_returned_profile() -> None:
    port = FakeProfilePort(replace(PROFILE, display_name="Мария"))
    interaction = service(port)
    view = asyncio.run(
        interaction.update_display_name(ACTOR, " Мария ", correlation_id="edit")
    )
    assert port.calls == [
        (ACTOR, GatewayProfileUpdateRequest(display_name="Мария"), "edit")
    ]
    assert view.profile is port.response
    assert view.message != build_profile_view(port.response).message
    for phone, normalized in [
        ("+1 (234) 56-7", PHONE),
        ("+7 123 456 7890", "+71234567890"),
        (None, None),
    ]:
        port.response = replace(port.response, phone=normalized)
        view = asyncio.run(
            interaction.update_phone(ACTOR, phone, correlation_id="phone")
        )
        assert port.calls[-1] == (
            ACTOR,
            GatewayProfileUpdateRequest(phone=normalized),
            "phone",
        )
        assert view.profile is port.response
        assert (Action.CLEAR_PHONE in actions(view)) == bool(phone)
        assert Action.CLEAR_EMAIL not in actions(view) and GRANT in actions(view)
    for email, normalized in [
        (" User+test@EXAMPLE.Org ", EMAIL),
        ("A@sub-1.Test", "A@sub-1.test"),
        (None, None),
    ]:
        port.response = replace(port.response, email=normalized)
        view = asyncio.run(
            interaction.update_email(ACTOR, email, correlation_id="email")
        )
        assert port.calls[-1] == (
            ACTOR,
            GatewayProfileUpdateRequest(email=normalized),
            "email",
        )
        assert view.profile is port.response
        assert (Action.CLEAR_EMAIL in actions(view)) == bool(email)
        assert Action.CLEAR_PHONE not in actions(view) and GRANT in actions(view)
    assert len(port.calls) == 7


@pytest.mark.parametrize(
    ("field", "bad", "hint"),
    [
        ("display_name", GATEWAY_UNSET, "100"),
        ("phone", GATEWAY_UNSET, "15"),
        ("email", GATEWAY_UNSET, "@"),
        *(
            ("display_name", value, "100")
            for value in [" ", None, 12, "я" * 101, "x\r", "x\u2029y"]
        ),
        *(
            ("phone", value, "15")
            for value in [
                False,
                "",
                "+123456",
                "+1234567890123456",
                "+0123456",
                "1234567",
                "+1\t234567",
                "+١234567",
                "+1abc234567",
            ]
        ),
        *(
            ("email", value, "@")
            for value in [
                42,
                "",
                "a@a",
                "@a.ru",
                "a@@b.io",
                "a b@b.io",
                "x\x00@a.io",
                "a@-b.io",
                "a@b-.io",
                "a@а.io",
                "a@a.1a",
                "a@a.c",
                "a@a." + "a" * 64,
                "x" * 65 + "@a.io",
                "x@" + "a" * 64 + ".io",
            ]
        ),
    ],
)
def test_field_correction_is_local(field: str, bad: object, hint: str) -> None:
    port = FakeProfilePort()
    view = asyncio.run(getattr(service(port), f"update_{field}")(ACTOR, bad))
    assert view.screen is Screen.FIELD_CORRECTION
    assert view.invalid_field == field and hint in view.message
    assert actions(view) == {Action.BACK_TO_PROFILE}
    assert view.profile is None and not port.calls


def test_explicit_version_is_forwarded_without_assuming_consent() -> None:
    port = FakeProfilePort(PROFILE)
    view = asyncio.run(
        service(port).set_direct_contact_disclosure(ACTOR, grant=True, version=" v1 ")
    )
    assert port.calls == [(ACTOR, GatewayDisclosureRequest(GRANTED, "v1"), None)]
    assert view.profile is PROFILE and view.can_continue_marketplace
    assert GRANT in actions(view) and WITHDRAW not in actions(view)


def test_disclosure_regrant_then_opt_out_preserves_private_contacts() -> None:
    old = replace(
        PROFILE,
        phone=PHONE,
        email=EMAIL,
        direct_contact_disclosure=GatewayDirectContactDisclosure(GRANTED, "v1"),
    )
    assert WITHDRAW in actions(build_profile_view(old))
    port = FakeProfilePort(old)
    interaction = service(port)
    initial = asyncio.run(interaction.open_profile(ACTOR))
    assert GRANT in actions(initial) and WITHDRAW not in actions(initial)
    for grant, action in [(True, GRANTED), (False, WITHDRAWN)]:
        port.response = replace(
            old, direct_contact_disclosure=GatewayDirectContactDisclosure(action, "v2")
        )
        view = asyncio.run(
            interaction.set_direct_contact_disclosure(
                ACTOR,
                grant=grant,
                version=None if grant else " v2 ",
                correlation_id="consent",
            )
        )
        assert port.calls[-1] == (
            ACTOR,
            GatewayDisclosureRequest(action, "v2"),
            "consent",
        )
        assert view.profile is port.response and view.can_continue_marketplace
        assert (WITHDRAW in actions(view)) == grant
        assert (GRANT in actions(view)) != grant
        assert {Action.CLEAR_EMAIL, Action.CLEAR_PHONE} <= actions(view)
        assert view.message != build_profile_view(port.response).message


@pytest.mark.parametrize(
    ("terms", "privacy"), [(True, False), (False, True), (True, True)]
)
def test_withdrawal_and_renewal_without_optional_fields(
    terms: bool, privacy: bool
) -> None:
    port = FakeProfilePort(
        replace(
            PROFILE,
            registration_state=REQUIRED,
            accepted_terms_version=None if terms else "t1",
            acknowledged_privacy_notice_version=None if privacy else "p1",
        )
    )
    interaction = service(port)
    restricted = asyncio.run(
        interaction.withdraw_legal_records(
            ACTOR,
            withdraw_terms=terms,
            withdraw_privacy=privacy,
            correlation_id="withdraw",
        )
    )
    patch = GatewayLegalRecordsUpdateRequest(
        None if terms else GATEWAY_UNSET, None if privacy else GATEWAY_UNSET
    )
    assert port.calls == [(ACTOR, patch, "withdraw")]
    assert (
        restricted.profile is port.response and not restricted.can_continue_marketplace
    )
    assert restricted.screen is Screen.LEGAL_RENEWAL_REQUIRED
    assert actions(restricted) == {
        Action.RENEW_LEGAL_RECORDS,
        Action.VIEW_TERMS,
        Action.VIEW_PRIVACY_NOTICE,
    }
    port.response = replace(
        PROFILE, accepted_terms_version="t2", acknowledged_privacy_notice_version="p2"
    )
    renewed = asyncio.run(
        interaction.renew_legal_records(
            ACTOR,
            accepted_terms_version=" t2 ",
            acknowledged_privacy_notice_version=" p2 ",
            correlation_id="renew",
        )
    )
    assert port.calls[-1] == (
        ACTOR,
        GatewayLegalRecordsUpdateRequest("t2", "p2"),
        "renew",
    )
    assert (
        renewed.screen is Screen.PROFILE_OVERVIEW and renewed.can_continue_marketplace
    )
    assert renewed.profile is port.response and GRANT in actions(renewed)


def test_renewal_does_not_override_authoritative_restriction() -> None:
    port = FakeProfilePort(replace(PROFILE, registration_state=REQUIRED))
    view = asyncio.run(
        service(port).renew_legal_records(
            ACTOR, accepted_terms_version="t1", acknowledged_privacy_notice_version="p1"
        )
    )
    assert (
        view.screen is Screen.LEGAL_RENEWAL_REQUIRED
        and not view.can_continue_marketplace
    )
    assert view.profile is port.response


@pytest.mark.parametrize("version", [" ", "v\n1", None, 1])
def test_invalid_disclosure_configuration(version: str) -> None:
    with pytest.raises(ValueError):
        ProfileInteractionService(
            FakeProfilePort(), required_disclosure_version=version
        )


@pytest.mark.parametrize(
    ("method", "kwargs"),
    [
        ("withdraw_legal_records", {}),
        ("withdraw_legal_records", {"withdraw_terms": 1}),
        ("withdraw_legal_records", {"withdraw_privacy": "false"}),
        (
            "renew_legal_records",
            {
                "accepted_terms_version": None,
                "acknowledged_privacy_notice_version": "p",
            },
        ),
        (
            "renew_legal_records",
            {
                "accepted_terms_version": "t",
                "acknowledged_privacy_notice_version": None,
            },
        ),
        (
            "renew_legal_records",
            {"accepted_terms_version": "t", "acknowledged_privacy_notice_version": " "},
        ),
        ("set_direct_contact_disclosure", {"grant": "false"}),
        ("set_direct_contact_disclosure", {"grant": False, "version": ""}),
    ],
)
def test_consent_validation_prevents_mutation(
    method: str, kwargs: dict[str, object]
) -> None:
    port = FakeProfilePort()
    view = asyncio.run(getattr(service(port), method)(ACTOR, **kwargs))
    assert_error(view, ErrorCode.VALIDATION_ERROR)
    assert not port.calls


@pytest.mark.parametrize("code", list(ErrorCode))
def test_contract_errors_are_safe_for_reads_and_writes(code: ErrorCode) -> None:
    port = FakeProfilePort()
    port.error = code
    interaction = service(port)
    assert_error(asyncio.run(interaction.open_profile(ACTOR)), code)
    assert_error(asyncio.run(interaction.update_phone(ACTOR, PHONE)), code)
    assert_error(
        asyncio.run(interaction.withdraw_legal_records(ACTOR, withdraw_terms=True)),
        code,
    )
    assert_error(
        asyncio.run(interaction.set_direct_contact_disclosure(ACTOR, grant=True)), code
    )
    assert len(port.calls) == 4


@pytest.mark.parametrize("actor", [None, 42, "user42"])
def test_untrusted_actor_cannot_read_or_write(actor: GatewayTelegramActor) -> None:
    port = FakeProfilePort()
    interaction = service(port)
    assert_error(asyncio.run(interaction.open_profile(actor)), ErrorCode.ACTOR_MISMATCH)
    assert_error(
        asyncio.run(interaction.update_email(actor, EMAIL)), ErrorCode.ACTOR_MISMATCH
    )
    assert_error(
        asyncio.run(interaction.withdraw_legal_records(actor, withdraw_terms=True)),
        ErrorCode.ACTOR_MISMATCH,
    )
    assert_error(
        asyncio.run(interaction.set_direct_contact_disclosure(actor, grant=True)),
        ErrorCode.ACTOR_MISMATCH,
    )
    assert not port.calls


@pytest.mark.parametrize(
    "response",
    [None, "invalid", replace(PROFILE, registration_state=State.UNREGISTERED)],
)
def test_invalid_response_cannot_signal_success(response: GatewayProfile) -> None:
    view = asyncio.run(
        service(FakeProfilePort(response)).update_display_name(ACTOR, "Анна")
    )
    assert_error(view, ErrorCode.INVALID_RESPONSE)
