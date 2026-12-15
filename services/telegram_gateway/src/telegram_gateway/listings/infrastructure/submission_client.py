"""Authenticated Marketplace listing submission command."""

from dataclasses import replace
from types import TracebackType
from typing import Self
from uuid import UUID

import httpx

from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.infrastructure.parsing import safe_correlation
from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
from telegram_gateway.listings import draft_contract as draft
from telegram_gateway.listings import moderation_contract as dto
from telegram_gateway.listings import moderation_responses as responses
from telegram_gateway.listings.infrastructure import moderation_parsing as wire
from telegram_gateway.logging import (
    bind_correlation_id,
    log_client_error,
    new_correlation_id,
    reset_correlation_id,
)


def _headers(actor: Actor, trace: str) -> dict[str, str]:
    try:
        valid = type(actor) is Actor and replace(actor) == actor
    except ValueError, AttributeError:
        valid = False
    if not valid:
        raise GatewayContractError(Code.ACTOR_MISMATCH, trace) from None
    headers = {
        "X-Actor-Telegram-User-Id": str(actor.telegram_user_id),
        "X-Correlation-Id": trace,
    }
    if actor.telegram_username is not None:
        headers["X-Actor-Telegram-Username"] = actor.telegram_username
    return headers


def _listing_path(listing_id: UUID, trace: str) -> str:
    try:
        if type(listing_id) is UUID and UUID(str(listing_id)) == listing_id:
            return f"/api/v1/listings/{listing_id}/submissions"
    except ValueError, AttributeError:
        pass
    raise GatewayContractError(Code.VALIDATION_ERROR, trace) from None


async def _discard_redirect_target(response: httpx.Response) -> None:
    # HTTPX builds next_request even when redirects are disabled.
    if response.is_redirect:
        response.headers.pop("location", None)


def _pending_status(body: object, listing_id: UUID) -> draft.GatewaySubmissionStatus:
    if not isinstance(body, dict) or body.keys() != {"listing", "submission"}:
        raise ValueError
    listing = wire.decode_dto(body["listing"], dto.GatewayModerationListingState)
    submission = wire.decode_dto(body["submission"], dto.GatewayModerationSubmission)
    entry = dto.GatewayModerationQueueEntry(submission, listing.is_restricted)
    if not (
        responses.has_valid_response_fields(listing, dto.GatewayModerationListingState)
        and dto.is_pending_queue_entry(entry)
        and listing.listing_id == submission.listing_id == listing_id
        and listing.owner_user_id == submission.owner_user_id
        and listing.status is dto.GatewayListingStatus.PENDING_MODERATION
        and listing.content_version == submission.content_version
        and listing.approved_content_version is None
        and listing.is_active is False
        and listing.is_public_eligible is False
        and listing.active_submission_id == submission.submission_id
    ):
        raise ValueError
    return draft.GatewaySubmissionStatus(
        listing_id=listing.listing_id,
        state=draft.GatewaySubmissionState.PENDING_MODERATION,
        is_public=False,
    )


def _parse_response(
    response: httpx.Response, listing_id: UUID, trace: str
) -> draft.GatewaySubmissionStatus:
    header = safe_correlation(response.headers.get("X-Correlation-Id"))
    media_type = response.headers.get("Content-Type", "").partition(";")[0]
    code, error_trace = Code.INVALID_RESPONSE, header or trace
    try:
        if media_type.strip().lower() == "application/json":
            body = wire.decode_json(response.content)
            if response.status_code == 201:
                return _pending_status(body, listing_id)
            if header is not None:
                code, error_trace = wire.parse_moderation_error(
                    body, status=response.status_code, header=header, trace=trace
                )
    except ValueError, RecursionError:
        pass
    raise GatewayContractError(code, error_trace) from None


class HttpListingSubmissionGatewayClient(draft.ListingSubmissionGatewayPort):
    def __init__(
        self,
        settings: MarketplaceClientSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=settings.base_url,
            timeout=settings.timeout_seconds,
            follow_redirects=False,
            transport=transport
            if transport is not None
            else httpx.AsyncHTTPTransport(retries=0),
            event_hooks={"response": [_discard_redirect_target]},
            headers={
                "Authorization": f"Bearer {settings.service_token}",
                "Accept": "application/json",
            },
        )

    async def __aenter__(self) -> Self:
        await self._client.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self._client.__aexit__(exc_type, exc, traceback)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def submit_draft(
        self, actor: Actor, listing_id: UUID, *, correlation_id: str | None = None
    ) -> draft.GatewaySubmissionStatus:
        trace = safe_correlation(correlation_id) or new_correlation_id()
        try:
            headers = _headers(actor, trace)
            path = _listing_path(listing_id, trace)
            response = await self._client.post(path, headers=headers, json={})
            return _parse_response(response, listing_id, trace)
        except GatewayContractError as error:
            code, trace, failure = error.code, error.correlation_id or trace, None
        except (httpx.HTTPError, httpx.InvalidURL) as error:
            code, failure = Code.UNAVAILABLE, type(error).__name__
        token = bind_correlation_id(trace)
        try:
            log_client_error(
                operation="submit_listing", error_code=code.value, failure_type=failure
            )
        finally:
            reset_correlation_id(token)
        raise GatewayContractError(code, trace) from None
