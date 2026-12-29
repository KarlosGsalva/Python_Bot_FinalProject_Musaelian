"""Slice 1 real-subprocess tests for embedded runtime and base image probe scripts."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import shutil
import subprocess
import sys
import sysconfig
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
SCRIPTS_DIR = REPO_ROOT / ".github/scripts/compose_images"
EXPECTED_ENV = {
    "PATH": "/opt/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONUNBUFFERED": "1",
}
PYTHON_VERSION = "3.14.10"
BASE_DIR_NAME = "cpython-3.14.10"
BASE_PREFIX = f"/opt/python/{BASE_DIR_NAME}"
SITE_PACKAGES = "/opt/venv/lib/python3.14/site-packages"
VENV_EXPECTED_KEYS = frozenset(
    {
        "ok",
        "service",
        "probe",
        "nonce",
        "python_version",
        "base_prefix",
        "base_executable",
        "base_canonical_paths",
        "physical_interpreter_count",
        "distributions_count",
        "service_modules_count",
        "dependency_modules_count",
        "forbidden_checked_count",
        "write_probes_rejected",
        "app_dirs_count",
        "app_files_count",
        "city_seed_verified",
    }
)
BASE_EXPECTED_KEYS = frozenset(
    {
        "ok",
        "service",
        "probe",
        "nonce",
        "python_version",
        "base_prefix",
        "base_executable",
        "base_canonical_paths",
        "physical_interpreter_count",
        "distributions_count",
        "forbidden_checked_count",
        "installer_scans_clean",
    }
)
SYSTEM_PATH_DIRS = (
    "/usr/local/sbin",
    "/usr/local/bin",
    "/usr/sbin",
    "/usr/bin",
    "/sbin",
    "/bin",
)
BASE_WRITE_TARGETS = (
    "/app/.probe-write-check",
    "/opt/venv/.probe-write-check",
    "/opt/python/.probe-write-check",
    f"{SITE_PACKAGES}/.probe-write-check",
    "/tmp/.probe-write-check",
)

# Test-only fresh subprocess bootstrap; production scripts contain zero test hooks.
_HARNESS_BOOTSTRAP = r"""
import builtins
import errno
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import posixpath
import sys
import sysconfig

_cfg = json.loads(pathlib.Path(_HARNESS_CFG_PATH).read_text(encoding="utf-8"))
_prod_code = pathlib.Path(_cfg["script_path"]).read_text(encoding="utf-8")
_shim_file = _cfg.get("shim_invoked_file")
_shim_exe = (
    pathlib.Path(_shim_file).read_text(encoding="utf-8").strip()
    if _shim_file and pathlib.Path(_shim_file).is_file()
    else ""
)
_SYN_ROOT = _cfg["syn_root"]
_PASSTHROUGH_ROOTS = tuple(_cfg["passthrough_roots"])
_VIRTUAL_ROOTS = tuple(_cfg["virtual_roots"])
_NON_ROOT = set(_cfg["non_root_paths"])
_READONLY = tuple(_cfg["readonly_prefixes"])
_UNREADABLE = set(_cfg["unreadable_dirs"])
_UID = int(_cfg["uid"])
_GID = int(_cfg["gid"])
_HOST_STDLIB = tuple(_cfg["host_stdlib_roots"])
_BYPASS_FIND_SPEC = set(_cfg["bypass_find_spec_modules"])
_ST_DEV_OVERRIDE = _cfg["st_dev_override"]
_raw_fs = False

_orig_open = builtins.open
_orig_io_open = io.open
_orig_os_open = os.open
_orig_stat = os.stat
_orig_lstat = os.lstat
_orig_access = os.access
_orig_listdir = os.listdir
_orig_scandir = os.scandir
_orig_readlink = os.readlink
_orig_realpath = os.path.realpath


def _is_under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def _to_phys(value: object) -> object:
    if isinstance(value, int):
        return value
    raw = os.fspath(value)
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    for prefix in _PASSTHROUGH_ROOTS:
        if _is_under(raw, prefix):
            return raw
    for root in _VIRTUAL_ROOTS:
        if _is_under(raw, root):
            return _SYN_ROOT + raw
    return raw


def _to_virt(path: str) -> str:
    if path == _SYN_ROOT:
        return "/"
    if path.startswith(_SYN_ROOT + "/"):
        return path[len(_SYN_ROOT) :]
    return path


def _fake_stat(st: os.stat_result, phys: str) -> os.stat_result:
    if not _is_under(phys, _SYN_ROOT):
        return st
    virt = _to_virt(phys)
    uid, gid = (10001, 10001) if virt in _NON_ROOT else (0, 0)
    dev = _ST_DEV_OVERRIDE if _ST_DEV_OVERRIDE is not None else st.st_dev
    return os.stat_result(
        (
            st.st_mode,
            st.st_ino,
            dev,
            st.st_nlink,
            uid,
            gid,
            st.st_size,
            st.st_atime,
            st.st_mtime,
            st.st_ctime,
        )
    )


def _wrap_stat(path: object, *, dir_fd: int | None = None, follow_symlinks: bool = True) -> os.stat_result:
    if _raw_fs or dir_fd is not None or isinstance(path, int):
        return _orig_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
    phys = str(_to_phys(path))
    st = _orig_stat(phys, follow_symlinks=follow_symlinks)
    return _fake_stat(st, phys)


def _wrap_lstat(path: object, *, dir_fd: int | None = None) -> os.stat_result:
    if _raw_fs or dir_fd is not None or isinstance(path, int):
        return _orig_lstat(path, dir_fd=dir_fd)
    phys = str(_to_phys(path))
    return _fake_stat(_orig_lstat(phys), phys)


def _wrap_access(path: object, mode: int, **kwargs: object) -> bool:
    return _orig_access(_to_phys(path), mode, **kwargs)


def _wrap_readlink(path: object, *, dir_fd: int | None = None) -> str:
    if _raw_fs or dir_fd is not None:
        return _orig_readlink(path, dir_fd=dir_fd)
    return _orig_readlink(str(_to_phys(path)))


def _wrap_realpath(path: object, *, strict: bool = False) -> str:
    global _raw_fs
    raw = os.fspath(path)
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    if not posixpath.isabs(raw):
        raw = posixpath.join(_cfg["cwd"], raw)
    phys = str(_to_phys(raw))
    _raw_fs = True
    try:
        resolved = _orig_realpath(phys, strict=strict)
    finally:
        _raw_fs = False
    return _to_virt(resolved)


def _wrap_open(file: object, *args: object, **kwargs: object) -> object:
    return _orig_open(_to_phys(file), *args, **kwargs)


def _wrap_io_open(file: object, *args: object, **kwargs: object) -> object:
    return _orig_io_open(_to_phys(file), *args, **kwargs)


