"""HTTPX Telegram Bot API sendMessage transport with pacing and P5 logging."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Self

import httpx

from notification import logging as ntf_logging
from notification.delivery.application import worker_ports as wp
from notification.delivery.domain import values as v
from notification.delivery.domain.values import DeliveryOutcome as Outcome
from notification.delivery.infrastructure import revalidation_parsing as rp
from notification.delivery.infrastructure import revalidation_transport as rt
from notification.delivery.infrastructure import telegram_parsing as tp
from notification.delivery.infrastructure import telegram_rendering as tr
from notification.delivery.infrastructure import telegram_settings as ts
from notification.delivery.infrastructure.telegram_pacing import LocalTelegramPacer

_Event = ntf_logging.NotificationLogEvent
_OUTCOME_EVENTS = {
    Outcome.RECOVERABLE_FAILURE: _Event.TELEGRAM_RECOVERABLE_FAILURE,
    Outcome.UNKNOWN: _Event.TELEGRAM_UNKNOWN_OUTCOME,
    Outcome.TERMINAL_FAILURE: _Event.TELEGRAM_TERMINAL_FAILURE,
}


def _log_event(
    event: ntf_logging.NotificationLogEvent,
    req: wp.TelegramSendRequest,
    outcome: Outcome | None = None,
    code: str | None = None,
) -> None:
    ntf_logging.log_delivery_event(
        event,
        correlation_id=req.correlation_id,
        job_id=req.job_id,
        attempt_id=req.attempt_id,
        attempt_number=req.attempt_number,
        category=req.category,
        outcome=outcome,
        outcome_code=code,
    )


def _log_result(req: wp.TelegramSendRequest, res: wp.TelegramSendResult) -> None:
    if isinstance(res, wp.TelegramSendAccepted):
        _log_event(_Event.TELEGRAM_ACKNOWLEDGED, req, Outcome.ACKNOWLEDGED)
        return
    f = res.failure
    assert f.outcome is not None
    _log_event(_OUTCOME_EVENTS[f.outcome], req, f.outcome, f.code)
    if f.requires_operational_escalation:
        _log_event(_Event.OPERATIONAL_ESCALATION, req, f.outcome, f.code)


class HttpTelegramDeliveryTransport(wp.TelegramDeliveryTransport):
    """Fail-closed outbound-only Telegram Bot API sendMessage adapter."""

    def __init__(
        self,
        settings: ts.NotificationTelegramTransportSettings,
        *,
        pacer: LocalTelegramPacer | None = None,
        clock: Callable[[], datetime] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        v.require_type(settings, ts.NotificationTelegramTransportSettings)
        resolved = (
            LocalTelegramPacer.from_settings(settings) if pacer is None else pacer
        )
        v.require_type(resolved, LocalTelegramPacer)
        resolved_clock = clock or (lambda: datetime.now(UTC))
        v.require(callable(resolved_clock))
        self._settings, self._pacer = settings, resolved
        self._clock, self._closed = resolved_clock, False
        self._send_path = f"/bot{settings.bot_token}/sendMessage"
        ntf_logging.protect_httpx_logging()
        self._client = httpx.AsyncClient(
            base_url=settings.api_base_url,
            timeout=settings.timeout_seconds,
            trust_env=False,
            follow_redirects=False,
            event_hooks={"response": [rt.discard_redirect_target]},
            transport=transport,
            headers={"Accept": "application/json", "Accept-Encoding": "identity"},
        )

    def __repr__(self) -> str:
        return "HttpTelegramDeliveryTransport(<redacted>)"

    @property
    def pacer(self) -> LocalTelegramPacer:
        return self._pacer

    async def __aenter__(self) -> Self:
        if self._closed:
            raise RuntimeError("Telegram delivery transport is closed")
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *_args: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        try:
            await self._client.aclose()
        finally:
            self._closed = True

    async def send(self, request: wp.TelegramSendRequest) -> wp.TelegramSendResult:
        return await self.send_guarded(request, None)

    async def send_guarded(
        self,
        request: wp.TelegramSendRequest,
        before_dispatch: Callable[[], Awaitable[None]] | None = None,
    ) -> wp.TelegramSendResult:
        if self._closed:
            raise RuntimeError("Telegram delivery transport is closed")
        v.require_type(request, wp.TelegramSendRequest)
        if before_dispatch is not None and not callable(before_dispatch):
            raise TypeError("Expected callable before_dispatch")
        body = tr.encode_send_message_payload(
            request.destination_id, tr.render_moderation_notice(request.context)
        )
        await self._pacer.acquire_with_guard(
            request.destination_id,
            before_dispatch,
            on_throttle=lambda: _log_event(_Event.TELEGRAM_SEND_THROTTLED, request),
        )
        _log_event(_Event.TELEGRAM_ATTEMPT_STARTED, request)
        result = await self._dispatch(body)
        _log_result(request, result)
        return result

    async def _dispatch(self, body: bytes) -> wp.TelegramSendResult:
        try:
            return await self._send_once(body)
        except Exception as exc:
            classified = tp.classify_transport_error(exc)
            if classified is not None:
                return classified
            raise

    async def _send_once(self, body: bytes) -> wp.TelegramSendResult:
        ntf_logging.protect_httpx_logging()
        req = self._client.build_request(
            "POST",
            self._send_path,
            headers={"Content-Type": "application/json"},
            content=body,
        )
        response: httpx.Response | None = None
        closer: rt.ShieldedResponseCloser | None = None
        try:
            async with asyncio.timeout(self._settings.timeout_seconds):
                response = await self._client.send(req, stream=True)
                closer = rt.ShieldedResponseCloser(
                    response, min(self._settings.timeout_seconds, 1.0)
                )
                response.aclose = closer.close
                return await self._handle_response(response)
        except TimeoutError:
            if response is not None and response.status_code == 429:
                return tp.parse_429_response(
                    None, response.headers, tp.utc_now(self._clock)
                )
            raise
        finally:
            if closer is not None:
                await closer.close()

    async def _read_json(
        self, response: httpx.Response, *, swallow_io: bool
    ) -> bytes | None:
        if not rp.headers_valid_for_json(
            response.headers, tp.MAX_TELEGRAM_RESPONSE_BYTES
        ):
            return None
        try:
            return await rt.read_bounded_raw(response, tp.MAX_TELEGRAM_RESPONSE_BYTES)
        except httpx.HTTPError, TimeoutError, OSError:
            if swallow_io:
                return None
            raise

    async def _handle_response(self, response: httpx.Response) -> wp.TelegramSendResult:
        status = response.status_code
        raw: bytes | None = None
        if status in (200, 400, 403):
            raw = await self._read_json(response, swallow_io=False)
        elif status == 429 or (500 <= status <= 599 and status != 504):
            raw = await self._read_json(response, swallow_io=True)
        return tp.classify_http_response(
            status, response.headers, raw, tp.utc_now(self._clock)
        )
