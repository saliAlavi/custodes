"""Mutation testing of target functions against the test files that use them (ADR 0022 §5-6).

For each mapped function (:mod:`custodes.testaudit.mapping`):

1. :func:`~custodes.engines.mutants.generate_mutants` makes its mutants (the ``RETURN``
   family only for a declared ``int``, ``float`` or ``bool`` return type), and
   :func:`~custodes.engines.mutants.spliced_module_source` puts each one back into the
   module's text.
2. The mapped test files run once on the original code (the *baseline*), with the imports
   of every target file watched.  The function is mutation-tested only if that run passes,
   runs at least one test and imports the function's file; otherwise it is *not tested*,
   with the reason, and the gate fails.
3. Each mutant runs the same test files with the function's file served from the mutant's
   text (whatever name the tests import it under), killed after ``max(floor, 3 x baseline +
   5 s)`` (at most the baseline's limit):

   * a failing or erroring test (pytest exit status 1, no collection error) in a run that
     imported the mutated file -> ``KILLED``, by the first one;
   * every test passed and the mutated file was imported -> ``SURVIVED``;
   * anything else -> ``UNKNOWN`` (a time-out, a crash, a collection error, no test run, a
     failure before the mutated file was imported): never counted as killed.

4. The baseline runs once more after all the mutants (the *control*).  If it no longer
   passes, the tests are not repeatable -- they depend on files or other state that earlier
   runs left behind -- so no failure is evidence about a mutant: the function is *not
   tested*, with the reason, and the gate fails.
5. The kill score is ``killed / (killed + survived)``; below the minimum, a
   ``WEAK_TEST_SUITE`` finding lists the survivors.

The runs go through the :class:`~custodes.runtime.base.SuiteRunner` port; all baselines are
one batch, all mutants another and all controls a third, so a runner with several workers
runs each batch in parallel.
"""

from __future__ import annotations

import ast
import difflib
import io
import math
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from custodes.engines.mutants import GeneratedMutant, generate_mutants, spliced_module_source
from custodes.ir.schema import BOOL, INT, REAL, TypeInfo
from custodes.reporting.models import (
    Finding,
    FindingKind,
    MutantStatus,
    Severity,
    SourceLocation,
    SuiteMutant,
    TargetFunctionMutation,
    counted,
    score_texts,
)
from custodes.runtime.base import ServedModule, SuiteRunJob, SuiteRunner, SuiteRunOutcome
from custodes.testaudit.mapping import MappedFunction, TargetModule, Targets

__all__ = ["MutationOptions", "MutationResult", "run_mutation_testing"]

_RETURN_TYPES: Final[dict[str, TypeInfo]] = {"int": INT, "float": REAL, "bool": BOOL}
_LISTED_SURVIVORS: Final = 3


@dataclass(frozen=True)
class MutationOptions:
    """Limits of mutation testing.

    Attributes:
        min_mks: Least kill score that passes.
        max_mutants: Most mutants per function.
        test_timeout_s: Wall-clock limit of a baseline run, and the most any mutant run gets.
        mutant_timeout_floor_s: Least wall-clock limit of a mutant run.
    """

    min_mks: float = 0.85
    max_mutants: int = 50
    test_timeout_s: float = 300.0
    mutant_timeout_floor_s: float = 10.0

    def __post_init__(self) -> None:
        """Reject limits that cannot work.

        Raises:
            ValueError: for ``min_mks`` outside ``[0, 1]``, ``max_mutants`` below 1, or a
                time limit that is not a positive, finite number of seconds.
        """
        if not 0.0 <= self.min_mks <= 1.0:
            raise ValueError(f"min_mks must be between 0 and 1, got {self.min_mks}")
        if self.max_mutants < 1:
            raise ValueError(f"max_mutants must be at least 1, got {self.max_mutants}")
        for name in ("test_timeout_s", "mutant_timeout_floor_s"):
            value = getattr(self, name)
            if not (math.isfinite(value) and value > 0):
                raise ValueError(
                    f"{name} must be a positive, finite number of seconds, got {value}"
                )


