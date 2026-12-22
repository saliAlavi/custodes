"""Static facts about a Python module's global scope, read with :mod:`ast` only.

The Python adapter and the symbolic function translator must agree on what a
name means at module level:

* **Contract decorators.**  ``@requires`` is a Custodes contract only if it
  refers to :mod:`custodes.contracts`: imported from ``custodes`` (possibly
  renamed), reached through a module alias (``import custodes as cu`` then
  ``@cu.requires``), or a bare canonical name the module never binds.  The
  optional-dependency idiom ``try: from custodes import ensures`` / ``except
  ImportError: <fallback binding ensures>`` resolves to Custodes when the ``try``
  body only imports Custodes names that exist: with Custodes installed the
  handler never runs.  A module-level ``pre = requires`` (an alias) and
  ``increases = ensures("result > x")`` (a *decorator variable*, used as
  ``@increases``) resolve too when that statement, directly in the module body,
  is the name's only binding.  A name the module binds only in other ways (its
  own ``def requires``, an import from another package) is foreign.  A name
  bound both to a Custodes contract decorator and otherwise (``ensures = None``
  after the import, a ``global ensures`` declaration, an alias bound twice or
  inside a block) is *unresolved*: :attr:`ModuleScope.unresolved_contracts` says
  why, and the Python adapter reports a function it decorates as an error.
* **Bindings.**  Every name a module-level statement binds: ``def``/``class``,
  assignments (also augmented, annotated with a value, ``for`` and ``with``
  targets, ``del``), imports, ``except ... as``, ``match`` captures, assignment
  expressions (also inside comprehensions, which bind in the module scope), and
  names declared ``global`` in any function.  A builtin such as ``abs`` that the
  module binds may not be the builtin when a function calls it, and a literal
  "constant" that is bound twice is not a constant.  A ``global f`` declaration
  can rebind ``f`` whenever the function containing it runs, whatever its line
  (:attr:`ModuleScope.global_declarations`).
* **Dynamic code.**  Module code that can change what a name refers to without a
  plain binding: binding ``__builtins__``; calling ``globals``, ``vars``,
  ``setattr``, ``delattr``, ``exec`` or ``eval`` (module-level ``locals()`` too)
  at module level or in any function or class of the module; using
  ``sys.modules``; assigning or deleting an attribute of the ``builtins`` module,
  of ``__builtins__``, of a module-level function (``f.__code__ = ...``) or any
  dunder attribute.  :attr:`ModuleScope.dynamic_code` lists them; the symbolic
  translator does not translate functions of such a module (they are run
  instead).  Module globals such code may write (``globals()["K"] = 7``,
  ``setattr(sys.modules[__name__], "K", 7)``; any name for a non-literal key or
  ``exec``/``eval``) are in :attr:`ModuleScope.dynamic_writes` /
  :attr:`ModuleScope.writes_any_global` and are not literal constants.  This is a
  cheap static screen, not a proof: a module that rebinds names through code
  it does not spell out (e.g. by importing itself) is not detected.

* **Contract libraries** (ADR 0026).  Which names refer to ``icontract`` or
  ``deal``: the modules (``import deal``, ``import icontract as ic``), their members
  (``from deal import pre as precondition``, also ``from deal import *``) and
  module-level variables bound to one of their contract decorators
  (``positive = deal.pre(lambda x: x > 0)``, used as ``@positive``), with the same
  rule as for Custodes' own: a name the module also binds in another way is
  *unresolved* (:attr:`LibraryNames.unresolved`).  They are read for every
  module; whether a library's contracts are audited is the reader's choice.

``from <module> import *`` from a module other than ``custodes`` may bind any
name; :meth:`ModuleScope.shadowing_line` reports it for every name, but it does
not make the bare contract-decorator names foreign (``from typing import *``
next to ``@requires`` is common and harmless).

Nothing is imported or executed.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, Literal

__all__ = [
    "CLAUSE_DECORATORS",
    "CONTRACT_DECORATORS",
    "CONTRACT_LIBRARIES",
    "CONTRACT_MODULES",
    "LIBRARY_DECORATORS",
    "ContractLibrary",
    "DecoratorVariable",
    "LibraryDecorator",
    "LibraryNames",
    "ModuleScope",
    "bound_names",
    "dotted_name",
    "global_declarations",
    "module_level_statements",
]

CONTRACT_DECORATORS = frozenset({"requires", "ensures", "invariant", "spec_meta"})
"""Canonical names of all contract decorators in :mod:`custodes.contracts`."""

CLAUSE_DECORATORS = frozenset({"requires", "ensures", "invariant"})
"""The contract decorators that add a clause (``spec_meta`` only adds metadata)."""

CONTRACT_MODULES = frozenset({"custodes", "custodes.contracts"})
"""Modules that export the contract decorators."""

ContractLibrary = Literal["deal", "icontract"]
"""A Python contract library whose decorators Custodes can read (ADR 0026)."""

CONTRACT_LIBRARIES: Final[tuple[ContractLibrary, ...]] = ("deal", "icontract")
"""Every :data:`ContractLibrary`, sorted."""

LIBRARY_DECORATORS: Final[Mapping[ContractLibrary, frozenset[str]]] = {
    "deal": frozenset(
        {
            "chain",
            "dispatch",
            "ensure",
            "example",
            "has",
            "inherit",
            "inv",
            "post",
            "pre",
            "pure",
            "raises",
            "reason",
            "safe",
        }
    ),
    "icontract": frozenset({"ensure", "invariant", "require", "snapshot"}),
}
"""The members of each library that attach a contract when applied as decorators."""

_LIBRARY_HELPERS: Final[Mapping[ContractLibrary, frozenset[str]]] = {
    "deal": frozenset({"implies"}),
    "icontract": frozenset(),
}
"""Other members a contract's lambda may call (``deal.implies(a, b)``)."""

