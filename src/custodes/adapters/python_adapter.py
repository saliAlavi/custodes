"""Static extraction of spec'd functions from Python source.

The module is read with :mod:`ast` only: it is never imported or executed, so a
file that prints, raises or imports missing packages at import time loads like
any other.

What is read:

* **Functions**: ``def``\\ s directly in the module body.  A function is
  *spec'd* if it has at least one contract clause; others are skipped silently.
  An ``async def`` with contracts is an error.  A contract is never dropped
  silently: a method, a nested function or a function defined inside a
  module-level ``if``/``try``/``with``/``for``/``while``/``match`` block that has
  a clause decorator or docstring clauses, and a call of a clause decorator
  anywhere else (``ensures("...")(g)``, a decorator factory), is one
  :class:`~custodes.errors.SpecParseError` naming the function (its qualified
  name, e.g. ``Account.withdraw``) and what to do.
* **Decorator contracts**: ``@requires(...)``, ``@ensures(...)``,
  ``@invariant(...)`` with one string-literal argument (positional or
  ``expr=``), spelled as a bare name, ``custodes.requires``,
  ``custodes.contracts.requires``, through a module alias (``import custodes as
  cu`` → ``cu.requires``), a renamed import (``from custodes import requires as
  pre``), a module-level alias (``pre = requires``) or a decorator variable
  (``increases = ensures("result > x")`` then ``@increases``; the clause is read
  from that call).  A bare canonical name counts unless the module binds that name
  in any other way (imports it from another package, defines or assigns it); the
  ``try: from custodes import ensures`` / ``except ImportError:`` fallback idiom
  counts as Custodes'.  A decorator name bound both to a Custodes contract
  decorator and otherwise (e.g. ``ensures = None`` later) is an error on each
  function it decorates.  See :class:`~custodes.ir.module_scope.ModuleScope`,
  which the symbolic translator uses too.  ``@spec_meta(nondeterministic=...,
  domain_bounds=...)`` is read from literal keyword arguments (stacked
  ``@spec_meta`` are merged).
* **Docstring contracts**: docstring lines ``requires: <expr>``,
  ``ensures: <expr>``, ``invariant: <expr>``, optionally with a leading colon
  (``:requires: x > 0``).  Following lines indented deeper than the clause line
  continue it; indentation is measured as Python's docstring handling
  (:func:`inspect.cleandoc`) does, with tabs expanded to multiples of 8 columns.
  The lines are joined with spaces; in a clause with continuation lines a ``#``
  comment ends at its own line (it is removed before joining, as Python reads the
  lines inside parentheses).  Docstring clauses follow the decorator clauses of
  the same kind.
* **Module constants**: ``NAME = <literal>`` / ``NAME: T = <literal>`` at module
  level (``int``, finite ``float``, ``bool``, ``str``, also negative numbers),
  provided the name is never rebound elsewhere at module level (also not by an
  assignment expression in a comprehension, and not possibly by a later ``from
  <module> import *``), via ``global``, or by dynamic code
  (``globals()["NAME"] = ...``, ``setattr(sys.modules[__name__], "NAME", ...)``;
  ``exec``/``eval`` or a non-literal name make no name a constant).  They are
  inlined into clauses and stored on the implementation; a ``str`` constant with a
  lone surrogate is not stored on the implementation (it cannot be serialised),
  and a clause that uses it is an error.

* **Contract libraries** (opt-in, ADR 0026): with ``icontract`` or ``deal`` in
  :attr:`~custodes.adapters.base.AdapterOptions.contract_libraries`, their
  decorators (``@icontract.require(lambda x: x > 0)``, ``@deal.post(lambda r: r >
  0)``, ...) are read as clauses too, in decorator order with the other clauses
  (:mod:`custodes.adapters.library_contracts` says which ones and how).  A
  library that is not enabled is not read: a function whose only contracts are
  its decorators is skipped and counted in
  :attr:`~custodes.adapters.base.AdapterResult.unread_contracts`, and a function
  that also has Custodes clauses is an error (auditing part of a contract would
  report the rest as complete).

Every clause gets a :class:`~custodes.ir.schema.SourceSpan` (path, line of its
decorator or docstring line).  A function that cannot be loaded (bad clause,
unsupported annotation, non-literal decorator argument, nesting too deep to
analyse, redefined or possibly rebound later, ...) yields one
:class:`~custodes.errors.SpecParseError` with path and line, while the other
functions still load.  ``Implementation.function_source`` is the ``def``'s text
exactly as in the module (never dedented).  A module Python cannot parse
(syntax error, nesting beyond the parser's limits, invalid characters) yields a
single file-level error.
"""

from __future__ import annotations

import ast
import io
import math
import re
import tokenize
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import NamedTuple, TypeAlias

from custodes.adapters.base import AdapterOptions, AdapterResult, read_bytes
from custodes.adapters.library_contracts import ACCEPTED_DECORATORS, library_clause
from custodes.contracts import normalize_domain_bounds
from custodes.errors import AdapterError, CustodesError, SpecParseError
from custodes.ir.module_scope import (
    CONTRACT_DECORATORS,
    LIBRARY_DECORATORS,
    ContractLibrary,
    LibraryDecorator,
    ModuleScope,
    bound_names,
    module_level_statements,
)
from custodes.ir.parser import (
    RESERVED_NAMES,
    TOO_DEEPLY_NESTED,
    ClauseSource,
    build_spec,
    has_lone_surrogate,
    params_from_arguments,
    parse_annotation,
    parse_clause,
    safe_unparse,
)
from custodes.ir.schema import (
    ClauseKind,
    ConstValue,
    FunctionUnit,
    Implementation,
    Param,
    SourceSpan,
    SpecIR,
    SpecMeta,
    TypeInfo,
)

__all__ = [
    "CONTRACT_DECORATORS",
    "PythonAdapter",
    "implementation_from_source",
    "load_python_source",
]

CLAUSE_DECORATORS: dict[str, ClauseKind] = {
    "requires": ClauseKind.REQUIRES,
    "ensures": ClauseKind.ENSURES,
    "invariant": ClauseKind.INVARIANT,
}
"""Decorators that add a clause, by canonical name."""