@dataclass
class MutationResult:
    """What :func:`run_mutation_testing` found.

    Attributes:
        functions: One entry per function that has mutants, in mapping order.
        not_mutated: ``"module.function: why"`` for mapped functions without mutants.
    """

    functions: list[TargetFunctionMutation]
    not_mutated: list[str]


@dataclass
class _Plan:
    mapped: MappedFunction
    module: TargetModule
    mutants: list[GeneratedMutant]
    sources: list[str | BaseException]
    total_candidates: int


def run_mutation_testing(
    mapped: Sequence[MappedFunction],
    targets: Targets,
    runner: SuiteRunner,
    *,
    project_root: Path,
    options: MutationOptions,
    display: Callable[[Path], str],
) -> MutationResult:
    """Mutation-test every mapped function (see the module docstring).

    Args:
        mapped: The mapped functions, in report order.
        targets: The target modules (all are served from their files).
        runner: Runs the tests.
        project_root: Working directory of the test runs.
        options: Limits and the minimum score.
        display: How a path appears in the report.

    Raises:
        custodes.errors.ExecutionError: if the runner cannot start any run.
    """
    served = [ServedModule(path=os.path.abspath(module.path)) for module in targets.targets]
    plans: list[_Plan] = []
    not_mutated: list[str] = []
    for item in mapped:
        plan, why = _plan(item, targets, options)
        if plan is None:
            not_mutated.append(f"{item.function.full_name}: {why}")
        else:
            plans.append(plan)
    cwd = os.path.abspath(project_root)
    groups = sorted({plan.mapped.test_files for plan in plans})

    def original_runs(files: Sequence[tuple[Path, ...]]) -> dict[tuple[Path, ...], SuiteRunOutcome]:
        batch = [
            SuiteRunJob(
                test_files=[os.path.abspath(f) for f in group],
                cwd=cwd,
                served=served,
                timeout_s=options.test_timeout_s,
            )
            for group in files
        ]
        return dict(zip(files, runner.run(batch), strict=True))

    baselines = original_runs(groups)
    jobs: list[SuiteRunJob] = []
    slots: list[tuple[int, int]] = []
    reasons: dict[int, str] = {}
    for number, plan in enumerate(plans):
        baseline = baselines[plan.mapped.test_files]
        why_not = _baseline_problem(baseline, plan, options)
        if why_not is not None:
            reasons[number] = why_not
            continue
        limit = min(
            options.test_timeout_s,
            max(options.mutant_timeout_floor_s, 3 * baseline.duration_s + 5),
        )
        mutated = os.path.abspath(plan.module.path)
        for index, source in enumerate(plan.sources):
            if isinstance(source, BaseException):
                continue
            jobs.append(
                SuiteRunJob(
                    test_files=[os.path.abspath(f) for f in plan.mapped.test_files],
                    cwd=cwd,
                    served=[
                        m.model_copy(update={"source": source}) if m.path == mutated else m
                        for m in served
                    ],
                    timeout_s=limit,
                )
            )
            slots.append((number, index))
    outcomes: dict[tuple[int, int], SuiteRunOutcome] = dict(
        zip(slots, runner.run(jobs), strict=True)
    )
    controlled = sorted({plans[number].mapped.test_files for number, _ in slots})
    controls = original_runs(controlled) if controlled else {}
    for number, plan in enumerate(plans):
        control = controls.get(plan.mapped.test_files)
        if number not in reasons and control is not None:
            problem = _baseline_problem(control, plan, options)
            if problem is not None:
                reasons[number] = (
                    "the tests are not repeatable: they passed on the original code, but not "
                    f"when run again after the mutants ({problem}); they may depend on files "
                    "or other state that earlier runs left behind, so no failure is evidence "
                    "about a mutant"
                )
    functions = [
        _result(plan, number, reasons.get(number), outcomes, options, display)
        for number, plan in enumerate(plans)
    ]
    return MutationResult(functions=functions, not_mutated=not_mutated)


