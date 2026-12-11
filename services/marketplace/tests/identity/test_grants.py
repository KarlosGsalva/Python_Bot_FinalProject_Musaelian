"""ID-007, AC-ID-09/13/14/19: atomic grants and authoritative revocation."""

from asyncio import run
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path
from typing import Protocol, cast
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from marketplace.identity.application.authorization import AuthorizationService
from marketplace.identity.application.grants import ModeratorGrantService
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    ConcurrentIdentityUpdateError,
    IdentityUnitOfWork,
    PermissionAuditRepository,
    UnregisteredUserError,
)
from marketplace.identity.domain.grants import (
    PermissionAuditAction,
    PermissionAuditRecord,
    PermissionChangeResult,
)
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.permissions import (
    ALL_ADMIN_PERMISSIONS,
    SUPER_MODERATOR_ONLY_PERMISSIONS,
    AdministrativeAccess,
    AdministrativeRole,
    AdminPermission,
    ProtectedSuperModeratorTargetError,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    ActorMismatchError,
    IdentityValidationError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)


class ObservableAudits(PermissionAuditRepository, Protocol):
    adds: int


class ObservableUnitOfWork(IdentityUnitOfWork, Protocol):
    administrative_access_lookups: list[UserId]
    administrative_access_saves: int
    commits: int
    fail_on_commit: bool

    @property
    def permission_audits(self) -> ObservableAudits: ...


class UnitOfWorkFactory(Protocol):
    def __call__(
        self,
        committed: dict[TelegramUserId, RegisteredUser],
        *,
        administrative_access: dict[UserId, AdministrativeAccess],
        permission_audits: list[PermissionAuditRecord],
        fail_on_access_save: bool = False,
        fail_on_audit_add: bool = False,
        fail_on_commit: bool = False,
    ) -> ObservableUnitOfWork: ...


# Pytest importlib mode leaves the test directory off the import path.
in_memory_uow: UnitOfWorkFactory = run_path(
    str(Path(__file__).with_name("in_memory.py"))
)["InMemoryIdentityUnitOfWork"]

NOW = datetime(2026, 1, 1, tzinfo=UTC)
REQUIRED = RequiredLegalVersions("terms-v2", "privacy-v2")
LISTINGS = frozenset({AdminPermission.MODERATE_LISTINGS})
REVIEWS = frozenset({AdminPermission.MODERATE_REVIEWS})
BOTH = LISTINGS | REVIEWS
GRANT = PermissionAuditAction.GRANT
REVOKE = PermissionAuditAction.REVOKE


def registered(number: int) -> RegisteredUser:
    return RegisteredUser(
        user_id=UserId(UUID(int=number)),
        telegram_identity=TrustedTelegramIdentity(TelegramUserId(number)),
        display_name=f"User {number}",
        terms_acceptance=TermsOfServiceAcceptance(REQUIRED.terms_version, NOW),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            REQUIRED.privacy_notice_version, NOW
        ),
    )


OWNER, TARGET, OTHER = registered(1), registered(2), registered(3)
REGISTERED_TARGET = registered(5)
SUPER = AdministrativeAccess(OWNER.user_id, True, ALL_ADMIN_PERMISSIONS)


class GrantFixture:
    def __init__(self) -> None:
        self.users = {
            user.telegram_identity.telegram_user_id: user
            for user in (OWNER, TARGET, OTHER, REGISTERED_TARGET)
        }
        self.access = {OWNER.user_id: SUPER}
        self.audits: list[PermissionAuditRecord] = []
        self.units: list[ObservableUnitOfWork] = []
        self.now: datetime = NOW
        self.service = ModeratorGrantService(self.new_unit, clock=lambda: self.now)

    def new_unit(self) -> ObservableUnitOfWork:
        unit = in_memory_uow(
            self.users, administrative_access=self.access, permission_audits=self.audits
        )
        self.units.append(unit)
        return unit

    def change(
        self,
        action: PermissionAuditAction = GRANT,
        permissions: frozenset[AdminPermission] = LISTINGS,
        *,
        actor: TrustedTelegramIdentity = OWNER.telegram_identity,
        target: UserId = TARGET.user_id,
        reason: str = "  Rotation  ",
        claim: int | None = None,
    ) -> PermissionChangeResult:
        operation = (
            self.service.grant_permissions
            if action is GRANT
            else self.service.revoke_permissions
        )
        return run(
            operation(
                actor=actor,
                target_user_id=target,
                permissions=permissions,
                reason=reason,
                required_versions=REQUIRED,
                claimed_telegram_user_id=claim,
            )
        )

    def assert_no_writes(self) -> None:
        unit = self.units[-1]
        assert (
            unit.administrative_access_saves
            == unit.permission_audits.adds
            == unit.commits
            == 0
        )


