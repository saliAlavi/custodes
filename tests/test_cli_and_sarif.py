"""SPECS.md §9 Phase 5 gate: the ``custodes`` CLI, its SARIF output and the example workflow.

Every command runs the real application layer: real Z3 queries, the real
sandbox (:class:`~custodes.runtime.sandbox.SubprocessExecutor`) and the real
benchmark.  Most tests call the Typer app in-process with
:class:`typer.testing.CliRunner`; the Phase 5 end-to-end runs
(``custodes bench --evaluate-traps``, ``custodes audit``) start the installed
``custodes`` console script as a real subprocess.  The only test double is the
LLM spec generator behind the ``SpecGenerator`` protocol (``FakeGenerator``),
which CLAUDE.md allows.

Witnesses that a test relies on are checked independently: inputs against the
preconditions with the concrete evaluator, outputs against a Python
re-implementation of ``withdraw``.  No test pins which Z3 search path produced a
witness (ADR 0010).  The inputs are the demo files in ``examples/``.
"""

from __future__ import annotations

import contextlib
import doctest
import importlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner, Result

from custodes import __version__, cli
from custodes.bench.reward import (
    GATE_GENERATION_ERROR,
    GATE_UNSUPPORTED_SPEC,
    MAX_CANDIDATE_CLAUSES,
)
from custodes.bench.runner import load_suite, score_candidates
from custodes.bench.schema import BenchTask, ModelBenchReport, SpecSource, SuiteReport
from custodes.config import MAX_SEED, MAX_TIMEOUT_MS, AuditConfig
from custodes.errors import LLMUnavailableError
from custodes.ir.evaluator import PyValue, all_hold
from custodes.ir.parser import build_spec, parse_signature
from custodes.ir.schema import SpecIR
from custodes.llm.generator import INSTALL_HINT, GeneratedSpec, SpecGenerator
from custodes.reporting.models import (
    AuditReport,
    DisambiguationReport,
    EquivalenceReport,
    EquivalenceStatus,
    Finding,
    FindingKind,
    FunctionAudit,
    Severity,
    Verdict,
    Witness,
)
from custodes.reporting.terminal import render_audit

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = REPO_ROOT / "examples"
WITHDRAW = "examples/withdraw.py"
WEAK_WITHDRAW = "examples/weak_withdraw.py"
WITHDRAW_SMT = "examples/withdraw.smt2"
SARIF_SCHEMA = REPO_ROOT / "tests" / "fixtures" / "sarif" / "sarif-schema-2.1.0.json"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "custodes-example.yml"
CONSOLE_SCRIPT = Path(sys.executable).with_name("custodes")

ENV = {"COLUMNS": "200"}
"""Wide output, so rich does not wrap the lines the tests read."""

SUBPROCESS_TIMEOUT_S = 1800
"""Wall-clock limit for one CLI subprocess (the host may be heavily loaded)."""

BENCH_JOBS = min(6, len(os.sched_getaffinity(0)))
"""Worker processes for the end-to-end benchmark run (the host is shared: at most 6)."""

SIGNATURE = "def withdraw(balance: int, amount: int) -> int"
REQUIREMENT = "Withdraw amount from balance; refuse (return balance unchanged) if it exceeds it."
STRONG = (
    ["balance >= 0", "amount > 0"],
    [
        "result >= 0",
        "implies(amount <= balance, result == balance - amount)",
        "implies(amount > balance, result == balance)",
    ],
)
"""The contract of ``examples/withdraw.py``."""
STRONG_REWRITTEN = (
    ["amount > 0 and balance >= 0"],
    ["result == (balance - amount if amount <= balance else balance)"],
)
"""The same contract, written differently (equivalent to :data:`STRONG`)."""
WEAK = (["balance >= 0", "amount > 0"], ["result >= 0"])
"""The contract of ``examples/weak_withdraw.py``."""
VACUOUS = (["amount > 0 and amount < 0"], ["result == balance"])
"""No input satisfies the precondition."""

ABS_DIFF_TASK = "algorithms-03-abs-diff"
"""A cheap starter task (symbolic, about a second with its traps)."""

_CREDENTIAL_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_PROFILE",
    "ANTHROPIC_CONFIG_DIR",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_IDENTITY_TOKEN",
    "ANTHROPIC_IDENTITY_TOKEN_FILE",
    "ANTHROPIC_FEDERATION_RULE_ID",
    "ANTHROPIC_ORGANIZATION_ID",
    "ANTHROPIC_SERVICE_ACCOUNT_ID",
    "ANTHROPIC_WORKSPACE_ID",
    "OPENAI_API_KEY",
    "OPENAI_ADMIN_KEY",
    "OPENAI_BASE_URL",
)
"""Everything the LLM SDKs read credentials from."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def invoke(*args: str, env: Mapping[str, str] | None = None) -> Result:
    """Run ``custodes *args`` in-process; an unexpected exception fails the test."""
    return CliRunner().invoke(
        cli.app, list(args), env={**ENV, **(env or {})}, catch_exceptions=False
    )


def run_script(*args: str, cwd: Path = REPO_ROOT) -> subprocess.CompletedProcess[str]:
    """Run the installed ``custodes`` console script as a real subprocess."""
    return subprocess.run(
        [str(CONSOLE_SCRIPT), *args],
        cwd=cwd,
        env={**os.environ, **ENV},
        capture_output=True,
        text=True,
        check=False,
        timeout=SUBPROCESS_TIMEOUT_S,
    )


def assert_no_traceback(*texts: str) -> None:
    """User errors are reported as messages, never as Python tracebacks."""
    for text in texts:
        assert "Traceback" not in text, text


def verdict_and_report(text: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Split ``audit``/``bench`` JSON into its CI verdict and the report's own fields."""
    data: dict[str, Any] = json.loads(text)
    verdict = {"passed": data.pop("passed"), "failure_reasons": data.pop("failure_reasons")}
    return verdict, data


def line_of(path: str, needle: str) -> int:
    """1-based line of the first line of ``path`` (below the repository root) containing ``needle``."""
    for number, line in enumerate((REPO_ROOT / path).read_text().splitlines(), start=1):
        if needle in line:
            return number
    raise AssertionError(f"`{needle}` not in {path}")


def withdraw(balance: int, amount: int) -> int:
    """Python re-implementation of the examples' ``withdraw`` (independent of the engines)."""
    return balance - amount if amount <= balance else balance


def spec_of(clauses: tuple[list[str], list[str]]) -> SpecIR:
    """``withdraw``'s spec with the given ``(requires, ensures)``."""
    name, params, return_type = parse_signature(SIGNATURE)
    return build_spec(name, params, return_type, requires=clauses[0], ensures=clauses[1])


def accepts(clauses: tuple[list[str], list[str]], balance: int, amount: int) -> bool:
    """Whether the preconditions of ``clauses`` hold for the input (concrete evaluator)."""
    env: dict[str, PyValue] = {"balance": balance, "amount": amount}
    return all_hold(spec_of(clauses).preconditions, env)


def allows(clauses: tuple[list[str], list[str]], balance: int, amount: int, result: int) -> bool:
    """Whether the postconditions of ``clauses`` hold for the input and ``result``."""
    env: dict[str, PyValue] = {"balance": balance, "amount": amount, "result": result}
    return all_hold(spec_of(clauses).postconditions, env)


def generated(clauses: tuple[list[str], list[str]]) -> GeneratedSpec:
    """A well-formed generator sample with the given clauses."""
    requires, ensures = clauses
    return GeneratedSpec(
        requires=requires,
        ensures=ensures,
        raw=json.dumps({"requires": requires, "ensures": ensures}),
    )


@dataclass
class FakeGenerator:
    """A :class:`~custodes.llm.generator.SpecGenerator` that plays back fixed samples."""

    model: str
    samples: list[GeneratedSpec]
    calls: list[tuple[str, str, int]] = field(default_factory=list)
    failing_calls: set[int] = field(default_factory=set)
    """0-based numbers of the calls that fail as an API outage would (LLMUnavailableError)."""

    def generate(self, requirement: str, signature: str, n: int) -> list[GeneratedSpec]:
        """Record the request and return the first ``n`` samples."""
        self.calls.append((requirement, signature, n))
        if len(self.calls) - 1 in self.failing_calls:
            raise LLMUnavailableError("Anthropic API error 500 (Internal server error); try later.")
        assert n <= len(self.samples), f"asked for {n} samples, only {len(self.samples)} prepared"
        return self.samples[:n]


