"""Lifecycle and cancellation regression tests for PostgresOutboxUnitOfWork."""

import asyncio
from collections.abc import Callable

import pytest

from marketplace.outbox.infrastructure.uow import PostgresOutboxUnitOfWork


class FakeSession:
    def __init__(
        self,
        *,
        begin_error: BaseException | None = None,
        conn_error: BaseException | None = None,
        commit_error: BaseException | None = None,
        rollback_error: BaseException | None = None,
        close_error: BaseException | None = None,
        on_rollback: Callable[[], None] | None = None,
    ) -> None:
        self._begin_error = begin_error
        self._conn_error = conn_error
        self._commit_error = commit_error
        self._rollback_error = rollback_error
        self._close_error = close_error
        self._on_rollback = on_rollback
        self.active = False
        self.closed = False
        self.begin_calls = 0
        self.commit_calls = 0
        self.rollback_calls = 0
        self.close_calls = 0
        self.isolation_levels: list[object] = []

    def in_transaction(self) -> bool:
        return self.active

    async def begin(self) -> None:
        self.begin_calls += 1
        if self._begin_error is not None:
            raise self._begin_error
        self.active = True

    async def connection(
        self, *, execution_options: dict[str, object] | None = None
    ) -> None:
        self.isolation_levels.append(execution_options)
        if self._conn_error is not None:
            raise self._conn_error

    async def commit(self) -> None:
        self.commit_calls += 1
        if self._commit_error is not None:
            raise self._commit_error
        self.active = False

    async def rollback(self) -> None:
        self.rollback_calls += 1
        if self._on_rollback is not None:
            self._on_rollback()
        if self._rollback_error is not None:
            raise self._rollback_error
        self.active = False

    async def close(self) -> None:
        self.close_calls += 1
        self.closed = True
        if self._close_error is not None:
            raise self._close_error


def make_factory(session: FakeSession) -> Callable[..., FakeSession]:
    def factory(*, autobegin: bool = True) -> FakeSession:
        assert autobegin is False
        return session

    return factory


def test_inactive_and_reentrant_access_rejected() -> None:
    async def exercise() -> None:
        session = FakeSession()
        uow = PostgresOutboxUnitOfWork(make_factory(session))  # ty: ignore[invalid-argument-type]
        with pytest.raises(RuntimeError):
            _ = uow.outbox
        with pytest.raises(RuntimeError):
            await uow.commit()
        with pytest.raises(RuntimeError):
            await uow.rollback()

        async with uow:
            assert session.isolation_levels == [{"isolation_level": "READ COMMITTED"}]
            with pytest.raises(RuntimeError):
                await uow.__aenter__()
            await uow.commit()

        assert session.commit_calls == 1
        assert session.rollback_calls == 0
        assert session.close_calls == 1
        with pytest.raises(RuntimeError):
            _ = uow.outbox
        with pytest.raises(RuntimeError):
            await uow.commit()

    asyncio.run(exercise())


def test_failed_init_closes_session_and_preserves_error_or_cancel() -> None:
    async def exercise() -> None:
        session = FakeSession(conn_error=RuntimeError("db down"))
        uow = PostgresOutboxUnitOfWork(make_factory(session))  # ty: ignore[invalid-argument-type]
        with pytest.raises(RuntimeError, match="db down"):
            async with uow:
                pass
        assert session.rollback_calls == 1
        assert session.close_calls == 1

        cancel_session = FakeSession(
            conn_error=asyncio.CancelledError(),
            close_error=RuntimeError("close boom"),
        )
        uow2 = PostgresOutboxUnitOfWork(make_factory(cancel_session))  # ty: ignore[invalid-argument-type]
        with pytest.raises(asyncio.CancelledError):
            async with uow2:
                pass
        assert cancel_session.close_calls == 1

    asyncio.run(exercise())


def test_commit_failure_rolls_back_and_closes() -> None:
    async def exercise() -> None:
        session = FakeSession(commit_error=RuntimeError("commit failed"))
        uow = PostgresOutboxUnitOfWork(make_factory(session))  # ty: ignore[invalid-argument-type]
        with pytest.raises(RuntimeError, match="commit failed"):
            async with uow:
                await uow.commit()
        assert session.commit_calls == 1
        assert session.rollback_calls == 1
        assert session.close_calls == 1

    asyncio.run(exercise())


def test_cancel_during_rollback_still_closes_session_and_preserves_cancel() -> None:
    async def exercise() -> None:
        session = FakeSession(rollback_error=asyncio.CancelledError())
        uow = PostgresOutboxUnitOfWork(make_factory(session))  # ty: ignore[invalid-argument-type]
        with pytest.raises(asyncio.CancelledError):
            async with uow:
                raise RuntimeError("inner")
        assert session.rollback_calls == 1
        assert session.close_calls == 1

        session2 = FakeSession(
            rollback_error=asyncio.CancelledError(),
            close_error=RuntimeError("close error"),
        )
        uow2 = PostgresOutboxUnitOfWork(make_factory(session2))  # ty: ignore[invalid-argument-type]
        with pytest.raises(asyncio.CancelledError):
            async with uow2:
                pass
        assert session2.rollback_calls == 1
        assert session2.close_calls == 1

    asyncio.run(exercise())


