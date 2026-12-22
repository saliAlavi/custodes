"""Application use cases: audit, audit-tests, diff, verify, score and disambiguate
(ARCHITECTURE.md §4.7).

This is the only module that composes the engines; the CLI, the MCP server and
library callers go through it.  It is a composition root: a function that is
given ``executor=None`` builds one :class:`~custodes.runtime.sandbox.SubprocessExecutor`
for the whole call and reuses it for every function it audits.

Audits (:func:`audit_unit`, :func:`audit_paths`, :func:`audit_source`) run, per
spec'd function: Engine 1 (vacuity), Engine 4 (the implementation, if any) and
Engine 2 (mutation, if there is an implementation and Engine 1 found no CRITICAL
defect).  Load errors do not stop an audit: each becomes a CRITICAL
``UNSUPPORTED_SPEC`` finding in :attr:`AuditReport.errors` whose message reads
``path:line: message`` (``path: message`` without a line; a source text without
an ``origin`` is called ``<source>``), and the functions that did load are still
audited.  The CI verdict is
:attr:`~custodes.reporting.models.AuditReport.passed`.

``fn_name`` filters every input to one function: a file without that function
contributes nothing (load errors the adapter attributes to another function are
dropped; file-level errors are kept), and if no input has it at all the report
gets one error saying so.

:func:`audit_tests` audits ordinary pytest/unittest suites (ADR 0022): static checks of
every test, then -- with a ``target`` -- mutation testing of the target functions the tests
import, run through a :class:`~custodes.runtime.pytest_runner.PytestRunner` it builds unless
one is given.

Nothing here needs an LLM: :func:`disambiguate` receives its generator as an
argument, and the generator protocol is imported only for type checking, so
every other use case works offline without the optional ``[llm]`` packages.

Inside a :func:`~custodes.cancellation.cancellation_scope` every use case is
cancellable: the token is checked between functions and engines (and inside
the engines, the solver, the sandbox and the evaluator), and once more before
the use case returns, so an operation whose token was cancelled raises
:class:`~custodes.errors.OperationCancelled` and never returns a report, a
verdict or a reward.
"""

from __future__ import annotations

import ast
import errno
import os
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypeVar

from custodes import __version__
from custodes.adapters.base import (
    ADAPTER_REGISTRY,
    AdapterOptions,
    AdapterResult,
    SpecAdapter,
    adapter_for,
)
from custodes.adapters.python_adapter import PythonAdapter, load_python_source
from custodes.adapters.smtlib_adapter import SmtLibAdapter
from custodes.bench.reward import (
    GATE_GENERATION_ERROR,
    GATE_SIGNATURE_MISMATCH,
    GATE_SPEC_PARSE_ERROR,
    GATE_UNDECIDED_PREFIX,
    GATE_UNSUPPORTED_SPEC,
    candidate_size_problem,
    compute_rlvr_reward,
    distinct_clauses,
    rejected_reward,
    signature_problem,
)
from custodes.bench.schema import RewardBreakdown
from custodes.cancellation import check_cancelled
from custodes.changes import ChangedFiles
from custodes.config import DEFAULT_CONFIG, AuditConfig
from custodes.engines.equivalence import check_equivalence, cluster_specs
from custodes.engines.mutation import audit_mutations
from custodes.engines.vacuity import audit_vacuity
from custodes.engines.verifier import verify_implementation
from custodes.errors import (
    AdapterError,
    CustodesError,
    SpecParseError,
    UnsupportedExpressionError,
)
from custodes.ir.module_scope import ContractLibrary
from custodes.ir.parser import build_spec, parse_signature
from custodes.ir.schema import FunctionUnit, Implementation, SourceSpan, SpecIR
from custodes.reporting.models import (
    DEFAULT_FAIL_ON,
    AuditReport,
    AuditTestsReport,
    CandidateSpec,
    ChangeReport,
    ClusteringReport,
    DisambiguationReport,
    EquivalenceReport,
    Finding,
    FindingKind,
    FunctionAudit,
    MutationReport,
    Severity,
    SourceLocation,
    VacuityReport,
    VerificationReport,
    VerificationStatus,
    sandbox_report,
)
from custodes.runtime.base import FunctionExecutor, SuiteRunner
from custodes.runtime.pytest_runner import PytestRunner
from custodes.runtime.sandbox import SubprocessExecutor
from custodes.testaudit.mutation import MutationOptions
from custodes.testaudit.suite import SuiteAuditRequest, audit_test_suite

if TYPE_CHECKING:
    from custodes.llm.generator import SpecGenerator

__all__ = [
    "FILE_LEVEL",
    "GENERATION_ERROR",
    "SOURCE_WITHOUT_PATH",
    "Language",
    "audit_paths",
    "audit_source",
    "audit_tests",
    "audit_unit",
    "diff_paths",
    "diff_sources",
    "disambiguate",
    "score_sources",
    "verify_source",
]

Language = Literal["python", "smtlib"]
"""The spec languages a source text can be written in."""

