"""Marketplace HTTP composition and process lifecycle."""

import os
from collections.abc import Awaitable, Callable, Mapping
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
from marketplace.discovery.application.detail import DetailAccess
from marketplace.discovery.application.search import SearchAccess
from marketplace.discovery.infrastructure.detail_runner import (
    PostgresPublicDetailRunner,
)
from marketplace.discovery.infrastructure.search_runner import (
    PostgresPublicSearchRunner,
)
from marketplace.http import runtime
from marketplace.http.discovery import (
    PublicDetailExecutor,
    PublicSearchExecutor,
    install_discovery_routes,
)
from marketplace.http.drafts import DraftEndpoints
from marketplace.http.identity import install_identity_routes
from marketplace.http.lifecycle import install_lifecycle_routes
from marketplace.http.listing_reads import install_listing_read_routes
from marketplace.http.logging import configure_http_logging
from marketplace.http.moderation import install_moderation_routes
from marketplace.http.notifications import install_notification_routes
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
from marketplace.listings.application.reads import ListingReadService
from marketplace.listings.application.revalidation import (
    ModerationNotificationRevalidationService,
)
from marketplace.listings.application.submission import ListingSubmissionService
from marketplace.listings.domain import values
from marketplace.listings.infrastructure.read_repository import (
    PostgresListingReadUnitOfWork,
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
    listing_read_service: ListingReadService | None = None,
    revalidation_service: ModerationNotificationRevalidationService | None = None,
    public_search_service: PublicSearchExecutor | None = None,
    public_detail_service: PublicDetailExecutor | None = None,
) -> FastAPI:
    app = runtime.create_http_app(lifespan)
    install_security(app, settings)
    install_identity_routes(
        app, settings, identity_service, uow_factory, moderator_grant_service
    )
    _install_listing_routes(app, settings, listing_uow_factory, listing_draft_service)
    install_moderation_routes(app, settings, submission_service, moderation_service)
    install_lifecycle_routes(app, settings, lifecycle_service)
    install_listing_read_routes(app, settings, listing_read_service)
    install_notification_routes(app, settings, revalidation_service)
    install_discovery_routes(
        app, public_search_service, detail_service=public_detail_service
    )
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
    settings: MarketplaceHttpSettings,
    engine: AsyncEngine,
    redis: Redis,
    *,
    search_access: SearchAccess | None = None,
    detail_access: DetailAccess | None = None,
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
        lifespan=partial(runtime.runtime_lifespan, engine=engine, redis=redis),
        listing_uow_factory=partial(PostgresListingDraftUnitOfWork, sessions),
        submission_service=runtime.runtime_submission_service(sessions, rate_limiter),
        moderation_service=runtime.runtime_moderation_service(sessions),
        lifecycle_service=runtime.runtime_lifecycle_service(sessions),
        listing_read_service=ListingReadService(
            partial(PostgresListingReadUnitOfWork, sessions)
        ),
        revalidation_service=runtime.runtime_revalidation_service(sessions),
        public_search_service=PostgresPublicSearchRunner(
            sessions,
            limits=rate_limiter,
            required_versions=settings.required_legal_versions,
            access=search_access,
        ),
        public_detail_service=PostgresPublicDetailRunner(
            sessions,
            limits=rate_limiter,
            required_versions=settings.required_legal_versions,
            access=detail_access,
        ),
    )
