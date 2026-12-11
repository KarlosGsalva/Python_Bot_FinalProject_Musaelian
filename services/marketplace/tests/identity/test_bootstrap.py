from asyncio import run
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path
from typing import Protocol, cast
from uuid import UUID

import pytest

from marketplace.identity.application.authorization import AuthorizationService
from marketplace.identity.application.bootstrap import SuperModeratorBootstrapService
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    ConcurrentIdentityUpdateError,
    IdentityUnitOfWork,
    UnregisteredUserError,
)
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.permissions import (
    ALL_ADMIN_PERMISSIONS,
    AdministrativeAccess,
    AdministrativeRole,
    AdminPermission,
    ProtectedSuperModeratorTargetError,
    SuperModeratorAlreadyExistsError,
    assert_not_protected_super_moderator_target,
    bootstrap_super_moderator,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    ActorMismatchError,
    IdentityValidationError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)

OWNER_ID = UserId(UUID(int=1))
OTHER_ID = UserId(UUID(int=2))
OWNER = TrustedTelegramIdentity(TelegramUserId(12345))
OTHER = TrustedTelegramIdentity(TelegramUserId(67890))
NOW = datetime(2026, 1, 1, tzinfo=UTC)
REQUIRED = RequiredLegalVersions("terms-v2", "privacy-v3")
REGISTERED_OWNER = RegisteredUser(
    user_id=OWNER_ID,
    telegram_identity=OWNER,
    display_name="Project Owner",
    terms_acceptance=TermsOfServiceAcceptance(REQUIRED.terms_version, NOW),
    privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
        REQUIRED.privacy_notice_version, NOW
    ),
)
REGISTERED_OTHER = replace(
    REGISTERED_OWNER,
    user_id=OTHER_ID,
    telegram_identity=OTHER,
    display_name="Other User",
)
SUPER_OWNER = AdministrativeAccess(OWNER_ID, True, ALL_ADMIN_PERMISSIONS)
SUPER_OTHER = AdministrativeAccess(OTHER_ID, True, ALL_ADMIN_PERMISSIONS)
MODERATOR_OWNER = AdministrativeAccess(
    OWNER_ID, permissions=frozenset({AdminPermission.MODERATE_LISTINGS})
)


class ObservableUnitOfWork(IdentityUnitOfWork, Protocol):
    lookups: list[TelegramUserId]
    administrative_access_lookups: list[UserId]
    administrative_access_saves: int
    commits: int


class UnitOfWorkFactory(Protocol):
    def __call__(
        self,
        committed: dict[TelegramUserId, RegisteredUser],
        *,
        administrative_access: dict[UserId, AdministrativeAccess],
        fail_on_access_save: bool = False,
        fail_on_commit: bool = False,
    ) -> ObservableUnitOfWork: ...


# Pytest's importlib mode leaves the test directory off the import path.
in_memory_uow: UnitOfWorkFactory = run_path(
    str(Path(__file__).with_name("in_memory.py"))
)["InMemoryIdentityUnitOfWork"]


class BootstrapFixture:
    def __init__(self) -> None:
        self.users = {OWNER.telegram_user_id: REGISTERED_OWNER}
        self.access: dict[UserId, AdministrativeAccess] = {}

    def new_unit_of_work(
        self, *, fail_on_access_save: bool = False, fail_on_commit: bool = False
    ) -> ObservableUnitOfWork:
        return in_memory_uow(
            self.users,
            administrative_access=self.access,
            fail_on_access_save=fail_on_access_save,
            fail_on_commit=fail_on_commit,
        )


@pytest.fixture
def store() -> BootstrapFixture:
    return BootstrapFixture()


def test_domain_provisions_all_permissions_and_returns_existing_owner() -> None:
    access = bootstrap_super_moderator(
        owner_user=REGISTERED_OWNER,
        configured_owner_telegram_user_id=OWNER.telegram_user_id,
        existing_super_moderator=None,
    )
    assert access == SUPER_OWNER
    assert (
        bootstrap_super_moderator(
            owner_user=REGISTERED_OWNER,
            configured_owner_telegram_user_id=OWNER.telegram_user_id,
            existing_super_moderator=access,
        )
        is access
    )


