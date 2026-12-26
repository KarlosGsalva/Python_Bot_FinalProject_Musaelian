"""Authoritative public review snapshots, fail-closed validation, and projections."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Never, overload

import marketplace.reviews.domain.values as rv
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.values import ListingId


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class _BaseReviewReadSnapshot:
    """Common authoritative review snapshot fields (zero defaults).

    Technical version fields enforce REV-004/005 only (no automatic DSP-010
    renewal). VISIBLE text must be exact approved confidentiality-safe public
    text (REV-011); Telegram escaping belongs to the Gateway.
    """

    review_id: rv.ReviewId
    visibility: rv.PublicReviewVisibility
    moderation_status: rv.PublicReviewModerationStatus
    published_content: rv.ReviewContentVersion | None
    approved_content_version: int | None
    published_version: int | None
    published_at: datetime | None
    is_deleted: bool
    is_temporarily_hidden: bool
    has_open_ordinary_dispute: bool
    has_open_safety_report: bool


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class ListingReviewReadSnapshot(_BaseReviewReadSnapshot):
    """Authoritative listing-review snapshot with explicit rental evidence."""

    listing_id: ListingId
    confirmation_method: rv.RentalConfirmationMethod | None
    has_open_rental_dispute: bool | None


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class ReputationReviewReadSnapshot(_BaseReviewReadSnapshot):
    """Authoritative reputation-review snapshot (no listing rental fields)."""

    category: rv.ReputationReviewCategory
    subject_user_id: UserId


@dataclass(frozen=True, slots=True, repr=False)
class PublicListingReview:
    """Sanitized public listing review projection (REV-006, REV-007, REV-011)."""

    review_id: rv.ReviewId
    listing_id: ListingId
    published_version: int
    rating: rv.ReviewRating
    text: str
    confirmation_method: rv.RentalConfirmationMethod
    has_open_rental_dispute: bool
    published_at: datetime
    category: Literal[rv.PublicReviewCategory.LISTING] = field(
        default=rv.PublicReviewCategory.LISTING, init=False
    )


@dataclass(frozen=True, slots=True, repr=False)
class PublicReputationReview:
    """Sanitized public owner/renter reputation projection (REV-011, REV-012)."""

    review_id: rv.ReviewId
    subject_user_id: UserId
    category: rv.ReputationReviewCategory
    published_version: int
    rating: rv.ReviewRating
    text: str
    published_at: datetime


type ReviewSnapshot = ListingReviewReadSnapshot | ReputationReviewReadSnapshot


def _invalid(message: str) -> Never:
    raise rv.InvalidReviewReadResultError(message)


def _same_canonical_id(
    actual: object,
    expected: object,
    id_type: type[rv.ReviewId | ListingId | UserId],
) -> bool:
    return (
        rv.is_canonical_uuid_id(actual, id_type)
        and rv.is_canonical_uuid_id(expected, id_type)
        and actual == expected
    )


def _validate_common(snapshot: ReviewSnapshot, review_id: rv.ReviewId | None) -> None:
    if not rv.is_canonical_uuid_id(snapshot.review_id, rv.ReviewId) or (
        review_id is not None
        and not _same_canonical_id(snapshot.review_id, review_id, rv.ReviewId)
    ):
        _invalid("Invalid or unexpected review ID")
    if type(snapshot.moderation_status) is not rv.PublicReviewModerationStatus:
        _invalid("Invalid moderation status")
    content = snapshot.published_content
    if content is not None and type(content) is not rv.ReviewContentVersion:
        _invalid("Invalid published content")
    try:
        for name in (
            "is_deleted",
            "is_temporarily_hidden",
            "has_open_ordinary_dispute",
            "has_open_safety_report",
        ):
            rv.require_strict_bool(getattr(snapshot, name), name=name)
        for name in ("approved_content_version", "published_version"):
            if (ver := getattr(snapshot, name)) is not None:
                rv.require_review_version(ver, name=name)
        if snapshot.published_at is not None:
            rv.require_review_utc(snapshot.published_at)
    except rv.ReviewValidationError as exc:
        raise rv.InvalidReviewReadResultError(str(exc)) from None


def _validate_versions(snapshot: ReviewSnapshot) -> None:
    approved, published = snapshot.approved_content_version, snapshot.published_version
    published_at, content = snapshot.published_at, snapshot.published_content
    is_approved = snapshot.moderation_status is rv.PublicReviewModerationStatus.APPROVED
    if is_approved and approved is None:
        _invalid("Approved review needs approved version")
    if published_at is not None and published is None:
        _invalid("Published time needs published version")
    if published is not None and (
        not is_approved or approved != published or published_at is None
    ):
        _invalid("Published version disagrees with approval")
    if content is not None and (
        published is None or content.content_version != published
    ):
        _invalid("Published content disagrees with version")


def _extract_visible(
    snapshot: ReviewSnapshot, review_id: rv.ReviewId | None
) -> tuple[rv.ReviewContentVersion, int, datetime] | None:
    _validate_common(snapshot, review_id)
    _validate_versions(snapshot)
    if snapshot.visibility is rv.PublicReviewVisibility.NOT_VISIBLE:
        return None
    if snapshot.visibility is not rv.PublicReviewVisibility.VISIBLE:
        _invalid("Review visibility must be VISIBLE")
    if snapshot.is_deleted or snapshot.is_temporarily_hidden:
        _invalid("Deleted or hidden review cannot show")
    content = snapshot.published_content
    published, published_at = snapshot.published_version, snapshot.published_at
    if content is None or published is None or published_at is None:
        _invalid("Visible review needs published content")
    return content, published, published_at


def _project_listing(
    snapshot: ListingReviewReadSnapshot,
    target: rv.ListingReviewTarget,
    review_id: rv.ReviewId | None,
) -> PublicListingReview | None:
    if not _same_canonical_id(snapshot.listing_id, target.listing_id, ListingId):
        _invalid("Unexpected listing review snapshot")
    method, dispute = snapshot.confirmation_method, snapshot.has_open_rental_dispute
    if method is not None and type(method) is not rv.RentalConfirmationMethod:
        _invalid("Invalid confirmation method")
    if dispute is not None and type(dispute) is not bool:
        _invalid("Invalid rental dispute indicator")
    visible = _extract_visible(snapshot, review_id)
    if visible is None:
        return None
    if method is None or dispute is None:
        _invalid("Visible listing review lacks rental evidence")
    content, version, published_at = visible
    return PublicListingReview(
        snapshot.review_id,
        target.listing_id,
        version,
        content.rating,
        content.text,
        method,
        dispute,
        published_at,
    )


def _project_reputation(
    snapshot: ReputationReviewReadSnapshot,
    target: rv.ReputationReviewTarget,
    review_id: rv.ReviewId | None,
) -> PublicReputationReview | None:
    if (
        type(target.category) is not rv.ReputationReviewCategory
        or snapshot.category is not target.category
        or not _same_canonical_id(
            snapshot.subject_user_id, target.subject_user_id, UserId
        )
    ):
        _invalid("Unexpected reputation review snapshot")
    visible = _extract_visible(snapshot, review_id)
    if visible is None:
        return None
    content, version, published_at = visible
    return PublicReputationReview(
        snapshot.review_id,
        target.subject_user_id,
        target.category,
        version,
        content.rating,
        content.text,
        published_at,
    )


@overload
def to_public_review(
    snapshot: ListingReviewReadSnapshot,
    target: rv.ListingReviewTarget,
    review_id: rv.ReviewId | None = None,
) -> PublicListingReview | None: ...


@overload
def to_public_review(
    snapshot: ReputationReviewReadSnapshot,
    target: rv.ReputationReviewTarget,
    review_id: rv.ReviewId | None = None,
) -> PublicReputationReview | None: ...


def to_public_review(
    snapshot: ReviewSnapshot,
    target: rv.PublicReviewTarget,
    review_id: rv.ReviewId | None = None,
) -> PublicListingReview | PublicReputationReview | None:
    """Validate an authoritative snapshot and project it to public output."""
    if type(target) is rv.ListingReviewTarget:
        if type(snapshot) is not ListingReviewReadSnapshot:
            _invalid("Unexpected listing review snapshot")
        return _project_listing(snapshot, target, review_id)
    if type(target) is rv.ReputationReviewTarget:
        if type(snapshot) is not ReputationReviewReadSnapshot:
            _invalid("Unexpected reputation review snapshot")
        return _project_reputation(snapshot, target, review_id)
    _invalid("Unsupported public review target")
