"""Explicit READ COMMITTED delivery transactions."""

from types import TracebackType

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from notification.delivery.infrastructure.errors import translate
from notification.delivery.infrastructure.leases import LeaseFence
from notification.delivery.infrastructure.repository import (
    PostgresNotificationDeliveryRepository,
)


class PostgresNotificationDeliveryUnitOfWork:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        fence: LeaseFence | None = None,
    ) -> None:
        if not isinstance(sessions, async_sessionmaker) or not callable(sessions):
            raise TypeError("Expected async session factory")
        self._sessions = sessions
        self._fence = fence
        self._jobs: PostgresNotificationDeliveryRepository | None = None

    @property
    def jobs(self) -> PostgresNotificationDeliveryRepository:
        if self._jobs is None:
            raise RuntimeError("Unit of work is not active")
        return self._jobs

    async def __aenter__(self) -> PostgresNotificationDeliveryUnitOfWork:
        if self._jobs is not None:
            raise RuntimeError("Unit of work already active")
        self._session = self._sessions(autobegin=False)
        self._jobs = PostgresNotificationDeliveryRepository(self._session, self._fence)
        try:
            await self.jobs.begin()
        except BaseException:
            await self._close()
            raise
        return self

    async def _close(self) -> None:
        self.jobs.deactivate()
        self._jobs = None
        await self._session.close()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            await self.rollback()
        finally:
            await self._close()

    async def rollback(self) -> None:
        await self.jobs.rollback()

    async def commit(self) -> None:
        repo = self.jobs
        try:
            if self._session.in_transaction():
                if self._fence:
                    await self._fence.release(self._session)
                await self._session.commit()
        except BaseException as error:
            await self.rollback()
            if isinstance(error, IntegrityError):
                raise translate(error) from None
            raise
        finally:
            repo.clear()
