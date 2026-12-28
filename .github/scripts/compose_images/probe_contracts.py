"""Manifest builders and strict evidence contracts for image runtime probes."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import secrets
from pathlib import Path
from typing import Any

from inputs import SERVICES, require
from processes import Failure

SERVICE_PACKAGES: dict[str, tuple[str, str]] = {
    "marketplace": ("marketplace", "marketplace"),
    "notification": ("notification", "notification"),
    "telegram-gateway": ("telegram_gateway", "telegram_gateway"),
}
_COMMON_FORBIDDEN = (
    "ensurepip pip setuptools wheel pkg_resources uv pytest pytest_cov coverage "
    "ruff ty django flask celery asyncpg psycopg2 pymongo "
    "aiogram_dialog structlog loguru"
).split()
_VER_BASENAME_RE = re.compile(r"^python[0-9]+\.[0-9]+$")
_SVC_META: dict[str, tuple[str, str, str]] = {
    "marketplace": (
        "aio_pika alembic fastapi greenlet psycopg "
        "psycopg_binary pydantic redis sqlalchemy uvicorn",
        "notification telegram_gateway aiogram httpx",
        "marketplace marketplace.http.discovery "
        "marketplace.http.discovery_schemas marketplace.discovery.infrastructure",
    ),
    "notification": (
        "aio_pika alembic greenlet httpx psycopg psycopg_binary sqlalchemy",
        "marketplace telegram_gateway aiogram fastapi redis uvicorn",
        "notification notification.__main__",
    ),
    "telegram-gateway": (
        "aiogram httpx pydantic redis",
        "marketplace notification aio_pika alembic fastapi greenlet "
        "psycopg psycopg_binary sqlalchemy uvicorn",
        "telegram_gateway telegram_gateway.bot.app telegram_gateway.bot.__main__",
    ),
}
DEPENDENCY_MODULES: dict[str, dict[str, str]] = {
    s: {m: f"{m}/__init__.py" for m in deps.split()}
    for s, (deps, _, _) in _SVC_META.items()
}
FORBIDDEN_MODULES: dict[str, tuple[str, ...]] = {
    s: tuple(_COMMON_FORBIDDEN + forbid.split())
    for s, (_, forbid, _) in _SVC_META.items()
}
_ANCHORS = {s: anchors.split() for s, (_, _, anchors) in _SVC_META.items()}
_BASE_FORBIDDEN = tuple(
    sorted(
        {*_COMMON_FORBIDDEN, "marketplace", "notification", "telegram_gateway"}
        | {m for deps in DEPENDENCY_MODULES.values() for m in deps}
    )
)
MIGRATION_HEADS: dict[str, str] = {
    "marketplace": "migrations/versions/0011_listing_search_ordering.py",
    "notification": "migrations/versions/0003_delivery_job_leases.py",
}
EXPECTED_ENV: dict[str, str] = {
    "PATH": "/opt/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONUNBUFFERED": "1",
}
_BASE_WRITES = [
    f"{r}/.probe-write-check" for r in ("/app", "/opt/venv", "/opt/python", "/tmp")
] + ["/opt/venv/lib/python3.14/site-packages/.probe-write-check"]
_COMMON_KEYS = frozenset(
    "ok service probe nonce python_version base_prefix base_executable "
    "base_canonical_paths physical_interpreter_count distributions_count "
    "forbidden_checked_count".split()
)
VENV_KEYS = _COMMON_KEYS | frozenset(
    "service_modules_count dependency_modules_count write_probes_rejected "
    "app_dirs_count app_files_count city_seed_verified".split()
)
BASE_KEYS = _COMMON_KEYS | {"installer_scans_clean"}
_VENV_COUNTS = (
    ("distributions_count", "expected_distributions"),
    ("service_modules_count", "service_modules"),
    ("dependency_modules_count", "dependency_modules"),
    ("app_dirs_count", "expected_app_dirs"),
    ("app_files_count", "expected_app_files"),
)


def _sha256(path: Path) -> str:
    require(not path.is_symlink() and path.is_file(), "unsafe manifest file")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _walk_clean(root: Path) -> list[tuple[Path, list[str]]]:
    def _fail(_err: OSError) -> None:
        raise Failure("manifest traversal error")

    require(root.is_dir() and not root.is_symlink(), "missing tree root")
    rows: list[tuple[Path, list[str]]] = []
    for dp, dirs, files in os.walk(root, followlinks=False, onerror=_fail):
        require("__pycache__" not in dirs, "unexpected pycache")
        require(all(not Path(dp, d).is_symlink() for d in dirs), "dir symlink")
        rows.append((Path(dp), sorted(files)))
    return rows


def discover_service_modules(context: Path, service: str) -> dict[str, str]:
    require(service in SERVICE_PACKAGES, "unknown service")
    src_dir, pkg = SERVICE_PACKAGES[service]
    root = context / "services" / src_dir / "src" / pkg
    modules: dict[str, str] = {}
    for dp, files in _walk_clean(root):
        for name in files:
            full = dp / name
            require(not full.is_symlink(), "unexpected package symlink")
            if name.endswith(".py"):
                rel = full.relative_to(root.parent).as_posix()
                parts = Path(rel).with_suffix("").parts
                mod = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
                require(mod not in modules, "duplicate service module")
                modules[mod] = rel
    require(set(_ANCHORS[service]) <= modules.keys(), "missing anchor module")
    return dict(sorted(modules.items()))


def build_app_manifest(context: Path, service: str) -> tuple[list[str], dict[str, str]]:
    require(service in SERVICE_PACKAGES, "unknown service")
    svc = context / "services" / SERVICE_PACKAGES[service][0]
    if service not in MIGRATION_HEADS:
        has_db = any((svc / p).exists() for p in ("alembic.ini", "migrations"))
        require(not has_db, "unexpected gateway /app assets")
        return [""], {}
    dirs, files = [""], {"alembic.ini": _sha256(svc / "alembic.ini")}
    for dp, fnames in _walk_clean(svc / "migrations"):
        dirs.append(dp.relative_to(svc).as_posix())
        for fname in fnames:
            require(not fname.endswith((".mako", ".pyc")), "forbidden migration file")
            full = dp / fname
            files[full.relative_to(svc).as_posix()] = _sha256(full)
    require(MIGRATION_HEADS[service] in files, "missing migration head")
    return sorted(dirs), dict(sorted(files.items()))


def build_city_seed_spec(context: Path) -> dict[str, str]:
    rel = "marketplace/discovery/infrastructure/city_seed.json"
    seed = context / "services/marketplace/src" / rel
    digest = _sha256(seed)
    require(seed.stat().st_size > 0, "empty city seed")
    pkg, res = "marketplace.discovery.infrastructure", "city_seed.json"
    return {"package": pkg, "resource": res, "rel_path": rel, "sha256": digest}


def _header(service: str, probe: str, py_ver: str) -> dict[str, Any]:
    nonce, tag = secrets.token_hex(16), probe.upper()
    return {
        "service": service,
        "probe": probe,
        "nonce": nonce,
        "begin_marker": f"__PROBE_{tag}_BEGIN_{nonce}__",
        "end_marker": f"__PROBE_{tag}_END_{nonce}__",
        "python_version": py_ver,
    }


def build_probe_specs(
    context: Path, expected_dists: dict[str, dict[str, str]]
) -> dict[str, dict[str, dict[str, Any]]]:
    py_ver = (context / ".python-version").read_text(encoding="utf-8").strip()
    require(bool(py_ver) and set(expected_dists) == set(SERVICES), "bad probe inputs")
    specs: dict[str, dict[str, dict[str, Any]]] = {}
    for svc in SERVICES:
        app_dirs, app_files = build_app_manifest(context, svc)
        is_db = svc in MIGRATION_HEADS
        extra_w = ["/app/migrations/.probe-write-check"] if is_db else []
        seed = build_city_seed_spec(context) if svc == "marketplace" else None
        specs[svc] = {
            "venv": {
                **_header(svc, "venv", py_ver),
                "expected_distributions": dict(expected_dists[svc]),
                "forbidden_modules": list(FORBIDDEN_MODULES[svc]),
                "expected_env": dict(EXPECTED_ENV),
                "service_modules": discover_service_modules(context, svc),
                "dependency_modules": dict(DEPENDENCY_MODULES[svc]),
                "expected_app_dirs": app_dirs,
                "expected_app_files": app_files,
                "alembic_ini_required": is_db,
                "write_probe_targets": [*_BASE_WRITES, *extra_w],
                "append_probe_targets": ["/app/alembic.ini"] if is_db else [],
                "city_seed": seed,
            },
            "base": {
                **_header(svc, "base", py_ver),
                "expected_distributions": {},
                "forbidden_modules": list(_BASE_FORBIDDEN),
            },
        }
    return specs


def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        require(key not in out, "duplicate probe json key")
        out[key] = value
    return out


def _check_canonical(data: dict[str, Any]) -> None:
    def _opt_py(val: object) -> bool:
        return (
            isinstance(val, str)
            and val.startswith("/opt/python/")
            and not any(bad in val for bad in ("\n", "\x00", "//"))
            and posixpath.normpath(val) == val
        )

    paths = data.get("base_canonical_paths")
    if not isinstance(paths, list) or not paths:
        raise Failure("empty canonical paths")
    require(
        _opt_py(data.get("base_prefix"))
        and _opt_py(data.get("base_executable"))
        and all(_opt_py(p) for p in paths)
        and paths == sorted(set(paths)),
        "bad canonical interpreter identity",
    )
    expected = next(
        (p for p in paths if _VER_BASENAME_RE.fullmatch(posixpath.basename(p))),
        paths[0],
    )
    require(data.get("base_executable") == expected, "wrong canonical selection")


def parse_probe_output(raw: bytes, spec: dict[str, Any]) -> dict[str, Any]:
    def _exact_int(value: object, expected: int, msg: str) -> None:
        require(type(value) is int and value == expected, msg)

    try:
        text = raw.decode("utf-8")
        prefix, suffix = f"{spec['begin_marker']}\n", f"\n{spec['end_marker']}\n"
        require(text.startswith(prefix) and text.endswith(suffix), "bad probe framing")
        body = text[len(prefix) : len(text) - len(suffix)]
        require(bool(body) and "\n" not in body and "\r" not in body, "multiline probe")
        data = json.loads(body, object_pairs_hook=_no_dups)
    except ValueError:
        raise Failure("invalid probe output") from None
    probe = spec["probe"]
    require(isinstance(data, dict) and probe in {"venv", "base"}, "bad probe payload")
    require(set(data) == (VENV_KEYS if probe == "venv" else BASE_KEYS), "bad schema")
    require(
        data["ok"] is True
        and data["service"] == spec["service"]
        and data["probe"] == probe
        and data["nonce"] == spec["nonce"]
        and data["python_version"] == spec["python_version"],
        "probe header mismatch",
    )
    _check_canonical(data)
    _exact_int(data["physical_interpreter_count"], 1, "bad interpreter count")
    _exact_int(
        data["forbidden_checked_count"], len(spec["forbidden_modules"]), "forbidden"
    )
    if probe == "base":
        _exact_int(data["distributions_count"], 0, "base distributions must be 0")
        require(data["installer_scans_clean"] is True, "installers not clean")
        return data
    for field, skey in _VENV_COUNTS:
        _exact_int(data[field], len(spec[skey]), field)
    writes = len(spec["write_probe_targets"]) + len(spec["append_probe_targets"])
    _exact_int(data["write_probes_rejected"], writes, "write probes")
    require(data["city_seed_verified"] is (spec["city_seed"] is not None), "city seed")
    return data


def validate_service_pair(
    service: str, venv_data: dict[str, Any], base_data: dict[str, Any]
) -> None:
    _check_canonical(venv_data)
    _check_canonical(base_data)
    require(
        venv_data.get("service") == service == base_data.get("service")
        and venv_data.get("probe") == "venv"
        and base_data.get("probe") == "base"
        and isinstance(venv_data.get("nonce"), str)
        and venv_data.get("nonce") != base_data.get("nonce"),
        "pair identity mismatch",
    )
    keys = "python_version base_prefix base_executable base_canonical_paths".split()
    require(all(venv_data.get(k) == base_data.get(k) for k in keys), "pair mismatch")