_DOCSTRING_CLAUSE = re.compile(r":?(requires|ensures|invariant):(.*)")
_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+\Z")
_SPEC_META_ARGUMENTS = frozenset({"nondeterministic", "domain_bounds"})
_MAX_LITERAL_DEPTH = 32
"""Deepest container nesting read from a literal (deeper values are not literals)."""
_TAB_SIZE = 8
"""Tab stops for docstring indentation, as :func:`inspect.cleandoc` (and Python's tokenizer)."""
_PARSE_FAILURES = (SyntaxError, ValueError, RecursionError, MemoryError)
"""What :func:`ast.parse` raises for source it cannot parse (ValueError: null bytes,
lone surrogates; RecursionError/MemoryError: nesting beyond CPython's parser limits)."""

_FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


class PythonAdapter:
    """Loads spec'd functions from Python source without importing it."""

    suffixes: tuple[str, ...] = (".py",)

    def __init__(self, options: AdapterOptions | None = None) -> None:
        """Create the adapter; ``options.contract_libraries`` are read too (ADR 0026)."""
        self.libraries = (options or AdapterOptions()).contract_libraries

    def load_source(self, source: str, *, origin: str | None = None) -> AdapterResult:
        """Extract every spec'd module-level function of ``source``.

        Args:
            source: Python module text.
            origin: Path reported in locations, errors and ``Implementation.module_path``.

        Returns:
            Units in source order, plus one error per function (or a single error
            for a file with a syntax error).
        """
        return _extract(
            source, origin=origin, module_path=origin, libraries=self.libraries
        ).result()

    def load_path(self, path: Path | str) -> AdapterResult:
        """Read a Python file (honouring its encoding declaration) and extract its units.

        Locations carry the path as given; ``Implementation.module_path`` is the
        resolved absolute path, so the sandbox can find sibling modules.

        Raises:
            AdapterError: if the file cannot be read or decoded.
        """
        path = Path(path)
        source = _read_python_file(path)
        return _extract(
            source, origin=str(path), module_path=str(path.resolve()), libraries=self.libraries
        ).result()


def load_python_source(
    source: str,
    *,
    origin: str | None = None,
    fn_name: str | None = None,
    contract_libraries: frozenset[ContractLibrary] = frozenset(),
) -> list[FunctionUnit]:
    """Strictly load spec'd functions from Python source.

    Args:
        source: Python module text.
        origin: Path reported in locations and errors.
        fn_name: Load only this function; errors in other functions are ignored.
        contract_libraries: Contract libraries whose decorators are read too (ADR 0026).

    Returns:
        The loaded units in source order (exactly the ``fn_name`` units if given).

    Raises:
        SpecParseError: the first error (a syntax error, or a function that cannot
            be loaded), or if ``fn_name`` is not a spec'd module-level function.

    Example:
        >>> units = load_python_source(
        ...     "from custodes import ensures\\n"
        ...     "@ensures('result > x')\\n"
        ...     "def inc(x: int) -> int:\\n"
        ...     "    return x + 1\\n"
        ... )
        >>> [u.spec.name for u in units]
        ['inc']
    """
    extraction = _extract(source, origin=origin, module_path=origin, libraries=contract_libraries)
    if extraction.file_errors:
        raise extraction.file_errors[0]
    outcomes = extraction.outcomes
    if fn_name is not None:
        outcomes = [o for o in outcomes if o.name == fn_name]
        if not outcomes:
            reason = (
                f"function `{fn_name}` has no contract"
                if fn_name in extraction.function_names
                else f"no module-level function `{fn_name}`"
            )
            raise SpecParseError(reason, path=origin)
    for outcome in outcomes:
        if outcome.error is not None:
            raise outcome.error
    return [o.unit for o in outcomes if o.unit is not None]


def implementation_from_source(
    source: str, fn_name: str, *, origin: str | None = None
) -> Implementation:
    """Build the :class:`Implementation` of the module-level ``def fn_name`` in ``source``.

    Unlike :func:`load_python_source`, the function needs no contract: this is
    how a reference implementation is paired with a spec written elsewhere
    (the benchmark's RLVR reward).  The module is read statically, as for every
    other function: module constants, the ``def``'s source (decorators
    included) and its line are recorded exactly as the adapter records them.
    When the module defines ``fn_name`` more than once, the last definition is
    used, because that is the one that runs.

    Args:
        source: Python module text.
        fn_name: Name of the module-level function.
        origin: Path reported in errors and used as ``Implementation.module_path``.

    Raises:
        SpecParseError: if the module cannot be parsed, has no module-level
            ``def fn_name``, or defines it with ``async def``.

    Example:
        >>> impl = implementation_from_source("def inc(x: int) -> int:\\n    return x + 1\\n", "inc")
        >>> impl.function_name, impl.lineno
        ('inc', 1)
    """
    try:
        tree = ast.parse(source, filename=origin or "<unknown>")
        module = _ModuleReader(source, tree, origin=origin, module_path=origin)
    except _PARSE_FAILURES as exc:
        raise _file_error(exc, origin) from None
    definitions = [
        stmt
        for stmt in tree.body
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name == fn_name
    ]
    if not definitions:
        raise SpecParseError(f"no module-level function `{fn_name}`", path=origin)
    fn = definitions[-1]
    if isinstance(fn, ast.AsyncFunctionDef):
        raise SpecParseError(
            f"`{fn_name}`: async functions are not supported", path=origin, line=fn.lineno
        )
    return module._implementation(fn)


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Outcome:
    """The result of loading one spec'd function: a unit or an error (``line`` orders them)."""

    name: str
    unit: FunctionUnit | None = None
    error: SpecParseError | None = None
    line: int = 0


@dataclass(frozen=True)
class _Extraction:
    """Everything read from one module."""

    file_errors: list[SpecParseError] = field(default_factory=list)
    outcomes: list[_Outcome] = field(default_factory=list)
    function_names: frozenset[str] = frozenset()
    unread_contracts: dict[ContractLibrary, int] = field(default_factory=dict)

    def result(self) -> AdapterResult:
        return AdapterResult(
            units=[o.unit for o in self.outcomes if o.unit is not None],
            errors=[*self.file_errors, *(o.error for o in self.outcomes if o.error is not None)],
            unread_contracts=dict(sorted(self.unread_contracts.items())),
        )


