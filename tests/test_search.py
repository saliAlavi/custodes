"""Tests for :mod:`custodes.engines.search` (ADR 0007, ARCHITECTURE.md §4.6).

Every query here is a real Z3 query and every witness is confirmed by the
concrete evaluator (:func:`custodes.ir.evaluator.all_hold` on the values
:func:`custodes.solver.model_values` reads from the model), so "genuine witness"
means "Python semantics agree that the witness satisfies the clauses".

* (b) soundness, property-tested: for random quantified specs, every model of a
  bounded query with its side condition, and every model :func:`search` returns,
  satisfies the spec concretely.
* (c) the "maximum of xs" spec: Z3 answers ``unknown`` for it unbounded (asserted
  for the installed Z3 version), and :func:`search` finds a genuine witness with
  the bounded retry.
* (d) a satisfiable spec whose witnesses all need a quantifier range longer than
  the bound: the bounded retry is UNSAT, and :func:`search` reports ``unknown``
  (mentioning the bound), never UNSAT.
* (e) an ``unknown`` query without Python quantifiers is not retried.
* (f) determinism; (g) SAT/UNSAT pass-through and the side condition with a
  substituted ``result`` (including an ``Int`` term for a ``float`` result).

Tests that pin *which* path finds a witness (the unbounded query answering
``unknown``, ``outcome.bounded``) are marked ``fresh_process``: in Z3 5.5.0 that
path depends on the queries that ran earlier in the same process (ADR 0010 §1),
so they run in a fresh interpreter (``tests/conftest.py``).
"""

from __future__ import annotations

import dataclasses
import functools
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import pytest
import z3
from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st

from custodes.config import AuditConfig
from custodes.engines.search import QueryBuilder, SearchOutcome, search
from custodes.errors import EvaluationLimitError
from custodes.ir.evaluator import all_hold
from custodes.ir.parser import build_spec
from custodes.ir.schema import (
    INT,
    REAL,
    STR,
    Clause,
    ClauseKind,
    ClauseLanguage,
    Param,
    SpecIR,
    SpecMeta,
    seq_of,
)
from custodes.ir.z3_encoder import SpecEncoding, encode_spec
from custodes.reporting.models import SolverStatus
from custodes.solver import check, check_minimized, model_values

CONFIG = AuditConfig(timeout_ms=10_000)
INT_LIST = seq_of(INT)
XS = [Param(name="xs", type=INT_LIST)]
XS_N = [Param(name="xs", type=INT_LIST), Param(name="n", type=INT)]
MAXIMUM = [
    "forall('i', 0, len(xs), result >= xs[i])",
    "exists('i', 0, len(xs), result == xs[i])",
]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def result_query(
    spec: SpecIR,
    *,
    result: Callable[[SpecEncoding], z3.ExprRef] | None = None,
    calls: list[int | None] | None = None,
) -> QueryBuilder:
    """``D ∧ P ∧ Q(x, r) ∧ side(r)``: "some valid input has an acceptable output".

    ``result`` picks the result term (default: a fresh result symbol ``r``);
    ``calls`` records the bound of every build.
    """

    def build(bound: int | None) -> tuple[list[z3.BoolRef], list[z3.ExprRef]]:
        if calls is not None:
            calls.append(bound)
        enc = encode_spec(spec, quantifier_bound=bound)
        r = result(enc) if result is not None else enc.fresh_result("r")
        constraints = [enc.domain, enc.precondition(), enc.postcondition(r), enc.side_condition(r)]
        return constraints, [*enc.inputs.values(), r]

    return build


def unbounded_constraints(spec: SpecIR) -> list[z3.BoolRef]:
    """The unbounded query of :func:`result_query` (without the literal-True side condition)."""
    enc = encode_spec(spec)
    r = enc.fresh_result("r")
    return [enc.domain, enc.precondition(), enc.postcondition(r)]


