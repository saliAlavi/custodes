"""Semantics tests for :mod:`custodes.ir.evaluator`.

The evaluator interprets typed SpecIR with native Python semantics and turns
every Python exception into :class:`~custodes.errors.EvaluationError`
(ARCHITECTURE.md §3.2, §4.1; ADR 0002).  Expected values in these tests are
hard-coded Python results, not recomputed with the operators under test.

The Hypothesis differential tests at the end build random expression *text*
and compare ``evaluate(parse(text))`` with Python's own evaluation of the same
text (``eval`` with an empty ``__builtins__``; tests live outside ``src/``).
"""

from __future__ import annotations

import math
import subprocess
import sys
import time
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from custodes.errors import CustodesError, EvaluationError
from custodes.ir.evaluator import (
    MAX_QUANTIFIER_RANGE,
    EvaluationLimitError,
    PyValue,
    all_hold,
    clause_holds,
    evaluate,
    failing_clauses,
)
from custodes.ir.parser import build_spec, parse_clause, parse_expression
from custodes.ir.schema import (
    BOOL,
    INT,
    REAL,
    STR,
    Call,
    Clause,
    ClauseKind,
    ClauseLanguage,
    Compare,
    Const,
    Expr,
    Name,
    Param,
    Quantifier,
    TypeInfo,
    UnaryOp,
    seq_of,
)

SCOPE: dict[str, TypeInfo] = {
    "a": INT,
    "b": INT,
    "c": INT,
    "d": INT,
    "i": INT,
    "x": REAL,
    "y": REAL,
    "p": BOOL,
    "q": BOOL,
    "s": STR,
    "t": STR,
    "xs": seq_of(INT),
    "ys": seq_of(INT),
    "fs": seq_of(REAL),
    "bs": seq_of(BOOL),
    "ss": seq_of(STR),
}


def ev(text: str, *, as_condition: bool = False, **env: PyValue) -> PyValue:
    """Parse ``text`` against :data:`SCOPE` and evaluate it in ``env``."""
    return evaluate(parse_expression(text, SCOPE, as_condition=as_condition), env)


def eval_error(text: str, **env: PyValue) -> EvaluationError:
    """Evaluate ``text`` and return the :class:`EvaluationError` it must raise."""
    expr = parse_expression(text, SCOPE, as_condition=False)
    with pytest.raises(EvaluationError) as info:
        evaluate(expr, env)
    return info.value


def same_float(actual: PyValue, expected: float) -> bool:
    """Exact float equality that also distinguishes ``0.0`` from ``-0.0``."""
    return isinstance(actual, float) and repr(actual) == repr(expected)


def python_clause(text: str, kind: ClauseKind = ClauseKind.ENSURES) -> Clause:
    """A Python clause over :data:`SCOPE` (``result`` typed ``int``)."""
    params = [Param(name=n, type=t) for n, t in SCOPE.items()]
    return parse_clause(text, kind, params, INT)


# ---------------------------------------------------------------------------
# Leaves
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("node", "expected"),
    [
        (Const(type=INT, value=3), 3),
        (Const(type=REAL, value=-0.5), -0.5),
        (Const(type=BOOL, value=True), True),
        (Const(type=STR, value="hi"), "hi"),
    ],
)
def test_constant_evaluates_to_its_python_value(node: Expr, expected: PyValue) -> None:
    value = evaluate(node, {})
    assert value == expected
    assert type(value) is type(expected)


def test_name_reads_the_environment() -> None:
    assert ev("a", a=7) == 7
    assert ev("xs", xs=[1, 2]) == [1, 2]
    assert ev("s", s="abc") == "abc"


def test_unknown_name_raises_evaluation_error() -> None:
    with pytest.raises(EvaluationError, match="ghost"):
        evaluate(Name(type=INT, id="ghost"), {"a": 1})


def test_evaluation_error_is_a_custodes_error() -> None:
    assert issubclass(EvaluationError, CustodesError)


# ---------------------------------------------------------------------------
# Unary operators
# ---------------------------------------------------------------------------


def test_negation_of_int_and_float() -> None:
    assert ev("-a", a=5) == -5
    assert ev("-x", x=-2.5) == 2.5


def test_negation_of_positive_zero_float_is_negative_zero() -> None:
    assert same_float(ev("-x", x=0.0), -0.0)


def test_unary_plus_is_identity() -> None:
    node = UnaryOp(type=INT, op="pos", operand=Name(type=INT, id="a"))
    assert evaluate(node, {"a": -4}) == -4


def test_not_negates_a_bool() -> None:
    assert ev("not p", p=True) is False
    assert ev("not p", p=False) is True


def test_unary_minus_on_wrong_runtime_type_is_an_evaluation_error() -> None:
    error = eval_error("-a", a="text")
    assert isinstance(error.__cause__, TypeError)


# ---------------------------------------------------------------------------
# Arithmetic
# ---------------------------------------------------------------------------


def test_add_sub_mul_on_ints() -> None:
    assert ev("a + b", a=2, b=3) == 5
    assert ev("a - b", a=2, b=3) == -1
    assert ev("a * b", a=-2, b=3) == -6


def test_mixed_int_float_arithmetic_gives_float() -> None:
    value = ev("a + x", a=1, x=0.5)
    assert value == 1.5
    assert isinstance(value, float)


def test_add_concatenates_strings() -> None:
    assert ev("s + t", s="ab", t="cd") == "abcd"


