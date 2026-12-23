"""Tests for the safe ``ast`` -> typed SpecIR parser (:mod:`custodes.ir.parser`).

Covers every grammar construct and its inferred type, truthiness coercion in
condition position, ``**`` as a ``pow`` node, chained comparisons, bounded
quantifiers, ``result`` scoping, every rejection path (the exact error class:
:class:`UnsupportedExpressionError` for syntax outside the grammar,
:class:`SpecTypeError` for ill-typed input), annotations and signatures,
``build_spec``, and the source-tree ban on ``eval`` / ``exec``.

Regression tests for reported parser bugs are at the end of the module.
"""

from __future__ import annotations

import ast
import math
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, TypeAdapter

from custodes.errors import (
    EvaluationError,
    SpecParseError,
    SpecTypeError,
    UnsupportedExpressionError,
)
from custodes.ir.evaluator import evaluate
from custodes.ir.parser import (
    MAX_EXPRESSION_DEPTH,
    MAX_POW_EXPONENT,
    RESERVED_NAMES,
    ClauseSource,
    build_spec,
    params_from_arguments,
    parse_annotation,
    parse_annotation_text,
    parse_clause,
    parse_expr_node,
    parse_expression,
    parse_signature,
    truthy,
)
from custodes.ir.schema import (
    BOOL,
    INT,
    REAL,
    STR,
    BinOp,
    BoolOp,
    Call,
    ClauseKind,
    ClauseLanguage,
    Compare,
    Const,
    ConstValue,
    Expr,
    FunctionUnit,
    IfExp,
    LogicOp,
    Name,
    Param,
    Quantifier,
    SourceSpan,
    SpecMeta,
    Subscript,
    TypeInfo,
    UnaryOp,
    direct_children,
    free_names,
    seq_of,
)

SRC = Path(__file__).resolve().parents[1] / "src"

SCOPE: dict[str, TypeInfo] = {
    "a": INT,
    "b": INT,
    "c": INT,
    "n": INT,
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


def parse(text: str, *, cond: bool = False, constants: dict[str, ConstValue] | None = None) -> Expr:
    """Parse ``text`` against :data:`SCOPE` (value position unless ``cond``)."""
    return parse_expression(text, SCOPE, as_condition=cond, constants=constants)


def var(name: str) -> Name:
    """The IR of a reference to a name in :data:`SCOPE`."""
    return Name(type=SCOPE[name], id=name)


def lit(value: int) -> Const:
    """An ``int`` literal."""
    return Const(type=INT, value=value)


def ne_zero(expr: Expr) -> Compare:
    """The truthiness test ``expr != 0`` the parser inserts for an ``int``."""
    return Compare(type=BOOL, ops=["ne"], operands=[expr, lit(0)])


def nonempty(expr: Expr) -> Compare:
    """The truthiness test ``len(expr) != 0`` for a ``str`` or list."""
    return ne_zero(Call(type=INT, func="len", args=[expr]))


def unsupported(text: str, scope: dict[str, TypeInfo] | None = None) -> UnsupportedExpressionError:
    """Parse ``text`` and return the error; it must be exactly UnsupportedExpressionError."""
    with pytest.raises(UnsupportedExpressionError) as info:
        parse_expression(text, SCOPE if scope is None else scope)
    assert type(info.value) is UnsupportedExpressionError, info.value
    return info.value


def ill_typed(text: str, *, constants: dict[str, ConstValue] | None = None) -> SpecTypeError:
    """Parse ``text`` (value position) and return the SpecTypeError it must raise."""
    with pytest.raises(SpecTypeError) as info:
        parse(text, constants=constants)
    return info.value


# ---------------------------------------------------------------------------
# Literals and names
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("3", lit(3)),
        ("0", lit(0)),
        ("2.5", Const(type=REAL, value=2.5)),
        ("True", Const(type=BOOL, value=True)),
        ("False", Const(type=BOOL, value=False)),
        ("'hi'", Const(type=STR, value="hi")),
        ('""', Const(type=STR, value="")),
        ("-3", lit(-3)),
        ("-2.5", Const(type=REAL, value=-2.5)),
        ("-(-3)", lit(3)),
        ("+3", lit(3)),
        (str(10**30), lit(10**30)),
    ],
)
def test_literals(text: str, expected: Expr) -> None:
    assert parse(text) == expected


def test_bool_literal_is_bool_not_int() -> None:
    value = parse("True")
    assert value.type == BOOL
    assert isinstance(value, Const)
    assert type(value.value) is bool


def test_negative_zero_literal_keeps_its_sign() -> None:
    value = parse("-0.0")
    assert isinstance(value, Const)
    assert isinstance(value.value, float)
    assert math.copysign(1.0, value.value) == -1.0


@pytest.mark.parametrize("text", ["None", "b'x'", "1j", "...", "a if p else None"])
def test_unsupported_literals(text: str) -> None:
    unsupported(text)


@pytest.mark.parametrize("name", sorted(SCOPE))
def test_names_have_their_scope_type(name: str) -> None:
    assert parse(name) == Name(type=SCOPE[name], id=name)


@pytest.mark.parametrize(
    ("value", "kind"), [(10, INT), (2.5, REAL), (True, BOOL), ("abc", STR), (-1, INT)]
)
def test_module_constants_are_inlined(value: bool | int | float | str, kind: TypeInfo) -> None:
    assert parse("LIMIT", constants={"LIMIT": value}) == Const(type=kind, value=value)


def test_scope_names_take_precedence_over_constants() -> None:
    assert parse("a", constants={"a": 99}) == var("a")


def test_unknown_name_is_unsupported() -> None:
    error = unsupported("ghost + 1")
    assert "ghost" in str(error)


def test_result_outside_postconditions_is_unsupported() -> None:
    error = unsupported("result > 0")
    assert "postconditions" in str(error)


def test_result_is_an_ordinary_name_when_in_scope() -> None:
    expr = parse_expression("result + 1", {"result": INT}, as_condition=False)
    assert expr == BinOp(type=INT, op="add", left=Name(type=INT, id="result"), right=lit(1))


def test_reserved_names() -> None:
    assert {
        "result",
        "implies",
        "iff",
        "xor",
        "forall",
        "exists",
        "abs",
        "min",
        "max",
        "len",
        "int",
        "float",
        "bool",
    } == RESERVED_NAMES


# ---------------------------------------------------------------------------
# Arithmetic
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected_type"),
    [
        ("a + b", INT),
        ("a - b", INT),
        ("a * b", INT),
        ("a // b", INT),
        ("a % b", INT),
        ("a / b", REAL),
        ("a + x", REAL),
        ("x - a", REAL),
        ("x // a", REAL),
        ("x % y", REAL),
        ("x / y", REAL),
        ("s + t", STR),
        ("xs + ys", seq_of(INT)),
        ("fs + fs", seq_of(REAL)),
        ("-a", INT),
        ("-x", REAL),
        ("+x", REAL),
        ("(a + 1) * (b - 2) // 3 % 4", INT),
    ],
)
def test_arithmetic_types(text: str, expected_type: TypeInfo) -> None:
    assert parse(text).type == expected_type


