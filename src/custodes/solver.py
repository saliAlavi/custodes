"""Deterministic, time-limited access to Z3.

Every SMT query in Custodes goes through :func:`check` (or
:func:`check_minimized`), which

* pins Z3's random seeds (global ``smt.random_seed``/``sat.random_seed`` and the
  per-solver ``random_seed``),
* applies the configured per-query timeout,
* solves each query in its own fresh ``z3.Context`` (the constraints are
  translated into it and the model is translated back), so the outcome of a
  query depends only on the query, never on the terms and queries created
  earlier in the process, and
* returns a three-valued :class:`~custodes.reporting.models.SolverStatus`;
  ``unknown`` (timeout, incompleteness) is surfaced, never treated as a pass.

It also converts Z3 model values into plain Python/JSON values.
"""

from __future__ import annotations

import re
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

import z3
from pydantic import JsonValue

from custodes.cancellation import current_token
from custodes.config import AuditConfig
from custodes.reporting.models import SolverStatus

DEFAULT_SEED = 42
_MINIMIZE_ROUNDS = 8
MINIMIZE_RLIMIT = 1_000_000
"""Z3 resource units (``rlimit``) one minimisation round may use.

A resource budget, unlike a wall-clock one, ends a round at the same point of
Z3's search on every run, however busy the machine is, so the minimised model
is the same in every fresh process (ARCHITECTURE.md §3.5).  On the reference
machine a round of this size takes about 0.35 s of CPU time.  The configured
``timeout_ms`` still applies to every round as a backstop.
"""
_MINIMIZE_MAX_DENOMINATOR_BITS = 64
"""Minimisation stops at a model whose size measure needs a larger denominator.

Halving a ``Real`` measure under a strict bound (``x / y > 2``) chases an
infimum through ever longer rationals; past this point the values are no
longer readable and the numbers only grow.
"""


def pin_global_seed(seed: int = DEFAULT_SEED) -> None:
    """Pin Z3's global random seeds (idempotent)."""
    z3.set_param("smt.random_seed", seed)
    z3.set_param("sat.random_seed", seed)


pin_global_seed(DEFAULT_SEED)


@dataclass(frozen=True)
class SolverOutcome:
    """Result of one query.

    Attributes:
        status: ``SAT``, ``UNSAT`` or ``UNKNOWN``.
        model: The model when ``status`` is ``SAT``.
        reason_unknown: Z3's explanation when ``status`` is ``UNKNOWN``.
        elapsed_ms: Wall-clock time spent in the solver.
    """

    status: SolverStatus
    model: z3.ModelRef | None = None
    reason_unknown: str | None = None
    elapsed_ms: float = 0.0


def new_solver(config: AuditConfig, ctx: z3.Context | None = None) -> z3.Solver:
    """Create a fresh solver with the configured seed and timeout.

    Args:
        config: Supplies ``random_seed`` and ``timeout_ms``.
        ctx: The Z3 context of the solver (Z3's main context when ``None``).
    """
    pin_global_seed(config.random_seed)
    solver = z3.Solver(ctx=ctx)
    solver.set("timeout", config.timeout_ms)
    solver.set("random_seed", config.random_seed)
    return solver


def _home_context(constraints: Sequence[z3.BoolRef]) -> z3.Context:
    """The context the caller built ``constraints`` in (models are returned there)."""
    for constraint in constraints:
        return constraint.ctx
    return z3.main_ctx()


def _isolated_solver(constraints: Sequence[z3.BoolRef], config: AuditConfig) -> z3.Solver:
    """A solver in a new private context holding a translated copy of ``constraints``.

    Z3's search depends on the internal state of its context (term ids, cached
    simplifications, learnt lemmas from earlier queries).  A fresh context per
    query makes the outcome and the model a function of the query alone, so a
    witness does not change with what was audited before it.  One thing does
    travel with the translation: the definitions Z3's SMT-LIB parser stored in
    the constraints' context (``define-fun`` helpers, ``:named`` names), which
    is why no code parses such text in the main context (ADR 0019).  Length
    bounds that every sequence meets are replaced by their truth value first
    (:func:`without_decided_length_atoms`).
    """
    ctx = z3.Context()
    solver = new_solver(config, ctx)
    solver.add(*[_simplified(constraint).translate(ctx) for constraint in constraints])
    return solver


