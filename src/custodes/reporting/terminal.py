"""Rich terminal rendering of Custodes reports (ARCHITECTURE.md §4.8).

Every result the CLI shows goes through this module; no other module prints.
Human-readable reports go through the ``render_*`` functions, to which the
caller passes the :class:`rich.console.Console` to write to (the CLI's console,
or a recording console in tests).  The CLI's streams are handled here too:
:func:`stdout_console` and :func:`stderr_console` create its consoles,
:func:`print_json` writes a JSON (or SARIF) document on stdout,
:func:`print_error`, :func:`print_warning` and :func:`print_traceback` write
diagnostics on stderr, :func:`print_version` the ``--version`` line,
:func:`render_audit_summary` the one-line summary of ``audit --output``, and
:func:`plain_text` captures a rendering as text for a report file.

Rendering rules:

* Text that comes from user input or from the engines (clause sources,
  messages, witness values, prompts, task ids) is always wrapped in
  :class:`rich.text.Text` and never parsed as console markup, so ``[bold]`` in a
  clause or ``:smile:`` in a witness string is printed as written.
* Witness values are shown as Python literals (:func:`format_value`): strings
  with ``repr``, lists as Python lists.  A value longer than
  :data:`MAX_VALUE_CHARS` characters is cut and ends in an ellipsis; free text
  longer than :data:`MAX_TEXT_CHARS` is cut the same way.  The JSON output keeps
  everything.
* Output is deterministic.  There are no timestamps; the only timing figures
  are the per-check milliseconds in an audit's Engine 1 table and a benchmark
  run's wall time.
* Colour only emphasises: with colour off (``Console(no_color=True)``) the text
  says the same.  Severities are coloured CRITICAL red, WARNING yellow and INFO
  blue.
* Control characters never reach the terminal raw (:func:`escape_controls`): in
  everything printed on the consoles of :func:`stdout_console`,
  :func:`stderr_console` and :func:`plain_text`, C0 controls other than newline
  and tab, DEL, C1 controls and the bidirectional formatting characters are
  written as ``\\x1b`` / ``\\u202e`` escapes, so a task id, a signature, a
  clause or a message quoting them cannot clear the screen, move the cursor or
  reorder what is shown.  The consoles' own colour codes are unaffected.  JSON
  output writes those characters as ``\\u`` escapes (the same data).
* Output never fails on text the stream cannot encode (:func:`tolerate_unencodable`):
  characters the stream's encoding lacks, or lone surrogates (a file name that
  is not UTF-8), are written as ``\\x..``/``\\u..`` escapes (on a stream that
  already escapes surrogates, a C/POSIX locale's stdout, surrogates stay the raw
  bytes they stand for); JSON falls back to ASCII escapes (:func:`json_text`).
* Without a stdout at all (``>&-``) nothing is written, in every format.  When
  the reader of stdout closes the pipe (``| head -1``), the write raises
  :class:`~custodes.errors.OutputClosedError` (the CLI exits 2) and stdout is
  pointed at the null device, so the interpreter's final flush stays quiet.

This module imports no solver: the CLI can render a report without loading Z3.
"""

from __future__ import annotations

import codecs
import contextlib
import io
import json
import os
import re
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from typing import Final

from rich import box
from rich.cells import cell_len
from rich.console import (
    Console,
    ConsoleOptions,
    ConsoleRenderable,
    RenderableType,
    RenderHook,
)
from rich.measure import Measurement
from rich.padding import Padding
from rich.segment import Segment
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from custodes.bench.schema import ModelBenchReport, SuiteReport, TaskResult
from custodes.errors import OutputClosedError
from custodes.ir.module_scope import ContractLibrary
from custodes.reporting.models import (
    SPEC_AUDIT_SEVERITIES,
    AnalysisMode,
    AuditReport,
    AuditTestsReport,
    CandidateSpec,
    ChangeReport,
    CheckOutcome,
    ClusteringReport,
    Disagreement,
    DisambiguationQuestion,
    DisambiguationReport,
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
    SourceLocation,
    SuiteMutant,
    TargetFunctionMutation,
    VacuityReport,
    VerificationReport,
    VerificationStatus,
    Witness,
    agree,
    score_texts,
    value_repr,
)

__all__ = [
    "ELLIPSIS",
    "MAX_LISTED_MUTANTS",
    "MAX_LISTED_UNMAPPED",
    "MAX_TEXT_CHARS",
    "MAX_VALUE_CHARS",
    "OUTPUT_CLOSED_MESSAGE",
    "SEVERITY_STYLES",
    "SURVIVORS_OF_A_VIOLATED_IMPLEMENTATION",
    "StdoutWatch",
    "escape_controls",
    "format_assignments",
    "format_value",
    "json_text",
    "plain_text",
    "print_error",
    "print_json",
    "print_traceback",
    "print_version",
    "print_warning",
    "render_audit",
    "render_audit_summary",
    "render_disambiguation",
    "render_equivalence",
    "render_model_bench",
    "render_suite",
    "render_test_audit",
    "render_test_audit_summary",
    "stderr_console",
    "stdout_console",
    "tolerate_unencodable",
    "unread_contracts_note",
]

MAX_VALUE_CHARS: Final = 80
"""Longest witness value shown in full; longer values are cut and end in :data:`ELLIPSIS`."""

MAX_TEXT_CHARS: Final = 2000
"""Longest free text (message, note, reason) shown in full."""

MAX_LISTED_MUTANTS: Final = 5
"""How many surviving (and how many unknown) mutants an audit lists per function."""

ELLIPSIS: Final = "…"
"""Marks a value or text that was cut."""

SEVERITY_STYLES: Final[Mapping[Severity, str]] = {
    Severity.CRITICAL: "bold red",
    Severity.HIGH: "red",
    Severity.WARNING: "yellow",
    Severity.INFO: "blue",
}
"""Console style of each severity label."""

_SEVERITY_ORDER: Final = SPEC_AUDIT_SEVERITIES
"""Severities a spec audit shows (``HIGH`` is only used by ``audit-tests``, ADR 0022 §3)."""
_TEST_AUDIT_SEVERITY_ORDER: Final = (
    Severity.CRITICAL,
    Severity.HIGH,
    Severity.WARNING,
    Severity.INFO,
)
_INDENT: Final = 4
_REPR_CAP: Final = 4096
"""Longest string whose ``repr`` is taken whole (longer strings are cut first)."""

_GOOD: Final = "green"
_BAD: Final = "bold red"
_UNDECIDED: Final = "yellow"
_MUTED: Final = "dim"
_HEADING: Final = "bold"
_WARNING_STYLE: Final = "bold yellow"

_VERIFICATION_STYLES: Final[Mapping[VerificationStatus, str]] = {
    VerificationStatus.VERIFIED_PROVEN: _GOOD,
    VerificationStatus.VERIFIED_BOUNDED: _GOOD,
    VerificationStatus.VIOLATED: _BAD,
    VerificationStatus.UNKNOWN: _UNDECIDED,
    VerificationStatus.NOT_APPLICABLE: _MUTED,
}

_EQUIVALENCE_STYLES: Final[Mapping[EquivalenceStatus, str]] = {
    EquivalenceStatus.EQUIVALENT: _GOOD,
    EquivalenceStatus.INEQUIVALENT: _BAD,
    EquivalenceStatus.UNKNOWN: _UNDECIDED,
}

_QUERY_MEANING: Final[Mapping[SolverStatus, str]] = {
    SolverStatus.SAT: "disagreement found",
    SolverStatus.UNSAT: "no disagreement",
    SolverStatus.UNKNOWN: "undecided (not a pass)",
}
"""What the status of an Engine 3 disagreement query means."""


# ---------------------------------------------------------------------------
# Value formatting
# ---------------------------------------------------------------------------