@pytest.mark.parametrize(
    ("text", "op"),
    [
        ("a + b", "add"),
        ("a - b", "sub"),
        ("a * b", "mul"),
        ("a / b", "div"),
        ("a // b", "floordiv"),
        ("a % b", "mod"),
    ],
)
def test_binary_operator_structure(text: str, op: str) -> None:
    expr = parse(text)
    assert isinstance(expr, BinOp)
    assert (expr.op, expr.left, expr.right) == (op, var("a"), var("b"))


def test_unary_minus_on_a_name_is_a_neg_node() -> None:
    assert parse("-a") == UnaryOp(type=INT, op="neg", operand=var("a"))


def test_unary_plus_is_dropped() -> None:
    assert parse("+a") == var("a")


def test_mixed_operands_are_left_implicit() -> None:
    expr = parse("a + x")
    assert expr == BinOp(type=REAL, op="add", left=var("a"), right=var("x"))


@pytest.mark.parametrize(
    "text",
    [
        "s + a",
        "a + s",
        "xs + fs",
        "xs + s",
        "s * 3",
        "xs * 2",
        "s - t",
        "s / t",
        "p + 1",
        "p * q",
        "-s",
        "-p",
        "+s",
        "-xs",
        "-True",
    ],
)
def test_ill_typed_arithmetic(text: str) -> None:
    ill_typed(text)


@pytest.mark.parametrize("text", ["a << 1", "a >> 1", "a & b", "a | b", "a ^ b", "a @ b", "~a"])
def test_unsupported_operators(text: str) -> None:
    unsupported(text)


# ---------------------------------------------------------------------------
# `**` (a `pow` node with a literal exponent)
# ---------------------------------------------------------------------------


def _pow(base: Expr, exponent: int) -> BinOp:
    return BinOp(type=base.type, op="pow", left=base, right=lit(exponent))


def test_power_is_a_pow_node_with_the_literal_exponent() -> None:
    """``**`` stays a ``pow`` node: the evaluator must compute Python's ``**`` (ADR 0004).

    (Formerly desugared to repeated ``mul``, which rounds differently for floats and
    does not raise OverflowError where Python's float ``**`` does.)
    """
    assert parse("a ** 2") == _pow(var("a"), 2)
    assert parse("a ** 3") == _pow(var("a"), 3)
    assert parse("x ** 2") == _pow(var("x"), 2)
    assert parse("x ** 2").type == REAL


def test_power_one_is_the_base() -> None:
    assert parse("(a + b) ** 1") == parse("a + b")


def test_power_zero_keeps_its_base_and_has_the_base_type() -> None:
    assert parse("a ** 0") == _pow(var("a"), 0)
    assert parse("x ** 0") == _pow(var("x"), 0)
    assert evaluate(parse("a ** 0"), {"a": 7}) == 1
    value = evaluate(parse("x ** 0"), {"x": 2.5})
    assert value == 1.0
    assert type(value) is float


def test_power_up_to_the_maximum_exponent() -> None:
    expr = parse(f"a ** {MAX_POW_EXPONENT}")
    assert expr == _pow(var("a"), MAX_POW_EXPONENT)
    assert expr.type == INT
    assert evaluate(expr, {"a": 3}) == 3**MAX_POW_EXPONENT


@pytest.mark.parametrize(
    "text",
    [f"a ** {MAX_POW_EXPONENT + 1}", "a ** -1", "a ** b", "a ** 2.0", "a ** True", "a ** (1 + 1)"],
)
def test_power_needs_a_small_literal_int_exponent(text: str) -> None:
    error = unsupported(text)
    assert "**" in str(error)


@pytest.mark.parametrize("text", ["s ** 2", "p ** 2", "xs ** 2"])
def test_power_needs_a_numeric_base(text: str) -> None:
    ill_typed(text)


def test_power_zero_keeps_the_definedness_of_its_base() -> None:
    expr = parse("(a // b) ** 0 == 1", cond=True)
    assert free_names(expr) == {"a", "b"}


def test_float_power_matches_python_rounding() -> None:
    base = 6.888437030500963
    assert evaluate(parse("x ** 3"), {"x": base}) == base**3


def test_float_power_overflow_matches_python() -> None:
    with pytest.raises(OverflowError):
        _ = 1e200**2  # what Python does with the clause text
    with pytest.raises(EvaluationError):
        evaluate(parse("x ** 2 > 0", cond=True), {"x": 1e200})


# ---------------------------------------------------------------------------
# Comparisons
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "op"),
    [
        ("a == b", "eq"),
        ("a != b", "ne"),
        ("a < b", "lt"),
        ("a <= b", "le"),
        ("a > b", "gt"),
        ("a >= b", "ge"),
    ],
)
def test_comparison_operators(text: str, op: str) -> None:
    assert parse(text) == Compare(type=BOOL, ops=[op], operands=[var("a"), var("b")])


def test_membership_operators() -> None:
    assert parse("a in xs") == Compare(type=BOOL, ops=["in"], operands=[var("a"), var("xs")])
    assert parse("a not in xs") == Compare(type=BOOL, ops=["notin"], operands=[var("a"), var("xs")])


def test_chained_comparison_keeps_every_operand_once() -> None:
    expected = Compare(type=BOOL, ops=["le", "lt"], operands=[lit(0), var("a"), var("n")])
    assert parse("0 <= a < n") == expected


def test_long_chain() -> None:
    expr = parse("a < b <= c == n != 0 > -5")
    assert isinstance(expr, Compare)
    assert expr.ops == ["lt", "le", "eq", "ne", "gt"]
    assert len(expr.operands) == 6


@pytest.mark.parametrize(
    "text",
    [
        "a < x",
        "x == a",
        "s < t",
        "s == t",
        "'a' < 'b' < s",
        "p == q",
        "p != True",
        "xs == ys",
        "fs != fs",
        "t in s",
        "t not in s",
        "s in ss",
        "p in bs",
        "x in fs",
    ],
)
def test_well_typed_comparisons(text: str) -> None:
    assert parse(text).type == BOOL


@pytest.mark.parametrize(
    "text",
    [
        "a == s",
        "a == p",
        "p < q",
        "xs < ys",
        "a < p",
        "a in fs",
        "x in xs",
        "xs in xs",
        "a in s",
        "s in xs",
        "xs == fs",
        "0 < a < s",
        "a < b < p",
    ],
)
def test_ill_typed_comparisons(text: str) -> None:
    ill_typed(text)


@pytest.mark.parametrize("text", ["a is b", "a is not b", "p is True"])
def test_identity_comparisons_are_unsupported(text: str) -> None:
    unsupported(text)


# ---------------------------------------------------------------------------
# Boolean logic and truthiness
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("a", ne_zero(var("a"))),
        ("x", Compare(type=BOOL, ops=["ne"], operands=[var("x"), Const(type=REAL, value=0.0)])),
        ("s", nonempty(var("s"))),
        ("xs", nonempty(var("xs"))),
        ("p", var("p")),
        ("a > 0", Compare(type=BOOL, ops=["gt"], operands=[var("a"), lit(0)])),
    ],
)
def test_truthiness_in_condition_position(text: str, expected: Expr) -> None:
    assert parse(text, cond=True) == expected


