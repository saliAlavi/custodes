"""Tests for the rich terminal renderers, :mod:`custodes.reporting.terminal`.

ARCHITECTURE.md §4.8.  Reports come from real engine runs (real Z3, the real
sandbox, the real benchmark runner) wherever that is cheap; reports with shapes
the engines do not produce on demand (an undecided equivalence, unknown
mutants, failing benchmark runs, huge or unicode witnesses) are built directly
from the pydantic models, which are plain data.  Nothing is mocked.

Every expected string is derived from the report being rendered (through the
public formatting helpers), so the tests pin what is shown, not which witness
Z3 happened to pick.  Rendered text is compared with whitespace normalised,
because rich wraps long lines.
"""

from __future__ import annotations

import doctest
import functools
import io
import json
import pathlib
import re
import subprocess
import sys
import textwrap
from collections.abc import Callable, Iterator

import pytest
from rich.console import Console

from custodes.adapters.python_adapter import PythonAdapter, load_python_source
from custodes.adapters.smtlib_adapter import load_smtlib_source
from custodes.bench.runner import load_suite, run_tasks
from custodes.bench.schema import (
    BenchTask,
    CandidateResult,
    Domain,
    ModelBenchReport,
    ModelTaskResult,
    RewardBreakdown,
    SuiteReport,
    TaskResult,
    TrapKind,
    TrapResult,
)
from custodes.config import AuditConfig
from custodes.engines.equivalence import check_equivalence, cluster_specs
from custodes.engines.mutation import audit_mutations
from custodes.engines.vacuity import audit_vacuity
from custodes.engines.verifier import verify_implementation
from custodes.ir.schema import FunctionUnit, SpecIR
from custodes.reporting import terminal as terminal_module
from custodes.reporting.models import (
    SPEC_AUDIT_SEVERITIES,
    AnalysisMode,
    AuditReport,
    CandidateSpec,
    CheckOutcome,
    ClusteringReport,
    DisambiguationQuestion,
    DisambiguationReport,
    EquivalenceReport,
    EquivalenceStatus,
    Finding,
    FindingKind,
    FunctionAudit,
    MutantResult,
    MutantStatus,
    MutationOperator,
    MutationReport,
    Severity,
    SolverStatus,
    SourceLocation,
    VacuityReport,
    Verdict,
    VerificationReport,
    VerificationStatus,
    Witness,
)
from custodes.reporting.terminal import (
    ELLIPSIS,
    MAX_LISTED_MUTANTS,
    MAX_TEXT_CHARS,
    MAX_VALUE_CHARS,
    SURVIVORS_OF_A_VIOLATED_IMPLEMENTATION,
    format_assignments,
    format_value,
    plain_text,
    render_audit,
    render_disambiguation,
    render_equivalence,
    render_model_bench,
    render_suite,
)
from custodes.runtime import SubprocessExecutor

CONFIG = AuditConfig(dynamic_samples=30)
"""Default solver timeout; few dynamic samples keep the sandbox runs short."""

AUDITED_SOURCE = textwrap.dedent(
    """\
    from custodes import ensures, requires


    @requires("balance >= 0")
    @requires("amount > 0")
    @ensures("result >= 0")
    def withdraw(balance: int, amount: int) -> int:
        if amount <= balance:
            return balance - amount
        return balance


    @requires("x >= 0")
    @ensures("result == x + 1")
    def off_by_one(x: int) -> int:
        return x + 2


    @requires("x > 0")
    @requires("x < 0")
    @ensures("result == x")
    def never(x: int) -> int:
        return x


    @requires("len(name) > 0")
    @ensures("len(result) == len(name) + 1")
    def shout(name: str) -> str:
        return name + "!"


    @requires("n >= 0")
    @requires("n <= 20")
    @ensures("result >= 0")
    def triangle(n: int) -> int:
        total = 0
        for i in range(n + 1):
            total += i
        return total
    """
)
"""A weak spec (7 survivors), a violated implementation, a vacuous spec, a ``str``
spec and a loop (dynamic mode)."""

SMTLIB_SOURCE = (
    "(declare-const x Int)(declare-const result Int)(assert (> x 0))(assert (= result (+ x 1)))"
)

BROKEN_SOURCE = "def broken(:\n    pass\n"

UNICODE_TEXT = "héllo ✓ 日本語 \U0001f600"
MARKUP_TEXT = "[bold]not markup[/bold] [/] :smile:"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _plain_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Environment variables that would change rich's colour or width decisions."""
    for name in ("NO_COLOR", "FORCE_COLOR", "TTY_COMPATIBLE", "TTY_INTERACTIVE", "COLUMNS"):
        monkeypatch.delenv(name, raising=False)


def make_console(*, color: bool = False) -> Console:
    """A recording console writing to a buffer (never to stdout)."""
    if color:
        return Console(
            file=io.StringIO(),
            force_terminal=True,
            color_system="truecolor",
            width=120,
            record=True,
        )
    return Console(file=io.StringIO(), no_color=True, width=120, record=True)


def rendered(render: Callable[[Console], None], *, color: bool = False) -> str:
    """The plain text a renderer writes."""
    console = make_console(color=color)
    render(console)
    return console.export_text()


def flat(text: str) -> str:
    """``text`` with every run of whitespace collapsed to one space."""
    return " ".join(text.split())


def assert_shows(text: str, *expected: str) -> None:
    """Each expected string occurs in ``text`` (whitespace normalised)."""
    haystack = flat(text)
    for item in expected:
        assert flat(item) in haystack, f"{item!r} not rendered"


def section(text: str, start: str, end: str | None = None) -> str:
    """The part of ``text`` from ``start`` up to (not including) ``end``."""
    begin = text.index(start)
    stop = text.index(end, begin + len(start)) if end is not None else len(text)
    return text[begin:stop]


def where(location: SourceLocation | None) -> str:
    assert location is not None
    return f"{location.path}:{location.line}"


def audit_unit(unit: FunctionUnit, executor: SubprocessExecutor) -> FunctionAudit:
    """Engine 1, Engine 4, then Engine 2 unless Engine 1 found a CRITICAL defect (§4.7)."""
    spec = unit.spec
    vacuity = audit_vacuity(spec, CONFIG)
    verification = verify_implementation(unit, CONFIG, executor)
    critical = any(f.severity is Severity.CRITICAL for f in vacuity.findings)
    mutation = (
        audit_mutations(unit, CONFIG, executor)
        if unit.implementation is not None and not critical
        else None
    )
    span = spec.location
    location = (
        SourceLocation(
            path=span.path,
            line=span.line,
            column=span.column + 1 if span.column is not None else None,
        )
        if span is not None
        else None
    )
    return FunctionAudit(
        function=spec.name,
        location=location,
        preconditions=[c.source for c in spec.preconditions],
        postconditions=[c.source for c in spec.postconditions],
        uses_real_abstraction=spec.uses_real_abstraction,
        vacuity=vacuity,
        verification=verification,
        mutation=mutation,
        findings=[
            *vacuity.findings,
            *verification.findings,
            *(mutation.findings if mutation is not None else []),
        ],
    )


def load_error() -> Finding:
    """A real adapter error (a syntax error) as the CRITICAL finding ``audit`` reports."""
    [error] = PythonAdapter().load_source(BROKEN_SOURCE, origin="broken.py").errors
    message = str(error).removeprefix(f"{error.path}:{error.line}: ")
    return Finding(
        kind=FindingKind.UNSUPPORTED_SPEC,
        severity=Severity.CRITICAL,
        function="<file>",
        message=f"{error.path}:{error.line}: {message}",
        location=SourceLocation(path=error.path, line=error.line),
    )


def spec_of(requires: list[str], ensures: list[str]) -> SpecIR:
    """A ``withdraw(balance, amount)`` spec with the given clauses."""
    lines = ["from custodes import ensures, requires"]
    lines += [f"@requires({clause!r})" for clause in requires]
    lines += [f"@ensures({clause!r})" for clause in ensures]
    lines += ["def withdraw(balance: int, amount: int) -> int:", "    return balance - amount"]
    [unit] = load_python_source("\n".join(lines) + "\n")
    return unit.spec


WITHDRAW_PRE = ["balance >= 0", "amount > 0"]
EXACT = spec_of(WITHDRAW_PRE, ["result == balance - amount"])
NARROW = spec_of([*WITHDRAW_PRE, "amount <= balance"], ["result == balance - amount"])
WEAK = spec_of(WITHDRAW_PRE, ["result >= 0"])


# ---------------------------------------------------------------------------
# Module-scoped reports (real engines)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def executor() -> SubprocessExecutor:
    return SubprocessExecutor(CONFIG)


