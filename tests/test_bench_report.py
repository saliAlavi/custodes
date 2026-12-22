"""The benchmark report (``custodes bench --report-md``) and test-suite tasks (expansion M5).

The renderer is tested on reports built here; the end-to-end tests run the real bench
(Z3, the sandbox, pytest) on the shipped regression corpus and on a smaller suite twice,
to check that the Markdown is byte-for-byte the same.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from custodes import cli
from custodes.bench.failure_modes import (
    REPORTED_MODES,
    mode_order,
    spec_failure_modes,
    suite_failure_modes,
)
from custodes.bench.runner import load_corpus, parse_corpus, parse_suite, run_suite
from custodes.bench.schema import (
    CandidateResult,
    Domain,
    ModelBenchReport,
    ModelTaskResult,
    MutantExample,
    RewardBreakdown,
    SuiteReport,
    TaskResult,
    TestSuiteResult,
    TestSuiteTask,
    TrapKind,
    TrapResult,
)
from custodes.config import AuditConfig
from custodes.errors import BenchReportError, SpecParseError
from custodes.llm.generator import GeneratedSpec, SpecGenerator
from custodes.reporting.markdown import (
    MAX_LISTED_EXAMPLES,
    Provenance,
    collect_provenance,
    generated_at,
    render_bench_markdown,
)
from custodes.reporting.models import (
    AuditTestsReport,
    Finding,
    FindingKind,
    MutationTesting,
    Severity,
    TargetFunctionMutation,
    Witness,
)

REGRESSION = load_corpus("regression")
PROVENANCE = Provenance(
    command="custodes bench --suite demo --evaluate-traps --report-md r.md",
    generated="2027-01-01T00:00:00Z",
    fixed_time=True,
    custodes="0.1.0",
    python="CPython 3.11.0",
    z3="4.13.0",
    pytest="8.0.0",
    platform="linux-x86_64",
    seed=42,
    timeout_ms=5000,
    max_mutants=50,
    min_mks=0.85,
    sandbox="linux-rlimit",
)


def gate(kind: str) -> RewardBreakdown:
    """A reward the validity gate rejected with ``kind``."""
    return RewardBreakdown(validity_gate_passed=False, gate_failure=kind, total_reward=0.0)


def passed_gate(**fields: object) -> RewardBreakdown:
    """A reward that passed the gate; equivalent to the gold unless ``fields`` say otherwise."""
    values: dict[str, object] = {
        "validity_gate_passed": True,
        "impl_consistency": 1.0,
        "mks": 1.0,
        "mks_component": 0.3,
        "pre_equivalent": True,
        "post_credit": 0.3,
        "post_relation": "equivalent",
        "total_reward": 1.0,
    }
    values.update(fields)
    return RewardBreakdown.model_validate(values)


def survivor(mutant_id: str, original: str = "a + b", mutated: str = "a - b") -> MutantExample:
    """A surviving mutant with a witness."""
    return MutantExample(
        mutant_id=mutant_id,
        line=3,
        original=original,
        mutated=mutated,
        witness=Witness(inputs={"a": 1, "b": 2}, outputs={"reference": 3, "mutant": -1}),
    )


# ---------------------------------------------------------------------------
# Failure modes
# ---------------------------------------------------------------------------


def test_a_rejected_spec_has_its_gate_failure_as_its_one_failure_mode() -> None:
    assert spec_failure_modes(gate("VACUOUS_PRECONDITION"), min_mks=0.85) == (
        "VACUOUS_PRECONDITION",
    )
    assert spec_failure_modes(gate("UNDECIDED_GATE_CHECK: vacuity"), min_mks=0.85) == ("UNKNOWN",)


def test_a_scored_spec_shows_each_way_it_falls_short() -> None:
    assert spec_failure_modes(passed_gate(), min_mks=0.85) == ()
    weak = passed_gate(
        mks=0.5, post_relation="gold_implies_candidate", post_credit=0.15, impl_consistency=0.0
    )
    assert spec_failure_modes(weak, min_mks=0.85) == (
        "WEAK_SPEC",
        "IMPL_VIOLATION",
        "POSTCONDITION_DISAGREEMENT",
    )
    assert spec_failure_modes(passed_gate(pre_equivalent=False), min_mks=0.85) == (
        "PRECONDITION_DISAGREEMENT",
    )
    # Undecided comparisons are UNKNOWN, never a pass.
    assert spec_failure_modes(
        passed_gate(pre_equivalent=None, post_relation="unknown"), min_mks=0.85
    ) == ("UNKNOWN",)


def test_failure_modes_of_an_audit_tests_report_include_unknown_mutants() -> None:
    finding = Finding(
        kind=FindingKind.NO_ASSERTIONS, severity=Severity.CRITICAL, function="t", message="m"
    )
    undecided = Finding(
        kind=FindingKind.SOLVER_UNKNOWN, severity=Severity.WARNING, function="t", message="m"
    )
    function = TargetFunctionMutation(
        function="f", module="m", path="m.py", line=1, killed=9, survived=0, unknown=3, mks=1.0
    )
    report = AuditTestsReport(
        version="0",
        findings=[finding, undecided],
        mutation=MutationTesting(requested=True, functions=[function]),
    )
    assert suite_failure_modes(report) == ("NO_ASSERTIONS", "UNKNOWN")


def test_every_failure_mode_sorts_in_one_fixed_order() -> None:
    assert sorted(
        ["WEAK_TEST_SUITE", "ZZZ", "UNKNOWN", "VACUOUS_PRECONDITION"], key=mode_order
    ) == [
        "VACUOUS_PRECONDITION",
        "UNKNOWN",
        "WEAK_TEST_SUITE",
        "ZZZ",
    ]


# ---------------------------------------------------------------------------
# Test-suite tasks in a suite file
# ---------------------------------------------------------------------------

_TESTS_RECORD = {
    "kind": "tests",
    "task_id": "t",
    "domain": "fintech",
    "description": "d",
    "target": [{"path": "pricing.py", "source": "def f(x: int) -> int:\n    return x\n"}],
    "tests": [{"path": "test_pricing.py", "source": "def test_f():\n    pass\n"}],
    "planted": ["WEAK_TEST_SUITE", "NO_ASSERTIONS", "NO_ASSERTIONS"],
}


def test_a_suite_file_holds_spec_tasks_and_test_suite_tasks() -> None:
    spec_line = (
        (Path(cli.__file__).parent / "bench" / "datasets" / "regression.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()[0]
    )
    spec_record = json.loads(spec_line)
    spec_record["kind"] = "spec"  # optional for a spec task
    text = json.dumps(spec_record) + "\n\n" + json.dumps(_TESTS_RECORD) + "\n"
    corpus = parse_corpus(text)
    assert [t.task_id for t in corpus.tasks] == ["regression-clamp"]
    (task,) = corpus.test_tasks
    assert task.planted == ["NO_ASSERTIONS", "WEAK_TEST_SUITE"]
    assert task.target_path == "pricing.py"
    # The spec-only reader keeps its old meaning.
    assert [t.task_id for t in parse_suite(text)] == ["regression-clamp"]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"kind": "unit"}, 'kind must be "spec" or "tests"'),
        ({"planted": ["VACUOUS_PRECONDITION"]}, "cannot plant VACUOUS_PRECONDITION"),
        ({"tests": [{"path": "checks.py", "source": ""}]}, "is not named `test_*.py`"),
        ({"target": [{"path": "../pricing.py", "source": ""}]}, "relative path of a `.py` file"),
        ({"target": [{"path": "my-module.py", "source": ""}]}, "not a Python module"),
        ({"target": [{"path": "pricing.py", "source": "def ("}]}, "not valid Python"),
        (
            {"target": [{"path": "a/x.py", "source": ""}, {"path": "b/y.py", "source": ""}]},
            "one package directory",
        ),
        ({"target": [{"path": "tests/x.py", "source": ""}]}, "where the tests go"),
    ],
)
def test_an_invalid_test_suite_task_names_its_problem(
    change: dict[str, object], message: str
) -> None:
    with pytest.raises(SpecParseError) as raised:
        parse_corpus(json.dumps({**_TESTS_RECORD, **change}), origin="s.jsonl")
    assert message in str(raised.value)
    assert raised.value.line == 1


def test_task_ids_are_unique_across_both_kinds() -> None:
    spec = (
        (Path(cli.__file__).parent / "bench" / "datasets" / "regression.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()[0]
    )
    duplicate = {**_TESTS_RECORD, "task_id": "regression-clamp"}
    with pytest.raises(SpecParseError, match="duplicate task_id `regression-clamp`"):
        parse_corpus(spec + "\n" + json.dumps(duplicate))


def test_the_shipped_regression_corpus_plants_every_reported_mode() -> None:
    planted = {mode for task in REGRESSION.test_tasks for mode in task.planted}
    traps = {trap.kind for task in REGRESSION.tasks for trap in task.traps}
    assert {"NO_ASSERTIONS", "TAUTOLOGICAL_ASSERTION", "OVER_MOCKED_TEST"} <= planted
    assert {TrapKind.VACUOUS, TrapKind.TAUTOLOGICAL, TrapKind.WEAK} <= traps
    assert any(not task.planted for task in REGRESSION.test_tasks)  # a good suite too


# ---------------------------------------------------------------------------
# The Markdown
# ---------------------------------------------------------------------------


def suite_report() -> SuiteReport:
    """A small suite report: a gold spec, two traps, a test suite."""
    gold = passed_gate()
    weak = passed_gate(
        mks=0.4, post_relation="gold_implies_candidate", post_credit=0.15, total_reward=0.55
    )
    task = TaskResult(
        task_id="clamp",
        domain=Domain.ALGORITHMS,
        gold=gold,
        traps=[
            TrapResult(
                trap_id="vacuous",
                kind=TrapKind.VACUOUS,
                reward=gate("VACUOUS_PRECONDITION"),
                caught=True,
                failure_modes=["VACUOUS_PRECONDITION"],
            ),
            TrapResult(
                trap_id="weak|range",
                kind=TrapKind.WEAK,
                reward=weak,
                caught=True,
                failure_modes=["WEAK_SPEC", "POSTCONDITION_DISAGREEMENT"],
                surviving_mutants=[survivor("M001", "s == '```'", "s != '```'"), survivor("M002")],
            ),
        ],
    )
    suite = TestSuiteResult(
        task_id="tests-weak",
        domain=Domain.FINTECH,
        planted=["WEAK_TEST_SUITE"],
        found=["WEAK_TEST_SUITE"],
        caught=True,
        mks=0.3,
        surviving_mutants=[
            MutantExample(mutant_id="M004", line=5, original="percent < 0", mutated="percent <= 0")
        ],
    )
    return SuiteReport(
        suite="demo",
        evaluate_traps=True,
        tasks=[task],
        test_suites=[suite],
        gold_pass_rate=1.0,
        trap_catch_rate=1.0,
        traps_total=2,
        traps_caught=2,
        wall_time_s=12.5,
    )


def test_the_report_counts_every_failure_mode_by_kind_of_result() -> None:
    text = render_bench_markdown(suite_report(), PROVENANCE)
    assert text.startswith("# Custodes benchmark report: `demo`\n")
    assert text.endswith("\n")
    assert not text.endswith("\n\n")
    assert "| Failure mode | Gold specs | Traps | Test suites | Meaning |" in text
    for mode in REPORTED_MODES:  # always listed, found or not
        assert f"| `{mode}` |" in text
    assert "| `VACUOUS_PRECONDITION` | 0 | 1 | 0 |" in text
    assert "| `WEAK_SPEC` | 0 | 1 | 0 |" in text
    assert "| `UNKNOWN` | 0 | 0 | 0 |" in text
    assert "| `WEAK_TEST_SUITE` | 0 | 0 | 1 |" in text  # a mode found, beyond the fixed rows
    assert "| *scored* | 1 | 2 | 1 | |" in text
    assert "**PASSED**" in text
    assert "| Test suites judged as planted | 1 of 1 |" in text
    # No wall-clock time anywhere: the document is deterministic.
    assert "12.5" not in text


def test_code_in_the_report_cannot_break_its_tables_or_fences() -> None:
    text = render_bench_markdown(suite_report(), PROVENANCE)
    assert "trap `weak\\|range` (weak)" in text
    assert "````diff\n- s == '```'\n+ s != '```'\n````" in text  # a fence longer than ```
    assert "Witness: `a=1, b=2 -> reference=3, mutant=-1`" in text


def test_surviving_mutants_are_shown_round_robin_up_to_the_limit() -> None:
    report = suite_report()
    many = [survivor(f"M{i:03}") for i in range(3)]
    tasks = [
        report.tasks[0].model_copy(update={"task_id": f"task-{n}", "gold_surviving_mutants": many})
        for n in range(5)
    ]
    text = render_bench_markdown(report.model_copy(update={"tasks": tasks}), PROVENANCE)
    shown = len(re.findall(r"^`{3,}diff$", text, flags=re.MULTILINE))
    assert shown == MAX_LISTED_EXAMPLES
    # Every row's first survivor comes before any row's third.
    for n in range(5):
        assert f"**`task-{n}`, gold**: `M000`" in text
    assert "`M002`" not in text.split("## Surviving mutants")[1].split("## Reproducibility")[0]
    assert "more in the JSON report." in text


def test_the_report_records_what_reproduces_the_run() -> None:
    text = render_bench_markdown(suite_report(), PROVENANCE)
    section = text.split("## Reproducibility")[1]
    for row in (
        "| Command | `custodes bench --suite demo --evaluate-traps --report-md r.md` |",
        "| Generated | 2027-01-01T00:00:00Z (`SOURCE_DATE_EPOCH`) |",
        "| z3-solver | 4.13.0 |",
        "| pytest | 8.0.0 |",
        "| Random seed | 42 |",
        "| Z3 time limit | 5000 ms per query |",
        "| Mutants per function | at most 50 |",
        "| Minimum kill score | 0.85 |",
        "| Sandbox mode | `linux-rlimit` |",
    ):
        assert row in section
    assert "Model" not in section


def test_a_model_report_names_the_model_and_the_skipped_test_suites() -> None:
    candidate = CandidateResult(
        index=0,
        ensures=["result >= 0"],
        reward=passed_gate(mks=0.2, total_reward=0.4),
        failure_modes=["WEAK_SPEC"],
        surviving_mutants=[survivor("M001")],
    )
    report = ModelBenchReport(
        suite="demo",
        model="claude-opus-5-5",
        samples=1,
        tasks=[
            ModelTaskResult(
                task_id="clamp", domain=Domain.ALGORITHMS, candidates=[candidate], mean_reward=0.4
            )
        ],
        test_suites_skipped=2,
        mean_reward=0.4,
        domain_mean_reward={"algorithms": 0.4},
    )
    provenance = replace(PROVENANCE, model="claude-opus-5-5", samples=1)
    text = render_bench_markdown(report, provenance)
    assert "| Failure mode | Candidates | Meaning |" in text
    assert "| `WEAK_SPEC` | 1 |" in text
    assert "Model `claude-opus-5-5`: mean reward **0.4000**" in text
    assert "2 test-suite tasks of the suite were not scored" in text
    assert "| Model | `claude-opus-5-5`, 1 samples per task |" in text
    assert "a rerun scores new candidates" in text


def test_the_time_comes_from_source_date_epoch_when_it_is_set() -> None:
    assert generated_at({"SOURCE_DATE_EPOCH": "1798000000"}) == ("2026-12-23T04:26:40Z", True)
    now, fixed = generated_at({})
    assert not fixed
    assert now.endswith("Z")
    for bad in ("soon", "-1", "1.5"):
        with pytest.raises(BenchReportError, match="SOURCE_DATE_EPOCH"):
            generated_at({"SOURCE_DATE_EPOCH": bad})


def test_provenance_reads_this_interpreter() -> None:
    provenance = collect_provenance(
        AuditConfig(random_seed=7),
        command=["bench", "--suite", "a b"],
        sandbox="posix-basic",
        environ={"SOURCE_DATE_EPOCH": "0"},
    )
    assert provenance.command == "custodes bench --suite 'a b'"
    assert provenance.seed == 7
    assert provenance.generated == "1970-01-01T00:00:00Z"
    assert provenance.z3 != "unknown"
    assert provenance.python.split()[1].startswith("3.")


# ---------------------------------------------------------------------------
# End to end: the real bench
# ---------------------------------------------------------------------------


@pytest.mark.slow
def test_the_regression_corpus_catches_every_planted_failure() -> None:
    report = run_suite("regression", evaluate_traps=True, jobs=1)
    assert report.failure_reasons == []
    assert report.passed
    assert all(task.gold_failure_modes == [] for task in report.tasks)
    for suite in report.test_suites:
        assert set(suite.planted) <= set(suite.found), suite.task_id
        assert suite.caught
        if not suite.planted:
            assert suite.passed
            assert suite.found == []
        else:
            assert suite.surviving_mutants, suite.task_id
    trap_modes = {
        mode for task in report.tasks for trap in task.traps for mode in trap.failure_modes
    }
    assert {"VACUOUS_PRECONDITION", "TAUTOLOGICAL_POSTCONDITION", "WEAK_SPEC"} <= trap_modes
    assert "UNKNOWN" not in trap_modes


def _small_suite(tmp_path: Path) -> Path:
    """One spec task (gold and two traps) and two test-suite tasks of the regression corpus."""
    lines = (
        (Path(cli.__file__).parent / "bench" / "datasets" / "regression.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    records = [json.loads(line) for line in lines]
    fee = next(r for r in records if r["task_id"] == "regression-card-fee")
    fee["traps"] = fee["traps"][:2]
    chosen = [fee] + [
        r for r in records if r["task_id"] in ("regression-tests-good", "regression-tests-weak")
    ]
    path = tmp_path / "small.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in chosen), encoding="utf-8")
    return path


@pytest.mark.slow
def test_the_markdown_report_is_the_same_bytes_on_every_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    suite = _small_suite(tmp_path)
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1798000000")
    runner = CliRunner()
    report = tmp_path / "report.md"  # the same command (the path is part of it), twice
    outputs = []
    for jobs in (1, 2):  # `--jobs` changes how tasks run, not what they give
        result = runner.invoke(
            cli.app,
            [
                "bench",
                "--suite",
                str(suite),
                "--evaluate-traps",
                "--report-md",
                str(report),
                "--jobs",
                str(jobs),
            ],
        )
        assert result.exit_code == 0, result.output
        outputs.append(report.read_bytes())
        report.unlink()
    assert outputs[0] == outputs[1]
    text = outputs[0].decode("utf-8")
    assert "\r" not in text
    assert f"--report-md {report}" in text
    assert "| `WEAK_TEST_SUITE` | 0 | 0 | 1 |" in text  # a suite, not a spec
    assert "| `VACUOUS_PRECONDITION` | 0 | 1 | 0 |" in text
    assert "## Surviving mutants" in text


def test_an_unwritable_report_path_is_an_error(tmp_path: Path) -> None:
    suite = tmp_path / "one.jsonl"
    suite.write_text(json.dumps({**_TESTS_RECORD, "planted": []}) + "\n", encoding="utf-8")
    result = CliRunner().invoke(
        cli.app,
        ["bench", "--suite", str(suite), "--report-md", str(tmp_path / "missing" / "r.md")],
    )
    assert result.exit_code == 2
    assert "cannot write the benchmark report to" in result.output


def test_a_bad_source_date_epoch_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    suite = tmp_path / "one.jsonl"
    suite.write_text(json.dumps({**_TESTS_RECORD, "planted": []}) + "\n", encoding="utf-8")
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "tomorrow")
    result = CliRunner().invoke(
        cli.app, ["bench", "--suite", str(suite), "--report-md", str(tmp_path / "r.md")]
    )
    assert result.exit_code == 2
    assert "SOURCE_DATE_EPOCH must be a whole number of seconds" in result.output


class _OneSample:
    """A generator that returns the gold spec of the clamp task (LLM calls are faked)."""

    model = "fake-model"

    def generate(self, requirement: str, signature: str, n: int) -> list[GeneratedSpec]:
        return [GeneratedSpec(requires=["lo <= hi"], ensures=["lo <= result <= hi"], raw="{}")] * n


def test_a_model_run_writes_the_report_and_skips_test_suites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines = (
        (Path(cli.__file__).parent / "bench" / "datasets" / "regression.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    suite = tmp_path / "mixed.jsonl"
    suite.write_text(
        lines[0] + "\n" + json.dumps({**_TESTS_RECORD, "planted": []}) + "\n", encoding="utf-8"
    )

    def generator_for(model: str, *, api_key: str | None = None) -> SpecGenerator:
        return _OneSample()

    monkeypatch.setattr(cli, "generator_for", generator_for)
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "0")
    report = tmp_path / "model.md"
    result = CliRunner().invoke(
        cli.app,
        [
            "bench",
            "--suite",
            str(suite),
            "--model",
            "fake-model",
            "--samples",
            "1",
            "--report-md",
            str(report),
            "--jobs",
            "1",
        ],
    )
    assert result.exit_code == 0, result.output
    text = report.read_text(encoding="utf-8")
    assert "| `WEAK_SPEC` | 1 |" in text
    assert "1 test-suite task of the suite was not scored" in text
    assert "| Model | `fake-model`, 1 samples per task |" in text
    assert "--model fake-model --samples 1" in text


def test_the_test_suite_task_class_is_not_collected_by_pytest() -> None:
    assert TestSuiteTask.__test__ is False
    assert TestSuiteResult.__test__ is False
