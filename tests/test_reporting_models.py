"""Tests for the derived properties of the report models (the CI verdict in particular)."""

from __future__ import annotations

import doctest

import pytest

from custodes.engines.vacuity import (
    CHECK_TAUTOLOGICAL_POSTCONDITION,
    CHECK_UNDERSPECIFIED_OUTPUT,
    CHECK_UNSATISFIABLE_SPEC,
    CHECK_VACUOUS_PRECONDITION,
)
from custodes.reporting import models as models_module
from custodes.reporting.models import (
    HARD_GATE_CHECKS,
    AnalysisMode,
    AuditReport,
    CheckOutcome,
    Finding,
    FindingKind,
    FunctionAudit,
    MutationReport,
    Severity,
    SolverStatus,
    VacuityReport,
    VerificationReport,
    VerificationStatus,
    score_texts,
)


def _vacuity(**statuses: SolverStatus) -> VacuityReport:
    return VacuityReport(
        function="f",
        checks=[CheckOutcome(name=name, status=status) for name, status in statuses.items()],
    )


def _report(*functions: FunctionAudit, min_mks: float = 0.85) -> AuditReport:
    return AuditReport(version="test", functions=list(functions), min_mks=min_mks)


def test_hard_gate_checks_are_the_three_engine_one_gate_checks() -> None:
    assert HARD_GATE_CHECKS == (
        CHECK_VACUOUS_PRECONDITION,
        CHECK_UNSATISFIABLE_SPEC,
        CHECK_TAUTOLOGICAL_POSTCONDITION,
    )


def test_a_clean_report_passes_with_no_failure_reasons() -> None:
    vacuity = _vacuity(
        vacuous_precondition=SolverStatus.SAT,
        unsatisfiable_spec=SolverStatus.SAT,
        tautological_postcondition=SolverStatus.SAT,
    )
    report = _report(FunctionAudit(function="f", vacuity=vacuity))
    assert report.failure_reasons == []
    assert report.passed is True


@pytest.mark.parametrize("check", HARD_GATE_CHECKS)
def test_an_undecided_hard_gate_check_fails_the_ci_verdict(check: str) -> None:
    vacuity = _vacuity(**{check: SolverStatus.UNKNOWN})
    report = _report(FunctionAudit(function="f", vacuity=vacuity))
    assert vacuity.gate_undecided == [check]
    assert report.passed is False
    assert len(report.failure_reasons) == 1
    assert check in report.failure_reasons[0]
    assert "`f`" in report.failure_reasons[0]


def test_an_undecided_check_outside_the_hard_gate_does_not_fail_the_verdict() -> None:
    vacuity = _vacuity(
        vacuous_precondition=SolverStatus.SAT,
        **{CHECK_UNDERSPECIFIED_OUTPUT: SolverStatus.UNKNOWN},
    )
    report = _report(FunctionAudit(function="f", vacuity=vacuity))
    assert vacuity.gate_undecided == []
    assert report.passed is True


def test_a_critical_finding_fails_the_verdict() -> None:
    finding = Finding(
        kind=FindingKind.VACUOUS_PRECONDITION,
        severity=Severity.CRITICAL,
        function="f",
        message="no input satisfies the precondition",
    )
    report = _report(FunctionAudit(function="f", findings=[finding]))
    assert report.passed is False
    assert any("VACUOUS_PRECONDITION" in reason for reason in report.failure_reasons)


def test_a_critical_file_level_error_fails_the_verdict() -> None:
    error = Finding(
        kind=FindingKind.UNSUPPORTED_SPEC,
        severity=Severity.CRITICAL,
        function="<file>",
        message="could not load",
    )
    report = AuditReport(version="test", errors=[error])
    assert report.passed is False


@pytest.mark.parametrize(
    ("status", "passes"),
    [
        (VerificationStatus.VERIFIED_PROVEN, True),
        (VerificationStatus.VERIFIED_BOUNDED, True),
        (VerificationStatus.NOT_APPLICABLE, True),
        (VerificationStatus.UNKNOWN, False),
        (VerificationStatus.VIOLATED, False),
    ],
)
def test_the_verdict_requires_a_verified_implementation(
    status: VerificationStatus, passes: bool
) -> None:
    verification = VerificationReport(function="f", status=status)
    report = _report(FunctionAudit(function="f", verification=verification))
    assert report.passed is passes
    assert (report.failure_reasons == []) is passes


@pytest.mark.parametrize(("mks", "passes"), [(0.84, False), (0.85, True), (None, True)])
def test_the_verdict_requires_the_minimum_mutation_kill_score(
    mks: float | None, passes: bool
) -> None:
    mutation = MutationReport(function="f", mode=AnalysisMode.SYMBOLIC, mks=mks)
    report = _report(FunctionAudit(function="f", mutation=mutation), min_mks=0.85)
    assert report.passed is passes


def _mutation(killed: int, survived: int, unknown: int) -> MutationReport:
    distinct = killed + survived
    return MutationReport(
        function="f",
        mode=AnalysisMode.SYMBOLIC,
        killed=killed,
        survived=survived,
        unknown=unknown,
        mks=killed / distinct if distinct else None,
    )


