"""Inspect a disposable engine and identify resources without exposing their contents."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Protocol

import processes
from inputs import SERVICES, Failure, ownership, require
from processes import Supervisor


class Command(Protocol):
    def __call__(
        self, args: list[str], *, data: bytes = b"", timeout: float = 10
    ) -> bytes: ...


def bounded_command(
    cmd: Command,
    runner: Supervisor,
    *,
    cap: float = 10.0,
    deadline: float | None = None,
) -> Command:
    def run(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        require(runner.reap_state == "IDLE", "unsafe cleanup state")
        runner.check()
        limit = min(runner.end - 3.0, runner.cancel_end - 2.3)
        if deadline is not None:
            limit = min(limit, deadline)
        left = limit - processes.time.monotonic()
        require(left > 0, "cleanup deadline expired")
        return cmd(args, data=data, timeout=min(timeout, cap, left))

    return run


FIELDS = {
    "container": ("ID", "Name", "Config.Labels"),
    "image": ("ID", "RepoTags", "RepoDigests", "Config.Labels"),
    "network": ("ID", "Name", "Labels"),
    "volume": ("Name", "Name", "Labels"),
}
PATTERNS = {
    "image": r"sha256:[a-f0-9]{64}",
    "volume": r"[a-zA-Z0-9][a-zA-Z0-9_.-]*",
    "container": r"[a-f0-9]{64}",
    "network": r"[a-f0-9]{64}",
}


@dataclass(frozen=True)
class Resource:
    key: str
    names: frozenset[str]
    digests: frozenset[str]
    labels: tuple[tuple[str, str], ...]

    def labelled(self, run: str, service: str) -> bool:
        return all(
            dict(self.labels).get(k) == v for k, v in ownership(run, service).items()
        )


Snapshot = dict[tuple[str, str], Resource]


def strings(value: object) -> frozenset[str]:
    if value is None:
        return frozenset()
    require(isinstance(value, list), "invalid reference inventory")
    assert isinstance(value, list)
    require(all(isinstance(x, str) and x for x in value), "invalid reference")
    require(len(value) == len(set(value)), "repeated reference")
    return frozenset(value)


def inventory_command(cmd: Command, args: list[str], operation: str) -> bytes:
    """Fail with a fixed kind/operation label; never disclose a resource reference."""
    try:
        return cmd(args)
    except Failure, OSError:
        print(f"INVENTORY_FAILURE {args[0]} {operation}")
        raise


def inspect(cmd: Command, kind: str, ref: str) -> Resource:
    template = "[" + ",".join("{{json ." + field + "}}" for field in FIELDS[kind]) + "]"
    args = [kind, "inspect", "--format", template, ref]
    variant = "canonical"
    try:
        try:
            raw = cmd(args)
        except Failure as error:
            # Docker versions differ in the inspect identity field alias.
            # Only a child command's status-1 result permits one read-only
            # alternative; cancellation/reaping/timeout errors never do.
            if kind == "volume" or str(error) != "command failed (status 1)":
                raise
            variant = "legacy"
            args[3] = template.replace("{{json .ID}}", "{{json .Id}}")
            raw = cmd(args)
    except Failure, OSError:
        print(f"INVENTORY_FAILURE {kind} inspect identity {variant}")
        raise
    try:
        return parse_inspection(kind, raw)
    except Failure, ValueError, UnicodeError, TypeError:
        print(f"INVENTORY_FAILURE {kind} inspect response")
        raise Failure("invalid inspection record") from None


def parse_inspection(kind: str, raw: bytes) -> Resource:
    values = json.loads(raw)
    require(
        isinstance(values, list) and len(values) == len(FIELDS[kind]),
        "invalid inspection record",
    )
    key, *names, labels = values
    require(
        isinstance(key, str) and bool(re.fullmatch(PATTERNS[kind], key)),
        "invalid resource id",
    )
    labels = {} if labels is None else labels
    require(
        isinstance(labels, dict) and all(isinstance(v, str) for v in labels.values()),
        "invalid labels",
    )
    if kind == "image":
        refs, digests = map(strings, names)
    else:
        require(isinstance(names[0], str) and bool(names[0]), "invalid resource name")
        refs, digests = frozenset(names), frozenset()
    return Resource(key, refs, digests, tuple(sorted(labels.items())))


def inventory(cmd: Command) -> Snapshot:
    result: Snapshot = {}
    for kind in FIELDS:
        args = [kind, "ls", "--quiet"]
        if kind != "volume":
            args.append("--no-trunc")
        if kind in {"image", "container"}:
            args.append("--all")
        raw = inventory_command(cmd, args, "list")
        try:
            keys = sorted(set(raw.decode().splitlines()))
            require(
                all(re.fullmatch(PATTERNS[kind], key) for key in keys),
                "invalid inventory identity",
            )
        except Failure, UnicodeError:
            print(f"INVENTORY_FAILURE {kind} list response")
            raise Failure("invalid inventory identity") from None
        for key in keys:
            rec = inspect(cmd, kind, key)
            if rec.key != key:
                print(f"INVENTORY_FAILURE {kind} inspect identity-mismatch")
                raise Failure("inventory identity changed")
            result[kind, key] = rec
    return result


def tagged(run: str, service: str) -> str:
    return f"{run}-{service}:local"


def tag_aliases(tag: str) -> frozenset[str]:
    return frozenset({tag, "docker.io/library/" + tag})


def owned_references(rec: Resource, tag: str) -> bool:
    aliases = tag_aliases(tag)
    repositories = {alias.removesuffix(":local") for alias in aliases}
    valid_tags = rec.names <= aliases
    valid_digests = all(
        ref.partition("@")[0] in repositories
        and bool(re.fullmatch(r"sha256:[a-f0-9]{64}", ref.partition("@")[2]))
        for ref in rec.digests
    )
    print(
        f"IMAGE_REFERENCES tags={len(rec.names)} digests={len(rec.digests)} "
        f"canonical={int('docker.io/library/' + tag in rec.names)} "
        f"tags_valid={int(valid_tags)} digests_valid={int(valid_digests)}"
    )
    return valid_tags and valid_digests


def collisions(snapshot: Snapshot, run: str) -> None:
    for resource in snapshot.values():
        values = (
            resource.names
            | resource.digests
            | frozenset(dict(resource.labels).values())
        )
        require(not any(run in value for value in values), "run identity collision")


def candidates(snapshot: Snapshot, baseline: Snapshot, run: str) -> dict[str, Resource]:
    found = {}
    for service in SERVICES:
        tag = tagged(run, service)
        matches = [
            r
            for (k, _), r in snapshot.items()
            if k == "image" and tag_aliases(tag) & r.names
        ]
        require(len(matches) == 1, "image reference unresolved")
        rec = matches[0]
        require(
            ("image", rec.key) not in baseline and rec.labelled(run, service),
            "invalid image ownership",
        )
        require(owned_references(rec, tag), "unexpected image reference")
        found[service] = rec
    owned = {("image", item.key) for item in found.values()}
    require(len(owned) == len(SERVICES), "duplicated image identity")
    require(
        {k: v for k, v in snapshot.items() if k not in owned} == baseline,
        "unexpected Docker resource",
    )
    return found
