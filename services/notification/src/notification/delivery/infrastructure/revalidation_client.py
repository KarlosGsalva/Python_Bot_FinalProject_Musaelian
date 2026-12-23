"""Authenticated HTTPX client for Marketplace pre-attempt delivery revalidation."""

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime
from types import TracebackType
from typing import Self
from uuid import uuid4

import httpx

from notification.delivery.application import worker_ports as wp
from notification.delivery.domain import classification as cl
from notification.delivery.domain import values as v
from notification.delivery.infrastructure import revalidation_parsing as rp
from notification.delivery.infrastructure import revalidation_retry_after as ra
from notification.delivery.infrastructure import revalidation_settings as rs
from notification.delivery.infrastructure import revalidation_transport as rt

_ROUTE = "/api/v1/internal/notifications/revalidate"
_MAX_RESPONSE_BYTES = 65_536
_CONNECT_ERRORS = (
    httpx.NetworkError,
    httpx.ProxyError,
    httpx.UnsupportedProtocol,
    OSError,
)
_RF = cl.RevalidationFailure


def _fail(kind: cl.RevalidationFailure) -> wp.RevalidationUnavailable:
    return wp.RevalidationUnavailable(kind.classify())


class HttpMarketplaceRevalidationClient(wp.DeliveryRevalidator):
    """Fail-closed HTTPX adapter for Notification pre-attempt revalidation."""

    def __init__(
        self,
        settings: rs.NotificationMarketplaceClientSettings,
        *,
        clock: Callable[[], datetime] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        v.require_type(settings, rs.NotificationMarketplaceClientSettings)
        resolved_clock = clock or (lambda: datetime.now(UTC))
        v.require(callable(resolved_clock))
        self._settings = settings
        self._clock = resolved_clock
        self._closed = False
        self._client = httpx.AsyncClient(
            base_url=settings.base_url,
            timeout=settings.timeout_seconds,
            trust_env=False,
            follow_redirects=False,
            event_hooks={"response": [rt.discard_redirect_target]},
            transport=transport,
            headers={
                "Authorization": f"Bearer {settings.service_token}",
                "Accept": "application/json",
                "Accept-Encoding": "identity",
            },
        )

    async def __aenter__(self) -> Self:
        if self._closed:
            raise RuntimeError("Revalidation HTTP client is closed")
        await self._client.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        try:
            await self._client.aclose()
        finally:
            self._closed = True

    async def revalidate(
        self, request: wp.RevalidationRequest
    ) -> wp.RevalidationResult:
        if self._closed:
            raise RuntimeError("Revalidation HTTP client is closed")
        v.require_type(request, wp.RevalidationRequest)
        headers = {
            "Content-Type": "application/json",
            "X-Correlation-Id": request.correlation_id or str(uuid4()),
        }
        body = json.dumps(
            {
                "event_id": str(request.source_event_id.value),
                "notification_category": request.category.value,
                "recipient_user_id": str(request.recipient_user_id.value),
                "target_entity_id": str(request.target_entity_id.value),
                "content_version": request.content_version,
            }
        ).encode("utf-8")
        try:
            return await self._send_once(request, headers, body)
        except TimeoutError, httpx.TimeoutException:
            return _fail(_RF.TIMEOUT)
        except _CONNECT_ERRORS:
            return _fail(_RF.CONNECT_FAILED)
        except httpx.HTTPError:
            return _fail(_RF.INVALID_RESPONSE)

    async def _send_once(
        self, request: wp.RevalidationRequest, headers: dict[str, str], body: bytes
    ) -> wp.RevalidationResult:
        http_req = self._client.build_request(
            "POST", _ROUTE, headers=headers, content=body
        )
        closer: rt.ShieldedResponseCloser | None = None
        try:
            async with asyncio.timeout(self._settings.timeout_seconds):
                response = await self._client.send(http_req, stream=True)
                closer = rt.ShieldedResponseCloser(
                    response, min(self._settings.timeout_seconds, 1.0)
                )
                response.aclose = closer.close
                return await self._handle_response(response, request)
        finally:
            if closer is not None:
                await closer.close()

    async def _handle_response(
        self, response: httpx.Response, request: wp.RevalidationRequest
    ) -> wp.RevalidationResult:
        status = response.status_code
        if status in (401, 403):
            return _fail(_RF.SERVICE_AUTH_FAILED)
        if status == 429:
            delay = ra.parse_retry_after(response.headers, self._clock())
            return wp.RevalidationUnavailable(_RF.RATE_LIMITED.classify(delay))
        if 500 <= status <= 599:
            return _fail(_RF.HTTP_5XX)
        if status != 200 or not rp.headers_valid_for_json(
            response.headers, _MAX_RESPONSE_BYTES
        ):
            return _fail(_RF.INVALID_RESPONSE)
        raw = await rt.read_bounded_raw(response, _MAX_RESPONSE_BYTES)
        if raw is None:
            return _fail(_RF.INVALID_RESPONSE)
        return rp.parse_revalidation_body(raw, request)
