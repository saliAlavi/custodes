"""Reachable statements of a test and what counts as an assertion (ADR 0022 §4).

**Reachability.**  In a block, the statements after ``return``, ``raise``, ``continue``,
``break`` or a call that never returns (``pytest.skip``, ``pytest.fail``, ``pytest.xfail``,
``pytest.exit``, ``sys.exit``, ``os._exit``, ``self.skipTest``, ``self.fail``) are unreachable,
and so are the body of ``if`` / ``while`` with a falsy constant test and the ``else`` of ``if``
with a truthy one.  Everything else is taken as reachable (no data flow).

**Assertions** (each one *site*):

* an ``assert`` statement;
* a call of ``pytest.raises``, ``pytest.warns``, ``pytest.deprecated_call`` or ``pytest.fail``;
* a call of anything whose name starts with ``assert`` (``self.assertEqual``,
  ``mock.assert_called_once_with``, ``numpy.testing.assert_allclose``, ``assert_that``,
  ``AssertionError(...)``), and ``self.fail``/``cls.fail``;
* a call whose name is, or starts with the word, ``check``, ``verify`` or ``expect``
  (``data_regression.check(...)``, ``verify_total(...)``, ``checkThat``; not ``checkout``):
  checkers of plugins and fixtures that the analysis cannot read.  A callee it can read (a
  function or method below) counts only when its own code has an assertion, whatever its
  name -- also for a name that starts with ``assert``;
* a call into ``pytest_check`` or ``approvaltests``, and playwright's ``expect``;
* a ``raise`` of an exception outside an ``except`` handler (``if result != 4: raise
  ValueError(...)`` fails the test), except a skip (``raise unittest.SkipTest(...)``);
* a reference to a helper that contains an assertion, called or only passed on (a callback,
  ``map(check, ...)``): a module-level function of the file, a method of the test's class (or
  a same-file base class) through ``self``/``cls``, ``super()`` or the base class's name
  (``Base.check(self)``), a function nested in the test, or a function imported from a
  Python file found next to the test file or in a directory above it (up to the directory
  with the project's ``pyproject.toml``, ``setup.py``, ``setup.cfg``, ``tox.ini`` or
  ``pytest.ini``);
* a same-file class passed to a call, when one of its methods has an assertion
  (``run_state_machine_as_test(Machine)``, whose ``@invariant`` methods assert);
* ``with p:`` for a parameter ``p`` of the test (pytest's parametrized
  ``pytest.raises(...)``/``does_not_raise()`` idiom).

Nothing is imported or run (helper files are read and parsed).
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal

from custodes.testaudit.discovery import (
    CollectedTest,
    FunctionNode,
    ParsedTestFile,
    dotted_name,
    parse_test_file,
    read_python_source,
)

__all__ = [
    "ASSERTION_CALLS",
    "NEVER_RETURNING_CALLS",
    "Assertion",
    "AssertionIndex",
    "Blocks",
    "checked_expression",
    "own_expressions",
    "skips_unconditionally",
    "split_reachable",
]

ASSERTION_CALLS: Final = frozenset(
    {"pytest.raises", "pytest.warns", "pytest.deprecated_call", "pytest.fail"}
)
"""Imported names whose call is an assertion."""

NEVER_RETURNING_CALLS: Final = frozenset(
    {"pytest.skip", "pytest.fail", "pytest.xfail", "pytest.exit", "sys.exit", "os._exit"}
)
"""Imported names whose call never returns (the code after it is unreachable)."""

_SELF_NEVER_RETURNING: Final = frozenset({"skipTest", "fail"})
_SKIP_CALLS: Final = frozenset({"pytest.skip"})
_SKIP_EXCEPTIONS: Final = frozenset(
    {"unittest.SkipTest", "unittest.case.SkipTest", "pytest.skip.Exception"}
)
_ASSERTION_LIBRARIES: Final = ("pytest_check", "approvaltests")
_CHECKER_NAME: Final = re.compile(r"^(?:[Cc]heck|[Vv]erify|[Ee]xpect)(?:$|_|[A-Z0-9])")
"""Names of checker calls: ``check``, ``check_x``, ``verifyThat`` (not ``checkout``)."""
_FRAMEWORK_MODULES: Final = ("pytest", "unittest", "hypothesis", "mock", "_pytest")
_PROJECT_MARKERS: Final = ("pyproject.toml", "setup.py", "setup.cfg", "tox.ini", "pytest.ini")
_SELF_NAMES: Final = frozenset({"self", "cls"})

_UNITTEST_COMPARISONS: Final[dict[str, type[ast.cmpop]]] = {
    "assertEqual": ast.Eq,
    "assertEquals": ast.Eq,
    "assertNotEqual": ast.NotEq,
    "assertNotEquals": ast.NotEq,
    "assertIs": ast.Is,
    "assertIsNot": ast.IsNot,
    "assertGreater": ast.Gt,
    "assertGreaterEqual": ast.GtE,
    "assertLess": ast.Lt,
    "assertLessEqual": ast.LtE,
    "assertIn": ast.In,
    "assertNotIn": ast.NotIn,
}
"""unittest assertion methods that check one comparison of their first two arguments."""


@dataclass(frozen=True)
class Assertion:
    """One assertion site.

    Attributes:
        node: The ``assert`` statement, the call, or the ``with`` item's expression.
        how: ``"assert"``, ``"raise"`` (a ``raise`` outside an ``except`` handler), ``"call"``
            (an assertion or checker function or method), ``"helper"`` (a helper that
            contains one) or ``"with"`` (``with`` on a parameter).
        line: Its line.
    """

    node: ast.AST
    how: Literal["assert", "raise", "call", "helper", "with"]
    line: int


@dataclass
class Blocks:
    """The statements of a body, split by reachability.

    Attributes:
        reachable: Reachable statements, in source order (compound statements included,
            and the statements of their reachable blocks after them).
        unreachable: Unreachable statements, each with the reason (``"after `return` on
            line 4"``, ``"inside `if False:`"``).
        skip_reasons: The reasons that are a skip (``pytest.skip()``, ``self.skipTest()``,
            ``raise unittest.SkipTest``, however the name was imported).
    """

    reachable: list[ast.stmt] = field(default_factory=list)
    unreachable: list[tuple[ast.stmt, str]] = field(default_factory=list)
    skip_reasons: set[str] = field(default_factory=set)


def split_reachable(body: Sequence[ast.stmt], file: ParsedTestFile) -> Blocks:
    """Split ``body`` (and its nested blocks, not nested functions or classes) by reachability."""
    blocks = Blocks()
    _split(body, file, blocks, None)
    return blocks


def own_expressions(stmt: ast.stmt) -> list[ast.AST]:
    """The parts of ``stmt`` evaluated by the statement itself, without its nested blocks.

    For a compound statement: its test, iterable, context managers or subject; for a nested
    ``def`` or ``class``: its decorators (its body is not run where it stands); for a simple
    statement: the statement.
    """
    if isinstance(stmt, ast.If | ast.While):
        return [stmt.test]
    if isinstance(stmt, ast.For | ast.AsyncFor):
        return [stmt.target, stmt.iter]
    if isinstance(stmt, ast.With | ast.AsyncWith):
        return list(stmt.items)
    if isinstance(stmt, ast.Try | ast.TryStar):
        return [h.type for h in stmt.handlers if h.type is not None]
    if isinstance(stmt, ast.Match):
        return [stmt.subject]
    if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return list(stmt.decorator_list)
    return [stmt]


def _children_blocks(stmt: ast.stmt) -> list[tuple[list[ast.stmt], str | None]]:
    """The nested blocks of ``stmt`` with, for an unreachable one, the reason."""
    if isinstance(stmt, ast.If):
        truth = _constant_truth(stmt.test)
        body_reason = "inside `if` with a false constant test" if truth is False else None
        else_reason = "in the `else` of `if` with a true constant test" if truth else None
        return [(stmt.body, body_reason), (stmt.orelse, else_reason)]
    if isinstance(stmt, ast.While):
        truth = _constant_truth(stmt.test)
        reason = "inside `while` with a false constant test" if truth is False else None
        return [(stmt.body, reason), (stmt.orelse, None)]
    if isinstance(stmt, ast.For | ast.AsyncFor | ast.With | ast.AsyncWith):
        blocks: list[tuple[list[ast.stmt], str | None]] = [(stmt.body, None)]
        if isinstance(stmt, ast.For | ast.AsyncFor):
            blocks.append((stmt.orelse, None))
        return blocks
    if isinstance(stmt, ast.Try | ast.TryStar):
        return [
            (stmt.body, None),
            *((h.body, None) for h in stmt.handlers),
            (stmt.orelse, None),
            (stmt.finalbody, None),
        ]
    if isinstance(stmt, ast.Match):
        return [(case.body, None) for case in stmt.cases]
    return []


def _split(
    body: Sequence[ast.stmt], file: ParsedTestFile, blocks: Blocks, dead_reason: str | None
) -> None:
    reason = dead_reason
    for stmt in body:
        if reason is not None:
            blocks.unreachable.append((stmt, reason))
            for nested in ast.walk(stmt):
                if isinstance(nested, ast.stmt) and nested is not stmt:
                    blocks.unreachable.append((nested, reason))
            continue
        blocks.reachable.append(stmt)
        for nested_body, nested_reason in _children_blocks(stmt):
            _split(nested_body, file, blocks, nested_reason)
        ender = _never_continues(stmt, file)
        if ender is not None:
            reason = f"after `{ender}` on line {stmt.lineno}"
            if _is_skip(stmt, file):
                blocks.skip_reasons.add(reason)


def _never_continues(stmt: ast.stmt, file: ParsedTestFile) -> str | None:
    """What makes the statements after ``stmt`` unreachable, if anything."""
    if isinstance(stmt, ast.Return):
        return "return"
    if isinstance(stmt, ast.Raise):
        return "raise"
    if isinstance(stmt, ast.Continue):
        return "continue"
    if isinstance(stmt, ast.Break):
        return "break"
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        func = stmt.value.func
        resolved = file.imports.resolve(func)
        if resolved in NEVER_RETURNING_CALLS:
            return f"{dotted_name(func)}()"
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in _SELF_NAMES
            and func.attr in _SELF_NEVER_RETURNING
        ):
            return f"{func.value.id}.{func.attr}()"
    return None


def skips_unconditionally(body: Sequence[ast.stmt], file: ParsedTestFile) -> bool:
    """Whether ``body`` (a test's) always skips: a skip (``pytest.skip()``,
    ``self.skipTest()``, ``raise unittest.SkipTest``) among its own statements, before any
    statement that ends it."""
    for stmt in body:
        if _is_skip(stmt, file):
            return True
        if _never_continues(stmt, file) is not None:
            return False
    return False


def _is_skip(stmt: ast.stmt, file: ParsedTestFile) -> bool:
    """Whether ``stmt`` skips the test (a skip call, or ``raise`` of a skip exception)."""
    if isinstance(stmt, ast.Raise) and stmt.exc is not None:
        target = stmt.exc.func if isinstance(stmt.exc, ast.Call) else stmt.exc
        return file.imports.resolve(target) in _SKIP_EXCEPTIONS
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        func = stmt.value.func
        if file.imports.resolve(func) in _SKIP_CALLS:
            return True
        return (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in _SELF_NAMES
            and func.attr == "skipTest"
        )
    return False


def _constant_truth(node: ast.expr) -> bool | None:
    """The truth value of a constant test (``if False:``, ``while 0:``), else ``None``."""
    if isinstance(node, ast.Constant):
        return bool(node.value)
    return None


def _callee_name(func: ast.expr) -> str | None:
    """The last name of a callee: ``assertEqual`` for ``self.assertEqual``, ``f`` for ``f``."""
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def checked_expression(assertion: Assertion) -> ast.expr | None:
    """The truth-valued expression an assertion checks, when it checks one.

    ``assert e`` checks ``e``; ``self.assertTrue(e)`` checks ``e``; ``self.assertFalse(e)``
    checks ``not e``; ``self.assertEqual(a, b)`` checks ``a == b`` (and so on for the
    comparison methods of :data:`_UNITTEST_COMPARISONS`); ``self.assertIsNone(e)`` checks
    ``e is None``.  The expression built for a unittest method has the call's position.
    """
    node = assertion.node
    if isinstance(node, ast.Assert):
        return node.test
    if not isinstance(node, ast.Call) or (node.keywords and not node.args):
        return None
    func = node.func
    if not (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id in _SELF_NAMES
    ):
        return None
    args = node.args
    method = func.attr
    built: ast.expr | None = None
    if method in ("assertTrue", "assert_") and len(args) >= 1:
        return args[0]
    if method == "assertFalse" and len(args) >= 1:
        built = ast.UnaryOp(op=ast.Not(), operand=args[0])
    elif method in ("assertIsNone", "assertIsNotNone") and len(args) >= 1:
        op: ast.cmpop = ast.Is() if method == "assertIsNone" else ast.IsNot()
        built = ast.Compare(left=args[0], ops=[op], comparators=[ast.Constant(value=None)])
    elif method in _UNITTEST_COMPARISONS and len(args) >= 2:
        built = ast.Compare(
            left=args[0], ops=[_UNITTEST_COMPARISONS[method]()], comparators=[args[1]]
        )
    if built is None:
        return None
    return ast.fix_missing_locations(ast.copy_location(built, node))


class AssertionIndex:
    """Finds the assertions of the tests of one file (helpers analysed once each).

    Args:
        file: The parsed test file.
        helper_files: Parsed helper files by path, shared by the indexes of one audit (and
            filled as helpers are looked up); ``None`` for a fresh cache.
        imported: ``file`` is a module the tests import, not a test file: there a ``raise``
            counts as an assertion only when it raises ``AssertionError`` (code under test
            raises other errors as part of its behaviour).
    """

    def __init__(
        self,
        file: ParsedTestFile,
        helper_files: dict[Path, AssertionIndex | None] | None = None,
        *,
        imported: bool = False,
    ) -> None:
        """Index ``file`` (see the class docstring)."""
        self._file = file
        self._imported = imported
        self._helper_memo: dict[int, bool] = {}
        self._class_memo: dict[int, bool] = {}
        self._nested_names: frozenset[str] = frozenset()
        self._helper_files: dict[Path, AssertionIndex | None] = (
            {} if helper_files is None else helper_files
        )
        self._module_paths: dict[str, Path | None] = {}

    @property
    def file(self) -> ParsedTestFile:
        """The file analysed."""
        return self._file

    def reachable(self, test: CollectedTest) -> Blocks:
        """The test body split by reachability."""
        return split_reachable(test.node.body, self._file)

    def assertions(self, test: CollectedTest) -> list[Assertion]:
        """The reachable assertion sites of ``test``, in source order."""
        blocks = self.reachable(test)
        return self._in_statements(blocks.reachable, test.node, test.classes)

    def unreachable_assertions(self, test: CollectedTest) -> list[tuple[Assertion, str]]:
        """Assertion sites of ``test`` that are unreachable, each with the reason."""
        found: list[tuple[Assertion, str]] = []
        blocks = self.reachable(test)
        for stmt, reason in blocks.unreachable:
            for assertion in self._in_statements([stmt], test.node, test.classes, nested=False):
                found.append((assertion, reason))
        return found

    def has_assertion(self, function: FunctionNode, classes: Sequence[ast.ClassDef]) -> bool:
        """Whether ``function`` (a helper) contains a reachable assertion site."""
        key = id(function)
        memo = self._helper_memo.get(key)
        if memo is not None:
            return memo
        self._helper_memo[key] = False  # recursion: no assertion found through a cycle
        blocks = split_reachable(function.body, self._file)
        result = bool(self._in_statements(blocks.reachable, function, classes))
        self._helper_memo[key] = result
        return result

    def _in_statements(
        self,
        statements: Sequence[ast.stmt],
        owner: FunctionNode,
        classes: Sequence[ast.ClassDef],
        *,
        nested: bool = True,
    ) -> list[Assertion]:
        parameters = _parameter_names(owner)
        nested_with_assertions = (
            self._nested_helpers(owner, classes) if nested else frozenset[str]()
        )
        outer_nested = self._nested_names
        self._nested_names = frozenset(
            stmt.name
            for stmt in ast.walk(owner)
            if stmt is not owner and isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef)
        )
        try:
            return self._statement_assertions(
                statements, owner, classes, parameters, nested_with_assertions
            )
        finally:
            self._nested_names = outer_nested

    def _statement_assertions(
        self,
        statements: Sequence[ast.stmt],
        owner: FunctionNode,
        classes: Sequence[ast.ClassDef],
        parameters: frozenset[str],
        nested_with_assertions: frozenset[str],
    ) -> list[Assertion]:
        in_handlers = _statements_in_handlers(owner)
        found: list[Assertion] = []
        for stmt in statements:
            if isinstance(stmt, ast.Assert):
                found.append(Assertion(stmt, "assert", stmt.lineno))
                continue
            if (
                isinstance(stmt, ast.Raise)
                and stmt.exc is not None
                and id(stmt) not in in_handlers
                and not _is_skip(stmt, self._file)
                and (not self._imported or self._raises_assertion_error(stmt.exc))
            ):
                found.append(Assertion(stmt, "raise", stmt.lineno))
                continue
            if isinstance(stmt, ast.With | ast.AsyncWith):
                for item in stmt.items:
                    if (
                        isinstance(item.context_expr, ast.Name)
                        and item.context_expr.id in parameters
                    ):
                        found.append(Assertion(item.context_expr, "with", stmt.lineno))
            for part in own_expressions(stmt):
                found.extend(self._in_expression(part, classes, nested_with_assertions))
        found.sort(key=lambda a: (a.line, getattr(a.node, "col_offset", 0)))
        return found

    def _in_expression(
        self,
        node: ast.AST,
        classes: Sequence[ast.ClassDef],
        nested_with_assertions: frozenset[str],
    ) -> Iterator[Assertion]:
        counted: set[int] = set()  # callees of calls already counted as assertion calls
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                if self._is_assertion_call(sub, classes, nested_with_assertions):
                    counted.add(id(sub.func))
                    yield Assertion(sub, "call", sub.lineno)
                for argument in (*sub.args, *(k.value for k in sub.keywords)):
                    if self._is_asserting_class(argument):
                        counted.add(id(argument))
                        yield Assertion(argument, "helper", argument.lineno)
            elif (
                isinstance(sub, ast.Name | ast.Attribute)
                and isinstance(sub.ctx, ast.Load)
                and id(sub) not in counted
                and self._is_helper_reference(sub, classes, nested_with_assertions)
            ):
                # A helper with an assertion, called or passed on (a callback).
                yield Assertion(sub, "helper", sub.lineno)

    def _is_assertion_call(
        self,
        call: ast.Call,
        classes: Sequence[ast.ClassDef],
        nested_with_assertions: frozenset[str],
    ) -> bool:
        func = call.func
        resolved = self._file.imports.resolve(func) or ""
        if resolved in ASSERTION_CALLS or resolved.startswith(_ASSERTION_LIBRARIES):
            return True
        if resolved.startswith("playwright.") and resolved.endswith(".expect"):
            return True
        name = _callee_name(func)
        if name is None:
            return False
        if name.lower().startswith("assert") or _CHECKER_NAME.match(name) is not None:
            # A name says nothing about code that can be read: such a callee counts (as a
            # helper reference) only when its own code has an assertion.
            return not self._is_readable_callee(func, classes, nested_with_assertions)
        return (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in _SELF_NAMES
            and func.attr == "fail"
        )

    def _is_readable_callee(
        self,
        func: ast.expr,
        classes: Sequence[ast.ClassDef],
        nested_with_assertions: frozenset[str],
    ) -> bool:
        """Whether ``func`` names a function whose code the analysis reads (see
        :meth:`_is_helper_reference`)."""
        imports = self._file.imports
        if isinstance(func, ast.Name):
            name = func.id
            if name in nested_with_assertions or name in self._nested_names:
                return True
            if name in self._file.functions and name not in imports.names:
                return True
            bound = imports.names.get(name)
            return bound is not None and self._imported_function(bound) is not None
        if not isinstance(func, ast.Attribute):
            return False
        if self._method_reference(func, classes) is not None:
            return True
        resolved = imports.resolve(func)
        return resolved is not None and self._imported_function(resolved) is not None

    def _is_asserting_class(self, node: ast.expr) -> bool:
        """Whether ``node`` names a same-file class with a method that has an assertion."""
        if not isinstance(node, ast.Name) or node.id in self._file.imports.names:
            return False
        cls = self._file.classes.get(node.id)
        if cls is None:
            return False
        key = id(cls)
        memo = self._class_memo.get(key)
        if memo is None:
            self._class_memo[key] = False  # recursion: nothing found through a cycle
            memo = any(
                self.has_assertion(method, (cls,)) for method in self._file.methods_of(cls).values()
            )
            self._class_memo[key] = memo
        return memo

    def _method_reference(
        self, node: ast.Attribute, classes: Sequence[ast.ClassDef]
    ) -> tuple[FunctionNode, tuple[ast.ClassDef, ...]] | None:
        """The same-file method that ``self.m``/``cls.m``, ``super().m`` or ``Base.m``
        names, with the classes to read it in."""
        value = node.value
        if isinstance(value, ast.Name) and value.id in _SELF_NAMES:
            if not classes:
                return None
            method = self._file.methods_of(classes[-1]).get(node.attr)
            return (method, tuple(classes)) if method is not None else None
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "super"
            and "super" not in self._file.imports.names
        ):
            if not classes:
                return None
            for base in classes[-1].bases:
                if isinstance(base, ast.Name) and base.id in self._file.classes:
                    owner = self._file.classes[base.id]
                    method = self._file.methods_of(owner).get(node.attr)
                    if method is not None:
                        return method, (*classes[:-1], owner)
            return None
        if (
            isinstance(value, ast.Name)
            and value.id in self._file.classes
            and value.id not in self._file.imports.names
        ):
            owner = self._file.classes[value.id]
            method = self._file.methods_of(owner).get(node.attr)
            return (method, (owner,)) if method is not None else None
        return None

    def _is_helper_reference(
        self,
        node: ast.Name | ast.Attribute,
        classes: Sequence[ast.ClassDef],
        nested_with_assertions: frozenset[str],
    ) -> bool:
        imports = self._file.imports
        if isinstance(node, ast.Name):
            name = node.id
            if name in nested_with_assertions:
                return True
            helper = self._file.functions.get(name)
            if helper is not None and name not in imports.names:
                return self.has_assertion(helper, ())
            bound = imports.names.get(name)
            return bound is not None and self._imported_has_assertion(bound)
        method = self._method_reference(node, classes)
        if method is not None:
            return self.has_assertion(*method)
        resolved = imports.resolve(node)
        return resolved is not None and self._imported_has_assertion(resolved)

    def _imported_function(self, dotted: str) -> tuple[AssertionIndex, FunctionNode] | None:
        """The imported function ``dotted`` (``helpers.verify_total``), when it is defined in
        a local Python file, with the index of that file."""
        module, _, name = dotted.rpartition(".")
        if not module or module.split(".")[0] in _FRAMEWORK_MODULES:
            return None
        index = self._helper_index(module)
        if index is None:
            return None
        function = index.file.functions.get(name)
        if function is None or name in index.file.imports.names:
            return None
        return index, function

    def _imported_has_assertion(self, dotted: str) -> bool:
        """Whether the imported function ``dotted`` is defined in a local Python file and
        contains an assertion."""
        found = self._imported_function(dotted)
        return found is not None and found[0].has_assertion(found[1], ())

    def _helper_index(self, module: str) -> AssertionIndex | None:
        path = self._locate(module)
        if path is None:
            return None
        if path not in self._helper_files:
            self._helper_files[path] = None  # a cycle of imports finds nothing more
            try:
                parsed = parse_test_file(str(path), read_python_source(path))
            except (OSError, SyntaxError, ValueError, UnicodeDecodeError, RecursionError):
                return None
            self._helper_files[path] = AssertionIndex(parsed, self._helper_files, imported=True)
        return self._helper_files[path]

    def _raises_assertion_error(self, exc: ast.expr) -> bool:
        target = exc.func if isinstance(exc, ast.Call) else exc
        return (
            isinstance(target, ast.Name)
            and target.id == "AssertionError"
            and target.id not in self._file.imports.names
        ) or self._file.imports.resolve(target) == "builtins.AssertionError"

    def _locate(self, module: str) -> Path | None:
        """The file of ``module`` next to the test file or in a directory above it, up to the
        project root (the first directory with a project marker file)."""
        if module in self._module_paths:
            return self._module_paths[module]
        found: Path | None = None
        own = Path(self._file.path)
        if own.is_file():
            parts = module.split(".")
            start = own.resolve().parent
            for base in (start, *start.parents):
                for candidate in (
                    base.joinpath(*parts).with_suffix(".py"),
                    base.joinpath(*parts, "__init__.py"),
                ):
                    if candidate.is_file() and candidate.resolve() != own.resolve():
                        found = candidate.resolve()
                        break
                if found is not None or any((base / m).is_file() for m in _PROJECT_MARKERS):
                    break
        self._module_paths[module] = found
        return found

    def _nested_helpers(
        self, owner: FunctionNode, classes: Sequence[ast.ClassDef]
    ) -> frozenset[str]:
        """Names of functions defined directly in ``owner``'s body that contain an assertion."""
        names = set()
        for stmt in ast.walk(owner):
            if (
                stmt is not owner
                and isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef)
                and self.has_assertion(stmt, classes)
            ):
                names.add(stmt.name)
        return frozenset(names)


def _statements_in_handlers(owner: FunctionNode) -> set[int]:
    """Ids of the statements inside the ``except`` handlers of ``owner`` (not in nested
    functions or classes): a ``raise`` there translates or re-raises an error."""
    found: set[int] = set()
    pending: list[ast.AST] = list(owner.body)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Lambda):
            continue
        if isinstance(node, ast.ExceptHandler):
            found.update(id(n) for n in ast.walk(node) if isinstance(n, ast.stmt))
            continue
        pending.extend(ast.iter_child_nodes(node))
    return found


def _parameter_names(function: FunctionNode) -> frozenset[str]:
    args = function.args
    every = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    if args.vararg is not None:
        every.append(args.vararg)
    if args.kwarg is not None:
        every.append(args.kwarg)
    return frozenset(a.arg for a in every if a.arg not in _SELF_NAMES)