@pytest.mark.parametrize(("text", "expected_type"), [("a", INT), ("s", STR), ("xs", seq_of(INT))])
def test_value_position_keeps_the_natural_type(text: str, expected_type: TypeInfo) -> None:
    assert parse(text).type == expected_type


def test_parse_expression_defaults_to_condition_position() -> None:
    assert parse_expression("a", SCOPE) == ne_zero(var("a"))


def test_and_or_in_condition_position_coerce_their_operands() -> None:
    assert parse("a and b", cond=True) == BoolOp(
        type=BOOL, op="and", values=[ne_zero(var("a")), ne_zero(var("b"))]
    )
    assert parse("a or s", cond=True) == BoolOp(
        type=BOOL, op="or", values=[ne_zero(var("a")), nonempty(var("s"))]
    )


def test_and_or_in_value_position_need_bool_operands() -> None:
    assert parse("p and q") == BoolOp(type=BOOL, op="and", values=[var("p"), var("q")])
    error = ill_typed("a and b")
    assert "bool" in str(error)
    ill_typed("(a or b) + 1")


def test_and_or_flatten_like_python() -> None:
    expr = parse("p and q and a > 0")
    assert isinstance(expr, BoolOp)
    assert len(expr.values) == 3


def test_not_always_coerces_its_operand() -> None:
    expected = UnaryOp(type=BOOL, op="not", operand=ne_zero(var("a")))
    assert parse("not a") == expected
    assert parse("not a", cond=True) == expected
    assert parse("not p") == UnaryOp(type=BOOL, op="not", operand=var("p"))
    assert parse("not xs") == UnaryOp(type=BOOL, op="not", operand=nonempty(var("xs")))


def test_nested_condition_coercion() -> None:
    expected = BoolOp(
        type=BOOL,
        op="and",
        values=[
            BoolOp(type=BOOL, op="or", values=[ne_zero(var("a")), ne_zero(var("b"))]),
            UnaryOp(type=BOOL, op="not", operand=nonempty(var("s"))),
        ],
    )
    assert parse("(a or b) and not s", cond=True) == expected


@pytest.mark.parametrize("op", ["implies", "iff", "xor"])
def test_logic_functions_coerce_their_operands(op: str) -> None:
    assert parse(f"{op}(a, s)") == LogicOp(
        type=BOOL,
        op=op,
        left=ne_zero(var("a")),
        right=nonempty(var("s")),
    )


@pytest.mark.parametrize("text", ["implies(p)", "iff(p, q, p)", "xor()"])
def test_logic_functions_take_two_arguments(text: str) -> None:
    ill_typed(text)


def test_bool_builtin_is_truthiness() -> None:
    assert parse("bool(a)") == ne_zero(var("a"))
    assert parse("bool(p)") == var("p")
    assert parse("bool(xs)") == nonempty(var("xs"))
    assert parse("bool(x)").type == BOOL


def test_truthy_is_identity_on_bool() -> None:
    node = var("p")
    assert truthy(node) is node
    assert truthy(var("ss")) == nonempty(var("ss"))


# ---------------------------------------------------------------------------
# Conditional expressions
# ---------------------------------------------------------------------------


def test_ifexp_condition_uses_truthiness() -> None:
    expected = IfExp(type=INT, cond=ne_zero(var("a")), body=var("b"), orelse=var("c"))
    assert parse("b if a else c") == expected


@pytest.mark.parametrize(
    ("text", "expected_type"),
    [
        ("a if p else b", INT),
        ("a if p else x", REAL),
        ("x if p else a", REAL),
        ("s if p else t", STR),
        ("xs if p else ys", seq_of(INT)),
        ("p if q else p", BOOL),
        ("p if q else a > 0", BOOL),
    ],
)
def test_ifexp_types(text: str, expected_type: TypeInfo) -> None:
    assert parse(text).type == expected_type


@pytest.mark.parametrize("text", ["a if p else s", "xs if p else fs", "p if q else a"])
def test_ifexp_branches_must_have_compatible_types(text: str) -> None:
    ill_typed(text)


def test_ifexp_in_condition_position_is_coerced_as_a_whole() -> None:
    expr = parse("a if p else b", cond=True)
    assert expr == ne_zero(IfExp(type=INT, cond=var("p"), body=var("a"), orelse=var("b")))


# ---------------------------------------------------------------------------
# Built-in calls
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("abs(a)", Call(type=INT, func="abs", args=[var("a")])),
        ("abs(x)", Call(type=REAL, func="abs", args=[var("x")])),
        ("min(a, b)", Call(type=INT, func="min", args=[var("a"), var("b")])),
        ("max(a, b, c)", Call(type=INT, func="max", args=[var("a"), var("b"), var("c")])),
        ("min(a, x)", Call(type=REAL, func="min", args=[var("a"), var("x")])),
        ("len(s)", Call(type=INT, func="len", args=[var("s")])),
        ("len(xs)", Call(type=INT, func="len", args=[var("xs")])),
        ("int(x)", Call(type=INT, func="int", args=[var("x")])),
        ("float(a)", Call(type=REAL, func="float", args=[var("a")])),
        ("int(a)", var("a")),
        # CS-1: `float(x)` stays a conversion even for a float-declared name, which may
        # hold a native int (rounded beyond 2**53, OverflowError from about 2**1024).
        ("float(x)", Call(type=REAL, func="float", args=[var("x")])),
        ("float(2.5)", Const(type=REAL, value=2.5)),
    ],
)
def test_builtin_calls(text: str, expected: Expr) -> None:
    assert parse(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "abs(s)",
        "abs(p)",
        "abs(a, b)",
        "abs()",
        "min(a)",
        "max()",
        "min(a, s)",
        "max(p, q)",
        "len(a)",
        "len(p)",
        "len(s, t)",
        "int(s)",
        "int(p)",
        "int(a, b)",
        "float(s)",
        "float(xs)",
        "bool(a, b)",
        "bool()",
    ],
)
def test_ill_typed_builtin_calls(text: str) -> None:
    ill_typed(text)


@pytest.mark.parametrize(
    "text",
    [
        "foo(a)",
        "sum(xs)",
        "sorted(xs)",
        "print(a)",
        "open('f')",
        "getattr(a, 'real')",
        "eval('1')",
        "exec('a = 1')",
        "__import__('os')",
        "math.floor(x)",
        "s.upper()",
        "a(1)",
        "abs(a)(1)",
        "(lambda: 1)()",
        "min(a, b, key=abs)",
        "min(*xs)",
        "forall('k', 0, n, body=p)",
    ],
)
def test_unsupported_calls(text: str) -> None:
    unsupported(text)


# ---------------------------------------------------------------------------
# Subscripts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("xs[0]", Subscript(type=INT, value=var("xs"), index=lit(0))),
        ("fs[a]", Subscript(type=REAL, value=var("fs"), index=var("a"))),
        ("bs[-1]", Subscript(type=BOOL, value=var("bs"), index=lit(-1))),
        ("ss[a]", Subscript(type=STR, value=var("ss"), index=var("a"))),
        ("s[a]", Subscript(type=STR, value=var("s"), index=var("a"))),
    ],
)
def test_subscripts(text: str, expected: Expr) -> None:
    assert parse(text) == expected


