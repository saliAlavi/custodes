"""``custodes audit-tests`` on the command line: formats, exit codes, JSON schema, SARIF.

The JSON output is validated against the report model's own JSON schema, and the SARIF
output against the vendored OASIS SARIF 2.1.0 schema, as for ``custodes audit``.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from typer.testing import CliRunner, Result

from custodes import cli
from custodes.reporting.models import (
    DEFAULT_FAIL_ON,
    TEST_AUDIT_KINDS,
    AuditTestsReport,
    FindingKind,
    Severity,
)
from custodes.reporting.sarif import RULE_TAGS, TEST_RULE_TAGS, to_sarif

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "audit_tests"
SARIF_SCHEMA = REPO_ROOT / "tests" / "fixtures" / "sarif" / "sarif-schema-2.1.0.json"
ENV = {"COLUMNS": "200"}


def invoke(*args: str) -> Result:
    return CliRunner().invoke(cli.app, list(args), env=ENV, catch_exceptions=False)


def split_verdict(text: str) -> tuple[dict[str, Any], dict[str, Any]]:
    data: dict[str, Any] = json.loads(text)
    verdict = {"passed": data.pop("passed"), "failure_reasons": data.pop("failure_reasons")}
    return verdict, data


@pytest.fixture(scope="module")
def report_schema() -> jsonschema.Draft202012Validator:
    schema = AuditTestsReport.model_json_schema(mode="serialization")
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema)


@pytest.fixture(scope="module")
def sarif_validator() -> jsonschema.Draft4Validator:
    schema = json.loads(SARIF_SCHEMA.read_text(encoding="utf-8"))
    jsonschema.Draft4Validator.check_schema(schema)
    return jsonschema.Draft4Validator(schema)


@pytest.fixture
def in_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(FIXTURE)


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return path


def test_the_default_gate_severity_is_high() -> None:
    assert cli.FailOn.HIGH.value == DEFAULT_FAIL_ON.value


@pytest.mark.usefixtures("in_fixture")
def test_clean_tests_pass_with_exit_code_0() -> None:
    result = invoke("audit-tests", "tests/test_clean.py", "tests/test_weak.py")
    assert result.exit_code == 0, result.output
    assert "Custodes" in result.stdout
    assert "Verdict: PASSED" in result.stdout
    assert "Mutation testing: not run: no --target was given" in result.stdout


@pytest.mark.usefixtures("in_fixture")
def test_static_findings_fail_with_exit_code_1_and_text_is_the_terminal_format() -> None:
    result = invoke("audit-tests", "tests/test_tautologies.py", "--format", "text")
    assert result.exit_code == 1, result.output
    assert "TAUTOLOGICAL_ASSERTION" in result.stdout
    assert "Verdict: FAILED" in result.stdout


@pytest.mark.usefixtures("in_fixture")
def test_fail_on_critical_lets_high_findings_pass() -> None:
    swallow = "tests/test_over_mocked.py"
    assert invoke("audit-tests", swallow).exit_code == 1
    result = invoke("audit-tests", swallow, "--fail-on", "critical")
    assert result.exit_code == 0, result.output


def test_nothing_readable_is_exit_code_2(tmp_path: Path) -> None:
    result = invoke("audit-tests", str(tmp_path / "missing.py"))
    assert result.exit_code == 2, result.output
    assert "nothing was audited" in result.output


@pytest.mark.parametrize("value", ["inf", "nan"])
def test_a_test_timeout_that_is_not_a_number_of_seconds_is_a_usage_error(
    tmp_path: Path, value: str
) -> None:
    write(tmp_path / "tests" / "test_a.py", "def test_a():\n    assert 1 + 1 == 2\n")
    write(tmp_path / "src" / "a.py", "def f(x: int) -> int:\n    return x\n")
    result = invoke(
        "audit-tests",
        str(tmp_path / "tests"),
        "--target",
        str(tmp_path / "src"),
        "--test-timeout",
        value,
    )
    assert result.exit_code == 2, result.output
    assert "--test-timeout" in result.output
    assert "internal error" not in result.output


def test_a_directory_without_tests_passes_with_a_warning(tmp_path: Path) -> None:
    write(tmp_path / "helpers.py", "VALUE = 1\n")
    result = invoke("audit-tests", str(tmp_path))
    assert result.exit_code == 0, result.output
    assert "no test found in 0 files" in result.output


@pytest.mark.usefixtures("in_fixture")
def test_json_is_the_report_plus_its_verdict(
    report_schema: jsonschema.Draft202012Validator,
) -> None:
    result = invoke("audit-tests", "tests", "--format", "json", "--no-mutation", "--target", "src")
    assert result.exit_code == 1, result.output
    verdict, data = split_verdict(result.stdout)
    report_schema.validate(data)
    report = AuditTestsReport.model_validate(data)
    assert verdict == {"passed": report.passed, "failure_reasons": report.failure_reasons}
    assert report.command == "audit-tests"
    assert report.mutation.skipped_reason == "--no-mutation: only the static checks ran"
    kinds = {f.kind for f in report.findings}
    assert kinds == TEST_AUDIT_KINDS - {FindingKind.WEAK_TEST_SUITE}
    assert len(report.tests) == 53
    assert report.files == [  # sorted by path; conftest.py is not a test file
        "tests/inventory/test_stock.py",
        "tests/test_assume.py",
        "tests/test_clean.py",
        "tests/test_no_assertions.py",
        "tests/test_over_mocked.py",
        "tests/test_swallow.py",
        "tests/test_tautologies.py",
        "tests/test_weak.py",
    ]
    assert [f.function for f in report.suppressed] == [
        "tests/test_no_assertions.py::test_smoke_run"
    ]


@pytest.mark.slow
@pytest.mark.usefixtures("in_fixture")
def test_sarif_with_mutation_validates_and_has_rules_for_the_new_kinds(
    tmp_path: Path, sarif_validator: jsonschema.Draft4Validator
) -> None:
    target = tmp_path / "tests.sarif"
    result = invoke(
        "audit-tests", "tests", "--target", "src", "--jobs", "4", "--output", str(target)
    )
    assert result.exit_code == 1, result.output
    (line,) = result.stdout.splitlines()
    assert line.startswith("Custodes ")
    assert "audit-tests: FAILED" in line
    assert f"SARIF report written to {target}" in line
    log = json.loads(target.read_text(encoding="utf-8"))
    sarif_validator.validate(log)
    (run,) = log["runs"]
    rules = {rule["id"]: rule for rule in run["tool"]["driver"]["rules"]}
    for kind in TEST_AUDIT_KINDS:
        assert rules[kind.value]["properties"]["tags"] == list(TEST_RULE_TAGS)
        assert not rules[kind.value]["shortDescription"]["text"].startswith("Custodes finding")
    assert rules["WEAK_SPEC"]["properties"]["tags"] == list(RULE_TAGS)
    results = run["results"]
    weak = [r for r in results if r["ruleId"] == "WEAK_TEST_SUITE"]
    (weak_result,) = weak
    location = weak_result["locations"][0]["physicalLocation"]
    assert location["artifactLocation"] == {"uri": "src/shop/pricing.py", "uriBaseId": "%SRCROOT%"}
    assert location["region"]["startLine"] == 4
    assert weak_result["level"] == "error"
    suppressed = [r for r in results if "suppressions" in r]
    assert [r["properties"]["custodes"]["function"] for r in suppressed] == [
        "tests/test_no_assertions.py::test_smoke_run"
    ]
    assert suppressed[0]["suppressions"] == [{"kind": "inSource"}]
    verdict = run["properties"]["custodes"]
    assert verdict["command"] == "audit-tests"
    assert verdict["passed"] is False
    assert verdict["fail_on"] == "high"
    fingerprints = [r["partialFingerprints"]["custodesFinding/v1"] for r in results]
    assert len(set(fingerprints)) == len(fingerprints)


def test_sarif_of_an_empty_report_validates(sarif_validator: jsonschema.Draft4Validator) -> None:
    log = to_sarif(AuditTestsReport(version="0"))
    sarif_validator.validate(log)
    assert log["runs"][0]["results"] == []  # type: ignore[index, call-overload]


def test_high_findings_are_errors_in_sarif(
    tmp_path: Path, sarif_validator: jsonschema.Draft4Validator
) -> None:
    path = write(
        tmp_path / "test_swallow.py",
        """
        def test_swallowed():
            try:
                run()
            except Exception:
                pass
        """,
    )
    result = invoke("audit-tests", str(path), "--format", "sarif")
    assert result.exit_code == 1, result.output
    log = json.loads(result.stdout)
    sarif_validator.validate(log)
    levels = {
        (r["ruleId"], r["properties"]["custodes"]["severity"], r["level"])
        for r in log["runs"][0]["results"]
    }
    assert levels == {
        ("BROAD_EXCEPTION_SWALLOW", Severity.HIGH.value, "error"),
        ("NO_ASSERTIONS", Severity.CRITICAL.value, "error"),
    }
