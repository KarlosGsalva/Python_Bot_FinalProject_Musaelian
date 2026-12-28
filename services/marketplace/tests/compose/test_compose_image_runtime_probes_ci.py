"""Daemon-free TDD tests for REL-12b3b2a runtime probe lifecycle, deadlines, and stdin."""

from __future__ import annotations

import importlib
import json
import os
import signal
import stat
import sys
import sysconfig
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Protocol, TypedDict

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
SCRIPTS_DIR = REPO_ROOT / ".github/scripts/compose_images"
UNSTARTED_AT = "0001-01-01T00:00:00Z"
STARTED_AT = "2026-12-28T00:00:01Z"
FINISHED_AT = "2026-12-28T00:00:02Z"
BASE_DIR_NAME = "cpython-3.14.10"
BASE_PREFIX = f"/opt/python/{BASE_DIR_NAME}"
SITE_PACKAGES = "/opt/venv/lib/python3.14/site-packages"
EXPECTED_ENV = {
    "PATH": "/opt/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONUNBUFFERED": "1",
}
SYSTEM_PATH_DIRS = (
    "/usr/local/sbin",
    "/usr/local/bin",
    "/usr/sbin",
    "/usr/bin",
    "/sbin",
    "/bin",
)

# Test-only inherited-stdin virtual-root bootstrap; production scripts have zero hooks.
_INHERITED_STDIN_BOOTSTRAP = r"""
import builtins
import errno
import importlib.machinery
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
_PASSTHROUGH = tuple(_cfg["passthrough_roots"])
_VIRTUAL = tuple(_cfg["virtual_roots"])
_READONLY = tuple(_cfg["readonly_prefixes"])
_HOST_STDLIB = tuple(_cfg["host_stdlib_roots"])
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


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def _to_phys(value: object) -> object:
    if isinstance(value, int):
        return value
    raw = os.fspath(value)
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    if not posixpath.isabs(raw):
        raw = posixpath.join(_cfg["cwd"], raw)
    norm = posixpath.normpath(raw)
    for prefix in _PASSTHROUGH:
        if _under(norm, prefix):
            return norm
    for root in _VIRTUAL:
        if _under(norm, root):
            return _SYN_ROOT + norm
    return norm


def _to_virt(path: str) -> str:
    if path == _SYN_ROOT:
        return "/"
    if path.startswith(_SYN_ROOT + "/"):
        return path[len(_SYN_ROOT) :]
    return path


def _fake_stat(st: os.stat_result, phys: str) -> os.stat_result:
    if not _under(phys, _SYN_ROOT):
        return st
    return os.stat_result(
        (
            st.st_mode,
            st.st_ino,
            st.st_dev,
            st.st_nlink,
            0,
            0,
            st.st_size,
            st.st_atime,
            st.st_mtime,
            st.st_ctime,
        )
    )


def _wrap_stat(
    path: object, *, dir_fd: int | None = None, follow_symlinks: bool = True
) -> os.stat_result:
    if _raw_fs or dir_fd is not None or isinstance(path, int):
        return _orig_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
    phys = str(_to_phys(path))
    return _fake_stat(_orig_stat(phys, follow_symlinks=follow_symlinks), phys)


def _wrap_lstat(path: object, *, dir_fd: int | None = None) -> os.stat_result:
    if _raw_fs or dir_fd is not None or isinstance(path, int):
        return _orig_lstat(path, dir_fd=dir_fd)
    phys = str(_to_phys(path))
    return _fake_stat(_orig_lstat(phys), phys)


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


def _wrap_os_open(
    path: object, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
) -> int:
    phys = str(_to_phys(path))
    virt = _to_virt(phys)
    write_mask = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
    if flags & write_mask:
        for ro in _READONLY:
            if _under(virt, ro):
                raise OSError(errno.EROFS, "Read-only file system", virt)
        if not _under(posixpath.normpath(phys), _SYN_ROOT):
            raise PermissionError(
                errno.EACCES, "Refusing host write outside syn_root", phys
            )
    if dir_fd is not None:
        return _orig_os_open(phys, flags, mode, dir_fd=dir_fd)
    return _orig_os_open(phys, flags, mode)


def _check_open_write(file: object, args: tuple[object, ...], kwargs: dict[str, object]) -> object:
    phys = _to_phys(file)
    mode = kwargs.get("mode", args[0] if args else "r")
    if isinstance(mode, str) and any(flag in mode for flag in ("w", "a", "x", "+")):
        if not isinstance(phys, int) and not _under(posixpath.normpath(str(phys)), _SYN_ROOT):
            raise PermissionError(
                errno.EACCES, "Refusing host write outside syn_root", str(phys)
            )
    return phys


class _VirtEntry:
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
        return _fake_stat(
            self._entry.stat(follow_symlinks=follow_symlinks), self._entry.path
        )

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

    def __next__(self) -> _VirtEntry:
        return _VirtEntry(next(self._it))

    def close(self) -> None:
        self._it.close()


class _IsolatedPathFinder(importlib.machinery.PathFinder):
    @classmethod
    def find_spec(
        cls, fullname: str, path: object = None, target: object = None
    ) -> object:
        if fullname == "ensurepip" or fullname.startswith("ensurepip."):
            search = sys.path if path is None else list(path)
            filtered = [
                e for e in search if not any(_under(e, r) for r in _HOST_STDLIB)
            ]
            return super().find_spec(fullname, filtered, target)
        return super().find_spec(fullname, path, target)


builtins.open = lambda f, *a, **k: _orig_open(_check_open_write(f, a, k), *a, **k)
io.open = lambda f, *a, **k: _orig_io_open(_check_open_write(f, a, k), *a, **k)
os.open = _wrap_os_open
os.stat = _wrap_stat
os.lstat = _wrap_lstat
os.access = lambda p, m, **k: _orig_access(_to_phys(p), m, **k)
os.listdir = lambda p=".": _orig_listdir(str(_to_phys(p)))
os.scandir = lambda p=".": _VirtScandir(str(_to_phys(p)))
os.readlink = lambda p, *, dir_fd=None: (
    _orig_readlink(p, dir_fd=dir_fd)
    if _raw_fs or dir_fd is not None
    else _orig_readlink(str(_to_phys(p)))
)
os.path.realpath = _wrap_realpath
posixpath.realpath = _wrap_realpath
os.getcwd = lambda: _cfg["cwd"]
os.getuid = lambda: 10001
os.geteuid = lambda: 10001
os.getgid = lambda: 10001
os.getegid = lambda: 10001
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
sysconfig.get_path = lambda name, *a, **k: (
    _cfg["sysconfig_paths"][name]
    if name in _cfg["sysconfig_paths"]
    else _orig_get_path(name, *a, **k)
)
exec(compile(_prod_code, _cfg["script_name"], "exec"), {"__name__": "__main__"})
"""

_FAKE_DOCKER_SCRIPT = r"""import json
import os
import subprocess
import sys
from pathlib import Path

CFG = json.loads(Path(os.environ["FAKE_DOCKER_CFG"]).read_text(encoding="utf-8"))
STATE_PATH = Path(CFG["state_path"])
STATE = json.loads(STATE_PATH.read_text(encoding="utf-8"))
UNSTARTED = "0001-01-01T00:00:00Z"


def _save() -> None:
    STATE_PATH.write_text(json.dumps(STATE), encoding="utf-8")


def _parse_create(args: list[str]) -> dict[str, object]:
    for flag in ("--pull", "--read-only", "--network", "--no-healthcheck"):
        assert flag in args, f"missing {flag}"
    assert "-t" not in args and "--tty" not in args and "--rm" not in args
    assert "--cap-drop" in args and args[args.index("--cap-drop") + 1] == "ALL"
    assert (
        "--security-opt" in args
        and args[args.index("--security-opt") + 1] == "no-new-privileges:true"
    )
    assert not any("__PROBE_" in token for token in args)
    assert not any("__PROBE_" in val for val in os.environ.values())
    has_interactive = "--interactive" in args or "-i" in args
    if CFG["mode"] != "strip_interactive":
        assert has_interactive, "missing --interactive"
    name = args[args.index("--name") + 1]
    labels: dict[str, str] = {}
    for idx, token in enumerate(args):
        if token == "--label":
            k, v = args[idx + 1].split("=", 1)
            labels[k] = v
    ep_idx = args.index("--entrypoint")
    entrypoint = args[ep_idx + 1]
    image = args[ep_idx + 2]
    assert image.startswith("sha256:"), f"non-immutable image {image}"
    cmd = args[ep_idx + 3 :]
    seq = len(STATE["containers"]) + len(STATE["removed"]) + 1
    cid = f"{seq:064x}"
    open_stdin = has_interactive and CFG["mode"] != "strip_interactive"
    rec = {
        "cid": cid,
        "name": name,
        "image": image,
        "labels": labels,
        "entrypoint": [entrypoint],
        "cmd": cmd,
        "open_stdin": open_stdin,
        "stdin_once": open_stdin,
        "tty": False,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "status": "created",
        "running": False,
        "pid": 0,
        "started_at": UNSTARTED,
        "finished_at": UNSTARTED,
        "exit_code": 0,
        "oom_killed": False,
    }
    STATE["containers"][cid] = rec
    _save()
    return rec


def _inspect_record(rec: dict[str, object]) -> bytes:
    payload = [
        rec["cid"],
        "/" + str(rec["name"]),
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
    return json.dumps(payload).encode("utf-8")


def _run_start(cid: str) -> int:
    rec = STATE["containers"][cid]
    assert rec["open_stdin"] and rec["stdin_once"] and not rec["tty"]
    labels = rec["labels"]
    assert isinstance(labels, dict)
    probe = labels["org.marketplace.ci.probe"]
    service = labels["org.marketplace.ci.service"]
    svc_cfg = CFG["services"][service]
    work_dir = Path(svc_cfg["work_dir"])
    bootstrap_src = Path(CFG["bootstrap_path"]).read_text(encoding="utf-8")
    cmd = rec["cmd"]
    assert isinstance(cmd, list)
    if probe == "venv":
        script_path = work_dir / "exec_venv_probe.py"
        script_path.write_text(str(cmd[3]), encoding="utf-8")
        harness_cfg = Path(svc_cfg["venv_cfg"])
        bootstrap = f"_HARNESS_CFG_PATH = {str(harness_cfg)!r}\n{bootstrap_src}"
        child_cmd = [sys.executable, "-I", "-B", "-c", bootstrap]
    else:
        script_path = work_dir / "exec_base_probe.py"
        script_path.write_text(str(cmd[4]), encoding="utf-8")
        harness_cfg = Path(svc_cfg["base_cfg"])
        bootstrap = f"_HARNESS_CFG_PATH = {str(harness_cfg)!r}\n{bootstrap_src}"
        rooted_sh = str(cmd[2]).replace("/opt/python", f"{svc_cfg['syn_root']}/opt/python")
        child_cmd = ["/bin/sh", "-eu", "-c", rooted_sh, str(cmd[3]), bootstrap]
    mode = CFG["mode"]
    STATE["events"].append("start_entered")
    stdin_arg: object = sys.stdin.fileno()
    input_bytes: bytes | None = None
    if mode == "normal":
        STATE["events"].append("mode_normal_inherited_stdin")
    elif mode == "drop_stdin":
        STATE["events"].append("mode_drop_stdin_applied")
        stdin_arg = subprocess.DEVNULL
    elif mode == "truncate_stdin":
        STATE["events"].append("mode_truncate_stdin_applied")
        raw = sys.stdin.buffer.read()
        stdin_arg = None
        input_bytes = raw[: max(1, len(raw) // 2)]
    elif mode == "corrupt_nonce":
        STATE["events"].append("mode_corrupt_nonce_applied")
        spec = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        n = spec["nonce"]
        spec["nonce"] = ("0" if n[0] != "0" else "1") + n[1:]
        stdin_arg = None
        input_bytes = json.dumps(spec).encode("utf-8")
    if input_bytes is None:
        proc = subprocess.run(
            child_cmd,
            stdin=stdin_arg,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=20,
        )
    else:
        proc = subprocess.run(
            child_cmd,
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=20,
        )
    STATE["executed_probes"].append([service, probe, proc.returncode])
    if probe == "base" and proc.returncode == 0:
        shim_log = work_dir / "shim.log"
        if shim_log.is_file() and svc_cfg["syn_root"] in shim_log.read_text(encoding="utf-8"):
            STATE["events"].append("base_shim_exec")
    rec["status"] = "exited"
    rec["running"] = False
    rec["pid"] = 0
    rec["started_at"] = "2026-12-28T00:00:01Z"
    rec["finished_at"] = "2026-12-28T00:00:02Z"
    rec["exit_code"] = proc.returncode
    rec["oom_killed"] = False
    _save()
    sys.stdout.buffer.write(proc.stdout)
    sys.stderr.buffer.write(proc.stderr)
    return proc.returncode


def main() -> int:
    args = sys.argv[1:]
    if args[:2] == ["container", "create"]:
        rec = _parse_create(args)
        STATE["events"].append("create")
        if CFG["mode"] == "strip_interactive":
            STATE["events"].append("strip_interactive_applied")
        _save()
        sys.stdout.write(f"{rec['cid']}\n")
        return 0
    if args[:2] == ["container", "inspect"]:
        ref = args[-1]
        for rec in STATE["containers"].values():
            if ref in {rec["cid"], rec["name"]}:
                sys.stdout.buffer.write(_inspect_record(rec))
                return 0
        return 1
    if len(args) == 5 and args[:4] == [
        "container",
        "start",
        "--attach",
        "--interactive",
    ]:
        return _run_start(args[4])
    if args[:2] == ["container", "rm"]:
        assert "-f" not in args and "--force" not in args and "-v" not in args
        cid = args[-1]
        rec = STATE["containers"].pop(cid)
        assert not rec["running"]
        STATE["removed"].append(cid)
        _save()
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
"""


