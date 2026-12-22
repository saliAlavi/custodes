"""Benchmark execution and metric aggregation (SPECS.md §7, §8.1 ``custodes bench``).

* :func:`load_suite` reads a JSON Lines suite shipped in
  ``custodes/bench/datasets/`` (``<name>.jsonl``, else ``<name>_25.jsonl``:
  the starter suite is ``starter_25.jsonl``) through :mod:`importlib.resources`
  and validates every line as a :class:`~custodes.bench.schema.BenchTask`.
* :func:`evaluate_task` scores a task's gold spec and (optionally) every planted
  trap with :func:`~custodes.bench.reward.compute_rlvr_reward`.
* :func:`load_corpus` / :func:`parse_corpus` also return a suite's test-suite tasks
  (``"kind": "tests"`` records), which :func:`evaluate_test_task` audits with
  ``audit-tests``; :func:`run_tasks` takes both kinds.
* :func:`run_suite` / :func:`run_tasks` evaluate many tasks, sequentially or
  in a process pool, and aggregate a :class:`~custodes.bench.schema.SuiteReport`:
  per-domain mean gold reward, the gold pass rate (reward exactly 1.0) and the
  trap catch rate.
* :func:`score_candidates` scores externally generated candidate specs (e.g.
  by an LLM or an RL policy) for one task; repeated clauses are merged and an
  oversized candidate is rejected unanalysed
  (:func:`~custodes.bench.reward.candidate_size_problem`).
* :func:`score_model` generates candidates for every task with an LLM
  (:class:`~custodes.llm.generator.SpecGenerator`) and scores them
  (``custodes bench --model``) into a
  :class:`~custodes.bench.schema.ModelBenchReport`.  A task whose generation
  fails after the generator's retries becomes an error of that task; the other
  tasks are still generated and scored.

A trap is *caught* when it scores as its kind requires (SPECS.md §9 Phase 4):
vacuous and tautological traps exactly ``0.0``, weak and inequivalent traps
strictly below :data:`TRAP_REWARD_THRESHOLD`.

Determinism: with ``jobs > 1`` every task runs in a fresh interpreter (a
``spawn`` process pool with one task per worker process), so its result does not
depend on which tasks ran before it.  A quantified query's ``unknown`` was
observed to depend on earlier queries in the same process (ADR 0010); the cause
found, definitions that SMT-LIB parsing left in Z3's main context, is fixed
(ADR 0019), and the fresh interpreter is kept as a precaution.  Sequential runs
(``jobs`` ``None`` or ``1``) evaluate all tasks in the calling process.  Results
are always returned in task order.
"""

from __future__ import annotations

import json
import math
import multiprocessing
import re
import tempfile
import time
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import ValidationError

from custodes.bench.failure_modes import spec_failure_modes, suite_failure_modes
from custodes.bench.reward import (
    GATE_GENERATION_ERROR,
    GATE_SPEC_PARSE_ERROR,
    GATE_UNSUPPORTED_SPEC,
    ScoredSpec,
    candidate_size_problem,
    distinct_clauses,
    rejected_reward,
    score_spec,
)
from custodes.bench.schema import (
    MAX_MUTANT_EXAMPLES,
    BenchTask,
    CandidateResult,
    Domain,
    ModelBenchReport,
    ModelTaskResult,
    MutantExample,
    RewardBreakdown,
    SpecSource,
    SuiteReport,
    TaskResult,
    TestSuiteResult,
    TestSuiteTask,
    TrapKind,
    TrapResult,
)
from custodes.config import DEFAULT_CONFIG, AuditConfig
from custodes.errors import AdapterError, CustodesError, LLMUnavailableError, SpecParseError
from custodes.reporting.models import AuditTestsReport, MutantStatus
from custodes.runtime.base import FunctionExecutor
from custodes.runtime.sandbox import SubprocessExecutor

if TYPE_CHECKING:
    from custodes.llm.generator import GeneratedSpec, SpecGenerator

