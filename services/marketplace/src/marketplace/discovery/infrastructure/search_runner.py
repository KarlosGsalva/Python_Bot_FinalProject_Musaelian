"""Lazy single-transaction read-only PostgreSQL runner for interactive search."""

import asyncio
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from marketplace.discovery.application import catalog, search
from marketplace.discovery.domain import criteria as sc
from marketplace.discovery.domain import location, results
from marketplace.discovery.infrastructure import repository as city_repo
from marketplace.discovery.infrastructure import search_rows
from marketplace.identity.application.rate_limits import PreventiveRateLimitService
from marketplace.identity.domain import legal, user, values
from marketplace.identity.infrastructure import repository as id_repo


class CurrentRegisteredSearchAccess:
    """Interim pre-SAF-35c eligibility for verified registered current actors."""

    async def may_search(self, user_id: values.UserId) -> bool:
        return isinstance(user_id, values.UserId)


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
        search.raise_sanitized()


class _LazyReadOnlySearchSession:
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
                search.raise_sanitized()
            raise
        self.session = session
        return session

    async def get_by_telegram_user_id(
        self, telegram_user_id: values.TelegramUserId, /
    ) -> user.RegisteredUser | None:
        repo = id_repo.PostgresIdentityRepository(await self._open(), self._clock)
        return await repo.get_by_telegram_user_id(telegram_user_id)

    async def get_by_id(
        self, city_id: location.CityId
    ) -> location.CityCatalogEntry | None:
        repo = city_repo.PostgresCityCatalogRepository(await self._open())
        return await repo.get_by_id(city_id)

    async def list_active(
        self, *, country_code: str | None = None, query: str | None = None
    ) -> tuple[location.CityCatalogEntry, ...]:
        raise RuntimeError("list_active is not used by interactive search")

    async def fetch(
        self, request: results.SearchRequest
    ) -> tuple[results.SearchRow, ...]:
        repo = search_rows.PostgresListingSearch(await self._open())
        return await repo.fetch(request)


class PostgresPublicSearchRunner:
    """Execute PublicSearch lazily so quota failures open zero database sessions."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        limits: PreventiveRateLimitService,
        required_versions: legal.RequiredLegalVersions,
        access: search.SearchAccess | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if not callable(sessions):
            raise TypeError("sessions must be callable")
        self._sessions = sessions
        self._limits = limits
        self._versions = required_versions
        self._access = CurrentRegisteredSearchAccess() if access is None else access
        self._clock = clock

    async def execute(
        self,
        *,
        actor: values.TrustedTelegramIdentity,
        criteria: sc.SearchCriteria,
        sort: results.SearchSort = results.SearchSort.NEWEST,
        limit: int = 5,
        offset: int = 0,
        claimed_telegram_user_id: int | None = None,
    ) -> results.SearchPage:
        lazy = _LazyReadOnlySearchSession(self._sessions, self._clock)
        exc_type: type[BaseException] | None = None
        try:
            return await search.PublicSearch(
                identities=lazy,
                access=self._access,
                listings=lazy,
                catalog=catalog.CityCatalogService(lazy),
                limits=self._limits,
                required_versions=self._versions,
            ).execute(
                actor=actor,
                criteria=criteria,
                sort=sort,
                limit=limit,
                offset=offset,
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
