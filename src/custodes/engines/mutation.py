"""Engine 2: does the contract reject wrong implementations?

:func:`audit_mutations` generates single-point mutants of a function's
implementation (:mod:`custodes.engines.mutants`) and classifies each one by
how the contract ``(P, Q)`` treats it (SPECS.md §6 Engine 2, ARCHITECTURE.md
§4.6, ADR 0002).  With ``D`` the domain constraint, ``P(x) = ⋀ holds(preᵢ)``,
``Q(x, r) = ⋀ holds(postⱼ)``, ``F`` the original implementation and ``M`` a
mutant (``F.returns`` / ``M.returns``: the call returns normally with a value
of the declared type, ARCHITECTURE.md §3.4), the mutant is *behaviourally
distinct* on ``x`` when

    ``Distinct(x) = (F.returns ≠ M.returns) ∨ (F.returns ∧ M.returns ∧ F.value ≠ M.value)``.

**Symbolic mode** (``F`` and ``M`` both translate to Z3).  Two queries, each
through :func:`custodes.engines.search.search` (ADR 0007):

1. *Equivalence*: ``D ∧ P ∧ Distinct``.  ``UNSAT`` -- no valid input tells the
   two apart: ``EQUIVALENT`` (excluded from the kill score).
2. *Survival*: ``D ∧ P ∧ M.returns ∧ (¬F.returns ∨ F.value ≠ M.value) ∧
   r = M.value ∧ Q(x, r)``.  ``SAT`` -- a valid input on which the mutant returns
   a different value that the contract accepts: ``SURVIVED``, with the
   (minimised) witness ``x*`` and the outputs ``{"reference": F(x*), "mutant":
   M(x*)}`` (``"reference": "raises"`` where the original does not return
   normally, with ``Witness.not_returned == {"reference": "raises"}``).  ``UNSAT`` -- on every distinct valid input the mutant raises or
   returns a value that violates ``Q``: ``KILLED``.

In bounded mode the equivalence query conjoins the exactness of the
preconditions (the only clauses it uses, ADR 0010 §4) and the survival query
the encoding's ``side_condition(r)``; the translations have no quantifiers.
``UNSAT`` only ever comes from the unbounded query, so ``EQUIVALENT`` and
``KILLED`` are proofs, and a bounded ``SAT`` is a genuine survivor.  When a
query is ``unknown`` (or the mutant does not translate), that mutant is
classified dynamically instead; the reasons are listed in one
``SYMBOLIC_FALLBACK`` INFO finding.  With ``config.replay_witnesses`` every
survivor's witness is run concretely (original and mutant, all survivors in
the same sandbox batch as the dynamic mode): the replay *matches* when the
input satisfies ``D`` and ``P`` in Python, the original and the mutant behave
differently, and the mutant returns a value of the declared type on which
every postcondition holds under :mod:`custodes.ir.evaluator`.  A mismatch
(typically the ``float`` → Real abstraction, ADR 0004) adds a
``WITNESS_REPLAY_MISMATCH`` WARNING and keeps the symbolic verdict.  A replay on
which the original times out is undecided.

``EQUIVALENT`` and ``KILLED`` verdicts that rest on the ``float`` → Real
abstraction (the spec or a translation involves ``float``) are cross-checked in
Python: those mutants also run on the sampled inputs (same batch).  Python is
the reference semantics, so a mutant that is concretely a survivor (see the
dynamic rules below) is ``SURVIVED``, and an ``EQUIVALENT`` one that differs on
a sample is ``KILLED`` (mode ``DYNAMIC``, with the concrete witness, whose note
names the symbolic verdict); otherwise the symbolic verdict stands.  The
``FLOAT_ABSTRACTION`` notice counts the cross-checks and lists the
reclassified mutants (``details["reclassified"]``).

**Dynamic mode** (``F`` does not translate, the spec cannot be encoded, or the
per-mutant fallback).  Valid inputs come once from
:func:`custodes.engines.sampling.sample_inputs` (with the implementation's
branch tests as boundary targets).  One :meth:`FunctionExecutor.run` executes
the original module and, for each such mutant, the module with that mutant's
body (:func:`~custodes.engines.mutants.mutant_module_source`) on all samples;
the worker imports sibling modules afresh for every job, so state the original
leaves in them cannot answer for a mutant.  Each mutant job stops after
:data:`MUTANT_MAX_TIMEOUTS` per-call timeouts (its remaining samples are not
run), so a mutant that never terminates costs a few time limits.  A mutant
whose module fails to load (module-level code calls the function, e.g. a
self-check ``assert f(3) == 3``) is run again in a second batch with only the
function replaced after the original module has loaded
(:func:`~custodes.engines.mutants.mutant_rebinding_source`, noted in the
witness); if that fails to load too, the mutant is ``UNKNOWN`` (a load failure
is never evidence about the contract).  Outcomes are normalised first: a call
that returns a value of the wrong type counts as not returning normally (as in
Engine 4).  A sample is skipped for a mutant (no evidence for either program)
when the sandbox did not run it to completion for one of them
(:func:`~custodes.runtime.base.is_not_run`) or when the *original* exceeded the
per-call time limit on it (``F(x)`` is then unknown).  An input
*distinguishes* the two when the normalised statuses differ, or both return
values that differ (for ``int``/``float`` results numbers compare as Python
compares them, ``bool`` included: ``False == 0``; ``nan`` equals ``nan``;
lists element-wise; other values must also have the same type).  The mutant

* ``SURVIVED`` if on some distinguishing input it returns a value on which
  every postcondition holds; the witness is the smallest such input (sum of
  ``|numbers|`` plus lengths, ties by sample order);
* else ``KILLED`` if some distinguishing input exists (the mutant raises, times
  out, or returns a value that violates a postcondition there); the witness is
  the smallest such input, as evidence;
* else ``UNKNOWN`` if no sampled input could be compared, or if the mutant
  differs only on inputs whose postconditions could not be evaluated
  concretely (:class:`~custodes.errors.EvaluationLimitError`, SMT-LIB clauses);
* else ``UNDECIDED_OR_EQUIVALENT``.

If the original cannot be loaded in the sandbox, no valid input is found, or
the sandbox fails, every dynamically classified mutant is ``UNKNOWN``.

**Score and findings.**  ``MKS = killed / (killed + survived)`` (``None`` when
the denominator is ``0``).  Below ``config.min_mks`` a ``WEAK_SPEC`` WARNING
states the score, the threshold and the counts; its witness is the first
survivor's, and its details list the first five survivors with description,
diff and witness.  The score is printed with two decimals, and more when two
would make it look equal to the threshold (``0.846`` against ``0.85``); the
threshold as configured.  With ``implementation_violated`` (Engine 4 said
``VIOLATED``) the message says that a survivor may be the correct behaviour
and to fix the implementation first, instead of calling every survivor a
wrong implementation.  The report's mode is ``SYMBOLIC`` when the original
translates; otherwise it is ``DYNAMIC`` with a ``fallback_reason`` and a
``SYMBOLIC_FALLBACK`` INFO finding.  When some mutant was classified
symbolically and the spec or the translated code involves ``float`` (``str``)
values, a ``FLOAT_ABSTRACTION`` (``STRING_ABSTRACTION``) INFO finding comes
first.  Mutants that Z3 could not decide and the dynamic run could not decide
either get a ``SOLVER_UNKNOWN`` WARNING; they are not counted as killed.
Findings point at the ``def`` of the implementation.
"""

from __future__ import annotations

import ast
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, Literal

import z3
from pydantic import JsonValue

