"""Daemon-free TDD contract tests for REL-12b3a identity and container gates."""

from __future__ import annotations

import argparse
import array
import hashlib
import importlib
import importlib.util
import json
import os
import signal
import socket
import sys
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import IO, Any, Protocol

import pytest

ROOT = Path(__file__).resolve().parents[4]
SCRIPTS = ROOT / ".github/scripts/compose_images"
WORKFLOW = ROOT / ".github/workflows/compose-images-ci.yml"

# Independent expected runtime inventories derived directly from pyproject.toml + uv.lock
# for Linux CPython 3.14.10, without calling the production lockfile resolver.
EXPECTED_MARKETPLACE_PACKAGES: dict[str, str] = {
    "aio-pika": "10.2.7",
    "aiormq": "7.2.6",
    "alembic": "1.20.1",
    "annotated-doc": "0.0.7",
    "annotated-types": "0.8.0",
    "anyio": "4.16.0",
    "click": "8.5.1",
    "fastapi": "0.168.0",
    "greenlet": "3.5.6",
    "h11": "0.16.0",
    "idna": "3.22",
    "mako": "1.4.3",
    "marketplace": "0.1.0",
    "markupsafe": "3.0.4",
    "multidict": "7.2.1",
    "opentelemetry-api": "1.46.1",
    "pamqp": "6.0.0",
    "propcache": "0.5.4",
    "psycopg": "3.3.10",
    "psycopg-binary": "3.3.10",
    "pydantic": "2.14.4",
    "pydantic-core": "2.50.5",
    "redis": "8.2.0",
    "sqlalchemy": "2.1.10",
    "starlette": "1.10.0",
    "typing-extensions": "4.16.0",
    "typing-inspection": "0.4.5",
    "uvicorn": "0.56.0",
    "yarl": "1.25.1",
}

EXPECTED_GATEWAY_PACKAGES: dict[str, str] = {
    "aiofiles": "25.1.0",
    "aiogram": "3.34.0",
    "aiohappyeyeballs": "2.7.1",
    "aiohttp": "3.14.5",
    "aiosignal": "1.4.0",
    "annotated-types": "0.8.0",
    "anyio": "4.16.0",
    "attrs": "26.1.0",
    "certifi": "2026.11.20",
    "frozenlist": "1.8.0",
    "h11": "0.16.0",
    "httpcore": "1.0.9",
    "httpx": "0.28.1",
    "idna": "3.22",
    "magic-filter": "1.0.12",
    "multidict": "7.2.1",
    "propcache": "0.5.4",
    "pydantic": "2.14.4",
    "pydantic-core": "2.50.5",
    "redis": "8.2.0",
    "telegram-gateway": "0.1.0",
    "typing-extensions": "4.16.0",
    "typing-inspection": "0.4.5",
    "yarl": "1.25.1",
}

EXPECTED_NOTIFICATION_PACKAGES: dict[str, str] = {
    "aio-pika": "10.2.7",
    "aiormq": "7.2.6",
    "alembic": "1.20.1",
    "anyio": "4.16.0",
    "certifi": "2026.11.20",
    "greenlet": "3.5.6",
    "h11": "0.16.0",
    "httpcore": "1.0.9",
    "httpx": "0.28.1",
    "idna": "3.22",
    "mako": "1.4.3",
    "markupsafe": "3.0.4",
    "multidict": "7.2.1",
    "notification": "0.1.0",
    "pamqp": "6.0.0",
    "propcache": "0.5.4",
    "psycopg": "3.3.10",
    "psycopg-binary": "3.3.10",
    "sqlalchemy": "2.1.10",
    "typing-extensions": "4.16.0",
    "yarl": "1.25.1",
}