_REWRITE_CACHE_SIZE = 512
"""Constraints whose :func:`without_decided_length_atoms` result is remembered.

Engines pass the same terms (the domain, the preconditions, a translation's
return condition) to many queries: an audit of four functions sent 363
distinct constraints in 4967 queries, so the walk runs once per distinct term."""
_rewrite_cache: OrderedDict[tuple[int, int], tuple[z3.BoolRef, z3.BoolRef]] = OrderedDict()
_rewrite_lock = threading.Lock()


def _simplified(constraint: z3.BoolRef) -> z3.BoolRef:
    """:func:`without_decided_length_atoms` of ``constraint``, remembered per term.

    The key is the term's context and AST id.  The entry holds the term itself,
    so the id cannot be reused by another term while the entry exists.
    """
    key = (id(constraint.ctx), constraint.get_id())
    with _rewrite_lock:
        entry = _rewrite_cache.get(key)
        if entry is not None:
            _rewrite_cache.move_to_end(key)
            return entry[1]
    result = without_decided_length_atoms(constraint)
    with _rewrite_lock:
        _rewrite_cache[key] = (constraint, result)
        while len(_rewrite_cache) > _REWRITE_CACHE_SIZE:
            _rewrite_cache.popitem(last=False)
    return result


_COMPARISONS = frozenset({z3.Z3_OP_LE, z3.Z3_OP_GE, z3.Z3_OP_LT, z3.Z3_OP_GT})
_CONNECTIVES = frozenset({z3.Z3_OP_AND, z3.Z3_OP_OR, z3.Z3_OP_NOT, z3.Z3_OP_IMPLIES, z3.Z3_OP_XOR})
_LENGTH_ARITHMETIC = frozenset(
    {z3.Z3_OP_ADD, z3.Z3_OP_SUB, z3.Z3_OP_UMINUS, z3.Z3_OP_MUL, z3.Z3_OP_TO_REAL}
)
_MAX_LENGTH_TERM_NODES = 64
"""Largest arithmetic term over lengths :func:`without_decided_length_atoms` inspects."""


def _length_side(term: z3.ExprRef) -> Literal["number", "length"] | None:
    """``"length"`` for arithmetic over sequence lengths and numerals, ``"number"`` for numerals.

    Allowed: numerals, ``Length(s)``, ``+ - *``, ``ToReal`` and ``If(c, a, b)``
    whose condition compares such terms.  The walk stops at the first other
    node (a variable, ``Nth``, ...), so a typical comparison costs a step or
    two; terms of more than :data:`_MAX_LENGTH_TERM_NODES` nodes are ``None``.
    """
    stack = [term]
    seen = 0
    found = False
    while stack:
        node = stack.pop()
        seen += 1
        if seen > _MAX_LENGTH_TERM_NODES or not z3.is_app(node):
            return None
        if z3.is_int_value(node) or z3.is_rational_value(node):
            continue
        kind = node.decl().kind()
        if kind == z3.Z3_OP_SEQ_LENGTH:
            found = True
            continue
        if kind == z3.Z3_OP_ITE:
            condition = node.arg(0)
            if not _is_comparison(condition):
                return None
            stack.extend([condition.arg(0), condition.arg(1), node.arg(1), node.arg(2)])
            continue
        if kind not in _LENGTH_ARITHMETIC:
            return None
        stack.extend(node.children())
    return "length" if found else "number"


def _is_comparison(term: z3.ExprRef) -> bool:
    return z3.is_app(term) and term.decl().kind() in _COMPARISONS and term.num_args() == 2


def _is_length_bound(term: z3.ExprRef) -> bool:
    """A comparison of length arithmetic with length arithmetic or a numeral."""
    if not _is_comparison(term):
        return False
    sides = {_length_side(term.arg(0)), _length_side(term.arg(1))}
    return None not in sides and "length" in sides


