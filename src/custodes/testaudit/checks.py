"""The static checks of ``custodes audit-tests`` (ADR 0022 §4), as findings.

:func:`audit_test_file` reads one test file and returns its tests and findings:

* ``NO_ASSERTIONS`` (CRITICAL): a test without a reachable assertion
  (:mod:`~custodes.testaudit.assertions`).  Hypothesis ``@given`` tests (a "does not raise"
  property) and tests skipped unconditionally (``@pytest.mark.skip``, ``@unittest.skip``, a
  ``pytest.skip()``/``self.skipTest()`` before every assertion) are not flagged.
* ``TAUTOLOGICAL_ASSERTION`` (CRITICAL; WARNING for a ``numbers`` proof in a test that
  mentions NaN or equality): an assertion that can never be false
  (:func:`~custodes.testaudit.logic.always_true`), or ``assert m.called_once_with(...)`` on a
  mock (not an assertion method: it returns a new mock, which is true).
* ``BROAD_EXCEPTION_SWALLOW`` (HIGH): a broad handler whose body only passes, returns,
  continues, breaks, prints or logs; ``pytest.raises``/``assertRaises`` with ``Exception`` or
  ``BaseException`` and neither ``match=`` nor a use of the caught exception.
* ``OVER_MOCKED_TEST`` (HIGH proven, WARNING heuristic; :mod:`~custodes.testaudit.mocks`).
* ``TRIVIAL_HYPOTHESIS_ASSUME`` (HIGH): a falsy constant ``assume``, or unconditional
  ``assume`` calls that cannot all hold with the ``@given`` strategy bounds
  (:func:`~custodes.testaudit.logic.contradictory`).

A Z3 query that ends ``UNKNOWN`` gives a ``SOLVER_UNKNOWN`` WARNING (the gate treats it as
not passed).

**Suppression.**  A comment ``# custodes: ignore`` (every kind) or ``# custodes:
ignore[KIND, KIND]`` on the finding's line (any line of a flagged assertion), on one of the test's decorator lines,
on its ``def`` line(s), or on a comment line between the ``def`` and the first statement of
its body moves the finding to :attr:`FileAudit.suppressed`: reported, but not part of the
gate.  A bracket that is not closed, or a name that is not a finding kind, suppresses nothing.
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Final, Literal

from custodes.config import AuditConfig
from custodes.reporting.models import (
    AuditedTest,
    Finding,
    FindingKind,
    Severity,
    SolverStatus,
    SourceLocation,
)
from custodes.testaudit.assertions import (
    Assertion,
    AssertionIndex,
    checked_expression,
    own_expressions,
    skips_unconditionally,
)
from custodes.testaudit.discovery import (
    CollectedTest,
    ParsedTestFile,
    dotted_name,
    parse_test_file,
)
from custodes.testaudit.logic import (
    ALL_VALUES,
    Decision,
    KnownNumber,
    always_true,
    contradictory,
)
from custodes.testaudit.mocks import MockAnalyser

__all__ = ["SUPPRESSION_PATTERN", "FileAudit", "audit_test_file"]

SUPPRESSION_PATTERN: Final = re.compile(
    r"#\s*custodes:\s*ignore(?:\[(?P<kinds>[^\]]*)\]|(?!\s*\[)(?!\w))", re.IGNORECASE
)
"""A suppression comment: ``# custodes: ignore`` (every kind) or ``# custodes: ignore[KIND,
...]``.  A bracket that is not closed is no suppression, and a name in the list that is not a
finding kind suppresses nothing (a typo must not widen a suppression to every kind)."""

_BROAD: Final = frozenset({"Exception", "BaseException"})
_SKIP_DECORATORS: Final = frozenset({"pytest.mark.skip", "unittest.skip"})
_EXPRESSION_KINDS: Final = frozenset(
    {
        FindingKind.TAUTOLOGICAL_ASSERTION,
        FindingKind.TRIVIAL_HYPOTHESIS_ASSUME,
        FindingKind.SOLVER_UNKNOWN,
    }
)
"""Kinds whose location is one assertion or ``assume`` call (a suppression comment may be on
any of its lines)."""
_STABLE_READS_NOTE: Final = (
    " This holds only if reading the same attribute or item twice gives the same value; a "
    "property or `__getitem__` that computes a new value at each read can make it fail, so "
    "this is a warning."
)
_MOCK_TYPO_METHODS: Final = frozenset(
    {"called_once_with", "called_with", "called_once", "has_calls", "any_call", "not_called"}
)
_EQUALITY_WORDS: Final = frozenset(
    {
        "nan",
        "nans",
        "reflexive",
        "reflexivity",
        "eq",
        "equal",
        "equals",
        "equality",
        "identity",
        "identical",
        "compare",
        "comparison",
        "comparisons",
    }
)
_WORD: Final = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")
"""Words of an identifier (``snake_case`` and ``CamelCase``)."""
_TRUTH_BUILTINS: Final = frozenset({"len", "isinstance", "bool", "object"})
_INERT_CALL_ROOTS: Final = frozenset({"print", "logging", "logger", "log", "warnings"})
_STRATEGY_MODULE: Final = "hypothesis.strategies"


@dataclass
class FileAudit:
    """The static checks of one test file.

    Attributes:
        parsed: The parsed file.
        tests: The tests found, in source order.
        findings: Their findings, in source order of the tests (then of the findings).
        suppressed: Findings a ``# custodes: ignore`` comment suppressed.
    """

    parsed: ParsedTestFile
    tests: list[AuditedTest] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    suppressed: list[Finding] = field(default_factory=list)


def audit_test_file(
    path: str, source: str, config: AuditConfig, *, node_path: str | None = None
) -> FileAudit:
    """Run every static check on the tests of one file.

    Args:
        path: The file's path (used in locations).
        source: Its text.
        config: Solver time limit and seed for the Z3 checks.
        node_path: The path in the tests' node ids (default: ``path``); the suite audit
            passes the path relative to the project root, as pytest spells node ids.

    Raises:
        SyntaxError: if the file does not parse (also ``ValueError`` for a null byte and
            ``RecursionError`` for a tree too deep).
    """
    parsed = parse_test_file(path, source, node_path=node_path)
    index = AssertionIndex(parsed)
    suppressions = _suppressions(source)
    module_shadowed = _module_bindings(parsed) & _TRUTH_BUILTINS
    audit = FileAudit(parsed)
    for test in parsed.tests:
        checker = _TestChecker(parsed, index, test, config, module_shadowed)
        findings = checker.run()
        audit.tests.append(checker.summary())
        for finding in findings:
            if _suppressed(finding, test, suppressions):
                audit.suppressed.append(finding)
            else:
                audit.findings.append(finding)
    return audit


# ---------------------------------------------------------------------------
# One test
# ---------------------------------------------------------------------------


class _TestChecker:
    def __init__(
        self,
        file: ParsedTestFile,
        index: AssertionIndex,
        test: CollectedTest,
        config: AuditConfig,
        module_shadowed: frozenset[str],
    ) -> None:
        self.file = file
        self.index = index
        self.test = test
        self.config = config
        self.blocks = index.reachable(test)
        self.assertions = index.assertions(test)
        self.hypothesis = self._is_hypothesis_test()
        local = _local_bindings(test)
        self.shadowed = module_shadowed | (local & _TRUTH_BUILTINS)
        self.reassigned = local
        self.known = self._known_numbers() if self.hypothesis else {}
        self.mocks = MockAnalyser(file, test, self.blocks)

    def summary(self) -> AuditedTest:
        return AuditedTest(
            test_id=self.test.test_id,
            path=self.file.path,
            line=self.test.node.lineno,
            framework=self.test.framework,
            hypothesis=self.hypothesis,
            assertions=len(self.assertions),
        )

    def run(self) -> list[Finding]:
        findings = [
            *self._no_assertions(),
            *self._tautologies(),
            *self._swallowed_exceptions(),
            *self._over_mocked(),
            *self._trivial_assumptions(),
        ]
        findings.sort(key=lambda f: f.location.line if f.location and f.location.line else 0)
        return findings

    # -- helpers ------------------------------------------------------------------------

    def _finding(
        self,
        kind: FindingKind,
        severity: Severity,
        message: str,
        node: ast.AST | None = None,
        *,
        clause: str | None = None,
        details: Mapping[str, str] | None = None,
        solver_status: SolverStatus | None = None,
    ) -> Finding:
        where = node if node is not None else self.test.node
        line = getattr(where, "lineno", None)
        column = getattr(where, "col_offset", None)
        return Finding(
            kind=kind,
            severity=severity,
            function=self.test.test_id,
            message=message,
            clause=clause,
            location=SourceLocation(
                path=self.file.path,
                line=line,
                column=None if column is None else column + 1,
                end_line=getattr(where, "end_lineno", None),
            ),
            solver_status=solver_status,
            details=dict(details or {}),
        )

    def _source(self, node: ast.AST) -> str:
        return self.file.segment(node)

    def _is_hypothesis_test(self) -> bool:
        return any(
            self.file.imports.resolve(d.func if isinstance(d, ast.Call) else d)
            == "hypothesis.given"
            for d in self.test.node.decorator_list
        )

    def _skipped(self) -> bool:
        """Whether the test is skipped unconditionally: ``@pytest.mark.skip`` or
        ``@unittest.skip(...)`` on it or an enclosing class, or ``pytestmark`` with
        ``pytest.mark.skip`` in the module or an enclosing class (names resolved through the
        imports, so ``from pytest import mark`` counts)."""
        decorated = [self.test.node, *self.test.classes]
        if any(self._is_skip_mark(d) for node in decorated for d in node.decorator_list):
            return True
        bodies = [self.file.tree.body, *(c.body for c in self.test.classes)]
        for body in bodies:
            for stmt in body:
                if (
                    isinstance(stmt, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in stmt.targets)
                    and self._marks_skip(stmt.value)
                ):
                    return True
        return False

    def _marks_skip(self, value: ast.expr) -> bool:
        if isinstance(value, ast.List | ast.Tuple):
            return any(self._is_skip_mark(e) for e in value.elts)
        return self._is_skip_mark(value)

    def _is_skip_mark(self, mark: ast.expr) -> bool:
        target = mark.func if isinstance(mark, ast.Call) else mark
        return self.file.imports.resolve(target) in _SKIP_DECORATORS

    def _mentions_equality(self) -> bool:
        """Whether the test is about NaN or equality: its or its class's name has a word of
        :data:`_EQUALITY_WORDS`, or its body reads ``nan``/``isnan`` or the text ``"nan"``."""
        words = {
            word.lower()
            for name in (self.test.name, *(c.name for c in self.test.classes))
            for word in _WORD.findall(name)
        }
        if words & _EQUALITY_WORDS:
            return True
        for node in ast.walk(self.test.node):
            if isinstance(node, ast.Name) and node.id.lower() in ("nan", "isnan"):
                return True
            if isinstance(node, ast.Attribute) and node.attr.lower() in ("nan", "isnan"):
                return True
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.value.strip().lower() in ("nan", "-nan", "+nan")
            ):
                return True
        return False

    # -- NO_ASSERTIONS ------------------------------------------------------------------

    def _no_assertions(self) -> Iterator[Finding]:
        if self.assertions or self.hypothesis or self._skipped():
            return
        if skips_unconditionally(self.test.node.body, self.file):
            return  # it skips itself, as `@pytest.mark.skip` would
        unreachable = self.index.unreachable_assertions(self.test)
        name = self.test.qualified_name
        if unreachable:
            reasons = sorted({reason for _, reason in unreachable})
            if all(reason in self.blocks.skip_reasons for reason in reasons):
                return  # skipped at run time before every assertion
            where = "; ".join(reasons)
            yield self._finding(
                FindingKind.NO_ASSERTIONS,
                Severity.CRITICAL,
                f"`{name}` has no reachable assertion: its assertions never run ({where}), "
                "so it passes whatever the code under test does.",
                details={"unreachable": where},
            )
            return
        yield self._finding(
            FindingKind.NO_ASSERTIONS,
            Severity.CRITICAL,
            f"`{name}` has no assertion, so it passes whatever the code under test returns. "
            "Assert on the result (`assert result == expected`), or use `pytest.raises` for "
            "an error you expect.",
        )

    # -- TAUTOLOGICAL_ASSERTION ---------------------------------------------------------

    def _tautologies(self) -> Iterator[Finding]:
        for assertion in self.assertions:
            typo = self._mock_typo(assertion)
            if typo is not None:
                yield typo
                continue
            expression = checked_expression(assertion)
            if expression is None:
                continue
            constant = _constant_message(expression)
            if constant is not None:
                text = self._source(assertion.node)
                yield self._finding(
                    FindingKind.TAUTOLOGICAL_ASSERTION,
                    Severity.CRITICAL,
                    f"`{text}` {constant}",
                    assertion.node,
                    clause=text,
                    details={"holds_for": ALL_VALUES},
                )
                continue
            decision = always_true(
                expression, self.config, known=self._known_for(expression), shadowed=self.shadowed
            )
            if decision.status == "not_proved":
                continue
            text = self._source(assertion.node)
            if decision.status == "undecided":
                yield self._finding(
                    FindingKind.SOLVER_UNKNOWN,
                    Severity.WARNING,
                    f"The solver could not decide whether `{text}` can ever be false "
                    "(UNKNOWN is not a pass).",
                    assertion.node,
                    clause=text,
                    solver_status=SolverStatus.UNKNOWN,
                )
            elif decision.status == "proved":
                yield self._tautology(assertion, text, decision)

    def _tautology(self, assertion: Assertion, text: str, decision: Decision) -> Finding:
        finding = self._proved_tautology(assertion, text, decision.holds_for == ALL_VALUES)
        if not decision.stable_reads_assumed:
            return finding
        return finding.model_copy(
            update={
                "severity": Severity.WARNING,
                "message": finding.message + _STABLE_READS_NOTE,
                "details": {**finding.details, "assumes": "stable reads"},
            }
        )

    def _proved_tautology(self, assertion: Assertion, text: str, every_value: bool) -> Finding:
        if every_value:
            why = "is true for every value"
            expression = checked_expression(assertion)
            if "len(" in text:
                why += " (`len()` is never negative)"
            elif expression is not None and self._known_for(expression):
                why += " the test's Hypothesis strategies can generate"
            return self._finding(
                FindingKind.TAUTOLOGICAL_ASSERTION,
                Severity.CRITICAL,
                f"`{text}` {why}, so it can never fail.",
                assertion.node,
                clause=text,
                details={"holds_for": ALL_VALUES},
            )
        nan_context = self._mentions_equality()
        message = (
            f"`{text}` is true whenever its comparisons work as they do for numbers (every "
            "int, every float except NaN), so it can fail only for NaN or for values whose "
            "comparisons are unusual (such as sets)."
        )
        if nan_context:
            message += (
                " The test mentions NaN or equality, so this is a warning: to check that a "
                "value is not NaN, write `assert not math.isnan(x)`."
            )
        return self._finding(
            FindingKind.TAUTOLOGICAL_ASSERTION,
            Severity.WARNING if nan_context else Severity.CRITICAL,
            message,
            assertion.node,
            clause=text,
            details={"holds_for": "numbers"},
        )

    def _mock_typo(self, assertion: Assertion) -> Finding | None:
        node = assertion.node
        if not isinstance(node, ast.Assert):
            return None
        called = isinstance(node.test, ast.Call)
        func = node.test.func if isinstance(node.test, ast.Call) else node.test
        if not (isinstance(func, ast.Attribute) and func.attr in _MOCK_TYPO_METHODS):
            return None
        if not self.mocks.is_mock_value(func.value):
            return None
        text = self._source(node)
        if called:
            what = "a mock assertion method. On Python 3.11 the mock creates and calls a child "
            fix = f"`assert_{func.attr}(...)`"
        else:
            what = "a mock attribute. On Python 3.11 the mock creates a child "
            fix = f"`assert_{func.attr}()`"
        return self._finding(
            FindingKind.TAUTOLOGICAL_ASSERTION,
            Severity.CRITICAL,
            f"`{text}` checks nothing: `{func.attr}` is not {what}mock, which is true, so the "
            "assertion can never fail; Python 3.12 and later raise `AttributeError` for this "
            f"name, so the test can never pass. Use {fix} without `assert`.",
            node,
            clause=text,
            details={"holds_for": ALL_VALUES, "python": "3.11 (3.12+ raises AttributeError)"},
        )

    # -- BROAD_EXCEPTION_SWALLOW --------------------------------------------------------

    def _swallowed_exceptions(self) -> Iterator[Finding]:
        for stmt in self.blocks.reachable:
            if isinstance(stmt, ast.Try | ast.TryStar):
                yield from self._swallowing_handlers(stmt)
        for assertion in self.assertions:
            node = assertion.node
            if isinstance(node, ast.Call):
                finding = self._broad_raises(node)
                if finding is not None:
                    yield finding

    def _swallowing_handlers(self, stmt: ast.Try | ast.TryStar) -> Iterator[Finding]:
        body_lines = {
            a.line
            for a in self.assertions
            if stmt.body and stmt.body[0].lineno <= a.line <= (stmt.body[-1].end_lineno or 0)
        }
        if self._checked_afterwards(stmt) or self._in_cleanup(stmt):
            return
        else_checks = self._lines_have_assertion(stmt.orelse)
        for handler in stmt.handlers:
            caught = self._caught(handler)
            if caught is None:
                continue
            broad = caught & {"Exception", "BaseException", "<bare>"}
            around_assertions = bool(body_lines) and "AssertionError" in caught
            if not (broad or around_assertions) or not _inert(handler.body):
                continue
            if else_checks and not broad:
                continue  # `except AssertionError: pass / else: fail`: the failure expected
            label = "except:" if handler.type is None else f"except {self._source(handler.type)}:"
            does = _inert_description(handler.body)
            if broad and else_checks:
                message = (
                    f"`{label}` with a body that only {does}, and an `else` that fails the "
                    "test, passes for any error raised in the `try` block, including a "
                    "TypeError from a typo or a wrong argument, and never looks at the error it "
                    "caught. Catch only the exception you expect, or use "
                    "`pytest.raises(ExpectedError, match=...)`."
                )
            elif broad:
                hides = (
                    "including the test's own failed assertions (AssertionError)"
                    if body_lines
                    else "including a TypeError from a typo or a wrong argument"
                )
                message = (
                    f"`{label}` with a body that only {does} hides every error raised in the "
                    f"`try` block, {hides}, so the test passes whatever happens. Let errors "
                    "propagate, or catch only the exception you expect and assert on it."
                )
            else:
                message = (
                    f"`{label}` with a body that only {does} catches the test's own failed "
                    "assertions, so the test passes whatever the code under test does. Remove "
                    "the `try`, or use `pytest.raises` for an error you expect."
                )
            yield self._finding(
                FindingKind.BROAD_EXCEPTION_SWALLOW,
                Severity.HIGH,
                message,
                handler,
                clause=label,
            )

    def _lines_have_assertion(self, body: Sequence[ast.stmt]) -> bool:
        """Whether one of the test's assertions is in ``body`` (by its lines)."""
        if not body:
            return False
        first = body[0].lineno
        last = body[-1].end_lineno or first
        return any(first <= a.line <= last for a in self.assertions)

    def _in_cleanup(self, stmt: ast.Try | ast.TryStar) -> bool:
        """Whether ``stmt`` is clean-up code: inside the ``finally`` of a ``try`` whose body
        holds assertions (they have run, and decided the test, before the clean-up)."""
        for node in ast.walk(self.test.node):
            if (
                isinstance(node, ast.Try | ast.TryStar)
                and node is not stmt
                and node.finalbody
                and any(child is stmt for part in node.finalbody for child in ast.walk(part))
                and self._lines_have_assertion(node.body)
            ):
                return True
        return False

    def _checked_afterwards(self, stmt: ast.Try | ast.TryStar) -> bool:
        """Whether a swallowed error still fails the test later: an assertion in the
        ``finally`` block, an assertion after the ``try`` that reads a name the ``try`` block
        binds (``result = None; try: result = f() ...; assert result == 3``), or one in the
        ``else`` of a loop around the ``try`` (a retry loop that fails when no attempt
        succeeded)."""
        bound = {
            n.id
            for part in stmt.body
            for n in ast.walk(part)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
        }
        final_start = stmt.finalbody[0].lineno if stmt.finalbody else None
        end = stmt.end_lineno or stmt.lineno
        loop_else = self._enclosing_loop_else_lines(stmt)
        for assertion in self.assertions:
            line = assertion.line
            if final_start is not None and final_start <= line <= end:
                return True
            if line in loop_else:
                return True
            if line > end and (
                assertion.how == "helper"
                or bound & {n.id for n in ast.walk(assertion.node) if isinstance(n, ast.Name)}
            ):
                return True
        return False

    def _enclosing_loop_else_lines(self, stmt: ast.stmt) -> set[int]:
        lines: set[int] = set()
        for node in ast.walk(self.test.node):
            if (
                isinstance(node, ast.For | ast.AsyncFor | ast.While)
                and node.orelse
                and any(child is stmt for child in ast.walk(node))
            ):
                first = node.orelse[0].lineno
                last = node.orelse[-1].end_lineno or first
                lines.update(range(first, last + 1))
        return lines

    def _caught(self, handler: ast.ExceptHandler) -> set[str] | None:
        """Builtin exception names a handler catches (``<bare>`` for ``except:``)."""
        if handler.type is None:
            return {"<bare>"}
        types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
        names = set()
        for node in types:
            if isinstance(node, ast.Name) and node.id not in self.file.imports.names:
                names.add(node.id)
            else:
                resolved = self.file.imports.resolve(node)
                if resolved in ("builtins.Exception", "builtins.BaseException"):
                    names.add(resolved.removeprefix("builtins."))
        return names or None

    def _broad_raises(self, call: ast.Call) -> Finding | None:
        func = call.func
        resolved = self.file.imports.resolve(func)
        is_pytest = resolved == "pytest.raises"
        is_unittest = (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in ("self", "cls")
            and func.attr == "assertRaises"
        )
        if not (is_pytest or is_unittest) or not call.args:
            return None
        if any(k.arg == "match" for k in call.keywords):
            return None
        expected = call.args[0]
        names = expected.elts if isinstance(expected, ast.Tuple) else [expected]
        broad = [
            n.id
            for n in names
            if isinstance(n, ast.Name) and n.id in _BROAD and n.id not in self.file.imports.names
        ]
        if not broad:
            return None
        if self._exception_inspected(call):
            return None
        text = self._source(call)
        return self._finding(
            FindingKind.BROAD_EXCEPTION_SWALLOW,
            Severity.HIGH,
            f"`{text}` passes for any error, including a TypeError from a wrong argument or a "
            "typo in the test, and the test never looks at the error it caught. Name the "
            "exception you expect"
            + (
                ", or add `match=` with its message."
                if is_pytest
                else ", or use `assertRaisesRegex` with its message."
            ),
            call,
            clause=text,
        )

    def _exception_inspected(self, call: ast.Call) -> bool:
        """Whether ``with <call> as name:`` binds a name the test reads afterwards."""
        for stmt in self.blocks.reachable:
            if not isinstance(stmt, ast.With | ast.AsyncWith):
                continue
            for item in stmt.items:
                if item.context_expr is call and isinstance(item.optional_vars, ast.Name):
                    name = item.optional_vars.id
                    return any(
                        isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Load)
                        for n in ast.walk(self.test.node)
                    )
        return False

    # -- OVER_MOCKED_TEST ---------------------------------------------------------------

    def _over_mocked(self) -> Iterator[Finding]:
        if not self.assertions:
            return
        analysis = self.mocks.analyse(self.assertions)
        name = self.test.qualified_name
        if analysis.proven_over_mocked:
            yield self._finding(
                FindingKind.OVER_MOCKED_TEST,
                Severity.HIGH,
                f"`{name}` checks only values that its own mocks were set up to produce, and "
                "calls no production code, so it passes whatever the code under test does. "
                "Call the real code and mock only its dependencies.",
                details={"evidence": "proven"},
            )
            return
        subject = _subject(self.test.name)
        if not subject:
            return
        for target in analysis.stand_in_calls:
            last = target.rpartition(".")[2]
            if subject == last or subject.startswith(last + "_"):
                yield self._finding(
                    FindingKind.OVER_MOCKED_TEST,
                    Severity.WARNING,
                    f"`{name}` replaces `{target}`, the function it is named after, with a "
                    "stand-in and calls the stand-in, so it may not test the real "
                    f"`{last}` at all (a heuristic: check that the real function runs).",
                    details={"evidence": "heuristic", "patched": target},
                )
                return

    # -- TRIVIAL_HYPOTHESIS_ASSUME ------------------------------------------------------

    def _trivial_assumptions(self) -> Iterator[Finding]:
        calls = list(self._unconditional_assumes())
        if not calls:
            return
        for call in calls:
            if call.args and _falsy_constant(call.args[0]):
                text = self._source(call)
                yield self._finding(
                    FindingKind.TRIVIAL_HYPOTHESIS_ASSUME,
                    Severity.HIGH,
                    f"`{text}` rejects every generated input, so the rest of the test never "
                    "runs and the property is never checked (Hypothesis fails the test with a "
                    "health check or `Unsatisfiable` instead).",
                    call,
                    clause=text,
                    details={"holds_for": ALL_VALUES},
                )
                return
        # An argument that reads a name the test rebinds may mean something else each time.
        usable = [c for c in calls if c.args and not (_names_in(c.args[0]) & self.reassigned)]
        if not usable:
            return
        expressions = [c.args[0] for c in usable]
        known = {name: k for name, k in self.known.items() if name not in self.reassigned}
        decision = contradictory(expressions, self.config, known=known, shadowed=self.shadowed)
        texts = ", ".join(f"`{self._source(c)}`" for c in usable)
        clause = "; ".join(self._source(c) for c in usable)
        if decision.status == "undecided":
            yield self._finding(
                FindingKind.SOLVER_UNKNOWN,
                Severity.WARNING,
                f"The solver could not decide whether {texts} can all hold (UNKNOWN is not a "
                "pass).",
                usable[0],
                clause=clause,
                solver_status=SolverStatus.UNKNOWN,
            )
            return
        if decision.status != "proved":
            return
        bounded = any(
            k.low is not None or k.high is not None or k.values is not None
            for name, k in known.items()
            if any(name in _names_in(e) for e in expressions)
        )
        bounds = " with the values the test's strategies generate" if bounded else ""
        escape = (
            "" if decision.holds_for == ALL_VALUES else " (unless a value is NaN or not a number)"
        )
        assumed = decision.stable_reads_assumed
        yield self._finding(
            FindingKind.TRIVIAL_HYPOTHESIS_ASSUME,
            Severity.WARNING if assumed else Severity.HIGH,
            f"No generated input can satisfy {texts}{bounds}{escape}: Hypothesis rejects every "
            "example, so the property is never checked (the test fails with a health check or "
            "`Unsatisfiable` instead)." + (_STABLE_READS_NOTE if assumed else ""),
            usable[0],
            clause=clause,
            details={"holds_for": decision.holds_for or ""},
        )

    def _unconditional_assumes(self) -> Iterator[ast.Call]:
        """The ``assume(...)`` calls at the top level of the body that every run reaches:
        before the first unreachable statement and before any compound statement that may
        leave the test early (a nested ``return`` or ``raise``, or a skip)."""
        reachable = {id(s) for s in self.blocks.reachable}
        for stmt in self.test.node.body:
            if id(stmt) not in reachable:
                break
            if _may_leave_early(stmt):
                break
            if (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Call)
                and self.file.imports.resolve(stmt.value.func) == "hypothesis.assume"
            ):
                yield stmt.value

    def _known_numbers(self) -> dict[str, KnownNumber]:
        """Parameters drawn from numeric strategies by ``@given`` (and never reassigned)."""
        parameters = [
            a.arg
            for a in [*self.test.node.args.posonlyargs, *self.test.node.args.args]
            if a.arg not in ("self", "cls")
        ]
        known: dict[str, KnownNumber] = {}
        for decorator in self.test.node.decorator_list:
            if not (
                isinstance(decorator, ast.Call)
                and self.file.imports.resolve(decorator.func) == "hypothesis.given"
            ):
                continue
            pairs: list[tuple[str, ast.expr]] = []
            if decorator.args and len(decorator.args) <= len(parameters):
                rightmost = parameters[len(parameters) - len(decorator.args) :]
                pairs.extend(zip(rightmost, decorator.args, strict=True))
            pairs.extend((k.arg, k.value) for k in decorator.keywords if k.arg is not None)
            for name, strategy in pairs:
                number = self._strategy_number(strategy)
                if number is not None and name not in self.reassigned:
                    known[name] = number
        for decorator in self.test.node.decorator_list:
            if (
                isinstance(decorator, ast.Call)
                and self.file.imports.resolve(decorator.func) == "hypothesis.example"
            ):
                _widen_for_example(known, decorator, parameters)
        return known

    def _known_for(self, expression: ast.expr) -> dict[str, KnownNumber]:
        names = _names_in(expression)
        return {name: k for name, k in self.known.items() if name in names}

    def _strategy_number(self, strategy: ast.expr) -> KnownNumber | None:
        if not isinstance(strategy, ast.Call):
            return None
        resolved = self.file.imports.resolve(strategy.func) or ""
        module, _, name = resolved.rpartition(".")
        if module != _STRATEGY_MODULE:
            return None
        arguments = _call_arguments(strategy, ("min_value", "max_value"))
        if name == "integers":
            low = _number(arguments.get("min_value"))
            high = _number(arguments.get("max_value"))
            if _unusable(arguments, ("min_value", "max_value")):
                return None
            return KnownNumber("int", low=low, high=high)
        if name == "floats":
            low = _number(arguments.get("min_value"))
            high = _number(arguments.get("max_value"))
            nan_allowed = _call_arguments(strategy, ()).get("allow_nan")
            if low is None and high is None:
                return None  # NaN and infinities possible
            if nan_allowed is not None and not (
                isinstance(nan_allowed, ast.Constant) and nan_allowed.value is False
            ):
                return None
            return KnownNumber("float", low=low, high=high)
        if name == "just" and len(strategy.args) == 1:
            value = _number(strategy.args[0])
            if value is None:
                return None
            if _is_int_literal(strategy.args[0]):
                return KnownNumber("int", values=(value,))
            return KnownNumber("float", values=(value,))
        if name == "sampled_from" and len(strategy.args) == 1:
            container = strategy.args[0]
            if not isinstance(container, ast.List | ast.Tuple) or not container.elts:
                return None
            values = [_number(e) for e in container.elts]
            if any(v is None for v in values) or not all(
                _is_int_literal(e) for e in container.elts
            ):
                return None
            return KnownNumber("int", values=tuple(v for v in values if v is not None))
        return None


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _widen_for_example(
    known: dict[str, KnownNumber], example: ast.Call, parameters: Sequence[str]
) -> None:
    """Widen ``known`` by the values of an ``@example(...)``, which Hypothesis runs whatever
    the strategies say (``@example(x=-1)`` with ``integers(min_value=0)``).

    A positional value may go to the leftmost or the rightmost parameters, so both are
    widened; a value that is not a number literal makes its parameters unknown.
    """
    pairs: list[tuple[str, ast.expr]] = [(k.arg, k.value) for k in example.keywords if k.arg]
    if any(k.arg is None for k in example.keywords) or any(
        isinstance(a, ast.Starred) for a in example.args
    ):
        known.clear()  # ``**values`` / ``*values``: any parameter may get any value
        return
    count = len(example.args)
    if count:
        pairs.extend(zip(parameters[:count], example.args, strict=False))
        pairs.extend(zip(parameters[len(parameters) - count :], example.args, strict=False))
    for name, value in pairs:
        number = known.get(name)
        if number is None:
            continue
        literal = _number(value)
        if literal is None:
            del known[name]
            continue
        kind: Literal["int", "float"] = (
            "int" if number.kind == "int" and _is_int_literal(value) else "float"
        )
        known[name] = KnownNumber(
            kind,
            low=None if number.low is None else min(number.low, literal),
            high=None if number.high is None else max(number.high, literal),
            values=None if number.values is None else (*number.values, literal),
        )


