"""Tests for the SARIF 2.1.0 exporter, :func:`custodes.reporting.sarif.to_sarif`.

SPECS.md §8.3, ARCHITECTURE.md §4.8.  Every log is validated against the
official OASIS SARIF 2.1.0 schema vendored in ``tests/fixtures/sarif`` (draft-04,
:class:`jsonschema.Draft4Validator`); ``uri`` formats, which ``jsonschema`` cannot
check without optional packages, are checked by :func:`check_uris`.

The findings come from the real engines (Engines 1-4 with real Z3 and the real
sandbox, nothing mocked) run on small inline modules written to a temporary
project and loaded through the adapters.  Reports are assembled here the way
``api.audit_unit`` composes the engines (vacuity -> verifier -> mutation), so the
tests do not depend on ``api.py``.  The few findings the engines cannot produce
deterministically (``SOLVER_UNKNOWN``, ``UNSUPPORTED_SPEC``) and edge cases
(missing locations, ``nan``, unicode, lone surrogates) are built as models
directly: the exporter only formats findings, so those tests check formatting,
not verdicts.  The specs are quantifier-free, so no verdict here depends on
earlier Z3 queries in the process (ADR 0010).
"""

from __future__ import annotations

import doctest
import email.message
import hashlib
import json
import math
import re
import shutil
import subprocess
import sys
import textwrap
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any, cast
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

import jsonschema
import pytest

import custodes
from custodes.adapters.python_adapter import PythonAdapter, load_python_source
from custodes.adapters.smtlib_adapter import SmtLibAdapter, load_smtlib_source
from custodes.config import AuditConfig
from custodes.engines.equivalence import check_equivalence
from custodes.engines.mutation import audit_mutations
from custodes.engines.vacuity import audit_vacuity
from custodes.engines.verifier import verify_implementation
from custodes.errors import SpecParseError
from custodes.ir.schema import FunctionUnit
from custodes.reporting import sarif as sarif_module
from custodes.reporting.models import (
    TEST_AUDIT_KINDS,
    AuditReport,
    Finding,
    FindingKind,
    FunctionAudit,
    Severity,
    SolverStatus,
    SourceLocation,
    VerificationStatus,
    Witness,
)
from custodes.reporting.sarif import (
    FINGERPRINT_KEY,
    LEVELS,
    LOAD_ERROR_RULE_ID,
    RULE_TAGS,
    SARIF_SCHEMA_URI,
    SRCROOT_BASE_ID,
    TEST_RULE_TAGS,
    _file_uri,
    home_page,
    information_uri,
    to_sarif,
)
from custodes.runtime import SubprocessExecutor

CONFIG = AuditConfig(timeout_ms=10_000, dynamic_samples=20)
"""Generous solver timeout so symbolic verdicts do not depend on machine speed."""

FIXTURES = Path(__file__).parent / "fixtures"
SCHEMA_PATH = FIXTURES / "sarif" / "sarif-schema-2.1.0.json"

# ---------------------------------------------------------------------------
# The audited project
# ---------------------------------------------------------------------------

WITHDRAW_SOURCE = """\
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
"""The SPECS.md §4 example, verbatim: a tight, correct spec."""

FLAWED_SOURCE = """\
from custodes import ensures, requires

@requires("balance >= 0")
@requires("amount > 0")
@ensures("result >= 0")
def weak_withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance

@requires("x > 0")
@requires("x < 0")
@ensures("result == x")
def vacuous(x: int) -> int:
    return x

@requires("x >= 0")
@ensures("result >= 0 or result < 0")
def tautology(x: int) -> int:
    return x

@requires("x >= 0")
@ensures("result > x")
@ensures("result < x")
def unsatisfiable(x: int) -> int:
    return x

@requires("x > 0")
@requires("x >= 0")
@ensures("result == 2 * x")
def doubled(x: int) -> int:
    return x + x + (1 if x == 7 else 0)

@requires("10 // x > 0")
@ensures("result == x")
def partial(x: int) -> int:
    return x

@requires("x == 0.1 + 0.2")
@ensures("result >= x")
def replay(x: float) -> float:
    return x

@requires("len(s) <= 5")
@ensures("result == len(s) + 1")
def size(s: str) -> int:
    return len(s) + 1

@requires("0 <= n and n <= 5")
@ensures("result == n * (n + 1) // 2")
def triangle(n: int) -> int:
    total = 0
    for i in range(n + 1):
        total += i
    return total

@requires("länge >= 0")
@ensures("result >= länge")
def größe(länge: int) -> int:
    return länge + 1
"""
"""Weak, vacuous, tautological, unsatisfiable, violated, partial, float, str, loop, unicode."""

MISSING_IMPORT_SOURCE = """\
import custodes_test_sarif_no_such_module
from custodes import ensures, requires

@requires("0 <= n and n <= 4")
@ensures("result == n")
def count(n: int) -> int:
    total = 0
    for _ in range(n):
        total += 1
    return total
"""
"""The sandbox cannot load this module: the loop forces dynamic mode, so it is unverified."""

DIFF_A_SOURCE = """\
from custodes import ensures, requires

@requires("x >= 0")
@ensures("result == x + 1")
def f(x: int) -> int:
    return x + 1
"""
DIFF_B_SOURCE = """\
from custodes import ensures, requires

@requires("x > 0")
@ensures("result >= x")
def f(x: int) -> int:
    return x + 1
"""

SMTLIB_SOURCE = """\
(set-info :custodes-function "clamp")
(declare-const x Int)
(declare-const result Int)
(assert (! (> x 5) :named pre_big))
(assert (! (< x 3) :named pre_small))
(assert (! (= result x) :named post_id))

(set-info :custodes-function "loose")
(declare-const y Int)
(declare-const result Int)
(assert (! (>= y 0) :named pre_y))
(assert (! (>= result y) :named post_ge))
"""
"""``clamp`` has contradictory preconditions (lines 4-5); ``loose`` allows many results."""

SYNTAX_ERROR_SOURCE = "def f(:\n    pass\n"
BAD_CONTRACT_SOURCE = """\
from custodes import requires

@requires("x >")
def f(x: int) -> int:
    return x
