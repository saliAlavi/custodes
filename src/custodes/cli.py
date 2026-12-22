"""The ``custodes`` command line (SPECS.md §8.1, ARCHITECTURE.md §4.8).

Commands:

* ``custodes audit PATH...``: audit every spec'd function in Python (``.py``)
  and SMT-LIB2 (``.smt2``, ``.smt``) files and directories
  (:func:`custodes.api.audit_paths`).  Output as terminal text, JSON or SARIF
  2.1.0, to stdout or to ``--output FILE`` (then a one-line summary is printed).
* ``custodes diff FILE_A FILE_B``: Engine 3 equivalence of two specs
  (:func:`custodes.api.diff_paths`), with the distinguishing witnesses.
* ``custodes disambiguate --req TEXT --sig TEXT``: sample candidate specs with an
  LLM (optional ``[llm]`` extra), filter them with Engine 1 and cluster them with
  Engine 3 (:func:`custodes.api.disambiguate`).
* ``custodes bench``: score the gold specs (and with ``--evaluate-traps`` the
  planted traps) of a benchmark suite (:func:`custodes.bench.runner.run_suite`);
  with ``--model`` score LLM-generated candidate specs instead
  (:func:`custodes.bench.runner.score_model`).
* ``custodes mcp``: run the MCP stdio server (``custodes.mcp_server.main``).

Exit codes (ARCHITECTURE.md §4.8):

* ``0``: passed (``AuditReport.passed``; an ``EQUIVALENT`` diff; every valid
  disambiguation candidate in one cluster; ``SuiteReport.passed``; a
  ``bench --model`` run in which every task was scored).
* ``1``: the gate failed (the audit gate, see ``AuditReport.failure_reasons``;
  an ``INEQUIVALENT`` or ``UNKNOWN`` diff; candidates that disagree or none
  valid; a benchmark gold spec below 1.0 or a missed trap).
* ``2``: usage or load error: bad options, a ``diff`` file that does not
  exist, an audit in which nothing could be loaded (every input failed to load,
  including paths that do not exist, or ``--fn`` matched nothing), a ``bench --model`` run in which some task could not be
  generated or scored (the report is still printed), or any
  :class:`~custodes.errors.CustodesError` (shown as a red ``error:`` line on
  stderr, never a traceback), including output that could not be written
  because the reader of stdout closed the pipe
  (:class:`~custodes.errors.OutputClosedError`, whatever the verdict was).  An
  unexpected exception (a bug in Custodes) also exits ``2`` from the console
  script, with its traceback on stderr, so it is never mistaken for a failed gate.
* ``143`` (128 + ``SIGTERM``): the process was asked to end; as for Ctrl-C
  (``130``), the work in progress is stopped first (``audit-tests`` kills its test
  runs and removes their files).

Options that Z3 takes as unsigned 32-bit integers are range-checked
(``--timeout-ms`` 1 to 2**32-1, ``--seed`` 0 to 2**32-1), so they never wrap
around silently.  ``audit --output FILE`` without ``--format`` writes SARIF for
a ``.sarif`` file, JSON for a ``.json`` file and terminal text otherwise.  An
audit that finds no spec'd function passes, with a warning on stderr.

Output never fails on text the stream cannot encode: characters the terminal's
encoding lacks (or lone surrogates, e.g. from a file name that is not UTF-8) are
written as ``\\x..``/``\\u..`` escapes, JSON falls back to ASCII escapes, and
an ``int`` too long for Python to print is written ``"<int with N decimal
digits>"`` (:func:`~custodes.reporting.models.value_repr`).

This module only parses arguments, builds one
:class:`~custodes.config.AuditConfig` per command and renders results:
human-readable output goes through :mod:`custodes.reporting.terminal`; JSON and
SARIF documents are written here as text.  The JSON of an audit or a benchmark
run is the report's fields plus its CI verdict (``passed`` and
``failure_reasons``, ADR 0009), which are properties of the report models.

Offline by design: no core command needs an API key or the optional
``anthropic``/``openai`` packages; :mod:`custodes.llm.generator` imports them
only when ``disambiguate`` or ``bench --model`` builds a generator.  The engines
(and Z3) are imported only by the commands that use them, so ``--version``,
``--help`` and ``mcp`` start quickly.

``bench --jobs N`` (``N > 1``) evaluates tasks in a ``spawn`` process pool, one
fresh interpreter per task (ADR 0010); the pool re-imports the main module, which
the ``custodes`` console script and ``python -m custodes.cli`` both guard.
"""

from __future__ import annotations

import contextlib
import importlib
import math
import os
import signal
import sys
import threading
import traceback
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Annotated, Final, NoReturn, cast

import typer
from pydantic import BaseModel, JsonValue

from custodes import __version__
from custodes.bench.schema import ModelBenchReport, SuiteReport
from custodes.changes import ChangedFiles
from custodes.config import DEFAULT_CONFIG, MAX_SEED, MAX_TIMEOUT_MS, AuditConfig
from custodes.errors import (
    AdapterError,
    BenchReportError,
    CustodesError,
    OutputClosedError,
    SandboxModeError,
)
from custodes.ir.module_scope import CONTRACT_LIBRARIES, ContractLibrary
from custodes.llm.generator import DEFAULT_MODEL, generator_for
from custodes.reporting.models import (
    AuditReport,
    AuditTestsReport,
    DisambiguationReport,
    EquivalenceStatus,
    Severity,
    int_too_long,
    value_repr,
)
from custodes.reporting.terminal import (
    OUTPUT_CLOSED_MESSAGE,
    StdoutWatch,
    json_text,
    plain_text,
    print_error,
    print_json,
    print_traceback,
    print_version,
    print_warning,
    render_audit,
    render_audit_summary,
    render_disambiguation,
    render_equivalence,
    render_model_bench,
    render_suite,
    render_test_audit,
    render_test_audit_summary,
    stdout_console,
    unread_contracts_note,
)
from custodes.runtime.capabilities import SandboxMode, sandbox_capabilities

if TYPE_CHECKING:
    from custodes.bench.runner import Corpus

