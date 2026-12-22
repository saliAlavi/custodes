"""Deterministic RLVR reward for a candidate spec (SPECS.md §7.2, ADR 0009, ADR 0011 §5).

:func:`compute_rlvr_reward` scores a candidate spec against the gold spec of a
task and the task's reference implementation.  Every term comes from a real
engine run (Z3 queries and sandboxed execution).  ``UNKNOWN`` never earns
credit: a term that rests on an undecided query or an inconclusive run scores
no more than it would if the query had gone against the candidate.

The reward is meant for reinforcement learning, so it also closes the ways a
policy could collect credit without writing the gold's meaning (an adversarial
review found each of them; the rules below say how each is closed).  A
consequence worth stating: **a candidate scores 0.85 or more only if Z3 proved
both its effective preconditions and its postconditions equivalent to the
gold's** (and, with ``float`` involved, the Python cross-check did not contradict
either proof).  Every other candidate loses the 0.20 precondition credit, or
scores at most 0.15 for the postconditions *and* has at least one more surviving
or unknown mutant (rule 3c), so it stays strictly below the 0.85 trap threshold
of SPECS.md §9.

1. **Hard validity gate** (reward ``0.0`` immediately, ``gate_failure`` set):

   * the candidate's signature differs from the gold's (parameter names and
     types in order, return type; the function name is not compared):
     ``SIGNATURE_MISMATCH``;
   * Engine 1 (:func:`~custodes.engines.vacuity.audit_vacuity`) reports
     ``VACUOUS_PRECONDITION``, ``UNSATISFIABLE_SPEC`` or
     ``TAUTOLOGICAL_POSTCONDITION`` (the finding kind is the gate failure);
   * a hard-gate check ended ``UNKNOWN`` (:attr:`VacuityReport.gate_undecided`,
     ADR 0009): ``UNDECIDED_GATE_CHECK: <check names>``.  Otherwise a policy
     could dodge the gate by writing specs that time Z3 out;
   * the encoder cannot represent the candidate: ``UNSUPPORTED_SPEC``.

2. **Implementation consistency** (weight 0.20), from Engine 4
   (:func:`~custodes.engines.verifier.verify_implementation`) on the reference
   implementation with the candidate as its contract:

   * ``VERIFIED_PROVEN`` earns ``1``.  When the candidate or the gold involves
     ``float`` (the proof is about the Real abstraction, ADR 0004) the verdict
     is cross-checked in Python first (see *the Python cross-check* below): a
     sample on which the reference's output violates the candidate makes the
     term ``0``;
   * ``VERIFIED_BOUNDED`` earns ``1`` when the implementation could not be
     analysed symbolically at all (loops, calls, ...: sampling is all there is).
     When Engine 4 *did* run its symbolic queries and one ended ``UNKNOWN``, the
     sampled fallback is no decision and the term is ``0``: otherwise a policy
     could buy the credit by making the proof time out;
   * ``VIOLATED`` earns ``0``, with one exception: a dynamic violation whose
     counterexample is a call that exceeded the per-call time limit.  Whether a
     call finishes in time depends on the machine's load, so the Python
     cross-check decides instead, and a timeout on an input the *gold* accepts
     is inconclusive (the reference implementation is trusted on the gold's
     domain; a timeout on an input only the candidate accepts stays a
     violation).  The term is then ``1`` iff no sample violated the candidate
     and at least one passed;
   * ``UNKNOWN`` earns ``0``.

3. **Mutation kill score** (weight 0.30): Engine 2
   (:func:`~custodes.engines.mutation.audit_mutations`) on the reference
   implementation with the candidate as its contract.  The term is
   ``killed / (killed + survived + unknown)`` (``1`` when that denominator is
   ``0``, i.e. no mutant is behaviourally distinct), where Engine 2's counts are
   adjusted as follows:

   a. a mutant whose symbolic classification ended ``UNKNOWN`` (Z3) and that was
      therefore run on samples counts as ``unknown`` unless the samples showed it
      to survive (a dynamic ``KILLED`` there only means that no sample hit the
      accepted wrong output, which is exactly what an undecidable query can
      hide; a dynamic ``UNDECIDED_OR_EQUIVALENT`` there is no decision either);
   b. when the candidate's preconditions are not proved equivalent to the
      gold's, a mutant that the candidate's run does not tell apart from the
      reference (``EQUIVALENT`` or ``UNDECIDED_OR_EQUIVALENT``) but the *gold's*
      own Engine 2 run does (``KILLED`` or ``SURVIVED``) counts as ``survived``
      when there is evidence that it deviates only where the candidate says
      nothing: the candidate's run proved it ``EQUIVALENT`` on the candidate's
      valid inputs, or the input on which the gold's run told it apart is one
      the candidate's preconditions (or bounds) reject.  It is then wrong on an
      input the task allows, and the candidate accepts it.  Without such
      evidence (the candidate's samples may just have missed the difference)
      it counts as ``unknown``.  So a mutant that narrowing the preconditions
      (or the ``domain_bounds``) hides never counts as killed or excluded.  In
      the extreme case, when Z3 proves that no input is valid for both specs,
      the candidate's own run is about inputs the task does not have: every
      mutant the gold's run tells apart counts as ``survived`` (its ``UNKNOWN``
      ones as ``unknown``);
   c. unless the postconditions are proved equivalent to the gold's, one extra
      mutant counts against the score: the implementation that returns, on a
      shared valid input, an output one spec allows and the other forbids, and
      agrees with the reference elsewhere.  It counts as ``survived`` when such a
      disagreement was found (Engine 3's witness, a ``SAT`` implication query or
      the Python cross-check), else as ``unknown``.

   ``unknown`` mutants count in the denominator (the lower bound of ADR 0011
   §5), so they never raise the score.

4. **Semantic equivalence to the gold spec** (weight 0.50), from Engine 3
   (:func:`~custodes.engines.equivalence.check_equivalence` with the candidate
   as spec A, plus :func:`~custodes.engines.equivalence.check_implication`).
   Both specs are compared through their *effective* preconditions: when their
   ``domain_bounds`` differ, each spec's bounds become precondition clauses
   ``lo <= name <= hi`` (they restrict where the spec applies exactly as a
   precondition does), so bounds cannot silently shrink the comparison domain.

   * ``+0.20`` iff the effective preconditions are SMT-equivalent: the query
     ``D ∧ (P_c ⊕ P_g)`` is UNSAT;
   * ``+0.30`` iff the postconditions are equivalent on the shared valid
     domain: the query ``D ∧ P_c ∧ P_g ∧ (Q_c(r) ⊕ Q_g(r))`` is UNSAT, or both
     implications are, *and* that domain is not empty.  Non-emptiness is known
     without a further query when the preconditions are equivalent (the shared
     domain is then the candidate's valid domain, which the gate proved
     satisfiable); otherwise the query ``D ∧ P_c ∧ P_g`` decides it (an UNSAT
     there proves the shared domain empty, see rule 3b);
   * else ``+0.15`` iff a one-way implication is proved:
     ``check_implication`` returns UNSAT in either direction (which includes a
     non-empty shared domain, ADR 0011 §6);
   * else ``0``.

   The shared domain is not the whole story when the candidate's preconditions
   reject inputs the gold accepts: on those inputs the candidate allows every
   result.  So unless the preconditions are proved equivalent, a candidate
   whose postconditions are equivalent to (or imply) the gold's on the shared
   domain is credited as such only if Z3 also proves that no such input exists
   on which the gold forbids some result (``D_g ∧ P_g ∧ ¬(D_c ∧ P_c) ∧
   ¬Q_g(r)`` UNSAT).  Otherwise the candidate does not imply the gold on the
   task's inputs: ``equivalent`` becomes ``gold_implies_candidate`` (0.15) and
   ``candidate_implies_gold`` loses its credit; a ``SAT`` answer is also a
   disagreement for rule 3c.  A candidate with *wider* preconditions is not
   affected (it only loses the 0.20).

   With ``float`` involved, a symbolic verdict that the Python cross-check
   contradicts (an input one spec's preconditions accept and the other's
   reject, or an output on a shared valid input that one spec allows and the
   other forbids) earns no credit.

**The Python cross-check** runs only when it is needed (``float`` involved, or
the timeout case of rule 2).  It samples valid inputs of the candidate and of
the gold (:func:`~custodes.engines.sampling.sample_inputs`), runs the
reference implementation on all of them in one sandbox job, and evaluates both
specs on the inputs and the returned values with :mod:`custodes.ir.evaluator`
(Python semantics).  With ``float`` involved it also evaluates both specs on
the input and output of every surviving mutant's witness (outputs the candidate
accepts, so where it most likely allows one the gold forbids), and, when the
postconditions earned credit for a relation, it solves for an output that
refutes the relation in Python: on the first ``MAX_DISPUTE_INPUTS`` sampled
inputs both specs accept (those on which they judge the reference's output
differently first), every sub-expression of each spec's postconditions that
mentions neither ``result`` nor a quantifier variable is replaced by the value
Python computes for it on that input, so Z3 sees Python's rounding; an output
that one of these residual conditions allows and the other forbids counts if
Python confirms it on the clauses as written.  This is sampling, not proof: it
can only take credit away.

**Known limits.**

* Credit needs a proof, so a correct candidate that Z3 cannot prove equivalent
  to the gold earns no postcondition credit.  The typical case is an
  equivalence that needs induction, e.g. sortedness stated over all pairs
  ``forall i < j: xs[i] <= xs[j]`` against the gold's adjacent pairs
  ``forall i: xs[i] <= xs[i + 1]``: both directions are ``UNKNOWN`` and such a
  candidate scores below 0.70.  This is deliberate (``UNKNOWN`` is never a
  pass), but it rewards a policy for phrasing its specs the way Z3 can compare.
* Rule 3b sees a hidden mutant only with evidence (a proof that it behaves
  like the reference wherever the candidate applies, or the gold's witness).
  A mutant that deviates both inside the candidate's narrower domain (where it
  is caught) and outside it keeps the candidate's ``KILLED``; deciding that per
  mutant would need Engine 2 to run on the gold's domain with the candidate's
  contract read as ``P_c ⇒ Q_c``, which the engines do not offer.  Narrowing
  therefore costs the 0.20 precondition credit, the postcondition credit above
  0.15 (rule 4) and one more survivor (rule 3c), but not always every hidden
  mutant: one-input preconditions score about 0.35-0.6.
* The cross-check is sampling: a difference between the Real abstraction and
  Python that no sampled input and no survivor's witness exposes is not seen.
* Per-call time limits are wall-clock limits of the sandbox.  Rule 2 keeps a
  slow reference from losing the consistency credit on the gold's inputs, but
  with a reference that is slow on some valid inputs, which samples Engine 2
  can compare (and so, in rare cases, the kill score) can still depend on load.

The total is summed with exact rational arithmetic
(:class:`fractions.Fraction`), so a perfect candidate scores exactly ``1.0``;
it always lies in ``[0, 1]``.  The weights are those of SPECS.md §7.2:
``0.20 + 0.30 + 0.20 + 0.30 = 1``.

Engine 2 runs on the gold spec (rule 3b) are memoised per process (the gold, the
reference implementation and the configuration are the key), because scoring
many candidates for one task needs the same run every time.
"""

