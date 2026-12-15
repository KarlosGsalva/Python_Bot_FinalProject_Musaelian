"""Validation, immutability and dependency boundaries for Marketplace outbox intent."""

import ast
import subprocess
import sys
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any
from uuid import UUID

import pytest

from marketplace.outbox.domain import (
    OutboxEvent,
    OutboxEventId,
    OutboxStatus,
    OutboxValidationError,
    create_pending_outbox_event,
)

NOW = datetime(2026, 12, 15, tzinfo=UTC)
LATER = NOW + timedelta(minutes=1)
EVENT_ID = OutboxEventId(UUID(int=1))
AGGREGATE_ID = UUID(int=2)


@pytest.fixture
def pending() -> OutboxEvent:
    return create_pending_outbox_event(
        event_id=EVENT_ID,
        event_type=" listing.availability.changed.v1 ",
        aggregate_type=" LISTING ",
        aggregate_id=AGGREGATE_ID,
        routing_key=" listing.availability.changed.v1 ",
        payload={},
        occurred_at=NOW,
    )


def test_pending_defaults_and_explicit_created_time(pending: OutboxEvent) -> None:
    assert pending.event_id == EVENT_ID
    assert pending.aggregate_id == AGGREGATE_ID
    assert (
        pending.event_type == pending.routing_key == "listing.availability.changed.v1"
    )
    assert pending.aggregate_type == "LISTING"
    assert pending.occurred_at == pending.created_at == pending.next_attempt_at == NOW
    assert pending.status is OutboxStatus.PENDING
    assert pending.status.value == "PENDING"
    assert pending.publish_attempts == 0
    assert pending.correlation_id is pending.published_at is None
    assert (
        pending.locked_by is pending.lease_expires_at is pending.last_error_code is None
    )

    created = create_pending_outbox_event(
        event_id=EVENT_ID,
        event_type="event",
        aggregate_type="aggregate",
        aggregate_id=AGGREGATE_ID,
        routing_key="key",
        payload={"ready": True},
        occurred_at=NOW,
        created_at=LATER,
        correlation_id="Req_0.x-9",
    )
    assert created.occurred_at == NOW
    assert created.created_at == created.next_attempt_at == LATER
    assert created.correlation_id == "Req_0.x-9"
    assert created.payload == {"ready": True}


def test_event_id_requires_uuid_and_is_frozen_and_slotted() -> None:
    with pytest.raises(OutboxValidationError, match="UUID"):
        OutboxEventId("1")  # ty: ignore[invalid-argument-type]
    with pytest.raises(FrozenInstanceError):
        EVENT_ID.value = AGGREGATE_ID  # ty: ignore[invalid-assignment]
    assert EVENT_ID == OutboxEventId(UUID(int=1))
    assert EVENT_ID != OutboxEventId(UUID(int=2))
    assert not hasattr(EVENT_ID, "__dict__")


def test_payload_snapshot_is_read_only_and_excluded_from_repr(
    pending: OutboxEvent,
) -> None:
    nested = {"private": "hidden payload value"}
    items = [nested, None, 2, 1.5, True]
    source = {"items": items}
    event = replace(pending, payload=MappingProxyType(source))
    nested["private"] = "changed"
    items.clear()
    source.clear()

    assert isinstance(event.payload, MappingProxyType)
    assert event.payload == {
        "items": ({"private": "hidden payload value"}, None, 2, 1.5, True)
    }
    with pytest.raises(TypeError):
        event.payload["other"] = "new"  # ty: ignore[invalid-assignment]
    with pytest.raises(TypeError):
        event.payload["items"][0]["private"] = "new"
    with pytest.raises(FrozenInstanceError):
        event.payload = {}  # ty: ignore[invalid-assignment]
    assert not hasattr(event, "__dict__")
    assert "payload" not in repr(event)
    assert "hidden payload value" not in repr(event)


@pytest.mark.parametrize(
    "payload",
    (
        None,
        [],
        {1: "not a string key"},
        {"items": [{1: "nested key"}]},
        {"items": {1, 2}},
        {"items": [UUID(int=3)]},
        {"items": [float("nan")]},
        {"items": (float("inf"),)},
    ),
)
def test_rejects_non_json_objects(pending: OutboxEvent, payload: object) -> None:
    with pytest.raises(OutboxValidationError, match="payload"):
        replace(pending, payload=payload)


def test_rejects_circular_json(pending: OutboxEvent) -> None:
    payload: dict[str, Any] = {}
    payload["self"] = payload
    with pytest.raises(OutboxValidationError, match="payload"):
        replace(pending, payload=payload)


