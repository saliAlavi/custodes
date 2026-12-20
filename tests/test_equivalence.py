"""Tests for Engine 3, :mod:`custodes.engines.equivalence` (SPECS.md §6 Engine 3).

Every verdict comes from real Z3 queries (through
:func:`custodes.engines.search.search`), and every disagreement witness is
checked independently with the concrete evaluator (:mod:`custodes.ir.evaluator`),
the reference for Python semantics.  A Hypothesis differential suite compares
the verdicts with brute-force enumeration over a bounded integer domain.

Layout: signatures; equivalent specs (syntactic variants, renamed and permuted
parameters, definedness); precondition and postcondition disagreements;
``domain_bounds``; implication; ``unknown``; clustering and disambiguation
questions; SMT-LIB2 specs; abstractions and witness replay; quantified specs
(with the bounded-retry path pinned in a fresh interpreter); determinism.
"""

from __future__ import annotations

import itertools
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from hypothesis import event, given, settings
from hypothesis import strategies as st
from pydantic import JsonValue

from custodes.adapters.python_adapter import load_python_source
from custodes.adapters.smtlib_adapter import load_smtlib_source
from custodes.config import DEFAULT_CONFIG, AuditConfig
from custodes.engines.equivalence import (
    QUERY_POSTCONDITION,
    QUERY_PRECONDITION,
    QUERY_SHARED_DOMAIN,
    check_equivalence,
    check_implication,
    cluster_specs,
)
from custodes.errors import SignatureMismatchError
from custodes.ir.evaluator import PyValue, all_hold
from custodes.ir.parser import build_spec
from custodes.ir.schema import (
    BOOL,
    INT,
    REAL,
    STR,
    Clause,
    ClauseKind,
    ClauseLanguage,
    Param,
    SpecIR,
    SpecMeta,
    TypeInfo,
    seq_of,
)
from custodes.reporting.models import (
    ClusteringReport,
    Disagreement,
    EquivalenceReport,
    EquivalenceStatus,
    Finding,
    FindingKind,
    Severity,
    SolverStatus,
    Verdict,
)

CONFIG = AuditConfig(timeout_ms=10_000)
FIXTURES = Path(__file__).parent / "fixtures"

INT_LIST = seq_of(INT)
X = [Param(name="x", type=INT)]
XY = [Param(name="x", type=INT), Param(name="y", type=INT)]
XS = [Param(name="xs", type=INT_LIST)]
BA = [Param(name="balance", type=INT), Param(name="amount", type=INT)]

WITHDRAW_PRE = ["balance >= 0", "amount > 0"]
WITHDRAW_TIGHT = [
    "result >= 0",
    "implies(amount <= balance, result == balance - amount)",
    "implies(amount > balance, result == balance)",
]
MAXIMUM = [
    "forall('i', 0, len(xs), result >= xs[i])",
    "exists('i', 0, len(xs), result == xs[i])",
]

SAT, UNSAT, UNKNOWN = SolverStatus.SAT, SolverStatus.UNSAT, SolverStatus.UNKNOWN
EQUIVALENT = EquivalenceStatus.EQUIVALENT
INEQUIVALENT = EquivalenceStatus.INEQUIVALENT


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def spec(
    params: Sequence[Param],
    requires: Sequence[str] = (),
    ensures: Sequence[str] = (),
    *,
    name: str = "f",
    returns: TypeInfo = INT,
    bounds: Mapping[str, tuple[int, int]] | None = None,
) -> SpecIR:
    meta = SpecMeta(domain_bounds=dict(bounds)) if bounds else None
    return build_spec(name, params, returns, requires=requires, ensures=ensures, meta=meta)


def withdraw(ensures: Sequence[str], requires: Sequence[str] = WITHDRAW_PRE, **kw: Any) -> SpecIR:
    return spec(BA, requires, ensures, name="withdraw", **kw)


def smt_clause(kind: ClauseKind, source: str) -> Clause:
    return Clause(kind=kind, source=source, language=ClauseLanguage.SMTLIB)


def load_fixture(file: str, function: str) -> SpecIR:
    units = load_smtlib_source((FIXTURES / file).read_text(), origin=file)
    [unit] = [u for u in units if u.spec.name == function]
    return unit.spec


def compare(a: SpecIR, b: SpecIR, config: AuditConfig = CONFIG) -> EquivalenceReport:
    return check_equivalence(a, b, config)


def kinds(findings: Sequence[Finding]) -> list[FindingKind]:
    return [f.kind for f in findings]


def only(report: EquivalenceReport, kind: FindingKind) -> Finding:
    """The single finding of ``kind`` (fails if there is not exactly one)."""
    found = [f for f in report.findings if f.kind is kind]
    assert len(found) == 1, report.findings
    return found[0]


def env_of(spec_: SpecIR, a: SpecIR, inputs: Mapping[str, JsonValue]) -> dict[str, PyValue]:
    """``inputs`` (keyed by A's parameter names) keyed by ``spec_``'s names, by position."""
    env: dict[str, PyValue] = {}
    for pa, ps in zip(a.params, spec_.params, strict=True):
        value = inputs[pa.name]
        assert not isinstance(value, dict)
        env[ps.name] = value
    return env


def num(value: object) -> int:
    """``value`` as an ``int`` (fails if it is anything else, ``bool`` included)."""
    assert isinstance(value, int), value
    assert not isinstance(value, bool), value
    return value


def in_domain(spec_: SpecIR, env: Mapping[str, PyValue]) -> bool:
    return all(lo <= num(env[name]) <= hi for name, (lo, hi) in spec_.meta.domain_bounds.items())


def accepts(spec_: SpecIR, a: SpecIR, inputs: Mapping[str, JsonValue]) -> bool:
    """Does ``spec_`` accept ``inputs`` in Python (domain and preconditions)?"""
    env = env_of(spec_, a, inputs)
    return in_domain(spec_, env) and all_hold(spec_.preconditions, env)


def allows(spec_: SpecIR, a: SpecIR, inputs: Mapping[str, JsonValue], result: JsonValue) -> bool:
    """Does ``spec_`` allow ``result`` for ``inputs`` in Python?"""
    assert not isinstance(result, dict)
    env = {**env_of(spec_, a, inputs), "result": result}
    return all_hold(spec_.postconditions, env)


def assert_genuine(disagreement: Disagreement, a: SpecIR, b: SpecIR) -> None:
    """Check a disagreement against both specs with the concrete evaluator."""
    inputs = disagreement.inputs
    assert [p.name for p in a.params] == list(inputs)
    env_a, env_b = env_of(a, a, inputs), env_of(b, a, inputs)
    assert in_domain(a, env_a), inputs
    assert in_domain(b, env_b), inputs
    if disagreement.kind == "precondition":
        assert disagreement.candidate_output is None
        assert {disagreement.spec_a_verdict, disagreement.spec_b_verdict} == {
            Verdict.ACCEPTS,
            Verdict.REJECTS,
        }
        assert accepts(a, a, inputs) == (disagreement.spec_a_verdict is Verdict.ACCEPTS)
        assert accepts(b, a, inputs) == (disagreement.spec_b_verdict is Verdict.ACCEPTS)
    else:
        assert {disagreement.spec_a_verdict, disagreement.spec_b_verdict} == {
            Verdict.ALLOWS,
            Verdict.FORBIDS,
        }
        assert accepts(a, a, inputs), inputs
        assert accepts(b, a, inputs), inputs
        result = disagreement.candidate_output
        assert allows(a, a, inputs, result) == (disagreement.spec_a_verdict is Verdict.ALLOWS)
        assert allows(b, a, inputs, result) == (disagreement.spec_b_verdict is Verdict.ALLOWS)


def assert_report_genuine(report: EquivalenceReport, a: SpecIR, b: SpecIR) -> None:
    for disagreement in (report.precondition_disagreement, report.postcondition_disagreement):
        if disagreement is not None:
            assert_genuine(disagreement, a, b)


def assert_equivalent(report: EquivalenceReport) -> None:
    assert report.status is EQUIVALENT, report
    assert (report.precondition_status, report.postcondition_status) == (UNSAT, UNSAT)
    assert report.precondition_disagreement is None
    assert report.postcondition_disagreement is None
    assert not any(f.severity is Severity.WARNING for f in report.findings), report.findings


