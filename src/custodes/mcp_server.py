"""The Custodes MCP stdio server (SPECS.md §8.2, ARCHITECTURE.md §4.8).

Five tools let a coding agent (Claude Code, Cursor, ...) call Custodes while it
writes code:

* ``audit_python_spec``: Engines 1, 4 and 2 on a Python module, with the CI
  verdict (:attr:`~custodes.reporting.models.AuditReport.passed`), the reasons
  it fails, surviving mutants with diffs and witnesses, and ``next_steps``;
* ``diff_python_specs``: Engine 3 equivalence of one function's contract in two
  sources, with the distinguishing witnesses;
* ``verify_python_impl``: Engine 4 only;
* ``score_spec_rlvr``: the RLVR reward of a candidate contract against a gold one;
* ``audit_tests``: the static checks and mutation testing of a project's test suite
  (``custodes audit-tests``), summarised by :mod:`custodes.mcp_test_audit`.  Unlike the
  other four, it takes paths in the project, because tests need their project to run.

Each tool is a thin adapter over :mod:`custodes.api`.  Inputs are typed and
described, and unknown argument names are rejected (``additionalProperties:
false``), so a misspelt ``fn_name`` is an error rather than a silently ignored
argument.  Arguments are validated exactly as sent: the SDK's habit of parsing
string arguments as JSON is switched off (``fn_name="null"`` names the function
``null``), and ``min_mks`` must be a JSON number (``true`` and ``"0.5"`` are
rejected).  Outputs are pydantic models, so the SDK publishes an
``outputSchema`` per tool and returns ``structuredContent`` (plus the same JSON
as text).  Load errors and tool errors locate problems by argument name
(``source_code:7: ...``, ``gold_source: ...``).

**Errors.**  A user error (a :class:`~custodes.errors.CustodesError`: source
that does not parse, an unknown ``fn_name``, incompatible signatures, ...) and an
input in which nothing has a contract are returned as an MCP tool error
(``isError``) with the message; an unexpected exception is a tool error that
names the exception type (its traceback goes to stderr).  The server never
stops because of a tool call.  ``score_spec_rlvr`` follows the reward's own
rule instead: a candidate that does not parse scores ``0.0`` with
``gate_failure`` ``SPEC_PARSE_ERROR``.

**JSON safety.**  Results are dumped with ``model_dump(mode="json")`` and made
safe like the CLI's JSON output (``cli._json_safe``): non-finite floats become
``null`` and an ``int`` too long for Python to print becomes ``"<int with N
decimal digits>"`` (:func:`~custodes.reporting.models.value_repr`).  In
addition, a lone surrogate in any string (a Z3 string witness, an echoed
argument) is written as a ``\\udXXX`` escape, because the transport encodes
messages as UTF-8 and would otherwise fail on it.  On the way in, the SDK's
JSON parser rejects a request that contains a lone surrogate escape or an
integer of more than 4300 digits, and it takes a request whose id is neither a
string nor an integer (``2.0``, ``null``, ``true``) for a notification; over
stdio such a request is answered with a JSON-RPC error carrying its id (or
``null``) (:func:`_serve_stdio`), never left unanswered.

**Serialised execution.**  Each tool runs its engine work in a worker thread,
so two requests can be in flight at once.  Z3 is not thread-safe: Custodes
builds its terms in Z3's global main context (:mod:`custodes.solver`
translates them into a fresh context per query, but building and translating
touch the shared one), and every query re-pins Z3's process-wide random seeds
(``z3.set_param``).  Two tools running at once could corrupt the main context or
make results depend on thread timing.  Every tool execution therefore holds one
module-level :data:`threading.Lock`; requests are answered one at a time while
the event loop stays responsive.  Calls waiting for their turn wait in the event
loop (a capacity limiter of one worker thread per server), not in worker
threads: the stdio transport reads stdin and writes stdout through the event
loop's default thread pool, which waiting calls would otherwise exhaust.  The
lock also covers the end of a failed call: the objects its engine work held
(Z3 terms of the main context among them) are freed before the lock is
released, never later by another thread.

**Cancellation.**  A request the client cancels (``notifications/cancelled``)
or abandons by disconnecting stops its engine work promptly
(:mod:`custodes.cancellation`): the running Z3 query is interrupted, the
sandbox worker and the processes it started are killed, the concrete checks of
sampled outputs stop, and the lock is released for the next call.  The cancelled request gets no response (the
protocol says so); nothing it computed is reported.  ``custodes mcp`` exits
once the client closes stdin, after the cancelled work has cleaned up.

**stdout.**  stdout carries the protocol and nothing else: this module never
prints, the SDK's log handler writes to stderr, the sandbox worker's stdout and
stderr go to files in its scratch directory, and while serving the SDK (mcp
2.x) points file descriptor 1 at stderr so stray writes cannot corrupt the
stream.

The server is built with the installed MCP SDK: ``mcp.server.mcpserver.MCPServer``
(mcp 2.x), falling back to ``mcp.server.fastmcp.FastMCP`` for mcp 1.x (ADR 0006).
The test suite runs against the installed 2.x.  The 1.x path was checked by hand
(not in the test suite): building the server and calling tools works with mcp
1.10.0, 1.12.0, 1.20.0 and 1.26.0, and the stdio transport with 1.10.0 and
1.26.0; with mcp 1.9.4 :func:`build_server` fails (its ``Tool.from_function``
has no ``title`` argument).  Cancellation was not checked on 1.x.  ``custodes mcp`` runs :func:`main`
(``cli.mcp_entry_point``); tests use :func:`build_server` with an in-memory client.
This module imports neither the optional LLM SDKs nor anything that does.
"""

from __future__ import annotations

import gc
import io
import json
import logging
import math
import os
import sys
import threading
import traceback
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Final, TypeVar, cast

import anyio
import anyio.to_thread
from mcp.types import ToolAnnotations
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    ValidationError,
    create_model,
)

from custodes import __version__, api
from custodes.adapters.python_adapter import PythonAdapter, load_python_source
from custodes.api import SOURCE_WITHOUT_PATH
from custodes.bench.schema import RewardBreakdown
from custodes.cancellation import CancellationToken, cancellation_scope
from custodes.config import DEFAULT_CONFIG, AuditConfig
from custodes.errors import CustodesError, OperationCancelled, SpecParseError
from custodes.ir.module_scope import ContractLibrary
from custodes.ir.parser import RESULT_NAME
from custodes.mcp_test_audit import AuditTestsResult, audit_tests_result
from custodes.reporting.models import (
    AnalysisMode,
    AuditReport,
    CheckOutcome,
    Disagreement,
    EquivalenceReport,
    EquivalenceStatus,
    Finding,
    FindingKind,
    FunctionAudit,
    MutantResult,
    MutantStatus,
    MutationReport,
    SandboxReport,
    Severity,
    SolverStatus,
    VacuityReport,
    VerificationReport,
    VerificationStatus,
    Witness,
    agree,
    counted,
    int_too_long,
    value_repr,
)

try:
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.server.mcpserver.tools import Tool
    from mcp.server.mcpserver.utilities.func_metadata import FuncMetadata

    _SDK_ACCEPTS_VERSION = True
except ImportError:  # pragma: no cover - mcp 1.x (ADR 0006); the tests run against 2.x
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[attr-defined,no-redef]
    from mcp.server.fastmcp.exceptions import (  # type: ignore[import-not-found,no-redef]
        ToolError,
    )
    from mcp.server.fastmcp.tools import Tool  # type: ignore[import-not-found,no-redef]
    from mcp.server.fastmcp.utilities.func_metadata import (  # type: ignore[import-not-found,no-redef]
        FuncMetadata,
    )

    _SDK_ACCEPTS_VERSION = False
# A 1.x SDK too old for this server (no ToolAnnotations, imported first above) fails
# with an ImportError, which `custodes mcp` reports as "cannot start".
from mcp.server.stdio import stdio_server
from mcp.shared.message import SessionMessage
from mcp.types import ErrorData, JSONRPCError, JSONRPCMessage, JSONRPCNotification

try:
    from mcp.types import jsonrpc_message_adapter as _sdk_message_adapter
except ImportError:  # pragma: no cover - mcp 1.x, where JSONRPCMessage is a RootModel
    _sdk_message_adapter = TypeAdapter(JSONRPCMessage)

_MESSAGE_ADAPTER: Final[TypeAdapter[Any]] = _sdk_message_adapter
"""Validates one JSON-RPC message as the SDK's stdio reader does (the SDK's own adapter)."""

__all__ = [
    "CONTRACT_SYNTAX",
    "INSTRUCTIONS",
    "MAX_LISTED_MUTANTS",
    "SERVER_NAME",
    "TOOL_NAMES",
    "AuditResult",
    "DiffResult",
    "FunctionSummary",
    "MutationSummary",
    "VacuitySummary",
    "VerificationResult",
    "VerificationSummary",
    "VerifyResult",
    "build_server",
    "main",
]

SERVER_NAME: Final = "custodes"
"""The server's name in the MCP ``initialize`` result."""