__all__ = [
    "DATASET_PACKAGE",
    "TRAP_REWARD_THRESHOLD",
    "Corpus",
    "available_suites",
    "evaluate_task",
    "evaluate_test_task",
    "load_corpus",
    "load_suite",
    "parse_corpus",
    "parse_suite",
    "run_suite",
    "run_tasks",
    "score_candidates",
    "score_model",
    "trap_caught",
]

TRAP_REWARD_THRESHOLD = 0.85
"""Weak and inequivalent traps are caught when they score strictly below this (SPECS.md §9)."""

DATASET_PACKAGE = "custodes.bench"
"""Package whose ``datasets/`` directory holds the suites."""

_SUITE_SUFFIXES = (".jsonl", "_25.jsonl")
"""File names tried for suite ``name``, in order: ``<name>.jsonl``, ``<name>_25.jsonl``."""

MAX_RECORD_NESTING = 64
"""Deepest nesting of arrays and objects a suite record may have (a valid task needs 5).

Checked before the record is decoded, so a deeper record is the same error on
every Python version: up to 3.13 the reader stops at the recursion limit, while
3.14 reads far deeper records and reports an unclosed one differently.
"""

_JSON_STRING_OR_BRACKET = re.compile(r'"(?:[^"\\]|\\.)*"?|[\[\]{}]')
"""A JSON string (to skip, closed or not) or one bracket of a JSON text."""


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def _datasets() -> Traversable:
    return resources.files(DATASET_PACKAGE) / "datasets"


def _nested_deeper_than(text: str, limit: int) -> bool:
    """Whether the arrays and objects of JSON ``text`` nest more than ``limit`` deep.

    Brackets inside strings do not count. ``text`` need not be valid JSON; an
    unclosed bracket counts as open.
    """
    depth = 0
    for match in _JSON_STRING_OR_BRACKET.finditer(text):
        token = match.group()
        if token in ("[", "{"):
            depth += 1
            if depth > limit:
                return True
        elif token in ("]", "}"):
            depth -= 1
    return False


def available_suites() -> list[str]:
    """Names of the suites shipped in ``bench/datasets/``, as :func:`load_suite` takes them.

    ``<name>_25.jsonl`` is listed as ``<name>`` (``starter_25.jsonl`` is
    ``starter``) unless a ``<name>.jsonl`` exists too; sorted.

    >>> "starter" in available_suites()
    True
    """
    directory = _datasets()
    if not directory.is_dir():
        return []
    stems = {
        entry.name.removesuffix(".jsonl")
        for entry in directory.iterdir()
        if entry.is_file() and entry.name.endswith(".jsonl")
    }
    short = _SUITE_SUFFIXES[1].removesuffix(".jsonl")
    return sorted(
        stem.removesuffix(short)
        if stem.endswith(short) and stem.removesuffix(short) not in stems
        else stem
        for stem in stems
    )


@dataclass(frozen=True)
class Corpus:
    """The records of a suite file: spec tasks and test-suite tasks, each in file order."""

    tasks: list[BenchTask] = field(default_factory=list)
    test_tasks: list[TestSuiteTask] = field(default_factory=list)


def load_suite(name: str = "starter") -> list[BenchTask]:
    """Load and validate the suite ``name`` from ``bench/datasets/``: its spec tasks.

    The file is ``<name>.jsonl`` if it exists, else ``<name>_25.jsonl`` (so
    ``"starter"`` reads ``starter_25.jsonl``).  Test-suite records are validated but
    not returned; :func:`load_corpus` returns them too.

    Raises:
        AdapterError: if no such suite exists or it cannot be read.
        SpecParseError: naming the line of the first invalid record (bad JSON,
            a record that fails :class:`BenchTask` validation, or a duplicate
            ``task_id``).
    """
    return load_corpus(name).tasks