__all__ = [
    "DEFAULT_CANDIDATE_SAMPLES",
    "EXIT_ERROR",
    "EXIT_FINDINGS",
    "EXIT_PASSED",
    "MCP_SERVER_MODULE",
    "AuditFormat",
    "AuditTestsFormat",
    "FailOn",
    "ReportFormat",
    "app",
    "audit_exit_code",
    "audit_format",
    "audit_tests_exit_code",
    "default_jobs",
    "disambiguation_exit_code",
    "main",
    "mcp_entry_point",
]

EXIT_PASSED: Final = 0
"""Exit code: the check passed."""
EXIT_FINDINGS: Final = 1
"""Exit code: the check ran and found problems (failed gate, inequivalent specs, ...)."""
EXIT_ERROR: Final = 2
"""Exit code: usage or load error; nothing meaningful could be checked."""

DEFAULT_CANDIDATE_SAMPLES: Final = 5
"""Candidates generated per requirement by ``disambiguate`` and ``bench --model``."""

MCP_SERVER_MODULE: Final = "custodes.mcp_server"
"""Module of the MCP stdio server; ``custodes mcp`` calls its ``main()``."""

_MAX_DEFAULT_JOBS: Final = 4
"""Upper bound of the default ``bench --jobs`` (the same rule as the Phase 4 gate test)."""

_EXPORT_WIDTH: Final = 100
"""Line width of the plain-text report written by ``audit --format terminal --output FILE``."""

_DOCUMENT_KIND: Final = {
    "terminal": "text",
    "json": "JSON",
    "sarif": "SARIF",
}
"""How the ``audit --output`` summary names each format's report."""


class AuditFormat(StrEnum):
    """Output formats of ``custodes audit``."""

    TERMINAL = "terminal"
    JSON = "json"
    SARIF = "sarif"


class AuditTestsFormat(StrEnum):
    """Output formats of ``custodes audit-tests`` (``text`` is ``terminal``)."""

    TEXT = "text"
    TERMINAL = "terminal"
    JSON = "json"
    SARIF = "sarif"


class FailOn(StrEnum):
    """``audit-tests --fail-on``: the least serious finding severity that fails the gate."""

    CRITICAL = "critical"
    HIGH = "high"
    WARNING = "warning"


class ReportFormat(StrEnum):
    """Output formats of ``diff``, ``disambiguate`` and ``bench``."""

    TERMINAL = "terminal"
    JSON = "json"


_OUTPUT_SUFFIX_FORMATS: Final = {".sarif": AuditFormat.SARIF, ".json": AuditFormat.JSON}
"""``audit --output`` file suffixes that choose the format when ``--format`` is not given."""

TimeoutOption = Annotated[
    int,
    typer.Option(
        "--timeout-ms", min=1, max=MAX_TIMEOUT_MS, help="Per-query Z3 timeout in milliseconds."
    ),
]
"""``--timeout-ms``, shared by every command (Z3 takes it as an unsigned 32-bit integer)."""


class SandboxModeChoice(StrEnum):
    """Values of ``--sandbox-mode`` (ADR 0024): ``auto`` is the strongest this platform has."""

    AUTO = "auto"
    LINUX_RLIMIT = "linux-rlimit"
    POSIX_BASIC = "posix-basic"
    SUBPROCESS_TIMEOUT = "subprocess-timeout"


def _sandbox_mode(choice: SandboxModeChoice) -> SandboxModeChoice:
    """Reject a sandbox mode stronger than this platform's as a usage error."""
    if choice is not SandboxModeChoice.AUTO:
        from custodes.runtime.capabilities import sandbox_capabilities

        try:
            sandbox_capabilities(cast(SandboxMode, choice.value))
        except SandboxModeError as exc:
            raise typer.BadParameter(str(exc)) from exc
    return choice


def _requested_mode(choice: SandboxModeChoice) -> SandboxMode | None:
    """The configuration's ``sandbox_mode`` for ``choice`` (``None`` for ``auto``)."""
    return None if choice is SandboxModeChoice.AUTO else cast(SandboxMode, choice.value)


SandboxModeOption = Annotated[
    SandboxModeChoice,
    typer.Option(
        "--sandbox-mode",
        case_sensitive=False,
        callback=_sandbox_mode,
        help=(
            "Isolation of the code that runs: auto (the strongest this platform has: "
            "linux-rlimit on Linux, posix-basic on macOS, subprocess-timeout on Windows) or a "
            "weaker mode. Reports that ran code name the mode and what it does not protect "
            "against."
        ),
    ),
]
"""``--sandbox-mode``, shared by ``audit`` and ``audit-tests``."""

ChangedOnlyOption = Annotated[
    bool,
    typer.Option(
        "--changed-only",
        help=(
            "Audit only the files that changed in the git work tree since HEAD: staged, "
            "unstaged and untracked (not ignored). Run inside the repository."
        ),
    ),
]
"""``--changed-only``, shared by ``audit`` and ``audit-tests`` (ADR 0025)."""

BaseOption = Annotated[
    str | None,
    typer.Option(
        "--base",
        metavar="REF",
        show_default=False,
        help=(
            "Audit only the files changed since the merge base of REF and HEAD, committed or "
            "not (for a pull request: the target branch, e.g. origin/main)."
        ),
    ),
]
"""``--base``, shared by ``audit`` and ``audit-tests`` (ADR 0025)."""


def _libraries(value: str | None) -> str | None:
    """Check ``--libraries``: comma-separated names of contract libraries Custodes reads."""
    if value is not None:
        for name in value.split(","):
            if name.strip() not in CONTRACT_LIBRARIES:
                known = ", ".join(CONTRACT_LIBRARIES)
                raise typer.BadParameter(
                    f"unknown contract library `{name.strip()}`; Custodes reads: {known}"
                )
    return value


def _contract_libraries(value: str | None) -> tuple[ContractLibrary, ...]:
    """The libraries ``--libraries`` names (already checked by :func:`_libraries`)."""
    if value is None:
        return ()
    names = {name.strip() for name in value.split(",")}
    return tuple(library for library in CONTRACT_LIBRARIES if library in names)