TOOL_NAMES: Final = (
    "audit_python_spec",
    "diff_python_specs",
    "verify_python_impl",
    "score_spec_rlvr",
    "audit_tests",
)
"""The five tools, in the order ``tools/list`` returns them (SPECS.md §8.2; ``audit_tests``:
expansion spec v0.2, M5)."""

MAX_LISTED_MUTANTS: Final = 5
"""Surviving (and unclassified) mutants listed per function in an audit result."""

_ENGINE_LOCK: Final = threading.Lock()
"""Held for the whole of every tool execution: Z3 is not thread-safe (module docstring)."""

_TOOL_THREADS: Final = 1
"""Worker threads a server runs tool calls in at once; the other calls wait in the event loop."""

_LOGGER = logging.getLogger(__name__)

_M = TypeVar("_M", bound=BaseModel)
_T = TypeVar("_T")


# ---------------------------------------------------------------------------
# Texts the client sees
# ---------------------------------------------------------------------------

CONTRACT_SYNTAX: Final = (
    "Contract syntax (`from custodes import requires, ensures, spec_meta`): on a typed "
    "module-level `def` (parameter and return types int, float, bool, str, or list[T] of "
    'those), stack `@requires("<expr>")` preconditions over the parameters and '
    '`@ensures("<expr>")` postconditions over the parameters and `result` (`@invariant` is a '
    'postcondition too); optionally `@spec_meta(nondeterministic=False, domain_bounds={"n": '
    "(0, 100)})` (inclusive bounds of int parameters). Expressions: literals, parameters, "
    "result, module-level constants; + - * / // % and ** with a literal exponent 0..16; "
    "== != < <= > >= including "
    "chains (0 <= i < n); in / not in; and, or, not; implies(a, b), iff(a, b), xor(a, b); "
    "a if c else b; abs, min, max, len, int, float, bool; indexing xs[i]; "
    'forall("i", lo, hi, body) and exists("i", lo, hi, body) over lo <= i < hi. A clause '
    "that would raise (division by zero, index out of range) counts as false; float is "
    "analysed as exact real arithmetic."
)
"""The contract grammar in brief (every tool description ends with it)."""

INSTRUCTIONS: Final = (
    "Custodes checks that Python tests and formal contracts (@requires/@ensures) can catch "
    "bugs, with the Z3 SMT solver and mutation testing. It runs locally and "
    "deterministically; no API key is needed.\n"
    "Workflow for writing a function with a contract:\n"
    "1. Write the typed function and its contract (the syntax is at the end of every "
    "contract tool's description).\n"
    "2. Call audit_python_spec with the whole module (min_mks=1.0 for the strictest gate).\n"
    "3. Follow next_steps in order: load errors and CRITICAL findings first (a vacuous, "
    "unsatisfiable or tautological contract checks nothing), then the implementation's "
    "counterexample (fix the implementation, or the contract if it states the wrong "
    "behaviour, and audit again: while the implementation violates the contract a surviving "
    "mutant may be the correct behaviour), then strengthen the postconditions until every "
    "surviving mutant is rejected "
    "(a survivor is a wrong implementation the contract accepts; its witness gives an input "
    "and both outputs), then the remaining contract warnings (results the contract leaves "
    "open, clauses that can raise).\n"
    "4. Repeat until passed is true and next_steps is empty; then every listed mutant is "
    "killed and each function's mutation.mks is 1.0 (null when no mutant behaves "
    "differently).\n"
    "Workflow for tests: after writing or changing tests, call audit_tests with the test "
    "files and, as target, the code they test. Follow next_steps in order: tests that check "
    "nothing, assert something that is always true, swallow errors or test only their own "
    "mocks; then each surviving mutant (a change to the code that every test still passes "
    "with): add a test whose expected value differs between the original and the mutant on "
    "an input where they disagree. Never add an assertion that holds for both (`is not "
    "None`, `isinstance`, a loose bound), never delete, skip or loosen a test, and never "
    "mock the code under test. Repeat until passed is true and next_steps is empty.\n"
    "Other tools: diff_python_specs (are two versions of a contract equivalent? witnesses "
    "where they differ), verify_python_impl (the implementation check alone; it does not "
    "detect vacuous contracts), score_spec_rlvr (a reward in [0, 1] for a candidate contract "
    "against a gold one).\n"
    "audit_python_spec, verify_python_impl and score_spec_rlvr execute the given code in a "
    "resource-limited worker process, and audit_tests runs the project's tests with pytest "
    "under the same limits. That is not a security boundary: only submit code you would run "
    "in your own tests."
)
"""The server's ``instructions``: the workflow an agent should follow."""

_SOURCE_NOTE = (
    "The module is read statically; to check the implementation it is also executed in a "
    "resource-limited worker process started in a scratch directory, so it must be "
    "self-contained (imports of the standard library and `custodes` work)."
)

AUDIT_DESCRIPTION: Final = (
    "Audit the contracts in a Python module and the implementations under them; says whether "
    "they pass Custodes' CI gate.\n"
    "Per function with a contract: Engine 1 checks the contract itself (vacuous, "
    "unsatisfiable, tautological, redundant, under-specified); Engine 4 checks the "
    "implementation against it (a Z3 proof for loop-free code, otherwise bounded testing on "
    "sampled valid inputs); Engine 2 mutates the implementation and measures how many "
    "behaviourally distinct mutants the contract rejects (mutation kill score, MKS = killed / "
    "(killed + survived)).\n"
    "Inputs: source_code (the whole module), fn_name (optional: audit only this function), "
    "min_mks (the MKS the gate requires, default 0.85).\n"
    "Output: passed and failure_reasons (the gate fails on a CRITICAL finding, an undecided "
    "hard-gate check, an implementation that is not verified, an MKS below min_mks, or "
    "unclassified mutants that could bring it below), next_steps (what to fix, most "
    "important first), load_errors, and per function: the vacuity checks and findings, the "
    "verification status with a counterexample, the MKS with up to "
    f"{MAX_LISTED_MUTANTS} surviving mutants (diff, witness input, reference and mutant "
    "outputs), and all findings. Iterate until passed is true and next_steps is empty (MKS "
    "1.0).\n"
    "Tool errors: source that does not parse, no function with a contract, an unknown "
    "fn_name.\n" + _SOURCE_NOTE + "\n" + CONTRACT_SYNTAX
)
"""Description of ``audit_python_spec``."""

DIFF_DESCRIPTION: Final = (
    "Check whether two contracts of the same function are logically equivalent (Engine 3, "
    "Z3 only; nothing is executed).\n"
    "Inputs: source_a and source_b (Python modules with a contract on fn_name; spec B's "
    "parameters are matched with spec A's by position), fn_name.\n"
    "Output: equivalent (true only when both disagreement queries are proved unsatisfiable), "
    "status (equivalent | inequivalent | unknown), the status of the precondition query "
    "(an input exactly one spec accepts) and the postcondition query (an input both accept "
    "with a result exactly one allows), each disagreement with its witness and both specs' "
    "verdicts (ACCEPTS/REJECTS or ALLOWS/FORBIDS), and the findings. unknown is never "
    "equivalence.\n"
    "Tool errors: a source that does not parse, fn_name missing from a source, incompatible "
    "signatures.\n" + CONTRACT_SYNTAX
)
"""Description of ``diff_python_specs``."""

VERIFY_DESCRIPTION: Final = (
    "Check only that the implementations satisfy their contracts (Engine 4): a Z3 proof for "
    "loop-free code (verified_proven), otherwise bounded testing on sampled valid inputs "
    "(verified_bounded), or a counterexample (violated). Faster than audit_python_spec, but it "
    "does not check the contract itself: a vacuous contract verifies trivially.\n"
    "Inputs: source_code (the whole module), fn_name (optional: verify only this function).\n"
    "Output: all_verified, and per function the status, mode, counterexample (inputs and the "
    "returned result), failing clauses and findings.\n"
    "Tool errors: source that does not parse, no function with a contract, an unknown "
    "fn_name.\n" + _SOURCE_NOTE + "\n" + CONTRACT_SYNTAX
)
"""Description of ``verify_python_impl``."""

SCORE_DESCRIPTION: Final = (
    "Score a candidate contract against a gold contract with Custodes' deterministic RLVR "
    "reward (total_reward in [0, 1]).\n"
    "Validity gate: a candidate whose signature differs from the gold's, or that is vacuous, "
    "unsatisfiable or tautological (or whose gate checks stay undecided), scores 0.0. "
    "Otherwise total_reward = 0.20 x implementation consistency (the reference "
    "implementation satisfies the candidate) + 0.30 x mutation kill score term + 0.20 if the "
    "effective preconditions are equivalent to the gold's + 0.30 if the postconditions are "
    "equivalent (0.15 for a one-way implication).\n"
    "Inputs: candidate_source and gold_source (Python modules with a contract on fn_name; "
    "the reference implementation is the gold's def, or the candidate's when the gold's is a "
    "stub such as `...`), fn_name.\n"
    "Output: the reward breakdown (validity_gate_passed, gate_failure, impl_consistency, "
    "mks, mks_component, pre_equivalent, post_credit, post_relation, total_reward, notes). A "
    "candidate that does not parse scores 0.0 with gate_failure SPEC_PARSE_ERROR.\n"
    "Tool errors: a gold source that does not parse or lacks a contract on fn_name, or no "
    "implementation of fn_name in either source.\n" + _SOURCE_NOTE + "\n" + CONTRACT_SYNTAX
)
"""Description of ``score_spec_rlvr``."""

