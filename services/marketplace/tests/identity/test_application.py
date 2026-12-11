from asyncio import run
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from runpy import run_path
from typing import Protocol, cast
from uuid import UUID

import pytest

from marketplace.identity.application.ports import (
    ConcurrentIdentityUpdateError,
    EntryResult,
    IdentityUnitOfWork,
    ProfileAccessDeniedError,
    ProtectedReadAccessDeniedError,
    UnregisteredUserError,
)
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import (
    DirectContactDisclosureAction,
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.user import RegisteredUser, RegistrationState
from marketplace.identity.domain.values import (
    ActorMismatchError,
    DuplicateRegistrationError,
    IdentityValidationError,
    RequiredLegalRecordsError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)


class ObservableUnitOfWork(IdentityUnitOfWork, Protocol):
    committed: dict[TelegramUserId, RegisteredUser]
    lookups: list[TelegramUserId]
    adds: int
    saves: int
    commits: int


# Pytest's importlib mode leaves the test directory off the import path.
in_memory_uow: Callable[
    [dict[TelegramUserId, RegisteredUser] | None], ObservableUnitOfWork
] = run_path(str(Path(__file__).with_name("in_memory.py")))[
    "InMemoryIdentityUnitOfWork"
]


ACTOR = TrustedTelegramIdentity(TelegramUserId(12345), "@First_Name")
USER_ID = UserId(UUID(int=1))
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
REQUIRED = RequiredLegalVersions("terms-v2", "privacy-v3")
DISPLAY_NAME = "Marketplace Name"


@pytest.fixture
def uow() -> ObservableUnitOfWork:
    return in_memory_uow(None)


@pytest.fixture
def service(uow: ObservableUnitOfWork) -> IdentityService:
    return IdentityService(
        lambda: uow, user_id_factory=lambda: USER_ID, clock=lambda: NOW
    )


def register(
    service: IdentityService,
    *,
    actor: TrustedTelegramIdentity = ACTOR,
    display_name: str = DISPLAY_NAME,
    accepted_terms_version: str | None = REQUIRED.terms_version,
    acknowledged_privacy_notice_version: str | None = REQUIRED.privacy_notice_version,
    claimed_telegram_user_id: int | None = None,
) -> RegisteredUser:
    return run(
        service.register(
            actor=actor,
            display_name=display_name,
            accepted_terms_version=accepted_terms_version,
            acknowledged_privacy_notice_version=acknowledged_privacy_notice_version,
            required_versions=REQUIRED,
            claimed_telegram_user_id=claimed_telegram_user_id,
        )
    )


def test_first_entry_only_reports_unregistered(
    service: IdentityService, uow: ObservableUnitOfWork
) -> None:
    result = run(
        service.enter(
            actor=ACTOR,
            required_versions=REQUIRED,
            claimed_telegram_user_id=ACTOR.telegram_user_id.value,
        )
    )

    assert result == EntryResult(RegistrationState.UNREGISTERED, None)
    assert uow.lookups == [ACTOR.telegram_user_id]
    assert uow.committed == {}
    assert (uow.adds, uow.saves, uow.commits) == (0, 0, 0)


def test_registration_persists_profile_and_distinct_utc_legal_records(
    service: IdentityService, uow: ObservableUnitOfWork
) -> None:
    registered = register(
        service,
        display_name=f"  {DISPLAY_NAME}  ",
        claimed_telegram_user_id=ACTOR.telegram_user_id.value,
    )

    assert registered == RegisteredUser(
        user_id=USER_ID,
        telegram_identity=ACTOR,
        display_name=DISPLAY_NAME,
        terms_acceptance=TermsOfServiceAcceptance(REQUIRED.terms_version, NOW),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            REQUIRED.privacy_notice_version, NOW
        ),
    )
    assert uow.committed == {ACTOR.telegram_user_id: registered}
    assert (uow.adds, uow.saves, uow.commits) == (1, 0, 1)


def test_repeat_entry_reuses_profile_without_writing(
    service: IdentityService, uow: ObservableUnitOfWork
) -> None:
    registered = register(service)

    result = run(service.enter(actor=ACTOR, required_versions=REQUIRED))

    assert result == EntryResult(RegistrationState.REGISTERED_CURRENT, registered)
    assert uow.committed == {ACTOR.telegram_user_id: registered}
    assert (uow.adds, uow.saves, uow.commits) == (1, 0, 1)


