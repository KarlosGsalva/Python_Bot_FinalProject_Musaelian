"""Authorized in-bot public review reads (REV-003..007, REV-009, REV-011..014, AC-REV-15)."""

import weakref
from asyncio import run
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import InitVar, asdict, dataclass, fields, replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Never, cast
from uuid import UUID, SafeUUID

import pytest

from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    UnregisteredUserError,
)
from marketplace.identity.domain.legal import (
    DirectContactDisclosureAction,
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    ActorMismatchError,
    IdentityValidationError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.listings.domain.values import ListingId
from marketplace.reviews.application.public_reads import (
    PublicReviewReadService,
    PublicReviewReadUnavailableError,
)
from marketplace.reviews.domain.public_reads import (
    ListingReviewReadSnapshot,
    ReputationReviewReadSnapshot,
    to_public_review,
)
from marketplace.reviews.domain.values import (
    InvalidReviewReadResultError,
    ListingReviewTarget,
    PublicReviewCategory,
    PublicReviewModerationStatus,
    PublicReviewTarget,
    PublicReviewVisibility,
    RentalConfirmationMethod,
    ReputationReviewCategory,
    ReputationReviewTarget,
    ReviewContentVersion,
    ReviewId,
    ReviewRating,
    ReviewValidationError,
)

NOW = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)
ACTOR = TrustedTelegramIdentity(TelegramUserId(101))
VERSIONS = RequiredLegalVersions("1", "2")
USER = RegisteredUser(
    user_id=UserId(UUID(int=1)),
    telegram_identity=ACTOR,
    display_name="Reader",
    terms_acceptance=TermsOfServiceAcceptance("1", NOW),
    privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("2", NOW),
)
LISTING_ID = ListingId(UUID(int=10))
SUBJECT_ID = UserId(UUID(int=20))
REVIEW_ID_1 = ReviewId(UUID(int=101))
REVIEW_ID_2 = ReviewId(UUID(int=102))
OTHER_LISTING_ID = ListingId(UUID(int=11))
OTHER_SUBJECT_ID = UserId(UUID(int=21))
OTHER_REVIEW_ID = ReviewId(UUID(int=199))


def make_listing_snapshot(**overrides: object) -> ListingReviewReadSnapshot:
    values: dict[str, object] = {
        "review_id": REVIEW_ID_1,
        "listing_id": LISTING_ID,
        "visibility": PublicReviewVisibility.VISIBLE,
        "moderation_status": PublicReviewModerationStatus.APPROVED,
        "published_content": ReviewContentVersion(
            content_version=1,
            rating=ReviewRating(5),
            text="Great drill, <b>clean</b> & ready.",
        ),
        "approved_content_version": 1,
        "published_version": 1,
        "published_at": NOW,
        "is_deleted": False,
        "is_temporarily_hidden": False,
        "confirmation_method": RentalConfirmationMethod.MUTUAL,
        "has_open_rental_dispute": False,
        "has_open_ordinary_dispute": False,
        "has_open_safety_report": False,
    }
    values.update(overrides)
    return cast(Callable[..., ListingReviewReadSnapshot], ListingReviewReadSnapshot)(
        **values
    )


def make_reputation_snapshot(**overrides: object) -> ReputationReviewReadSnapshot:
    values: dict[str, object] = {
        "review_id": REVIEW_ID_1,
        "category": ReputationReviewCategory.OWNER_REPUTATION,
        "subject_user_id": SUBJECT_ID,
        "visibility": PublicReviewVisibility.VISIBLE,
        "moderation_status": PublicReviewModerationStatus.APPROVED,
        "published_content": ReviewContentVersion(
            content_version=1,
            rating=ReviewRating(4),
            text="Punctual owner.",
        ),
        "approved_content_version": 1,
        "published_version": 1,
        "published_at": NOW,
        "is_deleted": False,
        "is_temporarily_hidden": False,
        "has_open_ordinary_dispute": False,
        "has_open_safety_report": False,
    }
    values.update(overrides)
    return cast(
        Callable[..., ReputationReviewReadSnapshot], ReputationReviewReadSnapshot
    )(**values)


class _FakeListingReviewQuery:
    def __init__(self, ports: FakeReviewReadPorts) -> None:
        self._ports = ports

    async def list_for_listing(
        self, listing_id: ListingId
    ) -> Sequence[ListingReviewReadSnapshot]:
        assert listing_id == LISTING_ID
        self._ports.record("query")
        return cast(Sequence[ListingReviewReadSnapshot], self._ports.listing_list)

    async def get_by_id(
        self, listing_id: ListingId, review_id: ReviewId
    ) -> ListingReviewReadSnapshot | None:
        assert listing_id == LISTING_ID and review_id == REVIEW_ID_1
        self._ports.record("query")
        return cast(ListingReviewReadSnapshot | None, self._ports.listing_item)


class _FakeReputationReviewQuery:
    def __init__(self, ports: FakeReviewReadPorts) -> None:
        self._ports = ports

    async def list_for_user(
        self, category: ReputationReviewCategory, subject_user_id: UserId
    ) -> Sequence[ReputationReviewReadSnapshot]:
        assert isinstance(category, ReputationReviewCategory)
        assert subject_user_id == SUBJECT_ID
        self._ports.record("query")
        return cast(Sequence[ReputationReviewReadSnapshot], self._ports.reputation_list)

    async def get_by_id(
        self,
        category: ReputationReviewCategory,
        subject_user_id: UserId,
        review_id: ReviewId,
    ) -> ReputationReviewReadSnapshot | None:
        assert isinstance(category, ReputationReviewCategory)
        assert subject_user_id == SUBJECT_ID and review_id == REVIEW_ID_1
        self._ports.record("query")
        return cast(ReputationReviewReadSnapshot | None, self._ports.reputation_item)


class FakeReviewReadPorts:
    def __init__(
        self,
        *,
        required_versions: RequiredLegalVersions = VERSIONS,
    ) -> None:
        self.user: RegisteredUser | None = USER
        self.within_limit: object = True
        self.allowed: object = True
        self.listing_list: object = [make_listing_snapshot()]
        self.listing_item: object = make_listing_snapshot()
        self.reputation_list: object = [make_reputation_snapshot()]
        self.reputation_item: object = make_reputation_snapshot()
        self.calls: list[str] = []
        self.seen_targets: list[PublicReviewTarget] = []
        self.failure: str | None = None
        self.failure_error: Exception | None = None
        self.service = self.build_service(required_versions)

    def build_service(
        self, required_versions: RequiredLegalVersions
    ) -> PublicReviewReadService:
        return PublicReviewReadService(
            identities=self,
            access=self,
            limits=self,
            listing_reviews=_FakeListingReviewQuery(self),
            reputation_reviews=_FakeReputationReviewQuery(self),
            required_versions=required_versions,
        )

    def record(self, operation: str) -> None:
        self.calls.append(operation)
        if self.failure == operation:
            if self.failure_error is not None:
                raise self.failure_error
            raise RuntimeError("private backend secret detail")

    async def allow_public_review_read(self, actor: TrustedTelegramIdentity) -> bool:
        assert actor == ACTOR
        self.record("limit")
        return cast(bool, self.within_limit)

    async def get_by_telegram_user_id(
        self, telegram_user_id: TelegramUserId, /
    ) -> RegisteredUser | None:
        assert telegram_user_id == ACTOR.telegram_user_id
        self.record("identity")
        return self.user

    async def may_read_public_reviews(
        self, user_id: UserId, target: PublicReviewTarget
    ) -> bool:
        assert self.user is not None and user_id == self.user.user_id
        self.seen_targets.append(target)
        self.record("access")
        return cast(bool, self.allowed)


def test_authorized_reads_succeed_without_optional_contacts_or_disclosure_consent() -> (
    None
):
    withdrawn_user = USER.record_direct_contact_disclosure(
        actor=ACTOR,
        action=DirectContactDisclosureAction.WITHDRAWN,
        version="dc-1",
        recorded_at=NOW,
    )
    assert withdrawn_user.phone is None and withdrawn_user.email is None

    ports = FakeReviewReadPorts()
    ports.user = withdrawn_user
    renter_snapshot = make_reputation_snapshot(
        review_id=REVIEW_ID_2,
        category=ReputationReviewCategory.RENTER_REPUTATION,
        published_content=ReviewContentVersion(
            content_version=2, rating=ReviewRating(5), text="Careful renter."
        ),
        approved_content_version=2,
        published_version=2,
    )

    listing_items = run(
        ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID)
    )
    assert len(listing_items) == 1
    listing_review = listing_items[0]
    assert {
        f.name: getattr(listing_review, f.name) for f in fields(listing_review)
    } == {
        "review_id": REVIEW_ID_1,
        "listing_id": LISTING_ID,
        "published_version": 1,
        "rating": ReviewRating(5),
        "text": "Great drill, <b>clean</b> & ready.",
        "confirmation_method": RentalConfirmationMethod.MUTUAL,
        "has_open_rental_dispute": False,
        "published_at": NOW,
        "category": PublicReviewCategory.LISTING,
    }
    assert "Great drill" not in repr(listing_review)

    single_listing = run(
        ports.service.get_listing_review(
            actor=ACTOR,
            listing_id=LISTING_ID,
            review_id=REVIEW_ID_1,
            claimed_telegram_user_id=ACTOR.telegram_user_id.value,
        )
    )
    assert single_listing == listing_review

    owner_items = run(
        ports.service.list_reputation_reviews(
            actor=ACTOR,
            category=ReputationReviewCategory.OWNER_REPUTATION,
            subject_user_id=SUBJECT_ID,
        )
    )
    assert len(owner_items) == 1
    owner_review = owner_items[0]
    assert {f.name: getattr(owner_review, f.name) for f in fields(owner_review)} == {
        "review_id": REVIEW_ID_1,
        "subject_user_id": SUBJECT_ID,
        "category": ReputationReviewCategory.OWNER_REPUTATION,
        "published_version": 1,
        "rating": ReviewRating(4),
        "text": "Punctual owner.",
        "published_at": NOW,
    }
    assert "Punctual owner" not in repr(owner_review)

    ports.reputation_list = [renter_snapshot]
    ports.reputation_item = replace(renter_snapshot, review_id=REVIEW_ID_1)
    renter_items = run(
        ports.service.list_reputation_reviews(
            actor=ACTOR,
            category=ReputationReviewCategory.RENTER_REPUTATION,
            subject_user_id=SUBJECT_ID,
        )
    )
    assert len(renter_items) == 1
    assert renter_items[0].category is ReputationReviewCategory.RENTER_REPUTATION
    assert renter_items[0].published_version == 2

    single_renter = run(
        ports.service.get_reputation_review(
            actor=ACTOR,
            category=ReputationReviewCategory.RENTER_REPUTATION,
            subject_user_id=SUBJECT_ID,
            review_id=REVIEW_ID_1,
        )
    )
    assert single_renter is not None
    assert single_renter.category is ReputationReviewCategory.RENTER_REPUTATION
    assert ports.calls == ["limit", "identity", "access", "query"] * 5
    assert ports.seen_targets == [
        ListingReviewTarget(LISTING_ID),
        ListingReviewTarget(LISTING_ID),
        ReputationReviewTarget(ReputationReviewCategory.OWNER_REPUTATION, SUBJECT_ID),
        ReputationReviewTarget(ReputationReviewCategory.RENTER_REPUTATION, SUBJECT_ID),
        ReputationReviewTarget(ReputationReviewCategory.RENTER_REPUTATION, SUBJECT_ID),
    ]