@pytest.fixture(scope="module")
def audit_report(executor: SubprocessExecutor) -> AuditReport:
    """Five Python functions and one SMT-LIB2 spec, audited by the real engines, plus a load error."""
    units = load_python_source(AUDITED_SOURCE, origin="bank.py")
    units += load_smtlib_source(SMTLIB_SOURCE, origin="inc.smt2")
    return AuditReport(
        version="0.1.0",
        files=["bank.py", "broken.py", "inc.smt2"],
        functions=[audit_unit(unit, executor) for unit in units],
        errors=[load_error()],
        min_mks=CONFIG.min_mks,
    )


@pytest.fixture(scope="module")
def audit_text(audit_report: AuditReport) -> str:
    return rendered(lambda console: render_audit(audit_report, console))


@pytest.fixture(scope="module")
def passing_report(executor: SubprocessExecutor) -> AuditReport:
    """A tight spec with a correct implementation: the CI gate passes."""
    source = textwrap.dedent(
        """\
        from custodes import ensures

        @ensures("result == x + 1")
        def inc(x: int) -> int:
            return x + 1
        """
    )
    units = load_python_source(source, origin="inc.py")
    return AuditReport(
        version="0.1.0",
        files=["inc.py"],
        functions=[audit_unit(unit, executor) for unit in units],
        min_mks=CONFIG.min_mks,
    )


def function_audit(report: AuditReport, name: str) -> FunctionAudit:
    return next(fn for fn in report.functions if fn.function == name)


def function_section(report: AuditReport, text: str, name: str) -> str:
    """The rendered section of one function (up to the next function or the findings)."""
    names = [fn.function for fn in report.functions]
    position = names.index(name)
    fn = report.functions[position]
    start = f"{name}  {where(fn.location)}" if fn.location is not None else name
    if position + 1 < len(names):
        following = report.functions[position + 1]
        end = f"{following.function}  {where(following.location)}"
    else:
        end = "Findings ("
    return section(text, start, end)


# ---------------------------------------------------------------------------
# Value formatting
# ---------------------------------------------------------------------------


def test_importing_the_renderers_does_not_load_z3() -> None:
    """The CLI renders reports without importing the solver (fresh interpreter)."""
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, custodes.reporting.terminal; print('z3' in sys.modules)",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=300,
    )
    assert completed.stdout.strip() == "False"


def test_module_doctests_pass() -> None:
    results = doctest.testmod(terminal_module)
    assert results.attempted > 0
    assert results.failed == 0


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("abc", "'abc'"),
        ("it's", '"it\'s"'),
        ("", "''"),
        (UNICODE_TEXT, repr(UNICODE_TEXT)),
        ([1, 2, 3], "[1, 2, 3]"),
        ([], "[]"),
        ([[1], ["a", None]], "[[1], ['a', None]]"),
        ([True, False], "[True, False]"),
        (None, "None"),
        (-7, "-7"),
        (0.5, "0.5"),
        ({"k": [1]}, "{'k': [1]}"),
        ((1,), "(1,)"),
        ((1, "a"), "(1, 'a')"),
        ((), "()"),
    ],
)
def test_values_are_python_literals(value: object, expected: str) -> None:
    assert format_value(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "x" * 10_000,
        list(range(100_000)),
        [["nested"] * 50] * 50,
        {f"key{i}": i for i in range(1000)},
        "y" * 81,
    ],
    ids=["long-string", "long-list", "nested", "dict", "just-over"],
)
def test_long_values_are_cut_with_an_ellipsis(value: object) -> None:
    text = format_value(value)
    assert len(text) == MAX_VALUE_CHARS
    assert text.endswith(ELLIPSIS)
    assert text[:-1] == repr(value)[: MAX_VALUE_CHARS - 1]


def test_a_value_exactly_at_the_limit_is_not_cut() -> None:
    value = "z" * (MAX_VALUE_CHARS - 2)
    assert format_value(value) == repr(value)
    assert format_value([1, 2], limit=6) == "[1, 2]"
    assert format_value([1, 2], limit=5) == "[1, …"


def test_assignments_are_name_value_pairs() -> None:
    assert format_assignments({"a": 1, "s": "x y", "xs": [1, 2]}) == "a=1, s='x y', xs=[1, 2]"
    assert format_assignments({}) == "(no arguments)"


# ---------------------------------------------------------------------------
# render_audit (real engine reports)
# ---------------------------------------------------------------------------


def test_audit_title_names_version_functions_and_files(
    audit_report: AuditReport, audit_text: str
) -> None:
    assert_shows(
        audit_text,
        f"Custodes 0.1.0: {len(audit_report.functions)} functions audited in 3 files",
        "files: bank.py, broken.py, inc.smt2",
    )


def test_each_function_has_a_header_with_its_location_and_contract(
    audit_report: AuditReport, audit_text: str
) -> None:
    for fn in audit_report.functions:
        assert f"{fn.function}  {where(fn.location)}" in audit_text
        part = function_section(audit_report, audit_text, fn.function)
        for clause in fn.preconditions:
            assert_shows(part, f"requires {clause}")
        for clause in fn.postconditions:
            assert_shows(part, f"ensures {clause}")


def test_the_engine_one_table_lists_every_check(audit_report: AuditReport, audit_text: str) -> None:
    for fn in audit_report.functions:
        assert fn.vacuity is not None
        part = function_section(audit_report, audit_text, fn.function)
        assert "Engine 1 checks" in part
        for check in fn.vacuity.checks:
            row = f"{check.name} {check.status.value.upper()} {check.elapsed_ms:.1f}"
            if check.clause is not None:
                row += f" {check.clause}"
            assert_shows(part, row)


def test_a_halted_engine_one_run_says_so_and_skips_mutation(
    audit_report: AuditReport, audit_text: str
) -> None:
    never = function_audit(audit_report, "never")
    assert never.vacuity is not None
    assert never.vacuity.halted_early
    assert never.mutation is None
    part = function_section(audit_report, audit_text, "never")
    assert_shows(part, "Engine 1 stopped after a hard-gate finding", "Mutation analysis: not run")


def test_a_violated_implementation_shows_the_counterexample_and_failing_clause(
    audit_report: AuditReport, audit_text: str
) -> None:
    verification = function_audit(audit_report, "off_by_one").verification
    assert verification is not None
    assert verification.status is VerificationStatus.VIOLATED
    counterexample = verification.counterexample
    assert counterexample is not None
    assert verification.mode is not None
    part = function_section(audit_report, audit_text, "off_by_one")
    assert_shows(
        part,
        f"Implementation: VIOLATED ({verification.mode.value})",
        f"counterexample: {format_assignments(counterexample.inputs)} -> "
        f"{format_assignments(counterexample.outputs)}",
        *(f"failing clause: `{clause}`" for clause in verification.failing_clauses),
    )
    assert verification.failing_clauses == ["result == x + 1"]


def test_a_proven_and_a_not_applicable_verification_are_shown(
    audit_report: AuditReport, audit_text: str
) -> None:
    withdraw = function_audit(audit_report, "withdraw").verification
    assert withdraw is not None
    assert_shows(
        function_section(audit_report, audit_text, "withdraw"),
        f"Implementation: {withdraw.status.value.upper()}",
    )
    smt = audit_report.functions[-1]
    assert smt.verification is not None
    assert smt.verification.status is VerificationStatus.NOT_APPLICABLE
    assert_shows(function_section(audit_report, audit_text, smt.function), "NOT_APPLICABLE")


def test_the_mutation_summary_compares_mks_with_the_threshold(
    audit_report: AuditReport, audit_text: str
) -> None:
    mutation = function_audit(audit_report, "withdraw").mutation
    assert mutation is not None
    assert mutation.mks is not None
    assert mutation.mks < mutation.threshold
    part = function_section(audit_report, audit_text, "withdraw")
    assert_shows(
        part,
        f"Mutation analysis ({mutation.mode.value}): MKS {mutation.mks:.2f} "
        f"({mutation.killed}/{mutation.killed + mutation.survived}) is below the threshold "
        f"{mutation.threshold:.2f}",
        f"{mutation.total_candidates} candidates, {mutation.evaluated} evaluated: "
        f"{mutation.killed} killed, {mutation.survived} survived, {mutation.equivalent} "
        f"equivalent, {mutation.undecided} undecided, {mutation.unknown} unknown",
    )


