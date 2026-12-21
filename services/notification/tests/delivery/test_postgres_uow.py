import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from psycopg.errors import UniqueViolation
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from notification.delivery.application import ports
from notification.delivery.domain import values as v
from notification.delivery.infrastructure.uow import (
    PostgresNotificationDeliveryUnitOfWork as Unit,
)


def factory() -> MagicMock:
    sessions = MagicMock(spec=async_sessionmaker)
    session = sessions.return_value = MagicMock(spec=AsyncSession)
    session.begin = AsyncMock()
    session.in_transaction.return_value = False

    def begin() -> None:
        session.in_transaction.return_value = True

    def finish() -> None:
        session.in_transaction.return_value = False

    session.begin.side_effect = begin
    session.rollback.side_effect = session.commit.side_effect = finish
    session.execute.return_value = MagicMock()
    session.execute.return_value.mappings.return_value.all.return_value = []
    return sessions


def test_guards() -> None:
    invalid: Any = None
    with pytest.raises(TypeError):
        Unit(invalid)

    async def check() -> None:
        sessions = factory()
        unit = Unit(sessions)
        async with unit:
            with pytest.raises(RuntimeError):
                await unit.__aenter__()
            repo = unit.jobs
            ops: list[Any] = [
                repo.add,
                repo.save,
                repo.get_by_id,
                repo.get_by_source_event_id,
            ]
            for op in ops:
                with pytest.raises(v.NotificationValidationError):
                    await op(None)
            sessions.return_value.execute.assert_not_called()
            sessions.return_value.scalar.assert_not_called()
        with pytest.raises(RuntimeError, match="Unit of work is not active"):
            _ = unit.jobs
        for action in [
            unit.commit(),
            unit.rollback(),
            repo.rollback(),
            *(op(None) for op in ops),
        ]:
            with pytest.raises(RuntimeError, match="Unit of work is not active"):
                await action

    asyncio.run(check())


@pytest.mark.parametrize(
    ("constraint", "expected"),
    [
        ("uq_delivery_jobs_source_event_id", ports.DuplicateSourceEventError),
        ("delivery_jobs_pkey", ports.ConcurrentNotificationUpdateError),
        (None, OSError),
    ],
)
def test_commit_failure(constraint: str | None, expected: type[Exception]) -> None:
    async def check() -> None:
        sessions = factory()
        session = sessions.return_value
        violation = Mock(spec=UniqueViolation)
        violation.diag.constraint_name = constraint
        session.commit.side_effect = (
            IntegrityError(None, None, violation) if constraint else OSError()
        )
        async with Unit(sessions) as unit:
            sessions.assert_called_once_with(autobegin=False)
            repo: Any = unit.jobs
            key = v.NotificationJobId(uuid4())
            repo._snapshots[key] = (1, Mock())
            repo._staged_by_source[Mock()] = key
            with pytest.raises(expected):
                await unit.commit()
            session.rollback.assert_awaited_once()
            assert not repo._snapshots and not repo._staged_by_source
            assert await repo.get_by_id(key) is None
            assert session.begin.await_count == session.connection.await_count == 2
            session.connection.assert_awaited_with(
                execution_options={"isolation_level": "READ COMMITTED"}
            )

    asyncio.run(check())


def test_setup_failure_closes_session_and_allows_reentry() -> None:
    async def check() -> None:
        sessions = factory()
        first = sessions.return_value
        first.connection.side_effect = OSError()
        unit = Unit(sessions)
        with pytest.raises(OSError):
            await unit.__aenter__()
        first.rollback.assert_awaited_once()
        first.close.assert_awaited_once()
        with pytest.raises(RuntimeError, match="Unit of work is not active"):
            await unit.commit()
        sessions.return_value = factory().return_value
        async with unit:
            await unit.commit()

    asyncio.run(check())


@pytest.mark.parametrize("commit", [True, False])
def test_failed_restart_retries_isolation(commit: bool) -> None:
    async def check() -> None:
        sessions = factory()
        session = sessions.return_value
        failure = OSError("checkout failed")
        session.connection.side_effect = [Mock(), failure, Mock()]
        async with Unit(sessions) as unit:
            if commit:
                await unit.commit()
            else:
                await unit.rollback()
            session.reset_mock()
            key = v.NotificationJobId(uuid4())
            with pytest.raises(OSError) as caught:
                await unit.jobs.get_by_id(key)
            assert caught.value is failure
            session.rollback.assert_awaited_once()
            assert not session.in_transaction()
            assert not unit.jobs._snapshots and not unit.jobs._staged_by_source
            session.execute.assert_not_awaited()
            assert await unit.jobs.get_by_id(key) is None
            assert session.begin.await_count == session.connection.await_count == 2
            for checkout in session.connection.await_args_list:
                assert checkout.kwargs == {
                    "execution_options": {"isolation_level": "READ COMMITTED"}
                }

    asyncio.run(check())