def witness(
    spec: SpecIR, model: z3.ModelRef, result_symbol: z3.ExprRef | None = None
) -> dict[str, Any]:
    """Parameter values and ``result`` read from ``model`` (as Python values)."""
    enc = encode_spec(spec)
    r = result_symbol if result_symbol is not None else enc.fresh_result("r")
    return model_values(model, {**enc.inputs, "result": r}, config=CONFIG)


def concretely_valid(spec: SpecIR, values: Mapping[str, Any]) -> bool:
    """The evaluator's verdict: domain, every precondition and every postcondition hold."""
    inputs = {p.name: values[p.name] for p in spec.params}
    in_domain = all(lo <= inputs[name] <= hi for name, (lo, hi) in spec.meta.domain_bounds.items())
    return (
        in_domain
        and all_hold(spec.preconditions, inputs)
        and all_hold(spec.postconditions, {**inputs, "result": values["result"]})
    )


def assert_genuine(spec: SpecIR, outcome: SearchOutcome) -> dict[str, Any]:
    """The outcome is SAT and its witness satisfies the spec concretely."""
    assert outcome.status is SolverStatus.SAT, outcome
    assert outcome.model is not None
    values = witness(spec, outcome.model)
    assert concretely_valid(spec, values), f"not a witness of {spec.name}: {values}"
    return values


def max_spec(requires: Sequence[str] = ("len(xs) > 0",)) -> SpecIR:
    return build_spec("largest", XS, INT, requires=list(requires), ensures=MAXIMUM)


# ---------------------------------------------------------------------------
# (c) The maximum spec: unknown unbounded, a genuine witness from the retry
# ---------------------------------------------------------------------------


@pytest.mark.fresh_process
def test_max_spec_is_unknown_for_the_unbounded_query_in_this_z3_version() -> None:
    """The reason the bounded retry exists (ADR 0007), pinned for the installed Z3.

    Z3 5.5.0 (the version this was written against) answers "incomplete
    quantifiers" for this satisfiable query.  If a future Z3 decides it, this test fails and
    the specs used by the bounded-path tests below must be replaced by ones Z3
    still cannot decide.
    """
    outcome = check(unbounded_constraints(max_spec()), CONFIG)
    assert outcome.status is SolverStatus.UNKNOWN, (z3.get_version_string(), outcome)
    assert outcome.reason_unknown is not None
    assert "incomplete quantifiers" in outcome.reason_unknown


@pytest.mark.fresh_process
def test_search_finds_a_genuine_witness_for_the_max_spec() -> None:
    spec = max_spec()
    outcome = search(result_query(spec), CONFIG)
    assert outcome.bounded
    assert outcome.reason_unknown is None
    values = assert_genuine(spec, outcome)
    assert values["result"] == max(values["xs"])
    assert len(values["xs"]) <= CONFIG.quantifier_bound
    assert outcome.elapsed_ms > 0.0


@pytest.mark.fresh_process
def test_bounded_witness_without_minimisation_is_genuine_too() -> None:
    spec = max_spec()
    outcome = search(result_query(spec), CONFIG, minimize=False)
    assert outcome.bounded
    values = assert_genuine(spec, outcome)
    assert values["result"] == max(values["xs"])


@pytest.mark.fresh_process
def test_minimisation_keeps_the_bounded_witness_small() -> None:
    spec = max_spec()
    values = assert_genuine(spec, search(result_query(spec), CONFIG))
    # the size measure len(xs) + |result| is at least 1 here, and minimisation reaches it
    assert len(values["xs"]) + abs(values["result"]) == 1, values
    disabled = AuditConfig(timeout_ms=CONFIG.timeout_ms, minimize_witnesses=False)
    assert_genuine(spec, search(result_query(spec), disabled))


# ---------------------------------------------------------------------------
# (d) A bounded UNSAT is never reported as UNSAT
# ---------------------------------------------------------------------------


