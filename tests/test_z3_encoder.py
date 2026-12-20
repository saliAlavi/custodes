"""Tests for :mod:`custodes.ir.z3_encoder`.

* Every row of the expression table in ``docs/ARCHITECTURE.md`` §3.2 is checked
  against Python itself: the expression text is parsed once with
  :func:`custodes.ir.parser.parse_expression`, encoded over symbols, concrete Z3
  values are substituted for the symbols, and the resulting value *and*
  definedness are compared with what Python computes (or raises) for the same
  text on the same inputs.
* Identities that must hold for *all* inputs are proved with Z3.
* The SSA translator (§3.4 / §4.2) is checked on hand-written functions, on every
  unsupported construct, and differentially against real Python functions that
  are defined in this module and actually called.

Floats are restricted to dyadic values (exactly representable), so Python's
rounding never shows up (ADR 0004).
"""

from __future__ import annotations

import ast
import copy
import functools
import inspect
import itertools
import math
import sys
import textwrap
from collections.abc import Callable, Mapping, Sequence
from types import CodeType
from typing import Any

import pytest
import z3
from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st

from custodes.config import AuditConfig
from custodes.errors import (
    EvaluationError,
    SignatureMismatchError,
    SpecParseError,
    UnsupportedExpressionError,
)
from custodes.ir.evaluator import evaluate
from custodes.ir.module_scope import ModuleScope
from custodes.ir.parser import (
    build_spec,
    params_from_arguments,
    parse_annotation,
    parse_expression,
)
from custodes.ir.schema import (
    BOOL,
    INT,
    REAL,
    STR,
    Clause,
    ClauseKind,
    ClauseLanguage,
    Const,
    Expr,
    Implementation,
    Param,
    Quantifier,
    SpecIR,
    SpecMeta,
    TypeInfo,
    TypeKind,
    direct_children,
    free_names,
    iter_subexpressions,
    seq_of,
)
from custodes.ir.z3_encoder import (
    FLOAT_OVERFLOW,
    MAX_BOUNDED_INSTANCES,
    Encoded,
    SpecEncoding,
    TranslationResult,
    encode_expr,
    encode_spec,
    make_symbol,
    make_symbols,
    sort_of,
    translate_function,
    translate_implementation,
)
from custodes.reporting.models import SolverStatus
from custodes.solver import check, py_value, string_val

CONFIG = AuditConfig(timeout_ms=20_000)

# ---------------------------------------------------------------------------
# Helpers: solver verdicts and concrete values
# ---------------------------------------------------------------------------


def is_valid(formula: z3.BoolRef) -> bool:
    """True iff ``formula`` holds for every assignment (decided, never UNKNOWN)."""
    outcome = check([z3.Not(formula)], CONFIG)
    assert outcome.status is not SolverStatus.UNKNOWN, f"solver gave up on {formula}"
    return outcome.status is SolverStatus.UNSAT


def is_satisfiable(formula: z3.BoolRef) -> bool:
    """True iff some assignment satisfies ``formula`` (decided, never UNKNOWN)."""
    outcome = check([formula], CONFIG)
    assert outcome.status is not SolverStatus.UNKNOWN, f"solver gave up on {formula}"
    return outcome.status is SolverStatus.SAT


def prove(formula: z3.BoolRef) -> None:
    """Assert that ``formula`` is valid, showing a counterexample otherwise."""
    outcome = check([z3.Not(formula)], CONFIG)
    assert outcome.status is SolverStatus.UNSAT, f"not valid: {formula}\nmodel: {outcome.model}"


QUANTIFIER_RADIUS = 16
"""Every quantifier range in the concrete grids below lies inside ``[-16, 16]``."""


def _concrete_range(quantifier: z3.QuantifierRef) -> range | None:
    """The concrete range ``lo <= k < hi`` from the guard of a closed bounded quantifier."""
    body = quantifier.body()
    if not (z3.is_app(body) and body.num_args() == 2):
        return None
    guard = body.arg(0)
    if not (z3.is_and(guard) and guard.num_args() == 2):
        return None
    lo = z3.simplify(guard.arg(0).arg(0))
    hi = z3.simplify(guard.arg(1).arg(1))
    if z3.is_int_value(lo) and z3.is_int_value(hi):
        return range(lo.as_long(), hi.as_long())
    return None


def _outermost_quantifiers(term: z3.ExprRef) -> list[z3.QuantifierRef]:
    found: dict[int, z3.QuantifierRef] = {}
    seen: set[int] = set()
    stack = [term]
    while stack:
        current = stack.pop()
        if current.get_id() in seen:
            continue
        seen.add(current.get_id())
        if z3.is_quantifier(current):
            found[current.get_id()] = current
        elif z3.is_app(current):
            stack.extend(current.children())
    return list(found.values())


def expand_quantifiers(term: z3.ExprRef) -> z3.ExprRef:
    """Replace each quantifier of a closed formula by the conjunction/disjunction of its instances.

    The encoder puts the range guard inside the body (``Implies(lo <= k < hi, …)``
    for ``forall``, ``And(lo <= k < hi, …)`` for ``exists``), so instantiating over
    the concrete range (or any superset, ``[-16, 16]`` as a fallback) is exact.
    This decides closed formulas without Z3's quantifier heuristics, which are
    erratic for sequence terms (a query that takes 5 ms in one process can time
    out in another).
    """
    if z3.is_quantifier(term):
        assert term.num_vars() == 1
        values = _concrete_range(term)
        if values is None:
            values = range(-QUANTIFIER_RADIUS, QUANTIFIER_RADIUS + 1)
        instances = [
            expand_quantifiers(z3.substitute_vars(term.body(), z3.IntVal(v))) for v in values
        ]
        if term.is_forall():
            return z3.And(*instances) if instances else z3.BoolVal(True)
        return z3.Or(*instances) if instances else z3.BoolVal(False)
    outermost = _outermost_quantifiers(term)
    if not outermost:
        return term
    return z3.substitute(term, *[(q, expand_quantifiers(q)) for q in outermost])


def decide(formula: z3.BoolRef) -> bool:
    """Truth value of a closed formula (after substitution of concrete values)."""
    simplified = z3.simplify(formula)
    if z3.is_true(simplified):
        return True
    if z3.is_false(simplified):
        return False
    expanded = z3.simplify(expand_quantifiers(formula))
    if z3.is_true(expanded):
        return True
    if z3.is_false(expanded):
        return False
    if is_valid(formula):
        return True
    assert not is_satisfiable(formula), f"{formula} is not closed"
    return False


def concrete(term: z3.ExprRef) -> Any:
    """Python value of a closed Z3 term (simplification first, solver as fallback)."""
    simplified = z3.simplify(term)
    if z3.is_bool(simplified):
        # Decide the original term: Z3's simplified form of quantified sequence
        # formulas (seq.nth_i / seq.nth_u) is much harder for the solver.
        return decide(term)
    try:
        return py_value(simplified)
    except ValueError:
        out = z3.Const("concrete!out", simplified.sort())
        outcome = check([out == simplified], CONFIG)
        assert outcome.status is SolverStatus.SAT
        assert outcome.model is not None
        value = outcome.model.eval(out, model_completion=True)
        assert check([out == simplified, out != value], CONFIG).status is SolverStatus.UNSAT
        return py_value(value)


def z3_literal(value: Any, t: TypeInfo) -> z3.ExprRef:
    """A Z3 literal of the sort of ``t`` equal to the Python ``value``."""
    if t.kind is TypeKind.INT:
        return z3.IntVal(value)
    if t.kind is TypeKind.REAL:
        return z3.RealVal(repr(float(value)))
    if t.kind is TypeKind.BOOL:
        return z3.BoolVal(value)
    if t.kind is TypeKind.STR:
        return string_val(value)
    assert t.elem is not None
    if not value:
        return z3.Empty(sort_of(t))
    units = [z3.Unit(z3_literal(item, t.elem)) for item in value]
    return units[0] if len(units) == 1 else z3.Concat(*units)


def assert_same(got: Any, expected: Any, t: TypeInfo, context: str) -> None:
    """Compare a Z3-derived value with Python's value for an expression of type ``t``."""
    if t.kind is TypeKind.REAL:
        assert isinstance(got, (int, float)), context
        assert math.isclose(got, expected, rel_tol=1e-12, abs_tol=1e-12), (
            f"{context}: z3={got!r} python={expected!r}"
        )
    elif t.kind is TypeKind.BOOL:
        assert got is bool(expected), f"{context}: z3={got!r} python={expected!r}"
    elif t.kind is TypeKind.SEQ and t.elem is not None and t.elem.kind is TypeKind.REAL:
        assert len(got) == len(expected), context
        for g, e in zip(got, expected, strict=True):
            assert math.isclose(g, e, rel_tol=1e-12, abs_tol=1e-12), context
    else:
        if t.kind is TypeKind.INT:
            assert type(expected) is int, f"{context}: Python value {expected!r} is not an int"
        assert got == expected, f"{context}: z3={got!r} python={expected!r}"


# ---------------------------------------------------------------------------
# Helpers: Python reference semantics for spec expression text
# ---------------------------------------------------------------------------


def _call(name: str, *args: ast.expr) -> ast.Call:
    return ast.Call(func=ast.Name(id=name, ctx=ast.Load()), args=list(args), keywords=[])


class _SpecHelpersToPython(ast.NodeTransformer):
    """Rewrite ``implies``/``forall``/``exists`` into plain Python with the same evaluation order.

    ``implies(a, b)`` becomes ``not a or bool(b)`` (short-circuit) and
    ``forall("i", lo, hi, body)`` becomes ``all([bool(body) for i in range(lo, hi)])``
    (a list, so every index is evaluated, exactly as the definedness formula says).
    """

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        if not isinstance(node.func, ast.Name):
            return node
        if node.func.id == "implies":
            left, right = node.args
            return ast.BoolOp(
                op=ast.Or(), values=[ast.UnaryOp(op=ast.Not(), operand=left), _call("bool", right)]
            )
        if node.func.id in ("forall", "exists"):
            var, lo, hi, body = node.args
            assert isinstance(var, ast.Constant)
            assert isinstance(var.value, str)
            generator = ast.comprehension(
                target=ast.Name(id=var.value, ctx=ast.Store()),
                iter=_call("range", lo, hi),
                ifs=[],
                is_async=0,
            )
            items = ast.ListComp(elt=_call("bool", body), generators=[generator])
            return _call("all" if node.func.id == "forall" else "any", items)
        return node


_PYTHON_HELPERS: dict[str, Any] = {
    "iff": lambda a, b: bool(a) == bool(b),
    "xor": lambda a, b: bool(a) != bool(b),
}


def compile_python(text: str) -> CodeType:
    """Compile spec expression text to Python bytecode with Python semantics."""
    tree = _SpecHelpersToPython().visit(ast.parse(text.strip(), mode="eval"))
    return compile(ast.fix_missing_locations(tree), "<spec>", "eval")


def run_python(code: CodeType, values: Mapping[str, Any]) -> tuple[bool, Any]:
    """Evaluate compiled spec text; ``(False, None)`` when Python raises."""
    try:
        return True, eval(code, {**_PYTHON_HELPERS, **values})
    except (ZeroDivisionError, IndexError):
        return False, None


def assert_agrees_with_python(
    text: str,
    scope: Mapping[str, TypeInfo],
    grid: Mapping[str, Sequence[Any]],
    *,
    as_condition: bool = False,
) -> int:
    """Check value and definedness of ``text`` against Python on the product grid.

    Returns the number of inputs on which Python raised (so callers can make sure
    the partial cases were actually exercised).
    """
    expr = parse_expression(text, scope, as_condition=as_condition)
    names = sorted(free_names(expr))
    symbols = {name: make_symbol(name, scope[name]) for name in names}
    encoded = encode_expr(expr, symbols)
    code = compile_python(text)
    undefined = 0
    for combo in itertools.product(*(grid[name] for name in names)):
        values = dict(zip(names, combo, strict=True))
        pairs = [(symbols[n], z3_literal(values[n], scope[n])) for n in names]
        defined = decide(z3.substitute(encoded.defined, *pairs) if pairs else encoded.defined)
        ok, expected = run_python(code, values)
        context = f"{text!r} at {values}"
        assert defined == ok, f"definedness of {context}: z3={defined}, python raises={not ok}"
        if not ok:
            undefined += 1
            continue
        got = concrete(z3.substitute(encoded.value, *pairs) if pairs else encoded.value)
        assert_same(got, expected, expr.type, context)
    return undefined


# ---------------------------------------------------------------------------
# Grids and expression tables (one entry per row of ARCHITECTURE.md §3.2)
# ---------------------------------------------------------------------------

INTS = [-7, -2, -1, 0, 1, 3]
FLOATS = [-3.75, -0.5, 0.0, 0.5, 2.5]
BOOLS = [False, True]
STRINGS = ["", "a", "ab", "a\\b", "\\", "é", "\\u{41}"]
INT_LISTS: list[list[int]] = [[], [3], [1, -2], [0, 5, 5]]
INDICES = [-4, -1, 0, 1, 2]

INT_SCOPE = {"a": INT, "b": INT}
INT_GRID = {"a": INTS, "b": INTS}

INT_VALUE_EXPRESSIONS = [
    pytest.param("7", id="const-int"),
    pytest.param("a", id="name"),
    pytest.param("-a", id="neg"),
    pytest.param("a + b", id="add"),
    pytest.param("a - b", id="sub"),
    pytest.param("a * b", id="mul"),
    pytest.param("a ** 3", id="pow-literal"),
    pytest.param("a / b", id="div"),
    pytest.param("a // b", id="floordiv-int"),
    pytest.param("a % b", id="mod-int"),
    pytest.param("(a + 1) // (b - 1) - a % (b + 2)", id="nested-partial"),
    pytest.param("abs(a - b)", id="abs"),
    pytest.param("min(a, b)", id="min"),
    pytest.param("max(a, b)", id="max"),
    pytest.param("min(a, b, -a)", id="min-3"),
    pytest.param("max(b, a, 0)", id="max-3"),
    pytest.param("a // b if b != 0 else 0", id="ifexp-guard"),
    pytest.param("a if a > b else b", id="ifexp"),
    pytest.param("(a // b) if b > 0 else (a % b if b < 0 else -1)", id="ifexp-nested"),
    pytest.param("float(a)", id="float-of-int"),
    pytest.param("int(a / 2)", id="int-of-float"),
    pytest.param("a + 0.5", id="mixed-add"),
    pytest.param("a * 1.5 - b", id="mixed-mul"),
    pytest.param("a // 2.0", id="floordiv-mixed"),
    pytest.param("a % 2.5", id="mod-mixed"),
    pytest.param("max(a, 0.5)", id="max-mixed"),
    pytest.param("a if a > 0 else 0.5", id="ifexp-mixed"),
    pytest.param("b / a * 2", id="div-chain"),
]

INT_CONDITIONS = [
    pytest.param("True", id="const-bool"),
    pytest.param("a < b", id="lt"),
    pytest.param("a <= b", id="le"),
    pytest.param("a > b", id="gt"),
    pytest.param("a >= b", id="ge"),
    pytest.param("a == b", id="eq"),
    pytest.param("a != b", id="ne"),
    pytest.param("a < b <= 3", id="chain"),
    pytest.param("0 < b <= a // b", id="chain-short-circuit"),
    pytest.param("a // b < 0 < b", id="chain-partial-first"),
    pytest.param("a < 2.5", id="compare-mixed"),
    pytest.param("not (a > b)", id="not"),
    pytest.param("not a", id="not-truthiness"),
    pytest.param("a and b", id="and-truthiness"),
    pytest.param("b != 0 and a // b > 0", id="and-guard"),
    pytest.param("b == 0 or a % b == 0", id="or-guard"),
    pytest.param("a // b > 0 and b != 0", id="and-wrong-order"),
    pytest.param("a > 0 and b > 0 and a // b > 0", id="and-3"),
    pytest.param("a < 0 or b < 0 or a % b == 1", id="or-3"),
    pytest.param("implies(b != 0, a // b >= -7)", id="implies-guard"),
    pytest.param("implies(a > 0, b)", id="implies-truthiness"),
    pytest.param("implies(a // b > 0, b > 0)", id="implies-partial-antecedent"),
    pytest.param("iff(a > 0, b > 0)", id="iff"),
    pytest.param("iff(b != 0, a // b > 0)", id="iff-eager"),
    pytest.param("xor(a > 0, b > 0)", id="xor"),
    pytest.param("xor(b == 0, a % b == 0)", id="xor-eager"),
    pytest.param("a // b * b + a % b == a", id="division-identity"),
    pytest.param("a / b == a // b", id="div-vs-floordiv"),
    pytest.param("forall('i', a, b, i * i >= i)", id="forall-int-range"),
    pytest.param("exists('i', a, b, i * 2 == b)", id="exists-int-range"),
    pytest.param("forall('i', 0, a, b // i > 0)", id="forall-body-partial"),
    pytest.param("exists('i', a, 3, i == b // a)", id="exists-body-partial"),
    pytest.param("forall('i', 0, b, exists('j', 0, a, i < j))", id="nested-quantifiers"),
]

FLOAT_SCOPE = {"x": REAL, "y": REAL}
FLOAT_GRID = {"x": FLOATS, "y": FLOATS}
FLOAT_EXPRESSIONS = [
    pytest.param("2.5", id="const-float"),
    pytest.param("-x", id="neg"),
    pytest.param("x + y", id="add"),
    pytest.param("x - y", id="sub"),
    pytest.param("x * y", id="mul"),
    pytest.param("x / y", id="div"),
    pytest.param("x // y", id="floordiv-real"),
    pytest.param("x % y", id="mod-real"),
    pytest.param("abs(x)", id="abs"),
    pytest.param("int(x)", id="int-truncation"),
    pytest.param("int(x * 3)", id="int-truncation-2"),
    pytest.param("min(x, y)", id="min"),
    pytest.param("max(x, y, 0.25)", id="max"),
    pytest.param("x ** 2", id="pow"),
    pytest.param("x if x > y else y", id="ifexp"),
    pytest.param("x // y * y + x % y", id="division-identity"),
]
FLOAT_CONDITIONS = [
    pytest.param("x < y", id="lt"),
    pytest.param("x == y", id="eq"),
    pytest.param("x <= y < 1", id="chain"),
    pytest.param("x", id="truthiness"),
    pytest.param("y != 0 and x / y > 1", id="and-guard"),
]

