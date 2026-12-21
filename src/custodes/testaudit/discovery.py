"""Which functions of a test file are tests, read from its AST (ADR 0022 §2).

pytest's default collection rules, applied statically (nothing is imported):

* module-level functions whose name starts with ``test``;
* in a class whose name starts with ``Test`` and that defines no ``__init__``: its methods
  whose name starts with ``test``, and its nested ``Test*`` classes in turn;
* in a subclass of ``unittest.TestCase`` (any base whose imported name ends in ``TestCase``,
  such as ``django.test.TestCase``, or a class of the same file that is one), whatever its
  name: its methods whose name starts with ``test``.

Not tests: functions decorated with ``pytest.fixture``, a function or class whose
``__test__`` attribute is set to ``False`` after it (``helper.__test__ = False``), every
function of a module or class that sets ``__test__ = False``, and a name bound again later
by anything (``test_x = None`` in a subclass turns an inherited test off): pytest sees only
the last binding of each name.  Definitions inside module-level ``if``, ``try`` and ``with``
blocks count (all branches are read; where two define the same name, the later one in the
file is taken).  ``async def`` tests are tests like the others.

:class:`ImportTable` records what each name of the file is bound to by its ``import``
statements (anywhere in the file), so that ``raises``, ``pytest.raises`` and ``pt.raises``
after ``import pytest as pt`` are all recognised as ``pytest.raises``.

**Files.**  :func:`python_files` walks directories in sorted order, skipping hidden
directories, ``__pycache__``, ``site-packages`` and virtual environments (a directory with
a ``pyvenv.cfg``); :func:`is_test_file` is pytest's default file pattern (``test_*.py`` and
``*_test.py``); :func:`read_python_source` decodes a file as Python does (PEP 263).
"""

from __future__ import annotations

import ast
import io
import os
import tokenize
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, TypeAlias

__all__ = [
    "CollectedTest",
    "FunctionNode",
    "ImportTable",
    "ParsedTestFile",
    "dotted_name",
    "is_test_file",
    "module_statements",
    "package_of",
    "parse_test_file",
    "python_files",
    "read_python_source",
]

_SKIPPED_DIRECTORIES = frozenset({"__pycache__", "site-packages", "node_modules"})


def is_test_file(path: Path) -> bool:
    """Whether pytest collects ``path`` by default (``test_*.py`` or ``*_test.py``)."""
    name = path.name
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def python_files(root: Path, on_error: Callable[[str, str], None]) -> list[Path]:
    """Every ``.py`` file under the directory ``root``, sorted by path below ``root``.

    Hidden directories, ``__pycache__``, ``site-packages``, ``node_modules`` and virtual
    environments are skipped.  ``on_error(path, message)`` is called for a directory that
    cannot be read.
    """

    def unreadable(exc: OSError) -> None:
        where = exc.filename if exc.filename is not None else str(root)
        on_error(str(where), f"cannot read directory `{where}`: {exc.strerror}")

    found: list[Path] = []
    for directory, subdirectories, names in os.walk(root, onerror=unreadable):
        subdirectories[:] = sorted(
            d
            for d in subdirectories
            if not d.startswith(".")
            and d not in _SKIPPED_DIRECTORIES
            and not os.path.exists(os.path.join(directory, d, "pyvenv.cfg"))
        )
        found.extend(Path(directory) / name for name in names if name.endswith(".py"))
    return sorted(found, key=lambda file: file.relative_to(root).parts)


def read_python_source(path: Path) -> str:
    """The text of a Python file, decoded as Python decodes it (BOM, coding cookie, UTF-8).

    Raises:
        OSError: if the file cannot be read.
        SyntaxError: for an unknown or wrong encoding (as Python reports it).
        UnicodeDecodeError: for bytes the declared encoding cannot decode.
    """
    data = path.read_bytes()
    encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
    text = data.decode(encoding)
    return text.removeprefix("\ufeff")


