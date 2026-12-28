"""Live combined PostgreSQL/PostGIS + Redis runtime HTTP tests for SRC-09d."""

from __future__ import annotations

import asyncio
import io
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from secrets import randbelow
from socket import socket
from typing import cast
from urllib.parse import unquote, urlsplit
from uuid import UUID

import httpx
import psycopg
import pytest
import sqlalchemy as sa
from psycopg.errors import ReadOnlySqlTransaction
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import QueuePool

from marketplace.db.engine import create_session_factory
from marketplace.db.settings import DatabaseSettings
from marketplace.discovery.application.detail import DetailSnapshot
from marketplace.discovery.infrastructure.detail_query import PostgresListingDetailQuery
from marketplace.http import app as http_app
from marketplace.http.logging import configure_http_logging
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.bootstrap import SuperModeratorBootstrapService
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.permissions import ALL_ADMIN_PERMISSIONS
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import TelegramUserId, UserId
from marketplace.identity.infrastructure.repository import PostgresIdentityRepository
from marketplace.identity.infrastructure.uow import PostgresIdentityUnitOfWork
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.values import ListingId
from marketplace.listings.infrastructure.tables import listing_photos, listings
from marketplace.redis.client import create_redis_client
from marketplace.redis.settings import RedisSettings

pytestmark = [pytest.mark.postgres, pytest.mark.postgis, pytest.mark.redis]

_SUPPORT = run_path(
    str(
        Path(__file__).resolve().parents[1]
        / "discovery"
        / "test_postgres_combined_search.py"
    )
)
migrator = _SUPPORT["migrator"]
_listing_row = _SUPPORT["_listing_row"]
NOW: datetime = _SUPPORT["NOW"]
CITY_MOSCOW = _SUPPORT["CITY_MOSCOW"]
CITY_DUP_A = _SUPPORT["CITY_DUP_A"]
MOSCOW = _SUPPORT["MOSCOW"]

DETAIL_PREFIX = "/api/v1/discovery/listings"
SEARCH_ROUTE = "/api/v1/discovery/search"
GW_TOKEN = "secret-gw-live-src09d-7711"
NTF_TOKEN = "secret-ntf-live-src09d-7712"
VERSIONS = RequiredLegalVersions("terms-v2", "privacy-v3")
SECRET_FILE_ID = "live-private-file-id-901"
SECRET_PHONE = "+79990001122"
SECRET_EMAIL = "live.detail.private@example.test"


class _DenyDetailAccess:
    async def may_view_detail(self, user_id: UserId, listing_id: ListingId) -> bool:
        return False


def _fresh_tg_id() -> int:
    return 1 + randbelow(2**52 - 1)


def _rl_keys(*tg_ids: int) -> list[str]:
    return [
        f"marketplace:rl:{action}:{tg_id}"
        for tg_id in tg_ids
        for action in ("listing_detail", "listing_search", "listing_radius_search")
    ]


def _headers(
    tg_id: int,
    *,
    token: str = GW_TOKEN,
    correlation_id: str | None = None,
) -> dict[str, str]:
    result = {
        "Authorization": f"Bearer {token}",
        "X-Actor-Telegram-User-Id": str(tg_id),
    }
    if correlation_id is not None:
        result["X-Correlation-Id"] = correlation_id
    return result


def _search_headers(tg_id: int) -> dict[str, str]:
    return _headers(tg_id) | {"Content-Type": "application/json"}


def _detail_url(listing_uuid: UUID) -> str:
    return f"{DETAIL_PREFIX}/{listing_uuid}"


def _http_settings() -> MarketplaceHttpSettings:
    return MarketplaceHttpSettings(
        gateway_service_token=GW_TOKEN,
        required_legal_versions=VERSIONS,
        notification_service_token=NTF_TOKEN,
    )


def _insert_user(
    engine: sa.Engine,
    *,
    user_id: UUID,
    tg_id: int,
    terms_version: str | None = VERSIONS.terms_version,
    privacy_version: str | None = VERSIONS.privacy_notice_version,
) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO marketplace.users ("
                "user_id, telegram_user_id, display_name, phone, email, "
                "current_terms_version, current_terms_accepted_at, "
                "current_privacy_version, current_privacy_acknowledged_at, "
                "created_at, updated_at"
                ") VALUES ("
                ":id, :tg, 'Live Detail Viewer', :phone, :email, "
                ":tv, :tv_at, :pv, :pv_at, :now, :now)"
            ),
            {
                "id": user_id,
                "tg": tg_id,
                "phone": SECRET_PHONE,
                "email": SECRET_EMAIL,
                "tv": terms_version,
                "tv_at": NOW if terms_version is not None else None,
                "pv": privacy_version,
                "pv_at": NOW if privacy_version is not None else None,
                "now": NOW,
            },
        )