def _extract(
    source: str,
    *,
    origin: str | None,
    module_path: str | None,
    libraries: frozenset[ContractLibrary] = frozenset(),
) -> _Extraction:
    try:
        tree = ast.parse(source, filename=origin or "<unknown>")
        module = _ModuleReader(
            source, tree, origin=origin, module_path=module_path, libraries=libraries
        )
    except _PARSE_FAILURES as exc:
        return _Extraction(file_errors=[_file_error(exc, origin)])
    functions = [s for s in tree.body if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))]
    outcomes: list[_Outcome] = []
    for fn in functions:
        line = min([fn.lineno, *(d.lineno for d in fn.decorator_list)])
        try:
            unit = module.load_function(fn)
        except SpecParseError as error:
            outcomes.append(_Outcome(name=fn.name, error=error, line=line))
            continue
        except (RecursionError, MemoryError):
            too_deep = SpecParseError(
                f"`{fn.name}`: {TOO_DEEPLY_NESTED}", path=origin, line=fn.lineno
            )
            outcomes.append(_Outcome(name=fn.name, error=too_deep, line=line))
            continue
        if unit is not None:
            outcomes.append(_Outcome(name=fn.name, unit=unit, line=line))
    try:
        outcomes.extend(module.unaudited_contracts())
    except (RecursionError, MemoryError):
        scan_error = SpecParseError(
            f"cannot look for contracts outside module-level functions: {TOO_DEEPLY_NESTED}",
            path=origin,
        )
        outcomes.append(_Outcome(name="<module>", error=scan_error))
    outcomes.sort(key=lambda outcome: outcome.line)
    return _Extraction(
        outcomes=outcomes,
        function_names=frozenset(f.name for f in functions),
        unread_contracts=module.unread_contracts,
    )


def _file_error(exc: Exception, origin: str | None) -> SpecParseError:
    """The single file-level error for a module that cannot be parsed or analysed."""
    if isinstance(exc, SyntaxError):
        return SpecParseError(f"invalid Python syntax: {exc.msg}", path=origin, line=exc.lineno)
    if isinstance(exc, (RecursionError, MemoryError)):
        reason = "the module is nested too deeply for Python's parser"
    elif isinstance(exc, UnicodeError):
        reason = "the source contains a character that is not valid Unicode (a lone surrogate)"
    else:
        reason = str(exc)
    return SpecParseError(f"cannot parse the module: {reason}", path=origin)


class _Clause(NamedTuple):
    """A clause found in a decorator or docstring, before parsing."""

    kind: ClauseKind
    text: str
    line: int
    source: ClauseSource


class _DocstringClause(NamedTuple):
    """A contract found in a docstring: kind, joined text and its first/last source line."""

    kind: str
    text: str
    line: int
    end_line: int


