"""Z3 translation of assertion and ``assume`` expressions (ADR 0022 §4).

:func:`always_true` decides whether an expression can never be false, and
:func:`contradictory` whether a set of ``assume(...)`` arguments can never all be true.  Both
read an expression as Python's *truth value* of it, so ``a and b`` is true exactly when both
are true, whatever their types.  Two tiers decide what a proof is worth:

* ``"all values"``: every comparison is an opaque truth value of its own, except
  facts that hold for every value: ``x is x`` (for a name ``x``), ``isinstance(x, object)``,
  ``x not in y`` as the negation of ``x in y``, ``x is not y`` as the negation of ``x is y``,
  and comparisons whose operands are known numbers -- ``len(...)`` (never negative),
  parameters drawn from Hypothesis ``integers()`` (and bounded ``floats()``) that the test
  never reassigns, and numeric literals.
* ``"numbers"``: in addition, every other pure operand is read as a real number (so
  ``x == x``, ``x <= y or x > y`` hold), and ``x != c`` as the negation of ``x == c`` for
  literals.  A proof then holds for every ``int`` and ``str`` and every float except NaN; it
  can fail only for NaN or for values whose comparisons are not a total order (sets).  A
  real-number proof is valid for floats because only comparisons are translated: an
  assignment with infinities maps to one with large finite values that orders the operands in
  the same way.  Arithmetic is translated only on known integers, and only linear arithmetic
  (multiplication by an integer literal), so float rounding never matters and every query is
  decidable.

*Pure* operands are names, attribute chains, subscripts of pure values by pure indices,
literals and ``len(pure)``; the same pure operand means the same value wherever it occurs.
Any other expression (a call, an operand with side effects) is a fresh truth value or number
at each occurrence.  An attribute or subscript read twice may give two values (a property, a
``__getitem__`` that computes), so every proof is checked again with each read of one as a
fresh value; a proof that needs the reads to agree is reported with
:attr:`Decision.stable_reads_assumed` set.  Every query goes through
:func:`custodes.solver.check`.
"""

from __future__ import annotations

import ast
import itertools
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Final, Literal

import z3

from custodes.config import AuditConfig
from custodes.reporting.models import SolverStatus
from custodes.solver import check

__all__ = [
    "ALL_VALUES",
    "NUMBERS",
    "Decision",
    "KnownNumber",
    "Tier",
    "always_true",
    "contradictory",
    "is_pure",
]

Tier = Literal["all values", "numbers"]
ALL_VALUES: Final[Tier] = "all values"
NUMBERS: Final[Tier] = "numbers"


@dataclass(frozen=True)
class KnownNumber:
    """What is known about a name that holds a number for certain.

    Attributes:
        kind: ``"int"`` (drawn from ``integers()``) or ``"float"`` (a ``floats()`` with a
            bound, which excludes NaN).
        low: Inclusive lower bound, if any.
        high: Inclusive upper bound, if any.
        values: The only values it can take (``just``, ``sampled_from``), if known.
    """

    kind: Literal["int", "float"]
    low: Fraction | None = None
    high: Fraction | None = None
    values: tuple[Fraction, ...] | None = None


@dataclass(frozen=True)
class Decision:
    """The outcome of :func:`always_true` or :func:`contradictory`.

    Attributes:
        status: ``SAT``/``UNSAT`` are not used here: ``proved`` means the claim holds (in the
            tier ``holds_for``), ``not_proved`` that it does not, and ``undecided`` that Z3
            answered ``UNKNOWN`` (never a pass, never a claim).
        holds_for: The tier of a proof.
        stable_reads_assumed: The proof holds only if reading the same attribute or item
            twice gives the same value (``obj.total == obj.total``).
    """

    status: Literal["proved", "not_proved", "undecided"]
    holds_for: Tier | None = None
    stable_reads_assumed: bool = False


_NOT_PROVED: Final = Decision("not_proved")


