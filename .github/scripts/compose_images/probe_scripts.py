"""Embedded pure-stdlib probe scripts for built service runtime and base images."""

from __future__ import annotations

BASE_FIND_SH = """set -eu
[ "$#" -eq 1 ] && [ -n "$1" ] || exit 1
script="$1"; inode=""; paths=""; nl='
'
for dir in /opt/python/* /opt/python/.[!.]* /opt/python/..?*; do
    [ -d "$dir/bin" ] || continue
    case "$dir" in *"$nl"*) exit 1 ;; esac
    for cand in "$dir"/bin/python*; do
        [ -e "$cand" ] || [ -L "$cand" ] || continue
        case "$cand" in *-config) continue ;; *"$nl"*) exit 1 ;; esac
        real_s=$(readlink -fn -- "$cand" && printf x)
        real=${real_s%x}
        case "$real" in *"$nl"*) exit 1 ;; /opt/python/*) ;; *) exit 1 ;; esac
        [ -f "$real" ] && [ -x "$real" ] || continue
        dev_ino=$(stat -Lc '%d:%i' -- "$real")
        [ -n "$inode" ] || inode="$dev_ino"
        [ "$inode" = "$dev_ino" ] || exit 1
        paths="${paths}${real}${nl}"
    done
done
[ -n "$inode" ] || exit 1
sorted=$(printf '%s' "$paths" | LC_ALL=C sort -u)
selected=$(printf '%s\\n' "$sorted" | grep -E '/python[0-9]+\\.[0-9]+$' | head -n 1 || true)
[ -n "$selected" ] || selected=$(printf '%s\\n' "$sorted" | head -n 1)
case "$selected" in *"$nl"*) exit 1 ;; /opt/python/*) ;; *) exit 1 ;; esac
[ -f "$selected" ] && [ -x "$selected" ] || exit 1
sel_s=$(readlink -fn -- "$selected" && printf x)
[ "${sel_s%x}" = "$selected" ] || exit 1
[ "$(stat -Lc '%d:%i' -- "$selected")" = "$inode" ] || exit 1
exec "$selected" -I -B -c "$script"
"""

_BASE_IMPORTS = """import json
import os
import platform
import re
import shutil
import sys
from importlib import import_module, metadata, util
"""

_VENV_IMPORTS = """import errno
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import sys
import sysconfig
from importlib import import_module, metadata, resources, util
from pathlib import Path

_STARTUP_LC_CTYPE = os.environ.get("LC_CTYPE")
"""