def test_list_reads_preserve_port_order_and_omit_consistent_non_visible_reviews() -> (
    None
):
    first = make_listing_snapshot(review_id=REVIEW_ID_2)
    hidden = make_listing_snapshot(
        review_id=OTHER_REVIEW_ID,
        visibility=PublicReviewVisibility.NOT_VISIBLE,
        is_temporarily_hidden=True,
    )
    second = make_listing_snapshot(review_id=REVIEW_ID_1)
    ports = FakeReviewReadPorts()
    ports.listing_list = [first, hidden, second]

    result = run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))
    assert [item.review_id for item in result] == [REVIEW_ID_2, REVIEW_ID_1]


@pytest.mark.parametrize(
    "bad_call",
    [
        lambda s: s.list_listing_reviews(
            actor=cast(TrustedTelegramIdentity, 101), listing_id=LISTING_ID
        ),
        lambda s: s.get_listing_review(
            actor=ACTOR,
            listing_id=LISTING_ID,
            review_id=REVIEW_ID_1,
            claimed_telegram_user_id=999,
        ),
        lambda s: s.list_listing_reviews(
            actor=ACTOR, listing_id=cast(ListingId, LISTING_ID.value)
        ),
        lambda s: s.get_listing_review(
            actor=ACTOR,
            listing_id=LISTING_ID,
            review_id=cast(ReviewId, REVIEW_ID_1.value),
        ),
        lambda s: s.get_listing_review(
            actor=ACTOR,
            listing_id=LISTING_ID,
            review_id=cast(ReviewId, None),
        ),
        lambda s: s.list_reputation_reviews(
            actor=ACTOR,
            category=cast(ReputationReviewCategory, PublicReviewCategory.LISTING),
            subject_user_id=SUBJECT_ID,
        ),
        lambda s: s.list_reputation_reviews(
            actor=ACTOR,
            category=cast(ReputationReviewCategory, "BOT_FEEDBACK"),
            subject_user_id=SUBJECT_ID,
        ),
        lambda s: s.list_reputation_reviews(
            actor=ACTOR,
            category=ReputationReviewCategory.OWNER_REPUTATION,
            subject_user_id=cast(UserId, SUBJECT_ID.value),
        ),
        lambda s: s.get_reputation_review(
            actor=ACTOR,
            category=ReputationReviewCategory.OWNER_REPUTATION,
            subject_user_id=SUBJECT_ID,
            review_id=cast(ReviewId, "bad"),
        ),
    ],
)
def test_invalid_requests_never_touch_any_port(
    bad_call: Callable[[PublicReviewReadService], Awaitable[object]],
) -> None:
    ports = FakeReviewReadPorts()
    with pytest.raises(
        (IdentityValidationError, ActorMismatchError, ReviewValidationError)
    ):
        run(bad_call(ports.service))
    assert not ports.calls


def test_invalid_required_versions_rejected_before_any_port_call() -> None:
    ports = FakeReviewReadPorts(
        required_versions=cast(RequiredLegalVersions, ("1", "2"))
    )
    with pytest.raises(IdentityValidationError):
        run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))
    assert not ports.calls


@pytest.mark.parametrize(
    ("user", "expected_error"),
    [
        (None, UnregisteredUserError),
        (replace(USER, terms_acceptance=None), AuthorizationDeniedError),
        (
            replace(USER, terms_acceptance=TermsOfServiceAcceptance("old", NOW)),
            AuthorizationDeniedError,
        ),
        (replace(USER, privacy_notice_acknowledgment=None), AuthorizationDeniedError),
        (
            replace(
                USER,
                privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("1", NOW),
            ),
            AuthorizationDeniedError,
        ),
    ],
)
def test_registration_and_legal_gates_stop_before_access_and_query(
    user: RegisteredUser | None,
    expected_error: type[Exception],
) -> None:
    ports = FakeReviewReadPorts()
    ports.user = user
    with pytest.raises(expected_error):
        run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))
    assert ports.calls == ["limit", "identity"]

    ports.calls.clear()
    with pytest.raises(expected_error):
        run(
            ports.service.get_reputation_review(
                actor=ACTOR,
                category=ReputationReviewCategory.OWNER_REPUTATION,
                subject_user_id=SUBJECT_ID,
                review_id=REVIEW_ID_1,
            )
        )
    assert ports.calls == ["limit", "identity"]


@pytest.mark.parametrize("limit_result", [False, None, 1, "yes"])
def test_denied_preventive_limit_stops_before_identity_and_query(
    limit_result: object,
) -> None:
    ports = FakeReviewReadPorts()
    ports.within_limit = limit_result
    with pytest.raises(AuthorizationDeniedError):
        run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))
    assert ports.calls == ["limit"]


@pytest.mark.parametrize("access_result", [False, None, 1, "yes"])
def test_denied_operation_access_stops_before_query(access_result: object) -> None:
    ports = FakeReviewReadPorts()
    ports.allowed = access_result
    with pytest.raises(AuthorizationDeniedError):
        run(
            ports.service.get_listing_review(
                actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
            )
        )
    assert ports.calls == ["limit", "identity", "access"]


@pytest.mark.parametrize(
    "snapshot",
    [
        None,
        make_listing_snapshot(
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            moderation_status=PublicReviewModerationStatus.PENDING,
            published_content=None,
            approved_content_version=None,
            published_version=None,
            published_at=None,
            confirmation_method=None,
            has_open_rental_dispute=None,
        ),
        make_listing_snapshot(
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            moderation_status=PublicReviewModerationStatus.REJECTED,
            published_content=None,
            approved_content_version=None,
            published_version=None,
            published_at=None,
            confirmation_method=None,
            has_open_rental_dispute=None,
        ),
        make_listing_snapshot(
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            moderation_status=PublicReviewModerationStatus.APPROVED,
            published_content=None,
            approved_content_version=1,
            published_version=None,
            published_at=None,
        ),
        make_listing_snapshot(
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            is_deleted=True,
        ),
        make_listing_snapshot(
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            is_temporarily_hidden=True,
        ),
        make_listing_snapshot(
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            moderation_status=PublicReviewModerationStatus.PENDING,
            published_content=None,
            approved_content_version=1,
            published_version=None,
            published_at=None,
        ),
        # Previously published approved content no longer authorized for public display
        make_listing_snapshot(
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            moderation_status=PublicReviewModerationStatus.APPROVED,
            is_deleted=False,
            is_temporarily_hidden=False,
        ),
    ],
)
def test_missing_and_consistent_not_visible_listing_reviews_return_uniform_none(
    snapshot: ListingReviewReadSnapshot | None,
) -> None:
    ports = FakeReviewReadPorts()
    ports.listing_item = snapshot
    assert (
        run(
            ports.service.get_listing_review(
                actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
            )
        )
        is None
    )
    if snapshot is not None:
        ports.listing_list = [snapshot]
        assert (
            run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))
            == ()
        )


@pytest.mark.parametrize(
    "snapshot",
    [
        None,
        make_reputation_snapshot(
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            moderation_status=PublicReviewModerationStatus.PENDING,
            published_content=None,
            approved_content_version=None,
            published_version=None,
            published_at=None,
        ),
        make_reputation_snapshot(
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            is_deleted=True,
        ),
        make_reputation_snapshot(
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            is_temporarily_hidden=True,
        ),
        make_reputation_snapshot(
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            moderation_status=PublicReviewModerationStatus.APPROVED,
            is_deleted=False,
            is_temporarily_hidden=False,
        ),
    ],
)
def test_missing_and_consistent_not_visible_reputation_reviews_return_uniform_none(
    snapshot: ReputationReviewReadSnapshot | None,
) -> None:
    ports = FakeReviewReadPorts()
    ports.reputation_item = snapshot
    assert (
        run(
            ports.service.get_reputation_review(
                actor=ACTOR,
                category=ReputationReviewCategory.OWNER_REPUTATION,
                subject_user_id=SUBJECT_ID,
                review_id=REVIEW_ID_1,
            )
        )
        is None
    )
    if snapshot is not None:
        ports.reputation_list = [snapshot]
        assert (
            run(
                ports.service.list_reputation_reviews(
                    actor=ACTOR,
                    category=ReputationReviewCategory.OWNER_REPUTATION,
                    subject_user_id=SUBJECT_ID,
                )
            )
            == ()
        )


