"""Which target functions each test file exercises, by its explicit imports (ADR 0022 §5).

:func:`read_targets` reads the ``--target`` files: every ``.py`` file under it except test
files (``test_*.py``, ``*_test.py``), ``conftest.py``, files under an audited test directory
that lies inside the target, and files in directories named ``tests`` or ``test`` (test
helpers, not production code).  A single target file is always read, whatever its name.
Each module gets the names Python could import it under: its stem preceded by the package
directories (with ``__init__.py``) above it, then the longer names through each directory
further up (a namespace package, or the directory a project's ``sys.path`` starts at), up to
the project root -- whose own name is never part of a name (``--target .`` in a directory
``shop`` does not make ``main.py`` a ``shop.main``).  Paths are compared after resolving
symbolic links.

The names only drive the static mapping below: the test runs watch the imports of the target
*files* (:mod:`custodes.runtime.pytest_bootstrap`), so a name never shadows another module.
A name two target files claim is ambiguous (always noted); a name whose first part is a
standard-library module is not used; and a name whose first part a directory pytest puts on
``sys.path`` for the tests (the base directory of a test file or of a ``conftest.py`` it
loads, in the ``prepend`` import mode) also defines is the test directory's
(``tests/helpers.py`` keeps ``import helpers`` pointing at the test helper).  A module keeps
its other names; when none is left it gets a note, and its functions are listed as unmapped.
With a single target file, the ``__init__.py`` files of its packages are read too, to follow
their re-exports (they are not targets).

A module's name in the report is the one the tests import it under (the most used, then the
shortest); for a module no test imports, the name relative to the target (through a
namespace directory inside a package: ``shop.utils.money``), or else its first usable name.
Relative imports in a target module are resolved against its longest name.

:func:`map_tests` reads each test file -- and the ``conftest.py`` files of its directory and
the directories above it, up to the project root -- and resolves every name it *uses*
(loads, not the import statements themselves) through its imports (relative ones resolved
against the test file's package, as pytest imports it; every import of a name counts, so
two tests that import different ``price`` functions inside their bodies map to both):

* ``from m import f`` then ``f(...)``, or ``import m`` then ``m.f(...)``: the function ``f``
  of the target module ``m``;
* a class ``C`` of a target module, used: ``C.__init__`` (when ``C`` defines it), and each
  method of ``C`` that the file or its ``conftest.py`` files name as an attribute anywhere
  (``cart.add(...)`` on a fixture that a ``conftest.py`` builds) or through the class
  (``C.method``); a property's getter when the attribute is read, its setter (``C.x.setter``)
  when it is assigned, its deleter when it is deleted;
* ``from m import *``: every public function and class of ``m`` the file uses by a name that
  the scope of the use (its function, or the module) does not bind itself;
* a name a target package re-exports (``from .pricing import discount`` or ``from .core
  import *`` in ``shop/__init__.py``) is followed to its definition (up to
  :data:`MAX_REEXPORT_DEPTH` steps).

Nothing is guessed: a function no test file reaches this way is *unmapped*.  Only
module-level functions and the methods of module-level classes are mapped.
"""

from __future__ import annotations

import ast
import os
import sys
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal

from custodes.testaudit.discovery import (
    FunctionNode,
    ImportTable,
    dotted_name,
    is_test_file,
    python_files,
    read_python_source,
)

__all__ = [
    "MAX_REEXPORT_DEPTH",
    "MappedFunction",
    "SuiteMapping",
    "TargetFunction",
    "TargetModule",
    "Targets",
    "map_tests",
    "read_targets",
]

MAX_REEXPORT_DEPTH: Final = 5
"""Most re-export steps followed from a name to its definition."""

_TEST_DIRECTORY_NAMES: Final = frozenset({"tests", "test"})
"""Directories whose files are test helpers, not targets."""

Role = Literal["", "setter", "deleter"]
"""What a method is for a property: ``""`` (a plain method or the getter), its setter or its
deleter."""

_ROLES: Final[dict[str, Role]] = {"": "", "setter": "setter", "deleter": "deleter"}