# ---------------------------------------------------------------------------
# Signatures
# ---------------------------------------------------------------------------


def test_a_different_number_of_parameters_is_a_signature_mismatch() -> None:
    a = spec(XY, name="add")
    b = spec(X, name="inc")
    with pytest.raises(SignatureMismatchError) as caught:
        check_equivalence(a, b, CONFIG)
    message = str(caught.value)
    assert "spec A (`add`)" in message
    assert "spec B (`inc`)" in message
    assert "`add(x: int, y: int) -> int` takes 2 parameters" in message
    assert "`inc(x: int) -> int` takes 1" in message


def test_a_different_parameter_type_is_a_signature_mismatch() -> None:
    a = spec(XY, name="f")
    b = spec([Param(name="x", type=INT), Param(name="z", type=REAL)], name="g")
    with pytest.raises(SignatureMismatchError, match=r"parameter 2 is `y: int` in `f` but "):
        check_equivalence(a, b, CONFIG)
    with pytest.raises(SignatureMismatchError, match=r"`z: float` in `g`"):
        check_equivalence(a, b, CONFIG)


def test_a_different_return_type_is_a_signature_mismatch() -> None:
    a = spec(X, name="f")
    b = spec(X, name="g", returns=BOOL)
    with pytest.raises(SignatureMismatchError, match=r"`f` returns int but `g` returns bool"):
        check_equivalence(a, b, CONFIG)


def test_list_element_types_are_part_of_the_signature() -> None:
    a = spec(XS, returns=INT_LIST)
    b = spec([Param(name="xs", type=seq_of(REAL))], returns=INT_LIST)
    with pytest.raises(SignatureMismatchError, match=r"list\[int\].*list\[float\]"):
        check_equivalence(a, b, CONFIG)


def test_check_implication_rejects_incompatible_signatures() -> None:
    with pytest.raises(SignatureMismatchError):
        check_implication(spec(X), spec(XY), CONFIG)


def test_cluster_specs_rejects_incompatible_signatures() -> None:
    specs = [spec(X, ensures=["result == x"]), spec(X, ensures=["result == x"]), spec(XY)]
    with pytest.raises(
        SignatureMismatchError, match=r"cannot cluster the specs: spec 0 \(`f`\) and spec 2"
    ):
        cluster_specs(specs, CONFIG)


# ---------------------------------------------------------------------------
# Equivalent specs
# ---------------------------------------------------------------------------


def test_identical_specs_are_equivalent() -> None:
    a = withdraw(WITHDRAW_TIGHT)
    assert_equivalent(compare(a, a))
    report = compare(a, withdraw(WITHDRAW_TIGHT))
    assert_equivalent(report)
    assert report.findings == []
    assert (report.spec_a, report.spec_b) == ("withdraw", "withdraw")


@pytest.mark.parametrize(
    ("params", "a", "b"),
    [
        # negation and literal forms
        (X, (["x > 0"], []), (["not x <= 0"], [])),
        (X, (["x > 0"], []), (["x >= 1"], [])),
        (X, (["x != 0"], []), (["not (x == 0)"], [])),
        # chained comparison vs split clauses vs `and`
        (X, (["0 < x < 10"], []), (["x > 0", "x < 10"], [])),
        (X, (["0 < x < 10"], []), (["x > 0 and 10 > x"], [])),
        # implies vs or
        (X, ([], ["implies(x > 0, result == x)"]), ([], ["x <= 0 or result == x"])),
        (XY, ([], ["implies(x > y, result == x)"]), ([], ["not (x > y) or result == x"])),
        # builtins vs their definitions
        (X, ([], ["result == abs(x)"]), ([], ["result == (x if x >= 0 else -x)"])),
        (
            XY,
            ([], ["result == max(x, y)"]),
            ([], ["result >= x", "result >= y", "result == x or result == y"]),
        ),
        (X, (["x % 2 == 0"], []), (["x // 2 * 2 == x"], [])),
        (X, ([], ["result == x * 2"]), ([], ["result - x == x"])),
        # clause order and duplication do not matter
        (
            XY,
            (["x > 0", "y > 0"], ["result == x + y"]),
            (["y > 0", "x > 0", "x > 0"], ["result - y == x"]),
        ),
        # a precondition that raises is a violated precondition (ADR 0002)
        (XY, (["x // y > 0"], []), (["y != 0 and x // y > 0"], [])),
        # postconditions only matter on the valid inputs
        (X, (["x > 0"], ["result == x"]), (["x > 0"], ["result == abs(x)"])),
    ],
)
def test_syntactically_different_but_equivalent_specs_are_equivalent(
    params: list[Param], a: tuple[list[str], list[str]], b: tuple[list[str], list[str]]
) -> None:
    spec_a = spec(params, *a)
    spec_b = spec(params, *b)
    assert_equivalent(compare(spec_a, spec_b))
    assert_equivalent(compare(spec_b, spec_a))


def test_renamed_parameters_are_matched_by_position() -> None:
    a = withdraw(WITHDRAW_TIGHT)
    renamed = [Param(name="bal", type=INT), Param(name="amt", type=INT)]
    b = spec(
        renamed,
        ["bal >= 0", "amt > 0"],
        ["result >= 0", "implies(amt <= bal, result == bal - amt)", "result == bal or amt <= bal"],
        name="debit",
    )
    report = compare(a, b)
    assert_equivalent(report)
    assert (report.spec_a, report.spec_b) == ("withdraw", "debit")


def test_parameters_with_swapped_names_are_matched_by_position_not_by_name() -> None:
    a = spec(XY, ["x > y"])
    yx = [Param(name="y", type=INT), Param(name="x", type=INT)]
    assert_equivalent(compare(a, spec(yx, ["y > x"])))  # b's `y` is a's `x`
    b = spec(yx, ["x > y"])
    report = compare(a, b)
    assert report.status is INEQUIVALENT
    assert report.precondition_status is SAT
    disagreement = report.precondition_disagreement
    assert disagreement is not None
    assert list(disagreement.inputs) == ["x", "y"]  # spec A's names
    assert_genuine(disagreement, a, b)


def test_a_spec_without_clauses_is_equivalent_to_tautological_clauses() -> None:
    assert_equivalent(compare(spec(X), spec(X, ["x == x"], ["result == result or x > x"])))


# ---------------------------------------------------------------------------
# Precondition disagreements
# ---------------------------------------------------------------------------


def test_a_precondition_disagreement_has_a_genuine_witness_and_verdicts() -> None:
    a = withdraw(["result == balance - amount"])
    b = withdraw(["result == balance - amount"], requires=["balance >= 0", "amount >= 0"])
    report = compare(a, b)
    assert report.status is INEQUIVALENT
    assert (report.precondition_status, report.postcondition_status) == (SAT, UNSAT)
    disagreement = report.precondition_disagreement
    assert disagreement is not None
    assert report.postcondition_disagreement is None
    assert disagreement.kind == "precondition"
    assert disagreement.inputs["amount"] == 0  # the only inputs B accepts and A rejects
    assert (disagreement.spec_a_verdict, disagreement.spec_b_verdict) == (
        Verdict.REJECTS,
        Verdict.ACCEPTS,
    )
    assert_genuine(disagreement, a, b)
    finding = only(report, FindingKind.PRECONDITION_DISAGREEMENT)
    assert finding.severity is Severity.WARNING
    assert finding.solver_status is SAT
    assert finding.function == "withdraw"
    assert finding.clause == "amount > 0"
    assert finding.message.startswith("Spec B (`withdraw`) accepts the input balance=")
    assert "but spec A (`withdraw`) rejects it: its precondition `amount > 0` does not hold" in (
        finding.message
    )
    assert finding.witness is not None
    assert finding.witness.inputs == disagreement.inputs
    assert finding.witness.outputs == {}
    assert finding.witness.replayed is True
    assert finding.witness.replay_matches is True
    assert finding.details["query"] == QUERY_PRECONDITION
    assert finding.details["spec_a_verdict"] == "REJECTS"
    assert finding.details["failing_clauses"] == ["amount > 0"]


