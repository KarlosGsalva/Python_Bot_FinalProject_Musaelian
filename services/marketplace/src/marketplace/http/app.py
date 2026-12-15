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
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from starlette.types import Lifespan

from marketplace.db.engine import (
    check_database_connection,
    create_database_engine,
    create_session_factory,
)
from marketplace.db.settings import DatabaseSettings
from marketplace.http.drafts import DraftEndpoints
from marketplace.http.identity import install_identity_routes
from marketplace.http.lifecycle import install_lifecycle_routes
from marketplace.http.logging import configure_http_logging, request_correlation_id
from marketplace.http.moderation import install_moderation_routes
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
from marketplace.listings.application.lifecycle import ListingLifecycleService
from marketplace.listings.application.moderation import ListingModerationService
from marketplace.listings.application.ports import ListingDraftUnitOfWork
from marketplace.listings.application.submission import ListingSubmissionService
from marketplace.listings.domain import values
from marketplace.listings.domain.eligibility import ListingAdminActionId
from marketplace.listings.infrastructure import lifecycle_repository
from marketplace.listings.infrastructure.moderation_repository import (
    PostgresModerationUnitOfWork,
)
from marketplace.listings.infrastructure.submission_repository import (
    PostgresListingSubmissionUnitOfWork,
)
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
    submission_service: ListingSubmissionService | None = None,
    moderation_service: ListingModerationService | None = None,
    lifecycle_service: ListingLifecycleService | None = None,
) -> FastAPI:
    app = FastAPI(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
        redirect_slashes=False,
    )
    install_security(app, settings)
    install_identity_routes(
        app, settings, identity_service, uow_factory, moderator_grant_service
    )
    _install_listing_routes(app, settings, listing_uow_factory, listing_draft_service)
    install_moderation_routes(app, settings, submission_service, moderation_service)
    install_lifecycle_routes(app, settings, lifecycle_service)
    _install_probes(app, readiness_check)
    return app


def _install_listing_routes(
    app: FastAPI,
    settings: MarketplaceHttpSettings,
    uow_factory: Callable[[], ListingDraftUnitOfWork] | None,
    service: ListingDraftService | None,
) -> None:
    if uow_factory is None:
        return
    if service is None:
        service = ListingDraftService(
            uow_factory,
            clock=lambda: datetime.now(UTC),
            listing_id_factory=lambda: values.ListingId(uuid4()),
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
    return _compose_runtime_app(
        settings, create_database_engine(database), create_redis_client(cache)
    )


def _compose_runtime_app(
    settings: MarketplaceHttpSettings, engine: AsyncEngine, redis: Redis
) -> FastAPI:
    sessions = create_session_factory(engine)
    factory = partial(PostgresIdentityUnitOfWork, sessions)
    rate_limiter = PreventiveRateLimitService(RedisRateLimitStore(redis))
    return create_app(
        settings=settings,
        identity_service=IdentityService(
            factory,
            user_id_factory=lambda: UserId(uuid4()),
            clock=lambda: datetime.now(UTC),
            rate_limiter=rate_limiter,
        ),
        uow_factory=factory,
        readiness_check=lambda: check_database_connection(engine),
        lifespan=partial(_runtime_lifespan, engine=engine, redis=redis),
        listing_uow_factory=partial(PostgresListingDraftUnitOfWork, sessions),
        submission_service=_runtime_submission_service(sessions, rate_limiter),
        moderation_service=ListingModerationService(
            lambda: PostgresModerationUnitOfWork(
                sessions, correlation_id=request_correlation_id()
            ),
            clock=lambda: datetime.now(UTC),
            decision_id_factory=lambda: values.ModerationDecisionId(uuid4()),
        ),
        lifecycle_service=_runtime_lifecycle_service(sessions),
    )


def _runtime_submission_service(
    sessions: async_sessionmaker[AsyncSession], rate_limiter: PreventiveRateLimitService
) -> ListingSubmissionService:
    return ListingSubmissionService(
        partial(PostgresListingSubmissionUnitOfWork, sessions),
        clock=lambda: datetime.now(UTC),
        submission_id_factory=lambda: values.SubmissionId(uuid4()),
        rate_limiter=rate_limiter,
    )


def _runtime_lifecycle_service(
    sessions: async_sessionmaker[AsyncSession],
) -> ListingLifecycleService:
    return ListingLifecycleService(
        lambda: lifecycle_repository.PostgresListingLifecycleUnitOfWork(
            sessions, correlation_id=request_correlation_id()
        ),
        clock=lambda: datetime.now(UTC),
        audit_id_factory=lambda: ListingAdminActionId(uuid4()),
    )
