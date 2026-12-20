"""Generation of valid inputs for the dynamic engines (ARCHITECTURE.md §4.6).

:func:`sample_inputs` returns up to ``count`` distinct inputs ``x`` (parameter
name → JSON-compatible value) with ``D(x) ∧ P(x)``: the domain bounds and every
precondition hold.  Engines 2 and 4 execute functions on these inputs in dynamic
mode, so the samples should be *diverse* and should sit on the *boundaries* where
``<`` and ``<=`` (or ``x > 5`` and ``x > 6``) behave differently.

Sources, merged in this priority order (de-duplicated by a canonical JSON key)
until ``count`` inputs are collected:

1. **Boundary values** per parameter type (``0, ±1, ±2, ±10, ±100,
   ±default_int_bound`` and the domain ends for ``int``; ``0.0, ±0.5, ±1.0,
   ±100.0`` for ``float``; both ``bool`` values; a few short strings and lists),
   combined in a deterministic order: first the diagonal (the ``j``-th value of
   every parameter together), then all combinations by increasing index sum, so
   small combinations come first.  Capped at a quarter of ``count``.
2. **Boundary-targeted Z3 models.**  Comparison atoms ``lhs op rhs`` with numeric
   operands are collected from the preconditions and, when ``impl_ast`` is given,
   from the function's ``if``/``elif``/``while``/``assert``/conditional-expression
   tests over parameters only.  For each atom and ``delta`` in ``(0, 1, -1)``
   (all atoms for ``delta = 0`` first) a model of ``D ∧ P ∧ lhs - rhs == delta``
   is requested.  These inputs separate ``<`` from ``<=`` mutants.
3. **Z3 enumeration**: models of ``D ∧ P`` excluding every input found so far
   (blocking clauses ``Or(xᵢ != vᵢ)``; a ``list`` value is excluded element-wise,
   ``Length(xs) != n ∨ ⋁ xs[i] != vᵢ``, which Z3 decides far faster than a
   disequality with a sequence literal).  Every second query is a *novelty*
   round in which one parameter (in turn) must take a value no collected input
   has, so the enumeration does not vary only one parameter.  Then a few rounds
   push one parameter to a value (or a length) drawn from
   ``random.Random(config.random_seed)``.
4. **Seeded pseudo-random values** of the parameter types, filtered by ``P``:
   ``int`` within the domain bounds or ``±default_int_bound`` (favouring, as
   property-based testing tools do, magnitudes of a few bits, magnitudes of
   every bit size up to the range's, the limits of fixed-width integer types
   and the ends of the range), finite ``float`` (special values including the
   smallest normal and subnormal floats, whole numbers, quarters, short
   decimals, magnitudes of every binary exponent down to the subnormals,
   uniform), both ``bool`` values, printable ASCII ``str`` and lists of at most
   8 characters/elements (with repeated elements); a parameter sometimes
   repeats the value of an earlier parameter of the same type.  The generator is
   ``random.Random`` seeded from ``config.random_seed`` alone.  This source
   replaced Hypothesis: Hypothesis (observed with 6.171.0) also mixes literals
   from every non-installed module the process has imported into its data, so
   the same spec was sampled differently depending on unrelated imports, on
   whether Custodes itself is installed editable, and on Hypothesis's version;
   it also wrote a ``.hypothesis`` cache into the working directory.
5. If inputs are still missing, the Z3 enumeration continues.

All Z3 queries go through :func:`custodes.engines.search.search` (ADR 0007), so
a quantified precondition that Z3 answers ``unknown`` for is retried in bounded
mode, whose models are genuine.  Once one search has needed that retry, later
queries are built in bounded mode for both of search's attempts, because the
unbounded query of such a spec can cost a full timeout on every sample; an
``unsat`` answer then no longer counts as a proof (see below).  After
``_MAX_UNKNOWN_SEARCHES`` ``unknown`` searches the Z3 sources stop.  Queries
*prefer* readable values: printable
ASCII strings, lists of at most 8 elements and numbers within
``±default_int_bound``; a query that has no model under these preferences is
asked again without them.  Queries over ``int``/``float``/``bool`` parameters
ask for small models (:func:`~custodes.solver.check_minimized`); with ``str`` or
``list`` parameters they do not, because Z3's minimisation over sequence
lengths was measured to be 10-100 times slower and to time out.

Every input is checked concretely before it is returned: its values have the
parameter types, lie within the domain bounds and satisfy every Python
precondition under :func:`custodes.ir.evaluator.all_hold`.  This filters Z3
``Real`` models that change when converted to ``float``; an
:class:`~custodes.errors.EvaluationLimitError` (the evaluator's resource limit)
and a model value that has no Python counterpart (``ValueError``) skip the
candidate.  When the unbounded enumeration query of ``D ∧ P`` without
preferences is ``unsat``, every valid input has been found and sampling stops.

**SMT-LIB preconditions** cannot be evaluated concretely.  For a spec with any
SMT-LIB precondition only the Z3 sources (2, 3 and 5) are used; their atoms are
read from the Z3 terms, and their inputs are concrete models of ``D ∧ P`` whose
Python preconditions (if any) are still checked concretely.

The output is a deterministic function of the spec, ``config``, ``count`` and
``impl_ast``: every Z3 query runs in a fresh context (ARCHITECTURE.md §3.5), all
budgets are counts (never elapsed time) and the pseudo-random source is seeded
from ``config.random_seed`` (nothing else in the process affects it).  Two
caveats inherited from Z3: a query near ``config.timeout_ms`` can be decided on
one machine and time out on another, and the unbounded answer for quantified
queries was observed to change within a process (engines/search.py), so for such
specs *which* genuine witnesses are found could depend on what ran before.  The
cause found, definitions that SMT-LIB parsing left in Z3's main context, is fixed
(ADR 0019): loading ``.smt2`` files no longer changes the samples.
Sampling starts no thread and works the same inside a Hypothesis test.
"""

from __future__ import annotations

import ast
import copy
import enum
import itertools
import json
import math
import random
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

import z3
from pydantic import JsonValue

from custodes.config import AuditConfig
from custodes.engines.search import SearchOutcome, search
from custodes.errors import CustodesError, EvaluationLimitError, UnsupportedExpressionError
from custodes.ir.evaluator import all_hold
from custodes.ir.parser import parse_expr_node, safe_unparse
from custodes.ir.schema import (
    Clause,
    Compare,
    Expr,
    Quantifier,
    SpecIR,
    TypeInfo,
    TypeKind,
    direct_children,
    free_names,
)
from custodes.ir.z3_encoder import SpecEncoding, encode_expr, encode_spec
from custodes.reporting.models import SolverStatus
from custodes.solver import model_values, string_val

__all__ = ["MAX_SAMPLED_LENGTH", "sample_inputs"]

_Inputs = dict[str, JsonValue]
"""One input: parameter name → value, in parameter declaration order."""

MAX_SAMPLED_LENGTH = 8
"""Preferred maximum length of sampled ``str`` and ``list`` values (Z3 and source 4)."""