def test_add_concatenates_lists_without_mutating_the_environment() -> None:
    env: dict[str, PyValue] = {"xs": [1, 2], "ys": [3]}
    assert evaluate(parse_expression("xs + ys", SCOPE, as_condition=False), env) == [1, 2, 3]
    assert env == {"xs": [1, 2], "ys": [3]}


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [(7, 2, 3.5), (4, 2, 2.0), (-7, 2, -3.5), (1, 3, 1 / 3)],
)
def test_true_division_of_ints_gives_float(a: int, b: int, expected: float) -> None:
    value = ev("a / b", a=a, b=b)
    assert isinstance(value, float)
    assert value == expected


@pytest.mark.parametrize(
    ("a", "b", "quotient", "remainder"),
    [
        (7, 2, 3, 1),
        (-7, 2, -4, 1),
        (7, -2, -4, -1),
        (-7, -2, 3, -1),
        (0, 5, 0, 0),
        (-1, 3, -1, 2),
        (6, 3, 2, 0),
        (-6, 3, -2, 0),
    ],
)
def test_int_floor_division_and_modulo_follow_python_floor_semantics(
    a: int, b: int, quotient: int, remainder: int
) -> None:
    assert ev("a // b", a=a, b=b) == quotient
    assert ev("a % b", a=a, b=b) == remainder
    assert type(ev("a // b", a=a, b=b)) is int


@pytest.mark.parametrize(
    ("x", "y", "quotient", "remainder"),
    [
        (-7.5, 2.0, -4.0, 0.5),
        (7.5, -2.0, -4.0, -0.5),
        (7.5, 2.0, 3.0, 1.5),
        (-0.0, 1.0, -0.0, 0.0),
        (0.0, -5.0, -0.0, -0.0),
    ],
)
def test_float_floor_division_and_modulo_follow_python_semantics(
    x: float, y: float, quotient: float, remainder: float
) -> None:
    assert same_float(ev("x // y", x=x, y=y), quotient)
    assert same_float(ev("x % y", x=x, y=y), remainder)


def test_mixed_floor_division_gives_float() -> None:
    assert same_float(ev("a // x", a=7, x=2.0), 3.0)


@pytest.mark.parametrize("op", ["/", "//", "%"])
@pytest.mark.parametrize(("numerator", "zero"), [("a", "b"), ("x", "y"), ("a", "y")])
def test_division_by_zero_raises_evaluation_error(op: str, numerator: str, zero: str) -> None:
    error = eval_error(f"{numerator} {op} {zero}", a=7, b=0, x=1.5, y=0.0)
    assert isinstance(error.__cause__, ZeroDivisionError)


def test_true_division_of_huge_ints_overflows() -> None:
    error = eval_error("a / b", a=10**400, b=3)
    assert isinstance(error.__cause__, OverflowError)


def test_mixing_a_huge_int_with_a_float_overflows() -> None:
    error = eval_error("a * x", a=10**400, x=1.5)
    assert isinstance(error.__cause__, OverflowError)


def test_arithmetic_on_wrong_runtime_types_is_an_evaluation_error() -> None:
    error = eval_error("a + 1", a="text")
    assert isinstance(error.__cause__, TypeError)


# ---------------------------------------------------------------------------
# Comparisons
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("a == b", False),
        ("a != b", True),
        ("a < b", True),
        ("a <= b", True),
        ("a > b", False),
        ("a >= b", False),
        ("a <= c", True),
        ("a >= c", True),
        ("a < c", False),
    ],
)
def test_int_comparisons(text: str, expected: bool) -> None:
    assert ev(text, a=1, b=2, c=1) is expected


def test_int_equals_float_with_the_same_value() -> None:
    assert ev("a == x", a=1, x=1.0) is True


def test_string_ordering_is_lexicographic() -> None:
    assert ev("s < t", s="abc", t="abd") is True
    assert ev("s < t", s="Z", t="a") is True
    assert ev("s < t", s="ab", t="a") is False


def test_list_and_bool_equality() -> None:
    assert ev("xs == ys", xs=[1, 2], ys=[1, 2]) is True
    assert ev("xs != ys", xs=[1, 2], ys=[2, 1]) is True
    assert ev("p == q", p=True, q=False) is False


@pytest.mark.parametrize(("a", "expected"), [(-1, False), (0, True), (9, True), (10, False)])
def test_chained_comparison(a: int, expected: bool) -> None:
    assert ev("0 <= a < 10", a=a) is expected


def test_chained_comparison_short_circuits_a_division_by_zero() -> None:
    # `d != 0 < 10 // d` means `d != 0 and 0 < 10 // d`.
    assert ev("d != 0 < 10 // d", d=0) is False
    assert ev("d != 0 < 10 // d", d=5) is True


def test_chained_comparison_evaluates_later_operands_when_earlier_ones_hold() -> None:
    error = eval_error("0 == d < 10 // d", d=0)
    assert isinstance(error.__cause__, ZeroDivisionError)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("t in s", True),
        ("t not in s", False),
        ("'' in s", True),
        ("'zz' in s", False),
        ("a in xs", True),
        ("a not in xs", False),
        ("c in xs", False),
        ("'b' in ss", True),
        ("p in bs", False),
    ],
)
def test_membership_is_substring_for_str_and_element_for_lists(text: str, expected: bool) -> None:
    env: dict[str, PyValue] = {
        "s": "cabd",
        "t": "ab",
        "a": 2,
        "c": 9,
        "xs": [1, 2, 3],
        "ss": ["a", "b"],
        "p": False,
        "bs": [True],
    }
    assert evaluate(parse_expression(text, SCOPE, as_condition=False), env) is expected


