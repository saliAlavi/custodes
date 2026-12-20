"""Witness search shared by all engines: unbounded query first, exact bounded retry second.

Z3 answers ``unknown`` ("incomplete quantifiers") for many *satisfiable* queries
over quantified sequence specs, e.g. "``result`` is the maximum of ``xs``"
(``forall(result >= xs[i]) ∧ exists(result == xs[i])``).  Reporting that as
``unknown`` would make correct specs fail the vacuity gate, so every
satisfiability question an engine asks goes through :func:`search` (ADR 0007):

1. The query is built without a bound (Z3 quantifiers) and solved.  ``SAT`` and
   ``UNSAT`` are final.
2. Only if that is ``unknown``, the query is rebuilt in the encoder's bounded
   mode (``quantifier_bound = config.quantifier_bound``), where every Python
   quantifier is expanded into ``B`` instances of its body and each encoding
   contributes its exactness side condition.  Under the side condition the
   bounded formulas *equal* the unbounded ones, so a bounded model is a genuine
   witness of the unbounded query.  The converse does not hold: a bounded
   ``UNSAT`` only means "no witness whose quantifier ranges span at most ``B``
   indices", so it is reported as ``unknown``, never as a proof.

``UNSAT`` is therefore only ever returned from the unbounded query, and
``unknown`` is never turned into a pass.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

import z3

from custodes.config import AuditConfig
from custodes.reporting.models import SolverStatus
from custodes.solver import SolverOutcome, check, check_minimized

__all__ = ["QueryBuilder", "SearchOutcome", "search"]

QueryBuilder = Callable[[int | None], tuple[list[z3.BoolRef], list[z3.ExprRef]]]
"""Builds one query for a quantifier bound: ``bound -> (constraints, symbols to minimise)``.

``bound`` is ``None`` for the unbounded query and ``B`` for the bounded retry.
For ``B`` the builder encodes every spec with ``quantifier_bound=B`` and MUST
conjoin each encoding's :meth:`~custodes.ir.z3_encoder.SpecEncoding.side_condition`
for every result term the query uses; without it a bounded model need not be a
model of the unbounded query.  Building the same query twice must give the same
terms (fixed symbol names), so that a query without Python quantifiers is
recognised and not solved twice.

