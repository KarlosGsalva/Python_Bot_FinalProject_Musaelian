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
probe_contracts = importlib.import_module("probe_contracts")
probes_mod = importlib.import_module("probes")
SERVICES = build.SERVICES
Failure = build.Failure
_no_dups = probe_contracts._no_dups


def _canon(obj: object) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


STDIN_LIMIT, CREATE_STDOUT_LIMIT, REPORT_LIMIT = 262144, 256, 65536
IPC_FRAME_LIMIT, OBSERVER_SEND_TIMEOUT, EOF_WAIT_SECONDS = 4096, 1.0, 10.0
CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
NONCE_RE = re.compile(r"[0-9a-f]{32}")
SHA256_RE = re.compile(r"sha256:[0-9a-f]{64}")
BUILD_TAIL = ["build", "--builder", "default", "--no-cache"]
PROBE_COMMAND_HASHES: dict[str, str] = {
    p: _sha(_canon([ep, c])) for p, (ep, c) in probes_mod.PROBE_COMMANDS.items()
}


def check(ok: bool, message: str) -> None:
    if not ok:
        raise Failure(message)


def _is_match(value: object, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and bool(pattern.fullmatch(value))


def _read_bounded_pread(stream: IO[bytes], limit: int, label: str) -> bytes:
    fd = stream.fileno()
    size = os.fstat(fd).st_size
    check(0 < size <= limit, f"{label} size invalid")
    raw = os.pread(fd, limit + 1, 0)
    check(len(raw) == size <= limit, f"{label} size mismatch")
    return raw


def _send_ipc_bounded(
    ipc: socket.socket,
    data: bytes,
    ancillary: list[tuple[int, int, bytes]] | None = None,
    *,
    timeout: float = OBSERVER_SEND_TIMEOUT,
) -> None:
    check(len(data) <= IPC_FRAME_LIMIT, "observer frame exceeded size limit")
    deadline = time.monotonic() + timeout
    wait = max(0.0, deadline - time.monotonic())
    check(bool(select.select([], [ipc], [], wait)[1]), "observer send timed out")
    left = deadline - time.monotonic()
    check(left > 0, "observer send timed out")
    prev = ipc.gettimeout()
    try:
        ipc.settimeout(left)
        ipc.sendmsg([data], ancillary) if ancillary else ipc.send(data)
    finally:
        ipc.settimeout(prev)


def _send_ipc_json(ipc: socket.socket, payload: dict[str, Any]) -> None:
    _send_ipc_bounded(ipc, _canon(payload))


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
        fds = array.array("i", [stdout.fileno(), stderr.fileno(), pidfd]).tobytes()
        _send_ipc_bounded(ipc, b"BUILD", [(socket.SOL_SOCKET, socket.SCM_RIGHTS, fds)])
    finally:
        os.close(pidfd)


PROBE_CREATE_PREFIX = (
    "/usr/bin/docker container create --pull never --interactive --read-only "
    "--network none --no-healthcheck --cap-drop ALL "
    "--security-opt no-new-privileges:true"
).split()
ONEOFF_CREATE_PREFIX = (
    "/usr/bin/docker container create --pull never --read-only "
    "--network none --no-healthcheck"
).split()


def _parse_probe_create_argv(argv: list[str]) -> tuple[str, dict[str, Any] | None]:
    n = len(PROBE_CREATE_PREFIX)
    if (
        argv[: len(ONEOFF_CREATE_PREFIX)] == ONEOFF_CREATE_PREFIX
        and "org.marketplace.ci.probe=one-off" in argv
    ):
        return "ignore", None
    if (
        argv[:n] != PROBE_CREATE_PREFIX
        or len(argv) < n + 13
        or argv[n] != "--name"
        or argv[n + 2 : n + 10 : 2] != ["--label"] * 4
        or argv[n + 10] != "--entrypoint"
    ):
        return "invalid", None
    raw_labels = argv[n + 3 : n + 10 : 2]
    if not all("=" in item for item in raw_labels):
        return "invalid", None
    labels = dict(item.split("=", 1) for item in raw_labels)
    probe = labels.get("org.marketplace.ci.probe")
    svc = labels.get("org.marketplace.ci.service")
    name, ep, img, cmd = argv[n + 1], argv[n + 11], argv[n + 12], argv[n + 13 :]
    if probe not in {"venv", "base"} or svc not in SERVICES or not name:
        return "invalid", None
    ch = _sha(_canon([ep, cmd]))
    if not _is_match(img, SHA256_RE) or ch != PROBE_COMMAND_HASHES[probe]:
        return "invalid", None
    meta = {"service": svc, "probe": probe, "image_id": img, "name": name}
    return "probe", {**meta, "command_sha256": ch}


def _observe_probe_start(
    argv: list[str], stdin: IO[bytes], proc: subprocess.Popen[bytes], ipc: socket.socket
) -> dict[str, Any] | None:
    prefix = ["/usr/bin/docker", "container", "start", "--attach", "--interactive"]
    if len(argv) != 6 or argv[:5] != prefix or not _is_match(argv[5], CONTAINER_ID):
        _send_ipc_json(ipc, {"kind": "probe_invalid", "reason": "start"})
        return None
    raw = _read_bounded_pread(stdin, STDIN_LIMIT, "probe stdin")
    parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_dups)
    check(isinstance(parsed, dict), "invalid probe stdin payload")
    svc, prb, nonce = parsed.get("service"), parsed.get("probe"), parsed.get("nonce")
    check(
        svc in SERVICES and prb in {"venv", "base"} and _is_match(nonce, NONCE_RE),
        "invalid probe stdin header",
    )
    frame = {"cid": argv[5], "service": svc, "probe": prb, "pid": proc.pid}
    extra = {"nonce": nonce, "stdin_sha256": _sha(raw), "stdin_bytes": len(raw)}
    _send_ipc_json(ipc, {"kind": "probe_start", **frame, **extra})
    return frame


