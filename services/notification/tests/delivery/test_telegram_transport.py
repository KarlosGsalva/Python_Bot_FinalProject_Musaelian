"""Isolated fake-transport, F1-F3, worker/runner, and P5 logging tests for NTF-15b."""

from __future__ import annotations

import asyncio
import io
import json
import logging
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from runpy import run_path
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest

from notification import logging as ntf_logging
from notification.delivery.application import ports
from notification.delivery.application import worker as worker_mod
from notification.delivery.application import worker_outcomes as wo
from notification.delivery.application import worker_ports as wp
from notification.delivery.domain import values as v
from notification.delivery.domain.classification import TelegramFailure as TF
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.infrastructure import mapping
from notification.delivery.infrastructure.claims import (
    PostgresDeliveryClaimStore as Store,
)
from notification.delivery.infrastructure.leases import DeliveryClaimLease as Lease
from notification.delivery.infrastructure.runner import (
    DeliveryLeaseVerificationError,
    LeasedTelegramDeliveryTransport,
)
from notification.delivery.infrastructure.telegram_pacing import LocalTelegramPacer
from notification.delivery.infrastructure.telegram_settings import (
    NotificationTelegramTransportSettings,
)
from notification.delivery.infrastructure.telegram_transport import (
    HttpTelegramDeliveryTransport,
)

InMemoryStore = run_path(str(Path(__file__).with_name("in_memory.py")))["Store"]

NOW = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)
BOT_TOKEN = "987654321:AbCdEfGhIjKlMnOpQrStUvWxYz-123456-"
BASE_URL = "http://127.0.0.1:8081"
DEST_ID = v.TelegramDestinationId(555_123_456)
JOB_ID = v.NotificationJobId(UUID("11111111-1111-4111-8111-111111111111"))
EVENT_ID = v.SourceEventId(UUID("22222222-2222-4222-8222-222222222222"))
RECIPIENT_ID = v.RecipientUserId(UUID("33333333-3333-4333-8333-333333333333"))
TARGET_ID = v.TargetEntityId(UUID("44444444-4444-4444-8444-444444444444"))
ATT_ID = v.DeliveryAttemptId(UUID("55555555-5555-4555-8555-555555555555"))
APPROVED = v.NotificationCategory.LISTING_MODERATION_APPROVED
REJECTED = v.NotificationCategory.LISTING_MODERATION_REJECTED


def _settings(*, timeout: float = 5.0) -> NotificationTelegramTransportSettings:
    return NotificationTelegramTransportSettings(
        bot_token=BOT_TOKEN,
        api_base_url=BASE_URL,
        timeout_seconds=timeout,
    )


def _fast_pacer() -> LocalTelegramPacer:
    t = [0.0]

    async def fake_sleep(delay: float) -> None:
        t[0] += delay

    return LocalTelegramPacer(
        max_messages_per_second=20.0,
        per_chat_min_interval_seconds=0.0,
        monotonic_clock=lambda: t[0],
        sleep=fake_sleep,
    )


def _request(
    *,
    category: v.NotificationCategory = APPROVED,
    title: str = "Дрель <script>&Bosch",
    is_public_eligible: bool = True,
    reason_code: str = "INCOMPLETE_OR_UNCLEAR",
    reason_text: str = "Добавьте фото <b>аккумулятора</b> & кейса",
    correlation_id: str | None = "corr-ntf-15b",
    destination_id: v.TelegramDestinationId = DEST_ID,
    attempt_number: int = 1,
) -> wp.TelegramSendRequest:
    if category is APPROVED:
        ctx = wp.ModerationContext(
            category, title, is_public_eligible=is_public_eligible
        )
    else:
        ctx = wp.ModerationContext(
            category,
            title,
            rejection_reason_code=reason_code,
            rejection_reason_text=reason_text,
        )
    return wp.TelegramSendRequest(
        job_id=JOB_ID,
        attempt_id=ATT_ID,
        attempt_number=attempt_number,
        destination_id=destination_id,
        category=category,
        target_entity_id=TARGET_ID,
        content_version=1,
        correlation_id=correlation_id,
        context=ctx,
    )


def _json_resp(
    payload: object,
    *,
    status_code: int = 200,
    headers: dict[str, str] | list[tuple[str, str]] | None = None,
) -> httpx.Response:
    raw = json.dumps(payload).encode("utf-8")
    hdrs: list[tuple[str, str]] = [("content-type", "application/json")]
    if isinstance(headers, dict):
        hdrs.extend(headers.items())
    elif headers is not None:
        hdrs.extend(headers)
    return httpx.Response(status_code=status_code, content=raw, headers=hdrs)


def _ok_resp(message_id: object = 42001) -> httpx.Response:
    return _json_resp({"ok": True, "result": {"message_id": message_id}})


def _transport(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    pacer: LocalTelegramPacer | None = None,
    clock: Callable[[], datetime] | None = None,
    timeout: float = 5.0,
) -> HttpTelegramDeliveryTransport:
    return HttpTelegramDeliveryTransport(
        _settings(timeout=timeout),
        pacer=pacer or _fast_pacer(),
        clock=clock or (lambda: NOW),
        transport=httpx.MockTransport(handler),
    )


class _ChunkStream(httpx.AsyncByteStream):
    def __init__(
        self,
        chunks: list[bytes],
        *,
        on_chunk: Callable[[int], None] | None = None,
        raise_on_iter: BaseException | None = None,
        raise_on_close: BaseException | None = None,
        sleep_between: float = 0.0,
    ) -> None:
        self._chunks = chunks
        self._on_chunk = on_chunk
        self._raise_on_iter = raise_on_iter
        self._raise_on_close = raise_on_close
        self._sleep_between = sleep_between
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for idx, chunk in enumerate(self._chunks):
            if self._sleep_between > 0.0:
                await asyncio.sleep(self._sleep_between)
            if self._on_chunk is not None:
                self._on_chunk(idx)
            yield chunk
        if self._raise_on_iter is not None:
            raise self._raise_on_iter

    async def aclose(self) -> None:
        self.closed = True
        if self._raise_on_close is not None:
            raise self._raise_on_close


def test_wire_contract_approved_rejected_and_repr_redaction() -> None:
    captured: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return _ok_resp(1000 + len(captured))

    async def run() -> None:
        async with _transport(handler) as tr:
            assert BOT_TOKEN not in repr(tr)
            assert BASE_URL not in repr(tr)
            r1 = await tr.send(_request(category=APPROVED, is_public_eligible=True))
            r2 = await tr.send(_request(category=APPROVED, is_public_eligible=False))
            r3 = await tr.send(_request(category=REJECTED))
            assert isinstance(r1, wp.TelegramSendAccepted)
            assert r1.telegram_message_id == v.TelegramMessageId(1001)
            assert r1.acknowledged_at == NOW
            assert isinstance(r2, wp.TelegramSendAccepted)
            assert isinstance(r3, wp.TelegramSendAccepted)

    asyncio.run(run())
    assert len(captured) == 3
    for req in captured:
        assert req.method == "POST"
        assert req.url.path == f"/bot{BOT_TOKEN}/sendMessage"
        assert "getUpdates" not in str(req.url)
        assert req.headers["accept"] == "application/json"
        assert req.headers["accept-encoding"] == "identity"
        assert req.headers["content-type"] == "application/json"
        assert "x-correlation-id" not in req.headers
        body = json.loads(req.content.decode("utf-8"))
        assert set(body.keys()) == {
            "chat_id",
            "text",
            "parse_mode",
            "link_preview_options",
        }
        assert body["chat_id"] == DEST_ID.value
        assert body["parse_mode"] == "HTML"
        assert body["link_preview_options"] == {"is_disabled": True}
        assert "reply_markup" not in body
        assert "&lt;script&gt;&amp;Bosch" in body["text"]
    hidden_text = json.loads(captured[1].content)["text"]
    assert "скрыто или ограничено" in hidden_text
    rej_text = json.loads(captured[2].content)["text"]
    assert "&lt;b&gt;аккумулятора&lt;/b&gt; &amp; кейса" in rej_text