@pytest.mark.parametrize(
    ("owner", "configured_id", "existing"),
    [
        (OWNER, OWNER.telegram_user_id, None),
        (REGISTERED_OWNER, OWNER.telegram_user_id.value, None),
        (REGISTERED_OWNER, OWNER.telegram_user_id, AdministrativeRole.SUPER_MODERATOR),
        (REGISTERED_OWNER, OWNER.telegram_user_id, MODERATOR_OWNER),
    ],
)
def test_domain_rejects_invalid_bootstrap_inputs(
    owner: object, configured_id: object, existing: object
) -> None:
    with pytest.raises(IdentityValidationError):
        bootstrap_super_moderator(
            owner_user=cast(RegisteredUser, owner),
            configured_owner_telegram_user_id=cast(TelegramUserId, configured_id),
            existing_super_moderator=cast(AdministrativeAccess | None, existing),
        )


def test_domain_rejects_mismatched_trusted_owner() -> None:
    with pytest.raises(ActorMismatchError):
        bootstrap_super_moderator(
            owner_user=REGISTERED_OTHER,
            configured_owner_telegram_user_id=OWNER.telegram_user_id,
            existing_super_moderator=None,
        )


def test_domain_rejects_a_second_supermoderator() -> None:
    with pytest.raises(SuperModeratorAlreadyExistsError):
        bootstrap_super_moderator(
            owner_user=REGISTERED_OTHER,
            configured_owner_telegram_user_id=OTHER.telegram_user_id,
            existing_super_moderator=SUPER_OWNER,
        )


@pytest.mark.parametrize(
    "target", [None, AdministrativeAccess(OWNER_ID), MODERATOR_OWNER]
)
def test_protected_target_guard_permits_ordinary_targets(
    target: AdministrativeAccess | None,
) -> None:
    assert_not_protected_super_moderator_target(target)


def test_protected_target_guard_denies_supermoderator_and_invalid_access() -> None:
    with pytest.raises(ProtectedSuperModeratorTargetError):
        assert_not_protected_super_moderator_target(SUPER_OWNER)
    with pytest.raises(IdentityValidationError):
        assert_not_protected_super_moderator_target(
            cast(AdministrativeAccess, AdministrativeRole.SUPER_MODERATOR)
        )


@pytest.mark.parametrize("existing", [None, MODERATOR_OWNER])
def test_bootstrap_persists_all_permissions_and_retry_skips_writes(
    store: BootstrapFixture, existing: AdministrativeAccess | None
) -> None:
    if existing is not None:
        store.access[OWNER_ID] = existing
    first = store.new_unit_of_work()
    retry = store.new_unit_of_work()
    units = iter([first, retry])
    service = SuperModeratorBootstrapService(
        lambda: next(units), owner_telegram_user_id=OWNER.telegram_user_id
    )

    provisioned = run(service.bootstrap())
    assert provisioned == SUPER_OWNER
    assert provisioned.is_super_moderator
    assert provisioned.role is AdministrativeRole.SUPER_MODERATOR
    assert provisioned.permissions == ALL_ADMIN_PERMISSIONS
    assert run(service.bootstrap()) is provisioned
    assert store.access == {OWNER_ID: provisioned}
    assert first.administrative_access_saves == first.commits == 1
    assert retry.administrative_access_saves == retry.commits == 0
    assert first.lookups == retry.lookups == [OWNER.telegram_user_id]
    assert (
        first.administrative_access_lookups
        == retry.administrative_access_lookups
        == [OWNER_ID]
    )


@pytest.mark.parametrize("configured_id", [None, 12345, "12345"])
def test_bootstrap_rejects_invalid_configuration(
    store: BootstrapFixture, configured_id: object
) -> None:
    with pytest.raises(IdentityValidationError):
        SuperModeratorBootstrapService(
            store.new_unit_of_work,
            owner_telegram_user_id=cast(TelegramUserId, configured_id),
        )