BOOL_SCOPE = {"p": BOOL, "q": BOOL}
BOOL_GRID = {"p": BOOLS, "q": BOOLS}
BOOL_CONDITIONS = [
    pytest.param("p and q", id="and"),
    pytest.param("p or q", id="or"),
    pytest.param("not p", id="not"),
    pytest.param("p == q", id="eq"),
    pytest.param("p != q", id="ne"),
    pytest.param("implies(p, q)", id="implies"),
    pytest.param("iff(p, q)", id="iff"),
    pytest.param("xor(p, q)", id="xor"),
    pytest.param("p if q else not p", id="ifexp"),
    pytest.param("False", id="const-false"),
]

STR_SCOPE = {"s": STR, "t": STR}
STR_GRID = {"s": STRINGS, "t": STRINGS}
STR_EXPRESSIONS = [
    pytest.param("'a\\\\b'", id="const-str-backslash"),
    pytest.param("'\\\\u{41}'", id="const-str-z3-escape-text"),
    pytest.param("'é'", id="const-str-non-ascii"),
    pytest.param("s + t", id="concat"),
    pytest.param("len(s)", id="len"),
    pytest.param("s[0]", id="index"),
    pytest.param("s[-1]", id="index-negative"),
    pytest.param("t[1]", id="index-1"),
    pytest.param("(s + t)[-2]", id="index-concat"),
    pytest.param("s if len(s) > len(t) else t", id="ifexp"),
]
STR_CONDITIONS = [
    pytest.param("s == t", id="eq"),
    pytest.param("s != t", id="ne"),
    pytest.param("s < t", id="lt"),
    pytest.param("s <= t", id="le"),
    pytest.param("s in t", id="in"),
    pytest.param("s not in t", id="notin"),
    pytest.param("'\\\\' in s", id="in-backslash"),
    pytest.param("s[0] == '\\\\'", id="index-backslash"),
    pytest.param("s", id="truthiness"),
    pytest.param("s + t == t + s", id="concat-commutes"),
    pytest.param("len(s + t) == len(s) + len(t)", id="len-concat"),
    pytest.param("forall('i', 0, len(s), s[i] != 'z')", id="forall-chars"),
    pytest.param("exists('i', 0, len(s), s[i] == '\\\\')", id="exists-backslash"),
    pytest.param("forall('i', 0, len(t), t[i] in s)", id="forall-in"),
]

LIST_SCOPE = {"xs": seq_of(INT), "ys": seq_of(INT), "i": INT}
LIST_GRID = {"xs": INT_LISTS, "ys": INT_LISTS, "i": INDICES}
LIST_EXPRESSIONS = [
    pytest.param("xs + ys", id="concat"),
    pytest.param("len(xs)", id="len"),
    pytest.param("xs[i]", id="index"),
    pytest.param("xs[0] + xs[-1]", id="index-ends"),
    pytest.param("(xs + ys)[i]", id="index-concat"),
    pytest.param("xs[i] if 0 <= i < len(xs) else -1", id="ifexp-guard"),
    pytest.param("max(len(xs), i, xs[0])", id="max-partial-last"),
]
LIST_CONDITIONS = [
    pytest.param("xs == ys", id="eq"),
    pytest.param("xs != ys", id="ne"),
    pytest.param("i in xs", id="in"),
    pytest.param("i not in xs", id="notin"),
    pytest.param("xs", id="truthiness"),
    pytest.param("0 <= i < len(xs) and xs[i] > 0", id="and-guard"),
    pytest.param("len(xs + ys) == len(xs) + len(ys)", id="len-concat"),
    pytest.param("forall('k', 0, len(xs), xs[k] >= i)", id="forall"),
    pytest.param("exists('k', 0, len(xs), xs[k] == i)", id="exists"),
    pytest.param("forall('k', 0, i, xs[k] > 0)", id="forall-out-of-range"),
    pytest.param("forall('k', i, len(xs), xs[k] != 0)", id="forall-negative-indices"),
    pytest.param("exists('k', 0, len(xs), exists('m', 0, len(ys), xs[k] == ys[m]))", id="nested"),
    pytest.param("forall('k', 0, len(xs) - 1, xs[k] <= xs[k + 1])", id="sorted"),
]

OTHER_LIST_SCOPE = {"fs": seq_of(REAL), "x": REAL, "ss": seq_of(STR), "s": STR, "bs": seq_of(BOOL)}
OTHER_LIST_GRID: dict[str, Sequence[Any]] = {
    "fs": [[], [0.5], [2.5, -0.5]],
    "x": [0.5, -1.0],
    "ss": [[], ["a"], ["\\", "é"]],
    "s": ["a", "\\"],
    "bs": [[], [True], [False, True]],
}
OTHER_LIST_EXPRESSIONS = [
    pytest.param("fs[0] + x", id="float-list-index"),
    pytest.param("fs + fs", id="float-list-concat"),
    pytest.param("ss[-1] + s", id="str-list-index"),
    pytest.param("len(ss)", id="str-list-len"),
    pytest.param("bs[0]", id="bool-list-index"),
]
OTHER_LIST_CONDITIONS = [
    pytest.param("x in fs", id="float-list-in"),
    pytest.param("s in ss", id="str-list-in"),
    pytest.param("s not in ss", id="str-list-notin"),
    pytest.param("True in bs", id="bool-list-in"),
    pytest.param("forall('k', 0, len(ss), len(ss[k]) == 1)", id="str-list-forall"),
]


@pytest.mark.parametrize("text", INT_VALUE_EXPRESSIONS)
def test_int_expression_value_and_definedness_agree_with_python(text: str) -> None:
    assert_agrees_with_python(text, INT_SCOPE, INT_GRID)


@pytest.mark.parametrize("text", INT_CONDITIONS)
def test_int_condition_value_and_definedness_agree_with_python(text: str) -> None:
    assert_agrees_with_python(text, INT_SCOPE, INT_GRID, as_condition=True)


@pytest.mark.parametrize("text", FLOAT_EXPRESSIONS)
def test_float_expression_value_and_definedness_agree_with_python(text: str) -> None:
    assert_agrees_with_python(text, FLOAT_SCOPE, FLOAT_GRID)


@pytest.mark.parametrize("text", FLOAT_CONDITIONS)
def test_float_condition_value_and_definedness_agree_with_python(text: str) -> None:
    assert_agrees_with_python(text, FLOAT_SCOPE, FLOAT_GRID, as_condition=True)


@pytest.mark.parametrize("text", BOOL_CONDITIONS)
def test_bool_condition_value_agrees_with_python(text: str) -> None:
    assert_agrees_with_python(text, BOOL_SCOPE, BOOL_GRID, as_condition=True)


@pytest.mark.parametrize("text", STR_EXPRESSIONS)
def test_str_expression_value_and_definedness_agree_with_python(text: str) -> None:
    assert_agrees_with_python(text, STR_SCOPE, STR_GRID)


@pytest.mark.parametrize("text", STR_CONDITIONS)
def test_str_condition_value_and_definedness_agree_with_python(text: str) -> None:
    assert_agrees_with_python(text, STR_SCOPE, STR_GRID, as_condition=True)


@pytest.mark.parametrize("text", LIST_EXPRESSIONS)
def test_list_expression_value_and_definedness_agree_with_python(text: str) -> None:
    assert_agrees_with_python(text, LIST_SCOPE, LIST_GRID)


@pytest.mark.parametrize("text", LIST_CONDITIONS)
def test_list_condition_value_and_definedness_agree_with_python(text: str) -> None:
    assert_agrees_with_python(text, LIST_SCOPE, LIST_GRID, as_condition=True)


@pytest.mark.parametrize("text", OTHER_LIST_EXPRESSIONS)
def test_float_str_bool_list_expressions_agree_with_python(text: str) -> None:
    assert_agrees_with_python(text, OTHER_LIST_SCOPE, OTHER_LIST_GRID)


@pytest.mark.parametrize("text", OTHER_LIST_CONDITIONS)
def test_float_str_bool_list_conditions_agree_with_python(text: str) -> None:
    assert_agrees_with_python(text, OTHER_LIST_SCOPE, OTHER_LIST_GRID, as_condition=True)


@pytest.mark.parametrize(
    "text",
    [
        "a / b",
        "a // b",
        "a % b",
        "a // b < 0 < b",
        "a // b > 0 and b != 0",
        "iff(b != 0, a // b > 0)",
    ],
)
def test_grid_exercises_the_partial_cases(text: str) -> None:
    """The grids contain inputs on which Python raises, so definedness is really compared."""
    assert assert_agrees_with_python(text, INT_SCOPE, INT_GRID, as_condition=True) > 0


def test_short_circuit_guards_are_never_evaluated_by_python_either() -> None:
    """Sanity check of the Python reference: guards protect the partial operand."""
    code = compile_python("b != 0 and a // b > 0")
    assert run_python(code, {"a": 1, "b": 0}) == (True, False)
    code = compile_python("implies(b != 0, a // b > 0)")
    assert run_python(code, {"a": 1, "b": 0}) == (True, True)


# ---------------------------------------------------------------------------
# Universal identities (proved for all inputs)
# ---------------------------------------------------------------------------


def _encode(text: str, scope: Mapping[str, TypeInfo], *, as_condition: bool = False) -> Encoded:
    expr = parse_expression(text, scope, as_condition=as_condition)
    return encode_expr(expr, {name: make_symbol(name, t) for name, t in scope.items()})


def test_int_floordiv_and_mod_satisfy_the_python_division_identity() -> None:
    a, b = z3.Ints("a b")
    q = _encode("a // b", INT_SCOPE).value
    r = _encode("a % b", INT_SCOPE).value
    nonzero = b != 0
    prove(z3.Implies(nonzero, b * q + r == a))
    # the remainder takes the sign of the divisor and is smaller in magnitude
    prove(z3.Implies(nonzero, z3.Or(r == 0, (r > 0) == (b > 0))))
    prove(z3.Implies(nonzero, z3.If(r >= 0, r, -r) < z3.If(b >= 0, b, -b)))


def test_int_floordiv_is_the_floor_of_true_division() -> None:
    a, b = z3.Ints("a b")
    q = _encode("a // b", INT_SCOPE).value
    exact = z3.ToReal(a) / z3.ToReal(b)
    prove(z3.Implies(b != 0, z3.And(z3.ToReal(q) <= exact, exact < z3.ToReal(q) + 1)))


def test_real_floordiv_and_mod_follow_python_floor_semantics() -> None:
    x, y = z3.Reals("x y")
    q = _encode("x // y", FLOAT_SCOPE).value
    r = _encode("x % y", FLOAT_SCOPE).value
    nonzero = y != 0
    prove(z3.Implies(nonzero, z3.IsInt(q)))
    prove(z3.Implies(nonzero, z3.And(q <= x / y, x / y < q + 1)))
    prove(z3.Implies(nonzero, y * q + r == x))
    prove(z3.Implies(nonzero, z3.Or(r == 0, (r > 0) == (y > 0))))


def test_int_of_float_truncates_toward_zero() -> None:
    x = z3.Real("x")
    n = z3.ToReal(_encode("int(x)", FLOAT_SCOPE).value)
    prove(z3.If(x >= 0, z3.And(n <= x, x < n + 1), z3.And(x <= n, n < x + 1)))


def test_min_and_max_are_bounds_attained_by_an_argument() -> None:
    a, b = z3.Ints("a b")
    lo = _encode("min(a, b, 0)", INT_SCOPE).value
    hi = _encode("max(a, b, 0)", INT_SCOPE).value
    prove(z3.And(lo <= a, lo <= b, lo <= 0, z3.Or(lo == a, lo == b, lo == 0)))
    prove(z3.And(hi >= a, hi >= b, hi >= 0, z3.Or(hi == a, hi == b, hi == 0)))


def test_mixed_arithmetic_promotes_the_int_side_to_real() -> None:
    enc = _encode("a + 0.5", INT_SCOPE)
    assert enc.value.sort() == z3.RealSort()
    a = z3.Int("a")
    prove(enc.value == z3.ToReal(a) + z3.RealVal("1/2"))
    assert _encode("a / b", INT_SCOPE).value.sort() == z3.RealSort()
    assert _encode("min(a, 0.5)", INT_SCOPE).value.sort() == z3.RealSort()
    assert _encode("a if a > 0 else 0.5", INT_SCOPE).value.sort() == z3.RealSort()


# ---------------------------------------------------------------------------
# Definedness
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["a / b", "a // b", "a % b"])
def test_int_division_is_defined_exactly_when_the_divisor_is_nonzero(text: str) -> None:
    b = z3.Int("b")
    prove(_encode(text, INT_SCOPE).defined == (b != 0))


@pytest.mark.parametrize("text", ["x / y", "x // y", "x % y"])
def test_real_division_is_defined_exactly_when_the_divisor_is_nonzero(text: str) -> None:
    y = z3.Real("y")
    prove(_encode(text, FLOAT_SCOPE).defined == (y != 0))


@pytest.mark.parametrize(
    ("text", "scope", "container"),
    [
        ("xs[i]", {"xs": seq_of(INT), "i": INT}, "xs"),
        ("s[i]", {"s": STR, "i": INT}, "s"),
    ],
)
def test_subscript_is_defined_exactly_for_indices_in_range(
    text: str, scope: dict[str, TypeInfo], container: str
) -> None:
    enc = _encode(text, scope)
    n = z3.Length(make_symbol(container, scope[container]))
    i = z3.Int("i")
    prove(enc.defined == z3.And(-n <= i, i < n))


def test_str_subscript_yields_a_one_character_string_not_a_char() -> None:
    enc = _encode("s[i]", {"s": STR, "i": INT})
    assert enc.value.sort() == z3.StringSort()
    s, i = z3.String("s"), z3.Int("i")
    prove(z3.Implies(enc.defined, z3.Length(enc.value) == 1))
    prove(z3.Implies(z3.And(i >= 0, i < z3.Length(s)), enc.value == z3.SubString(s, i, 1)))


@pytest.mark.parametrize(
    ("text", "scope"),
    [
        ("b != 0 and a // b > 0", INT_SCOPE),
        ("b == 0 or a % b == 0", INT_SCOPE),
        ("implies(b != 0, a // b > 0)", INT_SCOPE),
        ("a // b if b != 0 else 0", INT_SCOPE),
        ("0 < b < a // b", INT_SCOPE),
        ("0 <= i < len(xs) and xs[i] > 0", {"xs": seq_of(INT), "i": INT}),
        ("len(s) > 0 and s[-1] == 'x'", {"s": STR}),
        ("forall('k', 0, len(xs), xs[k] >= 0)", {"xs": seq_of(INT)}),
        ("implies(len(xs) > 0, xs[0] == max(xs[0], xs[-1]))", {"xs": seq_of(INT)}),
    ],
)
def test_short_circuit_guards_make_the_expression_total(
    text: str, scope: dict[str, TypeInfo]
) -> None:
    prove(_encode(text, scope).defined)


@pytest.mark.parametrize(
    ("text", "scope"),
    [
        ("a // b > 0 and b != 0", INT_SCOPE),
        ("iff(b != 0, a // b > 0)", INT_SCOPE),
        ("xor(b != 0, a // b > 0)", INT_SCOPE),
        ("a // b < 0 < b", INT_SCOPE),
        ("forall('k', 0, n, xs[k] >= 0)", {"xs": seq_of(INT), "n": INT}),
        ("min(a, b // a)", INT_SCOPE),
    ],
)
def test_unguarded_or_eager_operations_are_partial(text: str, scope: dict[str, TypeInfo]) -> None:
    enc = _encode(text, scope)
    assert not is_valid(enc.defined)
    assert is_satisfiable(enc.defined)


@pytest.mark.parametrize(
    "text",
    [
        "forall('i', a, b, i * i >= i + a)",
        "exists('i', a, b, i * 2 == b + 1)",
        "forall('i', 0, b, exists('j', a, 3, i < j + a))",
        "exists('i', a, 2, forall('j', i, b, j != a + 1))",
    ],
)
def test_test_helper_quantifier_expansion_agrees_with_the_solver(text: str) -> None:
    """The expansion used by ``decide`` gives Z3's own verdict on closed integer formulas."""
    enc = _encode(text, INT_SCOPE, as_condition=True)
    a, b = z3.Ints("a b")
    for va, vb in itertools.product([-3, 0, 2], repeat=2):
        closed = z3.substitute(enc.value, (a, z3.IntVal(va)), (b, z3.IntVal(vb)))
        expanded = z3.simplify(expand_quantifiers(closed))
        assert z3.is_true(expanded) or z3.is_false(expanded)
        assert z3.is_true(expanded) == is_valid(closed)
        assert z3.is_false(expanded) == (not is_satisfiable(closed))


def test_quantifier_over_too_long_a_range_is_never_defined() -> None:
    enc = _encode("forall('k', 0, len(xs) + 1, xs[k] >= 0)", {"xs": seq_of(INT)})
    prove(z3.Not(enc.defined))


def test_compare_chain_requires_later_operands_only_after_earlier_links_hold() -> None:
    enc = _encode("0 < b <= a // b", INT_SCOPE)
    prove(enc.defined)
    b = z3.Int("b")
    enc2 = _encode("b <= 0 < a // b", INT_SCOPE)
    prove(enc2.defined == z3.Or(b > 0, b < 0))


def test_ifexp_requires_only_the_selected_branch_to_be_defined() -> None:
    a, b = z3.Ints("a b")
    enc = _encode("a // b if a > 0 else b // a", INT_SCOPE)
    prove(enc.defined == z3.If(a > 0, b != 0, a != 0))