def test_ordering_values_of_incompatible_runtime_types_is_an_evaluation_error() -> None:
    error = eval_error("s < t", s="a", t=1)
    assert isinstance(error.__cause__, TypeError)


# ---------------------------------------------------------------------------
# Boolean logic
# ---------------------------------------------------------------------------

TRUTH = [(False, False), (False, True), (True, False), (True, True)]


@pytest.mark.parametrize(("p", "q"), TRUTH)
def test_and_or_truth_tables(p: bool, q: bool) -> None:
    assert ev("p and q", p=p, q=q) is (p and q)
    assert ev("p or q", p=p, q=q) is (p or q)


def test_and_or_with_three_operands() -> None:
    assert ev("p and q and a > 0", p=True, q=True, a=1) is True
    assert ev("p and q and a > 0", p=True, q=True, a=0) is False
    assert ev("p or q or a > 0", p=False, q=False, a=1) is True


def test_and_short_circuits_a_division_by_zero() -> None:
    assert ev("d != 0 and 10 // d > 1", d=0) is False


def test_or_short_circuits_a_division_by_zero() -> None:
    assert ev("d == 0 or 10 // d > 1", d=0) is True


def test_and_evaluates_operands_left_to_right() -> None:
    error = eval_error("10 // d > 1 and d != 0", d=0)
    assert isinstance(error.__cause__, ZeroDivisionError)


@pytest.mark.parametrize(("a", "b", "expected"), [(0, 5, False), (3, 0, False), (3, 5, True)])
def test_and_on_ints_in_condition_position_uses_truthiness(a: int, b: int, expected: bool) -> None:
    assert ev("a and b", as_condition=True, a=a, b=b) is expected


@pytest.mark.parametrize(("p", "q"), TRUTH)
def test_logic_operator_truth_tables(p: bool, q: bool) -> None:
    assert ev("implies(p, q)", p=p, q=q) is ((not p) or q)
    assert ev("iff(p, q)", p=p, q=q) is (p == q)
    assert ev("xor(p, q)", p=p, q=q) is (p != q)


def test_implies_short_circuits_when_the_premise_is_false() -> None:
    assert ev("implies(d != 0, 10 // d > 0)", d=0) is True


def test_implies_evaluates_the_conclusion_when_the_premise_is_true() -> None:
    error = eval_error("implies(d == 0, 10 // d > 0)", d=0)
    assert isinstance(error.__cause__, ZeroDivisionError)


@pytest.mark.parametrize("op", ["iff", "xor"])
@pytest.mark.parametrize("premise", ["d == 0", "d != 0"])
def test_iff_and_xor_evaluate_both_operands(op: str, premise: str) -> None:
    error = eval_error(f"{op}({premise}, 10 // d > 0)", d=0)
    assert isinstance(error.__cause__, ZeroDivisionError)


# ---------------------------------------------------------------------------
# Conditional expressions
# ---------------------------------------------------------------------------


def test_ifexp_selects_a_branch() -> None:
    assert ev("a if p else b", p=True, a=1, b=2) == 1
    assert ev("a if p else b", p=False, a=1, b=2) == 2


def test_ifexp_evaluates_only_the_selected_branch() -> None:
    assert ev("10 // d if d != 0 else 0", d=0) == 0
    assert ev("0 if d == 0 else 10 // d", d=0) == 0
    assert ev("10 // d if d != 0 else 0", d=5) == 2


def test_ifexp_condition_errors_propagate() -> None:
    error = eval_error("a if 10 // d > 0 else b", a=1, b=2, d=0)
    assert isinstance(error.__cause__, ZeroDivisionError)


def test_ifexp_with_mixed_numeric_branches_keeps_the_native_value() -> None:
    value = ev("a if p else x", p=True, a=3, x=0.5)
    assert value == 3
    assert type(value) is int


def test_ifexp_condition_uses_truthiness() -> None:
    assert ev("1 if s else 2", s="") == 2
    assert ev("1 if xs else 2", xs=[0]) == 1


# ---------------------------------------------------------------------------
# Built-in calls
# ---------------------------------------------------------------------------


def test_abs() -> None:
    assert ev("abs(a)", a=-3) == 3
    assert ev("abs(x)", x=-2.5) == 2.5
    assert same_float(ev("abs(x)", x=-0.0), 0.0)


def test_min_and_max() -> None:
    assert ev("min(a, b)", a=3, b=-1) == -1
    assert ev("max(a, b, c)", a=3, b=-1, c=7) == 7
    assert ev("min(a, b, c)", a=3, b=-1, c=7) == -1


def test_min_and_max_return_the_first_argument_on_ties() -> None:
    value = ev("max(a, x)", a=1, x=1.0)
    assert value == 1
    assert type(value) is int
    assert same_float(ev("min(x, y)", x=0.0, y=-0.0), 0.0)
    assert same_float(ev("max(x, y)", x=-0.0, y=0.0), -0.0)


def test_min_evaluates_every_argument() -> None:
    error = eval_error("min(a, 10 // d)", a=1, d=0)
    assert isinstance(error.__cause__, ZeroDivisionError)


def test_len_of_str_and_list() -> None:
    assert ev("len(s)", s="abc") == 3
    assert ev("len(xs)", xs=[]) == 0
    assert ev("len(ss)", ss=["a", "bb"]) == 2


