"""Which values of a test come from mocks, and which calls run production code (ADR 0022 §4).

A test is *proven* over-mocked when it makes or patches a mock, has an assertion, runs no
production code at all, and every assertion reads only *inert* values: mock values, literals,
locals and module-level names bound only to literals, unshadowed builtins, and names from the
test frameworks (pytest, unittest, mock, hypothesis).  A parameter (a fixture may be a
production object), ``self``, any other imported name (``shop.RATE`` reads production state),
a test-file function or class, and any name the analysis does not know are not inert.
Production code runs at a call that is not a mock, stand-in, factory or patcher, unless it is
a builtin, framework function or test-case assertion method whose arguments are all inert
(``sorted(key=shop.rank)`` and ``assertRaises(E, shop.process, order)`` run it), and at an
``import`` of a non-framework module in the test body.  Nothing a proven test checks can then
depend on the code under test.  The analysis is flow-insensitive and conservative: anything
it cannot classify counts as production code, which can only prevent a finding.

* **Mock factories**: ``Mock``, ``MagicMock``, ``AsyncMock``, ``NonCallableMock``,
  ``NonCallableMagicMock``, ``PropertyMock`` and ``create_autospec`` from ``unittest.mock`` or
  the ``mock`` package, and the same names on pytest-mock's ``mocker`` fixture, plus
  ``mocker.stub``.  A mock made with ``wraps=``, or with a ``side_effect`` that is not an
  exception (it may be a production function), runs production code when called.
* **Patchers**: ``patch(...)``, ``patch.object(...)`` (decorators, ``with``, and ``.start()``),
  ``mocker.patch(...)`` and ``mocker.patch.object(...)``, and ``monkeypatch.setattr(...)``.
  Their targets are *stand-ins*: calling ``shop.cart.total`` after ``patch("shop.cart.total")``
  runs no production code.  Not when the patcher runs production code itself: given
  ``wraps=``, a ``side_effect`` that is not an exception, or a replacement (``new=``, the
  positional one, ``monkeypatch.setattr``'s value) that is not a mock, a constant or a
  function or class of the test file.  ``mocker.spy`` wraps the real function and is
  production code.  A name bound by a module-level ``from shop.cart import total`` is not a
  stand-in of ``patch("shop.cart.total")``: it still refers to the real function.
* **Mock values**: names bound to the above (``m = Mock()``, ``with patch(...) as m``,
  parameters injected by ``@patch`` decorators), and attributes, calls and items of mock
  values.  A name also bound to anything else is not a mock value.
"""

from __future__ import annotations

import ast
import builtins
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Final

from custodes.testaudit.assertions import Assertion, Blocks, own_expressions
from custodes.testaudit.discovery import CollectedTest, ParsedTestFile, dotted_name

__all__ = ["MockAnalyser", "MockAnalysis", "analyse_mocks"]

_MOCK_MODULES: Final = ("unittest.mock", "mock")
_FACTORIES: Final = frozenset(
    {
        "Mock",
        "MagicMock",
        "AsyncMock",
        "NonCallableMock",
        "NonCallableMagicMock",
        "PropertyMock",
        "create_autospec",
    }
)
_FRAMEWORK_ROOTS: Final = ("pytest", "unittest", "mock", "hypothesis")
_PYTEST_FIXTURES: Final = frozenset(
    {
        "mocker",
        "monkeypatch",
        "capsys",
        "capfd",
        "capsysbinary",
        "capfdbinary",
        "caplog",
        "tmp_path",
        "tmpdir",
        "tmp_path_factory",
        "recwarn",
        "request",
        "pytestconfig",
    }
)
"""pytest's own fixtures: objects of the test framework, not production code."""
_BUILTINS: Final = frozenset(name for name in dir(builtins) if not name.startswith("_"))
_EXCEPTION_SUFFIXES: Final = ("Error", "Exception", "Exit", "Interrupt", "Warning")