@dataclass(frozen=True)
class TargetFunction:
    """A function or method of a target module.

    Attributes:
        module: The module's name in the report (``shop.pricing``).
        qualified_name: ``discount`` or ``Cart.add`` (the ``def``'s name path).
        path: The module's file.
        node: Its ``def``.
        role: ``"setter"``/``"deleter"`` for a property's setter or deleter, else ``""``.
    """

    module: str
    qualified_name: str
    path: Path
    node: FunctionNode
    role: Role = ""

    @property
    def key(self) -> str:
        """``qualified_name``, then ``.setter``/``.deleter`` for those (unique in the module)."""
        return f"{self.qualified_name}.{self.role}" if self.role else self.qualified_name

    @property
    def full_name(self) -> str:
        """``shop.pricing.discount`` (``temp.Temperature.fahrenheit.setter``)."""
        return f"{self.module}.{self.key}"


@dataclass
class TargetModule:
    """One target file: its names, source, tree and definitions.

    Attributes:
        name: Its name in the report.
        names: Every name it may be imported under (shortest first).
        path: The file.
        source: Its text.
        tree: Its AST.
        is_package: Whether it is an ``__init__.py``.
        functions: Module-level functions by name (the last definition of each).
        classes: Module-level classes by name -> their methods by key (``add``; a property's
            ``x`` and ``x.setter``).
        imports: What its module-level imports bind (relative imports resolved).
        star_imports: Modules it imports with ``from m import *`` (relative ones resolved).
        resolution_only: Read only to follow its names, not a target: an enclosing
            ``__init__.py``, or a file that did not change in an incremental run (ADR 0025).
        longest: The longest of :attr:`names` (relative imports resolve against it).
    """

    name: str
    names: list[str]
    path: Path
    source: str
    tree: ast.Module
    is_package: bool
    functions: dict[str, FunctionNode] = field(default_factory=dict)
    classes: dict[str, dict[str, FunctionNode]] = field(default_factory=dict)
    imports: dict[str, str] = field(default_factory=dict)
    star_imports: list[str] = field(default_factory=list)
    resolution_only: bool = False
    longest: str = ""

    def definitions(self) -> Iterable[TargetFunction]:
        """Every function and method, in source order."""
        found = [
            TargetFunction(self.name, name, self.path, node)
            for name, node in self.functions.items()
        ]
        for cls, methods in self.classes.items():
            for key, node in methods.items():
                name, _, role = key.partition(".")
                found.append(
                    TargetFunction(self.name, f"{cls}.{name}", self.path, node, _ROLES[role])
                )
        return sorted(found, key=lambda f: (f.node.lineno, f.key))


@dataclass
class Targets:
    """The target modules, by every name they may be imported under.

    Attributes:
        modules: The modules in file order (with the ``resolution_only`` ones).
        by_name: Name -> module, for the names a test may import.
        resolvable: The dotted longest name (:attr:`TargetModule.longest`) -> module, for
            those only one module has: what relative imports between target modules resolve
            to, followed even when a test could not import the name.
        problems: ``(path, message)`` for target files or directories that could not be read.
        ambiguous: ``(path, message)`` for names that are not used (ambiguous, standard
            library, or the test directory's own).
    """

    modules: list[TargetModule] = field(default_factory=list)
    by_name: dict[str, TargetModule] = field(default_factory=dict)
    resolvable: dict[str, TargetModule] = field(default_factory=dict)
    problems: list[tuple[str, str]] = field(default_factory=list)
    ambiguous: list[tuple[str, str]] = field(default_factory=list)

    @property
    def targets(self) -> list[TargetModule]:
        """The modules that are targets (not read only for their re-exports)."""
        return [m for m in self.modules if not m.resolution_only]

    def at(self, path: Path) -> TargetModule:
        """The module read from ``path``.

        Raises:
            KeyError: if no module was read from it.
        """
        for module in self.modules:
            if module.path == path:
                return module
        raise KeyError(str(path))


@dataclass(frozen=True)
class MappedFunction:
    """A target function and the test files that use it (sorted)."""

    function: TargetFunction
    test_files: tuple[Path, ...]


@dataclass
class SuiteMapping:
    """The result of :func:`map_tests`.

    Attributes:
        mapped: Mapped functions, in target file and source order.
        unmapped: ``module.qualname`` of every target function no test file uses.
    """

    mapped: list[MappedFunction] = field(default_factory=list)
    unmapped: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Reading the targets
# ---------------------------------------------------------------------------


