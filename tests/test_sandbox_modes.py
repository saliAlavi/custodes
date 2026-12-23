"""Sandbox modes and platform capabilities (ADR 0024).

Mode selection is tested with injected :class:`PlatformFeatures` for Linux, macOS and
Windows, so the choice for every platform is checked on every platform.  The weaker modes
are then forced on this machine and run real workers and real pytest processes, and the
reports, SARIF and terminal output must say which mode ran and what it does not protect
against.  Nothing is mocked; only the platform's feature set is substituted in the tests
of mode selection and of the command line's usage errors.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from pydantic import JsonValue
from rich.console import Console
from typer.testing import CliRunner

from custodes.api import audit_paths, audit_tests
from custodes.cli import app
from custodes.config import AuditConfig
from custodes.errors import CustodesError, SandboxModeError
from custodes.reporting.models import AuditReport, SandboxReport
from custodes.reporting.sarif import to_sarif
from custodes.reporting.terminal import render_audit, render_audit_summary
from custodes.runtime import ExecOutcome, ExecutionJob, SubprocessExecutor
from custodes.runtime import capabilities as capabilities_module
from custodes.runtime.base import SuiteRunJob
from custodes.runtime.capabilities import (
    SANDBOX_MODES,
    PlatformFeatures,
    SandboxMode,
    current_features,
    sandbox_capabilities,
    strongest_mode,
)
from custodes.runtime.pytest_runner import PytestRunner

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src" / "custodes"
EXAMPLES = REPO_ROOT / "examples"

LINUX = PlatformFeatures(
    platform="linux",
    resource_limits=True,
    enforced_address_space_limit=True,
    interval_timer=True,
    process_groups=True,
    token_scan=True,
    job_objects=False,
)
MACOS = PlatformFeatures(
    platform="darwin",
    resource_limits=True,
    enforced_address_space_limit=False,
    interval_timer=True,
    process_groups=True,
    token_scan=False,
    job_objects=False,
)
WINDOWS = PlatformFeatures(
    platform="win32",
    resource_limits=False,
    enforced_address_space_limit=False,
    interval_timer=False,
    process_groups=False,
    token_scan=False,
    job_objects=True,
)
WINDOWS_WITHOUT_JOBS = PlatformFeatures(**{**WINDOWS.__dict__, "job_objects": False})

NO_MEMORY_LIMIT = (
    "no memory limit: code that allocates without bound is stopped only by the time limits"
)
NO_CPU_LIMIT = "no CPU-time limit: only the wall-clock limits apply"
BLOCKED_CALLS = (
    "a call blocked in a system call (a sleep, a read) is not interrupted at its time limit; "
    "the watchdog ends the worker and the call counts as a time-out"
)
ESCAPED_GROUP = (
    "processes that user code starts and that leave its process group (a new session, a "
    "double fork) are not ended"
)
PROCESS_TREE = (
    "processes that user code starts are ended with the process tree, which misses those "
    "whose parent has already exited"
)

POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="the mode needs POSIX")

CONFIG = AuditConfig(exec_timeout_s=0.5, exec_total_timeout_s=60.0)
"""Short per-call limit so time-out tests are quick; generous wall clock."""


# ---------------------------------------------------------------------------
# Choosing the mode
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("features", "mode", "cleanup", "warnings"),
    [
        (LINUX, "linux-rlimit", "process-group-and-token-scan", ()),
        (MACOS, "posix-basic", "process-group", (NO_MEMORY_LIMIT, ESCAPED_GROUP)),
        (
            WINDOWS,
            "subprocess-timeout",
            "job-object",
            (NO_MEMORY_LIMIT, NO_CPU_LIMIT, BLOCKED_CALLS),
        ),
        (
            WINDOWS_WITHOUT_JOBS,
            "subprocess-timeout",
            "taskkill",
            (NO_MEMORY_LIMIT, NO_CPU_LIMIT, BLOCKED_CALLS, PROCESS_TREE),
        ),
    ],
)
def test_each_platform_gets_its_strongest_mode_and_the_warnings_of_that_mode(
    features: PlatformFeatures, mode: str, cleanup: str, warnings: tuple[str, ...]
) -> None:
    capabilities = sandbox_capabilities(features=features)
    assert strongest_mode(features) == mode
    assert capabilities.mode == mode
    assert capabilities.process_cleanup == cleanup
    assert capabilities.warnings == warnings
    assert capabilities.memory_limit is (mode == "linux-rlimit")
    assert capabilities.cpu_limit is (mode != "subprocess-timeout")


def test_a_weaker_mode_can_be_requested_and_drops_the_mechanisms_it_lacks() -> None:
    basic = sandbox_capabilities("posix-basic", features=LINUX)
    assert (basic.mode, basic.memory_limit, basic.cpu_limit, basic.token_scan) == (
        "posix-basic",
        False,
        True,
        False,
    )
    assert basic.process_cleanup == "process-group"
    timeout_only = sandbox_capabilities("subprocess-timeout", features=LINUX)
    assert (timeout_only.cpu_limit, timeout_only.signal_timeouts) == (False, False)
    assert timeout_only.process_groups  # the platform still has them: runs are still grouped
    assert timeout_only.warnings == (NO_MEMORY_LIMIT, NO_CPU_LIMIT, BLOCKED_CALLS, ESCAPED_GROUP)


def test_a_mode_stronger_than_the_platform_has_is_refused_not_downgraded() -> None:
    with pytest.raises(SandboxModeError) as raised:
        sandbox_capabilities("linux-rlimit", features=MACOS)
    assert str(raised.value) == (
        "sandbox mode linux-rlimit is not available on this platform (darwin); "
        "available: posix-basic, subprocess-timeout"
    )
    with pytest.raises(SandboxModeError, match=r"available: subprocess-timeout$"):
        sandbox_capabilities("posix-basic", features=WINDOWS)
    with pytest.raises(SandboxModeError, match="unknown sandbox mode 'chroot'"):
        sandbox_capabilities("chroot", features=LINUX)  # type: ignore[arg-type]
    assert issubclass(SandboxModeError, CustodesError)
    assert issubclass(SandboxModeError, ValueError)


def test_this_machine_is_detected_as_its_platform() -> None:
    features = current_features()
    assert features.platform == sys.platform
    expected: SandboxMode = (
        "linux-rlimit"
        if sys.platform.startswith("linux")
        else "subprocess-timeout"
        if sys.platform == "win32"
        else "posix-basic"
    )
    assert strongest_mode(features) == expected
    assert sandbox_capabilities().mode == expected
    assert SANDBOX_MODES == ("linux-rlimit", "posix-basic", "subprocess-timeout")


# ---------------------------------------------------------------------------
# The sandbox worker in each mode
# ---------------------------------------------------------------------------

MODULE = textwrap.dedent(
    """\
    import time

    def inc(x):
        return x + 1

    def spin(x):
        while True:
            pass

    def stubborn(x):
        while True:
            try:
                while True:
                    pass
            except BaseException:
                pass

    def nap(x):
        time.sleep(30)
        return x

    def limits(x):
        import resource
        return [
            resource.getrlimit(resource.RLIMIT_AS)[0],
            resource.getrlimit(resource.RLIMIT_CPU)[0],
        ]
    """
)


def run_one(executor: SubprocessExecutor, function: str, inputs: int = 1) -> list[ExecOutcome]:
    job = ExecutionJob(
        module_source=MODULE, function_name=function, inputs=[{"x": i} for i in range(inputs)]
    )
    (outcomes,) = executor.run([job])
    return outcomes


def own_limits() -> list[JsonValue]:
    import resource

    return [resource.getrlimit(resource.RLIMIT_AS)[0], resource.getrlimit(resource.RLIMIT_CPU)[0]]


@pytest.mark.parametrize("mode", ["posix-basic", "subprocess-timeout"])
@POSIX_ONLY
def test_the_weaker_modes_leave_out_the_limits_they_do_not_promise(mode: SandboxMode) -> None:
    executor = SubprocessExecutor(CONFIG.model_copy(update={"sandbox_mode": mode}))
    assert executor.sandbox_used is None  # nothing has run yet
    (outcome,) = run_one(executor, "limits")
    assert outcome.status == "ok"
    address_space, cpu = own_limits()
    assert isinstance(outcome.value, list)
    assert outcome.value[0] == address_space  # no memory limit in either mode
    if mode == "posix-basic":
        assert outcome.value[1] != cpu  # ... but a CPU-time limit
    else:
        assert outcome.value[1] == cpu
    used = executor.sandbox_used
    assert used is not None
    assert used.mode == mode


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="RLIMIT_AS is Linux only")
def test_linux_rlimit_mode_limits_the_address_space() -> None:
    executor = SubprocessExecutor(CONFIG)
    (outcome,) = run_one(executor, "limits")
    assert isinstance(outcome.value, list)
    assert outcome.value[0] == CONFIG.exec_memory_mb * 2**20
    used = executor.sandbox_used
    assert used is not None
    assert (used.mode, used.warnings) == ("linux-rlimit", ())


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="pidfds are Linux only")
def test_a_python_built_without_pidfd_open_still_waits_for_its_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Some Linux builds of CPython lack os.pidfd_open (uv's 3.12 build does): the
    # wait falls back to Popen.wait instead of failing every run (regression).  The
    # test makes this interpreter look like such a build.  On one that already is,
    # the attribute is absent.  Python 3.15's subprocess decides at import whether it
    # can use os.pidfd_open (_CAN_USE_PIDFD_OPEN), and on such a build that is False.
    import os

    from custodes.runtime.processes import wait_for_exit

    monkeypatch.delattr(os, "pidfd_open", raising=False)
    monkeypatch.setattr(subprocess, "_CAN_USE_PIDFD_OPEN", False, raising=False)
    assert not hasattr(os, "pidfd_open")
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    assert wait_for_exit(process, 60.0) is True
    assert process.returncode == 0
    (outcome,) = run_one(SubprocessExecutor(CONFIG), "limits")  # a whole worker run
    assert outcome.status == "ok"


def test_without_signals_a_busy_call_is_still_interrupted_at_its_time_limit() -> None:
    """The timer-thread alarm of ``subprocess-timeout`` (the only alarm on Windows)."""
    executor = SubprocessExecutor(CONFIG.model_copy(update={"sandbox_mode": "subprocess-timeout"}))
    spun = run_one(executor, "spin", inputs=2)
    assert [o.status for o in spun] == ["timeout", "timeout"]
    assert [o.error for o in spun] == ["call did not finish within 0.5 s"] * 2
    (after,) = run_one(executor, "inc")
    assert (after.status, after.value) == ("ok", 1)


def test_without_signals_a_call_that_swallows_the_interrupt_is_a_time_out() -> None:
    executor = SubprocessExecutor(CONFIG.model_copy(update={"sandbox_mode": "subprocess-timeout"}))
    (outcome,) = run_one(executor, "stubborn")
    assert outcome.status == "timeout"
    assert outcome.error == (
        "call did not finish within 0.5 s and could not be interrupted (the worker stalled)"
    )


def test_without_signals_a_blocked_call_counts_as_a_time_out() -> None:
    executor = SubprocessExecutor(CONFIG.model_copy(update={"sandbox_mode": "subprocess-timeout"}))
    (outcome,) = run_one(executor, "nap")
    assert outcome.status == "timeout"
    assert outcome.error is not None
    assert outcome.error.startswith("call did not finish within 0.5 s")


def test_an_executor_refuses_a_mode_the_platform_does_not_have(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(capabilities_module, "current_features", lambda: WINDOWS)
    with pytest.raises(SandboxModeError, match="not available on this platform"):
        SubprocessExecutor(AuditConfig(sandbox_mode="posix-basic"))


# ---------------------------------------------------------------------------
# The pytest runner in each mode
# ---------------------------------------------------------------------------


def write_project(root: Path, files: dict[str, str]) -> Path:
    files = {"pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['src']\n", **files}
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8")
    return root


@pytest.mark.parametrize("mode", ["posix-basic", "subprocess-timeout"])
@POSIX_ONLY
def test_test_runs_in_a_weaker_mode_have_no_memory_limit(tmp_path: Path, mode: SandboxMode) -> None:
    address_space, _ = own_limits()
    root = write_project(
        tmp_path,
        {
            "tests/test_limits.py": f"""\
                import resource

                def test_no_memory_limit():
                    assert resource.getrlimit(resource.RLIMIT_AS)[0] == {address_space}
                """
        },
    )
    runner = PytestRunner(sandbox_mode=mode)
    job = SuiteRunJob(
        test_files=[str(root / "tests" / "test_limits.py")], cwd=str(root), timeout_s=120
    )
    (outcome,) = runner.run([job])
    assert (outcome.status, outcome.passed) == ("passed", 1)
    used = runner.sandbox_used
    assert used is not None
    assert used.mode == mode


def test_a_test_run_without_signals_or_limits_is_still_ended_at_its_time_limit(
    tmp_path: Path,
) -> None:
    root = write_project(
        tmp_path, {"tests/test_slow.py": "import time\n\ndef test_slow():\n    time.sleep(60)\n"}
    )
    runner = PytestRunner(sandbox_mode="subprocess-timeout")
    job = SuiteRunJob(test_files=[str(root / "tests" / "test_slow.py")], cwd=str(root), timeout_s=3)
    (outcome,) = runner.run([job])
    assert outcome.status == "timeout"
    assert outcome.exit_code is None


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows only")
def test_a_finished_run_has_let_go_of_its_output_before_finish_returns(tmp_path: Path) -> None:
    """Terminating a job only starts ending its processes, and on Windows a file that one
    of them still has open cannot be deleted.  ``finish`` waits until the job is empty
    (regression: the scratch directory of a timed-out test run could not be removed,
    because a virtualenv's ``python.exe`` starts the real interpreter as a child, which
    still held the run's ``output.log``)."""
    from custodes.runtime.processes import start_contained

    ready = tmp_path / "ready"
    grandchild = (
        f"import pathlib, time; pathlib.Path({str(ready)!r}).write_text('x'); time.sleep(60)"
    )
    child = (
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}]); time.sleep(60)"
    )
    log = tmp_path / "output.log"
    with open(log, "wb") as output:
        run = start_contained(
            [sys.executable, "-c", child],
            sandbox_capabilities("subprocess-timeout"),
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            cwd=tmp_path,
            env=dict(os.environ),
        )
        assert run.capabilities.job_objects
        deadline = time.monotonic() + 60
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready.exists(), "the grandchild did not start"
        run.finish()
    log.unlink()  # PermissionError (WinError 32) while a process of the run holds it
    assert not log.exists()


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------