def test_holds_is_definedness_and_truth() -> None:
    enc = _encode("a // b > 0", INT_SCOPE)
    prove(enc.holds == z3.And(enc.defined, enc.value))
    b = z3.Int("b")
    prove(z3.Implies(b == 0, z3.Not(enc.holds)))
    total = _encode("a > 0", INT_SCOPE)
    prove(total.holds == (z3.Int("a") > 0))


def test_holds_of_a_non_boolean_expression_is_a_type_error() -> None:
    enc = _encode("a + b", INT_SCOPE)
    with pytest.raises(TypeError, match="bool"):
        _ = enc.holds


def test_encoded_is_immutable() -> None:
    enc = _encode("a > 0", INT_SCOPE)
    with pytest.raises(AttributeError):
        enc.value = z3.BoolVal(True)  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Quantifiers
# ---------------------------------------------------------------------------

XS_SCOPE = {"xs": seq_of(INT)}


def test_forall_instantiates_to_every_index_in_range() -> None:
    xs = make_symbol("xs", seq_of(INT))
    enc = _encode("forall('k', 0, len(xs), xs[k] > 0)", XS_SCOPE, as_condition=True)
    prove(z3.Implies(z3.And(enc.holds, z3.Length(xs) > 2), xs[2] > 0))


def test_exists_has_a_witness_in_range() -> None:
    enc = _encode("exists('k', 0, len(xs), xs[k] == 7)", XS_SCOPE, as_condition=True)
    outcome = check([enc.holds], CONFIG)
    assert outcome.status is SolverStatus.SAT
    assert outcome.model is not None
    xs = make_symbol("xs", seq_of(INT))
    witness = outcome.model.eval(z3.Contains(xs, z3.Unit(z3.IntVal(7))), model_completion=True)
    assert z3.is_true(witness)


def test_nested_quantifiers_express_sortedness() -> None:
    xs = make_symbol("xs", seq_of(INT))
    sorted_ = _encode(
        "forall('i', 0, len(xs), forall('j', i, len(xs), xs[i] <= xs[j]))",
        XS_SCOPE,
        as_condition=True,
    )
    prove(sorted_.defined)
    n = z3.Length(xs)
    prove(z3.Implies(z3.And(sorted_.value, n > 1), xs[0] <= xs[n - 1]))


@pytest.mark.parametrize(("kind", "expected"), [("forall", True), ("exists", False)])
def test_quantifiers_over_empty_ranges(kind: str, expected: bool) -> None:
    enc = _encode(f"{kind}('k', 3, 3, xs[k] > 0)", XS_SCOPE, as_condition=True)
    prove(enc.defined)
    prove(enc.value == z3.BoolVal(expected))


def test_quantifier_variable_does_not_capture_a_free_symbol_with_the_same_name() -> None:
    expr = parse_expression("forall('i', 0, 3, i != j)", {"j": INT})
    j_symbol = z3.Int("i")  # the parameter's Z3 symbol happens to be called "i"
    enc = encode_expr(expr, {"j": j_symbol})
    assert decide(z3.substitute(enc.value, (j_symbol, z3.IntVal(5))))
    assert not decide(z3.substitute(enc.value, (j_symbol, z3.IntVal(1))))


@pytest.mark.parametrize("name", ["i!q", "i!q!", "j!q"])
def test_quantifier_variable_never_captures_a_symbol_named_like_the_bound_variable(
    name: str,
) -> None:
    """SMT-LIB parameter names may contain ``!``; Engine 3 shares such symbols with Python specs.

    A Z3 constant with the bound variable's name and sort *is* the bound variable, so
    ``ForAll`` would bind the parameter too and the clause would lose its meaning.
    """
    expr = parse_expression(
        "forall('i', 0, 3, i != k) and forall('i', 0, 2, forall('j', 0, 2, i + j != k))",
        {"k": INT},
    )
    k_symbol = z3.Int(name)
    for bound in (None, 4):
        enc = encode_expr(expr, {"k": k_symbol}, quantifier_bound=bound)
        assert decide(z3.substitute(enc.value, (k_symbol, z3.IntVal(5))))
        for k in (0, 1, 2):
            assert not decide(z3.substitute(enc.value, (k_symbol, z3.IntVal(k))))
    unbounded = encode_expr(expr, {"k": k_symbol})
    assert is_satisfiable(z3.Not(unbounded.value))
    prove(unbounded.value == z3.And(k_symbol != 0, k_symbol != 1, k_symbol != 2))


def test_quantifier_bounds_are_evaluated_before_the_body() -> None:
    enc = _encode("forall('k', a // b, 2, k > a)", INT_SCOPE, as_condition=True)
    b = z3.Int("b")
    prove(z3.Implies(b == 0, z3.Not(enc.defined)))


# ---------------------------------------------------------------------------
# Constants, names, strings and sequences
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["", "a\\b", "\\", "\\u{41}", "é", "日本", "\x00", "tab\tnew\nline", "quote\"'", "\\\\u{5c}"],
)
def test_string_constants_are_stored_verbatim(text: str) -> None:
    enc = encode_expr(Const(type=STR, value=text), {})
    assert z3.simplify(z3.Length(enc.value)).as_long() == len(text)
    assert py_value(z3.simplify(enc.value)) == text
    prove(enc.defined)


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0.1, "1/10"), (-2.5, "-5/2"), (1e-05, "1/100000"), (3.0, "3"), (-0.0, "0")],
)
def test_float_constants_use_their_repr_as_an_exact_rational(value: float, expected: str) -> None:
    enc = encode_expr(Const(type=REAL, value=value), {})
    prove(enc.value == z3.RealVal(expected))


@pytest.mark.parametrize("value", [math.inf, -math.inf, math.nan])
def test_non_finite_float_constants_are_unsupported(value: float) -> None:
    with pytest.raises(UnsupportedExpressionError, match="finite"):
        encode_expr(Const(type=REAL, value=value), {})


def test_big_int_constants_are_exact() -> None:
    enc = encode_expr(Const(type=INT, value=2**100 + 1), {})
    assert z3.simplify(enc.value).as_long() == 2**100 + 1


def test_unknown_name_raises_a_structured_error() -> None:
    expr = parse_expression("a > 0", {"a": INT})
    with pytest.raises(UnsupportedExpressionError, match="`a`"):
        encode_expr(expr, {})


def test_name_with_a_symbol_of_the_wrong_sort_is_rejected() -> None:
    expr = parse_expression("s == 'x'", {"s": STR})
    with pytest.raises(UnsupportedExpressionError, match="sort"):
        encode_expr(expr, {"s": z3.Int("s")})


def test_int_symbol_for_a_float_name_is_promoted() -> None:
    expr = parse_expression("x / 2 > 1", {"x": REAL})
    enc = encode_expr(expr, {"x": z3.Int("n")})
    n = z3.Int("n")
    prove(enc.value == (z3.ToReal(n) / 2 > 1))


def test_list_concatenation_length_and_membership_are_consistent() -> None:
    enc = _encode("i in xs + ys", LIST_SCOPE, as_condition=True)
    xs, ys = make_symbol("xs", seq_of(INT)), make_symbol("ys", seq_of(INT))
    i = z3.Int("i")
    prove(enc.value == z3.Or(z3.Contains(xs, z3.Unit(i)), z3.Contains(ys, z3.Unit(i))))


def test_negative_index_counts_from_the_end() -> None:
    xs = make_symbol("xs", seq_of(INT))
    enc = _encode("xs[-1]", XS_SCOPE)
    prove(z3.Implies(z3.Length(xs) > 0, enc.value == xs[z3.Length(xs) - 1]))


# ---------------------------------------------------------------------------
# Sorts and symbols
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("t", "sort"),
    [
        (INT, z3.IntSort()),
        (REAL, z3.RealSort()),
        (BOOL, z3.BoolSort()),
        (STR, z3.StringSort()),
        (seq_of(INT), z3.SeqSort(z3.IntSort())),
        (seq_of(REAL), z3.SeqSort(z3.RealSort())),
        (seq_of(BOOL), z3.SeqSort(z3.BoolSort())),
        (seq_of(STR), z3.SeqSort(z3.StringSort())),
    ],
)
def test_sort_of_maps_each_type_to_its_z3_sort(t: TypeInfo, sort: z3.SortRef) -> None:
    assert sort_of(t) == sort
    symbol = make_symbol("v", t)
    assert symbol.sort() == sort
    assert str(symbol) == "v"


def test_make_symbols_uses_the_prefix_and_keeps_parameter_order() -> None:
    params = [Param(name="b", type=INT), Param(name="a", type=seq_of(STR))]
    symbols = make_symbols(params, prefix="spec1_")
    assert list(symbols) == ["b", "a"]
    assert str(symbols["b"]) == "spec1_b"
    assert symbols["a"].sort() == z3.SeqSort(z3.StringSort())
    assert {str(s) for s in make_symbols(params).values()} == {"a", "b"}


# ---------------------------------------------------------------------------
# encode_spec
# ---------------------------------------------------------------------------

BALANCE_AMOUNT = [Param(name="balance", type=INT), Param(name="amount", type=INT)]

WITHDRAW = build_spec(
    "withdraw",
    BALANCE_AMOUNT,
    INT,
    requires=["balance >= 0", "amount > 0"],
    ensures=[
        "result >= 0",
        "implies(amount <= balance, result == balance - amount)",
        "implies(amount > balance, result == balance)",
    ],
    meta=SpecMeta(domain_bounds={"balance": (0, 1000)}),
)


def test_encode_spec_creates_inputs_result_and_one_encoding_per_clause() -> None:
    enc = encode_spec(WITHDRAW)
    assert isinstance(enc, SpecEncoding)
    assert enc.spec is WITHDRAW
    assert list(enc.inputs) == ["balance", "amount"]
    assert str(enc.result) == "result"
    assert enc.result.sort() == z3.IntSort()
    assert len(enc.pre) == 2
    assert len(enc.post) == 3


def test_precondition_is_the_conjunction_of_the_clauses() -> None:
    enc = encode_spec(WITHDRAW)
    b, a = enc.inputs["balance"], enc.inputs["amount"]
    prove(enc.precondition() == z3.And(b >= 0, a > 0))
    prove(enc.pre_holds(0) == (b >= 0))
    prove(enc.pre_holds(1) == (a > 0))


def test_postcondition_substitutes_the_given_result() -> None:
    enc = encode_spec(WITHDRAW)
    b, a = enc.inputs["balance"], enc.inputs["amount"]
    correct = z3.If(a <= b, b - a, b)
    prove(z3.Implies(enc.precondition(), enc.postcondition(correct)))
    assert is_satisfiable(z3.And(enc.precondition(), z3.Not(enc.postcondition(b - a))))
    prove(enc.postcondition() == enc.postcondition(enc.result))
    r = enc.fresh_result("r")
    prove(z3.Implies(z3.And(enc.precondition(), enc.postcondition(r)), r == correct))
    prove(enc.post_holds(0, r) == (r >= 0))
    prove(enc.post_holds(0) == (enc.result >= 0))


def test_post_defined_reports_partial_postconditions() -> None:
    spec = build_spec(
        "ratio",
        BALANCE_AMOUNT,
        INT,
        ensures=["result // amount >= 0", "result >= 0"],
    )
    enc = encode_spec(spec)
    a = enc.inputs["amount"]
    r = z3.Int("r")
    prove(enc.post_defined(0, r) == (a != 0))
    prove(enc.post_defined(1, r))
    prove(z3.Implies(a == 0, z3.Not(enc.postcondition(r))))
    prove(z3.Implies(a == 0, z3.Not(enc.post_holds(0, r))))


def test_domain_comes_from_domain_bounds() -> None:
    enc = encode_spec(WITHDRAW)
    b = enc.inputs["balance"]
    prove(enc.domain == z3.And(b >= 0, b <= 1000))
    unbounded = encode_spec(WITHDRAW.model_copy(update={"meta": SpecMeta()}))
    assert z3.is_true(z3.simplify(unbounded.domain))


def test_empty_spec_has_true_conditions() -> None:
    spec = SpecIR(name="f", params=[Param(name="x", type=INT)], return_type=INT)
    enc = encode_spec(spec)
    prove(enc.precondition())
    prove(enc.postcondition())
    prove(enc.postcondition(z3.IntVal(3)))
    prove(enc.domain)


def test_prefix_names_inputs_and_result() -> None:
    enc = encode_spec(WITHDRAW, prefix="a_")
    assert str(enc.inputs["balance"]) == "a_balance"
    assert str(enc.result) == "a_result"


def test_two_specs_can_share_input_symbols() -> None:
    strict = build_spec("w", BALANCE_AMOUNT, INT, ensures=["result == balance - amount"])
    loose = build_spec("w", BALANCE_AMOUNT, INT, ensures=["result <= balance"])
    enc_a = encode_spec(strict, prefix="a_")
    enc_b = encode_spec(loose, prefix="b_", inputs=enc_a.inputs)
    assert enc_b.inputs["balance"].eq(enc_a.inputs["balance"])
    r = enc_a.fresh_result("r")
    a = enc_a.inputs["amount"]
    # strict implies loose when amount >= 0, and the converse fails
    prove(z3.Implies(z3.And(a >= 0, enc_a.postcondition(r)), enc_b.postcondition(r)))
    assert is_satisfiable(z3.And(enc_b.postcondition(r), z3.Not(enc_a.postcondition(r))))


def test_partially_shared_inputs_are_completed_with_prefixed_symbols() -> None:
    shared = {"balance": z3.Int("shared_balance")}
    enc = encode_spec(WITHDRAW, prefix="p_", inputs=shared)
    assert str(enc.inputs["balance"]) == "shared_balance"
    assert str(enc.inputs["amount"]) == "p_amount"


def test_shared_input_of_the_wrong_sort_is_a_signature_mismatch() -> None:
    with pytest.raises(SignatureMismatchError, match="balance"):
        encode_spec(WITHDRAW, inputs={"balance": z3.String("balance")})


def test_postcondition_promotes_an_int_result_for_a_float_spec() -> None:
    spec = build_spec("half", [Param(name="n", type=INT)], REAL, ensures=["result * 2 == n"])
    enc = encode_spec(spec)
    n = enc.inputs["n"]
    assert is_satisfiable(z3.And(n == 4, enc.postcondition(z3.IntVal(2))))
    prove(z3.Implies(n == 4, enc.postcondition(z3.IntVal(2))))


def test_postcondition_rejects_a_result_of_an_unrelated_sort() -> None:
    enc = encode_spec(WITHDRAW)
    with pytest.raises(ValueError, match="sort"):
        enc.postcondition(z3.String("r"))


def test_fresh_result_has_the_return_sort() -> None:
    spec = build_spec("f", [Param(name="x", type=INT)], seq_of(STR))
    enc = encode_spec(spec)
    r = enc.fresh_result("r2")
    assert r.sort() == z3.SeqSort(z3.StringSort())
    assert str(r) == "r2"


def _smt_clause(kind: ClauseKind, source: str) -> Clause:
    return Clause(kind=kind, source=source, language=ClauseLanguage.SMTLIB)


def test_smtlib_clauses_are_parsed_with_parameters_and_result_bound() -> None:
    spec = SpecIR(
        name="withdraw",
        params=BALANCE_AMOUNT,
        return_type=INT,
        preconditions=[
            _smt_clause(ClauseKind.REQUIRES, "(>= balance 0)"),
            _smt_clause(ClauseKind.REQUIRES, "(> amount 0)"),
        ],
        postconditions=[
            _smt_clause(
                ClauseKind.ENSURES,
                "(=> (<= amount balance) (= result (- balance amount)))",
            ),
            _smt_clause(ClauseKind.ENSURES, "(=> (> amount balance) (= result balance))"),
            _smt_clause(ClauseKind.ENSURES, "(>= result 0)"),
        ],
    )
    enc = encode_spec(spec, prefix="s_")
    b, a = enc.inputs["balance"], enc.inputs["amount"]
    assert all(z3.is_true(e.defined) for e in [*enc.pre, *enc.post])
    prove(enc.precondition() == z3.And(b >= 0, a > 0))
    correct = z3.If(a <= b, b - a, b)
    prove(z3.Implies(enc.precondition(), enc.postcondition(correct)))
    prove(enc.post_holds(2, z3.IntVal(-1)) == z3.BoolVal(False))
    # SMT-LIB and Python versions of the same spec are equivalent
    py = encode_spec(WITHDRAW, inputs=enc.inputs)
    r = enc.fresh_result("r")
    prove(z3.Implies(py.precondition(), py.postcondition(r) == enc.postcondition(r)))


def test_smtlib_clause_with_sequences_and_strings() -> None:
    spec = SpecIR(
        name="f",
        params=[Param(name="xs", type=seq_of(INT)), Param(name="s", type=STR)],
        return_type=INT,
        preconditions=[_smt_clause(ClauseKind.REQUIRES, '(and (> (seq.len xs) 0) (= s "a"))')],
        postconditions=[_smt_clause(ClauseKind.ENSURES, "(= result (seq.nth xs 0))")],
    )
    enc = encode_spec(spec)
    xs = enc.inputs["xs"]
    prove(enc.postcondition(xs[0]))


@pytest.mark.parametrize(
    ("literal", "expected"),
    [
        ('"é"', "é"),
        ('"日本"', "日本"),
        ('"a""b"', 'a"b'),  # SMT-LIB's doubled quote
        ('"\\u{e9}"', "é"),  # an escape the clause already has
        ('"tab\there"', "tab\there"),
    ],
)
def test_smtlib_string_literals_mean_their_unicode_characters(literal: str, expected: str) -> None:
    """Z3 reads a raw non-ASCII character in a literal as its UTF-8 *bytes*
    ("é" became the two characters "Ã©"); clauses given directly in the IR (not
    through the SMT-LIB adapter, which escapes them) must mean what they say."""
    spec = SpecIR(
        name="f",
        params=[Param(name="s", type=STR), Param(name="é", type=INT)],
        return_type=INT,
        preconditions=[_smt_clause(ClauseKind.REQUIRES, f"(and (= s {literal}) (= |é| 1))")],
        postconditions=[],
    )
    enc = encode_spec(spec)
    outcome = check([enc.precondition()], CONFIG)
    assert outcome.status is SolverStatus.SAT
    assert outcome.model is not None
    assert py_value(outcome.model.eval(enc.inputs["s"])) == expected
    assert py_value(outcome.model.eval(enc.inputs["é"])) == 1


