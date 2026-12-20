"""Benchmark task, trap and reward models (SPECS.md §7).

A benchmark suite is a JSON Lines file of :class:`BenchTask` records.  Each task
states a requirement in natural language, the function's :class:`Signature`, a
correct reference implementation, the gold spec and two or three planted
:class:`Trap` specs (vacuous / tautological, weak, subtly inequivalent).  The
models validate everything that can be checked without a solver when a task is
built: the signature parses, every spec parses against it, and the reference
implementation defines the function with exactly that signature.

:class:`RewardBreakdown` is the result of the deterministic RLVR reward
(:func:`custodes.bench.reward.compute_rlvr_reward`); :class:`TaskResult` and
:class:`SuiteReport` are what the benchmark runner (:mod:`custodes.bench.runner`)
produces; :class:`ModelBenchReport` (with :class:`ModelTaskResult` and
:class:`CandidateResult`) is what :func:`custodes.bench.runner.score_model`
produces for LLM-generated candidates (``custodes bench --model``).  All models
are frozen pydantic models that reject unknown fields, so
a record with a typo fails loudly instead of being silently ignored.

This module does not import Z3.
"""

from __future__ import annotations

import ast
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from custodes.errors import CustodesError
from custodes.ir.parser import (
    build_spec,
    params_from_arguments,
    parse_annotation,
    parse_annotation_text,
    parse_signature,
)
from custodes.ir.schema import Param, SpecIR, TypeInfo

__all__ = [
    "POST_CREDIT_VALUES",
    "BenchTask",
    "CandidateResult",
    "Domain",
    "ModelBenchReport",
    "ModelTaskResult",
    "ParamSpec",
    "PostRelation",
    "RewardBreakdown",
    "Signature",
    "SpecSource",
    "SuiteReport",
    "TaskResult",
    "Trap",
    "TrapKind",
    "TrapResult",
]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def _single_printable_line(value: str) -> str:
    """Reject identifiers that are not one line of printable text.

    Identifiers are printed in reports and terminals, so a control character
    (an ANSI escape sequence, a newline, a bidirectional override ...) would let
    a suite file rewrite what the user sees.  ``str.isprintable`` rejects the
    Unicode categories Cc, Cf, Cs, Co, Cn, Zl, Zp and every space but U+0020.
    The offending character is named by code point, never echoed.
    """
    for position, char in enumerate(value):
        if not char.isprintable():
            raise ValueError(
                f"must be a single line of printable text: found the non-printable character "
                f"U+{ord(char):04X} at position {position}"
            )
    return value


_Identifier = Annotated[str, Field(min_length=1), AfterValidator(_single_printable_line)]
"""A non-empty, single-line, printable identifier (``task_id``, ``trap_id``)."""


# ---------------------------------------------------------------------------
# Specs and signatures
# ---------------------------------------------------------------------------


class SpecSource(_Model):
    """A spec as clause texts: Python ``@requires`` / ``@ensures`` expressions.

    Attributes:
        requires: Precondition expressions over the parameters.
        ensures: Postcondition expressions over the parameters and ``result``.
    """

    requires: list[str] = Field(default_factory=list)
    ensures: list[str] = Field(default_factory=list)


class ParamSpec(_Model):
    """One typed parameter of a :class:`Signature`; ``type`` is annotation text (``"list[int]"``)."""

    name: str
    type: str


