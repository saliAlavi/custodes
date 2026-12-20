"""Tests for Engine 4, :func:`custodes.engines.verifier.verify_implementation`.

SPECS.md §6 Engine 4, ARCHITECTURE.md §3.4 and §4.6.  Every verdict comes from
real Z3 queries (through :func:`custodes.engines.search.search`) and real
sandboxed execution (:class:`~custodes.runtime.sandbox.SubprocessExecutor`);
nothing is mocked.  Counterexamples are checked independently: inputs against
the preconditions with the concrete evaluator, outputs against a plain Python
copy of the implementation (the oracle), failing clauses against
:func:`custodes.ir.evaluator.failing_clauses`, and the "minimal counterexample"
of the dynamic mode against a brute-force minimum over the very same samples.

Layout:

* symbolic mode: the SPECS.md §4 ``withdraw`` proof, a buggy ``withdraw``,
  implementations that raise (``raise``, ``assert``, division by zero, falling
  off the end), witness replay;
* dynamic mode (loops): bounded verification, minimal counterexamples, raising,
  returning ``None``, timeouts, ``EvaluationLimitError`` samples, no samples;
* ``unknown`` symbolic queries: dynamic fallback, never ``VERIFIED_PROVEN``;
* floats: real abstraction, replay that matches and replay that does not;
* ``NOT_APPLICABLE`` for SMT-LIB units, locations, determinism.
"""

from __future__ import annotations

import math
import re
import subprocess
import sys
import textwrap
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from pydantic import JsonValue

from custodes.adapters.python_adapter import load_python_source
from custodes.adapters.smtlib_adapter import load_smtlib_source
from custodes.config import AuditConfig
from custodes.engines.sampling import sample_inputs
from custodes.engines.verifier import CROSS_CHECK_SAMPLES, verify_implementation
from custodes.errors import EvaluationLimitError
from custodes.ir.evaluator import all_hold, clause_holds, failing_clauses
from custodes.ir.schema import Clause, ClauseKind, ClauseLanguage, FunctionUnit
from custodes.reporting.models import (
    AnalysisMode,
    Finding,
    FindingKind,
    Severity,
    SolverStatus,
    VerificationReport,
    VerificationStatus,
)
from custodes.runtime import SubprocessExecutor

CONFIG = AuditConfig(timeout_ms=10_000)
"""Generous solver timeout so symbolic verdicts do not depend on machine speed."""

SEMIPRIME = 1_000_000_007 * 1_000_000_009
"""Factoring this is far beyond a 50 ms solver budget: queries about it are ``unknown``."""

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def executor() -> SubprocessExecutor:
    """The real sandbox with default limits (the composition root of these tests)."""
    return SubprocessExecutor(AuditConfig())


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def unit_of(source: str, *, origin: str | None = None) -> FunctionUnit:
    """The single spec'd function of a Python module text."""
    units = load_python_source(textwrap.dedent(source), origin=origin)
    assert len(units) == 1
    return units[0]


def verify(
    source: str,
    executor: SubprocessExecutor,
    config: AuditConfig = CONFIG,
    *,
    origin: str | None = None,
) -> tuple[FunctionUnit, VerificationReport]:
    unit = unit_of(source, origin=origin)
    report = verify_implementation(unit, config, executor)
    check_report_invariants(report)
    return unit, report


def kinds(report: VerificationReport) -> list[FindingKind]:
    return [f.kind for f in report.findings]


def only(report: VerificationReport, kind: FindingKind) -> Finding:
    found = [f for f in report.findings if f.kind is kind]
    assert len(found) == 1, (kind, report.findings)
    return found[0]


def check_report_invariants(report: VerificationReport) -> None:
    """Properties every Engine 4 report must have, whatever the input."""
    violations = [f for f in report.findings if f.kind is FindingKind.IMPL_VIOLATION]
    unverified = [f for f in report.findings if f.kind is FindingKind.IMPL_UNVERIFIED]
    if report.status is VerificationStatus.VIOLATED:
        assert report.counterexample is not None
        assert len(violations) == 1
        assert violations[0].severity is Severity.CRITICAL
        assert violations[0].witness == report.counterexample
    else:
        assert report.counterexample is None
        assert violations == []
        assert report.failing_clauses == []
    if report.status is VerificationStatus.UNKNOWN:
        assert len(unverified) == 1
        assert unverified[0].severity is Severity.WARNING
    else:
        assert unverified == []
    if report.status is VerificationStatus.VERIFIED_PROVEN:
        assert report.mode is AnalysisMode.SYMBOLIC
        # A proof is never based on an `unknown` query.
        assert FindingKind.SOLVER_UNKNOWN not in kinds(report)
        # Every proof is cross-checked by execution, or says why it could not be.
        assert (report.cross_check_samples > 0) != (FindingKind.PROOF_UNCHECKED in kinds(report))
    else:
        assert report.cross_check_samples == 0
        assert FindingKind.PROOF_UNCHECKED not in kinds(report)
    if FindingKind.PROOF_CONTRADICTED in kinds(report):
        assert report.status is VerificationStatus.VIOLATED
        assert report.mode is AnalysisMode.DYNAMIC
        assert only(report, FindingKind.PROOF_CONTRADICTED).severity is Severity.WARNING
    if report.status is VerificationStatus.VERIFIED_BOUNDED:
        assert report.mode is AnalysisMode.DYNAMIC
        assert report.samples_tested > 0
    if report.mode is AnalysisMode.DYNAMIC:
        assert report.fallback_reason
    for finding in report.findings:
        assert finding.function == report.function


def size(value: Any) -> float:
    """Independent restatement of the counterexample size: |numbers| plus lengths."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int | float):
        magnitude = abs(value)
        return math.inf if math.isnan(magnitude) else magnitude
    if isinstance(value, str):
        return len(value)
    if isinstance(value, list):
        return len(value) + sum(size(item) for item in value)
    raise AssertionError(f"unexpected sample value {value!r}")


def input_size(inputs: Mapping[str, JsonValue]) -> float:
    return sum(size(v) for v in inputs.values())


def oracle_violations(
    unit: FunctionUnit,
    config: AuditConfig,
    function: Callable[..., Any],
) -> tuple[list[dict[str, JsonValue]], list[tuple[int, dict[str, JsonValue]]]]:
    """The engine's samples (same call, deterministic) and those the oracle says violate.

    ``function`` is a plain Python copy of the implementation; a sample violates if
    the call raises or a postcondition does not hold on its result.
    """
    assert unit.implementation is not None
    samples = sample_inputs(unit.spec, config, impl_ast=unit.implementation.function_ast())
    violating: list[tuple[int, dict[str, JsonValue]]] = []
    for index, sample in enumerate(samples):
        try:
            result = function(
                **{k: (list(v) if isinstance(v, list) else v) for k, v in sample.items()}
            )
        except Exception:
            violating.append((index, sample))
            continue
        env: dict[str, Any] = {**sample, "result": result}
        if failing_clauses(unit.spec.postconditions, env):
            violating.append((index, sample))
    return samples, violating


def expected_minimal(violating: Sequence[tuple[int, dict[str, JsonValue]]]) -> dict[str, JsonValue]:
    """The violating sample of smallest size, ties broken by sample order."""
    assert violating, "the oracle found no violation among the samples"
    return min(violating, key=lambda pair: (input_size(pair[1]), pair[0]))[1]


# ---------------------------------------------------------------------------
# Specs and implementations
# ---------------------------------------------------------------------------

WITHDRAW_SPEC = """
from custodes import ensures, requires

@requires("balance >= 0")
@requires("amount > 0")
@ensures("result >= 0")
@ensures("implies(amount <= balance, result == balance - amount)")
@ensures("implies(amount > balance, result == balance)")
def withdraw(balance: int, amount: int) -> int:
"""

WITHDRAW = (
    WITHDRAW_SPEC
    + """\
    if amount <= balance:
        return balance - amount
    return balance
"""
)

BUGGY_WITHDRAW = (
    WITHDRAW_SPEC
    + """\
    return balance - amount
