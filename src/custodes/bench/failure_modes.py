"""Failure modes of benchmark results: why a spec or a test suite does not do its job.

A failure mode is a finding kind (``VACUOUS_PRECONDITION``, ``NO_ASSERTIONS``, ...), a
gate failure of the RLVR reward (``SIGNATURE_MISMATCH``, ``SPEC_PARSE_ERROR``, ...), or
``UNKNOWN``: a solver query or a run that could not decide, which never counts as a pass.
The benchmark report (``custodes bench --report-md``) counts them.

* :func:`spec_failure_modes` classifies one scored spec from its reward and the engine
  reports behind it;
* :func:`suite_failure_modes` classifies one ``audit-tests`` report;
* :data:`REPORTED_MODES` are the rows the report always shows, and :func:`mode_order`
  sorts every mode the same way everywhere.

This module does not import Z3.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from custodes.bench.schema import UNKNOWN_MODE, RewardBreakdown
from custodes.reporting.models import (
    AuditTestsReport,
    FindingKind,
    MutationReport,
    VerificationReport,
    VerificationStatus,
)

__all__ = [
    "MODE_DESCRIPTIONS",
    "REPORTED_MODES",
    "mode_order",
    "spec_failure_modes",
    "suite_failure_modes",
]

GATE_UNDECIDED_PREFIX: Final = "UNDECIDED_GATE_CHECK"
"""How a reward's ``gate_failure`` starts when a hard-gate check ended ``UNKNOWN``
(the same constant as :data:`custodes.bench.reward.GATE_UNDECIDED_PREFIX`, which imports Z3)."""

MODE_DESCRIPTIONS: Final[dict[str, str]] = {
    FindingKind.VACUOUS_PRECONDITION.value: "no input satisfies the preconditions",
    FindingKind.TAUTOLOGICAL_POSTCONDITION.value: "the postconditions accept every result",
    FindingKind.WEAK_SPEC.value: "the spec accepts wrong implementations (MKS below the minimum)",
    FindingKind.TAUTOLOGICAL_ASSERTION.value: "a test asserts something that is always true",
    FindingKind.NO_ASSERTIONS.value: "a test checks nothing",
    FindingKind.OVER_MOCKED_TEST.value: "a test replaces the code it tests with mocks",
    UNKNOWN_MODE: "a solver query or a run could not decide (never counted as a pass)",
    FindingKind.UNSATISFIABLE_SPEC.value: "no result satisfies the postconditions",
    "SIGNATURE_MISMATCH": "the spec's signature differs from the task's",
    FindingKind.UNSUPPORTED_SPEC.value: "Custodes cannot analyse the spec or the file",
    "SPEC_PARSE_ERROR": "the spec does not parse",
    "GENERATION_ERROR": "the model produced no usable spec",
    FindingKind.IMPL_VIOLATION.value: "the correct reference implementation breaks the spec",
    FindingKind.PRECONDITION_DISAGREEMENT.value: "the preconditions differ from the gold spec's",
    FindingKind.POSTCONDITION_DISAGREEMENT.value: (
        "the postconditions differ from the gold spec's"
    ),
    FindingKind.BROAD_EXCEPTION_SWALLOW.value: "a test swallows every exception",
    FindingKind.TRIVIAL_HYPOTHESIS_ASSUME.value: "a property test assumes away its inputs",
    FindingKind.WEAK_TEST_SUITE.value: "the tests let wrong implementations pass",
}
"""One line per failure mode, in report order: what it means."""

REPORTED_MODES: Final[tuple[str, ...]] = (
    FindingKind.VACUOUS_PRECONDITION.value,
    FindingKind.TAUTOLOGICAL_POSTCONDITION.value,
    FindingKind.WEAK_SPEC.value,
    FindingKind.TAUTOLOGICAL_ASSERTION.value,
    FindingKind.NO_ASSERTIONS.value,
    FindingKind.OVER_MOCKED_TEST.value,
    UNKNOWN_MODE,
)
"""The rows the benchmark report always shows, found or not (expansion spec v0.2, M5)."""

_ORDER: Final[dict[str, int]] = {mode: index for index, mode in enumerate(MODE_DESCRIPTIONS)}


def mode_order(mode: str) -> tuple[int, str]:
    """Sort key: the order of :data:`MODE_DESCRIPTIONS`, then any other mode by name."""
    return (_ORDER.get(mode, len(_ORDER)), mode)


def _sorted(modes: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted(set(modes), key=mode_order))


def spec_failure_modes(
    reward: RewardBreakdown,
    *,
    min_mks: float,
    verification: VerificationReport | None = None,
    mutation: MutationReport | None = None,
) -> tuple[str, ...]:
    """The failure modes of one scored spec, sorted; empty when it does its job.

    * A spec the validity gate rejected has exactly one: the gate failure
      (``UNKNOWN`` for an undecided hard-gate check).
    * Otherwise:
      * ``IMPL_VIOLATION``: the reference implementation does not satisfy the spec
        (``UNKNOWN`` when that check was undecided);
      * ``WEAK_SPEC``: the kill score is below ``min_mks``, or ``UNKNOWN`` when only
        undecided mutants could bring it below;
      * ``PRECONDITION_DISAGREEMENT`` and ``POSTCONDITION_DISAGREEMENT``: proved
        differences from the gold spec, or ``UNKNOWN`` when the comparison was undecided.

    Args:
        reward: The spec's RLVR reward.
        min_mks: The kill score a spec needs.
        verification: Engine 4's report on the reference implementation (``None``: the
            reward alone decides, and a failed consistency check counts as a violation).
        mutation: Engine 2's report (``None``: the reward's ``mks`` alone decides).

    >>> rejected = RewardBreakdown(
    ...     validity_gate_passed=False, gate_failure="VACUOUS_PRECONDITION", total_reward=0.0
    ... )
    >>> spec_failure_modes(rejected, min_mks=0.85)
    ('VACUOUS_PRECONDITION',)
    """
    if not reward.validity_gate_passed:
        gate = reward.gate_failure or UNKNOWN_MODE
        return (UNKNOWN_MODE if gate.startswith(GATE_UNDECIDED_PREFIX) else gate,)
    modes: list[str] = []
    if reward.impl_consistency < 1.0:
        violated = verification is None or verification.status is VerificationStatus.VIOLATED
        modes.append(FindingKind.IMPL_VIOLATION.value if violated else UNKNOWN_MODE)
    mks = mutation.mks if mutation is not None else reward.mks
    lower = mutation.mks_lower_bound if mutation is not None else mks
    if mks is not None and mks < min_mks:
        modes.append(FindingKind.WEAK_SPEC.value)
    elif lower is not None and lower < min_mks:
        modes.append(UNKNOWN_MODE)
    if reward.pre_equivalent is False:
        modes.append(FindingKind.PRECONDITION_DISAGREEMENT.value)
    elif reward.pre_equivalent is None:
        modes.append(UNKNOWN_MODE)
    if reward.post_relation in ("candidate_implies_gold", "gold_implies_candidate", "none"):
        modes.append(FindingKind.POSTCONDITION_DISAGREEMENT.value)
    elif reward.post_relation == "unknown" and reward.pre_equivalent is not False:
        modes.append(UNKNOWN_MODE)
    return _sorted(modes)


def suite_failure_modes(report: AuditTestsReport) -> tuple[str, ...]:
    """The failure modes ``audit-tests`` reported, sorted; empty when the suite does its job.

    Every finding kind of the report counts (static findings, mutation findings and
    load errors; suppressed findings do not). ``SOLVER_UNKNOWN`` becomes ``UNKNOWN``, and
    so does a target function whose undecided mutants could bring its kill score below
    the minimum.
    """
    modes = [
        UNKNOWN_MODE if finding.kind is FindingKind.SOLVER_UNKNOWN else finding.kind.value
        for finding in report.all_findings
    ]
    for function in report.mutation.functions:
        lower = function.mks_lower_bound
        if (
            function.unknown
            and lower is not None
            and lower < report.min_mks
            and (function.mks is None or function.mks >= report.min_mks)
        ):
            modes.append(UNKNOWN_MODE)
    return _sorted(modes)