_CUSTODES_EXPORTS: dict[str, frozenset[str]] = {
    "custodes": CONTRACT_DECORATORS
    | {"ContractMetadata", "ContractViolation", "get_contracts", "contracts", "__version__"},
    "custodes.contracts": CONTRACT_DECORATORS
    | {
        "METADATA_ATTRIBUTE",
        "RUNTIME_CHECK_ENV",
        "ContractMetadata",
        "ContractViolation",
        "get_contracts",
        "normalize_domain_bounds",
        "runtime_check_enabled",
    },
}
"""Names ``from <module> import name`` can import from Custodes without failing."""

_DYNAMIC_FUNCTIONS = frozenset({"globals", "vars", "setattr", "delattr", "exec", "eval"})
"""Builtins whose call can rebind module globals or builtins at run time."""

_NAMESPACE_FUNCTIONS = frozenset({"globals", "vars", "locals"})
"""Builtins returning a namespace mapping (module-level ``locals()`` is ``globals()``)."""

_CALLED_BY_NAME = _DYNAMIC_FUNCTIONS | {"locals"}
"""Names whose calls :func:`_dynamic_code` examines."""

_READ_ONLY_METHODS = frozenset({"get", "keys", "items", "values", "copy", "__contains__"})
"""Methods of a namespace mapping that do not change it."""

_COPYING_CALLS = frozenset({"len", "list", "sorted", "dict", "set", "tuple", "frozenset", "iter"})
"""Builtins that only read a mapping passed to them."""

_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_NEW_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
"""Nodes whose children do not run where the node does (their bodies are other scopes)."""
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def module_level_statements(body: Iterable[ast.stmt]) -> Iterator[ast.stmt]:
    """Yield module-scope statements in source order (pre-order, iteratively).

    Descends into compound statements (``if``, ``for``, ``while``, ``with``,
    ``try``, ``match``) but not into function or class bodies, which are other
    scopes.
    """
    stack: list[ast.stmt] = list(reversed(list(body)))
    while stack:
        stmt = stack.pop()
        yield stmt
        if isinstance(stmt, _SCOPES):
            continue
        nested: list[ast.stmt] = []
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.stmt):
                nested.append(child)
            elif isinstance(child, (ast.ExceptHandler, ast.match_case)):
                nested.extend(child.body)
        stack.extend(reversed(nested))


def bound_names(stmt: ast.stmt) -> Iterator[str]:
    """Names ``stmt`` binds in the scope that contains it.

    Statements nested inside ``stmt`` are not included (visit them separately,
    e.g. with :func:`module_level_statements`).  Expressions evaluated in the
    containing scope are included: decorators, default values and annotations of
    a ``def``, class bases, lambda defaults, and assignment expressions anywhere
    outside a nested function or lambda body (an assignment expression in a
    comprehension binds in the containing scope; the comprehension's own loop
    variables do not).
    """
    stack: list[tuple[ast.AST, bool]] = [(stmt, False)]
    while stack:
        node, in_comprehension = stack.pop()
        if node is not stmt and isinstance(node, ast.stmt):
            continue  # nested statements are visited by the caller
        if isinstance(node, _SCOPES):
            yield node.name
            stack.extend((child, in_comprehension) for child in _evaluated_in_enclosing(node))
            continue
        if isinstance(node, ast.Lambda):
            outer = [*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]
            stack.extend((child, in_comprehension) for child in outer)
            continue
        if isinstance(node, ast.AnnAssign) and node.value is None:
            continue  # `X: int` binds nothing
        if isinstance(node, ast.NamedExpr):
            if isinstance(node.target, ast.Name):
                yield node.target.id
            stack.append((node.value, in_comprehension))
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if not in_comprehension:
                yield node.id
        elif isinstance(node, ast.alias) and node.name != "*":
            yield node.asname or node.name.partition(".")[0]
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            yield node.name
        elif isinstance(node, ast.MatchMapping) and node.rest:
            yield node.rest
        inside = in_comprehension or isinstance(node, _COMPREHENSIONS)
        stack.extend((child, inside) for child in ast.iter_child_nodes(node))


def _evaluated_in_enclosing(
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
) -> list[ast.expr]:
    """Parts of a ``def``/``class`` statement evaluated in the enclosing scope."""
    parts: list[ast.expr] = list(node.decorator_list)
    if isinstance(node, ast.ClassDef):
        parts.extend(node.bases)
        parts.extend(keyword.value for keyword in node.keywords)
        return parts
    args = node.args
    parts.extend(args.defaults)
    parts.extend(d for d in args.kw_defaults if d is not None)
    every = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    every.extend(a for a in (args.vararg, args.kwarg) if a is not None)
    parts.extend(a.annotation for a in every if a.annotation is not None)
    if node.returns is not None:
        parts.append(node.returns)
    return parts


