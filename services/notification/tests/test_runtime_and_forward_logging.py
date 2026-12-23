"""Tests for Notification forward-delivery P5 logging and runtime composition (NTF-16)."""

from __future__ import annotations

import asyncio
import io
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from runpy import run_path
from typing import Any, NoReturn
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest

from notification import logging as ntf_logging
from notification.db.settings import LIBPQ_ENV_VARS
from notification.delivery.application import ports as del_ports
from notification.delivery.application import worker_outcomes as wo
from notification.delivery.application.acceptance import (
    NotificationDeliveryAcceptanceService,
)
from notification.delivery.application.worker import (
    NotificationDeliveryWorkerService,
)
from notification.delivery.application.worker_ports import (
    ModerationContext,
    RevalidationApproved,
    RevalidationRequest,
)
from notification.delivery.domain import values as v
from notification.delivery.domain.classification import (
    RevalidationFailure as RF,
)
from notification.delivery.domain.classification import TelegramFailure as TF
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.infrastructure.claims import (
    PostgresDeliveryClaimStore as ClaimStore,
)
from notification.delivery.infrastructure.consumer import RabbitMQNotificationConsumer
from notification.delivery.infrastructure.consumer_disposition import (
    process_delivery_message,
)
from notification.delivery.infrastructure.consumer_types import (
    AMBIGUOUS_BROKER_ACK,
    CONFLICTING_NOTIFICATION_INTENT,
    TRANSIENT_BROKER_FAILURE,
    TRANSIENT_STORAGE_FAILURE,
    ConsumeOutcome,
)
from notification.delivery.infrastructure.delivery_logging import (
    log_worker_result,
)
from notification.delivery.infrastructure.runner import (
    PostgresDeliveryWorkerRunner as Runner,
)
from notification.delivery.infrastructure.telegram_settings import (
    NotificationTelegramTransportSettings,
)
from notification.delivery.infrastructure.telegram_transport import (
    HttpTelegramDeliveryTransport,
)
from notification.rabbitmq.settings import NotificationRabbitMQSettings
from notification.runtime import (
    NotificationDeliveryRuntime,
    NotificationRuntimeSettings,
)

InMemoryStore = run_path(str(Path(__file__).with_name("delivery") / "in_memory.py"))[
    "Store"
]

NOW = datetime(2026, 12, 23, 15, 0, 0, tzinfo=UTC)
BOT_TOKEN = "987654321:AbCdEfGhIjKlMnOpQrStUvWxYz-123456-"
SVC_TOKEN = "ntf-marketplace-service-token-xyz"
DB_URL = "postgresql+psycopg://notification_app:dbpass123@127.0.0.1:5433/notification"
RMQ_URL = "amqp://notification_consumer:rmqpass123@127.0.0.1:5672/marketplace_dev"
MP_URL = "http://127.0.0.1:8000"
TG_URL = "http://127.0.0.1:8081"
ENV = {
    "NOTIFICATION_DATABASE_URL": DB_URL,
    "NOTIFICATION_RABBITMQ_URL": RMQ_URL,
    "NOTIFICATION_MARKETPLACE_BASE_URL": MP_URL,
    "NOTIFICATION_MARKETPLACE_SERVICE_TOKEN": SVC_TOKEN,
    "TELEGRAM_BOT_TOKEN": BOT_TOKEN,
    "NOTIFICATION_TELEGRAM_API_BASE_URL": TG_URL,
}
APPROVED = v.NotificationCategory.LISTING_MODERATION_APPROVED
REJECTED = v.NotificationCategory.LISTING_MODERATION_REJECTED
DEST = v.TelegramDestinationId(555000111)


class _FakeIncomingMessage:
    def __init__(
        self,
        *,
        event_id: UUID,
        correlation_id: str | None,
        listing_id: UUID | None = None,
        owner_user_id: UUID | None = None,
        reason_text: str = "SECRET_REASON_TEXT",
    ) -> None:
        body = {
            "event_id": str(event_id),
            "event_type": REJECTED.value,
            "occurred_at": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "correlation_id": correlation_id,
            "listing_id": str(listing_id or uuid4()),
            "owner_user_id": str(owner_user_id or uuid4()),
            "content_version": 1,
            "decision_id": str(uuid4()),
            "submission_id": str(uuid4()),
            "reason_code": "INCOMPLETE_OR_UNCLEAR",
            "reason_text": reason_text,
        }
        self.body = json.dumps(body).encode("utf-8")
        self.exchange = "marketplace.events"
        self.routing_key = REJECTED.value
        self.content_type = "application/json"
        self.content_encoding = "utf-8"
        self.message_id = str(event_id)
        self.type = REJECTED.value
        self.correlation_id = correlation_id
        self.timestamp = NOW
        self.acked = False

    async def ack(self, *, multiple: bool = False) -> None:
        self.acked = True

    async def nack(self, *, multiple: bool = False, requeue: bool = True) -> None:
        raise AssertionError("unexpected nack")

    async def reject(self, *, requeue: bool = False) -> None:
        raise AssertionError("unexpected reject")


