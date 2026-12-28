"""Resolve exact runtime package inventories from the extracted uv.lock."""

from __future__ import annotations

import re
import tomllib
from collections import deque
from pathlib import Path

from inputs import SERVICES, require
from packaging.markers import (
    InvalidMarker,
    Marker,
    UndefinedComparison,
    UndefinedEnvironmentName,
)
from processes import Failure

KEYWORDS = frozenset({"and", "or", "in", "not"})
QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
IDENT = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\b")


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _text(value: object, message: str) -> str:
    if not isinstance(value, str) or not value:
        raise Failure(message)
    return value


def target_environment(python_version: str) -> dict[str, str]:
    version = python_version.strip()
    parts = version.split(".")
    require(
        len(parts) == 3 and all(p.isdigit() for p in parts),
        "invalid target python version",
    )
    return {
        "os_name": "posix",
        "sys_platform": "linux",
        "platform_system": "Linux",
        "implementation_name": "cpython",
        "platform_python_implementation": "CPython",
        "python_version": f"{parts[0]}.{parts[1]}",
        "python_full_version": version,
        "implementation_version": version,
    }


def marker_active(expression: str, env: dict[str, str]) -> bool:
    try:
        marker = Marker(expression)
    except InvalidMarker:
        raise Failure("invalid lock marker") from None
    # Prevent packaging.markers.default_environment() from supplying host values.
    variables = set(IDENT.findall(QUOTED.sub(" ", str(marker)))) - KEYWORDS
    require(variables <= env.keys(), "unsupported lock marker variable")
    try:
        return bool(marker.evaluate(env))
    except UndefinedComparison, UndefinedEnvironmentName:
        raise Failure("invalid lock marker") from None


def load_packages(raw: bytes) -> dict[str, dict[str, object]]:
    try:
        doc = tomllib.loads(raw.decode("utf-8"))
    except tomllib.TOMLDecodeError, UnicodeError:
        raise Failure("invalid uv.lock document") from None
    entries = doc.get("package")
    if doc.get("version") != 1 or not isinstance(entries, list):
        raise Failure("invalid uv.lock")
    packages: dict[str, dict[str, object]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise Failure("invalid lock package record")
        key = normalize(_text(entry.get("name"), "invalid lock package metadata"))
        _text(entry.get("version"), "invalid lock package metadata")
        require(key not in packages, "duplicate lock package")
        packages[key] = entry
    return packages


def _enqueue_edges(
    edges: object, env: dict[str, str], queue: deque[tuple[str, str | None]]
) -> None:
    if edges is None:
        return
    if not isinstance(edges, list):
        raise Failure("invalid lock dependency list")
    for edge in edges:
        if not isinstance(edge, dict):
            raise Failure("invalid lock dependency edge")
        marker = edge.get("marker")
        if marker is not None and not marker_active(_text(marker, "bad marker"), env):
            continue
        dep = normalize(_text(edge.get("name"), "invalid lock dependency"))
        queue.append((dep, None))
        extras = edge.get("extra")
        if extras is None:
            continue
        if not isinstance(extras, list):
            raise Failure("invalid lock extras")
        queue.extend(
            (dep, normalize(_text(extra, "invalid lock extra"))) for extra in extras
        )


def resolve_service(
    packages: dict[str, dict[str, object]], root: str, env: dict[str, str]
) -> dict[str, str]:
    queue: deque[tuple[str, str | None]] = deque([(normalize(root), None)])
    seen: set[tuple[str, str | None]] = set()
    resolved: dict[str, str] = {}
    while queue:
        pkg_name, extra = queue.popleft()
        if (pkg_name, extra) in seen:
            continue
        seen.add((pkg_name, extra))
        require(pkg_name in packages, "unknown lock dependency")
        pkg = packages[pkg_name]
        resolved[pkg_name] = _text(pkg.get("version"), "invalid lock package metadata")
        if extra is None:
            _enqueue_edges(pkg.get("dependencies"), env, queue)
            continue
        if (pkg_name, None) not in seen:
            queue.append((pkg_name, None))
        optional = pkg.get("optional-dependencies")
        if not isinstance(optional, dict):
            raise Failure("unknown lock extra")
        by_name = {normalize(str(k)): v for k, v in optional.items()}
        require(extra in by_name, "unknown lock extra")
        _enqueue_edges(by_name[extra], env, queue)
    return dict(sorted(resolved.items()))


def expected_distributions(context: Path) -> dict[str, dict[str, str]]:
    env = target_environment((context / ".python-version").read_text(encoding="utf-8"))
    packages = load_packages((context / "uv.lock").read_bytes())
    return {service: resolve_service(packages, service, env) for service in SERVICES}