@pytest.mark.parametrize("username", ["Renamed", None])
def test_repeat_entry_syncs_only_telegram_username(
    service: IdentityService, uow: ObservableUnitOfWork, username: str | None
) -> None:
    registered = register(service)
    actor = replace(ACTOR, telegram_username=username)

    result = run(service.enter(actor=actor, required_versions=REQUIRED))

    synced = replace(registered, telegram_identity=actor)
    assert result == EntryResult(RegistrationState.REGISTERED_CURRENT, synced)
    assert uow.committed == {ACTOR.telegram_user_id: synced}
    assert (uow.adds, uow.saves, uow.commits) == (1, 1, 2)


def test_repeat_entry_with_new_required_version_preserves_registration(
    service: IdentityService, uow: ObservableUnitOfWork
) -> None:
    registered = register(service)
    updated_versions = replace(REQUIRED, privacy_notice_version="privacy-v4")

    result = run(service.enter(actor=ACTOR, required_versions=updated_versions))

    assert result == EntryResult(
        RegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS, registered
    )
    assert uow.committed == {ACTOR.telegram_user_id: registered}
    assert (uow.adds, uow.saves, uow.commits) == (1, 0, 1)


def test_repeat_entry_with_absent_effective_record_still_syncs_username(
    service: IdentityService, uow: ObservableUnitOfWork
) -> None:
    registered = replace(register(service), terms_acceptance=None)
    uow.committed[ACTOR.telegram_user_id] = registered
    actor = replace(ACTOR, telegram_username=None)

    result = run(service.enter(actor=actor, required_versions=REQUIRED))

    synced = replace(registered, telegram_identity=actor)
    assert result == EntryResult(
        RegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS, synced
    )
    assert uow.committed == {ACTOR.telegram_user_id: synced}
    assert (uow.adds, uow.saves, uow.commits) == (1, 1, 2)


def test_spoofed_actor_id_is_rejected_before_lookup_or_write(
    service: IdentityService, uow: ObservableUnitOfWork
) -> None:
    registered = register(service)
    attacker = TrustedTelegramIdentity(TelegramUserId(54321), "Attacker_Name")
    claimed_id = ACTOR.telegram_user_id.value

    with pytest.raises(ActorMismatchError):
        run(
            service.enter(
                actor=attacker,
                required_versions=REQUIRED,
                claimed_telegram_user_id=claimed_id,
            )
        )
    with pytest.raises(ActorMismatchError):
        register(service, actor=attacker, claimed_telegram_user_id=claimed_id)

    assert uow.lookups == [ACTOR.telegram_user_id]
    assert uow.committed == {ACTOR.telegram_user_id: registered}
    assert (uow.adds, uow.saves, uow.commits) == (1, 0, 1)


@pytest.mark.parametrize("username", ["First_Name", "Renamed"])
def test_duplicate_registration_preserves_existing_user(
    service: IdentityService, uow: ObservableUnitOfWork, username: str
) -> None:
    registered = register(service)

    with pytest.raises(DuplicateRegistrationError):
        register(
            service,
            actor=replace(ACTOR, telegram_username=username),
            display_name="Different Name",
        )

    assert uow.committed == {ACTOR.telegram_user_id: registered}
    assert (uow.adds, uow.saves, uow.commits) == (1, 0, 1)


@pytest.mark.parametrize(
    ("terms", "privacy"),
    [
        (None, REQUIRED.privacy_notice_version),
        ("terms-v1", REQUIRED.privacy_notice_version),
        (REQUIRED.terms_version, None),
        (REQUIRED.terms_version, "privacy-v2"),
    ],
)
def test_registration_requires_each_current_legal_record(
    service: IdentityService,
    uow: ObservableUnitOfWork,
    terms: str | None,
    privacy: str | None,
) -> None:
    with pytest.raises(RequiredLegalRecordsError):
        register(
            service,
            accepted_terms_version=terms,
            acknowledged_privacy_notice_version=privacy,
        )

    assert uow.committed == {}
    assert (uow.adds, uow.saves, uow.commits) == (0, 0, 0)