def test_consumer_logs_logical_accepted_and_duplicate_with_correlation_isolation() -> (
    None
):
    stream = io.StringIO()
    ntf_logging.configure_notification_logging(level=logging.INFO, stream=stream)
    store = InMemoryStore()
    acceptance = NotificationDeliveryAcceptanceService(
        store.session,
        clock=lambda: NOW,
        job_id_factory=lambda: v.NotificationJobId(uuid4()),
    )
    eid1, eid2, lid1, owner1 = uuid4(), uuid4(), uuid4(), uuid4()
    msg1 = _FakeIncomingMessage(
        event_id=eid1,
        correlation_id="corr-consumer-1",
        listing_id=lid1,
        owner_user_id=owner1,
    )
    msg1_dup = _FakeIncomingMessage(
        event_id=eid1,
        correlation_id="corr-consumer-1",
        listing_id=lid1,
        owner_user_id=owner1,
    )
    msg2 = _FakeIncomingMessage(event_id=eid2, correlation_id=None)

    async def noop_inv() -> None:
        return None

    async def run() -> None:
        outer = ntf_logging.bind_correlation_id("outer-ntf")
        try:
            r1 = await process_delivery_message(
                msg1,
                acceptance=acceptance,
                uow_factory=store.session,
                clock=lambda: NOW,
                timeout_seconds=5.0,
                invalidate=noop_inv,
            )
            r1_dup = await process_delivery_message(
                msg1_dup,
                acceptance=acceptance,
                uow_factory=store.session,
                clock=lambda: NOW,
                timeout_seconds=5.0,
                invalidate=noop_inv,
            )
            r2 = await process_delivery_message(
                msg2,
                acceptance=acceptance,
                uow_factory=store.session,
                clock=lambda: NOW,
                timeout_seconds=5.0,
                invalidate=noop_inv,
            )
            assert r1.created is True and r1_dup.created is False and r2.created is True
            assert ntf_logging.active_correlation_id() == "outer-ntf"
        finally:
            ntf_logging.reset_correlation_id(outer)

    asyncio.run(run())
    out = stream.getvalue()
    assert "[redacted_log_message]" not in out
    assert "SECRET_REASON_TEXT" not in out
    lines = out.splitlines()
    acc_line = next(ln for ln in lines if "logical_accepted" in ln and str(eid1) in ln)
    dup_line = next(
        ln for ln in lines if "duplicate_event_prevented" in ln and str(eid1) in ln
    )
    none_line = next(ln for ln in lines if "logical_accepted" in ln and str(eid2) in ln)
    assert "correlation_id=corr-consumer-1" in acc_line
    assert "correlation_id=corr-consumer-1" in dup_line
    # Must NOT leak outer-ntf into msg2 whose correlation_id is None!
    assert "correlation_id=- " in none_line


def test_worker_result_logging_covers_p5_events_without_duplicating_telegram() -> None:
    stream = io.StringIO()
    ntf_logging.configure_notification_logging(level=logging.INFO, stream=stream)

    def _job(corr: str = "corr-w") -> Job:
        intent = v.LogicalNotificationIntent(
            v.SourceEventId(uuid4()),
            REJECTED.value,
            REJECTED,
            v.RecipientUserId(uuid4()),
            v.TargetEntityId(uuid4()),
            1,
            NOW,
            corr,
        )
        return Job(v.NotificationJobId(uuid4()), intent, NOW)

    # 1. Suppressed -> REVALIDATION_SUPPRESSED
    sup = _job("corr-sup").suppress(suppressed_at=NOW, reason_code="LISTING_DELETED")
    log_worker_result(wo.ProcessDeliveryResult(wo.WorkerOutcomeKind.SUPPRESSED, sup))

    # 2. Revalidation 401/403 deferred -> REVALIDATION_FAILED + OPERATIONAL_ESCALATION
    def_res = wo.settle_revalidation(
        _job("corr-auth"), NOW, RF.SERVICE_AUTH_FAILED.classify()
    )
    log_worker_result(def_res)

    # 3. Interrupted recovery -> TELEGRAM_UNKNOWN_OUTCOME + AMBIGUOUS_RETRY_AUTHORIZED
    att_id = v.DeliveryAttemptId(uuid4())
    active = _job("corr-int").start_attempt(att_id, destination_id=DEST, started_at=NOW)
    _, int_res = wo.settle_send_failure(
        active, att_id, TF.INTERRUPTED.classify(), NOW, NOW
    )
    log_worker_result(int_res, recovered_interrupted=True)

    # 4. Delivery expired -> DELIVERY_EXPIRED
    exp_job = _job("corr-exp").terminate(
        terminated_at=NOW + timedelta(days=1), reason_code="DELIVERY_EXPIRED"
    )
    log_worker_result(
        wo.ProcessDeliveryResult(wo.WorkerOutcomeKind.TERMINAL_FAILURE, exp_job)
    )

    # 5. Retry budget exhausted -> RETRY_BUDGET_EXHAUSTED
    exh_job = _job("corr-exh").terminate(
        terminated_at=NOW, reason_code="RETRY_BUDGET_EXHAUSTED"
    )
    log_worker_result(
        wo.ProcessDeliveryResult(wo.WorkerOutcomeKind.TERMINAL_FAILURE, exh_job)
    )

    # 6. Already-logged Telegram outcomes (ACKNOWLEDGED, 401 RECOVERABLE, 403 TERMINAL) emit ZERO duplicates!
    ack_att = v.DeliveryAttemptId(uuid4())
    ack_job = (
        _job("corr-ack")
        .start_attempt(ack_att, destination_id=DEST, started_at=NOW)
        .record_telegram_acknowledgement(
            ack_att, telegram_message_id=v.TelegramMessageId(42), acknowledged_at=NOW
        )
    )
    log_worker_result(
        wo.ProcessDeliveryResult(
            wo.WorkerOutcomeKind.ACKNOWLEDGED, ack_job, ack_job.attempts[-1]
        )
    )
    out = stream.getvalue()
    assert "[redacted_log_message]" not in out
    assert "revalidation_suppressed" in out and "LISTING_DELETED" in out
    assert "revalidation_failed" in out and "REVALIDATION_SERVICE_AUTH_FAILED" in out
    assert "operational_escalation" in out
    assert "telegram_unknown_outcome" in out and "TELEGRAM_INTERRUPTED" in out
    assert "ambiguous_retry_authorized" in out
    assert "delivery_expired" in out
    assert "retry_budget_exhausted" in out
    assert "telegram_acknowledged" not in out
    assert str(DEST.value) not in out