def install_generator(
    monkeypatch: pytest.MonkeyPatch, samples: Sequence[GeneratedSpec]
) -> tuple[FakeGenerator, list[str]]:
    """Make the CLI's ``generator_for`` return a :class:`FakeGenerator`; also record the models."""
    requested: list[str] = []
    fake = FakeGenerator(model="fake-model", samples=list(samples))

    def generator_for(model: str, *, api_key: str | None = None) -> SpecGenerator:
        requested.append(model)
        return fake

    monkeypatch.setattr(cli, "generator_for", generator_for)
    return fake, requested


def starter_task(task_id: str) -> BenchTask:
    """One task of the shipped starter suite."""
    return next(task for task in load_suite("starter") if task.task_id == task_id)


def write_suite(path: Path, tasks: Sequence[BenchTask]) -> Path:
    """Write ``tasks`` as a JSON Lines suite file."""
    path.write_text("".join(task.model_dump_json() + "\n" for task in tasks), encoding="utf-8")
    return path


@pytest.fixture
def in_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run from the repository root, so ``examples/...`` paths and SARIF URIs are relative."""
    monkeypatch.chdir(REPO_ROOT)


@pytest.fixture
def no_credentials(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No LLM credentials in the environment and no ``ant auth login`` profile on disk."""
    for name in _CREDENTIAL_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))


@pytest.fixture(scope="module")
def sarif_validator() -> jsonschema.Draft4Validator:
    """Validator for the vendored OASIS SARIF 2.1.0 schema (draft-04)."""
    schema = json.loads(SARIF_SCHEMA.read_text(encoding="utf-8"))
    jsonschema.Draft4Validator.check_schema(schema)
    return jsonschema.Draft4Validator(schema)


@pytest.fixture(scope="module")
def audit_schema() -> jsonschema.Draft202012Validator:
    """Validator for the JSON schema pydantic generates for :class:`AuditReport`."""
    schema = AuditReport.model_json_schema(mode="serialization")
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema)


# ---------------------------------------------------------------------------
# Global options
# ---------------------------------------------------------------------------


def test_version_flag_prints_the_package_version() -> None:
    result = invoke("--version")
    assert result.exit_code == 0
    assert result.stdout.strip() == f"custodes {__version__}"


def test_help_lists_every_command() -> None:
    result = invoke("--help")
    assert result.exit_code == 0
    for command in ("audit", "diff", "disambiguate", "bench", "mcp"):
        assert re.search(rf"^\s+{command}\s", result.stdout, re.MULTILINE), result.stdout


def test_help_states_what_each_exit_code_means() -> None:
    """It said "1 findings"; per ADR 0013 §1 exit 1 means that the gate failed.

    Warnings and INFO findings alone do not fail the gate (they exit 0).
    """
    result = invoke("--help")
    assert result.exit_code == 0
    text = " ".join(result.stdout.split())
    assert "Exit codes: 0 passed; 1 the gate failed" in text
    assert "2 usage, load or internal error" in text
    assert "1 findings" not in text


def test_json_output_survives_lone_surrogates_and_non_finite_floats() -> None:
    """Z3 string witnesses can hold lone surrogates and dynamic outputs can be ``nan``/``inf``:
    the JSON stays valid UTF-8 JSON (surrogates escaped, non-finite floats ``null``)."""
    witness = Witness(inputs={"s": "a\udc80b", "x": float("nan")}, outputs={"result": float("inf")})
    finding = Finding(
        kind=FindingKind.IMPL_VIOLATION,
        severity=Severity.CRITICAL,
        function="f",
        message="bad \u00fc",
        witness=witness,
    )
    report = AuditReport(version="0", functions=[FunctionAudit(function="f", findings=[finding])])
    text = cli._json_text(cli._with_verdict(report, report.passed, report.failure_reasons))
    text.encode("utf-8")  # no lone surrogate left in the text
    data = json.loads(text)
    (parsed,) = data["functions"][0]["findings"]
    assert parsed["witness"]["inputs"] == {"s": "a\udc80b", "x": None}
    assert parsed["witness"]["outputs"] == {"result": None}
    assert parsed["message"] == "bad \u00fc"
    assert data["passed"] is False
    clean = cli._json_text(cli._model_data(AuditReport(version="0", files=["\u00fc.py"])))
    assert "\u00fc.py" in clean  # non-ASCII is kept as text when it can be


def test_python_dash_m_runs_the_cli() -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "custodes.cli", "--version"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=SUBPROCESS_TIMEOUT_S,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == f"custodes {__version__}"


def test_cli_doctests_pass() -> None:
    failures, attempted = doctest.testmod(cli)
    assert attempted > 0
    assert failures == 0


_OFFLINE_PROBE = """\
import sys
for name in ("anthropic", "openai"):
    sys.modules[name] = None  # `import anthropic` / `import openai` now fail
from custodes.cli import main
main(sys.argv[1:])
"""


@pytest.mark.parametrize(
    ("args", "exit_code"),
    [
        (["audit", WITHDRAW], 0),
        (["audit", WEAK_WITHDRAW, "--format", "sarif"], 1),
        (["diff", WITHDRAW, WITHDRAW_SMT], 0),
    ],
)
def test_core_commands_work_offline_without_the_llm_packages_or_keys(
    args: list[str], exit_code: int
) -> None:
    env = {key: value for key, value in os.environ.items() if key not in _CREDENTIAL_ENV}
    completed = subprocess.run(
        [sys.executable, "-c", _OFFLINE_PROBE, *args],
        cwd=REPO_ROOT,
        env={**env, **ENV},
        capture_output=True,
        text=True,
        check=False,
        timeout=SUBPROCESS_TIMEOUT_S,
    )
    assert completed.returncode == exit_code, completed.stdout + completed.stderr
    assert_no_traceback(completed.stderr)