"""
)


def buggy_withdraw(balance: int, amount: int) -> int:
    return balance - amount


TRIANGLE_SPEC = """
from custodes import ensures, requires

@requires("n >= 0")
@requires("n <= 50")
@ensures("result == n * (n + 1) // 2")
def triangle(n: int) -> int:
"""

TRIANGLE = (
    TRIANGLE_SPEC
    + """\
    total = 0
    i = 0
    while i <= n:
        total += i
        i += 1
    return total
"""
)

BUGGY_TRIANGLE = (
    TRIANGLE_SPEC
    + """\
    total = 0
    i = 0
    while i < n:
        total += i
        i += 1
    return total
"""
)


def buggy_triangle(n: int) -> int:
    total = 0
    i = 0
    while i < n:
        total += i
        i += 1
    return total


FIND_SPEC = """
from custodes import ensures, requires

@requires("len(xs) <= 6")
@ensures("result >= -1")
@ensures("result < len(xs)")
@ensures("implies(result >= 0, xs[result] == target)")
@ensures("implies(result == -1, target not in xs)")
def find(xs: list[int], target: int) -> int:
"""

FIND = (
    FIND_SPEC
    + """\
    i = 0
    while i < len(xs):
        if xs[i] == target:
            return i
        i += 1
    return -1
"""
)

BUGGY_FIND = (
    FIND_SPEC
    + """\
    for i in range(len(xs) - 1):
        if xs[i] == target:
            return i
    return -1
"""
)


def buggy_find(xs: list[int], target: int) -> int:
    for i in range(len(xs) - 1):
        if xs[i] == target:
            return i
    return -1


# ---------------------------------------------------------------------------
# Symbolic mode
# ---------------------------------------------------------------------------


def test_specs_withdraw_is_proven(executor: SubprocessExecutor) -> None:
    _, report = verify(WITHDRAW, executor)
    assert report.function == "withdraw"
    assert report.status is VerificationStatus.VERIFIED_PROVEN
    assert report.mode is AnalysisMode.SYMBOLIC
    assert report.verified
    assert report.fallback_reason is None
    assert report.samples_tested == 0
    assert report.findings == []


def test_buggy_withdraw_is_violated_with_a_genuine_counterexample(
    executor: SubprocessExecutor,
) -> None:
    unit, report = verify(BUGGY_WITHDRAW, executor)
    assert report.status is VerificationStatus.VIOLATED
    assert report.mode is AnalysisMode.SYMBOLIC
    assert not report.verified
    witness = report.counterexample
    assert witness is not None
    inputs = witness.inputs
    # Minimised: the smallest valid input on which the bug shows.
    assert inputs == {"balance": 0, "amount": 1}
    assert all_hold(unit.spec.preconditions, inputs)
    result = witness.outputs["result"]
    assert result == buggy_withdraw(0, 1) == -1
    # The reported failing clauses are exactly those failing on (x*, F(x*)) in Python.
    expected = [
        c.source for c in failing_clauses(unit.spec.postconditions, {**inputs, "result": result})
    ]
    assert report.failing_clauses == expected
    assert report.failing_clauses == [
        "result >= 0",
        "implies(amount > balance, result == balance)",
    ]
    # Replayed in the sandbox: the concrete run agrees.
    assert witness.replayed is True
    assert witness.replay_matches is True
    finding = only(report, FindingKind.IMPL_VIOLATION)
    assert finding.solver_status is SolverStatus.SAT
    assert finding.clause is not None
    assert "result >= 0" in finding.clause
    assert finding.location is not None
    assert finding.location.line == 9  # the `def` line of BUGGY_WITHDRAW
    assert "result >= 0" in finding.message
    assert "balance=0" in finding.message
    assert FindingKind.WITNESS_REPLAY_MISMATCH not in kinds(report)


def test_counterexample_for_a_single_failing_clause(executor: SubprocessExecutor) -> None:
    source = """
    from custodes import ensures, requires

    @requires("x >= 0")
    @ensures("result >= x")
    @ensures("result <= x + 10")
    def bump(x: int) -> int:
        if x > 7:
            return x + 11
        return x + 1
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VIOLATED
    assert report.failing_clauses == ["result <= x + 10"]
    witness = report.counterexample
    assert witness is not None
    x = witness.inputs["x"]
    assert isinstance(x, int)
    assert x > 7
    assert witness.outputs == {"result": x + 11}
    assert witness.replay_matches is True


def test_raise_on_a_valid_input_is_a_violation(executor: SubprocessExecutor) -> None:
    source = """
    from custodes import ensures, requires

    @requires("x >= 0")
    @ensures("result >= 0")
    def picky(x: int) -> int:
        if x == 3:
            raise ValueError("three is not allowed")
        return x
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VIOLATED
    assert report.mode is AnalysisMode.SYMBOLIC
    witness = report.counterexample
    assert witness is not None
    assert witness.inputs == {"x": 3}
    assert witness.outputs == {}
    assert report.failing_clauses == []
    finding = only(report, FindingKind.IMPL_VIOLATION)
    assert "raises or does not return a value on a valid input" in finding.message
    assert finding.clause is None
    assert witness.replayed is True
    assert witness.replay_matches is True
    assert witness.note is not None
    assert "ValueError" in witness.note


def test_raise_outside_the_precondition_is_not_a_violation(
    executor: SubprocessExecutor,
) -> None:
    source = """
    from custodes import ensures, requires

    @requires("x >= 0")
    @ensures("result >= 0")
    def guarded(x: int) -> int:
        if x < 0:
            raise ValueError("negative")
        return x
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VERIFIED_PROVEN


def test_failed_assert_is_a_violation(executor: SubprocessExecutor) -> None:
    source = """
    from custodes import ensures, requires

    @requires("x >= 0")
    @ensures("result >= 0")
    def checked(x: int) -> int:
        assert x != 5, "five"
        return x
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VIOLATED
    witness = report.counterexample
    assert witness is not None
    assert witness.inputs == {"x": 5}
    assert witness.replay_matches is True
    assert witness.note is not None
    assert "AssertionError" in witness.note


def test_falling_off_the_end_is_a_violation(executor: SubprocessExecutor) -> None:
    source = """
    from custodes import ensures, requires

    @requires("x >= -5")
    @ensures("result >= 0")
    def positive_part(x: int) -> int:
        if x > 0:
            return x
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VIOLATED
    witness = report.counterexample
    assert witness is not None
    x = witness.inputs["x"]
    assert isinstance(x, int)
    assert -5 <= x <= 0
    # Concretely the call returns None, which is not an int: the replay agrees.
    assert witness.replayed is True
    assert witness.replay_matches is True
    assert witness.note is not None
    assert "None" in witness.note


def test_division_by_zero_reachable_under_the_precondition(
    executor: SubprocessExecutor,
) -> None:
    source = """
    from custodes import ensures, requires

    @requires("d >= 0")
    @ensures("result == n // d")
    def quotient(n: int, d: int) -> int:
        return n // d
    """
    unit, report = verify(source, executor)
    assert report.status is VerificationStatus.VIOLATED
    witness = report.counterexample
    assert witness is not None
    assert witness.inputs["d"] == 0
    assert all_hold(unit.spec.preconditions, witness.inputs)
    assert witness.replay_matches is True
    assert witness.note is not None
    assert "ZeroDivisionError" in witness.note


def test_division_guarded_by_the_precondition_is_proven(executor: SubprocessExecutor) -> None:
    source = """
    from custodes import ensures, requires

    @requires("d != 0")
    @ensures("result == n // d")
    @ensures("implies(d > 0, result * d <= n)")
    def quotient(n: int, d: int) -> int:
        return n // d
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VERIFIED_PROVEN


def test_domain_bounds_restrict_the_symbolic_query(executor: SubprocessExecutor) -> None:
    source = """
    from custodes import ensures, spec_meta

    @spec_meta(domain_bounds={"x": (0, 100)})
    @ensures("result <= 1000")
    def scaled(x: int) -> int:
        return x * 10
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VERIFIED_PROVEN
    unbounded = source.replace('    @spec_meta(domain_bounds={"x": (0, 100)})\n', "")
    assert unbounded != source
    _, report = verify(unbounded, executor)
    assert report.status is VerificationStatus.VIOLATED
    assert report.counterexample is not None
    assert report.counterexample.inputs == {"x": 101}