def format_value(value: object, *, limit: int = MAX_VALUE_CHARS) -> str:
    """A witness value as a Python literal, cut to ``limit`` characters.

    Strings are shown with ``repr`` and lists as Python lists; a result longer
    than ``limit`` keeps its first ``limit - 1`` characters followed by
    :data:`ELLIPSIS`.  Huge values are not converted in full, and an ``int`` too
    long for Python to print is shown as ``<int with N decimal digits>``
    (:func:`~custodes.reporting.models.value_repr`).

    >>> format_value("a b")
    "'a b'"
    >>> format_value([1, True, None, "x"])
    "[1, True, None, 'x']"
    >>> format_value(list(range(100)), limit=12)
    '[0, 1, 2, 3…'
    """
    limit = max(limit, 1)
    text = _bounded_repr(value, limit + 1)
    return text if len(text) <= limit else text[: limit - 1] + ELLIPSIS


def format_assignments(values: Mapping[str, object], *, limit: int = MAX_VALUE_CHARS) -> str:
    """``name=value`` pairs joined by ``", "`` (values as in :func:`format_value`).

    >>> format_assignments({"balance": 0, "name": "bob"})
    "balance=0, name='bob'"
    >>> format_assignments({})
    '(no arguments)'
    """
    if not values:
        return "(no arguments)"
    return ", ".join(f"{name}={format_value(value, limit=limit)}" for name, value in values.items())


def _bounded_repr(value: object, budget: int) -> str:
    """``repr(value)``, or a prefix of it longer than ``budget`` characters."""
    if isinstance(value, str):
        return repr(value if len(value) <= _REPR_CAP else value[:_REPR_CAP])
    if isinstance(value, list):
        return _bounded_join("[", (_bounded_repr(item, budget) for item in value), "]", budget)
    if isinstance(value, tuple):
        closing = ",)" if len(value) == 1 else ")"
        return _bounded_join("(", (_bounded_repr(item, budget) for item in value), closing, budget)
    if isinstance(value, dict):
        entries = (
            f"{_bounded_repr(key, budget)}: {_bounded_repr(item, budget)}"
            for key, item in value.items()
        )
        return _bounded_join("{", entries, "}", budget)
    return value_repr(value)  # an int Python refuses to print shows its size


def _bounded_join(opening: str, parts: Iterable[str], closing: str, budget: int) -> str:
    """``opening + ", ".join(parts) + closing``, stopping once it is longer than ``budget``."""
    text = opening
    for position, part in enumerate(parts):
        text += (", " if position else "") + part
        if len(text) > budget:
            return text
    return text + closing


def _cut(text: str, limit: int = MAX_TEXT_CHARS) -> str:
    """``text``, or its first ``limit - 1`` characters followed by :data:`ELLIPSIS`."""
    return text if len(text) <= limit else text[: limit - 1] + ELLIPSIS


def _where(location: SourceLocation | None) -> str | None:
    """``path:line``, ``path``, ``line N``, or ``None`` when nothing is known."""
    if location is None:
        return None
    if location.path is not None:
        return f"{location.path}:{location.line}" if location.line is not None else location.path
    return f"line {location.line}" if location.line is not None else None


def _plural(count: int, word: str, plural: str | None = None) -> str:
    """``"1 function"``, ``"2 functions"``."""
    return f"{count} {word if count == 1 else (plural or word + 's')}"


def _percent(rate: float) -> str:
    """``0.5`` -> ``"50.0%"``."""
    return f"{rate:.1%}"


# ---------------------------------------------------------------------------
# Shared building blocks
# ---------------------------------------------------------------------------


def _indented(renderable: RenderableType, level: int = 1) -> Padding:
    """``renderable`` indented by ``level`` steps (continuation lines too)."""
    return Padding(renderable, (0, 0, 0, _INDENT * level), expand=False)


def _labelled(label: str, value: str, style: str = "") -> Text:
    """``label: value`` with the label emphasised."""
    return Text.assemble((f"{label}: ", _HEADING), (value, style))


def _heading(text: str, style: str = _HEADING) -> Text:
    """A section heading."""
    return Text(text, style=style)


def _witness_line(witness: Witness, label: str = "witness") -> Text:
    """``label: a=1, b=2 -> result=3`` (inputs, then labelled outputs).

    An output whose program did not return shows as ``<raises>``/``<timeout>``
    (:meth:`~custodes.reporting.models.Witness.output_text`).
    """
    text = format_assignments(witness.inputs)
    if witness.outputs:
        outputs = ", ".join(
            f"{name}={witness.output_text(name, format_value)}" for name in witness.outputs
        )
        text += f" -> {outputs}"
    return _labelled(label, text)


def _witness_block(witness: Witness, label: str = "witness") -> list[RenderableType]:
    """The witness line, its note and a warning when concrete replay disagreed."""
    lines: list[RenderableType] = [_witness_line(witness, label)]
    if witness.note:
        lines.append(_labelled("note", _cut(witness.note), _MUTED))
    if witness.replayed and witness.replay_matches is False:
        lines.append(Text("concrete replay disagrees with the solver's model", style=_UNDECIDED))
    return lines


def _print_all(console: Console, renderables: Sequence[RenderableType], level: int = 0) -> None:
    """Print each renderable, indented by ``level`` steps."""
    for renderable in renderables:
        console.print(_indented(renderable, level) if level else renderable)


def _severity_label(severity: Severity) -> Text:
    """``CRITICAL`` / ``WARNING`` / ``INFO`` in the severity's colour."""
    return Text(severity.value.upper(), style=SEVERITY_STYLES[severity])


def _finding_lines(finding: Finding) -> list[RenderableType]:
    """One finding: a header line, then its message, clause, location and witness."""
    header = Text.assemble(
        _severity_label(finding.severity),
        "  ",
        (finding.kind.value, _HEADING),
        f"  in `{finding.function}`",
    )
    body: list[RenderableType] = [Text(_cut(finding.message))]
    if finding.clause is not None:
        body.append(_labelled("clause", f"`{_cut(finding.clause)}`"))
    where = _where(finding.location)
    if where is not None:
        body.append(_labelled("location", where))
    if finding.solver_status is SolverStatus.UNKNOWN:
        body.append(_labelled("solver", "UNKNOWN (not a pass)", _UNDECIDED))
    if finding.witness is not None:
        body.extend(_witness_block(finding.witness))
    return [header, *(_indented(line) for line in body)]


def _render_findings(
    findings: Sequence[Finding],
    console: Console,
    title: str,
    severities: Sequence[Severity] = _SEVERITY_ORDER,
) -> None:
    """``findings`` grouped by ``severities`` (most serious first), in report order within a group."""
    console.print()
    if not findings:
        console.print(_heading(f"{title}: none"))
        return
    counts = ", ".join(
        f"{sum(1 for f in findings if f.severity is severity)} {severity.value}"
        for severity in severities
    )
    console.print(_heading(f"{title} ({counts})"))
    for severity in severities:
        group = [f for f in findings if f.severity is severity]
        if not group:
            continue
        console.print(
            _indented(Text.assemble(_severity_label(severity), (f" ({len(group)})", _HEADING)))
        )
        for finding in group:
            _print_all(console, _finding_lines(finding), level=2)


def _render_verdict(
    console: Console, *, passed: bool, reasons: Sequence[str], pass_word: str, fail_word: str
) -> None:
    """The final verdict line, then one line per failure reason."""
    console.print()
    word, style = (pass_word, "bold green") if passed else (fail_word, _BAD)
    console.print(Text.assemble(("Verdict: ", _HEADING), (word, style)))
    if reasons:
        bullets = Table.grid(padding=(0, 1))
        bullets.add_column(no_wrap=True)
        bullets.add_column()
        for reason in reasons:
            bullets.add_row(Text("-"), Text(_cut(reason)))
        console.print(_indented(bullets))


def _render_sandbox(sandbox: SandboxReport | None, console: Console) -> None:
    """The sandbox mode and its warnings, if the code ran with less isolation than
    ``linux-rlimit`` gives (nothing otherwise, ADR 0024)."""
    if sandbox is None or not sandbox.warnings:
        return
    console.print()
    console.print(
        _heading(f"Sandbox: {sandbox.mode} (less isolation than linux-rlimit)", _WARNING_STYLE)
    )
    bullets = Table.grid(padding=(0, 1))
    bullets.add_column(no_wrap=True)
    bullets.add_column()
    for warning in sandbox.warnings:
        bullets.add_row(Text("-"), Text(warning))
    console.print(_indented(bullets))