def is_pure(node: ast.expr, shadowed: frozenset[str] = frozenset()) -> bool:
    """Whether evaluating ``node`` twice gives the same value (see the module docstring)."""
    if isinstance(node, ast.Constant | ast.Name):
        return True
    if isinstance(node, ast.Attribute):
        return is_pure(node.value, shadowed)
    if isinstance(node, ast.Subscript):
        return is_pure(node.value, shadowed) and is_pure(node.slice, shadowed)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub | ast.UAdd):
        return isinstance(node.operand, ast.Constant)
    if isinstance(node, ast.Call) and _is_len_call(node, shadowed):
        return is_pure(node.args[0], shadowed)
    return False


def _is_len_call(node: ast.expr, shadowed: frozenset[str]) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "len"
        and "len" not in shadowed
        and len(node.args) == 1
        and not node.keywords
        and not isinstance(node.args[0], ast.Starred)
    )


def _key(node: ast.AST) -> str:
    return ast.dump(node, annotate_fields=False, include_attributes=False)


def _constant_truth(node: ast.expr) -> bool | None:
    """The truth value of ``node`` when it is the same for every evaluation, else ``None``."""
    if isinstance(node, ast.Constant):
        try:
            return bool(node.value)
        except (TypeError, ValueError):  # pragma: no cover - every literal has a truth value
            return None
    if isinstance(node, ast.Tuple | ast.List | ast.Set):
        if any(isinstance(e, ast.Starred) for e in node.elts):
            return True if any(not isinstance(e, ast.Starred) for e in node.elts) else None
        return bool(node.elts)
    if isinstance(node, ast.Dict):
        if any(k is not None for k in node.keys):
            return True
        return None if node.keys else False
    if isinstance(node, ast.JoinedStr):
        if any(isinstance(v, ast.Constant) and v.value for v in node.values):
            return True
        return None if node.values else False
    return None


def _literal_number(node: ast.expr) -> Fraction | None:
    """The exact value of an ``int``/``bool``/finite ``float`` literal (with ``-``/``+``)."""
    sign = 1
    while isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub | ast.UAdd):
        if isinstance(node.op, ast.USub):
            sign = -sign
        node = node.operand
    if not isinstance(node, ast.Constant):
        return None
    value = node.value
    if isinstance(value, bool | int):
        return Fraction(int(value)) * sign
    if isinstance(value, float) and math.isfinite(value):
        return Fraction(value) * sign
    return None