@pytest.mark.parametrize(
    "bad_snapshot",
    [
        # Stale approval paired with changed content
        make_listing_snapshot(
            published_content=ReviewContentVersion(2, ReviewRating(5), "Edited"),
            approved_content_version=1,
            published_version=1,
        ),
        make_listing_snapshot(
            published_content=ReviewContentVersion(2, ReviewRating(5), "Edited"),
            approved_content_version=1,
            published_version=2,
        ),
        # Mismatched publication and approval versions
        make_listing_snapshot(approved_content_version=1, published_version=2),
        make_listing_snapshot(approved_content_version=2, published_version=1),
        make_listing_snapshot(approved_content_version=None, published_version=1),
        make_listing_snapshot(
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            published_content=None,
            approved_content_version=1,
            published_version=2,
        ),
        make_listing_snapshot(
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            published_content=None,
            approved_content_version=1,
            published_version=1,
            published_at=None,
        ),
        make_listing_snapshot(
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            published_content=None,
            approved_content_version=1,
            published_version=None,
            published_at=NOW,
        ),
        make_listing_snapshot(
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            moderation_status=PublicReviewModerationStatus.APPROVED,
            published_content=None,
            approved_content_version=None,
            published_version=None,
            published_at=None,
        ),
        # Unapproved content attached
        make_listing_snapshot(moderation_status=PublicReviewModerationStatus.PENDING),
        make_listing_snapshot(moderation_status=PublicReviewModerationStatus.REJECTED),
        make_listing_snapshot(
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            moderation_status=PublicReviewModerationStatus.PENDING,
        ),
        # Unresolved or invalid visibility
        make_listing_snapshot(visibility=PublicReviewVisibility.UNRESOLVED),
        make_listing_snapshot(visibility=cast(PublicReviewVisibility, None)),
        make_listing_snapshot(visibility=cast(PublicReviewVisibility, "VISIBLE")),
        # Contradictory VISIBLE states
        make_listing_snapshot(is_deleted=True),
        make_listing_snapshot(is_temporarily_hidden=True),
        make_listing_snapshot(published_content=None),
        make_listing_snapshot(published_at=None),
        make_listing_snapshot(published_version=None),
        # H2: Missing or invalid confirmation method / explicit rental dispute flag
        make_listing_snapshot(has_open_rental_dispute=None),
        make_listing_snapshot(confirmation_method=None),
        make_listing_snapshot(
            confirmation_method=cast(RentalConfirmationMethod, "MUTUAL")
        ),
        make_listing_snapshot(
            confirmation_method=cast(
                RentalConfirmationMethod, "ADMINISTRATIVE_REJECTION"
            )
        ),
        make_listing_snapshot(confirmation_method=cast(RentalConfirmationMethod, 1)),
        make_listing_snapshot(
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            confirmation_method=cast(RentalConfirmationMethod, object()),
        ),
        make_listing_snapshot(has_open_rental_dispute=cast(bool, 0)),
        make_listing_snapshot(has_open_rental_dispute=cast(bool, 1)),
        make_listing_snapshot(has_open_rental_dispute=cast(bool, "false")),
        make_listing_snapshot(
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            has_open_rental_dispute=cast(bool, "true"),
        ),
        # Non-boolean flags
        make_listing_snapshot(is_deleted=cast(bool, 0)),
        make_listing_snapshot(is_temporarily_hidden=cast(bool, 1)),
        make_listing_snapshot(has_open_ordinary_dispute=cast(bool, "false")),
        make_listing_snapshot(has_open_safety_report=cast(bool, None)),
        # Bad primitive types / timestamps / versions / target mismatch
        make_listing_snapshot(published_at=datetime(2026, 2, 1, 12, 0)),
        make_listing_snapshot(
            published_at=datetime(
                2026, 2, 1, 15, 0, tzinfo=timezone(timedelta(hours=3))
            )
        ),
        make_listing_snapshot(approved_content_version=0),
        make_listing_snapshot(approved_content_version=cast(int, True)),
        make_listing_snapshot(published_version=cast(int, True)),
        make_listing_snapshot(
            published_content=cast(ReviewContentVersion, "not-content")
        ),
        make_listing_snapshot(listing_id=OTHER_LISTING_ID),
        make_listing_snapshot(review_id=cast(ReviewId, "bad")),
        make_listing_snapshot(
            moderation_status=cast(PublicReviewModerationStatus, "APPROVED")
        ),
    ],
)
def test_inconsistent_listing_snapshot_fails_closed_on_single_and_mixed_list_reads(
    bad_snapshot: ListingReviewReadSnapshot,
) -> None:
    ports = FakeReviewReadPorts()
    ports.listing_item = bad_snapshot
    with pytest.raises(PublicReviewReadUnavailableError):
        run(
            ports.service.get_listing_review(
                actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
            )
        )

    valid_first = make_listing_snapshot(review_id=REVIEW_ID_2)
    ports.listing_list = [valid_first, bad_snapshot]
    with pytest.raises(PublicReviewReadUnavailableError):
        run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))


@pytest.mark.parametrize(
    "bad_snapshot",
    [
        make_reputation_snapshot(
            published_content=ReviewContentVersion(2, ReviewRating(3), "Edited"),
            approved_content_version=1,
            published_version=1,
        ),
        make_reputation_snapshot(approved_content_version=1, published_version=2),
        make_reputation_snapshot(
            moderation_status=PublicReviewModerationStatus.PENDING
        ),
        make_reputation_snapshot(visibility=PublicReviewVisibility.UNRESOLVED),
        make_reputation_snapshot(is_deleted=True),
        make_reputation_snapshot(is_temporarily_hidden=True),
        make_reputation_snapshot(published_content=None),
        make_reputation_snapshot(is_deleted=cast(bool, "false")),
        make_reputation_snapshot(category=ReputationReviewCategory.RENTER_REPUTATION),
        make_reputation_snapshot(subject_user_id=OTHER_SUBJECT_ID),
    ],
)
def test_inconsistent_reputation_snapshot_fails_closed_on_single_and_mixed_list_reads(
    bad_snapshot: ReputationReviewReadSnapshot,
) -> None:
    ports = FakeReviewReadPorts()
    ports.reputation_item = bad_snapshot
    with pytest.raises(PublicReviewReadUnavailableError):
        run(
            ports.service.get_reputation_review(
                actor=ACTOR,
                category=ReputationReviewCategory.OWNER_REPUTATION,
                subject_user_id=SUBJECT_ID,
                review_id=REVIEW_ID_1,
            )
        )

    valid_first = make_reputation_snapshot(review_id=REVIEW_ID_2)
    ports.reputation_list = [valid_first, bad_snapshot]
    with pytest.raises(PublicReviewReadUnavailableError):
        run(
            ports.service.list_reputation_reviews(
                actor=ACTOR,
                category=ReputationReviewCategory.OWNER_REPUTATION,
                subject_user_id=SUBJECT_ID,
            )
        )


def test_snapshot_construction_requires_explicit_fields_with_no_defaults() -> None:
    listing_kwargs: dict[str, object] = {
        "review_id": REVIEW_ID_1,
        "listing_id": LISTING_ID,
        "visibility": PublicReviewVisibility.VISIBLE,
        "moderation_status": PublicReviewModerationStatus.APPROVED,
        "published_content": ReviewContentVersion(1, ReviewRating(5), "Ok"),
        "approved_content_version": 1,
        "published_version": 1,
        "published_at": NOW,
        "is_deleted": False,
        "is_temporarily_hidden": False,
        "confirmation_method": RentalConfirmationMethod.UNILATERAL,
        "has_open_rental_dispute": False,
        "has_open_ordinary_dispute": False,
        "has_open_safety_report": False,
    }
    listing_ctor = cast(Callable[..., object], ListingReviewReadSnapshot)
    for omitted in listing_kwargs:
        partial = {k: v for k, v in listing_kwargs.items() if k != omitted}
        with pytest.raises(TypeError):
            listing_ctor(**partial)

    reputation_kwargs: dict[str, object] = {
        "review_id": REVIEW_ID_1,
        "category": ReputationReviewCategory.OWNER_REPUTATION,
        "subject_user_id": SUBJECT_ID,
        "visibility": PublicReviewVisibility.VISIBLE,
        "moderation_status": PublicReviewModerationStatus.APPROVED,
        "published_content": ReviewContentVersion(1, ReviewRating(4), "Ok"),
        "approved_content_version": 1,
        "published_version": 1,
        "published_at": NOW,
        "is_deleted": False,
        "is_temporarily_hidden": False,
        "has_open_ordinary_dispute": False,
        "has_open_safety_report": False,
    }
    reputation_ctor = cast(Callable[..., object], ReputationReviewReadSnapshot)
    for omitted in reputation_kwargs:
        partial = {k: v for k, v in reputation_kwargs.items() if k != omitted}
        with pytest.raises(TypeError):
            reputation_ctor(**partial)


@pytest.mark.parametrize("method", list(RentalConfirmationMethod))
@pytest.mark.parametrize("has_open_rental_dispute", [False, True])
def test_listing_reviews_expose_all_affirmative_methods_and_explicit_dispute_state(
    method: RentalConfirmationMethod,
    has_open_rental_dispute: bool,
) -> None:
    ports = FakeReviewReadPorts()
    ports.listing_item = make_listing_snapshot(
        confirmation_method=method,
        has_open_rental_dispute=has_open_rental_dispute,
        has_open_ordinary_dispute=True,
        has_open_safety_report=True,
    )
    result = run(
        ports.service.get_listing_review(
            actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
        )
    )
    assert result is not None
    assert result.confirmation_method is method
    assert result.has_open_rental_dispute is has_open_rental_dispute


def test_ordinary_dispute_and_safety_report_alone_do_not_hide_reputation_reviews() -> (
    None
):
    ports = FakeReviewReadPorts()
    ports.reputation_item = make_reputation_snapshot(
        has_open_ordinary_dispute=True,
        has_open_safety_report=True,
    )
    result = run(
        ports.service.get_reputation_review(
            actor=ACTOR,
            category=ReputationReviewCategory.OWNER_REPUTATION,
            subject_user_id=SUBJECT_ID,
            review_id=REVIEW_ID_1,
        )
    )
    assert result is not None
    assert not hasattr(result, "has_open_rental_dispute")
    assert not hasattr(result, "confirmation_method")
    assert not hasattr(result, "has_open_ordinary_dispute")
    assert not hasattr(result, "has_open_safety_report")