from custodes.config import AuditConfig
from custodes.engines._common import FLOAT_ABSTRACTION_NOTE as _FLOAT_ABSTRACTION_NOTE
from custodes.engines._common import LINE_PREFIX as _LINE_PREFIX
from custodes.engines._common import MINIMISED_ELEMENTS as _MINIMISED_ELEMENTS
from custodes.engines._common import equals as _equals
from custodes.engines._common import has_subterm_of_sort as _has_subterm_of_sort
from custodes.engines._common import input_size as _input_size
from custodes.engines._common import is_load_failure as _is_load_failure
from custodes.engines._common import is_real_sort as _is_real_sort
from custodes.engines._common import is_string_sort as _is_string_sort
from custodes.engines._common import quote as _quote
from custodes.engines.mutants import (
    GeneratedMutant,
    MutantSet,
    generate_mutants,
    mutant_module_source,
    mutant_rebinding_source,
)
from custodes.engines.sampling import sample_inputs
from custodes.engines.search import QueryBuilder, SearchOutcome, search
from custodes.errors import CustodesError, EvaluationLimitError, ExecutionError
from custodes.ir.evaluator import PyValue, failing_clauses
from custodes.ir.module_scope import ModuleScope
from custodes.ir.parser import RESULT_NAME
from custodes.ir.schema import Clause, FunctionUnit, Implementation, SpecIR, TypeInfo, TypeKind
from custodes.ir.z3_encoder import (
    SpecEncoding,
    TranslationResult,
    encode_spec,
    module_scope_of,
    translate_function,
    translate_implementation,
)
from custodes.reporting.models import (
    AnalysisMode,
    Finding,
    FindingKind,
    MutantResult,
    MutantStatus,
    MutationReport,
    Severity,
    SolverStatus,
    SourceLocation,
    Witness,
    agree,
    counted,
    score_texts,
    value_repr,
)
from custodes.runtime.base import (
    NOT_RUN_PREFIX,
    ExecOutcome,
    ExecutionJob,
    FunctionExecutor,
    is_not_run,
)
from custodes.solver import model_value, model_values, py_value

__all__ = [
    "MAX_REPORTED_SURVIVORS",
    "MUTANT_MAX_TIMEOUTS",
    "OUTPUT_RAISES",
    "OUTPUT_TIMEOUT",
    "QUERY_EQUIVALENCE",
    "QUERY_SURVIVAL",
    "audit_mutations",
]

QUERY_EQUIVALENCE = "mutant_equivalence"
"""Name of the symbolic query ``D ∧ P ∧ Distinct`` in reasons and details."""
QUERY_SURVIVAL = "mutant_survival"
"""Name of the symbolic query ``D ∧ P ∧ M.returns ∧ (¬F.returns ∨ F ≠ M) ∧ Q(M)``."""

OUTPUT_RAISES: Final = "raises"
"""Witness output of a program that does not return normally (raises, wrong type, ...).

The label is also listed in ``Witness.not_returned``, which is how a reader tells
this marker from a ``str`` function that returned the text ``"raises"``.
"""
OUTPUT_TIMEOUT: Final = "timeout"
"""Witness output of a program whose call exceeded the per-call time limit (see
:data:`OUTPUT_RAISES` for ``Witness.not_returned``)."""

MAX_REPORTED_SURVIVORS = 5
"""Surviving mutants listed in the details of a ``WEAK_SPEC`` finding."""

MUTANT_MAX_TIMEOUTS = 3
"""Per-call timeouts after which a mutant's remaining samples are not run.

A mutant that never terminates (``i += 1`` → ``i += 0``) would otherwise wait for
the per-call time limit on every sample.  Its remaining samples are *not run*
(:attr:`custodes.runtime.base.ExecutionJob.max_timeouts`): no evidence either
way; the timeouts already seen are evidence (the mutant does not return on a
valid input where the original does).
"""

# The symbol standing for M(x) in the survival query; `!` keeps it apart from parameters.
_RESULT_SYMBOL = f"{RESULT_NAME}!mutant"


def audit_mutations(
    unit: FunctionUnit,
    config: AuditConfig,
    executor: FunctionExecutor,
    *,
    implementation_violated: bool = False,
) -> MutationReport:
    """Run Engine 2 on ``unit`` (see the module docstring for the exact semantics).

    Args:
        unit: The spec and its implementation.
        config: ``max_mutants``, ``min_mks`` (the ``WEAK_SPEC`` threshold), the
            solver settings, ``quantifier_bound``, ``minimize_witnesses``,
            ``replay_witnesses``, ``dynamic_samples`` and the sampling settings.
        executor: Runs the original and the mutants concretely (dynamic mode and
            replay of symbolic witnesses), in one batch per audit.
        implementation_violated: Engine 4 found that the implementation
            violates its contract (:func:`custodes.api.audit_unit` passes
            this).  The classification and the score do not change, but a
            survivor then may be the correct behaviour rather than a wrong
            implementation, so ``WEAK_SPEC`` says to fix the implementation and
            audit again before strengthening the postconditions.

    Returns:
        Per-mutant results in source order, the counts, the mutation kill score
        (``None`` without a behaviourally distinct mutant) and the findings.  A
        unit without an implementation gives an empty report with ``mks=None``
        and ``fallback_reason="no implementation"``.

    Example:
        >>> from custodes.adapters.python_adapter import load_python_source
        >>> from custodes.runtime.sandbox import SubprocessExecutor
        >>> [unit] = load_python_source(
        ...     "from custodes import ensures\\n"
        ...     "@ensures('result > x')\\n"
        ...     "def inc(x: int) -> int:\\n"
        ...     "    return x + 1\\n"
        ... )
        >>> config = AuditConfig()
        >>> report = audit_mutations(unit, config, SubprocessExecutor(config))
        >>> report.mks, report.killed, report.survived
        (0.5, 3, 3)
    """
    if unit.implementation is None:
        return MutationReport(
            function=unit.spec.name,
            mode=AnalysisMode.DYNAMIC,
            fallback_reason="no implementation",
            threshold=config.min_mks,
        )
    return _MutationAudit(
        unit.spec,
        unit.implementation,
        config,
        executor,
        implementation_violated=implementation_violated,
    ).run()


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _all(parts: Iterable[z3.BoolRef]) -> z3.BoolRef:
    """``And(parts)`` without literal ``True`` conjuncts (``True`` when empty)."""
    kept = [p for p in parts if not z3.is_true(p)]
    if not kept:
        return z3.BoolVal(True)
    return kept[0] if len(kept) == 1 else z3.And(*kept)


def _minimised(enc: SpecEncoding, quantifier_bound: int) -> list[z3.ExprRef]:
    """Terms a witness minimises: the inputs, plus the leading elements of numeric lists."""
    terms: list[z3.ExprRef] = list(enc.inputs.values())
    count = min(quantifier_bound, _MINIMISED_ELEMENTS)
    for symbol in enc.inputs.values():
        sort = symbol.sort()
        if (
            isinstance(sort, z3.SeqSortRef)
            and not sort.is_string()
            and sort.basis().kind() in (z3.Z3_INT_SORT, z3.Z3_REAL_SORT)
        ):
            terms.extend(symbol[i] for i in range(count))
    return terms


def _conforms(value: object, t: TypeInfo) -> bool:
    """``value`` is acceptable as a return value of type ``t`` (Python's typing rules)."""
    match t.kind:
        case TypeKind.BOOL:
            return isinstance(value, bool)
        case TypeKind.INT:
            return isinstance(value, int)
        case TypeKind.REAL:
            return isinstance(value, int | float)
        case TypeKind.STR:
            return isinstance(value, str)
        case TypeKind.SEQ:
            elem = t.elem
            return (
                isinstance(value, list)
                and elem is not None
                and all(_conforms(item, elem) for item in value)
            )


def _same_value(a: object, b: object, t: TypeInfo) -> bool:
    """Equality of two returned values of the declared type ``t``.

    ``int``/``float`` results compare as numbers, as Python and every
    postcondition see them: ``1 == 1.0``, a ``bool`` is a number there
    (``False == 0``, as :func:`_conforms` accepts it), and ``nan`` equals ``nan``.
    Lists compare element-wise with their element type; other values must also
    have the same Python type.
    """
    if t.kind in (TypeKind.INT, TypeKind.REAL) and _is_number(a) and _is_number(b):
        if isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b):
            return True
        return a == b
    if (
        t.kind is TypeKind.SEQ
        and t.elem is not None
        and isinstance(a, list)
        and isinstance(b, list)
    ):
        elem = t.elem
        return len(a) == len(b) and all(_same_value(x, y, elem) for x, y in zip(a, b, strict=True))
    return type(a) is type(b) and a == b


def _is_number(value: object) -> bool:
    return isinstance(value, int | float)


def _as_env(values: Mapping[str, JsonValue]) -> dict[str, PyValue]:
    """JSON values as an evaluator environment.

    Raises:
        ValueError: for a mapping value (inputs and results are scalars and lists).
    """
    env: dict[str, PyValue] = {}
    for name, value in values.items():
        if isinstance(value, dict):
            raise ValueError(f"value of `{name}` is a mapping, not a Python value: {value!r}")
        env[name] = value
    return env


def _describe_clauses(clauses: Sequence[Clause]) -> str:
    quoted = [_quote(c) for c in clauses]
    if len(quoted) == 1:
        return f"postcondition {quoted[0]}"
    return "postconditions " + ", ".join(quoted[:-1]) + f" and {quoted[-1]}"