def global_declarations(tree: ast.AST) -> dict[str, int]:
    """Names declared ``global`` anywhere in ``tree`` -> line of the first declaration."""
    return _TreeFacts.of(tree).declared


@dataclass
class _TreeFacts:
    """What one :func:`ast.walk` of a module collects for :class:`ModuleScope`.

    Attributes:
        declared: As :func:`global_declarations`.
        builtins_names: Names bound to the ``builtins`` module (``__builtins__`` too).
        sys_names: Names bound to the ``sys`` module by ``import sys [as ...]``.
        sys_modules_imports: Lines of ``from sys import modules`` / ``from sys import *``.
        calls: Calls of a name (or an attribute of a name) spelled like a dynamic
            builtin (:data:`_DYNAMIC_FUNCTIONS`, ``locals``).
        attributes: Attribute nodes named ``modules`` or assigned/deleted.
        subscripts: Subscripts of a name that are assigned or deleted.
    """

    declared: dict[str, int] = field(default_factory=dict)
    builtins_names: set[str] = field(default_factory=lambda: {"__builtins__"})
    sys_names: set[str] = field(default_factory=set)
    sys_modules_imports: list[int] = field(default_factory=list)
    calls: list[ast.Call] = field(default_factory=list)
    attributes: list[ast.Attribute] = field(default_factory=list)
    subscripts: list[ast.Subscript] = field(default_factory=list)

    @classmethod
    def of(cls, tree: ast.AST) -> _TreeFacts:
        """Walk ``tree`` once (iteratively) and collect the facts."""
        facts = cls()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if (isinstance(func, ast.Name) and func.id in _CALLED_BY_NAME) or (
                    isinstance(func, ast.Attribute)
                    and func.attr in _CALLED_BY_NAME
                    and isinstance(func.value, ast.Name)
                ):
                    facts.calls.append(node)
            elif isinstance(node, ast.Attribute):
                if node.attr == "modules" or isinstance(node.ctx, (ast.Store, ast.Del)):
                    facts.attributes.append(node)
            elif isinstance(node, ast.Subscript):
                if isinstance(node.ctx, (ast.Store, ast.Del)) and isinstance(node.value, ast.Name):
                    facts.subscripts.append(node)
            elif isinstance(node, ast.Global):
                for name in node.names:
                    facts.declared.setdefault(name, node.lineno)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "builtins":
                        facts.builtins_names.add(alias.asname or alias.name)
                    elif alias.name == "sys":
                        facts.sys_names.add(alias.asname or alias.name)
            elif (
                isinstance(node, ast.ImportFrom)
                and node.level == 0
                and node.module == "sys"
                and any(alias.name in ("modules", "*") for alias in node.names)
            ):
                facts.sys_modules_imports.append(node.lineno)
        return facts


@dataclass(frozen=True)
class DecoratorVariable:
    """A module-level ``NAME = <contract decorator call>``, used as ``@NAME``.

    Attributes:
        kind: The canonical contract decorator called (``"ensures"``, ...).
        call: The call node (its arguments are the clause, as for ``@ensures(...)``).
        line: Line of the assignment.
    """

    kind: str
    call: ast.Call
    line: int


@dataclass(frozen=True)
class LibraryDecorator:
    """A decorator of a contract library: ``@deal.pre(...)``, ``@icontract.require(...)``, ...

    Attributes:
        library: The library.
        name: The member applied (``"pre"``, ``"require"``, ``"safe"``, ...), which
            need not be one of :data:`LIBRARY_DECORATORS` (the reader decides).
        call: The call holding the decorator's arguments; ``None`` for a bare
            decorator (``@deal.safe``).  For a decorator variable it is the call in
            the variable's assignment.
        line: Line of the decorator.
    """

    library: ContractLibrary
    name: str
    call: ast.Call | None
    line: int


@dataclass(frozen=True)
class LibraryNames:
    """What a module's names refer to in the contract libraries (see the module docstring).

    Attributes:
        members: Local name -> ``(library, member)`` (``from deal import pre as p``).
        modules: Local name -> library (``import deal``, ``import icontract as ic``).
        variables: Local name -> ``(library, member, call)`` for a module-level
            ``positive = deal.pre(lambda x: x > 0)``, used as ``@positive``.
        unresolved: Local name -> ``(library, why)`` for a name bound to the library
            and also otherwise, so it may not be the library's when it is used.
    """

    members: Mapping[str, tuple[ContractLibrary, str]] = field(default_factory=dict)
    modules: Mapping[str, ContractLibrary] = field(default_factory=dict)
    variables: Mapping[str, tuple[ContractLibrary, str, ast.Call]] = field(default_factory=dict)
    unresolved: Mapping[str, tuple[ContractLibrary, str]] = field(default_factory=dict)