@pytest.mark.parametrize(("x", "expected"), [(2.7, 2), (-2.7, -2), (-0.5, 0), (3.0, 3)])
def test_int_truncates_toward_zero(x: float, expected: int) -> None:
    value = ev("int(x)", x=x)
    assert value == expected
    assert type(value) is int


def test_int_of_an_int_is_the_identity() -> None:
    node = Call(type=INT, func="int", args=[Name(type=INT, id="a")])
    assert evaluate(node, {"a": -7}) == -7


@pytest.mark.parametrize(
    ("x", "cause"), [(math.inf, OverflowError), (-math.inf, OverflowError), (math.nan, ValueError)]
)
def test_int_of_a_non_finite_float_is_an_evaluation_error(x: float, cause: type[Exception]) -> None:
    error = eval_error("int(x)", x=x)
    assert isinstance(error.__cause__, cause)


def test_float_conversion() -> None:
    assert same_float(ev("float(a)", a=3), 3.0)


def test_float_of_a_huge_int_overflows() -> None:
    error = eval_error("float(a)", a=10**400)
    assert isinstance(error.__cause__, OverflowError)


# CS-1: a float-declared name may hold a native int (Python's typing accepts `int` for
# `float`, and so do the engines and runtime checks); `float(name)` must convert it as
# Python does, rounding beyond 2**53 and raising OverflowError from about 2**1024.


def test_float_of_a_float_declared_name_holding_an_int_rounds_like_python() -> None:
    clause = parse_clause(
        "float(result) == float(STEP * n)",
        ClauseKind.ENSURES,
        [Param(name="n", type=INT)],
        REAL,
        constants={"STEP": 2**60},
    )
    env: dict[str, PyValue] = {"n": 1, "result": 2**60 + 1}
    expected = float(2**60 + 1) == float(2**60)
    assert expected is True
    assert clause_holds(clause, env) is expected
    assert ev("float(x) == x", x=2**53 + 1) is (float(2**53 + 1) == 2**53 + 1)
    assert same_float(ev("float(x)", x=3), 3.0)
    assert isinstance(ev("float(x)", x=3), float)


def test_float_of_a_float_declared_name_holding_a_huge_int_overflows() -> None:
    error = eval_error("float(x)", x=10**400)
    assert isinstance(error.__cause__, OverflowError)
    clause = parse_clause("float(result) > 0", ClauseKind.ENSURES, [], REAL)
    assert clause_holds(clause, {"result": 10**400}) is False
    assert clause_holds(clause, {"result": 10**300}) is True


@pytest.mark.parametrize(
    ("text", "env", "expected"),
    [
        ("a", {"a": 0}, False),
        ("a", {"a": -2}, True),
        ("x", {"x": 0.0}, False),
        ("x", {"x": -0.0}, False),
        ("x", {"x": 1e-300}, True),
        ("s", {"s": ""}, False),
        ("s", {"s": " "}, True),
        ("xs", {"xs": []}, False),
        ("xs", {"xs": [0]}, True),
        ("bool(a)", {"a": 3}, True),
        ("not ss", {"ss": []}, True),
    ],
)
def test_truthiness_in_condition_position(
    text: str, env: dict[str, PyValue], expected: bool
) -> None:
    assert ev(text, as_condition=True, **env) is expected


# ---------------------------------------------------------------------------
# Subscripts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("i", "expected"), [(0, 10), (2, 30), (-1, 30), (-3, 10)])
def test_list_subscript_supports_negative_indices(i: int, expected: int) -> None:
    assert ev("xs[i]", xs=[10, 20, 30], i=i) == expected


@pytest.mark.parametrize("i", [3, -4, 10**30, -(10**30)])
def test_list_subscript_out_of_range_raises(i: int) -> None:
    error = eval_error("xs[i]", xs=[10, 20, 30], i=i)
    assert isinstance(error.__cause__, IndexError)


def test_subscript_of_an_empty_list_raises() -> None:
    error = eval_error("xs[0]", xs=[])
    assert isinstance(error.__cause__, IndexError)


def test_string_subscript_returns_a_one_character_string() -> None:
    assert ev("s[1]", s="abc") == "b"
    assert ev("s[-1]", s="abc") == "c"
    error = eval_error("s[3]", s="abc")
    assert isinstance(error.__cause__, IndexError)


def test_subscript_with_computed_index() -> None:
    assert ev("xs[len(xs) - 1]", xs=[4, 5, 6]) == 6
    assert ev("bs[0]", bs=[True, False]) is True
    assert ev("fs[-1]", fs=[0.5, 1.5]) == 1.5


def test_subscript_with_a_non_int_runtime_index_is_an_evaluation_error() -> None:
    error = eval_error("xs[i]", xs=[1, 2], i=1.5)
    assert isinstance(error.__cause__, TypeError)


# ---------------------------------------------------------------------------
# Quantifiers
# ---------------------------------------------------------------------------


def test_forall_and_exists() -> None:
    assert ev('forall("k", 0, len(xs), xs[k] > 0)', xs=[1, 2, 3]) is True
    assert ev('forall("k", 0, len(xs), xs[k] > 1)', xs=[1, 2, 3]) is False
    assert ev('exists("k", 0, len(xs), xs[k] == 2)', xs=[1, 2, 3]) is True
    assert ev('exists("k", 0, len(xs), xs[k] == 5)', xs=[1, 2, 3]) is False


