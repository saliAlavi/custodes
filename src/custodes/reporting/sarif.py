"""SARIF 2.1.0 export of an :class:`~custodes.reporting.models.AuditReport` or
:class:`~custodes.reporting.models.AuditTestsReport`.

:func:`to_sarif` turns an audit into one SARIF log (OASIS SARIF 2.1.0,
<https://docs.oasis-open.org/sarif/sarif/v2.1.0/>) that GitHub Code Scanning
shows as inline pull-request annotations (SPECS.md §8.3, ARCHITECTURE.md §4.8).
The log has exactly one run:

* ``tool.driver``: name ``Custodes``, ``version`` and ``semanticVersion``
  :data:`custodes.__version__`, ``informationUri`` (:func:`information_uri`: the
  home page the installed package's metadata declares, omitted when it declares
  none), and one rule per
  :class:`~custodes.reporting.models.FindingKind` member in enum order (``id`` =
  the kind's value, ``name`` = its CamelCase form, short and full descriptions,
  help text, ``defaultConfiguration.level`` from the kind's typical severity,
  ``properties.tags`` :data:`RULE_TAGS`, or :data:`TEST_RULE_TAGS` for the kinds only
  ``audit-tests`` reports).  There is no other rule: a file or
  function that could not be loaded is a ``CRITICAL`` ``UNSUPPORTED_SPEC``
  finding (ADR 0013 §2) and uses that kind's rule, like every other finding.
  A kind added to the enum later gets a rule with generic text, so the exporter
  needs no change (ARCHITECTURE.md §6).
* ``results``: one per finding, in report order (:attr:`AuditReport.all_findings`:
  file-level errors first).  ``ruleId``/``ruleIndex`` name the rule of the
  finding's kind (for the entries of :attr:`AuditReport.errors`:
  :data:`LOAD_ERROR_RULE_ID`, i.e. ``UNSUPPORTED_SPEC``);
  ``level`` maps :class:`~custodes.reporting.models.Severity` through
  :data:`LEVELS`; ``message.text`` is the finding's message plus, when the
  finding has a witness with values, a line ``Witness: a=1, b=2 -> result=3``
  (values as Python ``repr``).
* Locations: ``physicalLocation.artifactLocation.uri`` is the POSIX path relative
  to ``base_path`` with ``uriBaseId`` :data:`SRCROOT_BASE_ID` when the file lies
  under ``base_path`` (a relative path is taken relative to the working
  directory); a relative path without ``base_path`` is kept as given, also with
  ``uriBaseId`` :data:`SRCROOT_BASE_ID`; any other path becomes an absolute
  ``file://`` URI.  URIs are percent-encoded (RFC 3986).  The path is the
  finding's, else (load errors) the ``path:line:`` (or ``path:``) prefix of the
  message, else its function's, else the only audited file; pseudo paths such
  as ``<string>`` give no physical location.  ``region.startLine`` is the
  finding's line (for load errors also the message's), else its function's
  line, else ``1`` (always ``>= 1``);
  ``startColumn`` is the finding's own column when it has one
  (:class:`~custodes.reporting.models.SourceLocation` columns are already
  1-based, as SARIF's: the engines convert the IR's 0-based columns).
  ``logicalLocations`` names the function (``kind`` ``"function"``).
* ``partialFingerprints[`` :data:`FINGERPRINT_KEY` ``]``: the SHA-256 (hex) of
  ``json.dumps([kind, function, clause or "", artifact uri or ""])``; a finding
  that repeats an earlier finding's key in the same report hashes
  ``f"{key}#{n}"`` for its ``n``-th repetition instead, so
  fingerprints are distinct within a run and stable across runs and checkouts
  (no line numbers, messages or witness values are hashed).
* ``properties.custodes``: the finding's ``kind``, ``severity``, ``function``,
  ``clause``, ``witness``, ``solver_status`` and ``details``, JSON-safe.
* ``invocations``: ``[{"executionSuccessful": true}]``; ``originalUriBaseIds``
  maps :data:`SRCROOT_BASE_ID` to the ``file://`` URI of ``base_path`` (with a
  trailing slash) when ``base_path`` is given; ``run.properties.custodes``
  carries the CI verdict (``passed``, ``failure_reasons``, ``min_mks``, ``files``).

For an ``audit-tests`` report (ADR 0022) the results are its load errors, its static
findings, then the findings of its mutation testing; the findings a ``# custodes:
ignore`` comment suppressed follow, each with ``suppressions: [{"kind": "inSource"}]``.
The verdict also has ``command`` (``"audit-tests"``) and ``fail_on``.

Everything is JSON-safe (``json.dumps(..., allow_nan=False)`` succeeds):
non-finite floats become the strings ``"nan"``, ``"inf"`` and ``"-inf"``, an
``int`` too long for Python to write as text (an implementation can return one)
becomes ``"<int with N decimal digits>"``, and lone surrogates in strings
(possible in Z3 string witnesses) are written as ``\\udXXX`` escapes so the log
encodes as UTF-8.  The output depends only on the
report, ``base_path`` and (for relative paths with ``base_path``) the working
directory: identical inputs give identical dicts.

Example:
    >>> from custodes.reporting.models import AuditReport
    >>> log = to_sarif(AuditReport(version="0"))
    >>> log["version"], len(log["runs"]), log["runs"][0]["results"]
    ('2.1.0', 1, [])
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass
from email.message import Message
from enum import Enum
from importlib import metadata
from pathlib import Path, PurePath, PureWindowsPath
from typing import Final, cast
from urllib.parse import quote_from_bytes, urlsplit

from pydantic import JsonValue

from custodes import __version__
from custodes.reporting.models import (
    TEST_AUDIT_KINDS,
    AuditReport,
    AuditTestsReport,
    Finding,
    FindingKind,
    FunctionAudit,
    Severity,
    Witness,
    int_too_long,
    value_repr,
)

__all__ = [
    "FINGERPRINT_KEY",
    "LEVELS",
    "LOAD_ERROR_RULE_ID",
    "RULE_TAGS",
    "SARIF_SCHEMA_URI",
    "SARIF_VERSION",
    "SRCROOT_BASE_ID",
    "TEST_RULE_TAGS",
    "TOOL_NAME",
    "home_page",
    "information_uri",
    "to_sarif",
]

SARIF_SCHEMA_URI: Final = "https://json.schemastore.org/sarif-2.1.0.json"
"""The ``$schema`` of every log."""
SARIF_VERSION: Final = "2.1.0"
"""The SARIF format version of every log."""
TOOL_NAME: Final = "Custodes"
"""``tool.driver.name``."""
SRCROOT_BASE_ID: Final = "%SRCROOT%"
"""``uriBaseId`` of relative artifact URIs (GitHub resolves it to the repository root)."""
LOAD_ERROR_RULE_ID: Final = FindingKind.UNSUPPORTED_SPEC.value
"""Rule of the results for :attr:`AuditReport.errors` (files or functions that did not load).