def _pass_word(changes: ChangeReport | None) -> str:
    """``NO_TARGETS`` for an incremental run that found no changed file, else ``PASSED``."""
    return "NO_TARGETS" if changes is not None and changes.no_targets else "PASSED"


def _render_changes(changes: ChangeReport | None, console: Console) -> None:
    """The ``changes`` line of an incremental run (``--changed-only``, ``--base``)."""
    if changes is not None:
        console.print(_labelled("changes", changes.summary))


def unread_contracts_note(unread: Mapping[ContractLibrary, int]) -> str:
    """The note on contracts of libraries that were not read (ADR 0026), as one sentence.

    >>> unread_contracts_note({"deal": 1, "icontract": 3})
    'not audited: 1 function with deal contracts and 3 functions with icontract contracts, which are read only with `--libraries deal,icontract`'
    """
    parts = [
        f"{_plural(count, 'function')} with {library} contracts"
        for library, count in sorted(unread.items())
    ]
    listed = " and ".join(parts) if len(parts) <= 2 else ", ".join(parts)
    libraries = ",".join(sorted(unread))
    return f"not audited: {listed}, which are read only with `--libraries {libraries}`"


def _changes_note(changes: ChangeReport | None) -> str:
    """``; N changed files audited, M unchanged skipped (...)`` for a summary line."""
    return "" if changes is None else f"; {changes.summary}"


def _sandbox_note(sandbox: SandboxReport | None) -> str:
    """``; sandbox: MODE (N warnings)`` for a summary line, if the mode has warnings."""
    if sandbox is None or not sandbox.warnings:
        return ""
    return f"; sandbox: {sandbox.mode} ({_plural(len(sandbox.warnings), 'warning')})"


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------


def render_audit(report: AuditReport, console: Console) -> None:
    """Render a ``custodes audit`` report.

    Per function: a header (name, ``file:line``), its contract, the Engine 1
    check table (name, status, milliseconds, clause), the verification status
    (mode, samples, counterexample, failing clauses) and the mutation summary
    (MKS against the threshold, the mutant counts, the mode) with up to
    :data:`MAX_LISTED_MUTANTS` surviving mutants (diff and witness) and unknown
    mutants (reason).  Then every function finding grouped by severity, the
    file-level errors, and the verdict line (``PASSED`` / ``FAILED``; ``NO_TARGETS`` for an
    incremental run without a changed file) followed by every entry of
    :attr:`AuditReport.failure_reasons`.

    Args:
        report: The audit report.
        console: Where to write.
    """
    console.print(
        Text.assemble(
            (f"Custodes {report.version}", _HEADING),
            f": {_plural(len(report.functions), 'function')} audited in "
            f"{_plural(len(report.files), 'file')}",
        )
    )
    if report.files:
        console.print(_labelled("files", _cut(", ".join(report.files))))
    _render_changes(report.changes, console)
    if report.unread_contracts:
        note = unread_contracts_note(report.unread_contracts)
        console.print(Text(note[0].upper() + note[1:] + ".", style=_WARNING_STYLE))
    if report.changes is not None and report.changes.no_targets:
        console.print(Text("No changed file to audit.", style=_MUTED))
    elif not report.functions:
        console.print(Text("No function with a specification was found.", style=_MUTED))
    for function in report.functions:
        _render_function(function, console)
    _render_findings([f for fn in report.functions for f in fn.findings], console, "Findings")
    if report.errors:
        console.print()
        console.print(_heading(f"File-level errors ({len(report.errors)})", _BAD))
        for error in report.errors:
            _print_all(console, _finding_lines(error), level=1)
    _render_sandbox(report.sandbox, console)
    _render_verdict(
        console,
        passed=report.passed,
        reasons=report.failure_reasons,
        pass_word=_pass_word(report.changes),
        fail_word="FAILED",
    )


def _render_function(function: FunctionAudit, console: Console) -> None:
    """One function's section of an audit report."""
    console.print()
    title = Text(function.function, style=_HEADING)
    where = _where(function.location)
    if where is not None:
        title.append(f"  {where}")
    console.rule(title, align="left")
    contract = [
        *(("requires", clause) for clause in function.preconditions),
        *(("ensures", clause) for clause in function.postconditions),
    ]
    if contract:
        console.print(_heading("Contract"))
        for word, clause in contract:
            console.print(_indented(Text.assemble((f"{word:<9}", _MUTED), _cut(clause))))
    _render_vacuity(function.vacuity, console)
    _render_verification(function.verification, console)
    verification = function.verification
    _render_mutation(
        function.mutation,
        console,
        implementation_violated=verification is not None
        and verification.status is VerificationStatus.VIOLATED,
    )


def _render_vacuity(vacuity: VacuityReport | None, console: Console) -> None:
    """Engine 1's check table."""
    if vacuity is None:
        console.print(_labelled("Engine 1 checks", "not run", _MUTED))
        return
    if not vacuity.checks:
        console.print(_labelled("Engine 1 checks", "none recorded", _MUTED))
    else:
        console.print(_heading("Engine 1 checks"))
        console.print(_indented(_checks_table(vacuity.checks)))
    if vacuity.halted_early:
        console.print(
            _indented(
                Text(
                    "Engine 1 stopped after a hard-gate finding; the remaining checks did not run.",
                    style=_MUTED,
                )
            )
        )


def _checks_table(checks: Sequence[CheckOutcome]) -> Table:
    """Name, status, elapsed milliseconds and clause of each Engine 1 check."""
    table = Table(box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False)
    table.add_column("check", no_wrap=True)
    table.add_column("status", no_wrap=True)
    table.add_column("ms", justify="right", no_wrap=True)
    table.add_column("clause")
    for check in checks:
        style = _UNDECIDED if check.status is SolverStatus.UNKNOWN else ""
        table.add_row(
            Text(check.name),
            Text(check.status.value.upper(), style=style),
            Text(f"{check.elapsed_ms:.1f}"),
            Text(_cut(check.clause, MAX_VALUE_CHARS) if check.clause is not None else ""),
        )
    return table


def _render_verification(verification: VerificationReport | None, console: Console) -> None:
    """Engine 4's verdict on the implementation."""
    if verification is None:
        console.print(_labelled("Implementation", "not checked", _MUTED))
        return
    status = verification.status
    headline = Text.assemble(
        ("Implementation: ", _HEADING),
        (status.value.upper(), _VERIFICATION_STYLES[status]),
    )
    if verification.mode is not None:
        headline.append(f" ({verification.mode.value})")
    console.print(headline)
    details: list[RenderableType] = []
    if verification.fallback_reason:
        details.append(_labelled("dynamic because", _cut(verification.fallback_reason)))
    if verification.mode is AnalysisMode.DYNAMIC:
        details.append(
            _labelled(
                "samples",
                f"{verification.samples_tested} tested, {verification.samples_not_run} not run, "
                f"{verification.samples_inconclusive} inconclusive",
            )
        )
    if status is VerificationStatus.VERIFIED_PROVEN:
        if verification.cross_check_samples:
            details.append(
                _labelled(
                    "cross-checked",
                    f"running it on {_plural(verification.cross_check_samples, 'sampled valid input')} "
                    "agrees with the proof",
                )
            )
        elif any(f.kind is FindingKind.PROOF_UNCHECKED for f in verification.findings):
            details.append(
                _labelled(
                    "cross-checked",
                    "no, the implementation could not be run (see PROOF_UNCHECKED)",
                    _UNDECIDED,
                )
            )
    if verification.counterexample is not None:
        details.extend(_witness_block(verification.counterexample, "counterexample"))
    for clause in verification.failing_clauses:
        details.append(_labelled("failing clause", f"`{_cut(clause)}`", _BAD))
    _print_all(console, details, level=1)


SURVIVORS_OF_A_VIOLATED_IMPLEMENTATION: Final = (
    "The implementation violates its contract (see the counterexample above), so a survivor "
    "may be the correct behaviour: fix the implementation first and audit again, then "
    "strengthen the postconditions against the survivors that remain."
)
"""The advice under the surviving mutants when Engine 4 says ``VIOLATED``."""