FunctionNode: TypeAlias = ast.FunctionDef | ast.AsyncFunctionDef
"""A ``def`` or ``async def``."""

_FIXTURE_DECORATORS = frozenset({"pytest.fixture", "pytest.yield_fixture"})


def dotted_name(node: ast.expr) -> str | None:
    """``a.b.c`` for a ``Name``/``Attribute`` chain, ``None`` for anything else.

    >>> dotted_name(ast.parse("pytest.mark.skip", mode="eval").body)
    'pytest.mark.skip'
    """
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


@dataclass(frozen=True)
class ImportTable:
    """What each local name of a module is bound to by its imports.

    Attributes:
        names: Local name -> the dotted name it stands for (``patch`` ->
            ``unittest.mock.patch``; ``np`` -> ``numpy``; ``a`` -> ``a`` after ``import a.b``).
        star_modules: Modules imported with ``from m import *``.
        bindings: Local name -> every dotted name an import binds it to, in source order
            (``price`` -> ``("shop.v1.price", "shop.v2.price")`` when two tests import
            different ``price`` functions); :attr:`names` keeps the last of each.
    """

    names: Mapping[str, str] = field(default_factory=dict)
    star_modules: tuple[str, ...] = ()
    bindings: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    @classmethod
    def of(cls, tree: ast.Module, *, package: str | None = None) -> ImportTable:
        """Every ``import`` and ``from ... import`` of ``tree`` (also inside functions).

        Later bindings of a name win, in source order.  Relative imports are resolved
        against ``package`` (the module's own package, :func:`package_of`); without one,
        or when they climb above it, they are skipped.
        """
        names: dict[str, str] = {}
        bindings: dict[str, list[str]] = {}
        stars: list[str] = []
        statements = sorted(
            (n for n in ast.walk(tree) if isinstance(n, ast.Import | ast.ImportFrom)),
            key=lambda n: (n.lineno, n.col_offset),
        )

        def bind(name: str, dotted: str) -> None:
            names[name] = dotted
            bound = bindings.setdefault(name, [])
            if dotted not in bound:
                bound.append(dotted)

        for node in statements:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname is not None:
                        bind(alias.asname, alias.name)
                    else:
                        root = alias.name.split(".")[0]
                        bind(root, root)
                continue
            base = _absolute_module(node, package)
            if base is None:
                continue
            for alias in node.names:
                if alias.name == "*":
                    if base:
                        stars.append(base)
                else:
                    bind(alias.asname or alias.name, f"{base}.{alias.name}" if base else alias.name)
        return cls(
            names=names,
            star_modules=tuple(stars),
            bindings={name: tuple(bound) for name, bound in bindings.items()},
        )

    def resolve_all(self, node: ast.expr) -> tuple[str, ...]:
        """Every imported dotted name ``node`` may stand for (one per import of its root)."""
        name = dotted_name(node)
        if name is None:
            return ()
        root, _, rest = name.partition(".")
        return tuple(f"{bound}.{rest}" if rest else bound for bound in self.bindings.get(root, ()))

    def resolve(self, node: ast.expr) -> str | None:
        """The imported dotted name ``node`` stands for, or ``None``.

        A chain whose root is not an imported name resolves to ``None``.

        >>> table = ImportTable(names={"pt": "pytest"})
        >>> table.resolve(ast.parse("pt.raises", mode="eval").body)
        'pytest.raises'
        """
        name = dotted_name(node)
        if name is None:
            return None
        root, _, rest = name.partition(".")
        bound = self.names.get(root)
        if bound is None:
            return None
        return f"{bound}.{rest}" if rest else bound


def _absolute_module(node: ast.ImportFrom, package: str | None) -> str | None:
    """The absolute module of ``from ... import`` (``""`` for ``from . import x`` at the top
    of a package), or ``None`` for a relative import that cannot be resolved."""
    if node.level == 0:
        return node.module
    if package is None:
        return None
    parts = package.split(".") if package else []
    if node.level - 1 > len(parts) or (not parts and node.level >= 1):
        return None
    base = parts[: len(parts) - (node.level - 1)]
    if node.module:
        base.append(node.module)
    return ".".join(base) if base else None


