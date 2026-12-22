"""Resource lifetime and runtime listing command factories."""

from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from uuid import uuid4

from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from starlette.types import Lifespan

from marketplace.http.logging import request_correlation_id
from marketplace.identity.application.rate_limits import PreventiveRateLimitService
from marketplace.listings.application.lifecycle import ListingLifecycleService
from marketplace.listings.application.moderation import ListingModerationService
from marketplace.listings.application.revalidation import (
    ModerationNotificationRevalidationService,
)
from marketplace.listings.application.submission import ListingSubmissionService
from marketplace.listings.domain import values
from marketplace.listings.domain.eligibility import ListingAdminActionId
from marketplace.listings.infrastructure import lifecycle_repository
from marketplace.listings.infrastructure.moderation_repository import (
    PostgresModerationUnitOfWork,
)
from marketplace.listings.infrastructure.revalidation_uow import (
    PostgresNotificationRevalidationUnitOfWork,
)
from marketplace.listings.infrastructure.submission_repository import (
    PostgresListingSubmissionUnitOfWork,
)


def create_http_app(lifespan: Lifespan[FastAPI] | None) -> FastAPI:
    return FastAPI(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
        redirect_slashes=False,
    )


@asynccontextmanager
async def runtime_lifespan(
    _app: FastAPI, *, engine: AsyncEngine, redis: Redis
) -> AsyncGenerator[None]:
    async with AsyncExitStack() as cleanup:
        cleanup.push_async_callback(engine.dispose)
        cleanup.push_async_callback(redis.aclose)
        yield


def runtime_submission_service(
    sessions: async_sessionmaker[AsyncSession], rate_limiter: PreventiveRateLimitService
) -> ListingSubmissionService:
    return ListingSubmissionService(
        partial(PostgresListingSubmissionUnitOfWork, sessions),
        clock=lambda: datetime.now(UTC),
        submission_id_factory=lambda: values.SubmissionId(uuid4()),
        rate_limiter=rate_limiter,
    )


def runtime_lifecycle_service(
    sessions: async_sessionmaker[AsyncSession],
) -> ListingLifecycleService:
    return ListingLifecycleService(
        lambda: lifecycle_repository.PostgresListingLifecycleUnitOfWork(
            sessions, correlation_id=request_correlation_id()
        ),
        clock=lambda: datetime.now(UTC),
        audit_id_factory=lambda: ListingAdminActionId(uuid4()),
    )


def runtime_moderation_service(
    sessions: async_sessionmaker[AsyncSession],
) -> ListingModerationService:
    return ListingModerationService(
        lambda: PostgresModerationUnitOfWork(
            sessions, correlation_id=request_correlation_id()
        ),
        clock=lambda: datetime.now(UTC),
        decision_id_factory=lambda: values.ModerationDecisionId(uuid4()),
    )


def runtime_revalidation_service(
    sessions: async_sessionmaker[AsyncSession],
) -> ModerationNotificationRevalidationService:
    return ModerationNotificationRevalidationService(
        partial(PostgresNotificationRevalidationUnitOfWork, sessions)
    )
