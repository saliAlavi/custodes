"""Tests for Engine 1, :func:`custodes.engines.vacuity.audit_vacuity` (SPECS.md §6, ADR 0002).

Every verdict here comes from real Z3 queries (through
:func:`custodes.engines.search.search`), and every witness is checked
independently with the concrete evaluator (:mod:`custodes.ir.evaluator`), the
reference for Python semantics.  The precondition checks are additionally
compared against brute-force enumeration over a bounded domain (Hypothesis,
derandomised).

Layout:

* one section per check (1 vacuous precondition ... 6 partial clause), each with
  positive and negative cases;
* the SPECS.md §4 ``withdraw`` spec (Python and SMT-LIB);
* quantified ``str`` / ``list[int]`` specs (the maximum spec must be clean thanks
  to the bounded retry; a weak sortedness spec is under-specified);
* cross-cutting behaviour: check order and early halt, ``unknown`` handling,
  float abstraction and witness replay, locations, determinism.
"""

from __future__ import annotations

import itertools
import os
import subprocess
import sys
from collections.abc import Sequence
from typing import Any

import pytest
from hypothesis import event, given, settings
from hypothesis import strategies as st

from custodes.config import AuditConfig
from custodes.engines.vacuity import (
    CHECK_TAUTOLOGICAL_POSTCONDITION,
    CHECK_UNDERSPECIFIED_OUTPUT,
    CHECK_UNSATISFIABLE_SPEC,
    CHECK_VACUOUS_PRECONDITION,
    audit_vacuity,
    partial_check_name,
    redundancy_check_name,
)
from custodes.errors import EvaluationError, EvaluationLimitError
from custodes.ir.evaluator import all_hold, clause_holds, evaluate
from custodes.ir.parser import ClauseSource, build_spec
from custodes.ir.schema import (
    BOOL,
    INT,
    REAL,
    STR,
    Clause,
    ClauseKind,
    ClauseLanguage,
    Param,
    SourceSpan,
    SpecIR,
    SpecMeta,
    seq_of,
)
from custodes.reporting.models import (
    Finding,
    FindingKind,
    Severity,
    SolverStatus,
    SourceLocation,
    VacuityReport,
)

CONFIG = AuditConfig(timeout_ms=10_000)
INT_LIST = seq_of(INT)
X = [Param(name="x", type=INT)]
XY = [Param(name="x", type=INT), Param(name="y", type=INT)]
AB = [Param(name="a", type=INT), Param(name="b", type=INT)]
XS = [Param(name="xs", type=INT_LIST)]
MAXIMUM = [
    "forall('i', 0, len(xs), result >= xs[i])",
    "exists('i', 0, len(xs), result == xs[i])",
]
SEMIPRIME = 1_000_000_007 * 1_000_000_009

PRE = ClauseKind.REQUIRES
POST = ClauseKind.ENSURES


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def audit(spec: SpecIR, config: AuditConfig = CONFIG) -> VacuityReport:
    return audit_vacuity(spec, config)


def kinds(report: VacuityReport) -> list[FindingKind]:
    return [f.kind for f in report.findings]


def only(report: VacuityReport, kind: FindingKind) -> Finding:
    """The single finding of ``kind`` (fails if there is not exactly one)."""
    found = [f for f in report.findings if f.kind is kind]
    assert len(found) == 1, report.findings
    return found[0]


def of_kind(report: VacuityReport, kind: FindingKind) -> list[Finding]:
    return [f for f in report.findings if f.kind is kind]


def names(report: VacuityReport) -> list[str]:
    return [c.name for c in report.checks]


def status(report: VacuityReport, name: str) -> SolverStatus:
    matching = [c.status for c in report.checks if c.name == name]
    assert len(matching) == 1, (name, report.checks)
    return matching[0]


def assert_no_unknown(report: VacuityReport) -> None:
    assert FindingKind.SOLVER_UNKNOWN not in kinds(report), report.findings
    assert all(c.status is not SolverStatus.UNKNOWN for c in report.checks), report.checks


def raises_in_python(clause: Clause, env: dict[str, Any]) -> bool:
    """True iff evaluating ``clause`` raises (an evaluation error, not a resource limit)."""
    assert clause.expr is not None
    try:
        evaluate(clause.expr, env)
    except EvaluationLimitError:
        raise
    except EvaluationError:
        return True
    return False


def smt(kind: ClauseKind, source: str, line: int | None = None) -> Clause:
    location = SourceSpan(path="spec.smt2", line=line) if line is not None else None
    return Clause(kind=kind, source=source, language=ClauseLanguage.SMTLIB, location=location)


def withdraw_python() -> SpecIR:
    return build_spec(
        "withdraw",
        [Param(name="balance", type=INT), Param(name="amount", type=INT)],
        INT,
        requires=["balance >= 0", "amount > 0"],
        ensures=[
            "result >= 0",
            "implies(amount <= balance, result == balance - amount)",
            "implies(amount > balance, result == balance)",
        ],
    )


def withdraw_smtlib() -> SpecIR:
    return SpecIR(
        name="withdraw",
        params=[Param(name="balance", type=INT), Param(name="amount", type=INT)],
        return_type=INT,
        preconditions=[smt(PRE, "(>= balance 0)", 4), smt(PRE, "(> amount 0)", 5)],
        postconditions=[
            smt(POST, "(>= result 0)", 6),
            smt(POST, "(=> (<= amount balance) (= result (- balance amount)))", 7),
            smt(POST, "(=> (> amount balance) (= result balance))", 8),
        ],
    )


def max_spec(extra: Sequence[str] = ()) -> SpecIR:
    return build_spec("largest", XS, INT, requires=["len(xs) > 0"], ensures=[*MAXIMUM, *extra])


def without_timing(report: VacuityReport) -> dict[str, Any]:
    dumped = report.model_dump(mode="json")
    for check in dumped["checks"]:
        check.pop("elapsed_ms")
    return dumped


# ---------------------------------------------------------------------------
# 1. Vacuous precondition
# ---------------------------------------------------------------------------


def test_vacuous_preconditions_halt_with_a_minimal_conflicting_subset() -> None:
    spec = build_spec(
        "pick",
        X,
        INT,
        requires=[
            ClauseSource("x > 0", SourceSpan(path="m.py", line=3)),
            ClauseSource("x > 5", SourceSpan(path="m.py", line=4, column=4)),
            ClauseSource("x < 0", SourceSpan(path="m.py", line=5)),
        ],
        ensures=["result == x"],
    )
    report = audit(spec)
    assert report.halted_early
    assert report.gate_failure is FindingKind.VACUOUS_PRECONDITION
    assert [(c.name, c.status) for c in report.checks] == [
        (CHECK_VACUOUS_PRECONDITION, SolverStatus.UNSAT)
    ]
    finding = only(report, FindingKind.VACUOUS_PRECONDITION)
    assert finding.severity is Severity.CRITICAL
    assert finding.solver_status is SolverStatus.UNSAT
    assert finding.function == "pick"
    # Deletion-based minimisation drops `x > 0` (the other two still conflict).
    assert finding.details["conflicting_clauses"] == ["x > 5", "x < 0"]
    assert finding.details["conflicting_indices"] == [1, 2]
    assert finding.details["conflicting_lines"] == [4, 5]
    assert finding.details["minimal"] is True
    assert finding.details["domain_bounds_involved"] is False
    assert finding.clause == "x > 5; x < 0"
    assert finding.location == SourceLocation(path="m.py", line=4, column=5)
    assert "`x > 5` (line 4) and `x < 0` (line 5) contradict each other" in finding.message
    assert kinds(report) == [FindingKind.VACUOUS_PRECONDITION]
    # Minimality, independently: each clause of the subset is satisfiable on its own.
    assert clause_holds(spec.preconditions[1], {"x": 6})
    assert clause_holds(spec.preconditions[2], {"x": -1})


def test_a_single_unsatisfiable_precondition_is_reported_on_its_own() -> None:
    report = audit(build_spec("square", X, INT, requires=["x * x < 0"], ensures=["result == x"]))
    finding = only(report, FindingKind.VACUOUS_PRECONDITION)
    assert finding.details["conflicting_clauses"] == ["x * x < 0"]
    assert finding.clause == "x * x < 0"
    assert "unsatisfiable on its own" in finding.message


def test_satisfiable_preconditions_let_every_check_run() -> None:
    report = audit(build_spec("inc", X, INT, requires=["x > 0"], ensures=["result == x + 1"]))
    assert not report.halted_early
    assert report.findings == []
    assert names(report) == [
        CHECK_VACUOUS_PRECONDITION,
        CHECK_UNSATISFIABLE_SPEC,
        CHECK_TAUTOLOGICAL_POSTCONDITION,
        CHECK_UNDERSPECIFIED_OUTPUT,
    ]
    assert status(report, CHECK_VACUOUS_PRECONDITION) is SolverStatus.SAT