AUDIT_TESTS_DESCRIPTION: Final = (
    "Audit a Python test suite (pytest or unittest): can the tests catch bugs? Says whether "
    "it passes Custodes' CI gate.\n"
    "Static checks on every test, without running it: NO_ASSERTIONS (the test checks "
    "nothing), TAUTOLOGICAL_ASSERTION (an assertion Z3 proves always true), "
    "BROAD_EXCEPTION_SWALLOW (an except that hides failures), OVER_MOCKED_TEST (the test "
    "checks only its own mocks), TRIVIAL_HYPOTHESIS_ASSUME (an assume no input meets). With "
    "a target, mutation testing: each target function that a test file imports and calls is "
    "changed in small ways (mutants), the test files that use it run against each one, and a "
    "kill score killed / (killed + survived) below min_mks is WEAK_TEST_SUITE. A run that "
    "times out or crashes is unknown, never killed.\n"
    "Inputs: tests (test files or directories), target (the code under test: a module or a "
    "package directory; without it only the static checks run), min_mks (default 0.85), "
    "project_root, python, max_mutants, changed_only or base (only what changed in git).\n"
    "Output: passed and failure_reasons, next_steps (what to fix, most important first), "
    "findings (each with finding_kind, severity, file, line, test, a one-sentence reason, "
    "fix, and witness or mutant_diff), and per target function the kill score with up to "
    "5 surviving mutants (change and diff). Iterate until passed is true and next_steps is "
    "empty.\n"
    "Tool errors: no test file could be read, changed_only with base, a git error.\n"
    "The tests run with pytest in the project directory (mutation testing runs them once "
    "per mutant, so it can take minutes; max_mutants and changed_only shorten it). The "
    "runs are resource-limited where the platform allows, but that is not a security "
    "boundary."
)
"""Description of ``audit_tests``."""

_TESTS_DOC = (
    "Test files and directories (in a directory: test_*.py and *_test.py), relative to "
    "project_root or absolute."
)
_TARGET_DOC = (
    "The code under test, relative to project_root or absolute: a module file or a package "
    "directory. Its functions that the tests import and call are mutation-tested. Omit it to "
    "run only the static checks."
)
_PROJECT_ROOT_DOC = (
    "The project directory: the tests run there, and relative paths start there. Default: "
    "the nearest directory above the first test path with a pyproject.toml, setup.cfg, "
    "setup.py, pytest.ini or tox.ini, else the server's working directory."
)
_PYTHON_DOC = (
    "The interpreter that runs the tests, such as `.venv/bin/python` (relative to "
    "project_root). It needs pytest and the project's dependencies, not Custodes. Default: "
    "the server's own interpreter, which may lack the project's dependencies."
)
_MAX_MUTANTS_DOC = "The most mutants per target function (fewer is faster, default 50)."
_CHANGED_ONLY_DOC = (
    "Audit only what changed in the git work tree since HEAD: the changed test files, and "
    "the functions of changed target files (run with every test that uses them)."
)
_BASE_DOC = (
    "Audit only what changed since this git ref, such as `origin/main` (since its merge "
    "base with HEAD). Not with changed_only."
)
_LIBRARIES_DOC = (
    "Also read the contracts of these libraries as Custodes contracts: `icontract` "
    "(@icontract.require/ensure) and `deal` (@deal.pre/post/ensure). Default: none."
)

_SOURCE_CODE_DOC = (
    "The complete Python module: one or more typed module-level functions with Custodes "
    "contracts and their implementations."
)
_FN_NAME_OPTIONAL_DOC = (
    "Only this function (default: every function with a contract). Naming a function that "
    "has no contract is an error."
)
_MIN_MKS_DOC = (
    "Minimum mutation kill score for `passed` (0.0 to 1.0, default 0.85). Use 1.0 to require "
    "that every behaviourally distinct mutant is killed."
)


# ---------------------------------------------------------------------------
# Output models
# ---------------------------------------------------------------------------