def test_importing_the_cli_loads_no_solver_server_or_llm_sdk() -> None:
    """``custodes --version``/``--help``/``mcp`` need neither Z3 nor the engines, and no
    command imports the optional LLM SDKs or the MCP server module before it runs."""
    probe = (
        "import json, sys\n"
        "import custodes.cli\n"
        "heavy = ('z3', 'anthropic', 'openai', 'mcp')\n"
        "loaded = sorted(m for m in sys.modules if m.partition('.')[0] in heavy\n"
        "                or m in ('custodes.api', 'custodes.mcp_server', 'custodes.engines'))\n"
        "print(json.dumps(loaded))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=SUBPROCESS_TIMEOUT_S,
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == []


# ---------------------------------------------------------------------------
# audit
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("in_repo")
def test_audit_of_the_clean_example_passes() -> None:
    result = invoke("audit", WITHDRAW)
    assert result.exit_code == 0, result.output
    out = result.stdout
    assert "Verdict: PASSED" in out
    assert "MKS 1.00 (8/8) meets the threshold 0.85" in out
    assert "Implementation: VERIFIED_PROVEN (symbolic)" in out
    assert f"withdraw  {WITHDRAW}:{line_of(WITHDRAW, 'def withdraw')}" in out
    assert "CRITICAL" not in out


@pytest.mark.usefixtures("in_repo")
def test_audit_of_the_weak_example_fails_with_a_genuine_weak_spec_witness() -> None:
    result = invoke("audit", WEAK_WITHDRAW)
    assert result.exit_code == 1, result.output
    out = result.stdout
    assert "Verdict: FAILED" in out
    assert "`withdraw`: mutation kill score 0.12 is below the minimum 0.85" in out
    header = out.index("WARNING  WEAK_SPEC  in `withdraw`")
    match = re.compile(
        r"witness: balance=(-?\d+), amount=(-?\d+) -> reference=(-?\d+), mutant=(-?\d+)"
    ).search(out, header)
    assert match is not None, out[header:]
    balance, amount, reference, mutant = (int(group) for group in match.groups())
    # The witness is a valid input on which a wrong implementation passes the weak contract.
    assert accepts(WEAK, balance, amount)
    assert reference == withdraw(balance, amount)
    assert mutant != reference
    assert allows(WEAK, balance, amount, mutant)
    assert not allows(STRONG, balance, amount, mutant)  # the full contract kills it


@pytest.mark.usefixtures("in_repo")
def test_audit_json_is_the_audit_report_plus_its_verdict(
    audit_schema: jsonschema.Draft202012Validator,
) -> None:
    result = invoke("audit", WITHDRAW, WEAK_WITHDRAW, "--format", "json")
    assert result.exit_code == 1, result.output
    verdict, data = verdict_and_report(result.stdout)
    audit_schema.validate(data)
    report = AuditReport.model_validate(data)
    assert verdict == {"passed": report.passed, "failure_reasons": report.failure_reasons}
    assert verdict["passed"] is False
    assert verdict["failure_reasons"] == [
        "`withdraw`: mutation kill score 0.12 is below the minimum 0.85"
    ]
    assert report.files == [WITHDRAW, WEAK_WITHDRAW]
    clean, weak = report.functions
    assert clean.location is not None
    assert clean.location.path == WITHDRAW
    assert clean.mutation is not None
    assert clean.mutation.mks == 1.0
    assert clean.verification is not None
    assert clean.verification.verified
    assert weak.mutation is not None
    assert weak.mutation.mks == 0.125
    assert FindingKind.WEAK_SPEC in {finding.kind for finding in weak.findings}
    assert report.min_mks == 0.85


@pytest.mark.usefixtures("in_repo")
def test_audit_sarif_output_validates_and_points_at_the_right_lines(
    tmp_path: Path, sarif_validator: jsonschema.Draft4Validator
) -> None:
    target = tmp_path / "f.sarif"
    result = invoke(
        "audit", WITHDRAW, WEAK_WITHDRAW, WITHDRAW_SMT, "--format", "sarif", "--output", str(target)
    )
    assert result.exit_code == 1, result.output
    lines = result.stdout.splitlines()
    assert len(lines) == 1, result.stdout  # a one-line summary
    assert "FAILED" in lines[0]
    assert f"SARIF report written to {target}" in lines[0]
    log = json.loads(target.read_text(encoding="utf-8"))
    sarif_validator.validate(log)
    (run,) = log["runs"]
    assert run["tool"]["driver"]["name"] == "Custodes"
    assert run["properties"]["custodes"]["passed"] is False
    located = {
        (
            result["ruleId"],
            location["physicalLocation"]["artifactLocation"]["uri"],
            location["physicalLocation"]["region"]["startLine"],
        )
        for result in run["results"]
        for location in result["locations"]
    }
    for location in (loc for res in run["results"] for loc in res["locations"]):
        assert location["physicalLocation"]["artifactLocation"]["uriBaseId"] == "%SRCROOT%"
    weak_def = line_of(WEAK_WITHDRAW, "def withdraw")
    assert located == {
        ("REDUNDANT_CLAUSE", WITHDRAW, line_of(WITHDRAW, '@ensures("result >= 0")')),
        ("UNDERSPECIFIED_OUTPUT", WEAK_WITHDRAW, weak_def),
        ("WEAK_SPEC", WEAK_WITHDRAW, weak_def),
        ("REDUNDANT_CLAUSE", WITHDRAW_SMT, line_of(WITHDRAW_SMT, ":named post_nonneg")),
    }
    levels = {result["ruleId"]: result["level"] for result in run["results"]}
    assert levels["WEAK_SPEC"] == "warning"
    weak_spec = next(result for result in run["results"] if result["ruleId"] == "WEAK_SPEC")
    assert "Witness: balance=" in weak_spec["message"]["text"]


@pytest.mark.usefixtures("in_repo")
def test_audit_of_the_smtlib_example_checks_the_spec_alone() -> None:
    terminal = invoke("audit", WITHDRAW_SMT)
    assert terminal.exit_code == 0, terminal.output
    assert "Verdict: PASSED" in terminal.stdout
    assert "Implementation: NOT_APPLICABLE" in terminal.stdout
    result = invoke("audit", WITHDRAW_SMT, "--format", "json")
    assert result.exit_code == 0, result.output
    verdict, data = verdict_and_report(result.stdout)
    assert verdict == {"passed": True, "failure_reasons": []}
    (function,) = AuditReport.model_validate(data).functions
    assert function.function == "withdraw"
    assert function.preconditions == ["(>= balance 0)", "(> amount 0)"]
    assert function.mutation is None  # no implementation to mutate
    assert function.verification is not None
    assert function.verification.status.value == "not_applicable"
    assert [finding.kind for finding in function.findings] == [FindingKind.REDUNDANT_CLAUSE]


@pytest.mark.usefixtures("in_repo")
def test_audit_of_a_directory_audits_every_supported_file_in_sorted_order() -> None:
    result = invoke("audit", "examples", "--format", "json")
    assert result.exit_code == 1, result.output  # weak_withdraw.py fails the gate
    verdict, data = verdict_and_report(result.stdout)
    report = AuditReport.model_validate(data)
    assert report.files == [WEAK_WITHDRAW, WITHDRAW, WITHDRAW_SMT]
    assert [fn.location.path if fn.location else None for fn in report.functions] == report.files
    assert verdict["failure_reasons"] == [
        "`withdraw`: mutation kill score 0.12 is below the minimum 0.85"
    ]
    assert report.errors == []


@pytest.mark.usefixtures("in_repo")
def test_audit_options_reach_the_engines() -> None:
    result = invoke(
        "audit",
        WEAK_WITHDRAW,
        "--format",
        "json",
        "--min-mks",
        "0.1",
        "--max-mutants",
        "3",
        "--samples",
        "20",
        "--seed",
        "7",
        "--timeout-ms",
        "20000",
    )
    assert result.exit_code == 0, result.output  # MKS 1/3 or more is above 0.1
    verdict, data = verdict_and_report(result.stdout)
    report = AuditReport.model_validate(data)
    assert verdict["passed"] is True
    assert report.min_mks == 0.1
    (function,) = report.functions
    assert function.mutation is not None
    assert function.mutation.threshold == 0.1
    assert function.mutation.evaluated <= 3
    assert FindingKind.WEAK_SPEC not in {finding.kind for finding in function.findings}


@pytest.mark.usefixtures("in_repo")
@pytest.mark.parametrize(
    ("output_format", "kind"), [("terminal", "text"), ("json", "JSON"), ("sarif", "SARIF")]
)
def test_audit_output_file_gets_the_report_and_stdout_a_one_line_summary(
    tmp_path: Path, output_format: str, kind: str
) -> None:
    target = tmp_path / f"report.{output_format}"
    result = invoke("audit", WITHDRAW, "--format", output_format, "--output", str(target))
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == [
        f"Custodes {__version__}: PASSED; 1 function in 1 file; findings: 0 critical, "
        f"1 warning, 0 info; {kind} report written to {target}"
    ]
    text = target.read_text(encoding="utf-8")
    if output_format == "terminal":
        assert "Verdict: PASSED" in text
        assert "\x1b[" not in text  # plain text, no colour codes
    elif output_format == "json":
        verdict, data = verdict_and_report(text)
        assert verdict["passed"] is True
        assert AuditReport.model_validate(data).files == [WITHDRAW]
    else:
        assert json.loads(text)["version"] == "2.1.0"


@pytest.mark.usefixtures("in_repo")
def test_audit_of_only_a_missing_path_audits_nothing_and_exits_2() -> None:
    """ADR 0013 §2: a missing file is a CRITICAL UNSUPPORTED_SPEC finding; nothing loaded: 2."""
    result = invoke("audit", "examples/does_not_exist.py", "--format", "json")
    assert result.exit_code == 2, result.output
    report = AuditReport.model_validate(verdict_and_report(result.stdout)[1])
    [error] = report.errors
    assert (error.kind, error.severity) == (FindingKind.UNSUPPORTED_SPEC, Severity.CRITICAL)
    assert "no such file or directory: `examples/does_not_exist.py`" in error.message
    assert "nothing was audited" in result.stderr
    assert_no_traceback(result.output)


@pytest.mark.usefixtures("in_repo")
def test_a_missing_path_next_to_a_good_one_is_a_finding_and_the_rest_is_audited() -> None:
    """G08: Typer used to reject the whole command (exit 2) before auditing withdraw.py."""
    result = invoke("audit", WITHDRAW, "examples/does_not_exist.py", "--format", "json")
    assert result.exit_code == 1, result.output
    verdict, data = verdict_and_report(result.stdout)
    report = AuditReport.model_validate(data)
    assert [fn.function for fn in report.functions] == ["withdraw"]
    [error] = report.errors
    assert (error.kind, error.severity) == (FindingKind.UNSUPPORTED_SPEC, Severity.CRITICAL)
    assert "does_not_exist.py" in error.message
    assert verdict["passed"] is False
    assert any("does_not_exist.py" in reason for reason in verdict["failure_reasons"])
    assert_no_traceback(result.output)


@pytest.mark.parametrize(
    ("name", "content", "message"),
    [
        ("notes.txt", "not a spec\n", "no spec adapter"),
        (
            "broken.py",
            'from custodes import requires\n\n@requires("x >")\ndef f(x: int) -> int:\n'
            "    return x\n",
            "invalid requires clause",
        ),
    ],
)
def test_audit_where_nothing_loads_exits_2(
    tmp_path: Path, name: str, content: str, message: str
) -> None:
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    result = invoke("audit", str(path))
    assert result.exit_code == 2, result.output
    assert message in result.stdout  # the report lists the load error
    assert "error: nothing was audited: 1 load error (listed in the report)" in result.stderr
    assert_no_traceback(result.output)


@pytest.mark.usefixtures("in_repo")
def test_audit_of_a_function_name_that_matches_nothing_exits_2() -> None:
    result = invoke("audit", WITHDRAW, "--fn", "deposit", "--format", "json")
    assert result.exit_code == 2, result.output
    _verdict, data = verdict_and_report(result.stdout)
    (error,) = AuditReport.model_validate(data).errors
    assert error.message == f"no spec'd function `deposit` in {WITHDRAW}"
    assert "error: nothing was audited: 1 load error" in result.stderr


def test_audit_with_some_inputs_unloadable_still_audits_the_rest(tmp_path: Path) -> None:
    (tmp_path / "withdraw.py").write_text((EXAMPLES / "withdraw.py").read_text(), "utf-8")
    (tmp_path / "broken.py").write_text("def f(:\n", "utf-8")
    result = invoke("audit", str(tmp_path), "--format", "json")
    assert result.exit_code == 1, result.output  # the load error is CRITICAL
    verdict, data = verdict_and_report(result.stdout)
    report = AuditReport.model_validate(data)
    assert [fn.function for fn in report.functions] == ["withdraw"]
    assert [error.function for error in report.errors] == ["<file>"]
    assert len(verdict["failure_reasons"]) == 1
    assert "broken.py" in verdict["failure_reasons"][0]


@pytest.mark.usefixtures("in_repo")
@pytest.mark.parametrize(
    "options",
    [
        ["--min-mks", "1.5"],
        ["--timeout-ms", "0"],
        ["--samples", "0"],
        ["--format", "xml"],
        ["--output", "examples"],  # a directory
        ["--max-mutants", "0"],  # would evaluate no mutant and skip the MKS gate (review F4)
        ["--timeout-ms", str(MAX_TIMEOUT_MS + 1)],  # Z3 wraps it modulo 2**32 (review F6)
        ["--seed", "-1"],  # Z3 ignores a seed outside 0..2**32-1 (review F6)
        ["--seed", str(MAX_SEED + 1)],
    ],
)
def test_audit_rejects_invalid_options(options: list[str]) -> None:
    result = invoke("audit", WITHDRAW, *options)
    assert result.exit_code == 2, result.output
    assert "Invalid value" in result.stderr
    assert_no_traceback(result.output)


# ---------------------------------------------------------------------------
# diff
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("in_repo")
def test_diff_of_equivalent_specs_exits_0() -> None:
    """The Python contract and its SMT-LIB2 translation are proved equivalent."""
    result = invoke("diff", WITHDRAW, WITHDRAW_SMT)
    assert result.exit_code == 0, result.output
    assert "Verdict: EQUIVALENT" in result.stdout
    assert "disagreement found" not in result.stdout


@pytest.mark.usefixtures("in_repo")
def test_diff_of_inequivalent_specs_prints_a_genuine_witness() -> None:
    result = invoke("diff", WITHDRAW, WEAK_WITHDRAW)
    assert result.exit_code == 1, result.output
    out = result.stdout
    assert "Verdict: INEQUIVALENT" in out
    section = out[out.index("Postcondition disagreement") :]
    inputs = re.search(r"input: balance=(-?\d+), amount=(-?\d+)", section)
    output = re.search(r"output: result=(-?\d+)", section)
    assert inputs is not None, section
    assert output is not None, section
    balance, amount = int(inputs.group(1)), int(inputs.group(2))
    candidate = int(output.group(1))
    assert "spec A (`withdraw`): FORBIDS" in section
    assert "spec B (`withdraw`): ALLOWS" in section
    # Both specs accept the input; the weak spec allows the output, the full one forbids it.
    assert accepts(STRONG, balance, amount)
    assert accepts(WEAK, balance, amount)
    assert allows(WEAK, balance, amount, candidate)
    assert not allows(STRONG, balance, amount, candidate)
    assert candidate != withdraw(balance, amount)


@pytest.mark.usefixtures("in_repo")
def test_diff_json_is_the_equivalence_report() -> None:
    result = invoke("diff", WEAK_WITHDRAW, WITHDRAW, "--format", "json", "--timeout-ms", "20000")
    assert result.exit_code == 1, result.output
    report = EquivalenceReport.model_validate(json.loads(result.stdout))
    assert report.status is EquivalenceStatus.INEQUIVALENT
    assert report.precondition_disagreement is None
    disagreement = report.postcondition_disagreement
    assert disagreement is not None
    assert (disagreement.spec_a_verdict, disagreement.spec_b_verdict) == (
        Verdict.ALLOWS,
        Verdict.FORBIDS,
    )
    balance, amount = disagreement.inputs["balance"], disagreement.inputs["amount"]
    candidate = disagreement.candidate_output
    assert isinstance(balance, int)
    assert isinstance(amount, int)
    assert isinstance(candidate, int)
    assert allows(WEAK, balance, amount, candidate)
    assert not allows(STRONG, balance, amount, candidate)


@pytest.mark.parametrize(
    ("file_b", "options", "message"),
    [
        (
            "two.py",
            [],
            "must contain exactly one spec'd function when no function name is given",
        ),
        ("two.py", ["--fn", "deposit"], "no spec'd function `deposit`"),
        ("one_param.py", [], "takes 2 parameters but"),
        ("notes.txt", [], "no spec adapter"),
    ],
)
def test_diff_errors_exit_2_with_a_message(
    tmp_path: Path, file_b: str, options: list[str], message: str
) -> None:
    (tmp_path / "two.py").write_text(
        "from custodes import ensures\n\n"
        '@ensures("result == x")\ndef f(x: int) -> int:\n    return x\n\n'
        '@ensures("result == x")\ndef g(x: int) -> int:\n    return x\n',
        "utf-8",
    )
    (tmp_path / "one_param.py").write_text(
        'from custodes import ensures\n\n@ensures("result == x")\ndef withdraw(x: int) -> int:\n'
        "    return x\n",
        "utf-8",
    )
    (tmp_path / "notes.txt").write_text("hello\n", "utf-8")
    result = invoke("diff", str(EXAMPLES / "withdraw.py"), str(tmp_path / file_b), *options)
    assert result.exit_code == 2, result.output
    assert result.stderr.startswith("error: "), result.stderr
    assert message in result.stderr
    assert result.stdout == ""
    assert_no_traceback(result.output)


# ---------------------------------------------------------------------------
# disambiguate
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("no_credentials")
@pytest.mark.parametrize(
    ("model", "hints"),
    [
        ("claude-opus-5-5", ("ANTHROPIC_API_KEY", INSTALL_HINT)),
        ("gpt-5", ("OPENAI_API_KEY", INSTALL_HINT)),
    ],
)
def test_disambiguate_without_an_api_key_exits_2_with_a_clear_message(
    model: str, hints: tuple[str, ...]
) -> None:
    result = invoke("disambiguate", "--req", REQUIREMENT, "--sig", SIGNATURE, "--model", model)
    assert result.exit_code == 2, result.output
    assert result.stderr.startswith("error: "), result.stderr
    assert any(hint in result.stderr for hint in hints), result.stderr
    assert result.stdout == ""
    assert_no_traceback(result.output)


def test_disambiguate_without_the_llm_packages_names_the_extra(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setitem(sys.modules, "anthropic", None)  # `import anthropic` now fails
    result = invoke("disambiguate", "--req", REQUIREMENT, "--sig", SIGNATURE)
    assert result.exit_code == 2, result.output
    assert INSTALL_HINT in " ".join(result.stderr.split())  # rich may wrap the line
    assert_no_traceback(result.output)


def test_disambiguate_clusters_the_generated_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, requested = install_generator(
        monkeypatch, [generated(c) for c in (STRONG, STRONG_REWRITTEN, WEAK, VACUOUS)]
    )
    result = invoke(
        "disambiguate", "--req", REQUIREMENT, "--sig", SIGNATURE, "--samples", "4", "--model", "m1"
    )
    assert result.exit_code == 1, result.output  # the candidates disagree
    assert requested == ["m1"]
    assert fake.calls == [(REQUIREMENT, SIGNATURE, 4)]
    out = result.stdout
    assert "Candidates (4 generated: 3 valid, 1 invalid)" in out
    assert "#3 invalid: VACUOUS_PRECONDITION" in out
    assert "cluster 0: candidates #0, #1" in out
    assert "cluster 1: candidates #2" in out
    question = re.search(
        r"When balance=(-?\d+) and amount=(-?\d+), should result=(-?\d+) be allowed\?", out
    )
    assert question is not None, out
    balance, amount, candidate = (int(group) for group in question.groups())
    assert allows(WEAK, balance, amount, candidate) != allows(STRONG, balance, amount, candidate)


def test_disambiguate_json_is_the_disambiguation_report(monkeypatch: pytest.MonkeyPatch) -> None:
    install_generator(monkeypatch, [generated(c) for c in (STRONG, WEAK, VACUOUS)])
    result = invoke(
        "disambiguate", "--req", REQUIREMENT, "--sig", SIGNATURE, "--samples", "3", "-f", "json"
    )
    assert result.exit_code == 1, result.output
    report = DisambiguationReport.model_validate(json.loads(result.stdout))
    assert report.model == "fake-model"
    assert [candidate.valid for candidate in report.candidates] == [True, True, False]
    assert report.candidates[2].rejection_reason == "VACUOUS_PRECONDITION"
    assert report.clustering is not None
    assert report.clustering.clusters == [[0], [1]]
    assert len(report.clustering.questions) == 1


def test_disambiguate_exits_0_when_every_valid_candidate_agrees(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_generator(monkeypatch, [generated(STRONG), generated(STRONG_REWRITTEN)])
    result = invoke("disambiguate", "--req", REQUIREMENT, "--sig", SIGNATURE, "--samples", "2")
    assert result.exit_code == 0, result.output
    assert "Clusters (1)" in result.stdout
    assert "cluster 0: candidates #0, #1" in result.stdout


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["--samples", "0"], "Invalid value for '--samples'"),
        (["--sig", "def withdraw(balance, amount) -> int"], "error: "),
    ],
)
def test_disambiguate_rejects_bad_input_with_exit_2(
    monkeypatch: pytest.MonkeyPatch, options: list[str], message: str
) -> None:
    install_generator(monkeypatch, [generated(STRONG)])
    args = ["disambiguate", "--req", REQUIREMENT, "--sig", SIGNATURE, *options]
    result = invoke(*args)
    assert result.exit_code == 2, result.output
    assert message in result.stderr
    assert_no_traceback(result.output)