def test_repeated_reads_reflect_method_dispute_and_protective_hiding_transitions() -> (
    None
):
    ports = FakeReviewReadPorts()
    base = make_listing_snapshot(
        confirmation_method=RentalConfirmationMethod.UNILATERAL,
        has_open_rental_dispute=False,
    )
    ports.listing_item = base
    first = run(
        ports.service.get_listing_review(
            actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
        )
    )
    assert first is not None
    assert first.confirmation_method is RentalConfirmationMethod.UNILATERAL
    assert first.has_open_rental_dispute is False

    for next_method in (
        RentalConfirmationMethod.MUTUAL,
        RentalConfirmationMethod.TIMEOUT_BASED,
        RentalConfirmationMethod.ADMINISTRATIVE,
    ):
        ports.listing_item = replace(base, confirmation_method=next_method)
        updated = run(
            ports.service.get_listing_review(
                actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
            )
        )
        assert updated is not None
        assert updated.confirmation_method is next_method
        assert updated.review_id == first.review_id
        assert updated.published_version == first.published_version
        assert updated.rating == first.rating

    ports.listing_item = replace(base, has_open_rental_dispute=True)
    disputed = run(
        ports.service.get_listing_review(
            actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
        )
    )
    assert disputed is not None and disputed.has_open_rental_dispute is True

    ports.listing_item = replace(base, has_open_rental_dispute=False)
    resolved = run(
        ports.service.get_listing_review(
            actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
        )
    )
    assert resolved is not None and resolved.has_open_rental_dispute is False

    ports.listing_item = replace(
        base,
        visibility=PublicReviewVisibility.NOT_VISIBLE,
        is_temporarily_hidden=True,
    )
    hidden = run(
        ports.service.get_listing_review(
            actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
        )
    )
    assert hidden is None


def test_repeated_reads_recheck_frozen_user_replacement_and_new_required_versions() -> (
    None
):
    ports = FakeReviewReadPorts()
    assert (
        run(
            ports.service.get_listing_review(
                actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
            )
        )
        is not None
    )

    # Replace frozen RegisteredUser returned by fake IdentityLookup (withdrawal)
    ports.calls.clear()
    ports.user = USER.update_legal_records(
        actor=ACTOR,
        recorded_at=NOW + timedelta(minutes=5),
        accepted_terms_version=None,
    )
    with pytest.raises(AuthorizationDeniedError):
        run(
            ports.service.get_listing_review(
                actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
            )
        )
    assert ports.calls == ["limit", "identity"]

    ports.calls.clear()
    ports.user = USER.update_legal_records(
        actor=ACTOR,
        recorded_at=NOW + timedelta(minutes=6),
        acknowledged_privacy_notice_version=None,
    )
    with pytest.raises(AuthorizationDeniedError):
        run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))
    assert ports.calls == ["limit", "identity"]

    # Restore current user, then construct new service with bumped immutable versions
    ports.user = USER
    for bumped in (RequiredLegalVersions("2", "2"), RequiredLegalVersions("1", "3")):
        ports.calls.clear()
        bumped_service = ports.build_service(bumped)
        with pytest.raises(AuthorizationDeniedError):
            run(bumped_service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))
        assert ports.calls == ["limit", "identity"]

    # Subsequent access or rate-limit revocation on original service stops immediately
    ports.calls.clear()
    ports.allowed = False
    with pytest.raises(AuthorizationDeniedError):
        run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))
    assert ports.calls == ["limit", "identity", "access"]

    ports.calls.clear()
    ports.allowed = True
    ports.within_limit = False
    with pytest.raises(AuthorizationDeniedError):
        run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))
    assert ports.calls == ["limit"]


@pytest.mark.parametrize("failure", ["limit", "identity", "access", "query"])
def test_unexpected_port_failures_are_sanitized(failure: str) -> None:
    ports = FakeReviewReadPorts()
    ports.failure = failure
    with pytest.raises(PublicReviewReadUnavailableError) as error:
        run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))
    assert "private" not in str(error.value)
    assert error.value.__suppress_context__
    assert ports.calls[-1] == failure


def test_wrong_actor_identity_record_fails_closed_before_access_and_query() -> None:
    ports = FakeReviewReadPorts()
    ports.user = replace(
        USER, telegram_identity=TrustedTelegramIdentity(TelegramUserId(999))
    )
    with pytest.raises(PublicReviewReadUnavailableError):
        run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))
    assert ports.calls == ["limit", "identity"]


@pytest.mark.parametrize(
    "bad_container",
    [None, "abc", b"abc", bytearray(b"abc"), 123, {make_listing_snapshot()}],
)
def test_malformed_list_container_fails_closed(bad_container: object) -> None:
    ports = FakeReviewReadPorts()
    ports.listing_list = bad_container
    with pytest.raises(PublicReviewReadUnavailableError):
        run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))


def test_wrong_snapshot_type_wrong_review_id_and_duplicates_fail_closed() -> None:
    ports = FakeReviewReadPorts()
    ports.listing_item = object()
    with pytest.raises(PublicReviewReadUnavailableError):
        run(
            ports.service.get_listing_review(
                actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
            )
        )

    ports.listing_item = make_listing_snapshot(review_id=REVIEW_ID_2)
    with pytest.raises(PublicReviewReadUnavailableError):
        run(
            ports.service.get_listing_review(
                actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
            )
        )

    ports.reputation_item = make_reputation_snapshot(review_id=REVIEW_ID_2)
    with pytest.raises(PublicReviewReadUnavailableError):
        run(
            ports.service.get_reputation_review(
                actor=ACTOR,
                category=ReputationReviewCategory.OWNER_REPUTATION,
                subject_user_id=SUBJECT_ID,
                review_id=REVIEW_ID_1,
            )
        )

    # Duplicate review_id fails closed even when one copy is NOT_VISIBLE
    ports.listing_list = [
        make_listing_snapshot(review_id=REVIEW_ID_1),
        make_listing_snapshot(
            review_id=REVIEW_ID_1,
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            is_temporarily_hidden=True,
        ),
    ]
    with pytest.raises(PublicReviewReadUnavailableError):
        run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))

    ports.reputation_list = [
        make_reputation_snapshot(review_id=REVIEW_ID_1),
        make_reputation_snapshot(review_id=REVIEW_ID_1),
    ]
    with pytest.raises(PublicReviewReadUnavailableError):
        run(
            ports.service.list_reputation_reviews(
                actor=ACTOR,
                category=ReputationReviewCategory.OWNER_REPUTATION,
                subject_user_id=SUBJECT_ID,
            )
        )


def test_domain_value_boundaries_and_cross_category_projection_guards() -> None:
    assert ReviewRating(1).value == 1
    assert ReviewRating(5).value == 5
    for bad_rating in (0, 6, True, False, 2.5, Decimal("4"), None, "5"):
        with pytest.raises(ReviewValidationError):
            ReviewRating(cast(int, bad_rating))

    with pytest.raises(ReviewValidationError):
        ReviewId(cast(UUID, "not-a-uuid"))

    # Empty text is allowed (no invented OQ-024 length/blank rules)
    empty_content = ReviewContentVersion(1, ReviewRating(3), "")
    assert empty_content.text == ""
    assert "text" not in repr(empty_content)

    for bad_version in (0, -1, True, False, 1.0, "1"):
        with pytest.raises(ReviewValidationError):
            ReviewContentVersion(cast(int, bad_version), ReviewRating(3), "ok")
    with pytest.raises(ReviewValidationError):
        ReviewContentVersion(1, cast(ReviewRating, 3), "ok")
    with pytest.raises(ReviewValidationError):
        ReviewContentVersion(1, ReviewRating(3), cast(str, None))

    with pytest.raises(ReviewValidationError):
        ListingReviewTarget(cast(ListingId, LISTING_ID.value))
    with pytest.raises(ReviewValidationError):
        ReputationReviewTarget(
            cast(ReputationReviewCategory, PublicReviewCategory.LISTING), SUBJECT_ID
        )
    with pytest.raises(ReviewValidationError):
        ReputationReviewTarget(
            ReputationReviewCategory.OWNER_REPUTATION, cast(UserId, SUBJECT_ID.value)
        )

    # Cross-category snapshot/target mismatches fail closed
    with pytest.raises(InvalidReviewReadResultError):
        to_public_review(
            cast(ListingReviewReadSnapshot, make_reputation_snapshot()),
            ListingReviewTarget(LISTING_ID),
        )
    with pytest.raises(InvalidReviewReadResultError):
        to_public_review(
            cast(ReputationReviewReadSnapshot, make_listing_snapshot()),
            ReputationReviewTarget(
                ReputationReviewCategory.OWNER_REPUTATION, SUBJECT_ID
            ),
        )
    with pytest.raises(InvalidReviewReadResultError):
        to_public_review(
            make_listing_snapshot(),
            cast(ListingReviewTarget, object()),
        )


@dataclass(frozen=True, repr=False, kw_only=True)
class _DerivedListingSnapshot(ListingReviewReadSnapshot):
    admin_note: str = "internal"


@dataclass(frozen=True, repr=False, kw_only=True)
class _DerivedReputationSnapshot(ReputationReviewReadSnapshot):
    admin_note: str = "internal"


@dataclass(frozen=True, slots=True)
class _DerivedReviewRating(ReviewRating):
    admin_note: str = "internal moderator note"


@dataclass(frozen=True, slots=True)
class _DerivedReviewId(ReviewId):
    pass


@dataclass(frozen=True, slots=True)
class _DerivedListingId(ListingId):
    pass


@dataclass(frozen=True, slots=True)
class _DerivedUserId(UserId):
    pass


class _DerivedUUID(UUID):
    pass


class _DerivedDatetime(datetime):
    pass


@dataclass(frozen=True, slots=True, repr=False)
class _DerivedContentVersion(ReviewContentVersion):
    admin_note: str = "internal"


