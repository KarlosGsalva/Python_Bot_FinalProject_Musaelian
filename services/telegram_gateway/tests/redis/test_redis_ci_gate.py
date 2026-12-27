"""Exercise the actual Gateway Redis workflow scripts, without starting Redis."""

import ast
import re
import signal
import subprocess
import sys
import textwrap
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[4]
WORKFLOW = ROOT / ".github/workflows/gateway-ci.yml"
ACL_TEST = Path(__file__).with_name("test_redis.py")
REDIS = "services.telegram_gateway.tests.redis.test_redis"
FSM = "services.telegram_gateway.tests.bot.test_redis_fsm"
CASES = (
    [
        (REDIS, name)
        for name in (
            "test_fsm_commands",
            "test_unauthenticated_connection",
            "test_unreachable_server",
        )
    ]
    + [(REDIS, f"test_forbidden_commands[command{i}]") for i in range(10)]
    + [(FSM, "test_native_fsm_isolation_expiry_and_recovery")]
    + [
        (FSM, f"test_registration_with_native_redis[{value}]")
        for value in (True, False)
    ]
)
COMMANDS = [
    ("GET", "marketplace:rl:test"),
    ("SET", "marketplace:rl:test", "blocked", "NX", "XX"),
    ("GET", "unprefixed:key"),
    ("SET", "unprefixed:key", "blocked", "NX", "XX"),
    ("EVAL", "return 1", "0"),
    ("FLUSHDB", "INVALID"),
    ("FLUSHALL", "INVALID"),
    ("CONFIG", "GET", "*"),
    ("ACL", "LIST"),
    ("KEYS", "*"),
]


def job() -> str:
    source = WORKFLOW.read_text()
    assert "\n  gateway-redis-integration:\n" in source, "Gateway Redis job is missing"
    return re.split(
        r"\n  [\w-]+:\n", source.split("\n  gateway-redis-integration:\n", 1)[1]
    )[0]


def script(marker: str) -> str:
    source = job()
    if marker == "VALIDATE":
        body = source.split("# BEGIN VALIDATOR\n", 1)[1].split("# END VALIDATOR", 1)[0]
        return textwrap.dedent(body) + "\nvalidate(sys.argv[1])\n"
    body = source.split(f"<<'{marker}'\n", 1)[1].split(f"\n          {marker}\n", 1)[0]
    return textwrap.dedent(body)


def report() -> ET.Element:
    root = ET.Element("testsuites")
    suite = ET.SubElement(
        root, "testsuite", tests="16", skipped="0", failures="0", errors="0"
    )
    for classname, name in CASES:
        ET.SubElement(suite, "testcase", classname=classname, name=name)
    return root


def validate(path: Path) -> int:
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-", str(path)],
        input=script("VALIDATE"),
        text=True,
        capture_output=True,
        timeout=5,
    )
    return result.returncode


def test_gate_accepts_required_and_additional_distinct_cases(tmp_path: Path) -> None:
    root = report()
    path = tmp_path / "report.xml"
    properties = ET.SubElement(root[0], "properties")
    ET.SubElement(properties, "property", name="runner", value="local")
    ET.SubElement(root[0][0], "system-out").text = "harmless optional pytest output"
    ET.ElementTree(root).write(path)
    assert validate(path) == 0
    suite = ET.SubElement(
        root, "testsuite", tests="1", skipped="0", failures="0", errors="0"
    )
    ET.SubElement(
        suite, "testcase", classname="another.module", name="test_fsm_commands"
    )
    root.set("tests", "17")
    for key in ("errors", "failures", "skipped"):
        root.set(key, "0")
    ET.ElementTree(root).write(path)
    assert validate(path) == 0


def reject(root: ET.Element, path: Path) -> None:
    ET.ElementTree(root).write(path)
    assert validate(path) != 0


@pytest.mark.parametrize("data", [None, "", "<broken"])
def test_missing_or_unreadable_report(tmp_path: Path, data: str | None) -> None:
    path = tmp_path / "report.xml"
    if data is not None:
        path.write_text(data)
    assert validate(path) != 0