def test_domain_bounds_restrict_the_raise_query(executor: SubprocessExecutor) -> None:
    source = """
    from custodes import ensures, spec_meta

    @spec_meta(domain_bounds={"x": (0, 100)})
    @ensures("result >= 0")
    def bounded(x: int) -> int:
        if x > 100:
            raise ValueError("out of range")
        return x
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VERIFIED_PROVEN


def test_replay_can_be_disabled(executor: SubprocessExecutor) -> None:
    config = AuditConfig(timeout_ms=CONFIG.timeout_ms, replay_witnesses=False)
    _, report = verify(BUGGY_WITHDRAW, executor, config)
    assert report.status is VerificationStatus.VIOLATED
    assert report.counterexample is not None
    assert report.counterexample.replayed is False
    assert report.counterexample.replay_matches is None


def test_quantified_spec_with_symbolic_implementation(executor: SubprocessExecutor) -> None:
    spec = """
    from custodes import ensures, requires

    @requires("len(xs) == 2")
    @ensures("forall('i', 0, len(xs), result >= xs[i])")
    @ensures("exists('i', 0, len(xs), result == xs[i])")
    def largest(xs: list[int]) -> int:
    """
    correct = (
        textwrap.dedent(spec) + "    if xs[0] >= xs[1]:\n        return xs[0]\n    return xs[1]\n"
    )
    unit, report = verify(correct, executor)
    # Z3 may prove it or answer unknown (then the dynamic fallback runs); never a violation.
    assert report.status in (
        VerificationStatus.VERIFIED_PROVEN,
        VerificationStatus.VERIFIED_BOUNDED,
    )
    buggy = textwrap.dedent(spec) + "    return xs[0]\n"
    unit, report = verify(buggy, executor)
    assert report.status is VerificationStatus.VIOLATED
    witness = report.counterexample
    assert witness is not None
    xs = witness.inputs["xs"]
    assert isinstance(xs, list)
    assert len(xs) == 2
    assert witness.outputs == {"result": xs[0]}
    env = {**witness.inputs, "result": xs[0]}
    assert report.failing_clauses == [
        c.source for c in failing_clauses(unit.spec.postconditions, env)
    ]
    assert report.failing_clauses == ["forall('i', 0, len(xs), result >= xs[i])"]
    assert witness.replay_matches is True


ABOVE_MAXIMUM = """
from custodes import ensures, requires

@requires("len(xs) > 0")
@requires("forall('i', 0, len(xs), m >= xs[i])")
@requires("exists('i', 0, len(xs), m == xs[i])")
@ensures("forall('i', 0, len(xs), result > xs[i])")
def above(xs: list[int], m: int) -> int:
    return {body}