@dataclass(frozen=True, slots=True)
class _DerivedListingTarget(ListingReviewTarget):
    pass


@dataclass(frozen=True, slots=True)
class _DerivedReputationTarget(ReputationReviewTarget):
    pass


@pytest.mark.parametrize(
    "proxied_visibility",
    [
        PublicReviewVisibility.NOT_VISIBLE,
        PublicReviewVisibility.UNRESOLVED,
        PublicReviewVisibility.VISIBLE,
    ],
)
def test_h4_weakref_proxy_visibility_fails_closed_for_both_categories(
    proxied_visibility: PublicReviewVisibility,
) -> None:
    proxy_vis = cast(PublicReviewVisibility, weakref.proxy(proxied_visibility))
    ports = FakeReviewReadPorts()

    bad_listing = make_listing_snapshot(visibility=proxy_vis)
    ports.listing_item = bad_listing
    with pytest.raises(PublicReviewReadUnavailableError):
        run(
            ports.service.get_listing_review(
                actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
            )
        )
    ports.listing_list = [make_listing_snapshot(review_id=REVIEW_ID_2), bad_listing]
    with pytest.raises(PublicReviewReadUnavailableError):
        run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))

    bad_reputation = make_reputation_snapshot(visibility=proxy_vis)
    ports.reputation_item = bad_reputation
    with pytest.raises(PublicReviewReadUnavailableError):
        run(
            ports.service.get_reputation_review(
                actor=ACTOR,
                category=ReputationReviewCategory.OWNER_REPUTATION,
                subject_user_id=SUBJECT_ID,
                review_id=REVIEW_ID_1,
            )
        )
    ports.reputation_list = [
        make_reputation_snapshot(review_id=REVIEW_ID_2),
        bad_reputation,
    ]
    with pytest.raises(PublicReviewReadUnavailableError):
        run(
            ports.service.list_reputation_reviews(
                actor=ACTOR,
                category=ReputationReviewCategory.OWNER_REPUTATION,
                subject_user_id=SUBJECT_ID,
            )
        )


def test_h4_weakref_proxy_status_and_confirmation_method_fail_closed() -> None:
    ports = FakeReviewReadPorts()
    ports.listing_item = make_listing_snapshot(
        moderation_status=cast(
            PublicReviewModerationStatus,
            weakref.proxy(PublicReviewModerationStatus.APPROVED),
        )
    )
    with pytest.raises(PublicReviewReadUnavailableError):
        run(
            ports.service.get_listing_review(
                actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
            )
        )

    ports.listing_item = make_listing_snapshot(
        confirmation_method=cast(
            RentalConfirmationMethod,
            weakref.proxy(RentalConfirmationMethod.MUTUAL),
        )
    )
    with pytest.raises(PublicReviewReadUnavailableError):
        run(
            ports.service.get_listing_review(
                actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
            )
        )


def test_h5_derived_snapshots_and_proxied_snapshots_fail_closed() -> None:
    ports = FakeReviewReadPorts()
    derived_listing = _DerivedListingSnapshot(
        review_id=REVIEW_ID_1,
        listing_id=LISTING_ID,
        visibility=PublicReviewVisibility.VISIBLE,
        moderation_status=PublicReviewModerationStatus.APPROVED,
        published_content=ReviewContentVersion(1, ReviewRating(5), "Ok"),
        approved_content_version=1,
        published_version=1,
        published_at=NOW,
        is_deleted=False,
        is_temporarily_hidden=False,
        confirmation_method=RentalConfirmationMethod.MUTUAL,
        has_open_rental_dispute=False,
        has_open_ordinary_dispute=False,
        has_open_safety_report=False,
    )
    valid_listing = make_listing_snapshot(review_id=REVIEW_ID_2)
    for bad in (derived_listing, weakref.proxy(derived_listing)):
        ports.listing_item = bad
        with pytest.raises(PublicReviewReadUnavailableError):
            run(
                ports.service.get_listing_review(
                    actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
                )
            )
        ports.listing_list = [valid_listing, bad]
        with pytest.raises(PublicReviewReadUnavailableError):
            run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))

    derived_reputation = _DerivedReputationSnapshot(
        review_id=REVIEW_ID_1,
        category=ReputationReviewCategory.OWNER_REPUTATION,
        subject_user_id=SUBJECT_ID,
        visibility=PublicReviewVisibility.VISIBLE,
        moderation_status=PublicReviewModerationStatus.APPROVED,
        published_content=ReviewContentVersion(1, ReviewRating(4), "Ok"),
        approved_content_version=1,
        published_version=1,
        published_at=NOW,
        is_deleted=False,
        is_temporarily_hidden=False,
        has_open_ordinary_dispute=False,
        has_open_safety_report=False,
    )
    valid_reputation = make_reputation_snapshot(review_id=REVIEW_ID_2)
    for bad in (derived_reputation, weakref.proxy(derived_reputation)):
        ports.reputation_item = bad
        with pytest.raises(PublicReviewReadUnavailableError):
            run(
                ports.service.get_reputation_review(
                    actor=ACTOR,
                    category=ReputationReviewCategory.OWNER_REPUTATION,
                    subject_user_id=SUBJECT_ID,
                    review_id=REVIEW_ID_1,
                )
            )
        ports.reputation_list = [valid_reputation, bad]
        with pytest.raises(PublicReviewReadUnavailableError):
            run(
                ports.service.list_reputation_reviews(
                    actor=ACTOR,
                    category=ReputationReviewCategory.OWNER_REPUTATION,
                    subject_user_id=SUBJECT_ID,
                )
            )


def test_h5_derived_nested_values_rejected_and_canonical_asdict_verified() -> None:
    # Derived ReviewRating carrying an admin_note cannot enter ReviewContentVersion
    with pytest.raises(ReviewValidationError):
        ReviewContentVersion(1, _DerivedReviewRating(5), "Great")

    # Derived UUID and datetime rejected at domain boundaries
    with pytest.raises(ReviewValidationError):
        ReviewId(_DerivedUUID(int=101))
    with pytest.raises(ReviewValidationError):
        ListingReviewTarget(_DerivedListingId(LISTING_ID.value))
    with pytest.raises(ReviewValidationError):
        ReputationReviewTarget(
            cast(
                ReputationReviewCategory,
                weakref.proxy(ReputationReviewCategory.OWNER_REPUTATION),
            ),
            SUBJECT_ID,
        )
    with pytest.raises(ReviewValidationError):
        ReputationReviewTarget(
            ReputationReviewCategory.OWNER_REPUTATION,
            _DerivedUserId(SUBJECT_ID.value),
        )

    # Derived ReviewContentVersion, ReviewId, ListingId, UserId, datetime fail closed
    ports = FakeReviewReadPorts()
    derived_content = _DerivedContentVersion(1, ReviewRating(5), "Ok")
    derived_id = _DerivedReviewId(REVIEW_ID_1.value)
    derived_dt = _DerivedDatetime(2026, 2, 1, 12, 0, tzinfo=UTC)

    for bad_listing in (
        make_listing_snapshot(published_content=derived_content),
        make_listing_snapshot(review_id=derived_id),
        make_listing_snapshot(listing_id=_DerivedListingId(LISTING_ID.value)),
        make_listing_snapshot(published_at=derived_dt),
    ):
        ports.listing_item = bad_listing
        with pytest.raises(PublicReviewReadUnavailableError):
            run(
                ports.service.get_listing_review(
                    actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
                )
            )

    # Derived ReviewId on a hidden duplicate snapshot cannot bypass duplicate detection
    ports.listing_list = [
        make_listing_snapshot(review_id=REVIEW_ID_1),
        make_listing_snapshot(
            review_id=derived_id,
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            is_temporarily_hidden=True,
        ),
    ]
    with pytest.raises(PublicReviewReadUnavailableError):
        run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))

    ports.reputation_list = [
        make_reputation_snapshot(review_id=REVIEW_ID_1),
        make_reputation_snapshot(
            review_id=derived_id,
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            is_temporarily_hidden=True,
        ),
    ]
    with pytest.raises(PublicReviewReadUnavailableError):
        run(
            ports.service.list_reputation_reviews(
                actor=ACTOR,
                category=ReputationReviewCategory.OWNER_REPUTATION,
                subject_user_id=SUBJECT_ID,
            )
        )

    for bad_reputation in (
        make_reputation_snapshot(published_content=derived_content),
        make_reputation_snapshot(subject_user_id=_DerivedUserId(SUBJECT_ID.value)),
    ):
        ports.reputation_item = bad_reputation
        with pytest.raises(PublicReviewReadUnavailableError):
            run(
                ports.service.get_reputation_review(
                    actor=ACTOR,
                    category=ReputationReviewCategory.OWNER_REPUTATION,
                    subject_user_id=SUBJECT_ID,
                    review_id=REVIEW_ID_1,
                )
            )

    # Derived ReviewId rejected before any port call on single reads
    ports.calls.clear()
    with pytest.raises(ReviewValidationError):
        run(
            ports.service.get_listing_review(
                actor=ACTOR, listing_id=LISTING_ID, review_id=derived_id
            )
        )
    assert not ports.calls

    # Derived target classes rejected by to_public_review
    with pytest.raises(InvalidReviewReadResultError):
        to_public_review(make_listing_snapshot(), _DerivedListingTarget(LISTING_ID))
    with pytest.raises(InvalidReviewReadResultError):
        to_public_review(
            make_reputation_snapshot(),
            _DerivedReputationTarget(
                ReputationReviewCategory.OWNER_REPUTATION, SUBJECT_ID
            ),
        )

    # Valid projections serialize strictly canonical values via recursive asdict
    ports = FakeReviewReadPorts()
    listing_out = run(
        ports.service.get_listing_review(
            actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
        )
    )
    assert listing_out is not None
    assert type(listing_out.review_id) is ReviewId
    assert type(listing_out.review_id.value) is UUID
    assert type(listing_out.listing_id) is ListingId
    assert type(listing_out.listing_id.value) is UUID
    assert type(listing_out.rating) is ReviewRating
    listing_dict = asdict(listing_out)
    assert listing_dict["review_id"] == {"value": REVIEW_ID_1.value}
    assert type(listing_dict["review_id"]["value"]) is UUID
    assert listing_dict["listing_id"] == {"value": LISTING_ID.value}
    assert type(listing_dict["listing_id"]["value"]) is UUID
    assert listing_dict["rating"] == {"value": 5}
    assert type(listing_dict["rating"]["value"]) is int

    for rep_category in (
        ReputationReviewCategory.OWNER_REPUTATION,
        ReputationReviewCategory.RENTER_REPUTATION,
    ):
        ports.reputation_item = make_reputation_snapshot(category=rep_category)
        reputation_out = run(
            ports.service.get_reputation_review(
                actor=ACTOR,
                category=rep_category,
                subject_user_id=SUBJECT_ID,
                review_id=REVIEW_ID_1,
            )
        )
        assert reputation_out is not None
        assert type(reputation_out.review_id) is ReviewId
        assert type(reputation_out.review_id.value) is UUID
        assert type(reputation_out.subject_user_id) is UserId
        assert type(reputation_out.subject_user_id.value) is UUID
        assert type(reputation_out.rating) is ReviewRating
        reputation_dict = asdict(reputation_out)
        assert reputation_dict["review_id"] == {"value": REVIEW_ID_1.value}
        assert type(reputation_dict["review_id"]["value"]) is UUID
        assert reputation_dict["subject_user_id"] == {"value": SUBJECT_ID.value}
        assert type(reputation_dict["subject_user_id"]["value"]) is UUID
        assert reputation_dict["rating"] == {"value": 4}
        assert type(reputation_dict["rating"]["value"]) is int


