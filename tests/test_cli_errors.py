"""Error paths of the ``custodes`` CLI that the Phase 5 tests leave out (ADR 0013 §1).

Exit code 2 means a usage, load, LLM-unavailable or internal error.  These tests
pin what the user sees in the cases below:

* ``audit --output FILE`` when nothing loads: the report is still written and the
  one-line summary says why the run failed.
* ``audit --output FILE`` when the file cannot be written.
* ``custodes mcp`` when the MCP server cannot be imported: the MCP SDK is
  missing or too old, or the server module has no ``main``.
* ``audit`` of paths that cannot be inspected or read (a parent directory
  without search permission, a name that is too long, a file or directory
  without read permission): each is a CRITICAL load error, never a usage or
  internal error, and the other paths are still audited (ADR 0013 §2, ADR 0015 §8).
* The CLI's own streams: stdout closed by its reader (a broken pipe) exits 2,
  never 1; no stdout at all (``>&-``) writes nothing in every format; a
  C/POSIX locale whose stdout escapes surrogates still prints the whole report.

The audits run the real application layer (real Z3, real sandbox).  The MCP
failures are produced by changing ``sys.modules`` for one test (``monkeypatch``
restores it).  Nothing is mocked.
"""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import types
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from custodes import __version__, cli
from custodes.reporting.models import AuditReport, FindingKind, Severity

REPO_ROOT = Path(__file__).resolve().parents[1]
WITHDRAW_SMT = REPO_ROOT / "examples" / "withdraw.smt2"
"""A spec-only input: its audit is a few Z3 queries (no sandbox, no mutants)."""
CONSOLE_SCRIPT = Path(sys.executable).with_name("custodes")
SUBPROCESS_TIMEOUT_S = 1800
"""Wall-clock limit for one CLI subprocess (the host may be heavily loaded)."""

ENV = {"COLUMNS": "200"}
"""Wide output, so rich does not wrap the lines the tests read."""


def invoke(*args: str, env: Mapping[str, str] | None = None) -> Result:
    """Run ``custodes *args`` in-process; an unexpected exception fails the test."""
    return CliRunner().invoke(
        cli.app, list(args), env={**ENV, **(env or {})}, catch_exceptions=False
    )


def assert_no_traceback(*texts: str) -> None:
    """User errors are reported as messages, never as Python tracebacks."""
    for text in texts:
        assert "Traceback" not in text, text


# ---------------------------------------------------------------------------
# audit --output
# ---------------------------------------------------------------------------


def test_audit_output_where_nothing_loads_writes_the_report_and_says_why_it_failed(
    tmp_path: Path,
) -> None:
    source = tmp_path / "notes.txt"
    source.write_text("not a spec\n", encoding="utf-8")
    target = tmp_path / "report.json"

    result = invoke("audit", str(source), "--output", str(target))

    assert result.exit_code == 2, result.output
    # notes.txt has no adapter, so it is not read: "0 files" (the file count is of files read).
    assert result.stdout.splitlines() == [
        f"Custodes {__version__}: FAILED (nothing could be loaded); 0 functions in 0 files; "
        f"findings: 1 critical, 0 warning, 0 info; JSON report written to {target}"
    ]
    assert "error: nothing was audited: 1 load error (listed in the report)" in result.stderr
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data.pop("passed") is False
    (reason,) = data.pop("failure_reasons")
    assert "no spec adapter" in reason
    report = AuditReport.model_validate(data)
    assert report.functions == []
    (error,) = report.errors
    assert error.kind is FindingKind.UNSUPPORTED_SPEC
    assert error.severity is Severity.CRITICAL
    assert "suffix `.txt`" in error.message
    assert_no_traceback(result.output)


@pytest.mark.parametrize("suffix", ["sarif", "json", "txt"])
def test_audit_output_into_a_missing_directory_exits_2_without_claiming_a_report(
    tmp_path: Path, suffix: str
) -> None:
    target = tmp_path / "missing" / f"report.{suffix}"

    result = invoke("audit", str(WITHDRAW_SMT), "--output", str(target))

    assert result.exit_code == 2, result.output
    assert result.stderr.startswith(f"error: cannot write `{target}`: "), result.stderr
    assert result.stdout == ""  # no "report written to" summary
    assert not target.exists()
    assert_no_traceback(result.output)


def test_audit_output_to_a_writable_file_is_the_control_case(tmp_path: Path) -> None:
    """The input of the test above passes; only the unwritable path made it exit 2."""
    target = tmp_path / "report.sarif"
    result = invoke("audit", str(WITHDRAW_SMT), "--output", str(target))
    assert result.exit_code == 0, result.output
    assert json.loads(target.read_text(encoding="utf-8"))["version"] == "2.1.0"