def test_domain_bounds_can_make_the_preconditions_vacuous() -> None:
    bounded = build_spec(
        "big",
        X,
        INT,
        requires=["x > 100"],
        ensures=["result == x"],
        meta=SpecMeta(domain_bounds={"x": (0, 10)}),
    )
    report = audit(bounded)
    assert report.halted_early
    finding = only(report, FindingKind.VACUOUS_PRECONDITION)
    assert finding.details["conflicting_clauses"] == ["x > 100"]
    assert finding.details["domain_bounds_involved"] is True
    assert finding.details["domain_bounds"] == {"x": [0, 10]}
    assert "domain_bounds (x in [0, 10])" in finding.message
    # Without the domain bounds the same precondition is satisfiable.
    unbounded = build_spec("big", X, INT, requires=["x > 100"], ensures=["result == x"])
    assert FindingKind.VACUOUS_PRECONDITION not in kinds(audit(unbounded))


def test_a_conflict_that_does_not_need_the_domain_says_so() -> None:
    spec = build_spec(
        "pick",
        X,
        INT,
        requires=["x > 3", "x < 2"],
        ensures=["result == x"],
        meta=SpecMeta(domain_bounds={"x": (0, 10)}),
    )
    finding = only(audit(spec), FindingKind.VACUOUS_PRECONDITION)
    assert finding.details["conflicting_clauses"] == ["x > 3", "x < 2"]
    assert finding.details["domain_bounds_involved"] is False


def test_empty_domain_bounds_alone_are_vacuous() -> None:
    # build_spec rejects lo > hi, so the SpecIR is built directly.
    spec = SpecIR(
        name="nothing",
        params=X,
        return_type=INT,
        meta=SpecMeta(domain_bounds={"x": (5, 1)}),
    )
    finding = only(audit(spec), FindingKind.VACUOUS_PRECONDITION)
    assert finding.details["conflicting_clauses"] == []
    assert finding.clause is None
    assert "domain_bounds (x in [5, 1]) admit no input" in finding.message


def test_domain_bounds_restrict_every_witness() -> None:
    spec = build_spec(
        "at_least",
        X,
        INT,
        ensures=["result >= x"],
        meta=SpecMeta(domain_bounds={"x": (5, 7)}),
    )
    witness = only(audit(spec), FindingKind.UNDERSPECIFIED_OUTPUT).witness
    assert witness is not None
    assert 5 <= witness.inputs["x"] <= 7


# ---------------------------------------------------------------------------
# 2. Unsatisfiable spec
# ---------------------------------------------------------------------------


def test_conflicting_postconditions_are_reported_with_a_minimal_subset() -> None:
    spec = build_spec(
        "between",
        X,
        INT,
        requires=["x >= 0"],
        ensures=[
            "result > x",
            ClauseSource("result < x", SourceSpan(path="m.py", line=9)),
            "result == 5",
        ],
    )
    report = audit(spec)
    assert not report.halted_early
    assert report.gate_failure is FindingKind.UNSATISFIABLE_SPEC
    finding = only(report, FindingKind.UNSATISFIABLE_SPEC)
    assert finding.severity is Severity.CRITICAL
    assert finding.solver_status is SolverStatus.UNSAT
    assert finding.details["conflicting_clauses"] == ["result > x", "result < x"]
    assert finding.details["conflicting_indices"] == [0, 1]
    assert finding.details["minimal"] is True
    assert finding.location == SourceLocation(path="m.py", line=9)
    assert "No implementation can meet this spec" in finding.message
    # The remaining checks still ran.
    assert status(report, CHECK_TAUTOLOGICAL_POSTCONDITION) is SolverStatus.SAT
    assert status(report, CHECK_UNDERSPECIFIED_OUTPUT) is SolverStatus.UNSAT
    # `result == 5` follows (vacuously) from the two conflicting clauses.
    redundant = only(report, FindingKind.REDUNDANT_CLAUSE)
    assert redundant.clause == "result == 5"
    assert redundant.details["vacuous"] is True
    assert "vacuously" in redundant.message


def test_postconditions_that_conflict_only_given_the_preconditions() -> None:
    spec = build_spec("pos", X, INT, requires=["x > 0"], ensures=["result == x", "result < 0"])
    finding = only(audit(spec), FindingKind.UNSATISFIABLE_SPEC)
    assert finding.details["conflicting_clauses"] == ["result == x", "result < 0"]
    # Without the precondition x = -1, result = -1 satisfies both.
    relaxed = build_spec("pos", X, INT, ensures=["result == x", "result < 0"])
    report = audit(relaxed)
    assert FindingKind.UNSATISFIABLE_SPEC not in kinds(report)
    assert status(report, CHECK_UNSATISFIABLE_SPEC) is SolverStatus.SAT


def test_a_single_unsatisfiable_postcondition() -> None:
    spec = build_spec("never", X, INT, ensures=["result * result < 0", "result == x"])
    finding = only(audit(spec), FindingKind.UNSATISFIABLE_SPEC)
    assert finding.details["conflicting_clauses"] == ["result * result < 0"]
    assert finding.clause == "result * result < 0"
    assert "cannot hold for any valid input" in finding.message


# ---------------------------------------------------------------------------
# 3. Tautological postcondition
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("requires", "ensures"),
    [
        ([], ["result == result"]),
        ([], ["implies(x > 0, x >= 0)"]),
        (["x > 0"], ["x >= 1"]),
        ([], ["result >= 0 or result < 0"]),
    ],
)
def test_tautological_postconditions(requires: list[str], ensures: list[str]) -> None:
    report = audit(build_spec("f", X, INT, requires=requires, ensures=ensures))
    assert status(report, CHECK_TAUTOLOGICAL_POSTCONDITION) is SolverStatus.UNSAT
    finding = only(report, FindingKind.TAUTOLOGICAL_POSTCONDITION)
    assert finding.severity is Severity.CRITICAL
    assert finding.solver_status is SolverStatus.UNSAT
    assert finding.clause == ensures[0]
    assert "Any return value satisfies the spec" in finding.message
    # One clause: "the postcondition `...` holds" (it used to say "postconditions ... hold").
    assert f"for every valid input the postcondition `{ensures[0]}` holds whatever" in (
        finding.message
    )
    reason = "it follows from the preconditions alone" if requires else "it holds for every input"
    assert reason in finding.message
    assert report.gate_failure is FindingKind.TAUTOLOGICAL_POSTCONDITION


def test_several_tautological_postconditions_are_named_in_the_plural() -> None:
    spec = build_spec("f", X, INT, requires=["x > 0"], ensures=["x >= 1", "x != 0"])
    finding = only(audit(spec), FindingKind.TAUTOLOGICAL_POSTCONDITION)
    assert "the postconditions `x >= 1` and `x != 0` hold whatever" in finding.message
    assert "they follow from the preconditions alone" in finding.message


def test_a_spec_without_postconditions_is_tautological_and_says_so() -> None:
    report = audit(build_spec("anything", X, INT, requires=["x > 0"]))
    finding = only(report, FindingKind.TAUTOLOGICAL_POSTCONDITION)
    assert "no postconditions" in finding.message
    assert "Q is True" in finding.message
    assert finding.clause is None
    assert finding.details["postconditions"] == []


def test_a_constraining_postcondition_is_not_tautological() -> None:
    report = audit(build_spec("grow", X, INT, ensures=["result > x"]))
    assert status(report, CHECK_TAUTOLOGICAL_POSTCONDITION) is SolverStatus.SAT
    assert FindingKind.TAUTOLOGICAL_POSTCONDITION not in kinds(report)


# ---------------------------------------------------------------------------
# 4. Redundant clauses
# ---------------------------------------------------------------------------


def test_a_redundant_precondition() -> None:
    spec = build_spec(
        "pos",
        X,
        INT,
        requires=["x > 0", ClauseSource("x > -5", SourceSpan(path="m.py", line=3, column=0))],
        ensures=["result == x"],
    )
    report = audit(spec)
    assert status(report, redundancy_check_name(PRE, 0)) is SolverStatus.SAT
    assert status(report, redundancy_check_name(PRE, 1)) is SolverStatus.UNSAT
    finding = only(report, FindingKind.REDUNDANT_CLAUSE)
    assert finding.severity is Severity.WARNING
    assert finding.solver_status is SolverStatus.UNSAT
    assert finding.clause == "x > -5"
    assert finding.location == SourceLocation(path="m.py", line=3, column=1)
    assert finding.details == {
        "clause_kind": "requires",
        "clause_index": 1,
        "interchangeable_with": [],
        "guards": [],
    }
    assert "implied by the other preconditions" in finding.message
    assert "interchangeable" not in finding.message


def test_independent_clauses_are_not_redundant() -> None:
    spec = build_spec(
        "add", XY, INT, requires=["x > 0", "y > 0"], ensures=["result >= x", "result >= y"]
    )
    report = audit(spec)
    for kind in (PRE, POST):
        for index in (0, 1):
            assert status(report, redundancy_check_name(kind, index)) is SolverStatus.SAT
    assert FindingKind.REDUNDANT_CLAUSE not in kinds(report)


def test_single_clause_lists_have_no_redundancy_checks() -> None:
    report = audit(build_spec("inc", X, INT, requires=["x > 0"], ensures=["result == x + 1"]))
    assert not any(name.startswith("redundant_") for name in names(report))


