"""Compose the polling Gateway without opening network connections."""

from contextlib import AsyncExitStack
from dataclasses import InitVar, dataclass, field

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.redis import RedisStorage
from redis.asyncio import Redis

from telegram_gateway.bot.admin_listings_handlers import create_admin_listings_router
from telegram_gateway.bot.draft_handlers import create_draft_router
from telegram_gateway.bot.entry_handlers import create_entry_router
from telegram_gateway.bot.fsm import create_fsm_storage
from telegram_gateway.bot.listing_moderation_handlers import (
    create_listing_moderation_router,
)
from telegram_gateway.bot.moderator_handlers import create_moderator_router
from telegram_gateway.bot.owner_listings_handlers import create_owner_listings_router
from telegram_gateway.bot.profile_handlers import create_profile_router
from telegram_gateway.bot.runtime_routers import (
    create_bot,
    create_dispatcher,
)
from telegram_gateway.bot.settings import GatewayRuntimeSettings
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.application.moderators import (
    ModeratorAdminInteractionService,
)
from telegram_gateway.identity.application.profile import ProfileInteractionService
from telegram_gateway.identity.infrastructure.http_client import (
    HttpIdentityGatewayClient,
)
from telegram_gateway.identity.infrastructure.moderator_client import (
    HttpModeratorAdminGatewayClient,
)
from telegram_gateway.identity.infrastructure.profile_client import (
    HttpProfileGatewayClient,
)
from telegram_gateway.listings.application.drafts import ListingDraftInteractionService
from telegram_gateway.listings.application.lifecycle import (
    ListingLifecycleInteractionService,
)
from telegram_gateway.listings.application.moderation import (
    ListingModerationInteractionService,
)
from telegram_gateway.listings.infrastructure.draft_client import (
    HttpListingDraftGatewayClient,
)
from telegram_gateway.listings.infrastructure.lifecycle_client import (
    HttpListingLifecycleGatewayClient as LifecycleClient,
)
from telegram_gateway.listings.infrastructure.moderation_client import (
    HttpListingModerationGatewayClient as ModerationClient,
)
from telegram_gateway.listings.infrastructure.submission_client import (
    HttpListingSubmissionGatewayClient as SubmissionClient,
)
from telegram_gateway.redis.client import (
    check_gateway_redis_connection,
    create_gateway_redis_client,
)


@dataclass(slots=True)
class GatewayRuntime:
    """Owns the clients, including any supplied by the caller."""

    settings: GatewayRuntimeSettings
    bot: Bot
    storage: RedisStorage
    redis: Redis
    identity_client: HttpIdentityGatewayClient
    profile_client: HttpProfileGatewayClient
    moderator_client: HttpModeratorAdminGatewayClient
    draft_client: HttpListingDraftGatewayClient
    submission_client: SubmissionClient
    listing_moderation_client: ModerationClient
    lifecycle_client: InitVar[LifecycleClient | None] = None
    listing_lifecycle_client: LifecycleClient = field(init=False)
    dispatcher: Dispatcher = field(init=False)
    entry_service: EntryInteractionService = field(init=False)
    profile_service: ProfileInteractionService = field(init=False)
    moderator_service: ModeratorAdminInteractionService = field(init=False)
    draft_service: ListingDraftInteractionService = field(init=False)
    listing_moderation_service: ListingModerationInteractionService = field(init=False)
    listing_lifecycle_service: ListingLifecycleInteractionService = field(init=False)

    def __post_init__(self, lifecycle_client: LifecycleClient | None) -> None:
        self.entry_service = EntryInteractionService(self.identity_client)
        self.profile_service = ProfileInteractionService(
            self.profile_client,
            required_disclosure_version=self.settings.disclosure_consent_version,
        )
        self.moderator_service = ModeratorAdminInteractionService(
            self.identity_client, self.moderator_client
        )
        self.draft_service = ListingDraftInteractionService(
            self.draft_client, submission_port=self.submission_client
        )
        self.listing_moderation_service = ListingModerationInteractionService(
            self.listing_moderation_client
        )
        self.listing_lifecycle_client = lifecycle_client or LifecycleClient(
            self.settings.marketplace
        )
        self.listing_lifecycle_service = ListingLifecycleInteractionService(
            self.listing_lifecycle_client
        )
        self.dispatcher = _create_dispatcher(self)

    async def check_dependencies(self) -> None:
        await check_gateway_redis_connection(self.redis)

    async def aclose(self) -> None:
        async with AsyncExitStack() as stack:
            stack.push_async_callback(self.bot.session.close)
            stack.push_async_callback(self.identity_client.aclose)
            stack.push_async_callback(self.profile_client.aclose)
            stack.push_async_callback(self.moderator_client.aclose)
            stack.push_async_callback(self.draft_client.aclose)
            stack.push_async_callback(self.submission_client.aclose)
            stack.push_async_callback(self.listing_moderation_client.aclose)
            stack.push_async_callback(self.listing_lifecycle_client.aclose)
            stack.push_async_callback(self.storage.close)

    async def run_polling(self, *, allowed_updates: list[str] | None = None) -> None:
        try:
            await self.check_dependencies()
            await self.dispatcher.start_polling(
                self.bot, allowed_updates=allowed_updates
            )
        finally:
            await self.aclose()


