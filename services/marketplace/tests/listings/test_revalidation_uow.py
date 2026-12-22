"""Infrastructure-free unit tests for revalidation PostgreSQL repository and UoW."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import Any, cast
from uuid import uuid4

import pytest
from psycopg.types.datetime import TimestamptzLoader
from psycopg.types.json import JsonbBinaryLoader, JsonbLoader
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import (
    DataError,
    MultipleResultsFound,
    OperationalError,
    StatementError,
)

from marketplace.listings.application.revalidation import (
    ModerationNotificationRevalidationService,
)
from marketplace.listings.application.revalidation_ports import (
    CorruptedRevalidationStateError,
    NotificationCategory,
    RevalidationRequest,
    RevalidationStorageUnavailableError,
    RevalidationValidationError,
)
from marketplace.listings.infrastructure.revalidation_repository import (
    _SNAPSHOT_QUERY,
    PostgresNotificationRevalidationRepository,
)
from marketplace.listings.infrastructure.revalidation_uow import (
    PostgresNotificationRevalidationUnitOfWork,
)


class _NullOffsetTz(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, dt: datetime | None) -> str | None:
        return "NULL"


class _FakeResult:
    def __init__(
        self, row: dict[str, object] | None = None, *, error: Exception | None = None
    ) -> None:
        self._row = row
        self._error = error

    def mappings(self) -> _FakeResult:
        return self

    def one_or_none(self) -> dict[str, object] | None:
        if self._error is not None:
            raise self._error
        return self._row


class _FakeSession:
    def __init__(
        self,
        *,
        begin_gate: asyncio.Event | None = None,
        begin_started: asyncio.Event | None = None,
        begin_error: BaseException | None = None,
        execute_error: BaseException | None = None,
        rollback_gate: asyncio.Event | None = None,
        rollback_started: asyncio.Event | None = None,
        rollback_error: BaseException | None = None,
        close_gate: asyncio.Event | None = None,
        close_started: asyncio.Event | None = None,
        close_error: BaseException | None = None,
        row: dict[str, object] | None = None,
        one_or_none_error: Exception | None = None,
    ) -> None:
        self._begin_gate = begin_gate
        self._begin_started = begin_started
        self._begin_error = begin_error
        self._execute_error = execute_error
        self._rollback_gate = rollback_gate
        self._rollback_started = rollback_started
        self._rollback_error = rollback_error
        self._close_gate = close_gate
        self._close_started = close_started
        self._close_error = close_error
        self._row = row
        self._one_or_none_error = one_or_none_error
        self._in_tx = False
        self.rolled_back = False
        self.closed = False
        self.executed: list[object] = []

    def in_transaction(self) -> bool:
        return self._in_tx

    async def begin(self) -> None:
        if self._begin_started is not None:
            self._begin_started.set()
        if self._begin_gate is not None:
            await self._begin_gate.wait()
        if self._begin_error is not None:
            raise self._begin_error
        self._in_tx = True

    async def execute(self, stmt: object) -> _FakeResult:
        self.executed.append(stmt)
        if self._execute_error is not None:
            raise self._execute_error
        return _FakeResult(self._row, error=self._one_or_none_error)

    async def rollback(self) -> None:
        if self._rollback_started is not None:
            self._rollback_started.set()
        if self._rollback_gate is not None:
            await self._rollback_gate.wait()
        self.rolled_back = True
        self._in_tx = False
        if self._rollback_error is not None:
            raise self._rollback_error

    async def close(self) -> None:
        if self._close_started is not None:
            self._close_started.set()
        if self._close_gate is not None:
            await self._close_gate.wait()
        self.closed = True
        if self._close_error is not None:
            raise self._close_error


def _sample_row(
    *,
    terms_at: object = datetime(2026, 12, 22, 14, 0, tzinfo=UTC),
    privacy_at: object = datetime(2026, 12, 22, 14, 0, tzinfo=UTC),
) -> dict[str, object]:
    eid, lid, uid, did, sid = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    return {
        "outbox_event_id": eid,
        "outbox_event_type": "listing.moderation.approved.v1",
        "outbox_aggregate_type": "LISTING",
        "outbox_aggregate_id": lid,
        "outbox_routing_key": "listing.moderation.approved.v1",
        "outbox_payload": {},
        "decision_id": did,
        "decision_submission_id": sid,
        "decision_listing_id": lid,
        "decision_content_version": 1,
        "decision_outcome": "APPROVED",
        "decision_reason_code": None,
        "decision_reason_text": None,
        "submission_id": sid,
        "submission_listing_id": lid,
        "submission_owner_user_id": uid,
        "submission_content_version": 1,
        "submission_status": "APPROVED",
        "submission_title": "Drill",
        "listing_id": lid,
        "listing_owner_user_id": uid,
        "listing_title": "Drill",
        "listing_status": "APPROVED",
        "listing_content_version": 1,
        "listing_approved_content_version": 1,
        "listing_is_active": True,
        "listing_is_restricted": False,
        "user_id": uid,
        "telegram_user_id": 123456,
        "current_terms_version": "terms-v1",
        "current_terms_accepted_at": terms_at,
        "current_privacy_version": "privacy-v1",
        "current_privacy_acknowledged_at": privacy_at,
    }


def test_compiled_snapshot_query_excludes_private_and_internal_columns() -> None:
    sql = str(_SNAPSHOT_QUERY.compile(dialect=postgresql.dialect())).lower()
    for forbidden in (
        "internal_note",
        "latitude",
        "longitude",
        "email",
        "phone",
        "telegram_username",
    ):
        assert forbidden not in sql
    assert "jsonb_typeof" in sql


def test_repository_validates_event_id_timestamps_and_errors() -> None:
    session = _FakeSession()
    repo = PostgresNotificationRevalidationRepository(cast(Any, session))
    with pytest.raises(RevalidationValidationError):
        asyncio.run(repo.get_moderation_snapshot(cast(Any, "not-a-uuid")))

    eid = uuid4()
    assert asyncio.run(repo.get_moderation_snapshot(eid)) is None

    # Non-UTC tz-aware timestamps normalize to UTC.
    plus2 = datetime(2026, 12, 22, 14, 30, tzinfo=UTC).astimezone(
        timezone(timedelta(hours=2))
    )
    row = _sample_row(terms_at=plus2, privacy_at=plus2)
    repo_tz = PostgresNotificationRevalidationRepository(
        cast(Any, _FakeSession(row=row))
    )
    snap = asyncio.run(repo_tz.get_moderation_snapshot(eid))
    assert snap is not None
    assert snap.current_terms_accepted_at is not None
    assert snap.current_terms_accepted_at == datetime(2026, 12, 22, 14, 30, tzinfo=UTC)
    assert snap.current_terms_accepted_at.tzinfo is UTC
    assert snap.current_privacy_acknowledged_at is not None
    assert snap.current_privacy_acknowledged_at.tzinfo is UTC

    # Naive and null-offset timestamps raise CorruptedRevalidationStateError.
    for bad_ts in (
        datetime(2026, 12, 22, 14, 0),
        datetime(2026, 12, 22, 14, 0, tzinfo=_NullOffsetTz()),
    ):
        repo_bad = PostgresNotificationRevalidationRepository(
            cast(Any, _FakeSession(row=_sample_row(terms_at=bad_ts)))
        )
        with pytest.raises(CorruptedRevalidationStateError):
            asyncio.run(repo_bad.get_moderation_snapshot(eid))

    # MultipleResultsFound -> CorruptedRevalidationStateError; transient -> StorageUnavailable.
    repo_multi = PostgresNotificationRevalidationRepository(
        cast(Any, _FakeSession(one_or_none_error=MultipleResultsFound("dup")))
    )
    with pytest.raises(CorruptedRevalidationStateError):
        asyncio.run(repo_multi.get_moderation_snapshot(eid))

    for err in (
        OperationalError("stmt", {}, Exception("down")),
        OSError("reset"),
        TimeoutError("timed out"),
    ):
        repo_err = PostgresNotificationRevalidationRepository(
            cast(Any, _FakeSession(execute_error=err))
        )
        with pytest.raises(RevalidationStorageUnavailableError):
            asyncio.run(repo_err.get_moderation_snapshot(eid))


def test_repository_translates_decoding_and_data_errors_as_corrupted() -> None:
    eid = uuid4()

    # Reproduce real psycopg3 loader failures for 5,000-digit JSONB and infinity timestamp.
    with pytest.raises(ValueError) as json_exc_info:
        JsonbLoader(0, None).load(b'{"n": ' + b"9" * 5000 + b"}")
    with pytest.raises(ValueError) as jsonb_exc_info:
        JsonbBinaryLoader(0, None).load(b'\x01{"n": ' + b"9" * 5000 + b"}")
    with pytest.raises(Exception) as ts_exc_info:
        TimestamptzLoader(0, None).load(b"infinity")

    pg_ts_error = ts_exc_info.value
    sa_ts_error = DataError("stmt", {}, pg_ts_error)

    for err in (
        json_exc_info.value,
        jsonb_exc_info.value,
        sa_ts_error,
        pg_ts_error,
        OverflowError("int too large"),
        RecursionError("max depth"),
        StatementError("bad", "SELECT 1", {}, ValueError("secret decode detail")),
    ):
        for fake in (
            _FakeSession(execute_error=err),
            _FakeSession(one_or_none_error=err),
        ):
            repo = PostgresNotificationRevalidationRepository(cast(Any, fake))
            with pytest.raises(CorruptedRevalidationStateError) as caught:
                asyncio.run(repo.get_moderation_snapshot(eid))
            assert caught.value.__cause__ is None
            assert "secret" not in str(caught.value).lower()
            assert "5000" not in str(caught.value)
            assert "infinity" not in str(caught.value).lower()

    # Boundary non-UTC timestamp overflowing UTC conversion -> CorruptedRevalidationStateError.
    overflow_ts = datetime(9999, 12, 31, 23, 30, tzinfo=timezone(timedelta(hours=-2)))
    repo_overflow = PostgresNotificationRevalidationRepository(
        cast(Any, _FakeSession(row=_sample_row(terms_at=overflow_ts)))
    )
    with pytest.raises(CorruptedRevalidationStateError) as caught_ts:
        asyncio.run(repo_overflow.get_moderation_snapshot(eid))
    assert caught_ts.value.__cause__ is None


def test_uow_lifecycle_guards_factory_recovery_and_sequential_reuse() -> None:
    with pytest.raises(TypeError):
        PostgresNotificationRevalidationUnitOfWork(cast(Any, "not-callable"))

    sessions: list[_FakeSession] = []
    fail_first = True

    def factory(*, autobegin: bool) -> _FakeSession:
        nonlocal fail_first
        assert autobegin is False
        if fail_first:
            fail_first = False
            raise RuntimeError("pool init failed")
        s = _FakeSession()
        sessions.append(s)
        return s

    uow = PostgresNotificationRevalidationUnitOfWork(cast(Any, factory))
    with pytest.raises(RuntimeError, match="not active"):
        _ = uow.revalidation

    async def scenario() -> None:
        with pytest.raises(RuntimeError, match="pool init failed"):
            async with uow:
                pass
        # Subsequent entry succeeds because reservation was released.
        async with uow as active:
            assert active.revalidation is not None
            with pytest.raises(RuntimeError, match="already active"):
                async with uow:
                    pass
        assert sessions[-1].rolled_back and sessions[-1].closed
        # Sequential reuse starts a fresh session.
        async with uow:
            pass
        assert len(sessions) == 2

    asyncio.run(scenario())
    with pytest.raises(RuntimeError, match="not active"):
        _ = uow.revalidation


def test_uow_concurrent_entry_blocked_during_initialization() -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        session = _FakeSession(begin_started=started, begin_gate=release)
        uow = PostgresNotificationRevalidationUnitOfWork(
            cast(Any, lambda *, autobegin: session)
        )
        first = asyncio.create_task(uow.__aenter__())
        await started.wait()
        with pytest.raises(RuntimeError, match="already active"):
            await uow.__aenter__()
        release.set()
        await first
        await uow.__aexit__(None, None, None)
        assert session.closed

    asyncio.run(scenario())


def test_uow_enter_transient_errors_clean_up_and_translate() -> None:
    async def scenario() -> None:
        for err in (
            OperationalError("stmt", {}, Exception("conn")),
            OSError("refused"),
            TimeoutError("timeout"),
        ):
            s = _FakeSession(begin_error=err)
            uow = PostgresNotificationRevalidationUnitOfWork(
                cast(Any, lambda *, autobegin, s=s: s)
            )
            with pytest.raises(RevalidationStorageUnavailableError):
                async with uow:
                    pass
            assert s.closed

        # Execute failure during SET TRANSACTION rolls back and closes.
        s2 = _FakeSession(execute_error=OperationalError("stmt", {}, Exception("err")))
        uow2 = PostgresNotificationRevalidationUnitOfWork(
            cast(Any, lambda *, autobegin: s2)
        )
        with pytest.raises(RevalidationStorageUnavailableError):
            async with uow2:
                pass
        assert s2.rolled_back and s2.closed

    asyncio.run(scenario())


def test_uow_shielded_close_preserves_caller_cancellation_and_avoids_loop() -> None:
    async def test_suspended_close_and_close_error() -> None:
        for close_err in (None, RuntimeError("close failed")):
            started = asyncio.Event()
            release = asyncio.Event()
            session = _FakeSession(
                close_started=started, close_gate=release, close_error=close_err
            )
            uow = PostgresNotificationRevalidationUnitOfWork(
                cast(Any, lambda *, autobegin, s=session: s)
            )

            async def worker(u: PostgresNotificationRevalidationUnitOfWork) -> None:
                async with u:
                    pass

            task = asyncio.create_task(worker(uow))
            await started.wait()
            task.cancel()
            await asyncio.sleep(0)
            assert not session.closed
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert session.closed

    async def test_close_raises_cancelled_without_infinite_loop() -> None:
        session = _FakeSession(close_error=asyncio.CancelledError())
        uow = PostgresNotificationRevalidationUnitOfWork(
            cast(Any, lambda *, autobegin: session)
        )
        with pytest.raises(asyncio.CancelledError):
            async with uow:
                pass
        assert session.closed

    async def test_simultaneous_completion_and_caller_cancel() -> None:
        loop = asyncio.get_running_loop()
        session = _FakeSession()
        uow = PostgresNotificationRevalidationUnitOfWork(
            cast(Any, lambda *, autobegin: session)
        )

        async def worker() -> None:
            async with uow:
                loop.call_soon(task.cancel)

        task = asyncio.create_task(worker())
        with pytest.raises(asyncio.CancelledError):
            await task
        assert session.closed

    asyncio.run(test_suspended_close_and_close_error())
    asyncio.run(test_close_raises_cancelled_without_infinite_loop())
    asyncio.run(test_simultaneous_completion_and_caller_cancel())


def test_uow_shielded_rollback_completes_on_cancellation_and_closes() -> None:
    async def test_suspended_rollback() -> None:
        for rb_err in (
            None,
            RuntimeError("rollback boom"),
            OperationalError("stmt", {}, Exception("gone")),
        ):
            started = asyncio.Event()
            release = asyncio.Event()
            session = _FakeSession(
                rollback_started=started,
                rollback_gate=release,
                rollback_error=rb_err,
            )
            uow = PostgresNotificationRevalidationUnitOfWork(
                cast(Any, lambda *, autobegin, s=session: s)
            )

            async def worker(u: PostgresNotificationRevalidationUnitOfWork) -> None:
                async with u:
                    pass

            task = asyncio.create_task(worker(uow))
            await started.wait()
            task.cancel()
            await asyncio.sleep(0)
            assert not session.rolled_back
            assert not session.closed
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert session.rolled_back
            assert session.closed

    async def test_rollback_raises_cancelled_without_loop_and_still_closes() -> None:
        session = _FakeSession(rollback_error=asyncio.CancelledError())
        uow = PostgresNotificationRevalidationUnitOfWork(
            cast(Any, lambda *, autobegin: session)
        )
        with pytest.raises(asyncio.CancelledError):
            async with uow:
                pass
        assert session.rolled_back
        assert session.closed

    asyncio.run(test_suspended_rollback())
    asyncio.run(test_rollback_raises_cancelled_without_loop_and_still_closes())


def test_uow_cleanup_failures_translate_on_normal_exit_and_preserve_body_errors() -> (
    None
):
    async def scenario() -> None:
        # Non-transient rollback error propagates and still closes session.
        s1 = _FakeSession(rollback_error=RuntimeError("rollback boom"))
        uow1 = PostgresNotificationRevalidationUnitOfWork(
            cast(Any, lambda *, autobegin: s1)
        )
        with pytest.raises(RuntimeError, match="rollback boom"):
            async with uow1:
                pass
        assert s1.closed

        # Body exception is preserved over both non-transient and transient cleanup errors.
        for err in (
            RuntimeError("rollback boom"),
            OperationalError("stmt", {}, Exception("gone")),
        ):
            s_rb = _FakeSession(rollback_error=err)
            uow_rb = PostgresNotificationRevalidationUnitOfWork(
                cast(Any, lambda *, autobegin, s=s_rb: s)
            )
            with pytest.raises(ValueError, match="body error"):
                async with uow_rb:
                    raise ValueError("body error")
            assert s_rb.rolled_back and s_rb.closed

            s_cl = _FakeSession(close_error=err)
            uow_cl = PostgresNotificationRevalidationUnitOfWork(
                cast(Any, lambda *, autobegin, s=s_cl: s)
            )
            with pytest.raises(ValueError, match="body error"):
                async with uow_cl:
                    raise ValueError("body error")
            assert s_cl.rolled_back and s_cl.closed

        # Caller cancellation during body is preserved over cleanup errors.
        s_cancel = _FakeSession(
            rollback_error=OperationalError("stmt", {}, Exception("gone")),
            close_error=OSError("reset"),
        )
        uow_cancel = PostgresNotificationRevalidationUnitOfWork(
            cast(Any, lambda *, autobegin: s_cancel)
        )
        with pytest.raises(asyncio.CancelledError):
            async with uow_cancel:
                raise asyncio.CancelledError()
        assert s_cancel.rolled_back and s_cancel.closed

        # Transient rollback and close errors on normal exit translate to StorageUnavailable.
        for transient in (
            OperationalError("stmt", {}, Exception("secret db detail")),
            OSError("socket reset"),
            TimeoutError("cleanup timeout"),
        ):
            s_rb = _FakeSession(rollback_error=transient)
            uow_rb = PostgresNotificationRevalidationUnitOfWork(
                cast(Any, lambda *, autobegin, s=s_rb: s)
            )
            with pytest.raises(RevalidationStorageUnavailableError) as caught_rb:
                async with uow_rb:
                    pass
            assert caught_rb.value.__cause__ is None
            assert "secret" not in str(caught_rb.value).lower()
            assert s_rb.rolled_back and s_rb.closed

            s_cl = _FakeSession(close_error=transient)
            uow_cl = PostgresNotificationRevalidationUnitOfWork(
                cast(Any, lambda *, autobegin, s=s_cl: s)
            )
            with pytest.raises(RevalidationStorageUnavailableError) as caught_cl:
                async with uow_cl:
                    pass
            assert caught_cl.value.__cause__ is None
            assert s_cl.rolled_back and s_cl.closed

        # Service-level proof: cleanup failures never return deliverable=True.
        row = _sample_row()
        row["outbox_payload"] = {
            "event_id": str(row["outbox_event_id"]),
            "event_type": "listing.moderation.approved.v1",
            "occurred_at": "2026-12-22T14:00:00Z",
            "correlation_id": None,
            "decision_id": str(row["decision_id"]),
            "submission_id": str(row["submission_id"]),
            "listing_id": str(row["listing_id"]),
            "owner_user_id": str(row["user_id"]),
            "content_version": 1,
        }
        req = RevalidationRequest(
            cast(Any, row["outbox_event_id"]),
            NotificationCategory.LISTING_MODERATION_APPROVED,
            cast(Any, row["user_id"]),
            cast(Any, row["listing_id"]),
            1,
        )
        for s_svc in (
            _FakeSession(
                row=row,
                rollback_error=OperationalError("stmt", {}, Exception("rb fail")),
            ),
            _FakeSession(
                row=row,
                close_error=OperationalError("stmt", {}, Exception("close fail")),
            ),
        ):
            svc = ModerationNotificationRevalidationService(
                lambda s=s_svc: PostgresNotificationRevalidationUnitOfWork(
                    cast(Any, lambda *, autobegin, s=s: s)
                )
            )
            with pytest.raises(RevalidationStorageUnavailableError):
                await svc.revalidate(req)
            assert s_svc.rolled_back and s_svc.closed

    asyncio.run(scenario())
