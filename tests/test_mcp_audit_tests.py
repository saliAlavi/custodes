"""The MCP tool ``audit_tests`` and its summary (:mod:`custodes.mcp_test_audit`).

The tool tests run the real ``audit-tests`` pipeline through an in-memory MCP session:
real pytest runs of real mutants, and Z3 for the static checks. The summary tests build
reports by hand, because they test only how a report is worded and ordered.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp.client.client import Client
from mcp.types import CallToolResult

from custodes.config import AuditConfig
from custodes.mcp_server import build_server
from custodes.mcp_test_audit import (
    MAX_LISTED_TEST_MUTANTS,
    audit_tests_result,
    split_message,
)
from custodes.reporting.models import (
    AuditTestsReport,
    Finding,
    FindingKind,
    MutantStatus,
    MutationOperator,
    MutationTesting,
    Severity,
    SourceLocation,
    SuiteMutant,
    TargetFunctionMutation,
)

CONFIG = AuditConfig(timeout_ms=20_000)

PRICING = '''\
def apply_discount(price: int, percent: int) -> int:
    """The price in cents after ``percent`` per cent off."""
    if percent < 0 or percent > 100:
        raise ValueError("percent must be between 0 and 100")
    return price * (100 - percent) // 100
'''

WEAK_TESTS = """\
from pricing import apply_discount


def test_the_discount_lowers_the_price():
    assert apply_discount(1000, 10) <= 1000


def test_the_discount_runs():
    apply_discount(1000, 10)
"""

GOOD_TESTS = """\
import pytest

from pricing import apply_discount


@pytest.mark.parametrize(
    ("price", "percent", "expected"),
    [(1000, 10, 900), (999, 10, 899), (1000, 0, 1000), (1000, 100, 0)],
)
def test_the_discounted_price(price, percent, expected):
    assert apply_discount(price, percent) == expected


@pytest.mark.parametrize("percent", [-1, 101])
def test_a_percent_outside_0_to_100_is_refused(percent):
    with pytest.raises(ValueError, match="between 0 and 100"):
        apply_discount(1000, percent)