def _plan(
    item: MappedFunction, targets: Targets, options: MutationOptions
) -> tuple[_Plan | None, str]:
    function = item.function
    if isinstance(function.node, ast.AsyncFunctionDef):
        return None, "async functions are not mutated"
    module = targets.at(function.path)
    try:
        mutant_set = generate_mutants(
            function.node, _return_type(function.node), max_mutants=options.max_mutants
        )
    except RecursionError:
        return None, "the function is too deeply nested to mutate"
    if not mutant_set.mutants:
        return None, "the function has no code Custodes can mutate"
    sources: list[str | BaseException] = []
    for mutant in mutant_set.mutants:
        try:
            sources.append(
                spliced_module_source(
                    module.source, function.qualified_name, mutant, line=function.node.lineno
                )
            )
        except (SyntaxError, ValueError, RecursionError) as exc:
            sources.append(exc)
    plan = _Plan(item, module, mutant_set.mutants, sources, mutant_set.total_candidates)
    return plan, ""


def _return_type(node: ast.FunctionDef) -> TypeInfo | None:
    annotation = node.returns
    if isinstance(annotation, ast.Name):
        return _RETURN_TYPES.get(annotation.id)
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        return _RETURN_TYPES.get(annotation.value.strip())
    return None


def _baseline_problem(
    baseline: SuiteRunOutcome, plan: _Plan, options: MutationOptions
) -> str | None:
    """Why the function cannot be mutation-tested, or ``None`` when the baseline is usable."""
    if baseline.status == "failed":
        first = f" (first failure: `{baseline.failed[0]}`)" if baseline.failed else ""
        return f"the tests fail on the original code{first}"
    if baseline.status == "timeout":
        if baseline.exit_code is not None:  # pytest-timeout stopped a test; pytest went on
            return f"the tests did not finish on the original code: {baseline.detail}"
        return f"the tests did not finish on the original code within {options.test_timeout_s:g} s"
    if baseline.status == "no_tests":
        return "pytest collected no tests from the test files that use it"
    if baseline.status == "error":
        return f"the tests could not run on the original code: {baseline.detail}"
    if baseline.passed == 0:
        return "every test that uses it was skipped on the original code"
    if os.path.abspath(plan.module.path) not in baseline.imported:
        return (
            f"the tests never imported `{plan.module.name}` from `{plan.module.path}` (another "
            "copy may be installed and imported in its place)"
        )
    return None


def _classify(
    outcome: SuiteRunOutcome, module: TargetModule
) -> tuple[MutantStatus, str | None, str | None]:
    """``(status, killed_by, reason)`` of one mutant run."""
    path = os.path.abspath(module.path)
    imported = path in outcome.imported
    if path in outcome.unserved:
        return (
            MutantStatus.UNKNOWN,
            None,
            f"the tests import `{module.name}` through `{outcome.unserved[path]}`, a loader "
            "that cannot run a mutant's text, so the original code ran in its place",
        )
    if outcome.status == "failed":
        if not imported:
            return (
                MutantStatus.UNKNOWN,
                None,
                "a test failed before the mutated module was imported, which is no evidence "
                "about the mutant",
            )
        return MutantStatus.KILLED, outcome.failed[0] if outcome.failed else None, None
    if outcome.status == "passed":
        if not imported:
            return MutantStatus.UNKNOWN, None, "the tests did not import the mutated module"
        if outcome.passed == 0:
            return MutantStatus.UNKNOWN, None, "every test was skipped"
        return MutantStatus.SURVIVED, None, None
    if outcome.status == "timeout":
        return (
            MutantStatus.UNKNOWN,
            None,
            f"{outcome.detail} (a time-out is not counted as a kill)",
        )
    if outcome.status == "no_tests":
        return MutantStatus.UNKNOWN, None, "pytest collected no tests"
    return MutantStatus.UNKNOWN, None, outcome.detail or "the test run failed"


