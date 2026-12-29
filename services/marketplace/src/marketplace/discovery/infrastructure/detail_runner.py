"""Lazy single-transaction read-only PostgreSQL runner for public listing details."""

import asyncio
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from marketplace.discovery.application import detail
from marketplace.discovery.infrastructure import detail_query
from marketplace.identity.application.rate_limits import PreventiveRateLimitService
from marketplace.identity.domain import legal, user, values
from marketplace.identity.infrastructure import repository as id_repo
from marketplace.listings.domain.values import ListingId


class CurrentRegisteredDetailAccess:
    """Interim pre-SAF-35c eligibility for verified registered current actors."""

    async def may_view_detail(
        self, user_id: values.UserId, listing_id: ListingId
    ) -> bool:
        return isinstance(user_id, values.UserId) and isinstance(listing_id, ListingId)


async def _shield(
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


async def _cleanup(
    session: AsyncSession | None, *, original_cancel: bool, suppress_errors: bool
) -> None:
    if session is None:
        return
    cancelled: asyncio.CancelledError | None = None
    first_error: Exception | None = None
    try:
        if session.in_transaction():
            cancelled, first_error = await _shield(session.rollback())
    finally:
        close_cancel, close_error = await _shield(session.close())
    cancelled = cancelled or close_cancel
    first_error = first_error or close_error
    if not original_cancel and cancelled is not None:
        raise cancelled
    if not suppress_errors and first_error is not None:
        detail.raise_sanitized()


class _LazyReadOnlyDetailSession:
    """Open one READ COMMITTED READ ONLY transaction only on first database read."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        clock: Callable[[], datetime],
    ) -> None:
        self._sessions = sessions
        self._clock = clock
        self.session: AsyncSession | None = None

    async def _open(self) -> AsyncSession:
        if self.session is not None:
            return self.session
        session: AsyncSession | None = None
        try:
            session = self._sessions(autobegin=False)
            await session.begin()
            await session.execute(
                sa.text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED READ ONLY")
            )
            await session.execute(sa.text("SET LOCAL search_path = ''"))
        except BaseException as exc:
            await _cleanup(
                session,
                original_cancel=isinstance(exc, asyncio.CancelledError),
                suppress_errors=True,
            )
            if isinstance(exc, Exception):
                detail.raise_sanitized()
            raise
        self.session = session
        return session

    async def get_by_telegram_user_id(
        self, telegram_user_id: values.TelegramUserId, /
    ) -> user.RegisteredUser | None:
        repo = id_repo.PostgresIdentityRepository(await self._open(), self._clock)
        return await repo.get_by_telegram_user_id(telegram_user_id)

    async def fetch(self, listing_id: ListingId) -> detail.DetailSnapshot | None:
        repo = detail_query.PostgresListingDetailQuery(await self._open())
        return await repo.fetch(listing_id)


class PostgresPublicDetailRunner:
    """Execute PublicListingDetail lazily so quota failures open zero DB sessions."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        limits: PreventiveRateLimitService,
        required_versions: legal.RequiredLegalVersions,
        access: detail.DetailAccess | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if not callable(sessions):
            raise TypeError("sessions must be callable")
        self._sessions = sessions
        self._limits = limits
        self._versions = required_versions
        self._access = CurrentRegisteredDetailAccess() if access is None else access
        self._clock = clock

    async def execute(
        self,
        *,
        actor: values.TrustedTelegramIdentity,
        listing_id: ListingId,
        claimed_telegram_user_id: int | None = None,
    ) -> detail.ListingDetail | None:
        lazy = _LazyReadOnlyDetailSession(self._sessions, self._clock)
        exc_type: type[BaseException] | None = None
        try:
            return await detail.PublicListingDetail(
                identities=lazy,
                access=self._access,
                listings=lazy,
                limits=self._limits,
                required_versions=self._versions,
            ).execute(
                actor=actor,
                listing_id=listing_id,
                claimed_telegram_user_id=claimed_telegram_user_id,
            )
        except BaseException as exc:
            exc_type = type(exc)
            raise
        finally:
            session, lazy.session = lazy.session, None
            cancelled = exc_type is not None and issubclass(
                exc_type, asyncio.CancelledError
            )
            await _cleanup(
                session, original_cancel=cancelled, suppress_errors=exc_type is not None
            )