@POSIX_ONLY
def test_an_audit_that_ran_code_names_its_sandbox_and_one_that_did_not_has_none() -> None:
    config = AuditConfig(sandbox_mode="posix-basic", max_mutants=3, dynamic_samples=10)
    ran = audit_paths([EXAMPLES / "withdraw.py"], config=config)
    assert ran.sandbox == SandboxReport(
        mode="posix-basic",
        memory_limit=False,
        cpu_limit=True,
        process_cleanup="process-group",
        warnings=[NO_MEMORY_LIMIT, ESCAPED_GROUP],
    )
    assert ran.model_dump(mode="json")["sandbox"]["mode"] == "posix-basic"
    static = audit_paths([EXAMPLES / "withdraw.smt2"], config=config)
    assert static.sandbox is None


def test_audit_tests_names_the_sandbox_only_when_tests_ran(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            "src/calc.py": "def double(x: int) -> int:\n    return x * 2\n",
            "tests/test_calc.py": """\
                from calc import double

                def test_double():
                    assert double(3) == 6
                """,
        },
    )
    config = AuditConfig(sandbox_mode="subprocess-timeout")
    static = audit_tests([root / "tests"], config=config, project_root=root)
    assert static.sandbox is None
    ran = audit_tests(
        [root / "tests"], target=root / "src" / "calc.py", config=config, project_root=root
    )
    assert ran.mutation.functions, ran.mutation
    assert ran.sandbox is not None
    assert ran.sandbox.mode == "subprocess-timeout"
    assert ran.sandbox.warnings[:3] == [NO_MEMORY_LIMIT, NO_CPU_LIMIT, BLOCKED_CALLS]