def test_subscript_with_computed_index_and_value() -> None:
    expr = parse("(xs + ys)[len(xs) - 1]")
    assert isinstance(expr, Subscript)
    assert expr.type == INT
    assert expr.index.type == INT


@pytest.mark.parametrize("text", ["xs[x]", "xs[p]", "xs[s]", "a[0]", "p[0]", "x[0]"])
def test_ill_typed_subscripts(text: str) -> None:
    ill_typed(text)


@pytest.mark.parametrize("text", ["xs[1:2]", "xs[:]", "s[::-1]", "xs[a, b]"])
def test_slices_and_tuple_indices_are_unsupported(text: str) -> None:
    unsupported(text)


# ---------------------------------------------------------------------------
# Quantifiers
# ---------------------------------------------------------------------------


def test_forall_structure() -> None:
    k = Name(type=INT, id="k")
    expected = Quantifier(
        type=BOOL,
        kind="forall",
        var="k",
        lo=lit(0),
        hi=var("n"),
        body=Compare(
            type=BOOL,
            ops=["gt"],
            operands=[Subscript(type=INT, value=var("xs"), index=k), lit(0)],
        ),
    )
    assert parse('forall("k", 0, n, xs[k] > 0)') == expected


def test_exists_structure_and_expression_bounds() -> None:
    expr = parse("exists('k', a - 1, len(xs), xs[k] == a)")
    assert isinstance(expr, Quantifier)
    assert expr.kind == "exists"
    assert expr.lo.type == INT
    assert expr.hi == Call(type=INT, func="len", args=[var("xs")])


def test_quantifier_body_is_in_condition_position() -> None:
    expr = parse('forall("k", 0, n, k)')
    assert isinstance(expr, Quantifier)
    assert expr.body == ne_zero(Name(type=INT, id="k"))


def test_quantifier_variable_is_an_int() -> None:
    assert parse('exists("k", 0, len(s), s[k] == "a")').type == BOOL
    ill_typed('exists("k", 0, n, k == "a")')


def test_nested_quantifiers_with_distinct_variables() -> None:
    expr = parse('forall("k", 0, n, exists("j", 0, n, xs[j] == xs[k] + 1))')
    assert free_names(expr) == {"n", "xs"}


@pytest.mark.parametrize(
    "text",
    [
        'forall("a", 0, n, p)',  # parameter
        'forall("result", 0, n, p)',  # reserved
        'forall("len", 0, n, p)',
        'forall("implies", 0, n, p)',
        'exists("forall", 0, n, p)',
        'forall("k", 0, n, exists("k", 0, n, p))',  # nested shadowing
    ],
)
def test_quantifier_variable_must_not_shadow(text: str) -> None:
    error = ill_typed(text)
    assert "shadows" in str(error)


def test_quantifier_variable_binds_its_own_name_over_a_module_constant() -> None:
    """REG-CS2-SHADOW-DIVERGENCE: as in ``all(... for K in range(...))``, the quantifier's
    ``K`` is its own inside the body, and the module constant ``K`` is read outside it.

    This replaces a test that required a ``shadows`` error: the runtime check ignores
    globals named like quantifier variables (CS-2), so the static reading follows it
    and both read the contract the way Python does.
    """
    expr = parse('forall("K", 0, K, xs[K] <= K + n)', constants={"K": 3})
    assert isinstance(expr, Quantifier)
    assert expr.var == "K"
    assert free_names(expr) == {"n", "xs"}
    assert expr.hi == Const(type=INT, value=3)
    assert evaluate(expr, {"n": 0, "xs": [0, 1, 2]}) is True
    assert evaluate(expr, {"n": 0, "xs": [0, 1, 3]}) is False


@pytest.mark.parametrize(
    "text",
    [
        "forall(k, 0, n, p)",
        "forall(1, 0, n, p)",
        'forall("1k", 0, n, p)',
        'forall("for", 0, n, p)',
        'forall("None", 0, n, p)',
        'forall("", 0, n, p)',
        'forall("k j", 0, n, p)',
    ],
)
def test_quantifier_variable_must_be_a_string_literal_identifier(text: str) -> None:
    ill_typed(text)


@pytest.mark.parametrize(
    "text",
    [
        'forall("k", 0, x, p)',
        'forall("k", 0.0, n, p)',
        'exists("k", p, n, p)',
        'forall("k", 0, s, p)',
    ],
)
def test_quantifier_bounds_must_be_int(text: str) -> None:
    ill_typed(text)


@pytest.mark.parametrize("text", ['forall("k", 0, n)', 'exists("k", 0, n, p, q)', "forall()"])
def test_quantifier_takes_four_arguments(text: str) -> None:
    ill_typed(text)


def test_quantifier_variable_is_not_visible_outside_its_body() -> None:
    unsupported('forall("k", 0, n, k >= 0) and k > 0')
    unsupported('forall("k", 0, k, p)')


def test_quantifier_variable_can_be_reused_by_a_sibling_quantifier() -> None:
    expr = parse('forall("k", 0, n, k >= 0) and exists("k", 0, n, k == 0)')
    assert free_names(expr) == {"n"}


# ---------------------------------------------------------------------------
# Rejections and error details
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["", "   ", "a +", "a = 1", "a; b", "x > 0\nand y > 0", "def f(): pass", "import os", "*xs"],
)
def test_syntax_errors_are_unsupported(text: str) -> None:
    error = unsupported(text)
    assert "syntax" in str(error)
    assert error.source == text


@pytest.mark.parametrize(
    "text",
    [
        "lambda: 1",
        "[1, 2]",
        "(1, 2)",
        "{1: 2}",
        "{1}",
        "[k for k in xs]",
        "(k for k in xs)",
        "{k for k in xs}",
        "{k: k for k in xs}",
        "x.real",
        "(z := 1)",
        "f'{a}'",
        "await a",
        "(yield)",
    ],
)
def test_non_grammar_nodes_are_unsupported(text: str) -> None:
    unsupported(text)


def test_unsupported_error_carries_node_details() -> None:
    error = unsupported("a + [1]")
    assert error.node_type == "List"
    assert error.col_offset == 4
    assert error.source == "a + [1]"


def test_type_error_carries_node_details() -> None:
    error = ill_typed("a + s")
    assert isinstance(error, UnsupportedExpressionError)
    assert error.node_type == "BinOp"
    assert error.col_offset == 0
    assert error.source == "a + s"


def test_surrounding_whitespace_and_comments_are_ignored() -> None:
    assert parse("  a > 0  ") == parse("a > 0")
    assert parse("a > 0  # comment") == parse("a > 0")
    assert parse("(a > 0\n and b > 0)") == parse("a > 0 and b > 0")


def test_syntax_error_column_is_zero_based() -> None:
    assert unsupported("a $ b").col_offset == 2


def test_error_column_is_relative_to_the_original_source() -> None:
    error = ill_typed("  a + s")
    assert error.source == "  a + s"
    assert error.col_offset == 2


