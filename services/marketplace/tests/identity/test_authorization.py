from asyncio import run
from collections.abc import Callable, Coroutine
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path
from typing import Protocol, cast
from uuid import UUID

import pytest

from marketplace.identity.application.authorization import AuthorizationService
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    IdentityUnitOfWork,
    UnregisteredUserError,
)
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.permissions import (
    ALL_ADMIN_PERMISSIONS,
    AdministrativeAccess,
    AdminPermission,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    ActorMismatchError,
    IdentityValidationError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)

ACTOR = TrustedTelegramIdentity(TelegramUserId(12345))
ACTOR_ID = UserId(UUID(int=1))
OTHER_ID = UserId(UUID(int=2))
REQUIRED = RequiredLegalVersions("terms-v2", "privacy-v3")
NOW = datetime(2026, 1, 1, tzinfo=UTC)
LISTINGS = AdminPermission.MODERATE_LISTINGS
DISPUTES = AdminPermission.RESOLVE_DISPUTES
REGISTERED = RegisteredUser(
    user_id=ACTOR_ID,
    telegram_identity=ACTOR,
    display_name="Registered Actor",
    terms_acceptance=TermsOfServiceAcceptance(REQUIRED.terms_version, NOW),
    privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
        REQUIRED.privacy_notice_version, NOW
    ),
)


class ObservableUnitOfWork(IdentityUnitOfWork, Protocol):
    lookups: list[TelegramUserId]
    administrative_access_lookups: list[UserId]
    commits: int


class UnitOfWorkFactory(Protocol):
    def __call__(
        self,
        committed: dict[TelegramUserId, RegisteredUser],
        *,
        administrative_access: dict[UserId, AdministrativeAccess],
    ) -> ObservableUnitOfWork: ...


# Pytest's importlib mode leaves the test directory off the import path.
in_memory_uow: UnitOfWorkFactory = run_path(
    str(Path(__file__).with_name("in_memory.py"))
)["InMemoryIdentityUnitOfWork"]


class AuthorizationFixture:
    def __init__(self) -> None:
        self.users = {ACTOR.telegram_user_id: REGISTERED}
        self.access: dict[UserId, AdministrativeAccess] = {}
        self.units_of_work: list[ObservableUnitOfWork] = []
        self.service = AuthorizationService(self.new_unit_of_work)

    def new_unit_of_work(self) -> ObservableUnitOfWork:
        uow = in_memory_uow(self.users, administrative_access=self.access)
        self.units_of_work.append(uow)
        return uow

    def grant(self, permission: AdminPermission) -> None:
        self.access[ACTOR_ID] = AdministrativeAccess(
            ACTOR_ID, permissions=frozenset({permission})
        )

    def authorize_admin(self, permission: AdminPermission = LISTINGS) -> RegisteredUser:
        return run(
            self.service.authorize_administrative_action(
                actor=ACTOR, permission=permission, required_versions=REQUIRED
            )
        )


@pytest.fixture
def authorization() -> AuthorizationFixture:
    return AuthorizationFixture()


def test_admin_action_requires_registration_even_with_grant(
    authorization: AuthorizationFixture,
) -> None:
    authorization.grant(LISTINGS)
    authorization.users.clear()

    with pytest.raises(UnregisteredUserError):
        authorization.authorize_admin()
    assert authorization.units_of_work[0].administrative_access_lookups == []


@pytest.mark.parametrize(
    "user",
    [
        replace(REGISTERED, terms_acceptance=TermsOfServiceAcceptance("terms-v1", NOW)),
        replace(REGISTERED, terms_acceptance=None),
        replace(
            REGISTERED,
            privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
                "privacy-v2", NOW
            ),
        ),
        replace(REGISTERED, privacy_notice_acknowledgment=None),
    ],
)
def test_admin_action_requires_both_current_legal_records(
    authorization: AuthorizationFixture, user: RegisteredUser
) -> None:
    authorization.grant(LISTINGS)
    assert authorization.authorize_admin() is REGISTERED
    authorization.users[ACTOR.telegram_user_id] = user

    with pytest.raises(AuthorizationDeniedError):
        authorization.authorize_admin()
    assert authorization.units_of_work[-1].administrative_access_lookups == []