def _decided_length_bound(atom: z3.BoolRef) -> bool | None:
    """The truth value of a length bound (:func:`_is_length_bound`) that ``len >= 0`` decides.

    The bounds in the conditions of ``If`` terms inside ``atom`` are decided
    first and substituted (so ``abs(len(xs)) >= 0`` is decided).  Then ``atom``
    is normalised with ``z3.simplify(arith_lhs=True)`` (``-len <= 0`` and
    ``len + 1 >= 1`` become ``len >= 0``; Z3 already folds ``len > -1`` to
    ``true``): ``len >= c`` with ``c <= 0`` and ``len > c`` with ``c < 0`` are
    true, ``len <= c`` with ``c < 0`` and ``len < c`` with ``c <= 0`` false.
    ``None`` when ``len >= 0`` alone does not decide it.
    """
    inner: list[tuple[z3.ExprRef, z3.BoolRef]] = []
    stack = [atom.arg(0), atom.arg(1)]
    while stack:
        node = stack.pop()
        if not z3.is_app(node):
            continue
        if node.decl().kind() == z3.Z3_OP_ITE:
            condition = _decided_length_bound(node.arg(0))
            if condition is not None:
                inner.append((node.arg(0), z3.BoolVal(condition, node.ctx)))
            stack.extend([node.arg(1), node.arg(2)])
        else:
            stack.extend(node.children())
    normal = z3.simplify(z3.substitute(atom, *inner) if inner else atom, arith_lhs=True)
    negated = False
    while z3.is_not(normal):
        negated, normal = not negated, normal.arg(0)
    value: bool | None = None
    if z3.is_true(normal) or z3.is_false(normal):
        value = z3.is_true(normal)
    elif z3.is_app(normal) and normal.num_args() == 2:
        kind = normal.decl().kind()
        lhs, rhs = normal.arg(0), normal.arg(1)
        if z3.is_app(lhs) and lhs.decl().kind() == z3.Z3_OP_SEQ_LENGTH and z3.is_int_value(rhs):
            bound = rhs.as_long()
            if (kind == z3.Z3_OP_GE and bound <= 0) or (kind == z3.Z3_OP_GT and bound < 0):
                value = True
            elif (kind == z3.Z3_OP_LE and bound < 0) or (kind == z3.Z3_OP_LT and bound <= 0):
                value = False
    if value is None:
        return None
    return not value if negated else value


def without_decided_length_atoms(constraint: z3.BoolRef) -> z3.BoolRef:
    """``constraint`` with every length bound that ``Length(s) >= 0`` decides replaced by its value.

    Z3 5.5.0's sequence solver can fail to decide a query that also asserts a
    fact it builds in: ``len(xs) >= 0 ∧ ¬(len(xs) > 0 ∧ r >= xs[0])`` ends
    ``unknown`` after the full timeout, while the same query without the first
    conjunct (or with ``len(xs) > -1``, which Z3 folds to ``true``) is ``sat``
    in a millisecond.  So a no-op precondition such as ``len(prices) >= 0``
    made checks undecidable.

    The Boolean structure of ``constraint`` (``And``/``Or``/``Not``/``Implies``/
    ``Xor`` and quantifier bodies; not the conditions inside arithmetic terms)
    is walked, and every comparison of arithmetic over lengths and numerals
    (:func:`_is_length_bound`, e.g. ``len(xs) >= 0``, ``-len(xs) <= 0``,
    ``abs(len(xs)) >= 0``, ``not len(s) < 0``) that holds (or fails) for every
    length ``>= 0`` (:func:`_decided_length_bound`) is replaced by ``True``
    (``False``).  The result is equivalent to ``constraint``: same models, same
    satisfiability.  A constraint without such a comparison is returned
    unchanged (the same term).

    Example:
        >>> xs = z3.Const("xs", z3.SeqSort(z3.IntSort()))
        >>> without_decided_length_atoms(z3.And(z3.Length(xs) >= 0, z3.Length(xs) < 3))
        And(True, Length(xs) < 3)
    """
    decided: list[tuple[z3.ExprRef, z3.BoolRef]] = []
    seen: set[int] = set()
    stack: list[z3.ExprRef] = [constraint]
    while stack:
        node = stack.pop()
        key = node.get_id()
        if key in seen:
            continue
        seen.add(key)
        if z3.is_quantifier(node):
            stack.append(node.body())
            continue
        if not z3.is_app(node):
            continue
        kind = node.decl().kind()
        if kind in _CONNECTIVES or (kind == z3.Z3_OP_ITE and z3.is_bool(node)):
            stack.extend(node.children())
        elif kind in _COMPARISONS and _is_length_bound(node) and _no_variable(node):
            value = _decided_length_bound(node)
            if value is not None:
                decided.append((node, z3.BoolVal(value, node.ctx)))
    if not decided:
        return constraint
    rewritten = z3.substitute(constraint, *decided)
    assert isinstance(rewritten, z3.BoolRef)
    return rewritten


def _no_variable(term: z3.ExprRef) -> bool:
    """Whether ``term`` mentions no bound variable (it may be inside a quantifier body)."""
    stack = [term]
    while stack:
        node = stack.pop()
        if z3.is_var(node):
            return False
        if z3.is_app(node):
            stack.extend(node.children())
    return True