"""

FLAWED_FILE = "specs/flawed specs ü.py"
"""A space and a non-ASCII character: URIs must percent-encode both."""

PROJECT_FILES = {
    "specs/withdraw.py": WITHDRAW_SOURCE,
    FLAWED_FILE: FLAWED_SOURCE,
    "specs/missing_import.py": MISSING_IMPORT_SOURCE,
    "specs/diff_a.py": DIFF_A_SOURCE,
    "specs/diff_b.py": DIFF_B_SOURCE,
    "specs/clamp.smt2": SMTLIB_SOURCE,
    "specs/broken.py": SYNTAX_ERROR_SOURCE,
    "specs/bad_contract.py": BAD_CONTRACT_SOURCE,
    "specs/partial_errors.smt2": (FIXTURES / "smt_partial_errors.smt2").read_text(),
}

ENGINE_KINDS = {
    FindingKind.VACUOUS_PRECONDITION,
    FindingKind.UNSATISFIABLE_SPEC,
    FindingKind.TAUTOLOGICAL_POSTCONDITION,
    FindingKind.REDUNDANT_CLAUSE,
    FindingKind.UNDERSPECIFIED_OUTPUT,
    FindingKind.PARTIAL_CLAUSE,
    FindingKind.WEAK_SPEC,
    FindingKind.PRECONDITION_DISAGREEMENT,
    FindingKind.POSTCONDITION_DISAGREEMENT,
    FindingKind.IMPL_VIOLATION,
    FindingKind.IMPL_UNVERIFIED,
    FindingKind.SYMBOLIC_FALLBACK,
    FindingKind.FLOAT_ABSTRACTION,
    FindingKind.STRING_ABSTRACTION,
    FindingKind.WITNESS_REPLAY_MISMATCH,
}
"""Kinds the engine-built findings report must contain (all but two, built synthetically)."""

EXPECTED_DEFAULT_LEVELS = {
    "VACUOUS_PRECONDITION": "error",
    "UNSATISFIABLE_SPEC": "error",
    "TAUTOLOGICAL_POSTCONDITION": "error",
    "REDUNDANT_CLAUSE": "warning",
    "UNDERSPECIFIED_OUTPUT": "warning",
    "PARTIAL_CLAUSE": "warning",
    "WEAK_SPEC": "warning",
    "PRECONDITION_DISAGREEMENT": "warning",
    "POSTCONDITION_DISAGREEMENT": "warning",
    "IMPL_VIOLATION": "error",
    "IMPL_UNVERIFIED": "warning",
    "PROOF_CONTRADICTED": "warning",
    "PROOF_UNCHECKED": "note",
    "SOLVER_UNKNOWN": "warning",
    "UNSUPPORTED_SPEC": "error",
    "SYMBOLIC_FALLBACK": "note",
    "FLOAT_ABSTRACTION": "note",
    "STRING_ABSTRACTION": "note",
    "WITNESS_REPLAY_MISMATCH": "warning",
}


@dataclass(frozen=True)
class Reports:
    """The audits of one copy of the project (paths are absolute, under ``root``)."""

    root: Path
    clean: AuditReport
    findings: AuditReport
    smtlib: AuditReport
    load_errors: AuditReport
    load_errors_from_messages: AuditReport


def write_project(root: Path) -> None:
    for name, text in PROJECT_FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def to_location(unit: FunctionUnit) -> SourceLocation | None:
    """The function's location with a 1-based column, as the engines report locations."""
    span = unit.spec.location
    if span is None:
        return None
    column = None if span.column is None else span.column + 1
    return SourceLocation(path=span.path, line=span.line, column=column, end_line=span.end_line)


def audit_unit(unit: FunctionUnit, executor: SubprocessExecutor) -> FunctionAudit:
    """The engines in ``api.audit_unit``'s order: vacuity, verifier, mutation."""
    vacuity = audit_vacuity(unit.spec, CONFIG)
    verification = mutation = None
    if unit.implementation is not None:
        verification = verify_implementation(unit, CONFIG, executor)
        if not any(f.severity is Severity.CRITICAL for f in vacuity.findings):
            mutation = audit_mutations(unit, CONFIG, executor)
    findings = [
        *vacuity.findings,
        *(verification.findings if verification is not None else []),
        *(mutation.findings if mutation is not None else []),
    ]
    return FunctionAudit(
        function=unit.spec.name,
        location=to_location(unit),
        preconditions=[c.source for c in unit.spec.preconditions],
        postconditions=[c.source for c in unit.spec.postconditions],
        uses_real_abstraction=unit.spec.uses_real_abstraction,
        vacuity=vacuity,
        verification=verification,
        mutation=mutation,
        findings=findings,
    )


def report_of(
    files: Sequence[Path], functions: Sequence[FunctionAudit], errors: Sequence[Finding] = ()
) -> AuditReport:
    return AuditReport(
        version=custodes.__version__,
        files=[str(path) for path in files],
        functions=list(functions),
        errors=list(errors),
        min_mks=CONFIG.min_mks,
    )


def python_units(path: Path) -> list[FunctionUnit]:
    return load_python_source(path.read_text(encoding="utf-8"), origin=str(path))


def load_error_finding(error: SpecParseError, *, with_location: bool) -> Finding:
    """A load error as a file-level finding (with a location, or only ``path:line:`` text)."""
    location = SourceLocation(path=error.path, line=error.line) if with_location else None
    return Finding(
        kind=FindingKind.UNSUPPORTED_SPEC,
        severity=Severity.CRITICAL,
        function="<file>",
        message=str(error),
        location=location,
    )


def build_reports(root: Path, executor: SubprocessExecutor) -> Reports:
    write_project(root)
    specs = root / "specs"
    withdraw = specs / "withdraw.py"
    flawed = root / FLAWED_FILE
    missing = specs / "missing_import.py"
    clean = report_of([withdraw], [audit_unit(u, executor) for u in python_units(withdraw)])

    functions = [audit_unit(u, executor) for u in [*python_units(flawed), *python_units(missing)]]
    (a,) = python_units(specs / "diff_a.py")
    (b,) = python_units(specs / "diff_b.py")
    diff = check_equivalence(a.spec, b.spec, CONFIG)
    functions.append(FunctionAudit(function="f", findings=diff.findings))
    findings = report_of([flawed, missing, specs / "diff_a.py", specs / "diff_b.py"], functions)

    smt_path = specs / "clamp.smt2"
    smt_units = load_smtlib_source(smt_path.read_text(encoding="utf-8"), origin=str(smt_path))
    smtlib = report_of([smt_path], [audit_unit(u, executor) for u in smt_units])

    error_files = [specs / "broken.py", specs / "bad_contract.py", specs / "partial_errors.smt2"]
    adapter_results = [
        PythonAdapter().load_path(error_files[0]),
        PythonAdapter().load_path(error_files[1]),
        SmtLibAdapter().load_path(error_files[2]),
    ]
    errors = [e for result in adapter_results for e in result.errors]
    assert len(errors) == 3, errors
    loaded = [audit_unit(u, executor) for result in adapter_results for u in result.units]
    load_errors = report_of(
        error_files, loaded, [load_error_finding(e, with_location=True) for e in errors]
    )
    from_messages = report_of(
        error_files, loaded, [load_error_finding(e, with_location=False) for e in errors]
    )
    return Reports(root, clean, findings, smtlib, load_errors, from_messages)


