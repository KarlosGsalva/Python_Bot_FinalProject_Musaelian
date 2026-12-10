from asyncio import run
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path
from typing import Protocol
from uuid import UUID

import pytest

from marketplace.identity.application import (
    EntryResult,
    IdentityService,
    IdentityUnitOfWork,
)
from marketplace.identity.domain import (
    ActorMismatchError,
    DuplicateRegistrationError,
    IdentityValidationError,
    PrivacyNoticeAcknowledgment,
    RegisteredUser,
    RegistrationState,
    RequiredLegalRecordsError,
    RequiredLegalVersions,
    TelegramUserId,
    TermsOfServiceAcceptance,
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