_INT_BOUNDARY: tuple[int, ...] = (0, 1, -1, 2, -2, 10, -10, 100, -100)
_FLOAT_BOUNDARY: tuple[float, ...] = (0.0, 0.5, -0.5, 1.0, -1.0, 100.0, -100.0)
_STR_BOUNDARY: tuple[str, ...] = ("", "a", "ab", "A1", " ")
_LIST_BOUNDARY: dict[TypeKind, tuple[list[Any], ...]] = {
    TypeKind.INT: ([], [0], [1, 2, 3], [3, 2, 1], [-1, 0, 1], [5, 5]),
    TypeKind.REAL: ([], [0.0], [1.0, 2.0, 3.0], [3.0, 2.0, 1.0], [-1.0, 0.0, 1.0], [0.5, 0.5]),
    TypeKind.BOOL: ([], [False], [True], [False, True], [True, False], [True, True]),
    TypeKind.STR: ([], [""], ["a", "b", "c"], ["c", "b", "a"], ["", "a", "ab"], ["a", "a"]),
}

_BOUNDARY_TRIES_PER_SAMPLE = 32
"""Boundary combinations evaluated per boundary sample wanted (plus a constant)."""

_ATOM_DELTAS = (0, 1, -1)
_MAX_ATOMS = 16
"""Most comparison atoms queried (each costs up to three searches)."""

_MAX_SPREAD_ROUNDS = 8
_MAX_BLOCKED_LENGTH = 64
"""Longest model sequence blocked element by element (longer ones use one disequality)."""
_MAX_UNKNOWN_SEARCHES = 4
"""After this many ``unknown`` searches the Z3 sources stop (each can cost two timeouts)."""

_MIN_RANDOM_DRAWS = 50
_MAX_RANDOM_DRAWS = 2000
_RANDOM_DRAWS_PER_SAMPLE = 5
"""Pseudo-random candidates drawn per missing sample (source 4), within the two bounds."""

_RANDOM_SOURCE_LABEL = "custodes-sampling-random-source"
"""Mixed into the seed of source 4, so it does not replay the spread rounds' draws."""

_SMALL_BITS = (0, 1, 2, 3, 4, 6, 8, 12, 16)
"""Bit sizes of the "small" ints source 4 favours (offsets around 0 or the range's nearest end)."""

_INT_WIDTHS = (7, 8, 15, 16, 31, 32, 53, 63, 64)
"""``k`` of the fixed-width limits ``±2**k`` (and their neighbours) source 4 draws when in range."""

_MAX_FLOAT_INT = int(sys.float_info.max)
"""The largest finite float as an ``int``; float sampling clamps integer bounds to ``±`` this."""

_FLOAT_SPECIALS = (
    0.0,
    -0.0,
    0.5,
    -0.5,
    1.0,
    -1.0,
    0.1,
    1e-9,
    -1e-9,
    sys.float_info.epsilon,
    -sys.float_info.epsilon,
    2.0**-149,  # the smallest float32 subnormal
    2.0**-126,  # the smallest float32 normal
    1e-300,
    -1e-300,
    sys.float_info.min,  # the smallest normal float
    -sys.float_info.min,
    5e-324,  # the smallest subnormal float
    -5e-324,
)
"""Values source 4 draws as they are: tiny magnitudes make squares and products underflow."""
_MIN_FLOAT_EXPONENT = -1073
"""``math.ldexp(0.5, -1073)`` is the smallest subnormal float (``5e-324``)."""
_REPEAT_PARAMETER_PROBABILITY = 0.15
"""Chance that a parameter repeats the value of an earlier parameter of the same type."""
_FLOAT_FRACTIONS = (0.25, 0.5, 0.75, -0.25, -0.5)
_FLOAT_EXPONENTS = (-4, -2, -1, 0, 0, 1, 2, 3, 4, 8)
"""``k`` of the ``2**k`` neighbourhoods of the range's point nearest 0 that source 4 samples."""

_COMMON_CHARACTERS = "aabc AZz019-_.,"
"""Characters source 4 favours in strings (repeats and separators, letters and digits)."""

_LENGTH_CHOICES = (0, 1, 1, 2, 2, 3, 3, 4, 5, 6, 7, 8)
_REPEAT_PROBABILITY = 0.2
"""Chance that a list element repeats an earlier one (duplicates matter to sorting code)."""

_PRINTABLE = (" ", "~")
"""First and last printable ASCII character (the range Z3 strings are steered to)."""