@pytest.mark.parametrize(("lo", "hi"), [(0, 0), (5, 5), (3, -3)])
def test_quantifier_over_an_empty_range(lo: int, hi: int) -> None:
    assert ev('forall("k", a, b, k != k)', a=lo, b=hi) is True
    assert ev('exists("k", a, b, k == k)', a=lo, b=hi) is False


def test_quantifier_body_sees_the_bound_variable() -> None:
    assert ev('forall("k", a, b, a <= k < b)', a=-3, b=4) is True
    assert ev('exists("k", 0, 10, k * k == 49)') is True


def test_exists_evaluates_every_index_even_after_a_witness() -> None:
    # k = 0 already satisfies the body; k = 2 divides by zero.
    error = eval_error('exists("k", 0, 3, 6 // (2 - k) > 0)')
    assert isinstance(error.__cause__, ZeroDivisionError)


def test_forall_evaluates_every_index_even_after_a_counterexample() -> None:
    # k = 0 already falsifies the body; k = 2 divides by zero.
    error = eval_error('forall("k", 0, 3, 6 // (2 - k) < 0)')
    assert isinstance(error.__cause__, ZeroDivisionError)


def test_quantifier_body_index_error_propagates() -> None:
    error = eval_error('forall("k", 0, len(xs) + 1, xs[k] >= 0)', xs=[1, 2])
    assert isinstance(error.__cause__, IndexError)


def test_quantifier_bound_errors_propagate() -> None:
    error = eval_error('forall("k", 0, 10 // d, k >= 0)', d=0)
    assert isinstance(error.__cause__, ZeroDivisionError)


def test_nested_quantifiers() -> None:
    assert ev('forall("k", 0, 3, exists("j", 0, 3, k + j == 2))') is True
    assert ev('exists("k", 0, 3, forall("j", 0, 3, k > j))') is False
    assert ev('exists("k", 0, 4, forall("j", 0, 3, k > j))') is True


def test_quantifier_variable_shadows_the_environment_and_does_not_leak() -> None:
    body = Compare(
        type=BOOL, ops=["lt"], operands=[Name(type=INT, id="i"), Const(type=INT, value=3)]
    )
    node = Quantifier(
        type=BOOL,
        kind="forall",
        var="i",
        lo=Const(type=INT, value=0),
        hi=Name(type=INT, id="n"),
        body=body,
    )
    env: dict[str, PyValue] = {"i": 100, "n": 3}
    assert evaluate(node, env) is True
    assert env == {"i": 100, "n": 3}


def test_quantifier_with_non_int_bounds_is_an_evaluation_error() -> None:
    node = Quantifier(
        type=BOOL,
        kind="exists",
        var="k",
        lo=Const(type=INT, value=0),
        hi=Name(type=INT, id="n"),
        body=Const(type=BOOL, value=True),
    )
    with pytest.raises(EvaluationError):
        evaluate(node, {"n": 2.5})


def _const_quantifier(kind: str, size: int) -> Quantifier:
    return Quantifier(
        type=BOOL,
        kind="forall" if kind == "forall" else "exists",
        var="k",
        lo=Const(type=INT, value=-5),
        hi=Const(type=INT, value=-5 + size),
        body=Const(type=BOOL, value=True),
    )


def test_quantifier_range_above_the_limit_is_rejected_without_iterating() -> None:
    start = time.process_time()
    with pytest.raises(EvaluationError, match="MAX_QUANTIFIER_RANGE"):
        evaluate(_const_quantifier("forall", MAX_QUANTIFIER_RANGE + 1), {})
    assert time.process_time() - start < 1.0


def test_quantifier_range_at_the_limit_is_evaluated() -> None:
    assert MAX_QUANTIFIER_RANGE == 1_000_000
    assert evaluate(_const_quantifier("exists", MAX_QUANTIFIER_RANGE), {}) is True


# ---------------------------------------------------------------------------
# Clauses
# ---------------------------------------------------------------------------


def test_clause_holds_when_true() -> None:
    clause = python_clause("result == a + 1")
    assert clause_holds(clause, {"a": 1, "result": 2}) is True
    assert clause_holds(clause, {"a": 1, "result": 3}) is False


def test_a_clause_that_raises_does_not_hold() -> None:
    clause = python_clause("10 // d > 0")
    assert clause_holds(clause, {"d": 0}) is False
    assert clause_holds(clause, {"d": 3}) is True


def test_a_clause_with_a_missing_variable_does_not_hold() -> None:
    assert clause_holds(python_clause("result > 0"), {}) is False


def test_clause_holds_uses_truthiness_of_the_clause() -> None:
    assert clause_holds(python_clause("result"), {"result": 0}) is False
    assert clause_holds(python_clause("result"), {"result": 7}) is True


def _smt_clause() -> Clause:
    return Clause(kind=ClauseKind.REQUIRES, source="(> a 0)", language=ClauseLanguage.SMTLIB)


def test_clause_holds_rejects_smtlib_clauses() -> None:
    with pytest.raises(ValueError, match="SMT-LIB"):
        clause_holds(_smt_clause(), {"a": 1})


def test_all_hold() -> None:
    ok = python_clause("a > 0")
    bad = python_clause("a > 5")
    raising = python_clause("10 // d > 0")
    env: dict[str, PyValue] = {"a": 1, "d": 0}
    assert all_hold([], env) is True
    assert all_hold([ok], env) is True
    assert all_hold([ok, bad], env) is False
    assert all_hold([ok, raising], env) is False