def _seed_detail_listing(
    engine: sa.Engine,
    listing_int: int,
    *,
    photo_count: int = 0,
    owner_user_id: UUID | None = None,
    updated_at: datetime | None = None,
    **overrides: object,
) -> UUID:
    row = _listing_row(listing_int, **overrides)
    if owner_user_id is not None:
        row["owner_user_id"] = owner_user_id
    if updated_at is not None:
        row["updated_at"] = updated_at
    listing_uuid = cast(UUID, row["listing_id"])
    with engine.begin() as conn:
        conn.execute(listings.insert(), [row])
        if photo_count:
            conn.execute(
                listing_photos.insert(),
                [
                    {
                        "listing_id": listing_uuid,
                        "position": idx,
                        "file_id": f"{SECRET_FILE_ID}-{idx}",
                    }
                    for idx in reversed(range(photo_count))
                ],
            )
    return listing_uuid


@asynccontextmanager
async def _live_redis(settings: RedisSettings, *tg_ids: int) -> AsyncGenerator[Redis]:
    keys = _rl_keys(*tg_ids)
    async with create_redis_client(settings) as client:
        for key in keys:
            assert await client.execute_command("PTTL", key) == -2
        try:
            yield client
        finally:
            if keys:
                await client.execute_command("DEL", *keys)
                for key in keys:
                    assert await client.execute_command("PTTL", key) == -2


def _attach_pool_counters(engine: AsyncEngine) -> dict[str, int]:
    counts = {
        "checkout": 0,
        "checkin": 0,
        "invalidate": 0,
        "begin": 0,
        "commit": 0,
        "rollback": 0,
    }
    sync_engine = engine.sync_engine

    @event.listens_for(sync_engine, "checkout")
    def _on_checkout(*_args: object) -> None:
        counts["checkout"] += 1

    @event.listens_for(sync_engine, "checkin")
    def _on_checkin(*_args: object) -> None:
        counts["checkin"] += 1

    @event.listens_for(sync_engine, "invalidate")
    def _on_invalidate(*_args: object) -> None:
        counts["invalidate"] += 1

    @event.listens_for(sync_engine, "begin")
    def _on_begin(*_args: object) -> None:
        counts["begin"] += 1

    @event.listens_for(sync_engine, "commit")
    def _on_commit(*_args: object) -> None:
        counts["commit"] += 1

    @event.listens_for(sync_engine, "rollback")
    def _on_rollback(*_args: object) -> None:
        counts["rollback"] += 1

    return counts


def _verify_dev_db_untouched(database_settings: DatabaseSettings) -> None:
    parsed = urlsplit(database_settings.database_url)
    with psycopg.connect(
        host=parsed.hostname,
        port=parsed.port,
        user=unquote(parsed.username or ""),
        password=unquote(parsed.password or ""),
        dbname="marketplace",
    ) as conn:
        row = conn.execute(
            "SELECT count(*) FROM pg_catalog.pg_tables WHERE schemaname = 'marketplace'"
        ).fetchone()
        assert row == (0,)