class _ModuleReader:
    """Module-wide facts (imports, constants, rebinding) and per-function loading."""

    def __init__(
        self,
        source: str,
        tree: ast.Module,
        *,
        origin: str | None,
        module_path: str | None,
        libraries: frozenset[ContractLibrary] = frozenset(),
    ) -> None:
        self.source = source
        self.lines = _LINE.findall(source)
        self.origin = origin
        self.module_path = module_path
        self.tree = tree
        self.scope = ModuleScope.from_tree(tree)
        self.constants = _module_constants(tree, self.scope)
        self.libraries = libraries
        self.unread_contracts: dict[ContractLibrary, int] = {}

    # -- errors --------------------------------------------------------------

    def _error(self, fn: _FunctionNode, line: int | None, message: str) -> SpecParseError:
        prefix = f"`{fn.name}`: "
        # Parser messages about signatures already start with the function name.
        return SpecParseError(prefix + message.removeprefix(prefix), path=self.origin, line=line)

    # -- one function ---------------------------------------------------------

    def load_function(self, fn: _FunctionNode) -> FunctionUnit | None:
        """Load ``fn``; ``None`` if it has no contract clause.

        Raises:
            SpecParseError: if the function has contracts but cannot be loaded.
        """
        decorators: list[tuple[str, ast.expr, ast.Call | None] | LibraryDecorator] = []
        unresolved: list[tuple[ast.expr, str]] = []
        unread: list[LibraryDecorator] = []
        for dec in fn.decorator_list:
            kind = self.scope.decorator_kind(dec)
            if kind is not None:
                decorators.append((kind, dec, self._decorator_call(dec)))
                continue
            found = self.scope.library_decorator(dec)
            if found is not None:
                (decorators if found.library in self.libraries else unread).append(found)
                continue
            reason = self.scope.unresolved_decorator(dec)
            library_reason = self.scope.unresolved_library(dec)
            if reason is None and library_reason is not None:
                reason = library_reason[1] if library_reason[0] in self.libraries else None
            if reason is not None:
                unresolved.append((dec, reason))
        docstring_lines = list(self._docstring_clause_lines(fn))
        # Like `@spec_meta`, a library marker that says nothing about values
        # (`@deal.safe`) does not make a function contracted on its own.
        unread = [d for d in unread if (d.library, d.name) not in ACCEPTED_DECORATORS]
        if (
            not docstring_lines
            and not unresolved
            and not any(
                (entry.library, entry.name) not in ACCEPTED_DECORATORS
                if isinstance(entry, LibraryDecorator)
                else entry[0] in CLAUSE_DECORATORS
                for entry in decorators
            )
        ):
            for library in sorted({found.library for found in unread}):
                self.unread_contracts[library] = self.unread_contracts.get(library, 0) + 1
            return None
        if isinstance(fn, ast.AsyncFunctionDef):
            raise self._error(fn, fn.lineno, "async functions are not supported")
        if unread:
            found = unread[0]
            raise self._error(
                fn,
                found.line,
                f"decorator `@{found.library}.{found.name}` is a {found.library} contract, "
                f"which is read only with `--libraries {found.library}`; auditing the rest of "
                "the contract without it would report a partial contract as complete, so "
                "this function is not audited",
            )
        if unresolved:
            dec, reason = unresolved[0]
            raise self._error(
                fn,
                dec.lineno,
                f"decorator `@{safe_unparse(dec)}`: {reason}; Custodes cannot tell whether "
                "it attaches a contract, so this function is not audited.  Bind the "
                "decorator's name only by importing it from custodes (a `try:` ... "
                "`except ImportError:` fallback is fine) and never rebind it",
            )
        rebound = self.scope.rebinding_after(fn.name, fn.lineno)
        if rebound is not None and rebound.startswith("rebound"):
            line = rebound.rpartition(" ")[2]
            raise self._error(
                fn,
                fn.lineno,
                f"redefined or reassigned at line {line}; only the last definition "
                "runs, so this one cannot be audited",
            )
        if rebound is not None:
            raise self._error(
                fn,
                fn.lineno,
                f"{rebound} in a function, which may rebind `{fn.name}` whenever it runs; "
                "the function that runs may then not be this one, so it cannot be audited.  "
                "Do not rebind a contracted function",
            )

        clauses: list[_Clause] = []
        meta = SpecMeta()
        bound_lines: dict[str, int] = {}  # domain-bounded parameter -> its @spec_meta line
        parameter_names = [arg.arg for arg in (*fn.args.posonlyargs, *fn.args.args)]
        read: list[ContractLibrary] = []
        for entry in decorators:
            if isinstance(entry, LibraryDecorator):
                read.append(entry.library)
                clauses.extend(self._library_clauses(fn, entry, parameter_names))
                continue
            kind, dec, call = entry
            if call is None:
                raise self._error(fn, dec.lineno, f"`@{kind}` must be called with arguments")
            if kind == "spec_meta":
                meta = self._merge_meta(fn, meta, call)
                bound_lines = {
                    name: bound_lines.get(name, call.lineno) for name in meta.domain_bounds
                }
            else:
                clauses.append(self._decorator_clause(fn, kind, call))
        clauses.extend(self._docstring_clause(fn, found) for found in docstring_lines)

        params, return_type = self._signature(fn)
        spec = self._build_spec(fn, params, return_type, clauses, meta, bound_lines)
        implementation = self._implementation(fn, tuple(sorted(set(read))))
        return FunctionUnit(spec=spec, implementation=implementation)

    def _library_clauses(
        self, fn: _FunctionNode, found: LibraryDecorator, parameters: list[str]
    ) -> list[_Clause]:
        """The clause a contract-library decorator adds (none for an accepted marker)."""
        try:
            clause = library_clause(found, parameters, self.scope)
        except SpecParseError as exc:
            raise self._error(fn, exc.line, str(exc)) from None
        if clause is None:
            return []
        dec = next(d for d in fn.decorator_list if d.lineno == found.line)
        span = self._span(dec)
        return [_Clause(clause.kind, clause.text, clause.line, ClauseSource(clause.text, span))]

    # -- decorators -----------------------------------------------------------

    def _decorator_call(self, dec: ast.expr) -> ast.Call | None:
        """The call holding a contract decorator's arguments (``None`` for a bare ``@requires``).

        For a decorator variable (``@increases`` with ``increases = ensures(...)``)
        it is the call in the variable's assignment.
        """
        if isinstance(dec, ast.Call):
            return dec
        if isinstance(dec, ast.Name):
            variable = self.scope.decorator_variables.get(dec.id)
            if variable is not None:
                return variable.call
        return None

    def _span(self, node: ast.AST) -> SourceSpan:
        return SourceSpan(
            path=self.origin,
            line=getattr(node, "lineno", None),
            column=getattr(node, "col_offset", None),
            end_line=getattr(node, "end_lineno", None),
        )

    def _decorator_clause(self, fn: _FunctionNode, kind: str, dec: ast.Call) -> _Clause:
        arguments = list(dec.args)
        for keyword in dec.keywords:
            if keyword.arg != "expr":
                name = f"`{keyword.arg}`" if keyword.arg else "`**` unpacking"
                raise self._error(fn, dec.lineno, f"@{kind} does not take {name}")
            arguments.append(keyword.value)
        if len(arguments) != 1:
            raise self._error(fn, dec.lineno, f"@{kind} takes exactly one clause string")
        node = arguments[0]
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            raise self._error(
                fn,
                dec.lineno,
                f"@{kind} argument must be a string literal, got `{safe_unparse(node)}`",
            )
        text = node.value.strip()
        if not text:
            raise self._error(fn, dec.lineno, f"@{kind} clause is empty")
        span = self._span(dec)
        return _Clause(CLAUSE_DECORATORS[kind], text, dec.lineno, ClauseSource(text, span))

    def _merge_meta(self, fn: _FunctionNode, meta: SpecMeta, dec: ast.Call) -> SpecMeta:
        if dec.args:
            raise self._error(fn, dec.lineno, "@spec_meta takes keyword arguments only")
        nondeterministic = meta.nondeterministic
        bounds = dict(meta.domain_bounds)
        for keyword in dec.keywords:
            if keyword.arg not in _SPEC_META_ARGUMENTS:
                name = f"`{keyword.arg}`" if keyword.arg else "`**` unpacking"
                raise self._error(fn, dec.lineno, f"@spec_meta does not take {name}")
            try:
                value = _literal(keyword.value)
            except _NotLiteral as exc:
                raise self._error(
                    fn,
                    dec.lineno,
                    f"@spec_meta argument `{keyword.arg}` must be a literal, "
                    f"got `{safe_unparse(exc.node)}`",
                ) from None
            if keyword.arg == "nondeterministic":
                if not isinstance(value, bool):
                    raise self._error(
                        fn,
                        dec.lineno,
                        f"@spec_meta `nondeterministic` must be a bool, got {value!r}",
                    )
                nondeterministic = nondeterministic or value
                continue
            try:
                new_bounds = normalize_domain_bounds(value)
            except (TypeError, ValueError) as exc:
                raise self._error(fn, dec.lineno, f"@spec_meta {exc}") from None
            for name, bound in new_bounds.items():
                if name in bounds:
                    raise self._error(fn, dec.lineno, f"domain bounds for `{name}` are given twice")
                bounds[name] = bound
        return SpecMeta(nondeterministic=nondeterministic, domain_bounds=bounds)

    # -- docstring ------------------------------------------------------------

    def _docstring_clause_lines(self, fn: _FunctionNode) -> Iterator[_DocstringClause]:
        """Yield each contract of ``fn``'s docstring, joined with its continuation lines.

        A continuation line is a non-blank line, indented deeper than the clause
        line, that is not itself a clause line.  Indentation is measured with tabs
        expanded to multiples of :data:`_TAB_SIZE` columns, as
        :func:`inspect.cleandoc` does.  The lines of a multi-line clause are read as
        Python reads them inside parentheses: a ``#`` comment ends at its own line.
        """
        if not fn.body:
            return
        first = fn.body[0]
        if not (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)):
            return
        node = first.value
        docstring = node.value
        if not isinstance(docstring, str):
            return
        doc_lines = docstring.split("\n")
        end_line = node.end_lineno if node.end_lineno is not None else node.lineno
        # Without escaped newlines (`\n` written in the literal), docstring line i
        # is source line node.lineno + i; otherwise locate the line by its text.
        exact = len(doc_lines) == end_line - node.lineno + 1

        def indentation(index: int) -> int:
            """Indentation (in columns, tabs expanded) of docstring line ``index``."""
            # The first docstring line follows the quotes: use the statement's column.
            if index == 0:
                return self._column(first)
            raw = doc_lines[index].expandtabs(_TAB_SIZE)
            return len(raw) - len(raw.lstrip())

        search_from = node.lineno
        index = 0
        while index < len(doc_lines):
            match = _DOCSTRING_CLAUSE.fullmatch(doc_lines[index].strip())
            if match is None:
                index += 1
                continue
            parts = [match.group(2).strip()]
            last = index
            while last + 1 < len(doc_lines):
                following = doc_lines[last + 1].strip()
                if (
                    not following
                    or indentation(last + 1) <= indentation(index)
                    or _DOCSTRING_CLAUSE.fullmatch(following)
                ):
                    break
                parts.append(following)
                last += 1
            if exact:
                line, final = node.lineno + index, node.lineno + last
            else:
                found = self._find_line(doc_lines[index].strip(), search_from, end_line)
                line = final = found or node.lineno
                search_from = line
            if len(parts) > 1:
                parts = _without_comments(parts)
            yield _DocstringClause(match.group(1), " ".join(p for p in parts if p), line, final)
            index = last + 1

    def _column(self, node: ast.stmt) -> int:
        """Display column of ``node`` in its source line, tabs expanded (as for docstrings)."""
        if not 1 <= node.lineno <= len(self.lines):
            return node.col_offset
        prefix = self.lines[node.lineno - 1].encode("utf-8")[: node.col_offset]
        return len(prefix.decode("utf-8", errors="ignore").expandtabs(_TAB_SIZE))

    def _find_line(self, text: str, first: int, last: int) -> int | None:
        for number in range(first, last + 1):
            if number - 1 < len(self.lines) and text in self.lines[number - 1]:
                return number
        return None

    def _docstring_clause(self, fn: _FunctionNode, found: _DocstringClause) -> _Clause:
        kind, text, line = found.kind, found.text, found.line
        if not text:
            raise self._error(fn, line, f"docstring `{kind}:` line has no expression")
        span = SourceSpan(path=self.origin, line=line, end_line=found.end_line)
        return _Clause(CLAUSE_DECORATORS[kind], text, line, ClauseSource(text, span))

    # -- signature and spec -----------------------------------------------------

    def _signature(self, fn: _FunctionNode) -> tuple[list[Param], TypeInfo]:
        try:
            params = params_from_arguments(fn.args, function_name=fn.name)
        except CustodesError as exc:
            raise self._error(fn, self._failing_parameter_line(fn), str(exc)) from None
        context = f"return type of `{fn.name}`"
        try:
            return_type = parse_annotation(fn.returns, context=context)
        except CustodesError as exc:
            line = fn.returns.lineno if fn.returns is not None else fn.lineno
            raise self._error(fn, line, str(exc)) from None
        return params, return_type

    @staticmethod
    def _failing_parameter_line(fn: _FunctionNode) -> int:
        """Line of the first parameter whose annotation is unsupported (else the def line)."""
        args = fn.args
        if args.vararg or args.kwarg or args.kwonlyargs or args.posonlyargs:
            return fn.lineno
        for arg in args.args:
            try:
                parse_annotation(arg.annotation, context=f"parameter `{arg.arg}`")
            except CustodesError:
                return (arg.annotation or arg).lineno
        return fn.lineno

    def _build_spec(
        self,
        fn: _FunctionNode,
        params: list[Param],
        return_type: TypeInfo,
        clauses: Sequence[_Clause],
        meta: SpecMeta,
        bound_lines: dict[str, int],
    ) -> SpecIR:
        def of_kind(kind: ClauseKind) -> list[ClauseSource]:
            return [c.source for c in clauses if c.kind is kind]

        try:
            return build_spec(
                fn.name,
                params,
                return_type,
                requires=of_kind(ClauseKind.REQUIRES),
                ensures=of_kind(ClauseKind.ENSURES),
                invariants=of_kind(ClauseKind.INVARIANT),
                meta=meta,
                constants=self.constants,
                location=self._span(fn),
            )
        except CustodesError as exc:
            line, message = self._diagnose(fn, params, return_type, clauses, meta, bound_lines)
            raise self._error(fn, line, message or str(exc)) from None

    def _diagnose(
        self,
        fn: _FunctionNode,
        params: list[Param],
        return_type: TypeInfo,
        clauses: Sequence[_Clause],
        meta: SpecMeta,
        bound_lines: dict[str, int],
    ) -> tuple[int, str | None]:
        """Find which part of a spec failed to build: signature, a domain bound or a clause.

        Re-runs :func:`build_spec` on one part at a time, so the rules stay in the
        parser and the error gets the line of the part that broke them.
        """
        try:
            build_spec(fn.name, params, return_type)
        except CustodesError as exc:
            return fn.lineno, str(exc)
        for name, bound in meta.domain_bounds.items():
            try:
                build_spec(fn.name, params, return_type, meta=SpecMeta(domain_bounds={name: bound}))
            except CustodesError as exc:
                return bound_lines.get(name, fn.lineno), str(exc)
        for clause in clauses:
            try:
                parse_clause(
                    clause.text, clause.kind, params, return_type, constants=self.constants
                )
            except CustodesError as exc:
                return clause.line, f"invalid {clause.kind.value} clause: {exc}"
        return fn.lineno, None

    # -- contracts outside module-level functions ---------------------------------

    def unaudited_contracts(self) -> list[_Outcome]:
        """One error per function whose contract would not be audited (none is dropped silently).

        Python attaches a contract wherever a clause decorator runs, but Custodes
        audits only ``def``\\ s directly in the module body.  Reported, each with
        the function's qualified name: a method, a nested function or a function
        inside a module-level ``if``/``for``/``while``/``with``/``try``/``match``
        block with a clause decorator (or one that may be: an unresolved name) or
        docstring clauses; and a call of a clause decorator that is not a
        decorator (``ensures("...")(g)``, a decorator factory), reported for the
        enclosing function or class, or the name a module-level statement assigns.
        A name that is local where the code runs (a parameter called ``requires``)
        is not Custodes'.
        """
        return _ContractScan(self).run()

    # -- implementation -------------------------------------------------------

    def _implementation(
        self, fn: _FunctionNode, libraries: tuple[ContractLibrary, ...] = ()
    ) -> Implementation:
        first = min([fn.lineno, *(d.lineno for d in fn.decorator_list)])
        last = fn.end_lineno if fn.end_lineno is not None else fn.lineno
        # A string with a lone surrogate cannot be serialised (JSON, cache keys); a
        # clause using such a constant is rejected by the parser instead.
        constants = {
            name: value
            for name, value in self.constants.items()
            if not (isinstance(value, str) and has_lone_surrogate(value))
        }
        return Implementation(
            function_name=fn.name,
            # Verbatim: module-level defs start at column 0, and dedenting would also
            # change whitespace-only lines inside string literals.
            function_source="".join(self.lines[first - 1 : last]),
            module_source=self.source,
            module_path=self.module_path,
            lineno=fn.lineno,
            constants=constants,
            contract_libraries=libraries,
        )


