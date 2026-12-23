"""Validated composite runtime settings for Notification delivery composition."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Self

from notification.db.settings import NotificationDatabaseSettings
from notification.delivery.domain import values as v
from notification.delivery.infrastructure.revalidation_settings import (
    NotificationMarketplaceClientSettings,
)
from notification.delivery.infrastructure.telegram_settings import (
    NotificationTelegramTransportSettings,
)
from notification.rabbitmq.settings import NotificationRabbitMQSettings


@dataclass(frozen=True, slots=True)
class NotificationRuntimeSettings:
    """Validated settings for composing Notification consumer and delivery worker."""

    database: NotificationDatabaseSettings
    rabbitmq: NotificationRabbitMQSettings
    marketplace: NotificationMarketplaceClientSettings
    telegram: NotificationTelegramTransportSettings
    worker_id: str = "notification-worker"
    lease_duration: timedelta = timedelta(seconds=30)
    attempt_lease_duration: timedelta = timedelta(seconds=60)

    def __post_init__(self) -> None:
        v.require_type(self.database, NotificationDatabaseSettings)
        v.require_type(self.rabbitmq, NotificationRabbitMQSettings)
        v.require_type(self.marketplace, NotificationMarketplaceClientSettings)
        v.require_type(self.telegram, NotificationTelegramTransportSettings)
        v.require_machine_code(self.worker_id)
        for dur in (self.lease_duration, self.attempt_lease_duration):
            v.require_type(dur, timedelta)
            v.require(dur > timedelta(0))

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str],
        *,
        worker_id: str = "notification-worker",
        lease_duration: timedelta = timedelta(seconds=30),
        attempt_lease_duration: timedelta = timedelta(seconds=60),
    ) -> Self:
        return cls(
            database=NotificationDatabaseSettings.from_env(environ),
            rabbitmq=NotificationRabbitMQSettings.from_env(environ),
            marketplace=NotificationMarketplaceClientSettings.from_env(environ),
            telegram=NotificationTelegramTransportSettings.from_env(environ),
            worker_id=worker_id,
            lease_duration=lease_duration,
            attempt_lease_duration=attempt_lease_duration,
        )
