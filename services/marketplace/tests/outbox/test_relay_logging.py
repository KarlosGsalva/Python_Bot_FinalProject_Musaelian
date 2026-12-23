"""Sanitized forward-delivery logging tests for Marketplace outbox relay (NTF-16)."""

from __future__ import annotations

import asyncio
import io
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace, TracebackType
from typing import Any, Self
from uuid import uuid4

from marketplace.http import logging as http_logging
from marketplace.outbox.application import (
    OutboxRelayPolicy,
    PublishResult,
)
from marketplace.outbox.domain import OutboxEvent, OutboxEventId, OutboxStatus
from marketplace.outbox.infrastructure.relay import OutboxRelayRunner
from marketplace.outbox.infrastructure.relay_logging import log_relay_outcome

NOW = datetime(2026, 12, 23, 14, 0, 0, tzinfo=UTC)
SECRET_URL = (
    "amqp://marketplace_publisher:supersecretpass@127.0.0.1:5672/marketplace_dev"
)


def _claimed_event(
    *,
    correlation_id: str | None = "corr-relay-1",
    event_type: str = "listing.moderation.rejected.v1",
    lease_expires_at: datetime | None = None,
    payload: dict[str, object] | None = None,
) -> OutboxEvent:
    eid = OutboxEventId(uuid4())
    return OutboxEvent(
        event_id=eid,
        event_type=event_type,
        routing_key=event_type,
        aggregate_type="listing",
        aggregate_id=uuid4(),
        payload=payload
        or {
            "event_id": str(eid.value),
            "event_type": event_type,
            "reason_text": "SECRET_REJECTION_TEXT",
            "internal_note": "SECRET_INTERNAL_NOTE",
            "listing_title": "SECRET_TITLE",
            "broker_url": SECRET_URL,
        },
        status=OutboxStatus.PENDING,
        created_at=NOW,
        occurred_at=NOW,
        next_attempt_at=NOW,
        correlation_id=correlation_id,
        publish_attempts=1,
        locked_by="relay-worker",
        lease_expires_at=lease_expires_at or (NOW + timedelta(seconds=30)),
    )


class _StubOutboxRepo:
    def __init__(
        self,
        claimed: tuple[OutboxEvent, ...],
        *,
        mark_ok: bool = True,
        release_ok: bool = True,
    ) -> None:
        self._claimed = claimed
        self._mark_ok = mark_ok
        self._release_ok = release_ok

    async def add(self, event: OutboxEvent) -> None:
        raise AssertionError("unused")

    async def claim_pending_batch(
        self, *, worker_id: str, now: datetime, lease_seconds: int, limit: int
    ) -> tuple[OutboxEvent, ...]:
        return self._claimed

    async def mark_published(
        self,
        *,
        event_id: OutboxEventId,
        worker_id: str,
        claimed_attempt: int,
        published_at: datetime,
    ) -> bool:
        return self._mark_ok

    async def release_lease(
        self,
        *,
        event_id: OutboxEventId,
        worker_id: str,
        claimed_attempt: int,
        next_attempt_at: datetime,
        error_code: str,
    ) -> bool:
        return self._release_ok


class _StubUoW:
    def __init__(self, repo: _StubOutboxRepo) -> None:
        self.outbox = repo
        self.committed = False

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        return None


class _StubPublisher:
    def __init__(self, results: list[PublishResult]) -> None:
        self._iter = iter(results)

    async def publish(self, event: OutboxEvent) -> PublishResult:
        return next(self._iter)