class Signature(_Model):
    """A function signature: name, typed parameters and return type (annotation texts).

    Validated on construction: the rendered :meth:`text` must parse with
    :func:`custodes.ir.parser.parse_signature` (identifiers, no reserved or
    duplicate parameter names, supported types).
    """

    name: str
    params: list[ParamSpec] = Field(default_factory=list)
    return_type: str

    @model_validator(mode="after")
    def _parses(self) -> Signature:
        try:
            parsed = parse_signature(self.text())
            expected = (self.name, self.to_params(), self.return_type_info())
        except CustodesError as exc:
            message = str(exc)
            if not message.startswith("invalid signature"):  # the parser's own says which
                message = f"invalid signature `{self.text()}`: {message}"
            raise ValueError(message) from None
        if parsed != expected:
            raise ValueError(f"invalid signature `{self.text()}`")
        return self

    def to_params(self) -> list[Param]:
        """The typed parameters (:class:`~custodes.ir.schema.Param`), in order.

        Raises:
            UnsupportedExpressionError: for an unsupported type text.
        """
        return [
            Param(name=p.name, type=parse_annotation_text(p.type, context=f"parameter `{p.name}`"))
            for p in self.params
        ]

    def return_type_info(self) -> TypeInfo:
        """The return type as :class:`~custodes.ir.schema.TypeInfo`.

        Raises:
            UnsupportedExpressionError: for an unsupported type text.
        """
        return parse_annotation_text(self.return_type, context=f"return type of `{self.name}`")

    def text(self) -> str:
        """The signature as Python source, e.g. ``"def withdraw(balance: int, amount: int) -> int"``.

        >>> Signature(name="inc", params=[ParamSpec(name="x", type="int")], return_type="int").text()
        'def inc(x: int) -> int'
        """
        params = ", ".join(f"{p.name}: {p.type}" for p in self.params)
        return f"def {self.name}({params}) -> {self.return_type}"

    def spec_ir(self, source: SpecSource) -> SpecIR:
        """Build the :class:`~custodes.ir.schema.SpecIR` of ``source`` for this signature.

        Raises:
            SpecParseError, UnsupportedExpressionError, SpecTypeError: for a clause
                that does not parse or type-check against this signature.
        """
        return build_spec(
            self.name,
            self.to_params(),
            self.return_type_info(),
            requires=source.requires,
            ensures=source.ensures,
        )


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------


class Domain(StrEnum):
    """The five application domains of the starter suite (SPECS.md §7.1)."""

    FINTECH = "fintech"
    ACCESS_CONTROL = "access_control"
    SCHEDULING = "scheduling"
    ALGORITHMS = "algorithms"
    DATA_VALIDATION = "data_validation"


class TrapKind(StrEnum):
    """How a planted trap spec is flawed, and therefore how it must score.

    ``VACUOUS`` (no valid input, or no acceptable output) and ``TAUTOLOGICAL``
    (every output acceptable) traps must fail the validity gate (reward 0.0);
    ``WEAK`` (under-specified) and ``INEQUIVALENT`` (subtly different from the
    gold spec) traps must score strictly below 0.85.
    """

    VACUOUS = "vacuous"
    TAUTOLOGICAL = "tautological"
    WEAK = "weak"
    INEQUIVALENT = "inequivalent"

    @property
    def must_be_gated(self) -> bool:
        """True for the kinds the validity gate must reject (reward exactly 0.0)."""
        return self in (TrapKind.VACUOUS, TrapKind.TAUTOLOGICAL)


class Trap(_Model):
    """A planted flawed spec for a task."""

    trap_id: _Identifier
    kind: TrapKind
    description: str
    spec: SpecSource