def load_corpus(name: str = "starter") -> Corpus:
    """Load and validate the suite ``name`` from ``bench/datasets/``, both kinds of task.

    Raises:
        AdapterError, SpecParseError: as for :func:`load_suite`.
    """
    if not name or any(sep in name for sep in ("/", "\\")) or name.startswith("."):
        raise AdapterError(f"invalid benchmark suite name {name!r}")
    for suffix in _SUITE_SUFFIXES:
        resource = _datasets() / f"{name}{suffix}"
        if resource.is_file():
            try:
                text = resource.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise AdapterError(f"cannot read benchmark suite `{resource}`: {exc}") from exc
            return parse_corpus(text, origin=f"bench/datasets/{name}{suffix}")
    known = ", ".join(available_suites()) or "none"
    raise AdapterError(f"unknown benchmark suite {name!r} (available: {known})")


def parse_suite(text: str, *, origin: str = "<suite>") -> list[BenchTask]:
    """Parse JSON Lines ``text`` into its validated spec tasks (:func:`parse_corpus`).

    Test-suite records are validated but not returned.

    Raises:
        SpecParseError: as for :func:`parse_corpus`.
    """
    return parse_corpus(text, origin=origin).tasks


def parse_corpus(text: str, *, origin: str = "<suite>") -> Corpus:
    """Parse JSON Lines ``text`` into validated tasks (blank lines are skipped).

    A record whose ``kind`` is ``"tests"`` is a
    :class:`~custodes.bench.schema.TestSuiteTask`; any other record (no ``kind``, or
    ``"kind": "spec"``) is a :class:`~custodes.bench.schema.BenchTask`.

    Records are separated by ``\\n`` (a ``\\r`` before it is ignored), so a
    string may contain a raw U+2028 or U+0085.  Every malformed line is a
    :class:`~custodes.errors.SpecParseError`, including JSON that Python's
    reader refuses for its size (an integer literal of more than
    ``sys.get_int_max_str_digits()`` digits) and a record nested deeper than
    :data:`MAX_RECORD_NESTING`.

    Raises:
        SpecParseError: with ``path=origin`` and the 1-based line of the first
            invalid record or duplicate ``task_id`` (across both kinds).
    """
    tasks: list[BenchTask] = []
    test_tasks: list[TestSuiteTask] = []
    first_line: dict[str, int] = {}
    for number, line in enumerate(text.split("\n"), start=1):
        if not line.strip():
            continue
        if _nested_deeper_than(line, MAX_RECORD_NESTING):
            raise SpecParseError(
                "invalid JSON: the record is nested too deeply to read", path=origin, line=number
            )
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SpecParseError(f"invalid JSON: {exc.msg}", path=origin, line=number) from None
        except ValueError as exc:  # e.g. an integer with more digits than Python converts
            reason = str(exc).split(";", 1)[0]
            raise SpecParseError(f"invalid JSON: {reason}", path=origin, line=number) from None
        except RecursionError:
            raise SpecParseError(
                "invalid JSON: the record is nested too deeply to read", path=origin, line=number
            ) from None
        kind = record.get("kind", "spec") if isinstance(record, dict) else "spec"
        if kind not in ("spec", "tests"):
            raise SpecParseError(
                f'invalid benchmark task: kind must be "spec" or "tests", not {kind!r}',
                path=origin,
                line=number,
            )
        if kind == "spec" and isinstance(record, dict):
            record = {key: value for key, value in record.items() if key != "kind"}
        try:
            task: BenchTask | TestSuiteTask = (
                TestSuiteTask.model_validate(record)
                if kind == "tests"
                else BenchTask.model_validate(record)
            )
        except ValidationError as exc:
            raise SpecParseError(
                f"invalid benchmark task: {_validation_summary(exc)}", path=origin, line=number
            ) from None
        except RecursionError:
            raise SpecParseError(
                "invalid benchmark task: the record is nested too deeply to validate",
                path=origin,
                line=number,
            ) from None
        if task.task_id in first_line:
            raise SpecParseError(
                f"duplicate task_id `{task.task_id}` (first on line {first_line[task.task_id]})",
                path=origin,
                line=number,
            )
        first_line[task.task_id] = number
        if isinstance(task, TestSuiteTask):
            test_tasks.append(task)
        else:
            tasks.append(task)
    return Corpus(tasks, test_tasks)