# ---------------------------------------------------------------------------
# mcp: the server cannot be imported
# ---------------------------------------------------------------------------


@pytest.fixture
def server_reimported(monkeypatch: pytest.MonkeyPatch) -> None:
    """The MCP SDK's modules are loaded, and ``custodes mcp`` must import the server again."""
    importlib.import_module(cli.MCP_SERVER_MODULE)
    monkeypatch.delitem(sys.modules, cli.MCP_SERVER_MODULE)


@pytest.mark.usefixtures("server_reimported")
def test_mcp_without_the_mcp_sdk_asks_for_a_reinstall(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [name for name in sys.modules if name == "mcp" or name.startswith("mcp.")]:
        monkeypatch.setitem(sys.modules, name, None)  # as if the package were not installed
    monkeypatch.setitem(sys.modules, "mcp", None)

    result = invoke("mcp")

    assert result.exit_code == 2, result.output
    assert result.stderr.startswith("error: the MCP server cannot start: "), result.stderr
    assert "mcp" in result.stderr.removeprefix("error: the MCP server cannot start: ")
    assert result.stderr.rstrip().endswith("reinstall custodes with its dependencies")
    assert result.stdout == ""  # stdout belongs to the MCP protocol
    assert_no_traceback(result.output)


@pytest.mark.usefixtures("server_reimported")
def test_mcp_with_an_incompatible_mcp_sdk_names_what_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "mcp.types", types.ModuleType("mcp.types"))

    result = invoke("mcp")

    assert result.exit_code == 2, result.output
    assert result.stderr.startswith("error: the MCP server cannot start: "), result.stderr
    assert "cannot import name 'ToolAnnotations'" in result.stderr
    assert "reinstall" not in result.stderr  # not a missing package
    assert result.stdout == ""
    assert_no_traceback(result.output)


def test_mcp_with_a_server_module_without_main_exits_2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, cli.MCP_SERVER_MODULE, types.ModuleType(cli.MCP_SERVER_MODULE))

    result = invoke("mcp")

    assert result.exit_code == 2, result.output
    assert result.stderr == (
        f"error: the MCP server cannot start: `{cli.MCP_SERVER_MODULE}` has no `main()` "
        "entry point\n"
    )
    assert result.stdout == ""
    assert_no_traceback(result.output)


def test_mcp_with_a_non_callable_main_exits_2(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType(cli.MCP_SERVER_MODULE)
    module.main = "not a function"  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, cli.MCP_SERVER_MODULE, module)

    result = invoke("mcp")

    assert result.exit_code == 2, result.output
    assert "has no `main()` entry point" in result.stderr
    assert_no_traceback(result.output)


# ---------------------------------------------------------------------------
# audit: paths that cannot be inspected or read (review findings CLI-1, CLI-2)
# ---------------------------------------------------------------------------

needs_permissions = pytest.mark.skipif(
    os.geteuid() == 0, reason="permission bits do not restrict root"
)


@pytest.fixture
def locked(tmp_path: Path) -> Iterator[Path]:
    """A directory without any permission (its mode is restored for the cleanup)."""
    folder = tmp_path / "locked"
    folder.mkdir()
    (folder / "a.py").write_text("x = 1\n", encoding="utf-8")
    folder.chmod(0)
    try:
        yield folder
    finally:
        folder.chmod(0o700)


def audit_json(*paths: str) -> tuple[Result, AuditReport]:
    result = invoke("audit", str(WITHDRAW_SMT), *paths, "--format", "json")
    data = json.loads(result.stdout)
    data.pop("passed")
    data.pop("failure_reasons")
    return result, AuditReport.model_validate(data)


@needs_permissions
def test_a_file_under_a_directory_without_search_permission_is_a_load_error(
    locked: Path,
) -> None:
    """CLI-1: ``Path.is_dir()`` raised PermissionError: an internal error, nothing audited."""
    result, report = audit_json(str(locked / "a.py"))
    assert result.exit_code == 1, result.output
    assert [fn.function for fn in report.functions] == ["withdraw"]
    [error] = report.errors
    assert (error.kind, error.severity) == (FindingKind.UNSUPPORTED_SPEC, Severity.CRITICAL)
    assert f"cannot read `{locked / 'a.py'}`: Permission denied" in error.message
    assert_no_traceback(result.output)