_ORDER_AND_EQUALITY = frozenset({"eq", "ne", "lt", "le", "gt", "ge"})
_Z3_COMPARISONS = frozenset({z3.Z3_OP_LE, z3.Z3_OP_LT, z3.Z3_OP_GE, z3.Z3_OP_GT, z3.Z3_OP_EQ})
_SCOPE_BARRIERS = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.Lambda,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
)
"""Nodes that open a new scope: their names need not be the function's parameters."""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def sample_inputs(
    spec: SpecIR,
    config: AuditConfig,
    *,
    count: int | None = None,
    impl_ast: ast.FunctionDef | None = None,
) -> list[dict[str, JsonValue]]:
    """Return up to ``count`` distinct inputs satisfying the domain bounds and ``P``.

    See the module docstring for the sources and their order.  Fewer than
    ``count`` inputs are returned (possibly none) when ``P`` has fewer solutions,
    when Z3 cannot find more, or when the candidates fail the concrete check; a
    precondition with few or no solutions never raises.

    Args:
        spec: The spec whose parameters are sampled (postconditions are ignored).
        config: ``dynamic_samples`` (default ``count``), ``default_int_bound``,
            ``random_seed``, ``quantifier_bound`` and the solver settings.
        count: Number of inputs wanted (default ``config.dynamic_samples``).
        impl_ast: The implementation; the comparisons in its branch tests over
            parameters become boundary targets as well.

    Returns:
        Inputs in source-priority order; each maps every parameter name (in
        declaration order) to a value of the parameter's type.  For Python
        preconditions every input satisfies them under
        :func:`~custodes.ir.evaluator.all_hold`; SMT-LIB preconditions are
        satisfied by the Z3 model the input was read from (they cannot be
        evaluated concretely, so for ``float`` parameters this holds up to the
        rounding of the model's ``Real`` value).

    Raises:
        ValueError: if ``count`` is negative.
        CustodesError: (e.g. ``SpecParseError``) if a spec with an SMT-LIB
            precondition cannot be encoded.  A spec with Python preconditions
            only that cannot be encoded is sampled without Z3 instead.

    Example:
        >>> from custodes.ir.parser import build_spec
        >>> from custodes.ir.schema import INT, Param
        >>> spec = build_spec("f", [Param(name="x", type=INT)], INT, requires=["x * x == 49"])
        >>> sorted(s["x"] for s in sample_inputs(spec, AuditConfig(), count=10))
        [-7, 7]
    """
    target = config.dynamic_samples if count is None else count
    if target < 0:
        raise ValueError(f"count must be >= 0, got {count}")
    if target == 0:
        return []
    concrete = all(clause.expr is not None for clause in spec.preconditions)
    collector = _Collector(spec, target)
    solver = _solver_source(spec, config, collector, concrete=concrete)
    share = -(-target // 4)
    if concrete:
        _boundary_source(spec, config, collector, cap=share)
    if solver is None:
        if concrete:
            _random_source(spec, config, collector)
        return collector.samples
    solver.boundary_atoms(_atoms(spec, solver.encoding(None), impl_ast))
    end = solver.enumerate(share, spread=True)
    if end is not _End.EXHAUSTED and concrete and not collector.full:
        _random_source(spec, config, collector)
    if end is not _End.EXHAUSTED and not collector.full:
        solver.enumerate(target, spread=False)
    return collector.samples


# ---------------------------------------------------------------------------
# Collection and the concrete check
# ---------------------------------------------------------------------------


def _key(inputs: Mapping[str, JsonValue]) -> str:
    """Canonical JSON text of an input (distinguishes ``1``, ``1.0`` and ``True``)."""
    return json.dumps(inputs, sort_keys=True)


def _conforms(value: Any, t: TypeInfo) -> bool:
    """``value`` is a Python value of type ``t`` (``bool`` is not an ``int`` here)."""
    if t.kind is TypeKind.INT:
        return isinstance(value, int) and not isinstance(value, bool)
    if t.kind is TypeKind.REAL:
        return isinstance(value, float) and math.isfinite(value)
    if t.kind is TypeKind.BOOL:
        return isinstance(value, bool)
    if t.kind is TypeKind.STR:
        return isinstance(value, str)
    return (
        isinstance(value, list)
        and t.elem is not None
        and all(_conforms(item, t.elem) for item in value)
    )


class _Collector:
    """The accepted inputs: distinct, type-correct, in the domain and satisfying ``P``."""

    def __init__(self, spec: SpecIR, target: int) -> None:
        self._spec = spec
        self._target = target
        self._python_pre: list[Clause] = [c for c in spec.preconditions if c.expr is not None]
        self._keys: set[str] = set()
        self.samples: list[_Inputs] = []

    @property
    def full(self) -> bool:
        """True once ``count`` inputs are collected."""
        return len(self.samples) >= self._target

    @property
    def missing(self) -> int:
        """How many inputs are still wanted."""
        return self._target - len(self.samples)

    def offer(self, inputs: Mapping[str, Any]) -> bool:
        """Accept ``inputs`` if it is new and valid; return whether it was accepted."""
        if self.full:
            return False
        key = _key(inputs)
        if key in self._keys or not self._valid(inputs):
            return False
        self._keys.add(key)
        self.samples.append({p.name: copy.deepcopy(inputs[p.name]) for p in self._spec.params})
        return True

    def _valid(self, inputs: Mapping[str, Any]) -> bool:
        spec = self._spec
        if set(inputs) != {p.name for p in spec.params}:
            return False
        if not all(_conforms(inputs[p.name], p.type) for p in spec.params):
            return False
        for name, (lo, hi) in spec.meta.domain_bounds.items():
            value = inputs.get(name)
            if isinstance(value, bool) or not isinstance(value, int | float):
                return False
            if not lo <= value <= hi:
                return False
        try:
            return all_hold(self._python_pre, inputs)
        except EvaluationLimitError:  # a resource limit: unknown, so not a sample
            return False


# ---------------------------------------------------------------------------
# Source 1: boundary values
# ---------------------------------------------------------------------------


def _unique(values: Sequence[JsonValue]) -> list[JsonValue]:
    """``values`` without repeats (by JSON text, so ``1`` and ``1.0`` both stay), in order."""
    seen: set[str] = set()
    out: list[JsonValue] = []
    for value in values:
        key = json.dumps(value)
        if key not in seen:
            seen.add(key)
            out.append(value)
    return out


def _boundary_values(
    t: TypeInfo, bounds: tuple[int, int] | None, config: AuditConfig
) -> list[JsonValue]:
    """Boundary values of one parameter, most important first."""
    values: list[JsonValue]
    if t.kind is TypeKind.INT:
        limit = config.default_int_bound
        general: list[JsonValue] = [*_INT_BOUNDARY, limit, -limit]
        if bounds is None:
            return _unique(general)
        lo, hi = bounds
        values = [lo, hi, *general, lo + 1, hi - 1]
        return _unique([v for v in values if isinstance(v, int) and lo <= v <= hi])
    if t.kind is TypeKind.REAL:
        if bounds is None:
            return list(_FLOAT_BOUNDARY)
        lo, hi = bounds
        values = [_as_float(lo), _as_float(hi), *_FLOAT_BOUNDARY]
        return _unique([v for v in values if isinstance(v, float) and lo <= v <= hi])
    if t.kind is TypeKind.BOOL:
        return [False, True]
    if t.kind is TypeKind.STR:
        return list(_STR_BOUNDARY)
    if t.elem is None:  # pragma: no cover - TypeInfo guarantees an element type
        return [[]]
    return [list(v) for v in _LIST_BOUNDARY[t.elem.kind]]


def _compositions(total: int, sizes: Sequence[int]) -> Iterator[tuple[int, ...]]:
    """Index tuples ``i`` with ``sum(i) == total`` and ``i[k] < sizes[k]``, lexicographically."""
    if len(sizes) == 1:
        if total < sizes[0]:
            yield (total,)
        return
    rest = sum(size - 1 for size in sizes[1:])
    for first in range(max(0, total - rest), min(sizes[0] - 1, total) + 1):
        for tail in _compositions(total - first, sizes[1:]):
            yield (first, *tail)


def _diagonal_order(sizes: Sequence[int]) -> Iterator[tuple[int, ...]]:
    """All index tuples of ``product(range(s) for s in sizes)``, diagonal first.

    First ``(j, j, …, j)`` for ``j = 0, 1, …`` (an index past a parameter's last
    value is clamped to it), so every value of every parameter is tried early;
    then every remaining tuple by increasing index sum, so small combinations
    come before large ones.
    """
    if not sizes:
        yield ()
        return
    if min(sizes) <= 0:
        return
    emitted: set[tuple[int, ...]] = set()
    for j in range(max(sizes)):
        diagonal = tuple(min(j, size - 1) for size in sizes)
        if diagonal not in emitted:
            emitted.add(diagonal)
            yield diagonal
    for total in range(sum(size - 1 for size in sizes) + 1):
        for index in _compositions(total, sizes):
            if index not in emitted:
                yield index


def _boundary_source(spec: SpecIR, config: AuditConfig, collector: _Collector, *, cap: int) -> None:
    """Offer boundary combinations until ``cap`` are accepted (or the try budget ends)."""
    columns = [
        _boundary_values(p.type, spec.meta.domain_bounds.get(p.name), config) for p in spec.params
    ]
    tries = _BOUNDARY_TRIES_PER_SAMPLE * cap + 64
    accepted = 0
    for index in itertools.islice(_diagonal_order([len(c) for c in columns]), tries):
        if accepted >= cap or collector.full:
            return
        inputs = {
            p.name: column[i] for p, column, i in zip(spec.params, columns, index, strict=True)
        }
        if collector.offer(inputs):
            accepted += 1


# ---------------------------------------------------------------------------
# Source 2: comparison atoms
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Atom:
    """A comparison ``lhs op rhs`` with numeric operands over parameters only.

    Exactly one of ``ir`` (a Python clause or implementation test, encoded per
    query so the encoding matches the query's quantifier bound) and ``terms`` (Z3
    terms read from an SMT-LIB precondition) is set.
    """

    key: tuple[str, str]
    ir: tuple[Expr, Expr] | None = None
    terms: tuple[z3.ExprRef, z3.ExprRef] | None = None

    def constraints(self, enc: SpecEncoding, bound: int | None, delta: int) -> list[z3.BoolRef]:
        """``lhs - rhs == delta`` (with the operands' definedness and exactness)."""
        if self.terms is not None:
            lhs, rhs = self.terms
            extra: list[z3.BoolRef] = []
        else:
            assert self.ir is not None
            left = encode_expr(self.ir[0], enc.inputs, quantifier_bound=bound)
            right = encode_expr(self.ir[1], enc.inputs, quantifier_bound=bound)
            lhs, rhs = left.value, right.value
            extra = [left.defined, right.defined, left.exact, right.exact]
        if lhs.is_real() or rhs.is_real():
            lhs = z3.ToReal(lhs) if lhs.is_int() else lhs
            rhs = z3.ToReal(rhs) if rhs.is_int() else rhs
            return [*extra, lhs - rhs == z3.RealVal(delta)]
        return [*extra, lhs - rhs == z3.IntVal(delta)]


def _ir_atoms(expr: Expr, params: frozenset[str]) -> list[tuple[Expr, Expr]]:
    """Numeric comparison pairs in ``expr`` (pre-order) whose names are all parameters.

    A chain ``a < b <= c`` gives ``(a, b)`` and ``(b, c)``.  Comparisons that
    mention a variable bound by an enclosing quantifier are skipped.
    """
    out: list[tuple[Expr, Expr]] = []
    stack: list[tuple[Expr, frozenset[str]]] = [(expr, frozenset())]
    while stack:
        node, bound = stack.pop()
        if isinstance(node, Compare):
            for op, lhs, rhs in zip(node.ops, node.operands, node.operands[1:], strict=False):
                if op not in _ORDER_AND_EQUALITY:
                    continue
                if not (lhs.type.is_numeric and rhs.type.is_numeric):
                    continue
                names = free_names(lhs) | free_names(rhs)
                if names and names <= params and not names & bound:
                    out.append((lhs, rhs))
        if isinstance(node, Quantifier):
            children = [(node.lo, bound), (node.hi, bound), (node.body, bound | {node.var})]
        else:
            children = [(child, bound) for child in direct_children(node)]
        stack.extend(reversed(children))
    return out


def _uninterpreted_constants(term: z3.ExprRef) -> set[str] | None:
    """Names of the free constants of ``term``; ``None`` if it has bound variables.

    Z3 terms are DAGs (``let`` shares subterms), so each distinct subterm is
    visited once: a tree walk takes time exponential in the ``let`` depth.
    """
    names: set[str] = set()
    seen: set[int] = set()
    stack = [term]
    while stack:
        node = stack.pop()
        ident = node.get_id()
        if ident in seen:
            continue
        seen.add(ident)
        if z3.is_var(node) or z3.is_quantifier(node):
            return None
        if z3.is_const(node) and node.decl().kind() == z3.Z3_OP_UNINTERPRETED:
            names.add(node.decl().name())
        stack.extend(node.children())
    return names


def _z3_atoms(term: z3.ExprRef, params: frozenset[str]) -> list[tuple[z3.ExprRef, z3.ExprRef]]:
    """Arithmetic comparisons in an SMT-LIB precondition (outside quantifiers) over parameters.

    Each distinct subterm of the DAG is visited once (see
    :func:`_uninterpreted_constants`), so a shared comparison is one atom.
    """
    out: list[tuple[z3.ExprRef, z3.ExprRef]] = []
    seen: set[int] = set()
    stack = [term]
    while stack:
        node = stack.pop()
        ident = node.get_id()
        if ident in seen:
            continue
        seen.add(ident)
        if z3.is_quantifier(node) or not z3.is_app(node):
            continue
        if node.decl().kind() in _Z3_COMPARISONS and node.num_args() == 2:
            lhs, rhs = node.arg(0), node.arg(1)
            if z3.is_arith(lhs) and z3.is_arith(rhs):
                names = _uninterpreted_constants(node)
                if names and names <= params:
                    out.append((lhs, rhs))
        stack.extend(reversed(node.children()))
    return out


def _branch_tests(fn: ast.FunctionDef) -> list[ast.expr]:
    """Tests of ``if``/``elif``/``while``/``assert``/conditional expressions, in source order."""
    tests: list[ast.expr] = []
    stack: list[ast.AST] = list(reversed(fn.body))
    while stack:
        node = stack.pop()
        if isinstance(node, _SCOPE_BARRIERS):
            continue
        if isinstance(node, ast.If | ast.While | ast.IfExp | ast.Assert):
            tests.append(node.test)
        stack.extend(reversed(list(ast.iter_child_nodes(node))))
    return tests


def _test_leaves(test: ast.expr) -> list[ast.expr]:
    """The operands of ``and``/``or``/``not`` in a test, so each is parsed on its own."""
    leaves: list[ast.expr] = []
    stack = [test]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.BoolOp):
            stack.extend(reversed(node.values))
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            stack.append(node.operand)
        else:
            leaves.append(node)
    return leaves


