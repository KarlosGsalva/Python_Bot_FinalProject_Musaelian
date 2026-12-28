"""Explicit operator-only live scenarios; run only on a verified disposable engine."""

from __future__ import annotations

import argparse
import array
import hashlib
import importlib
import json
import os
import re
import select
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import TracebackType
from typing import IO, Any
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[4] / ".github/scripts/compose_images"
sys.path.insert(0, str(SCRIPTS))
build = importlib.import_module("build")
SERVICES = build.SERVICES
Failure = build.Failure


def check(ok: bool, message: str) -> None:
    if not ok:
        raise Failure(message)


def snapshot(host: str, scratch: Path) -> str:
    """Independent non-mutating inventory: full references/identities/ownership."""
    records: list[tuple[str, str, str]] = []
    env = {
        "HOME": str(scratch),
        "PATH": "/usr/bin:/bin",
        "DOCKER_CONFIG": str(scratch),
        "DOCKER_HOST": host,
    }
    deadline = time.monotonic() + 60

    def docker(args: list[str]) -> list[str]:
        remaining = min(10.0, deadline - time.monotonic())
        check(remaining > 0, "external inventory timed out")
        result = subprocess.run(
            ["/usr/bin/docker", *args],
            env=env,
            capture_output=True,
            timeout=remaining,
            check=False,
        )
        check(
            result.returncode == 0,
            f"external inventory {args[0]} {args[1]} failed (status {result.returncode})",
        )
        return result.stdout.decode().splitlines()

    for kind, fmt in {
        "container": "{{json .Name}} {{json .Config.Labels}}",
        "image": "{{json .RepoTags}} {{json .RepoDigests}} {{json .Config.Labels}}",
        "volume": "{{json .Name}} {{json .Labels}}",
        "network": "{{json .Name}} {{json .Labels}}",
    }.items():
        args = [kind, "ls", "-q"]
        if kind != "volume":
            args += ["--no-trunc"]
        if kind in {"image", "container"}:
            args += ["--all"]
        for key in sorted(set(docker(args))):
            check(
                bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]*", key)),
                "invalid external identity",
            )
            info = docker([kind, "inspect", "--format", fmt, key])
            check(len(info) == 1, "invalid external inspection")
            records.append((kind, key, info[0]))
    return hashlib.sha256(json.dumps(records).encode()).hexdigest()


def send_capture(
    ipc: socket.socket,
    proc: subprocess.Popen[bytes],
    stdout: IO[bytes],
    stderr: IO[bytes],
) -> None:
    pidfd = os.pidfd_open(proc.pid)
    try:
        descriptors = array.array("i", [stdout.fileno(), stderr.fileno(), pidfd])
        ipc.sendmsg([b"BUILD"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, descriptors)])
    finally:
        os.close(pidfd)


def final_supervision_proven(supervisor: build.Supervisor) -> bool:
    if supervisor.reap_state != "IDLE" or supervisor._children():
        return False
    try:
        os.waitpid(-1, os.WNOHANG)
    except ChildProcessError:
        return True
    return False


def request_observer_cancel() -> None:
    try:
        signal.raise_signal(signal.SIGTERM)
    except BaseException:
        # Even if notification fails, return the process to its bounded supervisor.
        pass


