"""Composition and lifecycle of the polling Gateway."""

from contextlib import AsyncExitStack
from dataclasses import dataclass, field

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.fsm.storage.redis import RedisStorage
from redis.asyncio import Redis

from telegram_gateway.bot.draft_handlers import create_draft_router
from telegram_gateway.bot.entry_handlers import create_entry_router
from telegram_gateway.bot.fsm import create_fsm_storage
from telegram_gateway.bot.listing_moderation_handlers import (
    create_listing_moderation_router,
)
from telegram_gateway.bot.middleware import log_update, pace_replies
from telegram_gateway.bot.moderator_handlers import create_moderator_router
from telegram_gateway.bot.profile_handlers import create_profile_router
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
from telegram_gateway.listings.application.moderation import (
    ListingModerationInteractionService,
)
from telegram_gateway.listings.infrastructure.draft_client import (
    HttpListingDraftGatewayClient,
)
from telegram_gateway.listings.infrastructure.moderation_client import (
    HttpListingModerationGatewayClient,
)
from telegram_gateway.listings.infrastructure.submission_client import (
    HttpListingSubmissionGatewayClient,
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
    submission_client: HttpListingSubmissionGatewayClient
    listing_moderation_client: HttpListingModerationGatewayClient
    dispatcher: Dispatcher = field(init=False)
    entry_service: EntryInteractionService = field(init=False)
    profile_service: ProfileInteractionService = field(init=False)
    moderator_service: ModeratorAdminInteractionService = field(init=False)
    draft_service: ListingDraftInteractionService = field(init=False)
    listing_moderation_service: ListingModerationInteractionService = field(init=False)

    def __post_init__(self) -> None:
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
            stack.push_async_callback(self.storage.close)

    async def run_polling(self, *, allowed_updates: list[str] | None = None) -> None:
        try:
            await self.check_dependencies()
            await self.dispatcher.start_polling(
                self.bot, allowed_updates=allowed_updates
            )
        finally:
            await self.aclose()


def _create_bot(settings: GatewayRuntimeSettings) -> Bot:
    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    bot.session.middleware.register(pace_replies)
    return bot


def _create_dispatcher(runtime: GatewayRuntime) -> Dispatcher:
    dispatcher = Dispatcher(
        storage=runtime.storage, events_isolation=SimpleEventIsolation()
    )
    # Wrap the initial state read as well as the handlers.
    dispatcher.update.outer_middleware.unregister(dispatcher.fsm)
    dispatcher.update.outer_middleware(log_update)
    dispatcher.update.outer_middleware(dispatcher.fsm)
    dispatcher.include_router(
        create_profile_router(
            runtime.profile_service, runtime.entry_service, runtime.settings
        )
    )
    dispatcher.include_router(
        create_moderator_router(
            runtime.moderator_service, runtime.entry_service, runtime.settings
        )
    )
    dispatcher.include_router(
        create_draft_router(runtime.draft_service, runtime.entry_service)
    )
    dispatcher.include_router(
        create_listing_moderation_router(
            runtime.listing_moderation_service, runtime.entry_service
        )
    )
    dispatcher.include_router(
        create_entry_router(runtime.entry_service, runtime.settings)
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
    submission_client: HttpListingSubmissionGatewayClient | None = None,
    listing_moderation_client: HttpListingModerationGatewayClient | None = None,
) -> GatewayRuntime:
    """Build the Gateway without opening network connections."""
    redis = redis if redis is not None else create_gateway_redis_client(settings.redis)
    marketplace = settings.marketplace
    return GatewayRuntime(
        settings=settings,
        bot=bot if bot is not None else _create_bot(settings),
        storage=create_fsm_storage(redis, settings.redis),
        redis=redis,
        identity_client=identity_client or HttpIdentityGatewayClient(marketplace),
        profile_client=profile_client or HttpProfileGatewayClient(marketplace),
        moderator_client=moderator_client
        or HttpModeratorAdminGatewayClient(marketplace),
        draft_client=draft_client or HttpListingDraftGatewayClient(marketplace),
        submission_client=submission_client
        or HttpListingSubmissionGatewayClient(marketplace),
        listing_moderation_client=listing_moderation_client
        or HttpListingModerationGatewayClient(marketplace),
    )