def read_targets(
    target: Path,
    *,
    test_paths: Sequence[Path],
    test_directories: Iterable[Path],
    project_root: Path | None = None,
) -> Targets:
    """Read every target module under ``target`` (a file or a directory).

    Args:
        target: The ``--target`` path.
        test_paths: The audited test paths: files under one that lies inside the target
            directory (not the target directory itself) are test helpers, not targets.
        test_directories: Directories of the audited test files (for the name-clash rule).
        project_root: The project root (the runs' working directory): names climb up to it,
            never through it, and the ``conftest.py`` files between it and the test
            directories join the name-clash rule.  ``None``: the target directory's parent.
    """
    targets = Targets()
    single = not target.is_dir()
    root = target.parent if single else target
    real_root = _real(root)
    limit = _naming_limit(real_root, project_root)

    def problem(path: str, message: str) -> None:
        targets.problems.append((path, message))

    files = [target] if single else python_files(target, problem)
    helpers = [
        path for path in map(_real, test_paths) if path != real_root and real_root in path.parents
    ]
    for file in files:
        if not single and (
            is_test_file(file)
            or file.name == "conftest.py"
            or _is_test_helper(_real(file), real_root, helpers)
        ):
            continue
        module = _read_module(file, root, limit, problem)
        if module is not None:
            targets.modules.append(module)
    for init in _enclosing_package_files(target, root):
        module = _read_module(init, init.parent, limit, problem)
        if module is not None:
            module.resolution_only = True
            targets.modules.append(module)
    _assign_names(targets, _sys_path_directories(test_directories, project_root))
    return targets


def _real(path: Path) -> Path:
    """``path`` absolute, with symbolic links resolved (as the test runs compare files)."""
    return Path(os.path.realpath(path))


def _naming_limit(real_root: Path, project_root: Path | None) -> Path:
    """The directory names climb up to (its own name is never part of one): the project root
    when the target lies in it, else the target directory's parent."""
    if project_root is not None:
        real_project = _real(project_root)
        if _within(real_root, real_project):
            return real_project
    return real_root.parent


def _within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _is_test_helper(file: Path, root: Path, helpers: Collection[Path]) -> bool:
    """Is ``file`` under an audited test path inside the target, or in a ``tests`` or
    ``test`` directory below the target directory?"""
    if any(_within(file, path) for path in helpers):
        return True
    return any(part in _TEST_DIRECTORY_NAMES for part in file.relative_to(root).parts[:-1])


def _enclosing_package_files(target: Path, root: Path) -> list[Path]:
    """The ``__init__.py`` files of the packages that contain the target but lie outside
    it (for a single file, or a directory that is a subpackage), innermost first."""
    directory = root if not target.is_dir() else root.parent
    if target.is_dir() and not (root / "__init__.py").is_file():
        return []
    found = []
    while (directory / "__init__.py").is_file() and directory.name.isidentifier():
        if _real(directory / "__init__.py") != _real(target):
            found.append(directory / "__init__.py")
        if directory.parent == directory:
            break
        directory = directory.parent
    return found


