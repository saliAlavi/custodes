"""Tests for the MCP stdio server, :mod:`custodes.mcp_server` (SPECS.md §8.2).

Every tool call goes through a real MCP client session of the installed SDK:
an in-memory session (``Client(server, mode="legacy")``: initialize handshake
and JSON-RPC messages over memory streams) for most tests, and the SDK's stdio
client against ``python -m custodes.cli mcp`` running as a subprocess.  Every
verdict comes from the real engines (real Z3 queries, real sandboxed
execution); the witnesses the tests rely on are checked independently in plain
Python.  The only injected behaviour is a deliberate exception (to test the
error boundary), a pass-through spy that records concurrency, and a probe that
shows the SDK overlaps calls when the lock is removed; none produces a verdict.
One test feeds hand-built reports (plain pydantic data, as in
``tests/test_terminal.py``) to the ``next_steps`` wording, for engine outcomes
that need a solver timeout or a sandbox failure to arise.

The expensive tool calls run once per module (:func:`calls`).  No test pins
which Z3 search path found a witness (ADR 0010); the specs here use no
quantifiers.  Nothing asserts on time.
"""

from __future__ import annotations

import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

import anyio
import jsonschema
import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import CallToolResult, ListToolsResult, Tool, ToolAnnotations

from custodes import __version__, api
from custodes import mcp_server as server_module
from custodes.adapters.python_adapter import load_python_source
from custodes.bench.schema import RewardBreakdown
from custodes.config import AuditConfig
from custodes.errors import CustodesError
from custodes.mcp_server import (
    CONTRACT_SYNTAX,
    MAX_LISTED_MUTANTS,
    SERVER_NAME,
    TOOL_NAMES,
    AuditResult,
    DiffResult,
    VerificationSummary,
    VerifyResult,
    build_server,
)
from custodes.mcp_test_audit import AuditTestsResult
from custodes.reporting.models import (
    AnalysisMode,
    AuditReport,
    Finding,
    FindingKind,
    FunctionAudit,
    MutantResult,
    MutantStatus,
    MutationOperator,
    MutationReport,
    Severity,
    VacuityReport,
    VerificationReport,
    VerificationStatus,
    Witness,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

CONFIG = AuditConfig(timeout_ms=10_000, dynamic_samples=20)
"""Generous solver timeout (verdicts must not depend on machine load); few dynamic samples."""

SESSION_TIMEOUT_S = 1800
"""Wall-clock bound of one client session (the shared host can be heavily loaded)."""

T = TypeVar("T")

# ---------------------------------------------------------------------------
# Sources (the SPECS.md §4 withdraw example and variations)
# ---------------------------------------------------------------------------

HEADER = "from custodes import ensures, requires\n\n\n"

WITHDRAW_FN = """\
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
WITHDRAW = HEADER + WITHDRAW_FN
"""The SPECS.md example: a complete contract (audit passes with MKS 1.0)."""

WEAK_WITHDRAW = (
    HEADER
    + """\
@requires("balance >= 0")
@requires("amount > 0")
@ensures("result >= 0")
def withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance
"""
)
"""Only ``result >= 0``: most mutants survive (WEAK_SPEC)."""

REORDERED_WITHDRAW = (
    HEADER
    + """\
@requires("amount >= 1")
@requires("0 <= balance")
@ensures("result == (balance - amount if amount <= balance else balance)")
def withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance
"""
)
"""The same contract as WITHDRAW, written differently (equivalent)."""

BUGGY_WITHDRAW = WITHDRAW.replace(
    "    if amount <= balance:\n        return balance - amount\n    return balance\n",
    "    return balance - amount\n",
)
"""WITHDRAW's contract on an implementation that overdraws (violated)."""

VACUOUS = (
    HEADER
    + """\
@requires("balance > 0")
@requires("balance < 0")
@ensures("result == balance")
def withdraw(balance: int, amount: int) -> int:
    return balance
"""
)
"""Contradictory preconditions: VACUOUS_PRECONDITION."""

PARTIAL = (
    HEADER
    + """\
@requires("x >=")
@ensures("result == x")
def broken(x: int) -> int:
    return x


"""
    + WITHDRAW_FN
)
"""One function whose contract does not parse, and the withdraw example."""

BROKEN_ONLY = PARTIAL.removesuffix(WITHDRAW_FN)
"""Only the function whose contract does not parse (line 4)."""

HUGE_RESULT = """\
import math

from custodes import ensures, requires


@requires("x >= 0")
@requires("x <= 100")
@ensures("result < 0")
def huge(x: int) -> int:
    return math.prod([10] * 5000) + x
"""
"""A violated contract whose counterexample result has more digits than Python prints."""

HUGE_TEXT = "<int with 5001 decimal digits>"

INFINITE_RESULT = """\
from custodes import ensures, requires


@requires("x >= 0.0")
@ensures("result < 0.0")
def infinite(x: float) -> float:
    return float("inf")
"""
"""A violated contract whose counterexample result is ``inf`` (not JSON)."""

RAISING = (
    HEADER
    + """\
@requires("x >= 0")
@ensures("result >= 0")
def ratio(x: int) -> int:
    return 10 // x
"""
)
"""An implementation that raises on a valid input (``x == 0``)."""

SYNTAX_ERROR = HEADER + "def withdraw(balance: int) -> int\n    return balance\n"
NO_CONTRACT = "def withdraw(balance: int, amount: int) -> int:\n    return balance\n"
ONE_PARAMETER = (
    HEADER
    + """\
@requires("balance >= 0")
@ensures("result == balance")
def withdraw(balance: int) -> int:
    return balance
"""
)


NULL_NAMED = (
    HEADER
    + """\
@ensures("result >= x")
def null(x: int) -> int:
    return x


@ensures("result > x")
def other(x: int) -> int:
    return x
"""
)
"""A function named ``null`` (a legal Python name) next to a violated one."""

UNREADABLE = (
    HEADER
    + """\
@requires("x > ((10**16)**16)**16 * (10**16)**16 * (10**16)**16 * (10**16)**16")
@ensures("result == x + 1")
def g(x: int) -> int:
    return x + 2
"""
)
"""Every valid input has thousands of digits: Z3's witness values cannot be read back."""

LOOP_SUM = (
    HEADER
    + """\
@requires("0 <= n <= 20")
@ensures("result == n * (n + 1) // 2")
def total(n: int) -> int:
    acc = 0
    for i in range(n + 1):
        acc += i
    return acc
"""
)
"""A loop: verified dynamically on sampled inputs."""

SPIN_TEMPLATE = (
    HEADER
    + """\
import os


@requires("x >= 0")
@ensures("result == x")
def spin(x: int) -> int:
    with open({marker!r}, "a") as handle:
        handle.write(f"{{os.getpid()}}\\n")
    while True:
        pass
"""
)
"""An implementation that never returns; it records its worker's pid in ``marker`` first."""


def implementation(balance: int, amount: int) -> int:
    """The withdraw implementation, in plain Python (to check witnesses)."""
    return balance - amount if amount <= balance else balance


def strong_pre(balance: int, amount: int) -> bool:
    return balance >= 0 and amount > 0


def strong_post(balance: int, amount: int, result: int) -> bool:
    """WITHDRAW's postconditions, in plain Python."""
    return (
        result >= 0
        and (amount > balance or result == balance - amount)
        and (amount <= balance or result == balance)
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def run(session: Callable[[Client], Awaitable[T]], *, server_config: AuditConfig = CONFIG) -> T:
    """Run ``session`` against a fresh server through an in-memory MCP client session."""

    async def main() -> T:
        with anyio.fail_after(SESSION_TIMEOUT_S):
            async with Client(build_server(server_config), mode="legacy") as client:
                return await session(client)

    return anyio.run(main)


def structured(result: CallToolResult) -> dict[str, Any]:
    """The structured content of a successful call."""
    assert not result.is_error, error_text(result)
    content: dict[str, Any] | None = result.structured_content
    assert content is not None
    return content


def error_text(result: CallToolResult) -> str:
    """The text of a call's (first) content block."""
    assert result.content, result
    block = result.content[0]
    assert block.type == "text"
    text: str = block.text
    return text


def without_elapsed(value: object) -> object:
    """``value`` without its ``elapsed_ms`` fields (the only non-deterministic data)."""
    if isinstance(value, dict):
        return {k: without_elapsed(v) for k, v in value.items() if k != "elapsed_ms"}
    if isinstance(value, list):
        return [without_elapsed(item) for item in value]
    return value


def tools_by_name(listing: ListToolsResult) -> dict[str, Tool]:
    return {tool.name: tool for tool in listing.tools}


CALLS: dict[str, tuple[str, dict[str, Any]]] = {
    # user errors first: the session must keep serving afterwards
    "audit_syntax_error": ("audit_python_spec", {"source_code": SYNTAX_ERROR}),
    "audit_unknown_fn": ("audit_python_spec", {"source_code": WITHDRAW, "fn_name": "deposit"}),
    "audit_no_contract": ("audit_python_spec", {"source_code": NO_CONTRACT}),
    "verify_syntax_error": ("verify_python_impl", {"source_code": SYNTAX_ERROR}),
    "verify_unknown_fn": ("verify_python_impl", {"source_code": WITHDRAW, "fn_name": "deposit"}),
    "verify_no_contract": ("verify_python_impl", {"source_code": NO_CONTRACT}),
    "diff_unknown_fn": (
        "diff_python_specs",
        {"source_a": WITHDRAW, "source_b": WEAK_WITHDRAW, "fn_name": "deposit"},
    ),
    "diff_syntax_error": (
        "diff_python_specs",
        {"source_a": WITHDRAW, "source_b": SYNTAX_ERROR, "fn_name": "withdraw"},
    ),
    "diff_signature_mismatch": (
        "diff_python_specs",
        {"source_a": WITHDRAW, "source_b": ONE_PARAMETER, "fn_name": "withdraw"},
    ),
    "score_gold_syntax_error": (
        "score_spec_rlvr",
        {"candidate_source": WITHDRAW, "gold_source": SYNTAX_ERROR, "fn_name": "withdraw"},
    ),
    "score_gold_unknown_fn": (
        "score_spec_rlvr",
        {"candidate_source": WITHDRAW, "gold_source": WITHDRAW, "fn_name": "deposit"},
    ),
    # malformed arguments
    "unknown_argument": ("audit_python_spec", {"source_code": WITHDRAW, "fn": "withdraw"}),
    "missing_argument": ("audit_python_spec", {"fn_name": "withdraw"}),
    "min_mks_out_of_range": ("audit_python_spec", {"source_code": WITHDRAW, "min_mks": 1.5}),
    "wrong_type": ("verify_python_impl", {"source_code": 42}),
    "surrogate_fn_name": ("audit_python_spec", {"source_code": WITHDRAW, "fn_name": "\ud83d"}),
    "fn_name_json_list": ("verify_python_impl", {"source_code": NULL_NAMED, "fn_name": "[1]"}),
    "min_mks_true": ("audit_python_spec", {"source_code": VACUOUS, "min_mks": True}),
    "min_mks_text": ("audit_python_spec", {"source_code": VACUOUS, "min_mks": "0.5"}),
    "audit_only_unloadable": ("audit_python_spec", {"source_code": BROKEN_ONLY}),
    # results
    "audit_clean": ("audit_python_spec", {"source_code": WITHDRAW, "min_mks": 1.0}),
    "audit_weak": ("audit_python_spec", {"source_code": WEAK_WITHDRAW}),
    "audit_buggy": ("audit_python_spec", {"source_code": BUGGY_WITHDRAW}),
    "audit_vacuous": ("audit_python_spec", {"source_code": VACUOUS}),
    "audit_raising": ("audit_python_spec", {"source_code": RAISING}),
    "audit_partial": ("audit_python_spec", {"source_code": PARTIAL}),
    "audit_partial_fn": ("audit_python_spec", {"source_code": PARTIAL, "fn_name": "withdraw"}),
    "audit_null_name": ("audit_python_spec", {"source_code": NULL_NAMED, "fn_name": "null"}),
    "verify_null_name": ("verify_python_impl", {"source_code": NULL_NAMED, "fn_name": "null"}),
    "audit_int_min_mks": ("audit_python_spec", {"source_code": VACUOUS, "min_mks": 0}),
    "audit_unreadable": ("audit_python_spec", {"source_code": UNREADABLE}),
    "diff_inequivalent": (
        "diff_python_specs",
        {"source_a": WITHDRAW, "source_b": WEAK_WITHDRAW, "fn_name": "withdraw"},
    ),
    "diff_equivalent": (
        "diff_python_specs",
        {"source_a": WITHDRAW, "source_b": REORDERED_WITHDRAW, "fn_name": "withdraw"},
    ),
    "verify_clean": ("verify_python_impl", {"source_code": WITHDRAW}),
    "verify_buggy": ("verify_python_impl", {"source_code": BUGGY_WITHDRAW, "fn_name": "withdraw"}),
    "verify_huge": ("verify_python_impl", {"source_code": HUGE_RESULT}),
    "verify_infinite": ("verify_python_impl", {"source_code": INFINITE_RESULT}),
    "score_gold": (
        "score_spec_rlvr",
        {"candidate_source": WITHDRAW, "gold_source": WITHDRAW, "fn_name": "withdraw"},
    ),
    "score_weak": (
        "score_spec_rlvr",
        {"candidate_source": WEAK_WITHDRAW, "gold_source": WITHDRAW, "fn_name": "withdraw"},
    ),
    "score_unparsable_candidate": (
        "score_spec_rlvr",
        {"candidate_source": SYNTAX_ERROR, "gold_source": WITHDRAW, "fn_name": "withdraw"},
    ),
}
"""Every tool call of the shared session: key -> (tool, arguments)."""

DETERMINISM_KEYS = ("audit_clean", "audit_weak", "diff_inequivalent", "verify_buggy", "score_weak")


@dataclass(frozen=True)
class Session:
    """What the shared in-memory session observed."""

    server_name: str
    server_version: str
    instructions: str | None
    listing: ListToolsResult
    results: dict[str, CallToolResult]

    def ok(self, key: str) -> dict[str, Any]:
        return structured(self.results[key])


@pytest.fixture(scope="module")
def calls() -> Session:
    """Initialize, list the tools, and make every call of :data:`CALLS` in one session."""

    async def session(client: Client) -> Session:
        info = client.server_info
        assert info is not None
        listing = await client.list_tools()
        results = {key: await client.call_tool(tool, args) for key, (tool, args) in CALLS.items()}
        return Session(info.name, info.version, client.instructions, listing, results)

    return run(session)


# ---------------------------------------------------------------------------
# initialize and tools/list
# ---------------------------------------------------------------------------


def test_initialize_reports_the_server_name_version_and_workflow(calls: Session) -> None:
    assert calls.server_name == SERVER_NAME == "custodes"
    assert calls.server_version == __version__
    assert calls.instructions is not None
    for name in TOOL_NAMES:
        assert name in calls.instructions
    assert "passed" in calls.instructions
    assert "mks" in calls.instructions


def test_exactly_five_tools_with_strict_input_schemas(calls: Session) -> None:
    tools = tools_by_name(calls.listing)
    assert [tool.name for tool in calls.listing.tools] == list(TOOL_NAMES)
    expected = {
        "audit_python_spec": (
            ["source_code"],
            {"source_code", "fn_name", "min_mks", "libraries"},
        ),
        "diff_python_specs": (
            ["source_a", "source_b", "fn_name"],
            {"source_a", "source_b", "fn_name"},
        ),
        "verify_python_impl": (["source_code"], {"source_code", "fn_name"}),
        "score_spec_rlvr": (
            ["candidate_source", "gold_source", "fn_name"],
            {"candidate_source", "gold_source", "fn_name"},
        ),
        "audit_tests": (
            ["tests"],
            {
                "tests",
                "target",
                "min_mks",
                "project_root",
                "python",
                "max_mutants",
                "changed_only",
                "base",
            },
        ),
    }
    assert set(expected) == set(TOOL_NAMES)
    for name, (required, properties) in expected.items():
        schema = tools[name].input_schema
        jsonschema.Draft202012Validator.check_schema(schema)
        assert schema["type"] == "object"
        assert schema["required"] == required
        assert set(schema["properties"]) == properties
        assert schema["additionalProperties"] is False  # unknown argument names are rejected
        for prop, spec in schema["properties"].items():
            assert len(spec.get("description", "")) > 20, (name, prop)
    min_mks = tools["audit_python_spec"].input_schema["properties"]["min_mks"]
    assert (min_mks["type"], min_mks["minimum"], min_mks["maximum"], min_mks["default"]) == (
        "number",
        0.0,
        1.0,
        0.85,
    )
    fn_name = tools["verify_python_impl"].input_schema["properties"]["fn_name"]
    assert fn_name["default"] is None
    assert {"type": "string"} in fn_name["anyOf"]
    assert tools["diff_python_specs"].input_schema["properties"]["fn_name"]["type"] == "string"
    libraries = tools["audit_python_spec"].input_schema["properties"]["libraries"]
    assert libraries["default"] is None
    [array] = [option for option in libraries["anyOf"] if option.get("type") == "array"]
    assert array["items"] == {"enum": ["deal", "icontract"], "type": "string"}
    tests = tools["audit_tests"].input_schema["properties"]["tests"]
    assert (tests["type"], tests["minItems"]) == ("array", 1)
    assert tests["items"] == {"minLength": 1, "type": "string"}
    max_mutants = tools["audit_tests"].input_schema["properties"]["max_mutants"]
    assert (max_mutants["type"], max_mutants["minimum"], max_mutants["default"]) == (
        "integer",
        1,
        50,
    )
    changed_only = tools["audit_tests"].input_schema["properties"]["changed_only"]
    assert (changed_only["type"], changed_only["default"]) == ("boolean", False)


def test_every_tool_publishes_an_output_schema(calls: Session) -> None:
    tools = tools_by_name(calls.listing)
    expected = {
        "audit_python_spec": set(AuditResult.model_fields),
        "diff_python_specs": set(DiffResult.model_fields),
        "verify_python_impl": set(VerifyResult.model_fields),
        "score_spec_rlvr": set(RewardBreakdown.model_fields),
        "audit_tests": set(AuditTestsResult.model_fields),
    }
    assert set(expected) == set(TOOL_NAMES)
    for name, fields in expected.items():
        schema = tools[name].output_schema
        assert schema is not None, name
        jsonschema.Draft202012Validator.check_schema(schema)
        assert schema["type"] == "object"
        assert set(schema["properties"]) == fields
        assert schema.get("description"), name
    audit = tools["audit_python_spec"].output_schema
    assert audit is not None
    assert {"passed", "failure_reasons", "functions", "load_errors"} <= set(audit["required"]) | {
        "failure_reasons",
        "functions",
        "load_errors",
    }
    for key in ("passed", "failure_reasons", "next_steps", "functions", "load_errors"):
        assert audit["properties"][key].get("description"), key


def test_tool_descriptions_explain_inputs_outputs_and_the_contract_syntax(calls: Session) -> None:
    for tool in calls.listing.tools:
        description = tool.description or ""
        assert "Inputs:" in description, tool.name
        assert "Output:" in description, tool.name
        assert "Tool errors:" in description, tool.name
        if tool.name == "audit_tests":  # tests, not contracts: the grammar would be noise
            assert CONTRACT_SYNTAX not in description
        else:
            assert description.endswith(CONTRACT_SYNTAX), tool.name
        assert tool.title, tool.name
    for fragment in (
        "@requires(",
        "@ensures(",
        "@spec_meta(",
        "result",
        "implies(a, b)",
        "forall(",
    ):
        assert fragment in CONTRACT_SYNTAX
    tools = tools_by_name(calls.listing)
    assert tools["diff_python_specs"].annotations == ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    )
    for name in ("audit_python_spec", "verify_python_impl", "score_spec_rlvr", "audit_tests"):
        # they run the submitted code (or the project's tests), so they claim nothing about
        # its effects
        assert tools[name].annotations == ToolAnnotations(read_only_hint=False)
    assert "not a security boundary" in (calls.instructions or "")


# ---------------------------------------------------------------------------
# audit_python_spec
# ---------------------------------------------------------------------------


def test_audit_of_the_clean_example_passes_with_mks_1(calls: Session) -> None:
    result = calls.ok("audit_clean")
    assert result["passed"] is True
    assert result["failure_reasons"] == []
    assert result["next_steps"] == []
    assert result["load_errors"] == []
    assert result["min_mks"] == 1.0
    assert result["version"] == __version__
    [fn] = result["functions"]
    assert fn["function"] == "withdraw"
    assert fn["passed"] is True
    assert fn["line"] == 9  # the `def` line
    assert fn["preconditions"] == ["balance >= 0", "amount > 0"]
    assert len(fn["postconditions"]) == 3
    assert fn["vacuity"]["gate_failure"] is None
    assert fn["vacuity"]["gate_undecided"] == []
    assert {c["name"] for c in fn["vacuity"]["checks"]} >= {
        "vacuous_precondition",
        "unsatisfiable_spec",
        "tautological_postcondition",
    }
    assert fn["verification"]["status"] == "verified_proven"
    assert fn["verification"]["verified"] is True
    assert fn["verification"]["counterexample"] is None
    mutation = fn["mutation"]
    assert mutation["mks"] == 1.0
    assert mutation["mks_lower_bound"] == 1.0
    assert mutation["survived"] == 0
    assert mutation["killed"] >= 1
    assert mutation["survivors"] == []
    assert mutation["min_mks"] == 1.0
    assert all(f["severity"] != "critical" for f in fn["findings"])


def test_audit_of_the_weak_spec_fails_with_weak_spec_and_genuine_witnesses(
    calls: Session,
) -> None:
    result = calls.ok("audit_weak")
    assert result["passed"] is False
    assert any("mutation kill score" in reason for reason in result["failure_reasons"])
    [fn] = result["functions"]
    assert fn["passed"] is False
    assert fn["failure_reasons"] == result["failure_reasons"]
    kinds = [f["kind"] for f in fn["findings"]]
    assert "WEAK_SPEC" in kinds
    weak = next(f for f in fn["findings"] if f["kind"] == "WEAK_SPEC")
    assert weak["witness"]["inputs"]
    assert "UNDERSPECIFIED_OUTPUT" in [f["kind"] for f in fn["vacuity"]["findings"]]
    mutation = fn["mutation"]
    assert mutation["mks"] < 0.85
    assert mutation["survived"] > MAX_LISTED_MUTANTS  # more survive than are listed
    survivors = mutation["survivors"]
    assert len(survivors) == MAX_LISTED_MUTANTS
    for survivor in survivors:
        assert survivor["status"] == "survived"
        assert survivor["diff"].startswith("--- original\n+++ mutant")
        witness = survivor["witness"]
        balance, amount = witness["inputs"]["balance"], witness["inputs"]["amount"]
        reference, mutant = witness["outputs"]["reference"], witness["outputs"]["mutant"]
        # A genuine survivor: a valid input on which the mutant differs from the
        # implementation, the weak contract accepts the mutant's result, and the
        # complete contract rejects it.
        assert strong_pre(balance, amount)
        assert reference == implementation(balance, amount)
        assert mutant != reference
        assert mutant >= 0
        assert not strong_post(balance, amount, mutant)
    steps = result["next_steps"]
    for survivor in survivors:
        assert any(f"mutant {survivor['mutant_id']} survives" in step for step in steps)
    assert any(
        "more mutants survive;" in step or "1 more mutant survives;" in step for step in steps
    )
    # the Engine 1 warning comes last, after the survivors
    assert steps[-1].startswith("`withdraw`: resolve the UNDERSPECIFIED_OUTPUT warning: ")


def test_audit_of_a_violated_implementation_names_the_counterexample(calls: Session) -> None:
    result = calls.ok("audit_buggy")
    assert result["passed"] is False
    assert any("not verified (violated)" in reason for reason in result["failure_reasons"])
    [fn] = result["functions"]
    counterexample = fn["verification"]["counterexample"]
    balance, amount = counterexample["inputs"]["balance"], counterexample["inputs"]["amount"]
    assert strong_pre(balance, amount)
    assert counterexample["outputs"]["result"] == balance - amount
    assert not strong_post(balance, amount, balance - amount)
    assert any(f["kind"] == "IMPL_VIOLATION" for f in fn["findings"])
    steps = result["next_steps"]
    first = steps[0]
    assert first.startswith("`withdraw`: the implementation violates the contract on balance=")
    assert f"it returns {balance - amount}" in first
    assert "Fix the implementation" in first
    assert not any("IMPL_VIOLATION" in step for step in steps)  # the violation is listed once


def test_audit_of_an_implementation_that_raises_names_the_exception(calls: Session) -> None:
    result = calls.ok("audit_raising")
    assert result["passed"] is False
    [fn] = result["functions"]
    verification = fn["verification"]
    assert verification["status"] == "violated"
    counterexample = verification["counterexample"]
    x = counterexample["inputs"]["x"]
    assert x >= 0
    with pytest.raises(ZeroDivisionError):  # genuine: the implementation raises on it
        _ = 10 // x
    assert "result" not in counterexample["outputs"]  # nothing was returned
    assert "ZeroDivisionError" in counterexample["note"]
    steps = result["next_steps"]
    assert steps[0] == (
        f"`ratio`: the implementation violates the contract on x={x}: "
        f"{counterexample['note']}. Fix the implementation, or the contract if it states the "
        "wrong behaviour"
    )
    for survivor in fn["mutation"]["survivors"]:
        witness = survivor["witness"]
        reference, mutant = witness["outputs"]["reference"], witness["outputs"]["mutant"]
        if witness["inputs"]["x"] == 0:
            assert reference == "raises"  # Engine 2's marker for a call that did not return
            assert witness["not_returned"] == {"reference": "raises"}
            outcome = "the implementation raises"
        else:
            assert reference == 10 // witness["inputs"]["x"]
            assert witness["not_returned"] == {}
            outcome = f"the implementation gives {reference}"
        expected = f"{outcome} and the mutant gives {mutant}, which every postcondition accepts"
        assert any(
            f"mutant {survivor['mutant_id']} survives" in step and expected in step
            for step in steps
        ), survivor


def _mutant(mutant_id: str, status: MutantStatus, **fields: Any) -> MutantResult:
    return MutantResult(
        mutant_id=mutant_id,
        operator=MutationOperator.CONSTANT,
        description=f"line 3: `1` -> `2` ({mutant_id})",
        original="1",
        mutated="2",
        diff="",
        status=status,
        mode=AnalysisMode.DYNAMIC,
        **fields,
    )


def test_the_verification_summary_carries_the_cross_check_of_a_proof() -> None:
    report = VerificationReport(
        function="f",
        status=VerificationStatus.VERIFIED_PROVEN,
        mode=AnalysisMode.SYMBOLIC,
        cross_check_samples=50,
    )
    summary = server_module._verification_summary(report)
    assert summary.cross_check_samples == 50
    assert "cross_check_samples" in VerificationSummary.model_json_schema()["properties"]


def test_survivor_steps_of_a_violated_implementation_say_to_fix_it_first() -> None:
    """A survivor of an implementation that violates its contract may be the correct code."""
    survivors = [
        _mutant(
            f"M00{i}",
            MutantStatus.SURVIVED,
            witness=Witness(inputs={"x": 1}, outputs={"reference": 1, "mutant": 0}),
        )
        for i in range(1, MAX_LISTED_MUTANTS + 2)
    ]
    mutation = MutationReport(
        function="f",
        mode=AnalysisMode.SYMBOLIC,
        killed=1,
        survived=len(survivors),
        mutants=survivors,
    )

    def steps(status: VerificationStatus) -> list[str]:
        verification = VerificationReport(
            function="f",
            status=status,
            counterexample=Witness(inputs={"x": 1}, outputs={"result": 1})
            if status is VerificationStatus.VIOLATED
            else None,
        )
        fn = FunctionAudit(
            function="f",
            vacuity=VacuityReport(function="f"),
            verification=verification,
            mutation=mutation,
        )
        return server_module._next_steps(AuditReport(version="0", functions=[fn]))

    violated = steps(VerificationStatus.VIOLATED)
    assert violated[0].startswith("`f`: the implementation violates the contract on x=1")
    survivor_steps = violated[1 : 1 + MAX_LISTED_MUTANTS]
    for step in survivor_steps:
        assert "survives" in step
        assert step.endswith(
            "The implementation violates the contract, so this mutant may be the correct "
            "behaviour: fix the implementation first, then audit again before strengthening "
            "the postconditions"
        )
        assert "Strengthen" not in step
    assert violated[1 + MAX_LISTED_MUTANTS] == (
        "`f`: 1 more mutant survives; audit again after fixing the implementation"
    )
    proven = steps(VerificationStatus.VERIFIED_PROVEN)
    assert all(
        step.endswith("Strengthen the postconditions so they reject it") for step in proven[:-1]
    )
    assert proven[-1].endswith("audit again after strengthening the postconditions")


def test_next_steps_for_outcomes_the_engines_rarely_produce() -> None:
    """Undecided verification, unclassified mutants and non-returning references.

    These shapes need a solver timeout or a sandbox failure to arise, so the
    report is built directly from the models (plain data, as in
    ``tests/test_terminal.py``); only the server's wording is under test.
    """
    unverified = Finding(
        kind=FindingKind.IMPL_UNVERIFIED,
        severity=Severity.WARNING,
        function="f",
        message="every sample timed out",
    )
    mutation = MutationReport(
        function="f",
        mode=AnalysisMode.DYNAMIC,
        killed=1,
        survived=2,
        unknown=2,
        mutants=[
            _mutant(
                "M001",
                MutantStatus.SURVIVED,
                witness=Witness(
                    inputs={"x": 1},
                    outputs={"reference": "timeout", "mutant": 2},
                    not_returned={"reference": "timeout"},
                ),
            ),
            _mutant("M002", MutantStatus.SURVIVED, witness=Witness(inputs={}, outputs={"r": 3})),
            _mutant(
                "M005",
                MutantStatus.SURVIVED,
                witness=Witness(note="the witness values could not be read from Z3's model: big"),
            ),
            _mutant("M003", MutantStatus.UNKNOWN, reason="the mutant's module could not be loaded"),
            _mutant("M004", MutantStatus.UNKNOWN),
        ],
    )
    report = AuditReport(
        version="0",
        functions=[
            FunctionAudit(
                function="f",
                vacuity=VacuityReport(function="f"),
                verification=VerificationReport(
                    function="f", status=VerificationStatus.UNKNOWN, findings=[unverified]
                ),
                mutation=mutation,
            ),
            FunctionAudit(
                function="g",
                vacuity=VacuityReport(function="g"),
                verification=VerificationReport(
                    function="g", status=VerificationStatus.UNKNOWN, fallback_reason="no samples"
                ),
            ),
            FunctionAudit(
                function="h",
                vacuity=VacuityReport(function="h"),
                verification=VerificationReport(
                    function="h",
                    status=VerificationStatus.VIOLATED,
                    counterexample=Witness(inputs={}, outputs={}),
                ),
            ),
            FunctionAudit(
                function="u",
                vacuity=VacuityReport(function="u"),
                verification=VerificationReport(
                    function="u",
                    status=VerificationStatus.VIOLATED,
                    counterexample=Witness(note="the counterexample values could not be read"),
                    failing_clauses=["result == x + 1"],
                ),
            ),
            FunctionAudit(
                function="v",
                vacuity=VacuityReport(function="v"),
                verification=VerificationReport(
                    function="v",
                    status=VerificationStatus.UNKNOWN,
                    findings=[
                        unverified.model_copy(
                            update={
                                "function": "v",
                                "message": "`v` could not be verified: the module did not load. "
                                "This is not a pass.",
                            }
                        )
                    ],
                ),
            ),
        ],
    )
    assert server_module._next_steps(report) == [
        "`f`: the implementation could not be verified: every sample timed out",
        "`f`: mutant M001 survives (line 3: `1` -> `2` (M001)): on x=1 the implementation does "
        "not return within the per-call time limit and the mutant gives 2, which every "
        "postcondition accepts. Strengthen the postconditions so they reject it",
        "`f`: mutant M002 survives (line 3: `1` -> `2` (M002)): on no arguments (r=3) every "
        "postcondition accepts the mutant's output. Strengthen the postconditions so they "
        "reject it",
        "`f`: mutant M005 survives (line 3: `1` -> `2` (M005)): on an input Z3 found whose "
        "values could not be read (the witness values could not be read from Z3's model: big) "
        "every postcondition accepts the mutant's output. Strengthen the postconditions so they "
        "reject it",
        "`f`: 2 mutants could not be classified (e.g. M003, line 3: `1` -> `2` (M003): the "
        "mutant's module could not be loaded); an unclassified mutant counts against the gate "
        "when it could lower the score below the minimum",
        "`g`: the implementation could not be verified: no samples",
        "`h`: the implementation violates the contract on no arguments. Fix the implementation, "
        "or the contract if it states the wrong behaviour",
        "`u`: the implementation violates the contract on an input Z3 found whose values could "
        "not be read (the counterexample values could not be read); failing postcondition: "
        "`result == x + 1`. Fix the implementation, or the contract if it states the wrong "
        "behaviour",
        "`v`: the implementation could not be verified: the module did not load. This is not a "
        "pass.",
    ]


def test_a_str_function_returning_the_marker_text_is_told_apart_from_one_that_raised() -> None:
    """``Witness.not_returned`` decides, not the output text (a str function may return "raises")."""
    returned = Witness(outputs={"reference": "raises", "mutant": "x"})
    raised = returned.model_copy(update={"not_returned": {"reference": "raises"}})
    timed_out = Witness(
        outputs={"reference": "timeout", "mutant": "x"}, not_returned={"reference": "timeout"}
    )
    assert server_module._reference_outcome(returned) == "gives 'raises'"
    assert server_module._reference_outcome(raised) == "raises"
    assert server_module._reference_outcome(timed_out) == (
        "does not return within the per-call time limit"
    )


def test_an_exception_whose_text_fails_still_gives_a_message() -> None:
    class UnprintableError(Exception):
        def __str__(self) -> str:
            raise RuntimeError("no text")

    assert server_module._exception_text(UnprintableError()) == "<message cannot be shown>"
    assert server_module._exception_text(ValueError("bad")) == "bad"


def test_audit_of_a_vacuous_spec_reports_the_gate_failure_first(calls: Session) -> None:
    result = calls.ok("audit_vacuous")
    assert result["passed"] is False
    [fn] = result["functions"]
    assert fn["vacuity"]["gate_failure"] == "VACUOUS_PRECONDITION"
    assert fn["mutation"] is None  # nothing to measure against a vacuous contract
    assert result["next_steps"][0].startswith("`withdraw`: fix the VACUOUS_PRECONDITION finding:")
    assert any("VACUOUS_PRECONDITION" in reason for reason in result["failure_reasons"])


def test_audit_reports_load_errors_and_still_audits_the_rest(calls: Session) -> None:
    result = calls.ok("audit_partial")
    assert result["passed"] is False
    assert [fn["function"] for fn in result["functions"]] == ["withdraw"]
    assert result["functions"][0]["passed"] is True  # its own share of the verdict
    [error] = result["load_errors"]
    assert error["kind"] == "UNSUPPORTED_SPEC"
    assert error["severity"] == "critical"
    assert error["function"] == "broken"
    assert error["message"].startswith("source_code:")  # named like the other tools' errors
    assert result["next_steps"][0] == f"Fix the load error: {error['message']}"
    only = calls.ok("audit_partial_fn")  # fn_name skips the broken function
    assert only["passed"] is True
    assert only["load_errors"] == []


# ---------------------------------------------------------------------------
# diff_python_specs
# ---------------------------------------------------------------------------


def test_diff_of_inequivalent_specs_gives_a_genuine_witness(calls: Session) -> None:
    result = calls.ok("diff_inequivalent")
    assert result["equivalent"] is False
    assert result["status"] == "inequivalent"
    assert (result["spec_a"], result["spec_b"]) == ("withdraw", "withdraw")
    assert result["precondition_status"] == "unsat"  # same preconditions
    assert result["postcondition_status"] == "sat"
    assert result["precondition_disagreement"] is None
    disagreement = result["postcondition_disagreement"]
    assert disagreement["kind"] == "postcondition"
    balance, amount = disagreement["inputs"]["balance"], disagreement["inputs"]["amount"]
    output = disagreement["candidate_output"]
    assert strong_pre(balance, amount)
    # spec A (the complete contract) forbids the result, spec B (result >= 0) allows it
    assert (disagreement["spec_a_verdict"], disagreement["spec_b_verdict"]) == (
        "FORBIDS",
        "ALLOWS",
    )
    assert not strong_post(balance, amount, output)
    assert output >= 0
    finding = next(f for f in result["findings"] if f["kind"] == "POSTCONDITION_DISAGREEMENT")
    assert finding["witness"]["inputs"] == disagreement["inputs"]


def test_diff_of_equivalent_specs(calls: Session) -> None:
    result = calls.ok("diff_equivalent")
    assert result["equivalent"] is True
    assert result["status"] == "equivalent"
    assert (result["precondition_status"], result["postcondition_status"]) == ("unsat", "unsat")
    assert result["precondition_disagreement"] is None
    assert result["postcondition_disagreement"] is None


# ---------------------------------------------------------------------------
# verify_python_impl
# ---------------------------------------------------------------------------


def test_verify_proves_the_clean_implementation(calls: Session) -> None:
    result = calls.ok("verify_clean")
    assert result["all_verified"] is True
    [fn] = result["functions"]
    assert next(iter(fn)) == "function"  # the name comes first
    assert fn["function"] == "withdraw"
    assert fn["status"] == "verified_proven"
    assert fn["verified"] is True
    assert fn["mode"] == "symbolic"
    assert fn["counterexample"] is None


def test_verify_refutes_the_buggy_implementation(calls: Session) -> None:
    result = calls.ok("verify_buggy")
    assert result["all_verified"] is False
    [fn] = result["functions"]
    assert fn["status"] == "violated"
    assert fn["verified"] is False
    counterexample = fn["counterexample"]
    balance, amount = counterexample["inputs"]["balance"], counterexample["inputs"]["amount"]
    assert strong_pre(balance, amount)
    assert amount > balance
    assert counterexample["outputs"]["result"] == balance - amount
    assert fn["failing_clauses"]
    assert set(fn["failing_clauses"]) <= {
        "result >= 0",
        "implies(amount <= balance, result == balance - amount)",
        "implies(amount > balance, result == balance)",
    }
    assert [f["kind"] for f in fn["findings"]].count("IMPL_VIOLATION") == 1


# ---------------------------------------------------------------------------
# score_spec_rlvr
# ---------------------------------------------------------------------------


def test_score_of_the_gold_spec_is_1(calls: Session) -> None:
    reward = RewardBreakdown.model_validate(calls.ok("score_gold"))
    assert reward.validity_gate_passed
    assert reward.total_reward == 1.0
    assert reward.impl_consistency == 1.0
    assert reward.mks == 1.0
    assert reward.pre_equivalent is True
    assert reward.post_relation == "equivalent"


def test_score_of_the_weak_spec_is_below_the_trap_threshold(calls: Session) -> None:
    reward = RewardBreakdown.model_validate(calls.ok("score_weak"))
    assert reward.validity_gate_passed
    assert reward.total_reward < 0.85
    assert reward.post_relation == "gold_implies_candidate"
    assert reward.mks is not None
    assert reward.mks < 0.85


def test_score_of_an_unparsable_candidate_is_zero_not_a_tool_error(calls: Session) -> None:
    reward = RewardBreakdown.model_validate(calls.ok("score_unparsable_candidate"))
    assert reward.validity_gate_passed is False
    assert reward.gate_failure == "SPEC_PARSE_ERROR"
    assert reward.total_reward == 0.0


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

EXPECTED_ERRORS: dict[str, tuple[str, ...]] = {
    "audit_syntax_error": ("nothing was audited: source_code:4: invalid Python syntax",),
    "audit_unknown_fn": (
        "no spec'd function `deposit`",
        "functions with a contract that load: `withdraw`",
    ),
    "audit_no_contract": ("nothing was audited: no function in source_code has a contract",),
    "verify_syntax_error": ("source_code:4: invalid Python syntax: expected ':'",),
    "verify_unknown_fn": (
        "source_code: no module-level function `deposit`",
        "functions with a contract that load: `withdraw`",
    ),
    "verify_no_contract": ("nothing was verified: no function in source_code has a contract",),
    "diff_unknown_fn": ("no spec'd function `deposit` in source_a; spec'd functions: `withdraw`",),
    "diff_syntax_error": ("source_b:4: invalid Python syntax",),
    "diff_signature_mismatch": ("parameter",),
    "score_gold_syntax_error": ("gold_source:4: invalid Python syntax",),
    "score_gold_unknown_fn": (
        "gold_source: no module-level function `deposit`",
        "functions with a contract that load: `withdraw`",
    ),
    "unknown_argument": ("fn", "Extra inputs are not permitted"),
    "missing_argument": ("source_code", "Field required"),
    "min_mks_out_of_range": ("min_mks", "less than or equal to 1"),
    "wrong_type": ("source_code", "valid string"),
    "surrogate_fn_name": ("no spec'd function `\\ud83d`",),
    "fn_name_json_list": ("source_code: no module-level function `[1]`",),
    "min_mks_true": ("min_mks", "Input should be a valid number"),
    "min_mks_text": ("min_mks", "Input should be a valid number"),
    "audit_only_unloadable": ("nothing was audited: source_code:4: `broken`",),
}


@pytest.mark.parametrize("key", sorted(EXPECTED_ERRORS))
def test_user_errors_are_tool_errors_with_a_clear_message(calls: Session, key: str) -> None:
    tool, _ = CALLS[key]
    result = calls.results[key]
    assert result.is_error is True
    assert result.structured_content is None
    text = error_text(result)
    assert text.startswith(f"Error executing tool {tool}: "), text
    for fragment in EXPECTED_ERRORS[key]:
        assert fragment in text, text
    assert "internal error" not in text
    text.encode("utf-8")  # never a lone surrogate (it is escaped)


def test_the_session_keeps_serving_after_errors_and_an_internal_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An unexpected exception (a bug) is a tool error naming it; the server keeps serving."""

    def broken(*args: object, **kwargs: object) -> object:
        raise RuntimeError("an internal bug")

    monkeypatch.setattr(api, "diff_sources", broken)

    async def session(client: Client) -> tuple[CallToolResult, CallToolResult, ListToolsResult]:
        failed = await client.call_tool(
            "diff_python_specs", {"source_a": WITHDRAW, "source_b": WITHDRAW, "fn_name": "withdraw"}
        )
        after = await client.call_tool("verify_python_impl", {"source_code": WITHDRAW})
        return failed, after, await client.list_tools()

    with caplog.at_level("ERROR", logger=server_module.__name__):
        failed, after, listing = run(session)
    assert failed.is_error is True
    text = error_text(failed)
    assert "internal error: RuntimeError: an internal bug" in text
    assert "bug in Custodes" in text
    assert any(record.exc_info for record in caplog.records)  # the traceback is logged
    assert structured(after)["all_verified"] is True
    assert [tool.name for tool in listing.tools] == list(TOOL_NAMES)


# ---------------------------------------------------------------------------
# JSON safety and determinism
# ---------------------------------------------------------------------------


def test_every_result_is_strict_json_and_matches_its_output_schema(calls: Session) -> None:
    tools = tools_by_name(calls.listing)
    for key, result in calls.results.items():
        wire = result.model_dump(mode="json", by_alias=True, exclude_none=True)
        json.dumps(wire, allow_nan=False)  # no NaN/inf, no int too long to print
        result.model_dump_json(by_alias=True).encode("utf-8")  # no lone surrogate
        if result.is_error:
            continue
        tool, _ = CALLS[key]
        schema = tools[tool].output_schema
        assert schema is not None
        jsonschema.Draft202012Validator(schema).validate(result.structured_content)
        assert json.loads(error_text(result)) == result.structured_content  # text = the JSON


def test_huge_ints_and_non_finite_floats_are_made_json_safe(calls: Session) -> None:
    [huge] = calls.ok("verify_huge")["functions"]
    assert huge["status"] == "violated"
    assert huge["counterexample"]["outputs"]["result"] == HUGE_TEXT
    [infinite] = calls.ok("verify_infinite")["functions"]
    assert infinite["status"] == "violated"
    assert infinite["counterexample"]["outputs"]["result"] is None  # inf -> null


def test_json_safe_values() -> None:
    safe = server_module._json_safe(
        {
            "nan": math.nan,
            "inf": [math.inf, -math.inf, 1.5],
            "huge": -(10**5000),
            "text\udcff": ("a\ud83d", True, None, 3),
        }
    )
    assert safe == {
        "nan": None,
        "inf": [None, None, 1.5],
        "huge": "-<int with 5001 decimal digits>",
        "text\\udcff": ["a\\ud83d", True, None, 3],
    }
    json.dumps(safe, allow_nan=False).encode("utf-8")
    with pytest.raises(TypeError, match="not JSON data: object"):
        server_module._json_safe(object())


def test_structured_results_are_deterministic(calls: Session) -> None:
    """The same calls in a new session give identical results (except ``elapsed_ms``)."""

    async def session(client: Client) -> dict[str, CallToolResult]:
        return {key: await client.call_tool(*CALLS[key]) for key in DETERMINISM_KEYS}

    again = run(session)
    for key in DETERMINISM_KEYS:
        first, second = calls.ok(key), structured(again[key])
        assert without_elapsed(second) == without_elapsed(first), key
        assert without_elapsed(json.loads(error_text(again[key]))) == without_elapsed(first)


# ---------------------------------------------------------------------------
# Serialised execution
# ---------------------------------------------------------------------------


def test_concurrent_calls_run_one_at_a_time_in_worker_threads(
    calls: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SDK runs the tools in worker threads; the server's lock lets one run at a time.

    The spy passes every call through to the real ``api.verify_source`` and only
    records how many run at once (with a short pause that would make any overlap
    visible).
    """
    real = api.verify_source
    guard = threading.Lock()
    active = 0
    peak = 0
    threads: list[threading.Thread] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
            threads.append(threading.current_thread())
        try:
            time.sleep(0.2)
            return real(*args, **kwargs)
        finally:
            with guard:
                active -= 1

    monkeypatch.setattr(api, "verify_source", spy)
    keys = ("verify_clean", "verify_buggy", "verify_clean", "verify_buggy")

    async def session(client: Client) -> list[CallToolResult]:
        results: list[CallToolResult | None] = [None] * len(keys)

        async def one(index: int) -> None:
            results[index] = await client.call_tool(*CALLS[keys[index]])

        async with anyio.create_task_group() as group:
            for index in range(len(keys)):
                group.start_soon(one, index)
        return [result for result in results if result is not None]

    results = run(session)
    assert len(results) == len(keys)
    assert peak == 1
    assert len(threads) == len(keys)
    assert all(thread is not threading.main_thread() for thread in threads)
    for key, result in zip(keys, results, strict=True):
        assert without_elapsed(structured(result)) == without_elapsed(calls.ok(key))


class _NoLock:
    """Stands in for ``_ENGINE_LOCK`` and lets every caller through."""

    def acquire(self, timeout: float = -1) -> bool:
        return True

    def release(self) -> None:
        pass


def test_without_the_lock_the_sdk_would_overlap_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """The server is what serialises the calls: the SDK itself runs them concurrently.

    The lock is replaced by a no-op, the server's limiter of worker threads is
    widened to two, and the engine call is replaced by a probe that meets a
    second call at a barrier, then fails as a user error; the real engines
    never run concurrently.  If the SDK ran calls one after another, the
    barrier would time out and the calls would report it.
    """
    barrier = threading.Barrier(2, timeout=SESSION_TIMEOUT_S / 4)

    def probe(*args: Any, **kwargs: Any) -> Any:
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            raise CustodesError("the calls did not overlap") from None
        raise CustodesError("the calls overlapped")

    monkeypatch.setattr(server_module, "_ENGINE_LOCK", _NoLock())
    monkeypatch.setattr(server_module, "_TOOL_THREADS", 2)  # calls also wait for a thread
    monkeypatch.setattr(api, "verify_source", probe)

    async def session(client: Client) -> list[CallToolResult]:
        results: list[CallToolResult] = []

        async def one() -> None:
            results.append(await client.call_tool(*CALLS["verify_clean"]))

        async with anyio.create_task_group() as group:
            group.start_soon(one)
            group.start_soon(one)
        return results

    results = run(session)
    assert [error_text(result) for result in results] == [
        "Error executing tool verify_python_impl: the calls overlapped"
    ] * 2


def test_the_modern_protocol_path_serves_the_same_tools() -> None:
    """``Client``'s default mode (no initialize handshake on 2026 protocol versions) works too."""

    async def main() -> tuple[list[str], CallToolResult]:
        with anyio.fail_after(SESSION_TIMEOUT_S):
            async with Client(build_server(CONFIG)) as client:
                names = [tool.name for tool in (await client.list_tools()).tools]
                return names, await client.call_tool(*CALLS["verify_clean"])

    names, result = anyio.run(main)
    assert names == list(TOOL_NAMES)
    assert structured(result)["all_verified"] is True


# ---------------------------------------------------------------------------
# The real stdio server
# ---------------------------------------------------------------------------


@dataclass
class StdioRun:
    """What a stdio session against a subprocess observed."""

    server_name: str
    server_version: str
    tool_names: list[str]
    result: CallToolResult | None
    transport_errors: list[Exception]
    stderr: str


def stdio_session(
    args: list[str], call: tuple[str, dict[str, Any]] | None, workdir: Path
) -> StdioRun:
    """Start ``python <args>`` as a stdio MCP server and talk to it with the SDK's stdio client."""
    transport_errors: list[Exception] = []

    async def record(message: object) -> None:
        if isinstance(message, Exception):  # e.g. a stdout line that is not JSON-RPC
            transport_errors.append(message)

    params = StdioServerParameters(
        command=sys.executable, args=args, env=dict(os.environ), cwd=str(workdir)
    )
    stderr_path = workdir / "server-stderr.txt"

    async def main() -> StdioRun:
        with anyio.fail_after(SESSION_TIMEOUT_S), stderr_path.open("w") as errlog:
            async with Client(
                stdio_client(params, errlog=errlog),
                mode="legacy",
                message_handler=record,
                read_timeout_seconds=SESSION_TIMEOUT_S,
            ) as client:
                info = client.server_info
                assert info is not None
                names = [tool.name for tool in (await client.list_tools()).tools]
                result = await client.call_tool(*call) if call is not None else None
        return StdioRun(
            info.name,
            info.version,
            names,
            result,
            transport_errors,
            stderr_path.read_text(encoding="utf-8", errors="replace"),
        )

    return anyio.run(main)


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    """An empty working directory for the server process (not the repository)."""
    path = tmp_path / "work"
    path.mkdir()
    return path


def test_custodes_mcp_serves_over_stdio(workdir: Path) -> None:
    """``python -m custodes.cli mcp``: initialize, tools/list and one tools/call over real pipes."""
    call = ("audit_python_spec", {"source_code": WITHDRAW, "min_mks": 1.0})
    observed = stdio_session(["-m", "custodes.cli", "mcp"], call, workdir)
    assert (observed.server_name, observed.server_version) == (SERVER_NAME, __version__)
    assert observed.tool_names == list(TOOL_NAMES)
    assert observed.result is not None
    result = structured(observed.result)
    assert result["passed"] is True
    assert result["functions"][0]["mutation"]["mks"] == 1.0
    assert observed.transport_errors == []  # stdout carried nothing but protocol messages
    assert "Traceback" not in observed.stderr, observed.stderr


def test_the_server_module_runs_as_a_script(workdir: Path) -> None:
    """``python -m custodes.mcp_server`` is an equivalent way to start the server."""
    observed = stdio_session(["-m", "custodes.mcp_server"], None, workdir)
    assert observed.server_name == SERVER_NAME
    assert observed.tool_names == list(TOOL_NAMES)
    assert observed.transport_errors == []


def test_results_do_not_depend_on_the_server_config_object(calls: Session) -> None:
    """``audit_python_spec``'s ``min_mks`` replaces the configured one, per call only."""
    weak = calls.ok("audit_weak")
    clean = calls.ok("audit_clean")
    assert weak["min_mks"] == CONFIG.min_mks == 0.85
    assert clean["min_mks"] == 1.0
    assert weak["functions"][0]["mutation"]["min_mks"] == 0.85


# ---------------------------------------------------------------------------
# Arguments are taken as sent; errors name the argument
# ---------------------------------------------------------------------------


def test_fn_name_is_taken_verbatim_even_when_it_reads_as_json(calls: Session) -> None:
    """``fn_name="null"`` names the function ``null``; the SDK must not JSON-parse it to None."""
    verified = calls.ok("verify_null_name")
    assert [(fn["function"], fn["status"]) for fn in verified["functions"]] == [
        ("null", "verified_proven")
    ]
    assert verified["all_verified"] is True  # `other`, which is violated, was not verified
    audited = calls.ok("audit_null_name")
    assert [fn["function"] for fn in audited["functions"]] == ["null"]
    assert not any("`other`" in reason for reason in audited["failure_reasons"])
    assert [unit.spec.name for unit in load_python_source(NULL_NAMED, fn_name="null")] == ["null"]


def test_min_mks_accepts_json_numbers_only(calls: Session) -> None:
    """``true`` and ``"0.5"`` are rejected (EXPECTED_ERRORS); an integer is a JSON number."""
    assert calls.ok("audit_int_min_mks")["min_mks"] == 0.0
    for key in ("min_mks_true", "min_mks_text"):
        assert calls.results[key].is_error is True, key


def test_unreadable_witness_values_are_not_called_no_arguments(calls: Session) -> None:
    """Z3's witness has thousands of digits: the steps say so instead of "on no arguments"."""
    result = calls.ok("audit_unreadable")
    [fn] = result["functions"]
    assert fn["verification"]["status"] == "violated"
    counterexample = fn["verification"]["counterexample"]
    assert counterexample["inputs"] == {}
    assert "could not be read" in counterexample["note"]
    steps = result["next_steps"]
    assert steps[0].startswith(
        "`g`: the implementation violates the contract on an input Z3 found whose values could "
        f"not be read ({counterexample['note']}); failing postcondition: `result == x + 1`."
    )
    survivors = fn["mutation"]["survivors"]
    assert survivors, fn["mutation"]
    for survivor in survivors:
        note = survivor["witness"]["note"]
        assert any(
            f"mutant {survivor['mutant_id']} survives" in step
            and f"on an input Z3 found whose values could not be read ({note})" in step
            for step in steps
        ), survivor
    assert not any("no arguments" in step for step in steps)


# ---------------------------------------------------------------------------
# Cancellation: an abandoned call stops its work and frees the server
# ---------------------------------------------------------------------------

SPIN_CONFIG = AuditConfig(
    timeout_ms=10_000, dynamic_samples=5, exec_timeout_s=3600.0, exec_total_timeout_s=3600.0
)
"""Each call of ``spin`` may run for an hour: only a cancellation ends it sooner."""

CANCEL_GUARD_S = 1200
"""Hang guard (not a timing assertion): far below the hour an uncancelled ``spin`` call holds
the server, far above what the calls need on a loaded host."""


def spin_source(marker: Path) -> str:
    return SPIN_TEMPLATE.format(marker=str(marker))


def worker_pids(marker: Path) -> list[int]:
    """The pids ``spin`` recorded (each sandbox worker that started a call)."""
    if not marker.exists():
        return []
    return [int(line) for line in marker.read_text(encoding="ascii").split()]


def is_running_worker(pid: int) -> bool:
    """Whether ``pid`` is still a live sandbox worker process (not reaped, not a zombie)."""
    try:
        status = Path(f"/proc/{pid}/status").read_text(encoding="ascii", errors="replace")
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    zombie = any(line.startswith("State:\tZ") for line in status.splitlines())
    return not zombie and b"custodes.runtime.worker" in cmdline


async def wait_for_pid(marker: Path) -> int:
    """Wait (under the caller's guard) until ``spin`` has recorded its worker's pid."""
    while not worker_pids(marker):
        await anyio.sleep(0.05)
    return worker_pids(marker)[0]


@pytest.mark.skipif(not Path("/proc/self/status").exists(), reason="needs Linux /proc")
def test_a_cancelled_call_stops_its_sandbox_worker_and_frees_the_server(tmp_path: Path) -> None:
    """The client cancels a call whose implementation never returns; the next call is served.

    Without cancellation the spinning call would hold the engine lock for an hour
    (``SPIN_CONFIG``), and the guard would fail the test.
    """
    marker = tmp_path / "spin.pids"
    cancelled_ok: list[bool] = []

    async def main() -> tuple[CallToolResult, int]:
        with anyio.fail_after(CANCEL_GUARD_S):
            async with Client(build_server(SPIN_CONFIG), mode="legacy") as client:
                scope = anyio.CancelScope()

                async def spin_call() -> None:
                    with scope:
                        await client.call_tool(
                            "verify_python_impl", {"source_code": spin_source(marker)}
                        )
                    cancelled_ok.append(scope.cancelled_caught)

                async with anyio.create_task_group() as group:
                    group.start_soon(spin_call)
                    pid = await wait_for_pid(marker)
                    scope.cancel()  # the client sends notifications/cancelled
                after = await client.call_tool(*CALLS["verify_clean"])
                return after, pid

    after, pid = anyio.run(main)
    assert cancelled_ok == [True]
    assert structured(after)["all_verified"] is True
    assert not is_running_worker(pid)  # killed and reaped before the lock was released
    assert len(worker_pids(marker)) == 1  # no further input of the cancelled call ran


def test_cancellation_tokens_stop_solver_queries_and_api_calls() -> None:
    """The token API itself: a cancelled scope raises instead of answering ``unknown``."""
    import z3

    from custodes import solver
    from custodes.cancellation import CancellationToken, cancellation_scope, check_cancelled
    from custodes.errors import OperationCancelled

    x = z3.Int("x")
    token = CancellationToken()
    calls_made: list[str] = []
    with cancellation_scope(token):
        assert solver.check([x > 0], CONFIG).status.value == "sat"
        with token.interrupter(lambda: calls_made.append("interrupted")):
            token.cancel()
        token.cancel()  # idempotent: the interrupter ran once
        assert calls_made == ["interrupted"]
        with pytest.raises(OperationCancelled):
            solver.check([x > 0], CONFIG)
        with pytest.raises(OperationCancelled):
            check_cancelled()
        with pytest.raises(OperationCancelled):
            api.verify_source(WITHDRAW, config=CONFIG)
        with token.interrupter(lambda: calls_made.append("at once")):
            pass  # registered after the cancellation: called immediately
        assert calls_made == ["interrupted", "at once"]
    check_cancelled()  # outside the scope nothing is cancelled
    assert not issubclass(OperationCancelled, Exception)  # never swallowed as an engine error


class _ReleaseProbe:
    """Stands in for ``_ENGINE_LOCK`` and records, at each release, whether a probe is alive."""

    def __init__(self, alive: Callable[[], bool]) -> None:
        self._lock = threading.Lock()
        self._alive = alive
        self.alive_at_release: list[bool] = []

    def acquire(self, timeout: float = -1) -> bool:
        return self._lock.acquire(timeout=timeout)

    def release(self) -> None:
        self.alive_at_release.append(self._alive())
        self._lock.release()


@pytest.mark.parametrize("failure", ["cancelled", "user error", "tool error", "bug"])
def test_a_failed_call_frees_its_z3_terms_before_the_lock_is_released(
    failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding CANCEL-5: nothing of a failed call's engine work outlives the lock.

    The work holds a term of Z3's main context in a local variable and fails.
    If the exception (whose traceback holds that frame) were passed on with the
    tool error, the term would be freed later by another thread, after the lock
    was released, while the next call builds terms in the same context.
    """
    import weakref

    import z3

    from custodes.cancellation import CancellationToken, check_cancelled

    held: list[weakref.ref[z3.ArithRef]] = []
    token = CancellationToken()

    def work() -> None:
        term = z3.Int("held_by_an_engine_frame") * 2 + 1
        held.append(weakref.ref(term))
        if failure == "cancelled":
            token.cancel()
            check_cancelled()
        elif failure == "user error":
            raise CustodesError("a user error")
        elif failure == "tool error":
            raise server_module.ToolError("nothing has a contract")
        raise RuntimeError("an internal bug")

    probe = _ReleaseProbe(lambda: held[0]() is not None)
    monkeypatch.setattr(server_module, "_ENGINE_LOCK", probe)
    with pytest.raises(server_module.ToolError) as raised:
        server_module._locked(work, token)
    assert probe.alive_at_release == [False]
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None


def test_a_call_cancelled_after_its_work_finished_reports_nothing() -> None:
    from custodes.cancellation import CancellationToken

    token = CancellationToken()

    def work() -> str:
        token.cancel()  # lands after the last check inside the work
        return "a verdict"

    with pytest.raises(server_module.ToolError, match="cancelled"):
        server_module._locked(work, token)


CHECKED_TEMPLATE = (
    HEADER
    + """@requires("n >= 0")
@ensures("forall('k', 0, 1000000, result + k >= k)")
@ensures("forall('k', 0, 1000000, result * k >= 0)")
@ensures("forall('k', 0, 1000000, k - result <= k)")
def digits(n: int) -> int:
    with open({marker!r}, "a") as handle:
        handle.write("ran\\n")
    return len(str(n))
"""
)
"""Dynamic mode (file I/O and ``str``); each sample's output is checked against three million-index
quantifiers in Python, so checking the outputs of 200 samples takes far longer than the guard."""

CHECKED_CONFIG = AuditConfig(timeout_ms=10_000, dynamic_samples=200)


def test_a_call_cancelled_while_its_outputs_are_checked_frees_the_server(tmp_path: Path) -> None:
    """Review finding CANCEL-1: a cancellation stops Custodes' own Python work too.

    The cancellation lands when every sample has run in the sandbox and the
    engine checks the outputs against the postconditions in Python.  Without a
    checkpoint there, the next call would wait for that check to finish.
    """
    marker = tmp_path / "ran.txt"
    source = CHECKED_TEMPLATE.format(marker=str(marker))
    cancelled_ok: list[bool] = []

    def samples_run() -> int:
        return len(marker.read_text(encoding="ascii").split()) if marker.exists() else 0

    async def main() -> CallToolResult:
        with anyio.fail_after(CANCEL_GUARD_S):
            async with Client(build_server(CHECKED_CONFIG), mode="legacy") as client:
                scope = anyio.CancelScope()

                async def checked_call() -> None:
                    with scope:
                        await client.call_tool("verify_python_impl", {"source_code": source})
                    cancelled_ok.append(scope.cancelled_caught)

                async with anyio.create_task_group() as group:
                    group.start_soon(checked_call)
                    while samples_run() < CHECKED_CONFIG.dynamic_samples:
                        await anyio.sleep(0.05)
                    scope.cancel()
                return await client.call_tool(*CALLS["verify_clean"])

    after = anyio.run(main)
    assert cancelled_ok == [True]
    assert structured(after)["all_verified"] is True


# ---------------------------------------------------------------------------
# The real stdio transport: unreadable requests, cancellation, disconnect
# ---------------------------------------------------------------------------


class RawServer:
    """A stdio MCP server subprocess driven with raw JSON-RPC lines."""

    def __init__(self, script: Path, workdir: Path, stderr: Path) -> None:
        self._errors = stderr.open("wb")
        self.process = subprocess.Popen(
            [sys.executable, str(script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._errors,
            cwd=workdir,
        )
        self._lines: queue.Queue[bytes | None] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.unmatched: list[dict[str, Any]] = []

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def send(self, message: dict[str, Any] | str) -> None:
        assert self.process.stdin is not None
        text = message if isinstance(message, str) else json.dumps(message)
        self.process.stdin.write(text.encode("utf-8", "surrogatepass") + b"\n")
        self.process.stdin.flush()

    def response(self, request_id: int | None) -> dict[str, Any]:
        """The next response with ``request_id`` (hang guard: :data:`CANCEL_GUARD_S`)."""
        while True:
            line = self._lines.get(timeout=CANCEL_GUARD_S)
            assert line is not None, "the server closed stdout"
            message: dict[str, Any] = json.loads(line)
            if message.get("id") == request_id and "method" not in message:
                return message
            self.unmatched.append(message)

    def close(self) -> int:
        """Close stdin (the client disconnects) and wait for the server to exit."""
        assert self.process.stdin is not None
        self.process.stdin.close()
        code = self.process.wait(timeout=CANCEL_GUARD_S)
        self._errors.close()
        return code


def initialize(server: RawServer) -> None:
    server.send(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "raw-test", "version": "0"},
            },
        }
    )
    assert server.response(1)["result"]["serverInfo"]["name"] == SERVER_NAME
    server.send({"jsonrpc": "2.0", "method": "notifications/initialized"})


def tool_call(request_id: int, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }


@pytest.mark.skipif(not Path("/proc/self/status").exists(), reason="needs Linux /proc")
def test_the_stdio_server_answers_every_request_and_stops_abandoned_work(
    tmp_path: Path, workdir: Path
) -> None:
    """Over real pipes (the transport ``custodes mcp`` uses, with a long sandbox limit):

    * a request the SDK's JSON parser rejects (a lone surrogate escape, a
      5000-digit number) is answered with a JSON-RPC error carrying its id, and
      a line that is not JSON with id ``null``; the session keeps serving;
    * ``fn_name="null"`` selects the function ``null``;
    * a cancelled call stops its sandbox worker and the next call is answered;
      the cancelled call gets no response;
    * closing stdin during a call stops its worker and ends the server;
    * the server writes nothing into its working directory.
    """
    script = tmp_path / "serve.py"
    script.write_text(
        "from custodes.config import AuditConfig\n"
        "from custodes.mcp_server import main\n"
        f"main(AuditConfig.model_validate_json({SPIN_CONFIG.model_dump_json()!r}))\n",
        encoding="utf-8",
    )
    server = RawServer(script, workdir, tmp_path / "stderr.txt")
    try:
        initialize(server)
        server.send(
            '{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"verify_python_impl",'
            '"arguments":{"source_code":"x = 1\\n","fn_name":"\\udcff"}}}'
        )
        lone = server.response(7)
        assert lone["error"]["code"] == -32700
        assert "lone surrogate" in lone["error"]["message"]
        server.send(
            '{"jsonrpc":"2.0","id":8,"method":"tools/call","params":{"name":"audit_python_spec",'
            '"arguments":{"source_code":"x = 1\\n","min_mks":1' + "0" * 5000 + "}}}"
        )
        assert server.response(8)["error"]["code"] == -32700
        server.send("this is not JSON")
        assert server.response(None)["error"]["code"] == -32700

        server.send(
            tool_call(9, "verify_python_impl", {"source_code": NULL_NAMED, "fn_name": "null"})
        )
        named = server.response(9)["result"]["structuredContent"]
        assert [fn["function"] for fn in named["functions"]] == ["null"]

        server.send(tool_call(10, "verify_python_impl", {"source_code": LOOP_SUM}))
        loop = server.response(10)["result"]["structuredContent"]
        assert loop["functions"][0]["status"] == "verified_bounded"

        marker = tmp_path / "spin.pids"
        server.send(tool_call(11, "verify_python_impl", {"source_code": spin_source(marker)}))
        first = anyio.run(_wait_for_pid_guarded, marker)
        server.send(
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 11}}
        )
        server.send(tool_call(12, "verify_python_impl", {"source_code": WITHDRAW}))
        assert server.response(12)["result"]["structuredContent"]["all_verified"] is True
        assert not is_running_worker(first)
        assert all(message.get("id") != 11 for message in server.unmatched)

        again = tmp_path / "spin-again.pids"
        server.send(tool_call(13, "verify_python_impl", {"source_code": spin_source(again)}))
        second = anyio.run(_wait_for_pid_guarded, again)
    finally:
        code = server.close()
    assert code == 0
    assert not is_running_worker(second)  # the disconnect ended the abandoned call's worker
    assert sorted(path.name for path in workdir.iterdir()) == []  # no .hypothesis cache
    stderr = (tmp_path / "stderr.txt").read_text(encoding="utf-8", errors="replace")
    assert "Traceback" not in stderr, stderr
    assert "unreadable JSON-RPC message" in stderr


async def _wait_for_pid_guarded(marker: Path) -> int:
    with anyio.fail_after(CANCEL_GUARD_S):
        return await wait_for_pid(marker)


def collect_responses(server: RawServer, request_ids: set[int]) -> dict[int, dict[str, Any]]:
    """The responses to ``request_ids``, in whatever order they come (hang guard per line)."""
    found: dict[int, dict[str, Any]] = {}
    for message in list(server.unmatched):
        if message.get("id") in request_ids and "method" not in message:
            found[message["id"]] = message
            server.unmatched.remove(message)
    while len(found) < len(request_ids):
        line = server._lines.get(timeout=CANCEL_GUARD_S)
        assert line is not None, "the server closed stdout"
        message = json.loads(line)
        if message.get("id") in request_ids and "method" not in message:
            found[message["id"]] = message
        else:
            server.unmatched.append(message)
    return found


QUEUED_CALLS = 45
"""Calls queued behind a running one: more than the 40 threads of anyio's default thread pool."""


@pytest.mark.skipif(not Path("/proc/self/status").exists(), reason="needs Linux /proc")
def test_many_queued_calls_leave_the_stdio_transport_responsive(
    tmp_path: Path, workdir: Path
) -> None:
    """Review finding MCP-E2E-1: queued calls must not take the transport's threads.

    The stdio transport reads stdin and writes stdout through anyio's default
    thread pool (40 threads).  With more than that many calls waiting behind a
    running one, a ping and a cancellation sent after them are still read and
    acted on at once; the spinning call (an hour long, ``SPIN_CONFIG``) would
    otherwise hold every later line until the guard fails.
    """
    script = tmp_path / "serve.py"
    script.write_text(
        "from custodes.config import AuditConfig\n"
        "from custodes.mcp_server import main\n"
        f"main(AuditConfig.model_validate_json({SPIN_CONFIG.model_dump_json()!r}))\n",
        encoding="utf-8",
    )
    server = RawServer(script, workdir, tmp_path / "stderr.txt")
    queued = set(range(100, 100 + QUEUED_CALLS))
    try:
        initialize(server)
        marker = tmp_path / "spin.pids"
        server.send(tool_call(2, "verify_python_impl", {"source_code": spin_source(marker)}))
        pid = anyio.run(_wait_for_pid_guarded, marker)
        for request_id in sorted(queued):
            server.send(tool_call(request_id, "verify_python_impl", {"source_code": "x = 1\n"}))
        server.send({"jsonrpc": "2.0", "id": 3, "method": "ping"})
        assert server.response(3)["result"] == {}
        server.send(
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}}
        )
        answers = collect_responses(server, queued)
    finally:
        code = server.close()
    assert code == 0
    assert not is_running_worker(pid)
    assert all(answer["result"]["isError"] is True for answer in answers.values())
    assert all(message.get("id") != 2 for message in server.unmatched)  # cancelled: no reply