EXPECTED_PATH = (
    "/opt/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
)
MARKETPLACE_HEALTHCHECK: dict[str, Any] = {
    "Test": [
        "CMD",
        "/opt/venv/bin/python",
        "-I",
        "-B",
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
EXPECTED_CMDS: dict[str, list[str]] = {
    "marketplace": [
        "/opt/venv/bin/python",
        "-I",
        "-B",
        "-m",
        "uvicorn",
        "marketplace.http.app:create_runtime_app",
        "--factory",
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--no-access-log",
    ],
    "notification": ["/opt/venv/bin/python", "-I", "-B", "-m", "notification"],
    "telegram-gateway": [
        "/opt/venv/bin/python",
        "-I",
        "-B",
        "-m",
        "telegram_gateway.bot",
    ],
}


@pytest.fixture
def lockfile(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module("lockfile")


@pytest.fixture
def image_config(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module("image_config")


@pytest.fixture
def containers(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module("containers")


@pytest.fixture
def inputs(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module("inputs")


@pytest.fixture
def inv(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module("inventory")


@pytest.fixture
def build(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module("build")


def make_built_images(
    inv: ModuleType,
    run: str = "ci-owned",
    *,
    inherited_labels: dict[str, str] | None = None,
) -> dict[str, Any]:
    extra = inherited_labels or {}
    built: dict[str, Any] = {}
    for index, service in enumerate(inv.SERVICES, 1):
        labels = {**extra, **inv.ownership(run, service)}
        built[service] = inv.Resource(
            "sha256:" + str(index) * 64,
            frozenset({f"{run}-{service}:local"}),
            frozenset(),
            tuple(sorted(labels.items())),
        )
    return built


def make_image_config_payload(service: str) -> list[Any]:
    env = [
        f"PATH={EXPECTED_PATH}",
        "PYTHONDONTWRITEBYTECODE=1",
        "PYTHONUNBUFFERED=1",
    ]
    exposed = {"8000/tcp": {}} if service == "marketplace" else None
    healthcheck = MARKETPLACE_HEALTHCHECK if service == "marketplace" else None
    return [
        None,
        "10001:10001",
        "/app",
        env,
        EXPECTED_CMDS[service],
        exposed,
        healthcheck,
    ]


def make_container_inspect_payload(
    *,
    cid: str,
    name: str,
    image: str,
    labels: dict[str, str],
    status: str = "created",
    running: bool = False,
    pid: int = 0,
    started_at: str = "0001-01-01T00:00:00Z",
    user: str = "10001:10001",
    readonly_rootfs: bool = True,
    network_mode: str = "none",
    privileged: bool = False,
    binds: list[str] | None = None,
    host_mounts: list[Any] | None = None,
    tmpfs: dict[str, str] | None = None,
    port_bindings: dict[str, Any] | None = None,
    mounts: list[Any] | None = None,
    networks: dict[str, Any] | None = None,
    healthcheck: dict[str, Any] | None = None,
    open_stdin: bool = False,
    stdin_once: bool = False,
    tty: bool = False,
    entrypoint: list[str] | None = None,
    cmd: list[str] | None = None,
    cap_drop: list[str] | None = None,
    security_opt: list[str] | None = None,
    finished_at: str = "0001-01-01T00:00:00Z",
    exit_code: int = 0,
    oom_killed: bool = False,
) -> bytes:
    payload = [
        cid,
        "/" + name,
        image,
        labels,
        user,
        {"Test": ["NONE"]} if healthcheck is None else healthcheck,
        readonly_rootfs,
        network_mode,
        privileged,
        binds,
        host_mounts,
        tmpfs,
        port_bindings,
        [] if mounts is None else mounts,
        {"none": {}} if networks is None else networks,
        status,
        running,
        pid,
        started_at,
        open_stdin,
        stdin_once,
        tty,
        entrypoint,
        cmd,
        cap_drop,
        security_opt,
        finished_at,
        exit_code,
        oom_killed,
    ]
    return json.dumps(payload).encode("utf-8")


# ---------------------------------------------------------------------------
# Batch 1: B3-R1 Lockfile runtime dependency resolution
# ---------------------------------------------------------------------------


def test_lockfile_resolves_exact_independent_inventories_from_committed_lock(
    lockfile: ModuleType,
) -> None:
    resolved = lockfile.expected_distributions(ROOT)
    assert set(resolved) == {"marketplace", "notification", "telegram-gateway"}
    assert resolved["marketplace"] == EXPECTED_MARKETPLACE_PACKAGES
    assert resolved["telegram-gateway"] == EXPECTED_GATEWAY_PACKAGES
    assert resolved["notification"] == EXPECTED_NOTIFICATION_PACKAGES
    assert len(resolved["marketplace"]) == 29
    assert len(resolved["telegram-gateway"]) == 24
    assert len(resolved["notification"]) == 21
    for dists in resolved.values():
        assert "tzdata" not in dists
        assert set(dists).isdisjoint({"pytest", "pytest-cov", "coverage", "ruff", "ty"})


@pytest.mark.parametrize(
    "marker",
    [
        "extra == 'binary'",
        "platform_machine == 'x86_64'",
        "platform_release == '6.8'",
        "platform_version == '1'",
        "sys_platform === 'linux'",
        "not a valid marker(((",
    ],
)
def test_lockfile_rejects_unsupported_or_host_leaking_markers(
    lockfile: ModuleType,
    build: ModuleType,
    marker: str,
) -> None:
    env = lockfile.target_environment("3.14.10")
    with pytest.raises(build.Failure):
        lockfile.marker_active(marker, env)


def test_lockfile_evaluates_supported_linux_cpython_markers(
    lockfile: ModuleType,
) -> None:
    env = lockfile.target_environment("3.14.10")
    assert lockfile.marker_active("sys_platform == 'win32'", env) is False
    assert lockfile.marker_active("implementation_name != 'pypy'", env) is True
    assert lockfile.marker_active("python_version >= '3.14'", env) is True
    assert lockfile.marker_active("python_full_version == '3.14.10'", env) is True


@pytest.mark.parametrize("extra_first", [False, True])
def test_lockfile_activates_extras_regardless_of_traversal_order(
    lockfile: ModuleType,
    extra_first: bool,
) -> None:
    plain_first = (
        '    { name = "alembic" },\n'
        '    { name = "psycopg" },\n'
        '    { name = "psycopg", extra = ["binary"] },\n'
        '    { name = "sqlalchemy", extra = ["asyncio"] },\n'
    )
    with_extras_first = (
        '    { name = "sqlalchemy", extra = ["asyncio"] },\n'
        '    { name = "psycopg", extra = ["binary"] },\n'
        '    { name = "alembic" },\n'
        '    { name = "psycopg" },\n'
    )
    raw = (
        "version = 1\n"
        "[[package]]\n"
        'name = "svc"\nversion = "0.1.0"\n'
        "dependencies = [\n"
        + (with_extras_first if extra_first else plain_first)
        + "]\n"
        "[package.dev-dependencies]\n"
        'dev = [{ name = "devtool" }]\n'
        "[[package]]\n"
        'name = "alembic"\nversion = "1.0.0"\n'
        'dependencies = [{ name = "sqlalchemy" }]\n'
        "[[package]]\n"
        'name = "sqlalchemy"\nversion = "2.0.0"\n'
        "[package.optional-dependencies]\n"
        'asyncio = [{ name = "greenlet" }]\n'
        "[[package]]\n"
        'name = "greenlet"\nversion = "3.0.0"\n'
        "[[package]]\n"
        'name = "psycopg"\nversion = "3.0.0"\n'
        'dependencies = [{ name = "tzdata", marker = "sys_platform == \'win32\'" }]\n'
        "[package.optional-dependencies]\n"
        'binary = [{ name = "psycopg-binary", '
        "marker = \"implementation_name != 'pypy'\" }]\n"
        "[[package]]\n"
        'name = "psycopg-binary"\nversion = "3.0.0"\n'
        "[[package]]\n"
        'name = "tzdata"\nversion = "2026.6"\n'
        "[[package]]\n"
        'name = "devtool"\nversion = "9.9.9"\n'
    ).encode("utf-8")
    packages = lockfile.load_packages(raw)
    resolved = lockfile.resolve_service(
        packages, "svc", lockfile.target_environment("3.14.10")
    )
    assert resolved == {
        "svc": "0.1.0",
        "alembic": "1.0.0",
        "sqlalchemy": "2.0.0",
        "greenlet": "3.0.0",
        "psycopg": "3.0.0",
        "psycopg-binary": "3.0.0",
    }


@pytest.mark.parametrize(
    "bad_lock",
    [
        b"version = 2\n",
        (
            b'version = 1\n[[package]]\nname = "Foo_Bar"\nversion = "1.0"\n'
            b'[[package]]\nname = "foo-bar"\nversion = "1.0"\n'
        ),
        (
            b'version = 1\n[[package]]\nname = "svc"\nversion = "0.1"\n'
            b'dependencies = [{ name = "missing-pkg" }]\n'
        ),
        (
            b'version = 1\n[[package]]\nname = "svc"\nversion = "0.1"\n'
            b'dependencies = [{ name = "dep", extra = ["missing-extra"] }]\n'
            b'[[package]]\nname = "dep"\nversion = "1.0"\n'
        ),
    ],
)
def test_lockfile_fails_closed_on_invalid_version_duplicates_or_unknown_targets(
    lockfile: ModuleType,
    build: ModuleType,
    bad_lock: bytes,
) -> None:
    with pytest.raises(build.Failure):
        packages = lockfile.load_packages(bad_lock)
        lockfile.resolve_service(
            packages, "svc", lockfile.target_environment("3.14.10")
        )


# ---------------------------------------------------------------------------
# Batch 2: B3-R3 Built-image static configuration verification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("service", ["marketplace", "notification", "telegram-gateway"])
def test_image_config_accepts_exact_dockerfile_metadata(
    image_config: ModuleType,
    inv: ModuleType,
    service: str,
) -> None:
    built = make_built_images(inv)
    seen_args: list[list[str]] = []

    def cmd(args: list[str]) -> bytes:
        seen_args.append(args)
        assert args[:3] == ["image", "inspect", "--format"]
        assert "{{json .}}" not in args[3]
        assert args[4] == built[service].key
        return json.dumps(make_image_config_payload(service)).encode("utf-8")

    image_config.verify_image_configs(cmd, {service: built[service]})
    assert len(seen_args) == 1


IMAGE_CONFIG_FIELD_MUTATIONS: dict[str, tuple[int, object]] = {
    "entrypoint": (0, ["/bin/sh"]),
    "user": (1, "0:0"),
    "workdir": (2, "/tmp"),
    "wrong_cmd": (4, ["/bin/sh"]),
    "missing_port": (5, {}),
    "healthcheck_test": (6, {**MARKETPLACE_HEALTHCHECK, "Test": ["CMD", "true"]}),
    "healthcheck_interval": (6, {**MARKETPLACE_HEALTHCHECK, "Interval": 5_000_000_000}),
    "healthcheck_timeout": (6, {**MARKETPLACE_HEALTHCHECK, "Timeout": 1_000_000_000}),
    "healthcheck_start_period": (6, {**MARKETPLACE_HEALTHCHECK, "StartPeriod": 0}),
    "healthcheck_retries": (6, {**MARKETPLACE_HEALTHCHECK, "Retries": 1}),
    "unexpected_port": (5, {"8000/tcp": {}}),
    "unexpected_healthcheck": (6, MARKETPLACE_HEALTHCHECK),
}


@pytest.mark.parametrize(
    ("service", "mutation"),
    [
        ("marketplace", "entrypoint"),
        ("marketplace", "user"),
        ("marketplace", "workdir"),
        ("marketplace", "duplicate_env"),
        ("marketplace", "extra_secret_env"),
        ("marketplace", "wrong_path"),
        ("marketplace", "wrong_cmd"),
        ("marketplace", "missing_port"),
        ("marketplace", "healthcheck_test"),
        ("marketplace", "healthcheck_interval"),
        ("marketplace", "healthcheck_timeout"),
        ("marketplace", "healthcheck_start_period"),
        ("marketplace", "healthcheck_retries"),
        ("notification", "unexpected_port"),
        ("notification", "unexpected_healthcheck"),
        ("telegram-gateway", "unexpected_port"),
        ("telegram-gateway", "unexpected_healthcheck"),
    ],
)
def test_image_config_rejects_any_metadata_drift_or_baked_secret(
    image_config: ModuleType,
    build: ModuleType,
    service: str,
    mutation: str,
) -> None:
    payload = make_image_config_payload(service)
    if mutation in IMAGE_CONFIG_FIELD_MUTATIONS:
        index, value = IMAGE_CONFIG_FIELD_MUTATIONS[mutation]
        payload[index] = value
    elif mutation == "duplicate_env":
        payload[3].append(f"PATH={EXPECTED_PATH}")
    elif mutation == "extra_secret_env":
        payload[3].append("TELEGRAM_BOT_TOKEN=12345:secret")
    else:
        assert mutation == "wrong_path"
        payload[3][0] = "PATH=/usr/bin:/bin"

    with pytest.raises(build.Failure) as exc_info:
        image_config.verify_config_record(service, json.dumps(payload).encode("utf-8"))
    assert "12345:secret" not in str(exc_info.value)


# ---------------------------------------------------------------------------
# Batch 3: B3-R2a Exact container ownership, derived labels, one-offs & cleanup
# ---------------------------------------------------------------------------


def test_inputs_resolve_config_exposes_one_off_image_refs_and_preserves_verify_config(
    inputs: ModuleType,
    tmp_path: Path,
) -> None:
    assert inputs.ONE_OFF_OWNERS == {
        "marketplace-migrate": "marketplace",
        "marketplace-seed": "marketplace",
        "notification-migrate": "notification",
    }
    env = inputs.environment(tmp_path)
    with inputs.Supervisor() as runner:
        context, config, _ = inputs.extract(runner, ROOT, tmp_path, env)
        run, invocation, settings, one_offs = inputs.resolve_config(
            runner, tmp_path, context, config, env
        )
        assert one_offs == {
            "marketplace-migrate": f"{run}-marketplace:local",
            "marketplace-seed": f"{run}-marketplace:local",
            "notification-migrate": f"{run}-notification:local",
        }
        assert invocation[:2] == ["/usr/bin/docker", "compose"]
        assert settings["COMPOSE_BUILD_CONTEXT"] == str(context)


def test_one_offs_derive_inherited_labels_use_ordinary_rm_and_never_start(
    containers: ModuleType,
    inv: ModuleType,
    build: ModuleType,
) -> None:
    run = "ci-owned"
    inherited = {"org.opencontainers.image.source": "verified-base"}
    built = make_built_images(inv, run, inherited_labels=inherited)
    one_off_refs = {
        "marketplace-migrate": f"{run}-marketplace:local",
        "marketplace-seed": f"{run}-marketplace:local",
        "notification-migrate": f"{run}-notification:local",
    }
    owner_for = {
        "marketplace-migrate": "marketplace",
        "marketplace-seed": "marketplace",
        "notification-migrate": "notification",
    }
    cids = {
        f"{run}-oneoff-marketplace-migrate": "a" * 64,
        f"{run}-oneoff-marketplace-seed": "b" * 64,
        f"{run}-oneoff-notification-migrate": "c" * 64,
    }
    live: dict[str, bytes] = {}
    commands: list[list[str]] = []

    def cmd(args: list[str]) -> bytes:
        commands.append(args)
        assert args[0] != "start"
        if args[:2] == ["container", "create"] or args[0] == "create":
            assert "--pull" in args and "never" in args
            assert "--read-only" in args and "--no-healthcheck" in args
            assert "--network" in args and "none" in args
            name = args[args.index("--name") + 1]
            target = name.removeprefix(f"{run}-oneoff-")
            owner = owner_for[target]
            assert args[-1] == one_off_refs[target]
            cid = cids[name]
            labels = {
                **inherited,
                **inv.ownership(run, owner),
                "org.marketplace.ci.probe": "one-off",
                "org.marketplace.ci.target": target,
            }
            live[cid] = make_container_inspect_payload(
                cid=cid, name=name, image=built[owner].key, labels=labels
            )
            return (cid + "\n").encode("utf-8")
        if args[:2] == ["container", "inspect"]:
            ref = args[-1]
            assert "{{json .}}" not in args[3] and "Env" not in args[3]
            return live[ref]
        assert args[:2] == ["container", "rm"] or args[0] == "rm"
        assert "-v" not in args and "--force" not in args and "-f" not in args
        live.pop(args[-1])
        return b""

    runner = build.Supervisor()
    tracker = containers.ContainerTracker(runner, cmd, run, {})
    result = tracker.verify_one_offs(built, one_off_refs)
    assert result == {
        "marketplace-migrate": built["marketplace"].key,
        "marketplace-seed": built["marketplace"].key,
        "notification-migrate": built["notification"].key,
    }
    assert tracker.settlement == "SETTLED"
    assert not live
    # Verify inspect ran twice per container (pre-start verification + pre-rm recheck)
    inspect_calls = [c for c in commands if c[:2] == ["container", "inspect"]]
    assert len(inspect_calls) == 6


STATIC_CONTAINER_ANOMALIES: dict[str, dict[str, object]] = {
    "started_status": {"status": "running", "running": True},
    "nonzero_pid": {"pid": 4242},
    "writable_rootfs": {"readonly_rootfs": False},
    "non_none_network": {"network_mode": "bridge", "networks": {"bridge": {}}},
    "enabled_healthcheck": {"healthcheck": MARKETPLACE_HEALTHCHECK},
    "unexpected_mount": {"mounts": [{"Type": "volume", "Destination": "/data"}]},
    "privileged": {"privileged": True},
}


def _anomalous_container_payload(
    *,
    anomaly: str,
    cid: str,
    name: str,
    target: str,
    image_key: str,
    gateway_key: str,
    labels: dict[str, str],
) -> bytes:
    kwargs: dict[str, Any] = {
        "cid": cid,
        "name": name,
        "image": gateway_key if anomaly == "wrong_image" else image_key,
        "labels": dict(labels),
        **STATIC_CONTAINER_ANOMALIES.get(anomaly, {}),
    }
    if anomaly == "swapped_target_label" and target == "marketplace-migrate":
        kwargs["labels"]["org.marketplace.ci.target"] = "marketplace-seed"
    elif anomaly == "extra_label":
        kwargs["labels"]["rogue"] = "value"
    elif anomaly == "missing_inherited_label":
        kwargs["labels"].pop("org.opencontainers.image.vendor", None)
    return make_container_inspect_payload(**kwargs)


@pytest.mark.parametrize(
    "anomaly",
    [
        "duplicate_cid",
        "baseline_cid",
        "wrong_image",
        "swapped_target_label",
        "extra_label",
        "missing_inherited_label",
        "started_status",
        "nonzero_pid",
        "writable_rootfs",
        "non_none_network",
        "enabled_healthcheck",
        "unexpected_mount",
        "privileged",
    ],
)
def test_one_off_verification_rejects_identity_label_and_isolation_anomalies(
    containers: ModuleType,
    inv: ModuleType,
    build: ModuleType,
    anomaly: str,
) -> None:
    run = "ci-owned"
    inherited = {"org.opencontainers.image.vendor": "verified"}
    built = make_built_images(inv, run, inherited_labels=inherited)
    one_off_refs = {
        "marketplace-migrate": f"{run}-marketplace:local",
        "marketplace-seed": f"{run}-marketplace:local",
        "notification-migrate": f"{run}-notification:local",
    }
    baseline_cid = "f" * 64
    baseline = (
        {
            ("container", baseline_cid): inv.Resource(
                baseline_cid, frozenset({"/preexisting"}), frozenset(), ()
            )
        }
        if anomaly == "baseline_cid"
        else {}
    )
    created: list[str] = []
    removed: list[str] = []

    def cmd(args: list[str]) -> bytes:
        if args[0] == "create" or args[:2] == ["container", "create"]:
            name = args[args.index("--name") + 1]
            if anomaly == "baseline_cid" and not created:
                cid = baseline_cid
            else:
                cid = (
                    "a" * 64
                    if anomaly == "duplicate_cid"
                    else str(len(created) + 1) * 64
                )
            created.append(name)
            return (cid + "\n").encode("utf-8")
        if args[:2] == ["container", "inspect"]:
            name = created[-1]
            target = name.removeprefix(f"{run}-oneoff-")
            owner = (
                "notification" if target == "notification-migrate" else "marketplace"
            )
            labels = {
                **inherited,
                **inv.ownership(run, owner),
                "org.marketplace.ci.probe": "one-off",
                "org.marketplace.ci.target": target,
            }
            return _anomalous_container_payload(
                anomaly=anomaly,
                cid=args[-1],
                name=name,
                target=target,
                image_key=built[owner].key,
                gateway_key=built["telegram-gateway"].key,
                labels=labels,
            )
        removed.append(args[-1])
        return b""

    tracker = containers.ContainerTracker(build.Supervisor(), cmd, run, baseline)
    with pytest.raises(build.Failure):
        tracker.verify_one_offs(built, one_off_refs)
    if anomaly in {"baseline_cid", "started_status", "nonzero_pid", "wrong_image"}:
        assert baseline_cid not in removed


def test_reconcile_rejects_replacement_container_with_different_id_than_known_binding(
    containers: ModuleType,
    inv: ModuleType,
    build: ModuleType,
) -> None:
    run = "ci-owned"
    built = make_built_images(inv, run)
    tracker = containers.ContainerTracker(build.Supervisor(), lambda _: b"", run, {})
    specs = tracker.register_one_offs(built)
    spec = specs["marketplace-migrate"]
    known_cid = "1" * 64
    replacement_cid = "9" * 64
    tracker.attempted.add(spec.name)
    tracker.known_ids[spec.name] = known_cid
    removed: list[str] = []

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        if args[:2] == ["container", "inspect"]:
            cid = args[-1]
            if cid == replacement_cid:
                return make_container_inspect_payload(
                    cid=replacement_cid,
                    name=spec.name,
                    image=spec.image_id,
                    labels=dict(spec.labels),
                )
            raise build.Failure("command failed (status 1)")
        removed.append(args[-1])
        return b""

    tracker.cmd = cmd
    current = {
        ("container", replacement_cid): inv.Resource(
            replacement_cid,
            frozenset({"/" + spec.name}),
            frozenset(),
            spec.labels,
        )
    }
    assert tracker.reconcile(current) is False
    assert removed == []


def test_lost_output_discovery_handles_late_registration_without_id_substitution(
    containers: ModuleType,
    inv: ModuleType,
    build: ModuleType,
) -> None:
    run = "ci-owned"
    built = make_built_images(inv, run)
    removed: list[str] = []
    known_cid = "1" * 64
    late_cid = "2" * 64

    tracker = containers.ContainerTracker(build.Supervisor(), lambda _: b"", run, {})
    specs = tracker.register_one_offs(built)
    migrate_spec = specs["marketplace-migrate"]
    seed_spec = specs["marketplace-seed"]

    # marketplace-migrate has a known ID; marketplace-seed suffered lost create stdout.
    tracker.attempted.update({migrate_spec.name, seed_spec.name})
    tracker.known_ids[migrate_spec.name] = known_cid
    tracker.settlement = "UNKNOWN"

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        if args[:2] == ["container", "inspect"]:
            ref = args[-1]
            if ref in {seed_spec.name, late_cid}:
                return make_container_inspect_payload(
                    cid=late_cid,
                    name=seed_spec.name,
                    image=seed_spec.image_id,
                    labels=dict(seed_spec.labels),
                )
            raise build.Failure("command failed (status 1)")
        assert args[:2] == ["container", "rm"] or args[0] == "rm"
        assert "-v" not in args and "--force" not in args and "-f" not in args
        removed.append(args[-1])
        return b""

    tracker.cmd = cmd
    # Inventory missed the late container initially; exact-name inspection discovers it.
    assert tracker.reconcile({}) is True
    assert removed == [late_cid]
    assert tracker.known_ids == {migrate_spec.name: known_cid}


def test_conservative_lost_output_discovery_refuses_to_claim_id_bound_to_other_target(
    containers: ModuleType,
    inv: ModuleType,
    build: ModuleType,
) -> None:
    run = "ci-owned"
    built = make_built_images(inv, run)
    removed: list[str] = []
    shared_cid = "1" * 64

    tracker = containers.ContainerTracker(build.Supervisor(), lambda _: b"", run, {})
    specs = tracker.register_one_offs(built)
    migrate_spec = specs["marketplace-migrate"]
    seed_spec = specs["marketplace-seed"]
    tracker.attempted.update({migrate_spec.name, seed_spec.name})
    tracker.known_ids[migrate_spec.name] = shared_cid
    tracker.settlement = "UNKNOWN"

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        if args[:2] == ["container", "inspect"]:
            ref = args[-1]
            if ref in {seed_spec.name, shared_cid}:
                return make_container_inspect_payload(
                    cid=shared_cid,
                    name=seed_spec.name,
                    image=seed_spec.image_id,
                    labels=dict(seed_spec.labels),
                )
            raise build.Failure("command failed (status 1)")
        removed.append(args[-1])
        return b""

    tracker.cmd = cmd
    assert tracker.reconcile({}) is False
    assert removed == []


def test_reconcile_refuses_to_remove_started_unstarted_one_off_container(
    containers: ModuleType,
    inv: ModuleType,
    build: ModuleType,
) -> None:
    run = "ci-owned"
    built = make_built_images(inv, run)
    removed: list[str] = []
    cid = "3" * 64

    tracker = containers.ContainerTracker(build.Supervisor(), lambda _: b"", run, {})
    specs = tracker.register_one_offs(built)
    spec = specs["notification-migrate"]
    tracker.attempted.add(spec.name)
    tracker.known_ids[spec.name] = cid

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        if args[:2] == ["container", "inspect"]:
            return make_container_inspect_payload(
                cid=cid,
                name=spec.name,
                image=spec.image_id,
                labels=dict(spec.labels),
                status="running",
                running=True,
                pid=99,
            )
        removed.append(args[-1])
        return b""

    tracker.cmd = cmd
    current = {
        ("container", cid): inv.Resource(
            cid, frozenset({"/" + spec.name}), frozenset(), spec.labels
        )
    }
    assert tracker.reconcile(current) is False
    assert removed == []


def test_container_inspect_supports_canonical_and_legacy_id_and_rejects_timeout(
    containers: ModuleType,
    build: ModuleType,
) -> None:
    cid = "4" * 64
    calls: list[list[str]] = []
    payload = make_container_inspect_payload(
        cid=cid,
        name="ci-owned-oneoff-marketplace-seed",
        image="sha256:" + "1" * 64,
        labels={"org.marketplace.ci.run": "ci-owned"},
    )

    def legacy_cmd(args: list[str]) -> bytes:
        calls.append(args)
        if "{{json .ID}}" in args[3]:
            raise build.Failure("command failed (status 1)")
        assert "{{json .Id}}" in args[3]
        return payload

    info = containers.inspect_container(legacy_cmd, cid)
    assert info.key == cid and len(calls) == 2

    timeout_calls: list[list[str]] = []

    def stalled_cmd(args: list[str]) -> bytes:
        timeout_calls.append(args)
        raise build.Failure("command timed out")

    with pytest.raises(build.Failure, match="command timed out"):
        containers.inspect_container(stalled_cmd, cid)
    assert len(timeout_calls) == 1


def test_reap_failure_during_b3a_blocks_subsequent_docker_mutations(
    containers: ModuleType,
    inv: ModuleType,
    build: ModuleType,
) -> None:
    run = "ci-owned"
    built = make_built_images(inv, run)
    runner = build.Supervisor()
    runner.reap_state = "REAP_FAILED"

    def forbidden(_args: list[str]) -> bytes:
        pytest.fail("Docker command launched after REAP_FAILED")

    tracker = containers.ContainerTracker(runner, forbidden, run, {})
    specs = tracker.register_one_offs(built)
    spec = specs["marketplace-migrate"]
    cid = "5" * 64
    tracker.attempted.add(spec.name)
    tracker.known_ids[spec.name] = cid
    current = {
        ("container", cid): inv.Resource(
            cid, frozenset({"/" + spec.name}), frozenset(), spec.labels
        )
    }
    with pytest.raises(build.Failure, match="reconciliation|unsafe"):
        tracker.reconcile(current)


# ---------------------------------------------------------------------------
# Batch 4: B3-R2b Settlement, withholding image teardown, and B2 drift preservation
# ---------------------------------------------------------------------------


def test_cleanup_withholds_image_teardown_on_probe_settlement_unknown(
    build: ModuleType,
    inv: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run = "ci-owned"
    built = make_built_images(inv, run)
    image_snap = {("image", rec.key): rec for rec in built.values()}
    image_removals: list[str] = []

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        if args[:2] == ["image", "rm"]:
            image_removals.append(args[-1])
        if args[:2] == ["container", "inspect"]:
            raise build.Failure("command failed (status 1)")
        return b""

    monkeypatch.setattr(build, "stable", lambda *_: dict(image_snap))
    monkeypatch.setattr(
        build,
        "inspect",
        lambda _cmd, kind, key: next(
            r for r in built.values() if key == r.key or key in r.names
        ),
    )
    runner = build.Supervisor()
    task = build.Construction(runner, cmd, run, {})
    task.construct(lambda: None)
    task.verify()
    task.containers.register_one_offs(built)
    task.containers.attempted.add(f"{run}-oneoff-marketplace-migrate")
    task.containers.settlement = "UNKNOWN"

    with pytest.raises(build.Failure, match="probe settlement unknown"):
        task.cleanup()
    assert image_removals == []
    assert "PROBE_SETTLEMENT_UNKNOWN" in capsys.readouterr().out


def test_cleanup_withholds_image_teardown_when_outstanding_container_remains(
    build: ModuleType,
    inv: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = "ci-owned"
    built = make_built_images(inv, run)
    rogue_cid = "e" * 64
    current: dict[tuple[str, str], Any] = {
        ("image", rec.key): rec for rec in built.values()
    }
    image_removals: list[str] = []

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        if args[:2] == ["image", "rm"]:
            image_removals.append(args[-1])
        return b""

    monkeypatch.setattr(build, "stable", lambda *_: dict(current))
    monkeypatch.setattr(
        build,
        "inspect",
        lambda _cmd, kind, key: next(
            r for r in built.values() if key == r.key or key in r.names
        ),
    )
    runner = build.Supervisor()
    task = build.Construction(runner, cmd, run, {})
    task.construct(lambda: None)
    task.verify()
    task.containers.settlement = "SETTLED"
    current[("container", rogue_cid)] = inv.Resource(
        rogue_cid, frozenset({"/foreign-container"}), frozenset(), ()
    )

    with pytest.raises(build.Failure, match="container reconciliation incomplete"):
        task.cleanup()
    assert image_removals == []


def test_cleanup_preserves_b2_image_drift_safe_removal_after_containers_clean(
    build: ModuleType,
    inv: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run = "ci-owned"
    built = make_built_images(inv, run)
    accepted = list(built.values())
    old = accepted[0]
    replacement = replace(old, key="sha256:" + "d" * 64)
    untagged = replace(old, names=frozenset())
    current: dict[tuple[str, str], Any] = {("image", r.key): r for r in accepted}
    removed_images: list[str] = []

    def inspect_fn(_cmd: object, kind: str, ref: str) -> object:
        assert kind == "image"
        return next(r for r in current.values() if ref == r.key or ref in r.names)

    def cmd(args: list[str]) -> bytes:
        assert args[:3] == ["image", "rm", "--no-prune"]
        removed_images.append(args[-1])
        current.pop(("image", args[-1]))
        return b""

    monkeypatch.setattr(build, "stable", lambda *_: dict(current))
    monkeypatch.setattr(build, "inspect", inspect_fn)

    task = build.Construction(build.Supervisor(), cmd, run, {})
    task.construct(lambda: None)
    task.verify()
    task.containers.settlement = "SETTLED"
    current = {("image", r.key): r for r in [untagged, replacement, *accepted[1:]]}

    with pytest.raises(build.Failure, match="final resource inventory mismatch"):
        task.cleanup()
    assert not current
    assert set(removed_images) == {
        old.key,
        replacement.key,
        *[r.key for r in accepted[1:]],
    }
    assert "IMAGE_IDENTITY_CHANGED" in capsys.readouterr().out


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_cancellation_during_one_off_create_reaps_child_and_withholds_image_teardown(
    build: ModuleType,
    inv: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sig: int,
) -> None:
    run = "ci-owned"
    built = make_built_images(inv, run)
    image_snap = {("image", rec.key): rec for rec in built.values()}
    image_removals: list[str] = []

    now = [0.0]
    monkeypatch.setattr(
        build,
        "time",
        SimpleNamespace(
            monotonic=lambda: now[0],
            sleep=lambda duration: now.__setitem__(0, now[0] + duration),
        ),
    )

    def fake_stable(_cmd: object, _runner: object) -> dict[tuple[str, str], Any]:
        return dict(image_snap)

    monkeypatch.setattr(build, "stable", fake_stable)
    monkeypatch.setattr(
        build,
        "inspect",
        lambda _cmd, kind, key: next(
            r for r in built.values() if key == r.key or key in r.names
        ),
    )

    runner = build.Supervisor()

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        if args[:2] == ["image", "inspect"]:
            service = next(svc for svc, rec in built.items() if args[-1] == rec.key)
            return json.dumps(make_image_config_payload(service)).encode("utf-8")
        if args[:2] == ["image", "rm"]:
            image_removals.append(args[-1])
            return b""
        if args[0] == "create" or args[:2] == ["container", "create"]:
            return runner.run(
                [
                    sys.executable,
                    "-c",
                    f"import os,time; os.kill(os.getppid(),{sig}); time.sleep(20)",
                ],
                cwd=tmp_path,
                env={},
                data=data,
                timeout=timeout,
            )
        raise build.Failure("command failed (status 1)")

    task = build.Construction(runner, cmd, run, {})
    with pytest.raises(build.Cancelled) as caught, runner:
        with runner.reconcile_after(task.cleanup, "CLEANUP_INCOMPLETE"):
            task.construct(lambda: None)
            task.verify()
            task.verify_identity(
                ROOT,
                {
                    "marketplace-migrate": f"{run}-marketplace:local",
                    "marketplace-seed": f"{run}-marketplace:local",
                    "notification-migrate": f"{run}-notification:local",
                },
            )
    assert caught.value.status == 128 + sig
    assert runner.reap_state == "IDLE"
    assert task.containers.settlement == "UNKNOWN"
    assert image_removals == []
    output = capsys.readouterr().out
    assert "PROBE_SETTLEMENT_UNKNOWN" in output
    assert "CLEANUP_INCOMPLETE" in output


def test_inline_rm_failure_marks_unknown_and_reconcile_stops_on_reap_fail(
    containers: ModuleType,
    inv: ModuleType,
    build: ModuleType,
) -> None:
    run = "ci-owned"
    built = make_built_images(inv, run)
    one_off_refs = {
        "marketplace-migrate": f"{run}-marketplace:local",
        "marketplace-seed": f"{run}-marketplace:local",
        "notification-migrate": f"{run}-notification:local",
    }
    cid = "a" * 64
    name = f"{run}-oneoff-marketplace-migrate"
    labels = {
        **inv.ownership(run, "marketplace"),
        "org.marketplace.ci.probe": "one-off",
        "org.marketplace.ci.target": "marketplace-migrate",
    }

    def rm_fail_cmd(args: list[str]) -> bytes:
        if args[:2] == ["container", "create"]:
            return (cid + "\n").encode("utf-8")
        if args[:2] == ["container", "inspect"]:
            return make_container_inspect_payload(
                cid=cid, name=name, image=built["marketplace"].key, labels=labels
            )
        raise build.Failure("command timed out")

    tracker = containers.ContainerTracker(build.Supervisor(), rm_fail_cmd, run, {})
    with pytest.raises(build.Failure, match="command timed out"):
        tracker.verify_one_offs(built, one_off_refs)
    assert tracker.settlement == "UNKNOWN"
    assert tracker.known_ids == {name: cid}

    # If a known container inspect triggers REAP_FAILED, reconcile stops immediately.
    runner = build.Supervisor()
    calls: list[list[str]] = []

    def reap_fail_inspect(
        args: list[str], *, data: bytes = b"", timeout: float = 10
    ) -> bytes:
        calls.append(args)
        runner.reap_state = "REAP_FAILED"
        raise build.Failure("command timed out")

    tracker2 = containers.ContainerTracker(runner, reap_fail_inspect, run, {})
    specs = tracker2.register_one_offs(built)
    tracker2.attempted.update(
        {specs["marketplace-migrate"].name, specs["marketplace-seed"].name}
    )
    tracker2.known_ids[specs["marketplace-migrate"].name] = "1" * 64
    tracker2.known_ids[specs["marketplace-seed"].name] = "2" * 64
    with pytest.raises(build.Failure, match="unsafe cleanup state"):
        tracker2.reconcile({})
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# Batch 5: B3-R4 Workflow quality gate & live controller B3a evidence contract
# ---------------------------------------------------------------------------


def test_workflow_runs_b3a_identity_suite_in_same_job() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert (
        "test_compose_image_{inputs,build,identity,probe_contracts,runtime_probes}_ci.py"
        in workflow
    )
    assert workflow.count("name: Compose Image Integration") == 1
    assert (
        "name: Construct, verify identity and runtime probes, and reconcile application images on the disposable hosted runner"
        in workflow
    )


def _send_fixture_build_capture(ipc: socket.socket, directory: Path) -> None:
    pidfd = os.pidfd_open(os.getpid())
    try:
        with (
            (directory / "build-out").open("w+b") as out,
            (directory / "build-err").open("w+b") as err,
        ):
            descriptors = array.array("i", [out.fileno(), err.fileno(), pidfd])
            ipc.sendmsg(
                [b"BUILD"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, descriptors)]
            )
    finally:
        os.close(pidfd)


def _build_valid_b3b2b_fixture_data(
    tmp_path: Path,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    inputs = importlib.import_module("inputs")
    lockfile = importlib.import_module("lockfile")
    probe_contracts = importlib.import_module("probe_contracts")
    probes = importlib.import_module("probes")
    processes = importlib.import_module("processes")
    extract_root = tmp_path / "b3b2b-extract"
    extract_root.mkdir()
    env = inputs.environment(extract_root)
    with processes.Supervisor() as runner:
        context, _config, _count = inputs.extract(runner, ROOT, extract_root, env)
    dists = lockfile.expected_distributions(context)
    specs = probe_contracts.build_probe_specs(context, dists)
    ids = {
        "marketplace": "sha256:" + "1" * 64,
        "notification": "sha256:" + "2" * 64,
        "telegram-gateway": "sha256:" + "3" * 64,
    }
    runtime_probes: dict[str, dict[str, dict[str, Any]]] = {}
    frames: list[dict[str, Any]] = []
    seq = 0
    for svc in inputs.SERVICES:
        runtime_probes[svc] = {}
        for probe in ("venv", "base"):
            seq += 1
            cid = f"{seq:064x}"
            spec = specs[svc][probe]
            stdin_bytes = json.dumps(
                spec, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
            ep, cmd = probes.PROBE_COMMANDS[probe]
            cmd_hash = hashlib.sha256(
                json.dumps([ep, cmd], separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            pid = 5000 + seq
            frames.append(
                {
                    "kind": "probe_create",
                    "cid": cid,
                    "service": svc,
                    "probe": probe,
                    "image_id": ids[svc],
                    "name": f"ci-fixture-{probe}-{svc}",
                    "command_sha256": cmd_hash,
                }
            )
            frames.append(
                {
                    "kind": "probe_start",
                    "cid": cid,
                    "service": svc,
                    "probe": probe,
                    "nonce": spec["nonce"],
                    "stdin_sha256": hashlib.sha256(stdin_bytes).hexdigest(),
                    "stdin_bytes": len(stdin_bytes),
                    "pid": pid,
                }
            )
            frames.append(
                {
                    "kind": "probe_complete",
                    "cid": cid,
                    "service": svc,
                    "probe": probe,
                    "pid": pid,
                }
            )
            base_exe = "/opt/python/cpython-3.14.10/bin/python3.14"
            reported: dict[str, Any] = {
                "ok": True,
                "service": svc,
                "probe": probe,
                "nonce": spec["nonce"],
                "python_version": spec["python_version"],
                "base_prefix": "/opt/python/cpython-3.14.10",
                "base_executable": base_exe,
                "base_canonical_paths": [base_exe],
                "physical_interpreter_count": 1,
                "distributions_count": len(spec["expected_distributions"]),
                "forbidden_checked_count": len(spec["forbidden_modules"]),
            }
            if probe == "base":
                reported["installer_scans_clean"] = True
            else:
                writes = len(spec["write_probe_targets"]) + len(
                    spec["append_probe_targets"]
                )
                reported.update(
                    service_modules_count=len(spec["service_modules"]),
                    dependency_modules_count=len(spec["dependency_modules"]),
                    write_probes_rejected=writes,
                    app_dirs_count=len(spec["expected_app_dirs"]),
                    app_files_count=len(spec["expected_app_files"]),
                    city_seed_verified=spec["city_seed"] is not None,
                )
            runtime_probes[svc][probe] = reported
    payload = {
        "constructed": ids,
        "one_offs": {
            "marketplace-migrate": ids["marketplace"],
            "marketplace-seed": ids["marketplace"],
            "notification-migrate": ids["notification"],
        },
        "lock_counts": {svc: len(pkgs) for svc, pkgs in dists.items()},
        "reconciled": True,
        "runtime_probes": runtime_probes,
        "runtime_probes_verified": True,
    }
    return payload, frames


def test_live_controller_allows_b3a_diagnostics_and_requires_b3b2b_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = Path(__file__).with_name("live_image_verification.py")
    spec = importlib.util.spec_from_file_location("live_controller_b3b2b", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    expected_safe = [
        "STAGE lockfile_verification",
        "STAGE image_config_verification",
        "STAGE one_off_identity_verification",
        "STAGE runtime_probe_verification",
        "PROBE_SETTLEMENT_UNKNOWN",
        "CONTAINER_INSPECT_FAILURE canonical",
        "CONTAINER_INSPECT_FAILURE legacy",
    ]
    assert (
        module.sanitized_child_lines(
            expected_safe
            + [
                "STAGE runtime_probe_verification leaked-secret",
                "PROBE_SETTLEMENT_UNKNOWN leaked-secret",
                "CONTAINER_INSPECT_FAILURE secret",
            ]
        )
        == expected_safe
    )

    monkeypatch.setattr(module.build, "endpoint", lambda _: tmp_path)
    monkeypatch.setattr(module, "snapshot", lambda *_: "snapshot-fixed")

    first_dir = tmp_path / "missing-b3a"
    first_dir.mkdir()

    def missing_b3a_instrumented(
        _args: object, ipc: socket.socket, report: IO[bytes]
    ) -> int:
        payload = {
            "constructed": {
                "marketplace": "sha256:" + "1" * 64,
                "notification": "sha256:" + "2" * 64,
                "telegram-gateway": "sha256:" + "3" * 64,
            },
            "reconciled": True,
        }
        report.write((json.dumps(payload) + "\n").encode("utf-8"))
        report.flush()
        _send_fixture_build_capture(ipc, first_dir)
        ipc.send(b"REAPED")
        ipc.send(b"FINAL_REAPED")
        return 0

    monkeypatch.setattr(module, "instrumented", missing_b3a_instrumented)
    args = argparse.Namespace(
        docker_host="fixture", scenario="success", disposable_environment="fixture"
    )
    with pytest.raises(module.Failure, match="invalid construction|runtime|one-off"):
        module.verify(args, first_dir)

    second_dir = tmp_path / "b3a-only-rejected"
    second_dir.mkdir()

    def b3a_only_instrumented(
        _args: object, ipc: socket.socket, report: IO[bytes]
    ) -> int:
        mp = "sha256:" + "1" * 64
        ntf = "sha256:" + "2" * 64
        gw = "sha256:" + "3" * 64
        payload = {
            "constructed": {
                "marketplace": mp,
                "notification": ntf,
                "telegram-gateway": gw,
            },
            "one_offs": {
                "marketplace-migrate": mp,
                "marketplace-seed": mp,
                "notification-migrate": ntf,
            },
            "lock_counts": {
                "marketplace": 29,
                "notification": 21,
                "telegram-gateway": 24,
            },
            "reconciled": True,
            "runtime_probes_verified": False,
        }
        report.write((json.dumps(payload) + "\n").encode("utf-8"))
        report.flush()
        _send_fixture_build_capture(ipc, second_dir)
        ipc.send(b"REAPED")
        ipc.send(b"FINAL_REAPED")
        return 0

    monkeypatch.setattr(module, "instrumented", b3a_only_instrumented)
    with pytest.raises(module.Failure, match="invalid construction|runtime|probe"):
        module.verify(args, second_dir)

    third_dir = tmp_path / "valid-b3b2b"
    third_dir.mkdir()
    valid_payload, valid_frames = _build_valid_b3b2b_fixture_data(tmp_path)

    def valid_b3b2b_instrumented(
        _args: object, ipc: socket.socket, report: IO[bytes]
    ) -> int:
        report.write(
            (
                "STAGE runtime_probe_verification\n"
                + json.dumps(valid_payload, sort_keys=True)
                + "\n"
            ).encode("utf-8")
        )
        report.flush()
        _send_fixture_build_capture(ipc, third_dir)
        ipc.send(b"REAPED")
        for frame in valid_frames:
            ipc.send(json.dumps(frame, separators=(",", ":")).encode("utf-8"))
        ipc.send(b"FINAL_REAPED")
        return 0

    monkeypatch.setattr(module, "instrumented", valid_b3b2b_instrumented)
    status = module.verify(args, third_dir)
    assert status["build_captured"] is True
    assert status["runtime_probes_verified"] is True
    assert status["lock_counts"] == valid_payload["lock_counts"]
    assert status["one_offs"]["marketplace-migrate"] == "sha256:" + "1" * 64
    assert set(status["observed_probes"]) == {
        "marketplace",
        "notification",
        "telegram-gateway",
    }
    assert all(
        status["observed_probes"][svc][probe]["completed"] is True
        for svc in ("marketplace", "notification", "telegram-gateway")
        for probe in ("venv", "base")
    )


# ---------------------------------------------------------------------------
# Batch 6: B3-F1 & B3-F2 pre-live review regressions
# ---------------------------------------------------------------------------


def test_one_off_verification_accepts_disabled_healthcheck_with_inherited_timing_fields(
    containers: ModuleType,
    inv: ModuleType,
    build: ModuleType,
) -> None:
    run = "ci-owned"
    built = make_built_images(inv, run)
    one_off_refs = {
        "marketplace-migrate": f"{run}-marketplace:local",
        "marketplace-seed": f"{run}-marketplace:local",
        "notification-migrate": f"{run}-notification:local",
    }
    disabled_with_timing = {**MARKETPLACE_HEALTHCHECK, "Test": ["NONE"]}
    cids = {
        f"{run}-oneoff-marketplace-migrate": "a" * 64,
        f"{run}-oneoff-marketplace-seed": "b" * 64,
        f"{run}-oneoff-notification-migrate": "c" * 64,
    }
    live: dict[str, bytes] = {}

    def cmd(args: list[str]) -> bytes:
        if args[:2] == ["container", "create"]:
            name = args[args.index("--name") + 1]
            target = name.removeprefix(f"{run}-oneoff-")
            owner = (
                "notification" if target == "notification-migrate" else "marketplace"
            )
            cid = cids[name]
            labels = {
                **inv.ownership(run, owner),
                "org.marketplace.ci.probe": "one-off",
                "org.marketplace.ci.target": target,
            }
            hc = disabled_with_timing if owner == "marketplace" else {"Test": ["NONE"]}
            live[cid] = make_container_inspect_payload(
                cid=cid,
                name=name,
                image=built[owner].key,
                labels=labels,
                healthcheck=hc,
            )
            return (cid + "\n").encode("utf-8")
        if args[:2] == ["container", "inspect"]:
            return live[args[-1]]
        live.pop(args[-1])
        return b""

    tracker = containers.ContainerTracker(build.Supervisor(), cmd, run, {})
    verified = tracker.verify_one_offs(built, one_off_refs)
    assert verified == {
        "marketplace-migrate": built["marketplace"].key,
        "marketplace-seed": built["marketplace"].key,
        "notification-migrate": built["notification"].key,
    }
    assert not live

    # Non-mapping or non-NONE healthcheck shapes remain rejected.
    base_raw = make_container_inspect_payload(
        cid="d" * 64,
        name=f"{run}-oneoff-marketplace-migrate",
        image=built["marketplace"].key,
        labels={},
    )
    for bad_hc in (None, {}, {"Test": "NONE"}, {"Test": ["NONE", "extra"]}, ["NONE"]):
        mutated = json.loads(base_raw)
        mutated[5] = bad_hc
        raw = json.dumps(mutated).encode("utf-8")
        assert containers.parse_container_info(raw).isolated is False


def test_reconcile_continues_lost_output_discovery_after_ambiguous_container_failure(
    containers: ModuleType,
    inv: ModuleType,
    build: ModuleType,
) -> None:
    run = "ci-owned"
    built = make_built_images(inv, run)
    tracker = containers.ContainerTracker(build.Supervisor(), lambda _: b"", run, {})
    specs = tracker.register_one_offs(built)
    seed_spec = specs["marketplace-seed"]
    rogue_cid = "e" * 64
    late_cid = "2" * 64
    tracker.attempted.add(seed_spec.name)
    tracker.settlement = "UNKNOWN"
    removed: list[str] = []

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        if args[:2] == ["container", "inspect"]:
            if args[-1] in {seed_spec.name, late_cid}:
                return make_container_inspect_payload(
                    cid=late_cid,
                    name=seed_spec.name,
                    image=seed_spec.image_id,
                    labels=dict(seed_spec.labels),
                )
            raise build.Failure("command failed (status 1)")
        assert args[:2] == ["container", "rm"]
        assert "-v" not in args and "--force" not in args and "-f" not in args
        removed.append(args[-1])
        return b""

    tracker.cmd = cmd
    current = {
        ("container", rogue_cid): inv.Resource(
            rogue_cid, frozenset({"/foreign-container"}), frozenset(), ()
        )
    }
    assert tracker.reconcile(current) is False
    assert removed == [late_cid]
    assert rogue_cid not in removed


class _CancelRunner(Protocol):
    cleaning: bool
    end: float
    cancel_end: float

    def check(self, deadline: float | None = None) -> None: ...
    def cancel(self, signum: int, frame: object) -> None: ...


class _BuiltImageRecord(Protocol):
    key: str
    names: frozenset[str]
    digests: frozenset[str]
    labels: tuple[tuple[str, str], ...]


class _DeadlineCancelDouble:
    """Docker double enforcing real Supervisor cleanup command deadlines."""

    def __init__(
        self,
        *,
        runner: _CancelRunner,
        built: dict[str, _BuiltImageRecord],
        run: str,
        phase: str,
        sig: int,
        image_config_template: str,
        failure_cls: type[Exception],
    ) -> None:
        self.runner = runner
        self.built = built
        self.run = run
        self.phase = phase
        self.sig = sig
        self.config_template = image_config_template
        self.failure_cls = failure_cls
        self.triggered = False
        self.containers: dict[str, tuple[str, str, dict[str, str]]] = {}
        self.removed_containers: list[str] = []
        self.removed_images: list[str] = []

    def _enforce_deadline(self) -> None:
        if self.runner.cleaning:
            deadline = min(self.runner.end - 3.0, self.runner.cancel_end - 2.3)
            self.runner.check(deadline)
        else:
            self.runner.check()

    def _trigger_cancel(self) -> None:
        self.triggered = True
        self.runner.cancel(self.sig, None)
        self.runner.check()

    def _handle_ls(self, kind: str) -> bytes:
        if kind == "image":
            return "\n".join(sorted(r.key for r in self.built.values())).encode()
        if kind == "container":
            return "\n".join(sorted(self.containers)).encode()
        return b""

    def _handle_image_inspect(self, args: list[str]) -> bytes:
        rec = next(
            r
            for r in self.built.values()
            if args[-1] == r.key or args[-1] in r.names or args[-1] in r.digests
        )
        if args[3] == self.config_template:
            svc = dict(rec.labels)["org.marketplace.ci.service"]
            return json.dumps(make_image_config_payload(svc)).encode("utf-8")
        return json.dumps(
            [rec.key, sorted(rec.names), sorted(rec.digests), dict(rec.labels)]
        ).encode("utf-8")

    def _handle_container_inspect(self, args: list[str]) -> bytes:
        if self.phase == "inspect" and not self.triggered:
            self._trigger_cancel()
        ref = args[-1]
        match = next(
            (
                (cid, data)
                for cid, data in self.containers.items()
                if ref in {cid, data[0]}
            ),
            None,
        )
        if match is None:
            raise self.failure_cls("command failed (status 1)")
        cid, (name, image_id, labels) = match
        if "{{json .Name}},{{json .Config.Labels}}" in args[3]:
            return json.dumps([cid, "/" + name, labels]).encode("utf-8")
        return make_container_inspect_payload(
            cid=cid, name=name, image=image_id, labels=labels
        )

    def _handle_container(self, args: list[str]) -> bytes:
        action = args[1]
        if action == "create":
            name = args[args.index("--name") + 1]
            target = name.removeprefix(f"{self.run}-oneoff-")
            owner = (
                "notification" if target == "notification-migrate" else "marketplace"
            )
            labels = {
                **dict(self.built[owner].labels),
                "org.marketplace.ci.probe": "one-off",
                "org.marketplace.ci.target": target,
            }
            cid = "a" * 64
            self.containers[cid] = (name, self.built[owner].key, labels)
            if self.phase == "create" and not self.triggered:
                self._trigger_cancel()
            return (cid + "\n").encode("utf-8")
        if action == "inspect":
            return self._handle_container_inspect(args)
        if self.phase == "rm" and not self.triggered:
            self._trigger_cancel()
        self.containers.pop(args[-1])
        self.removed_containers.append(args[-1])
        return b""

    def cmd(self, args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        self._enforce_deadline()
        if args[1] == "ls":
            return self._handle_ls(args[0])
        if args[:2] == ["image", "inspect"]:
            return self._handle_image_inspect(args)
        if args[:2] == ["image", "rm"]:
            self.removed_images.append(args[-1])
            return b""
        if args[0] == "container":
            return self._handle_container(args)
        return b""


@pytest.mark.parametrize(
    ("phase", "sig"),
    [
        ("create", signal.SIGINT),
        ("inspect", signal.SIGTERM),
        ("rm", signal.SIGTERM),
    ],
)
def test_deadline_faithful_cancellation_during_one_off_phases_discovers_and_withholds(
    build: ModuleType,
    inv: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    phase: str,
    sig: int,
) -> None:
    processes = importlib.import_module("processes")
    image_config = importlib.import_module("image_config")
    now = [0.0]
    clock = SimpleNamespace(
        monotonic=lambda: now[0],
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
    )
    monkeypatch.setattr(build, "time", clock)
    monkeypatch.setattr(processes, "time", clock)

    run = "ci-owned"
    built = make_built_images(inv, run)
    runner = build.Supervisor()
    double = _DeadlineCancelDouble(
        runner=runner,
        built=built,
        run=run,
        phase=phase,
        sig=sig,
        image_config_template=image_config.CONFIG_TEMPLATE,
        failure_cls=build.Failure,
    )
    task = build.Construction(runner, double.cmd, run, {})
    with pytest.raises(build.Cancelled) as caught:
        with runner.reconcile_after(task.cleanup, "CLEANUP_INCOMPLETE"):
            task.construct(lambda: None)
            task.verify()
            task.verify_identity(
                ROOT,
                {
                    "marketplace-migrate": f"{run}-marketplace:local",
                    "marketplace-seed": f"{run}-marketplace:local",
                    "notification-migrate": f"{run}-notification:local",
                },
            )
    assert caught.value.status == 128 + sig
    assert runner.reap_state == "IDLE"
    assert task.containers.settlement == "UNKNOWN"
    assert double.removed_containers == ["a" * 64]
    assert double.removed_images == []
    assert now[0] < runner.cancel_end
    output = capsys.readouterr().out
    assert "PROBE_SETTLEMENT_UNKNOWN" in output
    assert "CLEANUP_INCOMPLETE" in output


# ---------------------------------------------------------------------------
# Batch 7: B3-F3 conflicting returned IDs & inventory-vs-name regressions
# ---------------------------------------------------------------------------


class _ConflictingCreateDouble:
    """Docker double returning baseline/duplicate IDs then exposing a replacement."""

    def __init__(
        self,
        *,
        built: dict[str, _BuiltImageRecord],
        run: str,
        conflict_kind: str,
        baseline_cid: str,
        first_cid: str,
        replacement_cid: str,
        config_template: str,
        failure_cls: type[Exception],
    ) -> None:
        self.built = built
        self.run = run
        self.conflict_kind = conflict_kind
        self.baseline_cid = baseline_cid
        self.first_cid = first_cid
        self.replacement_cid = replacement_cid
        self.config_template = config_template
        self.failure_cls = failure_cls
        self.conflict_target = (
            "marketplace-migrate"
            if conflict_kind == "baseline_id"
            else "marketplace-seed"
        )
        self.containers: dict[str, tuple[str, str, dict[str, str]]] = {}
        self.removed_containers: list[str] = []
        self.removed_images: list[str] = []

    def _labels(self, target: str) -> tuple[str, dict[str, str]]:
        owner = "notification" if target == "notification-migrate" else "marketplace"
        return owner, {
            **dict(self.built[owner].labels),
            "org.marketplace.ci.probe": "one-off",
            "org.marketplace.ci.target": target,
        }

    def _handle_create(self, args: list[str]) -> bytes:
        name = args[args.index("--name") + 1]
        target = name.removeprefix(f"{self.run}-oneoff-")
        owner, labels = self._labels(target)
        if target == self.conflict_target:
            # Expose an otherwise perfectly matching replacement container for cleanup.
            self.containers[self.replacement_cid] = (
                name,
                self.built[owner].key,
                labels,
            )
            bad = (
                self.baseline_cid
                if self.conflict_kind == "baseline_id"
                else self.first_cid
            )
            return (bad + "\n").encode("utf-8")
        self.containers[self.first_cid] = (name, self.built[owner].key, labels)
        return (self.first_cid + "\n").encode("utf-8")

    def _handle_container_inspect(self, args: list[str]) -> bytes:
        ref = args[-1]
        if ref == self.baseline_cid:
            return json.dumps([self.baseline_cid, "/preexisting", {}]).encode("utf-8")
        match = next(
            (
                (cid, data)
                for cid, data in self.containers.items()
                if ref in {cid, data[0]}
            ),
            None,
        )
        if match is None:
            raise self.failure_cls("command failed (status 1)")
        cid, (name, image_id, labels) = match
        if "{{json .Name}},{{json .Config.Labels}}" in args[3]:
            return json.dumps([cid, "/" + name, labels]).encode("utf-8")
        return make_container_inspect_payload(
            cid=cid, name=name, image=image_id, labels=labels
        )

    def _handle_image_inspect(self, args: list[str]) -> bytes:
        rec = next(
            r
            for r in self.built.values()
            if args[-1] == r.key or args[-1] in r.names or args[-1] in r.digests
        )
        if args[3] == self.config_template:
            svc = dict(rec.labels)["org.marketplace.ci.service"]
            return json.dumps(make_image_config_payload(svc)).encode("utf-8")
        return json.dumps(
            [rec.key, sorted(rec.names), sorted(rec.digests), dict(rec.labels)]
        ).encode("utf-8")

    def cmd(self, args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        if args[1] == "ls":
            if args[0] == "image":
                return "\n".join(sorted(r.key for r in self.built.values())).encode()
            if args[0] == "container":
                keys = sorted({*self.containers, self.baseline_cid})
                return "\n".join(keys).encode()
            return b""
        if args[:2] == ["image", "inspect"]:
            return self._handle_image_inspect(args)
        if args[:2] == ["image", "rm"]:
            self.removed_images.append(args[-1])
            return b""
        if args[:2] == ["container", "create"]:
            return self._handle_create(args)
        if args[:2] == ["container", "inspect"]:
            return self._handle_container_inspect(args)
        if args[:2] == ["container", "rm"]:
            self.containers.pop(args[-1])
            self.removed_containers.append(args[-1])
            return b""
        return b""


@pytest.mark.parametrize("conflict_kind", ["baseline_id", "duplicate_id"])
def test_conflicting_returned_id_never_enters_lost_output_removal_and_withholds_images(
    build: ModuleType,
    inv: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    conflict_kind: str,
) -> None:
    processes = importlib.import_module("processes")
    image_config = importlib.import_module("image_config")
    now = [0.0]
    clock = SimpleNamespace(
        monotonic=lambda: now[0],
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
    )
    monkeypatch.setattr(build, "time", clock)
    monkeypatch.setattr(processes, "time", clock)

    run = "ci-owned"
    built = make_built_images(inv, run)
    baseline_cid = "f" * 64
    first_cid = "1" * 64
    replacement_cid = "9" * 64
    baseline = {
        ("container", baseline_cid): inv.Resource(
            baseline_cid, frozenset({"/preexisting"}), frozenset(), ()
        )
    }
    double = _ConflictingCreateDouble(
        built=built,
        run=run,
        conflict_kind=conflict_kind,
        baseline_cid=baseline_cid,
        first_cid=first_cid,
        replacement_cid=replacement_cid,
        config_template=image_config.CONFIG_TEMPLATE,
        failure_cls=build.Failure,
    )
    runner = build.Supervisor()
    task = build.Construction(runner, double.cmd, run, baseline)
    expected_msg = (
        "baseline container collision"
        if conflict_kind == "baseline_id"
        else "duplicate container id"
    )
    with pytest.raises(build.Failure, match=expected_msg):
        with runner.reconcile_after(task.cleanup, "CLEANUP_INCOMPLETE"):
            task.construct(lambda: None)
            task.verify()
            task.verify_identity(
                ROOT,
                {
                    "marketplace-migrate": f"{run}-marketplace:local",
                    "marketplace-seed": f"{run}-marketplace:local",
                    "notification-migrate": f"{run}-notification:local",
                },
            )

    assert task.containers.settlement == "UNKNOWN"
    assert replacement_cid not in double.removed_containers
    assert baseline_cid not in double.removed_containers
    assert replacement_cid in double.containers
    assert double.removed_images == []
    output = capsys.readouterr().out
    assert "PROBE_SETTLEMENT_UNKNOWN" in output
    assert "CLEANUP_INCOMPLETE" in output

    # Explicit reconciliation against the replacement snapshot must also fail cleanly.
    replacement_name = f"{run}-oneoff-{double.conflict_target}"
    replacement_spec = task.containers.expected["/" + replacement_name]
    replacement_snap = {
        ("container", replacement_cid): inv.Resource(
            replacement_cid,
            frozenset({"/" + replacement_name}),
            frozenset(),
            replacement_spec.labels,
        )
    }
    assert task.containers.reconcile(replacement_snap) is False
    assert replacement_cid not in double.removed_containers


def test_lost_output_rejects_conflicting_inventory_vs_name_and_keeps_safe_cleanup(
    containers: ModuleType,
    inv: ModuleType,
    build: ModuleType,
) -> None:
    run = "ci-owned"
    built = make_built_images(inv, run)
    baseline_cid = "f" * 64
    inv_cid = "7" * 64
    name_cid = "8" * 64
    replacement_cid = "9" * 64
    safe_cid = "3" * 64
    baseline = {
        ("container", baseline_cid): inv.Resource(
            baseline_cid, frozenset({"/preexisting"}), frozenset(), ()
        )
    }
    removed: list[str] = []

    tracker = containers.ContainerTracker(
        build.Supervisor(), lambda _: b"", run, baseline
    )
    specs = tracker.register_one_offs(built)
    migrate_spec = specs["marketplace-migrate"]
    seed_spec = specs["marketplace-seed"]
    ntf_spec = specs["notification-migrate"]

    # 1. marketplace-seed returns a conflicting baseline ID on create.
    def conflict_create(args: list[str]) -> bytes:
        assert args[:2] == ["container", "create"]
        return (baseline_cid + "\n").encode("utf-8")

    tracker.cmd = conflict_create
    tracker.attempted.update({migrate_spec.name, seed_spec.name, ntf_spec.name})
    with pytest.raises(build.Failure, match="baseline container collision"):
        tracker._create_one_off(seed_spec, f"{run}-marketplace:local")
    tracker.settlement = "UNKNOWN"

    # 2. During reconcile:
    # - marketplace-migrate has conflicting inventory (inv_cid) vs exact-name (name_cid)
    # - marketplace-seed has an otherwise matching replacement (replacement_cid)
    # - notification-migrate has one unambiguous lost-output owned container (safe_cid)
    inspect_map: dict[str, tuple[str, Any]] = {
        migrate_spec.name: (name_cid, migrate_spec),
        name_cid: (name_cid, migrate_spec),
        inv_cid: (inv_cid, migrate_spec),
        seed_spec.name: (replacement_cid, seed_spec),
        replacement_cid: (replacement_cid, seed_spec),
        ntf_spec.name: (safe_cid, ntf_spec),
        safe_cid: (safe_cid, ntf_spec),
    }

    def reconcile_cmd(
        args: list[str], *, data: bytes = b"", timeout: float = 10
    ) -> bytes:
        if args[:2] == ["container", "inspect"]:
            entry = inspect_map.get(args[-1])
            if entry is None:
                raise build.Failure("command failed (status 1)")
            cid, spec = entry
            return make_container_inspect_payload(
                cid=cid, name=spec.name, image=spec.image_id, labels=dict(spec.labels)
            )
        assert args[:2] == ["container", "rm"]
        assert "-v" not in args and "--force" not in args and "-f" not in args
        removed.append(args[-1])
        return b""

    tracker.cmd = reconcile_cmd
    current = {
        ("container", inv_cid): inv.Resource(
            inv_cid,
            frozenset({"/" + migrate_spec.name}),
            frozenset(),
            migrate_spec.labels,
        ),
        ("container", replacement_cid): inv.Resource(
            replacement_cid,
            frozenset({"/" + seed_spec.name}),
            frozenset(),
            seed_spec.labels,
        ),
    }
    assert tracker.reconcile(current) is False
    assert removed == [safe_cid]
    assert not {inv_cid, name_cid, replacement_cid, baseline_cid}.intersection(removed)