INTERRUPT_REPEAT_S = 0.005
"""Interval at which a cancelled query is interrupted again until Z3 has stopped it."""


class _Z3Interrupter:
    """Interrupts one Z3 query from the moment it is cancelled until ``check()`` has returned.

    Z3 drops a ``Context.interrupt()`` that arrives before ``check()`` has
    installed its handler (z3 5.5.0: the query then runs to its timeout).  A
    cancellation can land in that window, between the token check before the
    query and the start of Z3's search, so one interrupt is not enough: on
    cancellation a daemon thread interrupts the context every
    :data:`INTERRUPT_REPEAT_S` seconds until :meth:`finish` is called (after
    ``check()`` returned).  An interrupt outside ``check()`` does nothing.

    :meth:`finish` waits for that thread, so the query's thread keeps the
    last reference to the context: it is never freed by the interrupting
    thread, at a moment unrelated to the engine's own Z3 work.
    """

    def __init__(self, ctx: z3.Context) -> None:
        self._ctx = ctx
        self._finished = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def __call__(self) -> None:
        """Start interrupting (called by the thread that cancels the token; no-op once finished)."""
        with self._lock:
            if self._finished.is_set() or self._thread is not None:
                return
            self._thread = threading.Thread(
                target=self._repeat, name="custodes-z3-interrupt", daemon=True
            )
            self._thread.start()

    def _repeat(self) -> None:
        while not self._finished.is_set():
            self._ctx.interrupt()
            self._finished.wait(INTERRUPT_REPEAT_S)

    def finish(self) -> None:
        """Stop interrupting (the query has returned) and wait for the interrupting thread."""
        with self._lock:
            self._finished.set()
            thread = self._thread
        if thread is not None:
            thread.join()


def _run(solver: z3.Solver) -> SolverOutcome:
    """Check ``solver``; a SAT model stays in the solver's own context.

    Inside a :func:`~custodes.cancellation.cancellation_scope` the query is
    not started once the token is cancelled, a cancellation while it runs
    interrupts it (``z3.Context.interrupt``, repeated until Z3 has stopped:
    :class:`_Z3Interrupter`), and either way
    :class:`~custodes.errors.OperationCancelled` is raised instead of an
    outcome: an interrupted query is not an ``unknown`` verdict.
    """
    token = current_token()
    start = time.perf_counter()
    if token is None:
        result = solver.check()
    else:
        token.raise_if_cancelled()
        interrupter = _Z3Interrupter(solver.ctx)
        try:
            with token.interrupter(interrupter):
                result = solver.check()
        finally:
            interrupter.finish()
        token.raise_if_cancelled()
    elapsed = (time.perf_counter() - start) * 1000.0
    if result == z3.sat:
        return SolverOutcome(SolverStatus.SAT, solver.model(), None, elapsed)
    if result == z3.unsat:
        return SolverOutcome(SolverStatus.UNSAT, None, None, elapsed)
    return SolverOutcome(SolverStatus.UNKNOWN, None, solver.reason_unknown(), elapsed)


def _returned(outcome: SolverOutcome, home: z3.Context) -> SolverOutcome:
    """``outcome`` with its model translated into the caller's context."""
    if outcome.model is None:
        return outcome
    return SolverOutcome(
        outcome.status, outcome.model.translate(home), outcome.reason_unknown, outcome.elapsed_ms
    )


def check(constraints: Sequence[z3.BoolRef], config: AuditConfig) -> SolverOutcome:
    """Decide satisfiability of the conjunction of ``constraints``.

    The query runs in a fresh private context; a SAT model is returned in the
    context of ``constraints``, so it evaluates the caller's own terms.

    Example:
        >>> x = z3.Int("x")
        >>> check([x > 0, x < 0], AuditConfig()).status is SolverStatus.UNSAT
        True
    """
    return _returned(_run(_isolated_solver(constraints, config)), _home_context(constraints))


def _size_term(symbol: z3.ExprRef) -> z3.ArithRef | None:
    sort = symbol.sort()
    if sort.kind() in (z3.Z3_INT_SORT, z3.Z3_REAL_SORT):
        return z3.If(symbol >= 0, symbol, -symbol)
    if isinstance(sort, z3.SeqSortRef):
        return z3.Length(symbol)
    return None