"""


def verify_in_a_fresh_process(
    source: str, config: AuditConfig = CONFIG
) -> tuple[FunctionUnit, VerificationReport]:
    """:func:`verify` in a new interpreter (with the default sandbox).

    Whether Z3 answers a quantified unbounded query ``unknown`` (so that the
    bounded retry runs), and which model minimisation settles on, were observed
    to depend on the queries run earlier in the process (engines/search.py).
    Tests that pin those run in a fresh process, independent of earlier tests.
    """
    unit = unit_of(source)
    script = (
        "import sys\n"
        "from custodes.config import AuditConfig\n"
        "from custodes.engines.verifier import verify_implementation\n"
        "from custodes.ir.schema import FunctionUnit\n"
        "from custodes.runtime.sandbox import SubprocessExecutor\n"
        "unit = FunctionUnit.model_validate_json(sys.stdin.readline())\n"
        "config = AuditConfig.model_validate_json(sys.stdin.readline())\n"
        "executor = SubprocessExecutor(AuditConfig())\n"
        "print(verify_implementation(unit, config, executor).model_dump_json())\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        input=f"{unit.model_dump_json()}\n{config.model_dump_json()}\n",
        capture_output=True,
        text=True,
        timeout=600,
        check=True,
    )
    report = VerificationReport.model_validate_json(completed.stdout)
    check_report_invariants(report)
    return unit, report


def test_bounded_retry_finds_a_genuine_counterexample(executor: SubprocessExecutor) -> None:
    # `m` is the maximum of `xs`: Z3 cannot decide the unbounded query (it still
    # times out after 10 s), so the counterexample comes from the exact bounded retry.
    config = AuditConfig(timeout_ms=500)
    unit, report = verify_in_a_fresh_process(ABOVE_MAXIMUM.format(body="m"), config)
    assert report.status is VerificationStatus.VIOLATED
    assert report.mode is AnalysisMode.SYMBOLIC
    witness = report.counterexample
    assert witness is not None
    finding = only(report, FindingKind.IMPL_VIOLATION)
    assert finding.details["bounded_witness"] is True
    assert finding.details["quantifier_bound"] == config.quantifier_bound
    xs = witness.inputs["xs"]
    assert isinstance(xs, list)
    assert 0 < len(xs) <= config.quantifier_bound
    # Genuine: valid input, the result is what the code returns, and it fails Q in Python.
    assert all_hold(unit.spec.preconditions, witness.inputs)
    assert witness.outputs == {"result": witness.inputs["m"]}
    env = {**witness.inputs, **witness.outputs}
    assert report.failing_clauses == [
        c.source for c in failing_clauses(unit.spec.postconditions, env)
    ]
    assert witness.replay_matches is True
    # Without the bug the (unbounded) proof goes through.
    _, fixed = verify(ABOVE_MAXIMUM.format(body="m + 1"), executor, config)
    assert fixed.status is VerificationStatus.VERIFIED_PROVEN


def test_unknown_after_bounded_retry_is_never_proven(executor: SubprocessExecutor) -> None:
    source = """
    from custodes import ensures, requires

    @requires("len(xs) > 0")
    @requires("forall('i', 1, len(xs), xs[i - 1] <= xs[i])")
    @ensures("forall('i', 0, len(xs), result >= xs[i])")
    @ensures("exists('i', 0, len(xs), result == xs[i])")
    def last_of_sorted(xs: list[int]) -> int:
        return xs[-1]
    """
    # Correct, but Z3 can neither prove it nor (within the bound) refute it.
    config = AuditConfig(timeout_ms=500)
    _, report = verify(source, executor, config)
    assert report.status is VerificationStatus.VERIFIED_BOUNDED
    assert report.mode is AnalysisMode.DYNAMIC
    unknown = only(report, FindingKind.SOLVER_UNKNOWN)
    assert unknown.details["query"] == "impl_postcondition"
    assert unknown.details["bounded_retry"] is True
    assert report.fallback_reason is not None
    assert "no witness with quantifier ranges <= 8" in report.fallback_reason


def test_symbolic_counterexample_lists_are_minimised(executor: SubprocessExecutor) -> None:
    source = """
    from custodes import ensures, requires

    @requires("len(xs) >= 3")
    @requires("forall('i', 0, len(xs), xs[i] > 0)")
    @ensures("result > 0")
    def spread(xs: list[int]) -> int:
        return xs[0] - xs[2]
    """
    _, report = verify_in_a_fresh_process(source)
    assert report.status is VerificationStatus.VIOLATED
    assert report.counterexample is not None
    xs = report.counterexample.inputs["xs"]
    assert isinstance(xs, list)
    assert len(xs) == 3
    assert xs[0] <= xs[2]
    # Small element values, not arbitrary ones such as [1, 7645, 1].
    assert all(0 < x <= 10 for x in xs)


# ---------------------------------------------------------------------------
# Dynamic mode
# ---------------------------------------------------------------------------


def test_loop_implementation_is_verified_bounded(executor: SubprocessExecutor) -> None:
    unit, report = verify(TRIANGLE, executor)
    assert report.status is VerificationStatus.VERIFIED_BOUNDED
    assert report.mode is AnalysisMode.DYNAMIC
    assert report.verified
    assert unit.implementation is not None
    samples = sample_inputs(unit.spec, CONFIG, impl_ast=unit.implementation.function_ast())
    # n ranges over 0..50: every valid input is tested.
    assert sorted(s["n"] for s in samples) == list(range(51))  # type: ignore[type-var]
    assert report.samples_tested == len(samples) == 51
    assert report.fallback_reason is not None
    assert "loop" in report.fallback_reason
    fallback = only(report, FindingKind.SYMBOLIC_FALLBACK)
    assert fallback.severity is Severity.INFO
    assert report.fallback_reason in fallback.message
    assert fallback.location is not None
    assert fallback.location.line == 10  # the `while` line of TRIANGLE
    assert kinds(report) == [FindingKind.SYMBOLIC_FALLBACK]


def test_buggy_loop_reports_the_minimal_counterexample(executor: SubprocessExecutor) -> None:
    unit, report = verify(BUGGY_TRIANGLE, executor)
    assert report.status is VerificationStatus.VIOLATED
    assert report.mode is AnalysisMode.DYNAMIC
    witness = report.counterexample
    assert witness is not None
    samples, violating = oracle_violations(unit, CONFIG, buggy_triangle)
    assert witness.inputs == expected_minimal(violating) == {"n": 1}
    assert witness.outputs == {"result": 0}
    assert report.failing_clauses == ["result == n * (n + 1) // 2"]
    assert report.samples_tested == len(samples)
    finding = only(report, FindingKind.IMPL_VIOLATION)
    assert finding.details["violating_samples"] == len(violating)
    assert finding.location is not None
    assert finding.location.line == 7
    assert FindingKind.SYMBOLIC_FALLBACK in kinds(report)


def test_linear_search_is_verified_bounded(executor: SubprocessExecutor) -> None:
    _, report = verify(FIND, executor)
    assert report.status is VerificationStatus.VERIFIED_BOUNDED
    assert report.samples_tested == CONFIG.dynamic_samples


def test_buggy_linear_search_reports_the_minimal_counterexample(
    executor: SubprocessExecutor,
) -> None:
    unit, report = verify(BUGGY_FIND, executor)
    assert report.status is VerificationStatus.VIOLATED
    witness = report.counterexample
    assert witness is not None
    _, violating = oracle_violations(unit, CONFIG, buggy_find)
    minimal = expected_minimal(violating)
    assert witness.inputs == minimal
    xs, target = minimal["xs"], minimal["target"]
    assert isinstance(xs, list)
    assert isinstance(target, int)
    assert witness.outputs == {"result": buggy_find(list(xs), target)} == {"result": -1}  # type: ignore[arg-type]
    assert report.failing_clauses == ["implies(result == -1, target not in xs)"]


def test_smallest_violation_wins_over_the_first(executor: SubprocessExecutor) -> None:
    source = """
    from custodes import ensures, requires

    @requires("n >= 0")
    @requires("n <= 1000")
    @ensures("result == n")
    def echo(n: int) -> int:
        out = 0
        while out < n:
            out += 1
        if n == 37:
            return out + 1
        if n >= 500:
            return out - 1
        return out
    """

    def echo(n: int) -> int:
        if n == 37:
            return n + 1
        if n >= 500:
            return n - 1
        return n

    unit, report = verify(source, executor)
    assert report.status is VerificationStatus.VIOLATED
    _, violating = oracle_violations(unit, CONFIG, echo)
    minimal = expected_minimal(violating)
    # The boundary value 1000 is sampled (and violates) before 37 is.
    assert violating[0][1] != minimal
    assert report.counterexample is not None
    assert report.counterexample.inputs == minimal == {"n": 37}
    assert report.counterexample.outputs == {"result": 38}


def test_the_violating_sample_count_agrees_in_number(executor: SubprocessExecutor) -> None:
    """It said "1 violate the contract" when one sampled input violated it."""
    source = """
    from custodes import ensures

    @ensures("result == n")
    def echo(n: int) -> int:
        out = n
        while out != n:
            out += 1
        if n == 37:
            return out + 1
        return out
    """

    def echo(n: int) -> int:
        return n + 1 if n == 37 else n

    unit, report = verify(source, executor)
    samples, violating = oracle_violations(unit, CONFIG, echo)
    assert len(violating) == 1
    finding = only(report, FindingKind.IMPL_VIOLATION)
    assert f"on {len(samples)} sampled valid inputs: 1 violates the contract." in finding.message
    many = source.replace("if n == 37:", "if n % 7 == 0:")
    _, report = verify(many, executor)
    finding = only(report, FindingKind.IMPL_VIOLATION)
    assert re.search(r": \d+ violate the contract; this is the smallest\.", finding.message)


def test_dynamic_raise_is_a_violation(executor: SubprocessExecutor) -> None:
    source = """
    from custodes import ensures, requires

    @requires("len(xs) <= 4")
    @ensures("implies(len(xs) == 0, result == 0)")
    def inverse_sum(xs: list[int]) -> int:
        total = 0
        for x in xs:
            total += 100 // x
        return total
    """

    def inverse_sum(xs: list[int]) -> int:
        total = 0
        for x in xs:
            total += 100 // x
        return total

    unit, report = verify(source, executor)
    assert report.status is VerificationStatus.VIOLATED
    assert report.mode is AnalysisMode.DYNAMIC
    witness = report.counterexample
    assert witness is not None
    _, violating = oracle_violations(unit, CONFIG, inverse_sum)
    assert witness.inputs == expected_minimal(violating) == {"xs": [0]}
    assert witness.outputs == {}
    assert report.failing_clauses == []
    assert witness.note is not None
    assert "ZeroDivisionError" in witness.note
    finding = only(report, FindingKind.IMPL_VIOLATION)
    assert "raises" in finding.message
    assert "ZeroDivisionError" in finding.message


def test_dynamic_return_of_the_wrong_type_is_a_violation(executor: SubprocessExecutor) -> None:
    source = """
    from custodes import requires

    @requires("n >= 0")
    @requires("n <= 5")
    def first_even(n: int) -> int:
        for k in range(1, n):
            if k % 2 == 0:
                return k
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VIOLATED
    witness = report.counterexample
    assert witness is not None
    assert witness.inputs == {"n": 0}
    assert witness.outputs == {"result": None}
    finding = only(report, FindingKind.IMPL_VIOLATION)
    assert "None" in finding.message
    assert "int" in finding.message


def test_dynamic_timeout_is_a_violation() -> None:
    source = """
    from custodes import ensures, requires

    @requires("n >= 0")
    @requires("n <= 3")
    @ensures("result == n")
    def spin(n: int) -> int:
        while n == 2:
            pass
        return n
    """
    quick = SubprocessExecutor(AuditConfig(exec_timeout_s=0.5))
    _, report = verify(source, quick)
    assert report.status is VerificationStatus.VIOLATED
    witness = report.counterexample
    assert witness is not None
    assert witness.inputs == {"n": 2}
    assert witness.outputs == {}
    assert witness.note is not None
    assert "time" in witness.note


def test_module_that_cannot_load_is_unknown_not_violated(executor: SubprocessExecutor) -> None:
    source = """
    from custodes import ensures, requires

    @requires("n >= 0")
    @requires("n <= 3")
    @ensures("result == n")
    def echo(n: int) -> int:
        for _ in range(1):
            pass
        return n

    raise RuntimeError("this module cannot be imported")
    """
    _, report = verify(source, executor)
    # Nothing ran: the import failure says nothing about `echo` on any input.
    assert report.status is VerificationStatus.UNKNOWN
    assert report.samples_tested == 0
    unverified = only(report, FindingKind.IMPL_UNVERIFIED)
    assert "could not be loaded" in unverified.message
    assert "RuntimeError" in unverified.message