@dataclass(frozen=True)
class MockAnalysis:
    """What :func:`analyse_mocks` found in one test.

    Attributes:
        uses_mocks: The test makes or patches at least one mock.
        patched: Dotted names of the targets the test patches (``shop.cart.total``).
        production_calls: Lines of calls that may run production code.
        stand_in_calls: Dotted names of patched targets the test calls itself.
        mock_only_assertions: Whether every assertion reads only mock values, literals,
            builtins and module-level names.
    """

    uses_mocks: bool
    patched: tuple[str, ...]
    production_calls: tuple[int, ...]
    stand_in_calls: tuple[str, ...]
    mock_only_assertions: bool

    @property
    def proven_over_mocked(self) -> bool:
        """The test uses mocks, calls no production code and checks only mock values."""
        return self.uses_mocks and not self.production_calls and self.mock_only_assertions


def analyse_mocks(
    file: ParsedTestFile,
    test: CollectedTest,
    blocks: Blocks,
    assertions: Sequence[Assertion],
) -> MockAnalysis:
    """Classify the values and calls of ``test`` (see the module docstring)."""
    return MockAnalyser(file, test, blocks).analyse(assertions)


class MockAnalyser:
    """The mock values and stand-ins of one test (bound once, when it is created)."""

    def __init__(self, file: ParsedTestFile, test: CollectedTest, blocks: Blocks) -> None:
        self.file = file
        self.test = test
        self.blocks = blocks
        self.imports = file.imports
        self.mock_names: set[str] = set()
        self.other_names: set[str] = set()
        self.patched: list[str] = []
        self.patcher_names: set[str] = set()
        self.uses_mocks = False
        self.parameters = _parameters(test.node)
        self.module_names = set(file.functions) | set(file.classes) | _module_assigned(file)
        self._collect_bindings()

    # -- classification of callees and values -------------------------------------------

    def _mock_attribute(self, func: ast.expr) -> str | None:
        """``Mock`` for ``unittest.mock.Mock``/``mock.Mock``/``mocker.Mock`` (``patch.object``
        for ``mock.patch.object``), else ``None``."""
        resolved = self.imports.resolve(func)
        if resolved is not None:
            for module in _MOCK_MODULES:
                if resolved.startswith(module + "."):
                    return resolved.removeprefix(module + ".")
        name = dotted_name(func)
        if name is not None and name.startswith("mocker.") and "mocker" in self.parameters:
            return name.removeprefix("mocker.")
        return None

    def _is_mocker_call(self, call: ast.Call) -> bool:
        name = dotted_name(call.func)
        return name is not None and name.startswith("mocker.") and "mocker" in self.parameters

    def _is_factory_call(self, node: ast.expr) -> bool:
        if not isinstance(node, ast.Call):
            return False
        name = self._mock_attribute(node.func)
        if name is None or not (name in _FACTORIES or name == "stub"):
            return False
        return not self._wraps_production(node)

    def _wraps_production(self, call: ast.Call) -> bool:
        for keyword in call.keywords:
            if keyword.arg == "wraps":
                return True
            if keyword.arg == "side_effect" and not self._is_exception_value(keyword.value):
                return True
        return False

    def _is_exception_value(self, node: ast.expr) -> bool:
        target = node.func if isinstance(node, ast.Call) else node
        name = dotted_name(target)
        if name is None:
            return isinstance(node, ast.Constant | ast.List | ast.Tuple) and not any(
                isinstance(n, ast.Name) for n in ast.walk(node)
            )
        last = name.rpartition(".")[2]
        return last.endswith(_EXCEPTION_SUFFIXES)

    def _patch_target(self, call: ast.Call) -> str | None:
        """The dotted target of a patcher call (``None`` if it is not one, or is unknown)."""
        func = call.func
        name = self._mock_attribute(func)
        monkey = dotted_name(func) == "monkeypatch.setattr"
        if name == "patch" or (name is None and monkey):
            if call.args and isinstance(call.args[0], ast.Constant):
                value = call.args[0].value
                return value if isinstance(value, str) else None
            if monkey and len(call.args) >= 2:
                return self._object_attribute(call.args[0], call.args[1])
            return None
        if name == "patch.object" and len(call.args) >= 2:
            return self._object_attribute(call.args[0], call.args[1])
        return None

    def _object_attribute(self, owner: ast.expr, attribute: ast.expr) -> str | None:
        if not (isinstance(attribute, ast.Constant) and isinstance(attribute.value, str)):
            return None
        base = self.imports.resolve(owner) or dotted_name(owner)
        return f"{base}.{attribute.value}" if base is not None else None

    def _is_patcher(self, node: ast.expr) -> bool:
        if not isinstance(node, ast.Call):
            return False
        name = self._mock_attribute(node.func)
        return name in ("patch", "patch.object", "patch.multiple", "patch.dict") or (
            dotted_name(node.func) == "monkeypatch.setattr"
        )

    def _patch_runs_production(self, call: ast.Call) -> bool:
        """Whether calling a patcher's target still runs production code: a spy (``wraps=``,
        a ``side_effect`` that is not an exception) or a replacement that is not inert."""
        if self._wraps_production(call):
            return True
        replacement = self._patch_replacement(call)
        return replacement is not None and not self._inert_replacement(replacement)

    def _patch_replacement(self, call: ast.Call) -> ast.expr | None:
        """The replacement a patcher is given (``new=``, positional), if any."""
        for keyword in call.keywords:
            if keyword.arg == "new":
                return keyword.value
        if dotted_name(call.func) == "monkeypatch.setattr":
            if call.args and isinstance(call.args[0], ast.Constant):
                return call.args[1] if len(call.args) >= 2 else None
            return call.args[2] if len(call.args) >= 3 else None
        position = 2 if self._mock_attribute(call.func) == "patch.object" else 1
        return call.args[position] if len(call.args) > position else None

    def _inert_replacement(self, node: ast.expr) -> bool:
        """A replacement that runs no production code: a mock, a constant, a function or class
        of the test file."""
        if isinstance(node, ast.Constant) or self._is_factory_call(node):
            return True
        return (
            isinstance(node, ast.Name)
            and node.id in (set(self.file.functions) | set(self.file.classes))
            and node.id not in self.imports.names
        )

    def _patch_replacement_given(self, call: ast.Call) -> bool:
        """Whether a patcher is given the replacement (then it injects no mock argument)."""
        name = self._mock_attribute(call.func)
        positional = 3 if name == "patch.object" else 2
        return len(call.args) >= positional or any(k.arg == "new" for k in call.keywords)

    def is_mock_value(self, node: ast.expr) -> bool:
        """Whether ``node`` evaluates to a mock (or a value read from one)."""
        while isinstance(node, ast.Attribute | ast.Subscript | ast.Call):
            if isinstance(node, ast.Call):
                if self._is_factory_call(node) or self._is_stand_in(node.func):
                    return True
                node = node.func
            else:
                node = node.value
        return isinstance(node, ast.Name) and node.id in self.mock_names - self.other_names

    def _is_stand_in(self, func: ast.expr) -> bool:
        if (
            isinstance(func, ast.Name)
            and func.id in self.imports.names
            and not self._imported_in_test(func.id)
        ):
            # `from shop.cart import total` bound the real function before any patch ran; a
            # patch of `shop.cart.total` replaces the module attribute, not this name.
            return False
        resolved = self.imports.resolve(func) or dotted_name(func)
        return resolved is not None and resolved in self.patched

    def _imported_in_test(self, name: str) -> bool:
        """Whether the test function itself imports ``name`` (it may do so under a patch)."""
        return any(
            isinstance(node, ast.Import | ast.ImportFrom)
            and any((alias.asname or alias.name.split(".")[0]) == name for alias in node.names)
            for node in ast.walk(self.test.node)
        )

    # -- bindings -----------------------------------------------------------------------

    def _parts(self) -> Iterator[ast.AST]:
        """Every node the reachable statements evaluate themselves (not nested blocks)."""
        for stmt in self.blocks.reachable:
            for part in own_expressions(stmt):
                yield from ast.walk(part)

    def _collect_bindings(self) -> None:
        for decorator in self.test.node.decorator_list:
            if isinstance(decorator, ast.Call) and self._is_patcher(decorator):
                self.uses_mocks = True
                target = self._patch_target(decorator)
                if target is not None and not self._patch_runs_production(decorator):
                    self.patched.append(target)
        self.mock_names.update(self._injected_mock_parameters())
        for node in self._parts():
            self._note_call(node)
        for stmt in self.blocks.reachable:
            self._bind(stmt)

    def _injected_mock_parameters(self) -> list[str]:
        """Parameters filled by ``@patch`` decorators without a replacement (bottom-up)."""
        positional = [a.arg for a in [*self.test.node.args.posonlyargs, *self.test.node.args.args]]
        if positional and positional[0] in ("self", "cls"):
            positional = positional[1:]
        count = sum(
            1
            for d in self.test.node.decorator_list
            if isinstance(d, ast.Call)
            and self._mock_attribute(d.func) in ("patch", "patch.object")
            and not self._patch_replacement_given(d)
        )
        return positional[:count]

    def _note_call(self, node: ast.AST) -> None:
        if isinstance(node, ast.Call) and self._is_patcher(node):
            self.uses_mocks = True
            target = self._patch_target(node)
            if target is not None and not self._patch_runs_production(node):
                self.patched.append(target)
        elif isinstance(node, ast.Call) and self._is_factory_call(node):
            self.uses_mocks = True

    def _bind(self, node: ast.stmt) -> None:
        if isinstance(node, ast.With | ast.AsyncWith):
            for item in node.items:
                if isinstance(item.optional_vars, ast.Name):
                    if self._is_patcher(item.context_expr):
                        self.mock_names.add(item.optional_vars.id)
                    else:
                        self.other_names.add(item.optional_vars.id)
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            value = node.value
            for target in targets:
                for name in _assigned_names(target):
                    if (
                        isinstance(value, ast.Call)
                        and self._is_patcher(value)
                        and not self._is_mocker_call(value)
                    ):
                        self.patcher_names.add(name)
                    elif value is not None and self._binds_mock(value):
                        self.mock_names.add(name)
                    else:
                        self.other_names.add(name)
        elif isinstance(node, ast.For | ast.AsyncFor | ast.AugAssign | ast.NamedExpr):
            target = node.target
            for name in _assigned_names(target):
                self.other_names.add(name)

    def _binds_mock(self, value: ast.expr) -> bool:
        """Whether ``name = value`` binds a mock (``mocker.patch(...)`` returns one;
        ``patch(...)`` returns a patcher whose ``.start()`` does)."""
        if self._is_factory_call(value):
            return True
        if isinstance(value, ast.Call) and self._is_patcher(value):
            return self._is_mocker_call(value)
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and value.func.attr == "start"
        ):
            owner = value.func.value
            if isinstance(owner, ast.Call) and self._is_patcher(owner):
                return True
            if isinstance(owner, ast.Name) and owner.id in self.patcher_names:
                return True
        return self.is_mock_value(value)

    # -- production calls ---------------------------------------------------------------

    def _production_calls(self) -> Iterator[ast.Call]:
        for node in self._parts():
            if isinstance(node, ast.Call) and self._runs_production(node):
                yield node

    def _runs_production(self, call: ast.Call) -> bool:
        """Whether ``call`` may run production code.

        A mock, a stand-in, a mock factory or a patcher runs none.  A builtin, a framework
        function or a test-case method runs none itself, but runs what it is given
        (``sorted(key=shop.rank)``, ``assertRaises(E, shop.process, order)``, ``len(cart)``),
        so it counts as production code unless every argument is inert.
        """
        func = call.func
        if self._is_factory_call(call) or self._is_patcher(call) or self._is_stand_in(func):
            return False
        if self.is_mock_value(func):
            return False
        if self._callee_runs_production(func):
            return True
        return not all(self._inert(argument) for argument in _arguments(call))

    def _callee_runs_production(self, func: ast.expr) -> bool:
        """Whether calling ``func`` (not a mock, stand-in, factory or patcher) runs production
        code before its arguments are considered."""
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Constant):
            return False  # "text".upper()
        name = dotted_name(func)
        if name is None:
            return True
        root = name.split(".")[0]
        if root in ("self", "cls"):
            last = name.rpartition(".")[2]
            return "." in name.removeprefix(root + ".") or not last.startswith(
                ("assert", "fail", "skipTest", "subTest")
            )
        if root in _PYTEST_FIXTURES and root in self.parameters:
            return name == "mocker.spy" or name.startswith("mocker.spy.")
        resolved = self.imports.resolve(func)
        if resolved is not None:
            return not _is_framework_name(resolved)
        return not self._is_builtin(name)

    def _is_builtin(self, name: str) -> bool:
        """Whether ``name`` is an unshadowed builtin (``len``, not a local or import ``len``)."""
        return (
            name in _BUILTINS
            and name not in self.module_names
            and name not in self.imports.names
            and name not in self.parameters
            and name not in self.other_names
            and name not in self.mock_names
        )

    def _import_lines(self) -> Iterator[int]:
        """Lines of reachable ``import`` statements that may run production code (importing a
        module runs it)."""
        for stmt in self.blocks.reachable:
            if isinstance(stmt, ast.Import):
                modules = [alias.name for alias in stmt.names]
            elif isinstance(stmt, ast.ImportFrom):
                modules = [stmt.module or ""] if stmt.level == 0 else [""]
            else:
                continue
            if not all(module and _is_framework_name(module) for module in modules):
                yield stmt.lineno

    # -- inert values -------------------------------------------------------------------

    def _inert(self, node: ast.AST) -> bool:
        """Whether evaluating ``node`` reads only mock values, literals, unshadowed builtins
        and framework names, and runs no production code.

        Conservative: a parameter, ``self``, a name imported from a non-framework module, a
        module-level name not bound to a literal, an attribute of anything but a mock, and any
        name this analysis does not know are not inert.
        """
        if isinstance(node, ast.Constant):
            return True
        if isinstance(node, ast.Name):
            return self._inert_name(node.id)
        if isinstance(node, ast.Attribute | ast.Subscript) and self.is_mock_value(node):
            return True
        if isinstance(node, ast.Attribute):
            if self._is_stand_in(node) or isinstance(node.value, ast.Constant):
                return True
            resolved = self.imports.resolve(node)
            return resolved is not None and _is_framework_name(resolved)
        if isinstance(node, ast.Call):
            if self._runs_production(node):
                return False
            if (
                self._is_factory_call(node)
                or self._is_stand_in(node.func)
                or self.is_mock_value(node)
            ):
                return True
            return self._inert_callee(node.func) and all(
                self._inert(argument) for argument in _arguments(node)
            )
        return all(self._inert(child) for child in ast.iter_child_nodes(node))

    def _inert_callee(self, func: ast.expr) -> bool:
        """Whether the value a non-production call returns depends only on its arguments: a
        builtin, a framework function, a method of a literal or a test-case assertion method
        (not a pytest fixture's method, whose value may come from production code)."""
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Constant):
            return True
        name = dotted_name(func)
        if name is None:
            return False
        root = name.split(".")[0]
        if root in ("self", "cls"):
            return True
        resolved = self.imports.resolve(func)
        if resolved is not None:
            return _is_framework_name(resolved)
        return self._is_builtin(name)

    def _inert_name(self, name: str) -> bool:
        if name in self.mock_names - self.other_names:
            return True
        if name in self.parameters or name in ("self", "cls"):
            return False
        if name in self.other_names:
            return name not in self.mock_names and self._literal_local(name)
        if name in self.imports.names:
            return _is_framework_name(self.imports.names[name])
        if name in self.module_names:
            return self._literal_module_value(name)
        return name in _BUILTINS

    def _literal_module_value(self, name: str) -> bool:
        """Whether the module-level ``name`` is bound only by assignments of literals
        (``EXPECTED = 5``), not by a ``def``, ``class``, loop or computed value."""
        found = False
        for stmt in self.file.tree.body:
            if isinstance(stmt, ast.Assign | ast.AnnAssign):
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                if any(name in _assigned_names(t) for t in targets):
                    found = True
                    if stmt.value is None or any(
                        isinstance(n, ast.Name | ast.Call) for n in ast.walk(stmt.value)
                    ):
                        return False
            elif isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                if stmt.name == name:
                    return False
            elif isinstance(stmt, ast.For | ast.AsyncFor | ast.AugAssign | ast.With) and any(
                isinstance(n, ast.Name) and n.id == name for n in ast.walk(stmt)
            ):
                return False
        return found

    # -- assertions ---------------------------------------------------------------------

    def _assertion_is_mock_only(self, assertion: Assertion) -> bool:
        node = assertion.node
        if assertion.how in ("helper", "with", "raise"):
            return False
        reads: list[ast.expr] = []
        if isinstance(node, ast.Assert):
            reads = [node.test] + ([node.msg] if node.msg is not None else [])
        elif isinstance(node, ast.Call):
            func = node.func
            if self.is_mock_value(func):
                reads = [*node.args, *(k.value for k in node.keywords)]
            elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                if func.value.id in ("self", "cls") or self.imports.resolve(func) is not None:
                    reads = [*node.args, *(k.value for k in node.keywords)]
                else:
                    return False
            else:
                return False
        else:
            return False
        return all(self._reads_only_mocks(expr) for expr in reads)

    def _reads_only_mocks(self, expr: ast.expr) -> bool:
        return self._inert(expr)

    def _literal_local(self, name: str) -> bool:
        """Whether the local ``name`` is bound, and only to literals (``expected = 5``)."""
        found = False
        for node in [*self.blocks.reachable, *self._parts()]:
            if isinstance(node, ast.Assign) and any(
                name in _assigned_names(t) for t in node.targets
            ):
                found = True
                if any(isinstance(n, ast.Name | ast.Call) for n in ast.walk(node.value)):
                    return False
            elif isinstance(node, ast.For | ast.AsyncFor | ast.AugAssign | ast.NamedExpr):
                if name in _assigned_names(node.target):
                    return False
            elif (isinstance(node, ast.AnnAssign) and name in _assigned_names(node.target)) or (
                isinstance(node, ast.With | ast.AsyncWith)
                and any(
                    name in _assigned_names(item.optional_vars)
                    for item in node.items
                    if item.optional_vars is not None
                )
            ):
                return False
        return found

    def analyse(self, assertions: Sequence[Assertion]) -> MockAnalysis:
        """Production calls, stand-in calls and whether ``assertions`` read only mocks."""
        production = sorted(
            {*(call.lineno for call in self._production_calls()), *self._import_lines()}
        )
        stand_ins = sorted(
            {
                self.imports.resolve(call.func) or dotted_name(call.func) or ""
                for call in self._parts()
                if isinstance(call, ast.Call) and self._is_stand_in(call.func)
            }
        )
        mock_only = bool(assertions) and all(self._assertion_is_mock_only(a) for a in assertions)
        return MockAnalysis(
            uses_mocks=self.uses_mocks,
            patched=tuple(dict.fromkeys(self.patched)),
            production_calls=tuple(production),
            stand_in_calls=tuple(s for s in stand_ins if s),
            mock_only_assertions=mock_only,
        )


def _is_scope(stmt: ast.stmt) -> bool:
    return isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)


def _assigned_names(target: ast.expr) -> list[str]:
    """Names an assignment target binds (``a``, ``a, *b``; not ``a`` in ``a.x = ...``)."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Tuple | ast.List):
        return [name for element in target.elts for name in _assigned_names(element)]
    if isinstance(target, ast.Starred):
        return _assigned_names(target.value)
    return []


def _arguments(call: ast.Call) -> list[ast.expr]:
    return [*call.args, *(keyword.value for keyword in call.keywords)]


def _is_framework_name(dotted: str) -> bool:
    """Whether the imported ``dotted`` name belongs to a test framework or a mock helper."""
    return dotted.split(".")[0] in _FRAMEWORK_ROOTS


def _parameters(function: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[str]:
    args = function.args
    every = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    every.extend(a for a in (args.vararg, args.kwarg) if a is not None)
    return frozenset(a.arg for a in every)


def _module_assigned(file: ParsedTestFile) -> set[str]:
    names: set[str] = set()
    for stmt in file.tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                names.update(_assigned_names(target))
        elif isinstance(stmt, ast.AnnAssign):
            names.update(_assigned_names(stmt.target))
    return names