def test_at_most_five_survivors_are_listed_with_diff_and_witness(
    audit_report: AuditReport, audit_text: str
) -> None:
    mutation = function_audit(audit_report, "withdraw").mutation
    assert mutation is not None
    survivors = [m for m in mutation.mutants if m.status is MutantStatus.SURVIVED]
    assert len(survivors) > MAX_LISTED_MUTANTS
    part = function_section(audit_report, audit_text, "withdraw")
    assert_shows(
        part,
        f"Surviving mutants ({MAX_LISTED_MUTANTS} of {len(survivors)})",
        f"... and {len(survivors) - MAX_LISTED_MUTANTS} more",
    )
    for mutant in survivors[:MAX_LISTED_MUTANTS]:
        assert mutant.witness is not None
        assert_shows(
            part,
            f"{mutant.mutant_id} [{mutant.operator.value}, {mutant.mode.value}] "
            f"{mutant.description}",
            f"witness: {format_assignments(mutant.witness.inputs)} -> "
            f"{format_assignments(mutant.witness.outputs)}",
        )
        for line in mutant.diff.splitlines():
            assert line.rstrip() in part
    for mutant in survivors[MAX_LISTED_MUTANTS:]:
        assert f"{mutant.mutant_id} [" not in part
    killed = [m for m in mutation.mutants if m.status is MutantStatus.KILLED]
    assert killed
    for mutant in killed:
        assert f"{mutant.mutant_id} [" not in part


def test_dynamic_runs_show_their_mode_reason_and_samples(
    audit_report: AuditReport, audit_text: str
) -> None:
    triangle = function_audit(audit_report, "triangle")
    mutation, verification = triangle.mutation, triangle.verification
    assert mutation is not None
    assert verification is not None
    assert mutation.mode is AnalysisMode.DYNAMIC
    assert verification.mode is AnalysisMode.DYNAMIC
    assert mutation.fallback_reason
    assert verification.fallback_reason
    part = function_section(audit_report, audit_text, "triangle")
    assert_shows(
        part,
        f"Implementation: {verification.status.value.upper()} (dynamic)",
        f"dynamic because: {verification.fallback_reason}",
        f"samples: {verification.samples_tested} tested, {verification.samples_not_run} not run, "
        f"{verification.samples_inconclusive} inconclusive",
        "Mutation analysis (dynamic):",
        f"dynamic because: {mutation.fallback_reason}",
        f"samples: {mutation.samples}",
    )


def test_findings_are_grouped_by_severity_with_clause_location_and_witness(
    audit_report: AuditReport, audit_text: str
) -> None:
    findings = [f for fn in audit_report.functions for f in fn.findings]
    # Spec audits use three severities (HIGH is for `custodes audit-tests` only).
    assert {f.severity for f in findings} == set(SPEC_AUDIT_SEVERITIES)
    part = section(audit_text, "Findings (", "File-level errors")
    counts = {s: sum(1 for f in findings if f.severity is s) for s in SPEC_AUDIT_SEVERITIES}
    assert_shows(
        part,
        f"Findings ({counts[Severity.CRITICAL]} critical, {counts[Severity.WARNING]} warning, "
        f"{counts[Severity.INFO]} info)",
    )
    headers = [f"CRITICAL ({counts[Severity.CRITICAL]})", f"WARNING ({counts[Severity.WARNING]})"]
    headers.append(f"INFO ({counts[Severity.INFO]})")
    positions = [part.index(header) for header in headers]
    assert positions == sorted(positions)
    for finding in findings:
        group = section(
            part,
            headers[SPEC_AUDIT_SEVERITIES.index(finding.severity)],
            headers[SPEC_AUDIT_SEVERITIES.index(finding.severity) + 1]
            if finding.severity is not Severity.INFO
            else None,
        )
        expected = [
            f"{finding.severity.value.upper()} {finding.kind.value} in `{finding.function}`",
            finding.message,
        ]
        if finding.clause is not None:
            expected.append(f"clause: `{finding.clause}`")
        if finding.location is not None:
            expected.append(f"location: {where(finding.location)}")
        if finding.witness is not None:
            pairs = format_assignments(finding.witness.inputs)
            if finding.witness.outputs:
                pairs += f" -> {format_assignments(finding.witness.outputs)}"
            expected.append(f"witness: {pairs}")
        assert_shows(group, *expected)
    kinds = {f.kind for f in findings}
    assert {
        FindingKind.IMPL_VIOLATION,
        FindingKind.VACUOUS_PRECONDITION,
        FindingKind.WEAK_SPEC,
        FindingKind.STRING_ABSTRACTION,
    } <= kinds


def test_file_level_errors_are_listed(audit_report: AuditReport, audit_text: str) -> None:
    [error] = audit_report.errors
    part = section(audit_text, "File-level errors (1)", "Verdict:")
    assert_shows(
        part,
        f"CRITICAL UNSUPPORTED_SPEC in `{error.function}`",
        error.message,
        f"location: {where(error.location)}",
    )


def test_the_verdict_line_is_followed_by_every_failure_reason(
    audit_report: AuditReport, audit_text: str
) -> None:
    reasons = audit_report.failure_reasons
    assert not audit_report.passed
    assert len(reasons) >= 4
    part = section(audit_text, "Verdict: FAILED")
    for reason in reasons:
        assert_shows(part, f"- {reason}")
    assert "PASSED" not in audit_text


def test_a_passing_audit_ends_with_passed(passing_report: AuditReport) -> None:
    assert passing_report.passed
    text = rendered(lambda console: render_audit(passing_report, console))
    assert text.rstrip().endswith("Verdict: PASSED")
    assert "FAILED" not in text
    [fn] = passing_report.functions
    assert fn.mutation is not None
    assert_shows(text, f"inc  {where(fn.location)}", "meets the threshold")


def test_elapsed_times_appear_only_in_the_check_table(audit_report: AuditReport) -> None:
    """Changing every ``elapsed_ms`` changes only Engine 1 table lines (rows, header, rule)."""

    def retimed(fn: FunctionAudit) -> FunctionAudit:
        if fn.vacuity is None:
            return fn
        checks = [
            c.model_copy(update={"elapsed_ms": c.elapsed_ms + 12345.5}) for c in fn.vacuity.checks
        ]
        return fn.model_copy(update={"vacuity": fn.vacuity.model_copy(update={"checks": checks})})

    slower = audit_report.model_copy(
        update={"functions": [retimed(fn) for fn in audit_report.functions]}
    )
    before = rendered(lambda console: render_audit(audit_report, console)).splitlines()
    after = rendered(lambda console: render_audit(slower, console)).splitlines()
    assert len(before) == len(after)
    names = {c.name for fn in audit_report.functions if fn.vacuity for c in fn.vacuity.checks}
    rows = sum(len(fn.vacuity.checks) for fn in audit_report.functions if fn.vacuity)
    changed_rows = 0
    for old, new in zip(before, after, strict=True):
        if old == new:
            continue
        first = old.split()[0]
        if first in names:
            assert new.split()[0] == first
            changed_rows += 1
        else:
            assert first == "check" or set(old.strip()) == {"─"}, f"{old!r} changed"
    assert changed_rows == rows


def test_an_empty_report_renders_and_passes() -> None:
    report = AuditReport(version="0.1.0")
    text = rendered(lambda console: render_audit(report, console))
    assert_shows(
        text,
        "Custodes 0.1.0: 0 functions audited in 0 files",
        "No function with a specification was found.",
        "Findings: none",
        "Verdict: PASSED",
    )


def test_a_report_with_only_errors_fails() -> None:
    error = load_error()
    report = AuditReport(version="0.1.0", files=["broken.py"], errors=[error])
    text = rendered(lambda console: render_audit(report, console))
    assert_shows(
        text,
        "1 file",
        "Findings: none",
        "File-level errors (1)",
        error.message,
        "Verdict: FAILED",
        f"- {report.failure_reasons[0]}",
    )


def test_a_function_without_engine_reports_renders() -> None:
    report = AuditReport(version="0.1.0", functions=[FunctionAudit(function="bare")])
    text = rendered(lambda console: render_audit(report, console))
    assert_shows(
        text,
        "Engine 1 checks: not run",
        "Implementation: not checked",
        "Mutation analysis: not run",
        "Verdict: PASSED",
    )


def _unknown_mutant(index: int, reason: str) -> MutantResult:
    return MutantResult(
        mutant_id=f"M{index:03}",
        operator=MutationOperator.CONSTANT,
        description=f"line {index}: `1` -> `2`",
        line=index,
        original="1",
        mutated="2",
        diff=f"--- original\n+++ mutant\n@@ -1 +1 @@\n-    return {index}\n+    return {index + 1}",
        status=MutantStatus.UNKNOWN,
        mode=AnalysisMode.DYNAMIC,
        reason=reason,
    )