def test_swapping_the_specs_swaps_the_precondition_verdicts() -> None:
    a = spec(X, ["x >= 0"])
    b = spec(X, ["x > 0"])
    forward = compare(a, b).precondition_disagreement
    backward = compare(b, a).precondition_disagreement
    assert forward is not None
    assert backward is not None
    assert (forward.spec_a_verdict, forward.spec_b_verdict) == (Verdict.ACCEPTS, Verdict.REJECTS)
    assert (backward.spec_a_verdict, backward.spec_b_verdict) == (
        Verdict.REJECTS,
        Verdict.ACCEPTS,
    )
    assert forward.inputs == backward.inputs == {"x": 0}


def test_a_precondition_that_raises_rejects_the_input() -> None:
    a = spec(XY, ["x // y >= 0"])
    b = spec(XY, ["implies(y != 0, x // y >= 0)"])
    report = compare(a, b)
    disagreement = report.precondition_disagreement
    assert disagreement is not None
    assert disagreement.inputs["y"] == 0  # A's clause raises ZeroDivisionError there
    assert (disagreement.spec_a_verdict, disagreement.spec_b_verdict) == (
        Verdict.REJECTS,
        Verdict.ACCEPTS,
    )
    assert_genuine(disagreement, a, b)


def test_several_failing_preconditions_are_all_named() -> None:
    a = spec(XY)
    b = spec(XY, ["x > 0", "y > 0"])
    report = compare(a, b)
    finding = only(report, FindingKind.PRECONDITION_DISAGREEMENT)
    disagreement = report.precondition_disagreement
    assert disagreement is not None
    assert disagreement.spec_b_verdict is Verdict.REJECTS
    failing = finding.details["failing_clauses"]
    assert isinstance(failing, list)
    assert failing
    for clause in failing:
        assert clause in ("x > 0", "y > 0")
        assert f"`{clause}`" in finding.message
    if len(failing) == 2:
        assert "preconditions `x > 0` and `y > 0` do not hold" in finding.message


def test_a_finding_points_at_the_failing_clause_of_the_rejecting_spec() -> None:
    source = (
        "from custodes import ensures, requires\n"
        "\n"
        "@requires('balance >= 0')\n"
        "@requires('amount > 0')\n"
        "@ensures('result == balance - amount')\n"
        "def strict(balance: int, amount: int) -> int:\n"
        "    return balance - amount\n"
        "\n"
        "@requires('balance >= 0')\n"
        "@requires('amount >= 0')\n"
        "@ensures('result == balance - amount')\n"
        "def lenient(balance: int, amount: int) -> int:\n"
        "    return balance - amount\n"
    )
    strict, lenient = (unit.spec for unit in load_python_source(source, origin="bank.py"))
    finding = only(compare(lenient, strict), FindingKind.PRECONDITION_DISAGREEMENT)
    assert finding.function == "lenient vs strict"
    assert finding.clause == "amount > 0"
    assert finding.location is not None
    assert (finding.location.path, finding.location.line) == ("bank.py", 4)
    assert "`amount > 0` (line 4) does not hold" in finding.message


# ---------------------------------------------------------------------------
# Postcondition disagreements
# ---------------------------------------------------------------------------


def test_a_postcondition_disagreement_on_withdraw_allows_and_forbids() -> None:
    tight = withdraw(WITHDRAW_TIGHT)
    overdraft = withdraw(["result == balance - amount"])
    report = compare(tight, overdraft)
    assert report.status is INEQUIVALENT
    assert (report.precondition_status, report.postcondition_status) == (UNSAT, SAT)
    disagreement = report.postcondition_disagreement
    assert disagreement is not None
    assert report.precondition_disagreement is None
    assert disagreement.kind == "postcondition"
    assert num(disagreement.inputs["amount"]) > num(disagreement.inputs["balance"])
    assert_genuine(disagreement, tight, overdraft)
    finding = only(report, FindingKind.POSTCONDITION_DISAGREEMENT)
    assert finding.severity is Severity.WARNING
    assert finding.solver_status is SAT
    assert finding.details["query"] == QUERY_POSTCONDITION
    witness = finding.witness
    assert witness is not None
    assert witness.inputs == disagreement.inputs
    assert witness.outputs == {"result": disagreement.candidate_output}
    assert witness.replayed is True
    assert witness.replay_matches is True
    result = disagreement.candidate_output
    allowing = "A" if disagreement.spec_a_verdict is Verdict.ALLOWS else "B"
    assert f"spec {allowing} (`withdraw`) allows result={result!r} but spec" in finding.message
    assert finding.message.startswith("For the input balance=")
    assert "which both specs accept" in finding.message


def test_the_withdraw_example_from_the_specs_md() -> None:
    """``balance=0, amount=10``: the overdraft spec allows ``-10``, the strict one forbids it."""
    pinned = {"balance": (0, 0), "amount": (10, 10)}
    overdraft = withdraw(["result == balance - amount"], bounds=pinned)
    strict = withdraw(["result == balance - amount", "result >= 0"])
    report = compare(overdraft, strict)
    disagreement = report.postcondition_disagreement
    assert disagreement is not None
    assert disagreement.inputs == {"balance": 0, "amount": 10}
    assert disagreement.candidate_output == -10
    assert (disagreement.spec_a_verdict, disagreement.spec_b_verdict) == (
        Verdict.ALLOWS,
        Verdict.FORBIDS,
    )
    finding = only(report, FindingKind.POSTCONDITION_DISAGREEMENT)
    assert finding.message == (
        "For the input balance=0, amount=10, which both specs accept, spec A (`withdraw`) "
        "allows result=-10 but spec B (`withdraw`) forbids it: its postcondition `result >= 0` "
        "does not hold. The specs disagree on which outputs are correct."
    )
    clustering = cluster_specs([overdraft, strict], CONFIG)
    [question] = clustering.questions
    assert question.prompt == "When balance=0 and amount=10, should result=-10 be allowed?"
    assert question.kind == "postcondition_conflict"
    assert (question.spec_a_verdict, question.spec_b_verdict) == (Verdict.ALLOWS, Verdict.FORBIDS)
    assert question.model_dump(mode="json") == {
        "kind": "postcondition_conflict",
        "inputs": {"balance": 0, "amount": 10},
        "candidate_output": -10,
        "spec_a_verdict": "ALLOWS",
        "spec_b_verdict": "FORBIDS",
        "prompt": "When balance=0 and amount=10, should result=-10 be allowed?",
        "cluster_a": 0,
        "cluster_b": 1,
    }


def test_both_disagreements_are_reported_together() -> None:
    a = spec(X, ["x >= 0"], ["result == x + 1"])
    b = spec(X, ["x > 0"], ["result == x"])
    report = compare(a, b)
    assert (report.precondition_status, report.postcondition_status) == (SAT, SAT)
    assert_report_genuine(report, a, b)
    assert kinds(report.findings) == [
        FindingKind.PRECONDITION_DISAGREEMENT,
        FindingKind.POSTCONDITION_DISAGREEMENT,
    ]


def test_a_postcondition_disagreement_on_bool_and_list_results() -> None:
    a = spec(XS, ensures=["result == (len(xs) > 0)"], returns=BOOL)
    b = spec(XS, ensures=["result == (len(xs) > 1)"], returns=BOOL)
    report = compare(a, b)
    disagreement = report.postcondition_disagreement
    assert disagreement is not None
    xs = disagreement.inputs["xs"]
    assert isinstance(xs, list)
    assert len(xs) == 1
    assert_report_genuine(report, a, b)
    c = spec(XS, ensures=["len(result) == len(xs)"], returns=INT_LIST)
    d = spec(XS, ensures=["result == xs"], returns=INT_LIST)
    report = compare(c, d)
    assert report.status is INEQUIVALENT
    disagreement = report.postcondition_disagreement
    assert disagreement is not None
    assert (disagreement.spec_a_verdict, disagreement.spec_b_verdict) == (
        Verdict.ALLOWS,
        Verdict.FORBIDS,
    )
    assert_genuine(disagreement, c, d)


# ---------------------------------------------------------------------------
# domain_bounds
# ---------------------------------------------------------------------------


def test_domain_bounds_restrict_every_query() -> None:
    a = spec(X, ["x >= 0"])
    b = spec(X, ["x >= 0", "x <= 100"])
    unbounded = compare(a, b)
    assert unbounded.status is INEQUIVALENT
    assert unbounded.precondition_disagreement is not None
    assert num(unbounded.precondition_disagreement.inputs["x"]) > 100
    assert_equivalent(compare(spec(X, ["x >= 0"], bounds={"x": (0, 100)}), b))
    assert_equivalent(compare(a, spec(X, ["x >= 0", "x <= 100"], bounds={"x": (-5, 100)})))
    wider = spec(X, ["x >= 0"], bounds={"x": (0, 200)})
    report = compare(wider, b)
    disagreement = report.precondition_disagreement
    assert disagreement is not None
    assert 101 <= num(disagreement.inputs["x"]) <= 200
    assert_genuine(disagreement, wider, b)