def test_lifecycle_guards_and_non_utc_clock_normalization() -> None:
    bucharest = timezone(timedelta(hours=2))
    local_now = datetime(2026, 12, 23, 14, 0, 0, tzinfo=bucharest)

    async def run() -> None:
        tr = _transport(lambda _: _ok_resp(2**63 - 1), clock=lambda: local_now)
        res = await tr.send(_request())
        assert isinstance(res, wp.TelegramSendAccepted)
        assert res.telegram_message_id == v.TelegramMessageId(2**63 - 1)
        assert res.acknowledged_at == NOW
        assert res.acknowledged_at.tzinfo is UTC
        await tr.aclose()
        with pytest.raises(RuntimeError):
            await tr.send(_request())
        with pytest.raises(RuntimeError):
            async with tr:
                pass

    asyncio.run(run())


def test_redirects_and_ambient_proxy_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            302,
            headers={"location": "https://evil.example/leak"},
            content=b"",
        )

    async def run() -> wp.TelegramSendResult:
        async with _transport(handler) as tr:
            return await tr.send(_request())

    res = asyncio.run(run())
    assert calls == 1
    assert res == wp.TelegramSendFailed(TF.UNREADABLE_RESPONSE.classify())


@pytest.mark.parametrize(
    "response_factory",
    [
        lambda: _ok_resp(0),
        lambda: _ok_resp(-5),
        lambda: _ok_resp(2**63),
        lambda: _ok_resp(True),
        lambda: _ok_resp(False),
        lambda: _ok_resp(1.0),
        lambda: _ok_resp("123"),
        lambda: _json_resp({"ok": True, "result": {}}),
        lambda: _json_resp({"ok": True, "result": None}),
        lambda: _json_resp({"ok": False, "error_code": 200, "description": "weird"}),
        lambda: httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=b'{"ok":true,"ok":true,"result":{"message_id":1}}',
        ),
        lambda: httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=b'{"ok":true,"result":{"message_id":1,"x":NaN}}',
        ),
        lambda: httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b'{"ok":true,"result":{"message_id":1}}',
        ),
        lambda: httpx.Response(
            200,
            headers={
                "content-type": "application/json",
                "content-encoding": "gzip",
            },
            content=b'{"ok":true,"result":{"message_id":1}}',
        ),
        lambda: httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=b'{"ok":true,"result":{"message_id":' + b"9" * 5000 + b"}}",
        ),
        lambda: httpx.Response(
            404,
            headers={"content-type": "application/json"},
            content=b'{"ok":false,"error_code":404,"description":"Not Found"}',
        ),
    ],
)
def test_200_f3_bounds_and_malformed_responses_fail_closed(
    response_factory: Callable[[], httpx.Response],
) -> None:
    async def run() -> wp.TelegramSendResult:
        async with _transport(lambda _: response_factory()) as tr:
            return await tr.send(_request())

    res = asyncio.run(run())
    assert res == wp.TelegramSendFailed(TF.UNREADABLE_RESPONSE.classify())


def test_oversized_streaming_response_stops_consuming_early() -> None:
    consumed = 0

    def on_chunk(_: int) -> None:
        nonlocal consumed
        consumed += 1

    stream = _ChunkStream([b"a" * 30_000] * 5, on_chunk=on_chunk)

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=stream,
        )

    async def run() -> wp.TelegramSendResult:
        async with _transport(handler) as tr:
            return await tr.send(_request())

    res = asyncio.run(run())
    assert res == wp.TelegramSendFailed(TF.UNREADABLE_RESPONSE.classify())
    assert consumed == 3
    assert stream.closed