def _capture_marketplace_logs() -> tuple[
    io.StringIO, list[logging.LogRecord], logging.Handler
]:
    stream = io.StringIO()
    http_logging.configure_http_logging(level=logging.INFO, stream=stream)
    records: list[logging.LogRecord] = []

    class _Cap(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    cap = _Cap()
    logging.getLogger().addHandler(cap)
    return stream, records, cap


def test_relay_logs_accurate_outcomes_and_distinguishes_stale_fencing() -> None:
    stream, records, cap = _capture_marketplace_logs()
    try:
        ev_pub = _claimed_event(correlation_id="corr-pub")
        ev_fenced_ack = _claimed_event(correlation_id="corr-fenced-ack")
        ev_unroutable = _claimed_event(correlation_id="corr-unroutable")
        ev_unknown = _claimed_event(correlation_id="corr-unknown")
        ev_fenced_retry = _claimed_event(correlation_id="corr-fenced-retry")
        ev_expired = _claimed_event(
            correlation_id="corr-expired",
            lease_expires_at=NOW - timedelta(seconds=1),
        )

        async def run() -> None:
            cases = [
                (ev_pub, PublishResult.accepted(), True, True),
                (ev_fenced_ack, PublishResult.accepted(), False, True),
                (ev_unroutable, PublishResult.unroutable(), True, True),
                (ev_unknown, PublishResult.unknown("BROKER_TIMEOUT"), True, True),
                (ev_fenced_retry, PublishResult.unknown("BROKER_TIMEOUT"), True, False),
                (ev_expired, PublishResult.accepted(), True, True),
            ]
            for ev, pub_res, mark_ok, rel_ok in cases:
                repo = _StubOutboxRepo((ev,), mark_ok=mark_ok, release_ok=rel_ok)
                runner = OutboxRelayRunner(
                    uow_factory=lambda r=repo: _StubUoW(r),
                    publisher=_StubPublisher([pub_res]),
                    worker_id="relay-worker",
                    policy=OutboxRelayPolicy(),
                    clock=lambda: NOW,
                )
                await runner.relay_once()

        asyncio.run(run())
    finally:
        logging.getLogger().removeHandler(cap)

    out = stream.getvalue()
    assert "correlation_id=corr-pub" in out and "outcome=published" in out
    assert (
        "correlation_id=corr-fenced-ack" in out
        and "outcome=broker_accepted_stale_fenced" in out
    )
    assert "correlation_id=corr-unroutable" in out and "outcome=unroutable" in out
    assert "correlation_id=corr-unknown" in out and "error_code=BROKER_TIMEOUT" in out
    assert (
        "correlation_id=corr-fenced-retry" in out
        and "outcome=retry_stale_fenced" in out
    )
    assert (
        "correlation_id=corr-expired" in out
        and "outcome=lease_expired_before_publish" in out
    )
    # Zero payload/secret leakage in both formatted output and propagated records
    for forbidden in (
        "SECRET_REJECTION_TEXT",
        "SECRET_INTERNAL_NOTE",
        "SECRET_TITLE",
        "supersecretpass",
        SECRET_URL,
    ):
        assert forbidden not in out
        for rec in records:
            assert forbidden not in rec.getMessage()
            assert forbidden not in str(rec.__dict__)


def test_relay_correlation_isolation_concurrent_sequential_and_invalid_inputs() -> None:
    stream, _, cap = _capture_marketplace_logs()
    outer = http_logging.bind_correlation_id("outer-trace")
    try:
        ev_a = _claimed_event(correlation_id="corr-concurrent-A")
        ev_b = _claimed_event(correlation_id="corr-concurrent-B")
        ev_none = _claimed_event(correlation_id=None)
        ev_bad_id = OutboxEventId(uuid4())
        ev_bad: Any = SimpleNamespace(
            event_id=ev_bad_id,
            event_type="unexpected.secret.event",
            correlation_id="bad\nheader",
            publish_attempts=1,
        )

        async def publish_one(ev: OutboxEvent) -> None:
            repo = _StubOutboxRepo((ev,))
            runner = OutboxRelayRunner(
                uow_factory=lambda: _StubUoW(repo),
                publisher=_StubPublisher([PublishResult.accepted()]),
                worker_id="relay-worker",
                clock=lambda: NOW,
            )
            await runner.relay_once()

        async def run() -> None:
            await asyncio.gather(publish_one(ev_a), publish_one(ev_b))
            await publish_one(ev_none)
            log_relay_outcome(
                ev_bad, outcome="published", error_code="bad secret error"
            )

        asyncio.run(run())
        assert http_logging.current_correlation_id() == "outer-trace"
    finally:
        http_logging.reset_correlation_id(outer)
        logging.getLogger().removeHandler(cap)

    lines = [
        ln for ln in stream.getvalue().splitlines() if "marketplace.outbox.relay" in ln
    ]
    by_eid = {
        str(ev.event_id.value): next(ln for ln in lines if str(ev.event_id.value) in ln)
        for ev in (ev_a, ev_b, ev_none, ev_bad)
    }
    assert "correlation_id=corr-concurrent-A" in by_eid[str(ev_a.event_id.value)]
    assert "correlation_id=corr-concurrent-B" in by_eid[str(ev_b.event_id.value)]
    assert "correlation_id=- " in by_eid[str(ev_none.event_id.value)]
    assert "correlation_id=- " in by_eid[str(ev_bad.event_id.value)]
    assert "event_type=unknown_event_type" in by_eid[str(ev_bad.event_id.value)]
    assert "unexpected.secret.event" not in stream.getvalue()
    assert "bad secret error" not in stream.getvalue()


def test_relay_logging_failure_never_changes_settlement_or_commit() -> None:
    class _ExplodingHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            raise RuntimeError("logging sink exploded")

    relay_logger = logging.getLogger("marketplace.outbox.relay")
    boom = _ExplodingHandler()
    relay_logger.addHandler(boom)
    try:
        ev = _claimed_event(correlation_id="corr-boom")
        repo = _StubOutboxRepo((ev,))
        uow = _StubUoW(repo)
        runner = OutboxRelayRunner(
            uow_factory=lambda: uow,
            publisher=_StubPublisher([PublishResult.accepted()]),
            worker_id="relay-worker",
            clock=lambda: NOW,
        )
        batch = asyncio.run(runner.relay_once())
    finally:
        relay_logger.removeHandler(boom)

    assert batch.published == 1
    assert uow.committed is True