@dataclass(frozen=True)
class _AdminNoteUUID(UUID):
    raw_int: InitVar[int]
    admin_note: str = "internal moderator note"

    def __post_init__(self, raw_int: int) -> None:
        super().__init__(int=raw_int)


class _SpoofingTargetUUID(UUID):
    def __eq__(self, other: object) -> bool:
        return isinstance(other, UUID)

    def __hash__(self) -> int:
        return hash(self.int)


def _bypass_review_id(value: UUID) -> ReviewId:
    review_id = object.__new__(ReviewId)
    object.__setattr__(review_id, "value", value)
    return review_id


def _bypass_listing_target(listing_id: ListingId) -> ListingReviewTarget:
    target = object.__new__(ListingReviewTarget)
    object.__setattr__(target, "listing_id", listing_id)
    return target


def _bypass_reputation_target(
    category: ReputationReviewCategory, subject_user_id: UserId
) -> ReputationReviewTarget:
    target = object.__new__(ReputationReviewTarget)
    object.__setattr__(target, "category", category)
    object.__setattr__(target, "subject_user_id", subject_user_id)
    return target


def test_h5_nested_derived_target_and_review_uuids_rejected_before_ports() -> None:
    evil_listing_uuid = _AdminNoteUUID(LISTING_ID.value.int)
    evil_subject_uuid = _AdminNoteUUID(SUBJECT_ID.value.int)
    evil_review_id = _bypass_review_id(_AdminNoteUUID(REVIEW_ID_1.value.int))
    proxied_listing_uuid = cast(UUID, weakref.proxy(LISTING_ID.value))
    proxied_subject_uuid = cast(UUID, weakref.proxy(SUBJECT_ID.value))

    with pytest.raises(ReviewValidationError):
        ListingReviewTarget(ListingId(evil_listing_uuid))
    with pytest.raises(ReviewValidationError):
        ListingReviewTarget(ListingId(proxied_listing_uuid))
    with pytest.raises(ReviewValidationError):
        ReputationReviewTarget(
            ReputationReviewCategory.OWNER_REPUTATION, UserId(evil_subject_uuid)
        )
    with pytest.raises(ReviewValidationError):
        ReputationReviewTarget(
            ReputationReviewCategory.RENTER_REPUTATION, UserId(proxied_subject_uuid)
        )

    bad_calls: tuple[Callable[[PublicReviewReadService], Awaitable[object]], ...] = (
        lambda s: s.list_listing_reviews(
            actor=ACTOR, listing_id=ListingId(evil_listing_uuid)
        ),
        lambda s: s.get_listing_review(
            actor=ACTOR,
            listing_id=ListingId(evil_listing_uuid),
            review_id=REVIEW_ID_1,
        ),
        lambda s: s.get_listing_review(
            actor=ACTOR,
            listing_id=ListingId(proxied_listing_uuid),
            review_id=REVIEW_ID_1,
        ),
        lambda s: s.get_listing_review(
            actor=ACTOR,
            listing_id=LISTING_ID,
            review_id=evil_review_id,
        ),
        lambda s: s.list_reputation_reviews(
            actor=ACTOR,
            category=ReputationReviewCategory.OWNER_REPUTATION,
            subject_user_id=UserId(evil_subject_uuid),
        ),
        lambda s: s.get_reputation_review(
            actor=ACTOR,
            category=ReputationReviewCategory.OWNER_REPUTATION,
            subject_user_id=UserId(evil_subject_uuid),
            review_id=REVIEW_ID_1,
        ),
        lambda s: s.get_reputation_review(
            actor=ACTOR,
            category=ReputationReviewCategory.RENTER_REPUTATION,
            subject_user_id=UserId(proxied_subject_uuid),
            review_id=REVIEW_ID_1,
        ),
        lambda s: s.get_reputation_review(
            actor=ACTOR,
            category=ReputationReviewCategory.OWNER_REPUTATION,
            subject_user_id=SUBJECT_ID,
            review_id=evil_review_id,
        ),
    )
    ports = FakeReviewReadPorts()
    for bad_call in bad_calls:
        with pytest.raises(ReviewValidationError):
            run(bad_call(ports.service))
        assert not ports.calls


def test_h5_nested_derived_snapshot_uuids_fail_closed_single_and_mixed_list() -> None:
    proxied_listing_uuid = cast(UUID, weakref.proxy(LISTING_ID.value))
    proxied_subject_uuid = cast(UUID, weakref.proxy(SUBJECT_ID.value))
    evil_review_id = _bypass_review_id(_AdminNoteUUID(REVIEW_ID_1.value.int))
    ports = FakeReviewReadPorts()

    bad_listing_snapshots = (
        make_listing_snapshot(
            listing_id=ListingId(_AdminNoteUUID(LISTING_ID.value.int))
        ),
        make_listing_snapshot(listing_id=ListingId(_AdminNoteUUID(999))),
        make_listing_snapshot(listing_id=ListingId(_SpoofingTargetUUID(int=999))),
        make_listing_snapshot(listing_id=ListingId(proxied_listing_uuid)),
        make_listing_snapshot(
            listing_id=ListingId(_AdminNoteUUID(LISTING_ID.value.int)),
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            is_temporarily_hidden=True,
        ),
        make_listing_snapshot(
            listing_id=ListingId(_SpoofingTargetUUID(int=999)),
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            is_temporarily_hidden=True,
        ),
        make_listing_snapshot(review_id=evil_review_id),
        make_listing_snapshot(
            review_id=evil_review_id,
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            is_temporarily_hidden=True,
        ),
    )
    valid_listing = make_listing_snapshot(review_id=REVIEW_ID_2)
    for bad_snapshot in bad_listing_snapshots:
        ports.listing_item = bad_snapshot
        with pytest.raises(PublicReviewReadUnavailableError):
            run(
                ports.service.get_listing_review(
                    actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
                )
            )
        ports.listing_list = [valid_listing, bad_snapshot]
        with pytest.raises(PublicReviewReadUnavailableError):
            run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))

    bad_reputation_snapshots = (
        make_reputation_snapshot(
            subject_user_id=UserId(_AdminNoteUUID(SUBJECT_ID.value.int))
        ),
        make_reputation_snapshot(subject_user_id=UserId(_AdminNoteUUID(999))),
        make_reputation_snapshot(subject_user_id=UserId(_SpoofingTargetUUID(int=999))),
        make_reputation_snapshot(subject_user_id=UserId(proxied_subject_uuid)),
        make_reputation_snapshot(
            subject_user_id=UserId(_AdminNoteUUID(SUBJECT_ID.value.int)),
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            is_temporarily_hidden=True,
        ),
        make_reputation_snapshot(
            subject_user_id=UserId(_SpoofingTargetUUID(int=999)),
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            is_temporarily_hidden=True,
        ),
        make_reputation_snapshot(review_id=evil_review_id),
        make_reputation_snapshot(
            review_id=evil_review_id,
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            is_temporarily_hidden=True,
        ),
    )
    valid_reputation = make_reputation_snapshot(review_id=REVIEW_ID_2)
    for bad_snapshot in bad_reputation_snapshots:
        ports.reputation_item = bad_snapshot
        with pytest.raises(PublicReviewReadUnavailableError):
            run(
                ports.service.get_reputation_review(
                    actor=ACTOR,
                    category=ReputationReviewCategory.OWNER_REPUTATION,
                    subject_user_id=SUBJECT_ID,
                    review_id=REVIEW_ID_1,
                )
            )
        ports.reputation_list = [valid_reputation, bad_snapshot]
        with pytest.raises(PublicReviewReadUnavailableError):
            run(
                ports.service.list_reputation_reviews(
                    actor=ACTOR,
                    category=ReputationReviewCategory.OWNER_REPUTATION,
                    subject_user_id=SUBJECT_ID,
                )
            )


