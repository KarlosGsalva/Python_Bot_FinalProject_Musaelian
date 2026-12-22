"""Authenticated HTTP security, contract, and logging tests for NTF-19 revalidation."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from runpy import run_path
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI

from marketplace.http import logging as http_logging
from marketplace.http.app import create_app, create_runtime_app
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.values import UserId
from marketplace.listings.application.revalidation import (
    ModerationNotificationRevalidationService,
)
from marketplace.listings.application.revalidation_ports import (
    CorruptedRevalidationStateError,
    ModerationRevalidationContext,
    NotificationCategory,
    RevalidationDecision,
    RevalidationRequest,
    RevalidationStorageUnavailableError,
)

pytestmark = pytest.mark.anyio

GW_TOKEN_VAR = "MARKETPLACE_GATEWAY_SERVICE_TOKEN"
NTF_TOKEN_VAR = "MARKETPLACE_NOTIFICATION_SERVICE_TOKEN"
TERMS_VAR = "MARKETPLACE_REQUIRED_TERMS_VERSION"
PRIVACY_VAR = "MARKETPLACE_REQUIRED_PRIVACY_NOTICE_VERSION"
GW_TOKEN = "gw-secret-token-123"
NTF_TOKEN = "ntf-secret-token-456"
ENV = {
    GW_TOKEN_VAR: GW_TOKEN,
    NTF_TOKEN_VAR: NTF_TOKEN,
    TERMS_VAR: "terms-v1",
    PRIVACY_VAR: "privacy-v1",
}
RUNTIME_ENV = ENV | {
    "MARKETPLACE_DATABASE_URL": "postgresql+psycopg://app:dummy@localhost/test",
    "MARKETPLACE_REDIS_URL": "redis://marketplace_rl:dummy@localhost/0",
}
ROUTE = "/api/v1/internal/notifications/revalidate"
TRACE = "X-Correlation-Id"
NTF_HEADERS = {
    "Authorization": f"Bearer {NTF_TOKEN}",
    TRACE: "ntf-trace.1_A",
}
GW_HEADERS = {
    "Authorization": f"Bearer {GW_TOKEN}",
    "X-Actor-Telegram-User-Id": "42",
    TRACE: "gw-trace.1",
}

IDENTITY_DIR = Path(__file__).parents[1] / "identity"
_memory_uow = run_path(str(IDENTITY_DIR / "in_memory.py"))["InMemoryIdentityUnitOfWork"]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _sample_ids() -> tuple[UUID, UUID, UUID]:
    return uuid4(), uuid4(), uuid4()


def _sample_body(
    *,
    event_id: UUID | None = None,
    category: str = NotificationCategory.LISTING_MODERATION_APPROVED.value,
    recipient_user_id: UUID | None = None,
    target_entity_id: UUID | None = None,
    content_version: int = 1,
) -> dict[str, object]:
    eid, uid, lid = _sample_ids()
    return {
        "event_id": str(event_id or eid),
        "notification_category": category,
        "recipient_user_id": str(recipient_user_id or uid),
        "target_entity_id": str(target_entity_id or lid),
        "content_version": content_version,
    }


def _build_app(
    revalidation_service: ModerationNotificationRevalidationService | None,
    *,
    settings: MarketplaceHttpSettings | None = None,
) -> FastAPI:
    uow_factory = Mock(return_value=_memory_uow())
    identity = IdentityService(
        uow_factory,
        user_id_factory=lambda: UserId(UUID(int=1)),
        clock=lambda: datetime(2026, 12, 22, tzinfo=UTC),
    )
    return create_app(
        settings=settings or MarketplaceHttpSettings.from_env(ENV),
        identity_service=identity,
        uow_factory=uow_factory,
        readiness_check=AsyncMock(),
        revalidation_service=revalidation_service,
    )


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    )


def test_notification_token_settings_validation_distinctness_and_redaction() -> None:
    settings = MarketplaceHttpSettings.from_env(ENV)
    assert settings.notification_service_token == NTF_TOKEN
    assert GW_TOKEN not in repr(settings)
    assert NTF_TOKEN not in repr(settings)

    # Missing, blank, or malformed notification token fails fast with variable name only.
    for bad in (None, "", " \t", " tok", "tok ", "tok\n", "a\x7f", "töken"):
        env = ENV.copy()
        if bad is None:
            del env[NTF_TOKEN_VAR]
        else:
            env[NTF_TOKEN_VAR] = bad
        with pytest.raises(ValueError) as exc:
            MarketplaceHttpSettings.from_env(env)
        assert exc.value.args == (NTF_TOKEN_VAR,)

    # Reuse of gateway token is rejected both via from_env and direct construction.
    with pytest.raises(ValueError) as exc_dup:
        MarketplaceHttpSettings.from_env(ENV | {NTF_TOKEN_VAR: GW_TOKEN})
    assert exc_dup.value.args == (NTF_TOKEN_VAR,)

    with pytest.raises(ValueError) as exc_direct:
        MarketplaceHttpSettings(
            GW_TOKEN,
            RequiredLegalVersions("terms-v1", "privacy-v1"),
            notification_service_token=GW_TOKEN,
        )
    assert exc_direct.value.args == (NTF_TOKEN_VAR,)

    # Installing revalidation_service without notification_service_token fails fast.
    gw_only = MarketplaceHttpSettings(
        GW_TOKEN, RequiredLegalVersions("terms-v1", "privacy-v1")
    )
    stub = Mock(spec=ModerationNotificationRevalidationService)
    with pytest.raises(ValueError) as exc_app:
        _build_app(stub, settings=gw_only)
    assert exc_app.value.args == (NTF_TOKEN_VAR,)


async def test_scoped_authentication_route_isolation_and_actor_header_denial() -> None:
    svc = Mock(spec=ModerationNotificationRevalidationService)
    svc.revalidate = AsyncMock()
    app = _build_app(svc)
    body = _sample_body()

    async with _client(app) as client:
        # Unauthenticated / malformed Authorization -> 401 UNAUTHORIZED_SERVICE + WWW-Authenticate.
        for bad_headers in (
            [],
            [(b"authorization", b"")],
            [(b"authorization", f"Basic {NTF_TOKEN}".encode())],
            [(b"authorization", b"Bearer wrong-token")],
            [
                (b"authorization", f"Bearer {NTF_TOKEN}".encode()),
                (b"authorization", f"Bearer {NTF_TOKEN}".encode()),
            ],
            [(b"authorization", b"Bearer \xe9")],
        ):
            r = await client.post(ROUTE, json=body, headers=httpx.Headers(bad_headers))
            assert r.status_code == 401
            assert r.headers.get("WWW-Authenticate") == "Bearer"
            assert r.json()["error"]["code"] == "UNAUTHORIZED_SERVICE"

        # Gateway token on internal revalidation route or any /api/v1/internal/* -> 403 FORBIDDEN.
        for path in (ROUTE, "/api/v1/internal/other"):
            r_gw = await client.post(path, json=body, headers=GW_HEADERS)
            assert r_gw.status_code == 403
            assert "WWW-Authenticate" not in r_gw.headers
            assert r_gw.json()["error"]["code"] == "FORBIDDEN"

        # Notification token on Gateway routes or unknown internal route -> 403 FORBIDDEN.
        for method, path in (
            ("POST", "/api/v1/identity/enter"),
            ("POST", "/api/v1/identity/register"),
            ("GET", "/api/v1/identity/me"),
            ("POST", "/api/v1/internal/other"),
        ):
            r_ntf = await client.request(method, path, headers=NTF_HEADERS)
            assert r_ntf.status_code == 403
            assert r_ntf.json()["error"]["code"] == "FORBIDDEN"

        # Notification token supplying any X-Actor-Telegram-* header violates S2 -> 403 FORBIDDEN.
        for actor_hdr in (
            {"X-Actor-Telegram-User-Id": "42"},
            {"X-Actor-Telegram-Username": "alice"},
            {"X-Actor-Telegram-Language-Code": "ru"},
            {"x-actor-telegram-custom": "value"},
            {"X-ACTOR-TELEGRAM-IS-BOT": "false"},
        ):
            r_actor = await client.post(
                ROUTE, json=body, headers=NTF_HEADERS | actor_hdr
            )
            assert r_actor.status_code == 403
            assert r_actor.json()["error"]["code"] == "FORBIDDEN"

        # Wrong HTTP method on authorized path -> 405 with Allow: POST.
        r_get = await client.get(ROUTE, headers=NTF_HEADERS)
        assert r_get.status_code == 405
        assert "POST" in r_get.headers.get("Allow", "")

        # Wrong HTTP method without auth -> 401; with gateway token -> 403.
        assert (await client.get(ROUTE)).status_code == 401
        assert (await client.get(ROUTE, headers=GW_HEADERS)).status_code == 403

    assert svc.revalidate.await_count == 0


async def test_approved_rejected_and_denied_contract_responses_and_correlation() -> (
    None
):
    eid, uid, lid = _sample_ids()
    svc = Mock(spec=ModerationNotificationRevalidationService)

    # 1. Approved deliverable response.
    svc.revalidate = AsyncMock(
        return_value=RevalidationDecision(
            eid,
            NotificationCategory.LISTING_MODERATION_APPROVED,
            uid,
            lid,
            2,
            deliverable=True,
            telegram_user_id=777001,
            context=ModerationRevalidationContext(
                listing_title="Bosch Drill", is_public_eligible=False
            ),
        )
    )
    app = _build_app(svc)
    async with _client(app) as client:
        r_app = await client.post(
            ROUTE,
            json=_sample_body(
                event_id=eid,
                category=NotificationCategory.LISTING_MODERATION_APPROVED.value,
                recipient_user_id=uid,
                target_entity_id=lid,
                content_version=2,
            ),
            headers=NTF_HEADERS,
        )
        assert r_app.status_code == 200
        assert r_app.headers[TRACE] == NTF_HEADERS[TRACE]
        assert r_app.json() == {
            "event_id": str(eid),
            "notification_category": "listing.moderation.approved.v1",
            "recipient_user_id": str(uid),
            "target_entity_id": str(lid),
            "content_version": 2,
            "deliverable": True,
            "reason_code": None,
            "telegram_user_id": 777001,
            "context": {
                "listing_title": "Bosch Drill",
                "is_public_eligible": False,
            },
        }
        assert svc.revalidate.await_args is not None
        passed_req = svc.revalidate.await_args.args[0]
        assert passed_req == RevalidationRequest(
            eid,
            NotificationCategory.LISTING_MODERATION_APPROVED,
            uid,
            lid,
            2,
        )

        # 2. Rejected deliverable response + invalid correlation ID replaced with UUIDv4.
        svc.revalidate = AsyncMock(
            return_value=RevalidationDecision(
                eid,
                NotificationCategory.LISTING_MODERATION_REJECTED,
                uid,
                lid,
                1,
                deliverable=True,
                telegram_user_id=777002,
                context=ModerationRevalidationContext(
                    listing_title="Old Title",
                    rejection_reason_code="INCOMPLETE_OR_UNCLEAR",
                    rejection_reason_text="Уточните комплектацию",
                ),
            )
        )
        r_rej = await client.post(
            ROUTE,
            json=_sample_body(
                event_id=eid,
                category=NotificationCategory.LISTING_MODERATION_REJECTED.value,
                recipient_user_id=uid,
                target_entity_id=lid,
                content_version=1,
            ),
            headers={"Authorization": f"Bearer {NTF_TOKEN}", TRACE: "bad trace!"},
        )
        assert r_rej.status_code == 200
        UUID(r_rej.headers[TRACE])
        assert r_rej.headers[TRACE] != "bad trace!"
        assert r_rej.json() == {
            "event_id": str(eid),
            "notification_category": "listing.moderation.rejected.v1",
            "recipient_user_id": str(uid),
            "target_entity_id": str(lid),
            "content_version": 1,
            "deliverable": True,
            "reason_code": None,
            "telegram_user_id": 777002,
            "context": {
                "listing_title": "Old Title",
                "rejection_reason_code": "INCOMPLETE_OR_UNCLEAR",
                "rejection_reason_text": "Уточните комплектацию",
            },
        }

        # 3. Permanent denial response -> 200 OK with deliverable=False, null destination/context.
        svc.revalidate = AsyncMock(
            return_value=RevalidationDecision(
                eid,
                NotificationCategory.LISTING_MODERATION_APPROVED,
                uid,
                lid,
                1,
                deliverable=False,
                reason_code="LISTING_DELETED",
            )
        )
        denial_bytes = json.dumps(
            _sample_body(event_id=eid, recipient_user_id=uid, target_entity_id=lid)
        ).encode()

        async def chunked_valid() -> AsyncIterator[bytes]:
            yield b""
            yield denial_bytes[:40]
            yield denial_bytes[40:]

        r_den = await client.post(
            ROUTE,
            content=chunked_valid(),
            headers=NTF_HEADERS | {"Content-Type": "application/json"},
        )
        assert r_den.status_code == 200
        assert r_den.json() == {
            "event_id": str(eid),
            "notification_category": "listing.moderation.approved.v1",
            "recipient_user_id": str(uid),
            "target_entity_id": str(lid),
            "content_version": 1,
            "deliverable": False,
            "reason_code": "LISTING_DELETED",
            "telegram_user_id": None,
            "context": None,
        }


async def test_strict_request_validation_rejects_malformed_and_edge_inputs() -> None:
    svc = Mock(spec=ModerationNotificationRevalidationService)
    svc.revalidate = AsyncMock()
    app = _build_app(svc)
    valid = _sample_body()
    eid = str(valid["event_id"])
    uid = str(valid["recipient_user_id"])
    lid = str(valid["target_entity_id"])

    async with _client(app) as client:
        # Unexpected query parameters -> 400 VALIDATION_ERROR.
        r_q = await client.post(f"{ROUTE}?extra=1", json=valid, headers=NTF_HEADERS)
        assert r_q.status_code == 400
        assert r_q.json()["error"]["code"] == "VALIDATION_ERROR"

        # Wrong / missing Content-Type -> 400 VALIDATION_ERROR.
        r_ct = await client.post(
            ROUTE,
            content=b"{}",
            headers=NTF_HEADERS | {"Content-Type": "text/plain"},
        )
        assert r_ct.status_code == 400
        assert r_ct.json()["error"]["code"] == "VALIDATION_ERROR"

        # Raw body failures: empty, invalid JSON, non-UTF-8, null, array, duplicate keys,
        # NaN, Infinity, 5000-digit int, oversized body -> 400 VALIDATION_ERROR.
        dup_json = (
            f'{{"event_id": "{eid}", "event_id": "{eid}", '
            f'"notification_category": "listing.moderation.approved.v1", '
            f'"recipient_user_id": "{uid}", "target_entity_id": "{lid}", '
            f'"content_version": 1}}'
        ).encode()
        nan_json = (
            f'{{"event_id": "{eid}", '
            f'"notification_category": "listing.moderation.approved.v1", '
            f'"recipient_user_id": "{uid}", "target_entity_id": "{lid}", '
            f'"content_version": NaN}}'
        ).encode()
        big_int = (
            f'{{"event_id": "{eid}", '
            f'"notification_category": "listing.moderation.approved.v1", '
            f'"recipient_user_id": "{uid}", "target_entity_id": "{lid}", '
            f'"content_version": {"9" * 5000}}}'
        ).encode()
        for raw_body in (
            b"",
            b"{bad",
            b"\xff\xfe",
            b"null",
            b"[]",
            dup_json,
            nan_json,
            big_int,
            b'{"a":"' + b"x" * 9000 + b'"}',
        ):
            r = await client.post(
                ROUTE,
                content=raw_body,
                headers=NTF_HEADERS | {"Content-Type": "application/json"},
            )
            assert r.status_code == 400
            assert r.json()["error"]["code"] == "VALIDATION_ERROR"

        # Non-canonical UUIDs -> 400 VALIDATION_ERROR.
        for bad_uuid in (
            eid.upper(),
            UUID(eid).hex,
            f"{{{eid}}}",
            f"{eid}\n",
            "not-a-uuid",
        ):
            for field in ("event_id", "recipient_user_id", "target_entity_id"):
                r = await client.post(
                    ROUTE, json=valid | {field: bad_uuid}, headers=NTF_HEADERS
                )
                assert r.status_code == 400
                assert r.json()["error"]["code"] == "VALIDATION_ERROR"

        # Schema violations: extra field, missing field, bad category, wrong types/bounds -> 422.
        for bad_obj in (
            valid | {"extra": 1},
            {k: v for k, v in valid.items() if k != "event_id"},
            valid | {"notification_category": "listing.availability.changed.v1"},
            valid | {"content_version": True},
            valid | {"content_version": 1.0},
            valid | {"content_version": "1"},
            valid | {"content_version": 0},
            valid | {"content_version": -1},
            valid | {"content_version": 2**31},
            valid | {"event_id": 123},
        ):
            r = await client.post(ROUTE, json=bad_obj, headers=NTF_HEADERS)
            assert r.status_code == 422
            assert r.json()["error"]["code"] == "VALIDATION_ERROR"

        # F17: Chunked oversized stream stops consuming chunks immediately once limit exceeded.
        chunks_read = 0

        async def oversized_chunks() -> AsyncIterator[bytes]:
            nonlocal chunks_read
            for _ in range(8):
                chunks_read += 1
                yield b"x" * 3000

        r_stream = await client.post(
            ROUTE,
            content=oversized_chunks(),
            headers=NTF_HEADERS | {"Content-Type": "application/json"},
        )
        assert r_stream.status_code == 400
        assert r_stream.json()["error"]["code"] == "VALIDATION_ERROR"
        assert chunks_read == 3

        # F17: Explicit oversized Content-Length rejects without reading any chunk.
        precheck_reads = 0

        async def should_not_read() -> AsyncIterator[bytes]:
            nonlocal precheck_reads
            precheck_reads += 1
            yield b"{}"

        r_cl = await client.post(
            ROUTE,
            content=should_not_read(),
            headers=NTF_HEADERS
            | {"Content-Type": "application/json", "Content-Length": "9000"},
        )
        assert r_cl.status_code == 400
        assert r_cl.json()["error"]["code"] == "VALIDATION_ERROR"
        assert precheck_reads == 0

        # Malformed, duplicate, or extreme Content-Length -> 400 VALIDATION_ERROR without reading.
        for bad_cl in (
            [("Content-Length", "not-a-number")],
            [("Content-Length", "10"), ("Content-Length", "10")],
            [("Content-Length", "9" * 5000)],
        ):
            r_bad_cl = await client.post(
                ROUTE,
                content=should_not_read(),
                headers=httpx.Headers(
                    [
                        *NTF_HEADERS.items(),
                        ("Content-Type", "application/json"),
                        *bad_cl,
                    ]
                ),
            )
            assert r_bad_cl.status_code == 400
            assert r_bad_cl.json()["error"]["code"] == "VALIDATION_ERROR"
        assert precheck_reads == 0

    assert svc.revalidate.await_count == 0


@pytest.fixture
def isolated_http_logs(monkeypatch: pytest.MonkeyPatch) -> Iterator[StringIO]:
    logger = logging.getLogger("marketplace")
    prev_level = logger.level
    monkeypatch.setattr(logger, "handlers", [])
    monkeypatch.setattr(logger, "propagate", True)
    stream = StringIO()
    http_logging.configure_http_logging(level=logging.INFO, stream=stream)
    try:
        yield stream
    finally:
        logger.setLevel(prev_level)
        for h in logger.handlers:
            h.close()


async def test_failure_status_mapping_and_sanitized_logging(
    isolated_http_logs: StringIO,
) -> None:
    eid, uid, lid = _sample_ids()
    secret_title = "PRIVATE_DRILL_TITLE_XYZ"
    secret_reason = "PRIVATE_REJECTION_TEXT_XYZ"
    secret_tg = 987654321
    svc = Mock(spec=ModerationNotificationRevalidationService)
    app = _build_app(svc)
    req_body = _sample_body(event_id=eid, recipient_user_id=uid, target_entity_id=lid)

    async with _client(app) as client:
        # 1. Storage outage -> 503 UNAVAILABLE, sanitized body & logs.
        svc.revalidate = AsyncMock(
            side_effect=RevalidationStorageUnavailableError(
                "postgresql://user:dbsecret@host/db"
            )
        )
        r_503 = await client.post(ROUTE, json=req_body, headers=NTF_HEADERS)
        assert r_503.status_code == 503
        assert r_503.json() == {
            "error": {
                "code": "UNAVAILABLE",
                "message": "Unavailable",
                "correlation_id": NTF_HEADERS[TRACE],
            }
        }
        assert "dbsecret" not in r_503.text

        # 2. Corrupted state -> 500 UNAVAILABLE ("Internal service error"), sanitized body & logs.
        svc.revalidate = AsyncMock(
            side_effect=CorruptedRevalidationStateError("corrupt_secret_payload_999")
        )
        r_500 = await client.post(ROUTE, json=req_body, headers=NTF_HEADERS)
        assert r_500.status_code == 500
        assert r_500.json() == {
            "error": {
                "code": "UNAVAILABLE",
                "message": "Internal service error",
                "correlation_id": NTF_HEADERS[TRACE],
            }
        }
        assert "corrupt_secret" not in r_500.text

        # 3. Deliverable 200 OK -> logs route template & caller, never tokens/title/reason/tg_id.
        svc.revalidate = AsyncMock(
            return_value=RevalidationDecision(
                eid,
                NotificationCategory.LISTING_MODERATION_REJECTED,
                uid,
                lid,
                1,
                deliverable=True,
                telegram_user_id=secret_tg,
                context=ModerationRevalidationContext(
                    listing_title=secret_title,
                    rejection_reason_code="INCOMPLETE_OR_UNCLEAR",
                    rejection_reason_text=secret_reason,
                ),
            )
        )
        r_ok = await client.post(
            ROUTE,
            json=req_body
            | {
                "notification_category": NotificationCategory.LISTING_MODERATION_REJECTED.value
            },
            headers=NTF_HEADERS,
        )
        assert r_ok.status_code == 200

    logs = isolated_http_logs.getvalue()
    lines = logs.splitlines()
    assert len(lines) == 3
    assert "status_code=503" in lines[0]
    assert "caller=notification_service" in lines[0]
    assert "failure_type=RevalidationStorageUnavailableError" in lines[0]
    assert "status_code=500" in lines[1]
    assert "failure_type=CorruptedRevalidationStateError" in lines[1]
    assert f"route={ROUTE}" in lines[2]
    assert "status_code=200" in lines[2]
    assert "caller=notification_service" in lines[2]
    for secret in (
        NTF_TOKEN,
        GW_TOKEN,
        "dbsecret",
        "corrupt_secret",
        secret_title,
        secret_reason,
        str(secret_tg),
    ):
        assert secret not in logs


async def test_runtime_app_wires_revalidation_route_and_enforces_token() -> None:
    with pytest.raises(ValueError) as exc:
        create_runtime_app({k: v for k, v in RUNTIME_ENV.items() if k != NTF_TOKEN_VAR})
    assert exc.value.args == (NTF_TOKEN_VAR,)

    with patch("marketplace.http.app.configure_http_logging"):
        app = create_runtime_app(RUNTIME_ENV)
        async with app.router.lifespan_context(app):
            routes = {
                (method, getattr(route, "path", ""))
                for route in app.routes
                for method in getattr(route, "methods", ())
            }
            assert ("POST", ROUTE) in routes
            assert cast(Any, app) is not None