def test_symbolic_verdict_does_not_need_an_importable_module(
    executor: SubprocessExecutor,
) -> None:
    source = """
    from custodes import ensures, requires

    @requires("x >= 0")
    @ensures("result >= 0")
    def negate(x: int) -> int:
        return -x

    raise RuntimeError("this module cannot be imported")
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VIOLATED
    witness = report.counterexample
    assert witness is not None
    assert witness.inputs == {"x": 1}
    # The replay could not run; that is not a disagreement.
    assert witness.replayed is False
    assert witness.replay_matches is None
    assert witness.note is not None
    assert "could not be loaded" in witness.note
    assert FindingKind.WITNESS_REPLAY_MISMATCH not in kinds(report)


LIMITED_SPEC = """
from custodes import ensures, requires

@requires("n >= {low}")
@requires("n <= 3")
@ensures("forall('i', 0, n * 2000000, result >= 0)")
@ensures("result == n")
def count_up(n: int) -> int:
    total = 0
    while total < n:
        total += {step}
    return total
"""


def test_evaluation_limit_samples_are_inconclusive(executor: SubprocessExecutor) -> None:
    # The quantifier over n * 2_000_000 indices stops the evaluator for n >= 1.
    unit = unit_of(LIMITED_SPEC.format(low=0, step=1))
    with pytest.raises(EvaluationLimitError):
        clause_holds(unit.spec.postconditions[0], {"n": 1, "result": 1})
    report = verify_implementation(unit, CONFIG, executor)
    check_report_invariants(report)
    # Only n == 0 can be checked: bounded evidence from that sample alone.
    assert report.status is VerificationStatus.VERIFIED_BOUNDED
    assert report.samples_tested == 1
    assert report.fallback_reason is not None
    assert "3 sample" in report.fallback_reason
    fallback = only(report, FindingKind.SYMBOLIC_FALLBACK)
    assert fallback.details["inconclusive_samples"] == 3
    assert report.samples_inconclusive == 3


def test_all_samples_inconclusive_is_unknown(executor: SubprocessExecutor) -> None:
    _, report = verify(LIMITED_SPEC.format(low=1, step=1), executor)
    assert report.status is VerificationStatus.UNKNOWN
    assert report.samples_tested == 0
    assert report.samples_inconclusive >= 1
    unverified = only(report, FindingKind.IMPL_UNVERIFIED)
    assert "inconclusive" in unverified.message


def test_violation_wins_over_inconclusive_samples(executor: SubprocessExecutor) -> None:
    # step 2 overshoots odd n: `result == n` fails there even though the quantified
    # clause cannot be evaluated.
    _, report = verify(LIMITED_SPEC.format(low=1, step=2), executor)
    assert report.status is VerificationStatus.VIOLATED
    assert report.counterexample is not None
    assert report.counterexample.inputs == {"n": 1}
    assert report.failing_clauses == ["result == n"]


def with_smtlib_postcondition(unit: FunctionUnit, source: str) -> FunctionUnit:
    """``unit`` with its postconditions replaced by one SMT-LIB2 clause."""
    clause = Clause(kind=ClauseKind.ENSURES, source=source, language=ClauseLanguage.SMTLIB)
    spec = unit.spec.model_copy(update={"postconditions": [clause]})
    return unit.model_copy(update={"spec": spec})


def test_smtlib_postcondition_with_a_python_implementation(executor: SubprocessExecutor) -> None:
    symbolic = unit_of(
        """
        from custodes import requires

        @requires("x >= 0")
        def negate(x: int) -> int:
            return -x
        """
    )
    report = verify_implementation(
        with_smtlib_postcondition(symbolic, "(>= result 0)"), CONFIG, executor
    )
    check_report_invariants(report)
    # Z3 decides it; the replay runs but cannot evaluate an SMT-LIB clause in Python.
    assert report.status is VerificationStatus.VIOLATED
    assert report.failing_clauses == ["(>= result 0)"]
    witness = report.counterexample
    assert witness is not None
    assert witness.inputs == {"x": 1}
    assert witness.outputs == {"result": -1}
    assert witness.replayed is True
    assert witness.replay_matches is None
    assert witness.note is not None
    assert "SMT-LIB" in witness.note
    dynamic = unit_of(
        """
        from custodes import requires

        @requires("x >= 0")
        @requires("x <= 3")
        def copy(x: int) -> int:
            for _ in range(1):
                pass
            return x
        """
    )
    report = verify_implementation(
        with_smtlib_postcondition(dynamic, "(>= result 0)"), CONFIG, executor
    )
    check_report_invariants(report)
    # No sample can be checked concretely: unknown, never a pass.
    assert report.status is VerificationStatus.UNKNOWN
    assert "inconclusive" in only(report, FindingKind.IMPL_UNVERIFIED).message


def test_no_valid_inputs_is_unknown(executor: SubprocessExecutor) -> None:
    source = """
    from custodes import ensures, requires

    @requires("x > 0")
    @requires("x < 0")
    @ensures("result == x")
    def impossible(x: int) -> int:
        while x > 100:
            x -= 1
        return x
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.UNKNOWN
    assert report.mode is AnalysisMode.DYNAMIC
    assert report.samples_tested == 0
    unverified = only(report, FindingKind.IMPL_UNVERIFIED)
    assert "no valid inputs found" in unverified.message


# ---------------------------------------------------------------------------
# Unknown symbolic queries
# ---------------------------------------------------------------------------


def test_unknown_query_falls_back_and_is_never_proven(executor: SubprocessExecutor) -> None:
    source = f"""
    from custodes import ensures, requires

    @requires("x > 1")
    @requires("y > 1")
    @ensures("result != {SEMIPRIME}")
    def product(x: int, y: int) -> int:
        return x * y
    """
    config = AuditConfig(timeout_ms=50)
    _, report = verify(source, executor, config)
    # The function is in fact wrong (x = 1000000007, y = 1000000009), which no
    # sample finds: the honest verdict is "bounded", never "proven".
    assert report.status is VerificationStatus.VERIFIED_BOUNDED
    assert report.mode is AnalysisMode.DYNAMIC
    assert report.samples_tested > 0
    unknown = only(report, FindingKind.SOLVER_UNKNOWN)
    assert unknown.severity is Severity.WARNING
    assert unknown.solver_status is SolverStatus.UNKNOWN
    assert report.fallback_reason is not None
    assert "unknown" in report.fallback_reason
    assert FindingKind.SYMBOLIC_FALLBACK not in kinds(report)


def test_unknown_query_then_dynamic_violation(executor: SubprocessExecutor) -> None:
    # Whether the factoring branch raises is `unknown`; the dynamic run then finds
    # that Python's 0.1 + 0.2 is not 0.3 (the real-number query is UNSAT).
    source = f"""
    from custodes import ensures, requires

    @requires("x > 1")
    @requires("y > 1")
    @ensures("result == 0.3")
    def tenths(x: int, y: int) -> float:
        if x * y == {SEMIPRIME}:
            raise ValueError("factored")
        return 0.1 + 0.2
    """

    def tenths(x: int, y: int) -> float:
        if x * y == SEMIPRIME:
            raise ValueError("factored")
        return 0.1 + 0.2

    config = AuditConfig(timeout_ms=50)
    unit, report = verify(source, executor, config)
    assert report.status is VerificationStatus.VIOLATED
    assert report.mode is AnalysisMode.DYNAMIC
    assert FindingKind.SOLVER_UNKNOWN in kinds(report)
    witness = report.counterexample
    assert witness is not None
    _, violating = oracle_violations(unit, config, tenths)
    assert witness.inputs == expected_minimal(violating) == {"x": 2, "y": 2}
    assert witness.outputs == {"result": 0.1 + 0.2}
    assert report.failing_clauses == ["result == 0.3"]


# ---------------------------------------------------------------------------
# Floats and witness replay
# ---------------------------------------------------------------------------