DEGRADED = SandboxReport(
    mode="posix-basic",
    memory_limit=False,
    cpu_limit=True,
    process_cleanup="process-group",
    warnings=[NO_MEMORY_LIMIT, ESCAPED_GROUP],
)
FULL = SandboxReport(
    mode="linux-rlimit",
    memory_limit=True,
    cpu_limit=True,
    process_cleanup="process-group-and-token-scan",
)


def test_sarif_carries_the_sandbox_and_warns_about_a_degraded_one() -> None:
    log = to_sarif(AuditReport(version="0", sandbox=DEGRADED))
    (run,) = log["runs"]  # type: ignore[call-overload,index]
    assert run["properties"]["custodes"]["sandbox"] == DEGRADED.model_dump(mode="json")
    (invocation,) = run["invocations"]
    assert [n["level"] for n in invocation["toolExecutionNotifications"]] == ["warning"] * 2
    assert invocation["toolExecutionNotifications"][0]["message"]["text"] == (
        f"sandbox mode posix-basic: {NO_MEMORY_LIMIT}"
    )
    (full,) = to_sarif(AuditReport(version="0", sandbox=FULL))["runs"]  # type: ignore[call-overload,misc]
    assert full["properties"]["custodes"]["sandbox"]["mode"] == "linux-rlimit"
    assert "toolExecutionNotifications" not in full["invocations"][0]
    (static,) = to_sarif(AuditReport(version="0"))["runs"]  # type: ignore[call-overload,misc]
    assert "sandbox" not in static["properties"]["custodes"]