def test_401_always_escalates_even_without_json_or_on_close_error() -> None:
    stream = _ChunkStream(
        [b"<html>Unauthorized</html>"], raise_on_close=httpx.ReadError("boom")
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(401, headers={"content-type": "text/html"}, stream=stream)

    async def run() -> wp.TelegramSendResult:
        async with _transport(handler) as tr:
            return await tr.send(_request())

    res = asyncio.run(run())
    assert isinstance(res, wp.TelegramSendFailed)
    assert res.failure.evidence is TF.BOT_AUTH_FAILED
    assert res.failure.requires_operational_escalation is True
    assert stream.closed


@pytest.mark.parametrize(
    ("resp_factory", "expected_delay"),
    [
        (
            lambda: _json_resp(
                {
                    "ok": False,
                    "error_code": 429,
                    "description": "Too Many Requests: retry after 45",
                    "parameters": {"retry_after": 45},
                },
                status_code=429,
                headers={"retry-after": "10"},
            ),
            timedelta(seconds=45),
        ),
        (
            lambda: _json_resp(
                {
                    "ok": False,
                    "error_code": 429,
                    "description": "Too Many Requests",
                    "parameters": {"retry_after": 0},
                },
                status_code=429,
            ),
            timedelta(0),
        ),
        (
            lambda: _json_resp(
                {
                    "ok": False,
                    "error_code": 429,
                    "description": "Too Many Requests",
                    "parameters": {"retry_after": 10**20},
                },
                status_code=429,
            ),
            timedelta(seconds=(2**63 - 1) // 1_000_000),
        ),
        (
            lambda: _json_resp(
                {
                    "ok": False,
                    "error_code": 429,
                    "description": "Too Many Requests",
                    "parameters": {"retry_after": True},
                },
                status_code=429,
                headers={"retry-after": "00090"},
            ),
            timedelta(seconds=90),
        ),
        (
            lambda: _json_resp(
                {
                    "ok": False,
                    "error_code": 429,
                    "description": "Too Many Requests",
                    "parameters": {"retry_after": 12.5},
                },
                status_code=429,
                headers={"retry-after": "Wed, 23 Dec 2026 12:03:00 GMT"},
            ),
            timedelta(seconds=180),
        ),
        (
            lambda: httpx.Response(
                429,
                headers={
                    "content-type": "text/plain",
                    "retry-after": "9" * 5000,
                },
                content=b"slow down",
            ),
            timedelta(seconds=(2**63 - 1) // 1_000_000),
        ),
        (
            lambda: httpx.Response(
                429,
                headers={
                    "content-type": "application/json",
                    "retry-after": "120",
                },
                content=b'{"ok":false,"parameters":{"retry_after":'
                + b"9" * 5000
                + b"}}",
            ),
            timedelta(seconds=120),
        ),
        (
            lambda: httpx.Response(
                429,
                headers={"content-type": "application/json"},
                content=b'{"ok":false,"parameters":{"retry_after":-1}}',
            ),
            None,
        ),
        (
            lambda: httpx.Response(
                429,
                headers={"content-type": "application/json", "retry-after": "75"},
                stream=_ChunkStream([b"{"], raise_on_iter=httpx.ReadError("reset")),
            ),
            timedelta(seconds=75),
        ),
    ],
)
def test_429_rate_limit_and_f3_retry_after_bounds(
    resp_factory: Callable[[], httpx.Response],
    expected_delay: timedelta | None,
) -> None:
    async def run() -> wp.TelegramSendResult:
        async with _transport(lambda _: resp_factory()) as tr:
            return await tr.send(_request())

    res = asyncio.run(run())
    assert isinstance(res, wp.TelegramSendFailed)
    assert res.failure.evidence is TF.RATE_LIMITED
    assert res.failure.retry_after == expected_delay
    if expected_delay is not None:
        assert 0 <= expected_delay // timedelta(microseconds=1) < 2**63


@pytest.mark.parametrize(
    ("status", "payload", "expected"),
    [
        (
            403,
            {
                "ok": False,
                "error_code": 403,
                "description": "Forbidden: bot was blocked by the user",
            },
            TF.BOT_BLOCKED,
        ),
        (
            403,
            {
                "ok": False,
                "error_code": 403,
                "description": "Forbidden: user is deactivated",
            },
            TF.CHAT_UNAVAILABLE,
        ),
        (
            403,
            {
                "ok": False,
                "error_code": 403,
                "description": "Forbidden: bot can't initiate conversation with a user",
            },
            TF.CHAT_UNAVAILABLE,
        ),
        (
            400,
            {
                "ok": False,
                "error_code": 400,
                "description": "Bad Request: chat not found",
            },
            TF.CHAT_UNAVAILABLE,
        ),
        (
            400,
            {
                "ok": False,
                "error_code": 400,
                "description": "Bad Request: PEER_ID_INVALID",
            },
            TF.CHAT_UNAVAILABLE,
        ),
        (
            400,
            {
                "ok": False,
                "error_code": 400,
                "description": "Bad Request: can't parse entities",
            },
            TF.BAD_REQUEST,
        ),
        # Non-Telegram / contradictory 400/403 must fail closed as UNKNOWN, not TERMINAL_FAILURE!
        (
            403,
            {"ok": False, "error_code": 400, "description": "mismatch"},
            TF.UNREADABLE_RESPONSE,
        ),
        (
            403,
            {"ok": False, "error_code": 403, "description": "   "},
            TF.UNREADABLE_RESPONSE,
        ),
        (
            400,
            {"ok": True, "error_code": 400, "description": "contradiction"},
            TF.UNREADABLE_RESPONSE,
        ),
        (
            400,
            {
                "ok": False,
                "error_code": 400,
                "description": "bad",
                "result": {"message_id": 1},
            },
            TF.UNREADABLE_RESPONSE,
        ),
    ],
)
def test_400_and_403_classification(
    status: int, payload: dict[str, object], expected: TF
) -> None:
    async def run() -> wp.TelegramSendResult:
        async with _transport(lambda _: _json_resp(payload, status_code=status)) as tr:
            return await tr.send(_request())

    res = asyncio.run(run())
    assert res == wp.TelegramSendFailed(expected.classify())


@pytest.mark.parametrize(
    ("resp_factory", "expected"),
    [
        # F2: 504 is ALWAYS UNCERTAIN_5XX regardless of body
        (
            lambda: _json_resp(
                {"ok": False, "error_code": 504, "description": "Gateway Timeout"},
                status_code=504,
            ),
            TF.UNCERTAIN_5XX,
        ),
        # F2: Other 5xx with valid Telegram JSON, exact ok=False, matching int error_code and description -> REJECTED_5XX
        (
            lambda: _json_resp(
                {
                    "ok": False,
                    "error_code": 502,
                    "description": "Bad Gateway: upstream rejected",
                },
                status_code=502,
            ),
            TF.REJECTED_5XX,
        ),
        (
            lambda: _json_resp(
                {
                    "ok": False,
                    "error_code": 500,
                    "description": "Internal Server Error",
                },
                status_code=500,
            ),
            TF.REJECTED_5XX,
        ),
        # F2: Ambiguous/malformed/contradictory/empty 5xx -> UNCERTAIN_5XX
        (lambda: httpx.Response(502, content=b""), TF.UNCERTAIN_5XX),
        (
            lambda: httpx.Response(
                503, headers={"content-type": "text/html"}, content=b"<h1>503</h1>"
            ),
            TF.UNCERTAIN_5XX,
        ),
        (lambda: _json_resp({"ok": False}, status_code=500), TF.UNCERTAIN_5XX),
        (
            lambda: _json_resp({"ok": False, "error_code": 500}, status_code=500),
            TF.UNCERTAIN_5XX,
        ),
        (
            lambda: _json_resp(
                {"ok": False, "error_code": 500, "description": "  "},
                status_code=500,
            ),
            TF.UNCERTAIN_5XX,
        ),
        (
            lambda: _json_resp(
                {"ok": False, "error_code": True, "description": "bool code"},
                status_code=500,
            ),
            TF.UNCERTAIN_5XX,
        ),
        (
            lambda: _json_resp(
                {"ok": False, "error_code": 503, "description": "mismatch"},
                status_code=502,
            ),
            TF.UNCERTAIN_5XX,
        ),
        (
            lambda: _json_resp(
                {
                    "ok": False,
                    "error_code": 500,
                    "description": "err",
                    "result": {"message_id": 1},
                },
                status_code=500,
            ),
            TF.UNCERTAIN_5XX,
        ),
        (
            lambda: httpx.Response(
                502,
                headers={"content-type": "application/json"},
                stream=_ChunkStream([b"{"], raise_on_iter=httpx.ReadError("cut")),
            ),
            TF.UNCERTAIN_5XX,
        ),
    ],
)
def test_f2_evidence_based_5xx_classification(
    resp_factory: Callable[[], httpx.Response], expected: TF
) -> None:
    async def run() -> wp.TelegramSendResult:
        async with _transport(lambda _: resp_factory()) as tr:
            return await tr.send(_request())

    res = asyncio.run(run())
    assert res == wp.TelegramSendFailed(expected.classify())


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (httpx.ConnectTimeout("dns"), TF.CONNECT_BEFORE_SEND),
        (httpx.PoolTimeout("pool"), TF.CONNECT_BEFORE_SEND),
        (httpx.ConnectError("refused"), TF.CONNECT_BEFORE_SEND),
        (httpx.ProxyError("proxy"), TF.CONNECT_BEFORE_SEND),
        (httpx.UnsupportedProtocol("proto"), TF.CONNECT_BEFORE_SEND),
        (httpx.ReadTimeout("slow"), TF.TIMEOUT_AFTER_SEND),
        (httpx.WriteTimeout("write"), TF.TIMEOUT_AFTER_SEND),
        (httpx.ReadError("reset"), TF.RESET_AFTER_SEND),
        (httpx.WriteError("broken"), TF.RESET_AFTER_SEND),
        (httpx.RemoteProtocolError("eof"), TF.RESET_AFTER_SEND),
        (httpx.CloseError("close"), TF.RESET_AFTER_SEND),
        (OSError("socket reset"), TF.RESET_AFTER_SEND),
        (httpx.DecodingError("bad"), TF.UNREADABLE_RESPONSE),
    ],
)
def test_transport_exception_classification(exc: Exception, expected: TF) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise exc

    async def run() -> wp.TelegramSendResult:
        async with _transport(handler) as tr:
            return await tr.send(_request())

    res = asyncio.run(run())
    assert res == wp.TelegramSendFailed(expected.classify())


def test_overall_deadline_and_cancellation_with_shielded_cleanup() -> None:
    slow_stream = _ChunkStream(
        [b'{"ok":true,', b'"result":{"message_id":1}}'],
        sleep_between=0.08,
        raise_on_close=httpx.ReadError("close err"),
    )

    async def run_timeout() -> wp.TelegramSendResult:
        async with _transport(
            lambda _: httpx.Response(
                200, headers={"content-type": "application/json"}, stream=slow_stream
            ),
            timeout=0.05,
        ) as tr:
            return await tr.send(_request())

    res = asyncio.run(run_timeout())
    assert res == wp.TelegramSendFailed(TF.TIMEOUT_AFTER_SEND.classify())
    assert slow_stream.closed

    # External cancellation during body stream MUST propagate and close stream
    started = asyncio.Event()
    cancel_stream = _ChunkStream(
        [b'{"ok":true,', b'"result":{"message_id":1}}'],
        sleep_between=0.2,
        on_chunk=lambda _: started.set(),
        raise_on_close=httpx.ReadError("close err"),
    )

    async def run_cancel() -> None:
        async with _transport(
            lambda _: httpx.Response(
                200, headers={"content-type": "application/json"}, stream=cancel_stream
            ),
            timeout=2.0,
        ) as tr:
            task = asyncio.create_task(tr.send(_request()))
            await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run_cancel())
    assert cancel_stream.closed