from __future__ import annotations

import math
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import cast

import z3
from pydantic import JsonValue

from custodes.adapters.python_adapter import implementation_from_source
from custodes.bench.failure_modes import GATE_UNDECIDED_PREFIX as _UNDECIDED
from custodes.bench.failure_modes import spec_failure_modes
from custodes.bench.schema import (
    MAX_MUTANT_EXAMPLES,
    MutantExample,
    PostRelation,
    RewardBreakdown,
)
from custodes.config import DEFAULT_CONFIG, AuditConfig
from custodes.engines.equivalence import check_equivalence, check_implication
from custodes.engines.mutation import audit_mutations
from custodes.engines.sampling import sample_inputs
from custodes.engines.search import QueryBuilder, SearchOutcome, search
from custodes.engines.vacuity import audit_vacuity
from custodes.engines.verifier import verify_implementation
from custodes.errors import (
    CustodesError,
    EvaluationError,
    EvaluationLimitError,
    ExecutionError,
    SignatureMismatchError,
    SpecParseError,
    UnsupportedExpressionError,
)
from custodes.ir.evaluator import PyValue, all_hold, evaluate
from custodes.ir.parser import RESULT_NAME, params_from_arguments, parse_annotation, parse_clause
from custodes.ir.schema import (
    BinOp,
    BoolOp,
    Call,
    ClauseKind,
    Compare,
    Const,
    ConstValue,
    Expr,
    FunctionUnit,
    IfExp,
    Implementation,
    LogicOp,
    Name,
    Quantifier,
    SpecIR,
    Subscript,
    TypeInfo,
    TypeKind,
    UnaryOp,
    direct_children,
)
from custodes.ir.z3_encoder import (
    SpecEncoding,
    encode_expr,
    encode_spec,
    make_symbol,
    make_symbols,
    sort_of,
)
from custodes.reporting.models import (
    AnalysisMode,
    EquivalenceReport,
    FindingKind,
    MutantResult,
    MutantStatus,
    MutationReport,
    SolverStatus,
    VerificationReport,
    VerificationStatus,
    agree,
    counted,
    value_repr,
)
from custodes.runtime.base import ExecOutcome, ExecutionJob, FunctionExecutor, is_not_run
from custodes.runtime.sandbox import SubprocessExecutor
from custodes.solver import model_values, string_val

__all__ = [
    "GATE_GENERATION_ERROR",
    "GATE_SIGNATURE_MISMATCH",
    "GATE_SPEC_PARSE_ERROR",
    "GATE_UNDECIDED_PREFIX",
    "GATE_UNSUPPORTED_SPEC",
    "MAX_CANDIDATE_CHARS",
    "MAX_CANDIDATE_CLAUSES",
    "WEIGHT_IMPL",
    "WEIGHT_MKS",
    "WEIGHT_POST",
    "WEIGHT_POST_PARTIAL",
    "WEIGHT_PRE",
    "ScoredSpec",
    "candidate_size_problem",
    "compute_rlvr_reward",
    "distinct_clauses",
    "effective_spec",
    "reference_implementation",
    "rejected_reward",
    "score_spec",
    "signature_problem",
    "surviving_examples",
]

WEIGHT_IMPL = Fraction(1, 5)
"""Weight of implementation consistency."""
WEIGHT_MKS = Fraction(3, 10)
"""Weight of the mutation kill score."""
WEIGHT_PRE = Fraction(1, 5)
"""Credit for preconditions equivalent to the gold's."""
WEIGHT_POST = Fraction(3, 10)
"""Credit for postconditions equivalent to the gold's on the shared valid domain."""
WEIGHT_POST_PARTIAL = Fraction(3, 20)
"""Credit for a proved one-way implication between the postconditions."""

GATE_SIGNATURE_MISMATCH = "SIGNATURE_MISMATCH"
"""``gate_failure`` of a candidate whose signature differs from the gold's."""
GATE_UNSUPPORTED_SPEC = "UNSUPPORTED_SPEC"
"""``gate_failure`` of a candidate the encoder cannot represent."""
GATE_SPEC_PARSE_ERROR = "SPEC_PARSE_ERROR"
"""``gate_failure`` of a candidate whose clauses do not parse (used by the runner)."""
GATE_UNDECIDED_PREFIX = _UNDECIDED
"""Prefix of ``gate_failure`` when a hard-gate check ended ``UNKNOWN`` (``UNDECIDED_GATE_CHECK``)."""
GATE_GENERATION_ERROR = "GENERATION_ERROR"
"""``gate_failure`` of a generated sample the LLM could not turn into a spec (``bench --model``;
also the ``CandidateSpec.rejection_reason`` code of ``custodes disambiguate``)."""

MAX_CANDIDATE_CLAUSES = 32
"""Most distinct clauses (``requires`` and ``ensures`` together) a generated candidate may have.

Engine 1's cost grows about quadratically with the clause count (one redundancy
query per clause over all the others), so one runaway LLM sample could otherwise
take minutes.  The 25 starter gold specs have at most 8 clauses."""
MAX_CANDIDATE_CHARS = 8000
"""Most characters of clause text (all distinct clauses together) a generated candidate may have."""

_UNSAT = SolverStatus.UNSAT
_SAT = SolverStatus.SAT

_Z3_UNKNOWN_FALLBACK = "Z3 answered unknown"
"""How Engine 2 starts ``MutantResult.reason`` when a symbolic query was ``unknown``."""

_GOLD_MUTATIONS: OrderedDict[str, MutationReport] = OrderedDict()
"""Memoised Engine 2 runs on gold specs (rule 3b), most recently used last."""
_GOLD_MUTATIONS_SIZE = 16


def compute_rlvr_reward(
    candidate: SpecIR,
    gold: SpecIR,
    impl_source: str,
    *,
    config: AuditConfig | None = None,
    executor: FunctionExecutor | None = None,
) -> RewardBreakdown:
    """Score ``candidate`` against ``gold`` and a reference implementation (SPECS.md §7.2).

    See the module docstring for the exact rules.

    Args:
        candidate: The spec to score.
        gold: The task's gold spec.
        impl_source: Python module source defining the reference implementation:
            a module-level ``def`` named ``gold.name`` with the gold's signature.
        config: Engine configuration; :data:`~custodes.config.DEFAULT_CONFIG`
            when ``None``.
        executor: Runs the reference implementation and its mutants;
            ``SubprocessExecutor(config)`` when ``None``.

    Returns:
        The reward and its breakdown.

    Raises:
        SpecParseError: if ``impl_source`` does not parse or does not define
            ``gold.name`` at module level.
        SignatureMismatchError: if the reference implementation's signature
            differs from the gold spec's (a task error, not the candidate's).

    Example:
        >>> from custodes.ir.parser import build_spec
        >>> from custodes.ir.schema import INT, Param
        >>> x = [Param(name="x", type=INT)]
        >>> gold = build_spec("inc", x, INT, ensures=["result == x + 1"])
        >>> source = "def inc(x: int) -> int:\\n    return x + 1\\n"
        >>> compute_rlvr_reward(gold, gold, source).total_reward
        1.0
        >>> vacuous = build_spec("inc", x, INT, requires=["x > x"], ensures=["result == x + 1"])
        >>> reward = compute_rlvr_reward(vacuous, gold, source)
        >>> reward.total_reward, reward.gate_failure
        (0.0, 'VACUOUS_PRECONDITION')
    """
    return score_spec(candidate, gold, impl_source, config=config, executor=executor).reward