def test_admin_action_denies_an_ordinary_user(
    authorization: AuthorizationFixture,
) -> None:
    with pytest.raises(AuthorizationDeniedError):
        authorization.authorize_admin()
    authorization.access[ACTOR_ID] = AdministrativeAccess(ACTOR_ID)
    with pytest.raises(AuthorizationDeniedError):
        authorization.authorize_admin()


@pytest.mark.parametrize(
    "permission", [DISPUTES, AdminPermission.ACCESS_PRIVATE_BOT_FEEDBACK]
)
def test_admin_action_requires_its_specific_permission(
    authorization: AuthorizationFixture, permission: AdminPermission
) -> None:
    authorization.grant(LISTINGS)
    assert authorization.authorize_admin() is REGISTERED
    with pytest.raises(AuthorizationDeniedError):
        authorization.authorize_admin(permission)


def test_admin_action_denies_grant_for_another_user(
    authorization: AuthorizationFixture,
) -> None:
    authorization.access[ACTOR_ID] = AdministrativeAccess(
        OTHER_ID, True, ALL_ADMIN_PERMISSIONS
    )
    with pytest.raises(AuthorizationDeniedError):
        authorization.authorize_admin()


def test_admin_action_denies_revoked_permissions_on_next_operation(
    authorization: AuthorizationFixture,
) -> None:
    authorization.grant(LISTINGS)
    assert authorization.authorize_admin() is REGISTERED
    authorization.grant(DISPUTES)

    with pytest.raises(AuthorizationDeniedError):
        authorization.authorize_admin()
    assert authorization.authorize_admin(DISPUTES) is REGISTERED
    assert len(authorization.units_of_work) == 3
    for uow in authorization.units_of_work:
        assert uow.lookups == [ACTOR.telegram_user_id]
        assert uow.administrative_access_lookups == [ACTOR_ID]
        assert uow.commits == 0


def test_admin_action_rejects_spoofing_before_opening_unit_of_work(
    authorization: AuthorizationFixture,
) -> None:
    with pytest.raises(ActorMismatchError):
        run(
            authorization.service.authorize_administrative_action(
                actor=ACTOR,
                permission=LISTINGS,
                required_versions=REQUIRED,
                claimed_telegram_user_id=ACTOR.telegram_user_id.value + 1,
            )
        )
    assert authorization.units_of_work == []


def test_admin_action_rejects_a_bare_telegram_id(
    authorization: AuthorizationFixture,
) -> None:
    with pytest.raises(IdentityValidationError):
        run(
            authorization.service.authorize_administrative_action(
                actor=cast(TrustedTelegramIdentity, ACTOR.telegram_user_id),
                permission=LISTINGS,
                required_versions=REQUIRED,
            )
        )
    assert authorization.units_of_work == []


def test_invalid_permission_is_rejected_before_authoritative_lookup(
    authorization: AuthorizationFixture,
) -> None:
    invalid_permission = cast(AdminPermission, "MODERATE_LISTINGS")
    with pytest.raises(IdentityValidationError):
        authorization.authorize_admin(invalid_permission)
    with pytest.raises(IdentityValidationError):
        run(
            authorization.service.authorize_owner_or_admin_action(
                actor=ACTOR,
                resource_owner_user_id=ACTOR_ID,
                admin_permission=invalid_permission,
                required_versions=REQUIRED,
            )
        )
    assert authorization.units_of_work == []


def test_registration_lookup_cannot_change_the_trusted_actor(
    authorization: AuthorizationFixture,
) -> None:
    authorization.grant(LISTINGS)
    authorization.users[ACTOR.telegram_user_id] = replace(
        REGISTERED, telegram_identity=TrustedTelegramIdentity(TelegramUserId(56789))
    )
    with pytest.raises(ActorMismatchError):
        authorization.authorize_admin()
    assert authorization.units_of_work[0].administrative_access_lookups == []