@pytest.mark.parametrize(
    ("raw_id", "echoed"),
    [("2.0", 2), ("-0.0", 0), ("1.5", None), ("null", None), ("true", None), ("{}", None)],
)
def test_a_request_whose_id_is_not_a_string_or_integer_gets_an_error(
    raw_id: str, echoed: int | None
) -> None:
    """Review finding MCP-E2E-2: the SDK reads such a request as a notification and drops it."""
    line = '{"jsonrpc":"2.0","id":' + raw_id + ',"method":"ping"}'
    readable, reply = server_module._unreadable_reply(line)
    assert readable is False
    assert reply is not None
    data = reply.model_dump(mode="json", by_alias=True)
    assert data["id"] == echoed
    assert data["error"]["code"] == -32600
    assert "string or an integer" in data["error"]["message"]


def test_notifications_and_well_formed_requests_still_pass_through() -> None:
    for line in (
        '{"jsonrpc":"2.0","method":"notifications/initialized"}',
        '{"jsonrpc":"2.0","id":7,"method":"ping"}',
        '{"jsonrpc":"2.0","id":"seven","method":"ping"}',
    ):
        assert server_module._unreadable_reply(line) == (True, None)


MARKED = (
    HEADER
    + """@requires("x >= 0")
@ensures("result == x")
def mark(x: int) -> int:
    with open({marker!r}, "a") as handle:
        handle.write("ran\\n")
    return x
"""
)
"""An implementation that leaves a trace when it runs."""