def test_the_lowest_possible_kill_score_counts_unknown_mutants_as_survivors() -> None:
    assert _mutation(killed=8, survived=0, unknown=2).mks_lower_bound == pytest.approx(0.8)
    assert _mutation(killed=6, survived=2, unknown=0).mks_lower_bound == pytest.approx(0.75)
    assert _mutation(killed=0, survived=0, unknown=3).mks_lower_bound == 0.0
    assert _mutation(killed=0, survived=0, unknown=0).mks_lower_bound is None


@pytest.mark.parametrize(
    ("killed", "survived", "unknown", "passes"),
    [
        (8, 0, 2, False),  # MKS 1.0, but as low as 0.80 if both unknown mutants survive
        (17, 0, 3, True),  # as low as 0.85: still meets the minimum
        (0, 0, 3, False),  # no decided mutant at all: the score is undetermined
        (0, 0, 0, True),  # no behaviourally distinct mutant (all equivalent): MKS undefined
    ],
)
def test_unknown_mutants_are_not_a_pass_when_they_could_lower_the_score_below_the_minimum(
    killed: int, survived: int, unknown: int, passes: bool
) -> None:
    mutation = _mutation(killed=killed, survived=survived, unknown=unknown)
    report = _report(FunctionAudit(function="f", mutation=mutation), min_mks=0.85)
    assert report.passed is passes
    if not passes:
        (reason,) = report.failure_reasons
        assert "`f`" in reason
        assert f"{unknown} mutants could not be classified" in reason
        assert "not a pass" in reason


def test_a_low_kill_score_is_reported_once_even_with_unknown_mutants() -> None:
    mutation = _mutation(killed=5, survived=5, unknown=2)
    (reason,) = _report(FunctionAudit(function="f", mutation=mutation)).failure_reasons
    assert "mutation kill score 0.50 is below the minimum 0.85" in reason


@pytest.mark.parametrize(
    ("killed", "survived", "min_mks", "expected"),
    [
        (11, 2, 0.85, "mutation kill score 0.846 is below the minimum 0.85"),
        (3, 3, 0.504, "mutation kill score 0.50 is below the minimum 0.504"),
        (1, 1, 0.85, "mutation kill score 0.50 is below the minimum 0.85"),
    ],
)
def test_a_low_kill_score_is_never_printed_equal_to_the_minimum(
    killed: int, survived: int, min_mks: float, expected: str
) -> None:
    """Rounding both numbers to two decimals printed "0.85 is below the minimum 0.85"."""
    mutation = _mutation(killed=killed, survived=survived, unknown=0)
    report = _report(FunctionAudit(function="f", mutation=mutation), min_mks=min_mks)
    (reason,) = report.failure_reasons
    assert expected in reason


@pytest.mark.parametrize(
    ("score", "threshold", "expected"),
    [
        (11 / 13, 0.85, ("0.846", "0.85")),
        (0.5, 0.504, ("0.50", "0.504")),
        (0.8506, 0.8505, ("0.851", "0.8505")),
        (0.85, 0.85, ("0.85", "0.85")),
        (0.0, 1.0, ("0.00", "1.00")),
        (0.99999999, 1.0, ("0.99999999", "1.00")),
    ],
)
def test_score_texts_compare_as_the_numbers_do(
    score: float, threshold: float, expected: tuple[str, str]
) -> None:
    assert score_texts(score, threshold) == expected
    text, limit = score_texts(score, threshold)
    assert (float(text) < float(limit)) is (score < threshold)


def test_one_unknown_mutant_is_named_in_the_singular() -> None:
    (reason,) = _report(
        FunctionAudit(function="f", mutation=_mutation(killed=4, survived=0, unknown=1)),
        min_mks=0.85,
    ).failure_reasons
    assert "1 mutant could not be classified" in reason
    assert "if it survives" in reason


def test_failure_reasons_list_every_failing_function_in_order() -> None:
    unknown = VerificationReport(function="g", status=VerificationStatus.UNKNOWN)
    report = _report(
        FunctionAudit(function="f", vacuity=_vacuity(unsatisfiable_spec=SolverStatus.UNKNOWN)),
        FunctionAudit(function="g", verification=unknown),
    )
    reasons = report.failure_reasons
    assert len(reasons) == 2
    assert "`f`" in reasons[0]
    assert "`g`" in reasons[1]


def test_string_abstraction_is_a_finding_kind() -> None:
    assert FindingKind.STRING_ABSTRACTION.value == "STRING_ABSTRACTION"


def test_verification_reports_count_samples_that_were_not_run() -> None:
    assert VerificationReport(function="f", status=VerificationStatus.UNKNOWN).samples_not_run == 0
    report = VerificationReport(
        function="f", status=VerificationStatus.VERIFIED_BOUNDED, samples_not_run=3
    )
    assert report.samples_not_run == 3
    assert report.samples_inconclusive == 0


def test_module_doctests_pass() -> None:
    failures, _ = doctest.testmod(models_module)
    assert failures == 0
