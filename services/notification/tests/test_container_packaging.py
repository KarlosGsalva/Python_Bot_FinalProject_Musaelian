"""Contract checks for Notification Service container packaging files."""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
DOCKERFILE_PATH = REPO_ROOT / "docker" / "notification.Dockerfile"
DOCKERIGNORE_PATH = REPO_ROOT / "docker" / "notification.Dockerfile.dockerignore"
NOTIFICATION_SRC_DIR = REPO_ROOT / "services" / "notification" / "src"
NOTIFICATION_MIGRATIONS_DIR = REPO_ROOT / "services" / "notification" / "migrations"

EXPECTED_BUILDER_IMAGE = (
    "ghcr.io/astral-sh/uv:0.13.13-trixie-slim@"
    "sha256:30ec12669a921f9bc865bac187cd8fe402d9ef79f88a9d1c2caec8ab41af1705"
)
EXPECTED_RUNTIME_IMAGE = (
    "debian:trixie-slim@"
    "sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979"
)
EXPECTED_CMD = [
    "/opt/venv/bin/python",
    "-I",
    "-B",
    "-m",
    "notification",
]
EXPECTED_ALLOW_PATTERNS = [
    "docker/notification.Dockerfile",
    "pyproject.toml",
    "uv.lock",
    ".python-version",
    "services/marketplace/pyproject.toml",
    "services/telegram_gateway/pyproject.toml",
    "services/notification/pyproject.toml",
    "services/notification/src/**/*.py",
    "services/notification/alembic.ini",
    "services/notification/migrations/env.py",
    "services/notification/migrations/versions/*.py",
]
EXPECTED_REEXCLUDE_PATTERNS = [
    "**/__pycache__",
    "**/__pycache__/**",
    "**/*.py[cod]",
]


def _logical_dockerfile_lines(text: str) -> list[str]:
    lines: list[str] = []
    buffer = ""
    for raw in text.splitlines():
        stripped = raw.strip()
        if not buffer and (not stripped or stripped.startswith("#")):
            continue
        if stripped.endswith("\\"):
            buffer += stripped[:-1].rstrip() + " "
        else:
            buffer += stripped
            lines.append(buffer.strip())
            buffer = ""
    if buffer:
        lines.append(buffer.strip())
    return lines


def _parse_stages(text: str) -> dict[str, list[tuple[str, str]]]:
    stages: dict[str, list[tuple[str, str]]] = {}
    current_stage: str | None = None
    for line in _logical_dockerfile_lines(text):
        keyword, _, rest = line.partition(" ")
        instruction = keyword.upper()
        value = rest.strip()
        if instruction == "FROM":
            match = re.fullmatch(r"(\S+)\s+AS\s+([A-Za-z0-9_-]+)", value)
            assert match is not None, f"Expected named FROM stage: {line}"
            current_stage = match.group(2)
            stages[current_stage] = [("FROM", match.group(1))]
        else:
            assert current_stage is not None, f"Instruction before FROM: {line}"
            stages[current_stage].append((instruction, value))
    return stages


def _parse_env_pairs(instructions: list[tuple[str, str]]) -> dict[str, str]:
    env_map: dict[str, str] = {}
    for instruction, value in instructions:
        if instruction != "ENV":
            continue
        for token in shlex.split(value):
            key, sep, env_val = token.partition("=")
            assert sep == "=", f"Expected KEY=VALUE form in ENV: {value}"
            env_map[key] = env_val
    return env_map


def _dockerignore_rules(text: str) -> list[str]:
    rules: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        rules.append(line)
    return rules


def _single_glob_token(pattern: str, idx: int) -> str:
    ch = pattern[idx]
    if ch == "*":
        return "[^/]*"
    if ch == "?":
        return "[^/]"
    if ch == "[":
        end = pattern.find("]", idx + 1)
        if end != -1:
            return pattern[idx : end + 1]
    return re.escape(ch)


