"""LST-12 authoritative public eligibility and MOD-02 listing submission tests."""

import ast
import asyncio
import subprocess
import sys
from collections.abc import Awaitable, Callable
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import TracebackType
from typing import Any, cast
from uuid import UUID

import pytest

from marketplace.discovery.domain.location import CityId, GeoPoint, ListingLocation
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    IdentityRepository,
    UnregisteredUserError,
)
from marketplace.identity.application.rate_limits import (
    PreventiveRateLimitService,
    RateLimitBackendError,
    RateLimiterUnavailableError,
    RateLimitExceededError,
    RateLimitStore,
)
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.rate_limits import RateLimitAction, RateLimitDecision
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    ActorMismatchError,
    IdentityValidationError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.listings.application.ports import (
    ConcurrentListingUpdateError,
    ListingAccessDeniedError,
    ListingNotFoundError,
)
from marketplace.listings.application.submission import (
    ListingSubmissionRepository,
    ListingSubmissionService,
    ListingSubmissionUnitOfWork,
)
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.eligibility import (
    ListingAvailabilityState,
    ListingStatus,
    PublicEligibilityFailure,
    PublicEligibilityResult,
    evaluate_public_eligibility,
    is_publicly_eligible,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.submission import (
    ListingSubmission,
    ListingSubmissionStateError,
    ModerationListing,
    SubmissionId,
    SubmissionStatus,
    SubmittedListingContent,
)
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingContactMode,
    ListingContactPreferences,
    ListingId,
    ListingValidationError,
)

T0 = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
T1 = T0 + timedelta(minutes=5)
T2 = T1 + timedelta(minutes=5)
VERSIONS = RequiredLegalVersions("terms-1", "privacy-1")
OWNER_ACTOR = TrustedTelegramIdentity(TelegramUserId(101), "owner_user")
OTHER_ACTOR = TrustedTelegramIdentity(TelegramUserId(202), "other_user")
SUPER_ACTOR = TrustedTelegramIdentity(TelegramUserId(303), "super_mod")
UNREGISTERED_ACTOR = TrustedTelegramIdentity(TelegramUserId(404), "ghost")
LISTING_ID = ListingId(UUID("00000000-0000-0000-0000-000000000010"))
MISSING_ID = ListingId(UUID("00000000-0000-0000-0000-000000000099"))
SUBMISSION_ID = SubmissionId(UUID("00000000-0000-0000-0000-000000000100"))
SUBMISSION_ID_2 = SubmissionId(UUID("00000000-0000-0000-0000-000000000101"))
OWNER_ID = UserId(UUID("00000000-0000-0000-0000-000000000001"))
OTHER_ID = UserId(UUID("00000000-0000-0000-0000-000000000002"))
SUPER_ID = UserId(UUID("00000000-0000-0000-0000-000000000003"))
CITY_ID = CityId(UUID("00000000-0000-0000-0000-000000000500"))
LOCATION = ListingLocation(
    CITY_ID, GeoPoint(Decimal("55.755800"), Decimal("37.617300"))
)
PRICE = RentalPrice(Decimal("1500.00"), Currency.RUB, RentalPeriodUnit.DAY)


def _user(
    user_id: UserId,
    actor: TrustedTelegramIdentity,
    *,
    terms: str | None = "terms-1",
    privacy: str | None = "privacy-1",
) -> RegisteredUser:
    return RegisteredUser(
        user_id=user_id,
        telegram_identity=actor,
        display_name="Пользователь",
        terms_acceptance=(
            TermsOfServiceAcceptance(terms, T0) if terms is not None else None
        ),
        privacy_notice_acknowledgment=(
            PrivacyNoticeAcknowledgment(privacy, T0) if privacy is not None else None
        ),
    )


def _complete_draft(
    owner_id: UserId = OWNER_ID, listing_id: ListingId = LISTING_ID
) -> ListingDraft:
    return ListingDraft(
        listing_id=listing_id,
        owner_user_id=owner_id,
        title="Перфоратор Bosch",
        created_at=T0,
        updated_at=T0,
        description="Надёжный перфоратор с набором буров.",
        rental_terms="Самовывоз и бережное обращение.",
        category=ListingCategory.TOOLS,
        price=PRICE,
        location=LOCATION,
        contact_preferences=ListingContactPreferences(ListingContactMode.IN_BOT_ONLY),
        photos=("photo-file-1",),
    )