class _Out(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class VacuitySummary(_Out):
    """Engine 1 on one contract: is it vacuous, unsatisfiable, tautological, weak?"""

    gate_failure: FindingKind | None = Field(
        default=None,
        description=(
            "The hard-gate defect, if any: VACUOUS_PRECONDITION (no valid input), "
            "UNSATISFIABLE_SPEC (no result satisfies the postconditions) or "
            "TAUTOLOGICAL_POSTCONDITION (every result does). The contract checks nothing until "
            "it is fixed, so no mutation analysis ran."
        ),
    )
    gate_undecided: list[str] = Field(
        default_factory=list,
        description="Hard-gate checks the solver could not decide (an undecided check is not a pass).",
    )
    checks: list[CheckOutcome] = Field(
        default_factory=list, description="Every Engine 1 query with its solver status."
    )
    findings: list[Finding] = Field(
        default_factory=list,
        description=(
            "Engine 1 findings (hard-gate defects, REDUNDANT_CLAUSE, UNDERSPECIFIED_OUTPUT with "
            "two allowed results for one input, PARTIAL_CLAUSE, abstraction notices)."
        ),
    )


class VerificationSummary(_Out):
    """Engine 4: does the implementation satisfy its contract?"""

    status: VerificationStatus = Field(
        description=(
            "verified_proven (Z3 proof for all inputs), verified_bounded (no counterexample "
            "among the sampled inputs), violated, unknown, or not_applicable (no implementation)."
        )
    )
    verified: bool = Field(description="True for verified_proven and verified_bounded.")
    mode: AnalysisMode | None = Field(
        default=None, description="symbolic (Z3) or dynamic (sandboxed execution)."
    )
    fallback_reason: str | None = Field(
        default=None, description="Why the implementation was executed instead of proved."
    )
    samples_tested: int = Field(default=0, description="Conclusive samples in dynamic mode.")
    samples_not_run: int = Field(
        default=0, description="Samples the sandbox did not run to completion."
    )
    samples_inconclusive: int = Field(
        default=0, description="Samples whose postconditions could not be evaluated."
    )
    cross_check_samples: int = Field(
        default=0,
        description=(
            "verified_proven only: sampled valid inputs on which running the implementation "
            "agreed with Z3's proof (0 with a PROOF_UNCHECKED finding when it could not run). "
            "A run that contradicts the proof makes the status violated (PROOF_CONTRADICTED)."
        ),
    )
    counterexample: Witness | None = Field(
        default=None,
        description="An input on which the implementation violates the contract, and its result.",
    )
    failing_clauses: list[str] = Field(
        default_factory=list, description="The postconditions the counterexample violates."
    )


class MutationSummary(_Out):
    """Engine 2: how many single-point bugs in the implementation does the contract reject?"""

    mks: float | None = Field(
        description=(
            "Mutation kill score killed / (killed + survived); null when no mutant behaves "
            "differently from the implementation. 1.0 means every distinct mutant is rejected."
        )
    )
    mks_lower_bound: float | None = Field(
        description="killed / (killed + survived + unknown): the score if every unknown mutant survived."
    )
    min_mks: float = Field(description="The score the gate requires.")
    mode: AnalysisMode = Field(
        description="symbolic when the implementation translates to Z3, else dynamic."
    )
    fallback_reason: str | None = Field(
        default=None, description="Why mutants were classified by execution."
    )
    total_candidates: int = Field(description="Mutants that could be generated.")
    evaluated: int = Field(description="Mutants evaluated (at most the configured maximum).")
    killed: int = Field(description="Mutants the contract rejects.")
    survived: int = Field(description="Wrong mutants the contract accepts (lower the score).")
    equivalent: int = Field(description="Mutants proved to behave like the implementation.")
    undecided: int = Field(
        description="Dynamic mutants that matched the implementation on every sample."
    )
    unknown: int = Field(description="Mutants that could not be classified.")
    samples: int = Field(description="Inputs sampled in dynamic mode.")
    survivors: list[MutantResult] = Field(
        default_factory=list,
        description=(
            f"Up to {MAX_LISTED_MUTANTS} surviving mutants, each with its diff and witness: an "
            "input with the reference implementation's and the mutant's outputs, where the "
            "mutant's output satisfies every postcondition. Strengthen the postconditions to "
            "reject it."
        ),
    )
    unknown_mutants: list[MutantResult] = Field(
        default_factory=list,
        description=f"Up to {MAX_LISTED_MUTANTS} mutants that could not be classified, with the reason.",
    )


class FunctionSummary(_Out):
    """Everything the audit found about one function."""

    function: str = Field(description="The function's name.")
    line: int | None = Field(default=None, description="Line of the function's `def`.")
    passed: bool = Field(description="Whether this function alone passes the gate.")
    failure_reasons: list[str] = Field(
        default_factory=list, description="Why this function fails the gate (empty if it passes)."
    )
    preconditions: list[str] = Field(default_factory=list, description="The @requires clauses.")
    postconditions: list[str] = Field(default_factory=list, description="The @ensures clauses.")
    uses_real_abstraction: bool = Field(
        default=False, description="float values are analysed as exact real numbers."
    )
    vacuity: VacuitySummary | None = Field(
        default=None, description="Engine 1; null if the contract could not be analysed."
    )
    verification: VerificationSummary | None = Field(
        default=None, description="Engine 4; null if it could not run."
    )
    mutation: MutationSummary | None = Field(
        default=None,
        description="Engine 2; null after a CRITICAL Engine 1 finding or when it could not run.",
    )
    findings: list[Finding] = Field(
        default_factory=list,
        description="All findings of all engines, in the order vacuity, verification, mutation.",
    )


class AuditResult(_Out):
    """The result of ``audit_python_spec``: the CI verdict and what to fix."""

    passed: bool = Field(description="The CI verdict: true exactly when failure_reasons is empty.")
    failure_reasons: list[str] = Field(
        default_factory=list, description="Why the gate fails, one sentence each."
    )
    next_steps: list[str] = Field(
        default_factory=list,
        description=(
            "What to fix next, most important first: load errors, CRITICAL contract findings, "
            "undecided checks, the implementation's counterexample, surviving and unclassified "
            "mutants, then Engine 1 warnings (UNDERSPECIFIED_OUTPUT, PARTIAL_CLAUSE). Empty "
            "when nothing is left to fix."
        ),
    )
    min_mks: float = Field(description="The mutation kill score the gate requires.")
    version: str = Field(description="Custodes version.")
    functions: list[FunctionSummary] = Field(
        default_factory=list, description="One summary per audited function, in source order."
    )
    load_errors: list[Finding] = Field(
        default_factory=list,
        description="Functions or code that could not be loaded (CRITICAL UNSUPPORTED_SPEC).",
    )
    sandbox: SandboxReport | None = Field(
        default=None,
        description=(
            "How the code that ran was isolated: the mode (linux-rlimit, posix-basic or "
            "subprocess-timeout), its limits, how processes were ended, and what the mode "
            "does not protect against. Null when no code ran."
        ),
    )


class DiffResult(_Out):
    """The result of ``diff_python_specs``: Engine 3 equivalence of two contracts."""

    equivalent: bool = Field(description="True only when the contracts are proved equivalent.")
    status: EquivalenceStatus = Field(
        description="equivalent, inequivalent, or unknown (the solver could not decide)."
    )
    spec_a: str = Field(description="Name of the function in source_a.")
    spec_b: str = Field(description="Name of the function in source_b.")
    precondition_status: SolverStatus = Field(
        description="Query 'an input exactly one spec accepts': sat (found), unsat (none) or unknown."
    )
    postcondition_status: SolverStatus = Field(
        description=(
            "Query 'an input both accept and a result exactly one allows': sat (found), unsat "
            "(none) or unknown."
        )
    )
    precondition_disagreement: Disagreement | None = Field(
        default=None,
        description="Witness of the precondition query: inputs, ACCEPTS/REJECTS per spec.",
    )
    postcondition_disagreement: Disagreement | None = Field(
        default=None,
        description=(
            "Witness of the postcondition query: inputs, candidate_output (the result), "
            "ALLOWS/FORBIDS per spec."
        ),
    )
    findings: list[Finding] = Field(
        default_factory=list,
        description="Disagreements, undecided queries and abstraction notices, explained.",
    )


class _Named(_Out):
    function: str = Field(description="The function's name.")


class VerificationResult(VerificationSummary, _Named):
    """Engine 4's result for one function (``verify_python_impl``; ``function`` comes first)."""

    findings: list[Finding] = Field(
        default_factory=list, description="IMPL_VIOLATION, IMPL_UNVERIFIED and notices."
    )


class VerifyResult(_Out):
    """The result of ``verify_python_impl``."""

    all_verified: bool = Field(
        description="True when every function is verified_proven or verified_bounded."
    )
    functions: list[VerificationResult] = Field(
        default_factory=list, description="One result per function, in source order."
    )


# ---------------------------------------------------------------------------
# The server
# ---------------------------------------------------------------------------


def build_server(config: AuditConfig = DEFAULT_CONFIG) -> MCPServer:
    """Build the MCP server with its five tools (not started).

    Args:
        config: Engine configuration for every tool (``audit_python_spec``
            replaces its ``min_mks`` with the tool argument).  :func:`main` uses
            the default; tests may pass a more generous timeout.

    Returns:
        The server; ``server.run("stdio")`` serves it on stdin/stdout.
    """
    threads = anyio.CapacityLimiter(_TOOL_THREADS)

    async def audit_python_spec(
        source_code: Annotated[str, Field(description=_SOURCE_CODE_DOC)],
        fn_name: Annotated[str | None, Field(description=_FN_NAME_OPTIONAL_DOC)] = None,
        min_mks: Annotated[
            float, Field(ge=0.0, le=1.0, strict=True, description=_MIN_MKS_DOC)
        ] = DEFAULT_CONFIG.min_mks,
        libraries: Annotated[
            list[ContractLibrary] | None, Field(description=_LIBRARIES_DOC)
        ] = None,
    ) -> AuditResult:
        """The ``audit_python_spec`` tool (see :data:`AUDIT_DESCRIPTION`)."""
        return await _serialised(
            lambda: _audit(source_code, fn_name, min_mks, config, libraries=libraries or []),
            threads,
        )

    async def diff_python_specs(
        source_a: Annotated[
            str, Field(description="Python module with contract A on fn_name (nothing is run).")
        ],
        source_b: Annotated[
            str, Field(description="Python module with contract B on fn_name (nothing is run).")
        ],
        fn_name: Annotated[str, Field(description="The function whose contracts are compared.")],
    ) -> DiffResult:
        """The ``diff_python_specs`` tool (see :data:`DIFF_DESCRIPTION`)."""
        return await _serialised(lambda: _diff(source_a, source_b, fn_name, config), threads)

    async def verify_python_impl(
        source_code: Annotated[str, Field(description=_SOURCE_CODE_DOC)],
        fn_name: Annotated[str | None, Field(description=_FN_NAME_OPTIONAL_DOC)] = None,
    ) -> VerifyResult:
        """The ``verify_python_impl`` tool (see :data:`VERIFY_DESCRIPTION`)."""
        return await _serialised(lambda: _verify(source_code, fn_name, config), threads)

    async def score_spec_rlvr(
        candidate_source: Annotated[
            str,
            Field(description="Python module with the candidate contract on fn_name."),
        ],
        gold_source: Annotated[
            str,
            Field(
                description=(
                    "Python module with the gold (reference) contract on fn_name and, normally, "
                    "the reference implementation."
                )
            ),
        ],
        fn_name: Annotated[str, Field(description="The function whose contracts are scored.")],
    ) -> RewardBreakdown:
        """The ``score_spec_rlvr`` tool (see :data:`SCORE_DESCRIPTION`)."""
        return await _serialised(
            lambda: _score(candidate_source, gold_source, fn_name, config), threads
        )

    async def audit_tests(
        tests: Annotated[
            list[Annotated[str, Field(min_length=1)]],
            Field(min_length=1, description=_TESTS_DOC),
        ],
        target: Annotated[str | None, Field(min_length=1, description=_TARGET_DOC)] = None,
        min_mks: Annotated[
            float, Field(ge=0.0, le=1.0, strict=True, description=_MIN_MKS_DOC)
        ] = DEFAULT_CONFIG.min_mks,
        project_root: Annotated[
            str | None, Field(min_length=1, description=_PROJECT_ROOT_DOC)
        ] = None,
        python: Annotated[str | None, Field(min_length=1, description=_PYTHON_DOC)] = None,
        max_mutants: Annotated[
            int, Field(ge=1, strict=True, description=_MAX_MUTANTS_DOC)
        ] = DEFAULT_CONFIG.max_mutants,
        changed_only: Annotated[bool, Field(strict=True, description=_CHANGED_ONLY_DOC)] = False,
        base: Annotated[str | None, Field(min_length=1, description=_BASE_DOC)] = None,
    ) -> AuditTestsResult:
        """The ``audit_tests`` tool (see :data:`AUDIT_TESTS_DESCRIPTION`)."""
        request = _TestsRequest(
            tests=tests,
            target=target,
            min_mks=min_mks,
            project_root=project_root,
            python=python,
            max_mutants=max_mutants,
            changed_only=changed_only,
            base=base,
        )
        return await _serialised(lambda: _audit_tests(request, config), threads)

    # These four execute code, whose side effects Custodes cannot bound, so they claim
    # neither idempotence nor the absence of destructive or open-world effects.
    runs_code = ToolAnnotations(read_only_hint=False)
    tools = [
        _tool(audit_python_spec, "Audit Python contracts", AUDIT_DESCRIPTION, runs_code),
        _tool(
            diff_python_specs,
            "Diff two Python contracts",
            DIFF_DESCRIPTION,
            ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False),
        ),
        _tool(verify_python_impl, "Verify Python implementations", VERIFY_DESCRIPTION, runs_code),
        _tool(score_spec_rlvr, "Score a contract (RLVR reward)", SCORE_DESCRIPTION, runs_code),
        _tool(audit_tests, "Audit a test suite", AUDIT_TESTS_DESCRIPTION, runs_code),
    ]
    options: dict[str, Any] = {"version": __version__} if _SDK_ACCEPTS_VERSION else {}
    return MCPServer(
        name=SERVER_NAME,
        instructions=INSTRUCTIONS,
        tools=tools,
        log_level="WARNING",
        **options,
    )