def check_minimized(
    constraints: Sequence[z3.BoolRef],
    symbols: Sequence[z3.ExprRef],
    config: AuditConfig,
) -> SolverOutcome:
    """Like :func:`check`, but when SAT, look for a model with small values.

    The size measure is the sum of ``|v|`` over numeric symbols plus the length
    of string/sequence symbols.  The search halves the bound while Z3 can still
    find a model, then tries strictly smaller, for at most a few rounds.  Each
    round is limited by a deterministic resource budget (:data:`MINIMIZE_RLIMIT`
    Z3 ``rlimit`` units, plus ``timeout_ms`` as a backstop), so the model kept
    does not depend on how busy the machine is.  The returned status is always
    the status of the first (full-timeout) query; minimisation only changes
    which model is kept.

    Minimisation stops at a measure that cannot be read (more digits than
    Python converts to text) or whose denominator exceeds
    :data:`_MINIMIZE_MAX_DENOMINATOR_BITS` bits (halving a ``Real`` measure
    under a strict bound chases an infimum through ever longer rationals).
    """
    if not config.minimize_witnesses:
        return check(constraints, config)
    home = _home_context(constraints)
    solver = _isolated_solver(constraints, config)
    ctx = solver.ctx
    first = _run(solver)
    if first.status is not SolverStatus.SAT or first.model is None:
        return _returned(first, home)
    local = [sym.translate(ctx) for sym in symbols]
    terms = [t for t in (_size_term(sym) for sym in local) if t is not None]
    if not terms:
        return _returned(first, home)
    if any(t.is_real() for t in terms):
        terms = [z3.ToReal(t) if t.is_int() else t for t in terms]
    measure = z3.Sum(terms) if len(terms) > 1 else terms[0]
    best = first.model
    # Rounds end at a resource budget, not at a wall-clock time: Z3 then stops at the
    # same point on every run, so the kept model does not depend on the machine's load.
    solver.set("rlimit", MINIMIZE_RLIMIT)
    for _ in range(_MINIMIZE_ROUNDS):
        current = best.eval(measure, model_completion=True)
        try:
            size = _as_fraction(current)
        except ValueError:  # beyond Python's int/str digit limit: keep this model
            break
        if (
            size is None
            or size <= 0
            or size.denominator.bit_length() > _MINIMIZE_MAX_DENOMINATOR_BITS
        ):
            break
        half = (
            z3.Q(size.numerator, 2 * size.denominator, ctx)
            if measure.is_real()
            else z3.IntVal(size.numerator // 2, ctx)
        )
        improved = None
        for target in (measure <= half, measure < current):
            solver.push()
            solver.add(target)
            step = _run(solver)
            solver.pop()
            if step.status is SolverStatus.SAT and step.model is not None:
                improved = step.model
                break
        if improved is None:
            break
        best = improved
    return SolverOutcome(SolverStatus.SAT, best.translate(home), None, first.elapsed_ms)


# ---------------------------------------------------------------------------
# Model values -> Python values
# ---------------------------------------------------------------------------

MAX_Z3_CHAR = 0x2FFFF
r"""Largest code point a Z3 string can hold (Z3's ``unicode`` encoding ends at U+2FFFF).

Z3 reads ``\u{..}`` with a larger value as literal text, so such characters are
rejected instead of being silently turned into a different string.  Z3 string
*variables* range over this alphabet too: symbolic results about ``str`` values
hold for strings whose characters are all at most U+2FFFF.
"""

MAX_MODEL_LENGTH = 1_000_000
"""Longest string or sequence :func:`py_value` materialises from a model value."""

_Z3_ESCAPE = re.compile(r"\\u\{([0-9a-fA-F]+)\}")


def encode_z3_string(text: str) -> str:
    r"""Escape a Python string so ``z3.StringVal`` stores it verbatim.

    Z3 interprets ``\u{..}`` escapes in string literals, so every backslash and
    every non-printable or non-ASCII character is written as ``\u{hex}``.

    Raises:
        ValueError: if ``text`` contains a character above :data:`MAX_Z3_CHAR`,
            which no Z3 string can hold.
    """
    out = []
    for index, ch in enumerate(text):
        code = ord(ch)
        if code > MAX_Z3_CHAR:
            raise ValueError(
                f"character U+{code:04X} at index {index} is outside Z3's string alphabet "
                f"(code points up to U+{MAX_Z3_CHAR:04X})"
            )
        if ch == "\\" or code < 0x20 or code > 0x7E:
            out.append(f"\\u{{{code:x}}}")
        else:
            out.append(ch)
    return "".join(out)


def string_val(text: str) -> z3.SeqRef:
    """A Z3 string literal equal to the Python string ``text``.

    Raises:
        ValueError: if ``text`` contains a character above :data:`MAX_Z3_CHAR`.
    """
    return z3.StringVal(encode_z3_string(text))


def decode_z3_string(text: str) -> str:
    r"""Invert Z3's ``as_string()`` escaping (``\u{hex}`` -> character)."""
    return _Z3_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), text)