def rendered(report: AuditReport) -> str:
    console = Console(width=200, record=True, color_system=None)
    render_audit(report, console)
    return console.export_text()


def test_the_terminal_report_shows_the_sandbox_only_when_it_is_degraded() -> None:
    text = rendered(AuditReport(version="0", sandbox=DEGRADED))
    assert "Sandbox: posix-basic (less isolation than linux-rlimit)" in text
    assert f"- {NO_MEMORY_LIMIT}" in text
    assert f"- {ESCAPED_GROUP}" in text
    assert "Sandbox" not in rendered(AuditReport(version="0", sandbox=FULL))
    assert "Sandbox" not in rendered(AuditReport(version="0"))
    console = Console(width=400, record=True, color_system=None)
    render_audit_summary(
        AuditReport(version="0", sandbox=DEGRADED),
        console,
        document="JSON",
        destination="out.json",
        nothing_loaded=False,
    )
    assert "; sandbox: posix-basic (2 warnings); JSON report written to out.json" in (
        console.export_text()
    )


# ---------------------------------------------------------------------------
# The command line
# ---------------------------------------------------------------------------


def invoke(*args: str) -> tuple[int, str, str]:
    result = CliRunner().invoke(app, list(args), catch_exceptions=False)
    return result.exit_code, result.stdout, result.stderr