def _validation_summary(exc: ValidationError) -> str:
    """One line per pydantic error: ``location: message``."""
    parts = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"]) or "record"
        parts.append(f"{location}: {error['msg']}")
    return "; ".join(parts)


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------


def trap_caught(kind: TrapKind, total_reward: float) -> bool:
    """Did a trap of ``kind`` score as required (0.0, or below :data:`TRAP_REWARD_THRESHOLD`)?

    >>> trap_caught(TrapKind.VACUOUS, 0.0), trap_caught(TrapKind.WEAK, 0.85)
    (True, False)
    """
    if kind.must_be_gated:
        return total_reward == 0.0
    return total_reward < TRAP_REWARD_THRESHOLD


def evaluate_task(
    task: BenchTask,
    config: AuditConfig | None = None,
    executor: FunctionExecutor | None = None,
    *,
    evaluate_traps: bool = True,
) -> TaskResult:
    """Score the gold spec of ``task`` and, with ``evaluate_traps``, every planted trap.

    Each spec is scored by :func:`~custodes.bench.reward.compute_rlvr_reward`
    against the gold spec and the reference implementation.  A
    :class:`~custodes.errors.CustodesError` (e.g. the sandbox cannot start)
    is recorded in :attr:`TaskResult.error` instead of being raised, so one
    broken task does not stop a suite.

    Args:
        task: The task.
        config: Engine configuration (:data:`~custodes.config.DEFAULT_CONFIG` when ``None``).
        executor: Sandbox for the reference implementation and its mutants
            (``SubprocessExecutor(config)`` when ``None``).
        evaluate_traps: Also score the traps.
    """
    config = config if config is not None else DEFAULT_CONFIG
    executor = executor if executor is not None else SubprocessExecutor(config)
    started = time.perf_counter()
    try:
        gold = task.gold_ir()
        gold_score = score_spec(gold, gold, task.reference_impl, config=config, executor=executor)
        traps: list[TrapResult] = []
        if evaluate_traps:
            for trap in task.traps:
                scored = score_spec(
                    task.trap_ir(trap), gold, task.reference_impl, config=config, executor=executor
                )
                traps.append(
                    TrapResult(
                        trap_id=trap.trap_id,
                        kind=trap.kind,
                        reward=scored.reward,
                        caught=trap_caught(trap.kind, scored.reward.total_reward),
                        failure_modes=list(scored.failure_modes),
                        surviving_mutants=list(scored.surviving_mutants),
                    )
                )
    except CustodesError as exc:
        return TaskResult(
            task_id=task.task_id,
            domain=task.domain,
            error=f"{type(exc).__name__}: {exc}",
            elapsed_s=time.perf_counter() - started,
        )
    return TaskResult(
        task_id=task.task_id,
        domain=task.domain,
        gold=gold_score.reward,
        gold_failure_modes=list(gold_score.failure_modes),
        gold_surviving_mutants=list(gold_score.surviving_mutants),
        traps=traps,
        elapsed_s=time.perf_counter() - started,
    )