def _result(
    plan: _Plan,
    number: int,
    not_tested: str | None,
    outcomes: dict[tuple[int, int], SuiteRunOutcome],
    options: MutationOptions,
    display: Callable[[Path], str],
) -> TargetFunctionMutation:
    function = plan.mapped.function
    entry = TargetFunctionMutation(
        function=function.full_name,
        module=function.module,
        path=display(function.path),
        line=function.node.lineno,
        test_files=[display(f) for f in plan.mapped.test_files],
        total_candidates=plan.total_candidates,
        threshold=options.min_mks,
    )
    if not_tested is not None:
        return entry.model_copy(update={"tested": False, "not_tested_reason": not_tested})
    mutants: list[SuiteMutant] = []
    for index, mutant in enumerate(plan.mutants):
        source = plan.sources[index]
        status: MutantStatus
        killed_by: str | None
        reason: str | None
        if isinstance(source, BaseException):
            status, killed_by = MutantStatus.UNKNOWN, None
            reason = f"the mutant could not be put into the module: {source}"
        else:
            status, killed_by, reason = _classify(outcomes[(number, index)], plan.module)
        diff = (
            mutant.diff
            if isinstance(source, BaseException)
            else _file_diff(plan.module.source, source, display(function.path))
        )
        mutants.append(
            SuiteMutant(
                mutant_id=mutant.mutant_id,
                operator=mutant.operator,
                description=mutant.description,
                line=mutant.line,
                original=mutant.original,
                mutated=mutant.mutated,
                diff=diff,
                status=status,
                killed_by=killed_by,
                reason=reason,
            )
        )
    killed = sum(m.status is MutantStatus.KILLED for m in mutants)
    survived = sum(m.status is MutantStatus.SURVIVED for m in mutants)
    unknown = sum(m.status is MutantStatus.UNKNOWN for m in mutants)
    mks = killed / (killed + survived) if killed + survived else None
    entry = entry.model_copy(
        update={
            "evaluated": len(mutants),
            "killed": killed,
            "survived": survived,
            "unknown": unknown,
            "mks": mks,
            "mutants": mutants,
        }
    )
    if mks is not None and mks < options.min_mks:
        entry = entry.model_copy(update={"findings": [_weak_suite(entry, options)]})
    return entry


def _file_diff(original: str, mutated: str, path: str) -> str:
    """Unified diff (one line of context) of the target file, original to mutant."""
    lines = difflib.unified_diff(
        io.StringIO(original, newline="").readlines(),
        io.StringIO(mutated, newline="").readlines(),
        fromfile=path,
        tofile=f"{path} (mutant)",
        n=1,
    )
    return "".join(lines).rstrip("\n")


def _weak_suite(entry: TargetFunctionMutation, options: MutationOptions) -> Finding:
    assert entry.mks is not None
    survivors = [m for m in entry.mutants if m.status is MutantStatus.SURVIVED]
    score, minimum = score_texts(entry.mks, options.min_mks)
    listed = "; ".join(m.description for m in survivors[:_LISTED_SURVIVORS])
    more = (
        f"; and {len(survivors) - _LISTED_SURVIVORS} more"
        if len(survivors) > _LISTED_SURVIVORS
        else ""
    )
    files = ", ".join(f"`{f}`" for f in entry.test_files)
    message = (
        f"The tests in {files} still pass after {counted(len(survivors), 'change')} to "
        f"`{entry.function}` ({listed}{more}): they kill {entry.killed} of "
        f"{entry.killed + entry.survived} mutants, a score of {score} (minimum {minimum}). "
        "Add assertions that would fail for these changes. A survivor can also be an "
        "equivalent mutant (one that behaves exactly like the original)."
    )
    details = {"mks": score, "survived": ", ".join(m.mutant_id for m in survivors)}
    return Finding(
        kind=FindingKind.WEAK_TEST_SUITE,
        severity=Severity.HIGH,
        function=entry.function,
        message=message,
        location=SourceLocation(path=entry.path, line=entry.line),
        details=details,
    )