def _create_dispatcher(runtime: GatewayRuntime) -> Dispatcher:
    dispatcher = create_dispatcher(runtime.storage)
    dispatcher.include_routers(
        create_profile_router(
            runtime.profile_service, runtime.entry_service, runtime.settings
        ),
        create_moderator_router(
            runtime.moderator_service, runtime.entry_service, runtime.settings
        ),
        create_owner_listings_router(
            runtime.listing_lifecycle_client,
            runtime.listing_lifecycle_service,
            runtime.draft_service,
            runtime.entry_service,
        ),
        create_draft_router(runtime.draft_service, runtime.entry_service),
        create_listing_moderation_router(
            runtime.listing_moderation_service,
            runtime.entry_service,
            enable_admin_lookup=True,
        ),
        create_admin_listings_router(
            runtime.listing_lifecycle_client,
            runtime.listing_lifecycle_service,
            runtime.entry_service,
        ),
        create_entry_router(runtime.entry_service, runtime.settings),
    )
    return dispatcher


def create_gateway_runtime(
    settings: GatewayRuntimeSettings,
    *,
    bot: Bot | None = None,
    redis: Redis | None = None,
    identity_client: HttpIdentityGatewayClient | None = None,
    profile_client: HttpProfileGatewayClient | None = None,
    moderator_client: HttpModeratorAdminGatewayClient | None = None,
    draft_client: HttpListingDraftGatewayClient | None = None,
    submission_client: SubmissionClient | None = None,
    listing_moderation_client: ModerationClient | None = None,
    listing_lifecycle_client: LifecycleClient | None = None,
) -> GatewayRuntime:
    redis = redis if redis is not None else create_gateway_redis_client(settings.redis)
    marketplace = settings.marketplace
    return GatewayRuntime(
        settings=settings,
        bot=bot if bot is not None else create_bot(settings),
        storage=create_fsm_storage(redis, settings.redis),
        redis=redis,
        identity_client=identity_client or HttpIdentityGatewayClient(marketplace),
        profile_client=profile_client or HttpProfileGatewayClient(marketplace),
        moderator_client=moderator_client
        or HttpModeratorAdminGatewayClient(marketplace),
        draft_client=draft_client or HttpListingDraftGatewayClient(marketplace),
        submission_client=submission_client or SubmissionClient(marketplace),
        listing_moderation_client=listing_moderation_client
        or ModerationClient(marketplace),
        lifecycle_client=listing_lifecycle_client,
    )
