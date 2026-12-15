"""Gateway-facing listing submission and moderation queue endpoints."""

from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError

from marketplace.http.draft_schemas import parse_uuid
from marketplace.http.moderation_schemas import (
    ListingSubmissionResponse,
    ListingSubmissionResultResponse,
    ModerationListingResponse,
    ModerationQueueEntryResponse,
    ModerationQueueResponse,
    SubmitListingRequest,
)
from marketplace.http.security import trusted_actor
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.listings.application.moderation import ListingModerationService
from marketplace.listings.application.submission import ListingSubmissionService
from marketplace.listings.domain.values import ListingId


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
        if body is None and await request.body():
            # FastAPI treats explicit JSON null like an omitted body.
            raise RequestValidationError([])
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