LibrariesOption = Annotated[
    str | None,
    typer.Option(
        "--libraries",
        metavar="LIST",
        callback=_libraries,
        show_default=False,
        help=(
            "Also read the contracts of these Python contract libraries, comma-separated: "
            "deal, icontract. Their lambdas are read, never run."
        ),
    ),
]
"""``--libraries``, shared by ``audit`` and ``diff`` (ADR 0026)."""


def _changed_files(changed_only: bool, base: str | None) -> ChangedFiles | None:
    """The change set of ``--changed-only`` / ``--base`` (``None`` without either).

    Raises:
        typer.BadParameter: if both are given.
        ChangeSetError: if git cannot tell (the caller reports it as an ``error:`` line).
    """
    if changed_only and base is not None:
        raise typer.BadParameter(
            "--changed-only and --base cannot be used together", param_hint="'--base'"
        )
    if not changed_only and base is None:
        return None
    from custodes.changes import changed_files

    return changed_files(base)


# ---------------------------------------------------------------------------
# The application
# ---------------------------------------------------------------------------

app = typer.Typer(
    name="custodes",
    no_args_is_help=True,
    add_completion=False,
    rich_markup_mode=None,
    pretty_exceptions_enable=False,
)


def _show_version(value: bool) -> None:
    """Eager ``--version`` callback: print ``custodes <version>`` and exit 0."""
    if value:
        print_version(__version__)
        raise typer.Exit(EXIT_PASSED)


@app.callback()
def _root(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_show_version,
            is_eager=True,
            help="Show the Custodes version and exit.",
        ),
    ] = False,
) -> None:
    """Custodes: a deterministic, Z3-backed verifier for specifications.

    It finds vacuous, tautological and weak specs, diffs specs for intent drift,
    and checks implementations against them.  Exit codes: 0 passed; 1 the gate
    failed (diff: the specs are not proved equivalent); 2 usage, load or
    internal error.  See each command's --help.
    """


def main(argv: Sequence[str] | None = None) -> None:
    """Run the ``custodes`` command line (the console-script entry point).

    Args:
        argv: Arguments without the program name; ``None`` reads ``sys.argv``.

    The process exits with the command's exit code (``SystemExit``).  Output
    that cannot be written because the reader of stdout closed the pipe is an
    ``error:`` line and :data:`EXIT_ERROR`, also for ``--help`` (Typer's own
    console exits 1 then, which :class:`StdoutWatch` notices).  An unexpected
    exception is a bug in Custodes: its traceback goes to stderr, followed by
    an ``error: internal error`` line, and the exit code is :data:`EXIT_ERROR`,
    never :data:`EXIT_FINDINGS` (which means the gate failed).
    """
    watch = StdoutWatch()
    try:
        with _sigterm_unwinds():
            app(args=None if argv is None else list(argv), prog_name="custodes")
    except _Terminated:
        _error_line("terminated by SIGTERM; the work in progress was stopped")
        raise SystemExit(128 + signal.SIGTERM) from None
    except OutputClosedError as exc:
        _error_line(str(exc))
        raise SystemExit(EXIT_ERROR) from None
    except SystemExit as exc:
        if exc.code == EXIT_FINDINGS and watch.output_was_lost():
            _error_line(OUTPUT_CLOSED_MESSAGE)
            raise SystemExit(EXIT_ERROR) from None
        raise
    except Exception as exc:  # the console script's last-resort handler
        _internal_error(exc)


class _Terminated(BaseException):
    """``SIGTERM`` arrived: unwinds the command like Ctrl-C, so that ``finally`` blocks run
    (test runs are killed, temporary files removed) before the process exits."""


def _raise_terminated(signum: int, frame: FrameType | None) -> None:
    raise _Terminated