FILE_LEVEL = "<file>"
"""``Finding.function`` of a load error that does not belong to one function."""

SOURCE_WITHOUT_PATH = "<source>"
"""How error messages name a source text audited without an ``origin``."""

GENERATION_ERROR = GATE_GENERATION_ERROR
"""``CandidateSpec.rejection_reason`` code of a sample the generator could not use."""

_ADAPTERS: dict[str, Callable[[AdapterOptions], SpecAdapter]] = {
    "python": PythonAdapter,
    "smtlib": SmtLibAdapter,
}
"""Language name -> adapter class for :func:`audit_source` and :func:`diff_sources`."""

_SKIPPED_DIRECTORIES = frozenset({"__pycache__"})
"""Directory names never entered when walking a directory (besides hidden ones)."""

_FUNCTION_PREFIX = re.compile(r"`([^`]+)`: ")
"""Adapters start a per-function error message with "`name`: " (both adapters do)."""

_ANALYSIS_ERRORS = (UnsupportedExpressionError, SpecParseError)
"""Engine errors that mean "this spec cannot be analysed" (recorded, not raised, by audits)."""

_Report = TypeVar("_Report", VacuityReport, VerificationReport, MutationReport)
_Result = TypeVar("_Result")


# ---------------------------------------------------------------------------
# Audits
# ---------------------------------------------------------------------------


def audit_unit(
    unit: FunctionUnit, config: AuditConfig, executor: FunctionExecutor
) -> FunctionAudit:
    """Audit one function: Engine 1, then Engine 4, then (if warranted) Engine 2.

    Order and gating (ARCHITECTURE.md §4.7): vacuity → verifier → mutation.
    Engine 4 reports ``NOT_APPLICABLE`` for a unit without an implementation
    (e.g. an SMT-LIB2 spec); Engine 2 runs only when there is an implementation
    and Engine 1 reported no CRITICAL finding (a vacuous, unsatisfiable or
    tautological spec makes every mutant meaningless), else ``mutation`` is
    ``None``.  When Engine 4 says ``VIOLATED``, Engine 2 is told so
    (``implementation_violated``): its ``WEAK_SPEC`` then says to fix the
    implementation first, since a survivor may be the correct behaviour.
    ``findings`` are all engine findings in that order.

    An engine that cannot analyse the spec (``UnsupportedExpressionError`` or
    ``SpecParseError`` from the encoder) does not abort the audit: it adds a
    CRITICAL ``UNSUPPORTED_SPEC`` finding naming the engine, and its report
    stays ``None``.  If Engine 1 cannot analyse the spec, nothing else runs.

    Args:
        unit: The spec and its implementation (``None`` for spec-only inputs).
        config: Engine configuration.
        executor: Runs the implementation and its mutants.

    Raises:
        ExecutionError: if the sandbox cannot run at all (e.g. the worker
            process cannot be started).

    Example:
        >>> from custodes.adapters.smtlib_adapter import load_smtlib_source
        >>> [unit] = load_smtlib_source(
        ...     "(declare-const x Int)(declare-const result Int)"
        ...     "(assert (> x 0))(assert (= result (+ x 1)))", origin="inc.smt2")
        >>> audit = audit_unit(unit, DEFAULT_CONFIG, SubprocessExecutor(DEFAULT_CONFIG))
        >>> audit.verification.status.value, audit.mutation, audit.has_critical
        ('not_applicable', None, False)
    """
    spec = unit.spec
    findings: list[Finding] = []
    vacuity: VacuityReport | None = _engine(
        lambda: audit_vacuity(spec, config), spec, "Engine 1 (vacuity)", findings
    )
    verification: VerificationReport | None = None
    mutation: MutationReport | None = None
    if vacuity is not None:
        verification = _engine(
            lambda: verify_implementation(unit, config, executor),
            spec,
            "Engine 4 (implementation)",
            findings,
        )
        critical = any(f.severity is Severity.CRITICAL for f in vacuity.findings)
        violated = verification is not None and verification.status is VerificationStatus.VIOLATED
        if unit.implementation is not None and not critical:
            mutation = _engine(
                lambda: audit_mutations(unit, config, executor, implementation_violated=violated),
                spec,
                "Engine 2 (mutation)",
                findings,
            )
    return _unless_cancelled(
        FunctionAudit(
            function=spec.name,
            location=_location(spec.location),
            preconditions=[c.source for c in spec.preconditions],
            postconditions=[c.source for c in spec.postconditions],
            uses_real_abstraction=spec.uses_real_abstraction,
            vacuity=vacuity,
            verification=verification,
            mutation=mutation,
            findings=findings,
        )
    )