@dataclass(frozen=True)
class ModuleScope:
    """What the names of one module's global scope refer to.

    Attributes:
        bindings: Module-scope name -> lines (ascending) of the statements that
            bind it, including ``global`` declarations in functions.
        star_imports: Lines of ``from <module> import *`` from modules other than
            ``custodes``/``custodes.contracts``.
        decorator_functions: Local name -> canonical contract decorator it refers to
            (imports, the ``try``/``except ImportError`` fallback idiom, and
            module-level aliases such as ``pre = requires``).
        decorator_modules: Local name -> ``"custodes"`` or ``"custodes.contracts"``.
        decorator_variables: Local name -> the contract decorator *call* it is
            bound to (``increases = ensures("result > x")``, used as ``@increases``).
        unresolved_contracts: Local name -> why it may or may not refer to a
            Custodes contract decorator (bound to one and also otherwise).
        global_declarations: Name -> line of the first ``global`` declaration of
            it in a function (it may be rebound whenever that function runs).
        dynamic_code: ``(line, what)`` for each piece of module code that can
            rebind names at run time without a plain binding (see the module
            docstring), in source order.
        dynamic_writes: Module globals such code may write by a literal name.
        writes_any_global: Line of the first such code that may write any module
            global (non-literal name, ``exec``/``eval``), or ``None``.
        libraries: The names that refer to ``icontract`` or ``deal`` (ADR 0026).
    """

    bindings: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    star_imports: tuple[int, ...] = ()
    decorator_functions: Mapping[str, str] = field(
        default_factory=lambda: {name: name for name in CONTRACT_DECORATORS}
    )
    decorator_modules: Mapping[str, str] = field(default_factory=lambda: {"custodes": "custodes"})
    decorator_variables: Mapping[str, DecoratorVariable] = field(default_factory=dict)
    unresolved_contracts: Mapping[str, str] = field(default_factory=dict)
    global_declarations: Mapping[str, int] = field(default_factory=dict)
    dynamic_code: tuple[tuple[int, str], ...] = ()
    dynamic_writes: frozenset[str] = frozenset()
    writes_any_global: int | None = None
    libraries: LibraryNames = field(default_factory=LibraryNames)

    @classmethod
    def empty(cls) -> ModuleScope:
        """The scope of a module that binds nothing (bare contract names are Custodes')."""
        return cls()

    @classmethod
    def from_source(cls, source: str) -> ModuleScope:
        """Parse ``source`` and read its scope.

        Raises:
            SyntaxError, ValueError, RecursionError, MemoryError: as :func:`ast.parse`
                does for source it cannot parse.
        """
        return cls.from_tree(ast.parse(source))

    @classmethod
    def from_tree(cls, tree: ast.Module) -> ModuleScope:
        """Read the scope of a parsed module."""
        lines: dict[str, list[int]] = {}
        ours_functions: dict[str, set[str]] = {}
        ours_modules: dict[str, set[str]] = {}
        ours_lines: dict[str, int] = {}
        other: dict[str, int] = {}  # name -> first line binding it other than to Custodes
        star_imports: list[int] = []
        statements = list(_statements_with_fallbacks(tree.body))
        for stmt, fallback in statements:
            imported = _custodes_imports(stmt)
            for name in bound_names(stmt):
                lines.setdefault(name, []).append(stmt.lineno)
                # In the handler of `try: from custodes import x` / `except ImportError:`,
                # a binding of `x` never runs when Custodes is installed.
                if name not in imported and name not in fallback:
                    other.setdefault(name, stmt.lineno)
            for name, (kind, target) in imported.items():
                lines.setdefault(name, []).append(stmt.lineno)
                registry = ours_functions if kind == "function" else ours_modules
                registry.setdefault(name, set()).add(target)
                ours_lines.setdefault(name, stmt.lineno)
            if (
                isinstance(stmt, ast.ImportFrom)
                and any(a.name == "*" for a in stmt.names)
                and not (stmt.level == 0 and stmt.module in CONTRACT_MODULES)
            ):
                star_imports.append(stmt.lineno)
        facts = _TreeFacts.of(tree)
        declared = facts.declared
        for name, line in declared.items():
            lines.setdefault(name, []).append(line)
            other.setdefault(name, line)

        unresolved: dict[str, str] = {}

        def unambiguous(registry: dict[str, set[str]]) -> dict[str, str]:
            """Local names bound only to one custodes target and never otherwise."""
            resolved: dict[str, str] = {}
            for local, targets in registry.items():
                if len(targets) == 1 and local not in other:
                    resolved[local] = next(iter(targets))
                    continue
                how = (
                    f"also bound otherwise at line {other[local]}"
                    if local in other
                    else "bound to different Custodes objects"
                )
                unresolved[local] = (
                    f"`{local}` is imported from Custodes at line {ours_lines[local]} but "
                    f"{how}, so it may not be Custodes' when the decorator runs"
                )
            return resolved

        functions = {n: n for n in CONTRACT_DECORATORS if n not in lines}
        functions.update(unambiguous(ours_functions))
        modules = {"custodes": "custodes"} if "custodes" not in lines else {}
        modules.update(unambiguous(ours_modules))
        variables = _decorator_variables(tree, statements, lines, functions, modules, unresolved)
        dynamic, writes, any_write = _dynamic_code(tree, lines, facts)
        libraries = _library_names(tree, statements, lines, declared)
        return cls(
            bindings={name: tuple(sorted(set(found))) for name, found in lines.items()},
            star_imports=tuple(star_imports),
            decorator_functions=functions,
            decorator_modules=modules,
            decorator_variables=variables,
            unresolved_contracts=unresolved,
            global_declarations=declared,
            dynamic_code=tuple(dynamic),
            dynamic_writes=frozenset(writes),
            writes_any_global=any_write,
            libraries=libraries,
        )

    def library_member(self, node: ast.expr) -> tuple[ContractLibrary, str] | None:
        """``(library, member)`` if ``node`` names a member of a contract library, else ``None``.

        ``deal.pre`` (with ``import deal``, or ``import deal as d`` and ``d.pre``) and
        a name imported from the library (``from deal import pre``) resolve; a
        decorator variable does not (see :meth:`library_decorator`).
        """
        if isinstance(node, ast.Name):
            return self.libraries.members.get(node.id)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            library = self.libraries.modules.get(node.value.id)
            if library is not None:
                return library, node.attr
        return None

    def library_decorator(self, decorator: ast.expr) -> LibraryDecorator | None:
        """The contract-library decorator a whole decorator expression applies, or ``None``.

        ``@deal.pre(...)``, ``@pre(...)`` (imported from deal), a bare ``@deal.safe``
        and a decorator variable ``@positive`` resolve.  Calling a decorator
        variable (``@positive(...)``) does not.
        """
        line = decorator.lineno
        if isinstance(decorator, ast.Call):
            callee = decorator.func
            if isinstance(callee, ast.Name) and callee.id in self.libraries.variables:
                return None
            member = self.library_member(callee)
            if member is None:
                return None
            return LibraryDecorator(member[0], member[1], decorator, line)
        if isinstance(decorator, ast.Name) and decorator.id in self.libraries.variables:
            library, name, call = self.libraries.variables[decorator.id]
            return LibraryDecorator(library, name, call, line)
        member = self.library_member(decorator)
        if member is None:
            return None
        return LibraryDecorator(member[0], member[1], None, line)

    def unresolved_library(self, node: ast.expr) -> tuple[ContractLibrary, str] | None:
        """``(library, why)`` if ``node`` (a decorator or callee) starts with an unresolved name."""
        callee = node.func if isinstance(node, ast.Call) else node
        while isinstance(callee, ast.Attribute):
            callee = callee.value
        if not isinstance(callee, ast.Name):
            return None
        return self.libraries.unresolved.get(callee.id)

    def resolve_decorator(self, callee: ast.expr) -> str | None:
        """Canonical contract-decorator name of a decorator callee, or ``None`` if foreign.

        ``callee`` is the called part of ``@callee(...)`` (or a bare ``@callee``);
        :meth:`decorator_kind` handles whole decorator expressions, including
        decorator variables.
        """
        if isinstance(callee, ast.Name):
            return self.decorator_functions.get(callee.id)
        if not isinstance(callee, ast.Attribute) or callee.attr not in CONTRACT_DECORATORS:
            return None
        dotted = dotted_name(callee.value)
        if dotted is None:
            return None
        head, _, rest = dotted.partition(".")
        module = self.decorator_modules.get(head)
        if module is None:
            return None
        full = f"{module}.{rest}" if rest else module
        return callee.attr if full in CONTRACT_MODULES else None

    def decorator_kind(self, decorator: ast.expr) -> str | None:
        """Canonical contract decorator a whole decorator expression applies, or ``None``.

        ``@requires(...)``, ``@cu.ensures(...)`` and a bare ``@requires`` resolve
        through :meth:`resolve_decorator`; a bare ``@increases`` resolves through
        :attr:`decorator_variables`.  Calling a decorator variable
        (``@increases(...)``) is not a contract decorator.
        """
        if isinstance(decorator, ast.Call):
            callee = decorator.func
            if isinstance(callee, ast.Name) and callee.id in self.decorator_variables:
                return None
            return self.resolve_decorator(callee)
        kind = self.resolve_decorator(decorator)
        if kind is None and isinstance(decorator, ast.Name):
            variable = self.decorator_variables.get(decorator.id)
            if variable is not None:
                return variable.kind
        return kind

    def unresolved_decorator(self, decorator: ast.expr) -> str | None:
        """Why ``decorator`` may or may not be a Custodes contract decorator (else ``None``)."""
        callee = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(callee, ast.Attribute):
            if callee.attr not in CONTRACT_DECORATORS:
                return None
            dotted = dotted_name(callee.value)
            head = dotted.partition(".")[0] if dotted is not None else None
        else:
            head = callee.id if isinstance(callee, ast.Name) else None
        if head is None:
            return None
        return self.unresolved_contracts.get(head)

    def shadowing_line(self, name: str) -> int | None:
        """First line at which the module may bind ``name`` (``None`` if it never does).

        A star import from another module counts for every name.
        """
        candidates = [*self.bindings.get(name, ()), *self.star_imports]
        return min(candidates) if candidates else None

    def rebinding_after(self, name: str, line: int) -> str | None:
        """How the module may rebind ``name`` after line ``line`` (``None`` if it cannot).

        A plain binding after ``line`` comes first (``"rebound at line N"``), then
        a ``global name`` declaration anywhere (``"declared `global` at line N"``):
        the function containing it may run, and rebind the name, at any time.
        Star imports are not considered (see :attr:`star_imports`).
        """
        later = [found for found in self.bindings.get(name, ()) if found > line]
        if later:
            return f"rebound at line {later[0]}"
        declared = self.global_declarations.get(name)
        if declared is not None:
            return f"declared `global` at line {declared}"
        return None