def long_range_spec(bound: int) -> SpecIR:
    """Satisfiable (``xs=[-1], n=bound+1, result=-1``), but only with a range > ``bound``."""
    return build_spec(
        "long_range",
        XS_N,
        INT,
        requires=[f"n > {bound}", "len(xs) > 0"],
        ensures=[*MAXIMUM, "forall('i', 0, n, result != i)"],
    )


@pytest.mark.fresh_process
@pytest.mark.parametrize("bound", [8, 3])
def test_bounded_unsat_is_reported_as_unknown_naming_the_bound(bound: int) -> None:
    spec = long_range_spec(bound)
    config = AuditConfig(timeout_ms=CONFIG.timeout_ms, quantifier_bound=bound)
    # The spec is satisfiable: Python accepts this input/output pair ...
    assert concretely_valid(spec, {"xs": [-1], "n": bound + 1, "result": -1})
    # ... Z3 cannot decide it unbounded, and no witness has all ranges <= bound.
    unbounded = check(unbounded_constraints(spec), config)
    assert unbounded.status is SolverStatus.UNKNOWN
    bounded_query, _ = result_query(spec)(bound)
    assert check(bounded_query, config).status is SolverStatus.UNSAT

    outcome = search(result_query(spec), config)
    assert outcome.status is SolverStatus.UNKNOWN
    assert outcome.model is None
    assert outcome.bounded
    assert outcome.reason_unknown is not None
    assert outcome.reason_unknown.startswith(f"{unbounded.reason_unknown}; ")
    assert outcome.reason_unknown.endswith(f"no witness with quantifier ranges <= {bound}")


@pytest.mark.fresh_process
def test_constant_range_longer_than_the_bound_is_unknown_not_unsat() -> None:
    spec = build_spec(
        "constant_range",
        XS,
        INT,
        requires=["len(xs) > 0"],
        ensures=[*MAXIMUM, "forall('i', 0, 9, result != i)"],
    )
    assert concretely_valid(spec, {"xs": [-1], "result": -1})
    outcome = search(result_query(spec), CONFIG)
    assert outcome.status is SolverStatus.UNKNOWN
    assert outcome.bounded
    assert outcome.reason_unknown is not None
    assert "no witness with quantifier ranges <= 8" in outcome.reason_unknown


@pytest.mark.fresh_process
def test_bounded_query_that_is_itself_unknown_is_reported_with_both_reasons() -> None:
    spec = long_range_spec(8)
    calls: list[int | None] = []
    plain = result_query(spec)

    def build(bound: int | None) -> tuple[list[z3.BoolRef], list[z3.ExprRef]]:
        calls.append(bound)
        if bound is None:
            return plain(None)
        # A bounded query Z3 gives up on (semiprime factoring with a short timeout).
        x, y = z3.Ints("x y")
        return [x > 1, y > 1, x * y == 1_000_000_007 * 1_000_000_009], [x, y]

    config = AuditConfig(timeout_ms=200)
    outcome = search(build, config)
    assert calls == [None, 8]
    assert outcome.status is SolverStatus.UNKNOWN
    assert outcome.bounded
    assert outcome.reason_unknown is not None
    assert "no witness with quantifier ranges <= 8 found (bounded query: " in outcome.reason_unknown


# ---------------------------------------------------------------------------
# (e) No Python quantifier: an unknown is not retried
# ---------------------------------------------------------------------------

SEMIPRIME = 1_000_000_007 * 1_000_000_009


def test_unknown_query_without_python_quantifiers_is_not_retried() -> None:
    spec = build_spec(
        "factor",
        [Param(name="x", type=INT), Param(name="y", type=INT)],
        INT,
        requires=["x > 1", "y > 1"],
        ensures=[f"x * y == {SEMIPRIME}", "result == x"],
    )
    config = AuditConfig(timeout_ms=50)
    calls: list[int | None] = []
    outcome = search(result_query(spec, calls=calls), config)
    assert outcome.status is SolverStatus.UNKNOWN
    assert outcome.model is None
    # build(B) runs once to compare the queries, but nothing is solved again
    assert calls == [None, config.quantifier_bound]
    assert not outcome.bounded
    assert outcome.reason_unknown is not None
    assert "quantifier ranges" not in outcome.reason_unknown
    assert outcome.reason_unknown == check(unbounded_constraints(spec), config).reason_unknown