def test_long_expression_does_not_raise_recursion_error() -> None:
    text = " + ".join(["a"] * 2000)
    try:
        expr = parse(text)
    except UnsupportedExpressionError:
        return
    assert expr.type == INT


# ---------------------------------------------------------------------------
# parse_expr_node, determinism, serialisation
# ---------------------------------------------------------------------------


def test_parse_expr_node_defaults_to_value_position() -> None:
    node = ast.parse("a", mode="eval").body
    assert parse_expr_node(node, SCOPE) == var("a")
    assert parse_expr_node(node, SCOPE, as_condition=True) == ne_zero(var("a"))


def test_parse_expr_node_reports_the_unparsed_source() -> None:
    node = ast.parse("(a  +   s)", mode="eval").body
    with pytest.raises(SpecTypeError) as info:
        parse_expr_node(node, SCOPE)
    assert info.value.source == "a + s"


def test_parse_expr_node_accepts_constants() -> None:
    node = ast.parse("a < LIMIT", mode="eval").body
    expr = parse_expr_node(node, SCOPE, constants={"LIMIT": 5})
    assert expr == Compare(type=BOOL, ops=["lt"], operands=[var("a"), lit(5)])


COMPLEX_TEXT = (
    "implies(0 <= a < len(xs), forall('k', 0, a, xs[k] <= xs[a])) and "
    "(abs(x) / 2 if p else -x ** 2) >= min(a, b) // 3 % 2 and s[0] in t and not ss"
)


def test_parsing_is_deterministic() -> None:
    assert parse(COMPLEX_TEXT, cond=True) == parse(COMPLEX_TEXT, cond=True)


def test_ir_round_trips_through_json() -> None:
    expr = parse(COMPLEX_TEXT, cond=True)
    adapter: TypeAdapter[Expr] = TypeAdapter(Expr)
    assert adapter.validate_json(adapter.dump_json(expr)) == expr


# ---------------------------------------------------------------------------
# Annotations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("int", INT),
        ("float", REAL),
        ("bool", BOOL),
        ("str", STR),
        ("list[int]", seq_of(INT)),
        ("list[float]", seq_of(REAL)),
        ("list[bool]", seq_of(BOOL)),
        ("list[str]", seq_of(STR)),
        ("List[int]", seq_of(INT)),
        ("typing.List[str]", seq_of(STR)),
        ("'int'", INT),
        ("list['float']", seq_of(REAL)),
        ("'list[bool]'", seq_of(BOOL)),
        ("  int  ", INT),
    ],
)
def test_parse_annotation_text(text: str, expected: TypeInfo) -> None:
    assert parse_annotation_text(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "list[list[int]]",
        "List[list[int]]",
        "dict[str, int]",
        "list",
        "tuple[int]",
        "set[int]",
        "list[int, int]",
        "Optional[int]",
        "int | None",
        "None",
        "Any",
        "complex",
        "list[",
        "",
    ],
)
def test_unsupported_annotations(text: str) -> None:
    with pytest.raises(UnsupportedExpressionError):
        parse_annotation_text(text, context="parameter `v`")


def test_nested_list_error_mentions_nesting() -> None:
    with pytest.raises(UnsupportedExpressionError, match="nested"):
        parse_annotation_text("list[list[int]]")


def test_parse_annotation_of_nodes() -> None:
    assert parse_annotation(ast.parse("list[int]", mode="eval").body) == seq_of(INT)
    assert parse_annotation(ast.Name(id="float")) == REAL


def test_missing_annotation_names_the_context() -> None:
    with pytest.raises(
        UnsupportedExpressionError, match="missing type annotation for parameter `v`"
    ):
        parse_annotation(None, context="parameter `v`")


# ---------------------------------------------------------------------------
# Parameters and signatures
# ---------------------------------------------------------------------------


def _arguments(signature: str) -> ast.arguments:
    fn = ast.parse(f"def f({signature}): pass").body[0]
    assert isinstance(fn, ast.FunctionDef)
    return fn.args


def test_params_from_arguments() -> None:
    params = params_from_arguments(
        _arguments("a: int, xs: list[float], s: 'str'"), function_name="f"
    )
    assert params == [
        Param(name="a", type=INT),
        Param(name="xs", type=seq_of(REAL)),
        Param(name="s", type=STR),
    ]


def test_params_with_defaults_are_accepted() -> None:
    assert params_from_arguments(_arguments("a: int = 3"), function_name="f") == [
        Param(name="a", type=INT)
    ]


@pytest.mark.parametrize(
    "signature",
    [
        "*args: int",
        "**kwargs: int",
        "a: int, *, b: int",
        "a: int, /, b: int",
        "a",
        "a: int, b",
        "a: dict",
        "result: int",
        "len: int",
        "forall: int",
        "implies: int",
        "bool: int",
    ],
)
def test_unsupported_parameters(signature: str) -> None:
    with pytest.raises(UnsupportedExpressionError, match=r"withdraw|parameter"):
        params_from_arguments(_arguments(signature), function_name="withdraw")


@pytest.mark.parametrize(
    "text",
    [
        "def withdraw(balance: int, amount: int) -> int",
        "withdraw(balance: int, amount: int) -> int",
        "def withdraw(balance: int, amount: int) -> int:",
        "  def withdraw(balance: int, amount: int) -> int :  ",
    ],
)
def test_parse_signature(text: str) -> None:
    assert parse_signature(text) == (
        "withdraw",
        [Param(name="balance", type=INT), Param(name="amount", type=INT)],
        INT,
    )


def test_parse_signature_types() -> None:
    assert parse_signature("def g() -> str") == ("g", [], STR)
    assert parse_signature("h(x: float) -> list[float]") == (
        "h",
        [Param(name="x", type=REAL)],
        seq_of(REAL),
    )
    assert parse_signature("k(a: 'int') -> 'list[bool]'") == (
        "k",
        [Param(name="a", type=INT)],
        seq_of(BOOL),
    )


@pytest.mark.parametrize(
    "text",
    [
        "def f(a: int)",
        "def f(a) -> int",
        "def f(*a: int) -> int",
        "def f(result: int) -> int",
        "def f(a: int -> int",
        "def f(a: int) -> None",
        "def f(a: dict) -> int",
        "async def f() -> int",
        "class X",
        "not a signature",
        "",
    ],
)
def test_invalid_signatures(text: str) -> None:
    with pytest.raises(UnsupportedExpressionError):
        parse_signature(text)


def test_parse_signature_rejects_duplicate_parameters() -> None:
    with pytest.raises(UnsupportedExpressionError):
        parse_signature("def f(a: int, a: int) -> int")


def test_parsing_never_executes_code(tmp_path: Path) -> None:
    marker = tmp_path / "executed"
    payload = f"open({str(marker)!r}, 'w')"
    parse_signature(f"def f(a: int = {payload}) -> int")
    with pytest.raises(UnsupportedExpressionError):
        parse_expression(payload, SCOPE)
    with pytest.raises(UnsupportedExpressionError):
        parse_annotation_text(payload)
    assert not marker.exists()


# ---------------------------------------------------------------------------
# Clauses and specs
# ---------------------------------------------------------------------------