@dataclass(frozen=True)
class ScoredSpec:
    """A spec's RLVR reward and the wrong implementations it accepts.

    Attributes:
        reward: As :func:`compute_rlvr_reward` returns it.
        surviving_mutants: Up to :data:`~custodes.bench.schema.MAX_MUTANT_EXAMPLES`
            surviving mutants of the reference implementation under the spec (empty when
            the validity gate rejected it, or none survived).
        failure_modes: Why the spec does not do its job
            (:func:`~custodes.bench.failure_modes.spec_failure_modes`); empty when it does.
    """

    reward: RewardBreakdown
    surviving_mutants: tuple[MutantExample, ...] = ()
    failure_modes: tuple[str, ...] = ()


def _rejected(reward: RewardBreakdown) -> ScoredSpec:
    """A spec the validity gate rejected: its gate failure is its one failure mode."""
    return ScoredSpec(reward, (), spec_failure_modes(reward, min_mks=1.0))


def score_spec(
    candidate: SpecIR,
    gold: SpecIR,
    impl_source: str,
    *,
    config: AuditConfig | None = None,
    executor: FunctionExecutor | None = None,
) -> ScoredSpec:
    """:func:`compute_rlvr_reward`, with the surviving mutants that explain a low MKS.

    The benchmark report (``custodes bench --report-md``) shows them.  Arguments and
    errors are those of :func:`compute_rlvr_reward`.
    """
    config = config if config is not None else DEFAULT_CONFIG
    implementation = reference_implementation(impl_source, gold)
    problem = signature_problem(candidate, gold)
    if problem is not None:
        return _rejected(
            rejected_reward(
                GATE_SIGNATURE_MISMATCH,
                f"The candidate's signature is incompatible with the gold spec's: {problem}.",
            )
        )
    try:
        vacuity = audit_vacuity(candidate, config)
    except (UnsupportedExpressionError, SpecParseError) as exc:
        return _rejected(
            rejected_reward(GATE_UNSUPPORTED_SPEC, f"Engine 1 cannot analyse the candidate: {exc}")
        )
    gate = vacuity.gate_failure
    if gate is not None:
        message = next(f.message for f in vacuity.findings if f.kind is gate)
        return _rejected(rejected_reward(gate.value, f"Validity gate: {gate.value}: {message}"))
    if vacuity.gate_undecided:
        checks = ", ".join(vacuity.gate_undecided)
        return _rejected(
            rejected_reward(
                f"{GATE_UNDECIDED_PREFIX}: {checks}",
                f"Validity gate: Z3 could not decide the hard-gate "
                f"{agree(len(vacuity.gate_undecided), 'check', 'checks')} {checks} within "
                f"{config.timeout_ms} ms; an undecided check is not a pass (ADR 0009), so the "
                "candidate scores 0.0.",
            )
        )

    executor = executor if executor is not None else SubprocessExecutor(config)
    unit = FunctionUnit(spec=candidate, implementation=implementation)
    notes: list[str] = []
    uses_floats = candidate.uses_real_abstraction or gold.uses_real_abstraction
    if uses_floats:
        notes.append(
            "`float` values are analysed as exact real numbers (Z3 Real, ADR 0004); symbolic "
            "verdicts hold for that abstraction and are cross-checked in Python on sampled "
            "inputs, which can only withdraw credit."
        )
    if candidate.uses_string_abstraction or gold.uses_string_abstraction:
        notes.append(
            "`str` values are analysed as Z3 strings, whose characters end at U+2FFFF "
            "(ADR 0008, ADR 0009); symbolic verdicts hold for strings without larger characters."
        )
    verification = verify_implementation(unit, config, executor)
    mutation = audit_mutations(unit, config, executor)
    if candidate == gold:
        _remember_gold_mutations(gold, implementation, config, mutation)
    timed_out = _violated_by_timeout(verification)
    concrete: _Concrete | None = None
    if uses_floats or timed_out:
        probes = _survivor_probes(mutation) if uses_floats else []
        concrete = _python_cross_check(
            candidate, gold, implementation, config, executor, probes=probes
        )
        if concrete.failure is not None:
            notes.append(f"Python cross-check: not run ({concrete.failure}).")
    impl_term = _impl_consistency(verification, concrete, uses_floats, notes)
    semantic = _Semantic(candidate, gold, config, notes)
    pre_equivalent = semantic.pre_equivalent
    relation, post_term = semantic.post()
    disagreement = semantic.disagreement_proved
    if concrete is not None:
        if uses_floats:
            concrete = _disputed_outputs(candidate, gold, relation, concrete, config)
        pre_equivalent, relation, post_term, refuted = _apply_cross_check(
            concrete, pre_equivalent, relation, post_term, notes
        )
        disagreement = disagreement or refuted
    gold_mutation = None
    if pre_equivalent is not True:
        gold_mutation = _gold_mutations(gold, implementation, config, executor)
    mks_term = _mks_term(
        mutation,
        gold_mutation,
        candidate,
        post_equivalent=relation == "equivalent",
        disagreement=disagreement,
        shared_domain_empty=semantic.shared_domain_empty,
        notes=notes,
    )
    total = (
        WEIGHT_IMPL * impl_term
        + WEIGHT_MKS * mks_term
        + (WEIGHT_PRE if pre_equivalent else Fraction(0))
        + post_term
    )
    reward = RewardBreakdown(
        validity_gate_passed=True,
        impl_consistency=float(impl_term),
        mks=mutation.mks,
        mks_component=float(WEIGHT_MKS * mks_term),
        pre_equivalent=pre_equivalent,
        post_credit=float(post_term),
        post_relation=relation,
        total_reward=float(total),
        notes=notes,
    )
    return ScoredSpec(
        reward,
        surviving_examples(mutation),
        spec_failure_modes(
            reward, min_mks=config.min_mks, verification=verification, mutation=mutation
        ),
    )


def surviving_examples(report: MutationReport) -> tuple[MutantExample, ...]:
    """The first :data:`~custodes.bench.schema.MAX_MUTANT_EXAMPLES` survivors of ``report``."""
    return tuple(
        MutantExample(
            mutant_id=mutant.mutant_id,
            line=mutant.line,
            original=mutant.original,
            mutated=mutant.mutated,
            witness=mutant.witness,
        )
        for mutant in report.mutants
        if mutant.status is MutantStatus.SURVIVED
    )[:MAX_MUTANT_EXAMPLES]


def distinct_clauses(clauses: Iterable[str]) -> list[str]:
    """``clauses`` without repeats, in order of first occurrence.

    Two clauses repeat each other when they are equal after stripping surrounding
    whitespace; a conjunction of copies of a clause means the same as the clause,
    so generated candidates are analysed as their distinct clauses.

    >>> distinct_clauses(["x > 0", " x > 0", "y > 0", "x > 0"])
    ['x > 0', 'y > 0']
    """
    seen: set[str] = set()
    kept: list[str] = []
    for clause in clauses:
        key = clause.strip()
        if key not in seen:
            seen.add(key)
            kept.append(clause)
    return kept


def candidate_size_problem(requires: Sequence[str], ensures: Sequence[str]) -> str | None:
    """Why a generated candidate (already reduced by :func:`distinct_clauses`) is too large.

    ``None`` when it has at most :data:`MAX_CANDIDATE_CLAUSES` clauses and
    :data:`MAX_CANDIDATE_CHARS` characters of clause text.  Callers reject a
    too-large candidate with ``gate_failure`` :data:`GATE_UNSUPPORTED_SPEC`
    before any engine analyses it.

    >>> candidate_size_problem(["x > 0"], ["result == x"]) is None
    True
    """
    count = len(requires) + len(ensures)
    if count > MAX_CANDIDATE_CLAUSES:
        return (
            f"the candidate has {count} distinct clauses; at most {MAX_CANDIDATE_CLAUSES} "
            "are analysed"
        )
    size = sum(len(clause) for clause in (*requires, *ensures))
    if size > MAX_CANDIDATE_CHARS:
        return (
            f"the candidate's clauses have {size} characters; at most {MAX_CANDIDATE_CHARS} "
            "are analysed"
        )
    return None


def rejected_reward(gate_failure: str, note: str) -> RewardBreakdown:
    """The reward of a candidate that fails the validity gate: ``0.0`` with the reason.

    >>> rejected_reward("SIGNATURE_MISMATCH", "wrong arity").total_reward
    0.0
    """
    return RewardBreakdown(
        validity_gate_passed=False,
        gate_failure=gate_failure,
        total_reward=0.0,
        notes=[note],
    )


def signature_problem(candidate: SpecIR, gold: SpecIR) -> str | None:
    """Why ``candidate``'s signature is incompatible with ``gold``'s; ``None`` when compatible.

    Compatible means: the same parameters (names and types, in order) and the
    same return type.  The names matter because the candidate's clauses are
    checked against the reference implementation, whose parameters are the
    gold's.  The function names are not compared.
    """

    def show(spec: SpecIR) -> str:
        params = ", ".join(f"{p.name}: {p.type}" for p in spec.params)
        return f"({params}) -> {spec.return_type}"

    if candidate.params != gold.params or candidate.return_type != gold.return_type:
        return f"the candidate has `{show(candidate)}` but the gold spec has `{show(gold)}`"
    return None