def _observe_completion(
    runner: build.Supervisor,
    proc: subprocess.Popen[bytes],
    ipc: socket.socket,
    create_pending: tuple[dict[str, Any], IO[bytes]] | None,
    start_pending: dict[str, Any] | None,
) -> None:
    is_build = isinstance(proc.args, list) and proc.args[-4:] == BUILD_TAIL
    if is_build or create_pending is not None or start_pending is not None:
        check(runner.reap_state == "IDLE", "reaping not established")
    if is_build:
        _send_ipc_bounded(ipc, b"REAPED")
    elif create_pending is not None and proc.returncode == 0:
        meta, stdout = create_pending
        cid = (
            _read_bounded_pread(stdout, CREATE_STDOUT_LIMIT, "create").decode().strip()
        )
        check(_is_match(cid, CONTAINER_ID), "invalid probe container id")
        _send_ipc_json(ipc, {"kind": "probe_create", "cid": cid, **meta})
    elif start_pending is not None and proc.returncode == 0:
        _send_ipc_json(ipc, {"kind": "probe_complete", **start_pending})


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


def _observe_launched_process(
    argv: list[str],
    proc: subprocess.Popen[bytes],
    stdin: IO[bytes],
    stdout: IO[bytes],
    stderr: IO[bytes],
    ipc: socket.socket,
    pending_creates: dict[int, tuple[dict[str, Any], IO[bytes]]],
    pending_starts: dict[int, dict[str, Any]],
) -> None:
    if (
        argv[:4] == ["/usr/bin/docker", "compose", "--progress", "plain"]
        and argv[-4:] == BUILD_TAIL
    ):
        send_capture(ipc, proc, stdout, stderr)
    elif argv[:3] == ["/usr/bin/docker", "container", "create"]:
        kind, meta = _parse_probe_create_argv(argv)
        if kind == "invalid":
            _send_ipc_json(ipc, {"kind": "probe_invalid", "reason": "create"})
        elif kind == "probe" and meta is not None:
            pending_creates[id(proc)] = (meta, stdout)
    elif argv[:3] == ["/usr/bin/docker", "container", "start"]:
        started = _observe_probe_start(argv, stdin, proc, ipc)
        if started is not None:
            pending_starts[id(proc)] = started


