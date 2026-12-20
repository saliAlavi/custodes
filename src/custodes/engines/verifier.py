"""Engine 4: symbolic proof or dynamic bounded check of an implementation.

:func:`verify_implementation` checks that a function's implementation ``F``
obeys its own contract ``(P, Q)`` (SPECS.md §6 Engine 4, ARCHITECTURE.md §3.4).
With ``D`` the domain constraint, ``P(x) = ⋀ holds(preᵢ)`` and
``Q(x, r) = ⋀ holds(postⱼ)`` (ARCHITECTURE.md §3.3):

**Symbolic mode** (the body translates to Z3, ``translate_implementation(...)``
is symbolic with value ``F(x)`` and return condition ``R(x)``).  Two queries:

1. ``D ∧ P ∧ ¬R`` -- SAT: the function raises (or fails an ``assert``, falls off
   the end, returns a value of the wrong type) on a valid input: ``VIOLATED``.
2. ``D ∧ P ∧ R ∧ r == F(x) ∧ ¬Q(x, r)`` -- SAT: ``VIOLATED`` with the
   counterexample ``(x*, F(x*))`` and the postconditions whose ``holds`` is false
   in the model.

Both UNSAT: the proof is cross-checked by execution before it is reported.
The implementation runs on up to :data:`CROSS_CHECK_SAMPLES` sampled valid
inputs (``min(config.dynamic_samples, CROSS_CHECK_SAMPLES)``, the dynamic
mode's samples and judgement, below).  Python is the reference semantics: a
violating sample (a failing postcondition, a raise, a timeout or a value of the
wrong type) makes the verdict ``VIOLATED`` in mode ``DYNAMIC``, with a
``PROOF_CONTRADICTED`` WARNING that names the input and the cause (the
``float`` → Real abstraction, a character above U+2FFFF, a call that does not
finish in time, or a symbolic model that does not match the code) next to the
``IMPL_VIOLATION``.  Otherwise the verdict is ``VERIFIED_PROVEN`` with
``cross_check_samples`` = the conclusive samples; when none ran (the module
does not load, no valid input was found) it stays ``VERIFIED_PROVEN`` with a
``PROOF_UNCHECKED`` INFO saying why.  Together the two queries are SPECS.md's
``SAT(P ∧ r == F(x) ∧ ¬Q)`` with Python's definedness made explicit (ADR 0002).
Every query goes through :func:`custodes.engines.search.search` (ADR 0007):
unbounded first, then the exact bounded-quantifier retry, whose models are
genuine counterexamples; UNSAT only ever comes from the unbounded query.  The
translation itself has no quantifiers, so only the spec is encoded in bounded
mode; query 1 conjoins the exactness of the preconditions (the only clauses it
uses), query 2 the encoding's full ``side_condition(r)``.  Counterexamples are
minimised (:func:`~custodes.solver.check_minimized`) over the inputs and the
leading elements of numeric list inputs.

With ``config.replay_witnesses`` a symbolic counterexample is run once in the
sandbox: for query 1 the replay matches when the concrete call does not return
a value of the declared type; for query 2 when it returns a value that fails a
postcondition under :mod:`custodes.ir.evaluator`.  Both also require that the
input satisfies ``D`` and ``P`` in Python.  A mismatch (typically the ``float``
→ Real abstraction, ADR 0004) adds a ``WITNESS_REPLAY_MISMATCH`` WARNING and
keeps the symbolic verdict.  ``Witness.replayed`` is true when the input was
executed; ``replay_matches`` is ``None`` when the replay reached no verdict
(e.g. a postcondition hit the evaluator's resource limit).

If a symbolic query is ``unknown`` (and no query found a violation), a
``SOLVER_UNKNOWN`` WARNING is added for each such query and the dynamic mode
runs; the result is then ``VIOLATED`` or ``VERIFIED_BOUNDED`` (or ``UNKNOWN``),
never ``VERIFIED_PROVEN``.  When the verdict rests on the symbolic queries and
the spec or the translated body involves ``float`` values, a
``FLOAT_ABSTRACTION`` INFO finding states that rounding is abstracted; when they
involve ``str`` values, a ``STRING_ABSTRACTION`` INFO finding states that Z3
strings end at U+2FFFF.

**Dynamic mode** (the body does not translate, the spec cannot be encoded, or a
query was ``unknown``).  Valid inputs come from
:func:`custodes.engines.sampling.sample_inputs` (boundary values, Z3-guided
models and seeded random values; the implementation's branch tests are boundary
targets) and are executed in one :class:`~custodes.runtime.base.ExecutionJob`.  A sample
is a violation when the call raises or times out, returns a value that is not
of the declared return type (``bool`` counts as ``int`` and ``int`` as
``float``, as in Python's typing), or returns a value on which a postcondition
does not hold (each clause is checked with
:func:`~custodes.ir.evaluator.clause_holds`).  A clause that stops at the
evaluator's resource limit (:class:`~custodes.errors.EvaluationLimitError`) is
undecided: a sample with an undecided clause and no failing clause is
*inconclusive* -- neither a violation nor evidence of correctness.  A sample
the sandbox did not run to completion for reasons that are not the call's
fault (:func:`~custodes.runtime.base.is_not_run`: the worker's wall-clock
budget ran out, or the worker died too often on other inputs) is dropped: it
is neither a violation nor tested, and ``fallback_reason`` says how many there
were.  A call that crashed the worker or could not be interrupted at its time
limit is charged to that input by the executor (``error`` / ``timeout``).  The
counterexample is the violating input of smallest size (sum of ``|numbers|``
plus lengths of strings and lists), ties broken by sample order.  Without
violations the result is ``VERIFIED_BOUNDED`` with ``samples_tested`` = the
number of conclusive samples; with no valid input, only inconclusive samples,
or an implementation the sandbox cannot load, it is ``UNKNOWN``.  When the body
does not translate, a ``SYMBOLIC_FALLBACK`` INFO finding carries the
translator's reason.  ``fallback_reason`` says why the dynamic mode ran (and how
many samples were inconclusive, if any).

Findings: ``IMPL_VIOLATION`` (CRITICAL) with the counterexample, the failing
clause(s) and the location of the ``def``; ``IMPL_UNVERIFIED`` (WARNING) when the
final status is ``UNKNOWN``; ``PROOF_CONTRADICTED`` (WARNING) and
``PROOF_UNCHECKED`` (INFO) from the cross-check of a proof.  A unit without an implementation (SMT-LIB2 specs)
is ``NOT_APPLICABLE``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Final, Literal

import z3
from pydantic import JsonValue

from custodes.config import AuditConfig
from custodes.engines._common import FLOAT_ABSTRACTION_NOTE as _FLOAT_ABSTRACTION_NOTE
from custodes.engines._common import LINE_PREFIX as _LINE_PREFIX
from custodes.engines._common import MINIMISED_ELEMENTS as _MINIMISED_ELEMENTS
from custodes.engines._common import beyond_float_range as _beyond_float_range
from custodes.engines._common import equals as _equals
from custodes.engines._common import format_values as _format_values
from custodes.engines._common import has_subterm_of_sort as _has_subterm_of_sort
from custodes.engines._common import input_size as _input_size
from custodes.engines._common import is_load_failure as _is_load_failure
from custodes.engines._common import is_real_sort as _is_real_sort
from custodes.engines._common import is_string_sort as _is_string_sort
from custodes.engines._common import quote as _quote
from custodes.engines.sampling import sample_inputs
from custodes.engines.search import QueryBuilder, SearchOutcome, search
from custodes.errors import CustodesError, EvaluationLimitError, ExecutionError
from custodes.ir.evaluator import PyValue, clause_holds
from custodes.ir.parser import RESULT_NAME
from custodes.ir.schema import (
    Clause,
    ClauseKind,
    FunctionUnit,
    Implementation,
    SpecIR,
    TypeInfo,
    TypeKind,
)
from custodes.ir.z3_encoder import (
    SpecEncoding,
    TranslationResult,
    encode_spec,
    translate_implementation,
)
from custodes.reporting.models import (
    AnalysisMode,
    Finding,
    FindingKind,
    Severity,
    SolverStatus,
    SourceLocation,
    VerificationReport,
    VerificationStatus,
    Witness,
    agree,
    counted,
    value_repr,
)
from custodes.runtime.base import (
    NOT_RUN_PREFIX,
    ExecOutcome,
    ExecutionJob,
    FunctionExecutor,
    is_not_run,
)
from custodes.solver import MAX_Z3_CHAR, model_value, model_values, py_value

__all__ = ["CROSS_CHECK_SAMPLES", "QUERY_POSTCONDITION", "QUERY_RAISES", "verify_implementation"]

QUERY_RAISES = "impl_raises"
"""Name of symbolic query 1 (``D ∧ P ∧ ¬R``) in finding details."""
QUERY_POSTCONDITION = "impl_postcondition"
"""Name of symbolic query 2 (``D ∧ P ∧ R ∧ r == F(x) ∧ ¬Q(r)``) in finding details."""

CROSS_CHECK_SAMPLES: Final = 50
"""Most sampled valid inputs a symbolic proof is cross-checked on (fewer if
``config.dynamic_samples`` is smaller).

