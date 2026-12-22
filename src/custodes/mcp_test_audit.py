"""The agent-facing summary of an ``audit-tests`` report (the MCP tool ``audit_tests``).

:func:`audit_tests_result` turns an
:class:`~custodes.reporting.models.AuditTestsReport` into a compact
:class:`AuditTestsResult`. That is the CI verdict, one flat entry per finding
(``finding_kind``, ``file``, ``line``, a one-sentence ``reason``, a ``fix``,
and a ``witness`` or ``mutant_diff`` when there is one), the kill score of
each target function with its surviving mutants, and ``next_steps``, the
work left in the order an agent should do it (expansion spec v0.2, M5;
ADR 0027).

Nothing here decides a verdict. Every value comes from the report, and
``passed`` and ``failure_reasons`` are the report's own. This module only
selects, orders and words them. It imports neither the MCP SDK nor Z3, so it
can be tested on its own.
"""

from __future__ import annotations

from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from custodes.reporting.models import (
    UNDECIDED_TEST_CHECK_KIND,
    AuditTestsReport,
    ChangeReport,
    Finding,
    FindingKind,
    MutantStatus,
    SandboxReport,
    Severity,
    SuiteMutant,
    TargetFunctionMutation,
    Witness,
    at_least,
)

__all__ = [
    "MAX_LISTED_TEST_MUTANTS",
    "AuditTestsFinding",
    "AuditTestsMutant",
    "AuditTestsMutation",
    "AuditTestsResult",
    "TargetFunctionSummary",
    "audit_tests_result",
    "split_message",
]

MAX_LISTED_TEST_MUTANTS: Final = 5
"""Surviving (and undecided) mutants listed per target function."""

_FIXES: Final[dict[FindingKind, str]] = {
    FindingKind.NO_ASSERTIONS: (
        "Assert on the result with the exact expected value, or use `pytest.raises` for an "
        "error you expect."
    ),
    FindingKind.TAUTOLOGICAL_ASSERTION: (
        "Compare the result with the exact expected value; for NaN use `math.isnan`."
    ),
    FindingKind.BROAD_EXCEPTION_SWALLOW: (
        "Catch the exception you expect and assert on it (`match=`), or let errors propagate."
    ),
    FindingKind.OVER_MOCKED_TEST: "Call the real code and mock only its dependencies.",
    FindingKind.TRIVIAL_HYPOTHESIS_ASSUME: (
        "Fix the assumption or the strategy bounds so that generated inputs reach the test."
    ),
    FindingKind.WEAK_TEST_SUITE: (
        "Add tests whose expected values differ between the original and each surviving "
        "mutant (functions[].surviving_mutants)."
    ),
    FindingKind.SOLVER_UNKNOWN: ("Simplify the assertion; an undecided check is not a pass."),
    FindingKind.UNSUPPORTED_SPEC: "Fix the file so that it can be read and parsed.",
}
"""What to do about a finding whose message says only what is wrong."""