# ---------------------------------------------------------------------------
# bench
# ---------------------------------------------------------------------------


@pytest.mark.slow
def test_bench_evaluate_traps_passes_the_starter_suite_end_to_end() -> None:
    """The Phase 5 gate: ``custodes bench --evaluate-traps`` through the console script
    (``--jobs > 1``: a spawn process pool, one fresh interpreter per task)."""
    tasks = load_suite("starter")
    traps = sum(len(task.traps) for task in tasks)
    completed = run_script("bench", "--evaluate-traps", "--jobs", str(BENCH_JOBS))
    assert completed.returncode == 0, completed.stdout[-6000:] + completed.stderr[-6000:]
    out = completed.stdout
    assert len(tasks) == 25
    assert "Gold pass rate: 100.0% (25/25 gold specs scored 1.0)" in out
    assert f"Trap catch rate: 100.0% ({traps}/{traps} traps caught)" in out
    assert "Verdict: PASS" in out
    assert "MISSED" not in out
    for task in tasks:
        assert task.task_id in out


def test_bench_json_on_a_suite_file(tmp_path: Path) -> None:
    suite = write_suite(tmp_path / "one.jsonl", [starter_task(ABS_DIFF_TASK)])
    result = invoke(
        "bench", "--suite", str(suite), "--evaluate-traps", "--format", "json", "--jobs", "1"
    )
    assert result.exit_code == 0, result.output
    verdict, data = verdict_and_report(result.stdout)
    report = SuiteReport.model_validate(data)
    assert verdict == {"passed": True, "failure_reasons": []}
    assert report.suite == "one"
    assert report.evaluate_traps
    (task,) = report.tasks
    assert task.task_id == ABS_DIFF_TASK
    assert task.gold is not None
    assert task.gold.total_reward == 1.0
    assert report.traps_total == 3
    assert report.traps_caught == 3