def test_unknown_mutants_and_the_lower_bound_are_shown() -> None:
    mutation = MutationReport(
        function="f",
        mode=AnalysisMode.DYNAMIC,
        fallback_reason="the function has a loop",
        total_candidates=12,
        evaluated=10,
        killed=8,
        unknown=2,
        samples=30,
        mks=1.0,
        mutants=[_unknown_mutant(i, f"no comparable sample ({i})") for i in (1, 2)],
    )
    report = AuditReport(
        version="0.1.0", functions=[FunctionAudit(function="f", mutation=mutation)]
    )
    text = rendered(lambda console: render_audit(report, console))
    assert_shows(
        text,
        "Mutation analysis (dynamic): MKS 1.00 (8/8) meets the threshold 0.85",
        "12 candidates, 10 evaluated: 8 killed, 0 survived, 0 equivalent, 0 undecided, 2 unknown",
        "lower bound: 0.80 if the 2 unknown mutants survive",
        "dynamic because: the function has a loop",
        "samples: 30",
        "Unknown mutants (2)",
        "M001 [constant, dynamic] line 1: `1` -> `2`",
        "reason: no comparable sample (1)",
        "reason: no comparable sample (2)",
        "Verdict: FAILED",
        *(f"- {reason}" for reason in report.failure_reasons),
    )


def test_an_undefined_mks_is_shown_as_undefined() -> None:
    mutation = MutationReport(function="f", mode=AnalysisMode.SYMBOLIC, equivalent=3)
    report = AuditReport(
        version="0.1.0", functions=[FunctionAudit(function="f", mutation=mutation)]
    )
    text = rendered(lambda console: render_audit(report, console))
    assert_shows(text, "MKS undefined (no behaviourally distinct mutant)")


@pytest.mark.parametrize(
    ("killed", "survived", "threshold", "expected"),
    [
        (11, 2, 0.85, "MKS 0.846 (11/13) is below the threshold 0.85"),
        (3, 3, 0.504, "MKS 0.50 (3/6) is below the threshold 0.504"),
        (17, 3, 0.85, "MKS 0.85 (17/20) meets the threshold 0.85"),
    ],
)
def test_the_mks_headline_never_shows_a_score_below_the_threshold_as_equal_to_it(
    killed: int, survived: int, threshold: float, expected: str
) -> None:
    """Both numbers used to be rounded to two decimals: "MKS 0.85 ... is below the threshold 0.85"."""
    mutation = MutationReport(
        function="f",
        mode=AnalysisMode.SYMBOLIC,
        killed=killed,
        survived=survived,
        mks=killed / (killed + survived),
        threshold=threshold,
    )
    report = AuditReport(
        version="0.1.0",
        functions=[FunctionAudit(function="f", mutation=mutation)],
        min_mks=threshold,
    )
    text = rendered(lambda console: render_audit(report, console))
    assert_shows(text, f"Mutation analysis (symbolic): {expected}")


@pytest.mark.parametrize(
    ("status", "advised"),
    [(VerificationStatus.VIOLATED, True), (VerificationStatus.VERIFIED_PROVEN, False)],
)
def test_survivors_of_a_violated_implementation_say_to_fix_it_first(
    status: VerificationStatus, advised: bool
) -> None:
    survivor = MutantResult(
        mutant_id="M001",
        operator=MutationOperator.RETURN,
        description="line 3: `return x + 1` -> `return 0`",
        original="return x + 1",
        mutated="return 0",
        diff="",
        status=MutantStatus.SURVIVED,
        mode=AnalysisMode.SYMBOLIC,
        witness=Witness(inputs={"x": 1}, outputs={"reference": 2, "mutant": 0}),
    )
    mutation = MutationReport(
        function="f",
        mode=AnalysisMode.SYMBOLIC,
        killed=3,
        survived=1,
        mks=0.75,
        mutants=[survivor],
    )
    verification = VerificationReport(function="f", status=status)
    report = AuditReport(
        version="0.1.0",
        functions=[FunctionAudit(function="f", verification=verification, mutation=mutation)],
    )
    text = rendered(lambda console: render_audit(report, console))
    flat = " ".join(text.split())
    assert (SURVIVORS_OF_A_VIOLATED_IMPLEMENTATION in flat) is advised
    if advised:
        assert flat.index("Surviving mutants (1)") < flat.index("fix the implementation first")


def test_the_mks_lower_bound_agrees_in_number_with_the_unknown_mutants() -> None:
    one = MutationReport(
        function="f", mode=AnalysisMode.SYMBOLIC, killed=4, unknown=1, mks=1.0, threshold=0.85
    )
    two = one.model_copy(update={"unknown": 2})
    for mutation, tail in (
        (one, "if the unknown mutant survives"),
        (two, "if the 2 unknown mutants survive"),
    ):
        report = AuditReport(
            version="0.1.0", functions=[FunctionAudit(function="f", mutation=mutation)]
        )
        text = rendered(lambda console, report=report: render_audit(report, console))
        lowest = mutation.mks_lower_bound
        assert lowest is not None
        assert_shows(text, f"lower bound: {lowest:.2f} {tail}")


def test_a_proof_shows_whether_running_the_implementation_cross_checked_it() -> None:
    checked = VerificationReport(
        function="f",
        status=VerificationStatus.VERIFIED_PROVEN,
        mode=AnalysisMode.SYMBOLIC,
        cross_check_samples=50,
    )
    unchecked = VerificationReport(
        function="f",
        status=VerificationStatus.VERIFIED_PROVEN,
        mode=AnalysisMode.SYMBOLIC,
        findings=[
            Finding(
                kind=FindingKind.PROOF_UNCHECKED,
                severity=Severity.INFO,
                function="f",
                message="Z3's proof could not be cross-checked",
            )
        ],
    )
    texts = [
        rendered(
            lambda console, v=v: render_audit(
                AuditReport(
                    version="0.1.0", functions=[FunctionAudit(function="f", verification=v)]
                ),
                console,
            )
        )
        for v in (checked, unchecked)
    ]
    assert_shows(
        texts[0],
        "Implementation: VERIFIED_PROVEN (symbolic)",
        "cross-checked: running it on 50 sampled valid inputs agrees with the proof",
    )
    assert_shows(
        texts[1], "cross-checked: no, the implementation could not be run (see PROOF_UNCHECKED)"
    )


def test_dynamic_verification_shows_sample_counts() -> None:
    verification = VerificationReport(
        function="f",
        status=VerificationStatus.VERIFIED_BOUNDED,
        mode=AnalysisMode.DYNAMIC,
        fallback_reason="the function calls an unsupported builtin",
        samples_tested=180,
        samples_not_run=15,
        samples_inconclusive=5,
    )
    report = AuditReport(
        version="0.1.0", functions=[FunctionAudit(function="f", verification=verification)]
    )
    text = rendered(lambda console: render_audit(report, console))
    assert_shows(
        text,
        "Implementation: VERIFIED_BOUNDED (dynamic)",
        "dynamic because: the function calls an unsupported builtin",
        "samples: 180 tested, 15 not run, 5 inconclusive",
    )


def _hostile_report() -> AuditReport:
    """Huge, unicode and markup-like values everywhere a value or text is shown."""
    huge = Witness(
        inputs={"xs": list(range(100_000)), "s": "q" * 100_000, "u": UNICODE_TEXT},
        outputs={"result": [[i] * 3 for i in range(10_000)], "markup": MARKUP_TEXT},
        note="n" * 50_000,
        replayed=True,
        replay_matches=False,
    )
    finding = Finding(
        kind=FindingKind.IMPL_VIOLATION,
        severity=Severity.CRITICAL,
        function="ünïcödé_fn",
        message=f"{MARKUP_TEXT} {UNICODE_TEXT} " + "m" * 50_000,
        clause=f"result == '{UNICODE_TEXT}' and {MARKUP_TEXT}",
        location=SourceLocation(path="dïr/ünï.py", line=3),
        witness=huge,
        solver_status=SolverStatus.UNKNOWN,
    )
    survivor = MutantResult(
        mutant_id="M001",
        operator=MutationOperator.RETURN,
        description=f"line 3: `return s` -> `return '{UNICODE_TEXT}'`",
        original="return s",
        mutated=f"return '{UNICODE_TEXT}'",
        diff=f"--- original\n+++ mutant\n@@ -1 +1 @@\n-    return s\n+    return '{UNICODE_TEXT}'",
        status=MutantStatus.SURVIVED,
        mode=AnalysisMode.SYMBOLIC,
        witness=huge,
    )
    function = FunctionAudit(
        function="ünïcödé_fn",
        location=SourceLocation(path="dïr/ünï.py", line=3),
        preconditions=[f"len(s) > 0 and {MARKUP_TEXT}"],
        postconditions=[f"result == '{UNICODE_TEXT}'"],
        vacuity=VacuityReport(
            function="ünïcödé_fn",
            checks=[
                CheckOutcome(
                    name="redundant_precondition[0]",
                    status=SolverStatus.UNKNOWN,
                    elapsed_ms=5000.0,
                    clause="c" * 1000,
                )
            ],
        ),
        verification=VerificationReport(
            function="ünïcödé_fn",
            status=VerificationStatus.VIOLATED,
            mode=AnalysisMode.SYMBOLIC,
            counterexample=huge,
            failing_clauses=[f"result == '{UNICODE_TEXT}'"],
            findings=[finding],
        ),
        mutation=MutationReport(
            function="ünïcödé_fn",
            mode=AnalysisMode.SYMBOLIC,
            killed=0,
            survived=1,
            mks=0.0,
            mutants=[survivor],
        ),
        findings=[finding],
    )
    return AuditReport(
        version="0.1.0", files=["dïr/ünï.py"], functions=[function], errors=[finding]
    )