def test_smtlib_quantifiers_are_not_expanded_so_an_unknown_is_not_retried() -> None:
    def smt(kind: ClauseKind, source: str) -> Clause:
        return Clause(kind=kind, source=source, language=ClauseLanguage.SMTLIB)

    spec = SpecIR(
        name="factor_smt",
        params=[*XS, Param(name="x", type=INT), Param(name="y", type=INT)],
        return_type=INT,
        preconditions=[smt(ClauseKind.REQUIRES, f"(and (> x 1) (> y 1) (= (* x y) {SEMIPRIME}))")],
        postconditions=[
            smt(
                ClauseKind.ENSURES,
                "(forall ((i Int)) (=> (and (<= 0 i) (< i (seq.len xs))) (>= result (seq.nth xs i))))",
            ),
        ],
    )
    config = AuditConfig(timeout_ms=50)
    calls: list[int | None] = []
    outcome = search(result_query(spec, calls=calls), config)
    assert outcome.status is SolverStatus.UNKNOWN
    # the bounded encoding of SMT-LIB clauses is the unbounded one: no second solve
    assert calls == [None, config.quantifier_bound]
    assert not outcome.bounded
    assert outcome.reason_unknown is not None
    assert "quantifier ranges" not in outcome.reason_unknown


# ---------------------------------------------------------------------------
# (f) Determinism
# ---------------------------------------------------------------------------


def _unrelated_queries() -> None:
    """Queries that would perturb a shared Z3 context (they must not matter)."""
    a, b = z3.Ints("a b")
    for k in range(5):
        check([a * b == 1000 + k, a > b, b > 1], CONFIG)
    search(result_query(max_spec(["len(xs) > 1"])), CONFIG)


@pytest.mark.fresh_process
@pytest.mark.parametrize(
    "spec",
    [
        max_spec(),
        build_spec(
            "withdraw",
            [Param(name="balance", type=INT), Param(name="amount", type=INT)],
            INT,
            requires=["balance >= 0", "amount > 0"],
            ensures=["result >= 0", "implies(amount <= balance, result == balance - amount)"],
        ),
    ],
    ids=["bounded-path", "unbounded-path"],
)
def test_search_is_deterministic(spec: SpecIR) -> None:
    first = search(result_query(spec), CONFIG)
    _unrelated_queries()
    second = search(result_query(spec), CONFIG)
    assert first.status is second.status is SolverStatus.SAT
    assert first.bounded == second.bounded
    assert first.model is not None
    assert second.model is not None
    assert witness(spec, first.model) == witness(spec, second.model)


# ---------------------------------------------------------------------------
# (g) Pass-through of the unbounded verdicts; side conditions over a result term
# ---------------------------------------------------------------------------


def test_unbounded_sat_is_returned_without_a_bounded_retry() -> None:
    spec = build_spec(
        "head",
        XS,
        INT,
        requires=["len(xs) >= 1"],
        ensures=["result == xs[0]", "forall('i', 0, 2, i < 5)"],
    )
    calls: list[int | None] = []
    outcome = search(result_query(spec, calls=calls), CONFIG)
    assert calls == [None]
    assert not outcome.bounded
    assert outcome.reason_unknown is None
    assert_genuine(spec, outcome)


def test_unbounded_unsat_is_returned_without_a_bounded_retry() -> None:
    spec = build_spec(
        "vacuous",
        XS,
        INT,
        requires=["forall('k', 0, len(xs), xs[k] > 0)", "exists('k', 0, len(xs), xs[k] < 0)"],
    )
    calls: list[int | None] = []
    outcome = search(result_query(spec, calls=calls), CONFIG)
    assert calls == [None]
    assert outcome.status is SolverStatus.UNSAT
    assert outcome.model is None
    assert not outcome.bounded
    assert outcome.reason_unknown is None