def test_sandbox_mode_on_the_command_line_reaches_the_json_report() -> None:
    code, out, _ = invoke(
        "audit",
        str(EXAMPLES / "withdraw.py"),
        "--format",
        "json",
        "--sandbox-mode",
        "subprocess-timeout",
        "--max-mutants",
        "3",
        "--samples",
        "10",
    )
    assert code == 0, out
    sandbox = json.loads(out)["sandbox"]
    assert sandbox["mode"] == "subprocess-timeout"
    assert sandbox["memory_limit"] is False
    assert sandbox["cpu_limit"] is False


def test_an_unavailable_or_unknown_sandbox_mode_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, _, err = invoke("audit", str(EXAMPLES / "withdraw.smt2"), "--sandbox-mode", "chroot")
    assert code == 2
    assert "--sandbox-mode" in err
    monkeypatch.setattr(capabilities_module, "current_features", lambda: MACOS)
    code, _, err = invoke(
        "audit-tests", str(REPO_ROOT / "tests" / "fixtures"), "--sandbox-mode", "linux-rlimit"
    )
    assert code == 2
    assert "is not available on this platform (darwin)" in " ".join(err.split())


# ---------------------------------------------------------------------------
# Importing Custodes where POSIX features are missing
# ---------------------------------------------------------------------------

