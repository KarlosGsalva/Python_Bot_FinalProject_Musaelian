"""Submission transactions and moderation schema against PostgreSQL."""

import asyncio
import os
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
from pathlib import Path
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from psycopg.errors import CheckViolation, InsufficientPrivilege, UniqueViolation
from sqlalchemy import Connection, create_engine, event, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from marketplace.db.engine import create_session_factory
from marketplace.db.settings import DatabaseSettings, migration_url_from_env
from marketplace.discovery.domain.location import (
    CityId,
    GeoPoint,
    LocationValidationError,
)
from marketplace.identity.application.rate_limits import PreventiveRateLimitService
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.rate_limits import RateLimitDecision
from marketplace.identity.domain.values import (
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.identity.infrastructure.uow import PostgresIdentityUnitOfWork
from marketplace.listings.application.drafts import (
    ListingDraftService,
    LocationDraftInput,
)
from marketplace.listings.application.ports import ConcurrentListingUpdateError
from marketplace.listings.application.submission import (
    ListingSubmissionResult,
    ListingSubmissionService,
)
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.eligibility import ListingStatus
from marketplace.listings.domain.money import (
    Currency,
    MoneyValidationError,
    RentalPeriodUnit,
    RentalPrice,
)
from marketplace.listings.domain.submission import (
    ModerationListing,
    SubmissionId,
    SubmissionStatus,
)
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingContactMode,
    ListingContactPreferences,
    ListingId,
    ListingValidationError,
)
from marketplace.listings.infrastructure.repository import (
    PostgresListingDraftRepository,
)
from marketplace.listings.infrastructure.submission_repository import (
    PostgresListingSubmissionRepository,
    PostgresListingSubmissionUnitOfWork,
)
from marketplace.listings.infrastructure.uow import PostgresListingDraftUnitOfWork

pytestmark = pytest.mark.postgres

NOW = datetime(2026, 12, 15, 10, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)
ACTOR = TrustedTelegramIdentity(TelegramUserId(123))
OWNER = UserId(UUID(int=123))
VERSIONS = RequiredLegalVersions("terms-v2", "privacy-v3")
CITY = CityId(UUID(int=100))
LISTING = ListingId(UUID(int=200))
SUBMISSION = SubmissionId(UUID(int=300))
PRICE = RentalPrice(Decimal("9999999999999999.99"), Currency.EUR, RentalPeriodUnit.WEEK)
POINT = GeoPoint(Decimal("-0.000001"), Decimal("179.999999"))
CONTACT = ListingContactPreferences(
    ListingContactMode.IN_BOT_AND_DIRECT, share_phone=True
)


def migrator_sql(statement: str, **values: object) -> None:
    engine = create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    try:
        with engine.begin() as connection:
            connection.execute(text(statement), values)
    finally:
        engine.dispose()