def _compose_mod(name: str) -> ModuleType:
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    return importlib.import_module(name)


def _extract_committed_context(tmp_path: Path) -> Path:
    inputs = _compose_mod("inputs")
    processes = _compose_mod("processes")
    root = tmp_path / "extract"
    root.mkdir()
    env = inputs.environment(root)
    with processes.Supervisor() as runner:
        context, _config, _count = inputs.extract(runner, REPO_ROOT, root, env)
    return context


def _make_built_images(inv: ModuleType, run: str = "ci-owned") -> dict[str, Any]:
    built: dict[str, Any] = {}
    for index, service in enumerate(inv.SERVICES, 1):
        labels = dict(inv.ownership(run, service))
        built[service] = inv.Resource(
            "sha256:" + str(index) * 64,
            frozenset({f"{run}-{service}:local"}),
            frozenset(),
            tuple(sorted(labels.items())),
        )
    return built


def _inspect_payload_29(
    *,
    cid: str,
    name: str,
    image: str,
    labels: dict[str, str],
    status: str = "created",
    running: bool = False,
    pid: int = 0,
    started_at: str = UNSTARTED_AT,
    finished_at: str = UNSTARTED_AT,
    exit_code: object = 0,
    oom_killed: bool = False,
    open_stdin: bool = True,
    stdin_once: bool = True,
    tty: bool = False,
    entrypoint: list[str] | None = None,
    cmd: list[str] | None = None,
    cap_drop: list[str] | None = None,
    security_opt: list[str] | None = None,
    readonly_rootfs: bool = True,
    network_mode: str = "none",
    privileged: bool = False,
    mounts: list[Any] | None = None,
    healthcheck: dict[str, Any] | None = None,
) -> bytes:
    payload: list[object] = [
        cid,
        "/" + name,
        image,
        labels,
        "10001:10001",
        {"Test": ["NONE"]} if healthcheck is None else healthcheck,
        readonly_rootfs,
        network_mode,
        privileged,
        None,
        None,
        None,
        None,
        [] if mounts is None else mounts,
        {"none": {}},
        status,
        running,
        pid,
        started_at,
        open_stdin,
        stdin_once,
        tty,
        entrypoint,
        cmd,
        cap_drop,
        security_opt,
        finished_at,
        exit_code,
        oom_killed,
    ]
    return json.dumps(payload).encode("utf-8")


class _CancelRunner(Protocol):
    cleaning: bool
    end: float
    cancel_end: float

    def check(self, deadline: float | None = None) -> None: ...
    def cancel(self, signum: int, frame: object) -> None: ...


class _CmdCallable(Protocol):
    def __call__(
        self, args: list[str], *, data: bytes = b"", timeout: float = 10
    ) -> bytes: ...


class _InspectOverrides(TypedDict, total=False):
    labels: dict[str, str]
    status: str
    running: bool
    pid: int
    started_at: str
    finished_at: str
    exit_code: object
    oom_killed: bool
    open_stdin: bool
    stdin_once: bool
    tty: bool
    entrypoint: list[str] | None
    cmd: list[str] | None
    cap_drop: list[str] | None
    security_opt: list[str] | None


def _probe_inspect_payload(
    *,
    cid: str,
    name: str,
    image: str,
    labels: dict[str, str],
    entrypoint: list[str],
    cmd: list[str],
    overrides: _InspectOverrides | None = None,
) -> bytes:
    ov = overrides or {}
    return _inspect_payload_29(
        cid=cid,
        name=name,
        image=image,
        labels=ov.get("labels", labels),
        status=ov.get("status", "created"),
        running=ov.get("running", False),
        pid=ov.get("pid", 0),
        started_at=ov.get("started_at", UNSTARTED_AT),
        finished_at=ov.get("finished_at", UNSTARTED_AT),
        exit_code=ov.get("exit_code", 0),
        oom_killed=ov.get("oom_killed", False),
        open_stdin=ov.get("open_stdin", True),
        stdin_once=ov.get("stdin_once", True),
        tty=ov.get("tty", False),
        entrypoint=ov.get("entrypoint", entrypoint),
        cmd=ov.get("cmd", cmd),
        cap_drop=ov.get("cap_drop", ["ALL"]),
        security_opt=ov.get("security_opt", ["no-new-privileges:true"]),
    )


def _probe_commands() -> dict[str, tuple[str, list[str]]]:
    ps = _compose_mod("probe_scripts")
    return {
        "venv": ("/opt/venv/bin/python", ["-I", "-B", "-c", ps.VENV_SCRIPT]),
        "base": (
            "/bin/sh",
            ["-eu", "-c", ps.BASE_FIND_SH, "base-probe", ps.BASE_SCRIPT],
        ),
    }


def _probe_payload(
    spec: dict[str, Any],
    *,
    base_executable: str = f"{BASE_PREFIX}/bin/python3.14",
) -> bytes:
    common: dict[str, Any] = {
        "ok": True,
        "service": spec["service"],
        "probe": spec["probe"],
        "nonce": spec["nonce"],
        "python_version": spec["python_version"],
        "base_prefix": BASE_PREFIX,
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
    line = json.dumps(common, sort_keys=True, separators=(",", ":"))
    return f"{spec['begin_marker']}\n{line}\n{spec['end_marker']}\n".encode()


def _validated_descendant_parts(syn_root: Path, target: Path) -> tuple[str, ...]:
    if ".." in target.parts:
        raise ValueError(f"unsafe parent traversal in {target}")
    try:
        rel = target.relative_to(syn_root)
    except ValueError as exc:
        raise ValueError(f"path {target} is outside syn_root {syn_root}") from exc
    for part in rel.parts:
        if part in {"", ".", ".."}:
            raise ValueError(f"unsafe path segment {part!r}")
    return rel.parts


def _ensure_dir_0755(syn_root: Path, directory: Path) -> None:
    parts = _validated_descendant_parts(syn_root, directory)
    if syn_root.is_symlink():
        raise ValueError(f"refusing symlink syn_root {syn_root}")
    if not syn_root.exists():
        syn_root.mkdir(mode=0o755)
    elif not syn_root.is_dir():
        raise ValueError(f"syn_root is not a directory: {syn_root}")
    syn_root.chmod(0o755)
    cur = syn_root
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"refusing symlink directory traversal: {cur}")
        if not cur.exists():
            cur.mkdir(mode=0o755)
        elif not cur.is_dir():
            raise ValueError(f"expected directory at {cur}")
        cur.chmod(0o755)


def _write_mode(syn_root: Path, path: Path, data: bytes, mode: int = 0o644) -> None:
    _validated_descendant_parts(syn_root, path)
    _ensure_dir_0755(syn_root, path.parent)
    if path.is_symlink():
        raise ValueError(f"refusing write through symlink: {path}")
    fd = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
        mode,
    )
    try:
        stream = os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        raise
    with stream:
        stream.write(data)
        os.fchmod(stream.fileno(), mode)


def _chmod_contained(path: Path, root_resolved: Path, mode: int) -> bool:
    if path.is_symlink():
        return False
    if not path.resolve(strict=True).is_relative_to(root_resolved):
        raise ValueError(f"escaped syn_root: {path}")
    path.chmod(mode)
    return True


def _normalize_synthetic_tree_modes(
    syn_root: Path, *, skip_files: frozenset[Path]
) -> None:
    if syn_root.is_symlink() or not syn_root.is_dir():
        raise ValueError(f"invalid syn_root: {syn_root}")
    root_resolved = syn_root.resolve(strict=True)
    syn_root.chmod(0o755)
    for walk_root, dirs, files in os.walk(syn_root, followlinks=False):
        walk_path = Path(walk_root)
        if not _chmod_contained(walk_path, root_resolved, 0o755):
            continue
        dirs[:] = [
            d for d in dirs if _chmod_contained(walk_path / d, root_resolved, 0o755)
        ]
        for fname in files:
            fp = walk_path / fname
            if fp not in skip_files:
                _chmod_contained(fp, root_resolved, 0o644)


def _host_stdlib_paths() -> tuple[list[str], list[str]]:
    stdlib = str(Path(sysconfig.get_path("stdlib")).resolve())
    platstdlib = str(Path(sysconfig.get_path("platstdlib")).resolve())
    dynload = str((Path(platstdlib) / "lib-dynload").resolve())
    out: list[str] = []
    for entry in (stdlib, platstdlib, dynload):
        if entry not in out and Path(entry).exists():
            out.append(entry)
    return out, [stdlib, platstdlib]


def _resolve_non_symlink(path: Path, label: str) -> Path:
    if path.is_symlink():
        raise ValueError(f"refusing symlink {label} {path}")
    return path.resolve()