def test_logging_error_never_breaks_runner_or_consumer_settlement() -> None:
    class _Boom(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            raise RuntimeError("log handler failed")

    logger = logging.getLogger("notification")
    boom = _Boom()
    logger.addHandler(boom)
    try:
        store = InMemoryStore()
        acceptance = NotificationDeliveryAcceptanceService(
            store.session,
            clock=lambda: NOW,
            job_id_factory=lambda: v.NotificationJobId(uuid4()),
        )
        msg = _FakeIncomingMessage(event_id=uuid4(), correlation_id="corr-boom")

        async def noop_inv() -> None:
            return None

        res = asyncio.run(
            process_delivery_message(
                msg,
                acceptance=acceptance,
                uow_factory=store.session,
                clock=lambda: NOW,
                timeout_seconds=5.0,
                invalidate=noop_inv,
            )
        )
        assert res.created is True and msg.acked is True

        claim_store = Mock(spec=ClaimStore)
        sup_job = Job(
            v.NotificationJobId(uuid4()),
            v.LogicalNotificationIntent(
                v.SourceEventId(uuid4()),
                APPROVED.value,
                APPROVED,
                v.RecipientUserId(uuid4()),
                v.TargetEntityId(uuid4()),
                1,
                NOW,
                "corr-r-boom",
            ),
            NOW,
        ).suppress(suppressed_at=NOW, reason_code="LISTING_DELETED")
        sup_res = wo.ProcessDeliveryResult(wo.WorkerOutcomeKind.SUPPRESSED, sup_job)
        claim_store.recover_interrupted_jobs = AsyncMock(return_value=(sup_res,))
        runner = Runner(
            store=claim_store,
            revalidator=AsyncMock(),
            transport=AsyncMock(),
            worker_id="w1",
            clock=lambda: NOW,
            attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
            lease_duration=timedelta(seconds=30),
            attempt_lease_duration=timedelta(seconds=60),
        )
        assert asyncio.run(runner.recover_interrupted()) == (sup_res,)
    finally:
        logger.removeHandler(boom)


def test_runtime_settings_shared_pacer_cleanup_and_post_close_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in LIBPQ_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    settings = NotificationRuntimeSettings.from_env(ENV)
    assert BOT_TOKEN not in repr(settings)
    assert SVC_TOKEN not in repr(settings)
    assert "dbpass123" not in repr(settings)
    assert "rmqpass123" not in repr(settings)

    async def run() -> None:
        async with NotificationDeliveryRuntime(
            settings,
            clock=lambda: NOW,
            revalidation_transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={})
            ),
            telegram_transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={})
            ),
            rabbitmq_connect_fn=AsyncMock(),
        ) as rt:
            r1 = rt.create_worker_runner("worker-1")
            r2 = rt.create_worker_runner("worker-2")
            assert r1.transport is r2.transport
            assert rt.telegram_transport.pacer is rt.pacer
            assert BOT_TOKEN not in repr(rt)
        # Idempotent aclose()
        await rt.aclose()
        # Post-close operations rejected
        with pytest.raises(RuntimeError):
            await rt.consume_once()
        with pytest.raises(RuntimeError):
            await rt.run_delivery_batch()
        with pytest.raises(RuntimeError):
            await rt.recover_interrupted()
        with pytest.raises(RuntimeError):
            rt.create_worker_runner("worker-3")
        with pytest.raises(RuntimeError):
            async with rt:
                pass

    asyncio.run(run())


def test_runtime_partial_init_failure_cleans_up_all_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in LIBPQ_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    settings = NotificationRuntimeSettings.from_env(ENV)

    async def fail_connect(*_args: object, **_kwargs: object) -> NoReturn:
        raise OSError("broker unreachable")

    async def run() -> None:
        rt = NotificationDeliveryRuntime(
            settings,
            clock=lambda: NOW,
            revalidation_transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={})
            ),
            telegram_transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={})
            ),
            rabbitmq_connect_fn=fail_connect,
            open_consumer_on_enter=True,
        )
        with pytest.raises(RuntimeError):
            async with rt:
                pass
        with pytest.raises(RuntimeError):
            await rt.consume_once()

    asyncio.run(run())