def test_domain_bounds_of_spec_b_use_its_own_parameter_names() -> None:
    a = spec(XY, ["x > 0"], ["result == x - y"])
    renamed = [Param(name="p", type=INT), Param(name="q", type=INT)]
    b = spec(renamed, [], ["result == p - q"], bounds={"p": (1, 50), "q": (-3, 3)})
    assert_equivalent(compare(a, b))  # D_b excludes every p <= 0
    c = spec(renamed, [], ["result == p - q"], bounds={"q": (-3, 3)})
    report = compare(a, c)
    disagreement = report.precondition_disagreement
    assert disagreement is not None
    assert num(disagreement.inputs["x"]) <= 0
    assert -3 <= num(disagreement.inputs["y"]) <= 3
    assert_genuine(disagreement, a, c)


def test_specs_whose_domain_bounds_do_not_overlap_are_not_reported_equivalent() -> None:
    """With D_a ∧ D_b empty both queries are trivially UNSAT: that is no evidence of equivalence."""
    a = spec(X, ["x >= 0"], ["result == 1"], bounds={"x": (0, 5)})
    b = spec(X, ["x < 0"], ["result == 2"], bounds={"x": (10, 20)})
    report = compare(a, b)
    assert report.status is EquivalenceStatus.UNKNOWN
    assert report.precondition_disagreement is None
    assert report.postcondition_disagreement is None
    finding = only(report, FindingKind.PRECONDITION_DISAGREEMENT)
    assert finding.severity is Severity.WARNING
    assert finding.witness is None
    assert finding.details["query"] == QUERY_SHARED_DOMAIN
    assert finding.details["domain_bounds_a"] == {"x": [0, 5]}
    assert finding.details["domain_bounds_b"] == {"x": [10, 20]}
    assert "no input in common" in finding.message
    assert "x in [0, 5]" in finding.message
    assert "x in [10, 20]" in finding.message
    assert check_implication(a, b, CONFIG) is UNKNOWN
    assert check_implication(b, a, CONFIG) is UNKNOWN
    clustering = cluster_specs([a, b], CONFIG)
    assert clustering.clusters == [[0], [1]]
    assert clustering.unknown_pairs == [(0, 1)]
    assert clustering.questions == []
    # Bounds that overlap in one point are a non-empty shared domain.
    touching = spec(X, ["x >= 0"], ["result == 1"], bounds={"x": (5, 9)})
    assert_equivalent(compare(a, touching))


def test_an_implication_over_inputs_no_spec_pair_accepts_is_not_a_proof() -> None:
    """Disjoint preconditions leave no shared valid input: Q_a ⇒ Q_b would hold vacuously."""
    a = spec(X, ["x >= 0"], ["result == 1"])
    b = spec(X, ["x < 0"], ["result == 2"])
    assert check_implication(a, b, CONFIG) is UNKNOWN
    assert compare(a, b).status is INEQUIVALENT  # the preconditions disagree
    c = spec(X, ["x >= 0"], ["result >= 0"])
    assert check_implication(a, c, CONFIG) is UNSAT


def test_postconditions_are_compared_only_on_the_shared_valid_domain() -> None:
    a = spec(X, ["x > 0"], ["result == x"])
    b = spec(X, ["x > 5"], ["result == abs(x)"])
    report = compare(a, b)
    assert (report.precondition_status, report.postcondition_status) == (SAT, UNSAT)


# ---------------------------------------------------------------------------
# Implication
# ---------------------------------------------------------------------------


def test_check_implication_in_both_directions() -> None:
    tight = withdraw(WITHDRAW_TIGHT)
    weak = withdraw(["result >= 0"])
    assert check_implication(tight, weak, CONFIG) is UNSAT
    assert check_implication(weak, tight, CONFIG) is SAT
    assert check_implication(tight, tight, CONFIG) is UNSAT


def test_check_implication_holds_only_on_the_shared_domain() -> None:
    a = spec(X, ["x > 0"], ["result == x"])
    b = spec(X, [], ["result == abs(x)"])
    assert check_implication(a, b, CONFIG) is UNSAT  # x > 0 on the shared domain
    assert check_implication(b, a, CONFIG) is UNSAT
    c = spec(X, [], ["result == x"])
    assert check_implication(c, b, CONFIG) is SAT  # x < 0
    bounded = spec(X, [], ["result == x"], bounds={"x": (0, 10)})
    assert check_implication(bounded, b, CONFIG) is UNSAT


def test_check_implication_with_renamed_parameters_and_smtlib() -> None:
    smt = load_fixture("smt_withdraw.smt2", "withdraw")
    renamed = [Param(name="b", type=INT), Param(name="a", type=INT)]
    weak = spec(renamed, ["b >= 0", "a > 0"], ["result <= b"])
    assert check_implication(smt, weak, CONFIG) is UNSAT
    assert check_implication(weak, smt, CONFIG) is SAT


# ---------------------------------------------------------------------------
# unknown
# ---------------------------------------------------------------------------

XYZ = [Param(name="x", type=INT), Param(name="y", type=INT), Param(name="z", type=INT)]
POSITIVE = ["x > 0", "y > 0", "z > 0"]
# Equivalent (Fermat's last theorem for n = 3), but no SMT solver can prove it.
FERMAT_POST = "result == (x * x * x + y * y * y == z * z * z)"
FERMAT_A = spec(XYZ, POSITIVE, [FERMAT_POST], returns=BOOL)
FERMAT_B = spec(XYZ, POSITIVE, ["not result"], returns=BOOL)
TINY = AuditConfig(timeout_ms=100)


def test_an_undecided_query_makes_the_comparison_unknown() -> None:
    report = compare(FERMAT_A, FERMAT_B, TINY)
    assert report.status is EquivalenceStatus.UNKNOWN
    assert report.precondition_status is UNSAT  # identical preconditions
    assert report.postcondition_status is UNKNOWN
    assert report.precondition_disagreement is None
    assert report.postcondition_disagreement is None
    finding = only(report, FindingKind.SOLVER_UNKNOWN)
    assert finding.severity is Severity.WARNING
    assert finding.solver_status is UNKNOWN
    assert finding.details["query"] == QUERY_POSTCONDITION
    assert finding.details["bounded_retry"] is False  # no quantifier: nothing to retry
    assert "allow the same outputs" in finding.message
    assert "not treated as agreement" in finding.message
    assert kinds(report.findings) == [FindingKind.SOLVER_UNKNOWN]


def test_check_implication_reports_unknown() -> None:
    assert check_implication(FERMAT_B, FERMAT_A, TINY) is UNKNOWN


def test_a_sat_query_decides_inequivalence_even_when_the_other_is_unknown() -> None:
    a = spec(XYZ, ["x > 1", *POSITIVE], [FERMAT_POST], returns=BOOL)
    report = compare(a, FERMAT_B, TINY)
    assert report.status is INEQUIVALENT
    assert report.precondition_status is SAT
    assert report.postcondition_status is UNKNOWN
    assert kinds(report.findings) == [
        FindingKind.PRECONDITION_DISAGREEMENT,
        FindingKind.SOLVER_UNKNOWN,
    ]
    assert_report_genuine(report, a, FERMAT_B)


# ---------------------------------------------------------------------------
# Clustering and disambiguation questions
# ---------------------------------------------------------------------------

POST_PROMPT = re.compile(
    r"When balance=(-?\d+) and amount=(-?\d+), should result=(-?\d+) be allowed\?"
)