def test_bootstrap_rejects_missing_configuration(store: BootstrapFixture) -> None:
    with pytest.raises(IdentityValidationError):
        SuperModeratorBootstrapService(store.new_unit_of_work)


def test_bootstrap_requires_registration(store: BootstrapFixture) -> None:
    uow = store.new_unit_of_work()
    service = SuperModeratorBootstrapService(
        lambda: uow, owner_telegram_user_id=OTHER.telegram_user_id
    )

    with pytest.raises(UnregisteredUserError):
        run(service.bootstrap())
    assert uow.lookups == [OTHER.telegram_user_id]
    assert uow.administrative_access_lookups == []
    assert uow.administrative_access_saves == uow.commits == 0
    assert store.access == {}
    assert store.users == {OWNER.telegram_user_id: REGISTERED_OWNER}


def test_bootstrap_rechecks_the_configured_owner_binding(
    store: BootstrapFixture,
) -> None:
    store.users[OWNER.telegram_user_id] = REGISTERED_OTHER
    uow = store.new_unit_of_work()
    service = SuperModeratorBootstrapService(
        lambda: uow, owner_telegram_user_id=OWNER.telegram_user_id
    )

    with pytest.raises(ActorMismatchError):
        run(service.bootstrap())
    assert store.access == {}
    assert uow.administrative_access_saves == uow.commits == 0


def test_bootstrap_denies_replacement_via_different_owner_configuration(
    store: BootstrapFixture,
) -> None:
    store.users[OTHER.telegram_user_id] = REGISTERED_OTHER
    store.access[OWNER_ID] = SUPER_OWNER
    uow = store.new_unit_of_work()
    service = SuperModeratorBootstrapService(
        lambda: uow, owner_telegram_user_id=OTHER.telegram_user_id
    )

    with pytest.raises(SuperModeratorAlreadyExistsError):
        run(service.bootstrap())
    assert store.access == {OWNER_ID: SUPER_OWNER}
    assert uow.administrative_access_saves == uow.commits == 0


@pytest.mark.parametrize("existing", [None, MODERATOR_OWNER], ids=["new", "upgrade"])
@pytest.mark.parametrize("fail_at_save", [True, False], ids=["save", "commit"])
def test_bootstrap_failure_rolls_back_staged_access(
    store: BootstrapFixture, fail_at_save: bool, existing: AdministrativeAccess | None
) -> None:
    if existing is not None:
        store.access[OWNER_ID] = existing
    before = store.access.copy()
    uow = store.new_unit_of_work(
        fail_on_access_save=fail_at_save, fail_on_commit=not fail_at_save
    )
    failing = SuperModeratorBootstrapService(
        lambda: uow, owner_telegram_user_id=OWNER.telegram_user_id
    )

    with pytest.raises(RuntimeError, match="Injected .* failure"):
        run(failing.bootstrap())
    assert store.access == before
    assert uow.administrative_access_saves == 1
    assert uow.commits == 0

    async def verify_rolled_back() -> None:
        async with uow:
            assert await uow.administrative_access.get_super_moderator() is None
            assert await uow.administrative_access.get_by_user_id(OWNER_ID) is existing

    run(verify_rolled_back())
    retry = SuperModeratorBootstrapService(
        store.new_unit_of_work, owner_telegram_user_id=OWNER.telegram_user_id
    )
    assert run(retry.bootstrap()) == SUPER_OWNER


