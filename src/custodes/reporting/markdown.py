"""The benchmark report as Markdown (``custodes bench --report-md PATH``).

:func:`render_bench_markdown` turns a :class:`~custodes.bench.schema.SuiteReport` (gold
specs, traps, test-suite tasks) or a :class:`~custodes.bench.schema.ModelBenchReport`
(LLM candidates) into one Markdown document:

1. the result, and a summary table;
2. **failure modes**: how many specs and test suites showed each one
   (:mod:`custodes.bench.failure_modes`).  The rows of
   :data:`~custodes.bench.failure_modes.REPORTED_MODES` are always there; other modes
   follow when they occurred;
3. one row per task, trap, candidate and test suite;
4. examples of surviving mutants (wrong implementations a spec or test suite accepts),
   cut to the changed code and one witness;
5. **reproducibility**: the versions of Custodes, Python, Z3 and pytest, the platform,
   the seed and limits, the sandbox mode, the model and its samples, the time and the
   command (:class:`Provenance`).

The document is deterministic: no wall-clock durations, fixed precision, fixed order.
Only the ``Generated`` time changes from run to run, and it is fixed too when
``SOURCE_DATE_EPOCH`` is set (the reproducible-builds convention,
:func:`generated_at`).  So two runs with the same inputs, versions and
``SOURCE_DATE_EPOCH`` give the same bytes.
"""

from __future__ import annotations

import os
import platform
import re
import shlex
import sys
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import metadata
from typing import Final

from custodes import __version__
from custodes.bench.failure_modes import MODE_DESCRIPTIONS, REPORTED_MODES, mode_order
from custodes.bench.schema import (
    ModelBenchReport,
    MutantExample,
    SuiteReport,
)
from custodes.config import AuditConfig
from custodes.errors import BenchReportError
from custodes.reporting.terminal import format_assignments, format_value

__all__ = [
    "MAX_LISTED_EXAMPLES",
    "Provenance",
    "collect_provenance",
    "generated_at",
    "render_bench_markdown",
]

MAX_LISTED_EXAMPLES: Final = 10
"""Surviving mutants the report shows in all (each scored spec keeps up to three)."""

_MAX_CODE_CHARS: Final = 160
"""Longest original or mutated code shown for a mutant; longer code is cut."""

_SOURCE_DATE_EPOCH: Final = "SOURCE_DATE_EPOCH"


@dataclass(frozen=True)
class Provenance:
    """What a benchmark run needs to be reproduced.

    Attributes:
        command: The ``custodes bench`` command line that reproduces the run.
        generated: When the report was made (ISO 8601, UTC).
        fixed_time: Whether ``generated`` came from ``SOURCE_DATE_EPOCH``.
        custodes: The Custodes version.
        python: The Python implementation and version.
        z3: The ``z3-solver`` version.
        pytest: The pytest version (``None`` when it is not installed).
        platform: ``sys.platform`` and the machine (``linux-x86_64``).
        seed: The random seed pinned into Z3 and every other random source.
        timeout_ms: The Z3 time limit per query.
        max_mutants: The most mutants per function.
        min_mks: The kill score a spec or test suite needs.
        sandbox: The sandbox mode the run used.
        model: The model that wrote the candidates (``bench --model``), else ``None``.
        samples: Candidates per task with ``model``.
    """

    command: str
    generated: str
    fixed_time: bool
    custodes: str
    python: str
    z3: str
    pytest: str | None
    platform: str
    seed: int
    timeout_ms: int
    max_mutants: int
    min_mks: float
    sandbox: str
    model: str | None = None
    samples: int | None = None


def generated_at(environ: os._Environ[str] | dict[str, str] | None = None) -> tuple[str, bool]:
    """The report time: ``SOURCE_DATE_EPOCH`` when set, else now; and whether it was set.

    Raises:
        BenchReportError: if ``SOURCE_DATE_EPOCH`` is not a non-negative integer.

    >>> generated_at({"SOURCE_DATE_EPOCH": "0"})
    ('1970-01-01T00:00:00Z', True)
    """
    environ = os.environ if environ is None else environ
    raw = environ.get(_SOURCE_DATE_EPOCH)
    if raw is None or raw == "":
        moment = datetime.now(UTC)
        fixed = False
    else:
        if not raw.isdigit():
            raise BenchReportError(
                f"{_SOURCE_DATE_EPOCH} must be a whole number of seconds, not {raw!r}"
            )
        try:
            moment = datetime.fromtimestamp(int(raw), UTC)
        except (OverflowError, OSError, ValueError) as exc:
            raise BenchReportError(
                f"{_SOURCE_DATE_EPOCH}={raw} is not a usable time: {exc}"
            ) from None
        fixed = True
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ"), fixed