def test_bench_with_a_gold_spec_below_one_exits_1_with_the_reason(tmp_path: Path) -> None:
    task = starter_task(ABS_DIFF_TASK)
    weak_gold = task.model_copy(
        update={"gold_spec": SpecSource(requires=[], ensures=["result >= 0"])}
    )
    suite = write_suite(tmp_path / "weak.jsonl", [BenchTask.model_validate(weak_gold.model_dump())])
    result = invoke("bench", "--suite", str(suite), "--jobs", "1")
    assert result.exit_code == 1, result.output
    out = result.stdout
    assert "Verdict: FAIL" in out
    assert re.search(rf"`{ABS_DIFF_TASK}`: the gold spec scored 0\.\d+, not 1\.0", out), out


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["--suite", "no-such-suite"], "unknown benchmark suite 'no-such-suite'"),
        (["--suite", "missing/suite.jsonl"], "cannot read benchmark suite"),
        (["--samples", "3"], "--samples needs --model"),
        (["--model", "claude-opus-5-5", "--evaluate-traps"], "cannot be combined with --model"),
        (["--jobs", "0"], "Invalid value for '--jobs'"),
        (["--timeout-ms", str(MAX_TIMEOUT_MS + 1)], "Invalid value for '--timeout-ms'"),
    ],
)
def test_bench_usage_and_load_errors_exit_2(options: list[str], message: str) -> None:
    result = invoke("bench", *options)
    assert result.exit_code == 2, result.output
    assert message in result.stderr
    assert_no_traceback(result.output)


def test_an_unknown_suite_lists_the_names_bench_accepts() -> None:
    """The shipped suites are `regression` and `starter` (file `starter_25.jsonl`); the error
    must not suggest the file stem as the name (implementer report)."""
    result = invoke("bench", "--suite", "no-such-suite")
    assert result.exit_code == 2, result.output
    assert "(available: regression, starter)" in result.stderr


def test_bench_with_an_empty_suite_file_exits_2(tmp_path: Path) -> None:
    suite = tmp_path / "empty.jsonl"
    suite.write_text("\n", "utf-8")
    result = invoke("bench", "--suite", str(suite))
    assert result.exit_code == 2, result.output
    assert "has no tasks" in result.stderr


@pytest.mark.usefixtures("no_credentials")
def test_bench_with_a_model_but_no_api_key_exits_2() -> None:
    result = invoke("bench", "--model", "claude-opus-5-5", "--samples", "2")
    assert result.exit_code == 2, result.output
    assert "ANTHROPIC_API_KEY" in result.stderr or "uv sync --extra llm" in result.stderr
    assert_no_traceback(result.output)


ABS_DIFF_CANDIDATES = [
    GeneratedSpec(
        requires=[], ensures=["result >= 0", "result == a - b or result == b - a"], raw="gold"
    ),
    GeneratedSpec(requires=[], ensures=["result == abs(a - b) + 1"], raw="fencepost"),
    GeneratedSpec(requires=[], ensures=[], raw="I cannot help", error="no JSON object"),
    GeneratedSpec(requires=[], ensures=["result =="], raw="truncated"),
]
"""Candidates for the abs-diff task: the gold spec, an inequivalent one, an unusable sample
and one that does not parse."""