def test_original_cancel_preserved_when_cleanup_fails() -> None:
    async def exercise() -> None:
        session = FakeSession(
            rollback_error=RuntimeError("rb failed"),
            close_error=RuntimeError("close failed"),
        )
        uow = PostgresOutboxUnitOfWork(make_factory(session))  # ty: ignore[invalid-argument-type]
        with pytest.raises(asyncio.CancelledError):
            async with uow:
                raise asyncio.CancelledError()
        assert session.rollback_calls == 1
        assert session.close_calls == 1

    asyncio.run(exercise())


def test_f7_cancel_during_suspended_close_completes_close_and_propagates_cancel() -> (
    None
):
    async def exercise() -> None:
        in_close = asyncio.Event()
        release_close = asyncio.Event()

        class SuspendedCloseSession(FakeSession):
            async def close(self) -> None:
                self.close_calls += 1
                in_close.set()
                await release_close.wait()
                self.closed = True

        session = SuspendedCloseSession()
        uow = PostgresOutboxUnitOfWork(make_factory(session))  # ty: ignore[invalid-argument-type]

        async def run_uow() -> None:
            async with uow:
                await uow.commit()

        task = asyncio.create_task(run_uow())
        await in_close.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert session.closed is False
        release_close.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert session.close_calls == 1
        assert session.closed is True

    asyncio.run(exercise())


def test_f8_concurrent_entry_rejected_during_init_and_cleanup_and_recovers_after_fail() -> (
    None
):
    async def exercise() -> None:
        in_begin = asyncio.Event()
        release_begin = asyncio.Event()
        in_close = asyncio.Event()
        release_close = asyncio.Event()
        created: list[FakeSession] = []

        class GatedSession(FakeSession):
            async def begin(self) -> None:
                self.begin_calls += 1
                in_begin.set()
                await release_begin.wait()
                if self._begin_error is not None:
                    raise self._begin_error
                self.active = True

            async def close(self) -> None:
                self.close_calls += 1
                in_close.set()
                await release_close.wait()
                self.closed = True

        def factory(*, autobegin: bool = True) -> GatedSession:
            assert autobegin is False
            sess = GatedSession()
            created.append(sess)
            return sess

        uow = PostgresOutboxUnitOfWork(factory)  # ty: ignore[invalid-argument-type]
        enter_task = asyncio.create_task(uow.__aenter__())
        await in_begin.wait()
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(uow.__aenter__(), timeout=0.2)
        assert len(created) == 1
        release_begin.set()
        await enter_task
        await uow.commit()

        exit_task = asyncio.create_task(uow.__aexit__(None, None, None))
        await in_close.wait()
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(uow.__aenter__(), timeout=0.2)
        release_close.set()
        await exit_task
        assert created[0].closed is True

        # Failed init restores inactive state cleanly so a later entry succeeds.
        failing = FakeSession(begin_error=RuntimeError("begin boom"))
        healthy = FakeSession()
        pool = [failing, healthy]
        uow2 = PostgresOutboxUnitOfWork(lambda *, autobegin=False: pool.pop(0))  # ty: ignore[invalid-argument-type]
        with pytest.raises(RuntimeError, match="begin boom"):
            async with uow2:
                pass
        assert failing.closed is True
        async with uow2:
            await uow2.commit()
        assert healthy.commit_calls == 1
        assert healthy.closed is True

    asyncio.run(exercise())


def test_f11_close_raising_cancelled_exits_cleanly_without_loop() -> None:
    async def exercise() -> None:
        class SelfCancellingCloseSession(FakeSession):
            async def close(self) -> None:
                self.close_calls += 1
                raise asyncio.CancelledError()

        session = SelfCancellingCloseSession()
        uow = PostgresOutboxUnitOfWork(make_factory(session))  # ty: ignore[invalid-argument-type]

        async def run_uow() -> None:
            async with uow:
                await uow.commit()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run_uow(), timeout=0.5)
        assert session.close_calls == 1

    asyncio.run(exercise())


def test_f12_caller_cancel_preserved_when_suspended_close_raises_runtime_error() -> (
    None
):
    async def exercise() -> None:
        in_close = asyncio.Event()
        release_close = asyncio.Event()

        class FailingCloseSession(FakeSession):
            async def close(self) -> None:
                self.close_calls += 1
                in_close.set()
                await release_close.wait()
                raise RuntimeError("close blew up after cancel")

        session = FailingCloseSession()
        uow = PostgresOutboxUnitOfWork(make_factory(session))  # ty: ignore[invalid-argument-type]

        async def run_uow() -> None:
            async with uow:
                await uow.commit()

        task = asyncio.create_task(run_uow())
        await in_close.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release_close.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert session.close_calls == 1

    asyncio.run(exercise())


def test_f13_session_factory_failure_resets_entered_reservation() -> None:
    async def exercise() -> None:
        healthy = FakeSession()
        attempts = 0

        def flaky_factory(*, autobegin: bool = True) -> FakeSession:
            nonlocal attempts
            assert autobegin is False
            attempts += 1
            if attempts == 1:
                raise RuntimeError("factory failed")
            return healthy

        uow = PostgresOutboxUnitOfWork(flaky_factory)  # ty: ignore[invalid-argument-type]
        with pytest.raises(RuntimeError, match="factory failed"):
            async with uow:
                pass
        async with uow:
            await uow.commit()
        assert healthy.commit_calls == 1
        assert healthy.closed is True

    asyncio.run(exercise())
