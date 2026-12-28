"""Live combined PostgreSQL/PostGIS + Redis runtime HTTP tests for SRC-09c."""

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
from marketplace.discovery.domain.location import CityCatalogEntry, CityId
from marketplace.discovery.domain.results import SearchRequest, SearchRow
from marketplace.discovery.infrastructure.repository import (
    PostgresCityCatalogRepository,
)
from marketplace.discovery.infrastructure.search_rows import PostgresListingSearch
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
from marketplace.listings.infrastructure.tables import listings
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
NEAR_MOSCOW = _SUPPORT["NEAR_MOSCOW"]
CROSS_BORDER = _SUPPORT["CROSS_BORDER"]

ROUTE = "/api/v1/discovery/search"
GW_TOKEN = "secret-gw-live-src09c-7711"
NTF_TOKEN = "secret-ntf-live-src09c-7712"
VERSIONS = RequiredLegalVersions("terms-v2", "privacy-v3")
SECRET_DESC = "live_private_desc_sentinel_901"
SECRET_PHONE = "+79990001122"
SECRET_EMAIL = "live.private@example.test"


class _DenySearchAccess:
    async def may_search(self, user_id: UserId) -> bool:
        return False


def _fresh_tg_id() -> int:
    return 1 + randbelow(2**52 - 1)


def _rl_keys(*tg_ids: int) -> list[str]:
    return [
        f"marketplace:rl:{action}:{tg_id}"
        for tg_id in tg_ids
        for action in ("listing_search", "listing_radius_search")
    ]


def _headers(tg_id: int, *, token: str = GW_TOKEN) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "X-Actor-Telegram-User-Id": str(tg_id),
        "Content-Type": "application/json",
    }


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
                ":id, :tg, 'Live Viewer', :phone, :email, "
                ":tv, :now, :pv, :now, :now, :now)"
            ),
            {
                "id": user_id,
                "tg": tg_id,
                "phone": SECRET_PHONE,
                "email": SECRET_EMAIL,
                "tv": terms_version,
                "pv": privacy_version,
                "now": NOW,
            },
        )


def _seed_listings(engine: sa.Engine, rows: list[dict[str, object]]) -> None:
    with engine.begin() as conn:
        conn.execute(listings.insert(), rows)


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
    real_get_city = PostgresCityCatalogRepository.get_by_id
    real_fetch = PostgresListingSearch.fetch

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

    async def wrapped_city(
        self: PostgresCityCatalogRepository, city_id: CityId
    ) -> CityCatalogEntry | None:
        await record_port("city", self._session)
        return await real_get_city(self, city_id)

    async def wrapped_fetch(
        self: PostgresListingSearch, request: SearchRequest
    ) -> tuple[SearchRow, ...]:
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
        return await real_fetch(self, request)

    monkeypatch.setattr(http_app, "create_session_factory", counted_sf)
    monkeypatch.setattr(
        PostgresIdentityRepository, "get_by_telegram_user_id", wrapped_id
    )
    monkeypatch.setattr(PostgresCityCatalogRepository, "get_by_id", wrapped_city)
    monkeypatch.setattr(PostgresListingSearch, "fetch", wrapped_fetch)