def _may_leave_early(stmt: ast.stmt) -> bool:
    """Whether a compound statement may end the test before the statements after it: it has a
    ``return`` or ``raise`` in one of its blocks, or a call that may not return (``skip``,
    ``fail``, ``exit``), outside nested functions and classes."""
    if not isinstance(
        stmt,
        ast.If
        | ast.For
        | ast.AsyncFor
        | ast.While
        | ast.With
        | ast.AsyncWith
        | ast.Try
        | ast.TryStar
        | ast.Match,
    ):
        return False
    pending: list[ast.AST] = list(ast.iter_child_nodes(stmt))
    while pending:
        node = pending.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Lambda):
            continue
        if isinstance(node, ast.Return | ast.Raise):
            return True
        if isinstance(node, ast.Call):
            name = dotted_name(node.func) or ""
            if name.rpartition(".")[2] in ("skip", "skipTest", "fail", "xfail", "exit", "_exit"):
                return True
        pending.extend(ast.iter_child_nodes(node))
    return False


def _constant_message(expression: ast.expr) -> str | None:
    """Why a constant checked expression is always true, or ``None`` if it is not one.

    A literal container is always true only when it has an element that is not unpacked
    (``(*xs,)``, ``[*xs]`` and ``{**d}`` may be empty).
    """
    if isinstance(expression, ast.Tuple) and _has_plain_element(expression):
        return (
            "checks a non-empty tuple, which is always true, so it can never fail. To give "
            "the assertion a message, write `assert condition, 'message'` without the "
            "parentheses."
        )
    if isinstance(expression, ast.Constant) and expression.value:
        return "checks a constant that is always true, so it can never fail."
    if isinstance(expression, ast.List | ast.Set | ast.Dict) and _has_plain_element(expression):
        return "checks a non-empty literal container, which is always true, so it can never fail."
    if isinstance(expression, ast.JoinedStr) and any(
        isinstance(v, ast.Constant) and v.value for v in expression.values
    ):
        return "checks a non-empty f-string, which is always true, so it can never fail."
    return None