def _build_committed_synthetic_service(
    base_dir: Path,
    context: Path,
    service: str,
    spec: dict[str, Any],
) -> dict[str, str]:
    syn_root = _resolve_non_symlink(base_dir / f"syn-{service}", "syn_root")
    work_dir = _resolve_non_symlink(base_dir / f"work-{service}", "work_dir")
    work_dir.mkdir(parents=True, exist_ok=True)
    for rel in (
        f"opt/python/{BASE_DIR_NAME}/bin",
        "opt/venv/bin",
        "opt/venv/lib/python3.14/site-packages",
        "app",
        "tmp",
        *(d.lstrip("/") for d in SYSTEM_PATH_DIRS),
    ):
        _ensure_dir_0755(syn_root, syn_root / rel)
    shim_log = work_dir / "shim.log"
    shim = syn_root / f"opt/python/{BASE_DIR_NAME}/bin/python3.14"
    _write_mode(
        syn_root,
        shim,
        (
            f'#!/bin/sh\nprintf "%s\\n" "$0" > "{shim_log}"\n'
            f'exec "{sys.executable}" "$@"\n'
        ).encode(),
        0o755,
    )
    os.symlink("python3.14", syn_root / f"opt/python/{BASE_DIR_NAME}/bin/python3")
    os.symlink(
        f"../../python/{BASE_DIR_NAME}/bin/python3.14",
        syn_root / "opt/venv/bin/python",
    )
    site_pkgs = syn_root / "opt/venv/lib/python3.14/site-packages"
    for name, ver in spec["expected_distributions"].items():
        d = site_pkgs / f"{name.replace('-', '_')}-{ver}.dist-info"
        _write_mode(
            syn_root,
            d / "METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {ver}\n".encode(),
        )
    for rel in (
        *spec["service_modules"].values(),
        *spec["dependency_modules"].values(),
    ):
        _write_mode(syn_root, site_pkgs / rel, b"# synthetic committed module\n")
    seed = spec["city_seed"]
    if seed is not None:
        src_seed = context / "services/marketplace/src" / seed["rel_path"]
        _write_mode(syn_root, site_pkgs / seed["rel_path"], src_seed.read_bytes())
    src_svc_dir = (
        context
        / "services"
        / ("telegram_gateway" if service == "telegram-gateway" else service)
    )
    for rel in spec["expected_app_files"]:
        _write_mode(syn_root, syn_root / "app" / rel, (src_svc_dir / rel).read_bytes())
    _normalize_synthetic_tree_modes(syn_root, skip_files=frozenset({shim}))
    stdlib, host_stdlib = _host_stdlib_paths()
    virtual_roots = [
        "/opt/python",
        "/opt/venv",
        "/app",
        "/tmp",
        "/build",
        "/nonexistent",
        *SYSTEM_PATH_DIRS,
    ]
    venv_cfg = work_dir / "venv-cfg.json"
    venv_cfg.write_text(
        json.dumps(
            {
                "syn_root": str(syn_root),
                "passthrough_roots": [str(syn_root), str(work_dir)],
                "virtual_roots": virtual_roots,
                "readonly_prefixes": ["/app", "/opt/venv", "/opt/python", "/tmp"],
                "cwd": "/app",
                "env": dict(EXPECTED_ENV),
                "host_stdlib_roots": host_stdlib,
                "sys_prefix": "/opt/venv",
                "sys_base_prefix": BASE_PREFIX,
                "sys_executable": "/opt/venv/bin/python",
                "sys_path": [*stdlib, str(site_pkgs)],
                "sysconfig_paths": {
                    "purelib": SITE_PACKAGES,
                    "platlib": SITE_PACKAGES,
                },
                "script_path": str(work_dir / "exec_venv_probe.py"),
                "script_name": "venv_probe.py",
                "shim_invoked_file": "",
            }
        ),
        encoding="utf-8",
    )
    base_cfg = work_dir / "base-cfg.json"
    base_cfg.write_text(
        json.dumps(
            {
                "syn_root": str(syn_root),
                "passthrough_roots": [str(syn_root), str(work_dir)],
                "virtual_roots": virtual_roots,
                "readonly_prefixes": ["/app", "/opt/venv", "/opt/python", "/tmp"],
                "cwd": "/app",
                "env": dict(EXPECTED_ENV),
                "host_stdlib_roots": host_stdlib,
                "sys_prefix": BASE_PREFIX,
                "sys_base_prefix": BASE_PREFIX,
                "sys_executable": f"{BASE_PREFIX}/bin/python3.14",
                "sys_path": list(stdlib),
                "sysconfig_paths": {
                    "purelib": f"{BASE_PREFIX}/lib/python3.14/site-packages",
                    "platlib": f"{BASE_PREFIX}/lib/python3.14/site-packages",
                },
                "script_path": str(work_dir / "exec_base_probe.py"),
                "script_name": "base_probe.py",
                "shim_invoked_file": str(shim_log),
            }
        ),
        encoding="utf-8",
    )
    return {
        "syn_root": str(syn_root),
        "work_dir": str(work_dir),
        "venv_cfg": str(venv_cfg),
        "base_cfg": str(base_cfg),
    }


# ---------------------------------------------------------------------------
# Group 0 (Fixture safety): Scoped synthetic-root permissions & symlink guard
# ---------------------------------------------------------------------------