@pytest.mark.parametrize(
    ("scope", "key", "value"),
    [
        ("suite", "tests", None),
        ("suite", "tests", "15"),
        ("suite", "tests", "-1"),
        ("suite", "tests", "16.0"),
        ("suite", "tests", "sixteen"),
        ("suite", "skipped", "1"),
        ("suite", "errors", "1"),
        ("suite", "failures", "1"),
        ("root", "tests", "17"),
        ("root", "errors", None),
    ],
)
def test_bad_counters(tmp_path: Path, scope: str, key: str, value: str | None) -> None:
    root = report()
    element = root[0]
    if scope == "root":
        root.attrib.update(element.attrib)
        element = root
    if value is None:
        del element.attrib[key]
    else:
        element.set(key, value)
    reject(root, tmp_path / "report.xml")


@pytest.mark.parametrize(
    "defect", ["empty", "wrong-root", "nested", "hidden", "skipped", "failure", "error"]
)
def test_unexpected_report_structure(tmp_path: Path, defect: str) -> None:
    root = report()
    if defect == "empty":
        root.clear()
    elif defect == "wrong-root":
        root.tag = "reports"
    elif defect == "nested":
        ET.SubElement(root[0], "testsuite")
    elif defect == "hidden":
        ET.SubElement(ET.SubElement(root[0][0], "unexpected"), "testcase")
    else:
        ET.SubElement(root[0][0], defect)
    reject(root, tmp_path / "report.xml")


@pytest.mark.parametrize(
    ("index", "key", "value"),
    [
        (1, "name", "test_fsm_commands"),
        (0, "classname", "unrelated.module"),
        (5, "name", "other_acl"),
        (-1, "name", "other_registration"),
        (0, "name", " "),
        (0, "classname", " "),
        (0, "name", " test_fsm_commands"),
    ],
)
def test_wrong_or_missing_case(
    tmp_path: Path, index: int, key: str, value: str
) -> None:
    root = report()
    root[0][index].set(key, value)
    reject(root, tmp_path / "report.xml")


def verify_matrix(source: str) -> None:
    node = next(
        n
        for n in ast.parse(source).body
        if isinstance(n, ast.FunctionDef) and n.name == "test_forbidden_commands"
    )
    decorator = next(
        d
        for d in node.decorator_list
        if isinstance(d, ast.Call) and ast.unparse(d.func) == "pytest.mark.parametrize"
    )
    assert ast.literal_eval(decorator.args[0]) == "command"
    assert ast.literal_eval(decorator.args[1]) == COMMANDS
    assert ast.unparse(node.body[-1]) == "run(exercise())"
    guard = next(
        n
        for n in ast.walk(node)
        if isinstance(n, ast.With)
        and ast.unparse(n.items[0].context_expr) == "pytest.raises(NoPermissionError)"
    )
    assert [ast.unparse(stmt) for stmt in guard.body] == [
        "await client.execute_command(*command)"
    ]


def test_exact_acl_matrix_and_substitution_control() -> None:
    source = ACL_TEST.read_text()
    verify_matrix(source)
    with pytest.raises(AssertionError):
        verify_matrix(source.replace('("CONFIG", "GET", "*")', '("KEYS", "*")'))


@pytest.mark.parametrize("scope", ["root", "suite", "case"])
@pytest.mark.parametrize(
    ("key", "value"), [("status", "notrun"), ("result", "skipped"), ("disabled", "1")]
)
def test_contradictory_outcome_attribute(
    tmp_path: Path, scope: str, key: str, value: str
) -> None:
    root = report()
    element = {"root": root, "suite": root[0], "case": root[0][0]}[scope]
    element.set(key, value)
    reject(root, tmp_path / "report.xml")


def record_matrix(source: str) -> None:
    from redis.exceptions import NoPermissionError

    calls: list[tuple[str, ...]] = []
    module = ModuleType("acl_regression")
    exec(compile(source, str(ACL_TEST), "exec"), module.__dict__)

    class Recorder:
        async def __aenter__(self) -> Recorder:
            return self

        async def __aexit__(self, *_: object) -> None:
            pass

        async def execute_command(self, *command: str) -> None:
            calls.append(command)
            raise NoPermissionError("Synthetic permission denial")

    module.__dict__["create_gateway_redis_client"] = lambda _: Recorder()
    check = module.test_forbidden_commands
    for command in COMMANDS:
        check(object(), command)
    assert calls == COMMANDS