def _has_plain_element(container: ast.Tuple | ast.List | ast.Set | ast.Dict) -> bool:
    """Whether a literal container has an element that is not ``*x`` (a key that is not
    ``**d``), so that it is never empty."""
    if isinstance(container, ast.Dict):
        return any(key is not None for key in container.keys)
    return any(not isinstance(element, ast.Starred) for element in container.elts)


def _falsy_constant(expression: ast.expr) -> bool:
    if isinstance(expression, ast.Constant):
        return not expression.value
    if isinstance(expression, ast.Tuple | ast.List | ast.Set):
        return not expression.elts
    if isinstance(expression, ast.Dict):
        return not expression.keys
    return False


def _inert(body: Sequence[ast.stmt]) -> bool:
    """Whether a handler body only passes, returns a constant, continues, breaks, prints or logs."""
    for stmt in body:
        if isinstance(stmt, ast.Pass | ast.Continue | ast.Break):
            continue
        if isinstance(stmt, ast.Return) and (
            stmt.value is None or isinstance(stmt.value, ast.Constant)
        ):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            root = stmt.value.func
            while isinstance(root, ast.Attribute):
                root = root.value
            if isinstance(root, ast.Name) and root.id in _INERT_CALL_ROOTS:
                continue
        return False
    return True


def _inert_description(body: Sequence[ast.stmt]) -> str:
    kinds = []
    for stmt in body:
        if isinstance(stmt, ast.Pass) or (
            isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)
        ):
            kinds.append("passes")
        elif isinstance(stmt, ast.Return):
            kinds.append("returns")
        elif isinstance(stmt, ast.Continue):
            kinds.append("continues")
        elif isinstance(stmt, ast.Break):
            kinds.append("breaks")
        else:
            kinds.append("prints or logs")
    unique = list(dict.fromkeys(kinds))
    return " and ".join(unique) if unique else "passes"