def _nested_comparisons(node: ast.expr) -> list[ast.Compare]:
    """``ast.Compare`` nodes strictly inside ``node`` (not inside a nested scope)."""
    found: list[ast.Compare] = []
    stack: list[ast.AST] = list(reversed(list(ast.iter_child_nodes(node))))
    while stack:
        current = stack.pop()
        if isinstance(current, _SCOPE_BARRIERS):
            continue
        if isinstance(current, ast.Compare):
            found.append(current)
        stack.extend(reversed(list(ast.iter_child_nodes(current))))
    return found


def _parse_test(node: ast.expr, scope: Mapping[str, TypeInfo]) -> Expr | None:
    """``node`` as a condition over the parameters, or ``None`` if it is not one."""
    try:
        return parse_expr_node(node, scope, as_condition=True, source=safe_unparse(node))
    except (UnsupportedExpressionError, RecursionError):
        return None


def _implementation_atoms(fn: ast.FunctionDef, spec: SpecIR) -> list[tuple[Expr, Expr]]:
    """Comparison atoms of the function's branch tests whose names are all parameters.

    Each ``and``/``or``/``not`` operand of a test is parsed on its own in the
    parameter scope; if it does not parse (it uses a local, a call or unsupported
    syntax), the comparisons inside it are tried one by one.
    """
    scope = spec.param_types
    params = frozenset(scope)
    atoms: list[tuple[Expr, Expr]] = []
    for test in _branch_tests(fn):
        for leaf in _test_leaves(test):
            parsed = _parse_test(leaf, scope)
            candidates = [parsed] if parsed is not None else []
            if parsed is None:
                candidates = [
                    expr
                    for expr in (_parse_test(c, scope) for c in _nested_comparisons(leaf))
                    if expr is not None
                ]
            for expr in candidates:
                atoms.extend(_ir_atoms(expr, params))
    return atoms