def test_huge_unicode_and_markup_like_values_render_literally_and_bounded() -> None:
    report = _hostile_report()
    text = rendered(lambda console: render_audit(report, console))
    assert len(text) < 60_000
    assert ELLIPSIS in text
    assert_shows(
        text,
        f"u={UNICODE_TEXT!r}",
        f"markup={MARKUP_TEXT!r}",
        f"xs={format_value(list(range(100_000)))}",
        f"s={format_value('q' * 100_000)}",
        "ünïcödé_fn  dïr/ünï.py:3",
        f"requires len(s) > 0 and {MARKUP_TEXT}",
        "concrete replay disagrees with the solver's model",
        "solver: UNKNOWN (not a pass)",
        f"+    return '{UNICODE_TEXT}'",
    )
    assert MARKUP_TEXT in text
    assert ":smile:" in text
    squeezed = "".join(text.split())
    assert "m" * MAX_TEXT_CHARS not in squeezed
    assert "m" * (MAX_TEXT_CHARS - 100) in squeezed
    assert "n" * MAX_TEXT_CHARS not in squeezed


def test_rendering_writes_only_to_the_given_console(
    audit_report: AuditReport, capsys: pytest.CaptureFixture[str]
) -> None:
    console = make_console()
    render_audit(audit_report, console)
    render_audit(_hostile_report(), console)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert console.export_text()


# ---------------------------------------------------------------------------
# Colour and determinism
# ---------------------------------------------------------------------------

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_COLOUR = re.compile(r"\x1b\[(?:[0-9]+;)*(?:3[0-9]|4[0-9]|9[0-7]|10[0-7])(?:;[0-9]+)*m")
"""An SGR sequence that sets a foreground or background colour."""


def _styled(render: Callable[[Console], None], *, color: bool) -> str:
    console = make_console(color=color)
    render(console)
    return console.export_text(styles=True)


def _colour_cases(
    audit_report: AuditReport, passing_report: AuditReport
) -> Iterator[Callable[[Console], None]]:
    yield lambda console: render_audit(audit_report, console)
    yield lambda console: render_audit(passing_report, console)
    yield lambda console: render_audit(_hostile_report(), console)
    yield lambda console: render_equivalence(check_equivalence(EXACT, NARROW, CONFIG), console)
    yield lambda console: render_disambiguation(_disambiguation_report(), console)
    yield lambda console: render_suite(_failing_suite(), console)


def test_colour_on_and_off_say_the_same(
    audit_report: AuditReport, passing_report: AuditReport
) -> None:
    for render in _colour_cases(audit_report, passing_report):
        plain = rendered(render)
        coloured_console = make_console(color=True)
        render(coloured_console)
        styled = coloured_console.export_text(styles=True)
        assert _ANSI.search(styled)
        assert _ANSI.sub("", styled) == plain
        terminal = Console(
            file=io.StringIO(), force_terminal=True, no_color=True, width=120, highlight=False
        )
        render(terminal)
        written = terminal.file.getvalue()  # type: ignore[attr-defined]
        assert not _COLOUR.search(written)
        assert _ANSI.sub("", written) == plain


def test_severities_are_coloured(audit_report: AuditReport) -> None:
    styled = _styled(lambda console: render_audit(audit_report, console), color=True)
    assert re.search(r"\x1b\[1;31mCRITICAL", styled)
    assert re.search(r"\x1b\[33mWARNING", styled)
    assert re.search(r"\x1b\[34mINFO", styled)
    assert re.search(r"\x1b\[1;31mFAILED", styled)


@pytest.mark.parametrize("width", [30, 80, 250])
def test_any_console_width_works(
    audit_report: AuditReport, passing_report: AuditReport, width: int
) -> None:
    for render in _colour_cases(audit_report, passing_report):
        console = Console(file=io.StringIO(), no_color=True, width=width, record=True)
        render(console)
        text = console.export_text()
        assert "Verdict:" in text or "Clusters" in text
        assert max(len(line) for line in text.splitlines()) <= width


def test_output_is_deterministic(audit_report: AuditReport, passing_report: AuditReport) -> None:
    for render in _colour_cases(audit_report, passing_report):
        assert rendered(render) == rendered(render)
        assert _styled(render, color=True) == _styled(render, color=True)
    console = make_console()
    render_audit(audit_report, console)
    render_audit(audit_report, console)
    text = console.export_text()
    half = len(text) // 2
    assert text[:half] == text[half:]


# ---------------------------------------------------------------------------
# render_equivalence
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def precondition_diff() -> EquivalenceReport:
    return check_equivalence(EXACT, NARROW, CONFIG)


@pytest.fixture(scope="module")
def postcondition_diff() -> EquivalenceReport:
    return check_equivalence(EXACT, WEAK, CONFIG)


def test_a_precondition_disagreement_shows_accepts_and_rejects(
    precondition_diff: EquivalenceReport,
) -> None:
    report = precondition_diff
    assert report.status is EquivalenceStatus.INEQUIVALENT
    disagreement = report.precondition_disagreement
    assert disagreement is not None
    text = rendered(lambda console: render_equivalence(report, console))
    assert_shows(
        text,
        "Spec diff: spec A `withdraw` vs spec B `withdraw`",
        "Verdict: INEQUIVALENT",
        "precondition SAT disagreement found",
        f"postcondition {report.postcondition_status.value.upper()}",
        "Precondition disagreement",
        f"input: {format_assignments(disagreement.inputs)}",
        f"spec A (`withdraw`): {disagreement.spec_a_verdict.value}",
        f"spec B (`withdraw`): {disagreement.spec_b_verdict.value}",
    )
    assert {disagreement.spec_a_verdict, disagreement.spec_b_verdict} == {
        Verdict.ACCEPTS,
        Verdict.REJECTS,
    }
    for finding in report.findings:
        assert_shows(text, finding.kind.value, finding.message)


def test_a_postcondition_disagreement_shows_allows_and_forbids(
    postcondition_diff: EquivalenceReport,
) -> None:
    report = postcondition_diff
    disagreement = report.postcondition_disagreement
    assert disagreement is not None
    text = rendered(lambda console: render_equivalence(report, console))
    assert_shows(
        text,
        "Verdict: INEQUIVALENT",
        "postcondition SAT disagreement found",
        "Postcondition disagreement",
        f"input: {format_assignments(disagreement.inputs)}",
        f"output: result={format_value(disagreement.candidate_output)}",
        f"spec A (`withdraw`): {disagreement.spec_a_verdict.value}",
        f"spec B (`withdraw`): {disagreement.spec_b_verdict.value}",
    )
    assert {disagreement.spec_a_verdict, disagreement.spec_b_verdict} == {
        Verdict.ALLOWS,
        Verdict.FORBIDS,
    }
    assert "Precondition disagreement" not in text


def test_equivalent_specs() -> None:
    report = check_equivalence(EXACT, EXACT, CONFIG)
    assert report.status is EquivalenceStatus.EQUIVALENT
    text = rendered(lambda console: render_equivalence(report, console))
    assert_shows(
        text,
        "Verdict: EQUIVALENT",
        "precondition UNSAT no disagreement",
        "postcondition UNSAT no disagreement",
        "Findings: none",
    )
    assert "disagreement found" not in text


