"""Validated runtime and migration PostgreSQL settings for Notification."""

import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Self
from urllib.parse import unquote

from psycopg import pq
from sqlalchemy import make_url
from sqlalchemy.exc import ArgumentError

_ALLOWED_DATABASES = frozenset({"notification", "notification_test"})
_RUNTIME_KEY = "NOTIFICATION_DATABASE_URL"
_MIGRATION_KEY = "NOTIFICATION_MIGRATION_DATABASE_URL"
_RUNTIME_ROLE = "notification_app"
_MIGRATION_ROLE = "notification_migrator"

LIBPQ_ENV_VARS: frozenset[str] = frozenset(
    {opt.envvar.decode() for opt in pq.Conninfo.get_defaults() if opt.envvar}
) | {"PGSERVICEFILE", "PGSYSCONFDIR"}


def _has_bad_chars(value: str) -> bool:
    return any(
        ch.isspace() or unicodedata.category(ch) == "Cc" or ch == "\ufffd"
        for ch in value
    )


def reject_inherited_pg_env(environ: Mapping[str, str]) -> None:
    for var in sorted(LIBPQ_ENV_VARS):
        if var in environ:
            raise ValueError(var)


def _validate_url(value: object, key: str, expected_role: str) -> str:
    if (
        type(value) is not str
        or not value
        or _has_bad_chars(value)
        or "?" in value
        or "#" in value
    ):
        raise ValueError(key)
    try:
        url = make_url(value)
    except ArgumentError, ValueError:
        url = None
    if (
        url is None
        or url.drivername != "postgresql+psycopg"
        or url.username != expected_role
        or not url.password
        or not url.host
        or url.database not in _ALLOWED_DATABASES
        or bool(url.query)
        or (url.port is not None and not 1 <= url.port <= 65535)
        or any(
            _has_bad_chars(part)
            for part in (url.username, url.password, unquote(url.host), url.database)
        )
    ):
        raise ValueError(key)
    return value


@dataclass(frozen=True, slots=True)
class NotificationDatabaseSettings:
    """Runtime credentials only. Migrations load their own URL separately."""

    database_url: str = field(repr=False)

    def __post_init__(self) -> None:
        _validate_url(self.database_url, _RUNTIME_KEY, _RUNTIME_ROLE)

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Self:
        reject_inherited_pg_env(environ)
        return cls(
            _validate_url(environ.get(_RUNTIME_KEY, ""), _RUNTIME_KEY, _RUNTIME_ROLE)
        )


def notification_migration_url_from_env(environ: Mapping[str, str]) -> str:
    reject_inherited_pg_env(environ)
    return _validate_url(
        environ.get(_MIGRATION_KEY, ""), _MIGRATION_KEY, _MIGRATION_ROLE
    )
