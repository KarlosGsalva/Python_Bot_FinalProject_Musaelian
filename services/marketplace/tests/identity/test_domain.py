from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone
from typing import cast
from uuid import UUID

import pytest

from marketplace.identity.domain.legal import (
    DirectContactDisclosureAction,
    DirectContactDisclosureRecord,
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.user import (
    RegisteredUser,
    RegistrationState,
    protected_read_allowed,
    register_user,
    registration_state,
)
from marketplace.identity.domain.values import (
    ActorMismatchError,
    DuplicateRegistrationError,
    IdentityValidationError,
    RequiredLegalRecordsError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
ACTOR = TrustedTelegramIdentity(TelegramUserId(12345), "@First_Name")
USER_ID = UserId(UUID(int=1))
REQUIRED = RequiredLegalVersions("terms-v2", "privacy-v3")
TERMS = TermsOfServiceAcceptance("terms-v2", NOW)
PRIVACY = PrivacyNoticeAcknowledgment("privacy-v3", NOW)


def register(
    *,
    actor: TrustedTelegramIdentity = ACTOR,
    user_id: UserId = USER_ID,
    display_name: str = "Example Name",
    terms: TermsOfServiceAcceptance | None = TERMS,
    privacy: PrivacyNoticeAcknowledgment | None = PRIVACY,
    existing_user: RegisteredUser | None = None,
    claimed_id: int | None = None,
) -> RegisteredUser:
    return register_user(
        actor=actor,
        user_id=user_id,
        display_name=display_name,
        terms_acceptance=terms,
        privacy_notice_acknowledgment=privacy,
        required_versions=REQUIRED,
        existing_user=existing_user,
        claimed_telegram_user_id=claimed_id,
    )


@pytest.mark.parametrize("value", [0, -1, True, 1.0, "1", None])
def test_telegram_user_id_requires_a_positive_integer(value: object) -> None:
    assert TelegramUserId(1).value == 1
    with pytest.raises(IdentityValidationError):
        TelegramUserId(cast(int, value))


@pytest.mark.parametrize(
    ("supplied", "expected"),
    [
        (None, None),
        ("  ", None),
        (" @Example_Name7 ", "Example_Name7"),
        ("same", "same"),
    ],
)
def test_telegram_username_is_optional_and_normalized(
    supplied: str | None, expected: str | None
) -> None:
    assert TrustedTelegramIdentity(
        ACTOR.telegram_user_id, supplied
    ).telegram_username == (expected)


@pytest.mark.parametrize("username", ["@", "@@example", "na me", "name!", "имя", 42])
def test_telegram_username_rejects_malformed_metadata(username: object) -> None:
    with pytest.raises(IdentityValidationError):
        TrustedTelegramIdentity(ACTOR.telegram_user_id, cast(str, username))


def test_username_changes_the_snapshot_and_preserves_actor_binding() -> None:
    renamed_actor = TrustedTelegramIdentity(TelegramUserId(12345), "Another_Name")

    assert renamed_actor != ACTOR
    assert renamed_actor.telegram_user_id == ACTOR.telegram_user_id
    renamed_actor.assert_actor_id(ACTOR.telegram_user_id.value)


def test_typed_ids_validate_their_inputs() -> None:
    with pytest.raises(IdentityValidationError):
        TrustedTelegramIdentity(cast(TelegramUserId, 12345))
    with pytest.raises(IdentityValidationError):
        UserId(cast(UUID, "12345"))


def test_registered_user_requires_validated_identity_types() -> None:
    user = register()
    with pytest.raises(IdentityValidationError):
        replace(user, user_id=cast(UserId, UUID(int=1)))
    with pytest.raises(IdentityValidationError):
        replace(user, telegram_identity=cast(TrustedTelegramIdentity, "First_Name"))


@pytest.mark.parametrize(
    ("terms", "privacy"),
    [(PRIVACY, PRIVACY), (TERMS, TERMS), ("terms-v2", PRIVACY), (TERMS, "privacy-v3")],
    ids=["swapped-terms", "swapped-privacy", "invalid-terms", "invalid-privacy"],
)
def test_registered_user_rejects_invalid_legal_record_types(
    terms: object, privacy: object
) -> None:
    user = register()
    with pytest.raises(IdentityValidationError):
        replace(
            user,
            terms_acceptance=cast(TermsOfServiceAcceptance, terms),
            privacy_notice_acknowledgment=cast(PrivacyNoticeAcknowledgment, privacy),
        )


@pytest.mark.parametrize("claimed_id", [54321, "12345", 12345.0])
def test_registration_rejects_actor_spoofing(claimed_id: object) -> None:
    with pytest.raises(ActorMismatchError):
        register(claimed_id=cast(int, claimed_id))

    assert registration_state(ACTOR, None, REQUIRED) is RegistrationState.UNREGISTERED
    assert ACTOR.telegram_user_id == TelegramUserId(12345)
    assert register(claimed_id=12345).telegram_identity == ACTOR


def test_bool_is_not_a_valid_actor_claim_even_for_telegram_id_one() -> None:
    actor = TrustedTelegramIdentity(TelegramUserId(1))
    with pytest.raises(ActorMismatchError):
        actor.assert_actor_id(True)


@pytest.mark.parametrize("display_name", ["И", "x" * 100])
def test_registration_completes_with_only_required_data(display_name: str) -> None:
    actor = TrustedTelegramIdentity(ACTOR.telegram_user_id)
    user = register(actor=actor, display_name=f"  {display_name} ")

    assert user.user_id == USER_ID
    assert user.telegram_identity == actor
    assert user.display_name == display_name
    assert user.terms_acceptance == TERMS
    assert user.privacy_notice_acknowledgment == PRIVACY
    assert user.phone is None
    assert user.email is None
    assert (
        registration_state(actor, user, REQUIRED)
        is RegistrationState.REGISTERED_CURRENT
    )


@pytest.mark.parametrize(
    "display_name",
    [
        "",
        "   ",
        "x" * 101,
        "\nName",
        "Name\r",
        "A\tB",
        "A\x00B",
        "A\x85B",
        "A\u2028B",
        "A\u2029B",
        None,
    ],
)
def test_registration_rejects_invalid_display_names(display_name: object) -> None:
    with pytest.raises(IdentityValidationError):
        register(display_name=cast(str, display_name))


def test_legal_record_versions_are_trimmed_and_utc() -> None:
    zero_offset = NOW.astimezone(timezone(timedelta(0), "Zero offset"))
    terms = TermsOfServiceAcceptance(" terms-v2 ", zero_offset)
    privacy = PrivacyNoticeAcknowledgment(" privacy-v3 ", zero_offset)

    assert terms == TERMS
    assert terms.accepted_at.tzinfo is UTC
    assert privacy == PRIVACY
    assert privacy.acknowledged_at.tzinfo is UTC
    assert RequiredLegalVersions(" terms-v2 ", " privacy-v3 ") == REQUIRED


@pytest.mark.parametrize("version", ["", "   ", None, 2])
def test_legal_records_and_required_versions_reject_invalid_versions(
    version: object,
) -> None:
    value = cast(str, version)
    with pytest.raises(IdentityValidationError):
        TermsOfServiceAcceptance(value, NOW)
    with pytest.raises(IdentityValidationError):
        PrivacyNoticeAcknowledgment(value, NOW)
    with pytest.raises(IdentityValidationError):
        RequiredLegalVersions(value, "privacy-v3")
    with pytest.raises(IdentityValidationError):
        RequiredLegalVersions("terms-v2", value)


@pytest.mark.parametrize(
    "invalid_timestamp",
    [NOW.replace(tzinfo=None), NOW.astimezone(timezone(timedelta(hours=1))), None],
)
def test_legal_records_reject_non_utc_timestamps(invalid_timestamp: object) -> None:
    timestamp = cast(datetime, invalid_timestamp)
    with pytest.raises(IdentityValidationError):
        TermsOfServiceAcceptance("v2", timestamp)
    with pytest.raises(IdentityValidationError):
        PrivacyNoticeAcknowledgment("v2", timestamp)


@pytest.mark.parametrize(
    ("terms", "privacy"),
    [
        (None, PRIVACY),
        (TERMS, None),
        (TermsOfServiceAcceptance("terms-v1", NOW), PRIVACY),
        (TERMS, PrivacyNoticeAcknowledgment("privacy-v2", NOW)),
        (
            cast(
                TermsOfServiceAcceptance, PrivacyNoticeAcknowledgment("terms-v2", NOW)
            ),
            PRIVACY,
        ),
        (
            TERMS,
            cast(
                PrivacyNoticeAcknowledgment, TermsOfServiceAcceptance("privacy-v3", NOW)
            ),
        ),
    ],
)
def test_registration_requires_both_current_and_distinct_legal_records(
    terms: TermsOfServiceAcceptance | None, privacy: PrivacyNoticeAcknowledgment | None
) -> None:
    with pytest.raises(RequiredLegalRecordsError):
        register(terms=terms, privacy=privacy)


def test_eligibility_changes_preserve_completed_registration() -> None:
    user = register()
    assert registration_state(ACTOR, None, REQUIRED) is RegistrationState.UNREGISTERED
    assert (
        registration_state(ACTOR, user, REQUIRED)
        is RegistrationState.REGISTERED_CURRENT
    )

    outdated = RequiredLegalVersions("terms-v3", "privacy-v3")
    missing_terms = replace(user, terms_acceptance=None)
    withdrawn_privacy = replace(user, privacy_notice_acknowledgment=None)
    pending = RegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS
    assert registration_state(ACTOR, user, outdated) is pending
    assert registration_state(ACTOR, missing_terms, REQUIRED) is pending
    assert registration_state(ACTOR, withdrawn_privacy, REQUIRED) is pending
    assert withdrawn_privacy.user_id == user.user_id
    assert withdrawn_privacy.display_name == user.display_name
    assert user.privacy_notice_acknowledgment == PRIVACY


def test_username_sync_preserves_marketplace_profile_and_identity() -> None:
    user = replace(
        register(display_name="Marketplace Name"),
        phone="+79991234567",
        email="User@example.com",
    )
    renamed_actor = TrustedTelegramIdentity(ACTOR.telegram_user_id, "@Renamed_User")
    synced = user.sync_telegram_username(renamed_actor)

    assert synced != user
    assert synced == replace(user, telegram_identity=renamed_actor)
    assert (
        synced.telegram_identity.telegram_user_id
        == user.telegram_identity.telegram_user_id
    )
    assert synced.telegram_identity.telegram_username == "Renamed_User"
    assert synced.display_name == "Marketplace Name"
    assert user.telegram_identity.telegram_username == "First_Name"
    no_username = TrustedTelegramIdentity(ACTOR.telegram_user_id)
    assert (
        synced.sync_telegram_username(no_username).telegram_identity.telegram_username
        is None
    )


def test_foreign_actor_cannot_read_registration_state_or_sync_username() -> None:
    user = register()
    foreign_actor = TrustedTelegramIdentity(
        TelegramUserId(54321), ACTOR.telegram_username
    )

    with pytest.raises(ActorMismatchError):
        registration_state(foreign_actor, user, REQUIRED)
    with pytest.raises(ActorMismatchError):
        user.sync_telegram_username(foreign_actor)
    with pytest.raises(ActorMismatchError):
        register(actor=foreign_actor, user_id=UserId(UUID(int=2)), existing_user=user)

    assert user == register()
    assert register(actor=foreign_actor, user_id=UserId(UUID(int=2))) != user


def test_duplicate_registration_is_rejected_by_telegram_id() -> None:
    user = register()
    renamed_actor = TrustedTelegramIdentity(ACTOR.telegram_user_id, "@Renamed_User")

    with pytest.raises(DuplicateRegistrationError):
        register(actor=renamed_actor, user_id=UserId(UUID(int=2)), existing_user=user)
    with pytest.raises(DuplicateRegistrationError):
        register(existing_user=replace(user, terms_acceptance=None))

    assert user == register()


@pytest.mark.parametrize(
    ("instance", "attribute", "value"),
    [
        (ACTOR, "telegram_username", "Modified"),
        (ACTOR, "telegram_user_id", TelegramUserId(54321)),
        (ACTOR.telegram_user_id, "value", 54321),
        (TERMS, "version", "another-version"),
        (PRIVACY, "version", "another-version"),
        (
            DirectContactDisclosureRecord(
                DirectContactDisclosureAction.GRANTED, "v1", NOW
            ),
            "version",
            "another-version",
        ),
        (
            DirectContactDisclosureRecord(
                DirectContactDisclosureAction.GRANTED, "v1", NOW
            ),
            "purpose",
            "other-purpose",
        ),
    ],
)
def test_identity_and_legal_records_are_read_only(
    instance: object, attribute: str, value: object
) -> None:
    with pytest.raises(FrozenInstanceError):
        setattr(instance, attribute, value)


@pytest.mark.parametrize("attribute", ["user_id", "telegram_identity"])
def test_registered_user_identity_binding_is_read_only(attribute: str) -> None:
    user = register()
    with pytest.raises(FrozenInstanceError):
        setattr(user, attribute, None)


@pytest.mark.parametrize(
    ("supplied", "expected"),
    [
        ("+7 (999) 123-45-67", "+79991234567"),
        (" +1234567 ", "+1234567"),
        ("+123456789012345", "+123456789012345"),
    ],
)
def test_profile_phone_normalizes_allowed_formatting(
    supplied: str, expected: str
) -> None:
    assert replace(register(), phone=supplied).phone == expected


@pytest.mark.parametrize(
    "phone",
    [
        "",
        "   ",
        "79991234567",
        "+0123456",
        "+123456",
        "+1234567890123456",
        "+1234567x",
        "+123456７",
        "+1234\t567",
        "+1234567\n",
        "+1234567\x00",
        "+1234567\u2028",
        "+1234\u00a0567",
        79991234567,
    ],
)
def test_profile_phone_rejects_invalid_values(phone: object) -> None:
    with pytest.raises(IdentityValidationError):
        replace(register(), phone=cast(str, phone))


MAX_EMAIL = f"{'A' * 64}@{'b' * 63}.{'c' * 63}.{'d' * 57}.com"


@pytest.mark.parametrize(
    ("supplied", "expected"),
    [
        ("  User.Name+Tag@Example.COM  ", "User.Name+Tag@example.com"),
        ("a@B.Sub-Domain.Example.COM", "a@b.sub-domain.example.com"),
        (MAX_EMAIL, MAX_EMAIL),
    ],
)
def test_profile_email_normalizes_only_spaces_and_domain_case(
    supplied: str, expected: str
) -> None:
    assert replace(register(), email=supplied).email == expected


@pytest.mark.parametrize(
    "email",
    [
        "",
        "   ",
        "user.example.com",
        "user@@example.com",
        "@example.com",
        "user@",
        f"{'a' * 65}@example.com",
        f"{MAX_EMAIL}m",
        "user name@example.com",
        "user@exa mple.com",
        "\u00a0user@example.com",
        "user\x00@example.com",
        "\tuser@example.com",
        "user@example.com\n",
        "user@example.com\u2029",
        "user@.example.com",
        "user@example.com.",
        "user@example..com",
        "user@localhost",
        "user@-host.example",
        "user@host-.example",
        "user@sub_host.example",
        "user@example.123",
        "user@example.c",
        "user@ex\u212aample.com",
        f"user@{'b' * 64}.com",
        42,
    ],
)
def test_profile_email_rejects_invalid_values(email: object) -> None:
    with pytest.raises(IdentityValidationError):
        replace(register(), email=cast(str, email))


def test_own_profile_update_is_immutable_and_preserves_identity() -> None:
    user = replace(register(), phone="+1234567", email="User@example.com")
    actor = replace(ACTOR, telegram_username="New_Username")

    updated = user.update_profile(
        actor=actor, display_name="  New Name  ", phone="+7 (999) 123-45-67"
    )

    assert updated == replace(user, display_name="New Name", phone="+79991234567")
    assert user.phone == "+1234567"
    assert user.display_name == "Example Name"


def test_profile_update_cannot_clear_display_name() -> None:
    user = register()
    with pytest.raises(IdentityValidationError):
        user.update_profile(actor=ACTOR, display_name=cast(str, None))
    assert user == register()


def test_foreign_actor_cannot_update_profile() -> None:
    user = register()
    foreign_actor = replace(ACTOR, telegram_user_id=TelegramUserId(54321))

    with pytest.raises(ActorMismatchError):
        user.update_profile(actor=foreign_actor, display_name="Different Name")

    assert user == register()


def test_private_profile_contacts_are_excluded_from_repr() -> None:
    user = replace(register(), phone="+79991234567", email="User@example.com")

    representation = repr(user)

    assert "+79991234567" not in representation
    assert "User@example.com" not in representation


def test_stored_contacts_do_not_grant_direct_contact_disclosure() -> None:
    user = register().update_profile(
        actor=ACTOR, phone="+1234567", email="User@example.com"
    )

    assert user.direct_contact_disclosure_history == ()
    assert not user.has_current_direct_contact_disclosure("disclosure-v1")


@pytest.mark.parametrize("version", ["", " \t ", None, 2])
def test_direct_contact_disclosure_requires_a_valid_policy_version(
    version: object,
) -> None:
    user = register()
    with pytest.raises(IdentityValidationError, match="Policy version"):
        user.has_current_direct_contact_disclosure(cast(str, version))


def test_legal_record_update_clears_effective_record_and_preserves_history() -> None:
    user = register().update_legal_records(
        actor=ACTOR, recorded_at=NOW, accepted_terms_version=None
    )

    assert user.terms_acceptance is None
    assert user.privacy_notice_acknowledgment is PRIVACY
    assert user.past_terms_acceptances == (TERMS,)
    assert registration_state(ACTOR, user, REQUIRED) is (
        RegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS
    )


def test_direct_contact_disclosure_history_is_immutable_and_ordered() -> None:
    user = register()
    granted = user.record_direct_contact_disclosure(
        actor=ACTOR,
        action=DirectContactDisclosureAction.GRANTED,
        version=" v1 ",
        recorded_at=NOW,
    )
    renewed = granted.record_direct_contact_disclosure(
        actor=ACTOR,
        action=DirectContactDisclosureAction.GRANTED,
        version="v2",
        recorded_at=NOW,
    )
    withdrawn = renewed.record_direct_contact_disclosure(
        actor=ACTOR,
        action=DirectContactDisclosureAction.WITHDRAWN,
        version="v2",
        recorded_at=NOW,
    )

    first, second, third = withdrawn.direct_contact_disclosure_history
    assert first.purpose == "DIRECT_CONTACT_DISCLOSURE"
    assert first == DirectContactDisclosureRecord(
        DirectContactDisclosureAction.GRANTED, "v1", NOW
    )
    assert second == DirectContactDisclosureRecord(
        DirectContactDisclosureAction.GRANTED, "v2", NOW
    )
    assert third == DirectContactDisclosureRecord(
        DirectContactDisclosureAction.WITHDRAWN, "v2", NOW
    )
    assert user.direct_contact_disclosure_history == ()
    assert granted.direct_contact_disclosure_history == (first,)
    assert renewed.direct_contact_disclosure_history == (first, second)
    assert granted.has_current_direct_contact_disclosure("v1")
    assert not granted.has_current_direct_contact_disclosure("v2")
    assert renewed.has_current_direct_contact_disclosure("v2")
    assert renewed.has_current_direct_contact_disclosure(" v2 ")
    assert not renewed.has_current_direct_contact_disclosure("v1")
    assert not withdrawn.has_current_direct_contact_disclosure("v2")


def test_direct_contact_disclosure_rejects_malformed_action_and_history() -> None:
    with pytest.raises(IdentityValidationError):
        DirectContactDisclosureRecord(
            cast(DirectContactDisclosureAction, "GRANTED"), "v1", NOW
        )
    valid = DirectContactDisclosureRecord(
        DirectContactDisclosureAction.GRANTED, "v1", NOW
    )
    for history in ([valid], (None,)):
        with pytest.raises(IdentityValidationError):
            replace(
                register(),
                direct_contact_disclosure_history=cast(
                    tuple[DirectContactDisclosureRecord, ...], history
                ),
            )


def test_legal_record_histories_cannot_be_mutable_or_interchanged() -> None:
    user = register()
    with pytest.raises(IdentityValidationError):
        replace(
            user,
            past_terms_acceptances=cast(tuple[TermsOfServiceAcceptance, ...], [TERMS]),
        )
    with pytest.raises(IdentityValidationError):
        replace(
            user,
            past_privacy_notice_acknowledgments=cast(
                tuple[PrivacyNoticeAcknowledgment, ...], (TERMS,)
            ),
        )


def test_legal_record_withdrawal_rejects_a_naive_timestamp() -> None:
    user = register()
    with pytest.raises(IdentityValidationError, match="UTC-aware"):
        user.update_legal_records(
            actor=ACTOR,
            recorded_at=NOW.replace(tzinfo=None),
            acknowledged_privacy_notice_version=None,
        )
    assert user.privacy_notice_acknowledgment is PRIVACY


def test_consent_and_legal_changes_require_the_same_trusted_actor() -> None:
    user = register()
    foreign_actor = replace(ACTOR, telegram_user_id=TelegramUserId(54321))

    with pytest.raises(ActorMismatchError):
        user.record_direct_contact_disclosure(
            actor=foreign_actor,
            action=DirectContactDisclosureAction.GRANTED,
            version="v1",
            recorded_at=NOW,
        )
    with pytest.raises(ActorMismatchError):
        user.update_legal_records(
            actor=foreign_actor, recorded_at=NOW, accepted_terms_version=None
        )
    with pytest.raises(ActorMismatchError):
        protected_read_allowed(foreign_actor, user, REQUIRED, operation_authorized=True)


def test_protected_read_does_not_accept_a_truthy_permission_value() -> None:
    assert not protected_read_allowed(
        ACTOR, register(), REQUIRED, operation_authorized=cast(bool, "denied")
    )
