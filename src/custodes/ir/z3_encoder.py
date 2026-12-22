"""SpecIR → Z3: expressions with well-definedness, spec encodings, loop-free functions.

This module implements ``docs/ARCHITECTURE.md`` §3.1–§3.4 and §4.2:

* :func:`encode_expr` turns a typed :data:`~custodes.ir.schema.Expr` into an
  :class:`Encoded` pair ``(value, defined)``.  ``defined`` is false exactly
  where Python evaluation of the same expression would raise (division by
  zero, index out of range), following Python's short-circuit evaluation order
  (ADR 0002).  A boolean clause *holds* iff ``defined ∧ value``.
* :func:`encode_spec` encodes a whole :class:`~custodes.ir.schema.SpecIR`:
  preconditions, postconditions over a free ``result`` symbol and the domain
  constraint from ``domain_bounds``.  SMT-LIB2 clauses are parsed by Z3 and are
  total.
* **Bounded mode** (``quantifier_bound=B``, ADR 0007): both functions can expand
  every Python quantifier into ``B`` instances of its body instead of a Z3
  quantifier.  Each encoding then also carries an *exactness* condition
  (:attr:`Encoded.exact`, :meth:`SpecEncoding.side_condition`) under which the
  bounded value and definedness equal the unbounded ones, so a model of the
  bounded query plus its side condition is a genuine model of the unbounded
  query.  Engines use it through :mod:`custodes.engines.search` when Z3 answers
  ``unknown`` for quantified sequence formulas.
* :func:`translate_function` / :func:`translate_implementation` translate a
  loop-free Python function body into a return ``value`` and a ``returns``
  condition by symbolic execution in static single assignment form.  Anything
  outside the supported subset yields ``TranslationResult(symbolic=False,
  reason="line N: ...")``; unsupported code never raises.

Nothing here executes user code: function bodies are inspected with :mod:`ast`
only and expressions are typed by :mod:`custodes.ir.parser`, so specs and
implementations share one set of typing rules.

**Abstractions** (deliberate differences from Python, reported elsewhere):

* ``float`` is exact real arithmetic (ADR 0004).  The conversion of an ``int``
  to ``float`` that Python certainly performs is modelled in definedness:
  ``float(n)`` for an ``int`` ``n``, and ``n op y`` (``+ - * / // %``) for an
  ``int`` ``n`` and a ``y`` that is certainly a Python ``float`` (a float literal,
  ``float(...)``, a true division, or arithmetic on such a value) raise
  ``OverflowError`` exactly when ``|n| >= FLOAT_OVERFLOW = 2**1024 - 2**970``.
  Other float *range* effects are not modelled: ``int / int`` whose quotient is
  too large, float ``**`` and float arithmetic overflowing to ``inf``, and the
  conversion of a native ``int`` held by a ``float``-typed value (a float-declared
  name may hold one).  Every such expression has a ``float``-typed node, so specs
  report it through ``SpecIR.uses_real_abstraction`` and translated bodies through
  :attr:`TranslationResult.uses_reals`; engines then add the ``FLOAT_ABSTRACTION``
  finding, and witness replay reports any disagreement as
  ``WITNESS_REPLAY_MISMATCH``.
* Z3 strings hold code points up to U+2FFFF: a literal with a larger character
  is rejected (``UnsupportedExpressionError``), and ``str`` inputs range over
  strings of such characters.
* Lists are mutable objects: ``xs += e`` extends the list in place, so every
  name bound to the same list changes too (a name that refers to it on some
  paths only makes the body non-symbolic).  Two list *parameters* of the same
  declared type may be one object (a caller may pass ``f(a, a)``): the
  translator models it with the condition ``same(xs, ys) = (xs!object ==
  ys!object) ∧ xs == ys`` over fresh ``Int`` identity symbols, which is an
  equivalence relation and only holds for equal values.  When an in-place
  extension of one parameter's list may change another parameter, the other
  name gets ``If(same, extended, old)`` and the pair is listed in
  :attr:`TranslationResult.aliasing`.  Parameters of different list types are
  assumed distinct objects.
* Bounded quantifiers have no range limit here; the evaluator's
  ``MAX_QUANTIFIER_RANGE`` is a resource limit, not part of definedness.  The
  ``quantifier_bound`` of bounded mode is not a limit either: a range longer
  than the bound makes the encoding *inexact* (``exact`` is false there), it
  never changes ``value`` or ``defined`` where ``exact`` holds.
"""

from __future__ import annotations

import ast
import functools
import itertools
import math
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import assert_never

import z3

from custodes.errors import (
    SignatureMismatchError,
    SpecParseError,
    SpecTypeError,
    UnsupportedExpressionError,
)
from custodes.ir.module_scope import (
    ContractLibrary,
    ModuleScope,
    bound_names,
    module_level_statements,
)
from custodes.ir.parser import (
    BUILTIN_FUNCTIONS,
    LOGIC_FUNCTIONS,
    MAX_EXPRESSION_DEPTH,
    QUANTIFIER_FUNCTIONS,
    RESULT_NAME,
    TOO_DEEPLY_NESTED,
    ast_depth,
    parse_annotation,
    parse_expr_node,
    safe_unparse,
)
from custodes.ir.schema import (
    BinOp,
    BoolOp,
    Call,
    Clause,
    ClauseLanguage,
    Compare,
    CompareOpName,
    Const,
    ConstValue,
    Expr,
    IfExp,
    Implementation,
    LogicOp,
    Name,
    Param,
    Quantifier,
    SpecIR,
    Subscript,
    TypeInfo,
    TypeKind,
    UnaryOp,
    direct_children,
    uses_real,
)
from custodes.solver import MAX_Z3_CHAR, string_val

__all__ = [
    "FLOAT_OVERFLOW",
    "MAX_BOUNDED_INSTANCES",
    "Encoded",
    "ListAliasing",
    "ModuleScope",
    "SpecEncoding",
    "TranslationResult",
    "encode_expr",
    "encode_spec",
    "make_symbol",
    "make_symbols",
    "module_scope_of",
    "sort_of",
    "translate_function",
    "translate_implementation",
]

MAX_BOUNDED_INSTANCES = 4096
"""Most body instances one nest of quantifiers expands into in bounded mode.

``k`` nested quantifiers expanded ``B`` times each make ``B**k`` instances.  A
nest of depth ``k`` therefore expands every level ``b = min(B, ⌊M^(1/k)⌋)``
times (``M`` this constant, at least once), so ``b**k <= M``: with the default
``B = 8`` nests up to depth 4 keep all ``B`` instances.  ``exact`` uses the
same ``b`` (``hi - lo <= b``), so bounded models stay genuine.
"""

# ---------------------------------------------------------------------------
# Sorts and symbols (§3.1)
# ---------------------------------------------------------------------------


def sort_of(t: TypeInfo) -> z3.SortRef:
    """Return the Z3 sort of a Custodes type.

    ``int`` → ``Int``, ``float`` → ``Real``, ``bool`` → ``Bool``, ``str`` →
    ``String`` and ``list[T]`` → ``Seq(sort_of(T))``.

    Raises:
        ValueError: for a list type without an element type.

    Example:
        >>> from custodes.ir.schema import INT, seq_of
        >>> str(sort_of(seq_of(INT)))
        'Seq(Int)'
    """
    if t.kind is TypeKind.INT:
        return z3.IntSort()
    if t.kind is TypeKind.REAL:
        return z3.RealSort()
    if t.kind is TypeKind.BOOL:
        return z3.BoolSort()
    if t.kind is TypeKind.STR:
        return z3.StringSort()
    if t.elem is None:
        raise ValueError(f"list type {t} has no element type")
    return z3.SeqSort(sort_of(t.elem))


def make_symbol(name: str, t: TypeInfo) -> z3.ExprRef:
    """Return the Z3 constant called ``name`` of the sort of ``t``."""
    return z3.Const(name, sort_of(t))


def make_symbols(params: Sequence[Param], prefix: str = "") -> dict[str, z3.ExprRef]:
    """Return one symbol per parameter, keyed by parameter name, in declaration order.

    Args:
        params: The parameters.
        prefix: Prepended to every symbol name (e.g. ``"a_"``) so that two encodings
            can coexist in one query without sharing inputs.
    """
    return {p.name: make_symbol(prefix + p.name, p.type) for p in params}


def _default_value(t: TypeInfo) -> z3.ExprRef:
    """An arbitrary fixed value of the sort of ``t`` (used where a value is irrelevant)."""
    if t.kind is TypeKind.INT:
        return z3.IntVal(0)
    if t.kind is TypeKind.REAL:
        return z3.RealVal(0)
    if t.kind is TypeKind.BOOL:
        return z3.BoolVal(False)
    if t.kind is TypeKind.STR:
        return string_val("")
    return z3.Empty(sort_of(t))


# ---------------------------------------------------------------------------
# Small formula helpers (keep formulas free of trivial `True` conjuncts)
# ---------------------------------------------------------------------------


def _true() -> z3.BoolRef:
    return z3.BoolVal(True)


def _false() -> z3.BoolRef:
    return z3.BoolVal(False)


def _conj(*parts: z3.BoolRef) -> z3.BoolRef:
    """``And(parts)`` without literal ``True`` conjuncts (``True`` when empty)."""
    kept: list[z3.BoolRef] = []
    for part in parts:
        if z3.is_true(part):
            continue
        if z3.is_false(part):
            return _false()
        kept.append(part)
    if not kept:
        return _true()
    return kept[0] if len(kept) == 1 else z3.And(*kept)