def test_f1_post_pacing_lease_and_expiry_verification_prevents_http_send() -> None:
    now_ref = [NOW]
    lease = Lease(JOB_ID, "worker-a", 1, NOW + timedelta(seconds=10))
    job_expiry = NOW + timedelta(days=1)

    async def run_case(
        *,
        pace_jump: timedelta,
        store_result: tuple[datetime, datetime] | None | Exception,
        expect_error: type[BaseException],
    ) -> None:
        now_ref[0] = NOW
        http_calls = 0

        def handler(_: httpx.Request) -> httpx.Response:
            nonlocal http_calls
            http_calls += 1
            return _ok_resp(777)

        mono = [0.0]

        async def advance_sleep(delay: float) -> None:
            mono[0] += delay
            now_ref[0] += pace_jump

        pacer = LocalTelegramPacer(
            max_messages_per_second=1.0,
            per_chat_min_interval_seconds=1.1,
            monotonic_clock=lambda: mono[0],
            sleep=advance_sleep,
        )
        # Prime pacer so the next send to DEST_ID must wait 1.1s
        await pacer.acquire(DEST_ID)

        store = Mock(spec=Store)
        if isinstance(store_result, Exception):
            store.verify_active_attempt_lease = AsyncMock(side_effect=store_result)
        else:
            store.verify_active_attempt_lease = AsyncMock(return_value=store_result)

        async with _transport(handler, pacer=pacer, clock=lambda: now_ref[0]) as inner:
            guard = LeasedTelegramDeliveryTransport(
                store=store, lease=lease, clock=lambda: now_ref[0], inner=inner
            )
            with pytest.raises(expect_error):
                await guard.send(_request())
        assert http_calls == 0
        store.verify_active_attempt_lease.assert_awaited_once()
        # Verified AFTER pacing advanced the clock!
        await_args = store.verify_active_attempt_lease.await_args
        assert await_args is not None
        assert await_args.kwargs["now"] == NOW + pace_jump

    # 1. Lease expires during pacing
    asyncio.run(
        run_case(
            pace_jump=timedelta(seconds=15),
            store_result=(lease.lease_expires_at, job_expiry),
            expect_error=ports.ConcurrentNotificationUpdateError,
        )
    )
    # 2. Attempt recovered / stolen by another worker during pacing (store returns None)
    asyncio.run(
        run_case(
            pace_jump=timedelta(seconds=2),
            store_result=None,
            expect_error=ports.ConcurrentNotificationUpdateError,
        )
    )
    # 3. Logical 24h job expiry reached during pacing while lease still valid
    asyncio.run(
        run_case(
            pace_jump=timedelta(seconds=5),
            store_result=(NOW + timedelta(seconds=30), NOW + timedelta(seconds=3)),
            expect_error=ports.ConcurrentNotificationUpdateError,
        )
    )
    # 4. DB verification outage after pacing -> zero HTTP sends, DeliveryLeaseVerificationError stored
    now_ref[0] = NOW
    http_calls_outage = 0

    async def run_outage() -> None:
        nonlocal http_calls_outage
        mono = [0.0]

        async def advance_sleep(delay: float) -> None:
            mono[0] += delay
            now_ref[0] += timedelta(seconds=2)

        pacer = LocalTelegramPacer(
            max_messages_per_second=1.0,
            per_chat_min_interval_seconds=1.1,
            monotonic_clock=lambda: mono[0],
            sleep=advance_sleep,
        )
        await pacer.acquire(DEST_ID)
        store = Mock(spec=Store)
        store.verify_active_attempt_lease = AsyncMock(side_effect=OSError("db down"))
        async with _transport(
            lambda _: (exec("raise AssertionError('must not send')"), _ok_resp())[1],
            pacer=pacer,
            clock=lambda: now_ref[0],
        ) as inner:
            guard = LeasedTelegramDeliveryTransport(
                store=store, lease=lease, clock=lambda: now_ref[0], inner=inner
            )
            with pytest.raises(OSError):
                await guard.send(_request())
            assert isinstance(guard.failure, DeliveryLeaseVerificationError)
            assert guard.failure.__context__ is None

    asyncio.run(run_outage())
    assert http_calls_outage == 0