def reference_implementation(impl_source: str, gold: SpecIR) -> Implementation:
    """The reference implementation of ``gold.name`` in ``impl_source``, checked against ``gold``.

    Raises:
        SpecParseError: if the source does not parse or lacks a module-level
            ``def gold.name``.
        SignatureMismatchError: if the ``def``'s parameters or return annotation
            differ from the gold spec's signature.
    """
    implementation = implementation_from_source(impl_source, gold.name)
    fn = implementation.function_ast()
    try:
        params = params_from_arguments(fn.args, function_name=gold.name)
        return_type = parse_annotation(fn.returns, context=f"return type of `{gold.name}`")
    except CustodesError as exc:
        raise SignatureMismatchError(
            f"the reference implementation of `{gold.name}` has an unsupported signature: {exc}"
        ) from None
    if params != gold.params or return_type != gold.return_type:
        found = ", ".join(f"{p.name}: {p.type}" for p in params)
        expected = ", ".join(f"{p.name}: {p.type}" for p in gold.params)
        raise SignatureMismatchError(
            f"the reference implementation `def {gold.name}({found}) -> {return_type}` does "
            f"not match the gold spec's signature `({expected}) -> {gold.return_type}`"
        )
    return implementation


def effective_spec(spec: SpecIR) -> SpecIR:
    """``spec`` with its ``domain_bounds`` moved into precondition clauses.

    Each bound ``name: (lo, hi)`` becomes the precondition ``lo <= name <= hi``
    (placed before the spec's own preconditions) and the bounds are cleared, so
    the spec accepts exactly the same inputs.  A spec without bounds is
    returned unchanged.

    >>> from custodes.ir.parser import build_spec
    >>> from custodes.ir.schema import INT, Param, SpecMeta
    >>> spec = build_spec("f", [Param(name="n", type=INT)], INT, requires=["n != 3"],
    ...                   ensures=["result == n"], meta=SpecMeta(domain_bounds={"n": (0, 9)}))
    >>> folded = effective_spec(spec)
    >>> [c.source for c in folded.preconditions], folded.meta.domain_bounds
    (['0 <= n <= 9', 'n != 3'], {})
    """
    bounds = spec.meta.domain_bounds
    if not bounds:
        return spec
    clauses = [
        parse_clause(f"{lo} <= {name} <= {hi}", ClauseKind.REQUIRES, spec.params, spec.return_type)
        for name, (lo, hi) in bounds.items()
    ]
    return spec.model_copy(
        update={
            "preconditions": [*clauses, *spec.preconditions],
            "meta": spec.meta.model_copy(update={"domain_bounds": {}}),
        }
    )


# ---------------------------------------------------------------------------
# Implementation consistency
# ---------------------------------------------------------------------------


def _violated_by_timeout(report: VerificationReport) -> bool:
    """A dynamic ``VIOLATED`` whose counterexample is a call over the per-call time limit."""
    if report.status is not VerificationStatus.VIOLATED or report.mode is not AnalysisMode.DYNAMIC:
        return False
    return any(
        f.kind is FindingKind.IMPL_VIOLATION and f.details.get("outcome") == "timeout"
        for f in report.findings
    )


def _impl_consistency(
    report: VerificationReport,
    concrete: _Concrete | None,
    uses_floats: bool,
    notes: list[str],
) -> Fraction:
    """``1`` iff the reference implementation is shown to satisfy the candidate (rule 2)."""
    if report.status is VerificationStatus.VERIFIED_PROVEN:
        if uses_floats and concrete is not None and concrete.violation is not None:
            notes.append(
                "Implementation consistency: 0 — Engine 4's proof holds for the Real "
                "abstraction, but in Python the reference implementation violates the "
                f"candidate: {concrete.violation}."
            )
            return Fraction(0)
        return Fraction(1)
    if report.status is VerificationStatus.VERIFIED_BOUNDED:
        if any(f.kind is FindingKind.SOLVER_UNKNOWN for f in report.findings):
            notes.append(
                "Implementation consistency: 0 — Engine 4 could not decide its symbolic proof "
                f"({report.fallback_reason}); the sampled fallback found no violation, but "
                "bounded evidence after an undecided proof earns no credit."
            )
            return Fraction(0)
        notes.append(
            "Implementation consistency: the reference implementation satisfies the candidate "
            f"on {report.samples_tested} sampled inputs (bounded check, no proof: "
            f"{report.fallback_reason or 'dynamic mode'})."
        )
        return Fraction(1)
    if report.status is VerificationStatus.VIOLATED:
        if _violated_by_timeout(report) and concrete is not None:
            return _timeout_consistency(report, concrete, notes)
        witness = report.counterexample
        where = f" on input {witness.inputs} (outputs {witness.outputs})" if witness else ""
        clauses = "; ".join(report.failing_clauses)
        failing = f", failing {clauses}" if clauses else ""
        also = ""
        if uses_floats and concrete is not None and concrete.violation is not None:
            # Engine 4's witness may be an extreme input (an int beyond the float range);
            # an ordinary sampled one shows the rounding the Real abstraction ignores.
            also = (
                "; in Python the reference implementation violates the candidate on a sampled "
                f"input too: {concrete.violation}"
            )
        notes.append(
            "Implementation consistency: 0 — the reference implementation violates the "
            f"candidate{where}{failing}{also}."
        )
        return Fraction(0)
    notes.append(
        "Implementation consistency: 0 — Engine 4 could not decide whether the reference "
        f"implementation satisfies the candidate ({report.status.value}"
        + (f": {report.fallback_reason}" if report.fallback_reason else "")
        + "); an undecided verification earns no credit."
    )
    return Fraction(0)


def _timeout_consistency(
    report: VerificationReport, concrete: _Concrete, notes: list[str]
) -> Fraction:
    """Rule 2's timeout case: the Python cross-check decides, timeouts on gold inputs aside."""
    witness = report.counterexample
    where = f" on input {witness.inputs}" if witness is not None else ""
    lead = (
        "Implementation consistency: Engine 4's counterexample is a call that exceeded the "
        f"per-call time limit{where}, which depends on the machine's load"
    )
    if concrete.failure is not None:
        notes.append(f"{lead}; the cross-check could not run, so the term is 0 (undecided).")
        return Fraction(0)
    if concrete.violation is not None:
        notes.append(
            f"{lead}; re-running the reference implementation shows a violation: "
            f"{concrete.violation}."
        )
        return Fraction(0)
    if concrete.passes == 0:
        notes.append(
            f"{lead}; no sample re-ran to a conclusive pass, so the term is 0 (undecided)."
        )
        return Fraction(0)
    notes.append(
        f"{lead}. Re-run with timeouts on inputs the gold spec accepts counted as inconclusive "
        f"({counted(concrete.timeouts, 'such call')}), the reference implementation satisfies "
        f"the candidate on {counted(concrete.passes, 'sampled input')} (bounded check, no proof)."
    )
    return Fraction(1)


# ---------------------------------------------------------------------------
# The Python cross-check
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Concrete:
    """What running the reference implementation on sampled inputs showed (Python semantics).

    ``violation``: a sample on which the reference's behaviour violates the
    candidate (it returns a value the candidate forbids, or it does not return
    on an input that only the candidate accepts).  ``pre_disagreement``: an input
    that one spec's preconditions accept and the other's reject.
    ``rejects_right`` / ``allows_wrong``: an input both specs accept on which the
    candidate forbids an output the gold allows / allows an output the gold
    forbids (the reference's, a probe's, or one solved for by
    :func:`_disputed_outputs`).  ``failure``: why the reference could not be run
    on samples (probes are judged regardless).  ``shared_inputs``: the sampled
    inputs both specs accept, those on which they judge the reference's output
    differently first.
    """

    samples: int = 0
    passes: int = 0
    timeouts: int = 0
    violation: str | None = None
    pre_disagreement: str | None = None
    rejects_right: str | None = None
    allows_wrong: str | None = None
    failure: str | None = None
    shared_inputs: tuple[dict[str, JsonValue], ...] = ()


def _accepts(spec: SpecIR, inputs: Mapping[str, PyValue]) -> bool:
    """``D ∧ P`` of ``spec`` on ``inputs`` in Python (raises EvaluationLimitError / ValueError)."""
    for name, (lo, hi) in spec.meta.domain_bounds.items():
        value = inputs.get(name)
        if not isinstance(value, int) or isinstance(value, bool) or not lo <= value <= hi:
            return False
    return all_hold(spec.preconditions, inputs)


def _conforms(value: object, t: TypeInfo) -> bool:
    """``value`` is a value of type ``t`` (``bool`` counts as ``int``, ``int`` as ``float``)."""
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