def _disj(*parts: z3.BoolRef) -> z3.BoolRef:
    """``Or(parts)`` without literal ``False`` disjuncts (``False`` when empty)."""
    kept: list[z3.BoolRef] = []
    for part in parts:
        if z3.is_false(part):
            continue
        if z3.is_true(part):
            return _true()
        kept.append(part)
    if not kept:
        return _false()
    return kept[0] if len(kept) == 1 else z3.Or(*kept)


def _implies(antecedent: z3.BoolRef, consequent: z3.BoolRef) -> z3.BoolRef:
    """``Implies(antecedent, consequent)`` with the trivial cases folded."""
    if z3.is_true(consequent) or z3.is_false(antecedent):
        return _true()
    if z3.is_true(antecedent):
        return consequent
    return z3.Implies(antecedent, consequent)


def _ite(cond: z3.BoolRef, then: z3.ExprRef, orelse: z3.ExprRef) -> z3.ExprRef:
    """``If(cond, then, orelse)``, or ``then`` when both branches are the same term."""
    if then.eq(orelse):
        return then
    return z3.If(cond, then, orelse)


FLOAT_OVERFLOW = 2**1024 - 2**970
"""Smallest ``int`` magnitude that ``float()`` cannot convert (``OverflowError``).

Python rounds an ``int`` to the nearest double; from this magnitude on that is
``2**1024``, which overflows.
"""


def _fits_float(value: z3.ExprRef) -> z3.BoolRef:
    """``|value| < FLOAT_OVERFLOW`` for an ``Int`` term: Python can convert it to ``float``."""
    bound = z3.IntVal(FLOAT_OVERFLOW)
    return z3.And(value > -bound, value < bound)


def _certainly_float(expr: Expr) -> bool:
    """Is ``expr`` a Python ``float`` at run time, whatever the inputs?

    A float-typed name or list element may hold a native ``int``, so only float
    literals, ``float(...)``, true divisions, and arithmetic, ``abs``, signs,
    ``min``/``max`` and conditionals over such values count.  The recursion is
    bounded by the expression depth (the parser's ``MAX_EXPRESSION_DEPTH``).
    """
    if isinstance(expr, Const):
        return isinstance(expr.value, float)
    if isinstance(expr, Call):
        if expr.func == "float":
            return True
        if expr.func == "abs":
            return _certainly_float(expr.args[0])
        if expr.func in ("min", "max"):  # the result is one of the arguments
            return all(_certainly_float(arg) for arg in expr.args)
        return False
    if isinstance(expr, BinOp):
        if expr.op == "div":
            return True
        if expr.type.kind is not TypeKind.REAL:
            return False
        if expr.op == "pow":
            return _certainly_float(expr.left)
        # int op float and float op float are floats; int op int is not
        return _certainly_float(expr.left) or _certainly_float(expr.right)
    if isinstance(expr, UnaryOp) and expr.op in ("neg", "pos"):
        return _certainly_float(expr.operand)
    if isinstance(expr, IfExp):
        return _certainly_float(expr.body) and _certainly_float(expr.orelse)
    return False


def _to_real(value: z3.ExprRef) -> z3.ExprRef:
    """Promote an ``Int`` term to ``Real`` (identity on other sorts)."""
    return z3.ToReal(value) if z3.is_int(value) else value


def _coerce(value: z3.ExprRef, t: TypeInfo) -> z3.ExprRef:
    """Promote ``value`` to ``Real`` when the expected type is ``float``."""
    return _to_real(value) if t.kind is TypeKind.REAL else value


def _power(base: z3.ExprRef, exponent: Expr, t: TypeInfo) -> z3.ExprRef:
    """``base ** k`` for the literal exponent ``k`` of a ``pow`` node, as a product.

    Exact for ``int``; for ``float`` it is the exact real power (ADR 0004: Python's
    float ``**`` rounds, and raises ``OverflowError`` on overflow).
    """
    if not (isinstance(exponent, Const) and type(exponent.value) is int and exponent.value >= 0):
        raise UnsupportedExpressionError(
            "`**` needs a non-negative literal integer exponent", source=repr(exponent)
        )
    base = _coerce(base, t)
    if exponent.value == 0:
        return z3.RealVal(1) if t.kind is TypeKind.REAL else z3.IntVal(1)
    product = base
    for _ in range(exponent.value - 1):
        product = product * base
    return product


def _floordiv(a: z3.ExprRef, b: z3.ExprRef, *, real: bool) -> z3.ExprRef:
    """Python ``a // b`` (floor) for a nonzero ``b``.

    Z3's ``Int`` division is Euclidean, which agrees with floor division for a
    positive divisor; for a negative divisor ``a // b == (-a) // (-b)``.
    """
    if real:
        return z3.ToReal(z3.ToInt(a / b))
    return z3.If(b > 0, a / b, (-a) / (-b))


# ---------------------------------------------------------------------------
# Expressions (§3.2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Encoded:
    """An encoded expression.

    Attributes:
        value: The expression's value as a Z3 term; meaningful only where
            ``defined`` holds.
        defined: False exactly where Python evaluation of the expression would
            raise (``ZeroDivisionError``, ``IndexError``, ``UnboundLocalError``).
        exact: Where this holds, ``value`` and ``defined`` equal those of the
            unbounded encoding.  It is the literal ``True`` unless the expression
            was encoded in bounded mode (``quantifier_bound`` set) and contains a
            quantifier; then it requires every quantifier range the expression can
            reach to span at most ``quantifier_bound`` indices (ARCHITECTURE.md
            §4.2 "Bounded mode").  The two-argument constructor
            ``Encoded(value, defined)`` gives ``exact = True``.
    """

    value: z3.ExprRef
    defined: z3.BoolRef
    exact: z3.BoolRef = field(default_factory=_true)

    @property
    def holds(self) -> z3.BoolRef:
        """``defined ∧ value`` for a ``bool`` expression ("an evaluation error is a violation").

        Raises:
            TypeError: if the expression is not boolean.
        """
        if not z3.is_bool(self.value):
            raise TypeError(f"`holds` needs a bool expression, got sort {self.value.sort()}")
        return _conj(self.defined, self.value)