def _glob_token_step(pattern: str, idx: int) -> int:
    if pattern[idx] == "[":
        end = pattern.find("]", idx + 1)
        if end != -1:
            return end - idx + 1
    return 1


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    parts: list[str] = ["^"]
    idx = 0
    length = len(pattern)
    while idx < length:
        if pattern.startswith("**/", idx):
            parts.append("(?:.*/)?")
            idx += 3
        elif pattern.startswith("**", idx):
            parts.append(".*")
            idx += 2
        else:
            parts.append(_single_glob_token(pattern, idx))
            idx += _glob_token_step(pattern, idx)
    parts.append("$")
    return re.compile("".join(parts))


def _matches_dockerignore_pattern(rel_path: str, pattern: str) -> bool:
    regex = _glob_to_regex(pattern)
    if regex.match(rel_path):
        return True
    segments = rel_path.split("/")
    return any(
        regex.match("/".join(segments[:depth])) for depth in range(1, len(segments))
    )


def _is_ignored_by_dockerignore(rel_path: str, rules: list[str]) -> bool:
    ignored = False
    for rule in rules:
        negated = rule.startswith("!")
        pattern = rule[1:] if negated else rule
        if _matches_dockerignore_pattern(rel_path, pattern):
            ignored = not negated
    return ignored


def test_dockerfile_stages_base_digests_and_builder_isolation() -> None:
    assert DOCKERFILE_PATH.is_file(), f"Missing {DOCKERFILE_PATH}"
    stages = _parse_stages(DOCKERFILE_PATH.read_text(encoding="utf-8"))
    assert list(stages) == ["builder", "runtime"]

    builder = stages["builder"]
    assert builder[0] == ("FROM", EXPECTED_BUILDER_IMAGE)

    builder_env = _parse_env_pairs(builder)
    assert builder_env == {
        "UV_COMPILE_BYTECODE": "1",
        "UV_LINK_MODE": "copy",
        "UV_NO_CACHE": "1",
        "UV_PYTHON_INSTALL_DIR": "/opt/python",
        "UV_PROJECT_ENVIRONMENT": "/opt/venv",
        "UV_PYTHON_DOWNLOADS": "never",
    }

    copy_values = [value for instr, value in builder if instr == "COPY"]
    assert copy_values == [
        ".python-version pyproject.toml uv.lock ./",
        "services/marketplace/pyproject.toml services/marketplace/pyproject.toml",
        "services/telegram_gateway/pyproject.toml "
        "services/telegram_gateway/pyproject.toml",
        "services/notification/pyproject.toml services/notification/pyproject.toml",
        "services/notification/src services/notification/src",
    ]

    run_commands = "\n".join(value for instr, value in builder if instr == "RUN")
    assert 'uv python install "$(cat .python-version)" --no-bin' in run_commands
    assert (
        "uv sync --locked --package notification --no-default-groups "
        "--no-editable --no-install-workspace" in run_commands
    )
    assert (
        "uv sync --locked --package notification --no-default-groups --no-editable"
        in run_commands
    )
    for forbidden_flag in (
        "--package marketplace",
        "--package telegram-gateway",
        "--all-packages",
    ):
        assert forbidden_flag not in run_commands

    install_idx = next(
        idx
        for idx, (instr, val) in enumerate(builder)
        if instr == "RUN" and "uv python install" in val
    )
    no_dl_idx = next(
        idx
        for idx, (instr, val) in enumerate(builder)
        if instr == "ENV" and "UV_PYTHON_DOWNLOADS=never" in val
    )
    first_sync_idx = next(
        idx
        for idx, (instr, val) in enumerate(builder)
        if instr == "RUN" and "uv sync" in val
    )
    assert install_idx < no_dl_idx < first_sync_idx

    for strip_marker in (
        "ensurepip",
        '"$sp"/pip',
        '"$sp"/setuptools',
        '"$sp"/wheel',
        '"$sp"/pkg_resources',
        '"$sp"/_distutils_hack',
        '"$sp"/distutils-precedence.pth',
        "chmod -R a+rX,go-w /opt/python /opt/venv",
    ):
        assert strip_marker in run_commands


