"""PostgreSQL projections in an explicitly read-only transaction."""

from dataclasses import fields
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace
from typing import Any, Self, cast

from sqlalchemy import RowMapping, Select, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from marketplace.discovery.domain.location import CityId
from marketplace.identity.domain.values import UserId
from marketplace.identity.infrastructure import permissions
from marketplace.identity.infrastructure.repository import PostgresIdentityRepository
from marketplace.listings.application import read_ports
from marketplace.listings.domain.eligibility import ListingStatus
from marketplace.listings.domain.submission import ModerationListing
from marketplace.listings.domain.values import ListingCategory, ListingId, SubmissionId
from marketplace.listings.infrastructure.mapping import restore_price
from marketplace.listings.infrastructure.repository import LISTINGS_WITH_PHOTOS
from marketplace.listings.infrastructure.submission_mapping import (
    restore_moderation_listing,
)
from marketplace.listings.infrastructure.tables import listing_photos, listings

_utc_now = partial(datetime.now, UTC)
_COLUMNS = listings.c

_STATE_NAMES = tuple(field.name for field in fields(read_ports.AdminListingState))
_STATE_QUERY = select(*(_COLUMNS[name] for name in _STATE_NAMES))
_READY = (
    _COLUMNS.description.is_not(None)
    & _COLUMNS.rental_terms.is_not(None)
    & _COLUMNS.category.is_not(None)
    & _COLUMNS.price_amount.is_not(None)
    & _COLUMNS.city_id.is_not(None)
).label("is_ready_for_submission")


def build_owner_listings_statement(
    owner_user_id: UserId, *, status: ListingStatus | None, limit: int, offset: int
) -> Select[tuple[object, ...]]:
    query = _STATE_QUERY.add_columns(
        _COLUMNS.title,
        _COLUMNS.category,
        _COLUMNS.price_amount,
        _COLUMNS.price_currency,
        _COLUMNS.price_period_unit,
        _COLUMNS.city_id,
        _COLUMNS.created_at,
        _READY,
    ).where(_COLUMNS.owner_user_id == owner_user_id.value)
    if status is not None:
        query = query.where(_COLUMNS.status == status.value)
    query = query.order_by(_COLUMNS.created_at.desc(), _COLUMNS.listing_id.desc())
    return query.limit(limit + 1).offset(offset)


def _state_fields(row: RowMapping) -> dict[str, Any]:
    data = {name: row[name] for name in _STATE_NAMES}
    submission = data["active_submission_id"]
    data.update(
        listing_id=ListingId(data["listing_id"]),
        owner_user_id=UserId(data["owner_user_id"]),
        status=ListingStatus(data["status"]),
        active_submission_id=SubmissionId(submission)
        if submission is not None
        else None,
        updated_at=data["updated_at"].astimezone(UTC),
    )
    return data


def _summary(row: RowMapping) -> read_ports.OwnerListingSummary:
    category, city_id = row["category"], row["city_id"]
    return read_ports.OwnerListingSummary(
        **_state_fields(row),
        title=row["title"],
        is_ready_for_submission=row["is_ready_for_submission"],
        category=ListingCategory(category) if category is not None else None,
        price=restore_price(row),
        city_id=CityId(city_id) if city_id is not None else None,
        created_at=row["created_at"].astimezone(UTC),
    )


class PostgresListingReadRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_owner_listings(
        self,
        owner_user_id: UserId,
        *,
        status: ListingStatus | None,
        limit: int,
        offset: int,
    ) -> tuple[read_ports.OwnerListingSummary, ...]:
        statement = build_owner_listings_statement(
            owner_user_id, status=status, limit=limit, offset=offset
        )
        result = await self._session.execute(statement)
        return tuple(_summary(row) for row in result.mappings())

    async def get_owner_listing(
        self, owner_user_id: UserId, listing_id: ListingId
    ) -> ModerationListing | None:
        result = await self._session.execute(
            LISTINGS_WITH_PHOTOS.where(
                _COLUMNS.listing_id == listing_id.value,
                _COLUMNS.owner_user_id == owner_user_id.value,
            ).order_by(listing_photos.c.position)
        )
        rows = result.mappings().all()
        return restore_moderation_listing(rows)[1] if rows else None

    async def get_admin_listing_state(
        self, listing_id: ListingId
    ) -> read_ports.AdminListingState | None:
        statement = _STATE_QUERY.where(_COLUMNS.listing_id == listing_id.value)
        row = (await self._session.execute(statement)).mappings().one_or_none()
        if row is None:
            return None
        return read_ports.AdminListingState(**_state_fields(row))


class PostgresListingReadUnitOfWork:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def __aenter__(self) -> Self:
        self._session = self._sessions(autobegin=False)
        try:
            await self._session.begin()
            options = {"isolation_level": "READ COMMITTED"}
            await self._session.connection(execution_options=options)
            await self._session.execute(text("SET TRANSACTION READ ONLY"))
            identities = PostgresIdentityRepository(self._session, _utc_now)
            access = permissions.PostgresAdministrativeAccessRepository(
                self._session, _utc_now
            )
            self.identities = cast(
                read_ports.IdentityLookup,
                SimpleNamespace(
                    get_by_telegram_user_id=identities.get_by_telegram_user_id
                ),
            )
            self.administrative_access = cast(
                read_ports.AdministrativeAccessLookup,
                SimpleNamespace(get_by_user_id=access.get_by_user_id),
            )
            self.reads = PostgresListingReadRepository(self._session)
        except BaseException:
            await self._session.close()
            raise
        return self

    async def __aexit__(self, *_exc: object) -> None:
        try:
            if self._session.in_transaction():
                await self._session.rollback()
        finally:
            await self._session.close()
