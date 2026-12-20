"""Tests for the application layer, :mod:`custodes.api` (ARCHITECTURE.md §4.7).

Every verdict comes from the real engines: real Z3 queries and real sandboxed
execution (:class:`~custodes.runtime.sandbox.SubprocessExecutor`).  The only
test double is the LLM spec generator behind the ``SpecGenerator`` protocol
(:class:`FakeGenerator`), which CLAUDE.md allows.  Witnesses that a test relies
on are checked independently with the concrete evaluator.

Expensive audits are shared through module-scoped fixtures.  No test pins which
Z3 search path produced a witness (ADR 0010).
"""

from __future__ import annotations

import doctest
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from custodes import api
from custodes.adapters.base import load_path
from custodes.adapters.python_adapter import load_python_source
from custodes.api import (
    FILE_LEVEL,
    audit_paths,
    audit_source,
    audit_unit,
    diff_paths,
    diff_sources,
    disambiguate,
    score_sources,
    verify_source,
)
from custodes.bench.reward import MAX_CANDIDATE_CHARS, MAX_CANDIDATE_CLAUSES
from custodes.config import AuditConfig
from custodes.engines.mutation import audit_mutations
from custodes.errors import AdapterError, CustodesError, SignatureMismatchError, SpecParseError
from custodes.ir.evaluator import PyValue, all_hold
from custodes.ir.parser import build_spec, parse_signature
from custodes.ir.schema import Clause, ClauseKind, ClauseLanguage, FunctionUnit, SpecIR
from custodes.llm.generator import GeneratedSpec
from custodes.reporting.models import (
    AnalysisMode,
    AuditReport,
    CandidateSpec,
    DisambiguationReport,
    EquivalenceStatus,
    FindingKind,
    FunctionAudit,
    Severity,
    Verdict,
    VerificationStatus,
    value_repr,
)
from custodes.runtime.base import ExecOutcome, ExecutionJob
from custodes.runtime.sandbox import SubprocessExecutor

CONFIG = AuditConfig(timeout_ms=10_000, dynamic_samples=20)
"""Generous solver timeout so symbolic verdicts do not depend on machine speed."""

WITHDRAW = """\
from custodes import ensures, requires


@requires("balance >= 0")
@requires("amount > 0")
@ensures("result >= 0")
@ensures("implies(amount <= balance, result == balance - amount)")
@ensures("implies(amount > balance, result == balance)")
def withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance
"""
"""The SPECS.md §4 example, verbatim."""

WITHDRAW_EQUIVALENT = """\
from custodes import ensures, requires


@requires("amount > 0 and balance >= 0")
@ensures("result == (balance - amount if amount <= balance else balance)")
def withdraw(balance: int, amount: int) -> int:
    return balance - amount if amount <= balance else balance
"""
"""The same contract, written differently."""

WEAK_WITHDRAW = """\
from custodes import ensures, requires


@requires("balance >= 0")
@requires("amount > 0")
@ensures("result >= 0")
def withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance
"""
"""SPECS.md §9 Phase 3: ``result >= 0`` alone is a weak spec for withdraw."""

WITHDRAW_STUB = """\
from custodes import ensures, requires


@requires("balance >= 0")
@requires("amount > 0")
@ensures("result >= 0")
@ensures("implies(amount <= balance, result == balance - amount)")
@ensures("implies(amount > balance, result == balance)")
def withdraw(balance: int, amount: int) -> int:
    \"\"\"The gold contract only; the body is a stub.\"\"\"
    ...
"""

VACUOUS = """\
from custodes import ensures, requires


@requires("x > 0")
@requires("x < 0")
@ensures("result == x")
def ident(x: int) -> int:
    return x
"""

BROKEN_AND_GOOD = """\
from custodes import ensures, requires


@requires("x >")
@ensures("result == x + 1")
def broken(x: int) -> int:
    return x + 1


@requires("x >= 0")
@ensures("result == x + 1")
def inc(x: int) -> int:
    return x + 1
"""
"""``broken``'s precondition does not parse (line 4); ``inc`` is fine."""

HELPERS = """\
from custodes import ensures, requires


def plain(x: int) -> int:
    return x


@requires("x >= 0")
@ensures("result == x + 1")
def inc(x: int) -> int:
    return x + 1
"""

LOOPING = """\
from custodes import ensures, requires


@requires("n >= 0")
@requires("n <= 50")
@ensures("result == n * (n + 1) // 2")
def triangle(n: int) -> int:
    total = 0
    for i in range(n + 1):
        total += i
    return total
"""
"""A loop: Engines 2 and 4 run in dynamic mode, through the sandbox."""

CLAMP_SMT = """\
(set-info :custodes-function "clamp")
(declare-const x Int)
(declare-const lo Int)
(declare-const hi Int)
(declare-const result Int)
(assert (! (<= lo hi) :named pre_ordered))
(assert (! (and (<= lo result) (<= result hi)) :named post_in_range))
(assert (! (=> (and (<= lo x) (<= x hi)) (= result x)) :named post_identity))
"""

WITHDRAW_SMT = """\
(set-info :custodes-function "withdraw")
(declare-const balance Int)
(declare-const amount Int)
(declare-const result Int)
(assert (! (>= balance 0) :named pre_balance_nonneg))
(assert (! (> amount 0) :named pre_amount_pos))
(assert (! (=> (<= amount balance) (= result (- balance amount))) :named post_debit))
(assert (! (=> (> amount balance) (= result balance)) :named post_refuse))
"""

VACUOUS_SMT = """\
(declare-const x Int)
(declare-const result Int)
(assert (! (> x 0) :named pre_pos))
(assert (! (< x 0) :named pre_neg))
(assert (! (= result x) :named post_same))
"""

WITHDRAW_SIGNATURE = "def withdraw(balance: int, amount: int) -> int"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _only(report: AuditReport, name: str) -> FunctionAudit:
    [audit] = [fn for fn in report.functions if fn.function == name]
    return audit


