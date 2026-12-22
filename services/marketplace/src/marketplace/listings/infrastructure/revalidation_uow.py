"""REPEATABLE READ READ ONLY PostgreSQL unit of work for revalidation."""

import asyncio
from collections.abc import Coroutine
from types import TracebackType
from typing import Any, Self

import sqlalchemy as sa
from psycopg import Error as PsycopgError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from marketplace.listings.application.revalidation_ports import (
    RevalidationStorageUnavailableError,
)
from marketplace.listings.infrastructure.revalidation_repository import (
    PostgresNotificationRevalidationRepository,
)

_TRANSIENT_ERRORS = (SQLAlchemyError, PsycopgError, OSError, TimeoutError)


async def _shield_cleanup(
    coro: Coroutine[Any, Any, Any],
) -> tuple[asyncio.CancelledError | None, Exception | None]:
    task = asyncio.ensure_future(coro)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = cancelled or exc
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
    try:
        if session.in_transaction():
            cancelled, first_error = await _shield_cleanup(session.rollback())
    finally:
        close_cancel, close_error = await _shield_cleanup(session.close())
    cancelled = cancelled or close_cancel
    first_error = first_error or close_error
    if not original_cancel and cancelled is not None:
        raise cancelled
    if not suppress_errors and first_error is not None:
        if isinstance(first_error, _TRANSIENT_ERRORS):
            raise RevalidationStorageUnavailableError("Database unavailable") from None
        raise first_error


class PostgresNotificationRevalidationUnitOfWork:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        if not callable(sessions):
            raise TypeError("sessions must be callable")
        self._sessions = sessions
        self._entered = False
        self._session: AsyncSession | None = None
        self._revalidation: PostgresNotificationRevalidationRepository | None = None

    @property
    def revalidation(self) -> PostgresNotificationRevalidationRepository:
        if self._revalidation is None:
            raise RuntimeError("Revalidation unit of work is not active")
        return self._revalidation

    async def __aenter__(self) -> Self:
        if self._entered:
            raise RuntimeError("Revalidation unit of work is already active")
        self._entered = True
        session: AsyncSession | None = None
        try:
            session = self._sessions(autobegin=False)
            await session.begin()
            await session.execute(
                sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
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
            if isinstance(exc, _TRANSIENT_ERRORS):
                raise RevalidationStorageUnavailableError(
                    "Database unavailable"
                ) from None
            raise
        self._session = session
        self._revalidation = PostgresNotificationRevalidationRepository(session)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        session = self._session
        self._session = None
        self._revalidation = None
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
