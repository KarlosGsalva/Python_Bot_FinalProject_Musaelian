"""Owner-authorized listing submission for pre-moderation with rate limiting."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from types import TracebackType
from typing import Protocol

from marketplace.identity.application import authorization
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    IdentityRepository,
)
from marketplace.identity.application.rate_limits import PreventiveRateLimitService
from marketplace.identity.domain import permissions, user
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.rate_limits import RateLimitAction
from marketplace.identity.domain.values import (
    IdentityValidationError,
    TrustedTelegramIdentity,
)
from marketplace.listings.application.ports import (
    ListingAccessDeniedError,
    ListingNotFoundError,
)
from marketplace.listings.domain.submission import (
    ListingSubmission,
    ModerationListing,
    SubmissionId,
)
from marketplace.listings.domain.values import ListingId, ListingValidationError


class ListingSubmissionRepository(Protocol):
    async def get_listing(self, listing_id: ListingId) -> ModerationListing | None: ...

    async def save_listing(self, listing: ModerationListing) -> None: ...

    async def add_submission(self, submission: ListingSubmission) -> None: ...

    async def get_submission(
        self, submission_id: SubmissionId
    ) -> ListingSubmission | None: ...


class ListingSubmissionUnitOfWork(Protocol):
    @property
    def identities(self) -> IdentityRepository: ...

    @property
    def submissions(self) -> ListingSubmissionRepository: ...

    async def __aenter__(self) -> ListingSubmissionUnitOfWork: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


@dataclass(frozen=True, slots=True)
class ListingSubmissionResult:
    listing: ModerationListing
    submission: ListingSubmission


def _validate_inputs(
    actor: TrustedTelegramIdentity,
    listing_id: ListingId,
    required_versions: RequiredLegalVersions,
    claimed_telegram_user_id: int | None,
) -> None:
    if not isinstance(actor, TrustedTelegramIdentity) or not isinstance(
        required_versions, RequiredLegalVersions
    ):
        raise IdentityValidationError("Invalid actor or legal versions")
    authorization.assert_claimed_actor(actor, claimed_telegram_user_id)
    if not isinstance(listing_id, ListingId):
        raise ListingValidationError("A validated listing ID is required")


async def _load_owned_listing(
    uow: ListingSubmissionUnitOfWork,
    actor: TrustedTelegramIdentity,
    listing_id: ListingId,
    required_versions: RequiredLegalVersions,
) -> ModerationListing:
    registered = await authorization.require_registered_user(
        uow.identities, actor, reason="Listing submission requires registration"
    )
    state = user.registration_state(actor, registered, required_versions)
    if state is not user.RegistrationState.REGISTERED_CURRENT:
        raise AuthorizationDeniedError("Current legal records are required")
    listing = await uow.submissions.get_listing(listing_id)
    if listing is None:
        raise ListingNotFoundError("Listing was not found")
    if not permissions.is_resource_owner(registered.user_id, listing.owner_user_id):
        raise ListingAccessDeniedError("Listing ownership is required")
    return listing


class ListingSubmissionService:
    def __init__(
        self,
        uow_factory: Callable[[], ListingSubmissionUnitOfWork],
        *,
        clock: Callable[[], datetime],
        submission_id_factory: Callable[[], SubmissionId],
        rate_limiter: PreventiveRateLimitService,
    ) -> None:
        if not isinstance(rate_limiter, PreventiveRateLimitService):
            raise IdentityValidationError("A preventive rate limiter is required")
        self._uow_factory = uow_factory
        self._clock = clock
        self._submission_id_factory = submission_id_factory
        self._rate_limiter = rate_limiter

    async def submit_listing(
        self,
        *,
        actor: TrustedTelegramIdentity,
        listing_id: ListingId,
        required_versions: RequiredLegalVersions,
        claimed_telegram_user_id: int | None = None,
    ) -> ListingSubmissionResult:
        _validate_inputs(actor, listing_id, required_versions, claimed_telegram_user_id)
        await self._rate_limiter.enforce(
            actor=actor,
            action=RateLimitAction.LISTING_SUBMIT,
            claimed_telegram_user_id=claimed_telegram_user_id,
        )
        async with self._uow_factory() as uow:
            listing = await _load_owned_listing(
                uow, actor, listing_id, required_versions
            )
            updated, submission = listing.submit(
                submission_id=self._submission_id_factory(),
                submitted_at=self._clock(),
            )
            await uow.submissions.save_listing(updated)
            await uow.submissions.add_submission(submission)
            await uow.commit()
            return ListingSubmissionResult(updated, submission)