def package_of(path: Path | str) -> str | None:
    """The package a file is imported in by pytest's default (``prepend``) import mode: the
    directories with ``__init__.py`` above it, outermost first (``shop.tests`` for
    ``src/shop/tests/test_x.py``); ``""`` for a top-level module; ``None`` when the file does
    not exist (nothing to resolve against)."""
    file = Path(path)
    if not file.is_file():
        return None
    parts: list[str] = []
    directory = file.resolve().parent
    if file.name == "__init__.py":
        parts.append(directory.name)
        directory = directory.parent
    while (directory / "__init__.py").is_file() and directory.parent != directory:
        parts.insert(0, directory.name)
        directory = directory.parent
    return ".".join(parts)


@dataclass(frozen=True)
class CollectedTest:
    """One test function or method.

    Attributes:
        name: The function's name.
        classes: The enclosing test classes, outermost first (empty for a function).
        test_id: The pytest node id, ``path::Class::name``.
        node: The definition.
        framework: ``"unittest"`` inside a ``TestCase`` subclass, else ``"pytest"``.
    """

    name: str
    classes: tuple[ast.ClassDef, ...]
    test_id: str
    node: FunctionNode
    framework: Literal["pytest", "unittest"]

    @property
    def qualified_name(self) -> str:
        """``Class.name`` (``name`` for a function)."""
        return ".".join([*(c.name for c in self.classes), self.name])


@dataclass(frozen=True)
class ParsedTestFile:
    """A parsed test file and the tests in it.

    Attributes:
        path: The file, as given.
        source: Its text.
        tree: Its AST.
        imports: Its import table.
        functions: Module-level functions by name (the last definition wins).
        classes: Module-level classes by name (the last definition wins).
        tests: The tests, in source order.
    """

    path: str
    source: str
    tree: ast.Module
    imports: ImportTable
    functions: Mapping[str, FunctionNode]
    classes: Mapping[str, ast.ClassDef]
    tests: tuple[CollectedTest, ...]

    def segment(self, node: ast.AST) -> str:
        """The source text of ``node`` on one line (whitespace runs collapsed).

        ``ast.unparse(node)`` when the node has no position (built by Custodes).  Unlike
        :func:`ast.get_source_segment`, which splits the whole file on every call, this
        uses one line table per file.
        """
        lines = self._lines()
        start = getattr(node, "lineno", None)
        end = getattr(node, "end_lineno", None)
        first = getattr(node, "col_offset", None)
        last = getattr(node, "end_col_offset", None)
        if (
            start is None
            or end is None
            or first is None
            or last is None
            or not 1 <= start <= end <= len(lines)
        ):
            return " ".join(ast.unparse(node).split())
        if start == end:
            text = lines[start - 1].encode()[first:last].decode(errors="replace")
        else:
            parts = [lines[start - 1].encode()[first:].decode(errors="replace")]
            parts.extend(lines[start : end - 1])
            parts.append(lines[end - 1].encode()[:last].decode(errors="replace"))
            text = "".join(parts)
        return " ".join(text.split())

    def _lines(self) -> list[str]:
        cached: list[str] | None = self.__dict__.get("_line_table")
        if cached is None:
            # Python's own line ends only (``str.splitlines`` also splits at ``\f``, ...).
            cached = io.StringIO(self.source, newline="").readlines()
            object.__setattr__(self, "_line_table", cached)
        return cached

    def methods_of(self, cls: ast.ClassDef) -> dict[str, FunctionNode]:
        """Methods of ``cls``, including those of same-file base classes (``cls``'s own win)."""
        found: dict[str, FunctionNode] = {}
        for klass in reversed(list(self._lineage(cls, set()))):
            for stmt in klass.body:
                if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
                    found[stmt.name] = stmt
        return found

    def _lineage(self, cls: ast.ClassDef, seen: set[str]) -> Iterator[ast.ClassDef]:
        """``cls``, then its same-file base classes (depth first, each once)."""
        if cls.name in seen:
            return
        seen.add(cls.name)
        yield cls
        for base in cls.bases:
            if isinstance(base, ast.Name) and base.id in self.classes:
                yield from self._lineage(self.classes[base.id], seen)


