"""Explicit short-transaction PostgreSQL unit of work for Marketplace outbox."""

import asyncio
from types import TracebackType
from typing import Self

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from marketplace.outbox.application import OutboxRelayUnitOfWork
from marketplace.outbox.infrastructure.repository import PostgresOutboxRepository


async def _shielded_close(
    session: AsyncSession,
) -> tuple[asyncio.CancelledError | None, Exception | None]:
    task = asyncio.ensure_future(session.close())
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            if cancelled is None:
                cancelled = exc
        except Exception as exc:
            return cancelled, exc
    if task.cancelled():
        return cancelled or asyncio.CancelledError(), None
    exc = task.exception()
    if isinstance(exc, asyncio.CancelledError):
        return cancelled or exc, None
    if isinstance(exc, Exception):
        return cancelled, exc
    if exc is not None:
        raise exc
    return cancelled, None


async def _cleanup_session(
    session: AsyncSession, *, original_cancel: bool, suppress_errors: bool
) -> None:
    cancelled: asyncio.CancelledError | None = None
    first_error: Exception | None = None
    if session.in_transaction():
        try:
            await session.rollback()
        except asyncio.CancelledError as exc:
            cancelled = exc
        except Exception as exc:
            first_error = exc
    close_cancel, close_error = await _shielded_close(session)
    if cancelled is None:
        cancelled = close_cancel
    if first_error is None:
        first_error = close_error
    if not original_cancel and cancelled is not None:
        raise cancelled
    if not suppress_errors and first_error is not None:
        raise first_error


class PostgresOutboxUnitOfWork(OutboxRelayUnitOfWork):
    """Explicit READ COMMITTED transaction wrapper around PostgresOutboxRepository."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions
        self._entered = False
        self._session: AsyncSession | None = None
        self._outbox: PostgresOutboxRepository | None = None

    @property
    def outbox(self) -> PostgresOutboxRepository:
        if self._outbox is None:
            raise RuntimeError("Outbox unit of work is not active")
        return self._outbox

    def _active_session(self) -> AsyncSession:
        if self._session is None:
            raise RuntimeError("Outbox unit of work is not active")
        return self._session

    async def __aenter__(self) -> Self:
        if self._entered:
            raise RuntimeError("Outbox unit of work is already active")
        self._entered = True
        session: AsyncSession | None = None
        try:
            session = self._sessions(autobegin=False)
            await session.begin()
            await session.connection(
                execution_options={"isolation_level": "READ COMMITTED"}
            )
        except BaseException as exc:
            try:
                if session is not None:
                    await _cleanup_session(
                        session,
                        original_cancel=isinstance(exc, asyncio.CancelledError),
                        suppress_errors=True,
                    )
            finally:
                self._entered = False
            raise
        self._session = session
        self._outbox = PostgresOutboxRepository(session)
        return self

    async def commit(self) -> None:
        session = self._active_session()
        try:
            await session.commit()
        except BaseException as exc:
            if session.in_transaction():
                try:
                    await session.rollback()
                except asyncio.CancelledError:
                    if not isinstance(exc, asyncio.CancelledError):
                        raise
                except Exception:
                    pass
            raise

    async def rollback(self) -> None:
        session = self._active_session()
        if session.in_transaction():
            await session.rollback()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        session = self._session
        self._session = None
        self._outbox = None
        if session is None:
            self._entered = False
            return
        original_cancel = exc_type is not None and issubclass(
            exc_type, asyncio.CancelledError
        )
        try:
            await _cleanup_session(
                session,
                original_cancel=original_cancel,
                suppress_errors=exc_type is not None,
            )
        finally:
            self._entered = False