PARAMS = [Param(name="a", type=INT), Param(name="xs", type=seq_of(INT)), Param(name="x", type=REAL)]


def test_parse_clause_kinds_and_result_scope() -> None:
    pre = parse_clause("a > 0", ClauseKind.REQUIRES, PARAMS, INT)
    assert pre.kind is ClauseKind.REQUIRES
    assert pre.language is ClauseLanguage.PYTHON
    with pytest.raises(UnsupportedExpressionError, match="postconditions"):
        parse_clause("result > 0", ClauseKind.REQUIRES, PARAMS, INT)
    post = parse_clause("len(result) == len(xs)", ClauseKind.ENSURES, PARAMS, seq_of(INT))
    assert free_names(post.expr) == {"result", "xs"}  # type: ignore[arg-type]
    inv = parse_clause("result >= 0", ClauseKind.INVARIANT, PARAMS, REAL)
    assert inv.expr == Compare(
        type=BOOL, ops=["ge"], operands=[Name(type=REAL, id="result"), lit(0)]
    )


def test_parse_clause_is_always_bool_and_keeps_source_and_location() -> None:
    location = SourceSpan(path="m.py", line=7, column=4)
    clause = parse_clause("  result  ", ClauseKind.ENSURES, PARAMS, INT, location=location)
    assert clause.source == "result"
    assert clause.location == location
    assert clause.expr == ne_zero(Name(type=INT, id="result"))
    assert clause.label is None


def test_build_spec_orders_clauses_and_turns_invariants_into_postconditions() -> None:
    spec = build_spec(
        "f",
        PARAMS,
        INT,
        requires=["a > 0", ClauseSource("len(xs) > 0", SourceSpan(path="m.py", line=2))],
        ensures=["result >= a"],
        invariants=["result != 0", "result < 100"],
    )
    assert [c.source for c in spec.preconditions] == ["a > 0", "len(xs) > 0"]
    assert all(c.kind is ClauseKind.REQUIRES for c in spec.preconditions)
    assert spec.preconditions[1].location == SourceSpan(path="m.py", line=2)
    assert [(c.kind, c.source) for c in spec.postconditions] == [
        (ClauseKind.ENSURES, "result >= a"),
        (ClauseKind.INVARIANT, "result != 0"),
        (ClauseKind.INVARIANT, "result < 100"),
    ]
    assert all(c.expr is not None and c.expr.type == BOOL for c in spec.postconditions)
    assert spec.name == "f"
    assert spec.params == PARAMS
    assert spec.return_type == INT
    assert spec.meta == SpecMeta()


def test_build_spec_with_no_clauses() -> None:
    spec = build_spec("g", [], BOOL)
    assert spec.preconditions == []
    assert spec.postconditions == []


def test_build_spec_inlines_constants_and_keeps_meta_and_location() -> None:
    meta = SpecMeta(nondeterministic=True, domain_bounds={"a": (0, 10)})
    location = SourceSpan(path="m.py", line=1)
    spec = build_spec(
        "f",
        PARAMS,
        INT,
        requires=["a <= LIMIT"],
        constants={"LIMIT": 9},
        meta=meta,
        location=location,
    )
    assert spec.preconditions[0].expr == Compare(type=BOOL, ops=["le"], operands=[var("a"), lit(9)])
    assert spec.meta == meta
    assert spec.location == location


def test_build_spec_accepts_a_single_point_domain() -> None:
    spec = build_spec("f", PARAMS, INT, meta=SpecMeta(domain_bounds={"a": (3, 3)}))
    assert spec.meta.domain_bounds == {"a": (3, 3)}


def test_build_spec_reports_float_abstraction() -> None:
    assert build_spec("f", PARAMS, INT).uses_real_abstraction is True
    ints = [Param(name="a", type=INT)]
    assert build_spec("f", ints, INT).uses_real_abstraction is False
    assert build_spec("f", ints, INT, ensures=["result / 2 > a"]).uses_real_abstraction is True


def test_build_spec_reports_string_abstraction() -> None:
    ints = [Param(name="a", type=INT)]
    assert build_spec("f", ints, INT).uses_string_abstraction is False
    assert build_spec("f", [Param(name="s", type=STR)], INT).uses_string_abstraction is True
    words = [Param(name="w", type=seq_of(STR))]
    assert build_spec("f", words, INT).uses_string_abstraction is True
    assert build_spec("f", ints, STR).uses_string_abstraction is True
    with_literal = build_spec("f", ints, INT, ensures=['result == a + len("ab")'])
    assert with_literal.uses_string_abstraction is True
    assert build_spec("f", ints, INT, ensures=["result / 2 > a"]).uses_string_abstraction is False


@pytest.mark.parametrize(
    "bounds",
    [
        {"missing": (0, 1)},  # not a parameter
        {"x": (0, 1)},  # float parameter
        {"xs": (0, 1)},  # list parameter
        {"a": (5, 1)},  # lo > hi
    ],
)
def test_build_spec_validates_domain_bounds(bounds: dict[str, tuple[int, int]]) -> None:
    with pytest.raises(SpecParseError, match="domain_bounds"):
        build_spec("f", PARAMS, INT, meta=SpecMeta(domain_bounds=bounds))


def test_build_spec_rejects_bool_parameter_bounds() -> None:
    with pytest.raises(SpecParseError, match="domain_bounds"):
        build_spec(
            "f", [Param(name="p", type=BOOL)], INT, meta=SpecMeta(domain_bounds={"p": (0, 1)})
        )


def test_build_spec_rejects_duplicate_parameter_names() -> None:
    with pytest.raises(SpecParseError, match="duplicate"):
        build_spec("f", [Param(name="a", type=INT), Param(name="a", type=REAL)], INT)


@pytest.mark.parametrize("name", ["result", "len", "forall", "implies", "bool"])
def test_build_spec_rejects_reserved_parameter_names(name: str) -> None:
    with pytest.raises(SpecParseError, match="reserved"):
        build_spec("f", [Param(name=name, type=INT)], INT)


def test_build_spec_propagates_clause_errors() -> None:
    with pytest.raises(UnsupportedExpressionError, match="postconditions"):
        build_spec("f", PARAMS, INT, requires=["result > 0"])
    with pytest.raises(SpecTypeError):
        build_spec("f", PARAMS, INT, ensures=["result + xs > 0"])
    with pytest.raises(UnsupportedExpressionError):
        build_spec("f", PARAMS, INT, invariants=["result is None"])


def test_build_spec_docstring_example() -> None:
    spec = build_spec("inc", [Param(name="x", type=INT)], INT, ensures=["result == x + 1"])
    assert len(spec.postconditions) == 1


# ---------------------------------------------------------------------------
# No eval / exec anywhere in src/
# ---------------------------------------------------------------------------

_BANNED = frozenset({"eval", "exec"})