def test_an_undecided_diff_is_not_a_pass() -> None:
    report = EquivalenceReport(
        spec_a="f",
        spec_b="g",
        status=EquivalenceStatus.UNKNOWN,
        precondition_status=SolverStatus.UNSAT,
        postcondition_status=SolverStatus.UNKNOWN,
        findings=[
            Finding(
                kind=FindingKind.SOLVER_UNKNOWN,
                severity=Severity.WARNING,
                function="f vs g",
                message="Z3 could not decide the postcondition query (timeout).",
                solver_status=SolverStatus.UNKNOWN,
            )
        ],
    )
    text = rendered(lambda console: render_equivalence(report, console))
    assert_shows(
        text,
        "spec A `f` vs spec B `g`",
        "Verdict: UNKNOWN (the solver could not decide equivalence; this is not a pass)",
        "postcondition UNKNOWN undecided (not a pass)",
        "WARNING SOLVER_UNKNOWN in `f vs g`",
        "solver: UNKNOWN (not a pass)",
    )


# ---------------------------------------------------------------------------
# render_disambiguation
# ---------------------------------------------------------------------------

_CANDIDATES = [
    CandidateSpec(
        index=0, requires=WITHDRAW_PRE, ensures=["result == balance - amount"], valid=True
    ),
    CandidateSpec(
        index=1,
        requires=["amount > 0", "amount < 0"],
        ensures=["result == 0"],
        valid=False,
        rejection_reason="VACUOUS_PRECONDITION",
    ),
    CandidateSpec(
        index=2,
        requires=[*WITHDRAW_PRE, "amount <= balance"],
        ensures=["result == balance - amount"],
        valid=True,
    ),
    CandidateSpec(index=3, requires=WITHDRAW_PRE, ensures=["result >= 0"], valid=True),
    CandidateSpec(
        index=4, requires=WITHDRAW_PRE, ensures=["result == balance - amount"], valid=True
    ),
    CandidateSpec(
        index=5,
        requires=["balance >= "],
        valid=False,
        rejection_reason="SPEC_PARSE_ERROR: invalid syntax in `balance >= `",
    ),
]


@functools.cache
def _candidate_clustering() -> ClusteringReport:
    """Real Engine 3 clustering of the valid candidates, indexed by candidate (as ``api`` does)."""
    valid = [c for c in _CANDIDATES if c.valid]
    positional = cluster_specs([spec_of(c.requires, c.ensures) for c in valid], CONFIG)
    index = [c.index for c in valid]
    return positional.model_copy(
        update={
            "clusters": [[index[m] for m in cluster] for cluster in positional.clusters],
            "unknown_pairs": [(index[a], index[b]) for a, b in positional.unknown_pairs],
        }
    )


def _disambiguation_report() -> DisambiguationReport:
    return DisambiguationReport(
        requirement="Withdraw a positive amount from a non-negative balance.",
        signature="def withdraw(balance: int, amount: int) -> int",
        model="claude-sonnet-4-5",
        candidates=_CANDIDATES,
        clustering=_candidate_clustering(),
    )


def test_disambiguation_shows_candidates_clusters_and_questions() -> None:
    report = _disambiguation_report()
    clustering = report.clustering
    assert clustering is not None
    assert len(clustering.clusters) == 3
    assert clustering.questions
    text = rendered(lambda console: render_disambiguation(report, console))
    assert_shows(
        text,
        f"requirement: {report.requirement}",
        f"signature: {report.signature}",
        "model: claude-sonnet-4-5",
        "Candidates (6 generated: 4 valid, 2 invalid)",
        "#0 valid",
        "#1 invalid: VACUOUS_PRECONDITION",
        "#5 invalid: SPEC_PARSE_ERROR: invalid syntax in `balance >= `",
        "requires amount < 0",
        "ensures result >= 0",
        f"Clusters (3) agreement rate {clustering.agreement_rate:.1%} "
        "(largest cluster: 2 of 4 valid candidates)",
        "cluster 0: candidates #0, #4",
        "cluster 1: candidates #2",
        "cluster 2: candidates #3",
        f"Questions ({len(clustering.questions)})",
    )
    for number, question in enumerate(clustering.questions, start=1):
        assert_shows(
            text,
            f"{number}. {question.prompt}",
            f"cluster {question.cluster_a} {question.spec_a_verdict.value}, "
            f"cluster {question.cluster_b} {question.spec_b_verdict.value}",
        )


def test_disambiguation_without_valid_candidates() -> None:
    report = DisambiguationReport(
        requirement="r", signature="def f(x: int) -> int", model="m", candidates=_CANDIDATES[1:2]
    )
    text = rendered(lambda console: render_disambiguation(report, console))
    assert_shows(
        text, "Candidates (1 generated: 0 valid, 1 invalid)", "Clusters: none (no valid candidate)"
    )
    empty = DisambiguationReport(requirement="", signature="", model="m")
    text = rendered(lambda console: render_disambiguation(empty, console))
    assert_shows(text, "Candidates (0 generated: 0 valid, 0 invalid)", "Clusters: none")


def test_disambiguation_lists_undecided_pairs_and_no_questions() -> None:
    clustering = ClusteringReport(clusters=[[0], [2]], agreement_rate=0.5, unknown_pairs=[(0, 2)])
    report = DisambiguationReport(
        requirement="r",
        signature="def withdraw(balance: int, amount: int) -> int",
        model="m",
        candidates=[_CANDIDATES[0], _CANDIDATES[1], _CANDIDATES[2]],
        clustering=clustering,
    )
    text = rendered(lambda console: render_disambiguation(report, console))
    assert_shows(
        text,
        "agreement rate 50.0% (largest cluster: 1 of 2 valid candidates)",
        "undecided pairs (counted as different): #0 vs #2",
        "Questions: none",
    )


def test_a_question_prompt_with_unicode_and_markup_is_literal() -> None:
    question = DisambiguationQuestion(
        kind="postcondition_conflict",
        inputs={"s": UNICODE_TEXT},
        candidate_output=MARKUP_TEXT,
        spec_a_verdict=Verdict.ALLOWS,
        spec_b_verdict=Verdict.FORBIDS,
        prompt=f"When s={UNICODE_TEXT!r}, should result={MARKUP_TEXT!r} be allowed?",
        cluster_a=0,
        cluster_b=1,
    )
    report = DisambiguationReport(
        requirement=MARKUP_TEXT,
        signature="def f(s: str) -> str",
        model="m",
        candidates=[
            CandidateSpec(index=0, ensures=["result == s"], valid=True),
            CandidateSpec(index=1, ensures=["len(result) == 0"], valid=True),
        ],
        clustering=ClusteringReport(clusters=[[0], [1]], agreement_rate=0.5, questions=[question]),
    )
    text = rendered(lambda console: render_disambiguation(report, console))
    assert_shows(text, f"1. {question.prompt}", f"requirement: {MARKUP_TEXT}")


# ---------------------------------------------------------------------------
# render_suite
# ---------------------------------------------------------------------------

_PRE = ["balance >= 0", "amount > 0", "amount <= balance"]
_TASK = BenchTask.model_validate(
    {
        "task_id": "fintech-withdraw",
        "domain": "fintech",
        "requirement_nl": "Withdraw a positive amount from a non-negative balance it does not exceed.",
        "signature": {
            "name": "withdraw",
            "params": [{"name": "balance", "type": "int"}, {"name": "amount", "type": "int"}],
            "return_type": "int",
        },
        "reference_impl": "def withdraw(balance: int, amount: int) -> int:\n    return balance - amount\n",
        "gold_spec": {"requires": _PRE, "ensures": ["result == balance - amount"]},
        "traps": [
            {
                "trap_id": "contradictory-limit",
                "kind": "vacuous",
                "description": "The amount must both exceed and not exceed the balance.",
                "spec": {
                    "requires": ["amount > balance", "amount <= balance"],
                    "ensures": ["result == balance - amount"],
                },
            },
            {
                "trap_id": "non-negative-only",
                "kind": "weak",
                "description": "Only says the new balance is not negative.",
                "spec": {"requires": _PRE, "ensures": ["result >= 0"]},
            },
            {
                "trap_id": "off-by-one",
                "kind": "inequivalent",
                "description": "One cent too much.",
                "spec": {"requires": _PRE, "ensures": ["result == balance - amount + 1"]},
            },
        ],
    }
)


@pytest.fixture(scope="module")
def suite_report() -> SuiteReport:
    """One inline task, gold and traps, scored by the real benchmark runner."""
    return run_tasks([_TASK], evaluate_traps=True, config=CONFIG, suite="inline")