def _int_of(numeral: z3.ExprRef) -> int:
    """The Python ``int`` of a Z3 integer numeral.

    Raises:
        ValueError: if the numeral has more decimal digits than Python converts
            to and from text (``sys.get_int_max_str_digits()``, 4300 by default):
            such a value could not be printed in a report or JSON either.
    """
    text = numeral.as_string()
    limit = sys.get_int_max_str_digits()
    digits = len(text) - (1 if text.startswith("-") else 0)
    if limit and digits > limit:
        raise ValueError(
            f"model value has {digits} decimal digits, more than Python converts to text "
            f"(sys.get_int_max_str_digits() = {limit})"
        )
    return int(text)


def _as_fraction(value: z3.ExprRef) -> Fraction | None:
    """The exact value of a numeral (``None`` if ``value`` is not a numeral).

    Raises:
        ValueError: for a numeral with too many digits (see :func:`_int_of`).
    """
    if z3.is_int_value(value):
        return Fraction(_int_of(value))
    if z3.is_rational_value(value):
        return Fraction(_int_of(value.numerator()), _int_of(value.denominator()))
    if z3.is_algebraic_value(value):
        approx = value.approx(20)
        return Fraction(_int_of(approx.numerator()), _int_of(approx.denominator()))
    return None


_MAX_FOLDED_BITS = 100_000
"""Largest numerator/denominator (in bits) :func:`_fold_numeral` computes for a power."""


def _fold_numeral(term: z3.ExprRef) -> Fraction | None:
    """Exact value of a closed arithmetic term over numerals, or ``None``.

    Models keep some large numbers as terms (``1 + 10**600``) that Z3's
    simplifier does not fold; this evaluates ``+ - * /``, unary minus, ``to_real``
    and powers with a non-negative integer exponent.
    """
    leaf = _as_fraction(term)
    if leaf is not None:
        return leaf
    if not z3.is_app(term):
        return None
    kind = term.decl().kind()
    args = [_fold_numeral(child) for child in term.children()]
    if any(a is None for a in args) or not args:
        return None
    values = [a for a in args if a is not None]
    if kind == z3.Z3_OP_ADD:
        return sum(values, Fraction(0))
    if kind == z3.Z3_OP_SUB:
        return values[0] - sum(values[1:], Fraction(0))
    if kind == z3.Z3_OP_UMINUS:
        return -values[0]
    if kind == z3.Z3_OP_MUL:
        product = Fraction(1)
        for v in values:
            product *= v
        return product
    if kind == z3.Z3_OP_DIV and len(values) == 2 and values[1] != 0:
        return values[0] / values[1]
    if kind == z3.Z3_OP_TO_REAL:
        return values[0]
    if kind == z3.Z3_OP_POWER and len(values) == 2:
        base, exponent = values
        if exponent.denominator != 1 or exponent < 0:
            return None
        size = max(base.numerator.bit_length(), base.denominator.bit_length())
        if size * int(exponent) > _MAX_FOLDED_BITS:
            return None
        return base ** int(exponent)
    return None


def _to_float(fraction: Fraction, value: z3.ExprRef) -> float:
    try:
        return float(fraction)
    except OverflowError as exc:
        raise ValueError(
            f"Real model value {_short(value, 60)} is outside the range of float (no Python float is "
            "that large; the Real abstraction of floats does not bound magnitudes)"
        ) from exc


def py_value(value: z3.ExprRef) -> JsonValue:
    """Convert a Z3 model value to a Python value.

    ``Int`` -> ``int``; ``Real``/algebraic -> ``float`` (nearest); ``Bool`` -> ``bool``;
    ``String`` -> ``str``; ``Seq`` -> ``list``.  String and sequence values may be
    built from literals, units, concatenations and ``str.power``/``seq.power``
    (which Z3 uses in models of long strings and sequences).

    Raises:
        ValueError: for a value that is not a concrete literal of a supported sort,
            a ``Real`` outside the range of ``float``, or a string/sequence longer
            than :data:`MAX_MODEL_LENGTH`.
    """
    return _ValueReader().read(value)