@pytest.mark.parametrize(
    ("same_owner", "conflict"),
    [(False, SuperModeratorAlreadyExistsError), (True, ConcurrentIdentityUpdateError)],
    ids=["different-owner", "same-owner"],
)
def test_concurrent_bootstraps_keep_the_first_committed_owner(
    store: BootstrapFixture,
    monkeypatch: pytest.MonkeyPatch,
    same_owner: bool,
    conflict: type[Exception],
) -> None:
    store.users[OTHER.telegram_user_id] = REGISTERED_OTHER
    pending_uow = store.new_unit_of_work()
    original_commit = pending_uow.commit
    pending = SuperModeratorBootstrapService(
        lambda: pending_uow, owner_telegram_user_id=OWNER.telegram_user_id
    )
    winner = OWNER if same_owner else OTHER
    competing = SuperModeratorBootstrapService(
        store.new_unit_of_work, owner_telegram_user_id=winner.telegram_user_id
    )
    expected = SUPER_OWNER if same_owner else SUPER_OTHER

    async def commit_after_competing_bootstrap() -> None:
        assert store.access == {}
        assert await competing.bootstrap() == expected
        await original_commit()

    monkeypatch.setattr(pending_uow, "commit", commit_after_competing_bootstrap)
    with pytest.raises(conflict):
        run(pending.bootstrap())
    assert store.access == {expected.user_id: expected}
    assert pending_uow.administrative_access_saves == 1
    assert pending_uow.commits == 0

    retry_uow = store.new_unit_of_work()
    retry = SuperModeratorBootstrapService(
        lambda: retry_uow, owner_telegram_user_id=OWNER.telegram_user_id
    )
    if same_owner:
        assert run(retry.bootstrap()) == expected
    else:
        with pytest.raises(SuperModeratorAlreadyExistsError):
            run(retry.bootstrap())
    assert retry_uow.administrative_access_saves == retry_uow.commits == 0


def test_repository_rejects_replacing_an_existing_supermoderator(
    store: BootstrapFixture,
) -> None:
    store.users[OTHER.telegram_user_id] = REGISTERED_OTHER
    store.access[OWNER_ID] = SUPER_OWNER

    async def attempt_replacement() -> None:
        async with store.new_unit_of_work() as uow:
            with pytest.raises(ProtectedSuperModeratorTargetError):
                await uow.administrative_access.save(MODERATOR_OWNER)
            with pytest.raises(SuperModeratorAlreadyExistsError):
                await uow.administrative_access.save(SUPER_OTHER)

    run(attempt_replacement())
    assert store.access == {OWNER_ID: SUPER_OWNER}


@pytest.mark.parametrize("existing_supermoderator", [False, True])
def test_public_identity_operations_cannot_grant_or_replace_supermoderator(
    store: BootstrapFixture, existing_supermoderator: bool
) -> None:
    if existing_supermoderator:
        bootstrap = SuperModeratorBootstrapService(
            store.new_unit_of_work, owner_telegram_user_id=OWNER.telegram_user_id
        )
        run(bootstrap.bootstrap())
    before = store.access.copy()
    service = IdentityService(
        store.new_unit_of_work, user_id_factory=lambda: OTHER_ID, clock=lambda: NOW
    )

    async def register_and_update() -> None:
        await service.enter(actor=OTHER, required_versions=REQUIRED)
        await service.register(
            actor=OTHER,
            display_name="Other User",
            accepted_terms_version=REQUIRED.terms_version,
            acknowledged_privacy_notice_version=REQUIRED.privacy_notice_version,
            required_versions=REQUIRED,
        )
        await service.update_profile(actor=OWNER, display_name="Updated Owner")

    run(register_and_update())
    assert store.access == before


def test_bootstrapped_owner_has_admin_permissions_and_contextual_owner_limits(
    store: BootstrapFixture,
) -> None:
    bootstrap = SuperModeratorBootstrapService(
        store.new_unit_of_work, owner_telegram_user_id=OWNER.telegram_user_id
    )
    run(bootstrap.bootstrap())
    authorization = AuthorizationService(store.new_unit_of_work)

    async def verify_authorization() -> None:
        for permission in AdminPermission:
            assert (
                await authorization.authorize_administrative_action(
                    actor=OWNER, permission=permission, required_versions=REQUIRED
                )
                is REGISTERED_OWNER
            )
        with pytest.raises(AuthorizationDeniedError):
            await authorization.authorize_resource_owner_action(
                actor=OWNER, resource_owner_user_id=OTHER_ID, required_versions=REQUIRED
            )

    run(verify_authorization())