def test_runtime_aclose_completes_all_resources_under_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in LIBPQ_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    settings = NotificationRuntimeSettings.from_env(ENV)
    closed: list[str] = []
    gate = asyncio.Event()
    started = asyncio.Event()

    async def slow_close() -> None:
        started.set()
        await gate.wait()
        closed.append("consumer")

    async def run() -> None:
        rt = NotificationDeliveryRuntime(
            settings,
            clock=lambda: NOW,
            revalidation_transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={})
            ),
            telegram_transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={})
            ),
            rabbitmq_connect_fn=AsyncMock(),
        )
        orig_tg = rt._telegram.aclose
        orig_rv = rt._revalidator.aclose
        orig_eng = rt._engine

        async def track(name: str, fn: Callable[[], Awaitable[None]]) -> None:
            await fn()
            closed.append(name)

        class _TrackedEngine:
            async def dispose(self) -> None:
                await orig_eng.dispose()
                closed.append("engine")

        rt_any: Any = rt
        rt_any._consumer.aclose = slow_close
        rt_any._telegram.aclose = lambda: track("telegram", orig_tg)
        rt_any._revalidator.aclose = lambda: track("revalidator", orig_rv)
        rt_any._engine = _TrackedEngine()

        task = asyncio.create_task(rt.aclose())
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed == ["consumer", "telegram", "revalidator", "engine"]
        with pytest.raises(RuntimeError):
            await rt.run_delivery_batch()

    asyncio.run(run())


class _FailingLogHandler(logging.Handler):
    def __init__(
        self,
        *,
        match: str | None = None,
        exc_factory: Callable[[], BaseException] = lambda: RuntimeError("log boom"),
    ) -> None:
        super().__init__()
        self._match = match
        self._exc_factory = exc_factory

    def emit(self, record: logging.LogRecord) -> None:
        if self._match is None or self._match in record.name:
            raise self._exc_factory()


class _RecordingMessage(_FakeIncomingMessage):
    def __init__(
        self,
        *,
        event_id: UUID,
        correlation_id: str | None = "corr-settle",
        listing_id: UUID | None = None,
        owner_user_id: UUID | None = None,
        raw_body: bytes | None = None,
        ack_error: Exception | None = None,
    ) -> None:
        super().__init__(
            event_id=event_id,
            correlation_id=correlation_id,
            listing_id=listing_id,
            owner_user_id=owner_user_id,
        )
        if raw_body is not None:
            self.body = raw_body
        self._ack_error = ack_error
        self.acks = 0
        self.nacks: list[bool] = []
        self.rejects: list[bool] = []

    async def ack(self, *, multiple: bool = False) -> None:
        if self._ack_error is not None:
            raise self._ack_error
        self.acks += 1
        self.acked = True

    async def nack(self, *, multiple: bool = False, requeue: bool = True) -> None:
        self.nacks.append(requeue)

    async def reject(self, *, requeue: bool = False) -> None:
        self.rejects.append(requeue)