def test_invalid_display_name_cannot_be_persisted(
    service: IdentityService, uow: ObservableUnitOfWork
) -> None:
    with pytest.raises(IdentityValidationError):
        register(service, display_name="   ")

    assert uow.committed == {}
    assert (uow.adds, uow.saves, uow.commits) == (0, 0, 0)


def test_registration_rejects_a_naive_clock(
    uow: ObservableUnitOfWork,
) -> None:
    service = IdentityService(
        lambda: uow,
        user_id_factory=lambda: USER_ID,
        clock=lambda: NOW.replace(tzinfo=None),
    )

    with pytest.raises(IdentityValidationError, match="UTC-aware"):
        register(service)

    assert uow.committed == {}
    assert (uow.adds, uow.saves, uow.commits) == (0, 0, 0)


@pytest.mark.parametrize("operation", ["add", "commit"])
def test_registration_persistence_failure_rolls_back(
    service: IdentityService, uow: ObservableUnitOfWork, operation: str
) -> None:
    setattr(uow, f"fail_on_{operation}", True)

    with pytest.raises(RuntimeError, match=f"Injected {operation} failure"):
        register(service)

    assert uow.committed == {}
    assert run(service.enter(actor=ACTOR, required_versions=REQUIRED)) == EntryResult(
        RegistrationState.UNREGISTERED, None
    )
    setattr(uow, f"fail_on_{operation}", False)
    assert register(service).user_id == USER_ID


@pytest.mark.parametrize("operation", ["save", "commit"])
def test_username_sync_persistence_failure_preserves_committed_user(
    service: IdentityService, uow: ObservableUnitOfWork, operation: str
) -> None:
    registered = register(service)
    actor = replace(ACTOR, telegram_username="Renamed")
    setattr(uow, f"fail_on_{operation}", True)

    with pytest.raises(RuntimeError, match=f"Injected {operation} failure"):
        run(service.enter(actor=actor, required_versions=REQUIRED))

    assert uow.committed == {ACTOR.telegram_user_id: registered}
    assert run(service.enter(actor=ACTOR, required_versions=REQUIRED)) == EntryResult(
        RegistrationState.REGISTERED_CURRENT, registered
    )
    setattr(uow, f"fail_on_{operation}", False)
    synced = replace(registered, telegram_identity=actor)
    assert run(service.enter(actor=actor, required_versions=REQUIRED)) == EntryResult(
        RegistrationState.REGISTERED_CURRENT, synced
    )


def test_unit_of_work_discards_staged_writes_without_commit(
    service: IdentityService, uow: ObservableUnitOfWork
) -> None:
    registered = register(service)
    synced = replace(
        registered, telegram_identity=replace(ACTOR, telegram_username="Renamed")
    )

    async def stage_without_commit() -> None:
        async with uow:
            await uow.identities.save(synced)
            assert uow.committed == {ACTOR.telegram_user_id: registered}
            assert (
                await uow.identities.get_by_telegram_user_id(ACTOR.telegram_user_id)
                == synced
            )

        async with uow:
            assert (
                await uow.identities.get_by_telegram_user_id(ACTOR.telegram_user_id)
                == registered
            )

    run(stage_without_commit())
    assert uow.committed == {ACTOR.telegram_user_id: registered}


def test_repository_rejects_duplicate_at_add_and_commit(
    service: IdentityService, uow: ObservableUnitOfWork
) -> None:
    registered = register(service)
    contender = replace(registered, user_id=UserId(UUID(int=2)))
    first = in_memory_uow(None)
    second = in_memory_uow(first.committed)

    async def compete_for_same_logical_identity() -> None:
        async with first, second:
            await first.identities.add(registered)
            assert (
                await second.identities.get_by_telegram_user_id(ACTOR.telegram_user_id)
                is None
            )
            await second.identities.add(contender)
            await first.commit()
            with pytest.raises(DuplicateRegistrationError):
                await second.commit()

        async with second:
            with pytest.raises(DuplicateRegistrationError):
                await second.identities.add(contender)

    run(compete_for_same_logical_identity())
    assert first.committed == {ACTOR.telegram_user_id: registered}