def test_float_function_is_proven_under_the_real_abstraction(
    executor: SubprocessExecutor,
) -> None:
    source = """
    from custodes import ensures

    @ensures("min(a, b) <= result")
    @ensures("result <= max(a, b)")
    def midpoint(a: float, b: float) -> float:
        return (a + b) / 2
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VERIFIED_PROVEN
    assert kinds(report) == [FindingKind.FLOAT_ABSTRACTION]
    assert only(report, FindingKind.FLOAT_ABSTRACTION).severity is Severity.INFO


HALF_OF_AN_INT = """
from custodes import ensures, requires

@requires("x >= 0")
REQUIRE_BOUND
@ensures("result == x * 0.5")
def half(x: int) -> float:
    return x / 2
"""


def test_a_violation_at_an_int_beyond_the_float_range_says_so_and_how_to_bound_it(
    executor: SubprocessExecutor,
) -> None:
    """REG-FLOAT-SPEC-OVERFLOW-DOCS: ``x * 0.5`` raises OverflowError for an ``int`` ``x``
    of magnitude 2**1024 - 2**970 or more, so the unbounded contract is violated there
    (genuinely); the finding names the cause and the fix, and a bound restores the proof."""
    from custodes.ir.z3_encoder import FLOAT_OVERFLOW

    _, report = verify(HALF_OF_AN_INT.replace("REQUIRE_BOUND\n", ""), executor)
    assert report.status is VerificationStatus.VIOLATED
    witness = report.counterexample
    assert witness is not None
    x = witness.inputs["x"]
    assert isinstance(x, int)
    assert x >= FLOAT_OVERFLOW
    with pytest.raises(OverflowError):
        float(x)
    violation = only(report, FindingKind.IMPL_VIOLATION)
    assert "The input `x` is beyond the range of `float` (magnitude at least 2**1024 - 2**970)" in (
        violation.message
    )
    assert "bound it with a precondition (for example `abs(x) <= 10**15`)" in violation.message
    assert violation.details["beyond_float_range"] == ["x"]
    note = only(report, FindingKind.FLOAT_ABSTRACTION).message
    assert "rounding, overflow, inf and nan are not modelled" not in note
    assert "of float overflow only the OverflowError of converting an `int`" in note
    _, bounded = verify(
        HALF_OF_AN_INT.replace("REQUIRE_BOUND", '@requires("x <= 10**15")'), executor
    )
    assert bounded.status is VerificationStatus.VERIFIED_PROVEN
    assert FindingKind.IMPL_VIOLATION not in kinds(bounded)


def test_a_proof_about_strings_states_the_string_abstraction(
    executor: SubprocessExecutor,
) -> None:
    """Z3 strings end at U+2FFFF, so ``f("\\U00030000")`` (False in Python) is outside the proof."""
    source = """
    from custodes import ensures, requires

    @requires("len(s) == 1")
    @ensures("result")
    def at_most_top(s: str) -> bool:
        return s <= "\\U0002FFFF"
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VERIFIED_PROVEN
    assert kinds(report) == [FindingKind.STRING_ABSTRACTION]
    finding = only(report, FindingKind.STRING_ABSTRACTION)
    assert finding.severity is Severity.INFO
    assert "U+2FFFF" in finding.message
    assert "at_most_top" in finding.message


def test_an_integer_proof_has_no_string_abstraction_notice(executor: SubprocessExecutor) -> None:
    source = """
    from custodes import ensures

    @ensures("result == x + 1")
    def inc(x: int) -> int:
        return x + 1
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VERIFIED_PROVEN
    assert kinds(report) == []


THIRD = """
from custodes import ensures, requires

@requires("amount >= 0.0")
@ensures("result * 3 == amount")
def third(amount: float) -> float:
    return amount / 3
"""


def test_a_proof_over_the_real_abstraction_that_python_floats_break_is_a_violation(
    executor: SubprocessExecutor,
) -> None:
    """Over the reals ``amount / 3 * 3 == amount``; with floats ``0.9 / 3 * 3 != 0.9``.

    Both symbolic queries are UNSAT, so this used to be ``VERIFIED_PROVEN`` (and
    the CI gate passed with only a FLOAT_ABSTRACTION notice).  The cross-check
    runs the implementation and Python, the reference semantics, decides.
    """
    unit, report = verify(THIRD, executor)
    assert report.status is VerificationStatus.VIOLATED
    assert report.mode is AnalysisMode.DYNAMIC
    assert report.failing_clauses == ["result * 3 == amount"]
    witness = report.counterexample
    assert witness is not None
    amount = witness.inputs["amount"]
    assert isinstance(amount, float)
    # The counterexample is genuine and reproducible in plain Python.
    assert all_hold(unit.spec.preconditions, {"amount": amount})
    assert witness.outputs == {"result": amount / 3}
    assert amount / 3 * 3 != amount
    assert not all_hold(unit.spec.postconditions, {"amount": amount, "result": amount / 3})
    contradicted = only(report, FindingKind.PROOF_CONTRADICTED)
    assert "Z3 proved" in contradicted.message
    assert "ADR 0004" in contradicted.message
    assert "IEEE 754" in contradicted.message
    assert contradicted.details["abstraction"] == "float -> Real"
    assert contradicted.details["symbolic_verdict"] == "verified_proven"
    assert contradicted.details["counterexample"] == {"amount": amount}
    violation = only(report, FindingKind.IMPL_VIOLATION)
    assert violation.details["symbolic_verdict"] == "verified_proven"
    assert violation.details["outcome"] == "ok"
    assert "cross-check Z3's proof" in violation.message
    assert report.fallback_reason is not None
    assert "contradicts" in report.fallback_reason
    assert report.samples_tested == CROSS_CHECK_SAMPLES
    # Deterministic: the same report again.
    assert verify(THIRD, executor)[1] == report


def test_a_proof_is_cross_checked_on_sampled_inputs(executor: SubprocessExecutor) -> None:
    source = """
    from custodes import ensures

    @ensures("result == x + 1")
    def inc(x: int) -> int:
        return x + 1
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VERIFIED_PROVEN
    assert report.cross_check_samples == CROSS_CHECK_SAMPLES
    assert kinds(report) == []
    small = AuditConfig(timeout_ms=10_000, dynamic_samples=7)
    _, fewer = verify(source, executor, small)
    assert fewer.cross_check_samples == 7


def test_a_proof_contradicted_without_an_abstraction_says_the_model_does_not_match(
    executor: SubprocessExecutor,
) -> None:
    """The module rebinds `inc` at import in a way the static checks do not see."""
    source = """
    import importlib

    from custodes import ensures

    @ensures("result == x + 1")
    def inc(x: int) -> int:
        return x + 1

    def _other(x: int) -> int:
        return x + 2

    importlib.import_module(__name__).inc = _other
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VIOLATED
    assert report.mode is AnalysisMode.DYNAMIC
    witness = report.counterexample
    assert witness is not None
    assert witness.inputs == {"x": 0}
    assert witness.outputs == {"result": 2}
    contradicted = only(report, FindingKind.PROOF_CONTRADICTED)
    assert contradicted.details["abstraction"] is None
    assert "does not match what Python runs" in contradicted.message
    assert FindingKind.FLOAT_ABSTRACTION not in kinds(report)


def test_a_proved_call_that_does_not_finish_in_time_contradicts_the_proof() -> None:
    """Under the dynamic-mode rules a call past the per-call limit is a violation."""
    source = """
    import importlib

    from custodes import ensures

    @ensures("result == x + 1")
    def inc(x: int) -> int:
        return x + 1

    def _spin(x: int) -> int:
        while True:
            pass

    importlib.import_module(__name__).inc = _spin
    """
    config = AuditConfig(timeout_ms=10_000, dynamic_samples=2, exec_timeout_s=0.5)
    _, report = verify(source, SubprocessExecutor(config), config)
    assert report.status is VerificationStatus.VIOLATED
    contradicted = only(report, FindingKind.PROOF_CONTRADICTED)
    assert "does not return within the per-call time limit" in contradicted.message
    assert contradicted.details["abstraction"] is None
    assert only(report, FindingKind.IMPL_VIOLATION).details["outcome"] == "timeout"


def test_a_proof_whose_module_cannot_load_is_kept_and_says_it_was_not_cross_checked(
    executor: SubprocessExecutor,
) -> None:
    source = """
    from custodes import ensures, requires

    @requires("x >= 0")
    @ensures("result >= 0")
    def double(x: int) -> int:
        return 2 * x

    raise RuntimeError("this module cannot be imported")
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VERIFIED_PROVEN
    assert report.mode is AnalysisMode.SYMBOLIC
    assert report.cross_check_samples == 0
    unchecked = only(report, FindingKind.PROOF_UNCHECKED)
    assert unchecked.severity is Severity.INFO
    assert "could not be loaded" in unchecked.message
    assert "RuntimeError" in unchecked.message
    assert "symbolic proof alone" in unchecked.message