def _env(inputs: Mapping[str, Any], **extra: Any) -> dict[str, PyValue]:
    """A witness's JSON values as an evaluator environment (plus e.g. ``result``)."""
    return {**inputs, **extra}


def _strip_elapsed(value: Any) -> Any:
    """``value`` (a JSON tree) without ``elapsed_ms`` keys."""
    if isinstance(value, dict):
        return {k: _strip_elapsed(v) for k, v in value.items() if k != "elapsed_ms"}
    if isinstance(value, list):
        return [_strip_elapsed(v) for v in value]
    return value


def _withdraw_spec(requires: Sequence[str], ensures: Sequence[str]) -> SpecIR:
    name, params, return_type = parse_signature(WITHDRAW_SIGNATURE)
    return build_spec(name, params, return_type, requires=requires, ensures=ensures)


class CountingExecutor(SubprocessExecutor):
    """The real sandbox; counts how often it is constructed and records the jobs it runs."""

    created = 0

    def __init__(self, config: AuditConfig) -> None:
        super().__init__(config)
        type(self).created += 1
        self.batches: list[list[ExecutionJob]] = []

    def run(self, jobs: Sequence[ExecutionJob]) -> list[list[ExecOutcome]]:
        self.batches.append(list(jobs))
        return super().run(jobs)


