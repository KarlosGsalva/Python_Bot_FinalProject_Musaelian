"""Verify static metadata of built application images without starting containers."""

from __future__ import annotations

import json

from inputs import require
from inventory import Command, Resource, inventory_command
from processes import Failure

EXPECTED_ENV = {
    "PATH": "/opt/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONUNBUFFERED": "1",
}
PYTHON = ["/opt/venv/bin/python", "-I", "-B"]
EXPECTED_CMD: dict[str, list[str]] = {
    "marketplace": [
        *PYTHON,
        *"-m uvicorn marketplace.http.app:create_runtime_app "
        "--factory --host 0.0.0.0 --port 8000 --no-access-log".split(),
    ],
    "notification": [*PYTHON, "-m", "notification"],
    "telegram-gateway": [*PYTHON, "-m", "telegram_gateway.bot"],
}
MARKETPLACE_HEALTHCHECK: dict[str, object] = {
    "Test": [
        "CMD",
        *PYTHON,
        "-c",
        (
            "import sys, urllib.request; "
            "opener = urllib.request.build_opener(urllib.request.ProxyHandler({})); "
            "r = opener.open('http://127.0.0.1:8000/readyz', timeout=2); "
            "code = r.status; r.close(); sys.exit(0 if code == 200 else 1)"
        ),
    ],
    "Interval": 10_000_000_000,
    "Timeout": 3_000_000_000,
    "StartPeriod": 10_000_000_000,
    "Retries": 3,
}
CONFIG_TEMPLATE = (
    "[{{json .Config.Entrypoint}},{{json .Config.User}},{{json .Config.WorkingDir}},"
    "{{json .Config.Env}},{{json .Config.Cmd}},{{json .Config.ExposedPorts}},"
    "{{json .Config.Healthcheck}}]"
)


def parse_env(items: object) -> dict[str, str]:
    if not isinstance(items, list):
        raise Failure("invalid image environment")
    env: dict[str, str] = {}
    for entry in items:
        if not isinstance(entry, str) or "=" not in entry:
            raise Failure("invalid image env entry")
        key, value = entry.split("=", 1)
        require(bool(key) and key not in env, "duplicate or empty image env key")
        env[key] = value
    return env


def verify_config_record(service: str, raw: bytes) -> None:
    require(service in EXPECTED_CMD, "unknown service image config")
    try:
        values = json.loads(raw)
    except ValueError, UnicodeError:
        raise Failure("invalid image config record") from None
    require(isinstance(values, list) and len(values) == 7, "invalid image config")
    entrypoint, user, workdir, raw_env, cmd, exposed, healthcheck = values
    require(
        entrypoint in (None, []) and user == "10001:10001" and workdir == "/app",
        "unexpected image runtime defaults",
    )
    require(parse_env(raw_env) == EXPECTED_ENV, "unexpected image environment")
    require(cmd == EXPECTED_CMD[service], "unexpected image command")
    if service == "marketplace":
        require(
            exposed == {"8000/tcp": {}} and healthcheck == MARKETPLACE_HEALTHCHECK,
            "unexpected marketplace ports or healthcheck",
        )
    else:
        require(
            exposed in (None, {}) and healthcheck is None,
            "unexpected service ports or healthcheck",
        )


def verify_image_configs(cmd: Command, built: dict[str, Resource]) -> None:
    for service, rec in built.items():
        raw = inventory_command(
            cmd, ["image", "inspect", "--format", CONFIG_TEMPLATE, rec.key], "inspect"
        )
        verify_config_record(service, raw)
