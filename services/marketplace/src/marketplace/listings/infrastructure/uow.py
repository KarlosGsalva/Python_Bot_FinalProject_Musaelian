"""Explicit PostgreSQL transaction boundary for listing operations."""

from collections.abc import Callable
from datetime import UTC, datetime
from types import TracebackType
from typing import Self

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from marketplace.discovery.infrastructure.repository import (
    PostgresCityCatalogRepository,
)
from marketplace.identity.infrastructure.repository import PostgresIdentityRepository
from marketplace.listings.application.ports import ListingDraftUnitOfWork
from marketplace.listings.infrastructure.repository import (
    PostgresListingDraftRepository,
)


class PostgresListingTransaction:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._sessions = sessions
        self._clock = clock

    @property
    def identities(self) -> PostgresIdentityRepository:
        return self._identities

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
        self._identities = PostgresIdentityRepository(self._session, self._clock)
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


class PostgresListingDraftUnitOfWork(
    PostgresListingTransaction, ListingDraftUnitOfWork
):
    @property
    def cities(self) -> PostgresCityCatalogRepository:
        return self._cities

    @property
    def drafts(self) -> PostgresListingDraftRepository:
        return self._drafts

    async def __aenter__(self) -> Self:
        await super().__aenter__()
        self._cities = PostgresCityCatalogRepository(self._session)
        self._drafts = PostgresListingDraftRepository(self._session)
        return self