@contextlib.contextmanager
def _sigterm_unwinds() -> Iterator[None]:
    """Turn ``SIGTERM`` into :class:`_Terminated` while the command runs (in the main thread,
    and only where no other handler was installed)."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.getsignal(signal.SIGTERM)
    if previous is not signal.SIG_DFL:
        yield
        return
    signal.signal(signal.SIGTERM, _raise_terminated)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _finite_seconds(option: str, value: float) -> float:
    """``value`` if it is a finite number of seconds, else a usage error."""
    if not math.isfinite(value):
        raise typer.BadParameter(f"{option} must be a finite number of seconds, got {value}")
    return value


def _internal_error(exc: Exception) -> NoReturn:
    """Report an unexpected exception (traceback, then one ``error:`` line) and exit 2."""
    print_traceback(traceback.format_exc())
    _error_line(
        f"internal error: {type(exc).__name__}: {exc}; this is a bug in Custodes, please "
        "report it with the traceback above"
    )
    raise SystemExit(EXIT_ERROR)


# ---------------------------------------------------------------------------
# audit
# ---------------------------------------------------------------------------


@app.command("audit")
def audit_command(
    paths: Annotated[
        list[Path],
        typer.Argument(
            show_default=False,
            metavar="PATH",
            readable=False,  # an unreadable path is a load error of the report, not a usage error
            help=(
                "Python (.py) or SMT-LIB2 (.smt2, .smt) files, or directories to search "
                "recursively. A path that does not exist or cannot be read is a CRITICAL load "
                "error; the other paths are still audited."
            ),
        ),
    ],
    output_format: Annotated[
        AuditFormat | None,
        typer.Option(
            "--format",
            "-f",
            case_sensitive=False,
            show_default=False,
            help=(
                "Output format. Default: sarif for an --output file ending in .sarif, json for "
                "one ending in .json, terminal otherwise."
            ),
        ),
    ] = None,
    min_mks: Annotated[
        float,
        typer.Option(
            "--min-mks", min=0.0, max=1.0, help="Minimum mutation kill score for the gate."
        ),
    ] = DEFAULT_CONFIG.min_mks,
    timeout_ms: TimeoutOption = DEFAULT_CONFIG.timeout_ms,
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            "-o",
            dir_okay=False,
            readable=False,  # it is only written
            help="Write the report to this file and print a one-line summary instead.",
        ),
    ] = None,
    fn_name: Annotated[
        str | None, typer.Option("--fn", help="Audit only the functions with this name.")
    ] = None,
    max_mutants: Annotated[
        int,
        typer.Option(
            "--max-mutants",
            min=1,
            help="Most mutants evaluated per function (the mutation kill score needs at least 1).",
        ),
    ] = DEFAULT_CONFIG.max_mutants,
    samples: Annotated[
        int,
        typer.Option("--samples", min=1, help="Inputs sampled per function in dynamic mode."),
    ] = DEFAULT_CONFIG.dynamic_samples,
    seed: Annotated[
        int,
        typer.Option(
            "--seed", min=0, max=MAX_SEED, help="Random seed for Z3 and the input samplers."
        ),
    ] = DEFAULT_CONFIG.random_seed,
    sandbox_mode: SandboxModeOption = SandboxModeChoice.AUTO,
    changed_only: ChangedOnlyOption = False,
    base: BaseOption = None,
    libraries: LibrariesOption = None,
) -> None:
    """Audit the specs (and implementations) in files and directories.

    Runs Engine 1 (vacuity), Engine 4 (implementation) and Engine 2 (mutation)
    on every spec'd function.  Exit code 0 when the CI gate passes (no CRITICAL
    finding, every decidable check decided, implementations verified, mutation
    kill score at least --min-mks), 1 otherwise, 2 when nothing could be loaded.
    An audit that finds no spec'd function passes, with a warning on stderr.
    """
    chosen = audit_format(output_format, output)
    config = AuditConfig(
        timeout_ms=timeout_ms,
        min_mks=min_mks,
        max_mutants=max_mutants,
        dynamic_samples=samples,
        random_seed=seed,
        sandbox_mode=_requested_mode(sandbox_mode),
        contract_libraries=_contract_libraries(libraries),
    )
    with _user_errors():
        changed = _changed_files(changed_only, base)
        from custodes.api import audit_paths

        report = audit_paths(paths, config=config, fn_name=fn_name, changed=changed)
    if output is None:
        if chosen is AuditFormat.TERMINAL:
            render_audit(report, _stdout())
        else:
            _emit_json(_audit_data(report, chosen))
    else:
        if chosen is AuditFormat.TERMINAL:
            text = plain_text(lambda console: render_audit(report, console), width=_EXPORT_WIDTH)
        else:
            text = json_text(_audit_data(report, chosen))
        _write_output(output, text)
        render_audit_summary(
            report,
            _stdout(),
            document=_DOCUMENT_KIND[chosen],
            destination=str(output),
            nothing_loaded=audit_exit_code(report) == EXIT_ERROR,
        )
    code = audit_exit_code(report)
    if code == EXIT_ERROR:
        _error_line(
            f"nothing was audited: {_plural(len(report.errors), 'load error')} "
            "(listed in the report)"
        )
    elif report.changes is not None and report.changes.no_targets and not report.errors:
        _warning_line(
            f"NO_TARGETS: no changed file to audit ({report.changes.summary}); nothing was checked"
        )
    elif not report.functions and not report.errors:
        _warning_line(
            f"no spec'd function found in {_plural(len(report.files), 'file')}; nothing was "
            "checked (are these the right paths?)"
        )
    if report.unread_contracts:
        _warning_line(unread_contracts_note(report.unread_contracts))
    raise typer.Exit(code)


def audit_format(output_format: AuditFormat | None, output: Path | None) -> AuditFormat:
    """The format of ``custodes audit``: ``--format`` if given, else from the ``--output`` suffix.

    >>> audit_format(None, Path("report.sarif")).value, audit_format(None, None).value
    ('sarif', 'terminal')
    >>> audit_format(AuditFormat.TERMINAL, Path("report.sarif")).value
    'terminal'
    """
    if output_format is not None:
        return output_format
    if output is None:
        return AuditFormat.TERMINAL
    return _OUTPUT_SUFFIX_FORMATS.get(output.suffix.lower(), AuditFormat.TERMINAL)


def audit_exit_code(report: AuditReport) -> int:
    """The exit code of ``custodes audit`` for ``report``.

    :data:`EXIT_ERROR` when nothing was audited because every input failed to
    load (or ``--fn`` matched nothing); otherwise :data:`EXIT_PASSED` exactly
    when :attr:`AuditReport.passed`, else :data:`EXIT_FINDINGS`.  An audit that
    found no spec'd function and no error passes (there is nothing to fail).

    >>> audit_exit_code(AuditReport(version="0"))
    0
    """
    if not report.functions and report.errors:
        return EXIT_ERROR
    return EXIT_PASSED if report.passed else EXIT_FINDINGS


def _audit_data(report: AuditReport, output_format: AuditFormat) -> JsonValue:
    """The JSON or SARIF document of ``report``."""
    if output_format is AuditFormat.SARIF:
        from custodes.reporting.sarif import to_sarif

        return to_sarif(report, base_path=Path.cwd())
    return _with_verdict(report, report.passed, report.failure_reasons)


# ---------------------------------------------------------------------------
# audit-tests
# ---------------------------------------------------------------------------


@app.command("audit-tests")
def audit_tests_command(
    paths: Annotated[
        list[Path],
        typer.Argument(
            show_default=False,
            metavar="TESTS_PATH",
            readable=False,
            help=(
                "Test files or directories (in a directory: test_*.py and *_test.py). A path "
                "that does not exist or cannot be read is a CRITICAL load error."
            ),
        ),
    ],
    target: Annotated[
        Path | None,
        typer.Option(
            "--target",
            readable=False,
            help=(
                "The code under test (a file or directory). Each function a test file imports "
                "and uses is mutated, and those test files must notice each mutant."
            ),
        ),
    ] = None,
    output_format: Annotated[
        AuditTestsFormat | None,
        typer.Option(
            "--format",
            "-f",
            case_sensitive=False,
            show_default=False,
            help=(
                "Output format (text is terminal). Default: sarif for an --output file ending "
                "in .sarif, json for one ending in .json, text otherwise."
            ),
        ),
    ] = None,
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            "-o",
            dir_okay=False,
            readable=False,
            help="Write the report to this file and print a one-line summary instead.",
        ),
    ] = None,
    min_mks: Annotated[
        float,
        typer.Option(
            "--min-mks", min=0.0, max=1.0, help="Minimum mutation kill score per target function."
        ),
    ] = DEFAULT_CONFIG.min_mks,
    no_mutation: Annotated[
        bool,
        typer.Option("--no-mutation", help="Run only the static checks, even with --target."),
    ] = False,
    fail_on: Annotated[
        FailOn,
        typer.Option(
            "--fail-on",
            case_sensitive=False,
            help="Least serious finding severity that fails the gate (CRITICAL always does; "
            "the --min-mks rule applies whatever this is).",
        ),
    ] = FailOn.HIGH,
    max_mutants: Annotated[
        int,
        typer.Option("--max-mutants", min=1, help="Most mutants per target function."),
    ] = DEFAULT_CONFIG.max_mutants,
    jobs: Annotated[
        int,
        typer.Option(
            "--jobs",
            "-j",
            min=1,
            help="Test runs at the same time (above 1, the tests must not share files in the "
            "project directory).",
        ),
    ] = 1,
    python: Annotated[
        str | None,
        typer.Option(
            "--python",
            help="Interpreter that runs the tests (needs pytest, not Custodes). Default: this one.",
        ),
    ] = None,
    test_timeout: Annotated[
        float,
        typer.Option(
            "--test-timeout",
            min=1.0,
            callback=lambda value: _finite_seconds("--test-timeout", value),
            help=(
                "Seconds the tests may take on the original code; each mutant run gets "
                "max(10, 3 x that run + 5), at most this."
            ),
        ),
    ] = 300.0,
    memory_mb: Annotated[
        int,
        typer.Option(
            "--memory-mb",
            min=64,
            help="Address-space limit of a test run (MiB; in linux-rlimit mode only).",
        ),
    ] = 4096,
    timeout_ms: TimeoutOption = DEFAULT_CONFIG.timeout_ms,
    seed: Annotated[
        int,
        typer.Option(
            "--seed",
            min=0,
            max=MAX_SEED,
            help="Seed for Z3 and for Hypothesis (--hypothesis-seed).",
        ),
    ] = DEFAULT_CONFIG.random_seed,
    sandbox_mode: SandboxModeOption = SandboxModeChoice.AUTO,
    changed_only: ChangedOnlyOption = False,
    base: BaseOption = None,
) -> None:
    """Audit a pytest/unittest test suite: do the tests check anything?

    Static checks on every test (no assertions, assertions that cannot fail, swallowed
    errors, tests of their own mocks, Hypothesis assumptions that reject every input), then,
    with --target, mutation testing: the tests that import a function must fail when it is
    changed. Exit code 0 when the gate passes, 1 otherwise, 2 when no test file could be read.
    """
    chosen = _audit_tests_format(output_format, output)
    config = AuditConfig(
        timeout_ms=timeout_ms,
        min_mks=min_mks,
        max_mutants=max_mutants,
        random_seed=seed,
        sandbox_mode=_requested_mode(sandbox_mode),
    )
    with _user_errors():
        changed = _changed_files(changed_only, base)
        from custodes.api import audit_tests

        report = audit_tests(
            paths,
            target=target,
            mutation=not no_mutation,
            config=config,
            fail_on=Severity(fail_on.value),
            python=python,
            jobs=jobs,
            test_timeout_s=test_timeout,
            memory_mb=memory_mb,
            changed=changed,
        )
    code = audit_tests_exit_code(report)
    if output is None:
        if chosen is AuditTestsFormat.TERMINAL:
            render_test_audit(report, _stdout())
        else:
            _emit_json(_audit_tests_data(report, chosen))
    else:
        if chosen is AuditTestsFormat.TERMINAL:
            text = plain_text(
                lambda console: render_test_audit(report, console), width=_EXPORT_WIDTH
            )
        else:
            text = json_text(_audit_tests_data(report, chosen))
        _write_output(output, text)
        render_test_audit_summary(
            report,
            _stdout(),
            document=_DOCUMENT_KIND[chosen.value],
            destination=str(output),
            nothing_loaded=code == EXIT_ERROR,
        )
    if code == EXIT_ERROR:
        _error_line(
            f"nothing was audited: {_plural(len(report.errors), 'load error')} "
            "(listed in the report)"
        )
    elif report.changes is not None and report.changes.no_targets and not report.errors:
        _warning_line(
            f"NO_TARGETS: no changed file to audit ({report.changes.summary}); nothing was checked"
        )
    elif not report.tests and not report.errors and report.changes is None:
        _warning_line(
            f"no test found in {_plural(len(report.files), 'file')}; nothing was checked (are "
            "these the right paths?)"
        )
    raise typer.Exit(code)


def _audit_tests_format(
    output_format: AuditTestsFormat | None, output: Path | None
) -> AuditTestsFormat:
    """``--format`` (``text`` read as ``terminal``), else the ``--output`` suffix's format."""
    if output_format is AuditTestsFormat.TEXT:
        return AuditTestsFormat.TERMINAL
    if output_format is not None:
        return output_format
    return AuditTestsFormat(audit_format(None, output).value)


