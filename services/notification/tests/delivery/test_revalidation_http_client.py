"""Contract, transport hardening, and worker integration tests for NTF-19a."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from runpy import run_path
from typing import Any
from uuid import UUID

import httpx
import pytest

from notification.delivery.application import worker as worker_mod
from notification.delivery.application import worker_outcomes as wo
from notification.delivery.application import worker_ports as wp
from notification.delivery.domain import values as v
from notification.delivery.domain.classification import RevalidationFailure as RF
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.infrastructure.revalidation_client import (
    HttpMarketplaceRevalidationClient,
)
from notification.delivery.infrastructure.revalidation_settings import (
    NOTIFICATION_MARKETPLACE_BASE_URL_VAR as URL_VAR,
)
from notification.delivery.infrastructure.revalidation_settings import (
    NOTIFICATION_MARKETPLACE_SERVICE_TOKEN_VAR as TOKEN_VAR,
)
from notification.delivery.infrastructure.revalidation_settings import (
    NOTIFICATION_MARKETPLACE_TIMEOUT_VAR as TIMEOUT_VAR,
)
from notification.delivery.infrastructure.revalidation_settings import (
    NotificationMarketplaceClientSettings,
)

Store = run_path(str(Path(__file__).with_name("in_memory.py")))["Store"]
FakeTelegramTransport = run_path(str(Path(__file__).with_name("fakes.py")))[
    "FakeTelegramTransport"
]

NOW = datetime(2026, 12, 22, 15, 0, 0, tzinfo=UTC)
JOB_ID = v.NotificationJobId(UUID(int=101))
EVENT_ID = v.SourceEventId(UUID("12345678-abcd-4ef0-8123-abcdef012345"))
RECIPIENT_ID = v.RecipientUserId(UUID("22345678-abcd-4ef0-8123-abcdef012345"))
TARGET_ID = v.TargetEntityId(UUID("32345678-abcd-4ef0-8123-abcdef012345"))
ATT_ID = v.DeliveryAttemptId(UUID(int=105))
MSG_ID = v.TelegramMessageId(99001)
APPROVED = v.NotificationCategory.LISTING_MODERATION_APPROVED
REJECTED = v.NotificationCategory.LISTING_MODERATION_REJECTED
BASE_URL = "http://127.0.0.1:8000"
TOKEN = "ntf-secret-token-xyz"
ENV = {URL_VAR: BASE_URL, TOKEN_VAR: TOKEN}
ROUTE = "/api/v1/internal/notifications/revalidate"


def _req(
    category: v.NotificationCategory = APPROVED,
    *,
    version: int = 1,
    correlation_id: str | None = "corr-19a",
) -> wp.RevalidationRequest:
    return wp.RevalidationRequest(
        EVENT_ID, category, RECIPIENT_ID, TARGET_ID, version, correlation_id
    )


def _approved_payload(
    *,
    is_public_eligible: bool = True,
    title: str = "Bosch Hammer Drill",
    telegram_user_id: int = 777001,
) -> dict[str, object]:
    return {
        "event_id": str(EVENT_ID.value),
        "notification_category": APPROVED.value,
        "recipient_user_id": str(RECIPIENT_ID.value),
        "target_entity_id": str(TARGET_ID.value),
        "content_version": 1,
        "deliverable": True,
        "reason_code": None,
        "telegram_user_id": telegram_user_id,
        "context": {
            "listing_title": title,
            "is_public_eligible": is_public_eligible,
        },
    }


def _rejected_payload(
    *,
    code: str = "INCOMPLETE_OR_UNCLEAR",
    text: str = "Уточните комплектацию",
    title: str = "Submitted Drill",
) -> dict[str, object]:
    return {
        "event_id": str(EVENT_ID.value),
        "notification_category": REJECTED.value,
        "recipient_user_id": str(RECIPIENT_ID.value),
        "target_entity_id": str(TARGET_ID.value),
        "content_version": 1,
        "deliverable": True,
        "reason_code": None,
        "telegram_user_id": 777002,
        "context": {
            "listing_title": title,
            "rejection_reason_code": code,
            "rejection_reason_text": text,
        },
    }


def _denied_payload(
    reason_code: str = "LISTING_DELETED",
    *,
    category: v.NotificationCategory = APPROVED,
) -> dict[str, object]:
    return {
        "event_id": str(EVENT_ID.value),
        "notification_category": category.value,
        "recipient_user_id": str(RECIPIENT_ID.value),
        "target_entity_id": str(TARGET_ID.value),
        "content_version": 1,
        "deliverable": False,
        "reason_code": reason_code,
        "telegram_user_id": None,
        "context": None,
    }


def _json_response(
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
    return httpx.Response(status_code, content=raw, headers=hdrs)


class _TrackedStream(httpx.AsyncByteStream):
    def __init__(
        self,
        chunks: list[bytes],
        *,
        delay: float = 0.0,
        gate: asyncio.Event | None = None,
        started: asyncio.Event | None = None,
        close_error: BaseException | None = None,
        close_gate: asyncio.Event | None = None,
        close_started: asyncio.Event | None = None,
        delay_cancel_seconds: float = 0.0,
    ) -> None:
        self._chunks = chunks
        self._delay = delay
        self._gate = gate
        self._started = started
        self._close_error = close_error
        self._close_gate = close_gate
        self._close_started = close_started
        self._delay_cancel_seconds = delay_cancel_seconds
        self.consumed = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            if self._started is not None:
                self._started.set()
            if self._gate is not None:
                await self._gate.wait()
            if self._delay > 0:
                await asyncio.sleep(self._delay)
            self.consumed += 1
            yield chunk

    async def aclose(self) -> None:
        if self._close_started is not None:
            self._close_started.set()
        if self._close_gate is not None:
            try:
                await self._close_gate.wait()
            except asyncio.CancelledError:
                if self._delay_cancel_seconds > 0:
                    await asyncio.sleep(self._delay_cancel_seconds)
                raise
        self.closed = True
        if self._close_error is not None:
            raise self._close_error


def _client(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    timeout: float = 5.0,
    now: datetime = NOW,
) -> HttpMarketplaceRevalidationClient:
    settings = NotificationMarketplaceClientSettings(BASE_URL, TOKEN, timeout)
    return HttpMarketplaceRevalidationClient(
        settings,
        clock=lambda: now,
        transport=httpx.MockTransport(handler),
    )


def test_settings_validation_hardening_and_redaction() -> None:
    s = NotificationMarketplaceClientSettings.from_env(
        {URL_VAR: "https://marketplace.internal:8443/", TOKEN_VAR: TOKEN}
    )
    assert s.base_url == "https://marketplace.internal:8443"
    assert s.service_token == TOKEN
    assert s.timeout_seconds == 5.0
    assert TOKEN not in repr(s)
    assert "marketplace.internal" not in repr(s)

    s_v6 = NotificationMarketplaceClientSettings.from_env(
        {URL_VAR: "http://[::1]:8000", TOKEN_VAR: TOKEN, TIMEOUT_VAR: "12.5"}
    )
    assert s_v6.base_url == "http://[::1]:8000"
    assert s_v6.timeout_seconds == 12.5
    assert (
        NotificationMarketplaceClientSettings("http://127.0.0.1:80", TOKEN).base_url
        == "http://127.0.0.1:80"
    )
    assert (
        NotificationMarketplaceClientSettings(
            "https://marketplace.internal:443/", TOKEN
        ).base_url
        == "https://marketplace.internal:443"
    )
    # Valid IDNA A-label hostname is accepted cleanly.
    assert (
        NotificationMarketplaceClientSettings(
            "https://xn--bcher-kva.example", TOKEN
        ).base_url
        == "https://xn--bcher-kva.example"
    )

    for bad_url in (
        None,
        "",
        " ",
        "ftp://127.0.0.1:8000",
        "http://user:pass@127.0.0.1:8000",
        "http://127.0.0.1:8000/api",
        "http://127.0.0.1:8000//",
        "http://127.0.0.1:8000?a=1",
        "http://127.0.0.1:8000#frag",
        "http://127.0.0.1:0",
        "http://127.0.0.1:65536",
        "http://127.0.0.1:",
        "http://a|b:8000",
        "http://xn--:8000",
        "https://xn--x",
        "https://xn--a",
        "https://xn--x.example",
        "https://a.xn--x",
        "https://a.xn--a.example",
        "http://local%20host:8000",
        "http://127.0.0.1:8000\n",
    ):
        env = ENV.copy()
        if bad_url is None:
            del env[URL_VAR]
        else:
            env[URL_VAR] = bad_url
        with pytest.raises(ValueError) as exc:
            NotificationMarketplaceClientSettings.from_env(env)
        assert exc.value.args == (URL_VAR,)

    for bad_tok in (None, "", " ", "a b", "tok\n", "a\x7f", "töken"):
        env = ENV.copy()
        if bad_tok is None:
            del env[TOKEN_VAR]
        else:
            env[TOKEN_VAR] = bad_tok
        with pytest.raises(ValueError) as exc:
            NotificationMarketplaceClientSettings.from_env(env)
        assert exc.value.args == (TOKEN_VAR,)

    for bad_to in ("", "0", "-1", "60.1", "nan", "inf", "abc", "1" + "0" * 400):
        with pytest.raises(ValueError) as exc:
            NotificationMarketplaceClientSettings.from_env(ENV | {TIMEOUT_VAR: bad_to})
        assert exc.value.args == (TIMEOUT_VAR,)

    for bad_direct_timeout in (True, False, 10**400, -(10**400)):
        with pytest.raises(ValueError) as exc_direct:
            NotificationMarketplaceClientSettings(BASE_URL, TOKEN, bad_direct_timeout)
        assert exc_direct.value.args == (TIMEOUT_VAR,)


def test_request_wire_contract_proxy_isolation_and_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://192.0.2.10:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://192.0.2.10:3128")
    monkeypatch.setenv("ALL_PROXY", "http://192.0.2.10:3128")
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return _json_response(_approved_payload(is_public_eligible=False))

    async def scenario() -> None:
        async with _client(handler) as client:
            assert client._client._trust_env is False
            res = await client.revalidate(_req(APPROVED, correlation_id=None))
            assert isinstance(res, wp.RevalidationApproved)
            assert res.destination_id == v.TelegramDestinationId(777001)
            assert res.context.is_public_eligible is False
            assert res.context.listing_title == "Bosch Hammer Drill"

        with pytest.raises(RuntimeError, match="closed"):
            await client.revalidate(_req())

    asyncio.run(scenario())
    assert len(seen) == 1
    sent = seen[0]
    assert sent.method == "POST"
    assert sent.url == httpx.URL(f"{BASE_URL}{ROUTE}")
    assert sent.headers["authorization"] == f"Bearer {TOKEN}"
    assert sent.headers["accept"] == "application/json"
    assert sent.headers["accept-encoding"] == "identity"
    assert sent.headers["content-type"] == "application/json"
    UUID(sent.headers["x-correlation-id"])
    assert not any(k.lower().startswith("x-actor-telegram-") for k in sent.headers)
    assert json.loads(sent.content) == {
        "event_id": str(EVENT_ID.value),
        "notification_category": APPROVED.value,
        "recipient_user_id": str(RECIPIENT_ID.value),
        "target_entity_id": str(TARGET_ID.value),
        "content_version": 1,
    }


def test_streaming_bounds_compression_redirects_timeouts_and_cancellation() -> None:
    async def scenario() -> None:
        # 1. Incremental 65,536-byte limit stops consuming chunks immediately.
        big_stream = _TrackedStream([b"x" * 20_000 for _ in range(8)])
        async with _client(
            lambda _r: httpx.Response(
                200,
                headers={"content-type": "application/json"},
                stream=big_stream,
            )
        ) as c:
            res = await c.revalidate(_req())
        assert res == wp.RevalidationUnavailable(RF.INVALID_RESPONSE.classify())
        assert big_stream.consumed == 4
        assert big_stream.closed

        # 2. Oversized Content-Length rejects without reading any chunk.
        pre_stream = _TrackedStream([b"{}"])
        async with _client(
            lambda _r: httpx.Response(
                200,
                headers={
                    "content-type": "application/json",
                    "content-length": "70000",
                },
                stream=pre_stream,
            )
        ) as c:
            res_cl = await c.revalidate(_req())
        assert res_cl == wp.RevalidationUnavailable(RF.INVALID_RESPONSE.classify())
        assert pre_stream.consumed == 0
        assert pre_stream.closed

        # 3. Unexpected Content-Encoding rejected without reading body.
        enc_stream = _TrackedStream([b"{}"])
        async with _client(
            lambda _r: httpx.Response(
                200,
                headers={
                    "content-type": "application/json",
                    "content-encoding": "gzip",
                },
                stream=enc_stream,
            )
        ) as c:
            res_enc = await c.revalidate(_req())
        assert res_enc == wp.RevalidationUnavailable(RF.INVALID_RESPONSE.classify())
        assert enc_stream.consumed == 0
        assert enc_stream.closed

        # 4. Redirect never followed and Location discarded; exactly 1 HTTP request.
        calls = 0

        def redirect_handler(_r: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(302, headers={"location": "http://192.0.2.99/steal"})

        async with _client(redirect_handler) as c:
            res_302 = await c.revalidate(_req())
        assert res_302 == wp.RevalidationUnavailable(RF.INVALID_RESPONSE.classify())
        assert calls == 1

        # 5. Slow-streaming response exceeding overall asyncio.timeout -> TIMEOUT.
        slow_stream = _TrackedStream([b"a" * 10 for _ in range(10)], delay=0.05)
        async with _client(
            lambda _r: httpx.Response(
                200,
                headers={"content-type": "application/json"},
                stream=slow_stream,
            ),
            timeout=0.08,
        ) as c:
            res_slow = await c.revalidate(_req())
        assert res_slow == wp.RevalidationUnavailable(RF.TIMEOUT.classify())
        assert slow_stream.closed
        assert slow_stream.consumed < 10

        # 6. External CancelledError propagates cleanly and closes stream.
        started = asyncio.Event()
        gate = asyncio.Event()
        cancel_stream = _TrackedStream([b"{}"], started=started, gate=gate)
        async with _client(
            lambda _r: httpx.Response(
                200,
                headers={"content-type": "application/json"},
                stream=cancel_stream,
            ),
            timeout=5.0,
        ) as c:
            task = asyncio.create_task(c.revalidate(_req()))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert cancel_stream.closed

        # 7. F7: Response aclose() ReadError never masks cancel, timeout, or 401/403.
        started2 = asyncio.Event()
        gate2 = asyncio.Event()
        cancel_err_stream = _TrackedStream(
            [b"{}"],
            started=started2,
            gate=gate2,
            close_error=httpx.ReadError("close boom"),
        )
        async with _client(
            lambda _r: httpx.Response(
                200,
                headers={"content-type": "application/json"},
                stream=cancel_err_stream,
            ),
            timeout=5.0,
        ) as c:
            task2 = asyncio.create_task(c.revalidate(_req()))
            await started2.wait()
            task2.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task2
        assert cancel_err_stream.closed

        slow_err_stream = _TrackedStream(
            [b"a" * 10 for _ in range(10)],
            delay=0.05,
            close_error=httpx.ReadError("close boom"),
        )
        async with _client(
            lambda _r: httpx.Response(
                200,
                headers={"content-type": "application/json"},
                stream=slow_err_stream,
            ),
            timeout=0.08,
        ) as c:
            res_slow_err = await c.revalidate(_req())
        assert res_slow_err == wp.RevalidationUnavailable(RF.TIMEOUT.classify())
        assert slow_err_stream.closed

        for auth_status in (401, 403):
            auth_err_stream = _TrackedStream(
                [b"{}"], close_error=httpx.ReadError("close boom")
            )
            async with _client(
                lambda _r, s=auth_status, st=auth_err_stream: httpx.Response(
                    s, stream=st
                )
            ) as c:
                res_auth = await c.revalidate(_req())
            assert res_auth == wp.RevalidationUnavailable(
                RF.SERVICE_AUTH_FAILED.classify()
            )
            assert auth_err_stream.closed

        # 8. F7 & F10: Hung or uncooperative aclose() is strictly bounded, never swallows
        # caller cancellation, and self-cancelling aclose() preserves 401/403.
        hung_close_gate = asyncio.Event()
        hung_stream = _TrackedStream(
            [b"{}"], close_gate=hung_close_gate, delay_cancel_seconds=10.0
        )
        async with _client(
            lambda _r: httpx.Response(401, stream=hung_stream), timeout=0.05
        ) as c:
            async with asyncio.timeout(0.35):
                res_hung = await c.revalidate(_req())
        assert res_hung == wp.RevalidationUnavailable(RF.SERVICE_AUTH_FAILED.classify())

        # F10: External cancellation during uncooperative cleanup wait propagates cleanly.
        close_started = asyncio.Event()
        close_gate = asyncio.Event()
        uncoop_stream = _TrackedStream(
            [b"{}"],
            close_started=close_started,
            close_gate=close_gate,
            delay_cancel_seconds=10.0,
        )
        async with _client(
            lambda _r: httpx.Response(401, stream=uncoop_stream), timeout=0.05
        ) as c:
            task_u = asyncio.create_task(c.revalidate(_req()))
            await close_started.wait()
            await asyncio.sleep(0.01)
            task_u.cancel()
            async with asyncio.timeout(0.35):
                with pytest.raises(asyncio.CancelledError):
                    await task_u

        # F10: Self-cancelling aclose() does NOT mask established 401/403.
        for status in (401, 403):
            self_cancel_stream = _TrackedStream(
                [b"{}"], close_error=asyncio.CancelledError()
            )
            async with _client(
                lambda _r, s=status, st=self_cancel_stream: httpx.Response(s, stream=st)
            ) as c:
                res_sc = await c.revalidate(_req())
            assert res_sc == wp.RevalidationUnavailable(
                RF.SERVICE_AUTH_FAILED.classify()
            )
            assert self_cancel_stream.closed

        # F11: Cancellation during automatic aiter_raw() closure after final chunk
        # still finishes closing the underlying stream and propagates CancelledError.
        valid_bytes = json.dumps(_approved_payload()).encode("utf-8")
        auto_started = asyncio.Event()
        auto_gate = asyncio.Event()
        auto_stream = _TrackedStream(
            [valid_bytes[:30], valid_bytes[30:]],
            close_started=auto_started,
            close_gate=auto_gate,
        )
        async with _client(
            lambda _r: httpx.Response(
                200, headers={"content-type": "application/json"}, stream=auto_stream
            ),
            timeout=5.0,
        ) as c:
            task_auto = asyncio.create_task(c.revalidate(_req()))
            await auto_started.wait()
            task_auto.cancel()
            await asyncio.sleep(0)
            assert not auto_stream.closed
            auto_gate.set()
            with pytest.raises(asyncio.CancelledError):
                await task_auto
        assert auto_stream.closed

    asyncio.run(scenario())


def test_strict_f2_denial_and_f4_context_validation() -> None:
    async def check(
        payload: object,
        category: v.NotificationCategory = APPROVED,
        *,
        raw: bytes | None = None,
        content_type: str = "application/json",
    ) -> wp.RevalidationResult:
        body = raw if raw is not None else json.dumps(payload).encode("utf-8")
        async with _client(
            lambda _r: httpx.Response(
                200, content=body, headers={"content-type": content_type}
            )
        ) as c:
            return await c.revalidate(_req(category))

    async def scenario() -> None:
        # All 6 Marketplace v1 rejection codes succeed and normalize trimmed text.
        for code in (
            "INCOMPLETE_OR_UNCLEAR",
            "PROHIBITED_ITEM",
            "MISLEADING_OR_DUPLICATE",
            "INVALID_PRICE_OR_LOCATION",
            "POLICY_VIOLATION",
            "OTHER",
        ):
            r = await check(
                _rejected_payload(
                    code=code, title="  Drill  ", text="  Valid reason  "
                ),
                REJECTED,
            )
            assert isinstance(r, wp.RevalidationApproved)
            assert r.context.listing_title == "Drill"
            assert r.context.rejection_reason_code == code
            assert r.context.rejection_reason_text == "Valid reason"

        # Valid permanent denial succeeds.
        d = await check(_denied_payload("LEGAL_RECORDS_REQUIRED"))
        assert d == wp.RevalidationDenied("LEGAL_RECORDS_REQUIRED")

        # F2: Malformed permanent denials & approvals NEVER become RevalidationDenied.
        invalid_cases: list[tuple[object, v.NotificationCategory]] = [
            (_denied_payload() | {"content_version": True}, APPROVED),
            (_denied_payload() | {"content_version": 1.0}, APPROVED),
            (_denied_payload() | {"content_version": "1"}, APPROVED),
            (_denied_payload() | {"content_version": 2}, APPROVED),
            (_denied_payload() | {"event_id": str(UUID(int=999))}, APPROVED),
            (_denied_payload() | {"event_id": str(EVENT_ID.value).upper()}, APPROVED),
            (_denied_payload() | {"event_id": EVENT_ID.value.hex}, APPROVED),
            (_denied_payload() | {"notification_category": REJECTED.value}, APPROVED),
            (_denied_payload() | {"recipient_user_id": str(UUID(int=999))}, APPROVED),
            (_denied_payload() | {"target_entity_id": str(UUID(int=999))}, APPROVED),
            (_denied_payload() | {"deliverable": 0}, APPROVED),
            (_denied_payload() | {"reason_code": None}, APPROVED),
            (_denied_payload() | {"reason_code": "bad reason!"}, APPROVED),
            (_denied_payload() | {"telegram_user_id": 777001}, APPROVED),
            (
                _denied_payload()
                | {"context": {"listing_title": "Drill", "is_public_eligible": True}},
                APPROVED,
            ),
            (_approved_payload() | {"content_version": True}, APPROVED),
            (_approved_payload() | {"content_version": 1.0}, APPROVED),
            (_approved_payload() | {"deliverable": 1}, APPROVED),
            (_approved_payload() | {"reason_code": "EXTRA"}, APPROVED),
            (_approved_payload() | {"telegram_user_id": True}, APPROVED),
            (_approved_payload() | {"telegram_user_id": 0}, APPROVED),
            (_approved_payload() | {"telegram_user_id": 2**63}, APPROVED),
            (_approved_payload() | {"extra": 1}, APPROVED),
            # F4 context invariants:
            (
                _approved_payload()
                | {
                    "context": {
                        "listing_title": "Drill",
                        "is_public_eligible": True,
                        "rejection_reason_code": None,
                    }
                },
                APPROVED,
            ),
            (_approved_payload(title="ab"), APPROVED),
            (_approved_payload(title="x" * 121), APPROVED),
            (_approved_payload(title="Line1\nLine2"), APPROVED),
            (_approved_payload(title="Bad\ud800Surrogate"), APPROVED),
            (
                _approved_payload()
                | {
                    "context": {"listing_title": "Valid Drill", "is_public_eligible": 1}
                },
                APPROVED,
            ),
            (_rejected_payload(code="BOGUS"), REJECTED),
            (_rejected_payload(text="ab"), REJECTED),
            (_rejected_payload(text="x" * 501), REJECTED),
            (_rejected_payload(text="Line1\nLine2"), REJECTED),
            (
                _rejected_payload()
                | {
                    "context": {
                        "listing_title": "Drill",
                        "is_public_eligible": None,
                        "rejection_reason_code": "OTHER",
                        "rejection_reason_text": "Valid reason",
                    }
                },
                REJECTED,
            ),
        ]
        for payload, cat in invalid_cases:
            res = await check(payload, cat)
            assert res == wp.RevalidationUnavailable(RF.INVALID_RESPONSE.classify()), (
                payload
            )

        # Raw JSON / Content-Type defects -> INVALID_RESPONSE.
        dup_raw = (
            json.dumps(_denied_payload())[:-1] + ', "deliverable": false}'
        ).encode()
        big_int_raw = (
            json.dumps(_denied_payload()).replace(
                '"content_version": 1', '"content_version": ' + "9" * 5000
            )
        ).encode()
        nan_raw = (
            json.dumps(_denied_payload()).replace(
                '"content_version": 1', '"content_version": NaN'
            )
        ).encode()
        for raw, ct in (
            (b"", "application/json"),
            (b"null", "application/json"),
            (b"[]", "application/json"),
            (b"\xff\xfe", "application/json"),
            (dup_raw, "application/json"),
            (big_int_raw, "application/json"),
            (nan_raw, "application/json"),
            (json.dumps(_approved_payload()).encode(), "text/plain"),
        ):
            res = await check(None, raw=raw, content_type=ct)
            assert res == wp.RevalidationUnavailable(RF.INVALID_RESPONSE.classify())

    asyncio.run(scenario())


def test_status_codes_transport_errors_and_f5_retry_after_parsing() -> None:
    async def scenario() -> None:
        # Transport exceptions.
        for exc, expected in (
            (httpx.ReadTimeout("slow"), RF.TIMEOUT),
            (httpx.ConnectTimeout("slow"), RF.TIMEOUT),
            (httpx.ConnectError("refused"), RF.CONNECT_FAILED),
            (httpx.RemoteProtocolError("bad"), RF.INVALID_RESPONSE),
        ):

            def fail(_r: httpx.Request, e: Exception = exc) -> httpx.Response:
                raise e

            async with _client(fail) as c:
                assert await c.revalidate(_req()) == wp.RevalidationUnavailable(
                    expected.classify()
                )

        # HTTP status codes.
        for status, expected in (
            (401, RF.SERVICE_AUTH_FAILED),
            (403, RF.SERVICE_AUTH_FAILED),
            (500, RF.HTTP_5XX),
            (502, RF.HTTP_5XX),
            (503, RF.HTTP_5XX),
            (504, RF.HTTP_5XX),
            (400, RF.INVALID_RESPONSE),
            (404, RF.INVALID_RESPONSE),
            (405, RF.INVALID_RESPONSE),
            (422, RF.INVALID_RESPONSE),
            (204, RF.INVALID_RESPONSE),
        ):
            async with _client(lambda _r, s=status: httpx.Response(s)) as c:
                assert await c.revalidate(_req()) == wp.RevalidationUnavailable(
                    expected.classify()
                )

        # F5 & F9: Retry-After valid (all 3 RFC 9110 HTTP-date formats, leading zeros,
        # consistent equivalent durations) & malformed cases on 429.
        ten_years_plus = timedelta(days=3653)
        retry_cases: list[tuple[list[tuple[str, str]], timedelta | None]] = [
            ([("retry-after", "120")], timedelta(seconds=120)),
            ([("retry-after", "0000000000000120")], timedelta(seconds=120)),
            ([("retry-after", "0000000000000000")], timedelta(0)),
            ([("retry-after", "0")], timedelta(0)),
            (
                [("retry-after", "Tue, 22 Dec 2026 15:02:30 GMT")],
                timedelta(seconds=150),
            ),
            (
                [("retry-after", "Tuesday, 22-Dec-26 15:02:30 GMT")],
                timedelta(seconds=150),
            ),
            (
                [("retry-after", "Tue Dec 22 15:02:30 2026")],
                timedelta(seconds=150),
            ),
            (
                [("retry-after", "Wed Dec  2 15:02:30 2026")],
                timedelta(0),
            ),
            ([("retry-after", "Tue, 22 Dec 2026 14:00:00 GMT")], timedelta(0)),
            # F13: RFC 850 exact 50-year full-timestamp pivot boundary (NOW = 2026-12-22 15:00:00).
            (
                [("retry-after", "Tuesday, 22-Dec-76 15:00:00 GMT")],
                datetime(2076, 12, 22, 15, 0, 0, tzinfo=UTC) - NOW,
            ),
            (
                [("retry-after", "Wednesday, 22-Dec-76 15:00:01 GMT")],
                timedelta(0),
            ),
            (
                [("retry-after", "Tuesday, 22-Dec-76 15:00:01 GMT")],
                None,
            ),
            # RFC 9110 50-year pivot: 2-digit year 99 in 2026 -> 1999 (past -> 0s).
            ([("retry-after", "Wed, 22-Dec-99 15:00:00 GMT")], None),
            ([("retry-after", "Wednesday, 22-Dec-99 15:00:00 GMT")], timedelta(0)),
            # Consistent equivalent durations across integer & HTTP-date (> 10 years, no arbitrary cap).
            (
                [("retry-after", str(int(ten_years_plus.total_seconds())))],
                ten_years_plus,
            ),
            (
                [("retry-after", "Mon, 22 Dec 2036 15:00:00 GMT")],
                ten_years_plus,
            ),
            ([], None),
            ([("retry-after", "9" * 5000)], None),
            ([("retry-after", "999999999999999")], None),
            ([("retry-after", "-10")], None),
            ([("retry-after", "10"), ("retry-after", "20")], None),
            ([("retry-after", "Tue, 32 Dec 2026 15:00:00 GMT")], None),
            ([("retry-after", "Tue, 22 Dec 2026 15:00:00")], None),
            ([("retry-after", "Tue, 22 Dec 2026 15:00:00 +0200")], None),
            ([("retry-after", "Tue, 22 Dec 2026 15:00:00 EST")], None),
            ([("retry-after", "Tue, 22 Dec 2026 15:00:00 GMT extra")], None),
            ([("retry-after", "Mon, 22 Dec 2026 15:00:00 GMT")], None),
            ([("retry-after", "garbage")], None),
        ]
        for hdrs, expected_delta in retry_cases:
            async with _client(lambda _r, h=hdrs: httpx.Response(429, headers=h)) as c:
                res = await c.revalidate(_req())
            assert res == wp.RevalidationUnavailable(
                RF.RATE_LIMITED.classify(expected_delta)
            ), hdrs

        # F14: Cross-century exact 50-year RFC 850 boundary (2076-12-22 -> 2126-12-22).
        now_2076 = datetime(2076, 12, 22, 15, 0, 0, tzinfo=UTC)
        async with _client(
            lambda _r: httpx.Response(
                429, headers={"retry-after": "Sunday, 22-Dec-26 15:00:00 GMT"}
            ),
            now=now_2076,
        ) as c:
            res_2126 = await c.revalidate(_req())
        assert res_2126 == wp.RevalidationUnavailable(
            RF.RATE_LIMITED.classify(
                datetime(2126, 12, 22, 15, 0, 0, tzinfo=UTC) - now_2076
            )
        )

    asyncio.run(scenario())


def test_f6_worker_end_to_end_outcomes_with_http_revalidation_client() -> None:
    def make_worker(
        client: HttpMarketplaceRevalidationClient,
        *,
        category: v.NotificationCategory = APPROVED,
    ) -> tuple[Any, Any, worker_mod.NotificationDeliveryWorkerService]:
        intent = v.LogicalNotificationIntent(
            EVENT_ID,
            category.value,
            category,
            RECIPIENT_ID,
            TARGET_ID,
            1,
            NOW,
            correlation_id="corr-worker",
        )
        job = Job(JOB_ID, intent, NOW)
        store = Store()
        store.by_job_id[job.job_id] = job
        store.by_source_event_id[intent.source_event_id] = job

        async def ok_send(_req: wp.TelegramSendRequest) -> wp.TelegramSendResult:
            return wp.TelegramSendAccepted(MSG_ID, NOW)

        transport = FakeTelegramTransport(ok_send)
        svc = worker_mod.NotificationDeliveryWorkerService(
            uow_factory=store.session,
            revalidator=client,
            transport=transport,
            clock=lambda: NOW,
            attempt_id_factory=lambda: ATT_ID,
        )
        return store, transport, svc

    async def scenario() -> None:
        # 1. Valid approval (is_public_eligible=False) -> exactly one authorized send.
        async with _client(
            lambda _r: _json_response(_approved_payload(is_public_eligible=False))
        ) as c:
            _, transport, svc = make_worker(c, category=APPROVED)
            res = await svc.process_job(JOB_ID)
        assert res.kind is wo.WorkerOutcomeKind.ACKNOWLEDGED
        assert len(transport.requests) == 1
        assert transport.requests[0].context.is_public_eligible is False

        # 2. Valid rejection -> exactly one authorized send.
        async with _client(lambda _r: _json_response(_rejected_payload())) as c:
            _, transport, svc = make_worker(c, category=REJECTED)
            res = await svc.process_job(JOB_ID)
        assert res.kind is wo.WorkerOutcomeKind.ACKNOWLEDGED
        assert len(transport.requests) == 1
        assert (
            transport.requests[0].context.rejection_reason_code
            == "INCOMPLETE_OR_UNCLEAR"
        )

        # 3. Valid denial -> terminal SUPPRESSED, zero sends, zero attempts.
        async with _client(
            lambda _r: _json_response(_denied_payload("LISTING_DELETED"))
        ) as c:
            _, transport, svc = make_worker(c)
            res = await svc.process_job(JOB_ID)
        assert res.kind is wo.WorkerOutcomeKind.SUPPRESSED
        assert res.job.status is v.DeliveryOutcome.SUPPRESSED
        assert len(transport.requests) == 0 and len(res.job.attempts) == 0

        # 4. Mismatched denial -> deferral, zero sends, zero attempts.
        async with _client(
            lambda _r: _json_response(_denied_payload() | {"content_version": 2})
        ) as c:
            _, transport, svc = make_worker(c)
            res = await svc.process_job(JOB_ID)
        assert res.kind is wo.WorkerOutcomeKind.DEFERRED
        assert res.revalidation_failure_code == "REVALIDATION_INVALID_RESPONSE"
        assert len(transport.requests) == 0 and len(res.job.attempts) == 0

        # 5. Invalid destination/context -> deferral, zero sends, zero attempts.
        for bad in (
            _approved_payload(telegram_user_id=0),
            _approved_payload(title="x"),
        ):
            async with _client(lambda _r, b=bad: _json_response(b)) as c:
                _, transport, svc = make_worker(c)
                res = await svc.process_job(JOB_ID)
            assert res.kind is wo.WorkerOutcomeKind.DEFERRED
            assert res.revalidation_failure_code == "REVALIDATION_INVALID_RESPONSE"
            assert len(transport.requests) == 0 and len(res.job.attempts) == 0

        # 6. 401/403 -> deferral + mandatory operational escalation.
        for status in (401, 403):
            async with _client(lambda _r, s=status: httpx.Response(s)) as c:
                _, transport, svc = make_worker(c)
                res = await svc.process_job(JOB_ID)
            assert res.kind is wo.WorkerOutcomeKind.DEFERRED
            assert res.revalidation_failure_code == "REVALIDATION_SERVICE_AUTH_FAILED"
            assert res.requires_operational_escalation is True
            assert len(transport.requests) == 0 and len(res.job.attempts) == 0

        # 7. 429 with Retry-After -> policy honors Retry-After (120s > 30s).
        async with _client(
            lambda _r: httpx.Response(429, headers={"retry-after": "120"})
        ) as c:
            _, transport, svc = make_worker(c)
            res = await svc.process_job(JOB_ID)
        assert res.kind is wo.WorkerOutcomeKind.DEFERRED
        assert res.revalidation_failure_code == "REVALIDATION_RATE_LIMITED"
        assert res.next_attempt_at == NOW + timedelta(seconds=120)
        assert len(transport.requests) == 0 and len(res.job.attempts) == 0

        # 8. Timeout / malformed response -> deferral, zero sends, zero attempts.
        def timeout_handler(_r: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timeout")

        async with _client(timeout_handler) as c:
            _, transport, svc = make_worker(c)
            res = await svc.process_job(JOB_ID)
        assert res.kind is wo.WorkerOutcomeKind.DEFERRED
        assert res.revalidation_failure_code == "REVALIDATION_TIMEOUT"
        assert len(transport.requests) == 0 and len(res.job.attempts) == 0

        # 9. External CancelledError propagates without starting an attempt (even on aclose error).
        for close_err in (None, httpx.ReadError("close boom")):
            started = asyncio.Event()
            gate = asyncio.Event()
            c_stream = _TrackedStream(
                [b"{}"], started=started, gate=gate, close_error=close_err
            )
            async with _client(
                lambda _r, st=c_stream: httpx.Response(
                    200, headers={"content-type": "application/json"}, stream=st
                )
            ) as c:
                store, transport, svc = make_worker(c)
                task = asyncio.create_task(svc.process_job(JOB_ID))
                await started.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert c_stream.closed
            assert len(transport.requests) == 0
            assert len(store.by_job_id[JOB_ID].attempts) == 0
            assert store.by_job_id[JOB_ID].consecutive_revalidation_deferrals == 0

        # 10. F7 worker-level: 401/403 with aclose ReadError preserve escalation & deferral.
        for status in (401, 403):
            err_stream = _TrackedStream(
                [b"{}"], close_error=httpx.ReadError("close boom")
            )
            async with _client(
                lambda _r, s=status, st=err_stream: httpx.Response(s, stream=st)
            ) as c:
                _, transport, svc = make_worker(c)
                res = await svc.process_job(JOB_ID)
            assert res.kind is wo.WorkerOutcomeKind.DEFERRED
            assert res.revalidation_failure_code == "REVALIDATION_SERVICE_AUTH_FAILED"
            assert res.requires_operational_escalation is True
            assert len(transport.requests) == 0 and len(res.job.attempts) == 0

        # 11. F9 worker-level: RFC 850, asctime, and zero-padded Retry-After honor delay.
        for header_val, expected_sec in (
            ("Tuesday, 22-Dec-26 15:02:30 GMT", 150),
            ("Tue Dec 22 15:02:30 2026", 150),
            ("0000000000000120", 120),
        ):
            async with _client(
                lambda _r, hv=header_val: httpx.Response(
                    429, headers={"retry-after": hv}
                )
            ) as c:
                _, transport, svc = make_worker(c)
                res = await svc.process_job(JOB_ID)
            assert res.kind is wo.WorkerOutcomeKind.DEFERRED
            assert res.revalidation_failure_code == "REVALIDATION_RATE_LIMITED"
            assert res.next_attempt_at == NOW + timedelta(seconds=expected_sec)
            assert len(transport.requests) == 0 and len(res.job.attempts) == 0

        # 12. F10/F11 worker-level: external cancel during uncooperative close or
        # automatic aiter_raw() close propagates without persisting deferral or attempt.
        u_started = asyncio.Event()
        u_gate = asyncio.Event()
        u_stream = _TrackedStream(
            [b"{}"],
            close_started=u_started,
            close_gate=u_gate,
            delay_cancel_seconds=10.0,
        )
        async with _client(
            lambda _r: httpx.Response(401, stream=u_stream), timeout=0.05
        ) as c:
            store, transport, svc = make_worker(c)
            task_w = asyncio.create_task(svc.process_job(JOB_ID))
            await u_started.wait()
            await asyncio.sleep(0.01)
            task_w.cancel()
            async with asyncio.timeout(0.35):
                with pytest.raises(asyncio.CancelledError):
                    await task_w
        assert len(transport.requests) == 0
        assert len(store.by_job_id[JOB_ID].attempts) == 0
        assert store.by_job_id[JOB_ID].consecutive_revalidation_deferrals == 0

        raw_ok = json.dumps(_approved_payload()).encode("utf-8")
        a_started = asyncio.Event()
        a_gate = asyncio.Event()
        a_stream = _TrackedStream([raw_ok], close_started=a_started, close_gate=a_gate)
        async with _client(
            lambda _r: httpx.Response(
                200, headers={"content-type": "application/json"}, stream=a_stream
            )
        ) as c:
            store, transport, svc = make_worker(c)
            task_a = asyncio.create_task(svc.process_job(JOB_ID))
            await a_started.wait()
            task_a.cancel()
            await asyncio.sleep(0)
            assert not a_stream.closed
            a_gate.set()
            with pytest.raises(asyncio.CancelledError):
                await task_a
        assert a_stream.closed
        assert len(transport.requests) == 0
        assert len(store.by_job_id[JOB_ID].attempts) == 0

    asyncio.run(scenario())