class BenchTask(_Model):
    """One benchmark task (SPECS.md §7.1).

    Validated on construction, without a solver: ``task_id`` and every
    ``trap_id`` are single lines of printable text; the signature parses; the
    gold spec and every trap spec parse against it; trap ids are unique; and
    ``reference_impl`` is a module that defines ``signature.name`` exactly once
    at module level, as a plain ``def`` whose parameters and return annotation
    match the signature.  Whether the specs mean what they should is the
    runner's job (``custodes bench --evaluate-traps``).
    """

    task_id: _Identifier
    domain: Domain
    requirement_nl: str = Field(min_length=1)
    signature: Signature
    reference_impl: str
    gold_spec: SpecSource
    traps: list[Trap] = Field(min_length=2, max_length=3)

    @field_validator("reference_impl")
    @classmethod
    def _parses_as_python(cls, source: str) -> str:
        try:
            ast.parse(source)
        except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
            raise ValueError(f"reference_impl is not valid Python: {exc}") from None
        return source

    @model_validator(mode="after")
    def _consistent(self) -> BenchTask:
        self._check_reference_impl()
        try:
            self.gold_ir()
        except CustodesError as exc:
            raise ValueError(f"gold_spec does not parse: {exc}") from None
        seen: set[str] = set()
        for trap in self.traps:
            if trap.trap_id in seen:
                raise ValueError(f"duplicate trap_id `{trap.trap_id}`")
            seen.add(trap.trap_id)
            try:
                self.trap_ir(trap)
            except CustodesError as exc:
                raise ValueError(f"trap `{trap.trap_id}` does not parse: {exc}") from None
        return self

    def _check_reference_impl(self) -> None:
        """The reference implementation defines the signature's function exactly once."""
        name = self.signature.name
        tree = ast.parse(self.reference_impl)
        definitions = [
            stmt
            for stmt in tree.body
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name == name
        ]
        if len(definitions) != 1:
            raise ValueError(
                f"reference_impl must define `{name}` exactly once at module level "
                f"(found {len(definitions)} definitions)"
            )
        fn = definitions[0]
        if not isinstance(fn, ast.FunctionDef):
            raise ValueError(f"reference_impl: `{name}` must be a plain `def`, not `async def`")
        try:
            params = params_from_arguments(fn.args, function_name=name)
            return_type = parse_annotation(fn.returns, context=f"return type of `{name}`")
        except CustodesError as exc:
            raise ValueError(f"reference_impl: {exc}") from None
        if params != self.signature.to_params() or return_type != self.signature.return_type_info():
            found = ", ".join(f"{p.name}: {p.type}" for p in params)
            raise ValueError(
                f"reference_impl: `def {name}({found}) -> {return_type}` does not match the "
                f"signature `{self.signature.text()}`"
            )

    def gold_ir(self) -> SpecIR:
        """The gold spec as :class:`~custodes.ir.schema.SpecIR`."""
        return self.signature.spec_ir(self.gold_spec)

    def trap_ir(self, trap: Trap) -> SpecIR:
        """A trap's spec as :class:`~custodes.ir.schema.SpecIR`."""
        return self.signature.spec_ir(trap.spec)


# ---------------------------------------------------------------------------
# Rewards
# ---------------------------------------------------------------------------

PostRelation = Literal[
    "equivalent", "candidate_implies_gold", "gold_implies_candidate", "none", "unknown"
]
"""What was proved about the candidate's postconditions relative to the gold's.

``equivalent``: equivalent on the shared valid domain; ``candidate_implies_gold``
(the candidate is at least as strong) / ``gold_implies_candidate`` (the
candidate is weaker): a proved one-way implication on a non-empty shared
domain; ``none``: Z3 refuted both implications; ``unknown``: nothing could be
proved (a query was undecided, the shared domain is empty, or the comparison
did not run because the validity gate failed).
"""

POST_CREDIT_VALUES: tuple[float, ...] = (0.0, 0.15, 0.3)
"""The only values :attr:`RewardBreakdown.post_credit` can take."""