def _wrap_os_open(path: object, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
    virt = _to_virt(str(_to_phys(path)))
    write_mask = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
    if flags & write_mask:
        for ro in _READONLY:
            if _is_under(virt, ro):
                raise OSError(errno.EROFS, "Read-only file system", virt)
    phys = str(_to_phys(path))
    if dir_fd is not None:
        return _orig_os_open(phys, flags, mode, dir_fd=dir_fd)
    return _orig_os_open(phys, flags, mode)


class _VirtDirEntry:
    def __init__(self, entry: os.DirEntry[str]) -> None:
        self._entry = entry
        self.name = entry.name
        self.path = _to_virt(entry.path)

    def inode(self) -> int:
        return self._entry.inode()

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        return self._entry.is_dir(follow_symlinks=follow_symlinks)

    def is_file(self, *, follow_symlinks: bool = True) -> bool:
        return self._entry.is_file(follow_symlinks=follow_symlinks)

    def is_symlink(self) -> bool:
        return self._entry.is_symlink()

    def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
        return _fake_stat(self._entry.stat(follow_symlinks=follow_symlinks), self._entry.path)

    def __fspath__(self) -> str:
        return self.path


class _VirtScandir:
    def __init__(self, phys: str) -> None:
        self._it = _orig_scandir(phys)

    def __enter__(self) -> "_VirtScandir":
        self._it.__enter__()
        return self

    def __exit__(self, *exc: object) -> None:
        self._it.__exit__(*exc)

    def __iter__(self) -> "_VirtScandir":
        return self

    def __next__(self) -> _VirtDirEntry:
        return _VirtDirEntry(next(self._it))

    def close(self) -> None:
        self._it.close()


def _wrap_listdir(path: object = ".") -> list[str]:
    virt = _to_virt(str(_to_phys(path)))
    if virt in _UNREADABLE:
        raise PermissionError(errno.EACCES, "Permission denied", virt)
    return _orig_listdir(str(_to_phys(path)))


def _wrap_scandir(path: object = ".") -> _VirtScandir:
    virt = _to_virt(str(_to_phys(path)))
    if virt in _UNREADABLE:
        raise PermissionError(errno.EACCES, "Permission denied", virt)
    return _VirtScandir(str(_to_phys(path)))


class _IsolatedPathFinder(importlib.machinery.PathFinder):
    @classmethod
    def find_spec(cls, fullname: str, path: object = None, target: object = None) -> object:
        if fullname == "ensurepip" or fullname.startswith("ensurepip."):
            search = sys.path if path is None else list(path)
            filtered = [
                entry
                for entry in search
                if not any(_is_under(entry, root) for root in _HOST_STDLIB)
            ]
            return super().find_spec(fullname, filtered, target)
        return super().find_spec(fullname, path, target)


_orig_find_spec = importlib.util.find_spec


def _wrap_find_spec(name: str, package: str | None = None) -> object:
    if name in _BYPASS_FIND_SPEC:
        return None
    return _orig_find_spec(name, package)


importlib.util.find_spec = _wrap_find_spec


builtins.open = _wrap_open
io.open = _wrap_io_open
os.open = _wrap_os_open
os.stat = _wrap_stat
os.lstat = _wrap_lstat
os.access = _wrap_access
os.listdir = _wrap_listdir
os.scandir = _wrap_scandir
os.readlink = _wrap_readlink
os.path.realpath = _wrap_realpath
posixpath.realpath = _wrap_realpath
os.getcwd = lambda: _cfg["cwd"]
os.getuid = lambda: _UID
os.geteuid = lambda: _UID
os.getgid = lambda: _GID
os.getegid = lambda: _GID

os.environ.clear()
os.environ.update(_cfg["env"])

sys.prefix = _cfg["sys_prefix"]
sys.base_prefix = _cfg["sys_base_prefix"]
sys.executable = _to_virt(_shim_exe) if _shim_exe else _cfg["sys_executable"]

sys.path[:] = list(_cfg["sys_path"])
sys.meta_path[:] = [
    _IsolatedPathFinder if item is importlib.machinery.PathFinder else item
    for item in sys.meta_path
]

_orig_get_path = sysconfig.get_path


def _wrap_get_path(name: str, *args: object, **kwargs: object) -> str:
    if name in _cfg["sysconfig_paths"]:
        return _cfg["sysconfig_paths"][name]
    return _orig_get_path(name, *args, **kwargs)


sysconfig.get_path = _wrap_get_path

exec(compile(_prod_code, _cfg["script_name"], "exec"), {"__name__": "__main__"})
"""


def _probe_scripts() -> ModuleType:
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    return importlib.import_module("probe_scripts")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _host_stdlib_only_paths() -> tuple[list[str], list[str]]:
    stdlib = str(Path(sysconfig.get_path("stdlib")).resolve())
    platstdlib = str(Path(sysconfig.get_path("platstdlib")).resolve())
    dynload = str((Path(platstdlib) / "lib-dynload").resolve())
    paths: list[str] = []
    for candidate in (stdlib, platstdlib, dynload):
        if candidate not in paths and Path(candidate).exists():
            paths.append(candidate)
    return paths, [stdlib, platstdlib]


def _ensure_dir_0755(directory: Path) -> None:
    missing: list[Path] = []
    cur = directory
    while not cur.exists():
        missing.append(cur)
        cur = cur.parent
    directory.mkdir(parents=True, exist_ok=True)
    for created in reversed(missing):
        created.chmod(0o755)
    directory.chmod(0o755)


def _write_file(path: Path, content: bytes, mode: int = 0o644) -> None:
    _ensure_dir_0755(path.parent)
    path.write_bytes(content)
    path.chmod(mode)


def _write_dist_info(site_packages: Path, name: str, version: str) -> None:
    dist_dir = site_packages / f"{name.replace('-', '_')}-{version}.dist-info"
    _write_file(
        dist_dir / "METADATA",
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n".encode(),
    )


def _write_exec_shim(path: Path, shim_log: Path) -> None:
    script = (
        f'#!/bin/sh\nprintf "%s\\n" "$0" > "{shim_log}"\nexec "{sys.executable}" "$@"\n'
    )
    _write_file(path, script.encode("utf-8"), mode=0o755)


def _parse_framed_json(
    stdout: bytes, begin_marker: str, end_marker: str
) -> dict[str, Any]:
    text = stdout.decode("utf-8")
    prefix = f"{begin_marker}\n"
    suffix = f"\n{end_marker}\n"
    assert text.startswith(prefix), f"unexpected stdout prefix: {text!r}"
    assert text.endswith(suffix), f"unexpected stdout suffix: {text!r}"
    body = text[len(prefix) : len(text) - len(suffix)]
    assert "\n" not in body and "\r" not in body

    def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in pairs:
            assert key not in out, f"duplicate key {key}"
            out[key] = value
        return out

    parsed = json.loads(body, object_pairs_hook=_no_dups)
    assert isinstance(parsed, dict)
    return parsed


@dataclass
class SyntheticEnv:
    syn_root: Path
    work_dir: Path
    service: str
    venv_spec: dict[str, Any]
    base_spec: dict[str, Any]
    shim_log: Path
    uid: int = 10001
    gid: int = 10001
    cwd: str = "/app"
    env: dict[str, str] = field(default_factory=lambda: dict(EXPECTED_ENV))
    non_root_paths: set[str] = field(default_factory=set)
    readonly_prefixes: list[str] = field(
        default_factory=lambda: ["/app", "/opt/venv", "/opt/python", "/tmp"]
    )
    unreadable_dirs: set[str] = field(default_factory=set)
    venv_sys_executable: str = "/opt/venv/bin/python"
    prepend_sys_paths: list[str] = field(default_factory=list)
    extra_sys_paths: list[str] = field(default_factory=list)
    bypass_find_spec_modules: list[str] = field(default_factory=list)
    st_dev_override: int | None = None

    @property
    def site_packages(self) -> Path:
        return self.syn_root / "opt/venv/lib/python3.14/site-packages"

    @property
    def base_bin(self) -> Path:
        return self.syn_root / f"opt/python/{BASE_DIR_NAME}/bin"

    @property
    def venv_bin(self) -> Path:
        return self.syn_root / "opt/venv/bin"

    @property
    def app_dir(self) -> Path:
        return self.syn_root / "app"

    def _harness_config(
        self,
        *,
        probe: str,
        script_path: Path,
        script_name: str,
        use_shim_log: bool = False,
    ) -> Path:
        stdlib_paths, host_stdlib_roots = _host_stdlib_only_paths()
        if probe == "venv":
            sys_path = [
                *stdlib_paths,
                *self.prepend_sys_paths,
                str(self.site_packages),
                *self.extra_sys_paths,
            ]
            sys_prefix = "/opt/venv"
            sys_executable = self.venv_sys_executable
            sysconfig_paths = {"purelib": SITE_PACKAGES, "platlib": SITE_PACKAGES}
        else:
            sys_path = [*stdlib_paths, *self.prepend_sys_paths, *self.extra_sys_paths]
            sys_prefix = BASE_PREFIX
            sys_executable = f"{BASE_PREFIX}/bin/python3.14"
            sysconfig_paths = {
                "purelib": f"{BASE_PREFIX}/lib/python3.14/site-packages",
                "platlib": f"{BASE_PREFIX}/lib/python3.14/site-packages",
            }
        cfg = {
            "syn_root": str(self.syn_root),
            "passthrough_roots": [
                str(self.syn_root),
                str(self.work_dir),
                *self.prepend_sys_paths,
                *self.extra_sys_paths,
            ],
            "virtual_roots": [
                "/opt/python",
                "/opt/venv",
                "/app",
                "/tmp",
                "/build",
                "/nonexistent",
                *SYSTEM_PATH_DIRS,
            ],
            "non_root_paths": sorted(self.non_root_paths),
            "readonly_prefixes": list(self.readonly_prefixes),
            "unreadable_dirs": sorted(self.unreadable_dirs),
            "uid": self.uid,
            "gid": self.gid,
            "cwd": self.cwd,
            "env": dict(self.env),
            "host_stdlib_roots": host_stdlib_roots,
            "bypass_find_spec_modules": list(self.bypass_find_spec_modules),
            "st_dev_override": self.st_dev_override,
            "sys_prefix": sys_prefix,
            "sys_base_prefix": BASE_PREFIX,
            "sys_executable": sys_executable,
            "sys_path": sys_path,
            "sysconfig_paths": sysconfig_paths,
            "script_path": str(script_path),
            "script_name": script_name,
            "shim_invoked_file": str(self.shim_log) if use_shim_log else "",
        }
        cfg_path = self.work_dir / f"{probe}-harness.json"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        return cfg_path

    def run_venv(
        self, *, stdin_bytes: bytes | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        mod = _probe_scripts()
        script_path = self.work_dir / "venv_probe.py"
        script_path.write_text(mod.VENV_SCRIPT, encoding="utf-8")
        cfg_path = self._harness_config(
            probe="venv", script_path=script_path, script_name="venv_probe.py"
        )
        bootstrap = f"_HARNESS_CFG_PATH = {str(cfg_path)!r}\n{_HARNESS_BOOTSTRAP}"
        payload = (
            json.dumps(self.venv_spec).encode("utf-8")
            if stdin_bytes is None
            else stdin_bytes
        )
        return subprocess.run(
            [sys.executable, "-I", "-B", "-c", bootstrap],
            input=payload,
            capture_output=True,
            check=False,
            timeout=20,
        )

    def run_base_via_find_sh(
        self,
        *,
        stdin_bytes: bytes | None = None,
        include_arg0: bool = True,
        shell_path_prefix: Path | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        mod = _probe_scripts()
        assert "/opt/python" in mod.BASE_FIND_SH
        script_path = self.work_dir / "base_probe.py"
        script_path.write_text(mod.BASE_SCRIPT, encoding="utf-8")
        cfg_path = self._harness_config(
            probe="base",
            script_path=script_path,
            script_name="base_probe.py",
            use_shim_log=True,
        )
        bootstrap = f"_HARNESS_CFG_PATH = {str(cfg_path)!r}\n{_HARNESS_BOOTSTRAP}"
        rooted_sh = mod.BASE_FIND_SH.replace(
            "/opt/python", f"{self.syn_root}/opt/python"
        )
        cmd = ["/bin/sh", "-eu", "-c", rooted_sh]
        if include_arg0:
            cmd.append("base-probe")
        cmd.append(bootstrap)
        payload = (
            json.dumps(self.base_spec).encode("utf-8")
            if stdin_bytes is None
            else stdin_bytes
        )
        shell_env: dict[str, str] | None = None
        if shell_path_prefix is not None:
            shell_env = {
                **os.environ,
                "PATH": (
                    f"{shell_path_prefix}:{os.environ.get('PATH', '/usr/bin:/bin')}"
                ),
            }
        self.shim_log.unlink(missing_ok=True)
        return subprocess.run(
            cmd,
            input=payload,
            capture_output=True,
            check=False,
            timeout=20,
            env=shell_env,
        )


def _service_fixture_data(
    service: str,
) -> tuple[
    dict[str, str],
    dict[str, str],
    dict[str, str],
    list[str],
    dict[str, bytes],
    list[str],
    dict[str, str] | None,
]:
    if service == "marketplace":
        dists = {
            "marketplace": "0.1.0",
            "fastapi": "0.168.0",
            "psycopg": "3.3.10",
            "psycopg-binary": "3.3.10",
            "greenlet": "3.5.6",
        }
        svc_mods = {
            "marketplace": "marketplace/__init__.py",
            "marketplace.http.discovery": "marketplace/http/discovery.py",
            "marketplace.http.discovery_schemas": (
                "marketplace/http/discovery_schemas.py"
            ),
            "marketplace.discovery.infrastructure": (
                "marketplace/discovery/infrastructure/__init__.py"
            ),
        }
        dep_mods = {
            "fastapi": "fastapi/__init__.py",
            "psycopg": "psycopg/__init__.py",
            "psycopg_binary": "psycopg_binary/__init__.py",
            "greenlet": "greenlet/__init__.py",
        }
        app_dirs = ["", "migrations", "migrations/versions"]
        app_files = {
            "alembic.ini": b"[alembic]\nscript_location = migrations\n",
            "migrations/env.py": b"target_metadata = None\n",
            "migrations/versions/0011_listing_search_ordering.py": (
                b'revision = "0011"\n'
            ),
        }
        forbidden = [
            "notification",
            "telegram_gateway",
            "aiogram",
            "httpx",
            "ensurepip",
            "pytest",
            "pip",
        ]
        seed_bytes = b'{"cities":[{"slug":"moscow"}]}\n'
        seed = {
            "package": "marketplace.discovery.infrastructure",
            "resource": "city_seed.json",
            "rel_path": "marketplace/discovery/infrastructure/city_seed.json",
            "sha256": _sha256(seed_bytes),
            "content": seed_bytes.decode("utf-8"),
        }
        return dists, svc_mods, dep_mods, app_dirs, app_files, forbidden, seed
    if service == "notification":
        dists = {
            "notification": "0.1.0",
            "httpx": "0.28.1",
            "psycopg": "3.3.10",
            "psycopg-binary": "3.3.10",
            "greenlet": "3.5.6",
        }
        svc_mods = {
            "notification": "notification/__init__.py",
            "notification.__main__": "notification/__main__.py",
        }
        dep_mods = {
            "httpx": "httpx/__init__.py",
            "psycopg": "psycopg/__init__.py",
            "psycopg_binary": "psycopg_binary/__init__.py",
            "greenlet": "greenlet/__init__.py",
        }
        app_dirs = ["", "migrations", "migrations/versions"]
        app_files = {
            "alembic.ini": b"[alembic]\nscript_location = migrations\n",
            "migrations/env.py": b"target_metadata = None\n",
            "migrations/versions/0003_delivery_job_leases.py": b'revision = "0003"\n',
        }
        forbidden = [
            "marketplace",
            "telegram_gateway",
            "aiogram",
            "fastapi",
            "redis",
            "ensurepip",
            "pytest",
            "pip",
        ]
        return dists, svc_mods, dep_mods, app_dirs, app_files, forbidden, None
    dists = {"telegram-gateway": "0.1.0", "aiogram": "3.34.0", "httpx": "0.28.1"}
    svc_mods = {
        "telegram_gateway.bot.app": "telegram_gateway/bot/app.py",
        "telegram_gateway.bot.__main__": "telegram_gateway/bot/__main__.py",
    }
    dep_mods = {"aiogram": "aiogram/__init__.py", "httpx": "httpx/__init__.py"}
    forbidden = [
        "marketplace",
        "notification",
        "fastapi",
        "psycopg",
        "ensurepip",
        "pytest",
        "pip",
    ]
    return dists, svc_mods, dep_mods, [""], {}, forbidden, None


def _setup_interpreters(syn_root: Path, shim_log: Path, alias_mode: str) -> None:
    base_bin = syn_root / f"opt/python/{BASE_DIR_NAME}/bin"
    venv_bin = syn_root / "opt/venv/bin"
    if alias_mode == "symlink":
        _write_exec_shim(base_bin / "python3.14", shim_log)
        os.symlink("python3.14", base_bin / "python3")
        os.symlink("python3", base_bin / "python")
        os.symlink(f"../../python/{BASE_DIR_NAME}/bin/python3.14", venv_bin / "python")
        return
    if alias_mode == "hardlink_no_version":
        _write_exec_shim(base_bin / "python-a", shim_log)
        os.link(base_bin / "python-a", base_bin / "python-b")
        os.symlink(f"../../python/{BASE_DIR_NAME}/bin/python-b", venv_bin / "python")
        return
    raise ValueError(f"unsupported alias_mode: {alias_mode}")


def _populate_site_packages(
    site_packages: Path,
    dists: dict[str, str],
    svc_mods: dict[str, str],
    dep_mods: dict[str, str],
    seed: dict[str, str] | None,
) -> dict[str, str] | None:
    for name, version in dists.items():
        _write_dist_info(site_packages, name, version)
    for mod_name, rel_path in svc_mods.items():
        body = (
            b'VALUE = 1\nif __name__ == "__main__":\n    raise SystemExit(99)\n'
            if mod_name.endswith(".__main__")
            else b"VALUE = 1\n"
        )
        _write_file(site_packages / rel_path, body)
    for rel_path in dep_mods.values():
        _write_file(site_packages / rel_path, b"DEP = True\n")
    if seed is None:
        return None
    _write_file(site_packages / seed["rel_path"], seed["content"].encode("utf-8"))
    return {
        "package": seed["package"],
        "resource": seed["resource"],
        "rel_path": seed["rel_path"],
        "sha256": seed["sha256"],
    }


def _populate_app_tree(
    app_dir: Path, app_dirs: list[str], app_files: dict[str, bytes]
) -> None:
    for rel_dir in app_dirs:
        if rel_dir:
            _ensure_dir_0755(app_dir / rel_dir)
    for rel_file, content in app_files.items():
        _write_file(app_dir / rel_file, content, mode=0o644)


def _build_synthetic_env(
    tmp_path: Path,
    service: str = "marketplace",
    *,
    alias_mode: str = "symlink",
) -> SyntheticEnv:
    syn_root = (tmp_path / "syn").resolve()
    work_dir = (tmp_path / "work").resolve()
    _ensure_dir_0755(syn_root)
    work_dir.mkdir(parents=True)
    shim_log = work_dir / "shim.invoked"
    for rel in (
        "app",
        "tmp",
        "opt/venv/bin",
        "opt/venv/lib/python3.14/site-packages",
        f"opt/python/{BASE_DIR_NAME}/bin",
        f"opt/python/{BASE_DIR_NAME}/lib/python3.14/site-packages",
        *[d.lstrip("/") for d in SYSTEM_PATH_DIRS],
    ):
        _ensure_dir_0755(syn_root / rel)

    _setup_interpreters(syn_root, shim_log, alias_mode)
    dists, svc_mods, dep_mods, app_dirs, app_files, forbidden, seed = (
        _service_fixture_data(service)
    )
    site_packages = syn_root / "opt/venv/lib/python3.14/site-packages"
    city_seed_spec = _populate_site_packages(
        site_packages, dists, svc_mods, dep_mods, seed
    )
    _populate_app_tree(syn_root / "app", app_dirs, app_files)

    alembic_required = service in {"marketplace", "notification"}
    write_targets = list(BASE_WRITE_TARGETS)
    append_targets: list[str] = []
    if alembic_required:
        write_targets.append("/app/migrations/.probe-write-check")
        append_targets.append("/app/alembic.ini")

    venv_spec = {
        "service": service,
        "probe": "venv",
        "nonce": "a" * 32,
        "begin_marker": "BEGIN_VENV_MARKER",
        "end_marker": "END_VENV_MARKER",
        "python_version": PYTHON_VERSION,
        "expected_distributions": dists,
        "forbidden_modules": forbidden,
        "expected_env": dict(EXPECTED_ENV),
        "service_modules": svc_mods,
        "dependency_modules": dep_mods,
        "expected_app_dirs": app_dirs,
        "expected_app_files": {k: _sha256(v) for k, v in app_files.items()},
        "alembic_ini_required": alembic_required,
        "write_probe_targets": write_targets,
        "append_probe_targets": append_targets,
        "city_seed": city_seed_spec,
    }
    base_forbidden = sorted(
        {
            *forbidden,
            *dep_mods.keys(),
            "marketplace",
            "notification",
            "telegram_gateway",
        }
    )
    base_spec = {
        "service": service,
        "probe": "base",
        "nonce": "b" * 32,
        "begin_marker": "BEGIN_BASE_MARKER",
        "end_marker": "END_BASE_MARKER",
        "python_version": PYTHON_VERSION,
        "expected_distributions": {},
        "forbidden_modules": base_forbidden,
    }
    return SyntheticEnv(syn_root, work_dir, service, venv_spec, base_spec, shim_log)


def _assert_fails_with(
    proc: subprocess.CompletedProcess[bytes], expected_stderr: str
) -> str:
    stderr = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode != 0, f"expected failure {expected_stderr!r}, got rc=0"
    assert expected_stderr in stderr, (
        f"expected {expected_stderr!r} in stderr, got {stderr!r}"
    )
    return stderr


def _assert_positive_baseline(
    env: SyntheticEnv,
) -> tuple[dict[str, Any], dict[str, Any]]:
    venv_proc = env.run_venv()
    assert venv_proc.returncode == 0, venv_proc.stderr.decode("utf-8", errors="replace")
    base_proc = env.run_base_via_find_sh()
    assert base_proc.returncode == 0, base_proc.stderr.decode("utf-8", errors="replace")
    venv_data = _parse_framed_json(
        venv_proc.stdout,
        env.venv_spec["begin_marker"],
        env.venv_spec["end_marker"],
    )
    base_data = _parse_framed_json(
        base_proc.stdout,
        env.base_spec["begin_marker"],
        env.base_spec["end_marker"],
    )
    assert set(venv_data) == VENV_EXPECTED_KEYS
    assert set(base_data) == BASE_EXPECTED_KEYS
    assert venv_data["ok"] is True and base_data["ok"] is True
    assert venv_data["base_prefix"] == base_data["base_prefix"] == BASE_PREFIX
    assert venv_data["base_executable"] == base_data["base_executable"]
    assert venv_data["base_canonical_paths"] == base_data["base_canonical_paths"]
    assert venv_data["physical_interpreter_count"] == 1
    assert base_data["physical_interpreter_count"] == 1
    assert base_data["distributions_count"] == 0
    assert base_data["installer_scans_clean"] is True
    return venv_data, base_data


def test_probe_scripts_hardcode_production_roots_without_test_switches() -> None:
    mod = _probe_scripts()
    assert isinstance(mod.BASE_FIND_SH, str) and "/opt/python" in mod.BASE_FIND_SH
    assert isinstance(mod.VENV_SCRIPT, str) and "/opt/venv" in mod.VENV_SCRIPT
    assert isinstance(mod.BASE_SCRIPT, str) and "/opt/python" in mod.BASE_SCRIPT
    for raw in (mod.BASE_FIND_SH, mod.VENV_SCRIPT, mod.BASE_SCRIPT):
        assert "TEST_ROOT" not in raw and "SYN_ROOT" not in raw


def test_unmodified_production_scripts_reject_incompatible_host(tmp_path: Path) -> None:
    mod = _probe_scripts()
    env = _build_synthetic_env(tmp_path, "marketplace")
    venv_payload = json.dumps(env.venv_spec).encode("utf-8")
    base_payload = json.dumps(env.base_spec).encode("utf-8")

    venv_res = subprocess.run(
        [sys.executable, "-I", "-B", "-c", mod.VENV_SCRIPT],
        input=venv_payload,
        capture_output=True,
        check=False,
        timeout=20,
    )
    base_res = subprocess.run(
        [sys.executable, "-I", "-B", "-c", mod.BASE_SCRIPT],
        input=base_payload,
        capture_output=True,
        check=False,
        timeout=20,
    )
    sh_res = subprocess.run(
        ["/bin/sh", "-eu", "-c", mod.BASE_FIND_SH, "base-probe", mod.BASE_SCRIPT],
        input=base_payload,
        capture_output=True,
        check=False,
        timeout=20,
    )
    assert venv_res.returncode != 0
    assert base_res.returncode != 0
    assert sh_res.returncode != 0


@pytest.mark.parametrize(
    ("service", "expected_app_files", "expected_app_dirs", "expect_seed"),
    [
        ("marketplace", 3, 3, True),
        ("notification", 3, 3, False),
        ("telegram-gateway", 0, 1, False),
    ],
)
def test_positive_synthetic_subprocess_baselines_all_services(
    tmp_path: Path,
    service: str,
    expected_app_files: int,
    expected_app_dirs: int,
    expect_seed: bool,
) -> None:
    env = _build_synthetic_env(tmp_path, service, alias_mode="symlink")
    venv_data, base_data = _assert_positive_baseline(env)
    assert venv_data["service"] == service and base_data["service"] == service
    assert venv_data["base_executable"] == f"{BASE_PREFIX}/bin/python3.14"
    assert venv_data["app_files_count"] == expected_app_files
    assert venv_data["app_dirs_count"] == expected_app_dirs
    assert venv_data["city_seed_verified"] is expect_seed
    assert venv_data["write_probes_rejected"] == (
        len(env.venv_spec["write_probe_targets"])
        + len(env.venv_spec["append_probe_targets"])
    )


def test_hard_link_aliases_without_versioned_name_select_identical_canonical_executable(
    tmp_path: Path,
) -> None:
    env = _build_synthetic_env(
        tmp_path, "marketplace", alias_mode="hardlink_no_version"
    )
    venv_data, base_data = _assert_positive_baseline(env)
    expected_paths = [
        f"{BASE_PREFIX}/bin/python-a",
        f"{BASE_PREFIX}/bin/python-b",
    ]
    assert venv_data["base_canonical_paths"] == expected_paths
    assert base_data["base_canonical_paths"] == expected_paths
    assert venv_data["base_executable"] == f"{BASE_PREFIX}/bin/python-a"
    assert base_data["base_executable"] == f"{BASE_PREFIX}/bin/python-a"
    assert env.shim_log.read_text(encoding="utf-8").strip().endswith("/python-a")


def test_base_find_sh_rejects_missing_arg0_and_empty_stdin(tmp_path: Path) -> None:
    env = _build_synthetic_env(tmp_path, "marketplace")
    _assert_positive_baseline(env)
    assert env.run_base_via_find_sh(include_arg0=False).returncode != 0
    assert not env.shim_log.exists()
    _assert_fails_with(env.run_base_via_find_sh(stdin_bytes=b""), "empty spec")
    _assert_fails_with(env.run_venv(stdin_bytes=b""), "empty spec")


def test_external_sentinels_outside_fixture_cannot_satisfy_assertions(
    tmp_path: Path,
) -> None:
    env = _build_synthetic_env(tmp_path, "marketplace")
    _assert_positive_baseline(env)

    outside = (tmp_path / "outside").resolve()
    outside.mkdir()
    _write_file(outside / "city_seed.json", b'{"cities":[{"slug":"moscow"}]}\n')
    _write_file(outside / "0011_listing_search_ordering.py", b'revision = "0011"\n')
    _write_file(outside / "fastapi" / "__init__.py", b"DEP = True\n")
    _write_exec_shim(outside / "python3.14", env.shim_log)

    # Redirecting city_seed.json to an identical external sentinel fails containment.
    seed_path = (
        env.site_packages / "marketplace/discovery/infrastructure/city_seed.json"
    )
    seed_path.unlink()
    os.symlink(outside / "city_seed.json", seed_path)
    _assert_fails_with(env.run_venv(), "bad seed")

    # Redirecting migration file to an identical external sentinel fails /app check.
    env_mig = _build_synthetic_env(tmp_path / "mig", "marketplace")
    _assert_positive_baseline(env_mig)
    mig_path = env_mig.app_dir / "migrations/versions/0011_listing_search_ordering.py"
    mig_path.unlink()
    os.symlink(outside / "0011_listing_search_ordering.py", mig_path)
    _assert_fails_with(
        env_mig.run_venv(),
        "forbidden symlink /app/migrations/versions/0011_listing_search_ordering.py",
    )

    # Replacing fastapi with an external sentinel on sys.path fails origin check.
    env_dep = _build_synthetic_env(tmp_path / "dep", "marketplace")
    _assert_positive_baseline(env_dep)
    (env_dep.site_packages / "fastapi/__init__.py").unlink()
    (env_dep.site_packages / "fastapi").rmdir()
    env_dep.extra_sys_paths.append(str(outside))
    _assert_fails_with(env_dep.run_venv(), "wrong origin fastapi")

    # Symlinking base interpreter to an external executable fails /opt/python containment.
    env_interp = _build_synthetic_env(tmp_path / "interp", "marketplace")
    _assert_positive_baseline(env_interp)
    (env_interp.base_bin / "python3.14").unlink()
    os.symlink(outside / "python3.14", env_interp.base_bin / "python3.14")
    assert env_interp.run_base_via_find_sh().returncode != 0
    assert not env_interp.shim_log.exists()
    _assert_fails_with(env_interp.run_venv(), "base interpreter escapes /opt/python")


def test_negative_distinct_physical_interpreter_rejected_in_shell_and_python(
    tmp_path: Path,
) -> None:
    env = _build_synthetic_env(tmp_path, "marketplace")
    _assert_positive_baseline(env)
    _write_exec_shim(env.base_bin / "python3.14-extra", env.shim_log)
    assert env.run_base_via_find_sh().returncode != 0
    assert not env.shim_log.exists()
    _assert_fails_with(env.run_venv(), "expected single physical base interpreter")


def test_negative_distributions_same_count_swap_missing_extra_and_duplicates(
    tmp_path: Path,
) -> None:
    env = _build_synthetic_env(tmp_path / "swap", "marketplace")
    _assert_positive_baseline(env)
    for item in (env.site_packages / "greenlet-3.5.6.dist-info").iterdir():
        item.unlink()
    (env.site_packages / "greenlet-3.5.6.dist-info").rmdir()
    _write_dist_info(env.site_packages, "other-pkg", "3.5.6")
    _assert_fails_with(env.run_venv(), "distributions mismatch")

    env_dup = _build_synthetic_env(tmp_path / "dup", "marketplace")
    _assert_positive_baseline(env_dup)
    _write_dist_info(env_dup.site_packages, "Psycopg.Binary", "3.3.10")
    _assert_fails_with(env_dup.run_venv(), "duplicate dist psycopg-binary")

    env_base = _build_synthetic_env(tmp_path / "base_dist", "marketplace")
    _assert_positive_baseline(env_base)
    base_sp = (
        env_base.syn_root / f"opt/python/{BASE_DIR_NAME}/lib/python3.14/site-packages"
    )
    _write_dist_info(base_sp, "leaked", "1.0.0")
    env_base.extra_sys_paths.append(str(base_sp))
    _assert_fails_with(env_base.run_base_via_find_sh(), "distributions mismatch")


def test_negative_dependency_substitution_within_same_site_packages(
    tmp_path: Path,
) -> None:
    env = _build_synthetic_env(tmp_path, "marketplace")
    _assert_positive_baseline(env)
    (env.site_packages / "fastapi/__init__.py").unlink()
    (env.site_packages / "fastapi").rmdir()
    _write_file(env.site_packages / "fastapi.py", b"DEP = True\n")
    _assert_fails_with(env.run_venv(), "wrong origin fastapi")


def test_negative_forbidden_module_and_ensurepip_leak_mutations(
    tmp_path: Path,
) -> None:
    # Layer 1: find_spec detects importable forbidden module.
    env_mod = _build_synthetic_env(tmp_path / "forbid", "marketplace")
    _assert_positive_baseline(env_mod)
    _write_file(env_mod.site_packages / "httpx/__init__.py", b"X = 1\n")
    _assert_fails_with(env_mod.run_venv(), "forbidden spec httpx")

    # Layer 2 (import succeeds when find_spec bypassed): import_module fails closed.
    env_mod.bypass_find_spec_modules = ["httpx"]
    _assert_fails_with(env_mod.run_venv(), "forbidden import succeeded httpx")

    # Layer 2 (wrong ModuleNotFoundError.name): exercises exc.name == mod guard.
    env_broken = _build_synthetic_env(tmp_path / "broken_import", "marketplace")
    _assert_positive_baseline(env_broken)
    _write_file(
        env_broken.site_packages / "httpx/__init__.py",
        b"import nonexistent_subdep_xyz\n",
    )
    env_broken.bypass_find_spec_modules = ["httpx"]
    _assert_fails_with(env_broken.run_venv(), "unexpected missing dep for httpx")

    # Filesystem-layer ensurepip inside /opt/python stdlib must fail both probes.
    env_ep = _build_synthetic_env(tmp_path / "ensurepip", "marketplace")
    _assert_positive_baseline(env_ep)
    ep_dir = env_ep.syn_root / f"opt/python/{BASE_DIR_NAME}/lib/python3.14/ensurepip"
    _write_file(ep_dir / "__init__.py", b"EP = 1\n")
    _assert_fails_with(env_ep.run_venv(), "ensurepip")
    _assert_fails_with(env_ep.run_base_via_find_sh(), "ensurepip")

    # Import-layer ensurepip outside scanned trees proves synthetic lookup after
    # host-stdlib filtering in both venv and base probes.
    env_ep_imp = _build_synthetic_env(tmp_path / "ensurepip_import", "marketplace")
    _assert_positive_baseline(env_ep_imp)
    syn_ep_pkg = (tmp_path / "syn_ep_pkg").resolve()
    _write_file(syn_ep_pkg / "ensurepip" / "__init__.py", b"EP = 1\n")
    env_ep_imp.extra_sys_paths.append(str(syn_ep_pkg))
    _assert_fails_with(env_ep_imp.run_venv(), "forbidden spec ensurepip")
    _assert_fails_with(env_ep_imp.run_base_via_find_sh(), "forbidden spec ensurepip")


@pytest.mark.parametrize(
    ("rel_path", "mode", "expected_msg"),
    [
        ("opt/venv/bin/pip3.14", 0o755, "forbidden binary: pip3.14"),
        (
            f"opt/python/{BASE_DIR_NAME}/bin/wheel3.14",
            0o755,
            "forbidden binary: wheel3.14",
        ),
        ("usr/local/bin/uv", 0o755, "forbidden tool on PATH: uv"),
        ("usr/local/bin/uvx", 0o755, "forbidden tool on PATH: uvx"),
        ("opt/venv/stray.whl", 0o644, "wheel file found"),
        ("opt/python/.lock", 0o644, "forbidden path /opt/python/.lock"),
        ("build/residue.txt", 0o644, "forbidden path /build"),
    ],
)
def test_negative_installer_path_wheel_and_residue_mutations(
    tmp_path: Path, rel_path: str, mode: int, expected_msg: str
) -> None:
    env = _build_synthetic_env(tmp_path, "marketplace")
    _assert_positive_baseline(env)
    _write_file(env.syn_root / rel_path, b"residue\n", mode=mode)
    _assert_fails_with(env.run_venv(), expected_msg)


def test_negative_permissions_symlinks_traversal_and_write_probes(
    tmp_path: Path,
) -> None:
    # Non-root owner on synthetic entry rejected.
    env_owner = _build_synthetic_env(tmp_path / "owner", "marketplace")
    _assert_positive_baseline(env_owner)
    env_owner.non_root_paths.add("/app/alembic.ini")
    _assert_fails_with(env_owner.run_venv(), "non-root /app/alembic.ini")

    # Non-symlink group-writable file rejected.
    env_mode = _build_synthetic_env(tmp_path / "mode", "marketplace")
    _assert_positive_baseline(env_mode)
    (env_mode.app_dir / "migrations/env.py").chmod(0o664)
    _assert_fails_with(env_mode.run_venv(), "/app/migrations/env.py")

    # Non-symlink setuid bit rejected.
    env_suid = _build_synthetic_env(tmp_path / "suid", "marketplace")
    _assert_positive_baseline(env_suid)
    (env_suid.app_dir / "migrations/env.py").chmod(0o4644)
    _assert_fails_with(env_suid.run_venv(), "/app/migrations/env.py")

    # Symlink in /app rejected.
    env_sym = _build_synthetic_env(tmp_path / "app_sym", "marketplace")
    _assert_positive_baseline(env_sym)
    os.symlink("alembic.ini", env_sym.app_dir / "link.ini")
    _assert_fails_with(env_sym.run_venv(), "forbidden symlink /app/link.ini")

    # Traversal error fails closed.
    env_walk = _build_synthetic_env(tmp_path / "walk", "marketplace")
    _assert_positive_baseline(env_walk)
    env_walk.unreadable_dirs.add("/app/migrations")
    _assert_fails_with(env_walk.run_venv(), "traversal error:")

    # Writable directory breaks negative write probe and must fail.
    env_rw = _build_synthetic_env(tmp_path / "rw", "marketplace")
    _assert_positive_baseline(env_rw)
    env_rw.readonly_prefixes = ["/opt/venv", "/opt/python", "/tmp"]
    _assert_fails_with(
        env_rw.run_venv(), "write unexpectedly succeeded /app/.probe-write-check"
    )


def test_negative_app_inventory_empty_dir_modes_mako_and_seed_tampering(
    tmp_path: Path,
) -> None:
    # Extra empty directory in Gateway /app rejected.
    env_gw = _build_synthetic_env(tmp_path / "gw_extra_dir", "telegram-gateway")
    _assert_positive_baseline(env_gw)
    _ensure_dir_0755(env_gw.app_dir / "unexpected_empty")
    _assert_fails_with(env_gw.run_venv(), "/app dirs mismatch")

    # alembic.ini mode != 0644 rejected.
    env_ini = _build_synthetic_env(tmp_path / "ini_mode", "marketplace")
    _assert_positive_baseline(env_ini)
    (env_ini.app_dir / "alembic.ini").chmod(0o600)
    _assert_fails_with(env_ini.run_venv(), "bad alembic.ini")

    # Excluded script.py.mako present in /app rejected.
    env_mako = _build_synthetic_env(tmp_path / "mako", "marketplace")
    _assert_positive_baseline(env_mako)
    _write_file(env_mako.app_dir / "migrations/script.py.mako", b"${message}\n")
    _assert_fails_with(env_mako.run_venv(), "forbidden /app file script.py.mako")

    # Tampered city_seed.json SHA-256 rejected.
    env_seed = _build_synthetic_env(tmp_path / "seed", "marketplace")
    _assert_positive_baseline(env_seed)
    _write_file(
        env_seed.site_packages / "marketplace/discovery/infrastructure/city_seed.json",
        b'{"cities":[]}\n',
    )
    _assert_fails_with(env_seed.run_venv(), "seed sha256")


def test_negative_uid_env_and_nonexistent_home_mutations(tmp_path: Path) -> None:
    env_uid = _build_synthetic_env(tmp_path / "uid", "marketplace")
    _assert_positive_baseline(env_uid)
    env_uid.uid = 10002
    _assert_fails_with(env_uid.run_venv(), "uid/gid")
    _assert_fails_with(env_uid.run_base_via_find_sh(), "uid/gid")

    env_var = _build_synthetic_env(tmp_path / "env", "marketplace")
    _assert_positive_baseline(env_var)
    env_var.env["PYTHONDONTWRITEBYTECODE"] = "0"
    _assert_fails_with(env_var.run_venv(), "env mismatch PYTHONDONTWRITEBYTECODE")

    env_home = _build_synthetic_env(tmp_path / "home", "marketplace")
    _assert_positive_baseline(env_home)
    (env_home.syn_root / "nonexistent").mkdir(mode=0o755)
    _assert_fails_with(env_home.run_venv(), "bad cwd/home")


# ---------------------------------------------------------------------------
# Slice 2 contract tests (probe_contracts.py + real inputs.extract())
# ---------------------------------------------------------------------------

EXPECTED_LOCKED_DEP_ORIGINS: dict[str, dict[str, str]] = {
    "marketplace": {
        "aio_pika": "aio_pika/__init__.py",
        "alembic": "alembic/__init__.py",
        "fastapi": "fastapi/__init__.py",
        "greenlet": "greenlet/__init__.py",
        "psycopg": "psycopg/__init__.py",
        "psycopg_binary": "psycopg_binary/__init__.py",
        "pydantic": "pydantic/__init__.py",
        "redis": "redis/__init__.py",
        "sqlalchemy": "sqlalchemy/__init__.py",
        "uvicorn": "uvicorn/__init__.py",
    },
    "notification": {
        "aio_pika": "aio_pika/__init__.py",
        "alembic": "alembic/__init__.py",
        "greenlet": "greenlet/__init__.py",
        "httpx": "httpx/__init__.py",
        "psycopg": "psycopg/__init__.py",
        "psycopg_binary": "psycopg_binary/__init__.py",
        "sqlalchemy": "sqlalchemy/__init__.py",
    },
    "telegram-gateway": {
        "aiogram": "aiogram/__init__.py",
        "httpx": "httpx/__init__.py",
        "pydantic": "pydantic/__init__.py",
        "redis": "redis/__init__.py",
    },
}


def _compose_module(name: str) -> ModuleType:
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    return importlib.import_module(name)


def _probe_contracts() -> ModuleType:
    return _compose_module("probe_contracts")


def _extract_committed_context(tmp_path: Path) -> Path:
    inputs = _compose_module("inputs")
    processes = _compose_module("processes")
    root = tmp_path / "extract"
    root.mkdir()
    env = inputs.environment(root)
    with processes.Supervisor() as runner:
        context, _config, _count = inputs.extract(runner, REPO_ROOT, root, env)
    return context


def _frame_payload(spec: dict[str, Any], payload: dict[str, Any]) -> bytes:
    line = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return f"{spec['begin_marker']}\n{line}\n{spec['end_marker']}\n".encode()


def _sample_spec_and_payload(
    probe: str, *, service: str = "marketplace"
) -> tuple[dict[str, Any], dict[str, Any]]:
    nonce = "1" * 32 if probe == "venv" else "2" * 32
    base_exe = f"{BASE_PREFIX}/bin/python3.14"
    common: dict[str, Any] = {
        "service": service,
        "probe": probe,
        "nonce": nonce,
        "begin_marker": f"BEGIN_{probe.upper()}_{nonce}",
        "end_marker": f"END_{probe.upper()}_{nonce}",
        "python_version": PYTHON_VERSION,
    }
    if probe == "base":
        spec = {
            **common,
            "expected_distributions": {},
            "forbidden_modules": ["marketplace", "pip", "ensurepip"],
        }
        payload = {
            "ok": True,
            "service": service,
            "probe": "base",
            "nonce": nonce,
            "python_version": PYTHON_VERSION,
            "base_prefix": BASE_PREFIX,
            "base_executable": base_exe,
            "base_canonical_paths": [base_exe],
            "physical_interpreter_count": 1,
            "distributions_count": 0,
            "forbidden_checked_count": 3,
            "installer_scans_clean": True,
        }
        return spec, payload
    is_db = service in {"marketplace", "notification"}
    has_seed = service == "marketplace"
    app_dirs = ["", "migrations", "migrations/versions"] if is_db else [""]
    app_files = (
        {
            "alembic.ini": "0" * 64,
            "migrations/env.py": "1" * 64,
            "migrations/versions/0011_listing_search_ordering.py": "2" * 64,
        }
        if is_db
        else {}
    )
    write_targets = list(BASE_WRITE_TARGETS)
    append_targets: list[str] = []
    if is_db:
        write_targets.append("/app/migrations/.probe-write-check")
        append_targets.append("/app/alembic.ini")
    spec = {
        **common,
        "expected_distributions": {service: "0.1.0", "redis": "8.2.0"},
        "forbidden_modules": ["pytest", "pip", "ensurepip"],
        "expected_env": dict(EXPECTED_ENV),
        "service_modules": {"pkg": "pkg/__init__.py"},
        "dependency_modules": {"redis": "redis/__init__.py"},
        "expected_app_dirs": app_dirs,
        "expected_app_files": app_files,
        "alembic_ini_required": is_db,
        "write_probe_targets": write_targets,
        "append_probe_targets": append_targets,
        "city_seed": (
            {
                "package": "marketplace.discovery.infrastructure",
                "resource": "city_seed.json",
                "rel_path": "marketplace/discovery/infrastructure/city_seed.json",
                "sha256": "a" * 64,
            }
            if has_seed
            else None
        ),
    }
    payload = {
        "ok": True,
        "service": service,
        "probe": "venv",
        "nonce": nonce,
        "python_version": PYTHON_VERSION,
        "base_prefix": BASE_PREFIX,
        "base_executable": base_exe,
        "base_canonical_paths": [base_exe],
        "physical_interpreter_count": 1,
        "distributions_count": 2,
        "service_modules_count": 1,
        "dependency_modules_count": 1,
        "forbidden_checked_count": 3,
        "write_probes_rejected": len(write_targets) + len(append_targets),
        "app_dirs_count": len(app_dirs),
        "app_files_count": len(app_files),
        "city_seed_verified": has_seed,
    }
    return spec, payload


def _mutate_schema_payload(payload: dict[str, Any], case: str) -> None:
    mutations: dict[str, tuple[str, Any]] = {
        "extra_key": ("unexpected_extra", 1),
        "bool_as_int": ("physical_interpreter_count", True),
        "ok_false": ("ok", False),
        "forged_nonce": ("nonce", "f" * 32),
        "wrong_distributions_count": ("distributions_count", 99),
        "wrong_app_files_count": ("app_files_count", 99),
        "wrong_city_seed_flag": ("city_seed_verified", False),
        "exe_outside_canonical": ("base_executable", f"{BASE_PREFIX}/bin/other"),
        "nonzero_base_dists": ("distributions_count", 1),
        "dirty_installers": ("installer_scans_clean", False),
    }
    if case == "missing_key":
        payload.pop("python_version")
        return
    key, value = mutations[case]
    payload[key] = value


_COMMITTED_SERVICE_SRC_ROOTS: tuple[tuple[str, str, str], ...] = (
    ("marketplace", "services/marketplace/src/", "marketplace"),
    ("notification", "services/notification/src/", "notification"),
    ("telegram-gateway", "services/telegram_gateway/src/", "telegram_gateway"),
)


def _committed_service_modules_from_git() -> dict[str, dict[str, str]]:
    roots = [f"{prefix}{pkg}" for _, prefix, pkg in _COMMITTED_SERVICE_SRC_ROOTS]
    cmd = [
        "git",
        "-C",
        str(REPO_ROOT),
        "ls-tree",
        "-r",
        "-z",
        "--name-only",
        "HEAD",
        "--",
        *roots,
    ]
    proc = subprocess.run(cmd, capture_output=True, check=True)
    entries = [item for item in proc.stdout.decode("utf-8").split("\0") if item]
    expected: dict[str, dict[str, str]] = {
        service: {} for service, _, _ in _COMMITTED_SERVICE_SRC_ROOTS
    }
    for service, prefix, pkg in _COMMITTED_SERVICE_SRC_ROOTS:
        pkg_prefix = f"{prefix}{pkg}/"
        for path in entries:
            if not path.startswith(pkg_prefix) or not path.endswith(".py"):
                continue
            rel_path = path.removeprefix(prefix)
            parts = rel_path.removesuffix(".py").split("/")
            assert "__pycache__" not in parts, path
            module = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
            assert module not in expected[service], (service, module, path)
            expected[service][module] = rel_path
    return expected


def test_contracts_committed_extract_distributions_modules_and_manifests(
    tmp_path: Path,
) -> None:
    contracts = _probe_contracts()
    lockfile = _compose_module("lockfile")
    context = _extract_committed_context(tmp_path)

    assert contracts.SERVICE_PACKAGES == {
        "marketplace": ("marketplace", "marketplace"),
        "notification": ("notification", "notification"),
        "telegram-gateway": ("telegram_gateway", "telegram_gateway"),
    }

    expected_dists = lockfile.expected_distributions(context)
    assert {svc: len(dists) for svc, dists in expected_dists.items()} == {
        "marketplace": 29,
        "notification": 21,
        "telegram-gateway": 24,
    }
    for db_service in ("marketplace", "notification"):
        assert expected_dists[db_service]["psycopg-binary"] == "3.3.10"
        assert expected_dists[db_service]["greenlet"] == "3.5.6"

    specs = contracts.build_probe_specs(context, expected_dists)
    assert set(specs) == {"marketplace", "notification", "telegram-gateway"}

    mp_venv = specs["marketplace"]["venv"]
    nt_venv = specs["notification"]["venv"]
    gw_venv = specs["telegram-gateway"]["venv"]

    expected_modules = _committed_service_modules_from_git()
    assert expected_modules["marketplace"]
    assert expected_modules["notification"]
    assert expected_modules["telegram-gateway"]
    assert mp_venv["service_modules"] == expected_modules["marketplace"]
    assert nt_venv["service_modules"] == expected_modules["notification"]
    assert gw_venv["service_modules"] == expected_modules["telegram-gateway"]
    assert mp_venv["service_modules"]["marketplace"] == "marketplace/__init__.py"
    assert "marketplace.__init__" not in mp_venv["service_modules"]
    assert (
        mp_venv["service_modules"]["marketplace.http.discovery"]
        == "marketplace/http/discovery.py"
    )
    assert (
        mp_venv["service_modules"]["marketplace.http.discovery_schemas"]
        == "marketplace/http/discovery_schemas.py"
    )
    assert (
        mp_venv["service_modules"]["marketplace.discovery.infrastructure"]
        == "marketplace/discovery/infrastructure/__init__.py"
    )
    detail_runner_mod = "marketplace.discovery.infrastructure.detail_runner"
    assert (
        mp_venv["service_modules"][detail_runner_mod]
        == "marketplace/discovery/infrastructure/detail_runner.py"
    )
    assert nt_venv["service_modules"]["notification"] == "notification/__init__.py"
    assert (
        nt_venv["service_modules"]["notification.__main__"]
        == "notification/__main__.py"
    )
    assert (
        gw_venv["service_modules"]["telegram_gateway"] == "telegram_gateway/__init__.py"
    )
    assert (
        gw_venv["service_modules"]["telegram_gateway.bot.app"]
        == "telegram_gateway/bot/app.py"
    )
    assert (
        gw_venv["service_modules"]["telegram_gateway.bot.__main__"]
        == "telegram_gateway/bot/__main__.py"
    )

    for service, expected_origins in EXPECTED_LOCKED_DEP_ORIGINS.items():
        assert specs[service]["venv"]["dependency_modules"] == expected_origins

    assert mp_venv["expected_app_dirs"] == ["", "migrations", "migrations/versions"]
    assert nt_venv["expected_app_dirs"] == ["", "migrations", "migrations/versions"]
    assert gw_venv["expected_app_dirs"] == [""]
    assert gw_venv["expected_app_files"] == {}
    assert mp_venv["alembic_ini_required"] is True
    assert nt_venv["alembic_ini_required"] is True
    assert gw_venv["alembic_ini_required"] is False
    assert (
        "migrations/versions/0011_listing_search_ordering.py"
        in mp_venv["expected_app_files"]
    )
    assert (
        "migrations/versions/0003_delivery_job_leases.py"
        in nt_venv["expected_app_files"]
    )
    assert "migrations/script.py.mako" not in mp_venv["expected_app_files"]
    assert "migrations/script.py.mako" not in nt_venv["expected_app_files"]

    committed_seed = (
        REPO_ROOT
        / "services/marketplace/src/marketplace/discovery/infrastructure/city_seed.json"
    )
    assert mp_venv["city_seed"] == {
        "package": "marketplace.discovery.infrastructure",
        "resource": "city_seed.json",
        "rel_path": "marketplace/discovery/infrastructure/city_seed.json",
        "sha256": _sha256(committed_seed.read_bytes()),
    }
    assert nt_venv["city_seed"] is None
    assert gw_venv["city_seed"] is None

    seen_nonces: set[str] = set()
    for service in ("marketplace", "notification", "telegram-gateway"):
        for probe in ("venv", "base"):
            spec = specs[service][probe]
            nonce = spec["nonce"]
            assert isinstance(nonce, str) and len(nonce) >= 32
            assert nonce not in seen_nonces
            seen_nonces.add(nonce)
            assert nonce in spec["begin_marker"] and nonce in spec["end_marker"]
            assert spec["python_version"] == PYTHON_VERSION
            assert {"pytest", "pip", "ensurepip"} <= set(spec["forbidden_modules"])
        assert specs[service]["base"]["expected_distributions"] == {}


@pytest.mark.parametrize(
    ("case", "service"),
    [
        ("marketplace_mako", "marketplace"),
        ("notification_mako", "notification"),
        ("marketplace_missing_head", "marketplace"),
        ("notification_missing_head", "notification"),
        ("app_symlink", "marketplace"),
        ("app_pycache", "marketplace"),
    ],
)
def test_contracts_reject_app_manifest_mutations(
    tmp_path: Path, case: str, service: str
) -> None:
    contracts = _probe_contracts()
    processes = _compose_module("processes")
    context = _extract_committed_context(tmp_path)

    if case == "marketplace_mako":
        _write_file(
            context / "services/marketplace/migrations/script.py.mako", b"${message}\n"
        )
    elif case == "notification_mako":
        _write_file(
            context / "services/notification/migrations/script.py.mako", b"${message}\n"
        )
    elif case == "marketplace_missing_head":
        (
            context
            / "services/marketplace/migrations/versions/0011_listing_search_ordering.py"
        ).unlink()
    elif case == "notification_missing_head":
        (
            context
            / "services/notification/migrations/versions/0003_delivery_job_leases.py"
        ).unlink()
    elif case == "app_symlink":
        os.symlink("env.py", context / "services/marketplace/migrations/link.py")
    elif case == "app_pycache":
        _write_file(
            context / "services/marketplace/migrations/__pycache__/env.pyc", b"pyc"
        )

    with pytest.raises(processes.Failure):
        contracts.build_app_manifest(context, service)


@pytest.mark.parametrize(
    "case", ["missing_seed", "symlink_seed", "missing_discovery_anchor"]
)
def test_contracts_reject_seed_and_service_module_mutations(
    tmp_path: Path, case: str
) -> None:
    contracts = _probe_contracts()
    processes = _compose_module("processes")
    context = _extract_committed_context(tmp_path)
    seed_file = (
        context
        / "services/marketplace/src/marketplace/discovery/infrastructure/city_seed.json"
    )

    if case == "missing_seed":
        seed_file.unlink()
        with pytest.raises(processes.Failure):
            contracts.build_city_seed_spec(context)
        return
    if case == "symlink_seed":
        target = tmp_path / "external_seed.json"
        _write_file(target, b"[]\n")
        seed_file.unlink()
        os.symlink(target, seed_file)
        with pytest.raises(processes.Failure):
            contracts.build_city_seed_spec(context)
        return
    (context / "services/marketplace/src/marketplace/http/discovery.py").unlink()
    with pytest.raises(processes.Failure):
        contracts.discover_service_modules(context, "marketplace")


def test_contracts_parse_probe_output_valid_schemas_and_legitimate_zeros() -> None:
    contracts = _probe_contracts()
    mp_spec, mp_payload = _sample_spec_and_payload("venv", service="marketplace")
    gw_spec, gw_payload = _sample_spec_and_payload("venv", service="telegram-gateway")
    base_spec, base_payload = _sample_spec_and_payload("base", service="marketplace")

    parsed_mp = contracts.parse_probe_output(
        _frame_payload(mp_spec, mp_payload), mp_spec
    )
    parsed_gw = contracts.parse_probe_output(
        _frame_payload(gw_spec, gw_payload), gw_spec
    )
    parsed_base = contracts.parse_probe_output(
        _frame_payload(base_spec, base_payload), base_spec
    )

    assert set(parsed_mp) == VENV_EXPECTED_KEYS
    assert set(parsed_gw) == VENV_EXPECTED_KEYS
    assert set(parsed_base) == BASE_EXPECTED_KEYS
    assert parsed_mp["city_seed_verified"] is True
    assert parsed_gw["app_files_count"] == 0
    assert parsed_gw["app_dirs_count"] == 1
    assert parsed_gw["city_seed_verified"] is False
    assert parsed_base["distributions_count"] == 0
    assert parsed_base["installer_scans_clean"] is True


@pytest.mark.parametrize(
    "case",
    [
        "leading_stray",
        "trailing_stray",
        "missing_terminal_newline",
        "extra_terminal_newline",
        "multiline_json",
        "duplicate_json_key",
    ],
)
def test_contracts_parse_probe_output_rejects_framing_and_duplicate_keys(
    case: str,
) -> None:
    contracts = _probe_contracts()
    processes = _compose_module("processes")
    spec, payload = _sample_spec_and_payload("venv", service="marketplace")
    valid = _frame_payload(spec, payload)

    if case == "leading_stray":
        raw = b"stray\n" + valid
    elif case == "trailing_stray":
        raw = valid + b"stray\n"
    elif case == "missing_terminal_newline":
        raw = valid.removesuffix(b"\n")
    elif case == "extra_terminal_newline":
        raw = valid + b"\n"
    elif case == "multiline_json":
        pretty = json.dumps(payload, indent=2)
        raw = f"{spec['begin_marker']}\n{pretty}\n{spec['end_marker']}\n".encode()
    else:
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        dup_body = '{"ok":true,' + body[1:]
        raw = f"{spec['begin_marker']}\n{dup_body}\n{spec['end_marker']}\n".encode()

    with pytest.raises(processes.Failure):
        contracts.parse_probe_output(raw, spec)


@pytest.mark.parametrize(
    ("probe", "case"),
    [
        ("venv", "missing_key"),
        ("venv", "extra_key"),
        ("venv", "bool_as_int"),
        ("venv", "ok_false"),
        ("venv", "forged_nonce"),
        ("venv", "wrong_distributions_count"),
        ("venv", "wrong_app_files_count"),
        ("venv", "wrong_city_seed_flag"),
        ("venv", "exe_outside_canonical"),
        ("base", "missing_key"),
        ("base", "extra_key"),
        ("base", "bool_as_int"),
        ("base", "nonzero_base_dists"),
        ("base", "dirty_installers"),
    ],
)
def test_contracts_parse_probe_output_rejects_schema_type_and_count_violations(
    probe: str, case: str
) -> None:
    contracts = _probe_contracts()
    processes = _compose_module("processes")
    spec, payload = _sample_spec_and_payload(probe, service="marketplace")
    _mutate_schema_payload(payload, case)

    with pytest.raises(processes.Failure):
        contracts.parse_probe_output(_frame_payload(spec, payload), spec)


def test_contracts_validate_service_pair_portable_identity_and_mismatches() -> None:
    contracts = _probe_contracts()
    processes = _compose_module("processes")
    _, venv_data = _sample_spec_and_payload("venv", service="marketplace")
    _, base_data = _sample_spec_and_payload("base", service="marketplace")

    # Portable canonical identity accepts hard-link aliases without cross-container inodes.
    hardlinks = [f"{BASE_PREFIX}/bin/python-a", f"{BASE_PREFIX}/bin/python-b"]
    venv_data["base_canonical_paths"] = list(hardlinks)
    base_data["base_canonical_paths"] = list(hardlinks)
    venv_data["base_executable"] = hardlinks[0]
    base_data["base_executable"] = hardlinks[0]
    contracts.validate_service_pair("marketplace", venv_data, base_data)

    for key, bad_value in (
        ("base_prefix", "/opt/python/cpython-3.14.99"),
        ("base_executable", f"{BASE_PREFIX}/bin/python-b"),
        ("base_canonical_paths", [hardlinks[0]]),
        ("python_version", "3.14.9"),
        ("nonce", venv_data["nonce"]),
        ("service", "notification"),
        ("probe", "venv"),
    ):
        broken = dict(base_data)
        broken[key] = bad_value
        with pytest.raises(processes.Failure):
            contracts.validate_service_pair("marketplace", venv_data, broken)


def test_contracts_parse_and_validate_synthetic_subprocess_outputs(
    tmp_path: Path,
) -> None:
    contracts = _probe_contracts()
    for subdir, service, alias_mode in (
        ("gw", "telegram-gateway", "symlink"),
        ("nt", "notification", "symlink"),
        ("mp_hl", "marketplace", "hardlink_no_version"),
    ):
        env = _build_synthetic_env(tmp_path / subdir, service, alias_mode=alias_mode)
        env.st_dev_override = 1001
        venv_proc = env.run_venv()
        assert venv_proc.returncode == 0, venv_proc.stderr.decode(
            "utf-8", errors="replace"
        )
        env.st_dev_override = 2002
        base_proc = env.run_base_via_find_sh()
        assert base_proc.returncode == 0, base_proc.stderr.decode(
            "utf-8", errors="replace"
        )
        venv_data = contracts.parse_probe_output(venv_proc.stdout, env.venv_spec)
        base_data = contracts.parse_probe_output(base_proc.stdout, env.base_spec)
        contracts.validate_service_pair(service, venv_data, base_data)


# ---------------------------------------------------------------------------
# Targeted regression tests for forbidden imports, canonical selection, and residue
# ---------------------------------------------------------------------------

REQUIRED_EXTRA_FORBIDDEN = frozenset(
    {"aiogram_dialog", "structlog", "loguru", "pytest_cov", "coverage"}
)


def test_i1_forbidden_modules_include_required_stack_and_coverage_tools(
    tmp_path: Path,
) -> None:
    contracts = _probe_contracts()
    lockfile = _compose_module("lockfile")
    context = _extract_committed_context(tmp_path)
    specs = contracts.build_probe_specs(
        context, lockfile.expected_distributions(context)
    )
    for service in ("marketplace", "notification", "telegram-gateway"):
        for probe in ("venv", "base"):
            forbid = set(specs[service][probe]["forbidden_modules"])
            assert REQUIRED_EXTRA_FORBIDDEN <= forbid, (
                f"missing forbidden modules in {service}/{probe}: "
                f"{sorted(REQUIRED_EXTRA_FORBIDDEN - forbid)}"
            )


@pytest.mark.parametrize(
    "mod_name",
    ["aiogram_dialog", "structlog", "loguru", "pytest_cov", "coverage"],
)
def test_i1_importable_prohibited_packages_without_dist_info_rejected(
    tmp_path: Path, mod_name: str
) -> None:
    contracts = _probe_contracts()
    env = _build_synthetic_env(tmp_path, "marketplace")
    env.venv_spec["forbidden_modules"] = list(
        contracts.FORBIDDEN_MODULES["marketplace"]
    )
    env.base_spec["forbidden_modules"] = sorted(
        {
            *contracts.FORBIDDEN_MODULES["marketplace"],
            *contracts.FORBIDDEN_MODULES["notification"],
            *contracts.FORBIDDEN_MODULES["telegram-gateway"],
        }
    )
    _assert_positive_baseline(env)

    # Importable package without .dist-info must fail both venv and base probes.
    _write_file(env.site_packages / mod_name / "__init__.py", b"PROHIBITED = True\n")
    _assert_fails_with(env.run_venv(), f"forbidden spec {mod_name}")

    base_pkg_dir = (tmp_path / "base_pkg").resolve()
    _write_file(base_pkg_dir / mod_name / "__init__.py", b"PROHIBITED = True\n")
    env.extra_sys_paths.append(str(base_pkg_dir))
    _assert_fails_with(env.run_base_via_find_sh(), f"forbidden spec {mod_name}")


def test_i2_mixed_versioned_unversioned_and_canonical_target_outside_bin(
    tmp_path: Path,
) -> None:
    # Mixed versioned + unversioned hard links inside bin/; venv points to unversioned.
    env_mix = _build_synthetic_env(tmp_path / "mixed", "marketplace")
    for name in ("python", "python3", "python3.14"):
        (env_mix.base_bin / name).unlink()
    (env_mix.venv_bin / "python").unlink()
    _write_exec_shim(env_mix.base_bin / "python-a", env_mix.shim_log)
    os.link(env_mix.base_bin / "python-a", env_mix.base_bin / "python3.14")
    os.symlink(
        f"../../python/{BASE_DIR_NAME}/bin/python-a", env_mix.venv_bin / "python"
    )
    venv_mix, base_mix = _assert_positive_baseline(env_mix)
    assert venv_mix["base_executable"] == f"{BASE_PREFIX}/bin/python3.14"
    assert base_mix["base_executable"] == f"{BASE_PREFIX}/bin/python3.14"
    assert env_mix.shim_log.read_text(encoding="utf-8").strip().endswith("/python3.14")

    # Canonical targets outside bin/ (in libexec/) still prefer versioned basename.
    env_lib = _build_synthetic_env(tmp_path / "libexec", "marketplace")
    for name in ("python", "python3", "python3.14"):
        (env_lib.base_bin / name).unlink()
    (env_lib.venv_bin / "python").unlink()
    libexec = env_lib.syn_root / f"opt/python/{BASE_DIR_NAME}/libexec"
    _ensure_dir_0755(libexec)
    _write_exec_shim(libexec / "python3.14", env_lib.shim_log)
    os.link(libexec / "python3.14", libexec / "python-a")
    os.symlink("../libexec/python-a", env_lib.base_bin / "python-a")
    os.symlink("../libexec/python3.14", env_lib.base_bin / "python")
    os.symlink(
        f"../../python/{BASE_DIR_NAME}/bin/python-a", env_lib.venv_bin / "python"
    )
    venv_lib, base_lib = _assert_positive_baseline(env_lib)
    expected_exe = f"{BASE_PREFIX}/libexec/python3.14"
    assert venv_lib["base_executable"] == expected_exe
    assert base_lib["base_executable"] == expected_exe
    assert venv_lib["base_canonical_paths"] == [
        f"{BASE_PREFIX}/libexec/python-a",
        expected_exe,
    ]
    assert env_lib.shim_log.read_text(encoding="utf-8").strip().endswith("/python3.14")


def test_i2_hidden_install_dir_aligned_between_shell_and_python(
    tmp_path: Path,
) -> None:
    env = _build_synthetic_env(tmp_path, "marketplace")
    _assert_positive_baseline(env)
    hidden_bin = env.syn_root / "opt/python/.hidden-cpython/bin"
    _write_exec_shim(hidden_bin / "python3.14", env.shim_log)
    assert env.run_base_via_find_sh().returncode != 0
    assert not env.shim_log.exists()
    _assert_fails_with(env.run_venv(), "expected single physical base interpreter")


def test_i2_newline_bearing_path_rejected_without_invoking_shim(
    tmp_path: Path,
) -> None:
    env = _build_synthetic_env(tmp_path, "marketplace")
    _assert_positive_baseline(env)
    os.link(env.base_bin / "python3.14", env.base_bin / "python-a\nfake")
    assert env.run_base_via_find_sh().returncode != 0
    assert not env.shim_log.exists()
    _assert_fails_with(env.run_venv(), "ambiguous")


def test_i2_trailing_newline_symlink_target_with_clean_sibling_rejected(
    tmp_path: Path,
) -> None:
    env = _build_synthetic_env(tmp_path, "marketplace")
    _assert_positive_baseline(env)
    for name in ("python", "python3", "python3.14"):
        (env.base_bin / name).unlink()
    (env.venv_bin / "python").unlink()

    libexec = env.syn_root / f"opt/python/{BASE_DIR_NAME}/libexec"
    _ensure_dir_0755(libexec)
    _write_exec_shim(libexec / "python3.14", env.shim_log)
    os.link(libexec / "python3.14", libexec / "python3.14\n")
    os.symlink("../libexec/python3.14\n", env.base_bin / "python")
    os.symlink(f"../../python/{BASE_DIR_NAME}/bin/python", env.venv_bin / "python")

    assert env.run_base_via_find_sh().returncode != 0
    assert not env.shim_log.exists()
    _assert_fails_with(env.run_venv(), "ambiguous")


def test_i2_final_canonical_revalidation_failure_aborts_before_shim(
    tmp_path: Path,
) -> None:
    env = _build_synthetic_env(tmp_path, "marketplace")
    for name in ("python", "python3"):
        (env.base_bin / name).unlink()
    _assert_positive_baseline(env)

    real_readlink = shutil.which("readlink")
    assert real_readlink is not None
    fake_bin = (tmp_path / "fake_bin").resolve()
    count_file = (tmp_path / "readlink.count").resolve()
    tampered = f"{env.syn_root}/opt/python/tampered"
    wrapper = (
        "#!/bin/sh\n"
        f'count=$(cat "{count_file}" 2>/dev/null || echo 0)\n'
        "count=$((count + 1))\n"
        f'printf "%s\\n" "$count" > "{count_file}"\n'
        'if [ "$count" -eq 1 ]; then\n'
        f'    exec "{real_readlink}" "$@"\n'
        "fi\n"
        f'printf "%s" "{tampered}"\n'
    )
    _write_file(fake_bin / "readlink", wrapper.encode("utf-8"), mode=0o755)

    proc = env.run_base_via_find_sh(shell_path_prefix=fake_bin)
    assert proc.returncode != 0
    assert not env.shim_log.exists()
    assert count_file.read_text(encoding="utf-8").strip() == "2"


def test_i2_zero_interpreters_rejected_in_shell_and_python(tmp_path: Path) -> None:
    env = _build_synthetic_env(tmp_path, "marketplace")
    _assert_positive_baseline(env)
    for name in ("python", "python3", "python3.14"):
        (env.base_bin / name).unlink()
    assert env.run_base_via_find_sh().returncode != 0
    assert not env.shim_log.exists()
    _assert_fails_with(env.run_venv(), "expected single physical base interpreter")


def _apply_i3_canonical_mutation(
    venv_data: dict[str, Any], base_data: dict[str, Any], case: str
) -> bool:
    bad_traversal = "/opt/python/../outside/python3.14"
    alias_ab = [f"{BASE_PREFIX}/bin/python-a", f"{BASE_PREFIX}/bin/python-b"]
    alias_ver = [f"{BASE_PREFIX}/bin/python-a", f"{BASE_PREFIX}/bin/python3.14"]
    single_cases: dict[str, dict[str, Any]] = {
        "traversal_component": {
            "base_executable": bad_traversal,
            "base_canonical_paths": [bad_traversal],
        },
        "noncanonical_double_slash": {
            "base_executable": f"/opt/python//{BASE_DIR_NAME}/bin/python3.14",
            "base_canonical_paths": [f"/opt/python//{BASE_DIR_NAME}/bin/python3.14"],
        },
        "dot_segment": {
            "base_executable": f"/opt/python/./{BASE_DIR_NAME}/bin/python3.14",
            "base_canonical_paths": [f"/opt/python/./{BASE_DIR_NAME}/bin/python3.14"],
        },
        "root_only_prefix": {"base_prefix": "/opt/python/"},
        "wrong_fallback_alias": {
            "base_canonical_paths": alias_ab,
            "base_executable": alias_ab[1],
        },
        "ignored_version_preference": {
            "base_canonical_paths": alias_ver,
            "base_executable": alias_ver[0],
        },
    }
    if case in single_cases:
        venv_data.update(single_cases[case])
        return False
    pair_update = (
        {"base_executable": bad_traversal, "base_canonical_paths": [bad_traversal]}
        if case == "matching_forged_pair_traversal"
        else {"base_canonical_paths": alias_ab, "base_executable": alias_ab[1]}
    )
    venv_data.update(pair_update)
    base_data.update(pair_update)
    return True


@pytest.mark.parametrize(
    "case",
    [
        "traversal_component",
        "noncanonical_double_slash",
        "dot_segment",
        "root_only_prefix",
        "wrong_fallback_alias",
        "ignored_version_preference",
        "matching_forged_pair_traversal",
        "matching_forged_pair_wrong_selection",
    ],
)
def test_i3_parse_and_pair_reject_noncanonical_and_contradictory_paths(
    case: str,
) -> None:
    contracts = _probe_contracts()
    processes = _compose_module("processes")
    venv_spec, venv_data = _sample_spec_and_payload("venv", service="marketplace")
    _, base_data = _sample_spec_and_payload("base", service="marketplace")
    is_pair_case = _apply_i3_canonical_mutation(venv_data, base_data, case)

    with pytest.raises(processes.Failure):
        if is_pair_case:
            contracts.validate_service_pair("marketplace", venv_data, base_data)
        else:
            contracts.parse_probe_output(
                _frame_payload(venv_spec, venv_data), venv_spec
            )


def test_i4_alternate_venv_site_packages_metadata_and_base_venv_app_wheels(
    tmp_path: Path,
) -> None:
    # Installer metadata in an alternate venv site-packages tree rejected by both.
    env_alt = _build_synthetic_env(tmp_path / "alt_sp", "marketplace")
    _assert_positive_baseline(env_alt)
    alt_sp = env_alt.syn_root / "opt/venv/lib/python3.13/site-packages"
    _write_dist_info(alt_sp, "pip", "25.0")
    _assert_fails_with(env_alt.run_venv(), "forbidden meta:")
    _assert_fails_with(env_alt.run_base_via_find_sh(), "forbidden meta:")

    # Base probe recursive scan catches wheel residue in /opt/venv and /app.
    env_venv_whl = _build_synthetic_env(tmp_path / "base_venv_whl", "marketplace")
    _assert_positive_baseline(env_venv_whl)
    _write_file(env_venv_whl.syn_root / "opt/venv/stray.whl", b"wheel\n")
    _assert_fails_with(env_venv_whl.run_base_via_find_sh(), "wheel file found")

    env_app_whl = _build_synthetic_env(tmp_path / "base_app_whl", "marketplace")
    _assert_positive_baseline(env_app_whl)
    _write_file(env_app_whl.app_dir / "stray.whl", b"wheel\n")
    _assert_fails_with(env_app_whl.run_base_via_find_sh(), "wheel file found")


@pytest.mark.parametrize(
    ("rel_path", "expected_msg"),
    [
        ("opt/venv/bin/pip3.alpha", "forbidden binary: pip3.alpha"),
        ("opt/venv/bin/wheel3.beta", "forbidden binary: wheel3.beta"),
    ],
)
def test_i4_suffixed_installer_binaries_rejected(
    tmp_path: Path, rel_path: str, expected_msg: str
) -> None:
    env = _build_synthetic_env(tmp_path, "marketplace")
    _assert_positive_baseline(env)
    _write_file(env.syn_root / rel_path, b"#!/bin/sh\n", mode=0o755)
    _assert_fails_with(env.run_venv(), expected_msg)
    _assert_fails_with(env.run_base_via_find_sh(), expected_msg)


def test_i4_symlink_to_allowed_root_itself_rejected(tmp_path: Path) -> None:
    env = _build_synthetic_env(tmp_path, "marketplace")
    _assert_positive_baseline(env)
    os.symlink("../../python", env.venv_bin / "root-link")
    _assert_fails_with(env.run_venv(), "escape /opt/venv/bin/root-link")


def test_i4_symlinked_alternate_site_packages_with_pip_metadata_rejected(
    tmp_path: Path,
) -> None:
    env = _build_synthetic_env(tmp_path, "marketplace")
    _assert_positive_baseline(env)
    hidden_store = env.syn_root / "opt/venv/lib/python3.13/hidden_pkgs"
    _write_dist_info(hidden_store, "pip", "25.0")
    os.symlink("hidden_pkgs", env.syn_root / "opt/venv/lib/python3.13/site-packages")
    _assert_fails_with(env.run_venv(), "forbidden meta: pip-25.0.dist-info")
    _assert_fails_with(env.run_base_via_find_sh(), "forbidden meta: pip-25.0.dist-info")


def test_i4_unreadable_non_anchor_source_dir_fails_closed(tmp_path: Path) -> None:
    contracts = _probe_contracts()
    processes = _compose_module("processes")
    context = _extract_committed_context(tmp_path)
    unreadable = context / "services/marketplace/src/marketplace/discovery/domain"
    assert unreadable.is_dir()
    unreadable.chmod(0o000)
    try:
        with pytest.raises(processes.Failure):
            contracts.discover_service_modules(context, "marketplace")
    finally:
        unreadable.chmod(0o755)


def test_i5_service_module_shadow_and_independent_missing_extra(
    tmp_path: Path,
) -> None:
    # External sys.path shadow of a service package imports wrong origin.
    env_ext = _build_synthetic_env(tmp_path / "shadow_ext", "marketplace")
    _assert_positive_baseline(env_ext)
    shadow_root = (tmp_path / "shadow_pkg").resolve()
    _write_file(shadow_root / "marketplace/__init__.py", b"VALUE = 2\n")
    env_ext.prepend_sys_paths.append(str(shadow_root))
    _assert_fails_with(env_ext.run_venv(), "wrong origin marketplace")

    # Same-site-packages submodule structural shadow imports wrong relative origin.
    env_sub = _build_synthetic_env(tmp_path / "shadow_sub", "marketplace")
    _assert_positive_baseline(env_sub)
    (env_sub.site_packages / "marketplace/http/discovery.py").unlink()
    _write_file(
        env_sub.site_packages / "marketplace/http/discovery/__init__.py",
        b"VALUE = 2\n",
    )
    _assert_fails_with(env_sub.run_venv(), "wrong origin marketplace.http.discovery")

    # Independent missing activated extra (without replacement) fails dist check.
    env_extra = _build_synthetic_env(tmp_path / "missing_extra", "marketplace")
    _assert_positive_baseline(env_extra)
    extra_dist = env_extra.site_packages / "psycopg_binary-3.3.10.dist-info"
    for item in extra_dist.iterdir():
        item.unlink()
    extra_dist.rmdir()
    _assert_fails_with(env_extra.run_venv(), "distributions mismatch")


# ---------------------------------------------------------------------------
# B1 prerequisite: genuine CPython startup locale-coercion regression suite
# ---------------------------------------------------------------------------

_B1_COERCED_LC_CTYPE: tuple[str, str] = ("C.UTF-8", "C.utf8")
_B1_MAX_INITIAL_ENV_BYTES = 65536
_B1_BOUNDED_READ_SIZE = 65537
_B1_DIRECT_TIMEOUT = 15
_B1_FULL_TIMEOUT = 20
_B1_ENV_RESET_BLOCK = '\nos.environ.clear()\nos.environ.update(_cfg["env"])\n'

_B1_FULL_DIAG_SNIPPET = r"""
import platform as _b1_platform

with _orig_open("/proc/self/environ", "rb") as _b1_fh:
    _b1_raw = _b1_fh.read()
_b1_initial: dict[str, str] = {}
for _b1_entry in _b1_raw.split(b"\x00"):
    if not _b1_entry:
        continue
    _b1_k, _b1_sep, _b1_v = _b1_entry.partition(b"=")
    if _b1_sep:
        _b1_initial[_b1_k.decode("utf-8", errors="surrogateescape")] = (
            _b1_v.decode("utf-8", errors="surrogateescape")
        )
with _orig_open(_B1_DIAG_PATH, "w", encoding="utf-8") as _b1_dfh:
    json.dump(
        {
            "python_implementation": _b1_platform.python_implementation(),
            "python_version": _b1_platform.python_version(),
            "isolated": sys.flags.isolated,
            "dont_write_bytecode": sys.flags.dont_write_bytecode,
            "initial_has_lc_ctype": "LC_CTYPE" in _b1_initial,
            "initial_lc_ctype": _b1_initial.get("LC_CTYPE"),
            "observed_lc_ctype": os.environ.get("LC_CTYPE"),
        },
        _b1_dfh,
    )
"""

_B1_DIRECT_CHILD_RUNNER = r"""
import ast
import builtins
import errno
import json
import os
import pathlib
import platform
import sys

_orig_open = builtins.open
_orig_lexists = os.path.lexists
_cfg = json.loads(pathlib.Path(_B1_CFG_PATH).read_text(encoding="utf-8"))
_script_text = pathlib.Path(_cfg["script_path"]).read_text(encoding="utf-8")

with _orig_open("/proc/self/environ", "rb") as _fh:
    _raw_proc = _fh.read()

_initial_proc: dict[str, str] = {}
for _entry in _raw_proc.split(b"\x00"):
    if not _entry:
        continue
    _k, _sep, _v = _entry.partition(b"=")
    if _sep:
        _initial_proc[_k.decode("utf-8", errors="surrogateescape")] = (
            _v.decode("utf-8", errors="surrogateescape")
        )

_read_sizes: list[int | None] = []
_diag: dict[str, object] = {
    "python_implementation": platform.python_implementation(),
    "python_version": platform.python_version(),
    "isolated": sys.flags.isolated,
    "dont_write_bytecode": sys.flags.dont_write_bytecode,
    "initial_has_lc_ctype": "LC_CTYPE" in _initial_proc,
    "initial_lc_ctype": _initial_proc.get("LC_CTYPE"),
    "observed_lc_ctype": os.environ.get("LC_CTYPE"),
    "swapped_to": None,
    "read_sizes": _read_sizes,
}

for _k, _v in _cfg["pre_capture_env"].items():
    if _v is None:
        os.environ.pop(_k, None)
    else:
        os.environ[_k] = _v

_tree = ast.parse(_script_text, filename="venv_probe.py")
assert _tree.body, "empty VENV_SCRIPT"
_last = _tree.body[-1]
assert (
    isinstance(_last, ast.Expr)
    and isinstance(_last.value, ast.Call)
    and isinstance(_last.value.func, ast.Name)
    and _last.value.func.id == "main"
), "unexpected VENV_SCRIPT tail"
_tree.body.pop()

_ns: dict[str, object] = {"__name__": "__b1_probe__"}
exec(compile(_tree, "venv_probe.py", "exec"), _ns)

if _cfg["post_capture_swap_alias"]:
    _cur = os.environ.get("LC_CTYPE")
    assert _cur in ("C.UTF-8", "C.utf8"), f"uncoerced LC_CTYPE: {_cur!r}"
    _opp = "C.utf8" if _cur == "C.UTF-8" else "C.UTF-8"
    os.environ["LC_CTYPE"] = _opp
    _diag["swapped_to"] = _opp

for _k, _v in _cfg["post_capture_env"].items():
    if _v is None:
        os.environ.pop(_k, None)
    else:
        os.environ[_k] = _v

_proc_fault = _cfg["proc_fault"]
if _proc_fault is not None:
    _mode = _proc_fault["mode"]
    _payload_bytes = (
        pathlib.Path(_proc_fault["payload_file"]).read_bytes()
        if _mode == "payload_file"
        else b""
    )
    if _proc_fault.get("sync_hostname"):
        for _item in _payload_bytes[:-1].split(b"\x00"):
            _hk, _hsep, _hv = _item.partition(b"=")
            if _hsep and _hk == b"HOSTNAME":
                os.environ["HOSTNAME"] = _hv.decode("utf-8")
                break

    class _SpyReader:
        def __init__(self, data: bytes) -> None:
            self._data = data
            self._pos = 0

        def __enter__(self) -> "_SpyReader":
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def read(self, size: int | None = -1) -> bytes:
            _read_sizes.append(size)
            if size is None or size < 0:
                chunk = self._data[self._pos :]
                self._pos = len(self._data)
                return chunk
            chunk = self._data[self._pos : self._pos + size]
            self._pos += len(chunk)
            return chunk

    class _FailingReader:
        def __init__(self, detail: str) -> None:
            self._detail = detail

        def __enter__(self) -> "_FailingReader":
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def read(self, size: int | None = -1) -> bytes:
            _read_sizes.append(size)
            raise OSError(errno.EIO, self._detail)

    def _wrap_proc_open(file: object, *args: object, **kwargs: object) -> object:
        if not isinstance(file, int) and os.fspath(file) == "/proc/self/environ":
            if _mode == "open_eacces":
                raise PermissionError(errno.EACCES, _proc_fault["detail"])
            if _mode == "open_enoent":
                raise FileNotFoundError(errno.ENOENT, _proc_fault["detail"])
            if _mode == "read_eio":
                return _FailingReader(_proc_fault["detail"])
            if _mode == "payload_file":
                return _SpyReader(_payload_bytes)
            raise AssertionError(f"unknown proc_fault mode: {_mode!r}")
        return _orig_open(file, *args, **kwargs)

    builtins.open = _wrap_proc_open

os.getcwd = lambda: "/app"
os.path.lexists = (
    lambda p: False if os.fspath(p) == "/nonexistent" else _orig_lexists(p)
)

try:
    _check_fn = _ns["_check_env"]
    assert callable(_check_fn)
    _check_fn(_cfg["expected_env"])
finally:
    with _orig_open(_cfg["diag_path"], "w", encoding="utf-8") as _dfh:
        json.dump(_diag, _dfh)
"""


def _committed_python_pin() -> str:
    return (REPO_ROOT / ".python-version").read_text(encoding="utf-8").strip()


def _encode_initial_env(mapping: dict[str, str]) -> bytes:
    return b"".join(f"{key}={value}\x00".encode() for key, value in mapping.items())


def _assert_pinned_child_identity(diag: dict[str, Any]) -> None:
    assert diag["python_implementation"] == "CPython"
    assert diag["python_version"] == _committed_python_pin()
    assert diag["isolated"] == 1
    assert diag["dont_write_bytecode"] == 1


def _assert_sanitized_failure(
    proc: subprocess.CompletedProcess[bytes],
    expected_msg: str,
    *,
    forbidden_sentinels: tuple[str, ...] = (),
) -> None:
    assert proc.returncode != 0, f"expected failure {expected_msg!r}, got rc=0"
    assert proc.stdout == b"", f"expected empty stdout, got {proc.stdout!r}"
    stderr = proc.stderr.decode("utf-8")
    expected_line = f"{expected_msg}\n"
    assert stderr == expected_line, (
        f"expected exact stderr {expected_line!r}, got {stderr!r}"
    )
    for sentinel in forbidden_sentinels:
        assert sentinel, "forbidden_sentinels must contain only non-empty sentinels"
        assert sentinel not in stderr
        assert sentinel.encode("utf-8") not in proc.stdout


def _run_b1_direct(
    tmp_path: Path,
    child_env: dict[str, str],
    *,
    expected_env: dict[str, str] | None = None,
    pre_capture_env: dict[str, str | None] | None = None,
    post_capture_env: dict[str, str | None] | None = None,
    post_capture_swap_alias: bool = False,
    proc_fault: dict[str, Any] | None = None,
) -> tuple[subprocess.CompletedProcess[bytes], dict[str, Any]]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    mod = _probe_scripts()
    script_path = tmp_path / "venv_probe.py"
    script_path.write_text(mod.VENV_SCRIPT, encoding="utf-8")
    diag_path = tmp_path / "b1_diag.json"
    cfg_path = tmp_path / "b1_cfg.json"
    cfg = {
        "script_path": str(script_path),
        "diag_path": str(diag_path),
        "expected_env": (
            dict(EXPECTED_ENV) if expected_env is None else dict(expected_env)
        ),
        "pre_capture_env": {} if pre_capture_env is None else dict(pre_capture_env),
        "post_capture_env": {} if post_capture_env is None else dict(post_capture_env),
        "post_capture_swap_alias": post_capture_swap_alias,
        "proc_fault": proc_fault,
    }
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    runner = f"_B1_CFG_PATH = {str(cfg_path)!r}\n{_B1_DIRECT_CHILD_RUNNER}"
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", runner],
        env=dict(child_env),
        cwd=tmp_path,
        capture_output=True,
        check=False,
        timeout=_B1_DIRECT_TIMEOUT,
    )
    assert diag_path.is_file(), (
        f"missing diag file; rc={proc.returncode}, "
        f"stderr={proc.stderr.decode('utf-8', errors='replace')!r}"
    )
    diag = json.loads(diag_path.read_text(encoding="utf-8"))
    assert isinstance(diag, dict)
    return proc, diag


def _derive_non_resetting_bootstrap() -> str:
    assert _HARNESS_BOOTSTRAP.count(_B1_ENV_RESET_BLOCK) == 1
    derived = _HARNESS_BOOTSTRAP.replace(_B1_ENV_RESET_BLOCK, _B1_FULL_DIAG_SNIPPET, 1)
    assert "os.environ.clear" not in derived
    assert "os.environ.update" not in derived
    return derived


def _run_b1_full_venv(
    env: SyntheticEnv,
    child_env: dict[str, str],
    diag_name: str,
) -> tuple[subprocess.CompletedProcess[bytes], dict[str, Any]]:
    mod = _probe_scripts()
    script_path = env.work_dir / "venv_probe.py"
    script_path.write_text(mod.VENV_SCRIPT, encoding="utf-8")
    cfg_path = env._harness_config(
        probe="venv", script_path=script_path, script_name="venv_probe.py"
    )
    diag_path = env.work_dir / diag_name
    derived = _derive_non_resetting_bootstrap()
    bootstrap = (
        f"_HARNESS_CFG_PATH = {str(cfg_path)!r}\n"
        f"_B1_DIAG_PATH = {str(diag_path)!r}\n"
        f"{derived}"
    )
    payload = json.dumps(env.venv_spec).encode("utf-8")
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", bootstrap],
        input=payload,
        env=dict(child_env),
        cwd=env.work_dir,
        capture_output=True,
        check=False,
        timeout=_B1_FULL_TIMEOUT,
    )
    assert diag_path.is_file(), (
        f"missing full-script diag file; rc={proc.returncode}, "
        f"stderr={proc.stderr.decode('utf-8', errors='replace')!r}"
    )
    diag = json.loads(diag_path.read_text(encoding="utf-8"))
    assert isinstance(diag, dict)
    return proc, diag


@pytest.mark.parametrize(
    "extra_env",
    [
        {},
        {"HOSTNAME": "ci-probe-1", "HOME": "/nonexistent"},
        {"HOSTNAME": "ci-probe-2"},
    ],
)
def test_b1_genuine_startup_coercion_passes_without_env_reset(
    tmp_path: Path, extra_env: dict[str, str]
) -> None:
    proc, diag = _run_b1_direct(tmp_path, {**EXPECTED_ENV, **extra_env})
    _assert_pinned_child_identity(diag)
    assert diag["initial_has_lc_ctype"] is False
    assert diag["observed_lc_ctype"] in _B1_COERCED_LC_CTYPE
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    assert proc.stdout == b""
    assert proc.stderr == b""


@pytest.mark.parametrize("spelling", ["C.UTF-8", "C.utf8"])
def test_b1_synthetic_positive_accepts_each_allowlisted_locale_spelling(
    tmp_path: Path, spelling: str
) -> None:
    proc, diag = _run_b1_direct(
        tmp_path,
        dict(EXPECTED_ENV),
        pre_capture_env={"LC_CTYPE": spelling},
    )
    _assert_pinned_child_identity(diag)
    assert diag["initial_has_lc_ctype"] is False
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    assert proc.stdout == b""
    assert proc.stderr == b""


@pytest.mark.parametrize(
    "supplied",
    [
        "C.UTF-8",
        "C.utf8",
        "C",
        "POSIX",
        "",
        "en_US.UTF-8",
        "UTF-8",
        "invalid-locale-sentinel",
    ],
)
def test_b1_genuine_injected_lc_ctype_rejected_by_observed_outcome(
    tmp_path: Path, supplied: str
) -> None:
    proc, diag = _run_b1_direct(tmp_path, {**EXPECTED_ENV, "LC_CTYPE": supplied})
    _assert_pinned_child_identity(diag)
    assert diag["initial_has_lc_ctype"] is True
    assert diag["initial_lc_ctype"] == supplied
    expected_msg = (
        "injected LC_CTYPE"
        if diag["observed_lc_ctype"] in _B1_COERCED_LC_CTYPE
        else "unexpected LC_CTYPE"
    )
    sentinels = (supplied,) if len(supplied) > 1 else ()
    _assert_sanitized_failure(proc, expected_msg, forbidden_sentinels=sentinels)


def test_b1_genuine_c_locale_injection_transforms_and_fails_as_injected(
    tmp_path: Path,
) -> None:
    proc, diag = _run_b1_direct(tmp_path, {**EXPECTED_ENV, "LC_CTYPE": "C"})
    _assert_pinned_child_identity(diag)
    assert diag["initial_has_lc_ctype"] is True
    assert diag["initial_lc_ctype"] == "C"
    assert diag["observed_lc_ctype"] in _B1_COERCED_LC_CTYPE
    _assert_sanitized_failure(proc, "injected LC_CTYPE")


@pytest.mark.parametrize(
    ("overrides", "expected_msg", "sentinels"),
    [
        ({"LANG": "C.UTF-8"}, "unexpected env var", ("C.UTF-8",)),
        ({"LC_ALL": "C.UTF-8"}, "unexpected env var", ("C.UTF-8",)),
        ({"PYTHONCOERCECLOCALE": "0"}, "unexpected env var", ("PYTHONCOERCECLOCALE",)),
        (
            {"EXTRA_VAR": "secret-extra-sentinel"},
            "unexpected env var",
            ("EXTRA_VAR", "secret-extra-sentinel"),
        ),
        ({"LD_PRELOAD": ""}, "unexpected env var", ("LD_PRELOAD",)),
        ({"HOME": "/tmp"}, "unexpected HOME", ("/tmp",)),
        (
            {"PYTHONUNBUFFERED": "sentinel-bad-unbuffered"},
            "env mismatch PYTHONUNBUFFERED",
            ("sentinel-bad-unbuffered",),
        ),
    ],
)
def test_b1_genuine_initial_env_rejects_disallowed_or_mismatched_vars(
    tmp_path: Path,
    overrides: dict[str, str],
    expected_msg: str,
    sentinels: tuple[str, ...],
) -> None:
    proc, diag = _run_b1_direct(tmp_path, {**EXPECTED_ENV, **overrides})
    _assert_pinned_child_identity(diag)
    _assert_sanitized_failure(proc, expected_msg, forbidden_sentinels=sentinels)


def test_b1_post_startup_nonempty_ld_preload_rejected_without_exec(
    tmp_path: Path,
) -> None:
    sentinel = "synthetic-ld-preload-sentinel"
    proc, diag = _run_b1_direct(
        tmp_path,
        dict(EXPECTED_ENV),
        post_capture_env={"LD_PRELOAD": sentinel},
    )
    _assert_pinned_child_identity(diag)
    assert diag["initial_has_lc_ctype"] is False
    _assert_sanitized_failure(
        proc, "unexpected env var", forbidden_sentinels=("LD_PRELOAD", sentinel)
    )


@pytest.mark.parametrize(
    "bad_value",
    ["en_US.UTF-8", "UTF-8", "C", "POSIX", "", "invalid-post-capture-sentinel"],
)
def test_b1_post_capture_invalid_lc_ctype_deterministically_rejected(
    tmp_path: Path, bad_value: str
) -> None:
    proc, diag = _run_b1_direct(
        tmp_path,
        dict(EXPECTED_ENV),
        post_capture_env={"LC_CTYPE": bad_value},
    )
    _assert_pinned_child_identity(diag)
    assert diag["initial_has_lc_ctype"] is False
    assert diag["observed_lc_ctype"] in _B1_COERCED_LC_CTYPE
    sentinels = (bad_value,) if len(bad_value) > 1 else ()
    _assert_sanitized_failure(
        proc, "unexpected LC_CTYPE", forbidden_sentinels=sentinels
    )


def test_b1_post_capture_genuine_alias_substitution_rejected(tmp_path: Path) -> None:
    proc, diag = _run_b1_direct(
        tmp_path, dict(EXPECTED_ENV), post_capture_swap_alias=True
    )
    _assert_pinned_child_identity(diag)
    assert diag["initial_has_lc_ctype"] is False
    assert diag["observed_lc_ctype"] in _B1_COERCED_LC_CTYPE
    swapped = diag["swapped_to"]
    assert isinstance(swapped, str) and swapped in _B1_COERCED_LC_CTYPE
    assert swapped != diag["observed_lc_ctype"]
    _assert_sanitized_failure(
        proc,
        "LC_CTYPE changed after startup",
        forbidden_sentinels=(swapped,),
    )


@pytest.mark.parametrize(
    ("start_val", "end_val"),
    [("C.UTF-8", "C.utf8"), ("C.utf8", "C.UTF-8")],
)
def test_b1_post_capture_synthetic_alias_substitution_rejected(
    tmp_path: Path, start_val: str, end_val: str
) -> None:
    proc, diag = _run_b1_direct(
        tmp_path,
        dict(EXPECTED_ENV),
        pre_capture_env={"LC_CTYPE": start_val},
        post_capture_env={"LC_CTYPE": end_val},
    )
    _assert_pinned_child_identity(diag)
    _assert_sanitized_failure(
        proc,
        "LC_CTYPE changed after startup",
        forbidden_sentinels=(start_val, end_val),
    )


def test_b1_post_capture_removal_and_insertion_rejected(tmp_path: Path) -> None:
    (tmp_path / "removal").mkdir()
    proc_rm, diag_rm = _run_b1_direct(
        tmp_path / "removal",
        dict(EXPECTED_ENV),
        post_capture_env={"LC_CTYPE": None},
    )
    _assert_pinned_child_identity(diag_rm)
    assert diag_rm["initial_has_lc_ctype"] is False
    assert diag_rm["observed_lc_ctype"] in _B1_COERCED_LC_CTYPE
    _assert_sanitized_failure(proc_rm, "LC_CTYPE changed after startup")

    (tmp_path / "insertion").mkdir()
    proc_ins, diag_ins = _run_b1_direct(
        tmp_path / "insertion",
        dict(EXPECTED_ENV),
        pre_capture_env={"LC_CTYPE": None},
        post_capture_env={"LC_CTYPE": "C.UTF-8"},
    )
    _assert_pinned_child_identity(diag_ins)
    _assert_sanitized_failure(
        proc_ins,
        "LC_CTYPE changed after startup",
        forbidden_sentinels=("C.UTF-8",),
    )


@pytest.mark.parametrize(
    ("key", "value", "sentinels"),
    [
        ("HOSTNAME", "tampered-host-sentinel", ("tampered-host-sentinel",)),
        ("HOME", "/nonexistent", ("/nonexistent",)),
    ],
)
def test_b1_post_capture_optional_key_drift_rejected(
    tmp_path: Path, key: str, value: str, sentinels: tuple[str, ...]
) -> None:
    proc, diag = _run_b1_direct(
        tmp_path,
        dict(EXPECTED_ENV),
        post_capture_env={key: value},
    )
    _assert_pinned_child_identity(diag)
    assert diag["initial_has_lc_ctype"] is False
    assert diag["observed_lc_ctype"] in _B1_COERCED_LC_CTYPE
    _assert_sanitized_failure(
        proc, "initial env mismatch", forbidden_sentinels=sentinels
    )


def test_b1_parser_size_boundary_and_bounded_read_spy(tmp_path: Path) -> None:
    base = _encode_initial_env(EXPECTED_ENV)
    sentinel = "host-boundary-sentinel-"

    for total_len, expect_pass in (
        (_B1_MAX_INITIAL_ENV_BYTES, True),
        (_B1_MAX_INITIAL_ENV_BYTES + 1, False),
    ):
        case_dir = tmp_path / f"size_{total_len}"
        case_dir.mkdir()
        pad_len = total_len - len(base) - len(b"HOSTNAME=") - 1
        assert pad_len > len(sentinel)
        hostname_val = sentinel + ("h" * (pad_len - len(sentinel)))
        payload = base + f"HOSTNAME={hostname_val}\x00".encode()
        assert len(payload) == total_len
        payload_path = case_dir / "proc_environ.bin"
        payload_path.write_bytes(payload)

        proc, diag = _run_b1_direct(
            case_dir,
            dict(EXPECTED_ENV),
            proc_fault={
                "mode": "payload_file",
                "payload_file": str(payload_path),
                "sync_hostname": True,
            },
        )
        _assert_pinned_child_identity(diag)
        assert diag["read_sizes"] == [_B1_BOUNDED_READ_SIZE]
        if expect_pass:
            assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
            assert proc.stdout == b""
            assert proc.stderr == b""
        else:
            _assert_sanitized_failure(
                proc, "invalid initial env", forbidden_sentinels=(sentinel,)
            )


@pytest.mark.parametrize(
    ("case", "extra_bytes", "expected_msg", "sentinels"),
    [
        (
            "duplicate_identical",
            b"PYTHONUNBUFFERED=1\x00",
            "duplicate initial env key",
            ("PYTHONUNBUFFERED",),
        ),
        (
            "duplicate_conflicting",
            b"PYTHONUNBUFFERED=dup-conflict-sentinel\x00",
            "duplicate initial env key",
            ("dup-conflict-sentinel",),
        ),
        (
            "hidden_extra_var",
            b"HIDDEN_EXTRA=secret-hidden-sentinel\x00",
            "initial env mismatch",
            ("HIDDEN_EXTRA", "secret-hidden-sentinel"),
        ),
        (
            "stray_trailing_nul",
            b"\x00",
            "invalid initial env",
            (),
        ),
        (
            "missing_equals",
            b"NOEQUALS_SENTINEL\x00",
            "invalid initial env",
            ("NOEQUALS_SENTINEL",),
        ),
        (
            "empty_key",
            b"=empty-key-sentinel\x00",
            "invalid initial env",
            ("empty-key-sentinel",),
        ),
        (
            "invalid_utf8",
            b"HOSTNAME=bad\xffutf8-sentinel\x00",
            "invalid initial env",
            ("utf8-sentinel",),
        ),
    ],
)
def test_b1_parser_rejects_malformed_duplicate_and_extra_initial_env(
    tmp_path: Path,
    case: str,
    extra_bytes: bytes,
    expected_msg: str,
    sentinels: tuple[str, ...],
) -> None:
    payload_path = tmp_path / f"{case}.bin"
    payload_path.write_bytes(_encode_initial_env(EXPECTED_ENV) + extra_bytes)
    proc, diag = _run_b1_direct(
        tmp_path,
        dict(EXPECTED_ENV),
        proc_fault={"mode": "payload_file", "payload_file": str(payload_path)},
    )
    _assert_pinned_child_identity(diag)
    assert diag["read_sizes"] == [_B1_BOUNDED_READ_SIZE]
    _assert_sanitized_failure(proc, expected_msg, forbidden_sentinels=sentinels)


@pytest.mark.parametrize(
    ("case", "raw_payload", "expected_msg", "sentinels"),
    [
        (
            "changed_expected_value",
            _encode_initial_env(
                {**EXPECTED_ENV, "PYTHONUNBUFFERED": "changed-expected-sentinel"}
            ),
            "initial env mismatch",
            ("changed-expected-sentinel",),
        ),
        (
            "missing_trailing_nul",
            _encode_initial_env(EXPECTED_ENV)[:-1],
            "invalid initial env",
            (),
        ),
        ("empty_bytes", b"", "invalid initial env", ()),
        ("single_nul", b"\x00", "invalid initial env", ()),
    ],
)
def test_b1_parser_rejects_truncated_empty_and_changed_expected_initial_env(
    tmp_path: Path,
    case: str,
    raw_payload: bytes,
    expected_msg: str,
    sentinels: tuple[str, ...],
) -> None:
    payload_path = tmp_path / f"{case}.bin"
    payload_path.write_bytes(raw_payload)
    proc, diag = _run_b1_direct(
        tmp_path,
        dict(EXPECTED_ENV),
        proc_fault={"mode": "payload_file", "payload_file": str(payload_path)},
    )
    _assert_pinned_child_identity(diag)
    assert diag["read_sizes"] == [_B1_BOUNDED_READ_SIZE]
    _assert_sanitized_failure(proc, expected_msg, forbidden_sentinels=sentinels)


@pytest.mark.parametrize(
    ("mode", "detail", "expected_reads"),
    [
        ("open_eacces", "sentinel-open-eacces", []),
        ("open_enoent", "sentinel-open-enoent", []),
        ("read_eio", "sentinel-read-eio", [_B1_BOUNDED_READ_SIZE]),
    ],
)
def test_b1_parser_fails_closed_on_open_and_read_oserrors(
    tmp_path: Path, mode: str, detail: str, expected_reads: list[int]
) -> None:
    proc, diag = _run_b1_direct(
        tmp_path,
        dict(EXPECTED_ENV),
        proc_fault={"mode": mode, "detail": detail},
    )
    _assert_pinned_child_identity(diag)
    assert diag["read_sizes"] == expected_reads
    _assert_sanitized_failure(
        proc, "unreadable initial env", forbidden_sentinels=(detail,)
    )


@pytest.mark.parametrize(
    ("case_name", "extra_env"),
    [
        ("clean", {}),
        (
            "runtime_hostname_home",
            {"HOSTNAME": "ci-probe-full", "HOME": "/nonexistent"},
        ),
    ],
)
def test_b1_full_script_main_passes_with_genuine_startup_coercion(
    tmp_path: Path, case_name: str, extra_env: dict[str, str]
) -> None:
    contracts = _probe_contracts()
    env = _build_synthetic_env(tmp_path / case_name, "marketplace")
    proc, diag = _run_b1_full_venv(
        env, {**EXPECTED_ENV, **extra_env}, f"diag_{case_name}.json"
    )
    _assert_pinned_child_identity(diag)
    assert diag["initial_has_lc_ctype"] is False
    assert diag["observed_lc_ctype"] in _B1_COERCED_LC_CTYPE
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    assert proc.stderr == b""

    parsed = _parse_framed_json(
        proc.stdout,
        env.venv_spec["begin_marker"],
        env.venv_spec["end_marker"],
    )
    contract_parsed = contracts.parse_probe_output(proc.stdout, env.venv_spec)
    assert parsed == contract_parsed
    assert set(parsed) == VENV_EXPECTED_KEYS
    assert parsed["ok"] is True
    assert parsed["service"] == "marketplace"
    assert parsed["probe"] == "venv"
    assert parsed["python_version"] == _committed_python_pin()
    assert parsed["base_prefix"] == BASE_PREFIX
    assert parsed["base_executable"] == f"{BASE_PREFIX}/bin/python3.14"
    assert parsed["physical_interpreter_count"] == 1
    assert parsed["distributions_count"] == len(env.venv_spec["expected_distributions"])
    assert parsed["app_dirs_count"] == 3
    assert parsed["app_files_count"] == 3
    assert parsed["city_seed_verified"] is True
    expected_writes = len(env.venv_spec["write_probe_targets"]) + len(
        env.venv_spec["append_probe_targets"]
    )
    assert expected_writes > 0
    assert parsed["write_probes_rejected"] == expected_writes


@pytest.mark.parametrize("supplied", ["C.UTF-8", "C"])
def test_b1_full_script_main_rejects_genuine_injected_locale(
    tmp_path: Path, supplied: str
) -> None:
    env = _build_synthetic_env(tmp_path / f"inj_{supplied}", "marketplace")
    proc, diag = _run_b1_full_venv(
        env, {**EXPECTED_ENV, "LC_CTYPE": supplied}, f"diag_inj_{supplied}.json"
    )
    _assert_pinned_child_identity(diag)
    assert diag["initial_has_lc_ctype"] is True
    assert diag["initial_lc_ctype"] == supplied
    assert diag["observed_lc_ctype"] in _B1_COERCED_LC_CTYPE
    sentinels = (supplied,) if len(supplied) > 1 else ()
    _assert_sanitized_failure(proc, "injected LC_CTYPE", forbidden_sentinels=sentinels)


def test_b1_static_contract_guards_preserve_exact_env_and_hardcoded_procfs() -> None:
    mod = _probe_scripts()
    image_config = _compose_module("image_config")
    contracts = _probe_contracts()
    assert "/proc/self/environ" in mod.VENV_SCRIPT
    for forbidden_switch in ("PROC_ENVIRON", "TEST_ENVIRON", "INITIAL_ENV_PATH"):
        assert forbidden_switch not in mod.VENV_SCRIPT
    assert image_config.EXPECTED_ENV == EXPECTED_ENV
    assert contracts.EXPECTED_ENV == EXPECTED_ENV
    assert set(EXPECTED_ENV) == {
        "PATH",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONUNBUFFERED",
    }
    for locale_key in ("LC_CTYPE", "LANG", "LC_ALL"):
        assert locale_key not in EXPECTED_ENV