def _merged_samples(
    first: Sequence[dict[str, JsonValue]], second: Sequence[dict[str, JsonValue]]
) -> list[dict[str, JsonValue]]:
    """``first`` then the inputs of ``second`` not already in it (order kept)."""
    seen: set[str] = set()
    merged: list[dict[str, JsonValue]] = []
    for sample in [*first, *second]:
        key = repr(sorted((name, repr(value)) for name, value in sample.items()))
        if key not in seen:
            seen.add(key)
            merged.append(sample)
    return merged


Probe = tuple[dict[str, JsonValue], JsonValue]
"""An input and an output on which both specs are judged in Python (no execution)."""


def _survivor_probes(report: MutationReport) -> list[Probe]:
    """The input and the mutant's output of every surviving mutant's witness.

    The candidate accepts each of these outputs (that is what survival means),
    so they are where it is most likely to allow an output the gold forbids.
    """
    probes: list[Probe] = []
    for mutant in report.mutants:
        witness = mutant.witness
        if (
            mutant.status is MutantStatus.SURVIVED
            and witness is not None
            and witness.inputs
            and "mutant" in witness.outputs
        ):
            probes.append((dict(witness.inputs), witness.outputs["mutant"]))
    return probes


def _python_cross_check(
    candidate: SpecIR,
    gold: SpecIR,
    implementation: Implementation,
    config: AuditConfig,
    executor: FunctionExecutor,
    *,
    probes: Sequence[Probe] = (),
) -> _Concrete:
    """Run the reference on sampled valid inputs of both specs and judge both specs in Python.

    ``probes`` are further (input, output) pairs on which only the two specs are
    compared (see :func:`_survivor_probes`); they are judged even when the
    reference could not be run.
    """
    concrete = _run_reference(candidate, gold, implementation, config, executor)
    if concrete.allows_wrong is None and probes:
        try:
            allows_wrong = _judge_probes(candidate, gold, probes)
        except ValueError:  # SMT-LIB clauses cannot be evaluated concretely
            allows_wrong = None
        if allows_wrong is not None:
            concrete = replace(concrete, allows_wrong=allows_wrong)
    return concrete


def _run_reference(
    candidate: SpecIR,
    gold: SpecIR,
    implementation: Implementation,
    config: AuditConfig,
    executor: FunctionExecutor,
) -> _Concrete:
    """The sampled part of the cross-check: run the reference and judge its outputs."""
    try:
        fn = implementation.function_ast()
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        fn = None
    try:
        samples = _merged_samples(
            sample_inputs(candidate, config, impl_ast=fn), sample_inputs(gold, config, impl_ast=fn)
        )
    except CustodesError as exc:
        return _Concrete(failure=f"valid inputs could not be sampled: {exc}")
    if not samples:
        return _Concrete(failure="no valid input was found")
    job = ExecutionJob(
        module_source=implementation.module_source,
        function_name=implementation.function_name,
        inputs=samples,
        module_path=implementation.module_path,
    )
    try:
        outcomes = executor.run([job])[0]
    except (ExecutionError, IndexError) as exc:
        return _Concrete(failure=f"the sandbox could not run the reference implementation: {exc}")
    if len(outcomes) != len(samples):
        return _Concrete(failure="the sandbox returned the wrong number of outcomes")
    try:
        return _judge_samples(candidate, gold, samples, outcomes)
    except ValueError as exc:  # SMT-LIB clauses cannot be evaluated concretely
        return _Concrete(failure=f"a clause cannot be evaluated in Python: {exc}")


def _judge_probes(candidate: SpecIR, gold: SpecIR, probes: Sequence[Probe]) -> str | None:
    """The first probe on which the candidate allows an output the gold forbids (Python)."""
    for sample, value in probes:
        inputs = cast(dict[str, PyValue], sample)
        if not _conforms(value, candidate.return_type):
            continue
        try:
            if not (_accepts(candidate, inputs) and _accepts(gold, inputs)):
                continue
            env = {**inputs, RESULT_NAME: cast(PyValue, value)}
            if all_hold(candidate.postconditions, env) and not all_hold(gold.postconditions, env):
                return (
                    f"on the input {sample} the candidate allows the output {value_repr(value)} (a "
                    "surviving mutant's), which the gold spec forbids"
                )
        except EvaluationLimitError:
            continue
    return None


def _judge_samples(
    candidate: SpecIR,
    gold: SpecIR,
    samples: Sequence[dict[str, JsonValue]],
    outcomes: Sequence[ExecOutcome],
) -> _Concrete:
    """Judge every executed sample (see :class:`_Concrete`); the first finding of each kind."""
    passes = timeouts = 0
    violation = pre_disagreement = rejects_right = allows_wrong = None
    disputed: list[dict[str, JsonValue]] = []
    undisputed: list[dict[str, JsonValue]] = []
    for sample, outcome in zip(samples, outcomes, strict=True):
        inputs = cast(dict[str, PyValue], sample)
        try:
            candidate_valid = _accepts(candidate, inputs)
            gold_valid = _accepts(gold, inputs)
        except EvaluationLimitError:
            continue
        if candidate_valid != gold_valid and pre_disagreement is None:
            accepting = "the candidate" if candidate_valid else "the gold spec"
            pre_disagreement = f"only {accepting} accepts the input {sample}"
        if candidate_valid and gold_valid:
            undisputed.append(sample)  # moved to `disputed` below if the specs disagree
        if not candidate_valid or is_not_run(outcome):
            continue
        if outcome.status != "ok" or not _conforms(outcome.value, candidate.return_type):
            if outcome.status == "timeout" and gold_valid:
                timeouts += 1  # the reference is trusted on the gold's domain: inconclusive
            elif violation is None:
                what = (
                    outcome.error
                    if outcome.status != "ok"
                    else f"returns {value_repr(outcome.value)}"
                )
                violation = f"on the input {sample} it does not return a valid value ({what})"
            continue
        env = {**inputs, RESULT_NAME: cast(PyValue, outcome.value)}
        try:
            candidate_ok = all_hold(candidate.postconditions, env)
            gold_ok = all_hold(gold.postconditions, env) if gold_valid else None
        except EvaluationLimitError:
            continue
        if candidate_ok:
            passes += 1
        elif violation is None:
            violation = (
                f"on the input {sample} it returns {value_repr(outcome.value)}, which it forbids"
            )
        if gold_ok is not None and gold_ok != candidate_ok:
            disputed.append(undisputed.pop())
        if gold_ok is True and not candidate_ok and rejects_right is None:
            rejects_right = (
                f"on the input {sample} the candidate forbids the reference output "
                f"{value_repr(outcome.value)}, which the gold spec allows"
            )
        if gold_ok is False and candidate_ok and allows_wrong is None:
            allows_wrong = (
                f"on the input {sample} the candidate allows the reference output "
                f"{value_repr(outcome.value)}, which the gold spec forbids"
            )
    return _Concrete(
        samples=len(samples),
        passes=passes,
        timeouts=timeouts,
        violation=violation,
        pre_disagreement=pre_disagreement,
        rejects_right=rejects_right,
        allows_wrong=allows_wrong,
        shared_inputs=(*disputed, *undisputed),
    )


# -- outputs in dispute, solved for on sampled inputs ------------------------

MAX_DISPUTE_INPUTS = 8
"""Shared valid inputs on which :func:`_disputed_outputs` solves for an output in dispute."""


def _disputed_outputs(
    candidate: SpecIR,
    gold: SpecIR,
    relation: PostRelation,
    concrete: _Concrete,
    config: AuditConfig,
) -> _Concrete:
    """Look for an output that refutes ``relation`` in Python on a sampled shared input.

    The sampled outputs (the reference's, the survivors') only show a
    disagreement where one of them happens to be in dispute.  A candidate can
    differ from the gold in Python only through rounding that the Real
    abstraction ignores, on outputs nobody returns: ``implies(0.1 * b + 0.2 * b
    == 0.3 * b, result == b - a)`` plus ``implies(not (...), result == -7)``
    "is" the gold for exact reals, and Z3 proves an implication between them,
    but in Python it demands ``-7`` at ``b == 1``.

    So, on each of the first :data:`MAX_DISPUTE_INPUTS` shared inputs (those on
    which the specs judge the reference's output differently first), each
    spec's postconditions are *evaluated in Python as far as the input
    decides them*: every sub-expression that mentions neither ``result`` nor a
    quantifier variable becomes the constant Python computes for it
    (:func:`_folded`), so Python's rounding is what Z3 sees.  Z3 then looks for
    an output that one of these residual conditions allows and the other
    forbids, in the direction that would refute ``relation`` (either direction
    for ``equivalent``).  An output counts only if Python confirms it on the
    unmodified clauses; the first one found is recorded as ``allows_wrong`` or
    ``rejects_right``.  Like the rest of the cross-check this can only take
    credit away, and a query Z3 cannot decide shows nothing.
    """
    allows = relation in ("equivalent", "candidate_implies_gold")
    rejects = relation in ("equivalent", "gold_implies_candidate")
    if concrete.allows_wrong is not None or concrete.rejects_right is not None:
        if relation == "equivalent":
            return concrete  # already refuted
        allows = allows and concrete.allows_wrong is None
        rejects = rejects and concrete.rejects_right is None
    if not (allows or rejects):
        return concrete
    clauses = (*candidate.postconditions, *gold.postconditions)
    if any(clause.expr is None for clause in clauses):  # SMT-LIB: no Python reading
        return concrete
    for sample in concrete.shared_inputs[:MAX_DISPUTE_INPUTS]:
        found = _dispute_on(candidate, gold, sample, config, allows=allows, rejects=rejects)
        if found is None:
            continue
        value, candidate_allows = found
        how = (
            "(an output Z3 found for both specs' postconditions with everything that does "
            "not depend on `result` evaluated in Python on that input)"
        )
        if candidate_allows:
            return replace(
                concrete,
                allows_wrong=(
                    f"on the input {sample} the candidate allows the output "
                    f"{value_repr(value)}, which the gold spec forbids {how}"
                ),
            )
        return replace(
            concrete,
            rejects_right=(
                f"on the input {sample} the candidate forbids the output {value_repr(value)}, "
                f"which the gold spec allows {how}"
            ),
        )
    return concrete


