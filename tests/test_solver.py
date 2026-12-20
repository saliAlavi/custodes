"""Tests for :mod:`custodes.solver`: seeded, time-limited Z3 queries and model conversion.

Every query uses real Z3.
"""

from __future__ import annotations

import dataclasses
import itertools
import math
import subprocess
import sys
from fractions import Fraction

import pytest
import z3
from hypothesis import given, settings
from hypothesis import strategies as st

from custodes.config import AuditConfig
from custodes.reporting.models import SolverStatus
from custodes.solver import (
    DEFAULT_SEED,
    SolverOutcome,
    check,
    check_minimized,
    decode_z3_string,
    encode_z3_string,
    model_value,
    model_values,
    new_solver,
    pin_global_seed,
    py_value,
    string_val,
    without_decided_length_atoms,
)

CONFIG = AuditConfig()
HYPOTHESIS = settings(derandomize=True, database=None, deadline=None, max_examples=200)


def _fermat_cubes() -> list[z3.BoolRef]:
    """x³ + y³ = z³ over positive integers: unsatisfiable, but beyond Z3's nonlinear reasoning."""
    x, y, z = z3.Ints("x y z")
    return [x > 0, y > 0, z > 0, x * x * x + y * y * y == z * z * z]


# ---------------------------------------------------------------------------
# check: SAT / UNSAT / UNKNOWN
# ---------------------------------------------------------------------------


def test_satisfiable_query_returns_a_model_that_satisfies_it() -> None:
    x, y = z3.Ints("x y")
    constraints = [x + y == 10, x > 3, y > 3]
    outcome = check(constraints, CONFIG)
    assert outcome.status is SolverStatus.SAT
    assert outcome.model is not None
    assert outcome.reason_unknown is None
    assert outcome.elapsed_ms >= 0.0
    for constraint in constraints:
        assert z3.is_true(outcome.model.eval(constraint, model_completion=True))
    values = model_values(outcome.model, {"x": x, "y": y})
    assert values["x"] + values["y"] == 10  # type: ignore[operator]


def test_unsatisfiable_query_returns_unsat_without_a_model() -> None:
    x = z3.Int("x")
    outcome = check([x > 0, x < 0], CONFIG)
    assert outcome.status is SolverStatus.UNSAT
    assert outcome.model is None
    assert outcome.reason_unknown is None


def test_empty_query_is_satisfiable() -> None:
    assert check([], CONFIG).status is SolverStatus.SAT


def test_hard_nonlinear_query_with_tiny_timeout_is_unknown_not_a_verdict() -> None:
    outcome = check(_fermat_cubes(), AuditConfig(timeout_ms=50))
    assert outcome.status is SolverStatus.UNKNOWN
    assert outcome.model is None
    assert outcome.reason_unknown
    assert outcome.elapsed_ms < 10_000


def test_solver_outcome_is_immutable() -> None:
    outcome = check([], CONFIG)
    with pytest.raises(dataclasses.FrozenInstanceError):
        outcome.status = SolverStatus.UNSAT  # type: ignore[misc]
    assert SolverOutcome(SolverStatus.UNSAT).model is None


# ---------------------------------------------------------------------------
# Determinism
# ---------------------------------------------------------------------------


_DETERMINISM_SCRIPT = """
import json
import sys

import z3

from custodes.config import AuditConfig
from custodes.solver import check, check_minimized, model_values

x, y, z = z3.Ints("x y z")
s = z3.String("s")
xs = z3.Const("xs", z3.SeqSort(z3.IntSort()))
r = z3.Real("r")
constraints = [
    x + y + z == 30, x > 0, y > x, z > y,
    z3.Length(s) == 2,
    z3.Length(xs) == 2, xs[0] < xs[1],
    r * 3 > x,
]
symbols = {"x": x, "y": y, "z": z, "s": s, "xs": xs, "r": r}
mode = sys.argv[1]
if mode == "check":
    outcome = check(constraints, AuditConfig())
elif mode == "minimized":
    outcome = check_minimized(constraints, list(symbols.values()), AuditConfig())
else:
    outcome = check_minimized(
        constraints, list(symbols.values()), AuditConfig(minimize_witnesses=False)
    )
print(outcome.status.value, json.dumps(model_values(outcome.model, symbols), sort_keys=True))
"""