def parse_test_file(path: str, source: str, *, node_path: str | None = None) -> ParsedTestFile:
    """Parse ``source`` (the text of ``path``) and find its tests.

    ``node_path`` is the path in the tests' node ids (default: ``path``).

    Raises:
        SyntaxError: if the source does not parse.
        ValueError: if it contains a null byte.
        RecursionError: for a tree too deep to walk.
    """
    tree = ast.parse(source, filename=path)
    imports = ImportTable.of(tree, package=package_of(path))
    functions: dict[str, FunctionNode] = {}
    classes: dict[str, ast.ClassDef] = {}
    for stmt in module_statements(tree.body):
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
            functions[stmt.name] = stmt
        elif isinstance(stmt, ast.ClassDef):
            classes[stmt.name] = stmt
    collector = _Collector(path if node_path is None else node_path, imports, classes)
    tests = [] if _disables_collection(tree.body) else list(collector.module(tree))
    return ParsedTestFile(
        path=path,
        source=source,
        tree=tree,
        imports=imports,
        functions=functions,
        classes=classes,
        tests=tuple(tests),
    )


_UNDECIDED = object()
"""``__test__`` set to something other than a constant: collection cannot be decided."""

_CLASS_DECORATOR_ROOTS = ("pytest.mark", "unittest.skip", "unittest.expectedFailure")
"""Class decorators that do not change how pytest collects a class (marks, skips)."""


def _test_attribute(body: list[ast.stmt]) -> object:
    """``__test__`` as a body sets it at its top level: a bool, :data:`_UNDECIDED`, or ``None``
    when the body does not set it (the last assignment wins)."""
    value: object = None
    for stmt in body:
        if isinstance(stmt, ast.Assign):
            targets = stmt.targets
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets = [stmt.target]
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == "__test__" for t in targets):
            constant = stmt.value
            value = bool(constant.value) if isinstance(constant, ast.Constant) else _UNDECIDED
    return value


def _disables_collection(body: list[ast.stmt]) -> bool:
    """Whether a module body turns collection off (``__test__ = False``, or a value that is not
    a constant, which cannot be decided and so is treated as off)."""
    value = _test_attribute(body)
    return value is _UNDECIDED or value is False


