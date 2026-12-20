"""Tests for Engine 2, :func:`custodes.engines.mutation.audit_mutations`.

SPECS.md §6 Engine 2 and §9 Phase 3, ARCHITECTURE.md §4.6, ADR 0002.  Every
verdict comes from real Z3 queries (through :func:`custodes.engines.search.search`)
and real sandboxed execution (:class:`~custodes.runtime.sandbox.SubprocessExecutor`);
nothing is mocked.  Verdicts are checked independently:

* surviving-mutant witnesses are re-executed in the sandbox (the original module
  and the module with the mutant, built from a fresh run of the generator) and
  checked with the concrete evaluator: the input satisfies ``P``, the two
  programs differ, and ``Q`` accepts the mutant's result;
* in dynamic mode over a small domain that sampling exhausts, every mutant's
  status (and the smallest witness) is recomputed by brute force from plain
  Python copies of the original and of each mutant;
* equivalent mutants are checked to agree with the original on a range of inputs.

Z3's answers to quantified queries can depend on earlier queries in the same
process (ADR 0010), so no test asserts which search path (unbounded or bounded
retry) produced a witness; they assert verdicts and that witnesses are genuine.
"""

from __future__ import annotations

import ast
import doctest
import textwrap
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from pydantic import JsonValue

from custodes.adapters.python_adapter import load_python_source
from custodes.adapters.smtlib_adapter import load_smtlib_source
from custodes.config import AuditConfig
from custodes.engines import mutation as mutation_module
from custodes.engines.mutants import GeneratedMutant, generate_mutants, mutant_module_source
from custodes.engines.mutation import OUTPUT_RAISES, OUTPUT_TIMEOUT, audit_mutations
from custodes.ir.evaluator import all_hold
from custodes.ir.schema import FunctionUnit
from custodes.reporting.models import (
    AnalysisMode,
    Finding,
    FindingKind,
    MutantResult,
    MutantStatus,
    MutationOperator,
    MutationReport,
    Severity,
    SolverStatus,
    agree,
    counted,
    score_texts,
)
from custodes.runtime import SubprocessExecutor
from custodes.runtime.base import ExecOutcome, ExecutionJob, is_not_run

CONFIG = AuditConfig(timeout_ms=10_000, dynamic_samples=20)
"""Generous solver timeout so symbolic verdicts do not depend on machine speed."""

SEMIPRIME = 1_000_000_007 * 1_000_000_009
"""Factoring this is far beyond a 50 ms solver budget: queries about it are ``unknown``."""

KILLED = MutantStatus.KILLED
SURVIVED = MutantStatus.SURVIVED
EQUIVALENT = MutantStatus.EQUIVALENT
UNDECIDED = MutantStatus.UNDECIDED_OR_EQUIVALENT
UNKNOWN = MutantStatus.UNKNOWN


class CountingExecutor(SubprocessExecutor):
    """The real sandbox, recording the batches an audit sends to it and their outcomes."""

    def __init__(self, config: AuditConfig) -> None:
        super().__init__(config)
        self.batches: list[list[ExecutionJob]] = []
        self.results: list[list[list[ExecOutcome]]] = []

    def run(self, jobs: Sequence[ExecutionJob]) -> list[list[ExecOutcome]]:
        self.batches.append(list(jobs))
        results = super().run(jobs)
        self.results.append(results)
        return results


@pytest.fixture(scope="module")
def executor() -> CountingExecutor:
    """The real sandbox with default limits (the composition root of these tests)."""
    return CountingExecutor(AuditConfig())


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def unit_of(source: str, *, origin: str | None = None) -> FunctionUnit:
    """The single spec'd function of a Python module text."""
    units = load_python_source(textwrap.dedent(source), origin=origin)
    assert len(units) == 1
    return units[0]


def audit(
    source: str,
    executor: SubprocessExecutor,
    config: AuditConfig = CONFIG,
    *,
    origin: str | None = None,
) -> tuple[FunctionUnit, MutationReport]:
    unit = unit_of(source, origin=origin)
    report = audit_mutations(unit, config, executor)
    check_report_invariants(unit, report, config)
    return unit, report


def kinds(report: MutationReport) -> list[FindingKind]:
    return [f.kind for f in report.findings]


def only(report: MutationReport, kind: FindingKind) -> Finding:
    found = [f for f in report.findings if f.kind is kind]
    assert len(found) == 1, (kind, report.findings)
    return found[0]


def by_change(report: MutationReport) -> dict[tuple[str, str], MutantResult]:
    """Mutant results keyed by ``(original, mutated)`` snippets (unique in these tests)."""
    keyed = {(m.original, m.mutated): m for m in report.mutants}
    assert len(keyed) == len(report.mutants)
    return keyed


def statuses(report: MutationReport) -> dict[str, MutantStatus]:
    return {m.mutated: m.status for m in report.mutants}


def generated(unit: FunctionUnit, config: AuditConfig = CONFIG) -> list[GeneratedMutant]:
    """The generator's mutants of ``unit``, in module line numbers (as the engine makes them)."""
    impl = unit.implementation
    assert impl is not None
    fn = impl.function_ast()
    offset = impl.lineno - fn.lineno
    if offset > 0:
        ast.increment_lineno(fn, offset)
    return generate_mutants(fn, unit.spec.return_type, max_mutants=config.max_mutants).mutants


def check_report_invariants(
    unit: FunctionUnit, report: MutationReport, config: AuditConfig
) -> None:
    """Properties every Engine 2 report must have, whatever the input."""
    assert report.function == unit.spec.name
    assert report.threshold == config.min_mks
    assert report.evaluated == len(report.mutants)
    assert [m.mutant_id for m in report.mutants] == [
        f"M{i:03d}" for i in range(1, len(report.mutants) + 1)
    ]
    count = {
        status: sum(1 for m in report.mutants if m.status is status) for status in MutantStatus
    }
    assert report.killed == count[KILLED]
    assert report.survived == count[SURVIVED]
    assert report.equivalent == count[EQUIVALENT]
    assert report.undecided == count[UNDECIDED]
    assert report.unknown == count[UNKNOWN]
    if report.killed + report.survived:
        assert report.mks == report.killed / (report.killed + report.survived)
    else:
        assert report.mks is None
    if unit.implementation is not None:
        # The report lists exactly the generator's mutants.
        expected = generated(unit, config)
        assert [(m.mutant_id, m.description, m.diff) for m in report.mutants] == [
            (g.mutant_id, g.description, g.diff) for g in expected
        ]
    for result in report.mutants:
        if result.status is EQUIVALENT:
            assert result.mode is AnalysisMode.SYMBOLIC  # a proof, never sampled
        if result.status is UNDECIDED:
            assert result.mode is AnalysisMode.DYNAMIC
        if result.status is SURVIVED:
            witness = result.witness
            assert witness is not None
            assert set(witness.outputs) == {"reference", "mutant"} or witness.inputs == {}
        if result.mode is AnalysisMode.DYNAMIC and result.status in (KILLED, SURVIVED):
            assert result.witness is not None
        if result.mode is AnalysisMode.SYMBOLIC and result.status is not SURVIVED:
            assert result.witness is None
    weak = [f for f in report.findings if f.kind is FindingKind.WEAK_SPEC]
    if report.mks is not None and report.mks < config.min_mks:
        assert len(weak) == 1
        finding = weak[0]
        assert finding.severity is Severity.WARNING
        score, threshold = score_texts(report.mks, config.min_mks)
        assert f"mutation kill score {score} " in finding.message
        assert f"below the threshold {threshold}." in finding.message
        survivors = [m for m in report.mutants if m.status is SURVIVED]
        assert finding.witness == survivors[0].witness
        listed = finding.details["surviving_mutants"]
        assert isinstance(listed, list)
        assert len(listed) == min(5, len(survivors))
        for entry, survivor in zip(listed, survivors, strict=False):
            assert isinstance(entry, dict)
            assert entry["mutant_id"] == survivor.mutant_id
            assert entry["description"] == survivor.description
            assert entry["diff"] == survivor.diff
            assert survivor.witness is not None
            assert entry["witness"] == survivor.witness.model_dump(mode="json")
    else:
        assert weak == []
    if report.mode is AnalysisMode.DYNAMIC and unit.implementation is not None:
        assert report.fallback_reason
        assert FindingKind.SYMBOLIC_FALLBACK in kinds(report)
    notes = {FindingKind.FLOAT_ABSTRACTION, FindingKind.STRING_ABSTRACTION}
    found = kinds(report)
    leading = [k for k in found if k in notes]
    assert found[: len(leading)] == leading, "abstraction notices come first"
    for finding in report.findings:
        assert finding.function == report.function