def _read_module(
    file: Path, root: Path, limit: Path, problem: Callable[[str, str], None]
) -> TargetModule | None:
    names = _module_names(file, root, limit)
    if names is None:
        return None
    try:
        source = read_python_source(file)
        tree = ast.parse(source, filename=str(file))
    except (OSError, SyntaxError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        problem(str(file), f"cannot read target `{file}`: {exc}")
        return None
    all_names, relative = names
    module = TargetModule(
        name=relative,
        names=all_names,
        path=file,
        source=source,
        tree=tree,
        is_package=file.name == "__init__.py",
        longest=all_names[-1],
    )
    _read_definitions(module)
    return module


def _is_package(directory: Path) -> bool:
    return (directory / "__init__.py").is_file() and directory.name.isidentifier()


def _module_names(file: Path, root: Path, limit: Path) -> tuple[list[str], str] | None:
    """``(names, relative)``: every name ``file`` may be imported under (shortest first) and
    its name relative to the target (module docstring); ``None`` if it is not importable.

    The names climb through the regular packages above the file, then through every
    directory up to ``limit`` (not including it).  ``relative`` is the longer of the name
    from just below the target directory and the name through the namespace directories
    that lie inside a package (``shop/utils/`` without ``__init__.py`` is ``shop.utils``).
    """
    real = _real(file)
    if file.name == "__init__.py":
        parts = [real.parent.name]
        directory = real.parent.parent
    else:
        parts = [file.stem]
        directory = real.parent
    if not all(p.isidentifier() for p in parts):
        return None
    while _is_package(directory) and directory.parent != directory:
        parts.insert(0, directory.name)
        directory = directory.parent
    names = [".".join(parts)]
    real_root = _real(root)
    below_target = 0  # how many of the climbed directories lie strictly inside the target
    in_package = 0  # how many are packages or namespace directories inside a package
    climbing_packages = True
    current = directory
    while current != limit and limit in current.parents and current.name.isidentifier():
        parts.insert(0, current.name)
        names.append(".".join(parts))
        if current != real_root and real_root in current.parents:
            below_target = len(names) - 1
        if climbing_packages and (_is_package(current) or _is_package(current.parent)):
            in_package = len(names) - 1
        else:
            climbing_packages = False
        current = current.parent
    return names, names[max(below_target, in_package)]


def _assign_names(targets: Targets, sys_path: Sequence[Path]) -> None:
    """Fill ``targets.by_name`` with the usable names (module docstring), and give each
    module its name in the report."""
    claims: dict[str, list[TargetModule]] = {}
    for module in targets.modules:
        for name in module.names:
            claims.setdefault(name, []).append(module)
    local = _local_top_level_names(sys_path)
    dropped: dict[int, list[str]] = {}
    for name, modules in claims.items():
        if len(modules) == 1 and "." in name and modules[0].longest == name:
            targets.resolvable[name] = modules[0]
        if len(modules) > 1:
            paths = ", ".join(f"`{m.path}`" for m in modules)
            targets.ambiguous.append(
                (
                    str(modules[0].path),
                    f"module name `{name}` is ambiguous ({paths}): a test that imports it "
                    "is not mapped to either",
                )
            )
            continue
        (module,) = modules
        first = name.split(".")[0]
        if first in sys.stdlib_module_names:
            dropped.setdefault(id(module), []).append(
                f"`{name}` is the name of a standard-library module"
            )
            continue
        # A directory pytest puts on ``sys.path`` for the tests is searched first, so its
        # own module of the same top-level name would be imported (unless it is this file).
        clashing = local.get(first, set()) - {_top_level_path(module, name)}
        if clashing:
            other = ", ".join(f"`{path}`" for path in sorted(clashing))
            dropped.setdefault(id(module), []).append(
                f"`{name}` would import {other}, which is on the tests' `sys.path`"
            )
            continue
        targets.by_name[name] = module
    for module in targets.modules:
        usable = [name for name in module.names if targets.by_name.get(name) is module]
        if module.name not in usable and usable:
            module.name = usable[0]
        if not usable and not module.resolution_only and id(module) in dropped:
            reasons = "; ".join(dropped[id(module)])
            targets.ambiguous.append(
                (str(module.path), f"no test can import `{module.path}` as a target: {reasons}")
            )


def _sys_path_directories(
    test_directories: Iterable[Path], project_root: Path | None = None
) -> list[Path]:
    """The directories pytest (``prepend`` import mode) puts on ``sys.path`` for test files in
    ``test_directories``: the base directory (the first directory upward without
    ``__init__.py``) of each, and of each ``conftest.py`` in it or in a directory above it,
    up to the project root."""
    found: set[Path] = set()
    root = _real(project_root) if project_root is not None else None
    for directory in test_directories:
        start = _real(directory)
        found.add(_base_directory(start))
        if root is None or not _within(start, root):
            continue
        current = start
        while True:
            if (current / "conftest.py").is_file():
                found.add(_base_directory(current))
            if current == root or current.parent == current:
                break
            current = current.parent
    return sorted(found)


def _base_directory(directory: Path) -> Path:
    current = directory
    while (current / "__init__.py").is_file() and current.parent != current:
        current = current.parent
    return current


def _read_definitions(module: TargetModule) -> None:
    # Relative imports resolve against the longest name (from the project root), which
    # includes the namespace directories a plain package name leaves out; every module has
    # one, so the result is a name of the imported module too.
    package = module.longest if module.is_package else module.longest.rpartition(".")[0]
    for stmt in module.tree.body:
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
            module.functions.pop(stmt.name, None)
            module.functions[stmt.name] = stmt
        elif isinstance(stmt, ast.ClassDef):
            methods: dict[str, FunctionNode] = {}
            for item in stmt.body:
                if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                    key = _method_key(item)
                    methods.pop(key, None)
                    methods[key] = item
            module.classes.pop(stmt.name, None)
            module.classes[stmt.name] = methods
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.asname:
                    module.imports[alias.asname] = alias.name
                else:
                    first = alias.name.split(".")[0]
                    module.imports[first] = first
        elif isinstance(stmt, ast.ImportFrom):
            base = _resolve_relative(stmt, package)
            if base is None:
                continue
            for alias in stmt.names:
                if alias.name == "*":
                    if base:
                        module.star_imports.append(base)
                else:
                    dotted = f"{base}.{alias.name}" if base else alias.name
                    module.imports[alias.asname or alias.name] = dotted


def _method_key(node: FunctionNode) -> str:
    """``name``, or ``name.setter``/``name.deleter`` for a property's setter or deleter."""
    for decorator in node.decorator_list:
        if (
            isinstance(decorator, ast.Attribute)
            and decorator.attr in ("setter", "deleter")
            and isinstance(decorator.value, ast.Name)
            and decorator.value.id == node.name
        ):
            return f"{node.name}.{decorator.attr}"
    return node.name


def _resolve_relative(stmt: ast.ImportFrom, package: str) -> str | None:
    if stmt.level == 0:
        return stmt.module or ""
    parts = package.split(".") if package else []
    if stmt.level - 1 > len(parts):
        return None
    base = parts[: len(parts) - (stmt.level - 1)]
    if stmt.module:
        base.append(stmt.module)
    return ".".join(base)


def _local_top_level_names(directories: Iterable[Path]) -> dict[str, set[Path]]:
    """Top-level modules the directories define, by name, with their absolute paths
    (``helpers`` -> ``{.../tests/helpers.py}``; a package is its directory).  A directory
    without ``__init__.py`` (a namespace package) is skipped: any regular module of that
    name later on ``sys.path`` takes precedence over it."""
    names: dict[str, set[Path]] = {}
    for directory in directories:
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            if entry.name.endswith(".py") and entry.is_file():
                names.setdefault(entry.name[:-3], set()).add(_real(Path(entry.path)))
            elif entry.is_dir() and os.path.isfile(os.path.join(entry.path, "__init__.py")):
                names.setdefault(entry.name, set()).add(_real(Path(entry.path)))
    names.pop("conftest", None)
    return names


def _top_level_path(module: TargetModule, name: str) -> Path:
    """The file or package directory of the first part of ``name`` (a name of ``module``)."""
    path = _real(module.path.parent if module.is_package else module.path)
    for _ in range(name.count(".")):
        path = path.parent
    return path


# ---------------------------------------------------------------------------
# Mapping test files to target functions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Attributes:
    """The attribute names a module reads, assigns and deletes."""

    loaded: frozenset[str] = frozenset()
    stored: frozenset[str] = frozenset()
    deleted: frozenset[str] = frozenset()

    def __or__(self, other: _Attributes) -> _Attributes:
        return _Attributes(
            self.loaded | other.loaded, self.stored | other.stored, self.deleted | other.deleted
        )

    @classmethod
    def of(cls, tree: ast.Module) -> _Attributes:
        loaded: set[str] = set()
        stored: set[str] = set()
        deleted: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                if isinstance(node.ctx, ast.Store):
                    stored.add(node.attr)
                elif isinstance(node.ctx, ast.Del):
                    deleted.add(node.attr)
                else:
                    loaded.add(node.attr)
            elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Attribute):
                loaded.add(node.target.attr)  # ``x.total += 1`` also reads it
        return cls(frozenset(loaded), frozenset(stored), frozenset(deleted))


