"""Explicit transaction boundary for Marketplace registration and repeat entry."""

from collections.abc import Callable
from datetime import UTC, datetime
from types import TracebackType
from typing import Self

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from marketplace.identity.application import ports
from marketplace.identity.infrastructure.repository import PostgresIdentityRepository


class PostgresIdentityUnitOfWork:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._sessions = sessions
        self._clock = clock

    @property
    def administrative_access(self) -> ports.AdministrativeAccessRepository:
        raise NotImplementedError("Administrative access requires IDN-15")

    @property
    def permission_audits(self) -> ports.PermissionAuditRepository:
        raise NotImplementedError("Permission audits require IDN-15")

    async def __aenter__(self) -> Self:
        self._session = self._sessions(autobegin=False)
        try:
            await self._session.begin()
            await self._session.connection(
                execution_options={"isolation_level": "READ COMMITTED"}
            )
        except BaseException:
            await self._session.close()
            raise
        self.identities = PostgresIdentityRepository(self._session, self._clock)
        return self

    async def commit(self) -> None:
        await self._session.commit()

    async def rollback(self) -> None:
        await self._session.rollback()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            if self._session.in_transaction():
                await self.rollback()
        finally:
            await self._session.close()