def collect_provenance(
    config: AuditConfig,
    *,
    command: Sequence[str],
    sandbox: str,
    model: str | None = None,
    samples: int | None = None,
    environ: dict[str, str] | None = None,
) -> Provenance:
    """The provenance of a run made with ``config``, in this interpreter.

    Args:
        config: The run's configuration.
        command: The arguments after ``custodes`` that reproduce the run.
        sandbox: The sandbox mode the run used.
        model: The model of ``bench --model``.
        samples: Its samples per task.
        environ: Where ``SOURCE_DATE_EPOCH`` is read (default: the process environment).

    Raises:
        BenchReportError: for a bad ``SOURCE_DATE_EPOCH``.
    """
    generated, fixed = generated_at(environ)
    return Provenance(
        command="custodes " + shlex.join(command),
        generated=generated,
        fixed_time=fixed,
        custodes=__version__,
        python=f"{platform.python_implementation()} {platform.python_version()}",
        z3=_version("z3-solver") or "unknown",
        pytest=_version("pytest"),
        platform=f"{sys.platform}-{platform.machine() or 'unknown'}",
        seed=config.random_seed,
        timeout_ms=config.timeout_ms,
        max_mutants=config.max_mutants,
        min_mks=config.min_mks,
        sandbox=sandbox,
        model=model,
        samples=samples,
    )


def _version(distribution: str) -> str | None:
    """The installed version of ``distribution``, or ``None``."""
    try:
        return metadata.version(distribution)
    except metadata.PackageNotFoundError:
        return None


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Scored:
    """One scored spec or test suite, as the report lists it."""

    task: str
    domain: str
    what: str  # "gold", "trap `x` (weak)", "candidate 2", "test suite"
    column: str  # the failure-mode column it counts in
    score: str  # reward or kill score, formatted
    modes: tuple[str, ...]
    verdict: str
    survivors: tuple[MutantExample, ...]


def render_bench_markdown(report: SuiteReport | ModelBenchReport, provenance: Provenance) -> str:
    """The Markdown document of a benchmark run (see the module docstring).

    Args:
        report: The run's report.
        provenance: How it was made (:func:`collect_provenance`).

    Returns:
        The document, ending in a newline.
    """
    rows = _scored_rows(report)
    columns = _columns(report)
    lines: list[str] = [f"# Custodes benchmark report: {_code(report.suite)}", ""]
    lines += [f"Generated {provenance.generated} by {_code(provenance.command)}.", ""]
    lines += _result_section(report)
    lines += _failure_mode_section(rows, columns)
    lines += _task_section(report, rows)
    lines += _survivor_section(rows)
    lines += _provenance_section(provenance)
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines) + "\n"


def _columns(report: SuiteReport | ModelBenchReport) -> list[str]:
    if isinstance(report, ModelBenchReport):
        return ["Candidates"]
    columns = ["Gold specs"]
    if report.evaluate_traps:
        columns.append("Traps")
    if report.test_suites:
        columns.append("Test suites")
    return columns


def _scored_rows(report: SuiteReport | ModelBenchReport) -> list[_Scored]:
    rows: list[_Scored] = []
    if isinstance(report, ModelBenchReport):
        for model_task in report.tasks:
            if model_task.error is not None:
                rows.append(
                    _Scored(
                        model_task.task_id,
                        model_task.domain.value,
                        "not scored",
                        "Candidates",
                        "-",
                        (),
                        _cell(model_task.error),
                        (),
                    )
                )
            for candidate in model_task.candidates:
                rows.append(
                    _Scored(
                        model_task.task_id,
                        model_task.domain.value,
                        f"candidate {candidate.index}",
                        "Candidates",
                        f"{candidate.reward.total_reward:.4f}",
                        tuple(candidate.failure_modes),
                        "",
                        tuple(candidate.surviving_mutants),
                    )
                )
        return rows
    for task in report.tasks:
        if task.gold is None:
            rows.append(
                _Scored(
                    task.task_id,
                    task.domain.value,
                    "not evaluated",
                    "Gold specs",
                    "-",
                    (),
                    _cell(task.error or "error"),
                    (),
                )
            )
            continue
        rows.append(
            _Scored(
                task.task_id,
                task.domain.value,
                "gold",
                "Gold specs",
                f"{task.gold.total_reward:.4f}",
                tuple(task.gold_failure_modes),
                "passed" if task.gold_passed else "**not 1.0**",
                tuple(task.gold_surviving_mutants),
            )
        )
        for trap in task.traps:
            rows.append(
                _Scored(
                    task.task_id,
                    task.domain.value,
                    f"trap {_code(trap.trap_id)} ({trap.kind.value})",
                    "Traps",
                    f"{trap.reward.total_reward:.4f}",
                    tuple(trap.failure_modes),
                    "caught" if trap.caught else "**missed**",
                    tuple(trap.surviving_mutants),
                )
            )
    for suite in report.test_suites:
        rows.append(
            _Scored(
                suite.task_id,
                suite.domain.value,
                "test suite",
                "Test suites",
                "-" if suite.mks is None else f"MKS {suite.mks:.2f}",
                tuple(suite.found),
                _cell(suite.error) if suite.error else ("caught" if suite.caught else "**missed**"),
                tuple(suite.surviving_mutants),
            )
        )
    return rows