def _statements_with_fallbacks(
    body: Iterable[ast.stmt],
) -> Iterator[tuple[ast.stmt, frozenset[str]]]:
    """Module-scope statements in source order, with the Custodes names they fall back for.

    Like :func:`module_level_statements`; each statement comes with the names
    whose binding in it is an import fallback: it is inside an ``except``
    handler of a ``try`` whose body only imports existing Custodes names, so it
    never runs when Custodes is installed.
    """
    stack: list[tuple[ast.stmt, frozenset[str]]] = [(s, frozenset()) for s in reversed(list(body))]
    while stack:
        stmt, fallback = stack.pop()
        yield stmt, fallback
        if isinstance(stmt, _SCOPES):
            continue
        handler_fallback = fallback
        if isinstance(stmt, (ast.Try, ast.TryStar)):
            handler_fallback = fallback | _fallback_names(stmt)
        nested: list[tuple[ast.stmt, frozenset[str]]] = []
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.stmt):
                nested.append((child, fallback))
            elif isinstance(child, ast.ExceptHandler):
                nested.extend((s, handler_fallback) for s in child.body)
            elif isinstance(child, ast.match_case):
                nested.extend((s, fallback) for s in child.body)
        stack.extend(reversed(nested))


def _fallback_names(stmt: ast.Try | ast.TryStar) -> frozenset[str]:
    """Names a ``try`` body imports from Custodes, if that is all it does (else empty).

    Such a body cannot raise when Custodes is installed, so its handlers never run.
    """
    names: set[str] = set()
    for inner in stmt.body:
        if isinstance(inner, ast.Import):
            if not all(a.name in CONTRACT_MODULES for a in inner.names):
                return frozenset()
        elif isinstance(inner, ast.ImportFrom):
            exports = _CUSTODES_EXPORTS.get(inner.module or "") if inner.level == 0 else None
            if exports is None or not all(a.name == "*" or a.name in exports for a in inner.names):
                return frozenset()
        else:
            return frozenset()
        names.update(bound_names(inner))
        names.update(_custodes_imports(inner))
    return frozenset(names)