@pytest.mark.parametrize(
    ("field", "limit", "extras"),
    (
        ("event_type", 64, {}),
        ("aggregate_type", 32, {}),
        ("routing_key", 64, {}),
        ("last_error_code", 64, {}),
        ("locked_by", 64, {"publish_attempts": 1, "lease_expires_at": LATER}),
    ),
)
def test_labels_are_trimmed_and_bounded(
    pending: OutboxEvent, field: str, limit: int, extras: dict[str, Any]
) -> None:
    for value in (1, " \t\n ", "x" * (limit + 1)):
        with pytest.raises(OutboxValidationError, match=field):
            replace(pending, **extras, **{field: value})
    if field in {"event_type", "aggregate_type", "routing_key"}:
        with pytest.raises(OutboxValidationError, match=field):
            replace(pending, **{field: None})
    event = replace(pending, **extras, **{field: f"  {'x' * limit}\t"})
    assert getattr(event, field) == "x" * limit


@pytest.mark.parametrize("value", (1, "", "x" * 65, "with space", "é", "abc\n"))
def test_correlation_id_must_match_contract(
    pending: OutboxEvent, value: object
) -> None:
    with pytest.raises(OutboxValidationError, match="correlation_id"):
        replace(pending, correlation_id=value)
    assert replace(pending, correlation_id="x" * 64).correlation_id == "x" * 64


@pytest.mark.parametrize(
    "name",
    (
        "occurred_at",
        "created_at",
        "next_attempt_at",
        "published_at",
        "lease_expires_at",
    ),
)
@pytest.mark.parametrize(
    "value",
    (
        "2026-12-15",
        NOW.replace(tzinfo=None),
        NOW.astimezone(timezone(timedelta(hours=2))),
    ),
)
def test_timestamps_must_be_utc(pending: OutboxEvent, name: str, value: object) -> None:
    with pytest.raises(OutboxValidationError, match=name):
        replace(pending, **{name: value})


@pytest.mark.parametrize("name", ("occurred_at", "created_at", "next_attempt_at"))
def test_required_timestamps_reject_none(pending: OutboxEvent, name: str) -> None:
    with pytest.raises(OutboxValidationError, match=name):
        replace(pending, **{name: None})


@pytest.mark.parametrize("count", (True, -1, 1.0, "1"))
def test_attempt_count_is_a_nonnegative_strict_int(
    pending: OutboxEvent, count: object
) -> None:
    with pytest.raises(OutboxValidationError, match="publish_attempts"):
        replace(pending, publish_attempts=count)


@pytest.mark.parametrize(
    ("changes", "message"),
    (
        ({"event_id": UUID(int=3)}, "event_id"),
        ({"aggregate_id": "listing-3"}, "aggregate_id"),
        ({"status": "PENDING"}, "status"),
        ({"published_at": NOW}, "PENDING"),
        ({"status": OutboxStatus.PUBLISHED, "publish_attempts": 1}, "PUBLISHED"),
        ({"status": OutboxStatus.PUBLISHED, "published_at": NOW}, "PUBLISHED"),
        (
            {
                "status": OutboxStatus.PUBLISHED,
                "published_at": NOW,
                "publish_attempts": 1,
                "locked_by": "worker",
                "lease_expires_at": LATER,
            },
            "PUBLISHED",
        ),
        ({"locked_by": "worker", "publish_attempts": 1}, "lease"),
        ({"lease_expires_at": LATER, "publish_attempts": 1}, "lease"),
        ({"locked_by": "worker", "lease_expires_at": LATER}, "lease"),
    ),
)
def test_rejects_invalid_event_state(
    pending: OutboxEvent, changes: dict[str, Any], message: str
) -> None:
    with pytest.raises(OutboxValidationError, match=message):
        replace(pending, **changes)


def test_valid_lease_backoff_and_published_states(pending: OutboxEvent) -> None:
    leased = replace(
        pending, locked_by="relay-1", lease_expires_at=LATER, publish_attempts=1
    )
    assert leased.locked_by == "relay-1"
    assert leased.lease_expires_at == LATER
    released = replace(
        leased,
        locked_by=None,
        lease_expires_at=None,
        next_attempt_at=LATER,
        last_error_code="ROUTING_FAILED",
    )
    published = replace(
        released,
        status=OutboxStatus.PUBLISHED,
        published_at=LATER,
        last_error_code=None,
    )
    assert published.status.value == "PUBLISHED"
    assert published.publish_attempts == 1
    assert published.event_id == leased.event_id == pending.event_id


def test_outbox_core_imports_only_stdlib_and_its_domain() -> None:
    source = Path(__file__).resolve().parents[2] / "src"
    program = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from marketplace.outbox.domain import OutboxEvent; "
        "from marketplace.outbox.application import OutboxRepository"
    )
    subprocess.run(
        [sys.executable, "-E", "-B", "-S", "-c", program, str(source)], check=True
    )
    for name in ("domain", "application"):
        path = source / "marketplace" / "outbox" / f"{name}.py"
        allowed = {"marketplace.outbox.domain"} if name == "application" else set()
        for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0 and node.module is not None
                assert all(not alias.name.startswith("_") for alias in node.names)
                modules = [node.module]
            else:
                continue
            for module in modules:
                assert (
                    module.split(".")[0] in sys.stdlib_module_names or module in allowed
                )
