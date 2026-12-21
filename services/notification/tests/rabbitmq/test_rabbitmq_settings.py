"""Unit tests for Notification RabbitMQ consumer settings."""

from __future__ import annotations

import math

import pytest

from notification.rabbitmq.settings import (
    MARKETPLACE_EVENTS_EXCHANGE,
    NOTIFICATION_LISTING_MODERATION_QUEUE,
    NOTIFICATION_RABBITMQ_TIMEOUT_VAR,
    NOTIFICATION_RABBITMQ_URL_VAR,
    NotificationRabbitMQSettings,
    validate_amqp_url,
)

_DEV_URL = "amqp://notification_consumer:devSecret123@127.0.0.1:5672/marketplace_dev"
_TEST_URL = (
    "amqps://notification_test_consumer:test%40Pass%21@[::1]:5671/marketplace_test"
)


def test_accepts_valid_dev_and_test_urls_and_redacts_repr() -> None:
    dev = NotificationRabbitMQSettings.from_env(
        {NOTIFICATION_RABBITMQ_URL_VAR: _DEV_URL}
    )
    test = NotificationRabbitMQSettings.from_env(
        {
            NOTIFICATION_RABBITMQ_URL_VAR: _TEST_URL,
            NOTIFICATION_RABBITMQ_TIMEOUT_VAR: "12.5",
        }
    )
    assert dev.rabbitmq_url == _DEV_URL
    assert dev.timeout_seconds == 5.0
    assert test.rabbitmq_url == _TEST_URL
    assert test.timeout_seconds == 12.5
    assert "devSecret123" not in repr(dev)
    assert "test" not in repr(test)
    assert NOTIFICATION_LISTING_MODERATION_QUEUE == "notification.listing_moderation.v1"
    assert MARKETPLACE_EVENTS_EXCHANGE == "marketplace.events"
    assert not hasattr(dev, "prefetch_count")


def test_accepts_default_port_and_hostname_and_int_timeout() -> None:
    url = "amqp://notification_consumer:abcDEF123@rabbitmq-broker.internal/marketplace_dev"
    settings = NotificationRabbitMQSettings(url, timeout_seconds=30)
    assert settings.rabbitmq_url == url
    assert settings.timeout_seconds == 30.0
    assert type(settings.timeout_seconds) is float