def test_worker_integration_429_extreme_retry_after_and_401_escalation() -> None:
    def _seed_job() -> tuple[Any, Job]:
        store = InMemoryStore()
        intent = v.LogicalNotificationIntent(
            EVENT_ID,
            APPROVED.value,
            APPROVED,
            RECIPIENT_ID,
            TARGET_ID,
            1,
            NOW,
            "corr-w",
        )
        job = Job(JOB_ID, intent, NOW)
        store.by_job_id[JOB_ID] = job
        store.by_source_event_id[EVENT_ID] = job
        return store, job

    class _ApproveRevalidator:
        async def revalidate(
            self, request: wp.RevalidationRequest
        ) -> wp.RevalidationResult:
            return wp.RevalidationApproved(
                request.source_event_id,
                request.recipient_user_id,
                request.target_entity_id,
                request.content_version,
                DEST_ID,
                wp.ModerationContext(APPROVED, "Bosch Drill", is_public_eligible=True),
            )

    def _run_with(
        handler: Callable[[httpx.Request], httpx.Response],
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> wo.ProcessDeliveryResult:
        store, _ = _seed_job()

        async def _inner() -> wo.ProcessDeliveryResult:
            async with _transport(handler, clock=clock) as tr:
                worker = worker_mod.NotificationDeliveryWorkerService(
                    store.session,
                    _ApproveRevalidator(),
                    tr,
                    clock=clock or (lambda: NOW),
                    attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
                )
                return await worker.process_job(JOB_ID)

        return asyncio.run(_inner())

    # 1. Extreme 429 retry_after -> clamped cleanly to BIGINT micros & expires job (no early retry!)
    res_429 = _run_with(
        lambda _: _json_resp(
            {
                "ok": False,
                "error_code": 429,
                "description": "Too Many Requests",
                "parameters": {"retry_after": 10**20},
            },
            status_code=429,
        )
    )
    assert res_429.kind is wo.WorkerOutcomeKind.TERMINAL_FAILURE
    assert res_429.job.terminal_reason_code == "DELIVERY_EXPIRED"
    assert res_429.attempt is not None
    params = mapping.attempt_completion_values(res_429.attempt)
    assert isinstance(params["retry_after_microseconds"], int)
    assert 0 <= params["retry_after_microseconds"] < 2**63

    # 2. Normal 429 retry_after=90 honors max(30s policy, 90s)
    res_429_ok = _run_with(
        lambda _: _json_resp(
            {
                "ok": False,
                "error_code": 429,
                "description": "Too Many Requests",
                "parameters": {"retry_after": 90},
            },
            status_code=429,
        )
    )
    assert res_429_ok.kind is wo.WorkerOutcomeKind.RECOVERABLE_FAILURE_SCHEDULED
    assert res_429_ok.next_attempt_at == NOW + timedelta(seconds=90)

    # 3. 401 -> RECOVERABLE_FAILURE_SCHEDULED with operational escalation
    res_401 = _run_with(lambda _: _json_resp({"ok": False}, status_code=401))
    assert res_401.kind is wo.WorkerOutcomeKind.RECOVERABLE_FAILURE_SCHEDULED
    assert res_401.requires_operational_escalation is True

    # 4. 504 -> UNKNOWN_SCHEDULED (ambiguous); 502 explicit Telegram JSON -> RECOVERABLE_FAILURE_SCHEDULED
    res_504 = _run_with(
        lambda _: _json_resp(
            {"ok": False, "error_code": 504, "description": "Gateway Timeout"},
            status_code=504,
        )
    )
    assert res_504.kind is wo.WorkerOutcomeKind.UNKNOWN_SCHEDULED
    assert res_504.is_ambiguous_retry is True

    res_502 = _run_with(
        lambda _: _json_resp(
            {"ok": False, "error_code": 502, "description": "Bad Gateway"},
            status_code=502,
        )
    )
    assert res_502.kind is wo.WorkerOutcomeKind.RECOVERABLE_FAILURE_SCHEDULED
    assert res_502.is_ambiguous_retry is False

    # 5. 403 blocked -> TERMINAL_FAILURE (0 retries); 200 -> ACKNOWLEDGED storing message_id
    res_403 = _run_with(
        lambda _: _json_resp(
            {
                "ok": False,
                "error_code": 403,
                "description": "Forbidden: bot was blocked by the user",
            },
            status_code=403,
        )
    )
    assert res_403.kind is wo.WorkerOutcomeKind.TERMINAL_FAILURE
    assert res_403.job.terminal_reason_code == "TELEGRAM_BOT_BLOCKED"

    res_200 = _run_with(lambda _: _ok_resp(888123))
    assert res_200.kind is wo.WorkerOutcomeKind.ACKNOWLEDGED
    assert res_200.job.acceptance_evidence is not None
    assert res_200.job.acceptance_evidence.telegram_message_id == v.TelegramMessageId(
        888123
    )

    # 6. Genuine post-expiry Telegram response after valid dispatch is preserved
    clock_now = [NOW]

    def post_expiry_handler(_: httpx.Request) -> httpx.Response:
        clock_now[0] = NOW + timedelta(days=2)
        return _ok_resp(888999)

    res_late = _run_with(post_expiry_handler, clock=lambda: clock_now[0])
    assert res_late.kind is wo.WorkerOutcomeKind.ACKNOWLEDGED
    assert res_late.job.acceptance_evidence is not None
    assert res_late.job.acceptance_evidence.telegram_message_id == v.TelegramMessageId(
        888999
    )


def test_slow_429_body_timeout_preserves_rate_limited_and_shared_pacer() -> None:
    slow_429 = _ChunkStream(
        [b'{"ok":false,', b'"parameters":{"retry_after":60}}'],
        sleep_between=0.08,
    )

    async def run_429_timeout() -> wp.TelegramSendResult:
        async with _transport(
            lambda _: httpx.Response(
                429,
                headers={"content-type": "application/json", "retry-after": "55"},
                stream=slow_429,
            ),
            timeout=0.05,
        ) as tr:
            return await tr.send(_request())

    res = asyncio.run(run_429_timeout())
    assert res == wp.TelegramSendFailed(TF.RATE_LIMITED.classify(timedelta(seconds=55)))
    assert slow_429.closed

    # Shared pacer across two transports paces same chat + cancellation during pacing sends 0 requests
    mono = [0.0]
    sleeps: list[float] = []

    async def record_sleep(delay: float) -> None:
        sleeps.append(delay)
        mono[0] += delay

    shared = LocalTelegramPacer(
        max_messages_per_second=10.0,
        per_chat_min_interval_seconds=1.1,
        monotonic_clock=lambda: mono[0],
        sleep=record_sleep,
    )
    calls = 0

    def count_handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _ok_resp(calls)

    async def run_shared() -> None:
        async with (
            _transport(count_handler, pacer=shared) as t1,
            _transport(count_handler, pacer=shared) as t2,
        ):
            assert t1.pacer is shared and t2.pacer is shared
            await t1.send(_request())
            await t2.send(_request())

    asyncio.run(run_shared())
    assert calls == 2
    assert sleeps == [pytest.approx(1.1)]

    # Cancellation during pacing sends zero HTTP requests
    cancel_calls = 0

    async def hang_sleep(_: float) -> None:
        await asyncio.sleep(10.0)

    cancel_pacer = LocalTelegramPacer(
        max_messages_per_second=1.0,
        per_chat_min_interval_seconds=1.1,
        monotonic_clock=lambda: 0.0,
        sleep=hang_sleep,
    )

    async def run_cancel_pacing() -> None:
        await cancel_pacer.acquire(DEST_ID)
        async with _transport(
            lambda _: (exec("raise AssertionError('must not send')"), _ok_resp())[1],
            pacer=cancel_pacer,
        ) as tr:
            task = asyncio.create_task(tr.send(_request()))
            await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run_cancel_pacing())
    assert cancel_calls == 0


def test_constructor_and_before_dispatch_validation() -> None:
    bad: Any = "bad"
    with pytest.raises(v.NotificationValidationError):
        HttpTelegramDeliveryTransport(bad)
    with pytest.raises(v.NotificationValidationError):
        HttpTelegramDeliveryTransport(_settings(), pacer=bad)
    with pytest.raises(v.NotificationValidationError):
        HttpTelegramDeliveryTransport(_settings(), clock=bad)

    async def run() -> None:
        async with _transport(lambda _: _ok_resp()) as tr:
            with pytest.raises(TypeError):
                await tr.send_guarded(_request(), bad)

    asyncio.run(run())