class _Encoder:
    """Recursive IR → Z3 translation over one environment.

    ``bound`` maps names whose read may fail (locals assigned on some paths only)
    to the condition under which they are bound; reading such a name contributes
    that condition to the definedness of the enclosing expression.

    ``quantifier_bound`` selects bounded mode: quantifiers are expanded into that
    many instances of their body and every node's ``exact`` is the conjunction of
    its children's ``exact`` (plus the range condition at each quantifier).  In
    unbounded mode (``None``) every ``exact`` is the literal ``True``.
    """

    def __init__(
        self,
        env: Mapping[str, z3.ExprRef],
        bound: Mapping[str, z3.BoolRef] | None = None,
        quantifier_bound: int | None = None,
    ) -> None:
        self._env = env
        self._bound: Mapping[str, z3.BoolRef] = bound if bound is not None else {}
        self._quantifier_bound = quantifier_bound

    def encode(self, expr: Expr) -> Encoded:
        """Encode ``expr``; see the table in ARCHITECTURE.md §3.2."""
        match expr:
            case Const():
                return self._const(expr)
            case Name():
                return self._name(expr)
            case UnaryOp():
                return self._unary(expr)
            case BinOp():
                return self._binop(expr)
            case Compare():
                return self._compare_chain(expr)
            case BoolOp():
                return self._boolop(expr)
            case LogicOp():
                return self._logic(expr)
            case IfExp():
                return self._ifexp(expr)
            case Call():
                return self._call(expr)
            case Subscript():
                return self._subscript(expr)
            case Quantifier():
                return self._quantifier(expr)
            case _:
                assert_never(expr)

    # -- leaves ------------------------------------------------------------

    def _const(self, expr: Const) -> Encoded:
        value = expr.value
        term: z3.ExprRef
        if isinstance(value, bool):
            term = z3.BoolVal(value)
        elif isinstance(value, str):
            try:
                term = string_val(value)
            except ValueError as exc:
                raise UnsupportedExpressionError(
                    f"string literal cannot be represented in Z3: {exc}", source=repr(value)
                ) from exc
        elif isinstance(value, float):
            if not math.isfinite(value):
                raise UnsupportedExpressionError(
                    f"float literal {value!r} is not finite and has no Real value",
                    source=repr(value),
                )
            term = z3.RealVal(repr(value))
        elif expr.type.kind is TypeKind.REAL:
            term = z3.RealVal(value)
        else:
            term = z3.IntVal(value)
        return Encoded(term, _true())

    def _name(self, expr: Name) -> Encoded:
        symbol = self._env.get(expr.id)
        if symbol is None:
            raise UnsupportedExpressionError(f"no Z3 symbol for name `{expr.id}`", source=expr.id)
        expected = sort_of(expr.type)
        if symbol.sort() != expected:
            if expr.type.kind is TypeKind.REAL and z3.is_int(symbol):
                symbol = z3.ToReal(symbol)
            else:
                raise SpecTypeError(
                    f"the symbol for `{expr.id}` has sort {symbol.sort()}, "
                    f"but the expression expects sort {expected}",
                    source=expr.id,
                )
        return Encoded(symbol, self._bound.get(expr.id, _true()))

    # -- operators ---------------------------------------------------------

    def _unary(self, expr: UnaryOp) -> Encoded:
        operand = self.encode(expr.operand)
        if expr.op == "not":
            return Encoded(z3.Not(operand.value), operand.defined, operand.exact)
        if expr.op == "neg":
            return Encoded(-operand.value, operand.defined, operand.exact)
        return operand

    def _binop(self, expr: BinOp) -> Encoded:
        left = self.encode(expr.left)
        right = self.encode(expr.right)
        defined = _conj(left.defined, right.defined)
        exact = _conj(left.exact, right.exact)
        a, b = left.value, right.value
        kind = expr.type.kind
        if kind is TypeKind.REAL and expr.op != "pow":
            # Python converts an `int` operand of float arithmetic to `float`, which
            # raises OverflowError from FLOAT_OVERFLOW on (when the other operand is
            # certainly a float; `int / int` divides exactly instead).
            for operand, value, other in ((expr.left, a, expr.right), (expr.right, b, expr.left)):
                if operand.type.kind is TypeKind.INT and _certainly_float(other):
                    defined = _conj(defined, _fits_float(value))
        if expr.op == "add" and kind in (TypeKind.STR, TypeKind.SEQ):
            return Encoded(z3.Concat(a, b), defined, exact)
        if expr.op == "div":
            a, b = _to_real(a), _to_real(b)
            return Encoded(a / b, _conj(defined, b != 0), exact)
        if kind is TypeKind.REAL:
            a, b = _to_real(a), _to_real(b)
        if expr.op == "add":
            return Encoded(a + b, defined, exact)
        if expr.op == "sub":
            return Encoded(a - b, defined, exact)
        if expr.op == "mul":
            return Encoded(a * b, defined, exact)
        if expr.op == "pow":
            return Encoded(_power(left.value, expr.right, expr.type), defined, exact)
        quotient = _floordiv(a, b, real=kind is TypeKind.REAL)
        value = quotient if expr.op == "floordiv" else a - b * quotient
        return Encoded(value, _conj(defined, b != 0), exact)

    def _compare_chain(self, expr: Compare) -> Encoded:
        operands = [self.encode(o) for o in expr.operands]
        links = [
            _compare(
                op,
                operands[k].value,
                expr.operands[k].type,
                operands[k + 1].value,
                expr.operands[k + 1].type,
            )
            for k, op in enumerate(expr.ops)
        ]
        value = links[0] if len(links) == 1 else z3.And(*links)
        # `a0 < a1 < a2`: a2 is evaluated only when the earlier links hold.
        guarded = _guarded_definedness([o.defined for o in operands[1:]], links)
        exact = _conj(*(o.exact for o in operands))
        return Encoded(value, _conj(operands[0].defined, guarded), exact)

    def _boolop(self, expr: BoolOp) -> Encoded:
        encoded = [self.encode(v) for v in expr.values]
        # `and` evaluates the next operand only after true ones, `or` after false ones.
        guards = [e.value if expr.op == "and" else z3.Not(e.value) for e in encoded[:-1]]
        values = [e.value for e in encoded]
        value = z3.And(*values) if expr.op == "and" else z3.Or(*values)
        return Encoded(
            value,
            _guarded_definedness([e.defined for e in encoded], guards),
            _conj(*(e.exact for e in encoded)),
        )

    def _logic(self, expr: LogicOp) -> Encoded:
        left = self.encode(expr.left)
        right = self.encode(expr.right)
        exact = _conj(left.exact, right.exact)
        if expr.op == "implies":
            return Encoded(
                z3.Implies(left.value, right.value),
                _conj(left.defined, _implies(left.value, right.defined)),
                exact,
            )
        defined = _conj(left.defined, right.defined)
        if expr.op == "iff":
            return Encoded(left.value == right.value, defined, exact)
        return Encoded(z3.Xor(left.value, right.value), defined, exact)

    def _ifexp(self, expr: IfExp) -> Encoded:
        cond = self.encode(expr.cond)
        body = self.encode(expr.body)
        orelse = self.encode(expr.orelse)
        value = z3.If(cond.value, _coerce(body.value, expr.type), _coerce(orelse.value, expr.type))
        defined = _conj(cond.defined, _ite(cond.value, body.defined, orelse.defined))
        return Encoded(value, defined, _conj(cond.exact, body.exact, orelse.exact))

    def _call(self, expr: Call) -> Encoded:
        args = [self.encode(a) for a in expr.args]
        defined = _conj(*(a.defined for a in args))
        exact = _conj(*(a.exact for a in args))
        if expr.func in ("min", "max"):
            values = [_coerce(a.value, expr.type) for a in args]
            acc = values[0]
            for candidate in values[1:]:
                # strict comparison: on ties the earlier argument wins, as in Python
                better = candidate < acc if expr.func == "min" else candidate > acc
                acc = z3.If(better, candidate, acc)
            return Encoded(acc, defined, exact)
        x = args[0].value
        if expr.func == "abs":
            return Encoded(z3.If(x < 0, -x, x), defined, exact)
        if expr.func == "len":
            return Encoded(z3.Length(x), defined, exact)
        if expr.func == "int":
            if z3.is_int(x):
                return Encoded(x, defined, exact)
            return Encoded(z3.If(x >= 0, z3.ToInt(x), -z3.ToInt(-x)), defined, exact)
        if z3.is_int(x):  # float(n) raises OverflowError from FLOAT_OVERFLOW on
            defined = _conj(defined, _fits_float(x))
        return Encoded(_to_real(x), defined, exact)

    def _subscript(self, expr: Subscript) -> Encoded:
        container = self.encode(expr.value)
        index = self.encode(expr.index)
        xs, i = container.value, index.value
        length = z3.Length(xs)
        # A literal index has a known sign: drop the half of the case split and of
        # the range check that cannot apply (same meaning, simpler terms for Z3).
        if z3.is_int_value(i) and i.as_long() >= 0:
            position: z3.ArithRef = i
            in_range = i < length
        elif z3.is_int_value(i):
            position = length + i
            in_range = -length <= i
        else:
            position = z3.If(i >= 0, i, length + i)
            in_range = z3.And(-length <= i, i < length)
        if expr.value.type.kind is TypeKind.STR:
            value = z3.SubString(xs, position, 1)
        else:
            value = xs[position]
        return Encoded(
            value,
            _conj(container.defined, index.defined, in_range),
            _conj(container.exact, index.exact),
        )

    def _quantifier(self, expr: Quantifier) -> Encoded:
        lo = self.encode(expr.lo)
        hi = self.encode(expr.hi)
        if self._quantifier_bound is not None:
            return self._bounded_quantifier(expr, lo, hi, self._quantifier_bound)
        var = z3.Int(self._bound_variable_name(expr.var))
        inner_env = {**self._env, expr.var: var}
        inner_bound = {k: v for k, v in self._bound.items() if k != expr.var}
        body = _Encoder(inner_env, inner_bound).encode(expr.body)
        in_range = z3.And(lo.value <= var, var < hi.value)
        if expr.kind == "forall":
            value = z3.ForAll([var], z3.Implies(in_range, body.value))
        else:
            value = z3.Exists([var], z3.And(in_range, body.value))
        body_defined = (
            _true()
            if z3.is_true(body.defined)
            else z3.ForAll([var], z3.Implies(in_range, body.defined))
        )
        return Encoded(value, _conj(lo.defined, hi.defined, body_defined))

    def _bound_variable_name(self, name: str) -> str:
        """``name!q``, with ``!`` appended until no free constant of the body has that name.

        A Z3 constant with the same name and sort *is* the bound variable, so
        ``ForAll`` would also bind it.  Python parameter names cannot contain
        ``!``, but SMT-LIB2 ones can (``i!q`` is a valid SMT-LIB symbol), and
        Engine 3 encodes a Python spec over another spec's symbols.  The body's
        free constants all come from the environment (and the bound
        conditions), so the name is chosen against theirs.
        """
        taken = _constant_names([*self._env.values(), *self._bound.values()])
        candidate = f"{name}!q"
        while candidate in taken:
            candidate += "!"
        return candidate

    def _bounded_quantifier(
        self, expr: Quantifier, lo: Encoded, hi: Encoded, quantifier_bound: int
    ) -> Encoded:
        """Bounded mode: ``body`` instantiated at ``lo + j`` for ``j < quantifier_bound``.

        ARCHITECTURE.md §4.2 "Bounded mode"::

            value   forall: ⋀ⱼ (lo+j < hi ⇒ vⱼ)     exists: ⋁ⱼ (lo+j < hi ∧ vⱼ)
            defined dlo ∧ dhi ∧ ⋀ⱼ (lo+j < hi ⇒ dⱼ)
            exact   elo ∧ ehi ∧ hi - lo ≤ B ∧ ⋀ⱼ (lo+j < hi ⇒ eⱼ)

        Under ``exact`` the instances cover the whole range, so the expansion
        equals the quantified formula (and its definedness) of unbounded mode.
        A deep nest gets fewer instances per level (:data:`MAX_BOUNDED_INSTANCES`);
        ``B`` in the formulas is then that smaller count, inner levels included.
        """
        quantifier_bound = _per_level_bound(quantifier_bound, _nesting_depth(expr))
        inner_bound = {k: v for k, v in self._bound.items() if k != expr.var}
        values: list[z3.BoolRef] = []
        defined: list[z3.BoolRef] = []
        exact: list[z3.BoolRef] = []
        for j in range(quantifier_bound):
            index = lo.value if j == 0 else lo.value + j
            inner_env = {**self._env, expr.var: index}
            body = _Encoder(inner_env, inner_bound, quantifier_bound).encode(expr.body)
            in_range = index < hi.value
            if expr.kind == "forall":
                values.append(_implies(in_range, body.value))
            else:
                values.append(_conj(in_range, body.value))
            defined.append(_implies(in_range, body.defined))
            exact.append(_implies(in_range, body.exact))
        value = _conj(*values) if expr.kind == "forall" else _disj(*values)
        return Encoded(
            value,
            _conj(lo.defined, hi.defined, *defined),
            _conj(lo.exact, hi.exact, hi.value - lo.value <= quantifier_bound, *exact),
        )