def _dispute_on(
    candidate: SpecIR,
    gold: SpecIR,
    sample: dict[str, JsonValue],
    config: AuditConfig,
    *,
    allows: bool,
    rejects: bool,
) -> tuple[JsonValue, bool] | None:
    """An output in dispute on ``sample`` that Python confirms, and whether the candidate allows it.

    ``allows``: look for one the candidate allows and the gold forbids;
    ``rejects``: the other way round (both: either).
    """
    inputs = cast(dict[str, PyValue], sample)
    try:
        residual_c = [_folded(c.expr, inputs) for c in candidate.postconditions if c.expr]
        residual_g = [_folded(c.expr, inputs) for c in gold.postconditions if c.expr]
        pins = [
            make_symbol(p.name, p.type) == _z3_literal(inputs[p.name], p.type)
            for p in candidate.params
        ]
    except (KeyError, ValueError):  # a value Z3 cannot hold (a character above U+2FFFF, ...)
        return None
    symbols = make_symbols(candidate.params)
    result = make_symbol(RESULT_NAME, candidate.return_type)
    env = {**symbols, RESULT_NAME: result}

    def build(bound: int | None) -> tuple[list[z3.BoolRef], list[z3.ExprRef]]:
        holds: list[list[z3.BoolRef]] = [[], []]
        exact: list[z3.BoolRef] = []
        for side, residual in enumerate((residual_c, residual_g)):
            for expr in residual:
                encoded = encode_expr(expr, env, quantifier_bound=bound)
                holds[side].append(z3.And(encoded.defined, encoded.value))
                exact.append(encoded.exact)
        q_c, q_g = _conjunction(holds[0]), _conjunction(holds[1])
        if allows and rejects:
            dispute = q_c != q_g
        else:
            dispute = z3.And(q_c, z3.Not(q_g)) if allows else z3.And(q_g, z3.Not(q_c))
        return [*pins, dispute, _conjunction(exact)], [result]

    try:
        outcome = search(build, config)
        if outcome.status is not _SAT or outcome.model is None:
            return None
        value = model_values(outcome.model, {RESULT_NAME: result}, config=config)[RESULT_NAME]
    except (CustodesError, ValueError, z3.Z3Exception):
        return None
    if not _conforms(value, candidate.return_type):
        return None
    env_py = {**inputs, RESULT_NAME: cast(PyValue, value)}
    try:
        candidate_ok = all_hold(candidate.postconditions, env_py)
        gold_ok = all_hold(gold.postconditions, env_py)
    except (EvaluationLimitError, ValueError):
        return None
    if candidate_ok == gold_ok or (candidate_ok and not allows) or (gold_ok and not rejects):
        return None
    return value, candidate_ok


def _folded(expr: Expr, inputs: Mapping[str, PyValue]) -> Expr:
    """``expr`` with every sub-expression the input decides replaced by its Python value.

    A sub-expression is decided by the input when it mentions neither
    ``result`` nor a quantifier variable bound around it; it becomes a
    :class:`Const` when Python evaluates it without error to a ``bool``,
    ``int``, finite ``float`` or ``str`` of exactly its type (anything else,
    lists among it, stays as it is).
    """
    return _fold(expr, inputs, frozenset())[0]


def _fold(
    expr: Expr, inputs: Mapping[str, PyValue], bound: frozenset[str]
) -> tuple[Expr, frozenset[str]]:
    """:func:`_folded` of ``expr`` under the quantifier variables ``bound``, and its free names."""
    if isinstance(expr, Const):
        return expr, frozenset()
    free: frozenset[str]
    rebuilt: Expr
    if isinstance(expr, Name):
        rebuilt, free = expr, frozenset({expr.id})
    elif isinstance(expr, Quantifier):
        lo, free_lo = _fold(expr.lo, inputs, bound)
        hi, free_hi = _fold(expr.hi, inputs, bound)
        body, free_body = _fold(expr.body, inputs, bound | {expr.var})
        rebuilt = expr.model_copy(update={"lo": lo, "hi": hi, "body": body})
        free = free_lo | free_hi | (free_body - {expr.var})
    else:
        children = [_fold(child, inputs, bound) for child in direct_children(expr)]
        rebuilt = _with_children(expr, [child for child, _ in children])
        free = frozenset().union(*(names for _, names in children))
    if free & bound or RESULT_NAME in free:
        return rebuilt, free
    try:
        value = evaluate(rebuilt, inputs)
    except EvaluationError:
        return rebuilt, free
    constant = _constant(value, expr.type)
    return (constant, frozenset()) if constant is not None else (rebuilt, free)


def _with_children(expr: Expr, children: Sequence[Expr]) -> Expr:
    """``expr`` with its direct children (in :func:`direct_children` order) replaced."""
    match expr:
        case UnaryOp():
            return expr.model_copy(update={"operand": children[0]})
        case BinOp() | LogicOp():
            return expr.model_copy(update={"left": children[0], "right": children[1]})
        case Compare():
            return expr.model_copy(update={"operands": list(children)})
        case BoolOp():
            return expr.model_copy(update={"values": list(children)})
        case IfExp():
            return expr.model_copy(
                update={"cond": children[0], "body": children[1], "orelse": children[2]}
            )
        case Call():
            return expr.model_copy(update={"args": list(children)})
        case Subscript():
            return expr.model_copy(update={"value": children[0], "index": children[1]})
        case _:
            return expr


def _constant(value: PyValue, t: TypeInfo) -> Const | None:
    """``value`` as a :class:`Const` of type ``t`` if its Python type is exactly ``t``'s."""
    kinds = {
        bool: TypeKind.BOOL,
        int: TypeKind.INT,
        float: TypeKind.REAL,
        str: TypeKind.STR,
    }
    if kinds.get(type(value)) is not t.kind:
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return Const(type=t, value=cast(ConstValue, value))


def _z3_literal(value: PyValue, t: TypeInfo) -> z3.ExprRef:
    """The Z3 term the encoder reads for the Python value ``value`` of type ``t``.

    A ``float`` is read through its ``repr``, as the encoder reads float literals.

    Raises:
        ValueError: for a value Z3 cannot hold or that is not of type ``t``.
    """
    match t.kind:
        case TypeKind.BOOL if isinstance(value, bool):
            return z3.BoolVal(value)
        case TypeKind.INT if isinstance(value, int):
            return z3.IntVal(int(value))
        case TypeKind.REAL if isinstance(value, int):
            return z3.RealVal(int(value))
        case TypeKind.REAL if isinstance(value, float) and math.isfinite(value):
            return z3.RealVal(repr(value))
        case TypeKind.STR if isinstance(value, str):
            return string_val(value)
        case TypeKind.SEQ if isinstance(value, list) and t.elem is not None:
            elem = t.elem
            units = [z3.Unit(_z3_literal(item, elem)) for item in value]
            if not units:
                return z3.Empty(sort_of(t))
            return units[0] if len(units) == 1 else z3.Concat(*units)
    raise ValueError(f"{value_repr(value)} is not a value of type {t}")


def _apply_cross_check(
    concrete: _Concrete,
    pre_equivalent: bool | None,
    relation: PostRelation,
    post_term: Fraction,
    notes: list[str],
) -> tuple[bool | None, PostRelation, Fraction, bool]:
    """Withdraw symbolic semantic credit that Python contradicts; also report a disagreement."""
    if pre_equivalent and concrete.pre_disagreement is not None:
        notes.append(
            "Preconditions: Z3 found them equivalent to the gold's, but in Python "
            f"{concrete.pre_disagreement}; no precondition credit."
        )
        pre_equivalent = False
    contradiction = None
    if relation in ("equivalent", "gold_implies_candidate") and concrete.rejects_right:
        contradiction = concrete.rejects_right
    elif relation in ("equivalent", "candidate_implies_gold") and concrete.allows_wrong:
        contradiction = concrete.allows_wrong
    if contradiction is not None:
        notes.append(
            f"Postconditions: Z3 found the relation `{relation}` for the Real abstraction, but "
            f"in Python {contradiction}; no postcondition credit."
        )
        relation, post_term = "unknown", Fraction(0)
    refuted = concrete.rejects_right is not None or concrete.allows_wrong is not None
    return pre_equivalent, relation, post_term, refuted


# ---------------------------------------------------------------------------
# The mutation kill score term
# ---------------------------------------------------------------------------


