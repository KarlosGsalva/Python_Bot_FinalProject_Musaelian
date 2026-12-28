"""Verify actual public image inputs and resolved Compose config, without a daemon."""

from __future__ import annotations

import hashlib
import json
import re
import stat
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from processes import Cancelled, Failure, Supervisor

SERVICES = {
    "marketplace": "marketplace",
    "notification": "notification",
    "telegram-gateway": "gateway",
}
ONE_OFF_OWNERS = {
    "marketplace-migrate": "marketplace",
    "marketplace-seed": "marketplace",
    "notification-migrate": "notification",
}
PACKAGES = ("marketplace", "notification", "telegram_gateway")
REQUIRED = {
    ".dockerignore",
    ".python-version",
    "pyproject.toml",
    "uv.lock",
    *(f"docker/{name}.Dockerfile" for name in SERVICES.values()),
    "docker/gateway.Dockerfile.dockerignore",
    "docker/notification.Dockerfile.dockerignore",
    *(f"services/{name}/pyproject.toml" for name in PACKAGES),
    *(f"services/{name}/src/{name}/__init__.py" for name in PACKAGES),
    *(
        f"services/{name}/{file}"
        for name in ("marketplace", "notification")
        for file in ("alembic.ini", "migrations/env.py")
    ),
    "services/marketplace/src/marketplace/discovery/infrastructure/city_seed.json",
}
CONFIG = {
    "docker/compose.yml": "100644",
    "docker/postgres/init-marketplace-db.sql": "100644",
    "docker/notification-postgres/init-notification-db.sql": "100644",
    "docker/redis/entrypoint.sh": "100644",
    "docker/rabbitmq/entrypoint.sh": "100755",
}
# Review changes to this exact public source before allowing Compose to read it.
# A resolved-config check alone cannot prevent external YAML includes or env reads.
COMPOSE_SHA256 = "ebff624b6b0452009fa5410894a074affb6c2d0747336537061dd61494be55bc"
SYNTHETIC_KEYS = (
    "POSTGRES_PASSWORD",
    "MARKETPLACE_MIGRATOR_PASSWORD",
    "MARKETPLACE_APP_PASSWORD",
    "NOTIFICATION_POSTGRES_PASSWORD",
    "NOTIFICATION_MIGRATOR_PASSWORD",
    "NOTIFICATION_APP_PASSWORD",
    "MARKETPLACE_REDIS_PASSWORD",
    "GATEWAY_REDIS_PASSWORD",
    "MARKETPLACE_RABBITMQ_PASSWORD",
    "NOTIFICATION_RABBITMQ_PASSWORD",
    "MARKETPLACE_TEST_RABBITMQ_PASSWORD",
    "NOTIFICATION_TEST_RABBITMQ_PASSWORD",
    "MARKETPLACE_GATEWAY_SERVICE_TOKEN",
    "MARKETPLACE_NOTIFICATION_SERVICE_TOKEN",
    "TELEGRAM_BOT_TOKEN",
)
Entry = tuple[str, str]


def require(condition: bool, message: str) -> None:
    if not condition:
        raise Failure(message)


def environment(root: Path) -> dict[str, str]:
    home, config = root / "home", root / "docker-config"
    home.mkdir(mode=0o700)
    config.mkdir(mode=0o700)
    return {
        "HOME": str(home),
        "DOCKER_CONFIG": str(config),
        "DOCKER_HOST": f"unix://{root}/no-daemon.sock",
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }


def build_input(path: str) -> bool:
    """Select the full approved union; validate matching paths separately."""
    if path in REQUIRED:
        return True
    return bool(
        re.fullmatch(
            r"services/(?:marketplace|notification|telegram_gateway)/src/.*\.py"
            r"|services/(?:marketplace|notification)/migrations/versions/[^/]+\.py",
            path,
            flags=re.DOTALL,
        )
    )


def manifest(tree: bytes) -> dict[str, Entry]:
    result: dict[str, Entry] = {}
    seen: set[str] = set()
    for line in tree.removesuffix(b"\0").split(b"\0"):
        metadata, raw_path = line.split(b"\t", 1)
        mode, kind, oid = metadata.decode("ascii").split()
        path = raw_path.decode("utf-8")
        require(path not in seen, "duplicate Git input")
        seen.add(path)
        if not (build_input(path) or path in CONFIG):
            continue
        if path not in REQUIRED and path not in CONFIG:
            require(
                bool(re.fullmatch(r"(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]+\.py", path)),
                "unsafe input path",
            )
        require(
            mode == CONFIG.get(path, "100644") and kind == "blob",
            "unsafe input type or mode",
        )
        require(
            bool(re.fullmatch(r"[a-f0-9]{40}", oid)), "invalid input object identity"
        )
        result[path] = (mode, oid)
    require(REQUIRED | CONFIG.keys() <= result.keys(), "required public input missing")
    return dict(sorted(result.items()))