def _run_in_fresh_process(mode: str) -> str:
    """Run one query in a new interpreter (a fresh Z3 context) and return its printed model."""
    completed = subprocess.run(
        [sys.executable, "-c", _DETERMINISM_SCRIPT, mode],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    return completed.stdout


def test_same_query_gives_the_same_model_in_every_run() -> None:
    first = _run_in_fresh_process("check")
    assert first.startswith("sat ")
    assert _run_in_fresh_process("check") == first


def test_minimized_query_gives_the_same_model_in_every_run() -> None:
    first = _run_in_fresh_process("minimized")
    assert first.startswith("sat ")
    assert _run_in_fresh_process("minimized") == first


def test_minimization_disabled_returns_exactly_what_check_returns() -> None:
    assert _run_in_fresh_process("unminimized") == _run_in_fresh_process("check")


def test_identical_queries_in_one_process_return_identical_models() -> None:
    x = z3.Int("x")
    constraints = [z3.Or(x == 1000003, x == 2, x == -900001)]
    models = []
    for _ in range(8):
        outcome = check(constraints, CONFIG)
        assert outcome.model is not None
        models.append(model_values(outcome.model, {"x": x})["x"])
    assert len(set(models)) == 1, models


def test_identical_minimized_queries_in_one_process_return_identical_models() -> None:
    x, y = z3.Ints("x y")
    constraints = [x + y > 1000, x > 3]
    models = []
    for round_index in range(6):
        # Unrelated terms and queries in between must not change the answer.
        noise = z3.Int(f"noise_{round_index}")
        check([noise * noise == 49 + round_index], CONFIG)
        outcome = check_minimized(constraints, [x, y], CONFIG)
        assert outcome.model is not None
        models.append(tuple(sorted(model_values(outcome.model, {"x": x, "y": y}).items())))
    assert len(set(models)) == 1, models


_HARD_MINIMIZATION_SCRIPT = """
import json

import z3

from custodes.config import AuditConfig
from custodes.solver import check_minimized, model_values

# Engine 3's postcondition query for "an upper bound of ys" against "the maximum of ys": the
# minimisation rounds of this quantified sequence query run into their per-round budget.
ys = z3.Const("ys", z3.SeqSort(z3.IntSort()))
r = z3.Int("result")
query = '''
(assert (< 0 (seq.len ys)))
(assert (let ((a!1 (forall ((j!q Int))
             (let ((a!1 (and (<= (- (seq.len ys)) j!q) (< j!q (seq.len ys)))))
               (=> (and (<= 0 j!q) (< j!q (seq.len ys))) a!1))))
      (a!2 (forall ((j!q Int))
             (let ((a!1 (seq.nth ys (ite (>= j!q 0) j!q (+ (seq.len ys) j!q)))))
               (=> (and (<= 0 j!q) (< j!q (seq.len ys))) (>= result a!1)))))
      (a!3 (forall ((i!q Int))
             (let ((a!1 (and (<= (- (seq.len ys)) i!q) (< i!q (seq.len ys)))))
               (=> (and (<= 0 i!q) (< i!q (seq.len ys))) a!1))))
      (a!4 (forall ((i!q Int))
             (let ((a!1 (seq.nth ys (ite (>= i!q 0) i!q (+ (seq.len ys) i!q)))))
               (=> (and (<= 0 i!q) (< i!q (seq.len ys))) (>= result a!1)))))
      (a!5 (exists ((i!q Int))
             (let ((a!1 (seq.nth ys (ite (>= i!q 0) i!q (+ (seq.len ys) i!q)))))
               (and (and (<= 0 i!q) (< i!q (seq.len ys))) (= result a!1))))))
  (xor (and a!1 a!2) (and a!3 a!4 a!3 a!5))))
'''
constraints = list(z3.parse_smt2_string(query, decls={"ys": ys, "result": r}))
symbols = [ys, *(ys[k] for k in range(8)), r]
outcome = check_minimized(constraints, symbols, AuditConfig())
values = model_values(outcome.model, {"ys": ys, "result": r}) if outcome.model else None
print(outcome.status.value, json.dumps(values, sort_keys=True))
"""


def test_minimization_does_not_depend_on_machine_load() -> None:
    """Concurrent fresh processes (uneven load) keep the same minimised model (ARCHITECTURE §3.5).

    The minimisation rounds of this query end at their budget, not at a model: with a
    wall-clock budget, where each round stopped depended on how busy the machine was, and
    five fresh runs gave five different witnesses.
    """
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", _HARD_MINIMIZATION_SCRIPT],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(4)
    ]
    outputs = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=300)
        assert process.returncode == 0, stderr
        outputs.append(stdout)
    assert outputs[0].startswith("sat "), outputs[0]
    assert len(set(outputs)) == 1, outputs


def test_quantified_sequence_query_outcome_does_not_depend_on_earlier_queries() -> None:
    xs = z3.Const("xs", z3.SeqSort(z3.IntSort()))
    k = z3.Int("k")
    query = [
        z3.Length(xs) >= 2,
        z3.ForAll([k], z3.Implies(z3.And(k >= 0, k < z3.Length(xs)), xs[k] >= 1)),
        z3.Exists([k], z3.And(k >= 0, k < z3.Length(xs), xs[k] == 5)),
    ]
    alone = check(query, CONFIG)
    for index in range(15):
        a, b = z3.Ints(f"a_{index} b_{index}")
        check([a * a + b * b == 25 + index, a > b], CONFIG)
    after = check(query, CONFIG)
    assert alone.status is after.status
    if alone.model is not None and after.model is not None:
        assert model_values(alone.model, {"xs": xs}) == model_values(after.model, {"xs": xs})