_Use = tuple[str, str]
"""``(path of the module, TargetFunction.key)``."""


def map_tests(
    test_files: Sequence[tuple[Path, ast.Module, ImportTable]],
    targets: Targets,
    *,
    project_root: Path,
    read_conftest: Callable[[Path], tuple[ast.Module, ImportTable] | None],
) -> SuiteMapping:
    """Map each target function to the test files that use it (see the module docstring).

    Args:
        test_files: ``(path, tree, imports)`` of every audited test file.
        targets: From :func:`read_targets`.
        project_root: Where the search for ``conftest.py`` files above a test file stops.
        read_conftest: Parses a ``conftest.py`` (``None`` if it is missing or unreadable).
    """
    uses: dict[_Use, set[Path]] = {}
    imported_as: dict[int, dict[str, int]] = {}  # id(module) -> name the tests use -> count
    conftests: dict[Path, tuple[set[str], _Attributes]] = {}
    root = _real(project_root)
    for path, tree, imports in test_files:
        references = _references(tree, imports, targets)
        attributes = _Attributes.of(tree)
        for conftest in _conftests_above(_real(path), root):
            if conftest not in conftests:
                parsed = read_conftest(conftest)
                conftests[conftest] = (
                    (set(), _Attributes())
                    if parsed is None
                    else (_references(parsed[0], parsed[1], targets), _Attributes.of(parsed[0]))
                )
            more, named = conftests[conftest]
            references |= more
            attributes |= named
        for dotted in sorted(references):
            found = _definitions_of(dotted, targets, attributes, depth=0)
            for use in found:
                uses.setdefault(use, set()).add(path)
            prefix = _module_prefix(dotted, targets.by_name)
            if found and prefix is not None:
                counts = imported_as.setdefault(id(prefix[0]), {})
                counts[prefix[1]] = counts.get(prefix[1], 0) + 1
    mapping = SuiteMapping()
    for module in targets.targets:
        used = imported_as.get(id(module), {})
        if used:
            # The name the tests import it under: the most used, then the shortest.
            module.name = min(used, key=lambda name: (-used[name], len(name), name))
        for function in module.definitions():
            files = uses.get((str(module.path), function.key))
            if files:
                mapping.mapped.append(MappedFunction(function, tuple(sorted(files))))
            else:
                mapping.unmapped.append(function.full_name)
    return mapping