def run_concretely(
    unit: FunctionUnit,
    survivors: Sequence[MutantResult],
    executor: SubprocessExecutor,
) -> list[tuple[ExecOutcome, ExecOutcome]]:
    """Run the original and each survivor's mutant on the survivor's witness input."""
    impl = unit.implementation
    assert impl is not None
    mutants = {g.mutant_id: g for g in generated(unit)}
    jobs = []
    for survivor in survivors:
        assert survivor.witness is not None
        inputs = [dict(survivor.witness.inputs)]
        mutant_source = mutant_module_source(
            impl.module_source, impl.function_name, mutants[survivor.mutant_id]
        )
        jobs.append(
            ExecutionJob(
                module_source=impl.module_source, function_name=impl.function_name, inputs=inputs
            )
        )
        jobs.append(
            ExecutionJob(
                module_source=mutant_source, function_name=impl.function_name, inputs=inputs
            )
        )
    results = executor.run(jobs)
    return [(results[2 * i][0], results[2 * i + 1][0]) for i in range(len(survivors))]


def check_genuine_survivors(
    unit: FunctionUnit, report: MutationReport, executor: SubprocessExecutor
) -> None:
    """Every survivor's witness is valid, distinguishes the programs, and Q accepts the mutant."""
    survivors = [m for m in report.mutants if m.status is SURVIVED]
    assert survivors
    for survivor, (original, mutant) in zip(
        survivors, run_concretely(unit, survivors, executor), strict=True
    ):
        witness = survivor.witness
        assert witness is not None
        env: dict[str, Any] = dict(witness.inputs)
        assert all_hold(unit.spec.preconditions, env), survivor.description
        assert mutant.status == "ok", (survivor.description, mutant)
        assert witness.outputs["mutant"] == mutant.value, survivor.description
        assert all_hold(unit.spec.postconditions, {**env, "result": mutant.value})
        if original.status == "ok":
            assert witness.outputs["reference"] == original.value
            assert original.value != mutant.value, survivor.description
        else:
            assert witness.outputs["reference"] == OUTPUT_RAISES


# ---------------------------------------------------------------------------
# SPECS.md §4 withdraw: weak spec vs tight spec (the Phase 3 gate)
# ---------------------------------------------------------------------------

WITHDRAW = """
from custodes import ensures, requires

@requires("balance >= 0")
@requires("amount > 0")
@ensures("result >= 0")
{extra}def withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance
"""
WEAK_WITHDRAW = WITHDRAW.format(extra="")
TIGHT_WITHDRAW = WITHDRAW.format(
    extra=(
        '@ensures("implies(amount <= balance, result == balance - amount)")\n'
        '@ensures("implies(amount > balance, result == balance)")\n'
    )
)


@pytest.fixture(scope="module")
def weak_withdraw(executor: CountingExecutor) -> tuple[FunctionUnit, MutationReport, int]:
    """The weak withdraw audit and the number of sandbox batches it used."""
    before = len(executor.batches)
    unit, report = audit(WEAK_WITHDRAW, executor)
    return unit, report, len(executor.batches) - before


def test_weak_withdraw_spec_gets_a_low_score_with_explicit_survivors(
    weak_withdraw: tuple[FunctionUnit, MutationReport, int],
) -> None:
    _, report, _ = weak_withdraw
    assert report.mode is AnalysisMode.SYMBOLIC
    assert report.fallback_reason is None
    assert report.total_candidates == report.evaluated == 8
    assert report.mks == pytest.approx(1 / 8)
    assert (report.killed, report.survived, report.equivalent) == (1, 7, 0)
    assert statuses(report) == {
        "if True": KILLED,  # returns balance - amount < 0 when amount > balance
        "if False": SURVIVED,
        "amount < balance": SURVIVED,
        "return 0": SURVIVED,  # both `return 0` mutants
        "return balance - amount + 1": SURVIVED,
        "balance + amount": SURVIVED,
        "return balance + 1": SURVIVED,
    }
    for mutant in report.mutants:
        assert mutant.mode is AnalysisMode.SYMBOLIC
        if mutant.status is SURVIVED:
            witness = mutant.witness
            assert witness is not None
            assert witness.replayed is True
            assert witness.replay_matches is True
            assert witness.note is not None
            assert "concrete replay agrees" in witness.note


def test_weak_withdraw_witnesses_are_minimal_and_concrete(
    weak_withdraw: tuple[FunctionUnit, MutationReport, int],
) -> None:
    _, report, _ = weak_withdraw
    relational = by_change(report)[("amount <= balance", "amount < balance")]
    assert relational.line == 8
    assert relational.operator is MutationOperator.RELATIONAL
    assert relational.witness is not None
    # The boundary amount == balance, at the smallest magnitude.
    assert relational.witness.inputs == {"balance": 1, "amount": 1}
    assert relational.witness.outputs == {"reference": 0, "mutant": 1}
    assert relational.diff.splitlines()[-3:-1] == [
        "-    if amount <= balance:",
        "+    if amount < balance:",
    ]


def test_weak_withdraw_survivors_are_genuine(
    weak_withdraw: tuple[FunctionUnit, MutationReport, int], executor: CountingExecutor
) -> None:
    unit, report, _ = weak_withdraw
    check_genuine_survivors(unit, report, executor)