def test_runner_run_batch_f1_end_to_end_pacing_expiry_and_outage() -> None:
    from notification.delivery.infrastructure.runner import (
        PostgresDeliveryWorkerRunner as Runner,
    )

    now_ref = [NOW]
    lease = Lease(JOB_ID, "worker-a", 1, NOW + timedelta(seconds=10))
    waiting_lease = Lease(
        v.NotificationJobId(uuid4()), "worker-a", 1, NOW + timedelta(seconds=10)
    )
    job_expiry = NOW + timedelta(days=1)

    class _ApproveRevalidator:
        async def revalidate(
            self, request: wp.RevalidationRequest
        ) -> wp.RevalidationResult:
            return wp.RevalidationApproved(
                request.source_event_id,
                request.recipient_user_id,
                request.target_entity_id,
                request.content_version,
                DEST_ID,
                wp.ModerationContext(APPROVED, "Bosch Drill", is_public_eligible=True),
            )

    def _make_store_and_job(
        verify_side_effect: object,
        leases: tuple[Lease, ...],
    ) -> tuple[Mock, object]:
        mem = InMemoryStore()
        intent = v.LogicalNotificationIntent(
            EVENT_ID,
            APPROVED.value,
            APPROVED,
            RECIPIENT_ID,
            TARGET_ID,
            1,
            NOW,
            "corr-r",
        )
        job = Job(JOB_ID, intent, NOW)
        mem.by_job_id[JOB_ID] = job
        mem.by_source_event_id[EVENT_ID] = job
        store = Mock(spec=Store)
        store.claim_due_jobs = AsyncMock(return_value=leases)
        store.release_lease = AsyncMock(return_value=True)
        store.leased_uow_factory = Mock(return_value=mem.session)
        if isinstance(verify_side_effect, Exception):
            store.verify_active_attempt_lease = AsyncMock(
                side_effect=verify_side_effect
            )
        else:
            store.verify_active_attempt_lease = AsyncMock(
                return_value=verify_side_effect
            )
        return store, mem

    async def run_expired_batch() -> None:
        now_ref[0] = NOW
        http_calls = 0

        def handler(_: httpx.Request) -> httpx.Response:
            nonlocal http_calls
            http_calls += 1
            return _ok_resp(1)

        mono = [0.0]

        async def jump_sleep(delay: float) -> None:
            mono[0] += delay
            now_ref[0] += timedelta(seconds=15)

        pacer = LocalTelegramPacer(
            max_messages_per_second=1.0,
            per_chat_min_interval_seconds=1.1,
            monotonic_clock=lambda: mono[0],
            sleep=jump_sleep,
        )
        await pacer.acquire(DEST_ID)
        store, _ = _make_store_and_job((lease.lease_expires_at, job_expiry), (lease,))
        async with _transport(handler, pacer=pacer, clock=lambda: now_ref[0]) as tr:
            runner = Runner(
                store=store,
                revalidator=_ApproveRevalidator(),
                transport=tr,
                worker_id="worker-a",
                clock=lambda: now_ref[0],
                attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
                lease_duration=timedelta(seconds=10),
                attempt_lease_duration=timedelta(seconds=30),
            )
            results = await runner.run_batch(limit=1)
        assert results == ()
        assert http_calls == 0
        store.release_lease.assert_awaited_once_with(lease)

    async def run_outage_batch() -> None:
        now_ref[0] = NOW
        mono = [0.0]

        async def jump_sleep(delay: float) -> None:
            mono[0] += delay
            now_ref[0] += timedelta(seconds=2)

        pacer = LocalTelegramPacer(
            max_messages_per_second=1.0,
            per_chat_min_interval_seconds=1.1,
            monotonic_clock=lambda: mono[0],
            sleep=jump_sleep,
        )
        await pacer.acquire(DEST_ID)
        store, _ = _make_store_and_job(
            OSError("db unreachable"), (lease, waiting_lease)
        )
        async with _transport(
            lambda _: (exec("raise AssertionError('must not send')"), _ok_resp())[1],
            pacer=pacer,
            clock=lambda: now_ref[0],
        ) as tr:
            runner = Runner(
                store=store,
                revalidator=_ApproveRevalidator(),
                transport=tr,
                worker_id="worker-a",
                clock=lambda: now_ref[0],
                attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
                lease_duration=timedelta(seconds=10),
                attempt_lease_duration=timedelta(seconds=30),
            )
            with pytest.raises(DeliveryLeaseVerificationError) as caught:
                await runner.run_batch(limit=2)
        assert caught.value.__context__ is None
        assert [c.args[0] for c in store.release_lease.await_args_list] == [
            lease,
            waiting_lease,
        ]

    asyncio.run(run_expired_batch())
    asyncio.run(run_outage_batch())


def test_oversized_429_and_502_headers_skip_body_read() -> None:
    async def run() -> tuple[wp.TelegramSendResult, wp.TelegramSendResult]:
        stream_429 = _ChunkStream([b"x" * 100])
        stream_502 = _ChunkStream([b"x" * 100])
        resps = iter(
            [
                httpx.Response(
                    429,
                    headers={
                        "content-type": "application/json",
                        "content-length": "999999",
                        "retry-after": "60",
                    },
                    stream=stream_429,
                ),
                httpx.Response(
                    502,
                    headers={
                        "content-type": "application/json",
                        "content-length": "999999",
                    },
                    stream=stream_502,
                ),
            ]
        )
        async with _transport(lambda _: next(resps)) as tr:
            r429 = await tr.send(_request())
            r502 = await tr.send(_request())
        assert stream_429.closed and stream_502.closed
        return r429, r502

    r429, r502 = asyncio.run(run())
    assert r429 == wp.TelegramSendFailed(
        TF.RATE_LIMITED.classify(timedelta(seconds=60))
    )
    assert r502 == wp.TelegramSendFailed(TF.UNCERTAIN_5XX.classify())


def test_p5_sanitized_logging_redacts_secrets_and_payloads() -> None:
    stream = io.StringIO()
    captured_root: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured_root.append(record)

    root = logging.getLogger()
    capture = _Capture()
    root.addHandler(capture)
    try:
        ntf_logging.configure_notification_logging(level=logging.DEBUG, stream=stream)
        mono = [0.0]

        async def advance(delay: float) -> None:
            mono[0] += delay

        pacer = LocalTelegramPacer(
            max_messages_per_second=1.0,
            per_chat_min_interval_seconds=1.1,
            monotonic_clock=lambda: mono[0],
            sleep=advance,
        )

        async def run() -> None:
            await pacer.acquire(DEST_ID)
            responses = iter(
                [
                    _ok_resp(77001),
                    _json_resp(
                        {
                            "ok": False,
                            "error_code": 401,
                            "description": f"Unauthorized secret_body_{BOT_TOKEN}",
                        },
                        status_code=401,
                    ),
                ]
            )
            async with _transport(lambda _: next(responses), pacer=pacer) as tr:
                await tr.send(
                    _request(
                        category=REJECTED,
                        title="SECRET_TITLE_XYZ",
                        reason_text="SECRET_REASON_TEXT_999",
                        correlation_id="corr-log-15b",
                    )
                )
                await tr.send(
                    _request(
                        category=APPROVED,
                        title="SECRET_TITLE_XYZ",
                        correlation_id="corr-log-15b",
                    )
                )

        asyncio.run(run())
    finally:
        root.removeHandler(capture)

    output = stream.getvalue()
    assert "[redacted_log_message]" not in output
    assert "telegram_send_throttled" in output
    assert "telegram_attempt_started" in output
    assert "telegram_acknowledged" in output
    assert "telegram_recoverable_failure" in output
    assert "operational_escalation" in output
    assert "TELEGRAM_BOT_AUTH_FAILED" in output
    assert "correlation_id=corr-log-15b" in output
    for forbidden in (
        BOT_TOKEN,
        f"/bot{BOT_TOKEN}",
        str(DEST_ID.value),
        "SECRET_TITLE_XYZ",
        "SECRET_REASON_TEXT_999",
        "secret_body_",
        "Объявление",
    ):
        assert forbidden not in output
        for rec in captured_root:
            assert forbidden not in rec.getMessage()
            assert forbidden not in str(rec.__dict__)


def test_leased_guard_preserves_plain_async_mock_transport() -> None:
    lease = Lease(JOB_ID, "worker-a", 1, NOW + timedelta(seconds=30))
    store = Mock(spec=Store)
    store.verify_active_attempt_lease = AsyncMock(
        return_value=(NOW + timedelta(seconds=30), NOW + timedelta(days=1))
    )
    mock_transport = AsyncMock()
    expected = wp.TelegramSendAccepted(v.TelegramMessageId(123), NOW)
    mock_transport.send.return_value = expected
    guard = LeasedTelegramDeliveryTransport(
        store=store, lease=lease, clock=lambda: NOW, inner=mock_transport
    )
    assert asyncio.run(guard.send(_request())) == expected
    mock_transport.send.assert_awaited_once()
    mock_transport.send_guarded.assert_not_called()