def _conftests_above(test_file: Path, root: Path) -> list[Path]:
    found = []
    directory = test_file.parent
    while True:
        candidate = directory / "conftest.py"
        if candidate.is_file():
            found.append(candidate)
        if directory == root or directory.parent == directory or root not in directory.parents:
            break
        directory = directory.parent
    return found


def _module_prefix(
    dotted: str, by_name: dict[str, TargetModule]
) -> tuple[TargetModule, str] | None:
    """The target module the longest leading part of ``dotted`` names, with that part."""
    parts = dotted.split(".")
    for cut in range(len(parts), 0, -1):
        name = ".".join(parts[:cut])
        module = by_name.get(name)
        if module is not None:
            return module, name
    return None


def _references(tree: ast.Module, imports: ImportTable, targets: Targets) -> set[str]:
    """The dotted names, resolved through the imports, of everything the module uses."""
    scopes = _scopes(tree)
    found: set[str] = set()
    for node in _outermost_references(tree):
        resolved = imports.resolve_all(node)
        if resolved:
            found.update(resolved)
        elif isinstance(node, ast.Name) and node.id not in scopes.get(id(node), frozenset()):
            star = _from_star(node.id, imports, targets)
            if star is not None:
                found.add(star)
    return found


def _scopes(tree: ast.Module) -> dict[int, frozenset[str]]:
    """``id(node)`` -> the names bound by the scopes ``node`` is evaluated in: the module's
    own, then those of each function or lambda whose body holds it (parameters and
    assignments).  A function's decorators, defaults and annotations are evaluated in the
    enclosing scope, and a class body is no scope its methods see."""
    module_bound = frozenset(_names_bound_in(tree.body, enter_functions=False))
    found: dict[int, frozenset[str]] = {}
    pending: list[tuple[ast.AST, frozenset[str]]] = [(tree, module_bound)]
    while pending:
        node, bound = pending.pop()
        inner = bound
        body: set[int] = set()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            inner = bound | _function_bound(node)
            statements = node.body if isinstance(node.body, list) else [node.body]
            body = {id(statement) for statement in statements}
        for child in ast.iter_child_nodes(node):
            scope = inner if id(child) in body else bound
            found[id(child)] = scope
            pending.append((child, scope))
    return found