def _install_tx_inspection_hooks(
    monkeypatch: pytest.MonkeyPatch,
    observed_ports: list[tuple[str, int, int, int, str]],
    tx_facts: dict[str, object],
    flags: dict[str, bool],
    session_counter: list[int],
) -> None:
    real_create_sf = create_session_factory
    real_get_id = PostgresIdentityRepository.get_by_telegram_user_id
    real_fetch = PostgresListingDetailQuery.fetch

    def counted_sf(eng: AsyncEngine) -> async_sessionmaker[AsyncSession]:
        real_maker = real_create_sf(eng)

        def wrapper(*, autobegin: bool = True) -> AsyncSession:
            session_counter[0] += 1
            return real_maker(autobegin=autobegin)

        return cast(async_sessionmaker[AsyncSession], wrapper)

    async def record_port(stage: str, session: AsyncSession) -> None:
        row = (
            await session.execute(
                text("SELECT pg_backend_pid(), transaction_timestamp()::text")
            )
        ).one()
        pid, tx_ts = row[0], row[1]
        tx = session.sync_session.get_transaction()
        assert isinstance(pid, int) and isinstance(tx_ts, str)
        assert tx is not None and session.in_transaction()
        observed_ports.append((stage, id(session), id(tx), pid, tx_ts))

    async def wrapped_id(
        self: PostgresIdentityRepository, actor_id: TelegramUserId
    ) -> RegisteredUser | None:
        await record_port("identity", self._session)
        return await real_get_id(self, actor_id)

    async def wrapped_fetch(
        self: PostgresListingDetailQuery, listing_id: ListingId
    ) -> DetailSnapshot | None:
        await record_port("query", self._session)
        if not tx_facts:
            tx_facts["user"] = str(
                await self._session.scalar(text("SELECT current_user"))
            )
            tx_facts["isolation"] = str(
                await self._session.scalar(text("SHOW transaction_isolation"))
            )
            tx_facts["read_only"] = str(
                await self._session.scalar(text("SHOW transaction_read_only"))
            )
            empty_path = await self._session.scalar(
                text("SELECT cardinality(current_schemas(false)) = 0")
            )
            assert empty_path is True
            tx_facts["empty_search_path"] = empty_path
        if flags["attempt_write"]:
            with pytest.raises(DBAPIError) as raised:
                await self._session.execute(
                    text("UPDATE marketplace.listings SET is_active = false")
                )
            assert isinstance(raised.value.orig, ReadOnlySqlTransaction)
            flags["write_rejected"] = True
            raise raised.value
        return await real_fetch(self, listing_id)

    monkeypatch.setattr(http_app, "create_session_factory", counted_sf)
    monkeypatch.setattr(
        PostgresIdentityRepository, "get_by_telegram_user_id", wrapped_id
    )
    monkeypatch.setattr(PostgresListingDetailQuery, "fetch", wrapped_fetch)


