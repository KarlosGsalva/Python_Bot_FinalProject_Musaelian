from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Self

from sqlalchemy import make_url
from sqlalchemy.exc import ArgumentError


def _database_url(environ: Mapping[str, str], key: str) -> str:
    value = environ.get(key, "")
    try:
        url = make_url(value)
    except ArgumentError, ValueError:
        # Parser errors can contain credentials. Report only the setting name.
        url = None
    if (
        url is None
        or url.drivername != "postgresql+psycopg"
        or not url.host
        or not url.database
        or not url.username
        or not url.password
        or (url.port is not None and not 1 <= url.port <= 65535)
        or any(char.isspace() for char in value)
    ):
        raise ValueError(
            f"{key} requires a valid postgresql+psycopg:// URL with credentials"
        )
    return value


@dataclass(frozen=True, slots=True)
class DatabaseSettings:
    """Runtime credentials only. Migrations load their own URL separately."""

    database_url: str = field(repr=False)

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Self:
        return cls(_database_url(environ, "MARKETPLACE_DATABASE_URL"))


def migration_url_from_env(environ: Mapping[str, str]) -> str:
    return _database_url(environ, "MARKETPLACE_MIGRATION_DATABASE_URL")