def _gold_key(gold: SpecIR, implementation: Implementation, config: AuditConfig) -> str:
    return "\n".join(
        (gold.model_dump_json(), implementation.model_dump_json(), config.model_dump_json())
    )


def _remember_gold_mutations(
    gold: SpecIR, implementation: Implementation, config: AuditConfig, report: MutationReport
) -> None:
    key = _gold_key(gold, implementation, config)
    _GOLD_MUTATIONS[key] = report
    _GOLD_MUTATIONS.move_to_end(key)
    while len(_GOLD_MUTATIONS) > _GOLD_MUTATIONS_SIZE:
        _GOLD_MUTATIONS.popitem(last=False)


def _gold_mutations(
    gold: SpecIR, implementation: Implementation, config: AuditConfig, executor: FunctionExecutor
) -> MutationReport:
    """Engine 2 on the gold spec (memoised: rule 3b needs it for every candidate of a task)."""
    key = _gold_key(gold, implementation, config)
    cached = _GOLD_MUTATIONS.get(key)
    if cached is not None:
        _GOLD_MUTATIONS.move_to_end(key)
        return cached
    report = audit_mutations(
        FunctionUnit(spec=gold, implementation=implementation), config, executor
    )
    _remember_gold_mutations(gold, implementation, config, report)
    return report


def _undecided_by_z3(report: MutationReport, mutant: MutantResult) -> bool:
    """Rule 3a: a mutant of a symbolic audit that ran on samples because Z3 answered unknown."""
    return (
        report.mode is AnalysisMode.SYMBOLIC
        and mutant.mode is AnalysisMode.DYNAMIC
        and (mutant.reason or "").startswith(_Z3_UNKNOWN_FALLBACK)
    )


_UNSEEN = (MutantStatus.EQUIVALENT, MutantStatus.UNDECIDED_OR_EQUIVALENT)
"""Candidate verdicts under which a mutant was not told apart from the reference."""
_SEEN = (MutantStatus.KILLED, MutantStatus.SURVIVED)
"""Gold verdicts under which a mutant was told apart from the reference."""


def _hidden_by_candidate(
    mutant: MutantResult, gold_verdict: MutantResult, candidate: SpecIR
) -> bool:
    """Rule 3b: is there evidence that ``mutant`` deviates only where the candidate says nothing?

    Yes when the candidate's run *proved* it equivalent to the reference on the
    candidate's valid inputs (symbolic ``EQUIVALENT``), or when the input on
    which the gold's run told it apart lies outside the candidate's valid domain
    (checked in Python).  A dynamic ``UNDECIDED_OR_EQUIVALENT`` alone is no such
    evidence: the candidate's samples may simply have missed the difference.
    """
    if mutant.status is MutantStatus.EQUIVALENT:
        return True
    witness = gold_verdict.witness
    if witness is None or not witness.inputs:
        return False
    try:
        return not _accepts(candidate, cast(dict[str, PyValue], witness.inputs))
    except (EvaluationLimitError, ValueError):  # undecidable concretely, or SMT-LIB clauses
        return False


def _mks_term(
    report: MutationReport,
    gold: MutationReport | None,
    candidate: SpecIR,
    *,
    post_equivalent: bool,
    disagreement: bool,
    shared_domain_empty: bool = False,
    notes: list[str],
) -> Fraction:
    """The MKS term in ``[0, 1]`` with rule 3's adjustments (module docstring).

    With ``shared_domain_empty`` (proved) the candidate constrains no input the
    task allows, so its own run is about irrelevant inputs: every mutant the
    gold's run tells apart from the reference counts as a survivor (rule 3b in
    its extreme form) and the gold's ``UNKNOWN`` mutants as unknown.
    """
    gold_verdicts = {(m.mutant_id, m.diff): m for m in gold.mutants} if gold is not None else {}
    killed = survived = unknown = 0
    undecided_by_z3: list[str] = []
    hidden: list[str] = []
    unseen: list[str] = []
    for mutant in report.mutants:
        status = mutant.status
        gold_verdict = gold_verdicts.get((mutant.mutant_id, mutant.diff))
        if shared_domain_empty and gold_verdict is not None:
            if gold_verdict.status in _SEEN:
                survived += 1
                hidden.append(mutant.mutant_id)
            elif gold_verdict.status is MutantStatus.UNKNOWN:
                unknown += 1
        elif status is MutantStatus.SURVIVED:
            survived += 1
        elif status is MutantStatus.UNKNOWN:
            unknown += 1
        elif status in _UNSEEN and gold_verdict is not None and gold_verdict.status in _SEEN:
            if _hidden_by_candidate(mutant, gold_verdict, candidate):
                survived += 1
                hidden.append(mutant.mutant_id)
            else:
                unknown += 1
                unseen.append(mutant.mutant_id)
        elif _undecided_by_z3(report, mutant):
            unknown += 1
            undecided_by_z3.append(mutant.mutant_id)
        elif status is MutantStatus.KILLED:
            killed += 1
    witness = 0 if post_equivalent else 1
    if witness and disagreement:
        survived += 1
    elif witness:
        unknown += 1
    counts = (
        f"Engine 2: {report.killed} killed, {report.survived} survived, {report.unknown} unknown, "
        f"{report.equivalent} equivalent, {report.undecided} undecided-or-equivalent"
    )
    adjustments: list[str] = []
    if undecided_by_z3:
        n = len(undecided_by_z3)
        adjustments.append(
            f"{counted(n, 'mutant')} ({', '.join(undecided_by_z3)}) "
            f"{agree(n, 'was', 'were')} classified on samples only because Z3 answered unknown, "
            f"and the samples did not show {agree(n, 'it', 'them')} to survive: "
            f"{agree(n, 'it counts', 'they count')} as unknown, not killed"
        )
    if hidden and shared_domain_empty:
        adjustments.append(
            f"no input is valid for both specs, so the candidate says nothing about the task's "
            f"inputs: the {counted(len(hidden), 'mutant')} ({', '.join(hidden)}) that the gold "
            "spec's own mutation run tells apart from the reference "
            f"{agree(len(hidden), 'counts as a survivor', 'count as survivors')}"
        )
    elif hidden:
        n = len(hidden)
        adjustments.append(
            f"{counted(n, 'mutant')} ({', '.join(hidden)}) {agree(n, 'behaves', 'behave')} like "
            "the reference on every input the candidate accepts but "
            f"{agree(n, 'is', 'are')} wrong on inputs the gold spec accepts (the gold's own "
            f"mutation run tells {agree(n, 'it', 'them')} apart): "
            f"{agree(n, 'it counts as a survivor', 'they count as survivors')}"
        )
    if unseen:
        n = len(unseen)
        adjustments.append(
            f"{counted(n, 'mutant')} ({', '.join(unseen)}) {agree(n, 'is', 'are')} told apart "
            "from the reference by the gold spec's mutation run but not on the candidate's "
            f"samples, and nothing shows where {agree(n, 'it deviates', 'they deviate')}: "
            f"{agree(n, 'it counts', 'they count')} as unknown"
        )
    if witness:
        adjustments.append(
            "the postconditions are not proved equivalent to the gold's, so the implementation "
            "that returns a disputed output on one shared valid input counts as one more "
            + (
                "survivor (a disagreement was shown)"
                if disagreement
                else "unknown mutant (no proof either way)"
            )
        )
    denominator = killed + survived + unknown
    if denominator == 0:
        notes.append(
            "Mutation kill score: undefined, because no mutant is behaviourally distinct from "
            f"the reference implementation on the candidate's valid inputs ({counts}); it "
            "counts as 1.0."
        )
        return Fraction(1)
    term = Fraction(killed, denominator)
    if unknown:
        adjustments.append(
            "unknown mutants count as survivors, so the term is the lower bound "
            "killed / (killed + survived + unknown) (ADR 0011 §5)"
        )
    if adjustments or survived:
        detail = "; ".join(adjustments)
        notes.append(
            f"Mutation kill score: term {float(term):.4f} = {killed} / ({killed} killed + "
            f"{survived} survived + {unknown} unknown) ({counts})"
            + (f"; {detail}" if detail else "")
            + "."
        )
    return term


# ---------------------------------------------------------------------------
# Semantic equivalence
# ---------------------------------------------------------------------------