def test_same_user_can_own_one_resource_and_participate_in_another(
    authorization: AuthorizationFixture,
) -> None:
    service = authorization.service
    assert (
        run(
            service.authorize_resource_owner_action(
                actor=ACTOR, resource_owner_user_id=ACTOR_ID, required_versions=REQUIRED
            )
        )
        is REGISTERED
    )
    assert (
        run(
            service.authorize_resource_participant_action(
                actor=ACTOR,
                participant_user_ids=frozenset({OTHER_ID, ACTOR_ID}),
                required_versions=REQUIRED,
            )
        )
        is REGISTERED
    )
    assert all(
        not uow.administrative_access_lookups for uow in authorization.units_of_work
    )


@pytest.mark.parametrize("is_super_moderator", [False, True])
def test_foreign_resources_require_the_actors_own_relationship(
    authorization: AuthorizationFixture, is_super_moderator: bool
) -> None:
    if is_super_moderator:
        authorization.access[ACTOR_ID] = AdministrativeAccess(
            ACTOR_ID, True, ALL_ADMIN_PERMISSIONS
        )
    service = authorization.service
    with pytest.raises(AuthorizationDeniedError):
        run(
            service.authorize_resource_owner_action(
                actor=ACTOR, resource_owner_user_id=OTHER_ID, required_versions=REQUIRED
            )
        )
    with pytest.raises(AuthorizationDeniedError):
        run(
            service.authorize_resource_participant_action(
                actor=ACTOR,
                participant_user_ids=frozenset({OTHER_ID}),
                required_versions=REQUIRED,
            )
        )
    assert all(
        not uow.administrative_access_lookups for uow in authorization.units_of_work
    )


def test_resource_checks_reject_spoofing_and_require_current_legal_records(
    authorization: AuthorizationFixture,
) -> None:
    service = authorization.service
    operations: list[
        Callable[[int | None], Coroutine[object, object, RegisteredUser]]
    ] = [
        lambda claimed_id: service.authorize_resource_owner_action(
            actor=ACTOR,
            resource_owner_user_id=ACTOR_ID,
            required_versions=REQUIRED,
            claimed_telegram_user_id=claimed_id,
        ),
        lambda claimed_id: service.authorize_resource_participant_action(
            actor=ACTOR,
            participant_user_ids=frozenset({ACTOR_ID}),
            required_versions=REQUIRED,
            claimed_telegram_user_id=claimed_id,
        ),
        lambda claimed_id: service.authorize_owner_or_admin_action(
            actor=ACTOR,
            resource_owner_user_id=ACTOR_ID,
            admin_permission=LISTINGS,
            required_versions=REQUIRED,
            claimed_telegram_user_id=claimed_id,
        ),
    ]

    for operation in operations:
        with pytest.raises(ActorMismatchError):
            run(operation(ACTOR.telegram_user_id.value + 1))
    assert authorization.units_of_work == []

    authorization.users[ACTOR.telegram_user_id] = replace(
        REGISTERED, privacy_notice_acknowledgment=None
    )
    for operation in operations:
        with pytest.raises(AuthorizationDeniedError):
            run(operation(None))

    authorization.users.clear()
    for operation in operations:
        with pytest.raises(UnregisteredUserError):
            run(operation(None))


@pytest.mark.parametrize(
    ("owner", "granted_permission", "allowed"),
    [
        (ACTOR_ID, None, True),
        (OTHER_ID, LISTINGS, True),
        (OTHER_ID, DISPUTES, False),
        (OTHER_ID, None, False),
    ],
)
def test_owner_or_admin_enforces_the_requested_permission_for_nonowners(
    authorization: AuthorizationFixture,
    owner: UserId,
    granted_permission: AdminPermission | None,
    allowed: bool,
) -> None:
    if granted_permission is not None:
        authorization.grant(granted_permission)

    operation = authorization.service.authorize_owner_or_admin_action(
        actor=ACTOR,
        resource_owner_user_id=owner,
        admin_permission=LISTINGS,
        required_versions=REQUIRED,
        claimed_telegram_user_id=ACTOR.telegram_user_id.value,
    )
    if allowed:
        assert run(operation) is REGISTERED
    else:
        with pytest.raises(AuthorizationDeniedError):
            run(operation)
    expected_lookups = [] if owner == ACTOR_ID else [ACTOR_ID]
    assert (
        authorization.units_of_work[0].administrative_access_lookups == expected_lookups
    )