class RewardBreakdown(_Model):
    """The RLVR reward of one candidate spec and how it was made (SPECS.md §7.2).

    ``total_reward = 0.20 · impl_consistency + mks_component
    + (0.20 if pre_equivalent else 0) + post_credit``, summed exactly (no float
    rounding), or ``0.0`` when the validity gate fails.

    Attributes:
        validity_gate_passed: The candidate has the gold's signature and Engine 1
            decided all three hard-gate checks without a finding.
        gate_failure: Why the gate failed: a hard-gate finding kind
            (``VACUOUS_PRECONDITION``, ``UNSATISFIABLE_SPEC``,
            ``TAUTOLOGICAL_POSTCONDITION``), ``UNDECIDED_GATE_CHECK: <checks>``,
            ``SIGNATURE_MISMATCH``, ``UNSUPPORTED_SPEC`` or ``SPEC_PARSE_ERROR``;
            ``None`` when it passed.
        impl_consistency: ``1.0`` iff Engine 4 verified the reference
            implementation against the candidate (proven or bounded).
        mks: Engine 2's mutation kill score ``killed / (killed + survived)``, or
            ``None`` when undefined (or not computed).
        mks_component: The weighted MKS term ``0.30 · m`` that entered the total,
            where ``m`` is the MKS, its lower bound when some mutants were
            undecided, or ``1.0`` when no mutant was behaviourally distinct.
        pre_equivalent: Whether the preconditions are SMT-equivalent to the
            gold's; ``None`` when undecided or not computed.
        post_credit: ``0.30`` (equivalent postconditions), ``0.15`` (a one-way
            implication) or ``0.0``.
        post_relation: What was proved about the postconditions
            (:data:`PostRelation`).
        total_reward: The reward in ``[0, 1]``.
        notes: Human-readable explanations of every non-obvious decision.
    """

    validity_gate_passed: bool
    gate_failure: str | None = None
    impl_consistency: float = Field(default=0.0, ge=0.0, le=1.0)
    mks: float | None = Field(default=None, ge=0.0, le=1.0)
    mks_component: float = Field(default=0.0, ge=0.0, le=0.3)
    pre_equivalent: bool | None = None
    post_credit: float = 0.0
    post_relation: PostRelation = "unknown"
    total_reward: float = Field(ge=0.0, le=1.0)
    notes: list[str] = Field(default_factory=list)

    @field_validator("post_credit")
    @classmethod
    def _known_credit(cls, value: float) -> float:
        if value not in POST_CREDIT_VALUES:
            raise ValueError(f"post_credit must be one of {POST_CREDIT_VALUES}, got {value}")
        return value

    @model_validator(mode="after")
    def _gate_consistent(self) -> RewardBreakdown:
        if self.validity_gate_passed == (self.gate_failure is not None):
            raise ValueError("gate_failure must be set exactly when the validity gate failed")
        if not self.validity_gate_passed and self.total_reward != 0.0:
            raise ValueError("a candidate that fails the validity gate scores 0.0")
        return self


# ---------------------------------------------------------------------------
# Runner results
# ---------------------------------------------------------------------------


class TrapResult(_Model):
    """How one planted trap scored.

    ``caught`` is true when the trap scored as its kind requires: exactly
    ``0.0`` for vacuous/tautological traps, strictly below
    :data:`custodes.bench.runner.TRAP_REWARD_THRESHOLD` (0.85) for weak and
    inequivalent ones.
    """

    trap_id: str
    kind: TrapKind
    reward: RewardBreakdown
    caught: bool


class TaskResult(_Model):
    """The benchmark outcome of one task: the gold spec's reward and every trap's.

    ``gold`` is ``None`` (and ``error`` set) when the task could not be
    evaluated at all; ``traps`` is empty when traps were not evaluated.
    ``elapsed_s`` is wall-clock time and the only non-deterministic field.
    """

    task_id: str
    domain: Domain
    gold: RewardBreakdown | None = None
    traps: list[TrapResult] = Field(default_factory=list)
    error: str | None = None
    elapsed_s: float = 0.0

    @property
    def gold_passed(self) -> bool:
        """True when the gold spec scored exactly 1.0."""
        return self.gold is not None and self.gold.total_reward == 1.0

    @property
    def traps_caught(self) -> int:
        """Number of traps that scored as their kind requires."""
        return sum(1 for trap in self.traps if trap.caught)