def audit_paths(
    paths: Sequence[Path],
    *,
    config: AuditConfig = DEFAULT_CONFIG,
    fn_name: str | None = None,
    executor: FunctionExecutor | None = None,
    changed: ChangedFiles | None = None,
) -> AuditReport:
    """Audit every spec'd function in the given files and directories.

    Inputs are processed in the order given; a directory is walked recursively
    and its files are taken in sorted path order (hidden directories and
    ``__pycache__`` are not entered; symbolic links to directories are not
    followed).  Inside a directory only files whose suffix has an adapter
    (:data:`~custodes.adapters.base.ADAPTER_REGISTRY`) are read; a file named
    explicitly that no adapter handles, that does not exist or that cannot be
    read is an error of the report, and so is any file that is not a regular
    file (a FIFO is never opened for a blocking read) or a symbolic link that
    cannot be resolved (dangling, or a loop).  A file reached twice is audited
    once.

    Args:
        paths: Files and directories.
        config: Engine configuration; ``min_mks`` becomes :attr:`AuditReport.min_mks`.
        fn_name: Audit only functions with this name (in every file).
        executor: Sandbox shared by all functions (``SubprocessExecutor(config)``
            when ``None``).
        changed: An incremental run (:func:`custodes.changes.changed_files`): only the
            files among ``paths`` that changed are read; the others are counted in
            :attr:`AuditReport.changes` as skipped.  A path that does not exist is still a
            load error.

    Returns:
        The report: ``files`` lists every file an adapter read, also those
        in which ``fn_name`` does not occur (a file that does not exist, cannot
        be read or has no adapter is not read: it is only in ``errors``, with
        its path), so "N functions audited in M files" counts the files read;
        ``functions`` the audits in
        file and source order, ``errors`` the load errors as CRITICAL
        ``UNSUPPORTED_SPEC`` findings with messages ``path:line: message``.

    Raises:
        ExecutionError: if the sandbox cannot run at all.
    """
    executor = executor if executor is not None else SubprocessExecutor(config)
    collected = _Collected(fn_name)
    audited: list[str] = []
    skipped = 0
    for file, explicit in _files(paths, collected):
        problem = _stat_problem(file) if explicit else None
        if problem is not None:
            collected.add_problem(str(file), problem)
            continue
        if changed is not None:
            if not changed.contains(file):
                skipped += 1
                continue
            audited.append(str(file))
        try:
            result = adapter_for(file, _options(config)).load_path(file)
        except AdapterError as exc:
            collected.add_problem(str(file), str(exc))
            continue
        collected.add(str(file), result)
    if fn_name is not None and not collected.found:
        where = ", ".join(str(p) for p in paths) or "the given paths"
        collected.errors.append(
            _error_finding(
                f"no spec'd function `{fn_name}` in {where}", path=None, line=None, function=fn_name
            )
        )
    report = _report(collected, config, executor)
    if changed is None:
        return report
    changes = ChangeReport.of(changed.base, changed.merge_base, audited, skipped)
    return report.model_copy(update={"changes": changes})


def audit_tests(
    paths: Sequence[Path | str],
    *,
    target: Path | str | None = None,
    mutation: bool = True,
    config: AuditConfig = DEFAULT_CONFIG,
    max_mutants: int | None = None,
    fail_on: Severity = DEFAULT_FAIL_ON,
    python: str | None = None,
    jobs: int = 1,
    test_timeout_s: float = 300.0,
    memory_mb: int | None = 4096,
    project_root: Path | str | None = None,
    runner: SuiteRunner | None = None,
    changed: ChangedFiles | None = None,
) -> AuditTestsReport:
    """Audit a pytest/unittest test suite (``custodes audit-tests``, ADR 0022).

    Every test in ``paths`` gets the static checks (``NO_ASSERTIONS``,
    ``TAUTOLOGICAL_ASSERTION``, ``BROAD_EXCEPTION_SWALLOW``, ``OVER_MOCKED_TEST``,
    ``TRIVIAL_HYPOTHESIS_ASSUME``).  With a ``target`` (and ``mutation`` true), each target
    function that a test file imports and uses is mutated, and the test files that use it
    run against every mutant; a kill score below ``config.min_mks`` is a
    ``WEAK_TEST_SUITE`` finding.  Runs that time out, crash or cannot start are ``UNKNOWN``,
    never killed.  Nothing here needs an LLM or the network.

    Args:
        paths: Test files and directories (in a directory: ``test_*.py`` and ``*_test.py``).
        target: The code under test (a file or directory); ``None`` runs only the static
            checks.
        mutation: ``False`` skips mutation testing even with a ``target``.
        config: Z3 time limit and seed, ``min_mks`` and the default ``max_mutants``.
        max_mutants: Most mutants per function (``config.max_mutants`` when ``None``).
        fail_on: The least serious finding severity that fails the gate.
        python: The interpreter that runs the tests (default: the running one).
        jobs: How many test runs may go at the same time.
        test_timeout_s: Wall-clock limit of the baseline run, and the most any mutant run
            gets.
        memory_mb: Address-space limit of a test run (``None``: none).
        project_root: Working directory of the test runs (default: the nearest directory
            above the first test path with a ``pyproject.toml``, ``setup.cfg``, ``setup.py``,
            ``pytest.ini`` or ``tox.ini``, else the current directory).
        runner: Runs the tests (a :class:`PytestRunner` built from ``python``, ``jobs`` and
            ``memory_mb`` when ``None``).
        changed: An incremental run (:func:`custodes.changes.changed_files`): the static
            checks cover only the changed test files, and mutation testing only the
            functions of changed target files (run with every test file that uses them).
            :attr:`AuditTestsReport.changes` lists the changed files audited and counts
            the unchanged ones skipped.

    Raises:
        ExecutionError: if no test run can be started (no such interpreter).
        ValueError: for ``max_mutants`` or ``jobs`` below 1, or a ``test_timeout_s`` that is
            not positive.
    """
    options = MutationOptions(
        min_mks=config.min_mks,
        max_mutants=config.max_mutants if max_mutants is None else max_mutants,
        test_timeout_s=test_timeout_s,
    )
    request = SuiteAuditRequest(
        paths=[Path(p) for p in paths],
        target=None if target is None else Path(target),
        mutation=mutation,
        config=config,
        options=options,
        fail_on=fail_on,
        project_root=None if project_root is None else Path(project_root),
        changed=changed,
    )

    def build_runner() -> SuiteRunner:
        if runner is not None:
            return runner
        return PytestRunner(
            python=python,
            jobs=jobs,
            memory_mb=memory_mb,
            hypothesis_seed=config.random_seed,
            sandbox_mode=config.sandbox_mode,
        )

    report = audit_test_suite(request, build_runner)
    check_cancelled()
    return report