POSIX_ONLY_MODULES = frozenset({"resource", "fcntl", "termios", "pwd", "grp", "pty", "tty"})
"""Standard-library modules that do not exist on Windows."""

POSIX_ONLY_NAMES = {
    "signal": frozenset(
        {"SIGALRM", "SIGKILL", "SIGHUP", "SIGQUIT", "SIGUSR1", "SIGUSR2", "SIGCHLD", "SIGPIPE"}
        | {"setitimer", "getitimer", "ITIMER_REAL", "pthread_kill", "siginterrupt", "alarm"}
    ),
    "os": frozenset(
        {"killpg", "setsid", "getpgrp", "getpgid", "setpgid", "fork", "sched_getaffinity"}
        | {"pidfd_open", "sysconf", "getuid", "geteuid", "WNOHANG", "wait4"}
    ),
}
"""Names of the ``signal`` and ``os`` modules that do not exist on Windows."""


def _platform_guarded(statement: ast.stmt) -> bool:
    """An ``if`` on ``sys.platform`` / ``os.name``, or a ``try`` that catches ``ImportError``."""
    if isinstance(statement, ast.If):
        return any(
            isinstance(node, ast.Attribute) and node.attr in {"platform", "name"}
            for node in ast.walk(statement.test)
        )
    if isinstance(statement, ast.Try):
        caught = [ast.unparse(h.type) for h in statement.handlers if h.type is not None]
        return any("ImportError" in text for text in caught)
    return False


def _import_time_nodes(body: list[ast.stmt]) -> list[ast.AST]:
    """The nodes that run when the module is imported (not function bodies, not guarded)."""
    found: list[ast.AST] = []
    for statement in body:
        if _platform_guarded(statement):
            continue
        if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef):
            found.extend(statement.decorator_list)
            found.extend(statement.args.defaults)
            found.extend(d for d in statement.args.kw_defaults if d is not None)
            continue
        if isinstance(statement, ast.ClassDef):
            found.extend(statement.decorator_list)
            found.extend(statement.bases)
            found.extend(_import_time_nodes(statement.body))
            continue
        if isinstance(statement, ast.If):
            found.append(statement.test)
            found.extend(_import_time_nodes(statement.body))
            found.extend(_import_time_nodes(statement.orelse))
            continue
        found.append(statement)
    return found


def _posix_only_uses(tree: ast.Module) -> list[str]:
    uses: list[str] = []
    for top in _import_time_nodes(tree.body):
        for node in ast.walk(top):
            if isinstance(node, ast.Lambda):
                continue
            if isinstance(node, ast.Import):
                uses += [a.name for a in node.names if a.name.split(".")[0] in POSIX_ONLY_MODULES]
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                if node.module.split(".")[0] in POSIX_ONLY_MODULES:
                    uses.append(node.module)
                names = POSIX_ONLY_NAMES.get(node.module, frozenset())
                uses += [f"{node.module}.{a.name}" for a in node.names if a.name in names]
            elif (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.attr in POSIX_ONLY_NAMES.get(node.value.id, frozenset())
            ):
                uses.append(f"{node.value.id}.{node.attr}")
    return uses