def _encodable(pair: tuple[Expr, Expr], inputs: Mapping[str, z3.ExprRef]) -> bool:
    """Whether both operands can be encoded (e.g. no non-finite float literal)."""
    try:
        for side in pair:
            encode_expr(side, inputs)
    except (UnsupportedExpressionError, RecursionError, z3.Z3Exception):
        return False
    return True


def _atoms(spec: SpecIR, enc: SpecEncoding, impl_ast: ast.FunctionDef | None) -> list[_Atom]:
    """Distinct boundary atoms: preconditions (clause order), then implementation tests."""
    params = frozenset(p.name for p in spec.params)
    atoms: list[_Atom] = []
    seen: set[tuple[str, str]] = set()

    def add(atom: _Atom) -> None:
        if atom.key not in seen and len(atoms) < _MAX_ATOMS:
            seen.add(atom.key)
            atoms.append(atom)

    def add_ir(pairs: Sequence[tuple[Expr, Expr]]) -> None:
        for pair in pairs:
            left, right = sorted(side.model_dump_json() for side in pair)
            if (left, right) not in seen and _encodable(pair, enc.inputs):
                add(_Atom(key=(left, right), ir=pair))

    for index, clause in enumerate(spec.preconditions):
        if clause.expr is not None:
            add_ir(_ir_atoms(clause.expr, params))
            continue
        for lhs, rhs in _z3_atoms(enc.pre[index].value, params):
            left, right = sorted((lhs.sexpr(), rhs.sexpr()))
            add(_Atom(key=("smt", f"{left}\n{right}"), terms=(lhs, rhs)))
    if impl_ast is not None:
        add_ir(_implementation_atoms(impl_ast, spec))
    return atoms


# ---------------------------------------------------------------------------
# Sources 2, 3 and 5: Z3
# ---------------------------------------------------------------------------


class _End(enum.Enum):
    """Why an enumeration stopped."""

    EXHAUSTED = "exhausted"  # unbounded D ∧ P ∧ blocks (no preferences) is unsat
    STOPPED = "stopped"  # unknown, the unknown budget, or the attempt budget
    BUDGET = "budget"  # found as many inputs as asked for (or the collector is full)


def _literal(value: JsonValue, t: TypeInfo) -> z3.ExprRef:
    """The Z3 literal of a scalar Python value of type ``t``.

    Raises:
        ValueError: if ``value`` does not have the scalar type ``t`` or a string
            is outside Z3's alphabet.
    """
    if t.kind is TypeKind.INT and isinstance(value, int) and not isinstance(value, bool):
        return z3.IntVal(value)
    if t.kind is TypeKind.REAL and isinstance(value, float) and math.isfinite(value):
        exact = Fraction(value)
        return z3.Q(exact.numerator, exact.denominator)
    if t.kind is TypeKind.BOOL and isinstance(value, bool):
        return z3.BoolVal(value)
    if t.kind is TypeKind.STR and isinstance(value, str):
        return string_val(value)
    raise ValueError(f"{value!r} is not a scalar value of type {t}")


def _any_of(parts: Sequence[z3.BoolRef]) -> z3.BoolRef:
    """``Or(parts)`` (``False`` when empty)."""
    if not parts:
        return z3.BoolVal(False)
    return parts[0] if len(parts) == 1 else z3.Or(*parts)


def _seq_differs(symbol: z3.ExprRef, items: Sequence[z3.ExprRef]) -> z3.BoolRef:
    """``symbol`` is not the sequence ``items``, stated element-wise.

    Equivalent to ``symbol != Concat(Unit(item), ...)``, but Z3 decides it far
    faster: the literal form was measured to time out for ``list[str]`` after a
    handful of blocking clauses, the element-wise form answers in milliseconds.
    """
    return _any_of(
        [z3.Length(symbol) != len(items), *(symbol[i] != item for i, item in enumerate(items))]
    )


def _value_differs(symbol: z3.ExprRef, value: JsonValue, t: TypeInfo) -> z3.BoolRef:
    """``symbol != value`` for a Python value of type ``t`` (``ValueError`` otherwise)."""
    if t.kind is TypeKind.SEQ:
        if t.elem is None or not isinstance(value, list):
            raise ValueError(f"{value!r} is not a value of type {t}")
        elem = t.elem
        return _seq_differs(symbol, [_literal(item, elem) for item in value])
    return symbol != _literal(value, t)


def _model_differs(symbol: z3.ExprRef, model: z3.ModelRef) -> z3.BoolRef:
    """``symbol`` differs from its value in ``model`` (sequences element-wise when short)."""
    sort = symbol.sort()
    if isinstance(sort, z3.SeqSortRef) and not sort.is_string():
        length = model.eval(z3.Length(symbol), model_completion=True)
        if z3.is_int_value(length) and length.as_long() <= _MAX_BLOCKED_LENGTH:
            items = [model.eval(symbol[i], model_completion=True) for i in range(length.as_long())]
            return _seq_differs(symbol, items)
    return symbol != model.eval(symbol, model_completion=True)


def _preferences(spec: SpecIR, inputs: Mapping[str, z3.ExprRef], limit: int) -> list[z3.BoolRef]:
    """Constraints that steer models to readable values (dropped when unsatisfiable)."""
    printable = z3.Star(z3.Range(*_PRINTABLE))
    prefs: list[z3.BoolRef] = []

    def readable(term: z3.ExprRef, t: TypeInfo) -> list[z3.BoolRef]:
        if t.kind in (TypeKind.INT, TypeKind.REAL):
            return [term >= -limit, term <= limit]
        if t.kind is TypeKind.STR:
            return [z3.InRe(term, printable)]
        return []

    for param in spec.params:
        symbol = inputs[param.name]
        t = param.type
        if t.kind is TypeKind.SEQ and t.elem is not None:
            prefs.append(z3.Length(symbol) <= MAX_SAMPLED_LENGTH)
            for k in range(MAX_SAMPLED_LENGTH):
                for pref in readable(symbol[k], t.elem):
                    prefs.append(z3.Implies(k < z3.Length(symbol), pref))
        elif param.name not in spec.meta.domain_bounds:  # D already bounds the others
            prefs.extend(readable(symbol, t))
    return prefs


_Extra = Callable[[SpecEncoding, int | None], list[z3.BoolRef]]
"""Query-specific constraints for an encoding with a given quantifier bound."""


