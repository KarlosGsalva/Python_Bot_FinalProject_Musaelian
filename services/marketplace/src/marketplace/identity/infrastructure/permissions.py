"""Transactional administrative access, permission checks and audit writes."""

from collections.abc import Callable
from datetime import datetime

from psycopg.errors import UniqueViolation
from sqlalchemy import ColumnElement, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from marketplace.identity.application import ports
from marketplace.identity.domain.grants import PermissionAuditRecord
from marketplace.identity.domain.legal import normalize_utc_timestamp
from marketplace.identity.domain.permissions import (
    AdministrativeAccess,
    AdminPermission,
    SuperModeratorAlreadyExistsError,
    has_administrative_permission,
    validate_admin_permission,
)
from marketplace.identity.domain.values import IdentityValidationError, UserId
from marketplace.identity.infrastructure import tables

_ACCESS = tables.administrative_access
_GRANTS = tables.administrative_access_permissions

type _Snapshot = tuple[int, frozenset[AdminPermission]]


class PostgresAdministrativeAccessRepository:
    def __init__(self, session: AsyncSession, clock: Callable[[], datetime]) -> None:
        self._session = session
        self._clock = clock
        self._snapshots: dict[UserId, _Snapshot | None] = {}

    async def get_by_user_id(self, user_id: UserId) -> AdministrativeAccess | None:
        access = await self._load(_ACCESS.c.user_id == user_id.value)
        if access is None:
            self._snapshots[user_id] = None
        return access

    async def get_super_moderator(self) -> AdministrativeAccess | None:
        return await self._load(_ACCESS.c.is_super_moderator.is_(True))

    async def _load(
        self, predicate: ColumnElement[bool]
    ) -> AdministrativeAccess | None:
        result = await self._session.execute(
            select(_ACCESS, _GRANTS.c.permission)
            .outerjoin(_GRANTS, _GRANTS.c.user_id == _ACCESS.c.user_id)
            .where(predicate)
        )
        rows = result.all()
        if not rows:
            return None
        row = rows[0]
        user_id = UserId(row.user_id)
        permissions = frozenset(
            AdminPermission[r.permission] for r in rows if r.permission is not None
        )
        access = AdministrativeAccess(user_id, row.is_super_moderator, permissions)
        self._snapshots[user_id] = (row.row_version, permissions)
        return access

    async def save(self, access: AdministrativeAccess) -> None:
        expected, previous = self._snapshots.get(access.user_id) or (0, frozenset())
        try:
            await self._write_access(access, expected)
        except IntegrityError as error:
            if isinstance(error.orig, UniqueViolation):
                match error.orig.diag.constraint_name:
                    case "uq_single_super_moderator":
                        raise SuperModeratorAlreadyExistsError from error
                    case "administrative_access_pkey":
                        raise ports.ConcurrentIdentityUpdateError from error
            raise
        removed = previous - access.permissions
        added = access.permissions - previous
        if removed:
            await self._session.execute(
                _GRANTS.delete().where(
                    _GRANTS.c.user_id == access.user_id.value,
                    _GRANTS.c.permission.in_([p.name for p in removed]),
                )
            )
        if added:
            await self._session.execute(
                _GRANTS.insert().values(user_id=access.user_id.value),
                [{"permission": p.name} for p in added],
            )
        self._snapshots[access.user_id] = (expected + 1, access.permissions)

    async def _write_access(self, access: AdministrativeAccess, expected: int) -> None:
        now = normalize_utc_timestamp(self._clock())
        if not expected:
            await self._session.execute(
                _ACCESS.insert().values(
                    user_id=access.user_id.value,
                    is_super_moderator=access.is_super_moderator,
                    updated_at=now,
                )
            )
            return
        target = _ACCESS.c.user_id == access.user_id.value
        version = _ACCESS.c.row_version
        locked = await self._session.scalar(
            select(version).where(target).with_for_update()
        )
        if locked != expected:
            raise ports.ConcurrentIdentityUpdateError
        connection = await self._session.connection()
        result = await connection.execute(
            _ACCESS.update()
            .where(target, version == expected)
            .values(
                is_super_moderator=access.is_super_moderator,
                row_version=version + 1,
                updated_at=now,
            )
        )
        if result.rowcount == 0:
            raise ports.ConcurrentIdentityUpdateError

    async def require_permission_for_commit(
        self, user_id: UserId, permission: AdminPermission
    ) -> None:
        """Hold the actor's shared lock until the protected transaction ends."""
        if not isinstance(user_id, UserId):
            raise IdentityValidationError("A validated actor user ID is required")
        validate_admin_permission(permission)
        result = await self._session.execute(
            select(_ACCESS.c.user_id, _ACCESS.c.is_super_moderator)
            .where(_ACCESS.c.user_id == user_id.value)
            .with_for_update(read=True)
        )
        row = result.one_or_none()
        if row is None:
            raise ports.AuthorizationDeniedError
        # A separate statement sees grants committed while FOR SHARE was waiting.
        names = await self._session.scalars(
            select(_GRANTS.c.permission).where(_GRANTS.c.user_id == user_id.value)
        )
        try:
            current = AdministrativeAccess(
                UserId(row.user_id),
                row.is_super_moderator,
                frozenset(AdminPermission[name] for name in names),
            )
        except IdentityValidationError as error:
            raise ports.AuthorizationDeniedError from error
        if not has_administrative_permission(user_id, current, permission):
            raise ports.AuthorizationDeniedError


class PostgresPermissionAuditRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, record: PermissionAuditRecord) -> None:
        await self._session.execute(
            tables.permission_audit_records.insert().values(
                actor_user_id=record.actor_user_id.value,
                target_user_id=record.target_user_id.value,
                action=record.action.name,
                permissions=sorted(p.name for p in record.permissions),
                reason=record.reason,
                recorded_at=record.recorded_at,
            )
        )