@pytest.mark.parametrize(
    "ipv6_url",
    [
        "amqp://notification_consumer:devSecret123@[0:0:0:0:0:0:0:1]:5672/marketplace_dev",
        "amqps://notification_test_consumer:testPass123@[2001:0db8::1]:5671/marketplace_test",
        "amqp://notification_consumer:devSecret123@[2001:0DB8:0000:0000::1]/marketplace_dev",
    ],
)
def test_accepts_non_canonical_ipv6_literals(ipv6_url: str) -> None:
    settings = NotificationRabbitMQSettings(ipv6_url)
    assert settings.rabbitmq_url == ipv6_url


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "http://notification_consumer:secret@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_publisher:secret@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_test_publisher:secret@127.0.0.1:5672/marketplace_test",
        "amqp://guest:guest@127.0.0.1:5672/marketplace_dev",
        "amqp://notification_consumer:secret@127.0.0.1:5672/marketplace_test",
        "amqp://notification_test_consumer:secret@127.0.0.1:5672/marketplace_dev",
        "amqp://notification_consumer:secret@127.0.0.1:5672/marketplace_dev/extra",
        "amqp://notification_consumer:secret@127.0.0.1:5672/marketplace_dev?heartbeat=10",
        "amqp://notification_consumer:secret@127.0.0.1:5672/marketplace_dev#frag",
        "amqp://notification_consumer:@127.0.0.1:5672/marketplace_dev",
        "amqp://notification_consumer:sec%ZZret@127.0.0.1:5672/marketplace_dev",
        "amqp://notification_consumer:sec%2@127.0.0.1:5672/marketplace_dev",
        "amqp://notification_consumer:sec%20ret@127.0.0.1:5672/marketplace_dev",
        "amqp://notification_consumer:sec%0Aret@127.0.0.1:5672/marketplace_dev",
        "amqp://notification_consumer:sec%00ret@127.0.0.1:5672/marketplace_dev",
        "amqp://notification_consumer:sec%C2%81ret@127.0.0.1:5672/marketplace_dev",
        "amqp://notification_consumer:sec%C3%A9ret@127.0.0.1:5672/marketplace_dev",
        "amqp://notification_consumer:sec ret@127.0.0.1:5672/marketplace_dev",
        "amqp://notification_consumer:sec\nret@127.0.0.1:5672/marketplace_dev",
        "amqp://notification_consumer:secéret@127.0.0.1:5672/marketplace_dev",
        "amqp://notification_consumer:a:b@127.0.0.1:5672/marketplace_dev",
        "amqp://notification_consumer:a@b@127.0.0.1:5672/marketplace_dev",
        "amqp://notification_consumer:secret@127.0.0.1:0/marketplace_dev",
        "amqp://notification_consumer:secret@127.0.0.1:65536/marketplace_dev",
        "amqp://notification_consumer:secret@127.0.0.1:/marketplace_dev",
        "amqp://notification_consumer:secret@127.0.0.1:abc/marketplace_dev",
        "amqp://notification_consumer:secret@xn--/marketplace_dev",
        "amqp://notification_consumer:secret@xn--x/marketplace_dev",
        "amqp://notification_consumer:secret@a|b/marketplace_dev",
        "amqp://notification_consumer:secret@name^x/marketplace_dev",
        "amqp://notification_consumer:secret@a<b/marketplace_dev",
        "amqp://notification_consumer:secret@local%20host/marketplace_dev",
        "amqp://notification_consumer:secret@999.1.1.1/marketplace_dev",
        "amqp://notification_consumer:secret@[::1/marketplace_dev",
        "amqp://notification_consumer:secret@[not-ipv6]/marketplace_dev",
        "amqp://notification_consumer:secret@[::1]extra/marketplace_dev",
    ],
)
def test_rejects_invalid_urls_with_sanitized_error(bad_url: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        NotificationRabbitMQSettings(bad_url)
    assert exc_info.value.args == (NOTIFICATION_RABBITMQ_URL_VAR,)


def test_validate_amqp_url_rejects_non_string_and_supports_custom_allowlist() -> None:
    allowed = frozenset({("marketplace_test_publisher", "marketplace_test")})
    valid = (
        "amqp://marketplace_test_publisher:okPass123@127.0.0.1:5672/marketplace_test"
    )
    assert (
        validate_amqp_url(valid, allowed_user_vhosts=allowed, key="CUSTOM_KEY") == valid
    )
    with pytest.raises(ValueError) as exc_info:
        validate_amqp_url(12345, allowed_user_vhosts=allowed, key="CUSTOM_KEY")
    assert exc_info.value.args == ("CUSTOM_KEY",)


@pytest.mark.parametrize(
    "bad_timeout",
    [
        True,
        False,
        0,
        -1,
        31,
        0.0,
        -0.5,
        30.01,
        math.nan,
        math.inf,
        -math.inf,
        10**400,
        "5.0",
    ],
)
def test_rejects_invalid_direct_timeouts(bad_timeout: object) -> None:
    with pytest.raises(ValueError) as exc_info:
        NotificationRabbitMQSettings(
            _DEV_URL,
            timeout_seconds=bad_timeout,  # ty: ignore[invalid-argument-type]
        )
    assert exc_info.value.args == (NOTIFICATION_RABBITMQ_TIMEOUT_VAR,)


@pytest.mark.parametrize(
    "raw_timeout", ["", " 5.0", "5.0\n", "nan", "inf", "0", "31", "abc", "5é"]
)
def test_rejects_invalid_env_timeouts(raw_timeout: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        NotificationRabbitMQSettings.from_env(
            {
                NOTIFICATION_RABBITMQ_URL_VAR: _DEV_URL,
                NOTIFICATION_RABBITMQ_TIMEOUT_VAR: raw_timeout,
            }
        )
    assert exc_info.value.args == (NOTIFICATION_RABBITMQ_TIMEOUT_VAR,)