def assert_question_genuine(report: ClusteringReport, specs: Sequence[SpecIR]) -> None:
    """Every question is a real disagreement between a member of cluster A and cluster B's first.

    With equal ``domain_bounds`` everywhere the member is cluster A's representative; with
    different bounds it is the first member of cluster A that cluster B's first member
    disagreed with.
    """
    for question in report.questions:
        b = specs[report.clusters[question.cluster_b][0]]
        assert question.cluster_a < question.cluster_b
        disagreement = Disagreement(
            kind="postcondition" if question.kind == "postcondition_conflict" else "precondition",
            inputs=question.inputs,
            candidate_output=question.candidate_output,
            spec_a_verdict=question.spec_a_verdict,
            spec_b_verdict=question.spec_b_verdict,
        )
        backed = False
        for member in report.clusters[question.cluster_a]:
            try:
                assert_genuine(disagreement, specs[member], b)
            except AssertionError:
                continue
            backed = True
            break
        assert backed, f"no member of cluster {question.cluster_a} backs {question}"


def assert_clusters_pairwise_equivalent(report: ClusteringReport, specs: Sequence[SpecIR]) -> None:
    """Members of one cluster are equivalent to each other (on their shared domains)."""
    for members in report.clusters:
        for i, j in itertools.combinations(members, 2):
            assert compare(specs[i], specs[j]).status is EQUIVALENT, (i, j)


def test_six_withdraw_specs_form_three_clusters() -> None:
    specs = [
        withdraw(WITHDRAW_TIGHT),  # 0: refuse an overdraft
        withdraw(["result == balance - amount"]),  # 1: allow an overdraft
        withdraw(["result == (balance - amount if amount <= balance else balance)"]),  # 0
        withdraw(["result == max(balance - amount, 0)"]),  # 2: empty the account
        withdraw(["result + amount == balance"]),  # 1
        withdraw(["result == (balance - amount if balance >= amount else 0)"]),  # 2
    ]
    report = cluster_specs(specs, CONFIG)
    assert report.clusters == [[0, 2], [1, 4], [3, 5]]
    assert report.agreement_rate == pytest.approx(2 / 6)
    assert report.unknown_pairs == []
    assert [(q.cluster_a, q.cluster_b) for q in report.questions] == [(0, 1), (0, 2), (1, 2)]
    for question in report.questions:
        assert question.kind == "postcondition_conflict"  # the preconditions all agree
        match = POST_PROMPT.fullmatch(question.prompt)
        assert match is not None, question.prompt
        assert question.inputs == {"balance": int(match[1]), "amount": int(match[2])}
        assert question.candidate_output == int(match[3])
    assert_question_genuine(report, specs)


def test_clusters_are_ordered_by_first_member_and_rate_uses_the_largest() -> None:
    specs = [
        spec(X, [], ["result == x"]),
        spec(X, [], ["result == x + 1"]),
        spec(X, [], ["result - 1 == x"]),
        spec(X, [], ["result == 1 + x"]),
        spec(X, [], ["result + 0 == x"]),
    ]
    report = cluster_specs(specs, CONFIG)
    assert report.clusters == [[0, 4], [1, 2, 3]]
    assert report.agreement_rate == pytest.approx(3 / 5)
    [question] = report.questions
    assert (question.cluster_a, question.cluster_b) == (0, 1)
    assert_question_genuine(report, specs)


def test_cluster_specs_uses_the_default_config_when_none_is_given() -> None:
    """SPECS.md §6 calls ``cluster_specs(specs)``; the config is optional (G11)."""
    specs = [spec(X, [], ["result == x + 1"]), spec(X, [], ["result - 1 == x"])]
    report = cluster_specs(specs)
    assert report.clusters == [[0, 1]]
    assert report == cluster_specs(specs, DEFAULT_CONFIG)


def test_equivalence_module_doctests() -> None:
    import doctest

    from custodes.engines import equivalence

    failures, tried = doctest.testmod(equivalence)
    assert tried > 0
    assert failures == 0


def test_clusters_with_different_domain_bounds_do_not_rely_on_transitivity() -> None:
    """Equivalence on D_a ∧ D_b is not transitive, so a candidate must match every member.

    ``a`` (x in [0, 10]) is equivalent to both ``b`` and ``c``, which differ at x=-1
    (``b`` forbids result=-1, ``c`` allows it).  Comparing ``c`` with the representative
    ``a`` only put all three in one cluster, with agreement 1.0 and no question.
    """
    a = spec(X, [], ["result == x"], bounds={"x": (0, 10)})
    b = spec(X, [], ["result == abs(x)"])
    c = spec(X, [], ["result == x"])
    assert compare(b, c).status is INEQUIVALENT
    specs = [a, b, c]
    report = cluster_specs(specs, CONFIG)
    assert report.clusters == [[0, 1], [2]]
    assert report.agreement_rate == pytest.approx(2 / 3)
    assert report.unknown_pairs == []
    [question] = report.questions
    assert (question.cluster_a, question.cluster_b) == (0, 1)
    assert question.kind == "postcondition_conflict"
    assert num(question.inputs["x"]) < 0
    assert_question_genuine(report, specs)
    assert_clusters_pairwise_equivalent(report, specs)
    # In the other order the bounded spec joins the first cluster only if it matches all.
    reordered = [b, c, a]
    report = cluster_specs(reordered, CONFIG)
    assert report.clusters == [[0, 2], [1]]
    assert_clusters_pairwise_equivalent(report, reordered)
    assert_question_genuine(report, reordered)


def test_cluster_specs_with_zero_one_and_identical_specs() -> None:
    empty = cluster_specs([], CONFIG)
    assert (empty.clusters, empty.agreement_rate, empty.questions) == ([], 0.0, [])
    one = cluster_specs([spec(X, ["x > 0"])], CONFIG)
    assert (one.clusters, one.agreement_rate, one.questions) == ([[0]], 1.0, [])
    same = cluster_specs([spec(X, ["x > 0"]), spec(X, ["not x <= 0"])], CONFIG)
    assert (same.clusters, same.agreement_rate, same.questions) == ([[0, 1]], 1.0, [])


def test_a_precondition_conflict_question() -> None:
    specs = [
        withdraw(["result == balance - amount"]),
        withdraw(["result == balance - amount"], requires=["balance >= 0", "amount >= 0"]),
    ]
    report = cluster_specs(specs, CONFIG)
    assert report.clusters == [[0], [1]]
    [question] = report.questions
    assert question.kind == "precondition_conflict"
    assert question.candidate_output is None
    inputs = question.inputs
    assert question.prompt == (
        f"Should the input balance={inputs['balance']!r}, amount={inputs['amount']!r} "
        "be accepted as valid?"
    )
    assert (question.spec_a_verdict, question.spec_b_verdict) == (Verdict.REJECTS, Verdict.ACCEPTS)
    assert_question_genuine(report, specs)


def test_the_postcondition_conflict_is_preferred_over_the_precondition_one() -> None:
    specs = [spec(X, ["x >= 0"], ["result == x + 1"]), spec(X, ["x > 0"], ["result == x"])]
    [question] = cluster_specs(specs, CONFIG).questions
    assert question.kind == "postcondition_conflict"
    assert num(question.inputs["x"]) > 0
    assert question.prompt == (
        f"When x={question.inputs['x']!r}, should result={question.candidate_output!r} be allowed?"
    )


def test_question_prompts_render_strings_and_lists_with_repr() -> None:
    s = [Param(name="s", type=STR)]
    [question] = cluster_specs([spec(s, ["len(s) > 0"]), spec(s)], CONFIG).questions
    assert question.prompt == "Should the input s='' be accepted as valid?"
    [question] = cluster_specs([spec(XS, ["len(xs) > 0"]), spec(XS)], CONFIG).questions
    assert question.prompt == "Should the input xs=[] be accepted as valid?"
    greet_a = spec(s, ["s == 'ab'"], ["result == s + '!'"], returns=STR)
    greet_b = spec(s, ["s == 'ab'"], ["len(result) == 3"], returns=STR)
    report = cluster_specs([greet_a, greet_b], CONFIG)
    [question] = report.questions
    result = question.candidate_output
    assert isinstance(result, str)
    assert len(result) == 3
    assert result != "ab!"
    assert question.prompt == f"When s='ab', should result={result!r} be allowed?"
    assert (question.spec_a_verdict, question.spec_b_verdict) == (Verdict.FORBIDS, Verdict.ALLOWS)
    lists = [spec(XS, [], ["len(result) == len(xs)"], returns=INT_LIST)]
    lists.append(spec(XS, [], ["result == xs"], returns=INT_LIST))
    report = cluster_specs(lists, CONFIG)
    [question] = report.questions
    xs, result = question.inputs["xs"], question.candidate_output
    assert isinstance(xs, list)
    assert isinstance(result, list)
    assert question.prompt == f"When xs={xs!r}, should result={result!r} be allowed?"
    assert_question_genuine(report, lists)