class SuiteReport(_Model):
    """Results and metrics of one benchmark run.

    Attributes:
        suite: Suite name (e.g. ``"starter"``).
        evaluate_traps: Whether the traps were scored.
        tasks: One result per task, in suite order.
        domain_mean_reward: Mean gold reward per domain (a task that could not be
            evaluated counts as 0.0), keyed by :class:`Domain` value.
        gold_pass_rate: Fraction of tasks whose gold spec scored exactly 1.0.
        trap_catch_rate: Fraction of traps caught; ``None`` without traps.
        traps_total: Number of traps scored.
        traps_caught: Number of traps caught.
        wall_time_s: Wall-clock duration of the run.
    """

    suite: str
    evaluate_traps: bool
    tasks: list[TaskResult] = Field(default_factory=list)
    domain_mean_reward: dict[str, float] = Field(default_factory=dict)
    gold_pass_rate: float = Field(ge=0.0, le=1.0)
    trap_catch_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    traps_total: int = Field(default=0, ge=0)
    traps_caught: int = Field(default=0, ge=0)
    wall_time_s: float = 0.0

    @property
    def failure_reasons(self) -> list[str]:
        """Why the run does not pass, one sentence per failing task or trap; empty if it does."""
        reasons: list[str] = []
        for task in self.tasks:
            if task.error is not None:
                reasons.append(f"`{task.task_id}`: could not be evaluated: {task.error}")
            elif not task.gold_passed:
                total = task.gold.total_reward if task.gold is not None else 0.0
                reasons.append(f"`{task.task_id}`: the gold spec scored {total:.4f}, not 1.0")
            for trap in task.traps:
                if not trap.caught:
                    wanted = "0.0" if trap.kind.must_be_gated else "below 0.85"
                    reasons.append(
                        f"`{task.task_id}`: {trap.kind.value} trap `{trap.trap_id}` scored "
                        f"{trap.reward.total_reward:.4f}, not {wanted}"
                    )
        return reasons

    @property
    def passed(self) -> bool:
        """True when every gold spec scored 1.0 and every evaluated trap was caught."""
        return bool(self.tasks) and not self.failure_reasons


# ---------------------------------------------------------------------------
# LLM-generated candidates (``custodes bench --model``)
# ---------------------------------------------------------------------------


class CandidateResult(_Model):
    """One LLM-generated candidate spec of ``custodes bench --model`` and its RLVR reward.

    Attributes:
        index: Position of the sample in the generator's output for its task (0-based).
        requires: The candidate's precondition clauses, as generated.
        ensures: The candidate's postcondition clauses, as generated.
        generation_error: Why the generator could not produce a usable spec
            (``GeneratedSpec.error``); such a sample scores ``0.0`` with
            ``gate_failure`` ``GENERATION_ERROR``.
        reward: The reward against the task's gold spec
            (:func:`~custodes.bench.runner.score_candidates`).
    """

    index: int
    requires: list[str] = Field(default_factory=list)
    ensures: list[str] = Field(default_factory=list)
    generation_error: str | None = None
    reward: RewardBreakdown


class ModelTaskResult(_Model):
    """The candidates generated for one benchmark task and their mean reward.

    ``error`` is set (and ``candidates`` empty, ``mean_reward`` ``0.0``) when the
    task could not be scored at all: the generator failed after its retries
    (``LLMUnavailableError``) or the sandbox could not start.  ``elapsed_s`` is
    the wall-clock scoring time, the only non-deterministic field.
    """

    task_id: str
    domain: Domain
    candidates: list[CandidateResult] = Field(default_factory=list)
    mean_reward: float = Field(ge=0.0, le=1.0)
    error: str | None = None
    elapsed_s: float = 0.0


class ModelBenchReport(_Model):
    """The result of ``custodes bench --model M --samples K``.

    Attributes:
        suite: Suite name.
        model: The generator's model name.
        samples: Candidates requested per task.
        tasks: One result per task, in suite order.
        mean_reward: Mean of the tasks' mean rewards (a task that could not be
            scored counts as ``0.0``).
        domain_mean_reward: The same mean per :class:`Domain`.
        wall_time_s: Wall-clock duration of generation and scoring.
    """

    suite: str
    model: str
    samples: int = Field(ge=1)
    tasks: list[ModelTaskResult] = Field(default_factory=list)
    mean_reward: float = Field(ge=0.0, le=1.0)
    domain_mean_reward: dict[str, float] = Field(default_factory=dict)
    wall_time_s: float = 0.0

    @property
    def failed_tasks(self) -> list[ModelTaskResult]:
        """The tasks that could not be scored (``error`` set)."""
        return [task for task in self.tasks if task.error is not None]