def _render_mutation(
    mutation: MutationReport | None, console: Console, *, implementation_violated: bool = False
) -> None:
    """Engine 2's summary, then the listed surviving and unknown mutants.

    ``implementation_violated`` (Engine 4 says ``VIOLATED``) adds
    :data:`SURVIVORS_OF_A_VIOLATED_IMPLEMENTATION` under the surviving mutants.
    """
    if mutation is None:
        console.print(_labelled("Mutation analysis", "not run", _MUTED))
        return
    headline = Text.assemble((f"Mutation analysis ({mutation.mode.value}): ", _HEADING))
    distinct = mutation.killed + mutation.survived
    if mutation.mks is None and mutation.evaluated == 0 and mutation.total_candidates:
        headline.append(
            f"MKS undefined: none of the {_plural(mutation.total_candidates, 'candidate mutant')} "
            "was evaluated (the max_mutants limit)",
            style=_UNDECIDED,
        )
    elif mutation.mks is None:
        headline.append("MKS undefined (no behaviourally distinct mutant)", style=_MUTED)
    else:
        verdict, style = (
            ("meets", _GOOD) if mutation.mks >= mutation.threshold else ("is below", _BAD)
        )
        score, threshold = score_texts(mutation.mks, mutation.threshold)
        headline.append(f"MKS {score} ({mutation.killed}/{distinct}) ")
        headline.append(f"{verdict} the threshold {threshold}", style=style)
    console.print(headline)
    details: list[RenderableType] = [
        Text(
            f"{_plural(mutation.total_candidates, 'candidate')}, {mutation.evaluated} evaluated: "
            f"{mutation.killed} killed, {mutation.survived} survived, "
            f"{mutation.equivalent} equivalent, {mutation.undecided} undecided, "
            f"{mutation.unknown} unknown"
        )
    ]
    lowest = mutation.mks_lower_bound
    if mutation.unknown and lowest is not None:
        details.append(
            _labelled(
                "lower bound",
                f"{score_texts(lowest, mutation.threshold)[0]} if the "
                + (
                    "unknown mutant survives"
                    if mutation.unknown == 1
                    else f"{mutation.unknown} unknown mutants survive"
                ),
                _UNDECIDED if lowest < mutation.threshold else "",
            )
        )
    if mutation.fallback_reason:
        details.append(_labelled("dynamic because", _cut(mutation.fallback_reason)))
    if mutation.mode is AnalysisMode.DYNAMIC or mutation.samples:
        details.append(_labelled("samples", str(mutation.samples)))
    _print_all(console, details, level=1)
    _render_mutants(mutation.mutants, MutantStatus.SURVIVED, "Surviving mutants", console)
    if implementation_violated and mutation.survived:
        console.print(_indented(Text(SURVIVORS_OF_A_VIOLATED_IMPLEMENTATION, style=_UNDECIDED), 2))
    _render_mutants(mutation.mutants, MutantStatus.UNKNOWN, "Unknown mutants", console)


def _render_mutants(
    mutants: Sequence[MutantResult], status: MutantStatus, title: str, console: Console
) -> None:
    """Up to :data:`MAX_LISTED_MUTANTS` mutants of ``status``: description, diff, witness, reason."""
    selected = [m for m in mutants if m.status is status]
    if not selected:
        return
    shown = selected[:MAX_LISTED_MUTANTS]
    count = (
        f"{len(selected)}" if len(shown) == len(selected) else f"{len(shown)} of {len(selected)}"
    )
    console.print(_indented(_heading(f"{title} ({count})")))
    for mutant in shown:
        console.print(
            _indented(
                Text.assemble(
                    (mutant.mutant_id, _HEADING),
                    f" [{mutant.operator.value}, {mutant.mode.value}] ",
                    _cut(mutant.description),
                ),
                2,
            )
        )
        details: list[RenderableType] = []
        if mutant.diff:
            details.append(
                Syntax(
                    mutant.diff,
                    "diff",
                    theme="ansi_dark",
                    background_color="default",
                    word_wrap=True,
                )
            )
        if mutant.witness is not None:
            details.append(_witness_line(mutant.witness))
        if mutant.reason:
            details.append(_labelled("reason", _cut(mutant.reason), _MUTED))
        _print_all(console, details, level=3)
    if len(shown) < len(selected):
        console.print(
            _indented(
                Text(
                    f"... and {len(selected) - len(shown)} more (see the JSON report)",
                    style=_MUTED,
                ),
                2,
            )
        )


# ---------------------------------------------------------------------------
# audit-tests
# ---------------------------------------------------------------------------

MAX_LISTED_UNMAPPED: Final = 10
"""Most unmapped target functions named in the terminal report (all are in the JSON)."""


def render_test_audit(report: AuditTestsReport, console: Console) -> None:
    """Render a ``custodes audit-tests`` report.

    The header (tests and files read), the static findings grouped by severity, the
    suppressed findings (one line each), the file-level errors, the mutation-testing part
    (per target function: the kill score against the minimum, the counts, and up to
    :data:`MAX_LISTED_MUTANTS` surviving and unknown mutants with their diffs; then the
    unmapped and unmutated functions), and the verdict with every failure reason.

    Args:
        report: The report.
        console: Where to write.
    """
    console.print(
        Text.assemble(
            (f"Custodes {report.version} audit-tests", _HEADING),
            f": {_plural(len(report.tests), 'test')} in {_plural(len(report.files), 'file')}",
        )
    )
    _render_changes(report.changes, console)
    if report.changes is not None and report.changes.no_targets:
        console.print(Text("No changed file to audit.", style=_MUTED))
    elif not report.tests and report.changes is None:
        console.print(Text("No test was found.", style=_MUTED))
    _render_findings(
        [*report.findings, *(f for fn in report.mutation.functions for f in fn.findings)],
        console,
        "Findings",
        _TEST_AUDIT_SEVERITY_ORDER,
    )
    if report.suppressed:
        console.print()
        console.print(_heading(f"Suppressed by `# custodes: ignore` ({len(report.suppressed)})"))
        for finding in report.suppressed:
            console.print(
                _indented(Text(f"{finding.kind.value} in `{finding.function}`", style=_MUTED))
            )
    if report.errors:
        console.print()
        console.print(_heading(f"File-level errors ({len(report.errors)})", _BAD))
        for error in report.errors:
            _print_all(console, _finding_lines(error), level=1)
    _render_test_mutation(report, console)
    _render_sandbox(report.sandbox, console)
    _render_verdict(
        console,
        passed=report.passed,
        reasons=report.failure_reasons,
        pass_word=_pass_word(report.changes),
        fail_word="FAILED",
    )


def _render_test_mutation(report: AuditTestsReport, console: Console) -> None:
    mutation = report.mutation
    console.print()
    if mutation.skipped_reason is not None:
        console.print(_labelled("Mutation testing", f"not run: {mutation.skipped_reason}", _MUTED))
        return
    console.print(
        _heading(
            f"Mutation testing of `{mutation.target}` "
            f"({_plural(len(mutation.functions), 'function')})"
        )
    )
    if mutation.python:
        console.print(_indented(_labelled("python", mutation.python, _MUTED)))
    for function in mutation.functions:
        _render_target_function(function, report.min_mks, console)
    if mutation.not_mutated:
        console.print(_indented(_heading(f"Not mutated ({len(mutation.not_mutated)})")))
        for line in mutation.not_mutated:
            console.print(_indented(Text(_cut(line), style=_MUTED), 2))
    if mutation.unmapped:
        shown = mutation.unmapped[:MAX_LISTED_UNMAPPED]
        more = len(mutation.unmapped) - len(shown)
        text = ", ".join(shown) + (f", ... and {more} more" if more else "")
        console.print(
            _indented(
                _labelled(f"No test file imports ({len(mutation.unmapped)})", _cut(text), _MUTED)
            )
        )
    for note in mutation.notes:
        console.print(_indented(_labelled("note", _cut(note), _MUTED)))