def audit_source(
    source: str,
    *,
    language: Language = "python",
    origin: str | None = None,
    fn_name: str | None = None,
    config: AuditConfig = DEFAULT_CONFIG,
    executor: FunctionExecutor | None = None,
) -> AuditReport:
    """Audit every spec'd function of one source text (Python or SMT-LIB2).

    Args:
        source: The source text.
        language: ``"python"`` (contracts on module-level ``def``\\ s) or ``"smtlib"``.
        origin: Path reported in locations and errors (for Python also the
            implementation's module path, whose directory the sandbox runs in).
        fn_name: Audit only the function with this name; if the source has no
            such spec'd function the report gets an error saying so.
        config: Engine configuration; ``min_mks`` becomes :attr:`AuditReport.min_mks`.
        executor: Sandbox (``SubprocessExecutor(config)`` when ``None``).

    Returns:
        The report (``files`` is ``[origin]`` when an origin is given).

    Raises:
        CustodesError: for an unknown ``language``.
        ExecutionError: if the sandbox cannot run at all.

    Example:
        >>> report = audit_source(
        ...     "(declare-const x Int)(declare-const result Int)"
        ...     "(assert (> x 0))(assert (> x 1))(assert (= result x))",
        ...     language="smtlib", origin="pos.smt2")
        >>> report.passed, [f.kind.value for f in report.functions[0].findings]
        (True, ['REDUNDANT_CLAUSE'])
    """
    adapter = _adapter(language, config)
    executor = executor if executor is not None else SubprocessExecutor(config)
    collected = _Collected(fn_name)
    result = adapter.load_source(source, origin=origin)
    collected.add(origin, result)
    if fn_name is not None and not collected.found:
        where = origin if origin is not None else "the source"
        collected.errors.append(
            _error_finding(
                f"no spec'd function `{fn_name}` in {where}", path=None, line=None, function=fn_name
            )
        )
    return _report(collected, config, executor)


# ---------------------------------------------------------------------------
# Diff, verify, score
# ---------------------------------------------------------------------------


def diff_sources(
    source_a: str,
    source_b: str,
    *,
    fn_name: str | None = None,
    language_a: Language = "python",
    language_b: Language = "python",
    origin_a: str | None = None,
    origin_b: str | None = None,
    config: AuditConfig = DEFAULT_CONFIG,
) -> EquivalenceReport:
    """Compare the specs of one function in two sources with Engine 3.

    Args:
        source_a: Source of spec A (its parameter names are used in witnesses).
        source_b: Source of spec B (parameters matched with A's by position).
        fn_name: The function to compare in both sources.  ``None``: each source
            must contain exactly one spec'd function (they may have different names).
        language_a: Language of ``source_a``.
        language_b: Language of ``source_b``.
        origin_a: Path reported for ``source_a``.
        origin_b: Path reported for ``source_b``.
        config: Engine configuration.

    Returns:
        The :func:`~custodes.engines.equivalence.check_equivalence` report.

    Raises:
        CustodesError: if ``fn_name`` is ``None`` and a source does not contain
            exactly one spec'd function (the message lists the names found), or
            for an unknown language.
        SpecParseError: if a source does not load (its first error), or has no
            spec'd function ``fn_name``.
        SignatureMismatchError: if the two signatures are incompatible.
    """
    unit_a = _select(
        _adapter(language_a, config).load_source(source_a, origin=origin_a),
        fn_name,
        origin_a if origin_a is not None else "source A",
    )
    unit_b = _select(
        _adapter(language_b, config).load_source(source_b, origin=origin_b),
        fn_name,
        origin_b if origin_b is not None else "source B",
    )
    return _unless_cancelled(check_equivalence(unit_a.spec, unit_b.spec, config))