def test_acl_actual_command_arguments() -> None:
    source = ACL_TEST.read_text()
    record_matrix(source)
    altered = source.replace(
        "            with pytest.raises(NoPermissionError):\n                await client.execute_command(*command)",
        "            command = ('GET', 'unprefixed:key')\n            with pytest.raises(NoPermissionError):\n                await client.execute_command(*command)",
    )
    assert altered != source
    verify_matrix(altered)
    with pytest.raises(AssertionError):
        record_matrix(altered)


def supervisor() -> ModuleType:
    module = ModuleType("gateway_redis_workflow")
    exec(compile(script("LIFECYCLE"), str(WORKFLOW), "exec"), module.__dict__)
    return module


class FakeRunner:
    """A stateful Docker CLI/process double; keep all real services untouched."""

    def __init__(self, path: Path, fault: str = "") -> None:
        self.path = path
        self.fault = fault
        self.project = ""
        self.items: dict[str, set[str]] = {
            "container": set(),
            "network": set(),
            "volume": set(),
        }
        self.started = self.probed = self.tested = False
        self.passwords: dict[str, str] = {}

    def docker(self, args: list[str], env: dict[str, str]) -> tuple[int, str]:
        secrets = {k: v for k, v in env.items() if k.endswith("PASSWORD")}
        if args[0] == "compose":
            return self.compose(args, env, secrets)
        assert not secrets
        if args[0] == "port":
            assert args == ["port", "fresh-container", "6379/tcp"]
            return 0, {
                "wildcard": "0.0.0.0:12345\n",
                "multiline": "127.0.0.1:12345\n127.0.0.1:12346\n",
                "range": "127.0.0.1:65536\n",
                "zero": "127.0.0.1:0\n",
                "bad-port": "junk",
            }.get(self.fault, "127.0.0.1:12345\n")
        kind, op = args[:2]
        if op == "ls":
            return self.listing(kind, args)
        if op == "inspect":
            return self.inspect(kind, args)
        assert op == "rm" and args[-1] in self.items[kind]
        assert args[-1] != "stopped-dev" and not args[-1].startswith("preexisting")
        if self.fault in {"cleanup", "both"} and kind == "container":
            return 45, ""
        self.items[kind].remove(args[-1])
        return 0, ""

    def compose(
        self, args: list[str], env: dict[str, str], secrets: dict[str, str]
    ) -> tuple[int, str]:
        assert args == [
            "compose",
            "--env-file",
            "/dev/null",
            "-p",
            self.project,
            "-f",
            "docker/redis.compose.yml",
            "up",
            "-d",
            "--wait",
            "--wait-timeout",
            "90",
            "redis-test",
        ]
        self.started = True
        assert env["REDIS_TEST_PORT"] == "0"
        assert set(secrets) == {
            "MARKETPLACE_TEST_REDIS_PASSWORD",
            "GATEWAY_TEST_REDIS_PASSWORD",
            "MARKETPLACE_REDIS_PASSWORD",
            "GATEWAY_REDIS_PASSWORD",
        }
        assert len(set(secrets.values())) == 4
        self.passwords = secrets
        self.items["network"].add("fresh-network")
        if self.fault == "partial":
            return 24, ""
        self.items["container"].add("fresh-container")
        if self.fault == "stopped":
            self.items["container"].add("stopped-dev")
        return 0, ""

    def listing(self, kind: str, args: list[str]) -> tuple[int, str]:
        if kind == "container":
            assert "-a" in args
        if "--filter" not in args:
            return 0, f"preexisting-{kind}\n"
        label = args[args.index("--filter") + 1]
        assert label.startswith("label=com.docker.compose.project=gwredis-")
        self.project = label.rsplit("=", 1)[1]
        if self.fault == "collision" and kind == "network":
            return 0, "preexisting-network\n"
        if self.fault == "preexisting" and self.started and kind == "container":
            return 0, "preexisting-container\n"
        return 0, "\n".join(sorted(self.items[kind]))

    def inspect(self, kind: str, args: list[str]) -> tuple[int, str]:
        fmt, target = args[-2:]
        assert target in self.items[kind]
        if "com.docker.compose.project" in fmt:
            return (
                0,
                "foreign"
                if self.fault == "foreign" and kind == "container"
                else self.project,
            )
        if "com.docker.compose.service" in fmt:
            return 0, "redis-dev" if target == "stopped-dev" else "redis-test"
        if "com.docker.compose.network" in fmt:
            return 0, "default"
        assert "Health.Status" in fmt
        assert "State.Running" in fmt
        return 0, {"health": "true unhealthy", "not-running": "false healthy"}.get(
            self.fault, "true healthy"
        )

    def child(self, args: list[str], env: dict[str, str]) -> tuple[int, str]:
        assert not (set(self.passwords) & env.keys())
        assert (
            not {
                "MARKETPLACE_TEST_REDIS_URL",
                "MARKETPLACE_REDIS_URL",
                "GATEWAY_REDIS_URL",
            }
            & env.keys()
        )
        password = self.passwords["GATEWAY_TEST_REDIS_PASSWORD"]
        assert (
            env["GATEWAY_TEST_REDIS_URL"]
            == f"redis://gateway_fsm:{password}@127.0.0.1:12345/0"
        )
        assert args[:3] == [str(self.path / "bin/python"), "-I", "-B"]
        if args[3] == "-c":
            self.probed = True
            assert all(
                name in args[4]
                for name in (
                    "async with create_gateway_redis_client",
                    "check_gateway_redis_connection",
                    'GatewayRedisSettings(os.environ["GATEWAY_TEST_REDIS_URL"])',
                )
            )
            if self.fault == "cancel":
                signal.raise_signal(signal.SIGTERM)
            return (32 if self.fault == "wrong-auth" else 0), ""
        assert self.probed
        self.tested = True
        report_path = self.path / "gateway-redis-junit.xml"
        assert args[3:] == [
            "-m",
            "pytest",
            "-m",
            "redis",
            "services/telegram_gateway/tests",
            "-o",
            f"cache_dir={self.path}/pytest-cache",
            f"--junitxml={report_path}",
        ]
        if self.fault != "missing-report":
            ET.ElementTree(report()).write(report_path)
        return (37 if self.fault in {"pytest", "both"} else 0), ""

    def __call__(
        self,
        args: list[str],
        *,
        env: dict[str, str],
        timeout: float,
        stdin: int,
        stderr: int,
        stdout: int,
        text: bool,
        check: bool,
    ) -> subprocess.CompletedProcess[str]:
        assert 0 < timeout <= 240
        assert stdin == stderr == subprocess.DEVNULL and text and not check
        if args[0] == "docker":
            code, out = self.docker(args[1:], env)
        else:
            assert stdout == subprocess.DEVNULL
            code, out = self.child(args, env)
        return subprocess.CompletedProcess(args, code, out, "")