_PROBE_COMMON = r"""
BIN_RE = re.compile(r"^(pip|pip3(\..*)?|wheel|wheel3(\..*)?|wheel-.*|easy_install(-.*)?|uv|uvx)$")
META_RE = re.compile(r"^(pip|setuptools|wheel|pkg_resources|_distutils_hack|distutils-precedence\.pth|ensurepip|uv)([-_.].*)?$")
VER_EXE_RE = re.compile(r"^python[0-9]+\.[0-9]+$")

def req(cond, msg):
    if not cond:
        raise SystemExit(msg)

def _no_dups(pairs):
    out = {}
    for k, v in pairs:
        req(k not in out, "duplicate json key")
        out[k] = v
    return out

def load_spec(expected_probe):
    raw = sys.stdin.read()
    req(bool(raw.strip()), "empty spec")
    try:
        spec = json.loads(raw, object_pairs_hook=_no_dups)
    except ValueError:
        raise SystemExit("invalid spec json") from None
    req(isinstance(spec, dict) and spec.get("probe") == expected_probe, "bad spec")
    return spec

def check_identity(spec):
    req((os.getuid(), os.geteuid(), os.getgid(), os.getegid()) == (10001,) * 4, "uid/gid")
    req(platform.python_implementation() == "CPython", "not CPython")
    req(platform.python_version() == spec["python_version"], "python version mismatch")
    req(sys.flags.isolated == 1 and sys.flags.dont_write_bytecode == 1, "missing -I -B")

def _collect_python_exes():
    req(os.path.isdir("/opt/python"), "missing /opt/python")
    inodes, canon = set(), set()
    for entry in sorted(os.listdir("/opt/python")):
        bdir = f"/opt/python/{entry}/bin"
        if os.path.isdir(bdir):
            for name in sorted(os.listdir(bdir)):
                if not name.startswith("python") or name.endswith("-config"):
                    continue
                real = os.path.realpath(f"{bdir}/{name}", strict=True)
                req("\n" not in entry and "\n" not in name and "\n" not in real, "ambiguous interpreter path")
                req(real.startswith("/opt/python/"), "base interpreter escapes /opt/python")
                if os.path.isfile(real) and os.access(real, os.X_OK):
                    st = os.stat(real)
                    inodes.add((st.st_dev, st.st_ino))
                    canon.add(real)
    return inodes, canon

def resolve_base_interpreter():
    inodes, canon = _collect_python_exes()
    req(len(inodes) == 1 and bool(canon), "expected single physical base interpreter")
    sorted_paths = sorted(canon)
    selected = next((p for p in sorted_paths if VER_EXE_RE.fullmatch(os.path.basename(p))), sorted_paths[0])
    real_exec = os.path.realpath(sys.executable, strict=True)
    req(selected in canon and real_exec in canon, "executable outside canonical set")
    st_exec = os.stat(real_exec)
    req((st_exec.st_dev, st_exec.st_ino) == next(iter(inodes)), "inode mismatch")
    return selected, sorted_paths

def check_distributions(expected):
    found = {}
    for dist in metadata.distributions():
        name, ver = dist.metadata.get("Name"), dist.version
        req(isinstance(name, str) and bool(name) and isinstance(ver, str) and bool(ver), "bad dist")
        norm = re.sub(r"[-_.]+", "-", name).lower()
        req(norm not in found, f"duplicate dist {norm}")
        found[norm] = ver
    req(found == expected, "distributions mismatch")
    return len(found)

def check_forbidden(mods):
    for mod in mods:
        req(util.find_spec(mod) is None, f"forbidden spec {mod}")
        try:
            import_module(mod)
        except ModuleNotFoundError as exc:
            req(exc.name == mod, f"unexpected missing dep for {mod}")
        else:
            raise SystemExit(f"forbidden import succeeded {mod}")
    return len(mods)

def _fail_walk(err):
    raise SystemExit(f"traversal error: {err}")

def _scan_dir_names(path, pattern, label):
    if os.path.isdir(path):
        for name in os.listdir(path):
            req(pattern.fullmatch(name) is None, f"forbidden {label}: {name}")

def _walk_installers(root):
    if not os.path.lexists(root):
        return
    for dp, dirs, files in os.walk(root, followlinks=False, onerror=_fail_walk):
        req("ensurepip" not in dirs and "ensurepip" not in files, "ensurepip found")
        req(not any(f.endswith(".whl") for f in files), "wheel file found")
        sp = os.path.join(dp, "site-packages")
        if os.path.islink(sp):
            target = os.path.realpath(sp, strict=True)
            req(target.startswith(("/opt/venv/", "/opt/python/")) and os.path.isdir(target), f"escape {sp}")
            _scan_dir_names(target, META_RE, "meta")
        if os.path.basename(dp) == "site-packages":
            _scan_dir_names(dp, META_RE, "meta")

def check_installers(roots):
    for bad in ("/build", "/opt/python/.lock", "/opt/python/.temp"):
        req(not os.path.lexists(bad), f"forbidden path {bad}")
    for tool in ("pip", "pip3", "wheel", "easy_install", "uv", "uvx"):
        req(shutil.which(tool) is None, f"forbidden tool on PATH: {tool}")
    py_bins = [f"/opt/python/{e}/bin" for e in os.listdir("/opt/python")]
    for bdir in filter(None, ["/opt/venv/bin", *os.environ.get("PATH", "").split(":"), *py_bins]):
        _scan_dir_names(bdir, BIN_RE, "binary")
    for root in roots:
        _walk_installers(root)

def emit_result(spec, probe, base_prefix, selected, canon_paths, dists, forbid, extra):
    payload = {
        "ok": True, "service": spec["service"], "probe": probe, "nonce": spec["nonce"],
        "python_version": spec["python_version"], "base_prefix": base_prefix, "base_executable": selected,
        "base_canonical_paths": canon_paths, "physical_interpreter_count": 1, "distributions_count": dists, "forbidden_checked_count": forbid, **extra,
    }
    sys.stdout.write(f"{spec['begin_marker']}\n{json.dumps(payload, sort_keys=True, separators=(',', ':'))}\n{spec['end_marker']}\n")
"""