def test_equivalent_duplicate_preconditions_are_both_reported_as_interchangeable() -> None:
    spec = build_spec(
        "pos",
        XY,
        INT,
        requires=[
            ClauseSource("x > 0", SourceSpan(line=2)),
            ClauseSource("x >= 1", SourceSpan(line=3)),
            "y > 0",
        ],
        ensures=["result == x + y"],
    )
    report = audit(spec)
    redundant = of_kind(report, FindingKind.REDUNDANT_CLAUSE)
    assert [f.clause for f in redundant] == ["x > 0", "x >= 1"]
    assert redundant[0].details["interchangeable_with"] == ["x >= 1"]
    assert redundant[1].details["interchangeable_with"] == ["x > 0"]
    for finding in redundant:
        assert "interchangeable duplicates" in finding.message
    assert "`x >= 1` (line 3)" in redundant[0].message
    assert status(report, redundancy_check_name(PRE, 2)) is SolverStatus.SAT


def test_equivalent_duplicate_postconditions_are_interchangeable() -> None:
    spec = build_spec("inc", X, INT, ensures=["result == x + 1", "result - 1 == x"])
    report = audit(spec)
    redundant = of_kind(report, FindingKind.REDUNDANT_CLAUSE)
    assert [f.clause for f in redundant] == ["result == x + 1", "result - 1 == x"]
    assert redundant[0].details["interchangeable_with"] == ["result - 1 == x"]
    assert redundant[1].details["interchangeable_with"] == ["result == x + 1"]
    assert "given the preconditions" in redundant[0].message
    assert FindingKind.UNDERSPECIFIED_OUTPUT not in kinds(report)


def test_a_clause_implied_by_a_stronger_one_is_not_interchangeable_with_it() -> None:
    # x > 0 is implied by x > 5 (and by its duplicate), but not equivalent to them.
    spec = build_spec("big", X, INT, requires=["x > 0", "x > 5", "x > 5"], ensures=["result == x"])
    redundant = of_kind(audit(spec), FindingKind.REDUNDANT_CLAUSE)
    assert [f.clause for f in redundant] == ["x > 0", "x > 5", "x > 5"]
    assert redundant[0].details["interchangeable_with"] == []
    assert redundant[1].details["interchangeable_with"] == ["x > 5"]
    assert redundant[2].details["interchangeable_with"] == ["x > 5"]


def test_redundancy_is_judged_within_the_domain_bounds() -> None:
    spec = build_spec(
        "pos",
        XY,
        INT,
        requires=["x > 0", "y > 0"],
        ensures=["result == x"],
        meta=SpecMeta(domain_bounds={"x": (1, 10)}),
    )
    finding = only(audit(spec), FindingKind.REDUNDANT_CLAUSE)
    assert finding.clause == "x > 0"
    assert "within domain_bounds" in finding.message


# ---------------------------------------------------------------------------
# The SPECS.md §4 withdraw spec
# ---------------------------------------------------------------------------


def test_withdraw_spec_only_has_the_redundant_nonnegativity_postcondition() -> None:
    """``result >= 0`` follows from the two ``implies`` clauses and the preconditions.

    Given ``balance >= 0`` and ``amount > 0``: if ``amount <= balance`` then
    ``result == balance - amount >= 0``; otherwise ``result == balance >= 0``.  So
    ``result >= 0`` is redundant.  Neither ``implies`` clause is redundant (with
    ``balance=5, amount=1``, ``result=0`` satisfies the other two clauses but not
    the first ``implies``; with ``balance=0, amount=1``, ``result=1`` satisfies all
    but the second).  The two ``implies`` clauses determine ``result`` exactly, so
    the output is not under-specified; nothing can raise; the spec is neither
    vacuous, unsatisfiable nor tautological.
    """
    spec = withdraw_python()
    report = audit(spec)
    assert_no_unknown(report)
    assert not report.halted_early
    assert report.gate_failure is None
    finding = only(report, FindingKind.REDUNDANT_CLAUSE)
    assert kinds(report) == [FindingKind.REDUNDANT_CLAUSE]
    assert finding.clause == "result >= 0"
    assert finding.details["clause_index"] == 0
    assert finding.details["interchangeable_with"] == []
    assert [(c.name, c.status) for c in report.checks] == [
        (CHECK_VACUOUS_PRECONDITION, SolverStatus.SAT),
        (CHECK_UNSATISFIABLE_SPEC, SolverStatus.SAT),
        (CHECK_TAUTOLOGICAL_POSTCONDITION, SolverStatus.SAT),
        (redundancy_check_name(PRE, 0), SolverStatus.SAT),
        (redundancy_check_name(PRE, 1), SolverStatus.SAT),
        (redundancy_check_name(POST, 0), SolverStatus.UNSAT),
        (redundancy_check_name(POST, 1), SolverStatus.SAT),
        (redundancy_check_name(POST, 2), SolverStatus.SAT),
        (CHECK_UNDERSPECIFIED_OUTPUT, SolverStatus.UNSAT),
    ]
    # The reasoning above, checked by enumeration with the concrete evaluator.
    nonneg, below, above = spec.postconditions
    for balance, amount, result in itertools.product(range(6), range(1, 7), range(-3, 9)):
        env = {"balance": balance, "amount": amount, "result": result}
        if clause_holds(below, env) and clause_holds(above, env):
            assert clause_holds(nonneg, env)
    assert all_hold([nonneg, above], {"balance": 5, "amount": 1, "result": 0})
    assert not clause_holds(below, {"balance": 5, "amount": 1, "result": 0})
    assert all_hold([nonneg, below], {"balance": 0, "amount": 1, "result": 1})
    assert not clause_holds(above, {"balance": 0, "amount": 1, "result": 1})


def test_smtlib_withdraw_gets_the_same_verdicts_as_the_python_spec() -> None:
    smt_report = audit(withdraw_smtlib())
    py_report = audit(withdraw_python())
    assert [(c.name, c.status) for c in smt_report.checks] == [
        (c.name, c.status) for c in py_report.checks
    ]
    finding = only(smt_report, FindingKind.REDUNDANT_CLAUSE)
    assert kinds(smt_report) == [FindingKind.REDUNDANT_CLAUSE]
    assert finding.clause == "(>= result 0)"
    assert finding.location == SourceLocation(path="spec.smt2", line=6)
    assert "(line 6)" in finding.message


# ---------------------------------------------------------------------------
# 5. Under-specified output
# ---------------------------------------------------------------------------


def test_a_weak_postcondition_is_underspecified_with_a_genuine_witness() -> None:
    spec = build_spec("grow", X, INT, ensures=["result >= x"])
    report = audit(spec)
    finding = only(report, FindingKind.UNDERSPECIFIED_OUTPUT)
    assert finding.severity is Severity.WARNING
    assert finding.solver_status is SolverStatus.SAT
    witness = finding.witness
    assert witness is not None
    assert set(witness.inputs) == {"x"}
    assert set(witness.outputs) == {"r1", "r2"}
    r1, r2 = witness.outputs["r1"], witness.outputs["r2"]
    assert r1 != r2
    for value in (r1, r2):
        assert all_hold(spec.postconditions, {**witness.inputs, "result": value})
    assert witness.replayed
    assert witness.replay_matches is True
    assert f"x={witness.inputs['x']!r}" in finding.message
    assert f"result={r1!r}" in finding.message
    assert f"result={r2!r}" in finding.message
    assert "nondeterministic=True" in finding.message
    assert "bounded_witness" not in finding.details


def test_an_exact_postcondition_is_not_underspecified() -> None:
    report = audit(build_spec("inc", X, INT, ensures=["result == x + 1"]))
    assert status(report, CHECK_UNDERSPECIFIED_OUTPUT) is SolverStatus.UNSAT
    assert FindingKind.UNDERSPECIFIED_OUTPUT not in kinds(report)


def test_nondeterministic_specs_skip_the_underspecification_check() -> None:
    spec = build_spec(
        "any_nonneg",
        X,
        INT,
        ensures=["result >= 0"],
        meta=SpecMeta(nondeterministic=True),
    )
    report = audit(spec)
    assert CHECK_UNDERSPECIFIED_OUTPUT not in names(report)
    assert FindingKind.UNDERSPECIFIED_OUTPUT not in kinds(report)
    assert names(report) == [
        CHECK_VACUOUS_PRECONDITION,
        CHECK_UNSATISFIABLE_SPEC,
        CHECK_TAUTOLOGICAL_POSTCONDITION,
    ]


def test_parameters_named_like_the_fresh_results_do_not_clash() -> None:
    params = [Param(name="r1", type=INT), Param(name="r2", type=INT)]
    spec = build_spec("add", params, INT, ensures=["result == r1 + r2"])
    report = audit(spec)
    assert status(report, CHECK_UNDERSPECIFIED_OUTPUT) is SolverStatus.UNSAT
    assert report.findings == []