@pytest.mark.parametrize(
    ("fault", "status", "reached"),
    [
        ("", 0, "pytest"),
        ("partial", 24, "startup"),
        ("collision", 1, "preflight"),
        ("preexisting", 1, "startup"),
        ("foreign", 1, "startup"),
        ("stopped", 1, "startup"),
        ("wildcard", 1, "startup"),
        ("multiline", 1, "startup"),
        ("range", 1, "startup"),
        ("zero", 1, "startup"),
        ("bad-port", 1, "startup"),
        ("health", 1, "startup"),
        ("not-running", 1, "startup"),
        ("stale", 1, "startup"),
        ("wrong-auth", 32, "probe"),
        ("cancel", 143, "probe"),
        ("pytest", 37, "pytest"),
        ("both", 37, "pytest"),
        ("cleanup", 1, "pytest"),
        ("missing-report", 1, "pytest"),
    ],
)
def test_actual_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fault: str,
    status: int,
    reached: str,
) -> None:
    fake = FakeRunner(tmp_path, fault)
    module = supervisor()
    monkeypatch.setattr(module, "run_group", fake)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(tmp_path))
    for name in (*module.PASSWORDS, "MARKETPLACE_TEST_REDIS_URL", "GATEWAY_REDIS_URL"):
        monkeypatch.setenv(name, "parent-environment-canary")
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    if fault == "stale":
        (tmp_path / "gateway-redis-junit.xml").write_text("stale")
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        try:
            actual = module.lifecycle()
        except module.GateError as exc:
            actual = exc.status
        assert actual == status
    finally:
        for sig, old in previous.items():
            signal.signal(sig, old)
    assert (fake.started, fake.probed, fake.tested) == (
        reached != "preflight",
        reached in {"probe", "pytest"},
        reached == "pytest",
    )
    out, err = capsys.readouterr()
    assert "::add-mask::" not in out + err
    assert "parent-environment-canary" not in out + err
    for secret in fake.passwords.values():
        assert secret not in out + err
    assert not fake.items["network"]
    remains = set()
    if fault in {"preexisting", "foreign", "cleanup", "both"}:
        remains.add("fresh-container")
    elif fault == "stopped":
        remains.add("stopped-dev")
    assert fake.items["container"] == remains