def _result_section(report: SuiteReport | ModelBenchReport) -> list[str]:
    lines = ["## Result", ""]
    if isinstance(report, ModelBenchReport):
        scored = sum(len(task.candidates) for task in report.tasks)
        lines += [
            f"Model {_code(report.model)}: mean reward **{report.mean_reward:.4f}** over "
            f"{_count(len(report.tasks), 'task')} ({_count(scored, 'candidate')}).",
            "",
            "| Domain | Mean reward |",
            "|---|---:|",
            *(f"| {domain} | {mean:.4f} |" for domain, mean in report.domain_mean_reward.items()),
            "",
        ]
        if report.failed_tasks:
            lines += [
                f"{_count(len(report.failed_tasks), 'task')} could not be scored "
                "(each counts as 0.0).",
                "",
            ]
        if report.test_suites_skipped:
            lines += [
                f"{_count(report.test_suites_skipped, 'test-suite task')} of the suite "
                "{verb} not scored: a model run scores the specs a model writes, not tests.".format(
                    verb="was" if report.test_suites_skipped == 1 else "were"
                ),
                "",
            ]
        return lines
    verdict = "PASSED" if report.passed else "FAILED"
    lines += [f"**{verdict}**", ""]
    lines += ["| | |", "|---|---|"]
    gold_passed = sum(1 for task in report.tasks if task.gold_passed)
    if report.tasks:
        lines.append(f"| Gold specs scoring 1.0 | {gold_passed} of {len(report.tasks)} |")
    if report.evaluate_traps:
        lines.append(f"| Traps caught | {report.traps_caught} of {report.traps_total} |")
    if report.test_suites:
        lines.append(
            f"| Test suites judged as planted | {report.test_suites_caught} of "
            f"{len(report.test_suites)} |"
        )
    lines.append("")
    reasons = report.failure_reasons
    if reasons:
        lines += [*(f"- {_cell(reason)}" for reason in reasons), ""]
    return lines


def _failure_mode_section(rows: Sequence[_Scored], columns: Sequence[str]) -> list[str]:
    counts: dict[str, Counter[str]] = {column: Counter() for column in columns}
    for row in rows:
        counts.setdefault(row.column, Counter()).update(row.modes)
    found = {mode for counter in counts.values() for mode in counter}
    modes = list(REPORTED_MODES) + sorted(found - set(REPORTED_MODES), key=mode_order)
    lines = [
        "## Failure modes",
        "",
        "How many specs and test suites showed each failure mode (one can show several).",
        "",
        "| Failure mode | " + " | ".join(columns) + " | Meaning |",
        "|---|" + "---:|" * len(columns) + "---|",
    ]
    for mode in modes:
        cells = " | ".join(str(counts[column][mode]) for column in columns)
        meaning = MODE_DESCRIPTIONS.get(mode, "")
        lines.append(f"| {_code(mode)} | {cells} | {meaning} |")
    totals = " | ".join(str(sum(1 for row in rows if row.column == c)) for c in columns)
    lines += [f"| *scored* | {totals} | |", ""]
    return lines


def _task_section(report: SuiteReport | ModelBenchReport, rows: Sequence[_Scored]) -> list[str]:
    spec_rows = [row for row in rows if row.column != "Test suites"]
    suite_rows = [row for row in rows if row.column == "Test suites"]
    lines = ["## Results by task", ""]
    if spec_rows:
        lines += [
            "| Task | Domain | Spec | Reward | Failure modes | Verdict |",
            "|---|---|---|---:|---|---|",
        ]
        lines += [
            f"| {_code(row.task)} | {row.domain} | {row.what} | {row.score} | "
            f"{_modes(row.modes)} | {row.verdict} |"
            for row in spec_rows
        ]
        lines.append("")
    if suite_rows and isinstance(report, SuiteReport):
        lines += [
            "| Test suite | Domain | Planted | Found | Kill score | Verdict |",
            "|---|---|---|---|---:|---|",
        ]
        for row, suite in zip(suite_rows, report.test_suites, strict=True):
            planted = _modes(tuple(suite.planted)) if suite.planted else "nothing (a good suite)"
            lines.append(
                f"| {_code(row.task)} | {row.domain} | {planted} | {_modes(row.modes)} | "
                f"{row.score.removeprefix('MKS ')} | {row.verdict} |"
            )
        lines.append("")
    return lines


