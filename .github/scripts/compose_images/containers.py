"""Exact container ownership, unstarted one-off verification, and safe cleanup."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

import processes
from inputs import ONE_OFF_OWNERS, SERVICES, require
from inventory import Command, Resource, Snapshot, bounded_command
from processes import Failure, Supervisor

CONTAINER_ID = re.compile(r"[a-f0-9]{64}")
NOT_FOUND = "command failed (status 1)"
UNSTARTED_AT = "0001-01-01T00:00:00Z"
PROBE_SECURITY_OPTS = frozenset({("no-new-privileges:true",), ("no-new-privileges",)})
INSPECT_FIELDS = (
    "ID Name Image Config.Labels Config.User Config.Healthcheck "
    "HostConfig.ReadonlyRootfs HostConfig.NetworkMode HostConfig.Privileged "
    "HostConfig.Binds HostConfig.Mounts HostConfig.Tmpfs HostConfig.PortBindings "
    "Mounts NetworkSettings.Networks "
    "State.Status State.Running State.Pid State.StartedAt "
    "Config.OpenStdin Config.StdinOnce Config.Tty Config.Entrypoint Config.Cmd "
    "HostConfig.CapDrop HostConfig.SecurityOpt "
    "State.FinishedAt State.ExitCode State.OOMKilled"
).split()
INSPECT_TEMPLATE = "[" + ",".join(f"{{{{json .{f}}}}}" for f in INSPECT_FIELDS) + "]"


@dataclass(frozen=True)
class ContainerSpec:
    name: str
    service: str
    probe: str
    target: str
    image_id: str
    labels: tuple[tuple[str, str], ...]
    entrypoint: tuple[str, ...] = ()
    cmd: tuple[str, ...] = ()


@dataclass(frozen=True)
class ContainerInfo:
    key: str
    name: str
    image: str
    labels: tuple[tuple[str, str], ...]
    has_mounts: bool
    unstarted: bool
    isolated: bool
    entrypoint: tuple[str, ...] = ()
    cmd: tuple[str, ...] = ()
    probe_hardened: bool = False
    running_probe: bool = False
    exited_stopped: bool = False
    exited_cleanly: bool = False


def _str_tuple(value: object, message: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise Failure(message)
    return tuple(value)


def _lifecycle_flags(
    status: str,
    running: bool,
    pid: int,
    started: str,
    finished: str,
    exit_code: int,
    oom_killed: bool,
) -> tuple[bool, bool, bool, bool]:
    unstarted = (
        status == "created"
        and not running
        and pid == 0
        and started == UNSTARTED_AT
        and finished == UNSTARTED_AT
        and exit_code == 0
        and not oom_killed
    )
    running_probe = (
        status == "running"
        and running
        and pid > 0
        and bool(started)
        and started != UNSTARTED_AT
        and finished == UNSTARTED_AT
        and exit_code == 0
        and not oom_killed
    )
    exited_stopped = (
        status == "exited"
        and not running
        and pid == 0
        and bool(started)
        and started != UNSTARTED_AT
        and bool(finished)
        and finished != UNSTARTED_AT
    )
    clean = exited_stopped and exit_code == 0 and not oom_killed
    return unstarted, running_probe, exited_stopped, clean


def _parse_labels(value: object) -> tuple[tuple[str, str], ...]:
    raw = {} if value is None else value
    if not isinstance(raw, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw.items()
    ):
        raise Failure("invalid container labels")
    return tuple(sorted(raw.items()))


def _nonempty_mounts(items: tuple[object, ...]) -> bool:
    binds, host_m, tmpfs, ports, mounts = items
    require(
        all(x is None or isinstance(x, list) for x in (binds, host_m, mounts))
        and all(x is None or isinstance(x, dict) for x in (tmpfs, ports)),
        "invalid container mounts",
    )
    return any(bool(entry) for entry in items)


def parse_container_info(raw: bytes) -> ContainerInfo:
    try:
        v = json.loads(raw)
    except ValueError, UnicodeError:
        raise Failure("invalid container inspection") from None
    require(isinstance(v, list) and len(v) == len(INSPECT_FIELDS), "invalid inspect")
    key, name, image, labels, user, hc, ro, net_mode, priv = v[:9]
    binds, host_m, tmpfs, ports, mounts, nets, status, running, pid, started = v[9:19]
    (
        open_stdin,
        stdin_once,
        tty,
        ep,
        c_cmd,
        cap_drop,
        sec_opt,
        finished,
        exit_code,
        oom,
    ) = v[19:]
    if not (isinstance(key, str) and CONTAINER_ID.fullmatch(key)):
        raise Failure("invalid container id")
    if not (isinstance(name, str) and name.startswith("/")):
        raise Failure("invalid container name")
    if not (isinstance(image, str) and image):
        raise Failure("invalid container image")
    require(
        all(isinstance(x, str) for x in (user, net_mode, status, started, finished))
        and all(
            isinstance(x, bool)
            for x in (ro, priv, running, open_stdin, stdin_once, tty, oom)
        )
        and type(pid) is int
        and type(exit_code) is int,
        "invalid container metadata",
    )
    raw_nets = {} if nets is None else nets
    if not isinstance(raw_nets, dict) or not all(isinstance(k, str) for k in raw_nets):
        raise Failure("invalid container networks")
    has_mounts = _nonempty_mounts((binds, host_m, tmpfs, ports, mounts))
    entrypoint = _str_tuple(ep, "invalid container entrypoint")
    cmd_tuple = _str_tuple(c_cmd, "invalid container cmd")
    cap_drop_t = _str_tuple(cap_drop, "invalid container cap drop")
    sec_opt_t = _str_tuple(sec_opt, "invalid container security opt")
    isolated = (
        user == "10001:10001"
        and ro is True
        and net_mode == "none"
        and priv is False
        and tty is False
        and isinstance(hc, dict)
        and hc.get("Test") == ["NONE"]
        and frozenset(raw_nets) == frozenset({"none"})
        and not has_mounts
    )
    probe_hardened = (
        isolated
        and open_stdin is True
        and stdin_once is True
        and cap_drop_t == ("ALL",)
        and sec_opt_t in PROBE_SECURITY_OPTS
    )
    unstarted, running_probe, exited_stopped, exited_cleanly = _lifecycle_flags(
        status, running, pid, started, finished, exit_code, oom
    )
    return ContainerInfo(
        key,
        name,
        image,
        _parse_labels(labels),
        has_mounts,
        unstarted,
        isolated,
        entrypoint,
        cmd_tuple,
        probe_hardened,
        running_probe,
        exited_stopped,
        exited_cleanly,
    )


def inspect_container(cmd: Command, ref: str) -> ContainerInfo:
    args = ["container", "inspect", "--format", INSPECT_TEMPLATE, ref]
    variant = "canonical"
    try:
        try:
            raw = cmd(args)
        except Failure as error:
            if str(error) != NOT_FOUND:
                raise
            variant = "legacy"
            args[3] = INSPECT_TEMPLATE.replace("{{json .ID}}", "{{json .Id}}")
            raw = cmd(args)
    except Failure, OSError:
        print(f"CONTAINER_INSPECT_FAILURE {variant}")
        raise
    return parse_container_info(raw)


def _matches(info: ContainerInfo, spec: ContainerSpec) -> bool:
    return (
        info.name == "/" + spec.name
        and info.image == spec.image_id
        and info.labels == spec.labels
        and not info.has_mounts
    )


def _matches_probe(info: ContainerInfo, spec: ContainerSpec) -> bool:
    return (
        _matches(info, spec)
        and info.probe_hardened
        and info.entrypoint == spec.entrypoint
        and info.cmd == spec.cmd
    )


class ContainerTracker:
    def __init__(
        self, runner: Supervisor, cmd: Command, run: str, baseline: Snapshot
    ) -> None:
        self.runner, self.cmd, self.run, self.baseline = runner, cmd, run, baseline
        self.expected: dict[str, ContainerSpec] = {}
        self.attempted: set[str] = set()
        self.started_attempted: set[str] = set()
        self.conflicted: set[str] = set()
        self.known_ids: dict[str, str] = {}
        self.removed_ids: set[str] = set()
        self.settlement = "NOT_STARTED"

    def _guard(self) -> None:
        require(self.runner.reap_state == "IDLE", "unsafe cleanup state")
        self.runner.check()

    def register_one_offs(self, built: dict[str, Resource]) -> dict[str, ContainerSpec]:
        specs: dict[str, ContainerSpec] = {}
        for target, owner in ONE_OFF_OWNERS.items():
            rec = built[owner]
            name = f"{self.run}-oneoff-{target}"
            labels = {
                **dict(rec.labels),
                "org.marketplace.ci.run": self.run,
                "org.marketplace.ci.service": owner,
                "org.marketplace.ci.probe": "one-off",
                "org.marketplace.ci.target": target,
            }
            spec = ContainerSpec(
                name, owner, "one-off", target, rec.key, tuple(sorted(labels.items()))
            )
            self.expected["/" + name] = specs[target] = spec
        return specs

    def register_probes(
        self,
        built: dict[str, Resource],
        probe_commands: dict[str, tuple[str, list[str]]],
    ) -> dict[tuple[str, str], ContainerSpec]:
        specs: dict[tuple[str, str], ContainerSpec] = {}
        for service in SERVICES:
            rec = built[service]
            for probe in ("venv", "base"):
                ep, probe_cmd = probe_commands[probe]
                name = f"{self.run}-{probe}-{service}"
                require("/" + name not in self.expected, "duplicate probe name")
                target = f"{service}-{probe}"
                labels = {
                    **dict(rec.labels),
                    "org.marketplace.ci.run": self.run,
                    "org.marketplace.ci.service": service,
                    "org.marketplace.ci.probe": probe,
                    "org.marketplace.ci.target": target,
                }
                spec = ContainerSpec(
                    name,
                    service,
                    probe,
                    target,
                    rec.key,
                    tuple(sorted(labels.items())),
                    (ep,),
                    tuple(probe_cmd),
                )
                self.expected["/" + name] = specs[service, probe] = spec
        return specs

    def _label_args(self, spec: ContainerSpec) -> list[str]:
        return [
            "--name",
            spec.name,
            "--label",
            f"org.marketplace.ci.run={self.run}",
            "--label",
            f"org.marketplace.ci.service={spec.service}",
            "--label",
            f"org.marketplace.ci.probe={spec.probe}",
            "--label",
            f"org.marketplace.ci.target={spec.target}",
        ]

    def _remove_verified_unstarted(self, cid: str, spec: ContainerSpec) -> None:
        self._guard()
        require(("container", cid) not in self.baseline, "baseline container rejected")
        info = inspect_container(self.cmd, cid)
        require(
            info.key == cid and _matches(info, spec) and info.unstarted,
            "container state changed before removal",
        )
        self._guard()
        self.cmd(["container", "rm", cid])
        self.removed_ids.add(cid)

    def _remove_verified_exited_inline(self, cid: str, spec: ContainerSpec) -> None:
        self._guard()
        require(("container", cid) not in self.baseline, "baseline container rejected")
        info = inspect_container(self.cmd, cid)
        require(
            info.key == cid and _matches_probe(info, spec) and info.exited_cleanly,
            "container state changed before removal",
        )
        self._guard()
        self.cmd(["container", "rm", cid])
        self.removed_ids.add(cid)

    def _create_container(self, spec: ContainerSpec, args: list[str]) -> str:
        cid = self.cmd(args).decode("utf-8").strip()
        require(self.runner.reap_state == "IDLE", "reconciliation incomplete")
        require(bool(CONTAINER_ID.fullmatch(cid)), "invalid container id")
        if ("container", cid) in self.baseline:
            self.conflicted.add(spec.name)
            raise Failure("baseline container collision")
        if cid in self.known_ids.values() or spec.name in self.known_ids:
            self.conflicted.add(spec.name)
            raise Failure("duplicate container id")
        self.known_ids[spec.name] = cid
        return cid

    def _create_one_off(self, spec: ContainerSpec, ref: str) -> str:
        flags = (
            "container create --pull never --read-only --network none --no-healthcheck"
        )
        return self._create_container(
            spec, [*flags.split(), *self._label_args(spec), ref]
        )

    def verify_one_offs(
        self, built: dict[str, Resource], one_off_refs: dict[str, str]
    ) -> dict[str, str]:
        specs = self.register_one_offs(built)
        verified: dict[str, str] = {}
        for target, spec in specs.items():
            require(target in one_off_refs, "missing one-off image reference")
            self.attempted.add(spec.name)
            self.settlement = "IN_FLIGHT"
            try:
                cid = self._create_one_off(spec, one_off_refs[target])
                info = inspect_container(self.cmd, cid)
                require(
                    info.key == cid
                    and _matches(info, spec)
                    and info.unstarted
                    and info.isolated,
                    "one-off container verification failed",
                )
                self._remove_verified_unstarted(cid, spec)
            except BaseException:
                self.settlement = "UNKNOWN"
                raise
            self.settlement = "SETTLED"
            verified[target] = spec.image_id
        return verified

    def run_probe(
        self, spec: ContainerSpec, *, stdin_data: bytes, timeout: float = 60.0
    ) -> bytes:
        require(
            spec.probe in {"venv", "base"}
            and bool(stdin_data)
            and len(spec.entrypoint) == 1
            and self.expected.get("/" + spec.name) == spec,
            "unregistered or mismatched probe spec",
        )
        flags = (
            "container create --pull never --interactive --read-only --network none "
            "--no-healthcheck --cap-drop ALL --security-opt no-new-privileges:true"
        )
        args = [
            *flags.split(),
            *self._label_args(spec),
            "--entrypoint",
            spec.entrypoint[0],
            spec.image_id,
            *spec.cmd,
        ]
        self.attempted.add(spec.name)
        self.settlement = "IN_FLIGHT"
        try:
            cid = self._create_container(spec, args)
            pre = inspect_container(self.cmd, cid)
            require(
                pre.key == cid and _matches_probe(pre, spec) and pre.unstarted,
                "probe container verification failed",
            )
            self.started_attempted.add(spec.name)
            raw = self.cmd(
                ["container", "start", "--attach", "--interactive", cid],
                data=stdin_data,
                timeout=timeout,
            )
            post = inspect_container(self.cmd, cid)
            require(
                post.key == cid and _matches_probe(post, spec) and post.exited_cleanly,
                "probe post-exit verification failed",
            )
            self._remove_verified_exited_inline(cid, spec)
        except BaseException:
            self.settlement = "UNKNOWN"
            raise
        self.settlement = "SETTLED"
        return raw

    def _stop_probe(self, cid: str, spec: ContainerSpec) -> None:
        stop_deadline = processes.time.monotonic() + 3.0
        stop_cmd = bounded_command(
            self.cmd, self.runner, cap=2.0, deadline=stop_deadline
        )
        try:
            stop_cmd(["container", "kill", cid], timeout=2.0)
        except Failure as error:
            if str(error) != NOT_FOUND:
                raise
            self._guard()
        while True:
            info = inspect_container(stop_cmd, cid)
            require(
                info.key == cid and _matches_probe(info, spec),
                "container state changed during stop",
            )
            if info.exited_stopped:
                return
            require(info.running_probe, "contradictory container state during stop")
            left = (
                min(self.runner.end - 3.0, self.runner.cancel_end - 2.3, stop_deadline)
                - processes.time.monotonic()
            )
            require(left > 0, "container did not stop before removal")
            processes.time.sleep(min(0.05, left))

    def _remove_for_recovery(
        self,
        rec_cmd: Command,
        cid: str,
        spec: ContainerSpec,
        *,
        observed: ContainerInfo | None = None,
    ) -> None:
        self._guard()
        require(("container", cid) not in self.baseline, "baseline container rejected")
        require(
            self.expected.get("/" + spec.name) == spec
            and spec.name not in self.conflicted,
            "unowned container rejected",
        )
        info = inspect_container(rec_cmd, cid) if observed is None else observed
        require(info.key == cid, "container id mismatch before removal")
        if spec.probe == "one-off":
            require(
                _matches(info, spec) and info.unstarted,
                "container state changed before removal",
            )
        elif info.unstarted and _matches(info, spec):
            pass
        else:
            owned_started = (
                spec.probe in {"venv", "base"}
                and spec.name in self.started_attempted
                and self.known_ids.get(spec.name) == cid
                and _matches_probe(info, spec)
            )
            require(owned_started, "unowned or unstarted probe rejected")
            if info.running_probe:
                self._stop_probe(cid, spec)
            else:
                require(info.exited_stopped, "contradictory container state")
        self._guard()
        rec_cmd(["container", "rm", cid])
        self.removed_ids.add(cid)

    def _try_remove(
        self,
        rec_cmd: Command,
        cid: str,
        spec: ContainerSpec,
        *,
        observed: ContainerInfo | None = None,
    ) -> bool:
        try:
            self._remove_for_recovery(rec_cmd, cid, spec, observed=observed)
        except Failure, OSError, ValueError, TypeError, KeyError:
            self._guard()
            return False
        return True

    def _lost_candidates(
        self, rec_cmd: Command, name: str, current: Snapshot
    ) -> set[str] | None:
        found = {
            k
            for (kind, k), rec in current.items()
            if kind == "container"
            and (kind, k) not in self.baseline
            and ("/" + name) in rec.names
        }
        try:
            found.add(inspect_container(rec_cmd, name).key)
        except Failure as error:
            if str(error) != NOT_FOUND:
                self._guard()
                return None
        return found

    def _discover_lost_output(self, rec_cmd: Command, current: Snapshot) -> bool:
        complete, bound = not self.conflicted, set(self.known_ids.values())
        for name in sorted(self.attempted - self.known_ids.keys() - self.conflicted):
            spec = self.expected.get("/" + name)
            found = (
                None if spec is None else self._lost_candidates(rec_cmd, name, current)
            )
            if spec is None or found is None or len(found) > 1:
                complete = False
            elif found:
                cid = next(iter(found))
                ok = ("container", cid) not in self.baseline and cid not in bound
                complete = (ok and self._try_remove(rec_cmd, cid, spec)) and complete
        return complete

    def _reconcile_current(
        self, rec_cmd: Command, current: Snapshot
    ) -> tuple[bool, set[str]]:
        complete, handled = True, set()
        for (kind, cid), rec in current.items():
            if kind != "container" or (kind, cid) in self.baseline:
                continue
            names = [n for n in rec.names if n in self.expected]
            if (
                len(rec.names) != 1
                or len(names) != 1
                or self.expected[names[0]].name not in self.attempted
                or self.expected[names[0]].name in self.conflicted
            ):
                complete = False
                continue
            spec = self.expected[names[0]]
            if spec.name in self.known_ids:
                if self.known_ids[spec.name] != cid:
                    complete = False
                else:
                    handled.add(cid)
                    complete = self._try_remove(rec_cmd, cid, spec) and complete
        return complete, handled

    def _reconcile_known(self, rec_cmd: Command, handled: set[str]) -> bool:
        complete = True
        for name, cid in sorted(self.known_ids.items()):
            if cid in handled or cid in self.removed_ids:
                continue
            try:
                info = inspect_container(rec_cmd, cid)
            except Failure as error:
                if str(error) != NOT_FOUND:
                    self._guard()
                    complete = False
                continue
            complete = (
                self._try_remove(rec_cmd, cid, self.expected["/" + name], observed=info)
                and complete
            )
        return complete

    def reconcile(self, current: Snapshot) -> bool:
        self._guard()
        rec_cmd = bounded_command(self.cmd, self.runner, cap=2.0)
        ok_current, handled = self._reconcile_current(rec_cmd, current)
        ok_known = self._reconcile_known(rec_cmd, handled)
        ok_lost = self._discover_lost_output(rec_cmd, current)
        return ok_current and ok_known and ok_lost
