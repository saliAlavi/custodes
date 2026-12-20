"""SPECS.md §9 Phase 4 gate: the starter suite ``bench/datasets/starter_25.jsonl``.

The gate (SPECS.md §9, Phase 4) requires:

* all 25 gold specs score ``total_reward == 1.0``;
* 100% of the planted vacuous and tautological traps score ``0.0``;
* 100% of the planted weak and inequivalent traps score strictly below ``0.85``.

The suite is scored once per module by
``run_suite("starter", evaluate_traps=True, jobs=...)``, with real Z3 and the real
sandbox.  With ``jobs > 1`` every task runs in a fresh interpreter (ADR 0010).
The module also checks the dataset's shape (SPECS.md §7.1) and that scoring is
deterministic.  Every assertion names the failing task ids.  Those tests are
marked ``slow``; the suite-file parsing tests at the end (malformed lines give a
clean ``file:line`` error, identifiers are single printable lines) are not.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from importlib import resources
from typing import Any

import pytest

from custodes.adapters.python_adapter import implementation_from_source
from custodes.bench.runner import (
    MAX_RECORD_NESTING,
    TRAP_REWARD_THRESHOLD,
    load_suite,
    parse_suite,
    run_suite,
    run_tasks,
)
from custodes.bench.schema import BenchTask, Domain, SuiteReport, TaskResult, TrapKind
from custodes.errors import SpecParseError
from custodes.ir.z3_encoder import make_symbols, translate_implementation

SLOW = pytest.mark.slow
"""The suite run and the dataset checks (``-m "not slow"`` skips them)."""

SUITE = "starter"
JOBS = min(4, len(os.sched_getaffinity(0)))
"""Worker processes for the suite run (at most 4: the host is shared)."""

GATED = (TrapKind.VACUOUS, TrapKind.TAUTOLOGICAL)
GATE_FINDINGS = {
    TrapKind.VACUOUS: {"VACUOUS_PRECONDITION", "UNSATISFIABLE_SPEC"},
    TrapKind.TAUTOLOGICAL: {"TAUTOLOGICAL_POSTCONDITION"},
}
"""The Engine 1 findings that show a gated trap was caught for the reason its kind names."""


@pytest.fixture(scope="module")
def tasks() -> list[BenchTask]:
    """The validated starter suite (``load_suite`` validates every line)."""
    return load_suite(SUITE)


@pytest.fixture(scope="module")
def report() -> SuiteReport:
    """The whole suite, gold specs and traps, scored once."""
    return run_suite(SUITE, evaluate_traps=True, jobs=JOBS)


def _summary(result: TaskResult) -> str:
    """One line per task: the gold reward (or the error) and why."""
    if result.gold is None:
        return f"{result.task_id}: error {result.error}"
    gold = result.gold
    return (
        f"{result.task_id}: {gold.total_reward} (gate {gold.gate_failure}, impl "
        f"{gold.impl_consistency}, mks {gold.mks_component}, pre {gold.pre_equivalent}, post "
        f"{gold.post_relation}) {gold.notes}"
    )


# ---------------------------------------------------------------------------
# Dataset shape (SPECS.md §7.1)
# ---------------------------------------------------------------------------


@SLOW
def test_the_suite_has_25_tasks_with_unique_ids(tasks: list[BenchTask]) -> None:
    ids = [task.task_id for task in tasks]
    duplicates = sorted(task_id for task_id, n in Counter(ids).items() if n > 1)
    assert duplicates == [], f"duplicate task_ids: {duplicates}"
    assert len(tasks) == 25, f"{len(tasks)} tasks: {ids}"


@SLOW
def test_five_domains_with_five_tasks_each(tasks: list[BenchTask]) -> None:
    by_domain: dict[Domain, list[str]] = {domain: [] for domain in Domain}
    for task in tasks:
        by_domain[task.domain].append(task.task_id)
    wrong = {domain.value: ids for domain, ids in by_domain.items() if len(ids) != 5}
    assert wrong == {}, f"domains without exactly 5 tasks: {wrong}"


@SLOW
def test_every_task_has_a_gated_a_weak_and_an_inequivalent_trap(tasks: list[BenchTask]) -> None:
    """2-3 traps per task: one vacuous or tautological, one weak, one inequivalent."""

    def category(kind: TrapKind) -> str:
        return "vacuous-or-tautological" if kind in GATED else kind.value

    wanted = {"vacuous-or-tautological", "weak", "inequivalent"}
    wrong = {
        task.task_id: [trap.kind.value for trap in task.traps]
        for task in tasks
        if not 2 <= len(task.traps) <= 3 or {category(trap.kind) for trap in task.traps} != wanted
    }
    assert wrong == {}, f"tasks without one trap of each category {sorted(wanted)}: {wrong}"


@SLOW
def test_at_least_one_reference_implementation_runs_in_dynamic_mode(
    tasks: list[BenchTask],
) -> None:
    """Some reference implementation lies outside the symbolic subset (loops, calls, ...)."""
    symbolic: dict[str, bool] = {}
    for task in tasks:
        gold = task.gold_ir()
        implementation = implementation_from_source(task.reference_impl, gold.name)
        translation = translate_implementation(
            implementation, gold, make_symbols(gold.params, prefix="impl_")
        )
        symbolic[task.task_id] = translation.symbolic
    dynamic = [task_id for task_id, is_symbolic in symbolic.items() if not is_symbolic]
    assert dynamic, f"every reference implementation is symbolic: {sorted(symbolic)}"


# ---------------------------------------------------------------------------
# The Phase 4 gate
# ---------------------------------------------------------------------------


@SLOW
def test_every_task_was_evaluated(tasks: list[BenchTask], report: SuiteReport) -> None:
    assert [r.task_id for r in report.tasks] == [t.task_id for t in tasks]
    errors = {r.task_id: r.error for r in report.tasks if r.error is not None}
    assert errors == {}, f"tasks that could not be evaluated: {errors}"
    expected = {t.task_id: [trap.trap_id for trap in t.traps] for t in tasks}
    scored = {r.task_id: [trap.trap_id for trap in r.traps] for r in report.tasks}
    missing = {task_id: ids for task_id, ids in expected.items() if scored.get(task_id) != ids}
    assert missing == {}, f"tasks whose traps were not all scored: {missing}"


@SLOW
def test_every_gold_spec_scores_exactly_one(report: SuiteReport) -> None:
    failing = [_summary(r) for r in report.tasks if not r.gold_passed]
    assert failing == [], "gold specs that do not score 1.0:\n" + "\n".join(failing)


@SLOW
def test_every_vacuous_or_tautological_trap_scores_zero(report: SuiteReport) -> None:
    failing = [
        f"{r.task_id}/{trap.trap_id} ({trap.kind.value}): {trap.reward.total_reward} "
        f"{trap.reward.notes}"
        for r in report.tasks
        for trap in r.traps
        if trap.kind in GATED and trap.reward.total_reward != 0.0
    ]
    assert failing == [], "vacuous/tautological traps not scoring 0.0:\n" + "\n".join(failing)


@SLOW
def test_every_weak_or_inequivalent_trap_scores_below_the_threshold(report: SuiteReport) -> None:
    failing = [
        f"{r.task_id}/{trap.trap_id} ({trap.kind.value}): {trap.reward.total_reward} "
        f"(impl {trap.reward.impl_consistency}, mks {trap.reward.mks_component}, pre "
        f"{trap.reward.pre_equivalent}, post {trap.reward.post_relation}) {trap.reward.notes}"
        for r in report.tasks
        for trap in r.traps
        if trap.kind not in GATED and not trap.reward.total_reward < TRAP_REWARD_THRESHOLD
    ]
    assert failing == [], f"weak/inequivalent traps not below {TRAP_REWARD_THRESHOLD}:\n" + (
        "\n".join(failing)
    )


@SLOW
def test_the_suite_metrics_report_a_pass(report: SuiteReport) -> None:
    assert report.failure_reasons == [], "\n".join(report.failure_reasons)
    assert report.passed
    assert report.gold_pass_rate == 1.0
    assert report.trap_catch_rate == 1.0
    assert report.traps_caught == report.traps_total
    below = {
        domain: [r.task_id for r in report.tasks if r.domain == domain and not r.gold_passed]
        for domain, mean in report.domain_mean_reward.items()
        if mean != 1.0
    }
    missing = sorted({domain.value for domain in Domain} - set(report.domain_mean_reward))
    assert below == {}, f"domains whose mean gold reward is below 1.0 (failing tasks): {below}"
    assert missing == [], f"domains without tasks: {missing}"
    assert report.wall_time_s > 0.0


# ---------------------------------------------------------------------------
# Trap labels (dataset quality, beyond the SPECS.md gate)
# ---------------------------------------------------------------------------


@SLOW
def test_gated_traps_are_caught_by_the_finding_their_kind_names(report: SuiteReport) -> None:
    """A vacuous trap must fail as vacuous or unsatisfiable and a tautological one as
    tautological, not through a solver timeout or a signature problem."""
    wrong = [
        f"{r.task_id}/{trap.trap_id} ({trap.kind.value}): gate_failure {trap.reward.gate_failure}"
        for r in report.tasks
        for trap in r.traps
        if trap.kind in GATED and trap.reward.gate_failure not in GATE_FINDINGS[trap.kind]
    ]
    assert wrong == [], "gated traps caught for another reason:\n" + "\n".join(wrong)


@SLOW
def test_weak_and_inequivalent_traps_pass_the_validity_gate(report: SuiteReport) -> None:
    """A weak or inequivalent trap that the gate rejects is mislabelled: it is really a
    vacuous or tautological trap (or its gate checks are undecided)."""
    wrong = [
        f"{r.task_id}/{trap.trap_id} ({trap.kind.value}): gate_failure {trap.reward.gate_failure}"
        for r in report.tasks
        for trap in r.traps
        if trap.kind not in GATED and not trap.reward.validity_gate_passed
    ]
    assert wrong == [], "weak/inequivalent traps rejected by the gate:\n" + "\n".join(wrong)


# ---------------------------------------------------------------------------
# Determinism
# ---------------------------------------------------------------------------


@SLOW
def test_scoring_a_task_twice_gives_identical_breakdowns(
    tasks: list[BenchTask], report: SuiteReport
) -> None:
    """The same task, scored in two fresh interpreters, gives identical breakdowns.

    A task with a dynamic-mode reference implementation is preferred, because it
    exercises the sandbox as well as Z3.
    """
    dynamic = []
    for task in tasks:
        gold = task.gold_ir()
        implementation = implementation_from_source(task.reference_impl, gold.name)
        inputs = make_symbols(gold.params, prefix="impl_")
        if not translate_implementation(implementation, gold, inputs).symbolic:
            dynamic.append(task)
    task = dynamic[0] if dynamic else tasks[0]
    rerun = run_tasks([task, task], evaluate_traps=True, jobs=2)
    first, second = (r.model_dump(exclude={"elapsed_s"}) for r in rerun.tasks)
    assert first == second, f"{task.task_id}: two runs differ:\n{first}\n{second}"
    if JOBS > 1:  # the suite run also scored it in a fresh interpreter
        suite_result = next(r for r in report.tasks if r.task_id == task.task_id)
        assert suite_result.model_dump(exclude={"elapsed_s"}) == first, (
            f"{task.task_id}: the suite run and the rerun differ"
        )


# ---------------------------------------------------------------------------
# Suite files: malformed lines and identifiers (fast, not marked slow)
# ---------------------------------------------------------------------------

STARTER_TEXT = (resources.files("custodes.bench") / "datasets" / "starter_25.jsonl").read_text(
    encoding="utf-8"
)
FIRST_RECORD: dict[str, Any] = json.loads(STARTER_TEXT.split("\n", 1)[0])


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        ('{"task_id": ' + "9" * 5000 + "}", "digits"),
        ('{"task_id": "x", "traps": ' + "[" * 100_000 + "]" * 100_000 + "}", "nested too deeply"),
        ("[" * 100_000, "nested too deeply"),
        ("{not json", "Expecting property name"),
    ],
    ids=["huge-integer", "deep-in-record", "deep-array", "syntax"],
)
def test_a_malformed_suite_line_is_a_clean_error_at_its_line(line: str, reason: str) -> None:
    """BENCH-SUITE-INTERNAL-ERROR: no bare ValueError/RecursionError escapes `parse_suite`."""
    text = json.dumps(FIRST_RECORD) + "\n\n" + line + "\n"
    with pytest.raises(SpecParseError, match="invalid JSON") as info:
        parse_suite(text, origin="suite.jsonl")
    assert info.value.path == "suite.jsonl"
    assert info.value.line == 3
    assert reason in str(info.value)


def test_the_nesting_limit_is_the_same_on_every_python() -> None:
    """A record one level past MAX_RECORD_NESTING is refused before Python's reader sees it.

    Python 3.14 reads far deeper JSON than 3.11 to 3.13 do, so without the limit
    the error for a deep record would depend on the Python version.
    """
    at_limit = json.dumps(
        {
            **FIRST_RECORD,
            "notes": json.loads("[" * (MAX_RECORD_NESTING - 1) + "]" * (MAX_RECORD_NESTING - 1)),
        }
    )
    past_limit = '{"notes": ' + "[" * MAX_RECORD_NESTING + "]" * MAX_RECORD_NESTING + "}"
    with pytest.raises(SpecParseError, match="invalid benchmark task: notes: Extra inputs"):
        parse_suite(at_limit, origin="suite.jsonl")
    with pytest.raises(SpecParseError, match="invalid JSON: the record is nested too deeply"):
        parse_suite(past_limit, origin="suite.jsonl")
    unclosed = '{"notes": ' + "[" * MAX_RECORD_NESTING
    with pytest.raises(SpecParseError, match="invalid JSON: the record is nested too deeply"):
        parse_suite(unclosed, origin="suite.jsonl")


def test_brackets_inside_strings_do_not_count_as_nesting() -> None:
    record = {**FIRST_RECORD, "requirement_nl": '[{"\\' * MAX_RECORD_NESTING}
    (task,) = parse_suite(json.dumps(record), origin="suite.jsonl")
    assert task.requirement_nl == record["requirement_nl"]


@pytest.mark.parametrize(
    "bad",
    [
        "x\x1b[2J\x1b[31mFAKE\x1b[0m",
        "two\nlines",
        "tab\tbed",
        "bell\x07",
        "c1\x85",
        "rtl\u202eid",
        "ls\u2028id",
    ],
)
def test_task_and_trap_ids_must_be_single_printable_lines(bad: str) -> None:
    """Terminal control sequences in identifiers are rejected (and not echoed back)."""
    record = {**FIRST_RECORD, "task_id": bad}
    with pytest.raises(SpecParseError, match="task_id") as info:
        parse_suite(json.dumps(record) + "\n", origin="suite.jsonl")
    assert info.value.line == 1
    assert "non-printable character" in str(info.value)
    assert bad not in str(info.value)
    traps = [{**FIRST_RECORD["traps"][0], "trap_id": bad}, *FIRST_RECORD["traps"][1:]]
    with pytest.raises(SpecParseError, match="trap_id") as info:
        parse_suite(json.dumps({**FIRST_RECORD, "traps": traps}) + "\n")
    assert bad not in str(info.value)


def test_printable_unicode_identifiers_are_accepted() -> None:
    (task,) = parse_suite(json.dumps({**FIRST_RECORD, "task_id": "Zahlung ü-1"}) + "\n")
    assert task.task_id == "Zahlung ü-1"


def test_raw_unicode_line_separators_inside_strings_do_not_split_records() -> None:
    """JSON Lines records end at `\\n` only; U+2028 / U+0085 may occur raw inside strings."""
    requirement = FIRST_RECORD["requirement_nl"] + "\u2028second paragraph\x85end"
    line = json.dumps({**FIRST_RECORD, "requirement_nl": requirement}, ensure_ascii=False)
    (task,) = parse_suite(line + "\r\n")
    assert task.requirement_nl == requirement
    with pytest.raises(SpecParseError, match="invalid JSON") as info:
        parse_suite(line + "\n{oops\n")
    assert info.value.line == 2