def test_synthetic_fs_helpers_never_chmod_ancestors_or_follow_symlinks(
    tmp_path: Path,
) -> None:
    ancestor = tmp_path / "ancestor"
    ancestor.mkdir(mode=0o700)
    ancestor.chmod(0o700)
    ext_dir = tmp_path / "external_dir"
    ext_dir.mkdir(mode=0o700)
    ext_dir.chmod(0o700)
    ext_file = tmp_path / "external_file.txt"
    ext_file.write_bytes(b"keep")
    ext_file.chmod(0o600)

    syn_root = ancestor / "syn-root"
    target_dir = syn_root / "opt/python/cpython-3.14.10/bin"
    _ensure_dir_0755(syn_root, target_dir)
    target_file = syn_root / "opt/venv/pkg/mod.py"
    _write_mode(syn_root, target_file, b"# ok\n", 0o644)

    # Ancestor outside syn_root MUST remain untouched at 0o700.
    assert stat.S_IMODE(ancestor.stat().st_mode) == 0o700
    assert stat.S_IMODE(syn_root.stat().st_mode) == 0o755
    assert stat.S_IMODE(target_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE(target_file.stat().st_mode) == 0o644

    # Outside paths and '..' traversal MUST be rejected.
    with pytest.raises(ValueError, match="outside syn_root"):
        _ensure_dir_0755(syn_root, tmp_path / "outside")
    with pytest.raises(ValueError, match="outside syn_root"):
        _write_mode(syn_root, tmp_path / "outside/f.txt", b"x", 0o644)
    with pytest.raises(ValueError, match="parent traversal"):
        _ensure_dir_0755(syn_root, syn_root / "opt/../../escape")

    # Symlinks inside syn_root pointing to external targets MUST NOT be traversed or mutated.
    link_dir = syn_root / "link_dir"
    link_file = syn_root / "link_file"
    os.symlink(ext_dir, link_dir)
    os.symlink(ext_file, link_file)

    with pytest.raises(ValueError, match="symlink"):
        _ensure_dir_0755(syn_root, link_dir / "child")
    with pytest.raises(ValueError, match="symlink"):
        _write_mode(syn_root, link_file, b"mutated", 0o644)

    _normalize_synthetic_tree_modes(syn_root, skip_files=frozenset())
    assert stat.S_IMODE(ancestor.stat().st_mode) == 0o700
    assert stat.S_IMODE(ext_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(ext_file.stat().st_mode) == 0o600
    assert ext_file.read_bytes() == b"keep"


@pytest.mark.parametrize("symlink_kind", ["syn", "work"])
def test_build_committed_synthetic_service_rejects_symlink_fixture_roots_before_resolve(
    tmp_path: Path, symlink_kind: str
) -> None:
    lockfile = _compose_mod("lockfile")
    probe_contracts = _compose_mod("probe_contracts")
    context = _extract_committed_context(tmp_path)
    dists = lockfile.expected_distributions(context)
    spec = probe_contracts.build_probe_specs(context, dists)["marketplace"]["venv"]

    fixture_base = tmp_path / "fixture_base"
    fixture_base.mkdir(mode=0o755)
    external = tmp_path / f"external_{symlink_kind}"
    external.mkdir(mode=0o700)
    external.chmod(0o700)
    os.symlink(external, fixture_base / f"{symlink_kind}-marketplace")

    with pytest.raises(ValueError, match="symlink"):
        _build_committed_synthetic_service(fixture_base, context, "marketplace", spec)
    assert stat.S_IMODE(external.stat().st_mode) == 0o700
    assert list(external.iterdir()) == []


# ---------------------------------------------------------------------------
# Group 1 (P2): Shared monotonic deadline wrapper & build._reconcile_unknown_probes
# ---------------------------------------------------------------------------


def test_bounded_command_enforces_monotonic_deadline_reaping_costs_and_late_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inv = _compose_mod("inventory")
    processes = _compose_mod("processes")
    now = [100.0]
    clock = SimpleNamespace(
        monotonic=lambda: now[0],
        sleep=lambda d: now.__setitem__(0, now[0] + d),
    )
    monkeypatch.setattr(processes, "time", clock)

    runner = processes.Supervisor()
    runner.end = 110.0
    runner.cleaning = True
    seen_timeouts: list[float] = []

    def raw_cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        assert data == b""
        seen_timeouts.append(timeout)
        now[0] += 1.5  # simulate elapsed command + child reaping cost
        return b"ok"

    wrapped = inv.bounded_command(raw_cmd, runner, cap=5.0)
    assert wrapped(["container", "inspect", "x"]) == b"ok"
    assert seen_timeouts[-1] == pytest.approx(5.0)

    # Late signal tightens cancel_end to now + 7.0 (= 108.5); usable budget = 106.2.
    runner.cancel(signal.SIGTERM, None)
    assert wrapped(["container", "kill", "x"], timeout=10.0) == b"ok"
    assert seen_timeouts[-1] == pytest.approx(4.7)

    # Advance past remaining budget; must fail closed without invoking raw_cmd.
    now[0] = 106.3
    calls_before = len(seen_timeouts)
    with pytest.raises(processes.Failure, match="cleanup deadline|timed out"):
        wrapped(["container", "rm", "x"])
    assert len(seen_timeouts) == calls_before

    # REAP_FAILED blocks immediately.
    now[0] = 102.0
    runner.reap_state = "REAP_FAILED"
    with pytest.raises(processes.Failure, match="unsafe cleanup state"):
        wrapped(["container", "rm", "x"])


def test_reconcile_unknown_probes_bounds_inventory_and_legacy_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    build = _compose_mod("build")
    processes = _compose_mod("processes")
    now = [0.0]
    clock = SimpleNamespace(
        monotonic=lambda: now[0],
        sleep=lambda d: now.__setitem__(0, now[0] + d),
    )
    monkeypatch.setattr(processes, "time", clock)
    monkeypatch.setattr(build, "time", clock)

    runner = processes.Supervisor()
    runner.cancel(signal.SIGTERM, None)  # cancel_end = 7.0; cleanup usable <= 4.0s
    recorded: list[tuple[list[str], float]] = []

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        recorded.append((args, timeout))
        now[0] += 1.2
        if args[:2] == ["image", "ls"]:
            return ("sha256:" + "1" * 64 + "\n").encode()
        if args[:2] == ["image", "inspect"] and "{{json .ID}}" in args[3]:
            raise processes.Failure("command failed (status 1)")
        if args[:2] == ["image", "inspect"] and "{{json .Id}}" in args[3]:
            return json.dumps(["sha256:" + "1" * 64, [], [], {}]).encode()
        return b""

    task = build.Construction(runner, cmd, "ci-owned", {})
    task.settlement = "SETTLED"
    task.containers.settlement = "UNKNOWN"
    with pytest.raises(processes.Failure):
        task.cleanup()

    assert recorded, "expected bounded inventory calls during unknown-probe cleanup"
    assert all(timeout <= 4.0 + 1e-6 for _args, timeout in recorded)
    assert any(
        args[:2] == ["image", "inspect"] and "{{json .Id}}" in args[3]
        for args, _timeout in recorded
    )
    # Timeouts shrink strictly as elapsed clock advances.
    timeouts = [t for _a, t in recorded]
    assert timeouts[-1] < timeouts[0]


# ---------------------------------------------------------------------------
# Group 2 (P3): Strict 29-field inspection & single-start lifecycle predicates
# ---------------------------------------------------------------------------


def test_parse_container_info_requires_29_fields_and_strict_lifecycle_predicates() -> (
    None
):
    containers = _compose_mod("containers")
    processes = _compose_mod("processes")
    assert len(containers.INSPECT_FIELDS) == 29
    assert "{{json .}}" not in containers.INSPECT_TEMPLATE
    assert "Env" not in containers.INSPECT_TEMPLATE

    cid = "a" * 64
    ep, cmd = ["/opt/venv/bin/python"], ["-I", "-B", "-c", "pass"]
    # Reject 19-field legacy payload (no permissive fallback).
    legacy_19 = json.dumps(
        json.loads(
            _inspect_payload_29(
                cid=cid,
                name="ci-venv-marketplace",
                image="sha256:" + "1" * 64,
                labels={},
            )
        )[:19]
    ).encode()
    with pytest.raises(processes.Failure, match="invalid inspect"):
        containers.parse_container_info(legacy_19)

    # Reject bool-as-int for exit_code.
    bad_bool_exit = _inspect_payload_29(
        cid=cid,
        name="ci-venv-marketplace",
        image="sha256:" + "1" * 64,
        labels={},
        exit_code=False,
    )
    with pytest.raises(processes.Failure):
        containers.parse_container_info(bad_bool_exit)

    # Valid hardened unstarted probe (both accepted security_opt spellings).
    for sec_opt in (["no-new-privileges:true"], ["no-new-privileges"]):
        info = containers.parse_container_info(
            _inspect_payload_29(
                cid=cid,
                name="ci-venv-marketplace",
                image="sha256:" + "1" * 64,
                labels={},
                entrypoint=ep,
                cmd=cmd,
                cap_drop=["ALL"],
                security_opt=sec_opt,
            )
        )
        assert info.unstarted is True
        assert info.probe_hardened is True
        assert info.running_probe is False
        assert info.exited_stopped is False
        assert info.exited_cleanly is False

    # Bad hardening rejected.
    bad_hardening_cases: tuple[_InspectOverrides, ...] = (
        {"tty": True},
        {"open_stdin": False},
        {"stdin_once": False},
        {"cap_drop": ["NET_RAW"]},
        {"security_opt": []},
        {"security_opt": ["no-new-privileges:false"]},
        {"security_opt": ["seccomp=unconfined"]},
    )
    for bad_kwargs in bad_hardening_cases:
        info = containers.parse_container_info(
            _probe_inspect_payload(
                cid=cid,
                name="ci-venv-marketplace",
                image="sha256:" + "1" * 64,
                labels={},
                entrypoint=ep,
                cmd=cmd,
                overrides=bad_kwargs,
            )
        )
        assert info.probe_hardened is False

    # Strictly consistent single-start running_probe vs contradictory states.
    good_running = containers.parse_container_info(
        _probe_inspect_payload(
            cid=cid,
            name="ci-venv-marketplace",
            image="sha256:" + "1" * 64,
            labels={},
            entrypoint=ep,
            cmd=cmd,
            overrides={
                "status": "running",
                "running": True,
                "pid": 42,
                "started_at": STARTED_AT,
                "finished_at": UNSTARTED_AT,
                "exit_code": 0,
                "oom_killed": False,
            },
        )
    )
    assert good_running.running_probe is True
    assert good_running.exited_stopped is False

    bad_running_cases: tuple[_InspectOverrides, ...] = (
        {
            "status": "running",
            "running": True,
            "pid": 42,
            "started_at": STARTED_AT,
            "finished_at": FINISHED_AT,
        },
        {
            "status": "running",
            "running": True,
            "pid": 42,
            "started_at": STARTED_AT,
            "exit_code": 1,
        },
        {
            "status": "running",
            "running": True,
            "pid": 42,
            "started_at": STARTED_AT,
            "oom_killed": True,
        },
        {"status": "running", "running": False, "pid": 42, "started_at": STARTED_AT},
        {"status": "running", "running": True, "pid": 0, "started_at": STARTED_AT},
        {"status": "running", "running": True, "pid": 42, "started_at": UNSTARTED_AT},
        {"status": "paused", "running": True, "pid": 42, "started_at": STARTED_AT},
        {"status": "restarting", "running": True, "pid": 42, "started_at": STARTED_AT},
        {
            "status": "dead",
            "running": False,
            "pid": 0,
            "started_at": STARTED_AT,
            "finished_at": FINISHED_AT,
        },
    )
    for bad_running in bad_running_cases:
        bad_info = containers.parse_container_info(
            _probe_inspect_payload(
                cid=cid,
                name="ci-venv-marketplace",
                image="sha256:" + "1" * 64,
                labels={},
                entrypoint=ep,
                cmd=cmd,
                overrides=bad_running,
            )
        )
        assert bad_info.running_probe is False
        assert bad_info.exited_stopped is False


# ---------------------------------------------------------------------------
# Group 3 (P3): Hardened run_probe, inline-vs-recovery separation & spec checks
# ---------------------------------------------------------------------------


def test_run_probe_enforces_hardened_flags_pre_post_inspect_and_inline_removal() -> (
    None
):
    inv = _compose_mod("inventory")
    containers = _compose_mod("containers")
    processes = _compose_mod("processes")
    run = "ci-owned"
    built = _make_built_images(inv, run)
    probe_cmds = _probe_commands()
    cid = "b" * 64
    state: dict[str, str] = {}
    recorded: list[tuple[list[str], bytes, float]] = []
    stdin_bytes = b'{"probe":"venv","nonce":"' + b"1" * 32 + b'"}'

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        recorded.append((args, data, timeout))
        if args[:2] == ["container", "create"]:
            assert "--interactive" in args and "-t" not in args and "--tty" not in args
            assert "--cap-drop" in args and args[args.index("--cap-drop") + 1] == "ALL"
            assert (
                "--security-opt" in args
                and args[args.index("--security-opt") + 1] == "no-new-privileges:true"
            )
            assert "--rm" not in args
            ep_idx = args.index("--entrypoint")
            assert args[ep_idx + 2] == built["marketplace"].key
            state["phase"] = "created"
            return (cid + "\n").encode()
        if args[:2] == ["container", "inspect"]:
            spec = specs[("marketplace", "venv")]
            if state["phase"] == "created":
                return _inspect_payload_29(
                    cid=cid,
                    name=spec.name,
                    image=spec.image_id,
                    labels=dict(spec.labels),
                    entrypoint=list(spec.entrypoint),
                    cmd=list(spec.cmd),
                    cap_drop=["ALL"],
                    security_opt=["no-new-privileges:true"],
                )
            return _inspect_payload_29(
                cid=cid,
                name=spec.name,
                image=spec.image_id,
                labels=dict(spec.labels),
                status="exited",
                running=False,
                pid=0,
                started_at=STARTED_AT,
                finished_at=FINISHED_AT,
                exit_code=0,
                oom_killed=False,
                entrypoint=list(spec.entrypoint),
                cmd=list(spec.cmd),
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
            )
        if len(args) == 5 and args[:4] == [
            "container",
            "start",
            "--attach",
            "--interactive",
        ]:
            assert args[4] == cid and data == stdin_bytes and timeout == 60.0
            assert specs[("marketplace", "venv")].name in tracker.started_attempted
            state["phase"] = "exited"
            return b"probe-stdout"
        assert args == ["container", "rm", cid]
        state["phase"] = "removed"
        return b""

    tracker = containers.ContainerTracker(processes.Supervisor(), cmd, run, {})
    specs = tracker.register_probes(built, probe_cmds)
    out = tracker.run_probe(
        specs[("marketplace", "venv")], stdin_data=stdin_bytes, timeout=60.0
    )
    assert out == b"probe-stdout"
    assert tracker.settlement == "SETTLED"
    assert cid in tracker.removed_ids
    assert state["phase"] == "removed"
    assert [a[:2] for a, _, _ in recorded] == [
        ["container", "create"],
        ["container", "inspect"],
        ["container", "start"],
        ["container", "inspect"],
        ["container", "inspect"],
        ["container", "rm"],
    ]


@pytest.mark.parametrize(
    ("stage", "overrides"),
    [
        ("pre", {"open_stdin": False}),
        ("pre", {"stdin_once": False}),
        ("pre", {"tty": True}),
        ("pre", {"cap_drop": ["NET_ADMIN"]}),
        ("pre", {"security_opt": ["no-new-privileges:false"]}),
        ("pre", {"entrypoint": ["/bin/bash"]}),
        (
            "pre",
            {"status": "running", "running": True, "pid": 10, "started_at": STARTED_AT},
        ),
        (
            "post",
            {
                "status": "running",
                "running": True,
                "pid": 10,
                "started_at": STARTED_AT,
                "finished_at": UNSTARTED_AT,
            },
        ),
        ("post", {"exit_code": 1}),
        ("post", {"oom_killed": True}),
        ("post", {"finished_at": UNSTARTED_AT}),
    ],
)
def test_run_probe_rejects_pre_start_and_post_exit_anomalies(
    stage: str, overrides: dict[str, Any]
) -> None:
    inv = _compose_mod("inventory")
    containers = _compose_mod("containers")
    processes = _compose_mod("processes")
    run = "ci-owned"
    built = _make_built_images(inv, run)
    cid = "c" * 64
    inspect_count = [0]

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        spec = specs[("marketplace", "venv")]
        if args[:2] == ["container", "create"]:
            return (cid + "\n").encode()
        if args[:2] == ["container", "inspect"]:
            inspect_count[0] += 1
            base_kw: dict[str, Any] = {
                "cid": cid,
                "name": spec.name,
                "image": spec.image_id,
                "labels": dict(spec.labels),
                "entrypoint": list(spec.entrypoint),
                "cmd": list(spec.cmd),
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
            }
            if inspect_count[0] == 1:
                if stage == "pre":
                    base_kw.update(overrides)
                return _inspect_payload_29(**base_kw)
            base_kw.update(
                status="exited",
                running=False,
                pid=0,
                started_at=STARTED_AT,
                finished_at=FINISHED_AT,
                exit_code=0,
                oom_killed=False,
            )
            if stage == "post":
                base_kw.update(overrides)
            return _inspect_payload_29(**base_kw)
        if args[:2] == ["container", "start"]:
            return b"ok"
        pytest.fail(f"unexpected call {args}")

    tracker = containers.ContainerTracker(processes.Supervisor(), cmd, run, {})
    specs = tracker.register_probes(built, _probe_commands())
    with pytest.raises(processes.Failure):
        tracker.run_probe(specs[("marketplace", "venv")], stdin_data=b"{}", timeout=30)
    assert tracker.settlement == "UNKNOWN"


def test_run_probe_rejects_unregistered_or_mismatched_spec_under_same_name() -> None:
    inv = _compose_mod("inventory")
    containers = _compose_mod("containers")
    processes = _compose_mod("processes")
    built = _make_built_images(inv, "ci-owned")
    tracker = containers.ContainerTracker(
        processes.Supervisor(),
        lambda args, *, data=b"", timeout=10: pytest.fail(f"unexpected {args}"),
        "ci-owned",
        {},
    )
    specs = tracker.register_probes(built, _probe_commands())
    forged = replace(specs[("marketplace", "venv")], cmd=("-c", "print(1)"))
    with pytest.raises(processes.Failure, match="unregistered|mismatched|spec"):
        tracker.run_probe(forged, stdin_data=b"{}", timeout=30)


def test_inline_removal_invalidates_success_if_unexpectedly_running_without_killing() -> (
    None
):
    inv = _compose_mod("inventory")
    containers = _compose_mod("containers")
    processes = _compose_mod("processes")
    built = _make_built_images(inv, "ci-owned")
    cid = "d" * 64
    calls: list[list[str]] = []
    inspect_n = [0]

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        calls.append(args)
        spec = specs[("marketplace", "venv")]
        if args[:2] == ["container", "create"]:
            return (cid + "\n").encode()
        if args[:2] == ["container", "start"]:
            return b"ok"
        if args[:2] == ["container", "inspect"]:
            inspect_n[0] += 1
            if inspect_n[0] == 1:
                return _inspect_payload_29(
                    cid=cid,
                    name=spec.name,
                    image=spec.image_id,
                    labels=dict(spec.labels),
                    entrypoint=list(spec.entrypoint),
                    cmd=list(spec.cmd),
                    cap_drop=["ALL"],
                    security_opt=["no-new-privileges:true"],
                )
            if inspect_n[0] == 2:
                return _inspect_payload_29(
                    cid=cid,
                    name=spec.name,
                    image=spec.image_id,
                    labels=dict(spec.labels),
                    status="exited",
                    started_at=STARTED_AT,
                    finished_at=FINISHED_AT,
                    entrypoint=list(spec.entrypoint),
                    cmd=list(spec.cmd),
                    cap_drop=["ALL"],
                    security_opt=["no-new-privileges:true"],
                )
            # Inline removal re-inspect sees unexpected running state -> MUST fail without kill!
            return _inspect_payload_29(
                cid=cid,
                name=spec.name,
                image=spec.image_id,
                labels=dict(spec.labels),
                status="running",
                running=True,
                pid=99,
                started_at=STARTED_AT,
                entrypoint=list(spec.entrypoint),
                cmd=list(spec.cmd),
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
            )
        pytest.fail(f"must not kill or rm on unexpected inline running state: {args}")

    tracker = containers.ContainerTracker(processes.Supervisor(), cmd, "ci-owned", {})
    specs = tracker.register_probes(built, _probe_commands())
    with pytest.raises(processes.Failure):
        tracker.run_probe(specs[("marketplace", "venv")], stdin_data=b"{}", timeout=30)
    assert tracker.settlement == "UNKNOWN"
    assert not any(a[:2] == ["container", "kill"] for a in calls)
    assert cid not in tracker.removed_ids


# ---------------------------------------------------------------------------
# Group 4 (P3): Strictly scoped destructive recovery & invariants
# ---------------------------------------------------------------------------


def test_recovery_kills_re_inspects_and_removes_verified_running_probe_updating_removed_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inv = _compose_mod("inventory")
    containers = _compose_mod("containers")
    processes = _compose_mod("processes")
    now = [0.0]
    monkeypatch.setattr(
        processes,
        "time",
        SimpleNamespace(
            monotonic=lambda: now[0], sleep=lambda d: now.__setitem__(0, now[0] + d)
        ),
    )
    built = _make_built_images(inv, "ci-owned")
    cid = "e" * 64
    polls = [0]
    killed = [False]
    removed: list[str] = []

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        spec = specs[("marketplace", "venv")]
        if args[:2] == ["container", "inspect"]:
            polls[0] += 1
            still_running = not killed[0] or polls[0] == 2
            return _inspect_payload_29(
                cid=cid,
                name=spec.name,
                image=spec.image_id,
                labels=dict(spec.labels),
                status="running" if still_running else "exited",
                running=still_running,
                pid=55 if still_running else 0,
                started_at=STARTED_AT,
                finished_at=UNSTARTED_AT if still_running else FINISHED_AT,
                exit_code=0 if still_running else 137,
                entrypoint=list(spec.entrypoint),
                cmd=list(spec.cmd),
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
            )
        if args[:2] == ["container", "kill"]:
            assert args == ["container", "kill", cid]
            killed[0] = True
            return b""
        assert args == ["container", "rm", cid]
        removed.append(cid)
        return b""

    tracker = containers.ContainerTracker(processes.Supervisor(), cmd, "ci-owned", {})
    specs = tracker.register_probes(built, _probe_commands())
    spec = specs[("marketplace", "venv")]
    tracker.attempted.add(spec.name)
    tracker.started_attempted.add(spec.name)
    tracker.known_ids[spec.name] = cid
    current = {
        ("container", cid): inv.Resource(
            cid, frozenset({"/" + spec.name}), frozenset(), spec.labels
        )
    }
    assert tracker.reconcile(current) is True
    assert killed[0] is True
    assert removed == [cid]
    assert cid in tracker.removed_ids


@pytest.mark.parametrize("exited_after_race", [True, False])
def test_recovery_handles_status_1_kill_race_with_mandatory_re_inspect(
    monkeypatch: pytest.MonkeyPatch, exited_after_race: bool
) -> None:
    inv = _compose_mod("inventory")
    containers = _compose_mod("containers")
    processes = _compose_mod("processes")
    now = [0.0]
    monkeypatch.setattr(
        processes,
        "time",
        SimpleNamespace(
            monotonic=lambda: now[0], sleep=lambda d: now.__setitem__(0, now[0] + d)
        ),
    )
    built = _make_built_images(inv, "ci-owned")
    cid = "1" * 64
    inspect_n = [0]
    removed: list[str] = []

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        spec = specs[("marketplace", "venv")]
        if args[:2] == ["container", "inspect"]:
            inspect_n[0] += 1
            still_running = inspect_n[0] == 1 or not exited_after_race
            return _inspect_payload_29(
                cid=cid,
                name=spec.name,
                image=spec.image_id,
                labels=dict(spec.labels),
                status="running" if still_running else "exited",
                running=still_running,
                pid=77 if still_running else 0,
                started_at=STARTED_AT,
                finished_at=UNSTARTED_AT if still_running else FINISHED_AT,
                entrypoint=list(spec.entrypoint),
                cmd=list(spec.cmd),
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
            )
        if args[:2] == ["container", "kill"]:
            raise processes.Failure("command failed (status 1)")
        removed.append(args[-1])
        return b""

    tracker = containers.ContainerTracker(processes.Supervisor(), cmd, "ci-owned", {})
    specs = tracker.register_probes(built, _probe_commands())
    spec = specs[("marketplace", "venv")]
    tracker.attempted.add(spec.name)
    tracker.started_attempted.add(spec.name)
    tracker.known_ids[spec.name] = cid
    current = {
        ("container", cid): inv.Resource(
            cid, frozenset({"/" + spec.name}), frozenset(), spec.labels
        )
    }
    ok = tracker.reconcile(current)
    if exited_after_race:
        assert ok is True and removed == [cid] and cid in tracker.removed_ids
    else:
        assert ok is False and removed == [] and cid not in tracker.removed_ids


@pytest.mark.parametrize(
    "bad_state",
    [
        {
            "status": "running",
            "running": True,
            "pid": 11,
            "started_at": STARTED_AT,
            "finished_at": FINISHED_AT,
        },
        {
            "status": "running",
            "running": True,
            "pid": 11,
            "started_at": STARTED_AT,
            "exit_code": 2,
        },
        {
            "status": "running",
            "running": True,
            "pid": 11,
            "started_at": STARTED_AT,
            "oom_killed": True,
        },
        {"status": "running", "running": False, "pid": 11, "started_at": STARTED_AT},
        {"status": "running", "running": True, "pid": 0, "started_at": STARTED_AT},
        {"status": "running", "running": True, "pid": 11, "started_at": UNSTARTED_AT},
        {"status": "paused", "running": True, "pid": 11, "started_at": STARTED_AT},
        {"status": "restarting", "running": True, "pid": 11, "started_at": STARTED_AT},
        {
            "status": "dead",
            "running": False,
            "pid": 0,
            "started_at": STARTED_AT,
            "finished_at": FINISHED_AT,
        },
    ],
)
def test_recovery_refuses_pre_kill_contradictory_and_unsupported_states(
    bad_state: dict[str, Any],
) -> None:
    inv = _compose_mod("inventory")
    containers = _compose_mod("containers")
    processes = _compose_mod("processes")
    built = _make_built_images(inv, "ci-owned")
    cid = "2" * 64
    mutated: list[list[str]] = []

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        spec = specs[("marketplace", "venv")]
        if args[:2] == ["container", "inspect"]:
            return _inspect_payload_29(
                cid=cid,
                name=spec.name,
                image=spec.image_id,
                labels=dict(spec.labels),
                entrypoint=list(spec.entrypoint),
                cmd=list(spec.cmd),
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                **bad_state,
            )
        mutated.append(args)
        return b""

    tracker = containers.ContainerTracker(processes.Supervisor(), cmd, "ci-owned", {})
    specs = tracker.register_probes(built, _probe_commands())
    spec = specs[("marketplace", "venv")]
    tracker.attempted.add(spec.name)
    tracker.started_attempted.add(spec.name)
    tracker.known_ids[spec.name] = cid
    current = {
        ("container", cid): inv.Resource(
            cid, frozenset({"/" + spec.name}), frozenset(), spec.labels
        )
    }
    assert tracker.reconcile(current) is False
    assert mutated == []


@pytest.mark.parametrize(
    "mid_poll_bad",
    [
        {"status": "paused", "running": True, "pid": 44, "started_at": STARTED_AT},
        {"status": "restarting", "running": True, "pid": 44, "started_at": STARTED_AT},
        {
            "status": "dead",
            "running": False,
            "pid": 0,
            "started_at": STARTED_AT,
            "finished_at": FINISHED_AT,
        },
        {
            "status": "running",
            "running": True,
            "pid": 44,
            "started_at": STARTED_AT,
            "finished_at": FINISHED_AT,
        },
        {"status": "running", "running": True, "pid": 0, "started_at": STARTED_AT},
        {
            "labels": {"rogue": "mutated"},
            "status": "running",
            "running": True,
            "pid": 44,
            "started_at": STARTED_AT,
        },
    ],
)
def test_recovery_aborts_immediately_on_first_contradictory_mid_poll_observation(
    mid_poll_bad: dict[str, Any],
) -> None:
    inv = _compose_mod("inventory")
    containers = _compose_mod("containers")
    processes = _compose_mod("processes")
    built = _make_built_images(inv, "ci-owned")
    cid = "3" * 64
    inspect_calls = [0]
    removed: list[str] = []

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        spec = specs[("marketplace", "venv")]
        if args[:2] == ["container", "inspect"]:
            inspect_calls[0] += 1
            base_kw: dict[str, Any] = {
                "cid": cid,
                "name": spec.name,
                "image": spec.image_id,
                "labels": dict(spec.labels),
                "entrypoint": list(spec.entrypoint),
                "cmd": list(spec.cmd),
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
            }
            if inspect_calls[0] == 1:
                base_kw.update(
                    status="running", running=True, pid=44, started_at=STARTED_AT
                )
            elif inspect_calls[0] == 2:
                base_kw.update(mid_poll_bad)
            else:
                # Would have returned exited on poll 3; must abort on poll 2!
                base_kw.update(
                    status="exited",
                    running=False,
                    pid=0,
                    started_at=STARTED_AT,
                    finished_at=FINISHED_AT,
                )
            return _inspect_payload_29(**base_kw)
        if args[:2] == ["container", "kill"]:
            return b""
        removed.append(args[-1])
        return b""

    tracker = containers.ContainerTracker(processes.Supervisor(), cmd, "ci-owned", {})
    specs = tracker.register_probes(built, _probe_commands())
    spec = specs[("marketplace", "venv")]
    tracker.attempted.add(spec.name)
    tracker.started_attempted.add(spec.name)
    tracker.known_ids[spec.name] = cid
    current = {
        ("container", cid): inv.Resource(
            cid, frozenset({"/" + spec.name}), frozenset(), spec.labels
        )
    }
    assert tracker.reconcile(current) is False
    assert inspect_calls[0] == 2
    assert removed == []


def test_recovery_refuses_running_lost_create_output_but_removes_unstarted_lost_output() -> (
    None
):
    inv = _compose_mod("inventory")
    containers = _compose_mod("containers")
    processes = _compose_mod("processes")
    built = _make_built_images(inv, "ci-owned")
    running_cid = "4" * 64
    unstarted_cid = "5" * 64
    killed: list[str] = []
    removed: list[str] = []

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        venv_spec = specs[("marketplace", "venv")]
        base_spec = specs[("marketplace", "base")]
        if args[:2] == ["container", "inspect"]:
            ref = args[-1]
            if ref in {venv_spec.name, running_cid}:
                return _inspect_payload_29(
                    cid=running_cid,
                    name=venv_spec.name,
                    image=venv_spec.image_id,
                    labels=dict(venv_spec.labels),
                    status="running",
                    running=True,
                    pid=88,
                    started_at=STARTED_AT,
                    entrypoint=list(venv_spec.entrypoint),
                    cmd=list(venv_spec.cmd),
                    cap_drop=["ALL"],
                    security_opt=["no-new-privileges:true"],
                )
            if ref in {base_spec.name, unstarted_cid}:
                return _inspect_payload_29(
                    cid=unstarted_cid,
                    name=base_spec.name,
                    image=base_spec.image_id,
                    labels=dict(base_spec.labels),
                    entrypoint=list(base_spec.entrypoint),
                    cmd=list(base_spec.cmd),
                    cap_drop=["ALL"],
                    security_opt=["no-new-privileges:true"],
                )
            raise processes.Failure("command failed (status 1)")
        if args[:2] == ["container", "kill"]:
            killed.append(args[-1])
            return b""
        removed.append(args[-1])
        return b""

    tracker = containers.ContainerTracker(processes.Supervisor(), cmd, "ci-owned", {})
    specs = tracker.register_probes(built, _probe_commands())
    # Both lost create stdout -> neither in known_ids nor started_attempted!
    tracker.attempted.add(specs[("marketplace", "venv")].name)
    tracker.attempted.add(specs[("marketplace", "base")].name)
    assert tracker.reconcile({}) is False
    assert killed == []
    assert removed == [unstarted_cid]
    assert unstarted_cid in tracker.removed_ids
    assert running_cid not in tracker.removed_ids


def test_recovery_refuses_replacement_conflicted_baseline_and_started_one_off_and_reap_failed() -> (
    None
):
    inv = _compose_mod("inventory")
    containers = _compose_mod("containers")
    processes = _compose_mod("processes")
    built = _make_built_images(inv, "ci-owned")
    known_cid = "6" * 64
    replacement_cid = "7" * 64
    one_off_cid = "8" * 64
    mutated: list[list[str]] = []

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        venv_spec = probe_specs[("marketplace", "venv")]
        one_off_spec = one_off_specs["marketplace-migrate"]
        if args[:2] == ["container", "inspect"]:
            if args[-1] == one_off_cid:
                return _inspect_payload_29(
                    cid=one_off_cid,
                    name=one_off_spec.name,
                    image=one_off_spec.image_id,
                    labels=dict(one_off_spec.labels),
                    status="running",
                    running=True,
                    pid=33,
                    started_at=STARTED_AT,
                    open_stdin=False,
                    stdin_once=False,
                )
            if args[-1] == replacement_cid:
                return _inspect_payload_29(
                    cid=replacement_cid,
                    name=venv_spec.name,
                    image=venv_spec.image_id,
                    labels=dict(venv_spec.labels),
                    status="running",
                    running=True,
                    pid=34,
                    started_at=STARTED_AT,
                    entrypoint=list(venv_spec.entrypoint),
                    cmd=list(venv_spec.cmd),
                    cap_drop=["ALL"],
                    security_opt=["no-new-privileges:true"],
                )
            raise processes.Failure("command failed (status 1)")
        mutated.append(args)
        return b""

    runner = processes.Supervisor()
    tracker = containers.ContainerTracker(runner, cmd, "ci-owned", {})
    one_off_specs = tracker.register_one_offs(built)
    probe_specs = tracker.register_probes(built, _probe_commands())
    venv_spec = probe_specs[("marketplace", "venv")]
    one_off_spec = one_off_specs["marketplace-migrate"]
    tracker.attempted.update({venv_spec.name, one_off_spec.name})
    tracker.started_attempted.add(venv_spec.name)
    tracker.known_ids[venv_spec.name] = known_cid
    tracker.known_ids[one_off_spec.name] = one_off_cid
    current = {
        ("container", replacement_cid): inv.Resource(
            replacement_cid,
            frozenset({"/" + venv_spec.name}),
            frozenset(),
            venv_spec.labels,
        ),
        ("container", one_off_cid): inv.Resource(
            one_off_cid,
            frozenset({"/" + one_off_spec.name}),
            frozenset(),
            one_off_spec.labels,
        ),
    }
    assert tracker.reconcile(current) is False
    assert mutated == []

    # REAP_FAILED blocks immediately with zero Docker calls.
    runner.reap_state = "REAP_FAILED"
    with pytest.raises(processes.Failure, match="unsafe cleanup state"):
        tracker.reconcile(current)


@pytest.mark.parametrize(
    "bad_first",
    [
        {
            "status": "running",
            "running": True,
            "pid": 44,
            "started_at": STARTED_AT,
            "finished_at": FINISHED_AT,
        },
        {"status": "paused", "running": True, "pid": 44, "started_at": STARTED_AT},
        {
            "labels": {"rogue": "mutated"},
            "status": "running",
            "running": True,
            "pid": 44,
            "started_at": STARTED_AT,
        },
        {
            "entrypoint": ["/bin/bash"],
            "status": "running",
            "running": True,
            "pid": 44,
            "started_at": STARTED_AT,
        },
    ],
)
def test_reconcile_known_missing_from_inventory_refuses_contradictory_first_inspection(
    bad_first: _InspectOverrides,
) -> None:
    inv = _compose_mod("inventory")
    containers = _compose_mod("containers")
    processes = _compose_mod("processes")
    built = _make_built_images(inv, "ci-owned")
    cid = "a" * 64
    inspect_calls = [0]
    mutated: list[list[str]] = []

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        spec = specs[("marketplace", "venv")]
        if args[:2] == ["container", "inspect"]:
            inspect_calls[0] += 1
            if inspect_calls[0] == 1:
                return _probe_inspect_payload(
                    cid=cid,
                    name=spec.name,
                    image=spec.image_id,
                    labels=dict(spec.labels),
                    entrypoint=list(spec.entrypoint),
                    cmd=list(spec.cmd),
                    overrides=bad_first,
                )
            # Second observation appears validly running; MUST NOT be fetched or killed.
            return _probe_inspect_payload(
                cid=cid,
                name=spec.name,
                image=spec.image_id,
                labels=dict(spec.labels),
                entrypoint=list(spec.entrypoint),
                cmd=list(spec.cmd),
                overrides={
                    "status": "running",
                    "running": True,
                    "pid": 44,
                    "started_at": STARTED_AT,
                },
            )
        mutated.append(args)
        return b""

    tracker = containers.ContainerTracker(processes.Supervisor(), cmd, "ci-owned", {})
    specs = tracker.register_probes(built, _probe_commands())
    spec = specs[("marketplace", "venv")]
    tracker.attempted.add(spec.name)
    tracker.started_attempted.add(spec.name)
    tracker.known_ids[spec.name] = cid
    assert tracker.reconcile({}) is False
    assert inspect_calls[0] == 1
    assert mutated == []
    assert cid not in tracker.removed_ids


@pytest.mark.parametrize(
    ("reason", "overrides"),
    [
        ("baseline", {}),
        ("conflicted", {}),
        ("missing_start", {}),
        ("bad_tty", {"tty": True}),
        ("bad_stdin", {"open_stdin": False}),
        ("bad_cap_drop", {"cap_drop": ["NET_RAW"]}),
        ("bad_sec_opt", {"security_opt": []}),
        ("bad_entrypoint", {"entrypoint": ["/bin/bash"]}),
        ("bad_cmd", {"cmd": ["-c", "evil"]}),
    ],
)
def test_recovery_refuses_started_probe_with_baseline_conflict_missing_start_or_mismatched_config(
    reason: str, overrides: _InspectOverrides
) -> None:
    inv = _compose_mod("inventory")
    containers = _compose_mod("containers")
    processes = _compose_mod("processes")
    built = _make_built_images(inv, "ci-owned")
    cid = "c" * 64
    mutated: list[list[str]] = []

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        spec = specs[("marketplace", "venv")]
        if args[:2] == ["container", "inspect"]:
            merged: _InspectOverrides = {
                "status": "running",
                "running": True,
                "pid": 61,
                "started_at": STARTED_AT,
                **overrides,
            }
            return _probe_inspect_payload(
                cid=cid,
                name=spec.name,
                image=spec.image_id,
                labels=dict(spec.labels),
                entrypoint=list(spec.entrypoint),
                cmd=list(spec.cmd),
                overrides=merged,
            )
        mutated.append(args)
        return b""

    baseline = (
        {
            ("container", cid): inv.Resource(
                cid, frozenset({"/preexisting"}), frozenset(), ()
            )
        }
        if reason == "baseline"
        else {}
    )
    tracker = containers.ContainerTracker(
        processes.Supervisor(), cmd, "ci-owned", baseline
    )
    specs = tracker.register_probes(built, _probe_commands())
    spec = specs[("marketplace", "venv")]
    tracker.attempted.add(spec.name)
    tracker.known_ids[spec.name] = cid
    if reason != "missing_start":
        tracker.started_attempted.add(spec.name)
    if reason == "conflicted":
        tracker.conflicted.add(spec.name)
    current = {
        ("container", cid): inv.Resource(
            cid, frozenset({"/" + spec.name}), frozenset(), spec.labels
        )
    }
    assert tracker.reconcile(current) is False
    assert mutated == []
    assert cid not in tracker.removed_ids


# ---------------------------------------------------------------------------
# Group 5 (P2): Separated cancellation matrix & shared cleanup deadline exhaustion
# ---------------------------------------------------------------------------


class _CancelProbeDouble:
    """Shared Docker double for primary-cancel and late-signal recovery tests."""

    def __init__(
        self,
        *,
        runner: _CancelRunner,
        built: dict[str, Any],
        cid: str,
        now: list[float],
        step: float,
        failure_cls: type[Exception],
        primary_phase: str | None = None,
        primary_sig: int = signal.SIGTERM,
        late_phase: str | None = None,
    ) -> None:
        self.runner = runner
        self.built = built
        self.cid = cid
        self.now = now
        self.step = step
        self.failure_cls = failure_cls
        self.primary_phase = primary_phase
        self.primary_sig = primary_sig
        self.late_phase = late_phase
        self.spec: Any = None
        self.exists = False
        self.status = "created"
        self.running = False
        self.pid = 0
        self.started = UNSTARTED_AT
        self.finished = UNSTARTED_AT
        self.triggered = False
        self.inspect_n = 0
        self.poll_n = 0
        self.in_cleanup = False
        self.signal_sent_at: float | None = None
        self.removed_containers: list[str] = []
        self.removed_images: list[str] = []
        self.killed: list[str] = []
        self.cleanup_ops: list[tuple[list[str], float]] = []

    def _trigger_primary(self) -> None:
        if not self.triggered:
            self.triggered = True
            self.runner.cancel(self.primary_sig, None)
            self.runner.check()

    def _send_late(self) -> None:
        if self.signal_sent_at is None:
            self.signal_sent_at = self.now[0]
            self.runner.cancel(signal.SIGTERM, None)

    def _handle_ls(self, kind: str) -> bytes:
        if self.in_cleanup and self.late_phase == "inventory":
            self._send_late()
        if kind == "image":
            return "\n".join(sorted(r.key for r in self.built.values())).encode()
        if kind == "container":
            return (self.cid + "\n").encode() if self.exists else b""
        return b""

    def _handle_image(self, args: list[str]) -> bytes:
        if args[1] == "rm":
            self.removed_images.append(args[-1])
            return b""
        rec = next(
            r for r in self.built.values() if args[-1] == r.key or args[-1] in r.names
        )
        return json.dumps(
            [rec.key, sorted(rec.names), sorted(rec.digests), dict(rec.labels)]
        ).encode()

    def _handle_container_inspect(self, args: list[str]) -> bytes:
        if not self.exists:
            raise self.failure_cls("command failed (status 1)")
        if "{{json .Name}},{{json .Config.Labels}}" in args[3]:
            return json.dumps(
                [self.cid, "/" + self.spec.name, dict(self.spec.labels)]
            ).encode()
        self.inspect_n += 1
        if self.primary_phase == "pre-inspect" and self.inspect_n == 1:
            self._trigger_primary()
        if self.primary_phase == "post-inspect" and self.inspect_n == 2:
            self._trigger_primary()
        if self.in_cleanup:
            self.poll_n += 1
            if self.late_phase == "inspect" and self.poll_n == 1:
                self._send_late()
            if self.late_phase == "poll" and self.poll_n == 2:
                self._send_late()
        return _inspect_payload_29(
            cid=self.cid,
            name=self.spec.name,
            image=self.spec.image_id,
            labels=dict(self.spec.labels),
            status=self.status,
            running=self.running,
            pid=self.pid,
            started_at=self.started,
            finished_at=self.finished,
            entrypoint=list(self.spec.entrypoint),
            cmd=list(self.spec.cmd),
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
        )

    def _handle_start(self) -> bytes:
        self.status, self.running, self.pid = "running", True, 123
        self.started = STARTED_AT
        if self.late_phase is not None:
            raise self.failure_cls("primary probe start failure")
        if self.primary_phase == "start":
            self._trigger_primary()
        self.status, self.running, self.pid = "exited", False, 0
        self.finished = FINISHED_AT
        return b"ok"

    def _handle_kill(self, cid: str) -> bytes:
        if self.late_phase == "kill":
            self._send_late()
        self.killed.append(cid)
        self.status, self.running, self.pid = "exited", False, 0
        self.finished = FINISHED_AT
        return b""

    def _handle_rm(self, cid: str) -> bytes:
        if self.primary_phase == "rm" and not self.triggered:
            self._trigger_primary()
        if self.late_phase == "rm":
            self._send_late()
        self.exists = False
        self.removed_containers.append(cid)
        return b""

    def _handle_container(self, args: list[str]) -> bytes:
        action = args[1]
        if action == "create":
            self.exists = True
            if self.primary_phase == "create":
                self._trigger_primary()
            return (self.cid + "\n").encode()
        if action == "inspect":
            return self._handle_container_inspect(args)
        if action == "start":
            return self._handle_start()
        if action == "kill":
            return self._handle_kill(args[-1])
        return self._handle_rm(args[-1])

    def cmd(self, args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        assert timeout > 0
        if self.runner.cleaning:
            self.in_cleanup = True
            remaining = (
                min(self.runner.end - 3.0, self.runner.cancel_end - 2.3) - self.now[0]
            )
            assert timeout <= max(0.0, remaining) + 1e-6
            self.cleanup_ops.append((args[:2], timeout))
        if self.step > timeout:
            self.now[0] += timeout
            raise self.failure_cls("command timed out")
        self.now[0] += self.step
        if args[1] == "ls":
            return self._handle_ls(args[0])
        if args[0] == "image":
            return self._handle_image(args)
        if args[0] == "container":
            return self._handle_container(args)
        return b""


@pytest.mark.parametrize(
    "phase", ["create", "pre-inspect", "start", "post-inspect", "rm"]
)
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_primary_cancellation_during_probe_phases_stops_running_probe_within_cancel_end(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    phase: str,
    sig: int,
) -> None:
    inv = _compose_mod("inventory")
    build = _compose_mod("build")
    processes = _compose_mod("processes")
    now = [0.0]
    clock = SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda d: now.__setitem__(0, now[0] + d)
    )
    monkeypatch.setattr(processes, "time", clock)
    monkeypatch.setattr(build, "time", clock)

    run = "ci-owned"
    built = _make_built_images(inv, run)
    runner = processes.Supervisor()
    cid = "9" * 64
    double = _CancelProbeDouble(
        runner=runner,
        built=built,
        cid=cid,
        now=now,
        step=0.1,
        failure_cls=processes.Failure,
        primary_phase=phase,
        primary_sig=sig,
    )
    task = build.Construction(runner, double.cmd, run, {})
    with pytest.raises(processes.Cancelled) as caught:
        with runner.reconcile_after(task.cleanup, "CLEANUP_INCOMPLETE"):
            task.construct(lambda: None)
            task.verify()
            specs = task.containers.register_probes(built, _probe_commands())
            double.spec = specs[("marketplace", "venv")]
            task.containers.run_probe(double.spec, stdin_data=b"{}", timeout=60)
    assert caught.value.status == 128 + sig
    assert runner.reap_state == "IDLE"
    assert task.containers.settlement == "UNKNOWN"
    assert double.removed_containers == [cid]
    assert double.removed_images == []
    if phase == "start":
        assert double.killed == [cid]
    assert now[0] < runner.cancel_end
    out = capsys.readouterr().out
    assert "PROBE_SETTLEMENT_UNKNOWN" in out and "CLEANUP_INCOMPLETE" in out


@pytest.mark.parametrize("late_phase", ["inventory", "inspect", "kill", "poll", "rm"])
def test_late_signal_during_recovery_preserves_primary_failure_within_seven_seconds(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    late_phase: str,
) -> None:
    inv = _compose_mod("inventory")
    build = _compose_mod("build")
    processes = _compose_mod("processes")
    now = [0.0]
    clock = SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda d: now.__setitem__(0, now[0] + d)
    )
    monkeypatch.setattr(processes, "time", clock)
    monkeypatch.setattr(build, "time", clock)

    run = "ci-owned"
    built = _make_built_images(inv, run)
    runner = processes.Supervisor()
    cid = "a" * 64
    double = _CancelProbeDouble(
        runner=runner,
        built=built,
        cid=cid,
        now=now,
        step=0.15,
        failure_cls=processes.Failure,
        late_phase=late_phase,
    )
    task = build.Construction(runner, double.cmd, run, {})
    with pytest.raises(processes.Failure, match="primary probe start failure") as exc:
        with runner.reconcile_after(task.cleanup, "CLEANUP_INCOMPLETE"):
            task.construct(lambda: None)
            task.verify()
            specs = task.containers.register_probes(built, _probe_commands())
            double.spec = specs[("marketplace", "venv")]
            task.containers.run_probe(double.spec, stdin_data=b"{}", timeout=60)
    assert not isinstance(exc.value, processes.Cancelled)
    assert double.signal_sent_at is not None
    assert now[0] - double.signal_sent_at < 7.0
    assert double.killed == [cid]
    assert double.removed_containers == [cid]
    assert cid in task.containers.removed_ids
    assert double.removed_images == []
    op_kinds = [op for op, _t in double.cleanup_ops]
    assert op_kinds.index(["container", "kill"]) < op_kinds.index(["container", "rm"])
    out = capsys.readouterr().out
    assert "PROBE_SETTLEMENT_UNKNOWN" in out and "CLEANUP_INCOMPLETE" in out


class _LegacyFallbackCancelDouble:
    """Deadline-faithful double firing late SIGTERM during container .Id fallback."""

    def __init__(
        self,
        *,
        runner: _CancelRunner,
        built: dict[str, Any],
        cid: str,
        now: list[float],
        failure_cls: type[Exception],
    ) -> None:
        self.runner = runner
        self.built = built
        self.cid = cid
        self.now = now
        self.failure_cls = failure_cls
        self.spec: Any = None
        self.exists = False
        self.running = False
        self.canonical_failed = False
        self.legacy_invoked = False
        self.signal_sent_at: float | None = None
        self.removed_containers: list[str] = []
        self.removed_images: list[str] = []
        self.trace: list[tuple[str, float]] = []

    def _charge(self, timeout: float, cost: float) -> None:
        assert timeout > 0
        if self.runner.cleaning:
            rem = min(self.runner.end - 3.0, self.runner.cancel_end - 2.3) - self.now[0]
            assert timeout <= max(0.0, rem) + 1e-6
        if cost > timeout:
            self.now[0] += timeout
            raise self.failure_cls("command timed out")
        self.now[0] += cost

    def _inspect_overrides(self) -> _InspectOverrides:
        if self.running:
            return {
                "status": "running",
                "running": True,
                "pid": 82,
                "started_at": STARTED_AT,
            }
        if self.runner.cleaning:
            return {
                "status": "exited",
                "running": False,
                "pid": 0,
                "started_at": STARTED_AT,
                "finished_at": FINISHED_AT,
            }
        return {}

    def _handle_c_inspect(self, args: list[str], timeout: float) -> bytes:
        if "{{json .Name}},{{json .Config.Labels}}" in args[3]:
            self._charge(timeout, 0.2)
            return json.dumps(
                [self.cid, "/" + self.spec.name, dict(self.spec.labels)]
            ).encode()
        if self.runner.cleaning and not self.canonical_failed:
            assert "{{json .ID}}" in args[3]
            self._charge(timeout, 0.5)
            self.canonical_failed = True
            self.trace.append(("inspect:canonical", timeout))
            raise self.failure_cls("command failed (status 1)")
        if self.runner.cleaning and "{{json .Id}}" in args[3]:
            self.legacy_invoked = True
            self.signal_sent_at = self.now[0]
            self.runner.cancel(signal.SIGTERM, None)
            self._charge(timeout, 1.5)
            self.trace.append(("inspect:legacy", timeout))
        elif self.runner.cleaning:
            self._charge(timeout, 0.5)
            self.trace.append(("inspect:post-kill", timeout))
        else:
            self._charge(timeout, 0.2)
        return _probe_inspect_payload(
            cid=self.cid,
            name=self.spec.name,
            image=self.spec.image_id,
            labels=dict(self.spec.labels),
            entrypoint=list(self.spec.entrypoint),
            cmd=list(self.spec.cmd),
            overrides=self._inspect_overrides(),
        )

    def _handle_non_container(self, args: list[str]) -> bytes:
        if args[1] == "ls":
            if args[0] == "image":
                return "\n".join(sorted(r.key for r in self.built.values())).encode()
            if args[0] == "container":
                return (self.cid + "\n").encode() if self.exists else b""
            return b""
        if args[:2] == ["image", "inspect"]:
            rec = next(
                r
                for r in self.built.values()
                if args[-1] == r.key or args[-1] in r.names
            )
            return json.dumps(
                [rec.key, sorted(rec.names), sorted(rec.digests), dict(rec.labels)]
            ).encode()
        self.removed_images.append(args[-1])
        return b""

    def cmd(self, args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        if args[1] == "ls" or args[0] == "image":
            self._charge(timeout, 0.2)
            return self._handle_non_container(args)
        if args[:2] == ["container", "create"]:
            self._charge(timeout, 0.2)
            self.exists = True
            return (self.cid + "\n").encode()
        if args[:2] == ["container", "start"]:
            self._charge(timeout, 0.2)
            self.running = True
            raise self.failure_cls("primary probe start failure")
        if args[:2] == ["container", "inspect"]:
            return self._handle_c_inspect(args, timeout)
        if args[:2] == ["container", "kill"]:
            self._charge(timeout, 1.8)
            self.trace.append(("kill", timeout))
            self.running = False
            return b""
        self._charge(timeout, 0.2)
        self.trace.append(("rm", timeout))
        self.exists = False
        self.removed_containers.append(args[-1])
        return b""


def test_late_signal_during_container_legacy_id_fallback_preserves_primary_failure_and_bounds_budget(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    inv = _compose_mod("inventory")
    build = _compose_mod("build")
    processes = _compose_mod("processes")
    now = [0.0]
    clock = SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda d: now.__setitem__(0, now[0] + d)
    )
    monkeypatch.setattr(processes, "time", clock)
    monkeypatch.setattr(build, "time", clock)

    run = "ci-owned"
    built = _make_built_images(inv, run)
    runner = processes.Supervisor()
    cid = "d" * 64
    double = _LegacyFallbackCancelDouble(
        runner=runner,
        built=built,
        cid=cid,
        now=now,
        failure_cls=processes.Failure,
    )
    task = build.Construction(runner, double.cmd, run, {})
    with pytest.raises(processes.Failure, match="primary probe start failure") as exc:
        with runner.reconcile_after(task.cleanup, "CLEANUP_INCOMPLETE"):
            task.construct(lambda: None)
            task.verify()
            specs = task.containers.register_probes(built, _probe_commands())
            double.spec = specs[("marketplace", "venv")]
            task.containers.run_probe(double.spec, stdin_data=b"{}", timeout=60)
    assert not isinstance(exc.value, processes.Cancelled)
    assert double.canonical_failed is True and double.legacy_invoked is True
    assert double.signal_sent_at is not None
    assert now[0] - double.signal_sent_at < 7.0
    assert [step for step, _t in double.trace] == [
        "inspect:canonical",
        "inspect:legacy",
        "kill",
        "inspect:post-kill",
        "rm",
    ]
    post_signal_timeouts = [t for _step, t in double.trace[2:]]
    assert post_signal_timeouts[0] > post_signal_timeouts[1] > post_signal_timeouts[2]
    assert double.removed_containers == [cid]
    assert cid in task.containers.removed_ids
    assert double.removed_images == []
    out = capsys.readouterr().out
    assert "PROBE_SETTLEMENT_UNKNOWN" in out and "CLEANUP_INCOMPLETE" in out


@pytest.mark.parametrize("mode", ["timeout_only", "exhaust_budget", "reap_failed"])
def test_actual_blocked_kill_timeout_prevents_rm_and_cuts_off_on_exhaustion_and_reap_failed(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    inv = _compose_mod("inventory")
    containers = _compose_mod("containers")
    processes = _compose_mod("processes")
    now = [0.0]
    monkeypatch.setattr(
        processes,
        "time",
        SimpleNamespace(
            monotonic=lambda: now[0], sleep=lambda d: now.__setitem__(0, now[0] + d)
        ),
    )
    built = _make_built_images(inv, "ci-owned")
    cid1, cid2 = "e" * 64, "f" * 64
    runner = processes.Supervisor()
    runner.cancel(signal.SIGTERM, None)
    runner.end = runner.cancel_end  # 7.0 -> usable launch budget = 4.0s
    runner.cleaning = True
    calls: list[tuple[list[str], float]] = []

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        rem = min(runner.end - 3.0, runner.cancel_end - 2.3) - now[0]
        assert timeout > 0 and timeout <= max(0.0, rem) + 1e-6
        calls.append((args[:2], timeout))
        if args[:2] == ["container", "inspect"]:
            cid = args[-1]
            spec = (
                specs[("marketplace", "venv")]
                if cid == cid1
                else specs[("marketplace", "base")]
            )
            cmd_cost = 1.7 if mode == "exhaust_budget" else 0.4
            reap_cost = 0.3 if mode == "exhaust_budget" else 0.1
            assert cmd_cost <= timeout
            now[0] += cmd_cost + reap_cost
            return _probe_inspect_payload(
                cid=cid,
                name=spec.name,
                image=spec.image_id,
                labels=dict(spec.labels),
                entrypoint=list(spec.entrypoint),
                cmd=list(spec.cmd),
                overrides={
                    "status": "running",
                    "running": True,
                    "pid": 91,
                    "started_at": STARTED_AT,
                },
            )
        if args[:2] == ["container", "kill"]:
            assert timeout <= 2.0 + 1e-6
            now[0] += timeout
            if mode == "reap_failed":
                runner.reap_state = "REAP_FAILED"
            raise processes.Failure("command timed out")
        pytest.fail(f"unexpected Docker command after blocked kill: {args}")

    tracker = containers.ContainerTracker(runner, cmd, "ci-owned", {})
    specs = tracker.register_probes(built, _probe_commands())
    spec1 = specs[("marketplace", "venv")]
    spec2 = specs[("marketplace", "base")]
    for spec, cid in ((spec1, cid1), (spec2, cid2)):
        tracker.attempted.add(spec.name)
        tracker.started_attempted.add(spec.name)
        tracker.known_ids[spec.name] = cid
    current = {
        ("container", cid1): inv.Resource(
            cid1, frozenset({"/" + spec1.name}), frozenset(), spec1.labels
        ),
        ("container", cid2): inv.Resource(
            cid2, frozenset({"/" + spec2.name}), frozenset(), spec2.labels
        ),
    }
    if mode == "reap_failed":
        with pytest.raises(processes.Failure, match="unsafe cleanup state"):
            tracker.reconcile(current)
        assert [op for op, _t in calls] == [
            ["container", "inspect"],
            ["container", "kill"],
        ]
    elif mode == "exhaust_budget":
        assert tracker.reconcile(current) is False
        # Probe 1 inspect (1.7s + 0.3s reap) + blocked kill (2.0s) = 4.0s exhausted -> Probe 2 gets 0 calls!
        assert [op for op, _t in calls] == [
            ["container", "inspect"],
            ["container", "kill"],
        ]
    else:
        assert tracker.reconcile(current) is False
        # Probe 1 blocked kill (2.0s) leaves 1.5s; Probe 2 inspect (0.5s) + blocked kill (1.0s)
        assert [op for op, _t in calls] == [
            ["container", "inspect"],
            ["container", "kill"],
            ["container", "inspect"],
            ["container", "kill"],
        ]
    assert not tracker.removed_ids
    assert now[0] <= runner.cancel_end


def test_recovery_exhausted_deadline_and_blocked_kill_fail_closed_without_overrun(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inv = _compose_mod("inventory")
    containers = _compose_mod("containers")
    processes = _compose_mod("processes")
    now = [0.0]
    monkeypatch.setattr(
        processes,
        "time",
        SimpleNamespace(
            monotonic=lambda: now[0], sleep=lambda d: now.__setitem__(0, now[0] + d)
        ),
    )
    built = _make_built_images(inv, "ci-owned")
    cid = "b" * 64
    runner = processes.Supervisor()
    runner.cancel(signal.SIGTERM, None)
    runner.end = runner.cancel_end
    runner.cleaning = True
    removed: list[str] = []
    timeouts: list[float] = []

    def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
        timeouts.append(timeout)
        now[0] += 1.6  # heavy elapsed command + reaping cost
        spec = specs[("marketplace", "venv")]
        if args[:2] == ["container", "inspect"]:
            return _inspect_payload_29(
                cid=cid,
                name=spec.name,
                image=spec.image_id,
                labels=dict(spec.labels),
                status="running",
                running=True,
                pid=70,
                started_at=STARTED_AT,
                entrypoint=list(spec.entrypoint),
                cmd=list(spec.cmd),
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
            )
        if args[:2] == ["container", "kill"]:
            return b""
        removed.append(args[-1])
        return b""

    tracker = containers.ContainerTracker(runner, cmd, "ci-owned", {})
    specs = tracker.register_probes(built, _probe_commands())
    spec = specs[("marketplace", "venv")]
    tracker.attempted.add(spec.name)
    tracker.started_attempted.add(spec.name)
    tracker.known_ids[spec.name] = cid
    current = {
        ("container", cid): inv.Resource(
            cid, frozenset({"/" + spec.name}), frozenset(), spec.labels
        )
    }
    assert tracker.reconcile(current) is False
    assert removed == []
    assert all(t <= 2.0 + 1e-6 for t in timeouts)
    assert now[0] <= runner.cancel_end


# ---------------------------------------------------------------------------
# Group 6 (P1, P5): probes.verify_runtime_probes & real-Supervisor inherited stdin
# ---------------------------------------------------------------------------


def test_verify_runtime_probes_executes_six_probes_against_immutable_ids_and_validates_pairs(
    tmp_path: Path,
) -> None:
    inv = _compose_mod("inventory")
    containers = _compose_mod("containers")
    lockfile = _compose_mod("lockfile")
    probes = _compose_mod("probes")
    processes = _compose_mod("processes")

    context = _extract_committed_context(tmp_path)
    dists = lockfile.expected_distributions(context)
    built = _make_built_images(inv, "ci-owned")

    def _make_cmd(
        *, mismatch_base: bool = False
    ) -> tuple[
        _CmdCallable,
        dict[str, dict[str, Any]],
        list[tuple[str, str, str]],
        list[tuple[str, str]],
    ]:
        live: dict[str, dict[str, Any]] = {}
        created_records: list[tuple[str, str, str]] = []
        executed: list[tuple[str, str]] = []
        seq = [0]

        def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
            if args[:2] == ["container", "create"]:
                ep_idx = args.index("--entrypoint")
                image = args[ep_idx + 2]
                assert image.startswith("sha256:")
                name = args[args.index("--name") + 1]
                labels = {
                    args[i + 1].split("=", 1)[0]: args[i + 1].split("=", 1)[1]
                    for i, t in enumerate(args)
                    if t == "--label"
                }
                created_records.append(
                    (
                        labels["org.marketplace.ci.service"],
                        labels["org.marketplace.ci.probe"],
                        image,
                    )
                )
                seq[0] += 1
                cid = f"{seq[0]:064x}"
                live[cid] = {
                    "name": name,
                    "image": image,
                    "labels": labels,
                    "ep": [args[ep_idx + 1]],
                    "cmd": args[ep_idx + 3 :],
                    "exited": False,
                }
                return (cid + "\n").encode()
            if args[:2] == ["container", "inspect"]:
                rec = live[args[-1]]
                return _inspect_payload_29(
                    cid=args[-1],
                    name=rec["name"],
                    image=rec["image"],
                    labels=rec["labels"],
                    status="exited" if rec["exited"] else "created",
                    started_at=STARTED_AT if rec["exited"] else UNSTARTED_AT,
                    finished_at=FINISHED_AT if rec["exited"] else UNSTARTED_AT,
                    entrypoint=rec["ep"],
                    cmd=rec["cmd"],
                    cap_drop=["ALL"],
                    security_opt=["no-new-privileges:true"],
                )
            if len(args) == 5 and args[:4] == [
                "container",
                "start",
                "--attach",
                "--interactive",
            ]:
                rec = live[args[4]]
                rec["exited"] = True
                spec = json.loads(data.decode("utf-8"))
                executed.append((spec["service"], spec["probe"]))
                exe = (
                    f"{BASE_PREFIX}/bin/python3.13"
                    if mismatch_base and spec["probe"] == "base"
                    else f"{BASE_PREFIX}/bin/python3.14"
                )
                return _probe_payload(spec, base_executable=exe)
            assert args[:2] == ["container", "rm"]
            live.pop(args[-1])
            return b""

        return cmd, live, created_records, executed

    ok_cmd, ok_live, ok_created, ok_executed = _make_cmd()
    tracker = containers.ContainerTracker(
        processes.Supervisor(), ok_cmd, "ci-owned", {}
    )
    results = probes.verify_runtime_probes(tracker, context, built, dists)
    assert set(results) == set(inv.SERVICES)
    nonces = {
        results[svc][p]["nonce"] for svc in inv.SERVICES for p in ("venv", "base")
    }
    assert len(nonces) == 6
    assert ok_created == [
        (svc, probe, built[svc].key)
        for svc in inv.SERVICES
        for probe in ("venv", "base")
    ]
    assert len(tracker.removed_ids) == 6
    assert ok_executed == [
        (svc, probe) for svc in inv.SERVICES for probe in ("venv", "base")
    ]
    assert not ok_live

    # Pair mismatch must execute both probes with unique IDs and reject via pair check.
    bad_cmd, bad_live, bad_created, bad_executed = _make_cmd(mismatch_base=True)
    bad_tracker = containers.ContainerTracker(
        processes.Supervisor(), bad_cmd, "ci-owned", {}
    )
    with pytest.raises(processes.Failure, match="pair mismatch"):
        probes.verify_runtime_probes(bad_tracker, context, built, dists)
    assert bad_created == [
        ("marketplace", "venv", built["marketplace"].key),
        ("marketplace", "base", built["marketplace"].key),
    ]
    assert bad_executed == [("marketplace", "venv"), ("marketplace", "base")]
    assert len(bad_tracker.removed_ids) == 2
    assert not bad_live


@pytest.mark.parametrize(
    "mode",
    ["normal", "drop_stdin", "truncate_stdin", "corrupt_nonce", "strip_interactive"],
)
def test_real_supervisor_attached_stdin_end_to_end_via_fake_docker_and_negative_controls(
    tmp_path: Path, mode: str
) -> None:
    inv = _compose_mod("inventory")
    containers = _compose_mod("containers")
    lockfile = _compose_mod("lockfile")
    probes = _compose_mod("probes")
    probe_contracts = _compose_mod("probe_contracts")
    processes = _compose_mod("processes")

    context = _extract_committed_context(tmp_path)
    dists = lockfile.expected_distributions(context)
    specs_by_svc = probe_contracts.build_probe_specs(context, dists)
    built = _make_built_images(inv, "ci-owned")

    services_cfg: dict[str, dict[str, str]] = {}
    for svc in inv.SERVICES:
        services_cfg[svc] = _build_committed_synthetic_service(
            tmp_path, context, svc, specs_by_svc[svc]["venv"]
        )

    bootstrap_path = tmp_path / "inherited_bootstrap.py"
    bootstrap_path.write_text(_INHERITED_STDIN_BOOTSTRAP, encoding="utf-8")
    state_path = tmp_path / "daemon-state.json"
    state_path.write_text(
        json.dumps(
            {"containers": {}, "removed": [], "events": [], "executed_probes": []}
        ),
        encoding="utf-8",
    )
    cfg_path = tmp_path / "fake-docker-cfg.json"
    cfg_path.write_text(
        json.dumps(
            {
                "mode": mode,
                "state_path": str(state_path),
                "bootstrap_path": str(bootstrap_path),
                "services": services_cfg,
            }
        ),
        encoding="utf-8",
    )
    fake_docker = tmp_path / "fake-docker"
    fake_docker.write_text(
        f"#!{sys.executable}\n{_FAKE_DOCKER_SCRIPT}", encoding="utf-8"
    )
    fake_docker.chmod(0o755)
    env = {"PATH": "/usr/bin:/bin", "FAKE_DOCKER_CFG": str(cfg_path)}

    with processes.Supervisor() as runner:

        def cmd(args: list[str], *, data: bytes = b"", timeout: float = 10) -> bytes:
            return runner.run(
                [str(fake_docker), *args],
                cwd=tmp_path,
                env=env,
                data=data,
                timeout=timeout,
            )

        tracker = containers.ContainerTracker(runner, cmd, "ci-owned", {})
        if mode == "normal":
            results = probes.verify_runtime_probes(tracker, context, built, dists)
            assert set(results) == set(inv.SERVICES)
            assert all(set(results[s]) == {"venv", "base"} for s in inv.SERVICES)
            assert len(tracker.removed_ids) == 6
            final_state = json.loads(state_path.read_text(encoding="utf-8"))
            assert final_state["containers"] == {}
            assert len(final_state["removed"]) == 6
            assert final_state["events"].count("mode_normal_inherited_stdin") == 6
            assert final_state["events"].count("base_shim_exec") == 3
            assert sorted(final_state["executed_probes"]) == sorted(
                [[svc, probe, 0] for svc in inv.SERVICES for probe in ("venv", "base")]
            )
            assert results["marketplace"]["venv"]["distributions_count"] == 29
            assert results["marketplace"]["venv"]["city_seed_verified"] is True
            assert results["telegram-gateway"]["base"]["distributions_count"] == 0
            assert results["telegram-gateway"]["base"]["installer_scans_clean"] is True
        elif mode == "strip_interactive":
            with pytest.raises(
                processes.Failure, match="probe container verification failed"
            ):
                probes.verify_runtime_probes(tracker, context, built, dists)
            final_state = json.loads(state_path.read_text(encoding="utf-8"))
            assert "strip_interactive_applied" in final_state["events"]
            assert "start_entered" not in final_state["events"]
            assert final_state["executed_probes"] == []
        elif mode == "corrupt_nonce":
            with pytest.raises(processes.Failure, match="probe header mismatch"):
                probes.verify_runtime_probes(tracker, context, built, dists)
            final_state = json.loads(state_path.read_text(encoding="utf-8"))
            assert "mode_corrupt_nonce_applied" in final_state["events"]
            assert len(final_state["executed_probes"]) == 1
            assert final_state["executed_probes"][0][2] == 0
        else:
            with pytest.raises(processes.Failure, match=r"command failed \(status 1\)"):
                probes.verify_runtime_probes(tracker, context, built, dists)
            final_state = json.loads(state_path.read_text(encoding="utf-8"))
            assert f"mode_{mode}_applied" in final_state["events"]
            assert len(final_state["executed_probes"]) == 1
            assert final_state["executed_probes"][0][2] == 1
