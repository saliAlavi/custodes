"""Concrete evaluation of SpecIR expressions with native Python semantics.

The evaluator is the concrete counterpart of :mod:`custodes.ir.z3_encoder`.  It
is used wherever a spec must be checked on actual values: runtime contract
checks (:mod:`custodes.contracts`), dynamic mutation auditing and bounded
implementation checks, and witness replay.

Semantics (``docs/ARCHITECTURE.md`` §3.2):

* Values are plain JSON-compatible Python values (:data:`PyValue`); arithmetic,
  comparison and the built-ins use the Python operators themselves, so ``/``
  on two ``int`` gives a ``float`` and ``//`` / ``%`` follow Python's floor
  semantics (sign of the divisor) for ``int`` and ``float``.
* ``pow`` (``x ** k``) is Python's ``**``: exact for ``int``, the platform's
  float ``pow`` for ``float`` (which raises ``OverflowError`` on overflow).
* Evaluation order and short-circuiting match Python: chained comparisons,
  ``and`` / ``or`` and the conditional expression evaluate only what Python
  evaluates.  ``implies(a, b)`` is short-circuit (``b`` only when ``a`` holds);
  ``iff`` / ``xor`` evaluate both operands.
* A bounded quantifier evaluates its body for *every* index of the range (no
  short-circuit), matching the encoder's definedness formula
  ``ForAll(i, lo <= i < hi => defined(body))``.
* Whenever Python would raise (``ZeroDivisionError``, ``IndexError``,
  ``TypeError``, ``OverflowError``, ``ValueError``, ...) the evaluator raises
  :class:`~custodes.errors.EvaluationError` chained to the original exception.
  An unknown name also raises :class:`EvaluationError`.

**Resource limits.**  Quantifiers are Custodes' own construct and nothing in
Python raises for a long range, so their cost limits are not part of an
expression's definedness (the encoder has no such limit either).  A quantifier
over more than :data:`MAX_QUANTIFIER_RANGE` indices, or an outermost quantifier
whose nested quantifiers together would need more than
:data:`MAX_QUANTIFIER_RANGE` body evaluations, raises
:class:`EvaluationLimitError`: the value is *unknown*, not false.

Clause-level helpers implement the rule "an evaluation error is a violation"
(ADR 0002): a clause holds iff it evaluates without error to a true value.  An
:class:`EvaluationLimitError` is not a violation; the helpers let it propagate.

**Cancellation.**  Concrete checks of many samples against quantified clauses
can take minutes, so evaluation is a cancellation point
(:mod:`custodes.cancellation`): inside a cancelled scope, :func:`evaluate`
raises :class:`~custodes.errors.OperationCancelled` before it starts and every
:data:`CANCEL_CHECK_INTERVAL` indices of a quantifier.  Outside any scope (user
processes, the sandbox worker, the CLI) the check is a no-op.

The module never executes code (no ``eval`` / ``exec``) and does not import Z3,
because it runs inside user processes and the sandbox worker.
"""

from __future__ import annotations

import operator
from collections.abc import Callable, Mapping, Sequence
from typing import Any, TypeAlias

from custodes.cancellation import check_cancelled
from custodes.errors import EvaluationError, EvaluationLimitError
from custodes.ir.schema import (
    BinOp,
    BoolOp,
    Call,
    Clause,
    Compare,
    Const,
    Expr,
    IfExp,
    LogicOp,
    Name,
    Quantifier,
    Subscript,
    UnaryOp,
)

__all__ = [
    "CANCEL_CHECK_INTERVAL",
    "MAX_QUANTIFIER_RANGE",
    "EvaluationLimitError",
    "PyValue",
    "all_hold",
    "clause_holds",
    "evaluate",
    "failing_clauses",
]

PyValue: TypeAlias = int | float | bool | str | list[Any] | None
"""A JSON-compatible Python value: ``int``, ``float``, ``bool``, ``str``, ``list`` or ``None``.

List elements are themselves ``PyValue``\\ s; they are typed ``Any`` because
``list`` is invariant (so ``list[int]`` can be passed where a value is expected).
"""

MAX_QUANTIFIER_RANGE = 1_000_000
"""Largest number of indices a quantifier may range over during concrete evaluation.

It is also the budget of body evaluations that an outermost quantifier shares
with all quantifiers nested inside it, so nested ranges cannot multiply the work.
"""

CANCEL_CHECK_INTERVAL = 4096
"""Quantifier indices evaluated between two cancellation checks (:func:`check_cancelled`)."""


_PYTHON_ERRORS: tuple[type[Exception], ...] = (
    ArithmeticError,  # ZeroDivisionError, OverflowError
    LookupError,  # IndexError
    TypeError,
    ValueError,  # e.g. int(float("nan"))
)
"""Exceptions a pure expression over JSON-compatible values can raise in Python."""

_UNARY: dict[str, Callable[[Any], Any]] = {
    "neg": operator.neg,
    "pos": operator.pos,
    "not": operator.not_,
}