def test_model_is_returned_in_the_context_of_the_constraints() -> None:
    private = z3.Context()
    x = z3.Int("x", private)
    outcome = check([x > 41, x < 43], CONFIG)
    assert outcome.model is not None
    assert outcome.model.ctx == private
    assert model_values(outcome.model, {"x": x}) == {"x": 42}
    minimized = check_minimized([x > 41, x < 43], [x], CONFIG)
    assert minimized.model is not None
    assert minimized.model.ctx == private
    assert model_values(minimized.model, {"x": x}) == {"x": 42}


def test_main_context_model_evaluates_the_callers_terms() -> None:
    x = z3.Int("x")
    outcome = check([x * 3 == 21], CONFIG)
    assert outcome.model is not None
    assert outcome.model.ctx == z3.main_ctx()
    assert outcome.model.eval(x + 1).as_long() == 8


def test_pin_global_seed_sets_z3_parameters() -> None:
    try:
        pin_global_seed(7)
        assert z3.get_param("smt.random_seed") == "7"
        assert z3.get_param("sat.random_seed") == "7"
        new_solver(AuditConfig(random_seed=11))
        assert z3.get_param("smt.random_seed") == "11"
    finally:
        pin_global_seed(DEFAULT_SEED)
    assert z3.get_param("smt.random_seed") == str(DEFAULT_SEED)


# ---------------------------------------------------------------------------
# check_minimized
# ---------------------------------------------------------------------------


def test_minimization_picks_the_small_solution() -> None:
    x = z3.Int("x")
    constraints = [z3.Or(x == 1000003, x == 2, x == -900001)]
    outcome = check_minimized(constraints, [x], CONFIG)
    assert outcome.status is SolverStatus.SAT
    assert outcome.model is not None
    assert model_values(outcome.model, {"x": x}) == {"x": 2}


def test_minimization_shrinks_sequences_strings_and_reals() -> None:
    xs = z3.Const("xs", z3.SeqSort(z3.IntSort()))
    s = z3.String("s")
    r = z3.Real("r")
    constraints = [
        z3.Or(z3.Length(xs) == 40, z3.Length(xs) == 1),
        z3.Or(z3.Length(s) == 30, z3.Length(s) == 2),
        z3.Or(r == z3.RealVal("1000.5"), r == z3.RealVal("0.25")),
    ]
    plain = check(constraints, CONFIG)
    minimized = check_minimized(constraints, [xs, s, r], CONFIG)
    assert plain.model is not None
    assert minimized.model is not None

    def size(model: z3.ModelRef) -> tuple[int, int, float]:
        length_xs = model.eval(z3.Length(xs), model_completion=True).as_long()
        length_s = model.eval(z3.Length(s), model_completion=True).as_long()
        real = py_value(model.eval(r, model_completion=True))
        assert isinstance(real, float)
        return length_xs, length_s, real

    assert size(minimized.model) == (1, 2, 0.25)
    plain_size = size(plain.model)
    assert sum(plain_size) >= sum(size(minimized.model))


def test_minimization_with_mixed_int_and_real_symbols() -> None:
    x = z3.Int("x")
    r = z3.Real("r")
    constraints = [
        z3.Or(x == 1000, x == 1),
        z3.Or(r == z3.RealVal("1000.5"), r == z3.RealVal("-0.25")),
    ]
    outcome = check_minimized(constraints, [x, r], CONFIG)
    assert outcome.model is not None
    assert model_values(outcome.model, {"x": x, "r": r}) == {"x": 1, "r": -0.25}


def test_minimized_model_still_satisfies_the_constraints() -> None:
    x, y, z = z3.Ints("x y z")
    xs = z3.Const("xs", z3.SeqSort(z3.IntSort()))
    s = z3.String("s")
    constraints = [
        x + y + z == 30,
        x > 0,
        y > x,
        z > y,
        z3.Length(xs) == 2,
        xs[0] < xs[1],
        z3.Length(s) >= 1,
    ]
    outcome = check_minimized(constraints, [x, y, z, xs, s], CONFIG)
    assert outcome.status is SolverStatus.SAT
    assert outcome.model is not None
    for constraint in constraints:
        assert z3.is_true(outcome.model.eval(constraint, model_completion=True))


def test_minimization_preserves_unsat() -> None:
    x = z3.Int("x")
    outcome = check_minimized([x > 0, x < 0], [x], CONFIG)
    assert outcome.status is SolverStatus.UNSAT
    assert outcome.model is None