_BASE_BODY = r"""def main():
    spec = load_spec("base")
    check_identity(spec)
    base_prefix = os.path.realpath(sys.base_prefix, strict=True)
    req(os.path.realpath(sys.prefix, strict=True) == base_prefix and base_prefix.startswith("/opt/python/"), "bad base prefix")
    selected, canon_paths = resolve_base_interpreter()
    check_installers(("/opt/python", "/opt/venv", "/app"))
    emit_result(spec, "base", base_prefix, selected, canon_paths, check_distributions(spec["expected_distributions"]), check_forbidden(spec["forbidden_modules"]), {"installer_scans_clean": True})
main()
"""

_VENV_BODY = r"""SITE_PACKAGES = "/opt/venv/lib/python3.14/site-packages"
WRITE_ERRNOS = {errno.EROFS, errno.EACCES, errno.EPERM}
COERCED_LC_CTYPE = ("C.UTF-8", "C.utf8")
MAX_INITIAL_ENV_BYTES = 65536

def _read_initial_env():
    try:
        with open("/proc/self/environ", "rb") as fh:
            raw = fh.read(MAX_INITIAL_ENV_BYTES + 1)
        req(0 < len(raw) <= MAX_INITIAL_ENV_BYTES and raw.endswith(b"\x00"), "invalid initial env")
        entries = raw[:-1].decode("utf-8").split("\x00")
    except OSError:
        raise SystemExit("unreadable initial env") from None
    except UnicodeDecodeError:
        raise SystemExit("invalid initial env") from None
    initial = {}
    for entry in entries:
        key, sep, val = entry.partition("=")
        req(bool(sep) and bool(key), "invalid initial env")
        req(key not in initial, "duplicate initial env key")
        initial[key] = val
    return initial

def _check_env(expected):
    req(os.getcwd() == "/app" and not os.path.lexists("/nonexistent"), "bad cwd/home")
    for k, v in expected.items():
        req(os.environ.get(k) == v, f"env mismatch {k}")
    extra = set(os.environ) - set(expected) - {"HOSTNAME", "HOME"}
    req(not extra or extra == {"LC_CTYPE"}, "unexpected env var")
    req(os.environ.get("HOME", "/nonexistent") == "/nonexistent", "unexpected HOME")
    if not extra:
        req(_STARTUP_LC_CTYPE is None, "LC_CTYPE changed after startup")
        return
    req(os.environ["LC_CTYPE"] in COERCED_LC_CTYPE, "unexpected LC_CTYPE")
    req(os.environ["LC_CTYPE"] == _STARTUP_LC_CTYPE, "LC_CTYPE changed after startup")
    initial = _read_initial_env()
    req("LC_CTYPE" not in initial, "injected LC_CTYPE")
    req(initial == {k: v for k, v in os.environ.items() if k != "LC_CTYPE"}, "initial env mismatch")

def _check_origin(mod_name, rel_path, roots):
    origin = getattr(import_module(mod_name), "__file__", None)
    req(isinstance(origin, str) and not os.path.islink(origin) and os.path.isfile(origin), "bad origin")
    resolved = Path(origin).resolve(strict=True)
    req(any(resolved == r / rel_path for r in roots), f"wrong origin {mod_name}")

def _check_imports_and_seed(spec):
    purelib, platlib = (Path(sysconfig.get_path(k)).resolve(strict=True) for k in ("purelib", "platlib"))
    req(str(purelib) == SITE_PACKAGES and str(platlib) == SITE_PACKAGES, "bad site-packages")
    for mod_name, rel in spec["service_modules"].items():
        _check_origin(mod_name, rel, (purelib,))
    for mod_name, rel in spec["dependency_modules"].items():
        _check_origin(mod_name, rel, (purelib, platlib))
    seed = spec["city_seed"]
    if seed is None:
        return False
    rpath = os.fspath(resources.files(seed["package"]).joinpath(seed["resource"]))
    st = os.lstat(rpath)
    req(stat.S_ISREG(st.st_mode) and st.st_uid == 0 and st.st_gid == 0 and (st.st_mode & 0o6022) == 0, "bad seed")
    req(Path(rpath).resolve(strict=True) == purelib / seed["rel_path"], "bad seed path")
    req(hashlib.sha256(Path(rpath).read_bytes()).hexdigest() == seed["sha256"], "seed sha256")
    return True

def _check_entry(full, allowed_links, allow_symlinks):
    st = os.lstat(full)
    req(st.st_uid == 0 and st.st_gid == 0, f"non-root {full}")
    if stat.S_ISLNK(st.st_mode):
        req(allow_symlinks, f"forbidden symlink {full}")
        target = os.path.realpath(full, strict=True)
        req(any(target.startswith(r + "/") for r in allowed_links), f"escape {full}")
        return
    req((stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)) and (st.st_mode & 0o6022) == 0, full)

def _check_tree(root, allowed_links, allow_symlinks):
    req(stat.S_ISDIR(os.lstat(root).st_mode), f"not dir {root}")
    _check_entry(root, (), False)
    for dp, dirs, files in os.walk(root, followlinks=False, onerror=_fail_walk):
        for name in (*dirs, *files):
            _check_entry(os.path.join(dp, name), allowed_links, allow_symlinks)

def _check_app(spec):
    req(stat.S_IMODE(os.lstat("/app").st_mode) == 0o755, "bad /app mode")
    found_dirs, found_files = [""], {}
    for dp, dirs, files in os.walk("/app", followlinks=False, onerror=_fail_walk):
        for dname in dirs:
            req(dname != "__pycache__", "pycache in /app")
            found_dirs.append(os.path.relpath(os.path.join(dp, dname), "/app"))
        for fname in files:
            req(not fname.endswith((".pyc", ".mako")), f"forbidden /app file {fname}")
            full = os.path.join(dp, fname)
            found_files[os.path.relpath(full, "/app")] = hashlib.sha256(Path(full).read_bytes()).hexdigest()
    req(sorted(found_dirs) == sorted(spec["expected_app_dirs"]), "/app dirs mismatch")
    req(found_files == spec["expected_app_files"], "/app files mismatch")
    if spec["alembic_ini_required"]:
        st = os.lstat("/app/alembic.ini")
        req(stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o644, "bad alembic.ini")
    return len(found_dirs), len(found_files)

def _check_writes(spec):
    probes = [(t, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600) for t in spec["write_probe_targets"]]
    probes += [(t, os.O_WRONLY | os.O_APPEND, 0) for t in spec["append_probe_targets"]]
    for target, flags, mode in probes:
        try:
            fd = os.open(target, flags, mode) if mode else os.open(target, flags)
        except OSError as exc:
            req(exc.errno in WRITE_ERRNOS, f"unexpected write errno {target}")
        else:
            os.close(fd)
            raise SystemExit(f"write unexpectedly succeeded {target}")
    return len(probes)

def main():
    spec = load_spec("venv")
    check_identity(spec)
    req(sys.prefix == "/opt/venv" and sys.executable == "/opt/venv/bin/python", "bad venv exe")
    base_prefix = os.path.realpath(sys.base_prefix, strict=True)
    req(base_prefix.startswith("/opt/python/"), "bad base prefix")
    _check_env(spec["expected_env"])
    selected, canon_paths = resolve_base_interpreter()
    dists = check_distributions(spec["expected_distributions"])
    seed_ok = _check_imports_and_seed(spec)
    forbid = check_forbidden(spec["forbidden_modules"])
    check_installers(("/opt/python", "/opt/venv", "/app"))
    for root, links, sym in (("/opt/python", ("/opt/python",), True), ("/opt/venv", ("/opt/venv", "/opt/python"), True), ("/app", (), False)):
        _check_tree(root, links, sym)
    app_dirs, app_files = _check_app(spec)
    emit_result(spec, "venv", base_prefix, selected, canon_paths, dists, forbid, {
        "service_modules_count": len(spec["service_modules"]), "dependency_modules_count": len(spec["dependency_modules"]),
        "write_probes_rejected": _check_writes(spec), "app_dirs_count": app_dirs, "app_files_count": app_files, "city_seed_verified": seed_ok,
    })
main()
"""

BASE_SCRIPT = _BASE_IMPORTS + _PROBE_COMMON + _BASE_BODY
VENV_SCRIPT = _VENV_IMPORTS + _PROBE_COMMON + _VENV_BODY
