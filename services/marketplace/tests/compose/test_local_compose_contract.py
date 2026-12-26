"""Contract tests for the integrated local Docker Compose stack (`REL-05`)."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[4]
_DOCKER_DIR = _REPO_ROOT / "docker"
_COMPOSE_FILE = _DOCKER_DIR / "compose.yml"

_REQUIRED_SECRETS: dict[str, str] = {
    "POSTGRES_PASSWORD": "pg-bootstrap-secret-01",
    "MARKETPLACE_MIGRATOR_PASSWORD": "mp-migrator-secret-02",
    "MARKETPLACE_APP_PASSWORD": "mp-app-secret-03",
    "NOTIFICATION_POSTGRES_PASSWORD": "ntf-bootstrap-secret-04",
    "NOTIFICATION_MIGRATOR_PASSWORD": "ntf-migrator-secret-05",
    "NOTIFICATION_APP_PASSWORD": "ntf-app-secret-06",
    "MARKETPLACE_REDIS_PASSWORD": "mp-redis-secret-07",
    "GATEWAY_REDIS_PASSWORD": "gw-redis-secret-08",
    "MARKETPLACE_RABBITMQ_PASSWORD": "mp-rmq-dev-secret-09",
    "NOTIFICATION_RABBITMQ_PASSWORD": "ntf-rmq-dev-secret-10",
    "MARKETPLACE_TEST_RABBITMQ_PASSWORD": "mp-rmq-test-secret-11",
    "NOTIFICATION_TEST_RABBITMQ_PASSWORD": "ntf-rmq-test-secret-12",
    "MARKETPLACE_GATEWAY_SERVICE_TOKEN": "gw-service-token-13",
    "MARKETPLACE_NOTIFICATION_SERVICE_TOKEN": "ntf-service-token-14",
    "TELEGRAM_BOT_TOKEN": "4200001:AbCdEfGhIjKlMnOpQrStUvWxYz0123456789",
}

_DEFAULT_SERVICES = frozenset(
    {
        "marketplace-db",
        "notification-db",
        "redis",
        "rabbitmq",
        "marketplace-migrate",
        "marketplace-seed",
        "notification-migrate",
        "marketplace",
        "notification",
    }
)
_ALL_SERVICES = _DEFAULT_SERVICES | {"telegram-gateway"}
_PYTHON_SERVICES = frozenset(
    {
        "marketplace-migrate",
        "marketplace-seed",
        "notification-migrate",
        "marketplace",
        "notification",
        "telegram-gateway",
    }
)
_ONE_OFF_SERVICES = frozenset(
    {"marketplace-migrate", "marketplace-seed", "notification-migrate"}
)

_EXPECTED_DEPENDS_ON: dict[str, dict[str, str]] = {
    "marketplace-db": {},
    "notification-db": {},
    "redis": {},
    "rabbitmq": {},
    "marketplace-migrate": {"marketplace-db": "service_healthy"},
    "marketplace-seed": {"marketplace-migrate": "service_completed_successfully"},
    "notification-migrate": {"notification-db": "service_healthy"},
    "marketplace": {
        "marketplace-db": "service_healthy",
        "redis": "service_healthy",
        "marketplace-migrate": "service_completed_successfully",
        "marketplace-seed": "service_completed_successfully",
    },
    "notification": {
        "notification-db": "service_healthy",
        "rabbitmq": "service_healthy",
        "notification-migrate": "service_completed_successfully",
        "marketplace": "service_healthy",
    },
    "telegram-gateway": {
        "redis": "service_healthy",
        "marketplace": "service_healthy",
    },
}

_INTERNAL_NETWORKS = frozenset(
    {
        "marketplace_db_net",
        "notification_db_net",
        "redis_net",
        "broker_net",
        "internal_api_net",
    }
)
_NON_INTERNAL_NETWORKS = frozenset({"marketplace_edge", "telegram_egress"})
_EXPECTED_SERVICE_NETWORKS: dict[str, frozenset[str]] = {
    "marketplace-db": frozenset({"marketplace_db_net"}),
    "marketplace-migrate": frozenset({"marketplace_db_net"}),
    "marketplace-seed": frozenset({"marketplace_db_net"}),
    "notification-db": frozenset({"notification_db_net"}),
    "notification-migrate": frozenset({"notification_db_net"}),
    "redis": frozenset({"redis_net"}),
    "rabbitmq": frozenset({"broker_net"}),
    "marketplace": frozenset(
        {"marketplace_db_net", "redis_net", "internal_api_net", "marketplace_edge"}
    ),
    "notification": frozenset(
        {"notification_db_net", "broker_net", "internal_api_net", "telegram_egress"}
    ),
    "telegram-gateway": frozenset({"redis_net", "internal_api_net", "telegram_egress"}),
}

_EXPECTED_ENV_KEYS: dict[str, frozenset[str]] = {
    "marketplace-db": frozenset(
        {
            "POSTGRES_PASSWORD",
            "MARKETPLACE_MIGRATOR_PASSWORD",
            "MARKETPLACE_APP_PASSWORD",
        }
    ),
    "notification-db": frozenset(
        {
            "POSTGRES_PASSWORD",
            "NOTIFICATION_MIGRATOR_PASSWORD",
            "NOTIFICATION_APP_PASSWORD",
        }
    ),
    "redis": frozenset({"MARKETPLACE_REDIS_PASSWORD", "GATEWAY_REDIS_PASSWORD"}),
    "rabbitmq": frozenset(
        {
            "MARKETPLACE_RABBITMQ_PASSWORD",
            "NOTIFICATION_RABBITMQ_PASSWORD",
            "MARKETPLACE_TEST_RABBITMQ_PASSWORD",
            "NOTIFICATION_TEST_RABBITMQ_PASSWORD",
        }
    ),
    "marketplace-migrate": frozenset({"MARKETPLACE_MIGRATION_DATABASE_URL"}),
    "marketplace-seed": frozenset({"MARKETPLACE_MIGRATION_DATABASE_URL"}),
    "notification-migrate": frozenset({"NOTIFICATION_MIGRATION_DATABASE_URL"}),
    "marketplace": frozenset(
        {
            "MARKETPLACE_DATABASE_URL",
            "MARKETPLACE_REDIS_URL",
            "MARKETPLACE_REDIS_TIMEOUT_SECONDS",
            "MARKETPLACE_GATEWAY_SERVICE_TOKEN",
            "MARKETPLACE_NOTIFICATION_SERVICE_TOKEN",
            "MARKETPLACE_REQUIRED_TERMS_VERSION",
            "MARKETPLACE_REQUIRED_PRIVACY_NOTICE_VERSION",
            "MARKETPLACE_LOG_LEVEL",
        }
    ),
    "notification": frozenset(
        {
            "NOTIFICATION_DATABASE_URL",
            "NOTIFICATION_RABBITMQ_URL",
            "NOTIFICATION_RABBITMQ_TIMEOUT_SECONDS",
            "NOTIFICATION_MARKETPLACE_BASE_URL",
            "NOTIFICATION_MARKETPLACE_SERVICE_TOKEN",
            "NOTIFICATION_MARKETPLACE_TIMEOUT_SECONDS",
            "TELEGRAM_BOT_TOKEN",
            "NOTIFICATION_TELEGRAM_TIMEOUT_SECONDS",
            "NOTIFICATION_TELEGRAM_MAX_MESSAGES_PER_SECOND",
            "NOTIFICATION_TELEGRAM_PER_CHAT_MIN_INTERVAL_SECONDS",
            "NOTIFICATION_LOG_LEVEL",
        }
    ),
    "telegram-gateway": frozenset(
        {
            "TELEGRAM_BOT_TOKEN",
            "GATEWAY_UPDATE_MODE",
            "GATEWAY_LOG_LEVEL",
            "GATEWAY_TERMS_VERSION",
            "GATEWAY_PRIVACY_NOTICE_VERSION",
            "GATEWAY_DISCLOSURE_CONSENT_VERSION",
            "GATEWAY_MARKETPLACE_BASE_URL",
            "GATEWAY_MARKETPLACE_SERVICE_TOKEN",
            "GATEWAY_MARKETPLACE_TIMEOUT_SECONDS",
            "GATEWAY_REDIS_URL",
            "GATEWAY_REDIS_TIMEOUT_SECONDS",
            "GATEWAY_FSM_TTL_SECONDS",
        }
    ),
}

_STANDALONE_IMAGE_FILES: dict[str, Path] = {
    "marketplace-db": _DOCKER_DIR / "marketplace-db.compose.yml",
    "notification-db": _DOCKER_DIR / "notification-db.compose.yml",
    "redis": _DOCKER_DIR / "redis.compose.yml",
    "rabbitmq": _DOCKER_DIR / "rabbitmq.compose.yml",
}

_EXPECTED_BUILD_DOCKERFILES: dict[str, str] = {
    "marketplace": "docker/marketplace.Dockerfile",
    "notification": "docker/notification.Dockerfile",
    "telegram-gateway": "docker/gateway.Dockerfile",
}

_EXPECTED_BIND_MOUNTS: dict[str, tuple[tuple[Path, str, bool], ...]] = {
    "marketplace-db": (
        (_DOCKER_DIR / "postgres", "/docker-entrypoint-initdb.d", True),
    ),
    "notification-db": (
        (_DOCKER_DIR / "notification-postgres", "/docker-entrypoint-initdb.d", True),
    ),
    "redis": (
        (
            _DOCKER_DIR / "redis" / "entrypoint.sh",
            "/usr/local/bin/marketplace-redis-entrypoint.sh",
            True,
        ),
    ),
    "rabbitmq": (
        (_DOCKER_DIR / "rabbitmq", "/usr/local/lib/marketplace-rabbitmq", True),
    ),
}

_EXPECTED_NAMED_VOLUMES: dict[str, tuple[tuple[str, str], ...]] = {
    "marketplace-db": (("marketplace_db_data", "/var/lib/postgresql/data"),),
    "notification-db": (("notification_db_data", "/var/lib/postgresql/data"),),
    "rabbitmq": (("rabbitmq_data", "/var/lib/rabbitmq"),),
}

_FORBIDDEN_RAW_DIRECTIVES: tuple[str, ...] = (
    "env_file",
    "include",
    "extends",
    "additional_contexts",
    "configs",
    "secrets",
)

_NONPUBLIC_PATH_CANARIES: tuple[str, ...] = (
    ".env",
    ".env.local",
    ".env.example",
    "secret.key",
    "backup.dump",
    "NOTES.md",
    "notes/internal",
    "guides/local",
)


def _clean_env(
    build_context: Path | None,
    *,
    overrides: dict[str, str | None] | None = None,
) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("PATH", "HOME", "TMPDIR", "USER", "LC_ALL", "LANG"):
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    env.update(_REQUIRED_SECRETS)
    if build_context is not None:
        env["COMPOSE_BUILD_CONTEXT"] = str(build_context)
    if overrides:
        for key, value in overrides.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    return env


def _run_compose_config(
    env: dict[str, str],
    *,
    profiles: tuple[str, ...] = (),
    extra_files: tuple[Path, ...] = (),
) -> subprocess.CompletedProcess[str]:
    cmd: list[str] = [
        "docker",
        "compose",
        "--env-file",
        "/dev/null",
        "-f",
        str(_COMPOSE_FILE),
    ]
    for extra in extra_files:
        cmd.extend(["-f", str(extra)])
    for profile in profiles:
        cmd.extend(["--profile", profile])
    cmd.extend(["config", "--format", "json"])
    return subprocess.run(
        cmd,
        cwd=str(_REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _load_config(
    tmp_path: Path,
    *,
    profiles: tuple[str, ...] = (),
    overrides: dict[str, str | None] | None = None,
    extra_files: tuple[Path, ...] = (),
) -> dict[str, Any]:
    ctx_dir = tmp_path / "allowlisted-ctx"
    ctx_dir.mkdir(exist_ok=True)
    result = _run_compose_config(
        _clean_env(ctx_dir, overrides=overrides),
        profiles=profiles,
        extra_files=extra_files,
    )
    assert result.returncode == 0, f"docker compose config failed: {result.stderr}"
    parsed = json.loads(result.stdout)
    assert isinstance(parsed, dict)
    return parsed


def _read_raw_compose() -> str:
    assert _COMPOSE_FILE.is_file(), f"Missing {_COMPOSE_FILE}"
    return _COMPOSE_FILE.read_text(encoding="utf-8")


def _extract_pinned_image(compose_path: Path) -> str:
    text = compose_path.read_text(encoding="utf-8")
    matches = re.findall(r"^\s*image:\s*(\S+@sha256:[0-9a-f]{64})\s*$", text, re.M)
    assert len(matches) == 1, f"Expected single pinned image in {compose_path}"
    return matches[0]


def _extract_service_mounts(
    service: dict[str, Any],
) -> tuple[list[tuple[Path, str, bool]], list[tuple[str, str]]]:
    binds: list[tuple[Path, str, bool]] = []
    named: list[tuple[str, str]] = []
    for mount in service.get("volumes") or []:
        mount_type = mount["type"]
        assert mount_type in {"bind", "volume"}, f"Unexpected mount type: {mount_type}"
        if mount_type == "bind":
            source_path = Path(mount["source"]).resolve()
            assert source_path.is_relative_to(_DOCKER_DIR.resolve())
            assert source_path.exists(), f"Bind mount source missing: {source_path}"
            binds.append((source_path, mount["target"], bool(mount.get("read_only"))))
        else:
            named.append((mount["source"], mount["target"]))
    return binds, named


def test_compose_raw_source_blocks_unsafe_build_context_and_host_path_directives() -> (
    None
):
    raw = _read_raw_compose()
    context_values = re.findall(r"^\s*context:\s*(.+?)\s*$", raw, re.M)
    assert len(context_values) == len(_EXPECTED_BUILD_DOCKERFILES)
    for context_value in context_values:
        assert re.fullmatch(r"\$\{COMPOSE_BUILD_CONTEXT:\?[^}]+\}", context_value)
    assert not re.search(r"^\s*context:\s*['\"]?\.\.?['\"]?\s*$", raw, re.M)
    assert "${COMPOSE_BUILD_CONTEXT:-" not in raw
    assert "${COMPOSE_BUILD_CONTEXT-" not in raw
    assert "../" not in raw
    for directive in _FORBIDDEN_RAW_DIRECTIVES:
        assert not re.search(rf"^\s*{directive}\s*:", raw, re.M)
    for nonpublic_canary in _NONPUBLIC_PATH_CANARIES:
        assert nonpublic_canary not in raw


def test_compose_resolved_host_sources_match_strict_public_allowlist(
    tmp_path: Path,
) -> None:
    ctx_dir = tmp_path / "allowlisted-ctx"
    ctx_dir.mkdir()
    cfg = _load_config(tmp_path, profiles=("gateway",))
    assert not cfg.get("configs")
    assert not cfg.get("secrets")

    services = cfg["services"]
    assert set(services) == _ALL_SERVICES

    for name, service in services.items():
        assert not service.get("env_file")
        assert not service.get("configs")
        assert not service.get("secrets")
        assert not service.get("extends")

        if name in _EXPECTED_BUILD_DOCKERFILES:
            build = service["build"]
            assert set(build) == {"context", "dockerfile"}
            resolved_ctx = Path(build["context"]).resolve()
            assert resolved_ctx == ctx_dir.resolve()
            assert resolved_ctx != _REPO_ROOT.resolve()
            assert build["dockerfile"] == _EXPECTED_BUILD_DOCKERFILES[name]
            assert (_REPO_ROOT / build["dockerfile"]).is_file()
        else:
            assert "build" not in service

        actual_binds, actual_named = _extract_service_mounts(service)
        expected_binds = [
            (source.resolve(), target, read_only)
            for source, target, read_only in _EXPECTED_BIND_MOUNTS.get(name, ())
        ]
        assert actual_binds == expected_binds, f"Bind mount mismatch for {name}"
        assert actual_named == list(_EXPECTED_NAMED_VOLUMES.get(name, ()))


@pytest.mark.parametrize("ctx_override", [None, ""])
@pytest.mark.parametrize("profiles", [(), ("gateway",)])
def test_missing_or_blank_build_context_fails_closed(
    ctx_override: str | None,
    profiles: tuple[str, ...],
) -> None:
    assert _COMPOSE_FILE.is_file(), f"Missing {_COMPOSE_FILE}"
    env = _clean_env(None, overrides={"COMPOSE_BUILD_CONTEXT": ctx_override})
    result = _run_compose_config(env, profiles=profiles)
    assert result.returncode != 0
    assert "COMPOSE_BUILD_CONTEXT" in result.stderr


def test_build_definitions_and_matching_image_tags(tmp_path: Path) -> None:
    ctx_dir = tmp_path / "allowlisted-ctx"
    ctx_dir.mkdir()
    default_cfg = _load_config(tmp_path, profiles=("gateway",))
    services = default_cfg["services"]

    expected_dockerfiles = {
        "marketplace": "docker/marketplace.Dockerfile",
        "notification": "docker/notification.Dockerfile",
        "telegram-gateway": "docker/gateway.Dockerfile",
    }
    for name, dockerfile in expected_dockerfiles.items():
        build = services[name]["build"]
        assert Path(build["context"]).resolve() == ctx_dir.resolve()
        assert build["dockerfile"] == dockerfile

    assert services["marketplace"]["image"] == "marketplace:local"
    assert services["marketplace-migrate"]["image"] == "marketplace:local"
    assert services["marketplace-seed"]["image"] == "marketplace:local"
    assert services["notification"]["image"] == "notification:local"
    assert services["notification-migrate"]["image"] == "notification:local"
    assert services["telegram-gateway"]["image"] == "telegram-gateway:local"

    for name in _ONE_OFF_SERVICES:
        assert "build" not in services[name]
        assert services[name]["restart"] == "no"
    assert services["marketplace-migrate"]["healthcheck"] == {"disable": True}
    assert services["marketplace-seed"]["healthcheck"] == {"disable": True}

    custom_cfg = _load_config(
        tmp_path,
        profiles=("gateway",),
        overrides={
            "MARKETPLACE_IMAGE": "marketplace:rel05-run1",
            "NOTIFICATION_IMAGE": "notification:rel05-run1",
            "GATEWAY_IMAGE": "telegram-gateway:rel05-run1",
        },
    )
    c_services = custom_cfg["services"]
    assert c_services["marketplace"]["image"] == "marketplace:rel05-run1"
    assert c_services["marketplace-migrate"]["image"] == "marketplace:rel05-run1"
    assert c_services["marketplace-seed"]["image"] == "marketplace:rel05-run1"
    assert c_services["notification"]["image"] == "notification:rel05-run1"
    assert c_services["notification-migrate"]["image"] == "notification:rel05-run1"
    assert c_services["telegram-gateway"]["image"] == "telegram-gateway:rel05-run1"


def test_gateway_profile_opt_in_and_project_name(tmp_path: Path) -> None:
    default_cfg = _load_config(tmp_path)
    assert default_cfg["name"] == "marketplace-local"
    assert set(default_cfg["services"]) == _DEFAULT_SERVICES
    assert "telegram-gateway" not in default_cfg["services"]

    gw_cfg = _load_config(tmp_path, profiles=("gateway",))
    assert set(gw_cfg["services"]) == _ALL_SERVICES
    assert gw_cfg["services"]["telegram-gateway"]["profiles"] == ["gateway"]


def test_dependency_conditions_and_service_independence(tmp_path: Path) -> None:
    cfg = _load_config(tmp_path, profiles=("gateway",))
    services = cfg["services"]

    for name, expected in _EXPECTED_DEPENDS_ON.items():
        raw_deps = services[name].get("depends_on") or {}
        actual = {dep: spec["condition"] for dep, spec in raw_deps.items()}
        assert actual == expected, f"Dependency mismatch for {name}"

    mp_deps = set(services["marketplace"]["depends_on"])
    assert mp_deps.isdisjoint({"notification-migrate", "notification-db", "rabbitmq"})
    ntf_deps = set(services["notification"]["depends_on"])
    assert ntf_deps.isdisjoint({"marketplace-db", "redis"})


def test_network_segmentation_and_egress_internal_override(tmp_path: Path) -> None:
    cfg = _load_config(tmp_path, profiles=("gateway",))
    networks = cfg["networks"]
    assert set(networks) == _INTERNAL_NETWORKS | _NON_INTERNAL_NETWORKS
    for net in _INTERNAL_NETWORKS:
        assert networks[net].get("internal") is True
    for net in _NON_INTERNAL_NETWORKS:
        assert not networks[net].get("internal", False)

    for service_name, expected_nets in _EXPECTED_SERVICE_NETWORKS.items():
        actual_nets = set(cfg["services"][service_name]["networks"])
        assert actual_nets == expected_nets, f"Network mismatch for {service_name}"

    override_file = tmp_path / "offline-override.yml"
    override_file.write_text(
        "networks:\n  telegram_egress:\n    internal: true\n",
        encoding="utf-8",
    )
    offline_cfg = _load_config(
        tmp_path,
        profiles=("gateway",),
        extra_files=(override_file,),
    )
    assert offline_cfg["networks"]["telegram_egress"].get("internal") is True


@pytest.mark.parametrize("missing_key", sorted(_REQUIRED_SECRETS))
def test_omitting_any_required_secret_fails_closed(
    tmp_path: Path,
    missing_key: str,
) -> None:
    assert _COMPOSE_FILE.is_file(), f"Missing {_COMPOSE_FILE}"
    ctx_dir = tmp_path / "allowlisted-ctx"
    ctx_dir.mkdir(exist_ok=True)
    env = _clean_env(ctx_dir, overrides={missing_key: None})
    result = _run_compose_config(env, profiles=("gateway",))
    assert result.returncode != 0
    assert missing_key in result.stderr


def test_env_allowlists_token_policy_pairing_and_no_publisher_leak(
    tmp_path: Path,
) -> None:
    cfg = _load_config(
        tmp_path,
        profiles=("gateway",),
        overrides={
            "MARKETPLACE_REQUIRED_TERMS_VERSION": "terms-v9",
            "MARKETPLACE_REQUIRED_PRIVACY_NOTICE_VERSION": "privacy-v9",
        },
    )
    services = cfg["services"]

    for name, expected_keys in _EXPECTED_ENV_KEYS.items():
        actual_env = services[name].get("environment") or {}
        assert set(actual_env) == expected_keys, f"Env key mismatch for {name}"

    mp_env = services["marketplace"]["environment"]
    ntf_env = services["notification"]["environment"]
    gw_env = services["telegram-gateway"]["environment"]

    assert (
        mp_env["MARKETPLACE_GATEWAY_SERVICE_TOKEN"]
        == gw_env["GATEWAY_MARKETPLACE_SERVICE_TOKEN"]
        == _REQUIRED_SECRETS["MARKETPLACE_GATEWAY_SERVICE_TOKEN"]
    )
    assert (
        mp_env["MARKETPLACE_NOTIFICATION_SERVICE_TOKEN"]
        == ntf_env["NOTIFICATION_MARKETPLACE_SERVICE_TOKEN"]
        == _REQUIRED_SECRETS["MARKETPLACE_NOTIFICATION_SERVICE_TOKEN"]
    )
    assert (
        mp_env["MARKETPLACE_REQUIRED_TERMS_VERSION"]
        == gw_env["GATEWAY_TERMS_VERSION"]
        == "terms-v9"
    )
    assert (
        mp_env["MARKETPLACE_REQUIRED_PRIVACY_NOTICE_VERSION"]
        == gw_env["GATEWAY_PRIVACY_NOTICE_VERSION"]
        == "privacy-v9"
    )
    assert ntf_env["NOTIFICATION_MARKETPLACE_BASE_URL"] == "http://marketplace:8000"
    assert gw_env["GATEWAY_MARKETPLACE_BASE_URL"] == "http://marketplace:8000"
    assert (
        services["notification-db"]["environment"]["POSTGRES_PASSWORD"]
        == _REQUIRED_SECRETS["NOTIFICATION_POSTGRES_PASSWORD"]
    )

    pub_secret = _REQUIRED_SECRETS["MARKETPLACE_RABBITMQ_PASSWORD"]
    for name in _PYTHON_SERVICES:
        serialized = json.dumps(services[name]["environment"], sort_keys=True)
        assert "marketplace_publisher" not in serialized
        assert pub_secret not in serialized


def test_service_connection_urls_and_role_boundaries(tmp_path: Path) -> None:
    cfg = _load_config(tmp_path, profiles=("gateway",))
    services = cfg["services"]

    mig_url = (
        "postgresql+psycopg://marketplace_migrator:"
        f"{_REQUIRED_SECRETS['MARKETPLACE_MIGRATOR_PASSWORD']}"
        "@marketplace-db:5432/marketplace"
    )
    assert (
        services["marketplace-migrate"]["environment"][
            "MARKETPLACE_MIGRATION_DATABASE_URL"
        ]
        == mig_url
    )
    assert (
        services["marketplace-seed"]["environment"][
            "MARKETPLACE_MIGRATION_DATABASE_URL"
        ]
        == mig_url
    )
    assert (
        services["notification-migrate"]["environment"][
            "NOTIFICATION_MIGRATION_DATABASE_URL"
        ]
        == "postgresql+psycopg://notification_migrator:"
        f"{_REQUIRED_SECRETS['NOTIFICATION_MIGRATOR_PASSWORD']}"
        "@notification-db:5432/notification"
    )
    assert (
        services["marketplace"]["environment"]["MARKETPLACE_DATABASE_URL"]
        == "postgresql+psycopg://marketplace_app:"
        f"{_REQUIRED_SECRETS['MARKETPLACE_APP_PASSWORD']}"
        "@marketplace-db:5432/marketplace"
    )
    assert (
        services["marketplace"]["environment"]["MARKETPLACE_REDIS_URL"]
        == f"redis://marketplace_rl:{_REQUIRED_SECRETS['MARKETPLACE_REDIS_PASSWORD']}"
        "@redis:6379/0"
    )
    assert (
        services["notification"]["environment"]["NOTIFICATION_DATABASE_URL"]
        == "postgresql+psycopg://notification_app:"
        f"{_REQUIRED_SECRETS['NOTIFICATION_APP_PASSWORD']}"
        "@notification-db:5432/notification"
    )
    assert (
        services["notification"]["environment"]["NOTIFICATION_RABBITMQ_URL"]
        == "amqp://notification_consumer:"
        f"{_REQUIRED_SECRETS['NOTIFICATION_RABBITMQ_PASSWORD']}"
        "@rabbitmq:5672/marketplace_dev"
    )
    assert (
        services["telegram-gateway"]["environment"]["GATEWAY_REDIS_URL"]
        == f"redis://gateway_fsm:{_REQUIRED_SECRETS['GATEWAY_REDIS_PASSWORD']}"
        "@redis:6379/0"
    )


def test_loopback_publication_hardening_redis_disposability_and_pinned_digests(
    tmp_path: Path,
) -> None:
    cfg = _load_config(tmp_path, profiles=("gateway",))
    services = cfg["services"]

    mp_ports = services["marketplace"]["ports"]
    assert len(mp_ports) == 1
    assert mp_ports[0]["host_ip"] == "127.0.0.1"
    assert int(mp_ports[0]["target"]) == 8000
    assert str(mp_ports[0]["published"]) == "8000"

    custom_port_cfg = _load_config(
        tmp_path, overrides={"MARKETPLACE_HTTP_PORT": "18080"}
    )
    assert str(custom_port_cfg["services"]["marketplace"]["ports"][0]["published"]) == (
        "18080"
    )

    for name in _ALL_SERVICES - {"marketplace"}:
        assert not services[name].get("ports"), f"Unexpected host port on {name}"

    for name in _PYTHON_SERVICES:
        assert services[name].get("read_only") is True
        tmpfs = services[name].get("tmpfs") or []
        assert "/tmp:rw,noexec,nosuid,nodev,size=16m" in tmpfs

    redis_svc = services["redis"]
    assert redis_svc["user"] == "redis"
    assert set(redis_svc.get("tmpfs") or []) == {"/tmp", "/data"}
    assert set(cfg["volumes"]) == {
        "marketplace_db_data",
        "notification_db_data",
        "rabbitmq_data",
    }

    for svc_name, standalone_path in _STANDALONE_IMAGE_FILES.items():
        expected_image = _extract_pinned_image(standalone_path)
        assert services[svc_name]["image"] == expected_image