def test_weak_spec_finding_states_score_threshold_and_counts(
    weak_withdraw: tuple[FunctionUnit, MutationReport, int],
) -> None:
    unit, report, batches = weak_withdraw
    weak = only(report, FindingKind.WEAK_SPEC)
    assert weak.severity is Severity.WARNING
    assert "0.12 (1/8)" in weak.message
    assert "threshold 0.85" in weak.message
    assert "kills 1 of the 8" in weak.message
    assert "7 survive" in weak.message
    assert weak.details["mks"] == pytest.approx(1 / 8)
    assert weak.details["threshold"] == 0.85
    assert (weak.details["killed"], weak.details["survived"]) == (1, 7)
    survivors = weak.details["surviving_mutants"]
    assert isinstance(survivors, list)
    assert len(survivors) == 5
    assert weak.location is not None
    impl = unit.implementation
    assert impl is not None
    assert weak.location.line == impl.lineno
    # All survivors' witnesses were replayed in a single sandbox batch.
    assert batches == 1


def test_tight_withdraw_spec_kills_every_mutant(executor: CountingExecutor) -> None:
    before = len(executor.batches)
    _, report = audit(TIGHT_WITHDRAW, executor)
    assert report.mode is AnalysisMode.SYMBOLIC
    assert report.mks == 1.0
    assert report.killed == report.evaluated == 8
    assert report.survived == report.equivalent == report.undecided == report.unknown == 0
    assert report.findings == []
    assert all(m.mode is AnalysisMode.SYMBOLIC for m in report.mutants)
    # Nothing to replay and nothing to sample: the sandbox is not used.
    assert len(executor.batches) == before


def test_min_mks_sets_the_threshold(executor: CountingExecutor) -> None:
    config = CONFIG.model_copy(update={"min_mks": 0.1})
    _, report = audit(WEAK_WITHDRAW, executor, config)
    assert report.mks == pytest.approx(1 / 8)
    assert report.threshold == 0.1
    assert FindingKind.WEAK_SPEC not in kinds(report)


def test_a_score_just_below_the_threshold_is_not_printed_equal_to_it(
    executor: CountingExecutor,
) -> None:
    source = """
    from custodes import ensures

    @ensures("result > x")
    def inc(x: int) -> int:
        return x + 1
    """
    config = CONFIG.model_copy(update={"min_mks": 0.504})
    _, report = audit(source, executor, config)
    assert report.mks == 0.5
    weak = only(report, FindingKind.WEAK_SPEC)
    assert "mutation kill score 0.50 (3/6) is below the threshold 0.504." in weak.message


def test_a_single_survivor_is_named_in_the_singular(executor: CountingExecutor) -> None:
    """It said "1 survive: each survivor is a wrong implementation"."""
    source = """
    from custodes import ensures

    @ensures("result == x * x or result == 0")
    def square(x: int) -> int:
        return x * x
    """
    config = CONFIG.model_copy(update={"min_mks": 1.0})
    _, report = audit(source, executor, config)
    assert report.survived == 1
    weak = only(report, FindingKind.WEAK_SPEC)
    assert "and 1 survives: it is a wrong implementation the contract accepts" in weak.message
    assert "1 survive:" not in weak.message


ONE_INPUT_TELLS = """
from custodes import ensures, requires

@requires("0 <= n and n <= 10")
@ensures("ENSURES")
def ident(n: int) -> int:
    total = 0
    for _ in range(n):
        total += 1
    if n == 3:
        return 3
    return total
"""
"""Loop-based, so Engine 2 runs the mutants; ``return 3 -> return 4`` differs at n == 3 only."""


@pytest.mark.parametrize(
    ("ensures", "phrase"),
    [
        ("result == n", "inputs run catches the mutant)"),
        ("result >= 0", "inputs run shows a result the contract accepts)"),
    ],
)
def test_a_dynamic_witness_found_by_one_input_says_so_in_the_singular(
    executor: CountingExecutor, ensures: str, phrase: str
) -> None:
    """MAN-GRAMMAR: it said "1 of the 11 inputs run catch the mutant; this is the smallest"."""
    _, report = audit(ONE_INPUT_TELLS.replace("ENSURES", ensures), executor)
    [mutant] = [m for m in report.mutants if m.description.endswith("`return 3` -> `return 4`")]
    assert mutant.witness is not None
    assert mutant.witness.inputs == {"n": 3}
    assert mutant.witness.note.endswith(f"(1 of the 11 {phrase}")
    many = by_change(report)[("total = 0", "total = 1")].witness
    assert many is not None
    assert many.note.endswith(
        "(10 of the 11 inputs run "
        + (
            "catch the mutant; this is the smallest)"
            if ensures == "result == n"
            else "show a result the contract accepts; this is the smallest)"
        )
    )


def test_counts_agree_with_their_nouns_and_verbs() -> None:
    """MAN-GRAMMAR: the shared helpers and the tally of a dynamic witness."""
    assert counted(1, "mutant") == "1 mutant"
    assert counted(2, "mutant") == "2 mutants"
    assert counted(1, "sampled input was", "sampled inputs were") == "1 sampled input was"
    assert agree(0, "is", "are") == "are"
    tally = mutation_module._tally
    catch = ("catches the mutant", "catch the mutant")
    assert tally(1, 1, *catch) == "the only input run catches the mutant"
    assert tally(1, 11, *catch) == "1 of the 11 inputs run catches the mutant"
    assert tally(3, 11, *catch) == "3 of the 11 inputs run catch the mutant; this is the smallest"


def test_max_mutants_limits_the_evaluated_mutants(executor: CountingExecutor) -> None:
    config = CONFIG.model_copy(update={"max_mutants": 3, "replay_witnesses": False})
    _, report = audit(WEAK_WITHDRAW, executor, config)
    assert report.total_candidates == 8
    assert report.evaluated == 3
    # Round-robin: RELATIONAL, ARITHMETIC, (no CONSTANT), BRANCH; then source order.
    assert [m.description for m in report.mutants] == [
        "line 8: `if amount <= balance` -> `if True`",
        "line 8: `amount <= balance` -> `amount < balance`",
        "line 9: `balance - amount` -> `balance + amount`",
    ]
    none = CONFIG.model_copy(update={"max_mutants": 0})
    _, empty = audit(WEAK_WITHDRAW, executor, none)
    assert empty.evaluated == 0
    assert empty.total_candidates == 8
    assert empty.mks is None
    assert empty.findings == []


def test_replay_can_be_disabled(executor: CountingExecutor) -> None:
    config = CONFIG.model_copy(update={"replay_witnesses": False})
    before = len(executor.batches)
    _, report = audit(WEAK_WITHDRAW, executor, config)
    assert len(executor.batches) == before
    for mutant in report.mutants:
        if mutant.witness is not None:
            assert mutant.witness.replayed is False
            assert mutant.witness.replay_matches is None


def test_reports_are_deterministic(
    weak_withdraw: tuple[FunctionUnit, MutationReport, int], executor: CountingExecutor
) -> None:
    _, first, _ = weak_withdraw
    _, second = audit(WEAK_WITHDRAW, executor)
    assert second.model_dump_json() == first.model_dump_json()