@dataclass(frozen=True)
class _Where:
    """Where code runs, for :class:`_ContractScan`.

    ``owner`` names the enclosing function or class (qualified, as
    ``__qualname__``), or what a module-level statement assigns (``<module>``
    otherwise).  ``shadowed`` are the names local where the code runs (they hide
    module-level contract decorators); ``inherited`` are those a nested function
    sees (a class body passes none of its own).
    """

    owner: str
    kind: str  # "module" | "block" | "class" | "function"
    block: str | None = None
    shadowed: frozenset[str] = frozenset()
    inherited: frozenset[str] = frozenset()


_BLOCKS: dict[type[ast.stmt], str] = {
    ast.If: "if",
    ast.For: "for",
    ast.AsyncFor: "async for",
    ast.While: "while",
    ast.With: "with",
    ast.AsyncWith: "async with",
    ast.Try: "try",
    ast.TryStar: "try",
    ast.Match: "match",
}
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_MAX_SNIPPET = 80


class _ContractScan:
    """Finds contracts Python would attach outside the module-level ``def``\\ s (iteratively)."""

    def __init__(self, reader: _ModuleReader) -> None:
        self._reader = reader
        self._scope = reader.scope
        # Calls that are decorators, or the call a decorator variable holds, are
        # judged with their function (or are clauses of it), not as stray calls.
        self._handled = {id(v.call) for v in self._scope.decorator_variables.values()}
        self._handled |= {id(call) for _, _, call in self._scope.libraries.variables.values()}
        self._libraries = reader.libraries
        self._reported: set[str] = set()
        self._outcomes: list[_Outcome] = []

    def run(self) -> list[_Outcome]:
        """Scan the module; return the errors in source order."""
        if not self._may_find_any():
            return []
        module = _Where("<module>", "module")
        stack: list[tuple[ast.AST, _Where]] = [
            (stmt, replace(module, owner=_owner_of(stmt)))
            for stmt in reversed(self._reader.tree.body)
        ]
        while stack:
            node, where = stack.pop()
            stack.extend(reversed(self._visit(node, where)))
        return self._outcomes

    def _may_find_any(self) -> bool:
        """Whether the scan can report anything: one cheap pass over the module.

        True if some call could be a clause decorator, or some function that is
        not directly in the module body has a clause decorator (possibly an
        unresolved one) or docstring clauses -- the same tests as
        :meth:`_call` and :meth:`_contract_marker`, without the local names that
        hide a decorator and the calls that are decorators (which only remove
        reports).  Most modules have none, and the scan proper (which tracks the
        local names of every scope) is skipped.
        """
        top_level = {id(stmt) for stmt in self._reader.tree.body}
        for node in ast.walk(self._reader.tree):
            if isinstance(node, ast.Call):
                stray = _head_name(node.func) is not None and self._clause_call(node) is not None
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                stray = id(node) not in top_level and self._contract_marker(node, None) is not None
            else:
                continue
            if stray:
                return True
        return False

    def _visit(self, node: ast.AST, where: _Where) -> list[tuple[ast.AST, _Where]]:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return self._function(node, where)
        if isinstance(node, ast.ClassDef):
            return self._class(node, where)
        if isinstance(node, ast.Lambda):
            inner = replace(where, shadowed=where.shadowed | _parameter_names(node.args))
            defaults = [*node.args.defaults, *(d for d in node.args.kw_defaults if d)]
            return [*((d, where) for d in defaults), (node.body, inner)]
        if isinstance(node, _COMPREHENSIONS):
            targets = {n for g in node.generators for n in _target_names(g.target)}
            inner = replace(where, shadowed=where.shadowed | targets)
            return [(child, inner) for child in ast.iter_child_nodes(node)]
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Call):
            # `increases = ensures(...)` that cannot be resolved is reported on each
            # function it decorates (an unresolved decorator), not as a stray call.
            assigned = node.targets if isinstance(node, ast.Assign) else [node.target]
            if all(
                isinstance(t, ast.Name)
                and (
                    t.id in self._scope.unresolved_contracts
                    or t.id in self._scope.libraries.unresolved
                )
                for t in assigned
            ):
                self._handled.add(id(node.value))
        if isinstance(node, ast.Call):
            self._call(node, where)
        if where.kind == "module" and type(node) in _BLOCKS:
            assert isinstance(node, ast.stmt)
            block = f"a module-level `{_BLOCKS[type(node)]}` block (line {node.lineno})"
            where = replace(where, kind="block", block=block)
        return [(child, where) for child in ast.iter_child_nodes(node)]

    def _function(self, fn: _FunctionNode, where: _Where) -> list[tuple[ast.AST, _Where]]:
        qualname = _qualname(where, fn.name)
        for dec in fn.decorator_list:
            if isinstance(dec, ast.Call):
                self._handled.add(id(dec))
        if where.kind != "module":
            marker = self._contract_marker(fn, where)
            if marker is not None:
                self._report_function(fn, qualname, where, marker)
        statements = list(module_level_statements(fn.body))
        local = {name for stmt in statements for name in bound_names(stmt)}
        local.update(
            stmt.target.id
            for stmt in statements
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
        )
        local -= {n for stmt in statements if isinstance(stmt, ast.Global) for n in stmt.names}
        shadowed = where.inherited | _parameter_names(fn.args) | local
        inner = _Where(qualname, "function", None, shadowed, shadowed)
        outer = _outer_parts(fn)
        return [*((part, where) for part in outer), *((stmt, inner) for stmt in fn.body)]

    def _class(self, cls: ast.ClassDef, where: _Where) -> list[tuple[ast.AST, _Where]]:
        qualname = _qualname(where, cls.name)
        names = {n for stmt in module_level_statements(cls.body) for n in bound_names(stmt)}
        inner = _Where(qualname, "class", None, where.inherited | names, where.inherited)
        outer = [*cls.decorator_list, *cls.bases, *(k.value for k in cls.keywords)]
        return [*((part, where) for part in outer), *((stmt, inner) for stmt in cls.body)]

    def _contract_marker(self, fn: _FunctionNode, where: _Where | None) -> str | None:
        """What makes ``fn`` contracted (a clause decorator or docstring clauses), if anything.

        A decorator whose name is local at ``where`` is not Custodes'; with
        ``where=None`` no name is taken as local.
        """
        for dec in fn.decorator_list:
            if where is not None and _head_name(dec) in where.shadowed:
                continue
            kind = self._scope.decorator_kind(dec)
            if kind in CLAUSE_DECORATORS or (
                kind is None and self._scope.unresolved_decorator(dec) is not None
            ):
                return f"`@{_snippet(dec)}`"
            if self._library_contract(dec):
                return f"`@{_snippet(dec)}`"
        if next(self._reader._docstring_clause_lines(fn), None) is not None:
            return "docstring contract clauses"
        return None

    def _report_function(
        self, fn: _FunctionNode, qualname: str, where: _Where, marker: str
    ) -> None:
        if where.kind == "class":
            why = (
                "contracts on methods are not audited (Custodes audits module-level "
                "functions only).  Put the contract on a module-level function that holds "
                "the logic (the method can call it), or remove it"
            )
        elif where.kind == "block":
            why = (
                f"the function is defined inside {where.block}, so whether this definition "
                "runs depends on run-time conditions and it is not audited.  Define the "
                "function directly at module level, or remove the contract"
            )
        else:
            why = (
                "contracts on nested functions are not audited (Custodes audits "
                "module-level functions only).  Define the function at module level, or "
                "remove the contract"
            )
        self._add(qualname, fn.lineno, f"has a contract ({marker}), but {why}")

    def _clause_call(self, node: ast.Call) -> tuple[str, str] | None:
        """``(what, shown)`` if ``node`` calls a clause decorator (or may: unresolved), else ``None``.

        ``what`` describes the call for a message, ``shown`` is the decorator name
        to suggest.  Local names are not considered (see :meth:`_call`).
        """
        func = node.func
        head = _head_name(func)
        kind = self._scope.resolve_decorator(func)
        if kind is None and isinstance(func, ast.Name):
            variable = self._scope.decorator_variables.get(func.id)
            kind = variable.kind if variable is not None else None
        if kind in CLAUSE_DECORATORS:
            return f"applies Custodes' `{kind}`", kind
        if kind is None and (reason := self._scope.unresolved_decorator(node)) is not None:
            what = f"calls `{head}`, which may be a Custodes contract decorator ({reason}),"
            return what, (func.attr if isinstance(func, ast.Attribute) else str(head))
        member = self._scope.library_member(func)
        if isinstance(func, ast.Name) and func.id in self._scope.libraries.variables:
            library, name, _ = self._scope.libraries.variables[func.id]
            member = (library, name)
        if (
            member is not None
            and member[0] in self._libraries
            and member[1] in LIBRARY_DECORATORS[member[0]]
        ):
            return f"applies {member[0]}'s `{member[1]}`", f"{member[0]}.{member[1]}"
        unresolved = self._scope.unresolved_library(node)
        if unresolved is not None and unresolved[0] in self._libraries:
            what = f"calls `{head}`, which may be a {unresolved[0]} contract ({unresolved[1]}),"
            return what, str(head)
        return None

    def _library_contract(self, dec: ast.expr) -> bool:
        """Whether ``dec`` is (or may be) a decorator of an enabled contract library."""
        found = self._scope.library_decorator(dec)
        if found is not None:
            return found.library in self._libraries
        unresolved = self._scope.unresolved_library(dec)
        return unresolved is not None and unresolved[0] in self._libraries

    def _call(self, node: ast.Call, where: _Where) -> None:
        """Report a call of a clause decorator that is not a decorator (a stray contract)."""
        if id(node) in self._handled:
            return
        head = _head_name(node.func)
        if head is None or head in where.shadowed:
            return
        clause = self._clause_call(node)
        if clause is None:
            return
        what, shown = clause
        self._add(
            where.owner,
            node.lineno,
            f"line {node.lineno} {what} outside a decorator of a module-level function "
            f"(`{_snippet(node)}`): Custodes cannot tell which function this contract is "
            "attached to, so it is not audited.  Write the contract as "
            f"`@{shown}(...)` directly above a module-level `def`",
        )

    def _add(self, name: str, line: int, message: str) -> None:
        if name in self._reported:
            return
        self._reported.add(name)
        error = SpecParseError(f"`{name}`: {message}", path=self._reader.origin, line=line)
        self._outcomes.append(_Outcome(name=name, error=error, line=line))