def test_teardown_obeys_one_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    module = supervisor()
    resources = module.Resources("example")
    resources.deadline = 40
    monkeypatch.setattr(time, "monotonic", lambda: 41)
    with pytest.raises(module.GateError, match="deadline"):
        resources.docker("container", "ls")


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (
            '"-m", "redis", "services/telegram_gateway/tests"',
            '"-m", "not redis", "services/telegram_gateway/tests"',
            "not redis",
        ),
        ("resources.cleanup()", "pass  # omitted teardown", "fresh-network"),
    ],
)
def test_workflow_mutation_controls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    old: str,
    new: str,
    expected: str,
) -> None:
    real = script("LIFECYCLE")
    assert real.count(old) == 1
    monkeypatch.setattr(
        sys.modules[__name__], "script", lambda _: real.replace(old, new)
    )
    with pytest.raises(AssertionError, match=expected):
        test_actual_lifecycle(tmp_path, monkeypatch, capsys, "", 0, "pytest")


def workflow_step() -> str:
    return textwrap.dedent(
        job().split(
            "- name: Verify isolated Gateway Redis integration\n        run: |\n", 1
        )[1]
    )


def fake_startup(tmp_path: Path) -> Path:
    executable = tmp_path / "docker"
    executable.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent("""
        import os
        import signal
        import sys
        import time
        from pathlib import Path
        root = Path(__file__).parent
        if sys.argv[1] == "compose":
            if os.fork() == 0:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                (root / "descendant").write_text(str(os.getpid()))
                time.sleep(2)
                (root / "too-late").touch()
                os._exit(0)
            time.sleep(20)
        elif (root / "descendant").exists():
            child = (root / "descendant").read_text()
            if Path("/proc", child).exists():
                (root / "reconciled-too-soon").touch()
            (root / "reconciled").touch()
        """).strip()
        + "\n"
    )
    executable.chmod(0o700)
    return executable


def await_descendant(tmp_path: Path, process: subprocess.Popen[str]) -> int:
    deadline = time.monotonic() + 8
    while not (tmp_path / "descendant").exists():
        assert process.poll() is None
        assert time.monotonic() < deadline
        time.sleep(0.02)
    content = (tmp_path / "descendant").read_text()
    assert content.isdecimal()
    return int(content)


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_actual_bash_entry_cancels_descendant(
    tmp_path: Path, sig: signal.Signals
) -> None:
    fake_startup(tmp_path)
    env = {
        "PATH": f"{tmp_path}:/usr/bin:/bin",
        "UV_PROJECT_ENVIRONMENT": str(Path(sys.executable).parent.parent),
        "RUNNER_TEMP": str(tmp_path),
    }
    with subprocess.Popen(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", workflow_step()],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            child = await_descendant(tmp_path, process)
            process.send_signal(sig)
            _, stderr = process.communicate(timeout=10)
            assert process.returncode == 128 + sig, stderr
            assert not Path("/proc", str(child)).exists()
            assert (tmp_path / "reconciled").exists()
            assert not (tmp_path / "reconciled-too-soon").exists()
            assert not (tmp_path / "too-late").exists()
            assert not (tmp_path / "gateway-redis-junit.xml").exists()
        finally:
            if process.poll() is None:
                process.terminate()
                process.communicate(timeout=10)


def test_group_timeout_reaps_delayed_startup(tmp_path: Path) -> None:
    exe = fake_startup(tmp_path)
    script_code = script("LIFECYCLE").split('if __name__ == "__main__":', 1)[0]
    script_code += textwrap.dedent("""
        enable_subreaper()
        try:
            invoke([sys.argv[1], "compose"], os.environ, 1, "test group")
        except GateError as exc:
            sys.exit(exc.status)
        """)
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-", str(exe)],
        input=script_code,
        text=True,
        capture_output=True,
        timeout=8,
    )
    assert result.returncode == 1
    child = (tmp_path / "descendant").read_text()
    assert not Path("/proc", child).exists()
    assert not (tmp_path / "too-late").exists()