def test_a_file_name_that_is_too_long_is_a_load_error(tmp_path: Path) -> None:
    """CLI-1: ENAMETOOLONG from ``Path.is_dir()`` was an internal error too."""
    name = str(tmp_path / ("a" * 300 + ".py"))
    result, report = audit_json(name)
    assert result.exit_code == 1, result.output
    assert [fn.function for fn in report.functions] == ["withdraw"]
    [error] = report.errors
    assert f"cannot read `{name}`: File name too long" in error.message
    assert_no_traceback(result.output)


@needs_permissions
def test_an_unreadable_file_next_to_a_good_one_is_a_load_error(tmp_path: Path) -> None:
    """CLI-2: Typer rejected the whole command as a usage error ("is not readable")."""
    unreadable = tmp_path / "unreadable.py"
    unreadable.write_text("x = 1\n", encoding="utf-8")
    unreadable.chmod(0)
    try:
        result, report = audit_json(str(unreadable))
    finally:
        unreadable.chmod(0o600)
    assert result.exit_code == 1, result.output
    assert [fn.function for fn in report.functions] == ["withdraw"]
    [error] = report.errors
    assert str(unreadable) in error.message
    assert "Permission denied" in error.message
    assert_no_traceback(result.output)


@needs_permissions
def test_an_unreadable_directory_next_to_a_good_file_is_a_load_error(locked: Path) -> None:
    result, report = audit_json(str(locked))
    assert result.exit_code == 1, result.output
    assert [fn.function for fn in report.functions] == ["withdraw"]
    [error] = report.errors
    assert f"cannot read directory `{locked}`" in error.message
    assert_no_traceback(result.output)


@needs_permissions
def test_audit_output_to_a_write_only_file_is_written(tmp_path: Path) -> None:
    """CLI-2: ``--output`` needs only write permission (Typer checked that it was readable)."""
    target = tmp_path / "report.sarif"
    target.touch()
    target.chmod(0o200)
    try:
        result = invoke("audit", str(WITHDRAW_SMT), "--output", str(target))
    finally:
        target.chmod(0o600)
    assert result.exit_code == 0, result.output
    assert json.loads(target.read_text(encoding="utf-8"))["version"] == "2.1.0"


@pytest.mark.parametrize(
    ("args", "headline"),
    [
        (["--fn", "nope", str(WITHDRAW_SMT)], "0 functions audited in 1 file"),
        (["does_not_exist.py"], "0 functions audited in 0 files"),
        (["does_not_exist.py", str(WITHDRAW_SMT)], "1 function audited in 1 file"),
    ],
    ids=["no-such-function", "missing-path", "missing-and-read"],
)
def test_the_headline_counts_the_files_read(args: list[str], headline: str) -> None:
    """``--fn nope`` said "in 0 files" though the file was read; a missing path "in 1 file"."""
    result = invoke("audit", *args)
    assert result.stdout.splitlines()[0] == f"Custodes {__version__}: {headline}"
    json_result = invoke("audit", *args, "--format", "json")
    data = json.loads(json_result.stdout)
    expected_files = [str(WITHDRAW_SMT)] if str(WITHDRAW_SMT) in args else []
    assert data["files"] == expected_files


# ---------------------------------------------------------------------------
# The CLI's streams (review findings CLI-3, CLI-4, CLI-5)
# ---------------------------------------------------------------------------


