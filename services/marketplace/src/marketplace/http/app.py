"""Marketplace HTTP composition and process lifecycle."""

import os
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from uuid import uuid4

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.types import Lifespan

from marketplace.db.engine import (
    check_database_connection,
    create_database_engine,
    create_session_factory,
)
from marketplace.db.settings import DatabaseSettings
from marketplace.http.drafts import DraftEndpoints
from marketplace.http.identity import IdentityEndpoints
from marketplace.http.logging import configure_http_logging
from marketplace.http.moderators import ModeratorEndpoints
from marketplace.http.profile import ProfileEndpoints
from marketplace.http.security import error_response, install_security
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.grants import ModeratorGrantService
from marketplace.identity.application.ports import IdentityUnitOfWork
from marketplace.identity.application.rate_limits import PreventiveRateLimitService
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.values import UserId
from marketplace.identity.infrastructure.rate_limits import RedisRateLimitStore
from marketplace.identity.infrastructure.uow import PostgresIdentityUnitOfWork
from marketplace.listings.application.drafts import ListingDraftService
from marketplace.listings.application.ports import ListingDraftUnitOfWork
from marketplace.listings.domain.values import ListingId
from marketplace.listings.infrastructure.uow import PostgresListingDraftUnitOfWork
from marketplace.redis.client import create_redis_client
from marketplace.redis.settings import RedisSettings


def create_app(
    *,
    settings: MarketplaceHttpSettings,
    identity_service: IdentityService,
    uow_factory: Callable[[], IdentityUnitOfWork],
    readiness_check: Callable[[], Awaitable[None]],
    moderator_grant_service: ModeratorGrantService | None = None,
    lifespan: Lifespan[FastAPI] | None = None,
    listing_draft_service: ListingDraftService | None = None,
    listing_uow_factory: Callable[[], ListingDraftUnitOfWork] | None = None,
) -> FastAPI:
    app = FastAPI(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
        redirect_slashes=False,
    )
    install_security(app, settings)
    _install_identity_routes(
        app, settings, identity_service, uow_factory, moderator_grant_service
    )
    if listing_uow_factory is not None:
        _install_listing_routes(
            app, settings, listing_uow_factory, listing_draft_service
        )
    _install_probes(app, readiness_check)
    return app


def _install_identity_routes(
    app: FastAPI,
    settings: MarketplaceHttpSettings,
    identity_service: IdentityService,
    uow_factory: Callable[[], IdentityUnitOfWork],
    moderator_grant_service: ModeratorGrantService | None,
) -> None:
    identity = IdentityEndpoints(settings, identity_service, uow_factory)
    app.post("/api/v1/identity/enter")(identity.enter)
    app.post("/api/v1/identity/register", status_code=201)(identity.register)
    profile = ProfileEndpoints(settings, identity_service, uow_factory)
    app.get("/api/v1/identity/me")(profile.me)
    app.patch("/api/v1/identity/me/profile")(profile.update_profile)
    app.put("/api/v1/identity/me/legal-records")(profile.update_legal_records)
    app.post("/api/v1/identity/me/direct-contact-disclosure")(profile.record_disclosure)

    if moderator_grant_service is None:
        moderator_grant_service = ModeratorGrantService(
            uow_factory, clock=lambda: datetime.now(UTC)
        )
    moderators = ModeratorEndpoints(settings, moderator_grant_service)
    app.post("/api/v1/identity/moderators/{target_user_id}/grants")(moderators.grant)
    app.post("/api/v1/identity/moderators/{target_user_id}/revocations")(
        moderators.revoke
    )


def _install_listing_routes(
    app: FastAPI,
    settings: MarketplaceHttpSettings,
    uow_factory: Callable[[], ListingDraftUnitOfWork],
    service: ListingDraftService | None,
) -> None:
    if service is None:
        service = ListingDraftService(
            uow_factory,
            clock=lambda: datetime.now(UTC),
            listing_id_factory=lambda: ListingId(uuid4()),
        )
    drafts = DraftEndpoints(settings, service, uow_factory)
    app.get("/api/v1/discovery/cities")(drafts.list_cities)
    app.post("/api/v1/listings/drafts", status_code=201)(drafts.create_draft)
    app.get("/api/v1/listings/drafts")(drafts.list_drafts)
    app.get("/api/v1/listings/drafts/{listing_id}")(drafts.get_draft)
    app.patch("/api/v1/listings/drafts/{listing_id}")(drafts.edit_draft)


def _install_probes(
    app: FastAPI, readiness_check: Callable[[], Awaitable[None]]
) -> None:
    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def ready(request: Request) -> Response:
        try:
            await readiness_check()
        except Exception as exc:
            request.state.failure_type = type(exc).__name__
            return error_response(request, 503, "UNAVAILABLE", "Service not ready")
        return JSONResponse({"status": "ready"})


@asynccontextmanager
async def _runtime_lifespan(
    _app: FastAPI, *, engine: AsyncEngine, redis: Redis
) -> AsyncGenerator[None]:
    async with AsyncExitStack() as cleanup:
        cleanup.push_async_callback(engine.dispose)
        cleanup.push_async_callback(redis.aclose)
        yield


def create_runtime_app(environ: Mapping[str, str] | None = None) -> FastAPI:
    env = os.environ if environ is None else environ
    settings = MarketplaceHttpSettings.from_env(env)
    database = DatabaseSettings.from_env(env)
    cache = RedisSettings.from_env(env)
    configure_http_logging(level=settings.log_level)
    engine = create_database_engine(database)
    sessions = create_session_factory(engine)
    factory = partial(PostgresIdentityUnitOfWork, sessions)
    redis = create_redis_client(cache)
    service = IdentityService(
        factory,
        user_id_factory=lambda: UserId(uuid4()),
        clock=lambda: datetime.now(UTC),
        rate_limiter=PreventiveRateLimitService(RedisRateLimitStore(redis)),
    )

    return create_app(
        settings=settings,
        identity_service=service,
        uow_factory=factory,
        readiness_check=lambda: check_database_connection(engine),
        lifespan=partial(_runtime_lifespan, engine=engine, redis=redis),
        listing_uow_factory=partial(PostgresListingDraftUnitOfWork, sessions),
    )