def test_question_prompts_with_three_and_zero_parameters() -> None:
    specs = [spec(XYZ, [], ["result == x + y + z"]), spec(XYZ, [], ["result == x + y - z"])]
    [question] = cluster_specs(specs, CONFIG).questions
    values = question.inputs
    assert question.prompt == (
        f"When x={values['x']!r}, y={values['y']!r} and z={values['z']!r}, "
        f"should result={question.candidate_output!r} be allowed?"
    )
    constants = [spec([], [], ["result == 1"]), spec([], [], ["result == 2"])]
    [question] = cluster_specs(constants, CONFIG).questions
    assert question.inputs == {}
    assert question.prompt in (
        "When called with no arguments, should result=1 be allowed?",
        "When called with no arguments, should result=2 be allowed?",
    )


def test_unknown_pairs_are_recorded_and_get_no_question() -> None:
    other = spec(XYZ, POSITIVE, ["result == (x == y)"], returns=BOOL)
    report = cluster_specs([FERMAT_A, FERMAT_B, other], TINY)
    assert report.clusters[0] == [0]
    assert (0, 1) in report.unknown_pairs
    assert all(i < j for i, j in report.unknown_pairs)
    assert [0, 1] not in report.clusters
    asked = {(q.cluster_a, q.cluster_b) for q in report.questions}
    assert (0, 1) not in asked
    assert report.agreement_rate == pytest.approx(1 / 3)


# ---------------------------------------------------------------------------
# SMT-LIB2 specs
# ---------------------------------------------------------------------------


def test_the_smtlib_withdraw_fixture_is_equivalent_to_the_python_spec() -> None:
    smt = load_fixture("smt_withdraw.smt2", "withdraw")
    assert smt.preconditions[0].language is ClauseLanguage.SMTLIB
    python = withdraw(WITHDRAW_TIGHT)
    assert_equivalent(compare(smt, python))
    assert_equivalent(compare(python, smt))


def test_an_smtlib_spec_disagrees_with_a_weaker_python_spec() -> None:
    smt = load_fixture("smt_withdraw.smt2", "withdraw")
    overdraft = withdraw(["result == balance - amount"])
    report = compare(overdraft, smt)
    assert report.status is INEQUIVALENT
    assert report.precondition_status is UNSAT  # within the fixture's domain_bounds
    disagreement = report.postcondition_disagreement
    assert disagreement is not None
    inputs = disagreement.inputs
    assert 0 <= num(inputs["balance"]) <= 1000
    assert 1 <= num(inputs["amount"]) <= 1000
    # The SMT-LIB fixture is equivalent to the tight Python spec (tested above), so the
    # tight spec stands in for it in the concrete check of the witness.
    assert_genuine(disagreement, overdraft, withdraw(WITHDRAW_TIGHT))
    finding = only(report, FindingKind.POSTCONDITION_DISAGREEMENT)
    assert finding.witness is not None
    assert finding.witness.replayed is False  # SMT-LIB clauses cannot be replayed
    if disagreement.spec_b_verdict is Verdict.FORBIDS:
        assert finding.details["failing_clauses"]


def test_smtlib_clauses_built_directly() -> None:
    def smt(pre: str, post: str) -> SpecIR:
        return SpecIR(
            name="g",
            params=list(X),
            return_type=INT,
            preconditions=[smt_clause(ClauseKind.REQUIRES, pre)],
            postconditions=[smt_clause(ClauseKind.ENSURES, post)],
        )

    python = spec(X, ["x > 0"], ["result == x * 2"])
    assert_equivalent(compare(smt("(> x 0)", "(= result (* 2 x))"), python))
    report = compare(python, smt("(>= x 0)", "(= result (+ x x))"))
    assert (report.precondition_status, report.postcondition_status) == (SAT, UNSAT)
    disagreement = report.precondition_disagreement
    assert disagreement is not None
    assert disagreement.inputs == {"x": 0}
    assert (disagreement.spec_a_verdict, disagreement.spec_b_verdict) == (
        Verdict.REJECTS,
        Verdict.ACCEPTS,
    )
    finding = only(report, FindingKind.PRECONDITION_DISAGREEMENT)
    assert finding.function == "f vs g"
    assert finding.clause == "x > 0"
    # Two SMT-LIB specs with different parameter names.
    renamed = SpecIR(
        name="h",
        params=[Param(name="n", type=INT)],
        return_type=INT,
        preconditions=[smt_clause(ClauseKind.REQUIRES, "(not (<= n 0))")],
        postconditions=[smt_clause(ClauseKind.ENSURES, "(= (- result n) n)")],
    )
    assert_equivalent(compare(smt("(> x 0)", "(= result (* 2 x))"), renamed))


def test_an_smtlib_parameter_named_like_a_quantifier_variable_is_not_captured() -> None:
    """B's quantifier variable ``i`` must not bind A's parameter ``i!q`` (a valid SMT-LIB name).

    Before the encoder chose bound-variable names against the shared symbols, B's
    ``forall('i', 0, n, ...)`` became ``ForAll(i!q, ...)`` over A's input ``i!q`` and
    collapsed to a vacuous formula: a false EQUIVALENT and a false implication proof.
    """
    [unit] = load_smtlib_source(
        "(declare-const i!q Int)(declare-const result Int)"
        "(assert (! (>= result 0) :named post_nonneg))"
    )
    a = unit.spec
    assert [p.name for p in a.params] == ["i!q"]
    p = spec([Param(name="n", type=INT)], ["forall('i', 0, n, i < 0)"], ["result >= 0"])
    for first, second in ((a, p), (p, a)):
        report = compare(first, second)
        assert report.status is INEQUIVALENT, report
        disagreement = report.precondition_disagreement
        assert disagreement is not None
        python_side = "a" if first is p else "b"
        value = disagreement.inputs[first.params[0].name]
        # The Python spec rejects every n >= 1 (i = 0 is in range and 0 < 0 is false).
        assert all_hold(p.preconditions, {"n": num(value)}) is False
        verdicts = (disagreement.spec_a_verdict, disagreement.spec_b_verdict)
        assert verdicts == (
            (Verdict.REJECTS, Verdict.ACCEPTS)
            if python_side == "a"
            else (Verdict.ACCEPTS, Verdict.REJECTS)
        )
    assert cluster_specs([a, p], CONFIG).clusters == [[0], [1]]
    assert cluster_specs([p, a], CONFIG).clusters == [[0], [1]]
    upper = spec([Param(name="n", type=INT)], [], ["forall('i', 0, n, result > i)"])
    # n=5, result=0: A (`result >= 0`) allows it, B does not, so Q_A does not imply Q_B.
    assert not allows(upper, upper, {"n": 5}, 0)
    assert check_implication(a, upper, CONFIG) is SAT


def test_the_smtlib_list_maximum_is_equivalent_to_the_python_one_in_a_fresh_process() -> None:
    smt = load_fixture("smt_lists.smt2", "list_max")
    python = spec(XS, ["len(xs) > 0"], MAXIMUM)
    weaker = spec(XS, ["len(xs) > 0"], MAXIMUM[:1])
    [same, different] = compare_in_a_fresh_process([(smt, python), (smt, weaker)])
    assert_equivalent(same)
    assert different.status is INEQUIVALENT
    disagreement = different.postcondition_disagreement
    assert disagreement is not None
    assert (disagreement.spec_a_verdict, disagreement.spec_b_verdict) == (
        Verdict.FORBIDS,
        Verdict.ALLOWS,
    )
    assert_genuine(disagreement, python, weaker)  # python stands in for the equivalent smt


# ---------------------------------------------------------------------------
# Abstractions and witness replay
# ---------------------------------------------------------------------------

CLAMP_PARAMS = [Param(name=n, type=REAL) for n in ("x", "lo", "hi")]