def _finish_instrumented(
    ipc: socket.socket, observer_failed: bool, final_reaped: bool, code: int
) -> int:
    if observer_failed or not final_reaped:
        print("FINAL_SUPERVISION_UNPROVEN")
        return 1
    try:
        _send_ipc_bounded(ipc, b"FINAL_REAPED")
    except BaseException:
        return 1
    return code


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
    pending_creates: dict[int, tuple[dict[str, Any], IO[bytes]]] = {}
    pending_starts: dict[int, dict[str, Any]] = {}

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
        try:
            _observe_launched_process(
                argv, proc, stdin, stdout, stderr, ipc, pending_creates, pending_starts
            )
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
            _send_ipc_bounded(ipc, b"SETTLED")
            ipc.settimeout(3)
            check(ipc.recv(16) == b"CONTINUE", "barrier acknowledgement missing")

    def completion(self: build.Supervisor, proc: subprocess.Popen[bytes]) -> None:
        nonlocal observer_failed
        stop(self, proc)
        try:
            create_pending = pending_creates.pop(id(proc), None)
            start_pending = pending_starts.pop(id(proc), None)
            _observe_completion(self, proc, ipc, create_pending, start_pending)
        except BaseException:
            observer_failed = True
            request_observer_cancel()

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
    return _finish_instrumented(ipc, observer_failed, final_reaped, code)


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


def _adopt_ancillary_fds(
    ancillary: list[tuple[int, int, bytes]], stack: ExitStack
) -> tuple[list[int], list[tuple[int, int, bytes]]]:
    fds: list[int] = []
    for level, kind, raw in ancillary:
        if (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS):
            arr = array.array("i")
            arr.frombytes(raw[: len(raw) - (len(raw) % arr.itemsize)])
            for fd in arr:
                stack.callback(os.close, fd)
                fds.append(fd)
    cred = (socket.SOL_SOCKET, socket.SCM_CREDENTIALS)
    return fds, [c for c in ancillary if c[:2] != cred]


def _record_probe_create(
    frame: dict[str, Any],
    by_cid: dict[str, tuple[str, str]],
    observed: dict[str, dict[str, dict[str, Any]]],
) -> None:
    svc, prb, cid = frame.get("service"), frame.get("probe"), frame.get("cid")
    img, name, ch = (
        frame.get("image_id"),
        frame.get("name"),
        frame.get("command_sha256"),
    )
    check(
        svc in SERVICES
        and prb in {"venv", "base"}
        and _is_match(cid, CONTAINER_ID)
        and _is_match(img, SHA256_RE)
        and isinstance(name, str)
        and bool(name)
        and ch == PROBE_COMMAND_HASHES[prb],
        "invalid probe create frame",
    )
    assert isinstance(svc, str) and isinstance(prb, str) and isinstance(cid, str)
    svc_map = observed.setdefault(svc, {})
    check(cid not in by_cid and prb not in svc_map, "duplicate probe create")
    by_cid[cid] = (svc, prb)
    base = {"cid": cid, "image_id": img, "name": name, "command_sha256": ch}
    svc_map[prb] = {**base, "state": "created", "completed": False}


def _record_probe_frame(
    msg: bytes,
    by_cid: dict[str, tuple[str, str]],
    observed: dict[str, dict[str, dict[str, Any]]],
) -> None:
    try:
        frame = json.loads(msg.decode("utf-8"), object_pairs_hook=_no_dups)
    except ValueError, UnicodeDecodeError:
        raise Failure("invalid probe observation") from None
    check(isinstance(frame, dict), "invalid probe observation")
    kind = frame.get("kind")
    if kind == "probe_create":
        _record_probe_create(frame, by_cid, observed)
        return
    cid, svc, prb = frame.get("cid"), frame.get("service"), frame.get("probe")
    check(isinstance(cid, str) and by_cid.get(cid) == (svc, prb), "untracked probe")
    assert isinstance(svc, str) and isinstance(prb, str)
    entry = observed[svc][prb]
    if kind == "probe_start":
        nonce, digest = frame.get("nonce"), frame.get("stdin_sha256")
        size, pid = frame.get("stdin_bytes"), frame.get("pid")
        check(
            entry["state"] == "created"
            and _is_match(nonce, NONCE_RE)
            and _is_match(digest, CONTAINER_ID)
            and type(size) is int
            and 0 < size <= STDIN_LIMIT
            and type(pid) is int
            and pid > 0,
            "invalid probe start frame",
        )
        entry.update(
            state="started", nonce=nonce, stdin_sha256=digest, stdin_bytes=size, pid=pid
        )
    elif kind == "probe_complete":
        pid = frame.get("pid")
        check(
            entry["state"] == "started" and type(pid) is int and pid == entry["pid"],
            "invalid probe completion frame",
        )
        entry.update(state="completed", completed=True)
    else:
        raise Failure("invalid probe observation")