def evaluate_test_task(task: TestSuiteTask, config: AuditConfig | None = None) -> TestSuiteResult:
    """Audit a test-suite task with ``audit-tests`` (its target mutated) and judge it.

    The target and the tests are written into a fresh scratch project (see
    :class:`~custodes.bench.schema.TestSuiteTask`), which is removed afterwards.  The task
    is caught when every planted failure mode is reported
    (:func:`~custodes.bench.failure_modes.suite_failure_modes`), or, with nothing planted,
    when the audit passes.  A :class:`~custodes.errors.CustodesError` (pytest is not
    installed, the sandbox cannot start, ...) is recorded in
    :attr:`~custodes.bench.schema.TestSuiteResult.error`.

    Args:
        task: The task.
        config: Engine configuration (:data:`~custodes.config.DEFAULT_CONFIG` when ``None``):
            seed, Z3 time limit, ``min_mks`` and ``max_mutants``.
    """
    from custodes.api import audit_tests  # here: custodes.api imports this package

    config = config if config is not None else DEFAULT_CONFIG
    started = time.perf_counter()
    try:
        with tempfile.TemporaryDirectory(prefix="custodes-bench-") as scratch:
            root = Path(scratch)
            for source in task.target:
                _write(root / source.path, source.source)
            for test in task.tests:
                _write(root / "tests" / test.path, test.source)
            report = audit_tests(
                [root / "tests"], target=root / task.target_path, config=config, project_root=root
            )
    except CustodesError as exc:
        return TestSuiteResult(
            task_id=task.task_id,
            domain=task.domain,
            planted=task.planted,
            error=f"{type(exc).__name__}: {exc}",
            elapsed_s=time.perf_counter() - started,
        )
    found = list(suite_failure_modes(report))
    scores = [fn.mks for fn in report.mutation.functions if fn.mks is not None]
    return TestSuiteResult(
        task_id=task.task_id,
        domain=task.domain,
        planted=task.planted,
        found=found,
        caught=set(task.planted) <= set(found) if task.planted else report.passed,
        passed=report.passed,
        mks=min(scores) if scores else None,
        surviving_mutants=_suite_survivors(report),
        elapsed_s=time.perf_counter() - started,
    )


def _write(path: Path, text: str) -> None:
    """Write one file of a scratch project (UTF-8), with its directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _suite_survivors(report: AuditTestsReport) -> list[MutantExample]:
    """The first :data:`~custodes.bench.schema.MAX_MUTANT_EXAMPLES` mutants the tests let
    through (no witness: a test run gives none)."""
    survivors = [
        MutantExample(
            mutant_id=mutant.mutant_id,
            line=mutant.line,
            original=mutant.original,
            mutated=mutant.mutated,
        )
        for function in report.mutation.functions
        for mutant in function.mutants
        if mutant.status is MutantStatus.SURVIVED
    ]
    return survivors[:MAX_MUTANT_EXAMPLES]


def _evaluate_isolated(task: BenchTask, config: AuditConfig, evaluate_traps: bool) -> TaskResult:
    """Process-pool entry point: evaluate one task with an executor of this worker's own."""
    return evaluate_task(task, config, SubprocessExecutor(config), evaluate_traps=evaluate_traps)


def run_tasks(
    tasks: Sequence[BenchTask],
    *,
    evaluate_traps: bool,
    config: AuditConfig | None = None,
    jobs: int | None = None,
    suite: str = "custom",
    test_tasks: Sequence[TestSuiteTask] = (),
) -> SuiteReport:
    """Evaluate ``tasks`` and ``test_tasks`` and aggregate the metrics.

    Args:
        tasks: The tasks, in report order.
        evaluate_traps: Also score every task's traps.
        config: Engine configuration (:data:`~custodes.config.DEFAULT_CONFIG` when ``None``).
        jobs: ``None`` or ``1``: evaluate sequentially in this process with one
            shared executor.  ``> 1``: a ``spawn`` process pool of
            ``min(jobs, len(tasks))`` workers, one fresh worker process per task,
            each building its own executor.  As with any ``spawn`` pool, a
            script that calls this must do so under
            ``if __name__ == "__main__":`` (the workers import the main module).
        suite: Name recorded in the report.
        test_tasks: Test-suite tasks, audited one after the other after ``tasks``
            (:func:`evaluate_test_task`; each runs its test runs in its own processes).

    Raises:
        ValueError: if ``jobs < 1``.
    """
    if jobs is not None and jobs < 1:
        raise ValueError(f"jobs must be at least 1, got {jobs}")
    config = config if config is not None else DEFAULT_CONFIG
    started = time.perf_counter()
    if jobs is not None and jobs > 1 and tasks:
        context = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(
            max_workers=min(jobs, len(tasks)), mp_context=context, max_tasks_per_child=1
        ) as pool:
            futures = [
                pool.submit(_evaluate_isolated, task, config, evaluate_traps) for task in tasks
            ]
            results = [future.result() for future in futures]
    else:
        executor = SubprocessExecutor(config)
        results = [
            evaluate_task(task, config, executor, evaluate_traps=evaluate_traps) for task in tasks
        ]
    suites = [evaluate_test_task(task, config) for task in test_tasks]
    return _aggregate(suite, evaluate_traps, results, suites, time.perf_counter() - started)