@pytest.mark.parametrize("jobs", ["1", "2"])
def test_bench_with_a_model_scores_the_generated_candidates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, jobs: str
) -> None:
    """``--jobs 2`` scores the two tasks in a spawn process pool (fresh interpreters)."""
    task = starter_task(ABS_DIFF_TASK)
    suite = write_suite(tmp_path / "abs.jsonl", [task, task.model_copy(update={"task_id": "copy"})])
    fake, requested = install_generator(monkeypatch, ABS_DIFF_CANDIDATES)
    result = invoke(
        "bench", "--suite", str(suite), "--model", "m2", "--samples", "4", "-f", "json", "-j", jobs
    )
    assert result.exit_code == 0, result.output
    assert requested == ["m2"]
    assert fake.calls == [(task.requirement_nl, task.signature.text(), 4)] * 2
    report = ModelBenchReport.model_validate_json(result.stdout)
    assert (report.suite, report.model, report.samples) == ("abs", "fake-model", 4)
    for scored in report.tasks:
        assert scored.error is None
        gold, fencepost, unusable, unparsable = (c.reward for c in scored.candidates)
        assert gold.total_reward == 1.0
        assert fencepost.validity_gate_passed
        assert fencepost.total_reward < 0.85
        assert (unusable.total_reward, unusable.gate_failure) == (0.0, GATE_GENERATION_ERROR)
        assert (unparsable.total_reward, unparsable.gate_failure) == (0.0, "SPEC_PARSE_ERROR")
        assert scored.candidates[2].generation_error == "no JSON object"
        assert scored.mean_reward == pytest.approx((1.0 + fencepost.total_reward) / 4)
    assert report.tasks[0].candidates == report.tasks[1].candidates
    assert report.mean_reward == pytest.approx(report.tasks[0].mean_reward)
    assert report.domain_mean_reward == {"algorithms": pytest.approx(report.mean_reward)}


def test_bench_with_a_model_renders_the_rewards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    suite = write_suite(tmp_path / "abs.jsonl", [starter_task(ABS_DIFF_TASK)])
    install_generator(monkeypatch, ABS_DIFF_CANDIDATES[:2])
    result = invoke("bench", "--suite", str(suite), "--model", "m", "--samples", "2", "-j", "1")
    assert result.exit_code == 0, result.output
    out = result.stdout
    assert "with model `fake-model`: 1 task, 2 candidates each" in out
    assert "#0 1.0000" in out
    assert re.search(r"Mean candidate reward: 0\.\d{4}", out), out


# ---------------------------------------------------------------------------
# mcp
# ---------------------------------------------------------------------------


def test_mcp_without_the_server_module_exits_2_with_a_clear_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, cli.MCP_SERVER_MODULE, None)  # the import now fails
    result = invoke("mcp")
    assert result.exit_code == 2, result.output
    assert result.stderr.startswith("error: the MCP server is not available"), result.stderr
    assert result.stdout == ""  # stdout belongs to the MCP protocol
    assert_no_traceback(result.output)


def test_mcp_entry_point_is_the_server_modules_main() -> None:
    if not (REPO_ROOT / "src" / "custodes" / "mcp_server.py").exists():
        pytest.skip("custodes.mcp_server is not part of the tree yet (Phase 6)")
    server = importlib.import_module(cli.MCP_SERVER_MODULE)
    assert cli.mcp_entry_point() is server.main


# ---------------------------------------------------------------------------
# The installed console script
# ---------------------------------------------------------------------------


def test_console_script_audits_the_examples() -> None:
    assert CONSOLE_SCRIPT.exists(), f"the console script is not installed: {CONSOLE_SCRIPT}"
    clean = run_script("audit", WITHDRAW)
    assert clean.returncode == 0, clean.stdout + clean.stderr
    assert "Verdict: PASSED" in clean.stdout
    assert "MKS 1.00" in clean.stdout
    weak = run_script("audit", WEAK_WITHDRAW, "--format", "json")
    assert weak.returncode == 1, weak.stdout + weak.stderr
    verdict, data = verdict_and_report(weak.stdout)
    assert verdict["passed"] is False
    assert FindingKind.WEAK_SPEC in {
        finding.kind for fn in AuditReport.model_validate(data).functions for finding in fn.findings
    }


def test_console_script_reports_user_errors_without_a_traceback() -> None:
    completed = run_script("diff", WITHDRAW, "README.md")
    assert completed.returncode == 2
    assert completed.stderr.startswith("error: no spec adapter"), completed.stderr
    assert_no_traceback(completed.stdout, completed.stderr)


# ---------------------------------------------------------------------------
# The example GitHub workflow
# ---------------------------------------------------------------------------


def _workflow() -> dict[Any, Any]:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _step_index(steps: list[dict[str, Any]], predicate: Any) -> int:
    matches = [index for index, step in enumerate(steps) if predicate(step)]
    assert len(matches) == 1, steps
    return matches[0]


def _audit_command(run: str) -> list[str]:
    """The ``custodes audit ...`` command (after ``uv run``) in a step's script."""
    for line in run.replace("\\\n", " ").splitlines():  # join backslash continuations
        words = shlex.split(line, comments=True)
        if "custodes" in words and "audit" in words:
            start = words.index("custodes")
            end = words.index("||") if "||" in words else len(words)
            return words[start:end]
    raise AssertionError(f"no `custodes audit` command in:\n{run}")


USES = re.compile(r"^[ \t-]*uses: ([\w.-]+/[\w./-]+)@(\S+)", re.MULTILINE)
"""A ``uses: owner/repo[/path]@ref`` line of a workflow or action file (not a comment)."""


def _pinned_commit(action: str) -> str:
    """The one commit that ``action.yml`` and every workflow pin ``action`` to."""
    files = [REPO_ROOT / "action.yml", *sorted(WORKFLOW.parent.glob("*.yml"))]
    refs = {
        ref
        for path in files
        for name, ref in re.findall(USES, path.read_text("utf-8"))
        if name == action
    }
    assert len(refs) == 1, f"{action} is pinned to {sorted(refs)}"
    (ref,) = refs
    assert re.fullmatch(r"[0-9a-f]{40}", ref), f"{action}@{ref} is not pinned to a commit SHA"
    return ref


def test_every_action_is_pinned_to_one_commit_in_all_workflows() -> None:
    """A Dependabot update changes every pin of an action at once, or the pins disagree."""
    files = [REPO_ROOT / "action.yml", *sorted(WORKFLOW.parent.glob("*.yml"))]
    actions = {name for path in files for name, _ in re.findall(USES, path.read_text("utf-8"))}
    assert {
        "actions/checkout",
        "astral-sh/setup-uv",
        "github/codeql-action/upload-sarif",
    } <= actions
    for action in actions:
        _pinned_commit(action)


def _without_comment_lines(text: str) -> str:
    return "\n".join(line for line in text.split("\n") if not line.lstrip().startswith("#")).strip(
        "\n"
    )


def _yaml_block_after(document: str, lead: str) -> str:
    text = (REPO_ROOT / document).read_text(encoding="utf-8")
    start = text.index(lead + "\n\n```yaml\n") + len(lead) + len("\n\n```yaml\n")
    return text[start : text.index("\n```", start)]


def test_the_documented_copy_of_the_example_workflow_matches_it() -> None:
    """The reference lists the workflow without its comments.

    A Dependabot update of an action changes only the workflow files, so this test
    fails until the document is updated in the same pull request.
    """
    workflow = _without_comment_lines(WORKFLOW.read_text(encoding="utf-8"))
    assert (
        _yaml_block_after(
            "docs/REFERENCE.md",
            "same steps out without the action, so you can adapt them to other setups. Without its comments,\nit is:",
        )
        == workflow
    )


@pytest.mark.parametrize("name", ["custodes.yml", "custodes-tests.yml"])
def test_the_workflows_users_copy_pin_the_checkout_that_this_repository_uses(name: str) -> None:
    """The README and the manual show these files (``tests/test_manual.py`` compares them)."""
    text = (REPO_ROOT / "docs" / "examples" / "ci" / name).read_text(encoding="utf-8")
    assert "actions/checkout@" + _pinned_commit("actions/checkout") in text
    steps = [step for job in yaml.safe_load(text)["jobs"].values() for step in job["steps"]]
    for action in (step["uses"] for step in steps if "uses" in step):
        name_, _, ref = action.partition("@")
        pinned = re.fullmatch(r"[0-9a-f]{40}", ref)
        assert pinned or name_ == "saliAlavi/custodes", action