def _wait_child_bounded(
    child: int, deadline: float, message: str = "worker exit timed out after EOF"
) -> int:
    while True:
        reaped, result = os.waitpid(child, os.WNOHANG)
        if reaped:
            return os.waitstatus_to_exitcode(result)
        remaining = deadline - time.monotonic()
        check(remaining > 0, message)
        time.sleep(min(0.02, remaining))


def register_capture(
    ancillary: list[tuple[int, int, bytes]],
    received_fds: list[int],
    streams: dict[int, tuple[int, bytes]],
    poll: select.poll,
) -> None:
    check(len(ancillary) == 1 and not streams, "invalid descriptor frame")
    level, kind, _ = ancillary[0]
    check(
        (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS),
        "invalid observation channel",
    )
    check(len(received_fds) == 3, "missing capture descriptors")
    streams.update({fd: (0, b"") for fd in received_fds[:2]})
    poll.register(received_fds[2], select.POLLIN)


def record_reaping(message: bytes, status: dict[str, Any], phase: str) -> str:
    if message == b"REAPED":
        check(phase == "BUILD_CAPTURED", "invalid build reaping sequence")
        status["reaped"] = True
        return "BUILD_REAPED"
    check(phase == "BUILD_REAPED", "final evidence without build reconciliation")
    status["final_reaped"] = True
    return "TERMINAL"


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


def _finish_eof(
    child: int,
    observed: dict[str, dict[str, dict[str, Any]]],
    status: dict[str, Any],
    deadline: float,
) -> int:
    if observed:
        status["observed_probes"] = observed
    return _wait_child_bounded(child, deadline)


def monitor(
    child: int,
    ipc: socket.socket,
    scenario: str,
    status: dict[str, Any],
    *,
    watchdog_seconds: float = 1280.0,
) -> int:
    step_signals = {"sigint": signal.SIGINT, "sigterm": signal.SIGTERM}
    progress = Progress()
    streams: dict[int, tuple[int, bytes]] = {}
    poll = select.poll()
    phase, by_cid, observed = "INIT", {}, {}
    with ExitStack() as stack:
        ipc.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        supervisor = os.pidfd_open(child)
        stack.callback(os.close, supervisor)
        watchdog = time.monotonic() + watchdog_seconds
        while True:
            if time.monotonic() > watchdog:
                raise Failure("controller deadline expired")
            if select.select([ipc], [], [], 0.025)[0]:
                msg, ancillary, flags, _ = ipc.recvmsg(
                    IPC_FRAME_LIMIT, socket.CMSG_SPACE(12) + socket.CMSG_SPACE(16)
                )
                fds, rights = _adopt_ancillary_fds(ancillary, stack)
                check(
                    not (flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)),
                    "truncated observer channel",
                )
                check(
                    msg == b"BUILD" or (not rights and not fds),
                    "unexpected observer descriptors",
                )
                if not msg:
                    check(not ancillary, "empty observer frame")
                    eof_end = min(watchdog, time.monotonic() + EOF_WAIT_SECONDS)
                    return _finish_eof(child, observed, status, eof_end)
                check(phase != "TERMINAL", "post-terminal observer frame")
                if msg == b"BUILD":
                    check(phase == "INIT", "duplicate build capture")
                    register_capture(rights, fds, streams, poll)
                    status["build_captured"], phase = True, "BUILD_CAPTURED"
                elif msg in {b"REAPED", b"FINAL_REAPED"}:
                    phase = record_reaping(msg, status, phase)
                elif msg == b"SETTLED":
                    check(
                        phase == "BUILD_REAPED"
                        and scenario == "post-settlement"
                        and not status.get("settled"),
                        "invalid settlement barrier",
                    )
                    status.update(
                        settled=True,
                        signal=signal.SIGTERM,
                        signalled_at=time.monotonic(),
                    )
                    signal.pidfd_send_signal(supervisor, signal.SIGTERM)
                    _send_ipc_bounded(ipc, b"CONTINUE")
                elif msg.startswith(b"{"):
                    check(phase == "BUILD_REAPED", "premature probe observation")
                    _record_probe_frame(msg, by_cid, observed)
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
    try:
        _wait_child_bounded(
            child, time.monotonic() + 5.0, "worker collection timed out"
        )
    except ChildProcessError:
        return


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
        "STAGE runtime_probe_verification",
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