def _decorator_variables(
    tree: ast.Module,
    statements: Sequence[tuple[ast.stmt, frozenset[str]]],
    lines: Mapping[str, Sequence[int]],
    functions: dict[str, str],
    modules: Mapping[str, str],
    unresolved: dict[str, str],
) -> dict[str, DecoratorVariable]:
    """Resolve ``pre = requires`` aliases (into ``functions``) and decorator variables.

    A name qualifies when its only binding is one assignment directly in the
    module body; any other name bound to a contract decorator (or a call of one)
    is recorded in ``unresolved``.
    """
    scope = ModuleScope(decorator_functions=functions, decorator_modules=modules)
    top_level = {id(stmt) for stmt in tree.body}
    variables: dict[str, DecoratorVariable] = {}
    for stmt, _ in statements:
        value: ast.expr | None
        if isinstance(stmt, ast.Assign):
            targets, value = list(stmt.targets), stmt.value
        elif isinstance(stmt, ast.AnnAssign):
            targets, value = [stmt.target], stmt.value
        else:
            continue
        if value is None:
            continue
        called = isinstance(value, ast.Call)
        kind = scope.resolve_decorator(value.func if isinstance(value, ast.Call) else value)
        if kind is None:
            continue
        simple = all(isinstance(t, ast.Name) for t in targets)
        for name in (n for t in targets for n in _target_names(t)):
            bound = list(lines.get(name, ()))  # one entry per binding statement
            if simple and id(stmt) in top_level and bound == [stmt.lineno]:
                if called:
                    assert isinstance(value, ast.Call)
                    variables[name] = DecoratorVariable(kind, value, stmt.lineno)
                else:
                    functions[name] = kind
                unresolved.pop(name, None)
                continue
            others = [b for b in bound if b != stmt.lineno]
            where = (
                f"also bound at line {others[0]}"
                if others
                else "bound more than once"
                if len(bound) > 1
                else "not by a plain assignment directly in the module body"
            )
            unresolved[name] = (
                f"`{name}` is bound to Custodes' `{kind}` at line {stmt.lineno} but {where}, "
                "so it may not be that decorator when it is used"
            )
    return variables


def _target_names(target: ast.expr) -> Iterator[str]:
    """Names an assignment target binds (iterative)."""
    stack = [target]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Name):
            yield node.id
        elif isinstance(node, (ast.Tuple, ast.List)):
            stack.extend(node.elts)
        elif isinstance(node, ast.Starred):
            stack.append(node.value)


