"""Authorized in-bot public review read use cases and ports.

Authoritative query ports return consistent version-bound content and current
category-specific visibility. When visibility is VISIBLE, published_content.text
must be the exact approved confidentiality-safe public text (REV-011); Telegram
escaping belongs to the Gateway (REV-003). Technical version identifiers enforce
REV-004/005 consistency only and confer no automatic DSP-010 renewal.
"""

from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

import marketplace.identity.application.ports as id_ports
import marketplace.reviews.domain.public_reads as dr
import marketplace.reviews.domain.values as rv
from marketplace.identity.application.authorization import (
    require_current_actor,
    validate_authorization_request,
)
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.values import TrustedTelegramIdentity, UserId
from marketplace.listings.domain.values import ListingId


class PublicReviewReadUnavailableError(RuntimeError):
    """The operation could not establish a trustworthy public review result."""


class PublicReviewReadLimits(Protocol):
    """Apply preventive read limits before protected identity or review reads."""

    async def allow_public_review_read(
        self, actor: TrustedTelegramIdentity
    ) -> bool: ...


class PublicReviewReadAccess(Protocol):
    """Check current operation permission independently of review existence."""

    async def may_read_public_reviews(
        self, user_id: UserId, target: rv.PublicReviewTarget
    ) -> bool: ...


class ListingPublicReviewQuery(Protocol):
    """Authoritative listing-review query boundary with rental dispute evidence."""

    async def list_for_listing(
        self, listing_id: ListingId
    ) -> Sequence[dr.ListingReviewReadSnapshot]: ...

    async def get_by_id(
        self, listing_id: ListingId, review_id: rv.ReviewId
    ) -> dr.ListingReviewReadSnapshot | None: ...


class ReputationPublicReviewQuery(Protocol):
    """Authoritative category-scoped owner/renter reputation query boundary."""

    async def list_for_user(
        self, category: rv.ReputationReviewCategory, subject_user_id: UserId
    ) -> Sequence[dr.ReputationReviewReadSnapshot]: ...

    async def get_by_id(
        self,
        category: rv.ReputationReviewCategory,
        subject_user_id: UserId,
        review_id: rv.ReviewId,
    ) -> dr.ReputationReviewReadSnapshot | None: ...


def _require_review_id(review_id: rv.ReviewId) -> None:
    if not rv.is_canonical_uuid_id(review_id, rv.ReviewId):
        raise rv.ReviewValidationError("A validated review ID is required")


def _collect[S: dr.ReviewSnapshot, R](
    snapshots: Sequence[S], project: Callable[[S], R | None]
) -> tuple[R, ...]:
    if not isinstance(snapshots, Sequence) or isinstance(
        snapshots, (str, bytes, bytearray)
    ):
        raise rv.InvalidReviewReadResultError("Expected a sequence of review snapshots")
    results: list[R] = []
    seen_ids: set[rv.ReviewId] = set()
    for snapshot in snapshots:
        projected = project(snapshot)
        if snapshot.review_id in seen_ids:
            raise rv.InvalidReviewReadResultError("Duplicate review ID")
        seen_ids.add(snapshot.review_id)
        if projected is not None:
            results.append(projected)
    return tuple(results)


class PublicReviewReadService:
    """Authorize and project in-bot public review reads (REV-011, AC-REV-15)."""

    def __init__(
        self,
        *,
        identities: id_ports.IdentityLookup,
        access: PublicReviewReadAccess,
        limits: PublicReviewReadLimits,
        listing_reviews: ListingPublicReviewQuery,
        reputation_reviews: ReputationPublicReviewQuery,
        required_versions: RequiredLegalVersions,
    ) -> None:
        self._identities = identities
        self._access = access
        self._limits = limits
        self._listings = listing_reviews
        self._reputation = reputation_reviews
        self._versions = required_versions

    async def list_listing_reviews(
        self,
        *,
        actor: TrustedTelegramIdentity,
        listing_id: ListingId,
        claimed_telegram_user_id: int | None = None,
    ) -> tuple[dr.PublicListingReview, ...]:
        validate_authorization_request(actor, self._versions, claimed_telegram_user_id)
        target = rv.ListingReviewTarget(listing_id)
        return await self._execute(
            actor,
            target,
            lambda: self._listings.list_for_listing(listing_id),
            lambda rows: _collect(rows, lambda r: dr.to_public_review(r, target)),
        )

    async def get_listing_review(
        self,
        *,
        actor: TrustedTelegramIdentity,
        listing_id: ListingId,
        review_id: rv.ReviewId,
        claimed_telegram_user_id: int | None = None,
    ) -> dr.PublicListingReview | None:
        validate_authorization_request(actor, self._versions, claimed_telegram_user_id)
        target = rv.ListingReviewTarget(listing_id)
        _require_review_id(review_id)
        return await self._execute(
            actor,
            target,
            lambda: self._listings.get_by_id(listing_id, review_id),
            lambda r: None if r is None else dr.to_public_review(r, target, review_id),
        )

    async def list_reputation_reviews(
        self,
        *,
        actor: TrustedTelegramIdentity,
        category: rv.ReputationReviewCategory,
        subject_user_id: UserId,
        claimed_telegram_user_id: int | None = None,
    ) -> tuple[dr.PublicReputationReview, ...]:
        validate_authorization_request(actor, self._versions, claimed_telegram_user_id)
        target = rv.ReputationReviewTarget(category, subject_user_id)
        return await self._execute(
            actor,
            target,
            lambda: self._reputation.list_for_user(category, subject_user_id),
            lambda rows: _collect(rows, lambda r: dr.to_public_review(r, target)),
        )

    async def get_reputation_review(
        self,
        *,
        actor: TrustedTelegramIdentity,
        category: rv.ReputationReviewCategory,
        subject_user_id: UserId,
        review_id: rv.ReviewId,
        claimed_telegram_user_id: int | None = None,
    ) -> dr.PublicReputationReview | None:
        validate_authorization_request(actor, self._versions, claimed_telegram_user_id)
        target = rv.ReputationReviewTarget(category, subject_user_id)
        _require_review_id(review_id)
        return await self._execute(
            actor,
            target,
            lambda: self._reputation.get_by_id(category, subject_user_id, review_id),
            lambda r: None if r is None else dr.to_public_review(r, target, review_id),
        )

    async def _execute[Raw, Out](
        self,
        actor: TrustedTelegramIdentity,
        target: rv.PublicReviewTarget,
        fetch: Callable[[], Awaitable[Raw]],
        transform: Callable[[Raw], Out],
    ) -> Out:
        try:
            if await self._limits.allow_public_review_read(actor) is not True:
                raise id_ports.AuthorizationDeniedError("Public review read denied")
            user = await require_current_actor(self._identities, actor, self._versions)
            if not rv.is_canonical_uuid_id(user.user_id, UserId):
                raise rv.InvalidReviewReadResultError("Invalid actor user ID")
            allowed = await self._access.may_read_public_reviews(user.user_id, target)
            if allowed is not True:
                raise id_ports.AuthorizationDeniedError("Public review read denied")
        except id_ports.UnregisteredUserError:
            raise id_ports.UnregisteredUserError("Registration required") from None
        except id_ports.AuthorizationDeniedError:
            raise id_ports.AuthorizationDeniedError(
                "Public review read denied"
            ) from None
        except Exception:
            # Port and snapshot errors can contain private review or identity data.
            raise PublicReviewReadUnavailableError(
                "Public review read unavailable"
            ) from None
        try:
            return transform(await fetch())
        except Exception:
            raise PublicReviewReadUnavailableError(
                "Public review read unavailable"
            ) from None