It is the rule of their finding kind, ``UNSUPPORTED_SPEC`` (ADR 0013 §2), so a load
error has the same id in the terminal, JSON and SARIF output; there is no extra rule.
"""
FINGERPRINT_KEY: Final = "custodesFinding/v1"
"""Key of the Custodes fingerprint in ``partialFingerprints``."""
RULE_TAGS: Final[tuple[str, ...]] = ("custodes", "specification")
"""``properties.tags`` of every rule except those of :data:`TEST_RULE_TAGS`."""
TEST_RULE_TAGS: Final[tuple[str, ...]] = ("custodes", "testing")
"""``properties.tags`` of the rules of the kinds only ``custodes audit-tests`` reports."""

LEVELS: Final[Mapping[Severity, str]] = {
    Severity.CRITICAL: "error",
    Severity.HIGH: "error",
    Severity.WARNING: "warning",
    Severity.INFO: "note",
}
"""SARIF ``level`` of each :class:`~custodes.reporting.models.Severity`."""

_COLUMN_KIND: Final = "unicodeCodePoints"
"""How columns count: SourceLocation columns count characters (code points)."""

_PATH_LINE_PREFIX: Final = re.compile(r"(?P<path>[^\n]+?):(?P<line>\d+): ")
"""The ``path:line: `` prefix of a :class:`~custodes.errors.SpecParseError` message."""

_PSEUDO_PATH: Final = re.compile(r"<[^\n]*>")
"""Origins such as ``<string>`` or ``<stdin>`` that name no file."""


@dataclass(frozen=True)
class _RuleText:
    """The fixed documentation of one rule."""

    short: str
    full: str
    help: str
    severity: Severity


_RULE_TEXTS: Final[dict[str, _RuleText]] = {
    FindingKind.VACUOUS_PRECONDITION.value: _RuleText(
        "No input satisfies the preconditions.",
        "No input satisfies the preconditions (together with the domain bounds), so every "
        "implementation satisfies the contract vacuously and verifying it proves nothing.",
        "Correct or remove the contradictory preconditions; the finding names a minimal "
        "conflicting subset.",
        Severity.CRITICAL,
    ),
    FindingKind.UNSATISFIABLE_SPEC.value: _RuleText(
        "No return value satisfies the postconditions.",
        "For every valid input the postconditions contradict each other (given the "
        "preconditions), so no implementation can meet the contract.",
        "Fix the conflicting postconditions the finding names.",
        Severity.CRITICAL,
    ),
    FindingKind.TAUTOLOGICAL_POSTCONDITION.value: _RuleText(
        "The postconditions accept any return value.",
        "For every valid input the postconditions hold whatever the function returns (they "
        "follow from the preconditions alone, or there are none), so the contract does not "
        "constrain the result.",
        "Add postconditions that relate `result` to the inputs.",
        Severity.CRITICAL,
    ),
    FindingKind.REDUNDANT_CLAUSE.value: _RuleText(
        "A clause is implied by the other clauses.",
        "Removing the clause changes neither which inputs are valid (precondition) nor which "
        "return values are allowed (postcondition).  A redundant clause may still guard a "
        "later clause against raising.",
        "Delete the clause, or keep it on purpose if it documents intent or guards the "
        "evaluation of a later clause.",
        Severity.WARNING,
    ),
    FindingKind.UNDERSPECIFIED_OUTPUT.value: _RuleText(
        "A valid input allows more than one return value.",
        "For some valid input two different return values satisfy every postcondition: the "
        "contract does not determine the result.",
        "Strengthen the postconditions if one exact result is intended; mark the function "
        "@spec_meta(nondeterministic=True) if several results are acceptable.",
        Severity.WARNING,
    ),
    FindingKind.PARTIAL_CLAUSE.value: _RuleText(
        "A clause raises in Python on inputs its predecessors accept.",
        "The clause cannot be evaluated (division by zero, index out of range, ...) for an "
        "input (and output) that passes the preceding clauses; an evaluation error counts "
        "as a violation (ADR 0002).",
        "Add a guarding clause before it (e.g. `b != 0` before `a // b > 0`) or rewrite it "
        "so it is defined on every valid input.",
        Severity.WARNING,
    ),
    FindingKind.WEAK_SPEC.value: _RuleText(
        "The contract accepts wrong implementations.",
        "Single-point mutants of the implementation behave differently on some valid input, "
        "yet the contract accepts their results: the mutation kill score "
        "killed / (killed + survived) is below the minimum.",
        "Strengthen the postconditions so that they reject the surviving mutants; the finding "
        "lists survivors with witnesses.",
        Severity.WARNING,
    ),
    FindingKind.PRECONDITION_DISAGREEMENT.value: _RuleText(
        "Two specs disagree on which inputs are valid.",
        "One spec's preconditions accept an input that the other spec's preconditions reject.",
        "Decide which inputs are meant to be valid and align the preconditions.",
        Severity.WARNING,
    ),
    FindingKind.POSTCONDITION_DISAGREEMENT.value: _RuleText(
        "Two specs disagree on which return values are allowed.",
        "For an input both specs accept, one spec allows a return value that the other forbids.",
        "Decide which result is intended and align the postconditions.",
        Severity.WARNING,
    ),
    FindingKind.IMPL_VIOLATION.value: _RuleText(
        "The implementation violates its contract.",
        "On a valid input the implementation raises, returns a value of the wrong type, or "
        "returns a value on which a postcondition does not hold.",
        "Fix the implementation or the contract; the finding gives the counterexample and the "
        "failing clauses.",
        Severity.CRITICAL,
    ),
    FindingKind.IMPL_UNVERIFIED.value: _RuleText(
        "The implementation could not be verified.",
        "Neither a symbolic proof nor bounded dynamic testing reached a verdict.  An "
        "unverified implementation is not a pass.",
        "Raise timeout_ms, simplify the code or the clauses, or make the module importable in "
        "the sandbox.",
        Severity.WARNING,
    ),
    FindingKind.PROOF_CONTRADICTED.value: _RuleText(
        "Running the implementation contradicts a symbolic proof.",
        "Z3 proved that the implementation satisfies its contract, but running it on sampled "
        "valid inputs found a violation, usually because Z3 analyses float values as exact "
        "real numbers (ADR 0004).  Python is the reference semantics, so the implementation is "
        "reported as violated, with the concrete counterexample in the IMPL_VIOLATION finding.",
        "Fix the implementation or the contract for the concrete counterexample; for float code, "
        "state the clause so that rounding does not matter (e.g. with a tolerance).",
        Severity.WARNING,
    ),
    FindingKind.PROOF_UNCHECKED.value: _RuleText(
        "A symbolic proof could not be cross-checked by running the implementation.",
        "Every Z3 proof of an implementation is also checked by running the implementation on "
        "sampled valid inputs.  That check could not run (for example, the module cannot be "
        "imported in the sandbox), so the verdict rests on the symbolic proof alone.",
        "Make the module importable without side effects if the proof should also be checked "
        "by execution.",
        Severity.INFO,
    ),
    FindingKind.SOLVER_UNKNOWN.value: _RuleText(
        "The SMT solver could not decide a check.",
        "A Z3 query ended unknown (time limit or incompleteness, e.g. quantifiers or "
        "non-linear arithmetic).  The check is not treated as a pass.",
        "Raise timeout_ms or quantifier_bound, or simplify the clause.",
        Severity.WARNING,
    ),
    FindingKind.UNSUPPORTED_SPEC.value: _RuleText(
        "A spec could not be loaded or uses a construct Custodes cannot analyse.",
        "The file could not be read or parsed (for `custodes audit-tests`: a test or target "
        "file), or the contract or its signature uses syntax, types or operations outside the "
        "supported grammar, so it was not analysed.  The other functions and files are still "
        "audited.",
        "Fix the reported syntax or contract error, or rewrite the clause within the supported "
        "grammar (SPECS.md §5).",
        Severity.CRITICAL,
    ),
    FindingKind.SYMBOLIC_FALLBACK.value: _RuleText(
        "Symbolic analysis fell back to dynamic testing.",
        "The implementation (or some of its mutants) could not be translated to Z3, e.g. "
        "because it uses loops, so it was run on sampled valid inputs instead: bounded "
        "evidence, not a proof.",
        "No action is needed; loop-free code is analysed symbolically.",
        Severity.INFO,
    ),
    FindingKind.FLOAT_ABSTRACTION.value: _RuleText(
        "float values are analysed as exact real numbers.",
        "Z3 models float values as exact reals: rounding, overflow, inf and nan are not "
        "modelled (ADR 0004).  Verdicts hold for that abstraction.",
        "Keep the abstraction in mind when reading float verdicts; witnesses that do not "
        "replay in Python are reported separately.",
        Severity.INFO,
    ),
    FindingKind.STRING_ABSTRACTION.value: _RuleText(
        "str values are analysed as Z3 strings.",
        "Z3 string characters end at U+2FFFF, while Python strings may hold characters up to "
        "U+10FFFF (ADR 0008).  Verdicts hold for strings without such characters.",
        "No action is needed unless inputs may contain characters above U+2FFFF.",
        Severity.INFO,
    ),
    FindingKind.WITNESS_REPLAY_MISMATCH.value: _RuleText(
        "A solver witness does not replay concretely in Python.",
        "Re-running a Z3 witness with Python semantics gave a different outcome, usually "
        "because of the float to real-number abstraction; the symbolic verdict is kept.",
        "Check the witness by hand, or state the clause so that float rounding does not matter.",
        Severity.WARNING,
    ),
    FindingKind.NO_ASSERTIONS.value: _RuleText(
        "A test checks nothing.",
        "The test has no assertion that can run (no `assert`, assertion method, `pytest.raises` "
        "or assertion helper), or its only assertions are unreachable, so it passes whatever "
        "the code under test does.  Hypothesis `@given` tests and skipped tests are not "
        "flagged.",
        "Assert on the result, or use `pytest.raises` for an expected error.  A smoke test that "
        "only checks that nothing raises can say so with `# custodes: ignore[NO_ASSERTIONS]`.",
        Severity.CRITICAL,
    ),
    FindingKind.TAUTOLOGICAL_ASSERTION.value: _RuleText(
        "An assertion can never fail.",
        "The asserted condition is true whatever the code under test does: a constant, a "
        "non-empty tuple (`assert (x, 'message')`), `assert mock.called_once_with(...)` (not an "
        "assertion method), or a condition that Z3 proves true for every value (`len(x) >= 0`, "
        "`x is x`).  A condition proved only for values compared as numbers (`x == x` fails "
        "for NaN) says so in `details.holds_for`, and is a warning in a test about NaN or "
        "equality.",
        "Compare the result with an expected value computed independently of the code under test.",
        Severity.CRITICAL,
    ),
    FindingKind.BROAD_EXCEPTION_SWALLOW.value: _RuleText(
        "A test hides errors.",
        "A broad handler (`except Exception:`, `except BaseException:`, a bare `except:`, or "
        "`except AssertionError:` around the test's own assertions) whose body only passes, "
        "returns, prints or logs, or `pytest.raises(Exception)` / `assertRaises(Exception)` "
        "without `match=` that never inspects the error, lets the test pass when the code "
        "fails in an unexpected way.",
        "Catch only the exception you expect and assert on it, e.g. "
        "`pytest.raises(ValueError, match='...')`.",
        Severity.HIGH,
    ),
    FindingKind.OVER_MOCKED_TEST.value: _RuleText(
        "A test checks only its own mocks.",
        "Proven (`details.evidence` = `proven`): every assertion reads only values the test's "
        "mocks were set up to produce, and the test calls no production code.  Heuristic "
        "(`heuristic`, a warning): the test replaces the function it is named after with a "
        "stand-in and calls the stand-in.",
        "Call the real code under test and mock only its dependencies.",
        Severity.HIGH,
    ),
    FindingKind.TRIVIAL_HYPOTHESIS_ASSUME.value: _RuleText(
        "Hypothesis assumptions reject every input.",
        "`assume(False)`, or unconditional `assume(...)` calls that Z3 proves cannot all hold "
        "(together with the bounds of the `@given` strategies), make Hypothesis discard every "
        "generated example, so the property is never checked.",
        "Remove the contradictory assumption, or generate the values you need with the "
        "strategy (`st.integers(min_value=...)`).",
        Severity.HIGH,
    ),
    FindingKind.WEAK_TEST_SUITE.value: _RuleText(
        "The tests miss changes to the code they test.",
        "Single-point mutants of a target function still pass every test file that imports "
        "it: the mutation kill score killed / (killed + survived) is below the minimum.  Runs "
        "that time out, crash or cannot start are UNKNOWN and never counted as killed.",
        "Add assertions that fail for the surviving mutants the result lists.  A survivor can "
        "also be an equivalent mutant (one that behaves exactly like the original).",
        Severity.HIGH,
    ),
}
"""Documentation of every known rule, keyed by rule id."""


def to_sarif(
    report: AuditReport | AuditTestsReport, *, base_path: Path | None = None
) -> dict[str, JsonValue]:
    """Export ``report`` as a SARIF 2.1.0 log (one run; see the module docstring).

    Args:
        report: The audit (``custodes audit`` or ``custodes audit-tests``) to export.
        base_path: The source root (e.g. the repository checkout).  Paths under it
            become relative URIs with ``uriBaseId`` ``%SRCROOT%``, and the run's
            ``originalUriBaseIds`` maps ``%SRCROOT%`` to its ``file://`` URI.

    Returns:
        The log as a JSON-safe dict, ready for ``json.dumps(..., allow_nan=False)``.
    """
    rule_ids = [kind.value for kind in FindingKind]
    rule_index = {rule_id: i for i, rule_id in enumerate(rule_ids)}
    locator = _Locator(base_path, report.files)
    fingerprints = _Fingerprints()

    results: list[JsonValue] = [
        _result(
            error,
            rule_id=error.kind.value,
            rule_index=rule_index[error.kind.value],
            function=None,
            locator=locator,
            fingerprints=fingerprints,
            is_load_error=True,
        )
        for error in report.errors
    ]
    if isinstance(report, AuditTestsReport):
        located = [
            *((f, False) for f in report.findings),
            *((f, False) for fn in report.mutation.functions for f in fn.findings),
            *((f, True) for f in report.suppressed),
        ]
        for finding, suppressed in located:
            result = _result(
                finding,
                rule_id=finding.kind.value,
                rule_index=rule_index[finding.kind.value],
                function=None,
                locator=locator,
                fingerprints=fingerprints,
                is_load_error=False,
            )
            if suppressed:
                result["suppressions"] = [{"kind": "inSource"}]
            results.append(result)
    else:
        for function in report.functions:
            results.extend(
                _result(
                    finding,
                    rule_id=finding.kind.value,
                    rule_index=rule_index[finding.kind.value],
                    function=function,
                    locator=locator,
                    fingerprints=fingerprints,
                    is_load_error=False,
                )
                for finding in function.findings
            )

    rules: list[JsonValue] = [_rule(rule_id) for rule_id in rule_ids]
    driver: dict[str, JsonValue] = {
        "name": TOOL_NAME,
        "version": __version__,
        "semanticVersion": __version__,
        "rules": rules,
    }
    home = information_uri()
    if home is not None:
        driver["informationUri"] = home
    invocation: dict[str, JsonValue] = {"executionSuccessful": True}
    verdict: dict[str, JsonValue] = {
        "passed": report.passed,
        "failure_reasons": [_text(reason) for reason in report.failure_reasons],
        "min_mks": _json_safe(report.min_mks),
        "files": [_text(path) for path in report.files],
    }
    if isinstance(report, AuditTestsReport):
        verdict = {"command": report.command, **verdict, "fail_on": report.fail_on.value}
    if report.changes is not None:
        verdict["changes"] = _json_safe(report.changes.model_dump(mode="json"))
    sandbox = report.sandbox
    if sandbox is not None:
        verdict["sandbox"] = {
            "mode": sandbox.mode,
            "memory_limit": sandbox.memory_limit,
            "cpu_limit": sandbox.cpu_limit,
            "process_cleanup": sandbox.process_cleanup,
            "warnings": [_text(warning) for warning in sandbox.warnings],
        }
        if sandbox.warnings:
            # A degraded sandbox is a fact about the run, not a finding (ADR 0024).
            invocation["toolExecutionNotifications"] = [
                {
                    "level": "warning",
                    "message": {"text": _text(f"sandbox mode {sandbox.mode}: {warning}")},
                }
                for warning in sandbox.warnings
            ]
    run: dict[str, JsonValue] = {
        "tool": {"driver": driver},
        "invocations": [invocation],
    }
    base_uri = locator.base_uri
    if base_uri is not None:
        run["originalUriBaseIds"] = {SRCROOT_BASE_ID: {"uri": base_uri}}
    run["columnKind"] = _COLUMN_KIND
    run["results"] = results
    run["properties"] = {"custodes": verdict}
    return {"$schema": SARIF_SCHEMA_URI, "version": SARIF_VERSION, "runs": [run]}


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


def _rule(rule_id: str) -> dict[str, JsonValue]:
    """The ``reportingDescriptor`` of one rule."""
    text = _RULE_TEXTS.get(rule_id) or _generic_rule_text(rule_id)
    testing = rule_id in {kind.value for kind in TEST_AUDIT_KINDS}
    tags: list[JsonValue] = list(TEST_RULE_TAGS if testing else RULE_TAGS)
    return {
        "id": rule_id,
        "name": _camel_case(rule_id),
        "shortDescription": {"text": text.short},
        "fullDescription": {"text": text.full},
        "help": {"text": text.help},
        "defaultConfiguration": {"level": LEVELS[text.severity]},
        "properties": {"tags": tags},
    }


def _generic_rule_text(rule_id: str) -> _RuleText:
    """Documentation for a finding kind without a :data:`_RULE_TEXTS` entry."""
    words = rule_id.replace("_", " ").lower()
    return _RuleText(
        f"Custodes finding: {words}.",
        f"Custodes reported a `{rule_id}` finding; the result message explains it.",
        "Read the result message and its witness, if any.",
        Severity.WARNING,
    )


def _camel_case(rule_id: str) -> str:
    """``VACUOUS_PRECONDITION`` -> ``VacuousPrecondition``."""
    return "".join(part.capitalize() for part in rule_id.split("_") if part)


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


def _result(
    finding: Finding,
    *,
    rule_id: str,
    rule_index: int,
    function: FunctionAudit | None,
    locator: _Locator,
    fingerprints: _Fingerprints,
    is_load_error: bool,
) -> dict[str, JsonValue]:
    """The SARIF ``result`` of one finding."""
    place = locator.place(finding, function, is_load_error=is_load_error)
    result: dict[str, JsonValue] = {
        "ruleId": rule_id,
        "ruleIndex": rule_index,
        "level": LEVELS[finding.severity],
        "message": {"text": _message(finding)},
    }
    location: dict[str, JsonValue] = {}
    if place.artifact is not None:
        location["physicalLocation"] = {"artifactLocation": place.artifact, "region": place.region}
    logical = _logical_name(finding, place.path)
    if logical is not None:
        logical_location: dict[str, JsonValue] = {"name": logical, "kind": "function"}
        location["logicalLocations"] = [logical_location]
    if location:
        result["locations"] = [location]
    uri = place.artifact.get("uri") if place.artifact is not None else None
    result["partialFingerprints"] = {
        FINGERPRINT_KEY: fingerprints.next(
            finding.kind.value,
            finding.function,
            finding.clause,
            uri if isinstance(uri, str) else "",
        )
    }
    result["properties"] = {"custodes": _properties(finding)}
    return result


def _message(finding: Finding) -> str:
    """The finding's message, plus a ``Witness:`` line when it has witness values."""
    text = finding.message
    witness = _witness_text(finding.witness)
    if witness is not None:
        text = f"{text}\nWitness: {witness}"
    return _text(text)