def _dynamic_code(
    tree: ast.Module, lines: Mapping[str, Sequence[int]], facts: _TreeFacts
) -> tuple[list[tuple[int, str]], set[str], int | None]:
    """Module code that may rebind names at run time (see :attr:`ModuleScope.dynamic_code`).

    ``facts`` are the module's imports of ``builtins`` and ``sys`` and the
    candidate nodes, from one walk of ``tree``.  Returns ``(dynamic_code,
    written, writes_any)``: the findings in source order, the module globals
    written by a literal name, and the line of the first statement that may
    write any module global.
    """
    found = [(line, "imports `sys.modules`") for line in facts.sys_modules_imports]
    written: set[str] = set()
    writes_any: list[int] = list(facts.sys_modules_imports)
    if "__builtins__" in lines:
        found.append((min(lines["__builtins__"]), "binds `__builtins__`"))
    builtins_names = facts.builtins_names
    sys_names = facts.sys_names
    functions = {
        stmt.name for stmt in tree.body if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    contexts: dict[int, tuple[bool, ast.AST | None]] | None = None
    for call in facts.calls:
        name = _called_builtin(call, builtins_names)
        if name not in _DYNAMIC_FUNCTIONS and name != "locals":
            continue
        if contexts is None:
            contexts = _call_contexts(tree)
        module_level, parent = contexts[id(call)]
        if name in _DYNAMIC_FUNCTIONS or module_level:
            found.append((call.lineno, f"calls `{name}()`"))
            _namespace_writes(call, str(name), module_level, parent, written, writes_any)
    for node in facts.attributes:
        head = node.value
        if node.attr == "modules" and isinstance(head, ast.Name) and head.id in sys_names:
            found.append((node.lineno, "uses `sys.modules`"))
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            if isinstance(head, ast.Name) and head.id in builtins_names | functions:
                found.append((node.lineno, f"assigns `{head.id}.{node.attr}`"))
            elif node.attr.startswith("__") and node.attr.endswith("__"):
                found.append((node.lineno, f"assigns the attribute `{node.attr}`"))
            if _mentions_sys_modules(head, sys_names):
                written.add(node.attr)
    for subscript in facts.subscripts:
        assert isinstance(subscript.value, ast.Name)  # collected only for a name
        if subscript.value.id in builtins_names:
            found.append((subscript.lineno, f"assigns an item of `{subscript.value.id}`"))
    found.sort()
    return found, written, min(writes_any, default=None)


def _call_contexts(tree: ast.Module) -> dict[int, tuple[bool, ast.AST | None]]:
    """``id(call)`` -> (whether it runs at module level, its parent) for every call in ``tree``.

    Code in a ``def``, ``lambda`` or ``class`` body does not run at module level
    (one iterative pass).
    """
    contexts: dict[int, tuple[bool, ast.AST | None]] = {}
    stack: list[tuple[ast.AST, bool, ast.AST | None]] = [(tree, True, None)]
    while stack:
        node, module_level, parent = stack.pop()
        if isinstance(node, ast.Call):
            contexts[id(node)] = (module_level, parent)
        inner = module_level and not isinstance(node, _NEW_SCOPES)
        stack.extend((child, inner, node) for child in ast.iter_child_nodes(node))
    return contexts


def _called_builtin(node: ast.Call, builtins_names: set[str]) -> str | None:
    """``"setattr"`` for ``setattr(...)`` or ``builtins.setattr(...)``, else the plain name."""
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id in builtins_names
    ):
        return func.attr
    return None


def _namespace_writes(
    call: ast.Call,
    name: str,
    module_level: bool,
    parent: ast.AST | None,
    written: set[str],
    writes_any: list[int],
) -> None:
    """Record the module globals a dynamic call may write (by name, or any).

    ``parent`` is the node ``call`` is a child of (``None`` for none).
    """
    line = call.lineno
    if name in ("exec", "eval"):
        writes_any.append(line)
        return
    if name in ("setattr", "delattr"):
        target = call.args[1] if len(call.args) > 1 else None
        if isinstance(target, ast.Constant) and isinstance(target.value, str):
            written.add(target.value)
        elif module_level:
            writes_any.append(line)
        return
    if name in _NAMESPACE_FUNCTIONS:
        if isinstance(parent, ast.Subscript) and parent.value is call:
            key = parent.slice
            if isinstance(parent.ctx, ast.Load):
                return
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                written.add(key.value)
                return
        elif _reads_only(call, parent):
            return
        writes_any.append(line)


def _reads_only(call: ast.Call, parent: ast.AST | None) -> bool:
    """Is the namespace mapping ``call`` returns only read where it is used?"""
    if isinstance(parent, ast.Attribute) and parent.value is call:
        return parent.attr in _READ_ONLY_METHODS
    if isinstance(parent, ast.comprehension) and parent.iter is call:
        return True
    if isinstance(parent, (ast.For, ast.AsyncFor)) and parent.iter is call:
        return True
    if isinstance(parent, ast.Compare) and call in parent.comparators:
        return all(isinstance(op, (ast.In, ast.NotIn)) for op in parent.ops)
    if isinstance(parent, ast.Call) and call in parent.args:
        return isinstance(parent.func, ast.Name) and parent.func.id in _COPYING_CALLS
    return False


def _mentions_sys_modules(node: ast.expr, sys_names: set[str]) -> bool:
    """Does ``node`` contain ``sys.modules`` (for a name bound to the ``sys`` module)?"""
    return any(
        isinstance(sub, ast.Attribute)
        and sub.attr == "modules"
        and isinstance(sub.value, ast.Name)
        and sub.value.id in sys_names
        for sub in ast.walk(node)
    )