@dataclass
class _Translator:
    tier: Tier
    known: Mapping[str, KnownNumber]
    shadowed: frozenset[str]
    stable_reads: bool = True
    atoms: dict[str, z3.BoolRef] = field(default_factory=dict)
    terms: dict[str, z3.ArithRef] = field(default_factory=dict)
    side: list[z3.BoolRef] = field(default_factory=list)
    counter: itertools.count[int] = field(default_factory=itertools.count)

    def _fresh_bool(self) -> z3.BoolRef:
        return z3.Bool(f"opaque_{next(self.counter)}")

    def _atom(self, key: str | None) -> z3.BoolRef:
        if key is None:
            return self._fresh_bool()
        atom = self.atoms.get(key)
        if atom is None:
            atom = z3.Bool(f"atom_{len(self.atoms)}")
            self.atoms[key] = atom
        return atom

    def _pure_key(self, *nodes: ast.expr) -> str | None:
        if all(self._shared(n) for n in nodes):
            return "|".join(_key(n) for n in nodes)
        return None

    def _shared(self, node: ast.expr) -> bool:
        """Whether every occurrence of ``node`` is read as one value: a pure operand, and
        with :attr:`stable_reads` off, one that reads no attribute or item."""
        return is_pure(node, self.shadowed) and (self.stable_reads or not _reads_members(node))

    # -- truth values -------------------------------------------------------------------

    def truth(self, node: ast.expr) -> z3.BoolRef:
        constant = _constant_truth(node)
        if constant is not None:
            return z3.BoolVal(constant)
        if isinstance(node, ast.BoolOp):
            parts = [self.truth(v) for v in node.values]
            return z3.And(*parts) if isinstance(node.op, ast.And) else z3.Or(*parts)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return z3.Not(self.truth(node.operand))
        if isinstance(node, ast.Compare):
            pairs = []
            left = node.left
            for op, right in zip(node.ops, node.comparators, strict=True):
                pairs.append(self._pair(left, op, right))
                left = right
            return z3.And(*pairs) if len(pairs) > 1 else pairs[0]
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            name = node.func.id
            if name not in self.shadowed and not node.keywords:
                if name == "isinstance" and len(node.args) == 2 and self._is_object(node.args[1]):
                    return z3.BoolVal(True)
                if name == "bool" and len(node.args) == 1:
                    return self.truth(node.args[0])
            if _is_len_call(node, self.shadowed):
                length = self._length(node)
                return length > 0
        if isinstance(node, ast.Name | ast.Attribute | ast.Subscript):
            return self._atom(self._pure_key(node))
        return self._fresh_bool()

    def _is_object(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id == "object" and "object" not in self.shadowed
        if isinstance(node, ast.Tuple):
            return any(self._is_object(e) for e in node.elts)
        return False

    # -- comparisons --------------------------------------------------------------------

    def _pair(self, left: ast.expr, op: ast.cmpop, right: ast.expr) -> z3.BoolRef:
        if isinstance(op, ast.Is | ast.IsNot):
            # Only a name is the same object at each read: ``obj.prop is obj.prop`` checks
            # caching, which a property that builds a new object fails.
            same = (
                isinstance(left, ast.Name) and isinstance(right, ast.Name) and left.id == right.id
            )
            if same:
                result: z3.BoolRef = z3.BoolVal(True)
            elif (
                isinstance(left, ast.Constant)
                and isinstance(right, ast.Constant)
                and _singleton(left)
                and _singleton(right)
            ):
                # ``None``, ``True``, ``False`` and ``...`` are one object each.
                result = z3.BoolVal(left.value is right.value)
            else:
                key = self._pure_key(*sorted((left, right), key=_key))
                result = self._atom(None if key is None else f"is:{key}")
            return z3.Not(result) if isinstance(op, ast.IsNot) else result
        if isinstance(op, ast.In | ast.NotIn):
            key = self._pure_key(left, right)
            result = self._atom(None if key is None else f"in:{key}")
            return z3.Not(result) if isinstance(op, ast.NotIn) else result
        left_term = self._term(left)
        right_term = self._term(right)
        if left_term is not None and right_term is not None:
            return _compare(op, left_term, right_term)
        if isinstance(op, ast.Eq | ast.NotEq):
            equality = self._literal_equality(left, right)
            if equality is not None:
                return z3.Not(equality) if isinstance(op, ast.NotEq) else equality
        key = self._pure_key(left, right)
        return self._atom(None if key is None else f"{type(op).__name__}:{key}")

    def _literal_equality(self, left: ast.expr, right: ast.expr) -> z3.BoolRef | None:
        """``==`` with a ``str``/``bytes``/``None`` literal on one side.

        Two such literals compare as in Python (in both tiers).  In the ``numbers`` tier,
        ``x == "a"`` is one atom per pair of operands, so ``x != "a"`` is its negation.
        """
        if isinstance(left, ast.Constant) and isinstance(right, ast.Constant):
            if any(isinstance(v, str | bytes | type(None)) for v in (left.value, right.value)):
                return z3.BoolVal(bool(left.value == right.value))
            return None
        if self.tier != NUMBERS:
            return None
        literal = left if isinstance(left, ast.Constant) else right
        if not isinstance(literal, ast.Constant) or not isinstance(
            literal.value, str | bytes | type(None)
        ):
            return None
        key = self._pure_key(*sorted((left, right), key=_key))
        return None if key is None else self._atom(f"eq:{key}")

    def _term(self, node: ast.expr) -> z3.ArithRef | None:
        """``node`` as a Z3 number, when this tier can read it as one."""
        literal = _literal_number(node)
        if literal is not None:
            if literal.denominator == 1:
                return z3.IntVal(literal.numerator)
            return z3.RealVal(literal)
        if _is_len_call(node, self.shadowed):
            return self._length(node)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub | ast.UAdd):
            inner = self._term(node.operand)
            if inner is None:
                return None
            return -inner if isinstance(node.op, ast.USub) else inner
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add | ast.Sub | ast.Mult):
            return self._integer_arithmetic(node)
        if isinstance(node, ast.Name | ast.Attribute | ast.Subscript) and is_pure(
            node, self.shadowed
        ):
            if isinstance(node, ast.Name) and node.id in self.known:
                return self._known_term(node.id, self.known[node.id])
            if self.tier == NUMBERS:
                if not self._shared(node):
                    return z3.Real(f"read_{next(self.counter)}")
                key = f"num:{_key(node)}"
                term = self.terms.get(key)
                if term is None:
                    term = z3.Real(f"value_{len(self.terms)}")
                    self.terms[key] = term
                return term
        return None

    def _integer_arithmetic(self, node: ast.BinOp) -> z3.ArithRef | None:
        """``a + b``, ``a - b`` and ``c * a`` (``c`` an int literal) on known integers only."""
        left = self._term(node.left)
        right = self._term(node.right)
        if left is None or right is None or not (left.is_int() and right.is_int()):
            return None
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        constant = isinstance(node.left, ast.Constant) or isinstance(node.right, ast.Constant)
        return left * right if constant else None

    def _known_term(self, name: str, known: KnownNumber) -> z3.ArithRef:
        key = f"known:{name}"
        term = self.terms.get(key)
        if term is None:
            term = z3.Int(f"int_{name}") if known.kind == "int" else z3.Real(f"real_{name}")
            self.terms[key] = term
        return term

    def _length(self, call: ast.expr) -> z3.ArithRef:
        argument = call.args[0]  # type: ignore[attr-defined]
        key = f"len:{_key(argument)}" if self._shared(argument) else None
        term = self.terms.get(key) if key is not None else None
        if term is None:
            term = z3.Int(f"len_{next(self.counter)}")
            self.side.append(term >= 0)
            if key is not None:
                self.terms[key] = term
        return term

    def known_constraints(self, names: Sequence[str]) -> list[z3.BoolRef]:
        """The bounds and value sets of the known numbers among ``names``."""
        constraints: list[z3.BoolRef] = []
        for name in names:
            known = self.known.get(name)
            if known is None:
                continue
            term = self._known_term(name, known)
            if known.low is not None:
                constraints.append(term >= _value(known.low))
            if known.high is not None:
                constraints.append(term <= _value(known.high))
            if known.values is not None:
                constraints.append(z3.Or(*(term == _value(v) for v in known.values)))
        return constraints