def test_finding_location_points_at_the_def(tmp_path: Path, executor: CountingExecutor) -> None:
    path = tmp_path / "bank.py"
    path.write_text(WEAK_WITHDRAW)
    config = CONFIG.model_copy(update={"replay_witnesses": False})
    unit, report = audit(WEAK_WITHDRAW, executor, config, origin=str(path))
    weak = only(report, FindingKind.WEAK_SPEC)
    assert weak.location is not None
    assert weak.location.path == str(path)
    impl = unit.implementation
    assert impl is not None
    assert weak.location.line == impl.lineno == 7


# ---------------------------------------------------------------------------
# Equivalent mutants
# ---------------------------------------------------------------------------

CLAMP = """
from custodes import ensures

@ensures("result == max(x, 0)")
def clamp(x: int) -> int:
    if x < 0:
        return 0
    return x
"""

DOUBLE = """
from custodes import ensures

@ensures("result == 2 * x")
def double(x: int) -> int:
    y = x * 1
    return y + y
"""


def check_equivalent_on_samples(
    unit: FunctionUnit, results: Sequence[MutantResult], executor: SubprocessExecutor
) -> None:
    """Run the original and each mutant on -20..20: they agree everywhere."""
    impl = unit.implementation
    assert impl is not None
    mutants = {g.mutant_id: g for g in generated(unit)}
    inputs: list[dict[str, JsonValue]] = [{"x": x} for x in range(-20, 21)]
    jobs = [
        ExecutionJob(
            module_source=impl.module_source, function_name=impl.function_name, inputs=inputs
        )
    ]
    for result in results:
        source = mutant_module_source(
            impl.module_source, impl.function_name, mutants[result.mutant_id]
        )
        jobs.append(
            ExecutionJob(module_source=source, function_name=impl.function_name, inputs=inputs)
        )
    original, *others = executor.run(jobs)
    assert all(o.status == "ok" for o in original)
    for result, outcomes in zip(results, others, strict=True):
        assert outcomes == original, result.description


def test_equivalent_mutants_are_proven_and_excluded_from_the_score(
    executor: CountingExecutor,
) -> None:
    unit, report = audit(CLAMP, executor)
    assert report.mode is AnalysisMode.SYMBOLIC
    equivalent = [m for m in report.mutants if m.status is EQUIVALENT]
    # `x < 0` -> `x <= 0` and `x < 1` differ only at x == 0, where both branches return 0.
    assert [m.mutated for m in equivalent] == ["x <= 0", "x < 1"]
    assert report.equivalent == 2
    assert report.survived == 0
    assert report.killed == report.evaluated - 2
    assert report.mks == 1.0
    assert FindingKind.WEAK_SPEC not in kinds(report)
    check_equivalent_on_samples(unit, equivalent, executor)


def test_multiplying_by_one_and_floor_dividing_by_one_are_equivalent(
    executor: CountingExecutor,
) -> None:
    unit, report = audit(DOUBLE, executor)
    assert statuses(report) == {
        "x // 1": EQUIVALENT,
        "x * 2": KILLED,
        "x * 0": KILLED,
        "return 0": KILLED,
        "return y + y + 1": KILLED,
        "y - y": KILLED,
        "y * y": KILLED,
    }
    assert report.mks == 1.0
    check_equivalent_on_samples(
        unit, [m for m in report.mutants if m.status is EQUIVALENT], executor
    )


# ---------------------------------------------------------------------------
# Dynamic mode (loops)
# ---------------------------------------------------------------------------

TOTAL = """
from custodes import ensures, requires

@requires("0 <= n")
@requires("n <= 6")
@ensures("{post}")
def total(n: int) -> int:
    s = 0
    for i in range(0, n):
        s += i
    return s
"""

TOTAL_ORACLES: dict[str, Callable[[int], int]] = {
    "s = 1": lambda n: 1 + sum(range(n)),
    "s = -1": lambda n: -1 + sum(range(n)),
    "range(1, n)": lambda n: sum(range(1, n)),
    "range(-1, n)": lambda n: sum(range(-1, n)),
    "s -= i": lambda n: -sum(range(n)),
    "s *= i": lambda n: 0,
    "return 0": lambda n: 0,
    "return s + 1": lambda n: sum(range(n)) + 1,
}
"""Plain Python copies of the mutants of ``total``, keyed by the mutated code."""


def brute_force(
    domain: Sequence[int],
    original: Callable[[int], int],
    mutant: Callable[[int], int],
    post: Callable[[int, int], bool],
) -> tuple[MutantStatus, int | None]:
    """The dynamic-mode verdict on the whole domain, and the smallest witness."""
    distinguishing = [n for n in domain if original(n) != mutant(n)]
    surviving = [n for n in distinguishing if post(n, mutant(n))]
    if surviving:
        return SURVIVED, min(surviving, key=abs)
    if distinguishing:
        return KILLED, min(distinguishing, key=abs)
    return UNDECIDED, None