def audit_tests_exit_code(report: AuditTestsReport) -> int:
    """The exit code of ``custodes audit-tests`` for ``report``.

    :data:`EXIT_ERROR` when no test file could be read (there are load errors and no file
    was read);
    otherwise :data:`EXIT_PASSED` exactly when :attr:`AuditTestsReport.passed`, else
    :data:`EXIT_FINDINGS`.

    >>> audit_tests_exit_code(AuditTestsReport(version="0"))
    0
    """
    if not report.files and report.errors:
        return EXIT_ERROR
    return EXIT_PASSED if report.passed else EXIT_FINDINGS


def _audit_tests_data(report: AuditTestsReport, output_format: AuditTestsFormat) -> JsonValue:
    """The JSON or SARIF document of an ``audit-tests`` report."""
    if output_format is AuditTestsFormat.SARIF:
        from custodes.reporting.sarif import to_sarif

        return to_sarif(report, base_path=Path.cwd())
    return _with_verdict(report, report.passed, report.failure_reasons)


# ---------------------------------------------------------------------------
# diff
# ---------------------------------------------------------------------------


@app.command("diff")
def diff_command(
    file_a: Annotated[
        Path,
        typer.Argument(
            exists=True,
            dir_okay=False,
            show_default=False,
            metavar="FILE_A",
            help="File with spec A (.py, .smt2).",
        ),
    ],
    file_b: Annotated[
        Path,
        typer.Argument(
            exists=True,
            dir_okay=False,
            show_default=False,
            metavar="FILE_B",
            help="File with spec B (.py, .smt2).",
        ),
    ],
    fn_name: Annotated[
        str | None,
        typer.Option(
            "--fn",
            help="Compare this function; without it each file must hold exactly one spec'd one.",
        ),
    ] = None,
    output_format: Annotated[
        ReportFormat,
        typer.Option("--format", "-f", case_sensitive=False, help="Output format."),
    ] = ReportFormat.TERMINAL,
    timeout_ms: TimeoutOption = DEFAULT_CONFIG.timeout_ms,
    libraries: LibrariesOption = None,
) -> None:
    """Check whether two specs are equivalent (Engine 3) and show distinguishing witnesses.

    Spec B's parameters are matched with spec A's by position.  Exit code 0 when
    the specs are proved equivalent, 1 when they are inequivalent or the solver
    could not decide, 2 on errors.
    """
    config = AuditConfig(timeout_ms=timeout_ms, contract_libraries=_contract_libraries(libraries))
    with _user_errors():
        from custodes.api import diff_paths

        report = diff_paths(file_a, file_b, fn_name=fn_name, config=config)
    if output_format is ReportFormat.JSON:
        _emit_json(_model_data(report))
    else:
        render_equivalence(report, _stdout())
    equivalent = report.status is EquivalenceStatus.EQUIVALENT
    raise typer.Exit(EXIT_PASSED if equivalent else EXIT_FINDINGS)