def _finalize_worker(
    parent: socket.socket | None,
    child: int | None,
    report: IO[bytes] | None,
    rc: int | None,
) -> tuple[bytes, bool, list[str], BaseException | None]:
    raw, truncated, lines, error = b"", False, [], None

    def _safe(fn: Callable[[], None]) -> None:
        nonlocal error
        try:
            fn()
        except BaseException as exc:
            error = error or exc

    if parent is not None:
        _safe(parent.close)
    if child is not None:
        _safe(lambda: cancel_and_collect(child))
    if report is not None:
        try:
            report.seek(0)
            raw = report.read(REPORT_LIMIT + 1)
            truncated = len(raw) > REPORT_LIMIT
            lines = raw[:REPORT_LIMIT].decode("utf-8", errors="replace").splitlines()
            for line in sanitized_child_lines(lines):
                print(line, flush=True)
        except BaseException as exc:
            error = error or exc
        finally:
            _safe(report.close)
    if rc is not None:
        _safe(lambda: print(f"LIVE_WORKER_EXIT {rc}", flush=True))
    _safe(lambda: print("LIVE_STAGE final_snapshot", flush=True))
    return raw, truncated, lines, error


def _parse_success_report(raw: bytes, truncated: bool) -> dict[str, Any]:
    check(not truncated and bool(raw), "invalid or empty worker report")
    try:
        report_lines = raw.decode("utf-8").splitlines()
        check(bool(report_lines), "empty worker report")
        data = json.loads(
            report_lines[-1], object_pairs_hook=_no_dups, parse_constant=int
        )
    except UnicodeDecodeError, ValueError:
        raise Failure("malformed worker report") from None
    check(isinstance(data, dict), "malformed worker report JSON")
    return data


def _extract_expected_context(
    temp: Path,
) -> tuple[dict[str, int], dict[str, dict[str, dict[str, Any]]]]:
    root = temp / "expected-context"
    root.mkdir()
    with build.Supervisor() as runner:
        ctx, _, _ = build.extract(
            runner, Path(__file__).resolve().parents[4], root, build.environment(root)
        )
    py_ver = (ctx / ".python-version").read_text(encoding="utf-8").strip()
    check(bool(re.fullmatch(r"3\.\d+\.\d+", py_ver)), "invalid python version")
    dists = build.expected_distributions(ctx)
    locks = {svc: len(pkgs) for svc, pkgs in dists.items()}
    return locks, probe_contracts.build_probe_specs(ctx, dists)


def _check_dict_keys(obj: object, keys: set[str], msg: str) -> dict[str, Any]:
    check(isinstance(obj, dict) and set(obj) == keys, msg)
    assert isinstance(obj, dict)
    return obj


def _verify_probe_entry(
    image_id: str, obs: object, rep: object, base_spec: dict[str, Any]
) -> tuple[str, str, dict[str, Any]]:
    probe = str(base_spec["probe"])
    check(
        isinstance(obs, dict)
        and isinstance(rep, dict)
        and obs.get("completed") is True
        and obs.get("image_id") == image_id
        and obs.get("command_sha256") == PROBE_COMMAND_HASHES[probe]
        and obs.get("nonce") == rep.get("nonce")
        and _is_match(obs.get("nonce"), NONCE_RE),
        "mismatched runtime probe binding",
    )
    assert isinstance(obs, dict) and isinstance(rep, dict)
    cid, nonce, tag = obs["cid"], obs["nonce"], probe.upper()
    begin, end = f"__PROBE_{tag}_BEGIN_{nonce}__", f"__PROBE_{tag}_END_{nonce}__"
    expected = {**base_spec, "nonce": nonce, "begin_marker": begin, "end_marker": end}
    canon = _canon(expected)
    check(
        _sha(canon) == obs.get("stdin_sha256") and len(canon) == obs.get("stdin_bytes"),
        "submitted probe stdin mismatch",
    )
    framed = f"{begin}\n{_canon(rep).decode('utf-8')}\n{end}\n".encode()
    parsed = probe_contracts.parse_probe_output(framed, expected)
    check(parsed["python_version"] == base_spec["python_version"], "python mismatch")
    return cid, nonce, parsed


