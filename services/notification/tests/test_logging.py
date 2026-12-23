"""Tests for Notification Service standard-library sanitized logging."""

import importlib
import io
import logging
from collections import UserDict
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest

from notification import logging as nlog
from notification.delivery.domain import values as v


def test_parse_log_level_defaults_and_validates() -> None:
    assert nlog.parse_log_level(None) == logging.INFO
    assert nlog.parse_log_level("debug") == logging.DEBUG
    assert nlog.parse_log_level("Info") == logging.INFO
    assert nlog.parse_log_level("WARNING") == logging.WARNING
    assert nlog.parse_log_level("error") == logging.ERROR
    assert nlog.parse_log_level("CRITICAL") == logging.CRITICAL


@pytest.mark.parametrize("bad", ["", " ", "TRACE", "INFО", "INFO\n", 10, True])
def test_parse_log_level_rejects_invalid_values(bad: object) -> None:
    with pytest.raises(ValueError) as exc_info:
        nlog.parse_log_level(cast(Any, bad))
    assert exc_info.value.args == ("NOTIFICATION_LOG_LEVEL",)


def test_correlation_context_validates_and_resets() -> None:
    assert nlog.active_correlation_id() is None
    assert nlog.current_correlation_id() == "-"
    token = nlog.bind_correlation_id("corr-123.ok_1")
    try:
        assert nlog.active_correlation_id() == "corr-123.ok_1"
        assert nlog.current_correlation_id() == "corr-123.ok_1"
    finally:
        nlog.reset_correlation_id(token)
    assert nlog.active_correlation_id() is None
    assert nlog.current_correlation_id() == "-"


@pytest.mark.parametrize(
    "bad_corr", ["", "has space", "line\nbreak", "a" * 65, "bot123:secret", "кириллица"]
)
def test_bind_correlation_id_rejects_unvalidated_identifiers(bad_corr: str) -> None:
    with pytest.raises(v.NotificationValidationError):
        nlog.bind_correlation_id(bad_corr)
    assert nlog.active_correlation_id() is None


def test_configure_logging_replaces_handler_and_clamps_httpx_at_debug() -> None:
    first_stream = io.StringIO()
    second_stream = io.StringIO()
    logger = nlog.configure_notification_logging(
        level=logging.DEBUG, stream=first_stream
    )
    logger = nlog.configure_notification_logging(
        level=logging.DEBUG, stream=second_stream
    )
    named = [h for h in logger.handlers if h.name == "notification.operational"]
    assert len(named) == 1
    assert logging.getLogger("httpx").level >= logging.WARNING
    assert logging.getLogger("httpcore").level >= logging.WARNING

    root = logging.getLogger()
    root_stream = io.StringIO()
    root_handler = logging.StreamHandler(root_stream)
    prev_root_level = root.level
    root.setLevel(logging.DEBUG)
    root.addHandler(root_handler)
    try:
        secret = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234"
        logging.getLogger("httpx").info(
            "HTTP Request: POST https://api.telegram.org/bot%s/sendMessage", secret
        )
        logging.getLogger("httpcore").debug(
            "send_request_headers https://api.telegram.org/bot%s/sendMessage", secret
        )
    finally:
        root.removeHandler(root_handler)
        root.setLevel(prev_root_level)
        root_handler.close()

    assert secret not in first_stream.getvalue()
    assert secret not in second_stream.getvalue()
    assert secret not in root_stream.getvalue()