def main(config: AuditConfig = DEFAULT_CONFIG) -> None:
    """Serve the MCP tools on stdin/stdout until the client disconnects (``custodes mcp``).

    Requests that the SDK cannot read are answered with a JSON-RPC error
    (:func:`_serve_stdio`).  When the client disconnects, the SDK cancels the
    calls in flight (:func:`_serialised` then aborts their engine work); before
    returning, this waits up to :data:`SHUTDOWN_GRACE_S` for that work to
    release the engine, so no sandbox worker outlives the server.

    Args:
        config: Engine configuration of every tool (:func:`build_server`);
            ``custodes mcp`` uses the default.
    """
    anyio.run(_serve_stdio, build_server(config))
    if _ENGINE_LOCK.acquire(timeout=SHUTDOWN_GRACE_S):
        _ENGINE_LOCK.release()


SHUTDOWN_GRACE_S: Final = 30.0
"""Longest :func:`main` waits after the client disconnects for cancelled work to clean up."""

_LOCK_POLL_S: Final = 0.05
"""How often a call waiting for :data:`_ENGINE_LOCK` checks whether it was cancelled."""


def _tool(
    fn: Callable[..., Any], title: str, description: str, annotations: ToolAnnotations
) -> Tool:
    """Register ``fn`` as a structured-output tool with strict, verbatim arguments.

    The SDK derives the input schema and the argument model from ``fn``'s typed
    signature.  Two of its defaults are replaced:

    * the argument model is narrowed to ``extra="forbid"`` (and the published
      schema gets ``additionalProperties: false``), so a misspelt argument is a
      tool error instead of being ignored;
    * the SDK's JSON pre-parsing of string arguments is switched off
      (:class:`_VerbatimArguments`): it would turn ``fn_name="null"`` into
      ``None`` (every function) and the string ``"0.5"`` into a number.
    """
    tool = Tool.from_function(
        fn,
        name=fn.__name__,
        title=title,
        description=description,
        annotations=annotations,
        structured_output=True,
    )
    meta = tool.fn_metadata
    strict = create_model(
        meta.arg_model.__name__, __base__=meta.arg_model, __cls_kwargs__={"extra": "forbid"}
    )
    fields = {name: getattr(meta, name) for name in type(meta).model_fields}
    fields["arg_model"] = strict
    tool.fn_metadata = _VerbatimArguments.model_construct(**fields)
    tool.parameters = strict.model_json_schema(by_alias=True)
    return tool


class _VerbatimArguments(FuncMetadata):
    """The SDK's argument metadata, minus its JSON pre-parsing of string arguments.

    The SDK parses a string argument as JSON when its annotation is not exactly
    ``str`` (a workaround for clients that send lists as JSON text).  For these
    tools that is wrong: ``fn_name`` (``str | None``) named ``"null"`` became
    ``None``, and ``min_mks="0.5"`` became a number although the schema says
    ``number``.  Every argument is validated exactly as sent.
    """

    def pre_parse_json(self, data: dict[str, Any]) -> dict[str, Any]:
        """Return the arguments unchanged."""
        return dict(data)


async def _serialised(run: Callable[[], _T], threads: anyio.CapacityLimiter) -> _T:
    """Run one tool's work in a worker thread under :data:`_ENGINE_LOCK`, cancellably.

    A call waits for its turn in the event loop (``threads``, the server's
    limiter of :data:`_TOOL_THREADS` worker threads), so waiting calls take no
    thread from the default pool the stdio transport reads and writes with.
    The work runs in a :func:`~custodes.cancellation.cancellation_scope`.  If
    the request is cancelled (``notifications/cancelled``, or the client
    disconnects), the thread is abandoned and its token cancelled: the running
    Z3 query is interrupted, the sandbox worker is killed, the concrete checks
    stop, and the work ends with :class:`~custodes.errors.OperationCancelled`,
    releasing the lock for the next call.  A call still waiting for its turn
    gives up at once.
    """
    token = CancellationToken()
    try:
        return await anyio.to_thread.run_sync(
            partial(_locked, run, token), abandon_on_cancel=True, limiter=threads
        )
    except anyio.get_cancelled_exc_class():
        token.cancel()
        raise


def _locked(run: Callable[[], _T], token: CancellationToken) -> _T:
    """``run()`` under :data:`_ENGINE_LOCK`, turning every failure into a :class:`ToolError`.

    The lock is held until everything the work held is freed (:func:`_attempt`);
    the tool error raised afterwards carries only the message.
    """
    while not _ENGINE_LOCK.acquire(timeout=_LOCK_POLL_S):
        if token.cancelled:
            raise ToolError("the call was cancelled before it started")
    try:
        outcome = _attempt(run, token)
    finally:
        _ENGINE_LOCK.release()
    if isinstance(outcome, _Failed):
        raise ToolError(outcome.message)
    return outcome


class _Failed:
    """A tool call that failed: the message of its :class:`ToolError`."""

    def __init__(self, message: str) -> None:
        self.message = message


def _attempt(run: Callable[[], _T], token: CancellationToken) -> _T | _Failed:
    """``run()`` in ``token``'s scope; a failure is returned as its tool-error message.

    The exception of a failed call is not passed on.  Its traceback holds the
    engine's frames and, through their locals, Z3 terms of the shared main
    context.  Chained to the tool error, it would be freed by whichever thread
    dropped it last (the event loop's, after the lock was released) while the
    next call builds terms in that context, which Z3 does not allow.  Instead
    the frames of the whole exception chain are cleared and garbage cycles are
    collected here, while the caller still holds :data:`_ENGINE_LOCK`.

    A call whose token was cancelled while it ran fails even if its work
    finished: a cancelled call reports nothing.
    """
    try:
        with cancellation_scope(token):
            result = run()
            token.raise_if_cancelled()
        return result
    except OperationCancelled as exc:
        failure = _Failed("the call was cancelled; nothing was reported")
        _clear_frames(exc)
    except ToolError as exc:
        failure = _Failed(_safe_text(str(exc)))
        _clear_frames(exc)
    except CustodesError as exc:
        failure = _Failed(_safe_text(str(exc) or type(exc).__name__))
        _clear_frames(exc)
    except Exception as exc:
        _LOGGER.exception("Custodes raised an unexpected exception")
        failure = _Failed(
            _safe_text(
                f"internal error: {type(exc).__name__}: {_exception_text(exc)}; this is a "
                "bug in Custodes (the traceback is on the server's stderr)"
            )
        )
        _clear_frames(exc)
    gc.collect()  # cycles through the cleared frames are freed in this thread, too
    return failure


def _clear_frames(exc: BaseException) -> None:
    """Drop the local variables of every finished frame in ``exc``'s chain (causes, contexts)."""
    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        traceback.clear_frames(current.__traceback__)
        pending.extend(
            linked for linked in (current.__cause__, current.__context__) if linked is not None
        )
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)


# ---------------------------------------------------------------------------
# The stdio transport
# ---------------------------------------------------------------------------


async def _serve_stdio(server: MCPServer) -> None:
    """Serve ``server`` on stdin/stdout, answering requests the SDK cannot read.

    The SDK's stdio reader drops a line it cannot parse or validate without a
    response, so a client that sent it would wait forever.  pydantic's JSON
    parser rejects some grammatically valid JSON: a lone surrogate escape such
    as ``"\\udcff"`` (``JSON.stringify`` writes one for such strings) and an
    integer of more than 4300 digits, and the SDK reads a request whose id is
    neither a string nor an integer (``2.0``, ``null``) as a notification and
    drops it.  :class:`_CheckedLines` sits between
    stdin and the SDK's reader: lines the SDK can read pass unchanged, and a
    request it cannot read gets a JSON-RPC error with the request's id (see
    :func:`_unreadable_reply`), written by the SDK's own writer.

    This needs the SDK's low-level server, which ``MCPServer`` keeps in a
    private attribute; without it the SDK's plain ``run("stdio")`` is used.
    """
    lowlevel = getattr(server, "_lowlevel_server", None) or getattr(server, "_mcp_server", None)
    if lowlevel is None:  # pragma: no cover - an SDK without the attribute
        await server.run_stdio_async()
        return
    source = io.TextIOWrapper(
        os.fdopen(os.dup(sys.stdin.fileno()), "rb"), encoding="utf-8", errors="replace"
    )
    with source:
        lines = _CheckedLines(cast(Any, anyio.wrap_file(source)))
        async with stdio_server(stdin=cast(Any, lines)) as (read_stream, write_stream):
            lines.reply_to(write_stream)
            await lowlevel.run(read_stream, write_stream, lowlevel.create_initialization_options())