def test_minimization_preserves_unknown() -> None:
    x, y, z = z3.Ints("x y z")
    outcome = check_minimized(_fermat_cubes(), [x, y, z], AuditConfig(timeout_ms=50))
    assert outcome.status is SolverStatus.UNKNOWN
    assert outcome.model is None
    assert outcome.reason_unknown


def test_minimization_disabled_skips_the_search() -> None:
    x = z3.Int("x")
    constraints = [z3.Or(x == 1000003, x == 2, x == -900001)]
    outcome = check_minimized(constraints, [x], AuditConfig(minimize_witnesses=False))
    assert outcome.status is SolverStatus.SAT
    assert outcome.model is not None
    assert model_values(outcome.model, {"x": x})["x"] in {1000003, 2, -900001}


def test_minimization_without_measurable_symbols_keeps_the_first_model() -> None:
    b = z3.Bool("b")
    outcome = check_minimized([b], [b], CONFIG)
    assert outcome.status is SolverStatus.SAT
    assert outcome.model is not None
    assert model_values(outcome.model, {"b": b}) == {"b": True}


def test_minimization_with_zero_sized_model_stops_immediately() -> None:
    x = z3.Int("x")
    outcome = check_minimized([x * x == 0], [x], CONFIG)
    assert outcome.model is not None
    assert model_values(outcome.model, {"x": x}) == {"x": 0}


# ---------------------------------------------------------------------------
# py_value / model_values
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("term", "expected"),
    [
        (z3.IntVal(0), 0),
        (z3.IntVal(-17), -17),
        (z3.IntVal(2**100 + 1), 2**100 + 1),
        (z3.BoolVal(True), True),
        (z3.BoolVal(False), False),
    ],
)
def test_int_and_bool_literals_convert_exactly(term: z3.ExprRef, expected: object) -> None:
    value = py_value(term)
    assert value == expected
    assert type(value) is type(expected)


@pytest.mark.parametrize(
    ("text", "expected"),
    [("1/3", 1 / 3), ("-5/2", -2.5), ("0", 0.0), ("7", 7.0), ("1/1024", 2.0**-10)],
)
def test_rational_reals_convert_to_the_nearest_float(text: str, expected: float) -> None:
    value = py_value(z3.simplify(z3.RealVal(text)))
    assert isinstance(value, float)
    assert value == expected
    assert value == float(Fraction(text))


@pytest.mark.parametrize(
    ("constraint", "expected"),
    [
        (lambda x: z3.And(x * x == 2, x > 0), math.sqrt(2)),
        (lambda x: x * x * x == -5, -(5 ** (1 / 3))),
    ],
    ids=["sqrt2", "cube-root-minus-5"],
)
def test_algebraic_reals_from_models_convert_to_float(constraint: object, expected: float) -> None:
    x = z3.Real("x")
    assert callable(constraint)
    outcome = check([constraint(x)], CONFIG)
    assert outcome.model is not None
    raw = outcome.model.eval(x, model_completion=True)
    assert z3.is_algebraic_value(raw)
    value = py_value(raw)
    assert isinstance(value, float)
    assert math.isclose(value, expected, rel_tol=1e-12)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "plain",
        "é",
        "日本語",
        "🙂",
        "a\\b",
        "\\",
        "\x00",
        "nul\x00inside",
        "\\u{41}",
        "tab\there\n",
    ],
)
def test_string_literals_convert_verbatim(text: str) -> None:
    term = string_val(text)
    assert py_value(z3.simplify(term)) == text
    assert z3.simplify(z3.Length(term)).as_long() == len(text)


@pytest.mark.parametrize(
    "text",
    ["é", "a\\b", "\x00", "\\u{41}", "日本"],
    ids=["accent", "backslash", "nul", "escape-text", "cjk"],
)
def test_string_values_from_models_round_trip(text: str) -> None:
    s = z3.String("s")
    outcome = check([s == string_val(text)], CONFIG)
    assert outcome.model is not None
    assert model_values(outcome.model, {"s": s}) == {"s": text}


@pytest.mark.parametrize(
    ("term", "expected"),
    [
        (z3.Empty(z3.SeqSort(z3.IntSort())), []),
        (z3.Unit(z3.IntVal(5)), [5]),
        (
            z3.Concat(z3.Unit(z3.IntVal(1)), z3.Unit(z3.IntVal(-2)), z3.Unit(z3.IntVal(3))),
            [1, -2, 3],
        ),
        (
            z3.Concat(
                z3.Unit(z3.IntVal(1)), z3.Concat(z3.Unit(z3.IntVal(2)), z3.Unit(z3.IntVal(3)))
            ),
            [1, 2, 3],
        ),
        (z3.Concat(z3.Unit(z3.BoolVal(True)), z3.Unit(z3.BoolVal(False))), [True, False]),
        (z3.Concat(z3.Unit(z3.RealVal("1/2")), z3.Unit(z3.RealVal(3))), [0.5, 3.0]),
        (z3.Concat(z3.Unit(string_val("a\\")), z3.Unit(string_val("é"))), ["a\\", "é"]),
        (z3.Empty(z3.SeqSort(z3.StringSort())), []),
    ],
    ids=["empty", "unit", "concat", "nested-concat", "bools", "reals", "strings", "empty-strings"],
)
def test_sequence_literals_convert_to_lists(term: z3.ExprRef, expected: list[object]) -> None:
    assert py_value(term) == expected