def _constant_names(terms: Sequence[z3.ExprRef]) -> set[str]:
    """Names of the uninterpreted constants that occur in ``terms``."""
    names: set[str] = set()
    seen: set[int] = set()
    stack = list(terms)
    while stack:
        node = stack.pop()
        key = node.get_id()
        if key in seen:
            continue
        seen.add(key)
        if z3.is_quantifier(node):
            stack.append(node.body())
        elif z3.is_app(node):
            if node.num_args() == 0:
                if node.decl().kind() == z3.Z3_OP_UNINTERPRETED:
                    names.add(str(node.decl().name()))
            else:
                stack.extend(node.children())
    return names


def _nesting_depth(expr: Expr) -> int:
    """Deepest nesting of quantifiers in ``expr`` (1 for a quantifier without inner ones)."""
    depth = 0
    stack: list[tuple[Expr, int]] = [(expr, 0)]
    while stack:
        node, above = stack.pop()
        here = above + 1 if isinstance(node, Quantifier) else above
        depth = max(depth, here)
        stack.extend((child, here) for child in direct_children(node))
    return depth


def _per_level_bound(quantifier_bound: int, depth: int) -> int:
    """Instances per level for a nest of ``depth`` levels (see :data:`MAX_BOUNDED_INSTANCES`)."""
    per_level = quantifier_bound
    while per_level > 1 and per_level**depth > MAX_BOUNDED_INSTANCES:
        per_level -= 1
    return per_level


def _guarded_definedness(defined: Sequence[z3.BoolRef], guards: Sequence[z3.BoolRef]) -> z3.BoolRef:
    """``d₁ ∧ (g₁ ⇒ d₂) ∧ (g₁∧g₂ ⇒ d₃) ∧ …`` in linear size.

    Operand ``k + 1`` is evaluated only when the guards of the operands before it
    hold.  The formula is built right to left as ``d₁ ∧ (g₁ ⇒ (d₂ ∧ (g₂ ⇒ …)))``,
    which is equivalent to the prefix form of ARCHITECTURE.md §3.2 but does not
    repeat the prefix conjunction for every operand (quadratic for wide clauses).
    """
    acc = defined[-1]
    for k in range(len(defined) - 2, -1, -1):
        acc = _conj(defined[k], _implies(guards[k], acc))
    return acc


def _compare(
    op: CompareOpName,
    a: z3.ExprRef,
    a_type: TypeInfo,
    b: z3.ExprRef,
    b_type: TypeInfo,
) -> z3.BoolRef:
    """One link of a comparison chain."""
    if op in ("in", "notin"):
        item = a if b_type.kind is TypeKind.STR else z3.Unit(a)
        member = z3.Contains(b, item)
        return z3.Not(member) if op == "notin" else member
    if a_type.is_numeric and b_type.is_numeric and a_type != b_type:
        a, b = _to_real(a), _to_real(b)
    if op == "eq":
        return a == b
    if op == "ne":
        return a != b
    if op == "lt":
        return a < b
    if op == "le":
        return a <= b
    if op == "gt":
        return a > b
    return a >= b


def _check_quantifier_bound(quantifier_bound: int | None) -> None:
    if quantifier_bound is not None and quantifier_bound < 0:
        raise ValueError(f"quantifier_bound must be >= 0 (or None), got {quantifier_bound}")


def encode_expr(
    expr: Expr, env: Mapping[str, z3.ExprRef], *, quantifier_bound: int | None = None
) -> Encoded:
    """Encode a typed expression as ``(value, defined)`` (plus ``exact`` in bounded mode).

    Args:
        expr: The typed IR expression (from :mod:`custodes.ir.parser`).
        env: Z3 term for every free name of ``expr``.  An ``Int`` term given for a
            ``float`` name is promoted with ``ToReal``.
        quantifier_bound: ``None`` (default) encodes quantifiers with Z3
            ``ForAll``/``Exists`` and ``exact`` is the literal ``True``.  An integer
            ``B`` selects bounded mode: each quantifier is expanded into ``B``
            instances of its body (no Z3 quantifier) and ``exact`` states that every
            reachable quantifier range spans at most ``B`` indices, which makes the
            bounded ``value``/``defined`` equal to the unbounded ones (ARCHITECTURE.md
            §4.2 "Bounded mode").  Nested quantifiers multiply: ``k`` nested levels
            create ``B**k`` body instances.

    Returns:
        The value, the condition under which Python evaluation does not raise and
        the exactness condition.

    Raises:
        UnsupportedExpressionError: for a name missing from ``env`` or a non-finite
            float literal.
        SpecTypeError: when a symbol's sort does not match the name's type.
        ValueError: for a negative ``quantifier_bound``.

    Example:
        >>> from custodes.ir.parser import parse_expression
        >>> from custodes.ir.schema import INT
        >>> enc = encode_expr(parse_expression("a // b > 0", {"a": INT, "b": INT}),
        ...                   {"a": z3.Int("a"), "b": z3.Int("b")})
        >>> enc.defined
        b != 0
        >>> bounded = encode_expr(parse_expression("forall('i', 0, n, i >= 0)", {"n": INT}),
        ...                       {"n": z3.Int("n")}, quantifier_bound=2)
        >>> bounded.exact
        n - 0 <= 2
    """
    _check_quantifier_bound(quantifier_bound)
    return _Encoder(env, quantifier_bound=quantifier_bound).encode(expr)


# ---------------------------------------------------------------------------
# Specs (§3.3)
# ---------------------------------------------------------------------------


@dataclass
class SpecEncoding:
    """A spec encoded over shared input symbols and a free ``result`` symbol.

    Attributes:
        spec: The encoded spec.
        inputs: Parameter name → input symbol.
        result: The free symbol standing for the return value in ``post``.
        pre: One encoding per precondition clause.
        post: One encoding per postcondition clause (over ``result``).
        domain: ``D(x)`` from ``domain_bounds`` (``True`` if there are none).
    """

    spec: SpecIR
    inputs: dict[str, z3.ExprRef]
    result: z3.ExprRef
    pre: list[Encoded]
    post: list[Encoded]
    domain: z3.BoolRef

    def precondition(self) -> z3.BoolRef:
        """``P(x) = ⋀ holds(preᵢ)`` (``True`` if there are no preconditions)."""
        return _conj(*(e.holds for e in self.pre))

    def pre_holds(self, i: int) -> z3.BoolRef:
        """``holds(preᵢ)``: precondition ``i`` is defined and true."""
        return self.pre[i].holds

    def postcondition(self, r: z3.ExprRef | None = None) -> z3.BoolRef:
        """``Q(x, r) = ⋀ holds(postⱼ)[result := r]`` (``True`` if there are none).

        Args:
            r: The term to use for ``result``; ``None`` keeps :attr:`result`.
                An ``Int`` term is promoted when the return type is ``float``.

        Raises:
            ValueError: if ``r`` has a sort that cannot stand for ``result``.
        """
        return self._at(_conj(*(e.holds for e in self.post)), r)

    def post_holds(self, j: int, r: z3.ExprRef | None = None) -> z3.BoolRef:
        """``holds(postⱼ)[result := r]``."""
        return self._at(self.post[j].holds, r)

    def post_defined(self, j: int, r: z3.ExprRef | None = None) -> z3.BoolRef:
        """Definedness of postcondition ``j`` with ``result := r``."""
        return self._at(self.post[j].defined, r)

    def fresh_result(self, name: str) -> z3.ExprRef:
        """A new symbol of the return sort, called ``name`` unless that name is taken.

        A parameter (or ``result``) may already be called ``name``: SMT-LIB
        symbols such as ``result!1`` are valid parameter names, and a constant
        with the same name and sort would *be* that parameter.  ``"!"`` is then
        appended until the name is free, so the same ``name`` gives the same
        symbol for every encoding of the spec.
        """
        taken = {_symbol_name(s) for s in self.inputs.values()} | {_symbol_name(self.result)}
        while name in taken:
            name += "!"
        return make_symbol(name, self.spec.return_type)

    def side_condition(self, r: z3.ExprRef | None = None) -> z3.BoolRef:
        """``⋀ exact`` over all pre- and postcondition encodings, with ``result := r``.

        It is the literal ``True`` for an encoding made without
        ``quantifier_bound`` and for specs without Python quantifiers.  In bounded
        mode, a model of ``side_condition(r) ∧ (query over P and Q[result := r])``
        is also a model of the same query over the unbounded encoding, so every
        query over a bounded encoding must conjoin the side condition for each
        result term it uses (ARCHITECTURE.md §4.2, ADR 0007).

        Args:
            r: The term to use for ``result``; ``None`` keeps :attr:`result`.
                An ``Int`` term is promoted when the return type is ``float``.

        Raises:
            ValueError: if ``r`` has a sort that cannot stand for ``result``.
        """
        return self._at(_conj(*(e.exact for e in (*self.pre, *self.post))), r)

    def _at(self, formula: z3.BoolRef, r: z3.ExprRef | None) -> z3.BoolRef:
        if r is None:
            return formula
        return z3.substitute(formula, (self.result, self._as_result(r)))

    def _as_result(self, r: z3.ExprRef) -> z3.ExprRef:
        sort = self.result.sort()
        if r.sort() == sort:
            return r
        if sort == z3.RealSort() and z3.is_int(r):
            return z3.ToReal(r)
        raise ValueError(
            f"a term of sort {r.sort()} cannot stand for `result` of sort {sort} "
            f"in spec `{self.spec.name}`"
        )