def test_f7_slow_response_cleanup_preserves_established_evidence() -> None:
    class _HungCloseStream(httpx.AsyncByteStream):
        def __init__(self, body: bytes) -> None:
            self._body = body
            self.close_started = asyncio.Event()
            self.release_close = asyncio.Event()
            self.close_finished = False

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield self._body

        async def aclose(self) -> None:
            self.close_started.set()
            try:
                await self.release_close.wait()
            finally:
                self.close_finished = True

    async def run_case(
        status: int, payload: dict[str, object]
    ) -> wp.TelegramSendResult:
        stream = _HungCloseStream(json.dumps(payload).encode("utf-8"))
        async with _transport(
            lambda _: httpx.Response(
                status, headers={"content-type": "application/json"}, stream=stream
            ),
            timeout=0.05,
        ) as tr:
            res = await tr.send(_request())
        assert stream.close_started.is_set()
        stream.release_close.set()
        await asyncio.sleep(0)
        return res

    r200 = asyncio.run(run_case(200, {"ok": True, "result": {"message_id": 55501}}))
    assert r200 == wp.TelegramSendAccepted(v.TelegramMessageId(55501), NOW)

    r429 = asyncio.run(
        run_case(
            429,
            {
                "ok": False,
                "error_code": 429,
                "description": "Too Many Requests: retry after 600",
                "parameters": {"retry_after": 600},
            },
        )
    )
    assert r429 == wp.TelegramSendFailed(
        TF.RATE_LIMITED.classify(timedelta(seconds=600))
    )

    r403 = asyncio.run(
        run_case(
            403,
            {
                "ok": False,
                "error_code": 403,
                "description": "Forbidden: bot was blocked by the user",
            },
        )
    )
    assert r403 == wp.TelegramSendFailed(TF.BOT_BLOCKED.classify())

    # External cancellation during suspended close after full 200 body still propagates
    async def run_cancel_during_close() -> None:
        stream = _HungCloseStream(
            json.dumps({"ok": True, "result": {"message_id": 55502}}).encode("utf-8")
        )
        async with _transport(
            lambda _: httpx.Response(
                200, headers={"content-type": "application/json"}, stream=stream
            ),
            timeout=1.0,
        ) as tr:
            task = asyncio.create_task(tr.send(_request()))
            await stream.close_started.wait()
            task.cancel()
            await asyncio.sleep(0)
            stream.release_close.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert stream.close_finished

    asyncio.run(run_cancel_during_close())


def test_f8_delayed_lease_verification_preserves_dispatch_spacing() -> None:
    async def run_spacing(
        *,
        dest1: v.TelegramDestinationId,
        dest2: v.TelegramDestinationId,
        verify_delay: float,
        expected_min_gap: float,
    ) -> None:
        mono = [0.0]
        dispatched_at: list[float] = []

        async def fake_sleep(delay: float) -> None:
            mono[0] += delay

        pacer = LocalTelegramPacer(
            max_messages_per_second=10.0,
            per_chat_min_interval_seconds=1.1,
            monotonic_clock=lambda: mono[0],
            sleep=fake_sleep,
        )

        def handler(_: httpx.Request) -> httpx.Response:
            dispatched_at.append(mono[0])
            return _ok_resp(len(dispatched_at))

        lease1 = Lease(JOB_ID, "worker-a", 1, NOW + timedelta(seconds=60))
        job2_id = v.NotificationJobId(uuid4())
        lease2 = Lease(job2_id, "worker-a", 1, NOW + timedelta(seconds=60))
        store = Mock(spec=Store)

        async def slow_verify(
            lease: Lease, attempt_id: v.DeliveryAttemptId, *, now: datetime
        ) -> tuple[datetime, datetime]:
            if lease == lease1:
                mono[0] += verify_delay
            return (NOW + timedelta(seconds=60), NOW + timedelta(days=1))

        store.verify_active_attempt_lease = AsyncMock(side_effect=slow_verify)
        req1 = _request(destination_id=dest1)
        req2 = wp.TelegramSendRequest(
            job_id=job2_id,
            attempt_id=v.DeliveryAttemptId(uuid4()),
            attempt_number=1,
            destination_id=dest2,
            category=APPROVED,
            target_entity_id=TARGET_ID,
            content_version=1,
            correlation_id="corr-f8",
            context=req1.context,
        )
        async with _transport(handler, pacer=pacer) as inner:
            g1 = LeasedTelegramDeliveryTransport(store, lease1, lambda: NOW, inner)
            g2 = LeasedTelegramDeliveryTransport(store, lease2, lambda: NOW, inner)
            await g1.send(req1)
            await g2.send(req2)
        assert len(dispatched_at) == 2
        assert dispatched_at[1] - dispatched_at[0] >= expected_min_gap - 1e-9

    # Same chat: 1.2s DB verify must still preserve 1.1s spacing after actual dispatch
    asyncio.run(
        run_spacing(
            dest1=DEST_ID,
            dest2=DEST_ID,
            verify_delay=1.2,
            expected_min_gap=1.1,
        )
    )
    # Different chats: 0.2s DB verify must still preserve 0.1s global spacing
    asyncio.run(
        run_spacing(
            dest1=DEST_ID,
            dest2=v.TelegramDestinationId(DEST_ID.value + 1),
            verify_delay=0.2,
            expected_min_gap=0.1,
        )
    )

    # Concurrent racing workers: loser re-paces and runs a fresh lease check after sleeping
    async def run_concurrent_race() -> None:
        mono = [0.0]
        dispatched_at: list[float] = []
        both_in_verify = asyncio.Event()
        release_verify = asyncio.Event()
        verify_calls: list[v.NotificationJobId] = []

        async def fake_sleep(delay: float) -> None:
            mono[0] += delay

        pacer = LocalTelegramPacer(
            max_messages_per_second=10.0,
            per_chat_min_interval_seconds=1.1,
            monotonic_clock=lambda: mono[0],
            sleep=fake_sleep,
        )

        def handler(_: httpx.Request) -> httpx.Response:
            dispatched_at.append(mono[0])
            return _ok_resp(len(dispatched_at))

        job2_id = v.NotificationJobId(uuid4())
        lease1 = Lease(JOB_ID, "worker-a", 1, NOW + timedelta(seconds=60))
        lease2 = Lease(job2_id, "worker-b", 1, NOW + timedelta(seconds=60))
        store = Mock(spec=Store)

        async def racing_verify(
            lease: Lease, attempt_id: v.DeliveryAttemptId, *, now: datetime
        ) -> tuple[datetime, datetime]:
            verify_calls.append(lease.job_id)
            if len(verify_calls) <= 2:
                if len(verify_calls) == 2:
                    both_in_verify.set()
                await release_verify.wait()
            return (NOW + timedelta(seconds=60), NOW + timedelta(days=1))

        store.verify_active_attempt_lease = AsyncMock(side_effect=racing_verify)
        req1 = _request(destination_id=DEST_ID)
        req2 = wp.TelegramSendRequest(
            job_id=job2_id,
            attempt_id=v.DeliveryAttemptId(uuid4()),
            attempt_number=1,
            destination_id=DEST_ID,
            category=APPROVED,
            target_entity_id=TARGET_ID,
            content_version=1,
            correlation_id="corr-f8-race",
            context=req1.context,
        )
        async with _transport(handler, pacer=pacer) as inner:
            g1 = LeasedTelegramDeliveryTransport(store, lease1, lambda: NOW, inner)
            g2 = LeasedTelegramDeliveryTransport(store, lease2, lambda: NOW, inner)
            t1 = asyncio.create_task(g1.send(req1))
            t2 = asyncio.create_task(g2.send(req2))
            await both_in_verify.wait()
            mono[0] += 0.5
            release_verify.set()
            await asyncio.gather(t1, t2)
        assert len(dispatched_at) == 2
        assert dispatched_at[1] - dispatched_at[0] >= 1.1 - 1e-9
        # Loser re-verified lease after re-pacing -> 3 total verify calls
        assert len(verify_calls) == 3

    asyncio.run(run_concurrent_race())


