"""The ``custodes audit-tests`` use case: static checks, then mutation testing (ADR 0022).

:func:`audit_test_suite` reads the test files, runs the static checks
(:mod:`custodes.testaudit.checks`) on every test, and -- with a target and a
:class:`~custodes.runtime.base.SuiteRunner` -- maps the tests to the target functions and
mutation-tests those (:mod:`custodes.testaudit.mutation`).  It builds no infrastructure:
the composition root (:func:`custodes.api.audit_tests`) passes the runner in.

A file named explicitly is read whatever its name; a directory contributes the files pytest
collects by default (``test_*.py``, ``*_test.py``).  Test ids are pytest node ids, with the
file's path relative to the project root, so they (and the SARIF fingerprints built from them)
do not depend on how the paths were spelled.  A file that cannot be read or parsed is
a CRITICAL ``UNSUPPORTED_SPEC`` load error at the file level, as in ``custodes audit``.
"""

from __future__ import annotations

import ast
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from custodes import __version__
from custodes.config import AuditConfig
from custodes.reporting.models import (
    DEFAULT_FAIL_ON,
    AuditedTest,
    AuditTestsReport,
    Finding,
    FindingKind,
    MutationTesting,
    Severity,
    SourceLocation,
)
from custodes.runtime.base import SuiteRunner
from custodes.testaudit.checks import audit_test_file
from custodes.testaudit.discovery import (
    ImportTable,
    is_test_file,
    package_of,
    python_files,
    read_python_source,
)
from custodes.testaudit.mapping import map_tests, read_targets
from custodes.testaudit.mutation import MutationOptions, run_mutation_testing

__all__ = [
    "FILE_LEVEL",
    "PROJECT_MARKERS",
    "SuiteAuditRequest",
    "audit_test_suite",
    "node_path",
    "project_root",
]

FILE_LEVEL: Final = "<file>"
"""``function`` of a load error (the same marker as ``custodes audit``)."""

PROJECT_MARKERS: Final = ("pyproject.toml", "setup.cfg", "setup.py", "pytest.ini", "tox.ini")
"""Files that mark a project root (the working directory of the test runs)."""

_READ_ERRORS = (OSError, SyntaxError, UnicodeDecodeError, ValueError, RecursionError)


@dataclass(frozen=True)
class SuiteAuditRequest:
    """What to audit.

    Attributes:
        paths: Test files and directories.
        target: The code under test (``--target``), or ``None`` for the static checks only.
        mutation: ``False`` for ``--no-mutation``.
        config: Z3 time limit and seed (``min_mks`` is in :attr:`options`).
        options: Mutation-testing limits and the minimum kill score.
        fail_on: The least serious severity that fails the gate.
        project_root: Working directory of the test runs (default: :func:`project_root`).
    """

    paths: Sequence[Path]
    target: Path | None = None
    mutation: bool = True
    config: AuditConfig = field(default_factory=AuditConfig)
    options: MutationOptions = field(default_factory=MutationOptions)
    fail_on: Severity = DEFAULT_FAIL_ON
    project_root: Path | None = None


def project_root(paths: Sequence[Path]) -> Path:
    """The nearest directory above the first test path with a :data:`PROJECT_MARKERS` file.

    The current directory when there is none.
    """
    if not paths:
        return Path.cwd()
    first = Path(os.path.abspath(paths[0]))
    start = first if first.is_dir() else first.parent
    for directory in (start, *start.parents):
        if any((directory / marker).is_file() for marker in PROJECT_MARKERS):
            return directory
    return Path.cwd()


def audit_test_suite(
    request: SuiteAuditRequest, runner_factory: Callable[[], SuiteRunner] | None
) -> AuditTestsReport:
    """Audit a test suite (see the module docstring).

    Args:
        request: What to audit.
        runner_factory: Builds the runner when mutation testing runs (``None``: no runner,
            mutation testing is skipped with that reason).

    Raises:
        custodes.errors.ExecutionError: if the runner cannot start any test run.
    """
    draft = _Draft()
    parsed: list[tuple[Path, ast.Module, ImportTable]] = []
    root = request.project_root or project_root(request.paths)
    for file in _test_files(request.paths, draft.errors):
        try:
            audit = audit_test_file(
                str(file),
                read_python_source(file),
                request.config,
                node_path=node_path(file, root),
            )
        except _READ_ERRORS as exc:
            draft.errors.append(_load_error(str(file), _reason(exc), _line(exc)))
            continue
        draft.files.append(str(file))
        draft.tests.extend(audit.tests)
        draft.findings.extend(audit.findings)
        draft.suppressed.extend(audit.suppressed)
        parsed.append((file, audit.parsed.tree, audit.parsed.imports))
    mutation = _mutation(request, parsed, draft.errors, runner_factory)
    return AuditTestsReport(
        version=__version__,
        files=draft.files,
        tests=draft.tests,
        findings=draft.findings,
        suppressed=draft.suppressed,
        errors=draft.errors,
        mutation=mutation,
        min_mks=request.options.min_mks,
        fail_on=request.fail_on,
    )