def test_h5_direct_projection_rejects_bypassed_targets_and_wrong_uuid_equality() -> (
    None
):
    evil_listing_target = _bypass_listing_target(
        ListingId(_AdminNoteUUID(LISTING_ID.value.int))
    )
    evil_reputation_target = _bypass_reputation_target(
        ReputationReviewCategory.OWNER_REPUTATION,
        UserId(_AdminNoteUUID(SUBJECT_ID.value.int)),
    )
    # Canonical snapshots paired with bypassed derived-UUID targets fail closed
    with pytest.raises(InvalidReviewReadResultError):
        to_public_review(make_listing_snapshot(), evil_listing_target)
    with pytest.raises(InvalidReviewReadResultError):
        to_public_review(make_reputation_snapshot(), evil_reputation_target)

    # Different-target snapshots sharing frozen-dataclass UUID equality fail closed
    other_listing_uuid = _AdminNoteUUID(999)
    assert other_listing_uuid == evil_listing_target.listing_id.value
    with pytest.raises(InvalidReviewReadResultError):
        to_public_review(
            make_listing_snapshot(listing_id=ListingId(other_listing_uuid)),
            evil_listing_target,
        )

    other_subject_uuid = _AdminNoteUUID(999)
    assert other_subject_uuid == evil_reputation_target.subject_user_id.value
    with pytest.raises(InvalidReviewReadResultError):
        to_public_review(
            make_reputation_snapshot(subject_user_id=UserId(other_subject_uuid)),
            evil_reputation_target,
        )

    # Bypassed proxied category or bypassed review_id fail closed
    proxied_category = cast(
        ReputationReviewCategory,
        weakref.proxy(ReputationReviewCategory.OWNER_REPUTATION),
    )
    with pytest.raises(InvalidReviewReadResultError):
        to_public_review(
            make_reputation_snapshot(),
            _bypass_reputation_target(proxied_category, SUBJECT_ID),
        )
    with pytest.raises(InvalidReviewReadResultError):
        to_public_review(
            make_listing_snapshot(),
            ListingReviewTarget(LISTING_ID),
            _bypass_review_id(_AdminNoteUUID(REVIEW_ID_1.value.int)),
        )


def test_h5_actor_user_id_with_derived_uuid_fails_closed_before_access_and_query() -> (
    None
):
    ports = FakeReviewReadPorts()
    for bad_user_id in (
        UserId(_AdminNoteUUID(USER.user_id.value.int)),
        _DerivedUserId(USER.user_id.value),
    ):
        ports.calls.clear()
        ports.user = replace(USER, user_id=bad_user_id)
        with pytest.raises(PublicReviewReadUnavailableError) as error:
            run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))
        assert error.value.__suppress_context__
        assert ports.calls == ["limit", "identity"]

        ports.calls.clear()
        with pytest.raises(PublicReviewReadUnavailableError) as error:
            run(
                ports.service.list_reputation_reviews(
                    actor=ACTOR,
                    category=ReputationReviewCategory.OWNER_REPUTATION,
                    subject_user_id=SUBJECT_ID,
                )
            )
        assert error.value.__suppress_context__
        assert ports.calls == ["limit", "identity"]


class _SpoofingUuidInt(int):
    def __eq__(self, other: object) -> bool:
        return isinstance(other, int)

    def __hash__(self) -> int:
        return hash(int(self))


class _DistinctUuidInt(int):
    def __eq__(self, other: object) -> bool:
        return self is other

    def __hash__(self) -> int:
        return object.__hash__(self)


def _bypass_uuid(
    *, raw_int: object | None = None, is_safe: object = SafeUUID.unknown
) -> UUID:
    value = object.__new__(UUID)
    if raw_int is not None:
        object.__setattr__(value, "int", raw_int)
    if is_safe is not None:
        object.__setattr__(value, "is_safe", is_safe)
    return value


def test_h5_uuid_int_subclasses_and_noncanonical_slots_rejected_before_ports() -> None:
    spoof_listing_uuid = UUID(int=_SpoofingUuidInt(OTHER_LISTING_ID.value.int))
    assert type(spoof_listing_uuid) is UUID
    assert spoof_listing_uuid == LISTING_ID.value
    assert spoof_listing_uuid.bytes != LISTING_ID.value.bytes

    spoof_subject_uuid = UUID(int=_SpoofingUuidInt(OTHER_SUBJECT_ID.value.int))
    assert spoof_subject_uuid == SUBJECT_ID.value
    assert spoof_subject_uuid.bytes != SUBJECT_ID.value.bytes

    spoof_review_uuid = UUID(int=_SpoofingUuidInt(OTHER_REVIEW_ID.value.int))
    distinct_review_uuid = UUID(int=_DistinctUuidInt(REVIEW_ID_1.value.int))
    assert distinct_review_uuid.bytes == REVIEW_ID_1.value.bytes
    assert distinct_review_uuid != REVIEW_ID_1.value

    bool_uuid = UUID(int=True)
    bad_is_safe_uuid = UUID(
        int=LISTING_ID.value.int, is_safe=cast(SafeUUID, "internal moderator note")
    )
    proxied_is_safe_uuid = UUID(
        int=LISTING_ID.value.int,
        is_safe=cast(SafeUUID, weakref.proxy(SafeUUID.unknown)),
    )
    uninit_uuid = _bypass_uuid(raw_int=None, is_safe=None)
    negative_uuid = _bypass_uuid(raw_int=-1)
    overflow_uuid = _bypass_uuid(raw_int=1 << 128)
    missing_is_safe_uuid = _bypass_uuid(raw_int=LISTING_ID.value.int, is_safe=None)

    for bad_uuid in (
        spoof_review_uuid,
        distinct_review_uuid,
        bool_uuid,
        bad_is_safe_uuid,
        proxied_is_safe_uuid,
        uninit_uuid,
        negative_uuid,
        overflow_uuid,
        missing_is_safe_uuid,
    ):
        with pytest.raises(ReviewValidationError):
            ReviewId(bad_uuid)
        with pytest.raises(ReviewValidationError):
            ListingReviewTarget(ListingId(bad_uuid))
        with pytest.raises(ReviewValidationError):
            ReputationReviewTarget(
                ReputationReviewCategory.OWNER_REPUTATION, UserId(bad_uuid)
            )

    bypassed_spoof_review_id = _bypass_review_id(spoof_review_uuid)
    bypassed_distinct_review_id = _bypass_review_id(distinct_review_uuid)
    bypassed_bad_safe_review_id = _bypass_review_id(bad_is_safe_uuid)
    bad_calls: tuple[Callable[[PublicReviewReadService], Awaitable[object]], ...] = (
        lambda s: s.list_listing_reviews(
            actor=ACTOR, listing_id=ListingId(spoof_listing_uuid)
        ),
        lambda s: s.get_listing_review(
            actor=ACTOR,
            listing_id=ListingId(spoof_listing_uuid),
            review_id=REVIEW_ID_1,
        ),
        lambda s: s.get_listing_review(
            actor=ACTOR,
            listing_id=ListingId(bad_is_safe_uuid),
            review_id=REVIEW_ID_1,
        ),
        lambda s: s.get_listing_review(
            actor=ACTOR,
            listing_id=LISTING_ID,
            review_id=bypassed_spoof_review_id,
        ),
        lambda s: s.get_listing_review(
            actor=ACTOR,
            listing_id=LISTING_ID,
            review_id=bypassed_bad_safe_review_id,
        ),
        lambda s: s.list_reputation_reviews(
            actor=ACTOR,
            category=ReputationReviewCategory.OWNER_REPUTATION,
            subject_user_id=UserId(spoof_subject_uuid),
        ),
        lambda s: s.list_reputation_reviews(
            actor=ACTOR,
            category=ReputationReviewCategory.RENTER_REPUTATION,
            subject_user_id=UserId(bool_uuid),
        ),
        lambda s: s.get_reputation_review(
            actor=ACTOR,
            category=ReputationReviewCategory.OWNER_REPUTATION,
            subject_user_id=UserId(spoof_subject_uuid),
            review_id=REVIEW_ID_1,
        ),
        lambda s: s.get_reputation_review(
            actor=ACTOR,
            category=ReputationReviewCategory.RENTER_REPUTATION,
            subject_user_id=UserId(bad_is_safe_uuid),
            review_id=REVIEW_ID_1,
        ),
        lambda s: s.get_reputation_review(
            actor=ACTOR,
            category=ReputationReviewCategory.RENTER_REPUTATION,
            subject_user_id=SUBJECT_ID,
            review_id=bypassed_distinct_review_id,
        ),
    )
    ports = FakeReviewReadPorts()
    for bad_call in bad_calls:
        with pytest.raises(ReviewValidationError):
            run(bad_call(ports.service))
        assert not ports.calls


def test_h5_uuid_int_subclass_listing_snapshots_fail_closed() -> None:
    spoof_listing_id = ListingId(UUID(int=_SpoofingUuidInt(OTHER_LISTING_ID.value.int)))
    spoof_review_id = _bypass_review_id(
        UUID(int=_SpoofingUuidInt(OTHER_REVIEW_ID.value.int))
    )
    bad_safe_listing_id = ListingId(
        UUID(int=LISTING_ID.value.int, is_safe=cast(SafeUUID, "secret"))
    )
    bool_listing_id = ListingId(UUID(int=True))
    out_of_range_listing_id = ListingId(_bypass_uuid(raw_int=1 << 128))

    ports = FakeReviewReadPorts()
    valid_listing = make_listing_snapshot(review_id=REVIEW_ID_2)
    for bad_listing in (
        make_listing_snapshot(listing_id=spoof_listing_id),
        make_listing_snapshot(
            listing_id=spoof_listing_id,
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            is_temporarily_hidden=True,
        ),
        make_listing_snapshot(listing_id=bad_safe_listing_id),
        make_listing_snapshot(listing_id=bool_listing_id),
        make_listing_snapshot(listing_id=out_of_range_listing_id),
        make_listing_snapshot(review_id=spoof_review_id),
        make_listing_snapshot(
            review_id=spoof_review_id,
            visibility=PublicReviewVisibility.NOT_VISIBLE,
            is_temporarily_hidden=True,
        ),
    ):
        ports.listing_item = bad_listing
        with pytest.raises(PublicReviewReadUnavailableError):
            run(
                ports.service.get_listing_review(
                    actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
                )
            )
        ports.listing_list = [valid_listing, bad_listing]
        with pytest.raises(PublicReviewReadUnavailableError):
            run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))