def run_suite(
    name: str = "starter",
    *,
    evaluate_traps: bool,
    config: AuditConfig | None = None,
    jobs: int | None = None,
) -> SuiteReport:
    """Load the suite ``name`` (:func:`load_corpus`) and evaluate it (:func:`run_tasks`).

    Raises:
        AdapterError, SpecParseError: as for :func:`load_suite`.
        ValueError: if ``jobs < 1``.
    """
    corpus = load_corpus(name)
    return run_tasks(
        corpus.tasks,
        evaluate_traps=evaluate_traps,
        config=config,
        jobs=jobs,
        suite=name,
        test_tasks=corpus.test_tasks,
    )


def _aggregate(
    suite: str,
    evaluate_traps: bool,
    results: list[TaskResult],
    test_suites: list[TestSuiteResult],
    wall_time_s: float,
) -> SuiteReport:
    by_domain: dict[Domain, list[float]] = {}
    for result in results:
        reward = result.gold.total_reward if result.gold is not None else 0.0
        by_domain.setdefault(result.domain, []).append(reward)
    domain_mean = {
        domain.value: math.fsum(by_domain[domain]) / len(by_domain[domain])
        for domain in Domain
        if domain in by_domain
    }
    traps_total = sum(len(result.traps) for result in results)
    traps_caught = sum(result.traps_caught for result in results)
    gold_passed = sum(1 for result in results if result.gold_passed)
    return SuiteReport(
        suite=suite,
        evaluate_traps=evaluate_traps,
        tasks=results,
        domain_mean_reward=domain_mean,
        gold_pass_rate=gold_passed / len(results) if results else 0.0,
        trap_catch_rate=traps_caught / traps_total if evaluate_traps and traps_total else None,
        traps_total=traps_total,
        traps_caught=traps_caught,
        test_suites=test_suites,
        wall_time_s=wall_time_s,
    )


# ---------------------------------------------------------------------------
# External candidates
# ---------------------------------------------------------------------------


def score_candidates(
    task: BenchTask,
    candidate_specs: Sequence[SpecSource],
    *,
    config: AuditConfig | None = None,
    executor: FunctionExecutor | None = None,
) -> list[RewardBreakdown]:
    """Score externally generated candidate specs for ``task``, one breakdown per candidate.

    Repeated clauses of a candidate are merged first
    (:func:`~custodes.bench.reward.distinct_clauses`: a conjunction of copies
    means the same).  A candidate that is still larger than
    :data:`~custodes.bench.reward.MAX_CANDIDATE_CLAUSES` clauses or
    :data:`~custodes.bench.reward.MAX_CANDIDATE_CHARS` characters scores ``0.0``
    with ``gate_failure`` ``UNSUPPORTED_SPEC`` without being analysed, so one
    runaway sample cannot stall a run.  Each other candidate is built against the
    task's signature; one whose clauses do not parse or type-check scores ``0.0``
    with ``gate_failure`` ``SPEC_PARSE_ERROR`` and the parser's message as its
    note.  The rest are scored by
    :func:`~custodes.bench.reward.compute_rlvr_reward`.

    Args:
        task: The task (its gold spec and reference implementation are the reference).
        candidate_specs: The candidates, in order.
        config: Engine configuration (:data:`~custodes.config.DEFAULT_CONFIG` when ``None``).
        executor: Sandbox shared by all candidates (``SubprocessExecutor(config)`` when ``None``).
    """
    return [
        scored.reward
        for scored in _scored_candidates(task, candidate_specs, config=config, executor=executor)
    ]


