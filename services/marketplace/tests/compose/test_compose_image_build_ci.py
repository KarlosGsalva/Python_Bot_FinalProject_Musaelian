"""Daemon-free lifecycle checks for the Compose image construction gate."""

from __future__ import annotations

import array
import importlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import IO, Any, Protocol

import pytest

ROOT = Path(__file__).resolve().parents[4]
SCRIPTS = ROOT / ".github/scripts/compose_images"


@pytest.fixture
def build(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module("build")


def test_no_implicit_live_invocation(build: ModuleType) -> None:
    with pytest.raises(SystemExit) as exc:
        build.arguments([])
    assert exc.value.code == 2


def test_reap_failure_is_irreversible(
    build: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with build.Supervisor() as runner:
        stop = runner._stop

        def failed(proc: object) -> None:
            stop(proc)
            raise build.Failure("controlled cleanup failure")

        monkeypatch.setattr(runner, "_stop", failed)
        with pytest.raises(build.Failure, match="status 9"):
            runner.run(
                [sys.executable, "-c", "raise SystemExit(9)"], cwd=tmp_path, env={}
            )
        assert runner.reap_state == "REAP_FAILED"
        with pytest.raises(build.Failure, match="reconciliation"):
            runner.run([sys.executable, "-c", "pass"], cwd=tmp_path, env={})


def test_first_signal_deadline_and_status(build: ModuleType) -> None:
    runner = build.Supervisor()
    runner.cancel(signal.SIGTERM, None)
    deadline = runner.cancel_end
    runner.cancel(signal.SIGINT, None)
    assert runner.cancel_end == deadline
    assert runner.signum == signal.SIGTERM


@dataclass(frozen=True)
class ImageFields:
    """Shape of records supplied by the dynamically loaded CI script."""

    key: str
    names: frozenset[str]
    digests: frozenset[str]
    labels: tuple[tuple[str, str], ...]


def image_record(
    inventory: ModuleType, idx: int, service: str, run: str = "ci-owned"
) -> ImageFields:
    return inventory.Resource(
        "sha256:" + str(idx) * 64,
        frozenset({f"{run}-{service}:local"}),
        frozenset(),
        tuple(sorted(inventory.ownership(run, service).items())),
    )


@pytest.fixture
def inv(build: ModuleType) -> ModuleType:
    return importlib.import_module("inventory")


@pytest.mark.parametrize("kind", ["image", "network", "container", "volume"])
@pytest.mark.parametrize("malformed", [False, True])
def test_inventory_projects_identity_metadata_only(
    inv: ModuleType, kind: str, malformed: bool
) -> None:
    import json

    key = {"volume": "test-volume", "image": "sha256:" + "a" * 64}.get(kind, "b" * 64)
    commands = []

    def cmd(args: list[str]) -> bytes:
        commands.append(args)
        if args[:2] == [kind, "ls"]:
            return (
                "unexpected\n" if malformed and kind != "volume" else (key + "\n")
            ).encode()
        if args[:2] == [kind, "inspect"]:
            assert "--format" in args
            assert "Env" not in repr(args) and "{{json .}}" not in repr(args)
            values = [key, [], [], {}] if kind == "image" else [key, key, {}]
            return b"invalid" if malformed else json.dumps(values).encode()
        return b""

    if malformed:
        with pytest.raises((inv.require.__globals__["Failure"], ValueError)):
            inv.inventory(cmd)
    else:
        snapshot = inv.inventory(cmd)
        assert set(snapshot) == {(kind, key)}
        for resource in ("image", "container"):
            assert [resource, "ls", "--quiet", "--no-trunc", "--all"] in commands


@pytest.mark.parametrize(
    "bad",
    [
        "missing",
        "foreign-tag",
        "foreign-digest",
        "baseline",
        "label",
        "duplicate",
        "network",
        "extra-image",
    ],
)
def test_acceptance_rejects_ambiguous_candidates(inv: ModuleType, bad: str) -> None:
    from dataclasses import replace

    samples = [image_record(inv, i, s) for i, s in enumerate(inv.SERVICES, 1)]
    baseline = {}
    original = samples[0]
    if bad == "missing":
        samples.pop()
    elif bad == "foreign-tag":
        samples[0] = replace(original, names=original.names | {"foreign:latest"})
    elif bad == "foreign-digest":
        samples[0] = replace(
            original, digests=frozenset({"foreign@sha256:" + "c" * 64})
        )
    elif bad == "baseline":
        baseline["image", original.key] = original
    elif bad == "label":
        samples[0] = replace(original, labels=())
    elif bad == "duplicate":
        samples[1] = replace(samples[1], key=original.key)
    snap = {("image", s.key): s for s in samples}
    if bad == "network":
        snap["network", "e" * 64] = replace(original, key="e" * 64)
    if bad == "extra-image":
        extra = replace(original, key="sha256:" + "e" * 64, names=frozenset())
        snap["image", extra.key] = extra
    with pytest.raises(Exception, match="identity|reference|resource|ownership"):
        inv.candidates(snap, baseline, "ci-owned")


@pytest.mark.parametrize(
    "driver,node_count,version,redirect",
    [
        ("docker", 1, "v0.25.0", False),
        ("docker-container", 1, "v0.25.0", False),
        ("docker", 2, "v0.25.0", False),
        ("docker", 1, "", False),
        ("docker", 1, "v0.25.0", True),
    ],
)
def test_builder_validates_driver_endpoint_version_before_mutation(
    build: ModuleType,
    tmp_path: Path,
    driver: str,
    node_count: int,
    version: str,
    redirect: bool,
) -> None:
    import socket

    host = f"unix://{tmp_path}/allowed"
    with socket.socket(socket.AF_UNIX) as one, socket.socket(socket.AF_UNIX) as two:
        one.bind(str(tmp_path / "allowed"))
        two.bind(str(tmp_path / "alternate"))

        def cmd(args: list[str]) -> bytes:
            assert not {"--bootstrap", "create", "rm", "use"}.intersection(args)
            if args[0] == "version":
                return b"27.0"
            if args[:2] == ["buildx", "inspect"]:
                assert args == ["buildx", "inspect", "default"]
                return (
                    f"Name: default\nDriver: {driver}\nLast Activity: 2026-12-27\n\nNodes:\n"
                    + f"Name: default\nEndpoint: default\nStatus: running\nBuildKit version: {version}\nPlatforms: linux/amd64\n"
                    * node_count
                ).encode()
            if args[:2] == ["context", "inspect"]:
                return (f"unix://{tmp_path}/alternate" if redirect else host).encode()
            assert args == ["compose", "--env-file", "/dev/null", "build", "--help"]
            return b"--builder string"

        if driver == "docker" and node_count == 1 and version and not redirect:
            build.preflight(cmd, host)
        else:
            with pytest.raises(build.Failure):
                build.preflight(cmd, host)


def test_primary_cancellation_masks_neither_failed_reap_nor_unknown_settlement(
    build: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = build.Supervisor()
    with pytest.raises(build.Cancelled) as caught, runner:

        def cmd(_args: list[str]) -> bytes:
            pytest.fail("Docker command after failed reaping")

        task = build.Construction(runner, cmd, "ci-run", {})
        original = runner._stop

        def fail(proc: object) -> None:
            original(proc)
            raise build.Failure("controlled")

        monkeypatch.setattr(runner, "_stop", fail)
        with runner.reconcile_after(task.cleanup, "CLEANUP_INCOMPLETE"):
            task.construct(
                lambda: runner.run(
                    [
                        sys.executable,
                        "-c",
                        "import os, signal; os.kill(os.getppid(),signal.SIGINT)",
                    ],
                    cwd=tmp_path,
                    env={},
                )
            )
    assert caught.value.status == 130
    assert runner.reap_state == "REAP_FAILED"
    output = capsys.readouterr().out
    assert "CLEANUP_INCOMPLETE" in output and "BUILD_SETTLEMENT_UNKNOWN" in output


@pytest.mark.parametrize("lost", [False, True])
def test_unknown_with_late_image_preserves_it(
    build: ModuleType,
    inv: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    lost: bool,
) -> None:
    now = [0.0]
    from types import SimpleNamespace

    monkeypatch.setattr(
        build,
        "time",
        SimpleNamespace(
            monotonic=lambda: now[0],
            sleep=lambda duration: now.__setitem__(0, now[0] + duration),
        ),
    )
    runner = build.Supervisor()
    rec = image_record(inv, 1, "notification")
    calls = []

    def inventory(_cmd: object) -> dict[tuple[str, str], ImageFields]:
        calls.append(now[0])
        return {} if now[0] < 3.0 else {("image", rec.key): rec}

    monkeypatch.setattr(build, "inventory", inventory)
    runner.check = lambda: None
    task = build.Construction(
        runner, lambda _: pytest.fail("unexpected Docker mutation"), "ci-owned", {}
    )

    def failed_completion() -> None:
        if lost:
            raise OSError("synthetic lost completion status")
        raise build.Failure("synthetic build command failed")

    with pytest.raises(OSError if lost else build.Failure, match="synthetic"):
        with runner.reconcile_after(task.cleanup, "CLEANUP_INCOMPLETE"):
            task.construct(failed_completion)
    assert task.settlement == "UNKNOWN"
    assert now[0] >= 8 and len(calls) >= 30
    output = capsys.readouterr().out
    assert "BUILD_SETTLEMENT_UNKNOWN" in output and "CLEANUP_INCOMPLETE" in output


@pytest.mark.parametrize(
    "mutation", ["none", "foreign", "baseline", "label", "race", "digest", "untagged"]
)
def test_cleanup_reinspects_before_removing_only_owned_immutable_ids(
    build: ModuleType, inv: ModuleType, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    from dataclasses import replace

    runner = build.Supervisor()
    rec = image_record(inv, 1, "notification")
    if mutation == "foreign":
        rec = replace(rec, names=rec.names | {"other:latest"})
    if mutation == "digest":
        rec = replace(rec, digests=frozenset({"other@sha256:" + "e" * 64}))
    if mutation == "label":
        rec = replace(rec, labels=())
    if mutation == "untagged":
        rec = replace(rec, names=frozenset())
    snap = {("image", rec.key): rec}
    commands: list[list[str]] = []
    checked: list[str] = []

    def inspect(_cmd: object, kind: str, key: str) -> ImageFields:
        assert kind == "image" and (key == rec.key or key in rec.names)
        checked.append(key)
        return (
            replace(rec, names=frozenset({"other:latest"}))
            if mutation == "race"
            else rec
        )

    monkeypatch.setattr(build, "inspect", inspect)

    def cmd(args: list[str]) -> bytes:
        assert checked[-1] == rec.key
        commands.append(args)
        return b""

    task = build.Construction(
        runner, cmd, "ci-owned", snap if mutation == "baseline" else {}
    )
    task.settlement = "SETTLED"
    task.remove_owned(snap)
    assert commands == (
        [["image", "rm", "--no-prune", rec.key]]
        if mutation in {"none", "untagged"}
        else []
    )


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_cancel_is_delivered_directly_without_docker(
    build: ModuleType, sig: int, tmp_path: Path
) -> None:
    status = 128 + sig
    runner = build.Supervisor()
    with pytest.raises(build.Cancelled) as caught, runner:
        runner.run(
            [
                sys.executable,
                "-c",
                f"import os,time;os.kill(os.getppid(),{sig});time.sleep(20)",
            ],
            cwd=tmp_path,
            env={},
        )
    assert caught.value.status == status
    assert runner.reap_state == "IDLE"


def test_live_controller_is_explicit_and_progress_is_not_an_elapsed_timer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.util

    path = Path(__file__).with_name("live_image_verification.py")
    assert not path.name.startswith("test_") and not path.name.endswith("_test.py")
    spec = importlib.util.spec_from_file_location("live_controller", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(sys, "argv", [str(path)])
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 2
    progress = module.Progress()
    for line in (
        b'#0 building with "default" instance using docker driver',
        b"#4 loading metadata",
        b"#4 0.20 Downloading dependency",
        b"#5 [marketplace builder 3/9] RUN uv sync --locked --package marketplace --no-default-groups --no-editable --no-install-workspace",
        b"#6 0.4 Downloading xyz",
    ):
        progress.feed(line)
    assert not progress.executing
    progress.feed(b"#5 0.2 Downloading xyz")
    assert progress.executing == {5}
    progress.feed(b"#5 DONE 4.1s")
    assert not progress.executing


def protocol_image_record(
    inv: ModuleType, i: int, service: str, run: str, with_digest: bool
) -> ImageFields:
    from dataclasses import replace

    rec = image_record(inv, i, service, run)
    if with_digest:
        tag = next(iter(rec.names))
        rec = replace(
            rec,
            names=rec.names | {"docker.io/library/" + tag},
            digests=frozenset(
                {
                    "docker.io/library/"
                    + tag.removesuffix(":local")
                    + "@sha256:"
                    + "d" * 64
                }
            ),
        )
    return rec


def _extract_committed_context_for_build(tmp_path: Path) -> Path:
    inputs = importlib.import_module("inputs")
    processes = importlib.import_module("processes")
    root = tmp_path / "committed-context"
    root.mkdir()
    env = inputs.environment(root)
    with processes.Supervisor() as runner:
        context, _config, _count = inputs.extract(runner, ROOT, root, env)
    return context


def _protocol_probe_output(
    spec: dict[str, Any],
    *,
    nonce_override: str | None = None,
    base_executable: str = "/opt/python/cpython-3.14.10/bin/python3.14",
    corrupt_framing: bool = False,
) -> bytes:
    common: dict[str, Any] = {
        "ok": True,
        "service": spec["service"],
        "probe": spec["probe"],
        "nonce": spec["nonce"] if nonce_override is None else nonce_override,
        "python_version": spec["python_version"],
        "base_prefix": "/opt/python/cpython-3.14.10",
        "base_executable": base_executable,
        "base_canonical_paths": [base_executable],
        "physical_interpreter_count": 1,
        "distributions_count": len(spec["expected_distributions"]),
        "forbidden_checked_count": len(spec["forbidden_modules"]),
    }
    if spec["probe"] == "base":
        common["installer_scans_clean"] = True
    else:
        writes = len(spec["write_probe_targets"]) + len(spec["append_probe_targets"])
        common.update(
            service_modules_count=len(spec["service_modules"]),
            dependency_modules_count=len(spec["dependency_modules"]),
            write_probes_rejected=writes,
            app_dirs_count=len(spec["expected_app_dirs"]),
            app_files_count=len(spec["expected_app_files"]),
            city_seed_verified=spec["city_seed"] is not None,
        )
    body = json.dumps(common, sort_keys=True, separators=(",", ":"))
    if corrupt_framing:
        return (body + "\n").encode("utf-8")
    return f"{spec['begin_marker']}\n{body}\n{spec['end_marker']}\n".encode()


class _SupervisorLike(Protocol):
    reap_state: str

    def cancel(self, signum: int, frame: object, /) -> None: ...


class _ProtocolDaemon:
    """Cohesive in-memory Docker double for full B2+B3a+B3b2b 9-container protocol tests."""

    def __init__(
        self,
        *,
        inv: ModuleType,
        image_config: ModuleType,
        tmp_path: Path,
        context: Path,
        run: str,
        host: str,
        cmd: list[str],
        now: list[float],
        with_digest: bool,
        delayed: bool,
        preexisting_containers: dict[str, dict[str, Any]] | None = None,
        fault: str | None = None,
        runner: _SupervisorLike | None = None,
        cancel_sig: int = signal.SIGTERM,
    ) -> None:
        self.inv = inv
        self.image_config = image_config
        self.tmp_path = tmp_path
        self.context = context
        self.run = run
        self.host = host
        self.cmd = cmd
        self.now = now
        self.with_digest = with_digest
        self.delayed = delayed
        self.fault = fault
        self.runner = runner
        self.cancel_sig = cancel_sig
        self.images: dict[str, ImageFields] = {}
        self.pending: dict[str, ImageFields] = {}
        self.active_containers: dict[str, dict[str, Any]] = {}
        if preexisting_containers:
            for cid, rec in preexisting_containers.items():
                self.active_containers[cid] = dict(rec)
        self.build_time: list[float] = []
        self.removed: list[str] = []
        self.removed_containers: list[str] = []
        self.killed_containers: list[str] = []
        self.probe_starts: list[tuple[str, bytes]] = []
        self.invoked: list[list[str]] = []
        self.first_probe_nonce: str | None = None
        self.reap_failed_index: int | None = None
        self.inline_running_injected = False
        self._seq = 0

    def _handle_build(self, a: list[str], env: dict[str, str], timeout: float) -> bytes:
        assert a == [
            *self.cmd[1:2],
            "--progress",
            "plain",
            *self.cmd[2:],
            "build",
            "--builder",
            "default",
            "--no-cache",
        ]
        assert timeout == 900 and env["COMPOSE_BUILD_CONTEXT"] == str(self.context)
        assert not self.images
        for i, service in enumerate(self.inv.SERVICES, 1):
            rec = protocol_image_record(
                self.inv, i, service, self.run, self.with_digest
            )
            (self.pending if self.delayed else self.images)[rec.key] = rec
        self.build_time.append(self.now[0])
        return b""

    def _handle_ls(self, kind: str) -> bytes:
        if self.pending and self.now[0] - self.build_time[0] >= 2.0:
            self.images.update(self.pending)
            self.pending.clear()
        if kind == "image":
            return "\n".join(sorted(self.images)).encode()
        if kind == "container":
            return "\n".join(sorted(self.active_containers)).encode()
        return b""

    def _handle_image_inspect(self, a: list[str]) -> bytes:
        rec = next(
            r
            for r in self.images.values()
            if a[-1] == r.key or a[-1] in r.names or a[-1] in r.digests
        )
        if a[3] == self.image_config.CONFIG_TEMPLATE:
            svc = dict(rec.labels)["org.marketplace.ci.service"]
            env_list = [f"{k}={v}" for k, v in self.image_config.EXPECTED_ENV.items()]
            return json.dumps(
                [
                    None,
                    "10001:10001",
                    "/app",
                    env_list,
                    self.image_config.EXPECTED_CMD[svc],
                    {"8000/tcp": {}} if svc == "marketplace" else None,
                    self.image_config.MARKETPLACE_HEALTHCHECK
                    if svc == "marketplace"
                    else None,
                ]
            ).encode()
        return json.dumps(
            [rec.key, sorted(rec.names), sorted(rec.digests), dict(rec.labels)]
        ).encode()

    def _create_container(self, a: list[str]) -> bytes:
        assert "--pull" in a and "--read-only" in a and "--no-healthcheck" in a
        assert "-t" not in a and "--tty" not in a and "--rm" not in a
        name = a[a.index("--name") + 1]
        labels: dict[str, str] = {}
        for idx, token in enumerate(a):
            if token == "--label":
                k, v = a[idx + 1].split("=", 1)
                labels[k] = v
        probe = labels.get("org.marketplace.ci.probe")
        if probe == "one-off":
            assert "--entrypoint" not in a and "--interactive" not in a
            rec = next(r for r in self.images.values() if a[-1] in r.names)
            entrypoint: list[str] | None = None
            cmd_args: list[str] | None = None
            open_stdin = False
            stdin_once = False
            cap_drop: list[str] | None = None
            security_opt: list[str] | None = None
        else:
            assert probe in {"venv", "base"}
            assert "--interactive" in a and "--cap-drop" in a and "--security-opt" in a
            ep_idx = a.index("--entrypoint")
            entrypoint = [a[ep_idx + 1]]
            image_ref = a[ep_idx + 2]
            cmd_args = a[ep_idx + 3 :]
            rec = self.images[image_ref]
            open_stdin = True
            stdin_once = True
            cap_drop = ["ALL"]
            security_opt = ["no-new-privileges:true"]
        merged_labels = {**dict(rec.labels), **labels}
        self._seq += 1
        cid = f"{self._seq:064x}"
        self.active_containers[cid] = {
            "cid": cid,
            "name": name,
            "image": rec.key,
            "labels": merged_labels,
            "probe": probe,
            "preexisting": False,
            "status": "created",
            "running": False,
            "pid": 0,
            "started_at": "0001-01-01T00:00:00Z",
            "finished_at": "0001-01-01T00:00:00Z",
            "exit_code": 0,
            "oom_killed": False,
            "open_stdin": open_stdin,
            "stdin_once": stdin_once,
            "tty": False,
            "entrypoint": entrypoint,
            "cmd": cmd_args,
            "cap_drop": cap_drop,
            "security_opt": security_opt,
            "inspect_count": 0,
        }
        return (cid + "\n").encode()

    def _inspect_container(self, a: list[str]) -> bytes:
        ref = a[-1]
        rec = next(
            (
                item
                for item in self.active_containers.values()
                if ref in {item["cid"], item["name"]}
            ),
            None,
        )
        if rec is None:
            raise importlib.import_module("processes").Failure(
                "command failed (status 1)"
            )
        fmt = a[3]
        if fmt in {
            "[{{json .ID}},{{json .Name}},{{json .Config.Labels}}]",
            "[{{json .Id}},{{json .Name}},{{json .Config.Labels}}]",
        }:
            return json.dumps([rec["cid"], "/" + rec["name"], rec["labels"]]).encode()
        rec["inspect_count"] += 1
        if (
            self.fault == "probe_inline_running"
            and len(self.probe_starts) == 5
            and not self.inline_running_injected
            and rec["inspect_count"] == 3
        ):
            self.inline_running_injected = True
            rec["status"] = "running"
            rec["running"] = True
            rec["pid"] = 4242
            rec["finished_at"] = "0001-01-01T00:00:00Z"
        return json.dumps(
            [
                rec["cid"],
                "/" + rec["name"],
                rec["image"],
                rec["labels"],
                "10001:10001",
                {"Test": ["NONE"]},
                True,
                "none",
                False,
                None,
                None,
                None,
                None,
                [],
                {"none": {}},
                rec["status"],
                rec["running"],
                rec["pid"],
                rec["started_at"],
                rec["open_stdin"],
                rec["stdin_once"],
                rec["tty"],
                rec["entrypoint"],
                rec["cmd"],
                rec["cap_drop"],
                rec["security_opt"],
                rec["finished_at"],
                rec["exit_code"],
                rec["oom_killed"],
            ]
        ).encode()

    def _start_container(self, a: list[str], data: bytes) -> bytes:
        processes = importlib.import_module("processes")
        assert a[:4] == ["container", "start", "--attach", "--interactive"]
        assert len(a) == 5 and "-t" not in a and "--tty" not in a
        cid = a[4]
        rec = self.active_containers[cid]
        assert rec["probe"] in {"venv", "base"} and not rec["preexisting"]
        assert bool(data)
        self.probe_starts.append((cid, data))
        spec = json.loads(data.decode("utf-8"))
        if self.first_probe_nonce is None:
            self.first_probe_nonce = spec["nonce"]
        rec["started_at"] = "2026-12-28T00:00:01Z"
        probe_num = len(self.probe_starts)
        if self.fault == "probe_start_fail" and probe_num == 5:
            rec["status"] = "running"
            rec["running"] = True
            rec["pid"] = 4141
            rec["finished_at"] = "0001-01-01T00:00:00Z"
            raise processes.Failure("command failed (status 1)")
        if self.fault == "probe_reap_failed" and probe_num == 5:
            rec["status"] = "running"
            rec["running"] = True
            rec["pid"] = 4142
            assert self.runner is not None
            self.runner.reap_state = "REAP_FAILED"
            self.reap_failed_index = len(self.invoked) - 1
            raise processes.Failure("command timed out")
        if self.fault == "probe_cancel" and probe_num == 5:
            rec["status"] = "running"
            rec["running"] = True
            rec["pid"] = 4143
            assert self.runner is not None
            self.runner.cancel(self.cancel_sig, None)
            raise processes.Cancelled(self.cancel_sig)
        rec["status"] = "exited"
        rec["running"] = False
        rec["pid"] = 0
        rec["finished_at"] = "2026-12-28T00:00:02Z"
        rec["exit_code"] = 0
        if self.fault == "probe_bad_output" and probe_num == 6:
            return _protocol_probe_output(spec, corrupt_framing=True)
        if self.fault == "probe_pair_mismatch" and probe_num == 6:
            return _protocol_probe_output(
                spec, base_executable="/opt/python/cpython-3.14.10/bin/python3.13"
            )
        return _protocol_probe_output(spec)

    def _handle_container(self, a: list[str], data: bytes) -> bytes:
        if a[1] == "create":
            return self._create_container(a)
        if a[1] == "inspect":
            return self._inspect_container(a)
        if a[1] == "start":
            return self._start_container(a, data)
        if a[1] == "kill":
            assert len(a) == 3
            cid = a[2]
            rec = self.active_containers[cid]
            assert not rec["preexisting"]
            self.killed_containers.append(cid)
            rec["status"] = "exited"
            rec["running"] = False
            rec["pid"] = 0
            rec["finished_at"] = "2026-12-28T00:00:02Z"
            rec["exit_code"] = 137
            return b""
        assert a[1] == "rm" and "-v" not in a and "--force" not in a and "-f" not in a
        rec = self.active_containers.pop(a[-1])
        assert not rec["preexisting"] and not rec["running"]
        self.removed_containers.append(a[-1])
        return b""

    def execute(
        self,
        args: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        data: bytes = b"",
        timeout: float = 10,
    ) -> bytes:
        assert cwd == self.tmp_path and args[0] == "/usr/bin/docker"
        assert env["DOCKER_HOST"] == self.host and env["DOCKER_BUILDKIT"] == "1"
        assert "HTTPS_PROXY" not in env and "DOCKER_AUTH_CONFIG" not in env
        a = args[1:]
        if a[:2] != ["container", "start"]:
            assert data == b""
        self.invoked.append(args)
        if a[0] == "version":
            return b"28"
        if a[:2] == ["buildx", "inspect"]:
            assert a == ["buildx", "inspect", "default"]
            return f"Name: default\nDriver: docker\n\nNodes:\nName: default\nEndpoint: {self.host}\nStatus: running\nBuildKit version: v0.25.0\n".encode()
        if a == ["compose", "--env-file", "/dev/null", "build", "--help"]:
            return b"--builder string"
        if a[:3] == ["compose", "--progress", "plain"]:
            return self._handle_build(a, env, timeout)
        if a[1] == "ls":
            return self._handle_ls(a[0])
        if a[:2] == ["image", "inspect"]:
            return self._handle_image_inspect(a)
        if a[0] == "container":
            return self._handle_container(a, data)
        assert a[:3] == ["image", "rm", "--no-prune"]
        assert "-f" not in a and "--force" not in a and "-v" not in a
        self.removed.append(self.images.pop(a[-1]).key)
        return b""


def _setup_activated_protocol(
    build: ModuleType,
    inv: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    with_digest: bool = False,
    delayed: bool = False,
    preexisting_containers: dict[str, dict[str, Any]] | None = None,
    fault: str | None = None,
    real_check: bool = False,
    cancel_sig: int = signal.SIGTERM,
) -> tuple[Any, _ProtocolDaemon, list[float], str]:
    from types import SimpleNamespace

    context = _extract_committed_context_for_build(tmp_path)
    runner = build.Supervisor()
    now = [0.0]
    clock = SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda t: now.__setitem__(0, now[0] + t)
    )
    monkeypatch.setattr(build, "time", clock)
    processes = importlib.import_module("processes")
    monkeypatch.setattr(processes, "time", clock)
    runner.end = now[0] + 1200
    if not real_check:
        runner.check = lambda *a: None
    run, host = "ci-unique", "unix:///unit-fixture"
    env = {"DOCKER_HOST": "unix:///nonexistent.sock", "PATH": "/usr/bin:/bin"}
    cmd = [
        "/usr/bin/docker",
        "compose",
        "--env-file",
        "/dev/null",
        "-p",
        run,
        "-f",
        "source",
        "-f",
        "labels",
        "--profile",
        "gateway",
    ]
    monkeypatch.setattr(build, "endpoint", lambda _: tmp_path)
    monkeypatch.setattr(build, "environment", lambda _: env)
    monkeypatch.setattr(build, "extract", lambda *args: (context, tmp_path, 305))
    one_off_refs = {
        "marketplace-migrate": f"{run}-marketplace:local",
        "marketplace-seed": f"{run}-marketplace:local",
        "notification-migrate": f"{run}-notification:local",
    }
    monkeypatch.setattr(
        build,
        "resolve_config",
        lambda *args: (
            run,
            cmd,
            {**env, "COMPOSE_BUILD_CONTEXT": str(context)},
            one_off_refs,
        ),
    )
    daemon = _ProtocolDaemon(
        inv=inv,
        image_config=importlib.import_module("image_config"),
        tmp_path=tmp_path,
        context=context,
        run=run,
        host=host,
        cmd=cmd,
        now=now,
        with_digest=with_digest,
        delayed=delayed,
        preexisting_containers=preexisting_containers,
        fault=fault,
        runner=runner,
        cancel_sig=cancel_sig,
    )
    monkeypatch.setattr(runner, "run", daemon.execute)
    return runner, daemon, now, host


@pytest.mark.parametrize("with_digest", [False, True])
@pytest.mark.parametrize("delayed", [False, True])
def test_full_construction_protocol_on_doubles_only(
    build: ModuleType,
    inv: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    with_digest: bool,
    delayed: bool,
) -> None:
    runner, daemon, now, host = _setup_activated_protocol(
        build, inv, tmp_path, monkeypatch, with_digest=with_digest, delayed=delayed
    )
    result = build.execute(tmp_path, runner, host)
    stdout = capsys.readouterr().out
    assert "STAGE runtime_probe_verification" in stdout
    assert isinstance(result["constructed"], dict)
    assert len(set(result["constructed"].values())) == 3
    assert result["lock_counts"] == {
        "marketplace": 29,
        "notification": 21,
        "telegram-gateway": 24,
    }
    assert result["one_offs"] == {
        "marketplace-migrate": result["constructed"]["marketplace"],
        "marketplace-seed": result["constructed"]["marketplace"],
        "notification-migrate": result["constructed"]["notification"],
    }
    assert result["reconciled"] is True
    assert result["runtime_probes_verified"] is True
    runtime_probes = result["runtime_probes"]
    assert isinstance(runtime_probes, dict)
    assert set(runtime_probes) == set(inv.SERVICES)
    nonces: set[str] = set()
    for svc in inv.SERVICES:
        assert set(runtime_probes[svc]) == {"venv", "base"}
        for probe in ("venv", "base"):
            nonce = runtime_probes[svc][probe]["nonce"]
            assert re.fullmatch(r"[0-9a-f]{32}", nonce)
            nonces.add(nonce)
    assert len(nonces) == 6
    assert len(daemon.removed) == 3 and not daemon.images and not daemon.pending
    assert len(daemon.removed_containers) == 9 and not daemon.active_containers
    assert len(daemon.probe_starts) == 6
    assert not daemon.killed_containers
    assert not delayed or now[0] >= daemon.build_time[0] + 7
    started_cids = {cid for cid, _ in daemon.probe_starts}
    assert len(started_cids) == 6
    for invoked in daemon.invoked:
        assert not {
            "push",
            "up",
            "prune",
            "kill",
            "--force",
            "--bootstrap",
        }.intersection(invoked)
        if tuple(invoked[1:3]) in {("container", "rm"), ("image", "rm")}:
            assert "-f" not in invoked and "-v" not in invoked
        if tuple(invoked[1:3]) in {("container", "create"), ("container", "start")}:
            assert "-t" not in invoked and "--tty" not in invoked
        if "start" in invoked:
            assert invoked[:5] == [
                "/usr/bin/docker",
                "container",
                "start",
                "--attach",
                "--interactive",
            ]
            assert invoked[5] in started_cids


def _preexisting_container_fixture() -> dict[str, dict[str, Any]]:
    cid = "f" * 64
    return {
        cid: {
            "cid": cid,
            "name": "preexisting-unrelated",
            "image": "sha256:" + "9" * 64,
            "labels": {"com.example.owner": "preexisting"},
            "probe": None,
            "preexisting": True,
            "status": "running",
            "running": True,
            "pid": 999,
            "started_at": "2026-12-27T00:00:00Z",
            "finished_at": "0001-01-01T00:00:00Z",
            "exit_code": 0,
            "oom_killed": False,
            "open_stdin": False,
            "stdin_once": False,
            "tty": False,
            "entrypoint": None,
            "cmd": None,
            "cap_drop": None,
            "security_opt": None,
            "inspect_count": 0,
        }
    }


@pytest.mark.parametrize("fault", ["probe_start_fail", "probe_inline_running"])
def test_activated_uncertain_probe_lifecycle_withholds_image_teardown(
    build: ModuleType,
    inv: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fault: str,
) -> None:
    preexisting = _preexisting_container_fixture()
    pre_cid = next(iter(preexisting))
    runner, daemon, _now, host = _setup_activated_protocol(
        build,
        inv,
        tmp_path,
        monkeypatch,
        preexisting_containers=preexisting,
        fault=fault,
    )
    with pytest.raises(build.Failure):
        build.execute(tmp_path, runner, host)
    stdout = capsys.readouterr().out
    assert "STAGE runtime_probe_verification" in stdout
    assert "PROBE_SETTLEMENT_UNKNOWN" in stdout
    assert "CLEANUP_INCOMPLETE" in stdout
    assert "runtime_probes_verified" not in stdout
    assert len(daemon.probe_starts) == 5
    assert len(daemon.killed_containers) == 1
    assert len(daemon.removed_containers) == 8
    assert daemon.removed == []
    assert len(daemon.images) == 3
    assert list(daemon.active_containers) == [pre_cid]


def _patch_consistent_duplicate_nonce(monkeypatch: pytest.MonkeyPatch) -> None:
    probes = importlib.import_module("probes")
    real_specs = probes.build_probe_specs

    def dup_specs(
        context: Path, dists: dict[str, dict[str, str]]
    ) -> dict[str, dict[str, dict[str, Any]]]:
        specs = real_specs(context, dists)
        shared_nonce = specs["marketplace"]["venv"]["nonce"]
        target = dict(specs["telegram-gateway"]["base"])
        target["nonce"] = shared_nonce
        target["begin_marker"] = f"__PROBE_BASE_BEGIN_{shared_nonce}__"
        target["end_marker"] = f"__PROBE_BASE_END_{shared_nonce}__"
        specs["telegram-gateway"]["base"] = target
        return specs

    monkeypatch.setattr(probes, "build_probe_specs", dup_specs)


@pytest.mark.parametrize(
    ("fault", "expected_match"),
    [
        ("probe_bad_output", "bad probe framing"),
        ("probe_duplicate_nonce", "duplicate probe nonce"),
        ("probe_pair_mismatch", "pair mismatch"),
    ],
)
def test_activated_invalid_probe_evidence_after_removal_preserves_settled_cleanup(
    build: ModuleType,
    inv: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fault: str,
    expected_match: str,
) -> None:
    preexisting = _preexisting_container_fixture()
    pre_cid = next(iter(preexisting))
    if fault == "probe_duplicate_nonce":
        _patch_consistent_duplicate_nonce(monkeypatch)
    runner, daemon, _now, host = _setup_activated_protocol(
        build,
        inv,
        tmp_path,
        monkeypatch,
        preexisting_containers=preexisting,
        fault=fault,
    )
    with pytest.raises(build.Failure, match=expected_match):
        build.execute(tmp_path, runner, host)
    stdout = capsys.readouterr().out
    assert "STAGE runtime_probe_verification" in stdout
    assert "PROBE_SETTLEMENT_UNKNOWN" not in stdout
    assert "CLEANUP_INCOMPLETE" not in stdout
    assert "runtime_probes_verified" not in stdout
    assert len(daemon.probe_starts) == 6
    assert daemon.killed_containers == []
    assert len(daemon.removed_containers) == 9
    assert len(daemon.removed) == 3 and not daemon.images
    assert list(daemon.active_containers) == [pre_cid]


def test_activated_probe_reap_failure_refuses_further_docker_operations(
    build: ModuleType,
    inv: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    preexisting = _preexisting_container_fixture()
    pre_cid = next(iter(preexisting))
    runner, daemon, _now, host = _setup_activated_protocol(
        build,
        inv,
        tmp_path,
        monkeypatch,
        preexisting_containers=preexisting,
        fault="probe_reap_failed",
    )
    with pytest.raises(build.Failure, match="command timed out"):
        build.execute(tmp_path, runner, host)
    stdout = capsys.readouterr().out
    assert runner.reap_state == "REAP_FAILED"
    assert "PROBE_SETTLEMENT_UNKNOWN" in stdout
    assert "CLEANUP_INCOMPLETE" in stdout
    assert daemon.reap_failed_index is not None
    assert daemon.invoked[daemon.reap_failed_index + 1 :] == []
    assert daemon.killed_containers == []
    assert daemon.removed == []
    assert pre_cid in daemon.active_containers


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_activated_probe_cancellation_preserves_signal_status_and_bounded_recovery(
    build: ModuleType,
    inv: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sig: int,
) -> None:
    preexisting = _preexisting_container_fixture()
    pre_cid = next(iter(preexisting))
    runner, daemon, now, host = _setup_activated_protocol(
        build,
        inv,
        tmp_path,
        monkeypatch,
        preexisting_containers=preexisting,
        fault="probe_cancel",
        real_check=True,
        cancel_sig=sig,
    )
    with pytest.raises(build.Cancelled) as caught:
        build.execute(tmp_path, runner, host)
    assert caught.value.status == 128 + sig
    assert now[0] <= 7.0
    stdout = capsys.readouterr().out
    assert "PROBE_SETTLEMENT_UNKNOWN" in stdout
    assert "CLEANUP_INCOMPLETE" in stdout
    assert "runtime_probes_verified" not in stdout
    assert len(daemon.killed_containers) == 1
    assert len(daemon.removed_containers) == 8
    assert daemon.removed == []
    assert list(daemon.active_containers) == [pre_cid]


_CONTROLLER_CANCEL_FAKE_DOCKER = r"""
import json
import os
import pathlib
import sys
import time

STATE_PATH = pathlib.Path(os.environ["B3B2B_CANCEL_STATE"])


def _load() -> dict:
    return json.loads(STATE_PATH.read_text(encoding="utf-8"))


def _save(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state), encoding="utf-8")


def main() -> int:
    a = sys.argv[1:]
    state = _load()
    if a[0] == "version":
        sys.stdout.write("28")
        return 0
    if a[:2] == ["buildx", "inspect"]:
        host = state["host"]
        sys.stdout.write(
            f"Name: default\nDriver: docker\n\nNodes:\nName: default\n"
            f"Endpoint: {host}\nStatus: running\nBuildKit version: v0.25.0\n"
        )
        return 0
    if a == ["compose", "--env-file", "/dev/null", "build", "--help"]:
        sys.stdout.write("--builder string")
        return 0
    if a[:3] == ["compose", "--progress", "plain"]:
        if state["scenario"] in {"sigint", "sigterm"}:
            sys.stderr.write(
                "#12 [marketplace builder 7/12] RUN uv sync --locked "
                "--package marketplace --no-default-groups --no-editable "
                "--no-install-workspace\n"
                "#12 0.100 Downloading marketplace\n"
            )
            sys.stderr.flush()
            time.sleep(10)
            return 1
        state["images"] = dict(state["built_images"])
        _save(state)
        return 0
    if a[1] == "ls":
        if a[0] == "image":
            sys.stdout.write("\n".join(sorted(state["images"])))
        return 0
    if a[:2] == ["image", "inspect"]:
        ref = a[-1]
        rec = next(
            (
                r
                for r in state["images"].values()
                if ref == r["key"] or ref in r["names"]
            ),
            None,
        )
        if rec is None:
            return 1
        out = [rec["key"], sorted(rec["names"]), [], rec["labels"]]
        sys.stdout.write(json.dumps(out))
        return 0
    if a[:3] == ["image", "rm", "--no-prune"]:
        state["images"].pop(a[-1], None)
        _save(state)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
"""


def _load_controller_module_for_build(name: str) -> ModuleType:
    import importlib.util

    path = Path(__file__).with_name("live_image_verification.py")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _prepare_controller_cancel_fixture(
    inv: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> tuple[ModuleType, Path, list[str], str]:
    module = _load_controller_module_for_build(f"live_b3b2b_cancel_{scenario}")
    run_dir = tmp_path / f"ctrl-cancel-{scenario}"
    run_dir.mkdir()
    run, host = f"ci-cancel-{scenario}", f"unix:///unit-cancel-{scenario}"
    built_images = {
        "sha256:" + str(i) * 64: {
            "key": "sha256:" + str(i) * 64,
            "names": [f"{run}-{svc}:local"],
            "labels": dict(inv.ownership(run, svc)),
        }
        for i, svc in enumerate(inv.SERVICES, 1)
    }
    state_path = tmp_path / f"cancel-state-{scenario}.json"
    state_path.write_text(
        json.dumps(
            {
                "host": host,
                "scenario": scenario,
                "built_images": built_images,
                "images": {},
            }
        ),
        encoding="utf-8",
    )
    fake_docker = tmp_path / f"fake-cancel-docker-{scenario}"
    fake_docker.write_text(
        f"#!{sys.executable}\n{_CONTROLLER_CANCEL_FAKE_DOCKER}", encoding="utf-8"
    )
    fake_docker.chmod(0o755)
    real_popen = subprocess.Popen

    def redirect_popen(
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        stdin: IO[bytes] | int | None,
        stdout: IO[bytes] | int | None,
        stderr: IO[bytes] | int | None,
        start_new_session: bool,
    ) -> subprocess.Popen[bytes]:
        actual = [str(fake_docker), *argv[1:]] if argv[0] == "/usr/bin/docker" else argv
        proc = real_popen(
            actual,
            cwd=cwd,
            env=env,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            start_new_session=start_new_session,
        )
        proc.args = argv
        return proc

    clean_env = {"PATH": "/usr/bin:/bin", "B3B2B_CANCEL_STATE": str(state_path)}
    cmd = [
        "/usr/bin/docker",
        "compose",
        "--env-file",
        "/dev/null",
        "-p",
        run,
        "-f",
        "source",
        "-f",
        "labels",
        "--profile",
        "gateway",
    ]
    one_offs = {
        "marketplace-migrate": f"{run}-marketplace:local",
        "marketplace-seed": f"{run}-marketplace:local",
        "notification-migrate": f"{run}-notification:local",
    }
    snapshot_calls: list[str] = []

    def state_snapshot(snap_host: str, _scratch: Path) -> str:
        snapshot_calls.append(snap_host)
        cur = json.loads(state_path.read_text(encoding="utf-8"))
        return json.dumps(sorted(cur["images"]))

    real_monitor = module.monitor
    monkeypatch.setattr(module, "snapshot", state_snapshot)
    monkeypatch.setattr(
        module,
        "monitor",
        lambda child, ipc, sc, st: real_monitor(
            child, ipc, sc, st, watchdog_seconds=10.0
        ),
    )
    monkeypatch.setattr(module.build, "endpoint", lambda _: tmp_path)
    monkeypatch.setattr(module.build, "environment", lambda _: clean_env)
    monkeypatch.setattr(module.build, "extract", lambda *a: (tmp_path, tmp_path, 305))
    monkeypatch.setattr(
        module.build,
        "resolve_config",
        lambda *a: (
            run,
            cmd,
            {**clean_env, "COMPOSE_BUILD_CONTEXT": str(tmp_path)},
            one_offs,
        ),
    )
    monkeypatch.setattr(module.build, "stable", lambda c, _r: inv.inventory(c))
    monkeypatch.setattr(subprocess, "Popen", redirect_popen)
    return module, run_dir, snapshot_calls, host


@pytest.mark.parametrize("scenario", ["sigint", "sigterm", "post-settlement"])
def test_b3b2b_controller_cancellation_scenarios_reconcile_within_deadline(
    inv: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    import argparse

    module, run_dir, snapshot_calls, host = _prepare_controller_cancel_fixture(
        inv, tmp_path, monkeypatch, scenario
    )
    args = argparse.Namespace(
        docker_host=host, scenario=scenario, disposable_environment="unit-cancel-env"
    )
    status = module.verify(args, run_dir)
    expected_sig = signal.SIGINT if scenario == "sigint" else signal.SIGTERM
    assert len(snapshot_calls) == 2
    assert status["build_captured"] is True
    assert status["reaped"] is True
    assert status["final_reaped"] is True
    assert status["signal"] == expected_sig
    assert status["exit_status"] == 128 + expected_sig
    assert status["cancel_seconds"] <= 7.0
    if scenario == "post-settlement":
        assert status["settled"] is True
        assert status["baseline_restored"] is True
    else:
        assert status["service"] == "marketplace"
        assert status["step"] == 12


@pytest.mark.parametrize("kind", ["name", "label"])
def test_baseline_collision_prevents_submission(inv: ModuleType, kind: str) -> None:
    from dataclasses import replace

    rec = image_record(inv, 1, "marketplace", "ci-foreign")
    if kind == "name":
        rec = replace(rec, names=frozenset({"ci-owned-migrate"}))
    else:
        rec = replace(rec, labels=(("com.docker.compose.project", "ci-owned"),))
    with pytest.raises(Exception, match="collision"):
        inv.collisions({("image", rec.key): rec}, "ci-owned")


@pytest.mark.parametrize("mode", ["no-socket", "redirect", "tcp", "relative"])
def test_invalid_endpoint_never_launches_commands(
    build: ModuleType, mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        build.Supervisor, "run", lambda *a, **k: pytest.fail("unexpected child")
    )
    host = {
        "no-socket": f"unix://{tmp_path}/absent",
        "redirect": "unix:///tmp/../other",
        "tcp": "tcp://localhost:2375",
        "relative": "unix://guest",
    }[mode]
    args = build.arguments(
        [
            "--execute-live",
            "--disposable-environment",
            "unit-fixture",
            "--docker-host",
            host,
        ]
    )
    assert build.main(args) == 1


def test_one_failed_removal_does_not_skip_other_safe_images(
    build: ModuleType, inv: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = [image_record(inv, i, name) for i, name in enumerate(inv.SERVICES, 1)]
    current = {("image", r.key): r for r in records}
    attempts: list[str] = []

    def cmd(args: list[str]) -> bytes:
        attempts.append(args[-1])
        if len(attempts) == 1:
            raise build.Failure("controlled daemon failure")
        return b""

    monkeypatch.setattr(
        build,
        "inspect",
        lambda cmd, kind, key: next(
            r for r in records if r.key == key or key in r.names
        ),
    )
    task = build.Construction(build.Supervisor(), cmd, "ci-owned", {})
    task.settlement = "SETTLED"
    assert task.remove_owned(current) is False
    assert attempts == [r.key for r in records]


@pytest.mark.parametrize(
    "text",
    [
        "Name: default\nDriver: docker\nNodes:\nName: default\nName: second\n",
        "Name: default\nDriver: docker\nNodes:\nNodes:\nName: default\n",
        "Name: default\nDriver: docker\n",
        "Name: default\nDriver: docker\nNodes:\nName: \n",
    ],
)
def test_builder_inspection_rejects_malformed_or_multiple_nodes(
    build: ModuleType, text: str
) -> None:
    with pytest.raises(build.Failure):
        build.builder_fields(text.encode())


def test_child_diagnostics_only_emit_exact_allowlisted_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.util

    path = Path(__file__).with_name("live_image_verification.py")
    spec = importlib.util.spec_from_file_location("live_controller_diagnostics", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    lines = [
        "STAGE builder_inspect",
        "command failed (status 1)",
        "BUILD_SETTLEMENT_UNKNOWN",
        "CLEANUP_INCOMPLETE",
        "STAGE builder_inspect injected-sensitive-data",
        "command failed (status 1234)",
        "raw stderr injected-sensitive-data",
        "unknown sensitive identifier",
        "STAGE invalid_stage",
    ]
    assert module.sanitized_child_lines(lines) == lines[:4]


def test_real_fork_failure_discloses_stage_but_not_raw_worker_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse
    import importlib.util

    path = Path(__file__).with_name("live_image_verification.py")
    spec = importlib.util.spec_from_file_location(
        "live_controller_worker_failure", path
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.build, "endpoint", lambda _: tmp_path)
    monkeypatch.setattr(module, "snapshot", lambda *_: "snapshot-fixture")

    def instrumented(_args: object, _socket: object, report: IO[bytes]) -> int:
        report.write(
            b"STAGE builder_inspect\ncommand failed (status 1)\nraw-sensitive-sentinel\n"
        )
        report.flush()
        return 1

    monkeypatch.setattr(module, "instrumented", instrumented)
    args = argparse.Namespace(
        docker_host="fixture", scenario="success", disposable_environment="fixture"
    )
    with pytest.raises(module.Failure, match="no conclusive process reconciliation"):
        module.verify(args, tmp_path)
    captured = capsys.readouterr().out
    assert "LIVE_STAGE baseline_snapshot" in captured
    assert (
        "STAGE builder_inspect" in captured and "command failed (status 1)" in captured
    )
    assert "LIVE_WORKER_EXIT 1" in captured and "LIVE_STAGE final_snapshot" in captured
    assert "raw-sensitive-sentinel" not in captured


def test_inspect_compatible_id_templates_and_strict_identity(
    inv: ModuleType, build: ModuleType
) -> None:
    import json

    key = "a" * 64
    calls: list[list[str]] = []

    def cmd(args: list[str]) -> bytes:
        calls.append(args)
        assert args[:3] == ["network", "inspect", "--format"] and args[-1] == key
        template = args[3]
        assert template == "[{{json .ID}},{{json .Name}},{{json .Labels}}]"
        return json.dumps([key, "bridge", {}]).encode()

    assert inv.inspect(cmd, "network", key).key == key
    assert len(calls) == 1

    def legacy(args: list[str]) -> bytes:
        calls.append(args)
        if args[3] == "[{{json .ID}},{{json .Name}},{{json .Labels}}]":
            raise build.Failure("command failed (status 1)")
        assert args[3] == "[{{json .Id}},{{json .Name}},{{json .Labels}}]"
        return json.dumps([key, "bridge", {}]).encode()

    assert inv.inspect(legacy, "network", key).key == key
    assert len(calls) == 3


def test_inventory_failure_diagnostic_names_operation_not_resource_identifier(
    inv: ModuleType, build: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    key = "c" * 64

    def cmd(args: list[str]) -> bytes:
        if args[:2] == ["container", "ls"]:
            return (key + "\n").encode()
        raise build.Failure("command failed (status 1)")

    with pytest.raises(build.Failure):
        inv.inventory(cmd)
    report = capsys.readouterr().out
    assert "INVENTORY_FAILURE container inspect identity" in report
    assert key not in report


@pytest.mark.parametrize(
    "failure",
    [
        "command reconciliation incomplete",
        "command timed out",
        "command failed (status 2)",
    ],
)
def test_inspect_never_retries_arbitrary_failures(
    inv: ModuleType, build: ModuleType, failure: str, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[list[str]] = []

    def cmd(args: list[str]) -> bytes:
        calls.append(args)
        raise build.Failure(failure)

    with pytest.raises(build.Failure, match=re.escape(failure)):
        inv.inspect(cmd, "image", "sha256:" + "a" * 64)
    assert len(calls) == 1
    assert (
        "INVENTORY_FAILURE image inspect identity canonical" in capsys.readouterr().out
    )


@pytest.mark.parametrize("kind", ["container", "image", "network", "volume"])
def test_list_failure_has_exact_resource_label(
    inv: ModuleType, build: ModuleType, kind: str, capsys: pytest.CaptureFixture[str]
) -> None:
    def cmd(args: list[str]) -> bytes:
        assert args[1] == "ls"
        if args[0] == kind:
            raise build.Failure("command failed (status 1)")
        return b""

    with pytest.raises(build.Failure):
        inv.inventory(cmd)
    assert capsys.readouterr().out == f"INVENTORY_FAILURE {kind} list\n"


def test_revised_inventory_diagnostic_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.util

    path = Path(__file__).with_name("live_image_verification.py")
    spec = importlib.util.spec_from_file_location(
        "live_controller_inventory_diag", path
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    safe = [
        "INVENTORY_FAILURE image inspect identity canonical",
        "INVENTORY_FAILURE network inspect identity legacy",
        "INVENTORY_FAILURE volume inspect response",
        "INVENTORY_FAILURE container list",
        "INVENTORY_FAILURE image remove",
    ]
    assert (
        module.sanitized_child_lines(
            safe
            + [
                "INVENTORY_FAILURE image inspect identity canonical injected-secret",
                "INVENTORY_FAILURE secret list",
            ]
        )
        == safe
    )


@pytest.mark.parametrize("names", ["short", "canonical", "both"])
def test_acceptance_allows_only_equivalent_owned_tag_and_manifest_digest(
    inv: ModuleType, names: str
) -> None:
    from dataclasses import replace

    samples = [image_record(inv, i, s) for i, s in enumerate(inv.SERVICES, 1)]
    rec = samples[0]
    tag = next(iter(rec.names))
    canonical = "docker.io/library/" + tag
    refs = {"short": {tag}, "canonical": {canonical}, "both": {tag, canonical}}[names]
    repository = tag.removesuffix(":local")
    samples[0] = replace(
        rec,
        names=frozenset(refs),
        digests=frozenset({"docker.io/library/" + repository + "@sha256:" + "d" * 64}),
    )
    result = inv.candidates(
        {("image", item.key): item for item in samples}, {}, "ci-owned"
    )
    assert result[next(iter(inv.SERVICES))] == samples[0]


@pytest.mark.parametrize("mismatch", [None, "alias", "digest", "foreign", "bad-digest"])
def test_cleanup_owned_manifest_digest_requires_exact_reference_associations(
    build: ModuleType,
    inv: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    mismatch: str | None,
) -> None:
    from dataclasses import replace

    original = image_record(inv, 1, "notification")
    tag = next(iter(original.names))
    alias = "docker.io/library/" + tag
    digest = "docker.io/library/" + tag.removesuffix(":local") + "@sha256:" + "d" * 64
    refs = {tag, alias}
    if mismatch == "foreign":
        refs.add("example.invalid/" + tag)
    if mismatch == "bad-digest":
        digest = "other@sha256:" + "d" * 64
    rec = replace(original, names=frozenset(refs), digests=frozenset({digest}))
    checks: list[str] = []
    calls: list[list[str]] = []

    def inspect(_cmd: object, kind: str, ref: str) -> ImageFields:
        assert kind == "image"
        checks.append(ref)
        if (mismatch, ref) in {("alias", alias), ("digest", digest)}:
            return replace(rec, key="sha256:" + "e" * 64)
        return rec

    def cmd(args: list[str]) -> bytes:
        calls.append(args)
        return b""

    monkeypatch.setattr(build, "inspect", inspect)
    task = build.Construction(build.Supervisor(), cmd, "ci-owned", {})
    task.settlement = "SETTLED"
    task.remove_owned({("image", rec.key): rec})
    if mismatch is None:
        assert set(checks) == {tag, alias, digest, rec.key}
        assert checks[-1] == rec.key
        assert calls == [["image", "rm", "--no-prune", rec.key]]
    else:
        assert not calls


def test_baseline_collision_in_owned_digest_refuses_construction(
    inv: ModuleType,
) -> None:
    from dataclasses import replace

    rec = image_record(inv, 1, "marketplace", "other")
    rec = replace(rec, digests=frozenset({"ci-owned-marketplace@sha256:" + "d" * 64}))
    with pytest.raises(Exception, match="collision"):
        inv.collisions({("image", rec.key): rec}, "ci-owned")


def test_reference_diagnostics_are_only_static_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.util

    path = Path(__file__).with_name("live_image_verification.py")
    spec = importlib.util.spec_from_file_location("live_controller_refs_diag", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    safe = "IMAGE_REFERENCES tags=2 digests=1 canonical=1 tags_valid=1 digests_valid=1"
    assert module.sanitized_child_lines(
        [safe, safe + " foreign-ref", "image reference association changed"]
    ) == [safe, "image reference association changed"]


def test_replacement_after_verified_tag_cannot_report_success(
    build: ModuleType,
    inv: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from dataclasses import replace

    accepted = [image_record(inv, i, s) for i, s in enumerate(inv.SERVICES, 1)]
    old = accepted[0]
    replacement = replace(old, key="sha256:" + "d" * 64)
    untagged = replace(old, names=frozenset())

    def snap(items: list[ImageFields]) -> dict[tuple[str, str], ImageFields]:
        return {("image", r.key): r for r in items}

    current = snap(accepted)

    def inspect(_cmd: object, kind: str, ref: str) -> ImageFields:
        assert kind == "image"
        return next(r for r in current.values() if ref == r.key or ref in r.names)

    removed: list[str] = []

    def cmd(args: list[str]) -> bytes:
        assert args[:3] == ["image", "rm", "--no-prune"]
        removed.append(args[-1])
        current.pop(("image", args[-1]))
        return b""

    monkeypatch.setattr(build, "stable", lambda *_: dict(current))
    monkeypatch.setattr(build, "inspect", inspect)
    task = build.Construction(build.Supervisor(), cmd, "ci-owned", {})
    task.construct(lambda: None)
    task.verify()
    current = snap([untagged, replacement, *accepted[1:]])
    with pytest.raises(build.Failure, match="final resource inventory mismatch"):
        task.cleanup()
    assert not current and set(removed) == {
        old.key,
        replacement.key,
        *[r.key for r in accepted[1:]],
    }
    assert "IMAGE_IDENTITY_CHANGED" in capsys.readouterr().out


def load_live_module(name: str) -> ModuleType:
    import importlib.util

    path = Path(__file__).with_name("live_image_verification.py")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def finish_synthetic_launches(launches: list[subprocess.Popen[bytes]]) -> bool:
    # Production reconciliation must already have collected every real handle.
    # If a regression leaves a child, only the worker that owns its Popen may
    # terminate it; no recycled numeric PID is ever targeted by the parent.
    complete = bool(launches) and all(proc.returncode is not None for proc in launches)
    for proc in launches:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
    return complete


def synthetic_observer_worker(
    module: ModuleType,
    tmp_path: Path,
    failure: str,
    worker: socket.socket,
    report: IO[bytes],
) -> int:
    import argparse
    from unittest.mock import patch

    actual_launch = subprocess.Popen
    actual_finish = module.build.Supervisor._finish
    launches: list[subprocess.Popen[bytes]] = []
    build_command = [
        "/usr/bin/docker",
        "compose",
        "--progress",
        "plain",
        "build",
        "--builder",
        "default",
        "--no-cache",
    ]

    def fake_launch(
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        stdin: IO[bytes],
        stdout: IO[bytes],
        stderr: IO[bytes],
        start_new_session: bool,
    ) -> subprocess.Popen[bytes]:
        # Only a synthetic local Python child is launched. The original
        # construction-shaped argv is metadata for the exact observer predicate.
        script = (
            "import time; time.sleep(10)"
            if failure in {"pidfd", "descriptor"}
            else "pass"
        )
        proc = actual_launch(
            [sys.executable, "-c", script],
            cwd=cwd,
            env=env,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            start_new_session=start_new_session,
        )
        proc.args = argv
        launches.append(proc)
        return proc

    def fake_main(_args: object) -> int:
        try:
            with module.build.Supervisor() as runner:
                runner.run(build_command, cwd=tmp_path, env={}, timeout=2)
                if failure == "later-reap":
                    runner.run(["synthetic-cleanup"], cwd=tmp_path, env={}, timeout=2)
        except module.build.Cancelled as error:
            return error.status
        except module.build.Failure:
            return 143
        return 0

    def bad_finish(
        self: module.build.Supervisor, proc: subprocess.Popen[bytes]
    ) -> None:
        actual_finish(self, proc)
        if proc.args == ["synthetic-cleanup"]:
            self.reap_state = "REAP_FAILED"
            raise module.build.Failure("synthetic late reconciliation failure")

    try:
        from contextlib import ExitStack

        with ExitStack() as stack:
            stack.enter_context(patch.object(subprocess, "Popen", fake_launch))
            stack.enter_context(patch.object(module.build, "main", fake_main))
            from contextlib import nullcontext

            faults = {
                "pidfd": patch.object(
                    os, "pidfd_open", side_effect=OSError("synthetic pidfd")
                ),
                "descriptor": patch.object(
                    socket.socket,
                    "sendmsg",
                    side_effect=OSError("synthetic descriptor"),
                ),
                "later-reap": patch.object(
                    module.build.Supervisor, "_finish", bad_finish
                ),
            }
            stack.enter_context(faults.get(failure, nullcontext()))
            code = module.instrumented(
                argparse.Namespace(scenario="success"), worker, report
            )
    except BaseException:
        code = 97
    return code if finish_synthetic_launches(launches) else 96


def receive_observer_frames(
    module: ModuleType, child: int, parent: socket.socket
) -> tuple[list[bytes], int]:
    parent.settimeout(8)
    frames = []
    received: list[int] = []
    import array

    try:
        while True:
            message, ancillary, _, _ = parent.recvmsg(64, socket.CMSG_SPACE(12))
            for level, kind, data in ancillary:
                if (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS):
                    fds = array.array("i")
                    fds.frombytes(data)
                    received.extend(fds)
            if not message:
                break
            frames.append(message)
        _, status = os.waitpid(child, 0)
    finally:
        parent.close()
        for fd in received:
            os.close(fd)
        module.cancel_and_collect(child)
    return frames, status


@pytest.mark.parametrize("failure", ["pidfd", "descriptor", "later-reap", "none"])
def test_observer_failure_retains_real_child_and_rejects_stale_reaping(
    tmp_path: Path, failure: str
) -> None:
    module = load_live_module("live_supervisor_fixture")
    parent, worker = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with (tmp_path / "report").open("x+b") as report:
        child = os.fork()
        if child == 0:
            parent.close()
            code = synthetic_observer_worker(module, tmp_path, failure, worker, report)
            worker.close()
            os._exit(code)
        worker.close()
        frames, status = receive_observer_frames(module, child, parent)
    if failure == "none":
        assert os.waitstatus_to_exitcode(status) == 0
        assert b"REAPED" in frames and b"FINAL_REAPED" in frames
    else:
        assert os.waitstatus_to_exitcode(status) == 1
        assert b"REAPED" in frames and b"FINAL_REAPED" not in frames


def test_live_acceptance_rejects_construction_only_reaping(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import argparse

    module = load_live_module("live_stale_reaping")
    monkeypatch.setattr(module.build, "endpoint", lambda _: tmp_path)
    monkeypatch.setattr(module, "snapshot", lambda *_: "fixture")

    def instrumented(_args: object, ipc: socket.socket, report: IO[bytes]) -> int:
        pidfd = os.pidfd_open(os.getpid())
        try:
            with (
                (tmp_path / "build-out").open("w+b") as out,
                (tmp_path / "build-err").open("w+b") as err,
            ):
                descriptors = array.array("i", [out.fileno(), err.fileno(), pidfd])
                ipc.sendmsg(
                    [b"BUILD"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, descriptors)]
                )
        finally:
            os.close(pidfd)
        ipc.send(b"REAPED")
        report.write(b"BUILD_SETTLEMENT_UNKNOWN\nCLEANUP_INCOMPLETE\n")
        report.flush()
        return 143

    monkeypatch.setattr(module, "instrumented", instrumented)
    args = argparse.Namespace(
        docker_host="fixture", scenario="sigterm", disposable_environment="fixture"
    )
    with pytest.raises(module.Failure, match="no conclusive process reconciliation"):
        module.verify(args, tmp_path)


def test_primary_command_failure_masks_neither_failed_reap_nor_unknown_settlement(
    build: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = build.Supervisor()
    original = runner._stop

    def fail(proc: object) -> None:
        original(proc)
        raise build.Failure("synthetic failed reap")

    monkeypatch.setattr(runner, "_stop", fail)
    task = build.Construction(
        runner, lambda _: pytest.fail("Docker after failed reap"), "ci-owned", {}
    )
    with pytest.raises(build.Failure, match="status 9"), runner:
        with runner.reconcile_after(task.cleanup, "CLEANUP_INCOMPLETE"):
            task.construct(
                lambda: runner.run(
                    [sys.executable, "-c", "raise SystemExit(9)"], cwd=tmp_path, env={}
                )
            )
    assert runner.reap_state == "REAP_FAILED" and task.settlement == "UNKNOWN"
    output = capsys.readouterr().out
    assert "BUILD_SETTLEMENT_UNKNOWN" in output and "CLEANUP_INCOMPLETE" in output


def test_cancellation_during_docker_cleanup_preserves_status_and_deadline(
    build: ModuleType,
    inv: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from types import SimpleNamespace

    now = [0.0]
    clock = SimpleNamespace(
        monotonic=lambda: now[0],
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
    )
    monkeypatch.setattr(build, "time", clock)
    processes = importlib.import_module("processes")
    monkeypatch.setattr(processes, "time", clock)
    runner = build.Supervisor()
    rec = image_record(inv, 1, "marketplace")
    current = {("image", rec.key): rec}
    removals = []

    def snapshot(_cmd: object) -> dict[tuple[str, str], ImageFields]:
        if not runner.signum:
            runner.cancel(signal.SIGTERM, None)
        return dict(current)

    monkeypatch.setattr(build, "inventory", snapshot)
    monkeypatch.setattr(build, "inspect", lambda *_: rec)

    def cmd(args: list[str]) -> bytes:
        assert runner.cleaning and now[0] < runner.cancel_end
        removals.append(args)
        current.clear()
        return b""

    task = build.Construction(runner, cmd, "ci-owned", {})
    task.construct(lambda: None)
    with pytest.raises(build.Cancelled) as caught:
        with runner.reconcile_after(task.cleanup, "CLEANUP_INCOMPLETE"):
            pass
    assert caught.value.status == 143 and task.settlement == "SETTLED"
    assert removals == [["image", "rm", "--no-prune", rec.key]]
    assert 7 <= now[0] <= 7.21
    assert "CLEANUP_INCOMPLETE" in capsys.readouterr().out


@pytest.mark.parametrize("mode", ["timeout", "replacement", "inventory-mismatch"])
def test_cleanup_stalled_or_replaced_final_id_and_final_inventory_mismatch(
    build: ModuleType, inv: ModuleType, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from dataclasses import replace

    rec = image_record(inv, 1, "marketplace")
    current = {("image", rec.key): rec}
    checks = []
    removed = []

    def inspect(_cmd: object, kind: str, ref: str) -> ImageFields:
        checks.append(ref)
        # All reference checks pass; only the last immediate ID reinspection fails.
        if ref == rec.key and mode == "timeout":
            raise build.Failure("command timed out")
        if ref == rec.key and mode == "replacement":
            return replace(rec, key="sha256:" + "e" * 64)
        return rec

    monkeypatch.setattr(build, "inspect", inspect)
    monkeypatch.setattr(build, "stable", lambda *_: dict(current))

    def cmd(args: list[str]) -> bytes:
        removed.append(args[-1])
        current.clear()
        if mode == "inventory-mismatch":
            current["network", "d" * 64] = replace(rec, key="d" * 64)
        return b""

    task = build.Construction(build.Supervisor(), cmd, "ci-owned", {})
    task.construct(lambda: None)
    with pytest.raises(build.Failure, match="final resource inventory mismatch"):
        task.cleanup()
    assert checks[-1] == rec.key
    assert removed == ([rec.key] if mode == "inventory-mismatch" else [])


@pytest.mark.parametrize(
    "conflict",
    [
        b"#5 [notification builder 2/8] RUN uv sync --locked --package notification --no-default-groups --no-editable --no-install-workspace",
        b"#5 [marketplace builder 3/8] RUN uv sync --locked --package marketplace --no-default-groups --no-editable --no-install-workspace",
        b"#5 [marketplace builder 2/8] RUN uv python install",
        b"#5 [marketplace runtime 1/2] RUN echo unrelated",
    ],
)
def test_conflicting_step_identity_never_reassigns_execution(conflict: bytes) -> None:
    module = load_live_module("live_progress_conflicts")
    progress = module.Progress()
    progress.feed(
        b"#5 [marketplace builder 2/8] RUN uv sync --locked --package marketplace --no-default-groups --no-editable --no-install-workspace"
    )
    progress.feed(b"#5 0.1 Downloading package")
    assert progress.executing == {5} and progress.active[5] == "marketplace"
    with pytest.raises(module.Failure, match="contradictory"):
        progress.feed(conflict)


def test_partial_completion_record_blocks_signal_until_consumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_live_module("live_progress_partial")
    import select

    progress = module.Progress()
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(
        signal, "pidfd_send_signal", lambda pidfd, sig: signals.append((pidfd, sig))
    )
    status: dict[str, object] = {}
    poll = select.poll()
    with (tmp_path / "capture").open("w+b", buffering=0) as capture:
        fd = capture.fileno()
        streams = {fd: (0, b"")}
        capture.write(
            b"#5 [marketplace builder 2/8] RUN uv sync --locked --package marketplace --no-default-groups --no-editable --no-install-workspace\n#5 0.1 Downloading package\n#5 DO"
        )
        module.read_progress(streams, progress)
        assert progress.executing == {5}
        assert not module.progress_drained(streams)
        module.signal_when_ready(progress, streams, poll, 42, signal.SIGINT, status)
        assert not signals and not status
        capture.write(b"NE 0.2s\n")
        assert not module.progress_drained(streams)
        module.read_progress(streams, progress)
        assert module.progress_drained(streams)
        assert not progress.executing
        module.signal_when_ready(progress, streams, poll, 42, signal.SIGINT, status)
        assert not signals and not status
        capture.write(
            b"#6 [notification builder 2/8] RUN uv sync --locked --package notification --no-default-groups --no-editable --no-install-workspace\n#6 0.1 Downloading package\n"
        )
        module.read_progress(streams, progress)
        module.signal_when_ready(progress, streams, poll, 42, signal.SIGINT, status)
        assert signals == [(42, signal.SIGINT)] and status["service"] == "notification"


def test_wrong_service_label_rejected_and_preserved(
    build: ModuleType,
    inv: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    recs = [image_record(inv, i, svc) for i, svc in enumerate(inv.SERVICES, 1)]
    original = recs[0]
    wrong = replace(
        original,
        labels=tuple(sorted(inv.ownership("ci-owned", "notification").items())),
    )
    assert dict(wrong.labels)["org.marketplace.ci.run"] == "ci-owned"
    recs[0] = wrong
    current = {("image", r.key): r for r in recs}
    with pytest.raises(build.Failure, match="invalid image ownership"):
        inv.candidates(current, {}, "ci-owned")
    calls = []

    def inspect(_cmd: object, kind: str, ref: str) -> ImageFields:
        assert kind == "image"
        return next(r for r in current.values() if ref == r.key or ref in r.names)

    monkeypatch.setattr(build, "inspect", inspect)

    def cmd(args: list[str]) -> bytes:
        calls.append(args)
        current.pop(("image", args[-1]))
        return b""

    task = build.Construction(build.Supervisor(), cmd, "ci-owned", {})
    task.construct(lambda: None)
    monkeypatch.setattr(build, "stable", lambda *_: dict(current))
    with pytest.raises(build.Failure, match="final resource inventory mismatch"):
        task.cleanup()
    assert list(current) == [("image", wrong.key)]
    assert wrong.key not in [args[-1] for args in calls]
    assert set(args[-1] for args in calls) == {r.key for r in recs[1:]}


def test_final_child_wait_failure_irreversible_and_no_docker_afterward(
    build: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    processes = importlib.import_module("processes")
    real_waitpid = processes.os.waitpid
    waits = []
    runner = build.Supervisor()

    def failed_wait(pid: int, flags: int) -> tuple[int, int]:
        if pid == -1 and flags == os.WNOHANG:
            waits.append((pid, flags))
            raise OSError("synthetic final wait failure")
        return real_waitpid(pid, flags)

    monkeypatch.setattr(processes.os, "waitpid", failed_wait)
    task = build.Construction(
        runner, lambda _: pytest.fail("Docker after failed final wait"), "ci-owned", {}
    )
    with runner:
        with pytest.raises(build.Failure, match="status 9"):
            with runner.reconcile_after(task.cleanup, "CLEANUP_INCOMPLETE"):
                task.construct(
                    lambda: runner.run(
                        [sys.executable, "-c", "raise SystemExit(9)"],
                        cwd=tmp_path,
                        env={},
                    )
                )
        assert (
            waits == [(-1, os.WNOHANG)]
            and runner.reap_state == "REAP_FAILED"
            and task.settlement == "UNKNOWN"
        )
        monkeypatch.setattr(
            processes.subprocess,
            "Popen",
            lambda *a, **k: pytest.fail("process launched after failed wait"),
        )
        with pytest.raises(build.Failure, match="reconciliation incomplete"):
            runner.run(["synthetic-not-docker"], cwd=tmp_path, env={})
        assert runner.reap_state == "REAP_FAILED"
    output = capsys.readouterr().out
    assert "BUILD_SETTLEMENT_UNKNOWN" in output and "CLEANUP_INCOMPLETE" in output
    assert runner.reap_state == "REAP_FAILED" and "constructed" not in output


@pytest.mark.parametrize(
    "line",
    [
        b"#5 CACHED",
        b"#5 ERROR build failed",
        b"#5 CANCELED",
        b"#5",
    ],
)
def test_contradictory_or_failed_progress_refuses_signal(line: bytes) -> None:
    module = load_live_module("invalid_progress_sequence")
    progress = module.Progress()
    progress.feed(
        b"#5 [marketplace builder 2/8] RUN uv sync --locked --package marketplace --no-default-groups --no-editable --no-install-workspace"
    )
    progress.feed(b"#5 0.1 Downloading package")
    with pytest.raises(module.Failure):
        progress.feed(line)


def test_completed_step_no_longer_authorizes_activity() -> None:
    module = load_live_module("completed_progress_sequence")
    progress = module.Progress()
    header = b"#5 [marketplace builder 2/8] RUN uv sync --locked --package marketplace --no-default-groups --no-editable --no-install-workspace"
    progress.feed(header)
    progress.feed(header)
    progress.feed(b"#5 0.1 Downloading package")
    progress.feed(b"#5 DONE 1s")
    progress.feed(header)
    assert not progress.active and not progress.executing
    with pytest.raises(module.Failure, match="contradictory"):
        progress.feed(b"#5 0.2 Downloading package")


def test_progress_rechecks_drain_at_signal_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import select

    module = load_live_module("progress_drain_race")
    progress = module.Progress()
    with (tmp_path / "capture").open("w+b", buffering=0) as capture:
        fd = capture.fileno()
        streams = {fd: (0, b"")}
        capture.write(
            b"#5 [marketplace builder 2/8] RUN uv sync --locked --package marketplace --no-default-groups --no-editable --no-install-workspace\n#5 0.1 Downloading package\n"
        )
        module.read_progress(streams, progress)
        real_drained = module.progress_drained
        checks = []

        def raced_drain(records: dict[int, tuple[int, bytes]]) -> bool:
            checks.append(True)
            if len(checks) == 2:
                capture.write(b"#5 DO")
            return real_drained(records)

        monkeypatch.setattr(module, "progress_drained", raced_drain)
        monkeypatch.setattr(
            signal,
            "pidfd_send_signal",
            lambda *a: pytest.fail("signalled while new record was pending"),
        )
        status: dict[str, object] = {}
        module.signal_when_ready(
            progress, streams, select.poll(), 42, signal.SIGINT, status
        )
        assert len(checks) == 2 and not status


def test_preflight_missing_explicit_builder_binding_fails_before_build(
    build: ModuleType, tmp_path: Path
) -> None:
    import socket

    host = f"unix://{tmp_path}/fixture"
    with socket.socket(socket.AF_UNIX) as fixture:
        fixture.bind(str(tmp_path / "fixture"))
        commands = []

        def cmd(args: list[str]) -> bytes:
            commands.append(args)
            if args[0] == "version":
                return b"29"
            if args[:2] == ["buildx", "inspect"]:
                return f"Name: default\nDriver: docker\nNodes:\nName: default\nEndpoint: {host}\nStatus: running\nBuildKit version: v0.39.1\n".encode()
            assert args == ["compose", "--env-file", "/dev/null", "build", "--help"]
            return b"no builder capability"

        with pytest.raises(build.Failure, match="builder selection unavailable"):
            build.preflight(cmd, host)
        assert not any("--bootstrap" in args for args in commands)


def test_partial_record_in_second_stream_prevents_interruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import select

    module = load_live_module("progress_two_streams")
    progress = module.Progress()
    with (
        (tmp_path / "stdout").open("w+b", buffering=0) as first,
        (tmp_path / "stderr").open("w+b", buffering=0) as second,
    ):
        streams = {first.fileno(): (0, b""), second.fileno(): (0, b"")}
        first.write(
            b"#5 [marketplace builder 2/8] RUN uv sync --locked --package marketplace --no-default-groups --no-editable --no-install-workspace\n#5 0.1 Downloading package\n"
        )
        second.write(b"#5 DO")
        module.read_progress(streams, progress)
        assert progress.executing == {5}
        monkeypatch.setattr(
            signal,
            "pidfd_send_signal",
            lambda *a: pytest.fail("signalled with incomplete stderr record"),
        )
        status: dict[str, object] = {}
        module.signal_when_ready(
            progress, streams, select.poll(), 42, signal.SIGINT, status
        )
        assert not status
        second.write(b"NE 0.2s\n")
        module.read_progress(streams, progress)
        assert module.progress_drained(streams) and not progress.executing
        module.signal_when_ready(
            progress, streams, select.poll(), 42, signal.SIGINT, status
        )
        assert not status


def test_unsupported_active_step_record_is_not_signal_evidence() -> None:
    module = load_live_module("invalid_active_progress")
    progress = module.Progress()
    progress.feed(
        b"#5 [marketplace builder 2/8] RUN uv sync --locked --package marketplace --no-default-groups --no-editable --no-install-workspace"
    )
    progress.feed(b"#5 0.1 Downloading package")
    with pytest.raises(module.Failure, match="unsupported"):
        progress.feed(b"#5 unknown terminal status")


def test_nonrunning_builder_never_bootstraps(build: ModuleType, tmp_path: Path) -> None:
    host = f"unix://{tmp_path}/fixture"
    with socket.socket(socket.AF_UNIX) as fixture:
        fixture.bind(str(tmp_path / "fixture"))

        def cmd(args: list[str]) -> bytes:
            if args[0] == "version":
                return b"29"
            assert args == ["buildx", "inspect", "default"]
            return f"Name: default\nDriver: docker\nNodes:\nName: default\nEndpoint: {host}\nStatus: stopped\nBuildKit version: v0.39.1\n".encode()

        with pytest.raises(build.Failure, match="inactive BuildKit"):
            build.preflight(cmd, host)


def test_partial_settled_construction_keeps_original_failure_after_safe_cleanup(
    build: ModuleType,
    inv: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = image_record(inv, 1, "marketplace")
    current = {("image", rec.key): rec}
    removals = []
    monkeypatch.setattr(build, "stable", lambda *_: dict(current))
    monkeypatch.setattr(build, "inspect", lambda *_: rec)

    def cmd(args: list[str]) -> bytes:
        assert args == ["image", "rm", "--no-prune", rec.key]
        removals.append(rec.key)
        current.clear()
        return b""

    runner = build.Supervisor()
    task = build.Construction(runner, cmd, "ci-owned", {})
    with pytest.raises(build.Failure, match="image reference unresolved"):
        with runner.reconcile_after(task.cleanup, "CLEANUP_INCOMPLETE"):
            task.construct(lambda: None)
            task.verify()
    assert (
        task.settlement == "SETTLED"
        and not task.results
        and removals == [rec.key]
        and not current
    )


def shared_step(service: str, instruction: bytes, step: int = 5) -> bytes:
    return f"#{step} [{service} builder 6/9] ".encode() + instruction


def sync_step(service: str, step: int = 6) -> bytes:
    return (
        f"#{step} [{service} builder 7/9] RUN uv sync --locked --package {service}"
        " --no-default-groups --no-editable --no-install-workspace"
    ).encode()


SHARED_INSTALL = b'RUN uv python install "$(cat .python-version)" --no-bin'


@pytest.mark.parametrize(
    "instruction",
    [
        b"WORKDIR /build",
        b"COPY .python-version pyproject.toml uv.lock ./",
        b"COPY services/marketplace/pyproject.toml services/marketplace/pyproject.toml",
        b"COPY services/telegram_gateway/pyproject.toml services/telegram_gateway/pyproject.toml",
        b"COPY services/notification/pyproject.toml services/notification/pyproject.toml",
        SHARED_INSTALL,
    ],
)
def test_exact_shared_alias_is_permanently_ineligible(instruction: bytes) -> None:
    module = load_live_module("exact_shared_alias")
    progress = module.Progress()
    progress.feed(shared_step("marketplace", instruction))
    progress.feed(b"#5 0.1 Downloading package")
    assert not progress.executing and 5 not in progress.active
    progress.feed(shared_step("notification", instruction))
    progress.feed(shared_step("telegram-gateway", instruction))
    progress.feed(shared_step("marketplace", instruction))
    progress.feed(b"#5 0.2 Downloading package")
    assert not progress.executing and 5 not in progress.active
    progress.feed(b"#5 DONE 1s")
    progress.feed(shared_step("notification", instruction))
    assert not progress.executing and 5 not in progress.active


@pytest.mark.parametrize(
    "substitution",
    [
        b'#5 [notification builder 6/9] RUN uv python install "different" --no-bin',
        b'#5 [notification builder 5/9] RUN uv python install "$(cat .python-version)" --no-bin',
        b'#5 [notification builder 6/10] RUN uv python install "$(cat .python-version)" --no-bin',
        b'#5 [notification runtime 6/9] RUN uv python install "$(cat .python-version)" --no-bin',
        b'#5 [unapproved builder 6/9] RUN uv python install "$(cat .python-version)" --no-bin',
        b"#5 [notification builder 6/9] RUN echo unexpected",
        sync_step("notification", 5),
    ],
)
def test_shared_alias_substitution_is_rejected(substitution: bytes) -> None:
    module = load_live_module("bad_shared_alias")
    progress = module.Progress()
    progress.feed(shared_step("marketplace", SHARED_INSTALL))
    with pytest.raises(module.Failure, match=r"contradictory BuildKit step identity"):
        progress.feed(substitution)


def test_nonshared_header_conflict_is_not_quarantined() -> None:
    module = load_live_module("nonshared_header_conflict")
    progress = module.Progress()
    progress.feed(b"#5 [marketplace internal] load metadata for some-reference")
    with pytest.raises(module.Failure, match=r"contradictory BuildKit step identity"):
        progress.feed(b"#5 [notification internal] load metadata for another-reference")


@pytest.mark.parametrize(
    "terminal",
    [b"#5 CACHED", b"#5 ERROR build failed", b"#5 CANCELLED"],
)
def test_quarantine_does_not_hide_terminal_conflict(terminal: bytes) -> None:
    module = load_live_module("quarantined_terminal")
    progress = module.Progress()
    progress.feed(shared_step("marketplace", SHARED_INSTALL))
    progress.feed(shared_step("notification", SHARED_INSTALL))
    progress.feed(b"#5 0.1 Downloading package")
    with pytest.raises(module.Failure):
        progress.feed(terminal)


def test_quarantine_does_not_allow_contradictory_completion_or_late_execution() -> None:
    module = load_live_module("quarantined_completion")
    for record in (b"#5 CACHED", b"#5 0.2 Downloading package"):
        progress = module.Progress()
        progress.feed(shared_step("marketplace", SHARED_INSTALL))
        progress.feed(shared_step("notification", SHARED_INSTALL))
        progress.feed(b"#5 DONE 1s")
        with pytest.raises(module.Failure, match="contradictory"):
            progress.feed(record)


@pytest.mark.parametrize(
    "header",
    [
        b"#6 [marketplace builder 7/9] RUN uv sync --locked --package notification --no-default-groups --no-editable --no-install-workspace",
        b"#6 [marketplace builder 7/9] RUN uv sync --locked",
        b"#6 [marketplace runtime 7/9] RUN uv sync --locked --package marketplace --no-default-groups --no-editable --no-install-workspace",
        b"#6 [marketplace builder 7/9] RUN uv sync --locked --package marketplace --no-default-groups --no-editable --no-install-workspace && echo unexpected",
    ],
)
def test_only_exact_service_specific_instruction_can_authorize_execution(
    header: bytes,
) -> None:
    module = load_live_module("ineligible_sync_header")
    progress = module.Progress()
    if b"&& echo unexpected" in header:
        progress.feed(header)
        progress.feed(b"#6 0.1 Downloading package")
        assert not progress.executing
    else:
        with pytest.raises(module.Failure, match="unsupported"):
            progress.feed(header)


def test_new_shared_alias_invalidates_stale_execution_before_fresh_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import select

    module = load_live_module("shared_alias_stale")
    progress = module.Progress()
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(
        signal, "pidfd_send_signal", lambda pidfd, sig: signals.append((pidfd, sig))
    )
    status: dict[str, object] = {}
    with (tmp_path / "capture").open("w+b", buffering=0) as capture:
        streams = {capture.fileno(): (0, b"")}
        capture.write(
            b"\n".join(
                [
                    shared_step("marketplace", SHARED_INSTALL),
                    sync_step("marketplace", 6),
                    b"#6 0.1 Downloading package",
                    shared_step("notification", SHARED_INSTALL),
                    sync_step("marketplace", 6),
                    b"#6 0.2 Downloading package",
                    b"",
                ]
            )
        )
        module.read_progress(streams, progress)
        module.signal_when_ready(
            progress, streams, select.poll(), 42, signal.SIGINT, status
        )
        assert not signals and not status
        capture.write(
            sync_step("telegram-gateway", 7) + b"\n#7 0.1 Downloading package\n"
        )
        module.read_progress(streams, progress)
        module.signal_when_ready(
            progress, streams, select.poll(), 42, signal.SIGINT, status
        )
        assert signals == [(42, signal.SIGINT)]
        assert status["step"] == 7 and status["service"] == "telegram-gateway"


def test_conflict_diagnostics_are_static_and_do_not_disclose_raw_header() -> None:
    module = load_live_module("progress_diagnostic")
    progress = module.Progress()
    progress.feed(sync_step("marketplace"))
    progress.feed(b"#6 0.1 Downloading package")
    with pytest.raises(module.Failure, match=r"step=6") as error:
        progress.feed(b"#6 [marketplace builder 7/9] RUN arbitrary-private-value")
    message = str(error.value)
    assert "arbitrary-private-value" not in message and "RUN" not in message
    assert "eligible" in message and "executing=1" in message


def test_shared_alias_allowlist_corresponds_to_actual_shared_dockerfile_inputs() -> (
    None
):
    module = load_live_module("shared_instruction_source")
    sources = {
        svc: (ROOT / "docker" / filename).read_bytes().splitlines()
        for svc, filename in (
            ("marketplace", "marketplace.Dockerfile"),
            ("notification", "notification.Dockerfile"),
            ("telegram-gateway", "gateway.Dockerfile"),
        )
    }
    for operation in module.SHARED_BUILDER:
        source_line = (
            operation + b" AS builder" if operation.startswith(b"FROM ") else operation
        )
        assert all(source_line in source for source in sources.values())
    for operation in module.SHARED_RUNTIME:
        source_line = operation.replace(b"docker.io/library/", b"", 1) + b" AS runtime"
        assert all(source_line in source for source in sources.values())
    for service, source in sources.items():
        header = sync_step(service).split(b"] ", 1)[1]
        assert header in source
    # Deliberately exclude identical-looking commands operating on different
    # service-specific filesystem graphs.
    assert b"COPY --from=builder /opt/python /opt/python" not in module.SHARED_RUNTIME
    assert b"WORKDIR /app" not in module.SHARED_RUNTIME


@pytest.mark.parametrize(
    ("stage", "operation"),
    [
        (
            "builder",
            b"FROM ghcr.io/astral-sh/uv:0.13.13-trixie-slim@sha256:30ec12669a921f9bc865bac187cd8fe402d9ef79f88a9d1c2caec8ab41af1705",
        ),
        (
            "runtime",
            b"FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979",
        ),
        (
            "runtime",
            b"FROM docker.io/library/debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979",
        ),
    ],
)
def test_exact_pinned_base_alias_is_ineligible(stage: str, operation: bytes) -> None:
    module = load_live_module("shared_base_alias")
    progress = module.Progress()
    for service in ("marketplace", "notification", "telegram-gateway"):
        progress.feed(f"#5 [{service} {stage} 1/9] ".encode() + operation)
    assert 5 in progress.quarantined and not progress.active
    progress.feed(b"#5 CACHED")
    assert not progress.executing


def test_fresh_positive_step_is_required_and_actual_exit_blocks_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import select

    module = load_live_module("fresh_step_process_exit")
    progress = module.Progress()
    status: dict[str, object] = {}
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(
        signal, "pidfd_send_signal", lambda pidfd, sig: calls.append((pidfd, sig))
    )
    with (tmp_path / "capture").open("w+b", buffering=0) as capture:
        streams = {capture.fileno(): (0, b"")}
        capture.write(
            b"\n".join(
                [
                    shared_step("marketplace", SHARED_INSTALL),
                    shared_step("notification", SHARED_INSTALL),
                    b"#5 0.1 Downloading package",
                    sync_step("notification"),
                    b"",
                ]
            )
        )
        module.read_progress(streams, progress)
        module.signal_when_ready(
            progress, streams, select.poll(), 42, signal.SIGINT, status
        )
        assert not calls and not status
        capture.write(b"#6 0.1 Downloading package\n")
        module.read_progress(streams, progress)
        with subprocess.Popen([sys.executable, "-c", "pass"]) as exited:
            pidfd = os.pidfd_open(exited.pid)
            try:
                assert exited.wait(timeout=5) == 0
                poll = select.poll()
                poll.register(pidfd, select.POLLIN)
                assert poll.poll(0)
                module.signal_when_ready(
                    progress, streams, poll, 42, signal.SIGINT, status
                )
            finally:
                os.close(pidfd)
        assert not calls and not status


@pytest.mark.parametrize(
    ("bad_record", "message"),
    [
        (b"#5 [notification builder 6/9]", "malformed BuildKit header"),
        (b"#5 [notification builder 6/9", "malformed BuildKit header"),
        (b"#5 [notification builder 6/9]   ", "malformed BuildKit header"),
        (
            b"#5  [notification builder 6/9] RUN uv python install",
            "malformed BuildKit header",
        ),
        (b"#5 unknown terminal status", "unsupported active BuildKit progress record"),
    ],
)
def test_malformed_quarantined_install_rejects_pending_independent_signal(
    bad_record: bytes,
    message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import select

    module = load_live_module("malformed_quarantined_progress")
    progress = module.Progress()
    status: dict[str, object] = {}
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(
        signal, "pidfd_send_signal", lambda pidfd, sig: sent.append((pidfd, sig))
    )
    with (tmp_path / "capture").open("w+b", buffering=0) as capture:
        streams = {capture.fileno(): (0, b"")}
        capture.write(
            b"\n".join(
                [
                    shared_step("marketplace", SHARED_INSTALL),
                    sync_step("notification"),
                    b"#6 0.1 Downloading package",
                    bad_record,
                    b"",
                ]
            )
        )
        with pytest.raises(module.Failure, match=message):
            module.read_progress(streams, progress)
            module.signal_when_ready(
                progress, streams, select.poll(), 42, signal.SIGINT, status
            )
        assert not sent and not status


def test_quarantined_install_after_valid_alias_rejects_unsupported_record() -> None:
    module = load_live_module("quarantined_install_unsupported")
    for previous_service in ("marketplace", "notification"):
        progress = module.Progress()
        progress.feed(shared_step(previous_service, SHARED_INSTALL))
        progress.feed(shared_step("telegram-gateway", SHARED_INSTALL))
        progress.feed(b"#5 0.1 Downloading package")
        assert not progress.executing
        with pytest.raises(
            module.Failure, match="unsupported active BuildKit progress record"
        ):
            progress.feed(b"#5 unknown terminal status")


def test_malformed_header_for_unrelated_step_refuses_observation() -> None:
    module = load_live_module("unrelated_header_malformed")
    progress = module.Progress()
    progress.feed(sync_step("marketplace"))
    progress.feed(b"#6 0.1 Downloading package")
    with pytest.raises(module.Failure, match="malformed BuildKit header"):
        progress.feed(b"#7 [unrelated internal]")