def test_dockerfile_runtime_hardening_assets_and_entrypoint() -> None:
    assert DOCKERFILE_PATH.is_file(), f"Missing {DOCKERFILE_PATH}"
    stages = _parse_stages(DOCKERFILE_PATH.read_text(encoding="utf-8"))
    runtime = stages["runtime"]
    assert runtime[0] == ("FROM", EXPECTED_RUNTIME_IMAGE)

    instructions = [instr for instr, _ in runtime]
    assert "EXPOSE" not in instructions
    assert "HEALTHCHECK" not in instructions
    assert "VOLUME" not in instructions
    assert "ENTRYPOINT" not in instructions

    runtime_env = _parse_env_pairs(runtime)
    assert set(runtime_env) == {
        "PATH",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONUNBUFFERED",
    }
    assert runtime_env["PATH"].startswith("/opt/venv/bin:")
    assert runtime_env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert runtime_env["PYTHONUNBUFFERED"] == "1"

    runtime_text = "\n".join(f"{instr} {val}" for instr, val in runtime).upper()
    for secret_marker in (
        "TELEGRAM_BOT_TOKEN",
        "NOTIFICATION_DATABASE_URL",
        "NOTIFICATION_MIGRATION_DATABASE_URL",
        "NOTIFICATION_RABBITMQ_URL",
        "NOTIFICATION_MARKETPLACE_",
        "MARKETPLACE_",
        "GATEWAY_",
        "POSTGRES_",
        "RABBITMQ_",
        "REDIS_",
        "PASSWORD",
        "SECRET",
        "TOKEN",
    ):
        assert secret_marker not in runtime_text

    runtime_runs = "\n".join(value for instr, value in runtime if instr == "RUN")
    assert "groupadd --system --gid 10001 notification" in runtime_runs
    assert (
        "useradd --system --uid 10001 --gid 10001 --no-create-home "
        "--home-dir /nonexistent --shell /usr/sbin/nologin notification" in runtime_runs
    )
    assert "chmod 0644 /app/alembic.ini" in runtime_runs
    assert "chmod -R a+rX,go-w /app/migrations" in runtime_runs
    assert "chown" not in runtime_runs

    runtime_copies = [value for instr, value in runtime if instr == "COPY"]
    assert runtime_copies == [
        "--from=builder /opt/python /opt/python",
        "--from=builder /opt/venv /opt/venv",
        "services/notification/alembic.ini /app/alembic.ini",
        "services/notification/migrations /app/migrations",
    ]
    assert ("WORKDIR", "/app") in runtime
    assert ("USER", "10001:10001") in runtime
    user_idx = runtime.index(("USER", "10001:10001"))
    assert runtime.index(("WORKDIR", "/app")) < user_idx
    assert all(
        idx < user_idx
        for idx, (instr, _) in enumerate(runtime)
        if instr in {"COPY", "RUN"}
    )

    assert runtime[-1][0] == "CMD"
    assert json.loads(runtime[-1][1]) == EXPECTED_CMD


def test_dockerignore_structure_and_exact_allowlist() -> None:
    assert DOCKERIGNORE_PATH.is_file(), f"Missing {DOCKERIGNORE_PATH}"
    rules = _dockerignore_rules(DOCKERIGNORE_PATH.read_text(encoding="utf-8"))

    assert rules[0] == "*"
    allow_rules = [rule[1:] for rule in rules if rule.startswith("!")]
    assert allow_rules == EXPECTED_ALLOW_PATTERNS

    reexclude_rules = [rule for rule in rules[1:] if not rule.startswith("!")]
    assert reexclude_rules == EXPECTED_REEXCLUDE_PATTERNS

    last_allow_idx = max(idx for idx, r in enumerate(rules) if r.startswith("!"))
    first_reexclude_idx = min(
        idx for idx, r in enumerate(rules[1:], start=1) if not r.startswith("!")
    )
    assert first_reexclude_idx > last_allow_idx