@pytest.mark.parametrize("name", ["n", "result!1", "result!2", "result!1!"])
def test_smtlib_parameters_named_like_the_fresh_results_do_not_clash(name: str) -> None:
    """F4: an SMT-LIB parameter may be called `result!1`; check 5 must not reuse it."""
    from custodes.adapters.smtlib_adapter import load_smtlib_source

    source = (
        f"(declare-const {name} Int)\n(declare-const result Int)\n"
        f"(assert (! (> {name} 0) :named pre_pos))\n"
        "(assert (! (or (= result 0) (= result (- 1))) :named post_two_choices))\n"
    )
    [unit] = load_smtlib_source(source, origin="t.smt2")
    report = audit(unit.spec)
    assert status(report, CHECK_UNDERSPECIFIED_OUTPUT) is SolverStatus.SAT
    witness = only(report, FindingKind.UNDERSPECIFIED_OUTPUT).witness
    assert witness is not None
    value = witness.inputs[name]
    assert isinstance(value, int)
    assert value > 0
    assert {witness.outputs["r1"], witness.outputs["r2"]} == {0, -1}


def test_a_bool_result_can_be_underspecified() -> None:
    spec = build_spec("flag", X, BOOL, ensures=["implies(x > 0, result)"])
    witness = only(audit(spec), FindingKind.UNDERSPECIFIED_OUTPUT).witness
    assert witness is not None
    assert isinstance(witness.inputs["x"], int)
    assert witness.inputs["x"] <= 0
    assert {witness.outputs["r1"], witness.outputs["r2"]} == {True, False}
    assert witness.replay_matches is True


def test_an_smtlib_witness_is_not_replayed() -> None:
    spec = SpecIR(
        name="flag",
        params=X,
        return_type=BOOL,
        postconditions=[smt(POST, "(=> (> x 0) result)")],
    )
    witness = only(audit(spec), FindingKind.UNDERSPECIFIED_OUTPUT).witness
    assert witness is not None
    assert {witness.outputs["r1"], witness.outputs["r2"]} == {True, False}
    # SMT-LIB clauses cannot be evaluated concretely, so the witness is not replayed.
    assert not witness.replayed
    assert witness.replay_matches is None


# ---------------------------------------------------------------------------
# 6. Partial clauses (ADR 0002)
# ---------------------------------------------------------------------------


def test_a_precondition_that_can_raise_is_partial() -> None:
    spec = build_spec(
        "ratio",
        AB,
        INT,
        requires=[ClauseSource("a // b > 0", SourceSpan(path="m.py", line=2, column=0))],
        ensures=["result == a"],
    )
    report = audit(spec)
    assert status(report, partial_check_name(PRE, 0)) is SolverStatus.SAT
    finding = only(report, FindingKind.PARTIAL_CLAUSE)
    assert finding.severity is Severity.WARNING
    assert finding.solver_status is SolverStatus.SAT
    assert finding.clause == "a // b > 0"
    assert finding.location == SourceLocation(path="m.py", line=2, column=1)
    witness = finding.witness
    assert witness is not None
    assert witness.inputs["b"] == 0
    assert witness.outputs == {}
    assert raises_in_python(spec.preconditions[0], witness.inputs)
    assert witness.replayed
    assert witness.replay_matches is True
    assert witness.note is not None
    assert "ZeroDivisionError" in witness.note
    assert "ZeroDivisionError" in finding.message
    assert "treated as violating the clause" in finding.message
    assert finding.details["clause_kind"] == "requires"
    assert finding.details["clause_index"] == 0


def test_a_precondition_guarded_by_an_earlier_clause_is_total() -> None:
    spec = build_spec("ratio", AB, INT, requires=["b != 0", "a // b > 0"], ensures=["result == a"])
    report = audit(spec)
    assert status(report, partial_check_name(PRE, 1)) is SolverStatus.UNSAT
    assert FindingKind.PARTIAL_CLAUSE not in kinds(report)


def test_a_guard_after_the_clause_does_not_protect_it() -> None:
    # Python evaluates preconditions in order: `a // b` raises before `b != 0` is checked.
    spec = build_spec("ratio", AB, INT, requires=["a // b > 0", "b != 0"], ensures=["result == a"])
    finding = only(audit(spec), FindingKind.PARTIAL_CLAUSE)
    assert finding.clause == "a // b > 0"
    assert finding.witness is not None
    assert finding.witness.inputs["b"] == 0


def test_a_postcondition_that_can_raise_is_partial() -> None:
    spec = build_spec("head", XS, INT, ensures=["result == xs[0]"])
    report = audit(spec)
    finding = only(report, FindingKind.PARTIAL_CLAUSE)
    assert finding.clause == "result == xs[0]"
    witness = finding.witness
    assert witness is not None
    assert witness.inputs == {"xs": []}
    assert set(witness.outputs) == {"result"}
    assert raises_in_python(spec.postconditions[0], {**witness.inputs, **witness.outputs})
    assert witness.replay_matches is True
    assert witness.note is not None
    assert "IndexError" in witness.note
    assert "no implementation may return them" in finding.message
    assert finding.details["clause_kind"] == "ensures"


def test_an_implies_guard_makes_a_postcondition_total() -> None:
    """The partiality query is UNSAT (the guard keeps ``xs[0]`` in range).

    A short timeout keeps this test fast: Z3 5.5.0 does not decide the
    *unsatisfiable-spec* query of this spec (it times out on the trivially
    satisfiable ``Implies(Length(xs) > 0, And(Length(xs) >= 0, r == xs[0]))``,
    where ``Length(xs) >= 0`` comes from the subscript's definedness).  That check
    is then reported as SOLVER_UNKNOWN, never as a pass.
    """
    spec = build_spec("head", XS, INT, ensures=["implies(len(xs) > 0, result == xs[0])"])
    report = audit(spec, AuditConfig(timeout_ms=500))
    assert status(report, partial_check_name(POST, 0)) is SolverStatus.UNSAT
    assert FindingKind.PARTIAL_CLAUSE not in kinds(report)
    assert FindingKind.UNSATISFIABLE_SPEC not in kinds(report)
    for check in report.checks:
        if check.status is SolverStatus.UNKNOWN:
            assert any(
                f.details.get("check") == check.name
                for f in of_kind(report, FindingKind.SOLVER_UNKNOWN)
            )


def test_a_wrong_short_circuit_guard_is_caught() -> None:
    # `or` evaluates its right operand exactly when `result != 0` is false, i.e. result == 0.
    spec = build_spec("inv", X, INT, ensures=["result != 0 or 100 // result > 0"])
    finding = only(audit(spec), FindingKind.PARTIAL_CLAUSE)
    assert finding.witness is not None
    assert finding.witness.outputs == {"result": 0}


def test_syntactically_total_clauses_need_no_partiality_query() -> None:
    report = audit(build_spec("inc", X, INT, requires=["x > 0"], ensures=["result == x + 1"]))
    assert not any(name.startswith("partial_") for name in names(report))


def test_smtlib_clauses_are_total() -> None:
    spec = SpecIR(
        name="div",
        params=AB,
        return_type=INT,
        preconditions=[smt(PRE, "(> (div a b) 0)")],
        postconditions=[smt(POST, "(= result (div a b))")],
    )
    report = audit(spec)
    assert not any(name.startswith("partial_") for name in names(report))
    assert FindingKind.PARTIAL_CLAUSE not in kinds(report)


def test_invariants_are_checked_as_postconditions() -> None:
    spec = build_spec("inv", X, INT, ensures=["result == x"], invariants=["10 // result > 0"])
    report = audit(spec)
    finding = only(report, FindingKind.PARTIAL_CLAUSE)
    assert finding.message.startswith("The invariant `10 // result > 0`")
    assert finding.details["clause_kind"] == "invariant"
    assert partial_check_name(ClauseKind.INVARIANT, 1) == "partial_postcondition[1]"
    assert status(report, "partial_postcondition[1]") is SolverStatus.SAT


# ---------------------------------------------------------------------------
# Check order, early halt, unknown handling
# ---------------------------------------------------------------------------


def test_checks_run_in_the_specified_order() -> None:
    spec = build_spec(
        "ratio",
        AB,
        INT,
        requires=["b != 0", "a // b >= 0"],
        ensures=["result >= 0", "result == a // b"],
    )
    report = audit(spec)
    assert names(report) == [
        CHECK_VACUOUS_PRECONDITION,
        CHECK_UNSATISFIABLE_SPEC,
        CHECK_TAUTOLOGICAL_POSTCONDITION,
        "redundant_precondition[0]",
        "redundant_precondition[1]",
        "redundant_postcondition[0]",
        "redundant_postcondition[1]",
        CHECK_UNDERSPECIFIED_OUTPUT,
        "partial_precondition[1]",
        "partial_postcondition[1]",
    ]
    # `b != 0` follows from `a // b >= 0` holding (ADR 0002), and `result >= 0` from the
    # other two clauses; nothing can raise, so these are the only findings.
    redundant = of_kind(report, FindingKind.REDUNDANT_CLAUSE)
    assert kinds(report) == [FindingKind.REDUNDANT_CLAUSE, FindingKind.REDUNDANT_CLAUSE]
    assert [f.clause for f in redundant] == ["b != 0", "result >= 0"]