def diff_paths(
    path_a: Path,
    path_b: Path,
    *,
    fn_name: str | None = None,
    config: AuditConfig = DEFAULT_CONFIG,
) -> EquivalenceReport:
    """Compare the specs of one function in two files (any supported languages) with Engine 3.

    Raises:
        AdapterError: if a file has no adapter or cannot be read.
        CustodesError, SpecParseError, SignatureMismatchError: as for :func:`diff_sources`.
    """
    options = _options(config)
    unit_a = _select(adapter_for(path_a, options).load_path(Path(path_a)), fn_name, str(path_a))
    unit_b = _select(adapter_for(path_b, options).load_path(Path(path_b)), fn_name, str(path_b))
    return _unless_cancelled(check_equivalence(unit_a.spec, unit_b.spec, config))


def verify_source(
    source: str,
    *,
    fn_name: str | None = None,
    origin: str | None = None,
    config: AuditConfig = DEFAULT_CONFIG,
    executor: FunctionExecutor | None = None,
) -> list[VerificationReport]:
    """Run Engine 4 on every spec'd function of a Python source (or only ``fn_name``).

    The source is loaded strictly
    (:func:`~custodes.adapters.python_adapter.load_python_source`): with
    ``fn_name``, only that function must load.

    Returns:
        One report per function, in source order (empty if no function has a contract).

    Raises:
        SpecParseError: the first load error, or ``fn_name`` is not a spec'd
            module-level function.
        UnsupportedExpressionError: for a clause the encoder cannot represent.
        ExecutionError: if the sandbox cannot run at all.

    Example:
        >>> [report] = verify_source(
        ...     "from custodes import ensures\\n"
        ...     "@ensures('result > x')\\n"
        ...     "def inc(x: int) -> int:\\n"
        ...     "    return x + 1\\n")
        >>> report.status.value
        'verified_proven'
    """
    units = load_python_source(
        source,
        origin=origin,
        fn_name=fn_name,
        contract_libraries=frozenset(config.contract_libraries),
    )
    executor = executor if executor is not None else SubprocessExecutor(config)
    reports: list[VerificationReport] = []
    for unit in units:
        check_cancelled()
        reports.append(verify_implementation(unit, config, executor))
    return _unless_cancelled(reports)


def score_sources(
    candidate_source: str,
    gold_source: str,
    fn_name: str,
    *,
    config: AuditConfig = DEFAULT_CONFIG,
    executor: FunctionExecutor | None = None,
) -> RewardBreakdown:
    """RLVR reward of the contract on ``fn_name`` in ``candidate_source`` against the gold's.

    Both sources are Python modules with contracts on ``fn_name``.  The
    reference implementation is the gold source's ``def fn_name``; when that
    ``def`` is only a stub (its body, after an optional docstring, is ``...``,
    ``pass`` or ``raise NotImplementedError``), the candidate's ``def`` is used
    instead.  Scoring is :func:`~custodes.bench.reward.compute_rlvr_reward`.

    A candidate source whose ``fn_name`` contract does not load scores ``0.0``
    with ``gate_failure`` ``SPEC_PARSE_ERROR`` (as in
    :func:`~custodes.bench.runner.score_candidates`); when the candidate's
    implementation is needed and its signature differs from the gold's, it
    scores ``0.0`` with ``SIGNATURE_MISMATCH``.

    Raises:
        SpecParseError: if the gold source does not load or lacks a contract on ``fn_name``.
        CustodesError: if neither source implements ``fn_name`` (both are stubs).
        SignatureMismatchError: if the gold's ``def`` does not match its own spec.
        ExecutionError: if the sandbox cannot run at all.
    """
    [gold] = load_python_source(gold_source, fn_name=fn_name)
    try:
        [candidate] = load_python_source(candidate_source, fn_name=fn_name)
    except CustodesError as exc:
        return _unless_cancelled(
            rejected_reward(GATE_SPEC_PARSE_ERROR, f"The candidate does not parse: {exc}")
        )
    impl_source = gold_source
    if not _implemented(gold.implementation):
        if not _implemented(candidate.implementation):
            raise CustodesError(
                f"no reference implementation of `{fn_name}`: the gold's and the candidate's "
                "`def` are both stubs"
            )
        problem = signature_problem(candidate.spec, gold.spec)
        if problem is not None:
            return _unless_cancelled(
                rejected_reward(
                    GATE_SIGNATURE_MISMATCH,
                    f"The candidate's signature is incompatible with the gold spec's: {problem}.",
                )
            )
        impl_source = candidate_source
    return _unless_cancelled(
        compute_rlvr_reward(
            candidate.spec, gold.spec, impl_source, config=config, executor=executor
        )
    )


# ---------------------------------------------------------------------------
# Disambiguation
# ---------------------------------------------------------------------------