def _owner_of(stmt: ast.stmt) -> str:
    """The name a module-level statement defines or assigns (``<module>`` if none)."""
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return stmt.name
    targets: list[ast.expr] = []
    if isinstance(stmt, ast.Assign):
        targets = list(stmt.targets)
    elif isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
        targets = [stmt.target]
    for target in targets:
        if isinstance(target, ast.Name):
            return target.id
    return "<module>"


def _qualname(where: _Where, name: str) -> str:
    """``__qualname__`` of a ``def``/``class`` named ``name`` defined at ``where``."""
    if where.kind == "class":
        return f"{where.owner}.{name}"
    if where.kind == "function":
        return f"{where.owner}.<locals>.{name}"
    return name


def _head_name(node: ast.expr) -> str | None:
    """The name a decorator or callee starts with (``cu`` for ``cu.ensures(...)``)."""
    callee = node.func if isinstance(node, ast.Call) else node
    while isinstance(callee, ast.Attribute):
        callee = callee.value
    return callee.id if isinstance(callee, ast.Name) else None


def _parameter_names(args: ast.arguments) -> frozenset[str]:
    every = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    every.extend(a for a in (args.vararg, args.kwarg) if a is not None)
    return frozenset(a.arg for a in every)


def _outer_parts(fn: _FunctionNode) -> list[ast.expr]:
    """Parts of a ``def`` evaluated where it is defined: decorators, defaults, annotations."""
    args = fn.args
    parts: list[ast.expr] = [*fn.decorator_list, *args.defaults]
    parts.extend(d for d in args.kw_defaults if d is not None)
    every = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    every.extend(a for a in (args.vararg, args.kwarg) if a is not None)
    parts.extend(a.annotation for a in every if a.annotation is not None)
    if fn.returns is not None:
        parts.append(fn.returns)
    return parts