def test_a_redundant_guard_clause_is_reported_as_a_guard() -> None:
    """``b != 0`` is implied by ``a // b >= 0`` *holding* (an evaluation error is a
    violation), so it is logically redundant; but it is evaluated first and keeps
    ``a // b`` from raising, which the finding must say instead of just "remove it"."""
    spec = build_spec(
        "ratio",
        AB,
        INT,
        requires=["b != 0", ClauseSource("a // b >= 0", SourceSpan(line=3))],
        ensures=["result == a // b"],
    )
    report = audit(spec)
    finding = only(report, FindingKind.REDUNDANT_CLAUSE)
    assert finding.clause == "b != 0"
    assert finding.details["guards"] == ["a // b >= 0"]
    assert "it guards `a // b >= 0` (line 3)" in finding.message
    assert "Keep it as a guard" in finding.message
    assert FindingKind.PARTIAL_CLAUSE not in kinds(report)
    # The guard claim, concretely: without it, b = 0 makes the clause raise.
    assert raises_in_python(spec.preconditions[1], {"a": 1, "b": 0})


def test_a_redundant_clause_after_the_partial_one_is_not_a_guard() -> None:
    spec = build_spec(
        "ratio", AB, INT, requires=["a // b >= 0", "b != 0"], ensures=["result == a // b"]
    )
    report = audit(spec)
    finding = only(report, FindingKind.REDUNDANT_CLAUSE)
    assert finding.clause == "b != 0"
    assert finding.details["guards"] == []
    assert "guards" not in finding.message
    assert only(report, FindingKind.PARTIAL_CLAUSE).clause == "a // b >= 0"


def test_redundant_postconditions_can_guard_a_later_one() -> None:
    """Holding ``xs[result] == 0`` requires ``-len(xs) <= result < len(xs)`` (ADR 0002), so
    ``result < len(xs)`` is implied by it, and ``result >= 0`` / ``0 <= result`` are
    equivalent duplicates: all three are redundant.  But ``result >= 0`` and
    ``result < len(xs)`` are evaluated before ``xs[result]`` and together keep it in
    range, so each of them guards it; ``0 <= result`` comes after it and guards nothing.
    """
    spec = build_spec(
        "head",
        XS,
        INT,
        requires=["len(xs) > 0"],
        ensures=["result >= 0", "result < len(xs)", "xs[result] == 0", "0 <= result"],
    )
    report = audit(spec)
    redundant = {f.clause: f for f in of_kind(report, FindingKind.REDUNDANT_CLAUSE)}
    assert set(redundant) == {"result >= 0", "result < len(xs)", "0 <= result"}
    assert redundant["result >= 0"].details["guards"] == ["xs[result] == 0"]
    assert redundant["result < len(xs)"].details["guards"] == ["xs[result] == 0"]
    assert redundant["0 <= result"].details["guards"] == []
    assert redundant["result >= 0"].details["interchangeable_with"] == ["0 <= result"]
    assert "return values the preceding clauses accept" in redundant["result >= 0"].message
    assert FindingKind.PARTIAL_CLAUSE not in kinds(report)
    # The guard claims, concretely.
    assert raises_in_python(spec.postconditions[2], {"xs": [0], "result": -2})
    assert raises_in_python(spec.postconditions[2], {"xs": [0], "result": 1})


def test_a_vacuous_precondition_stops_the_audit_before_any_other_check() -> None:
    # Every later check would report something for this spec if it ran.
    spec = build_spec("dead", AB, INT, requires=["a > 0", "a < 0", "b // a > 0"])
    report = audit(spec)
    assert report.halted_early
    assert names(report) == [CHECK_VACUOUS_PRECONDITION]
    assert kinds(report) == [FindingKind.VACUOUS_PRECONDITION]
    assert only(report, FindingKind.VACUOUS_PRECONDITION).details["conflicting_clauses"] == [
        "a > 0",
        "a < 0",
    ]


def test_unknown_is_reported_never_passed_and_the_remaining_checks_run() -> None:
    spec = build_spec(
        "factor",
        XY,
        INT,
        requires=["x > 1", "y > 1", f"x * y == {SEMIPRIME}"],
        ensures=["result == x"],
    )
    report = audit(spec, AuditConfig(timeout_ms=50))
    assert report.checks[0].name == CHECK_VACUOUS_PRECONDITION
    assert report.checks[0].status is SolverStatus.UNKNOWN
    assert not report.halted_early
    assert FindingKind.VACUOUS_PRECONDITION not in kinds(report)
    # Every check still ran (the list of names does not depend on the statuses).
    assert names(report) == [
        CHECK_VACUOUS_PRECONDITION,
        CHECK_UNSATISFIABLE_SPEC,
        CHECK_TAUTOLOGICAL_POSTCONDITION,
        "redundant_precondition[0]",
        "redundant_precondition[1]",
        "redundant_precondition[2]",
        CHECK_UNDERSPECIFIED_OUTPUT,
    ]
    # Exactly one SOLVER_UNKNOWN finding per unknown check, naming it.
    unknown_checks = [c for c in report.checks if c.status is SolverStatus.UNKNOWN]
    unknown_findings = of_kind(report, FindingKind.SOLVER_UNKNOWN)
    assert [f.details["check"] for f in unknown_findings] == [c.name for c in unknown_checks]
    first = unknown_findings[0]
    assert first.severity is Severity.WARNING
    assert first.solver_status is SolverStatus.UNKNOWN
    assert first.details["reason_unknown"] == "timeout"
    assert first.details["bounded_retry"] is False
    assert "`vacuous_precondition`" in first.message
    assert "timeout" in first.message
    assert "not treated as a pass" in first.message
    # No finding is derived from an unknown status.
    gate = {
        FindingKind.VACUOUS_PRECONDITION,
        FindingKind.UNSATISFIABLE_SPEC,
        FindingKind.TAUTOLOGICAL_POSTCONDITION,
    }
    assert not gate & set(kinds(report))


def test_unknown_per_clause_check_names_the_clause() -> None:
    """``result == x`` is redundant only if no valid input has another acceptable
    result; refuting that needs a model of the preconditions, i.e. a factorisation
    of the semiprime, which Z3 cannot find in 50 ms."""
    spec = build_spec(
        "factor",
        XY,
        INT,
        requires=["x > 1", "y > 1", f"x * y == {SEMIPRIME}"],
        ensures=[ClauseSource("result == x", SourceSpan(line=7)), "result > 0"],
    )
    report = audit(spec, AuditConfig(timeout_ms=50))
    name = redundancy_check_name(POST, 0)
    assert status(report, name) is SolverStatus.UNKNOWN
    finding = next(
        f for f in of_kind(report, FindingKind.SOLVER_UNKNOWN) if f.details["check"] == name
    )
    assert finding.clause == "result == x"
    assert finding.location == SourceLocation(line=7)
    assert "for postcondition `result == x` (line 7)" in finding.message
    # An unknown redundancy check never becomes a finding.
    assert all(f.clause != "result == x" for f in of_kind(report, FindingKind.REDUNDANT_CLAUSE))


def test_a_bounded_unsat_is_unknown_and_never_an_unsatisfiable_spec() -> None:
    """Satisfiable only with a quantifier range longer than the bound (cf. test_search).

    ``xs=[-1], n=9, result=-1`` satisfies the spec, but the range of the last
    clause spans ``n > 8`` indices, so the bounded retry finds nothing: that must
    stay ``unknown``.

    The unbounded query must be ``unknown`` for the retry to run.  Without the
    factoring preconditions Z3 answered it ``unknown`` or ``sat`` depending on
    the queries run earlier in the process (process-wide Z3 state, see
    engines/search.py), so this test failed in a full run; factoring the
    semiprime within 50 ms makes it ``unknown`` deterministically, while the
    bounded retry (``n <= 8`` against ``n > 8``) is still decided.
    """
    spec = build_spec(
        "long_range",
        [*XS, Param(name="n", type=INT), *XY],
        INT,
        requires=["n > 8", "len(xs) > 0", "x > 1", "y > 1", f"x * y == {SEMIPRIME}"],
        ensures=[*MAXIMUM, "forall('i', 0, n, result != i)"],
    )
    assert all_hold(spec.postconditions, {"xs": [-1], "n": 9, "result": -1})
    report = audit(spec, AuditConfig(timeout_ms=50))
    assert status(report, CHECK_UNSATISFIABLE_SPEC) is SolverStatus.UNKNOWN
    assert FindingKind.UNSATISFIABLE_SPEC not in kinds(report)
    unknown = [
        f
        for f in of_kind(report, FindingKind.SOLVER_UNKNOWN)
        if f.details["check"] == CHECK_UNSATISFIABLE_SPEC
    ]
    assert len(unknown) == 1
    assert unknown[0].details["bounded_retry"] is True
    assert unknown[0].details["quantifier_bound"] == CONFIG.quantifier_bound
    assert "no witness with quantifier ranges <= 8" in str(unknown[0].details["reason_unknown"])