The cross-check costs one sandbox worker start (about 0.2 s) plus the
sampling.  Up to a few dozen inputs the sampler mostly uses its cheap sources
(boundary values, boundary atoms, seeded random values); beyond that, a tight
precondition leaves only the Z3 enumeration, which was measured at about 1 s
per input for ``len(s) == 1`` (200 samples took 230 s, 50 took 0.2 s).  Fifty
inputs include the float specials (subnormals, magnitudes of many binary
exponents) that expose rounding and overflow."""

# The symbol standing for F(x) in query 2; `!` keeps it apart from parameter names.
_RESULT_SYMBOL = f"{RESULT_NAME}!impl"

_CRASH_PREFIX = "worker crashed: "


def verify_implementation(
    unit: FunctionUnit, config: AuditConfig, executor: FunctionExecutor
) -> VerificationReport:
    """Run Engine 4 on ``unit`` (see the module docstring for the exact semantics).

    Args:
        unit: The spec and its implementation.
        config: Solver timeout and seed, ``quantifier_bound``,
            ``minimize_witnesses``, ``replay_witnesses``, ``dynamic_samples`` and
            the sampling settings.
        executor: Runs the implementation concretely (dynamic mode and replay).

    Returns:
        ``NOT_APPLICABLE`` without an implementation; otherwise the verdict, the
        mode it was reached in, the counterexample and failing clauses of a
        violation, and the findings.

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
        >>> verify_implementation(unit, config, SubprocessExecutor(config)).status.value
        'verified_proven'
    """
    if unit.implementation is None:
        return VerificationReport(function=unit.spec.name, status=VerificationStatus.NOT_APPLICABLE)
    return _Verification(unit.spec, unit.implementation, config, executor).run()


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
    """Terms whose size a counterexample minimises: the inputs, plus leading list elements.

    :func:`~custodes.solver.check_minimized` measures a sequence by its length
    only, which leaves counterexamples such as ``xs=[6335, 6336]``.  The first
    ``min(quantifier_bound, 8)`` elements of every ``list[int]``/``list[float]``
    input are added as terms (an element past the end is unconstrained, so it
    costs nothing).  This only changes which model is kept, never the status.
    """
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


def _aliased_parameters(
    model: z3.ModelRef, translation: TranslationResult
) -> list[tuple[str, str]]:
    """The list parameters that are one object in ``model`` (``translation.aliasing``)."""
    return [
        (pair.first, pair.second)
        for pair in translation.aliasing
        if z3.is_true(model.eval(pair.condition, model_completion=True))
    ]


def _describe_aliasing(pairs: Sequence[tuple[str, str]]) -> str:
    """``with `xs` and `ys` the same list object`` (several pairs joined with ``;``)."""
    return "; ".join(f"with `{a}` and `{b}` the same list object" for a, b in pairs)


def _describe_clauses(clauses: Sequence[Clause]) -> str:
    """``postcondition `a` (line 3)`` or ``postconditions `a` (line 3) and `b` (line 4)``."""
    if len(clauses) == 1:
        word = "invariant" if clauses[0].kind is ClauseKind.INVARIANT else "postcondition"
        return f"{word} {_quote(clauses[0])}"
    quoted = [_quote(c) for c in clauses]
    joined = (
        " and ".join(quoted) if len(quoted) <= 2 else ", ".join(quoted[:-1]) + f" and {quoted[-1]}"
    )
    return f"postconditions {joined}"


def _samples(count: int) -> str:
    """``1 sampled valid input`` / ``200 sampled valid inputs``."""
    return f"{count} sampled valid input" + ("" if count == 1 else "s")


def _violate(count: int) -> str:
    """``1 violates`` / ``3 violate`` (the subject of "... the contract")."""
    return f"{count} violate" + ("s" if count == 1 else "")


def _float_range_hint(inputs: Mapping[str, JsonValue], details: dict[str, JsonValue]) -> str:
    """A sentence for a counterexample whose ``int`` inputs exceed the range of ``float``.

    Python raises ``OverflowError`` converting such an input to ``float`` (in
    ``float(n)`` or ``n * 0.5``, in the contract or the body), which is often the
    whole violation; the sentence says so and how to exclude such inputs.  It
    also records the names in ``details["beyond_float_range"]``.  Empty when no
    input is that large.
    """
    names = _beyond_float_range(inputs)
    if not names:
        return ""
    details["beyond_float_range"] = list(names)
    listed = ", ".join(f"`{name}`" for name in names)
    one = len(names) == 1
    pronoun = "it" if one else "them"
    example = f"abs({names[0]}) <= 10**15"
    return (
        f" The {'input' if one else 'inputs'} {listed} {'is' if one else 'are'} beyond the "
        "range of `float` (magnitude "
        f"at least 2**1024 - 2**970): Python raises OverflowError converting {pronoun} to "
        f"`float`. If such inputs are not meant to be valid, bound {pronoun} with a "
        f"precondition (for example `{example}`) or `@spec_meta(domain_bounds=...)`."
    )


def _has_char_above_z3(value: JsonValue) -> bool:
    """Whether ``value`` holds a string with a character Z3 strings cannot hold (> U+2FFFF)."""
    stack: list[JsonValue] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if any(ord(char) > MAX_Z3_CHAR for char in item):
                return True
        elif isinstance(item, list):
            stack.extend(item)
    return False


def _describe_failure(outcome: ExecOutcome) -> str:
    """How a call that did not return normally ended, as a verb phrase."""
    if outcome.status == "timeout":
        return f"timed out ({outcome.error or 'per-call time limit exceeded'})"
    return f"raised {outcome.error or 'an error'}"


@dataclass(frozen=True)
class _Replay:
    """Outcome of running a symbolic counterexample concretely (``outcome``: the call's)."""

    replayed: bool
    matches: bool | None
    note: str | None
    outcome: ExecOutcome | None = None


@dataclass(frozen=True)
class _Judgement:
    """What one dynamic sample showed.

    ``verdict`` is ``"pass"`` (returned a value satisfying every postcondition),
    ``"violation"`` or ``"inconclusive"``.  ``failing`` lists the postconditions
    that do not hold; ``problem`` describes a raise/timeout/wrong type.
    """

    verdict: Literal["pass", "violation", "inconclusive"]
    outputs: dict[str, JsonValue] = field(default_factory=dict)
    failing: list[Clause] = field(default_factory=list)
    problem: str | None = None
    note: str | None = None
    status: str = "ok"


_DIED_ON_EVERY_INPUT = "the sandbox worker died on every input"
"""Start of the dynamic-mode failure in which every input ran and crashed the worker."""


@dataclass(frozen=True)
class _DynamicRun:
    """The result of the dynamic mode before it is turned into a report."""

    samples: int = 0
    conclusive: int = 0
    inconclusive: int = 0
    violating: int = 0
    counterexample: dict[str, JsonValue] | None = None
    judgement: _Judgement | None = None
    failure: str | None = None
    not_run: int = 0
    not_run_reason: str | None = None


# ---------------------------------------------------------------------------
# The verification
# ---------------------------------------------------------------------------


class _Verification:
    """State of one :func:`verify_implementation` run with an implementation."""

    def __init__(
        self,
        spec: SpecIR,
        impl: Implementation,
        config: AuditConfig,
        executor: FunctionExecutor,
    ) -> None:
        self._spec = spec
        self._impl = impl
        self._config = config
        self._executor = executor
        self._findings: list[Finding] = []
        self._encodings: dict[int | None, SpecEncoding] = {}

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
        clause: str | None = None,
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
                clause=clause,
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

    def _run_inputs(self, inputs: Sequence[Mapping[str, JsonValue]]) -> list[ExecOutcome] | str:
        """Execute the implementation once per input; a string says why nothing ran."""
        job = ExecutionJob(
            module_source=self._impl.module_source,
            function_name=self._impl.function_name,
            inputs=[dict(i) for i in inputs],
            module_path=self._impl.module_path,
        )
        try:
            results = self._executor.run([job])
        except ExecutionError as exc:
            return f"the sandbox could not run the implementation: {exc}"
        outcomes = results[0] if results else []
        if len(outcomes) != len(inputs):
            return (
                f"the executor returned {len(outcomes)} outcomes for {len(inputs)} inputs "
                "(execution protocol error)"
            )
        if inputs and all(o.status == "error" and _is_load_failure(o.error) for o in outcomes):
            return f"the implementation could not be loaded in the sandbox: {outcomes[0].error}"
        if (
            len(outcomes) > 1
            and all(o.status == "error" for o in outcomes)
            and len({o.error for o in outcomes}) == 1
            and (outcomes[0].error or "").startswith(_CRASH_PREFIX)
        ):
            return (
                f"{_DIED_ON_EVERY_INPUT} and the failing input cannot be identified: "
                f"{outcomes[0].error}"
            )
        return outcomes

    def _post_check(self, env: Mapping[str, PyValue]) -> tuple[list[Clause], list[str]]:
        """Failing postconditions in ``env`` and why others could not be decided."""
        failing: list[Clause] = []
        undecided: list[str] = []
        for clause in self._spec.postconditions:
            if clause.expr is None:
                undecided.append(
                    f"{_quote(clause)} is an SMT-LIB clause and cannot be evaluated concretely"
                )
                continue
            try:
                if not clause_holds(clause, env):
                    failing.append(clause)
            except EvaluationLimitError as exc:
                undecided.append(f"{_quote(clause)} stopped at a resource limit: {exc}")
        return failing, undecided

    def _input_problems(self, inputs: Mapping[str, PyValue]) -> list[str] | None:
        """Why ``inputs`` is not valid in Python (``[]`` if valid, ``None`` if undecided)."""
        problems: list[str] = []
        for name, (lo, hi) in self._spec.meta.domain_bounds.items():
            value = inputs.get(name)
            if not isinstance(value, int | float) or not lo <= value <= hi:
                problems.append(f"{name}={value_repr(value)} is outside domain_bounds [{lo}, {hi}]")
        for clause in self._spec.preconditions:
            if clause.expr is None:
                return None
            try:
                if not clause_holds(clause, inputs):
                    problems.append(f"precondition {_quote(clause)} does not hold in Python")
            except EvaluationLimitError:
                return None
        return problems

    # -- the run -------------------------------------------------------------

    def run(self) -> VerificationReport:
        """Symbolic mode when the body translates, else (or on ``unknown``) dynamic mode."""
        prepared = self._prepare()
        if isinstance(prepared, str):
            return self._dynamic(prepared, translator_reason=prepared)
        return self._symbolic(prepared)

    def _prepare(self) -> TranslationResult | str:
        """The symbolic translation, or why the symbolic mode cannot be used."""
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
        return translation

    # -- symbolic mode -------------------------------------------------------

    def _raises_query(self, translation: TranslationResult) -> QueryBuilder:
        """Query 1: ``D ∧ P ∧ ¬R`` (plus the preconditions' exactness when bounded)."""
        returns = translation.returns

        def build(bound: int | None) -> tuple[list[z3.BoolRef], list[z3.ExprRef]]:
            enc = self._encoding(bound)
            constraints = [
                enc.domain,
                enc.precondition(),
                z3.Not(returns),
                _all(e.exact for e in enc.pre),
            ]
            return constraints, _minimised(enc, self._config.quantifier_bound)

        return build

    def _post_query(self, translation: TranslationResult) -> QueryBuilder:
        """Query 2: ``D ∧ P ∧ R ∧ r == F(x) ∧ ¬Q(r)`` (plus ``side_condition(r)``)."""
        returns = translation.returns
        value = translation.value

        def build(bound: int | None) -> tuple[list[z3.BoolRef], list[z3.ExprRef]]:
            enc = self._encoding(bound)
            r = enc.fresh_result(_RESULT_SYMBOL)
            constraints = [
                enc.domain,
                enc.precondition(),
                returns,
                _equals(r, value),
                z3.Not(enc.postcondition(r)),
                enc.side_condition(r),
            ]
            return constraints, _minimised(enc, self._config.quantifier_bound)

        return build

    def _search(self, build: QueryBuilder) -> SearchOutcome | str:
        """Run one query through :func:`search`; a string says why it could not be built."""
        try:
            return search(build, self._config)
        except (CustodesError, z3.Z3Exception) as exc:
            return f"line {self._impl.lineno}: the symbolic query could not be built: {exc}"

    def _symbolic(self, translation: TranslationResult) -> VerificationReport:
        unknown: list[str] = []
        raises = self._search(self._raises_query(translation))
        if isinstance(raises, str):
            return self._dynamic(raises, translator_reason=raises)
        if raises.status is SolverStatus.SAT:
            return self._symbolic_violation(raises, translation, raising=True)
        if raises.status is SolverStatus.UNKNOWN:
            unknown.append(self._report_unknown(QUERY_RAISES, raises))
        post = self._search(self._post_query(translation))
        if isinstance(post, str):
            return self._dynamic(post, translator_reason=post)
        if post.status is SolverStatus.SAT:
            return self._symbolic_violation(post, translation, raising=False)
        if post.status is SolverStatus.UNKNOWN:
            unknown.append(self._report_unknown(QUERY_POSTCONDITION, post))
        if unknown:
            reason = (
                "; ".join(unknown) + "; the implementation was run on sampled valid inputs instead "
                "(bounded evidence, not a proof)"
            )
            return self._dynamic(reason, translator_reason=None)
        return self._cross_checked_proof(translation)

    # -- the concrete cross-check of a proof ---------------------------------

    def _cross_checked_proof(self, translation: TranslationResult) -> VerificationReport:
        """Run the proved implementation on sampled valid inputs; Python has the last word.

        The samples, their execution and the judgement of each outcome are the
        dynamic mode's (:meth:`_dynamic_run`).  A violating sample turns the
        proof into ``VIOLATED`` (:meth:`_contradicted`); a cross-check that could
        not run any conclusive sample keeps ``VERIFIED_PROVEN`` and says so.
        """
        run = self._dynamic_run(min(self._config.dynamic_samples, CROSS_CHECK_SAMPLES))
        if run.counterexample is not None and run.judgement is not None:
            return self._contradicted(run, translation)
        self._add_abstractions(translation)
        if run.conclusive == 0:
            why = run.failure or "no sampled input ran"
            self._add(
                FindingKind.PROOF_UNCHECKED,
                Severity.INFO,
                f"Z3's proof that `{self._name}` satisfies its contract could not be "
                f"cross-checked by running the implementation: {why}. The verdict rests on "
                "the symbolic proof alone.",
                details={
                    "reason": why,
                    "samples": run.samples,
                    "not_run_samples": run.not_run,
                    "inconclusive_samples": run.inconclusive,
                },
            )
        return VerificationReport(
            function=self._name,
            status=VerificationStatus.VERIFIED_PROVEN,
            mode=AnalysisMode.SYMBOLIC,
            cross_check_samples=run.conclusive,
            findings=list(self._findings),
        )

    def _contradiction_cause(
        self, translation: TranslationResult, run: _DynamicRun
    ) -> tuple[str, str | None]:
        """Why execution can contradict the proof: the explanation and the abstraction (if any)."""
        if run.judgement is not None and run.judgement.status == "timeout":
            return (
                "the call does not return within the per-call time limit, and Z3's proof is "
                "about the value a call returns: it does not cover a call that does not finish "
                "in time (raise the sandbox time limit if the input only needs longer)",
                None,
            )
        if self._uses_reals(translation):
            return (
                f"`{self._name}` involves `float`, which Z3 analyses as exact real arithmetic "
                "(ADR 0004), while Python rounds every float operation to an IEEE 754 double "
                "and can overflow to inf or produce nan: the proof holds for the real-number "
                "abstraction only",
                "float -> Real",
            )
        values: list[JsonValue] = list((run.counterexample or {}).values())
        if run.judgement is not None:
            values.extend(run.judgement.outputs.values())
        if self._uses_strings(translation) and any(_has_char_above_z3(v) for v in values):
            return (
                f"`{self._name}` involves `str`, which Z3 analyses as strings of characters up "
                f"to U+{MAX_Z3_CHAR:X} (ADR 0008), and the counterexample holds a larger "
                "character: the proof holds for strings without such characters only",
                "str -> Z3 String (characters <= U+2FFFF)",
            )
        return (
            "no `float` or `str` abstraction explains the difference, so Custodes' symbolic "
            f"model of `{self._name}` does not match what Python runs (for example, the module "
            "may change at run time what a name refers to); please report it if the code is "
            "ordinary Python",
            None,
        )

    def _contradicted(self, run: _DynamicRun, translation: TranslationResult) -> VerificationReport:
        """``VIOLATED`` (mode ``DYNAMIC``): a sample contradicts the symbolic proof."""
        assert run.counterexample is not None
        assert run.judgement is not None
        cause, abstraction = self._contradiction_cause(translation, run)
        details: dict[str, JsonValue] = {
            "symbolic_verdict": VerificationStatus.VERIFIED_PROVEN.value,
            "verdict": VerificationStatus.VIOLATED.value,
            "abstraction": abstraction,
            "samples": run.samples,
            "violating_samples": run.violating,
            "counterexample": dict(run.counterexample),
        }
        self._add(
            FindingKind.PROOF_CONTRADICTED,
            Severity.WARNING,
            f"Z3 proved that `{self._name}` satisfies its contract, but running the "
            "implementation in Python contradicts the proof on the valid input "
            f"{_format_values(run.counterexample)} (see the IMPL_VIOLATION finding): {cause}. "
            "Python is the reference semantics, so the verdict is VIOLATED.",
            details=details,
        )
        reason = (
            "Z3 proved the contract, but running the implementation on sampled valid inputs "
            "to cross-check the proof contradicts it"
            + (f" (the {abstraction} abstraction)" if abstraction else "")
        )
        return self._dynamic_violation(
            run,
            run.counterexample,
            run.judgement,
            reason,
            found=(
                f" Found by running the implementation on {_samples(run.samples)} to "
                "cross-check Z3's proof (see PROOF_CONTRADICTED): "
                f"{_violate(run.violating)} the contract"
            ),
            extra_details={"symbolic_verdict": VerificationStatus.VERIFIED_PROVEN.value},
        )

    def _uses_reals(self, translation: TranslationResult) -> bool:
        # `translation.uses_reals` also covers float expressions whose value is
        # discarded (no Real term left in `value`/`returns`).
        if self._spec.uses_real_abstraction or translation.uses_reals:
            return True
        terms = [t for t in (translation.value, translation.returns) if t is not None]
        return _has_subterm_of_sort(_is_real_sort, *terms)

    def _uses_strings(self, translation: TranslationResult) -> bool:
        if self._spec.uses_string_abstraction:
            return True
        terms = [t for t in (translation.value, translation.returns) if t is not None]
        return _has_subterm_of_sort(_is_string_sort, *terms)

    def _add_abstractions(self, translation: TranslationResult) -> None:
        """Put the abstraction INFOs first when the symbolic verdict involves them.

        ``FLOAT_ABSTRACTION`` (reals, ADR 0004) comes before ``STRING_ABSTRACTION``
        (Z3 strings end at U+2FFFF, ADR 0008).
        """
        notes = len(self._findings)
        if self._uses_reals(translation):
            self._add(
                FindingKind.FLOAT_ABSTRACTION,
                Severity.INFO,
                f"{_FLOAT_ABSTRACTION_NOTE} This verdict about `{self._name}` holds for that "
                "real-number abstraction of the implementation and its contract.",
                details={"abstraction": "float -> Real"},
            )
        if self._uses_strings(translation):
            self._add(
                FindingKind.STRING_ABSTRACTION,
                Severity.INFO,
                "`str` values are analysed as Z3 strings, whose characters end at U+2FFFF; "
                "Python strings may also hold characters up to U+10FFFF (ADR 0008). This "
                f"verdict about `{self._name}` holds for strings without such characters.",
                details={"abstraction": "str -> Z3 String (characters <= U+2FFFF)"},
            )
        added = self._findings[notes:]
        del self._findings[notes:]
        self._findings[:0] = added

    def _report_unknown(self, query: str, outcome: SearchOutcome) -> str:
        """Add a ``SOLVER_UNKNOWN`` WARNING; return the text used in ``fallback_reason``."""
        reason = outcome.reason_unknown or "unknown"
        if query == QUERY_RAISES:
            description = (
                f"whether `{self._name}` raises or fails to return a value on some valid input"
            )
        else:
            description = (
                f"whether every value `{self._name}` returns on a valid input satisfies the "
                "postconditions"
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
            f"Z3 could not decide {description}: it answered unknown ({reason}). This is not "
            "treated as a pass; the implementation is checked on sampled inputs instead. Raise "
            "timeout_ms or quantifier_bound, or simplify the code or the contract, for a proof.",
            status=SolverStatus.UNKNOWN,
            details=details,
        )
        return f"Z3 answered unknown for {description} ({reason})"

    def _failing_in_model(
        self, model: z3.ModelRef, enc: SpecEncoding, r: z3.ExprRef
    ) -> tuple[list[Clause], list[Clause]]:
        """Postconditions whose ``holds`` is false in ``model``, and those Z3 cannot evaluate."""
        failing: list[Clause] = []
        undecided: list[Clause] = []
        for j, clause in enumerate(self._spec.postconditions):
            try:
                value = model_value(model, enc.post_holds(j, r), config=self._config)
            except ValueError:
                undecided.append(clause)
                continue
            if z3.is_false(value):
                failing.append(clause)
            elif not z3.is_true(value):
                undecided.append(clause)
        return failing, undecided

    def _symbolic_violation(
        self, outcome: SearchOutcome, translation: TranslationResult, *, raising: bool
    ) -> VerificationReport:
        """Report a SAT answer of query 1 (``raising``) or query 2 as ``VIOLATED``."""
        model = outcome.model
        if model is None:  # pragma: no cover - SAT outcomes always carry a model
            raise CustodesError("the solver reported SAT without a model")
        base = self._encoding(None)
        enc = self._encoding(self._config.quantifier_bound if outcome.bounded else None)
        r = base.fresh_result(_RESULT_SYMBOL)
        error: str | None = None
        output_error: str | None = None
        inputs: dict[str, JsonValue] = {}
        outputs: dict[str, JsonValue] = {}
        try:
            inputs = model_values(model, base.inputs, config=self._config)
        except ValueError as exc:
            error = str(exc)
        else:
            # Read separately: a result Z3 cannot give still leaves an input to replay.
            if not raising:
                try:
                    outputs = {RESULT_NAME: py_value(model_value(model, r, config=self._config))}
                except ValueError as exc:
                    output_error = str(exc)
        failing: list[Clause] = []
        undecided: list[Clause] = []
        failing_undecided = False
        if not raising:
            failing, undecided = self._failing_in_model(model, enc, r)
            if not failing and undecided:
                # ¬Q holds in the model, so one of the undecided clauses fails.
                failing, undecided, failing_undecided = undecided, [], True
        aliased = _aliased_parameters(model, translation) if error is None else []
        replay = _Replay(False, None, None)
        if aliased:
            # The sandbox passes every input as a separate value: `f(a, a)` cannot be run.
            replay = _Replay(
                False,
                None,
                f"{_describe_aliasing(aliased)}; the sandbox passes every input as a separate "
                "value, so this counterexample is not replayed",
            )
        elif error is None and self._config.replay_witnesses:
            replay = self._replay(inputs, outputs, raising=raising)
        note = replay.note
        if error is not None:
            note = f"the counterexample values could not be read from the model: {error}"
        elif output_error is not None:
            note = f"the result could not be read from Z3's model ({output_error})"
            ran = replay.outcome
            if ran is not None and ran.status == "ok" and replay.replayed:
                outputs = {RESULT_NAME: ran.value}
                note += "; the result shown is that of the concrete replay"
            if replay.note:
                note += f"; {replay.note}"
        elif note is None and raising:
            note = "Z3's model: the call raises or does not return a value of the declared type"
        witness = Witness(
            inputs=inputs,
            outputs=outputs,
            note=note,
            replayed=replay.replayed,
            replay_matches=replay.matches,
        )
        sources = [c.source for c in failing]
        details: dict[str, JsonValue] = {
            "mode": AnalysisMode.SYMBOLIC.value,
            "query": QUERY_RAISES if raising else QUERY_POSTCONDITION,
            "failing_clauses": list(sources),
        }
        if undecided:
            details["undecided_clauses"] = [c.source for c in undecided]
        if failing_undecided:
            details["failing_clauses_undecided"] = (
                "Z3 could not evaluate these postconditions individually in the model; at "
                "least one of them fails"
            )
        if outcome.bounded:
            bound = self._config.quantifier_bound
            details["bounded_witness"] = True
            details["quantifier_bound"] = bound
            details["witness_search"] = (
                "Z3 answered unknown for the quantified query; this counterexample was found "
                f"by the exact bounded retry, with every quantifier range spanning at most {bound} "
                "indices (ADR 0007), so it is a genuine counterexample"
            )
        if error is not None:
            details["witness_error"] = error
        elif output_error is not None:
            details["witness_error"] = output_error
        if aliased:
            details["aliased_parameters"] = [list(pair) for pair in aliased]
        where = _format_values(inputs) if error is None else "an input Z3 found"
        if aliased:
            where = f"{where} ({_describe_aliasing(aliased)})"
        if raising:
            concrete = (
                f" (running it {replay.note})" if replay.matches is True and replay.note else ""
            )
            message = (
                f"`{self._name}` raises or does not return a value on a valid input: "
                f"{where}{concrete}. Every input that satisfies the preconditions must return a "
                f"value of type {self._spec.return_type}."
            )
        else:
            returned = (
                f": it returns {value_repr(outputs[RESULT_NAME])}" if RESULT_NAME in outputs else ""
            )
            subject = _describe_clauses(failing) if failing else "its postconditions"
            message = f"`{self._name}` violates {subject} on the valid input {where}{returned}."
        if error is None:
            message += _float_range_hint(inputs, details)
        self._add(
            FindingKind.IMPL_VIOLATION,
            Severity.CRITICAL,
            message,
            clause="; ".join(sources) or None,
            witness=witness,
            status=SolverStatus.SAT,
            details=details,
        )
        if replay.replayed and replay.matches is False:
            self._report_mismatch(model, replay, translation, None if raising else r)
        self._add_abstractions(translation)
        return VerificationReport(
            function=self._name,
            status=VerificationStatus.VIOLATED,
            mode=AnalysisMode.SYMBOLIC,
            counterexample=witness,
            failing_clauses=sources,
            findings=list(self._findings),
        )

    # -- witness replay ------------------------------------------------------

    def _replay(
        self,
        inputs: Mapping[str, JsonValue],
        outputs: Mapping[str, JsonValue],
        *,
        raising: bool,
    ) -> _Replay:
        """Run the counterexample in the sandbox and compare with the symbolic claim."""
        ran = self._run_inputs([inputs])
        if isinstance(ran, str):
            return _Replay(False, None, f"concrete replay did not run: {ran}")
        outcome = ran[0]
        if is_not_run(outcome):
            return _Replay(False, None, f"concrete replay did not run: {outcome.error}")
        return replace(self._compare(inputs, outputs, outcome, raising=raising), outcome=outcome)

    def _compare(
        self,
        inputs: Mapping[str, JsonValue],
        outputs: Mapping[str, JsonValue],
        outcome: ExecOutcome,
        *,
        raising: bool,
    ) -> _Replay:
        """Compare the concrete call ``outcome`` on ``inputs`` with the symbolic claim."""
        try:
            env = _as_env(inputs)
        except ValueError as exc:  # pragma: no cover - model values are never mappings
            return _Replay(True, None, f"concrete replay is undecided: {exc}")
        problems = self._input_problems(env)
        if problems is None:
            return _Replay(
                True,
                None,
                "concrete replay is undecided: the preconditions cannot be evaluated in Python "
                "for this input (SMT-LIB clause or resource limit)",
            )
        rt = self._spec.return_type
        returned_ok = outcome.status == "ok" and _conforms(outcome.value, rt)
        if raising:
            if outcome.status != "ok":
                observed = _describe_failure(outcome)
            elif not returned_ok:
                observed = f"returns {value_repr(outcome.value)}, which is not a value of type {rt}"
            else:
                problems.append(f"the concrete call returns {value_repr(outcome.value)} normally")
                observed = ""
            if problems:
                return _Replay(True, False, "; ".join(problems))
            return _Replay(True, True, observed)
        expected = (
            value_repr(outputs[RESULT_NAME]) if RESULT_NAME in outputs else "the modelled value"
        )
        if outcome.status != "ok":
            problems.append(
                f"the concrete call {_describe_failure(outcome)} instead of returning "
                f"{expected} (still a contract violation, but not the modelled one)"
            )
            return _Replay(True, False, "; ".join(problems))
        if not returned_ok:
            problems.append(
                f"the concrete call returns {value_repr(outcome.value)}, which is not a value of type {rt} "
                "(still a contract violation, but not the modelled one)"
            )
            return _Replay(True, False, "; ".join(problems))
        try:
            post_env = _as_env({**inputs, RESULT_NAME: outcome.value})
        except ValueError as exc:  # pragma: no cover - conforming values are never mappings
            return _Replay(True, None, f"concrete replay is undecided: {exc}")
        failing, undecided = self._post_check(post_env)
        if problems:
            return _Replay(True, False, "; ".join(problems))
        if failing:
            return _Replay(
                True,
                True,
                f"the concrete call returns {value_repr(outcome.value)}, which violates "
                f"{_describe_clauses(failing)}",
            )
        if undecided:
            return _Replay(
                True,
                None,
                f"the concrete call returns {value_repr(outcome.value)}; whether it satisfies the "
                f"postconditions is undecided: {'; '.join(undecided)}",
            )
        return _Replay(
            True,
            False,
            f"the concrete call returns {value_repr(outcome.value)}, which satisfies every postcondition "
            "in Python",
        )

    def _report_mismatch(
        self,
        model: z3.ModelRef,
        replay: _Replay,
        translation: TranslationResult,
        r: z3.ExprRef | None,
    ) -> None:
        """Add ``WITNESS_REPLAY_MISMATCH`` with the exact model values (Z3 syntax)."""
        symbols: dict[str, z3.ExprRef] = dict(self._encoding(None).inputs)
        if r is not None:
            symbols[RESULT_NAME] = r
        exact: dict[str, JsonValue] = {}
        for name, symbol in symbols.items():
            try:
                value = model_value(model, symbol, config=self._config)
            except ValueError as exc:
                exact[name] = f"<unavailable: {exc}>"
                continue
            # Z3 prints algebraic numbers as rounded decimals; root-obj is exact.
            exact[name] = value.sexpr() if z3.is_algebraic_value(value) else str(value)
        if self._uses_reals(translation):
            explanation = (
                f" `{self._name}` involves `float`, which Z3 analyses as exact real arithmetic "
                "(ADR 0004): Python's rounding can disagree with the real-number "
                "counterexample, so the violation holds for the real-number abstraction but "
                "this input does not show it in Python."
            )
        else:
            explanation = (
                " No `float` is involved, so the float abstraction (ADR 0004) does not explain "
                "the difference between Z3's model and Python; please report it."
            )
        self._add(
            FindingKind.WITNESS_REPLAY_MISMATCH,
            Severity.WARNING,
            f"The counterexample for `{self._name}` does not replay concretely in Python: "
            f"{replay.note}.{explanation} The symbolic verdict is kept.",
            details={"replay": replay.note, "exact_model_values": exact},
        )

    # -- dynamic mode --------------------------------------------------------

    def _judge(self, sample: Mapping[str, JsonValue], outcome: ExecOutcome) -> _Judgement:
        """Classify one executed sample."""
        rt = self._spec.return_type
        if outcome.status != "ok":
            observed = _describe_failure(outcome)
            verb = (
                "does not return within the per-call time limit"
                if outcome.status == "timeout"
                else "raises"
            )
            return _Judgement(
                "violation",
                problem=f"{verb} on the valid input {_format_values(sample)}: {outcome.error}",
                note=observed,
                status=outcome.status,
            )
        value = outcome.value
        outputs: dict[str, JsonValue] = {RESULT_NAME: value}
        if not _conforms(value, rt):
            return _Judgement(
                "violation",
                outputs=outputs,
                problem=(
                    f"returns {value_repr(value)} on the valid input {_format_values(sample)}, which is "
                    f"not a value of the declared return type {rt}"
                ),
                note=f"returned {value_repr(value)}, not a value of type {rt}",
            )
        try:
            env = _as_env({**sample, RESULT_NAME: value})
        except ValueError as exc:  # pragma: no cover - samples and results are never mappings
            return _Judgement("inconclusive", outputs=outputs, note=str(exc))
        failing, undecided = self._post_check(env)
        if failing:
            return _Judgement("violation", outputs=outputs, failing=failing)
        if undecided:
            return _Judgement("inconclusive", outputs=outputs, note="; ".join(undecided))
        return _Judgement("pass", outputs=outputs)

    def _dynamic_run(self, count: int | None = None) -> _DynamicRun:
        """Sample ``count`` valid inputs (default ``dynamic_samples``), run and judge them."""
        try:
            fn = self._impl.function_ast()
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            fn = None
        try:
            samples = sample_inputs(self._spec, self._config, count=count, impl_ast=fn)
        except CustodesError as exc:
            return _DynamicRun(failure=f"valid inputs could not be sampled: {exc}")
        if not samples:
            return _DynamicRun(
                failure=(
                    "no valid inputs found: sampling found no input that satisfies the "
                    "preconditions and domain bounds"
                )
            )
        ran = self._run_inputs(samples)
        if isinstance(ran, str):
            if ran.startswith(_DIED_ON_EVERY_INPUT):  # every input ran and crashed the worker
                return _DynamicRun(samples=len(samples), failure=ran)
            # Nothing ran (the module did not load, the sandbox failed): no sample is evidence.
            return _DynamicRun(not_run=len(samples), not_run_reason=ran, failure=ran)
        skipped = [o for o in ran if is_not_run(o)]
        not_run_reason = (skipped[0].error or "")[len(NOT_RUN_PREFIX) :] if skipped else None
        if skipped:
            # Inputs the sandbox did not run to completion (wall-clock budget, a
            # worker that kept dying) are no evidence either way.
            kept = [(s, o) for s, o in zip(samples, ran, strict=True) if not is_not_run(o)]
            samples = [s for s, _ in kept]
            ran = [o for _, o in kept]
        if not samples:
            return _DynamicRun(
                samples=0,
                not_run=len(skipped),
                not_run_reason=not_run_reason,
                failure=(
                    f"none of the {len(skipped)} sampled inputs ran to completion in the "
                    f"sandbox: {not_run_reason}"
                ),
            )
        judged = [self._judge(s, o) for s, o in zip(samples, ran, strict=True)]
        violations = [
            (index, sample, judgement)
            for index, (sample, judgement) in enumerate(zip(samples, judged, strict=True))
            if judgement.verdict == "violation"
        ]
        inconclusive = sum(1 for j in judged if j.verdict == "inconclusive")
        conclusive = len(samples) - inconclusive
        if violations:
            _, sample, judgement = min(violations, key=lambda item: (_input_size(item[1]), item[0]))
            return _DynamicRun(
                samples=len(samples),
                conclusive=conclusive,
                inconclusive=inconclusive,
                violating=len(violations),
                counterexample=dict(sample),
                judgement=judgement,
                not_run=len(skipped),
                not_run_reason=not_run_reason,
            )
        failure = None
        if conclusive == 0:
            every = (
                "the only sampled input was"
                if len(samples) == 1
                else f"all {len(samples)} sampled inputs were"
            )
            failure = (
                f"{every} inconclusive: a postcondition could not be evaluated concretely "
                "(evaluator resource limit or SMT-LIB clause), so no sample is evidence of "
                "correctness"
            )
        return _DynamicRun(
            samples=len(samples),
            conclusive=conclusive,
            inconclusive=inconclusive,
            failure=failure,
            not_run=len(skipped),
            not_run_reason=not_run_reason,
        )

    def _dynamic(self, reason: str, *, translator_reason: str | None) -> VerificationReport:
        """Run the dynamic mode and build the report (``translator_reason`` → INFO finding)."""
        run = self._dynamic_run()
        fallback_reason = reason
        if run.not_run:
            fallback_reason += (
                f"; {run.not_run} of the {counted(run.samples + run.not_run, 'sampled input')} "
                f"{agree(run.not_run, 'was', 'were')} not run to completion in the sandbox "
                f"({run.not_run_reason}) and {agree(run.not_run, 'does', 'do')} not count as "
                "tested"
            )
        if run.inconclusive:
            fallback_reason += (
                f"; {counted(run.inconclusive, 'sampled input was', 'sampled inputs were')} "
                "inconclusive (a postcondition hit the evaluator's resource limit or is an "
                f"SMT-LIB clause) and {agree(run.inconclusive, 'does', 'do')} not count as "
                "tested"
            )
        if translator_reason is not None:
            extra = (
                f" {run.inconclusive} of the {counted(run.samples, 'sample')} "
                f"{agree(run.inconclusive, 'was', 'were')} inconclusive (a postcondition could "
                "not be evaluated concretely)."
                if run.inconclusive
                else ""
            )
            if run.samples:
                instead = (
                    f"it was run on {_samples(run.samples)} instead, which is bounded "
                    "evidence, not a proof"
                )
            else:
                instead = (
                    "it was to be run on sampled valid inputs instead, but no sampled input "
                    f"ran to completion ({run.failure or 'no input was run'})"
                )
            self._add(
                FindingKind.SYMBOLIC_FALLBACK,
                Severity.INFO,
                f"`{self._name}` is not verified symbolically ({translator_reason}); "
                f"{instead}.{extra}",
                location=self._reason_location(translator_reason),
                details={
                    "reason": translator_reason,
                    "samples": run.samples,
                    "inconclusive_samples": run.inconclusive,
                    "not_run_samples": run.not_run,
                },
            )
        if run.counterexample is not None and run.judgement is not None:
            return self._dynamic_violation(run, run.counterexample, run.judgement, fallback_reason)
        if run.failure is not None:
            self._add(
                FindingKind.IMPL_UNVERIFIED,
                Severity.WARNING,
                f"`{self._name}` could not be verified: {run.failure}. This is not a pass.",
                details={
                    "reason": run.failure,
                    "samples": run.samples,
                    "inconclusive_samples": run.inconclusive,
                },
            )
            return VerificationReport(
                function=self._name,
                status=VerificationStatus.UNKNOWN,
                mode=AnalysisMode.DYNAMIC,
                fallback_reason=fallback_reason,
                samples_tested=run.conclusive,
                samples_not_run=run.not_run,
                samples_inconclusive=run.inconclusive,
                findings=list(self._findings),
            )
        return VerificationReport(
            function=self._name,
            status=VerificationStatus.VERIFIED_BOUNDED,
            mode=AnalysisMode.DYNAMIC,
            fallback_reason=fallback_reason,
            samples_tested=run.conclusive,
            samples_not_run=run.not_run,
            samples_inconclusive=run.inconclusive,
            findings=list(self._findings),
        )

    def _dynamic_violation(
        self,
        run: _DynamicRun,
        inputs: dict[str, JsonValue],
        judgement: _Judgement,
        fallback_reason: str,
        *,
        found: str | None = None,
        extra_details: Mapping[str, JsonValue] | None = None,
    ) -> VerificationReport:
        """Report the smallest violating sample of a dynamic run as ``VIOLATED``.

        ``found`` replaces the sentence that says how the input was found (without
        its ending); ``extra_details`` are added to the finding's details.
        """
        sources = [c.source for c in judgement.failing]
        if judgement.failing:
            returned = judgement.outputs.get(RESULT_NAME)
            what = (
                f"violates {_describe_clauses(judgement.failing)} on the valid input "
                f"{_format_values(inputs)}: it returns {value_repr(returned)}"
            )
        else:
            what = judgement.problem or "does not return a value on a valid input"
        others = run.violating - 1
        if found is None:
            found = (
                f" Found by running the implementation on {_samples(run.samples)}: "
                f"{_violate(run.violating)} the contract"
            )
        found += "; this is the smallest." if others else "."
        details: dict[str, JsonValue] = {
            "mode": AnalysisMode.DYNAMIC.value,
            "failing_clauses": list(sources),
            "samples": run.samples,
            "violating_samples": run.violating,
            "inconclusive_samples": run.inconclusive,
            "outcome": judgement.status,
            **(extra_details or {}),
        }
        witness = Witness(
            inputs=inputs,
            outputs=dict(judgement.outputs),
            note=judgement.note,
        )
        self._add(
            FindingKind.IMPL_VIOLATION,
            Severity.CRITICAL,
            f"`{self._name}` {what}.{found}{_float_range_hint(inputs, details)}",
            clause="; ".join(sources) or None,
            witness=witness,
            details=details,
        )
        return VerificationReport(
            function=self._name,
            status=VerificationStatus.VIOLATED,
            mode=AnalysisMode.DYNAMIC,
            fallback_reason=fallback_reason,
            samples_tested=run.samples,
            samples_not_run=run.not_run,
            samples_inconclusive=run.inconclusive,
            counterexample=witness,
            failing_clauses=sources,
            findings=list(self._findings),
        )
