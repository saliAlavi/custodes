"""Result and report models shared by every engine and every output format.

These are plain, immutable pydantic models with no behaviour beyond small
derived properties, so engines can build them and the terminal, JSON, SARIF and
MCP front ends can render them without knowing how they were computed.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from enum import StrEnum
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from custodes.ir.module_scope import ContractLibrary
from custodes.runtime.capabilities import ProcessCleanup, SandboxCapabilities, SandboxMode

# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class Severity(StrEnum):
    """How serious a finding is.  ``CRITICAL`` findings fail ``custodes audit``.

    ``HIGH`` is used only by ``custodes audit-tests`` (ADR 0022 §3), whose gate fails on
    findings at or above its ``fail_on`` severity (``HIGH`` by default).
    """

    CRITICAL = "critical"
    HIGH = "high"
    WARNING = "warning"
    INFO = "info"


SPEC_AUDIT_SEVERITIES: Final[tuple[Severity, ...]] = (
    Severity.CRITICAL,
    Severity.WARNING,
    Severity.INFO,
)
"""The severities a spec audit (``custodes audit``) can report, most serious first."""

SEVERITY_RANK: Final[dict[Severity, int]] = {
    Severity.CRITICAL: 3,
    Severity.HIGH: 2,
    Severity.WARNING: 1,
    Severity.INFO: 0,
}
"""How serious each severity is: a larger rank is more serious."""


def at_least(severity: Severity, threshold: Severity) -> bool:
    """Whether ``severity`` is as serious as ``threshold`` or more.

    >>> at_least(Severity.CRITICAL, Severity.HIGH), at_least(Severity.WARNING, Severity.HIGH)
    (True, False)
    """
    return SEVERITY_RANK[severity] >= SEVERITY_RANK[threshold]


class SolverStatus(StrEnum):
    """Three-valued outcome of one SMT query.  ``UNKNOWN`` is never reported as a pass."""

    SAT = "sat"
    UNSAT = "unsat"
    UNKNOWN = "unknown"


class FindingKind(StrEnum):
    """Stable identifiers for every kind of finding (also used as SARIF rule ids)."""

    # Engine 1 — vacuity, consistency and tightness
    VACUOUS_PRECONDITION = "VACUOUS_PRECONDITION"
    UNSATISFIABLE_SPEC = "UNSATISFIABLE_SPEC"
    TAUTOLOGICAL_POSTCONDITION = "TAUTOLOGICAL_POSTCONDITION"
    REDUNDANT_CLAUSE = "REDUNDANT_CLAUSE"
    UNDERSPECIFIED_OUTPUT = "UNDERSPECIFIED_OUTPUT"
    PARTIAL_CLAUSE = "PARTIAL_CLAUSE"
    # Engine 2 — mutation
    WEAK_SPEC = "WEAK_SPEC"
    # Engine 3 — equivalence
    PRECONDITION_DISAGREEMENT = "PRECONDITION_DISAGREEMENT"
    POSTCONDITION_DISAGREEMENT = "POSTCONDITION_DISAGREEMENT"
    # Engine 4 — implementation
    IMPL_VIOLATION = "IMPL_VIOLATION"
    IMPL_UNVERIFIED = "IMPL_UNVERIFIED"
    PROOF_CONTRADICTED = "PROOF_CONTRADICTED"
    PROOF_UNCHECKED = "PROOF_UNCHECKED"
    # Cross-cutting
    SOLVER_UNKNOWN = "SOLVER_UNKNOWN"
    UNSUPPORTED_SPEC = "UNSUPPORTED_SPEC"
    SYMBOLIC_FALLBACK = "SYMBOLIC_FALLBACK"
    FLOAT_ABSTRACTION = "FLOAT_ABSTRACTION"
    STRING_ABSTRACTION = "STRING_ABSTRACTION"
    WITNESS_REPLAY_MISMATCH = "WITNESS_REPLAY_MISMATCH"
    # custodes audit-tests (ADR 0022): static checks of test code
    NO_ASSERTIONS = "NO_ASSERTIONS"
    TAUTOLOGICAL_ASSERTION = "TAUTOLOGICAL_ASSERTION"
    BROAD_EXCEPTION_SWALLOW = "BROAD_EXCEPTION_SWALLOW"
    OVER_MOCKED_TEST = "OVER_MOCKED_TEST"
    TRIVIAL_HYPOTHESIS_ASSUME = "TRIVIAL_HYPOTHESIS_ASSUME"
    # custodes audit-tests: mutation testing of the code under test
    WEAK_TEST_SUITE = "WEAK_TEST_SUITE"


TEST_AUDIT_KINDS: Final = frozenset(
    {
        FindingKind.NO_ASSERTIONS,
        FindingKind.TAUTOLOGICAL_ASSERTION,
        FindingKind.BROAD_EXCEPTION_SWALLOW,
        FindingKind.OVER_MOCKED_TEST,
        FindingKind.TRIVIAL_HYPOTHESIS_ASSUME,
        FindingKind.WEAK_TEST_SUITE,
    }
)
"""The finding kinds only ``custodes audit-tests`` reports (ADR 0022)."""


class AnalysisMode(StrEnum):
    """How an engine reached its verdict."""

    SYMBOLIC = "symbolic"
    DYNAMIC = "dynamic"


class MutationOperator(StrEnum):
    """Mutation operator families (Engine 2)."""

    ARITHMETIC = "arithmetic"
    RELATIONAL = "relational"
    CONSTANT = "constant"
    BRANCH = "branch"
    BOOLEAN = "boolean"
    RETURN = "return"


class MutantStatus(StrEnum):
    """Classification of one mutant.

    ``EQUIVALENT`` and ``UNDECIDED_OR_EQUIVALENT`` are excluded from the MKS
    denominator; ``UNKNOWN`` (solver timeout with no dynamic resolution) is
    excluded and reported separately.
    """

    KILLED = "killed"
    SURVIVED = "survived"
    EQUIVALENT = "equivalent"
    UNDECIDED_OR_EQUIVALENT = "undecided_or_equivalent"
    UNKNOWN = "unknown"


class VerificationStatus(StrEnum):
    """Outcome of Engine 4."""

    VERIFIED_PROVEN = "verified_proven"
    VERIFIED_BOUNDED = "verified_bounded"
    VIOLATED = "violated"
    UNKNOWN = "unknown"
    NOT_APPLICABLE = "not_applicable"


class EquivalenceStatus(StrEnum):
    """Outcome of Engine 3 for one pair of specs."""

    EQUIVALENT = "equivalent"
    INEQUIVALENT = "inequivalent"
    UNKNOWN = "unknown"


class Verdict(StrEnum):
    """How one spec treats a witness: an input (ACCEPTS/REJECTS) or an output (ALLOWS/FORBIDS)."""

    ACCEPTS = "ACCEPTS"
    REJECTS = "REJECTS"
    ALLOWS = "ALLOWS"
    FORBIDS = "FORBIDS"


# ---------------------------------------------------------------------------
# Building blocks
# ---------------------------------------------------------------------------


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class SourceLocation(_Model):
    """Where a finding points (1-based line, 1-based column for SARIF)."""

    path: str | None = None
    line: int | None = None
    column: int | None = None
    end_line: int | None = None


class Witness(_Model):
    """A concrete model extracted from Z3 or from dynamic execution.

    Attributes:
        inputs: Parameter name -> value.
        outputs: Labelled output values, e.g. ``{"result": 5}``,
            ``{"r1": 0, "r2": 1}`` or ``{"reference": 3, "mutant": 4}``.
        note: Free-text explanation (e.g. "reference raised ZeroDivisionError").
        replayed: ``True`` if the witness was re-executed concretely.
        replay_matches: Whether concrete execution agreed with the symbolic model.
        not_returned: Labels of ``outputs`` whose program did not return a
            value on this input, with why: ``"raises"`` (an exception, a
            failed ``assert``, no value of the declared type) or ``"timeout"``
            (the per-call time limit).  Their ``outputs`` entry is that same
            marker text (Engine 2's :data:`~custodes.engines.mutation.OUTPUT_RAISES`
            / ``OUTPUT_TIMEOUT``); this field is what tells the marker from a
            ``str`` function that returned the text ``"raises"``.
    """

    inputs: dict[str, JsonValue] = Field(default_factory=dict)
    outputs: dict[str, JsonValue] = Field(default_factory=dict)
    note: str | None = None
    replayed: bool = False
    replay_matches: bool | None = None
    not_returned: dict[str, Literal["raises", "timeout"]] = Field(default_factory=dict)

    def output_text(self, label: str, show: Callable[[JsonValue], str] | None = None) -> str:
        """The output ``label`` for display: ``<raises>``/``<timeout>`` when its program did
        not return, else ``show(value)`` (default :func:`value_repr`).

        >>> Witness(outputs={"r": "raises"}, not_returned={"r": "raises"}).output_text("r")
        '<raises>'
        >>> Witness(outputs={"r": "raises"}).output_text("r")
        "'raises'"
        """
        marker = self.not_returned.get(label)
        if marker is not None:
            return f"<{marker}>"
        return (show or value_repr)(self.outputs[label])


# ---------------------------------------------------------------------------
# Showing report values as text
# ---------------------------------------------------------------------------

_LOG10_2_NUMERATOR: Final = 30102999566
_LOG10_2_DENOMINATOR: Final = 100000000000
"""``log10(2)``, rounded down to 11 digits (a lower bound, so digit counts start low)."""

_EXACT_DIGITS_MAX_BITS: Final = 1 << 20
"""Ints up to this many bits get an exact digit count; larger ones an estimate ("about")."""


def score_texts(score: float, threshold: float) -> tuple[str, str]:
    """``score`` and ``threshold`` as text that compares as the numbers do.

    The threshold is written with two decimals when that is exact (``0.85``),
    else as configured (``0.504``).  The score gets two decimals, and more when
    two would make a score below the threshold look like it meets it (``0.846``
    for ``11/13`` against ``0.85``, never "0.85 is below the threshold 0.85"),
    or a score that meets it look below it.

    >>> score_texts(11 / 13, 0.85)
    ('0.846', '0.85')
    >>> score_texts(0.5, 0.504)
    ('0.50', '0.504')
    >>> score_texts(0.9, 0.85)
    ('0.90', '0.85')
    """
    limit = f"{threshold:.2f}"
    if float(limit) != threshold:
        limit = repr(threshold)
    below = score < threshold
    text = f"{score:.2f}"
    for digits in range(3, 18):
        if (float(text) < threshold) == below:
            break
        text = f"{score:.{digits}f}"
    return text, limit


def int_too_long(value: int) -> bool:
    """Whether Python refuses to convert ``value`` to decimal text.

    ``str``/``repr``/``json.dumps`` of an ``int`` with more than
    ``sys.get_int_max_str_digits()`` decimal digits (4300 by default) raise
    ``ValueError``.  Implementations can return such numbers (a factorial, a big
    power), and dynamic witnesses keep them exactly; every text output must show
    them with :func:`value_repr` instead.

    >>> int_too_long(10**4299), int_too_long(10**5000)
    (False, True)
    """
    limit = sys.get_int_max_str_digits()
    magnitude = abs(value)
    # Below 2**(3 * limit) < 10**limit no power of ten needs to be computed.
    return bool(limit) and magnitude.bit_length() > 3 * limit and magnitude >= 10**limit


def agree(count: int, singular: str, plural: str) -> str:
    """The form of a word or phrase that agrees in number with ``count``.

    >>> agree(1, "input was", "inputs were"), agree(2, "input was", "inputs were")
    ('input was', 'inputs were')
    """
    return singular if count == 1 else plural


def counted(count: int, singular: str, plural: str | None = None) -> str:
    """``count`` followed by the form of the noun (phrase) that agrees with it.

    ``plural`` defaults to ``singular + "s"``.

    >>> counted(1, "mutant"), counted(0, "mutant"), counted(2, "sampled input was", "sampled inputs were")
    ('1 mutant', '0 mutants', '2 sampled inputs were')
    """
    return f"{count} {agree(count, singular, plural if plural is not None else singular + 's')}"


def value_repr(value: object) -> str:
    """``repr(value)`` for a witness or result value, safe for integers too long to print.

    An ``int`` that Python refuses to convert to text (:func:`int_too_long`) is
    written ``<int with N decimal digits>`` (``-<int ...>`` when negative; ``about
    N`` for numbers of more than a million bits), also inside lists, tuples and
    dicts.  Every other value is exactly ``repr(value)``.  Engines use this in
    messages, and the terminal, JSON and SARIF outputs for witness values.

    >>> value_repr([1, "a", None])
    "[1, 'a', None]"
    >>> value_repr(-(10**5000))
    '-<int with 5001 decimal digits>'
    """
    try:
        return repr(value)
    except ValueError:
        if isinstance(value, int) and not isinstance(value, bool):
            return _long_int_text(value)
        if isinstance(value, list):
            return "[" + ", ".join(value_repr(item) for item in value) + "]"
        if isinstance(value, tuple):
            inner = ", ".join(value_repr(item) for item in value)
            return f"({inner},)" if len(value) == 1 else f"({inner})"
        if isinstance(value, dict):
            pairs = (f"{value_repr(key)}: {value_repr(item)}" for key, item in value.items())
            return "{" + ", ".join(pairs) + "}"
        raise


def _long_int_text(value: int) -> str:
    """``<int with N decimal digits>`` for an int too long to convert to text."""
    sign = "-" if value < 0 else ""
    magnitude = abs(value)
    bits = magnitude.bit_length()
    # floor((bits - 1) * log10 2) + 1 <= digits <= floor(bits * log10 2) + 1
    digits = (bits - 1) * _LOG10_2_NUMERATOR // _LOG10_2_DENOMINATOR + 1
    if bits > _EXACT_DIGITS_MAX_BITS:
        return f"{sign}<int with about {digits} decimal digits>"
    power = 10**digits
    while power <= magnitude:
        digits += 1
        power *= 10
    return f"{sign}<int with {digits} decimal digits>"


class Finding(_Model):
    """One issue (or notable fact) about one function."""

    kind: FindingKind
    severity: Severity
    function: str
    message: str
    clause: str | None = None
    location: SourceLocation | None = None
    witness: Witness | None = None
    solver_status: SolverStatus | None = None
    details: dict[str, JsonValue] = Field(default_factory=dict)


class CheckOutcome(_Model):
    """The raw result of one named SMT check (kept for transparency)."""

    name: str
    status: SolverStatus
    elapsed_ms: float = 0.0
    clause: str | None = None


# ---------------------------------------------------------------------------
# Engine reports
# ---------------------------------------------------------------------------


HARD_GATE_CHECKS: Final[tuple[str, ...]] = (
    "vacuous_precondition",
    "unsatisfiable_spec",
    "tautological_postcondition",
)
"""Names (in :attr:`VacuityReport.checks`) of the Engine 1 checks behind the hard gate.