class _Collector:
    """Finds the tests of one module, by pytest's default rules (read from the AST).

    Where pytest's decision depends on something the file does not show (a base class from
    another module, which may define ``__init__``; a class decorator such as ``@dataclass``,
    which may add one; ``__test__`` set to a computed value), the class is not collected: no
    finding is better than a finding on code that pytest never runs.
    """

    def __init__(
        self, path: str, imports: ImportTable, classes: Mapping[str, ast.ClassDef]
    ) -> None:
        self._path = path
        self._imports = imports
        self._classes = classes
        self._unittest_memo: dict[str, bool] = {}

    def module(self, tree: ast.Module) -> Iterator[CollectedTest]:
        statements = module_statements(tree.body)
        bound = _last_bindings(statements)
        switched_off = _switched_off(statements)
        for stmt in statements:
            name = getattr(stmt, "name", None)
            if bound.get(name) is not stmt:
                continue  # rebound later: pytest sees only the last binding of a name
            if name in switched_off:
                continue  # `name.__test__ = False`
            if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
                if stmt.name.startswith("test") and not self._is_fixture(stmt):
                    yield self._test(stmt, (), "pytest")
            elif isinstance(stmt, ast.ClassDef):
                yield from self._class(stmt, ())

    def _class(self, cls: ast.ClassDef, outer: tuple[ast.ClassDef, ...]) -> Iterator[CollectedTest]:
        lineage = self._lineage(cls)
        unittest_class = self._is_unittest(cls)
        if self._disabled(lineage):
            return
        if not unittest_class and not (cls.name.startswith("Test") and self._collectable(cls)):
            return
        framework: Literal["pytest", "unittest"] = "unittest" if unittest_class else "pytest"
        chain = (*outer, cls)
        for method in _methods(lineage):
            if method.name.startswith("test") and not self._is_fixture(method):
                yield self._test(method, chain, framework)
        if not unittest_class:
            bound = _last_bindings(cls.body)
            for stmt in cls.body:
                if isinstance(stmt, ast.ClassDef) and bound.get(stmt.name) is stmt:
                    yield from self._class(stmt, chain)

    def _lineage(self, cls: ast.ClassDef) -> list[ast.ClassDef]:
        """``cls`` and its same-file base classes, in a depth-first, left-to-right order (each
        once); own definitions come first and win, as in the method resolution order."""
        found: list[ast.ClassDef] = []
        seen: set[int] = set()

        def visit(klass: ast.ClassDef) -> None:
            if id(klass) in seen:
                return
            seen.add(id(klass))
            found.append(klass)
            for base in klass.bases:
                if isinstance(base, ast.Name) and base.id in self._classes:
                    visit(self._classes[base.id])

        visit(cls)
        return found

    def _disabled(self, lineage: list[ast.ClassDef]) -> bool:
        """``__test__`` of the nearest class in ``lineage`` that sets it (inherited)."""
        for klass in lineage:
            value = _test_attribute(klass.body)
            if value is not None:
                return value is _UNDECIDED or value is False
        return False

    def _collectable(self, cls: ast.ClassDef) -> bool:
        """Whether pytest collects the plain (non-``TestCase``) class ``cls``: no ``__init__`` or
        ``__new__`` in it or a base, and every base and class decorator visible in this file."""
        for klass in self._lineage(cls):
            for base in klass.bases:
                if isinstance(base, ast.Name) and base.id in self._classes:
                    continue
                if dotted_name(base) in ("object", "builtins.object"):
                    continue
                return False  # a base from elsewhere may define __init__
            if klass.keywords:
                return False  # a metaclass may change the class
            for decorator in klass.decorator_list:
                target = decorator.func if isinstance(decorator, ast.Call) else decorator
                resolved = self._imports.resolve(target) or dotted_name(target) or ""
                if not any(
                    resolved == root or resolved.startswith(root + ".")
                    for root in _CLASS_DECORATOR_ROOTS
                ):
                    return False  # e.g. @dataclass adds __init__
            if any(
                isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef)
                and stmt.name in ("__init__", "__new__")
                for stmt in klass.body
            ):
                return False
        return True

    def _test(
        self,
        node: FunctionNode,
        classes: tuple[ast.ClassDef, ...],
        framework: Literal["pytest", "unittest"],
    ) -> CollectedTest:
        parts = [self._path, *(c.name for c in classes), node.name]
        return CollectedTest(
            name=node.name,
            classes=classes,
            test_id="::".join(parts),
            node=node,
            framework=framework,
        )

    def _is_fixture(self, node: FunctionNode) -> bool:
        for decorator in node.decorator_list:
            target = decorator.func if isinstance(decorator, ast.Call) else decorator
            if self._imports.resolve(target) in _FIXTURE_DECORATORS:
                return True
        return False

    def _is_unittest(self, cls: ast.ClassDef) -> bool:
        memo = self._unittest_memo.get(cls.name)
        if memo is not None:
            return memo
        self._unittest_memo[cls.name] = False  # a cycle of same-file bases is not a TestCase
        result = False
        for base in cls.bases:
            resolved = self._imports.resolve(base) or dotted_name(base) or ""
            if resolved.rpartition(".")[2].endswith("TestCase"):
                result = True
            elif isinstance(base, ast.Name) and base.id in self._classes:
                result = self._is_unittest(self._classes[base.id])
            if result:
                break
        self._unittest_memo[cls.name] = result
        return result