def _witness_text(witness: Witness | None) -> str | None:
    """``a=1, b=2 -> result=3`` (inputs, then outputs); ``None`` without values."""
    if witness is None or not (witness.inputs or witness.outputs):
        return None
    inputs = _assignments(witness.inputs) if witness.inputs else "(no inputs)"
    if not witness.outputs:
        return inputs
    outputs = ", ".join(f"{name}={witness.output_text(name)}" for name in witness.outputs)
    return f"{inputs} -> {outputs}"


def _assignments(values: Mapping[str, JsonValue]) -> str:
    """``name=value`` pairs (values as Python ``repr``), comma-separated, in order.

    An ``int`` too long for Python to print is ``<int with N decimal digits>``
    (:func:`~custodes.reporting.models.value_repr`).
    """
    return ", ".join(f"{name}={value_repr(value)}" for name, value in values.items())


def _logical_name(finding: Finding, path: str | None) -> str | None:
    """The function a finding is about, unless it names no function (``<file>``, a path)."""
    name = finding.function
    if not name or _PSEUDO_PATH.fullmatch(name) or name == path:
        return None
    return _text(name)


def _properties(finding: Finding) -> dict[str, JsonValue]:
    """``properties.custodes`` of a result: the finding's structured data, JSON-safe."""
    return {
        "kind": finding.kind.value,
        "severity": finding.severity.value,
        "function": _text(finding.function),
        "clause": None if finding.clause is None else _text(finding.clause),
        "witness": None if finding.witness is None else _json_safe(finding.witness.model_dump()),
        "solver_status": None if finding.solver_status is None else finding.solver_status.value,
        "details": _json_safe(finding.details),
    }