class _ValueReader:
    """Converts one model value; tracks the total length materialised so far."""

    def __init__(self) -> None:
        self._length = 0

    def _grow(self, count: int, value: z3.ExprRef) -> None:
        self._length += count
        if self._length > MAX_MODEL_LENGTH:
            raise ValueError(
                f"model value {_short(value)} is too long to convert "
                f"(more than MAX_MODEL_LENGTH={MAX_MODEL_LENGTH} elements)"
            )

    def read(self, value: z3.ExprRef) -> JsonValue:
        """The Python value of a fully evaluated model term (ValueError if it has none)."""
        if z3.is_true(value):
            return True
        if z3.is_false(value):
            return False
        if z3.is_int_value(value):
            return _int_of(value)
        fraction = _as_fraction(value)
        if fraction is not None:
            return _to_float(fraction, value)
        sort = value.sort()
        if z3.is_arith(value):
            folded = _fold_numeral(value)
            if folded is not None and sort.kind() == z3.Z3_INT_SORT and folded.denominator == 1:
                return int(folded)
            if folded is not None and sort.kind() == z3.Z3_REAL_SORT:
                return _to_float(folded, value)
        if isinstance(sort, z3.SeqSortRef) and sort.is_string():
            return self._string(value)
        if isinstance(sort, z3.SeqSortRef):
            return self._sequence(value)
        raise ValueError(f"cannot convert Z3 value {_short(value)} of sort {sort} to Python")

    @staticmethod
    def _concat_leaves(value: z3.ExprRef) -> list[z3.ExprRef]:
        """The non-concatenation parts of a (nested) ``Concat``, left to right (iterative)."""
        leaves: list[z3.ExprRef] = []
        stack = [value]
        while stack:
            node = stack.pop()
            if z3.is_app(node) and node.decl().kind() == z3.Z3_OP_SEQ_CONCAT:
                stack.extend(reversed(node.children()))
            else:
                leaves.append(node)
        return leaves

    def _string(self, value: z3.ExprRef) -> str:
        kind = value.decl().kind() if z3.is_app(value) else None
        if kind == z3.Z3_OP_SEQ_CONCAT:
            return "".join(self._string_leaf(leaf) for leaf in self._concat_leaves(value))
        return self._string_leaf(value)

    def _string_leaf(self, value: z3.ExprRef) -> str:
        if z3.is_string_value(value):
            text = decode_z3_string(value.as_string())
            self._grow(len(text), value)
            return text
        kind = value.decl().kind() if z3.is_app(value) else None
        if kind == z3.Z3_OP_SEQ_EMPTY:
            return ""
        if kind == z3.Z3_OP_SEQ_POWER:
            count = self._power_count(value)
            if count == 0:
                return ""
            part = self._string(value.arg(0))
            self._grow(len(part) * (count - 1), value)
            return part * count
        if kind == z3.Z3_OP_SEQ_UNIT:
            char = value.arg(0)
            if z3.is_app(char) and char.decl().kind() == z3.Z3_OP_CHAR_CONST:
                self._grow(1, value)
                return chr(char.params()[0])
        raise ValueError(f"cannot convert Z3 string value {_short(value)} to Python")

    def _sequence(self, value: z3.ExprRef) -> list[JsonValue]:
        kind = value.decl().kind() if z3.is_app(value) else None
        if kind == z3.Z3_OP_SEQ_CONCAT:
            items: list[JsonValue] = []
            for leaf in self._concat_leaves(value):
                items.extend(self._sequence_leaf(leaf))
            return items
        return self._sequence_leaf(value)

    def _sequence_leaf(self, value: z3.ExprRef) -> list[JsonValue]:
        kind = value.decl().kind() if z3.is_app(value) else None
        if kind == z3.Z3_OP_SEQ_EMPTY:
            return []
        if kind == z3.Z3_OP_SEQ_UNIT:
            self._grow(1, value)
            return [self.read(value.arg(0))]
        if kind == z3.Z3_OP_SEQ_POWER:
            count = self._power_count(value)
            if count == 0:
                return []
            part = self._sequence(value.arg(0))
            self._grow(len(part) * (count - 1), value)
            return part * count
        raise ValueError(
            f"cannot convert Z3 value {_short(value)} of sort {value.sort()} to Python"
        )

    def _power_count(self, value: z3.ExprRef) -> int:
        count = value.arg(1)
        if not z3.is_int_value(count):
            raise ValueError(f"repetition count of {_short(value)} is not a number")
        return max(0, int(count.as_long()))