def test_own_profile_updates_commit_only_requested_fields(
    service: IdentityService, uow: ObservableUnitOfWork
) -> None:
    registered = register(service)
    actor = replace(ACTOR, telegram_username="New_Username")

    with_contacts = run(
        service.update_profile(
            actor=actor,
            target_user_id=registered.user_id,
            claimed_telegram_user_id=actor.telegram_user_id.value,
            phone="+7 (999) 123-45-67",
            email=" User@Example.COM ",
        )
    )
    assert with_contacts == replace(
        registered, phone="+79991234567", email="User@example.com"
    )
    assert uow.committed == {ACTOR.telegram_user_id: with_contacts}

    updated = run(
        service.update_profile(
            actor=actor,
            display_name=" New Name ",
            phone=None,
            email="New@Example.COM",
        )
    )
    assert updated == replace(
        with_contacts, display_name="New Name", phone=None, email="New@example.com"
    )
    assert uow.committed == {ACTOR.telegram_user_id: updated}

    cleared = run(service.update_profile(actor=actor, email=None))
    assert cleared == replace(updated, email=None)
    assert uow.committed == {ACTOR.telegram_user_id: cleared}
    assert (uow.adds, uow.saves, uow.commits) == (1, 3, 4)


def test_profile_no_op_skips_save_and_commit(
    service: IdentityService, uow: ObservableUnitOfWork
) -> None:
    register(service)
    profile = run(
        service.update_profile(
            actor=ACTOR, phone="+79991234567", email="User@example.com"
        )
    )

    assert run(service.update_profile(actor=ACTOR)) == profile
    assert (
        run(
            service.update_profile(
                actor=ACTOR, phone="+7 (999) 123-45-67", email=" User@Example.COM "
            )
        )
        == profile
    )
    assert uow.committed == {ACTOR.telegram_user_id: profile}
    assert (uow.adds, uow.saves, uow.commits) == (1, 1, 2)


@pytest.mark.parametrize("target_exists", [False, True])
def test_profile_update_rejects_foreign_target_without_looking_it_up(
    service: IdentityService, uow: ObservableUnitOfWork, target_exists: bool
) -> None:
    registered = register(service)
    target_user_id = UserId(UUID(int=2))
    if target_exists:
        target_actor = replace(ACTOR, telegram_user_id=TelegramUserId(54321))
        uow.committed[target_actor.telegram_user_id] = replace(
            registered, user_id=target_user_id, telegram_identity=target_actor
        )
    committed = uow.committed.copy()
    uow.lookups.clear()

    with pytest.raises(
        ProfileAccessDeniedError, match="Only the acting user's profile may be updated"
    ):
        run(
            service.update_profile(
                actor=ACTOR, target_user_id=target_user_id, email="User@example.com"
            )
        )

    assert uow.lookups == [ACTOR.telegram_user_id]
    assert uow.committed == committed
    assert (uow.adds, uow.saves, uow.commits) == (1, 0, 1)


def test_profile_update_rejects_spoofing_before_opening_unit_of_work() -> None:
    def unexpected_uow() -> IdentityUnitOfWork:
        pytest.fail("A spoofed actor must be rejected before starting a transaction")

    service = IdentityService(
        unexpected_uow, user_id_factory=lambda: USER_ID, clock=lambda: NOW
    )
    with pytest.raises(ActorMismatchError):
        run(
            service.update_profile(
                actor=ACTOR,
                claimed_telegram_user_id=54321,
                display_name="Different Name",
            )
        )


def test_unregistered_actor_cannot_update_profile(
    service: IdentityService, uow: ObservableUnitOfWork
) -> None:
    with pytest.raises(
        UnregisteredUserError, match="Profile maintenance requires registration"
    ):
        run(service.update_profile(actor=ACTOR, display_name="Different Name"))

    assert uow.lookups == [ACTOR.telegram_user_id]
    assert uow.committed == {}
    assert (uow.adds, uow.saves, uow.commits) == (0, 0, 0)