def _target_names(target: ast.expr) -> set[str]:
    """Names an assignment or loop target binds."""
    return {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}


def _snippet(node: ast.AST) -> str:
    """Short source text of ``node`` for a message."""
    text = " ".join(safe_unparse(node).split())
    return text if len(text) <= _MAX_SNIPPET else text[: _MAX_SNIPPET - 3] + "..."


def _without_comments(parts: Sequence[str]) -> list[str]:
    """The lines of a multi-line docstring clause, each without its ``#`` comment.

    The lines are tokenized as Python reads them inside parentheses (the clause
    is one expression continued over lines), so a ``#`` inside a string literal
    is kept and a comment ends at its own line.  Lines that do not tokenize are
    returned unchanged: the parser reports what is wrong with them.
    """
    text = "(" + "\n".join(parts) + "\n)"
    cuts: dict[int, int] = {}
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.COMMENT:
                row, column = token.start
                cuts[row - 1] = column - (1 if row == 1 else 0)  # the added "("
    except (tokenize.TokenError, SyntaxError):
        return list(parts)
    return [
        part[: cuts[index]].rstrip() if index in cuts else part for index, part in enumerate(parts)
    ]


# ---------------------------------------------------------------------------
# Module constants
# ---------------------------------------------------------------------------


def _module_constants(tree: ast.Module, scope: ModuleScope) -> dict[str, ConstValue]:
    """Module-level ``NAME = <literal>`` constants that are never rebound otherwise.

    A ``from <module> import *`` from a module other than Custodes
    (:attr:`ModuleScope.star_imports`) that runs after the (last) literal
    assignment may rebind any name, so such a name is not a constant; nor is a
    name dynamic code may write (:attr:`ModuleScope.dynamic_writes`), and no name
    is a constant when such code may write any global
    (:attr:`ModuleScope.writes_any_global`).
    """
    if scope.writes_any_global is not None:
        return {}
    literal: dict[str, ConstValue] = {}
    assigned_at: dict[str, int] = {}
    literal_statements: set[int] = set()
    for stmt in tree.body:
        assignment = _literal_assignment(stmt)
        if assignment is None:
            continue
        names, value = assignment
        for name in names:
            literal[name] = value
            assigned_at[name] = stmt.lineno
        literal_statements.add(id(stmt))
    # A name declared `global` in any function can change at runtime.
    tainted = set(scope.global_declarations) | scope.dynamic_writes
    for stmt in module_level_statements(tree.body):
        if id(stmt) not in literal_statements:
            tainted.update(bound_names(stmt))
    last_star = max(scope.star_imports, default=0)
    tainted.update(name for name, line in assigned_at.items() if line < last_star)
    return {
        name: value
        for name, value in literal.items()
        if name not in tainted and name not in RESERVED_NAMES
    }


