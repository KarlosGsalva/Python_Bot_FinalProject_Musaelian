"""Authorize and execute listing moderation in a single transaction."""

from collections.abc import Callable
from datetime import datetime
from functools import partial

from marketplace.identity.application import authorization, ports
from marketplace.identity.domain import permissions
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.values import TrustedTelegramIdentity, UserId
from marketplace.listings.application import moderation_ports as contracts
from marketplace.listings.application import ports as listing_ports
from marketplace.listings.domain import moderation, submission
from marketplace.listings.domain.values import ListingId, ListingValidationError

_PERMISSION = permissions.AdminPermission.MODERATE_LISTINGS


async def _moderator_id(
    uow: contracts.ModerationUnitOfWork,
    actor: TrustedTelegramIdentity,
    versions: RequiredLegalVersions,
) -> UserId:
    user = await authorization.require_current_actor(uow.identities, actor, versions)
    access = await uow.administrative_access.get_by_user_id(user.user_id)
    if not permissions.has_administrative_permission(user.user_id, access, _PERMISSION):
        raise ports.AuthorizationDeniedError("Listing moderation permission required")
    return user.user_id


async def _load_listing(
    repository: contracts.ModerationRepository,
    listing_id: ListingId,
    *,
    owner: UserId | None = None,
) -> submission.ModerationListing:
    if not isinstance(listing_id, ListingId):
        raise ListingValidationError("A validated listing ID is required")
    listing = await repository.get_listing(listing_id)
    if listing is None:
        raise listing_ports.ListingNotFoundError("Listing was not found")
    if owner is not None and owner != listing.owner_user_id:
        raise listing_ports.ListingAccessDeniedError("Listing ownership is required")
    return listing


async def _load_submission(
    repository: contracts.ModerationRepository,
    submission_id: submission.SubmissionId,
) -> submission.ListingSubmission:
    if not isinstance(submission_id, submission.SubmissionId):
        raise ListingValidationError("A validated submission ID is required")
    target = await repository.get_submission(submission_id)
    if target is None:
        raise moderation.SubmissionNotFoundError("Moderation submission was not found")
    return target


class ListingModerationService:
    def __init__(
        self,
        uow_factory: Callable[[], contracts.ModerationUnitOfWork],
        *,
        clock: Callable[[], datetime],
        decision_id_factory: Callable[[], moderation.ModerationDecisionId],
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._decision_id_factory = decision_id_factory

    async def list_pending_queue(
        self,
        *,
        actor: TrustedTelegramIdentity,
        required_versions: RequiredLegalVersions,
        claimed_telegram_user_id: int | None = None,
    ) -> tuple[contracts.ModerationQueueEntry, ...]:
        authorization.validate_authorization_request(
            actor, required_versions, claimed_telegram_user_id
        )
        async with self._uow_factory() as uow:
            await _moderator_id(uow, actor, required_versions)
            pending = await uow.moderation.list_pending_submissions()
            ordered = sorted(
                pending, key=lambda item: (item.submitted_at, item.submission_id.value)
            )
            entries: list[contracts.ModerationQueueEntry] = []
            for item in ordered:
                listing = await uow.moderation.get_listing(item.listing_id)
                if listing is not None and moderation.is_current_pending_submission(
                    listing, item
                ):
                    entries.append(
                        contracts.ModerationQueueEntry(item, listing.is_restricted)
                    )
            return tuple(entries)

    async def approve_submission(
        self,
        *,
        actor: TrustedTelegramIdentity,
        submission_id: submission.SubmissionId,
        required_versions: RequiredLegalVersions,
        internal_note: str | None = None,
        claimed_telegram_user_id: int | None = None,
    ) -> contracts.ModerationDecisionResult:
        transition = partial(
            moderation.approve_listing_submission, internal_note=internal_note
        )
        return await self._decide(
            actor,
            required_versions,
            claimed_telegram_user_id,
            submission_id,
            transition,
        )

    async def reject_submission(
        self,
        *,
        actor: TrustedTelegramIdentity,
        submission_id: submission.SubmissionId,
        required_versions: RequiredLegalVersions,
        reason_code: moderation.ListingRejectionReasonCode,
        reason_text: str,
        internal_note: str | None = None,
        claimed_telegram_user_id: int | None = None,
    ) -> contracts.ModerationDecisionResult:
        transition = partial(
            moderation.reject_listing_submission,
            reason_code=reason_code,
            reason_text=reason_text,
            internal_note=internal_note,
        )
        return await self._decide(
            actor,
            required_versions,
            claimed_telegram_user_id,
            submission_id,
            transition,
        )

    async def _decide(
        self,
        actor: TrustedTelegramIdentity,
        versions: RequiredLegalVersions,
        claimed_id: int | None,
        submission_id: submission.SubmissionId,
        transition: partial[moderation.ModerationTransition],
    ) -> contracts.ModerationDecisionResult:
        authorization.validate_authorization_request(actor, versions, claimed_id)
        async with self._uow_factory() as uow:
            moderator = await _moderator_id(uow, actor, versions)
            repo = uow.moderation
            target = await _load_submission(repo, submission_id)
            listing = await _load_listing(repo, target.listing_id)
            updated, closed, decision, event = transition(
                listing,
                target,
                decision_id=self._decision_id_factory(),
                moderator_user_id=moderator,
                decided_at=self._clock(),
            )
            await repo.save_listing(updated)
            await repo.save_submission(closed)
            await repo.add_decision(decision)
            await repo.add_event_intent(event)
            await uow.administrative_access.require_permission_for_commit(
                moderator, _PERMISSION
            )
            await uow.commit()
            return contracts.ModerationDecisionResult(updated, closed, decision, event)

    async def withdraw_own_submission(
        self,
        *,
        actor: TrustedTelegramIdentity,
        listing_id: ListingId,
        required_versions: RequiredLegalVersions,
        claimed_telegram_user_id: int | None = None,
    ) -> contracts.SubmissionWithdrawalResult:
        authorization.validate_authorization_request(
            actor, required_versions, claimed_telegram_user_id
        )
        async with self._uow_factory() as uow:
            user = await authorization.require_current_actor(
                uow.identities, actor, required_versions
            )
            repo = uow.moderation
            listing = await _load_listing(repo, listing_id, owner=user.user_id)
            if listing.active_submission_id is None:
                raise moderation.ModerationConflictError("No active submission")
            target = await _load_submission(repo, listing.active_submission_id)
            updated, withdrawn = moderation.withdraw_listing_submission(
                listing, target, withdrawn_at=self._clock()
            )
            await repo.save_listing(updated)
            await repo.save_submission(withdrawn)
            await uow.commit()
            return contracts.SubmissionWithdrawalResult(updated, withdrawn)
