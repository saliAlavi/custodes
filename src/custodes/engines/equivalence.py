"""Engine 3: pairwise spec equivalence, implication, clustering and disambiguation questions.

Two specs ``A = (P_a, Q_a)`` and ``B = (P_b, Q_b)`` with compatible signatures
(SPECS.md §6 Engine 3, ARCHITECTURE.md §4.6) are compared over shared input
symbols: ``B``'s parameters are mapped *positionally* onto ``A``'s symbols, so
parameter names may differ, and one result symbol ``r`` (``A``'s) stands for the
return value of both.  With ``D = D_a ∧ D_b`` the conjunction of both domain
constraints (``domain_bounds``; ARCHITECTURE.md §3.3) and
``holds(c) = defined(c) ∧ value(c)`` per clause:

1. **Precondition query** ``D ∧ (P_a ⊕ P_b)``.  SAT gives an input ``x*`` that
   exactly one spec accepts: a ``precondition`` :class:`Disagreement` with
   verdicts ACCEPTS/REJECTS and a ``PRECONDITION_DISAGREEMENT`` WARNING.
2. **Postcondition query** on the shared valid domain
   ``D ∧ P_a ∧ P_b ∧ (Q_a(r) ⊕ Q_b(r))``.  SAT gives ``(x*, r*)`` where exactly
   one spec allows ``r*``: a ``postcondition`` :class:`Disagreement` with
   verdicts ALLOWS/FORBIDS and a ``POSTCONDITION_DISAGREEMENT`` WARNING.

The specs are ``EQUIVALENT`` iff both queries are UNSAT and ``D`` is
satisfiable, ``INEQUIVALENT`` if either query is SAT, and ``UNKNOWN`` otherwise;
every query that ends ``unknown`` adds a ``SOLVER_UNKNOWN`` WARNING (never a
pass).  Both queries always run, so the report says whether the specs differ in
their preconditions, their postconditions, or both.  When the ``domain_bounds``
of the two specs do not overlap (``D`` is unsatisfiable, query
:data:`QUERY_SHARED_DOMAIN`), both queries are trivially UNSAT, which proves
nothing: the status is ``UNKNOWN`` and a ``PRECONDITION_DISAGREEMENT`` WARNING
(without witness) names both specs' bounds.

Every query goes through :func:`custodes.engines.search.search` (ADR 0007):
unbounded first, then, on ``unknown``, the exact bounded-quantifier retry in
which *both* specs are encoded with the same ``quantifier_bound``.  The
postcondition (and implication) query conjoins ``side_condition(r)`` of both
encodings; the precondition query uses no postcondition, so it conjoins the
exactness of both specs' precondition encodings only (ADR 0010 §4).  A bounded
SAT is a genuine witness; UNSAT only ever comes from the unbounded query.
Witnesses are minimised over the inputs, the leading elements of numeric list
inputs and the result.  Only Z3 is used, so Python and SMT-LIB2 clauses are
compared alike.

Witness values are read with :func:`custodes.solver.model_values`; each spec's
verdict is the truth value of its ``P`` (or ``Q(r*)``) in the model.  When the
values cannot be read (e.g. a real beyond the float range), the verdict is kept,
the report carries no :class:`Disagreement` for that query, and the finding's
details say why (``witness_error``).  With ``config.replay_witnesses`` and only
Python clauses involved, a witness is replayed through the concrete evaluator
(:mod:`custodes.ir.evaluator`); a replay that disagrees with the model (e.g.
because ``float`` is analysed as exact real arithmetic, ADR 0004) adds a
``WITNESS_REPLAY_MISMATCH`` WARNING, and a replay that stops at the evaluator's
resource limit (``EvaluationLimitError``) is undecided.  When either spec
involves ``float`` or ``str`` values (``SpecIR.uses_real_abstraction`` /
``uses_string_abstraction``, or a Real / String sub-term of an SMT-LIB2 clause),
``FLOAT_ABSTRACTION`` / ``STRING_ABSTRACTION`` INFO findings come first
(ADR 0004, ADR 0009).

:func:`check_implication` decides ``D ∧ P_a ∧ P_b ∧ Q_a(r) ∧ ¬Q_b(r)`` (UNSAT:
``Q_a`` implies ``Q_b`` on the shared valid domain, provided that domain
``D ∧ P_a ∧ P_b`` is not empty; an empty one makes the implication vacuous and
the answer ``UNKNOWN``).  :func:`cluster_specs`
partitions candidate specs into semantic equivalence classes and phrases one
:class:`DisambiguationQuestion` per pair of classes.

Findings name the pair in :attr:`Finding.function`: the common name when both
specs have the same name, else ``"<a> vs <b>"``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

import z3
from pydantic import JsonValue

from custodes.config import DEFAULT_CONFIG, AuditConfig
from custodes.engines._common import FLOAT_ABSTRACTION_NOTE as _FLOAT_ABSTRACTION_NOTE
from custodes.engines._common import MINIMISED_ELEMENTS as _MINIMISED_ELEMENTS
from custodes.engines._common import clause_word as _clause_word
from custodes.engines._common import has_subterm_of_sort as _has_subterm_of_sort
from custodes.engines._common import is_real_sort as _is_real_sort
from custodes.engines._common import is_string_sort as _is_string_sort
from custodes.engines._common import quote as _quote
from custodes.engines._common import to_location as _to_location
from custodes.engines.search import QueryBuilder, SearchOutcome, search
from custodes.errors import EvaluationLimitError, SignatureMismatchError
from custodes.ir.evaluator import PyValue, all_hold
from custodes.ir.parser import RESULT_NAME
from custodes.ir.schema import Clause, ClauseKind, ClauseLanguage, SpecIR
from custodes.ir.z3_encoder import SpecEncoding, encode_spec
from custodes.reporting.models import (
    ClusteringReport,
    Disagreement,
    DisambiguationQuestion,
    EquivalenceReport,
    EquivalenceStatus,
    Finding,
    FindingKind,
    Severity,
    SolverStatus,
    Verdict,
    Witness,
    value_repr,
)
from custodes.solver import model_value, model_values

__all__ = [
    "QUERY_POSTCONDITION",
    "QUERY_PRECONDITION",
    "QUERY_SHARED_DOMAIN",
    "check_equivalence",
    "check_implication",
    "cluster_specs",
]

QUERY_PRECONDITION = "precondition_disagreement"
"""Name of query 1 (``D ∧ (P_a ⊕ P_b)``) in finding details."""
QUERY_POSTCONDITION = "postcondition_disagreement"
"""Name of query 2 (``D ∧ P_a ∧ P_b ∧ (Q_a(r) ⊕ Q_b(r))``) in finding details."""
QUERY_SHARED_DOMAIN = "shared_domain"
"""Name of the query ``D_a ∧ D_b`` (do the specs' ``domain_bounds`` overlap?) in finding details."""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def check_equivalence(a: SpecIR, b: SpecIR, config: AuditConfig) -> EquivalenceReport:
    """Decide whether ``a`` and ``b`` accept the same inputs and allow the same outputs.

    See the module docstring for the exact queries and findings.

    Args:
        a: Spec A; witnesses use its parameter names.
        b: Spec B; its parameters are matched with A's by position.
        config: Solver timeout and seed, ``quantifier_bound`` for the bounded
            retry, ``minimize_witnesses`` and ``replay_witnesses``.

    Returns:
        ``EQUIVALENT`` iff both queries are UNSAT and the two specs'
        ``domain_bounds`` overlap; ``INEQUIVALENT`` (with a concrete
        :class:`Disagreement` per SAT query whose witness could be read) if
        either is SAT; otherwise ``UNKNOWN`` (a query was undecided, or the
        bounds leave no input in common).

    Raises:
        SignatureMismatchError: if the specs differ in the number of parameters,
            a parameter type (by position) or the return type.
        SpecParseError: for an SMT-LIB2 clause Z3 cannot parse or invalid
            ``domain_bounds`` (adapters reject both when loading).
        UnsupportedExpressionError: for an expression the encoder cannot represent.

    Example:
        >>> from custodes.ir.parser import build_spec
        >>> from custodes.ir.schema import INT, Param
        >>> a = build_spec("pos", [Param(name="x", type=INT)], INT, requires=["x > 0"])
        >>> b = build_spec("pos", [Param(name="y", type=INT)], INT, requires=["not y <= 0"])
        >>> check_equivalence(a, b, AuditConfig()).status.value
        'equivalent'
    """
    return _Comparison(a, b, config).equivalence()


def check_implication(a: SpecIR, b: SpecIR, config: AuditConfig) -> SolverStatus:
    """Search for an output ``a`` allows and ``b`` forbids on their shared valid domain.

    The query is ``D ∧ P_a ∧ P_b ∧ Q_a(r) ∧ ¬Q_b(r)`` over shared inputs (``b``'s
    parameters matched by position) through :func:`~custodes.engines.search.search`.

    Returns:
        ``UNSAT``: ``Q_a`` implies ``Q_b`` for every input both specs accept
        (within both ``domain_bounds``), and at least one such input exists;
        ``SAT``: it does not; ``UNKNOWN``: Z3 could not decide, or no input is
        accepted by both specs (then the implication would hold only
        vacuously; never a pass).

    Raises:
        SignatureMismatchError, SpecParseError, UnsupportedExpressionError: as for
            :func:`check_equivalence`.

    Example:
        >>> from custodes.ir.parser import build_spec
        >>> from custodes.ir.schema import INT, Param
        >>> x = [Param(name="x", type=INT)]
        >>> tight = build_spec("f", x, INT, ensures=["result == x + 1"])
        >>> weak = build_spec("f", x, INT, ensures=["result > x"])
        >>> check_implication(tight, weak, AuditConfig()).value
        'unsat'
    """
    return _Comparison(a, b, config).implication()


def cluster_specs(
    specs: Sequence[SpecIR], config: AuditConfig = DEFAULT_CONFIG
) -> ClusteringReport:
    """Partition ``specs`` into semantic equivalence classes and phrase questions between them.

    Each spec joins the first existing cluster (in cluster order) whose members
    it is all ``EQUIVALENT`` to (:func:`check_equivalence`); otherwise it starts
    a new cluster, so every cluster's members are pairwise equivalent.
    :func:`check_equivalence` compares on ``D_a ∧ D_b``, which is transitive
    only when every spec has the same ``domain_bounds`` (by parameter
    position): then one comparison with the cluster's representative (first
    member) decides; otherwise the spec is compared with the members in order
    until one comparison is not ``EQUIVALENT``.  An ``UNKNOWN`` comparison counts
    as "not equivalent" and its pair of spec indices (the cluster member first)
    is recorded in ``unknown_pairs``.  Clusters are ordered by their first
    member; ``agreement_rate`` is ``len(largest cluster) / K`` (``0.0`` for no
    specs).

    For each pair of clusters ``i < j``, one :class:`DisambiguationQuestion` is
    built from the comparison that kept cluster ``j``'s first member out of
    cluster ``i`` (spec A = that member of cluster ``i``; its representative
    when all ``domain_bounds`` agree): from the postcondition disagreement when
    there is one, else from the precondition disagreement, e.g. ``"When
    balance=0 and amount=10, should result=-10 be allowed?"`` or ``"Should the
    input balance=0, amount=10 be accepted as valid?"`` (values rendered with
    ``repr``).  A pair whose comparison was ``UNKNOWN``, or whose witness could
    not be read, has no question.

    ``config`` defaults to :data:`~custodes.config.DEFAULT_CONFIG`, so the
    SPECS.md §6 call form ``cluster_specs(specs)`` works.

    Raises:
        SignatureMismatchError: if any spec's signature is incompatible with the
            first spec's (checked before any query runs).
        SpecParseError, UnsupportedExpressionError: as for :func:`check_equivalence`.

    Example:
        >>> from custodes.ir.parser import build_spec
        >>> from custodes.ir.schema import INT, Param
        >>> x = [Param(name="x", type=INT)]
        >>> specs = [build_spec("f", x, INT, ensures=[e])
        ...          for e in ["result == x + 1", "result - 1 == x", "result == x"]]
        >>> report = cluster_specs(specs)
        >>> report.clusters, round(report.agreement_rate, 3)
        ([[0, 1], [2]], 0.667)
    """
    for index, spec in enumerate(specs[1:], start=1):
        problem = _signature_problem(specs[0], spec)
        if problem is not None:
            raise SignatureMismatchError(
                f"cannot cluster the specs: spec 0 (`{specs[0].name}`) and spec {index} "
                f"(`{spec.name}`) have incompatible signatures: {problem}"
            )
    # Equivalence on D_a ∧ D_b is transitive only when every spec has the same D.
    transitive = len({_positional_bounds(spec) for spec in specs}) <= 1
    clusters: list[list[int]] = []
    unknown_pairs: list[tuple[int, int]] = []
    between: dict[tuple[int, int], EquivalenceReport] = {}
    for index, spec in enumerate(specs):
        reports: dict[int, EquivalenceReport] = {}
        home: int | None = None
        for number, members in enumerate(clusters):
            for member in members[:1] if transitive else members:
                report = check_equivalence(specs[member], spec, config)
                if report.status is not EquivalenceStatus.EQUIVALENT:
                    if report.status is EquivalenceStatus.UNKNOWN:
                        unknown_pairs.append((member, index))
                    reports[number] = report
                    break
            else:
                home = number
                break
        if home is not None:
            clusters[home].append(index)
            continue
        new = len(clusters)
        clusters.append([index])
        for number, report in reports.items():
            between[(number, new)] = report
    questions = [
        question
        for (i, j), report in sorted(between.items())
        if (question := _question(report, i, j)) is not None
    ]
    largest = max((len(members) for members in clusters), default=0)
    return ClusteringReport(
        clusters=clusters,
        agreement_rate=largest / len(specs) if specs else 0.0,
        questions=questions,
        unknown_pairs=unknown_pairs,
    )


# ---------------------------------------------------------------------------
# Signatures
# ---------------------------------------------------------------------------


def _signature_text(spec: SpecIR) -> str:
    params = ", ".join(f"{p.name}: {p.type}" for p in spec.params)
    return f"({params}) -> {spec.return_type}"


def _signature_problem(a: SpecIR, b: SpecIR) -> str | None:
    """Why ``b``'s signature is incompatible with ``a``'s (``None`` when compatible).

    Compatible means: the same number of parameters, the same type at every
    position, and the same return type.  Parameter names may differ.
    """
    if len(a.params) != len(b.params):
        return (
            f"`{a.name}{_signature_text(a)}` takes {_count(len(a.params), 'parameter')} but "
            f"`{b.name}{_signature_text(b)}` takes {len(b.params)}"
        )
    for position, (pa, pb) in enumerate(zip(a.params, b.params, strict=True), start=1):
        if pa.type != pb.type:
            return (
                f"parameter {position} is `{pa.name}: {pa.type}` in `{a.name}` but "
                f"`{pb.name}: {pb.type}` in `{b.name}`"
            )
    if a.return_type != b.return_type:
        return f"`{a.name}` returns {a.return_type} but `{b.name}` returns {b.return_type}"
    return None


def _positional_bounds(spec: SpecIR) -> tuple[tuple[int, int, int], ...]:
    """``domain_bounds`` keyed by parameter position (``(position, lo, hi)``, sorted)."""
    position = {p.name: k for k, p in enumerate(spec.params)}
    return tuple(
        sorted(
            (position.get(name, -1), lo, hi) for name, (lo, hi) in spec.meta.domain_bounds.items()
        )
    )


def _count(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _all(parts: Iterable[z3.BoolRef]) -> z3.BoolRef:
    """``And(parts)`` without literal ``True`` conjuncts (``True`` when empty)."""
    kept = [p for p in parts if not z3.is_true(p)]
    if not kept:
        return z3.BoolVal(True)
    return kept[0] if len(kept) == 1 else z3.And(*kept)


def _minimised(symbols: Iterable[z3.ExprRef], quantifier_bound: int) -> list[z3.ExprRef]:
    """Terms whose size a witness minimises: the symbols plus leading numeric list elements.

    :func:`~custodes.solver.check_minimized` measures a sequence by its length
    only, which leaves witnesses such as ``xs=[30172, 30172]``.  The first
    ``min(quantifier_bound, 8)`` elements of every ``list[int]``/``list[float]``
    symbol are added (an element past the end is unconstrained, so it costs
    nothing).  This only changes which model is kept, never the status.
    """
    terms: list[z3.ExprRef] = []
    count = min(quantifier_bound, _MINIMISED_ELEMENTS)
    for symbol in symbols:
        terms.append(symbol)
        sort = symbol.sort()
        if (
            isinstance(sort, z3.SeqSortRef)
            and not sort.is_string()
            and sort.basis().kind() in (z3.Z3_INT_SORT, z3.Z3_REAL_SORT)
        ):
            terms.extend(symbol[i] for i in range(count))
    return terms


def _truth(model: z3.ModelRef, formula: z3.BoolRef, config: AuditConfig) -> bool | None:
    """Truth value of ``formula`` in ``model`` (``None`` if Z3 cannot reduce it to a literal)."""
    try:
        value = model_value(model, formula, config=config)
    except ValueError:
        return None
    if z3.is_true(value):
        return True
    if z3.is_false(value):
        return False
    return None


def _as_env(values: Mapping[str, JsonValue]) -> dict[str, PyValue]:
    """Model values as an evaluator environment.

    Raises:
        ValueError: for a mapping value (model values are scalars and lists).
    """
    env: dict[str, PyValue] = {}
    for name, value in values.items():
        if isinstance(value, dict):
            raise ValueError(f"model value of `{name}` is a mapping, not a Python value: {value!r}")
        env[name] = value
    return env


def _and_list(items: Sequence[str]) -> str:
    """``a``, ``a and b``, ``a, b and c``."""
    if len(items) <= 2:
        return " and ".join(items)
    return ", ".join(items[:-1]) + f" and {items[-1]}"


def _assignments(values: Mapping[str, JsonValue]) -> list[str]:
    return [f"{name}={value_repr(value)}" for name, value in values.items()]


def _format_input(values: Mapping[str, JsonValue]) -> str:
    if not values:
        return "the call with no arguments"
    return "the input " + ", ".join(_assignments(values))


def _sentence(text: str) -> str:
    """``text`` with its first character upper-cased."""
    return text[:1].upper() + text[1:]


def _describe_clauses(clauses: Sequence[Clause]) -> str:
    """``precondition `a` (line 3)`` or ``postconditions `a` and `b```."""
    if len(clauses) == 1:
        return f"{_clause_word(clauses[0])} {_quote(clauses[0])}"
    word = "preconditions" if clauses[0].kind is ClauseKind.REQUIRES else "postconditions"
    return f"{word} {_and_list([_quote(c) for c in clauses])}"


def _question(
    report: EquivalenceReport, cluster_a: int, cluster_b: int
) -> DisambiguationQuestion | None:
    """The question separating two clusters, from their representatives' comparison."""
    disagreement = report.postcondition_disagreement or report.precondition_disagreement
    if disagreement is None:
        return None
    if disagreement.kind == "postcondition":
        where = _and_list(_assignments(disagreement.inputs))
        when = f"When {where}" if where else "When called with no arguments"
        prompt = (
            f"{when}, should {RESULT_NAME}={value_repr(disagreement.candidate_output)} be allowed?"
        )
        kind: Literal["precondition_conflict", "postcondition_conflict"] = "postcondition_conflict"
    else:
        prompt = f"Should {_format_input(disagreement.inputs)} be accepted as valid?"
        kind = "precondition_conflict"
    return DisambiguationQuestion(
        kind=kind,
        inputs=dict(disagreement.inputs),
        candidate_output=disagreement.candidate_output,
        spec_a_verdict=disagreement.spec_a_verdict,
        spec_b_verdict=disagreement.spec_b_verdict,
        prompt=prompt,
        cluster_a=cluster_a,
        cluster_b=cluster_b,
    )


@dataclass(frozen=True)
class _Replay:
    """Outcome of replaying a witness through the concrete evaluator.

    ``replayed`` is true iff the replay ran to a verdict (``matches``); ``note``
    explains a mismatch or an undecided replay.
    """

    replayed: bool
    matches: bool | None
    note: str | None


_NOT_REPLAYED = _Replay(False, None, None)


@dataclass(frozen=True)
class _Reading:
    """What a SAT model of one query says, or why it could not be read.

    ``a_holds``/``b_holds`` are the truth values of ``P`` (precondition query) or
    ``Q(r*)`` (postcondition query) of each spec in the model; ``failing`` are
    the clauses of the spec whose verdict is negative that are false in the model.
    """

    inputs: dict[str, JsonValue]
    output: JsonValue
    a_holds: bool
    b_holds: bool
    failing: list[Clause]
    error: str | None
    inputs_read: bool = False
    """With ``error``: the inputs were read and only the output could not be."""


# ---------------------------------------------------------------------------
# One comparison
# ---------------------------------------------------------------------------


_Side = Literal["A", "B"]


class _Comparison:
    """State of one comparison of two specs: shared encodings and findings."""

    def __init__(self, a: SpecIR, b: SpecIR, config: AuditConfig) -> None:
        problem = _signature_problem(a, b)
        if problem is not None:
            raise SignatureMismatchError(
                f"cannot compare spec A (`{a.name}`) with spec B (`{b.name}`): {problem}"
            )
        self._a = a
        self._b = b
        self._config = config
        self._encodings: dict[int | None, tuple[SpecEncoding, SpecEncoding]] = {}
        # Encoding up front surfaces encoder errors before any query runs.
        self._base_a, self._base_b = self._pair(None)
        self._function = a.name if a.name == b.name else f"{a.name} vs {b.name}"
        self._findings: list[Finding] = []

    # -- infrastructure ------------------------------------------------------

    def _pair(self, bound: int | None) -> tuple[SpecEncoding, SpecEncoding]:
        """Both specs encoded with ``bound``; B's parameters reuse A's symbols by position."""
        cached = self._encodings.get(bound)
        if cached is None:
            enc_a = encode_spec(self._a, quantifier_bound=bound)
            shared = {
                pb.name: enc_a.inputs[pa.name]
                for pa, pb in zip(self._a.params, self._b.params, strict=True)
            }
            enc_b = encode_spec(self._b, inputs=shared, quantifier_bound=bound)
            cached = (enc_a, enc_b)
            self._encodings[bound] = cached
        return cached

    def _label(self, side: _Side) -> str:
        spec = self._a if side == "A" else self._b
        return f"spec {side} (`{spec.name}`)"

    def _spec(self, side: _Side) -> SpecIR:
        return self._a if side == "A" else self._b

    def _add(
        self,
        kind: FindingKind,
        severity: Severity,
        message: str,
        *,
        clauses: Sequence[Clause] = (),
        fallback: SpecIR | None = None,
        witness: Witness | None = None,
        status: SolverStatus | None = None,
        details: dict[str, JsonValue] | None = None,
    ) -> None:
        located = [c for c in clauses if c.location is not None]
        span = located[0].location if located else (fallback.location if fallback else None)
        self._findings.append(
            Finding(
                kind=kind,
                severity=severity,
                function=self._function,
                message=message,
                clause="; ".join(c.source for c in clauses) or None,
                location=_to_location(span),
                witness=witness,
                solver_status=status,
                details=details or {},
            )
        )

    # -- the queries ---------------------------------------------------------

    def _precondition_query(self) -> QueryBuilder:
        """``D ∧ (P_a ⊕ P_b)`` plus the exactness of both precondition encodings."""

        def build(bound: int | None) -> tuple[list[z3.BoolRef], list[z3.ExprRef]]:
            enc_a, enc_b = self._pair(bound)
            constraints = [
                enc_a.domain,
                enc_b.domain,
                z3.Xor(enc_a.precondition(), enc_b.precondition()),
                _all(e.exact for e in (*enc_a.pre, *enc_b.pre)),
            ]
            return constraints, _minimised(enc_a.inputs.values(), self._config.quantifier_bound)

        return build

    def _shared_domain(self, enc_a: SpecEncoding, enc_b: SpecEncoding) -> list[z3.BoolRef]:
        """``D ∧ P_a ∧ P_b`` plus both side conditions for the shared result ``r``."""
        r = enc_a.result
        return [
            enc_a.domain,
            enc_b.domain,
            enc_a.precondition(),
            enc_b.precondition(),
            enc_a.side_condition(r),
            enc_b.side_condition(r),
        ]

    def _postcondition_query(self) -> QueryBuilder:
        """``D ∧ P_a ∧ P_b ∧ (Q_a(r) ⊕ Q_b(r))`` plus both side conditions."""

        def build(bound: int | None) -> tuple[list[z3.BoolRef], list[z3.ExprRef]]:
            enc_a, enc_b = self._pair(bound)
            r = enc_a.result
            constraints = [
                *self._shared_domain(enc_a, enc_b),
                z3.Xor(enc_a.postcondition(r), enc_b.postcondition(r)),
            ]
            symbols = [*enc_a.inputs.values(), r]
            return constraints, _minimised(symbols, self._config.quantifier_bound)

        return build

    def _domain_query(self) -> QueryBuilder:
        """``D_a ∧ D_b``: do the two specs' ``domain_bounds`` leave any input in common?"""

        def build(bound: int | None) -> tuple[list[z3.BoolRef], list[z3.ExprRef]]:
            enc_a, enc_b = self._pair(bound)
            return [enc_a.domain, enc_b.domain], []

        return build

    def _valid_domain_query(self) -> QueryBuilder:
        """``D ∧ P_a ∧ P_b`` plus the exactness of both precondition encodings."""

        def build(bound: int | None) -> tuple[list[z3.BoolRef], list[z3.ExprRef]]:
            enc_a, enc_b = self._pair(bound)
            constraints = [
                enc_a.domain,
                enc_b.domain,
                enc_a.precondition(),
                enc_b.precondition(),
                _all(e.exact for e in (*enc_a.pre, *enc_b.pre)),
            ]
            return constraints, []

        return build

    def _implication_query(self) -> QueryBuilder:
        """``D ∧ P_a ∧ P_b ∧ Q_a(r) ∧ ¬Q_b(r)`` plus both side conditions."""

        def build(bound: int | None) -> tuple[list[z3.BoolRef], list[z3.ExprRef]]:
            enc_a, enc_b = self._pair(bound)
            r = enc_a.result
            constraints = [
                *self._shared_domain(enc_a, enc_b),
                enc_a.postcondition(r),
                z3.Not(enc_b.postcondition(r)),
            ]
            return constraints, [*enc_a.inputs.values(), r]

        return build

    # -- the runs ------------------------------------------------------------

    def implication(self) -> SolverStatus:
        """Status of the implication query (UNSAT: ``Q_a ⇒ Q_b`` on a non-empty shared domain)."""
        status = search(self._implication_query(), self._config, minimize=False).status
        if status is not SolverStatus.UNSAT:
            return status
        # UNSAT over an empty shared valid domain would be a vacuous "proof".
        shared = search(self._valid_domain_query(), self._config, minimize=False)
        return SolverStatus.UNSAT if shared.status is SolverStatus.SAT else SolverStatus.UNKNOWN

    def equivalence(self) -> EquivalenceReport:
        """Run both queries and build the report (abstraction notices first)."""
        self._add_abstractions()
        shared = search(self._domain_query(), self._config, minimize=False)
        if shared.status is SolverStatus.UNSAT:
            self._report_disjoint_domains()
        pre = search(self._precondition_query(), self._config)
        pre_disagreement = self._conclude(QUERY_PRECONDITION, pre)
        post = search(self._postcondition_query(), self._config)
        post_disagreement = self._conclude(QUERY_POSTCONDITION, post)
        statuses = (pre.status, post.status)
        if SolverStatus.SAT in statuses:
            status = EquivalenceStatus.INEQUIVALENT
        elif statuses == (SolverStatus.UNSAT, SolverStatus.UNSAT) and (
            shared.status is not SolverStatus.UNSAT
        ):
            status = EquivalenceStatus.EQUIVALENT
        else:
            status = EquivalenceStatus.UNKNOWN
        return EquivalenceReport(
            spec_a=self._a.name,
            spec_b=self._b.name,
            status=status,
            precondition_status=pre.status,
            postcondition_status=post.status,
            precondition_disagreement=pre_disagreement,
            postcondition_disagreement=post_disagreement,
            findings=list(self._findings),
        )

    def _conclude(self, query: str, outcome: SearchOutcome) -> Disagreement | None:
        """Report one query's outcome; return its disagreement when SAT and readable."""
        if outcome.status is SolverStatus.UNKNOWN:
            self._report_unknown(query, outcome)
            return None
        if outcome.status is SolverStatus.UNSAT:
            return None
        return self._report_disagreement(query, outcome)

    def _report_disjoint_domains(self) -> None:
        """WARNING: the ``domain_bounds`` leave no input in common, so nothing can be compared."""

        def described(spec: SpecIR) -> str:
            bounds = spec.meta.domain_bounds
            if not bounds:
                return "no domain_bounds"
            return ", ".join(f"{name} in [{lo}, {hi}]" for name, (lo, hi) in bounds.items())

        def as_json(spec: SpecIR) -> dict[str, JsonValue]:
            return {name: [lo, hi] for name, (lo, hi) in spec.meta.domain_bounds.items()}

        self._add(
            FindingKind.PRECONDITION_DISAGREEMENT,
            Severity.WARNING,
            _sentence(
                f"{self._label('A')} and {self._label('B')} have no input in common: their "
                f"domain_bounds do not overlap ({described(self._a)} for spec A; "
                f"{described(self._b)} for spec B), so their preconditions and postconditions "
                "cannot be compared. Both disagreement queries are trivially unsatisfiable, "
                "which is no evidence of equivalence; the comparison is undecided."
            ),
            fallback=self._b,
            status=SolverStatus.UNSAT,
            details={
                "query": QUERY_SHARED_DOMAIN,
                "domain_bounds_a": as_json(self._a),
                "domain_bounds_b": as_json(self._b),
            },
        )

    # -- abstractions --------------------------------------------------------

    def _terms(self) -> list[z3.ExprRef]:
        enc_a, enc_b = self._base_a, self._base_b
        r = enc_a.result
        return [
            enc_a.domain,
            enc_b.domain,
            enc_a.precondition(),
            enc_b.precondition(),
            enc_a.postcondition(r),
            enc_b.postcondition(r),
        ]

    def _add_abstractions(self) -> None:
        """``FLOAT_ABSTRACTION`` then ``STRING_ABSTRACTION`` when the comparison involves them."""
        subject = f"comparison of {self._label('A')} and {self._label('B')}"
        uses_reals = self._a.uses_real_abstraction or self._b.uses_real_abstraction
        if uses_reals or _has_subterm_of_sort(_is_real_sort, *self._terms()):
            self._add(
                FindingKind.FLOAT_ABSTRACTION,
                Severity.INFO,
                f"{_FLOAT_ABSTRACTION_NOTE} This {subject} holds for that real-number abstraction.",
                details={"abstraction": "float -> Real"},
            )
        uses_strings = self._a.uses_string_abstraction or self._b.uses_string_abstraction
        if uses_strings or _has_subterm_of_sort(_is_string_sort, *self._terms()):
            self._add(
                FindingKind.STRING_ABSTRACTION,
                Severity.INFO,
                "`str` values are analysed as Z3 strings, whose characters end at U+2FFFF; "
                "Python strings may also hold characters up to U+10FFFF (ADR 0008). This "
                f"{subject} holds for strings without such characters.",
                details={"abstraction": "str -> Z3 String (characters <= U+2FFFF)"},
            )

    # -- unknown -------------------------------------------------------------

    def _report_unknown(self, query: str, outcome: SearchOutcome) -> None:
        reason = outcome.reason_unknown or "unknown"
        if query == QUERY_PRECONDITION:
            description = (
                f"whether {self._label('A')} and {self._label('B')} accept the same inputs"
            )
        else:
            description = (
                f"whether {self._label('A')} and {self._label('B')} allow the same outputs on "
                "the inputs both accept"
            )
        details: dict[str, JsonValue] = {
            "query": query,
            "reason_unknown": reason,
            "bounded_retry": outcome.bounded,
        }
        if outcome.bounded:
            details["quantifier_bound"] = self._config.quantifier_bound
        self._add(
            FindingKind.SOLVER_UNKNOWN,
            Severity.WARNING,
            f"Z3 could not decide {description} (query `{query}`): it answered unknown "
            f"({reason}). This is not treated as agreement; raise timeout_ms or "
            "quantifier_bound, or simplify the specs.",
            status=SolverStatus.UNKNOWN,
            details=details,
        )

    # -- disagreements -------------------------------------------------------

    def _read(self, query: str, outcome: SearchOutcome) -> _Reading:
        """Witness values, both verdicts and the failing clauses from a SAT model."""
        model = outcome.model
        if model is None:  # pragma: no cover - SAT outcomes always carry a model
            return _Reading({}, None, False, False, [], "the solver returned no model")
        enc_a, enc_b = self._pair(self._config.quantifier_bound if outcome.bounded else None)
        r = enc_a.result
        precondition = query == QUERY_PRECONDITION
        try:
            inputs = model_values(model, enc_a.inputs, config=self._config)
        except ValueError as exc:
            return _Reading({}, None, False, False, [], str(exc))
        output: JsonValue = None
        if not precondition:
            # Read separately: the input is still reported when the output cannot be read.
            try:
                output = model_values(model, {RESULT_NAME: r}, config=self._config)[RESULT_NAME]
            except ValueError as exc:
                return _Reading(inputs, None, False, False, [], str(exc), inputs_read=True)

        def holds(enc: SpecEncoding) -> z3.BoolRef:
            return enc.precondition() if precondition else enc.postcondition(r)

        # The model satisfies P_a ⊕ P_b (or Q_a ⊕ Q_b), so one truth value fixes both.
        a_holds = _truth(model, holds(enc_a), self._config)
        if a_holds is None:
            b_truth = _truth(model, holds(enc_b), self._config)
            if b_truth is None:
                return _Reading(
                    inputs,
                    output,
                    False,
                    False,
                    [],
                    "Z3 could not evaluate either spec's "
                    f"{'preconditions' if precondition else 'postconditions'} in the model",
                )
            a_holds = not b_truth
        b_holds = not a_holds
        rejecting = enc_b if a_holds else enc_a
        failing: list[Clause] = []
        if precondition:
            for i, clause in enumerate(rejecting.spec.preconditions):
                if _truth(model, rejecting.pre_holds(i), self._config) is False:
                    failing.append(clause)
        else:
            for j, clause in enumerate(rejecting.spec.postconditions):
                if _truth(model, rejecting.post_holds(j, r), self._config) is False:
                    failing.append(clause)
        return _Reading(inputs, output, a_holds, b_holds, failing, None)

    def _report_disagreement(self, query: str, outcome: SearchOutcome) -> Disagreement | None:
        precondition = query == QUERY_PRECONDITION
        kind = (
            FindingKind.PRECONDITION_DISAGREEMENT
            if precondition
            else FindingKind.POSTCONDITION_DISAGREEMENT
        )
        details: dict[str, JsonValue] = {"query": query}
        if outcome.bounded:
            bound = self._config.quantifier_bound
            details["bounded_witness"] = True
            details["quantifier_bound"] = bound
            details["witness_search"] = (
                "Z3 answered unknown for the quantified query; this witness was found by the "
                f"exact bounded retry, with every quantifier range spanning at most {bound} "
                "indices (ADR 0007), so it is a genuine witness"
            )
        reading = self._read(query, outcome)
        if reading.error is not None:
            details["witness_error"] = reading.error
            what = (
                "an input exactly one of them accepts"
                if precondition
                else "an input both accept and an output exactly one of them allows"
            )
            unread = "the witness"
            witness = None
            if reading.inputs_read:
                what += f" ({_format_input(reading.inputs)})"
                unread = "the output"
                witness = Witness(
                    inputs=reading.inputs,
                    note=f"the output could not be read from the model: {reading.error}",
                )
            self._add(
                kind,
                Severity.WARNING,
                _sentence(
                    f"{self._label('A')} and {self._label('B')} disagree: Z3 found {what}, but "
                    f"{unread} could not be read from the model ({reading.error})."
                ),
                witness=witness,
                status=SolverStatus.SAT,
                details=details,
            )
            return None
        if precondition:
            yes, no = Verdict.ACCEPTS, Verdict.REJECTS
        else:
            yes, no = Verdict.ALLOWS, Verdict.FORBIDS
        verdict_a = yes if reading.a_holds else no
        verdict_b = yes if reading.b_holds else no
        positive: _Side = "A" if reading.a_holds else "B"
        negative: _Side = "B" if reading.a_holds else "A"
        details["spec_a_verdict"] = verdict_a.value
        details["spec_b_verdict"] = verdict_b.value
        details["failing_clauses"] = [c.source for c in reading.failing]
        because = ""
        if reading.failing:
            verb = "does" if len(reading.failing) == 1 else "do"
            because = f": its {_describe_clauses(reading.failing)} {verb} not hold"
        replay = self._replay(precondition, reading, verdict_a, verdict_b)
        outputs: dict[str, JsonValue] = {} if precondition else {RESULT_NAME: reading.output}
        if precondition:
            message = _sentence(
                f"{self._label(positive)} accepts {_format_input(reading.inputs)} but "
                f"{self._label(negative)} rejects it{because}. The specs disagree on which "
                "inputs are valid."
            )
            note = (
                f"spec A {verdict_a.value.lower()} and spec B {verdict_b.value.lower()} the input"
            )
        else:
            candidate = f"{RESULT_NAME}={value_repr(reading.output)}"
            message = (
                f"For {_format_input(reading.inputs)}, which both specs accept, "
                f"{self._label(positive)} allows {candidate} but {self._label(negative)} "
                f"forbids it{because}. The specs disagree on which outputs are correct."
            )
            note = (
                f"spec A {verdict_a.value.lower()} and spec B {verdict_b.value.lower()} {candidate}"
            )
        witness = Witness(
            inputs=reading.inputs,
            outputs=outputs,
            note=replay.note if replay.note is not None else note,
            replayed=replay.replayed,
            replay_matches=replay.matches,
        )
        self._add(
            kind,
            Severity.WARNING,
            message,
            clauses=reading.failing,
            fallback=self._spec(negative),
            witness=witness,
            status=SolverStatus.SAT,
            details=details,
        )
        if replay.replayed and replay.matches is False:
            self._report_mismatch(query, replay, outcome)
        return Disagreement(
            kind="precondition" if precondition else "postcondition",
            inputs=reading.inputs,
            candidate_output=None if precondition else reading.output,
            spec_a_verdict=verdict_a,
            spec_b_verdict=verdict_b,
        )

    # -- concrete replay -----------------------------------------------------

    def _replayable(self, clauses: Iterable[Clause]) -> bool:
        return self._config.replay_witnesses and all(
            c.language is ClauseLanguage.PYTHON and c.expr is not None for c in clauses
        )

    @staticmethod
    def _domain_problems(spec: SpecIR, env: Mapping[str, PyValue], side: _Side) -> list[str]:
        problems = []
        for name, (lo, hi) in spec.meta.domain_bounds.items():
            value = env.get(name)
            if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
                problems.append(
                    f"{name}={value_repr(value)} is outside spec {side}'s domain_bounds [{lo}, {hi}]"
                )
        return problems

    def _replay(
        self, precondition: bool, reading: _Reading, verdict_a: Verdict, verdict_b: Verdict
    ) -> _Replay:
        """Do the verdicts of both specs hold when their Python clauses are evaluated?"""
        a, b = self._a, self._b
        involved = [*a.preconditions, *b.preconditions]
        if not precondition:
            involved += [*a.postconditions, *b.postconditions]
        if not self._replayable(involved):
            return _NOT_REPLAYED
        try:
            env_a = _as_env(reading.inputs)
        except ValueError as exc:  # pragma: no cover - model values are never mappings
            return _Replay(False, None, f"concrete replay is undecided: {exc}")
        env_b = {pb.name: env_a[pa.name] for pa, pb in zip(a.params, b.params, strict=True)}
        problems = self._domain_problems(a, env_a, "A") + self._domain_problems(b, env_b, "B")
        try:
            pre_a = all_hold(a.preconditions, env_a)
            pre_b = all_hold(b.preconditions, env_b)
            if precondition:
                observed = {"A": pre_a, "B": pre_b}
                claimed = {"A": verdict_a is Verdict.ACCEPTS, "B": verdict_b is Verdict.ACCEPTS}
                words = ("accepts", "rejects")
            else:
                for side, holds in (("A", pre_a), ("B", pre_b)):
                    if not holds:
                        problems.append(f"spec {side}'s preconditions do not hold for this input")
                output = reading.output
                if isinstance(output, dict):  # pragma: no cover - model values are never mappings
                    return _Replay(False, None, "concrete replay is undecided: mapping result")
                post_a = all_hold(a.postconditions, {**env_a, RESULT_NAME: output})
                post_b = all_hold(b.postconditions, {**env_b, RESULT_NAME: output})
                observed = {"A": post_a, "B": post_b}
                claimed = {"A": verdict_a is Verdict.ALLOWS, "B": verdict_b is Verdict.ALLOWS}
                words = ("allows", "forbids")
        except EvaluationLimitError as exc:
            return _Replay(False, None, f"concrete replay stopped at a resource limit: {exc}")
        subject = "the input" if precondition else f"{RESULT_NAME}={value_repr(reading.output)}"
        for side in ("A", "B"):
            if observed[side] != claimed[side]:
                in_python = words[0] if observed[side] else words[1]
                in_z3 = words[0] if claimed[side] else words[1]
                problems.append(
                    f"in Python spec {side} {in_python} {subject}, but in Z3's model it {in_z3} it"
                )
        if problems:
            return _Replay(True, False, "; ".join(problems))
        return _Replay(True, True, None)

    def _report_mismatch(self, query: str, replay: _Replay, outcome: SearchOutcome) -> None:
        """Add ``WITNESS_REPLAY_MISMATCH`` with the exact model values (Z3 syntax)."""
        model = outcome.model
        if model is None:  # pragma: no cover - SAT outcomes always carry a model
            return
        symbols: dict[str, z3.ExprRef] = dict(self._base_a.inputs)
        if query == QUERY_POSTCONDITION:
            symbols[RESULT_NAME] = self._base_a.result
        exact: dict[str, JsonValue] = {}
        for name, symbol in symbols.items():
            try:
                value = model_value(model, symbol, config=self._config)
            except ValueError as exc:
                exact[name] = f"<unavailable: {exc}>"
                continue
            # Z3 prints algebraic numbers as rounded decimals; root-obj is exact.
            exact[name] = value.sexpr() if z3.is_algebraic_value(value) else str(value)
        if self._a.uses_real_abstraction or self._b.uses_real_abstraction:
            explanation = (
                " The specs involve `float`, which Z3 analyses as exact real arithmetic "
                "(ADR 0004): Python's rounding can disagree with the real-number witness, so the "
                "disagreement holds for the real-number abstraction but this witness does not "
                "show it in Python."
            )
        else:
            explanation = (
                " No `float` is involved, so the float abstraction (ADR 0004) does not explain "
                "the difference between Z3's model and Python; please report it."
            )
        self._add(
            FindingKind.WITNESS_REPLAY_MISMATCH,
            Severity.WARNING,
            f"The witness of the `{query}` query does not replay concretely in Python: "
            f"{replay.note}.{explanation} The symbolic verdict is kept.",
            details={"query": query, "replay": replay.note, "exact_model_values": exact},
        )
