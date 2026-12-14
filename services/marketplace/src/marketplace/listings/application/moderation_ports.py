"""Listing moderation ports. Roll back uncommitted writes on transaction exit."""

from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Protocol

from marketplace.identity.application import ports as identity
from marketplace.identity.domain.permissions import AdminPermission
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.moderation import (
    ModerationDecisionRecord,
    ModerationEventIntent,
)
from marketplace.listings.domain.submission import (
    ListingSubmission,
    ModerationListing,
    SubmissionId,
)
from marketplace.listings.domain.values import ListingId


@dataclass(frozen=True, slots=True)
class ModerationQueueEntry:
    submission: ListingSubmission
    listing_is_restricted: bool


@dataclass(frozen=True, slots=True)
class ModerationDecisionResult:
    listing: ModerationListing
    submission: ListingSubmission
    decision: ModerationDecisionRecord
    event_intent: ModerationEventIntent


@dataclass(frozen=True, slots=True)
class SubmissionWithdrawalResult:
    listing: ModerationListing
    submission: ListingSubmission


class ModerationRepository(Protocol):
    """Serialize competing writes or raise ModerationConflictError at save or commit."""

    async def list_pending_submissions(self) -> tuple[ListingSubmission, ...]: ...
    async def get_submission(
        self, submission_id: SubmissionId
    ) -> ListingSubmission | None: ...
    async def save_submission(self, submission: ListingSubmission) -> None: ...
    async def get_listing(self, listing_id: ListingId) -> ModerationListing | None: ...
    async def save_listing(self, listing: ModerationListing) -> None: ...
    async def add_decision(self, decision: ModerationDecisionRecord) -> None: ...
    async def add_event_intent(self, event_intent: ModerationEventIntent) -> None: ...


class ModerationAccessRepository(identity.AdministrativeAccessRepository, Protocol):
    async def require_permission_for_commit(
        self, user_id: UserId, permission: AdminPermission
    ) -> None:
        """Recheck current grants and serialize with revocation through commit."""
        ...


class ModerationUnitOfWork(
    AbstractAsyncContextManager["ModerationUnitOfWork", None], Protocol
):
    @property
    def identities(self) -> identity.IdentityRepository: ...

    @property
    def administrative_access(self) -> ModerationAccessRepository: ...

    @property
    def moderation(self) -> ModerationRepository: ...

    async def commit(self) -> None:
        """Atomically persist state, audit and event intent."""
        ...

    async def rollback(self) -> None: ...