def test_all_hold_rejects_smtlib_clauses_even_after_a_failing_clause() -> None:
    with pytest.raises(ValueError, match="SMT-LIB"):
        all_hold([python_clause("a > 5"), _smt_clause()], {"a": 1})


def test_failing_clauses_lists_violated_and_raising_clauses_in_order() -> None:
    ok = python_clause("a > 0")
    bad = python_clause("a > 5")
    raising = python_clause("10 // d > 0")
    env: dict[str, PyValue] = {"a": 1, "d": 0}
    assert failing_clauses([raising, ok, bad], env) == [raising, bad]
    assert failing_clauses([ok], env) == []
    assert failing_clauses([], env) == []


def test_failing_clauses_rejects_smtlib_clauses() -> None:
    with pytest.raises(ValueError, match="SMT-LIB"):
        failing_clauses([_smt_clause()], {"a": 1})


def test_spec_clauses_end_to_end() -> None:
    spec = build_spec(
        "withdraw",
        [Param(name="balance", type=INT), Param(name="amount", type=INT)],
        INT,
        requires=["balance >= 0", "amount > 0"],
        ensures=[
            "implies(amount <= balance, result == balance - amount)",
            "implies(amount > balance, result == balance)",
        ],
        invariants=["result >= 0"],
    )
    inputs: dict[str, PyValue] = {"balance": 10, "amount": 4}
    assert all_hold(spec.preconditions, inputs) is True
    assert all_hold(spec.postconditions, {**inputs, "result": 6}) is True
    wrong = failing_clauses(spec.postconditions, {**inputs, "result": -1})
    assert [c.kind for c in wrong] == [ClauseKind.ENSURES, ClauseKind.INVARIANT]
    assert all_hold(spec.preconditions, {"balance": -1, "amount": 4}) is False


# ---------------------------------------------------------------------------
# Module hygiene
# ---------------------------------------------------------------------------


def test_evaluator_does_not_import_z3() -> None:
    code = "import sys, custodes.ir.evaluator; sys.exit(1 if 'z3' in sys.modules else 0)"
    completed = subprocess.run([sys.executable, "-c", code], check=False, timeout=60)
    assert completed.returncode == 0


# ---------------------------------------------------------------------------
# Differential tests against Python's own evaluation of the same text
# ---------------------------------------------------------------------------

