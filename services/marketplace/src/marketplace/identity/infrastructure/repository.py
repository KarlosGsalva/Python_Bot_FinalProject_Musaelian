"""Registration persistence within one PostgreSQL transaction."""

from collections.abc import Callable, Sequence
from datetime import UTC, datetime

from psycopg.errors import UniqueViolation
from sqlalchemy import ColumnElement, RowMapping, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from marketplace.identity.application.ports import ConcurrentIdentityUpdateError
from marketplace.identity.domain import legal, values
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.infrastructure.tables import events, users


def _records[Record](
    rows: Sequence[RowMapping],
    record_type: str,
    make: Callable[[str, datetime], Record],
    version: str | None,
    timestamp: datetime | None,
) -> tuple[Record | None, tuple[Record, ...]]:
    current = (
        make(version, timestamp.astimezone(UTC)) if version and timestamp else None
    )
    history = tuple(
        make(row["version"], row["recorded_at"].astimezone(UTC))
        for row in rows
        if row["record_type"] == record_type
    )
    if history and history[-1] == current:
        history = history[:-1]
    return current, history


def _restore(rows: Sequence[RowMapping]) -> RegisteredUser:
    row = rows[0]
    terms, past_terms = _records(
        rows,
        "TERMS_OF_SERVICE",
        legal.TermsOfServiceAcceptance,
        row["current_terms_version"],
        row["current_terms_accepted_at"],
    )
    privacy, past_privacy = _records(
        rows,
        "PRIVACY_NOTICE",
        legal.PrivacyNoticeAcknowledgment,
        row["current_privacy_version"],
        row["current_privacy_acknowledged_at"],
    )
    return RegisteredUser(
        user_id=values.UserId(row["user_id"]),
        telegram_identity=values.TrustedTelegramIdentity(
            values.TelegramUserId(row["telegram_user_id"]), row["telegram_username"]
        ),
        display_name=row["display_name"],
        phone=row["phone"],
        email=row["email"],
        terms_acceptance=terms,
        privacy_notice_acknowledgment=privacy,
        past_terms_acceptances=past_terms,
        past_privacy_notice_acknowledgments=past_privacy,
    )


def _fields(user: RegisteredUser, now: datetime) -> dict[str, object]:
    terms = user.terms_acceptance
    privacy = user.privacy_notice_acknowledgment
    return {
        "telegram_username": user.telegram_identity.telegram_username,
        "display_name": user.display_name,
        "phone": user.phone,
        "email": user.email,
        "current_terms_version": terms.version if terms else None,
        "current_terms_accepted_at": terms.accepted_at if terms else None,
        "current_privacy_version": privacy.version if privacy else None,
        "current_privacy_acknowledged_at": privacy.acknowledged_at if privacy else None,
        "updated_at": now,
    }


class PostgresIdentityRepository:
    def __init__(self, session: AsyncSession, clock: Callable[[], datetime]) -> None:
        self._session = session
        self._clock = clock
        self._versions: dict[values.UserId, int] = {}

    async def get_by_user_id(self, user_id: values.UserId) -> RegisteredUser | None:
        return await self._load(users.c.user_id == user_id.value)

    async def get_by_telegram_user_id(
        self, telegram_user_id: values.TelegramUserId
    ) -> RegisteredUser | None:
        return await self._load(users.c.telegram_user_id == telegram_user_id.value)

    async def _load(self, predicate: ColumnElement[bool]) -> RegisteredUser | None:
        # Keep current state and history in one READ COMMITTED statement snapshot.
        result = await self._session.execute(
            select(users, events.c.record_type, events.c.version, events.c.recorded_at)
            .outerjoin(events, users.c.user_id == events.c.user_id)
            .where(predicate)
            .order_by(events.c.id)
        )
        rows = result.mappings().all()
        if not rows:
            return None
        user = _restore(rows)
        self._versions[user.user_id] = rows[0]["row_version"]
        return user

    async def _insert_user(self, user: RegisteredUser) -> None:
        now = legal.normalize_utc_timestamp(self._clock())
        statement = users.insert().values(
            user_id=user.user_id.value,
            telegram_user_id=user.telegram_identity.telegram_user_id.value,
            created_at=now,
            **_fields(user, now),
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

    async def add(self, user: RegisteredUser) -> None:
        terms = user.terms_acceptance
        privacy = user.privacy_notice_acknowledgment
        if terms is None or privacy is None:
            raise values.RequiredLegalRecordsError("Missing registration records")
        await self._insert_user(user)
        await self._session.execute(
            events.insert().values(user_id=user.user_id.value),
            [
                {
                    "record_type": "TERMS_OF_SERVICE",
                    "version": terms.version,
                    "recorded_at": terms.accepted_at,
                },
                {
                    "record_type": "PRIVACY_NOTICE",
                    "version": privacy.version,
                    "recorded_at": privacy.acknowledged_at,
                },
            ],
        )
        self._versions[user.user_id] = 1

    async def save(self, user: RegisteredUser) -> None:
        expected = self._versions.get(user.user_id)
        if expected is None:
            raise ConcurrentIdentityUpdateError("User not loaded in this transaction")
        now = legal.normalize_utc_timestamp(self._clock())
        connection = await self._session.connection()
        result = await connection.execute(
            users.update()
            .where(
                users.c.user_id == user.user_id.value, users.c.row_version == expected
            )
            .values(row_version=users.c.row_version + 1, **_fields(user, now))
        )
        if result.rowcount == 0:
            raise ConcurrentIdentityUpdateError("Registration changed concurrently")
        self._versions[user.user_id] = expected + 1
