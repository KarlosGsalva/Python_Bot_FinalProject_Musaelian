"""Exact container ownership, unstarted one-off verification, and safe cleanup."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from inputs import ONE_OFF_OWNERS, require
from inventory import Command, Resource, Snapshot
from processes import Failure, Supervisor

CONTAINER_ID = re.compile(r"[a-f0-9]{64}")
NOT_FOUND = "command failed (status 1)"
UNSTARTED_AT = "0001-01-01T00:00:00Z"
INSPECT_FIELDS = (
    "ID Name Image Config.Labels Config.User Config.Healthcheck "
    "HostConfig.ReadonlyRootfs HostConfig.NetworkMode HostConfig.Privileged "
    "HostConfig.Binds HostConfig.Mounts HostConfig.Tmpfs HostConfig.PortBindings "
    "Mounts NetworkSettings.Networks "
    "State.Status State.Running State.Pid State.StartedAt"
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


@dataclass(frozen=True)
class ContainerInfo:
    key: str
    name: str
    image: str
    labels: tuple[tuple[str, str], ...]
    has_mounts: bool
    unstarted: bool
    isolated: bool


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
    binds, host_m, tmpfs, ports, mounts, nets, status, running, pid, started = v[9:]
    if not (isinstance(key, str) and CONTAINER_ID.fullmatch(key)):
        raise Failure("invalid container id")
    if not (isinstance(name, str) and name.startswith("/")):
        raise Failure("invalid container name")
    if not (isinstance(image, str) and image):
        raise Failure("invalid container image")
    require(
        all(isinstance(x, str) for x in (user, net_mode, status, started))
        and all(isinstance(x, bool) for x in (ro, priv, running))
        and type(pid) is int,
        "invalid container metadata",
    )
    raw_nets = {} if nets is None else nets
    if not isinstance(raw_nets, dict) or not all(isinstance(k, str) for k in raw_nets):
        raise Failure("invalid container networks")
    has_mounts = _nonempty_mounts((binds, host_m, tmpfs, ports, mounts))
    unstarted = (
        status == "created" and not running and pid == 0 and started == UNSTARTED_AT
    )
    isolated = (
        user == "10001:10001"
        and ro is True
        and net_mode == "none"
        and priv is False
        and isinstance(hc, dict)
        and hc.get("Test") == ["NONE"]
        and frozenset(raw_nets) == frozenset({"none"})
        and not has_mounts
    )
    return ContainerInfo(
        key, name, image, _parse_labels(labels), has_mounts, unstarted, isolated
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


class ContainerTracker:
    def __init__(
        self, runner: Supervisor, cmd: Command, run: str, baseline: Snapshot
    ) -> None:
        self.runner, self.cmd, self.run, self.baseline = runner, cmd, run, baseline
        self.expected: dict[str, ContainerSpec] = {}
        self.attempted: set[str] = set()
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

    def _create_one_off(self, spec: ContainerSpec, ref: str) -> str:
        flags = (
            "container create --pull never --read-only --network none --no-healthcheck"
        )
        labels = (
            f"org.marketplace.ci.run={self.run}",
            f"org.marketplace.ci.service={spec.service}",
            f"org.marketplace.ci.probe={spec.probe}",
            f"org.marketplace.ci.target={spec.target}",
        )
        args = [*flags.split(), "--name", spec.name]
        for label in labels:
            args.extend(["--label", label])
        cid = self.cmd([*args, ref]).decode("utf-8").strip()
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

    def _try_remove(self, cid: str, spec: ContainerSpec) -> bool:
        try:
            self._remove_verified_unstarted(cid, spec)
        except Failure, OSError, ValueError, TypeError, KeyError:
            self._guard()
            return False
        return True

    def _lost_candidates(self, name: str, current: Snapshot) -> set[str] | None:
        found = {
            k
            for (kind, k), rec in current.items()
            if kind == "container"
            and (kind, k) not in self.baseline
            and ("/" + name) in rec.names
        }
        try:
            found.add(inspect_container(self.cmd, name).key)
        except Failure as error:
            if str(error) != NOT_FOUND:
                self._guard()
                return None
        return found

    def _discover_lost_output(self, current: Snapshot) -> bool:
        complete, bound = not self.conflicted, set(self.known_ids.values())
        for name in sorted(self.attempted - self.known_ids.keys() - self.conflicted):
            spec = self.expected.get("/" + name)
            found = None if spec is None else self._lost_candidates(name, current)
            if spec is None or found is None or len(found) > 1:
                complete = False
            elif found:
                cid = next(iter(found))
                ok = ("container", cid) not in self.baseline and cid not in bound
                complete = (ok and self._try_remove(cid, spec)) and complete
        return complete

    def _reconcile_current(self, current: Snapshot) -> tuple[bool, set[str]]:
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
                    complete = self._try_remove(cid, spec) and complete
        return complete, handled

    def _reconcile_known(self, handled: set[str]) -> bool:
        complete = True
        for name, cid in sorted(self.known_ids.items()):
            if cid in handled or cid in self.removed_ids:
                continue
            try:
                inspect_container(self.cmd, cid)
            except Failure as error:
                if str(error) != NOT_FOUND:
                    self._guard()
                    complete = False
                continue
            complete = self._try_remove(cid, self.expected["/" + name]) and complete
        return complete

    def reconcile(self, current: Snapshot) -> bool:
        self._guard()
        ok_current, handled = self._reconcile_current(current)
        ok_known = self._reconcile_known(handled)
        ok_lost = self._discover_lost_output(current)
        return ok_current and ok_known and ok_lost