@pytest.mark.parametrize(
    ("display_name", "phone", "email"),
    [
        (" ", None, None),
        ("New Name", "79991234567", "Next@example.com"),
        ("New Name", "+1234567", "invalid address"),
    ],
)
def test_invalid_profile_update_preserves_all_committed_fields(
    service: IdentityService,
    uow: ObservableUnitOfWork,
    display_name: str,
    phone: str | None,
    email: str | None,
) -> None:
    registered = register(service)
    profile = replace(registered, phone="+79991234567", email="User@example.com")
    uow.committed[ACTOR.telegram_user_id] = profile

    with pytest.raises(IdentityValidationError):
        run(
            service.update_profile(
                actor=ACTOR, display_name=display_name, phone=phone, email=email
            )
        )

    assert uow.committed == {ACTOR.telegram_user_id: profile}
    assert (uow.adds, uow.saves, uow.commits) == (1, 0, 1)


@pytest.mark.parametrize("operation", ["save", "commit"])
def test_profile_persistence_failure_preserves_committed_profile(
    service: IdentityService, uow: ObservableUnitOfWork, operation: str
) -> None:
    registered = register(service)
    profile = replace(registered, phone="+79991234567", email="User@example.com")
    uow.committed[ACTOR.telegram_user_id] = profile
    setattr(uow, f"fail_on_{operation}", True)

    with pytest.raises(RuntimeError, match=f"Injected {operation} failure"):
        run(service.update_profile(actor=ACTOR, display_name="New Name", phone=None))

    assert uow.committed == {ACTOR.telegram_user_id: profile}
    assert run(service.enter(actor=ACTOR, required_versions=REQUIRED)) == EntryResult(
        RegistrationState.REGISTERED_CURRENT, profile
    )
    assert uow.commits == 1


def test_protected_read_allows_current_registered_user_without_contacts(
    service: IdentityService, uow: ObservableUnitOfWork
) -> None:
    registered = register(service)
    assert registered.phone is None and registered.email is None

    run(
        service.authorize_protected_read(
            actor=ACTOR, required_versions=REQUIRED, operation_authorized=True
        )
    )

    assert (uow.saves, uow.commits) == (0, 1)


def test_disclosure_eligibility_denies_unregistered_actor(
    service: IdentityService,
) -> None:
    assert not run(
        service.can_disclose_direct_contact(
            actor=ACTOR, required_disclosure_consent_version="disclosure-v1"
        )
    )


def test_protected_read_denies_unregistered_actor(service: IdentityService) -> None:
    with pytest.raises(UnregisteredUserError):
        run(
            service.authorize_protected_read(
                actor=ACTOR, required_versions=REQUIRED, operation_authorized=True
            )
        )


@pytest.mark.parametrize(
    ("terms", "privacy", "authorized"),
    [
        (None, REQUIRED.privacy_notice_version, True),
        ("terms-v1", REQUIRED.privacy_notice_version, True),
        (REQUIRED.terms_version, None, True),
        (REQUIRED.terms_version, "privacy-v2", True),
        (REQUIRED.terms_version, REQUIRED.privacy_notice_version, False),
    ],
)
def test_protected_read_requires_both_current_legal_records_and_authorization(
    service: IdentityService,
    uow: ObservableUnitOfWork,
    terms: str | None,
    privacy: str | None,
    authorized: bool,
) -> None:
    registered = register(service)
    user = replace(
        registered,
        terms_acceptance=TermsOfServiceAcceptance(terms, NOW) if terms else None,
        privacy_notice_acknowledgment=(
            PrivacyNoticeAcknowledgment(privacy, NOW) if privacy else None
        ),
    )
    uow.committed[ACTOR.telegram_user_id] = user

    with pytest.raises(ProtectedReadAccessDeniedError):
        run(
            service.authorize_protected_read(
                actor=ACTOR, required_versions=REQUIRED, operation_authorized=authorized
            )
        )
    assert uow.committed == {ACTOR.telegram_user_id: user}
    assert (uow.saves, uow.commits) == (0, 1)


@pytest.mark.parametrize("version", ["", " \t ", None, 2])
@pytest.mark.parametrize("registered", [False, True])
def test_disclosure_gate_requires_a_valid_policy_version_before_lookup(
    service: IdentityService,
    uow: ObservableUnitOfWork,
    version: object,
    registered: bool,
) -> None:
    if registered:
        register(service)
    uow.lookups.clear()

    with pytest.raises(IdentityValidationError, match="Policy version"):
        run(
            service.can_disclose_direct_contact(
                actor=ACTOR, required_disclosure_consent_version=cast(str, version)
            )
        )
    assert uow.lookups == []