def _symbol_name(symbol: z3.ExprRef) -> str:
    """The name of an uninterpreted constant (its printed form for any other term)."""
    if z3.is_const(symbol) and symbol.decl().kind() == z3.Z3_OP_UNINTERPRETED:
        return str(symbol.decl().name())
    return str(symbol)


def _z3_message(exc: z3.Z3Exception) -> str:
    value = getattr(exc, "value", None)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").strip()
    return str(value if value is not None else exc).strip()


def _encode_clause(
    clause: Clause,
    env: Mapping[str, z3.ExprRef],
    spec_name: str,
    quantifier_bound: int | None = None,
) -> Encoded:
    path = clause.location.path if clause.location is not None else None
    line = clause.location.line if clause.location is not None else None
    if clause.language is ClauseLanguage.SMTLIB:
        try:
            source = _escape_string_literals(clause.source)
        except ValueError as exc:
            raise SpecParseError(
                f"`{spec_name}`: invalid SMT-LIB2 clause `{clause.source}`: {exc}",
                path=path,
                line=line,
            ) from exc
        try:
            parsed = z3.parse_smt2_string(f"(assert {source})", decls=dict(env))
        except z3.Z3Exception as exc:
            raise SpecParseError(
                f"`{spec_name}`: invalid SMT-LIB2 clause `{clause.source}`: {_z3_message(exc)}",
                path=path,
                line=line,
            ) from exc
        formulas = list(parsed)
        value = formulas[0] if len(formulas) == 1 else z3.And(*formulas)
        # SMT-LIB clauses are never expanded in bounded mode: exact = True.
        return Encoded(value, _true())
    if clause.expr is None:
        raise SpecParseError(
            f"`{spec_name}`: Python clause `{clause.source}` has no parsed expression",
            path=path,
            line=line,
        )
    return encode_expr(clause.expr, env, quantifier_bound=quantifier_bound)


def _escape_string_literals(source: str) -> str:
    """``source`` with every non-ASCII character of its string literals as ``\\u{..}``.

    Z3 reads the raw text of a literal as UTF-8 *bytes* (``"é"`` would be the
    two characters ``"Ã©"``), while SMT-LIB 2.6 writes other characters as
    ``\\u{..}`` escapes; quoted symbols (``|é|``), comments and the rest of
    the text are left alone, so non-ASCII parameter names still resolve.

    Raises:
        ValueError: for a character above :data:`~custodes.solver.MAX_Z3_CHAR`.
    """
    if source.isascii():
        return source
    out: list[str] = []
    in_string = in_symbol = in_comment = False
    for char in source:
        if in_string and ord(char) > 0x7E:
            if ord(char) > MAX_Z3_CHAR:
                raise ValueError(
                    f"string literal character U+{ord(char):04X} is above U+{MAX_Z3_CHAR:04X}, "
                    "the last character a Z3 string can hold"
                )
            out.append(f"\\u{{{ord(char):x}}}")
            continue
        out.append(char)
        if in_comment:
            in_comment = char != "\n"
        elif in_symbol:
            in_symbol = char != "|"
        elif char == '"':
            in_string = not in_string  # `""` inside a literal closes and reopens it
        elif not in_string:
            in_symbol = char == "|"
            in_comment = char == ";"
    return "".join(out)


def _domain(spec: SpecIR, symbols: Mapping[str, z3.ExprRef]) -> z3.BoolRef:
    parts: list[z3.BoolRef] = []
    for name, (lo, hi) in spec.meta.domain_bounds.items():
        symbol = symbols.get(name)
        if symbol is None or not z3.is_arith(symbol):
            raise SpecParseError(
                f"`{spec.name}`: domain_bounds key `{name}` is not a numeric parameter"
            )
        parts.append(z3.And(symbol >= lo, symbol <= hi))
    return _conj(*parts)


def encode_spec(
    spec: SpecIR,
    *,
    prefix: str = "",
    inputs: Mapping[str, z3.ExprRef] | None = None,
    quantifier_bound: int | None = None,
) -> SpecEncoding:
    """Encode every clause of ``spec`` plus its domain constraint.

    Args:
        spec: The spec.
        prefix: Prepended to the names of the symbols created here (inputs that
            are not supplied, and ``result``).
        inputs: Symbols to reuse for (some of) the parameters, so that two specs
            can be compared over the same inputs (Engine 3).  Missing parameters
            get fresh ``prefix``-ed symbols.
        quantifier_bound: Encode Python clauses in bounded mode (see
            :func:`encode_expr`); queries must then conjoin
            :meth:`SpecEncoding.side_condition`.  SMT-LIB2 clauses are never
            expanded.

    Raises:
        SignatureMismatchError: if a supplied input has the wrong sort.
        SpecParseError: for an invalid SMT-LIB2 clause, a Python clause without
            IR, or ``domain_bounds`` on a non-numeric/unknown parameter.
        UnsupportedExpressionError: for an expression the encoder cannot represent
            (e.g. a non-finite float literal).
        ValueError: for a negative ``quantifier_bound``.
    """
    _check_quantifier_bound(quantifier_bound)
    given: Mapping[str, z3.ExprRef] = inputs if inputs is not None else {}
    symbols: dict[str, z3.ExprRef] = {}
    for param in spec.params:
        expected = sort_of(param.type)
        symbol = given.get(param.name)
        if symbol is None:
            symbol = make_symbol(prefix + param.name, param.type)
        elif symbol.sort() != expected:
            raise SignatureMismatchError(
                f"`{spec.name}`: the shared input for parameter `{param.name}` has sort "
                f"{symbol.sort()}, but the parameter has type {param.type} ({expected})"
            )
        symbols[param.name] = symbol
    result = make_symbol(prefix + RESULT_NAME, spec.return_type)
    env = {**symbols, RESULT_NAME: result}
    return SpecEncoding(
        spec=spec,
        inputs=symbols,
        result=result,
        pre=[_encode_clause(c, env, spec.name, quantifier_bound) for c in spec.preconditions],
        post=[_encode_clause(c, env, spec.name, quantifier_bound) for c in spec.postconditions],
        domain=_domain(spec, symbols),
    )


# ---------------------------------------------------------------------------
# Loop-free functions (§3.4, §4.2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ListAliasing:
    """Two list parameters the translation lets be one object.

    Attributes:
        first: The earlier parameter's name.
        second: The later parameter's name.
        condition: True exactly when both refer to the same list (then their
            input values are equal); it appears in ``value``/``returns`` through
            the in-place extensions it affects.  A model where it is true is a
            call such as ``f(a, a)``, which the sandbox cannot replay (it passes
            every input as a separate value).
    """

    first: str
    second: str
    condition: z3.BoolRef


@dataclass(frozen=True)
class TranslationResult:
    """Outcome of translating a function body.

    Attributes:
        symbolic: True if the body is inside the supported subset.
        reason: ``"line N: why"`` when ``symbolic`` is false.
        value: The return value ``F(x)`` (meaningful only where ``returns`` holds).
        returns: ``R(x)``: the call returns normally with a value of the declared
            return type (no exception, ``raise``, failed ``assert``, unbound local
            read, or falling off the end).
        uses_reals: True if any ``float``-typed expression of the body was
            encoded, including one whose value is discarded (``float(a)`` as a
            statement, an unused local): the verdict then rests on the
            float → Real abstraction even if no Real term is left in ``value`` and
            ``returns``.
        aliasing: The pairs of list parameters whose possible aliasing the
            translation models (empty unless an in-place ``+=`` on one parameter's
            list may change another parameter).
    """

    symbolic: bool
    reason: str | None = None
    value: z3.ExprRef | None = None
    returns: z3.BoolRef | None = None
    uses_reals: bool = False
    aliasing: tuple[ListAliasing, ...] = ()


class _NotSymbolicError(Exception):
    """Internal signal: the function leaves the supported subset at ``line``."""

    def __init__(self, line: int, reason: str) -> None:
        self.message = f"line {line}: {reason}"
        super().__init__(self.message)


@dataclass(frozen=True)
class _Local:
    """SSA state of one variable: current value, type, and where it is bound.

    ``objects`` matters for ``list`` values only, the one mutable type of the
    subset: it holds tokens of the list objects the name may refer to (one token
    per parameter and per list-creating evaluation).  Two names whose token sets
    are the same single token refer to the same list whenever both are bound, so
    an in-place ``+=`` through one of them changes both.
    """

    value: z3.ExprRef
    type: TypeInfo
    bound: z3.BoolRef
    objects: frozenset[int] = frozenset()


@dataclass
class _State:
    """Symbolic state at a program point.

    ``active`` is the condition under which control reaches this point normally;
    ``terminated`` is true when every path has syntactically left the block
    (``return``/``raise``), so the following statements are unreachable.
    """

    locals: dict[str, _Local]
    active: z3.BoolRef
    terminated: bool = False

    def fork(self, condition: z3.BoolRef) -> _State:
        return _State(dict(self.locals), _conj(self.active, condition))