def _tally(hits: int, compared: int, singular: str, plural: str) -> str:
    """How many of the ``compared`` inputs run did what the reported input did.

    ``singular`` is the verb phrase for one input (``"catches the mutant"``),
    ``plural`` for several (``"catch the mutant"``); "this is the smallest" only
    when other inputs did it too.
    """
    if compared == 1:
        return f"the only input run {singular}"
    tally = f"{hits} of the {compared} inputs run {agree(hits, singular, plural)}"
    return f"{tally}; this is the smallest" if hits > 1 else tally


def _not_run_reason(outcomes: Iterable[ExecOutcome]) -> str | None:
    for outcome in outcomes:
        if is_not_run(outcome):
            return (outcome.error or "")[len(NOT_RUN_PREFIX) :]
    return None


def _skipped(not_run: int, slow: int, why: str | None) -> str:
    """Which sampled inputs were not compared, and why (empty if none)."""
    parts = []
    if not_run:
        parts.append(f"{counted(not_run, 'sampled input')} did not run to completion ({why})")
    if slow:
        parts.append(
            f"on {counted(slow, 'sampled input')} the original exceeded the per-call time "
            "limit, so its result there is unknown"
        )
    return "; ".join(parts)


def _ran_instead(samples: int, ran: int, why: str | None) -> str:
    """How the mutants were run instead of classified symbolically (a verb phrase).

    ``samples`` inputs were sampled and the original ran to completion on
    ``ran`` of them; ``why`` explains the others.
    """
    if ran == 0:
        if samples == 0:
            return f"were to be run on sampled valid inputs instead, but none ran ({why})"
        return (
            f"were to be run on {samples} sampled valid inputs instead, but none ran "
            f"({why or 'no input was run'})"
        )
    if ran < samples:
        return (
            f"were run on {ran} sampled valid inputs instead ({samples - ran} more sampled "
            f"inputs were not run to completion: {why})"
        )
    return f"were run on {ran} sampled valid inputs instead"


def _rebound_note(load_error: str) -> str:
    return (
        f"the module with this mutant in place fails to load ({load_error}), so the mutant was "
        "run with only the function replaced after the original module had loaded"
    )


@dataclass(frozen=True)
class _Observed:
    """A call outcome normalised for comparison.

    ``kind`` is ``"ok"`` only for a value of the declared return type; a value
    of another type is ``"error"`` with ``returned=True`` (as in Engine 4).
    """

    kind: Literal["ok", "error", "timeout"]
    value: JsonValue = None
    error: str | None = None
    returned: bool = False


def _observe(outcome: ExecOutcome, return_type: TypeInfo) -> _Observed:
    if outcome.status == "ok":
        if _conforms(outcome.value, return_type):
            return _Observed("ok", outcome.value)
        return _Observed(
            "error",
            outcome.value,
            f"returned {value_repr(outcome.value)}, which is not a value of type {return_type}",
            returned=True,
        )
    return _Observed(outcome.status, None, outcome.error or "no reason given")


def _differ(a: _Observed, b: _Observed, t: TypeInfo) -> bool:
    return a.kind != b.kind or (a.kind == "ok" and not _same_value(a.value, b.value, t))


def _output(observed: _Observed) -> JsonValue:
    """How an outcome appears in ``Witness.outputs``."""
    if observed.kind == "ok" or observed.returned:
        return observed.value
    return OUTPUT_TIMEOUT if observed.kind == "timeout" else OUTPUT_RAISES


def _not_returned(**observed: _Observed) -> dict[str, Literal["raises", "timeout"]]:
    """``Witness.not_returned``: the labels whose call did not return, with the marker."""
    return {
        label: OUTPUT_TIMEOUT if item.kind == "timeout" else OUTPUT_RAISES
        for label, item in observed.items()
        if not (item.kind == "ok" or item.returned)
    }


def _describe(observed: _Observed) -> str:
    """What a call did, as a verb phrase."""
    if observed.kind == "ok":
        return f"returns {value_repr(observed.value)}"
    if observed.returned:
        return observed.error or f"returns {value_repr(observed.value)}"
    if observed.kind == "timeout":
        return f"does not return within the per-call time limit ({observed.error})"
    return f"raises {observed.error}"


# ---------------------------------------------------------------------------
# Intermediate results
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Fallback:
    """Why a mutant is classified dynamically; ``solver_unknown`` if Z3 answered unknown."""

    reason: str
    solver_unknown: bool = False


@dataclass(frozen=True)
class _Survivor:
    """A symbolic ``SURVIVED`` verdict with the model it came from."""

    mutant: GeneratedMutant
    translation: TranslationResult
    model: z3.ModelRef
    bounded: bool
    inputs: dict[str, JsonValue]
    outputs: dict[str, JsonValue]
    reference_returns: bool
    error: str | None
    output_error: str | None = None
    """Why the outputs could not be read from the model (the inputs could; ``error`` is ``None``)."""


@dataclass(frozen=True)
class _Replay:
    """Outcome of running a survivor's witness concretely."""

    replayed: bool
    matches: bool | None
    note: str | None


@dataclass(frozen=True)
class _Verdict:
    """The classification of one mutant."""

    status: MutantStatus
    mode: AnalysisMode
    witness: Witness | None = None
    reason: str | None = None


@dataclass(frozen=True)
class _Evidence:
    """One distinguishing sample of the dynamic mode."""

    index: int
    sample: dict[str, JsonValue]
    reference: _Observed
    mutant: _Observed
    failing: tuple[Clause, ...] = ()


@dataclass(frozen=True)
class _Batch:
    """What the sandbox batch of an audit produced.

    ``rebound`` maps the mutants whose module failed to load in place (and that
    were therefore run with only the function replaced) to that load error.
    """

    samples: list[dict[str, JsonValue]]
    reference: list[ExecOutcome]
    mutants: dict[str, list[ExecOutcome] | str]
    replays: dict[str, tuple[ExecOutcome, ExecOutcome] | str]
    failure: str | None = None
    rebound: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _CrossCheck:
    """Symbolic verdicts over the ``float`` → Real abstraction that were run in Python."""

    checked: int
    reclassified: dict[str, JsonValue]
    samples: int
    failure: str | None


def _mutant_reason(fallback: _Fallback | None, verdict: _Verdict) -> str | None:
    """``MutantResult.reason``: why the mutant ran dynamically, then why it is undecided."""
    parts = [part for part in (fallback.reason if fallback else None, verdict.reason) if part]
    return "; ".join(parts) or None


# ---------------------------------------------------------------------------
# The audit
# ---------------------------------------------------------------------------