def test_disclosure_gate_revalidates_current_consent_after_contact_changes(
    service: IdentityService, uow: ObservableUnitOfWork
) -> None:
    def eligible(version: str) -> bool:
        return run(
            service.can_disclose_direct_contact(
                actor=ACTOR, required_disclosure_consent_version=version
            )
        )

    registered = register(service)
    assert not eligible("v1")
    profile = run(
        service.update_profile(actor=ACTOR, phone="+1234567", email="User@example.com")
    )
    assert profile.direct_contact_disclosure_history == ()
    assert not eligible("v1")

    granted = run(
        service.record_direct_contact_disclosure(
            actor=ACTOR,
            target_user_id=registered.user_id,
            claimed_telegram_user_id=ACTOR.telegram_user_id.value,
            action=DirectContactDisclosureAction.GRANTED,
            version="v1",
        )
    )
    assert eligible("v1")
    assert not eligible("v2")
    assert granted.direct_contact_disclosure_history[0].recorded_at == NOW
    renewed = run(
        service.record_direct_contact_disclosure(
            actor=ACTOR, action=DirectContactDisclosureAction.GRANTED, version="v2"
        )
    )
    assert eligible("v2")
    assert eligible(" v2 ")
    assert not eligible("v1")
    assert renewed.direct_contact_disclosure_history[:1] == (
        granted.direct_contact_disclosure_history
    )

    withdrawn = run(
        service.record_direct_contact_disclosure(
            actor=ACTOR, action=DirectContactDisclosureAction.WITHDRAWN, version="v2"
        )
    )
    assert not eligible("v2")
    assert withdrawn.direct_contact_disclosure_history[:2] == (
        renewed.direct_contact_disclosure_history
    )
    assert withdrawn.phone == profile.phone and withdrawn.email == profile.email
    assert withdrawn.user_id == registered.user_id
    assert uow.committed == {ACTOR.telegram_user_id: withdrawn}
    assert (uow.saves, uow.commits) == (4, 5)


def test_withdrawn_disclosure_does_not_block_protected_read_without_contacts(
    service: IdentityService,
) -> None:
    register(service)
    for action in (
        DirectContactDisclosureAction.GRANTED,
        DirectContactDisclosureAction.WITHDRAWN,
    ):
        updated = run(
            service.record_direct_contact_disclosure(
                actor=ACTOR, action=action, version="v1"
            )
        )
        assert updated.phone is None and updated.email is None

    run(
        service.authorize_protected_read(
            actor=ACTOR, required_versions=REQUIRED, operation_authorized=True
        )
    )


