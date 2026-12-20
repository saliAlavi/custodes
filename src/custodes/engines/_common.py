"""Small helpers shared by the analysis engines (Engines 1-4).

Nothing here decides a verdict: these are the value sizes used to pick the
smallest witness, the wording of clauses and inputs in messages, the
recognition of sandbox load failures, and the Z3 sort tests that decide which
abstraction notices (``FLOAT_ABSTRACTION``, ``STRING_ABSTRACTION``) a verdict
needs.  The engines import them under their historical private names.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from fractions import Fraction

import z3
from pydantic import JsonValue

from custodes.ir.schema import Clause, ClauseKind, SourceSpan
from custodes.ir.z3_encoder import FLOAT_OVERFLOW
from custodes.reporting.models import SourceLocation, value_repr

__all__ = [
    "FLOAT_ABSTRACTION_NOTE",
    "LINE_PREFIX",
    "LOAD_FAILURE",
    "MINIMISED_ELEMENTS",
    "beyond_float_range",
    "clause_word",
    "equals",
    "format_values",
    "has_subterm_of_sort",
    "input_size",
    "is_load_failure",
    "is_real_sort",
    "is_string_sort",
    "quote",
    "to_location",
    "value_size",
]

FLOAT_ABSTRACTION_NOTE = (
    "`float` values are analysed as exact real numbers (Z3 Real): floating-point rounding, "
    "inf and nan are not modelled, and of float overflow only the OverflowError of "
    "converting an `int` of magnitude 2**1024 - 2**970 or more to `float` is (ADR 0004)."
)
"""First sentence of every ``FLOAT_ABSTRACTION`` finding: what the Real abstraction leaves out."""


def beyond_float_range(inputs: Mapping[str, JsonValue]) -> list[str]:
    """The ``int`` inputs (sorted names) that Python cannot convert to ``float``.

    Their magnitude is at least ``FLOAT_OVERFLOW = 2**1024 - 2**970``
    (:data:`custodes.ir.z3_encoder.FLOAT_OVERFLOW`), so ``float(n)`` and ``n``
    combined with a ``float`` raise ``OverflowError`` there.
    """
    return sorted(
        name
        for name, value in inputs.items()
        if isinstance(value, int) and not isinstance(value, bool) and abs(value) >= FLOAT_OVERFLOW
    )


LINE_PREFIX = re.compile(r"^line (\d+):")
"""The ``line N:`` prefix of a mutant description (the line of the change)."""

LOAD_FAILURE = re.compile(
    r"^(?:import failed: |worker error: |function .* is not defined at module level$"
    r"|.* is not callable \(it is a )",
    re.DOTALL,
)
"""Sandbox errors about loading the module or finding the function (not about a call)."""

MINIMISED_ELEMENTS = 8
"""Leading elements of each numeric list input whose magnitudes are minimised too."""


def equals(result: z3.ExprRef, value: z3.ExprRef) -> z3.BoolRef:
    """``result == value``, promoting an ``Int`` value to ``Real`` when needed."""
    if result.sort() == z3.RealSort() and z3.is_int(value):
        value = z3.ToReal(value)
    return result == value


def is_real_sort(sort: z3.SortRef) -> bool:
    """True for ``Real``, the sort of the float abstraction."""
    return bool(sort.kind() == z3.Z3_REAL_SORT)


def is_string_sort(sort: z3.SortRef) -> bool:
    """True for ``String`` and for (nested) sequences of ``String``."""
    while isinstance(sort, z3.SeqSortRef):
        if sort.is_string():
            return True
        sort = sort.basis()
    return False


def has_subterm_of_sort(is_sort: Callable[[z3.SortRef], bool], *terms: z3.ExprRef) -> bool:
    """True if any sub-term of ``terms`` has a sort accepted by ``is_sort``."""
    seen: set[int] = set()
    stack = list(terms)
    while stack:
        node = stack.pop()
        key = node.get_id()
        if key in seen:
            continue
        seen.add(key)
        if is_sort(node.sort()):
            return True
        if z3.is_quantifier(node):
            stack.append(node.body())
        elif z3.is_app(node):
            stack.extend(node.children())
    return False


def value_size(value: object) -> tuple[int, Fraction]:
    """Size of a value: (number of non-finite numbers, exact sum of |numbers| + lengths)."""
    if isinstance(value, bool) or value is None:
        return 0, Fraction(0)
    if isinstance(value, int):
        return 0, Fraction(abs(value))
    if isinstance(value, float):
        if not math.isfinite(value):
            return 1, Fraction(0)
        return 0, abs(Fraction(value))
    if isinstance(value, str):
        return 0, Fraction(len(value))
    if isinstance(value, list):
        infinite, total = 0, Fraction(len(value))
        for item in value:
            item_infinite, item_total = value_size(item)
            infinite += item_infinite
            total += item_total
        return infinite, total
    return 1, Fraction(0)


def input_size(inputs: Mapping[str, JsonValue]) -> tuple[int, Fraction]:
    """The summed :func:`value_size` of an input assignment (smaller witnesses first)."""
    infinite, total = 0, Fraction(0)
    for value in inputs.values():
        value_infinite, value_total = value_size(value)
        infinite += value_infinite
        total += value_total
    return infinite, total


def format_values(values: Mapping[str, JsonValue]) -> str:
    """``name=value`` pairs for a message (``the empty input`` when there are none)."""
    if not values:
        return "the empty input"
    return ", ".join(f"{name}={value_repr(value)}" for name, value in values.items())


def quote(clause: Clause) -> str:
    """The clause source in backticks, plus ``(line N)`` when the clause has a line."""
    line = clause.location.line if clause.location is not None else None
    where = f" (line {line})" if line is not None else ""
    return f"`{clause.source}`{where}"


def is_load_failure(error: str | None) -> bool:
    """The error is about loading the module or finding the function, not about a call."""
    return error is not None and LOAD_FAILURE.match(error) is not None


def clause_word(clause: Clause) -> str:
    """``precondition``, ``invariant`` or ``postcondition``, by the clause's kind."""
    if clause.kind is ClauseKind.REQUIRES:
        return "precondition"
    if clause.kind is ClauseKind.INVARIANT:
        return "invariant"
    return "postcondition"


def to_location(span: SourceSpan | None) -> SourceLocation | None:
    """SourceSpan (0-based column) → SourceLocation (1-based column)."""
    if span is None:
        return None
    return SourceLocation(
        path=span.path,
        line=span.line,
        column=None if span.column is None else span.column + 1,
        end_line=span.end_line,
    )