A spec passes the CI gate only if each of these checks that ran was decided
(ADR 0009): an ``UNKNOWN`` outcome is not a pass.
"""


class VacuityReport(_Model):
    """Engine 1 result for one function."""

    function: str
    checks: list[CheckOutcome] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    halted_early: bool = False

    @property
    def gate_failure(self) -> FindingKind | None:
        """The first hard-gate finding (vacuous / unsatisfiable / tautological), if any."""
        gate = {
            FindingKind.VACUOUS_PRECONDITION,
            FindingKind.UNSATISFIABLE_SPEC,
            FindingKind.TAUTOLOGICAL_POSTCONDITION,
        }
        return next((f.kind for f in self.findings if f.kind in gate), None)

    @property
    def gate_undecided(self) -> list[str]:
        """Names of hard-gate checks (:data:`HARD_GATE_CHECKS`) whose outcome was ``UNKNOWN``."""
        return [
            c.name
            for c in self.checks
            if c.name in HARD_GATE_CHECKS and c.status is SolverStatus.UNKNOWN
        ]


class MutantResult(_Model):
    """One mutant and how the spec fared against it.

    ``reason`` says why the mutant was classified dynamically inside a symbolic
    audit (e.g. Z3 answered unknown) and why an ``UNKNOWN`` or
    ``UNDECIDED_OR_EQUIVALENT`` verdict is not a decision (e.g. the mutant's
    module could not be loaded); it is ``None`` for a plain symbolic verdict and
    for dynamic verdicts backed by a witness.
    """

    mutant_id: str
    operator: MutationOperator
    description: str
    line: int | None = None
    original: str
    mutated: str
    diff: str
    status: MutantStatus
    mode: AnalysisMode
    witness: Witness | None = None
    reason: str | None = None


class MutationReport(_Model):
    """Engine 2 result for one function.

    ``mks`` is ``killed / (killed + survived)`` (SPECS.md §6); it is ``None`` when
    that denominator is zero (no behaviourally distinct mutant was found).
    ``UNKNOWN`` mutants are in neither count; :attr:`mks_lower_bound` is the score
    if every one of them survived, which the CI verdict uses (ADR 0011).
    """

    function: str
    mode: AnalysisMode
    fallback_reason: str | None = None
    total_candidates: int = 0
    evaluated: int = 0
    killed: int = 0
    survived: int = 0
    equivalent: int = 0
    undecided: int = 0
    unknown: int = 0
    samples: int = 0
    mks: float | None = None
    threshold: float = 0.85
    mutants: list[MutantResult] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)

    @property
    def mks_lower_bound(self) -> float | None:
        """``killed / (killed + survived + unknown)``: the kill score if every ``UNKNOWN`` mutant
        survived; ``None`` when that denominator is zero.

        Equal to :attr:`mks` when no mutant is ``UNKNOWN``.

        >>> MutationReport(function="f", mode="symbolic", killed=8, unknown=2).mks_lower_bound
        0.8
        """
        decided_or_unknown = self.killed + self.survived + self.unknown
        return self.killed / decided_or_unknown if decided_or_unknown else None

    @property
    def passes(self) -> bool:
        """True when MKS is undefined or meets the threshold."""
        return self.mks is None or self.mks >= self.threshold


class VerificationReport(_Model):
    """Engine 4 result for one function.

    Dynamic-mode sample counts: ``samples_tested`` counts conclusive samples
    (for ``VIOLATED``: all executed samples); ``samples_not_run`` counts samples
    the sandbox did not run to completion (``runtime.base.is_not_run``);
    ``samples_inconclusive`` counts samples whose postconditions could not be
    evaluated concretely (``EvaluationLimitError`` or an SMT-LIB clause).  The
    last two are neither violations nor evidence.

    ``cross_check_samples`` is set for a symbolic ``VERIFIED_PROVEN`` only: the
    conclusive sampled valid inputs on which running the implementation agreed
    with the proof (``0`` when the cross-check could not run, which a
    ``PROOF_UNCHECKED`` INFO finding explains).  A proof that a sample
    contradicts is ``VIOLATED`` in mode ``DYNAMIC`` instead, with a
    ``PROOF_CONTRADICTED`` WARNING.
    """

    function: str
    status: VerificationStatus
    mode: AnalysisMode | None = None
    fallback_reason: str | None = None
    samples_tested: int = 0
    samples_not_run: int = 0
    samples_inconclusive: int = 0
    cross_check_samples: int = 0
    counterexample: Witness | None = None
    failing_clauses: list[str] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)

    @property
    def verified(self) -> bool:
        """True for ``VERIFIED_PROVEN`` and ``VERIFIED_BOUNDED``."""
        return self.status in (
            VerificationStatus.VERIFIED_PROVEN,
            VerificationStatus.VERIFIED_BOUNDED,
        )


class Disagreement(_Model):
    """A concrete point where two specs disagree.

    For ``precondition`` disagreements ``candidate_output`` is ``None`` and the
    verdicts are ACCEPTS/REJECTS; for ``postcondition`` disagreements they are
    ALLOWS/FORBIDS for ``candidate_output``.
    """

    kind: Literal["precondition", "postcondition"]
    inputs: dict[str, JsonValue]
    candidate_output: JsonValue = None
    spec_a_verdict: Verdict
    spec_b_verdict: Verdict


class EquivalenceReport(_Model):
    """Engine 3 result for one pair of specs."""

    spec_a: str
    spec_b: str
    status: EquivalenceStatus
    precondition_status: SolverStatus
    postcondition_status: SolverStatus
    precondition_disagreement: Disagreement | None = None
    postcondition_disagreement: Disagreement | None = None
    findings: list[Finding] = Field(default_factory=list)


class DisambiguationQuestion(_Model):
    """A concrete yes/no question that separates two clusters of candidate specs."""

    kind: Literal["precondition_conflict", "postcondition_conflict"]
    inputs: dict[str, JsonValue]
    candidate_output: JsonValue = None
    spec_a_verdict: Verdict
    spec_b_verdict: Verdict
    prompt: str
    cluster_a: int
    cluster_b: int


class ClusteringReport(_Model):
    """Engine 3 clustering of K candidate specs into semantic equivalence classes."""

    clusters: list[list[int]]
    agreement_rate: float
    questions: list[DisambiguationQuestion] = Field(default_factory=list)
    unknown_pairs: list[tuple[int, int]] = Field(default_factory=list)


class CandidateSpec(_Model):
    """One generated candidate spec of ``custodes disambiguate`` and whether it survived the filter.

    Attributes:
        index: Position of the candidate in the generator's output (0-based).
        requires: The candidate's precondition clauses, as generated.
        ensures: The candidate's postcondition clauses, as generated.
        valid: ``True`` iff the clauses parse against the signature and Engine 1
            found no hard-gate defect (and decided every hard-gate check).
        rejection_reason: Why an invalid candidate was rejected, starting with a
            stable code: ``GENERATION_ERROR: <why>`` (the generator could not use
            the sample), ``SPEC_PARSE_ERROR: <message>``, ``UNSUPPORTED_SPEC:
            <message>``, the hard-gate finding kind (``VACUOUS_PRECONDITION``,
            ``UNSATISFIABLE_SPEC``, ``TAUTOLOGICAL_POSTCONDITION``) or
            ``UNDECIDED_GATE_CHECK: <check names>``; ``None`` for a valid candidate.
    """

    index: int
    requires: list[str] = Field(default_factory=list)
    ensures: list[str] = Field(default_factory=list)
    valid: bool
    rejection_reason: str | None = None


class DisambiguationReport(_Model):
    """The result of ``custodes disambiguate``: K generated specs, filtered and clustered.

    Attributes:
        requirement: The natural-language requirement the specs were generated for.
        signature: The function signature they were generated for.
        model: The generator's model name.
        candidates: Every generated candidate, in generation order.
        clustering: Engine 3's clustering of the *valid* candidates, ``None`` when
            no candidate is valid.  Its ``clusters`` and ``unknown_pairs`` hold
            :attr:`CandidateSpec.index` values (not positions among the valid
            candidates); each question's ``cluster_a``/``cluster_b`` are
            positions in ``clusters``.
    """

    requirement: str
    signature: str
    model: str
    candidates: list[CandidateSpec] = Field(default_factory=list)
    clustering: ClusteringReport | None = None


# ---------------------------------------------------------------------------
# Whole-audit reports
# ---------------------------------------------------------------------------


class SandboxReport(_Model):
    """How the code Custodes ran for a report was isolated (ADR 0024).

    A report has one only if it ran code (an implementation, mutants or a test suite);
    static checks run nothing, and their reports are the same on every platform.

    Attributes:
        mode: The sandbox mode: ``linux-rlimit`` (Linux), ``posix-basic`` (macOS and other
            POSIX systems) or ``subprocess-timeout`` (Windows), or a weaker one requested
            with ``--sandbox-mode``.
        memory_limit: The address-space limit (``exec_memory_mb``) applied.
        cpu_limit: The CPU-time limit applied.
        process_cleanup: How the processes that the code started were ended:
            ``process-group-and-token-scan``, ``process-group``, ``job-object`` (Windows)
            or ``taskkill`` (Windows, where no job object could be made).
        warnings: What this mode does not protect against that ``linux-rlimit`` does, one
            sentence each; empty in ``linux-rlimit`` mode.
    """

    mode: SandboxMode
    memory_limit: bool
    cpu_limit: bool
    process_cleanup: ProcessCleanup
    warnings: list[str] = Field(default_factory=list)


class ChangeReport(_Model):
    """Which files an incremental run (``--changed-only``, ``--base``) audited (ADR 0025).

    Attributes:
        base: The ref compared with (``HEAD`` for ``--changed-only``).
        merge_base: The full id of the commit compared with.
        audited: The changed files that were audited, spelled as in the report.
        skipped: How many files the run would have audited that did not change.
        no_targets: ``NO_TARGETS``: no changed file was among them (``audited`` is empty).
            The verdict then reads ``NO_TARGETS``, not ``PASSED``; the gate is not failed.
    """

    base: str
    merge_base: str
    audited: list[str] = Field(default_factory=list)
    skipped: int = Field(default=0, ge=0)
    no_targets: bool = True

    @model_validator(mode="after")
    def _no_targets_matches_audited(self) -> ChangeReport:
        if self.no_targets != (not self.audited):
            raise ValueError("no_targets must be true exactly when no file was audited")
        return self

    @classmethod
    def of(cls, base: str, merge_base: str, audited: list[str], skipped: int) -> ChangeReport:
        """The report of an incremental run that audited ``audited`` and skipped ``skipped``."""
        return cls(
            base=base,
            merge_base=merge_base,
            audited=audited,
            skipped=skipped,
            no_targets=not audited,
        )

    @property
    def summary(self) -> str:
        """``N changed files audited, M unchanged skipped (compared with BASE at abc1234)``."""
        audited = len(self.audited)
        noun = "file" if audited == 1 else "files"
        return (
            f"{audited} changed {noun} audited, {self.skipped} unchanged skipped "
            f"(compared with {self.base} at {self.merge_base[:12]})"
        )


def sandbox_report(capabilities: SandboxCapabilities | None) -> SandboxReport | None:
    """The report section for code run with ``capabilities`` (``None``: nothing ran)."""
    if capabilities is None:
        return None
    return SandboxReport(
        mode=capabilities.mode,
        memory_limit=capabilities.memory_limit,
        cpu_limit=capabilities.cpu_limit,
        process_cleanup=capabilities.process_cleanup,
        warnings=list(capabilities.warnings),
    )


class FunctionAudit(_Model):
    """Everything Custodes found about one function."""

    function: str
    location: SourceLocation | None = None
    preconditions: list[str] = Field(default_factory=list)
    postconditions: list[str] = Field(default_factory=list)
    uses_real_abstraction: bool = False
    vacuity: VacuityReport | None = None
    verification: VerificationReport | None = None
    mutation: MutationReport | None = None
    findings: list[Finding] = Field(default_factory=list)

    @property
    def has_critical(self) -> bool:
        """True if any finding is ``CRITICAL``."""
        return any(f.severity is Severity.CRITICAL for f in self.findings)


class AuditReport(_Model):
    """The result of ``custodes audit`` over one or more files.

    The CI verdict, :attr:`passed` and :attr:`failure_reasons` (ADR 0009), is a
    pair of properties, not fields: ``model_dump``/``model_dump_json`` leave it
    out, so a front end that emits JSON adds both keys itself (``custodes audit
    --format json`` appends them after the fields).  ``model_dump_json`` also
    raises on a lone surrogate in any string (Z3 string witnesses and file names
    that are not UTF-8 can hold one); JSON writers should use
    ``model_dump(mode="json")`` and :func:`json.dumps` (with ASCII escapes as the
    fallback), and show an ``int`` too long to print with :func:`value_repr`.

    :attr:`sandbox` says how the implementations and mutants that ran were isolated
    (``None`` when no code ran: SMT-LIB2 input, or specs without a body to run).
    :attr:`changes` says, in an incremental run (``--changed-only``, ``--base``), which
    changed files were audited and how many unchanged ones were skipped.
    :attr:`unread_contracts` counts, per contract library that was not enabled
    (``--libraries``, ADR 0026), the functions whose only contracts come from it and
    were therefore not audited.
    """

    tool: str = "custodes"
    version: str
    files: list[str] = Field(default_factory=list)
    functions: list[FunctionAudit] = Field(default_factory=list)
    errors: list[Finding] = Field(default_factory=list)
    min_mks: float = 0.85
    sandbox: SandboxReport | None = None
    changes: ChangeReport | None = None
    unread_contracts: dict[ContractLibrary, int] = Field(default_factory=dict)

    @property
    def all_findings(self) -> list[Finding]:
        """File-level errors followed by every function's findings."""
        return [*self.errors, *(f for fn in self.functions for f in fn.findings)]

    @property
    def failure_reasons(self) -> list[str]:
        """Why the CI verdict fails, one sentence per reason; empty when it passes.

        The gate (SPECS.md §8.1, ADR 0009) fails on:

        * any ``CRITICAL`` finding (file-level errors included);
        * a hard-gate Engine 1 check (:data:`HARD_GATE_CHECKS`) that ended ``UNKNOWN``;
        * an implementation that is not verified (``NOT_APPLICABLE`` is exempt, e.g.
          SMT-LIB2 specs without an implementation);
        * a mutation kill score below :attr:`min_mks`;
        * ``UNKNOWN`` mutants that could bring the kill score below :attr:`min_mks`
          (:attr:`MutationReport.mks_lower_bound`, ADR 0011): an undecided mutant is
          not a pass.
        """
        reasons = [
            f"{f.kind.value} in `{f.function}`: {f.message}"
            for f in self.all_findings
            if f.severity is Severity.CRITICAL
        ]
        for fn in self.functions:
            if fn.vacuity is not None and fn.vacuity.gate_undecided:
                checks = ", ".join(fn.vacuity.gate_undecided)
                label = agree(len(fn.vacuity.gate_undecided), "check", "checks")
                reasons.append(
                    f"`{fn.function}`: the solver could not decide the hard-gate {label} "
                    f"{checks}; an undecided check is not a pass"
                )
            verification = fn.verification
            if (
                verification is not None
                and verification.status is not VerificationStatus.NOT_APPLICABLE
                and not verification.verified
            ):
                reasons.append(
                    f"`{fn.function}`: the implementation is not verified "
                    f"({verification.status.value})"
                )
            mutation = fn.mutation
            if mutation is not None:
                reason = self._mutation_failure(fn.function, mutation)
                if reason is not None:
                    reasons.append(reason)
        return reasons

    def _mutation_failure(self, function: str, mutation: MutationReport) -> str | None:
        """Why ``mutation`` fails the gate: a low kill score, or one undecided mutants could lower."""
        if mutation.mks is not None and mutation.mks < self.min_mks:
            score, minimum = score_texts(mutation.mks, self.min_mks)
            return f"`{function}`: mutation kill score {score} is below the minimum {minimum}"
        lowest = mutation.mks_lower_bound
        if mutation.unknown and lowest is not None and lowest < self.min_mks:
            low, minimum = score_texts(lowest, self.min_mks)
            score = (
                "undetermined"
                if mutation.mks is None
                else score_texts(mutation.mks, self.min_mks)[0]
            )
            count = "1 mutant" if mutation.unknown == 1 else f"{mutation.unknown} mutants"
            they = "it survives" if mutation.unknown == 1 else "they survive"
            return (
                f"`{function}`: {count} could not be classified; the mutation kill score "
                f"({score}) could be as low as {low} if {they}, below the minimum {minimum}; "
                "an undecided mutant is not a pass"
            )
        return None

    @property
    def passed(self) -> bool:
        """CI verdict (exit code 0): true exactly when :attr:`failure_reasons` is empty."""
        return not self.failure_reasons