def test_smtlib_literal_with_a_character_z3_cannot_hold_is_a_parse_error() -> None:
    spec = SpecIR(
        name="f",
        params=[Param(name="s", type=STR)],
        return_type=INT,
        preconditions=[_smt_clause(ClauseKind.REQUIRES, '(= s "\U0010ffff")')],
        postconditions=[],
    )
    with pytest.raises(SpecParseError, match="U\\+10FFFF"):
        encode_spec(spec)


def test_invalid_smtlib_clause_raises_spec_parse_error() -> None:
    spec = SpecIR(
        name="f",
        params=[Param(name="x", type=INT)],
        return_type=INT,
        preconditions=[_smt_clause(ClauseKind.REQUIRES, "(>= y 0)")],
    )
    with pytest.raises(SpecParseError, match="y"):
        encode_spec(spec)


def test_python_clause_without_ir_is_rejected() -> None:
    spec = SpecIR(
        name="f",
        params=[Param(name="x", type=INT)],
        return_type=INT,
        preconditions=[Clause(kind=ClauseKind.REQUIRES, source="x > 0")],
    )
    with pytest.raises(SpecParseError, match="x > 0"):
        encode_spec(spec)


# ---------------------------------------------------------------------------
# Translator: helpers
# ---------------------------------------------------------------------------


def _function_node(source: str) -> ast.FunctionDef:
    module = ast.parse(textwrap.dedent(source).strip("\n") + "\n")
    fn = module.body[0]
    assert isinstance(fn, ast.FunctionDef)
    return fn


def translate_source(
    source: str, *, constants: Mapping[str, Any] | None = None
) -> tuple[TranslationResult, dict[str, z3.ExprRef]]:
    """Translate the first function in ``source`` (its ``def`` is line 1 after stripping)."""
    fn = _function_node(source)
    params = params_from_arguments(fn.args, function_name=fn.name)
    return_type = parse_annotation(fn.returns)
    inputs = make_symbols(params)
    return translate_function(fn, params, return_type, inputs, constants=constants), inputs


def symbolic(source: str, **kwargs: Any) -> tuple[z3.ExprRef, z3.BoolRef, dict[str, z3.ExprRef]]:
    result, inputs = translate_source(source, **kwargs)
    assert result.symbolic, result.reason
    assert result.reason is None
    assert result.value is not None
    assert result.returns is not None
    return result.value, result.returns, inputs


# ---------------------------------------------------------------------------
# Translator: supported subset
# ---------------------------------------------------------------------------

WITHDRAW_SOURCE = """
def withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance
"""


def test_withdraw_from_specs_md_is_translated_and_meets_its_spec() -> None:
    value, returns, inputs = symbolic(WITHDRAW_SOURCE)
    b, a = inputs["balance"], inputs["amount"]
    prove(returns)
    prove(value == z3.If(a <= b, b - a, b))
    spec = encode_spec(WITHDRAW, inputs=inputs)
    prove(z3.Implies(spec.precondition(), z3.And(returns, spec.postcondition(value))))


def test_buggy_withdraw_violates_its_spec() -> None:
    value, returns, inputs = symbolic(
        """
def withdraw(balance: int, amount: int) -> int:
    if amount < balance:
        return balance - amount
    return balance - 1
"""
    )
    prove(returns)
    spec = encode_spec(WITHDRAW, inputs=inputs)
    assert is_satisfiable(z3.And(spec.precondition(), z3.Not(spec.postcondition(value))))


def test_elif_chain_selects_the_first_true_branch() -> None:
    value, returns, inputs = symbolic(
        """
def sign(x: int) -> int:
    if x < 0:
        return -1
    elif x == 0:
        return 0
    elif x < 0:
        return 99
    else:
        return 1
"""
    )
    x = inputs["x"]
    prove(returns)
    prove(value == z3.If(x < 0, -1, z3.If(x == 0, 0, 1)))


def test_early_return_skips_later_assignments() -> None:
    value, returns, inputs = symbolic(
        """
def clamp(x: int, hi: int) -> int:
    if x > hi:
        return hi
    x = x * 2
    if x > hi:
        x = hi
    return x
"""
    )
    x, hi = inputs["x"], inputs["hi"]
    prove(returns)
    prove(value == z3.If(x > hi, hi, z3.If(2 * x > hi, hi, 2 * x)))


def test_raise_ends_the_path_abnormally() -> None:
    value, returns, inputs = symbolic(
        """
def withdraw(balance: int, amount: int) -> int:
    if amount > balance:
        raise ValueError("insufficient funds")
    return balance - amount
"""
    )
    b, a = inputs["balance"], inputs["amount"]
    prove(returns == (a <= b))
    prove(z3.Implies(returns, value == b - a))


def test_assert_fails_when_its_test_is_false() -> None:
    value, returns, inputs = symbolic(
        """
def div(a: int, b: int) -> int:
    assert b != 0, "b must be nonzero"
    return a // b
"""
    )
    a, b = inputs["a"], inputs["b"]
    prove(returns == (b != 0))
    prove(z3.Implies(returns, value * b + (a - value * b) == a))


def test_assert_with_partial_test_fails_where_python_raises() -> None:
    _, returns, inputs = symbolic(
        """
def f(a: int, b: int) -> int:
    assert a // b >= 0
    return a
"""
    )
    a, b = inputs["a"], inputs["b"]
    prove(z3.Implies(b == 0, z3.Not(returns)))
    prove(z3.Implies(z3.And(a == 3, b == 1), returns))