def test_float_counterexample_replays(executor: SubprocessExecutor) -> None:
    source = """
    from custodes import ensures

    @ensures("result * 2.0 == x")
    def half(x: float) -> float:
        return x / 3.0
    """
    unit, report = verify(source, executor)
    assert report.status is VerificationStatus.VIOLATED
    assert report.mode is AnalysisMode.SYMBOLIC
    witness = report.counterexample
    assert witness is not None
    x = witness.inputs["x"]
    assert isinstance(x, float)
    assert x != 0.0
    assert witness.replayed is True
    assert witness.replay_matches is True
    assert not all_hold(unit.spec.postconditions, {"x": x, "result": x / 3.0})
    assert FindingKind.FLOAT_ABSTRACTION in kinds(report)
    assert FindingKind.WITNESS_REPLAY_MISMATCH not in kinds(report)


def test_float_replay_mismatch_keeps_the_symbolic_verdict(executor: SubprocessExecutor) -> None:
    # Over the reals 0.1 + 0.2 == 0.3 != 0.30000000000000004; in Python they are equal.
    source = """
    from custodes import ensures, requires

    @requires("x == 0.1")
    @ensures("result == 0.30000000000000004")
    def add_fifth(x: float) -> float:
        return x + 0.2
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VIOLATED
    assert report.mode is AnalysisMode.SYMBOLIC
    witness = report.counterexample
    assert witness is not None
    assert witness.inputs == {"x": 0.1}
    assert witness.replayed is True
    assert witness.replay_matches is False
    mismatch = only(report, FindingKind.WITNESS_REPLAY_MISMATCH)
    assert mismatch.severity is Severity.WARNING
    assert "ADR 0004" in mismatch.message
    assert "exact_model_values" in mismatch.details


# ---------------------------------------------------------------------------
# Not applicable, locations, determinism
# ---------------------------------------------------------------------------


def test_smtlib_unit_is_not_applicable(executor: SubprocessExecutor) -> None:
    units = load_smtlib_source((FIXTURES / "smt_withdraw.smt2").read_text(encoding="utf-8"))
    assert len(units) == 1
    assert units[0].implementation is None
    report = verify_implementation(units[0], CONFIG, executor)
    check_report_invariants(report)
    assert report.status is VerificationStatus.NOT_APPLICABLE
    assert report.function == "withdraw"
    assert report.mode is None
    assert report.findings == []
    assert not report.verified


def test_violation_location_points_at_the_def(tmp_path: Path, executor: SubprocessExecutor) -> None:
    path = tmp_path / "bank.py"
    source = textwrap.dedent(BUGGY_WITHDRAW)
    path.write_text(source, encoding="utf-8")
    _, report = verify(BUGGY_WITHDRAW, executor, origin=str(path))
    finding = only(report, FindingKind.IMPL_VIOLATION)
    assert finding.location is not None
    assert finding.location.path == str(path)
    assert (
        finding.location.line
        == source.splitlines().index("def withdraw(balance: int, amount: int) -> int:") + 1
    )
    # Executed from its own directory, the replay still agrees.
    assert finding.witness is not None
    assert finding.witness.replay_matches is True


def test_reports_are_deterministic(executor: SubprocessExecutor) -> None:
    for source in (BUGGY_WITHDRAW, BUGGY_TRIANGLE):
        unit = unit_of(source)
        first = verify_implementation(unit, CONFIG, executor)
        second = verify_implementation(unit, CONFIG, executor)
        assert first.model_dump_json() == second.model_dump_json()


# ---------------------------------------------------------------------------
# Regressions from the adversarial review
# ---------------------------------------------------------------------------


def test_list_iadd_through_an_alias_is_a_real_violation(executor: SubprocessExecutor) -> None:
    """E4-ALIAS-IADD: `merged += b` extends `a` too; this used to be VERIFIED_PROVEN."""
    source = """
    from custodes import ensures

    @ensures("result == len(a)")
    def count_after_merge(a: list[int], b: list[int]) -> int:
        merged = a
        merged += b
        return len(a)
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VIOLATED
    assert report.mode is AnalysisMode.SYMBOLIC
    witness = report.counterexample
    assert witness is not None
    a, b = witness.inputs["a"], witness.inputs["b"]
    assert isinstance(a, list)
    assert isinstance(b, list)
    assert len(b) > 0
    assert witness.outputs == {"result": len(a) + len(b)}
    assert witness.replayed is True
    assert witness.replay_matches is True
    assert FindingKind.WITNESS_REPLAY_MISMATCH not in kinds(report)


def test_list_iadd_through_an_alias_is_proven_when_correct(executor: SubprocessExecutor) -> None:
    """The reverse case used to be a false VIOLATED with a non-replaying counterexample."""
    source = """
    from custodes import ensures

    @ensures("result == 2 * len(xs)")
    def doubled_length(xs: list[int]) -> int:
        ys = xs
        ys += xs
        return len(xs)
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VERIFIED_PROVEN
    assert report.findings == []


def test_returning_a_parameter_extended_through_an_alias(executor: SubprocessExecutor) -> None:
    source = """
    from custodes import ensures, requires

    @requires("len(xs) > 0")
    @ensures("result == xs")
    def same(xs: list[int]) -> list[int]:
        ys = xs
        ys += ys
        return xs
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VIOLATED
    witness = report.counterexample
    assert witness is not None
    xs = witness.inputs["xs"]
    assert isinstance(xs, list)
    assert witness.outputs == {"result": xs + xs}
    assert witness.replay_matches is True


def test_constant_a_later_star_import_may_rebind_is_not_inlined(
    executor: SubprocessExecutor,
) -> None:
    """E4-STAR-IMPORT-REBIND: `from math import *` rebinds `pi`; the real f(1) is a float."""
    source = """
    from custodes import ensures

    pi = 3
    from math import *

    @ensures("result == 3 * x")
    def triple(x: int) -> int:
        return pi * x
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VIOLATED
    assert report.mode is AnalysisMode.DYNAMIC
    witness = report.counterexample
    assert witness is not None
    assert isinstance(witness.outputs["result"], float)


def test_function_a_later_star_import_may_rebind_is_not_proven(
    executor: SubprocessExecutor,
) -> None:
    """E4-STAR-IMPORT-REBIND: `from math import *` replaces `floor` after its definition."""
    source = """
    from custodes import ensures

    @ensures("result == x + 1")
    def floor(x: int) -> int:
        return x + 1

    from math import *
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VIOLATED
    assert report.mode is AnalysisMode.DYNAMIC
    fallback = only(report, FindingKind.SYMBOLIC_FALLBACK)
    assert "import *" in fallback.message
    witness = report.counterexample
    assert witness is not None
    # The sandbox calls `floor(x=...)`, which is now math.floor: it takes no keywords.
    assert witness.note is not None
    assert "TypeError" in witness.note


SLOW_SOURCE = """
import time
from custodes import requires, ensures

@requires("n >= 0")
@ensures("result == n")
def ident(n: int) -> int:
    for _ in range(1):  # a loop: dynamic mode
        time.sleep(0.3)  # well inside the per-call limit
    return n
"""


