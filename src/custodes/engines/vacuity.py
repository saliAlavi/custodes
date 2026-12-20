"""Engine 1: vacuity, consistency, tautology, redundancy, under-specification, partiality.

:func:`audit_vacuity` asks Z3 whether a spec can mean anything at all
(SPECS.md §6 Engine 1, ADR 0002).  With ``D`` the domain constraint from
``domain_bounds``, ``P(x) = ⋀ holds(preᵢ)``, ``Q(x, r) = ⋀ holds(postⱼ)`` and
``holds(c) = defined(c) ∧ value(c)`` (ARCHITECTURE.md §3.3), the checks run in
this order:

1. ``VACUOUS_PRECONDITION`` (CRITICAL): ``SAT(D ∧ P)``.  UNSAT means no valid
   input exists; a minimal conflicting subset of the preconditions is reported
   and the audit stops (``halted_early``).
2. ``UNSATISFIABLE_SPEC`` (CRITICAL): ``SAT(D ∧ P ∧ Q(r))``.  UNSAT means no
   output is acceptable for any valid input; a minimal conflicting subset of the
   postconditions (given ``P``) is reported.
3. ``TAUTOLOGICAL_POSTCONDITION`` (CRITICAL): ``SAT(D ∧ P ∧ ¬Q(r))``.  UNSAT
   means every return value satisfies the spec (always the case without
   postconditions).
4. ``REDUNDANT_CLAUSE`` (WARNING), for clause lists longer than one:
   precondition ``i`` is redundant iff ``UNSAT(D ∧ ⋀_{k≠i} Pₖ ∧ ¬Pᵢ)``,
   postcondition ``j`` iff ``UNSAT(D ∧ P ∧ ⋀_{k≠j} Qₖ ∧ ¬Qⱼ)``.  Redundant clauses
   that are equivalent to each other are reported as interchangeable, and a
   redundant clause that keeps a later clause from raising (``b != 0`` before
   ``a // b > 0``: holding the latter implies the former, but the former is
   evaluated first) is reported as a guard.
5. ``UNDERSPECIFIED_OUTPUT`` (WARNING), unless the spec is ``nondeterministic``:
   ``SAT(D ∧ P ∧ Q(r₁) ∧ Q(r₂) ∧ r₁ ≠ r₂)`` gives an input with two allowed outputs.
6. ``PARTIAL_CLAUSE`` (WARNING, Python clauses only, ADR 0002): precondition
   ``i`` with ``SAT(D ∧ ⋀_{k<i} Pₖ ∧ ¬defined(Pᵢ))``, postcondition ``j`` with
   ``SAT(D ∧ P ∧ ⋀_{k<j} Qₖ ∧ ¬defined(Qⱼ))``: the clause raises in Python on
   inputs (and outputs) its predecessors accept.

Every satisfiability question goes through :func:`custodes.engines.search.search`
(ADR 0007): the unbounded query first, then, if Z3 answers ``unknown``, the exact
bounded-quantifier retry.  A SAT model of the retry is a genuine witness; UNSAT
only ever comes from the unbounded query.  An ``unknown`` outcome of any check
becomes a ``SOLVER_UNKNOWN`` WARNING and is never treated as a pass; the
remaining checks still run.  Every check that runs is recorded as a
:class:`~custodes.reporting.models.CheckOutcome`.  Auxiliary queries that only
refine a finding (deletion-based conflict minimisation, whether ``domain_bounds``
take part in a conflict, equivalence and guard roles of redundant clauses) also
go through ``search`` but are not recorded as checks; their outcome is
summarised in the finding's details, and an ``unknown`` there only withholds
the refinement (e.g. ``minimal: false``).  Clauses whose definedness is
literally ``True`` (and all SMT-LIB clauses) cannot raise, so check 6 runs no
query for them.

Witnesses are read with :func:`custodes.solver.model_values` and, when
``config.replay_witnesses`` is set and every clause involved is a Python
clause, replayed through the concrete evaluator (:mod:`custodes.ir.evaluator`).
A witness that does not replay (e.g. because ``float`` is analysed as exact
real arithmetic, ADR 0004) keeps its finding and adds a
``WITNESS_REPLAY_MISMATCH`` WARNING explaining the difference.  A concrete
evaluation that stops at a resource limit (``EvaluationLimitError``) leaves the
replay undecided; it is never counted as agreement or disagreement.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass

import z3
from pydantic import JsonValue

from custodes.config import AuditConfig
from custodes.engines._common import FLOAT_ABSTRACTION_NOTE as _FLOAT_ABSTRACTION_NOTE
from custodes.engines._common import clause_word as _clause_word
from custodes.engines._common import format_values as _format_values
from custodes.engines._common import quote as _quote
from custodes.engines._common import to_location as _to_location
from custodes.engines.search import QueryBuilder, SearchOutcome, search
from custodes.errors import EvaluationError, EvaluationLimitError
from custodes.ir.evaluator import PyValue, evaluate, failing_clauses
from custodes.ir.parser import RESULT_NAME
from custodes.ir.schema import Clause, ClauseKind, ClauseLanguage, SpecIR
from custodes.ir.z3_encoder import SpecEncoding, encode_spec
from custodes.reporting.models import (
    CheckOutcome,
    Finding,
    FindingKind,
    Severity,
    SolverStatus,
    SourceLocation,
    VacuityReport,
    Witness,
    value_repr,
)
from custodes.solver import model_value, model_values

__all__ = [
    "CHECK_TAUTOLOGICAL_POSTCONDITION",
    "CHECK_UNDERSPECIFIED_OUTPUT",
    "CHECK_UNSATISFIABLE_SPEC",
    "CHECK_VACUOUS_PRECONDITION",
    "audit_vacuity",
    "partial_check_name",
    "redundancy_check_name",
]

CHECK_VACUOUS_PRECONDITION = "vacuous_precondition"
"""Name of check 1 in :attr:`VacuityReport.checks`."""
CHECK_UNSATISFIABLE_SPEC = "unsatisfiable_spec"
"""Name of check 2 in :attr:`VacuityReport.checks`."""
CHECK_TAUTOLOGICAL_POSTCONDITION = "tautological_postcondition"
"""Name of check 3 in :attr:`VacuityReport.checks`."""
CHECK_UNDERSPECIFIED_OUTPUT = "underspecified_output"
"""Name of check 5 in :attr:`VacuityReport.checks`."""

# Symbol names of the two results of check 5; `!` keeps them apart from parameter names.
_R1 = f"{RESULT_NAME}!1"
_R2 = f"{RESULT_NAME}!2"


def redundancy_check_name(kind: ClauseKind, index: int) -> str:
    """Name of the redundancy check of one clause, e.g. ``"redundant_precondition[1]"``.

    ``index`` is the clause's position in ``SpecIR.preconditions`` (for
    ``REQUIRES``) or ``SpecIR.postconditions`` (otherwise).
    """
    return f"redundant_{_list_name(kind)}[{index}]"


def partial_check_name(kind: ClauseKind, index: int) -> str:
    """Name of the partiality check of one clause, e.g. ``"partial_postcondition[0]"``."""
    return f"partial_{_list_name(kind)}[{index}]"


def audit_vacuity(spec: SpecIR, config: AuditConfig) -> VacuityReport:
    """Run Engine 1 on ``spec`` (see the module docstring for the exact queries).

    Args:
        spec: The spec to audit.
        config: Solver timeout and seed, ``quantifier_bound`` for the bounded
            retry, ``minimize_witnesses`` and ``replay_witnesses``.

    Returns:
        The checks that ran (in order, each with its solver status) and the
        findings.  ``halted_early`` is true iff the preconditions are vacuous.
        A spec with ``uses_real_abstraction`` also gets one ``FLOAT_ABSTRACTION``
        INFO finding, and one with ``uses_string_abstraction`` one
        ``STRING_ABSTRACTION`` INFO finding (in that order, before the others).

    Raises:
        SpecParseError: for an SMT-LIB2 clause Z3 cannot parse or invalid
            ``domain_bounds`` (adapters reject both when loading).
        UnsupportedExpressionError: for an expression the encoder cannot represent.

    Example:
        >>> from custodes.ir.parser import build_spec
        >>> from custodes.ir.schema import INT, Param
        >>> spec = build_spec("pick", [Param(name="x", type=INT)], INT,
        ...                   requires=["x > 0", "x < 0"], ensures=["result == x"])
        >>> report = audit_vacuity(spec, AuditConfig())
        >>> report.halted_early, [f.kind.value for f in report.findings]
        (True, ['VACUOUS_PRECONDITION'])
    """
    return _VacuityAudit(spec, config).run()


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _true() -> z3.BoolRef:
    return z3.BoolVal(True)


def _all(parts: Iterable[z3.BoolRef]) -> z3.BoolRef:
    """``And(parts)`` without literal ``True`` conjuncts (``True`` when empty)."""
    kept = [p for p in parts if not z3.is_true(p)]
    if not kept:
        return _true()
    return kept[0] if len(kept) == 1 else z3.And(*kept)


def _exact(enc: SpecEncoding, pre: Iterable[int], post: Iterable[int]) -> z3.BoolRef:
    """Exactness of the given pre/postcondition encodings (over ``enc.result``).

    The bounded-mode counterpart of :meth:`SpecEncoding.side_condition` for a
    query that uses only some clauses: a model of the bounded query plus the
    exactness of every encoding it mentions is a model of the unbounded query.
    """
    return _all([*(enc.pre[i].exact for i in pre), *(enc.post[j].exact for j in post)])


def _bind(
    make: Callable[[SpecEncoding, Sequence[int]], _Query], subset: Sequence[int]
) -> Callable[[SpecEncoding], _Query]:
    """``make`` with its clause subset fixed (one query of a minimisation)."""
    fixed = list(subset)

    def bound(enc: SpecEncoding) -> _Query:
        return make(enc, fixed)

    return bound


def _list_name(kind: ClauseKind) -> str:
    return "precondition" if kind is ClauseKind.REQUIRES else "postcondition"


def _quote_all(clauses: Sequence[Clause]) -> str:
    quoted = [_quote(c) for c in clauses]
    if len(quoted) <= 2:
        return " and ".join(quoted)
    return ", ".join(quoted[:-1]) + f" and {quoted[-1]}"


def _anchor(clauses: Sequence[Clause]) -> Clause | None:
    """The clause a multi-clause finding points at: the first one with a location."""
    located = [c for c in clauses if c.location is not None]
    if located:
        return located[0]
    return clauses[0] if clauses else None


@dataclass(frozen=True)
class _Query:
    """One query over one encoding: constraints, their exactness, symbols to minimise."""

    constraints: list[z3.BoolRef]
    exact: z3.BoolRef
    symbols: list[z3.ExprRef]


@dataclass(frozen=True)
class _Replay:
    """Outcome of replaying a witness through the concrete evaluator.

    ``replayed`` is true iff the replay ran to a verdict (``matches``).  ``note``
    explains a mismatch, an undecided replay, or (for partial clauses) the
    Python error the clause raises.
    """

    replayed: bool
    matches: bool | None
    note: str | None


_NOT_REPLAYED = _Replay(False, None, None)


@dataclass(frozen=True)
class _Example:
    """Witness values read from a model, or why they could not be read.

    ``env`` holds the same values (inputs, then outputs) typed for the evaluator.
    """

    inputs: dict[str, JsonValue]
    outputs: dict[str, JsonValue]
    env: dict[str, PyValue]
    error: str | None
    inputs_read: bool = False
    """With ``error``: the inputs were read and only the outputs could not be."""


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


# ---------------------------------------------------------------------------
# The audit
# ---------------------------------------------------------------------------


class _VacuityAudit:
    """State of one :func:`audit_vacuity` run: cached encodings, checks, findings."""

    def __init__(self, spec: SpecIR, config: AuditConfig) -> None:
        self._spec = spec
        self._config = config
        self._encodings: dict[int | None, SpecEncoding] = {}
        # Encoding up front surfaces encoder errors before any query runs.
        self._base = self._encoding(None)
        self._pre = spec.preconditions
        self._post = spec.postconditions
        self._checks: list[CheckOutcome] = []
        self._findings: list[Finding] = []
        self._post_unsatisfiable = False

    # -- infrastructure ------------------------------------------------------

    def _encoding(self, bound: int | None) -> SpecEncoding:
        enc = self._encodings.get(bound)
        if enc is None:
            enc = encode_spec(self._spec, quantifier_bound=bound)
            self._encodings[bound] = enc
        return enc

    def _builder(self, make: Callable[[SpecEncoding], _Query]) -> QueryBuilder:
        """A :data:`QueryBuilder` that appends the exactness of the encodings used."""

        def build(bound: int | None) -> tuple[list[z3.BoolRef], list[z3.ExprRef]]:
            query = make(self._encoding(bound))
            return [*query.constraints, query.exact], query.symbols

        return build

    def _search(self, make: Callable[[SpecEncoding], _Query], *, minimize: bool) -> SearchOutcome:
        return search(self._builder(make), self._config, minimize=minimize)

    def _check(
        self,
        name: str,
        description: str,
        make: Callable[[SpecEncoding], _Query],
        *,
        clause: Clause | None = None,
        minimize: bool = False,
    ) -> SearchOutcome:
        """Run one named check, record it, and report an ``unknown`` outcome."""
        outcome = self._search(make, minimize=minimize)
        self._checks.append(
            CheckOutcome(
                name=name,
                status=outcome.status,
                elapsed_ms=outcome.elapsed_ms,
                clause=clause.source if clause is not None else None,
            )
        )
        if outcome.status is SolverStatus.UNKNOWN:
            self._report_unknown(name, description, outcome, clause)
        return outcome

    def _location(self, clause: Clause | None = None) -> SourceLocation | None:
        if clause is not None and clause.location is not None:
            return _to_location(clause.location)
        return _to_location(self._spec.location)

    def _add(
        self,
        kind: FindingKind,
        severity: Severity,
        message: str,
        *,
        clause: Clause | None = None,
        clause_text: str | None = None,
        witness: Witness | None = None,
        status: SolverStatus | None = None,
        details: dict[str, JsonValue] | None = None,
    ) -> None:
        self._findings.append(
            Finding(
                kind=kind,
                severity=severity,
                function=self._spec.name,
                message=message,
                clause=clause_text
                if clause_text is not None
                else (clause.source if clause is not None else None),
                location=self._location(clause),
                witness=witness,
                solver_status=status,
                details=details or {},
            )
        )

    def _report_unknown(
        self, name: str, description: str, outcome: SearchOutcome, clause: Clause | None
    ) -> None:
        reason = outcome.reason_unknown or "unknown"
        subject = f" for {_clause_word(clause)} {_quote(clause)}" if clause is not None else ""
        details: dict[str, JsonValue] = {
            "check": name,
            "reason_unknown": reason,
            "bounded_retry": outcome.bounded,
        }
        if outcome.bounded:
            details["quantifier_bound"] = self._config.quantifier_bound
        self._add(
            FindingKind.SOLVER_UNKNOWN,
            Severity.WARNING,
            f"Z3 could not decide {description} (check `{name}`){subject}: it answered "
            f"unknown ({reason}). This is not treated as a pass; raise timeout_ms or "
            "quantifier_bound, or simplify the clause.",
            clause=clause,
            status=SolverStatus.UNKNOWN,
            details=details,
        )

    def _bounded_details(self, outcome: SearchOutcome) -> dict[str, JsonValue]:
        if not outcome.bounded:
            return {}
        bound = self._config.quantifier_bound
        return {
            "bounded_witness": True,
            "quantifier_bound": bound,
            "witness_search": (
                "Z3 answered unknown for the quantified query; this witness was found by the "
                f"exact bounded retry, with every quantifier range spanning at most {bound} "
                "indices (ADR 0007), so it is a genuine witness"
            ),
        }

    def _example(self, outcome: SearchOutcome, results: Mapping[str, z3.ExprRef]) -> _Example:
        """Read the inputs and the named results from the outcome's model."""
        if outcome.model is None:  # pragma: no cover - SAT outcomes always carry a model
            return _Example({}, {}, {}, "the solver returned no model")
        try:
            inputs = model_values(outcome.model, self._base.inputs, config=self._config)
        except ValueError as exc:
            return _Example({}, {}, {}, str(exc))
        try:
            # Read separately: the input is still reported when an output cannot be read.
            outputs = model_values(outcome.model, results, config=self._config)
            env = _as_env({**inputs, **outputs})
        except ValueError as exc:
            return _Example(inputs, {}, {}, str(exc), inputs_read=True)
        return _Example(inputs, outputs, env, None)

    @staticmethod
    def _unread_witness(example: _Example) -> Witness | None:
        """The input of an example whose outputs could not be read (``None`` without one)."""
        if not example.inputs_read:
            return None
        return Witness(
            inputs=example.inputs,
            note=f"the outputs could not be read from the model: {example.error}",
        )

    # -- concrete replay -----------------------------------------------------

    def _replayable(self, clauses: Iterable[Clause]) -> bool:
        return self._config.replay_witnesses and all(
            c.language is ClauseLanguage.PYTHON and c.expr is not None for c in clauses
        )

    def _domain_problems(self, inputs: Mapping[str, PyValue]) -> list[str]:
        problems = []
        for name, (lo, hi) in self._spec.meta.domain_bounds.items():
            value = inputs.get(name)
            if not isinstance(value, int) or not lo <= value <= hi:
                problems.append(f"{name}={value_repr(value)} is outside domain_bounds [{lo}, {hi}]")
        return problems

    @staticmethod
    def _failing(clauses: Sequence[Clause], env: Mapping[str, PyValue], what: str) -> list[str]:
        return [
            f"{_clause_word(c)} {_quote(c)} does not hold{what}"
            for c in failing_clauses(clauses, env)
        ]

    def _replay_two_outputs(self, example: _Example) -> _Replay:
        """Do ``r1`` and ``r2`` both satisfy the spec, and differ, in Python?"""
        if not self._replayable([*self._pre, *self._post]):
            return _NOT_REPLAYED
        inputs = {p.name: example.env[p.name] for p in self._spec.params}
        first, second = example.env["r1"], example.env["r2"]
        problems = self._domain_problems(inputs)
        try:
            problems += self._failing(self._pre, inputs, "")
            for label, value in (("r1", first), ("r2", second)):
                env = {**inputs, RESULT_NAME: value}
                problems += self._failing(self._post, env, f" for {label}={value_repr(value)}")
        except EvaluationLimitError as exc:
            return _Replay(False, None, f"concrete replay stopped at a resource limit: {exc}")
        if first == second:
            problems.append(f"r1 and r2 are equal as Python values ({value_repr(first)})")
        if problems:
            return _Replay(True, False, "; ".join(problems))
        return _Replay(True, True, None)

    def _replay_partial(
        self, clause: Clause, guards: Sequence[Clause], example: _Example
    ) -> _Replay:
        """Do the guards hold and does ``clause`` raise in Python on the witness?"""
        if not self._replayable([*guards, clause]) or clause.expr is None:
            return _NOT_REPLAYED
        env = example.env
        problems = self._domain_problems(env)
        try:
            problems += self._failing(guards, env, "")
            value = evaluate(clause.expr, env)
        except EvaluationLimitError as exc:
            return _Replay(False, None, f"concrete replay stopped at a resource limit: {exc}")
        except EvaluationError as exc:
            if problems:
                return _Replay(True, False, "; ".join(problems))
            return _Replay(True, True, str(exc))
        problems.append(f"the clause evaluates without error (to {value_repr(value)})")
        return _Replay(True, False, "; ".join(problems))

    def _witness(self, example: _Example, replay: _Replay) -> Witness:
        return Witness(
            inputs=example.inputs,
            outputs=example.outputs,
            note=replay.note,
            replayed=replay.replayed,
            replay_matches=replay.matches,
        )

    def _report_mismatch(
        self,
        check: str,
        clause: Clause | None,
        replay: _Replay,
        outcome: SearchOutcome,
        results: Mapping[str, z3.ExprRef],
    ) -> None:
        """Add ``WITNESS_REPLAY_MISMATCH`` if the replay disagreed with the model.

        The details carry the exact model values (Z3 syntax), which may differ
        from the Python values of the witness (e.g. reals rounded to floats).
        """
        if not (replay.replayed and replay.matches is False) or outcome.model is None:
            return
        exact: dict[str, JsonValue] = {}
        for name, symbol in {**self._base.inputs, **results}.items():
            try:
                value = model_value(outcome.model, symbol, config=self._config)
            except ValueError as exc:
                exact[name] = f"<unavailable: {exc}>"
                continue
            # Z3 prints algebraic numbers as rounded decimals; root-obj is exact.
            exact[name] = value.sexpr() if z3.is_algebraic_value(value) else str(value)
        abstraction = (
            " This spec involves `float`, which Z3 analyses as exact real arithmetic "
            "(ADR 0004); Python's rounding can disagree with the real-number witness."
            if self._spec.uses_real_abstraction
            else ""
        )
        self._add(
            FindingKind.WITNESS_REPLAY_MISMATCH,
            Severity.WARNING,
            f"The witness of the `{check}` check does not replay concretely in Python: "
            f"{replay.note}.{abstraction}",
            clause=clause,
            details={"check": check, "replay": replay.note, "exact_model_values": exact},
        )

    # -- the run -------------------------------------------------------------

    def run(self) -> VacuityReport:
        """Run the six checks in order (stopping after a vacuous precondition)."""
        if self._spec.uses_real_abstraction:
            self._add(
                FindingKind.FLOAT_ABSTRACTION,
                Severity.INFO,
                f"{_FLOAT_ABSTRACTION_NOTE} Verdicts and witnesses about float values hold "
                "for this real-number abstraction.",
                details={"abstraction": "float -> Real"},
            )
        if self._spec.uses_string_abstraction:
            self._add(
                FindingKind.STRING_ABSTRACTION,
                Severity.INFO,
                "`str` values are analysed as Z3 strings, whose characters end at U+2FFFF; "
                "Python strings may also hold characters up to U+10FFFF (ADR 0008). Verdicts "
                "and witnesses about str values hold for strings without such characters.",
                details={"abstraction": "str -> Z3 String (characters <= U+2FFFF)"},
            )
        halted = self._vacuous_precondition()
        if not halted:
            self._unsatisfiable_spec()
            self._tautological_postcondition()
            self._redundant(ClauseKind.REQUIRES)
            self._redundant(ClauseKind.ENSURES)
            if not self._spec.meta.nondeterministic:
                self._underspecified_output()
            self._partial_preconditions()
            self._partial_postconditions()
        return VacuityReport(
            function=self._spec.name,
            checks=list(self._checks),
            findings=list(self._findings),
            halted_early=halted,
        )

    # -- 1. vacuous precondition -----------------------------------------

    def _inputs(self, enc: SpecEncoding) -> list[z3.ExprRef]:
        return list(enc.inputs.values())

    def _pre_subset(self, enc: SpecEncoding, kept: Sequence[int], *, domain: bool) -> _Query:
        """``[D ∧] ⋀_{i ∈ kept} holds(preᵢ)``."""
        parts = [enc.pre_holds(i) for i in kept]
        return _Query([enc.domain, *parts] if domain else parts, _exact(enc, kept, ()), [])

    def _vacuous_precondition(self) -> bool:
        """Check 1; returns True (halt) iff ``D ∧ P`` is UNSAT."""
        n = len(self._pre)
        outcome = self._check(
            CHECK_VACUOUS_PRECONDITION,
            "whether any input satisfies the preconditions",
            lambda enc: _Query(
                [enc.domain, enc.precondition()], _exact(enc, range(n), ()), self._inputs(enc)
            ),
        )
        if outcome.status is not SolverStatus.UNSAT:
            return False
        kept, minimal = self._minimise(
            range(n), lambda enc, subset: self._pre_subset(enc, subset, domain=True)
        )
        conflicting = [self._pre[i] for i in kept]
        bounds = self._spec.meta.domain_bounds
        involved = self._domain_involved(kept) if bounds else False
        bounds_text = ", ".join(f"{k} in [{lo}, {hi}]" for k, (lo, hi) in bounds.items())
        if not conflicting:
            cause = f"domain_bounds ({bounds_text}) admit no input"
        elif involved is True:
            cause = f"{_quote_all(conflicting)} cannot hold within domain_bounds ({bounds_text})"
        elif involved is None:
            cause = (
                f"{_quote_all(conflicting)} cannot hold within domain_bounds ({bounds_text}); "
                "Z3 could not decide whether the conflict needs the domain bounds"
            )
        elif len(conflicting) == 1:
            cause = f"{_quote(conflicting[0])} is unsatisfiable on its own"
        else:
            cause = f"{_quote_all(conflicting)} contradict each other"
        details: dict[str, JsonValue] = {
            "conflicting_clauses": [c.source for c in conflicting],
            "conflicting_indices": list(kept),
            "conflicting_lines": [c.location.line if c.location else None for c in conflicting],
            "minimal": minimal,
            "domain_bounds_involved": involved,
        }
        if bounds:
            details["domain_bounds"] = {k: [lo, hi] for k, (lo, hi) in bounds.items()}
        unsure = "" if minimal else " (Z3 could not decide whether a smaller subset conflicts)"
        self._add(
            FindingKind.VACUOUS_PRECONDITION,
            Severity.CRITICAL,
            f"No input satisfies the preconditions: {cause}{unsure}. Every implementation "
            "satisfies this spec vacuously; the remaining checks were skipped.",
            clause=_anchor(conflicting),
            clause_text="; ".join(c.source for c in conflicting) or None,
            status=SolverStatus.UNSAT,
            details=details,
        )
        return True

    def _domain_involved(self, kept: Sequence[int]) -> bool | None:
        """Is the conflict among ``kept`` due to ``domain_bounds`` (SAT without them)?"""
        outcome = self._search(
            lambda enc: self._pre_subset(enc, kept, domain=False), minimize=False
        )
        if outcome.status is SolverStatus.SAT:
            return True
        if outcome.status is SolverStatus.UNSAT:
            return False
        return None

    def _minimise(
        self, indices: Iterable[int], make: Callable[[SpecEncoding, Sequence[int]], _Query]
    ) -> tuple[list[int], bool]:
        """Deletion-based minimal unsatisfiable subset of ``indices``.

        A clause is dropped when the query without it is still UNSAT.  The result
        is a minimal conflicting subset when every kept clause's deletion was SAT
        (``minimal`` True); an ``unknown`` deletion keeps the clause and makes
        ``minimal`` False (the subset still conflicts).
        """
        kept = list(indices)
        minimal = True
        for index in list(kept):
            trial = [k for k in kept if k != index]
            outcome = self._search(_bind(make, trial), minimize=False)
            if outcome.status is SolverStatus.UNSAT:
                kept = trial
            elif outcome.status is SolverStatus.UNKNOWN:
                minimal = False
        return kept, minimal

    # -- 2. unsatisfiable spec -------------------------------------------

    def _post_subset(self, enc: SpecEncoding, kept: Sequence[int]) -> _Query:
        """``D ∧ P ∧ ⋀_{j ∈ kept} holds(postⱼ)`` over ``result``."""
        return _Query(
            [enc.domain, enc.precondition(), *(enc.post_holds(j) for j in kept)],
            _exact(enc, range(len(enc.pre)), kept),
            [],
        )

    def _unsatisfiable_spec(self) -> None:
        outcome = self._check(
            CHECK_UNSATISFIABLE_SPEC,
            "whether some valid input has a return value that satisfies the postconditions",
            lambda enc: _Query(
                [enc.domain, enc.precondition(), enc.postcondition()],
                enc.side_condition(),
                [*self._inputs(enc), enc.result],
            ),
        )
        if outcome.status is not SolverStatus.UNSAT:
            return
        self._post_unsatisfiable = True
        kept, minimal = self._minimise(range(len(self._post)), self._post_subset)
        conflicting = [self._post[j] for j in kept]
        if not conflicting:
            cause = "the preconditions themselves admit no input"
        elif len(conflicting) == 1:
            cause = f"{_quote(conflicting[0])} cannot hold for any valid input"
        else:
            cause = f"{_quote_all(conflicting)} contradict each other for every valid input"
        unsure = "" if minimal else " (Z3 could not decide whether a smaller subset conflicts)"
        self._add(
            FindingKind.UNSATISFIABLE_SPEC,
            Severity.CRITICAL,
            f"No return value satisfies the postconditions for any valid input: {cause}"
            f"{unsure}. No implementation can meet this spec.",
            clause=_anchor(conflicting),
            clause_text="; ".join(c.source for c in conflicting) or None,
            status=SolverStatus.UNSAT,
            details={
                "conflicting_clauses": [c.source for c in conflicting],
                "conflicting_indices": list(kept),
                "conflicting_lines": [c.location.line if c.location else None for c in conflicting],
                "minimal": minimal,
            },
        )

    # -- 3. tautological postcondition -----------------------------------

    def _tautological_postcondition(self) -> None:
        outcome = self._check(
            CHECK_TAUTOLOGICAL_POSTCONDITION,
            "whether some return value violates the postconditions",
            lambda enc: _Query(
                [enc.domain, enc.precondition(), z3.Not(enc.postcondition())],
                enc.side_condition(),
                [*self._inputs(enc), enc.result],
            ),
        )
        if outcome.status is not SolverStatus.UNSAT:
            return
        if not self._post:
            message = (
                "The spec has no postconditions, so Q is True: any return value satisfies the "
                "spec and it checks nothing about the result."
            )
        else:
            sources = [
                name
                for name, present in (
                    ("the preconditions", bool(self._pre)),
                    ("domain_bounds", bool(self._spec.meta.domain_bounds)),
                )
                if present
            ]
            single = len(self._post) == 1
            pronoun, holds = ("it", "holds") if single else ("they", "hold")
            reason = (
                f"{pronoun} follow{'s' if single else ''} from {' and '.join(sources)} alone"
                if sources
                else f"{pronoun} {holds} for every input and output"
            )
            subject = "the postcondition" if single else "the postconditions"
            message = (
                f"Any return value satisfies the spec: for every valid input {subject} "
                f"{_quote_all(self._post)} {holds} whatever the function returns ({reason}), "
                "so the spec checks nothing about the result."
            )
        self._add(
            FindingKind.TAUTOLOGICAL_POSTCONDITION,
            Severity.CRITICAL,
            message,
            clause=_anchor(self._post),
            clause_text="; ".join(c.source for c in self._post) or None,
            status=SolverStatus.UNSAT,
            details={"postconditions": [c.source for c in self._post]},
        )

    # -- 4. redundant clauses --------------------------------------------

    def _redundancy_query(self, kind: ClauseKind, index: int) -> Callable[[SpecEncoding], _Query]:
        """``D ∧ ⋀_{k≠i} Pₖ ∧ ¬Pᵢ`` or ``D ∧ P ∧ ⋀_{k≠j} Qₖ ∧ ¬Qⱼ``: UNSAT iff redundant."""

        def make(enc: SpecEncoding) -> _Query:
            if kind is ClauseKind.REQUIRES:
                others = [enc.pre_holds(k) for k in range(len(enc.pre)) if k != index]
                return _Query(
                    [enc.domain, *others, z3.Not(enc.pre_holds(index))],
                    _exact(enc, range(len(enc.pre)), ()),
                    self._inputs(enc),
                )
            others = [enc.post_holds(k) for k in range(len(enc.post)) if k != index]
            return _Query(
                [enc.domain, enc.precondition(), *others, z3.Not(enc.post_holds(index))],
                enc.side_condition(),
                [*self._inputs(enc), enc.result],
            )

        return make

    def _equivalence_query(
        self, kind: ClauseKind, a: int, b: int
    ) -> Callable[[SpecEncoding], _Query]:
        """``context ∧ (holds(a) ≠ holds(b))``: UNSAT iff the clauses are equivalent there."""

        def make(enc: SpecEncoding) -> _Query:
            if kind is ClauseKind.REQUIRES:
                return _Query(
                    [enc.domain, z3.Xor(enc.pre_holds(a), enc.pre_holds(b))],
                    _exact(enc, (a, b), ()),
                    [],
                )
            return _Query(
                [enc.domain, enc.precondition(), z3.Xor(enc.post_holds(a), enc.post_holds(b))],
                _exact(enc, range(len(enc.pre)), (a, b)),
                [],
            )

        return make

    def _redundant(self, kind: ClauseKind) -> None:
        clauses = self._pre if kind is ClauseKind.REQUIRES else self._post
        if len(clauses) <= 1:
            return
        redundant: list[int] = []
        for index, clause in enumerate(clauses):
            outcome = self._check(
                redundancy_check_name(kind, index),
                "whether the clause is implied by the others",
                self._redundancy_query(kind, index),
                clause=clause,
            )
            if outcome.status is SolverStatus.UNSAT:
                redundant.append(index)
        equivalent: dict[int, list[int]] = {i: [] for i in redundant}
        undecided: dict[int, list[int]] = {i: [] for i in redundant}
        for pos, a in enumerate(redundant):
            for b in redundant[pos + 1 :]:
                outcome = self._search(self._equivalence_query(kind, a, b), minimize=False)
                if outcome.status is SolverStatus.UNSAT:
                    equivalent[a].append(b)
                    equivalent[b].append(a)
                elif outcome.status is SolverStatus.UNKNOWN:
                    undecided[a].append(b)
                    undecided[b].append(a)
        for index in redundant:
            guarded, guard_undecided = self._guarded_by(kind, index)
            self._report_redundant(
                kind,
                index,
                equivalent=equivalent[index],
                undecided=undecided[index],
                guarded=guarded,
                guard_undecided=guard_undecided,
            )

    def _guarded_by(self, kind: ClauseKind, index: int) -> tuple[list[int], list[int]]:
        """Later clauses that clause ``index`` keeps from raising in Python.

        Clauses are evaluated in order (ADR 0002), so a logically redundant
        clause such as ``b != 0`` before ``a // b > 0`` can still be needed as a
        guard.  Clause ``k > index`` is guarded iff its partiality query (check 6)
        is SAT without clause ``index`` among the preceding clauses and UNSAT
        with it.  Returns ``(guarded, undecided)``; ``undecided`` lists clauses
        for which an ``unknown`` answer left the question open.
        """
        if kind is ClauseKind.REQUIRES:
            clauses, encoded, query = self._pre, self._base.pre, self._partial_pre_query
        else:
            clauses, encoded, query = self._post, self._base.post, self._partial_post_query
        guarded: list[int] = []
        undecided: list[int] = []
        for later in range(index + 1, len(clauses)):
            if self._is_total(clauses[later], encoded[later].defined):
                continue
            without = self._search(query(later, skip=index), minimize=False).status
            if without is SolverStatus.UNSAT:
                continue
            with_it = self._search(query(later), minimize=False).status
            if with_it is SolverStatus.SAT:
                continue
            if without is SolverStatus.SAT and with_it is SolverStatus.UNSAT:
                guarded.append(later)
            else:
                undecided.append(later)
        return guarded, undecided

    def _report_redundant(
        self,
        kind: ClauseKind,
        index: int,
        *,
        equivalent: list[int],
        undecided: list[int],
        guarded: list[int],
        guard_undecided: list[int],
    ) -> None:
        clauses = self._pre if kind is ClauseKind.REQUIRES else self._post
        clause = clauses[index]
        word = _clause_word(clause)
        if kind is ClauseKind.REQUIRES:
            scope = " within domain_bounds" if self._spec.meta.domain_bounds else ""
            message = (
                f"The {word} {_quote(clause)} is redundant: it is implied by the other "
                f"preconditions{scope}, so removing it does not change which inputs are valid."
            )
            context = "within domain_bounds" if self._spec.meta.domain_bounds else "on every input"
        else:
            message = (
                f"The {word} {_quote(clause)} is redundant: given the preconditions it is "
                "implied by the other postconditions, so removing it does not change which "
                "return values are allowed."
            )
            if self._post_unsatisfiable:
                message += (
                    " This holds vacuously: the postconditions cannot all hold (see "
                    "UNSATISFIABLE_SPEC), so every postcondition follows from the others "
                    "whenever they conflict without it."
                )
            context = "given the preconditions"
        details: dict[str, JsonValue] = {
            "clause_kind": clause.kind.value,
            "clause_index": index,
            "interchangeable_with": [clauses[k].source for k in equivalent],
        }
        if kind is not ClauseKind.REQUIRES and self._post_unsatisfiable:
            details["vacuous"] = True
        if equivalent:
            others = _quote_all([clauses[k] for k in equivalent])
            message += (
                f" It is equivalent to {others} {context}: these clauses are interchangeable "
                "duplicates. Removing any one of them loses nothing, but removing one may make "
                "the others necessary."
            )
        if undecided:
            details["equivalence_undecided_with"] = [clauses[k].source for k in undecided]
        details["guards"] = [clauses[k].source for k in guarded]
        if guarded:
            accepted = "inputs" if kind is ClauseKind.REQUIRES else "return values"
            message += (
                f" However, it guards {_quote_all([clauses[k] for k in guarded])}: clauses are "
                "evaluated in order (ADR 0002), and without it that clause can raise in Python "
                f"on {accepted} the preceding clauses accept. Keep it as a guard, or move the "
                "condition into that clause with implies(...)."
            )
        if guard_undecided:
            details["guard_undecided"] = [clauses[k].source for k in guard_undecided]
        self._add(
            FindingKind.REDUNDANT_CLAUSE,
            Severity.WARNING,
            message,
            clause=clause,
            status=SolverStatus.UNSAT,
            details=details,
        )

    # -- 5. under-specified output ---------------------------------------

    def _underspecified_output(self) -> None:
        def make(enc: SpecEncoding) -> _Query:
            r1 = enc.fresh_result(_R1)
            r2 = enc.fresh_result(_R2)
            return _Query(
                [
                    enc.domain,
                    enc.precondition(),
                    enc.postcondition(r1),
                    enc.postcondition(r2),
                    r1 != r2,
                    enc.side_condition(r1),
                ],
                enc.side_condition(r2),
                [*self._inputs(enc), r1, r2],
            )

        outcome = self._check(
            CHECK_UNDERSPECIFIED_OUTPUT,
            "whether some valid input allows two different return values",
            make,
            minimize=True,
        )
        if outcome.status is not SolverStatus.SAT:
            return
        results = {"r1": self._base.fresh_result(_R1), "r2": self._base.fresh_result(_R2)}
        example = self._example(outcome, results)
        details = self._bounded_details(outcome)
        if example.error is not None:
            details["witness_error"] = example.error
            self._add(
                FindingKind.UNDERSPECIFIED_OUTPUT,
                Severity.WARNING,
                "The postconditions allow more than one return value for some valid input "
                f"(the witness values could not be read: {example.error}). If one exact "
                "result is intended, strengthen the postconditions; if several are, mark the "
                "function @spec_meta(nondeterministic=True).",
                witness=self._unread_witness(example),
                status=SolverStatus.SAT,
                details=details,
            )
            return
        first, second = example.outputs["r1"], example.outputs["r2"]
        replay = self._replay_two_outputs(example)
        caveat = (
            " (over Z3's model; the witness does not replay in Python, see WITNESS_REPLAY_MISMATCH)"
            if replay.replayed and replay.matches is False
            else ""
        )
        self._add(
            FindingKind.UNDERSPECIFIED_OUTPUT,
            Severity.WARNING,
            f"The postconditions allow more than one return value: for "
            f"{_format_values(example.inputs)} both result={value_repr(first)} and result={value_repr(second)} "
            f"satisfy every postcondition{caveat}. If one exact result is intended, strengthen "
            "the postconditions; if several are, mark the function "
            "@spec_meta(nondeterministic=True).",
            witness=self._witness(example, replay),
            status=SolverStatus.SAT,
            details=details,
        )
        self._report_mismatch(CHECK_UNDERSPECIFIED_OUTPUT, None, replay, outcome, results)

    # -- 6. partial clauses ----------------------------------------------

    def _is_total(self, clause: Clause, encoded_defined: z3.BoolRef) -> bool:
        """SMT-LIB clauses are total; a Python clause is total if its definedness is ``True``."""
        return clause.language is not ClauseLanguage.PYTHON or z3.is_true(encoded_defined)

    def _partial_pre_query(
        self, index: int, *, skip: int | None = None
    ) -> Callable[[SpecEncoding], _Query]:
        """``D ∧ ⋀_{k<i, k≠skip} holds(Pₖ) ∧ ¬defined(Pᵢ)``."""
        guards = [k for k in range(index) if k != skip]

        def make(enc: SpecEncoding) -> _Query:
            return _Query(
                [enc.domain, *(enc.pre_holds(k) for k in guards), z3.Not(enc.pre[index].defined)],
                _exact(enc, [*guards, index], ()),
                self._inputs(enc),
            )

        return make

    def _partial_post_query(
        self, index: int, *, skip: int | None = None
    ) -> Callable[[SpecEncoding], _Query]:
        """``D ∧ P ∧ ⋀_{k<j, k≠skip} holds(Qₖ) ∧ ¬defined(Qⱼ)`` over ``result``."""
        guards = [k for k in range(index) if k != skip]

        def make(enc: SpecEncoding) -> _Query:
            return _Query(
                [
                    enc.domain,
                    enc.precondition(),
                    *(enc.post_holds(k) for k in guards),
                    z3.Not(enc.post_defined(index)),
                ],
                _exact(enc, range(len(enc.pre)), [*guards, index]),
                [*self._inputs(enc), enc.result],
            )

        return make

    def _partial_preconditions(self) -> None:
        for index, clause in enumerate(self._pre):
            if self._is_total(clause, self._base.pre[index].defined):
                continue
            outcome = self._check(
                partial_check_name(ClauseKind.REQUIRES, index),
                "whether the clause can raise in Python",
                self._partial_pre_query(index),
                clause=clause,
                minimize=True,
            )
            if outcome.status is SolverStatus.SAT:
                self._report_partial(clause, index, outcome, self._pre[:index], {})

    def _partial_postconditions(self) -> None:
        for index, clause in enumerate(self._post):
            if self._is_total(clause, self._base.post[index].defined):
                continue
            outcome = self._check(
                partial_check_name(clause.kind, index),
                "whether the clause can raise in Python",
                self._partial_post_query(index),
                clause=clause,
                minimize=True,
            )
            if outcome.status is SolverStatus.SAT:
                guards = [*self._pre, *self._post[:index]]
                self._report_partial(
                    clause, index, outcome, guards, {RESULT_NAME: self._base.result}
                )

    def _report_partial(
        self,
        clause: Clause,
        index: int,
        outcome: SearchOutcome,
        guards: Sequence[Clause],
        results: Mapping[str, z3.ExprRef],
    ) -> None:
        word = _clause_word(clause)
        example = self._example(outcome, results)
        details = self._bounded_details(outcome)
        details.update({"clause_kind": clause.kind.value, "clause_index": index})
        if clause.kind is ClauseKind.REQUIRES:
            consequence = (
                "such inputs are treated as violating the clause (an evaluation error is a "
                "violation, ADR 0002), i.e. they are invalid inputs"
            )
            reached = "for inputs that pass the preceding preconditions"
        else:
            consequence = (
                "such outputs are treated as violating the clause (an evaluation error is a "
                "violation, ADR 0002), i.e. no implementation may return them for that input"
            )
            reached = "for a valid input and a result that pass the preceding postconditions"
        if example.error is not None:
            details["witness_error"] = example.error
            self._add(
                FindingKind.PARTIAL_CLAUSE,
                Severity.WARNING,
                f"The {word} {_quote(clause)} raises in Python {reached} (the witness values "
                f"could not be read: {example.error}); {consequence}. Guard it, e.g. with "
                "implies(...), if that is not intended.",
                clause=clause,
                witness=self._unread_witness(example),
                status=SolverStatus.SAT,
                details=details,
            )
            return
        replay = self._replay_partial(clause, guards, example)
        if replay.replayed and replay.matches:
            effect = f"it raises in Python ({replay.note})"
        elif replay.replayed:
            effect = (
                "it is undefined in Z3's model, but the witness does not replay in Python "
                "(see WITNESS_REPLAY_MISMATCH)"
            )
        else:
            effect = "it raises in Python"
        self._add(
            FindingKind.PARTIAL_CLAUSE,
            Severity.WARNING,
            f"The {word} {_quote(clause)} cannot be evaluated {reached}: for "
            f"{_format_values({**example.inputs, **example.outputs})} {effect}; "
            f"{consequence}. Guard it, e.g. with implies(...), if that is not intended.",
            clause=clause,
            witness=self._witness(example, replay),
            status=SolverStatus.SAT,
            details=details,
        )
        self._report_mismatch(
            partial_check_name(clause.kind, index), clause, replay, outcome, results
        )