def test_f8_failing_log_handler_cannot_corrupt_telegram_delivery_outcomes() -> None:
    tg_settings = NotificationTelegramTransportSettings.from_env(ENV)

    class _StaticRevalidator:
        async def revalidate(
            self, request: RevalidationRequest
        ) -> RevalidationApproved:
            return RevalidationApproved(
                source_event_id=request.source_event_id,
                recipient_user_id=request.recipient_user_id,
                target_entity_id=request.target_entity_id,
                content_version=request.content_version,
                destination_id=DEST,
                context=ModerationContext(
                    category=APPROVED,
                    listing_title="Перфоратор",
                    is_public_eligible=True,
                ),
            )

    def _run_case(
        match: str, tg_response: httpx.Response
    ) -> tuple[int, wo.ProcessDeliveryResult]:
        posts = [0]

        def handler(_req: httpx.Request) -> httpx.Response:
            posts[0] += 1
            return tg_response

        store = InMemoryStore()
        job = Job(
            v.NotificationJobId(uuid4()),
            v.LogicalNotificationIntent(
                v.SourceEventId(uuid4()),
                APPROVED.value,
                APPROVED,
                v.RecipientUserId(uuid4()),
                v.TargetEntityId(uuid4()),
                1,
                NOW,
                "corr-f8",
            ),
            NOW,
        )
        store.by_job_id[job.job_id] = job
        store.by_source_event_id[job.intent.source_event_id] = job
        boom = _FailingLogHandler(match=match)
        logger = logging.getLogger("notification")
        logger.addHandler(boom)
        try:

            async def _exec() -> wo.ProcessDeliveryResult:
                async with HttpTelegramDeliveryTransport(
                    tg_settings,
                    clock=lambda: NOW,
                    transport=httpx.MockTransport(handler),
                ) as transport:
                    worker = NotificationDeliveryWorkerService(
                        uow_factory=store.session,
                        revalidator=_StaticRevalidator(),
                        transport=transport,
                        clock=lambda: NOW,
                        attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
                    )
                    return await worker.process_job(job.job_id)

            res = asyncio.run(_exec())
            return posts[0], res
        finally:
            logger.removeHandler(boom)

    ok_resp = httpx.Response(
        200,
        headers={"content-type": "application/json"},
        json={"ok": True, "result": {"message_id": 55501}},
    )
    posts_started, res_started = _run_case("telegram_attempt_started", ok_resp)
    assert posts_started == 1
    assert res_started.kind is wo.WorkerOutcomeKind.ACKNOWLEDGED
    assert res_started.attempt is not None
    assert res_started.attempt.acceptance_evidence is not None
    assert (
        res_started.attempt.acceptance_evidence.telegram_message_id
        == v.TelegramMessageId(55501)
    )

    posts_acked, res_acked = _run_case("telegram_acknowledged", ok_resp)
    assert posts_acked == 1
    assert res_acked.kind is wo.WorkerOutcomeKind.ACKNOWLEDGED
    assert res_acked.attempt is not None
    assert res_acked.attempt.acceptance_evidence is not None
    assert (
        res_acked.attempt.acceptance_evidence.telegram_message_id
        == v.TelegramMessageId(55501)
    )

    auth_resp = httpx.Response(
        401,
        headers={"content-type": "application/json"},
        json={"ok": False, "error_code": 401, "description": "Unauthorized"},
    )
    posts_401, res_401 = _run_case("operational_escalation", auth_resp)
    assert posts_401 == 1
    assert res_401.kind is wo.WorkerOutcomeKind.RECOVERABLE_FAILURE_SCHEDULED
    assert res_401.requires_operational_escalation is True

    blocked_resp = httpx.Response(
        403,
        headers={"content-type": "application/json"},
        json={
            "ok": False,
            "error_code": 403,
            "description": "Forbidden: bot was blocked by the user",
        },
    )
    posts_403, res_403 = _run_case("telegram_terminal_failure", blocked_resp)
    assert posts_403 == 1
    assert res_403.kind is wo.WorkerOutcomeKind.TERMINAL_FAILURE
    assert res_403.job.terminal_reason_code == "TELEGRAM_BOT_BLOCKED"

    # Cancellation raised by a handler must still propagate
    cancel_handler = _FailingLogHandler(
        match="telegram_attempt_started", exc_factory=asyncio.CancelledError
    )
    logger = logging.getLogger("notification")
    logger.addHandler(cancel_handler)
    try:
        with pytest.raises(asyncio.CancelledError):
            ntf_logging.log_delivery_event(
                ntf_logging.NotificationLogEvent.TELEGRAM_ATTEMPT_STARTED,
                correlation_id="corr-cancel",
            )
    finally:
        logger.removeHandler(cancel_handler)