def test_a_passing_suite(suite_report: SuiteReport) -> None:
    assert suite_report.passed
    [task] = suite_report.tasks
    assert task.gold is not None
    text = rendered(lambda console: render_suite(suite_report, console))
    assert_shows(
        text,
        "Benchmark suite `inline`: 1 task, traps evaluated",
        f"fintech-withdraw fintech {task.gold.total_reward:.4f}",
        "Mean gold reward per domain",
        f"fintech {suite_report.domain_mean_reward['fintech']:.4f}",
        "Gold pass rate: 100.0% (1/1 gold specs scored 1.0)",
        "Trap catch rate: 100.0% (3/3 traps caught)",
        f"Wall time: {suite_report.wall_time_s:.1f} s",
    )
    width = max(len(trap.kind.value) for trap in task.traps)
    for trap in task.traps:
        assert trap.caught
        assert_shows(
            text,
            f"caught {trap.kind.value:<{width}} {trap.reward.total_reward:.4f} {trap.trap_id}",
        )
    assert text.rstrip().endswith("Verdict: PASS")
    assert "MISSED" not in text


def _reward(total: float, gate_failure: str | None = None) -> RewardBreakdown:
    return RewardBreakdown(
        validity_gate_passed=gate_failure is None, gate_failure=gate_failure, total_reward=total
    )


def _failing_suite() -> SuiteReport:
    good = TaskResult(
        task_id="algorithms-01-binary-search",
        domain=Domain.ALGORITHMS,
        gold=_reward(1.0),
        traps=[
            TrapResult(
                trap_id="or-joined-cases",
                kind=TrapKind.VACUOUS,
                reward=_reward(0.0, "VACUOUS_PRECONDITION"),
                caught=True,
            ),
            TrapResult(
                trap_id="found-index-only", kind=TrapKind.WEAK, reward=_reward(0.9), caught=False
            ),
        ],
        elapsed_s=12.5,
    )
    weak_gold = TaskResult(
        task_id="scheduling-04-resource-split",
        domain=Domain.SCHEDULING,
        gold=_reward(0.0, "UNDECIDED_GATE_CHECK: vacuous_precondition"),
        traps=[
            TrapResult(
                trap_id="excluded-inputs-only",
                kind=TrapKind.TAUTOLOGICAL,
                reward=_reward(0.35),
                caught=False,
            ),
        ],
    )
    broken = TaskResult(
        task_id="data_validation-05-retry-backoff",
        domain=Domain.DATA_VALIDATION,
        error=f"SpecParseError: no module-level function `backoff` {MARKUP_TEXT}",
    )
    return SuiteReport(
        suite="starter",
        evaluate_traps=True,
        tasks=[good, weak_gold, broken],
        domain_mean_reward={"algorithms": 1.0, "scheduling": 0.0, "data_validation": 0.0},
        gold_pass_rate=1 / 3,
        trap_catch_rate=1 / 3,
        traps_total=3,
        traps_caught=1,
        wall_time_s=1234.56,
    )


def test_a_failing_suite_marks_missed_traps_errors_and_reasons() -> None:
    report = _failing_suite()
    assert not report.passed
    text = rendered(lambda console: render_suite(report, console))
    assert_shows(
        text,
        "Benchmark suite `starter`: 3 tasks, traps evaluated",
        "algorithms-01-binary-search algorithms 1.0000 caught vacuous 0.0000 or-joined-cases",
        "MISSED weak 0.9000 found-index-only",
        "scheduling-04-resource-split scheduling 0.0000",
        "Gold specs below 1.0 (1)",
        "scheduling-04-resource-split: 0.0000 (gate failure: "
        "UNDECIDED_GATE_CHECK: vacuous_precondition)",
        "MISSED tautological 0.3500 excluded-inputs-only",
        "data_validation-05-retry-backoff data_validation error",
        "Task errors (1)",
        f"data_validation-05-retry-backoff: SpecParseError: no module-level function `backoff` {MARKUP_TEXT}",
        "algorithms 1.0000",
        "scheduling 0.0000",
        "Gold pass rate: 33.3% (1/3 gold specs scored 1.0)",
        "Trap catch rate: 33.3% (1/3 traps caught)",
        "Wall time: 1234.6 s",
        "Verdict: FAIL",
    )
    part = section(text, "Verdict: FAIL")
    assert len(report.failure_reasons) == 4
    for reason in report.failure_reasons:
        assert_shows(part, f"- {reason}")
    assert "12.5" not in text


def test_every_trap_of_the_bundled_suite_is_one_line_at_80_columns() -> None:
    """The traps were a table column 10 characters wide at 80 columns (non-TTY stdout):
    each trap was wrapped over four lines ("caught / vacuous / 0.0000 / approved…")."""
    tasks = load_suite("starter")
    report = SuiteReport(
        suite="starter",
        evaluate_traps=True,
        tasks=[
            TaskResult(
                task_id=task.task_id,
                domain=task.domain,
                gold=_reward(1.0),
                traps=[
                    TrapResult(
                        trap_id=trap.trap_id,
                        kind=trap.kind,
                        reward=_reward(0.5678),
                        caught=index % 2 == 0,
                    )
                    for index, trap in enumerate(task.traps)
                ],
            )
            for task in tasks
        ],
        gold_pass_rate=1.0,
    )
    text = plain_text(lambda console: render_suite(report, console), width=80)
    lines = text.splitlines()
    assert all(len(line.rstrip()) <= 80 for line in lines)
    kind_width = max(len(trap.kind.value) for task in tasks for trap in task.traps)
    for task in tasks:
        row = next(i for i, line in enumerate(lines) if line.startswith(f"{task.task_id} "))
        assert lines[row].split() == [task.task_id, task.domain.value, "1.0000"]
        for offset, trap in enumerate(task.traps, start=1):
            mark = "caught" if (offset - 1) % 2 == 0 else "MISSED"
            assert lines[row + offset].rstrip() == (
                f"    {mark} {trap.kind.value:<{kind_width}} 0.5678 {trap.trap_id}"
            )


def test_a_suite_without_traps_or_tasks() -> None:
    no_traps = SuiteReport(
        suite="starter",
        evaluate_traps=False,
        tasks=[TaskResult(task_id="t-1", domain=Domain.FINTECH, gold=_reward(1.0))],
        domain_mean_reward={"fintech": 1.0},
        gold_pass_rate=1.0,
    )
    text = rendered(lambda console: render_suite(no_traps, console))
    assert_shows(
        text,
        "1 task, traps not evaluated",
        "t-1 fintech 1.0000 -",
        "Trap catch rate: not evaluated",
        "Verdict: PASS",
    )
    empty = SuiteReport(suite="empty", evaluate_traps=True, gold_pass_rate=0.0)
    text = rendered(lambda console: render_suite(empty, console))
    assert_shows(
        text,
        "Benchmark suite `empty`: 0 tasks, traps evaluated",
        "No task was run.",
        "Gold pass rate: 0.0% (0/0 gold specs scored 1.0)",
        "Verdict: FAIL",
    )


# ---------------------------------------------------------------------------
# Regressions from the Phase 5 adversarial review
# ---------------------------------------------------------------------------

HUGE_TEXT = "<int with 5001 decimal digits>"


def test_an_integer_too_long_to_print_is_shown_in_bounded_form() -> None:
    """``repr`` of an int with more than 4300 digits raises ValueError; the renderer shows
    its size instead (review finding: a big return value crashed the terminal output)."""
    huge = 10**5000
    assert format_value(huge) == HUGE_TEXT
    assert format_value(-huge) == "-" + HUGE_TEXT
    assert format_value([1, huge]) == f"[1, {HUGE_TEXT}]"
    finding = Finding(
        kind=FindingKind.IMPL_VIOLATION,
        severity=Severity.CRITICAL,
        function="f",
        message="violated",
        witness=Witness(inputs={"x": 1}, outputs={"result": huge}),
    )
    report = AuditReport(
        version="0.1.0", functions=[FunctionAudit(function="f", findings=[finding])]
    )
    text = rendered(lambda console: render_audit(report, console))
    assert_shows(text, f"witness: x=1 -> result={HUGE_TEXT}")


def test_an_mks_without_evaluated_mutants_says_none_was_evaluated() -> None:
    """``max_mutants=0`` evaluates no candidate: that is not "no behaviourally distinct
    mutant" (review finding F4)."""
    mutation = MutationReport(function="f", mode=AnalysisMode.SYMBOLIC, total_candidates=8)
    report = AuditReport(
        version="0.1.0", functions=[FunctionAudit(function="f", mutation=mutation)]
    )
    text = rendered(lambda console: render_audit(report, console))
    assert_shows(text, "MKS undefined: none of the 8 candidate mutants was evaluated")
    assert "behaviourally distinct" not in text