def test_augmented_assignments_compose_in_order() -> None:
    value, returns, inputs = symbolic(
        """
def f(a: int, b: int) -> int:
    x = a
    x += b
    x *= 2
    x -= 1
    x //= 3
    x %= 5
    return x
"""
    )
    a, b = inputs["a"], inputs["b"]
    prove(returns)
    for va, vb in [(4, 3), (-4, 1), (0, 0), (7, -20)]:
        expected = ((((va + vb) * 2) - 1) // 3) % 5
        assert concrete(z3.substitute(value, (a, z3.IntVal(va)), (b, z3.IntVal(vb)))) == expected


def test_augmented_division_by_zero_makes_the_call_fail() -> None:
    _, returns, inputs = symbolic(
        """
def f(a: int, b: int) -> int:
    a //= b
    return a
"""
    )
    prove(returns == (inputs["b"] != 0))


def test_tuple_assignment_evaluates_all_right_sides_first() -> None:
    value, returns, inputs = symbolic(
        """
def f(a: int, b: int) -> int:
    a, b = b, a
    a, b = a * 10, a + b
    return a - b
"""
    )
    a, b = inputs["a"], inputs["b"]
    prove(returns)
    # after swap: a'=b, b'=a; then a''=10*b, b''=b+a
    prove(value == 10 * b - (b + a))


def test_chained_assignment_binds_every_target() -> None:
    value, _, inputs = symbolic(
        """
def f(a: int) -> int:
    x = y = a + 1
    return x * y
"""
    )
    a = inputs["a"]
    prove(value == (a + 1) * (a + 1))


def test_local_bound_on_one_path_only_requires_that_path() -> None:
    value, returns, inputs = symbolic(
        """
def f(a: int) -> int:
    if a > 0:
        y = a * 2
    return y
"""
    )
    a = inputs["a"]
    prove(returns == (a > 0))
    prove(z3.Implies(returns, value == 2 * a))


def test_local_bound_on_both_paths_is_always_bound() -> None:
    value, returns, inputs = symbolic(
        """
def f(a: int) -> int:
    if a > 0:
        y = 1
    else:
        y = -1
    return y * a
"""
    )
    a = inputs["a"]
    prove(returns)
    prove(value == z3.If(a > 0, a, -a))


def test_unbound_local_read_inside_a_short_circuit_is_only_needed_when_evaluated() -> None:
    value, returns, inputs = symbolic(
        """
def f(a: int) -> bool:
    if a > 0:
        y = a
    return a <= 0 or y > 1
"""
    )
    prove(returns)
    prove(value == (inputs["a"] != 1))


def test_local_shadowing_a_module_constant_is_unbound_until_assigned() -> None:
    value, returns, inputs = symbolic(
        """
def f(a: int) -> int:
    if a > 0:
        LIMIT = 5
    return LIMIT
""",
        constants={"LIMIT": 10},
    )
    a = inputs["a"]
    prove(returns == (a > 0))
    prove(z3.Implies(returns, value == 5))


def test_module_constants_are_inlined() -> None:
    value, returns, inputs = symbolic(
        """
def f(a: int) -> int:
    return min(a, LIMIT)
""",
        constants={"LIMIT": 10},
    )
    prove(value == z3.If(inputs["a"] > 10, 10, inputs["a"]))
    prove(returns)


def test_int_value_returned_from_a_float_function_is_promoted() -> None:
    value, returns, inputs = symbolic(
        """
def mean(a: int, b: int) -> float:
    if a == b:
        return a
    return (a + b) / 2
"""
    )
    assert value.sort() == z3.RealSort()
    a, b = inputs["a"], inputs["b"]
    prove(returns)
    prove(value == (z3.ToReal(a) + z3.ToReal(b)) / 2)


def test_annotated_assignment_with_int_value_for_float_annotation_is_promoted() -> None:
    value, returns, inputs = symbolic(
        """
def f(a: int) -> float:
    y: float = a
    y = y / 4
    return y
"""
    )
    prove(value == z3.ToReal(inputs["a"]) / 4)
    prove(returns)


def test_annotated_assignment_with_matching_type() -> None:
    value, _, inputs = symbolic(
        """
def f(xs: list[int]) -> int:
    n: int = len(xs)
    return n
"""
    )
    prove(value == z3.Length(inputs["xs"]))


def test_docstring_pass_and_constant_statements_are_no_ops() -> None:
    value, returns, inputs = symbolic(
        '''
def f(a: int) -> int:
    """Return a."""
    pass
    ...
    return a
'''
    )
    prove(returns)
    prove(value == inputs["a"])


def test_expression_statement_that_raises_makes_the_call_fail() -> None:
    _, returns, inputs = symbolic(
        """
def f(a: int, b: int) -> int:
    a // b
    return a
"""
    )
    prove(returns == (inputs["b"] != 0))


def test_partial_if_test_makes_the_call_fail_where_python_raises() -> None:
    _, returns, inputs = symbolic(
        """
def f(a: int, b: int) -> int:
    if a // b > 0:
        return 1
    return 0
"""
    )
    prove(returns == (inputs["b"] != 0))


def test_truthiness_in_if_tests() -> None:
    value, returns, inputs = symbolic(
        """
def f(xs: list[int], s: str, x: float) -> int:
    if xs and s:
        return 1
    if not x:
        return 2
    return 3
"""
    )
    xs, s, x = inputs["xs"], inputs["s"], inputs["x"]
    prove(returns)
    prove(value == z3.If(z3.And(z3.Length(xs) != 0, z3.Length(s) != 0), 1, z3.If(x == 0, 2, 3)))


def test_boolean_function_with_short_circuit_return() -> None:
    value, returns, inputs = symbolic(
        """
def divides(a: int, b: int) -> bool:
    return b != 0 and a % b == 0
"""
    )
    prove(returns)
    a, b = inputs["a"], inputs["b"]
    assert decide(z3.substitute(value, (a, z3.IntVal(6)), (b, z3.IntVal(3))))
    assert not decide(z3.substitute(value, (a, z3.IntVal(6)), (b, z3.IntVal(0))))


def test_falling_off_the_end_does_not_return() -> None:
    _, returns, inputs = symbolic(
        """
def f(a: int) -> int:
    if a > 0:
        return 1
"""
    )
    prove(returns == (inputs["a"] > 0))


def test_function_without_any_return_never_returns() -> None:
    _, returns, _ = symbolic(
        """
def f(a: int) -> int:
    pass
"""
    )
    prove(z3.Not(returns))


def test_function_that_always_raises_never_returns() -> None:
    _, returns, _ = symbolic(
        """
def f(a: int) -> int:
    raise NotImplementedError
"""
    )
    prove(z3.Not(returns))


def test_statements_after_a_return_are_unreachable() -> None:
    value, returns, inputs = symbolic(
        """
def f(a: int) -> int:
    return a
    a = 'now a string'
    return a
"""
    )
    prove(returns)
    prove(value == inputs["a"])


def test_branch_that_always_returns_does_not_merge_its_locals() -> None:
    value, returns, inputs = symbolic(
        """
def f(a: int) -> int:
    if a > 0:
        y = 'positive'
        return len(y)
    else:
        if a == 0:
            raise ValueError(a)
        else:
            return -1
    y = 3
    return y
"""
    )
    a = inputs["a"]
    prove(returns == (a != 0))
    prove(z3.Implies(returns, value == z3.If(a > 0, 8, -1)))


def test_contract_decorators_are_ignored() -> None:
    value, returns, inputs = symbolic(
        """
@requires("amount > 0")
@custodes.ensures("result >= 0")
@spec_meta(nondeterministic=False)
@invariant("result <= balance")
def withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance
"""
    )
    prove(returns)
    b, a = inputs["balance"], inputs["amount"]
    prove(value == z3.If(a <= b, b - a, b))


def test_list_and_string_operations_in_function_bodies() -> None:
    value, returns, inputs = symbolic(
        """
def f(xs: list[int], s: str) -> str:
    total = 0
    if len(xs) > 1:
        total = xs[0] + xs[-1]
    t = s + s
    if total > 0 and 'a' in t:
        return t[0]
    return t
"""
    )
    xs, s = inputs["xs"], inputs["s"]
    prove(returns)
    cases = [([1, 2], "ab", "a"), ([], "b", "bb"), ([5], "xa", "xaxa"), ([-1, 0], "a", "aa")]
    for xs_value, s_value, expected in cases:
        pairs = [(xs, z3_literal(xs_value, seq_of(INT))), (s, string_val(s_value))]
        assert concrete(z3.substitute(value, *pairs)) == expected


def test_float_function_body() -> None:
    value, returns, inputs = symbolic(
        """
def f(x: float, n: int) -> float:
    y = x * n
    if y < 0:
        y = -y
    return y / 2
"""
    )
    x, n = inputs["x"], inputs["n"]
    prove(returns)
    prove(value == z3.If(x * z3.ToReal(n) < 0, -(x * z3.ToReal(n)), x * z3.ToReal(n)) / 2)


def test_translation_result_is_immutable_and_defaults_to_empty() -> None:
    result = TranslationResult(symbolic=False, reason="line 1: nope")
    assert result.value is None
    assert result.returns is None
    with pytest.raises(AttributeError):
        result.symbolic = True  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Translator: unsupported constructs -> symbolic=False with "line N: ..."
# ---------------------------------------------------------------------------

UNSUPPORTED = [
    pytest.param(
        "def f(x: int) -> int:\n    for i in range(x):\n        x += i\n    return x\n",
        2,
        "loop",
        id="for-loop",
    ),
    pytest.param(
        "def f(x: int) -> int:\n    while x > 0:\n        x -= 1\n    return x\n",
        2,
        "loop",
        id="while-loop",
    ),
    pytest.param(
        "def f(x: int) -> int:\n    try:\n        return 1 // x\n"
        "    except ZeroDivisionError:\n        return 0\n",
        2,
        "try",
        id="try",
    ),
    pytest.param(
        "def f(x: int) -> int:\n    with open('f') as fh:\n        pass\n    return x\n",
        2,
        "with",
        id="with",
    ),
    pytest.param(
        "def f(x: int) -> int:\n    y = helper(x)\n    return y\n",
        2,
        "helper",
        id="non-builtin-call",
    ),
    pytest.param(
        "def f(x: int) -> int:\n    print(x)\n    return x\n", 2, "print", id="print-call"
    ),
    pytest.param("def f(x: int) -> int:\n    return x.real\n", 2, "x.real", id="attribute"),
    pytest.param(
        "def f(x: int) -> int:\n    return x.bit_length()\n", 2, "bit_length", id="method-call"
    ),
    pytest.param(
        "def f(xs: list[int]) -> int:\n    xs[0] = 1\n    return 0\n",
        2,
        "subscript",
        id="subscript-assignment",
    ),
    pytest.param(
        "def f(xs: list[int]) -> int:\n    xs[0] += 1\n    return 0\n",
        2,
        "subscript",
        id="subscript-augmented-assignment",
    ),
    pytest.param(
        "def f(x: int) -> int:\n    x.attr = 1\n    return x\n",
        2,
        "attribute",
        id="attribute-assignment",
    ),
    pytest.param(
        "def f(x: int) -> int:\n    def g(y: int) -> int:\n        return y\n    return x\n",
        2,
        "nested function",
        id="nested-def",
    ),
    pytest.param(
        "def f(x: int) -> int:\n    class C:\n        pass\n    return x\n", 2, "class", id="class"
    ),
    pytest.param("def f(x: int) -> int:\n    global G\n    return x\n", 2, "global", id="global"),
    pytest.param(
        "def f(x: int) -> int:\n    nonlocal y\n    return x\n", 2, "nonlocal", id="nonlocal"
    ),
    pytest.param(
        "def f(x: int) -> int:\n    import math\n    return x\n", 2, "import", id="import"
    ),
    pytest.param(
        "def f(x: int) -> int:\n    from math import floor\n    return x\n",
        2,
        "import",
        id="import-from",
    ),
    pytest.param("def f(x: int) -> int:\n    y = x\n    del y\n    return x\n", 3, "del", id="del"),
    pytest.param(
        "def f(x: int) -> int:\n    match x:\n        case 0:\n            return 1\n    return x\n",
        2,
        "match",
        id="match",
    ),
    pytest.param(
        "def f(x: int) -> int:\n    y = 1\n    y = 'one'\n    return x\n",
        3,
        "type",
        id="type-change",
    ),
    pytest.param(
        "def f(x: int) -> int:\n    x += 0.5\n    return 0\n",
        2,
        "type",
        id="type-change-augmented",
    ),
    pytest.param(
        "def f(x: int) -> int:\n    x /= 2\n    return 0\n",
        2,
        "type",
        id="type-change-true-division",
    ),
    pytest.param(
        "def f(x: int) -> int:\n    if x > 0:\n        y = 1\n    else:\n        y = 'a'\n    return x\n",
        2,
        "type",
        id="type-conflict-between-branches",
    ),
    pytest.param(
        "def f(x: int) -> int:\n    y: str = x\n    return x\n",
        2,
        "annotation",
        id="annotation-mismatch",
    ),
    pytest.param(
        "def f(x: int) -> int:\n    y: int\n    return x\n",
        2,
        "annotation",
        id="annotation-without-value",
    ),
    pytest.param(
        "def f(x: int) -> int:\n    y: set[int] = x\n    return x\n",
        2,
        "set[int]",
        id="unsupported-annotation",
    ),
    pytest.param("def f(x: int) -> str:\n    return x\n", 2, "return", id="return-int-for-str"),
    pytest.param("def f(x: float) -> int:\n    return x\n", 2, "return", id="return-float-for-int"),
    pytest.param("def f(x: int) -> bool:\n    return x\n", 2, "return", id="return-int-for-bool"),
    pytest.param("def f(x: bool) -> int:\n    return x\n", 2, "return", id="return-bool-for-int"),
    pytest.param(
        "def f(x: int) -> int:\n    if x > 0:\n        return\n    return x\n",
        3,
        "bare `return`",
        id="bare-return",
    ),
    pytest.param("def f(x: int) -> int:\n    return None\n", 2, "None", id="return-none"),
    pytest.param(
        "def f(x: int) -> int:\n    g = lambda y: y\n    return x\n", 2, "lambda", id="lambda"
    ),
    pytest.param(
        "def f(xs: list[int]) -> int:\n    return len([y for y in xs])\n",
        2,
        "unsupported",
        id="comprehension",
    ),
    pytest.param(
        "def f(x: int) -> list[int]:\n    return [x]\n", 2, "unsupported", id="list-literal"
    ),
    pytest.param("def f(x: int) -> str:\n    return f'{x}'\n", 2, "unsupported", id="f-string"),
    pytest.param(
        "def f(x: int) -> int:\n    if (y := x + 1) > 0:\n        return y\n    return x\n",
        2,
        "unsupported",
        id="walrus",
    ),
    pytest.param(
        "def f(x: int) -> bool:\n    return implies(x > 0, x > 1)\n",
        2,
        "implies",
        id="spec-helper-call",
    ),
    pytest.param(
        "def f(x: int) -> bool:\n    return forall('i', 0, x, i > 0)\n",
        2,
        "forall",
        id="quantifier-call",
    ),
    pytest.param("def f(x: int) -> int:\n    yield x\n", 2, "unsupported", id="yield"),
    pytest.param("def f(x: int) -> int:\n    return x ** x\n", 2, "exponent", id="power"),
    pytest.param("def f(x: int) -> int:\n    return x << 1\n", 2, "operator", id="shift"),
    pytest.param(
        "def f(x: int) -> int:\n    y = 'a' + x\n    return x\n", 2, "add", id="ill-typed"
    ),
    pytest.param(
        "def f(x: int) -> float:\n    return 1e400\n", 2, "finite", id="non-finite-literal"
    ),
    pytest.param("def f(x: int) -> int:\n    return y\n", 2, "`y`", id="unknown-name"),
    pytest.param(
        "def f(x: int) -> int:\n    if x > 0:\n        return z\n    z = 1\n    return z\n",
        3,
        "before",
        id="read-before-assignment",
    ),
    pytest.param(
        "def f(s: str) -> int:\n    n = len(s)\n    len = 3\n    return n\n",
        2,
        "len",
        id="shadowed-builtin",
    ),
    pytest.param(
        "def f(x: int) -> int:\n    a, b = x\n    return a\n", 2, "tuple", id="unpack-non-tuple"
    ),
    pytest.param(
        "def f(x: int) -> int:\n    a, *b = x, x, x\n    return a\n",
        2,
        "starred",
        id="starred-unpack",
    ),
    pytest.param(
        "def f(x: int) -> int:\n    a, b = x, x, x\n    return a\n",
        2,
        "tuple",
        id="unpack-length-mismatch",
    ),
    pytest.param(
        "@functools.cache\ndef f(x: int) -> int:\n    return x\n",
        1,
        "decorator",
        id="foreign-decorator",
    ),
    pytest.param(
        "def f(x: int) -> int:\n    return x\n    for i in range(3):\n        pass\n",
        3,
        "loop",
        id="loop-in-unreachable-code",
    ),
    pytest.param(
        "def f(x: int) -> int:\n    if x > 0:\n        return 1\n    else:\n        return 2\n"
        "    while True:\n        pass\n",
        6,
        "loop",
        id="loop-after-exhaustive-if",
    ),
]


@pytest.mark.parametrize(("source", "line", "fragment"), UNSUPPORTED)
def test_unsupported_construct_is_not_symbolic_and_names_the_line(
    source: str, line: int, fragment: str
) -> None:
    result, _ = translate_source(source)
    assert result.symbolic is False
    assert result.value is None
    assert result.returns is None
    assert result.reason is not None
    assert result.reason.startswith(f"line {line}: "), result.reason
    assert fragment.lower() in result.reason.lower(), result.reason


def test_builtin_shadowed_by_a_module_constant_is_not_symbolic() -> None:
    result, _ = translate_source("def f(x: int) -> int:\n    return abs(x)\n", constants={"abs": 3})
    assert not result.symbolic
    assert result.reason is not None
    assert result.reason.startswith("line 2: ")
    assert "abs" in result.reason


@pytest.mark.parametrize(
    "source",
    [
        "def f(x: int, *rest: int) -> int:\n    return x\n",
        "def f(x: int, *, k: int) -> int:\n    return x\n",
        "def f(x: int, /) -> int:\n    return x\n",
        "def f(x: int, **kw: int) -> int:\n    return x\n",
    ],
    ids=["varargs", "keyword-only", "positional-only", "kwargs"],
)
def test_non_plain_parameters_are_not_symbolic(source: str) -> None:
    fn = _function_node(source)
    result = translate_function(fn, [Param(name="x", type=INT)], INT, {"x": z3.Int("x")})
    assert not result.symbolic
    assert result.reason is not None
    assert result.reason.startswith("line 1: ")
    assert "parameters" in result.reason


def test_parameters_that_do_not_match_the_spec_are_not_symbolic() -> None:
    fn = _function_node("def f(a: int) -> int:\n    return a\n")
    result = translate_function(fn, [Param(name="b", type=INT)], INT, {"b": z3.Int("b")})
    assert not result.symbolic
    assert result.reason is not None
    assert result.reason.startswith("line 1: ")


def test_missing_input_symbol_is_a_signature_mismatch() -> None:
    fn = _function_node("def f(a: int) -> int:\n    return a\n")
    with pytest.raises(SignatureMismatchError, match="`a`"):
        translate_function(fn, [Param(name="a", type=INT)], INT, {})


# ---------------------------------------------------------------------------
# translate_implementation
# ---------------------------------------------------------------------------

CAPPED_MODULE = '''"""Module with a constant."""
from custodes import ensures, requires

LIMIT = 10


@requires("a >= 0")
@ensures("result <= LIMIT")
def capped(a: int) -> int:
    if a > LIMIT:
        return LIMIT
    return a
'''


def _implementation(module_source: str, name: str, **constants: Any) -> Implementation:
    tree = ast.parse(module_source)
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    first = fn.decorator_list[0].lineno if fn.decorator_list else fn.lineno
    lines = module_source.splitlines(keepends=True)
    function_source = "".join(lines[first - 1 : fn.end_lineno])
    return Implementation(
        function_name=name,
        function_source=function_source,
        module_source=module_source,
        lineno=fn.lineno,
        constants=constants,
    )


def test_translate_implementation_uses_module_constants() -> None:
    impl = _implementation(CAPPED_MODULE, "capped", LIMIT=10)
    spec = build_spec(
        "capped",
        [Param(name="a", type=INT)],
        INT,
        requires=["a >= 0"],
        ensures=["result <= LIMIT"],
        constants={"LIMIT": 10},
    )
    enc = encode_spec(spec)
    result = translate_implementation(impl, spec, enc.inputs)
    assert result.symbolic, result.reason
    assert result.value is not None
    assert result.returns is not None
    a = enc.inputs["a"]
    prove(result.returns)
    prove(result.value == z3.If(a > 10, 10, a))
    prove(z3.Implies(enc.precondition(), enc.postcondition(result.value)))


def test_translate_implementation_reports_module_line_numbers() -> None:
    module = CAPPED_MODULE.replace(
        "    return a\n", "    for _ in range(3):\n        pass\n    return a\n"
    )
    impl = _implementation(module, "capped", LIMIT=10)
    spec = build_spec("capped", [Param(name="a", type=INT)], INT)
    result = translate_implementation(impl, spec, make_symbols(spec.params))
    assert not result.symbolic
    assert result.reason is not None
    for_line = module.splitlines().index("    for _ in range(3):") + 1
    assert result.reason.startswith(f"line {for_line}: "), result.reason


def test_translate_implementation_with_unparsable_source_is_not_symbolic() -> None:
    impl = Implementation(function_name="f", function_source="def f(:\n", module_source="def f(:\n")
    spec = SpecIR(name="f", params=[], return_type=INT)
    result = translate_implementation(impl, spec, {})
    assert not result.symbolic
    assert result.reason is not None
    assert result.reason.startswith("line ")


# ---------------------------------------------------------------------------
# Differential: translation vs. really calling the Python function
# ---------------------------------------------------------------------------


def diff_withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance


def diff_classify(x: int, y: int) -> int:
    if x < y:
        return -1
    elif x == y:  # noqa: RET505
        return 0
    else:
        return 1


def diff_safe_div(a: int, b: int) -> int:
    if b == 0:
        raise ValueError("division by zero")
    q = a // b
    r = a % b
    assert b * q + r == a
    return q


def diff_swap_sub(a: int, b: int) -> int:
    if a < b:
        a, b = b, a
    return a - b


def diff_augmented(a: int, b: int) -> int:
    x = a
    x += b
    x *= 2
    x -= 1
    x //= 3 if b == 0 else b
    x %= 7
    return x


def diff_partial_local(a: int, b: int) -> int:
    if a > b:
        y = a - b
    elif a == b:
        y = 0
    return y  # UnboundLocalError when a < b


def diff_mean(a: int, b: int) -> float:
    if a == b:
        return a
    return (a + b) / 2


def diff_divides(a: int, b: int) -> bool:
    return b != 0 and a % b == 0


def diff_nested(a: int, b: int) -> int:
    res = 0
    if a > 0:
        if b > 0:
            res = a * b
        else:
            return -a
    elif b > 0:
        res = 100 // (a + b)
    else:
        res = abs(a) + abs(b)
    res = res + min(a, b) - max(a, b, 0)
    return res  # noqa: RET504


def diff_assert_distinct(a: int, b: int) -> int:
    assert a != b, "must differ"
    return a // (a - b)


def diff_falls_off(a: int, b: int) -> int:  # noqa: RET503
    if a > b:
        return 1
    if a < b:
        return 2


def diff_ternary(a: int, b: int) -> int:
    t = a // b if b else -a
    u = int(t / 2) if t > 0 else -(t**2)
    return u  # noqa: RET504


def diff_list(xs: list[int], i: int) -> int:
    if len(xs) == 0:
        return 0
    total = xs[0] + xs[-1]
    if i in xs:
        total += xs[i]
    return total


def diff_str(s: str, t: str) -> str:
    if s in t:
        return t
    u = s + t
    return u[0] if len(u) > 2 else u


def diff_float(x: float, n: int) -> float:
    y = x * n
    if y < 0:
        y = -y
    elif y == 0:
        raise ArithmeticError
    return y // 1.5 + y % 1.5


def diff_bool_logic(p: bool, q: bool) -> bool:
    if p and not q:
        return True
    r = p or q
    return r != p


# `+=` on a list extends the object in place: every name bound to it sees the change
# (regression E4-ALIAS-IADD: the translator used to rebind only the target name).


def diff_alias_extend(xs: list[int], ys: list[int]) -> int:
    merged = xs
    merged += ys
    return len(xs) + 10 * len(merged)


def diff_alias_double(xs: list[int], ys: list[int]) -> list[int]:
    zs = xs
    zs += zs
    return xs


def diff_alias_self(xs: list[int], ys: list[int]) -> int:
    zs = xs
    zs += xs
    return len(xs)


def diff_alias_fresh(xs: list[int], ys: list[int]) -> list[int]:
    zs = xs + ys  # a new list: extending it does not touch xs or ys
    ws = zs
    if len(xs) > 0:
        ws += xs
    zs += ys
    return ws


def diff_alias_swap(xs: list[int], ys: list[int]) -> list[int]:
    a, b = ys, xs
    a += b
    return ys + xs


DIFF_GRID: dict[str, list[Any]] = {
    "int": [-3, -1, 0, 1, 2, 4],
    "float": [-2.5, 0.0, 0.5, 3.0],
    "bool": [False, True],
    "str": ["", "a", "ab", "b\\", "é"],
    "list[int]": [[], [0], [2, -1], [1, 1, 3]],
}

DIFFERENTIAL_FUNCTIONS: list[Callable[..., Any]] = [
    diff_withdraw,
    diff_classify,
    diff_safe_div,
    diff_swap_sub,
    diff_augmented,
    diff_partial_local,
    diff_mean,
    diff_divides,
    diff_nested,
    diff_assert_distinct,
    diff_falls_off,
    diff_ternary,
    diff_list,
    diff_str,
    diff_float,
    diff_bool_logic,
    diff_alias_extend,
    diff_alias_double,
    diff_alias_self,
    diff_alias_fresh,
    diff_alias_swap,
]


@functools.cache
def _translate_python_function(
    function: Callable[..., Any],
) -> tuple[TranslationResult, list[Param], TypeInfo, dict[str, z3.ExprRef]]:
    fn = _function_node(inspect.getsource(function))
    params = params_from_arguments(fn.args, function_name=fn.name)
    return_type = parse_annotation(fn.returns)
    inputs = make_symbols(params, prefix="in_")
    return translate_function(fn, params, return_type, inputs), params, return_type, inputs


def _assert_translation_matches_call(
    function: Callable[..., Any],
    result: TranslationResult,
    params: list[Param],
    return_type: TypeInfo,
    inputs: Mapping[str, z3.ExprRef],
    args: Sequence[Any],
) -> None:
    assert result.value is not None
    assert result.returns is not None
    try:
        # A fresh copy per argument: a function may extend a list argument in place,
        # which must not leak into the grid, and distinct parameters are distinct
        # objects (as in the sandbox, which decodes every input value separately).
        out = function(*[copy.deepcopy(arg) for arg in args])
    except Exception:
        normal, out = False, None
    else:
        normal = out is not None
    pairs = [(inputs[p.name], z3_literal(arg, p.type)) for p, arg in zip(params, args, strict=True)]
    context = f"{function.__name__}{tuple(args)}"
    assert decide(z3.substitute(_distinct_lists(result, result.returns), *pairs)) == normal, context
    if normal:
        got = concrete(z3.substitute(_distinct_lists(result, result.value), *pairs))
        assert_same(got, out, return_type, context)


def _distinct_lists(result: TranslationResult, term: z3.ExprRef) -> z3.ExprRef:
    """``term`` with every modelled list-parameter aliasing set to false (distinct objects)."""
    if not result.aliasing:
        return term
    return z3.substitute(term, *((a.condition, z3.BoolVal(False)) for a in result.aliasing))


TWO_LIST_FUNCTIONS = [
    f
    for f in DIFFERENTIAL_FUNCTIONS
    if [(p.name, p.annotation) for p in inspect.signature(f).parameters.values()]
    == [("xs", "list[int]"), ("ys", "list[int]")]
]


@pytest.mark.parametrize("function", TWO_LIST_FUNCTIONS, ids=lambda f: f.__name__)
def test_translation_agrees_with_python_when_both_list_parameters_are_one_list(
    function: Callable[..., Any],
) -> None:
    """ENG4-PARAM-ALIASING: a caller may pass the same list twice, `f(a, a)`.

    The translation models it: under the aliasing condition (which needs equal
    values) it gives what Python computes for the aliased call.
    """
    result, _, return_type, inputs = _translate_python_function(function)
    assert result.symbolic, result.reason
    assert result.value is not None
    assert result.returns is not None
    xs, ys = inputs["xs"], inputs["ys"]
    same = [(a.condition, z3.BoolVal(True)) for a in result.aliasing]
    value = z3.substitute(result.value, *same) if same else result.value
    returns = z3.substitute(result.returns, *same) if same else result.returns
    for values in DIFF_GRID["list[int]"]:
        shared = copy.deepcopy(values)
        try:
            out = function(shared, shared)
        except Exception:
            normal, out = False, None
        else:
            normal = out is not None
        literal = z3_literal(values, seq_of(INT))
        context = f"{function.__name__}(a, a) with a = {values}"
        assert decide(z3.substitute(returns, (xs, literal), (ys, literal))) == normal, context
        if normal:
            got = concrete(z3.substitute(value, (xs, literal), (ys, literal)))
            assert_same(got, out, return_type, context)


def test_list_parameter_aliasing_is_modelled_only_where_it_can_matter() -> None:
    result, _ = translate_source(
        "def f(xs: list[int], ys: list[int], zs: list[float]) -> int:\n"
        "    ws = xs + ys\n    ws += xs\n    zs += zs\n    return len(ys)\n"
    )
    assert result.symbolic, result.reason
    assert result.aliasing == ()
    result, inputs = translate_source(
        "def f(xs: list[int], ys: list[int]) -> int:\n    xs += ys\n    return len(ys)\n"
    )
    assert result.symbolic, result.reason
    (aliasing,) = result.aliasing
    assert (aliasing.first, aliasing.second) == ("xs", "ys")
    xs, ys = inputs["xs"], inputs["ys"]
    assert result.value is not None
    # Not the same list: len(ys) is unchanged; the same list: it doubled.
    prove(z3.Implies(z3.Not(aliasing.condition), result.value == z3.Length(ys)))
    prove(z3.Implies(aliasing.condition, result.value == 2 * z3.Length(ys)))
    prove(z3.Implies(aliasing.condition, xs == ys))
    # The aliasing condition is satisfiable exactly for equal values.
    assert not is_valid(z3.Not(aliasing.condition))


@pytest.mark.parametrize("function", DIFFERENTIAL_FUNCTIONS, ids=lambda f: f.__name__)
def test_translation_agrees_with_calling_the_python_function(function: Callable[..., Any]) -> None:
    result, params, return_type, inputs = _translate_python_function(function)
    assert result.symbolic, result.reason
    grids = [DIFF_GRID[str(p.type)] for p in params]
    for args in itertools.product(*grids):
        _assert_translation_matches_call(function, result, params, return_type, inputs, args)


INT_PAIR_FUNCTIONS = [
    f
    for f in DIFFERENTIAL_FUNCTIONS
    if [(p.name, p.annotation) for p in inspect.signature(f).parameters.values()]
    == [("a", "int"), ("b", "int")]
]


@pytest.mark.parametrize("function", INT_PAIR_FUNCTIONS, ids=lambda f: f.__name__)
@settings(
    derandomize=True,
    database=None,
    max_examples=60,
    deadline=None,
)
@given(a=st.integers(min_value=-50, max_value=50), b=st.integers(min_value=-50, max_value=50))
def test_translation_agrees_with_python_on_generated_ints(
    function: Callable[..., Any], a: int, b: int
) -> None:
    result, params, return_type, inputs = _translate_python_function(function)
    assert result.symbolic, result.reason
    _assert_translation_matches_call(function, result, params, return_type, inputs, [a, b])


def test_differential_grid_covers_failing_calls() -> None:
    """The grid really contains raising inputs (so ``returns`` is compared both ways)."""
    raising = 0
    for function in (diff_safe_div, diff_partial_local, diff_nested, diff_assert_distinct):
        for a, b in itertools.product(DIFF_GRID["int"], repeat=2):
            try:
                function(a, b)
            except Exception:
                raising += 1
    assert raising > 10


# ---------------------------------------------------------------------------
# Regressions: module-level shadowing of builtins, foreign decorators, string
# literals outside Z3's alphabet, linear-time definedness, deep statements
# ---------------------------------------------------------------------------


def _unit_translation(module_source: str, name: str) -> TranslationResult:
    from custodes.adapters.python_adapter import load_python_source

    (unit,) = load_python_source(module_source, fn_name=name)
    assert unit.implementation is not None
    enc = encode_spec(unit.spec)
    return translate_implementation(unit.implementation, unit.spec, enc.inputs)


MAGNITUDE = """
from custodes import ensures
{binding}

@ensures("result >= 0")
def magnitude(x: int) -> int:
    return abs(x)
"""


@pytest.mark.parametrize(
    "binding",
    [
        pytest.param("def abs(v: int) -> int:\n    return v\n", id="def"),
        pytest.param("from numpy import abs\n", id="from-import"),
        pytest.param("import mymath as abs\n", id="import-as"),
        pytest.param("abs = lambda v: v\n", id="assignment"),
        pytest.param("for abs in []:\n    pass\n", id="for-target"),
        pytest.param("_ = [(abs := print) for _ in range(1)]\n", id="walrus-in-comprehension"),
        pytest.param("def g() -> None:\n    global abs\n    abs = print\n", id="global"),
        pytest.param("from numpy import *\n", id="star-import"),
        pytest.param("try:\n    pass\nexcept ImportError as abs:\n    pass\n", id="except-as"),
    ],
)
def test_a_builtin_rebound_at_module_level_makes_the_function_non_symbolic(binding: str) -> None:
    result = _unit_translation(MAGNITUDE.format(binding=binding), "magnitude")
    assert not result.symbolic
    assert result.reason is not None
    assert "`abs`" in result.reason
    assert "module level" in result.reason


def test_the_real_builtin_is_still_translated() -> None:
    result = _unit_translation(MAGNITUDE.format(binding="ABS_LIMIT = 3\n"), "magnitude")
    assert result.symbolic, result.reason


def test_shadowed_builtin_is_not_proved_correct() -> None:
    """The reported repro: a module-level `abs` that returns its argument."""
    source = MAGNITUDE.format(binding="def abs(v: int) -> int:\n    return v\n")
    result = _unit_translation(source, "magnitude")
    assert not result.symbolic


def test_translate_function_takes_the_module_scope_explicitly() -> None:
    from custodes.ir.module_scope import ModuleScope

    source = MAGNITUDE.format(binding="max = min\n")
    tree = ast.parse(source)
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "magnitude")
    fn.body = [ast.parse("return max(x, 0)").body[0]]
    ast.fix_missing_locations(fn)
    params = [Param(name="x", type=INT)]
    inputs = make_symbols(params)
    scope = ModuleScope.from_tree(tree)
    shadowed = translate_function(fn, params, INT, inputs, module=scope)
    assert not shadowed.symbolic
    assert shadowed.reason is not None
    assert "`max`" in shadowed.reason
    assert translate_function(fn, params, INT, inputs).symbolic