# ---------------------------------------------------------------------------
# Quantified str and list[int] specs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "no_op",
    [
        "len(xs) >= 0",
        "0 <= len(xs)",
        "not len(xs) < 0",
        "len(xs) + 1 >= 1",
        "-len(xs) <= 0",
        "abs(len(xs)) >= 0",
    ],
)
def test_a_no_op_length_precondition_does_not_make_the_checks_undecidable(no_op: str) -> None:
    """Z3 5.5.0 answered unknown after the full timeout for ``len(xs) >= 0 ∧ ¬Q`` here.

    Without the precondition the same tautology query is ``sat`` in a
    millisecond: a fact that every list satisfies must not change decidability.
    """
    config = AuditConfig(timeout_ms=3_000)
    with_no_op = build_spec("first", XS, INT, requires=[no_op], ensures=["result >= xs[0]"])
    without = build_spec("first", XS, INT, ensures=["result >= xs[0]"])
    report = audit(with_no_op, config)
    assert_no_unknown(report)
    assert status(report, CHECK_TAUTOLOGICAL_POSTCONDITION) is SolverStatus.SAT
    tautology = [c for c in report.checks if c.name == CHECK_TAUTOLOGICAL_POSTCONDITION]
    assert tautology[0].elapsed_ms < 1_000, tautology
    # The no-op precondition changes no verdict.
    baseline = audit(without, config)
    assert [(c.name, c.status) for c in baseline.checks] == [
        (c.name, c.status) for c in report.checks if not c.name.startswith("redundant_requires")
    ]


def test_the_maximum_spec_is_clean_thanks_to_the_bounded_retry() -> None:
    """Z3 answers unknown for the unbounded satisfiability queries of this spec
    (pinned in test_search.py); the bounded retry finds genuine witnesses, and the
    under-specification query (two different maxima) is proven UNSAT unbounded."""
    report = audit(max_spec())
    assert_no_unknown(report)
    assert report.findings == []
    assert [(c.name, c.status) for c in report.checks] == [
        (CHECK_VACUOUS_PRECONDITION, SolverStatus.SAT),
        (CHECK_UNSATISFIABLE_SPEC, SolverStatus.SAT),
        (CHECK_TAUTOLOGICAL_POSTCONDITION, SolverStatus.SAT),
        (redundancy_check_name(POST, 0), SolverStatus.SAT),
        (redundancy_check_name(POST, 1), SolverStatus.SAT),
        (CHECK_UNDERSPECIFIED_OUTPUT, SolverStatus.UNSAT),
        (partial_check_name(POST, 0), SolverStatus.UNSAT),
        (partial_check_name(POST, 1), SolverStatus.UNSAT),
    ]


def audit_in_a_fresh_process(spec: SpecIR, config: AuditConfig = CONFIG) -> VacuityReport:
    """:func:`audit_vacuity` in a new interpreter.

    Whether Z3 answers a quantified unbounded query ``unknown`` (so that the
    bounded retry runs) was observed to depend on the queries run earlier in the
    process (engines/search.py).  Tests that pin that search path run in a
    fresh process, so they do not depend on the tests that ran before them.
    """
    script = (
        "import sys\n"
        "from custodes.config import AuditConfig\n"
        "from custodes.engines.vacuity import audit_vacuity\n"
        "from custodes.ir.schema import SpecIR\n"
        "spec = SpecIR.model_validate_json(sys.stdin.readline())\n"
        "config = AuditConfig.model_validate_json(sys.stdin.readline())\n"
        "print(audit_vacuity(spec, config).model_dump_json())\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        input=f"{spec.model_dump_json()}\n{config.model_dump_json()}\n",
        capture_output=True,
        text=True,
        timeout=600,
        check=True,
    )
    return VacuityReport.model_validate_json(completed.stdout)


def test_a_witness_from_the_bounded_retry_is_genuine_and_marked() -> None:
    spec = max_spec(["100 // result > 0"])
    report = audit_in_a_fresh_process(spec)
    finding = only(report, FindingKind.PARTIAL_CLAUSE)
    assert finding.clause == "100 // result > 0"
    assert finding.details["bounded_witness"] is True
    assert finding.details["quantifier_bound"] == CONFIG.quantifier_bound
    assert "at most 8 indices" in str(finding.details["witness_search"])
    witness = finding.witness
    assert witness is not None
    xs, result = witness.inputs["xs"], witness.outputs["result"]
    assert isinstance(xs, list)
    assert 0 < len(xs) <= CONFIG.quantifier_bound
    assert result == max(xs) == 0
    env = {"xs": xs, "result": result}
    assert all_hold(spec.preconditions, env)
    assert all_hold(spec.postconditions[:2], env)
    assert raises_in_python(spec.postconditions[2], env)
    assert witness.replay_matches is True


def test_a_weak_sortedness_spec_is_underspecified() -> None:
    spec = build_spec(
        "sort",
        XS,
        INT_LIST,
        ensures=[
            "len(result) == len(xs)",
            "forall('i', 0, len(result) - 1, result[i] <= result[i + 1])",
        ],
    )
    report = audit(spec)
    assert_no_unknown(report)
    assert kinds(report) == [FindingKind.UNDERSPECIFIED_OUTPUT]
    witness = only(report, FindingKind.UNDERSPECIFIED_OUTPUT).witness
    assert witness is not None
    xs = witness.inputs["xs"]
    r1, r2 = witness.outputs["r1"], witness.outputs["r2"]
    assert isinstance(xs, list)
    assert isinstance(r1, list)
    assert isinstance(r2, list)
    assert r1 != r2
    for result in (r1, r2):
        assert len(result) == len(xs)
        assert result == sorted(result)
        assert all_hold(spec.postconditions, {"xs": xs, "result": result})
    # Without a permutation clause the "sorted" outputs need not be a sorting of xs.
    assert sorted(r1) != sorted(xs) or sorted(r2) != sorted(xs)
    assert witness.replay_matches is True


def first_index_spec(ensures: Sequence[str]) -> SpecIR:
    return build_spec(
        "first_index",
        [Param(name="s", type=STR), Param(name="c", type=STR)],
        INT,
        requires=["len(c) == 1", "c in s"],
        ensures=list(ensures),
    )


def test_a_quantified_str_spec_is_clean() -> None:
    spec = first_index_spec(
        ["0 <= result < len(s)", "s[result] == c", "forall('i', 0, result, s[i] != c)"]
    )
    report = audit(spec)
    assert_no_unknown(report)
    # "Clean": no issue.  The only finding is the str-alphabet notice every str spec gets (ADR 0009).
    assert kinds(report) == [FindingKind.STRING_ABSTRACTION]
    assert status(report, CHECK_UNDERSPECIFIED_OUTPUT) is SolverStatus.UNSAT
    assert status(report, partial_check_name(POST, 1)) is SolverStatus.UNSAT
    assert status(report, partial_check_name(POST, 2)) is SolverStatus.UNSAT


def test_a_str_index_before_its_range_check_is_partial() -> None:
    spec = first_index_spec(
        ["s[result] == c", "0 <= result < len(s)", "forall('i', 0, result, s[i] != c)"]
    )
    report = audit(spec)
    finding = only(report, FindingKind.PARTIAL_CLAUSE)
    assert finding.clause == "s[result] == c"
    witness = finding.witness
    assert witness is not None
    env = {**witness.inputs, **witness.outputs}
    assert all_hold(spec.preconditions, env)
    assert raises_in_python(spec.postconditions[0], env)
    assert witness.note is not None
    assert "IndexError" in witness.note


# ---------------------------------------------------------------------------
# Floats: abstraction notice and witness replay
# ---------------------------------------------------------------------------


def test_a_float_spec_gets_one_float_abstraction_notice() -> None:
    spec = build_spec("half", [Param(name="x", type=REAL)], REAL, ensures=["result == x / 2"])
    report = audit(spec)
    finding = only(report, FindingKind.FLOAT_ABSTRACTION)
    assert finding.severity is Severity.INFO
    assert "exact real numbers" in finding.message
    assert kinds(report) == [FindingKind.FLOAT_ABSTRACTION]
    assert FindingKind.FLOAT_ABSTRACTION not in kinds(audit(withdraw_python()))


def test_a_string_spec_gets_one_string_abstraction_notice() -> None:
    spec = build_spec("echo", [Param(name="s", type=STR)], STR, ensures=["result == s"])
    report = audit(spec)
    finding = only(report, FindingKind.STRING_ABSTRACTION)
    assert finding.severity is Severity.INFO
    assert "U+2FFFF" in finding.message
    assert kinds(report) == [FindingKind.STRING_ABSTRACTION]
    assert FindingKind.STRING_ABSTRACTION not in kinds(audit(withdraw_python()))


def test_a_spec_with_floats_and_strings_gets_both_notices_in_order() -> None:
    spec = build_spec(
        "scale",
        [Param(name="s", type=STR), Param(name="x", type=REAL)],
        REAL,
        ensures=["result == x * len(s)"],
    )
    assert kinds(audit(spec))[:2] == [
        FindingKind.FLOAT_ABSTRACTION,
        FindingKind.STRING_ABSTRACTION,
    ]


