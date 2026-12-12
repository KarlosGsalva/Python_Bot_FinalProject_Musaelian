"""Explicit operator entry point for the registered project owner."""

import asyncio
import os
import sys
from collections.abc import Mapping

from marketplace.db.engine import create_database_engine, create_session_factory
from marketplace.db.settings import DatabaseSettings
from marketplace.identity.application import ports
from marketplace.identity.application.bootstrap import SuperModeratorBootstrapService
from marketplace.identity.domain.permissions import (
    AdministrativeAccess,
    SuperModeratorAlreadyExistsError,
)
from marketplace.identity.domain.values import IdentityValidationError, TelegramUserId
from marketplace.identity.infrastructure.uow import PostgresIdentityUnitOfWork


def parse_owner_telegram_user_id(environ: Mapping[str, str]) -> TelegramUserId:
    raw = environ.get("MARKETPLACE_SUPER_MODERATOR_TELEGRAM_USER_ID", "")
    if not isinstance(raw, str) or not raw.isascii() or not raw.isdecimal():
        raise IdentityValidationError("Invalid owner Telegram ID")
    try:
        value = int(raw)
    except ValueError:
        raise IdentityValidationError("Invalid owner Telegram ID") from None
    return TelegramUserId(value)


async def run_bootstrap(environ: Mapping[str, str]) -> AdministrativeAccess:
    owner = parse_owner_telegram_user_id(environ)
    engine = create_database_engine(DatabaseSettings.from_env(environ))
    try:
        sessions = create_session_factory(engine)
        service = SuperModeratorBootstrapService(
            lambda: PostgresIdentityUnitOfWork(sessions), owner_telegram_user_id=owner
        )
        return await service.bootstrap()
    finally:
        await engine.dispose()


def main(environ: Mapping[str, str] | None = None) -> int:
    try:
        asyncio.run(run_bootstrap(os.environ if environ is None else environ))
        return 0
    except ports.UnregisteredUserError:
        message = "Register the configured owner before bootstrap."
    except SuperModeratorAlreadyExistsError:
        message = "A supermoderator already exists."
    except ports.ConcurrentIdentityUpdateError:
        message = "Concurrent permission change. Check the owner and retry."
    except ValueError:
        message = "Invalid bootstrap configuration or identity."
    except Exception:
        # Never pass driver exceptions or connection details to the terminal.
        message = "Bootstrap failed. Check database access and migrations."
    print(message, file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