def test_log_delivery_event_strict_p5_allowlist_and_distinct_events() -> None:
    stream = io.StringIO()
    nlog.configure_notification_logging(level=logging.DEBUG, stream=stream)
    event_id = v.SourceEventId(uuid4())
    job_id = v.NotificationJobId(uuid4())
    attempt_id = v.DeliveryAttemptId(uuid4())
    retry_at = datetime(2026, 12, 23, 3, 4, 5, tzinfo=UTC)

    nlog.log_delivery_event(
        nlog.NotificationLogEvent.TELEGRAM_SEND_THROTTLED,
        correlation_id="corr-throttle-1",
        job_id=job_id,
        attempt_id=attempt_id,
        attempt_number=1,
        category=v.NotificationCategory.LISTING_MODERATION_REJECTED,
    )
    nlog.log_delivery_event(
        nlog.NotificationLogEvent.OPERATIONAL_ESCALATION,
        correlation_id="corr-esc-1",
        event_id=event_id,
        job_id=job_id,
        attempt_id=attempt_id,
        attempt_number=2,
        category=v.NotificationCategory.LISTING_MODERATION_APPROVED,
        outcome=v.DeliveryOutcome.RECOVERABLE_FAILURE,
        outcome_code="TELEGRAM_BOT_AUTH_FAILED",
        next_retry_at=retry_at,
    )

    lines = [line for line in stream.getvalue().splitlines() if line]
    assert len(lines) == 2
    assert "notification.delivery.telegram_send_throttled" in lines[0]
    assert "correlation_id=corr-throttle-1" in lines[0]
    assert f"job_id={job_id.value}" in lines[0]
    assert f"attempt_id={attempt_id.value}" in lines[0]
    assert "attempt_number=1" in lines[0]
    assert "category=listing.moderation.rejected.v1" in lines[0]

    assert "ERROR notification.delivery.operational_escalation" in lines[1]
    assert "correlation_id=corr-esc-1" in lines[1]
    assert f"event_id={event_id.value}" in lines[1]
    assert "outcome=recoverable_failure" in lines[1]
    assert "outcome_code=TELEGRAM_BOT_AUTH_FAILED" in lines[1]
    assert "next_retry_at=2026-12-23T03:04:05Z" in lines[1]

    forbidden_keys = ("escalate=", "throttled_ms=", "retry_after_seconds=")
    for line in lines:
        for key in forbidden_keys:
            assert key not in line


def test_log_delivery_event_sanitizes_invalid_fields_without_leaking() -> None:
    stream = io.StringIO()
    nlog.configure_notification_logging(level=logging.DEBUG, stream=stream)
    nlog.log_delivery_event(
        nlog.NotificationLogEvent.TELEGRAM_UNKNOWN_OUTCOME,
        correlation_id="bad corr with secret token",
        outcome_code="raw error: https://api.telegram.org/bot1:secret",
    )
    output = stream.getvalue()
    assert "correlation_id=-" in output
    assert "secret" not in output
    assert "outcome_code=" not in output


def test_redaction_under_debug_propagated_httpx_exception_and_cleanup_failure() -> None:
    stream = io.StringIO()
    nlog.configure_notification_logging(level=logging.DEBUG, stream=stream)
    root = logging.getLogger()
    root_stream = io.StringIO()
    root_handler = logging.StreamHandler(root_stream)
    root_handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    prev_root_level = root.level
    root.setLevel(logging.DEBUG)
    root.addHandler(root_handler)
    secret_token = "987654321:SECRET_BOT_TOKEN_1234567890"
    bearer = "super-secret-bearer-token-99"
    delivery_logger = logging.getLogger("notification.delivery.telegram_transport")
    try:
        try:
            raise httpx.ReadError(
                f"read failed on https://api.telegram.org/bot{secret_token}/sendMessage"
            )
        except httpx.ReadError:
            delivery_logger.debug(
                "cleanup failed for https://api.telegram.org/bot%s/sendMessage\n"
                "Authorization: Bearer %s",
                secret_token,
                bearer,
                exc_info=True,
            )
    finally:
        root.removeHandler(root_handler)
        root.setLevel(prev_root_level)
        root_handler.close()

    for captured in (stream.getvalue(), root_stream.getvalue()):
        assert secret_token not in captured
        assert bearer not in captured
        assert "Traceback" not in captured
        assert "ReadError" not in captured
        assert "\r" not in captured
        assert len(captured.strip().splitlines()) == 1