def _render_target_function(
    function: TargetFunctionMutation, min_mks: float, console: Console
) -> None:
    title = Text.assemble((function.function, _HEADING), f"  {function.path}:{function.line}")
    console.print(_indented(title))
    lines: list[RenderableType] = [_labelled("tests", _cut(", ".join(function.test_files)))]
    if not function.tested:
        lines.append(_labelled("not tested", _cut(function.not_tested_reason or ""), _BAD))
        _print_all(console, lines, level=2)
        return
    counts = (
        f"{function.killed} killed, {function.survived} survived, {function.unknown} unknown "
        f"of {_plural(function.evaluated, 'mutant')}"
    )
    if function.mks is None:
        lines.append(_labelled("score", f"undetermined ({counts})", _UNDECIDED))
    else:
        score, minimum = score_texts(function.mks, min_mks)
        verdict, style = ("meets", _GOOD) if function.mks >= min_mks else ("is below", _BAD)
        lines.append(
            Text.assemble(
                ("score: ", _HEADING),
                f"{score} ({counts}) ",
                (f"{verdict} the minimum {minimum}", style),
            )
        )
    lowest = function.mks_lower_bound
    if function.unknown and lowest is not None:
        lines.append(
            _labelled(
                "lower bound",
                f"{score_texts(lowest, min_mks)[0]} if the unknown "
                + agree(function.unknown, "mutant survives", "mutants survive"),
                _UNDECIDED if lowest < min_mks else "",
            )
        )
    _print_all(console, lines, level=2)
    _render_suite_mutants(function.mutants, MutantStatus.SURVIVED, "Surviving mutants", console)
    _render_suite_mutants(function.mutants, MutantStatus.UNKNOWN, "Unknown mutants", console)


def _render_suite_mutants(
    mutants: Sequence[SuiteMutant], status: MutantStatus, title: str, console: Console
) -> None:
    selected = [m for m in mutants if m.status is status]
    if not selected:
        return
    shown = selected[:MAX_LISTED_MUTANTS]
    count = (
        f"{len(selected)}" if len(shown) == len(selected) else f"{len(shown)} of {len(selected)}"
    )
    console.print(_indented(_heading(f"{title} ({count})"), 2))
    for mutant in shown:
        console.print(
            _indented(
                Text.assemble(
                    (mutant.mutant_id, _HEADING),
                    f" [{mutant.operator.value}] ",
                    _cut(mutant.description),
                ),
                3,
            )
        )
        details: list[RenderableType] = []
        if mutant.diff:
            details.append(
                Syntax(
                    mutant.diff,
                    "diff",
                    theme="ansi_dark",
                    background_color="default",
                    word_wrap=True,
                )
            )
        if mutant.reason:
            details.append(_labelled("reason", _cut(mutant.reason), _MUTED))
        _print_all(console, details, level=4)
    if len(shown) < len(selected):
        console.print(
            _indented(
                Text(
                    f"... and {len(selected) - len(shown)} more (see the JSON report)", style=_MUTED
                ),
                3,
            )
        )


def render_test_audit_summary(
    report: AuditTestsReport,
    console: Console,
    *,
    document: str,
    destination: str,
    nothing_loaded: bool,
) -> None:
    """One line: version, verdict, counts and where the ``document`` report was written.

    Args:
        report: The ``audit-tests`` report.
        console: Where to print the line (not wrapped).
        document: The kind of report written (``"text"``, ``"JSON"``, ``"SARIF"``).
        destination: Where it was written.
        nothing_loaded: Whether no test file could be read.
    """
    severities = dict.fromkeys(_TEST_AUDIT_SEVERITY_ORDER, 0)
    for finding in report.all_findings:
        severities[finding.severity] += 1
    verdict = _pass_word(report.changes) if report.passed else "FAILED"
    if nothing_loaded:
        verdict = "FAILED (nothing could be loaded)"
    counts = ", ".join(f"{count} {severity.value}" for severity, count in severities.items())
    console.print(
        Text(
            f"Custodes {report.version} audit-tests: {verdict}; "
            f"{_plural(len(report.tests), 'test')} in {_plural(len(report.files), 'file')}; "
            f"findings: {counts}{_sandbox_note(report.sandbox)}"
            f"{_changes_note(report.changes)}; {document} report written to {destination}"
        ),
        soft_wrap=True,
    )


# ---------------------------------------------------------------------------
# Equivalence
# ---------------------------------------------------------------------------


def render_equivalence(report: EquivalenceReport, console: Console) -> None:
    """Render a ``custodes diff`` report.

    The verdict, each disagreement query's status, the disagreement witnesses
    with each spec's verdict (ACCEPTS/REJECTS for an input, ALLOWS/FORBIDS for
    an output) and the findings grouped by severity.

    Args:
        report: Engine 3's report for one pair of specs.
        console: Where to write.
    """
    console.rule(
        Text.assemble(
            ("Spec diff: ", _HEADING),
            f"spec A `{report.spec_a}` vs spec B `{report.spec_b}`",
        ),
        align="left",
    )
    status = report.status
    verdict = Text.assemble(
        ("Verdict: ", _HEADING), (status.value.upper(), _EQUIVALENCE_STYLES[status])
    )
    if status is EquivalenceStatus.UNKNOWN:
        verdict.append(
            " (the solver could not decide equivalence; this is not a pass)", style=_UNDECIDED
        )
    console.print(verdict)
    console.print(_heading("Queries"))
    console.print(_indented(_queries_table(report)))
    for title, disagreement in (
        ("Precondition disagreement", report.precondition_disagreement),
        ("Postcondition disagreement", report.postcondition_disagreement),
    ):
        if disagreement is not None:
            console.print(_heading(title))
            _print_all(console, _disagreement_lines(disagreement, report), level=1)
    _render_findings(report.findings, console, "Findings")


def _queries_table(report: EquivalenceReport) -> Table:
    """Status and meaning of the precondition and postcondition disagreement queries."""
    table = Table(box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False)
    table.add_column("query", no_wrap=True)
    table.add_column("status", no_wrap=True)
    table.add_column("meaning")
    for name, status in (
        ("precondition", report.precondition_status),
        ("postcondition", report.postcondition_status),
    ):
        style = _UNDECIDED if status is SolverStatus.UNKNOWN else ""
        table.add_row(
            Text(name),
            Text(status.value.upper(), style=style),
            Text(_QUERY_MEANING[status], style=style),
        )
    return table


def _disagreement_lines(
    disagreement: Disagreement, report: EquivalenceReport
) -> list[RenderableType]:
    """The input (and candidate output) and how each spec judges it."""
    lines: list[RenderableType] = [_labelled("input", format_assignments(disagreement.inputs))]
    if disagreement.kind == "postcondition":
        lines.append(_labelled("output", f"result={format_value(disagreement.candidate_output)}"))
    for label, name, verdict in (
        ("spec A", report.spec_a, disagreement.spec_a_verdict),
        ("spec B", report.spec_b, disagreement.spec_b_verdict),
    ):
        lines.append(Text.assemble((f"{label} (`{name}`): ", _HEADING), (verdict.value, _HEADING)))
    return lines


# ---------------------------------------------------------------------------
# Disambiguation
# ---------------------------------------------------------------------------


def render_disambiguation(report: DisambiguationReport, console: Console) -> None:
    """Render a ``custodes disambiguate`` report.

    The requirement, signature and model; every candidate (valid, or invalid
    with the reason) with its clauses; the clusters with their members and the
    agreement rate; undecided pairs; and the prompt of each disambiguation
    question with the verdicts of the two clusters it separates.

    Args:
        report: The disambiguation report (clusters hold candidate indices).
        console: Where to write.
    """
    console.rule(Text("Disambiguation", style=_HEADING), align="left")
    console.print(_labelled("requirement", _cut(report.requirement)))
    console.print(_labelled("signature", _cut(report.signature)))
    console.print(_labelled("model", report.model))
    candidates = report.candidates
    valid = [c for c in candidates if c.valid]
    console.print()
    console.print(
        _heading(
            f"Candidates ({len(candidates)} generated: {len(valid)} valid, "
            f"{len(candidates) - len(valid)} invalid)"
        )
    )
    for candidate in candidates:
        _print_all(console, _candidate_lines(candidate), level=1)
    console.print()
    clustering = report.clustering
    if clustering is None:
        why = "no valid candidate" if not valid else "clustering did not run"
        console.print(_labelled("Clusters", f"none ({why})", _MUTED))
        return
    _render_clustering(clustering, console)