# ---------------------------------------------------------------------------
# disambiguate
# ---------------------------------------------------------------------------


@app.command("disambiguate")
def disambiguate_command(
    requirement: Annotated[
        str,
        typer.Option("--req", show_default=False, help="The requirement in natural language."),
    ],
    signature: Annotated[
        str,
        typer.Option(
            "--sig",
            show_default=False,
            help='The Python signature, e.g. "def withdraw(balance: int, amount: int) -> int".',
        ),
    ],
    samples: Annotated[
        int, typer.Option("--samples", min=1, help="Candidate specs to generate.")
    ] = DEFAULT_CANDIDATE_SAMPLES,
    model: Annotated[
        str, typer.Option("--model", help="LLM that generates the candidates.")
    ] = DEFAULT_MODEL,
    output_format: Annotated[
        ReportFormat,
        typer.Option("--format", "-f", case_sensitive=False, help="Output format."),
    ] = ReportFormat.TERMINAL,
    timeout_ms: TimeoutOption = DEFAULT_CONFIG.timeout_ms,
) -> None:
    """Generate candidate specs with an LLM, filter them (Engine 1) and cluster them (Engine 3).

    Needs the optional llm extra (pip install 'custodes[llm]', or uv sync --extra
    llm in a Custodes checkout) and an API key.
    Exit code 0 when every valid candidate falls into one cluster, 1 when the
    candidates disagree (the questions show where) or none is valid, 2 on errors.
    LLM sampling is not deterministic.
    """
    config = AuditConfig(timeout_ms=timeout_ms)
    with _user_errors():
        generator = generator_for(model)
        from custodes.api import disambiguate

        report = disambiguate(
            requirement, signature, generator=generator, samples=samples, config=config
        )
    if output_format is ReportFormat.JSON:
        _emit_json(_model_data(report))
    else:
        render_disambiguation(report, _stdout())
    raise typer.Exit(disambiguation_exit_code(report))


def disambiguation_exit_code(report: DisambiguationReport) -> int:
    """:data:`EXIT_PASSED` iff some candidate is valid and all valid ones form one cluster.

    >>> disambiguation_exit_code(DisambiguationReport(requirement="r", signature="s", model="m"))
    1
    """
    clustering = report.clustering
    agree = clustering is not None and len(clustering.clusters) == 1
    return EXIT_PASSED if agree else EXIT_FINDINGS


# ---------------------------------------------------------------------------
# bench
# ---------------------------------------------------------------------------


def default_jobs() -> int:
    """The default ``bench --jobs``: the usable CPUs, at most 4.

    With more than one job every task runs in a fresh interpreter (ADR 0010).
    """
    if sys.platform.startswith("linux"):
        cpus = len(os.sched_getaffinity(0))
    else:  # pragma: no cover - sched_getaffinity is Linux only
        cpus = os.cpu_count() or 1
    return max(1, min(_MAX_DEFAULT_JOBS, cpus))