class _Fingerprints:
    """Stable fingerprints that are distinct within one log."""

    def __init__(self) -> None:
        self._seen: dict[str, int] = {}

    def next(self, kind: str, function: str, clause: str | None, uri: str) -> str:
        """SHA-256 of the key; the n-th repetition (n >= 1) of a key also hashes ``n``."""
        key = json.dumps([kind, function, clause or "", uri], ensure_ascii=True)  # ASCII only
        occurrence = self._seen.get(key, 0)
        self._seen[key] = occurrence + 1
        material = key if occurrence == 0 else f"{key}#{occurrence}"
        return hashlib.sha256(material.encode("ascii")).hexdigest()


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Place:
    """Where a result points: the file (as reported and as a SARIF artifact) and the region."""

    path: str | None
    artifact: dict[str, JsonValue] | None
    region: dict[str, JsonValue]


class _Locator:
    """Maps finding locations onto SARIF artifact locations and regions."""

    def __init__(self, base_path: Path | None, files: list[str]) -> None:
        self._base = None if base_path is None else Path(os.path.abspath(base_path))
        self._files = sorted(files, key=len, reverse=True)
        self._only_file = files[0] if len(set(files)) == 1 else None

    @property
    def base_uri(self) -> str | None:
        """The ``file://`` URI of ``base_path``, with a trailing slash."""
        if self._base is None:
            return None
        uri = _file_uri(self._base)
        return uri if uri.endswith("/") else f"{uri}/"

    def place(
        self, finding: Finding, function: FunctionAudit | None, *, is_load_error: bool
    ) -> _Place:
        """The file and region of ``finding`` (see the module docstring for the fallbacks)."""
        own = finding.location
        path = own.path if own is not None else None
        line = own.line if own is not None and own.line is not None and own.line >= 1 else None
        column = own.column if line is not None and own is not None else None
        if is_load_error and (path is None or line is None):
            parsed_path, parsed_line = self._from_message(finding.message, path)
            path = path or parsed_path
            if line is None and parsed_line is not None:
                line, column = parsed_line, None
        fallback = function.location if function is not None else None
        if path is None and fallback is not None:
            path = fallback.path
        if (
            line is None
            and fallback is not None
            and fallback.line is not None
            and fallback.path in (None, path)
        ):
            line = fallback.line
        if path is None:
            path = self._only_file
        region: dict[str, JsonValue] = {"startLine": max(line or 1, 1)}
        if column is not None and column >= 1:
            region["startColumn"] = column
        artifact = None if path is None else self.artifact(path)
        return _Place(path=path, artifact=artifact, region=region)

    def artifact(self, path: str) -> dict[str, JsonValue] | None:
        """The ``artifactLocation`` of ``path``; ``None`` for pseudo paths like ``<string>``."""
        if not path or _PSEUDO_PATH.fullmatch(path):
            return None
        given = Path(path)
        if self._base is not None:
            absolute = Path(os.path.abspath(given))
            relative = _relative(absolute, self._base)
            if relative is None:
                relative = _relative(_resolved(absolute), _resolved(self._base))
            if relative is not None:
                return {"uri": _quote(relative), "uriBaseId": SRCROOT_BASE_ID}
            return {"uri": _file_uri(absolute)}
        if given.is_absolute():
            return {"uri": _file_uri(Path(os.path.abspath(given)))}
        return {"uri": _quote(posixpath.normpath(given.as_posix())), "uriBaseId": SRCROOT_BASE_ID}

    def _from_message(self, message: str, known: str | None) -> tuple[str | None, int | None]:
        """The ``path:line:`` (or ``path:``) prefix of a load error's message."""
        match = _PATH_LINE_PREFIX.match(message)
        if match is not None:
            candidate = match.group("path")
            plausible = candidate in self._files or bool(PurePath(candidate).suffix)
            if plausible and known in (None, candidate):
                return candidate, int(match.group("line"))
        if known is None:
            for file in self._files:
                if message.startswith(f"{file}:"):
                    return file, None
        return None, None