def _literal_assignment(stmt: ast.stmt) -> tuple[list[str], ConstValue] | None:
    """``(names, value)`` if ``stmt`` assigns a scalar literal to plain names."""
    if isinstance(stmt, ast.Assign):
        targets, value_node = stmt.targets, stmt.value
    elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        targets, value_node = [stmt.target], stmt.value
    else:
        return None
    if not all(isinstance(t, ast.Name) for t in targets):
        return None
    try:
        value = _literal(value_node)
    except _NotLiteral:
        return None
    if not isinstance(value, (bool, int, float, str)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return [t.id for t in targets if isinstance(t, ast.Name)], value


# ---------------------------------------------------------------------------
# Literal reading (no eval, no ast.literal_eval)
# ---------------------------------------------------------------------------


class _NotLiteral(Exception):  # noqa: N818  (internal control flow, never escapes)
    """A node is not a supported literal; ``node`` is the offending sub-node."""

    def __init__(self, node: ast.AST) -> None:
        super().__init__(ast.dump(node))
        self.node = node


_LiteralValue: TypeAlias = (
    bool
    | int
    | float
    | str
    | tuple["_LiteralValue", ...]
    | list["_LiteralValue"]
    | dict["_LiteralValue", "_LiteralValue"]
    | None
)
"""A value :func:`_literal` can read from source."""


def _literal(node: ast.expr, depth: int = 0) -> _LiteralValue:
    """Read a literal: constants, signed numbers, tuples, lists and dicts of literals.

    Containers nested more than ``_MAX_LITERAL_DEPTH`` deep are not literals.
    """
    if depth > _MAX_LITERAL_DEPTH:
        raise _NotLiteral(node)
    if isinstance(node, ast.Constant):
        constant = node.value
        if constant is None or isinstance(constant, (bool, int, float, str)):
            return constant
        raise _NotLiteral(node)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        operand = node.operand
        if (
            isinstance(operand, ast.Constant)
            and isinstance(operand.value, (int, float))
            and not isinstance(operand.value, bool)
        ):
            return -operand.value if isinstance(node.op, ast.USub) else operand.value
        raise _NotLiteral(node)
    if isinstance(node, ast.Tuple):
        return tuple(_literal(e, depth + 1) for e in node.elts)
    if isinstance(node, ast.List):
        return [_literal(e, depth + 1) for e in node.elts]
    if isinstance(node, ast.Dict):
        result: dict[_LiteralValue, _LiteralValue] = {}
        for key, value in zip(node.keys, node.values, strict=True):
            if key is None:
                raise _NotLiteral(value)  # `**mapping` unpacking
            literal_key = _literal(key, depth + 1)
            if isinstance(literal_key, (list, dict)):
                raise _NotLiteral(key)
            result[literal_key] = _literal(value, depth + 1)
        return result
    raise _NotLiteral(node)


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def _read_python_file(path: Path) -> str:
    """Read Python source bytes and decode them per PEP 263 (BOM, coding cookie, UTF-8).

    Only a regular file is read (:func:`~custodes.adapters.base.read_bytes`).
    """
    data = read_bytes(path)
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
        return data.decode(encoding)
    except (SyntaxError, UnicodeDecodeError, LookupError) as exc:
        raise AdapterError(f"cannot decode `{path}`: {exc}") from exc