FOREIGN_DECORATOR = """
{imports}

@requires('admin')
@sa.ensures('result > 0')
def f(x: int) -> int:
    return 1
"""


@pytest.mark.parametrize(
    "imports",
    [
        pytest.param("from authlib import requires\nimport custodes as sa", id="imported"),
        pytest.param(
            "import custodes as sa\n\ndef requires(role):\n    return lambda fn: fn\n",
            id="local-def",
        ),
        # ADAPTER-SILENT-DROP: `requires = sa.requires` now resolves as an alias of
        # Custodes' `requires` (it is that function); an assignment from another
        # package is still foreign.
        pytest.param(
            "import authlib\nimport custodes as sa\nrequires = authlib.requires", id="assigned"
        ),
    ],
)
def test_a_foreign_decorator_named_like_a_contract_is_not_ignored(imports: str) -> None:
    result = _unit_translation(FOREIGN_DECORATOR.format(imports=imports), "f")
    assert not result.symbolic
    assert result.reason is not None
    assert "@requires('admin')" in result.reason
    assert "may change the function's behaviour" in result.reason


def test_contract_decorators_through_a_module_alias_are_ignored() -> None:
    source = (
        "import custodes as sa\nfrom custodes import requires as pre\n\n"
        "@pre('x > 0')\n@sa.ensures('result > 0')\n@sa.contracts.spec_meta()\n"
        "def f(x: int) -> int:\n    return x\n"
    )
    result = _unit_translation(source, "f")
    assert result.symbolic, result.reason


def test_list_iadd_through_an_alias_changes_every_name_bound_to_the_list() -> None:
    """E4-ALIAS-IADD: `merged += b` extends the list `a` refers to as well."""
    value, returns, inputs = symbolic(
        """
def count_after_merge(a: list[int], b: list[int]) -> int:
    merged = a
    merged += b
    return len(a)
"""
    )
    a, b = inputs["a"], inputs["b"]
    prove(returns)
    prove(value == z3.Length(a) + z3.Length(b))


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("zs = xs if c else ys\n    zs += ys\n    return xs", id="conditional-alias"),
        pytest.param(
            "zs = ys\n    if c:\n        zs = xs\n    zs += ys\n    return len(xs)",
            id="alias-on-one-branch",
        ),
    ],
)
def test_list_iadd_on_a_possibly_aliased_list_is_not_symbolic(body: str) -> None:
    """Whether `zs` is the same list as `xs` depends on the path: not translated."""
    source = f"def f(xs: list[int], ys: list[int], c: bool) -> list[int]:\n    {body}\n"
    if "len(xs)" in body:
        source = source.replace("-> list[int]", "-> int")
    result, _ = translate_source(source)
    assert not result.symbolic
    assert result.reason is not None
    assert "in place" in result.reason


def test_list_iadd_on_parameters_that_may_be_one_list_is_still_symbolic() -> None:
    """ENG4-PARAM-ALIASING: `f(a, a)` is a valid call, and the translation models it."""
    result, inputs = translate_source(
        """
def f(xs: list[int], ys: list[int]) -> list[int]:
    xs += ys
    ys += ys
    return xs + ys
"""
    )
    assert result.symbolic, result.reason
    assert result.value is not None
    assert result.returns is not None
    (aliasing,) = result.aliasing
    same = aliasing.condition
    xs, ys = inputs["xs"], inputs["ys"]
    prove(result.returns)
    prove(z3.Implies(z3.Not(same), result.value == z3.Concat(xs, ys, ys, ys)))
    # a = [1]; f(a, a): a += a -> [1, 1]; a += a -> [1, 1, 1, 1]; return a + a
    prove(z3.Implies(same, result.value == z3.Concat(*[xs] * 8)))


def test_str_iadd_never_aliases() -> None:
    value, _, inputs = symbolic(
        """
def f(s: str, t: str) -> str:
    u = s
    u += t
    return s
"""
    )
    prove(value == inputs["s"])


def test_a_function_a_later_star_import_may_replace_is_not_symbolic() -> None:
    source = (
        "from custodes import ensures\n\n@ensures('result == x + 1')\n"
        "def floor(x: int) -> int:\n    return x + 1\n\nfrom math import *\n"
    )
    result = _unit_translation(source, "floor")
    assert not result.symbolic
    assert result.reason is not None
    assert result.reason.startswith("line 4:")
    assert "import *` at line 7" in result.reason
    earlier = "from math import *\n" + source.replace("\nfrom math import *\n", "")
    assert _unit_translation(earlier, "floor").symbolic


def test_a_function_rebound_later_is_not_symbolic() -> None:
    tree = ast.parse("def f(x: int) -> int:\n    return x\n\nf = abs\n")
    fn = tree.body[0]
    assert isinstance(fn, ast.FunctionDef)
    params = [Param(name="x", type=INT)]
    scope = ModuleScope.from_tree(tree)
    result = translate_function(fn, params, INT, make_symbols(params), module=scope)
    assert not result.symbolic
    assert result.reason == (
        "line 1: `f` is rebound at line 4 after its definition, so the function that runs "
        "may not be this one"
    )


def test_string_literal_outside_z3s_alphabet_is_unsupported_in_specs() -> None:
    tag = "\U000e0067"
    spec = build_spec("f", [Param(name="s", type=STR)], INT, requires=[f"s == {tag!r}"])
    with pytest.raises(UnsupportedExpressionError, match="U\\+E0067"):
        encode_spec(spec)


def test_string_literal_outside_z3s_alphabet_makes_a_function_non_symbolic() -> None:
    result, _ = translate_source("def f(s: str) -> bool:\n    return s == '\U00030000'\n")
    assert not result.symbolic
    assert result.reason is not None
    assert result.reason.startswith("line 2: ")


LINEAR_TERMS = 3000
"""Terms in the large input of a linear-time test; the small input has half as many."""