def dynamic_exec_calls(source: str, filename: str = "<string>") -> list[str]:
    """Return ``file:line`` of every call to ``eval``/``exec`` (bare or via ``builtins``)."""
    hits: list[str] = []
    for node in ast.walk(ast.parse(source, filename=filename)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        bare = isinstance(func, ast.Name) and func.id in _BANNED
        via_builtins = (
            isinstance(func, ast.Attribute)
            and func.attr in _BANNED
            and isinstance(func.value, ast.Name)
            and func.value.id in ("builtins", "__builtins__")
        )
        if bare or via_builtins:
            hits.append(f"{filename}:{node.lineno}")
    return hits


def test_scanner_detects_eval_and_exec_but_not_methods_named_eval() -> None:
    assert len(dynamic_exec_calls("eval('1')\nexec('x = 1')\nbuiltins.eval('2')")) == 3
    assert dynamic_exec_calls("model.eval(x, model_completion=True)") == []


def test_no_eval_or_exec_in_src() -> None:
    files = sorted(SRC.rglob("*.py"))
    assert SRC / "custodes" / "ir" / "parser.py" in files
    hits = [
        hit
        for path in files
        for hit in dynamic_exec_calls(path.read_text(encoding="utf-8"), str(path))
    ]
    assert hits == []


# ---------------------------------------------------------------------------
# Regressions: float `**`, hostile text, fixed nesting limit, NFKC quantifier
# variables, error columns
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("base", [6.888437030500963, 5.046868558173903, 5.159088058806049])
@pytest.mark.parametrize("exponent", [2, 3, 4, 5, 7, 16])
def test_float_power_is_python_pow(base: float, exponent: int) -> None:
    assert evaluate(parse(f"x ** {exponent}"), {"x": base}) == base**exponent


def test_int_power_is_exact() -> None:
    assert evaluate(parse("a ** 16"), {"a": -12345}) == (-12345) ** 16


def test_float_power_overflow_makes_the_clause_raise_as_in_python() -> None:
    with pytest.raises(EvaluationError, match="OverflowError"):
        evaluate(parse("x ** 2 > 0.0", cond=True), {"x": 1e200})
    with pytest.raises(EvaluationError, match="OverflowError"):
        evaluate(parse("x ** 3", cond=False), {"x": -1e200})


HOSTILE_TEXTS = [
    pytest.param("-" * 7000 + "a > 0", id="deep-unary-7000"),
    pytest.param("not " * 50000 + "p", id="deep-not-50000"),
    pytest.param("(" * 300 + "a" + ")" * 300, id="too-many-parentheses"),
    pytest.param("a > 0 or '\ud800' == 'a'", id="lone-surrogate"),
    pytest.param("a > 0\x00", id="null-byte"),
]


@pytest.mark.parametrize("text", HOSTILE_TEXTS)
def test_hostile_expression_text_raises_unsupported_expression_error(text: str) -> None:
    with pytest.raises(UnsupportedExpressionError):
        parse_expression(text, SCOPE)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("-" * 3000 + "int", id="deep-3000"),
        pytest.param("-" * 7000 + "int", id="deep-7000"),
        pytest.param("'\ud800'", id="lone-surrogate"),
        pytest.param("int\x00", id="null-byte"),
        pytest.param("list[" * 200 + "int" + "]" * 200, id="deep-subscripts"),
    ],
)
def test_hostile_annotation_text_raises_unsupported_expression_error(text: str) -> None:
    with pytest.raises(UnsupportedExpressionError):
        parse_annotation_text(text)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("def f(x: " + "-" * 7000 + "int) -> int", id="deep-annotation"),
        pytest.param("def f(x: " + "-" * 900 + "int) -> int", id="deep-annotation-900"),
        pytest.param("def f(x: int) -> int  # \ud800", id="lone-surrogate"),
        pytest.param("def f(x: int) -> int\x00", id="null-byte"),
    ],
)
def test_hostile_signature_text_raises_unsupported_expression_error(text: str) -> None:
    with pytest.raises(UnsupportedExpressionError):
        parse_signature(text)


def _nested(depth: int, shape: str) -> str:
    """An expression of exactly ``depth`` IR levels with the given shape."""
    if shape == "sum":
        return " + ".join(["a"] * depth)  # Name leaf + (depth - 1) BinOps
    if shape == "compare":  # `a == 0` is two levels (Compare, Name)
        text = "a == 0"
        for _ in range(depth - 2):
            text = f"({text}) == p"
        return text
    if shape == "boolop":  # `p` is one level; each wrap adds a BoolOp
        text = "p"
        for level in range(depth - 1):
            text = f"(p {'and' if level % 2 else 'or'} ({text}))"
        return text
    if shape == "ifexp":
        text = "a"
        for _ in range(depth - 1):
            text = f"({text} if p else b)"
        return text
    raise AssertionError(shape)


def _ir_depth(expr: Expr) -> int:
    """Number of IR levels on the longest root-to-leaf path."""
    depth = 0
    stack = [(expr, 1)]
    while stack:
        node, level = stack.pop()
        depth = max(depth, level)
        stack.extend((child, level + 1) for child in direct_children(node))
    return depth


def _call_at_stack_depth(frames: int, fn: Any) -> Any:
    return fn() if frames == 0 else _call_at_stack_depth(frames - 1, fn)


@pytest.mark.parametrize("shape", ["sum", "compare", "ifexp", "boolop"])
def test_expressions_up_to_the_fixed_depth_limit_are_accepted(shape: str) -> None:
    expr = parse(_nested(MAX_EXPRESSION_DEPTH, shape))
    assert _ir_depth(expr) == MAX_EXPRESSION_DEPTH


@pytest.mark.parametrize("shape", ["sum", "compare", "ifexp", "boolop"])
def test_expressions_beyond_the_fixed_depth_limit_are_rejected(shape: str) -> None:
    with pytest.raises(UnsupportedExpressionError, match="too deeply nested"):
        parse(_nested(MAX_EXPRESSION_DEPTH + 1, shape))


def test_truthiness_cannot_push_the_ir_beyond_the_depth_limit() -> None:
    """``s`` in condition position becomes ``len(s) != 0``: two IR levels for one name."""
    text = "s"
    for _ in range(MAX_EXPRESSION_DEPTH - 1):
        text = f"({text} if p else s)"
    with pytest.raises(UnsupportedExpressionError, match="too deeply nested"):
        parse(text, cond=True)


@pytest.mark.parametrize("frames", [0, 300, 500])
def test_acceptance_does_not_depend_on_the_callers_stack_depth(frames: int) -> None:
    accepted = _nested(MAX_EXPRESSION_DEPTH, "sum")
    rejected = _nested(MAX_EXPRESSION_DEPTH + 1, "sum")
    assert _call_at_stack_depth(frames, lambda: parse(accepted)).type == INT
    with pytest.raises(UnsupportedExpressionError, match="too deeply nested"):
        _call_at_stack_depth(frames, lambda: parse(rejected))


def test_parse_expr_node_enforces_the_same_depth_limit() -> None:
    node = ast.parse(_nested(MAX_EXPRESSION_DEPTH + 1, "sum"), mode="eval").body
    with pytest.raises(UnsupportedExpressionError, match="too deeply nested"):
        parse_expr_node(node, SCOPE)
    deep = ast.parse("-" * 900 + "a", mode="eval").body
    with pytest.raises(UnsupportedExpressionError, match="too deeply nested"):
        parse_expr_node(deep, SCOPE)