def test_requests_whose_id_the_sdk_cannot_read_are_answered_over_stdio(
    tmp_path: Path, workdir: Path
) -> None:
    """Over real pipes: the client gets an error instead of waiting forever; nothing runs."""
    script = tmp_path / "serve.py"
    script.write_text("from custodes.mcp_server import main\nmain()\n", encoding="utf-8")
    marker = tmp_path / "ran.txt"
    call = tool_call(0, "verify_python_impl", {"source_code": MARKED.format(marker=str(marker))})
    server = RawServer(script, workdir, tmp_path / "stderr.txt")
    try:
        initialize(server)
        server.send(json.dumps(call).replace('"id": 0', '"id": 2.0'))
        assert server.response(2)["error"]["code"] == -32600
        server.send('{"jsonrpc": "2.0", "id": null, "method": "tools/list"}')
        assert server.response(None)["error"]["code"] == -32600
        server.send('{"jsonrpc": "2.0", "id": true, "method": "ping"}')
        assert server.response(None)["error"]["code"] == -32600
        server.send({"jsonrpc": "2.0", "id": 3, "method": "ping"})
        assert server.response(3)["result"] == {}
    finally:
        code = server.close()
    assert code == 0
    assert not marker.exists()  # the request with the unreadable id was not executed
    stderr = (tmp_path / "stderr.txt").read_text(encoding="utf-8", errors="replace")
    assert "unreadable JSON-RPC message" in stderr
