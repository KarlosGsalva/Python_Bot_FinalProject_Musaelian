"""Contract checks for the daemon-free Compose build-input verifier."""

from __future__ import annotations

import importlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import FrameType, ModuleType, SimpleNamespace
from typing import Any, Protocol

import pytest

ROOT = Path(__file__).resolve().parents[4]
SCRIPTS = ROOT / ".github/scripts/compose_images"
WORKFLOW = ROOT / ".github/workflows/compose-images-ci.yml"


@pytest.fixture
def inputs(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module("inputs")


@pytest.fixture
def processes(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module("processes")


def test_job_is_read_only_scoped_and_executes_input_gate() -> None:
    workflow = WORKFLOW.read_text()
    for snippet in (
        "pull_request:",
        "push:",
        "workflow_dispatch:",
        "contents: read",
        "persist-credentials: false",
        "name: Compose Image Integration",
        "uv sync --locked --all-packages --group dev",
        "inputs.py",
        "ruff",
        "ty",
        "pytest",
        "test_compose_image_{inputs,build,identity,probe_contracts,runtime_probes}_ci.py",
        "live_image_verification.py",
        "timeout-minutes:",
        "require-checksums: true",
    ):
        assert snippet in workflow
    assert workflow.count("branches: [refactor/rebuild-marketplace]") == 2
    for forbidden in (
        "pull_request_target",
        "paths:",
        "secrets.",
        "docker build",
        "docker pull",
    ):
        assert forbidden not in workflow


def test_restricted_environment(
    inputs: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in (
        "DOCKER_CONTEXT",
        "DOCKER_HOST",
        "DOCKER_AUTH_CONFIG",
        "DOCKER_TLS_VERIFY",
        "BUILDX_CONFIG",
        "GIT_CONFIG_GLOBAL",
        "COMPOSE_ENV_FILES",
        "HOME",
        "DOCKER_CONFIG",
        "PATH",
        "HTTPS_PROXY",
        "http_proxy",
        "SSH_AUTH_SOCK",
        "COMPOSE_FILE",
        "GITHUB_TOKEN",
    ):
        monkeypatch.setenv(key, "unrelated-sentinel")
    env = inputs.environment(tmp_path)
    assert "unrelated-sentinel" not in repr(env)
    assert Path(env["HOME"]).relative_to(tmp_path)
    assert Path(env["DOCKER_CONFIG"]).relative_to(tmp_path)
    assert env["DOCKER_HOST"].startswith("unix://")
    assert set(env) == {
        "HOME",
        "DOCKER_CONFIG",
        "DOCKER_HOST",
        "PATH",
        "LC_ALL",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_CONFIG_GLOBAL",
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_TERMINAL_PROMPT",
    }


@pytest.mark.parametrize(
    "value",
    [
        "services/marketplace/tests/test_public.py",
        "docs/note.md",
        "../outside.py",
        "docker/compose.yml",
    ],
)
def test_unapproved_context_path(inputs: ModuleType, value: str) -> None:
    assert not inputs.build_input(value)


def test_real_committed_input_gate(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-E", "-s", "-B", str(SCRIPTS / "inputs.py")],
        cwd=ROOT,
        capture_output=True,
        timeout=120,
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "DOCKER_CONTEXT": "unrelated-sentinel",
        },
    )
    assert result.returncode == 0, result.stderr.decode()
    assert b"build-input verification passed" in result.stdout
    assert b"unrelated-sentinel" not in result.stdout + result.stderr


def test_command_error_is_sanitized(processes: ModuleType, tmp_path: Path) -> None:
    with processes.Supervisor() as runner, pytest.raises(processes.Failure) as info:
        runner.run(
            [
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('synthetic-secret'); sys.exit(9)",
            ],
            cwd=tmp_path,
            env={},
        )
    assert "synthetic-secret" not in str(info.value)


def test_descendant_reaped_on_timeout(processes: ModuleType, tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    script = (
        "import os,signal,time,sys; child=os.fork(); "
        "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
        "open(sys.argv[1],'w').write(str(os.getpid())) if not child else None; "
        "time.sleep(20)"
    )
    start = time.monotonic()
    with processes.Supervisor() as runner, pytest.raises(processes.Failure):
        runner.run(
            [sys.executable, "-c", script, str(pidfile)],
            cwd=tmp_path,
            env={},
            timeout=1.5,
        )
    assert time.monotonic() - start < 8
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), signal.SIGCONT)


def committed_tree() -> bytes:
    return subprocess.check_output(
        ["/usr/bin/git", "ls-tree", "-r", "-z", "HEAD"],
        cwd=ROOT,
    )


@pytest.mark.parametrize(
    "mutate", ["omit", "symlink", "executable", "duplicate", "gitlink"]
)
def test_manifest_rejects_bad_git_entries(inputs: ModuleType, mutate: str) -> None:
    records = committed_tree().removesuffix(b"\0").split(b"\0")
    selected = next(
        index for index, row in enumerate(records) if row.endswith(b"\t.dockerignore")
    )
    if mutate == "omit":
        records.pop(selected)
    elif mutate == "duplicate":
        records.append(records[selected])
    else:
        replacement = {
            "symlink": b"120000 blob ",
            "executable": b"100755 blob ",
            "gitlink": b"160000 commit ",
        }[mutate]
        records[selected] = records[selected].replace(b"100644 blob ", replacement)
    with pytest.raises(inputs.Failure):
        inputs.manifest(b"\0".join(records) + b"\0")


def test_actual_manifest_matches_independent_public_selection(
    inputs: ModuleType,
) -> None:
    entries = inputs.manifest(committed_tree())
    paths = (
        subprocess.check_output(["/usr/bin/git", "ls-files", "-z"], cwd=ROOT)
        .decode()
        .split("\0")
    )
    fixed = {
        ".dockerignore",
        ".python-version",
        "pyproject.toml",
        "uv.lock",
        "docker/marketplace.Dockerfile",
        "docker/gateway.Dockerfile",
        "docker/notification.Dockerfile",
        "docker/gateway.Dockerfile.dockerignore",
        "docker/notification.Dockerfile.dockerignore",
        "services/marketplace/pyproject.toml",
        "services/notification/pyproject.toml",
        "services/telegram_gateway/pyproject.toml",
        "services/marketplace/alembic.ini",
        "services/notification/alembic.ini",
        "services/marketplace/migrations/env.py",
        "services/notification/migrations/env.py",
        "services/marketplace/src/marketplace/discovery/infrastructure/city_seed.json",
    }
    for path in paths:
        for service in ("marketplace", "notification", "telegram_gateway"):
            if path.startswith(f"services/{service}/src/") and path.endswith(".py"):
                fixed.add(path)
        for service in ("marketplace", "notification"):
            if path.startswith(
                f"services/{service}/migrations/versions/"
            ) and path.endswith(".py"):
                fixed.add(path)
    config = {
        "docker/compose.yml",
        "docker/postgres/init-marketplace-db.sql",
        "docker/notification-postgres/init-notification-db.sql",
        "docker/rabbitmq/entrypoint.sh",
        "docker/redis/entrypoint.sh",
    }
    assert set(entries) == fixed | config
    assert list(entries) == sorted(entries)
    assert entries["docker/rabbitmq/entrypoint.sh"][0] == "100755"
    assert all(
        mode == "100644"
        for path, (mode, _) in entries.items()
        if path != "docker/rabbitmq/entrypoint.sh"
    )


@pytest.mark.parametrize("mutation", ["extra", "missing", "symlink", "changed", "mode"])
def test_extracted_manifest_reconciles_exact_files(
    inputs: ModuleType, tmp_path: Path, mutation: str
) -> None:
    root = tmp_path / "context"
    entries = {"a": ("100644", "unused")}
    data = {"a": b"expected"}
    inputs.materialize(root, entries, data)
    file = root / "a"
    if mutation == "extra":
        (root / "unexpected").write_bytes(b"extra")
    elif mutation == "missing":
        file.unlink()
    elif mutation == "symlink":
        file.unlink()
        file.symlink_to(tmp_path / "never-read")
    elif mutation == "changed":
        file.write_bytes(b"altered")
    else:
        file.chmod(0o755)
    with pytest.raises(inputs.Failure):
        inputs.reconcile(root, entries, data)


def test_git_blob_integrity(inputs: ModuleType) -> None:
    import hashlib

    oid = hashlib.sha1(b"blob 3\0abc", usedforsecurity=False).hexdigest()
    header = f"{oid} blob 3\n".encode()
    assert inputs.blobs(header + b"abc\n", {"x": ("100644", oid)}) == {"x": b"abc"}
    for bad in (b"abd\n", b"abc", b"abc\ntrailing"):
        with pytest.raises(inputs.Failure):
            inputs.blobs(header + bad, {"x": ("100644", oid)})


@pytest.fixture
def actual_resolved(
    inputs: ModuleType,
    processes: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[str, Any], Path, Path, str]:
    captured = []
    original = inputs.verify_resolved

    def observe(data: dict[str, Any], context: Path, config: Path, run: str) -> None:
        original(data, context, config, run)
        captured.append((data, context, config, run))

    monkeypatch.setattr(inputs, "verify_resolved", observe)
    env = inputs.environment(tmp_path)
    with processes.Supervisor() as runner:
        context, config, _ = inputs.extract(runner, ROOT, tmp_path, env)
        inputs.verify_config(runner, tmp_path, context, config, env)
    return captured[0]


@pytest.mark.parametrize(
    "change",
    [
        "context",
        "dockerfile",
        "additional_contexts",
        "cache_from",
        "cache_to",
        "ssh",
        "secrets",
        "args",
        "target",
        "image",
        "service_label",
        "build_label",
        "one_off_image",
        "bind_source",
        "bind_writable",
        "extra_build",
        "project_name",
    ],
)
def test_resolved_config_rejects_tampering(
    inputs: ModuleType,
    actual_resolved: tuple[dict[str, Any], Path, Path, str],
    change: str,
) -> None:
    data, context, config, run = actual_resolved
    services = data["services"]
    service = services["marketplace"]
    if change in {
        "context",
        "dockerfile",
        "additional_contexts",
        "cache_from",
        "cache_to",
        "ssh",
        "secrets",
        "args",
        "target",
    }:
        service["build"][change] = "unexpected"
    elif change == "image":
        service["image"] = "foreign:tag"
    elif change == "service_label":
        service["labels"]["org.marketplace.ci.run"] = "foreign"
    elif change == "build_label":
        service["build"]["labels"]["org.marketplace.ci.service"] = "foreign"
    elif change == "one_off_image":
        services["marketplace-seed"]["image"] = "foreign:tag"
    elif change == "extra_build":
        services["redis"]["build"] = service["build"]
    elif change == "project_name":
        data["name"] = "foreign"
    else:
        mount = next(v for v in services["rabbitmq"]["volumes"] if v["type"] == "bind")
        if change == "bind_source":
            mount["source"] = "/outside"
        else:
            mount["read_only"] = False
    with pytest.raises(inputs.Failure):
        inputs.verify_resolved(data, context, config, run)


def test_unsafe_compose_source_never_reaches_compose(
    inputs: ModuleType,
    processes: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = inputs.blobs
    invoked: list[list[str]] = []
    run = processes.Supervisor.run

    def unsafe(*args: object) -> dict[str, bytes]:
        data = original(*args)
        data["docker/compose.yml"] += b"\ninclude: [unapproved.yaml]\n"
        return data

    def observe(self: object, args: list[str], **kwargs: object) -> bytes:
        invoked.append(args)
        return run(self, args, **kwargs)

    monkeypatch.setattr(inputs, "blobs", unsafe)
    monkeypatch.setattr(processes.Supervisor, "run", observe)
    with (
        processes.Supervisor() as runner,
        pytest.raises(inputs.Failure, match="source requires safety review"),
    ):
        inputs.extract(runner, ROOT, tmp_path, inputs.environment(tmp_path))
    assert invoked
    assert all(command[0] == "/usr/bin/git" for command in invoked)


def test_command_surviving_parent_in_different_session(
    processes: ModuleType,
    tmp_path: Path,
) -> None:
    pidfile = tmp_path / "child"
    script = (
        "import os,time,sys; child=os.fork(); "
        "os.setsid() if child==0 else None; "
        "open(sys.argv[1],'w').write(str(os.getpid())) if child==0 else None; "
        "time.sleep(20) if child==0 else time.sleep(.2)"
    )
    with (
        processes.Supervisor() as runner,
        pytest.raises(processes.Failure, match="left descendants"),
    ):
        runner.run([sys.executable, "-c", script, str(pidfile)], cwd=tmp_path, env={})
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_command_cancellation(
    processes: ModuleType, tmp_path: Path, signum: int
) -> None:
    pidfile = tmp_path / "child"
    script = (
        "import os,signal,time,sys;"
        "open(sys.argv[1],'w').write(str(os.getpid()));"
        "os.kill(os.getppid(),int(sys.argv[2]));"
        "time.sleep(20)"
    )
    with pytest.raises(processes.Cancelled) as info, processes.Supervisor() as runner:
        runner.run(
            [sys.executable, "-c", script, str(pidfile), str(signum)],
            cwd=tmp_path,
            env={},
        )
    assert info.value.status == 128 + signum
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)


@pytest.mark.parametrize("failure", [False, True])
def test_temporary_resources_removed(
    inputs: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    failure: bool,
) -> None:
    original = inputs.verify_config
    roots: list[Path] = []

    def observed(
        runner: object, root: Path, context: Path, config: Path, env: dict[str, str]
    ) -> None:
        roots.append(root)
        assert root.is_dir()
        if failure:
            raise inputs.Failure("synthetic controlled failure")
        original(runner, root, context, config, env)

    monkeypatch.setattr(inputs, "verify_config", observed)
    monkeypatch.chdir(ROOT)
    assert inputs.main() == int(failure)
    assert len(roots) == 1
    assert not roots[0].exists()


def test_primary_failure_retained_when_cleanup_also_fails(
    processes: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stop = processes.Supervisor._stop

    def cleanup_failure(self: object, proc: subprocess.Popen[bytes]) -> None:
        stop(self, proc)
        raise processes.Failure("synthetic cleanup failure")

    monkeypatch.setattr(processes.Supervisor, "_stop", cleanup_failure)
    with (
        pytest.raises(processes.Failure, match="status 9"),
        processes.Supervisor() as runner,
    ):
        runner.run([sys.executable, "-c", "raise SystemExit(9)"], cwd=tmp_path, env={})
    assert "owned command reconciliation failed" in capsys.readouterr().out


def synthetic_tree_entry(path: str, mode: str = "100644") -> bytes:
    return committed_tree() + f"{mode} blob {'a' * 40}\t{path}\0".encode()


@pytest.mark.parametrize("service", ["marketplace", "notification", "telegram_gateway"])
@pytest.mark.parametrize("mode", ["100644", "120000", "100755"])
def test_source_selection_covers_entire_service_src(
    inputs: ModuleType,
    service: str,
    mode: str,
) -> None:
    path = f"services/{service}/src/shared/helpers.py"
    tree = synthetic_tree_entry(path, mode)
    if mode == "100644":
        assert inputs.manifest(tree)[path] == (mode, "a" * 40)
    else:
        with pytest.raises(inputs.Failure, match="type or mode"):
            inputs.manifest(tree)


@pytest.mark.parametrize(
    "path",
    [
        "services/marketplace/src/../else.py",
        "services/notification/src/.hidden.py",
        "services/telegram_gateway/src/shared//helpers.py",
        "services/marketplace/src/shared\\helpers.py",
        "services/notification/src/a\nb.py",
        "services/marketplace/migrations/versions/unsafe name.py",
    ],
)
def test_matching_unsafe_source_paths_are_rejected(
    inputs: ModuleType, path: str
) -> None:
    with pytest.raises(inputs.Failure, match="unsafe input path"):
        inputs.manifest(synthetic_tree_entry(path))


@pytest.mark.parametrize("status", [0, 1, 2, 124, 125, 126, 127, 137])
def test_expected_compose_diagnostic_requires_exact_exit(
    processes: ModuleType,
    tmp_path: Path,
    status: int,
) -> None:
    args = [
        sys.executable,
        "-c",
        f"import sys; sys.stderr.write('expected'); sys.exit({status})",
    ]
    with processes.Supervisor() as runner:
        if status == 1:
            assert (
                runner.run(args, cwd=tmp_path, env={}, expected_error=b"expected")
                == b""
            )
        else:
            with pytest.raises(processes.Failure, match="configuration rejection"):
                runner.run(args, cwd=tmp_path, env={}, expected_error=b"expected")


def test_late_success_does_not_pass_command_deadline(
    processes: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]

    class LateSuccess:
        returncode = 0
        pid = 123

        def poll(self) -> int:
            now[0] = 2.0
            return 0

    monkeypatch.setattr(processes, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(
        processes.subprocess, "Popen", lambda *args, **kwargs: LateSuccess()
    )
    runner = processes.Supervisor()
    monkeypatch.setattr(runner, "_stop", lambda proc: None)
    monkeypatch.setattr(runner, "_children", set)
    monkeypatch.setattr(runner, "_exited", lambda proc: proc.poll() is not None)
    with pytest.raises(processes.Failure, match="timed out"):
        runner.run(["synthetic"], cwd=tmp_path, env={}, timeout=1.0)


def test_no_command_starts_without_cleanup_allowance(
    processes: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = processes.Supervisor()
    runner.end = time.monotonic() + 1.0

    def launched(*args: object, **kwargs: object) -> None:
        pytest.fail("command launched despite insufficient reconciliation budget")

    monkeypatch.setattr(processes.subprocess, "Popen", launched)
    with pytest.raises(processes.Failure):
        runner.run(["synthetic"], cwd=tmp_path, env={})


class CancellationSupervisor(Protocol):
    def cancel(self, signum: int, frame: FrameType | None) -> None: ...
    def check(self) -> None: ...


@pytest.mark.parametrize(
    ("case", "status", "primary_message"),
    [
        ("cancelled", 143, "verification cancelled"),
        ("primary_failure", 1, "original verification failure"),
        ("cancel_during_cleanup", 143, "verification cancelled"),
        ("cleanup_only", 1, "temporary workspace cleanup failed"),
    ],
)
def test_filesystem_cleanup_failure_retains_primary_status(
    inputs: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    status: int,
    primary_message: str,
) -> None:
    original = inputs.TemporaryDirectory
    supervisors: list[CancellationSupervisor] = []
    directories: list[Path] = []

    class CleanupFailure:
        def __init__(self, **kwargs: object) -> None:
            self.actual = original(**kwargs)
            self.name = self.actual.name
            directories.append(Path(self.name))

        def __enter__(self) -> str:
            return self.name

        def __exit__(self, *args: object) -> None:
            self.cleanup()

        def cleanup(self) -> None:
            self.actual.cleanup()
            if case == "cancel_during_cleanup":
                supervisors[0].cancel(signal.SIGTERM, None)
            raise OSError("synthetic filesystem cleanup failure")

    def verify(runner: CancellationSupervisor, *args: object) -> None:
        supervisors.append(runner)
        if case == "cancelled":
            runner.cancel(signal.SIGTERM, None)
            runner.check()
        if case == "primary_failure":
            raise inputs.Failure("original verification failure")

    monkeypatch.setattr(inputs, "TemporaryDirectory", CleanupFailure)
    monkeypatch.setattr(inputs, "verify_config", verify)
    monkeypatch.chdir(ROOT)
    assert inputs.main() == status
    output = capsys.readouterr().out
    assert "build-input verification passed" not in output
    assert primary_message in output
    assert "cleanup" in output
    assert "synthetic filesystem cleanup failure" not in output
    assert len(directories) == 1 and not directories[0].exists()


def test_expected_exit_without_diagnostic_fails(
    processes: ModuleType,
    tmp_path: Path,
) -> None:
    with (
        processes.Supervisor() as runner,
        pytest.raises(processes.Failure, match="configuration rejection"),
    ):
        runner.run(
            [sys.executable, "-c", "raise SystemExit(1)"],
            cwd=tmp_path,
            env={},
            expected_error=b"expected",
        )


@pytest.mark.parametrize("cancel", [False, True])
def test_command_temporary_file_cleanup_does_not_replace_primary(
    processes: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cancel: bool,
) -> None:
    original = processes.TemporaryFile

    class CloseFailure:
        def __init__(self, **kwargs: object) -> None:
            self.actual = original(**kwargs)

        def __enter__(self) -> object:
            return self.actual

        def __exit__(self, *args: object) -> None:
            self.actual.close()
            raise OSError("synthetic close failure")

    monkeypatch.setattr(processes, "TemporaryFile", CloseFailure)
    script = (
        "import os,signal;os.kill(os.getppid(),signal.SIGTERM)"
        if cancel
        else "raise SystemExit(9)"
    )
    with (
        pytest.raises(processes.Cancelled if cancel else processes.Failure) as info,
        processes.Supervisor() as runner,
    ):
        runner.run([sys.executable, "-c", script], cwd=tmp_path, env={})
    if cancel:
        assert info.value.status == 143
    else:
        assert "status 9" in str(info.value)
    output = capsys.readouterr().out
    assert "command temporary cleanup failed" in output
    assert "synthetic close failure" not in output