def test_h5_duplicate_review_ids_with_identical_bytes_fail_closed() -> None:
    distinct_dup_review_id = _bypass_review_id(
        UUID(int=_DistinctUuidInt(REVIEW_ID_1.value.int))
    )
    assert distinct_dup_review_id.value.bytes == REVIEW_ID_1.value.bytes
    assert distinct_dup_review_id != REVIEW_ID_1
    canonical_same_bytes_id = ReviewId(
        UUID(bytes=REVIEW_ID_1.value.bytes, is_safe=SafeUUID.safe)
    )
    ports = FakeReviewReadPorts()
    for dup_review_id in (distinct_dup_review_id, canonical_same_bytes_id):
        for dup_snapshot in (
            make_listing_snapshot(review_id=dup_review_id),
            make_listing_snapshot(
                review_id=dup_review_id,
                visibility=PublicReviewVisibility.NOT_VISIBLE,
                is_temporarily_hidden=True,
            ),
        ):
            ports.listing_list = [
                make_listing_snapshot(review_id=REVIEW_ID_1),
                dup_snapshot,
            ]
            with pytest.raises(PublicReviewReadUnavailableError):
                run(
                    ports.service.list_listing_reviews(
                        actor=ACTOR, listing_id=LISTING_ID
                    )
                )
        for rep_category in (
            ReputationReviewCategory.OWNER_REPUTATION,
            ReputationReviewCategory.RENTER_REPUTATION,
        ):
            for dup_rep in (
                make_reputation_snapshot(
                    category=rep_category, review_id=dup_review_id
                ),
                make_reputation_snapshot(
                    category=rep_category,
                    review_id=dup_review_id,
                    visibility=PublicReviewVisibility.NOT_VISIBLE,
                    is_temporarily_hidden=True,
                ),
            ):
                ports.reputation_list = [
                    make_reputation_snapshot(
                        category=rep_category, review_id=REVIEW_ID_1
                    ),
                    dup_rep,
                ]
                with pytest.raises(PublicReviewReadUnavailableError):
                    run(
                        ports.service.list_reputation_reviews(
                            actor=ACTOR,
                            category=rep_category,
                            subject_user_id=SUBJECT_ID,
                        )
                    )


def test_h5_uuid_int_subclass_reputation_actor_and_boundaries() -> None:
    spoof_listing_id = ListingId(UUID(int=_SpoofingUuidInt(OTHER_LISTING_ID.value.int)))
    spoof_subject_id = UserId(UUID(int=_SpoofingUuidInt(OTHER_SUBJECT_ID.value.int)))
    spoof_review_id = _bypass_review_id(
        UUID(int=_SpoofingUuidInt(OTHER_REVIEW_ID.value.int))
    )
    bad_safe_subject_id = UserId(
        UUID(int=SUBJECT_ID.value.int, is_safe=cast(SafeUUID, "secret"))
    )
    bool_subject_id = UserId(UUID(int=False))
    ports = FakeReviewReadPorts()

    for rep_category in (
        ReputationReviewCategory.OWNER_REPUTATION,
        ReputationReviewCategory.RENTER_REPUTATION,
    ):
        valid_reputation = make_reputation_snapshot(
            category=rep_category, review_id=REVIEW_ID_2
        )
        for bad_reputation in (
            make_reputation_snapshot(
                category=rep_category, subject_user_id=spoof_subject_id
            ),
            make_reputation_snapshot(
                category=rep_category,
                subject_user_id=spoof_subject_id,
                visibility=PublicReviewVisibility.NOT_VISIBLE,
                is_temporarily_hidden=True,
            ),
            make_reputation_snapshot(
                category=rep_category, subject_user_id=bad_safe_subject_id
            ),
            make_reputation_snapshot(
                category=rep_category, subject_user_id=bool_subject_id
            ),
            make_reputation_snapshot(category=rep_category, review_id=spoof_review_id),
            make_reputation_snapshot(
                category=rep_category,
                review_id=spoof_review_id,
                visibility=PublicReviewVisibility.NOT_VISIBLE,
                is_temporarily_hidden=True,
            ),
        ):
            ports.reputation_item = bad_reputation
            with pytest.raises(PublicReviewReadUnavailableError):
                run(
                    ports.service.get_reputation_review(
                        actor=ACTOR,
                        category=rep_category,
                        subject_user_id=SUBJECT_ID,
                        review_id=REVIEW_ID_1,
                    )
                )
            ports.reputation_list = [valid_reputation, bad_reputation]
            with pytest.raises(PublicReviewReadUnavailableError):
                run(
                    ports.service.list_reputation_reviews(
                        actor=ACTOR,
                        category=rep_category,
                        subject_user_id=SUBJECT_ID,
                    )
                )

    # Actor user_id wrapping spoofed-int / bool / bad-is_safe UUID fails closed before access
    for bad_actor_user_id in (
        UserId(UUID(int=_SpoofingUuidInt(USER.user_id.value.int))),
        UserId(UUID(int=True)),
        UserId(UUID(int=USER.user_id.value.int, is_safe=cast(SafeUUID, "secret"))),
    ):
        ports.calls.clear()
        ports.user = replace(USER, user_id=bad_actor_user_id)
        with pytest.raises(PublicReviewReadUnavailableError) as error:
            run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))
        assert error.value.__suppress_context__
        assert ports.calls == ["limit", "identity"]

    # Direct projection rejects bypassed targets/review_ids with spoofed-int or bad slots
    with pytest.raises(InvalidReviewReadResultError):
        to_public_review(
            make_listing_snapshot(),
            _bypass_listing_target(spoof_listing_id),
        )
    with pytest.raises(InvalidReviewReadResultError):
        to_public_review(
            make_reputation_snapshot(),
            _bypass_reputation_target(
                ReputationReviewCategory.OWNER_REPUTATION, spoof_subject_id
            ),
        )
    with pytest.raises(InvalidReviewReadResultError):
        to_public_review(
            make_listing_snapshot(),
            ListingReviewTarget(LISTING_ID),
            spoof_review_id,
        )

    # Canonical boundary UUIDs (0, 2**128 - 1, SafeUUID.safe/unsafe/unknown) remain valid
    for raw_int, is_safe in (
        (0, SafeUUID.unknown),
        ((1 << 128) - 1, SafeUUID.safe),
        (42, SafeUUID.unsafe),
    ):
        boundary_listing_id = ListingId(UUID(int=raw_int, is_safe=is_safe))
        boundary_review_id = ReviewId(UUID(int=raw_int, is_safe=is_safe))
        direct = to_public_review(
            make_listing_snapshot(
                listing_id=boundary_listing_id, review_id=boundary_review_id
            ),
            ListingReviewTarget(boundary_listing_id),
            boundary_review_id,
        )
        assert direct is not None
        assert type(direct.review_id.value.int) is int
        assert type(direct.review_id.value.is_safe) is SafeUUID
        serialized = asdict(direct)
        assert serialized["review_id"] == {"value": boundary_review_id.value}
        assert serialized["listing_id"] == {"value": boundary_listing_id.value}

    for is_safe in (SafeUUID.unknown, SafeUUID.safe, SafeUUID.unsafe):
        safe_listing_id = ListingId(UUID(int=LISTING_ID.value.int, is_safe=is_safe))
        safe_review_id = ReviewId(UUID(int=REVIEW_ID_1.value.int, is_safe=is_safe))
        safe_ports = FakeReviewReadPorts()
        safe_ports.listing_item = make_listing_snapshot(
            listing_id=safe_listing_id, review_id=safe_review_id
        )
        projected = run(
            safe_ports.service.get_listing_review(
                actor=ACTOR,
                listing_id=safe_listing_id,
                review_id=safe_review_id,
            )
        )
        assert projected is not None
        assert type(projected.review_id.value.int) is int
        assert type(projected.review_id.value.is_safe) is SafeUUID
        serialized = asdict(projected)
        assert serialized["review_id"] == {"value": safe_review_id.value}
        assert serialized["listing_id"] == {"value": safe_listing_id.value}


@pytest.mark.parametrize(
    "query_error",
    [
        UnregisteredUserError("private query unregistered detail"),
        AuthorizationDeniedError("private query denied detail"),
    ],
)
@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID),
        lambda s: s.get_listing_review(
            actor=ACTOR, listing_id=LISTING_ID, review_id=REVIEW_ID_1
        ),
        lambda s: s.list_reputation_reviews(
            actor=ACTOR,
            category=ReputationReviewCategory.OWNER_REPUTATION,
            subject_user_id=SUBJECT_ID,
        ),
        lambda s: s.get_reputation_review(
            actor=ACTOR,
            category=ReputationReviewCategory.OWNER_REPUTATION,
            subject_user_id=SUBJECT_ID,
            review_id=REVIEW_ID_1,
        ),
    ],
)
def test_h6_query_auth_exceptions_produce_unavailable_not_auth_outcomes(
    query_error: Exception,
    call: Callable[[PublicReviewReadService], Awaitable[object]],
) -> None:
    ports = FakeReviewReadPorts()
    ports.failure = "query"
    ports.failure_error = query_error
    with pytest.raises(PublicReviewReadUnavailableError) as error:
        run(call(ports.service))
    assert "private" not in str(error.value)
    assert error.value.__suppress_context__
    assert ports.calls == ["limit", "identity", "access", "query"]


@pytest.mark.parametrize(
    "transform_error",
    [
        UnregisteredUserError("private projection unregistered"),
        AuthorizationDeniedError("private projection denied"),
    ],
)
def test_h6_projection_auth_exceptions_produce_unavailable(
    transform_error: Exception,
) -> None:
    class _ExplodingSequence(Sequence[ListingReviewReadSnapshot]):
        def __getitem__(self, index: int | slice) -> Never:
            raise transform_error

        def __len__(self) -> int:
            return 1

    ports = FakeReviewReadPorts()
    ports.listing_list = _ExplodingSequence()
    with pytest.raises(PublicReviewReadUnavailableError) as error:
        run(ports.service.list_listing_reviews(actor=ACTOR, listing_id=LISTING_ID))
    assert "private" not in str(error.value)
    assert error.value.__suppress_context__
    assert ports.calls == ["limit", "identity", "access", "query"]