def blobs(raw: bytes, entries: dict[str, Entry]) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    cursor = 0
    for path, (_, oid) in entries.items():
        end = raw.index(b"\n", cursor)
        actual, kind, size = raw[cursor:end].decode("ascii").split()
        count = int(size)
        require(
            actual == oid and kind == "blob" and count >= 0, "invalid blob response"
        )
        cursor = end + 1
        data = raw[cursor : cursor + count]
        digest = hashlib.sha1(
            f"blob {count}\0".encode() + data, usedforsecurity=False
        ).hexdigest()
        require(
            digest == oid and raw[cursor + count : cursor + count + 1] == b"\n",
            "blob integrity mismatch",
        )
        result[path] = data
        cursor += count + 1
    require(cursor == len(raw), "unexpected blob data")
    return result


def materialize(root: Path, entries: dict[str, Entry], data: dict[str, bytes]) -> None:
    root.mkdir(mode=0o700)
    for path, (mode, _) in entries.items():
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        with file.open("xb") as stream:
            stream.write(data[path])
        file.chmod(int(mode[-3:], 8))
    reconcile(root, entries, data)


def reconcile(root: Path, entries: dict[str, Entry], data: dict[str, bytes]) -> None:
    files: list[str] = []
    for file in root.rglob("*"):
        require(not file.is_symlink(), "unsafe extracted symlink")
        if file.is_dir():
            continue
        path = file.relative_to(root).as_posix()
        require(path in entries and file.is_file(), "unexpected extracted file")
        require(
            stat.S_IMODE(file.stat().st_mode) == int(entries[path][0][-3:], 8),
            "extracted mode mismatch",
        )
        require(file.read_bytes() == data[path], "extracted content mismatch")
        files.append(path)
    require(sorted(files) == sorted(entries), "extracted manifest mismatch")


def extract(
    runner: Supervisor,
    repo: Path,
    root: Path,
    env: dict[str, str],
) -> tuple[Path, Path, int]:
    git = ["/usr/bin/git"]
    base = (
        runner.run(git + ["rev-parse", "--verify", "HEAD^{commit}"], cwd=repo, env=env)
        .decode()
        .strip()
    )
    require(bool(re.fullmatch(r"[a-f0-9]{40}", base)), "invalid Git revision")
    entries = manifest(
        runner.run(git + ["ls-tree", "-r", "-z", base], cwd=repo, env=env)
    )
    query = "".join(f"{oid}\n" for _, oid in entries.values()).encode()
    data = blobs(
        runner.run(git + ["cat-file", "--batch"], cwd=repo, env=env, data=query),
        entries,
    )
    context, config = root / "context", root / "config"
    build = {path: value for path, value in entries.items() if path not in CONFIG}
    materialize(context, build, data)
    materialize(config, {path: entries[path] for path in CONFIG}, data)
    require(
        hashlib.sha256(data["docker/compose.yml"]).hexdigest() == COMPOSE_SHA256,
        "Compose source requires safety review",
    )
    return context, config, len(build)


def ownership(run: str, service: str) -> dict[str, str]:
    return {"org.marketplace.ci.run": run, "org.marketplace.ci.service": service}


def compose_env(env: dict[str, str], run: str) -> dict[str, str]:
    return {
        **env,
        **{
            key: f"synthetic-{index}-{run}"
            for index, key in enumerate(SYNTHETIC_KEYS, 1)
        },
        **{
            f"{name.upper()}_IMAGE": f"{run}-{service}:local"
            for service, name in SERVICES.items()
        },
    }


def override(run: str) -> dict[str, Any]:
    return {
        "services": {
            service: {
                "labels": ownership(run, service),
                "build": {"labels": ownership(run, service)},
            }
            for service in SERVICES
        }
    }


def verify_build(service: str, config: dict[str, Any], context: Path, run: str) -> None:
    expected = {
        "context": str(context),
        "dockerfile": f"docker/{SERVICES[service]}.Dockerfile",
        "labels": ownership(run, service),
    }
    require(config.get("build") == expected, "unexpected resolved build definition")
    require(
        config.get("image") == f"{run}-{service}:local", "unexpected application image"
    )
    require(
        config.get("labels") == ownership(run, service), "unexpected service ownership"
    )