def _value(number: Fraction) -> z3.ArithRef:
    return z3.IntVal(number.numerator) if number.denominator == 1 else z3.RealVal(number)


def _compare(op: ast.cmpop, left: z3.ArithRef, right: z3.ArithRef) -> z3.BoolRef:
    if isinstance(op, ast.Eq):
        return left == right
    if isinstance(op, ast.NotEq):
        return left != right
    if isinstance(op, ast.Lt):
        return left < right
    if isinstance(op, ast.LtE):
        return left <= right
    if isinstance(op, ast.Gt):
        return left > right
    return left >= right


_TRUTH_BUILTINS: Final = frozenset({"isinstance", "bool", "len"})


def _names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _could_be_always_true(
    expression: ast.expr, known: Mapping[str, KnownNumber], shadowed: frozenset[str]
) -> bool:
    """``False`` for shapes that no tier can prove (to spare the solver), else ``True``.

    A conjunction is always true only if each part is.  A bare name, attribute or
    subscript, a call other than ``isinstance``/``bool``/``len``, and one comparison of two
    different operands without ``len`` or a known number, at least one of which reads a
    variable, are true for some values and false for others in both tiers.
    """
    if isinstance(expression, ast.BoolOp) and isinstance(expression.op, ast.And):
        return all(_could_be_always_true(v, known, shadowed) for v in expression.values)
    if isinstance(expression, ast.Name | ast.Attribute | ast.Subscript):
        return False
    if isinstance(expression, ast.Call):
        func = expression.func
        return isinstance(func, ast.Name) and func.id in _TRUTH_BUILTINS - shadowed
    if isinstance(expression, ast.Compare) and len(expression.ops) == 1:
        left, right = expression.left, expression.comparators[0]
        if _key(left) == _key(right):
            return True
        if any(_is_len_call(n, shadowed) for n in ast.walk(expression) if isinstance(n, ast.expr)):
            return True
        if _names(expression) & set(known):
            return True
        return not (_names(left) or _names(right))
    return True


