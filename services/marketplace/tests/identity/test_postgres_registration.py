"""ID-001, ID-002 and ID-004 against a disposable Marketplace database."""

import asyncio
import os
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from psycopg.errors import (
    CheckViolation,
    ForeignKeyViolation,
    InsufficientPrivilege,
    UniqueViolation,
)
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine

from marketplace.db.engine import create_database_engine, create_session_factory
from marketplace.db.settings import DatabaseSettings, migration_url_from_env
from marketplace.identity.application.ports import (
    ConcurrentIdentityUpdateError,
    EntryResult,
)
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.user import RegisteredUser, RegistrationState
from marketplace.identity.domain.values import (
    DuplicateRegistrationError,
    IdentityValidationError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.identity.infrastructure.uow import PostgresIdentityUnitOfWork

pytestmark = pytest.mark.postgres

NOW = datetime(2026, 1, 1, 12, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)
ACTOR = TrustedTelegramIdentity(TelegramUserId(12345), "@First_Name")
CHANGED = replace(ACTOR, telegram_username="changed")
REQUIRED = RequiredLegalVersions("terms-v2", "privacy-v3")
USER = RegisteredUser(
    user_id=UserId(UUID(int=1)),
    telegram_identity=ACTOR,
    display_name="Marketplace Name",
    terms_acceptance=TermsOfServiceAcceptance("terms-v2", NOW),
    privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("privacy-v3", NOW),
)


class Database:
    def __init__(self, engine: AsyncEngine, runner: asyncio.Runner) -> None:
        self.run = runner.run
        self.engine = engine
        self.sessions = create_session_factory(engine)
        self.now: datetime = NOW
        self.service = IdentityService(
            self.uow, user_id_factory=lambda: USER.user_id, clock=lambda: NOW
        )

    def uow(self) -> PostgresIdentityUnitOfWork:
        return PostgresIdentityUnitOfWork(self.sessions, clock=lambda: self.now)

    def register(self) -> RegisteredUser:
        return self.run(
            self.service.register(
                actor=ACTOR,
                display_name=USER.display_name,
                accepted_terms_version=REQUIRED.terms_version,
                acknowledged_privacy_notice_version=REQUIRED.privacy_notice_version,
                required_versions=REQUIRED,
            )
        )

    def execute(self, statement: str) -> list[tuple[object, ...]]:
        return self.run(self._execute(statement))

    async def _execute(self, statement: str) -> list[tuple[object, ...]]:
        async with self.engine.begin() as connection:
            result = await connection.execute(text(statement))
            return [tuple(row) for row in result] if result.returns_rows else []

    def counts(self) -> tuple[object, ...]:
        return self.execute(
            "SELECT (SELECT count(*) FROM marketplace.users), "
            "(SELECT count(*) FROM marketplace.user_legal_record_events)"
        )[0]

    async def reload(self) -> RegisteredUser:
        async with self.uow() as uow:
            user = await uow.identities.get_by_user_id(USER.user_id)
            assert user is not None
            assert (
                await uow.identities.get_by_telegram_user_id(ACTOR.telegram_user_id)
                == user
            )
            return user


def execute_as_migrator(statement: str) -> None:
    engine = create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    try:
        with engine.begin() as connection:
            connection.execute(text(statement))
    finally:
        engine.dispose()


@pytest.fixture
def db(database_settings: DatabaseSettings) -> Iterator[Database]:
    command.upgrade(Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head")
    cleanup = (
        "TRUNCATE marketplace.listing_admin_audit_records, "
        "marketplace.listing_moderation_decisions, marketplace.listing_submissions, "
        "marketplace.listing_photos, marketplace.listings, "
        "marketplace.permission_audit_records, "
        "marketplace.administrative_access_permissions, marketplace.administrative_access, "
        "marketplace.direct_contact_disclosure_events, "
        "marketplace.user_legal_record_events, marketplace.users"
    )
    execute_as_migrator(cleanup)
    engine = create_database_engine(database_settings)
    with asyncio.Runner() as runner:
        database = Database(engine, runner)
        try:
            assert database.execute("SELECT current_database(), current_user") == [
                ("marketplace_test", "marketplace_app")
            ]
            yield database
        finally:
            runner.run(engine.dispose())
            execute_as_migrator(cleanup)


def test_registration(db: Database) -> None:
    entry = db.run(db.service.enter(actor=ACTOR, required_versions=REQUIRED))
    assert entry == EntryResult(RegistrationState.UNREGISTERED, None)
    assert db.counts() == (0, 0)
    assert db.register() == USER
    assert db.counts() == (1, 2)
    assert db.execute(
        "SELECT user_id, record_type, version, recorded_at "
        "FROM marketplace.user_legal_record_events ORDER BY record_type"
    ) == [
        (USER.user_id.value, "PRIVACY_NOTICE", "privacy-v3", NOW),
        (USER.user_id.value, "TERMS_OF_SERVICE", "terms-v2", NOW),
    ]
    loaded = db.run(db.reload())
    assert loaded == USER
    assert loaded.terms_acceptance and loaded.terms_acceptance.accepted_at.tzinfo is UTC
    privacy = loaded.privacy_notice_acknowledgment
    assert privacy and privacy.acknowledged_at.tzinfo is UTC


def test_repeat_entry(db: Database) -> None:
    db.register()
    db.now = LATER
    for actor, version, updated in (
        (ACTOR, 1, NOW),
        (CHANGED, 2, LATER),
        (replace(ACTOR, telegram_username=None), 3, LATER),
    ):
        expected = replace(USER, telegram_identity=actor)
        entry = db.run(db.service.enter(actor=actor, required_versions=REQUIRED))
        assert entry == EntryResult(RegistrationState.REGISTERED_CURRENT, expected)
        assert db.run(db.reload()) == expected
        assert db.execute(
            "SELECT row_version, created_at, updated_at FROM marketplace.users"
        ) == [(version, NOW, updated)]
        assert db.counts() == (1, 2)


def test_duplicate_registration_and_unrelated_unique_violation(db: Database) -> None:
    db.register()
    with pytest.raises(DuplicateRegistrationError):
        db.register()

    async def duplicate_primary_key() -> None:
        async with db.uow() as uow:
            different = TrustedTelegramIdentity(TelegramUserId(999))
            await uow.identities.add(replace(USER, telegram_identity=different))

    with pytest.raises(IntegrityError) as error:
        db.run(duplicate_primary_key())
    assert isinstance(error.value.orig, UniqueViolation)
    assert db.run(db.reload()) == USER
    assert db.counts() == (1, 2)
    assert db.execute("SELECT row_version FROM marketplace.users") == [(1,)]


def test_registration_race(db: Database) -> None:
    barrier = asyncio.Barrier(2)

    async def attempt(user: RegisteredUser) -> RegisteredUser:
        async with db.uow() as uow:
            assert (
                await uow.identities.get_by_telegram_user_id(ACTOR.telegram_user_id)
                is None
            )
            await barrier.wait()
            await uow.identities.add(user)
            await uow.commit()
            return user

    async def race() -> None:
        other = replace(USER, user_id=UserId(UUID(int=2)))
        async with asyncio.timeout(10):
            results = await asyncio.gather(
                attempt(USER), attempt(other), return_exceptions=True
            )
        assert (
            sum(isinstance(result, DuplicateRegistrationError) for result in results)
            == 1
        )
        async with db.uow() as uow:
            winner = await uow.identities.get_by_telegram_user_id(
                ACTOR.telegram_user_id
            )
            assert winner in (USER, other) and winner in results

    db.run(race())
    assert db.counts() == (1, 2)


def test_stale_and_unloaded_saves(db: Database) -> None:
    db.register()

    async def conflict() -> None:
        async with db.uow() as first, db.uow() as second:
            original = await first.identities.get_by_user_id(USER.user_id)
            stale = await second.identities.get_by_telegram_user_id(
                ACTOR.telegram_user_id
            )
            assert original is not None and stale == original
            await first.identities.save(original.sync_telegram_username(CHANGED))
            await first.commit()
            with pytest.raises(ConcurrentIdentityUpdateError):
                await second.identities.save(stale)
        async with first:
            with pytest.raises(ConcurrentIdentityUpdateError):
                await first.identities.save(USER)

    db.run(conflict())
    assert db.run(db.reload()) == replace(USER, telegram_identity=CHANGED)
    assert db.execute("SELECT row_version FROM marketplace.users") == [(2,)]


def test_transaction_lifecycle(db: Database) -> None:
    async def fail() -> None:
        async with db.uow() as uow:
            await uow.identities.add(USER)
            assert await uow.identities.get_by_user_id(USER.user_id) == USER
            raise RuntimeError("abort before commit")

    with pytest.raises(RuntimeError, match="abort before commit"):
        db.run(fail())
    assert db.counts() == (0, 0)

    async def abandon() -> None:
        async with db.uow() as uow:
            await uow.identities.add(USER)
        async with db.uow() as uow:
            assert await uow.identities.get_by_user_id(USER.user_id) is None
            await uow.identities.add(USER)
            await uow.rollback()

    db.run(abandon())
    assert db.counts() == (0, 0)


def test_version_tracking_after_insert_and_save(db: Database) -> None:
    changed = USER.sync_telegram_username(CHANGED)
    updated = replace(changed, phone="+12345678", email="test@example.org")

    async def write() -> None:
        async with db.uow() as uow:
            await uow.identities.add(USER)
            await uow.identities.save(changed)
            await uow.identities.save(updated)
            await uow.commit()

    db.run(write())
    assert db.run(db.reload()) == updated
    assert db.execute("SELECT row_version FROM marketplace.users") == [(3,)]


def test_naive_clock_rejected(db: Database) -> None:
    db.now = NOW.replace(tzinfo=None)
    with pytest.raises(IdentityValidationError):
        db.register()
    assert db.counts() == (0, 0)


def test_history_uses_event_order_and_excludes_only_matching_latest(
    db: Database,
) -> None:
    db.register()
    db.execute(
        "INSERT INTO marketplace.user_legal_record_events "
        "(user_id, record_type, version, recorded_at) "
        "SELECT user_id, record_type, 'renewed', recorded_at - interval '1 day' "
        "FROM marketplace.user_legal_record_events"
    )
    db.execute(
        "UPDATE marketplace.users SET current_terms_version = 'renewed', "
        "current_terms_accepted_at = current_terms_accepted_at - interval '1 day'"
    )
    earlier = NOW - timedelta(days=1)
    expected = replace(
        USER,
        terms_acceptance=TermsOfServiceAcceptance("renewed", earlier),
        past_terms_acceptances=(TermsOfServiceAcceptance("terms-v2", NOW),),
        past_privacy_notice_acknowledgments=(
            PrivacyNoticeAcknowledgment("privacy-v3", NOW),
            PrivacyNoticeAcknowledgment("renewed", earlier),
        ),
    )
    assert db.run(db.reload()) == expected
    db.execute(
        "UPDATE marketplace.users SET current_privacy_version = NULL, "
        "current_privacy_acknowledged_at = NULL"
    )
    assert db.run(db.reload()) == replace(expected, privacy_notice_acknowledgment=None)


def test_runtime_cannot_destroy_history_or_users(db: Database) -> None:
    db.register()
    for statement in (
        "DELETE FROM marketplace.users",
        "UPDATE marketplace.user_legal_record_events SET version = 'changed'",
        "DELETE FROM marketplace.user_legal_record_events",
    ):
        with pytest.raises(ProgrammingError) as error:
            db.execute(statement)
        assert isinstance(error.value.orig, InsufficientPrivilege)
    with pytest.raises(IntegrityError) as foreign_key:
        execute_as_migrator("DELETE FROM marketplace.users")
    assert isinstance(foreign_key.value.orig, ForeignKeyViolation)
    assert db.counts() == (1, 2)


def test_registration_constraints(db: Database) -> None:
    db.register()
    for statement in (
        "UPDATE marketplace.users SET telegram_user_id = 0",
        "UPDATE marketplace.users SET telegram_user_id = -1",
        "UPDATE marketplace.users SET display_name = '  '",
        "UPDATE marketplace.users SET current_terms_accepted_at = NULL",
        "UPDATE marketplace.users SET current_terms_version = '  '",
        "UPDATE marketplace.users SET current_privacy_version = NULL",
        "UPDATE marketplace.users SET current_privacy_version = '  '",
        "UPDATE marketplace.users SET row_version = 0",
        "INSERT INTO marketplace.user_legal_record_events "
        "(user_id, record_type, version, recorded_at) "
        "SELECT user_id, 'UNKNOWN', 'v1', created_at FROM marketplace.users",
        "INSERT INTO marketplace.user_legal_record_events "
        "(user_id, record_type, version, recorded_at) "
        "SELECT user_id, 'PRIVACY_NOTICE', ' ', created_at FROM marketplace.users",
    ):
        with pytest.raises(IntegrityError) as error:
            db.execute(statement)
        assert isinstance(error.value.orig, CheckViolation)
    assert db.run(db.reload()) == USER
    assert db.counts() == (1, 2)