@pytest.mark.parametrize("record", ["terms", "privacy"])
def test_legal_renewal_and_withdrawal_preserve_identity_profile_and_disclosure(
    service: IdentityService, uow: ObservableUnitOfWork, record: str
) -> None:
    register(service)
    run(service.update_profile(actor=ACTOR, phone="+1234567", email="User@example.com"))
    original = run(
        service.record_direct_contact_disclosure(
            actor=ACTOR, action=DirectContactDisclosureAction.GRANTED, version="v1"
        )
    )
    renewed_at = NOW + timedelta(hours=1)
    service = IdentityService(
        lambda: uow, user_id_factory=lambda: USER_ID, clock=lambda: renewed_at
    )
    current = RequiredLegalVersions("terms-v3", "privacy-v4")

    run(service.update_legal_records(actor=ACTOR, accepted_terms_version=" terms-v3 "))
    assert run(service.enter(actor=ACTOR, required_versions=current)).state is (
        RegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS
    )
    renewed = run(
        service.update_legal_records(
            actor=ACTOR, acknowledged_privacy_notice_version="privacy-v4"
        )
    )
    assert renewed == replace(
        original,
        terms_acceptance=TermsOfServiceAcceptance("terms-v3", renewed_at),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            "privacy-v4", renewed_at
        ),
        past_terms_acceptances=original.past_terms_acceptances
        + (TermsOfServiceAcceptance(REQUIRED.terms_version, NOW),),
        past_privacy_notice_acknowledgments=original.past_privacy_notice_acknowledgments
        + (PrivacyNoticeAcknowledgment(REQUIRED.privacy_notice_version, NOW),),
    )
    assert run(service.enter(actor=ACTOR, required_versions=current)).state is (
        RegistrationState.REGISTERED_CURRENT
    )
    run(
        service.authorize_protected_read(
            actor=ACTOR, required_versions=current, operation_authorized=True
        )
    )

    if record == "terms":
        cleared = run(
            service.update_legal_records(actor=ACTOR, accepted_terms_version=None)
        )
        assert cleared.terms_acceptance is None
        assert cleared.past_terms_acceptances[-1] == renewed.terms_acceptance
        assert (
            cleared.privacy_notice_acknowledgment
            == renewed.privacy_notice_acknowledgment
        )
    else:
        cleared = run(
            service.update_legal_records(
                actor=ACTOR, acknowledged_privacy_notice_version=None
            )
        )
        assert cleared.privacy_notice_acknowledgment is None
        assert (
            cleared.past_privacy_notice_acknowledgments[-1]
            == renewed.privacy_notice_acknowledgment
        )
        assert cleared.terms_acceptance == renewed.terms_acceptance
    with pytest.raises(ProtectedReadAccessDeniedError):
        run(
            service.authorize_protected_read(
                actor=ACTOR, required_versions=current, operation_authorized=True
            )
        )
    assert cleared.user_id == original.user_id
    assert cleared.telegram_identity == original.telegram_identity
    assert cleared.display_name == original.display_name
    assert cleared.phone == original.phone and cleared.email == original.email
    assert (
        cleared.direct_contact_disclosure_history
        == original.direct_contact_disclosure_history
    )
    assert run(
        service.can_disclose_direct_contact(
            actor=ACTOR, required_disclosure_consent_version="v1"
        )
    )
    assert uow.committed == {ACTOR.telegram_user_id: cleared}

    reinstated = run(
        service.update_legal_records(
            actor=ACTOR,
            accepted_terms_version=current.terms_version,
            acknowledged_privacy_notice_version=current.privacy_notice_version,
        )
    )
    assert reinstated.past_terms_acceptances == cleared.past_terms_acceptances
    assert reinstated.past_privacy_notice_acknowledgments == (
        cleared.past_privacy_notice_acknowledgments
    )
    assert run(service.enter(actor=ACTOR, required_versions=current)) == EntryResult(
        RegistrationState.REGISTERED_CURRENT, reinstated
    )


def change_legal_or_disclosure(
    service: IdentityService,
    *,
    action: DirectContactDisclosureAction | None,
    version: str,
    actor: TrustedTelegramIdentity = ACTOR,
    target_user_id: UserId | None = None,
    claimed_telegram_user_id: int | None = None,
) -> RegisteredUser:
    if action is None:
        return run(
            service.update_legal_records(
                actor=actor,
                target_user_id=target_user_id,
                claimed_telegram_user_id=claimed_telegram_user_id,
                accepted_terms_version=version,
                acknowledged_privacy_notice_version="privacy-v4",
            )
        )
    return run(
        service.record_direct_contact_disclosure(
            actor=actor,
            target_user_id=target_user_id,
            claimed_telegram_user_id=claimed_telegram_user_id,
            action=action,
            version=version,
        )
    )


@pytest.mark.parametrize("action", [None, *DirectContactDisclosureAction])
def test_legal_and_disclosure_mutation_rejects_foreign_target_and_unregistered_actor(
    service: IdentityService,
    uow: ObservableUnitOfWork,
    action: DirectContactDisclosureAction | None,
) -> None:
    with pytest.raises(UnregisteredUserError):
        change_legal_or_disclosure(service, version="v1", action=action)
    registered = register(service)
    other_actor = replace(ACTOR, telegram_user_id=TelegramUserId(76543))
    other_user = replace(
        registered, telegram_identity=other_actor, user_id=UserId(UUID(int=2))
    )
    uow.committed[other_actor.telegram_user_id] = other_user
    committed = uow.committed.copy()
    uow.lookups.clear()

    for target in (other_user.user_id, UserId(UUID(int=3))):
        with pytest.raises(ProfileAccessDeniedError):
            change_legal_or_disclosure(
                service, version="v1", action=action, target_user_id=target
            )
    assert uow.lookups == [ACTOR.telegram_user_id] * 2
    assert uow.committed == committed
    assert (uow.saves, uow.commits) == (0, 1)