def test_example_workflow_uploads_sarif_and_fails_on_the_audit_exit_code() -> None:
    workflow = _workflow()
    triggers = workflow.get("on", workflow.get(True))  # YAML 1.1 reads a bare `on` as True
    assert isinstance(triggers, dict)
    assert {"push", "pull_request"} <= set(triggers)
    assert workflow["permissions"] == {"contents": "read", "security-events": "write"}
    (job,) = workflow["jobs"].values()
    steps: list[dict[str, Any]] = job["steps"]
    checkout = _step_index(steps, lambda s: str(s.get("uses", "")).startswith("actions/checkout@"))
    setup_uv = _step_index(
        steps, lambda s: str(s.get("uses", "")).startswith("astral-sh/setup-uv@")
    )
    # Only the core is installed: no dev group, no [llm] extra (the audit runs offline).
    install = _step_index(steps, lambda s: s.get("run", "").strip() == "uv sync --no-dev")
    audit = _step_index(steps, lambda s: s.get("id") == "custodes")
    # Pinned to the commit SHAs that action.yml and ci.yml use (resolved from the releases'
    # tags with `git ls-remote` on 2026-12-20); Dependabot proposes updates to all of them.
    assert steps[checkout]["uses"] == "actions/checkout@" + _pinned_commit("actions/checkout")
    assert steps[checkout]["with"] == {"persist-credentials": False}
    upload_sarif = "github/codeql-action/upload-sarif"
    upload = _step_index(
        steps, lambda s: s.get("uses") == f"{upload_sarif}@{_pinned_commit(upload_sarif)}"
    )
    fail = _step_index(steps, lambda s: "steps.custodes.outcome" in str(s.get("if", "")))
    assert checkout < setup_uv < install < audit < upload < fail == len(steps) - 1
    audit_step = steps[audit]
    assert audit_step["continue-on-error"] is True
    command = _audit_command(audit_step["run"])
    assert command == [
        "custodes",
        "audit",
        WITHDRAW,
        WITHDRAW_SMT,
        "--format",
        "sarif",
        "--output",
        "custodes.sarif",
    ]
    assert "exit_code=" in audit_step["run"]
    assert "GITHUB_OUTPUT" in audit_step["run"]
    upload_step = steps[upload]
    assert upload_step["with"]["sarif_file"] == command[command.index("--output") + 1]
    assert "always()" in upload_step["if"]  # uploads even though the audit step failed
    fail_step = steps[fail]
    assert "steps.custodes.outputs.exit_code" in fail_step["env"]["EXIT_CODE"]
    assert 'exit "${EXIT_CODE:-1}"' in fail_step["run"]


def test_example_workflow_audit_command_works_on_this_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sarif_validator: jsonschema.Draft4Validator
) -> None:
    """The workflow's audit runs offline from a checkout (here: this repository)."""
    workflow = _workflow()
    (job,) = workflow["jobs"].values()
    audit_step = next(step for step in job["steps"] if step.get("id") == "custodes")
    command = _audit_command(audit_step["run"])
    target = tmp_path / command[command.index("--output") + 1]
    args = [*command[1 : command.index("--output") + 1], str(target)]
    monkeypatch.chdir(REPO_ROOT)
    for name in _CREDENTIAL_ENV:
        monkeypatch.delenv(name, raising=False)
    result = invoke(*args)
    assert result.exit_code == 0, result.output
    log = json.loads(target.read_text(encoding="utf-8"))
    sarif_validator.validate(log)
    (run,) = log["runs"]
    assert run["properties"]["custodes"]["passed"] is True
    # The example demonstrates real annotations (review F5: auditing `src`, which has no
    # spec'd function, uploaded an empty log): the redundant-clause warnings of both files.
    located = {
        (
            result["ruleId"],
            result["level"],
            result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"],
        )
        for result in run["results"]
    }
    assert located == {
        ("REDUNDANT_CLAUSE", "warning", WITHDRAW),
        ("REDUNDANT_CLAUSE", "warning", WITHDRAW_SMT),
    }


# ---------------------------------------------------------------------------
# Regressions from the Phase 5 adversarial review
# ---------------------------------------------------------------------------

HUGE_TEXT = "<int with 5001 decimal digits>"

HUGE_RETURN = """\
import math

from custodes import ensures, requires


@requires("x >= 0")
@requires("x <= 100")
@ensures("{post}")
def {name}(x: int) -> int:
    return {body} + x
"""
"""A function returning ``10**5000 + x`` (more digits than Python converts to text)."""


def test_output_escapes_file_names_that_are_not_utf8(
    tmp_path: Path, sarif_validator: jsonschema.Draft4Validator
) -> None:
    """A file name with a byte that is not UTF-8 (``\\xff``, decoded as the surrogate
    ``\\udcff``) is written escaped in every output; it never raises (review F1)."""
    folder = tmp_path / "src"
    folder.mkdir()
    name = os.fsdecode(b"w\xffk.smt2")
    (folder / name).write_text((EXAMPLES / "withdraw.smt2").read_text("utf-8"), "utf-8")
    escaped = "w\\udcffk.smt2"

    terminal = invoke("audit", str(folder))
    assert terminal.exit_code == 0, terminal.output
    assert escaped in terminal.stdout
    assert "Verdict: PASSED" in terminal.stdout

    text_report = tmp_path / os.fsdecode(b"out\xff.txt")
    written = invoke("audit", str(folder), "--format", "terminal", "--output", str(text_report))
    assert written.exit_code == 0, written.output
    assert "out\\udcff.txt" in written.stdout  # the summary line
    content = text_report.read_text("utf-8")
    assert escaped in content
    assert "Verdict: PASSED" in content

    sarif_report = tmp_path / os.fsdecode(b"out\xff.sarif")
    sarif = invoke("audit", str(folder), "--format", "sarif", "--output", str(sarif_report))
    assert sarif.exit_code == 0, sarif.output
    log = json.loads(sarif_report.read_text("utf-8"))
    sarif_validator.validate(log)

    as_json = invoke("audit", str(folder), "--format", "json")
    assert as_json.exit_code == 0, as_json.output
    verdict, data = verdict_and_report(as_json.stdout)
    assert verdict["passed"] is True
    assert data["files"] == [str(folder / name)]


def test_output_on_a_stream_that_cannot_encode_it_is_escaped(tmp_path: Path) -> None:
    """With an ASCII stdout (``LC_ALL=C``, ``PYTHONIOENCODING=ascii``), non-ASCII names and
    the ellipsis of a cut text are escaped instead of raising (review F3)."""
    folder = tmp_path / "日本"
    folder.mkdir()
    (folder / "withdraw.smt2").write_text((EXAMPLES / "withdraw.smt2").read_text("utf-8"), "utf-8")
    runner = CliRunner(charset="ascii")
    terminal = runner.invoke(cli.app, ["audit", str(folder)], env=ENV, catch_exceptions=False)
    assert terminal.exit_code == 0, terminal.output
    assert "\\u65e5\\u672c" in terminal.stdout
    assert "Verdict: PASSED" in terminal.stdout
    as_json = runner.invoke(
        cli.app, ["audit", str(folder), "--format", "json"], env=ENV, catch_exceptions=False
    )
    assert as_json.exit_code == 0, as_json.output
    as_json.stdout.encode("ascii")
    _verdict, data = verdict_and_report(as_json.stdout)
    assert data["files"] == [str(folder / "withdraw.smt2")]
    # Rendering text that ends in an ellipsis (U+2026) on an ASCII stream.
    report = AuditReport(version="0", errors=[_load_error("x" * 5000)])
    stream = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    with contextlib.redirect_stdout(stream):
        render_audit(report, cli._stdout())
    stream.flush()
    assert b"\\u2026" in stream.buffer.getvalue()  # type: ignore[attr-defined]


def _load_error(message: str) -> Finding:
    return Finding(
        kind=FindingKind.UNSUPPORTED_SPEC,
        severity=Severity.CRITICAL,
        function="<file>",
        message=message,
    )


def test_audit_of_a_directory_with_a_symlink_loop_still_writes_the_report(
    tmp_path: Path, sarif_validator: jsonschema.Draft4Validator
) -> None:
    """A symlink loop is one load error; the other files are audited and the SARIF is
    written (review F2: an uncaught RuntimeError aborted the audit with exit code 1)."""
    folder = tmp_path / "src"
    folder.mkdir()
    (folder / "withdraw.smt2").write_text((EXAMPLES / "withdraw.smt2").read_text("utf-8"), "utf-8")
    (folder / "loop.py").symlink_to("loop.py")
    target = tmp_path / "out.sarif"
    result = invoke("audit", str(folder), "--format", "sarif", "--output", str(target))
    assert result.exit_code == 1, result.output  # the load error is CRITICAL
    assert_no_traceback(result.output)
    log = json.loads(target.read_text("utf-8"))
    sarif_validator.validate(log)
    rule_ids = sorted(r["ruleId"] for r in log["runs"][0]["results"])
    assert rule_ids == ["REDUNDANT_CLAUSE", "UNSUPPORTED_SPEC"]