@dataclass
class _Draft:
    files: list[str] = field(default_factory=list)
    tests: list[AuditedTest] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    suppressed: list[Finding] = field(default_factory=list)
    errors: list[Finding] = field(default_factory=list)


def _test_files(paths: Sequence[Path], errors: list[Finding]) -> list[Path]:
    seen: set[str] = set()
    found: list[Path] = []

    def problem(path: str, message: str) -> None:
        errors.append(_load_error(path, message, None))

    for path in paths:
        if _is_directory(path):
            files = [f for f in python_files(path, problem) if is_test_file(f)]
        elif os.path.lexists(path):
            files = [path]
        else:
            problem(str(path), f"no such file or directory: `{path}`")
            continue
        for file in files:
            key = os.path.realpath(file)
            if key not in seen:
                seen.add(key)
                found.append(file)
    return found


def node_path(file: Path, root: Path) -> str:
    """The path of ``file`` in pytest node ids: relative to ``root`` with ``/`` separators
    (absolute when the file is outside ``root``), however the user spelled it."""
    absolute = Path(os.path.abspath(file))
    try:
        return absolute.relative_to(os.path.abspath(root)).as_posix()
    except ValueError:
        return absolute.as_posix()


def _mutation(
    request: SuiteAuditRequest,
    parsed: list[tuple[Path, ast.Module, ImportTable]],
    errors: list[Finding],
    runner_factory: Callable[[], SuiteRunner] | None,
) -> MutationTesting:
    target = request.target
    if target is None:
        return MutationTesting(
            skipped_reason="no --target was given, so only the static checks ran"
        )
    if not request.mutation:
        return MutationTesting(
            target=str(target), skipped_reason="--no-mutation: only the static checks ran"
        )
    testing = MutationTesting(requested=True, target=str(target))
    if not os.path.exists(target):
        errors.append(_load_error(str(target), f"no such file or directory: `{target}`", None))
        return testing.model_copy(
            update={"skipped_reason": f"the target `{target}` does not exist"}
        )
    if runner_factory is None:
        return testing.model_copy(update={"skipped_reason": "no test runner is available"})
    root = request.project_root or project_root(request.paths)
    targets = read_targets(
        target,
        test_paths=request.paths,
        test_directories=sorted({Path(os.path.abspath(p)).parent for p, _, _ in parsed}),
        project_root=root,
    )
    notes = [message for _, message in targets.ambiguous]
    errors.extend(_load_error(path, message, None) for path, message in targets.problems)
    mapping = map_tests(parsed, targets, project_root=root, read_conftest=_read_conftest)
    runner = runner_factory()
    result = run_mutation_testing(
        mapping.mapped,
        targets,
        runner,
        project_root=root,
        options=request.options,
        display=str,
    )
    return testing.model_copy(
        update={
            "python": runner.python,
            "functions": result.functions,
            "unmapped": mapping.unmapped,
            "not_mutated": result.not_mutated,
            "notes": notes,
        }
    )


def _read_conftest(path: Path) -> tuple[ast.Module, ImportTable] | None:
    try:
        tree = ast.parse(read_python_source(path), filename=str(path))
    except _READ_ERRORS:
        return None
    return tree, ImportTable.of(tree, package=package_of(path))


def _is_directory(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _reason(exc: BaseException) -> str:
    if isinstance(exc, SyntaxError):
        return f"syntax error: {exc.msg}"
    if isinstance(exc, RecursionError):
        return "the file is nested too deeply to analyse"
    if isinstance(exc, OSError):
        return f"cannot read the file: {exc.strerror or exc}"
    return f"cannot read the file: {exc}"


def _line(exc: BaseException) -> int | None:
    return exc.lineno if isinstance(exc, SyntaxError) else None


def _load_error(path: str, message: str, line: int | None) -> Finding:
    where = f"{path}:{line}" if line is not None else path
    return Finding(
        kind=FindingKind.UNSUPPORTED_SPEC,
        severity=Severity.CRITICAL,
        function=FILE_LEVEL,
        message=f"{where}: {message}",
        location=SourceLocation(path=path, line=line),
    )