# ---------------------------------------------------------------------------
# custodes audit-tests (ADR 0022)
# ---------------------------------------------------------------------------

UNDECIDED_TEST_CHECK_KIND: Final = FindingKind.SOLVER_UNKNOWN
"""Kind of the finding for a static test check whose Z3 query ended ``UNKNOWN``."""

DEFAULT_FAIL_ON: Final = Severity.HIGH
"""Least serious finding severity that fails the ``audit-tests`` gate by default."""


class AuditedTest(_Model):
    """One test function or method that ``custodes audit-tests`` read.

    Attributes:
        test_id: The pytest node id, ``path::Class::name`` (``path::name`` for a function).
        path: The test file, as given or found.
        line: Line of the ``def`` (1-based).
        framework: ``"unittest"`` for a method of a ``unittest.TestCase`` subclass, else
            ``"pytest"``.
        hypothesis: Whether the test is decorated with Hypothesis' ``@given``.
        assertions: How many reachable assertions the static checks found in it (including
            those in the same-file helpers it calls).
    """

    test_id: str
    path: str
    line: int
    framework: Literal["pytest", "unittest"] = "pytest"
    hypothesis: bool = False
    assertions: int = 0


class SuiteMutant(_Model):
    """One mutant of a target function and whether the mapped tests noticed it.

    Attributes:
        mutant_id: ``M001``, ``M002``, ... per function, in source order.
        operator: The mutation family.
        description: ``"line 3: `a <= b` -> `a < b`"`` (lines of the target file).
        line: Line of the mutated site in the target file.
        original: The code around the site before the mutation.
        mutated: The same code after the mutation.
        diff: Unified diff (one line of context) of the target file, original to mutant (of
            the unparsed function when the mutant could not be put into the file).
        status: ``KILLED`` (a mapped test failed), ``SURVIVED`` (every mapped test passed) or
            ``UNKNOWN`` (the run timed out, crashed, ended with another pytest status, or
            did not import the mutated module): never counted as killed.
        killed_by: The first test that failed (a pytest node id), for ``KILLED``.
        reason: Why the mutant is ``UNKNOWN``.
    """

    mutant_id: str
    operator: MutationOperator
    description: str
    line: int | None = None
    original: str = ""
    mutated: str = ""
    diff: str = ""
    status: MutantStatus
    killed_by: str | None = None
    reason: str | None = None