def test_live_detail_runtime_transaction_isolation_single_session_and_read_only_enforcement(
    migrator: sa.Engine,
    database_settings: DatabaseSettings,
    redis_settings: RedisSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tg_id = _fresh_tg_id()
    _insert_user(migrator, user_id=UUID(int=19101), tg_id=tg_id)
    listing_uuid = _seed_detail_listing(
        migrator, 19201, photo_count=2, title="Detail TX Camera", city_id=CITY_MOSCOW
    )

    async def exercise() -> None:
        engine = create_async_engine(
            database_settings.database_url,
            hide_parameters=True,
            pool_size=2,
            max_overflow=0,
        )
        pool_counts = _attach_pool_counters(engine)
        session_counter = [0]
        observed_ports: list[tuple[str, int, int, int, str]] = []
        tx_facts: dict[str, object] = {}
        flags = {"attempt_write": False, "write_rejected": False}
        _install_tx_inspection_hooks(
            monkeypatch, observed_ports, tx_facts, flags, session_counter
        )

        try:
            async with _live_redis(redis_settings, tg_id) as redis:
                monkeypatch.setattr(
                    http_app, "create_database_engine", lambda _cfg: engine
                )
                monkeypatch.setattr(http_app, "create_redis_client", lambda _cfg: redis)
                app = http_app.create_runtime_app(
                    {
                        "MARKETPLACE_GATEWAY_SERVICE_TOKEN": GW_TOKEN,
                        "MARKETPLACE_NOTIFICATION_SERVICE_TOKEN": NTF_TOKEN,
                        "MARKETPLACE_REQUIRED_TERMS_VERSION": VERSIONS.terms_version,
                        "MARKETPLACE_REQUIRED_PRIVACY_NOTICE_VERSION": (
                            VERSIONS.privacy_notice_version
                        ),
                        "MARKETPLACE_DATABASE_URL": database_settings.database_url,
                        "MARKETPLACE_REDIS_URL": redis_settings.redis_url,
                    }
                )
                url = _detail_url(listing_uuid)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    ok = await client.get(url, headers=_headers(tg_id))
                    assert ok.status_code == 200
                    assert ok.headers.get("Cache-Control") == "no-store"
                    assert ok.json()["listing_id"] == str(listing_uuid)
                    assert ok.json()["photo_positions"] == [0, 1]
                    assert session_counter[0] == 1
                    assert pool_counts["checkout"] == 1
                    assert pool_counts["checkin"] == 1
                    assert pool_counts["begin"] == 1
                    assert pool_counts["rollback"] == 1
                    assert pool_counts["commit"] == 0
                    assert tx_facts == {
                        "user": "marketplace_app",
                        "isolation": "read committed",
                        "read_only": "on",
                        "empty_search_path": True,
                    }
                    assert [p[0] for p in observed_ports] == ["identity", "query"]
                    assert len({p[1:] for p in observed_ports}) == 1
                    pool = engine.pool
                    assert isinstance(pool, QueuePool)
                    assert pool.checkedout() == 0

                    flags["attempt_write"] = True
                    ro = await client.get(url, headers=_headers(tg_id))
                    assert ro.status_code == 503
                    assert ro.headers.get("Cache-Control") == "no-store"
                    assert ro.json()["error"]["code"] == "UNAVAILABLE"
                    assert flags["write_rejected"] is True
                    assert pool.checkedout() == 0

                    flags["attempt_write"] = False
                    for _ in range(28):
                        assert (
                            await client.get(url, headers=_headers(tg_id))
                        ).status_code == 200
                    before_s = session_counter[0]
                    before_c = pool_counts["checkout"]
                    before_b = pool_counts["begin"]
                    before_r = pool_counts["rollback"]
                    limited = await client.get(url, headers=_headers(tg_id))
                    assert limited.status_code == 429
                    assert limited.headers.get("Cache-Control") == "no-store"
                    assert 1 <= int(limited.headers["Retry-After"]) <= 60
                    assert session_counter[0] == before_s
                    assert pool_counts["checkout"] == before_c
                    assert pool_counts["begin"] == before_b
                    assert pool_counts["rollback"] == before_r
        finally:
            await engine.dispose()

    asyncio.run(exercise())


def _patch_session_for_failure(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    fail_mode: dict[str, str | None],
) -> None:
    real_exec = session.execute
    real_rb = session.rollback
    real_close = session.close

    async def wrapped_exec(stmt: sa.Executable) -> object:
        if "search_path" in str(stmt):
            raise OperationalError("SET LOCAL", {}, RuntimeError("forced init fail"))
        return await real_exec(stmt)

    async def wrapped_rb() -> None:
        if fail_mode["kind"] == "rollback":
            raise OperationalError("ROLLBACK", {}, RuntimeError("forced rb fail"))
        await real_rb()

    async def wrapped_close() -> None:
        if fail_mode["kind"] == "close":
            await real_close()
            raise OperationalError("CLOSE", {}, RuntimeError("forced close fail"))
        await real_close()

    if fail_mode["kind"] == "init":
        monkeypatch.setattr(session, "execute", wrapped_exec)
    monkeypatch.setattr(session, "rollback", wrapped_rb)
    monkeypatch.setattr(session, "close", wrapped_close)


def _install_bounded_pool_hooks(
    monkeypatch: pytest.MonkeyPatch,
    fail_mode: dict[str, str | None],
    query_entered: asyncio.Event,
    session_counter: list[int],
    locked_pid: list[int | None],
) -> None:
    real_create_sf = create_session_factory

    def hooked_sf(eng: AsyncEngine) -> async_sessionmaker[AsyncSession]:
        real_maker = real_create_sf(eng)

        def make_session(*, autobegin: bool = True) -> AsyncSession:
            session_counter[0] += 1
            session = real_maker(autobegin=autobegin)
            _patch_session_for_failure(session, monkeypatch, fail_mode)
            return session

        return cast(async_sessionmaker[AsyncSession], make_session)

    real_fetch = PostgresListingDetailQuery.fetch

    async def hooked_fetch(
        self: PostgresListingDetailQuery, listing_id: ListingId
    ) -> DetailSnapshot | None:
        if fail_mode["kind"] == "query":
            raise OperationalError(
                "SELECT", {}, RuntimeError(f"sql leak {SECRET_FILE_ID}")
            )
        if fail_mode["kind"] == "lock":
            pid = await self._session.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(pid, int)
            locked_pid[0] = pid
            query_entered.set()
        return await real_fetch(self, listing_id)

    monkeypatch.setattr(http_app, "create_session_factory", hooked_sf)
    monkeypatch.setattr(PostgresListingDetailQuery, "fetch", hooked_fetch)


async def _assert_two_followups(
    client: httpx.AsyncClient, url: str, pool: QueuePool, tg_id: int
) -> None:
    for _ in range(2):
        ok = await client.get(url, headers=_headers(tg_id))
        assert ok.status_code == 200
        assert ok.headers.get("Cache-Control") == "no-store"
        assert pool.checkedout() == 0


async def _assert_unreachable_redis_uses_zero_pool(
    engine: AsyncEngine,
    url: str,
    pool: QueuePool,
    pool_counts: dict[str, int],
    session_counter: list[int],
    tg_id: int,
) -> None:
    with socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        dead_port = reserved.getsockname()[1]
        async with Redis(
            host="127.0.0.1",
            port=dead_port,
            retry=Retry(NoBackoff(), 0),
            socket_connect_timeout=0.5,
            socket_timeout=0.5,
        ) as dead_redis:
            dead_app = http_app._compose_runtime_app(
                _http_settings(), engine, dead_redis
            )
            before_s = session_counter[0]
            before_c = pool_counts["checkout"]
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=dead_app), base_url="http://test"
            ) as dead_http:
                res = await dead_http.get(url, headers=_headers(tg_id))
                assert res.status_code == 503
                assert res.headers.get("Cache-Control") == "no-store"
            assert session_counter[0] == before_s
            assert pool_counts["checkout"] == before_c
            assert pool.checkedout() == 0