class _CheckedLines:
    """stdin lines for the SDK's reader; a request the SDK cannot read is answered here."""

    def __init__(self, source: Any) -> None:
        self._source = source
        self._replies: Any = None
        self._ready = anyio.Event()

    def reply_to(self, stream: Any) -> None:
        """Send error responses to ``stream`` (the transport's write stream)."""
        self._replies = stream
        self._ready.set()

    def __aiter__(self) -> AsyncIterator[str]:
        """The lines the SDK can read, in order."""
        return self._lines()

    async def _lines(self) -> AsyncIterator[str]:
        async for line in self._source:
            if not line.strip():
                continue
            try:
                readable, reply = _unreadable_reply(line)
            except Exception:  # a bug here must not end the session: skip the line
                _LOGGER.exception("cannot check a JSON-RPC message; it is ignored")
                continue
            if readable:
                yield line
                continue
            if reply is None:
                continue
            await self._ready.wait()
            with suppress(anyio.ClosedResourceError, anyio.BrokenResourceError):
                await self._replies.send(SessionMessage(reply))


_UNREADABLE_TEXT_LIMIT: Final = 200
"""Characters of a parser message quoted in a JSON-RPC error."""

_MAX_ECHOED_ID: Final = 2**53
"""Largest integer request id echoed in an error response (JSON numbers that stay exact)."""


def _unreadable_reply(line: str) -> tuple[bool, JSONRPCError | None]:
    """Whether the SDK can read ``line``; if not, the error response it deserves (or ``None``).

    * The SDK can read it: ``(True, None)``.
    * Not JSON at all: ``-32700`` (parse error) with id ``null``.
    * A request (``method`` and ``id``) whose id is neither a string nor an
      integer (``2.0``, ``null``, ``true``, an object): the SDK would take it
      for a notification (its model ignores the ``id``) and drop it without a
      reply.  It gets ``-32600`` with its id when that is a whole number
      (``2.0`` is answered as ``2``), else with id ``null``.
    * JSON the SDK's parser rejects (a lone surrogate escape, an over-long
      integer) or a JSON-RPC message it rejects: if it is a request (``method``
      and ``id``), ``-32700`` / ``-32600`` (invalid request) with its id (``null``
      when the id itself cannot be echoed); a notification or a response gets
      no reply, as JSON-RPC requires.  A non-object gets ``-32600`` with id
      ``null``.  (The 1.x SDKs cannot express an error with id ``null``: there
      such a line gets no reply.)

    Every unreadable line is logged on stderr.
    """
    try:
        message = _MESSAGE_ADAPTER.validate_json(line)
    except ValidationError as exc:
        problem = _parser_problem(exc)
        json_ok = not any(error.get("type") == "json_invalid" for error in exc.errors())
    else:
        if not _request_read_as_notification(message, line):
            return True, None
        problem = "a request id must be a string or an integer"
        json_ok = True
    _LOGGER.warning("unreadable JSON-RPC message: %s", problem)
    try:
        data = json.loads(line, parse_int=_bounded_int)
    except (ValueError, RecursionError):
        return False, _error_reply(None, _PARSE_ERROR, f"Parse error: {problem}")
    if not isinstance(data, dict):
        return False, _error_reply(None, _INVALID_REQUEST, f"Invalid Request: {problem}")
    if "method" not in data or "id" not in data:
        return False, None
    request_id = _echoable_id(data["id"])
    if json_ok:
        return False, _error_reply(request_id, _INVALID_REQUEST, f"Invalid Request: {problem}")
    return False, _error_reply(
        request_id,
        _PARSE_ERROR,
        f"Parse error: the server's JSON parser cannot read this request ({problem}); lone "
        "surrogate escapes and integers of more than 4300 digits are not supported",
    )


_PARSE_ERROR: Final = -32700
_INVALID_REQUEST: Final = -32600


def _request_read_as_notification(message: object, line: str) -> bool:
    """Whether the SDK read ``line`` as a notification although it has an ``id`` (a request)."""
    if not isinstance(getattr(message, "root", message), JSONRPCNotification):
        return False
    try:
        data = json.loads(line, parse_int=_bounded_int)
    except (ValueError, RecursionError):  # pragma: no cover - the SDK has just parsed it
        return False
    return isinstance(data, dict) and "id" in data


def _parser_problem(exc: ValidationError) -> str:
    """The first validation error's message, short and printable."""
    errors = exc.errors()
    text = str(errors[0].get("msg", "")) if errors else str(exc)
    return _safe_text(text)[:_UNREADABLE_TEXT_LIMIT]


def _bounded_int(text: str) -> int | None:
    """``int(text)``, or ``None`` beyond Python's digit limit (so the rest still parses)."""
    try:
        return int(text)
    except ValueError:
        return None


def _echoable_id(value: object) -> int | str | None:
    """A request id that can be written back in a response, else ``None``.

    A whole-number float (``2.0``) is the JSON number ``2`` and is echoed as such.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, int) and -_MAX_ECHOED_ID <= value <= _MAX_ECHOED_ID:
        return value
    if isinstance(value, str) and _safe_text(value) == value:
        return value
    return None


def _error_reply(request_id: int | str | None, code: int, message: str) -> JSONRPCError | None:
    """A JSON-RPC error response; ``None`` if the SDK's model cannot hold it (id ``null`` in 1.x)."""
    try:
        return JSONRPCError(
            jsonrpc="2.0", id=request_id, error=ErrorData(code=code, message=_safe_text(message))
        )
    except ValidationError:
        return None


# ---------------------------------------------------------------------------
# The tools' work
# ---------------------------------------------------------------------------


def _audit(
    source_code: str,
    fn_name: str | None,
    min_mks: float,
    config: AuditConfig,
    *,
    libraries: list[ContractLibrary],
) -> AuditResult:
    """``audit_python_spec``: :func:`custodes.api.audit_source` and its summary."""
    run_config = AuditConfig.model_validate(
        {**config.model_dump(), "min_mks": min_mks, "contract_libraries": tuple(libraries)}
    )
    report = _name_the_source(api.audit_source(source_code, fn_name=fn_name, config=run_config))
    if not report.functions:
        raise ToolError(_nothing_audited(report, source_code, fn_name))
    return _json_safe_model(_audit_result(report))


class _TestsRequest(BaseModel):
    """The arguments of one ``audit_tests`` call, as validated by the tool's schema."""

    model_config = ConfigDict(frozen=True)

    tests: list[str]
    target: str | None
    min_mks: float
    project_root: str | None
    python: str | None
    max_mutants: int
    changed_only: bool
    base: str | None


def _audit_tests(request: _TestsRequest, config: AuditConfig) -> AuditTestsResult:
    """``audit_tests``: :func:`custodes.api.audit_tests` on paths in the project, summarised.

    Relative paths start at ``project_root`` when it is given, else at the server's working
    directory; ``python`` is taken as a path (relative to ``project_root``) only when it
    contains a ``/``, else it is looked up on ``PATH``.

    Raises:
        ToolError: for ``changed_only`` with ``base``, and when no test file could be read.
    """
    if request.changed_only and request.base is not None:
        raise ToolError(
            "changed_only and base cannot be used together: base already limits the audit "
            "to what changed since that ref"
        )
    root = Path(request.project_root).absolute() if request.project_root is not None else None

    def place(path: str) -> Path:
        return root / path if root is not None else Path(path)

    changed = None
    if request.changed_only or request.base is not None:
        from custodes.changes import changed_files

        changed = changed_files(request.base, cwd=root)
    python = request.python
    if python is not None and "/" in python.replace(os.sep, "/"):
        python = str(place(python))
    report = api.audit_tests(
        [place(path) for path in request.tests],
        target=place(request.target) if request.target is not None else None,
        config=AuditConfig.model_validate({**config.model_dump(), "min_mks": request.min_mks}),
        max_mutants=request.max_mutants,
        python=python,
        project_root=root,
        changed=changed,
    )
    summary = audit_tests_result(
        report, python_given=request.python is not None, target_given=request.target is not None
    )
    data = _json_safe(summary.model_dump(mode="json"))
    result = AuditTestsResult.model_validate(data if root is None else _below(root, data))
    if not report.files and report.errors:
        raise ToolError("nothing was audited: " + "; ".join(result.failure_reasons))
    return result