def test_the_float_notice_is_kept_when_the_audit_halts() -> None:
    spec = build_spec("dead", [Param(name="x", type=REAL)], REAL, requires=["x > 1.0", "x < 0.5"])
    report = audit(spec)
    assert report.halted_early
    assert kinds(report) == [FindingKind.FLOAT_ABSTRACTION, FindingKind.VACUOUS_PRECONDITION]


def float_gap_spec() -> SpecIR:
    """Two distinct reals in (x, x + 1e-20) exist, but no two distinct floats do for x >= 1."""
    return build_spec(
        "nudge",
        [Param(name="x", type=REAL)],
        REAL,
        requires=["x >= 1.0"],
        ensures=["result > x", "result < x + 1e-20"],
    )


def test_a_real_witness_that_python_floats_cannot_reproduce_is_flagged() -> None:
    report = audit(float_gap_spec())
    finding = only(report, FindingKind.UNDERSPECIFIED_OUTPUT)
    witness = finding.witness
    assert witness is not None
    assert witness.replayed
    assert witness.replay_matches is False
    assert witness.note is not None
    assert "does not hold" in witness.note
    assert "does not replay in Python" in finding.message
    mismatch = only(report, FindingKind.WITNESS_REPLAY_MISMATCH)
    assert mismatch.severity is Severity.WARNING
    assert mismatch.details["check"] == CHECK_UNDERSPECIFIED_OUTPUT
    exact = mismatch.details["exact_model_values"]
    assert isinstance(exact, dict)
    assert set(exact) == {"x", "r1", "r2"}
    assert exact["r1"] != exact["r2"]
    assert "ADR 0004" in mismatch.message
    assert FindingKind.FLOAT_ABSTRACTION in kinds(report)


def test_a_partial_clause_witness_that_python_floats_cannot_reproduce_is_flagged() -> None:
    """``x * x - 2.0`` is zero at the real ``x = ±sqrt(2)``, but not at its nearest float."""
    spec = build_spec(
        "inv",
        [Param(name="x", type=REAL)],
        REAL,
        requires=["1.0 / (x * x - 2.0) > 0.0"],
        ensures=["result == x"],
    )
    report = audit(spec)
    finding = only(report, FindingKind.PARTIAL_CLAUSE)
    witness = finding.witness
    assert witness is not None
    assert isinstance(witness.inputs["x"], float)
    assert abs(abs(witness.inputs["x"]) - 2.0**0.5) < 1e-12
    assert witness.replayed
    assert witness.replay_matches is False
    assert not raises_in_python(spec.preconditions[0], witness.inputs)
    assert "does not replay in Python" in finding.message
    mismatch = only(report, FindingKind.WITNESS_REPLAY_MISMATCH)
    assert mismatch.details["check"] == partial_check_name(PRE, 0)
    assert mismatch.clause == spec.preconditions[0].source
    exact = mismatch.details["exact_model_values"]
    assert isinstance(exact, dict)
    assert str(exact["x"]).startswith("(root-obj")


def test_replay_can_be_disabled() -> None:
    config = AuditConfig(timeout_ms=CONFIG.timeout_ms, replay_witnesses=False)
    report = audit(float_gap_spec(), config)
    witness = only(report, FindingKind.UNDERSPECIFIED_OUTPUT).witness
    assert witness is not None
    assert not witness.replayed
    assert witness.replay_matches is None
    assert FindingKind.WITNESS_REPLAY_MISMATCH not in kinds(report)


def test_a_witness_python_cannot_represent_keeps_the_finding() -> None:
    # Every valid x exceeds the float range, so the witness cannot be converted.
    spec = build_spec(
        "huge",
        [Param(name="x", type=REAL)],
        REAL,
        requires=["x > ((10 ** 16) ** 16) ** 2"],
        ensures=["result >= 0.0"],
    )
    finding = only(audit(spec), FindingKind.UNDERSPECIFIED_OUTPUT)
    assert finding.witness is None
    assert "outside the range of float" in str(finding.details["witness_error"])
    assert "could not be read" in finding.message


# ---------------------------------------------------------------------------
# SMT-LIB clauses
# ---------------------------------------------------------------------------


def test_conflicting_smtlib_preconditions_are_vacuous() -> None:
    spec = SpecIR(
        name="vac",
        params=[Param(name="balance", type=INT)],
        return_type=INT,
        preconditions=[smt(PRE, "(> balance 0)", 4), smt(PRE, "(< balance 0)", 5)],
    )
    report = audit(spec)
    finding = only(report, FindingKind.VACUOUS_PRECONDITION)
    assert finding.details["conflicting_clauses"] == ["(> balance 0)", "(< balance 0)"]
    assert finding.details["conflicting_lines"] == [4, 5]
    assert finding.location == SourceLocation(path="spec.smt2", line=4)


def test_smtlib_quantified_list_spec_is_audited() -> None:
    spec = SpecIR(
        name="upper",
        params=XS,
        return_type=INT,
        postconditions=[
            smt(
                POST,
                "(forall ((i Int)) (=> (and (<= 0 i) (< i (seq.len xs))) "
                "(>= result (seq.nth xs i))))",
            )
        ],
    )
    report = audit(spec)
    assert status(report, CHECK_VACUOUS_PRECONDITION) is SolverStatus.SAT
    assert status(report, CHECK_TAUTOLOGICAL_POSTCONDITION) is not SolverStatus.UNSAT
    assert FindingKind.TAUTOLOGICAL_POSTCONDITION not in kinds(report)
    assert not any(name.startswith("partial_") for name in names(report))


# ---------------------------------------------------------------------------
# Locations, determinism, serialisation
# ---------------------------------------------------------------------------


def test_findings_without_a_clause_point_at_the_function() -> None:
    spec = build_spec(
        "grow",
        X,
        INT,
        ensures=["result >= x"],
        location=SourceSpan(path="pkg/m.py", line=10, column=0),
    )
    finding = only(audit(spec), FindingKind.UNDERSPECIFIED_OUTPUT)
    assert finding.function == "grow"
    assert finding.clause is None
    assert finding.location == SourceLocation(path="pkg/m.py", line=10, column=1)


def test_clause_findings_fall_back_to_the_function_location() -> None:
    spec = build_spec(
        "head", XS, INT, ensures=["result == xs[0]"], location=SourceSpan(path="m.py", line=4)
    )
    finding = only(audit(spec), FindingKind.PARTIAL_CLAUSE)
    assert finding.location == SourceLocation(path="m.py", line=4)


def test_reports_are_deterministic_within_a_process() -> None:
    specs = [
        build_spec("ratio", AB, INT, requires=["a // b >= -5"], ensures=["result >= a"]),
        build_spec("pad", [Param(name="s", type=STR)], STR, ensures=["len(result) >= len(s)"]),
    ]
    for spec in specs:
        first, second = audit(spec), audit(spec)
        assert without_timing(first) == without_timing(second)
        assert FindingKind.UNDERSPECIFIED_OUTPUT in kinds(first)


_SUBPROCESS_AUDIT = """
import json
from custodes.config import AuditConfig
from custodes.engines.vacuity import audit_vacuity
from custodes.ir.parser import build_spec
from custodes.ir.schema import INT, Param, seq_of

spec = build_spec(
    "sloppy",
    [Param(name="xs", type=seq_of(INT))],
    seq_of(INT),
    requires=["xs[0] >= 0"],
    ensures=["len(result) == len(xs)", "forall('i', 0, len(xs), result[i] >= xs[i])"],
)
print(audit_vacuity(spec, AuditConfig(timeout_ms=10_000)).model_dump_json())
"""


def test_list_spec_reports_are_identical_across_processes() -> None:
    """Two runs over the same input give the same report (ARCHITECTURE.md §3.5).

    Run in fresh processes: Z3 5.5.0 keeps process-wide state that the per-query
    context does not isolate, and repeated *sequence* queries in one process were
    observed to return different (equally valid) models.
    """
    reports = []
    for _ in range(2):
        completed = subprocess.run(
            [sys.executable, "-c", _SUBPROCESS_AUDIT],
            capture_output=True,
            text=True,
            check=True,
            timeout=120,
            env={**os.environ, "PYTHONHASHSEED": "0"},
        )
        reports.append(VacuityReport.model_validate_json(completed.stdout))
    first, second = reports
    assert without_timing(first) == without_timing(second)
    assert kinds(first) == [FindingKind.UNDERSPECIFIED_OUTPUT, FindingKind.PARTIAL_CLAUSE]
    witness = only(first, FindingKind.PARTIAL_CLAUSE).witness
    assert witness is not None
    assert witness.inputs == {"xs": []}


def test_reports_round_trip_through_json() -> None:
    report = audit(float_gap_spec())
    assert VacuityReport.model_validate_json(report.model_dump_json()) == report


# ---------------------------------------------------------------------------
# Differential: precondition verdicts vs brute force over a bounded domain
# ---------------------------------------------------------------------------