@pytest.mark.parametrize(
    ("post", "check", "mks"),
    [
        ("result >= 0", lambda n, r: r >= 0, 1 / 7),
        ("result == n * (n - 1) // 2", lambda n, r: r == n * (n - 1) // 2, 1.0),
    ],
    ids=["weak", "tight"],
)
def test_loop_implementation_is_classified_dynamically(
    post: str,
    check: Callable[[int, int], bool],
    mks: float,
    executor: CountingExecutor,
) -> None:
    before = len(executor.batches)
    _, report = audit(TOTAL.format(post=post), executor)
    assert len(executor.batches) == before + 1  # the original and all mutants in one batch
    assert report.mode is AnalysisMode.DYNAMIC
    assert report.fallback_reason is not None
    assert "loops are not supported" in report.fallback_reason
    fallback = only(report, FindingKind.SYMBOLIC_FALLBACK)
    assert fallback.severity is Severity.INFO
    assert fallback.location is not None
    assert fallback.location.line == 9  # the `for`
    assert report.samples == 7  # the whole domain 0..6
    assert report.mks == pytest.approx(mks)
    assert {m.mutated for m in report.mutants} == set(TOTAL_ORACLES)
    domain = range(7)
    for result in report.mutants:
        assert result.mode is AnalysisMode.DYNAMIC
        expected, smallest = brute_force(
            domain, lambda n: sum(range(n)), TOTAL_ORACLES[result.mutated], check
        )
        assert result.status is expected, result.description
        if smallest is None:
            assert result.witness is None
            continue
        witness = result.witness
        assert witness is not None
        assert witness.inputs == {"n": smallest}, result.description
        assert witness.outputs == {
            "reference": sum(range(smallest)),
            "mutant": TOTAL_ORACLES[result.mutated](smallest),
        }
    # `range(0, n)` -> `range(1, n)` only skips adding 0: never distinguished.
    assert by_change(report)[("range(0, n)", "range(1, n)")].status is UNDECIDED


COUNT = """
from custodes import ensures, requires

@requires("0 <= n")
@requires("n <= 2")
@ensures("result == n")
def count(n: int) -> int:
    i = 0
    while i < n:
        i += 1
    return i
"""


def test_an_infinite_loop_mutant_is_killed_by_its_timeout() -> None:
    quick = CountingExecutor(AuditConfig(exec_timeout_s=0.5))
    _, report = audit(COUNT, quick)
    assert len(quick.batches) == 1
    assert report.mode is AnalysisMode.DYNAMIC
    assert report.samples == 3
    looping = {"i -= 1", "i *= 1", "i += 0"}  # never reach n >= 1
    for result in report.mutants:
        if result.mutated in looping:
            assert result.status is KILLED, result.description
            witness = result.witness
            assert witness is not None
            assert witness.inputs == {"n": 1}
            assert witness.outputs == {"reference": 1, "mutant": OUTPUT_TIMEOUT}
            assert witness.note is not None
            assert "time limit" in witness.note
    assert {m.mutated for m in report.mutants} >= looping
    # `i = -1` still counts up to n: never distinguished; everything else is caught.
    assert by_change(report)[("i = 0", "i = -1")].status is UNDECIDED
    assert report.undecided == 1
    assert report.survived == 0
    assert report.mks == 1.0


SLOW = """
import time
from custodes import ensures, requires

@requires("0 <= n")
@requires("n <= 30")
@ensures("result >= n")
def ident(n: int) -> int:
    for _ in range(1):  # a loop: dynamic mode
        time.sleep(0.5)
    return n
"""


def test_inputs_the_sandbox_did_not_run_are_no_evidence() -> None:
    """A not-run outcome of the original must not make a mutant "behave differently"."""
    config = CONFIG.model_copy(
        update={"exec_timeout_s": 2.0, "exec_total_timeout_s": 3.0, "dynamic_samples": 8}
    )
    _, report = audit(SLOW, CountingExecutor(config), config)
    assert report.fallback_reason is not None
    assert "were not run to completion for the original" in report.fallback_reason
    changes = by_change(report)
    # range(0) returns n at once on every input, while the original ran out of wall
    # clock: only the inputs both ran are compared, and on those they agree.
    assert changes[("range(1)", "range(0)")].status is UNDECIDED
    # range(2) sleeps twice as long; whatever ran for both is equal (possibly nothing).
    assert changes[("range(1)", "range(2)")].status in (UNDECIDED, UNKNOWN)
    killed = changes[("return n", "return 0")]
    assert killed.status is KILLED
    assert killed.witness is not None
    assert killed.witness.outputs == {"reference": 1, "mutant": 0}
    survived = changes[("return n", "return n + 1")]
    assert survived.status is SURVIVED
    assert survived.witness is not None
    assert survived.witness.inputs == {"n": 0}


# ---------------------------------------------------------------------------
# Per-mutant fallback, abstractions, replay
# ---------------------------------------------------------------------------

JOIN = """
from custodes import ensures

@ensures("len(result) == len(a) + len(b) + 1")
def join(a: str, b: str) -> str:
    if len(a) > 0:
        return a + "-" + b
    return "-" + b
"""


def test_mutants_outside_the_symbolic_subset_are_run_instead(
    executor: CountingExecutor,
) -> None:
    config = CONFIG.model_copy(update={"dynamic_samples": 10})
    before = len(executor.batches)
    _, report = audit(JOIN, executor, config)
    assert len(executor.batches) == before + 1
    assert report.mode is AnalysisMode.SYMBOLIC  # the original translates
    assert report.fallback_reason is None
    # String concatenation turned into `-` or `*` is a type error: not symbolic,
    # so these mutants were run; each raises TypeError on every input.
    dynamic = [m for m in report.mutants if m.mode is AnalysisMode.DYNAMIC]
    assert len(dynamic) == 6
    for result in dynamic:
        assert result.operator is MutationOperator.ARITHMETIC
        assert result.status is KILLED
        assert result.witness is not None
        assert result.witness.outputs["mutant"] == OUTPUT_RAISES
        assert result.witness.note is not None
        assert "TypeError" in result.witness.note
    fallback = only(report, FindingKind.SYMBOLIC_FALLBACK)
    assert fallback.severity is Severity.INFO
    assert "6 of the 12 mutants" in fallback.message
    mutants = fallback.details["mutants"]
    assert isinstance(mutants, dict)
    assert sorted(mutants) == sorted(m.mutant_id for m in dynamic)
    for entry in mutants.values():
        assert isinstance(entry, dict)
        assert "not symbolic" in str(entry["reason"])
        assert entry["status"] == "killed"
    # The symbolic verdicts are about strings: the notice comes first.
    assert kinds(report)[0] is FindingKind.STRING_ABSTRACTION
    assert statuses(report)["if True"] is EQUIVALENT  # an empty `a` gives the same string
    assert statuses(report)["len(a) >= 0"] is EQUIVALENT
    assert report.survived == 0
    assert report.mks == 1.0


SHIFT = """
from custodes import ensures, requires

@requires("x == 0.1")
@ensures("result != 0.30000000000000004")
def shift(x: float) -> float:
    return x - 0.2
"""


def test_float_replay_mismatch_keeps_the_symbolic_verdict(executor: CountingExecutor) -> None:
    # In real arithmetic 0.1 + 0.2 == 0.3 satisfies the postcondition; in Python
    # 0.1 + 0.2 == 0.30000000000000004 violates it.
    _, report = audit(SHIFT, executor)
    assert kinds(report)[0] is FindingKind.FLOAT_ABSTRACTION
    plus = by_change(report)[("x - 0.2", "x + 0.2")]
    assert plus.status is SURVIVED
    assert plus.witness is not None
    assert plus.witness.inputs == {"x": 0.1}
    assert plus.witness.replayed is True
    assert plus.witness.replay_matches is False
    mismatch = only(report, FindingKind.WITNESS_REPLAY_MISMATCH)
    assert mismatch.severity is Severity.WARNING
    assert plus.mutant_id in mismatch.message
    assert "float" in mismatch.message
    assert "0.30000000000000004" in mismatch.message
    assert mismatch.details["mutant_id"] == plus.mutant_id
    # The other survivors replay fine.
    for result in report.mutants:
        if result is not plus:
            assert result.status is SURVIVED
            assert result.witness is not None
            assert result.witness.replay_matches is True


def test_an_integer_audit_has_no_abstraction_notices(
    weak_withdraw: tuple[FunctionUnit, MutationReport, int],
) -> None:
    _, report, _ = weak_withdraw
    assert FindingKind.FLOAT_ABSTRACTION not in kinds(report)
    assert FindingKind.STRING_ABSTRACTION not in kinds(report)


# ---------------------------------------------------------------------------
# Quantified specs (sequence theory, possibly the bounded retry)
# ---------------------------------------------------------------------------

FIRST = """
from custodes import ensures, requires

@requires("len(xs) > 0")
@ensures("exists('i', 0, len(xs), result == xs[i])")
def first(xs: list[int]) -> int:
    return xs[0]
"""

FIRST_ORACLES: dict[str, Callable[[list[int]], int]] = {
    "return 0": lambda xs: 0,
    "return xs[0] + 1": lambda xs: xs[0] + 1,
    "xs[1]": lambda xs: xs[1],
    "xs[-1]": lambda xs: xs[-1],
}


def test_quantified_spec_survivors_are_genuine(executor: CountingExecutor) -> None:
    unit, report = audit(FIRST, executor)
    assert report.mode is AnalysisMode.SYMBOLIC
    assert {m.mutated for m in report.mutants} == set(FIRST_ORACLES)
    assert report.survived == 4
    assert report.mks == 0.0
    for result in report.mutants:
        witness = result.witness
        assert witness is not None
        xs = witness.inputs["xs"]
        assert isinstance(xs, list)
        assert all_hold(unit.spec.preconditions, {"xs": xs})
        mutant = FIRST_ORACLES[result.mutated](xs)
        assert witness.outputs == {"reference": xs[0], "mutant": mutant}
        assert mutant != xs[0]
        assert all_hold(unit.spec.postconditions, {"xs": xs, "result": mutant})
        assert witness.replay_matches is True
    check_genuine_survivors(unit, report, executor)


PICK = """
from custodes import ensures, requires

@requires("len(xs) == 2")
@ensures("forall('i', 0, len(xs), result >= xs[i])")
@ensures("exists('i', 0, len(xs), result == xs[i])")
def pick(xs: list[int]) -> int:
    if xs[0] >= xs[1]:
        return xs[0]
    return xs[1]
"""


def test_quantified_tight_spec_kills_every_distinct_mutant(executor: CountingExecutor) -> None:
    _, report = audit(PICK, executor)
    # `>=` -> `>` only differs on equal elements, where both branches return the same.
    assert statuses(report)["xs[0] > xs[1]"] is EQUIVALENT
    assert report.equivalent == 1
    assert report.survived == 0
    assert report.unknown == 0
    assert report.mks == 1.0


# ---------------------------------------------------------------------------
# Solver `unknown`: never a proof
# ---------------------------------------------------------------------------

GATE = f"""
from custodes import ensures, requires

@requires("x > 1")
@requires("y > 1")
@ensures("result >= 0")
def gate(x: int, y: int) -> int:
    if x * y == {SEMIPRIME}:
        return 1
    return 0
"""


def test_unknown_queries_fall_back_to_running_the_mutant(executor: CountingExecutor) -> None:
    config = AuditConfig(timeout_ms=50, dynamic_samples=10)
    _, report = audit(GATE, executor, config)
    assert report.mode is AnalysisMode.SYMBOLIC
    # `if False` differs from the original only where x * y is the semiprime:
    # Z3 cannot decide that in 50 ms, and no sample factors it.
    never = by_change(report)[(f"if x * y == {SEMIPRIME}", "if False")]
    assert never.mode is AnalysisMode.DYNAMIC
    assert never.status is UNDECIDED  # never EQUIVALENT: that would need a proof
    fallback = only(report, FindingKind.SYMBOLIC_FALLBACK)
    mutants = fallback.details["mutants"]
    assert isinstance(mutants, dict)
    entry = mutants[never.mutant_id]
    assert isinstance(entry, dict)
    assert "Z3 answered unknown" in str(entry["reason"])
    # The per-mutant reason says why it ran dynamically and why it stays undecided.
    assert never.reason is not None
    assert "Z3 answered unknown" in never.reason
    assert all(m.status is not EQUIVALENT for m in report.mutants)
    assert all(m.reason is None for m in report.mutants if m.mode is AnalysisMode.SYMBOLIC)
    assert FindingKind.SOLVER_UNKNOWN not in kinds(report)


def test_the_fallback_finding_says_so_when_no_mutant_could_run(
    executor: CountingExecutor,
) -> None:
    """ENG2-1: the per-mutant SYMBOLIC_FALLBACK said the mutants "were run on 10 sampled valid
    inputs" when the module could not be imported, so nothing ran."""
    source = GATE + '\nraise RuntimeError("this module cannot be imported")\n'
    config = AuditConfig(timeout_ms=50, dynamic_samples=10)
    _, report = audit(source, executor, config)
    fallback = only(report, FindingKind.SYMBOLIC_FALLBACK)
    assert "were run on" not in fallback.message
    assert "none ran" in fallback.message
    assert "could not be loaded" in fallback.message
    assert fallback.details["samples"] == 0
    assert fallback.details["not_run_samples"] == 10


LOOP_THAT_CANNOT_BE_IMPORTED = """
from custodes import requires, ensures

@requires("0 <= n <= 5")
@ensures("result == n")
def ident(n: int) -> int:
    for _ in range(1):  # a loop: dynamic mode
        pass
    return n

raise SystemExit(3)
"""


def test_a_dynamic_mutation_audit_that_ran_nothing_does_not_claim_samples_ran(
    executor: CountingExecutor,
) -> None:
    """ENG2-1: the whole-function SYMBOLIC_FALLBACK said the original and the mutants "were
    run on 6 sampled valid inputs" while the module's import failed (Engine 4's counterpart:
    tests/test_verifier.py::test_a_module_whose_import_never_finishes_reports_that_no_input_ran).
    """
    config = AuditConfig(timeout_ms=10_000, dynamic_samples=6, max_mutants=4)
    _, report = audit(LOOP_THAT_CANNOT_BE_IMPORTED, executor, config)
    assert report.mode is AnalysisMode.DYNAMIC
    assert all(m.status is UNKNOWN for m in report.mutants)
    fallback = only(report, FindingKind.SYMBOLIC_FALLBACK)
    assert "were run on" not in fallback.message
    assert "none ran" in fallback.message
    assert "SystemExit: 3" in fallback.message
    assert fallback.details["samples"] == 0
    assert fallback.details["not_run_samples"] == 6


def test_undecided_unknowns_are_reported_and_not_counted(executor: CountingExecutor) -> None:
    # The module cannot be imported, so the fallback cannot run the mutants either.
    source = GATE + '\nraise RuntimeError("this module cannot be imported")\n'
    config = AuditConfig(timeout_ms=50, dynamic_samples=10)
    _, report = audit(source, executor, config)
    never = by_change(report)[(f"if x * y == {SEMIPRIME}", "if False")]
    assert never.status is UNKNOWN
    assert never.mode is AnalysisMode.DYNAMIC
    unknown = only(report, FindingKind.SOLVER_UNKNOWN)
    assert unknown.severity is Severity.WARNING
    assert unknown.solver_status is SolverStatus.UNKNOWN
    assert never.mutant_id in unknown.message
    assert "not counted as killed" in unknown.message
    details = unknown.details["mutants"]
    assert isinstance(details, dict)
    assert "could not be loaded" in str(details[never.mutant_id])
    assert never.reason is not None
    assert "Z3 answered unknown" in never.reason
    assert "could not be loaded" in never.reason
    assert report.unknown >= 1
    # Symbolic survivors keep their verdict; their replay could not run.
    for result in report.mutants:
        if result.status is SURVIVED and result.mode is AnalysisMode.SYMBOLIC:
            assert result.witness is not None
            assert result.witness.replayed is False
            assert result.witness.note is not None
            assert "replay did not run" in result.witness.note


# ---------------------------------------------------------------------------
# What the sandbox runs counts as evidence only about the function (adversarial review)
# ---------------------------------------------------------------------------

MEMO = """
{store_import}
from custodes import ensures, requires
{local_store}

@requires("0 <= n")
@requires("n <= 6")
@ensures("result % 2 == 1")
def odd_code(n: int) -> int:
    if n not in {store}MEMO:
        {store}MEMO[n] = 2 * n + 1
    return {store}MEMO[n]
"""


def test_state_left_in_a_sibling_module_does_not_decide_mutants(tmp_path: Path) -> None:
    """The original and the mutants run as jobs of one worker: a cache the original fills in
    a sibling module used to answer for every mutant, which hid them all."""
    (tmp_path / "memo_store.py").write_text("MEMO = {}\n")
    sources = {
        "sibling": MEMO.format(
            store_import="import memo_store", local_store="", store="memo_store."
        ),
        "local": MEMO.format(store_import="", local_store="MEMO = {}", store=""),
    }
    config = CONFIG.model_copy(update={"dynamic_samples": 7})
    found: dict[str, dict[str, MutantStatus]] = {}
    for name, source in sources.items():
        path = tmp_path / f"odd_{name}.py"
        path.write_text(textwrap.dedent(source))
        executor = CountingExecutor(AuditConfig())
        _, report = audit(source, executor, config, origin=str(path))
        assert len(executor.batches) == 1
        assert report.mode is AnalysisMode.DYNAMIC
        assert report.samples == 7
        found[name] = {m.mutant_id: m.status for m in report.mutants}
        tripled = by_change(report)[("2 * n", "3 * n")]
        assert tripled.status is SURVIVED, name  # 3n + 1 is odd again for n = 2
        assert tripled.witness is not None
        assert tripled.witness.inputs == {"n": 2}
        assert tripled.witness.outputs == {"reference": 5, "mutant": 7}
        assert FindingKind.WEAK_SPEC in kinds(report), name
    assert found["sibling"] == found["local"]


SELF_CHECKED = """
from custodes import ensures, requires

@requires("n >= 0")
@requires("n <= 4")
@ensures("result >= 0")
def count_up(n: int) -> int:
    total = 0
    for i in range(n):
        total = total + 1
    return total

assert count_up(3) == 3  # a module-level self-check: it fails for most mutants
"""


def test_a_mutant_that_breaks_the_modules_self_check_is_run_with_only_the_function_replaced(
    tmp_path: Path,
) -> None:
    """A mutant module that fails to load says nothing about the contract: it used to be
    KILLED ("the mutant raises import failed: AssertionError") on every input."""
    path = tmp_path / "counting.py"
    path.write_text(textwrap.dedent(SELF_CHECKED))
    executor = CountingExecutor(AuditConfig())
    config = CONFIG.model_copy(update={"dynamic_samples": 5})
    _, report = audit(SELF_CHECKED, executor, config, origin=str(path))
    assert report.mode is AnalysisMode.DYNAMIC
    assert len(executor.batches) == 2  # in place first; the load failures again, rebound
    for result in report.mutants:
        if result.witness is not None:
            assert "import failed" not in str(result.witness.outputs), result.description
            assert result.witness.note is not None
            assert "import failed: AssertionError" not in result.witness.note.split("(")[0]
    changes = by_change(report)
    plus_one = changes[("total + 1", "total + 2")]
    assert plus_one.status is SURVIVED  # n + 1 >= 0 although it counts wrong
    returned = changes[("return total", "return total + 1")]
    assert returned.status is SURVIVED
    assert returned.witness is not None
    assert returned.witness.inputs == {"n": 0}
    assert returned.witness.outputs == {"reference": 0, "mutant": 1}
    assert returned.witness.note is not None
    assert "only the function replaced" in returned.witness.note
    assert changes[("total + 1", "total - 1")].status is KILLED  # -n < 0 for every n > 0
    assert changes[("total = 0", "total = -1")].status is SURVIVED  # n - 1 >= 0 for n = 1
    assert report.mks is not None
    assert report.mks < config.min_mks
    assert FindingKind.WEAK_SPEC in kinds(report)


REGISTERED = """
from custodes import ensures, requires

SEEN = set()

def register(fn):
    if fn.__name__ in SEEN:
        raise RuntimeError("registered twice")
    SEEN.add(fn.__name__)
    return fn

@register
@requires("n >= 0")
@requires("n <= 3")
@ensures("result >= 0")
def ident(n: int) -> int:
    return n

assert ident(2) == 2
"""


def test_a_mutant_module_that_cannot_be_loaded_at_all_is_unknown(tmp_path: Path) -> None:
    """When even the rebound function cannot be loaded, the mutant is UNKNOWN, never KILLED."""
    path = tmp_path / "registered.py"
    path.write_text(textwrap.dedent(REGISTERED))
    config = CONFIG.model_copy(update={"dynamic_samples": 4})
    _, report = audit(REGISTERED, CountingExecutor(AuditConfig()), config, origin=str(path))
    assert report.mode is AnalysisMode.DYNAMIC  # a foreign decorator
    changes = by_change(report)
    broken = changes[("return n", "return 0")]  # ident(2) == 0: the self-check fails
    assert broken.status is UNKNOWN
    assert broken.witness is None
    fallback = only(report, FindingKind.SYMBOLIC_FALLBACK)
    details = fallback.details["mutants"]
    assert isinstance(details, dict)
    entry = details[broken.mutant_id]
    assert isinstance(entry, dict)
    assert "could not be loaded" in str(entry["detail"])
    assert "registered twice" in str(entry["detail"])
    assert broken.reason is not None
    assert "registered twice" in broken.reason
    assert report.killed == 0


SELF_CHECKED_LOOP_FREE = """
from custodes import ensures, requires

@requires("n >= 0")
@requires("n <= 20")
@ensures("result >= 0")
def ident(n: int) -> int:
    return n

assert ident(3) == 3
"""


def test_survivor_replays_use_the_rebound_function_when_the_module_breaks(
    tmp_path: Path,
) -> None:
    """Replays of symbolic survivors used to fail on the broken module and report a
    WITNESS_REPLAY_MISMATCH that "no float explains"."""
    path = tmp_path / "ident.py"
    path.write_text(textwrap.dedent(SELF_CHECKED_LOOP_FREE))
    _, report = audit(SELF_CHECKED_LOOP_FREE, CountingExecutor(AuditConfig()), origin=str(path))
    assert report.mode is AnalysisMode.SYMBOLIC
    assert FindingKind.WITNESS_REPLAY_MISMATCH not in kinds(report)
    survivors = [m for m in report.mutants if m.status is SURVIVED]
    assert survivors
    for survivor in survivors:
        assert survivor.witness is not None
        assert survivor.witness.replayed is True
        assert survivor.witness.replay_matches is True, survivor.witness.note


SLOW_ORIGINAL = """
import time
from custodes import ensures, requires

@requires("n >= 0")
@requires("n <= 1")
@ensures("result == n")
def ident(n: int) -> int:
    for _ in range(n * 100):
        time.sleep(0.02)
    return n
"""


def test_inputs_on_which_the_original_times_out_are_no_evidence() -> None:
    """Where the original does not finish, F(x) is unknown: a mutant that returns there is
    neither different from it nor the same.  It used to count as a surviving difference."""
    config = CONFIG.model_copy(update={"exec_timeout_s": 0.5, "dynamic_samples": 2})
    executor = CountingExecutor(config)
    _, report = audit(SLOW_ORIGINAL, executor, config)
    assert report.samples == 2  # n = 0 (fast) and n = 1 (2 s > 0.5 s: the original times out)
    for result in report.mutants:
        if result.witness is not None:
            assert result.witness.outputs.get("reference") != OUTPUT_TIMEOUT, result.description
    changes = by_change(report)
    # These return n at once: the same as the original wherever the original finishes.
    assert changes[("n * 100", "n // 100")].status is UNDECIDED
    assert changes[("n * 100", "n * 0")].status is UNDECIDED
    assert report.survived == 0
    assert FindingKind.WEAK_SPEC not in kinds(report)


NEGATIVE_FLAG = """
from custodes import ensures, requires

@requires("-3 <= x")
@requires("x <= 3")
@ensures("result == (1 if x < 0 else 0)")
def neg_flag(x: int) -> int:
    return x < 0
"""


def test_a_bool_result_equals_the_int_of_the_same_value() -> None:
    """For an int function, False and 0 are the same result (False == 0 in Python and in Q)."""
    config = CONFIG.model_copy(update={"dynamic_samples": 7})
    _, report = audit(NEGATIVE_FLAG, CountingExecutor(AuditConfig()), config)
    assert report.mode is AnalysisMode.DYNAMIC  # a bool returned from an int function
    zero = by_change(report)[("return x < 0", "return 0")]
    assert zero.status is KILLED  # differs only for x < 0 (True vs 0), where Q wants 1
    assert zero.witness is not None
    assert zero.witness.inputs == {"x": -1}
    assert report.survived == 0
    assert report.mks == 1.0


COUNT_WIDE = COUNT.replace('@requires("n <= 2")', '@requires("n <= 20")')


def test_a_non_terminating_mutant_stops_after_a_few_timeouts() -> None:
    """Each looping mutant used to wait for the per-call limit on every sample."""
    config = AuditConfig(exec_timeout_s=0.5, dynamic_samples=21)

    executor = CountingExecutor(config)
    _, report = audit(COUNT_WIDE, executor, config)
    assert report.samples == 21
    [jobs] = executor.batches
    [results] = executor.results
    assert jobs[0].max_timeouts is None  # the original runs every sample
    assert all(job.max_timeouts == mutation_module.MUTANT_MAX_TIMEOUTS for job in jobs[1:])
    looping = {"i -= 1", "i *= 1", "i += 0"}
    for position, result in enumerate(report.mutants, start=1):
        outcomes = results[position]
        timeouts = [o for o in outcomes if o.status == "timeout"]
        assert len(timeouts) <= mutation_module.MUTANT_MAX_TIMEOUTS
        if result.mutated in looping:
            assert len(timeouts) == mutation_module.MUTANT_MAX_TIMEOUTS
            assert sum(1 for o in outcomes if is_not_run(o)) >= 21 - 1 - 3
            assert result.status is KILLED, result.description
            assert result.witness is not None
            assert result.witness.outputs["mutant"] == OUTPUT_TIMEOUT
    assert report.mks == 1.0


SCALE = """
from custodes import ensures, requires

@requires("x >= 0")
@requires("x <= 4")
@ensures("result == x * 2.5")
def scale(x: float) -> float:
    if x > 1:
        return x * 2.5
    return x + x * 1.5
"""


def test_real_abstracted_equivalent_mutants_are_checked_in_python() -> None:
    """In real arithmetic x + 1.5x == 2.5x, so `if True` is equivalent; in Python it is not
    (0.7 + 0.7 * 1.5 != 0.7 * 2.5), and Q accepts the mutant's result there."""
    config = CONFIG.model_copy(update={"dynamic_samples": 40})
    executor = CountingExecutor(AuditConfig())
    unit, report = audit(SCALE, executor, config)
    assert report.mode is AnalysisMode.SYMBOLIC
    assert kinds(report)[0] is FindingKind.FLOAT_ABSTRACTION
    always = by_change(report)[("if x > 1", "if True")]
    assert always.status is SURVIVED
    assert always.mode is AnalysisMode.DYNAMIC
    witness = always.witness
    assert witness is not None
    assert witness.note is not None
    assert "real-number abstraction" in witness.note
    x = witness.inputs["x"]
    assert isinstance(x, float)
    assert 0 <= x <= 1
    assert witness.outputs == {"reference": x + x * 1.5, "mutant": x * 2.5}
    assert x + x * 1.5 != x * 2.5
    assert all_hold(unit.spec.postconditions, {"x": x, "result": x * 2.5})
    notice = only(report, FindingKind.FLOAT_ABSTRACTION)
    reclassified = notice.details["reclassified"]
    assert isinstance(reclassified, dict)
    assert reclassified[always.mutant_id] == {"symbolic": "equivalent", "concrete": "survived"}
    for result in report.mutants:
        if result.status is EQUIVALENT:
            assert result.mode is AnalysisMode.SYMBOLIC


# ---------------------------------------------------------------------------
# Units without an implementation, and the module's examples
# ---------------------------------------------------------------------------


def test_a_unit_without_implementation_has_no_score(executor: CountingExecutor) -> None:
    [unit] = load_smtlib_source(
        '(set-info :custodes-function "f")\n(declare-const x Int)\n'
        "(declare-const result Int)\n(assert (>= result x))\n"
    )
    report = audit_mutations(unit, CONFIG, executor)
    check_report_invariants(unit, report, CONFIG)
    assert report.mks is None
    assert report.fallback_reason == "no implementation"
    assert report.mutants == []
    assert report.findings == []
    assert report.threshold == CONFIG.min_mks


NON_EMPTY_NAME = """
from custodes import ensures, requires

@requires("len(name) <= 3")
@ensures("result >= 0")
def greeting_len(name: str) -> int:
    if {test}:
        return len(name) + 7
    return 5
"""


@pytest.mark.parametrize("test", ['name > ""', '"" < name'], ids=["name-gt-empty", "empty-lt-name"])
def test_survivors_of_a_comparison_with_the_empty_string_have_replayed_witnesses(
    test: str, executor: CountingExecutor
) -> None:
    """Z3 evaluates ``"" < name`` in one pass to ``If("" == "a", ...)``, not to a literal.

    The witness reader used to stop there, so every survivor of the common
    "non-empty string" test had the empty witness ``{} -> {}`` and no replay.
    """
    unit, report = audit(NON_EMPTY_NAME.format(test=test), executor)
    assert report.mode is AnalysisMode.SYMBOLIC
    survivors = [m for m in report.mutants if m.status is SURVIVED]
    assert len(survivors) >= 5
    for survivor in survivors:
        witness = survivor.witness
        assert witness is not None
        assert set(witness.inputs) == {"name"}, (survivor.mutant_id, witness)
        assert set(witness.outputs) == {"reference", "mutant"}, (survivor.mutant_id, witness)
        assert witness.replayed is True, (survivor.mutant_id, witness.note)
        assert witness.replay_matches is True, (survivor.mutant_id, witness.note)
        assert "could not be read" not in (witness.note or "")
    check_genuine_survivors(unit, report, executor)


def test_examples_in_the_module_docstrings() -> None:
    failures, _ = doctest.testmod(mutation_module)
    assert failures == 0