def _candidate_lines(candidate: CandidateSpec) -> list[RenderableType]:
    """``#i valid`` / ``#i invalid: reason``, then the candidate's clauses."""
    header = Text(f"#{candidate.index} ", style=_HEADING)
    if candidate.valid:
        header.append("valid", style=_GOOD)
    else:
        header.append("invalid", style=_BAD)
        if candidate.rejection_reason:
            header.append(f": {_cut(candidate.rejection_reason)}")
    clauses: list[RenderableType] = [
        *(Text.assemble(("requires ", _MUTED), _cut(c)) for c in candidate.requires),
        *(Text.assemble(("ensures  ", _MUTED), _cut(c)) for c in candidate.ensures),
    ]
    return [header, *(_indented(line) for line in clauses)]


def _render_clustering(clustering: ClusteringReport, console: Console) -> None:
    """Clusters with members, the agreement rate, undecided pairs and the questions."""
    clustered = sum(len(cluster) for cluster in clustering.clusters)
    largest = max((len(cluster) for cluster in clustering.clusters), default=0)
    console.print(
        Text.assemble(
            (f"Clusters ({len(clustering.clusters)})", _HEADING),
            f"  agreement rate {_percent(clustering.agreement_rate)} "
            f"(largest cluster: {largest} of {clustered} valid candidates)",
        )
    )
    for number, cluster in enumerate(clustering.clusters):
        members = "candidates " + ", ".join(f"#{m}" for m in cluster)
        console.print(_indented(Text.assemble((f"cluster {number}: ", _HEADING), members)))
    if clustering.unknown_pairs:
        pairs = ", ".join(f"#{a} vs #{b}" for a, b in clustering.unknown_pairs)
        console.print(
            _indented(
                _labelled("undecided pairs (counted as different)", pairs, _UNDECIDED),
            )
        )
    console.print()
    if not clustering.questions:
        console.print(_labelled("Questions", "none", _MUTED))
        return
    console.print(_heading(f"Questions ({len(clustering.questions)})"))
    for number, question in enumerate(clustering.questions, start=1):
        _print_all(console, _question_lines(number, question), level=1)


def _question_lines(number: int, question: DisambiguationQuestion) -> list[RenderableType]:
    """The question's prompt, then how each of its two clusters answers it."""
    return [
        Text.assemble((f"{number}. ", _HEADING), _cut(question.prompt)),
        _indented(
            Text(
                f"cluster {question.cluster_a} {question.spec_a_verdict.value}, "
                f"cluster {question.cluster_b} {question.spec_b_verdict.value}",
                style=_MUTED,
            )
        ),
    ]


# ---------------------------------------------------------------------------
# Benchmark
# ---------------------------------------------------------------------------


def render_suite(report: SuiteReport, console: Console) -> None:
    """Render a ``custodes bench`` report.

    Per task a line (task id, domain, gold reward) and, indented under it, one
    line per trap (``caught`` or ``MISSED``, kind, reward, trap id), task errors, the mean gold reward per domain, the
    gold pass rate, the trap catch rate, one line per test-suite task (``caught`` or
    ``MISSED``, task id, the planted and the found failure modes), the wall time, and
    the verdict (``PASS`` / ``FAIL``) followed by every entry of
    :attr:`SuiteReport.failure_reasons`.

    Args:
        report: The benchmark run's report.
        console: Where to write.
    """
    traps = "traps evaluated" if report.evaluate_traps else "traps not evaluated"
    suites = f", {_plural(len(report.test_suites), 'test suite')}" if report.test_suites else ""
    console.rule(
        Text.assemble(
            ("Benchmark suite ", _HEADING),
            (f"`{report.suite}`", _HEADING),
            f": {_plural(len(report.tasks), 'task')}, {traps}{suites}",
        ),
        align="left",
    )
    if report.tasks:
        for line in _tasks_lines(report.tasks):
            console.print(line, overflow="fold")
    elif not report.test_suites:
        console.print(Text("No task was run.", style=_MUTED))
    _render_task_problems(report.tasks, console)
    console.print()
    if report.domain_mean_reward:
        console.print(_heading("Mean gold reward per domain"))
        console.print(_indented(_domain_table(report.domain_mean_reward)))
    passed = sum(1 for task in report.tasks if task.gold_passed)
    console.print(
        _labelled(
            "Gold pass rate",
            f"{_percent(report.gold_pass_rate)} ({passed}/{len(report.tasks)} gold specs "
            "scored 1.0)",
        )
    )
    if report.trap_catch_rate is None:
        console.print(_labelled("Trap catch rate", "not evaluated", _MUTED))
    else:
        console.print(
            _labelled(
                "Trap catch rate",
                f"{_percent(report.trap_catch_rate)} "
                f"({report.traps_caught}/{report.traps_total} traps caught)",
            )
        )
    if report.test_suites:
        _render_test_suites(report, console)
    console.print(_labelled("Wall time", f"{report.wall_time_s:.1f} s"))
    _render_verdict(
        console,
        passed=report.passed,
        reasons=report.failure_reasons,
        pass_word="PASS",
        fail_word="FAIL",
    )


def _render_test_suites(report: SuiteReport, console: Console) -> None:
    """One line per test-suite task (``caught``/``MISSED``, id, planted -> found), and the rate."""
    console.print()
    console.print(_heading("Test suites (audit-tests)"))
    for suite in report.test_suites:
        mark, style = ("caught", _GOOD) if suite.caught else ("MISSED", _BAD)
        line = Text(mark, style=style)
        line.append(f" {suite.task_id}: ")
        if suite.error is not None:
            line.append(_cut(suite.error), style=_BAD)
        else:
            planted = ", ".join(suite.planted) or "nothing (a good suite)"
            found = ", ".join(suite.found) or "nothing"
            line.append(f"planted {planted}; found {found}")
        console.print(_indented(line), overflow="fold")
    console.print(
        _labelled(
            "Test suites judged as planted",
            f"{report.test_suites_caught}/{len(report.test_suites)}",
        )
    )


def _render_task_problems(tasks: Sequence[TaskResult], console: Console) -> None:
    """Tasks that could not be evaluated, and gold specs that scored below 1.0 (with the gate failure)."""
    errors = [task for task in tasks if task.error is not None]
    if errors:
        console.print(_heading(f"Task errors ({len(errors)})", _BAD))
        for task in errors:
            console.print(
                _indented(Text.assemble((f"{task.task_id}: ", _HEADING), _cut(task.error or "")))
            )
    below = [task for task in tasks if task.gold is not None and not task.gold_passed]
    if below:
        console.print(_heading(f"Gold specs below 1.0 ({len(below)})", _BAD))
        for task in below:
            assert task.gold is not None
            line = Text.assemble((f"{task.task_id}: ", _HEADING), f"{task.gold.total_reward:.4f}")
            if task.gold.gate_failure is not None:
                line.append(f" (gate failure: {_cut(task.gold.gate_failure)})")
            console.print(_indented(line))


TRAP_INDENT: Final = 4
"""Columns a trap line of ``custodes bench`` is indented by, under its task."""


def _tasks_lines(tasks: Sequence[TaskResult]) -> list[Text]:
    """A header, then per task a line (id, domain, gold reward) and one line per trap.

    The traps used to be a fourth column of a table: at 80 columns (the width
    of a non-terminal stdout) the task ids left the column 10 characters, and
    every trap was wrapped over four lines ("caught / vacuous / 0.0000 /
    approved…").  Under its task, indented by :data:`TRAP_INDENT`, a trap line
    (``caught``/``MISSED``, kind, reward, trap id) fits 80 columns for every
    task of the bundled suite.  A task without traps has ``-`` as its trap line.
    """
    task_width = max(cell_len("task"), *(cell_len(task.task_id) for task in tasks))
    domain_width = max(cell_len("domain"), *(cell_len(task.domain.value) for task in tasks))
    kind_width = max((len(trap.kind.value) for task in tasks for trap in task.traps), default=0)
    gold_width = 6

    def row(task: Text, domain: Text, gold: Text) -> Text:
        line = Text()
        line.append_text(task)
        line.append(" " * (task_width - task.cell_len + 2))
        line.append_text(domain)
        line.append(" " * (domain_width - domain.cell_len + 2))
        line.append(" " * max(gold_width - gold.cell_len, 0))
        line.append_text(gold)
        return line

    header = row(Text("task"), Text("domain"), Text("gold"))
    header.stylize(_HEADING)
    legend = Text("one line per trap: caught or missed, kind, reward, trap id", style=_MUTED)
    legend.pad_left(TRAP_INDENT)
    lines = [header, legend, Text("─" * header.cell_len, style=_MUTED)]
    for task in tasks:
        lines.append(row(Text(task.task_id), Text(task.domain.value), _gold_cell(task)))
        for trap in _trap_lines(task, kind_width):
            trap.pad_left(TRAP_INDENT)
            lines.append(trap)
    return lines