@pytest.mark.parametrize(
    "allowed_path",
    [
        "docker/notification.Dockerfile",
        "pyproject.toml",
        "uv.lock",
        ".python-version",
        "services/marketplace/pyproject.toml",
        "services/telegram_gateway/pyproject.toml",
        "services/notification/pyproject.toml",
        "services/notification/src/notification/__init__.py",
        "services/notification/src/notification/__main__.py",
        "services/notification/src/notification/runtime.py",
        "services/notification/src/notification/delivery/infrastructure/runner.py",
        "services/notification/alembic.ini",
        "services/notification/migrations/env.py",
        "services/notification/migrations/versions/0001_baseline.py",
        "services/notification/migrations/versions/0003_delivery_job_leases.py",
    ],
)
def test_dockerignore_admits_required_public_notification_inputs(
    allowed_path: str,
) -> None:
    assert DOCKERIGNORE_PATH.is_file(), f"Missing {DOCKERIGNORE_PATH}"
    rules = _dockerignore_rules(DOCKERIGNORE_PATH.read_text(encoding="utf-8"))
    assert not _is_ignored_by_dockerignore(allowed_path, rules)


@pytest.mark.parametrize(
    "prohibited_path",
    [
        ".dockerignore",
        ".env",
        ".env.local",
        ".env.example",
        "NOTES.md",
        "secret.key",
        "backup.dump",
        "notes/internal/status.md",
        "guides/local/runbook.md",
        "docker/marketplace.Dockerfile",
        "docker/notification.Dockerfile.dockerignore",
        "docker/notification-db.compose.yml",
        "docker/rabbitmq.compose.yml",
        "services/marketplace/alembic.ini",
        "services/marketplace/migrations/env.py",
        "services/marketplace/src/marketplace/__init__.py",
        "services/marketplace/src/marketplace/discovery/infrastructure/city_seed.json",
        "services/telegram_gateway/src/telegram_gateway/__init__.py",
        "services/notification/migrations/script.py.mako",
        "services/notification/tests/test_container_packaging.py",
        "services/notification/src/notification/__pycache__/canary.py",
        "services/notification/src/notification/__pycache__/canary.pyc",
        "services/notification/src/notification/canary.pyc",
        "services/notification/src/notification/canary.pyo",
        "services/notification/src/notification/canary.pyd",
        "services/notification/src/notification/canary.txt",
        "services/notification/migrations/__pycache__/env.pyc",
        "services/notification/migrations/versions/__pycache__/0001_baseline.pyc",
    ],
)
def test_dockerignore_rejects_prohibited_and_cache_paths(prohibited_path: str) -> None:
    assert DOCKERIGNORE_PATH.is_file(), f"Missing {DOCKERIGNORE_PATH}"
    rules = _dockerignore_rules(DOCKERIGNORE_PATH.read_text(encoding="utf-8"))
    assert _is_ignored_by_dockerignore(prohibited_path, rules)


def test_notification_source_and_migration_trees_match_dockerignore() -> None:
    assert DOCKERIGNORE_PATH.is_file(), f"Missing {DOCKERIGNORE_PATH}"
    rules = _dockerignore_rules(DOCKERIGNORE_PATH.read_text(encoding="utf-8"))

    src_files = [
        path
        for path in NOTIFICATION_SRC_DIR.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    ]
    assert src_files
    assert all(path.suffix == ".py" for path in src_files)
    assert all(
        not _is_ignored_by_dockerignore(path.relative_to(REPO_ROOT).as_posix(), rules)
        for path in src_files
    )

    version_files = sorted(
        path
        for path in (NOTIFICATION_MIGRATIONS_DIR / "versions").glob("*.py")
        if path.is_file()
    )
    assert version_files
    for required in (
        REPO_ROOT / "services" / "notification" / "alembic.ini",
        NOTIFICATION_MIGRATIONS_DIR / "env.py",
        *version_files,
    ):
        assert required.is_file()
        assert not _is_ignored_by_dockerignore(
            required.relative_to(REPO_ROOT).as_posix(), rules
        )

    mako = NOTIFICATION_MIGRATIONS_DIR / "script.py.mako"
    assert mako.is_file()
    assert _is_ignored_by_dockerignore(mako.relative_to(REPO_ROOT).as_posix(), rules)
