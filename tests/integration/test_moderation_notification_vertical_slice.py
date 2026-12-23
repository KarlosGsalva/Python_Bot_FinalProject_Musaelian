"""Live cross-service moderation-notification vertical slice (NTF-16, AC-02/AC-09)."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import aio_pika
import aiormq
import httpx
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from sqlalchemy import create_engine, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from yarl import URL

from marketplace.db.engine import create_database_engine, create_session_factory
from marketplace.db.settings import DatabaseSettings, migration_url_from_env
from marketplace.http import logging as mp_logging
from marketplace.http import runtime as mp_runtime
from marketplace.http.app import create_app
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.bootstrap import SuperModeratorBootstrapService
from marketplace.identity.application.rate_limits import PreventiveRateLimitService
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.rate_limits import RateLimitDecision
from marketplace.identity.domain.values import (
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.identity.infrastructure.uow import PostgresIdentityUnitOfWork
from marketplace.listings.application.moderation import ListingModerationService
from marketplace.listings.application.reads import ListingReadService
from marketplace.listings.domain import moderation as listing_moderation
from marketplace.listings.domain import values as listing_values
from marketplace.listings.infrastructure.moderation_repository import (
    PostgresModerationUnitOfWork,
)
from marketplace.listings.infrastructure.read_repository import (
    PostgresListingReadUnitOfWork,
)
from marketplace.listings.infrastructure.uow import PostgresListingDraftUnitOfWork
from marketplace.outbox.application import OutboxRelayPolicy
from marketplace.outbox.infrastructure.rabbitmq_envelope import (
    MARKETPLACE_EVENTS_EXCHANGE,
)
from marketplace.outbox.infrastructure.rabbitmq_publisher import (
    RabbitMQOutboxPublisher,
)
from marketplace.outbox.infrastructure.relay import OutboxRelayRunner
from marketplace.outbox.infrastructure.uow import PostgresOutboxUnitOfWork
from marketplace.rabbitmq.settings import MarketplaceRabbitMQSettings
from notification import logging as ntf_logging
from notification.db.engine import (
    create_notification_database_engine,
    create_notification_session_factory,
)
from notification.db.settings import (
    LIBPQ_ENV_VARS,
    NotificationDatabaseSettings,
    notification_migration_url_from_env,
)
from notification.delivery.application.worker_outcomes import WorkerOutcomeKind as Kind
from notification.delivery.infrastructure.consumer_types import ConsumeOutcome
from notification.delivery.infrastructure.tables import delivery_attempts, delivery_jobs
from notification.delivery.infrastructure.telegram_pacing import LocalTelegramPacer
from notification.rabbitmq.protocols import ConnectFn
from notification.rabbitmq.settings import (
    NOTIFICATION_LISTING_MODERATION_QUEUE,
    NotificationRabbitMQSettings,
)
from notification.runtime import (
    NotificationDeliveryRuntime,
    NotificationRuntimeSettings,
)

pytestmark = [pytest.mark.postgres, pytest.mark.rabbitmq]

_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
_GW_TOKEN = "slice-gateway-secret-token-001"
_NTF_TOKEN = "slice-notification-secret-token-002"
_BOT_TOKEN = "987654321:SliceBotSecretTokenValue-123456-"
_OWNER_TG_ID = 777_001_001
_MOD_TG_ID = 777_002_002
_ROOT_DIR = Path(__file__).resolve().parents[2]
_RMQ_CONTAINER_VAR = "NOTIFICATION_TEST_RABBITMQ_CONTAINER"
_REQ_ENV = (
    "MARKETPLACE_TEST_DATABASE_URL",
    "MARKETPLACE_TEST_MIGRATION_DATABASE_URL",
    "NOTIFICATION_TEST_DATABASE_URL",
    "NOTIFICATION_TEST_MIGRATION_DATABASE_URL",
    "MARKETPLACE_TEST_RABBITMQ_URL",
    "NOTIFICATION_TEST_RABBITMQ_URL",
    _RMQ_CONTAINER_VAR,
)
_CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


@dataclass(frozen=True, slots=True)
class _SliceConfig:
    mp_db: DatabaseSettings
    mp_mig_url: str = field(repr=False)
    ntf_db: NotificationDatabaseSettings
    ntf_mig_url: str = field(repr=False)
    mp_rmq: MarketplaceRabbitMQSettings
    ntf_rmq: NotificationRabbitMQSettings
    rmq_container: str


class _AllowAllRateLimits:
    async def consume(
        self, *, key: str, max_requests: int, window_seconds: int
    ) -> RateLimitDecision:
        return RateLimitDecision(
            allowed=True,
            limit=max_requests,
            remaining=max_requests - 1,
            retry_after_seconds=0,
        )


def _check_loopback_db(url_str: str, *, db: str, role: str) -> tuple[str, int]:
    parsed = make_url(url_str)
    if (
        parsed.host not in _LOOPBACK
        or parsed.port is None
        or parsed.database != db
        or parsed.username != role
        or parsed.query
    ):
        pytest.fail(
            f"Expected loopback {db} test database with explicit port and role {role}"
        )
    return str(parsed.host), parsed.port


def _check_loopback_rmq(url_str: str, *, role: str) -> tuple[str, int]:
    parsed = URL(url_str)
    if (
        parsed.host not in _LOOPBACK
        or parsed.explicit_port is None
        or parsed.user != role
        or parsed.path != "/marketplace_test"
    ):
        pytest.fail(
            f"Expected loopback /marketplace_test RabbitMQ URL with explicit port and role {role}"
        )
    return str(parsed.host), parsed.explicit_port


def _load_slice_config(monkeypatch: pytest.MonkeyPatch) -> _SliceConfig:
    for var in LIBPQ_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    present = [var for var in _REQ_ENV if var in os.environ]
    if not present:
        pytest.skip(
            "All six Marketplace/Notification PostgreSQL/RabbitMQ test URLs and "
            "NOTIFICATION_TEST_RABBITMQ_CONTAINER required"
        )
    if len(present) != len(_REQ_ENV):
        missing = [var for var in _REQ_ENV if var not in os.environ]
        pytest.fail(
            "Partially configured vertical-slice environment; missing: "
            + ", ".join(missing)
        )
    try:
        mp_db = DatabaseSettings.from_env(
            {"MARKETPLACE_DATABASE_URL": os.environ["MARKETPLACE_TEST_DATABASE_URL"]}
        )
        mp_mig = migration_url_from_env(
            {
                "MARKETPLACE_MIGRATION_DATABASE_URL": os.environ[
                    "MARKETPLACE_TEST_MIGRATION_DATABASE_URL"
                ]
            }
        )
        ntf_db = NotificationDatabaseSettings.from_env(
            {"NOTIFICATION_DATABASE_URL": os.environ["NOTIFICATION_TEST_DATABASE_URL"]}
        )
        ntf_mig = notification_migration_url_from_env(
            {
                "NOTIFICATION_MIGRATION_DATABASE_URL": os.environ[
                    "NOTIFICATION_TEST_MIGRATION_DATABASE_URL"
                ]
            }
        )
        mp_rmq = MarketplaceRabbitMQSettings.from_env(
            {"MARKETPLACE_RABBITMQ_URL": os.environ["MARKETPLACE_TEST_RABBITMQ_URL"]}
        )
        ntf_rmq = NotificationRabbitMQSettings.from_env(
            {"NOTIFICATION_RABBITMQ_URL": os.environ["NOTIFICATION_TEST_RABBITMQ_URL"]}
        )
    except ValueError as exc:
        pytest.fail(f"Invalid vertical-slice test configuration: {exc}")
    mp_hp = _check_loopback_db(
        mp_db.database_url, db="marketplace_test", role="marketplace_app"
    )
    if (
        _check_loopback_db(mp_mig, db="marketplace_test", role="marketplace_migrator")
        != mp_hp
    ):
        pytest.fail(
            "Marketplace runtime and migration test URLs must target the same host/port"
        )
    ntf_hp = _check_loopback_db(
        ntf_db.database_url, db="notification_test", role="notification_app"
    )
    if (
        _check_loopback_db(
            ntf_mig, db="notification_test", role="notification_migrator"
        )
        != ntf_hp
    ):
        pytest.fail(
            "Notification runtime and migration test URLs must target the same host/port"
        )
    mp_rmq_hp = _check_loopback_rmq(
        mp_rmq.rabbitmq_url, role="marketplace_test_publisher"
    )
    ntf_rmq_hp = _check_loopback_rmq(
        ntf_rmq.rabbitmq_url, role="notification_test_consumer"
    )
    if mp_rmq_hp != ntf_rmq_hp:
        pytest.fail(
            "Marketplace and Notification RabbitMQ test URLs must target the same host/port"
        )
    rmq_container = os.environ[_RMQ_CONTAINER_VAR]
    if not _CONTAINER_NAME_RE.fullmatch(rmq_container):
        pytest.fail(f"Invalid {_RMQ_CONTAINER_VAR} container identifier")
    monkeypatch.setenv("MARKETPLACE_MIGRATION_DATABASE_URL", mp_mig)
    monkeypatch.setenv("NOTIFICATION_MIGRATION_DATABASE_URL", ntf_mig)
    return _SliceConfig(
        mp_db, mp_mig, ntf_db, ntf_mig, mp_rmq, ntf_rmq, rmq_container=rmq_container
    )


def _migrate_and_reset(cfg: _SliceConfig) -> None:
    command.upgrade(Config(str(_ROOT_DIR / "services/marketplace/alembic.ini")), "head")
    command.upgrade(
        Config(str(_ROOT_DIR / "services/notification/alembic.ini")), "head"
    )
    mp_eng = create_engine(cfg.mp_mig_url, hide_parameters=True)
    ntf_eng = create_engine(cfg.ntf_mig_url, hide_parameters=True)
    try:
        with mp_eng.begin() as conn:
            conn.execute(
                sa.text(
                    "TRUNCATE TABLE marketplace.outbox_events, "
                    "marketplace.listing_moderation_decisions, "
                    "marketplace.listing_submissions, "
                    "marketplace.listings, "
                    "marketplace.city_catalog, "
                    "marketplace.administrative_access, "
                    "marketplace.users CASCADE"
                )
            )
            now_ts = datetime.now(UTC)
            conn.execute(
                sa.text(
                    "INSERT INTO marketplace.city_catalog "
                    "(city_id, country_code, name_ru, region_name, status, created_at, updated_at) "
                    "VALUES (:cid, 'RU', 'Москва', 'Москва', 'ACTIVE', :now, :now)"
                ),
                {
                    "cid": UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"),
                    "now": now_ts,
                },
            )
        with ntf_eng.begin() as conn:
            conn.execute(sa.text("TRUNCATE TABLE notification.delivery_jobs CASCADE"))
    finally:
        mp_eng.dispose()
        ntf_eng.dispose()


async def _drain_queue(consumer_url: str) -> int:
    conn = await asyncio.wait_for(aio_pika.connect(consumer_url, timeout=5.0), 5.0)
    drained = 0
    try:
        ch = await asyncio.wait_for(conn.channel(), 5.0)
        queue = await asyncio.wait_for(
            ch.get_queue(NOTIFICATION_LISTING_MODERATION_QUEUE, ensure=True), 5.0
        )
        while True:
            msg = await asyncio.wait_for(queue.get(fail=False, no_ack=False), 5.0)
            if msg is None:
                break
            await msg.ack()
            drained += 1
    finally:
        await asyncio.wait_for(conn.close(), 5.0)
    return drained


def _gw_headers(tg_id: int, corr: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {_GW_TOKEN}",
        "X-Actor-Telegram-User-Id": str(tg_id),
        "X-Correlation-Id": corr,
    }


def _build_marketplace_app(mp_engine: AsyncEngine) -> FastAPI:
    sessions = create_session_factory(mp_engine)
    id_uow = partial(PostgresIdentityUnitOfWork, sessions)
    rl = PreventiveRateLimitService(_AllowAllRateLimits())
    settings = MarketplaceHttpSettings.from_env(
        {
            "MARKETPLACE_GATEWAY_SERVICE_TOKEN": _GW_TOKEN,
            "MARKETPLACE_NOTIFICATION_SERVICE_TOKEN": _NTF_TOKEN,
            "MARKETPLACE_REQUIRED_TERMS_VERSION": "terms-v1",
            "MARKETPLACE_REQUIRED_PRIVACY_NOTICE_VERSION": "privacy-v1",
        }
    )
    return create_app(
        settings=settings,
        identity_service=IdentityService(
            id_uow,
            user_id_factory=lambda: UserId(uuid4()),
            clock=lambda: datetime.now(UTC),
            rate_limiter=rl,
        ),
        uow_factory=id_uow,
        readiness_check=lambda: asyncio.sleep(0),
        listing_uow_factory=partial(PostgresListingDraftUnitOfWork, sessions),
        submission_service=mp_runtime.runtime_submission_service(sessions, rl),
        moderation_service=mp_runtime.runtime_moderation_service(sessions),
        lifecycle_service=mp_runtime.runtime_lifecycle_service(sessions),
        listing_read_service=ListingReadService(
            partial(PostgresListingReadUnitOfWork, sessions)
        ),
        revalidation_service=mp_runtime.runtime_revalidation_service(sessions),
    )


def _fast_pacer() -> LocalTelegramPacer:
    mono = [0.0]

    async def fake_sleep(delay: float) -> None:
        mono[0] += delay

    return LocalTelegramPacer(
        max_messages_per_second=20.0,
        per_chat_min_interval_seconds=0.0,
        monotonic_clock=lambda: mono[0],
        sleep=fake_sleep,
    )


def _ntf_runtime(
    cfg: _SliceConfig,
    *,
    app: FastAPI,
    tg_handler: Callable[[httpx.Request], httpx.Response],
    clock: Callable[[], datetime],
    service_token: str = _NTF_TOKEN,
    reval_transport: httpx.AsyncBaseTransport | None = None,
    rabbitmq_connect_fn: ConnectFn = aio_pika.connect,
    worker_id: str = "slice-worker",
) -> NotificationDeliveryRuntime:
    settings = NotificationRuntimeSettings.from_env(
        {
            "NOTIFICATION_DATABASE_URL": cfg.ntf_db.database_url,
            "NOTIFICATION_RABBITMQ_URL": cfg.ntf_rmq.rabbitmq_url,
            "NOTIFICATION_MARKETPLACE_BASE_URL": "http://127.0.0.1:8000",
            "NOTIFICATION_MARKETPLACE_SERVICE_TOKEN": service_token,
            "TELEGRAM_BOT_TOKEN": _BOT_TOKEN,
            "NOTIFICATION_TELEGRAM_API_BASE_URL": "http://127.0.0.1:8081",
        },
        worker_id=worker_id,
    )
    return NotificationDeliveryRuntime(
        settings,
        clock=clock,
        pacer=_fast_pacer(),
        revalidation_transport=reval_transport or httpx.ASGITransport(app=app),
        telegram_transport=httpx.MockTransport(tg_handler),
        rabbitmq_connect_fn=rabbitmq_connect_fn,
    )


async def _seed_actors_and_submit(
    client: httpx.AsyncClient,
    mp_engine: AsyncEngine,
    *,
    title: str = "Перфоратор Bosch GBH 2-26",
    corr: str = "corr-seed",
) -> tuple[str, str]:
    sessions = create_session_factory(mp_engine)
    for tg_id, name in ((_OWNER_TG_ID, "Owner User"), (_MOD_TG_ID, "Mod User")):
        r = await client.post(
            "/api/v1/identity/register",
            headers=_gw_headers(tg_id, corr),
            json={
                "display_name": name,
                "accepted_terms_version": "terms-v1",
                "acknowledged_privacy_notice_version": "privacy-v1",
            },
        )
        assert r.status_code in (201, 409)
    bootstrap = SuperModeratorBootstrapService(
        partial(PostgresIdentityUnitOfWork, sessions),
        owner_telegram_user_id=TelegramUserId(_MOD_TG_ID),
    )
    await bootstrap.bootstrap()
    city_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    draft_r = await client.post(
        "/api/v1/listings/drafts",
        headers=_gw_headers(_OWNER_TG_ID, corr),
        json={
            "title": title,
            "description": "Надёжный перфоратор в кейсе",
            "rental_terms": "Залог 3000 руб, возврат чистым",
            "category": "TOOLS",
            "price": {"amount": "1500.00", "currency": "RUB", "period_unit": "DAY"},
            "location": {"city_id": city_id},
            "contact_preferences": {"mode": "IN_BOT_ONLY"},
            "photos": ["photo-1"],
        },
    )
    assert draft_r.status_code == 201, draft_r.text
    listing_id = draft_r.json()["listing_id"]
    sub_r = await client.post(
        f"/api/v1/listings/{listing_id}/submissions",
        headers=_gw_headers(_OWNER_TG_ID, corr),
        json={},
    )
    assert sub_r.status_code == 201, sub_r.text
    return listing_id, sub_r.json()["submission"]["submission_id"]


async def _relay_all(
    cfg: _SliceConfig, mp_engine: AsyncEngine, clock: Callable[[], datetime]
) -> int:
    sessions = create_session_factory(mp_engine)
    async with RabbitMQOutboxPublisher(cfg.mp_rmq) as pub:
        relay = OutboxRelayRunner(
            uow_factory=partial(PostgresOutboxUnitOfWork, sessions),
            publisher=pub,
            worker_id="slice-relay",
            policy=OutboxRelayPolicy(),
            clock=clock,
        )
        batch = await relay.relay_once()
        return batch.published


async def _fresh_ntf_state(
    cfg: _SliceConfig,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    eng = create_notification_database_engine(cfg.ntf_db)
    try:
        sessions = create_notification_session_factory(eng)
        async with sessions() as s:
            j_rows = [
                dict(r) for r in (await s.execute(sa.select(delivery_jobs))).mappings()
            ]
            a_rows = [
                dict(r)
                for r in (await s.execute(sa.select(delivery_attempts))).mappings()
            ]
            return j_rows, a_rows
    finally:
        await eng.dispose()


async def _fresh_mp_outbox(cfg: _SliceConfig) -> list[dict[str, Any]]:
    eng = create_database_engine(cfg.mp_db)
    try:
        sessions = create_session_factory(eng)
        async with sessions() as s:
            rows = (
                await s.execute(
                    sa.text(
                        "SELECT event_id, event_type, status, correlation_id, "
                        "publish_attempts, last_error_code FROM marketplace.outbox_events "
                        "ORDER BY created_at"
                    )
                )
            ).mappings()
            return [dict(r) for r in rows]
    finally:
        await eng.dispose()


def _tg_ok(mid: int = 70001) -> httpx.Response:
    return httpx.Response(
        200,
        headers={"content-type": "application/json"},
        json={"ok": True, "result": {"message_id": mid}},
    )


def _tg_err(
    status: int, desc: str, *, retry_after: int | None = None
) -> httpx.Response:
    payload: dict[str, object] = {
        "ok": False,
        "error_code": status,
        "description": desc,
    }
    if retry_after is not None:
        payload["parameters"] = {"retry_after": retry_after}
    return httpx.Response(
        status, headers={"content-type": "application/json"}, json=payload
    )


@pytest.fixture
def slice_cfg(monkeypatch: pytest.MonkeyPatch) -> _SliceConfig:
    cfg = _load_slice_config(monkeypatch)
    _migrate_and_reset(cfg)
    asyncio.run(_drain_queue(cfg.ntf_rmq.rabbitmq_url))
    return cfg


async def _fresh_mp_moderation_state(
    cfg: _SliceConfig,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    eng = create_database_engine(cfg.mp_db)
    try:
        sessions = create_session_factory(eng)
        async with sessions() as s:
            listings = [
                dict(r)
                for r in (
                    await s.execute(
                        sa.text(
                            "SELECT listing_id, title, status FROM marketplace.listings "
                            "ORDER BY created_at"
                        )
                    )
                ).mappings()
            ]
            subs = [
                dict(r)
                for r in (
                    await s.execute(
                        sa.text(
                            "SELECT submission_id, listing_id, status "
                            "FROM marketplace.listing_submissions ORDER BY submitted_at"
                        )
                    )
                ).mappings()
            ]
            decs = [
                dict(r)
                for r in (
                    await s.execute(
                        sa.text(
                            "SELECT decision_id, listing_id, submission_id, outcome, "
                            "reason_code, reason_text "
                            "FROM marketplace.listing_moderation_decisions "
                            "ORDER BY decided_at"
                        )
                    )
                ).mappings()
            ]
            return listings, subs, decs
    finally:
        await eng.dispose()


async def _fresh_ntf_tables(cfg: _SliceConfig) -> set[str]:
    eng = create_notification_database_engine(cfg.ntf_db)
    try:
        sessions = create_notification_session_factory(eng)
        async with sessions() as s:
            rows = await s.execute(
                sa.text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'notification'"
                )
            )
            return {str(r[0]) for r in rows}
    finally:
        await eng.dispose()


class _RecordingASGI(httpx.AsyncBaseTransport):
    def __init__(self, app: FastAPI) -> None:
        self._inner = httpx.ASGITransport(app=app)
        self.calls: list[tuple[str, str]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


class _SpyChannel:
    def __init__(
        self,
        inner: aio_pika.abc.AbstractChannel,
        passive_lookups: list[tuple[str, bool]],
        forbidden_ops: list[str],
    ) -> None:
        self._inner = inner
        self._passive = passive_lookups
        self._forbidden = forbidden_ops

    @property
    def is_closed(self) -> bool:
        return bool(self._inner.is_closed)

    async def get_queue(
        self, name: str, *, ensure: bool = True
    ) -> aio_pika.abc.AbstractQueue:
        self._passive.append((name, ensure))
        return await self._inner.get_queue(name, ensure=ensure)

    async def declare_queue(self, name: str) -> object:
        self._forbidden.append(f"declare_queue:{name}")
        raise AssertionError("Active queue declaration is forbidden")

    async def declare_exchange(self, name: str) -> object:
        self._forbidden.append(f"declare_exchange:{name}")
        raise AssertionError("Active exchange declaration is forbidden")

    async def get_exchange(self, name: str) -> object:
        self._forbidden.append(f"get_exchange:{name}")
        raise AssertionError("Exchange lookup/publication is forbidden")

    @property
    def default_exchange(self) -> object:
        self._forbidden.append("default_exchange")
        raise AssertionError("Default exchange publication is forbidden")

    async def close(self) -> None:
        await self._inner.close()


class _SpyConnection:
    def __init__(
        self,
        inner: aio_pika.abc.AbstractConnection,
        passive_lookups: list[tuple[str, bool]],
        forbidden_ops: list[str],
    ) -> None:
        self._inner = inner
        self._passive = passive_lookups
        self._forbidden = forbidden_ops

    @property
    def is_closed(self) -> bool:
        return bool(self._inner.is_closed)

    async def channel(self, *, publisher_confirms: bool = True) -> _SpyChannel:
        ch = await self._inner.channel(publisher_confirms=publisher_confirms)
        return _SpyChannel(ch, self._passive, self._forbidden)

    async def close(self) -> None:
        await self._inner.close()


def _rabbitmqctl_lines(container: str, *args: str) -> list[str]:
    proc = subprocess.run(
        ["docker", "exec", container, "rabbitmqctl", "-q", "--no-table-headers", *args],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return [ln for ln in proc.stdout.splitlines() if ln.strip()]


def _assert_forward_only_broker_topology(cfg: _SliceConfig) -> None:
    queues = {
        tuple(ln.split("\t"))
        for ln in _rabbitmqctl_lines(
            cfg.rmq_container,
            "list_queues",
            "-p",
            "marketplace_test",
            "name",
            "messages",
        )
    }
    assert queues == {(NOTIFICATION_LISTING_MODERATION_QUEUE, "0")}
    exchanges = {
        ln.split("\t")[0]
        for ln in _rabbitmqctl_lines(
            cfg.rmq_container, "list_exchanges", "-p", "marketplace_test", "name"
        )
        if ln.split("\t")[0] and not ln.split("\t")[0].startswith("amq.")
    }
    assert exchanges == {MARKETPLACE_EVENTS_EXCHANGE}
    bindings = {
        (parts[0], parts[2], parts[4])
        for ln in _rabbitmqctl_lines(
            cfg.rmq_container, "list_bindings", "-p", "marketplace_test"
        )
        if (parts := ln.split("\t"))[0]
    }
    assert bindings == {
        (
            MARKETPLACE_EVENTS_EXCHANGE,
            NOTIFICATION_LISTING_MODERATION_QUEUE,
            "listing.moderation.approved.v1",
        ),
        (
            MARKETPLACE_EVENTS_EXCHANGE,
            NOTIFICATION_LISTING_MODERATION_QUEUE,
            "listing.moderation.rejected.v1",
        ),
    }


async def _assert_consumer_permission_boundary(cfg: _SliceConfig) -> None:
    """Confirm least-privilege consumer gets specific 403 ACCESS_REFUSED on other queues."""
    conn = await asyncio.wait_for(
        aio_pika.connect(cfg.ntf_rmq.rabbitmq_url, timeout=5.0), 5.0
    )
    try:
        ch = await asyncio.wait_for(conn.channel(), 5.0)
        with pytest.raises(aiormq.exceptions.ChannelAccessRefused):
            await asyncio.wait_for(
                ch.get_queue("notification.delivery.outcome.v1", ensure=True), 5.0
            )
    finally:
        await asyncio.wait_for(conn.close(), 5.0)


def test_f10_slice_config_validation_and_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = {
        "MARKETPLACE_TEST_DATABASE_URL": "postgresql+psycopg://marketplace_app:mpAppSecret1@127.0.0.1:5432/marketplace_test",
        "MARKETPLACE_TEST_MIGRATION_DATABASE_URL": "postgresql+psycopg://marketplace_migrator:mpMigSecret2@127.0.0.1:5432/marketplace_test",
        "NOTIFICATION_TEST_DATABASE_URL": "postgresql+psycopg://notification_app:ntfAppSecret3@127.0.0.1:5433/notification_test",
        "NOTIFICATION_TEST_MIGRATION_DATABASE_URL": "postgresql+psycopg://notification_migrator:ntfMigSecret4@127.0.0.1:5433/notification_test",
        "MARKETPLACE_TEST_RABBITMQ_URL": "amqp://marketplace_test_publisher:mpRmqSecret5@127.0.0.1:5672/marketplace_test",
        "NOTIFICATION_TEST_RABBITMQ_URL": "amqp://notification_test_consumer:ntfRmqSecret6@127.0.0.1:5672/marketplace_test",
        _RMQ_CONTAINER_VAR: "ntf16-rmq-test-1",
    }
    for k in _REQ_ENV:
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(pytest.skip.Exception):
        _load_slice_config(monkeypatch)

    # Partial environment (including missing NOTIFICATION_TEST_RABBITMQ_CONTAINER) must fail, not skip
    for k, val in base.items():
        if k != _RMQ_CONTAINER_VAR:
            monkeypatch.setenv(k, val)
    with pytest.raises(pytest.fail.Exception):
        _load_slice_config(monkeypatch)

    for k, val in base.items():
        monkeypatch.setenv(k, val)
    cfg = _load_slice_config(monkeypatch)
    rendered = repr(cfg)
    for secret in (
        "mpAppSecret1",
        "mpMigSecret2",
        "ntfAppSecret3",
        "ntfMigSecret4",
        "mpRmqSecret5",
        "ntfRmqSecret6",
    ):
        assert secret not in rendered

    bad_overrides = [
        {
            "NOTIFICATION_TEST_RABBITMQ_URL": "amqp://notification_test_consumer:ntfRmqSecret6@127.0.0.1:5673/marketplace_test"
        },
        {
            "MARKETPLACE_TEST_RABBITMQ_URL": "amqp://marketplace_test_publisher:mpRmqSecret5@127.0.0.1/marketplace_test"
        },
        {
            "NOTIFICATION_TEST_RABBITMQ_URL": "amqp://notification_test_consumer:bad%ZZpw@127.0.0.1:5672/marketplace_test"
        },
        {
            "MARKETPLACE_TEST_DATABASE_URL": "postgresql+psycopg://marketplace_app:mpAppSecret1@127.0.0.1/marketplace_test"
        },
        {
            "NOTIFICATION_TEST_MIGRATION_DATABASE_URL": "postgresql+psycopg://notification_migrator:ntfMigSecret4@127.0.0.1:5434/notification_test"
        },
    ]
    for override in bad_overrides:
        for k, val in {**base, **override}.items():
            monkeypatch.setenv(k, val)
        with pytest.raises(pytest.fail.Exception):
            _load_slice_config(monkeypatch)
    for k, val in base.items():
        monkeypatch.setenv(k, val)
    monkeypatch.setenv(_RMQ_CONTAINER_VAR, "bad container;id")
    with pytest.raises(pytest.fail.Exception):
        _load_slice_config(monkeypatch)


def test_committed_rejection_happy_path_trace_sanitization_and_no_return_events(
    slice_cfg: _SliceConfig,
) -> None:
    mp_stream, ntf_stream = io.StringIO(), io.StringIO()
    mp_logging.configure_http_logging(level=logging.INFO, stream=mp_stream)
    ntf_logging.configure_notification_logging(level=logging.INFO, stream=ntf_stream)
    corr = "corr-ntf16-reject-01"
    tg_calls: list[dict[str, Any]] = []
    now = [datetime.now(UTC)]
    captured: dict[str, str] = {}

    def fake_tg(req: httpx.Request) -> httpx.Response:
        tg_calls.append(json.loads(req.content.decode("utf-8")))
        return _tg_ok(991001)

    async def run() -> None:
        mp_eng = create_database_engine(slice_cfg.mp_db)
        try:
            app = _build_marketplace_app(mp_eng)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000"
            ) as gw:
                _, sub_id = await _seed_actors_and_submit(
                    gw, mp_eng, title="Болгарка Makita 9558", corr="corr-setup"
                )
                captured["sub_id"] = sub_id
                rej = await gw.post(
                    f"/api/v1/moderation/listings/submissions/{sub_id}/reject",
                    headers=_gw_headers(_MOD_TG_ID, corr),
                    json={
                        "reason_code": "INCOMPLETE_OR_UNCLEAR",
                        "reason_text": "Добавьте реальное фото комплектации",
                        "internal_note": "PRIVATE_MODERATOR_INTERNAL_NOTE_XYZ",
                    },
                )
                assert rej.status_code == 200, rej.text
            now[0] = datetime.now(UTC) + timedelta(seconds=1)
            assert await _relay_all(slice_cfg, mp_eng, lambda: now[0]) == 1
            reval_spy = _RecordingASGI(app)
            passive_lookups: list[tuple[str, bool]] = []
            forbidden_amqp: list[str] = []

            async def spy_connect(url: str, *, timeout: float) -> _SpyConnection:
                real = await aio_pika.connect(url, timeout=timeout)
                return _SpyConnection(real, passive_lookups, forbidden_amqp)

            async with _ntf_runtime(
                slice_cfg,
                app=app,
                tg_handler=fake_tg,
                clock=lambda: now[0],
                reval_transport=reval_spy,
                rabbitmq_connect_fn=spy_connect,
            ) as rt:
                consumed = await rt.consume_once()
                assert consumed.outcome is ConsumeOutcome.ACCEPTED
                results = await rt.run_delivery_batch()
                assert len(results) == 1 and results[0].kind is Kind.ACKNOWLEDGED
        finally:
            await mp_eng.dispose()

        # Direct zero-publication and passive-lookup assertions at runtime boundaries
        assert passive_lookups == [(NOTIFICATION_LISTING_MODERATION_QUEUE, True)]
        assert forbidden_amqp == []
        assert reval_spy.calls == [
            ("POST", "/api/v1/internal/notifications/revalidate")
        ]

        # Fresh DB session checks on both services
        mp_outbox = await _fresh_mp_outbox(slice_cfg)
        assert len(mp_outbox) == 1
        assert mp_outbox[0]["status"] == "PUBLISHED"
        assert mp_outbox[0]["event_type"] == "listing.moderation.rejected.v1"
        assert mp_outbox[0]["correlation_id"] == corr
        captured["event_id"] = str(mp_outbox[0]["event_id"])
        jobs, attempts = await _fresh_ntf_state(slice_cfg)
        assert len(jobs) == 1 and jobs[0]["status"] == "ACKNOWLEDGED"
        assert jobs[0]["source_event_type"] == "listing.moderation.rejected.v1"
        assert jobs[0]["correlation_id"] == corr
        captured["job_id"] = str(jobs[0]["job_id"])
        assert len(attempts) == 1 and attempts[0]["telegram_message_id"] == 991001
        # Direct forward-only boundary verification on DB schema, least-privilege broker ACL, and topology
        assert await _fresh_ntf_tables(slice_cfg) == {
            "delivery_jobs",
            "delivery_attempts",
        }
        await _assert_consumer_permission_boundary(slice_cfg)
        _assert_forward_only_broker_topology(slice_cfg)
        assert await _drain_queue(slice_cfg.ntf_rmq.rabbitmq_url) == 0

    asyncio.run(run())
    assert len(tg_calls) == 1
    assert tg_calls[0]["chat_id"] == _OWNER_TG_ID
    assert "Болгарка Makita 9558" in tg_calls[0]["text"]
    assert "Добавьте реальное фото комплектации" in tg_calls[0]["text"]
    assert "PRIVATE_MODERATOR_INTERNAL_NOTE_XYZ" not in tg_calls[0]["text"]

    # End-to-end per-boundary correlated trace across Marketplace HTTP, relay, revalidation, Notification
    mp_logs, ntf_logs = mp_stream.getvalue(), ntf_stream.getvalue()
    mp_lines, ntf_lines = mp_logs.splitlines(), ntf_logs.splitlines()
    event_id, job_id = captured["event_id"], captured["job_id"]
    assert any(
        f"correlation_id={corr}" in ln
        and "route=/api/v1/moderation/listings/submissions/{submission_id}/reject" in ln
        and "status_code=200" in ln
        for ln in mp_lines
    )
    assert any(
        f"correlation_id={corr}" in ln
        and "marketplace.outbox.relay" in ln
        and f"event_id={event_id}" in ln
        and "outcome=published" in ln
        for ln in mp_lines
    )
    assert any(
        f"correlation_id={corr}" in ln
        and "route=/api/v1/internal/notifications/revalidate" in ln
        and "status_code=200" in ln
        for ln in mp_lines
    )
    assert any(
        f"correlation_id={corr}" in ln
        and "notification.delivery.logical_accepted" in ln
        and f"event_id={event_id}" in ln
        and f"job_id={job_id}" in ln
        for ln in ntf_lines
    )
    assert any(
        f"correlation_id={corr}" in ln
        and "notification.delivery.telegram_attempt_started" in ln
        and f"job_id={job_id}" in ln
        for ln in ntf_lines
    )
    assert any(
        f"correlation_id={corr}" in ln
        and "notification.delivery.telegram_acknowledged" in ln
        and f"job_id={job_id}" in ln
        and "outcome=acknowledged" in ln
        for ln in ntf_lines
    )
    assert "notification.delivery.outcome.v1" not in mp_logs + ntf_logs
    for forbidden in (
        _BOT_TOKEN,
        _NTF_TOKEN,
        _GW_TOKEN,
        str(_OWNER_TG_ID),
        "Болгарка Makita 9558",
        "Добавьте реальное фото комплектации",
        "PRIVATE_MODERATOR_INTERNAL_NOTE_XYZ",
    ):
        assert forbidden not in mp_logs
        assert forbidden not in ntf_logs


def test_approval_public_eligibility_suppression_and_mandatory_rejection_p1(
    slice_cfg: _SliceConfig,
) -> None:
    now = [datetime.now(UTC)]
    sent_texts: list[str] = []

    def fake_tg(req: httpx.Request) -> httpx.Response:
        sent_texts.append(json.loads(req.content.decode("utf-8"))["text"])
        return _tg_ok(8000 + len(sent_texts))

    async def run() -> None:
        mp_eng = create_database_engine(slice_cfg.mp_db)
        try:
            app = _build_marketplace_app(mp_eng)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000"
            ) as gw:
                # A. Publicly eligible approval
                _, sub_pub = await _seed_actors_and_submit(
                    gw, mp_eng, title="Шуруповёрт 1"
                )
                assert (
                    await gw.post(
                        f"/api/v1/moderation/listings/submissions/{sub_pub}/approve",
                        headers=_gw_headers(_MOD_TG_ID, "corr-app-pub"),
                        json={},
                    )
                ).status_code == 200
                # B. Restricted approval -> not publicly eligible wording
                lid_res, sub_res = await _seed_actors_and_submit(
                    gw, mp_eng, title="Шуруповёрт 2"
                )
                assert (
                    await gw.post(
                        f"/api/v1/moderation/listings/submissions/{sub_res}/approve",
                        headers=_gw_headers(_MOD_TG_ID, "corr-app-res"),
                        json={},
                    )
                ).status_code == 200
                assert (
                    await gw.post(
                        f"/api/v1/moderation/listings/{lid_res}/restrict",
                        headers=_gw_headers(_MOD_TG_ID, "corr-res"),
                        json={"reason": "Проверка безопасности"},
                    )
                ).status_code == 200
                # C. Approval superseded by edit -> SUPPRESSED, zero sends
                lid_sup, sub_sup = await _seed_actors_and_submit(
                    gw, mp_eng, title="Шуруповёрт 3"
                )
                assert (
                    await gw.post(
                        f"/api/v1/moderation/listings/submissions/{sub_sup}/approve",
                        headers=_gw_headers(_MOD_TG_ID, "corr-app-sup"),
                        json={},
                    )
                ).status_code == 200
                assert (
                    await gw.patch(
                        f"/api/v1/listings/{lid_sup}",
                        headers=_gw_headers(_OWNER_TG_ID, "corr-edit"),
                        json={"title": "Шуруповёрт 3 новый"},
                    )
                ).status_code == 200
                # D. Approval then hard-deleted -> LISTING_DELETED SUPPRESSED
                lid_del, sub_del = await _seed_actors_and_submit(
                    gw, mp_eng, title="Шуруповёрт 4"
                )
                assert (
                    await gw.post(
                        f"/api/v1/moderation/listings/submissions/{sub_del}/approve",
                        headers=_gw_headers(_MOD_TG_ID, "corr-app-del"),
                        json={},
                    )
                ).status_code == 200
                # E. Rejection followed by edit + resubmission + approval -> P1 preserves v1 rejection!
                lid_rej, sub_rej = await _seed_actors_and_submit(
                    gw, mp_eng, title="Исходный заголовок V1"
                )
                assert (
                    await gw.post(
                        f"/api/v1/moderation/listings/submissions/{sub_rej}/reject",
                        headers=_gw_headers(_MOD_TG_ID, "corr-rej-p1"),
                        json={
                            "reason_code": "POLICY_VIOLATION",
                            "reason_text": "Причина первой проверки",
                        },
                    )
                ).status_code == 200
                assert (
                    await gw.patch(
                        f"/api/v1/listings/{lid_rej}",
                        headers=_gw_headers(_OWNER_TG_ID, "corr-rej-edit"),
                        json={"title": "Обновлённый заголовок V2"},
                    )
                ).status_code == 200
                sub_v2 = await gw.post(
                    f"/api/v1/listings/{lid_rej}/submissions",
                    headers=_gw_headers(_OWNER_TG_ID, "corr-rej-sub2"),
                    json={},
                )
                assert sub_v2.status_code == 201
                assert (
                    await gw.post(
                        f"/api/v1/moderation/listings/submissions/{sub_v2.json()['submission']['submission_id']}/approve",
                        headers=_gw_headers(_MOD_TG_ID, "corr-rej-app2"),
                        json={},
                    )
                ).status_code == 200

            # Hard-delete listing D via owner deletion semantics in DB
            mig_eng = create_engine(slice_cfg.mp_mig_url, hide_parameters=True)
            try:
                with mig_eng.begin() as conn:
                    conn.execute(
                        sa.text(
                            "DELETE FROM marketplace.listing_photos WHERE listing_id = :lid"
                        ),
                        {"lid": UUID(lid_del)},
                    )
                    conn.execute(
                        sa.text(
                            "DELETE FROM marketplace.listings WHERE listing_id = :lid"
                        ),
                        {"lid": UUID(lid_del)},
                    )
            finally:
                mig_eng.dispose()

            now[0] = datetime.now(UTC) + timedelta(seconds=1)
            assert await _relay_all(slice_cfg, mp_eng, lambda: now[0]) >= 6
            async with _ntf_runtime(
                slice_cfg, app=app, tg_handler=fake_tg, clock=lambda: now[0]
            ) as rt:
                for _ in range(10):
                    if (await rt.consume_once()).outcome is ConsumeOutcome.IDLE:
                        break
                results = await rt.run_delivery_batch(limit=20)
                by_corr = {r.job.intent.correlation_id: r for r in results}
                assert by_corr["corr-app-pub"].kind is Kind.ACKNOWLEDGED
                assert by_corr["corr-app-res"].kind is Kind.ACKNOWLEDGED
                assert by_corr["corr-app-sup"].kind is Kind.SUPPRESSED
                assert (
                    by_corr["corr-app-sup"].job.terminal_reason_code
                    == "SUPERSEDED_BY_LISTING_CHANGE"
                )
                assert by_corr["corr-app-del"].kind is Kind.SUPPRESSED
                assert (
                    by_corr["corr-app-del"].job.terminal_reason_code
                    == "LISTING_DELETED"
                )
                assert by_corr["corr-rej-p1"].kind is Kind.ACKNOWLEDGED
                assert by_corr["corr-rej-app2"].kind is Kind.ACKNOWLEDGED
        finally:
            await mp_eng.dispose()

    asyncio.run(run())
    assert any(
        "Шуруповёрт 1" in t and "доступно другим пользователям" in t for t in sent_texts
    )
    assert any("Шуруповёрт 2" in t and "скрыто или ограничено" in t for t in sent_texts)
    assert not any("Шуруповёрт 3" in t for t in sent_texts)
    assert not any("Шуруповёрт 4" in t for t in sent_texts)
    assert any(
        "Исходный заголовок V1" in t and "Причина первой проверки" in t
        for t in sent_texts
    )


def test_rollback_broker_outage_duplicate_delivery_and_runtime_restart(
    slice_cfg: _SliceConfig,
) -> None:
    ntf_stream = io.StringIO()
    ntf_logging.configure_notification_logging(level=logging.INFO, stream=ntf_stream)
    now = [datetime.now(UTC)]
    tg_sends: list[dict[str, Any]] = []

    def fake_tg(req: httpx.Request) -> httpx.Response:
        tg_sends.append(json.loads(req.content.decode("utf-8")))
        return _tg_ok(9100 + len(tg_sends))

    class _FailingCommitModerationUoW(PostgresModerationUnitOfWork):
        async def commit(self) -> None:
            assert self._session is not None
            await self._session.flush()
            raise RuntimeError("simulated post-write commit failure")

    async def _publish_duplicate_event(
        sessions: async_sessionmaker[AsyncSession], event_id: UUID
    ) -> None:
        async with sessions() as s:
            row = (
                (
                    await s.execute(
                        sa.text(
                            "SELECT * FROM marketplace.outbox_events WHERE event_id = :eid"
                        ),
                        {"eid": event_id},
                    )
                )
                .mappings()
                .one()
            )
        conn = await aio_pika.connect(slice_cfg.mp_rmq.rabbitmq_url, timeout=5.0)
        try:
            ch = await conn.channel()
            ex = await ch.get_exchange(MARKETPLACE_EVENTS_EXCHANGE, ensure=True)
            msg = aio_pika.Message(
                body=json.dumps(row["payload"]).encode("utf-8"),
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                content_type="application/json",
                content_encoding="utf-8",
                message_id=str(event_id),
                correlation_id=row["correlation_id"],
                type=row["event_type"],
                timestamp=row["occurred_at"],
            )
            await ex.publish(msg, routing_key=row["routing_key"], mandatory=True)
        finally:
            await conn.close()

    async def run() -> None:
        mp_eng = create_database_engine(slice_cfg.mp_db)
        try:
            app = _build_marketplace_app(mp_eng)
            sessions = create_session_factory(mp_eng)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000"
            ) as gw:
                _, sub_id = await _seed_actors_and_submit(
                    gw, mp_eng, title="Лобзик DeWalt"
                )
                # 1a. Denied self-moderation -> 403, zero decision/outbox rows
                denied = await gw.post(
                    f"/api/v1/moderation/listings/submissions/{sub_id}/reject",
                    headers=_gw_headers(_OWNER_TG_ID, "corr-self"),
                    json={"reason_code": "OTHER", "reason_text": "Нельзя"},
                )
                assert denied.status_code == 403

                # 1b. Controlled transactional rollback AFTER listing/submission/decision/outbox SQL writes!
                failing_mod = ListingModerationService(
                    lambda: _FailingCommitModerationUoW(
                        sessions, correlation_id="corr-rollback"
                    ),
                    clock=lambda: datetime.now(UTC),
                    decision_id_factory=lambda: listing_values.ModerationDecisionId(
                        uuid4()
                    ),
                )
                with pytest.raises(RuntimeError, match="simulated post-write commit"):
                    await failing_mod.reject_submission(
                        actor=TrustedTelegramIdentity(TelegramUserId(_MOD_TG_ID)),
                        submission_id=listing_values.SubmissionId(UUID(sub_id)),
                        required_versions=RequiredLegalVersions(
                            "terms-v1", "privacy-v1"
                        ),
                        reason_code=listing_moderation.ListingRejectionReasonCode.OTHER,
                        reason_text="Откат транзакции",
                    )
                listings_rb, subs_rb, decs_rb = await _fresh_mp_moderation_state(
                    slice_cfg
                )
                assert len(listings_rb) == 1
                assert listings_rb[0]["status"] == "PENDING_MODERATION"
                assert len(subs_rb) == 1 and subs_rb[0]["status"] == "PENDING"
                assert decs_rb == []
                assert await _fresh_mp_outbox(slice_cfg) == []

                # 2. Authorized rejection committed
                ok = await gw.post(
                    f"/api/v1/moderation/listings/submissions/{sub_id}/reject",
                    headers=_gw_headers(_MOD_TG_ID, "corr-outage"),
                    json={"reason_code": "OTHER", "reason_text": "Уточните цену"},
                )
                assert ok.status_code == 200

            # 3. Broker outage -> outbox stays PENDING, then recovers with identical event_id
            now[0] = datetime.now(UTC) + timedelta(seconds=1)
            bad_rmq = MarketplaceRabbitMQSettings(
                rabbitmq_url="amqp://marketplace_test_publisher:bad@127.0.0.1:1/marketplace_test",
                timeout_seconds=0.5,
            )
            broken_pub = RabbitMQOutboxPublisher(bad_rmq)
            try:
                relay = OutboxRelayRunner(
                    uow_factory=partial(PostgresOutboxUnitOfWork, sessions),
                    publisher=broken_pub,
                    worker_id="slice-relay",
                    clock=lambda: now[0],
                )
                b_fail = await relay.relay_once()
                assert b_fail.unknown == 1
            finally:
                await broken_pub.aclose()
            outbox_mid = await _fresh_mp_outbox(slice_cfg)
            assert outbox_mid[0]["status"] == "PENDING"
            event_id = outbox_mid[0]["event_id"]

            now[0] += timedelta(seconds=10)
            assert await _relay_all(slice_cfg, mp_eng, lambda: now[0]) == 1
            outbox_done = await _fresh_mp_outbox(slice_cfg)
            assert outbox_done[0]["status"] == "PUBLISHED"
            assert outbox_done[0]["event_id"] == event_id

            # 4. Runtime #1 consumes durably, then restarts before delivery
            async with _ntf_runtime(
                slice_cfg, app=app, tg_handler=fake_tg, clock=lambda: now[0]
            ) as rt1:
                assert (await rt1.consume_once()).outcome is ConsumeOutcome.ACCEPTED

            # Republish exact same event_id BEFORE delivery
            await _publish_duplicate_event(sessions, event_id)

            # 5. Fresh Runtime #2 deduplicates pre-delivery redelivery, delivers once!
            async with _ntf_runtime(
                slice_cfg,
                app=app,
                tg_handler=fake_tg,
                clock=lambda: now[0],
                worker_id="w2",
            ) as rt2:
                dup = await rt2.consume_once()
                assert dup.outcome is ConsumeOutcome.DUPLICATE
                res = await rt2.run_delivery_batch()
                assert len(res) == 1 and res[0].kind is Kind.ACKNOWLEDGED
                assert await rt2.run_delivery_batch() == ()

            # 6. Republish exact same event_id AFTER ACKNOWLEDGED -> preserved attempt history, zero extra sends!
            await _publish_duplicate_event(sessions, event_id)
            async with _ntf_runtime(
                slice_cfg,
                app=app,
                tg_handler=fake_tg,
                clock=lambda: now[0],
                worker_id="w3",
            ) as rt3:
                dup_post = await rt3.consume_once()
                assert dup_post.outcome is ConsumeOutcome.DUPLICATE
                assert await rt3.run_delivery_batch() == ()

            jobs, attempts = await _fresh_ntf_state(slice_cfg)
            assert len(jobs) == 1 and jobs[0]["status"] == "ACKNOWLEDGED"
            assert len(attempts) == 1
            assert attempts[0]["outcome"] == "ACKNOWLEDGED"
            assert attempts[0]["telegram_message_id"] == 9101
        finally:
            await mp_eng.dispose()

    asyncio.run(run())
    assert len(tg_sends) == 1
    assert "duplicate_event_prevented" in ntf_stream.getvalue()


async def _verify_revalidation_deferrals(
    slice_cfg: _SliceConfig, app: FastAPI, now_ts: datetime
) -> None:
    tg_count = [0]

    def forbid_send(_: httpx.Request) -> httpx.Response:
        tg_count[0] += 1
        return _tg_ok()

    for token in ("wrong-service-token", _GW_TOKEN):
        async with _ntf_runtime(
            slice_cfg,
            app=app,
            tg_handler=forbid_send,
            clock=lambda: now_ts,
            service_token=token,
        ) as rt_auth:
            res = await rt_auth.run_delivery_batch(limit=1)
            assert len(res) == 1 and res[0].kind is Kind.DEFERRED
            assert (
                res[0].revalidation_failure_code == "REVALIDATION_SERVICE_AUTH_FAILED"
            )
            assert res[0].requires_operational_escalation is True

    bad_reval_resps = iter(
        [
            httpx.Response(503, content=b"unavailable"),
            httpx.Response(
                200, headers={"content-type": "application/json"}, content=b"{"
            ),
        ]
    )
    async with _ntf_runtime(
        slice_cfg,
        app=app,
        tg_handler=forbid_send,
        clock=lambda: now_ts,
        reval_transport=httpx.MockTransport(lambda _: next(bad_reval_resps)),
    ) as rt_bad:
        r_bad = await rt_bad.run_delivery_batch(limit=2)
        assert len(r_bad) == 2 and all(x.kind is Kind.DEFERRED for x in r_bad)
        assert [x.revalidation_failure_code for x in r_bad] == [
            "REVALIDATION_HTTP_5XX",
            "REVALIDATION_INVALID_RESPONSE",
        ]
        assert all(not x.requires_operational_escalation for x in r_bad)

    assert tg_count[0] == 0
    _, attempts_before_send = await _fresh_ntf_state(slice_cfg)
    assert attempts_before_send == []


def _make_routed_telegram_handler() -> Callable[[httpx.Request], httpx.Response]:
    calls_by_title: dict[str, int] = {}
    routes: dict[str, Callable[[int], httpx.Response]] = {
        "Товар 401-429": lambda n: (
            _tg_err(429, "Too Many Requests", retry_after=90)
            if n == 1
            else _tg_ok(8801)
        ),
        "Товар 504-Exhaust": lambda _n: _tg_err(504, "Gateway Timeout"),
        "Товар 504": lambda n: (
            _tg_err(504, "Gateway Timeout") if n == 1 else _tg_ok(8802)
        ),
        "Товар 403": lambda _n: _tg_err(403, "Forbidden: bot was blocked by the user"),
    }

    def routed_tg(req: httpx.Request) -> httpx.Response:
        text = json.loads(req.content.decode("utf-8"))["text"]
        for key, responder in routes.items():
            if key in text:
                calls_by_title[key] = calls_by_title.get(key, 0) + 1
                return responder(calls_by_title[key])
        raise AssertionError(f"Unexpected Telegram payload: {text}")

    return routed_tg


async def _assert_marketplace_decisions_intact(
    slice_cfg: _SliceConfig, expected_lids: set[UUID]
) -> None:
    mp_rows = await _fresh_mp_outbox(slice_cfg)
    assert len(mp_rows) == 4 and all(r["status"] == "PUBLISHED" for r in mp_rows)
    mp_listings, _, mp_decs = await _fresh_mp_moderation_state(slice_cfg)
    assert {r["listing_id"] for r in mp_listings} == expected_lids
    assert all(r["status"] == "REJECTED" for r in mp_listings)
    assert {r["listing_id"] for r in mp_decs} == expected_lids
    assert all(
        r["outcome"] == "REJECTED"
        and r["reason_code"] == "OTHER"
        and r["reason_text"] == "Причина отказа"
        for r in mp_decs
    )


async def _assert_durable_attempt_histories(slice_cfg: _SliceConfig) -> None:
    jobs, attempts = await _fresh_ntf_state(slice_cfg)
    jobs_by_corr = {j["correlation_id"]: j for j in jobs}
    attempts_by_job: dict[UUID, list[dict[str, Any]]] = {}
    for att in sorted(attempts, key=lambda x: x["attempt_number"]):
        attempts_by_job.setdefault(att["job_id"], []).append(att)

    def _hist(corr_key: str) -> list[tuple[str, str | None, int | None]]:
        jid = jobs_by_corr[corr_key]["job_id"]
        return [
            (a["outcome"], a["outcome_code"], a["telegram_message_id"])
            for a in attempts_by_job[jid]
        ]

    assert jobs_by_corr["corr-reval-429"]["status"] == "ACKNOWLEDGED"
    assert _hist("corr-reval-429") == [
        ("RECOVERABLE_FAILURE", "TELEGRAM_RATE_LIMITED", None),
        ("ACKNOWLEDGED", None, 8801),
    ]
    assert jobs_by_corr["corr-ambig"]["status"] == "ACKNOWLEDGED"
    assert _hist("corr-ambig") == [
        ("UNKNOWN", "TELEGRAM_UNCERTAIN_5XX", None),
        ("ACKNOWLEDGED", None, 8802),
    ]
    assert jobs_by_corr["corr-ambig-exhaust"]["status"] == "TERMINAL_FAILURE"
    assert (
        jobs_by_corr["corr-ambig-exhaust"]["terminal_reason_code"]
        == "UNKNOWN_OUTCOME_BUDGET_EXHAUSTED"
    )
    assert _hist("corr-ambig-exhaust") == [
        ("UNKNOWN", "TELEGRAM_UNCERTAIN_5XX", None),
        ("UNKNOWN", "TELEGRAM_UNCERTAIN_5XX", None),
    ]
    assert jobs_by_corr["corr-term"]["status"] == "TERMINAL_FAILURE"
    assert jobs_by_corr["corr-term"]["terminal_reason_code"] == "TELEGRAM_BOT_BLOCKED"
    assert _hist("corr-term") == [("TERMINAL_FAILURE", "TELEGRAM_BOT_BLOCKED", None)]


def test_revalidation_failures_telegram_429_ambiguous_and_terminal_rejection(
    slice_cfg: _SliceConfig,
) -> None:
    ntf_stream = io.StringIO()
    ntf_logging.configure_notification_logging(level=logging.INFO, stream=ntf_stream)
    now = [datetime.now(UTC)]

    async def run() -> None:
        mp_eng = create_database_engine(slice_cfg.mp_db)
        try:
            app = _build_marketplace_app(mp_eng)
            expected_lids: set[UUID] = set()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000"
            ) as gw:
                for title, corr in (
                    ("Товар 401-429", "corr-reval-429"),
                    ("Товар 504", "corr-ambig"),
                    ("Товар 504-Exhaust", "corr-ambig-exhaust"),
                    ("Товар 403", "corr-term"),
                ):
                    lid, sid = await _seed_actors_and_submit(gw, mp_eng, title=title)
                    expected_lids.add(UUID(lid))
                    r = await gw.post(
                        f"/api/v1/moderation/listings/submissions/{sid}/reject",
                        headers=_gw_headers(_MOD_TG_ID, corr),
                        json={"reason_code": "OTHER", "reason_text": "Причина отказа"},
                    )
                    assert r.status_code == 200
            now[0] = datetime.now(UTC) + timedelta(seconds=1)
            assert await _relay_all(slice_cfg, mp_eng, lambda: now[0]) == 4

            async with _ntf_runtime(
                slice_cfg,
                app=app,
                tg_handler=lambda _: _tg_ok(),
                clock=lambda: now[0],
            ) as rt_c:
                for _ in range(4):
                    assert (
                        await rt_c.consume_once()
                    ).outcome is ConsumeOutcome.ACCEPTED

            await _verify_revalidation_deferrals(slice_cfg, app, now[0])

            now[0] += timedelta(seconds=35)
            reval_spy = _RecordingASGI(app)
            async with _ntf_runtime(
                slice_cfg,
                app=app,
                tg_handler=_make_routed_telegram_handler(),
                clock=lambda: now[0],
                reval_transport=reval_spy,
            ) as rt_live:
                b1 = await rt_live.run_delivery_batch(limit=4)
                b1_by_corr = {r.job.intent.correlation_id: r for r in b1}
                assert (
                    b1_by_corr["corr-reval-429"].kind
                    is Kind.RECOVERABLE_FAILURE_SCHEDULED
                )
                assert b1_by_corr["corr-reval-429"].next_attempt_at == now[
                    0
                ] + timedelta(seconds=90)
                assert b1_by_corr["corr-ambig"].kind is Kind.UNKNOWN_SCHEDULED
                assert b1_by_corr["corr-ambig"].is_ambiguous_retry is True
                assert b1_by_corr["corr-ambig-exhaust"].kind is Kind.UNKNOWN_SCHEDULED
                assert b1_by_corr["corr-ambig-exhaust"].is_ambiguous_retry is True
                assert b1_by_corr["corr-term"].kind is Kind.TERMINAL_FAILURE
                assert (
                    b1_by_corr["corr-term"].job.terminal_reason_code
                    == "TELEGRAM_BOT_BLOCKED"
                )
                assert len(reval_spy.calls) == 4

                now[0] += timedelta(seconds=90)
                b2 = await rt_live.run_delivery_batch(limit=4)
                b2_by_corr = {r.job.intent.correlation_id: r for r in b2}
                assert b2_by_corr["corr-reval-429"].kind is Kind.ACKNOWLEDGED
                assert b2_by_corr["corr-ambig"].kind is Kind.ACKNOWLEDGED
                assert b2_by_corr["corr-ambig-exhaust"].kind is Kind.TERMINAL_FAILURE
                assert (
                    b2_by_corr["corr-ambig-exhaust"].job.terminal_reason_code
                    == "UNKNOWN_OUTCOME_BUDGET_EXHAUSTED"
                )
                assert len(reval_spy.calls) == 7

            await _assert_marketplace_decisions_intact(slice_cfg, expected_lids)
            await _assert_durable_attempt_histories(slice_cfg)
        finally:
            await mp_eng.dispose()

    asyncio.run(run())
    logs = ntf_stream.getvalue()
    assert "operational_escalation" in logs
    assert "REVALIDATION_SERVICE_AUTH_FAILED" in logs
    assert "ambiguous_retry_authorized" in logs
    assert "retry_budget_exhausted" in logs
    assert _BOT_TOKEN not in logs and _NTF_TOKEN not in logs
