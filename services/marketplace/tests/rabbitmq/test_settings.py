"""Fail-fast validation and URL-parser agreement for Marketplace RabbitMQ settings."""

from dataclasses import FrozenInstanceError

import pytest
from yarl import URL

from marketplace.rabbitmq.settings import (
    MARKETPLACE_RABBITMQ_TIMEOUT_VAR,
    MARKETPLACE_RABBITMQ_URL_VAR,
    MarketplaceRabbitMQSettings,
)

DEV_URL = "amqp://marketplace_publisher:dev_secret@127.0.0.1:5672/marketplace_dev"
TEST_URL = (
    "amqp://marketplace_test_publisher:test_secret@127.0.0.1:5672/marketplace_test"
)


def test_valid_dev_test_tls_ipv6_and_encoded_passwords() -> None:
    dev = MarketplaceRabbitMQSettings.from_env({MARKETPLACE_RABBITMQ_URL_VAR: DEV_URL})
    assert dev.rabbitmq_url == DEV_URL
    assert dev.timeout_seconds == 5.0
    assert "dev_secret" not in repr(dev)
    assert not hasattr(dev, "__dict__")
    with pytest.raises(FrozenInstanceError):
        dev.timeout_seconds = 1.0  # ty: ignore[invalid-assignment]

    encoded = (
        "amqps://marketplace_test_publisher:p%40ss%3Aword@[::1]:5671/marketplace_test"
    )
    loaded = MarketplaceRabbitMQSettings.from_env(
        {
            MARKETPLACE_RABBITMQ_URL_VAR: encoded,
            MARKETPLACE_RABBITMQ_TIMEOUT_VAR: "12.5",
        }
    )
    assert loaded.rabbitmq_url == encoded
    assert loaded.timeout_seconds == 12.5
    parsed = URL(loaded.rabbitmq_url)
    assert parsed.user == "marketplace_test_publisher"
    assert parsed.password == "p@ss:word"
    assert parsed.host == "::1"
    assert parsed.port == 5671
    assert parsed.path == "/marketplace_test"

    default_port = MarketplaceRabbitMQSettings(
        "amqp://marketplace_publisher:secret@localhost/marketplace_dev"
    )
    assert URL(default_port.rabbitmq_url).port is None


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "http://marketplace_publisher:secret@127.0.0.1:5672/marketplace_dev",
        "redis://marketplace_publisher:secret@127.0.0.1:5672/marketplace_dev",
        "amqp://guest:guest@127.0.0.1:5672/",
        "amqp://guest:guest@127.0.0.1:5672/marketplace_dev",
        "amqp://notification_consumer:secret@127.0.0.1:5672/marketplace_dev",
        "amqp://notification_test_consumer:secret@127.0.0.1:5672/marketplace_test",
        "amqp://marketplace_publisher:secret@127.0.0.1:5672/marketplace_test",
        "amqp://marketplace_test_publisher:secret@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_publisher:secret@127.0.0.1:5672/",
        "amqp://marketplace_publisher:secret@127.0.0.1:5672",
        "amqp://marketplace_publisher:secret@127.0.0.1:5672/marketplace_dev/extra",
        "amqp://marketplace_publisher:secret@127.0.0.1:5672/%2F",
        "amqp://marketplace_publisher:@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_publisher@127.0.0.1:5672/marketplace_dev",
        "amqp://:secret@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_publisher:a:b@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_publisher:a@b@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_publisher:bad%@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_publisher:bad%2@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_publisher:bad%ZZ@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_publisher:%FF@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_publisher:has space@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_publisher:has%20space@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_publisher:has%0Aline@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_publisher:has%00null@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_publisher:has%7Fdel@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_publisher:has%C2%81ctrl@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_publisher:café@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_publisher:пароль@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_publisher:caf%C3%A9@127.0.0.1:5672/marketplace_dev",
        "amqp://marketplace_publisher:secret@café.local:5672/marketplace_dev",
        "amqp://marketplace_publisher:secret@local%20host:5672/marketplace_dev",
        "amqp://marketplace_publisher:secret@local%0Ahost:5672/marketplace_dev",
        "amqp://marketplace_publisher:secret@xn--:5672/marketplace_dev",
        "amqp://marketplace_publisher:secret@xn--x:5672/marketplace_dev",
        "amqp://marketplace_publisher:secret@a|b:5672/marketplace_dev",
        "amqp://marketplace_publisher:secret@name^x:5672/marketplace_dev",
        "amqp://marketplace_publisher:secret@a<b:5672/marketplace_dev",
        "amqp://marketplace_publisher:secret@a..b:5672/marketplace_dev",
        "amqp://marketplace_publisher:secret@-bad:5672/marketplace_dev",
        "amqp://marketplace_publisher:secret@bad-:5672/marketplace_dev",
        "amqp://marketplace_publisher:secret@[not-ipv6]:5672/marketplace_dev",
        "amqp://marketplace_publisher:secret@:5672/marketplace_dev",
        "amqp://marketplace_publisher:secret@127.0.0.1:/marketplace_dev",
        "amqp://marketplace_publisher:secret@127.0.0.1:0/marketplace_dev",
        "amqp://marketplace_publisher:secret@127.0.0.1:65536/marketplace_dev",
        "amqp://marketplace_publisher:secret@[::1:5672/marketplace_dev",
        "amqp://marketplace_publisher:secret@127.0.0.1:5672/marketplace_dev?heartbeat=10",
        "amqp://marketplace_publisher:secret@127.0.0.1:5672/marketplace_dev#frag",
        "amqp://marketplace%5Fpublisher:secret@127.0.0.1:5672/marketplace_dev",
    ],
)
def test_rejects_invalid_urls_with_sanitized_error(bad_url: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        MarketplaceRabbitMQSettings.from_env({MARKETPLACE_RABBITMQ_URL_VAR: bad_url})
    assert exc_info.value.args == (MARKETPLACE_RABBITMQ_URL_VAR,)
    with pytest.raises(ValueError) as direct_exc:
        MarketplaceRabbitMQSettings(bad_url)
    assert direct_exc.value.args == (MARKETPLACE_RABBITMQ_URL_VAR,)


@pytest.mark.parametrize(
    "bad_timeout",
    ["", "0", "-1", "30.1", "1e400", "nan", "inf", "-inf", "abc", "5\n"],
)
def test_rejects_invalid_env_timeouts(bad_timeout: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        MarketplaceRabbitMQSettings.from_env(
            {
                MARKETPLACE_RABBITMQ_URL_VAR: DEV_URL,
                MARKETPLACE_RABBITMQ_TIMEOUT_VAR: bad_timeout,
            }
        )
    assert exc_info.value.args == (MARKETPLACE_RABBITMQ_TIMEOUT_VAR,)


@pytest.mark.parametrize(
    "bad_timeout",
    [True, False, 0, -0.5, 30.01, 10**400, -(10**400), float("nan"), float("inf"), "5"],
)
def test_rejects_invalid_direct_timeouts(bad_timeout: object) -> None:
    with pytest.raises(ValueError) as exc_info:
        MarketplaceRabbitMQSettings(TEST_URL, bad_timeout)  # ty: ignore[invalid-argument-type]
    assert exc_info.value.args == (MARKETPLACE_RABBITMQ_TIMEOUT_VAR,)


def test_f6_fixture_validation_guards_test_pair() -> None:
    import importlib.util
    from pathlib import Path

    conftest_path = Path(__file__).resolve().with_name("conftest.py")
    spec = importlib.util.spec_from_file_location("rmq_conftest", conftest_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    validate = module.validate_test_rabbitmq_pair

    con_ok = (
        "amqp://notification_test_consumer:con_secret@127.0.0.1:5672/marketplace_test"
    )
    assert validate({}) is None
    pair = validate(
        {
            "MARKETPLACE_TEST_RABBITMQ_URL": TEST_URL,
            "NOTIFICATION_TEST_RABBITMQ_URL": con_ok,
        }
    )
    assert pair is not None and pair.consumer_url == con_ok

    for bad_env in [
        {"MARKETPLACE_TEST_RABBITMQ_URL": TEST_URL},
        {"NOTIFICATION_TEST_RABBITMQ_URL": con_ok},
        {
            "MARKETPLACE_TEST_RABBITMQ_URL": DEV_URL,
            "NOTIFICATION_TEST_RABBITMQ_URL": con_ok,
        },
        {
            "MARKETPLACE_TEST_RABBITMQ_URL": "amqp://marketplace_test_publisher:pw@192.0.2.10:5672/marketplace_test",
            "NOTIFICATION_TEST_RABBITMQ_URL": "amqp://notification_test_consumer:pw@192.0.2.10:5672/marketplace_test",
        },
        {
            "MARKETPLACE_TEST_RABBITMQ_URL": TEST_URL,
            "NOTIFICATION_TEST_RABBITMQ_URL": "amqp://notification_test_consumer:pw@127.0.0.1:5673/marketplace_test",
        },
        {
            "MARKETPLACE_TEST_RABBITMQ_URL": TEST_URL,
            "NOTIFICATION_TEST_RABBITMQ_URL": "amqp://notification_consumer:pw@127.0.0.1:5672/marketplace_dev",
        },
        {
            "MARKETPLACE_TEST_RABBITMQ_URL": TEST_URL,
            "NOTIFICATION_TEST_RABBITMQ_URL": "amqp://notification_test_consumer:bad%ZZ@127.0.0.1:5672/marketplace_test",
        },
        {
            "MARKETPLACE_TEST_RABBITMQ_URL": TEST_URL,
            "NOTIFICATION_TEST_RABBITMQ_URL": "amqp://notification_test_consumer:bad%00@127.0.0.1:5672/marketplace_test",
        },
        {
            "MARKETPLACE_TEST_RABBITMQ_URL": TEST_URL,
            "NOTIFICATION_TEST_RABBITMQ_URL": "amqp://notification_test_consumer:bad%20pw@127.0.0.1:5672/marketplace_test",
        },
        {
            "MARKETPLACE_TEST_RABBITMQ_URL": TEST_URL,
            "NOTIFICATION_TEST_RABBITMQ_URL": "amqp://notification_test_consumer:bad pw@127.0.0.1:5672/marketplace_test",
        },
        {
            "MARKETPLACE_TEST_RABBITMQ_URL": TEST_URL,
            "NOTIFICATION_TEST_RABBITMQ_URL": "amqp://notification_test_consumer:bad\npw@127.0.0.1:5672/marketplace_test",
        },
        {
            "MARKETPLACE_TEST_RABBITMQ_URL": TEST_URL,
            "NOTIFICATION_TEST_RABBITMQ_URL": "amqp://notification_test_consumer:a:b@127.0.0.1:5672/marketplace_test",
        },
        {
            "MARKETPLACE_TEST_RABBITMQ_URL": TEST_URL,
            "NOTIFICATION_TEST_RABBITMQ_URL": "amqp://notification_test_consumer:a@b@127.0.0.1:5672/marketplace_test",
        },
    ]:
        with pytest.raises(ValueError):
            validate(bad_env)