def test_sequence_values_from_models_convert_to_lists() -> None:
    xs = z3.Const("xs", z3.SeqSort(z3.IntSort()))
    ys = z3.Const("ys", z3.SeqSort(z3.IntSort()))
    outcome = check([z3.Length(xs) == 2, xs[0] == 7, xs[1] == -1, z3.Length(ys) == 0], CONFIG)
    assert outcome.model is not None
    values = model_values(outcome.model, {"xs": xs, "ys": ys})
    assert values["ys"] == []
    assert isinstance(values["xs"], list)
    assert values["xs"] == [7, -1]


def test_model_values_completes_unconstrained_symbols() -> None:
    x = z3.Int("x")
    symbols = {
        "x": x,
        "free_int": z3.Int("free_int"),
        "free_real": z3.Real("free_real"),
        "free_bool": z3.Bool("free_bool"),
        "free_str": z3.String("free_str"),
        "free_seq": z3.Const("free_seq", z3.SeqSort(z3.IntSort())),
    }
    outcome = check([x == 3], CONFIG)
    assert outcome.model is not None
    values = model_values(outcome.model, symbols)
    assert values["x"] == 3
    assert isinstance(values["free_int"], int)
    assert isinstance(values["free_real"], float)
    assert isinstance(values["free_bool"], bool)
    assert isinstance(values["free_str"], str)
    assert isinstance(values["free_seq"], list)


@pytest.mark.parametrize(
    ("make", "expected"),
    [
        (lambda t: z3.If(z3.StringVal("") < t, z3.IntVal(1), z3.IntVal(2)), {"a": 1, "": 2}),
        (lambda t: z3.If(t > z3.StringVal(""), z3.IntVal(5), z3.IntVal(8)), {"a": 5, "": 8}),
        (lambda t: z3.If(z3.StringVal("") <= t, z3.IntVal(3), z3.IntVal(4)), {"a": 3, "": 3}),
        (lambda t: z3.StringVal("") < t, {"a": True, "": False}),
    ],
    ids=["empty-lt", "gt-empty", "empty-le", "bare-comparison"],
)
def test_model_value_reduces_comparisons_with_the_empty_string_to_literals(
    make: object, expected: dict[str, object]
) -> None:
    """Z3 5.5.0 evaluates ``"" < t`` in one pass to ``If("" == "a", ...)``, not to a literal."""
    t = z3.String("t")
    assert callable(make)
    term = make(t)
    for text, value in expected.items():
        outcome = check([t == z3.StringVal(text)], CONFIG)
        assert outcome.model is not None
        reduced = model_value(outcome.model, term, config=CONFIG)
        assert py_value(reduced) == value
        assert model_values(outcome.model, {"v": term, "t": t}) == {"v": value, "t": text}


_XS = z3.Const("xs", z3.SeqSort(z3.IntSort()))
_S = z3.String("s")
_LEN = z3.Length(_XS)
_I = z3.Int("i")


@pytest.mark.parametrize(
    ("make", "decided"),
    [
        (lambda: _LEN >= 0, True),
        (lambda: z3.IntVal(0) <= _LEN, True),
        (lambda: -_LEN <= 0, True),
        (lambda: _LEN + 1 >= 1, True),
        (lambda: z3.Not(_LEN < 0), True),
        (lambda: z3.If(_LEN < 0, -_LEN, _LEN) >= 0, True),
        (lambda: z3.Length(_S) >= 0, True),
        (lambda: z3.Length(z3.Concat(_XS, _XS)) >= 0, True),
        (lambda: _LEN < 0, False),
        (lambda: _LEN <= -1, False),
        (lambda: _LEN <= 100, None),
        (lambda: _LEN > 0, None),
        (lambda: z3.Int("n") <= _LEN, None),
        (lambda: z3.Int("r") >= _XS[0], None),
    ],
)
def test_length_bounds_every_sequence_meets_are_replaced_by_their_value(
    make: object, decided: bool | None
) -> None:
    assert callable(make)
    atom = make()
    rewritten = without_decided_length_atoms(atom)
    if decided is None:
        assert rewritten.eq(atom)
    else:
        assert z3.is_true(z3.simplify(rewritten)) is decided
        assert z3.is_false(z3.simplify(rewritten)) is not decided
    # Equivalent in every case: no model tells them apart.
    assert check([rewritten != atom], CONFIG).status is SolverStatus.UNSAT