def _function_bound(
    function: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
) -> frozenset[str]:
    args = function.args
    every = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    if args.vararg is not None:
        every.append(args.vararg)
    if args.kwarg is not None:
        every.append(args.kwarg)
    names = {a.arg for a in every}
    body = function.body if isinstance(function.body, list) else [function.body]
    names.update(_names_bound_in(body, enter_functions=True))
    return frozenset(names)


def _names_bound_in(body: Sequence[ast.AST], *, enter_functions: bool) -> set[str]:
    """Names stored, deleted or defined in ``body`` (inside nested functions, lambdas and
    class bodies only when ``enter_functions``, which over-counts: a name counted as bound is
    only a star-imported name left unmapped, never a wrong mapping)."""
    names: set[str] = set()
    pending = list(body)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store | ast.Del):
            names.add(node.id)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(node.name)
            if not enter_functions:
                continue  # a function's or class's own names are not the module's
        elif isinstance(node, ast.Lambda) and not enter_functions:
            continue
        elif isinstance(node, ast.arg) and enter_functions:
            names.add(node.arg)
        pending.extend(ast.iter_child_nodes(node))
    return names


def _outermost_references(tree: ast.Module) -> Iterable[ast.expr]:
    """Each loaded ``Name`` and each outermost ``Attribute`` chain (``a.b.c``, not ``a.b``)."""
    inner: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import | ast.ImportFrom):
            continue
        if isinstance(node, ast.Attribute):
            inner.add(id(node.value))
    for node in ast.walk(tree):
        if id(node) in inner:
            continue
        if (isinstance(node, ast.Attribute) and dotted_name(node) is not None) or (
            isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
        ):
            yield node


def _from_star(name: str, imports: ImportTable, targets: Targets) -> str | None:
    if name.startswith("_"):
        return None
    for module_name in imports.star_modules:
        module = targets.by_name.get(module_name)
        if module is not None and _exports(module, name, targets, depth=0):
            return f"{module_name}.{name}"
    return None


def _exports(module: TargetModule, name: str, targets: Targets, *, depth: int) -> bool:
    """Does ``module`` bind ``name`` (itself, by an import or through ``import *``)?"""
    if name in module.functions or name in module.classes or name in module.imports:
        return True
    if depth >= MAX_REEXPORT_DEPTH or name.startswith("_"):
        return False
    return any(
        (star := _module_named(base, targets, depth=depth + 1)) is not None
        and _exports(star, name, targets, depth=depth + 1)
        for base in module.star_imports
    )


def _module_named(name: str, targets: Targets, *, depth: int) -> TargetModule | None:
    """The target module ``name`` stands for: a name a test can import; past the test's own
    reference (``depth > 0``, inside target modules) also the name a relative import
    resolved to."""
    module = targets.by_name.get(name)
    if module is None and depth > 0:
        module = targets.resolvable.get(name)
    return module


def _definitions_of(
    dotted: str, targets: Targets, attributes: _Attributes, *, depth: int
) -> set[_Use]:
    """The target functions a resolved dotted name stands for (see the module docstring)."""
    parts = dotted.split(".")
    for cut in range(len(parts), 0, -1):
        module = _module_named(".".join(parts[:cut]), targets, depth=depth)
        if module is not None:
            rest = parts[cut:]
            break
    else:
        return set()
    if not rest:
        return set()
    path = str(module.path)
    head = rest[0]
    if head in module.functions:
        return {(path, head)}
    if head in module.classes:
        methods = module.classes[head]
        found = {(path, f"{head}.__init__")} if "__init__" in methods else set()
        loaded = set(attributes.loaded)
        if len(rest) > 1:
            loaded.add(rest[1])
        for key in methods:
            name, _, role = key.partition(".")
            named = (
                attributes.stored
                if role == "setter"
                else attributes.deleted
                if role == "deleter"
                else loaded
            )
            if name in named:
                found.add((path, f"{head}.{key}"))
        return found
    if depth >= MAX_REEXPORT_DEPTH:
        return set()
    if head in module.imports:
        target = ".".join([module.imports[head], *rest[1:]])
        return _definitions_of(target, targets, attributes, depth=depth + 1)
    if head.startswith("_"):
        return set()
    found = set()
    for base in module.star_imports:
        found |= _definitions_of(".".join([base, *rest]), targets, attributes, depth=depth + 1)
    return found