def _validate_runtime_probes(
    data: dict[str, Any],
    ids: dict[str, str],
    observed: object,
    expected_specs: dict[str, dict[str, dict[str, Any]]],
) -> dict[str, dict[str, dict[str, Any]]]:
    check(data.get("runtime_probes_verified") is True, "runtime probes unverified")
    rp = _check_dict_keys(data.get("runtime_probes"), set(SERVICES), "missing probes")
    obs_all = _check_dict_keys(observed, set(SERVICES), "missing observed probes")
    validated: dict[str, dict[str, dict[str, Any]]] = {}
    seen_cids: set[str] = set()
    seen_nonces: set[str] = set()
    for svc in SERVICES:
        svc_rp = _check_dict_keys(rp[svc], {"venv", "base"}, "missing service probes")
        svc_obs = _check_dict_keys(obs_all[svc], {"venv", "base"}, "missing observed")
        validated[svc] = {}
        for probe in ("venv", "base"):
            cid, nonce, parsed = _verify_probe_entry(
                ids[svc], svc_obs[probe], svc_rp[probe], expected_specs[svc][probe]
            )
            check(cid not in seen_cids and nonce not in seen_nonces, "duplicate probe")
            seen_cids.add(cid)
            seen_nonces.add(nonce)
            validated[svc][probe] = parsed
        probe_contracts.validate_service_pair(
            svc, validated[svc]["venv"], validated[svc]["base"]
        )
    check(len(seen_cids) == len(SERVICES) * 2 == len(seen_nonces), "incomplete probes")
    return validated


def _exec_worker_child(
    args: argparse.Namespace,
    parent: socket.socket,
    worker: socket.socket,
    report: IO[bytes],
) -> None:
    code = 1
    try:
        try:
            parent.close()
            code = instrumented(args, worker, report)
        except BaseException:
            code = 1
        try:
            sys.stdout.flush()
            sys.stderr.flush()
            worker.close()
        except BaseException:
            code = 1
    finally:
        os._exit(code)


def verify(args: argparse.Namespace, temp: Path) -> dict[str, Any]:
    print("LIVE_STAGE baseline_snapshot", flush=True)
    build.endpoint(args.docker_host)
    before = snapshot(args.docker_host, temp)
    status: dict[str, Any] = {
        "scenario": args.scenario,
        "environment": args.disposable_environment,
    }
    rc: int | None = None
    end: float | None = None
    after: str | None = None
    primary_err: BaseException | None = None
    snap_err: BaseException | None = None
    parent: socket.socket | None = None
    child: int | None = None
    report: IO[bytes] | None = None
    try:
        report = (temp / "status").open("x+b")
        parent, worker = socket.socketpair(type=socket.SOCK_SEQPACKET)
        child = os.fork()
        if child == 0:
            _exec_worker_child(args, parent, worker, report)
        worker.close()
        print("LIVE_STAGE worker_monitor", flush=True)
        rc = monitor(child, parent, args.scenario, status)
        end = time.monotonic()
    except BaseException as exc:
        primary_err = exc
    finally:
        raw_report, report_truncated, lines, collect_err = _finalize_worker(
            parent, child, report, rc
        )
        try:
            after = snapshot(args.docker_host, temp)
            status.update(exit_status=rc, baseline_restored=before == after)
        except BaseException as exc:
            snap_err = exc
    err = primary_err or snap_err or collect_err
    if err is not None:
        raise err
    check(
        status.get("build_captured") is True
        and status.get("reaped") is True
        and status.get("final_reaped") is True,
        "no conclusive process reconciliation",
    )
    if args.scenario == "success":
        check(rc == 0 and before == after, "successful construction not verified")
        data = _parse_success_report(raw_report, report_truncated)
        ids = data.get("constructed")
        check(isinstance(ids, dict), "invalid construction evidence")
        assert isinstance(ids, dict)
        expected_locks, exp_specs = _extract_expected_context(temp)
        expected_one_offs = {
            "marketplace-migrate": ids.get("marketplace"),
            "marketplace-seed": ids.get("marketplace"),
            "notification-migrate": ids.get("notification"),
        }
        check(
            set(ids) == set(SERVICES)
            and len(set(ids.values())) == 3
            and all(_is_match(v, SHA256_RE) for v in ids.values())
            and data.get("reconciled") is True
            and data.get("one_offs") == expected_one_offs
            and isinstance(data.get("lock_counts"), dict)
            and all(type(v) is int for v in data["lock_counts"].values())
            and data.get("lock_counts") == expected_locks,
            "invalid construction evidence",
        )
        validated = _validate_runtime_probes(
            data, ids, status.get("observed_probes"), exp_specs
        )
        status.update(
            images=ids,
            one_offs=data["one_offs"],
            lock_counts=data["lock_counts"],
            runtime_probes=validated,
            runtime_probes_verified=True,
        )
    else:
        assert end is not None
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