def _subject(test_name: str) -> str:
    """The function a test is named after: ``discount`` in ``test_discount_applies``."""
    name = test_name.removeprefix("test")
    return name.lstrip("_")


def _names_in(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _local_bindings(test: CollectedTest) -> frozenset[str]:
    """Names the test body binds (assignments, loop targets, ``with ... as``, nested defs)."""
    names: set[str] = set()
    for node in ast.walk(test.node):
        if node is test.node:
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store | ast.Del):
            names.add(node.id)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(node.name)
        elif isinstance(node, ast.alias):
            names.add((node.asname or node.name).split(".")[0])
    return frozenset(names)


def _module_bindings(file: ParsedTestFile) -> frozenset[str]:
    names = set(file.imports.names) | set(file.functions) | set(file.classes)
    for stmt in file.tree.body:
        for part in own_expressions(stmt):
            for node in ast.walk(part):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    names.add(node.id)
    return frozenset(names)


def _call_arguments(call: ast.Call, positional: Sequence[str]) -> dict[str, ast.expr]:
    arguments: dict[str, ast.expr] = dict(zip(positional, call.args, strict=False))
    arguments.update((k.arg, k.value) for k in call.keywords if k.arg is not None)
    return arguments


def _unusable(arguments: Mapping[str, ast.expr], names: Sequence[str]) -> bool:
    """Whether a bound is given but is not a literal number (then nothing is known)."""
    return any(name in arguments and _number(arguments[name]) is None for name in names)