def instrumented(
    args: argparse.Namespace, ipc: socket.socket, report: IO[bytes]
) -> int:
    os.dup2(report.fileno(), sys.stdout.fileno())
    os.dup2(report.fileno(), sys.stderr.fileno())
    launch = subprocess.Popen
    construct = build.Construction.construct
    stop = build.Supervisor._finish
    exit_supervisor = build.Supervisor.__exit__
    observer_failed = False
    final_reaped = False

    def observe_launch(
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        stdin: IO[bytes],
        stdout: IO[bytes],
        stderr: IO[bytes],
        start_new_session: bool,
    ) -> subprocess.Popen[bytes]:
        nonlocal observer_failed
        proc = launch(
            argv,
            cwd=cwd,
            env=env,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            start_new_session=start_new_session,
        )
        if argv[:4] == ["/usr/bin/docker", "compose", "--progress", "plain"] and argv[
            -4:
        ] == ["build", "--builder", "default", "--no-cache"]:
            try:
                send_capture(ipc, proc, stdout, stderr)
            except BaseException:
                # The actual Popen must return to the production supervisor even
                # if observation fails. Ask its installed signal handler to cancel;
                # a failed notification cannot bypass bounded command reconciliation.
                observer_failed = True
                request_observer_cancel()
        return proc

    def settled(self: build.Construction, submit: Callable[[], None]) -> None:
        construct(self, submit)
        if args.scenario == "post-settlement":
            ipc.send(b"SETTLED")
            ipc.settimeout(3)
            check(ipc.recv(16) == b"CONTINUE", "barrier acknowledgement missing")

    def completion(self: build.Supervisor, proc: subprocess.Popen[bytes]) -> None:
        stop(self, proc)
        if isinstance(proc.args, list) and proc.args[-4:] == [
            "build",
            "--builder",
            "default",
            "--no-cache",
        ]:
            check(self.reap_state == "IDLE", "reaping not established")
            ipc.send(b"REAPED")

    def on_final_exit(
        self: build.Supervisor,
        exc: type[BaseException] | None,
        value: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        nonlocal final_reaped
        try:
            final_reaped = final_supervision_proven(self)
        finally:
            exit_supervisor(self, exc, value, tb)

    with (
        patch.object(subprocess, "Popen", observe_launch),
        patch.object(build.Construction, "construct", settled),
        patch.object(build.Supervisor, "_finish", completion),
        patch.object(build.Supervisor, "__exit__", on_final_exit),
    ):
        code = build.main(args)
    if observer_failed or not final_reaped:
        print("FINAL_SUPERVISION_UNPROVEN")
        return 1
    ipc.send(b"FINAL_REAPED")
    return code


# Only reviewed, identical, initial Dockerfile operations are alias-compatible.
# The shared runtime base precedes service-specific filesystem changes.
SHARED_INSTALL = b'RUN uv python install "$(cat .python-version)" --no-bin'
SHARED_BUILDER = frozenset(
    {
        b"FROM ghcr.io/astral-sh/uv:0.13.13-trixie-slim@sha256:30ec12669a921f9bc865bac187cd8fe402d9ef79f88a9d1c2caec8ab41af1705",
        b"WORKDIR /build",
        b"COPY .python-version pyproject.toml uv.lock ./",
        b"COPY services/marketplace/pyproject.toml services/marketplace/pyproject.toml",
        b"COPY services/telegram_gateway/pyproject.toml services/telegram_gateway/pyproject.toml",
        b"COPY services/notification/pyproject.toml services/notification/pyproject.toml",
        SHARED_INSTALL,
    }
)
SHARED_RUNTIME = frozenset(
    {
        b"FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979",
        b"FROM docker.io/library/debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979",
    }
)
SERVICE_HEADER = re.compile(
    rb"\[(marketplace|notification|telegram-gateway) (builder|runtime) +([1-9]\d{0,3})/([1-9]\d{0,3})\] (.+)"
)
POSITIVE_OUTPUT = re.compile(
    rb"\d+(?:\.\d+)?\s+\s*(?:Downloading|Downloaded|Using CPython|Resolved|Prepared|Installed|Building)\b"
)


def classify_header(payload: bytes) -> tuple[str, bytes]:
    header = SERVICE_HEADER.fullmatch(payload)
    if not header:
        return "other", b""
    service, stage, ordinal, count, operation = header.groups()
    if int(ordinal) > int(count):
        return "other", b""
    shared = SHARED_BUILDER if stage == b"builder" else SHARED_RUNTIME
    if operation in shared:
        return "shared", service
    expected_sync = (
        b"RUN uv sync --locked --package "
        + service
        + b" --no-default-groups --no-editable --no-install-workspace"
    )
    if stage == b"builder" and operation == expected_sync:
        return "eligible", service
    return "other", service


class Progress:
    """Recognize exclusive execution; shared aliases can never assign ownership."""

    def __init__(self) -> None:
        self.active: dict[int, str] = {}
        self.executing: set[int] = set()
        self.headers: dict[int, bytes] = {}
        self.terminal: dict[int, bytes] = {}
        self.quarantined: set[int] = set()
        self.quarantined_installs: set[int] = set()
        self.aliases: dict[int, set[bytes]] = {}
        self.retired: set[int] = set()
        self.started: set[int] = set()

    def identity_conflict(
        self, step: int, prior: str, current: str, same_tail: bool
    ) -> Failure:
        # Only fixed categories and bounded numeric/lifecycle fields leave memory.
        return Failure(
            f"contradictory BuildKit step identity step={step} prior={prior} "
            f"current={current} same_tail={int(same_tail)} executing={int(step in self.executing)} "
            f"terminal={int(step in self.terminal)}"
        )

    def recognize_alias(self, step: int, earlier: bytes, payload: bytes) -> None:
        prior, _ = classify_header(earlier)
        current, _ = classify_header(payload)
        same_tail = earlier.split(b" ", 1)[1] == payload.split(b" ", 1)[1]
        if prior != "shared" or current != "shared" or not same_tail:
            raise self.identity_conflict(step, prior, current, same_tail)
        seen = self.aliases[step]
        if payload not in seen:
            seen.add(payload)
            # New alias evidence invalidates every previously pending candidate;
            # even a repeated earlier header or later output cannot revive one.
            self.retired.update(self.active)
            self.active.clear()
            self.executing.clear()

    def record_header(self, step: int, payload: bytes) -> None:
        check(
            step not in self.terminal or step in self.headers,
            "contradictory step identity after completion",
        )
        earlier = self.headers.setdefault(step, payload)
        if earlier != payload:
            self.recognize_alias(step, earlier, payload)
            return
        kind, service = classify_header(payload)
        if kind == "shared":
            self.quarantined.add(step)
            self.aliases.setdefault(step, {payload})
            if payload.endswith(b"] " + SHARED_INSTALL):
                self.quarantined_installs.add(step)
        elif (
            kind == "eligible"
            and step not in self.terminal
            and step not in self.retired
            and step not in self.quarantined
        ):
            self.active[step] = service.decode("ascii")
        elif kind == "other":
            header = SERVICE_HEADER.fullmatch(payload)
            if header and header[5].startswith(b"RUN uv sync"):
                package = re.match(
                    rb"RUN uv sync --locked --package ([^\s]+)(?:\s|$)", header[5]
                )
                check(
                    header[2] == b"builder"
                    and package is not None
                    and package[1] == header[1],
                    "unsupported BuildKit service/package association",
                )

    def record_terminal(self, step: int, outcome: bytes) -> None:
        check(
            self.terminal.setdefault(step, outcome) == outcome,
            "contradictory BuildKit completion",
        )
        check(
            not (outcome == b"CACHED" and step in self.started),
            "contradictory cached execution",
        )
        self.active.pop(step, None)
        self.executing.discard(step)
        check(
            outcome not in {b"ERROR", b"CANCELED", b"CANCELLED"},
            "BuildKit failed before interruption",
        )

    def feed(self, line: bytes) -> None:
        entry = re.fullmatch(rb"#(0|[1-9]\d{0,8}) (.+)", line)
        if not entry:
            check(not re.match(rb"#\d", line), "malformed BuildKit progress record")
            return
        step, payload = int(entry[1]), entry[2]
        if payload.lstrip().startswith(b"["):
            check(
                bool(re.fullmatch(rb"\[[^\[\]\r\n]+\] \S.*", payload)),
                "malformed BuildKit header",
            )
            self.record_header(step, payload)
            return
        terminal = re.match(rb"(DONE|CACHED|ERROR|CANCELED|CANCELLED)\b", payload)
        if terminal:
            self.record_terminal(step, terminal[1])
            return
        timed = re.fullmatch(rb"\d+(?:\.\d+)?(?:\s+.*)?", payload)
        if (
            step in self.active
            or step in self.retired
            or step in self.quarantined_installs
        ):
            check(bool(timed), "unsupported active BuildKit progress record")
        if timed and step in self.headers and step in self.terminal:
            raise Failure("contradictory execution after completion")
        if POSITIVE_OUTPUT.match(payload):
            if step in self.active or step in self.retired or step in self.quarantined:
                self.started.add(step)
            if step in self.active:
                self.executing.add(step)


def read_progress(streams: dict[int, tuple[int, bytes]], progress: Progress) -> None:
    for fd, (offset, suffix) in streams.items():
        chunk = os.pread(fd, 65536, offset)
        check(offset + len(chunk) <= 32 * 1024 * 1024, "progress size exceeded")
        if chunk:
            lines = (suffix + chunk).split(b"\n")
            for line in lines[:-1]:
                progress.feed(line)
            check(len(lines[-1]) <= 16384, "invalid progress line")
            streams[fd] = offset + len(chunk), lines[-1]


def progress_drained(streams: dict[int, tuple[int, bytes]]) -> bool:
    # A complete read offset does not imply a complete newline-delimited record.
    return bool(streams) and all(
        not suffix and os.fstat(fd).st_size == offset
        for fd, (offset, suffix) in streams.items()
    )


def register_capture(
    ancillary: list[tuple[int, int, bytes]],
    streams: dict[int, tuple[int, bytes]],
    poll: select.poll,
    stack: ExitStack,
) -> None:
    check(len(ancillary) == 1 and not streams, "invalid descriptor frame")
    level, kind, raw = ancillary[0]
    check(
        (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS),
        "invalid observation channel",
    )
    fds = array.array("i")
    fds.frombytes(raw)
    for fd in fds:
        stack.callback(os.close, fd)
    check(len(fds) == 3, "missing capture descriptors")
    streams.update({fd: (0, b"") for fd in fds[:2]})
    poll.register(fds[2], select.POLLIN)


def record_reaping(message: bytes, status: dict[str, Any]) -> None:
    if message == b"REAPED":
        status["reaped"] = True
    else:
        check(
            status.get("reaped") is True, "final evidence without build reconciliation"
        )
        status["final_reaped"] = True


def signal_when_ready(
    progress: Progress,
    streams: dict[int, tuple[int, bytes]],
    poll: select.poll,
    supervisor: int,
    sig: signal.Signals,
    status: dict[str, Any],
) -> None:
    if progress.executing and not poll.poll(0) and progress_drained(streams):
        step = min(progress.executing)
        observed_at = time.monotonic()
        # Readiness is checked again after selecting the execution evidence;
        # newly arriving complete or partial records must be consumed first.
        if not progress_drained(streams):
            return
        check(not poll.poll(0), "inconclusive: build exited")
        status.update(
            step=step,
            service=progress.active[step],
            observed_at=observed_at,
            signal=sig,
            signalled_at=time.monotonic(),
        )
        signal.pidfd_send_signal(supervisor, sig)


def monitor(
    child: int, ipc: socket.socket, scenario: str, status: dict[str, Any]
) -> int:
    step_signals = {"sigint": signal.SIGINT, "sigterm": signal.SIGTERM}
    progress = Progress()
    streams: dict[int, tuple[int, bytes]] = {}
    poll = select.poll()
    with ExitStack() as stack:
        supervisor = os.pidfd_open(child)
        stack.callback(os.close, supervisor)
        watchdog = time.monotonic() + 1280
        while True:
            if time.monotonic() > watchdog:
                raise Failure("controller deadline expired")
            if select.select([ipc], [], [], 0.025)[0]:
                msg, ancillary, flags, _ = ipc.recvmsg(64, socket.CMSG_SPACE(12))
                check(not flags & socket.MSG_CTRUNC, "truncated observer channel")
                if msg == b"BUILD":
                    register_capture(ancillary, streams, poll, stack)
                elif msg in {b"REAPED", b"FINAL_REAPED"}:
                    record_reaping(msg, status)
                elif msg == b"SETTLED":
                    check(
                        scenario == "post-settlement" and status.get("reaped") is True,
                        "invalid settlement barrier",
                    )
                    status.update(
                        settled=True,
                        signal=signal.SIGTERM,
                        signalled_at=time.monotonic(),
                    )
                    signal.pidfd_send_signal(supervisor, signal.SIGTERM)
                    ipc.send(b"CONTINUE")
                elif not msg:
                    _, result = os.waitpid(child, 0)
                    return os.waitstatus_to_exitcode(result)
                else:
                    raise Failure("invalid observer frame")
            if scenario not in step_signals or "signal" in status:
                continue
            read_progress(streams, progress)
            signal_when_ready(
                progress, streams, poll, supervisor, step_signals[scenario], status
            )


def cancel_and_collect(child: int) -> None:
    try:
        reaped, _ = os.waitpid(child, os.WNOHANG)
    except ChildProcessError:
        return
    if reaped:
        return
    os.kill(child, signal.SIGTERM)
    end = time.monotonic() + 9
    while time.monotonic() < end:
        if os.waitpid(child, os.WNOHANG)[0]:
            return
        time.sleep(0.05)
    os.kill(child, signal.SIGKILL)
    os.waitpid(child, 0)


SAFE_CHILD_LINES = frozenset(
    {
        "STAGE validated_inputs",
        "STAGE engine_version",
        "STAGE builder_inspect",
        "STAGE builder_endpoint",
        "STAGE compose_builder_support",
        "STAGE engine_baseline",
        "STAGE image_construction",
        "STAGE image_identity_verification",
        "STAGE lockfile_verification",
        "STAGE image_config_verification",
        "STAGE one_off_identity_verification",
        "STAGE engine_reconciliation",
        "BUILD_SETTLEMENT_UNKNOWN",
        "PROBE_SETTLEMENT_UNKNOWN",
        "CLEANUP_INCOMPLETE",
        "owned command reconciliation failed",
        "command temporary cleanup failed",
        "verification cancelled",
        "unexpected builder",
        "invalid builder field",
        "duplicate builder nodes section",
        "missing builder node",
        "different builder endpoint",
        "inactive BuildKit",
        "builder selection unavailable",
        "engine unavailable",
        "local endpoint required",
        "local socket required",
        "image construction verification failed",
        "command timed out",
        "verification deadline expired",
        "command left descendants",
        "unsafe cleanup state",
        "final resource inventory mismatch",
        "invalid inventory identity",
        "invalid resource id",
        "invalid resource name",
        "invalid inspection record",
        "unexpected Docker resource",
        "image reference unresolved",
        "invalid image ownership",
        "unexpected image reference",
        "image association changed",
        "image reference association changed",
        "IMAGE_IDENTITY_CHANGED",
        "FINAL_SUPERVISION_UNPROVEN",
        "IMAGE_ASSOCIATION_FAILURE tag",
        "IMAGE_ASSOCIATION_FAILURE digest",
        "CONTAINER_INSPECT_FAILURE canonical",
        "CONTAINER_INSPECT_FAILURE legacy",
    }
)


def sanitized_child_lines(lines: list[str]) -> list[str]:
    return [
        line
        for line in lines
        if line in SAFE_CHILD_LINES
        or re.fullmatch(r"command failed \(status -?[0-9]{1,3}\)", line)
        or re.fullmatch(
            r"IMAGE_REFERENCES tags=[0-9]{1,6} digests=[0-9]{1,6} canonical=[01] tags_valid=[01] digests_valid=[01]",
            line,
        )
        or re.fullmatch(
            r"INVENTORY_FAILURE (?:container|image|network|volume) (?:list(?: response)?|inspect (?:identity (?:canonical|legacy)|identity-mismatch|response)|remove)",
            line,
        )
    ]


def verify(args: argparse.Namespace, temp: Path) -> dict[str, Any]:
    print("LIVE_STAGE baseline_snapshot", flush=True)
    build.endpoint(args.docker_host)
    before = snapshot(args.docker_host, temp)
    status: dict[str, Any] = {
        "scenario": args.scenario,
        "environment": args.disposable_environment,
    }
    with (temp / "status").open("x+b") as report:
        parent, worker = socket.socketpair(type=socket.SOCK_SEQPACKET)
        child = os.fork()
        if child == 0:
            parent.close()
            try:
                code = instrumented(args, worker, report)
            except Exception:
                code = 1
            sys.stdout.flush()
            sys.stderr.flush()
            worker.close()
            os._exit(code)
        worker.close()
        print("LIVE_STAGE worker_monitor", flush=True)
        try:
            rc = monitor(child, parent, args.scenario, status)
            end = time.monotonic()
        finally:
            parent.close()
            cancel_and_collect(child)
            report.seek(0)
            lines = report.read(8192).decode("utf-8", errors="replace").splitlines()
            for line in sanitized_child_lines(lines):
                print(line, flush=True)
        print(f"LIVE_WORKER_EXIT {rc}", flush=True)
    print("LIVE_STAGE final_snapshot", flush=True)
    after = snapshot(args.docker_host, temp)
    status.update(exit_status=rc, baseline_restored=before == after)
    check(
        status.get("reaped") is True and status.get("final_reaped") is True,
        "no conclusive process reconciliation",
    )
    if args.scenario == "success":
        check(rc == 0 and before == after, "successful construction not verified")
        data = json.loads(lines[-1])
        ids = data["constructed"]
        expected_one_offs = {
            "marketplace-migrate": ids.get("marketplace"),
            "marketplace-seed": ids.get("marketplace"),
            "notification-migrate": ids.get("notification"),
        }
        expected_locks = {
            "marketplace": 29,
            "notification": 21,
            "telegram-gateway": 24,
        }
        check(
            set(ids) == set(SERVICES)
            and len(set(ids.values())) == 3
            and all(re.fullmatch(r"sha256:[0-9a-f]{64}", v) for v in ids.values())
            and data.get("reconciled") is True
            and data.get("runtime_probes_verified") is False
            and data.get("one_offs") == expected_one_offs
            and data.get("lock_counts") == expected_locks,
            "invalid construction evidence",
        )
        status.update(
            images=ids,
            one_offs=data["one_offs"],
            lock_counts=data["lock_counts"],
            runtime_probes_verified=False,
        )
    else:
        check(
            "signal" in status and rc == 128 + status["signal"],
            "expected cancellation not observed",
        )
        status["cancel_seconds"] = end - status["signalled_at"]
        check(status["cancel_seconds"] <= 7, "cancellation deadline exceeded")
        if args.scenario == "post-settlement":
            check(
                status.get("settled") is True
                and (before == after or "CLEANUP_INCOMPLETE" in lines),
                "post-settlement reconciliation unverified",
            )
        else:
            check(
                "BUILD_SETTLEMENT_UNKNOWN" in lines and "CLEANUP_INCOMPLETE" in lines,
                "uncertain construction not reported",
            )
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute-live", action="store_true", required=True)
    parser.add_argument(
        "--scenario",
        required=True,
        choices=["success", "sigint", "sigterm", "post-settlement"],
    )
    parser.add_argument("--docker-host", required=True)
    parser.add_argument("--disposable-environment", required=True)
    args = parser.parse_args()
    try:
        check(
            bool(re.fullmatch(r"[a-zA-Z0-9_.-]{1,120}", args.disposable_environment)),
            "invalid environment id",
        )
        with TemporaryDirectory(prefix="compose-observer-") as directory:
            status = verify(args, Path(directory))
        print(json.dumps(status, sort_keys=True))
    except Failure as error:
        # Failure is raised by the controller's fixed checks, never raw command output.
        print(str(error))
        print(
            "live verification failed or inconclusive; dispose of the dedicated environment"
        )
        return 1
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ):
        print(
            "live verification failed or inconclusive; dispose of the dedicated environment"
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