def _below(root: Path, value: JsonValue) -> JsonValue:
    """``value`` with every path below ``root`` written relative to it.

    The tool passes absolute paths to the audit (the server's working directory need not
    be the project), and the report spells paths as it was given them.  The agent named
    them relative to ``project_root``, so they come back that way: in fields, in messages
    and in diff headers alike.
    """
    prefixes = sorted(
        {
            f"{form}{separator}"
            for form in (str(root), root.as_posix(), str(root.resolve()), root.resolve().as_posix())
            for separator in {os.sep, "/"}
        },
        key=len,
        reverse=True,
    )

    def strip(text: str) -> str:
        for prefix in prefixes:
            text = text.replace(prefix, "")
        return text

    def walk(item: JsonValue) -> JsonValue:
        if isinstance(item, str):
            return strip(item)
        if isinstance(item, list):
            return [walk(element) for element in item]
        if isinstance(item, dict):
            return {key: walk(element) for key, element in item.items()}
        return item

    return walk(value)


def _name_the_source(report: AuditReport) -> AuditReport:
    """``report`` with its load errors located in ``source_code`` instead of ``<source>``.

    The API calls a source text without an origin ``<source>``; the tools name
    their arguments (``source_code:7: ...``), as ``verify_python_impl`` does.
    The origin cannot simply be passed to the API: it would also become the
    implementation's module path, whose directory the sandbox runs in.
    """
    prefix = f"{SOURCE_WITHOUT_PATH}:"
    if not any(error.message.startswith(prefix) for error in report.errors):
        return report
    errors = [
        error.model_copy(update={"message": "source_code:" + error.message[len(prefix) :]})
        if error.message.startswith(prefix)
        else error
        for error in report.errors
    ]
    return report.model_copy(update={"errors": errors})


def _diff(source_a: str, source_b: str, fn_name: str, config: AuditConfig) -> DiffResult:
    """``diff_python_specs``: :func:`custodes.api.diff_sources`."""
    report = api.diff_sources(
        source_a,
        source_b,
        fn_name=fn_name,
        origin_a="source_a",
        origin_b="source_b",
        config=config,
    )
    return _json_safe_model(_diff_result(report))


def _verify(source_code: str, fn_name: str | None, config: AuditConfig) -> VerifyResult:
    """``verify_python_impl``: :func:`custodes.api.verify_source`.

    The source is loaded here first (a static parse, nothing runs) so that a load
    error names ``source_code``.
    """
    with _load_errors_name("source_code", source_code, fn_name):
        load_python_source(source_code, fn_name=fn_name)
    reports = api.verify_source(source_code, fn_name=fn_name, config=config)
    if not reports:
        raise ToolError(f"nothing was verified: {_NO_CONTRACT}")
    return _json_safe_model(
        VerifyResult(
            all_verified=all(report.verified for report in reports),
            functions=[_verification_result(report) for report in reports],
        )
    )


def _score(
    candidate_source: str, gold_source: str, fn_name: str, config: AuditConfig
) -> RewardBreakdown:
    """``score_spec_rlvr``: :func:`custodes.api.score_sources`.

    The gold source is loaded here first (a static parse, nothing runs) so that
    an error in it names ``gold_source``; a candidate that does not load is not
    an error but a reward of 0.0 (``SPEC_PARSE_ERROR``).
    """
    with _load_errors_name("gold_source", gold_source, fn_name):
        load_python_source(gold_source, fn_name=fn_name)
    return _json_safe_model(
        api.score_sources(candidate_source, gold_source, fn_name, config=config)
    )


_NO_CONTRACT = (
    "no function in source_code has a contract; add @requires/@ensures decorators "
    "(`from custodes import requires, ensures`) to a typed module-level def"
)


def _nothing_audited(report: AuditReport, source_code: str, fn_name: str | None) -> str:
    """The tool error of an audit in which no function could be audited."""
    if report.errors:
        text = "nothing was audited: " + "; ".join(error.message for error in report.errors)
    else:
        text = f"nothing was audited: {_NO_CONTRACT}"
    if fn_name is not None:
        text += f"; functions with a contract that load: {_contract_names(source_code)}"
    return text


@contextmanager
def _load_errors_name(argument: str, source: str, fn_name: str | None) -> Iterator[None]:
    """Turn a :class:`SpecParseError` about ``source`` into a tool error that names ``argument``.

    The sources have no file name, so the error is located as
    ``<argument>:<line>: ...`` (``<argument>: ...`` without a line).  When
    ``fn_name`` is given and the error is not about a particular line (the
    function is missing or has no contract), the functions that do load are
    listed.
    """
    try:
        yield
    except SpecParseError as exc:
        if exc.path is not None:  # pragma: no cover - the tools never give the sources a path
            raise
        text = f"{argument}:{exc.line}: {exc}" if exc.line is not None else f"{argument}: {exc}"
        if fn_name is not None and exc.line is None:
            text += f"; functions with a contract that load: {_contract_names(source)}"
        raise ToolError(text) from exc


def _contract_names(source: str) -> str:
    """Names of the functions in ``source`` whose contracts load, backquoted (``none`` if none)."""
    names = [unit.spec.name for unit in PythonAdapter().load_source(source).units]
    return ", ".join(f"`{name}`" for name in names) or "none"


# ---------------------------------------------------------------------------
# Reports -> tool results
# ---------------------------------------------------------------------------


def _audit_result(report: AuditReport) -> AuditResult:
    """The agent-facing summary of an audit report."""
    return AuditResult(
        passed=report.passed,
        failure_reasons=report.failure_reasons,
        next_steps=_next_steps(report),
        min_mks=report.min_mks,
        version=report.version,
        functions=[_function_summary(fn, report) for fn in report.functions],
        load_errors=report.errors,
        sandbox=report.sandbox,
    )


def _function_summary(fn: FunctionAudit, report: AuditReport) -> FunctionSummary:
    """One function's audit, with its own share of the CI verdict."""
    alone = AuditReport(version=report.version, functions=[fn], min_mks=report.min_mks)
    return FunctionSummary(
        function=fn.function,
        line=fn.location.line if fn.location is not None else None,
        passed=alone.passed,
        failure_reasons=alone.failure_reasons,
        preconditions=fn.preconditions,
        postconditions=fn.postconditions,
        uses_real_abstraction=fn.uses_real_abstraction,
        vacuity=_vacuity_summary(fn.vacuity) if fn.vacuity is not None else None,
        verification=(
            _verification_summary(fn.verification) if fn.verification is not None else None
        ),
        mutation=(
            _mutation_summary(fn.mutation, report.min_mks) if fn.mutation is not None else None
        ),
        findings=fn.findings,
    )


def _vacuity_summary(report: VacuityReport) -> VacuitySummary:
    return VacuitySummary(
        gate_failure=report.gate_failure,
        gate_undecided=report.gate_undecided,
        checks=report.checks,
        findings=report.findings,
    )


def _verification_fields(report: VerificationReport) -> dict[str, Any]:
    return {
        "status": report.status,
        "verified": report.verified,
        "mode": report.mode,
        "fallback_reason": report.fallback_reason,
        "samples_tested": report.samples_tested,
        "samples_not_run": report.samples_not_run,
        "samples_inconclusive": report.samples_inconclusive,
        "cross_check_samples": report.cross_check_samples,
        "counterexample": report.counterexample,
        "failing_clauses": report.failing_clauses,
    }


def _verification_summary(report: VerificationReport) -> VerificationSummary:
    return VerificationSummary(**_verification_fields(report))


def _verification_result(report: VerificationReport) -> VerificationResult:
    return VerificationResult(
        function=report.function, findings=report.findings, **_verification_fields(report)
    )


def _mutation_summary(report: MutationReport, min_mks: float) -> MutationSummary:
    def listed(status: MutantStatus) -> list[MutantResult]:
        return [m for m in report.mutants if m.status is status][:MAX_LISTED_MUTANTS]

    return MutationSummary(
        mks=report.mks,
        mks_lower_bound=report.mks_lower_bound,
        min_mks=min_mks,
        mode=report.mode,
        fallback_reason=report.fallback_reason,
        total_candidates=report.total_candidates,
        evaluated=report.evaluated,
        killed=report.killed,
        survived=report.survived,
        equivalent=report.equivalent,
        undecided=report.undecided,
        unknown=report.unknown,
        samples=report.samples,
        survivors=listed(MutantStatus.SURVIVED),
        unknown_mutants=listed(MutantStatus.UNKNOWN),
    )


def _diff_result(report: EquivalenceReport) -> DiffResult:
    return DiffResult(
        equivalent=report.status is EquivalenceStatus.EQUIVALENT,
        status=report.status,
        spec_a=report.spec_a,
        spec_b=report.spec_b,
        precondition_status=report.precondition_status,
        postcondition_status=report.postcondition_status,
        precondition_disagreement=report.precondition_disagreement,
        postcondition_disagreement=report.postcondition_disagreement,
        findings=report.findings,
    )


# ---------------------------------------------------------------------------
# next_steps
# ---------------------------------------------------------------------------


def _next_steps(report: AuditReport) -> list[str]:
    """What to fix, most important first: load errors, then each function's problems."""
    steps = [f"Fix the load error: {error.message}" for error in report.errors]
    for fn in report.functions:
        steps.extend(_function_steps(fn))
    return steps