def test_witnesses_respect_the_domain_constraint() -> None:
    spec = build_spec(
        "bounded_max",
        XS_N,
        INT,
        requires=["len(xs) > 0", "n >= 5"],
        ensures=[*MAXIMUM, "result >= n"],
        meta=SpecMeta(domain_bounds={"n": (7, 9)}),
    )
    # Whether the unbounded query or the bounded retry finds the witness is not pinned:
    # in Z3 5.5.0 the unbounded outcome of this query changes after unrelated earlier
    # queries in the same process, despite the fresh context per query.  Either way the
    # witness must lie in the domain.
    values = assert_genuine(spec, search(result_query(spec), CONFIG))
    # minimisation alone would pick n = 5; the domain constraint excludes it
    assert 7 <= values["n"] <= 9
    bounded_query, _ = result_query(spec)(CONFIG.quantifier_bound)
    n = encode_spec(spec).inputs["n"]
    assert check([*bounded_query, n < 7], CONFIG).status is SolverStatus.UNSAT


FLOAT_MAXIMUM = build_spec(
    "float_largest",
    XS,
    REAL,
    requires=["len(xs) > 0"],
    ensures=[*MAXIMUM, "forall('i', 0, int(result), i < result)", "result >= 2"],
)


@pytest.mark.fresh_process
def test_side_condition_constrains_the_substituted_fresh_result() -> None:
    enc = encode_spec(FLOAT_MAXIMUM, quantifier_bound=3)
    r = enc.fresh_result("r")
    side = enc.side_condition(r)
    assert "result" not in str(side)
    assert "r" in {str(c) for c in _constants(side)}
    outcome = search(result_query(FLOAT_MAXIMUM), CONFIG)
    assert outcome.bounded
    values = assert_genuine(FLOAT_MAXIMUM, outcome)
    assert int(values["result"]) <= CONFIG.quantifier_bound


@pytest.mark.fresh_process
def test_side_condition_accepts_an_int_result_for_a_float_spec() -> None:
    k = z3.Int("k")
    enc = encode_spec(FLOAT_MAXIMUM, quantifier_bound=3)
    side = enc.side_condition(k)
    assert {str(c) for c in _constants(side)} == {"xs", "k"}
    outcome = search(result_query(FLOAT_MAXIMUM, result=lambda _: k), CONFIG)
    assert outcome.bounded
    assert outcome.model is not None
    values = witness(FLOAT_MAXIMUM, outcome.model, result_symbol=k)
    assert type(values["result"]) is int
    assert concretely_valid(FLOAT_MAXIMUM, values), values
    with pytest.raises(ValueError, match="cannot stand for `result`"):
        enc.side_condition(z3.Bool("flag"))


def _constants(term: z3.ExprRef) -> set[z3.ExprRef]:
    found: dict[int, z3.ExprRef] = {}
    stack = [term]
    while stack:
        current = stack.pop()
        if z3.is_const(current) and current.decl().kind() == z3.Z3_OP_UNINTERPRETED:
            found[current.get_id()] = current
        elif z3.is_app(current):
            stack.extend(current.children())
    return set(found.values())


def test_side_condition_is_necessary_for_genuine_witnesses() -> None:
    """Without the side condition a bounded model can violate the unbounded spec."""
    spec = build_spec(
        "all_positive",
        XS,
        INT,
        requires=["forall('i', 0, len(xs), xs[i] > 0)", "len(xs) == 3", "xs[2] < 0"],
    )
    assert check(unbounded_constraints(spec), CONFIG).status is SolverStatus.UNSAT
    enc = encode_spec(spec, quantifier_bound=2)
    without = check([enc.domain, enc.precondition()], CONFIG)
    assert without.status is SolverStatus.SAT  # the expansion only looked at xs[0], xs[1]
    assert without.model is not None
    assert not concretely_valid(spec, {**witness(spec, without.model), "result": 0})
    with_side = check([enc.domain, enc.precondition(), enc.side_condition()], CONFIG)
    assert with_side.status is SolverStatus.UNSAT