def test_float_specs_carry_the_float_abstraction_first() -> None:
    smt = load_fixture("smt_clamp.smt2", "smt_clamp")
    python = spec(
        CLAMP_PARAMS,
        ["lo <= hi"],
        ["lo <= result <= hi", "implies(lo <= x <= hi, result == x)"],
        name="clamp",
        returns=REAL,
    )
    report = compare(smt, python)
    assert report.status is EQUIVALENT
    assert kinds(report.findings) == [FindingKind.FLOAT_ABSTRACTION]
    note = report.findings[0]
    assert note.severity is Severity.INFO
    assert "exact real numbers" in note.message
    assert "ADR 0004" in note.message
    assert note.function == "smt_clamp vs clamp"
    exact = spec(CLAMP_PARAMS, ["lo <= hi"], ["result == min(max(x, lo), hi)"], returns=REAL)
    report = compare(exact, smt)
    assert report.status is INEQUIVALENT
    assert kinds(report.findings) == [
        FindingKind.FLOAT_ABSTRACTION,
        FindingKind.POSTCONDITION_DISAGREEMENT,
    ]
    disagreement = report.postcondition_disagreement
    assert disagreement is not None
    assert (disagreement.spec_a_verdict, disagreement.spec_b_verdict) == (
        Verdict.FORBIDS,
        Verdict.ALLOWS,
    )
    x, lo = disagreement.inputs["x"], disagreement.inputs["lo"]
    hi = disagreement.inputs["hi"]
    assert isinstance(x, float)
    assert isinstance(lo, float)
    assert isinstance(hi, float)
    assert not lo <= x <= hi  # inside the range both specs demand result == x


def test_a_real_sorted_smtlib_term_is_a_float_abstraction() -> None:
    halves = SpecIR(
        name="half",
        params=list(X),
        return_type=BOOL,
        postconditions=[smt_clause(ClauseKind.ENSURES, "(= result (> (/ (to_real x) 2.0) 1.0))")],
    )
    python = spec(X, [], ["result == (x > 2)"], name="half", returns=BOOL)
    report = compare(python, halves)
    assert report.status is EQUIVALENT
    assert kinds(report.findings) == [FindingKind.FLOAT_ABSTRACTION]


def test_string_specs_carry_the_string_abstraction() -> None:
    smt = load_fixture("smt_lists.smt2", "greet")
    who = [Param(name="who", type=STR)]
    python = spec(who, ["len(who) > 0"], ["result == 'Hello, ' + who + '!'"], returns=STR)
    report = compare(smt, python)
    assert report.status is EQUIVALENT
    assert kinds(report.findings) == [FindingKind.STRING_ABSTRACTION]
    assert "U+2FFFF" in report.findings[0].message
    typo = spec(who, ["len(who) > 0"], ["result == 'Hello ' + who + '!'"], returns=STR)
    report = compare(typo, python)
    assert kinds(report.findings) == [
        FindingKind.STRING_ABSTRACTION,
        FindingKind.POSTCONDITION_DISAGREEMENT,
    ]
    assert_report_genuine(report, typo, python)


def test_a_witness_that_does_not_replay_in_python_is_flagged() -> None:
    a = spec([Param(name="x", type=REAL)], ["x >= 0.0"], name="g", returns=BOOL)
    # In real arithmetic x + 0.1 + 0.2 == 0.3 + x always holds, so B accepts no input;
    # in Python 0.0 + 0.1 + 0.2 != 0.3 + 0.0.
    b = spec(
        [Param(name="x", type=REAL)],
        ["x >= 0.0", "x + 0.1 + 0.2 != 0.3 + x"],
        name="g",
        returns=BOOL,
    )
    report = compare(a, b)
    assert report.status is INEQUIVALENT
    disagreement = report.precondition_disagreement
    assert disagreement is not None
    assert (disagreement.spec_a_verdict, disagreement.spec_b_verdict) == (
        Verdict.ACCEPTS,
        Verdict.REJECTS,
    )
    assert kinds(report.findings) == [
        FindingKind.FLOAT_ABSTRACTION,
        FindingKind.PRECONDITION_DISAGREEMENT,
        FindingKind.WITNESS_REPLAY_MISMATCH,
    ]
    witness = report.findings[1].witness
    assert witness is not None
    assert witness.replayed is True
    assert witness.replay_matches is False
    assert witness.note is not None
    assert "in Python spec B accepts the input" in witness.note
    mismatch = report.findings[2]
    assert mismatch.severity is Severity.WARNING
    assert "exact real arithmetic" in mismatch.message
    assert mismatch.details["query"] == QUERY_PRECONDITION
    exact = mismatch.details["exact_model_values"]
    assert isinstance(exact, dict)
    assert set(exact) == {"x"}


def test_a_witness_that_cannot_be_read_keeps_the_verdict() -> None:
    x = [Param(name="x", type=REAL)]
    # They disagree only on 2e308 < x <= 2e308 + 1, beyond the largest Python float.
    a = spec(x, ["x > 1e308 + 1e308"], name="huge", returns=BOOL)
    b = spec(x, ["x > 1e308 + 1e308 + 1.0"], name="huge", returns=BOOL)
    report = compare(a, b)
    assert report.status is INEQUIVALENT
    assert report.precondition_status is SAT
    assert report.precondition_disagreement is None
    finding = only(report, FindingKind.PRECONDITION_DISAGREEMENT)
    assert finding.witness is None
    assert finding.solver_status is SAT
    assert "could not be read from the model" in finding.message
    assert "outside the range of float" in str(finding.details["witness_error"])
    clustering = cluster_specs([a, b], CONFIG)
    assert clustering.clusters == [[0], [1]]
    assert clustering.questions == []  # no readable witness, no question


def test_replay_can_be_switched_off() -> None:
    a = withdraw(WITHDRAW_TIGHT)
    b = withdraw(["result == balance - amount"])
    report = compare(a, b, AuditConfig(timeout_ms=10_000, replay_witnesses=False))
    witness = only(report, FindingKind.POSTCONDITION_DISAGREEMENT).witness
    assert witness is not None
    assert witness.replayed is False
    assert witness.replay_matches is None
    assert witness.note is not None
    assert "result=" in witness.note


# ---------------------------------------------------------------------------
# Quantified specs
# ---------------------------------------------------------------------------


def test_a_quantified_disagreement_has_a_genuine_witness() -> None:
    maximum = spec(XS, ["len(xs) > 0"], MAXIMUM)
    upper_bound = spec(XS, ["len(xs) > 0"], MAXIMUM[:1])
    report = compare(maximum, upper_bound)
    assert report.status is INEQUIVALENT
    assert report.precondition_status is UNSAT
    disagreement = report.postcondition_disagreement
    assert disagreement is not None
    assert (disagreement.spec_a_verdict, disagreement.spec_b_verdict) == (
        Verdict.FORBIDS,
        Verdict.ALLOWS,
    )
    assert_genuine(disagreement, maximum, upper_bound)


SORTED_ADJACENT = spec(
    XS, [], ["result == forall('i', 0, len(xs) - 1, xs[i] <= xs[i + 1])"], returns=BOOL
)
STRICTLY_SORTED = spec(
    XS,
    [],
    ["result == forall('i', 0, len(xs), forall('j', i + 1, len(xs), xs[i] < xs[j]))"],
    returns=BOOL,
)


def compare_in_a_fresh_process(
    pairs: Sequence[tuple[SpecIR, SpecIR]], config: AuditConfig = CONFIG
) -> list[EquivalenceReport]:
    """:func:`check_equivalence` on each pair, in order, in one new interpreter.

    Whether Z3 answers a quantified unbounded query ``unknown`` (so that the
    bounded retry runs) was observed to depend on the queries run earlier in the
    process (ADR 0010).  Tests that pin that search path, or a quantified
    UNSAT, run in a fresh process, independent of the tests that ran before them.
    """
    script = (
        "import sys\n"
        "from custodes.config import AuditConfig\n"
        "from custodes.engines.equivalence import check_equivalence\n"
        "from custodes.ir.schema import SpecIR\n"
        "config = AuditConfig.model_validate_json(sys.stdin.readline())\n"
        "for line in sys.stdin:\n"
        "    a = SpecIR.model_validate_json(line)\n"
        "    b = SpecIR.model_validate_json(sys.stdin.readline())\n"
        "    print(check_equivalence(a, b, config).model_dump_json(), flush=True)\n"
    )
    lines = [config.model_dump_json()]
    for a, b in pairs:
        lines += [a.model_dump_json(), b.model_dump_json()]
    completed = subprocess.run(
        [sys.executable, "-c", script],
        input="\n".join(lines) + "\n",
        capture_output=True,
        text=True,
        timeout=600,
        check=True,
    )
    return [EquivalenceReport.model_validate_json(out) for out in completed.stdout.splitlines()]


