"""Operator bootstrap validation and sanitized failures without a database."""

from unittest.mock import AsyncMock, patch

import pytest

from marketplace.identity import bootstrap
from marketplace.identity.application.ports import (
    ConcurrentIdentityUpdateError,
    UnregisteredUserError,
)
from marketplace.identity.domain.permissions import SuperModeratorAlreadyExistsError
from marketplace.identity.domain.values import IdentityValidationError, TelegramUserId

OWNER_KEY = "MARKETPLACE_SUPER_MODERATOR_TELEGRAM_USER_ID"


@pytest.mark.parametrize("value", ["1", "1234567890123", "00123"])
def test_parse_owner(value: str) -> None:
    assert bootstrap.parse_owner_telegram_user_id({OWNER_KEY: value}) == TelegramUserId(
        int(value)
    )


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        " ",
        "0",
        "000",
        "-1",
        "+1",
        " 1",
        "1 ",
        "1\n",
        "1_2",
        "1.0",
        "١",
        "２",
        "secret",
        "9" * 5000,
    ],
)
def test_invalid_owner_precedes_database_configuration(
    value: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    env = {} if value is None else {OWNER_KEY: value}
    with pytest.raises(IdentityValidationError) as error:
        bootstrap.parse_owner_telegram_user_id(env)
    assert "secret" not in str(error.value)
    with patch.object(bootstrap.DatabaseSettings, "from_env") as settings:
        assert bootstrap.main(env) == 1
        settings.assert_not_called()
    output = capsys.readouterr()
    assert not output.out and output.err
    assert "secret" not in output.err and "Traceback" not in output.err


def test_bad_database_configuration(capsys: pytest.CaptureFixture[str]) -> None:
    env = {OWNER_KEY: "123", "MARKETPLACE_DATABASE_URL": "malformed-secret"}
    assert bootstrap.main(env) == 1
    output = capsys.readouterr()
    assert not output.out and output.err
    for private in ("MARKETPLACE_DATABASE_URL", "secret", "Traceback", "123"):
        assert private not in output.err


@pytest.mark.parametrize(
    "error",
    [
        UnregisteredUserError,
        SuperModeratorAlreadyExistsError,
        ConcurrentIdentityUpdateError,
        OSError,
    ],
)
def test_cli_sanitizes_errors(
    error: type[Exception], capsys: pytest.CaptureFixture[str]
) -> None:
    with patch.object(
        bootstrap, "run_bootstrap", AsyncMock(side_effect=error("secret"))
    ):
        assert bootstrap.main({}) == 1
    output = capsys.readouterr()
    assert not output.out and output.err
    assert "secret" not in output.err and "Traceback" not in output.err