def test_live_runtime_transaction_isolation_single_session_and_read_only_enforcement(
    migrator: sa.Engine,
    database_settings: DatabaseSettings,
    redis_settings: RedisSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tg_id = _fresh_tg_id()
    _insert_user(migrator, user_id=UUID(int=9101), tg_id=tg_id)
    _seed_listings(
        migrator,
        [
            _listing_row(
                9201,
                title="Дрель Ёж",
                description=SECRET_DESC,
                city_id=CITY_MOSCOW,
                point=MOSCOW,
            )
        ],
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
                body = json.dumps({"city_id": str(CITY_MOSCOW.value)})
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    ok = await client.post(ROUTE, content=body, headers=_headers(tg_id))
                    assert ok.status_code == 200
                    assert len(ok.json()["items"]) == 1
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
                    assert [p[0] for p in observed_ports] == [
                        "identity",
                        "city",
                        "query",
                    ]
                    assert len({p[1:] for p in observed_ports}) == 1
                    pool = engine.pool
                    assert isinstance(pool, QueuePool)
                    assert pool.checkedout() == 0

                    flags["attempt_write"] = True
                    ro = await client.post(ROUTE, content=body, headers=_headers(tg_id))
                    assert ro.status_code == 503
                    assert ro.json()["error"]["code"] == "UNAVAILABLE"
                    assert flags["write_rejected"] is True
                    assert pool.checkedout() == 0

                    flags["attempt_write"] = False
                    rad_body = json.dumps(
                        {
                            "radius": {
                                "latitude": "55.755800",
                                "longitude": "37.617300",
                                "radius_km": 5,
                            }
                        }
                    )
                    for _ in range(5):
                        assert (
                            await client.post(
                                ROUTE, content=rad_body, headers=_headers(tg_id)
                            )
                        ).status_code == 200
                    before_sessions = session_counter[0]
                    before_checkouts = pool_counts["checkout"]
                    before_begins = pool_counts["begin"]
                    before_rollbacks = pool_counts["rollback"]
                    limited = await client.post(
                        ROUTE, content=rad_body, headers=_headers(tg_id)
                    )
                    assert limited.status_code == 429
                    assert session_counter[0] == before_sessions
                    assert pool_counts["checkout"] == before_checkouts
                    assert pool_counts["begin"] == before_begins
                    assert pool_counts["rollback"] == before_rollbacks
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

    real_fetch = PostgresListingSearch.fetch

    async def hooked_fetch(
        self: PostgresListingSearch, req: SearchRequest
    ) -> tuple[SearchRow, ...]:
        if fail_mode["kind"] == "query":
            raise OperationalError(
                "SELECT", {}, RuntimeError(f"sql leak {SECRET_DESC}")
            )
        if fail_mode["kind"] == "lock":
            pid = await self._session.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(pid, int)
            locked_pid[0] = pid
            query_entered.set()
        return await real_fetch(self, req)

    monkeypatch.setattr(http_app, "create_session_factory", hooked_sf)
    monkeypatch.setattr(PostgresListingSearch, "fetch", hooked_fetch)


async def _assert_two_followups(
    client: httpx.AsyncClient, pool: QueuePool, tg_id: int
) -> None:
    for _ in range(2):
        ok = await client.post(ROUTE, content=b"{}", headers=_headers(tg_id))
        assert ok.status_code == 200
        assert len(ok.json()["items"]) == 1
        assert pool.checkedout() == 0


async def _assert_unreachable_redis_uses_zero_pool(
    engine: AsyncEngine,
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
                res = await dead_http.post(
                    ROUTE, content=b"{}", headers=_headers(tg_id)
                )
                assert res.status_code == 503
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
        task = asyncio.create_task(
            client.post(ROUTE, content=b"{}", headers=_headers(tg_id))
        )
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
            assert not still_pending, "Cancelled search task did not drain in time"
    assert pool.checkedout() == 0
    assert pool_counts["checkin"] + pool_counts["invalidate"] >= pool_counts["checkout"]
    await _assert_two_followups(client, pool, tg_id)


def test_live_bounded_pool_recovery_across_init_cancel_cleanup_and_query_failures(
    migrator: sa.Engine,
    database_settings: DatabaseSettings,
    redis_settings: RedisSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tg_id = _fresh_tg_id()
    _insert_user(migrator, user_id=UUID(int=9301), tg_id=tg_id)
    _seed_listings(migrator, [_listing_row(9401, title="Bounded Pool Camera")])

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
                    # (a) Normal 200 OK.
                    assert (
                        await client.post(ROUTE, content=b"{}", headers=_headers(tg_id))
                    ).status_code == 200
                    assert pool.checkedout() == 0

                    # (b) Unreachable Redis -> 503 with zero sessions/checkouts.
                    await _assert_unreachable_redis_uses_zero_pool(
                        engine, pool, pool_counts, session_counter, tg_id
                    )

                    # (c) Transaction initialization failure -> 503 + recovery.
                    fail_mode["kind"] = "init"
                    init_err = await client.post(
                        ROUTE, content=b"{}", headers=_headers(tg_id)
                    )
                    assert init_err.status_code == 503
                    assert pool.checkedout() == 0
                    fail_mode["kind"] = None
                    await _assert_two_followups(client, pool, tg_id)

                    # (d) Mid-query cancellation against locked table -> recovery.
                    await _assert_mid_query_cancel_recovers(
                        migrator,
                        client,
                        query_entered,
                        fail_mode,
                        pool,
                        pool_counts,
                        locked_pid,
                        tg_id,
                    )

                    # (e) Forced rollback failure -> 503 + recovery.
                    fail_mode["kind"] = "rollback"
                    rb_err = await client.post(
                        ROUTE, content=b"{}", headers=_headers(tg_id)
                    )
                    assert rb_err.status_code == 503
                    assert pool.checkedout() == 0
                    fail_mode["kind"] = None
                    await _assert_two_followups(client, pool, tg_id)

                    # (f) Forced close failure -> 503 + recovery.
                    fail_mode["kind"] = "close"
                    cl_err = await client.post(
                        ROUTE, content=b"{}", headers=_headers(tg_id)
                    )
                    assert cl_err.status_code == 503
                    assert pool.checkedout() == 0
                    fail_mode["kind"] = None
                    await _assert_two_followups(client, pool, tg_id)

                    # (g) SQL query failure -> sanitized 503 + recovery.
                    fail_mode["kind"] = "query"
                    q_err = await client.post(
                        ROUTE, content=b"{}", headers=_headers(tg_id)
                    )
                    assert q_err.status_code == 503
                    assert SECRET_DESC not in q_err.text
                    assert SECRET_DESC not in logs.getvalue()
                    assert pool.checkedout() == 0
                    fail_mode["kind"] = None
                    await _assert_two_followups(client, pool, tg_id)
        finally:
            await engine.dispose()

    asyncio.run(exercise())


async def _collect_single_item_pages(
    client: httpx.AsyncClient,
    tg_valid: int,
    base_payload: dict[str, object],
) -> list[dict[str, object]]:
    pages: list[dict[str, object]] = []
    for offset, expected_more, expected_next in (
        (0, True, 1),
        (1, True, 2),
        (2, False, None),
    ):
        resp = await client.post(
            ROUTE,
            content=json.dumps(base_payload | {"limit": 1, "offset": offset}),
            headers=_headers(tg_valid),
        )
        assert resp.status_code == 200
        page = resp.json()
        assert page["has_more"] is expected_more
        assert page["next_offset"] == expected_next
        pages.append(page["items"][0])
    return pages


async def _assert_multipage_navigation_and_transitions(
    migrator: sa.Engine,
    client: httpx.AsyncClient,
    tg_valid: int,
    monkeypatch: pytest.MonkeyPatch,
) -> httpx.Response:
    # Discriminating subsequent-page orderings: NEWEST != PRICE_DESC != PRICE_ASC.
    newest_items = await _collect_single_item_pages(
        client, tg_valid, {"sort": "NEWEST"}
    )
    assert [i["listing_id"] for i in newest_items] == [
        str(UUID(int=9601)),
        str(UUID(int=9603)),
        str(UUID(int=9602)),
    ]

    price_base: dict[str, object] = {"price": {"currency": "RUB", "period_unit": "DAY"}}
    asc_items = await _collect_single_item_pages(
        client, tg_valid, price_base | {"sort": "PRICE_ASC"}
    )
    assert [i["listing_id"] for i in asc_items] == [
        str(UUID(int=9601)),
        str(UUID(int=9602)),
        str(UUID(int=9603)),
    ]

    desc_items = await _collect_single_item_pages(
        client, tg_valid, price_base | {"sort": "PRICE_DESC"}
    )
    assert [i["listing_id"] for i in desc_items] == [
        str(UUID(int=9603)),
        str(UUID(int=9602)),
        str(UUID(int=9601)),
    ]
    assert desc_items[0]["city_label"] == "Железногорск, Курская область"

    # Valid atomic LST-005 transitions, reapproval, and visible-before-delete.
    target_id = UUID(int=9602)
    edit = listings.update().where(listings.c.listing_id == target_id)
    all_visible = [str(UUID(int=9601)), str(UUID(int=9603)), str(target_id)]
    without_target = [str(UUID(int=9601)), str(UUID(int=9603))]

    for change in (
        {"is_active": False},
        {"is_restricted": True},
        {
            "content_version": 2,
            "approved_content_version": None,
            "status": "DRAFT",
            "title": "Edited camera",
            "normalized_title": "edited camera",
            "is_active": False,
        },
    ):
        with migrator.begin() as conn:
            conn.execute(edit.values(**change))
        hidden = await client.post(
            ROUTE, content=json.dumps({"sort": "NEWEST"}), headers=_headers(tg_valid)
        )
        assert hidden.status_code == 200
        assert [i["listing_id"] for i in hidden.json()["items"]] == without_target

        with migrator.begin() as conn:
            conn.execute(
                edit.values(
                    status="APPROVED",
                    is_active=True,
                    is_restricted=False,
                    approved_content_version=listings.c.content_version,
                )
            )
        restored = await client.post(
            ROUTE, content=json.dumps({"sort": "NEWEST"}), headers=_headers(tg_valid)
        )
        assert restored.status_code == 200
        assert [i["listing_id"] for i in restored.json()["items"]] == all_visible

    # Delete while verified visible and confirm exclusion.
    with migrator.begin() as conn:
        conn.execute(listings.delete().where(listings.c.listing_id == target_id))
    after_delete = await client.post(
        ROUTE, content=json.dumps({"sort": "NEWEST"}), headers=_headers(tg_valid)
    )
    assert after_delete.status_code == 200
    assert [i["listing_id"] for i in after_delete.json()["items"]] == without_target

    return await _assert_mid_request_city_retirement(
        migrator, client, tg_valid, monkeypatch
    )


async def _assert_mid_request_city_retirement(
    migrator: sa.Engine,
    client: httpx.AsyncClient,
    tg_valid: int,
    monkeypatch: pytest.MonkeyPatch,
) -> httpx.Response:
    real_get_city = PostgresCityCatalogRepository.get_by_id
    real_fetch = PostgresListingSearch.fetch
    hook_state = {"catalog_active": False, "retired_mid_request": False}

    async def observe_city(
        self: PostgresCityCatalogRepository, city_id: CityId
    ) -> CityCatalogEntry | None:
        entry = await real_get_city(self, city_id)
        if entry is not None and entry.city_id == CITY_MOSCOW:
            hook_state["catalog_active"] = entry.status.value == "ACTIVE"
        return entry

    async def retire_before_fetch(
        self: PostgresListingSearch, request: SearchRequest
    ) -> tuple[SearchRow, ...]:
        if hook_state["catalog_active"] and not hook_state["retired_mid_request"]:
            with migrator.begin() as conn:
                conn.execute(
                    text(
                        "UPDATE marketplace.city_catalog "
                        "SET status = 'RETIRED' WHERE city_id = :id"
                    ),
                    {"id": CITY_MOSCOW.value},
                )
            hook_state["retired_mid_request"] = True
        return await real_fetch(self, request)

    monkeypatch.setattr(PostgresCityCatalogRepository, "get_by_id", observe_city)
    monkeypatch.setattr(PostgresListingSearch, "fetch", retire_before_fetch)
    retired_resp = await client.post(
        ROUTE,
        content=json.dumps({"city_id": str(CITY_MOSCOW.value)}),
        headers=_headers(tg_valid),
    )
    assert hook_state == {"catalog_active": True, "retired_mid_request": True}
    assert retired_resp.status_code == 400
    assert retired_resp.json()["error"]["code"] == "VALIDATION_ERROR"
    return retired_resp


def test_live_combined_filters_pagination_transitions_reauth_and_privacy(
    migrator: sa.Engine,
    database_settings: DatabaseSettings,
    redis_settings: RedisSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tg_valid, tg_stale, tg_unreg = _fresh_tg_id(), _fresh_tg_id(), _fresh_tg_id()
    _insert_user(migrator, user_id=UUID(int=9501), tg_id=tg_valid)
    _insert_user(
        migrator, user_id=UUID(int=9502), tg_id=tg_stale, terms_version="terms-v1"
    )
    free_row = _listing_row(
        9601,
        title="Ёлка 100%_\\набор",
        description=SECRET_DESC,
        price=RentalPrice(Decimal("0.00"), Currency.RUB, RentalPeriodUnit.DAY),
        city_id=CITY_MOSCOW,
        point=MOSCOW,
    )
    free_row["created_at"] = NOW + timedelta(seconds=20)
    free_row["updated_at"] = free_row["created_at"]
    paid_row = _listing_row(
        9602,
        title="Елка 100%_\\профи",
        description=SECRET_DESC,
        price=RentalPrice(Decimal("250.00"), Currency.RUB, RentalPeriodUnit.DAY),
        city_id=CITY_MOSCOW,
        point=NEAR_MOSCOW,
    )
    dup_city_row = _listing_row(
        9603,
        title="Объектив",
        description="Plain item",
        price=RentalPrice(Decimal("500.00"), Currency.RUB, RentalPeriodUnit.DAY),
        city_id=CITY_DUP_A,
        point=CROSS_BORDER,
    )
    dup_city_row["created_at"] = NOW + timedelta(seconds=10)
    dup_city_row["updated_at"] = dup_city_row["created_at"]
    hidden_row = _listing_row(
        9604,
        title="Ёлка скрытая",
        is_restricted=True,
        city_id=CITY_MOSCOW,
        point=MOSCOW,
    )
    _seed_listings(migrator, [free_row, paid_row, dup_city_row, hidden_row])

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
                    _http_settings(), engine, redis, search_access=_DenySearchAccess()
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    # Combined ё/Ё, literal %_\, active city, 0.00 price,
                    # radius and DISTANCE_ASC.
                    combo = await client.post(
                        ROUTE,
                        content=json.dumps(
                            {
                                "keyword": "елка 100%_\\",
                                "city_id": str(CITY_MOSCOW.value),
                                "price": {
                                    "currency": "RUB",
                                    "period_unit": "DAY",
                                    "min_amount": "0.00",
                                    "max_amount": "0.00",
                                },
                                "radius": {
                                    "latitude": "55.755800",
                                    "longitude": "37.617300",
                                    "radius_km": 5,
                                },
                                "sort": "DISTANCE_ASC",
                            }
                        ),
                        headers=_headers(tg_valid),
                    )
                    assert combo.status_code == 200
                    combo_body = combo.json()
                    assert [i["listing_id"] for i in combo_body["items"]] == [
                        str(UUID(int=9601))
                    ]
                    assert combo_body["items"][0]["price"]["amount"] == "0.00"
                    assert combo_body["items"][0]["distance_bucket_km"] == 1
                    assert combo_body["next_offset"] is None

                    retired_resp = await _assert_multipage_navigation_and_transitions(
                        migrator, client, tg_valid, monkeypatch
                    )

                    # Subsequent-page reauthorization denials (offset=1).
                    unreg = await client.post(
                        ROUTE,
                        content=json.dumps({"offset": 1}),
                        headers=_headers(tg_unreg),
                    )
                    assert unreg.status_code == 404
                    assert unreg.json()["error"]["code"] == "UNREGISTERED"

                    stale = await client.post(
                        ROUTE,
                        content=json.dumps({"offset": 1}),
                        headers=_headers(tg_stale),
                    )
                    assert stale.status_code == 403
                    assert stale.json()["error"]["code"] == "LEGAL_RECORDS_REQUIRED"

                    mismatch = await client.post(
                        ROUTE,
                        content=json.dumps(
                            {"offset": 1, "claimed_telegram_user_id": tg_valid + 1}
                        ),
                        headers=_headers(tg_valid),
                    )
                    assert mismatch.status_code == 403
                    assert mismatch.json()["error"]["code"] == "ACTOR_MISMATCH"

                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=denied_app),
                    base_url="http://test",
                ) as denied_client:
                    forbidden = await denied_client.post(
                        ROUTE,
                        content=json.dumps({"offset": 1}),
                        headers=_headers(tg_valid),
                    )
                    assert forbidden.status_code == 403
                    assert forbidden.json()["error"]["code"] == "FORBIDDEN"

                for secret in (
                    SECRET_DESC,
                    SECRET_PHONE,
                    SECRET_EMAIL,
                    "55.755800",
                    "37.617300",
                    GW_TOKEN,
                ):
                    assert secret not in combo.text
                    assert secret not in retired_resp.text
                    assert secret not in logs.getvalue()
                assert "distance_bucket_km" not in retired_resp.text
                assert "distance_bucket_km" not in logs.getvalue()
        finally:
            await engine.dispose()

    asyncio.run(exercise())
    _verify_dev_db_untouched(database_settings)


def test_live_persisted_super_moderator_obeys_uniform_http_quotas_with_zero_db_on_429(
    migrator: sa.Engine,
    database_settings: DatabaseSettings,
    redis_settings: RedisSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    super_tg_id = _fresh_tg_id()
    super_user_id = UUID(int=9701)
    _insert_user(migrator, user_id=super_user_id, tg_id=super_tg_id)
    _seed_listings(migrator, [_listing_row(9801, title="Super Mod Item")])

    async def exercise() -> None:
        engine = create_async_engine(
            database_settings.database_url, hide_parameters=True
        )
        pool_counts = _attach_pool_counters(engine)
        session_creations = 0

        try:
            sf = create_session_factory(engine)
            access = await SuperModeratorBootstrapService(
                lambda: PostgresIdentityUnitOfWork(sf),
                owner_telegram_user_id=TelegramUserId(super_tg_id),
            ).bootstrap()
            assert access.is_super_moderator is True

            with migrator.begin() as conn:
                row = conn.execute(
                    text(
                        "SELECT is_super_moderator "
                        "FROM marketplace.administrative_access "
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
                assert len(perms) == 7

            real_create_sf = create_session_factory

            def counted_sf(eng: AsyncEngine) -> async_sessionmaker[AsyncSession]:
                real_maker = real_create_sf(eng)

                def wrapper(*, autobegin: bool = True) -> AsyncSession:
                    nonlocal session_creations
                    session_creations += 1
                    return real_maker(autobegin=autobegin)

                return cast(async_sessionmaker[AsyncSession], wrapper)

            monkeypatch.setattr(http_app, "create_session_factory", counted_sf)

            async with _live_redis(redis_settings, super_tg_id) as redis:
                app = http_app._compose_runtime_app(_http_settings(), engine, redis)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    rad_body = json.dumps(
                        {
                            "radius": {
                                "latitude": "55.755800",
                                "longitude": "37.617300",
                                "radius_km": 5,
                            }
                        }
                    )
                    for _ in range(5):
                        assert (
                            await client.post(
                                ROUTE, content=rad_body, headers=_headers(super_tg_id)
                            )
                        ).status_code == 200
                    s_before, c_before = session_creations, pool_counts["checkout"]
                    rad_429 = await client.post(
                        ROUTE, content=rad_body, headers=_headers(super_tg_id)
                    )
                    assert rad_429.status_code == 429
                    assert 1 <= int(rad_429.headers["Retry-After"]) <= 60
                    assert session_creations == s_before
                    assert pool_counts["checkout"] == c_before

                    for _ in range(30):
                        assert (
                            await client.post(
                                ROUTE, content=b"{}", headers=_headers(super_tg_id)
                            )
                        ).status_code == 200
                    s_before, c_before = session_creations, pool_counts["checkout"]
                    plain_429 = await client.post(
                        ROUTE, content=b"{}", headers=_headers(super_tg_id)
                    )
                    assert plain_429.status_code == 429
                    assert 1 <= int(plain_429.headers["Retry-After"]) <= 60
                    assert session_creations == s_before
                    assert pool_counts["checkout"] == c_before
        finally:
            await engine.dispose()

    asyncio.run(exercise())
