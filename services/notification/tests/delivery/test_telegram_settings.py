"""Tests for Notification Telegram Bot API transport settings."""

import logging

import pytest

from notification.delivery.infrastructure.telegram_settings import (
    DEFAULT_MAX_MESSAGES_PER_SECOND,
    DEFAULT_PER_CHAT_MIN_INTERVAL_SECONDS,
    DEFAULT_TELEGRAM_API_BASE_URL,
    DEFAULT_TELEGRAM_TIMEOUT_SECONDS,
    NOTIFICATION_LOG_LEVEL_VAR,
    NOTIFICATION_TELEGRAM_API_BASE_URL_VAR,
    NOTIFICATION_TELEGRAM_MAX_MESSAGES_PER_SECOND_VAR,
    NOTIFICATION_TELEGRAM_PER_CHAT_MIN_INTERVAL_VAR,
    NOTIFICATION_TELEGRAM_TIMEOUT_VAR,
    TELEGRAM_BOT_TOKEN_VAR,
    NotificationTelegramTransportSettings,
)

_VALID_TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234"


def test_from_env_uses_approved_defaults_and_redacts_repr() -> None:
    settings = NotificationTelegramTransportSettings.from_env(
        {TELEGRAM_BOT_TOKEN_VAR: _VALID_TOKEN}
    )
    assert settings.bot_token == _VALID_TOKEN
    assert settings.api_base_url == DEFAULT_TELEGRAM_API_BASE_URL
    assert settings.api_base_url == "https://api.telegram.org"
    assert settings.timeout_seconds == DEFAULT_TELEGRAM_TIMEOUT_SECONDS == 10.0
    assert settings.max_messages_per_second == DEFAULT_MAX_MESSAGES_PER_SECOND == 10.0
    assert (
        settings.per_chat_min_interval_seconds
        == DEFAULT_PER_CHAT_MIN_INTERVAL_SECONDS
        == 1.1
    )
    assert settings.log_level == logging.INFO
    rendered = repr(settings)
    assert _VALID_TOKEN not in rendered
    assert "api.telegram.org" not in rendered


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        ("https://api.telegram.org", "https://api.telegram.org"),
        ("https://api.telegram.org/", "https://api.telegram.org"),
        ("https://API.TELEGRAM.ORG/", "https://api.telegram.org"),
        ("https://api.telegram.org:443", "https://api.telegram.org"),
        ("http://127.0.0.1:8081", "http://127.0.0.1:8081"),
        ("https://127.0.0.1:8443/", "https://127.0.0.1:8443"),
        ("http://localhost:9000/", "http://localhost:9000"),
        ("http://[::1]:8081", "http://[::1]:8081"),
        ("https://[0:0:0:0:0:0:0:1]:8443", "https://[0:0:0:0:0:0:0:1]:8443"),
    ],
)
def test_api_base_url_accepts_production_and_loopback_origins(
    raw_url: str, expected: str
) -> None:
    settings = NotificationTelegramTransportSettings.from_env(
        {
            TELEGRAM_BOT_TOKEN_VAR: _VALID_TOKEN,
            NOTIFICATION_TELEGRAM_API_BASE_URL_VAR: raw_url,
        }
    )
    assert settings.api_base_url == expected


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        " ",
        "http://api.telegram.org",
        "https://api.telegram.org:8443",
        "https://api.telegram.org/bot",
        "https://api.telegram.org?x=1",
        "https://api.telegram.org#frag",
        "https://user:pass@api.telegram.org",
        "https://evil.example",
        "https://api.telegram.org.evil.example",
        "https://192.0.2.10",
        "http://127.0.0.2:8080",
        "http://127.0.0.1:8080/bot",
        "http://127.0.0.1:0",
        "http://127.0.0.1:70000",
        "https://xn--x",
        "https://a.xn--x",
        "http://127.0.0.1%00:8080",
        "https://api.telegram.org\n",
        "ftp://127.0.0.1:8080",
    ],
)
def test_api_base_url_rejects_disallowed_or_malformed_origins(bad_url: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        NotificationTelegramTransportSettings.from_env(
            {
                TELEGRAM_BOT_TOKEN_VAR: _VALID_TOKEN,
                NOTIFICATION_TELEGRAM_API_BASE_URL_VAR: bad_url,
            }
        )
    assert exc_info.value.args == (NOTIFICATION_TELEGRAM_API_BASE_URL_VAR,)


@pytest.mark.parametrize(
    "bad_token",
    [
        "",
        "   ",
        "0123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234",
        "123456:short",
        "123456:bad token with spaces 1234567890",
        "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ\n",
        "not-a-bot-token",
    ],
)
def test_bot_token_validation_is_sanitized(bad_token: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        NotificationTelegramTransportSettings.from_env(
            {TELEGRAM_BOT_TOKEN_VAR: bad_token}
        )
    assert exc_info.value.args == (TELEGRAM_BOT_TOKEN_VAR,)
    assert bad_token not in str(exc_info.value) or bad_token == ""


def test_bot_token_must_differ_from_marketplace_service_token() -> None:
    with pytest.raises(ValueError) as exc_info:
        NotificationTelegramTransportSettings.from_env(
            {
                TELEGRAM_BOT_TOKEN_VAR: _VALID_TOKEN,
                "NOTIFICATION_MARKETPLACE_SERVICE_TOKEN": _VALID_TOKEN,
            }
        )
    assert exc_info.value.args == (TELEGRAM_BOT_TOKEN_VAR,)


@pytest.mark.parametrize(
    "bad_timeout",
    ["", "0", "-1", "60.1", "nan", "inf", "10.0 ", " 10.0", "1" + "0" * 400],
)
def test_timeout_validation_rejects_invalid_strings(bad_timeout: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        NotificationTelegramTransportSettings.from_env(
            {
                TELEGRAM_BOT_TOKEN_VAR: _VALID_TOKEN,
                NOTIFICATION_TELEGRAM_TIMEOUT_VAR: bad_timeout,
            }
        )
    assert exc_info.value.args == (NOTIFICATION_TELEGRAM_TIMEOUT_VAR,)


def test_numeric_bounds_reject_bool_and_oversized_int_on_direct_init() -> None:
    for bad in (True, False, 0, -1, 61, 10**400, float("nan"), float("inf")):
        with pytest.raises(ValueError) as exc_info:
            NotificationTelegramTransportSettings(
                bot_token=_VALID_TOKEN,
                timeout_seconds=bad,  # type: ignore[arg-type]
            )
        assert exc_info.value.args == (NOTIFICATION_TELEGRAM_TIMEOUT_VAR,)


@pytest.mark.parametrize(
    "bad_rate",
    ["", "0", "1e-308", "0.09", "20.1", "-5", "nan", "inf", "1" + "0" * 400],
)
def test_max_messages_per_second_rejects_impractical_and_invalid_values(
    bad_rate: str,
) -> None:
    with pytest.raises(ValueError) as exc_info:
        NotificationTelegramTransportSettings.from_env(
            {
                TELEGRAM_BOT_TOKEN_VAR: _VALID_TOKEN,
                NOTIFICATION_TELEGRAM_MAX_MESSAGES_PER_SECOND_VAR: bad_rate,
            }
        )
    assert exc_info.value.args == (NOTIFICATION_TELEGRAM_MAX_MESSAGES_PER_SECOND_VAR,)


@pytest.mark.parametrize(
    "bad_interval",
    ["", "0", "0.0", "0.5", "0.999", "-1", "60.1", "nan", "inf", "1" + "0" * 400],
)
def test_per_chat_interval_enforces_production_minimum_one_second(
    bad_interval: str,
) -> None:
    with pytest.raises(ValueError) as exc_info:
        NotificationTelegramTransportSettings.from_env(
            {
                TELEGRAM_BOT_TOKEN_VAR: _VALID_TOKEN,
                NOTIFICATION_TELEGRAM_PER_CHAT_MIN_INTERVAL_VAR: bad_interval,
            }
        )
    assert exc_info.value.args == (NOTIFICATION_TELEGRAM_PER_CHAT_MIN_INTERVAL_VAR,)


def test_valid_custom_settings_parse_cleanly() -> None:
    settings = NotificationTelegramTransportSettings.from_env(
        {
            TELEGRAM_BOT_TOKEN_VAR: _VALID_TOKEN,
            NOTIFICATION_TELEGRAM_API_BASE_URL_VAR: "http://127.0.0.1:8090",
            NOTIFICATION_TELEGRAM_TIMEOUT_VAR: "15",
            NOTIFICATION_TELEGRAM_MAX_MESSAGES_PER_SECOND_VAR: "0.1",
            NOTIFICATION_TELEGRAM_PER_CHAT_MIN_INTERVAL_VAR: "1.0",
            NOTIFICATION_LOG_LEVEL_VAR: "warning",
        }
    )
    assert settings.timeout_seconds == 15.0
    assert settings.max_messages_per_second == 0.1
    assert settings.per_chat_min_interval_seconds == 1.0
    assert settings.log_level == logging.WARNING


def test_invalid_log_level_in_from_env() -> None:
    with pytest.raises(ValueError) as exc_info:
        NotificationTelegramTransportSettings.from_env(
            {
                TELEGRAM_BOT_TOKEN_VAR: _VALID_TOKEN,
                NOTIFICATION_LOG_LEVEL_VAR: "VERBOSE",
            }
        )
    assert exc_info.value.args == (NOTIFICATION_LOG_LEVEL_VAR,)