def _resolved(path: Path) -> Path:
    """``path`` with symbolic links resolved; unchanged if it cannot be resolved.

    ``Path.resolve`` raises ``RuntimeError`` (Python 3.11) or ``OSError`` on a
    symbolic link loop, which an audited directory can contain (its load error
    still needs a location).
    """
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path


def _relative(path: Path, base: Path) -> str | None:
    """``path`` relative to ``base`` as a POSIX string, if it lies strictly inside it."""
    try:
        relative = path.relative_to(base)
    except ValueError:
        return None
    text = relative.as_posix()
    return None if text in ("", ".") else text


def _quote(path: str) -> str:
    """Percent-encode a POSIX path for a URI (RFC 3986); undecodable bytes are kept."""
    try:
        raw = path.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        raw = path.encode("utf-8", "backslashreplace")
    return quote_from_bytes(raw, safe="/")


def _file_uri(absolute: PurePath) -> str:
    """The ``file://`` URI of an absolute path (RFC 8089): ``file:///C:/x`` for a Windows
    drive, ``file://server/share/x`` for a UNC path, ``file:///x`` for a POSIX path.

    It is built from the path's text alone, as :meth:`PurePath.as_uri` writes valid names,
    so the same path gives the same URI on every host.  ``as_uri`` itself is not used: it
    encodes with the host's filesystem encoding, so a name with a lone surrogate gets
    different bytes on Windows (``surrogatepass``) than on Linux, also for Windows paths
    from Python 3.14 on.

    >>> _file_uri(PureWindowsPath("C:/work/a b.py"))
    'file:///C:/work/a%20b.py'
    >>> _file_uri(PureWindowsPath("//server/share/x.py"))
    'file://server/share/x.py'
    """
    posix = absolute.as_posix()
    if isinstance(absolute, PureWindowsPath):
        drive = absolute.drive
        if len(drive) == 2 and drive[1] == ":":
            return f"file:///{drive}{_quote(posix[2:])}"
        if posix.startswith("//"):
            return f"file:{_quote(posix)}"
    return f"file://{_quote(posix)}"