def test_the_length_rewrite_keeps_the_structure_and_bound_variables() -> None:
    body = z3.Implies(z3.And(_I >= 0, _I < _LEN), _XS[_I] >= 0)
    quantified = z3.ForAll([_I], z3.And(body, _LEN >= 0))
    rewritten = without_decided_length_atoms(z3.And(_LEN >= 0, quantified, _LEN < 3))
    assert str(rewritten) == str(z3.And(True, z3.ForAll([_I], z3.And(body, True)), _LEN < 3))
    plain = z3.And(z3.Int("x") > 0, _LEN < 3)
    assert without_decided_length_atoms(plain).eq(plain)


def test_a_no_op_length_fact_does_not_make_a_sequence_query_unknown() -> None:
    """Z3 5.5.0 alone answers unknown (after the full timeout) for this query."""
    r = z3.Int("r")
    query = [_LEN >= 0, z3.Not(z3.And(_LEN > 0, r >= _XS[0]))]
    outcome = check(query, AuditConfig(timeout_ms=3_000))
    assert outcome.status is SolverStatus.SAT
    assert outcome.elapsed_ms < 1_000
    assert outcome.model is not None
    assert z3.is_true(outcome.model.eval(z3.And(*query), model_completion=True))


@pytest.mark.parametrize(
    "term",
    [
        z3.Int("x"),
        z3.Int("x") + 1,
        z3.String("s"),
        z3.Const("u", z3.DeclareSort("U")),
        z3.Const("xs", z3.SeqSort(z3.IntSort())),
    ],
    ids=["int-symbol", "int-term", "str-symbol", "uninterpreted", "seq-symbol"],
)
def test_py_value_rejects_non_literals(term: z3.ExprRef) -> None:
    with pytest.raises(ValueError, match="cannot convert"):
        py_value(term)


# ---------------------------------------------------------------------------
# String escaping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "encoded"),
    [
        ("abc", "abc"),
        ("a\\b", "a\\u{5c}b"),
        ("é", "\\u{e9}"),
        ("\x00\n", "\\u{0}\\u{a}"),
        ("\\u{41}", "\\u{5c}u{41}"),
        ("~ ", "~ "),
        ("\x7f", "\\u{7f}"),
    ],
)
def test_encode_z3_string_escapes_backslashes_and_non_printables(text: str, encoded: str) -> None:
    assert encode_z3_string(text) == encoded
    assert decode_z3_string(encoded) == text


Z3_REPRESENTABLE_TEXT = st.text(alphabet=st.characters(max_codepoint=0x2FFFF), max_size=24)


@HYPOTHESIS
@given(st.text(alphabet=st.characters(max_codepoint=0x2FFFF)))
def test_encode_then_decode_is_the_identity(text: str) -> None:
    """Every string over Z3's alphabet (code points up to U+2FFFF) is escaped losslessly."""
    encoded = encode_z3_string(text)
    assert all(0x20 <= ord(ch) <= 0x7E for ch in encoded)
    assert decode_z3_string(encoded) == text


@HYPOTHESIS
@given(
    st.text(alphabet=st.characters(max_codepoint=0x2FFFF), max_size=4),
    st.characters(min_codepoint=0x30000),
    st.text(max_size=4),
)
def test_encode_rejects_every_text_with_a_character_outside_z3s_alphabet(
    prefix: str, outside: str, suffix: str
) -> None:
    with pytest.raises(ValueError, match="outside Z3's string alphabet"):
        encode_z3_string(prefix + outside + suffix)


@HYPOTHESIS
@given(Z3_REPRESENTABLE_TEXT)
def test_string_val_round_trips_through_z3(text: str) -> None:
    term = z3.simplify(string_val(text))
    assert z3.simplify(z3.Length(term)).as_long() == len(text)
    assert decode_z3_string(term.as_string()) == text
    assert py_value(term) == text


@settings(derandomize=True, database=None, deadline=None, max_examples=60)
@given(st.text(alphabet=st.characters(max_codepoint=0x2FFFF), max_size=8))
def test_string_val_round_trips_through_a_model(text: str) -> None:
    s = z3.String("s")
    outcome = check([s == string_val(text)], CONFIG)
    assert outcome.model is not None
    assert model_values(outcome.model, {"s": s}) == {"s": text}


# ---------------------------------------------------------------------------
# Regressions: string literals outside Z3's alphabet, power/concat model values,
# quantified model values, Real values outside the float range
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["\U00030000", "\U0010ffff", "a\U000e0001b"])
def test_string_val_rejects_or_preserves_code_points_above_z3s_range(text: str) -> None:
    try:
        term = string_val(text)
    except ValueError:
        return  # an explicit rejection would be acceptable
    assert z3.simplify(z3.Length(term)).as_long() == len(text)