@pytest.fixture
def grants() -> GrantFixture:
    return GrantFixture()


def test_only_effective_changes_are_recorded(grants: GrantFixture) -> None:
    expected = []
    for action, requested, delta, remaining in [
        (GRANT, LISTINGS, LISTINGS, LISTINGS),
        (GRANT, BOTH, REVIEWS, BOTH),
        (REVOKE, LISTINGS, LISTINGS, REVIEWS),
        (REVOKE, BOTH, REVIEWS, frozenset()),
    ]:
        result = grants.change(action, requested, claim=1)
        record = PermissionAuditRecord(
            OWNER.user_id, TARGET.user_id, action, delta, "Rotation", NOW
        )
        expected.append(record)
        assert grants.audits == expected
        assert result.audit_record == record
        assert grants.access[TARGET.user_id] == result.access
        assert result.access.permissions == remaining
        assert result.access.role is (
            AdministrativeRole.MODERATOR if remaining else AdministrativeRole.NONE
        )
        assert grants.units[-1].commits == 1


@pytest.mark.parametrize("action", [GRANT, REVOKE])
def test_no_op_skips_writes_and_commit(
    grants: GrantFixture, action: PermissionAuditAction
) -> None:
    initial = grants.change()
    result = grants.change(action, LISTINGS if action is GRANT else REVIEWS)
    assert result == PermissionChangeResult(initial.access, None)
    grants.assert_no_writes()
    assert grants.audits == [initial.audit_record]


def test_revoke_without_access_does_not_create_a_row(grants: GrantFixture) -> None:
    result = grants.change(REVOKE)
    assert result == PermissionChangeResult(AdministrativeAccess(TARGET.user_id), None)
    grants.assert_no_writes()
    assert TARGET.user_id not in grants.access
    assert grants.audits == []


def test_next_authorization_observes_partial_revocation(grants: GrantFixture) -> None:
    authorization = AuthorizationService(grants.new_unit)

    def authorize(permission: AdminPermission) -> RegisteredUser:
        return run(
            authorization.authorize_administrative_action(
                actor=TARGET.telegram_identity,
                permission=permission,
                required_versions=REQUIRED,
            )
        )

    grants.change(GRANT, BOTH)
    assert authorize(AdminPermission.MODERATE_LISTINGS) == TARGET
    grants.change(REVOKE, LISTINGS)
    with pytest.raises(AuthorizationDeniedError):
        authorize(AdminPermission.MODERATE_LISTINGS)
    assert authorize(AdminPermission.MODERATE_REVIEWS) == TARGET


@pytest.mark.parametrize("actor", [OWNER, TARGET, OTHER])
def test_no_self_escalation(grants: GrantFixture, actor: RegisteredUser) -> None:
    grants.change()
    before = grants.access.copy(), grants.audits.copy()
    with pytest.raises(PermissionError):
        grants.change(
            GRANT, REVIEWS, actor=actor.telegram_identity, target=actor.user_id
        )
    grants.assert_no_writes()
    assert (grants.access, grants.audits) == before


