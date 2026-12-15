"""ID-007, ID-010 and the DB3 commit gate on disposable PostgreSQL."""

import asyncio
import os
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from psycopg.errors import CheckViolation, ForeignKeyViolation, InsufficientPrivilege
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine

from marketplace.db.engine import create_database_engine, create_session_factory
from marketplace.db.settings import DatabaseSettings, migration_url_from_env
from marketplace.identity.application.authorization import AuthorizationService
from marketplace.identity.application.bootstrap import SuperModeratorBootstrapService
from marketplace.identity.application.grants import ModeratorGrantService
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    ConcurrentIdentityUpdateError,
    UnregisteredUserError,
)
from marketplace.identity.application.service import IdentityService
from marketplace.identity.bootstrap import run_bootstrap
from marketplace.identity.domain.grants import PermissionChangeResult
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.permissions import (
    ALL_ADMIN_PERMISSIONS,
    AdministrativeAccess,
    AdminPermission,
    ProtectedSuperModeratorTargetError,
    SuperModeratorAlreadyExistsError,
    has_administrative_permission,
)
from marketplace.identity.domain.values import (
    IdentityValidationError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.identity.infrastructure.uow import PostgresIdentityUnitOfWork

pytestmark = pytest.mark.postgres

NOW = datetime(2026, 1, 1, tzinfo=UTC)
VERSIONS = RequiredLegalVersions("terms", "privacy")
OWNER_KEY = "MARKETPLACE_SUPER_MODERATOR_TELEGRAM_USER_ID"
OWNER, MODERATOR, OTHER = (UserId(UUID(int=i)) for i in (1, 2, 3))
LISTINGS = AdminPermission.MODERATE_LISTINGS
REVIEWS = AdminPermission.MODERATE_REVIEWS
GRANTS = frozenset({LISTINGS, REVIEWS})
AUDITS = (
    "SELECT actor_user_id, target_user_id, action, permissions, reason, recorded_at "
    "FROM marketplace.permission_audit_records ORDER BY id"
)
ACCESS = (
    "SELECT user_id, is_super_moderator, row_version FROM marketplace.administrative_access "
    "ORDER BY user_id"
)
PERMISSIONS = (
    "SELECT user_id, permission FROM marketplace.administrative_access_permissions "
    "ORDER BY user_id, permission"
)


def actor(user_id: UserId) -> TrustedTelegramIdentity:
    return TrustedTelegramIdentity(TelegramUserId(user_id.value.int))


class Database:
    def __init__(self, engine: AsyncEngine, runner: asyncio.Runner) -> None:
        self.engine = engine
        self.sessions = create_session_factory(engine)
        self.run = runner.run
        self.grants = ModeratorGrantService(self.uow, clock=lambda: NOW)

    def uow(self) -> PostgresIdentityUnitOfWork:
        return PostgresIdentityUnitOfWork(self.sessions, clock=lambda: NOW)

    def register(self, user_id: UserId) -> None:
        service = IdentityService(
            self.uow, user_id_factory=lambda: user_id, clock=lambda: NOW
        )
        self.run(
            service.register(
                actor=actor(user_id),
                display_name="Original",
                accepted_terms_version="terms",
                acknowledged_privacy_notice_version="privacy",
                required_versions=VERSIONS,
            )
        )

    async def bootstrap(self, user_id: UserId) -> AdministrativeAccess:
        return await SuperModeratorBootstrapService(
            self.uow, owner_telegram_user_id=actor(user_id).telegram_user_id
        ).bootstrap()

    async def change(
        self,
        *,
        revoke: bool = False,
        permissions: frozenset[AdminPermission] = GRANTS,
        manager: UserId = OWNER,
        target: UserId = MODERATOR,
    ) -> PermissionChangeResult:
        method = (
            self.grants.revoke_permissions if revoke else self.grants.grant_permissions
        )
        return await method(
            actor=actor(manager),
            target_user_id=target,
            permissions=permissions,
            reason="  Review queue  ",
            required_versions=VERSIONS,
        )

    def query(self, statement: str) -> list[tuple[object, ...]]:
        async def execute() -> list[tuple[object, ...]]:
            async with self.engine.begin() as connection:
                rows = await connection.execute(text(statement))
                return [tuple(row) for row in rows] if rows.returns_rows else []

        return self.run(execute())

    def snapshot(self) -> list[list[tuple[object, ...]]]:
        # Include tuple versions to detect even a rewrite with identical values.
        return [
            self.query(f"SELECT xmin, * FROM marketplace.{table} ORDER BY 2, 3")
            for table in (
                "administrative_access",
                "administrative_access_permissions",
                "permission_audit_records",
            )
        ]


@pytest.fixture
def migrator(database_settings: DatabaseSettings) -> Iterator[Engine]:
    command.upgrade(Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head")
    engine = create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    cleanup = text(
        "TRUNCATE marketplace.listing_admin_audit_records, "
        "marketplace.listing_moderation_decisions, marketplace.listing_submissions, "
        "marketplace.listing_photos, marketplace.listings, "
        "marketplace.permission_audit_records, "
        "marketplace.administrative_access_permissions, marketplace.administrative_access, "
        "marketplace.direct_contact_disclosure_events, "
        "marketplace.user_legal_record_events, marketplace.users"
    )
    try:
        with engine.begin() as connection:
            connection.execute(cleanup)
        yield engine
        with engine.begin() as connection:
            connection.execute(cleanup)
    finally:
        engine.dispose()


@pytest.fixture
def db(database_settings: DatabaseSettings, migrator: Engine) -> Iterator[Database]:
    engine = create_database_engine(database_settings)
    with asyncio.Runner() as runner:
        database = Database(engine, runner)
        try:
            assert database.query("SELECT current_database(), current_user") == [
                ("marketplace_test", "marketplace_app")
            ]
            yield database
        finally:
            runner.run(engine.dispose())


def assert_owner(db: Database, owner: UserId) -> None:
    assert db.query(ACCESS) == [(owner.value, True, 1)]
    assert len(ALL_ADMIN_PERMISSIONS) == 7
    assert db.query(PERMISSIONS) == [
        (owner.value, name) for name in sorted(p.name for p in ALL_ADMIN_PERMISSIONS)
    ]
    assert db.query(AUDITS) == []


def test_operator_cli(db: Database, database_settings: DatabaseSettings) -> None:
    env = {"MARKETPLACE_DATABASE_URL": database_settings.database_url}

    def invoke(expected: int) -> None:
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-m", "marketplace.identity.bootstrap"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert result.returncode == expected
        assert not result.stdout
        assert bool(result.stderr) == bool(expected)
        for private in (
            "MARKETPLACE_DATABASE_URL",
            "postgresql",
            "Traceback",
            "marketplace_app",
        ):
            assert private not in result.stderr

    invoke(1)
    env[OWNER_KEY] = "+1"
    invoke(1)
    env[OWNER_KEY] = "1"
    with pytest.raises(UnregisteredUserError):
        db.run(run_bootstrap(env))
    invoke(1)
    assert db.snapshot() == [[], [], []]
    db.register(OWNER)
    db.register(OTHER)
    invoke(0)
    assert_owner(db, OWNER)
    before = db.snapshot()
    invoke(0)
    assert db.run(run_bootstrap(env)) == AdministrativeAccess(
        OWNER, True, ALL_ADMIN_PERMISSIONS
    )
    env[OWNER_KEY] = "3"
    with pytest.raises(SuperModeratorAlreadyExistsError):
        db.run(run_bootstrap(env))
    invoke(1)
    assert db.snapshot() == before


@pytest.fixture
def managed(db: Database) -> Database:
    for user in (OWNER, MODERATOR, OTHER):
        db.register(user)
    db.run(db.bootstrap(OWNER))
    return db


def test_grant_revoke_and_current_authority(managed: Database) -> None:
    db = managed

    def authorize() -> None:
        user = db.run(
            AuthorizationService(db.uow).authorize_administrative_action(
                actor=actor(MODERATOR), permission=LISTINGS, required_versions=VERSIONS
            )
        )
        assert user.user_id == MODERATOR

    with pytest.raises(AuthorizationDeniedError):
        authorize()
    history = []
    for revoke, action, version in [(False, "GRANT", 1), (True, "REVOKE", 2)]:
        result = db.run(db.change(revoke=revoke))
        assert result.access.permissions == (frozenset() if revoke else GRANTS)
        assert db.query(ACCESS)[1] == (MODERATOR.value, False, version)
        history.append(
            (
                OWNER.value,
                MODERATOR.value,
                action,
                ["MODERATE_LISTINGS", "MODERATE_REVIEWS"],
                "Review queue",
                NOW,
            )
        )
        assert db.query(AUDITS) == history
        before = db.snapshot()
        assert db.run(db.change(revoke=revoke)).audit_record is None
        assert db.snapshot() == before
        if revoke:
            with pytest.raises(AuthorizationDeniedError):
                authorize()
        else:
            authorize()
    assert db.run(db.change()).access.permissions == GRANTS
    assert db.query(ACCESS)[1] == (MODERATOR.value, False, 3)


def test_denials_leave_access_and_audit_unchanged(managed: Database) -> None:
    db = managed
    db.run(db.change())
    before = db.snapshot()
    for manager, target in [
        (OTHER, MODERATOR),
        (MODERATOR, OTHER),
        (MODERATOR, OWNER),
        (MODERATOR, MODERATOR),
    ]:
        for revoke in (True, False):
            with pytest.raises(AuthorizationDeniedError):
                db.run(db.change(manager=manager, target=target, revoke=revoke))
    with pytest.raises(ProtectedSuperModeratorTargetError):
        db.run(db.change(target=OWNER, revoke=True))
    assert db.snapshot() == before


def test_abort_before_commit_rolls_back_both(
    managed: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = managed
    db.run(db.change())
    before = db.snapshot()

    async def abort(uow: PostgresIdentityUnitOfWork) -> None:
        access = await uow.administrative_access.get_by_user_id(MODERATOR)
        assert access == AdministrativeAccess(MODERATOR)
        raise RuntimeError("abort before commit")

    monkeypatch.setattr(PostgresIdentityUnitOfWork, "commit", abort)
    with pytest.raises(RuntimeError, match="abort before commit"):
        db.run(db.change(revoke=True))
    assert db.snapshot() == before


def synchronize_saves(monkeypatch: pytest.MonkeyPatch) -> None:
    from marketplace.identity.infrastructure.permissions import (
        PostgresAdministrativeAccessRepository,
    )

    save = PostgresAdministrativeAccessRepository.save
    barrier = asyncio.Barrier(2)

    async def synchronized(
        repository: PostgresAdministrativeAccessRepository, access: AdministrativeAccess
    ) -> None:
        await barrier.wait()
        await save(repository, access)

    monkeypatch.setattr(PostgresAdministrativeAccessRepository, "save", synchronized)


@pytest.mark.parametrize("competitor", [OWNER, OTHER])
def test_concurrent_bootstraps(
    db: Database, competitor: UserId, monkeypatch: pytest.MonkeyPatch
) -> None:
    synchronize_saves(monkeypatch)
    db.register(OWNER)
    db.register(OTHER)

    async def race() -> UserId:
        async with asyncio.timeout(10):
            results = await asyncio.gather(
                db.bootstrap(OWNER), db.bootstrap(competitor), return_exceptions=True
            )
        (winner,) = [r for r in results if isinstance(r, AdministrativeAccess)]
        assert winner.user_id in (OWNER, competitor)
        expected = (
            (ConcurrentIdentityUpdateError, SuperModeratorAlreadyExistsError)
            if competitor == OWNER
            else (SuperModeratorAlreadyExistsError,)
        )
        assert sum(isinstance(r, expected) for r in results) == 1
        return winner.user_id

    owner = db.run(race())
    assert_owner(db, owner)
    before = db.snapshot()
    assert db.run(db.bootstrap(owner)) == AdministrativeAccess(
        owner, True, ALL_ADMIN_PERMISSIONS
    )
    assert db.snapshot() == before


@pytest.mark.parametrize("first_grant", [True, False])
def test_concurrent_changes_have_one_audit(
    managed: Database, first_grant: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = managed
    if not first_grant:
        db.run(db.change(permissions=frozenset({LISTINGS})))
    synchronize_saves(monkeypatch)

    async def race() -> PermissionChangeResult:
        async with asyncio.timeout(10):
            results = await asyncio.gather(
                db.change(permissions=frozenset({REVIEWS})),
                db.change(revoke=not first_grant, permissions=frozenset({LISTINGS})),
                return_exceptions=True,
            )
        (winner,) = [r for r in results if isinstance(r, PermissionChangeResult)]
        assert sum(isinstance(r, ConcurrentIdentityUpdateError) for r in results) == 1
        return winner

    winner = db.run(race())
    audits = db.query(AUDITS)
    assert len(audits) == (1 if first_grant else 2)
    assert winner.audit_record is not None
    assert audits[-1][2:4] == (
        winner.audit_record.action.name,
        sorted(p.name for p in winner.audit_record.permissions),
    )
    assert db.query(ACCESS)[1] == (MODERATOR.value, False, len(audits))
    assert db.query(PERMISSIONS)[7:] == [
        (MODERATOR.value, name)
        for name in sorted(p.name for p in winner.access.permissions)
    ]


async def start_mutation(uow: PostgresIdentityUnitOfWork) -> None:
    current = await uow.administrative_access.get_by_user_id(MODERATOR)
    assert has_administrative_permission(MODERATOR, current, LISTINGS)
    user = await uow.identities.get_by_user_id(OTHER)
    assert user is not None
    await uow.identities.save(replace(user, display_name="Changed"))
    assert await uow.identities.get_by_user_id(OTHER) == replace(
        user, display_name="Changed"
    )


async def finish_mutation(uow: PostgresIdentityUnitOfWork) -> None:
    await uow.administrative_access.require_permission_for_commit(MODERATOR, LISTINGS)
    await uow.commit()


def assert_outcome(db: Database, *, committed: bool) -> None:
    assert db.query(
        "SELECT display_name, row_version FROM marketplace.users WHERE telegram_user_id = 3"
    ) == [("Changed", 2) if committed else ("Original", 1)]
    assert db.query(AUDITS)[-1][2] == "REVOKE"
    assert db.query(ACCESS)[1] == (MODERATOR.value, False, 2)
    assert len(db.query(PERMISSIONS)) == 7


@pytest.mark.parametrize("commit_first", [False, True])
def test_revocation_precedence(managed: Database, commit_first: bool) -> None:
    db = managed
    db.run(db.change())

    async def scenario() -> None:
        async with asyncio.timeout(10), db.uow() as uow:
            await start_mutation(uow)
            if commit_first:
                await finish_mutation(uow)
            await db.change(revoke=True)
            if not commit_first:
                await finish_mutation(uow)

    if commit_first:
        db.run(scenario())
    else:
        with pytest.raises(AuthorizationDeniedError):
            db.run(scenario())
    assert_outcome(db, committed=commit_first)


async def wait_for_blocked_gate(db: Database) -> None:
    # Observe the real lock wait without assuming a scheduling delay.
    async with db.engine.connect() as observer:
        while not await observer.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                "WHERE datname = current_database() AND usename = current_user "
                "AND query LIKE '%FOR SHARE%' AND cardinality(pg_blocking_pids(pid)) > 0)"
            )
        ):
            await observer.rollback()


def test_gate_waits_for_uncommitted_revocation(
    managed: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = managed
    db.run(db.change())
    locked = asyncio.Event()
    release = asyncio.Event()
    commit = PostgresIdentityUnitOfWork.commit

    async def pause_before_commit(uow: PostgresIdentityUnitOfWork) -> None:
        locked.set()
        await release.wait()
        await commit(uow)

    monkeypatch.setattr(PostgresIdentityUnitOfWork, "commit", pause_before_commit)

    async def scenario() -> None:
        async with asyncio.timeout(10), db.uow() as uow:
            await start_mutation(uow)
            revoke = asyncio.create_task(db.change(revoke=True))
            await locked.wait()
            gate = asyncio.create_task(
                uow.administrative_access.require_permission_for_commit(
                    MODERATOR, LISTINGS
                )
            )
            try:
                await wait_for_blocked_gate(db)
                assert not gate.done()
            finally:
                release.set()
                await revoke
            await gate

    with pytest.raises(AuthorizationDeniedError):
        db.run(scenario())
    assert_outcome(db, committed=False)


def test_gate_rejects_missing_or_invalid_inputs(managed: Database) -> None:
    async def scenario() -> None:
        async with managed.uow() as uow:
            gate = uow.administrative_access.require_permission_for_commit
            with pytest.raises(AuthorizationDeniedError):
                await gate(OTHER, LISTINGS)
            with pytest.raises(IdentityValidationError):
                await gate(OWNER.value, LISTINGS)  # ty: ignore[invalid-argument-type]
            with pytest.raises(IdentityValidationError):
                await gate(OWNER, LISTINGS.name)  # ty: ignore[invalid-argument-type]

    managed.run(scenario())


def test_runtime_privileges_and_constraints(managed: Database) -> None:
    db = managed
    db.run(db.change())
    before = db.snapshot()
    for statement in (
        "DELETE FROM marketplace.administrative_access",
        "UPDATE marketplace.administrative_access_permissions SET permission = permission",
        "UPDATE marketplace.permission_audit_records SET reason = 'changed'",
        "DELETE FROM marketplace.permission_audit_records",
    ):
        with pytest.raises(ProgrammingError) as error:
            db.query(statement)
        assert isinstance(error.value.orig, InsufficientPrivilege)
    audit = (
        "INSERT INTO marketplace.permission_audit_records "
        "(actor_user_id, target_user_id, action, permissions, reason, recorded_at) "
        "SELECT actor_user_id, target_user_id, {}, now() FROM marketplace.permission_audit_records"
    )
    for statement in (
        "UPDATE marketplace.administrative_access SET row_version = 0",
        "INSERT INTO marketplace.administrative_access_permissions "
        "SELECT user_id, 'UNKNOWN' FROM marketplace.administrative_access",
        audit.format("'UNKNOWN', permissions, reason"),
        audit.format("action, ARRAY[]::text[], reason"),
        audit.format("action, permissions, '   '"),
    ):
        with pytest.raises(IntegrityError) as failure:
            db.query(statement)
        assert isinstance(failure.value.orig, CheckViolation)
    assert db.snapshot() == before


def test_restrictive_foreign_keys(db: Database, migrator: Engine) -> None:
    # Separate users with no legal history isolate the three user references.
    db.query(
        "INSERT INTO marketplace.users (user_id, telegram_user_id, display_name, created_at, updated_at) "
        "SELECT gen_random_uuid(), n, 'Original', now(), now() FROM generate_series(1,3) n"
    )
    db.query(
        "INSERT INTO marketplace.administrative_access (user_id, updated_at) "
        "SELECT user_id, now() FROM marketplace.users WHERE telegram_user_id = 1"
    )
    db.query(
        "INSERT INTO marketplace.administrative_access_permissions "
        "SELECT user_id, 'MODERATE_REVIEWS' FROM marketplace.administrative_access"
    )
    db.query(
        "INSERT INTO marketplace.permission_audit_records "
        "(actor_user_id, target_user_id, action, permissions, reason, recorded_at) "
        "SELECT a.user_id, b.user_id, 'GRANT', ARRAY['MODERATE_REVIEWS'], 'Reason', now() "
        "FROM marketplace.users a, marketplace.users b "
        "WHERE a.telegram_user_id = 2 AND b.telegram_user_id = 3"
    )
    for statement in (
        "DELETE FROM marketplace.administrative_access",
        "DELETE FROM marketplace.users WHERE telegram_user_id = 1",
        "DELETE FROM marketplace.users WHERE telegram_user_id = 2",
        "DELETE FROM marketplace.users WHERE telegram_user_id = 3",
    ):
        with pytest.raises(IntegrityError) as failure, migrator.begin() as connection:
            connection.execute(text(statement))
        assert isinstance(failure.value.orig, ForeignKeyViolation)


def test_snapshot_advances_and_resets_on_reentry(managed: Database) -> None:
    db = managed

    async def scenario() -> None:
        uow = db.uow()
        async with uow:
            repository = uow.administrative_access
            assert await repository.get_by_user_id(MODERATOR) is None
            initial = AdministrativeAccess(MODERATOR, permissions=frozenset({LISTINGS}))
            await repository.save(initial)
            await repository.save(replace(initial, permissions=GRANTS))
            await repository.save(replace(initial, permissions=frozenset({REVIEWS})))
            await uow.commit()
        with pytest.raises(ConcurrentIdentityUpdateError):
            async with uow:
                await uow.administrative_access.save(initial)

    db.run(scenario())
    assert db.query(ACCESS)[1] == (MODERATOR.value, False, 3)
    assert db.query(PERMISSIONS)[7:] == [(MODERATOR.value, REVIEWS.name)]


def test_update_cannot_create_a_second_owner(managed: Database) -> None:
    db = managed
    db.run(db.change())
    before = db.snapshot()

    async def scenario() -> None:
        async with db.uow() as uow:
            repository = uow.administrative_access
            assert await repository.get_by_user_id(MODERATOR) is not None
            await repository.save(
                AdministrativeAccess(MODERATOR, True, ALL_ADMIN_PERMISSIONS)
            )

    with pytest.raises(SuperModeratorAlreadyExistsError):
        db.run(scenario())
    assert db.snapshot() == before


def test_gate_denies_inconsistent_supermoderator_grants(managed: Database) -> None:
    managed.query(
        "DELETE FROM marketplace.administrative_access_permissions "
        "WHERE permission = 'MODERATE_LISTINGS'"
    )

    async def scenario() -> None:
        async with managed.uow() as uow:
            await uow.administrative_access.require_permission_for_commit(
                OWNER, LISTINGS
            )

    with pytest.raises(AuthorizationDeniedError):
        managed.run(scenario())
