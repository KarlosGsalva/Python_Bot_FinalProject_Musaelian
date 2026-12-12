from dataclasses import FrozenInstanceError
from typing import cast

import pytest

from marketplace.redis.client import create_redis_client
from marketplace.redis.settings import RedisSettings

URL = "MARKETPLACE_REDIS_URL"
TIMEOUT = "MARKETPLACE_REDIS_TIMEOUT_SECONDS"
VALID = "redis://marketplace_rl:private%40value@127.0.0.1:6380/0"


@pytest.mark.parametrize(
    "value",
    [
        VALID,
        "redis://marketplace_rl:private@localhost",
        "rediss://marketplace_rl:private@[::1]:65535/0",
        "redis://marketplace_rl:private@redis-test:1",
    ],
)
def test_settings_are_redacted_and_default_to_one_second(value: str) -> None:
    settings = RedisSettings.from_env({URL: value})
    assert settings == RedisSettings(value, 1.0)
    assert settings.redis_url == value
    assert "private" not in repr(settings)
    assert "marketplace_rl" not in repr(settings)
    assert not hasattr(settings, "__dict__")


@pytest.mark.parametrize("attribute", ["redis_url", "timeout_seconds"])
def test_settings_are_immutable(attribute: str) -> None:
    with pytest.raises(FrozenInstanceError):
        setattr(RedisSettings(VALID), attribute, None)


@pytest.mark.parametrize("value", ["0.125", "1", "10.0"])
def test_client_options(value: str) -> None:
    settings = RedisSettings.from_env({URL: VALID, TIMEOUT: value})
    assert settings.timeout_seconds == float(value)
    client = create_redis_client(settings)
    options = client.connection_pool.connection_kwargs
    assert options["decode_responses"] is True
    assert (
        options["socket_connect_timeout"] == options["socket_timeout"] == float(value)
    )
    assert options["username"] == "marketplace_rl"
    assert options["password"] == "private@value"
    assert options["port"] == 6380


def test_missing_url() -> None:
    with pytest.raises(ValueError) as error:
        RedisSettings.from_env({})
    assert error.value.args == (URL,)
    assert error.value.__context__ is None


@pytest.mark.parametrize(
    "value",
    [
        None,
        123,
        "",
        " ",
        "redis:",
        "redis:///0",
        "redis://localhost",
        "redis://:private@localhost",
        "redis://marketplace_rl@localhost",
        "redis://marketplace_rl:@localhost",
        "redis://marketplace_rl:private@",
        "redis://marketplace_rl:private@:6379",
        "redis://marketplace_rl:private@[broken",
        VALID.replace("127.0.0.1", "localhost\\host"),
        VALID.replace("127.0.0.1", "%2F"),
        VALID.replace("127.0.0.1", "localhost%23fragment"),
        VALID.replace("private", "%ff"),
        VALID.replace("redis:", "http:"),
        VALID.replace("redis:", "unix:"),
        VALID.replace("marketplace_rl", "gateway_fsm"),
        VALID.replace(":6380", ":0"),
        VALID.replace(":6380", ":-1"),
        VALID.replace(":6380", ":65536"),
        VALID.replace(":6380", ":private"),
        VALID.replace(":6380", ":"),
        VALID.replace("/0", "/"),
        VALID.replace("/0", "/1"),
        VALID + "?db=1",
        VALID + "#fragment",
        VALID + "?",
        VALID + "#",
        " " + VALID,
        VALID + "\n",
        VALID.replace("private", "pri\tvate"),
        VALID.replace("private", "pri\x00vate"),
        VALID.replace("private", "pri\x7fvate"),
        VALID.replace("private", "pri%0Avate"),
        VALID.replace("private", "pri%20vate"),
    ],
)
def test_invalid_url_has_no_credential_or_parser_context(value: object) -> None:
    with pytest.raises(ValueError) as error:
        RedisSettings.from_env({URL: cast(str, value)})
    assert error.value.args == (URL,)
    assert error.value.__context__ is None
    with pytest.raises(ValueError, match=f"^{URL}$"):
        RedisSettings(cast(str, value))


@pytest.mark.parametrize(
    "value",
    ["", "private", "0", "-1", "10.001", "NaN", "inf", "-inf", "1e1000", None, True],
)
def test_invalid_environment_timeout(value: object) -> None:
    with pytest.raises(ValueError) as error:
        RedisSettings.from_env({URL: VALID, TIMEOUT: cast(str, value)})
    assert error.value.args == (TIMEOUT,)
    assert error.value.__context__ is None


@pytest.mark.parametrize(
    "value", [True, False, None, "1", 0, -1, 11, float("nan"), float("inf")]
)
def test_invalid_direct_timeout(value: object) -> None:
    with pytest.raises(ValueError, match=f"^{TIMEOUT}$"):
        RedisSettings(VALID, cast(float, value))