@pytest.fixture(scope="module")
def executor() -> SubprocessExecutor:
    """The real sandbox (the composition root of these tests)."""
    return SubprocessExecutor(CONFIG)


@pytest.fixture(scope="module")
def reports(tmp_path_factory: pytest.TempPathFactory, executor: SubprocessExecutor) -> Reports:
    return build_reports(tmp_path_factory.mktemp("project"), executor)


@pytest.fixture(scope="module")
def relocated(tmp_path_factory: pytest.TempPathFactory, executor: SubprocessExecutor) -> Reports:
    """A second checkout of the same project, audited again from scratch."""
    return build_reports(tmp_path_factory.mktemp("checkout"), executor)


@pytest.fixture(scope="module")
def validator() -> jsonschema.Draft4Validator:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.Draft4Validator.check_schema(schema)
    return jsonschema.Draft4Validator(
        schema, format_checker=jsonschema.Draft4Validator.FORMAT_CHECKER
    )


REPORT_NAMES = ["clean", "findings", "smtlib", "load_errors", "load_errors_from_messages"]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def export(report: AuditReport, *, base_path: Path | None = None) -> dict[str, Any]:
    """:func:`to_sarif`, typed for indexing in tests."""
    return cast(dict[str, Any], to_sarif(report, base_path=base_path))


_URI_CHARACTERS = re.compile(r"[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+")
_BAD_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")


def check_uri(value: Any, *, absolute: bool) -> None:
    """``value`` is an RFC 3986 URI (``absolute``) or relative reference."""
    assert isinstance(value, str)
    assert _URI_CHARACTERS.fullmatch(value), value
    assert not _BAD_PERCENT.search(value), value
    scheme = urlparse(value).scheme
    if absolute:
        assert scheme in ("https", "file"), value
    else:
        assert scheme == "", value
        assert not value.startswith("/"), value


def check_uris(log: dict[str, Any]) -> None:
    check_uri(log["$schema"], absolute=True)
    (run,) = log["runs"]
    if "informationUri" in run["tool"]["driver"]:  # optional: only a declared home page
        check_uri(run["tool"]["driver"]["informationUri"], absolute=True)
    for base in run.get("originalUriBaseIds", {}).values():
        check_uri(base["uri"], absolute=True)
        assert base["uri"].endswith("/")
    for artifact in artifact_locations(log):
        check_uri(artifact["uri"], absolute="uriBaseId" not in artifact)


def validate(log: dict[str, Any], validator: jsonschema.Draft4Validator) -> None:
    """Schema-valid, JSON-serialisable without nan/inf, URIs well formed, lines >= 1."""
    errors = sorted(validator.iter_errors(log), key=lambda e: list(e.absolute_path))
    assert not errors, "\n".join(f"{list(e.absolute_path)}: {e.message}" for e in errors[:10])
    text = json.dumps(log, allow_nan=False, ensure_ascii=False)
    assert json.loads(text) == log
    text.encode("utf-8")
    check_uris(log)
    for region in regions(log):
        assert region["startLine"] >= 1
        assert region.get("startColumn", 1) >= 1


def results(log: dict[str, Any]) -> list[dict[str, Any]]:
    (run,) = log["runs"]
    found: list[dict[str, Any]] = run["results"]
    return found


def rules(log: dict[str, Any]) -> list[dict[str, Any]]:
    (run,) = log["runs"]
    found: list[dict[str, Any]] = run["tool"]["driver"]["rules"]
    return found


def physical(result: dict[str, Any]) -> dict[str, Any] | None:
    locations = result.get("locations", [])
    if not locations:
        return None
    found: dict[str, Any] | None = locations[0].get("physicalLocation")
    return found