def test_consent_mutations_and_gates_reject_spoofing_before_opening_uow() -> None:
    def unexpected_uow() -> IdentityUnitOfWork:
        pytest.fail("A spoofed claim must be rejected before creating a unit of work")

    service = IdentityService(
        unexpected_uow, user_id_factory=lambda: USER_ID, clock=lambda: NOW
    )
    claimed = 54321
    for action in (None, *DirectContactDisclosureAction):
        with pytest.raises(ActorMismatchError):
            change_legal_or_disclosure(
                service, version="v1", action=action, claimed_telegram_user_id=claimed
            )
    with pytest.raises(ActorMismatchError):
        run(
            service.authorize_protected_read(
                actor=ACTOR,
                claimed_telegram_user_id=claimed,
                required_versions=REQUIRED,
                operation_authorized=True,
            )
        )
    with pytest.raises(ActorMismatchError):
        run(
            service.can_disclose_direct_contact(
                actor=ACTOR,
                claimed_telegram_user_id=claimed,
                required_disclosure_consent_version="v1",
            )
        )


@pytest.mark.parametrize("action", [None, *DirectContactDisclosureAction])
@pytest.mark.parametrize("fault", ["version", "clock", "save", "commit"])
def test_consent_mutation_failure_rolls_back_and_allows_retry(
    service: IdentityService,
    uow: ObservableUnitOfWork,
    action: DirectContactDisclosureAction | None,
    fault: str,
) -> None:
    register(service)
    original = run(
        service.record_direct_contact_disclosure(
            actor=ACTOR, action=DirectContactDisclosureAction.GRANTED, version="v1"
        )
    )
    if fault in {"save", "commit"}:
        setattr(uow, f"fail_on_{fault}", True)
        expected_error = RuntimeError
    else:
        expected_error = IdentityValidationError
    faulty_service = (
        IdentityService(
            lambda: uow,
            user_id_factory=lambda: USER_ID,
            clock=lambda: NOW.replace(tzinfo=None),
        )
        if fault == "clock"
        else service
    )

    with pytest.raises(expected_error):
        change_legal_or_disclosure(
            faulty_service, version="  " if fault == "version" else "v2", action=action
        )
    assert uow.committed == {ACTOR.telegram_user_id: original}
    assert run(service.enter(actor=ACTOR, required_versions=REQUIRED)).user == original
    if fault in {"save", "commit"}:
        setattr(uow, f"fail_on_{fault}", False)
    updated = change_legal_or_disclosure(service, version="v2", action=action)
    assert updated != original
    assert uow.committed == {ACTOR.telegram_user_id: updated}


def test_stale_profile_save_cannot_overwrite_committed_withdrawal(
    service: IdentityService, uow: ObservableUnitOfWork
) -> None:
    register(service)
    granted = run(
        service.record_direct_contact_disclosure(
            actor=ACTOR, action=DirectContactDisclosureAction.GRANTED, version="v1"
        )
    )
    profile_uow = in_memory_uow(uow.committed)

    async def compete_for_same_user() -> RegisteredUser:
        async with profile_uow:
            snapshot = await profile_uow.identities.get_by_telegram_user_id(
                ACTOR.telegram_user_id
            )
            assert snapshot == granted
            await profile_uow.identities.save(
                granted.update_profile(actor=ACTOR, phone="+1234567")
            )
            withdrawn = await service.record_direct_contact_disclosure(
                actor=ACTOR,
                action=DirectContactDisclosureAction.WITHDRAWN,
                version="v1",
            )
            with pytest.raises(ConcurrentIdentityUpdateError):
                await profile_uow.commit()
        return withdrawn

    withdrawn = run(compete_for_same_user())
    assert uow.committed == {ACTOR.telegram_user_id: withdrawn}
    updated = run(service.update_profile(actor=ACTOR, phone="+1234567"))
    assert (
        updated.direct_contact_disclosure_history
        == withdrawn.direct_contact_disclosure_history
    )
    assert updated.phone == "+1234567"
