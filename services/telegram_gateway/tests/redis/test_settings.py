import ast
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import cast

import pytest

from telegram_gateway.redis.client import create_gateway_redis_client
from telegram_gateway.redis.settings import GatewayRedisSettings

URL = "GATEWAY_REDIS_URL"
TIMEOUT = "GATEWAY_REDIS_TIMEOUT_SECONDS"
TTL = "GATEWAY_FSM_TTL_SECONDS"
VALID = "redis://gateway_fsm:private%40value@127.0.0.1:6380/0"


@pytest.mark.parametrize(
    "value",
    [
        VALID,
        "redis://gateway_fsm:private@localhost",
        "rediss://gateway_fsm:private@[::1]:65535/0",
        "redis://gateway_fsm:private@redis-dev:1",
    ],
)
def test_defaults_and_redaction(value: str) -> None:
    settings = GatewayRedisSettings.from_env({URL: value})
    assert settings.redis_url == value
    assert settings.timeout_seconds == 1.0
    assert settings.fsm_ttl_seconds == 86400
    assert settings.key_prefix == "gateway:fsm"
    assert "private" not in repr(settings)
    assert "gateway_fsm" not in repr(settings)
    assert not hasattr(settings, "__dict__")


@pytest.mark.parametrize(
    "name", ["redis_url", "timeout_seconds", "fsm_ttl_seconds", "key_prefix"]
)
def test_frozen_settings(name: str) -> None:
    with pytest.raises(FrozenInstanceError):
        setattr(GatewayRedisSettings(VALID), name, None)


@pytest.mark.parametrize(("timeout", "ttl"), [("0.125", "60"), ("10.0", "604800")])
def test_overrides(timeout: str, ttl: str) -> None:
    settings = GatewayRedisSettings.from_env({URL: VALID, TIMEOUT: timeout, TTL: ttl})
    assert settings == GatewayRedisSettings(VALID, float(timeout), int(ttl))
    assert type(settings.fsm_ttl_seconds) is int


def test_missing_url_does_not_fall_back_to_process_or_test_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(URL, VALID)
    with pytest.raises(ValueError, match=f"^{URL}$"):
        GatewayRedisSettings.from_env({"GATEWAY_TEST_REDIS_URL": VALID})


@pytest.mark.parametrize(
    "value",
    [
        None,
        123,
        "",
        "redis://localhost",
        "redis://:private@localhost",
        "redis://gateway_fsm@localhost",
        "redis://gateway_fsm:@localhost",
        "redis://gateway_fsm:private@",
        "redis://gateway_fsm:private@:6379",
        "redis://gateway_fsm:private@[broken",
        VALID.replace("redis:", "http:"),
        VALID.replace("redis:", "unix:"),
        VALID.replace("gateway_fsm", "marketplace_rl"),
        VALID.replace("gateway_fsm", "default"),
        VALID.replace("gateway_fsm", "Gateway_fsm"),
        VALID.replace("127.0.0.1", "localhost\\host"),
        VALID.replace("127.0.0.1", "%2F"),
        VALID.replace("127.0.0.1", "localhost%40other"),
        *(
            VALID.replace(":6380", port)
            for port in (":", ":0", ":-1", ":65536", ":bad")
        ),
        *(VALID + suffix for suffix in ("?", "?db=1", "#", "#fragment", "\n")),
        VALID.replace("/0", "/"),
        VALID.replace("/0", "/1"),
        " " + VALID,
        "\x00" + VALID,
        *(
            VALID.replace("private", char)
            for char in (
                " ",
                "\t",
                "\r",
                "\x00",
                "\x7f",
                "%00",
                "%20",
                "%0A",
                "%23",
                "%3F",
                "%ff",
            )
        ),
    ],
)
def test_invalid_url(value: object) -> None:
    with pytest.raises(ValueError) as error:
        GatewayRedisSettings.from_env({URL: cast(str, value)})
    assert error.value.args == (URL,)
    assert error.value.__context__ is None
    with pytest.raises(ValueError, match=f"^{URL}$"):
        GatewayRedisSettings(cast(str, value))


@pytest.mark.parametrize(
    "value",
    ["", "private", "0", "-1", "10.001", "NaN", "inf", "-inf", "1e1000", None, True],
)
def test_invalid_timeout(value: object) -> None:
    with pytest.raises(ValueError) as error:
        GatewayRedisSettings.from_env({URL: VALID, TIMEOUT: cast(str, value)})
    assert error.value.args == (TIMEOUT,)
    assert error.value.__context__ is None


@pytest.mark.parametrize(
    "value",
    [
        "",
        "private",
        "0",
        "59",
        "-60",
        "+60",
        " 60",
        "60 ",
        "60.0",
        "6_0",
        "６０",
        "604801",
        pytest.param("9" * 5000, id="oversized-integer"),
        None,
        True,
    ],
)
def test_invalid_ttl(value: object) -> None:
    with pytest.raises(ValueError) as error:
        GatewayRedisSettings.from_env({URL: VALID, TTL: cast(str, value)})
    assert error.value.args == (TTL,)
    assert error.value.__context__ is None


@pytest.mark.parametrize("value", [True, None, "1", 0, 11, float("nan"), float("inf")])
def test_invalid_direct_timeout(value: object) -> None:
    with pytest.raises(ValueError, match=f"^{TIMEOUT}$"):
        GatewayRedisSettings(VALID, timeout_seconds=cast(float, value))


@pytest.mark.parametrize("value", [True, None, "60", 60.0, 59, 604801])
def test_invalid_direct_ttl(value: object) -> None:
    with pytest.raises(ValueError, match=f"^{TTL}$"):
        GatewayRedisSettings(VALID, fsm_ttl_seconds=cast(int, value))


@pytest.mark.parametrize("layer", ["domain", "application"])
def test_identity_core_imports(layer: str) -> None:
    identity = Path(__file__).resolve().parents[2] / "src/telegram_gateway/identity"
    paths = list((identity / layer).rglob("*.py"))
    assert paths
    for path in paths:
        for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
            if isinstance(node, ast.Import | ast.ImportFrom):
                names = [alias.name for alias in node.names]
                if isinstance(node, ast.ImportFrom) and node.module:
                    names.append(node.module)
                for name in names:
                    assert {"redis", "marketplace"}.isdisjoint(name.split(".")), (
                        f"{path}:{node.lineno}"
                    )


def test_async_client_options() -> None:
    settings = GatewayRedisSettings.from_env({URL: VALID, TIMEOUT: "0.125"})
    client = create_gateway_redis_client(settings)
    options = client.connection_pool.connection_kwargs
    assert options["decode_responses"] is True
    assert options["socket_connect_timeout"] == options["socket_timeout"] == 0.125
    assert options["username"] == "gateway_fsm"
    assert options["password"] == "private@value"
    assert options["host"] == "127.0.0.1"
    assert options["port"] == 6380
    assert options["db"] == 0