def _short(value: z3.ExprRef, limit: int = 200) -> str:
    text = str(value)
    return text if len(text) <= limit else text[:limit] + " ..."


def _outermost_quantifiers(term: z3.ExprRef) -> list[z3.QuantifierRef]:
    """Quantified sub-formulas of ``term`` that are not inside another quantifier."""
    found: dict[int, z3.QuantifierRef] = {}
    seen: set[int] = set()
    stack = [term]
    while stack:
        current = stack.pop()
        key = current.get_id()
        if key in seen:
            continue
        seen.add(key)
        if z3.is_quantifier(current):
            found[key] = current
        elif z3.is_app(current):
            stack.extend(current.children())
    return [found[key] for key in sorted(found)]


def _decide(formula: z3.BoolRef, config: AuditConfig) -> bool:
    """Truth value of a closed formula, decided by the solver.

    A closed formula is true iff it is satisfiable.  If it still mentions an
    unspecified part of the model (e.g. an out-of-range sequence read), "true"
    is chosen whenever some interpretation makes it true.

    Raises:
        ValueError: if the solver returns ``unknown`` for the formula and its negation.
    """
    outcome = check([formula], config)
    if outcome.status is SolverStatus.SAT:
        return True
    if outcome.status is SolverStatus.UNSAT:
        return False
    negated = check([z3.Not(formula)], config)
    if negated.status is SolverStatus.SAT:
        return False
    if negated.status is SolverStatus.UNSAT:
        return True
    raise ValueError(
        f"cannot decide the quantified model value {_short(formula)}: the solver "
        f"returned unknown ({outcome.reason_unknown or negated.reason_unknown})"
    )


MAX_EVAL_ROUNDS = 16
"""Most ``model.eval`` passes :func:`model_value` makes before it keeps the term it has.

One pass does not always reach a literal: Z3 5.5.0 evaluates ``"" < t`` with
``t = "a"`` to ``If("" == "a", 2, 1)`` (the comparison is rewritten, not decided),
and a second pass gives ``1``.  Each pass that changes the term reduces it
further; the bound only guards against a term that keeps changing."""


def _evaluated(model: z3.ModelRef, term: z3.ExprRef) -> z3.ExprRef:
    """``model.eval(term)`` (with completion) repeated until the result stops changing."""
    value = model.eval(term, model_completion=True)
    for _ in range(MAX_EVAL_ROUNDS - 1):
        again = model.eval(value, model_completion=True)
        if again.eq(value):
            break
        value = again
    return value


def model_value(
    model: z3.ModelRef, term: z3.ExprRef, *, config: AuditConfig | None = None
) -> z3.ExprRef:
    """Evaluate ``term`` in ``model`` (with completion) and reduce it to a literal.

    ``model.eval`` is applied until the term stops changing (at most
    :data:`MAX_EVAL_ROUNDS` passes): one pass can leave a partly reduced term
    such as ``If("" == "a", 2, 1)``, which :func:`py_value` cannot convert.
    Z3 may also define a constant by a quantified formula instead of a value
    (for example ``result`` in ``result == forall(...)``), which ``model.eval``
    leaves unevaluated.  Each outermost quantified sub-formula of the evaluated
    term is closed, so it is decided with :func:`check` (seeded, time-limited)
    and replaced by its truth value before evaluating again (again until the
    term stops changing).

    Raises:
        ValueError: if a quantified sub-formula cannot be decided (``unknown``).
    """
    value = _evaluated(model, term)
    quantifiers = _outermost_quantifiers(value)
    if quantifiers:
        settings = config if config is not None else AuditConfig()
        decided = [(q, z3.BoolVal(_decide(q, settings), value.ctx)) for q in quantifiers]
        value = _evaluated(model, z3.substitute(value, *decided))
    return value


def model_values(
    model: z3.ModelRef,
    symbols: Mapping[str, z3.ExprRef],
    *,
    config: AuditConfig | None = None,
) -> dict[str, JsonValue]:
    """Evaluate each symbol in ``model`` and convert it to Python.

    Values are reduced with :func:`model_value` (``config`` sets the seed and
    timeout of the queries that decide quantified values) and converted with
    :func:`py_value`.

    Raises:
        ValueError: as for :func:`model_value` and :func:`py_value`.
    """
    return {name: py_value(model_value(model, sym, config=config)) for name, sym in symbols.items()}