def parse_and_encode_in_linear_time(make_text: Callable[[int], str]) -> Encoded:
    """Parse and encode ``make_text(n)`` over ``x: int`` for two sizes; return the larger result.

    Doubling the input must not much more than double the CPU time: about 2x is
    linear, 4x quadratic. Comparing the two times, not checking one against a
    fixed budget, keeps the result independent of the host's speed and of a
    coverage tracer, which slow both runs alike. CPU time, not wall-clock time,
    so the load of other jobs on a shared host does not count; the garbage
    collector is paused, so a full collection that falls in one run does not
    either.
    """
    import gc
    import time

    symbols = {"x": z3.Int("x")}
    encode_expr(parse_expression(make_text(50), {"x": INT}), symbols)  # warm-up
    seconds: list[float] = []
    encoded: Encoded | None = None
    gc.collect()
    gc.disable()
    try:
        for terms in (LINEAR_TERMS // 2, LINEAR_TERMS):
            text = make_text(terms)
            start = time.process_time()
            encoded = encode_expr(parse_expression(text, {"x": INT}), symbols)
            seconds.append(time.process_time() - start)
    finally:
        gc.enable()
    small, large = seconds
    assert large < 3 * small + 0.05, (
        f"{LINEAR_TERMS // 2} terms took {small:.3f} s and {LINEAR_TERMS} terms {large:.3f} s"
    )
    assert encoded is not None
    return encoded


@pytest.mark.parametrize("op", ["and", "or"])
def test_wide_boolean_operators_encode_in_linear_time(op: str) -> None:
    x = z3.Int("x")
    enc = parse_and_encode_in_linear_time(lambda terms: f" {op} ".join(["x > 0"] * terms))
    assert z3.is_true(enc.defined)
    enc = parse_and_encode_in_linear_time(lambda terms: f" {op} ".join(["10 // x > 0"] * terms))
    prove(enc.defined == (x != 0))


def test_long_comparison_chains_encode_in_linear_time() -> None:
    x = z3.Int("x")
    enc = parse_and_encode_in_linear_time(lambda terms: " < ".join(["10 // x"] * terms))
    prove(enc.defined == (x != 0))


ABC_SCOPE = {"a": INT, "b": INT, "c": INT}


def _documented_boolop_definedness(op: str, values: list[Encoded]) -> z3.BoolRef:
    """ARCHITECTURE.md §3.2: ``d1 ∧ (g1 ⇒ d2) ∧ (g1∧g2 ⇒ d3) …`` with g = v (and) / ¬v (or)."""
    parts = [values[0].defined]
    guards: list[z3.BoolRef] = []
    for previous, current in itertools.pairwise(values):
        guards.append(previous.value if op == "and" else z3.Not(previous.value))
        parts.append(z3.Implies(z3.And(*guards), current.defined))
    return z3.And(*parts)


@pytest.mark.parametrize("op", ["and", "or"])
def test_boolop_definedness_matches_the_documented_prefix_formula(op: str) -> None:
    a, b, c = z3.Ints("a b c")
    env = {"a": a, "b": b, "c": c}
    operands = ["b // c > 0", "a // b > 1", "c // a < 2", "a > c // (a - b)"]
    enc = encode_expr(parse_expression(f" {op} ".join(operands), ABC_SCOPE), env)
    parts = [encode_expr(parse_expression(o, ABC_SCOPE), env) for o in operands]
    prove(enc.defined == _documented_boolop_definedness(op, parts))


def test_compare_chain_definedness_matches_the_documented_prefix_formula() -> None:
    a, b, c = z3.Ints("a b c")
    env = {"a": a, "b": b, "c": c}
    operands = ["a", "b // c", "a // b", "c // a", "b // (a - c)"]
    enc = encode_expr(parse_expression(" < ".join(operands), ABC_SCOPE), env)
    parts = [encode_expr(parse_expression(o, ABC_SCOPE, as_condition=False), env) for o in operands]
    links = [x.value < y.value for x, y in itertools.pairwise(parts)]
    documented = [parts[0].defined, parts[1].defined]
    for k in range(2, len(parts)):
        documented.append(z3.Implies(z3.And(*links[: k - 1]), parts[k].defined))
    prove(enc.defined == z3.And(*documented))


def _elif_chain(branches: int) -> str:
    elifs = "".join(f"    elif x == {k}:\n        return {k}\n" for k in range(1, branches))
    return f"def f(x: int) -> int:\n    if x == 0:\n        return 0\n{elifs}    return -1\n"


def test_long_elif_chain_is_not_symbolic_and_never_raises_recursion_error() -> None:
    result, _ = translate_source(_elif_chain(400))
    assert not result.symbolic
    assert result.reason is not None
    assert result.reason.startswith("line 1: ")
    assert "nested more than" in result.reason


def test_elif_chain_up_to_the_statement_depth_limit_is_translated() -> None:
    from custodes.ir.z3_encoder import MAX_STATEMENT_DEPTH

    def deep(frames: int) -> tuple[TranslationResult, dict[str, z3.ExprRef]]:
        # n branches nest n + 1 levels deep (the innermost `return` is one level more)
        chain = _elif_chain(MAX_STATEMENT_DEPTH - 1)
        return translate_source(chain) if frames == 0 else deep(frames - 1)

    result, inputs = deep(300)
    assert result.symbolic, result.reason
    assert result.value is not None
    prove(z3.Implies(inputs["x"] == 7, result.value == 7))
    prove(z3.Implies(inputs["x"] == MAX_STATEMENT_DEPTH, result.value == -1))


def test_quantifier_definedness_has_no_range_limit() -> None:
    """The evaluator's range limit is a resource limit, not definedness (ARCHITECTURE §3.2)."""
    enc = _encode("forall('i', 0, n, i >= 0)", {"n": INT}, as_condition=True)
    prove(enc.defined)


def test_int_to_float_conversions_python_certainly_performs_can_overflow() -> None:
    """ENG4-UNDISCLOSED-FLOAT-OVERFLOW: `float(n)` and `n + 0.5` convert `n` to float.

    Python raises OverflowError for |n| >= FLOAT_OVERFLOW = 2**1024 - 2**970, and the
    encoder now models that in definedness (as the evaluator does).  `n / m` of two
    ints divides exactly in Python (it raises only for a too-large quotient), and
    that float range stays part of the Real abstraction; every such clause has a
    float-typed node, so ``SpecIR.uses_real_abstraction`` flags it for the
    FLOAT_ABSTRACTION finding.
    """
    assert FLOAT_OVERFLOW == 2**1024 - 2**970
    with pytest.raises(OverflowError):
        float(FLOAT_OVERFLOW)
    assert float(FLOAT_OVERFLOW - 1) == sys.float_info.max
    for text in ["float(n) >= 0", "n / m > 0.5", "n + 0.5 > 0"]:
        spec = build_spec(
            "f", [Param(name="n", type=INT), Param(name="m", type=INT)], BOOL, requires=[text]
        )
        assert spec.uses_real_abstraction, text
    n = make_symbol("n", INT)
    fits = z3.And(n > -FLOAT_OVERFLOW, n < FLOAT_OVERFLOW)
    for text in ["float(n)", "n + 0.5", "0.5 * n", "n // float(m)", "n % (m / 2)", "-n - 2.5"]:
        enc = _encode(text, {"n": INT, "m": INT})
        prove(z3.Implies(z3.Not(fits), z3.Not(enc.defined)))
        if "m" not in text:
            prove(z3.Implies(fits, enc.defined))
    prove(_encode("float(n)", {"n": INT}).defined == fits)
    # No conversion: int / int, comparisons, int arithmetic, a float-typed name.
    for text, scope in [
        ("n / m", {"n": INT, "m": INT}),
        ("n < 0.5", {"n": INT}),
        ("n * 3 + m", {"n": INT, "m": INT}),
        ("n + x", {"n": INT, "x": REAL}),
        ("float(x)", {"x": REAL}),
    ]:
        enc = _encode(text, scope)
        if text != "n / m":
            prove(enc.defined)
        else:
            prove(z3.Implies(make_symbol("m", INT) != 0, enc.defined))


# ---------------------------------------------------------------------------
# Bounded mode (ARCHITECTURE.md §4.2 "Bounded mode", ADR 0007)
# ---------------------------------------------------------------------------

BOUNDED_SCOPE: dict[str, TypeInfo] = {
    "a": INT,
    "b": INT,
    "p": BOOL,
    "s": STR,
    "xs": seq_of(INT),
    "ys": seq_of(INT),
}
BOUNDED_SYMBOLS = {name: make_symbol(name, t) for name, t in BOUNDED_SCOPE.items()}


def _unbounded_and_bounded(text: str, bound: int) -> tuple[Encoded, Encoded]:
    """``text`` (a condition over :data:`BOUNDED_SCOPE`) encoded in both modes."""
    expr = parse_expression(text, BOUNDED_SCOPE)
    return (
        encode_expr(expr, BOUNDED_SYMBOLS),
        encode_expr(expr, BOUNDED_SYMBOLS, quantifier_bound=bound),
    )


def _quantifier_free(*terms: z3.ExprRef) -> bool:
    return all(not _outermost_quantifiers(term) for term in terms)


QUANTIFIED_TEXTS = [
    "forall('i', 0, len(xs), xs[i] > 0)",
    "exists('i', 0, len(s), s[i] == 'a')",
    "forall('i', 0, len(xs), forall('j', i + 1, len(xs), xs[i] <= xs[j]))",
    "forall('i', a, b, xs[i] == a // b)",
    "exists('i', a, b, xs[i] == a + 1)",
    "implies(len(xs) > a, forall('i', a, len(xs), exists('j', 0, i, xs[j] == xs[i])))",
    "(forall('i', 0, a, i < b) if p else exists('i', b, a, i == 0))",
]


def test_encoded_keeps_its_two_argument_constructor_with_a_literal_true_exact() -> None:
    a = z3.Int("a")
    enc = Encoded(a > 0, a != 0)
    assert z3.is_true(enc.exact)
    assert enc.holds.eq(z3.And(a != 0, a > 0))
    explicit = Encoded(a > 0, a != 0, a < 5)
    assert explicit.exact.eq(a < 5)
    with pytest.raises(AttributeError):
        enc.exact = z3.BoolVal(False)  # type: ignore[misc]


@pytest.mark.parametrize("text", [*QUANTIFIED_TEXTS, "a // b > 0 and xs[a] == 1"])
def test_unbounded_mode_is_always_exact(text: str) -> None:
    unbounded, _ = _unbounded_and_bounded(text, 3)
    assert z3.is_true(unbounded.exact)


@pytest.mark.parametrize(
    "text",
    ["a // b > 0 and xs[a] == 1", "implies(p, s[a] == 'x')", "len(xs + ys) > a % b", "a in xs"],
)
def test_bounded_mode_without_quantifiers_is_the_unbounded_encoding(text: str) -> None:
    unbounded, bounded = _unbounded_and_bounded(text, 3)
    assert bounded.value.eq(unbounded.value)
    assert bounded.defined.eq(unbounded.defined)
    assert z3.is_true(bounded.exact)


@pytest.mark.parametrize("text", QUANTIFIED_TEXTS)
def test_bounded_mode_creates_no_z3_quantifier(text: str) -> None:
    unbounded, bounded = _unbounded_and_bounded(text, 3)
    assert not _quantifier_free(unbounded.value)
    assert _quantifier_free(bounded.value, bounded.defined, bounded.exact)


LEMMA_RADIUS = 8
"""Every quantifier range of :data:`QUANTIFIED_TEXTS` lies in ``-8..8`` inside :func:`_lemma_box`."""


def _lemma_box() -> list[z3.BoolRef]:
    a, b = BOUNDED_SYMBOLS["a"], BOUNDED_SYMBOLS["b"]
    return [
        a >= -6,
        a <= 6,
        b >= -6,
        b <= 6,
        z3.Length(BOUNDED_SYMBOLS["xs"]) <= 6,
        z3.Length(BOUNDED_SYMBOLS["s"]) <= 6,
    ]


def _expand_within(term: z3.ExprRef, radius: int) -> z3.ExprRef:
    """Instantiate every quantifier of ``term`` at ``-radius..radius``.

    The unbounded encoding guards each quantifier body with its range, so this is
    exact whenever every range lies inside ``-radius..radius``.  It is independent
    of the encoder's bounded mode (it expands the unbounded Z3 formula).
    """
    if z3.is_quantifier(term):
        assert term.num_vars() == 1
        instances = [
            _expand_within(z3.substitute_vars(term.body(), z3.IntVal(v)), radius)
            for v in range(-radius, radius + 1)
        ]
        return z3.And(*instances) if term.is_forall() else z3.Or(*instances)
    outermost = _outermost_quantifiers(term)
    if not outermost:
        return term
    return z3.substitute(term, *[(q, _expand_within(q, radius)) for q in outermost])


@pytest.mark.parametrize("text", QUANTIFIED_TEXTS)
def test_where_exact_holds_bounded_and_unbounded_encodings_are_equal(text: str) -> None:
    """The soundness lemma of bounded mode, proved by Z3 for all inputs in a box.

    The unbounded formula is expanded independently (:func:`_expand_within`) so the
    proof is quantifier-free: asking Z3 to prove the lemma against the quantified
    formula directly works in isolation but can time out after unrelated earlier
    queries in the same process (Z3 5.5.0 keeps state across contexts).  The
    property test below checks the lemma on concrete inputs without a box.
    """
    unbounded, bounded = _unbounded_and_bounded(text, 3)
    box = z3.And(*_lemma_box(), bounded.exact)
    prove(z3.Implies(box, bounded.value == _expand_within(unbounded.value, LEMMA_RADIUS)))
    prove(z3.Implies(box, bounded.defined == _expand_within(unbounded.defined, LEMMA_RADIUS)))


@pytest.mark.parametrize("kind", ["forall", "exists"])
def test_bounded_quantifier_follows_the_documented_table(kind: str) -> None:
    bound = 3
    a = BOUNDED_SYMBOLS["a"]
    xs = BOUNDED_SYMBOLS["xs"]
    body = parse_expression("xs[i] > a // b", {**BOUNDED_SCOPE, "i": INT})
    lo, hi = a, z3.Length(xs)
    instances = [encode_expr(body, {**BOUNDED_SYMBOLS, "i": lo + j}) for j in range(bound)]
    guards = [lo + j < hi for j in range(bound)]
    if kind == "forall":
        value = z3.And(*[z3.Implies(g, e.value) for g, e in zip(guards, instances, strict=True)])
    else:
        value = z3.Or(*[z3.And(g, e.value) for g, e in zip(guards, instances, strict=True)])
    defined = z3.And(*[z3.Implies(g, e.defined) for g, e in zip(guards, instances, strict=True)])
    _, bounded = _unbounded_and_bounded(f"{kind}('i', a, len(xs), xs[i] > a // b)", bound)
    prove(bounded.value == value)
    prove(bounded.defined == defined)
    prove(bounded.exact == (hi - lo <= bound))


def test_bounded_variable_stands_for_lo_plus_j() -> None:
    _, bounded = _unbounded_and_bounded("exists('i', a, a + 3, i == 7)", 3)
    a = BOUNDED_SYMBOLS["a"]
    assert z3.is_true(z3.simplify(bounded.exact))
    prove(bounded.value == z3.Or(a == 7, a + 1 == 7, a + 2 == 7))


def test_exact_needs_inner_ranges_only_at_in_range_outer_indices() -> None:
    # i = 0 and i = 1 are in range (inner ranges 0..0 and 0..a); the instance i = 2
    # (whose inner range 0..2a is never evaluated) does not count.
    _, bounded = _unbounded_and_bounded("forall('i', 0, 2, forall('j', 0, i * a, j >= 0))", 3)
    prove(bounded.exact == (BOUNDED_SYMBOLS["a"] <= 3))


def test_exact_also_covers_branches_that_short_circuit_away() -> None:
    _, bounded = _unbounded_and_bounded("len(xs) == 0 or forall('i', 0, a, i >= 0)", 2)
    prove(bounded.exact == (BOUNDED_SYMBOLS["a"] <= 2))


def test_exact_includes_the_exactness_of_quantified_bounds() -> None:
    text = "forall('i', 0, (1 if exists('j', 0, a, j == b) else 2), xs[i] > 0)"
    _, bounded = _unbounded_and_bounded(text, 3)
    a = BOUNDED_SYMBOLS["a"]
    prove(bounded.exact == (a <= 3))


@pytest.mark.parametrize(("kind", "empty"), [("forall", True), ("exists", False)])
def test_quantifier_bound_zero_is_exact_only_for_empty_ranges(kind: str, empty: bool) -> None:
    _, bounded = _unbounded_and_bounded(f"{kind}('i', 0, a, xs[i] > 0)", 0)
    assert z3.is_true(bounded.value) if empty else z3.is_false(bounded.value)
    assert z3.is_true(bounded.defined)
    prove(bounded.exact == (BOUNDED_SYMBOLS["a"] <= 0))


def test_negative_quantifier_bound_is_rejected() -> None:
    expr = parse_expression("forall('i', 0, a, i >= 0)", BOUNDED_SCOPE)
    with pytest.raises(ValueError, match="quantifier_bound"):
        encode_expr(expr, BOUNDED_SYMBOLS, quantifier_bound=-1)
    with pytest.raises(ValueError, match="quantifier_bound"):
        encode_spec(WITHDRAW, quantifier_bound=-1)


def test_bounded_quantifier_variable_does_not_capture_a_free_symbol_with_the_same_name() -> None:
    expr = parse_expression("forall('i', 0, 3, i != j)", {"j": INT})
    j_symbol = z3.Int("i")  # the parameter's Z3 symbol happens to be called "i"
    enc = encode_expr(expr, {"j": j_symbol}, quantifier_bound=3)
    assert decide(z3.substitute(enc.value, (j_symbol, z3.IntVal(5))))
    assert not decide(z3.substitute(enc.value, (j_symbol, z3.IntVal(1))))
    assert decide(enc.exact)


XS_N_PARAMS = [Param(name="xs", type=seq_of(INT)), Param(name="n", type=INT)]


def test_side_condition_is_literal_true_when_there_is_nothing_to_bound() -> None:
    quantified = build_spec(
        "q",
        XS_N_PARAMS,
        INT,
        requires=["forall('i', 0, len(xs), xs[i] > 0)"],
        ensures=["exists('i', 0, len(xs), result == xs[i])"],
    )
    unbounded = encode_spec(quantified)
    assert z3.is_true(unbounded.side_condition())
    assert z3.is_true(unbounded.side_condition(z3.Int("r")))
    assert z3.is_true(encode_spec(WITHDRAW, quantifier_bound=4).side_condition(z3.Int("r")))


def test_side_condition_conjoins_the_exactness_of_every_clause() -> None:
    spec = build_spec(
        "q",
        XS_N_PARAMS,
        INT,
        requires=["forall('i', 0, len(xs), xs[i] > 0)", "n >= 0"],
        ensures=["exists('i', 0, n, result == i)", "forall('i', 0, result, xs[i] > 0)"],
    )
    enc = encode_spec(spec, quantifier_bound=4)
    xs, n = enc.inputs["xs"], enc.inputs["n"]
    prove(enc.pre[0].exact == (z3.Length(xs) <= 4))
    assert z3.is_true(enc.pre[1].exact)
    prove(enc.side_condition() == z3.And(z3.Length(xs) <= 4, n <= 4, enc.result <= 4))
    r = z3.Int("r")
    side = enc.side_condition(r)
    prove(side == z3.And(z3.Length(xs) <= 4, n <= 4, r <= 4))
    assert "result" not in str(side)


def test_bounded_spec_encoding_equals_the_unbounded_one_under_the_side_condition() -> None:
    spec = build_spec(
        "largest",
        XS_N_PARAMS,
        INT,
        requires=["len(xs) > 0", "forall('i', 0, len(xs), xs[i] >= n)"],
        ensures=[
            "forall('i', 0, len(xs), result >= xs[i])",
            "exists('i', 0, len(xs), result == xs[i])",
        ],
    )
    unbounded = encode_spec(spec)
    bounded = encode_spec(spec, quantifier_bound=3)
    r = z3.Int("r")
    # Quantifier-free: the unbounded formulas are expanded over a superset of every range.
    side = z3.And(bounded.side_condition(r), z3.Length(bounded.inputs["xs"]) <= LEMMA_RADIUS)
    pre = _expand_within(unbounded.precondition(), LEMMA_RADIUS)
    post = _expand_within(unbounded.postcondition(r), LEMMA_RADIUS)
    prove(z3.Implies(side, bounded.precondition() == pre))
    prove(z3.Implies(side, bounded.postcondition(r) == post))


def test_side_condition_promotes_an_int_result_for_a_float_spec() -> None:
    spec = build_spec("f", XS_N_PARAMS, REAL, ensures=["forall('i', 0, int(result), i < result)"])
    enc = encode_spec(spec, quantifier_bound=3)
    k = z3.Int("k")
    prove(enc.side_condition(k) == (k <= 3))
    x = enc.fresh_result("x")
    prove(z3.Implies(x >= 0, enc.side_condition(x) == (x < 4)))
    with pytest.raises(ValueError, match="cannot stand for `result`"):
        enc.side_condition(z3.Bool("flag"))


def test_smtlib_clauses_are_not_expanded_in_bounded_mode() -> None:
    spec = SpecIR(
        name="all_positive",
        params=XS_N_PARAMS,
        return_type=INT,
        preconditions=[
            _smt_clause(
                ClauseKind.REQUIRES,
                "(forall ((i Int)) (=> (and (<= 0 i) (< i (seq.len xs))) (> (seq.nth xs i) 0)))",
            )
        ],
    )
    unbounded = encode_spec(spec)
    bounded = encode_spec(spec, quantifier_bound=2)
    assert bounded.pre[0].value.eq(unbounded.pre[0].value)
    assert z3.is_quantifier(bounded.pre[0].value)
    assert z3.is_true(bounded.pre[0].exact)
    assert z3.is_true(bounded.side_condition())


# -- exactness against concrete inputs (property test) -----------------------

BOUNDED_QVARS = ("i", "j")


def _bounded_fmt(template: str, *parts: st.SearchStrategy[str]) -> st.SearchStrategy[str]:
    return st.tuples(*parts).map(lambda values: template.format(*values))


@functools.cache
def bounded_int_texts(depth: int, qvars: tuple[str, ...] = ()) -> st.SearchStrategy[str]:
    """``int`` text over :data:`BOUNDED_SCOPE`, partial operations included."""
    leaves = st.one_of(
        st.sampled_from(("a", "b", "len(xs)", "len(ys)", "len(s)", *qvars)),
        st.integers(-2, 3).map(str),
    )
    if depth == 0:
        return leaves
    i = bounded_int_texts(depth - 1, qvars)
    c = bounded_conditions(depth - 1, qvars)
    return st.one_of(
        leaves,
        st.tuples(i, st.sampled_from(["+", "-", "*", "//", "%"]), i).map(
            lambda v: f"({v[0]} {v[1]} {v[2]})"
        ),
        _bounded_fmt("xs[{}]", i),
        _bounded_fmt("ys[{}]", i),
        _bounded_fmt("abs({})", i),
        _bounded_fmt("min({}, {})", i, i),
        _bounded_fmt("({} if {} else {})", i, c, i),
    )


@functools.cache
def bounded_conditions(depth: int, qvars: tuple[str, ...] = ()) -> st.SearchStrategy[str]:
    """Condition text with nested quantifiers whose bounds are total (never raise).

    Total bounds keep every range concrete once the inputs are fixed, so the
    expected exactness can be computed in Python (:func:`reference_exact`).
    Bodies may raise (``//``, ``%``, out-of-range subscripts).
    """
    i = bounded_int_texts(max(depth - 1, 0), qvars)
    leaves = st.one_of(
        st.tuples(i, st.sampled_from(["==", "!=", "<", "<=", ">", ">="]), i).map(
            lambda v: f"({v[0]} {v[1]} {v[2]})"
        ),
        _bounded_fmt("({} in xs)", i),
        _bounded_fmt("(s[{}] == 'a')", i),
        st.sampled_from(("p", "('ab' in s)", "True")),
    )
    if depth == 0:
        return leaves
    c = bounded_conditions(depth - 1, qvars)
    options = [
        leaves,
        st.tuples(st.sampled_from(["and", "or"]), c, c).map(lambda v: f"({v[1]} {v[0]} {v[2]})"),
        _bounded_fmt("(not {})", c),
        _bounded_fmt("implies({}, {})", c, c),
        _bounded_fmt("iff({}, {})", c, c),
        _bounded_fmt("({} if {} else {})", c, c, c),
    ]
    if len(qvars) < len(BOUNDED_QVARS):
        options.append(bounded_quantifier_texts(depth, qvars))
    return st.one_of(*options)


@functools.cache
def bounded_quantifier_texts(depth: int, qvars: tuple[str, ...] = ()) -> st.SearchStrategy[str]:
    """``forall``/``exists`` with total bounds; the body is often quantified again."""
    var = BOUNDED_QVARS[len(qvars)]
    inner = (*qvars, var)
    bound = st.sampled_from(
        (
            "0",
            "1",
            "-1",
            "a",
            "b",
            "len(xs)",
            "-len(xs)",
            "len(s)",
            "len(ys)",
            "(a + 2)",
            *qvars,
            *(f"({q} + 1)" for q in qvars),
        )
    )
    bodies = [bounded_conditions(max(depth - 1, 0), inner)]
    if len(inner) < len(BOUNDED_QVARS):
        bodies.append(bounded_quantifier_texts(max(depth - 1, 0), inner))
        bodies.append(
            _bounded_fmt(
                "({} {} {})",
                bounded_conditions(max(depth - 2, 0), inner),
                st.sampled_from(["and", "or"]),
                bounded_quantifier_texts(max(depth - 1, 0), inner),
            )
        )
    return st.tuples(st.sampled_from(["forall", "exists"]), bound, bound, st.one_of(*bodies)).map(
        lambda v: f"{v[0]}('{var}', {v[1]}, {v[2]}, {v[3]})"
    )


def quantified_clauses(depth: int) -> st.SearchStrategy[str]:
    """Conditions that contain at least one quantifier (at the root or under an operator)."""
    q = bounded_quantifier_texts(depth)
    c = bounded_conditions(depth - 1)
    return st.one_of(
        q,
        _bounded_fmt("({} and {})", c, q),
        _bounded_fmt("({} or {})", q, c),
        _bounded_fmt("implies({}, {})", c, q),
        _bounded_fmt("(not {})", q),
        _bounded_fmt("({} if {} else {})", c, q, c),
        _bounded_fmt("(({} if {} else 0) > 0)", bounded_int_texts(1), q),
    )


BOUNDED_ENVS = st.fixed_dictionaries(
    {
        "a": st.integers(-5, 5),
        "b": st.integers(-5, 5),
        "p": st.booleans(),
        "s": st.text(alphabet="ab", max_size=5),
        "xs": st.lists(st.integers(-2, 2), max_size=5),
        "ys": st.lists(st.integers(-2, 2), max_size=5),
    }
)


def reference_exact(expr: Expr, env: Mapping[str, Any], bound: int) -> bool:
    """Exactness computed in Python: every quantifier the conservative walk reaches spans <= bound.

    Mirrors the documented rule: a quantifier needs its bounds exact, a range of
    at most ``bound`` indices and an exact body at every index of the range; any
    other node needs all of its children exact (short-circuited branches too).
    Quantifier bounds are total here, so the evaluator can compute them.
    """
    if isinstance(expr, Quantifier):
        lo, hi = evaluate(expr.lo, env), evaluate(expr.hi, env)
        assert isinstance(lo, int)
        assert isinstance(hi, int)
        if not (reference_exact(expr.lo, env, bound) and reference_exact(expr.hi, env, bound)):
            return False
        return hi - lo <= bound and all(
            reference_exact(expr.body, {**env, expr.var: k}, bound) for k in range(lo, hi)
        )
    return all(reference_exact(child, env, bound) for child in direct_children(expr))


def assert_bounded_agrees(expr: Expr, env: Mapping[str, Any], bound: int) -> bool:
    """Check bounded mode against unbounded mode (and Python) on one concrete input.

    ``exact`` must be true exactly when :func:`reference_exact` says so; where it is,
    bounded and unbounded ``defined`` and ``value`` must agree (and agree with the
    evaluator).  Returns the exactness.
    """
    unbounded = encode_expr(expr, BOUNDED_SYMBOLS)
    bounded = encode_expr(expr, BOUNDED_SYMBOLS, quantifier_bound=bound)
    assert _quantifier_free(bounded.value, bounded.defined, bounded.exact)
    names = sorted(free_names(expr))
    pairs = [(BOUNDED_SYMBOLS[n], z3_literal(env[n], BOUNDED_SCOPE[n])) for n in names]

    def at(term: z3.ExprRef) -> z3.ExprRef:
        return z3.substitute(term, *pairs) if pairs else term

    context = f"bound {bound}, {env}"
    exact = decide(at(bounded.exact))
    assert exact == reference_exact(expr, env, bound), f"exactness at {context}"
    if not exact:
        return False
    defined = decide(at(bounded.defined))
    assert defined == decide(at(unbounded.defined)), f"definedness at {context}"
    try:
        expected = evaluate(expr, env)
    except EvaluationError:
        assert not defined, f"the evaluator raises at {context}"
        return True
    assert defined, f"the evaluator does not raise at {context}"
    assert decide(at(bounded.value)) is bool(expected), f"bounded value at {context}"
    assert decide(at(unbounded.value)) is bool(expected), f"unbounded value at {context}"
    return True


@settings(
    derandomize=True,
    database=None,
    deadline=None,
    max_examples=800,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
@given(text=quantified_clauses(3), env=BOUNDED_ENVS, bound=st.integers(1, 4))
def test_bounded_encoding_is_exact_exactly_when_every_reached_range_fits(
    text: str, env: dict[str, Any], bound: int
) -> None:
    expr = parse_expression(text, BOUNDED_SCOPE)
    exact = assert_bounded_agrees(expr, env, bound)
    quantifiers = sum(isinstance(node, Quantifier) for node in iter_subexpressions(expr))
    event(f"quantifiers: {min(quantifiers, 3)}{'+' if quantifiers > 3 else ''}")
    event(f"exact: {exact}")


GRID_TEXTS = [
    "forall('i', 0, len(xs), xs[i] >= a)",
    "exists('i', -len(xs), a, xs[i] == b)",
    "forall('i', 0, len(xs), exists('j', i, len(xs), xs[j] > xs[i] // b))",
    "implies(p, exists('i', 0, len(s), s[i] == 'a' and forall('j', 0, i, s[j] != 'b')))",
    "(forall('i', a, b, xs[i] > 0) if len(xs) > a else exists('j', b, a, j * j == a))",
]
GRID_ENVS = [
    {"a": a, "b": b, "p": p, "s": s, "xs": xs, "ys": [0]}
    for a, b, p, s, xs in itertools.product(
        (-1, 1, 4), (0, 2, 5), (True, False), ("", "ab", "bbaab"), ([], [1, -1], [2, 0, 1, 3, -2])
    )
]


@pytest.mark.parametrize("text", GRID_TEXTS)
def test_bounded_encoding_agrees_on_inputs_inside_and_outside_the_bound(text: str) -> None:
    expr = parse_expression(text, BOUNDED_SCOPE)
    exact = [assert_bounded_agrees(expr, env, 3) for env in GRID_ENVS]
    assert any(exact)
    assert not all(exact)


def _nested_sum_clause(depth: int) -> str:
    """``forall('a', 0, len(xs), forall('b', 0, len(xs), ... xs[a] + xs[b] + ... != 0))``."""
    names = [f"v{k}" for k in range(depth)]
    text = " + ".join(f"xs[{v}]" for v in names) + " != 0"
    for v in reversed(names):
        text = f"forall('{v}', 0, len(xs), {text})"
    return text


def _seq_literal(values: Sequence[int]) -> z3.SeqRef:
    units = [z3.Unit(z3.IntVal(v)) for v in values]
    if not units:
        return z3.Empty(z3.SeqSort(z3.IntSort()))
    return units[0] if len(units) == 1 else z3.Concat(*units)


def test_bounded_mode_caps_the_expansion_of_deeply_nested_quantifiers() -> None:
    """BOUNDED-EXPANSION-BLOWUP: k nested quantifiers expanded B times each make
    B**k instances (8**8 = 16.7 million for the default bound); the expansion is
    capped at MAX_BOUNDED_INSTANCES by giving each level of a deep nest fewer
    instances.  `exact` stays sound: it only holds where the instances cover
    every range, and there the value is Python's."""
    expr = parse_expression(_nested_sum_clause(8), BOUNDED_SCOPE)
    bounded = encode_expr(expr, BOUNDED_SYMBOLS, quantifier_bound=8)
    assert _quantifier_free(bounded.value, bounded.exact)
    # 2 instances per level: 2**8 <= MAX_BOUNDED_INSTANCES < 3**8.
    assert 2**8 <= MAX_BOUNDED_INSTANCES < 3**8
    xs = BOUNDED_SYMBOLS["xs"]
    for values, exact in [
        ([], True),
        ([5], True),
        ([0], True),
        ([1, -1], True),
        ([1, 2], True),
        ([1, 2, 3], False),
    ]:

        def at(term: z3.ExprRef, values: list[int] = values) -> z3.ExprRef:
            return z3.simplify(z3.substitute(term, (xs, _seq_literal(values))))

        assert z3.is_true(at(bounded.exact)) is exact, values
        if exact:
            assert z3.is_true(at(bounded.defined))
            expected = evaluate(expr, {"xs": values})
            assert z3.is_true(at(bounded.value)) is expected, values


@pytest.mark.parametrize(("depth", "bound"), [(1, 8), (2, 8), (3, 8), (2, 16)])
def test_shallow_nests_keep_the_full_quantifier_bound(depth: int, bound: int) -> None:
    expr = parse_expression(_nested_sum_clause(depth), BOUNDED_SCOPE)
    bounded = encode_expr(expr, BOUNDED_SYMBOLS, quantifier_bound=bound)
    xs = BOUNDED_SYMBOLS["xs"]
    full = z3.simplify(z3.substitute(bounded.exact, (xs, _seq_literal(list(range(bound))))))
    assert z3.is_true(full)
    longer = list(range(bound + 1))
    assert z3.is_false(z3.simplify(z3.substitute(bounded.exact, (xs, _seq_literal(longer)))))


@pytest.mark.parametrize(
    ("text", "position", "in_range"),
    [
        ("xs[0]", lambda xs: z3.IntVal(0), lambda xs: z3.IntVal(0) < z3.Length(xs)),
        ("xs[2]", lambda xs: z3.IntVal(2), lambda xs: z3.IntVal(2) < z3.Length(xs)),
        ("xs[-1]", lambda xs: z3.Length(xs) + -1, lambda xs: -z3.Length(xs) <= z3.IntVal(-1)),
    ],
)
def test_a_literal_index_is_encoded_without_the_sign_case_split(
    text: str,
    position: Callable[[z3.ExprRef], z3.ArithRef],
    in_range: Callable[[z3.ExprRef], z3.BoolRef],
) -> None:
    """Implementer request: `xs[0]` used to be `xs[If(0 >= 0, 0, len + 0)]` defined
    when `-len <= 0 < len`; the literal's sign selects one branch (same meaning)."""
    xs = BOUNDED_SYMBOLS["xs"]
    enc = encode_expr(parse_expression(text, BOUNDED_SCOPE, as_condition=False), BOUNDED_SYMBOLS)
    assert enc.value.eq(xs[position(xs)])
    assert enc.defined.eq(in_range(xs))
    unchanged = encode_expr(
        parse_expression("xs[a]", BOUNDED_SCOPE, as_condition=False), BOUNDED_SYMBOLS
    )
    a = BOUNDED_SYMBOLS["a"]
    assert unchanged.value.eq(xs[z3.If(a >= 0, a, z3.Length(xs) + a)])


# ---------------------------------------------------------------------------
# Regressions: the translated body is the one that runs (global rebinding,
# annotations, string literals, module metaprogramming), float disclosure
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "layout",
    [
        pytest.param(
            "def _install():\n    global inc\n    inc = _decrement\n\n{target}\n_install()\n",
            id="global-before-the-def",
        ),
        pytest.param(
            "def override(fn):\n    global inc\n    inc = fn\n    return fn\n\n{target}\n"
            "@override\ndef inc_fast(x: int) -> int:\n    return x - 1\n",
            id="registry-decorator",
        ),
    ],
)
def test_a_function_declared_global_anywhere_is_not_symbolic(layout: str) -> None:
    """ENG4-GLOBAL-REBIND-LINE: the `global` statement's line does not matter."""
    target = (
        "def _decrement(x: int) -> int:\n    return x - 1\n\n"
        "@ensures('result == x + 1')\ndef inc(x: int) -> int:\n    return x + 1\n"
    )
    module = "from custodes import ensures\n\n" + layout.format(target=target)
    impl = _implementation(module, "inc")
    spec = build_spec("inc", [Param(name="x", type=INT)], INT)
    result = translate_implementation(impl, spec, make_symbols(spec.params))
    assert not result.symbolic
    assert result.reason is not None
    global_line = module.splitlines().index("    global inc") + 1
    assert result.reason.startswith(f"line {impl.lineno}: ")
    assert f"declared `global` at line {global_line}" in result.reason


@pytest.mark.parametrize("name", ["K", "abs"])
def test_an_unreachable_bare_annotation_still_makes_the_name_local(name: str) -> None:
    """ENG4-BARE-ANNOTATION-LOCAL: `K: int` makes K local (PEP 526): reading it raises."""
    use = "x + K" if name == "K" else "abs(x)"
    source = f"def f(x: int) -> int:\n    return {use}\n    {name}: int\n"
    result, _ = translate_source(source, constants={"K": 5})
    assert not result.symbolic
    assert result.reason is not None
    assert result.reason.startswith("line 2: ")
    assert f"`{name}`" in result.reason


def test_whitespace_only_lines_in_string_literals_are_translated_as_written() -> None:
    """ENG4-DEDENT-LITERAL: the translated literal is the one Python runs."""
    module = (
        "from custodes import ensures\n\n"
        "@ensures('result == 4')\n"
        "def f(x: int) -> int:\n"
        '    s = """a\n'
        "    \n"
        'b"""\n'
        "    if s == 'a\\n\\nb':\n"
        "        return 4\n"
        "    return len(s)\n"
    )
    impl = _implementation(module, "f")
    spec = build_spec("f", [Param(name="x", type=INT)], INT)
    result = translate_implementation(impl, spec, make_symbols(spec.params))
    assert result.symbolic, result.reason
    assert result.value is not None
    prove(result.value == 8)  # len("a\n    \nb"), not 4


META_CASES = {
    "builtins-attribute": (
        "import builtins\n{fn}\nbuiltins.abs = lambda v: -1\n",
        "assigns `builtins.abs`",
    ),
    "code-swap": ("{fn}\ndef _g(x):\n    return x - 1\n\nf.__code__ = _g.__code__\n", "f.__code__"),
    "globals-write": ("K = 5\n{fn}\nglobals()['K'] = 7\n", "calls `globals()`"),
    "setattr-module": (
        "import sys\nK = 5\n{fn}\nsetattr(sys.modules[__name__], 'K', 7)\n",
        "calls `setattr()`",
    ),
    "dunder-builtins": (
        "import builtins\n__builtins__ = dict(vars(builtins), abs=lambda v: -1)\n{fn}",
        "`__builtins__`",
    ),
    "exec-in-a-function": (
        "{fn}\ndef _patch(code: str) -> None:\n    exec(code)\n",
        "calls `exec()`",
    ),
    "module-locals": ("locals()['K'] = 7\n{fn}", "calls `locals()`"),
}


@pytest.mark.parametrize("case", sorted(META_CASES))
def test_module_metaprogramming_makes_the_function_not_symbolic(case: str) -> None:
    """ENG4-MODULE-METAPROGRAMMING: code that may rebind names at run time."""
    layout, needle = META_CASES[case]
    fn = "\ndef f(x: int) -> int:\n    return abs(x) + 1\n"
    module = layout.format(fn=fn)
    impl = _implementation(module, "f")
    spec = build_spec("f", [Param(name="x", type=INT)], INT)
    result = translate_implementation(impl, spec, make_symbols(spec.params))
    assert not result.symbolic
    assert result.reason is not None
    assert needle in result.reason
    assert result.reason.startswith(f"line {impl.lineno}: the module ")


def test_module_dynamic_writes_are_not_literal_constants() -> None:
    scope = ModuleScope.from_source(
        "import sys\nK = 5\nJ = 6\nL = 7\nglobals()['K'] = 1\n"
        "setattr(sys.modules[__name__], 'J', 2)\nprint([n for n in globals()])\n"
    )
    assert scope.dynamic_writes == {"K", "J"}
    assert scope.writes_any_global is None
    anything = ModuleScope.from_source("K = 5\nglobals().update(K=6)\n")
    assert anything.writes_any_global == 2
    plain = ModuleScope.from_source("import sys\nK = 5\nprint(sys.argv)\n")
    assert plain.dynamic_code == ()
    assert plain.dynamic_writes == frozenset()


def test_a_discarded_float_expression_is_flagged_as_using_reals() -> None:
    """ENG4-UNDISCLOSED-FLOAT-OVERFLOW: no Real term survives, but floats were encoded."""
    for body in [
        "float(a)\n    return a",
        "half = a * 0.5\n    return a",
        "ratio = a / 2\n    return a",
    ]:
        result, _ = translate_source(f"def f(a: int) -> int:\n    {body}\n")
        assert result.symbolic, result.reason
        assert result.uses_reals, body
    plain, _ = translate_source("def f(a: int) -> int:\n    b = a * 2\n    return b\n")
    assert plain.symbolic
    assert not plain.uses_reals


def test_a_discarded_int_to_float_conversion_can_raise() -> None:
    """`float(a)` / `a * 0.5` raise OverflowError for |a| >= FLOAT_OVERFLOW, also unused."""
    for body in ["float(a)\n    return a", "half = a * 0.5\n    return a"]:
        result, inputs = translate_source(f"def f(a: int) -> int:\n    {body}\n")
        assert result.returns is not None
        a = inputs["a"]
        prove(result.returns == z3.And(a > -FLOAT_OVERFLOW, a < FLOAT_OVERFLOW))