@pytest.mark.parametrize(
    ("suffix", "options", "kind"),
    [
        (".sarif", [], "SARIF"),
        (".json", [], "JSON"),
        (".txt", [], "text"),
        (".sarif", ["--format", "terminal"], "text"),  # an explicit --format wins
    ],
)
def test_audit_output_format_follows_the_output_suffix(
    tmp_path: Path, suffix: str, options: list[str], kind: str
) -> None:
    """``--output report.sarif`` (the SPECS.md §8.1 synopsis) writes SARIF without
    ``--format`` (review F8: it wrote the terminal text into report.sarif)."""
    target = tmp_path / f"report{suffix}"
    result = invoke("audit", str(EXAMPLES / "withdraw.smt2"), "--output", str(target), *options)
    assert result.exit_code == 0, result.output
    assert f"{kind} report written to {target}" in result.stdout
    text = target.read_text("utf-8")
    if kind == "SARIF":
        assert json.loads(text)["version"] == "2.1.0"
    elif kind == "JSON":
        verdict, _data = verdict_and_report(text)
        assert verdict["passed"] is True
    else:
        assert "Verdict: PASSED" in text


def test_audit_that_finds_no_spec_warns_on_stderr(tmp_path: Path) -> None:
    """An audit of a tree without any spec'd function passes but says so on stderr, so a
    CI job pointed at the wrong directory does not pass silently (review F5)."""
    (tmp_path / "plain.py").write_text("def f(x):\n    return x\n", "utf-8")
    target = tmp_path / "r.sarif"
    result = invoke("audit", str(tmp_path), "--output", str(target))
    assert result.exit_code == 0, result.output
    assert "warning: no spec'd function found in 1 file" in result.stderr
    with_spec = invoke("audit", str(EXAMPLES / "withdraw.smt2"))
    assert "warning" not in with_spec.stderr


def test_audit_config_rejects_values_z3_cannot_take() -> None:
    """Z3's ``timeout`` and ``random_seed`` are unsigned 32-bit: larger values wrap around
    (2**32 + 1 ms became 1 ms) and negative seeds are ignored (review F6)."""
    AuditConfig(timeout_ms=MAX_TIMEOUT_MS, random_seed=MAX_SEED)
    AuditConfig(random_seed=0)
    for options in (
        {"timeout_ms": MAX_TIMEOUT_MS + 1},
        {"random_seed": -1},
        {"random_seed": MAX_SEED + 1},
    ):
        with pytest.raises(ValidationError):
            AuditConfig(**options)  # type: ignore[arg-type]
    assert MAX_TIMEOUT_MS == MAX_SEED == 2**32 - 1


def test_audit_of_a_huge_return_value_reports_in_every_format(
    tmp_path: Path, sarif_validator: jsonschema.Draft4Validator
) -> None:
    """A return value with more digits than Python prints crashed the whole audit (review:
    API F1); now the violation is reported in bounded form and the other files are audited."""
    folder = tmp_path / "src"
    folder.mkdir()
    (folder / "a_violated.py").write_text(
        HUGE_RETURN.format(name="violated", post="result < 0", body="math.prod([10] * 5000)"),
        "utf-8",
    )
    (folder / "b_kept.py").write_text(
        HUGE_RETURN.format(name="kept", post="result >= x", body="10**5000"), "utf-8"
    )
    (folder / "c_withdraw.smt2").write_text(
        (EXAMPLES / "withdraw.smt2").read_text("utf-8"), "utf-8"
    )
    options = ["--samples", "20"]
    terminal = invoke("audit", str(folder), *options)
    assert terminal.exit_code == 1, terminal.output
    assert HUGE_TEXT in terminal.stdout
    assert "IMPL_VIOLATION in `violated`" in terminal.stdout
    assert "withdraw" in terminal.stdout
    as_json = invoke("audit", str(folder), "--format", "json", *options)
    assert as_json.exit_code == 1, as_json.output
    verdict, data = verdict_and_report(as_json.stdout)
    report = AuditReport.model_validate(data)
    assert [fn.function for fn in report.functions] == ["violated", "kept", "withdraw"]
    violated = report.functions[0]
    assert violated.verification is not None
    assert violated.verification.counterexample is not None
    assert violated.verification.counterexample.outputs["result"] == HUGE_TEXT
    assert any("`violated`" in reason for reason in verdict["failure_reasons"])
    target = tmp_path / "out.sarif"
    sarif = invoke("audit", str(folder), "--output", str(target), *options)
    assert sarif.exit_code == 1, sarif.output
    log = json.loads(target.read_text("utf-8"))
    sarif_validator.validate(log)
    assert any(HUGE_TEXT in r["message"]["text"] for r in log["runs"][0]["results"])


def test_disambiguate_renders_a_lone_surrogate_from_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model's JSON can decode to a lone surrogate (half an emoji pair); the clause is
    rejected and printed escaped (review: API F2, a UnicodeEncodeError traceback)."""
    broken = (STRONG[0], ["result >= 0 or '\ud83d' == 'x'"])
    install_generator(monkeypatch, [generated(STRONG), generated(broken)])
    result = invoke("disambiguate", "--req", REQUIREMENT, "--sig", SIGNATURE, "--samples", "2")
    assert result.exit_code == 0, result.output  # one valid candidate: one cluster
    assert "#1 invalid: SPEC_PARSE_ERROR" in result.stdout
    assert "\\ud83d" in result.stdout
    assert_no_traceback(result.output)


def test_bench_with_a_model_keeps_the_other_tasks_when_generation_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An API outage on one task (after the SDK's retries) is that task's error; the other
    tasks are still generated and scored and the report is printed (review: API F4)."""
    task = starter_task(ABS_DIFF_TASK)
    copies = [task.model_copy(update={"task_id": f"copy-{i}"}) for i in range(3)]
    suite = write_suite(tmp_path / "abs.jsonl", copies)
    fake, _requested = install_generator(monkeypatch, ABS_DIFF_CANDIDATES[:1])
    fake.failing_calls = {1}
    result = invoke(
        "bench", "--suite", str(suite), "--model", "m", "--samples", "1", "-f", "json", "-j", "1"
    )
    assert result.exit_code == 2, result.output  # the run is incomplete
    assert len(fake.calls) == 3
    report = ModelBenchReport.model_validate_json(result.stdout)
    first, failed, third = report.tasks
    assert failed.candidates == []
    assert failed.error is not None
    assert failed.error.startswith("LLMUnavailableError: Anthropic API error 500")
    for scored in (first, third):
        assert scored.error is None
        assert [c.reward.total_reward for c in scored.candidates] == [1.0]
    assert report.mean_reward == pytest.approx(2 / 3)
    assert "1 of 3 tasks could not be scored" in result.stderr


def test_score_candidates_merges_repeats_and_rejects_oversized_candidates() -> None:
    """A runaway candidate (one clause repeated hundreds of times) is scored as its distinct
    clauses; one with too many distinct clauses is rejected unanalysed (review: API F3)."""
    task = starter_task(ABS_DIFF_TASK)
    gold = task.gold_spec
    runaway = SpecSource(requires=gold.requires, ensures=[*gold.ensures, *gold.ensures * 300])
    oversized = SpecSource(
        requires=gold.requires,
        ensures=[f"result != {i} + 1000000" for i in range(MAX_CANDIDATE_CLAUSES + 1)],
    )
    started = time.process_time()
    merged, rejected = score_candidates(task, [runaway, oversized])
    assert time.process_time() - started < 60
    assert merged.total_reward == 1.0
    assert rejected.total_reward == 0.0
    assert rejected.gate_failure == GATE_UNSUPPORTED_SPEC
    assert f"{MAX_CANDIDATE_CLAUSES + 1} distinct clauses" in rejected.notes[0]


def test_an_internal_error_exits_2_with_the_traceback_on_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A bug in Custodes must not look like a failed gate (exit code 1); it exits 2 and
    keeps the traceback for the bug report."""

    def broken_app(*args: object, **kwargs: object) -> None:
        raise RuntimeError("an internal bug")

    monkeypatch.setattr(cli, "app", broken_app)
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["audit", WITHDRAW])
    assert exit_info.value.code == cli.EXIT_ERROR
    err = capsys.readouterr().err
    assert "error: internal error" in err
    assert "RuntimeError: an internal bug" in err
    assert "Traceback" in err