@app.command("bench")
def bench_command(
    suite: Annotated[
        str,
        typer.Option(
            "--suite",
            help="Suite name in custodes/bench/datasets, or the path of a .jsonl suite file.",
        ),
    ] = "starter",
    evaluate_traps: Annotated[
        bool,
        typer.Option(
            "--evaluate-traps",
            help="Also score every planted trap; each must be caught (offline self-test).",
        ),
    ] = False,
    output_format: Annotated[
        ReportFormat,
        typer.Option("--format", "-f", case_sensitive=False, help="Output format."),
    ] = ReportFormat.TERMINAL,
    jobs: Annotated[
        int | None,
        typer.Option(
            "--jobs",
            "-j",
            min=1,
            show_default=False,
            help=(
                "Tasks evaluated in parallel, each in a fresh interpreter; 1 runs them in this "
                "process. Default: the usable CPUs, at most 4."
            ),
        ),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            show_default=False,
            help=(
                "Score LLM-generated candidate specs from this model instead of the gold specs "
                f"(needs the llm extra; e.g. {DEFAULT_MODEL})."
            ),
        ),
    ] = None,
    samples: Annotated[
        int | None,
        typer.Option(
            "--samples",
            min=1,
            show_default=False,
            help=f"Candidates per task with --model (default {DEFAULT_CANDIDATE_SAMPLES}).",
        ),
    ] = None,
    timeout_ms: TimeoutOption = DEFAULT_CONFIG.timeout_ms,
    report_md: Annotated[
        Path | None,
        typer.Option(
            "--report-md",
            metavar="PATH",
            dir_okay=False,
            show_default=False,
            help=(
                "Also write a Markdown report to PATH: failure modes, results by task, "
                "surviving mutants, and the versions, seed and limits that reproduce the run "
                "(deterministic; set SOURCE_DATE_EPOCH to fix its time too)."
            ),
        ),
    ] = None,
) -> None:
    """Run the benchmark: score the gold specs, the traps, the test suites, or LLM candidates.

    Without --model: exit code 0 when every gold spec scores 1.0, (with
    --evaluate-traps) every trap is caught, and every test-suite task is judged
    as planted; 1 otherwise.  With --model: exit code 0 once the candidates are
    scored (the mean rewards are the result).  Exit code 2 on errors.
    """
    if model is None and samples is not None:
        raise typer.BadParameter("--samples needs --model", param_hint="'--samples'")
    if model is not None and evaluate_traps:
        raise typer.BadParameter(
            "--evaluate-traps cannot be combined with --model", param_hint="'--evaluate-traps'"
        )
    config = AuditConfig(timeout_ms=timeout_ms)
    workers = jobs if jobs is not None else default_jobs()
    command = ["bench", "--suite", suite]
    if evaluate_traps:
        command.append("--evaluate-traps")
    if model is not None:
        command += ["--model", model, "--samples", str(samples or DEFAULT_CANDIDATE_SAMPLES)]
    if timeout_ms != DEFAULT_CONFIG.timeout_ms:
        command += ["--timeout-ms", str(timeout_ms)]
    if report_md is not None:
        command += ["--report-md", str(report_md)]
    report_target = _BenchReportTarget(report_md, command)
    with _user_errors():
        report_target.check()
    if model is not None:
        _bench_model(
            suite,
            model,
            samples or DEFAULT_CANDIDATE_SAMPLES,
            output_format,
            config,
            workers,
            report_target,
        )
    with _user_errors():
        report = _run_suite(suite, evaluate_traps=evaluate_traps, config=config, jobs=workers)
        report_target.save(report, config)
    if output_format is ReportFormat.JSON:
        _emit_json(_with_verdict(report, report.passed, report.failure_reasons))
    else:
        render_suite(report, _stdout())
    raise typer.Exit(EXIT_PASSED if report.passed else EXIT_FINDINGS)


@dataclass(frozen=True)
class _BenchReportTarget:
    """Where ``bench --report-md`` writes, and the command that reproduces the run."""

    path: Path | None
    command: list[str]

    def check(self) -> None:
        """Fail before the run, not after it: the directory must exist, and
        ``SOURCE_DATE_EPOCH`` must be usable.

        Raises:
            BenchReportError: if not.
        """
        if self.path is None:
            return
        from custodes.reporting.markdown import generated_at

        generated_at()
        directory = self.path.parent
        if not directory.is_dir():
            raise BenchReportError(
                f"cannot write the benchmark report to `{self.path}`: `{directory}` is not a "
                "directory"
            )

    def save(self, report: SuiteReport | ModelBenchReport, config: AuditConfig) -> None:
        """Render and write the Markdown report (nothing without ``--report-md``).

        Raises:
            BenchReportError: if the file cannot be written, or ``SOURCE_DATE_EPOCH`` is bad.
        """
        if self.path is None:
            return
        from custodes.reporting.markdown import collect_provenance, render_bench_markdown

        model = report.model if isinstance(report, ModelBenchReport) else None
        samples = report.samples if isinstance(report, ModelBenchReport) else None
        provenance = collect_provenance(
            config,
            command=self.command,
            sandbox=sandbox_capabilities(config.sandbox_mode).mode,
            model=model,
            samples=samples,
        )
        text = render_bench_markdown(report, provenance)
        try:
            self.path.write_text(text, encoding="utf-8", newline="\n")
        except OSError as exc:
            raise BenchReportError(
                f"cannot write the benchmark report to `{self.path}`: {exc.strerror or exc}"
            ) from None


def _is_suite_file(suite: str) -> bool:
    """Whether ``--suite`` names a file (a path or ``*.jsonl``) rather than a shipped suite."""
    return suite.endswith(".jsonl") or "/" in suite or os.sep in suite


def _load_tasks(suite: str) -> tuple[str, Corpus]:
    """The suite's name and validated tasks (a shipped suite, or a ``.jsonl`` file).

    Raises:
        AdapterError: if the suite does not exist, cannot be read or has no task.
        SpecParseError: for an invalid record.
    """
    from custodes.bench.runner import load_corpus, parse_corpus

    if _is_suite_file(suite):
        path = Path(suite)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise AdapterError(f"cannot read benchmark suite `{path}`: {exc}") from exc
        name, corpus = path.stem, parse_corpus(text, origin=str(path))
    else:
        name, corpus = suite, load_corpus(suite)
    if not corpus.tasks and not corpus.test_tasks:
        raise AdapterError(f"benchmark suite `{suite}` has no tasks")
    return name, corpus


def _run_suite(suite: str, *, evaluate_traps: bool, config: AuditConfig, jobs: int) -> SuiteReport:
    """Score a shipped suite or a suite file: its spec tasks and its test-suite tasks."""
    from custodes.bench.runner import run_tasks

    name, corpus = _load_tasks(suite)
    return run_tasks(
        corpus.tasks,
        evaluate_traps=evaluate_traps,
        config=config,
        jobs=jobs,
        suite=name,
        test_tasks=corpus.test_tasks,
    )