class _MutationAudit:
    """State of one :func:`audit_mutations` run with an implementation."""

    def __init__(
        self,
        spec: SpecIR,
        impl: Implementation,
        config: AuditConfig,
        executor: FunctionExecutor,
        *,
        implementation_violated: bool = False,
    ) -> None:
        self._spec = spec
        self._impl = impl
        self._config = config
        self._executor = executor
        self._implementation_violated = implementation_violated
        self._findings: list[Finding] = []
        self._encodings: dict[int | None, SpecEncoding] = {}
        self._module: ModuleScope | None = None

    # -- infrastructure ------------------------------------------------------

    @property
    def _name(self) -> str:
        return self._spec.name

    def _path(self) -> str | None:
        if self._spec.location is not None and self._spec.location.path is not None:
            return self._spec.location.path
        return self._impl.module_path

    def _def_location(self) -> SourceLocation:
        """Where the ``def`` of the implementation is."""
        column = None
        spec_location = self._spec.location
        if (
            spec_location is not None
            and spec_location.line == self._impl.lineno
            and spec_location.column is not None
        ):
            column = spec_location.column + 1
        return SourceLocation(path=self._path(), line=self._impl.lineno, column=column)

    def _reason_location(self, reason: str) -> SourceLocation:
        """The line a translator reason (``"line N: ..."``) points at, else the ``def``."""
        match = _LINE_PREFIX.match(reason)
        if match is None:
            return self._def_location()
        return SourceLocation(path=self._path(), line=int(match.group(1)))

    def _add(
        self,
        kind: FindingKind,
        severity: Severity,
        message: str,
        *,
        location: SourceLocation | None = None,
        witness: Witness | None = None,
        status: SolverStatus | None = None,
        details: dict[str, JsonValue] | None = None,
    ) -> None:
        self._findings.append(
            Finding(
                kind=kind,
                severity=severity,
                function=self._name,
                message=message,
                location=location if location is not None else self._def_location(),
                witness=witness,
                solver_status=status,
                details=details or {},
            )
        )

    def _encoding(self, bound: int | None) -> SpecEncoding:
        """The spec encoded with ``quantifier_bound=bound`` over one shared set of inputs."""
        enc = self._encodings.get(bound)
        if enc is None:
            base = self._encodings.get(None)
            inputs = base.inputs if base is not None else None
            enc = encode_spec(self._spec, inputs=inputs, quantifier_bound=bound)
            self._encodings[bound] = enc
        return enc

    def _empty_report(self, mode: AnalysisMode, reason: str) -> MutationReport:
        return MutationReport(
            function=self._name,
            mode=mode,
            fallback_reason=reason,
            threshold=self._config.min_mks,
            findings=list(self._findings),
        )

    # -- the run -------------------------------------------------------------

    def run(self) -> MutationReport:
        """Generate the mutants, classify them, and build the report."""
        fn = self._function()
        if isinstance(fn, str):
            return self._empty_report(AnalysisMode.DYNAMIC, fn)
        try:
            mutant_set = generate_mutants(
                fn, self._spec.return_type, max_mutants=self._config.max_mutants
            )
        except (RecursionError, MemoryError, ValueError) as exc:
            return self._empty_report(
                AnalysisMode.DYNAMIC,
                f"line {self._impl.lineno}: the mutants of `{self._name}` could not be "
                f"generated: {exc}",
            )
        prepared = self._prepare()
        verdicts: dict[str, _Verdict] = {}
        fallbacks: dict[str, _Fallback] = {}
        survivors: list[_Survivor] = []
        symbolic: list[TranslationResult] = []
        checks: list[GeneratedMutant] = []
        if isinstance(prepared, TranslationResult):
            for mutant in mutant_set.mutants:
                outcome = self._classify_symbolically(mutant, prepared)
                if isinstance(outcome, _Fallback):
                    fallbacks[mutant.mutant_id] = outcome
                    continue
                status, translation = outcome
                symbolic.append(translation)
                if isinstance(status, _Survivor):
                    survivors.append(status)
                    continue
                verdicts[mutant.mutant_id] = _Verdict(status, AnalysisMode.SYMBOLIC)
                if self._rests_on_reals(prepared, translation):
                    checks.append(mutant)
            if symbolic:
                symbolic.append(prepared)
        else:
            fallbacks = {m.mutant_id: _Fallback(prepared) for m in mutant_set.mutants}
        dynamic = [m for m in mutant_set.mutants if m.mutant_id in fallbacks]
        batch = self._execute(fn, dynamic, survivors, checks)
        for mutant in dynamic:
            verdicts[mutant.mutant_id] = self._dynamic_verdict(mutant, batch)
        for survivor in survivors:
            verdicts[survivor.mutant.mutant_id] = self._survivor_verdict(survivor, batch)
        reclassified: dict[str, JsonValue] = {}
        for mutant in checks:
            key = mutant.mutant_id
            checked = self._cross_checked(verdicts[key], self._dynamic_verdict(mutant, batch))
            if checked is not verdicts[key]:
                reclassified[key] = {
                    "symbolic": verdicts[key].status.value,
                    "concrete": checked.status.value,
                }
                verdicts[key] = checked
        concrete = _CrossCheck(len(checks), reclassified, len(batch.samples), batch.failure)
        return self._report(mutant_set, prepared, verdicts, fallbacks, symbolic, batch, concrete)

    def _function(self) -> ast.FunctionDef | str:
        """The implementation's ``def``, shifted to module line numbers, or why it cannot be read."""
        try:
            fn = self._impl.function_ast()
        except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
            return (
                f"line {self._impl.lineno}: cannot parse the source of "
                f"`{self._impl.function_name}`: {exc}"
            )
        offset = self._impl.lineno - fn.lineno
        if offset > 0:
            ast.increment_lineno(fn, offset)
        return fn

    def _prepare(self) -> TranslationResult | str:
        """The original's symbolic translation, or why the symbolic mode cannot be used."""
        try:
            base = self._encoding(None)
        except CustodesError as exc:
            return f"line {self._impl.lineno}: the spec cannot be encoded for Z3: {exc}"
        try:
            translation = translate_implementation(self._impl, self._spec, base.inputs)
        except CustodesError as exc:
            return f"line {self._impl.lineno}: the implementation cannot be translated: {exc}"
        if not translation.symbolic or translation.value is None or translation.returns is None:
            return translation.reason or (
                f"line {self._impl.lineno}: the implementation is outside the symbolic subset"
            )
        try:
            self._module = module_scope_of(self._impl)
        except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
            return f"line {self._impl.lineno}: the module cannot be parsed: {exc}"
        return translation

    # -- symbolic mode -------------------------------------------------------

    def _translate(self, mutant: GeneratedMutant) -> TranslationResult | _Fallback:
        try:
            translation = translate_function(
                mutant.tree,
                self._spec.params,
                self._spec.return_type,
                self._encoding(None).inputs,
                constants=self._impl.constants,
                module=self._module,
                contract_libraries=self._impl.contract_libraries,
            )
        except CustodesError as exc:
            return _Fallback(f"the mutant cannot be translated: {exc}")
        if not translation.symbolic or translation.value is None or translation.returns is None:
            why = translation.reason or "outside the symbolic subset"
            return _Fallback(f"the mutant is not symbolic ({why})")
        return translation

    def _distinct_query(self, f: TranslationResult, m: TranslationResult) -> QueryBuilder:
        """``D ∧ P ∧ Distinct`` (plus the preconditions' exactness when bounded)."""
        assert f.returns is not None
        assert m.returns is not None
        assert f.value is not None
        assert m.value is not None
        distinct = z3.Or(
            z3.Xor(f.returns, m.returns),
            z3.And(f.returns, m.returns, f.value != m.value),
        )

        def build(bound: int | None) -> tuple[list[z3.BoolRef], list[z3.ExprRef]]:
            enc = self._encoding(bound)
            constraints = [
                enc.domain,
                enc.precondition(),
                distinct,
                _all(e.exact for e in enc.pre),
            ]
            return constraints, list(enc.inputs.values())

        return build

    def _survival_query(self, f: TranslationResult, m: TranslationResult) -> QueryBuilder:
        """``D ∧ P ∧ M.returns ∧ (¬F.returns ∨ F ≠ M) ∧ r = M ∧ Q(r)`` (plus ``side_condition(r)``)."""
        assert f.returns is not None
        assert m.returns is not None
        assert f.value is not None
        assert m.value is not None
        differs = z3.Or(z3.Not(f.returns), f.value != m.value)
        returns, value = m.returns, m.value

        def build(bound: int | None) -> tuple[list[z3.BoolRef], list[z3.ExprRef]]:
            enc = self._encoding(bound)
            r = enc.fresh_result(_RESULT_SYMBOL)
            constraints = [
                enc.domain,
                enc.precondition(),
                returns,
                differs,
                _equals(r, value),
                enc.postcondition(r),
                enc.side_condition(r),
            ]
            return constraints, _minimised(enc, self._config.quantifier_bound)

        return build

    def _search(self, build: QueryBuilder, *, minimize: bool) -> SearchOutcome | _Fallback:
        try:
            return search(build, self._config, minimize=minimize)
        except (CustodesError, z3.Z3Exception) as exc:
            return _Fallback(f"the symbolic query could not be built: {exc}")

    def _classify_symbolically(
        self, mutant: GeneratedMutant, reference: TranslationResult
    ) -> tuple[MutantStatus | _Survivor, TranslationResult] | _Fallback:
        """EQUIVALENT / KILLED / a survivor, or why the mutant is classified dynamically."""
        translation = self._translate(mutant)
        if isinstance(translation, _Fallback):
            return translation
        same = self._search(self._distinct_query(reference, translation), minimize=False)
        if isinstance(same, _Fallback):
            return same
        if same.status is SolverStatus.UNSAT:
            return MutantStatus.EQUIVALENT, translation
        if same.status is SolverStatus.UNKNOWN:
            return _Fallback(
                f"Z3 answered unknown for whether the mutant behaves differently from the "
                f"original on some valid input ({same.reason_unknown or 'unknown'})",
                solver_unknown=True,
            )
        survival = self._search(self._survival_query(reference, translation), minimize=True)
        if isinstance(survival, _Fallback):
            return survival
        if survival.status is SolverStatus.UNSAT:
            return MutantStatus.KILLED, translation
        if survival.status is SolverStatus.UNKNOWN or survival.model is None:
            return _Fallback(
                f"Z3 answered unknown for whether the contract accepts a value the mutant "
                f"returns where it differs from the original "
                f"({survival.reason_unknown or 'unknown'})",
                solver_unknown=True,
            )
        return self._survivor(mutant, reference, translation, survival), translation

    def _survivor(
        self,
        mutant: GeneratedMutant,
        reference: TranslationResult,
        translation: TranslationResult,
        outcome: SearchOutcome,
    ) -> _Survivor:
        """Read the witness of a SAT survival query from its model."""
        model = outcome.model
        assert model is not None
        assert reference.returns is not None
        assert reference.value is not None
        assert translation.value is not None
        inputs: dict[str, JsonValue] = {}
        outputs: dict[str, JsonValue] = {}
        reference_returns = True
        error: str | None = None
        output_error: str | None = None
        try:
            inputs = model_values(model, self._encoding(None).inputs, config=self._config)
        except ValueError as exc:
            error = str(exc)
        else:
            # Read separately: an output Z3 cannot give still leaves an input to replay.
            try:
                reference_returns = z3.is_true(
                    model_value(model, reference.returns, config=self._config)
                )
                original: JsonValue = OUTPUT_RAISES
                if reference_returns:
                    original = py_value(model_value(model, reference.value, config=self._config))
                outputs = {
                    "reference": original,
                    "mutant": py_value(model_value(model, translation.value, config=self._config)),
                }
            except ValueError as exc:
                output_error = str(exc)
                reference_returns, outputs = True, {}
        return _Survivor(
            mutant=mutant,
            translation=translation,
            model=model,
            bounded=outcome.bounded,
            inputs=inputs,
            outputs=outputs,
            reference_returns=reference_returns,
            error=error,
            output_error=output_error,
        )

    # -- the sandbox batch ---------------------------------------------------

    def _job(
        self,
        module_source: str,
        inputs: Sequence[Mapping[str, JsonValue]],
        *,
        max_timeouts: int | None = None,
    ) -> ExecutionJob:
        return ExecutionJob(
            module_source=module_source,
            function_name=self._impl.function_name,
            inputs=[dict(i) for i in inputs],
            module_path=self._impl.module_path,
            max_timeouts=max_timeouts,
        )

    def _mutant_source(self, mutant: GeneratedMutant) -> str:
        """The module with the mutant's body (raises ``CustodesError`` if impossible)."""
        try:
            return mutant_module_source(self._impl.module_source, self._impl.function_name, mutant)
        except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
            raise CustodesError(f"the mutant could not be put into its module: {exc}") from exc

    def _execute(
        self,
        fn: ast.FunctionDef,
        dynamic: Sequence[GeneratedMutant],
        survivors: Sequence[_Survivor],
        checks: Sequence[GeneratedMutant] = (),
    ) -> _Batch:
        """Sample once; run the original, the mutants to run and the replays in one batch.

        ``dynamic`` (classified from the samples) and ``checks`` (symbolic
        verdicts cross-checked in Python) run on every sample, each stopped after
        :data:`MUTANT_MAX_TIMEOUTS` timeouts.  A mutant whose module fails to
        load (its top-level code calls the function, e.g. a self-check) is run
        again, in one second batch, with only the function replaced
        (:func:`~custodes.engines.mutants.mutant_rebinding_source`).
        """
        to_run = [*dynamic, *checks]
        samples: list[dict[str, JsonValue]] = []
        failure: str | None = None
        if to_run:
            try:
                samples = sample_inputs(self._spec, self._config, impl_ast=fn)
            except CustodesError as exc:
                failure = f"valid inputs could not be sampled: {exc}"
            else:
                if not samples:
                    failure = (
                        "no valid inputs found: sampling found no input that satisfies the "
                        "preconditions and domain bounds"
                    )
        replay = [s for s in survivors if s.error is None] if self._config.replay_witnesses else []
        runnable = samples if failure is None else []
        mutants: dict[str, list[ExecOutcome] | str] = {}
        replays: dict[str, tuple[ExecOutcome, ExecOutcome] | str] = {}
        jobs = [self._job(self._impl.module_source, [*(s.inputs for s in replay), *runnable])]
        mutant_jobs: dict[str, int] = {}
        replay_jobs: dict[str, int] = {}
        placed: dict[int, GeneratedMutant] = {}
        for mutant in to_run if runnable else []:
            try:
                source = self._mutant_source(mutant)
            except CustodesError as exc:
                mutants[mutant.mutant_id] = str(exc)
                continue
            mutant_jobs[mutant.mutant_id] = len(jobs)
            placed[len(jobs)] = mutant
            jobs.append(self._job(source, runnable, max_timeouts=MUTANT_MAX_TIMEOUTS))
        for survivor in replay:
            key = survivor.mutant.mutant_id
            try:
                source = self._mutant_source(survivor.mutant)
            except CustodesError as exc:
                replays[key] = str(exc)
                continue
            replay_jobs[key] = len(jobs)
            placed[len(jobs)] = survivor.mutant
            jobs.append(self._job(source, [survivor.inputs]))
        if not jobs[0].inputs:
            return _Batch(samples, [], mutants, replays, failure)
        ran = self._run(jobs)
        if isinstance(ran, str):
            for key in mutant_jobs:
                mutants[key] = ran
            for key in replay_jobs:
                replays[key] = ran
            return _Batch(samples, [], mutants, replays, failure or ran)
        outcomes, rebound = self._rebind_load_failures(jobs, ran, placed)
        reference = ran[0]
        for position, survivor in enumerate(replay):
            key = survivor.mutant.mutant_id
            if key in replay_jobs:
                ran_replay = outcomes[replay_jobs[key]]
                replays[key] = (
                    ran_replay
                    if isinstance(ran_replay, str)
                    else (reference[position], ran_replay[0])
                )
        for key, index in mutant_jobs.items():
            mutants[key] = outcomes[index]
        return _Batch(samples, reference[len(replay) :], mutants, replays, failure, rebound)

    def _run(self, jobs: Sequence[ExecutionJob]) -> list[list[ExecOutcome]] | str:
        """Execute ``jobs`` (the original first); a string says why nothing usable ran."""
        results = self._run_jobs(jobs)
        if isinstance(results, str):
            return results
        reference = results[0]
        if all(o.status == "error" and _is_load_failure(o.error) for o in reference):
            return f"the implementation could not be loaded in the sandbox: {reference[0].error}"
        return results

    def _run_jobs(self, jobs: Sequence[ExecutionJob]) -> list[list[ExecOutcome]] | str:
        """Execute ``jobs``; a string says why nothing usable ran."""
        try:
            results = self._executor.run(jobs)
        except ExecutionError as exc:
            return f"the sandbox could not run the implementation: {exc}"
        if len(results) != len(jobs) or any(
            len(outcomes) != len(job.inputs) for outcomes, job in zip(results, jobs, strict=True)
        ):
            return "the executor returned the wrong number of outcomes (execution protocol error)"
        return results

    def _rebind_load_failures(
        self,
        jobs: Sequence[ExecutionJob],
        ran: list[list[ExecOutcome]],
        placed: Mapping[int, GeneratedMutant],
    ) -> tuple[dict[int, list[ExecOutcome] | str], dict[str, str]]:
        """Re-run, with only the function replaced, the mutant jobs whose module did not load.

        A module that fails to load with the mutant in place says nothing about
        the contract (it is usually module-level code that calls the function).
        Returns the outcomes of every mutant job (a string: why the mutant could
        not be run at all) and the load error of each rebound mutant.
        """
        outcomes: dict[int, list[ExecOutcome] | str] = {i: ran[i] for i in placed}
        failed = [
            i
            for i in placed
            if ran[i] and all(o.status == "error" and _is_load_failure(o.error) for o in ran[i])
        ]
        if not failed:
            return outcomes, {}
        retry: list[int] = []
        second: list[ExecutionJob] = []
        for index in failed:
            mutant = placed[index]
            error = ran[index][0].error or "no reason given"
            try:
                source = mutant_rebinding_source(
                    self._impl.module_source, self._impl.function_name, mutant
                )
            except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
                outcomes[index] = (
                    f"the module with the mutant could not be loaded in the sandbox ({error}), "
                    f"and the function could not be replaced on its own: {exc}"
                )
                continue
            retry.append(index)
            second.append(jobs[index].model_copy(update={"module_source": source}))
        results = self._run_jobs(second) if second else []
        rebound: dict[str, str] = {}
        for position, index in enumerate(retry):
            error = ran[index][0].error or "no reason given"
            if isinstance(results, str):
                outcomes[index] = (
                    f"the module with the mutant could not be loaded in the sandbox ({error}), "
                    f"and running it with only the function replaced failed: {results}"
                )
                continue
            again = results[position]
            if all(o.status == "error" and _is_load_failure(o.error) for o in again):
                outcomes[index] = (
                    f"the module with the mutant could not be loaded in the sandbox ({error}), "
                    "not even with only the function replaced after the module had loaded "
                    f"({again[0].error})"
                )
                continue
            outcomes[index] = again
            rebound[placed[index].mutant_id] = error
        return outcomes, rebound

    # -- verdicts ------------------------------------------------------------

    def _post_failures(
        self, inputs: Mapping[str, JsonValue], value: JsonValue
    ) -> tuple[Clause, ...] | str:
        """Postconditions that fail for ``result = value``, or why they cannot be evaluated."""
        try:
            env = _as_env({**inputs, RESULT_NAME: value})
            return tuple(failing_clauses(self._spec.postconditions, env))
        except EvaluationLimitError as exc:
            return f"a postcondition stopped at the evaluator's resource limit: {exc}"
        except ValueError as exc:
            return f"the postconditions cannot be evaluated concretely: {exc}"

    def _dynamic_verdict(self, mutant: GeneratedMutant, batch: _Batch) -> _Verdict:
        """Classify a mutant from the outcomes of the sandbox batch."""
        outcomes = batch.mutants.get(mutant.mutant_id)
        if batch.failure is not None and outcomes is None:
            return _Verdict(MutantStatus.UNKNOWN, AnalysisMode.DYNAMIC, reason=batch.failure)
        if isinstance(outcomes, str):
            return _Verdict(MutantStatus.UNKNOWN, AnalysisMode.DYNAMIC, reason=outcomes)
        if outcomes is None:  # pragma: no cover - every dynamic mutant has a job or a reason
            return _Verdict(MutantStatus.UNKNOWN, AnalysisMode.DYNAMIC, reason="not executed")
        rt = self._spec.return_type
        survivors: list[_Evidence] = []
        kills: list[_Evidence] = []
        compared = 0
        undecided: list[str] = []
        not_run = 0
        slow = 0
        for index, (sample, ref_raw, mut_raw) in enumerate(
            zip(batch.samples, batch.reference, outcomes, strict=True)
        ):
            if is_not_run(ref_raw) or is_not_run(mut_raw):
                not_run += 1
                continue
            if ref_raw.status == "timeout":
                # F(x) is unknown where the original did not finish in time: no evidence.
                slow += 1
                continue
            compared += 1
            ref, mut = _observe(ref_raw, rt), _observe(mut_raw, rt)
            if not _differ(ref, mut, rt):
                continue
            if mut.kind != "ok":
                kills.append(_Evidence(index, sample, ref, mut))
                continue
            failing = self._post_failures(sample, mut.value)
            if isinstance(failing, str):
                undecided.append(failing)
            elif failing:
                kills.append(_Evidence(index, sample, ref, mut, failing))
            else:
                survivors.append(_Evidence(index, sample, ref, mut))
        evidence = survivors or kills
        if evidence:
            best = min(evidence, key=lambda e: (_input_size(e.sample), e.index))
            status = MutantStatus.SURVIVED if survivors else MutantStatus.KILLED
            witness = self._dynamic_witness(best, compared, len(survivors), len(kills))
            load_error = batch.rebound.get(mutant.mutant_id)
            if load_error is not None:
                witness = witness.model_copy(
                    update={"note": f"{witness.note}; {_rebound_note(load_error)}"}
                )
            return _Verdict(status, AnalysisMode.DYNAMIC, witness=witness)
        skipped = _skipped(not_run, slow, _not_run_reason([*batch.reference, *outcomes]))
        if compared == 0:
            return _Verdict(
                MutantStatus.UNKNOWN,
                AnalysisMode.DYNAMIC,
                reason=(
                    f"none of the {len(batch.samples)} sampled inputs could be compared: "
                    f"{skipped or 'no input was executed'}"
                ),
            )
        if undecided:
            return _Verdict(
                MutantStatus.UNKNOWN,
                AnalysisMode.DYNAMIC,
                reason=(
                    f"the mutant behaves differently on {counted(len(undecided), 'sampled input')}, but "
                    f"whether the contract accepts its results is undecided: {undecided[0]}"
                ),
            )
        reason = f"not compared: {skipped}" if skipped else None
        return _Verdict(MutantStatus.UNDECIDED_OR_EQUIVALENT, AnalysisMode.DYNAMIC, reason=reason)

    def _rests_on_reals(self, reference: TranslationResult, mutant: TranslationResult) -> bool:
        """Does a symbolic verdict about ``mutant`` rest on the ``float`` → Real abstraction?"""
        terms = [
            t
            for t in (reference.value, reference.returns, mutant.value, mutant.returns)
            if t is not None
        ]
        return self._uses(self._spec.uses_real_abstraction, _is_real_sort, terms)

    def _cross_checked(self, symbolic: _Verdict, concrete: _Verdict) -> _Verdict:
        """A Real-abstracted ``EQUIVALENT``/``KILLED`` verdict, corrected by Python evidence.

        Python is the reference semantics (ADR 0004): a mutant that differs from
        the original on a sampled valid input with a result the contract accepts
        survives; one that differs at all is not equivalent.  Otherwise (no
        difference on the samples, or none could be compared) the symbolic
        verdict stands.
        """
        survives = concrete.status is MutantStatus.SURVIVED
        differs = concrete.status is MutantStatus.KILLED
        if not (survives or (differs and symbolic.status is MutantStatus.EQUIVALENT)):
            return symbolic
        witness = concrete.witness
        if witness is not None:
            witness = witness.model_copy(
                update={
                    "note": (
                        f"Z3 classified this mutant as {symbolic.status.value} in the "
                        "real-number abstraction of `float` (ADR 0004), but in Python "
                        f"{witness.note}"
                    )
                }
            )
        return _Verdict(concrete.status, AnalysisMode.DYNAMIC, witness=witness)

    def _dynamic_witness(
        self, evidence: _Evidence, compared: int, surviving: int, killing: int
    ) -> Witness:
        ref, mut = evidence.reference, evidence.mutant
        original = f"the original {_describe(ref)}"
        if not evidence.failing and mut.kind == "ok":
            verdict = (
                f"the mutant returns {value_repr(mut.value)}, which satisfies every postcondition"
            )
            tally = _tally(
                surviving,
                compared,
                "shows a result the contract accepts",
                "show a result the contract accepts",
            )
        else:
            if evidence.failing:
                verdict = (
                    f"the mutant returns {value_repr(mut.value)}, which violates "
                    f"{_describe_clauses(evidence.failing)}"
                )
            else:
                verdict = f"the mutant {_describe(mut)}, which a valid input must not do"
            tally = _tally(killing, compared, "catches the mutant", "catch the mutant")
        return Witness(
            inputs=dict(evidence.sample),
            outputs={"reference": _output(ref), "mutant": _output(mut)},
            note=f"{original} and {verdict} ({tally})",
            not_returned=_not_returned(reference=ref, mutant=mut),
        )

    def _survivor_verdict(self, survivor: _Survivor, batch: _Batch) -> _Verdict:
        """The ``SURVIVED`` verdict with its (replayed) witness."""
        replay = _Replay(False, None, None)
        concrete: tuple[ExecOutcome, ExecOutcome] | None = None
        if survivor.error is None and self._config.replay_witnesses:
            ran = batch.replays.get(survivor.mutant.mutant_id)
            if ran is None:
                why = batch.failure or "it was not executed"
                replay = _Replay(False, None, f"concrete replay did not run: {why}")
            elif isinstance(ran, str):
                replay = _Replay(False, None, f"concrete replay did not run: {ran}")
            else:
                replay = self._replay(survivor, *ran)
                concrete = ran
        outputs = dict(survivor.outputs)
        not_returned: dict[str, Literal["raises", "timeout"]] = (
            {"reference": OUTPUT_RAISES} if outputs and not survivor.reference_returns else {}
        )
        if survivor.error is not None:
            note = f"the witness values could not be read from Z3's model: {survivor.error}"
        elif survivor.output_error is not None:
            note = (
                "the outputs could not be read from Z3's model "
                f"({survivor.output_error}); the input could"
            )
            if replay.replayed and concrete is not None:
                rt = self._spec.return_type
                ref, mut = _observe(concrete[0], rt), _observe(concrete[1], rt)
                outputs = {"reference": _output(ref), "mutant": _output(mut)}
                not_returned = _not_returned(reference=ref, mutant=mut)
                note += ", and the outputs shown are those of the concrete replay"
        else:
            original = (
                f"returns {value_repr(survivor.outputs['reference'])}"
                if survivor.reference_returns
                else "raises or does not return a value of the declared type"
            )
            note = (
                f"Z3's model: the original {original} and the mutant returns "
                f"{value_repr(survivor.outputs['mutant'])}, which satisfies every postcondition"
            )
            if survivor.bounded:
                note += (
                    " (found by the exact bounded retry with quantifier ranges of at most "
                    f"{self._config.quantifier_bound} indices, ADR 0007: a genuine witness)"
                )
        if replay.note is not None:
            note += f"; {replay.note}"
        load_error = batch.rebound.get(survivor.mutant.mutant_id)
        if replay.replayed and load_error is not None:
            note += f"; {_rebound_note(load_error)}"
        witness = Witness(
            inputs=survivor.inputs,
            outputs=outputs,
            note=note,
            replayed=replay.replayed,
            replay_matches=replay.matches,
            not_returned=not_returned,
        )
        if replay.replayed and replay.matches is False:
            self._report_mismatch(survivor, replay)
        return _Verdict(MutantStatus.SURVIVED, AnalysisMode.SYMBOLIC, witness=witness)

    def _input_problems(self, inputs: Mapping[str, PyValue]) -> list[str] | None:
        """Why ``inputs`` is not valid in Python (``[]`` if valid, ``None`` if undecided)."""
        problems: list[str] = []
        for name, (lo, hi) in self._spec.meta.domain_bounds.items():
            value = inputs.get(name)
            if not isinstance(value, int | float) or not lo <= value <= hi:
                problems.append(f"{name}={value_repr(value)} is outside domain_bounds [{lo}, {hi}]")
        try:
            failing = failing_clauses(self._spec.preconditions, inputs)
        except (EvaluationLimitError, ValueError):
            return None
        problems.extend(f"precondition {_quote(c)} does not hold in Python" for c in failing)
        return problems

    def _replay(self, survivor: _Survivor, ref_raw: ExecOutcome, mut_raw: ExecOutcome) -> _Replay:
        """Compare a survivor's concrete behaviour with the symbolic claim."""
        if is_not_run(ref_raw) or is_not_run(mut_raw):
            why = _not_run_reason([ref_raw, mut_raw])
            return _Replay(False, None, f"concrete replay did not run: {why}")
        if ref_raw.status == "timeout":
            return _Replay(
                True,
                None,
                "concrete replay is undecided: the original did not finish within the per-call "
                f"time limit ({ref_raw.error})",
            )
        rt = self._spec.return_type
        ref, mut = _observe(ref_raw, rt), _observe(mut_raw, rt)
        observed = f"the original {_describe(ref)} and the mutant {_describe(mut)}"
        try:
            env = _as_env(survivor.inputs)
        except ValueError as exc:  # pragma: no cover - model values are never mappings
            return _Replay(True, None, f"concrete replay is undecided: {exc}")
        problems = self._input_problems(env)
        if problems is None:
            return _Replay(
                True,
                None,
                f"concrete replay: {observed}; whether the input is valid in Python is "
                "undecided (SMT-LIB clause or evaluator resource limit)",
            )
        if not _differ(ref, mut, rt):
            problems.append("the original and the mutant behave the same in Python")
        undecided: str | None = None
        if mut.kind != "ok":
            problems.append("the mutant does not return a value of the declared type in Python")
        else:
            failing = self._post_failures(survivor.inputs, mut.value)
            if isinstance(failing, str):
                undecided = failing
            elif failing:
                problems.append(
                    f"the mutant's result violates {_describe_clauses(failing)} in Python"
                )
        if problems:
            return _Replay(True, False, f"concrete replay: {observed}; " + "; ".join(problems))
        if undecided is not None:
            return _Replay(True, None, f"concrete replay: {observed}; {undecided}")
        return _Replay(
            True,
            True,
            f"concrete replay agrees: {observed}, which satisfies every postcondition in Python",
        )

    def _uses(
        self, flag: bool, is_sort: Callable[[z3.SortRef], bool], terms: list[z3.ExprRef]
    ) -> bool:
        return flag or _has_subterm_of_sort(is_sort, *terms)

    def _report_mismatch(self, survivor: _Survivor, replay: _Replay) -> None:
        """Add ``WITNESS_REPLAY_MISMATCH`` with the exact model values (Z3 syntax)."""
        symbols: dict[str, z3.ExprRef] = dict(self._encoding(None).inputs)
        if survivor.translation.value is not None:
            symbols["mutant"] = survivor.translation.value
        exact: dict[str, JsonValue] = {}
        for name, symbol in symbols.items():
            try:
                value = model_value(survivor.model, symbol, config=self._config)
            except ValueError as exc:
                exact[name] = f"<unavailable: {exc}>"
                continue
            exact[name] = value.sexpr() if z3.is_algebraic_value(value) else str(value)
        terms = [
            t for t in (survivor.translation.value, survivor.translation.returns) if t is not None
        ]
        if self._uses(self._spec.uses_real_abstraction, _is_real_sort, terms):
            explanation = (
                f" `{self._name}` involves `float`, which Z3 analyses as exact real arithmetic "
                "(ADR 0004): Python's rounding can disagree with the real-number witness, so "
                "the mutant survives in the real-number abstraction but this input does not "
                "show it in Python."
            )
        else:
            explanation = (
                " No `float` is involved, so the float abstraction (ADR 0004) does not explain "
                "the difference between Z3's model and Python; please report it."
            )
        mutant = survivor.mutant
        self._add(
            FindingKind.WITNESS_REPLAY_MISMATCH,
            Severity.WARNING,
            f"The witness that mutant {mutant.mutant_id} ({mutant.description}) of "
            f"`{self._name}` survives does not replay concretely in Python: {replay.note}."
            f"{explanation} The symbolic verdict is kept.",
            details={
                "mutant_id": mutant.mutant_id,
                "replay": replay.note,
                "exact_model_values": exact,
            },
        )

    # -- the report ----------------------------------------------------------

    def _add_abstractions(self, symbolic: list[TranslationResult], concrete: _CrossCheck) -> None:
        """``FLOAT_ABSTRACTION`` / ``STRING_ABSTRACTION`` INFOs, when a symbolic verdict involves them."""
        if not symbolic:
            return
        terms = [t for tr in symbolic for t in (tr.value, tr.returns) if t is not None]
        if self._uses(self._spec.uses_real_abstraction, _is_real_sort, terms):
            details: dict[str, JsonValue] = {"abstraction": "float -> Real"}
            checked = ""
            if concrete.checked:
                details["cross_checked"] = concrete.checked
                details["reclassified"] = concrete.reclassified
                if concrete.samples:
                    checked = (
                        f" The {concrete.checked} equivalent or killed verdicts that rest on it "
                        f"were also checked by running those mutants on {concrete.samples} "
                        f"sampled valid inputs; {len(concrete.reclassified)} behave differently "
                        "in Python and are classified from that concrete evidence instead."
                    )
                else:
                    checked = (
                        f" The {concrete.checked} equivalent or killed verdicts that rest on it "
                        "could not be checked in Python "
                        f"({concrete.failure or 'no sampled input'}) and stand."
                    )
            self._add(
                FindingKind.FLOAT_ABSTRACTION,
                Severity.INFO,
                f"{_FLOAT_ABSTRACTION_NOTE} The symbolic mutant verdicts for `{self._name}` "
                "hold for that real-number abstraction of the implementation, its mutants and "
                f"the contract.{checked}",
                details=details,
            )
        if self._uses(self._spec.uses_string_abstraction, _is_string_sort, terms):
            self._add(
                FindingKind.STRING_ABSTRACTION,
                Severity.INFO,
                "`str` values are analysed as Z3 strings, whose characters end at U+2FFFF; "
                "Python strings may also hold characters up to U+10FFFF (ADR 0008). The "
                f"symbolic mutant verdicts for `{self._name}` hold for strings without such "
                "characters.",
                details={"abstraction": "str -> Z3 String (characters <= U+2FFFF)"},
            )

    def _add_fallbacks(
        self,
        prepared: TranslationResult | str,
        mutant_set: MutantSet,
        verdicts: Mapping[str, _Verdict],
        fallbacks: Mapping[str, _Fallback],
        batch: _Batch,
    ) -> str | None:
        """The ``SYMBOLIC_FALLBACK`` INFO; returns the report's ``fallback_reason``.

        The finding says on how many sampled inputs the original actually ran
        (``details["samples"]``; the others are ``details["not_run_samples"]``),
        and why none did when the batch could not run at all.
        """
        samples = len(batch.samples)
        ran = (
            0 if batch.failure is not None else sum(1 for o in batch.reference if not is_not_run(o))
        )
        instead = _ran_instead(samples, ran, batch.failure or _not_run_reason(batch.reference))
        counts: dict[str, JsonValue] = {"samples": ran, "not_run_samples": samples - ran}
        per_mutant: dict[str, JsonValue] = {
            key: {
                "reason": fallback.reason,
                "status": verdicts[key].status.value,
                **({"detail": verdicts[key].reason} if verdicts[key].reason else {}),
            }
            for key, fallback in fallbacks.items()
        }
        if isinstance(prepared, str):
            fallback_reason = prepared
            if batch.failure is not None:
                fallback_reason += f"; {batch.failure}"
            not_run = sum(1 for o in batch.reference if is_not_run(o))
            if not_run:
                fallback_reason += (
                    f"; {not_run} of the {counted(samples, 'sampled input')} "
                    f"{agree(not_run, 'was', 'were')} not run to completion for the original "
                    f"({_not_run_reason(batch.reference)}) and {agree(not_run, 'is', 'are')} "
                    "not compared"
                )
            self._add(
                FindingKind.SYMBOLIC_FALLBACK,
                Severity.INFO,
                f"The mutants of `{self._name}` are not classified symbolically ({prepared}); "
                f"the original and each of the {len(mutant_set.mutants)} mutants {instead}. "
                "Killed and surviving mutants rest on concrete evidence; a mutant that never "
                "behaves differently on the samples is undecided (possibly equivalent), not "
                "proven equivalent.",
                location=self._reason_location(prepared),
                details={"reason": prepared, **counts, "mutants": per_mutant},
            )
            return fallback_reason
        if fallbacks:
            listed = "; ".join(f"{key}: {f.reason}" for key, f in list(fallbacks.items())[:3])
            more = f"; and {len(fallbacks) - 3} more" if len(fallbacks) > 3 else ""
            self._add(
                FindingKind.SYMBOLIC_FALLBACK,
                Severity.INFO,
                f"{len(fallbacks)} of the {len(mutant_set.mutants)} mutants of `{self._name}` "
                f"could not be classified symbolically and {instead} ({listed}{more}).",
                details={**counts, "mutants": per_mutant},
            )
        return None

    def _add_unknowns(
        self, verdicts: Mapping[str, _Verdict], fallbacks: Mapping[str, _Fallback]
    ) -> None:
        """``SOLVER_UNKNOWN`` for mutants Z3 could not decide and the samples did not decide."""
        undecided = {
            key: f"{fallback.reason}; {verdicts[key].reason or 'no decision on the samples'}"
            for key, fallback in fallbacks.items()
            if fallback.solver_unknown and verdicts[key].status is MutantStatus.UNKNOWN
        }
        if not undecided:
            return
        self._add(
            FindingKind.SOLVER_UNKNOWN,
            Severity.WARNING,
            f"Z3 could not classify {counted(len(undecided), 'mutant')} of `{self._name}` "
            f"({', '.join(undecided)}) and running them on sampled inputs did not decide them "
            "either. They are excluded from the mutation kill score, not counted as killed; "
            "raise timeout_ms or quantifier_bound for a decision.",
            status=SolverStatus.UNKNOWN,
            details={"mutants": dict(undecided)},
        )

    def _add_weak_spec(self, report: MutationReport) -> None:
        mks = report.mks
        if mks is None or mks >= self._config.min_mks:
            return
        survivors = [m for m in report.mutants if m.status is MutantStatus.SURVIVED]
        distinct = report.killed + report.survived
        listed: list[JsonValue] = [
            {
                "mutant_id": m.mutant_id,
                "description": m.description,
                "diff": m.diff,
                "witness": m.witness.model_dump(mode="json") if m.witness is not None else None,
            }
            for m in survivors[:MAX_REPORTED_SURVIVORS]
        ]
        first = survivors[0] if survivors else None
        example = f" For example, {first.description} survives." if first is not None else ""
        score, threshold = score_texts(mks, self._config.min_mks)
        single = report.survived == 1
        survive = "survives" if single else "survive"
        if self._implementation_violated:
            each = (
                "it behaves differently from the implementation and the contract accepts it"
                if single
                else "each survivor behaves differently from the implementation and the "
                "contract accepts it"
            )
            advice = (
                f" But `{self._name}` itself violates its contract (see IMPL_VIOLATION), so "
                f"{'the survivor' if single else 'a survivor'} may be the correct behaviour: "
                "fix the implementation first and audit again, then strengthen the "
                f"postconditions so that they reject the {'survivor' if single else 'survivors'} "
                "that remain."
            )
        else:
            each = (
                "it is a wrong implementation the contract accepts"
                if single
                else "each survivor is a wrong implementation the contract accepts"
            )
            advice = " Strengthen the postconditions so that they reject the survivors."
        self._add(
            FindingKind.WEAK_SPEC,
            Severity.WARNING,
            f"The contract of `{self._name}` is weak: mutation kill score {score} "
            f"({report.killed}/{distinct}) is below the threshold {threshold}. "
            f"It kills {report.killed} of the {distinct} behaviourally distinct mutants and "
            f"{report.survived} {survive}: {each} ({report.equivalent} equivalent, "
            f"{report.undecided} undecided and {report.unknown} unknown mutants are not "
            f"counted).{example}{advice}",
            witness=first.witness if first is not None else None,
            details={
                "implementation_violated": self._implementation_violated,
                "mks": mks,
                "threshold": self._config.min_mks,
                "killed": report.killed,
                "survived": report.survived,
                "equivalent": report.equivalent,
                "undecided": report.undecided,
                "unknown": report.unknown,
                "surviving_mutants": listed,
            },
        )

    def _report(
        self,
        mutant_set: MutantSet,
        prepared: TranslationResult | str,
        verdicts: Mapping[str, _Verdict],
        fallbacks: Mapping[str, _Fallback],
        symbolic: list[TranslationResult],
        batch: _Batch,
        concrete: _CrossCheck,
    ) -> MutationReport:
        # A whole-report fallback is the report's ``fallback_reason``; only a per-mutant
        # fallback inside a symbolic audit is repeated in the mutant's own reason.
        own_fallbacks = fallbacks if isinstance(prepared, TranslationResult) else {}
        results = [
            MutantResult(
                mutant_id=m.mutant_id,
                operator=m.operator,
                description=m.description,
                line=m.line,
                original=m.original,
                mutated=m.mutated,
                diff=m.diff,
                status=verdicts[m.mutant_id].status,
                mode=verdicts[m.mutant_id].mode,
                witness=verdicts[m.mutant_id].witness,
                reason=_mutant_reason(own_fallbacks.get(m.mutant_id), verdicts[m.mutant_id]),
            )
            for m in mutant_set.mutants
        ]
        counts = dict.fromkeys(MutantStatus, 0)
        for result in results:
            counts[result.status] += 1
        killed, survived = counts[MutantStatus.KILLED], counts[MutantStatus.SURVIVED]
        mks = killed / (killed + survived) if killed + survived else None
        mismatches = list(self._findings)
        self._findings.clear()
        self._add_abstractions(symbolic, concrete)
        fallback_reason = self._add_fallbacks(prepared, mutant_set, verdicts, fallbacks, batch)
        self._findings.extend(mismatches)
        self._add_unknowns(verdicts, fallbacks)
        report = MutationReport(
            function=self._name,
            mode=AnalysisMode.DYNAMIC if isinstance(prepared, str) else AnalysisMode.SYMBOLIC,
            fallback_reason=fallback_reason,
            total_candidates=mutant_set.total_candidates,
            evaluated=len(results),
            killed=killed,
            survived=survived,
            equivalent=counts[MutantStatus.EQUIVALENT],
            undecided=counts[MutantStatus.UNDECIDED_OR_EQUIVALENT],
            unknown=counts[MutantStatus.UNKNOWN],
            samples=len(batch.samples),
            mks=mks,
            threshold=self._config.min_mks,
            mutants=results,
        )
        self._add_weak_spec(report)
        return report.model_copy(update={"findings": list(self._findings)})