def disambiguate(
    requirement: str,
    signature: str,
    *,
    generator: SpecGenerator,
    samples: int,
    config: AuditConfig = DEFAULT_CONFIG,
) -> DisambiguationReport:
    """Generate candidate specs for a requirement, filter them with Engine 1, cluster with Engine 3.

    Steps: ``generator.generate(requirement, signature, samples)`` (a sample the
    generator could not use, ``GeneratedSpec.error`` set, is rejected with
    ``GENERATION_ERROR: <error>``); merge each candidate's repeated clauses
    (:func:`~custodes.bench.reward.distinct_clauses`) and reject one that is
    still too large to analyse with ``UNSUPPORTED_SPEC: <why>``
    (:func:`~custodes.bench.reward.candidate_size_problem`), so one runaway
    sample cannot stall the command; build each candidate's spec against
    ``signature`` (a candidate that does not parse is rejected with
    ``SPEC_PARSE_ERROR: <message>``); run Engine 1 on it (a
    hard-gate finding rejects it with the finding kind, a hard-gate check that
    ended ``UNKNOWN`` with ``UNDECIDED_GATE_CHECK: <checks>``: an undecided
    check is not a pass, ADR 0009; a spec the encoder cannot represent with
    ``UNSUPPORTED_SPEC: <message>``); cluster the valid candidates with
    :func:`~custodes.engines.equivalence.cluster_specs`.  The clustering's
    ``clusters`` and ``unknown_pairs`` are given as candidate indices.

    Args:
        requirement: The natural-language requirement.
        signature: A Python signature, e.g. ``"def withdraw(balance: int, amount: int) -> int"``.
        generator: The spec generator (an LLM provider or a test double).
        samples: How many candidates to ask for (at least 1).
        config: Engine configuration.

    Returns:
        Every candidate with its validity, and the clustering (``None`` when no
        candidate is valid).

    Raises:
        CustodesError: if ``samples`` is below 1.
        UnsupportedExpressionError: if ``signature`` is malformed or uses unsupported types.
        LLMUnavailableError: propagated from the generator.
    """
    if samples < 1:
        raise CustodesError(f"samples must be at least 1 (got {samples})")
    name, params, return_type = parse_signature(signature)
    candidates: list[CandidateSpec] = []
    valid: list[tuple[int, SpecIR]] = []
    for index, generated in enumerate(generator.generate(requirement, signature, samples)):
        requires, ensures = list(generated.requires), list(generated.ensures)
        distinct_requires, distinct_ensures = distinct_clauses(requires), distinct_clauses(ensures)
        too_large = candidate_size_problem(distinct_requires, distinct_ensures)
        reason: str | None
        if generated.error is not None:
            reason = f"{GENERATION_ERROR}: {generated.error}"
        elif too_large is not None:
            reason = f"{GATE_UNSUPPORTED_SPEC}: {too_large}"
        else:
            try:
                spec = build_spec(
                    name,
                    params,
                    return_type,
                    requires=distinct_requires,
                    ensures=distinct_ensures,
                )
            except CustodesError as exc:
                reason = f"{GATE_SPEC_PARSE_ERROR}: {exc}"
            else:
                reason = _gate_rejection(spec, config)
                if reason is None:
                    valid.append((index, spec))
        candidates.append(
            CandidateSpec(
                index=index,
                requires=requires,
                ensures=ensures,
                valid=reason is None,
                rejection_reason=reason,
            )
        )
    clustering: ClusteringReport | None = None
    if valid:
        indices = [index for index, _ in valid]
        clustering = _by_candidate_index(
            cluster_specs([spec for _, spec in valid], config), indices
        )
    return _unless_cancelled(
        DisambiguationReport(
            requirement=requirement,
            signature=signature,
            model=generator.model,
            candidates=candidates,
            clustering=clustering,
        )
    )


def _gate_rejection(spec: SpecIR, config: AuditConfig) -> str | None:
    """Why Engine 1's hard gate rejects ``spec`` (``None`` if it passes)."""
    try:
        vacuity = audit_vacuity(spec, config)
    except _ANALYSIS_ERRORS as exc:
        return f"{GATE_UNSUPPORTED_SPEC}: {exc}"
    if vacuity.gate_failure is not None:
        return vacuity.gate_failure.value
    if vacuity.gate_undecided:
        return f"{GATE_UNDECIDED_PREFIX}: {', '.join(vacuity.gate_undecided)}"
    return None