def test_f9_failing_log_handler_cannot_prevent_consumer_settlement() -> None:
    boom = _FailingLogHandler()
    logger = logging.getLogger("notification")
    logger.addHandler(boom)

    async def noop_inv() -> None:
        return None

    async def run() -> None:
        store = InMemoryStore()
        acceptance = NotificationDeliveryAcceptanceService(
            store.session,
            clock=lambda: NOW,
            job_id_factory=lambda: v.NotificationJobId(uuid4()),
        )

        # 1. Malformed message -> reject(requeue=False)
        malformed = _RecordingMessage(event_id=uuid4(), raw_body=b"{not-json")
        r_bad = await process_delivery_message(
            malformed,
            acceptance=acceptance,
            uow_factory=store.session,
            clock=lambda: NOW,
            timeout_seconds=5.0,
            invalidate=noop_inv,
        )
        assert r_bad.outcome is ConsumeOutcome.PERMANENTLY_REJECTED
        assert malformed.rejects == [False]

        # 2. Conflicting intent -> reject(requeue=False)
        eid = uuid4()
        first = _RecordingMessage(
            event_id=eid, listing_id=uuid4(), owner_user_id=uuid4()
        )
        r_ok = await process_delivery_message(
            first,
            acceptance=acceptance,
            uow_factory=store.session,
            clock=lambda: NOW,
            timeout_seconds=5.0,
            invalidate=noop_inv,
        )
        assert r_ok.outcome is ConsumeOutcome.ACCEPTED and first.acks == 1
        conflict = _RecordingMessage(
            event_id=eid, listing_id=uuid4(), owner_user_id=uuid4()
        )
        r_conf = await process_delivery_message(
            conflict,
            acceptance=acceptance,
            uow_factory=store.session,
            clock=lambda: NOW,
            timeout_seconds=5.0,
            invalidate=noop_inv,
        )
        assert r_conf.outcome is ConsumeOutcome.PERMANENTLY_REJECTED
        assert r_conf.outcome_code == CONFLICTING_NOTIFICATION_INTENT
        assert conflict.rejects == [False]

        # 3. Transient storage failure -> nack(requeue=True)
        failing_acc = Mock(spec=NotificationDeliveryAcceptanceService)
        failing_acc.accept_intent = AsyncMock(side_effect=OSError("db down"))
        transient = _RecordingMessage(event_id=uuid4())
        r_tr = await process_delivery_message(
            transient,
            acceptance=failing_acc,
            uow_factory=store.session,
            clock=lambda: NOW,
            timeout_seconds=5.0,
            invalidate=noop_inv,
        )
        assert r_tr.outcome is ConsumeOutcome.TRANSIENT_FAILURE
        assert r_tr.outcome_code == TRANSIENT_STORAGE_FAILURE
        assert transient.nacks == [True]

        # 4. Ambiguous broker ack -> AMBIGUOUS_SETTLEMENT + invalidate
        invalidated = [0]

        async def track_inv() -> None:
            invalidated[0] += 1

        ambig_msg = _RecordingMessage(event_id=uuid4(), ack_error=OSError("ack lost"))
        r_amb = await process_delivery_message(
            ambig_msg,
            acceptance=acceptance,
            uow_factory=store.session,
            clock=lambda: NOW,
            timeout_seconds=5.0,
            invalidate=track_inv,
        )
        assert r_amb.outcome is ConsumeOutcome.AMBIGUOUS_SETTLEMENT
        assert r_amb.outcome_code == AMBIGUOUS_BROKER_ACK
        assert invalidated[0] == 1

        # 5. Post-ack persistence failure -> acked, broker_ack_recorded=False
        post_ack_msg = _RecordingMessage(event_id=uuid4())
        partial_acc = Mock(spec=NotificationDeliveryAcceptanceService)
        partial_acc.accept_intent = acceptance.accept_intent
        partial_acc.record_broker_acknowledgement = AsyncMock(
            side_effect=OSError("post-ack db down")
        )
        r_pa = await process_delivery_message(
            post_ack_msg,
            acceptance=partial_acc,
            uow_factory=store.session,
            clock=lambda: NOW,
            timeout_seconds=5.0,
            invalidate=noop_inv,
        )
        assert r_pa.outcome is ConsumeOutcome.ACCEPTED
        assert post_ack_msg.acks == 1
        assert r_pa.broker_ack_recorded is False

        # 5b. Post-ack conflict + reload failure -> acked, broker_ack_recorded=False
        reload_msg = _RecordingMessage(event_id=uuid4())
        conflict_acc = Mock(spec=NotificationDeliveryAcceptanceService)
        conflict_acc.accept_intent = acceptance.accept_intent
        conflict_acc.record_broker_acknowledgement = AsyncMock(
            side_effect=v.NotificationStateError("conflict")
        )

        def broken_uow_factory() -> del_ports.NotificationDeliveryUnitOfWork:
            uow_mock = Mock(spec=del_ports.NotificationDeliveryUnitOfWork)
            uow_mock.__aenter__ = AsyncMock(side_effect=OSError("reload db down"))
            uow_mock.__aexit__ = AsyncMock(return_value=None)
            return uow_mock

        r_rel = await process_delivery_message(
            reload_msg,
            acceptance=conflict_acc,
            uow_factory=broken_uow_factory,
            clock=lambda: NOW,
            timeout_seconds=5.0,
            invalidate=noop_inv,
        )
        assert r_rel.outcome is ConsumeOutcome.ACCEPTED
        assert reload_msg.acks == 1
        assert r_rel.broker_ack_recorded is False

        # 6. Broker poll failure in RabbitMQNotificationConsumer
        async def fail_connect(*_args: object, **_kwargs: object) -> NoReturn:
            raise OSError("broker down")

        rmq_settings = NotificationRabbitMQSettings.from_env(ENV)
        consumer = RabbitMQNotificationConsumer(
            rmq_settings,
            acceptance,
            store.session,
            clock=lambda: NOW,
            connect_fn=fail_connect,
        )
        r_poll = await consumer.consume_once()
        assert r_poll.outcome is ConsumeOutcome.TRANSIENT_FAILURE
        assert r_poll.outcome_code == TRANSIENT_BROKER_FAILURE

    try:
        asyncio.run(run())
    finally:
        logger.removeHandler(boom)


def _make_stub_runtime(
    settings: NotificationRuntimeSettings,
) -> NotificationDeliveryRuntime:
    return NotificationDeliveryRuntime(
        settings,
        clock=lambda: NOW,
        revalidation_transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={})
        ),
        telegram_transport=httpx.MockTransport(lambda _: httpx.Response(200, json={})),
        rabbitmq_connect_fn=AsyncMock(),
    )


def _instrument_runtime_closers(
    rt: NotificationDeliveryRuntime,
    *,
    gate: asyncio.Event | None = None,
    started: asyncio.Event | None = None,
    engine_error: Exception | None = None,
) -> list[str]:
    closed: list[str] = []
    orig_c, orig_t, orig_r, orig_e = (
        rt._consumer.aclose,
        rt._telegram.aclose,
        rt._revalidator.aclose,
        rt._engine,
    )

    async def close_consumer() -> None:
        if started is not None:
            started.set()
        if gate is not None:
            await gate.wait()
        await orig_c()
        closed.append("consumer")

    async def wrap(name: str, fn: Callable[[], Awaitable[None]]) -> None:
        await fn()
        closed.append(name)

    class _Eng:
        async def dispose(self) -> None:
            await orig_e.dispose()
            closed.append("engine")
            if engine_error is not None:
                raise engine_error

    rt_any: Any = rt
    rt_any._consumer.aclose = close_consumer
    rt_any._telegram.aclose = lambda: wrap("telegram", orig_t)
    rt_any._revalidator.aclose = lambda: wrap("revalidator", orig_r)
    rt_any._engine = _Eng()
    return closed