def _condition_at_the_limit(shape: str) -> str:
    """A clause whose IR (in condition position) is exactly MAX_EXPRESSION_DEPTH deep."""
    if shape in ("sum", "ifexp"):
        return f"{_nested(MAX_EXPRESSION_DEPTH - 1, shape)} > 0"
    return _nested(MAX_EXPRESSION_DEPTH, shape)


@pytest.mark.parametrize("shape", ["sum", "compare", "ifexp", "boolop"])
def test_every_accepted_expression_round_trips_through_json(shape: str) -> None:
    from custodes.ir.schema import FunctionUnit, SpecIR

    params = [Param(name="a", type=INT), Param(name="b", type=INT), Param(name="p", type=BOOL)]
    text = _condition_at_the_limit(shape)
    spec = build_spec("f", params, BOOL, requires=[text], ensures=[text])
    assert all(
        _ir_depth(c.expr) == MAX_EXPRESSION_DEPTH
        for c in [*spec.preconditions, *spec.postconditions]
        if c.expr is not None
    )
    unit = FunctionUnit(spec=spec)
    assert FunctionUnit.model_validate_json(unit.model_dump_json()) == unit
    assert SpecIR.model_validate_json(spec.model_dump_json()) == spec


WINDOWS_SERIALISER_LIMIT = 99
"""pydantic-core's ``RECURSION_GUARD_LIMIT`` for CPython on Windows (255 elsewhere)."""

SPARE_SERIALISER_LEVELS = 25
"""Levels the deepest accepted ``FunctionUnit`` must leave free on Windows."""


class _Box(BaseModel):
    """One more nested model around a value, as the models that hold a spec add."""

    inner: _Box | FunctionUnit


@pytest.mark.parametrize("shape", ["sum", "compare", "ifexp", "boolop"])
def test_every_accepted_spec_serialises_within_the_windows_serialiser_limit(shape: str) -> None:
    """pydantic-core serialises at most 99 nested values on Windows and 255 elsewhere (ADR
    0028).  Nested inside as many extra models as the larger limit allows beyond Windows'
    (plus a spare margin), the deepest accepted unit still serialises, so the Windows limit
    is checked here on Linux too."""
    params = [Param(name="a", type=INT), Param(name="b", type=INT), Param(name="p", type=BOOL)]
    text = _condition_at_the_limit(shape)
    unit = FunctionUnit(spec=build_spec("f", params, BOOL, requires=[text], ensures=[text]))
    platform_limit = WINDOWS_SERIALISER_LIMIT if sys.platform == "win32" else 255
    value: _Box | FunctionUnit = unit
    for _ in range(platform_limit - WINDOWS_SERIALISER_LIMIT + SPARE_SERIALISER_LEVELS):
        value = _Box(inner=value)
    assert '"name":"f"' in value.model_dump_json()


@pytest.mark.parametrize("shape", ["sum", "compare", "ifexp", "boolop"])
def test_every_accepted_expression_encodes_and_evaluates_from_a_deep_stack(shape: str) -> None:
    import z3

    from custodes.ir.z3_encoder import encode_expr

    expr = parse(_nested(MAX_EXPRESSION_DEPTH, shape))
    env = {"a": z3.Int("a"), "b": z3.Int("b"), "p": z3.Bool("p")}
    _call_at_stack_depth(500, lambda: encode_expr(expr, env))
    _call_at_stack_depth(500, lambda: evaluate(expr, {"a": 1, "b": 2, "p": True}))


def test_quantifier_variable_is_nfkc_normalised_like_python_identifiers() -> None:
    """Python reads the identifier ``ℌ`` as ``H``; the quantifier variable must match."""
    with pytest.raises(SpecTypeError, match="shadows"):
        parse_expression("forall('ℌ', 0, 3, ℌ > 5)", {"H": INT})
    expr = parse_expression("forall('ℌ', 0, 3, ℌ >= 0)", {})
    assert isinstance(expr, Quantifier)
    assert expr.var == "H"
    assert free_names(expr) == set()
    assert evaluate(parse_expression("exists('ℌ', 0, 3, ℌ > 1)", {}), {}) is True


def test_syntax_error_column_points_at_the_offending_character() -> None:
    for text in ["a > $", "a <> 1", "  a > $"]:
        error = unsupported(text)
        assert error.col_offset is not None
        expected = text.index("$") if "$" in text else text.index("<")
        assert error.col_offset == expected, text


def test_a_syntax_error_at_the_end_of_the_text_points_past_its_last_character() -> None:
    """Python reports an error at the end of the input with offset 0; the column is the end
    of the clause, never negative (review finding: ``column -1`` in the message)."""
    for text in ["a >", "a +\n", "  a >", "a >\n  ", "(a >\n b +"]:
        error = unsupported(text)
        assert error.col_offset is not None
        assert error.col_offset >= 0, text
        assert "column -" not in str(error), text
    assert unsupported("a >").col_offset == 3
    assert unsupported("  a >").col_offset == 5
    assert unsupported("a >\n  ").col_offset == 3


def test_error_columns_count_characters_not_utf8_bytes() -> None:
    text = "'é' == 'é' and a.b"
    assert unsupported(text).col_offset == text.index("a.b")
    text = "  'é' == s.upper()"
    assert unsupported(text).col_offset == text.index("s.upper")


def test_error_columns_after_a_leading_newline_refer_to_their_own_line() -> None:
    error = unsupported("\n   a.b")
    assert error.col_offset == 3


def test_params_from_arguments_rejects_duplicate_parameters() -> None:
    fn = ast.parse("def f(a: int, a: int) -> int:\n    pass\n").body[0]
    assert isinstance(fn, ast.FunctionDef)
    with pytest.raises(UnsupportedExpressionError, match="duplicate"):
        params_from_arguments(fn.args, function_name="f")


# ---------------------------------------------------------------------------
# Regressions from the adversarial review (F8: integers Python cannot print)
# ---------------------------------------------------------------------------

_TOO_LONG = 16**4000  # 4817 decimal digits: legal as a hex literal, not printable


def test_an_int_literal_python_cannot_print_is_unsupported() -> None:
    assert len(str(16**3000)) < 4300  # a long literal below the limit still parses
    assert parse(f"a < {hex(16**3000)}", cond=True) is not None
    with pytest.raises(UnsupportedExpressionError, match="digits"):
        parse(f"a < {hex(_TOO_LONG)}", cond=True)
    with pytest.raises(UnsupportedExpressionError, match="digits"):
        parse("a < -LIMIT", cond=True, constants={"LIMIT": _TOO_LONG})


def test_a_domain_bound_python_cannot_print_is_an_error() -> None:
    with pytest.raises(SpecParseError, match=r"domain_bounds.*digits"):
        build_spec("f", PARAMS, INT, meta=SpecMeta(domain_bounds={"a": (0, _TOO_LONG)}))
    with pytest.raises(SpecParseError, match=r"domain_bounds.*digits"):
        build_spec("f", PARAMS, INT, meta=SpecMeta(domain_bounds={"a": (-_TOO_LONG, 0)}))