_LOOP = "loops are not supported (only loop-free code is translated symbolically)"
_UNSUPPORTED_STATEMENTS: dict[type[ast.stmt], str] = {
    ast.For: _LOOP,
    ast.AsyncFor: _LOOP,
    ast.While: _LOOP,
    ast.Break: _LOOP,
    ast.Continue: _LOOP,
    ast.Try: "`try` statements are not supported",
    ast.TryStar: "`try` statements are not supported",
    ast.With: "`with` statements are not supported",
    ast.AsyncWith: "`with` statements are not supported",
    ast.FunctionDef: "nested function definitions are not supported",
    ast.AsyncFunctionDef: "nested function definitions are not supported",
    ast.ClassDef: "class definitions are not supported",
    ast.Global: "`global` declarations are not supported",
    ast.Nonlocal: "`nonlocal` declarations are not supported",
    ast.Import: "imports are not supported",
    ast.ImportFrom: "imports are not supported",
    ast.Delete: "`del` statements are not supported",
    ast.Match: "`match` statements are not supported",
}
_SUPPORTED_STATEMENTS = (
    ast.Pass,
    ast.Expr,
    ast.Assign,
    ast.AnnAssign,
    ast.AugAssign,
    ast.If,
    ast.Return,
    ast.Raise,
    ast.Assert,
)
_NESTED_SCOPES = (
    ast.Lambda,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
)


MAX_STATEMENT_DEPTH = 100
"""Deepest statement nesting (an ``elif`` adds one level) translated symbolically.

The translator recurses once per level, so a fixed limit keeps it far from
Python's recursion limit whatever the caller's stack depth.
"""


def _statement_depth(body: Sequence[ast.stmt]) -> int:
    """Nesting depth of the statements in ``body`` (1 for a flat body; iterative)."""
    deepest = 0
    stack: list[tuple[ast.stmt, int]] = [(stmt, 1) for stmt in body]
    while stack:
        stmt, depth = stack.pop()
        deepest = max(deepest, depth)
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.stmt):
                stack.append((child, depth + 1))
            elif isinstance(child, (ast.ExceptHandler, ast.match_case)):
                stack.extend((nested, depth + 1) for nested in child.body)
    return deepest


def _unsupported_statement(stmt: ast.stmt) -> str | None:
    if isinstance(stmt, _SUPPORTED_STATEMENTS):
        return None
    return _UNSUPPORTED_STATEMENTS.get(
        type(stmt), f"`{type(stmt).__name__}` statements are not supported"
    )


def _walk_scope(node: ast.AST) -> Iterator[ast.AST]:
    """Pre-order walk that does not descend into nested scopes (lambdas, comprehensions, defs)."""
    stack: list[ast.AST] = [node]
    while stack:
        current = stack.pop()
        yield current
        if current is not node and isinstance(current, _NESTED_SCOPES):
            continue
        stack.extend(reversed(list(ast.iter_child_nodes(current))))