async def _wait_for_relation_lock(
    blocker: sa.Connection, blocked_pid: int, holder_pid: int
) -> None:
    query = text(
        "SELECT :holder = ANY(pg_blocking_pids(:blocked)) "
        "AND EXISTS ("
        "  SELECT 1 FROM pg_catalog.pg_locks "
        "  WHERE pid = :blocked AND NOT granted "
        "    AND locktype = 'relation' "
        "    AND relation = 'marketplace.listings'::regclass"
        ")"
    )
    async with asyncio.timeout(5.0):
        while not blocker.scalar(query, {"holder": holder_pid, "blocked": blocked_pid}):
            await asyncio.sleep(0.01)


async def _assert_mid_query_cancel_recovers(
    migrator: sa.Engine,
    client: httpx.AsyncClient,
    url: str,
    query_entered: asyncio.Event,
    fail_mode: dict[str, str | None],
    pool: QueuePool,
    pool_counts: dict[str, int],
    locked_pid: list[int | None],
    tg_id: int,
) -> None:
    fail_mode["kind"] = "lock"
    task: asyncio.Task[httpx.Response] | None = None
    lock_conn = migrator.connect()
    try:
        lock_conn.execute(text("BEGIN"))
        holder_pid = lock_conn.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(holder_pid, int)
        lock_conn.execute(
            text("LOCK TABLE marketplace.listings IN ACCESS EXCLUSIVE MODE")
        )
        task = asyncio.create_task(client.get(url, headers=_headers(tg_id)))
        await asyncio.wait_for(query_entered.wait(), timeout=5.0)
        assert locked_pid[0] is not None
        await _wait_for_relation_lock(lock_conn, locked_pid[0], holder_pid)
        task.cancel()
        done, pending = await asyncio.wait({task}, timeout=5.0)
        assert done == {task} and not pending
        assert task.cancelled()
    finally:
        if task is not None and not task.done():
            task.cancel()
        lock_conn.rollback()
        lock_conn.close()
        fail_mode["kind"] = None
        if task is not None and not task.done():
            _, still_pending = await asyncio.wait({task}, timeout=5.0)
            assert not still_pending, "Cancelled detail task did not drain in time"
    assert pool.checkedout() == 0
    assert pool_counts["checkin"] + pool_counts["invalidate"] >= pool_counts["checkout"]
    await _assert_two_followups(client, url, pool, tg_id)