def test_a_model_benchmark_lists_rewards_task_errors_and_means() -> None:
    report = ModelBenchReport(
        suite="s",
        model="m",
        samples=2,
        tasks=[
            ModelTaskResult(
                task_id="t-1",
                domain=Domain.FINTECH,
                candidates=[
                    CandidateResult(index=0, reward=_reward(1.0)),
                    CandidateResult(
                        index=1,
                        generation_error="refused",
                        reward=_reward(0.0, "GENERATION_ERROR"),
                    ),
                ],
                mean_reward=0.5,
            ),
            ModelTaskResult(
                task_id="t-2",
                domain=Domain.ALGORITHMS,
                mean_reward=0.0,
                error="LLMUnavailableError: [bold]down[/]",
            ),
        ],
        mean_reward=0.25,
        domain_mean_reward={"fintech": 0.5, "algorithms": 0.0},
        wall_time_s=1.0,
    )
    text = rendered(lambda console: render_model_bench(report, console))
    assert_shows(
        text,
        "Benchmark suite `s` with model `m`: 2 tasks, 2 candidates each",
        "t-1 fintech 0.5000 #0 1.0000",
        "#1 0.0000 (gate failure: GENERATION_ERROR)",
        "error: LLMUnavailableError: [bold]down[/]",
        "fintech 0.5000",
        "algorithms 0.0000",
        "Mean candidate reward: 0.2500",
        "Wall time: 1.0 s",
    )


# ---------------------------------------------------------------------------
# The CLI's streams (G13: all CLI output goes through this module)
# ---------------------------------------------------------------------------


def test_the_cli_module_writes_nothing_itself() -> None:
    """``cli.py`` calls no ``print``, ``typer.echo``/``click.echo``, ``Console`` or stream write."""
    import ast
    from pathlib import Path

    import custodes.cli

    tree = ast.parse(Path(custodes.cli.__file__).read_text(encoding="utf-8"))
    writers: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in {"print", "Console"}:
            writers.append(f"{func.id} (line {node.lineno})")
        if isinstance(func, ast.Attribute) and func.attr in {"echo", "secho", "write", "print"}:
            writers.append(f".{func.attr} (line {node.lineno})")
    assert writers == []  # (`path.write_text` of a report file is not a stream write)


def test_stream_helpers_write_where_the_cli_needs_them(capsys: pytest.CaptureFixture[str]) -> None:
    terminal_module.print_version("9.9")
    terminal_module.print_json({"a": [1, "\u00fc"], "b": None})
    terminal_module.print_error("broken [bold]x[/bold]")
    terminal_module.print_warning("careful")
    terminal_module.print_traceback("Traceback (most recent call last):\n  boom\n")
    out, err = capsys.readouterr()
    assert out == 'custodes 9.9\n{\n  "a": [\n    1,\n    "\u00fc"\n  ],\n  "b": null\n}\n'
    assert err.splitlines() == [
        "error: broken [bold]x[/bold]",  # never parsed as markup
        "warning: careful",
        "Traceback (most recent call last):",
        "  boom",
    ]
    assert terminal_module.json_text({"s": "\udc80"}) == '{\n  "s": "\\udc80"\n}'
    assert terminal_module.json_text({"s": "\u00fc"}, encoding="ascii") == '{\n  "s": "\\u00fc"\n}'


def test_plain_text_and_the_audit_summary_line() -> None:
    report = AuditReport(version="0.0", files=["a.py", "b.py"])
    text = terminal_module.plain_text(
        lambda console: terminal_module.render_audit_summary(
            report, console, document="SARIF", destination="out.sarif", nothing_loaded=False
        ),
        width=40,
    )
    assert text == (
        "Custodes 0.0: PASSED; 0 functions in 2 files; findings: 0 critical, 0 warning, "
        "0 info; SARIF report written to out.sarif\n"
    )
    failed = terminal_module.plain_text(
        lambda console: terminal_module.render_audit_summary(
            report, console, document="JSON", destination="r.json", nothing_loaded=True
        ),
        width=200,
    )
    assert failed.startswith("Custodes 0.0: FAILED (nothing could be loaded); ")


# ---------------------------------------------------------------------------
# BENCH-TERMINAL-ESCAPE-INJECTION: control characters from user input
# ---------------------------------------------------------------------------

_CONTROL_SAMPLES = "clear\x1b[2Jcsi\x9b2Jrlo\u202eend\x7f"
"""ESC, a C1 control (CSI), a bidi override and DEL: each could rewrite what a terminal shows."""

_RAW_CONTROLS = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]"
)


def test_control_characters_in_a_message_are_written_as_escapes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An error message that quotes user input (an invalid signature, a clause literal)
    reaches stderr with its control characters escaped, the way ``repr`` writes them."""
    terminal_module.print_error(f"invalid signature `def {_CONTROL_SAMPLES}(x: int)`")
    terminal_module.print_warning(_CONTROL_SAMPLES)
    terminal_module.print_traceback(f"Traceback\n  {_CONTROL_SAMPLES}\n")
    _, err = capsys.readouterr()
    assert not _RAW_CONTROLS.search(err), repr(err)
    escaped = "clear\\x1b[2Jcsi\\x9b2Jrlo\\u202eend\\x7f"
    assert err.splitlines() == [
        f"error: invalid signature `def {escaped}(x: int)`",
        f"warning: {escaped}",
        "Traceback",
        f"  {escaped}",
    ]


def test_reports_on_the_cli_consoles_escape_control_characters_but_keep_their_colours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Styles still become colour codes; only text that came from the input is escaped."""
    buffer = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buffer)
    monkeypatch.setenv("FORCE_COLOR", "1")  # colour codes as on a terminal
    monkeypatch.setenv("COLUMNS", "200")
    console = terminal_module.stdout_console()
    finding = Finding(
        kind=FindingKind.UNSUPPORTED_SPEC,
        severity=Severity.CRITICAL,
        function="f",
        message=f"invalid clause `result == '{_CONTROL_SAMPLES}'`",
    )
    report = AuditReport(version="0.0", files=["x.py"], errors=[finding])
    terminal_module.render_audit(report, console)
    styled = buffer.getvalue()
    assert "\\x1b[2J" in styled
    assert re.search(r"\x1b\[1;31mCRITICAL", styled)  # the console's own colour codes
    assert not _RAW_CONTROLS.search(re.sub(r"\x1b\[[0-9;]*m", "", styled)), repr(styled)
    plain = terminal_module.plain_text(lambda c: terminal_module.render_audit(report, c), width=200)
    assert "\\x1b[2Jcsi\\x9b2Jrlo\\u202eend\\x7f" in plain
    assert not _RAW_CONTROLS.search(plain)


def test_json_output_escapes_control_and_bidi_characters_without_changing_the_data() -> None:
    data = {"task_id": _CONTROL_SAMPLES, "\u202ekey": ["\x85", "ü"]}
    text = terminal_module.json_text(data)
    assert not _RAW_CONTROLS.search(text), repr(text)
    for escape in ("\\u001b[2J", "\\u009b", "\\u202e", "\\u007f"):
        assert escape in text
    assert "ü" in text  # other non-ASCII text stays readable
    assert json.loads(text) == data


def test_the_cli_escapes_control_characters_quoted_from_a_suite_or_a_clause(
    tmp_path: pathlib.Path,
) -> None:
    """The re-verifier's variants: ESC in a suite line's signature (``bench --suite``) and in
    a clause's string literal (``audit``) reached the terminal raw in the error message."""
    from typer.testing import CliRunner

    from custodes import cli

    starter = pathlib.Path(terminal_module.__file__).parents[1] / "bench" / "datasets"
    record = json.loads((starter / "starter_25.jsonl").read_text(encoding="utf-8").splitlines()[0])
    record["signature"]["name"] = "with\x1b[2Jdraw"
    suite = tmp_path / "x.jsonl"
    suite.write_text(json.dumps(record) + "\n", encoding="utf-8")
    module = tmp_path / "clause.py"
    module.write_text(
        "from custodes import ensures\n\n"
        "@ensures(\"result == '\\x1b[2J' and\")\n"
        "def f(x: int) -> str:\n    return ''\n",
        encoding="utf-8",
    )
    runner = CliRunner()
    for args in (["bench", "--suite", str(suite)], ["audit", str(module)]):
        result = runner.invoke(cli.app, args, env={"COLUMNS": "200"}, catch_exceptions=False)
        assert result.exit_code == 2, (args, result.output)
        assert "\\x1b[2J" in result.output, result.output
        assert "\x1b" not in result.output, repr(result.output)