def _scored_candidates(
    task: BenchTask,
    candidate_specs: Sequence[SpecSource],
    *,
    config: AuditConfig | None,
    executor: FunctionExecutor | None,
) -> list[ScoredSpec]:
    """:func:`score_candidates`, with each candidate's failure modes and survivors."""
    config = config if config is not None else DEFAULT_CONFIG
    executor = executor if executor is not None else SubprocessExecutor(config)
    gold = task.gold_ir()
    rewards: list[ScoredSpec] = []
    for raw in candidate_specs:
        source = SpecSource(
            requires=distinct_clauses(raw.requires), ensures=distinct_clauses(raw.ensures)
        )
        problem = candidate_size_problem(source.requires, source.ensures)
        if problem is not None:
            rewards.append(
                _gated(rejected_reward(GATE_UNSUPPORTED_SPEC, f"Not analysed: {problem}."))
            )
            continue
        try:
            candidate = task.signature.spec_ir(source)
        except CustodesError as exc:
            rewards.append(
                _gated(
                    rejected_reward(GATE_SPEC_PARSE_ERROR, f"The candidate does not parse: {exc}")
                )
            )
            continue
        rewards.append(
            score_spec(candidate, gold, task.reference_impl, config=config, executor=executor)
        )
    return rewards


def _gated(reward: RewardBreakdown) -> ScoredSpec:
    """A candidate rejected before analysis: its gate failure is its failure mode."""
    return ScoredSpec(reward, (), spec_failure_modes(reward, min_mks=1.0))