def test_live_detail_bounded_pool_recovery_across_init_cancel_cleanup_and_query_failures(
    migrator: sa.Engine,
    database_settings: DatabaseSettings,
    redis_settings: RedisSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tg_id = _fresh_tg_id()
    _insert_user(migrator, user_id=UUID(int=19301), tg_id=tg_id)
    listing_uuid = _seed_detail_listing(migrator, 19401, title="Bounded Detail Camera")
    url = _detail_url(listing_uuid)

    async def exercise() -> None:
        engine = create_async_engine(
            database_settings.database_url,
            hide_parameters=True,
            pool_size=1,
            max_overflow=0,
            pool_timeout=1.0,
        )
        pool = engine.pool
        assert isinstance(pool, QueuePool)
        pool_counts = _attach_pool_counters(engine)
        session_counter = [0]
        locked_pid: list[int | None] = [None]
        fail_mode: dict[str, str | None] = {"kind": None}
        query_entered = asyncio.Event()
        _install_bounded_pool_hooks(
            monkeypatch, fail_mode, query_entered, session_counter, locked_pid
        )

        try:
            async with _live_redis(redis_settings, tg_id) as redis:
                logs = io.StringIO()
                configure_http_logging(stream=logs)
                app = http_app._compose_runtime_app(_http_settings(), engine, redis)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    ok = await client.get(url, headers=_headers(tg_id))
                    assert ok.status_code == 200
                    assert pool.checkedout() == 0

                    await _assert_unreachable_redis_uses_zero_pool(
                        engine, url, pool, pool_counts, session_counter, tg_id
                    )

                    for kind in ("init", "rollback", "close", "query"):
                        fail_mode["kind"] = kind
                        err = await client.get(url, headers=_headers(tg_id))
                        assert err.status_code == 503
                        assert err.headers.get("Cache-Control") == "no-store"
                        assert SECRET_FILE_ID not in err.text
                        assert SECRET_FILE_ID not in logs.getvalue()
                        assert pool.checkedout() == 0
                        fail_mode["kind"] = None
                        await _assert_two_followups(client, url, pool, tg_id)

                    await _assert_mid_query_cancel_recovers(
                        migrator,
                        client,
                        url,
                        query_entered,
                        fail_mode,
                        pool,
                        pool_counts,
                        locked_pid,
                        tg_id,
                    )
        finally:
            await engine.dispose()

    asyncio.run(exercise())


async def _assert_uniform_404_transitions(
    migrator: sa.Engine,
    client: httpx.AsyncClient,
    listing_uuid: UUID,
    missing_uuid: UUID,
    tg_valid: int,
) -> list[httpx.Response]:
    trace = "fixed-live-detail-404"
    missing_resp = await client.get(
        _detail_url(missing_uuid), headers=_headers(tg_valid, correlation_id=trace)
    )
    assert missing_resp.status_code == 404
    assert missing_resp.headers.get("Cache-Control") == "no-store"
    assert missing_resp.json() == {
        "error": {"code": "NOT_FOUND", "message": "Not found", "correlation_id": trace}
    }
    responses = [missing_resp]
    edit = listings.update().where(listings.c.listing_id == listing_uuid)
    transitions = (
        {"is_restricted": True},
        {"is_restricted": False, "is_active": False},
        {
            "status": "DRAFT",
            "is_active": False,
            "is_restricted": False,
            "content_version": 2,
            "approved_content_version": None,
            "title": "Reapproved Camera",
            "normalized_title": "reapproved camera",
        },
    )
    for change in transitions:
        with migrator.begin() as conn:
            conn.execute(edit.values(**change))
        hidden = await client.get(
            _detail_url(listing_uuid), headers=_headers(tg_valid, correlation_id=trace)
        )
        assert hidden.status_code == 404
        assert hidden.headers.get("Cache-Control") == "no-store"
        assert hidden.content == missing_resp.content
        responses.append(hidden)

        with migrator.begin() as conn:
            conn.execute(
                edit.values(
                    status="APPROVED",
                    is_active=True,
                    is_restricted=False,
                    approved_content_version=listings.c.content_version,
                )
            )
        restored = await client.get(
            _detail_url(listing_uuid), headers=_headers(tg_valid)
        )
        assert restored.status_code == 200
        responses.append(restored)

    with migrator.begin() as conn:
        conn.execute(
            listing_photos.delete().where(listing_photos.c.listing_id == listing_uuid)
        )
        conn.execute(listings.delete().where(listings.c.listing_id == listing_uuid))
    deleted = await client.get(
        _detail_url(listing_uuid), headers=_headers(tg_valid, correlation_id=trace)
    )
    assert deleted.status_code == 404
    assert deleted.headers.get("Cache-Control") == "no-store"
    assert deleted.content == missing_resp.content
    responses.append(deleted)
    return responses


def test_live_detail_eligibility_transitions_reauth_uniform_404_and_privacy(
    migrator: sa.Engine,
    database_settings: DatabaseSettings,
    redis_settings: RedisSettings,
) -> None:
    tg_valid, tg_stale, tg_unreg = _fresh_tg_id(), _fresh_tg_id(), _fresh_tg_id()
    owner_uuid = UUID(int=19501)
    _insert_user(migrator, user_id=owner_uuid, tg_id=tg_valid)
    _insert_user(
        migrator, user_id=UUID(int=19502), tg_id=tg_stale, terms_version="terms-v1"
    )
    updated_at = NOW + timedelta(minutes=10)
    listing_uuid = _seed_detail_listing(
        migrator,
        19601,
        photo_count=2,
        owner_user_id=owner_uuid,
        title="Own Live Camera",
        price=RentalPrice(Decimal("0.00"), Currency.RUB, RentalPeriodUnit.DAY),
        city_id=CITY_DUP_A,
        point=MOSCOW,
        updated_at=updated_at,
    )
    missing_uuid = UUID("550e8400-e29b-41d4-a716-446655449999")

    async def exercise() -> None:
        engine = create_async_engine(
            database_settings.database_url, hide_parameters=True
        )
        logs = io.StringIO()
        configure_http_logging(stream=logs)
        try:
            async with _live_redis(
                redis_settings, tg_valid, tg_stale, tg_unreg
            ) as redis:
                app = http_app._compose_runtime_app(_http_settings(), engine, redis)
                denied_app = http_app._compose_runtime_app(
                    _http_settings(), engine, redis, detail_access=_DenyDetailAccess()
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    ok = await client.get(
                        _detail_url(listing_uuid), headers=_headers(tg_valid)
                    )
                    assert ok.status_code == 200
                    assert ok.headers.get("Cache-Control") == "no-store"
                    assert ok.json() == {
                        "listing_id": str(listing_uuid),
                        "title": "Own Live Camera",
                        "description": "Full frame digital lens kit",
                        "rental_terms": "Standard deposit",
                        "category": "PHOTO_VIDEO",
                        "price": {
                            "amount": "0.00",
                            "currency": "RUB",
                            "period_unit": "DAY",
                        },
                        "city_label": "Железногорск, Курская область",
                        "photo_positions": [0, 1],
                        "contact_mode": "IN_BOT_ONLY",
                        "created_at": NOW.isoformat().replace("+00:00", "Z"),
                        "updated_at": updated_at.isoformat().replace("+00:00", "Z"),
                    }

                    unreg = await client.get(
                        _detail_url(listing_uuid), headers=_headers(tg_unreg)
                    )
                    assert unreg.status_code == 404
                    assert unreg.headers.get("Cache-Control") == "no-store"
                    assert unreg.json()["error"]["code"] == "UNREGISTERED"

                    stale = await client.get(
                        _detail_url(listing_uuid), headers=_headers(tg_stale)
                    )
                    assert stale.status_code == 403
                    assert stale.headers.get("Cache-Control") == "no-store"
                    assert stale.json()["error"]["code"] == "LEGAL_RECORDS_REQUIRED"

                    transition_resps = await _assert_uniform_404_transitions(
                        migrator, client, listing_uuid, missing_uuid, tg_valid
                    )

                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=denied_app),
                    base_url="http://test",
                ) as denied_client:
                    forbidden = await denied_client.get(
                        _detail_url(missing_uuid), headers=_headers(tg_valid)
                    )
                    assert forbidden.status_code == 403
                    assert forbidden.headers.get("Cache-Control") == "no-store"
                    assert forbidden.json()["error"]["code"] == "FORBIDDEN"

                for secret in (
                    SECRET_FILE_ID,
                    SECRET_PHONE,
                    SECRET_EMAIL,
                    str(owner_uuid),
                    str(CITY_DUP_A.value),
                    "55.7558",
                    "37.6173",
                    GW_TOKEN,
                ):
                    for resp in (ok, unreg, stale, forbidden, *transition_resps):
                        assert secret not in resp.text
                    assert secret not in logs.getvalue()
        finally:
            await engine.dispose()

    asyncio.run(exercise())
    _verify_dev_db_untouched(database_settings)