def module_statements(body: Sequence[ast.stmt]) -> list[ast.stmt]:
    """The statements of a module body, with those inside its ``if``, ``try`` and ``with``
    blocks (every branch), in source order."""
    found: list[ast.stmt] = []
    for stmt in body:
        found.append(stmt)
        if isinstance(stmt, ast.If):
            found.extend(module_statements(stmt.body))
            found.extend(module_statements(stmt.orelse))
        elif isinstance(stmt, ast.Try | ast.TryStar):
            found.extend(module_statements(stmt.body))
            for handler in stmt.handlers:
                found.extend(module_statements(handler.body))
            found.extend(module_statements(stmt.orelse))
            found.extend(module_statements(stmt.finalbody))
        elif isinstance(stmt, ast.With | ast.AsyncWith):
            found.extend(module_statements(stmt.body))
    return found


def _bound_names(stmt: ast.stmt) -> list[str]:
    """The names ``stmt`` binds at the level it is in (not inside nested blocks)."""
    if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return [stmt.name]
    targets: list[ast.expr] = []
    if isinstance(stmt, ast.Assign):
        targets = list(stmt.targets)
    elif isinstance(stmt, ast.AnnAssign | ast.AugAssign) and (
        not isinstance(stmt, ast.AnnAssign) or stmt.value is not None
    ):
        targets = [stmt.target]
    elif isinstance(stmt, ast.Import | ast.ImportFrom):
        return [
            alias.asname or alias.name.split(".")[0] for alias in stmt.names if alias.name != "*"
        ]
    names: list[str] = []
    for target in targets:
        names.extend(
            n.id
            for n in ast.walk(target)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
        )
    return names


def _last_bindings(body: Sequence[ast.stmt]) -> dict[str | None, ast.stmt]:
    """The statement that binds each name of ``body`` last (a ``def``, a ``class``, an
    assignment, an import): pytest sees only that binding."""
    bound: dict[str | None, ast.stmt] = {}
    for stmt in body:
        for name in _bound_names(stmt):
            bound[name] = stmt
    return bound


def _switched_off(statements: Sequence[ast.stmt]) -> set[str]:
    """Names whose ``__test__`` attribute is set to something other than a true constant
    (``helper.__test__ = False``; a computed value cannot be decided, so it counts too)."""
    names: set[str] = set()
    for stmt in statements:
        if not isinstance(stmt, ast.Assign):
            continue
        value = stmt.value
        if isinstance(value, ast.Constant) and bool(value.value):
            continue
        for target in stmt.targets:
            if (
                isinstance(target, ast.Attribute)
                and target.attr == "__test__"
                and isinstance(target.value, ast.Name)
            ):
                names.add(target.value.id)
    return names


def _methods(lineage: list[ast.ClassDef]) -> list[FunctionNode]:
    """The methods a class has through ``lineage``: its own (the last binding of each name,
    when it is a ``def``) in source order, then inherited ones that it does not override (a
    name bound to anything else in a class, ``test_x = None``, hides the inherited method)."""
    found: dict[str, FunctionNode | None] = {}
    for klass in lineage:
        bound = _last_bindings(klass.body)
        own: dict[str, FunctionNode | None] = {}
        for stmt in klass.body:
            for name in _bound_names(stmt):
                last = bound.get(name)
                own[name] = (
                    last if isinstance(last, ast.FunctionDef | ast.AsyncFunctionDef) else None
                )
        for name, method in own.items():
            found.setdefault(name, method)
    return [method for method in found.values() if method is not None]
