"""Identity persistence within one PostgreSQL transaction."""

from collections.abc import Callable
from datetime import datetime

from psycopg.errors import UniqueViolation
from sqlalchemy import ColumnElement, null, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from marketplace.identity.application.ports import ConcurrentIdentityUpdateError
from marketplace.identity.domain import legal, values
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.infrastructure import mapping
from marketplace.identity.infrastructure.tables import disclosure_events, events, users

# A single join keeps both histories in one snapshot without multiplying rows.
_HISTORY = (
    select(
        events.c.user_id,
        events.c.id,
        events.c.record_type,
        null().label("action"),
        events.c.version,
        events.c.recorded_at,
    )
    .union_all(
        select(
            disclosure_events.c.user_id,
            disclosure_events.c.id,
            null(),
            disclosure_events.c.action,
            disclosure_events.c.version,
            disclosure_events.c.recorded_at,
        )
    )
    .subquery()
)


class PostgresIdentityRepository:
    def __init__(self, session: AsyncSession, clock: Callable[[], datetime]) -> None:
        self._session = session
        self._clock = clock
        self._snapshots: dict[values.UserId, tuple[int, RegisteredUser]] = {}

    async def get_by_user_id(self, user_id: values.UserId) -> RegisteredUser | None:
        return await self._load(users.c.user_id == user_id.value)

    async def get_by_telegram_user_id(
        self, telegram_user_id: values.TelegramUserId
    ) -> RegisteredUser | None:
        return await self._load(users.c.telegram_user_id == telegram_user_id.value)

    async def _load(self, predicate: ColumnElement[bool]) -> RegisteredUser | None:
        result = await self._session.execute(
            select(users, _HISTORY)
            .outerjoin(_HISTORY, users.c.user_id == _HISTORY.c.user_id)
            .where(predicate)
            .order_by(_HISTORY.c.record_type, _HISTORY.c.id)
        )
        rows = result.mappings().all()
        if not rows:
            return None
        user = mapping.restore(rows)
        self._snapshots[user.user_id] = (rows[0]["row_version"], user)
        return user

    async def _insert_user(self, user: RegisteredUser) -> None:
        now = legal.normalize_utc_timestamp(self._clock())
        statement = users.insert().values(
            user_id=user.user_id.value,
            telegram_user_id=user.telegram_identity.telegram_user_id.value,
            created_at=now,
            **mapping.user_fields(user, now),
        )
        try:
            await self._session.execute(statement)
        except IntegrityError as error:
            if (
                isinstance(error.orig, UniqueViolation)
                and error.orig.diag.constraint_name == "uq_users_telegram_user_id"
            ):
                raise values.DuplicateRegistrationError(
                    "Telegram user ID is already registered"
                ) from error
            raise

    async def _append_events(
        self,
        user: RegisteredUser,
        previous: RegisteredUser | None,
        disclosures: list[dict[str, object]],
    ) -> None:
        records = mapping.legal_rows(user, previous)
        if records:
            await self._session.execute(
                events.insert().values(user_id=user.user_id.value), records
            )
        if disclosures:
            await self._session.execute(
                disclosure_events.insert().values(user_id=user.user_id.value),
                disclosures,
            )

    async def add(self, user: RegisteredUser) -> None:
        if user.terms_acceptance is None or user.privacy_notice_acknowledgment is None:
            raise values.RequiredLegalRecordsError("Missing registration records")
        await self._insert_user(user)
        await self._append_events(user, None, mapping.disclosure_rows(user, None))
        self._snapshots[user.user_id] = (1, user)

    async def save(self, user: RegisteredUser) -> None:
        snapshot = self._snapshots.get(user.user_id)
        if snapshot is None:
            raise ConcurrentIdentityUpdateError("User not loaded in this transaction")
        expected, previous = snapshot
        disclosures = mapping.disclosure_rows(user, previous)
        now = legal.normalize_utc_timestamp(self._clock())
        connection = await self._session.connection()
        result = await connection.execute(
            users.update()
            .where(
                users.c.user_id == user.user_id.value, users.c.row_version == expected
            )
            .values(
                row_version=users.c.row_version + 1, **mapping.user_fields(user, now)
            )
        )
        if result.rowcount == 0:
            raise ConcurrentIdentityUpdateError("Registration changed concurrently")
        await self._append_events(user, previous, disclosures)
        self._snapshots[user.user_id] = (expected + 1, user)