@pytest.fixture
def engine(database_settings: DatabaseSettings) -> Iterator[AsyncEngine]:
    command.upgrade(Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head")
    cleanup = (
        "TRUNCATE marketplace.listing_admin_audit_records, "
        "marketplace.listing_moderation_decisions, marketplace.listing_submissions, "
        "marketplace.listing_photos, marketplace.listings, marketplace.city_catalog, "
        "marketplace.permission_audit_records, marketplace.administrative_access_permissions, "
        "marketplace.administrative_access, marketplace.direct_contact_disclosure_events, "
        "marketplace.user_legal_record_events, marketplace.users"
    )
    migrator_sql(cleanup)
    migrator_sql(
        "INSERT INTO marketplace.city_catalog "
        "(city_id, country_code, name_ru, region_name, created_at, updated_at) "
        "VALUES (:city, 'RU', 'Город', 'Регион', :now, :now)",
        city=CITY.value,
        now=NOW,
    )
    db = create_async_engine(
        database_settings.database_url,
        hide_parameters=True,
        isolation_level="SERIALIZABLE",
        connect_args={"options": "-c timezone=Europe/Bucharest"},
    )
    try:
        yield db
    finally:
        migrator_sql(cleanup)


@pytest.fixture
def run_db(engine: AsyncEngine) -> Iterator[asyncio.Runner]:
    with asyncio.Runner() as runner:
        try:
            yield runner
        finally:
            runner.run(engine.dispose())


async def create_draft(
    engine: AsyncEngine, point: GeoPoint | None = POINT
) -> ListingDraft:
    sessions = create_session_factory(engine)
    identity = IdentityService(
        lambda: PostgresIdentityUnitOfWork(sessions, clock=lambda: NOW),
        user_id_factory=lambda: OWNER,
        clock=lambda: NOW,
    )
    await identity.register(
        actor=ACTOR,
        display_name="Registered owner",
        accepted_terms_version=VERSIONS.terms_version,
        acknowledged_privacy_notice_version=VERSIONS.privacy_notice_version,
        required_versions=VERSIONS,
    )
    service = ListingDraftService(
        lambda: PostgresListingDraftUnitOfWork(sessions, clock=lambda: NOW),
        clock=lambda: NOW,
        listing_id_factory=lambda: LISTING,
    )
    return await service.create_draft(
        actor=ACTOR,
        required_versions=VERSIONS,
        title="Camera kit",
        description="Camera and lens kit",
        rental_terms="Pickup at noon",
        category=ListingCategory.PHOTO_VIDEO,
        price=PRICE,
        location=LocationDraftInput(CITY, point),
        contact_preferences=CONTACT,
        photos=["b", "a"],
    )


class AllowSubmission:
    async def consume(
        self, *, key: str, max_requests: int, window_seconds: int
    ) -> RateLimitDecision:
        assert key and (max_requests, window_seconds) == (10, 3600)
        return RateLimitDecision(True, max_requests, max_requests - 1, 0)


def submission_uow(engine: AsyncEngine) -> PostgresListingSubmissionUnitOfWork:
    return PostgresListingSubmissionUnitOfWork(create_session_factory(engine))


def submission_service(engine: AsyncEngine) -> ListingSubmissionService:
    ids = count(SUBMISSION.value.int)
    return ListingSubmissionService(
        lambda: submission_uow(engine),
        clock=lambda: LATER,
        submission_id_factory=lambda: SubmissionId(UUID(int=next(ids))),
        rate_limiter=PreventiveRateLimitService(AllowSubmission()),
    )


def draft_service(engine: AsyncEngine) -> ListingDraftService:
    sessions = create_session_factory(engine)
    return ListingDraftService(
        lambda: PostgresListingDraftUnitOfWork(sessions, clock=lambda: LATER),
        clock=lambda: LATER,
        listing_id_factory=lambda: LISTING,
    )


@pytest.mark.parametrize("point", [POINT, None])
def test_submit_listing_round_trip(
    run_db: asyncio.Runner, engine: AsyncEngine, point: GeoPoint | None
) -> None:
    queries: list[tuple[Connection, str]] = []

    def record(
        connection: Connection, _: object, statement: str, *args: object
    ) -> None:
        assert connection.get_isolation_level() == "READ COMMITTED"
        queries.append((connection, statement))

    async def verify() -> None:
        draft = await create_draft(engine, point)
        async with submission_uow(engine) as uow:
            assert await uow.submissions.get_listing(LISTING) == ModerationListing(
                draft
            )
            assert await uow.submissions.get_submission(SUBMISSION) is None
        event.listen(engine.sync_engine, "before_cursor_execute", record)
        try:
            result = await submission_service(engine).submit_listing(
                actor=ACTOR, listing_id=LISTING, required_versions=VERSIONS
            )
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", record)
        assert len({connection for connection, _ in queries}) == 1
        (select_listing,) = [
            sql
            for _, sql in queries
            if sql.startswith("SELECT ") and "marketplace.listings" in sql
        ]
        assert "LEFT OUTER JOIN marketplace.listing_photos" in select_listing
        assert "ORDER BY marketplace.listing_photos.position" in select_listing
        assert not any(
            "marketplace.listing_photos" in sql
            for _, sql in queries
            if sql.startswith(("INSERT ", "UPDATE ", "DELETE "))
        )
        assert result.listing.status is ListingStatus.PENDING_MODERATION
        assert not result.listing.is_public_eligible
        assert result.submission.status is SubmissionStatus.PENDING
        await engine.dispose()
        async with submission_uow(engine) as uow:
            assert await uow.submissions.get_listing(LISTING) == result.listing
            submission = await uow.submissions.get_submission(SUBMISSION)
            assert submission is not None and submission == result.submission
            assert submission.submitted_at.tzinfo is UTC
            assert submission.content.price == PRICE
            assert submission.content.location.coordinates == point
            assert submission.content.contact_preferences == CONTACT
            assert submission.content.photos == ("b", "a")
        async with engine.connect() as connection:
            assert await connection.scalar(text("SHOW timezone")) == "Europe/Bucharest"
            row = (
                await connection.execute(
                    text(
                        "SELECT row_version, content_snapshot FROM marketplace.listing_submissions"
                    )
                )
            ).one()
            version, snapshot = row
            assert version == 1
            assert snapshot["price"]["amount"] == "9999999999999999.99"
            assert snapshot["location"]["coordinates"] == (
                None
                if point is None
                else {"latitude": "-0.000001", "longitude": "179.999999"}
            )

    run_db.run(verify())


def test_save_listing_syncs_changed_photos(
    run_db: asyncio.Runner, engine: AsyncEngine
) -> None:
    async def verify() -> None:
        draft = await create_draft(engine)
        async with submission_uow(engine) as uow:
            original = await uow.submissions.get_listing(LISTING)
            assert original is not None
            edited = draft.with_updates(updated_at=LATER, photos=["new", "b"])
            updated = replace(original, draft=edited, content_version=2)
            await uow.submissions.save_listing(updated)
            await uow.commit()
        async with submission_uow(engine) as uow:
            assert await uow.submissions.get_listing(LISTING) == updated

    run_db.run(verify())


@pytest.mark.parametrize(
    ("mutation", "error"),
    [
        (
            "content_snapshot || jsonb_build_object('debug', true)",
            ListingValidationError,
        ),
        ("content_snapshot - 'title'", ListingValidationError),
        ("jsonb_set(content_snapshot, '{title}', '\"x\"')", ListingValidationError),
        ("jsonb_set(content_snapshot, '{price,amount}', '10')", ListingValidationError),
        (
            "jsonb_set(content_snapshot, '{price,amount}', '\"NaN\"')",
            MoneyValidationError,
        ),
        (
            "jsonb_set(content_snapshot, '{location,coordinates,latitude}', '\"91.000000\"')",
            LocationValidationError,
        ),
        (
            "jsonb_set(content_snapshot, '{contact_preferences,share_phone}', '1')",
            ListingValidationError,
        ),
        (
            "jsonb_set(content_snapshot, '{contact_preferences,share_phone}', 'false')",
            ListingValidationError,
        ),
        ("jsonb_set(content_snapshot, '{photos}', '[1]')", ListingValidationError),
        (
            "jsonb_set(content_snapshot, '{photos}', '[\"a\",\"a\"]')",
            ListingValidationError,
        ),
    ],
)
def test_corrupt_content_is_rejected(
    run_db: asyncio.Runner, engine: AsyncEngine, mutation: str, error: type[Exception]
) -> None:
    async def verify() -> None:
        await create_draft(engine)
        await submission_service(engine).submit_listing(
            actor=ACTOR, listing_id=LISTING, required_versions=VERSIONS
        )
        migrator_sql(
            f"UPDATE marketplace.listing_submissions SET content_snapshot = {mutation}"
        )
        async with submission_uow(engine) as uow:
            with pytest.raises(error):
                await uow.submissions.get_submission(SUBMISSION)

    run_db.run(verify())


def test_overlapping_submissions(
    run_db: asyncio.Runner, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = PostgresListingSubmissionRepository.get_listing
    barrier = asyncio.Barrier(2)

    async def overlap(
        repo: PostgresListingSubmissionRepository, listing_id: ListingId
    ) -> ModerationListing | None:
        listing = await original(repo, listing_id)
        await barrier.wait()
        return listing

    async def verify() -> None:
        await create_draft(engine)
        service = submission_service(engine)
        with monkeypatch.context() as patch:
            patch.setattr(PostgresListingSubmissionRepository, "get_listing", overlap)
            async with asyncio.timeout(5):
                outcomes = await asyncio.gather(
                    service.submit_listing(
                        actor=ACTOR, listing_id=LISTING, required_versions=VERSIONS
                    ),
                    service.submit_listing(
                        actor=ACTOR, listing_id=LISTING, required_versions=VERSIONS
                    ),
                    return_exceptions=True,
                )
        conflicts = [
            result
            for result in outcomes
            if isinstance(result, ConcurrentListingUpdateError)
        ]
        assert len(conflicts) == 1
        (winner,) = [
            result for result in outcomes if not isinstance(result, BaseException)
        ]
        async with submission_uow(engine) as uow:
            assert await uow.submissions.get_listing(LISTING) == winner.listing
            assert (
                await uow.submissions.get_submission(winner.submission.submission_id)
                == winner.submission
            )
        async with engine.connect() as connection:
            rows = await connection.scalars(
                text("SELECT status FROM marketplace.listing_submissions")
            )
            assert rows.all() == ["PENDING"]

    run_db.run(verify())


def _patch_submit_vs_edit_race(
    patch: pytest.MonkeyPatch, loaded: asyncio.Barrier, submitted: asyncio.Event
) -> None:
    orig_get_listing = PostgresListingSubmissionRepository.get_listing
    orig_get_draft = PostgresListingDraftRepository.get_by_id
    orig_save_draft = PostgresListingDraftRepository.save

    async def load_for_submit(
        repo: PostgresListingSubmissionRepository, listing_id: ListingId
    ) -> ModerationListing | None:
        listing = await orig_get_listing(repo, listing_id)
        await loaded.wait()
        return listing

    async def load_for_edit(
        repo: PostgresListingDraftRepository, listing_id: ListingId
    ) -> ListingDraft | None:
        draft = await orig_get_draft(repo, listing_id)
        await loaded.wait()
        return draft

    async def save_after_submit(
        repo: PostgresListingDraftRepository, draft: ListingDraft
    ) -> None:
        await submitted.wait()
        await orig_save_draft(repo, draft)

    patch.setattr(PostgresListingSubmissionRepository, "get_listing", load_for_submit)
    patch.setattr(PostgresListingDraftRepository, "get_by_id", load_for_edit)
    patch.setattr(PostgresListingDraftRepository, "save", save_after_submit)


def test_concurrent_submission_and_draft_edit_with_photo_change(
    run_db: asyncio.Runner, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    sql_log: list[str] = []

    def record(_: Connection, __: object, statement: str, *args: object) -> None:
        sql_log.append(statement)

    async def verify() -> None:
        await create_draft(engine)
        loaded = asyncio.Barrier(2)
        submitted = asyncio.Event()

        async def submit_first() -> ListingSubmissionResult:
            try:
                return await submission_service(engine).submit_listing(
                    actor=ACTOR, listing_id=LISTING, required_versions=VERSIONS
                )
            finally:
                submitted.set()

        event.listen(engine.sync_engine, "before_cursor_execute", record)
        try:
            with monkeypatch.context() as patch:
                _patch_submit_vs_edit_race(patch, loaded, submitted)
                async with asyncio.timeout(5):
                    submit_result, edit_result = await asyncio.gather(
                        submit_first(),
                        draft_service(engine).edit_draft(
                            actor=ACTOR,
                            listing_id=LISTING,
                            required_versions=VERSIONS,
                            title="Edited camera kit",
                            photos=["new-1", "new-2"],
                        ),
                        return_exceptions=True,
                    )
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", record)

        assert isinstance(submit_result, ListingSubmissionResult)
        assert isinstance(edit_result, ConcurrentListingUpdateError)
        assert not any(
            "marketplace.listing_photos" in sql
            and sql.startswith(("INSERT ", "UPDATE ", "DELETE "))
            for sql in sql_log
        )
        await engine.dispose()
        async with submission_uow(engine) as uow:
            assert await uow.submissions.get_listing(LISTING) == submit_result.listing
            stored = await uow.submissions.get_submission(
                submit_result.submission.submission_id
            )
            assert stored == submit_result.submission
            assert stored is not None
            assert stored.content.title == "Camera kit"
            assert stored.content.photos == ("b", "a")
        async with engine.connect() as connection:
            photos = await connection.scalars(
                text(
                    "SELECT file_id FROM marketplace.listing_photos "
                    "WHERE listing_id = :id ORDER BY position"
                ),
                {"id": LISTING.value},
            )
            assert photos.all() == ["b", "a"]

    run_db.run(verify())


def test_duplicate_submission_rolls_back_listing_transition(
    run_db: asyncio.Runner,
    engine: AsyncEngine,
) -> None:
    async def verify() -> None:
        draft = await create_draft(engine)
        _, submission = ModerationListing(draft).submit(
            submission_id=SUBMISSION, submitted_at=LATER
        )
        unrelated = replace(submission, listing_id=ListingId(UUID(int=201)))
        async with submission_uow(engine) as uow:
            await uow.submissions.add_submission(unrelated)
            await uow.commit()
        with pytest.raises(ConcurrentListingUpdateError) as error:
            await submission_service(engine).submit_listing(
                actor=ACTOR, listing_id=LISTING, required_versions=VERSIONS
            )
        assert_unique_conflict(error.value, "listing_submissions_pkey")
        async with submission_uow(engine) as uow:
            assert await uow.submissions.get_listing(LISTING) == ModerationListing(
                draft
            )
            assert await uow.submissions.get_submission(SUBMISSION) == unrelated

    run_db.run(verify())


def assert_unique_conflict(
    error: ConcurrentListingUpdateError, constraint: str
) -> None:
    cause = error.__cause__
    assert isinstance(cause, IntegrityError) and isinstance(cause.orig, UniqueViolation)
    assert cause.orig.diag.constraint_name == constraint


def test_duplicate_pending_and_stale_listing_save(
    run_db: asyncio.Runner, engine: AsyncEngine
) -> None:
    async def verify() -> None:
        draft = await create_draft(engine)
        async with submission_uow(engine) as stale:
            original = await stale.submissions.get_listing(LISTING)
            assert original is not None and original == ModerationListing(draft)
            result = await submission_service(engine).submit_listing(
                actor=ACTOR, listing_id=LISTING, required_versions=VERSIONS
            )
            with pytest.raises(ConcurrentListingUpdateError):
                await stale.submissions.save_listing(original)
        duplicate = replace(
            result.submission, submission_id=SubmissionId(UUID(int=301))
        )
        async with submission_uow(engine) as uow:
            with pytest.raises(ConcurrentListingUpdateError) as error:
                await uow.submissions.add_submission(duplicate)
        assert_unique_conflict(error.value, "uq_listing_one_pending_submission")

    run_db.run(verify())


@pytest.mark.parametrize(
    ("change", "constraint"),
    [
        ("status = 'WITHDRAWN'", "ck_listings_status"),
        ("content_version = 0", "ck_listings_content_version"),
        ("status = 'APPROVED'", "ck_listings_approval_state"),
        (
            "status = 'APPROVED', approved_content_version = 2",
            "ck_listings_approval_state",
        ),
        ("approved_content_version = 1", "ck_listings_approval_state"),
        ("is_active = TRUE", "ck_listings_active_requires_approved"),
        ("status = 'PENDING_MODERATION'", "ck_listings_pending_submission"),
        ("active_submission_id = :submission", "ck_listings_pending_submission"),
    ],
)
def test_listing_moderation_checks(
    run_db: asyncio.Runner, engine: AsyncEngine, change: str, constraint: str
) -> None:
    async def verify() -> None:
        await create_draft(engine)

    run_db.run(verify())
    with pytest.raises(IntegrityError) as error:
        migrator_sql(
            f"UPDATE marketplace.listings SET {change}", submission=SUBMISSION.value
        )
    assert_check_violation(error.value, constraint)


def assert_check_violation(error: IntegrityError, constraint: str) -> None:
    assert isinstance(error.orig, CheckViolation)
    assert error.orig.diag.constraint_name == constraint


AUDIT = (
    "INSERT INTO marketplace.listing_admin_audit_records "
    "(audit_id, listing_id, actor_user_id, action, reason, recorded_at) "
    "VALUES (:audit, :logical_listing, :owner, 'RESTRICTION_APPLIED', 'Policy concern', :at)"
)
DECISION = (
    "INSERT INTO marketplace.listing_moderation_decisions "
    "(decision_id, submission_id, listing_id, content_version, moderator_user_id, outcome, decided_at) "
    "VALUES (:decision, :submission, :logical_listing, 1, :owner, 'APPROVED', :at)"
)
LOGICAL_LISTING = UUID(int=999)
HISTORY_KEYS = {
    "audit": UUID(int=400),
    "decision": UUID(int=401),
    "submission": SUBMISSION.value,
    "logical_listing": LOGICAL_LISTING,
    "owner": OWNER.value,
    "at": LATER,
}


async def populate_history(engine: AsyncEngine) -> None:
    draft = await create_draft(engine)
    _, submission = ModerationListing(draft).submit(
        submission_id=SUBMISSION, submitted_at=LATER
    )
    async with submission_uow(engine) as uow:
        await uow.submissions.add_submission(
            replace(submission, listing_id=ListingId(LOGICAL_LISTING))
        )
        await uow.commit()
    async with engine.begin() as connection:
        await connection.execute(text(DECISION), HISTORY_KEYS)
        await connection.execute(text(AUDIT), HISTORY_KEYS)


@pytest.mark.parametrize(
    ("table", "change", "constraint"),
    [
        ("listing_submissions", "status = 'DRAFT'", "ck_listing_submissions_status"),
        (
            "listing_submissions",
            "content_version = 0",
            "ck_listing_submissions_content_version",
        ),
        (
            "listing_submissions",
            "row_version = 0",
            "ck_listing_submissions_row_version",
        ),
        (
            "listing_submissions",
            "content_snapshot = '[]'",
            "ck_listing_submissions_content_object",
        ),
        (
            "listing_moderation_decisions",
            "outcome = 'PENDING'",
            "ck_listing_moderation_decisions_outcome",
        ),
        (
            "listing_moderation_decisions",
            "content_version = 0",
            "ck_listing_moderation_decisions_content_version",
        ),
        (
            "listing_moderation_decisions",
            "reason_code = 'OTHER'",
            "ck_listing_moderation_decisions_reason",
        ),
        (
            "listing_moderation_decisions",
            "reason_text = 'Bad item'",
            "ck_listing_moderation_decisions_reason",
        ),
        (
            "listing_moderation_decisions",
            "outcome = 'REJECTED'",
            "ck_listing_moderation_decisions_reason",
        ),
        (
            "listing_moderation_decisions",
            "outcome = 'REJECTED', reason_text = 'Bad item'",
            "ck_listing_moderation_decisions_reason",
        ),
        (
            "listing_moderation_decisions",
            "outcome = 'REJECTED', reason_code = 'OTHER'",
            "ck_listing_moderation_decisions_reason",
        ),
        (
            "listing_moderation_decisions",
            "outcome = 'REJECTED', reason_code = 'BAD', reason_text = 'Bad item'",
            "ck_listing_moderation_decisions_reason",
        ),
        (
            "listing_moderation_decisions",
            "outcome = 'REJECTED', reason_code = 'OTHER', reason_text = ' ab '",
            "ck_listing_moderation_decisions_reason",
        ),
        (
            "listing_moderation_decisions",
            "internal_note = '  '",
            "ck_listing_moderation_decisions_internal_note",
        ),
        (
            "listing_admin_audit_records",
            "action = 'INVALID'",
            "ck_listing_admin_audit_records_action",
        ),
        (
            "listing_admin_audit_records",
            "reason = '  '",
            "ck_listing_admin_audit_records_reason",
        ),
    ],
)
def test_history_checks(
    run_db: asyncio.Runner,
    engine: AsyncEngine,
    table: str,
    change: str,
    constraint: str,
) -> None:
    async def verify() -> None:
        await populate_history(engine)

    run_db.run(verify())
    with pytest.raises(IntegrityError) as error:
        migrator_sql(f"UPDATE marketplace.{table} SET {change}")
    assert_check_violation(error.value, constraint)


def test_runtime_permissions_and_logical_listing_reference(
    run_db: asyncio.Runner, engine: AsyncEngine
) -> None:
    async def verify() -> None:
        await populate_history(engine)
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "UPDATE marketplace.listing_submissions SET status = 'APPROVED', row_version = row_version + 1"
                )
            )
            assert (
                await connection.execute(
                    text(
                        "SELECT status, row_version FROM marketplace.listing_submissions"
                    )
                )
            ).one() == ("APPROVED", 2)
            for table in (
                "listing_submissions",
                "listing_moderation_decisions",
                "listing_admin_audit_records",
            ):
                assert (
                    await connection.scalar(
                        text(f"SELECT listing_id FROM marketplace.{table}")
                    )
                    == HISTORY_KEYS["logical_listing"]
                )
        await assert_immutable_history(engine)

    run_db.run(verify())


async def assert_immutable_history(engine: AsyncEngine) -> None:
    tables = (
        "listing_submissions",
        "listing_moderation_decisions",
        "listing_admin_audit_records",
    )
    statements = [f"DELETE FROM marketplace.{table}" for table in tables]
    statements += [
        f"UPDATE marketplace.listing_submissions SET {column} = {column}"
        for column in (
            "submission_id",
            "listing_id",
            "owner_user_id",
            "content_snapshot",
            "content_version",
            "submitted_at",
        )
    ]
    statements += [
        f"UPDATE marketplace.{table} SET listing_id = listing_id"
        for table in tables[1:]
    ]
    for statement in statements:
        with pytest.raises(ProgrammingError) as error:
            async with engine.begin() as connection:
                await connection.execute(text(statement))
        assert isinstance(error.value.orig, InsufficientPrivilege)


def test_populated_downgrade_preserves_listing_content(
    run_db: asyncio.Runner,
    engine: AsyncEngine,
) -> None:
    async def submit() -> ListingDraft:
        draft = await create_draft(engine)
        await submission_service(engine).submit_listing(
            actor=ACTOR, listing_id=LISTING, required_versions=VERSIONS
        )
        return draft

    original = run_db.run(submit())
    config = Config(Path(__file__).resolve().parents[2] / "alembic.ini")
    command.downgrade(config, "0007")
    try:
        with pytest.raises(IntegrityError) as error:
            migrator_sql("UPDATE marketplace.listings SET status = 'APPROVED'")
        assert_check_violation(error.value, "listings_status_check")
    finally:
        command.upgrade(config, "head")

    async def verify() -> None:
        async with submission_uow(engine) as uow:
            restored = await uow.submissions.get_listing(LISTING)
            assert restored == ModerationListing(replace(original, updated_at=LATER))
            assert await uow.submissions.get_submission(SUBMISSION) is None

    run_db.run(verify())