# ---------------------------------------------------------------------------
# Shared audits
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def project(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A directory tree with Python, SMT-LIB2 and unrelated files."""
    root = tmp_path_factory.mktemp("project")
    _write(root / "withdraw.py", WITHDRAW)
    _write(root / "notes.txt", "not a spec\n")
    _write(root / "nested" / "clamp.smt2", CLAMP_SMT)
    _write(root / "nested" / "helpers.py", HELPERS)
    _write(root / "nested" / "README.md", "# docs\n")
    _write(root / ".hidden" / "secret.py", HELPERS)
    _write(root / "__pycache__" / "cached.py", HELPERS)
    return root


@pytest.fixture(scope="module")
def withdraw_report(project: Path) -> AuditReport:
    return audit_paths([project / "withdraw.py"], config=CONFIG)


@pytest.fixture(scope="module")
def weak_report() -> AuditReport:
    return audit_source(WEAK_WITHDRAW, config=CONFIG)


@pytest.fixture(scope="module")
def vacuous_report() -> AuditReport:
    return audit_source(VACUOUS, config=CONFIG)


@pytest.fixture(scope="module")
def project_report(project: Path) -> AuditReport:
    return audit_paths([project], config=CONFIG)


# ---------------------------------------------------------------------------
# audit_paths / audit_source / audit_unit
# ---------------------------------------------------------------------------


def test_the_specs_withdraw_module_passes_cleanly(withdraw_report: AuditReport) -> None:
    path = withdraw_report.files[0]
    assert withdraw_report.files == [path]
    assert path.endswith("withdraw.py")
    assert withdraw_report.errors == []
    assert withdraw_report.passed is True
    assert withdraw_report.failure_reasons == []
    assert withdraw_report.min_mks == CONFIG.min_mks
    audit = _only(withdraw_report, "withdraw")
    assert audit.verification is not None
    assert audit.verification.status is VerificationStatus.VERIFIED_PROVEN
    assert audit.mutation is not None
    assert audit.mutation.mks == 1.0
    assert audit.mutation.killed > 0
    assert audit.mutation.survived == 0
    assert audit.vacuity is not None
    assert audit.vacuity.gate_failure is None
    assert audit.vacuity.gate_undecided == []
    assert not audit.has_critical


def test_function_audit_carries_the_spec_and_all_engine_findings_in_order(
    withdraw_report: AuditReport,
) -> None:
    audit = _only(withdraw_report, "withdraw")
    assert audit.preconditions == ["balance >= 0", "amount > 0"]
    assert audit.postconditions == [
        "result >= 0",
        "implies(amount <= balance, result == balance - amount)",
        "implies(amount > balance, result == balance)",
    ]
    assert audit.uses_real_abstraction is False
    assert audit.location is not None
    assert audit.location.path == withdraw_report.files[0]
    assert audit.location.line is not None
    assert audit.vacuity is not None
    assert audit.verification is not None
    assert audit.mutation is not None
    assert audit.findings == [
        *audit.vacuity.findings,
        *audit.verification.findings,
        *audit.mutation.findings,
    ]


def test_a_weak_spec_fails_with_weak_spec_and_surviving_mutants(weak_report: AuditReport) -> None:
    audit = _only(weak_report, "withdraw")
    assert audit.verification is not None
    assert audit.verification.status is VerificationStatus.VERIFIED_PROVEN
    assert audit.mutation is not None
    assert audit.mutation.mks is not None
    assert audit.mutation.mks < CONFIG.min_mks
    assert audit.mutation.survived > 0
    assert FindingKind.WEAK_SPEC in [f.kind for f in audit.findings]
    assert weak_report.passed is False
    assert any("mutation kill score" in reason for reason in weak_report.failure_reasons)
    # A surviving mutant's witness is genuine: the input is valid and the mutant's output passes Q.
    survivor = next(m for m in audit.mutation.mutants if m.status.value == "survived")
    assert survivor.witness is not None
    spec = _withdraw_spec(["balance >= 0", "amount > 0"], ["result >= 0"])
    inputs = survivor.witness.inputs
    assert all_hold(spec.preconditions, _env(inputs))
    assert all_hold(spec.postconditions, _env(inputs, result=survivor.witness.outputs["mutant"]))


DISCOUNT = """
from custodes import ensures, requires

@requires("price >= 0")
@requires("0 <= percent <= 100")
@ensures("result == price * (100 - percent) // 100")
def apply_discount(price: int, percent: int) -> int:
    return price - price * percent // 100
"""


def test_survivors_of_a_violated_implementation_ask_to_fix_it_first() -> None:
    """``return 0`` survives on price=1, percent=1, where the contract demands 0.

    The implementation (rounding the discount down, not the price) returns 1
    there, so the survivor is the correct behaviour: "strengthen the
    postconditions so that they reject the survivors" would be wrong advice.
    """
    report = audit_source(DISCOUNT, origin="discount.py", config=CONFIG)
    audit = _only(report, "apply_discount")
    assert audit.verification is not None
    assert audit.verification.status is VerificationStatus.VIOLATED
    weak = next(f for f in audit.findings if f.kind is FindingKind.WEAK_SPEC)
    assert weak.details["implementation_violated"] is True
    assert "fix the implementation first and audit again" in weak.message
    assert "a survivor may be the correct behaviour" in weak.message
    assert "wrong implementation" not in weak.message
    assert "Strengthen the postconditions so that they reject the survivors." not in weak.message
    # Engine 2 alone (no Engine 4 verdict) keeps the plain advice.
    [unit] = load_python_source(textwrap.dedent(DISCOUNT), origin="discount.py")
    alone = audit_mutations(unit, CONFIG, SubprocessExecutor(CONFIG))
    plain = next(f for f in alone.findings if f.kind is FindingKind.WEAK_SPEC)
    assert plain.details["implementation_violated"] is False
    assert "Strengthen the postconditions so that they reject the survivors." in plain.message
    # The classification does not depend on the advice.
    assert audit.mutation is not None
    assert [m.status for m in alone.mutants] == [m.status for m in audit.mutation.mutants]


def test_a_vacuous_spec_skips_the_mutation_audit(vacuous_report: AuditReport) -> None:
    audit = _only(vacuous_report, "ident")
    assert audit.vacuity is not None
    assert audit.vacuity.gate_failure is FindingKind.VACUOUS_PRECONDITION
    assert audit.mutation is None
    assert audit.verification is not None  # Engine 4 still runs (ARCHITECTURE.md §4.7)
    assert audit.has_critical
    assert vacuous_report.passed is False
    assert any("VACUOUS_PRECONDITION" in reason for reason in vacuous_report.failure_reasons)


def test_a_load_error_and_a_good_function_are_both_reported(tmp_path: Path) -> None:
    path = _write(tmp_path / "mod.py", BROKEN_AND_GOOD)
    report = audit_paths([path], config=CONFIG)
    assert report.files == [str(path)]
    [error] = report.errors
    assert error.kind is FindingKind.UNSUPPORTED_SPEC
    assert error.severity is Severity.CRITICAL
    assert error.function == "broken"
    assert error.message.startswith(f"{path}:4: ")
    assert "invalid requires clause" in error.message
    assert error.location is not None
    assert (error.location.path, error.location.line) == (str(path), 4)
    [audit] = report.functions
    assert audit.function == "inc"
    assert audit.verification is not None
    assert audit.verification.status is VerificationStatus.VERIFIED_PROVEN
    assert audit.mutation is not None
    assert audit.mutation.mks == 1.0
    assert report.passed is False
    assert report.failure_reasons == [f"UNSUPPORTED_SPEC in `broken`: {error.message}"]


def test_a_source_without_origin_names_errors_by_line() -> None:
    report = audit_source(BROKEN_AND_GOOD, config=CONFIG, fn_name="broken")
    assert report.files == []
    assert report.functions == []
    [error] = report.errors
    assert error.message.startswith("<source>:4: `broken`: ")
    assert error.location is not None
    assert (error.location.path, error.location.line) == (None, 4)


def test_a_file_level_syntax_error_is_reported_with_its_line(tmp_path: Path) -> None:
    path = _write(tmp_path / "bad.py", "def f(:\n    pass\n")
    report = audit_paths([path], config=CONFIG)
    [error] = report.errors
    assert error.function == FILE_LEVEL
    assert error.message.startswith(f"{path}:1: invalid Python syntax")
    assert report.functions == []
    assert report.passed is False


def test_a_directory_is_walked_recursively_in_sorted_order(
    project: Path, project_report: AuditReport
) -> None:
    assert project_report.files == [
        str(project / "nested" / "clamp.smt2"),
        str(project / "nested" / "helpers.py"),
        str(project / "withdraw.py"),
    ]
    assert [fn.function for fn in project_report.functions] == ["clamp", "inc", "withdraw"]
    assert project_report.errors == []  # notes.txt and README.md are skipped silently
    assert project_report.passed is True


def test_an_explicit_file_without_adapter_is_an_error(project: Path) -> None:
    notes = project / "notes.txt"
    report = audit_paths([project / "nested" / "clamp.smt2", notes], config=CONFIG)
    # notes.txt is not read (no adapter): it is an error, not one of the files read.
    assert report.files == [str(project / "nested" / "clamp.smt2")]
    [error] = report.errors
    assert error.kind is FindingKind.UNSUPPORTED_SPEC
    assert error.function == FILE_LEVEL
    assert error.message.startswith(f"{notes}: no spec adapter for")
    assert error.location is not None
    assert error.location.path == str(notes)
    assert [fn.function for fn in report.functions] == ["clamp"]
    assert report.passed is False


def test_a_missing_file_is_an_error(tmp_path: Path) -> None:
    missing = tmp_path / "missing.py"
    report = audit_paths([missing], config=CONFIG)
    [error] = report.errors
    assert error.message.startswith(f"{missing}: no such file")
    assert report.passed is False
    assert report.files == []  # it was not read ("0 functions audited in 0 files")


def test_a_file_reached_twice_is_audited_once(project: Path) -> None:
    clamp = project / "nested" / "clamp.smt2"
    report = audit_paths([clamp, project / "nested", clamp], config=CONFIG, fn_name="clamp")
    assert report.files == [str(clamp), str(project / "nested" / "helpers.py")]
    assert [fn.function for fn in report.functions] == ["clamp"]


def test_an_smtlib_spec_has_no_implementation_to_verify_or_mutate(
    project_report: AuditReport,
) -> None:
    audit = _only(project_report, "clamp")
    assert audit.verification is not None
    assert audit.verification.status is VerificationStatus.NOT_APPLICABLE
    assert audit.mutation is None
    assert audit.preconditions == ["(<= lo hi)"]
    assert not audit.has_critical


def test_an_smtlib_verdict_depends_only_on_its_findings() -> None:
    report = audit_source(VACUOUS_SMT, language="smtlib", origin="vacuous.smt2", config=CONFIG)
    audit = _only(report, "vacuous")
    assert audit.verification is not None
    assert audit.verification.status is VerificationStatus.NOT_APPLICABLE
    assert audit.mutation is None
    assert report.passed is False
    assert report.failure_reasons == [
        f"VACUOUS_PRECONDITION in `vacuous`: {f.message}"
        for f in audit.findings
        if f.severity is Severity.CRITICAL
    ]


def test_fn_name_filters_every_file(project: Path) -> None:
    report = audit_paths([project], config=CONFIG, fn_name="inc")
    # Every file is read to look for `inc`, and every file read is listed.
    assert report.files == [
        str(project / "nested" / "clamp.smt2"),
        str(project / "nested" / "helpers.py"),
        str(project / "withdraw.py"),
    ]
    assert [fn.function for fn in report.functions] == ["inc"]
    assert report.errors == []
    assert report.passed is True


def test_fn_name_keeps_only_errors_of_that_function(tmp_path: Path) -> None:
    path = _write(tmp_path / "mod.py", BROKEN_AND_GOOD)
    good = audit_paths([path], config=CONFIG, fn_name="inc")
    assert good.errors == []
    assert [fn.function for fn in good.functions] == ["inc"]
    bad = audit_paths([path], config=CONFIG, fn_name="broken")
    assert bad.functions == []
    assert [e.function for e in bad.errors] == ["broken"]


def test_fn_name_missing_everywhere_is_an_error(project: Path) -> None:
    report = audit_paths([project], config=CONFIG, fn_name="missing")
    assert report.functions == []
    # The three files were read; `missing` is in none of them.
    assert len(report.files) == 3
    [error] = report.errors
    assert error.kind is FindingKind.UNSUPPORTED_SPEC
    assert error.function == "missing"
    assert "no spec'd function `missing`" in error.message
    assert report.passed is False
    source_report = audit_source(WITHDRAW, config=CONFIG, fn_name="missing")
    assert ["no spec'd function `missing`" in e.message for e in source_report.errors] == [True]


def test_audit_source_reads_smtlib() -> None:
    report = audit_source(CLAMP_SMT, language="smtlib", config=CONFIG)
    assert [fn.function for fn in report.functions] == ["clamp"]
    assert report.passed is True


def test_audit_source_rejects_an_unknown_language() -> None:
    with pytest.raises(CustodesError, match="unknown spec language"):
        audit_source(WITHDRAW, language="dafny", config=CONFIG)  # type: ignore[arg-type]


def test_one_executor_is_built_per_call_and_used_for_dynamic_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api, "SubprocessExecutor", CountingExecutor)
    CountingExecutor.created = 0
    report = audit_source(LOOPING + "\n\n" + HELPERS.split("\n", 2)[2], config=CONFIG)
    assert CountingExecutor.created == 1
    assert [fn.function for fn in report.functions] == ["triangle", "inc"]
    triangle = _only(report, "triangle")
    assert triangle.verification is not None
    assert triangle.verification.status is VerificationStatus.VERIFIED_BOUNDED
    assert triangle.verification.mode is AnalysisMode.DYNAMIC
    assert triangle.mutation is not None
    assert triangle.mutation.mode is AnalysisMode.DYNAMIC
    assert triangle.mutation.killed > 0


def test_audit_unit_uses_the_given_executor(tmp_path: Path) -> None:
    from custodes.adapters.python_adapter import load_python_source

    [unit] = load_python_source(LOOPING, origin=str(tmp_path / "loop.py"))
    executor = CountingExecutor(CONFIG)
    audit = audit_unit(unit, CONFIG, executor)
    assert audit.verification is not None
    assert audit.verification.status is VerificationStatus.VERIFIED_BOUNDED
    assert executor.batches  # the sandbox ran the implementation and its mutants
    assert {job.function_name for batch in executor.batches for job in batch} == {"triangle"}


def test_an_unencodable_spec_is_a_critical_finding_not_a_crash() -> None:
    # The SMT-LIB adapter rejects a clause over an undeclared symbol when loading; a spec
    # built by hand can still carry one, and the encoder then raises SpecParseError.
    spec = _withdraw_spec(["balance >= 0"], ["result >= 0"])
    bad = Clause(kind=ClauseKind.REQUIRES, source="(> missing 0)", language=ClauseLanguage.SMTLIB)
    unit = FunctionUnit(spec=spec.model_copy(update={"preconditions": [bad]}))
    report = AuditReport(
        version="test", functions=[audit_unit(unit, CONFIG, SubprocessExecutor(CONFIG))]
    )
    [audit] = report.functions
    assert (audit.vacuity, audit.verification, audit.mutation) == (None, None, None)
    [finding] = audit.findings
    assert finding.kind is FindingKind.UNSUPPORTED_SPEC
    assert finding.severity is Severity.CRITICAL
    assert finding.message.startswith("Engine 1 (vacuity) cannot analyse the spec: ")
    assert report.passed is False


def test_audit_json_is_deterministic(project: Path, project_report: AuditReport) -> None:
    again = audit_paths([project], config=CONFIG)
    first = _strip_elapsed(json.loads(project_report.model_dump_json()))
    second = _strip_elapsed(json.loads(again.model_dump_json()))
    assert first == second


# ---------------------------------------------------------------------------
# diff
# ---------------------------------------------------------------------------


def test_diff_of_equivalent_specs() -> None:
    report = diff_sources(WITHDRAW, WITHDRAW_EQUIVALENT, config=CONFIG)
    assert report.status is EquivalenceStatus.EQUIVALENT
    assert report.precondition_disagreement is None
    assert report.postcondition_disagreement is None


def test_diff_of_inequivalent_specs_has_a_genuine_witness() -> None:
    report = diff_sources(WITHDRAW, WEAK_WITHDRAW, fn_name="withdraw", config=CONFIG)
    assert report.status is EquivalenceStatus.INEQUIVALENT
    disagreement = report.postcondition_disagreement
    assert disagreement is not None
    strong = _withdraw_spec(
        ["balance >= 0", "amount > 0"],
        [
            "result >= 0",
            "implies(amount <= balance, result == balance - amount)",
            "implies(amount > balance, result == balance)",
        ],
    )
    weak = _withdraw_spec(["balance >= 0", "amount > 0"], ["result >= 0"])
    env = _env(disagreement.inputs, result=disagreement.candidate_output)
    assert all_hold(strong.preconditions, _env(disagreement.inputs))
    assert all_hold(weak.preconditions, _env(disagreement.inputs))
    assert disagreement.spec_a_verdict is Verdict.FORBIDS
    assert disagreement.spec_b_verdict is Verdict.ALLOWS
    assert not all_hold(strong.postconditions, env)
    assert all_hold(weak.postconditions, env)


def test_diff_needs_a_function_name_when_a_source_is_ambiguous() -> None:
    two = WITHDRAW + "\n\n" + HELPERS.split("\n", 2)[2]
    with pytest.raises(CustodesError, match="exactly one spec'd function") as info:
        diff_sources(two, WITHDRAW, config=CONFIG)
    assert "`withdraw`" in str(info.value)
    assert "`inc`" in str(info.value)
    assert diff_sources(two, WITHDRAW, fn_name="withdraw", config=CONFIG).status is (
        EquivalenceStatus.EQUIVALENT
    )


def test_diff_reports_a_missing_function_and_a_load_error() -> None:
    with pytest.raises(SpecParseError, match="no spec'd function `nope`"):
        diff_sources(WITHDRAW, WITHDRAW, fn_name="nope", config=CONFIG)
    with pytest.raises(SpecParseError, match="invalid requires clause"):
        diff_sources(BROKEN_AND_GOOD, WITHDRAW, config=CONFIG)
    with pytest.raises(CustodesError, match="found none"):
        diff_sources("x = 1\n", WITHDRAW, config=CONFIG)


def test_diff_of_incompatible_signatures_raises() -> None:
    with pytest.raises(SignatureMismatchError):
        diff_sources(WITHDRAW, HELPERS, config=CONFIG)


def test_diff_across_languages_and_files(tmp_path: Path) -> None:
    python_file = _write(tmp_path / "withdraw.py", WITHDRAW)
    smt_file = _write(tmp_path / "withdraw.smt2", WITHDRAW_SMT)
    assert diff_paths(python_file, smt_file, config=CONFIG).status is EquivalenceStatus.EQUIVALENT
    report = diff_sources(
        WITHDRAW_SMT, WEAK_WITHDRAW, language_a="smtlib", origin_a="w.smt2", config=CONFIG
    )
    assert report.status is EquivalenceStatus.INEQUIVALENT


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------


def test_verify_source_proves_and_refutes() -> None:
    [proven] = verify_source(WITHDRAW, config=CONFIG)
    assert proven.status is VerificationStatus.VERIFIED_PROVEN
    buggy = WITHDRAW.replace("return balance - amount", "return balance - amount - 1")
    [violated] = verify_source(buggy, fn_name="withdraw", config=CONFIG)
    assert violated.status is VerificationStatus.VIOLATED
    assert violated.counterexample is not None
    inputs = violated.counterexample.inputs
    assert inputs["amount"] <= inputs["balance"]  # type: ignore[operator]


def test_verify_source_filters_and_reports_load_errors() -> None:
    two = LOOPING + "\n\n" + HELPERS.split("\n", 2)[2]
    reports = verify_source(two, fn_name="inc", config=CONFIG)
    assert [r.function for r in reports] == ["inc"]
    with pytest.raises(SpecParseError, match="no module-level function `nope`"):
        verify_source(WITHDRAW, fn_name="nope", config=CONFIG)
    with pytest.raises(SpecParseError, match="invalid requires clause"):
        verify_source(BROKEN_AND_GOOD, config=CONFIG)
    assert verify_source("x = 1\n", config=CONFIG) == []


# ---------------------------------------------------------------------------
# score
# ---------------------------------------------------------------------------


def test_the_gold_spec_scores_one() -> None:
    reward = score_sources(WITHDRAW, WITHDRAW, "withdraw", config=CONFIG)
    assert reward.validity_gate_passed is True
    assert reward.total_reward == 1.0


def test_a_weak_candidate_scores_below_the_trap_threshold() -> None:
    reward = score_sources(WEAK_WITHDRAW, WITHDRAW, "withdraw", config=CONFIG)
    assert reward.validity_gate_passed is True
    assert reward.total_reward < 0.85
    assert reward.pre_equivalent is True
    assert reward.post_relation == "gold_implies_candidate"


def test_a_stub_gold_falls_back_to_the_candidates_implementation() -> None:
    reward = score_sources(WITHDRAW, WITHDRAW_STUB, "withdraw", config=CONFIG)
    assert reward.impl_consistency == 1.0
    assert reward.total_reward == 1.0
    with pytest.raises(CustodesError, match="both stubs"):
        score_sources(WITHDRAW_STUB, WITHDRAW_STUB, "withdraw", config=CONFIG)


def test_an_unparsable_candidate_scores_zero() -> None:
    broken = WITHDRAW.replace('@requires("amount > 0")', '@requires("amount >")')
    reward = score_sources(broken, WITHDRAW, "withdraw", config=CONFIG)
    assert reward.total_reward == 0.0
    assert reward.gate_failure == "SPEC_PARSE_ERROR"
    missing = score_sources(HELPERS, WITHDRAW, "withdraw", config=CONFIG)
    assert missing.gate_failure == "SPEC_PARSE_ERROR"


def test_a_vacuous_candidate_scores_zero_at_the_gate() -> None:
    vacuous = WITHDRAW.replace('@requires("amount > 0")', '@requires("amount > balance + amount")')
    reward = score_sources(vacuous, WITHDRAW, "withdraw", config=CONFIG)
    assert reward.total_reward == 0.0
    assert reward.gate_failure == "VACUOUS_PRECONDITION"


def test_a_candidate_with_another_signature_and_a_stub_gold_is_rejected() -> None:
    renamed = WITHDRAW.replace("balance", "funds")
    reward = score_sources(renamed, WITHDRAW_STUB, "withdraw", config=CONFIG)
    assert reward.total_reward == 0.0
    assert reward.gate_failure == "SIGNATURE_MISMATCH"


def test_score_needs_a_loadable_gold() -> None:
    with pytest.raises(SpecParseError):
        score_sources(WITHDRAW, HELPERS, "withdraw", config=CONFIG)


# ---------------------------------------------------------------------------
# disambiguate
# ---------------------------------------------------------------------------


@dataclass
class FakeGenerator:
    """Test double for the LLM provider (``SpecGenerator`` protocol): fixed candidates."""

    candidates: list[tuple[list[str], list[str]]]
    model: str = "fake-model"
    calls: list[tuple[str, str, int]] = field(default_factory=list)

    def generate(self, requirement: str, signature: str, n: int) -> list[GeneratedSpec]:
        self.calls.append((requirement, signature, n))
        return [
            GeneratedSpec(requires=requires, ensures=ensures, raw=f"candidate {i}")
            for i, (requires, ensures) in enumerate(self.candidates[:n])
        ]


EXACT_PRE = ["balance >= 0", "amount > 0"]
EXACT_POST = [
    "implies(amount <= balance, result == balance - amount)",
    "implies(amount > balance, result == balance)",
]
CANDIDATES: list[tuple[list[str], list[str]]] = [
    (["balance >="], ["result >= 0"]),  # 0: does not parse
    (EXACT_PRE, EXACT_POST),  # 1: the intended spec
    (["amount > 0", "amount < 0"], ["result == balance"]),  # 2: vacuous
    (
        ["amount > 0 and balance >= 0"],
        ["result == (balance - amount if amount <= balance else balance)"],
    ),  # 3: equivalent to 1
    (EXACT_PRE, ["result == balance - amount"]),  # 4: allows overdrafts
]
REQUIREMENT = "Withdraw amount from balance; refuse (return the balance) when it would overdraw."


@pytest.fixture(scope="module")
def disambiguation() -> tuple[DisambiguationReport, FakeGenerator]:
    generator = FakeGenerator(CANDIDATES)
    report = disambiguate(
        REQUIREMENT, WITHDRAW_SIGNATURE, generator=generator, samples=5, config=CONFIG
    )
    return report, generator


def test_disambiguate_asks_the_generator_once(
    disambiguation: tuple[DisambiguationReport, FakeGenerator],
) -> None:
    report, generator = disambiguation
    assert generator.calls == [(REQUIREMENT, WITHDRAW_SIGNATURE, 5)]
    assert report.requirement == REQUIREMENT
    assert report.signature == WITHDRAW_SIGNATURE
    assert report.model == "fake-model"


def test_disambiguate_filters_invalid_candidates(
    disambiguation: tuple[DisambiguationReport, FakeGenerator],
) -> None:
    report, _ = disambiguation
    assert [c.index for c in report.candidates] == [0, 1, 2, 3, 4]
    assert [c.valid for c in report.candidates] == [False, True, False, True, True]
    reasons = [c.rejection_reason for c in report.candidates]
    assert reasons[0] is not None
    assert reasons[0].startswith("SPEC_PARSE_ERROR: ")
    assert reasons[1:] == [None, "VACUOUS_PRECONDITION", None, None]
    assert [(c.requires, c.ensures) for c in report.candidates] == CANDIDATES


def test_disambiguate_clusters_valid_candidates_by_candidate_index(
    disambiguation: tuple[DisambiguationReport, FakeGenerator],
) -> None:
    report, _ = disambiguation
    clustering = report.clustering
    assert clustering is not None
    assert clustering.clusters == [[1, 3], [4]]
    assert clustering.agreement_rate == pytest.approx(2 / 3)
    assert clustering.unknown_pairs == []


def test_disambiguate_asks_a_genuine_question(
    disambiguation: tuple[DisambiguationReport, FakeGenerator],
) -> None:
    report, _ = disambiguation
    assert report.clustering is not None
    [question] = report.clustering.questions
    assert question.kind == "postcondition_conflict"
    assert (question.cluster_a, question.cluster_b) == (0, 1)
    assert question.prompt.startswith("When ")
    assert "should result=" in question.prompt
    intended = _withdraw_spec(EXACT_PRE, EXACT_POST)
    overdraft = _withdraw_spec(EXACT_PRE, ["result == balance - amount"])
    inputs = question.inputs
    env = _env(inputs, result=question.candidate_output)
    assert all_hold(intended.preconditions, _env(inputs))
    assert all_hold(overdraft.preconditions, _env(inputs))
    verdicts = {True: Verdict.ALLOWS, False: Verdict.FORBIDS}
    assert question.spec_a_verdict is verdicts[all_hold(intended.postconditions, env)]
    assert question.spec_b_verdict is verdicts[all_hold(overdraft.postconditions, env)]
    assert question.spec_a_verdict is not question.spec_b_verdict


def test_disambiguate_without_valid_candidates_has_no_clustering() -> None:
    generator = FakeGenerator([CANDIDATES[0], CANDIDATES[2], ([], [])])
    report = disambiguate(
        REQUIREMENT, WITHDRAW_SIGNATURE, generator=generator, samples=3, config=CONFIG
    )
    assert report.clustering is None
    assert [c.valid for c in report.candidates] == [False, False, False]
    assert report.candidates[2].rejection_reason == "TAUTOLOGICAL_POSTCONDITION"


def test_disambiguate_rejects_samples_the_generator_could_not_use() -> None:
    class Refusing(FakeGenerator):
        def generate(self, requirement: str, signature: str, n: int) -> list[GeneratedSpec]:
            usable = super().generate(requirement, signature, n)
            failed = GeneratedSpec(requires=[], ensures=[], raw="I cannot", error="refused")
            return [failed, *usable]

    generator = Refusing([CANDIDATES[1]])
    report = disambiguate(
        REQUIREMENT, WITHDRAW_SIGNATURE, generator=generator, samples=1, config=CONFIG
    )
    assert [(c.valid, c.rejection_reason) for c in report.candidates] == [
        (False, "GENERATION_ERROR: refused"),
        (True, None),
    ]
    assert report.clustering is not None
    assert report.clustering.clusters == [[1]]


def test_disambiguate_with_one_valid_candidate_has_one_cluster() -> None:
    generator = FakeGenerator([CANDIDATES[2], CANDIDATES[1]])
    report = disambiguate(
        REQUIREMENT, WITHDRAW_SIGNATURE, generator=generator, samples=2, config=CONFIG
    )
    assert report.clustering is not None
    assert report.clustering.clusters == [[1]]
    assert report.clustering.agreement_rate == 1.0
    assert report.clustering.questions == []


def test_disambiguate_rejects_bad_arguments() -> None:
    generator = FakeGenerator(CANDIDATES)
    with pytest.raises(CustodesError, match="samples"):
        disambiguate(REQUIREMENT, WITHDRAW_SIGNATURE, generator=generator, samples=0)
    with pytest.raises(CustodesError):
        disambiguate(REQUIREMENT, "def withdraw(balance", generator=generator, samples=1)
    assert generator.calls == []


def test_disambiguation_models_are_frozen_and_strict() -> None:
    candidate = CandidateSpec(index=0, requires=["x > 0"], ensures=[], valid=True)
    with pytest.raises(ValueError, match="frozen"):
        candidate.valid = False  # type: ignore[misc]
    with pytest.raises(ValueError, match="extra"):
        CandidateSpec(index=0, valid=True, surplus=1)  # type: ignore[call-arg]
    report = DisambiguationReport(requirement="r", signature="s", model="m")
    assert report.candidates == []
    assert report.clustering is None
    assert DisambiguationReport.model_validate_json(report.model_dump_json()) == report


# ---------------------------------------------------------------------------
# Regressions from the Phase 5 adversarial review
# ---------------------------------------------------------------------------

HUGE_RETURN = """\
import math

from custodes import ensures, requires


@requires("x >= 0")
@requires("x <= 100")
@ensures("{post}")
def blow(x: int) -> int:
    return {body} + x
"""
"""Returns ``10**5000 + x``: more decimal digits than Python converts to text (4300)."""

HUGE = 10**5000
HUGE_TEXT = "<int with 5001 decimal digits>"


@pytest.fixture(scope="module")
def huge_reports() -> tuple[AuditReport, AuditReport]:
    """A violated contract (dynamic Engine 4) and a kept one (Engine 2 runs the mutants)."""
    violated = audit_source(
        HUGE_RETURN.format(post="result < 0", body="math.prod([10] * 5000)"),
        origin="huge_violated.py",
        config=CONFIG,
    )
    kept = audit_source(
        HUGE_RETURN.format(post="result >= x", body="10**5000"),
        origin="huge_kept.py",
        config=CONFIG,
    )
    return violated, kept


def test_a_return_value_too_long_to_print_is_reported_in_bounded_form(
    huge_reports: tuple[AuditReport, AuditReport],
) -> None:
    """Python refuses ``repr`` of an int with more than 4300 digits; the engines must still
    report the violation (review finding: a ValueError crashed the whole audit)."""
    violated, kept = huge_reports
    blow = _only(violated, "blow")
    assert blow.verification is not None
    assert blow.verification.status is VerificationStatus.VIOLATED
    [violation] = [f for f in blow.findings if f.kind is FindingKind.IMPL_VIOLATION]
    assert HUGE_TEXT in violation.message
    assert violation.witness is not None
    x = violation.witness.inputs["x"]
    assert isinstance(x, int)
    assert violation.witness.outputs["result"] == HUGE + x  # the exact value is kept
    assert not violated.passed
    # Engine 2 compares the huge outputs of the original and its mutants and describes them.
    kept_blow = _only(kept, "blow")
    assert kept_blow.verification is not None
    assert kept_blow.verification.verified
    assert kept_blow.mutation is not None
    assert kept_blow.mutation.evaluated > 0
    # The reports serialise: pydantic writes the exact integer (all 5001 digits).
    assert '"result":1' + "0" * 4996 in violated.model_dump_json()
    kept.model_dump_json()


def test_verify_source_reports_a_return_value_too_long_to_print() -> None:
    [report] = verify_source(
        HUGE_RETURN.format(post="result < 0", body="math.prod([10] * 5000)"), config=CONFIG
    )
    assert report.status is VerificationStatus.VIOLATED
    assert report.counterexample is not None
    assert any(HUGE_TEXT in f.message for f in report.findings)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (HUGE, HUGE_TEXT),
        (-HUGE, "-" + HUGE_TEXT),
        ([1, HUGE, "a"], f"[1, {HUGE_TEXT}, 'a']"),
        ({"k": (HUGE,)}, f"{{'k': ({HUGE_TEXT},)}}"),
        (10**4299, repr(10**4299)),
        ([1, "a", None, 2.5], "[1, 'a', None, 2.5]"),
    ],
    ids=["huge", "negative", "in-list", "in-dict-tuple", "longest-printable", "plain"],
)
def test_value_repr_bounds_only_integers_too_long_to_print(value: object, expected: str) -> None:
    assert value_repr(value) == expected


def _write_valid_smt(directory: Path) -> Path:
    return _write(directory / "clamp.smt2", CLAMP_SMT)


def test_a_symlink_loop_in_a_directory_is_a_load_error_not_a_crash(tmp_path: Path) -> None:
    """``Path.resolve`` raises ``RuntimeError`` on a symlink loop (Python 3.11); the other
    files are still audited and the loop is reported."""
    _write_valid_smt(tmp_path)
    (tmp_path / "loop.py").symlink_to("loop.py")
    report = audit_paths([tmp_path], config=CONFIG)
    assert [fn.function for fn in report.functions] == ["clamp"]
    [error] = report.errors
    assert error.severity is Severity.CRITICAL
    assert "loop.py" in error.message
    assert error.location is not None
    assert error.location.path == str(tmp_path / "loop.py")
    assert not report.passed


def _finishes(action: Callable[[], object], fifo: Path, timeout_s: float = 240.0) -> object:
    """Run ``action`` in a thread; fail (after releasing the FIFO) if it blocks on ``fifo``."""
    outcome: list[object] = []

    def run() -> None:
        try:
            outcome.append(action())
        except BaseException as exc:  # handed to the test thread
            outcome.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout_s)
    if worker.is_alive():
        descriptor = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)  # a reader is waiting: EOF it
        os.close(descriptor)
        worker.join(timeout_s)
        pytest.fail(f"reading the FIFO {fifo} blocked")
    [result] = outcome
    return result


def test_a_fifo_is_never_read_and_is_a_load_error(tmp_path: Path) -> None:
    """A FIFO (or other non-regular file) with a spec suffix must not block an audit."""
    _write_valid_smt(tmp_path)
    fifo = tmp_path / "pipe.py"
    os.mkfifo(fifo)
    report = _finishes(lambda: audit_paths([tmp_path], config=CONFIG), fifo)
    assert isinstance(report, AuditReport)
    assert [fn.function for fn in report.functions] == ["clamp"]
    [error] = report.errors
    assert "pipe.py" in error.message
    assert "not a regular file" in error.message
    explicit = _finishes(lambda: audit_paths([fifo], config=CONFIG), fifo)
    assert isinstance(explicit, AuditReport)
    assert [e.message for e in explicit.errors] == [error.message]
    raised = _finishes(lambda: load_path(fifo), fifo)
    assert isinstance(raised, AdapterError)
    assert "not a regular file" in str(raised)
    raised = _finishes(lambda: diff_paths(tmp_path / "clamp.smt2", fifo), fifo)
    assert isinstance(raised, AdapterError)


def test_disambiguate_merges_repeated_clauses_of_a_runaway_sample() -> None:
    """A degenerate sample repeating one clause hundreds of times is checked as the distinct
    clauses (a conjunction of copies means the same), not clause by clause."""
    runaway = (EXACT_PRE, [*EXACT_POST, *["result >= 0"] * 300])
    generator = FakeGenerator([runaway, (EXACT_PRE, EXACT_POST)])
    started = time.process_time()
    report = disambiguate(
        REQUIREMENT, WITHDRAW_SIGNATURE, generator=generator, samples=2, config=CONFIG
    )
    assert time.process_time() - started < 30
    first, second = report.candidates
    assert (first.valid, second.valid) == (True, True)
    assert first.ensures == runaway[1]  # recorded as generated
    assert report.clustering is not None
    assert report.clustering.clusters == [[0, 1]]


def test_disambiguate_rejects_oversized_samples_before_analysing_them() -> None:
    many = (EXACT_PRE, [f"result != balance + {i}" for i in range(MAX_CANDIDATE_CLAUSES)])
    long = (EXACT_PRE, ["result == balance or " + " or ".join(["amount > 0"] * 1000)])
    assert sum(map(len, long[1])) > MAX_CANDIDATE_CHARS
    generator = FakeGenerator([many, long, (EXACT_PRE, EXACT_POST)])
    started = time.process_time()
    report = disambiguate(
        REQUIREMENT, WITHDRAW_SIGNATURE, generator=generator, samples=3, config=CONFIG
    )
    assert time.process_time() - started < 30
    reasons = [c.rejection_reason for c in report.candidates]
    assert reasons[0] is not None
    assert reasons[0].startswith("UNSUPPORTED_SPEC: ")
    assert f"{MAX_CANDIDATE_CLAUSES + 2} distinct clauses" in reasons[0]
    assert reasons[1] is not None
    assert reasons[1].startswith("UNSUPPORTED_SPEC: ")
    assert f"at most {MAX_CANDIDATE_CHARS}" in reasons[1]
    assert reasons[2] is None
    assert report.clustering is not None
    assert report.clustering.clusters == [[2]]


# ---------------------------------------------------------------------------
# Offline operation and documentation
# ---------------------------------------------------------------------------


def test_core_commands_work_without_the_llm_packages() -> None:
    """Block ``anthropic``/``openai`` imports in a fresh interpreter; the core API still works."""
    script = textwrap.dedent(
        """
        import importlib.abc
        import sys

        class Block(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path=None, target=None):
                if name.split(".")[0] in ("anthropic", "openai"):
                    raise ImportError(f"{name} is blocked")
                return None

        sys.meta_path.insert(0, Block())
        from custodes import api

        report = api.audit_source(sys.argv[1], language="smtlib")
        diff = api.diff_sources(sys.argv[1], sys.argv[1], language_a="smtlib", language_b="smtlib")
        loaded = sorted(m for m in sys.modules if m.split(".")[0] in ("anthropic", "openai"))
        print(report.passed, diff.status.value, loaded, "custodes.llm.generator" in sys.modules)
        """
    )
    env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
    completed = subprocess.run(
        [sys.executable, "-c", script, CLAMP_SMT],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=600,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.split() == ["True", "equivalent", "[]", "False"]


def test_module_doctests() -> None:
    failures, tried = doctest.testmod(api, optionflags=doctest.ELLIPSIS)
    assert tried > 0
    assert failures == 0