@pytest.mark.parametrize(
    "token",
    [
        "1:ABCDEFGHIJKLMNOPQRST",
        "123456789:ABCDEFGHIJKLMNOPQRS-",
        "123456789:ABCDEFGHIJKLMNOPQR--",
        "123456789:--------------------",
    ],
)
def test_f7_valid_bot_tokens_including_hyphens_and_min_length_redacted(
    token: str,
) -> None:
    formatter = nlog.SanitizingFormatter()
    record = logging.LogRecord(
        name="notification.test",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="raw token %s and url https://api.telegram.org/bot%s/sendMessage",
        args=(token, token),
        exc_info=None,
    )
    formatted = formatter.format(record)
    assert token not in formatted
    assert "[REDACTED_BOT_TOKEN]" in formatted
    assert "/bot[REDACTED]/sendMessage" in formatted

    stream = io.StringIO()
    nlog.configure_notification_logging(level=logging.DEBUG, stream=stream)
    root = logging.getLogger()
    root_stream = io.StringIO()
    root_handler = logging.StreamHandler(root_stream)
    prev_root_level = root.level
    root.setLevel(logging.DEBUG)
    root.addHandler(root_handler)
    try:
        logging.getLogger("notification.delivery.f7_probe").warning("token=%s", token)
    finally:
        root.removeHandler(root_handler)
        root.setLevel(prev_root_level)
        root_handler.close()

    assert token not in stream.getvalue()
    assert token not in root_stream.getvalue()


def test_f8_sanitizes_preexisting_handlers_new_child_handlers_and_structured_root() -> (
    None
):
    preexisting_logger = logging.getLogger("notification")
    preexisting_stream = io.StringIO()
    preexisting_handler = logging.StreamHandler(preexisting_stream)
    preexisting_logger.addHandler(preexisting_handler)

    existing_child = logging.getLogger("notification.delivery.f8_existing_child")
    existing_child_stream = io.StringIO()
    existing_child_handler = logging.StreamHandler(existing_child_stream)
    existing_child.addHandler(existing_child_handler)

    notif_stream = io.StringIO()
    nlog.configure_notification_logging(level=logging.DEBUG, stream=notif_stream)

    new_child = logging.getLogger("notification.delivery.f8_brand_new_child")
    new_child_stream = io.StringIO()
    new_child_handler = logging.StreamHandler(new_child_stream)
    new_child.addHandler(new_child_handler)

    captured_records: list[logging.LogRecord] = []

    class _CaptureHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured_records.append(record)

    root = logging.getLogger()
    root_capture = _CaptureHandler()
    prev_root_level = root.level
    root.setLevel(logging.DEBUG)
    root.addHandler(root_capture)

    unrelated_logger = logging.getLogger("unrelated_service.f8_probe")
    unrelated_records: list[logging.LogRecord] = []

    class _UnrelatedCapture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            unrelated_records.append(record)

    unrelated_handler = _UnrelatedCapture()
    unrelated_logger.addHandler(unrelated_handler)
    unrelated_logger.setLevel(logging.INFO)
    unrelated_logger.propagate = False

    secret_token = "555123456:HYPHEN_SECRET_TOKEN-"
    private_exc = RuntimeError("private user phone +79990001122")
    try:
        existing_child.warning(
            "POST https://api.telegram.org/bot%s/sendMessage failed: %s",
            secret_token,
            private_exc,
            extra={
                "destination_id": 777888999,
                "reason_text": "Private moderator rejection text",
                "outcome_code": "bad:secret",
            },
        )
        new_child.warning(
            "child error %s for https://api.telegram.org/bot%s/sendMessage",
            private_exc,
            secret_token,
            extra={"destination_id": 111222333, "reason_text": "Private text"},
        )
        logging.getLogger("notification.delivery.infrastructure.consumer").warning(
            "notification.consumer.broker_failure outcome_code=%s",
            "TRANSIENT_BROKER_FAILURE",
        )
        unrelated_logger.info("custom message ok", extra={"custom_key": "kept"})
    finally:
        preexisting_logger.removeHandler(preexisting_handler)
        preexisting_handler.close()
        existing_child.removeHandler(existing_child_handler)
        existing_child_handler.close()
        new_child.removeHandler(new_child_handler)
        new_child_handler.close()
        root.removeHandler(root_capture)
        root.setLevel(prev_root_level)
        unrelated_logger.removeHandler(unrelated_handler)

    for text in (
        preexisting_stream.getvalue(),
        existing_child_stream.getvalue(),
        new_child_stream.getvalue(),
        notif_stream.getvalue(),
    ):
        assert secret_token not in text
        assert "+79990001122" not in text
        assert "Private moderator" not in text
        assert "Private text" not in text

    assert (
        "notification.consumer.broker_failure outcome_code=TRANSIENT_BROKER_FAILURE"
        in notif_stream.getvalue()
    )

    assert len(captured_records) == 3
    for rec in captured_records:
        assert not hasattr(rec, "destination_id")
        assert not hasattr(rec, "reason_text")
        assert getattr(rec, "outcome_code", None) != "bad:secret"
        assert secret_token not in rec.getMessage()
        assert "+79990001122" not in rec.getMessage()

    assert len(unrelated_records) == 1
    assert unrelated_records[0].getMessage() == "custom message ok"
    assert getattr(unrelated_records[0], "custom_key", None) == "kept"