@pytest.mark.parametrize("text", ["\U00030000", "\U0010ffff", "flag\U000e0067"])
def test_string_val_raises_for_code_points_z3_cannot_represent(text: str) -> None:
    """Z3's string alphabet ends at U+2FFFF; ``\\u{30000}`` would be read as 9 characters."""
    with pytest.raises(ValueError, match="U\\+2FFFF"):
        string_val(text)
    with pytest.raises(ValueError, match="U\\+2FFFF"):
        encode_z3_string(text)


def test_string_val_accepts_the_last_code_point_z3_can_represent() -> None:
    term = string_val("\U0002ffff")
    assert z3.simplify(z3.Length(term)).as_long() == 1
    assert py_value(z3.simplify(term)) == "\U0002ffff"


def test_string_val_preserves_ordering_up_to_z3s_last_code_point() -> None:
    a, b = "\U0002fffe", "\U0002ffff"
    assert z3.is_true(z3.simplify(string_val(a) < string_val(b))) == (a < b)


def test_py_value_converts_a_concatenation_of_string_literals() -> None:
    assert py_value(z3.Concat(z3.StringVal("ab"), z3.StringVal("c"))) == "abc"


def _smt_term(text: str, **decls: z3.ExprRef) -> z3.ExprRef:
    """Parse ``(= sym term)`` and return ``term`` (z3py has no constructor for ``*.power``)."""
    (formula,) = z3.parse_smt2_string(f"(assert (= {text}))", decls=dict(decls))
    return formula.arg(1)


def test_py_value_expands_str_power_and_seq_power() -> None:
    s = z3.String("s")
    xs = z3.Const("xs", z3.SeqSort(z3.IntSort()))
    assert py_value(_smt_term('s (str.power "ab" 3)', s=s)) == "ababab"
    assert py_value(_smt_term('s (str.++ "x" (str.power "ab" 2))', s=s)) == "xabab"
    assert py_value(_smt_term("xs (seq.power (seq.unit 2) 3)", xs=xs)) == [2, 2, 2]
    assert py_value(_smt_term("xs (seq.++ (seq.unit 1) (seq.power (seq.unit 2) 2))", xs=xs)) == [
        1,
        2,
        2,
    ]
    assert py_value(_smt_term('s (str.power "ab" 0)', s=s)) == ""


def test_py_value_converts_a_string_unit_of_a_character() -> None:
    assert py_value(z3.Unit(z3.CharVal("a"))) == "a"


def test_py_value_rejects_a_power_that_is_too_long_to_materialise() -> None:
    xs = z3.Const("xs", z3.SeqSort(z3.IntSort()))
    with pytest.raises(ValueError, match="too long"):
        py_value(_smt_term("xs (seq.power (seq.unit 2) 1000000000)", xs=xs))


def test_model_values_converts_a_long_string_model() -> None:
    s = z3.String("s")
    outcome = check([z3.Length(s) == 30], CONFIG)
    assert outcome.model is not None
    value = model_values(outcome.model, {"s": s})["s"]
    assert isinstance(value, str)
    assert len(value) == 30


def test_model_values_converts_a_sequence_model_with_repetition() -> None:
    xs = z3.Const("xs", z3.SeqSort(z3.IntSort()))
    outcome = check([z3.Length(xs) == 5], CONFIG)
    assert outcome.model is not None
    value = model_values(outcome.model, {"xs": xs})["xs"]
    assert isinstance(value, list)
    assert len(value) == 5


@pytest.mark.parametrize("minimized", [False, True])
@pytest.mark.parametrize(
    ("sort", "kind"),
    [(z3.SeqSort(z3.IntSort()), list), (z3.StringSort(), str), (z3.SeqSort(z3.StringSort()), list)],
)
def test_model_values_converts_models_of_long_sequences_and_strings(
    sort: z3.SortRef, kind: type, minimized: bool
) -> None:
    """``len(xs) > 100`` alone makes Z3 answer with ``seq.power``/``str.power`` values."""
    xs = z3.Const("xs", sort)
    constraints = [z3.Length(xs) > 100]
    if sort == z3.SeqSort(z3.StringSort()):
        constraints.append(z3.Length(xs[0]) > 40)
    outcome = (
        check_minimized(constraints, [xs], CONFIG) if minimized else check(constraints, CONFIG)
    )
    assert outcome.model is not None
    value = model_values(outcome.model, {"xs": xs})["xs"]
    assert isinstance(value, kind)
    assert len(value) > 100
    if sort == z3.SeqSort(z3.StringSort()):
        assert isinstance(value, list)
        assert all(isinstance(item, str) for item in value)
        assert len(value[0]) > 40