class _FunctionTranslator:
    """Symbolic execution of one function body (single use)."""

    def __init__(
        self,
        fn: ast.FunctionDef,
        params: Sequence[Param],
        return_type: TypeInfo,
        inputs: Mapping[str, z3.ExprRef],
        constants: Mapping[str, ConstValue],
        module: ModuleScope,
        libraries: Collection[ContractLibrary] = (),
    ) -> None:
        self._fn = fn
        self._params = list(params)
        self._return_type = return_type
        self._inputs = inputs
        self._module = module
        self._libraries = frozenset(libraries)
        # Python decides statically that every name bound anywhere in the body is
        # local (including assignment expressions inside comprehensions), and so is
        # the target of an annotation without a value (`K: int`, PEP 526), which
        # binds nothing at module level but makes the name local in a function.
        statements = list(module_level_statements(fn.body))
        self._local_names = {name for stmt in statements for name in bound_names(stmt)}
        self._local_names.update(
            stmt.target.id
            for stmt in statements
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
        )
        param_names = {p.name for p in params}
        self._all_constants = dict(constants)
        self._constants = {
            name: value
            for name, value in constants.items()
            if name not in self._local_names and name not in param_names
        }
        self._returns: list[tuple[z3.BoolRef, z3.ExprRef]] = []
        self._objects = itertools.count()
        self._uses_reals = return_type.uses_real or any(p.type.uses_real for p in params)
        self._parameter_objects: dict[int, Param] = {}  # list token -> its parameter
        self._aliasing: dict[tuple[str, str], ListAliasing] = {}

    # -- driver --------------------------------------------------------------

    def run(self) -> TranslationResult:
        try:
            self._check_header()
            locals_: dict[str, _Local] = {}
            for p in self._params:
                objects = self._new_object(p.type)
                self._parameter_objects.update(dict.fromkeys(objects, p))
                locals_[p.name] = _Local(self._inputs[p.name], p.type, _true(), objects)
            self._block(self._fn.body, _State(locals_, _true()))
        except _NotSymbolicError as exc:
            return TranslationResult(symbolic=False, reason=exc.message)
        except RecursionError:  # e.g. an `elif` chain hundreds of branches long
            return TranslationResult(
                symbolic=False, reason=f"line {self._fn.lineno}: {TOO_DEEPLY_NESTED}"
            )
        return self._result()

    def _result(self) -> TranslationResult:
        aliasing = tuple(self._aliasing.values())
        if not self._returns:
            return TranslationResult(
                symbolic=True,
                value=_default_value(self._return_type),
                returns=_false(),
                uses_reals=self._uses_reals,
                aliasing=aliasing,
            )
        value = self._returns[-1][1]
        for condition, candidate in reversed(self._returns[:-1]):
            value = z3.If(condition, candidate, value)
        returns = _disj(*(condition for condition, _ in self._returns))
        return TranslationResult(
            symbolic=True,
            value=value,
            returns=returns,
            uses_reals=self._uses_reals,
            aliasing=aliasing,
        )

    def _check_header(self) -> None:
        fn = self._fn
        for decorator in fn.decorator_list:
            # Resolved like the adapter does: a decorator that merely shares a
            # contract's name (imported from elsewhere, or defined in the module)
            # is a foreign function that may replace the one being translated.
            # A contract library's decorator counts as a contract only when its
            # clauses were read into the spec (ADR 0026).
            library = self._module.library_decorator(decorator)
            if library is not None and library.library in self._libraries:
                continue
            if self._module.decorator_kind(decorator) is None:
                raise _NotSymbolicError(
                    decorator.lineno,
                    f"decorator `@{safe_unparse(decorator)}` may change the function's behaviour",
                )
        # A `global` declaration of the name in any function counts whatever its
        # line: that function may run (and rebind the name) after this `def`.
        rebound = self._module.rebinding_after(fn.name, fn.lineno)
        stars = [line for line in self._module.star_imports if line > fn.lineno]
        if rebound is not None and rebound.startswith("declared"):
            how = f"`{fn.name}` is {rebound} in a function, which may rebind it whenever it runs"
        elif rebound is not None:
            how = f"`{fn.name}` is {rebound} after its definition"
        elif stars:
            how = (
                f"`{fn.name}` is possibly rebound by `from ... import *` at line {stars[0]} "
                "after its definition"
            )
        else:
            how = None
        if how is not None:
            raise _NotSymbolicError(
                fn.lineno, f"{how}, so the function that runs may not be this one"
            )
        if self._module.dynamic_code:
            line, what = self._module.dynamic_code[0]
            raise _NotSymbolicError(
                fn.lineno,
                f"the module {what} (line {line}), which can change at run time what "
                f"`{fn.name}` or the names it uses refer to",
            )
        if _statement_depth(fn.body) > MAX_STATEMENT_DEPTH:
            raise _NotSymbolicError(
                fn.lineno,
                f"statements are nested more than {MAX_STATEMENT_DEPTH} levels deep "
                "(each `elif` adds a level), too deep to analyse",
            )
        args = fn.args
        if args.posonlyargs or args.vararg or args.kwonlyargs or args.kwarg:
            raise _NotSymbolicError(fn.lineno, "only plain positional parameters are supported")
        names = [a.arg for a in args.args]
        expected = [p.name for p in self._params]
        if names != expected:
            raise _NotSymbolicError(
                fn.lineno,
                f"parameters ({', '.join(names)}) do not match the spec's ({', '.join(expected)})",
            )
        for stmt in fn.body:
            for node in _walk_scope(stmt):
                if isinstance(node, (ast.Yield, ast.YieldFrom, ast.Await)):
                    raise _NotSymbolicError(
                        node.lineno,
                        "`yield`/`await` is unsupported: calling the function would not "
                        "simply return a value",
                    )

    # -- statements ------------------------------------------------------------

    def _block(self, body: Sequence[ast.stmt], state: _State) -> _State:
        for stmt in body:
            if state.terminated:
                self._check_unreachable(stmt)
            else:
                state = self._statement(stmt, state)
        return state

    def _check_unreachable(self, stmt: ast.stmt) -> None:
        """Unreachable code is skipped, but it must still be inside the subset."""
        reason = _unsupported_statement(stmt)
        if reason is not None:
            raise _NotSymbolicError(stmt.lineno, reason)
        if isinstance(stmt, ast.If):
            for child in [*stmt.body, *stmt.orelse]:
                self._check_unreachable(child)

    def _statement(self, stmt: ast.stmt, state: _State) -> _State:
        match stmt:
            case ast.Pass():
                return state
            case ast.Expr():
                return self._expression_statement(stmt, state)
            case ast.Assign():
                return self._assign(stmt, state)
            case ast.AnnAssign():
                return self._annotated_assign(stmt, state)
            case ast.AugAssign():
                return self._augmented_assign(stmt, state)
            case ast.If():
                return self._if(stmt, state)
            case ast.Return():
                return self._return(stmt, state)
            case ast.Raise():
                return self._terminate(state)
            case ast.Assert():
                return self._assert(stmt, state)
            case _:
                reason = _unsupported_statement(stmt) or "unsupported statement"
                raise _NotSymbolicError(stmt.lineno, reason)

    def _expression_statement(self, stmt: ast.Expr, state: _State) -> _State:
        if isinstance(stmt.value, ast.Constant):  # docstring, `...`
            return state
        encoded, _ = self._expr(stmt.value, state, condition=False)
        state.active = _conj(state.active, encoded.defined)
        return state

    def _assign(self, stmt: ast.Assign, state: _State) -> _State:
        line = stmt.lineno
        if len(stmt.targets) == 1 and isinstance(stmt.targets[0], (ast.Tuple, ast.List)):
            names = [self._target_name(elt, line) for elt in stmt.targets[0].elts]
            if not isinstance(stmt.value, (ast.Tuple, ast.List)) or len(stmt.value.elts) != len(
                names
            ):
                raise _NotSymbolicError(
                    line,
                    "tuple assignment needs a tuple of names on the left and a tuple "
                    "of the same length on the right",
                )
            # All right-hand sides are evaluated before any name is rebound.
            encoded = [self._expr(v, state, condition=False) for v in stmt.value.elts]
            objects = [
                self._objects_of(v, t, state)
                for v, (_, t) in zip(stmt.value.elts, encoded, strict=True)
            ]
            state.active = _conj(state.active, *(e.defined for e, _ in encoded))
            for name, (enc, t), held in zip(names, encoded, objects, strict=True):
                self._bind(state, name, enc.value, t, line, held)
            return state
        names = [self._target_name(target, line) for target in stmt.targets]
        enc, t = self._expr(stmt.value, state, condition=False)
        held = self._objects_of(stmt.value, t, state)
        state.active = _conj(state.active, enc.defined)
        for name in names:
            self._bind(state, name, enc.value, t, line, held)
        return state

    def _annotated_assign(self, stmt: ast.AnnAssign, state: _State) -> _State:
        line = stmt.lineno
        if stmt.value is None:
            raise _NotSymbolicError(line, "an annotation without a value is not supported")
        name = self._target_name(stmt.target, line)
        try:
            declared = parse_annotation(stmt.annotation, context=f"local `{name}`")
        except UnsupportedExpressionError as exc:
            raise _NotSymbolicError(line, str(exc)) from exc
        enc, t = self._expr(stmt.value, state, condition=False)
        value = enc.value
        self._uses_reals = self._uses_reals or declared.uses_real
        if t != declared:
            if declared.kind is TypeKind.REAL and t.kind is TypeKind.INT:
                value = z3.ToReal(value)
            else:
                raise _NotSymbolicError(
                    line, f"the annotation `{declared}` does not match the value's type {t}"
                )
        state.active = _conj(state.active, enc.defined)
        self._bind(state, name, value, declared, line, self._objects_of(stmt.value, t, state))
        return state

    def _augmented_assign(self, stmt: ast.AugAssign, state: _State) -> _State:
        """``x op= e``: rebinding for immutable values, in-place extension for lists.

        ``xs += e`` calls ``list.__iadd__``, which extends the object ``xs``
        refers to; every other name bound to that object sees the new value.
        Names that refer to it on every path where they are bound get the new
        value too; a name that may or may not refer to it (an alias created on
        one path, or by a conditional expression) is outside the subset.
        """
        line = stmt.lineno
        name = self._target_name(stmt.target, line)
        load = ast.copy_location(ast.Name(id=name, ctx=ast.Load()), stmt.target)
        combined = ast.copy_location(ast.BinOp(left=load, op=stmt.op, right=stmt.value), stmt)
        enc, t = self._expr(combined, state, condition=False)
        state.active = _conj(state.active, enc.defined)
        target = state.locals.get(name)
        if t.kind is not TypeKind.SEQ or target is None:
            self._bind(state, name, enc.value, t, line)
            return state
        objects = target.objects
        for other, local in list(state.locals.items()):
            if other == name:
                continue
            if not (local.objects & objects):
                # Distinct tokens may still be one list: two parameters `f(a, a)`.
                same = self._same_list(objects, local.objects, name, other, line)
                if same is not None:
                    value = _ite(same, enc.value, local.value)
                    state.locals[other] = _Local(value, local.type, local.bound, local.objects)
                continue
            if local.objects != objects or len(objects) != 1:
                raise _NotSymbolicError(
                    line,
                    f"`{name} += ...` extends a list in place, and `{other}` may or may not "
                    "refer to the same list here (path-dependent aliasing is not supported)",
                )
            state.locals[other] = _Local(enc.value, local.type, local.bound, local.objects)
        state.locals[name] = _Local(enc.value, t, _true(), objects)
        return state

    def _same_list(
        self, a: frozenset[int], b: frozenset[int], name: str, other: str, line: int
    ) -> z3.BoolRef | None:
        """When the lists behind token sets ``a`` and ``b`` are one object (``None``: never).

        Only two list parameters of the same declared type can be one object
        without the body making them so; their condition is
        ``same(p, q) = (p!object == q!object) ∧ p == q`` over the input values.
        """
        pairs = [
            (self._parameter_objects[x], self._parameter_objects[y])
            for x in a
            for y in b
            if x in self._parameter_objects and y in self._parameter_objects
        ]
        pairs = [(p, q) for p, q in pairs if p.type == q.type and p.name != q.name]
        if not pairs:
            return None
        if len(a) != 1 or len(b) != 1:
            raise _NotSymbolicError(
                line,
                f"`{name} += ...` extends a list in place, and `{other}` may or may not "
                "refer to the same list here (path-dependent aliasing is not supported)",
            )
        p, q = pairs[0]
        order = [param.name for param in self._params]
        if order.index(p.name) > order.index(q.name):
            p, q = q, p
        found = self._aliasing.get((p.name, q.name))
        if found is None:
            xp, xq = self._inputs[p.name], self._inputs[q.name]
            identity = [z3.Int(f"{_symbol_name(x)}!object") for x in (xp, xq)]
            condition = z3.And(identity[0] == identity[1], xp == xq)
            found = ListAliasing(p.name, q.name, condition)
            self._aliasing[(p.name, q.name)] = found
        return found.condition

    def _if(self, stmt: ast.If, state: _State) -> _State:
        test, _ = self._expr(stmt.test, state, condition=True)
        state.active = _conj(state.active, test.defined)
        condition = test.value
        then_state = self._block(stmt.body, state.fork(condition))
        else_state = self._block(stmt.orelse, state.fork(z3.Not(condition)))
        return self._merge(condition, then_state, else_state, stmt.lineno)

    def _merge(self, condition: z3.BoolRef, then: _State, orelse: _State, line: int) -> _State:
        if then.terminated and orelse.terminated:
            return _State({}, _false(), terminated=True)
        if then.terminated:
            return orelse
        if orelse.terminated:
            return then
        merged: dict[str, _Local] = {}
        names = [*then.locals, *(n for n in orelse.locals if n not in then.locals)]
        for name in names:
            a = then.locals.get(name)
            b = orelse.locals.get(name)
            if a is not None and b is not None:
                if a is b:
                    merged[name] = a
                    continue
                if a.type != b.type:
                    raise _NotSymbolicError(
                        line,
                        f"local `{name}` has type {a.type} on one branch and {b.type} on the other",
                    )
                merged[name] = _Local(
                    _ite(condition, a.value, b.value),
                    a.type,
                    _ite(condition, a.bound, b.bound),
                    a.objects | b.objects,
                )
            elif a is not None:
                merged[name] = _Local(a.value, a.type, _conj(condition, a.bound), a.objects)
            elif b is not None:
                merged[name] = _Local(b.value, b.type, _conj(z3.Not(condition), b.bound), b.objects)
        return _State(merged, _disj(then.active, orelse.active))

    def _return(self, stmt: ast.Return, state: _State) -> _State:
        if stmt.value is None:
            raise _NotSymbolicError(
                stmt.lineno,
                f"bare `return` in a function declared to return {self._return_type}",
            )
        enc, t = self._expr(stmt.value, state, condition=False)
        value = enc.value
        if t != self._return_type:
            if self._return_type.kind is TypeKind.REAL and t.kind is TypeKind.INT:
                value = z3.ToReal(value)
            else:
                raise _NotSymbolicError(
                    stmt.lineno,
                    f"returns a value of type {t}, but `{self._fn.name}` is declared "
                    f"to return {self._return_type}",
                )
        self._returns.append((_conj(state.active, enc.defined), value))
        return self._terminate(state)

    def _assert(self, stmt: ast.Assert, state: _State) -> _State:
        test, _ = self._expr(stmt.test, state, condition=True)
        state.active = _conj(state.active, test.defined, test.value)
        return state

    @staticmethod
    def _terminate(state: _State) -> _State:
        state.active = _false()
        state.terminated = True
        return state

    # -- helpers -----------------------------------------------------------------

    @staticmethod
    def _target_name(target: ast.expr, line: int) -> str:
        if isinstance(target, ast.Name):
            return target.id
        if isinstance(target, ast.Starred):
            reason = "starred assignment targets are not supported"
        elif isinstance(target, ast.Subscript):
            reason = "assignment to a subscript (mutation) is not supported"
        elif isinstance(target, ast.Attribute):
            reason = "assignment to an attribute is not supported"
        elif isinstance(target, (ast.Tuple, ast.List)):
            reason = "nested or chained tuple assignment is not supported"
        else:
            reason = f"unsupported assignment target `{ast.unparse(target)}`"
        raise _NotSymbolicError(line, reason)

    def _bind(
        self,
        state: _State,
        name: str,
        value: z3.ExprRef,
        t: TypeInfo,
        line: int,
        objects: frozenset[int] | None = None,
    ) -> None:
        existing = state.locals.get(name)
        if existing is not None and existing.type != t:
            raise _NotSymbolicError(
                line, f"local `{name}` changes type from {existing.type} to {t}"
            )
        held = objects if objects is not None else self._new_object(t)
        state.locals[name] = _Local(value, t, _true(), held)

    def _new_object(self, t: TypeInfo) -> frozenset[int]:
        """A token for a newly created list (no token for immutable values)."""
        if t.kind is not TypeKind.SEQ:
            return frozenset()
        return frozenset({next(self._objects)})

    def _objects_of(self, node: ast.expr, t: TypeInfo, state: _State) -> frozenset[int]:
        """The list objects the value of ``node`` may be (an existing one, or a new one).

        In the subset only a name and a conditional expression can evaluate to an
        existing list; every other list-valued expression (``a + b``) creates one.
        """
        if t.kind is not TypeKind.SEQ:
            return frozenset()
        if isinstance(node, ast.Name):
            local = state.locals.get(node.id)
            if local is not None:
                return local.objects
        if isinstance(node, ast.IfExp):
            return self._objects_of(node.body, t, state) | self._objects_of(node.orelse, t, state)
        return self._new_object(t)

    def _check_names(self, node: ast.expr, state: _State) -> None:
        line = node.lineno
        for sub in _walk_scope(node):
            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                callee = sub.func.id
                if callee in LOGIC_FUNCTIONS or callee in QUANTIFIER_FUNCTIONS:
                    raise _NotSymbolicError(
                        line,
                        f"call to `{callee}`: it is a Custodes spec helper, not a Python builtin",
                    )
                if callee in self._local_names or callee in self._all_constants:
                    raise _NotSymbolicError(
                        line,
                        f"`{callee}` is not the builtin here (it is a local variable "
                        "or a module constant)",
                    )
                if callee in BUILTIN_FUNCTIONS:
                    self._check_builtin(callee, line)
            elif (
                isinstance(sub, ast.Name)
                and isinstance(sub.ctx, ast.Load)
                and sub.id in self._local_names
                and sub.id not in state.locals
            ):
                raise _NotSymbolicError(
                    line, f"local variable `{sub.id}` is read before any assignment to it"
                )

    def _check_builtin(self, name: str, line: int) -> None:
        """A builtin the module may rebind is not known to be the builtin."""
        own = self._module.bindings.get(name, ())
        if own:
            how = f"line {own[0]}"
        elif self._module.star_imports:
            how = f"possibly, by `from ... import *` at line {self._module.star_imports[0]}"
        else:
            return
        raise _NotSymbolicError(
            line,
            f"`{name}` is rebound at module level ({how}), so the call may not be the builtin",
        )

    def _expr(self, node: ast.expr, state: _State, *, condition: bool) -> tuple[Encoded, TypeInfo]:
        """Type ``node`` with the parser (same rules as specs) and encode it in ``state``."""
        if ast_depth(node) > MAX_EXPRESSION_DEPTH:
            raise _NotSymbolicError(node.lineno, TOO_DEEPLY_NESTED)
        self._check_names(node, state)
        scope = {name: local.type for name, local in state.locals.items()}
        env = {name: local.value for name, local in state.locals.items()}
        bound = {
            name: local.bound for name, local in state.locals.items() if not z3.is_true(local.bound)
        }
        source = safe_unparse(node)
        try:
            expr = parse_expr_node(
                node, scope, constants=self._constants, as_condition=condition, source=source
            )
            self._uses_reals = self._uses_reals or uses_real(expr)
            encoded = _Encoder(env, bound).encode(expr)
        except UnsupportedExpressionError as exc:
            raise _NotSymbolicError(node.lineno, str(exc)) from exc
        except RecursionError as exc:  # only from an already very deep caller stack
            raise _NotSymbolicError(node.lineno, TOO_DEEPLY_NESTED) from exc
        except z3.Z3Exception as exc:
            raise _NotSymbolicError(
                node.lineno, f"cannot encode `{source}`: {_z3_message(exc)}"
            ) from exc
        return encoded, expr.type