_BINARY: dict[str, Callable[[Any, Any], Any]] = {
    "add": operator.add,
    "sub": operator.sub,
    "mul": operator.mul,
    "div": operator.truediv,
    "floordiv": operator.floordiv,
    "mod": operator.mod,
    "pow": operator.pow,
}


def _contains(item: Any, container: Any) -> bool:
    return item in container


def _not_contains(item: Any, container: Any) -> bool:
    return item not in container


_COMPARE: dict[str, Callable[[Any, Any], Any]] = {
    "eq": operator.eq,
    "ne": operator.ne,
    "lt": operator.lt,
    "le": operator.le,
    "gt": operator.gt,
    "ge": operator.ge,
    "in": _contains,
    "notin": _not_contains,
}

_BUILTINS: dict[str, Callable[..., Any]] = {
    "abs": abs,
    "min": min,
    "max": max,
    "len": len,
    "int": int,
    "float": float,
}


# ---------------------------------------------------------------------------
# Expressions
# ---------------------------------------------------------------------------


def evaluate(expr: Expr, env: Mapping[str, PyValue]) -> PyValue:
    """Evaluate a typed expression on concrete values with Python semantics.

    Args:
        expr: The expression, as produced by :mod:`custodes.ir.parser`.
        env: Values of the free names of ``expr`` (parameters, ``result``,
            locals).  It is never modified.

    Returns:
        The Python value of ``expr`` (a ``bool`` for conditions).

    Raises:
        EvaluationError: if Python would raise while evaluating the same
            expression (the original exception is chained as ``__cause__``) or
            if a name is not in ``env``.
        EvaluationLimitError: (a subclass) if a quantifier ranges over more than
            :data:`MAX_QUANTIFIER_RANGE` indices, or nested quantifiers exceed
            the budget they share.
        OperationCancelled: inside a cancelled
            :func:`~custodes.cancellation.cancellation_scope` (not an
            :class:`Exception`, so no clause helper turns it into a verdict).

    Example:
        >>> from custodes.ir.parser import parse_expression
        >>> from custodes.ir.schema import INT
        >>> evaluate(parse_expression("-7 // b", {"b": INT}, as_condition=False), {"b": 2})
        -4
    """
    check_cancelled()
    return _Evaluation().evaluate(expr, env)


def _apply(what: str, function: Callable[..., Any], *args: Any) -> PyValue:
    """Apply a primitive Python operation, turning Python errors into EvaluationError."""
    try:
        value: PyValue = function(*args)
    except _PYTHON_ERRORS as exc:
        raise EvaluationError(f"`{what}` raised {type(exc).__name__}: {exc}") from exc
    return value


