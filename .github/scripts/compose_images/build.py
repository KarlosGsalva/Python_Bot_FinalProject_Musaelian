"""Construct verified images on an explicitly authorized disposable Docker engine."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from tempfile import mkdtemp

from inputs import (
    SERVICES,
    Cancelled,
    Failure,
    Supervisor,
    environment,
    extract,
    require,
    verify_config,
)
from inventory import (
    Command,
    Resource,
    Snapshot,
    candidates,
    collisions,
    inspect,
    inventory,
    inventory_command,
    owned_references,
    tagged,
)


def arguments(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute-live", action="store_true", required=True)
    parser.add_argument("--docker-host", required=True)
    parser.add_argument("--disposable-environment", required=True, type=str)
    return parser.parse_args(argv)


def endpoint(value: str) -> Path:
    require(
        bool(re.fullmatch(r"unix:///[a-zA-Z0-9._/-]+", value)),
        "local endpoint required",
    )
    path = Path(value.removeprefix("unix://"))
    require(".." not in path.parts and path.is_socket(), "local socket required")
    return path


def builder_fields(raw: bytes) -> tuple[dict[str, str], dict[str, str]]:
    """Read the stable top-level fields of the supported inspect text interface."""
    header, node = {}, {}
    fields = header
    for line in raw.decode("utf-8").splitlines():
        if line.strip() == "Nodes:":
            require(fields is header, "duplicate builder nodes section")
            fields = node
            continue
        key, sep, value = line.lstrip().partition(":")
        if sep and key in {"Name", "Driver", "Endpoint", "Status", "BuildKit version"}:
            require(key not in fields and bool(value.strip()), "invalid builder field")
            fields[key] = value.strip()
    require(fields is node and "Name" in node, "missing builder node")
    return header, node


def preflight(cmd: Command, host: str) -> None:
    print("STAGE engine_version")
    require(
        bool(cmd(["version", "--format", "{{.Server.Version}}"]).strip()),
        "engine unavailable",
    )
    print("STAGE builder_inspect")
    header, node = builder_fields(cmd(["buildx", "inspect", "default"]))
    require(
        header.get("Name") == "default" and header.get("Driver") == "docker",
        "unexpected builder",
    )
    target = node.get("Endpoint", "")
    if target == "default":
        target = (
            cmd(
                [
                    "context",
                    "inspect",
                    "default",
                    "--format",
                    '{{(index .Endpoints "docker").Host}}',
                ]
            )
            .decode()
            .strip()
        )
    print("STAGE builder_endpoint")
    require(endpoint(target).samefile(endpoint(host)), "different builder endpoint")
    version = node.get("BuildKit version")
    require(
        node.get("Status") == "running"
        and isinstance(version, str)
        and bool(re.fullmatch(r"v?\d+\.\d+\.\d+[\w.+-]*", version)),
        "inactive BuildKit",
    )
    print("STAGE compose_builder_support")
    require(
        b"--builder " in cmd(["compose", "--env-file", "/dev/null", "build", "--help"]),
        "builder selection unavailable",
    )


def stable(cmd: Command, runner: Supervisor) -> Snapshot:
    previous = inventory(cmd)
    since = time.monotonic()
    while True:
        runner.check()
        time.sleep(0.2)
        current = inventory(cmd)
        if current != previous:
            since = time.monotonic()
            previous = current
        elif time.monotonic() - since >= 5:
            return current


class Construction:
    def __init__(
        self, runner: Supervisor, cmd: Command, run: str, baseline: Snapshot
    ) -> None:
        self.runner, self.cmd, self.run, self.baseline = runner, cmd, run, baseline
        self.settlement = "NOT_STARTED"
        self.results: dict[str, str] = {}
        self.verified: Snapshot | None = None

    def construct(self, submit: Callable[[], None]) -> None:
        self.settlement = "IN_FLIGHT"
        try:
            submit()
            require(self.runner.reap_state == "IDLE", "reconciliation incomplete")
        except BaseException:
            self.settlement = "UNKNOWN"
            raise
        self.settlement = "SETTLED"

    def verify_references(self, rec: Resource) -> None:
        for reference in sorted(rec.names | rec.digests):
            try:
                require(
                    inspect(self.cmd, "image", reference) == rec,
                    "image reference association changed",
                )
            except Failure, OSError, ValueError, TypeError, KeyError:
                category = "digest" if reference in rec.digests else "tag"
                print(f"IMAGE_ASSOCIATION_FAILURE {category}")
                raise

    def verify(self) -> None:
        accepted = stable(self.cmd, self.runner)
        for service, rec in candidates(accepted, self.baseline, self.run).items():
            require(
                inspect(self.cmd, "image", tagged(self.run, service)) == rec,
                "image association changed",
            )
            self.verify_references(rec)
            self.results[service] = rec.key
        self.verified = accepted

    def remove_owned(self, current: Snapshot) -> bool:
        complete = True
        for (kind, key), rec in current.items():
            service = dict(rec.labels).get("org.marketplace.ci.service")
            if (
                kind != "image"
                or (kind, key) in self.baseline
                or service not in SERVICES
            ):
                continue
            assert service is not None
            if not rec.labelled(self.run, service) or not owned_references(
                rec, tagged(self.run, service)
            ):
                continue
            try:
                self.verify_references(rec)
                if inspect(self.cmd, kind, key) != rec:
                    complete = False
                    continue
                self.runner.check()
                require(
                    self.runner.reap_state == "IDLE" and self.settlement == "SETTLED",
                    "unsafe cleanup state",
                )
                inventory_command(
                    self.cmd, ["image", "rm", "--no-prune", key], "remove"
                )
            except Failure, OSError, ValueError, TypeError, KeyError:
                require(
                    self.runner.reap_state == "IDLE" and self.settlement == "SETTLED",
                    "unsafe cleanup state",
                )
                self.runner.check()
                complete = False
        return complete

    def cleanup(self) -> None:
        if self.settlement == "NOT_STARTED":
            return
        if self.settlement != "SETTLED":
            print("BUILD_SETTLEMENT_UNKNOWN")
        require(self.runner.reap_state == "IDLE", "reconciliation incomplete")
        self.runner.end = min(time.monotonic() + 60, self.runner.cancel_end)
        self.runner.cleaning = True
        print("STAGE engine_reconciliation")
        try:
            if self.settlement != "SETTLED":
                stable(self.cmd, self.runner)
                raise Failure("build settlement unknown")
            current = stable(self.cmd, self.runner)
            unchanged = self.verified is None or current == self.verified
            if not unchanged:
                print("IMAGE_IDENTITY_CHANGED")
            complete = self.remove_owned(current)
            require(
                stable(self.cmd, self.runner) == self.baseline
                and complete
                and unchanged,
                "final resource inventory mismatch",
            )
        finally:
            self.runner.cleaning = False


def execute(root: Path, runner: Supervisor, host: str) -> dict[str, str]:
    print("STAGE validated_inputs")
    endpoint(host)
    clean = environment(root)
    context, config, _ = extract(runner, Path.cwd(), root, clean)
    run, invocation, settings = verify_config(runner, root, context, config, clean)
    env = {**clean, "DOCKER_HOST": host, "DOCKER_BUILDKIT": "1"}

    def cmd(args: list[str]) -> bytes:
        return runner.run(["/usr/bin/docker", *args], cwd=root, env=env, timeout=10)

    preflight(cmd, host)
    print("STAGE engine_baseline")
    before = inventory(cmd)
    collisions(before, run)
    task = Construction(runner, cmd, run, before)
    with runner.reconcile_after(task.cleanup, "CLEANUP_INCOMPLETE"):

        def submit() -> None:
            runner.run(
                [
                    *invocation[:2],
                    "--progress",
                    "plain",
                    *invocation[2:],
                    "build",
                    "--builder",
                    "default",
                    "--no-cache",
                ],
                cwd=root,
                env={**settings, **env},
                timeout=900,
            )

        print("STAGE image_construction")
        task.construct(submit)
        print("STAGE image_identity_verification")
        task.verify()
    return task.results


def main(args: argparse.Namespace) -> int:
    try:
        require(
            bool(re.fullmatch(r"[a-zA-Z0-9_.-]{1,120}", args.disposable_environment)),
            "invalid environment identity",
        )
        with Supervisor() as runner:
            runner.end = time.monotonic() + 1200
            root = Path(mkdtemp(prefix="compose-build-", dir="/tmp"))

            def remove_workspace() -> None:
                require(runner.reap_state == "IDLE", "reconciliation incomplete")
                shutil.rmtree(root)

            with runner.reconcile_after(remove_workspace, "CLEANUP_INCOMPLETE"):
                results = execute(root, runner, args.docker_host)
        print(json.dumps({"constructed": results, "reconciled": True}, sort_keys=True))
    except Cancelled as error:
        print("verification cancelled")
        return error.status
    except Failure as error:
        print(str(error))
        return 1
    except OSError, ValueError, KeyError, TypeError:
        print("image construction verification failed")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(arguments()))