def verify_binds(services: dict[str, Any], config: Path) -> None:
    expected = {
        (
            "marketplace-db",
            str(config / "docker/postgres"),
            "/docker-entrypoint-initdb.d",
        ),
        (
            "notification-db",
            str(config / "docker/notification-postgres"),
            "/docker-entrypoint-initdb.d",
        ),
        (
            "redis",
            str(config / "docker/redis/entrypoint.sh"),
            "/usr/local/bin/marketplace-redis-entrypoint.sh",
        ),
        (
            "rabbitmq",
            str(config / "docker/rabbitmq"),
            "/usr/local/lib/marketplace-rabbitmq",
        ),
    }
    actual = []
    for service, definition in services.items():
        for volume in definition.get("volumes", []):
            if volume["type"] == "bind":
                require(volume.get("read_only") is True, "writable bind")
                actual.append((service, volume["source"], volume["target"]))
            else:
                require(volume["type"] == "volume", "unknown mount type")
    require(sorted(actual) == sorted(expected), "unexpected bind sources")


def verify_resolved(
    resolved: dict[str, Any], context: Path, config: Path, run: str
) -> dict[str, str]:
    services = resolved["services"]
    require(resolved["name"] == run, "unexpected project name")
    require(
        set(services)
        == set(SERVICES)
        | ONE_OFF_OWNERS.keys()
        | {"marketplace-db", "notification-db", "redis", "rabbitmq"},
        "unexpected service set",
    )
    require(
        {key for key, value in services.items() if "build" in value} == set(SERVICES),
        "unexpected build service set",
    )
    for service in SERVICES:
        verify_build(service, services[service], context, run)
    one_offs: dict[str, str] = {}
    for service, owner in ONE_OFF_OWNERS.items():
        image = services[service]["image"]
        require(
            image == services[owner]["image"] and isinstance(image, str),
            "unexpected one-off image association",
        )
        one_offs[service] = image
    verify_binds(services, config)
    return one_offs


def resolve_config(
    runner: Supervisor,
    root: Path,
    context: Path,
    config: Path,
    env: dict[str, str],
) -> tuple[str, list[str], dict[str, str], dict[str, str]]:
    run = "ci-" + uuid.uuid4().hex
    env = compose_env(env, run)
    labels = root / "ownership.json"
    labels.write_text(json.dumps(override(run)), encoding="utf-8")
    args = [
        "/usr/bin/docker",
        "compose",
        "--env-file",
        "/dev/null",
        "-p",
        run,
        "-f",
        str(config / "docker/compose.yml"),
        "-f",
        str(labels),
        "--profile",
        "gateway",
        "config",
        "--format",
        "json",
    ]
    error = b"Set COMPOSE_BUILD_CONTEXT to a validated allowlisted public build context directory"
    runner.run(args, cwd=root, env=env, expected_error=error)
    runner.run(
        args, cwd=root, env={**env, "COMPOSE_BUILD_CONTEXT": ""}, expected_error=error
    )
    raw = runner.run(args, cwd=root, env={**env, "COMPOSE_BUILD_CONTEXT": str(context)})
    one_offs = verify_resolved(json.loads(raw), context, config, run)
    return run, args[:-3], {**env, "COMPOSE_BUILD_CONTEXT": str(context)}, one_offs


def verify_config(
    runner: Supervisor,
    root: Path,
    context: Path,
    config: Path,
    env: dict[str, str],
) -> tuple[str, list[str], dict[str, str]]:
    return resolve_config(runner, root, context, config, env)[:3]


def main() -> int:
    try:
        with Supervisor() as runner:
            directory = TemporaryDirectory(prefix="compose-inputs-", dir="/tmp")
            with runner.reconcile_after(
                directory.cleanup, "temporary workspace cleanup failed"
            ):
                root = Path(directory.name)
                env = environment(root)
                context, config, count = extract(runner, Path.cwd(), root, env)
                verify_config(runner, root, context, config, env)
                runner.check()
        print(
            f"build-input verification passed: {count} build inputs, {len(CONFIG)} separate configuration inputs; image construction not verified"
        )
    except Cancelled as error:
        print(str(error))
        return error.status
    except Failure as error:
        print(str(error))
        return 1
    except OSError, ValueError, KeyError, TypeError:
        print("input verification failed or cleanup incomplete")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