class TargetFunctionMutation(_Model):
    """Mutation testing of one target function against the test files that import it.

    ``mks`` is ``killed / (killed + survived)``, ``None`` when that is ``0 / 0``.
    ``UNKNOWN`` mutants are in neither count; :attr:`mks_lower_bound` is the score if they
    all survived (ADR 0011).  ``tested`` is ``False`` when no mutant could be run (the
    tests fail on the original code, time out, are all skipped, or never import the module):
    ``not_tested_reason`` says why, and the gate fails.
    """

    function: str
    module: str
    path: str
    line: int
    test_files: list[str] = Field(default_factory=list)
    tested: bool = True
    not_tested_reason: str | None = None
    total_candidates: int = 0
    evaluated: int = 0
    killed: int = 0
    survived: int = 0
    unknown: int = 0
    mks: float | None = None
    threshold: float = 0.85
    mutants: list[SuiteMutant] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)

    @property
    def mks_lower_bound(self) -> float | None:
        """``killed / (killed + survived + unknown)``; ``None`` when that denominator is zero."""
        total = self.killed + self.survived + self.unknown
        return self.killed / total if total else None


class MutationTesting(_Model):
    """The mutation-testing part of an ``audit-tests`` report.

    Attributes:
        requested: Whether a ``--target`` was given and ``--no-mutation`` was not.
        target: The ``--target`` path, if any.
        skipped_reason: Why mutation testing did not run at all (``None`` when it ran).
        python: The interpreter that ran the tests.
        functions: One entry per mapped target function, in target file and source order.
        unmapped: Target functions (``module.qualname``) that no test file imports.
        not_mutated: Mapped functions Custodes cannot mutate, with why
            (``"shop.cart.load: async functions are not mutated"``).
        notes: What the mapping left out on purpose (module names two target files claim).
    """

    requested: bool = False
    target: str | None = None
    skipped_reason: str | None = None
    python: str | None = None
    functions: list[TargetFunctionMutation] = Field(default_factory=list)
    unmapped: list[str] = Field(default_factory=list)
    not_mutated: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class AuditTestsReport(_Model):
    """The result of ``custodes audit-tests`` (ADR 0022).

    As for :class:`AuditReport`, the CI verdict (:attr:`passed`,
    :attr:`failure_reasons`) is a pair of properties that JSON writers add themselves.

    Attributes:
        files: The test files read, as given or found (a file that could not be read is only
            in :attr:`errors`).
        tests: Every test found, in file and source order.
        findings: The static findings, in file and source order.
        suppressed: Static findings a ``# custodes: ignore[...]`` comment suppressed: listed,
            not part of the gate.
        errors: Files that could not be read (CRITICAL ``UNSUPPORTED_SPEC`` findings).
        mutation: The mutation-testing part.
        min_mks: The minimum kill score.
        fail_on: The least serious severity that fails the gate (``CRITICAL`` always does).
        sandbox: How the test runs of mutation testing were isolated (``None`` if no test
            ran, or the runner does not say).
        changes: In an incremental run (``--changed-only``, ``--base``), which changed test
            and target files were audited (``None`` otherwise).
    """

    tool: str = "custodes"
    command: Literal["audit-tests"] = "audit-tests"
    version: str
    files: list[str] = Field(default_factory=list)
    tests: list[AuditedTest] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    suppressed: list[Finding] = Field(default_factory=list)
    errors: list[Finding] = Field(default_factory=list)
    mutation: MutationTesting = Field(default_factory=MutationTesting)
    min_mks: float = 0.85
    fail_on: Severity = DEFAULT_FAIL_ON
    sandbox: SandboxReport | None = None
    changes: ChangeReport | None = None

    @property
    def all_findings(self) -> list[Finding]:
        """Load errors, then the static findings, then the mutation findings."""
        return [
            *self.errors,
            *self.findings,
            *(f for fn in self.mutation.functions for f in fn.findings),
        ]

    @property
    def failure_reasons(self) -> list[str]:
        """Why the CI verdict fails, one sentence per reason; empty when it passes.

        The gate fails on:

        * a load error, and any finding at least as serious as :attr:`fail_on` (``CRITICAL``
          always), except ``WEAK_TEST_SUITE`` and ``SOLVER_UNKNOWN``, which have their own
          rules below;
        * a static check whose Z3 query ended ``UNKNOWN`` (an undecided check is not a pass);
        * mutation testing that was requested but tested no function: none was mapped (no
          test file imports anything from the target), or none of those mapped could be
          mutated (:attr:`MutationTesting.not_mutated`);
        * a target function that could not be mutation-tested;
        * a kill score below :attr:`min_mks`, and ``UNKNOWN`` mutants that could bring it
          below (:attr:`TargetFunctionMutation.mks_lower_bound`).
        """
        own_rule = {FindingKind.WEAK_TEST_SUITE, UNDECIDED_TEST_CHECK_KIND}
        reasons = [
            f"{f.kind.value} in `{f.function}`: {f.message}"
            for f in self.all_findings
            if f.kind not in own_rule
            and (f.severity is Severity.CRITICAL or at_least(f.severity, self.fail_on))
        ]
        reasons.extend(
            f"`{f.function}`: the solver could not decide whether {f.clause or 'a check'} "
            "holds; an undecided check is not a pass"
            for f in self.all_findings
            if f.kind is UNDECIDED_TEST_CHECK_KIND
        )
        mutation = self.mutation
        if mutation.requested and mutation.skipped_reason is None and not mutation.functions:
            if mutation.not_mutated:
                count = len(mutation.not_mutated)
                reasons.append(
                    f"mutation testing of `{mutation.target}` mapped {count} "
                    f"function{'s' if count != 1 else ''}, but none could be mutated (see "
                    "`not_mutated`), so nothing was mutation-tested"
                )
            else:
                reasons.append(
                    f"mutation testing of `{mutation.target}` found no target function that a "
                    "test file imports and uses, so nothing was mutation-tested"
                )
        for fn in mutation.functions:
            reason = _target_failure(fn, self.min_mks)
            if reason is not None:
                reasons.append(reason)
        return reasons

    @property
    def passed(self) -> bool:
        """CI verdict (exit code 0): true exactly when :attr:`failure_reasons` is empty."""
        return not self.failure_reasons


def _target_failure(fn: TargetFunctionMutation, min_mks: float) -> str | None:
    """Why one target function fails the ``audit-tests`` gate, if it does."""
    if not fn.tested:
        return f"`{fn.function}`: not mutation-tested: {fn.not_tested_reason}; not a pass"
    if fn.mks is not None and fn.mks < min_mks:
        score, minimum = score_texts(fn.mks, min_mks)
        return f"`{fn.function}`: mutation kill score {score} is below the minimum {minimum}"
    lowest = fn.mks_lower_bound
    if fn.unknown and lowest is not None and lowest < min_mks:
        low, minimum = score_texts(lowest, min_mks)
        score = "undetermined" if fn.mks is None else score_texts(fn.mks, min_mks)[0]
        count = counted(fn.unknown, "mutant")
        they = agree(fn.unknown, "it survives", "they survive")
        return (
            f"`{fn.function}`: {count} could not be classified; the mutation kill score "
            f"({score}) could be as low as {low} if {they}, below the minimum {minimum}; an "
            "undecided mutant is not a pass"
        )
    return None