"""


def project(root: Path, tests: str) -> Path:
    """A project with ``pricing.py`` and ``tests/test_pricing.py``."""
    (root / "tests").mkdir(parents=True)
    (root / "pyproject.toml").write_text("", encoding="utf-8")
    (root / "pricing.py").write_text(PRICING, encoding="utf-8")
    (root / "tests" / "test_pricing.py").write_text(tests, encoding="utf-8")
    return root


def call(arguments: dict[str, Any]) -> CallToolResult:
    """One ``audit_tests`` call through an in-memory MCP session."""

    async def main() -> CallToolResult:
        with anyio.fail_after(600):
            async with Client(build_server(CONFIG), mode="legacy") as client:
                return await client.call_tool("audit_tests", arguments)

    return anyio.run(main)


def structured(result: CallToolResult) -> dict[str, Any]:
    assert not result.is_error, result.content
    content: dict[str, Any] | None = result.structured_content
    assert content is not None
    return content


def error_text(result: CallToolResult) -> str:
    assert result.is_error
    block = result.content[0]
    assert block.type == "text"
    text: str = block.text
    return text


# ---------------------------------------------------------------------------
# The tool, end to end
# ---------------------------------------------------------------------------


def test_weak_tests_get_findings_survivors_and_steps_to_fix_them(tmp_path: Path) -> None:
    root = project(tmp_path / "shop", WEAK_TESTS)
    out = structured(
        call(
            {
                "tests": ["tests"],
                "target": "pricing.py",
                "project_root": str(root),
                "max_mutants": 6,
            }
        )
    )
    assert out["passed"] is False
    assert out["tests_found"] == 2
    kinds = [f["finding_kind"] for f in out["findings"]]
    assert kinds == ["NO_ASSERTIONS", "WEAK_TEST_SUITE"]
    no_assertions, weak = out["findings"]
    assert (no_assertions["file"], no_assertions["line"]) == ("tests/test_pricing.py", 8)
    assert no_assertions["test"].endswith("test_pricing.py::test_the_discount_runs")
    assert no_assertions["reason"].endswith("whatever the code under test returns.")
    assert no_assertions["reason"].count(". ") == 0  # one sentence
    assert no_assertions["fix"].startswith("Assert on the result")
    assert (weak["file"], weak["line"], weak["severity"]) == ("pricing.py", 1, "high")
    assert weak["mutant_diff"].startswith("--- pricing.py\n+++ pricing.py (mutant)\n")
    [fn] = out["functions"]
    assert fn["function"] == "pricing.apply_discount"
    assert fn["tested"] is True
    assert fn["evaluated"] == 6
    assert fn["killed"] + fn["survived"] + fn["unknown"] == 6
    assert fn["survived"] >= 1
    assert fn["mks"] < 0.85
    first = fn["surviving_mutants"][0]
    assert first["mutant_diff"] == weak["mutant_diff"]
    assert first["change"].startswith(f"line {first['line']}: `")
    assert "still pass with this change" in first["reason"]
    steps = out["next_steps"]
    assert steps[0].startswith(no_assertions["test"] + " (line 8): NO_ASSERTIONS: ")
    survivor_steps = [s for s in steps if "every test still passes with this change" in s]
    assert len(survivor_steps) == len(fn["surviving_mutants"])
    assert first["mutant_id"] in survivor_steps[0]
    assert "kills nothing" in survivor_steps[0]
    assert out["mutation"]["skipped_reason"] is None
    assert out["sandbox"] is not None


def test_a_good_suite_passes_with_nothing_left_to_do(tmp_path: Path) -> None:
    root = project(tmp_path / "shop", GOOD_TESTS)
    out = structured(
        call(
            {
                "tests": [str(root / "tests" / "test_pricing.py")],  # absolute paths work too
                "target": str(root / "pricing.py"),
                "min_mks": 1.0,
                "max_mutants": 8,
            }
        )
    )
    assert out["passed"] is True
    assert (out["failure_reasons"], out["next_steps"], out["findings"]) == ([], [], [])
    [fn] = out["functions"]
    assert (fn["mks"], fn["survived"], fn["surviving_mutants"]) == (1.0, 0, [])


def test_without_a_target_only_the_static_checks_run(tmp_path: Path) -> None:
    root = project(tmp_path / "shop", WEAK_TESTS)
    out = structured(call({"tests": ["tests"], "project_root": str(root)}))
    assert out["mutation"] == {
        "requested": False,
        "target": None,
        "skipped_reason": "no target was given, so only the static checks ran",
        "unmapped": [],
        "not_mutated": [],
    }
    assert out["functions"] == []
    assert [f["finding_kind"] for f in out["findings"]] == ["NO_ASSERTIONS"]
    assert out["passed"] is False  # NO_ASSERTIONS is CRITICAL


def test_tests_that_cannot_run_say_how_to_name_the_interpreter(tmp_path: Path) -> None:
    root = project(tmp_path / "shop", "import not_installed_anywhere\n\n" + GOOD_TESTS)
    out = structured(
        call(
            {
                "tests": ["tests"],
                "target": "pricing.py",
                "project_root": str(root),
                "max_mutants": 2,
            }
        )
    )
    assert out["passed"] is False
    [fn] = out["functions"]
    assert fn["tested"] is False
    assert "not_installed_anywhere" in fn["not_tested_reason"]
    [step] = [s for s in out["next_steps"] if "was not mutation-tested" in s]
    assert "\n" not in step  # the traceback is cut to its first and last lines
    assert "No module named 'not_installed_anywhere'" in step
    assert "pass `python`" in step


def test_a_relative_python_path_starts_at_the_project_root(tmp_path: Path) -> None:
    root = project(tmp_path / "shop", GOOD_TESTS)
    result = call(
        {
            "tests": ["tests"],
            "target": "pricing.py",
            "project_root": str(root),
            "python": "venv/bin/python",
        }
    )
    assert "venv/bin/python" in error_text(result)
    assert str(root) in error_text(result)


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"tests": ["no_such_dir"]}, "nothing was audited"),
        ({"tests": ["tests"], "changed_only": True, "base": "HEAD"}, "cannot be used together"),
        ({"tests": ["tests"], "changed_only": True}, "not inside a git work tree"),
        ({"tests": []}, "tests"),
        ({"tests": [""]}, "tests"),
        ({"tests": ["tests"], "max_mutants": 0}, "max_mutants"),
        ({"tests": ["tests"], "max_mutants": "5"}, "max_mutants"),
        ({"tests": ["tests"], "changed_only": "yes"}, "changed_only"),
        ({"tests": ["tests"], "jobs": 4}, "jobs"),  # unknown arguments are rejected
    ],
)
def test_bad_arguments_are_tool_errors(
    tmp_path: Path, arguments: dict[str, Any], message: str
) -> None:
    root = project(tmp_path / "shop", GOOD_TESTS)
    assert message in error_text(call({**arguments, "project_root": str(root)}))


def test_changed_only_audits_only_the_changed_test_files(tmp_path: Path) -> None:
    root = project(tmp_path / "shop", GOOD_TESTS)
    git = [
        "git",
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "-C",
        str(root),
    ]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "start"], check=True)
    (root / "tests" / "test_more.py").write_text(
        "from pricing import apply_discount\n\n\ndef test_more():\n    apply_discount(1, 1)\n",
        encoding="utf-8",
    )
    out = structured(call({"tests": ["tests"], "project_root": str(root), "changed_only": True}))
    assert out["changes"]["base"] == "HEAD"
    assert out["changes"]["audited"] == ["tests/test_more.py"]
    assert out["changes"]["skipped"] == 1
    assert [(f["finding_kind"], f["file"]) for f in out["findings"]] == [
        ("NO_ASSERTIONS", "tests/test_more.py")
    ]


# ---------------------------------------------------------------------------
# The summary of a report
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("`t` checks nothing. Assert on it.", ("`t` checks nothing.", "Assert on it.")),
        ("One sentence only.", ("One sentence only.", None)),
        (
            "A score of 0.30 (minimum 0.85). Add tests.",
            ("A score of 0.30 (minimum 0.85).", "Add tests."),
        ),
        ("Code `x. Y` stays whole. Then advice.", ("Code `x. Y` stays whole.", "Then advice.")),
        (
            "Lower case, e.g. this, is not a break.",
            ("Lower case, e.g. this, is not a break.", None),
        ),
        ("First! `second` starts with code.", ("First!", "`second` starts with code.")),
        ("Ends with a dot.  ", ("Ends with a dot.  ", None)),
    ],
)
def test_a_message_splits_into_its_first_sentence_and_the_rest(
    message: str, expected: tuple[str, str | None]
) -> None:
    assert split_message(message) == expected


def finding(
    kind: FindingKind, severity: Severity, name: str, message: str, line: int = 3
) -> Finding:
    return Finding(
        kind=kind,
        severity=severity,
        function=f"tests/test_x.py::{name}",
        message=message,
        location=SourceLocation(path="tests/test_x.py", line=line),
    )


def mutant(number: int, status: MutantStatus, reason: str | None = None) -> SuiteMutant:
    return SuiteMutant(
        mutant_id=f"M{number:03d}",
        operator=MutationOperator.RELATIONAL,
        description=f"line {number}: `a < b` -> `a <= b`",
        line=number,
        original="a < b",
        mutated="a <= b",
        diff=f"--- m.py\n+++ m.py (mutant)\n-a < b {number}\n+a <= b {number}\n",
        status=status,
        reason=reason,
    )


def report(
    findings: list[Finding], functions: list[TargetFunctionMutation], **extra: Any
) -> AuditTestsReport:
    return AuditTestsReport(
        version="0",
        files=["tests/test_x.py"],
        findings=findings,
        mutation=MutationTesting(requested=True, target="m.py", functions=functions),
        **extra,
    )


def test_steps_put_gate_failures_first_and_warnings_last() -> None:
    warning = finding(
        FindingKind.OVER_MOCKED_TEST, Severity.WARNING, "test_w", "Mocks. Use less.", 2
    )
    high = finding(FindingKind.BROAD_EXCEPTION_SWALLOW, Severity.HIGH, "test_h", "Swallows.", 5)
    critical = finding(FindingKind.NO_ASSERTIONS, Severity.CRITICAL, "test_c", "Nothing.", 9)
    survivors = [mutant(n, MutantStatus.SURVIVED) for n in range(1, MAX_LISTED_TEST_MUTANTS + 3)]
    fn = TargetFunctionMutation(
        function="m.f",
        module="m",
        path="m.py",
        line=1,
        test_files=["tests/test_x.py"],
        killed=1,
        survived=len(survivors),
        mks=1 / (1 + len(survivors)),
        mutants=survivors,
    )
    error = Finding(
        kind=FindingKind.UNSUPPORTED_SPEC,
        severity=Severity.CRITICAL,
        function="tests/test_y.py",
        message="tests/test_y.py:1: invalid syntax",
    )
    steps = audit_tests_result(report([warning, high, critical], [fn], errors=[error])).next_steps
    assert steps[0] == "Fix the file that could not be read: tests/test_y.py:1: invalid syntax"
    assert steps[1].startswith("tests/test_x.py::test_c (line 9): NO_ASSERTIONS: Nothing. ")
    assert steps[1].endswith("for an error you expect.")  # the fix, from the kind
    assert steps[2].startswith("tests/test_x.py::test_h (line 5): BROAD_EXCEPTION_SWALLOW:")
    listed = steps[3 : 3 + MAX_LISTED_TEST_MUTANTS]
    assert [re.findall(r"\b(M\d{3})\): every test", s) for s in listed] == [
        [f"M{n:03d}"] for n in range(1, MAX_LISTED_TEST_MUTANTS + 1)
    ]
    assert ["`m.f` (m.py, line" in s for s in listed].count(True) == MAX_LISTED_TEST_MUTANTS
    assert steps[3 + MAX_LISTED_TEST_MUTANTS] == (
        "`m.f`: 2 more surviving mutant(s); audit again after the tests above to see which "
        "are left."
    )
    assert steps[-1] == "tests/test_x.py::test_w (line 2): OVER_MOCKED_TEST: Mocks. Use less."
    assert len(steps) == 3 + MAX_LISTED_TEST_MUTANTS + 2


def test_the_summary_keeps_the_reports_verdict_and_lists_at_most_five_mutants() -> None:
    mutants = [mutant(n, MutantStatus.SURVIVED) for n in range(1, 8)] + [
        mutant(n, MutantStatus.UNKNOWN, "the run timed out") for n in range(8, 15)
    ]
    fn = TargetFunctionMutation(
        function="m.f",
        module="m",
        path="m.py",
        line=1,
        killed=10,
        survived=7,
        unknown=7,
        mks=10 / 17,
        mutants=mutants,
        findings=[
            Finding(
                kind=FindingKind.WEAK_TEST_SUITE,
                severity=Severity.HIGH,
                function="m.f",
                message="The tests still pass after 7 changes. Add assertions.",
                location=SourceLocation(path="m.py", line=1),
            )
        ],
    )
    source = report([], [fn])
    summary = audit_tests_result(source)
    assert (summary.passed, summary.failure_reasons) == (source.passed, source.failure_reasons)
    [entry] = summary.functions
    assert [m.mutant_id for m in entry.surviving_mutants] == [f"M{n:03d}" for n in range(1, 6)]
    assert [m.mutant_id for m in entry.unknown_mutants] == [f"M{n:03d}" for n in range(8, 13)]
    assert entry.unknown_mutants[0].reason == "the run timed out"
    assert entry.mks_lower_bound == pytest.approx(10 / 24)
    [weak] = summary.findings
    assert weak.mutant_diff == mutants[0].diff
    assert (weak.reason, weak.fix) == ("The tests still pass after 7 changes.", "Add assertions.")
    [undecided] = [s for s in summary.next_steps if "could not be decided" in s]
    assert undecided.startswith("`m.f`: 7 mutant run(s) could not be decided (the run timed out)")


def test_a_tautology_without_advice_gets_the_fix_for_its_kind() -> None:
    tautology = finding(
        FindingKind.TAUTOLOGICAL_ASSERTION, Severity.CRITICAL, "test_t", "`x == x` is true."
    )
    [entry] = audit_tests_result(report([tautology], [])).findings
    assert entry.reason == "`x == x` is true."
    assert (
        entry.fix == "Compare the result with the exact expected value; for NaN use `math.isnan`."
    )
    assert entry.mutant_diff is None