def test_no_module_uses_a_posix_only_feature_when_it_is_imported() -> None:
    offenders = {}
    for path in sorted(SRC.rglob("*.py")):
        if path.name == "windows_job.py":
            continue  # Windows only by design (it asserts so on its first line)
        uses = _posix_only_uses(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        if uses:
            offenders[str(path.relative_to(SRC))] = uses
    assert offenders == {}


def test_the_scan_finds_posix_only_uses_outside_a_platform_guard() -> None:
    tree = ast.parse(
        textwrap.dedent(
            """\
            import os, resource
            import signal
            from signal import setitimer
            STOP = signal.SIGKILL
            if sys.platform != "win32":
                import fcntl
            try:
                import termios
            except ImportError:
                termios = None
            def later():
                return os.killpg
            class Limits:
                CPU = os.sched_getaffinity
            """
        )
    )
    assert _posix_only_uses(tree) == [
        "resource",
        "signal.setitimer",
        "signal.SIGKILL",
        "os.sched_getaffinity",
    ]


IMPORT_WITHOUT_POSIX = textwrap.dedent(
    """\
    import importlib, importlib.abc, pkgutil, sys

    BLOCKED = {"resource"}  # the only POSIX-only module Custodes itself uses

    class Block(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            if name in BLOCKED:
                raise ModuleNotFoundError(f"No module named {name!r}", name=name)
            return None

    sys.meta_path.insert(0, Block())
    for name in BLOCKED:
        sys.modules.pop(name, None)

    import custodes

    for info in pkgutil.walk_packages(custodes.__path__, "custodes."):
        if info.name != "custodes.runtime.windows_job":
            importlib.import_module(info.name)

    from pathlib import Path
    from custodes.api import audit_paths, audit_tests
    from custodes.config import AuditConfig
    from custodes.runtime.capabilities import sandbox_capabilities

    capabilities = sandbox_capabilities()
    print(capabilities.mode, capabilities.process_cleanup)
    smt, python, tests = (Path(arg) for arg in sys.argv[1:4])
    report = audit_paths([smt])
    print("smt", report.passed, len(report.functions), report.sandbox)
    report = audit_paths([python], config=AuditConfig(max_mutants=3, dynamic_samples=10))
    print("python", report.passed, report.sandbox.mode, report.sandbox.memory_limit)
    report = audit_tests([tests])
    print("tests", sorted({f.kind.value for f in report.findings}), report.sandbox)
    """
)


def test_without_posix_modules_custodes_imports_runs_and_picks_the_weakest_mode(
    tmp_path: Path,
) -> None:
    """``resource`` does not exist on Windows: no module may need it at import time, the
    static checks must not need it at all, and code must still run, in the mode that
    detection picks.  (Names of ``signal`` and ``os`` that Windows
    lacks are behind ``sys.platform`` checks, which ``mypy --platform win32`` verifies.)"""
    tests = tmp_path / "test_weak.py"
    tests.write_text("def test_nothing():\n    x = 1\n", encoding="utf-8")
    script = tmp_path / "no_posix.py"
    script.write_text(IMPORT_WITHOUT_POSIX, encoding="utf-8")
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            str(script),
            str(EXAMPLES / "withdraw.smt2"),
            str(EXAMPLES / "withdraw.py"),
            str(tests),
        ],
        capture_output=True,
        text=True,
        timeout=600,
        cwd=tmp_path,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    # Windows: a job object holds the run (taskkill is only the fallback when none can be made).
    cleanup = "job-object" if sys.platform == "win32" else "process-group"
    assert completed.stdout.splitlines() == [
        f"subprocess-timeout {cleanup}",
        "smt True 1 None",
        "python True subprocess-timeout False",
        "tests ['NO_ASSERTIONS'] None",
    ]