def test_f8_new_child_with_propagate_false_and_late_existing_child_handler() -> None:
    existing_child = logging.getLogger("notification.delivery.f8_late_existing")
    notif_stream = io.StringIO()
    nlog.configure_notification_logging(level=logging.DEBUG, stream=notif_stream)

    late_existing_stream = io.StringIO()
    late_existing_handler = logging.StreamHandler(late_existing_stream)
    existing_child.addHandler(late_existing_handler)

    isolated_child = logging.getLogger("notification.delivery.f8_isolated_child")
    isolated_child.propagate = False
    isolated_records: list[logging.LogRecord] = []

    class _IsoCapture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            isolated_records.append(record)

    isolated_handler = _IsoCapture()
    isolated_child.addHandler(isolated_handler)
    secret = "777654321:ISOLATED_HYPHEN_TOK-"
    try:
        existing_child.warning("late leak %s", secret, extra={"destination_id": 55})
        isolated_child.warning(
            "isolated leak https://api.telegram.org/bot%s/sendMessage",
            secret,
            extra={"reason_text": "private rejection", "destination_id": 66},
        )
    finally:
        existing_child.removeHandler(late_existing_handler)
        late_existing_handler.close()
        isolated_child.removeHandler(isolated_handler)
        isolated_child.propagate = True

    assert secret not in late_existing_stream.getvalue()
    assert secret not in notif_stream.getvalue()
    assert len(isolated_records) == 1
    assert secret not in isolated_records[0].getMessage()
    assert not hasattr(isolated_records[0], "reason_text")
    assert not hasattr(isolated_records[0], "destination_id")


def test_f10_custom_log_record_factory_cannot_bypass_p5_scrubbing() -> None:
    from notification import log_sanitization as ls

    orig_factory = logging.getLogRecordFactory()

    def _injecting_factory(*args: object, **kwargs: object) -> logging.LogRecord:
        record = orig_factory(*args, **kwargs)
        record.destination_id = 999888777
        record.reason_text = "Factory injected private text"
        return record

    captured: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(record)

    root = logging.getLogger()
    capture_handler = _Capture()
    prev_root_level = root.level
    root.setLevel(logging.DEBUG)
    root.addHandler(capture_handler)
    try:
        logging.setLogRecordFactory(_injecting_factory)
        importlib.reload(ls)
        nlog.configure_notification_logging(level=logging.DEBUG, stream=io.StringIO())
        logging.getLogger("notification.delivery.f10_probe").warning(
            "outcome_code=TELEGRAM_BOT_AUTH_FAILED"
        )
    finally:
        logging.setLogRecordFactory(orig_factory)
        importlib.reload(ls)
        root.removeHandler(capture_handler)
        root.setLevel(prev_root_level)

    assert len(captured) == 1
    assert not hasattr(captured[0], "destination_id")
    assert not hasattr(captured[0], "reason_text")