def _gold_cell(task: TaskResult) -> Text:
    """The gold reward (green at 1.0, red otherwise), or ``error`` / ``n/a``."""
    if task.error is not None:
        return Text("error", style=_BAD)
    if task.gold is None:
        return Text("n/a", style=_MUTED)
    return Text(f"{task.gold.total_reward:.4f}", style=_GOOD if task.gold_passed else _BAD)


def _trap_lines(task: TaskResult, kind_width: int) -> list[Text]:
    """One line per trap: ``caught``/``MISSED``, kind (padded to ``kind_width``), reward, trap id."""
    if not task.traps:
        return [Text("-", style=_MUTED)]
    lines = []
    for trap in task.traps:
        mark, style = ("caught", _GOOD) if trap.caught else ("MISSED", _BAD)
        line = Text(mark, style=style)
        line.append(f" {trap.kind.value:<{kind_width}} {trap.reward.total_reward:.4f} ")
        line.append(trap.trap_id)
        lines.append(line)
    return lines


def _domain_table(means: Mapping[str, float]) -> Table:
    """Mean gold reward per domain, in report order."""
    table = Table(box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False)
    table.add_column("domain", no_wrap=True)
    table.add_column("mean gold reward", justify="right", no_wrap=True)
    for domain, mean in means.items():
        table.add_row(Text(domain), Text(f"{mean:.4f}"))
    return table


# ---------------------------------------------------------------------------
# Benchmark of LLM-generated candidates
# ---------------------------------------------------------------------------


def render_model_bench(report: ModelBenchReport, console: Console) -> None:
    """Render a ``custodes bench --model`` report.

    A per-task table (task id, domain, mean reward, and each candidate's reward
    with its gate failure, or the task's error), the mean reward per domain, the
    overall mean candidate reward and the wall time.

    Args:
        report: The scored candidates (:func:`custodes.bench.runner.score_model`).
        console: Where to write.
    """
    console.rule(
        Text.assemble(
            ("Benchmark suite ", _HEADING),
            (f"`{report.suite}`", _HEADING),
            f" with model `{report.model}`: {_plural(len(report.tasks), 'task')}, "
            f"{_plural(report.samples, 'candidate')} each",
        ),
        align="left",
    )
    table = Table(box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False)
    table.add_column("task", no_wrap=True)
    table.add_column("domain", no_wrap=True)
    table.add_column("mean", justify="right", no_wrap=True)
    table.add_column("candidates")
    for task in report.tasks:
        if task.error is not None:
            cell = Text(f"error: {_cut(task.error)}", style=_BAD)
        else:
            cell = Text()
            for position, candidate in enumerate(task.candidates):
                if position:
                    cell.append("\n")
                reward = candidate.reward
                cell.append(f"#{candidate.index} {reward.total_reward:.4f}")
                if reward.gate_failure is not None:
                    cell.append(f" (gate failure: {_cut(reward.gate_failure)})", style=_MUTED)
        table.add_row(
            Text(task.task_id), Text(task.domain.value), Text(f"{task.mean_reward:.4f}"), cell
        )
    console.print(table)
    if report.domain_mean_reward:
        console.print(_heading("Mean candidate reward per domain"))
        domains = Table(box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False)
        domains.add_column("domain", no_wrap=True)
        domains.add_column("mean reward", justify="right", no_wrap=True)
        for domain, mean in report.domain_mean_reward.items():
            domains.add_row(Text(domain), Text(f"{mean:.4f}"))
        console.print(_indented(domains))
    console.print(_labelled("Mean candidate reward", f"{report.mean_reward:.4f}"))
    console.print(_labelled("Wall time", f"{report.wall_time_s:.1f} s"))


# ---------------------------------------------------------------------------
# The CLI's streams
# ---------------------------------------------------------------------------


_SURROGATES_OR_ESCAPES: Final = "custodes-surrogateescape-backslashreplace"
"""Error handler: ``surrogateescape`` for escaped bytes, ``backslashreplace`` for the rest."""


def _surrogates_or_escapes(error: UnicodeError) -> tuple[str | bytes, int]:
    """Encode lone surrogates U+DC80..U+DCFF as their byte, other characters as escapes."""
    if not isinstance(error, UnicodeEncodeError):
        raise error
    out = bytearray()
    for char in error.object[error.start : error.end]:
        code = ord(char)
        if 0xDC80 <= code <= 0xDCFF:
            out.append(code - 0xDC00)
        else:
            out.extend(char.encode("ascii", "backslashreplace"))
    return bytes(out), error.end


codecs.register_error(_SURROGATES_OR_ESCAPES, _surrogates_or_escapes)


def tolerate_unencodable(stream: object) -> None:
    """Make a text ``stream`` escape what its encoding cannot represent.

    Text that reaches the terminal can hold characters the stream's encoding
    lacks (``…`` or a CJK path on an ASCII/Latin-1 locale) or lone surrogates (a
    file name that is not UTF-8 decodes to ``\\udcff``).  A strict stream would
    raise ``UnicodeEncodeError`` in the middle of the report; with
    ``backslashreplace`` such characters are written as ``\\x..``/``\\u..``
    escapes.  A ``surrogateescape`` stream (stdout in a C/POSIX locale with
    UTF-8 mode off) raises the same way on every other character; it keeps
    writing escaped bytes as bytes and escapes the rest.  A stream with any
    other handler is left alone.
    """
    errors = getattr(stream, "errors", None)
    if errors == "strict":
        handler = "backslashreplace"
    elif errors == "surrogateescape":
        handler = _SURROGATES_OR_ESCAPES
    else:
        return
    reconfigure = getattr(stream, "reconfigure", None)
    if callable(reconfigure):
        with contextlib.suppress(ValueError, OSError):
            reconfigure(errors=handler)


OUTPUT_CLOSED_MESSAGE: Final = (
    "the output could not be written: stdout was closed by its reader (broken pipe)"
)
"""The ``error:`` line of a command whose stdout pipe was closed by its reader."""


def _stdout_descriptor() -> tuple[int, int] | None:
    """The device and inode open as file descriptor 1 (``None`` if it is closed)."""
    try:
        status = os.fstat(1)
    except OSError:
        return None
    return status.st_dev, status.st_ino


class StdoutWatch:
    """Notices a broken stdout pipe handled by a writer outside this module.

    Output that does not go through this module, such as ``--help``, can meet
    a closed pipe too.  Click's handler for it (in Typer's ``main``) replaces
    ``sys.stdout`` with a wrapper that ignores the error, and Rich's handler
    points file descriptor 1 at the null device; both then exit with status 1,
    the CLI's code for a failed gate.  A watch remembers ``sys.stdout`` and the
    file open as descriptor 1 when it is created; :meth:`output_was_lost` tells
    whether either has been replaced since, which only these handlers do.
    """

    def __init__(self) -> None:
        """Remember the current ``sys.stdout`` and the file open as descriptor 1."""
        self._stream = sys.stdout
        self._descriptor = _stdout_descriptor()

    def output_was_lost(self) -> bool:
        """Whether ``sys.stdout`` or descriptor 1 is no longer what it was.

        A descriptor 1 that was closed at the start does not count: the first
        file the command opened may have taken its number.
        """
        if self._stream is not None and sys.stdout is not self._stream:
            return True
        return self._descriptor is not None and _stdout_descriptor() != self._descriptor


_TERMINAL_CONTROLS: Final = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]"
)
"""Characters a terminal acts on instead of showing: C0 controls except tab and newline,
DEL, C1 controls (``U+009B`` is a CSI of its own) and the bidirectional formatting
characters (embeddings, overrides, isolates and marks), which reorder the text shown."""