def _survivor_section(rows: Sequence[_Scored]) -> list[str]:
    listed = [(row, mutant) for row in rows for mutant in row.survivors]
    if not listed:
        return []
    shown = _round_robin(rows, MAX_LISTED_EXAMPLES)
    lines = [
        "## Surviving mutants",
        "",
        "Wrong implementations that a spec or a test suite accepts: each one is a bug the "
        "spec or the tests would let through.",
        "",
    ]
    for row, mutant in shown:
        where = f", line {mutant.line}" if mutant.line is not None else ""
        lines += [f"**{_code(row.task)}, {row.what}**: {_code(mutant.mutant_id)}{where}", ""]
        fence = _fence(mutant.original, mutant.mutated)
        lines += [
            f"{fence}diff",
            f"- {_cut(mutant.original)}",
            f"+ {_cut(mutant.mutated)}",
            fence,
            "",
        ]
        if mutant.witness is not None:
            witness = mutant.witness
            text = format_assignments(witness.inputs)
            if witness.outputs:
                text += " -> " + ", ".join(
                    f"{name}={witness.output_text(name, format_value)}" for name in witness.outputs
                )
            lines += [f"Witness: {_code(text)}", ""]
    if len(listed) > len(shown):
        lines += [f"... and {len(listed) - len(shown)} more in the JSON report.", ""]
    return lines


def _round_robin(rows: Sequence[_Scored], limit: int) -> list[tuple[_Scored, MutantExample]]:
    """Up to ``limit`` survivors: each row's first, then each row's second, ...; in row order."""
    picked: set[tuple[int, int]] = set()
    depth = 0
    while len(picked) < limit and any(depth < len(row.survivors) for row in rows):
        for index, row in enumerate(rows):
            if depth < len(row.survivors) and len(picked) < limit:
                picked.add((index, depth))
        depth += 1
    return [(rows[i], rows[i].survivors[d]) for i, d in sorted(picked)]


def _provenance_section(provenance: Provenance) -> list[str]:
    time_note = " (`SOURCE_DATE_EPOCH`)" if provenance.fixed_time else ""
    rows = [
        ("Command", _code(provenance.command)),
        ("Generated", f"{provenance.generated}{time_note}"),
        ("Custodes", provenance.custodes),
        ("Python", provenance.python),
        ("z3-solver", provenance.z3),
        ("pytest", provenance.pytest or "not installed"),
        ("Platform", provenance.platform),
        ("Random seed", str(provenance.seed)),
        ("Z3 time limit", f"{provenance.timeout_ms} ms per query"),
        ("Mutants per function", f"at most {provenance.max_mutants}"),
        ("Minimum kill score", f"{provenance.min_mks:.2f}"),
        ("Sandbox mode", _code(provenance.sandbox)),
    ]
    if provenance.model is not None:
        rows.append(("Model", f"{_code(provenance.model)}, {provenance.samples} samples per task"))
    lines = ["## Reproducibility", "", "| | |", "|---|---|"]
    lines += [f"| {name} | {value} |" for name, value in rows]
    lines.append("")
    if provenance.model is not None:
        lines += [
            "A model's output varies between calls, so a rerun scores new candidates; the "
            "scoring itself is deterministic.",
            "",
        ]
    return lines


# ---------------------------------------------------------------------------
# Markdown helpers
# ---------------------------------------------------------------------------


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _modes(modes: Iterable[str]) -> str:
    listed = [_code(mode) for mode in modes]
    return ", ".join(listed) if listed else "-"


def _cut(code: str) -> str:
    """One line of code, at most :data:`_MAX_CODE_CHARS` characters."""
    line = " ".join(code.split())
    return line if len(line) <= _MAX_CODE_CHARS else line[: _MAX_CODE_CHARS - 3] + "..."


def _fence(*texts: str) -> str:
    """A backtick fence longer than any backtick run in ``texts``."""
    longest = max((len(run) for text in texts for run in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def _code(text: str) -> str:
    """``text`` as an inline code span that survives backticks and table pipes."""
    text = " ".join(text.split()).replace("|", "\\|")
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    ticks = "`" * (longest + 1)
    padding = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{ticks}{padding}{text}{padding}{ticks}"


def _cell(text: str) -> str:
    """Plain text for one table cell or list item: one line, pipes escaped."""
    return " ".join(text.split()).replace("|", "\\|")