def _by_candidate_index(report: ClusteringReport, indices: Sequence[int]) -> ClusteringReport:
    """``report`` (about ``specs[i]``) with spec positions replaced by ``indices[i]``."""
    return ClusteringReport(
        clusters=[[indices[i] for i in members] for members in report.clusters],
        agreement_rate=report.agreement_rate,
        questions=report.questions,
        unknown_pairs=[(indices[a], indices[b]) for a, b in report.unknown_pairs],
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _Collected:
    """Units, load errors and files gathered for one audit, with the ``fn_name`` filter."""

    def __init__(self, fn_name: str | None) -> None:
        self.fn_name = fn_name
        self.files: list[str] = []
        self.units: list[FunctionUnit] = []
        self.errors: list[Finding] = []
        self.unread_contracts: dict[ContractLibrary, int] = {}
        self.found = False
        """Whether some input has ``fn_name`` (a loaded unit or an error attributed to it)."""

    def add(self, file: str | None, result: AdapterResult) -> None:
        """Record what an adapter loaded from ``file``, keeping only ``fn_name``'s part."""
        units = result.units
        errors = result.errors
        if self.fn_name is not None:
            units = [u for u in units if u.spec.name == self.fn_name]
            errors = [e for e in errors if _attributed(e) in (None, self.fn_name)]
            self.found = (
                self.found or bool(units) or any(_attributed(e) == self.fn_name for e in errors)
            )
        if file is not None:
            self.files.append(file)  # read, whether or not ``fn_name`` is in it
        for library, count in result.unread_contracts.items():
            self.unread_contracts[library] = self.unread_contracts.get(library, 0) + count
        self.units.extend(units)
        self.errors.extend(_load_error(e, file) for e in errors)

    def add_problem(self, file: str, message: str) -> None:
        """Record a file that could not be loaded at all (no adapter, unreadable, missing).

        It is not one of the files read: its error carries its path.
        """
        self.errors.append(_error_finding(message, path=file, line=None, function=FILE_LEVEL))


def _report(collected: _Collected, config: AuditConfig, executor: FunctionExecutor) -> AuditReport:
    """Audit the collected units and assemble the report (with the sandbox, if code ran)."""
    functions = [audit_unit(unit, config, executor) for unit in collected.units]
    return _unless_cancelled(
        AuditReport(
            version=__version__,
            files=collected.files,
            functions=functions,
            errors=collected.errors,
            min_mks=config.min_mks,
            sandbox=sandbox_report(getattr(executor, "sandbox_used", None)),
            unread_contracts=dict(sorted(collected.unread_contracts.items())),
        )
    )


def _unless_cancelled(result: _Result) -> _Result:
    """``result``, unless the operation's token was cancelled meanwhile.

    The last checkpoint inside an engine can pass just before a cancellation
    arrives; this final check makes sure a cancelled operation raises
    :class:`~custodes.errors.OperationCancelled` instead of returning its
    result as if it had not been cancelled.  A no-op outside a scope.
    """
    check_cancelled()
    return result


def _files(paths: Sequence[Path], collected: _Collected) -> list[tuple[Path, bool]]:
    """Expand ``paths`` into ``(file, named explicitly)`` pairs, without duplicates."""
    seen: set[Path] = set()
    out: list[tuple[Path, bool]] = []
    for raw in paths:
        path = Path(raw)
        entries = (
            [(f, False) for f in _walk(path, collected)] if _is_directory(path) else [(path, True)]
        )
        for file, explicit in entries:
            key = _identity(file)
            if key not in seen:
                seen.add(key)
                out.append((file, explicit))
    return out


def _is_directory(path: Path) -> bool:
    """``path.is_dir()``, or ``False`` if ``path`` cannot be inspected (it is then a file
    named explicitly, and :func:`_stat_problem` reports why it cannot be read)."""
    try:
        return path.is_dir()
    except OSError:
        return False


_MISSING_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EBADF})
"""``stat`` errors reported as "no such file or directory" (``Path.exists()`` is ``False``)."""


def _stat_problem(file: Path) -> str | None:
    """Why a file named explicitly cannot be read (``None`` if ``stat`` succeeds).

    Missing files keep the message of ``Path.exists()``; any other ``OSError``
    (no search permission on a parent directory, a name that is too long) says
    what the system reported.
    """
    try:
        file.stat()
    except OSError as exc:
        if exc.errno in _MISSING_ERRNOS:
            return f"no such file or directory: `{file}`"
        return f"cannot read `{file}`: {exc.strerror or exc}"
    return None


def _identity(file: Path) -> Path:
    """The resolved path of ``file`` (to audit it once), or its absolute path if it has none.

    ``Path.resolve`` raises ``RuntimeError`` (Python 3.11) or ``OSError`` for a
    symbolic link loop; such a file is still listed, and reading it then fails
    with a load error of the report.
    """
    try:
        return file.resolve()
    except (OSError, RuntimeError):
        return Path(os.path.abspath(file))


def _walk(root: Path, collected: _Collected) -> list[Path]:
    """Files under ``root`` that an adapter handles, sorted by their path below ``root``."""

    def unreadable(exc: OSError) -> None:
        where = exc.filename if exc.filename is not None else str(root)
        collected.add_problem(str(where), f"cannot read directory `{where}`: {exc.strerror}")

    found: list[Path] = []
    for directory, subdirectories, names in os.walk(root, onerror=unreadable):
        subdirectories[:] = sorted(
            d for d in subdirectories if not d.startswith(".") and d not in _SKIPPED_DIRECTORIES
        )
        found.extend(
            Path(directory) / name
            for name in names
            if Path(name).suffix.lower() in ADAPTER_REGISTRY
        )
    return sorted(found, key=lambda file: file.relative_to(root).parts)