def artifact_locations(log: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for result in results(log):
        location = physical(result)
        if location is not None:
            yield location["artifactLocation"]


def regions(log: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for result in results(log):
        location = physical(result)
        if location is not None:
            yield location["region"]


def fingerprints(log: dict[str, Any]) -> list[str]:
    return [r["partialFingerprints"][FINGERPRINT_KEY] for r in results(log)]


def expected_rule_ids(report: AuditReport) -> list[str]:
    return [e.kind.value for e in report.errors] + [
        f.kind.value for fn in report.functions for f in fn.findings
    ]


def finding_pairs(report: AuditReport, log: dict[str, Any]) -> list[tuple[Finding, dict[str, Any]]]:
    found = results(log)
    assert len(found) == len(report.all_findings)
    return list(zip(report.all_findings, found, strict=True))


def source_line(root: Path, artifact: dict[str, Any], line: int) -> str:
    path = root / unquote(artifact["uri"])
    return path.read_text(encoding="utf-8").splitlines()[line - 1]


def finding(
    message: str = "something is off",
    *,
    kind: FindingKind = FindingKind.WEAK_SPEC,
    severity: Severity = Severity.WARNING,
    function: str = "f",
    clause: str | None = None,
    location: SourceLocation | None = None,
    witness: Witness | None = None,
    details: dict[str, Any] | None = None,
) -> Finding:
    return Finding(
        kind=kind,
        severity=severity,
        function=function,
        message=message,
        clause=clause,
        location=location,
        witness=witness,
        details=details or {},
    )


def single(
    *findings: Finding, files: Sequence[str] = (), fn_location: SourceLocation | None = None
) -> AuditReport:
    """A report with one function holding ``findings``."""
    function = FunctionAudit(function="f", location=fn_location, findings=list(findings))
    return AuditReport(version="test", files=list(files), functions=[function])


# ---------------------------------------------------------------------------
# Schema validity
# ---------------------------------------------------------------------------


def test_the_vendored_schema_rejects_invalid_logs(validator: jsonschema.Draft4Validator) -> None:
    log = export(single(finding(location=SourceLocation(path="a.py", line=3))))
    assert validator.is_valid(log)
    bad_level = json.loads(json.dumps(log))
    results(bad_level)[0]["level"] = "critical"
    assert not validator.is_valid(bad_level)
    bad_line = json.loads(json.dumps(log))
    physical(results(bad_line)[0])["region"]["startLine"] = 0  # type: ignore[index]
    assert not validator.is_valid(bad_line)
    bad_version = json.loads(json.dumps(log))
    bad_version["version"] = "2.0.0"
    assert not validator.is_valid(bad_version)


@pytest.mark.parametrize("name", REPORT_NAMES)
@pytest.mark.parametrize("with_base", [True, False], ids=["base_path", "no_base_path"])
def test_every_engine_report_exports_a_schema_valid_log(
    reports: Reports, validator: jsonschema.Draft4Validator, name: str, with_base: bool
) -> None:
    report: AuditReport = getattr(reports, name)
    log = export(report, base_path=reports.root if with_base else None)
    validate(log, validator)
    assert len(results(log)) == len(report.all_findings)


def test_an_empty_report_exports_a_valid_log_without_results(
    validator: jsonschema.Draft4Validator,
) -> None:
    log = export(AuditReport(version="test"))
    validate(log, validator)
    assert results(log) == []
    assert "originalUriBaseIds" not in log["runs"][0]


def test_the_engine_reports_exercise_most_finding_kinds(reports: Reports) -> None:
    kinds = {f.kind for f in reports.findings.all_findings}
    assert kinds >= ENGINE_KINDS, ENGINE_KINDS - kinds
    assert {f.kind for f in reports.smtlib.all_findings} >= {
        FindingKind.VACUOUS_PRECONDITION,
        FindingKind.UNDERSPECIFIED_OUTPUT,
    }
    witnessed = [f for f in reports.findings.all_findings if f.witness is not None]
    assert {f.kind for f in witnessed} >= {
        FindingKind.WEAK_SPEC,
        FindingKind.IMPL_VIOLATION,
        FindingKind.UNDERSPECIFIED_OUTPUT,
        FindingKind.PARTIAL_CLAUSE,
        FindingKind.PRECONDITION_DISAGREEMENT,
        FindingKind.POSTCONDITION_DISAGREEMENT,
    }


# ---------------------------------------------------------------------------
# Log header, tool and rules
# ---------------------------------------------------------------------------


def test_log_header_tool_driver_and_invocation(reports: Reports) -> None:
    log = export(reports.findings, base_path=reports.root)
    assert log["$schema"] == SARIF_SCHEMA_URI == "https://json.schemastore.org/sarif-2.1.0.json"
    assert log["version"] == "2.1.0"
    (run,) = log["runs"]
    driver = run["tool"]["driver"]
    assert driver["name"] == "Custodes"
    assert driver["version"] == driver["semanticVersion"] == custodes.__version__
    # The project's own home page when its metadata declares one; never a made-up URL.
    assert driver.get("informationUri") == information_uri()
    assert run["invocations"] == [{"executionSuccessful": True}]
    assert run["originalUriBaseIds"] == {SRCROOT_BASE_ID: {"uri": reports.root.as_uri() + "/"}}
    assert SRCROOT_BASE_ID == "%SRCROOT%"


def _metadata(*headers: tuple[str, str]) -> email.message.Message:
    message = email.message.Message()
    for name, value in headers:
        message[name] = value
    return message


def test_the_information_uri_is_the_home_page_the_package_metadata_declares() -> None:
    homepage = ("Project-URL", "Homepage, https://example.org/custodes")
    source = ("Project-URL", "Source, https://example.org/custodes.git")
    assert home_page(_metadata(source, homepage)) == "https://example.org/custodes"
    assert home_page(_metadata(("Home-page", "https://example.org/home"))) == (
        "https://example.org/home"
    )
    assert home_page(_metadata(source)) is None  # no home page: nothing is invented
    assert home_page(_metadata(("Project-URL", "Homepage, not a url"))) is None
    assert home_page(_metadata()) is None


def test_without_a_declared_home_page_the_driver_has_no_information_uri(
    reports: Reports,
) -> None:
    (run,) = export(reports.findings)["runs"]
    driver = run["tool"]["driver"]
    if information_uri() is None:  # an installed custodes without a declared home page
        assert "informationUri" not in driver
    else:
        assert driver["informationUri"] == information_uri()


def test_without_base_path_there_are_no_original_uri_base_ids(reports: Reports) -> None:
    (run,) = export(reports.findings)["runs"]
    assert "originalUriBaseIds" not in run


def test_rules_are_exactly_the_finding_kinds_in_enum_order() -> None:
    """ARCHITECTURE.md §4.8: one rule per FindingKind, id = kind value; no extra rule (G05)."""
    log = export(AuditReport(version="test"))
    ids = [rule["id"] for rule in rules(log)]
    assert ids == [kind.value for kind in FindingKind]
    assert LOAD_ERROR_RULE_ID == "UNSUPPORTED_SPEC"  # load errors are UNSUPPORTED_SPEC findings
    assert len(set(ids)) == len(ids)


def test_rule_names_descriptions_help_and_tags() -> None:
    by_id = {rule["id"]: rule for rule in rules(export(AuditReport(version="test")))}
    assert by_id["VACUOUS_PRECONDITION"]["name"] == "VacuousPrecondition"
    assert by_id["IMPL_VIOLATION"]["name"] == "ImplViolation"
    assert by_id["UNSUPPORTED_SPEC"]["name"] == "UnsupportedSpec"
    assert "could not be loaded" in by_id["UNSUPPORTED_SPEC"]["shortDescription"]["text"]
    for rule_id, rule in by_id.items():
        assert re.fullmatch(r"(?:[A-Z][a-z]+)+", rule["name"]), rule["name"]
        assert rule["name"].lower() == rule_id.replace("_", "").lower()
        for field in ("shortDescription", "fullDescription", "help"):
            assert rule[field]["text"].strip(), (rule_id, field)
        assert rule["shortDescription"]["text"] != rule["fullDescription"]["text"]
        # Rules of ``custodes audit-tests`` findings are about tests, the rest about specs.
        expected_tags = TEST_RULE_TAGS if FindingKind(rule_id) in TEST_AUDIT_KINDS else RULE_TAGS
        assert rule["properties"]["tags"] == list(expected_tags)
    assert list(RULE_TAGS) == ["custodes", "specification"]
    assert list(TEST_RULE_TAGS) == ["custodes", "testing"]
    texts = [rule["shortDescription"]["text"] for rule in by_id.values()]
    assert len(set(texts)) == len(texts)


def test_rule_default_levels_follow_the_kinds_typical_severity() -> None:
    by_id = {rule["id"]: rule for rule in rules(export(AuditReport(version="test")))}
    assert set(by_id) >= set(EXPECTED_DEFAULT_LEVELS)  # a kind added later gets a generic rule
    for rule_id, level in EXPECTED_DEFAULT_LEVELS.items():
        assert by_id[rule_id]["defaultConfiguration"] == {"level": level}, rule_id


def test_engine_findings_have_their_rules_default_level(reports: Reports) -> None:
    for name in REPORT_NAMES:
        report: AuditReport = getattr(reports, name)
        for f in report.all_findings:
            if f in report.errors:
                continue
            assert LEVELS[f.severity] == EXPECTED_DEFAULT_LEVELS[f.kind.value], (name, f.kind)


def test_a_kind_without_rule_text_still_gets_a_complete_rule(
    monkeypatch: pytest.MonkeyPatch, validator: jsonschema.Draft4Validator
) -> None:
    """A FindingKind added later needs no exporter change (ARCHITECTURE.md §6)."""
    monkeypatch.delitem(sarif_module._RULE_TEXTS, FindingKind.WEAK_SPEC.value)
    log = export(single(finding(location=SourceLocation(path="a.py", line=2))))
    validate(log, validator)
    rule = next(r for r in rules(log) if r["id"] == "WEAK_SPEC")
    assert rule["name"] == "WeakSpec"
    assert all(rule[field]["text"] for field in ("shortDescription", "fullDescription", "help"))
    assert rule["defaultConfiguration"] == {"level": "warning"}
    assert results(log)[0]["ruleId"] == "WEAK_SPEC"


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", REPORT_NAMES)
def test_one_result_per_finding_in_report_order_with_the_right_rule(
    reports: Reports, name: str
) -> None:
    report: AuditReport = getattr(reports, name)
    log = export(report, base_path=reports.root)
    assert [r["ruleId"] for r in results(log)] == expected_rule_ids(report)
    all_rules = rules(log)
    for f, result in finding_pairs(report, log):
        assert all_rules[result["ruleIndex"]]["id"] == result["ruleId"]
        assert result["level"] == LEVELS[f.severity]
        assert result["properties"]["custodes"]["kind"] == f.kind.value


@pytest.mark.parametrize(
    ("severity", "level"),
    [(Severity.CRITICAL, "error"), (Severity.WARNING, "warning"), (Severity.INFO, "note")],
)
def test_severity_maps_to_the_sarif_level(severity: Severity, level: str) -> None:
    assert LEVELS[severity] == level
    (result,) = results(export(single(finding(severity=severity))))
    assert result["level"] == level


def test_the_clean_withdraw_spec_has_no_error_results(
    reports: Reports, validator: jsonschema.Draft4Validator
) -> None:
    report = reports.clean
    assert report.passed, report.failure_reasons
    (withdraw,) = report.functions
    assert withdraw.verification is not None
    assert withdraw.verification.status is VerificationStatus.VERIFIED_PROVEN
    log = export(report, base_path=reports.root)
    validate(log, validator)
    assert all(r["level"] != "error" for r in results(log))
    assert log["runs"][0]["properties"]["custodes"]["passed"] is True


def test_run_properties_carry_the_ci_verdict(reports: Reports) -> None:
    report = reports.findings
    verdict = export(report)["runs"][0]["properties"]["custodes"]
    assert verdict["passed"] is False
    assert verdict["failure_reasons"] == report.failure_reasons
    assert verdict["min_mks"] == report.min_mks
    assert verdict["files"] == report.files


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


def test_the_message_appends_the_witness_inputs_and_outputs() -> None:
    witness = Witness(inputs={"balance": 1, "amount": 1}, outputs={"reference": 0, "mutant": 1})
    (result,) = results(export(single(finding("Weak.", witness=witness))))
    assert result["message"]["text"] == (
        "Weak.\nWitness: balance=1, amount=1 -> reference=0, mutant=1"
    )


@pytest.mark.parametrize(
    ("witness", "suffix"),
    [
        (Witness(inputs={"x": 0}), "\nWitness: x=0"),
        (Witness(outputs={"result": 1}), "\nWitness: (no inputs) -> result=1"),
        (
            Witness(inputs={"s": "ab", "xs": [1, 2], "b": True}),
            "\nWitness: s='ab', xs=[1, 2], b=True",
        ),
        (Witness(note="only a note"), ""),
        (None, ""),
    ],
)
def test_witness_line_formats(witness: Witness | None, suffix: str) -> None:
    (result,) = results(export(single(finding("Message.", witness=witness))))
    assert result["message"]["text"] == "Message." + suffix


def test_engine_witnesses_are_appended_to_the_messages(reports: Reports) -> None:
    report = reports.findings
    checked = 0
    for f, result in finding_pairs(report, export(report)):
        text = result["message"]["text"]
        assert text.startswith(f.message)
        witness = f.witness
        if witness is None or not (witness.inputs or witness.outputs):
            assert text == f.message
            continue
        last = text[len(f.message) :]
        assert last.startswith("\nWitness: ")
        assert last.count("\n") == 1
        for name, value in {**witness.inputs, **witness.outputs}.items():
            assert f"{name}={value!r}" in last
        checked += 1
    assert checked >= 6


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------


def test_files_under_base_path_get_relative_percent_encoded_uris(reports: Reports) -> None:
    root = reports.root
    log = export(reports.findings, base_path=root)
    uris = set()
    for artifact in artifact_locations(log):
        assert artifact["uriBaseId"] == SRCROOT_BASE_ID
        assert (root / unquote(artifact["uri"])).is_file()
        uris.add(artifact["uri"])
    assert uris == {
        "specs/flawed%20specs%20%C3%BC.py",
        "specs/missing_import.py",
        "specs/diff_a.py",
        "specs/diff_b.py",
    }


def test_files_outside_base_path_get_absolute_file_uris(reports: Reports) -> None:
    elsewhere = reports.root / "elsewhere"
    log = export(reports.findings, base_path=elsewhere)
    for artifact in artifact_locations(log):
        assert "uriBaseId" not in artifact
        parsed = urlparse(artifact["uri"])
        assert parsed.scheme == "file"
        path = Path(url2pathname(parsed.path))  # /C:/x is C:\x on Windows
        assert path.is_absolute()
        assert path.is_file()
    (run,) = log["runs"]
    assert run["originalUriBaseIds"][SRCROOT_BASE_ID]["uri"] == elsewhere.as_uri() + "/"


def test_absolute_paths_without_base_path_get_file_uris(reports: Reports) -> None:
    for artifact in artifact_locations(export(reports.findings)):
        assert "uriBaseId" not in artifact
        assert artifact["uri"].startswith("file:///")
        assert Path(url2pathname(urlparse(artifact["uri"]).path)).is_file()


def test_relative_paths_are_resolved_against_the_working_directory(
    reports: Reports, monkeypatch: pytest.MonkeyPatch, validator: jsonschema.Draft4Validator
) -> None:
    monkeypatch.chdir(reports.root)
    (unit,) = load_python_source(WITHDRAW_SOURCE, origin="specs/withdraw.py")
    vacuity = audit_vacuity(unit.spec, CONFIG)
    assert vacuity.findings, "expected the redundant `result >= 0` warning"
    report = report_of(
        [Path("specs/withdraw.py")],
        [FunctionAudit(function="withdraw", location=to_location(unit), findings=vacuity.findings)],
    )
    expectations = [
        (None, "specs/withdraw.py"),
        (Path.cwd(), "specs/withdraw.py"),
        (Path("."), "specs/withdraw.py"),
        (reports.root / "specs", "withdraw.py"),
    ]
    for base_path, uri in expectations:
        log = export(report, base_path=base_path)
        validate(log, validator)
        for artifact in artifact_locations(log):
            assert artifact == {"uri": uri, "uriBaseId": SRCROOT_BASE_ID}, base_path
    log = export(report, base_path=reports.root / "elsewhere")
    for artifact in artifact_locations(log):
        assert artifact == {"uri": (Path.cwd() / "specs" / "withdraw.py").as_uri()}


def test_relative_paths_without_base_path_are_kept_and_normalised() -> None:
    log = export(single(finding(location=SourceLocation(path="./pkg/./a b.py", line=2))))
    assert list(artifact_locations(log)) == [{"uri": "pkg/a%20b.py", "uriBaseId": SRCROOT_BASE_ID}]
    log = export(single(finding(location=SourceLocation(path="x:y.py", line=2))))
    assert list(artifact_locations(log)) == [{"uri": "x%3Ay.py", "uriBaseId": SRCROOT_BASE_ID}]


def test_pseudo_paths_have_no_physical_location(validator: jsonschema.Draft4Validator) -> None:
    log = export(single(finding(location=SourceLocation(path="<string>", line=4))))
    validate(log, validator)
    (result,) = results(log)
    assert physical(result) is None
    assert result["locations"] == [{"logicalLocations": [{"name": "f", "kind": "function"}]}]


def test_regions_point_at_the_reported_lines_and_one_based_columns(reports: Reports) -> None:
    report = reports.findings
    log = export(report, base_path=reports.root)
    kinds_at_clauses = set()
    for f, result in finding_pairs(report, log):
        location = physical(result)
        assert location is not None, f
        own = f.location
        assert own is not None, f
        assert own.line is not None, f
        region = location["region"]
        assert region["startLine"] == own.line
        if own.column is None:
            assert "startColumn" not in region
            continue
        assert region["startColumn"] == own.column
        text = source_line(reports.root, location["artifactLocation"], own.line)
        at_column = text[own.column - 1 :]
        if f.clause is not None and f.kind is not FindingKind.IMPL_VIOLATION:
            if at_column.startswith(("requires(", "ensures(")):
                kinds_at_clauses.add(f.kind)
        else:
            assert at_column.startswith("def "), (f.kind, text, own.column)
    assert kinds_at_clauses >= {
        FindingKind.PARTIAL_CLAUSE,
        FindingKind.REDUNDANT_CLAUSE,
        FindingKind.VACUOUS_PRECONDITION,
        FindingKind.TAUTOLOGICAL_POSTCONDITION,
    }


def test_the_smtlib_finding_points_at_its_assertion(reports: Reports) -> None:
    report = reports.smtlib
    log = export(report, base_path=reports.root)
    vacuous = [r for r in results(log) if r["ruleId"] == "VACUOUS_PRECONDITION"]
    assert len(vacuous) == 1
    location = physical(vacuous[0])
    assert location is not None
    assert location["artifactLocation"] == {"uri": "specs/clamp.smt2", "uriBaseId": "%SRCROOT%"}
    assert location["region"] == {"startLine": 4}
    assert "(> x 5)" in source_line(reports.root, location["artifactLocation"], 4)
    assert vacuous[0]["locations"][0]["logicalLocations"] == [{"name": "clamp", "kind": "function"}]
    assert vacuous[0]["level"] == "error"


def test_start_line_falls_back_to_the_function_line_then_one() -> None:
    fn_location = SourceLocation(path="m.py", line=7, column=1)
    log = export(
        single(
            finding("no location"),
            finding("no line", location=SourceLocation(path="m.py")),
            finding("line zero", location=SourceLocation(path="m.py", line=0, column=3)),
            finding("own line", location=SourceLocation(path="m.py", line=9, column=5)),
            finding("other file", location=SourceLocation(path="n.py")),
            fn_location=fn_location,
        )
    )
    places = [(physical(r) or {}) for r in results(log)]
    assert [p["artifactLocation"]["uri"] for p in places] == ["m.py"] * 4 + ["n.py"]
    assert [p["region"] for p in places] == [
        {"startLine": 7},
        {"startLine": 7},
        {"startLine": 7},
        {"startLine": 9, "startColumn": 5},
        {"startLine": 1},
    ]
    no_function_line = export(single(finding(location=SourceLocation(path="m.py"))))
    assert list(regions(no_function_line)) == [{"startLine": 1}]


def test_a_finding_without_any_path_uses_the_only_audited_file() -> None:
    log = export(single(finding(), files=["only.py"]))
    assert list(artifact_locations(log)) == [{"uri": "only.py", "uriBaseId": SRCROOT_BASE_ID}]
    log = export(single(finding(), files=["a.py", "b.py"]))
    (result,) = results(log)
    assert physical(result) is None


def test_logical_locations_name_the_function(reports: Reports) -> None:
    log = export(reports.findings)
    names = {r["locations"][0]["logicalLocations"][0]["name"] for r in results(log)}
    assert {"weak_withdraw", "doubled", "größe", "count", "f"} <= names
    for result in results(log):
        assert result["locations"][0]["logicalLocations"][0]["kind"] == "function"


# ---------------------------------------------------------------------------
# Load errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["load_errors", "load_errors_from_messages"])
def test_load_errors_become_unsupported_spec_results_at_their_path_and_line(
    reports: Reports, name: str, validator: jsonschema.Draft4Validator
) -> None:
    report: AuditReport = getattr(reports, name)
    log = export(report, base_path=reports.root)
    validate(log, validator)
    load_results = results(log)[: len(report.errors)]
    expected = [
        ("specs/broken.py", 1),
        ("specs/bad_contract.py", 3),
        ("specs/partial_errors.smt2", 9),
    ]
    load_rule_index = [r["id"] for r in rules(log)].index("UNSUPPORTED_SPEC")
    for result, (uri, line), error in zip(load_results, expected, report.errors, strict=True):
        assert result["ruleId"] == error.kind.value == "UNSUPPORTED_SPEC"
        assert result["ruleIndex"] == load_rule_index
        assert result["level"] == "error"
        assert result["message"]["text"] == error.message
        location = physical(result)
        assert location is not None
        assert location["artifactLocation"] == {"uri": uri, "uriBaseId": SRCROOT_BASE_ID}
        assert location["region"] == {"startLine": line}
        assert "logicalLocations" not in result["locations"][0]
        assert result["properties"]["custodes"]["kind"] == "UNSUPPORTED_SPEC"
    assert [r["ruleId"] for r in results(log)[len(report.errors) :]] == [
        f.kind.value for fn in report.functions for f in fn.findings
    ]


def test_load_error_messages_without_a_location_prefix() -> None:
    error = finding(
        "cannot read `gone.py`: [Errno 2] No such file or directory",
        kind=FindingKind.UNSUPPORTED_SPEC,
        severity=Severity.CRITICAL,
        function="<file>",
    )
    one_file = AuditReport(version="test", files=["gone.py"], errors=[error])
    (result,) = results(export(one_file))
    assert result["ruleId"] == LOAD_ERROR_RULE_ID == "UNSUPPORTED_SPEC"
    assert physical(result) == {
        "artifactLocation": {"uri": "gone.py", "uriBaseId": SRCROOT_BASE_ID},
        "region": {"startLine": 1},
    }
    two_files = AuditReport(version="test", files=["a.py", "b.py"], errors=[error])
    (result,) = results(export(two_files))
    assert "locations" not in result
    path_only = error.model_copy(update={"message": "b.py: cannot parse the module: too deep"})
    two_files = AuditReport(version="test", files=["a.py", "b.py"], errors=[path_only])
    (result,) = results(export(two_files))
    assert physical(result) == {
        "artifactLocation": {"uri": "b.py", "uriBaseId": SRCROOT_BASE_ID},
        "region": {"startLine": 1},
    }
    not_a_path = error.model_copy(update={"message": "invalid syntax near x:3: oops"})
    (result,) = results(export(AuditReport(version="test", errors=[not_a_path])))
    assert "locations" not in result


def test_a_load_error_naming_its_function_gets_a_logical_location() -> None:
    error = finding(
        "m.py:4: `g`: invalid requires clause",
        kind=FindingKind.UNSUPPORTED_SPEC,
        severity=Severity.CRITICAL,
        function="g",
    )
    (result,) = results(export(AuditReport(version="test", errors=[error])))
    assert result["locations"][0]["logicalLocations"] == [{"name": "g", "kind": "function"}]
    assert physical(result) == {
        "artifactLocation": {"uri": "m.py", "uriBaseId": SRCROOT_BASE_ID},
        "region": {"startLine": 4},
    }


# ---------------------------------------------------------------------------
# Fingerprints
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", REPORT_NAMES)
def test_fingerprints_are_sha256_hex_and_distinct_within_a_log(reports: Reports, name: str) -> None:
    prints = fingerprints(export(getattr(reports, name), base_path=reports.root))
    assert all(re.fullmatch(r"[0-9a-f]{64}", p) for p in prints)
    assert len(set(prints)) == len(prints)


def test_repeated_findings_still_get_distinct_fingerprints(reports: Reports) -> None:
    report = reports.findings
    keys = [(f.kind, f.function, f.clause) for f in report.all_findings]
    assert len(set(keys)) < len(keys), "the report should repeat some (kind, function, clause)"
    prints = fingerprints(export(report))
    assert len(set(prints)) == len(prints)


def test_fingerprints_are_stable_across_runs_and_checkouts(
    reports: Reports, relocated: Reports
) -> None:
    for name in REPORT_NAMES:
        first = export(getattr(reports, name), base_path=reports.root)
        again = export(getattr(reports, name), base_path=reports.root)
        moved = export(getattr(relocated, name), base_path=relocated.root)
        assert fingerprints(first) == fingerprints(again) == fingerprints(moved), name
    assert reports.root != relocated.root


def test_fingerprints_ignore_lines_messages_and_witnesses_but_not_the_clause() -> None:
    base = finding("one", clause="x > 0", location=SourceLocation(path="a.py", line=3))
    moved = finding(
        "two",
        clause="x > 0",
        location=SourceLocation(path="a.py", line=30, column=4),
        witness=Witness(inputs={"x": 1}),
    )
    other_clause = finding("one", clause="x >= 0", location=SourceLocation(path="a.py", line=3))
    other_file = finding("one", clause="x > 0", location=SourceLocation(path="b.py", line=3))
    (p_base,) = fingerprints(export(single(base)))
    (p_moved,) = fingerprints(export(single(moved)))
    (p_clause,) = fingerprints(export(single(other_clause)))
    (p_file,) = fingerprints(export(single(other_file)))
    assert p_base == p_moved
    assert len({p_base, p_clause, p_file}) == 3
    key = json.dumps(["WEAK_SPEC", "f", "x > 0", "a.py"])
    assert p_base == hashlib.sha256(key.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Properties, JSON safety, unicode, determinism
# ---------------------------------------------------------------------------


def test_properties_carry_the_structured_finding(reports: Reports) -> None:
    report = reports.findings
    for f, result in finding_pairs(report, export(report)):
        props = result["properties"]["custodes"]
        assert props["kind"] == f.kind.value
        assert props["severity"] == f.severity.value
        assert props["function"] == f.function
        assert props["clause"] == f.clause
        assert props["solver_status"] == (
            None if f.solver_status is None else f.solver_status.value
        )
        expected_witness = None if f.witness is None else f.witness.model_dump()
        assert props["witness"] == json.loads(json.dumps(expected_witness))
        assert props["details"] == json.loads(json.dumps(f.details))


def test_solver_unknown_and_unsupported_findings_export(
    validator: jsonschema.Draft4Validator,
) -> None:
    unknown = Finding(
        kind=FindingKind.SOLVER_UNKNOWN,
        severity=Severity.WARNING,
        function="f",
        message="Z3 could not decide the tautology check: it answered unknown (timeout).",
        location=SourceLocation(path="a.py", line=5, column=2),
        solver_status=SolverStatus.UNKNOWN,
        details={"check": "tautological_postcondition", "bounded_retry": True},
    )
    unsupported = finding(
        "`x ** y` is not supported",
        kind=FindingKind.UNSUPPORTED_SPEC,
        severity=Severity.CRITICAL,
        location=SourceLocation(path="a.py", line=4),
    )
    log = export(single(unknown, unsupported))
    validate(log, validator)
    first, second = results(log)
    assert (first["ruleId"], first["level"]) == ("SOLVER_UNKNOWN", "warning")
    assert first["properties"]["custodes"]["solver_status"] == "unknown"
    assert first["properties"]["custodes"]["details"]["check"] == "tautological_postcondition"
    assert (second["ruleId"], second["level"]) == ("UNSUPPORTED_SPEC", "error")


def test_non_finite_floats_are_json_safe(validator: jsonschema.Draft4Validator) -> None:
    witness = Witness(
        inputs={"x": math.nan, "y": math.inf},
        outputs={"result": -math.inf, "fine": 0.5},
    )
    f = finding("Floats.", witness=witness, details={"limits": [math.nan, 1.5, {"z": math.inf}]})
    log = export(single(f))
    validate(log, validator)
    props = results(log)[0]["properties"]["custodes"]
    assert props["witness"]["inputs"] == {"x": "nan", "y": "inf"}
    assert props["witness"]["outputs"] == {"result": "-inf", "fine": 0.5}
    assert props["details"] == {"limits": ["nan", 1.5, {"z": "inf"}]}
    assert results(log)[0]["message"]["text"].endswith(
        "Witness: x=nan, y=inf -> result=-inf, fine=0.5"
    )


def test_integers_too_long_to_print_are_shown_in_bounded_form(
    validator: jsonschema.Draft4Validator,
) -> None:
    """``repr`` (and ``json.dumps``) of an int with more than 4300 digits raises ValueError;
    the log shows its size instead (review finding: a big return value crashed the export)."""
    huge = 10**5000
    bounded = "<int with 5001 decimal digits>"
    witness = Witness(inputs={"x": 3}, outputs={"result": huge, "xs": [1, -huge]})
    f = finding("Returns a huge value.", witness=witness, details={"value": huge})
    log = export(single(f))
    validate(log, validator)
    (result,) = results(log)
    assert result["message"]["text"].endswith(
        f"Witness: x=3 -> result={bounded}, xs=[1, -{bounded}]"
    )
    props = result["properties"]["custodes"]
    assert props["witness"]["outputs"] == {"result": bounded, "xs": [1, "-" + bounded]}
    assert props["details"] == {"value": bounded}


def test_unicode_messages_and_values_survive(validator: jsonschema.Draft4Validator) -> None:
    message = "Größe ≥ 0 fails for 日本語 input 🙂 — see “quotes”"
    f = finding(
        message,
        function="größe",
        clause="länge >= 0",
        location=SourceLocation(path="pkg/модуль.py", line=2),
        witness=Witness(inputs={"länge": "é🙂"}, outputs={"result": "日本"}),
    )
    log = export(single(f))
    validate(log, validator)
    (result,) = results(log)
    assert result["message"]["text"] == f"{message}\nWitness: länge='é🙂' -> result='日本'"
    assert result["locations"][0]["logicalLocations"] == [{"name": "größe", "kind": "function"}]
    uri = physical(result)["artifactLocation"]["uri"]  # type: ignore[index]
    assert uri == "pkg/%D0%BC%D0%BE%D0%B4%D1%83%D0%BB%D1%8C.py"
    assert unquote(uri) == "pkg/модуль.py"
    text = json.dumps(log, ensure_ascii=False, allow_nan=False)
    assert message in text
    assert json.loads(text.encode("utf-8").decode("utf-8")) == log


def test_lone_surrogates_are_escaped_so_the_log_encodes_as_utf8(
    validator: jsonschema.Draft4Validator,
) -> None:
    f = finding(
        "bad \ud800 char",
        clause="s != '\udfff'",
        witness=Witness(inputs={"s": "a\ud800b"}),
        details={"\udc80key": "v\udc80"},
    )
    log = export(single(f))
    validate(log, validator)
    json.dumps(log, ensure_ascii=False).encode("utf-8")
    (result,) = results(log)
    assert result["message"]["text"].startswith("bad \\ud800 char\nWitness: s=")
    props = result["properties"]["custodes"]
    assert props["witness"]["inputs"] == {"s": "a\\ud800b"}
    assert props["clause"] == "s != '\\udfff'"
    assert props["details"] == {"\\udc80key": "v\\udc80"}


def test_the_export_of_an_engine_unicode_function(reports: Reports) -> None:
    report = reports.findings
    log = export(report, base_path=reports.root)
    groesse = [r for r in results(log) if r["properties"]["custodes"]["function"] == "größe"]
    assert groesse, "the unicode function should have findings (it is underspecified)"
    for result in groesse:
        location = physical(result)
        assert location is not None
        assert location["artifactLocation"]["uri"] == "specs/flawed%20specs%20%C3%BC.py"
        line = source_line(
            reports.root, location["artifactLocation"], location["region"]["startLine"]
        )
        assert "größe" in line or "länge" in line


@pytest.mark.parametrize("name", REPORT_NAMES)
def test_the_output_is_deterministic_and_leaves_the_report_unchanged(
    reports: Reports, name: str
) -> None:
    report: AuditReport = getattr(reports, name)
    before = report.model_dump_json()
    first = export(report, base_path=reports.root)
    second = export(report, base_path=reports.root)
    assert first == second
    assert json.dumps(first, allow_nan=False) == json.dumps(second, allow_nan=False)
    assert report.model_dump_json() == before
    results(first).clear()
    assert results(export(report, base_path=reports.root)) == results(second)


def test_copied_project_exports_the_same_log_apart_from_the_root(
    reports: Reports, tmp_path: Path
) -> None:
    """Moving the checkout changes only originalUriBaseIds (same report, rebased paths)."""
    copy_root = tmp_path / "copy"
    shutil.copytree(reports.root, copy_root)
    # As written inside JSON strings: a Windows path's backslashes are escaped there.
    old, new = (json.dumps(str(root))[1:-1] for root in (reports.root, copy_root))
    rebased = AuditReport.model_validate_json(reports.smtlib.model_dump_json().replace(old, new))
    first = export(reports.smtlib, base_path=reports.root)
    second = export(rebased, base_path=copy_root)
    first["runs"][0].pop("originalUriBaseIds")
    second["runs"][0].pop("originalUriBaseIds")
    first["runs"][0]["properties"]["custodes"].pop("files")
    second["runs"][0]["properties"]["custodes"].pop("files")
    assert first == second


# ---------------------------------------------------------------------------
# Module hygiene
# ---------------------------------------------------------------------------


def test_the_exporter_imports_neither_z3_nor_jsonschema() -> None:
    code = textwrap.dedent(
        """
        import sys
        import custodes.reporting.sarif
        print(sorted(m for m in ("z3", "jsonschema") if m in sys.modules))
        """
    )
    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=300
    )
    assert completed.stdout.strip() == "[]"


def test_module_doctests() -> None:
    outcome = doctest.testmod(sarif_module)
    assert outcome.attempted > 0
    assert outcome.failed == 0


@pytest.mark.parametrize(
    ("path", "uri"),
    [
        (PureWindowsPath("C:/work/a b.py"), "file:///C:/work/a%20b.py"),  # as_uri() itself
        (PureWindowsPath("C:/work/caf\udce9.py"), "file:///C:/work/caf%E9.py"),
        (PureWindowsPath("//server/share/x\udce9.py"), "file://server/share/x%E9.py"),
        (PurePosixPath("/work/x\ud800.py"), "file:///work/x%5Cud800.py"),
    ],
)
def test_file_uris_of_windows_and_posix_paths_are_valid_even_for_unencodable_names(
    path: PurePath, uri: str
) -> None:
    assert _file_uri(path) == uri