def run_console_script(
    args: list[str], *, stdout: int, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run the installed ``custodes`` console script as a real subprocess."""
    return subprocess.run(
        [str(CONSOLE_SCRIPT), *args],
        cwd=REPO_ROOT,
        env=dict(env) if env is not None else {**os.environ, **ENV},
        stdout=stdout,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
        timeout=SUBPROCESS_TIMEOUT_S,
    )


@pytest.mark.parametrize(
    "args",
    [
        ["--version"],
        ["--help"],
        ["audit", str(WITHDRAW_SMT), "--format", "json"],
        ["audit", str(WITHDRAW_SMT), "--format", "sarif"],
        ["audit", str(WITHDRAW_SMT)],
        ["audit", "does_not_exist.py", "--format", "json"],
        ["diff", str(WITHDRAW_SMT), str(REPO_ROOT / "examples" / "withdraw.py")],
    ],
    ids=["version", "help", "json", "sarif", "terminal", "nothing-loaded", "diff"],
)
def test_output_into_a_closed_pipe_exits_2_not_1(args: list[str]) -> None:
    """CLI-3: a reader that closed the pipe (``| head -1``) made every command exit 1, the
    code of a failed gate, even a passing audit; the error line of an exit-2 run was lost."""
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        completed = run_console_script(args, stdout=write_end)
    finally:
        os.close(write_end)
    assert completed.returncode == 2, completed.stderr
    assert "stdout was closed" in completed.stderr
    assert "Traceback" not in completed.stderr
    assert "Exception ignored" not in completed.stderr


@pytest.mark.parametrize(
    "args",
    [
        ["audit", str(WITHDRAW_SMT)],
        ["audit", str(WITHDRAW_SMT), "--format", "json"],
        ["audit", str(REPO_ROOT / "examples" / "weak_withdraw.py")],
        ["audit", "does_not_exist.py"],
        ["--help"],
    ],
    ids=["terminal", "json", "weak", "nothing-loaded", "help"],
)
def test_output_and_errors_into_one_closed_pipe_exit_2(args: list[str]) -> None:
    """``custodes audit ... 2>&1 | head -1`` exited 120: the ``error:`` line about
    the closed stdout went to the same closed pipe, Rich turned that into
    ``SystemExit(1)``, and Python's final flush of stderr failed."""
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        completed = subprocess.run(
            [str(CONSOLE_SCRIPT), *args],
            cwd=REPO_ROOT,
            env={**os.environ, **ENV},
            stdout=write_end,
            stderr=write_end,
            check=False,
            timeout=SUBPROCESS_TIMEOUT_S,
        )
    finally:
        os.close(write_end)
    assert completed.returncode == 2


@pytest.mark.parametrize(
    "args",
    [["audit", "does_not_exist.py"], ["diff"], ["audit", str(WITHDRAW_SMT), "--fn", "nope"]],
    ids=["nothing-loaded", "usage", "no-such-function"],
)
def test_an_error_line_into_a_closed_stderr_keeps_the_exit_code(args: list[str]) -> None:
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        completed = subprocess.run(
            [str(CONSOLE_SCRIPT), *args],
            cwd=REPO_ROOT,
            env={**os.environ, **ENV},
            stdout=subprocess.DEVNULL,
            stderr=write_end,
            check=False,
            timeout=SUBPROCESS_TIMEOUT_S,
        )
    finally:
        os.close(write_end)
    assert completed.returncode == 2


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (["--version"], 0),
        (["audit", str(WITHDRAW_SMT), "--format", "json"], 0),
        (["audit", str(WITHDRAW_SMT)], 0),
        (["audit", "does_not_exist.py", "--format", "json"], 2),
    ],
    ids=["version", "json", "terminal", "nothing-loaded"],
)
def test_without_a_stdout_nothing_is_written_in_every_format(args: list[str], code: int) -> None:
    """CLI-5: with stdout closed (``>&-``) JSON and ``--version`` were internal errors
    (``None.write``) while the terminal report was silently dropped; now every format is."""
    completed = subprocess.run(
        ["sh", "-c", 'exec "$0" "$@" >&-', str(CONSOLE_SCRIPT), *args],
        cwd=REPO_ROOT,
        env={**os.environ, **ENV},
        stderr=subprocess.PIPE,
        text=True,
        check=False,
        timeout=SUBPROCESS_TIMEOUT_S,
    )
    assert completed.returncode == code, completed.stderr
    assert "Traceback" not in completed.stderr
    assert "internal error" not in completed.stderr


def test_a_c_locale_stdout_that_escapes_surrogates_prints_the_whole_report(
    tmp_path: Path,
) -> None:
    """CLI-4: in a C/POSIX locale with UTF-8 mode off, stdout is ``ascii`` with
    ``surrogateescape``, which still raises on ``…`` (Rich cuts a long title with it)."""
    folder = tmp_path / ("deep" * 30) / "日本"
    folder.mkdir(parents=True)
    target = folder / "withdraw.smt2"
    target.write_text(WITHDRAW_SMT.read_text("utf-8"), "utf-8")
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("LC_", "PYTHONIOENCODING")) and key != "LANG"
    }
    env.update(LC_ALL="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0", COLUMNS="80")
    probe = subprocess.run(
        [sys.executable, "-c", "import sys; print(sys.stdout.encoding, sys.stdout.errors)"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert probe.stdout.split() == ["ascii", "surrogateescape"]
    completed = run_console_script(
        ["audit", str(target)],
        env=env,
        stdout=subprocess.PIPE,
    )
    assert completed.returncode == 0, completed.stderr
    assert "Traceback" not in completed.stderr
    assert "\\u2026" in completed.stdout  # Rich's ellipsis, escaped
    assert "Verdict: PASSED" in completed.stdout