class _SolverSource:
    """Z3-backed candidates: every query is ``D ∧ P ∧ side ∧ extra ∧ preferences ∧ blocks``.

    ``blocks`` exclude every input already collected and every model already
    returned, so each satisfiable query yields an input not seen before.
    """

    def __init__(
        self, spec: SpecIR, config: AuditConfig, collector: _Collector, enc: SpecEncoding
    ) -> None:
        self._spec = spec
        self._pre_spec = enc.spec
        self._config = config
        self._collector = collector
        self._encodings: dict[int | None, SpecEncoding] = {None: enc}
        self._symbols = list(enc.inputs.values())
        self._preferences = _preferences(spec, enc.inputs, config.default_int_bound)
        self._use_preferences = bool(self._preferences)
        self._blocks: list[z3.BoolRef] = []
        self._blocked: set[str] = set()
        self._synced = 0
        self._unknowns = 0
        # Set once a search needed the bounded retry: the unbounded query is then
        # skipped (it can cost a full timeout every time), see `_search`.
        self._bounded_only = False
        self._minimize = all(
            p.type.kind in (TypeKind.INT, TypeKind.REAL, TypeKind.BOOL) for p in spec.params
        )
        self._novel = list(range(len(spec.params)))  # parameters that may still take new values
        self._novel_turn = 0
        self._reals = [i for i, p in enumerate(spec.params) if p.type.kind is TypeKind.REAL]
        self._gap_turn = 0
        self._gap_tried: set[tuple[int, float]] = set()
        self._outer_fail: dict[tuple[int, int], float] = {}  # (param, ±1) -> value without a model

    def encoding(self, bound: int | None) -> SpecEncoding:
        """The preconditions encoded with quantifier bound ``bound`` (cached)."""
        enc = self._encodings.get(bound)
        if enc is None:
            enc = encode_spec(self._pre_spec, quantifier_bound=bound)
            self._encodings[bound] = enc
        return enc

    @property
    def _gave_up(self) -> bool:
        return self._unknowns >= _MAX_UNKNOWN_SEARCHES

    def _sync_blocks(self) -> None:
        """Block the inputs other sources collected since the last query."""
        samples = self._collector.samples
        for sample in samples[self._synced :]:
            key = _key(sample)
            if key in self._blocked:
                continue
            self._blocked.add(key)
            try:
                parts = [
                    _value_differs(symbol, sample[p.name], p.type)
                    for symbol, p in zip(self._symbols, self._spec.params, strict=True)
                ]
            except ValueError:  # pragma: no cover - collected inputs always conform
                continue
            self._blocks.append(_any_of(parts))
        self._synced = len(samples)

    @property
    def decides_unsat(self) -> bool:
        """Whether an ``unsat`` search outcome is a proof (it is not in bounded-only mode)."""
        return not self._bounded_only

    def _search(self, extra: _Extra | None, *, preferences: bool) -> SearchOutcome:
        """One :func:`~custodes.engines.search.search` for ``D ∧ P ∧ side ∧ extra ∧ … ∧ blocks``.

        Once a search has needed the bounded retry, the queries are built in
        bounded mode for both of search's attempts (*bounded-only* mode): the
        unbounded query of such a spec is ``unknown``, sometimes only after the
        full timeout, and would cost that on every sample.  Bounded models with
        the side condition are still genuine; only an ``unsat`` answer no longer
        proves anything (:attr:`decides_unsat`).
        """
        self._sync_blocks()
        blocks = list(self._blocks)
        prefs = self._preferences if preferences else []
        fixed = self._config.quantifier_bound if self._bounded_only else None

        def build(bound: int | None) -> tuple[list[z3.BoolRef], list[z3.ExprRef]]:
            effective = fixed if fixed is not None else bound
            enc = self.encoding(effective)
            constraints = [enc.domain, enc.precondition(), enc.side_condition()]
            if extra is not None:
                constraints.extend(extra(enc, effective))
            constraints.extend(prefs)
            constraints.extend(blocks)
            return constraints, list(enc.inputs.values())

        outcome = search(build, self._config, minimize=self._minimize)
        if outcome.bounded:
            self._bounded_only = True
        if outcome.status is SolverStatus.UNKNOWN:
            self._unknowns += 1
        return outcome

    def _solve(self, extra: _Extra | None, *, sticky: bool) -> tuple[SearchOutcome, bool]:
        """Search with the preferences, then without them if that has no model.

        Returns the outcome and whether it came from a query *with* preferences.
        ``sticky`` drops the preferences for all later queries once they fail
        (used by the enumeration: the preferred region is then exhausted).
        """
        if self._use_preferences:
            outcome = self._search(extra, preferences=True)
            if outcome.status is SolverStatus.SAT or self._gave_up:
                return outcome, True
            if sticky:
                self._use_preferences = False
        return self._search(extra, preferences=False), False

    def _take(self, outcome: SearchOutcome) -> bool:
        """Block the model's input values and offer them; return whether one was accepted."""
        model = outcome.model
        assert model is not None
        self._blocks.append(_any_of([_model_differs(symbol, model) for symbol in self._symbols]))
        try:
            values = model_values(model, self.encoding(None).inputs, config=self._config)
        except ValueError:  # no Python value (e.g. a Real beyond float range)
            return False
        self._blocked.add(_key(values))
        return self._collector.offer(values)

    def boundary_atoms(self, atoms: Sequence[_Atom]) -> None:
        """Source 2: one model per atom and delta (``delta = 0`` for all atoms first)."""
        for delta in _ATOM_DELTAS:
            for atom in atoms:
                if self._collector.full or self._gave_up:
                    return

                def extra(
                    enc: SpecEncoding, bound: int | None, atom: _Atom = atom, delta: int = delta
                ) -> list[z3.BoolRef]:
                    return atom.constraints(enc, bound, delta)

                outcome, _ = self._solve(extra, sticky=False)
                if outcome.status is SolverStatus.SAT:
                    self._take(outcome)

    def enumerate(self, budget: int, *, spread: bool) -> _End:
        """Sources 3 and 5: up to ``budget`` new inputs from blocked models of ``D ∧ P``.

        Every second query is a *novelty* round: one parameter (in turn) must
        take a value that no collected input has, so the enumeration does not
        vary just one parameter.  A parameter whose novelty query has no model
        leaves the rotation.  With ``spread``, the last few inputs come from
        rounds that push one parameter to a pseudo-random value or length.
        Only an ``unsat`` plain query (no preferences, no extra constraint) ends
        the enumeration as exhausted.
        """
        rounds = self._spread_targets() if spread else []
        rounds = rounds[: budget // 2]
        plain = budget - len(rounds)
        found = 0
        attempts = 0
        cycle = 3 if self._reals else 2
        while found < plain and not self._collector.full:
            if self._gave_up or attempts >= cycle * plain + 8:
                return _End.STOPPED
            attempts += 1
            special: bool | None = None
            if attempts % cycle == 0:
                special = self._novelty_round()
            elif attempts % cycle == 1 and cycle == 3:
                special = self._gap_round()
            if special is not None:
                found += int(special)
                continue
            outcome, preferred = self._solve(None, sticky=True)
            if outcome.status is SolverStatus.UNSAT and not preferred and self.decides_unsat:
                return _End.EXHAUSTED
            if outcome.status is not SolverStatus.SAT:
                return _End.STOPPED
            if self._take(outcome):
                found += 1
        for constraint in rounds:
            if self._collector.full or self._gave_up:
                break
            self._extra_round(constraint)
        return _End.BUDGET

    def _extra_round(self, constraint: z3.BoolRef) -> bool | None:
        """One query with ``constraint`` added: accepted (bool) or ``None`` without a model."""

        def extra(enc: SpecEncoding, bound: int | None) -> list[z3.BoolRef]:
            return [constraint]

        outcome, _ = self._solve(extra, sticky=False)
        if outcome.status is not SolverStatus.SAT:
            return None
        return self._take(outcome)

    def _novelty_round(self) -> bool | None:
        """Ask for an unseen value of the next parameter in turn.

        Returns ``None`` if no round was run (no parameter left, or nothing
        collected yet), else whether a new input was accepted.
        """
        if not self._novel or not self._collector.samples:
            return None
        index = self._novel[self._novel_turn % len(self._novel)]
        self._novel_turn += 1
        param = self._spec.params[index]
        symbol = self._symbols[index]
        seen: dict[str, JsonValue] = {}
        for sample in self._collector.samples:
            seen.setdefault(json.dumps(sample[param.name]), sample[param.name])
        try:
            new = [_value_differs(symbol, value, param.type) for value in seen.values()]
        except ValueError:  # pragma: no cover - collected inputs always conform
            return None
        accepted = self._extra_round(z3.And(*new) if len(new) > 1 else new[0])
        if accepted is None:
            self._novel.remove(index)
            return False
        return accepted

    def _gap_round(self) -> bool | None:
        """Ask for a ``float`` parameter (in turn) in the widest gap of its values so far.

        Minimising ``|x|`` puts every model of ``2.5 < x < 3.0`` next to 2.5, so
        the enumeration alone never reaches most of an interval.  A gap round
        asks for ``x >= m`` (``x <= m`` for negative ``m``), with ``m`` the middle
        of the widest gap between the values collected so far, or a point beyond
        them (at distance ``max(1, |end|)``, then bisecting towards the last
        point that had no model); minimisation then lands on ``m`` itself when
        it is valid.  Points beyond ``±default_int_bound`` are not probed.

        Returns ``None`` if no round was run, else whether an input was accepted.
        """
        if not self._reals or not self._collector.samples:
            return None
        for _ in range(len(self._reals)):
            index = self._reals[self._gap_turn % len(self._reals)]
            self._gap_turn += 1
            target = self._gap_target(index)
            if target is None:
                continue
            value, side = target
            self._gap_tried.add((index, value))
            exact = Fraction(value)
            literal = z3.Q(exact.numerator, exact.denominator)
            symbol = self._symbols[index]
            upward = side > 0 or (side == 0 and value >= 0)
            accepted = self._extra_round(symbol >= literal if upward else symbol <= literal)
            if accepted is None and side != 0:
                self._outer_fail[(index, side)] = value
            return bool(accepted)
        return None

    def _gap_target(self, index: int) -> tuple[float, int] | None:
        """The next point to probe for parameter ``index`` and its side (0 inside, ±1 beyond)."""
        name = self._spec.params[index].name
        seen = sorted(
            {
                value
                for sample in self._collector.samples
                if isinstance(value := sample[name], float) and math.isfinite(value)
            }
        )
        if not seen:
            return None
        limit = _as_float(self._config.default_int_bound)
        candidates = [(b - a, a + (b - a) / 2, 0) for a, b in itertools.pairwise(seen)]
        for side, end in ((1, seen[-1]), (-1, seen[0])):
            failed = self._outer_fail.get((index, side))
            if failed is None:
                step = max(1.0, abs(end))
                candidates.append((step, end + side * step, side))
            elif (failed - end) * side > 0:
                candidates.append((abs(failed - end), end + (failed - end) / 2, side))
        for _, value, side in sorted(candidates, key=lambda c: (-c[0], c[1])):
            if (
                math.isfinite(value)
                and abs(value) <= limit
                and (index, value) not in self._gap_tried
            ):
                return value, side
        return None

    def _spread_targets(self) -> list[z3.BoolRef]:
        """Constraints pushing one parameter per round to a value drawn from the seed."""
        rng = random.Random(self._config.random_seed)
        limit = self._config.default_int_bound
        params = [p for p in self._spec.params if p.type.kind is not TypeKind.BOOL]
        out: list[z3.BoolRef] = []
        if not params:
            return out
        inputs = self.encoding(None).inputs
        for round_index in range(min(_MAX_SPREAD_ROUNDS, 2 * len(params))):
            param = params[round_index % len(params)]
            symbol = inputs[param.name]
            kind = param.type.kind
            if kind in (TypeKind.STR, TypeKind.SEQ):
                out.append(z3.Length(symbol) >= rng.randint(1, MAX_SAMPLED_LENGTH))
                continue
            lo, hi = self._spec.meta.domain_bounds.get(param.name, (-limit, limit))
            if kind is TypeKind.INT:
                value: z3.ArithRef = z3.IntVal(rng.randint(lo, hi))
                negative = value.as_long() < 0
            else:
                quarters = rng.randint(4 * lo, 4 * hi)
                value = z3.Q(quarters, 4)
                negative = quarters < 0
            # Minimisation makes the parameter land on the value itself.
            out.append(symbol <= value if negative else symbol >= value)
        return out


def _solver_source(
    spec: SpecIR, config: AuditConfig, collector: _Collector, *, concrete: bool
) -> _SolverSource | None:
    """The Z3 source, or ``None`` if a Python-only spec cannot be encoded."""
    pre_spec = spec.model_copy(update={"postconditions": []})
    try:
        enc = encode_spec(pre_spec)
    except CustodesError:
        if concrete:  # sample it with the concrete sources only
            return None
        raise
    return _SolverSource(spec, config, collector, enc)


# ---------------------------------------------------------------------------
# Source 4: seeded pseudo-random inputs
# ---------------------------------------------------------------------------


def _random_source(spec: SpecIR, config: AuditConfig, collector: _Collector) -> None:
    """Offer seeded pseudo-random values of the parameter types (source 4).

    The generator is ``random.Random`` seeded from ``config.random_seed`` only,
    so the inputs are a function of the spec and the configuration: nothing
    else in the process (imported modules, earlier audits, files in the
    working directory) can change them, and no file is written.
    """
    rng = random.Random(f"{_RANDOM_SOURCE_LABEL}:{config.random_seed}")
    wanted = _RANDOM_DRAWS_PER_SAMPLE * collector.missing
    draws = min(_MAX_RANDOM_DRAWS, max(_MIN_RANDOM_DRAWS, wanted))
    params = [(p.name, p.type, spec.meta.domain_bounds.get(p.name)) for p in spec.params]
    for _ in range(draws):
        if collector.full:
            return
        inputs: dict[str, JsonValue] = {}
        for name, t, bounds in params:
            same = [v for other, v in inputs.items() if _same_kind(spec, other, t, bounds)]
            if same and rng.random() < _REPEAT_PARAMETER_PROBABILITY:
                inputs[name] = copy.deepcopy(rng.choice(same))  # equal arguments (aliasing)
            else:
                inputs[name] = _random_value(rng, t, bounds, config)
        collector.offer(inputs)


def _same_kind(spec: SpecIR, name: str, t: TypeInfo, bounds: tuple[int, int] | None) -> bool:
    """Whether parameter ``name`` has type ``t`` and the domain bounds ``bounds``."""
    param = next(p for p in spec.params if p.name == name)
    return param.type == t and spec.meta.domain_bounds.get(name) == bounds


def _random_value(
    rng: random.Random, t: TypeInfo, bounds: tuple[int, int] | None, config: AuditConfig
) -> JsonValue:
    """One value of type ``t`` (numbers within ``bounds``, else ``±default_int_bound``)."""
    limit = config.default_int_bound
    lo, hi = bounds if bounds is not None else (-limit, limit)
    if t.kind is TypeKind.INT:
        return _random_int(rng, lo, hi)
    if t.kind is TypeKind.REAL:
        return _random_float(rng, lo, hi)
    if t.kind is TypeKind.BOOL:
        return rng.random() < 0.5
    if t.kind is TypeKind.STR:
        return _random_str(rng)
    if t.elem is None:  # pragma: no cover - TypeInfo guarantees an element type
        return []
    elem = t.elem
    items: list[JsonValue] = []
    for _ in range(_random_length(rng)):
        if items and rng.random() < _REPEAT_PROBABILITY:
            items.append(copy.deepcopy(rng.choice(items)))  # repeated elements matter (sorting)
        else:
            items.append(_random_value(rng, elem, None, config))
    return items


def _random_int(rng: random.Random, lo: int, hi: int) -> int:
    """An int in ``[lo, hi]``: often small, of a random bit size, near a limit, else uniform.

    Like property-based testing tools, the distribution favours the values
    where code tends to break: magnitudes of a few bits around the point of the
    range closest to 0 (the *pivot*), offsets from the pivot of every bit size
    up to the range's (a uniform draw over a 64-bit range almost always has 62
    or 63 bits, so a bug at 24 or 32 bits would never be reached), the limits of
    fixed-width integer types (``±2**k`` and their neighbours, :data:`_INT_WIDTHS`),
    and the ends of the range and their neighbours.
    """
    choice = rng.random()
    pivot = min(max(0, lo), hi)
    if choice < 0.15:
        offset = rng.randrange(3)
        value = lo + offset if rng.random() < 0.5 else hi - offset
    elif choice < 0.45:
        magnitude = 1 << rng.choice(_SMALL_BITS)
        value = pivot + rng.randint(-magnitude, magnitude)
    elif choice < 0.8:
        room = _room(rng, pivot - lo, hi - pivot)
        if room == 0:
            return pivot
        bits = rng.randint(1, abs(room).bit_length())
        magnitude = rng.randint(1 << (bits - 1), min((1 << bits) - 1, abs(room)))
        value = pivot + magnitude if room > 0 else pivot - magnitude
    elif choice < 0.9:
        limits = [
            sign * (1 << width) + delta
            for width in _INT_WIDTHS
            for sign in (1, -1)
            for delta in (-1, 0, 1)
            if lo <= sign * (1 << width) + delta <= hi
        ]
        value = rng.choice(limits) if limits else rng.randint(lo, hi)
    else:
        value = rng.randint(lo, hi)
    return min(max(value, lo), hi)


def _room(rng: random.Random, below: int, above: int) -> int:
    """The room on a randomly chosen side of the pivot: ``above`` (``> 0``) or ``-below``.

    A side without room is never chosen unless both have none (then ``0``).
    """
    if below <= 0:
        return max(above, 0)
    if above <= 0 or rng.random() < 0.5:
        return -below
    return above


def _random_float(rng: random.Random, lo: int, hi: int) -> float:
    """A finite float in ``[lo, hi]``, mostly of small magnitude.

    Special values (:data:`_FLOAT_SPECIALS`, among them the smallest normal and
    subnormal floats, and the ends of the range), whole numbers, whole numbers
    plus a quarter or a half, short decimals (``0.7``, ``2.35``: the values
    people write, whose binary rounding most often breaks an equality),
    arbitrary floats within ``2**k`` of the point of the range closest to 0
    (``k`` from -4 to 8, so inputs that satisfy a precondition such as
    ``0 <= x <= 4`` are common even when the domain bounds are wide), offsets
    from that point of every binary exponent down to the subnormals (``x * x``
    underflows to ``0.0`` for ``|x| < 1.5e-162``), and uniform values over the
    whole range.  Integer bounds beyond the float range are clamped to it.
    """
    lo = min(max(lo, -_MAX_FLOAT_INT), _MAX_FLOAT_INT)
    hi = min(max(hi, -_MAX_FLOAT_INT), _MAX_FLOAT_INT)
    flo, fhi = float(lo), float(hi)
    choice = rng.random()
    pivot = min(max(0, lo), hi)
    magnitude = math.ldexp(1.0, rng.choice(_FLOAT_EXPONENTS))
    if choice < 0.1:
        value = rng.choice((*_FLOAT_SPECIALS, flo, fhi))
    elif choice < 0.22:
        value = float(_random_int(rng, lo, hi))
    elif choice < 0.32:
        value = _random_int(rng, lo, hi) + rng.choice(_FLOAT_FRACTIONS)
    elif choice < 0.55:
        value = round(pivot + rng.uniform(-magnitude, magnitude), rng.choice((1, 1, 2, 3)))
    elif choice < 0.8:
        value = pivot + rng.uniform(-magnitude, magnitude)
    elif choice < 0.92:
        room = _room(rng, pivot - lo, hi - pivot)
        if room == 0:
            return float(pivot)
        top = min(math.frexp(float(abs(room)))[1], sys.float_info.max_exp - 1)  # no overflow
        offset = math.ldexp(rng.uniform(0.5, 1.0), rng.randint(_MIN_FLOAT_EXPONENT, top))
        value = pivot + offset if room > 0 else pivot - offset
    else:
        r = rng.random()
        value = flo * (1.0 - r) + fhi * r  # uniform, without overflowing fhi - flo
    return min(max(value, flo), fhi)


def _as_float(value: int) -> float:
    """``float(value)``, clamped to the finite floats (an ``int`` bound may exceed them)."""
    return float(min(max(value, -_MAX_FLOAT_INT), _MAX_FLOAT_INT))


def _random_str(rng: random.Random) -> str:
    """A printable ASCII string of at most :data:`MAX_SAMPLED_LENGTH` characters."""
    first, last = ord(_PRINTABLE[0]), ord(_PRINTABLE[1])
    pool = _COMMON_CHARACTERS if rng.random() < 0.5 else ""
    chars = [
        rng.choice(pool) if pool and rng.random() < 0.7 else chr(rng.randint(first, last))
        for _ in range(_random_length(rng))
    ]
    return "".join(chars)


def _random_length(rng: random.Random) -> int:
    """A length in ``0..MAX_SAMPLED_LENGTH``, short lengths more likely."""
    return min(rng.choice(_LENGTH_CHOICES), MAX_SAMPLED_LENGTH)