Example (is the spec's postcondition satisfiable for some valid input?)::

    def build(bound: int | None) -> tuple[list[z3.BoolRef], list[z3.ExprRef]]:
        enc = encode_spec(spec, quantifier_bound=bound)
        r = enc.fresh_result("r")
        constraints = [
            enc.domain,
            enc.precondition(),
            enc.postcondition(r),
            enc.side_condition(r),   # literal True when bound is None
        ]
        return constraints, [*enc.inputs.values(), r]
"""


@dataclass(frozen=True)
class SearchOutcome:
    """Result of :func:`search`.

    Attributes:
        status: ``SAT`` (``model`` is a genuine model of the unbounded query),
            ``UNSAT`` (decided by the unbounded query) or ``UNKNOWN``.
        model: The model when ``status`` is ``SAT``, in the context of the
            constraints the builder returned (bounded or unbounded).
        bounded: True iff the bounded retry ran and this outcome is its result: a
            ``SAT`` from the bounded query, or the ``UNKNOWN`` reported after it.
            False when the unbounded query decided, or when no retry was possible.
        reason_unknown: Why the status is ``UNKNOWN`` (``None`` otherwise).  After a
            failed bounded retry it reads ``"<unbounded reason>; no witness with
            quantifier ranges <= B"`` (followed by the bounded query's own reason
            when that query was ``unknown`` rather than ``unsat``).
        elapsed_ms: Solver time of both attempts together.
    """

    status: SolverStatus
    model: z3.ModelRef | None
    bounded: bool
    reason_unknown: str | None
    elapsed_ms: float


def _solve(
    constraints: Sequence[z3.BoolRef],
    symbols: Sequence[z3.ExprRef],
    config: AuditConfig,
    *,
    minimize: bool,
) -> SolverOutcome:
    if minimize:
        return check_minimized(constraints, symbols, config)
    return check(constraints, config)


def _same_query(first: Sequence[z3.BoolRef], second: Sequence[z3.BoolRef]) -> bool:
    """True iff both constraint lists are structurally identical (same length, pairwise ``eq``)."""
    return len(first) == len(second) and all(a.eq(b) for a, b in zip(first, second, strict=True))


def search(build: QueryBuilder, config: AuditConfig, *, minimize: bool = True) -> SearchOutcome:
    """Decide the query ``build`` describes; retry an ``unknown`` exactly within the bound.

    Algorithm (ARCHITECTURE.md §4.6, ADR 0007):

    1. ``build(None)`` is solved (with :func:`~custodes.solver.check_minimized`
       when ``minimize``, else :func:`~custodes.solver.check`).  ``SAT`` and
       ``UNSAT`` are returned with ``bounded=False``.
    2. On ``UNKNOWN``, ``build(config.quantifier_bound)`` is built.  If its
       constraints are identical to the unbounded ones (the query has no Python
       quantifier), ``UNKNOWN`` is returned without solving again.  Otherwise it
       is solved: ``SAT`` is returned with ``bounded=True`` (a genuine witness,
       because the builder includes the side conditions); ``UNSAT`` or
       ``UNKNOWN`` become ``UNKNOWN`` with the reason ``"<unbounded reason>; no
       witness with quantifier ranges <= B"``.

    ``UNSAT`` is only ever returned from the unbounded query.  All solver calls
    are seeded and time-limited by ``config`` and each runs in a fresh Z3
    context (ARCHITECTURE.md §3.5).  An unbounded quantified query that is
    ``unknown`` in a fresh process was observed to become ``SAT`` later in the
    same process (ADR 0010).  The cause found was the definitions that SMT-LIB
    parsing left in Z3's main context, which every later query carried; parsing
    now runs in a private context (ADR 0019).
    Soundness does not depend on that (every ``SAT`` is a genuine model and
    ``UNSAT`` only comes from the unbounded query), but whether a witness comes
    from the unbounded query or the bounded retry can.

    Args:
        build: The query builder (see :data:`QueryBuilder`).
        config: Timeout, seed, ``quantifier_bound`` and ``minimize_witnesses``.
        minimize: Ask for a small witness (sizes of the builder's symbols).

    Returns:
        The :class:`SearchOutcome`; ``elapsed_ms`` totals both attempts.

    Example:
        >>> from custodes.ir.parser import build_spec
        >>> from custodes.ir.schema import INT, Param, seq_of
        >>> from custodes.ir.z3_encoder import encode_spec
        >>> spec = build_spec("largest", [Param(name="xs", type=seq_of(INT))], INT,
        ...     requires=["len(xs) > 0"],
        ...     ensures=["forall('i', 0, len(xs), result >= xs[i])",
        ...              "exists('i', 0, len(xs), result == xs[i])"])
        >>> def build(bound):
        ...     enc = encode_spec(spec, quantifier_bound=bound)
        ...     r = enc.fresh_result("r")
        ...     return ([enc.domain, enc.precondition(), enc.postcondition(r),
        ...              enc.side_condition(r)], [*enc.inputs.values(), r])
        >>> outcome = search(build, AuditConfig())
        >>> outcome.status.value, outcome.bounded
        ('sat', True)
    """
    constraints, symbols = build(None)
    first = _solve(constraints, symbols, config, minimize=minimize)
    if first.status is not SolverStatus.UNKNOWN:
        return SearchOutcome(first.status, first.model, False, None, first.elapsed_ms)
    unbounded_reason = first.reason_unknown or "unknown"
    bound = config.quantifier_bound
    bounded_constraints, bounded_symbols = build(bound)
    if _same_query(constraints, bounded_constraints):
        return SearchOutcome(SolverStatus.UNKNOWN, None, False, unbounded_reason, first.elapsed_ms)
    second = _solve(bounded_constraints, bounded_symbols, config, minimize=minimize)
    elapsed = first.elapsed_ms + second.elapsed_ms
    if second.status is SolverStatus.SAT:
        return SearchOutcome(SolverStatus.SAT, second.model, True, None, elapsed)
    reason = f"{unbounded_reason}; no witness with quantifier ranges <= {bound}"
    if second.status is SolverStatus.UNKNOWN:
        reason += f" found (bounded query: {second.reason_unknown or 'unknown'})"
    return SearchOutcome(SolverStatus.UNKNOWN, None, True, reason, elapsed)