def _escape_one(match: re.Match[str]) -> str:
    code = ord(match.group())
    return f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}"


def escape_controls(text: str) -> str:
    """``text`` with every terminal control character written as an escape, as ``repr`` does.

    Tab and newline stay (they only lay text out).

    >>> escape_controls("a\\x1b[2Jb\\u202ec\\n")
    'a\\\\x1b[2Jb\\\\u202ec\\n'
    """
    return _TERMINAL_CONTROLS.sub(_escape_one, text)


class _ControlsEscaped:
    """A renderable that renders ``inner`` with the control characters of its text escaped.

    Only text segments change: control segments (which Rich itself emits) and
    styles (which become colour codes when the line is written) pass through.
    """

    def __init__(self, inner: ConsoleRenderable) -> None:
        self._inner = inner

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> Iterator[Segment]:
        for segment in console.render(self._inner, options):
            text, style, control = segment
            if control or not _TERMINAL_CONTROLS.search(text):
                yield segment
            else:
                yield Segment(escape_controls(text), style)

    def __rich_measure__(self, console: Console, options: ConsoleOptions) -> Measurement:
        return Measurement.get(console, options, self._inner)


class _EscapeControls(RenderHook):
    """Wraps everything a console prints in :class:`_ControlsEscaped`."""

    def process_renderables(self, renderables: list[ConsoleRenderable]) -> list[ConsoleRenderable]:
        """The same renderables, each with its control characters escaped."""
        return [_ControlsEscaped(renderable) for renderable in renderables]


def _escaping_controls(console: Console) -> Console:
    """``console``, with :class:`_EscapeControls` installed."""
    console.push_render_hook(_EscapeControls())
    return console


class _StdoutConsole(Console):
    """A console on stdout whose broken pipe is an :class:`OutputClosedError`.

    Rich's own handler exits with status 1, which the CLI reserves for a
    failed gate.
    """

    def on_broken_pipe(self) -> None:
        """Stop writing and raise :class:`OutputClosedError` (see :func:`_stdout_closed`)."""
        self.quiet = True
        raise _stdout_closed()


def _stdout_closed() -> OutputClosedError:
    """The error for a closed stdout pipe, after pointing stdout at the null device.

    Python flushes ``sys.stdout`` again when it exits; on the null device that
    flush succeeds instead of printing a second ``BrokenPipeError``.
    """
    _point_at_devnull(sys.stdout)
    return OutputClosedError(OUTPUT_CLOSED_MESSAGE)


def stdout_console() -> Console:
    """A console on the current ``sys.stdout`` (create one per command, so test runners see it).

    Without a stdout (``>&-``) the console writes nothing; a broken pipe raises
    :class:`~custodes.errors.OutputClosedError`.
    """
    tolerate_unencodable(sys.stdout)
    return _escaping_controls(_StdoutConsole(highlight=False))


class _StderrConsole(Console):
    """A console on stderr that drops what it cannot write when stderr's reader is gone.

    Rich's own handler raises ``SystemExit(1)`` (the CLI's code for a failed
    gate) and leaves the descriptor on the closed pipe, so Python's final flush
    of ``sys.stderr`` failed too and the process exited 120.  With
    ``custodes audit ... 2>&1 | head -1`` both streams go to the pipe that
    ``head`` closed: the ``error:`` line about the closed stdout cannot be
    shown anywhere, and the command must still exit with its own code.
    """

    def on_broken_pipe(self) -> None:
        """Stop writing and point stderr at the null device; the message is lost."""
        self.quiet = True
        _point_at_devnull(sys.stderr)


def _point_at_devnull(stream: object) -> None:
    """Make the descriptor of ``stream`` refer to the null device (if it has one).

    Python flushes ``sys.stdout`` and ``sys.stderr`` again when it exits; on
    the null device that flush succeeds instead of failing the exit.
    """
    with contextlib.suppress(OSError, ValueError, AttributeError):
        fileno = stream.fileno()  # type: ignore[attr-defined]
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, fileno)
        finally:
            os.close(devnull)


def stderr_console() -> Console:
    """A console on the current ``sys.stderr``.

    If the reader of stderr closed the pipe, what the console prints is lost
    (stderr then points at the null device) instead of ending the process.
    """
    tolerate_unencodable(sys.stderr)
    return _escaping_controls(_StderrConsole(stderr=True, highlight=False))


def json_text(data: object, *, encoding: str = "utf-8") -> str:
    """``data`` (JSON-safe) as indented JSON text.

    ``\\u`` escapes are used where ``encoding`` cannot hold the text (a lone
    surrogate, or a non-ASCII character on an ASCII stream) and for the terminal
    control characters that :func:`escape_controls` escapes (:mod:`json` escapes
    C0 controls itself; DEL, C1 controls and bidirectional formatting characters
    can only occur inside strings, so escaping them keeps the same data).
    """
    text = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False)
    try:
        text.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        text = json.dumps(data, indent=2, ensure_ascii=True, allow_nan=False)
    return _TERMINAL_CONTROLS.sub(lambda match: f"\\u{ord(match.group()):04x}", text)


def _write_stdout(text: str) -> None:
    """Write ``text`` and a newline on the current ``sys.stdout``, then flush it.

    Without a stdout (``>&-``, ``sys.stdout is None``) nothing is written, as
    with ``print`` and the terminal report.

    Raises:
        OutputClosedError: if the reader of stdout closed the pipe.
    """
    stream = sys.stdout
    if stream is None:
        return
    tolerate_unencodable(stream)
    try:
        stream.write(text + "\n")
        stream.flush()
    except BrokenPipeError:
        raise _stdout_closed() from None


def print_json(data: object) -> None:
    """Write ``data`` as JSON on stdout (ASCII escapes if stdout cannot encode it as text)."""
    tolerate_unencodable(sys.stdout)
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    _write_stdout(json_text(data, encoding=encoding))


def print_version(version: str) -> None:
    """Write the ``--version`` line, ``custodes <version>``, on stdout."""
    _write_stdout(f"custodes {version}")


def print_error(message: str) -> None:
    """Print ``error: message`` in red on stderr (not wrapped: the terminal wraps it)."""
    stderr_console().print(Text(f"error: {message}", style="bold red"), soft_wrap=True)


def print_warning(message: str) -> None:
    """Print ``warning: message`` in yellow on stderr."""
    stderr_console().print(Text(f"warning: {message}", style="yellow"), soft_wrap=True)


def print_traceback(text: str) -> None:
    """Print a traceback (plain text, never parsed as markup) on stderr."""
    stderr_console().print(Text(text.rstrip()), soft_wrap=True)


def plain_text(render: Callable[[Console], None], *, width: int) -> str:
    """What ``render`` prints, as plain text ``width`` columns wide without colour codes."""
    buffer = io.StringIO()
    console = _escaping_controls(
        Console(
            file=buffer,
            width=width,
            force_terminal=False,
            no_color=True,
            highlight=False,
            emoji=False,
        )
    )
    render(console)
    return buffer.getvalue()


def render_audit_summary(
    report: AuditReport,
    console: Console,
    *,
    document: str,
    destination: str,
    nothing_loaded: bool,
) -> None:
    """One line: version, verdict, counts and where the ``document`` report was written.

    Args:
        report: The audit.
        console: Where to print the line (not wrapped).
        document: The kind of report written (``"text"``, ``"JSON"``, ``"SARIF"``).
        destination: Where it was written.
        nothing_loaded: Whether nothing could be audited (every input failed to load).
    """
    severities = dict.fromkeys(_SEVERITY_ORDER, 0)
    for finding in report.all_findings:
        severities[finding.severity] += 1
    verdict = _pass_word(report.changes) if report.passed else "FAILED"
    if nothing_loaded:
        verdict = "FAILED (nothing could be loaded)"
    counts = ", ".join(f"{count} {severity.value}" for severity, count in severities.items())
    console.print(
        Text(
            f"Custodes {report.version}: {verdict}; {_plural(len(report.functions), 'function')} "
            f"in {_plural(len(report.files), 'file')}; findings: {counts}"
            f"{_sandbox_note(report.sandbox)}{_changes_note(report.changes)}; "
            f"{document} report written to {destination}"
        ),
        soft_wrap=True,
    )