def _adapter(language: str, config: AuditConfig) -> SpecAdapter:
    """A new adapter for ``language``, reading what ``config`` asks for."""
    factory = _ADAPTERS.get(language)
    if factory is None:
        known = ", ".join(sorted(_ADAPTERS))
        raise CustodesError(f"unknown spec language `{language}`; supported: {known}")
    return factory(_options(config))


def _options(config: AuditConfig) -> AdapterOptions:
    """The adapter options ``config`` implies (its contract libraries, ADR 0026)."""
    return AdapterOptions(contract_libraries=frozenset(config.contract_libraries))


def _split_message(error: SpecParseError) -> str:
    """The message of ``error`` without the ``path:line: `` prefix :class:`SpecParseError` adds."""
    text = str(error)
    if error.path is None:
        return text
    prefix = f"{error.path}:{error.line}: " if error.line is not None else f"{error.path}: "
    return text.removeprefix(prefix)


def _attributed(error: SpecParseError) -> str | None:
    """The function an adapter error belongs to (``None`` for a file-level error)."""
    match = _FUNCTION_PREFIX.match(_split_message(error))
    return match.group(1) if match else None


def _load_error(error: SpecParseError, file: str | None) -> Finding:
    """An adapter error as a CRITICAL ``UNSUPPORTED_SPEC`` finding (message ``path:line: ...``)."""
    path = error.path if error.path is not None else file
    return _error_finding(
        _split_message(error),
        path=path,
        line=error.line,
        function=_attributed(error) or FILE_LEVEL,
    )


def _error_finding(message: str, *, path: str | None, line: int | None, function: str) -> Finding:
    """A CRITICAL ``UNSUPPORTED_SPEC`` finding for an input that could not be loaded.

    The message reads ``path:line: message`` (``path: message`` without a line;
    a source without a path is called ``<source>``).
    """
    if line is not None:
        message = f"{path if path is not None else SOURCE_WITHOUT_PATH}:{line}: {message}"
    elif path is not None:
        message = f"{path}: {message}"
    has_location = path is not None or line is not None
    return Finding(
        kind=FindingKind.UNSUPPORTED_SPEC,
        severity=Severity.CRITICAL,
        function=function,
        message=message,
        location=SourceLocation(path=path, line=line) if has_location else None,
    )


def _engine(
    run: Callable[[], _Report], spec: SpecIR, engine: str, findings: list[Finding]
) -> _Report | None:
    """Run one engine; add its findings, or an ``UNSUPPORTED_SPEC`` finding if it cannot analyse.

    Inside a :func:`~custodes.cancellation.cancellation_scope` a cancelled
    token stops the audit here (and inside the engines) with
    :class:`~custodes.errors.OperationCancelled`.
    """
    check_cancelled()
    try:
        report = run()
    except _ANALYSIS_ERRORS as exc:
        findings.append(
            Finding(
                kind=FindingKind.UNSUPPORTED_SPEC,
                severity=Severity.CRITICAL,
                function=spec.name,
                message=f"{engine} cannot analyse the spec: {exc}",
                location=_location(spec.location),
            )
        )
        return None
    findings.extend(report.findings)
    return report


def _location(span: SourceSpan | None) -> SourceLocation | None:
    """A spec's :class:`SourceSpan` (0-based column) as a :class:`SourceLocation` (1-based)."""
    if span is None:
        return None
    return SourceLocation(
        path=span.path,
        line=span.line,
        column=None if span.column is None else span.column + 1,
        end_line=span.end_line,
    )


def _select(result: AdapterResult, fn_name: str | None, where: str) -> FunctionUnit:
    """The one unit of ``result`` to compare (see :func:`diff_sources` for the rules)."""
    names = ", ".join(f"`{u.spec.name}`" for u in result.units)
    if fn_name is None:
        if result.errors:
            raise result.errors[0]
        if len(result.units) != 1:
            found = f"found {len(result.units)}: {names}" if result.units else "found none"
            raise CustodesError(
                f"{where} must contain exactly one spec'd function when no function name is "
                f"given; {found}"
            )
        return result.units[0]
    for unit in result.units:
        if unit.spec.name == fn_name:
            return unit
    own = [e for e in result.errors if _attributed(e) == fn_name]
    general = [e for e in result.errors if _attributed(e) is None]
    if own or general:
        raise (own or general)[0]
    raise SpecParseError(
        f"no spec'd function `{fn_name}` in {where}; spec'd functions: {names or 'none'}"
    )


def _implemented(implementation: Implementation | None) -> bool:
    """False for a missing ``def`` and for a stub (``...``, ``pass``, ``raise NotImplementedError``)."""
    if implementation is None:
        return False
    body = implementation.function_ast().body
    if body and _is_docstring(body[0]):
        body = body[1:]
    return any(not _is_placeholder(stmt) for stmt in body)


def _is_docstring(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _is_placeholder(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Pass):
        return True
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
        return stmt.value.value is Ellipsis
    if isinstance(stmt, ast.Raise) and stmt.exc is not None:
        exc = stmt.exc.func if isinstance(stmt.exc, ast.Call) else stmt.exc
        return isinstance(exc, ast.Name) and exc.id == "NotImplementedError"
    return False
