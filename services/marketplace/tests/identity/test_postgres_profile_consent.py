"""ID-003, ID-004 and ID-006 on disposable PostgreSQL."""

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
    StringDataRightTruncation,
)
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.exc import DataError, IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine

from marketplace.db.engine import create_database_engine, create_session_factory
from marketplace.db.settings import DatabaseSettings, migration_url_from_env
from marketplace.identity.application.ports import (
    ConcurrentIdentityUpdateError,
    ProfileAccessDeniedError,
    ProtectedReadAccessDeniedError,
)
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import (
    DirectContactDisclosureAction as Action,
)
from marketplace.identity.domain.legal import (
    DirectContactDisclosureRecord as Disclosure,
)
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.user import RegisteredUser, RegistrationState
from marketplace.identity.domain.values import (
    ActorMismatchError,
    IdentityValidationError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.identity.infrastructure.uow import PostgresIdentityUnitOfWork

pytestmark = pytest.mark.postgres

NOW = datetime(2026, 1, 1, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)
ACTOR = TrustedTelegramIdentity(TelegramUserId(123))
USER_ID = UserId(UUID(int=1))
REQUIRED = RequiredLegalVersions("t1", "p1")
LEGAL = (
    "SELECT record_type, version, recorded_at "
    "FROM marketplace.user_legal_record_events ORDER BY id"
)
DISCLOSURES = (
    "SELECT action, version, recorded_at "
    "FROM marketplace.direct_contact_disclosure_events ORDER BY id"
)
INITIAL = [("TERMS_OF_SERVICE", "t1", NOW), ("PRIVACY_NOTICE", "p1", NOW)]


class Database:
    def __init__(self, engine: AsyncEngine, runner: asyncio.Runner) -> None:
        self.run = runner.run
        self.engine = engine
        self.sessions = create_session_factory(engine)
        self.now = NOW
        self.service = IdentityService(
            self.uow, user_id_factory=lambda: USER_ID, clock=lambda: self.now
        )

    def uow(self) -> PostgresIdentityUnitOfWork:
        return PostgresIdentityUnitOfWork(self.sessions, clock=lambda: self.now)

    def register(self) -> RegisteredUser:
        return self.run(
            self.service.register(
                actor=ACTOR,
                display_name="Original",
                accepted_terms_version="t1",
                acknowledged_privacy_notice_version="p1",
                required_versions=REQUIRED,
            )
        )

    def query(self, statement: str) -> list[tuple[object, ...]]:
        async def execute() -> list[tuple[object, ...]]:
            async with self.engine.begin() as connection:
                result = await connection.execute(text(statement))
                return [tuple(row) for row in result] if result.returns_rows else []

        return self.run(execute())

    def load(self) -> RegisteredUser:
        entry = self.run(self.service.enter(actor=ACTOR, required_versions=REQUIRED))
        assert entry.user is not None
        return entry.user

    def authorize(self, required: RequiredLegalVersions = REQUIRED) -> None:
        self.run(
            self.service.authorize_protected_read(
                actor=ACTOR, required_versions=required, operation_authorized=True
            )
        )

    def can_disclose(self, version: str) -> bool:
        return self.run(
            self.service.can_disclose_direct_contact(
                actor=ACTOR, required_disclosure_consent_version=version
            )
        )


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


def test_disclosure_constraints_and_privileges(db: Database, migrator: Engine) -> None:
    # Isolate the disclosure FK from the legal history FK.
    db.query(
        "INSERT INTO marketplace.users "
        "(user_id, telegram_user_id, display_name, created_at, updated_at) "
        "VALUES (gen_random_uuid(), 123, 'Example', now(), now())"
    )
    insert = (
        "INSERT INTO marketplace.direct_contact_disclosure_events "
        "(user_id, action, version, recorded_at) "
    )
    db.query(
        insert + "SELECT user_id, 'GRANTED', 'v1', created_at FROM marketplace.users"
    )
    for statement in (
        "UPDATE marketplace.direct_contact_disclosure_events SET version = 'v2'",
        "DELETE FROM marketplace.direct_contact_disclosure_events",
    ):
        with pytest.raises(ProgrammingError) as denied:
            db.query(statement)
        assert isinstance(denied.value.orig, InsufficientPrivilege)
    for statement in (
        "SELECT user_id, 'INVALID', 'v1', created_at FROM marketplace.users",
        "SELECT user_id, 'GRANTED', '  ', created_at FROM marketplace.users",
    ):
        with pytest.raises(IntegrityError) as invalid:
            db.query(insert + statement)
        assert isinstance(invalid.value.orig, CheckViolation)
    with pytest.raises(IntegrityError) as restricted, migrator.begin() as connection:
        connection.execute(text("DELETE FROM marketplace.users"))
    assert isinstance(restricted.value.orig, ForeignKeyViolation)
    assert len(db.query(DISCLOSURES)) == 1


def test_profile_maintenance_and_no_op(db: Database) -> None:
    original = db.register()
    db.authorize()
    db.now = LATER
    update = db.service.update_profile
    db.run(
        update(
            actor=ACTOR,
            display_name=" Edited ",
            phone="+1 234-5678",
            email="A@EXAMPLE.org",
        )
    )
    expected = replace(
        original, display_name="Edited", phone="+12345678", email="A@example.org"
    )
    assert db.load() == expected
    assert not db.can_disclose("v1")
    db.run(update(actor=ACTOR, phone="+12345679"))
    assert db.load() == replace(expected, phone="+12345679")
    db.run(update(actor=ACTOR, email="B@example.org"))
    changed = replace(expected, phone="+12345679", email="B@example.org")
    assert db.load() == changed
    assert db.query("SELECT row_version FROM marketplace.users") == [(4,)]
    db.run(update(actor=ACTOR, display_name=" Edited "))
    assert db.query("SELECT row_version, updated_at FROM marketplace.users") == [
        (4, LATER)
    ]
    db.run(update(actor=ACTOR, phone=None))
    assert db.load() == replace(changed, phone=None)
    db.run(update(actor=ACTOR, email=None))
    assert db.query("SELECT display_name, phone, email FROM marketplace.users") == [
        ("Edited", None, None)
    ]
    assert db.query(LEGAL) == INITIAL
    assert not db.query(DISCLOSURES)


def test_rejected_profile_changes_preserve_both_users(db: Database) -> None:
    original = db.register()
    other = replace(
        original,
        user_id=UserId(UUID(int=2)),
        telegram_identity=TrustedTelegramIdentity(TelegramUserId(456)),
    )

    async def add_other() -> None:
        async with db.uow() as uow:
            await uow.identities.add(other)
            await uow.commit()

    db.run(add_other())
    before = db.query("SELECT * FROM marketplace.users ORDER BY user_id")
    update = db.service.update_profile
    with pytest.raises(ProfileAccessDeniedError):
        db.run(update(actor=ACTOR, target_user_id=other.user_id, display_name="Denied"))
    with pytest.raises(ActorMismatchError):
        db.run(update(actor=ACTOR, claimed_telegram_user_id=456, display_name="Denied"))
    with pytest.raises(IdentityValidationError):
        db.run(update(actor=ACTOR, display_name="Invalid", phone="123"))
    assert db.query("SELECT * FROM marketplace.users ORDER BY user_id") == before
    assert db.load() == original
    assert db.query(LEGAL) == INITIAL * 2
    assert not db.query(DISCLOSURES)


CURRENT = (
    "SELECT current_terms_version, current_terms_accepted_at, "
    "current_privacy_version, current_privacy_acknowledged_at FROM marketplace.users"
)


def test_independent_legal_renewals(db: Database) -> None:
    db.register()
    db.now = LATER
    update = db.service.update_legal_records
    db.run(update(actor=ACTOR, accepted_terms_version="t2"))
    assert db.query(CURRENT) == [("t2", LATER, "p1", NOW)]
    renewed = INITIAL + [("TERMS_OF_SERVICE", "t2", LATER)]
    assert db.query(LEGAL) == renewed
    with pytest.raises(ProtectedReadAccessDeniedError):
        db.authorize(RequiredLegalVersions("t2", "p2"))
    db.run(update(actor=ACTOR, acknowledged_privacy_notice_version="p2"))
    assert db.query(CURRENT) == [("t2", LATER, "p2", LATER)]
    assert db.query(LEGAL) == renewed + [("PRIVACY_NOTICE", "p2", LATER)]
    loaded = db.load()
    assert loaded.past_terms_acceptances == (TermsOfServiceAcceptance("t1", NOW),)
    assert loaded.past_privacy_notice_acknowledgments == (
        PrivacyNoticeAcknowledgment("p1", NOW),
    )
    db.authorize(RequiredLegalVersions("t2", "p2"))


@pytest.mark.parametrize("withdraw_terms", [True, False])
def test_withdrawal_and_reacceptance(db: Database, withdraw_terms: bool) -> None:
    db.register()
    update = db.service.update_legal_records
    if withdraw_terms:
        db.run(update(actor=ACTOR, accepted_terms_version=None))
        assert db.query(CURRENT) == [(None, None, "p1", NOW)]
    else:
        db.run(update(actor=ACTOR, acknowledged_privacy_notice_version=None))
        assert db.query(CURRENT) == [("t1", NOW, None, None)]
    assert db.query(LEGAL) == INITIAL
    entry = db.run(db.service.enter(actor=ACTOR, required_versions=REQUIRED))
    assert entry.state is RegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS
    assert entry.user is not None
    with pytest.raises(ProtectedReadAccessDeniedError):
        db.authorize()
    if withdraw_terms:
        # Even identical version and timestamp must produce a second acceptance.
        assert entry.user.past_terms_acceptances == (
            TermsOfServiceAcceptance("t1", NOW),
        )
        db.run(update(actor=ACTOR, accepted_terms_version="t1"))
        required = REQUIRED
        event = ("TERMS_OF_SERVICE", "t1", NOW)
    else:
        assert entry.user.past_privacy_notice_acknowledgments == (
            PrivacyNoticeAcknowledgment("p1", NOW),
        )
        db.now = LATER
        db.run(update(actor=ACTOR, acknowledged_privacy_notice_version="p2"))
        required = RequiredLegalVersions("t1", "p2")
        event = ("PRIVACY_NOTICE", "p2", LATER)
    assert db.query(LEGAL) == INITIAL + [event]
    restored = db.run(db.service.enter(actor=ACTOR, required_versions=required))
    assert restored.state is RegistrationState.REGISTERED_CURRENT
    assert restored.user is not None
    assert restored.user.past_terms_acceptances == entry.user.past_terms_acceptances
    assert (
        restored.user.past_privacy_notice_acknowledgments
        == entry.user.past_privacy_notice_acknowledgments
    )
    db.authorize(required)


def test_disclosure_order_and_protected_access(db: Database) -> None:
    db.register()
    db.authorize()
    assert not db.can_disclose("v1")
    with pytest.raises(ProtectedReadAccessDeniedError):
        db.run(
            db.service.authorize_protected_read(
                actor=ACTOR, required_versions=REQUIRED, operation_authorized=False
            )
        )
    history = ()
    for action, version, timestamp in [
        (Action.GRANTED, "v1", LATER),
        (Action.WITHDRAWN, "v1", NOW),
        (Action.GRANTED, "v2", NOW),
    ]:
        db.now = timestamp
        db.run(
            db.service.record_direct_contact_disclosure(
                actor=ACTOR, action=action, version=version
            )
        )
        history += (Disclosure(action, version, timestamp),)
        assert db.query(DISCLOSURES) == [
            (r.action.name, r.version, r.recorded_at) for r in history
        ]
        loaded = db.load().direct_contact_disclosure_history
        assert loaded == history
        assert all(record.recorded_at.tzinfo is UTC for record in loaded)
        for policy in ("v1", "v2"):
            assert db.can_disclose(policy) is (
                action is Action.GRANTED and policy == version
            )
        db.authorize()
        assert db.query(LEGAL) == INITIAL
    db.run(db.service.update_legal_records(actor=ACTOR, accepted_terms_version=None))
    assert db.can_disclose("v2")
    with pytest.raises(ProtectedReadAccessDeniedError):
        db.authorize()


def renewed_with_grant(user: RegisteredUser) -> RegisteredUser:
    renewed = user.update_legal_records(
        actor=ACTOR,
        recorded_at=LATER,
        accepted_terms_version="t2",
        acknowledged_privacy_notice_version="p2",
    )
    return renewed.record_direct_contact_disclosure(
        actor=ACTOR, action=Action.GRANTED, version="v2", recorded_at=LATER
    )


def test_add_and_repeated_saves_preserve_exact_histories(db: Database) -> None:
    initial = RegisteredUser(
        user_id=USER_ID,
        telegram_identity=ACTOR,
        display_name="Initial",
        terms_acceptance=TermsOfServiceAcceptance("t1", NOW),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("p1", NOW),
        direct_contact_disclosure_history=(
            Disclosure(Action.GRANTED, "v1", NOW),
            Disclosure(Action.WITHDRAWN, "v1", NOW),
        ),
    )
    renewed = renewed_with_grant(initial)
    changed = replace(renewed, display_name="Changed")

    async def write() -> None:
        async with db.uow() as uow:
            await uow.identities.add(initial)
            await uow.identities.save(renewed)
            await uow.identities.save(changed)
            await uow.commit()

    db.run(write())
    assert db.query("SELECT row_version FROM marketplace.users") == [(3,)]
    assert db.query(LEGAL) == INITIAL + [
        ("TERMS_OF_SERVICE", "t2", LATER),
        ("PRIVACY_NOTICE", "p2", LATER),
    ]
    assert db.query(DISCLOSURES) == [
        ("GRANTED", "v1", NOW),
        ("WITHDRAWN", "v1", NOW),
        ("GRANTED", "v2", LATER),
    ]

    statements = 0

    @event.listens_for(db.engine.sync_engine, "before_cursor_execute")
    def count_statements(*args: object) -> None:
        nonlocal statements
        statements += 1

    assert db.load() == changed
    assert statements == 1


@pytest.mark.parametrize("truncate", [True, False])
def test_disclosure_prefix_is_immutable(db: Database, truncate: bool) -> None:
    db.register()
    granted = db.run(
        db.service.record_direct_contact_disclosure(
            actor=ACTOR, action=Action.GRANTED, version="v1"
        )
    )
    history = () if truncate else (Disclosure(Action.WITHDRAWN, "v1", NOW),)

    async def rewrite() -> None:
        async with db.uow() as uow:
            user = await uow.identities.get_by_user_id(USER_ID)
            assert user is not None
            with pytest.raises(IdentityValidationError):
                await uow.identities.save(
                    replace(user, direct_contact_disclosure_history=history)
                )
            await uow.commit()

    db.run(rewrite())
    assert db.load() == granted
    assert db.query("SELECT row_version FROM marketplace.users") == [(2,)]


def test_stale_save_appends_nothing_even_if_caller_commits(db: Database) -> None:
    original = db.register()
    winner = replace(original, display_name="Winner")

    async def compete() -> None:
        async with db.uow() as first, db.uow() as second:
            assert await first.identities.get_by_user_id(USER_ID) == original
            stale = await second.identities.get_by_telegram_user_id(
                ACTOR.telegram_user_id
            )
            assert stale is not None
            await first.identities.save(winner)
            await first.commit()
            with pytest.raises(ConcurrentIdentityUpdateError):
                await second.identities.save(renewed_with_grant(stale))
            await second.commit()

    db.run(compete())
    assert db.load() == winner
    assert db.query("SELECT row_version FROM marketplace.users") == [(2,)]
    assert db.query(LEGAL) == INITIAL
    assert not db.query(DISCLOSURES)


def test_save_and_events_roll_back_together(db: Database) -> None:
    original = db.register()

    async def fail() -> None:
        async with db.uow() as uow:
            user = await uow.identities.get_by_user_id(USER_ID)
            assert user is not None
            updated = renewed_with_grant(user)
            await uow.identities.save(updated)
            assert await uow.identities.get_by_user_id(USER_ID) == updated
            raise RuntimeError("abort before commit")

    with pytest.raises(RuntimeError, match="abort before commit"):
        db.run(fail())
    assert db.load() == original
    assert db.query("SELECT row_version FROM marketplace.users") == [(1,)]
    assert db.query(LEGAL) == INITIAL
    assert not db.query(DISCLOSURES)


def test_failed_disclosure_insert_rolls_back_user_and_legal_changes(
    db: Database,
) -> None:
    original = db.register()

    async def fail() -> None:
        async with db.uow() as uow:
            user = await uow.identities.get_by_user_id(USER_ID)
            assert user is not None
            changed = renewed_with_grant(user)
            invalid = Disclosure(Action.GRANTED, "v" * 65, LATER)
            await uow.identities.save(
                replace(changed, direct_contact_disclosure_history=(invalid,))
            )

    with pytest.raises(DataError) as error:
        db.run(fail())
    assert isinstance(error.value.orig, StringDataRightTruncation)
    assert db.load() == original
    assert db.query("SELECT row_version FROM marketplace.users") == [(1,)]
    assert db.query(LEGAL) == INITIAL
    assert not db.query(DISCLOSURES)