class _Semantic:
    """The semantic-equivalence terms: one Engine 3 comparison plus implication checks.

    Both specs are compared through their effective preconditions (rule 4):
    when their ``domain_bounds`` differ, :func:`effective_spec` turns the bounds
    of each into precondition clauses.  The postcondition relation is the one on
    the shared valid domain (SPECS.md §7.2), corrected for the task's inputs
    that the candidate rejects (see :meth:`post`).
    """

    def __init__(
        self, candidate: SpecIR, gold: SpecIR, config: AuditConfig, notes: list[str]
    ) -> None:
        if candidate.meta.domain_bounds != gold.meta.domain_bounds:
            candidate, gold = effective_spec(candidate), effective_spec(gold)
            notes.append(
                "The candidate's domain_bounds differ from the gold's: both are compared through "
                "their effective preconditions (bounds as `lo <= name <= hi` clauses)."
            )
        self._candidate = candidate
        self._gold = gold
        self._config = config
        self._notes = notes
        self._report: EquivalenceReport = check_equivalence(candidate, gold, config)
        self.disagreement_proved = False
        """Z3 showed an output one spec allows and the other forbids on an input the task allows."""
        self.shared_domain_empty = False
        """Z3 proved that no input is valid for both specs."""
        self.pre_equivalent = self._pre_equivalent()

    def _pre_equivalent(self) -> bool | None:
        status = self._report.precondition_status
        if status is _UNSAT:
            return True
        if status is _SAT:
            disagreement = self._report.precondition_disagreement
            if disagreement is not None:
                self._notes.append(
                    f"Preconditions differ from the gold's: on input {disagreement.inputs} the "
                    f"candidate {disagreement.spec_a_verdict.value} and the gold "
                    f"{disagreement.spec_b_verdict.value}."
                )
            else:
                self._notes.append("Preconditions differ from the gold's.")
            return False
        self._notes.append(
            "Preconditions: Z3 could not decide whether they are equivalent to the gold's; "
            "an undecided comparison earns no credit."
        )
        return None

    def post(self) -> tuple[PostRelation, Fraction]:
        """The proved postcondition relation and its credit.

        The relation is first decided on the shared valid domain.  Then, unless
        the preconditions are proved equivalent, an input the gold accepts but
        the candidate rejects, on which the gold forbids some result, makes the
        candidate weaker than the gold on the task's inputs (it allows every
        result there): such a candidate is never ``equivalent`` or
        ``candidate_implies_gold``, and the input counts as a disagreement
        (rule 3c).
        """
        forward = backward = _UNSAT
        status = self._report.postcondition_status
        if status is _UNSAT:
            if not self._shared_domain_nonempty():
                return "unknown", Fraction(0)
        else:
            if status is _SAT:
                self.disagreement_proved = True
                self._note_disagreement()
            else:
                self._notes.append(
                    "Postconditions: Z3 could not decide whether they are equivalent to the "
                    "gold's on the shared domain; only proved implications can earn credit."
                )
            forward = check_implication(self._candidate, self._gold, self._config)
            backward = check_implication(self._gold, self._candidate, self._config)
            if forward is _SAT or backward is _SAT:
                self.disagreement_proved = True
        if self.pre_equivalent is not True and forward is _UNSAT:
            forward = self._excluded_inputs()
        return self._relation(forward, backward, shared_equivalent=status is _UNSAT)

    def _relation(
        self, forward: SolverStatus, backward: SolverStatus, *, shared_equivalent: bool
    ) -> tuple[PostRelation, Fraction]:
        """The relation from the two implication statuses (UNSAT = proved)."""
        if forward is _UNSAT and backward is _UNSAT:
            if not shared_equivalent:
                self._notes.append(
                    "Postconditions: each implies the other on the shared domain, so they are "
                    "equivalent there."
                )
            return "equivalent", WEIGHT_POST
        if forward is _UNSAT:
            self._notes.append(
                "Postconditions: the candidate's imply the gold's on the shared domain "
                "(partial credit 0.15)."
            )
            return "candidate_implies_gold", WEIGHT_POST_PARTIAL
        if backward is _UNSAT:
            self._notes.append(
                "Postconditions: the gold's imply the candidate's on the shared domain, so the "
                "candidate is weaker (partial credit 0.15)."
            )
            return "gold_implies_candidate", WEIGHT_POST_PARTIAL
        if forward is _SAT and backward is _SAT:
            self._notes.append("Postconditions: neither implies the other; no credit.")
            return "none", Fraction(0)
        self._notes.append(
            "Postconditions: no implication could be proved (Z3 answered unknown, or no input "
            "satisfies both preconditions); an undecided relation earns no credit."
        )
        return "unknown", Fraction(0)

    def _shared_domain_nonempty(self) -> bool:
        """Is some input valid for both specs (``D ∧ P_c ∧ P_g`` satisfiable)?

        With equivalent effective preconditions this is the candidate's own
        valid domain, which the validity gate proved satisfiable.  Otherwise a
        query decides it; an UNSAT proves the shared domain empty
        (:attr:`shared_domain_empty`).
        """
        if self.pre_equivalent:
            return True
        outcome = search(
            _shared_domain_query(self._candidate, self._gold), self._config, minimize=False
        )
        if outcome.status is _SAT:
            return True
        self.shared_domain_empty = outcome.status is _UNSAT
        self._notes.append(
            "Postconditions: they agree wherever both preconditions hold, but "
            + (
                "no input satisfies both (the shared domain is empty)"
                if self.shared_domain_empty
                else "Z3 could not decide whether any input satisfies both"
            )
            + "; an equivalence over an empty domain is vacuous and earns no credit."
        )
        return False

    def _excluded_inputs(self) -> SolverStatus:
        """Does the candidate reject a task input on which the gold forbids some result?

        Searches ``D_g ∧ P_g ∧ ¬(D_c ∧ P_c) ∧ ¬Q_g(r)``.  ``SAT`` (with a note and
        a recorded disagreement) means the candidate's postconditions do not
        imply the gold's on the task's inputs; ``UNSAT`` that they do wherever
        they imply them on the shared domain; ``UNKNOWN`` leaves it unproved.
        """
        query = _ExcludedInputQuery(self._candidate, self._gold, self._config)
        outcome = search(query.build, self._config)
        if outcome.status is _SAT:
            self.disagreement_proved = True
            inputs = query.inputs_of(outcome)
            where = f" (e.g. {inputs})" if inputs else ""
            self._notes.append(
                "Postconditions: the candidate's preconditions reject inputs the gold accepts and "
                f"on which the gold forbids some results{where}; the candidate allows every result "
                "there, so on the task's inputs it does not imply the gold."
            )
        elif outcome.status is SolverStatus.UNKNOWN:
            self._notes.append(
                "Postconditions: Z3 could not decide whether the candidate's preconditions reject "
                "inputs on which the gold constrains the result, so the candidate's postconditions "
                "are not credited as implying the gold's."
            )
        return outcome.status

    def _note_disagreement(self) -> None:
        disagreement = self._report.postcondition_disagreement
        if disagreement is None:
            self._notes.append("Postconditions are not equivalent to the gold's.")
            return
        self._notes.append(
            f"Postconditions are not equivalent to the gold's: for input {disagreement.inputs} "
            f"and result {value_repr(disagreement.candidate_output)} the candidate "
            f"{disagreement.spec_a_verdict.value} and the gold {disagreement.spec_b_verdict.value}."
        )


# ---------------------------------------------------------------------------
# Reward-specific Z3 queries (through engines.search, like every engine query)
# ---------------------------------------------------------------------------


def _conjunction(parts: Iterable[z3.BoolRef | bool]) -> z3.BoolRef:
    """``And(parts)`` (``True`` when empty)."""
    kept = [z3.BoolVal(p) if isinstance(p, bool) else p for p in parts]
    return z3.And(*kept) if kept else z3.BoolVal(True)


def _encode_pair(
    candidate: SpecIR, gold: SpecIR, bound: int | None
) -> tuple[SpecEncoding, SpecEncoding]:
    """Both specs encoded with ``bound``, the candidate on the gold's input symbols."""
    enc_gold = encode_spec(gold, quantifier_bound=bound)
    shared = {
        pc.name: enc_gold.inputs[pg.name]
        for pg, pc in zip(gold.params, candidate.params, strict=True)
    }
    return encode_spec(candidate, inputs=shared, quantifier_bound=bound), enc_gold


def _shared_domain_query(candidate: SpecIR, gold: SpecIR) -> QueryBuilder:
    """``D_c ∧ P_c ∧ D_g ∧ P_g`` plus the exactness of both precondition encodings."""

    def build(bound: int | None) -> tuple[list[z3.BoolRef], list[z3.ExprRef]]:
        enc_c, enc_g = _encode_pair(candidate, gold, bound)
        return [
            enc_c.domain,
            enc_g.domain,
            enc_c.precondition(),
            enc_g.precondition(),
            _conjunction(e.exact for e in (*enc_c.pre, *enc_g.pre)),
        ], []

    return build


@dataclass(frozen=True)
class _ExcludedInputQuery:
    """``D_g ∧ P_g ∧ ¬(D_c ∧ P_c) ∧ ¬Q_g(r)`` and how to read a witness's inputs."""

    candidate: SpecIR
    gold: SpecIR
    config: AuditConfig

    def build(self, bound: int | None) -> tuple[list[z3.BoolRef], list[z3.ExprRef]]:
        """The query for quantifier bound ``bound`` (exactness conjoined, ADR 0007)."""
        enc_c, enc_g = _encode_pair(self.candidate, self.gold, bound)
        r = enc_g.result
        constraints = [
            enc_g.domain,
            enc_g.precondition(),
            z3.Not(z3.And(enc_c.domain, enc_c.precondition())),
            z3.Not(enc_g.postcondition(r)),
            enc_g.side_condition(r),
            _conjunction(e.exact for e in enc_c.pre),
        ]
        return constraints, list(enc_g.inputs.values())

    def inputs_of(self, outcome: SearchOutcome) -> dict[str, JsonValue] | None:
        """The witness's input values, or ``None`` if they cannot be read."""
        if outcome.model is None:
            return None
        try:
            return model_values(outcome.model, make_symbols(self.gold.params), config=self.config)
        except (ValueError, z3.Z3Exception):
            return None