def always_true(
    expression: ast.expr,
    config: AuditConfig,
    *,
    known: Mapping[str, KnownNumber] | None = None,
    shadowed: frozenset[str] = frozenset(),
) -> Decision:
    """Whether ``expression`` is true however its operands evaluate (see the module docstring).

    Args:
        expression: The expression an assertion checks.
        config: Solver time limit and seed.
        known: Names known to hold numbers (Hypothesis strategies), with their bounds.
        shadowed: Builtin names the module rebinds (``len``, ``isinstance``, ``bool``,
            ``object``): they are not read as the builtins.

    Returns:
        ``proved`` with the weakest tier that proves it, ``not_proved``, or ``undecided``
        when a query that could have proved it ended ``UNKNOWN``.
    """
    known = known or {}
    if not _could_be_always_true(expression, known, shadowed):
        return _NOT_PROVED

    def query(tier: Tier, stable_reads: bool) -> SolverStatus:
        translator = _Translator(tier, known, shadowed, stable_reads)
        formula = translator.truth(expression)
        constraints = translator.known_constraints(sorted(known))
        return check([*translator.side, *constraints, z3.Not(formula)], config).status

    return _decide(query, _reads_members(expression))


def contradictory(
    expressions: Sequence[ast.expr],
    config: AuditConfig,
    *,
    known: Mapping[str, KnownNumber] | None = None,
    shadowed: frozenset[str] = frozenset(),
) -> Decision:
    """Whether ``expressions`` can never all be true (with the bounds of ``known`` numbers).

    Same tiers and arguments as :func:`always_true`.
    """
    known = known or {}

    def query(tier: Tier, stable_reads: bool) -> SolverStatus:
        translator = _Translator(tier, known, shadowed, stable_reads)
        formulas = [translator.truth(e) for e in expressions]
        constraints = translator.known_constraints(sorted(known))
        return check([*translator.side, *constraints, *formulas], config).status

    return _decide(query, any(_reads_members(e) for e in expressions))


def _decide(query: Callable[[Tier, bool], SolverStatus], reads_members: bool) -> Decision:
    """Run ``query`` (``UNSAT`` = proved) in each tier, weakest first.

    A proof is checked again with every attribute or item read as a fresh value when the
    expressions read one; if it then fails (or ends ``UNKNOWN``), the decision records that
    it assumes stable reads.  ``UNKNOWN`` in a tier that could have proved the claim makes
    the decision ``undecided`` unless a later tier proves it.
    """
    undecided = False
    for tier in (ALL_VALUES, NUMBERS):
        status = query(tier, True)
        if status is SolverStatus.UNSAT:
            assumed = reads_members and query(tier, False) is not SolverStatus.UNSAT
            return Decision("proved", tier, stable_reads_assumed=assumed)
        if status is SolverStatus.UNKNOWN:
            undecided = True
    return Decision("undecided") if undecided else _NOT_PROVED


def _reads_members(node: ast.AST) -> bool:
    """Whether ``node`` reads an attribute or an item (``a.b``, ``a[0]``)."""
    return any(isinstance(n, ast.Attribute | ast.Subscript) for n in ast.walk(node))


def _singleton(node: ast.expr) -> bool:
    """Whether ``node`` is the literal ``None``, ``True``, ``False`` or ``...``."""
    return isinstance(node, ast.Constant) and (
        node.value is None or node.value is True or node.value is False or node.value is ...
    )