def test_search_outcome_is_immutable() -> None:
    outcome = search(result_query(max_spec()), CONFIG)
    with pytest.raises(dataclasses.FrozenInstanceError):
        outcome.status = SolverStatus.UNSAT  # type: ignore[misc]


# ---------------------------------------------------------------------------
# (b) Soundness on random quantified specs (Hypothesis)
# ---------------------------------------------------------------------------

SOUNDNESS = settings(
    derandomize=True,
    database=None,
    deadline=None,
    max_examples=200,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
RANDOM_CONFIG = AuditConfig(timeout_ms=500, quantifier_bound=3)
RANDOM_PARAMS = [
    Param(name="xs", type=INT_LIST),
    Param(name="s", type=STR),
    Param(name="n", type=INT),
]
QVARS = ("i", "j")


def _fmt(template: str, *parts: st.SearchStrategy[str]) -> st.SearchStrategy[str]:
    return st.tuples(*parts).map(lambda values: template.format(*values))


@functools.cache
def int_terms(depth: int, qvars: tuple[str, ...], post: bool) -> st.SearchStrategy[str]:
    """``int`` text over ``xs``, ``s``, ``n`` (and ``result`` in postconditions)."""
    leaves = st.one_of(
        st.sampled_from(("n", "len(xs)", "len(s)", *qvars, *(("result",) if post else ()))),
        st.integers(-1, 3).map(str),
    )
    if depth == 0:
        return leaves
    i = int_terms(depth - 1, qvars, post)
    c = conditions(depth - 1, qvars, post)
    return st.one_of(
        leaves,
        st.tuples(i, st.sampled_from(["+", "-", "*", "//", "%"]), i).map(
            lambda v: f"({v[0]} {v[1]} {v[2]})"
        ),
        _fmt("xs[{}]", i),
        _fmt("abs({})", i),
        _fmt("max({}, {})", i, i),
        _fmt("({} if {} else {})", i, c, i),
    )


@functools.cache
def conditions(depth: int, qvars: tuple[str, ...], post: bool) -> st.SearchStrategy[str]:
    """``bool`` clause text, possibly partial and possibly with (nested) quantifiers."""
    i = int_terms(max(depth - 1, 0), qvars, post)
    compare = st.tuples(i, st.sampled_from(["==", "!=", "<", "<=", ">", ">="]), i).map(
        lambda v: f"{v[0]} {v[1]} {v[2]}"
    )
    leaves = st.one_of(
        compare,
        _fmt("{} in xs", i),
        _fmt("s[{}] == 'a'", i),
        st.sampled_from(("'ab' in s", "len(xs) > 0", "True")),
    )
    if depth == 0:
        return leaves
    c = conditions(depth - 1, qvars, post)
    options = [
        leaves,
        st.tuples(st.sampled_from(["and", "or"]), c, c).map(lambda v: f"({v[1]} {v[0]} {v[2]})"),
        _fmt("(not {})", c),
        _fmt("implies({}, {})", c, c),
    ]
    if len(qvars) < len(QVARS):
        var = QVARS[len(qvars)]
        bound = st.sampled_from(
            (
                "0",
                "1",
                "n",
                "len(xs)",
                "len(s)",
                "(len(xs) - 1)",
                *qvars,
                *(("result",) if post else ()),
            )
        )
        body = conditions(depth - 1, (*qvars, var), post)
        options.append(
            st.tuples(st.sampled_from(["forall", "exists"]), bound, bound, body).map(
                lambda v: f"{v[0]}('{var}', {v[1]}, {v[2]}, {v[3]})"
            )
        )
    return st.one_of(*options)


RANDOM_SPECS = st.tuples(
    st.lists(conditions(2, (), False), max_size=2),
    st.lists(conditions(2, (), True), min_size=1, max_size=2),
)

EXTREMAL_TERMS = ("xs[i]", "xs[i] + 1", "-xs[i]", "abs(xs[i])")
EXTREMAL_SPECS = st.tuples(
    st.sampled_from((">=", "<=", ">", "<")),
    st.sampled_from(("==", ">=", "<=")),
    st.sampled_from(EXTREMAL_TERMS),
    st.sampled_from(("len(xs)", "n", "(len(xs) - 1)")),
    st.sampled_from(((), ("len(xs) > 0",), ("len(xs) > 2",), ("n > 0", "n <= len(xs)"))),
    st.lists(conditions(1, (), True), max_size=1),
).map(
    lambda v: (
        list(v[4]),
        [
            f"forall('i', 0, {v[3]}, result {v[0]} {v[2]})",
            f"exists('i', 0, {v[3]}, result {v[1]} {v[2]})",
            *v[5],
        ],
    )
)
"""Max/min-like specs (a ``forall`` and an ``exists`` relating ``result`` to the
elements), the shape for which Z3 often answers ``unknown`` unbounded, so that the
bounded retry of :func:`search` is exercised (in about a quarter of these examples)."""


def _confirm(spec: SpecIR, model: z3.ModelRef, context: str) -> bool:
    """The evaluator accepts the model's witness; False if it is too large to evaluate."""
    values = witness(spec, model)
    try:
        valid = concretely_valid(spec, values)
    except EvaluationLimitError:
        return False
    assert valid, f"{context}: witness {values} violates the spec concretely"
    return True


def assert_search_is_sound(requires: list[str], ensures: list[str]) -> None:
    """Every bounded model and every :func:`search` witness satisfies the spec concretely."""
    spec = build_spec("random", RANDOM_PARAMS, INT, requires=requires, ensures=ensures)
    build = result_query(spec)
    bound = RANDOM_CONFIG.quantifier_bound
    context = f"requires={requires} ensures={ensures}"

    # The bounded query with its side condition: any model is a real witness.  The
    # model is minimised (as engines do) because solver.py_value recurses once per
    # Concat node and cannot read sequences with thousands of elements.
    bounded_query, symbols = build(bound)
    direct = check_minimized(bounded_query, symbols, RANDOM_CONFIG)
    if direct.status is SolverStatus.SAT:
        assert direct.model is not None
        # every range the evaluator reaches is <= bound, so it can always decide
        assert _confirm(spec, direct.model, f"bounded model of {context}")

    outcome = search(build, RANDOM_CONFIG)
    event(f"bounded query: {direct.status.value}")
    event(f"search: {outcome.status.value}, bounded={outcome.bounded}")
    if outcome.status is SolverStatus.SAT:
        assert outcome.model is not None
        confirmed = _confirm(spec, outcome.model, f"search witness of {context}")
        assert confirmed or not outcome.bounded
    elif outcome.status is SolverStatus.UNSAT:
        assert not outcome.bounded
        assert direct.status is not SolverStatus.SAT, f"bounded witness for an UNSAT {context}"
    else:
        assert outcome.model is None
        assert outcome.reason_unknown is not None


@SOUNDNESS
@given(clauses=RANDOM_SPECS)
def test_every_bounded_model_and_every_search_witness_is_genuine(
    clauses: tuple[list[str], list[str]],
) -> None:
    assert_search_is_sound(*clauses)


@settings(SOUNDNESS, max_examples=60)
@given(clauses=EXTREMAL_SPECS)
def test_bounded_search_witnesses_of_extremal_specs_are_genuine(
    clauses: tuple[list[str], list[str]],
) -> None:
    assert_search_is_sound(*clauses)