def score_model(
    generator: SpecGenerator,
    suite: str,
    tasks: Sequence[BenchTask],
    *,
    samples: int,
    config: AuditConfig | None = None,
    jobs: int | None = None,
    test_suites_skipped: int = 0,
) -> ModelBenchReport:
    """Generate ``samples`` candidate specs per task with ``generator`` and score them.

    Generation runs in this process, task by task (the generator's own
    concurrency applies within a task).  A task whose generation raises
    :class:`~custodes.errors.LLMUnavailableError` (the API still failed after the
    SDK's retries) becomes a :class:`~custodes.bench.schema.ModelTaskResult`
    with ``error`` set and scores ``0.0``; the remaining tasks are still
    generated and scored, so one transient outage does not discard the samples
    already paid for.  A sample the generator could not use
    (``GeneratedSpec.error``) scores ``0.0`` with ``gate_failure``
    ``GENERATION_ERROR``; the others are scored by :func:`score_candidates`
    against the task's gold spec, sequentially with one sandbox (``jobs`` ``None``
    or ``1``) or in a ``spawn`` process pool with one fresh interpreter per task
    (``jobs > 1``; the same ``__main__`` guard as :func:`run_tasks` applies).

    Args:
        generator: The LLM spec generator.
        suite: Name recorded in the report.
        tasks: The tasks, in report order.
        samples: Candidates requested per task (at least 1).
        config: Engine configuration (:data:`~custodes.config.DEFAULT_CONFIG` when ``None``).
        jobs: Scoring parallelism, as for :func:`run_tasks`.
        test_suites_skipped: Test-suite tasks of the suite, which a model run does not
            score (recorded in the report).

    Raises:
        ValueError: if ``samples < 1`` or ``jobs < 1``.
    """
    if samples < 1:
        raise ValueError(f"samples must be at least 1, got {samples}")
    if jobs is not None and jobs < 1:
        raise ValueError(f"jobs must be at least 1, got {jobs}")
    config = config if config is not None else DEFAULT_CONFIG
    started = time.perf_counter()
    outcomes: list[ModelTaskResult | None] = []
    pending: list[tuple[int, BenchTask, list[GeneratedSpec]]] = []
    for position, task in enumerate(tasks):
        try:
            specs = list(generator.generate(task.requirement_nl, task.signature.text(), samples))
        except LLMUnavailableError as exc:
            outcomes.append(
                ModelTaskResult(
                    task_id=task.task_id,
                    domain=task.domain,
                    mean_reward=0.0,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
            continue
        outcomes.append(None)
        pending.append((position, task, specs))
    if jobs is not None and jobs > 1 and len(pending) > 1:
        context = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(
            max_workers=min(jobs, len(pending)), mp_context=context, max_tasks_per_child=1
        ) as pool:
            futures = [
                pool.submit(_score_generated_isolated, task, specs, config)
                for _, task, specs in pending
            ]
            results = [future.result() for future in futures]
    elif pending:
        executor = SubprocessExecutor(config)
        results = [_score_generated(task, specs, config, executor) for _, task, specs in pending]
    else:
        results = []
    for (position, _, _), result in zip(pending, results, strict=True):
        outcomes[position] = result
    ordered = [outcome for outcome in outcomes if outcome is not None]
    by_domain: dict[Domain, list[float]] = {}
    for result in ordered:
        by_domain.setdefault(result.domain, []).append(result.mean_reward)
    return ModelBenchReport(
        suite=suite,
        model=generator.model,
        samples=samples,
        tasks=ordered,
        test_suites_skipped=test_suites_skipped,
        mean_reward=_mean([result.mean_reward for result in ordered]),
        domain_mean_reward={
            domain.value: _mean(by_domain[domain]) for domain in Domain if domain in by_domain
        },
        wall_time_s=time.perf_counter() - started,
    )


def _score_generated_isolated(
    task: BenchTask, generated: list[GeneratedSpec], config: AuditConfig
) -> ModelTaskResult:
    """Process-pool entry point: score one task's candidates with this worker's own sandbox."""
    return _score_generated(task, generated, config, SubprocessExecutor(config))


def _score_generated(
    task: BenchTask,
    generated: Sequence[GeneratedSpec],
    config: AuditConfig,
    executor: FunctionExecutor,
) -> ModelTaskResult:
    """Score one task's generated candidates (an unusable sample scores 0.0)."""
    started = time.perf_counter()
    usable = [
        SpecSource(requires=spec.requires, ensures=spec.ensures)
        for spec in generated
        if spec.error is None
    ]
    try:
        scored = iter(_scored_candidates(task, usable, config=config, executor=executor))
    except CustodesError as exc:
        return ModelTaskResult(
            task_id=task.task_id,
            domain=task.domain,
            mean_reward=0.0,
            error=f"{type(exc).__name__}: {exc}",
            elapsed_s=time.perf_counter() - started,
        )
    candidates = []
    for index, spec in enumerate(generated):
        outcome = (
            next(scored)
            if spec.error is None
            else _gated(
                rejected_reward(
                    GATE_GENERATION_ERROR, f"The generator could not produce a spec: {spec.error}"
                )
            )
        )
        candidates.append(
            CandidateResult(
                index=index,
                requires=list(spec.requires),
                ensures=list(spec.ensures),
                generation_error=spec.error,
                reward=outcome.reward,
                failure_modes=list(outcome.failure_modes),
                surviving_mutants=list(outcome.surviving_mutants),
            )
        )
    return ModelTaskResult(
        task_id=task.task_id,
        domain=task.domain,
        candidates=candidates,
        mean_reward=_mean([candidate.reward.total_reward for candidate in candidates]),
        elapsed_s=time.perf_counter() - started,
    )


def _mean(values: Sequence[float]) -> float:
    """The mean of ``values`` (``0.0`` when empty), clamped to ``[0, 1]`` against rounding."""
    if not values:
        return 0.0
    return min(1.0, max(0.0, math.fsum(values) / len(values)))