INT_VARS = ("a", "b", "c")
INT_LITERALS = ("0", "1", "-1", "2", "-3", "5")
INT_SCOPE: dict[str, TypeInfo] = dict.fromkeys(INT_VARS, INT)
FLOAT_SCOPE: dict[str, TypeInfo] = {"a": INT, "x": REAL, "y": REAL}
CMP_OPS = ("==", "!=", "<", "<=", ">", ">=")
INT_OPS = ("+", "-", "*", "//", "%")
FLOAT_OPS = ("+", "-", "*", "/", "//", "%")
PY_GLOBALS: dict[str, Any] = {
    "__builtins__": {},
    "abs": abs,
    "min": min,
    "max": max,
    "bool": bool,
    "int": int,
    "float": float,
}
PY_ERRORS = (ArithmeticError, ValueError, TypeError, IndexError)
DIFF_SETTINGS = settings(
    derandomize=True,
    database=None,
    max_examples=300,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


@st.composite
def risky_texts(draw: st.DrawFn, depth: int) -> tuple[str, str]:
    """``(v, text)`` where ``text`` divides by the variable ``v`` (raises when ``v == 0``)."""
    v = draw(st.sampled_from(INT_VARS))
    return v, f"({draw(int_texts(depth))} {draw(st.sampled_from(['//', '%']))} {v})"


@st.composite
def int_texts(draw: st.DrawFn, depth: int = 3) -> str:
    """Text of an ``int``-typed expression over :data:`INT_VARS`."""
    if depth <= 0 or draw(st.integers(0, 4)) == 0:
        return draw(st.sampled_from(INT_VARS + INT_LITERALS))
    sub = int_texts(depth - 1)
    kind = draw(
        st.sampled_from(["binop", "binop", "binop", "unary", "abs", "minmax", "if", "guard", "pow"])
    )
    if kind == "binop":
        return f"({draw(sub)} {draw(st.sampled_from(INT_OPS))} {draw(sub)})"
    if kind == "unary":
        return f"{draw(st.sampled_from(['-', '+']))}({draw(sub)})"
    if kind == "abs":
        return f"abs({draw(sub)})"
    if kind == "minmax":
        args = [draw(sub) for _ in range(draw(st.integers(2, 3)))]
        return f"{draw(st.sampled_from(['min', 'max']))}({', '.join(args)})"
    if kind == "if":
        return f"({draw(sub)} if {draw(cond_texts(depth - 1))} else {draw(sub)})"
    if kind == "guard":  # only the selected branch may divide by zero
        v, risky = draw(risky_texts(depth - 1))
        if draw(st.booleans()):
            return f"({risky} if {v} != 0 else {draw(sub)})"
        return f"({draw(sub)} if {v} == 0 else {risky})"
    # `** 0` has dedicated regression tests (test_parser.py, test_ir_and_z3.py).
    return f"({draw(sub)}) ** {draw(st.integers(1, 3))}"


@st.composite
def compare_texts(draw: st.DrawFn, depth: int = 2) -> str:
    """Text of a (possibly chained) comparison of ``int`` expressions."""
    operands = [draw(int_texts(depth)) for _ in range(draw(st.integers(2, 3)))]
    text = operands[0]
    for operand in operands[1:]:
        text += f" {draw(st.sampled_from(CMP_OPS))} {operand}"
    return f"({text})"


@st.composite
def guarded_texts(draw: st.DrawFn, depth: int = 2) -> str:
    """A ``bool`` expression whose division by zero is (or is not) protected by short-circuit."""
    v, risky = draw(risky_texts(depth))
    k = draw(st.sampled_from(INT_LITERALS))
    templates = [
        f"({v} != 0 and {risky} > {k})",  # protected by `and`
        f"({v} == 0 or {risky} > {k})",  # protected by `or`
        f"({v} != 0 < {risky})",  # protected by the comparison chain
        f"({k} < {v} <= {risky})",  # chain: protected when k >= v
        f"({risky} > {k} and {v} != 0)",  # unprotected
        f"({v} == 0 == {risky})",  # chain: unprotected when v == 0
    ]
    return draw(st.sampled_from(templates))


@st.composite
def bool_texts(draw: st.DrawFn, depth: int = 3) -> str:
    """Text of a ``bool``-typed expression (valid in value position)."""
    if depth <= 0 or draw(st.integers(0, 3)) == 0:
        return draw(st.one_of(compare_texts(max(depth - 1, 0)), guarded_texts(max(depth - 1, 0))))
    sub = bool_texts(depth - 1)
    kind = draw(st.sampled_from(["cmp", "guard", "and", "or", "not", "bool", "eq", "if"]))
    if kind == "cmp":
        return draw(compare_texts(depth - 1))
    if kind == "guard":
        return draw(guarded_texts(depth - 1))
    if kind in ("and", "or"):
        return f"({draw(sub)} {kind} {draw(sub)})"
    if kind == "not":
        return f"(not {draw(cond_texts(depth - 1))})"
    if kind == "bool":
        return f"bool({draw(int_texts(depth - 1))})"
    if kind == "eq":
        return f"({draw(sub)} {draw(st.sampled_from(['==', '!=']))} {draw(sub)})"
    return f"({draw(sub)} if {draw(cond_texts(depth - 1))} else {draw(sub)})"


@st.composite
def cond_texts(draw: st.DrawFn, depth: int = 3) -> str:
    """Text valid in condition position (``int`` operands allowed via truthiness)."""
    if depth <= 0 or draw(st.integers(0, 3)) == 0:
        return draw(st.one_of(int_texts(0), compare_texts(0), guarded_texts(0)))
    sub = cond_texts(depth - 1)
    kind = draw(st.sampled_from(["int", "bool", "and", "or", "not"]))
    if kind == "int":
        return draw(int_texts(depth - 1))
    if kind == "bool":
        return draw(bool_texts(depth - 1))
    if kind in ("and", "or"):
        return f"({draw(sub)} {kind} {draw(sub)})"
    return f"(not {draw(sub)})"


@st.composite
def float_texts(draw: st.DrawFn, depth: int = 3) -> str:
    """Text of a numeric expression over ``a: int`` and ``x, y: float``."""
    if depth <= 0 or draw(st.integers(0, 4)) == 0:
        return draw(st.sampled_from(["a", "x", "y", "0.0", "-0.0", "1.5", "-2.0", "3", "-1", "0"]))
    sub = float_texts(depth - 1)
    kind = draw(st.sampled_from(["binop", "binop", "binop", "neg", "abs", "minmax", "if", "conv"]))
    if kind == "binop":
        return f"({draw(sub)} {draw(st.sampled_from(FLOAT_OPS))} {draw(sub)})"
    if kind == "neg":
        return f"-({draw(sub)})"
    if kind == "abs":
        return f"abs({draw(sub)})"
    if kind == "minmax":
        return f"{draw(st.sampled_from(['min', 'max']))}({draw(sub)}, {draw(sub)})"
    if kind == "conv":
        return f"{draw(st.sampled_from(['int', 'float']))}({draw(sub)})"
    left, right = draw(sub), draw(sub)
    return f"({left} if {left} {draw(st.sampled_from(CMP_OPS))} {right} else {right})"


INT_ENVS = st.fixed_dictionaries({v: st.integers(-3, 3) for v in INT_VARS})
FLOAT_VALUES = st.one_of(st.sampled_from([0.0, -0.0, 0.5, -2.0]), st.floats(-100, 100))
FLOAT_ENVS = st.fixed_dictionaries({"a": st.integers(-3, 3), "x": FLOAT_VALUES, "y": FLOAT_VALUES})


def python_outcome(text: str, env: dict[str, PyValue]) -> tuple[str, Any]:
    """Ground truth: Python's evaluation of ``text`` (value, or exception type)."""
    try:
        return ("ok", eval(text, dict(PY_GLOBALS), dict(env)))
    except PY_ERRORS as exc:
        return ("raise", type(exc))


def custodes_outcome(
    text: str, scope: dict[str, TypeInfo], env: dict[str, PyValue], *, as_condition: bool
) -> tuple[str, Any]:
    """Custodes' evaluation of ``parse(text)`` (value, or the wrapped exception type)."""
    expr = parse_expression(text, scope, as_condition=as_condition)
    try:
        return ("ok", evaluate(expr, env))
    except EvaluationError as exc:
        return ("raise", type(exc.__cause__))


def assert_same_outcome(expected: tuple[str, Any], actual: tuple[str, Any]) -> None:
    """Both raise the same exception type, or both return identical values and types."""
    assert expected[0] == actual[0], (expected, actual)
    if expected[0] == "raise":
        assert expected[1] is actual[1]
        return
    assert type(actual[1]) is type(expected[1]), (expected, actual)
    assert repr(actual[1]) == repr(expected[1]), (expected, actual)


@DIFF_SETTINGS
@given(text=int_texts(), env=INT_ENVS)
def test_int_expressions_agree_with_python(text: str, env: dict[str, PyValue]) -> None:
    actual = custodes_outcome(text, INT_SCOPE, env, as_condition=False)
    assert_same_outcome(python_outcome(text, env), actual)


@DIFF_SETTINGS
@given(text=bool_texts(), env=INT_ENVS)
def test_bool_expressions_agree_with_python(text: str, env: dict[str, PyValue]) -> None:
    actual = custodes_outcome(text, INT_SCOPE, env, as_condition=False)
    assert_same_outcome(python_outcome(text, env), actual)


@DIFF_SETTINGS
@given(text=cond_texts(), env=INT_ENVS)
def test_conditions_agree_with_python_truthiness(text: str, env: dict[str, PyValue]) -> None:
    status, value = python_outcome(text, env)
    expected = (status, bool(value)) if status == "ok" else (status, value)
    actual = custodes_outcome(text, INT_SCOPE, env, as_condition=True)
    assert_same_outcome(expected, actual)


@DIFF_SETTINGS
@given(text=float_texts(), env=FLOAT_ENVS)
def test_float_expressions_agree_with_python(text: str, env: dict[str, PyValue]) -> None:
    actual = custodes_outcome(text, FLOAT_SCOPE, env, as_condition=False)
    assert_same_outcome(python_outcome(text, env), actual)


@pytest.mark.parametrize(
    "strategy", [int_texts(), bool_texts(), cond_texts()], ids=["int", "bool", "cond"]
)
def test_differential_generators_exercise_both_outcomes(strategy: st.SearchStrategy[str]) -> None:
    """Guard against a generator that never (or almost always) raises."""
    outcomes: list[str] = []

    @settings(derandomize=True, database=None, max_examples=150, deadline=None)
    @given(text=strategy, env=INT_ENVS)
    def collect(text: str, env: dict[str, PyValue]) -> None:
        outcomes.append(python_outcome(text, env)[0])

    collect()
    raised = outcomes.count("raise") / len(outcomes)
    assert 0.05 <= raised <= 0.6, raised


# ---------------------------------------------------------------------------
# Regressions: quantifier limits are resource limits, not definedness
# ---------------------------------------------------------------------------


def test_evaluation_limit_error_is_an_evaluation_error() -> None:
    assert issubclass(EvaluationLimitError, EvaluationError)


def test_quantifier_range_above_the_limit_raises_a_limit_error() -> None:
    with pytest.raises(EvaluationLimitError, match="MAX_QUANTIFIER_RANGE"):
        evaluate(_const_quantifier("forall", MAX_QUANTIFIER_RANGE + 1), {})


def _range_clause() -> Clause:
    params = [Param(name="n", type=INT)]
    return parse_clause("forall('i', 0, n, i >= 0)", ClauseKind.REQUIRES, params, BOOL)


def test_a_quantifier_range_above_the_limit_is_not_a_violation() -> None:
    """Python would not raise here, so the clause neither holds nor is violated.

    The encoder (ARCHITECTURE.md §3.2) defines the quantifier for every range, so
    returning False would make a satisfiable precondition fail concrete replay.
    """
    clause = _range_clause()
    env = {"n": MAX_QUANTIFIER_RANGE + 1}
    with pytest.raises(EvaluationLimitError):
        clause_holds(clause, env)
    with pytest.raises(EvaluationLimitError):
        all_hold([clause], env)
    with pytest.raises(EvaluationLimitError):
        failing_clauses([clause], env)
    assert clause_holds(clause, {"n": 5}) is True


def test_nested_quantifiers_share_one_evaluation_budget() -> None:
    """Three nested ranges of 1000 (1e9 body evaluations) stop at the budget instead of hanging."""
    expr = parse_expression(
        "forall('i', 0, 1000, forall('j', 0, 1000, forall('k', 0, 1000, i + j + k >= 0)))", {}
    )
    start = time.process_time()
    with pytest.raises(EvaluationLimitError, match="budget"):
        evaluate(expr, {})
    assert time.process_time() - start < 20.0


def test_nested_budget_is_checked_before_iterating_an_inner_range() -> None:
    expr = parse_expression(
        f"exists('i', 0, 2, forall('j', 0, {MAX_QUANTIFIER_RANGE}, j >= 0))", {}
    )
    start = time.process_time()
    with pytest.raises(EvaluationLimitError, match="budget"):
        evaluate(expr, {})
    assert time.process_time() - start < 1.0


def test_sibling_quantifiers_have_separate_budgets() -> None:
    expr = parse_expression("forall('i', 0, 600000, i >= 0) and forall('j', 0, 600000, j >= 0)", {})
    assert evaluate(expr, {}) is True


def test_small_nested_quantifiers_evaluate_normally() -> None:
    expr = parse_expression(
        "forall('i', 0, 30, forall('j', i, 30, exists('k', 0, j + 1, k == j - i)))", {}
    )
    assert evaluate(expr, {}) is True
