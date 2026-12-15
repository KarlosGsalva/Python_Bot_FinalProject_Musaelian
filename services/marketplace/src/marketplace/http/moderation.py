"""Gateway-facing listing submission and moderation endpoints."""

from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError

from marketplace.http.draft_schemas import parse_uuid
from marketplace.http.moderation_schemas import (
    ApproveSubmissionRequest,
    ListingSubmissionResponse,
    ListingSubmissionResultResponse,
    ModerationDecisionResultResponse,
    ModerationListingResponse,
    ModerationQueueEntryResponse,
    ModerationQueueResponse,
    RejectSubmissionRequest,
    SubmissionWithdrawalResultResponse,
    SubmitListingRequest,
)
from marketplace.http.security import trusted_actor
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.listings.application.moderation import ListingModerationService
from marketplace.listings.application.submission import ListingSubmissionService
from marketplace.listings.domain.values import ListingId, SubmissionId


async def _reject_explicit_null(
    request: Request, body: SubmitListingRequest | None
) -> None:
    if body is None and await request.body():
        # FastAPI treats explicit JSON null like an omitted body.
        raise RequestValidationError([])


@dataclass(slots=True)
class ModerationEndpoints:
    settings: MarketplaceHttpSettings
    submission_service: ListingSubmissionService | None
    moderation_service: ListingModerationService | None

    async def submit_listing(
        self,
        request: Request,
        listing_id: str,
        body: SubmitListingRequest | None = None,
    ) -> ListingSubmissionResultResponse:
        await _reject_explicit_null(request, body)
        assert self.submission_service is not None
        result = await self.submission_service.submit_listing(
            actor=trusted_actor(request.headers),
            listing_id=ListingId(parse_uuid(listing_id)),
            required_versions=self.settings.required_legal_versions,
            claimed_telegram_user_id=body.claimed_telegram_user_id if body else None,
        )
        return ListingSubmissionResultResponse(
            listing=ModerationListingResponse.from_listing(result.listing),
            submission=ListingSubmissionResponse.from_submission(result.submission),
        )

    async def list_queue(self, request: Request) -> ModerationQueueResponse:
        assert self.moderation_service is not None
        entries = await self.moderation_service.list_pending_queue(
            actor=trusted_actor(request.headers),
            required_versions=self.settings.required_legal_versions,
        )
        return ModerationQueueResponse(
            entries=[
                ModerationQueueEntryResponse(
                    submission=ListingSubmissionResponse.from_submission(
                        entry.submission
                    ),
                    listing_is_restricted=entry.listing_is_restricted,
                )
                for entry in entries
            ]
        )

    async def approve_submission(
        self,
        request: Request,
        submission_id: str,
        body: ApproveSubmissionRequest | None = None,
    ) -> ModerationDecisionResultResponse:
        await _reject_explicit_null(request, body)
        approval = body if body is not None else ApproveSubmissionRequest()
        assert self.moderation_service is not None
        result = await self.moderation_service.approve_submission(
            actor=trusted_actor(request.headers),
            submission_id=SubmissionId(parse_uuid(submission_id)),
            required_versions=self.settings.required_legal_versions,
            claimed_telegram_user_id=approval.claimed_telegram_user_id,
            internal_note=approval.internal_note,
        )
        return ModerationDecisionResultResponse.from_result(result)

    async def reject_submission(
        self, request: Request, submission_id: str, body: RejectSubmissionRequest
    ) -> ModerationDecisionResultResponse:
        assert self.moderation_service is not None
        result = await self.moderation_service.reject_submission(
            actor=trusted_actor(request.headers),
            submission_id=SubmissionId(parse_uuid(submission_id)),
            required_versions=self.settings.required_legal_versions,
            claimed_telegram_user_id=body.claimed_telegram_user_id,
            reason_code=body.to_reason_code(),
            reason_text=body.reason_text,
            internal_note=body.internal_note,
        )
        return ModerationDecisionResultResponse.from_result(result)

    async def withdraw_submission(
        self,
        request: Request,
        listing_id: str,
        body: SubmitListingRequest | None = None,
    ) -> SubmissionWithdrawalResultResponse:
        await _reject_explicit_null(request, body)
        assert self.moderation_service is not None
        result = await self.moderation_service.withdraw_own_submission(
            actor=trusted_actor(request.headers),
            listing_id=ListingId(parse_uuid(listing_id)),
            required_versions=self.settings.required_legal_versions,
            claimed_telegram_user_id=body.claimed_telegram_user_id if body else None,
        )
        return SubmissionWithdrawalResultResponse(
            listing=ModerationListingResponse.from_listing(result.listing),
            submission=ListingSubmissionResponse.from_submission(result.submission),
        )


def install_moderation_routes(
    app: FastAPI,
    settings: MarketplaceHttpSettings,
    submission_service: ListingSubmissionService | None,
    moderation_service: ListingModerationService | None,
) -> None:
    endpoints = ModerationEndpoints(settings, submission_service, moderation_service)
    if submission_service is not None:
        app.post("/api/v1/listings/{listing_id}/submissions", status_code=201)(
            endpoints.submit_listing
        )
    if moderation_service is not None:
        app.get("/api/v1/moderation/listings/queue")(endpoints.list_queue)
        app.post(
            "/api/v1/moderation/listings/submissions/{submission_id}/approve",
            status_code=200,
        )(endpoints.approve_submission)
        app.post(
            "/api/v1/moderation/listings/submissions/{submission_id}/reject",
            status_code=200,
        )(endpoints.reject_submission)
        app.post("/api/v1/listings/{listing_id}/submissions/withdraw", status_code=200)(
            endpoints.withdraw_submission
        )