def _bench_model(
    suite: str,
    model: str,
    samples: int,
    output_format: ReportFormat,
    config: AuditConfig,
    jobs: int,
    report_target: _BenchReportTarget,
) -> NoReturn:
    """``bench --model``: generate candidates per task, score them, render, exit.

    Exit code 0 when every task was scored; 2 (after the report) when some task
    could not be generated or scored, because its mean then counts as 0.0.
    """
    with _user_errors():
        from custodes.bench.runner import score_model

        name, corpus = _load_tasks(suite)
        if not corpus.tasks:
            raise AdapterError(f"benchmark suite `{suite}` has no spec tasks for a model to write")
        generator = generator_for(model)
        report = score_model(
            generator,
            name,
            corpus.tasks,
            samples=samples,
            config=config,
            jobs=jobs,
            test_suites_skipped=len(corpus.test_tasks),
        )
        report_target.save(report, config)
    if output_format is ReportFormat.JSON:
        _emit_json(_model_data(report))
    else:
        render_model_bench(report, _stdout())
    failed = report.failed_tasks
    if failed:
        _error_line(
            f"{len(failed)} of {_plural(len(report.tasks), 'task')} could not be scored (each "
            "counts as 0.0 in the means): "
            + "; ".join(f"`{task.task_id}`: {task.error}" for task in failed[:3])
            + ("; ..." if len(failed) > 3 else "")
        )
        raise typer.Exit(EXIT_ERROR)
    raise typer.Exit(EXIT_PASSED)


# ---------------------------------------------------------------------------
# mcp
# ---------------------------------------------------------------------------


@app.command("mcp")
def mcp_command() -> None:
    """Run the MCP (Model Context Protocol) stdio server for coding agents.

    It exposes Custodes' audit, diff, verify and score tools; configure it in
    Claude Code or Cursor as the command `custodes mcp`.  Exit code 2 when the
    server is not available in this installation.
    """
    with _user_errors():
        entry_point = mcp_entry_point()
        entry_point()


def mcp_entry_point() -> Callable[[], object]:
    """The MCP server's ``main`` (imported on demand, so other commands never load it).

    Exits with :data:`EXIT_ERROR` and a clear message when
    :data:`MCP_SERVER_MODULE` is missing, cannot be imported, or has no callable
    ``main``.
    """
    try:
        module = importlib.import_module(MCP_SERVER_MODULE)
    except ModuleNotFoundError as exc:
        if exc.name == MCP_SERVER_MODULE:
            _fail(
                f"the MCP server is not available in this installation: the module "
                f"`{MCP_SERVER_MODULE}` is missing"
            )
        _fail(f"the MCP server cannot start: {exc}; reinstall custodes with its dependencies")
    except ImportError as exc:
        _fail(f"the MCP server cannot start: {exc}")
    entry_point = getattr(module, "main", None)
    if not callable(entry_point):
        _fail(f"the MCP server cannot start: `{MCP_SERVER_MODULE}` has no `main()` entry point")
    result: Callable[[], object] = entry_point
    return result


# ---------------------------------------------------------------------------
# Output helpers (the writing itself is done by custodes.reporting.terminal)
# ---------------------------------------------------------------------------

_stdout = stdout_console
"""The console of a command's report on stdout (:func:`~custodes.reporting.terminal.stdout_console`)."""
_emit_json = print_json
_error_line = print_error
_warning_line = print_warning
_json_text = json_text


def _fail(message: str) -> NoReturn:
    """Print ``error: message`` in red on stderr and exit with :data:`EXIT_ERROR`."""
    _error_line(message)
    raise typer.Exit(EXIT_ERROR)


@contextlib.contextmanager
def _user_errors() -> Iterator[None]:
    """Turn a :class:`~custodes.errors.CustodesError` into an ``error:`` line and exit 2."""
    try:
        yield
    except CustodesError as exc:
        _fail(str(exc) or type(exc).__name__)


def _write_output(path: Path, text: str) -> None:
    """Write ``text`` (newline-terminated, UTF-8) to ``path``; exit 2 if that fails.

    Lone surrogates (a file name that is not UTF-8 appears in the report as
    ``\\udcff``) are written as ``\\udcff`` escapes, so the file is valid UTF-8.
    """
    try:
        path.write_text(
            text if text.endswith("\n") else text + "\n",
            encoding="utf-8",
            errors="backslashreplace",
        )
    except OSError as exc:
        _fail(f"cannot write `{path}`: {exc.strerror or exc}")


def _model_data(model: BaseModel) -> dict[str, JsonValue]:
    """``model`` as JSON-compatible data (:func:`_json_safe`)."""
    data = _json_safe(model.model_dump(mode="json"))
    if not isinstance(data, dict):  # pragma: no cover - a model always dumps to a dict
        raise TypeError(f"{type(model).__name__} did not dump to an object")
    return data


def _with_verdict(
    model: BaseModel, passed: bool, failure_reasons: Sequence[str]
) -> dict[str, JsonValue]:
    """The report's fields followed by its CI verdict (``passed``, ``failure_reasons``)."""
    data = _model_data(model)
    data["passed"] = passed
    data["failure_reasons"] = list(failure_reasons)
    return data


def _json_safe(value: object) -> JsonValue:
    """``value`` (JSON-compatible data) that :func:`json.dumps` can always write.

    ``nan``/``inf`` become ``None`` (as in pydantic's JSON), and an ``int`` too
    long for Python to convert to text becomes the string ``"<int with N decimal
    digits>"`` (Python's ``json`` could neither write nor read it back).
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, int):
        return value_repr(value) if int_too_long(value) else value
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_safe(item) for item in value]
    raise TypeError(f"not JSON data: {type(value).__name__}")


def _plural(count: int, word: str) -> str:
    """``"1 file"``, ``"2 files"``."""
    return f"{count} {word if count == 1 else word + 's'}"


if __name__ == "__main__":
    main()