def test_f11_runtime_lifecycle_reentry_and_single_flight_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in LIBPQ_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    settings = NotificationRuntimeSettings.from_env(ENV)

    async def run() -> None:
        # 1. Repeated aclose() runs cleanup only once
        rt1 = _make_stub_runtime(settings)
        closed1 = _instrument_runtime_closers(rt1)
        await rt1.aclose()
        await rt1.aclose()
        assert closed1 == ["consumer", "telegram", "revalidator", "engine"]

        # 2. Concurrent aclose() shares single cleanup; cancelling caller A does not
        # interrupt cleanup or cancel caller B; operations rejected while closing
        rt2 = _make_stub_runtime(settings)
        gate, started = asyncio.Event(), asyncio.Event()
        closed2 = _instrument_runtime_closers(rt2, gate=gate, started=started)
        t_a = asyncio.create_task(rt2.aclose())
        await started.wait()
        t_b = asyncio.create_task(rt2.aclose())
        await asyncio.sleep(0)
        with pytest.raises(RuntimeError):
            await rt2.consume_once()
        with pytest.raises(RuntimeError):
            await rt2.run_delivery_batch()
        with pytest.raises(RuntimeError):
            await rt2.recover_interrupted()
        with pytest.raises(RuntimeError):
            rt2.create_worker_runner("during-close")
        t_a.cancel()
        await asyncio.sleep(0)
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await t_a
        await t_b
        assert closed2 == ["consumer", "telegram", "revalidator", "engine"]

        # 3. Nested __aenter__() rejects re-entry without disrupting active outer runtime
        rt3 = _make_stub_runtime(settings)
        closed3 = _instrument_runtime_closers(rt3)
        async with rt3:
            with pytest.raises(RuntimeError):
                async with rt3:
                    pass
            assert closed3 == []
            assert rt3.create_worker_runner("still-open") is not None
        assert closed3 == ["consumer", "telegram", "revalidator", "engine"]

    asyncio.run(run())