async def _bootstrap_super_moderator(
    migrator: sa.Engine, engine: AsyncEngine, super_user_id: UUID, super_tg_id: int
) -> None:
    sf = create_session_factory(engine)
    access = await SuperModeratorBootstrapService(
        lambda: PostgresIdentityUnitOfWork(sf),
        owner_telegram_user_id=TelegramUserId(super_tg_id),
    ).bootstrap()
    assert access.is_super_moderator is True
    with migrator.begin() as conn:
        row = conn.execute(
            text(
                "SELECT is_super_moderator FROM marketplace.administrative_access "
                "WHERE user_id = :id"
            ),
            {"id": super_user_id},
        ).fetchone()
        assert row == (True,)
        perms = {
            r[0]
            for r in conn.execute(
                text(
                    "SELECT permission "
                    "FROM marketplace.administrative_access_permissions "
                    "WHERE user_id = :id"
                ),
                {"id": super_user_id},
            ).fetchall()
        }
        assert perms == {p.name for p in ALL_ADMIN_PERMISSIONS}


def test_live_detail_persisted_super_moderator_obeys_uniform_http_quotas_with_zero_db_on_429_and_503(
    migrator: sa.Engine,
    database_settings: DatabaseSettings,
    redis_settings: RedisSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    super_tg_id = _fresh_tg_id()
    super_user_id = UUID(int=19701)
    _insert_user(migrator, user_id=super_user_id, tg_id=super_tg_id)
    listing_a = _seed_detail_listing(migrator, 19801, title="Super Mod Detail A")
    listing_b = _seed_detail_listing(migrator, 19802, title="Super Mod Detail B")
    missing_uuid = UUID("550e8400-e29b-41d4-a716-446655448888")

    async def exercise() -> None:
        engine = create_async_engine(
            database_settings.database_url, hide_parameters=True
        )
        pool_counts = _attach_pool_counters(engine)
        session_counter = [0]

        try:
            await _bootstrap_super_moderator(
                migrator, engine, super_user_id, super_tg_id
            )
            real_create_sf = create_session_factory

            def counted_sf(eng: AsyncEngine) -> async_sessionmaker[AsyncSession]:
                real_maker = real_create_sf(eng)

                def wrapper(*, autobegin: bool = True) -> AsyncSession:
                    session_counter[0] += 1
                    return real_maker(autobegin=autobegin)

                return cast(async_sessionmaker[AsyncSession], wrapper)

            monkeypatch.setattr(http_app, "create_session_factory", counted_sf)

            async with _live_redis(redis_settings, super_tg_id) as redis:
                app = http_app._compose_runtime_app(_http_settings(), engine, redis)
                denied_app = http_app._compose_runtime_app(
                    _http_settings(), engine, redis, detail_access=_DenyDetailAccess()
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    # Invalid pre-quota calls consume zero Redis quota and zero DB.
                    s_pre, c_pre = session_counter[0], pool_counts["checkout"]
                    for url, body in (
                        (f"{DETAIL_PREFIX}/{str(listing_a).upper()}", None),
                        (f"{_detail_url(listing_a)}?bad=1", None),
                        (_detail_url(listing_a), b"{}"),
                    ):
                        bad = await client.request(
                            "GET", url, headers=_headers(super_tg_id), content=body
                        )
                        assert bad.status_code == 400
                        assert bad.headers.get("Cache-Control") == "no-store"
                    assert session_counter[0] == s_pre
                    assert pool_counts["checkout"] == c_pre
                    key = f"marketplace:rl:listing_detail:{super_tg_id}"
                    assert await redis.execute_command("PTTL", key) == -2

                    # 404 NOT_FOUND (#1) and 403 FORBIDDEN (#2) both charge quota.
                    nf = await client.get(
                        _detail_url(missing_uuid), headers=_headers(super_tg_id)
                    )
                    assert nf.status_code == 404
                    assert await redis.execute_command("GET", key) == "1"

                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=denied_app),
                    base_url="http://test",
                ) as denied_client:
                    fb = await denied_client.get(
                        _detail_url(listing_a), headers=_headers(super_tg_id)
                    )
                    assert fb.status_code == 403
                    assert await redis.execute_command("GET", key) == "2"

                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    # Genuine concurrent authenticated HTTP burst for remaining 28 slots.
                    hdrs = _headers(super_tg_id)
                    s_burst, c_burst = session_counter[0], pool_counts["checkout"]
                    burst = await asyncio.gather(
                        *(
                            client.get(
                                _detail_url(listing_a if i % 2 == 0 else listing_b),
                                headers=hdrs,
                            )
                            for i in range(34)
                        )
                    )
                    codes = sorted(r.status_code for r in burst)
                    assert codes == [200] * 28 + [429] * 6
                    assert session_counter[0] - s_burst == 28
                    assert pool_counts["checkout"] - c_burst == 28
                    assert await redis.execute_command("GET", key) == "36"

                    s_before, c_before = session_counter[0], pool_counts["checkout"]
                    limited = await client.get(_detail_url(listing_a), headers=hdrs)
                    assert limited.status_code == 429
                    assert limited.headers.get("Cache-Control") == "no-store"
                    assert 1 <= int(limited.headers["Retry-After"]) <= 60
                    assert session_counter[0] == s_before
                    assert pool_counts["checkout"] == c_before
                    assert await redis.execute_command("GET", key) == "37"

                    # Search counters remain independent while detail is exhausted.
                    search_hdrs = _search_headers(super_tg_id)
                    plain = await client.post(
                        SEARCH_ROUTE, content=b"{}", headers=search_hdrs
                    )
                    rad_body = json.dumps(
                        {
                            "radius": {
                                "latitude": "55.755800",
                                "longitude": "37.617300",
                                "radius_km": 5,
                            }
                        }
                    )
                    rad = await client.post(
                        SEARCH_ROUTE, content=rad_body, headers=search_hdrs
                    )
                    assert plain.status_code == 200 and rad.status_code == 200
                    search_key = f"marketplace:rl:listing_search:{super_tg_id}"
                    radius_key = f"marketplace:rl:listing_radius_search:{super_tg_id}"
                    assert await redis.execute_command("GET", search_key) == "1"
                    assert await redis.execute_command("GET", radius_key) == "1"
                    assert await redis.execute_command("GET", key) == "37"

                pool = engine.pool
                assert isinstance(pool, QueuePool)
                await _assert_unreachable_redis_uses_zero_pool(
                    engine,
                    _detail_url(listing_a),
                    pool,
                    pool_counts,
                    session_counter,
                    super_tg_id,
                )
        finally:
            await engine.dispose()

    asyncio.run(exercise())