# ---------------------------------------------------------------------------
# JSON safety
# ---------------------------------------------------------------------------


def _text(value: str) -> str:
    """``value`` with lone surrogates written as ``\\udXXX`` escapes (encodable as UTF-8)."""
    return value.encode("utf-8", "backslashreplace").decode("utf-8")


def _json_safe(value: object) -> JsonValue:
    """A JSON value equal to ``value`` where possible.

    Non-finite floats become strings (``"nan"``, ``"inf"``); an ``int`` too long
    for Python to write as text becomes ``"<int with N decimal digits>"``.
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value_repr(value) if int_too_long(value) else value
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, Enum):
        return _json_safe(value.value)
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, Mapping):
        return {_text(str(key)): _json_safe(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_safe(item) for item in value]
    return _text(str(value))


# ---------------------------------------------------------------------------
# The project's home page (tool.driver.informationUri)
# ---------------------------------------------------------------------------

_HOME_PAGE_LABELS: Final = ("homepage", "home", "home-page", "documentation")
"""``Project-URL`` labels read as the home page, in order of preference."""


def home_page(package_metadata: Message) -> str | None:
    """The home page an installed package's core metadata declares, if any.

    Reads ``Project-URL: <label>, <url>`` entries (``[project.urls]`` in
    ``pyproject.toml``), preferring the labels in :data:`_HOME_PAGE_LABELS`, then
    the legacy ``Home-page`` field.  Only absolute ``http(s)`` URLs count;
    nothing is guessed when none is declared.

    >>> m = Message(); m["Project-URL"] = "Homepage, https://example.org/x"
    >>> home_page(m)
    'https://example.org/x'
    >>> home_page(Message()) is None
    True
    """
    declared: dict[str, str] = {}
    for entry in package_metadata.get_all("Project-URL") or []:
        label, _, url = str(entry).partition(",")
        declared.setdefault(label.strip().lower(), url.strip())
    candidates = [declared.get(label, "") for label in _HOME_PAGE_LABELS]
    candidates.append(str(package_metadata.get("Home-page") or "").strip())
    for url in candidates:
        parts = urlsplit(url)
        if parts.scheme in ("http", "https") and parts.netloc:
            return url
    return None


def information_uri() -> str | None:
    """``tool.driver.informationUri``: the installed ``custodes`` package's declared home page.

    ``None`` (the optional SARIF property is then left out) when the package is
    not installed or declares no home page.
    """
    try:
        package_metadata = metadata.metadata("custodes")
    except metadata.PackageNotFoundError:
        return None
    return home_page(cast(Message, package_metadata))