def _incomplete_draft(owner_id: UserId = OWNER_ID) -> ListingDraft:
    return ListingDraft(
        listing_id=LISTING_ID,
        owner_user_id=owner_id,
        title="Перфоратор Bosch",
        created_at=T0,
        updated_at=T0,
    )


class InMemorySubmissionRepository(ListingSubmissionRepository):
    def __init__(
        self,
        listings: dict[ListingId, ModerationListing],
        submissions: dict[SubmissionId, ListingSubmission],
        *,
        require_active: Callable[[], None],
        before_save: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._committed_listings = listings
        self._committed_submissions = submissions
        self._require_active = require_active
        self._before_save = before_save
        self._observed: dict[ListingId, ModerationListing | None] = {}
        self._staged_listings: dict[ListingId, ModerationListing] = {}
        self._staged_submissions: dict[SubmissionId, ListingSubmission] = {}

    async def get_listing(self, listing_id: ListingId) -> ModerationListing | None:
        self._require_active()
        observed = self._observed.setdefault(
            listing_id, self._committed_listings.get(listing_id)
        )
        return self._staged_listings.get(listing_id, observed)

    async def save_listing(self, listing: ModerationListing) -> None:
        self._require_active()
        if self._before_save is not None:
            await self._before_save()
        observed = self._observed.get(listing.listing_id)
        if (
            observed is None
            or self._committed_listings.get(listing.listing_id) is not observed
        ):
            raise ConcurrentListingUpdateError("Listing changed before save")
        self._staged_listings[listing.listing_id] = listing

    async def add_submission(self, submission: ListingSubmission) -> None:
        self._require_active()
        if (
            submission.submission_id in self._committed_submissions
            or submission.submission_id in self._staged_submissions
        ):
            raise ConcurrentListingUpdateError("Submission ID already exists")
        self._staged_submissions[submission.submission_id] = submission

    async def get_submission(
        self, submission_id: SubmissionId
    ) -> ListingSubmission | None:
        self._require_active()
        return self._staged_submissions.get(
            submission_id, self._committed_submissions.get(submission_id)
        )

    def commit(self) -> None:
        for listing_id in self._staged_listings:
            if (
                self._committed_listings.get(listing_id)
                is not self._observed[listing_id]
            ):
                raise ConcurrentListingUpdateError("Listing changed before commit")
        self._committed_listings.update(self._staged_listings)
        self._committed_submissions.update(self._staged_submissions)
        self.rollback()

    def rollback(self) -> None:
        self._staged_listings.clear()
        self._staged_submissions.clear()
        self._observed.clear()


class _FakeRateLimitStore(RateLimitStore):
    def __init__(self, *, clock: Callable[[], datetime]) -> None:
        self._clock = clock
        self._windows: dict[str, tuple[int, datetime]] = {}
        self.fail_with_backend_error = False

    async def consume(
        self, *, key: str, max_requests: int, window_seconds: int
    ) -> RateLimitDecision:
        if self.fail_with_backend_error:
            raise RateLimitBackendError("Injected backend outage")
        now = self._clock()
        count, expires = self._windows.get(key, (0, now))
        if count == 0 or now >= expires:
            count, expires = 0, now + timedelta(seconds=window_seconds)
        count += 1
        self._windows[key] = (count, expires)
        if count <= max_requests:
            return RateLimitDecision(True, max_requests, max_requests - count, 0)
        remaining_seconds = max(1, int((expires - now).total_seconds()))
        return RateLimitDecision(False, max_requests, 0, remaining_seconds)


class _FakeIdentityRepository(IdentityRepository):
    def __init__(self, users: dict[UserId, RegisteredUser]) -> None:
        self._users = users

    async def get_by_telegram_user_id(
        self, telegram_user_id: TelegramUserId
    ) -> RegisteredUser | None:
        for registered in self._users.values():
            if registered.telegram_identity.telegram_user_id == telegram_user_id:
                return registered
        return None

    async def get_by_user_id(self, user_id: UserId) -> RegisteredUser | None:
        return self._users.get(user_id)

    async def add(self, user: RegisteredUser) -> None:
        self._users[user.user_id] = user

    async def save(self, user: RegisteredUser) -> None:
        self._users[user.user_id] = user


class InMemorySubmissionUnitOfWork(ListingSubmissionUnitOfWork):
    def __init__(
        self,
        identities: IdentityRepository,
        listings: dict[ListingId, ModerationListing],
        submissions: dict[SubmissionId, ListingSubmission],
        *,
        before_save: Callable[[], Awaitable[None]] | None = None,
        fail_on_commit: bool = False,
    ) -> None:
        self._identities = identities
        self._submissions = InMemorySubmissionRepository(
            listings,
            submissions,
            require_active=self._require_active,
            before_save=before_save,
        )
        self._fail_on_commit = fail_on_commit
        self._active = False
        self.commits = 0

    @property
    def identities(self) -> IdentityRepository:
        return self._identities

    @property
    def submissions(self) -> ListingSubmissionRepository:
        return self._submissions

    async def __aenter__(self) -> InMemorySubmissionUnitOfWork:
        self._active = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.rollback()
        self._active = False

    async def commit(self) -> None:
        self._require_active()
        if self._fail_on_commit:
            raise RuntimeError("Injected submission commit failure")
        self._submissions.commit()
        self.commits += 1

    async def rollback(self) -> None:
        self._require_active()
        self._submissions.rollback()

    def _require_active(self) -> None:
        if not self._active:
            raise RuntimeError("Listing submission unit of work must be active")


def test_core_modules_import_without_frameworks() -> None:
    src = Path(__file__).resolve().parents[2] / "src"
    modules = (
        "marketplace.listings.domain.eligibility",
        "marketplace.listings.domain.submission",
        "marketplace.listings.application.submission",
    )
    subprocess.run(
        [sys.executable, "-E", "-B", "-S", "-c", f"import {', '.join(modules)}"],
        cwd=src,
        check=True,
    )
    forbidden = {"sqlalchemy", "psycopg", "fastapi", "pydantic", "redis", "aiogram"}
    for module in modules:
        path = src / (module.replace(".", "/") + ".py")
        for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
            if isinstance(node, ast.Import | ast.ImportFrom):
                names = [alias.name for alias in node.names]
                if isinstance(node, ast.ImportFrom) and node.module:
                    names.append(node.module)
                for name in names:
                    assert not forbidden.intersection(name.split(".")), path


def test_public_eligibility_requires_every_lst005_condition() -> None:
    eligible = ListingAvailabilityState(
        listing_id=LISTING_ID,
        status=ListingStatus.APPROVED,
        content_version=2,
        approved_content_version=2,
        is_active=True,
        is_restricted=False,
    )
    result = evaluate_public_eligibility(eligible)
    assert result.is_eligible is True
    assert result.reasons == ()
    assert is_publicly_eligible(eligible) is True

    missing = evaluate_public_eligibility(None)
    assert missing.is_eligible is False
    assert missing.reasons == (PublicEligibilityFailure.NOT_FOUND,)
    assert is_publicly_eligible(None) is False

    inactive = replace(eligible, is_active=False)
    assert evaluate_public_eligibility(inactive).reasons == (
        PublicEligibilityFailure.INACTIVE,
    )

    unapproved = replace(
        eligible, status=ListingStatus.DRAFT, approved_content_version=None
    )
    assert evaluate_public_eligibility(unapproved).reasons == (
        PublicEligibilityFailure.NOT_APPROVED,
    )

    stale = replace(eligible, approved_content_version=1)
    assert evaluate_public_eligibility(stale).reasons == (
        PublicEligibilityFailure.STALE_APPROVAL,
    )

    non_approved_status = replace(eligible, status=ListingStatus.PENDING_MODERATION)
    assert evaluate_public_eligibility(non_approved_status).reasons == (
        PublicEligibilityFailure.NOT_APPROVED,
    )

    restricted = replace(eligible, is_restricted=True)
    assert evaluate_public_eligibility(restricted).reasons == (
        PublicEligibilityFailure.RESTRICTED,
    )

    multiple = ListingAvailabilityState(
        listing_id=LISTING_ID,
        status=ListingStatus.DRAFT,
        content_version=3,
        approved_content_version=2,
        is_active=False,
        is_restricted=True,
    )
    multi_result = evaluate_public_eligibility(multiple)
    assert multi_result.is_eligible is False
    assert multi_result.reasons == (
        PublicEligibilityFailure.INACTIVE,
        PublicEligibilityFailure.STALE_APPROVAL,
        PublicEligibilityFailure.RESTRICTED,
    )


def test_availability_state_and_eligibility_validation() -> None:
    valid = ListingAvailabilityState(LISTING_ID, ListingStatus.DRAFT, 1)
    with pytest.raises(FrozenInstanceError):
        setattr(valid, ("is_active",)[0], True)

    with pytest.raises(ListingValidationError):
        evaluate_public_eligibility(cast(ListingAvailabilityState, object()))

    for bad_kwargs in (
        {"listing_id": "bad"},
        {"status": "DRAFT"},
        {"content_version": 0},
        {"content_version": True},
        {"approved_content_version": 0},
        {"approved_content_version": True},
        {"content_version": 1, "approved_content_version": 2},
        {"is_active": 1},
        {"is_restricted": 0},
    ):
        params: dict[str, object] = {
            "listing_id": LISTING_ID,
            "status": ListingStatus.DRAFT,
            "content_version": 1,
            "approved_content_version": None,
            "is_active": False,
            "is_restricted": False,
            **bad_kwargs,
        }
        with pytest.raises(ListingValidationError):
            ListingAvailabilityState(**cast("dict[str, Any]", params))

    with pytest.raises(ListingValidationError):
        PublicEligibilityResult(True, (PublicEligibilityFailure.INACTIVE,))
    with pytest.raises(ListingValidationError):
        PublicEligibilityResult(False, ())
    with pytest.raises(ListingValidationError):
        PublicEligibilityResult(cast(bool, 1), ())
    with pytest.raises(ListingValidationError):
        PublicEligibilityResult(
            False, cast(tuple[PublicEligibilityFailure, ...], ("INACTIVE",))
        )


def test_submission_domain_invariants_and_privacy() -> None:
    with pytest.raises(ListingValidationError):
        SubmissionId(cast(UUID, "not-a-uuid"))

    with pytest.raises(ListingValidationError):
        SubmittedListingContent.from_draft(_incomplete_draft())
    with pytest.raises(ListingValidationError):
        SubmittedListingContent.from_draft(cast(ListingDraft, object()))

    content = SubmittedListingContent.from_draft(_complete_draft())
    assert "55.755800" not in repr(content)
    assert "37.617300" not in repr(content)

    listing = ModerationListing(draft=_complete_draft())
    assert listing.is_public_eligible is False
    updated, submission = listing.submit(submission_id=SUBMISSION_ID, submitted_at=T1)
    assert updated.status is ListingStatus.PENDING_MODERATION
    assert updated.is_active is False
    assert updated.approved_content_version is None
    assert updated.content_version == 1
    assert updated.active_submission_id == SUBMISSION_ID
    assert updated.is_public_eligible is False
    assert submission.status is SubmissionStatus.PENDING
    assert submission.is_public is False
    assert submission.content_version == 1
    assert submission.submitted_at == T1
    assert "55.755800" not in repr(submission)

    with pytest.raises(ListingSubmissionStateError):
        updated.submit(submission_id=SUBMISSION_ID_2, submitted_at=T2)

    approved = ModerationListing(
        draft=_complete_draft(),
        status=ListingStatus.APPROVED,
        content_version=1,
        approved_content_version=1,
        is_active=True,
    )
    assert approved.is_public_eligible is True
    with pytest.raises(ListingSubmissionStateError):
        approved.submit(submission_id=SUBMISSION_ID_2, submitted_at=T2)

    rejected = ModerationListing(
        draft=_complete_draft(),
        status=ListingStatus.REJECTED,
        content_version=2,
        is_restricted=True,
    )
    resubmitted, submission_2 = rejected.submit(
        submission_id=SUBMISSION_ID_2, submitted_at=T1
    )
    assert resubmitted.status is ListingStatus.PENDING_MODERATION
    assert resubmitted.content_version == 2
    assert resubmitted.is_restricted is True
    assert resubmitted.is_public_eligible is False
    assert submission_2.content_version == 2

    with pytest.raises(ListingValidationError):
        listing.submit(
            submission_id=SUBMISSION_ID, submitted_at=T0 - timedelta(seconds=1)
        )
    with pytest.raises(ListingValidationError):
        listing.submit(
            submission_id=SUBMISSION_ID, submitted_at=datetime(2026, 12, 14, 10, 0)
        )
    with pytest.raises(ListingValidationError):
        listing.submit(submission_id=cast(SubmissionId, "bad"), submitted_at=T1)


def test_moderation_listing_and_submission_reject_invalid_construction() -> None:
    content = SubmittedListingContent.from_draft(_complete_draft())
    for kwargs in (
        {"submission_id": "bad"},
        {"listing_id": "bad"},
        {"owner_user_id": "bad"},
        {"content_version": 0},
        {"content_version": True},
        {"content": "bad"},
        {"status": "PENDING"},
        {"submitted_at": datetime(2026, 12, 14, 10, 0)},
    ):
        params: dict[str, object] = {
            "submission_id": SUBMISSION_ID,
            "listing_id": LISTING_ID,
            "owner_user_id": OWNER_ID,
            "content_version": 1,
            "content": content,
            "status": SubmissionStatus.PENDING,
            "submitted_at": T1,
            **kwargs,
        }
        with pytest.raises(ListingValidationError):
            ListingSubmission(**cast("dict[str, Any]", params))

    for kwargs in (
        {"draft": "bad"},
        {"status": "DRAFT"},
        {"content_version": 0},
        {"approved_content_version": 2},
        {"is_active": True},
        {"status": ListingStatus.PENDING_MODERATION, "active_submission_id": None},
        {"status": ListingStatus.DRAFT, "active_submission_id": SUBMISSION_ID},
        {"status": ListingStatus.PENDING_MODERATION, "active_submission_id": "bad"},
        {"is_restricted": 1},
    ):
        params = {
            "draft": _complete_draft(),
            "status": ListingStatus.DRAFT,
            "content_version": 1,
            "approved_content_version": None,
            "is_active": False,
            "is_restricted": False,
            "active_submission_id": None,
            **kwargs,
        }
        with pytest.raises(ListingValidationError):
            ModerationListing(**cast("dict[str, Any]", params))


class Scenario:
    def __init__(
        self,
        *,
        initial_listing: ModerationListing | None = None,
        before_save: Callable[[], Awaitable[None]] | None = None,
        fail_on_commit: bool = False,
        backend_down: bool = False,
    ) -> None:
        self.now = T1
        self.users: dict[UserId, RegisteredUser] = {
            OWNER_ID: _user(OWNER_ID, OWNER_ACTOR),
            OTHER_ID: _user(OTHER_ID, OTHER_ACTOR),
            SUPER_ID: _user(SUPER_ID, SUPER_ACTOR),
        }
        self.listings: dict[ListingId, ModerationListing] = {}
        if initial_listing is not None:
            self.listings[initial_listing.listing_id] = initial_listing
        self.submissions: dict[SubmissionId, ListingSubmission] = {}
        self.store = _FakeRateLimitStore(clock=lambda: self.now)
        self.store.fail_with_backend_error = backend_down
        self.limiter = PreventiveRateLimitService(self.store)
        self.uows_opened = 0
        self.commits = 0
        self._seq = 0
        self._before_save = before_save
        self._fail_on_commit = fail_on_commit
        self.service = ListingSubmissionService(
            self._uow_factory,
            clock=lambda: self.now,
            submission_id_factory=self._next_submission_id,
            rate_limiter=self.limiter,
        )

    def _next_submission_id(self) -> SubmissionId:
        self._seq += 1
        return SubmissionId(UUID(int=1000 + self._seq))

    def _uow_factory(self) -> InMemorySubmissionUnitOfWork:
        self.uows_opened += 1
        uow = InMemorySubmissionUnitOfWork(
            _FakeIdentityRepository(self.users),
            self.listings,
            self.submissions,
            before_save=self._before_save,
            fail_on_commit=self._fail_on_commit,
        )
        orig_commit = uow.commit

        async def tracked_commit() -> None:
            await orig_commit()
            self.commits += 1

        uow.commit = tracked_commit  # type: ignore[method-assign]
        return uow


def test_owner_submits_complete_draft_and_stays_nonpublic() -> None:
    scenario = Scenario(initial_listing=ModerationListing(draft=_complete_draft()))
    result = asyncio.run(
        scenario.service.submit_listing(
            actor=OWNER_ACTOR,
            listing_id=LISTING_ID,
            required_versions=VERSIONS,
        )
    )
    assert result.listing.status is ListingStatus.PENDING_MODERATION
    assert result.listing.is_public_eligible is False
    assert result.submission.status is SubmissionStatus.PENDING
    assert result.submission.is_public is False
    assert result.submission.content_version == 1
    assert scenario.commits == 1
    assert scenario.listings[LISTING_ID] == result.listing
    assert scenario.submissions[result.submission.submission_id] == result.submission


def test_authorization_validation_and_state_failures_commit_nothing() -> None:
    incomplete = Scenario(initial_listing=ModerationListing(draft=_incomplete_draft()))
    with pytest.raises(ListingValidationError):
        asyncio.run(
            incomplete.service.submit_listing(
                actor=OWNER_ACTOR, listing_id=LISTING_ID, required_versions=VERSIONS
            )
        )
    assert incomplete.commits == 0
    assert incomplete.listings[LISTING_ID].status is ListingStatus.DRAFT
    assert not incomplete.submissions

    non_owner = Scenario(initial_listing=ModerationListing(draft=_complete_draft()))
    for intruder in (OTHER_ACTOR, SUPER_ACTOR):
        with pytest.raises(ListingAccessDeniedError):
            asyncio.run(
                non_owner.service.submit_listing(
                    actor=intruder, listing_id=LISTING_ID, required_versions=VERSIONS
                )
            )
    assert non_owner.commits == 0
    assert non_owner.listings[LISTING_ID].status is ListingStatus.DRAFT

    with pytest.raises(UnregisteredUserError):
        asyncio.run(
            non_owner.service.submit_listing(
                actor=UNREGISTERED_ACTOR,
                listing_id=LISTING_ID,
                required_versions=VERSIONS,
            )
        )

    stale_legal = Scenario(initial_listing=ModerationListing(draft=_complete_draft()))
    stale_legal.users[OWNER_ID] = _user(OWNER_ID, OWNER_ACTOR, terms="old-terms")
    with pytest.raises(AuthorizationDeniedError):
        asyncio.run(
            stale_legal.service.submit_listing(
                actor=OWNER_ACTOR, listing_id=LISTING_ID, required_versions=VERSIONS
            )
        )

    with pytest.raises(ListingNotFoundError):
        asyncio.run(
            non_owner.service.submit_listing(
                actor=OWNER_ACTOR, listing_id=MISSING_ID, required_versions=VERSIONS
            )
        )

    with pytest.raises(ActorMismatchError):
        asyncio.run(
            non_owner.service.submit_listing(
                actor=OWNER_ACTOR,
                listing_id=LISTING_ID,
                required_versions=VERSIONS,
                claimed_telegram_user_id=999,
            )
        )

    with pytest.raises(IdentityValidationError):
        asyncio.run(
            non_owner.service.submit_listing(
                actor=cast(TrustedTelegramIdentity, object()),
                listing_id=LISTING_ID,
                required_versions=VERSIONS,
            )
        )
    with pytest.raises(IdentityValidationError):
        asyncio.run(
            non_owner.service.submit_listing(
                actor=OWNER_ACTOR,
                listing_id=LISTING_ID,
                required_versions=cast(RequiredLegalVersions, object()),
            )
        )
    with pytest.raises(ListingValidationError):
        asyncio.run(
            non_owner.service.submit_listing(
                actor=OWNER_ACTOR,
                listing_id=cast(ListingId, "bad"),
                required_versions=VERSIONS,
            )
        )


def test_rate_limit_boundary_supermoderator_and_fail_closed_outage() -> None:
    scenario = Scenario()
    for index in range(10):
        listing_id = ListingId(UUID(int=500 + index))
        scenario.listings[listing_id] = ModerationListing(
            draft=_complete_draft(owner_id=SUPER_ID, listing_id=listing_id)
        )
        asyncio.run(
            scenario.service.submit_listing(
                actor=SUPER_ACTOR, listing_id=listing_id, required_versions=VERSIONS
            )
        )
    eleventh = ListingId(UUID(int=599))
    scenario.listings[eleventh] = ModerationListing(
        draft=_complete_draft(owner_id=SUPER_ID, listing_id=eleventh)
    )
    opened_before = scenario.uows_opened
    with pytest.raises(RateLimitExceededError) as caught:
        asyncio.run(
            scenario.service.submit_listing(
                actor=SUPER_ACTOR, listing_id=eleventh, required_versions=VERSIONS
            )
        )
    assert caught.value.action is RateLimitAction.LISTING_SUBMIT
    assert caught.value.limit == 10
    assert caught.value.retry_after_seconds == 3600
    assert scenario.uows_opened == opened_before
    assert scenario.listings[eleventh].status is ListingStatus.DRAFT

    scenario.now += timedelta(seconds=3600)
    resumed = asyncio.run(
        scenario.service.submit_listing(
            actor=SUPER_ACTOR, listing_id=eleventh, required_versions=VERSIONS
        )
    )
    assert resumed.listing.status is ListingStatus.PENDING_MODERATION

    outage = Scenario(
        initial_listing=ModerationListing(draft=_complete_draft()), backend_down=True
    )
    with pytest.raises(RateLimiterUnavailableError) as unavailable:
        asyncio.run(
            outage.service.submit_listing(
                actor=OWNER_ACTOR, listing_id=LISTING_ID, required_versions=VERSIONS
            )
        )
    assert unavailable.value.action is RateLimitAction.LISTING_SUBMIT
    assert outage.uows_opened == 0
    assert outage.commits == 0
    assert outage.listings[LISTING_ID].status is ListingStatus.DRAFT


def test_concurrent_change_and_commit_failure_leave_listing_unchanged() -> None:
    scenario: Scenario

    async def mutate_before_save() -> None:
        scenario.listings[LISTING_ID] = ModerationListing(
            draft=replace(_complete_draft(), title="Изменённое название")
        )

    scenario = Scenario(
        initial_listing=ModerationListing(draft=_complete_draft()),
        before_save=mutate_before_save,
    )
    with pytest.raises(ConcurrentListingUpdateError):
        asyncio.run(
            scenario.service.submit_listing(
                actor=OWNER_ACTOR, listing_id=LISTING_ID, required_versions=VERSIONS
            )
        )
    assert scenario.commits == 0
    assert not scenario.submissions
    assert scenario.listings[LISTING_ID].status is ListingStatus.DRAFT

    failing = Scenario(
        initial_listing=ModerationListing(draft=_complete_draft()),
        fail_on_commit=True,
    )
    with pytest.raises(RuntimeError, match="Injected submission commit failure"):
        asyncio.run(
            failing.service.submit_listing(
                actor=OWNER_ACTOR, listing_id=LISTING_ID, required_versions=VERSIONS
            )
        )
    assert failing.commits == 0
    assert not failing.submissions
    assert failing.listings[LISTING_ID].status is ListingStatus.DRAFT


def test_service_requires_validated_rate_limiter() -> None:
    scenario = Scenario()
    with pytest.raises(IdentityValidationError):
        ListingSubmissionService(
            scenario._uow_factory,
            clock=lambda: T1,
            submission_id_factory=lambda: SUBMISSION_ID,
            rate_limiter=cast(PreventiveRateLimitService, None),
        )