def dotted_name(node: ast.expr) -> str | None:
    """``"a.b.c"`` for a chain of attribute accesses on a name, else ``None`` (iterative)."""
    parts: list[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    parts.append(current.id)
    return ".".join(reversed(parts))


def _custodes_imports(stmt: ast.stmt) -> dict[str, tuple[str, str]]:
    """Local names an import statement binds to Custodes objects.

    Returns local name -> ``("function", canonical decorator)`` or
    ``("module", "custodes" | "custodes.contracts")``.
    """
    found: dict[str, tuple[str, str]] = {}
    if isinstance(stmt, ast.Import):
        for alias in stmt.names:
            if alias.asname is not None:
                if alias.name in CONTRACT_MODULES:
                    found[alias.asname] = ("module", alias.name)
            elif alias.name.partition(".")[0] == "custodes":
                found["custodes"] = ("module", "custodes")
    elif isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and stmt.module in CONTRACT_MODULES:
        for alias in stmt.names:
            local = alias.asname or alias.name
            if alias.name == "*":
                found.update({name: ("function", name) for name in CONTRACT_DECORATORS})
            elif alias.name in CONTRACT_DECORATORS:
                found[local] = ("function", alias.name)
            elif stmt.module == "custodes" and alias.name == "contracts":
                found[local] = ("module", "custodes.contracts")
    return found


def _library_of(name: str) -> ContractLibrary | None:
    """The contract library a top-level module name is, if any."""
    if name == "deal":
        return "deal"
    if name == "icontract":
        return "icontract"
    return None


def _library_imports(stmt: ast.stmt) -> dict[str, tuple[str, ContractLibrary, str]]:
    """Local names an import binds to a contract library: ``("module"|"member", library, member)``."""
    found: dict[str, tuple[str, ContractLibrary, str]] = {}
    if isinstance(stmt, ast.Import):
        for alias in stmt.names:
            top = alias.name.partition(".")[0]
            library = _library_of(top)
            if library is None:
                continue
            if alias.asname is None:
                found[top] = ("module", library, "")
            elif alias.name == top:
                found[alias.asname] = ("module", library, "")
    elif isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and stmt.module is not None:
        library = _library_of(stmt.module)
        if library is None:
            return found
        for alias in stmt.names:
            if alias.name == "*":
                members = LIBRARY_DECORATORS[library] | _LIBRARY_HELPERS[library]
                found.update({name: ("member", library, name) for name in members})
            else:
                found[alias.asname or alias.name] = ("member", library, alias.name)
    return found


def _library_names(
    tree: ast.Module,
    statements: Sequence[tuple[ast.stmt, frozenset[str]]],
    lines: Mapping[str, Sequence[int]],
    declared: Mapping[str, int],
) -> LibraryNames:
    """Resolve the names that refer to ``icontract`` or ``deal`` (see :class:`LibraryNames`)."""
    registry: dict[str, set[tuple[str, ContractLibrary, str]]] = {}
    first: dict[str, int] = {}
    other: dict[str, int] = {}  # name -> first line binding it other than to a library
    for stmt, _ in statements:
        imported = _library_imports(stmt)
        for name in bound_names(stmt):
            if name not in imported:
                other.setdefault(name, stmt.lineno)
        for name, target in imported.items():
            registry.setdefault(name, set()).add(target)
            first.setdefault(name, stmt.lineno)
    for name, line in declared.items():
        other.setdefault(name, line)
    members: dict[str, tuple[ContractLibrary, str]] = {}
    modules: dict[str, ContractLibrary] = {}
    unresolved: dict[str, tuple[ContractLibrary, str]] = {}
    for local, imported_as in registry.items():
        kind, library, member = min(imported_as)
        if len(imported_as) == 1 and local not in other:
            if kind == "module":
                modules[local] = library
            else:
                members[local] = (library, member)
            continue
        how = (
            f"also bound otherwise at line {other[local]}"
            if local in other
            else f"imported from {library} as different objects"
        )
        unresolved[local] = (
            library,
            f"`{local}` is imported from {library} at line {first[local]} but {how}, so it "
            f"may not be {library}'s when the decorator runs",
        )
    scope = ModuleScope(libraries=LibraryNames(members=members, modules=modules))
    top_level = {id(stmt) for stmt in tree.body}
    variables: dict[str, tuple[ContractLibrary, str, ast.Call]] = {}
    for stmt, _ in statements:
        value: ast.expr | None
        if isinstance(stmt, ast.Assign):
            targets, value = list(stmt.targets), stmt.value
        elif isinstance(stmt, ast.AnnAssign):
            targets, value = [stmt.target], stmt.value
        else:
            continue
        if not isinstance(value, ast.Call):
            continue
        applied = scope.library_member(value.func)
        if applied is None or applied[1] not in LIBRARY_DECORATORS[applied[0]]:
            continue
        library, member = applied
        simple = all(isinstance(t, ast.Name) for t in targets)
        for name in (n for t in targets for n in _target_names(t)):
            bound = list(lines.get(name, ()))
            if simple and id(stmt) in top_level and bound == [stmt.lineno]:
                variables[name] = (library, member, value)
                continue
            others = [b for b in bound if b != stmt.lineno]
            where = (
                f"also bound at line {others[0]}"
                if others
                else "bound more than once"
                if len(bound) > 1
                else "not by a plain assignment directly in the module body"
            )
            unresolved[name] = (
                library,
                f"`{name}` is bound to `{library}.{member}(...)` at line {stmt.lineno} but "
                f"{where}, so it may not be that contract when it is used",
            )
    return LibraryNames(members, modules, variables, unresolved)