def test_f9_httpx_token_protected_before_configure_notification_logging() -> None:
    root = logging.getLogger()
    httpx_log = logging.getLogger("httpx")
    httpcore_log = logging.getLogger("httpcore")
    prev_levels = (root.level, httpx_log.level, httpcore_log.level)
    records: list[logging.LogRecord] = []

    class _Cap(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    cap = _Cap()
    root.addHandler(cap)
    try:
        root.setLevel(logging.INFO)
        httpx_log.setLevel(logging.NOTSET)
        httpcore_log.setLevel(logging.NOTSET)

        async def run() -> None:
            async with _transport(lambda _: _ok_resp(9100)) as tr:
                res = await tr.send(_request())
                assert isinstance(res, wp.TelegramSendAccepted)
                # Even if httpx level is lowered again after construction, send() re-clamps it
                httpx_log.setLevel(logging.INFO)
                res2 = await tr.send(_request())
                assert isinstance(res2, wp.TelegramSendAccepted)

        asyncio.run(run())
    finally:
        root.removeHandler(cap)
        root.setLevel(prev_levels[0])
        httpx_log.setLevel(prev_levels[1])
        httpcore_log.setLevel(prev_levels[2])

    for rec in records:
        assert not rec.name.startswith(("httpx", "httpcore"))
        assert BOT_TOKEN not in rec.getMessage()
        assert f"/bot{BOT_TOKEN}" not in rec.getMessage()


def test_f9_inflight_httpx_level_change_blocks_token_and_preserves_unrelated() -> None:
    root = logging.getLogger()
    httpx_log = logging.getLogger("httpx")
    httpcore_log = logging.getLogger("httpcore")
    prev_levels = (root.level, httpx_log.level, httpcore_log.level)
    direct_records: list[logging.LogRecord] = []
    root_records: list[logging.LogRecord] = []

    class _Cap(logging.Handler):
        def __init__(self, target: list[logging.LogRecord]) -> None:
            super().__init__()
            self._target = target

        def emit(self, record: logging.LogRecord) -> None:
            self._target.append(record)

    direct_cap = _Cap(direct_records)
    root_cap = _Cap(root_records)
    httpx_log.addHandler(direct_cap)
    root.addHandler(root_cap)
    try:
        ntf_logging.configure_notification_logging(
            level=logging.INFO, stream=io.StringIO()
        )
        root.setLevel(logging.INFO)
        in_flight = asyncio.Event()
        resume = asyncio.Event()

        class _SuspendedTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(
                self, request: httpx.Request
            ) -> httpx.Response:
                in_flight.set()
                await resume.wait()
                return _ok_resp(9200)

        async def run() -> None:
            async with HttpTelegramDeliveryTransport(
                _settings(),
                pacer=_fast_pacer(),
                clock=lambda: NOW,
                transport=_SuspendedTransport(),
            ) as tr:
                task = asyncio.create_task(tr.send(_request()))
                await in_flight.wait()
                # Change HTTPX level to INFO while request is suspended in flight
                httpx_log.setLevel(logging.INFO)
                resume.set()
                res = await task
                assert res == wp.TelegramSendAccepted(v.TelegramMessageId(9200), NOW)
                # Unrelated non-token HTTPX diagnostics remain preserved when INFO is set
                httpx_log.info(
                    'HTTP Request: GET https://example.com/health "HTTP/1.1 200 OK"'
                )
            # Filter installation is idempotent across repeated protection calls
            ntf_logging.protect_httpx_logging()
            ntf_logging.protect_httpx_logging()
            token_filters = [
                f
                for f in httpx_log.filters
                if type(f).__name__ == "HttpxTokenDropFilter"
            ]
            assert len(token_filters) == 1

        asyncio.run(run())
    finally:
        httpx_log.removeHandler(direct_cap)
        root.removeHandler(root_cap)
        root.setLevel(prev_levels[0])
        httpx_log.setLevel(prev_levels[1])
        httpcore_log.setLevel(prev_levels[2])

    for bucket in (direct_records, root_records):
        for rec in bucket:
            assert BOT_TOKEN not in rec.getMessage()
            assert f"/bot{BOT_TOKEN}" not in rec.getMessage()
        assert any("https://example.com/health" in rec.getMessage() for rec in bucket)


@pytest.mark.parametrize(
    ("status", "description"),
    [
        (400, "Bad Request: bots can't send messages to bots"),
        (403, "Forbidden: bots can't send messages to bots"),
    ],
)
def test_f10_bot_to_bot_rejection_classified_as_chat_unavailable(
    status: int, description: str
) -> None:
    async def run() -> wp.TelegramSendResult:
        async with _transport(
            lambda _: _json_resp(
                {"ok": False, "error_code": status, "description": description},
                status_code=status,
            )
        ) as tr:
            return await tr.send(_request())

    assert asyncio.run(run()) == wp.TelegramSendFailed(TF.CHAT_UNAVAILABLE.classify())


def test_f11_httpx_filter_blocks_chained_noted_cached_and_failing_exceptions() -> None:
    root = logging.getLogger()
    httpx_log = logging.getLogger("httpx")
    httpcore_log = logging.getLogger("httpcore")
    prev_levels = (root.level, httpx_log.level, httpcore_log.level)
    direct_records: list[logging.LogRecord] = []
    root_records: list[logging.LogRecord] = []

    class _Cap(logging.Handler):
        def __init__(self, target: list[logging.LogRecord]) -> None:
            super().__init__()
            self._target = target

        def emit(self, record: logging.LogRecord) -> None:
            self._target.append(record)

    class _BrokenStrError(Exception):
        def __str__(self) -> str:
            raise ValueError("cannot stringify exception")

    direct_cap = _Cap(direct_records)
    root_cap = _Cap(root_records)
    httpx_log.addHandler(direct_cap)
    root.addHandler(root_cap)
    try:
        ntf_logging.protect_httpx_logging()
        root.setLevel(logging.INFO)
        httpx_log.setLevel(logging.INFO)
        bot_url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
        req = httpx.Request("POST", bot_url)
        resp = httpx.Response(500, request=req)

        # 1. Explicit chained httpx.HTTPStatusError containing bot URL
        try:
            try:
                resp.raise_for_status()
            except httpx.HTTPStatusError as cause:
                raise RuntimeError("outer transport error") from cause
        except RuntimeError:
            httpx_log.exception("chained_cause_case")

        # 2. Implicit context exception containing bot URL
        try:
            try:
                raise httpx.ConnectError(f"failed connecting to {bot_url}")
            except httpx.ConnectError:
                raise RuntimeError("outer context error")  # noqa: B904
        except RuntimeError:
            httpx_log.exception("chained_context_case")

        # 3. Exception note containing bot URL
        try:
            err = RuntimeError("clean error message")
            err.add_note(f"endpoint={bot_url}")
            raise err
        except RuntimeError:
            httpx_log.exception("note_case")

        # 4. Cached exc_text containing bot URL
        cached_rec = httpx_log.makeRecord(
            "httpx", logging.ERROR, __file__, 1, "cached_exc_text_case", (), None
        )
        cached_rec.exc_text = f"Traceback: {bot_url}"
        httpx_log.handle(cached_rec)

        # 5. Exception with failing __str__() must not raise and must fail closed
        try:
            raise _BrokenStrError("hidden")
        except _BrokenStrError:
            httpx_log.exception("broken_str_case")

        # 6. Unrelated diagnostic with benign chained exception & note is preserved
        try:
            try:
                raise OSError("network timeout on example.com")
            except OSError as cause:
                outer = RuntimeError("benign wrapper")
                outer.add_note("endpoint=https://example.com/health")
                raise outer from cause
        except RuntimeError:
            httpx_log.exception("benign_chained_case")
    finally:
        httpx_log.removeHandler(direct_cap)
        root.removeHandler(root_cap)
        root.setLevel(prev_levels[0])
        httpx_log.setLevel(prev_levels[1])
        httpcore_log.setLevel(prev_levels[2])

    for bucket in (direct_records, root_records):
        messages = [rec.getMessage() for rec in bucket]
        assert messages == ["benign_chained_case"]
        for rec in bucket:
            assert BOT_TOKEN not in rec.getMessage()
            assert BOT_TOKEN not in (rec.exc_text or "")