def test_a_witness_from_the_bounded_retry_is_genuine_and_marked() -> None:
    [report] = compare_in_a_fresh_process([(SORTED_ADJACENT, STRICTLY_SORTED)])
    assert report.status is INEQUIVALENT
    assert report.precondition_status is UNSAT
    finding = only(report, FindingKind.POSTCONDITION_DISAGREEMENT)
    assert finding.details["bounded_witness"] is True
    assert finding.details["quantifier_bound"] == CONFIG.quantifier_bound
    assert "at most 8 indices" in str(finding.details["witness_search"])
    disagreement = report.postcondition_disagreement
    assert disagreement is not None
    xs = disagreement.inputs["xs"]
    assert isinstance(xs, list)
    assert len(xs) <= CONFIG.quantifier_bound
    assert_genuine(disagreement, SORTED_ADJACENT, STRICTLY_SORTED)
    # The leading list elements are minimised too, not only the length.
    assert all(abs(num(v)) <= 1 for v in xs)


def test_no_witness_within_the_bound_is_never_a_proof_of_equivalence() -> None:
    # Equivalent by transitivity, which needs induction: Z3 answers unknown, and the bounded
    # retry finds no counterexample. That must stay UNKNOWN, never become EQUIVALENT.
    pairwise = spec(
        XS,
        [],
        ["result == forall('i', 0, len(xs), forall('j', i + 1, len(xs), xs[i] <= xs[j]))"],
        returns=BOOL,
    )
    [report] = compare_in_a_fresh_process(
        [(SORTED_ADJACENT, pairwise)], AuditConfig(timeout_ms=2_000)
    )
    assert report.status is EquivalenceStatus.UNKNOWN
    assert (report.precondition_status, report.postcondition_status) == (UNSAT, UNKNOWN)
    finding = only(report, FindingKind.SOLVER_UNKNOWN)
    assert finding.details["query"] == QUERY_POSTCONDITION
    assert finding.details["bounded_retry"] is True
    assert finding.details["quantifier_bound"] == 8
    assert "no witness with quantifier ranges <= 8" in str(finding.details["reason_unknown"])


# ---------------------------------------------------------------------------
# Determinism
# ---------------------------------------------------------------------------


def test_comparisons_are_deterministic() -> None:
    a = withdraw(WITHDRAW_TIGHT, requires=["balance >= 0", "amount >= 0"])
    b = withdraw(["result == balance - amount"])
    first = compare(a, b).model_dump_json()
    assert compare(a, b).model_dump_json() == first
    specs = [a, b, withdraw(["result == max(balance - amount, 0)"])]
    assert (
        cluster_specs(specs, CONFIG).model_dump_json()
        == cluster_specs(specs, CONFIG).model_dump_json()
    )


# ---------------------------------------------------------------------------
# Differential test against brute force over a bounded domain
# ---------------------------------------------------------------------------

DOMAIN = range(-3, 4)
# Every expression compared with `result` below stays within [-9, 9] on DOMAIN, so each
# atom except `result % 3 == ...` has the same truth value for every result >= 10 (and every
# result <= -10), and that one depends only on result % 3: enumerating results in [-12, 12]
# decides the postcondition query exactly.
RESULTS = range(-12, 13)
# Groups of equivalent clauses; B is often built from other members of A's groups, so the
# suite sees equivalent pairs and near misses as well as unrelated specs.
PRE_GROUPS = [
    ["x > 0", "not x <= 0", "x >= 1", "0 < x"],
    ["y != 0", "not (y == 0)"],
    ["x + y >= 0", "x >= -y", "not x + y < 0"],
    ["x % 2 == 0", "x // 2 * 2 == x"],
    ["x < y", "not x >= y", "y > x"],
    ["implies(x > 0, y > 0)", "x <= 0 or y > 0"],
    ["abs(x) <= 2", "-2 <= x <= 2"],
    ["x // y >= 0", "y != 0 and x // y >= 0"],
]
POST_GROUPS = [
    ["result == x + y", "result - y == x"],
    ["result >= x", "not result < x"],
    ["result == max(x, y)", "result == (x if x >= y else y)"],
    ["result == abs(x)", "result == (x if x >= 0 else -x)"],
    ["result > x // y", "y != 0 and result > x // y"],
    ["result == x * y", "result == y * x"],
    ["result != 0", "not result == 0"],
    ["implies(x > 0, result == x)", "x <= 0 or result == x"],
    ["result % 3 == x % 3", "(result - x) % 3 == 0"],
]
BOUNDS = {"x": (-3, 3), "y": (-3, 3)}


def _clauses(draw: st.DrawFn, groups: list[list[str]], like: list[int] | None) -> list[int]:
    """Group indices of 0-2 clauses: fresh, or ``like`` with at most one clause changed."""
    if like is None or draw(st.booleans()):
        return draw(st.lists(st.integers(0, len(groups) - 1), max_size=2))
    chosen = list(like)
    change = draw(st.sampled_from(["keep", "drop", "add", "replace"]))
    if change == "drop" and chosen:
        chosen.pop(draw(st.integers(0, len(chosen) - 1)))
    elif change == "add":
        chosen.append(draw(st.integers(0, len(groups) - 1)))
    elif change == "replace" and chosen:
        chosen[draw(st.integers(0, len(chosen) - 1))] = draw(st.integers(0, len(groups) - 1))
    return chosen


@st.composite
def spec_pairs(draw: st.DrawFn) -> tuple[SpecIR, SpecIR]:
    """Two specs over (x, y); B's parameters may be named (p, q), matched by position."""
    where = draw(st.sampled_from(["a", "b", "both"]))
    pre_a = _clauses(draw, PRE_GROUPS, None)
    post_a = _clauses(draw, POST_GROUPS, None)
    pre_b = _clauses(draw, PRE_GROUPS, pre_a)
    post_b = _clauses(draw, POST_GROUPS, post_a)

    def texts(groups: list[list[str]], chosen: list[int]) -> list[str]:
        return [draw(st.sampled_from(groups[g])) for g in chosen]

    a = spec(
        XY,
        texts(PRE_GROUPS, pre_a),
        texts(POST_GROUPS, post_a),
        name="a",
        bounds=BOUNDS if where in ("a", "both") else None,
    )
    b_pre, b_post = texts(PRE_GROUPS, pre_b), texts(POST_GROUPS, post_b)
    bounds_b = BOUNDS if where in ("b", "both") else None
    if draw(st.booleans()):
        b = spec(XY, b_pre, b_post, name="b", bounds=bounds_b)
    else:
        rename = {"x": "p", "y": "q"}

        def renamed(text: str) -> str:
            return re.sub(r"\b[xy]\b", lambda m: rename[m[0]], text)

        pq = [Param(name="p", type=INT), Param(name="q", type=INT)]
        b = spec(
            pq,
            [renamed(c) for c in b_pre],
            [renamed(c) for c in b_post],
            name="b",
            bounds={rename[k]: v for k, v in bounds_b.items()} if bounds_b else None,
        )
    return a, b


@settings(max_examples=60, deadline=None, derandomize=True, database=None)
@given(spec_pairs())
def test_verdicts_agree_with_brute_force(pair: tuple[SpecIR, SpecIR]) -> None:
    a, b = pair
    report = compare(a, b)
    pre_disagree = post_disagree = False
    for x, y in itertools.product(DOMAIN, DOMAIN):
        inputs: dict[str, JsonValue] = {"x": x, "y": y}
        in_a, in_b = accepts(a, a, inputs), accepts(b, a, inputs)
        pre_disagree |= in_a != in_b
        if in_a and in_b:
            post_disagree |= any(
                allows(a, a, inputs, r) != allows(b, a, inputs, r) for r in RESULTS
            )
    assert report.precondition_status is (SAT if pre_disagree else UNSAT)
    assert report.postcondition_status is (SAT if post_disagree else UNSAT)
    expected = INEQUIVALENT if pre_disagree or post_disagree else EQUIVALENT
    assert report.status is expected
    event(f"precondition {report.precondition_status.value}")
    event(f"postcondition {report.postcondition_status.value}")
    event(f"status {report.status.value}")
    assert_report_genuine(report, a, b)