def translate_function(
    fn: ast.FunctionDef,
    params: Sequence[Param],
    return_type: TypeInfo,
    inputs: Mapping[str, z3.ExprRef],
    *,
    constants: Mapping[str, ConstValue] | None = None,
    module: ModuleScope | None = None,
    contract_libraries: Collection[ContractLibrary] = (),
) -> TranslationResult:
    """Translate a loop-free function body into Z3 (SSA symbolic execution).

    Supported statements: docstring/constant expression statements, ``pass``,
    other expression statements (evaluated for their exceptions), ``x = e``,
    ``x = y = e``, ``x: T = e``, ``a, b = e1, e2``, ``x op= e``,
    ``if/elif/else``, ``return e``, ``raise …`` and ``assert e``.  Contract
    decorators (``requires``/``ensures``/``invariant``/``spec_meta`` of
    :mod:`custodes`, resolved through ``module``) are ignored, and so are the
    decorators of the ``contract_libraries`` whose clauses were read into the spec
    (:attr:`Implementation.contract_libraries`, ADR 0026); any other decorator
    makes the function non-symbolic.  A call to a builtin
    (``abs``, ``min``, ``max``, ``len``, ``int``, ``float``, ``bool``) that the
    module may rebind makes it non-symbolic too, and so does a module statement
    after the ``def`` that rebinds (or, as ``from m import *``, may rebind) the
    function's own name, a ``global`` declaration of it in any function (at any
    line), and module code that may change names at run time (see
    :attr:`ModuleScope.dynamic_code`): the body translated would not be the one
    that runs.  Statements after a ``return``/``raise`` are unreachable and
    skipped, but must still be supported statements (and their bindings, bare
    annotations ``x: T`` included, still make names local).

    The result also tells whether any float-typed expression was encoded
    (``uses_reals``) and which pairs of list parameters it lets be one object
    (``aliasing``, see the module docstring).

    Args:
        fn: The function definition (line numbers are used in ``reason``).
        params: Its parameters (names must match ``fn``'s, in order).
        return_type: The declared return type.
        inputs: Parameter name → input symbol.
        constants: Module-level literal constants visible to the body.
        module: The scope of the module defining ``fn`` (see :func:`module_scope_of`).
            ``None`` means a module that binds nothing, which is right only for a
            function that does not come from a module: pass the real scope for
            module code (e.g. mutants of an :class:`Implementation`), otherwise a
            module-level ``def abs`` or a foreign ``@requires`` goes unnoticed.

    Returns:
        ``TranslationResult(symbolic=True, value=F(x), returns=R(x))``, or
        ``TranslationResult(symbolic=False, reason="line N: why")`` for anything
        outside the supported subset (never an exception).

    Raises:
        SignatureMismatchError: if ``inputs`` lacks a parameter or has a symbol of
            the wrong sort (a caller error, not a property of the function).
    """
    for param in params:
        symbol = inputs.get(param.name)
        if symbol is None:
            raise SignatureMismatchError(f"no input symbol for parameter `{param.name}`")
        if symbol.sort() != sort_of(param.type):
            raise SignatureMismatchError(
                f"the input symbol for `{param.name}` has sort {symbol.sort()}, "
                f"expected {sort_of(param.type)}"
            )
    scope = module if module is not None else ModuleScope.empty()
    translator = _FunctionTranslator(
        fn, params, return_type, inputs, constants or {}, scope, contract_libraries
    )
    return translator.run()


@functools.lru_cache(maxsize=32)
def _scope_of_source(source: str) -> ModuleScope:
    return ModuleScope.from_source(source)


def module_scope_of(impl: Implementation) -> ModuleScope:
    """The :class:`ModuleScope` of the module ``impl`` comes from (cached per source text).

    Raises:
        SyntaxError, ValueError, RecursionError, MemoryError: if
            ``impl.module_source`` cannot be parsed.
    """
    return _scope_of_source(impl.module_source)


def translate_implementation(
    impl: Implementation,
    spec: SpecIR,
    inputs: Mapping[str, z3.ExprRef],
) -> TranslationResult:
    """Translate ``impl`` against the signature of ``spec``.

    Line numbers in ``reason`` refer to ``impl.module_source``: the function is
    the module's own ``FunctionDef`` (:meth:`Implementation.function_ast`), so
    its line numbers are already module line numbers.  Module
    constants come from ``impl.constants``; decorators and builtins are resolved
    in the scope of ``impl.module_source`` (:func:`module_scope_of`).

    Raises:
        SignatureMismatchError: as for :func:`translate_function`.
    """
    try:
        fn = impl.function_ast()
        module = module_scope_of(impl)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        return TranslationResult(
            symbolic=False,
            reason=f"line {impl.lineno}: cannot parse the source of `{impl.function_name}`: {exc}",
        )
    # `function_ast` comes from the parsed module: its line numbers are module lines.
    return translate_function(
        fn,
        spec.params,
        spec.return_type,
        inputs,
        constants=impl.constants,
        module=module,
        contract_libraries=impl.contract_libraries,
    )