def test_model_values_decides_a_result_defined_by_a_quantifier() -> None:
    """Z3 may give ``result`` a quantified formula as its model value; it is decided."""
    xs = z3.Const("xs", z3.SeqSort(z3.IntSort()))
    result = z3.Bool("result")
    i = z3.Int("i")
    sorted_xs = z3.ForAll([i], z3.Implies(z3.And(i >= 1, i < z3.Length(xs)), xs[i - 1] <= xs[i]))
    for extra in ([], [z3.Length(xs) == 0], [z3.Length(xs) == 2, xs[0] > xs[1]]):
        outcome = check([result == sorted_xs, *extra], CONFIG)
        assert outcome.status is SolverStatus.SAT
        assert outcome.model is not None
        values = model_values(outcome.model, {"xs": xs, "result": result})
        items = values["xs"]
        assert isinstance(items, list)
        assert values["result"] == all(a <= b for a, b in itertools.pairwise(items))


def test_model_values_decides_quantifiers_nested_in_a_numeric_value() -> None:
    a, result, i = z3.Ints("a result i")
    in_range = z3.ForAll([i], z3.Implies(z3.And(i >= -1, i < a), i >= 0))
    outcome = check([result == z3.If(in_range, 2, -1)], CONFIG)
    assert outcome.model is not None
    values = model_values(outcome.model, {"a": a, "result": result})
    value_a = values["a"]
    assert isinstance(value_a, int)
    assert values["result"] == (2 if all(k >= 0 for k in range(-1, value_a)) else -1)


def test_model_values_raises_value_error_for_a_real_outside_the_float_range() -> None:
    x = z3.Real("x")
    outcome = check([x > z3.RealVal(10) ** 600], CONFIG)
    assert outcome.model is not None
    with pytest.raises(ValueError, match="float"):
        model_values(outcome.model, {"x": x})
    with pytest.raises(ValueError, match="float"):
        py_value(z3.simplify(z3.RealVal(10) ** 400))


def test_py_value_folds_numbers_that_models_keep_as_arithmetic_terms() -> None:
    """Models may write a large number as ``1 + 10**600``, which ``simplify`` keeps."""
    n = z3.Int("n")
    outcome = check([n > z3.IntVal(10) ** 600], CONFIG)
    assert outcome.model is not None
    value = model_values(outcome.model, {"n": n})["n"]
    assert isinstance(value, int)
    assert value > 10**600
    assert py_value(z3.IntVal(2) ** 10 + 1) == 1025
    assert py_value(z3.RealVal(1) / 4 - z3.RealVal(2) ** 2) == -3.75


# ---------------------------------------------------------------------------
# Regressions from the adversarial review
# ---------------------------------------------------------------------------


def test_minimization_of_a_real_objective_never_raises() -> None:
    """F3: minimising a Real measure produced rationals with more than 4300 digits,
    and converting them raised Python's int/str limit ValueError."""
    x, y = z3.Reals("x y")
    tiny = z3.RealVal("1/1" + "0" * 5000)
    constraints = [y != 0, x / y > 2, x > 0, x < tiny]
    outcome = check_minimized(constraints, [x, y], CONFIG)
    assert outcome.status is SolverStatus.SAT
    assert outcome.model is not None
    assert z3.is_true(outcome.model.eval(z3.And(*constraints), model_completion=True))


def test_py_value_of_an_int_beyond_pythons_digit_limit_is_a_value_error() -> None:
    """F8: Python cannot print (or json-dump) ints over sys.get_int_max_str_digits()
    digits; py_value reports that as the documented ValueError, not a bare crash."""
    limit = sys.get_int_max_str_digits()
    assert limit > 0
    big = z3.IntVal("9" * (limit + 1))
    with pytest.raises(ValueError, match="digits"):
        py_value(big)
    assert py_value(z3.IntVal("9" * limit)) == int("9" * limit)
    with pytest.raises(ValueError, match="digits"):
        py_value(z3.RealVal(f"{'7' * (limit + 1)}/3"))


def test_minimization_with_huge_numbers_in_the_model_keeps_a_model() -> None:
    """F8: a model value of 5000 digits must not crash check_minimized."""
    x = z3.Int("x")
    outcome = check_minimized([x > z3.IntVal("9" * 5000)], [x], CONFIG)
    assert outcome.status is SolverStatus.SAT
    assert outcome.model is not None


@pytest.mark.parametrize("length", [1500, 3000])
def test_py_value_reads_long_right_nested_concatenations(length: int) -> None:
    """Models of long sequences/strings are nested Concat terms; reading them must
    not recurse once per element (it used to overflow the stack at about 1000)."""
    seq = z3.Unit(z3.IntVal(-1))
    text = z3.StringVal("z")
    for k in range(length):
        seq = z3.Concat(z3.Unit(z3.IntVal(k)), seq)
        text = z3.Concat(z3.StringVal("ab"[k % 2]), text)
    assert py_value(seq) == [*reversed(range(length)), -1]
    assert py_value(text) == "".join("ab"[k % 2] for k in reversed(range(length))) + "z"