def _function_steps(fn: FunctionAudit) -> list[str]:
    """One function's steps: contract defects, the implementation, mutants, then warnings.

    A CRITICAL ``IMPL_VIOLATION`` is left to the implementation's own step
    (:func:`_verification_steps`), which states the counterexample and what to
    change, so one violation is not listed twice.  The Engine 1 warnings in
    :data:`_ADVISORY_KINDS` come last: they do not fail the gate, but each
    points at a contract that accepts too much (or can raise).
    """
    name = f"`{fn.function}`"
    critical = [
        f
        for f in fn.findings
        if f.severity is Severity.CRITICAL and f.kind is not FindingKind.IMPL_VIOLATION
    ]
    steps = [f"{name}: fix the {f.kind.value} finding: {f.message}" for f in critical]
    vacuity = fn.vacuity
    if vacuity is not None and vacuity.gate_undecided:
        steps.append(
            f"{name}: the solver could not decide {', '.join(vacuity.gate_undecided)}; simplify "
            "the clauses (or bound the inputs with @spec_meta(domain_bounds=...)) so the "
            "contract can be checked"
        )
    if vacuity is None or vacuity.gate_failure is not None:
        return steps  # nothing below is meaningful until the contract itself is fixed
    steps.extend(_verification_steps(name, fn.verification))
    violated = fn.verification is not None and fn.verification.status is VerificationStatus.VIOLATED
    mutation = fn.mutation
    if mutation is not None:
        survivors = [m for m in mutation.mutants if m.status is MutantStatus.SURVIVED]
        steps.extend(
            _survivor_step(name, m, violated=violated) for m in survivors[:MAX_LISTED_MUTANTS]
        )
        if len(survivors) > MAX_LISTED_MUTANTS:
            after = "fixing the implementation" if violated else "strengthening the postconditions"
            more = counted(
                len(survivors) - MAX_LISTED_MUTANTS, "more mutant survives", "more mutants survive"
            )
            steps.append(f"{name}: {more}; audit again after {after}")
        unknown = [m for m in mutation.mutants if m.status is MutantStatus.UNKNOWN]
        if unknown:
            example = unknown[0]
            why = f": {example.reason}" if example.reason else ""
            steps.append(
                f"{name}: {counted(len(unknown), 'mutant')} could not be classified (e.g. "
                f"{example.mutant_id}, {example.description}{why}); an unclassified mutant "
                "counts against the gate when it could lower the score below the minimum"
            )
    steps.extend(
        f"{name}: resolve the {f.kind.value} warning: {f.message}"
        for f in vacuity.findings
        if f.kind in _ADVISORY_KINDS
    )
    return steps


_ADVISORY_KINDS: Final = frozenset({FindingKind.UNDERSPECIFIED_OUTPUT, FindingKind.PARTIAL_CLAUSE})
"""Engine 1 warnings listed in ``next_steps`` (``REDUNDANT_CLAUSE`` is not: it is harmless)."""


def _verification_steps(name: str, verification: VerificationReport | None) -> list[str]:
    """The implementation's step: a counterexample to fix, or why it is unverified."""
    if verification is None or verification.verified:
        return []
    if verification.status is VerificationStatus.VIOLATED:
        witness = verification.counterexample
        evidence = ""
        if witness is not None:
            evidence = f" on {_witness_input(witness)}"
            if RESULT_NAME in witness.outputs:
                evidence += f": it returns {witness.output_text(RESULT_NAME)}"
            elif witness.note and not _unreadable(witness):
                evidence += f": {witness.note}"
        clauses = ", ".join(f"`{c}`" for c in verification.failing_clauses)
        label = agree(len(verification.failing_clauses), "postcondition", "postconditions")
        failing = f"; failing {label}: {clauses}" if clauses else ""
        return [
            f"{name}: the implementation violates the contract{evidence}{failing}. Fix the "
            "implementation, or the contract if it states the wrong behaviour"
        ]
    if verification.status is VerificationStatus.UNKNOWN:
        why = next(
            (f.message for f in verification.findings if f.kind is FindingKind.IMPL_UNVERIFIED),
            verification.fallback_reason,
        )
        if why is not None:
            # The finding starts "`name` could not be verified: ..."; do not say it twice.
            why = why.removeprefix(f"{name} could not be verified: ")
        return [f"{name}: the implementation could not be verified" + (f": {why}" if why else "")]
    return []


def _unreadable(witness: Witness) -> bool:
    """Whether a witness has no values because they could not be read (its note says why).

    A witness of a function without parameters also has no inputs, but it has
    outputs; one whose values Z3's model could not provide has neither, only a
    note.
    """
    return not witness.inputs and not witness.outputs and bool(witness.note)


def _witness_input(witness: Witness) -> str:
    """The witness's input as text: ``a=1, b=2``, ``no arguments``, or why it is unknown."""
    if _unreadable(witness):
        return f"an input Z3 found whose values could not be read ({witness.note})"
    return _values(witness.inputs)


def _survivor_step(name: str, mutant: MutantResult, *, violated: bool = False) -> str:
    """One surviving mutant as an instruction: which input, which outputs, what to do.

    ``violated``: Engine 4 found that the implementation violates its contract.
    Then the mutant may be the correct behaviour (``return 0`` survives where
    the contract demands ``0`` and the implementation returns ``1``), so the
    step says to fix the implementation and audit again, not to strengthen
    the postconditions against it.
    """
    evidence = ""
    witness = mutant.witness
    if witness is not None:
        outputs = witness.outputs
        if _REFERENCE in outputs and _MUTANT in outputs:
            evidence = (
                f": on {_witness_input(witness)} the implementation "
                f"{_reference_outcome(witness)} and the mutant gives "
                f"{witness.output_text(_MUTANT)}, which every postcondition accepts"
            )
        elif outputs:
            evidence = (
                f": on {_witness_input(witness)} ({_values(outputs)}) every postcondition "
                "accepts the mutant's output"
            )
        else:
            evidence = (
                f": on {_witness_input(witness)} every postcondition accepts the mutant's output"
            )
    if violated:
        return (
            f"{name}: mutant {mutant.mutant_id} survives ({mutant.description}){evidence}. "
            "The implementation violates the contract, so this mutant may be the correct "
            "behaviour: fix the implementation first, then audit again before strengthening "
            "the postconditions"
        )
    return (
        f"{name}: mutant {mutant.mutant_id} survives ({mutant.description}){evidence}. "
        "Strengthen the postconditions so they reject it"
    )


def _reference_outcome(witness: Witness) -> str:
    """What the implementation did on a survivor's witness, as a verb phrase.

    Engine 2 lists an output whose program did not return in
    :attr:`~custodes.reporting.models.Witness.not_returned` (``raises`` or
    ``timeout``); otherwise the output is the value it returned, even a ``str``
    that reads ``"raises"``.
    """
    marker = witness.not_returned.get(_REFERENCE)
    if marker == "raises":
        return "raises"
    if marker == "timeout":
        return "does not return within the per-call time limit"
    return f"gives {witness.output_text(_REFERENCE)}"


_REFERENCE: Final = "reference"
_MUTANT: Final = "mutant"
"""Witness output labels of a surviving mutant (Engine 2): the implementation's and the mutant's."""


def _values(values: dict[str, JsonValue]) -> str:
    """``a=1, b=2`` (``no arguments`` when empty), with values that are always printable."""
    return ", ".join(f"{key}={value_repr(value)}" for key, value in values.items()) or (
        "no arguments"
    )


# ---------------------------------------------------------------------------
# JSON safety
# ---------------------------------------------------------------------------


def _json_safe_model(model: _M) -> _M:
    """``model`` with every value JSON- and UTF-8-safe (see :func:`_json_safe`)."""
    return type(model).model_validate(_json_safe(model.model_dump(mode="json")))


def _json_safe(value: object) -> JsonValue:
    """``value`` (JSON-compatible data) that any JSON encoder can always write as UTF-8.

    As ``cli._json_safe``: ``nan``/``inf`` become ``None`` and an ``int`` too
    long for Python to convert to text becomes ``"<int with N decimal digits>"``
    (:func:`~custodes.reporting.models.value_repr`).  In addition, strings (and
    keys) with a lone surrogate are escaped (:func:`_safe_text`).
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, str):
        return _safe_text(value)
    if isinstance(value, int):
        return value_repr(value) if int_too_long(value) else value
    if isinstance(value, dict):
        return {_safe_text(str(key)): _json_safe(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_safe(item) for item in value]
    raise TypeError(f"not JSON data: {type(value).__name__}")


def _safe_text(text: str) -> str:
    """``text`` with lone surrogates (which UTF-8 cannot encode) written as ``\\udXXX`` escapes."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-8", "backslashreplace").decode("utf-8")
    return text


def _exception_text(exc: BaseException) -> str:
    """``str(exc)``, or a placeholder when even that fails."""
    try:
        return str(exc)
    except Exception:
        return "<message cannot be shown>"


if __name__ == "__main__":
    main()