def _number(node: ast.expr | None) -> Fraction | None:
    if node is None:
        return None
    sign = 1
    while isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub | ast.UAdd):
        sign = -sign if isinstance(node.op, ast.USub) else sign
        node = node.operand
    if isinstance(node, ast.Constant) and isinstance(node.value, int | float):
        if isinstance(node.value, float) and node.value != node.value:  # NaN
            return None
        try:
            return Fraction(node.value) * sign
        except (OverflowError, ValueError):  # infinity
            return None
    return None


def _is_int_literal(node: ast.expr) -> bool:
    while isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub | ast.UAdd):
        node = node.operand
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
    )


def _suppressions(source: str) -> dict[int, frozenset[str] | None]:
    """Line -> the kinds a ``# custodes: ignore[...]`` comment there suppresses (``None``: all)."""
    found: dict[int, frozenset[str] | None] = {}
    if "custodes" not in source.lower():
        return found
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, SyntaxError):
        return found
    for token in tokens:
        if token.type != tokenize.COMMENT:
            continue
        match = SUPPRESSION_PATTERN.search(token.string)
        if match is None:
            continue
        kinds = match.group("kinds")
        line = token.start[0]
        if kinds is None:
            found[line] = None
        else:
            listed = frozenset(k.strip().upper() for k in kinds.split(",") if k.strip())
            previous = found.get(line, frozenset())
            found[line] = None if previous is None else previous | listed
    return found


def _suppressed(
    finding: Finding, test: CollectedTest, suppressions: Mapping[int, frozenset[str] | None]
) -> bool:
    node = test.node
    first_statement = node.body[0].lineno if node.body else node.lineno
    # The decorators, the ``def`` (possibly several lines) and the comment lines before the
    # first statement of the body.
    lines = {*(d.lineno for d in node.decorator_list), *range(node.lineno, first_statement)}
    location = finding.location
    if location is not None and location.line is not None:
        lines.add(location.line)
        if finding.kind in _EXPRESSION_KINDS and location.end_line is not None:
            # Any line of the flagged assertion or ``assume`` (``assert (\n ...\n)  # ...``);
            # not of a ``try`` or a whole test, where a comment may mean something else.
            lines.update(range(location.line, location.end_line + 1))
    for line in lines:
        if line in suppressions:
            kinds = suppressions[line]
            if kinds is None or finding.kind.value in kinds:
                return True
    return False