@pytest.mark.parametrize("actor", [TARGET, OTHER])
@pytest.mark.parametrize("action", [GRANT, REVOKE])
@pytest.mark.parametrize(
    "target_id", [UserId(UUID(int=4)), REGISTERED_TARGET.user_id, OWNER.user_id]
)
def test_unauthorized_management_never_looks_up_target(
    grants: GrantFixture,
    actor: RegisteredUser,
    action: PermissionAuditAction,
    target_id: UserId,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grants.change()
    before = grants.access.copy(), grants.audits.copy()
    unit = grants.new_unit()
    lookup = AsyncMock(wraps=unit.identities.get_by_user_id)
    monkeypatch.setattr(unit.identities, "get_by_user_id", lookup)
    grants.service = ModeratorGrantService(lambda: unit, clock=lambda: NOW)
    with pytest.raises(
        AuthorizationDeniedError, match="^Moderator management permission is required$"
    ):
        grants.change(action, BOTH, actor=actor.telegram_identity, target=target_id)
    lookup.assert_not_called()
    assert unit.administrative_access_lookups == [actor.user_id]
    grants.assert_no_writes()
    assert (grants.access, grants.audits) == before


@pytest.mark.parametrize("action", [GRANT, REVOKE])
@pytest.mark.parametrize(
    "permissions", [LISTINGS, SUPER_MODERATOR_ONLY_PERMISSIONS, ALL_ADMIN_PERMISSIONS]
)
def test_authorized_manager_cannot_change_super_moderator(
    grants: GrantFixture,
    action: PermissionAuditAction,
    permissions: frozenset[AdminPermission],
) -> None:
    grants.change()
    before = grants.access.copy(), grants.audits.copy()
    with pytest.raises(ProtectedSuperModeratorTargetError):
        grants.change(action, permissions, target=OWNER.user_id)
    grants.assert_no_writes()
    assert (grants.access, grants.audits) == before


@pytest.mark.parametrize("permission", list(SUPER_MODERATOR_ONLY_PERMISSIONS))
def test_non_delegable_request_rejected_in_full(
    grants: GrantFixture, permission: AdminPermission
) -> None:
    with pytest.raises(IdentityValidationError):
        grants.change(GRANT, LISTINGS | frozenset({permission}))
    grants.assert_no_writes()
    assert grants.access == {OWNER.user_id: SUPER}
    assert grants.audits == []


@pytest.mark.parametrize("action", [GRANT, REVOKE])
def test_spoofing_and_invalid_actors_rejected_before_unit_of_work(
    grants: GrantFixture, action: PermissionAuditAction
) -> None:
    with pytest.raises(ActorMismatchError):
        grants.change(action, claim=2)
    with pytest.raises(ActorMismatchError):
        grants.change(action, claim=True)
    with pytest.raises(IdentityValidationError):
        grants.change(action, actor=cast(TrustedTelegramIdentity, object()))
    assert not grants.units


@pytest.mark.parametrize("missing", [OWNER, TARGET])
def test_both_users_must_be_registered(
    grants: GrantFixture, missing: RegisteredUser
) -> None:
    del grants.users[missing.telegram_identity.telegram_user_id]
    with pytest.raises(UnregisteredUserError):
        grants.change()
    grants.assert_no_writes()
    assert grants.access == {OWNER.user_id: SUPER}
    assert grants.audits == []


@pytest.mark.parametrize(
    "actor",
    [
        replace(OWNER, terms_acceptance=None),
        replace(OWNER, privacy_notice_acknowledgment=None),
        replace(OWNER, terms_acceptance=TermsOfServiceAcceptance("old", NOW)),
        replace(
            OWNER, privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("old", NOW)
        ),
    ],
)
def test_current_legal_records_rechecked(
    grants: GrantFixture, actor: RegisteredUser
) -> None:
    first = grants.change()
    grants.users[OWNER.telegram_identity.telegram_user_id] = actor
    with pytest.raises(AuthorizationDeniedError):
        grants.change(REVOKE)
    grants.assert_no_writes()
    assert grants.access[TARGET.user_id] == first.access
    assert grants.audits == [first.audit_record]


@pytest.mark.parametrize("action", [GRANT, REVOKE])
@pytest.mark.parametrize("invalid", [frozenset(), set(LISTINGS), frozenset({1})])
def test_invalid_permissions(
    grants: GrantFixture, action: PermissionAuditAction, invalid: object
) -> None:
    with pytest.raises(IdentityValidationError):
        grants.change(action, cast(frozenset[AdminPermission], invalid))
    grants.assert_no_writes()
    assert grants.access == {OWNER.user_id: SUPER}
    assert grants.audits == []


@pytest.mark.parametrize("action", [GRANT, REVOKE])
@pytest.mark.parametrize("reason", [None, " ", "x" * 501, "text\n"])
def test_reason_required_even_on_no_op(
    grants: GrantFixture, action: PermissionAuditAction, reason: object
) -> None:
    with pytest.raises(IdentityValidationError):
        grants.change(action, reason=cast(str, reason))
    grants.assert_no_writes()
    assert grants.access == {OWNER.user_id: SUPER}
    assert grants.audits == []


@pytest.mark.parametrize("action", [GRANT, REVOKE])
def test_invalid_clock_rejected(
    grants: GrantFixture, action: PermissionAuditAction
) -> None:
    grants.now = NOW.replace(tzinfo=None)
    with pytest.raises(IdentityValidationError):
        grants.change(action)
    grants.assert_no_writes()
    assert grants.access == {OWNER.user_id: SUPER}
    assert grants.audits == []


def test_invalid_legal_requirements_cannot_bypass_registration_state(
    grants: GrantFixture,
) -> None:
    with pytest.raises(IdentityValidationError):
        run(
            grants.service.grant_permissions(
                actor=OWNER.telegram_identity,
                target_user_id=TARGET.user_id,
                permissions=LISTINGS,
                reason="Rotation",
                required_versions=cast(RequiredLegalVersions, object()),
            )
        )
    assert grants.access == {OWNER.user_id: SUPER}
    assert grants.audits == []


def test_invalid_target_id(grants: GrantFixture) -> None:
    with pytest.raises(IdentityValidationError):
        grants.change(target=cast(UserId, TARGET.user_id.value))
    assert grants.access == {OWNER.user_id: SUPER}
    assert grants.audits == []


@pytest.mark.parametrize(
    "fault", ["fail_on_access_save", "fail_on_audit_add", "fail_on_commit"]
)
@pytest.mark.parametrize("action", [GRANT, REVOKE])
def test_failure_rolls_back_access_and_audit(
    grants: GrantFixture, fault: str, action: PermissionAuditAction
) -> None:
    first = grants.change()
    unit = in_memory_uow(
        grants.users,
        administrative_access=grants.access,
        permission_audits=grants.audits,
        **{fault: True},
    )
    grants.service = ModeratorGrantService(lambda: unit, clock=lambda: NOW)
    with pytest.raises(RuntimeError, match="Injected"):
        grants.change(action, BOTH)
    assert unit.commits == 0
    assert grants.access[TARGET.user_id] == first.access
    assert grants.audits == [first.audit_record]

    async def commit_empty_transaction() -> None:
        async with unit:
            unit.fail_on_commit = False
            await unit.commit()

    run(commit_empty_transaction())
    assert grants.access[TARGET.user_id] == first.access
    assert grants.audits == [first.audit_record]


def test_competing_revocation_prevents_stale_grant_and_audit(
    grants: GrantFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = grants.change()
    pending = grants.new_unit()
    original_commit = pending.commit
    competing = grants.service

    async def commit_after_revocation() -> None:
        await competing.revoke_permissions(
            actor=OWNER.telegram_identity,
            target_user_id=TARGET.user_id,
            permissions=LISTINGS,
            reason="End of shift",
            required_versions=REQUIRED,
        )
        await original_commit()

    monkeypatch.setattr(pending, "commit", commit_after_revocation)
    grants.service = ModeratorGrantService(lambda: pending, clock=lambda: NOW)
    with pytest.raises(ConcurrentIdentityUpdateError):
        grants.change(GRANT, REVIEWS, reason="New shift")
    assert grants.access[TARGET.user_id] == AdministrativeAccess(TARGET.user_id)
    assert grants.audits == [
        first.audit_record,
        PermissionAuditRecord(
            OWNER.user_id, TARGET.user_id, REVOKE, LISTINGS, "End of shift", NOW
        ),
    ]