class _Out(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AuditTestsFinding(_Out):
    """One finding, flattened for an agent."""

    finding_kind: FindingKind = Field(description="What is wrong (the finding kind).")
    severity: Severity = Field(description="critical, high, warning or info.")
    file: str | None = Field(
        default=None, description="The test file, or the target file for mutation findings."
    )
    line: int | None = Field(default=None, description="The line the finding points to.")
    test: str = Field(
        description="The test (`file::name`) or target function the finding is about."
    )
    reason: str = Field(description="Why it is a problem, in one sentence.")
    fix: str | None = Field(default=None, description="What to do about it.")
    witness: Witness | None = Field(
        default=None, description="A concrete input that shows the problem, if there is one."
    )
    mutant_diff: str | None = Field(
        default=None,
        description=(
            "WEAK_TEST_SUITE: the diff of the first surviving mutant (the others are under "
            "functions[].surviving_mutants)."
        ),
    )


class AuditTestsMutant(_Out):
    """One mutant of a target function that the tests did not kill."""

    mutant_id: str = Field(description="M001, M002, ... per function, in source order.")
    line: int | None = Field(default=None, description="Line of the change in the target file.")
    change: str = Field(description="The change, such as ``line 3: `a < b` -> `a <= b```.")
    mutant_diff: str = Field(description="Unified diff of the target file, original to mutant.")
    reason: str = Field(description="Why this mutant counts against the tests, in one sentence.")


class TargetFunctionSummary(_Out):
    """Mutation testing of one target function."""

    function: str = Field(description="`module.qualname` of the target function.")
    file: str = Field(description="The target file.")
    line: int = Field(description="Line of the function's `def`.")
    test_files: list[str] = Field(
        default_factory=list, description="The test files that import and use it."
    )
    tested: bool = Field(
        description="False when no mutant could be run (see not_tested_reason): not a pass."
    )
    not_tested_reason: str | None = Field(default=None, description="Why it was not tested.")
    mks: float | None = Field(
        default=None,
        description="Mutation kill score killed / (killed + survived); null when that is 0/0.",
    )
    mks_lower_bound: float | None = Field(
        default=None,
        description="killed / (killed + survived + unknown): the score if every unknown survived.",
    )
    total_candidates: int = Field(default=0, description="Mutants that could be generated.")
    evaluated: int = Field(default=0, description="Mutants run against the tests.")
    killed: int = Field(default=0, description="Mutants some test noticed (a test failed).")
    survived: int = Field(default=0, description="Mutants every test passed with.")
    unknown: int = Field(
        default=0, description="Runs that timed out or crashed: never counted as killed."
    )
    surviving_mutants: list[AuditTestsMutant] = Field(
        default_factory=list,
        description=f"Up to {MAX_LISTED_TEST_MUTANTS} surviving mutants, with their diffs.",
    )
    unknown_mutants: list[AuditTestsMutant] = Field(
        default_factory=list,
        description=f"Up to {MAX_LISTED_TEST_MUTANTS} undecided mutants, with the reason.",
    )


class AuditTestsMutation(_Out):
    """What mutation testing covered as a whole."""

    requested: bool = Field(description="Whether a target was given.")
    target: str | None = Field(default=None, description="The target path.")
    skipped_reason: str | None = Field(
        default=None, description="Why mutation testing did not run at all."
    )
    unmapped: list[str] = Field(
        default_factory=list, description="Target functions that no test file imports."
    )
    not_mutated: list[str] = Field(
        default_factory=list, description="Mapped functions Custodes cannot mutate, with why."
    )


class AuditTestsResult(_Out):
    """The result of ``audit_tests``: the CI verdict and what to fix."""

    passed: bool = Field(description="The CI verdict: true exactly when failure_reasons is empty.")
    failure_reasons: list[str] = Field(
        default_factory=list, description="Why the gate fails, one sentence each."
    )
    next_steps: list[str] = Field(
        default_factory=list,
        description=(
            "What to fix next, most important first: files that could not be read, findings "
            "that fail the gate, functions that could not be mutation-tested, surviving and "
            "undecided mutants, then warnings. Empty when nothing is left to fix."
        ),
    )
    min_mks: float = Field(description="The kill score the gate requires.")
    version: str = Field(description="Custodes version.")
    tests_found: int = Field(description="Tests read in the test files.")
    files: list[str] = Field(default_factory=list, description="The test files read.")
    findings: list[AuditTestsFinding] = Field(
        default_factory=list,
        description=(
            "Every finding: files that could not be read, the static checks of each test, "
            "then mutation testing."
        ),
    )
    suppressed: int = Field(
        default=0, description="Findings a `# custodes: ignore[...]` comment suppressed."
    )
    functions: list[TargetFunctionSummary] = Field(
        default_factory=list, description="Each mutation-tested target function."
    )
    mutation: AuditTestsMutation = Field(description="What mutation testing covered.")
    changes: ChangeReport | None = Field(
        default=None,
        description="With changed_only or base: the changed files audited, and how many skipped.",
    )
    sandbox: SandboxReport | None = Field(
        default=None, description="How the test runs were isolated (null when no test ran)."
    )


def split_message(message: str) -> tuple[str, str | None]:
    """The first sentence of ``message``, and the rest (``None`` when nothing is left).

    A sentence ends at ``.``, ``!`` or ``?`` followed by a space and a capital
    letter or a backtick, outside a ``code span``, so the dot in ``0.85``, in
    ``e.g. x`` or inside backticks does not end it.

    >>> split_message("`t` checks nothing. Assert on the result.")
    ('`t` checks nothing.', 'Assert on the result.')
    >>> split_message("`a. B` is true (every value).")
    ('`a. B` is true (every value).', None)
    """
    in_code = False
    for index, char in enumerate(message):
        if char == "`":
            in_code = not in_code
        elif char in ".!?" and not in_code and message[index + 1 : index + 2] == " ":
            rest = message[index + 2 :].lstrip()
            if rest and (rest[0].isupper() or rest[0] == "`"):
                return message[: index + 1], rest
    return message, None


def audit_tests_result(
    report: AuditTestsReport, *, python_given: bool = True, target_given: bool = True
) -> AuditTestsResult:
    """The agent-facing summary of ``report``.

    Args:
        report: The audit.
        python_given: Whether the caller named the interpreter that ran the tests; when it
            did not, the step for a function whose tests could not run says how to.
        target_given: Whether a target was given; when it was not, the skip reason is
            worded for the tool rather than for the CLI's ``--target``.
    """
    mutation = report.mutation
    skipped = mutation.skipped_reason
    if not target_given and skipped is not None:
        skipped = "no target was given, so only the static checks ran"
    return AuditTestsResult(
        passed=report.passed,
        failure_reasons=report.failure_reasons,
        next_steps=_next_steps(report, python_given=python_given),
        min_mks=report.min_mks,
        version=report.version,
        tests_found=len(report.tests),
        files=report.files,
        findings=[_finding(f, report) for f in report.all_findings],
        suppressed=len(report.suppressed),
        functions=[_function(fn) for fn in mutation.functions],
        mutation=AuditTestsMutation(
            requested=mutation.requested,
            target=mutation.target,
            skipped_reason=skipped,
            unmapped=mutation.unmapped,
            not_mutated=mutation.not_mutated,
        ),
        changes=report.changes,
        sandbox=report.sandbox,
    )


def _finding(finding: Finding, report: AuditTestsReport) -> AuditTestsFinding:
    """One finding, flattened; its fix comes from the message, else from :data:`_FIXES`."""
    reason, rest = split_message(finding.message)
    location = finding.location
    diff = None
    if finding.kind is FindingKind.WEAK_TEST_SUITE:
        diff = next(
            (
                m.diff
                for fn in report.mutation.functions
                if fn.function == finding.function
                for m in fn.mutants
                if m.status is MutantStatus.SURVIVED
            ),
            None,
        )
    return AuditTestsFinding(
        finding_kind=finding.kind,
        severity=finding.severity,
        file=location.path if location is not None else None,
        line=location.line if location is not None else None,
        test=finding.function,
        reason=reason,
        fix=rest or _FIXES.get(finding.kind),
        witness=finding.witness,
        mutant_diff=diff,
    )


def _function(fn: TargetFunctionMutation) -> TargetFunctionSummary:
    """One target function, with its first surviving and undecided mutants."""
    survivors = [m for m in fn.mutants if m.status is MutantStatus.SURVIVED]
    unknown = [m for m in fn.mutants if m.status is MutantStatus.UNKNOWN]
    return TargetFunctionSummary(
        function=fn.function,
        file=fn.path,
        line=fn.line,
        test_files=fn.test_files,
        tested=fn.tested,
        not_tested_reason=fn.not_tested_reason,
        mks=fn.mks,
        mks_lower_bound=fn.mks_lower_bound,
        total_candidates=fn.total_candidates,
        evaluated=fn.evaluated,
        killed=fn.killed,
        survived=fn.survived,
        unknown=fn.unknown,
        surviving_mutants=[
            _mutant(m, f"The tests that use `{fn.function}` still pass with this change.")
            for m in survivors[:MAX_LISTED_TEST_MUTANTS]
        ],
        unknown_mutants=[
            _mutant(m, m.reason or "The run could not decide whether a test noticed the change.")
            for m in unknown[:MAX_LISTED_TEST_MUTANTS]
        ],
    )


def _mutant(mutant: SuiteMutant, reason: str) -> AuditTestsMutant:
    return AuditTestsMutant(
        mutant_id=mutant.mutant_id,
        line=mutant.line,
        change=mutant.description,
        mutant_diff=mutant.diff,
        reason=reason,
    )


def _next_steps(report: AuditTestsReport, *, python_given: bool) -> list[str]:
    """The work left, most important first.

    1. Files that could not be read.
    2. Findings that fail the gate (``CRITICAL`` first, then those at or above
       ``fail_on``), and static checks the solver could not decide.
    3. Mutation testing that tested nothing, or a function it could not test.
    4. Surviving mutants, then undecided mutants that could hide a low score.
    5. Findings below ``fail_on`` (warnings).
    """
    steps = [f"Fix the file that could not be read: {error.message}" for error in report.errors]
    gate: list[Finding] = []
    warnings: list[Finding] = []
    for finding in report.findings:
        if finding.kind is UNDECIDED_TEST_CHECK_KIND or at_least(finding.severity, report.fail_on):
            gate.append(finding)
        else:
            warnings.append(finding)
    gate.sort(key=lambda f: f.severity is not Severity.CRITICAL)  # stable: source order kept
    steps.extend(_finding_step(f) for f in gate)
    mutation = report.mutation
    if mutation.requested and mutation.skipped_reason is None and not mutation.functions:
        steps.append(
            f"Nothing in `{mutation.target}` was mutation-tested: no test imports one of its "
            "functions and calls it (or none could be mutated). Point `target` at the code "
            "the tests import, and make the tests import and call it."
        )
    for fn in mutation.functions:
        if not fn.tested:
            steps.append(_untested_step(fn, python_given=python_given))
    for fn in mutation.functions:
        steps.extend(_survivor_steps(fn))
    for fn in mutation.functions:
        bound = fn.mks_lower_bound
        if fn.tested and fn.unknown and bound is not None and bound < report.min_mks:
            first = next((m for m in fn.mutants if m.status is MutantStatus.UNKNOWN), None)
            why = f" ({first.reason})" if first is not None and first.reason else ""
            steps.append(
                f"`{fn.function}`: {fn.unknown} mutant run(s) could not be decided{why}; an "
                "undecided mutant is not killed. Fix what made the tests hang or crash on the "
                "change, then audit again."
            )
    steps.extend(_finding_step(f) for f in warnings)
    return steps


def _finding_step(finding: Finding) -> str:
    """The step for one static finding: where, what, and what to do."""
    line = finding.location.line if finding.location is not None else None
    where = f"{finding.function} (line {line})" if line is not None else finding.function
    reason, rest = split_message(finding.message)
    fix = rest or _FIXES.get(finding.kind)
    return f"{where}: {finding.kind.value}: {reason}" + (f" {fix}" if fix else "")


def _untested_step(fn: TargetFunctionMutation, *, python_given: bool) -> str:
    """The step for a function whose tests could not run on the original code."""
    reason = (fn.not_tested_reason or "the tests did not run").strip()
    lines = [line.strip() for line in reason.splitlines() if line.strip()]
    if len(lines) > 1:
        reason = f"{lines[0]} ... {lines[-1]}"
    hint = (
        " If the tests need the project's dependencies, pass `python`: the project's "
        "interpreter, such as `.venv/bin/python`."
        if not python_given
        else ""
    )
    return (
        f"`{fn.function}` was not mutation-tested: {reason}. Make its tests pass on the "
        f"original code, then audit again; an untested function is not a pass.{hint}"
    )


def _survivor_steps(fn: TargetFunctionMutation) -> list[str]:
    """One step per listed surviving mutant, and one for those not listed."""
    survivors = [m for m in fn.mutants if m.status is MutantStatus.SURVIVED]
    steps = [
        f"`{fn.function}` ({fn.path}, {m.description}, {m.mutant_id}): every test still "
        "passes with this change. Add a test whose expected value differs between the "
        "original and the mutant, on an input where the two disagree. An assertion that "
        "holds for both (`is not None`, `isinstance`, a loose bound) kills nothing."
        for m in survivors[:MAX_LISTED_TEST_MUTANTS]
    ]
    hidden = len(survivors) - MAX_LISTED_TEST_MUTANTS
    if hidden > 0:
        steps.append(
            f"`{fn.function}`: {hidden} more surviving mutant(s); audit again after the tests "
            "above to see which are left."
        )
    return steps