class _Evaluation:
    """One top-level evaluation.

    ``_remaining`` is the body-evaluation budget of the outermost quantifier being
    evaluated (``None`` outside any quantifier); nested quantifiers draw from it.
    """

    def __init__(self) -> None:
        self._remaining: int | None = None

    def evaluate(self, expr: Expr, env: Mapping[str, PyValue]) -> PyValue:
        """Evaluate ``expr`` in ``env`` (see :func:`evaluate`)."""
        match expr:
            case Const():
                return expr.value
            case Name():
                if expr.id not in env:
                    raise EvaluationError(f"unknown name `{expr.id}`")
                return env[expr.id]
            case UnaryOp():
                operand = self.evaluate(expr.operand, env)
                return _apply(expr.op, _UNARY[expr.op], operand)
            case BinOp():
                left = self.evaluate(expr.left, env)
                right = self.evaluate(expr.right, env)
                return _apply(expr.op, _BINARY[expr.op], left, right)
            case Compare():
                return self._compare(expr, env)
            case BoolOp():
                return self._boolop(expr, env)
            case LogicOp():
                return self._logic(expr, env)
            case IfExp():
                branch = expr.body if self.evaluate(expr.cond, env) else expr.orelse
                return self.evaluate(branch, env)
            case Call():
                args = [self.evaluate(arg, env) for arg in expr.args]
                return _apply(f"{expr.func}()", _BUILTINS[expr.func], *args)
            case Subscript():
                value = self.evaluate(expr.value, env)
                index = self.evaluate(expr.index, env)
                return _apply("subscript", operator.getitem, value, index)
            case Quantifier():
                return self._quantifier(expr, env)

    def _compare(self, expr: Compare, env: Mapping[str, PyValue]) -> bool:
        """Chained comparison with Python's short-circuit: ``a < b < c`` is ``a < b and b < c``."""
        if len(expr.operands) != len(expr.ops) + 1:
            raise ValueError(
                f"malformed comparison: {len(expr.ops)} operators, {len(expr.operands)} operands"
            )
        left = self.evaluate(expr.operands[0], env)
        for op, operand in zip(expr.ops, expr.operands[1:], strict=True):
            right = self.evaluate(operand, env)
            if not _apply(op, _COMPARE[op], left, right):
                return False
            left = right
        return True

    def _boolop(self, expr: BoolOp, env: Mapping[str, PyValue]) -> PyValue:
        """``and`` / ``or`` with Python's short-circuit and operand-returning semantics."""
        stop_when_truthy = expr.op == "or"
        value: PyValue = not stop_when_truthy  # value of an empty `and` / `or`
        for operand in expr.values:
            value = self.evaluate(operand, env)
            if bool(value) is stop_when_truthy:
                return value
        return value

    def _logic(self, expr: LogicOp, env: Mapping[str, PyValue]) -> bool:
        """``implies`` (short-circuit), ``iff`` and ``xor`` (both operands evaluated)."""
        left = bool(self.evaluate(expr.left, env))
        if expr.op == "implies":
            return bool(self.evaluate(expr.right, env)) if left else True
        right = bool(self.evaluate(expr.right, env))
        return left == right if expr.op == "iff" else left != right

    def _quantifier(self, expr: Quantifier, env: Mapping[str, PyValue]) -> bool:
        """Bounded ``forall`` / ``exists``; the body is evaluated for every index."""
        lo = self.evaluate(expr.lo, env)
        hi = self.evaluate(expr.hi, env)
        if not isinstance(lo, int) or not isinstance(hi, int):
            raise EvaluationError(
                f"`{expr.kind}` bounds must be int, got {type(lo).__name__} and {type(hi).__name__}"
            )
        size = max(0, hi - lo)
        if size > MAX_QUANTIFIER_RANGE:
            raise EvaluationLimitError(
                f"`{expr.kind}` over [{lo}, {hi}) spans {size} indices, more than "
                f"MAX_QUANTIFIER_RANGE={MAX_QUANTIFIER_RANGE}"
            )
        outermost = self._remaining is None
        remaining = MAX_QUANTIFIER_RANGE if self._remaining is None else self._remaining
        if size > remaining:
            raise EvaluationLimitError(
                f"nested quantifiers exceed their shared evaluation budget of "
                f"MAX_QUANTIFIER_RANGE={MAX_QUANTIFIER_RANGE} body evaluations "
                f"(`{expr.kind}` over [{lo}, {hi}) needs {size}, {remaining} left)"
            )
        # The whole range is charged up front: every index is evaluated (no short-circuit).
        self._remaining = remaining - size
        try:
            scope: dict[str, PyValue] = dict(env)
            every = True
            some = False
            for index in range(lo, hi):
                if (index - lo) % CANCEL_CHECK_INTERVAL == 0:
                    check_cancelled()
                scope[expr.var] = index
                if self.evaluate(expr.body, scope):
                    some = True
                else:
                    every = False
        finally:
            if outermost:
                self._remaining = None
        return every if expr.kind == "forall" else some


# ---------------------------------------------------------------------------
# Clauses
# ---------------------------------------------------------------------------


def _python_expr(clause: Clause) -> Expr:
    """Return the IR of a Python clause; SMT-LIB clauses cannot be evaluated concretely."""
    if clause.expr is None:
        raise ValueError(
            f"clause `{clause.source}` is an SMT-LIB clause and cannot be evaluated concretely"
        )
    return clause.expr


def _require_python(clauses: Sequence[Clause]) -> None:
    """Raise ValueError if any clause is an SMT-LIB clause."""
    for clause in clauses:
        _python_expr(clause)


def clause_holds(clause: Clause, env: Mapping[str, PyValue]) -> bool:
    """Return True iff ``clause`` evaluates without error to a true value in ``env``.

    An evaluation error (division by zero, bad index, missing name, ...) makes
    the clause *not* hold: "an evaluation error is a violation" (ADR 0002).

    Args:
        clause: A Python clause (``clause.expr`` is set).
        env: Values of the parameters (and ``result`` for postconditions).

    Raises:
        ValueError: if ``clause`` is an SMT-LIB clause (``clause.expr is None``).
        EvaluationLimitError: if a quantifier limit stops the evaluation (the
            clause's value is unknown, which is neither "holds" nor "violated").
    """
    expr = _python_expr(clause)
    try:
        return bool(evaluate(expr, env))
    except EvaluationLimitError:
        raise
    except EvaluationError:
        return False


def all_hold(clauses: Sequence[Clause], env: Mapping[str, PyValue]) -> bool:
    """Return True iff every clause holds in ``env`` (True for no clauses).

    Raises:
        ValueError: if any clause is an SMT-LIB clause (checked before evaluating,
            so the outcome does not depend on clause order).
        EvaluationLimitError: as for :func:`clause_holds`.
    """
    _require_python(clauses)
    return all(clause_holds(clause, env) for clause in clauses)


def failing_clauses(clauses: Sequence[Clause], env: Mapping[str, PyValue]) -> list[Clause]:
    """Return the clauses that do not hold in ``env``, in their original order.

    Raises:
        ValueError: if any clause is an SMT-LIB clause.
        EvaluationLimitError: as for :func:`clause_holds`.
    """
    _require_python(clauses)
    return [clause for clause in clauses if not clause_holds(clause, env)]