DOMAIN = range(-3, 4)
_LEAVES = st.sampled_from(["x", "y", "0", "1", "2", "-1", "3"])
_TERMS = st.recursive(
    _LEAVES,
    lambda inner: st.tuples(inner, st.sampled_from(["+", "-", "*", "//", "%"]), inner).map(
        lambda t: f"({t[0]} {t[1]} {t[2]})"
    ),
    max_leaves=3,
)
_ATOMS = st.tuples(_TERMS, st.sampled_from(["<", "<=", "==", "!=", ">"]), _TERMS).map(
    lambda t: f"{t[0]} {t[1]} {t[2]}"
)
_CLAUSES = st.one_of(
    _ATOMS,
    st.tuples(_ATOMS, _ATOMS).map(lambda t: f"({t[0]}) and ({t[1]})"),
    st.tuples(_ATOMS, _ATOMS).map(lambda t: f"({t[0]}) or ({t[1]})"),
    st.tuples(_ATOMS, _ATOMS).map(lambda t: f"implies({t[0]}, {t[1]})"),
    _ATOMS.map(lambda a: f"not ({a})"),
)


def _holds_everywhere(clauses: Sequence[Clause]) -> list[dict[str, Any]]:
    """Domain points (x, y in DOMAIN) where every clause holds (concrete evaluator)."""
    points = [{"x": x, "y": y} for x in DOMAIN for y in DOMAIN]
    return [env for env in points if all_hold(clauses, env)]


@settings(max_examples=100, derandomize=True, database=None, deadline=None)
@given(requires=st.lists(_CLAUSES, min_size=1, max_size=3))
def test_precondition_verdicts_match_brute_force(requires: list[str]) -> None:
    lo, hi = DOMAIN.start, DOMAIN.stop - 1
    spec = build_spec(
        "f",
        XY,
        INT,
        requires=requires,
        ensures=["result == x"],
        meta=SpecMeta(domain_bounds={"x": (lo, hi), "y": (lo, hi)}),
    )
    pre = spec.preconditions
    report = audit(spec)
    assert_no_unknown(report)
    valid = _holds_everywhere(pre)
    for kind in kinds(report):
        event(f"finding: {kind.value}")
    # 1. vacuity, and the conflicting subset is a minimal unsatisfiable subset on the domain
    assert report.halted_early == (not valid)
    if not valid:
        finding = only(report, FindingKind.VACUOUS_PRECONDITION)
        indices = finding.details["conflicting_indices"]
        assert isinstance(indices, list)
        subset = [pre[i] for i in indices if isinstance(i, int)]
        assert len(subset) == len(indices)
        assert finding.details["conflicting_clauses"] == [c.source for c in subset]
        assert not _holds_everywhere(subset)
        assert finding.details["minimal"] is True
        for k in range(len(subset)):
            assert _holds_everywhere(subset[:k] + subset[k + 1 :])
        return
    # 4. redundancy
    expected_redundant: list[int] = []
    if len(pre) > 1:
        for i in range(len(pre)):
            others = _holds_everywhere(pre[:i] + pre[i + 1 :])
            if all(clause_holds(pre[i], env) for env in others):
                expected_redundant.append(i)
    redundant_findings = [
        f
        for f in of_kind(report, FindingKind.REDUNDANT_CLAUSE)
        if f.details["clause_kind"] == "requires"
    ]
    assert [f.details["clause_index"] for f in redundant_findings] == expected_redundant
    # ... and the guard role: removing clause i makes a later clause k raise
    for finding in redundant_findings:
        i = finding.details["clause_index"]
        assert isinstance(i, int)
        expected_guards = [
            pre[k].source
            for k in range(i + 1, len(pre))
            if any(
                raises_in_python(pre[k], env) for env in _holds_everywhere(pre[:i] + pre[i + 1 : k])
            )
            and not any(raises_in_python(pre[k], env) for env in _holds_everywhere(pre[:k]))
        ]
        assert finding.details["guards"] == expected_guards
        if expected_guards:
            event("redundant guard")
    # 6. partiality: some domain point passes the earlier clauses and makes clause i raise
    expected_partial = [
        i
        for i in range(len(pre))
        if any(raises_in_python(pre[i], env) for env in _holds_everywhere(pre[:i]))
    ]
    partial = of_kind(report, FindingKind.PARTIAL_CLAUSE)
    assert [f.details["clause_index"] for f in partial] == expected_partial
    for finding in partial:
        assert finding.witness is not None
        assert finding.witness.replay_matches is True


_POST_LEAVES = st.sampled_from(["x", "y", "result", "result", "0", "1", "2", "-1"])
_POST_TERMS = st.recursive(
    _POST_LEAVES,
    lambda inner: st.tuples(inner, st.sampled_from(["+", "-", "*", "//", "%"]), inner).map(
        lambda t: f"({t[0]} {t[1]} {t[2]})"
    ),
    max_leaves=3,
)
_POST_ATOMS = st.tuples(
    _POST_TERMS, st.sampled_from(["<", "<=", "==", "!=", ">"]), _POST_TERMS
).map(lambda t: f"{t[0]} {t[1]} {t[2]}")
_POST_CLAUSES = st.one_of(
    _POST_ATOMS,
    st.tuples(_POST_ATOMS, _POST_ATOMS).map(lambda t: f"({t[0]}) or ({t[1]})"),
    st.tuples(_ATOMS, _POST_ATOMS).map(lambda t: f"implies({t[0]}, {t[1]})"),
)
RESULTS = range(-3, 4)
RESULT_RANGE = "-3 <= result <= 3"
"""First postcondition of the generated specs: it makes the result space finite, so
every query that keeps it can be decided by enumeration."""


@settings(max_examples=80, derandomize=True, database=None, deadline=None)
@given(
    requires=st.lists(_CLAUSES, min_size=0, max_size=1),
    ensures=st.lists(_POST_CLAUSES, min_size=1, max_size=2),
)
def test_postcondition_verdicts_match_brute_force(requires: list[str], ensures: list[str]) -> None:
    lo, hi = DOMAIN.start, DOMAIN.stop - 1
    spec = build_spec(
        "f",
        XY,
        INT,
        requires=requires,
        ensures=[RESULT_RANGE, *ensures],
        meta=SpecMeta(domain_bounds={"x": (lo, hi), "y": (lo, hi)}),
    )
    post = spec.postconditions
    report = audit(spec, AuditConfig(timeout_ms=3000))
    valid = _holds_everywhere(spec.preconditions)
    if not valid:
        assert report.halted_early
        return
    # Every query that conjoins the result range is decided; the tautology query and
    # the redundancy query of the range clause itself range over all integers.
    unbounded = {CHECK_TAUTOLOGICAL_POSTCONDITION, redundancy_check_name(POST, 0)}
    for check in report.checks:
        if check.name not in unbounded:
            assert check.status is not SolverStatus.UNKNOWN, check
    for kind in kinds(report):
        event(f"finding: {kind.value}")
    pairs = [(env, r) for env in valid for r in RESULTS]

    def holding(clauses: Sequence[Clause]) -> list[tuple[dict[str, Any], int]]:
        return [(env, r) for env, r in pairs if all_hold(clauses, {**env, "result": r})]

    # 2. unsatisfiable spec
    acceptable = holding(post)
    assert (FindingKind.UNSATISFIABLE_SPEC in kinds(report)) == (not acceptable)
    # 5. under-specified output: some valid input with two acceptable results
    per_input: dict[tuple[int, int], int] = {}
    for env, _ in acceptable:
        key = (env["x"], env["y"])
        per_input[key] = per_input.get(key, 0) + 1
    underspecified = any(count > 1 for count in per_input.values())
    assert (FindingKind.UNDERSPECIFIED_OUTPUT in kinds(report)) == underspecified
    if underspecified:
        witness = only(report, FindingKind.UNDERSPECIFIED_OUTPUT).witness
        assert witness is not None
        assert witness.replay_matches is True
    # 4. redundancy of every clause but the range clause
    reported = {
        f.details["clause_index"]: f
        for f in of_kind(report, FindingKind.REDUNDANT_CLAUSE)
        if f.details["clause_kind"] == "ensures"
    }

    def raises_somewhere(k: int, prefix: Sequence[Clause]) -> bool:
        return any(raises_in_python(post[k], {**env, "result": r}) for env, r in holding(prefix))

    for j in range(1, len(post)):
        others = holding(post[:j] + post[j + 1 :])
        redundant = all(clause_holds(post[j], {**env, "result": r}) for env, r in others)
        assert (j in reported) == redundant, (j, post[j].source)
        if redundant:
            expected_guards = [
                post[k].source
                for k in range(j + 1, len(post))
                if raises_somewhere(k, post[:j] + post[j + 1 : k])
                and not raises_somewhere(k, post[:k])
            ]
            assert reported[j].details["guards"] == expected_guards
            if expected_guards:
                event("redundant guard")
    # 6. partiality: an accepted (input, result) prefix on which clause j raises
    expected_partial = [
        j
        for j in range(len(post))
        if any(raises_in_python(post[j], {**env, "result": r}) for env, r in holding(post[:j]))
    ]
    partial = [
        f
        for f in of_kind(report, FindingKind.PARTIAL_CLAUSE)
        if f.details["clause_kind"] == "ensures"
    ]
    assert [f.details["clause_index"] for f in partial] == expected_partial
    for finding in partial:
        assert finding.witness is not None
        assert finding.witness.replay_matches is True