def test_a_correct_but_slow_function_is_not_reported_as_raising() -> None:
    """F1: the worker's wall-clock limit used to turn every sample into "raises"."""
    config = CONFIG.model_copy(
        update={"exec_timeout_s": 2.0, "exec_total_timeout_s": 4.0, "dynamic_samples": 30}
    )
    _, report = verify(SLOW_SOURCE, SubprocessExecutor(config), config)
    assert report.status is VerificationStatus.VERIFIED_BOUNDED, report.findings
    assert FindingKind.IMPL_VIOLATION not in kinds(report)
    assert 1 <= report.samples_tested < 30
    assert report.fallback_reason is not None
    assert "of the 30 sampled inputs were not run to completion" in report.fallback_reason
    assert "wall-clock limit of 4 s" in report.fallback_reason
    assert report.samples_tested + report.samples_not_run == 30
    assert report.samples_not_run >= 1


def test_a_slow_function_none_of_whose_samples_finish_is_unknown() -> None:
    config = CONFIG.model_copy(
        update={"exec_timeout_s": 10.0, "exec_total_timeout_s": 3.0, "dynamic_samples": 5}
    )
    slower = SLOW_SOURCE.replace("time.sleep(0.3)", "time.sleep(5)")
    _, report = verify(slower, SubprocessExecutor(config), config)
    assert report.status is VerificationStatus.UNKNOWN
    assert report.samples_tested == 0
    unverified = only(report, FindingKind.IMPL_UNVERIFIED)
    assert "none of the 5 sampled inputs ran to completion" in unverified.message
    assert report.samples_not_run == 5


def test_a_stall_is_a_violation_on_the_input_that_stalled() -> None:
    """F2: a call stuck in C code used to be reported on the smallest sample (n=0)."""
    source = """
    from custodes import requires, ensures

    @requires("0 <= n <= 20")
    @ensures("result == n")
    def ident(n: int) -> int:
        for _ in range(1):  # a loop: dynamic mode
            if n == 13:
                sum(range(10 ** 13))  # C code: SIGALRM cannot interrupt it
        return n
    """
    config = CONFIG.model_copy(update={"exec_timeout_s": 0.5, "dynamic_samples": 21})
    _, report = verify(source, SubprocessExecutor(config), config)
    assert report.status is VerificationStatus.VIOLATED
    witness = report.counterexample
    assert witness is not None
    assert witness.inputs == {"n": 13}
    violation = only(report, FindingKind.IMPL_VIOLATION)
    assert violation.details["violating_samples"] == 1
    assert violation.details["outcome"] == "timeout"
    assert "could not be interrupted" in violation.message


def test_a_module_whose_import_never_finishes_reports_that_no_input_ran() -> None:
    """MCP-8: the fallback finding said "it was run on 6 sampled valid inputs" though none ran."""
    source = """
    from custodes import requires, ensures

    @requires("0 <= n <= 5")
    @ensures("result == n")
    def ident(n: int) -> int:
        for _ in range(1):  # a loop: dynamic mode
            pass
        return n

    while True:  # the module never finishes importing
        pass
    """
    config = CONFIG.model_copy(update={"exec_total_timeout_s": 2.0, "dynamic_samples": 6})
    _, report = verify(source, SubprocessExecutor(config), config)
    assert report.status is VerificationStatus.UNKNOWN
    assert (report.samples_tested, report.samples_not_run) == (0, 6)
    unverified = only(report, FindingKind.IMPL_UNVERIFIED)
    assert "could not be loaded" in unverified.message
    fallback = only(report, FindingKind.SYMBOLIC_FALLBACK)
    assert "it was run on" not in fallback.message
    assert "no sampled input ran to completion" in fallback.message
    assert "could not be loaded" in fallback.message
    assert (fallback.details["samples"], fallback.details["not_run_samples"]) == (0, 6)
    assert report.fallback_reason is not None
    assert "6 of the 6 sampled inputs were not run to completion" in report.fallback_reason


def test_a_module_whose_import_crashes_the_worker_is_unknown(
    executor: SubprocessExecutor,
) -> None:
    source = """
    import os
    from custodes import requires, ensures

    os._exit(3)

    @requires("n >= 0")
    @ensures("result == n")
    def ident(n: int) -> int:
        for _ in range(1):
            pass
        return n
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.UNKNOWN
    unverified = only(report, FindingKind.IMPL_UNVERIFIED)
    assert "could not be loaded" in unverified.message
    assert "worker crashed: exit code 3" in unverified.message


# ---------------------------------------------------------------------------
# Disclosure of the float abstraction for discarded expressions, int -> float
# overflow, and list parameters that may be one object
# ---------------------------------------------------------------------------


def test_a_discarded_float_expression_states_the_float_abstraction(
    executor: SubprocessExecutor,
) -> None:
    """ENG4-UNDISCLOSED-FLOAT-OVERFLOW: no Real term is left, the verdict still rests on it."""
    source = """
    from custodes import ensures

    @ensures("result == a")
    def f(a: int) -> int:
        scale = 0.5 * 3
        return a
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VERIFIED_PROVEN
    assert kinds(report) == [FindingKind.FLOAT_ABSTRACTION]


@pytest.mark.parametrize("statement", ["float(a)", "half = a * 0.5"])
def test_a_discarded_int_to_float_conversion_that_overflows_is_a_violation(
    statement: str, executor: SubprocessExecutor
) -> None:
    """Python raises OverflowError converting |a| >= 2**1024 - 2**970 to float."""
    source = f"""
    from custodes import ensures

    @ensures("result == a")
    def f(a: int) -> int:
        {statement}
        return a
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VIOLATED
    assert report.mode is AnalysisMode.SYMBOLIC
    witness = report.counterexample
    assert witness is not None
    a = witness.inputs["a"]
    assert isinstance(a, int)
    assert abs(a) >= 2**1024 - 2**970
    assert witness.replayed is True
    assert witness.replay_matches is True
    assert FindingKind.FLOAT_ABSTRACTION in kinds(report)
    assert FindingKind.WITNESS_REPLAY_MISMATCH not in kinds(report)


def test_a_violation_that_needs_one_list_for_two_parameters_says_so(
    executor: SubprocessExecutor,
) -> None:
    """ENG4-PARAM-ALIASING: `extend_and_count(a, a)` returns 2 * len(a)."""
    source = """
    from custodes import ensures

    @ensures("result == len(ys)")
    def extend_and_count(xs: list[int], ys: list[int]) -> int:
        xs += ys
        return len(ys)
    """
    unit, report = verify(source, executor)
    assert report.status is VerificationStatus.VIOLATED
    assert report.mode is AnalysisMode.SYMBOLIC
    witness = report.counterexample
    assert witness is not None
    xs, ys = witness.inputs["xs"], witness.inputs["ys"]
    assert xs == ys
    assert isinstance(ys, list)
    assert len(ys) > 0
    assert witness.replayed is False
    assert witness.note is not None
    assert "with `xs` and `ys` the same list object" in witness.note
    violation = only(report, FindingKind.IMPL_VIOLATION)
    assert violation.details["aliased_parameters"] == [["xs", "ys"]]
    assert "the same list object" in violation.message
    assert FindingKind.WITNESS_REPLAY_MISMATCH not in kinds(report)
    # What Python does for that call:
    shared = list(ys)
    assert not all_hold(
        unit.spec.postconditions,
        {"xs": list(ys), "ys": list(ys), "result": unit_result(shared)},
    )


def unit_result(shared: list[int]) -> int:
    """``extend_and_count(shared, shared)`` as Python runs it."""
    xs = ys = shared
    xs += ys
    return len(ys)


def test_possible_aliasing_of_list_parameters_still_allows_a_proof(
    executor: SubprocessExecutor,
) -> None:
    source = """
    from custodes import ensures

    @ensures("result == len(xs) + len(ys)")
    def merged_length(xs: list[int], ys: list[int]) -> int:
        xs += ys
        return len(xs)
    """
    _, report = verify(source, executor)
    assert report.status is VerificationStatus.VERIFIED_PROVEN
    assert kinds(report) == []