def test_f11_runtime_cleanup_error_precedence_and_startup_races(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in LIBPQ_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    settings = NotificationRuntimeSettings.from_env(ENV)

    async def run() -> None:
        # 4. Engine disposal failure surfaces on normal exit
        rt4 = _make_stub_runtime(settings)
        closed4 = _instrument_runtime_closers(
            rt4, engine_error=RuntimeError("dispose failed")
        )
        with pytest.raises(RuntimeError, match="dispose failed"):
            async with rt4:
                pass
        assert closed4 == ["consumer", "telegram", "revalidator", "engine"]
        # Subsequent aclose() after finished shutdown is idempotent
        await rt4.aclose()
        assert closed4 == ["consumer", "telegram", "revalidator", "engine"]

        # 5. Original body exception takes precedence over cleanup failure
        rt5 = _make_stub_runtime(settings)
        closed5 = _instrument_runtime_closers(
            rt5, engine_error=RuntimeError("dispose failed")
        )
        with pytest.raises(ValueError, match="body boom"):
            async with rt5:
                raise ValueError("body boom")
        assert closed5 == ["consumer", "telegram", "revalidator", "engine"]

        # 6. Caller cancellation takes precedence over cleanup failure
        rt6 = _make_stub_runtime(settings)
        gate6, started6 = asyncio.Event(), asyncio.Event()
        closed6 = _instrument_runtime_closers(
            rt6,
            gate=gate6,
            started=started6,
            engine_error=RuntimeError("dispose failed"),
        )
        t6 = asyncio.create_task(rt6.aclose())
        await started6.wait()
        t6.cancel()
        await asyncio.sleep(0)
        gate6.set()
        with pytest.raises(asyncio.CancelledError):
            await t6
        assert closed6 == ["consumer", "telegram", "revalidator", "engine"]

        # 7. Concurrent __aenter__() rejects second caller without disrupting first
        rt7 = _make_stub_runtime(settings)
        enter_gate, enter_started = asyncio.Event(), asyncio.Event()
        orig_reval_enter = rt7._revalidator.__aenter__

        async def slow_enter() -> object:
            enter_started.set()
            await enter_gate.wait()
            return await orig_reval_enter()

        rt7_any: Any = rt7
        rt7_any._revalidator.__aenter__ = slow_enter
        closed7 = _instrument_runtime_closers(rt7)
        t_enter1 = asyncio.create_task(rt7.__aenter__())
        await enter_started.wait()
        with pytest.raises(RuntimeError):
            await rt7.__aenter__()
        assert closed7 == []
        enter_gate.set()
        assert (await t_enter1) is rt7
        await rt7.aclose()
        assert closed7 == ["consumer", "telegram", "revalidator", "engine"]

        # 8. Concurrent aclose() during suspended __aenter__() prevents resurrection
        rt8 = _make_stub_runtime(settings)
        g8, s8 = asyncio.Event(), asyncio.Event()
        orig_tg8 = rt8._telegram.__aenter__

        async def slow_tg_enter8() -> object:
            res = await orig_tg8()
            s8.set()
            await g8.wait()
            return res

        rt8_any: Any = rt8
        rt8_any._telegram.__aenter__ = slow_tg_enter8
        closed8 = _instrument_runtime_closers(rt8)
        t_enter8 = asyncio.create_task(rt8.__aenter__())
        await s8.wait()
        await rt8.aclose()
        g8.set()
        with pytest.raises(RuntimeError, match="closed during startup"):
            await t_enter8
        assert set(closed8) == {"consumer", "telegram", "revalidator", "engine"}
        assert closed8[:4] == ["consumer", "telegram", "revalidator", "engine"]
        with pytest.raises(RuntimeError):
            await rt8.consume_once()

    asyncio.run(run())


class _DelayedAcquireTransport(httpx.AsyncBaseTransport):
    def __init__(self, *, delay_close: bool = False) -> None:
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self.close_started = asyncio.Event()
        self.close_gate = asyncio.Event()
        self._delay_close = delay_close
        self.active = False
        self.closes = 0

    async def __aenter__(self) -> _DelayedAcquireTransport:
        self.started.set()
        await self.gate.wait()
        self.active = True
        return self

    async def aclose(self) -> None:
        if self._delay_close and self.active:
            self.close_started.set()
            await self.close_gate.wait()
        self.closes += 1
        self.active = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        _ = request
        return httpx.Response(200, json={})


def test_f13_late_acquired_transport_released_without_deadlock_or_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in LIBPQ_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    settings = NotificationRuntimeSettings.from_env(ENV)

    async def run() -> None:
        # 1. Revalidation transport acquires AFTER concurrent aclose() completed
        reval_tr = _DelayedAcquireTransport()
        tg_tr = _DelayedAcquireTransport()
        tg_tr.gate.set()
        rt1 = NotificationDeliveryRuntime(
            settings,
            clock=lambda: NOW,
            revalidation_transport=reval_tr,
            telegram_transport=tg_tr,
            rabbitmq_connect_fn=AsyncMock(),
        )
        t1 = asyncio.create_task(rt1.__aenter__())
        await reval_tr.started.wait()
        await rt1.aclose()
        reval_tr.gate.set()
        with pytest.raises(RuntimeError, match="closed during startup"):
            await t1
        assert reval_tr.active is False
        assert reval_tr.closes >= 1
        assert tg_tr.active is False

        # 2. Telegram transport acquires AFTER underlying httpx.AsyncClient was already closed
        reval_tr2 = _DelayedAcquireTransport()
        reval_tr2.gate.set()
        tg_tr2 = _DelayedAcquireTransport()
        rt2 = NotificationDeliveryRuntime(
            settings,
            clock=lambda: NOW,
            revalidation_transport=reval_tr2,
            telegram_transport=tg_tr2,
            rabbitmq_connect_fn=AsyncMock(),
        )
        t2 = asyncio.create_task(rt2.__aenter__())
        await tg_tr2.started.wait()
        await rt2.telegram_transport.aclose()
        await rt2.aclose()
        tg_tr2.gate.set()
        with pytest.raises(RuntimeError, match="closed during startup"):
            await t2
        assert tg_tr2.active is False
        assert reval_tr2.active is False

        # 3. Caller cancellation during late-acquisition abort still completes cleanup
        reval_tr3 = _DelayedAcquireTransport(delay_close=True)
        tg_tr3 = _DelayedAcquireTransport()
        tg_tr3.gate.set()
        rt3 = NotificationDeliveryRuntime(
            settings,
            clock=lambda: NOW,
            revalidation_transport=reval_tr3,
            telegram_transport=tg_tr3,
            rabbitmq_connect_fn=AsyncMock(),
        )
        t3 = asyncio.create_task(rt3.__aenter__())
        await reval_tr3.started.wait()
        await rt3.aclose()
        reval_tr3.gate.set()
        await reval_tr3.close_started.wait()
        t3.cancel()
        await asyncio.sleep(0)
        reval_tr3.close_gate.set()
        with pytest.raises(asyncio.CancelledError):
            await t3
        assert reval_tr3.active is False

    asyncio.run(run())


def test_f16_already_released_revalidator_not_reclosed_when_telegram_races_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in LIBPQ_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    settings = NotificationRuntimeSettings.from_env(ENV)

    class _BlockOnSecondCloseTransport(_DelayedAcquireTransport):
        def __init__(self) -> None:
            super().__init__()
            self.second_close_entered = False

        async def aclose(self) -> None:
            if self.closes >= 1:
                self.second_close_entered = True
                await asyncio.Event().wait()
            await super().aclose()

    async def run() -> None:
        reval_tr = _BlockOnSecondCloseTransport()
        reval_tr.gate.set()
        tg_tr = _DelayedAcquireTransport()
        rt = NotificationDeliveryRuntime(
            settings,
            clock=lambda: NOW,
            revalidation_transport=reval_tr,
            telegram_transport=tg_tr,
            rabbitmq_connect_fn=AsyncMock(),
        )
        t_enter = asyncio.create_task(rt.__aenter__())
        await tg_tr.started.wait()
        await rt.aclose()
        assert reval_tr.closes == 1
        assert reval_tr.active is False
        tg_tr.gate.set()
        with pytest.raises(RuntimeError, match="closed during startup"):
            await asyncio.wait_for(t_enter, timeout=1.0)
        assert reval_tr.second_close_entered is False
        assert reval_tr.closes == 1
        assert reval_tr.active is False
        assert tg_tr.active is False

    asyncio.run(run())