def test_f11_shared_handler_preserves_unrelated_service_logs() -> None:
    records: list[logging.LogRecord] = []

    class _SharedCapture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    shared = _SharedCapture()
    notif_logger = logging.getLogger("notification")
    unrelated_logger = logging.getLogger("unrelated_service.f11_shared")
    unrelated_logger.setLevel(logging.DEBUG)
    unrelated_logger.propagate = False
    notif_logger.addHandler(shared)
    unrelated_logger.addHandler(shared)
    try:
        nlog.configure_notification_logging(level=logging.DEBUG, stream=io.StringIO())
        try:
            raise ValueError("unrelated failure detail")
        except ValueError:
            unrelated_logger.error(
                "unrelated message kept",
                extra={"custom_field": "keep-me"},
                exc_info=True,
            )
        logging.getLogger("notification.delivery.f11_probe").warning(
            "private leak", extra={"destination_id": 42}
        )
    finally:
        notif_logger.removeHandler(shared)
        unrelated_logger.removeHandler(shared)

    unrelated_recs = [r for r in records if r.name == "unrelated_service.f11_shared"]
    notif_recs = [r for r in records if r.name == "notification.delivery.f11_probe"]
    assert len(unrelated_recs) == 1
    assert unrelated_recs[0].getMessage() == "unrelated message kept"
    assert getattr(unrelated_recs[0], "custom_field", None) == "keep-me"
    assert unrelated_recs[0].exc_info is not None

    assert len(notif_recs) == 1
    assert notif_recs[0].getMessage() == "[redacted_log_message]"
    assert not hasattr(notif_recs[0], "destination_id")


def test_f12_rejects_exception_args_and_unapproved_consumer_events() -> None:
    stream = io.StringIO()
    nlog.configure_notification_logging(level=logging.DEBUG, stream=stream)
    probe = logging.getLogger("notification.delivery.f12_probe")

    probe.warning("notification.consumer.%s", RuntimeError("private_payload"))
    probe.warning("outcome_code=%s", RuntimeError("private_payload"))
    probe.warning("outcome_code=%(err)s", {"err": RuntimeError("private_payload")})
    probe.warning(
        "outcome_code=%(err)s",
        MappingProxyType({"err": RuntimeError("private_mapping_proxy")}),
    )
    probe.warning(
        "outcome_code=%(err)s",
        UserDict({"err": RuntimeError("private_user_dict")}),
    )
    probe.warning(RuntimeError("outcome_code=private_payload"))
    probe.warning("notification.consumer.unapproved_custom_event")
    probe.warning(
        "notification.consumer.permanently_rejected outcome_code=MALFORMED_ENVELOPE"
    )
    probe.warning("notification.consumer.post_ack_reload_failed")
    nlog.log_delivery_event(
        nlog.NotificationLogEvent.TELEGRAM_RECOVERABLE_FAILURE,
        correlation_id="corr-f12",
        outcome=v.DeliveryOutcome.RECOVERABLE_FAILURE,
        outcome_code="TELEGRAM_RATE_LIMITED",
    )

    output = stream.getvalue()
    assert "private_payload" not in output
    assert "private_mapping_proxy" not in output
    assert "private_user_dict" not in output
    assert "unapproved_custom_event" not in output
    assert (
        "notification.consumer.permanently_rejected outcome_code=MALFORMED_ENVELOPE"
        in output
    )
    assert "notification.consumer.post_ack_reload_failed" in output
    assert "outcome_code=TELEGRAM_RATE_LIMITED" in output
