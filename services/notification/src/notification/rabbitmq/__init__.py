"""RabbitMQ configuration for the Notification service."""

from notification.rabbitmq.settings import (
    MARKETPLACE_EVENTS_EXCHANGE,
    NOTIFICATION_LISTING_MODERATION_QUEUE,
    NOTIFICATION_RABBITMQ_TIMEOUT_VAR,
    NOTIFICATION_RABBITMQ_URL_VAR,
    NotificationRabbitMQSettings,
    validate_amqp_url,
)

__all__ = [
    "MARKETPLACE_EVENTS_EXCHANGE",
    "NOTIFICATION_LISTING_MODERATION_QUEUE",
    "NOTIFICATION_RABBITMQ_TIMEOUT_VAR",
    "NOTIFICATION_RABBITMQ_URL_VAR",
    "NotificationRabbitMQSettings",
    "validate_amqp_url",
]
