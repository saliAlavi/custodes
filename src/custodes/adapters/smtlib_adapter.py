"""Import of SMT-LIB2 spec files written in Custodes' convention (described below).

Only this convention is read: a ``result`` constant per function block, sorts
``Int``/``Real``/``Bool``/``String``/``(Seq T)``, and no uninterpreted
functions, datatypes or ``declare-sort``.  Verification conditions produced by
Dafny, Verus or Lean must be translated into it first; no such translator is
part of Custodes (ADR 0015 §9).

A file holds one or more *function blocks* (``docs/ARCHITECTURE.md`` §4.4)::

    (set-info :custodes-function "withdraw")     ; starts a new function block
    (declare-const balance Int)                  ; parameters, in declaration order
    (declare-const amount Int)
    (declare-const result Int)                   ; return value (required)
    (assert (! (>= balance 0) :named pre_balance_nonneg))
    (assert (! (>= result 0) :named post_nonneg))
    (set-info :custodes-domain-bounds "balance 0 1000")

What is read, per block:

* **Signature.** ``declare-const`` / nullary ``declare-fun`` declare the
  parameters in order; ``result`` is the return value and its sort is the return
  type (required).  Sorts ``Int``, ``Real``, ``Bool``, ``String`` and ``(Seq T)``
  of those map to :class:`~custodes.ir.schema.TypeInfo`; any other sort is an
  error.
* **Clauses.** Each ``assert`` is one clause.  A ``:named`` assertion whose name
  starts with ``pre_`` / ``requires_`` is a precondition (it must not mention
  ``result``), one starting with ``post_`` / ``ensures_`` a postcondition; any
  other assertion is a postcondition if ``result`` occurs free in it and a
  precondition otherwise.  The name becomes the clause label.
* **Helpers.** Non-recursive ``define-fun`` (and Z3's ``define-const``) helpers
  are macro-expanded into the assertions at the s-expression level, with
  capture-avoiding substitution: ``let``/``forall``/``exists``/``lambda``
  binders shadow helper parameters, and a binder that would capture a free
  variable is renamed (``i`` → ``i!1``).  An argument is converted as Z3
  converts it: an ``Int`` argument of a ``Real`` parameter becomes
  ``(to_real arg)`` and a ``Real`` argument of an ``Int`` parameter
  ``(to_int arg)`` (Z3 accepts both mismatches; the sort of an argument is
  Z3's).  Calls through ``|quoted|`` or ``(as f <sort>)`` names are inlined
  too, and ``(as p <sort>)`` names the parameter ``p``.  Every
  ``Clause.source`` is therefore a self-contained term over the parameter
  names and ``result``.  Helpers defined before the first block marker are
  shared by all blocks; they may mention only their own parameters.
* **Named terms.** As in SMT-LIB2, ``(! t :named f)`` (at the top of an
  assertion or nested anywhere) also defines ``f`` as an abbreviation of
  ``t`` for everything after it, like a nullary ``define-fun``; references to
  ``f`` are inlined (with the enclosing ``let`` bindings ``t`` uses).  A nested
  name is dropped from the clause text (an inlined helper would repeat it).
* **Metadata.** ``(set-info :custodes-domain-bounds "n lo hi; m lo hi")`` sets
  :attr:`~custodes.ir.schema.SpecMeta.domain_bounds` (``Int`` parameters only)
  and ``(set-info :custodes-nondeterministic "true")`` marks the function as
  intentionally non-deterministic.
* **Scopes.** ``(push n)`` / ``(pop n)`` follow the SMT-LIB2 assertion stack:
  assertions, declarations and helpers made since the matching ``push`` are
  retracted by the ``pop`` and are not part of the spec (side goals checked
  inside ``push``/``pop`` are common in Dafny/Verus exports).  Scopes still
  open at the end of a block are kept.  Scopes are per block (a ``pop`` cannot
  close a ``push`` of another block); ``set-info`` metadata is not scoped.
  ``:global-declarations`` is not supported (declarations are always scoped).
  ``(push n)`` costs the same for every ``n`` (one stack entry with its level
  count; level counts are exact).
* **Ignored.** ``check-sat``, ``get-model`` and the other read-only queries,
  ``set-logic``, ``set-option``, ``exit``, ``echo`` and ``set-info`` attributes
  that are not Custodes'.

A file without ``(set-info :custodes-function ...)`` is a single block named
after the file stem (``spec`` for sources without an origin); such a file
without any declaration, definition or assertion yields no units.

**Validation at load time**, per block: (1) the helpers are inlined with
bounded work (``MAX_EXPANSION_STEPS``) and output (``MAX_CLAUSE_LENGTH``),
which rejects helper chains whose expansion explodes before Z3, whose own
``define-fun`` expansion is exponential in the nesting, ever reads them;
(2) Z3 parses the block exactly as written (declarations, helpers and
assertions, laid out on their original lines), so sorts and
declare-before-use are checked and errors point at the right line; (3) the
expanded clauses are encoded with
:func:`~custodes.ir.z3_encoder.encode_spec`, exactly as the engines will
encode them, and (4) each encoded clause must be the very term Z3 read for
its assertion in (2), up to the names of bound variables (and quantifier ids
and patterns): a divergence would be a Custodes bug, and it fails the block
instead of producing verdicts about a different formula.  String literals are
passed to Z3 with every character outside printable ASCII written as a
``\\u{...}`` escape, so a literal means its Unicode code points (Z3 would
otherwise read the UTF-8 bytes); characters above U+2FFFF
(:data:`~custodes.solver.MAX_Z3_CHAR`) are rejected.

The reader never executes anything; it is a small iterative s-expression
tokenizer (comments, ``""`` escapes in strings, ``|quoted symbols|``, line
tracking).  A file the reader cannot tokenize gives a single file-level
:class:`~custodes.errors.SpecParseError`; any other error fails only its own
block, and the other blocks still load.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TypeAlias, TypeVar

import z3

from custodes.adapters.base import AdapterOptions, AdapterResult, read_text
from custodes.contracts import normalize_domain_bounds
from custodes.errors import CustodesError, SpecParseError
from custodes.ir.parser import RESULT_NAME
from custodes.ir.schema import (
    BOOL,
    INT,
    REAL,
    STR,
    Clause,
    ClauseKind,
    ClauseLanguage,
    FunctionUnit,
    Param,
    SourceSpan,
    SpecIR,
    SpecMeta,
    TypeInfo,
    seq_of,
)
from custodes.ir.z3_encoder import SpecEncoding, encode_spec, sort_of
from custodes.solver import MAX_Z3_CHAR

__all__ = [
    "IGNORED_COMMANDS",
    "MAX_CLAUSE_LENGTH",
    "MAX_EXPANSION_STEPS",
    "MAX_NESTING_DEPTH",
    "POSTCONDITION_PREFIXES",
    "PRECONDITION_PREFIXES",
    "SmtLibAdapter",
    "load_smtlib_source",
]

MAX_NESTING_DEPTH = 256
"""Deepest parenthesis nesting the reader accepts (deeper input is an error)."""

MAX_EXPANSION_STEPS = 200_000
"""Upper bound on the term nodes visited while inlining the helpers of one block."""

MAX_CLAUSE_LENGTH = 1_000_000
"""Longest clause text (after helper expansion) a block may produce."""

PRECONDITION_PREFIXES = ("pre_", "requires_")
"""``:named`` prefixes that make an assertion a precondition."""

POSTCONDITION_PREFIXES = ("post_", "ensures_")
"""``:named`` prefixes that make an assertion a postcondition."""

IGNORED_COMMANDS = frozenset(
    {
        "check-sat",
        "check-sat-assuming",
        "echo",
        "exit",
        "get-assertions",
        "get-assignment",
        "get-info",
        "get-model",
        "get-option",
        "get-proof",
        "get-unsat-assumptions",
        "get-unsat-core",
        "get-value",
        "set-logic",
        "set-option",
    }
)
"""Commands that do not contribute to a spec and are skipped.

``push``/``pop`` are not among them: they scope assertions, declarations and
helpers exactly as SMT-LIB2 does (what a ``pop`` retracts is not part of the
spec).
"""

_SCOPE_COMMANDS = frozenset({"push", "pop"})

_UNSUPPORTED_COMMANDS: dict[str, str] = {
    "declare-sort": "user-declared sorts are not supported",
    "define-sort": "sort definitions are not supported",
    "declare-datatype": "datatypes are not supported",
    "declare-datatypes": "datatypes are not supported",
    "define-fun-rec": "recursive helper definitions are not supported",
    "define-funs-rec": "recursive helper definitions are not supported",
    "reset": "`reset` would discard the declarations of the block",
    "reset-assertions": "`reset-assertions` would discard the clauses of the block",
}

_FUNCTION_ATTRIBUTE = ":custodes-function"
_DOMAIN_BOUNDS_ATTRIBUTE = ":custodes-domain-bounds"
_NONDETERMINISTIC_ATTRIBUTE = ":custodes-nondeterministic"
_CUSTODES_ATTRIBUTE_PREFIX = ":custodes-"
_DEFAULT_BLOCK_NAME = "spec"

_SCALAR_SORTS: dict[str, TypeInfo] = {"Int": INT, "Real": REAL, "Bool": BOOL, "String": STR}
_CONVERSIONS = {("Int", z3.Z3_REAL_SORT): "to_int", ("Real", z3.Z3_INT_SORT): "to_real"}
"""(parameter sort, argument sort kind) → the conversion Z3 applies to the argument."""
_PROBE = "sa!"
"""Prefix of the constants that stand for typed subterms in Z3 sort queries."""
_BINDERS = frozenset({"forall", "exists", "lambda"})
_PATTERN_ATTRIBUTES = frozenset({":pattern", ":no-pattern"})

_SYMBOL_CHARS = r"0-9A-Za-z~!@$%^&*_+=<>.?/\-"
_SIMPLE_SYMBOL = re.compile(rf"[A-Za-z~!@$%^&*_+=<>.?/\-][{_SYMBOL_CHARS}]*")
_KEYWORD = re.compile(rf":[{_SYMBOL_CHARS}]+")
_NUMERAL = re.compile(r"[0-9]+")
_DECIMAL = re.compile(r"[0-9]+\.[0-9]*")
_HEXADECIMAL = re.compile(r"#x[0-9A-Fa-f]+")
_BINARY = re.compile(r"#b[01]+")
_DOMAIN_BOUND = re.compile(r"\s*(\|[^|]*\||[^\s|]+)\s+(-?[0-9]+)\s+(-?[0-9]+)\s*")
"""One ``<name> <lo> <hi>`` entry; the name may be ``|quoted|`` (but cannot contain ``;``)."""
_WHITESPACE = frozenset(" \t\n\r\f\v")
_FORBIDDEN_CHARACTER = re.compile("[\x00\ud800-\udfff]")
"""NUL (it would end the text handed to Z3) and lone surrogates (not encodable)."""
_DELIMITERS = _WHITESPACE | frozenset('()";|')
_Z3_ERROR = re.compile(r"line (\d+) column \d+: (.*?)\"\)\s*(?:\(error|\Z)", re.DOTALL)

_RESERVED_WORDS = frozenset(
    {
        "!",
        "_",
        "as",
        "BINARY",
        "DECIMAL",
        "exists",
        "forall",
        "HEXADECIMAL",
        "lambda",
        "let",
        "match",
        "NUMERAL",
        "par",
        "STRING",
        "assert",
        "check-sat",
        "check-sat-assuming",
        "declare-const",
        "declare-datatype",
        "declare-datatypes",
        "declare-fun",
        "declare-sort",
        "define-fun",
        "define-fun-rec",
        "define-funs-rec",
        "define-sort",
        "echo",
        "exit",
        "get-assertions",
        "get-assignment",
        "get-info",
        "get-model",
        "get-option",
        "get-proof",
        "get-unsat-assumptions",
        "get-unsat-core",
        "get-value",
        "pop",
        "push",
        "reset",
        "reset-assertions",
        "set-info",
        "set-logic",
        "set-option",
    }
)
"""SMT-LIB2 reserved words: a quoted symbol with one of these names stays quoted."""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


class SmtLibAdapter:
    """Loads spec'd functions from SMT-LIB2 files (one or more blocks per file)."""

    suffixes: tuple[str, ...] = (".smt2", ".smt")

    def __init__(self, options: AdapterOptions | None = None) -> None:
        """Create the adapter; SMT-LIB2 has no options (``options`` is accepted and ignored)."""
        del options

    def load_source(self, source: str, *, origin: str | None = None) -> AdapterResult:
        """Extract every function block of ``source``.

        Args:
            source: SMT-LIB2 text.
            origin: Path reported in locations and errors; its stem names a file
                without ``(set-info :custodes-function ...)``.

        Returns:
            Units in source order, plus one error per block that could not be
            loaded (or a single error for text the reader cannot tokenize).
        """
        return _load(source, origin)

    def load_path(self, path: Path | str) -> AdapterResult:
        """Read an SMT-LIB2 file (UTF-8) and extract its units.

        Raises:
            AdapterError: if the file cannot be read or decoded.
        """
        path = Path(path)
        return _load(read_text(path), str(path))


def load_smtlib_source(source: str, *, origin: str | None = None) -> list[FunctionUnit]:
    """Strictly load the function blocks of SMT-LIB2 ``source``.

    Returns:
        The loaded units in source order.

    Raises:
        SpecParseError: the first error of the file (reader errors first, then
            block errors in source order).

    Example:
        >>> units = load_smtlib_source(
        ...     "(declare-const x Int)(declare-const result Int)"
        ...     "(assert (> x 0))(assert (= result (+ x 1)))",
        ...     origin="inc.smt2",
        ... )
        >>> [(u.spec.name, [c.source for c in u.spec.postconditions]) for u in units]
        [('inc', ['(= result (+ x 1))'])]
    """
    result = _load(source, origin)
    if result.errors:
        raise result.errors[0]
    return result.units


# ---------------------------------------------------------------------------
# S-expressions
# ---------------------------------------------------------------------------


class _AtomKind(Enum):
    SYMBOL = "symbol"
    KEYWORD = "keyword"
    STRING = "string"
    NUMERAL = "numeral"
    DECIMAL = "decimal"
    HEXADECIMAL = "hexadecimal"
    BINARY = "binary"


@dataclass(frozen=True, eq=False, slots=True)
class _Atom:
    """A token.  ``value`` is the symbol name (unquoted), the string contents
    (``""`` unescaped) or the token text for every other kind."""

    kind: _AtomKind
    value: str
    line: int
    quoted: bool = False


@dataclass(frozen=True, eq=False, slots=True)
class _List:
    """A parenthesised list; ``line`` is the line of its ``(``."""

    items: tuple[_SExpr, ...]
    line: int


_SExpr: TypeAlias = _Atom | _List


@dataclass(frozen=True, slots=True)
class _Command:
    """A top-level form with its character span in the (normalised) source."""

    node: _SExpr
    start: int
    end: int

    @property
    def line(self) -> int:
        return self.node.line


class _ReadError(Exception):
    """The source cannot be tokenized (reported as one file-level error)."""

    def __init__(self, message: str, line: int) -> None:
        self.message = message
        self.line = line
        super().__init__(message)


def _symbol(name: str, line: int) -> _Atom:
    """A symbol atom for ``name`` (marked quoted when it is not a plain simple symbol)."""
    plain = _SIMPLE_SYMBOL.fullmatch(name) is not None and name not in _RESERVED_WORDS
    return _Atom(_AtomKind.SYMBOL, name, line, quoted=not plain)


def _is_symbol(node: _SExpr) -> bool:
    return isinstance(node, _Atom) and node.kind is _AtomKind.SYMBOL


def _head(node: _SExpr) -> str | None:
    """The command/operator name of a list whose first item is an unquoted symbol."""
    if isinstance(node, _List) and node.items:
        first = node.items[0]
        if isinstance(first, _Atom) and first.kind is _AtomKind.SYMBOL and not first.quoted:
            return first.value
    return None


def _read(text: str) -> list[_Command]:
    """Tokenize ``text`` into top-level forms (iteratively; no recursion).

    Raises:
        _ReadError: on unbalanced parentheses, unterminated strings or quoted
            symbols, invalid tokens or nesting deeper than ``MAX_NESTING_DEPTH``.
    """
    bad = _FORBIDDEN_CHARACTER.search(text)
    if bad is not None:
        raise _ReadError(
            f"invalid character U+{ord(bad.group()):04X}", text.count("\n", 0, bad.start()) + 1
        )
    commands: list[_Command] = []
    stack: list[tuple[list[_SExpr], int, int]] = []  # (items, line, start offset)
    i, n, line = 0, len(text), 1

    def emit(node: _SExpr, start: int, end: int) -> None:
        if stack:
            stack[-1][0].append(node)
        else:
            commands.append(_Command(node, start, end))

    while i < n:
        char = text[i]
        if char == "\n":
            line += 1
            i += 1
        elif char in _WHITESPACE:
            i += 1
        elif char == ";":
            newline = text.find("\n", i)
            i = n if newline < 0 else newline
        elif char == "(":
            if len(stack) >= MAX_NESTING_DEPTH:
                raise _ReadError(f"parentheses nested deeper than {MAX_NESTING_DEPTH} levels", line)
            stack.append(([], line, i))
            i += 1
        elif char == ")":
            if not stack:
                raise _ReadError("unbalanced parentheses: unexpected `)`", line)
            items, open_line, start = stack.pop()
            i += 1
            emit(_List(tuple(items), open_line), start, i)
        elif char == '"':
            end = i + 1
            while True:
                close = text.find('"', end)
                if close < 0:
                    raise _ReadError("unterminated string literal", line)
                if text.startswith('"', close + 1):
                    end = close + 2
                    continue
                break
            raw = text[i + 1 : close]
            _check_string_characters(raw, line)
            emit(_Atom(_AtomKind.STRING, raw.replace('""', '"'), line), i, close + 1)
            line += raw.count("\n")
            i = close + 1
        elif char == "|":
            close = text.find("|", i + 1)
            if close < 0:
                raise _ReadError("unterminated quoted symbol `|...`", line)
            name = text[i + 1 : close]
            if "\\" in name:
                raise _ReadError("a quoted symbol must not contain `\\`", line)
            emit(_Atom(_AtomKind.SYMBOL, name, line, quoted=True), i, close + 1)
            line += name.count("\n")
            i = close + 1
        else:
            end = i
            while end < n and text[end] not in _DELIMITERS:
                end += 1
            emit(_classify(text[i:end], line), i, end)
            i = end
    if stack:
        raise _ReadError("unbalanced parentheses: `(` is never closed", stack[0][1])
    return commands


def _check_string_characters(raw: str, line: int) -> None:
    for char in raw:
        if ord(char) > MAX_Z3_CHAR:
            raise _ReadError(
                f"string literal contains U+{ord(char):X}, above Z3's largest character "
                f"U+{MAX_Z3_CHAR:X}",
                line,
            )


def _classify(token: str, line: int) -> _Atom:
    if token[0].isdigit():
        if _NUMERAL.fullmatch(token):
            return _Atom(_AtomKind.NUMERAL, token, line)
        if _DECIMAL.fullmatch(token):
            return _Atom(_AtomKind.DECIMAL, token, line)
    elif token.startswith("#"):
        if _HEXADECIMAL.fullmatch(token):
            return _Atom(_AtomKind.HEXADECIMAL, token, line)
        if _BINARY.fullmatch(token):
            return _Atom(_AtomKind.BINARY, token, line)
    elif token.startswith(":"):
        if _KEYWORD.fullmatch(token):
            return _Atom(_AtomKind.KEYWORD, token, line)
    elif _SIMPLE_SYMBOL.fullmatch(token):
        return _Atom(_AtomKind.SYMBOL, token, line)
    raise _ReadError(f"invalid token `{token}`", line)


def _symbol_text(name: str) -> str:
    """``name`` as SMT-LIB2 text: bare if it is a simple symbol, else ``|quoted|``."""
    if _SIMPLE_SYMBOL.fullmatch(name) and name not in _RESERVED_WORDS:
        return name
    return f"|{name}|"


def _string_text(value: str) -> str:
    """A string literal; characters outside printable ASCII become ``\\u{...}`` escapes."""
    parts = ['"']
    for char in value:
        if char == '"':
            parts.append('""')
        elif " " <= char <= "~":
            parts.append(char)
        else:
            parts.append(f"\\u{{{ord(char):x}}}")
    parts.append('"')
    return "".join(parts)


def _atom_text(atom: _Atom) -> str:
    if atom.kind is _AtomKind.SYMBOL:
        return _symbol_text(atom.value) if atom.quoted else atom.value
    if atom.kind is _AtomKind.STRING:
        return _string_text(atom.value)
    return atom.value


class _TooLargeError(Exception):
    """Rendering exceeded ``MAX_CLAUSE_LENGTH`` characters."""


def _render(node: _SExpr, *, limit: int = MAX_CLAUSE_LENGTH) -> str:
    """Single-line SMT-LIB2 text of ``node`` (iterative).

    Raises:
        _TooLargeError: if the text would be longer than ``limit``.
    """
    parts: list[str] = []
    length = 0
    stack: list[_SExpr | str] = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, _List):
            stack.append(")")
            for index in range(len(item.items) - 1, -1, -1):
                stack.append(item.items[index])
                if index:
                    stack.append(" ")
            text = "("
        elif isinstance(item, _Atom):
            text = _atom_text(item)
        else:
            text = item
        length += len(text)
        if length > limit:
            raise _TooLargeError
        parts.append(text)
    return "".join(parts)


def _iter_nodes(node: _SExpr) -> Iterable[_SExpr]:
    """``node`` and all of its descendants (iterative pre-order)."""
    stack = [node]
    while stack:
        item = stack.pop()
        yield item
        if isinstance(item, _List):
            stack.extend(reversed(item.items))


def _all_symbols(nodes: Iterable[_SExpr]) -> set[str]:
    """Every symbol name occurring anywhere in ``nodes`` (bound, free, sorts, heads)."""
    return {
        n.value
        for node in nodes
        for n in _iter_nodes(node)
        if isinstance(n, _Atom) and n.kind is _AtomKind.SYMBOL
    }


# ---------------------------------------------------------------------------
# Helper (define-fun) expansion
# ---------------------------------------------------------------------------


class _BlockError(Exception):
    """An error inside a block, at ``line`` (the block name is added later)."""

    def __init__(self, message: str, line: int) -> None:
        self.message = message
        self.line = line
        super().__init__(message)


@dataclass(frozen=True)
class _Helper:
    """An expanded helper: ``body`` contains no helper calls; ``free`` are the
    symbols it mentions besides its parameters (globals and operators);
    ``param_sorts`` are the parameters' declared sorts (as written)."""

    name: str
    params: tuple[str, ...]
    param_sorts: tuple[_SExpr, ...]
    body: _SExpr
    free: frozenset[str]


def _binder_names(node: _List) -> list[str] | None:
    """Variable names of ``(forall ((x S) ...) body)``-shaped binders; None if malformed."""
    if len(node.items) != 3 or not isinstance(node.items[1], _List) or not node.items[1].items:
        return None
    names: list[str] = []
    for declaration in node.items[1].items:
        if not (
            isinstance(declaration, _List)
            and len(declaration.items) == 2
            and isinstance(declaration.items[0], _Atom)
            and _is_symbol(declaration.items[0])
        ):
            return None
        names.append(declaration.items[0].value)
    return names


def _qualified_name(node: _SExpr) -> str | None:
    """The symbol of a qualified identifier ``(as <symbol> <sort>)``, else None."""
    if _head(node) == "as" and isinstance(node, _List) and len(node.items) == 3:
        name = node.items[1]
        if isinstance(name, _Atom) and name.kind is _AtomKind.SYMBOL:
            return name.value
    return None


def _callee(node: _List) -> str | None:
    """The function an application calls: its first item when that is a symbol
    (quoted or not; ``|f|`` is ``f``), or the symbol of an ``(as f <sort>)`` head."""
    first = node.items[0]
    if isinstance(first, _Atom):
        return first.value if first.kind is _AtomKind.SYMBOL else None
    return _qualified_name(first)


def _scoped_children(node: _List) -> list[tuple[_SExpr, frozenset[str]]]:
    """The term children of ``node``, each with the variables bound around it."""
    head = _head(node)
    items = node.items
    if head in _BINDERS:
        names = _binder_names(node)
        if names is not None:
            return [(items[2], frozenset(names))]
    elif head == "let":
        names = _binder_names(node)
        if names is not None:
            assert isinstance(items[1], _List)
            values = [b.items[1] for b in items[1].items if isinstance(b, _List)]
            return [*((v, frozenset()) for v in values), (items[2], frozenset(names))]
    elif head == "!":
        children: list[tuple[_SExpr, frozenset[str]]] = []
        if len(items) > 1:
            children.append((items[1], frozenset()))
        for keyword, value in itertools.pairwise(items[2:]):
            if (
                isinstance(keyword, _Atom)
                and keyword.value in _PATTERN_ATTRIBUTES
                and isinstance(value, _List)
            ):
                children.extend((term, frozenset()) for term in value.items)
        return children
    elif head == "as":
        # `(as x S)` mentions the identifier `x` (a constant, parameter or variable).
        return [(items[1], frozenset())] if _qualified_name(node) is not None else []
    elif head == "_":
        return []
    return [(item, frozenset()) for item in items]


def _numeric_sort(sort: _SExpr) -> str | None:
    """``"Int"`` or ``"Real"`` when the sort expression ``sort`` names one of them."""
    if isinstance(sort, _Atom) and sort.kind is _AtomKind.SYMBOL and sort.value in ("Int", "Real"):
        return sort.value
    return None


class _Sorts:
    """The sort Z3 gives an expanded term, computed bottom-up with Z3 as the oracle.

    Z3 types a term from its operator and the sorts of its arguments (inserting
    ``to_real`` / ``to_int`` where it mixes ``Int`` and ``Real``), so the sort
    of an application is found by letting Z3 parse the operator applied to
    fresh constants (``sa!0``, ``sa!1``, ...) of the argument sorts; answers are
    cached per operator and argument sorts, and per node.  The variables the
    expander binds are its own atoms, registered here with their declared sort
    (quantifier variables, helper parameters) or their value (``let``); other
    symbols are block declarations (``globals_``) or theory constants.  The
    registrations of ``parent`` (the shared prefix) are visible too.

    ``None`` stands for "unknown": the term is ill-sorted, and Z3 reports that
    when it reads the block as written.
    """

    def __init__(self, globals_: Mapping[str, z3.SortRef], parent: _Sorts | None = None) -> None:
        self._globals = dict(globals_)
        self._parent = parent
        self._declared: dict[_Atom, _SExpr] = {}
        self._values: dict[_Atom, _SExpr] = {}
        self._memo: dict[_SExpr, z3.SortRef | None] = {}
        self._queries: dict[tuple[str, tuple[int, ...]], z3.SortRef | None] = {}
        self._named_sorts: dict[str, z3.SortRef | None] = {}

    def declare(self, atom: _Atom, sort: _SExpr) -> None:
        """Register a bound variable with its declared sort expression."""
        self._declared[atom] = sort

    def bind(self, atom: _Atom, value: _SExpr) -> None:
        """Register a ``let`` variable with its (expanded) value."""
        self._values[atom] = value

    def _declared_sort(self, atom: _Atom) -> _SExpr | None:
        scope: _Sorts | None = self
        while scope is not None:
            sort = scope._declared.get(atom)
            if sort is not None:
                return sort
            scope = scope._parent
        return None

    def _value(self, atom: _Atom) -> _SExpr | None:
        scope: _Sorts | None = self
        while scope is not None:
            value = scope._values.get(atom)
            if value is not None:
                return value
            scope = scope._parent
        return None

    def _is_variable(self, node: _SExpr) -> bool:
        return isinstance(node, _Atom) and (
            self._declared_sort(node) is not None
            or self._value(node) is not None
            or (node.kind is _AtomKind.SYMBOL and node.value in self._globals)
        )

    def of(self, root: _SExpr) -> z3.SortRef | None:
        """Z3's sort of the expanded term ``root`` (iterative, memoised per node)."""
        memo = self._memo
        stack: list[tuple[_SExpr, bool]] = [(root, False)]
        while stack:
            node, ready = stack.pop()
            if node in memo:
                continue
            dependencies = self._dependencies(node)
            if not ready:
                stack.append((node, True))
                stack.extend((d, False) for d in dependencies if d not in memo)
                continue
            memo[node] = self._compute(node, [memo[d] for d in dependencies])
        return memo[root]

    def sort(self, sort: _SExpr) -> z3.SortRef | None:
        """The Z3 sort a sort expression (``Int``, ``(Seq Real)``, ...) names."""
        numeric = _numeric_sort(sort)
        if numeric is not None:
            return z3.IntSort() if numeric == "Int" else z3.RealSort()
        try:
            text = _render(sort)
        except _TooLargeError:
            return None
        if text not in self._named_sorts:
            try:
                parsed = z3.parse_smt2_string(
                    f"(declare-const {_PROBE}s {text})(assert (= {_PROBE}s {_PROBE}s))"
                )
                self._named_sorts[text] = parsed[0].arg(0).sort()
            except z3.Z3Exception:
                self._named_sorts[text] = None
        return self._named_sorts[text]

    def _dependencies(self, node: _SExpr) -> list[_SExpr]:
        """The subterms whose sorts the sort of ``node`` is computed from."""
        if isinstance(node, _Atom):
            value = self._value(node)
            return [] if value is None else [value]
        items = node.items
        head = _head(node)
        if not items or head in ("forall", "exists", "_", "as"):
            return []
        if head in ("lambda", "let"):
            return [items[2]] if len(items) == 3 else []
        if head == "!":
            return [items[1]] if len(items) > 1 else []
        return list(items if self._is_variable(items[0]) else items[1:])

    def _compute(self, node: _SExpr, sorts: list[z3.SortRef | None]) -> z3.SortRef | None:
        """The sort of ``node`` given the sorts of its :meth:`_dependencies`."""
        if isinstance(node, _Atom):
            return self._atom(node, sorts)
        items = node.items
        head = _head(node)
        if not items:
            return None
        if head in ("forall", "exists"):
            return z3.BoolSort()
        if head in ("let", "!"):
            return sorts[0] if sorts else None
        if head == "lambda":
            return self._lambda(node, sorts)
        if head == "as":
            return self.sort(items[2]) if len(items) == 3 else None
        known = [s for s in sorts if s is not None]
        if len(known) != len(sorts):
            return None
        try:
            if head == "_":  # an indexed constant such as `(_ bv5 8)`
                return self._query(_render(node), [])
            probes = " ".join(f"{_PROBE}{index}" for index in range(len(known)))
            if self._is_variable(items[0]):  # e.g. an array variable applied to an index
                return self._query(f"({probes})", known)
            return self._query(f"({_render(items[0])} {probes})", known)
        except _TooLargeError:
            return None

    def _atom(self, atom: _Atom, sorts: list[z3.SortRef | None]) -> z3.SortRef | None:
        if atom.kind is _AtomKind.NUMERAL:
            return z3.IntSort()
        if atom.kind is _AtomKind.DECIMAL:
            return z3.RealSort()
        if atom.kind is _AtomKind.SYMBOL:
            declared = self._declared_sort(atom)
            if declared is not None:
                return self.sort(declared)
            if sorts:  # a `let` variable: the sort of its value
                return sorts[0]
            known = self._globals.get(atom.value)
            if known is not None:
                return known
        return self._query(_atom_text(atom), [])

    def _lambda(self, node: _List, sorts: list[z3.SortRef | None]) -> z3.SortRef | None:
        declarations = node.items[1]
        if not sorts or sorts[0] is None or _binder_names(node) is None:
            return None
        assert isinstance(declarations, _List)
        domain: list[z3.SortRef] = []
        for declaration in declarations.items:
            assert isinstance(declaration, _List)
            sort = self.sort(declaration.items[1])
            if sort is None:
                return None
            domain.append(sort)
        return z3.ArraySort(*domain, sorts[0])

    def _query(self, text: str, sorts: Sequence[z3.SortRef]) -> z3.SortRef | None:
        """Z3's sort of the term ``text``, in which ``sa!i`` is a constant of ``sorts[i]``."""
        key = (text, tuple(sort.get_id() for sort in sorts))
        if key not in self._queries:
            decls = {
                f"{_PROBE}{index}": z3.Const(f"{_PROBE}{index}", sort)
                for index, sort in enumerate(sorts)
            }
            try:
                parsed = z3.parse_smt2_string(f"(assert (= {text} {text}))", decls=decls)
                formula = parsed[0] if len(parsed) == 1 else None
                self._queries[key] = (
                    formula.arg(0).sort()
                    if formula is not None and z3.is_app(formula) and formula.num_args() == 2
                    else None
                )
            except z3.Z3Exception:
                self._queries[key] = None
        return self._queries[key]


class _Expander:
    """Capture-avoiding inlining of helpers into terms (one instance per block).

    Inlining keeps Z3's reading of the block: a helper argument whose sort
    differs from the parameter's (``Int`` for ``Real`` or ``Real`` for ``Int``;
    Z3 accepts both) is wrapped in the ``to_real`` / ``to_int`` Z3 inserts, and
    ``(! t :named f)`` makes ``f`` an abbreviation of ``t`` for what follows.
    """

    def __init__(
        self, taken: set[str], sorts: _Sorts, reserved: frozenset[str] = frozenset()
    ) -> None:
        self._taken = taken
        self._sorts = sorts
        self._reserved = reserved | {RESULT_NAME}
        self._steps = 0
        self._free_memo: dict[_SExpr, frozenset[str]] = {}
        self._symbols_memo: dict[_SExpr, frozenset[str]] = {}
        self._lets: list[tuple[_List, frozenset[str]]] = []

    def define(self, definition: _Definition, helpers: dict[str, _Helper]) -> _Helper:
        """Expand a helper body (with the helpers defined before it).

        The parameters are binders too: one that has the name of a global
        mentioned by a helper inlined into the body is renamed internally, so
        that the global is not substituted when this helper is applied.
        """
        env, atoms = self._scope(definition.params, definition.body, {}, helpers, definition.line)
        for atom, sort in zip(atoms, definition.param_sorts, strict=True):
            self._sorts.declare(atom, sort)
        expanded = self.rewrite(definition.body, env, helpers)
        renamed = tuple(atom.value for atom in atoms)
        return _Helper(
            definition.name,
            renamed,
            definition.param_sorts,
            expanded,
            self.free(expanded) - set(renamed),
        )

    def name(self, name: str, term: _SExpr, helpers: dict[str, _Helper]) -> None:
        """Make ``name`` an abbreviation of the expanded ``term`` (``(! term :named name)``).

        As in SMT-LIB2 (and Z3), the name can be used after the annotation like
        a nullary ``define-fun``; the enclosing ``let`` bindings the term uses go
        with it.  A name that is already a parameter, ``result`` or a helper is
        not redefined (Z3 reports the clash when it reads the block).
        """
        if name in self._reserved or name in helpers:
            return
        body = term
        for bindings, names in reversed(self._lets):
            if names & self.free(body):
                body = _List(
                    (_Atom(_AtomKind.SYMBOL, "let", bindings.line), bindings, body), body.line
                )
        helpers[name] = _Helper(name, (), (), body, self.free(body))

    def rewrite(
        self, term: _SExpr, env: Mapping[str, _SExpr], helpers: dict[str, _Helper]
    ) -> _SExpr:
        """``term`` with ``env`` substituted and every helper call inlined."""
        self._steps += 1
        if self._steps > MAX_EXPANSION_STEPS:
            raise _BlockError(
                f"inlining the `define-fun` helpers takes more than {MAX_EXPANSION_STEPS} "
                "steps; the expanded clauses are too large to analyse",
                term.line,
            )
        if isinstance(term, _Atom):
            if term.kind is not _AtomKind.SYMBOL:
                return term
            return self._reference(term.value, term, env, helpers)
        if not term.items:
            raise _BlockError("empty application `()`", term.line)
        head = _head(term)
        if head in _BINDERS:
            return self._binder(term, env, helpers)
        if head == "let":
            return self._let(term, env, helpers)
        if head == "!":
            return self._annotation(term, env, helpers)
        if head == "as":
            name = _qualified_name(term)
            if name is not None and (name in env or name in helpers):
                return self._reference(name, term, env, helpers)
            return term
        if head == "_":
            return term
        if head == "match":
            raise _BlockError("`match` is not supported", term.line)
        callee = _callee(term)
        if callee is not None and callee not in env and callee in helpers:
            return self._apply(helpers[callee], term, env, helpers)
        return _List(tuple(self.rewrite(item, env, helpers) for item in term.items), term.line)

    def _reference(
        self, name: str, term: _SExpr, env: Mapping[str, _SExpr], helpers: Mapping[str, _Helper]
    ) -> _SExpr:
        """What the symbol ``name`` (written as ``term``) stands for."""
        if name in env:
            return env[name]
        helper = helpers.get(name)
        if helper is None:
            return term
        if helper.params:
            raise _BlockError(
                f"helper `{helper.name}` expects {_arguments(len(helper.params))}", term.line
            )
        return helper.body

    def _apply(
        self, helper: _Helper, term: _List, env: Mapping[str, _SExpr], helpers: dict[str, _Helper]
    ) -> _SExpr:
        """Inline the call ``term`` of ``helper``, converting arguments as Z3 does."""
        args = [self.rewrite(arg, env, helpers) for arg in term.items[1:]]
        if not helper.params:
            raise _BlockError(
                f"helper `{helper.name}` takes no arguments: write `{helper.name}`, "
                f"not `({helper.name})`",
                term.line,
            )
        if len(args) != len(helper.params):
            raise _BlockError(
                f"helper `{helper.name}` expects {_arguments(len(helper.params))}, got {len(args)}",
                term.line,
            )
        converted = [
            self._convert(arg, sort, term.line)
            for arg, sort in zip(args, helper.param_sorts, strict=True)
        ]
        return self.rewrite(helper.body, dict(zip(helper.params, converted, strict=True)), {})

    def _convert(self, arg: _SExpr, sort: _SExpr, line: int) -> _SExpr:
        """``arg`` for a parameter of sort ``sort``: wrapped in Z3's ``to_real`` /
        ``to_int`` when it is an ``Int`` for a ``Real`` parameter or the reverse."""
        wanted = _numeric_sort(sort)
        if wanted is None:
            return arg
        actual = self._sorts.of(arg)
        conversion = _CONVERSIONS.get((wanted, actual.kind())) if actual is not None else None
        if conversion is None:
            return arg
        return _List((_Atom(_AtomKind.SYMBOL, conversion, line), arg), line)

    def free(self, root: _SExpr) -> frozenset[str]:
        """Symbols occurring free in ``root`` (iterative, memoised per node)."""
        memo = self._free_memo
        stack: list[tuple[_SExpr, bool]] = [(root, False)]
        while stack:
            node, ready = stack.pop()
            if node in memo:
                continue
            if isinstance(node, _Atom):
                memo[node] = frozenset({node.value}) if _is_symbol(node) else frozenset()
                continue
            children = _scoped_children(node)
            if not ready:
                stack.append((node, True))
                stack.extend((child, False) for child, _ in children if child not in memo)
                continue
            names: set[str] = set()
            for child, bound in children:
                names |= memo[child] - bound
            memo[node] = frozenset(names)
        return memo[root]

    def _symbols(self, node: _SExpr) -> frozenset[str]:
        cached = self._symbols_memo.get(node)
        if cached is None:
            cached = frozenset(_all_symbols([node]))
            self._symbols_memo[node] = cached
        return cached

    def _fresh(self, base: str) -> str:
        counter = 1
        while f"{base}!{counter}" in self._taken:
            counter += 1
        name = f"{base}!{counter}"
        self._taken.add(name)
        return name

    def _scope(
        self,
        names: Sequence[str],
        body: _SExpr,
        env: Mapping[str, _SExpr],
        helpers: Mapping[str, _Helper],
        line: int,
    ) -> tuple[dict[str, _SExpr], list[_Atom]]:
        """The environment inside a binder of ``names`` and the atoms of the bound names.

        A bound name is renamed when it would capture a free variable of a term
        substituted into ``body`` or a global mentioned by a helper called in it.
        Each binder gets its own atoms, so the expander can register their sorts.
        """
        bound = set(names)
        outer = {k: v for k, v in env.items() if k not in bound}
        avoid: set[str] = set()
        for value in outer.values():
            avoid |= self.free(value)
        for symbol in self._symbols(body):
            helper = helpers.get(symbol)
            if helper is not None and symbol not in bound and symbol not in outer:
                avoid |= helper.free
        inner: dict[str, _SExpr] = dict(outer)
        atoms: list[_Atom] = []
        for name in names:
            atom = _symbol(self._fresh(name) if name in avoid else name, line)
            inner[name] = atom
            atoms.append(atom)
        return inner, atoms

    def _binder(self, term: _List, env: Mapping[str, _SExpr], helpers: dict[str, _Helper]) -> _List:
        names = _binder_names(term)
        if names is None:
            raise _BlockError(f"malformed `{_head(term)}` binder", term.line)
        declarations = term.items[1]
        assert isinstance(declarations, _List)
        inner, atoms = self._scope(names, term.items[2], env, helpers, term.line)
        new_declarations: list[_SExpr] = []
        for atom, declaration in zip(atoms, declarations.items, strict=True):
            assert isinstance(declaration, _List)
            self._sorts.declare(atom, declaration.items[1])
            new_declarations.append(
                _List(
                    (_symbol(atom.value, declaration.line), declaration.items[1]), declaration.line
                )
            )
        return _List(
            (
                term.items[0],
                _List(tuple(new_declarations), declarations.line),
                self.rewrite(term.items[2], inner, helpers),
            ),
            term.line,
        )

    def _let(self, term: _List, env: Mapping[str, _SExpr], helpers: dict[str, _Helper]) -> _List:
        names = _binder_names(term)
        if names is None:
            raise _BlockError("malformed `let`", term.line)
        bindings = term.items[1]
        assert isinstance(bindings, _List)
        values = [
            self.rewrite(b.items[1], env, helpers) for b in bindings.items if isinstance(b, _List)
        ]
        inner, atoms = self._scope(names, term.items[2], env, helpers, term.line)
        for atom, value in zip(atoms, values, strict=True):
            self._sorts.bind(atom, value)
        new_bindings = _List(
            tuple(
                _List((_symbol(atom.value, b.line), value), b.line)
                for atom, value, b in zip(atoms, values, bindings.items, strict=True)
            ),
            bindings.line,
        )
        # A `:named` term in the body may use these bindings (see `name`).
        self._lets.append((new_bindings, frozenset(atom.value for atom in atoms)))
        try:
            body = self.rewrite(term.items[2], inner, helpers)
        finally:
            self._lets.pop()
        return _List((term.items[0], new_bindings, body), term.line)

    def _annotation(
        self, term: _List, env: Mapping[str, _SExpr], helpers: dict[str, _Helper]
    ) -> _SExpr:
        """Rewrite ``(! term attr ...)``: patterns follow the binders; ``:named``
        defines an abbreviation (:meth:`name`) and is removed from the clause.

        The name is dropped from the term because a helper inlined twice would
        repeat it (Z3 rejects a name defined twice); an annotation left without
        attributes becomes its term.
        """
        if len(term.items) < 2:
            raise _BlockError("malformed annotation `(! term ...)`", term.line)
        body = self.rewrite(term.items[1], env, helpers)
        attributes: list[_SExpr] = []
        rest = term.items[2:]
        index = 0
        while index < len(rest):
            item = rest[index]
            value = rest[index + 1] if index + 1 < len(rest) else None
            if isinstance(item, _Atom) and item.kind is _AtomKind.KEYWORD and value is not None:
                if item.value == ":named" and isinstance(value, _Atom) and _is_symbol(value):
                    self.name(value.value, body, helpers)
                    index += 2
                    continue
                if item.value in _PATTERN_ATTRIBUTES and isinstance(value, _List):
                    value = _List(
                        tuple(self.rewrite(p, env, helpers) for p in value.items), value.line
                    )
                    attributes += [item, value]
                    index += 2
                    continue
            attributes.append(item)
            index += 1
        if not attributes:
            return body
        return _List((term.items[0], body, *attributes), term.line)


# ---------------------------------------------------------------------------
# Blocks
# ---------------------------------------------------------------------------


@dataclass
class _Block:
    """The commands of one function (the marker itself excluded)."""

    name: str
    line: int
    commands: list[_Command]
    marker_error: str | None = None


@dataclass
class _Shared:
    """Helpers defined before the first block marker (shared by every block).

    ``helpers`` also holds the ``:named`` abbreviations made in their bodies;
    ``sorts`` knows the sorts of the variables bound in them.
    """

    helpers: dict[str, _Helper] = field(default_factory=dict)
    commands: list[_Command] = field(default_factory=list)
    sorts: _Sorts = field(default_factory=lambda: _Sorts({}))


@dataclass(frozen=True)
class _Definition:
    """A ``define-fun`` / ``define-const`` as written (``param_sorts`` as sort expressions)."""

    name: str
    params: tuple[str, ...]
    param_sorts: tuple[_SExpr, ...]
    body: _SExpr
    line: int


@dataclass(frozen=True)
class _Assertion:
    """An ``assert``: its term without the top-level annotation, the annotation's
    first ``:named`` (the clause label) and all its ``:named`` names."""

    term: _SExpr
    label: str | None
    line: int
    names: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Snapshot:
    """The scoped state of a :class:`_BlockReader` at a ``push``.

    Everything scoped is append-only between a ``push`` and its ``pop``, so the
    sizes (and the result sort) are enough to restore it.
    """

    params: int
    result_type: TypeInfo | None
    helper_names: int
    items: int
    checked: int


_State = TypeVar("_State")


def _scope_levels(node: _List, head: str) -> int:
    """The level count of ``(push [n])`` / ``(pop [n])`` (1 when omitted), exactly."""
    items = node.items
    if len(items) == 1:
        return 1
    if len(items) == 2 and isinstance(items[1], _Atom) and items[1].kind is _AtomKind.NUMERAL:
        try:
            return int(items[1].value)
        except ValueError:  # more digits than Python converts
            raise _BlockError(
                f"`({head} ...)`: the level count has too many digits", node.line
            ) from None
    raise _BlockError(f"expected `({head})` or `({head} <numeral>)`", node.line)


def _arguments(count: int) -> str:
    """``"1 argument"`` / ``"2 arguments"``."""
    return f"{count} argument" if count == 1 else f"{count} arguments"


def _close_levels(scopes: list[tuple[_State, int]], levels: int) -> _State:
    """Close ``levels`` levels of ``scopes`` and return the state to restore.

    ``scopes`` has one entry per ``push`` with the number of levels it opened
    and still has open: all of them start from the state at that ``push``, so
    one snapshot serves them all.  The caller checks that enough levels are open.
    """
    target: _State | None = None
    while levels > 0:
        state, count = scopes[-1]
        target = state
        if count > levels:
            scopes[-1] = (state, count - levels)
            break
        scopes.pop()
        levels -= count
    assert target is not None
    return target


@dataclass
class _BlockReader:
    """Collects the declarations, helpers, assertions and metadata of a block."""

    shared_names: frozenset[str]
    params: list[Param] = field(default_factory=list)
    param_lines: dict[str, int] = field(default_factory=dict)
    result_type: TypeInfo | None = None
    helper_names: set[str] = field(default_factory=set)
    helper_order: list[str] = field(default_factory=list)
    items: list[_Definition | _Assertion] = field(default_factory=list)
    checked: list[_Command] = field(default_factory=list)
    bounds: dict[str, tuple[int, int, int]] = field(default_factory=dict)
    nondeterministic: bool = False
    scopes: list[tuple[_Snapshot, int]] = field(default_factory=list)
    open_levels: int = 0

    def read(self, command: _Command) -> None:
        node = command.node
        head = _head(node)
        if head is None or not isinstance(node, _List):
            raise _BlockError(
                f"expected a command such as `(assert ...)`, found `{_preview(node)}`",
                node.line,
            )
        if head in IGNORED_COMMANDS:
            return
        if head in _SCOPE_COMMANDS:
            levels = _scope_levels(node, head)
            if head == "push":
                if levels:
                    self.scopes.append((self._snapshot(), levels))
                    self.open_levels += levels
            elif levels:
                if levels > self.open_levels:
                    raise _BlockError(
                        f"`(pop {levels})` has no matching `push` in this block "
                        f"({self.open_levels} {'scope' if self.open_levels == 1 else 'scopes'} "
                        "open)",
                        node.line,
                    )
                self._restore(_close_levels(self.scopes, levels))
                self.open_levels -= levels
            return
        if head == "set-info":
            self._set_info(node)
        elif head in ("declare-const", "declare-fun"):
            self._declare(node, head)
            self.checked.append(command)
        elif head in ("define-fun", "define-const"):
            definition = _definition(node, head)
            self._new_name(definition.name, node.line, "helper")
            self.items.append(definition)
            self.checked.append(command)
        elif head == "assert":
            self.items.append(_assertion(node))
            self.checked.append(command)
        elif head in _UNSUPPORTED_COMMANDS:
            raise _BlockError(f"`{head}`: {_UNSUPPORTED_COMMANDS[head]}", node.line)
        else:
            raise _BlockError(f"unknown SMT-LIB2 command `{head}`", node.line)

    def _snapshot(self) -> _Snapshot:
        return _Snapshot(
            params=len(self.params),
            result_type=self.result_type,
            helper_names=len(self.helper_order),
            items=len(self.items),
            checked=len(self.checked),
        )

    def _restore(self, snapshot: _Snapshot) -> None:
        """Retract everything declared, defined and asserted since ``snapshot``."""
        for param in self.params[snapshot.params :]:
            del self.param_lines[param.name]
        del self.params[snapshot.params :]
        self.result_type = snapshot.result_type
        for name in self.helper_order[snapshot.helper_names :]:
            self.helper_names.discard(name)
        del self.helper_order[snapshot.helper_names :]
        del self.items[snapshot.items :]
        del self.checked[snapshot.checked :]

    def _new_name(self, name: str, line: int, what: str) -> None:
        if name == RESULT_NAME and what == "helper":
            raise _BlockError(f"`{RESULT_NAME}` is the return value and cannot be a helper", line)
        if name in self.param_lines or name in self.helper_names or name in self.shared_names:
            raise _BlockError(f"`{name}` is declared twice", line)
        if what == "helper":
            self.helper_names.add(name)
            self.helper_order.append(name)

    def _declare(self, node: _List, head: str) -> None:
        items = node.items
        if head == "declare-const":
            if len(items) != 3:
                raise _BlockError("expected `(declare-const <name> <sort>)`", node.line)
            name_node, sort = items[1], items[2]
        else:
            if len(items) != 4 or not isinstance(items[2], _List):
                raise _BlockError("expected `(declare-fun <name> (<sort>*) <sort>)`", node.line)
            name_node, sort = items[1], items[3]
        if not (isinstance(name_node, _Atom) and _is_symbol(name_node)):
            raise _BlockError(f"`{head}` needs a symbol name", node.line)
        name = name_node.value
        if head == "declare-fun" and isinstance(items[2], _List) and items[2].items:
            raise _BlockError(
                f"uninterpreted function `{name}` is not supported: clauses may only mention "
                f"the parameters and `{RESULT_NAME}` (use `declare-const` or `define-fun`)",
                node.line,
            )
        type_info = _type_of(sort)
        if name == RESULT_NAME:
            if self.result_type is not None:
                raise _BlockError(f"`{RESULT_NAME}` is declared twice", node.line)
            if name in self.helper_names or name in self.shared_names:
                raise _BlockError(f"`{name}` is declared twice", node.line)
            self.result_type = type_info
            return
        self._new_name(name, node.line, "parameter")
        self.param_lines[name] = node.line
        self.params.append(Param(name=name, type=type_info))

    def _set_info(self, node: _List) -> None:
        keyword, value = _set_info_parts(node)
        if keyword == _DOMAIN_BOUNDS_ATTRIBUTE:
            for name, lo, hi in _parse_bounds(value, node.line):
                if name in self.bounds:
                    raise _BlockError(f"domain bounds for `{name}` are given twice", node.line)
                self.bounds[name] = (lo, hi, node.line)
        elif keyword == _NONDETERMINISTIC_ATTRIBUTE:
            self.nondeterministic = _parse_flag(value, node.line) or self.nondeterministic
        elif keyword == _FUNCTION_ATTRIBUTE:  # pragma: no cover - markers are split off earlier
            raise _BlockError("nested function marker", node.line)
        elif keyword.startswith(_CUSTODES_ATTRIBUTE_PREFIX):
            raise _BlockError(f"unknown Custodes attribute `{keyword}`", node.line)

    def domain_bounds(self) -> dict[str, tuple[int, int]]:
        types = {p.name: p.type for p in self.params}
        for name, (_, _, line) in self.bounds.items():
            if name not in types:
                raise _BlockError(f"domain bounds for unknown parameter `{name}`", line)
            if types[name] != INT:
                raise _BlockError(
                    f"domain bounds for `{name}`: only Int parameters can be bounded, "
                    f"`{name}` has type {types[name]}",
                    line,
                )
        try:
            return normalize_domain_bounds({k: (lo, hi) for k, (lo, hi, _) in self.bounds.items()})
        except (TypeError, ValueError) as exc:  # pragma: no cover - checked while parsing
            raise _BlockError(str(exc), next(iter(self.bounds.values()))[2]) from exc


def _preview(node: _SExpr) -> str:
    try:
        text = _render(node, limit=60)
    except _TooLargeError:
        return _render_prefix(node)
    return text


def _render_prefix(node: _SExpr) -> str:
    head = _head(node)
    return f"({head} ...)" if head is not None else "(...)"


def _type_of(sort: _SExpr) -> TypeInfo:
    if isinstance(sort, _Atom) and _is_symbol(sort) and sort.value in _SCALAR_SORTS:
        return _SCALAR_SORTS[sort.value]
    if (
        isinstance(sort, _List)
        and len(sort.items) == 2
        and _head(sort) == "Seq"
        and isinstance(sort.items[1], _Atom)
        and _is_symbol(sort.items[1])
        and sort.items[1].value in _SCALAR_SORTS
    ):
        return seq_of(_SCALAR_SORTS[sort.items[1].value])
    raise _BlockError(
        f"unsupported sort `{_preview(sort)}`; supported sorts are Int, Real, Bool, String "
        "and (Seq T) for those T",
        sort.line,
    )


def _definition(node: _List, head: str) -> _Definition:
    items = node.items
    if head == "define-const":
        if len(items) != 4:
            raise _BlockError("expected `(define-const <name> <sort> <term>)`", node.line)
        name_node, param_list, body = items[1], None, items[3]
    else:
        if len(items) != 5 or not isinstance(items[2], _List):
            raise _BlockError(
                "expected `(define-fun <name> ((<param> <sort>)*) <sort> <term>)`", node.line
            )
        name_node, param_list, body = items[1], items[2], items[4]
    if not (isinstance(name_node, _Atom) and _is_symbol(name_node)):
        raise _BlockError(f"`{head}` needs a symbol name", node.line)
    params: list[str] = []
    sorts: list[_SExpr] = []
    for declaration in param_list.items if param_list is not None else ():
        if not (
            isinstance(declaration, _List)
            and len(declaration.items) == 2
            and isinstance(declaration.items[0], _Atom)
            and _is_symbol(declaration.items[0])
        ):
            raise _BlockError(
                f"helper `{name_node.value}`: parameters must be `(<name> <sort>)` pairs",
                declaration.line,
            )
        param = declaration.items[0].value
        if param in params:
            raise _BlockError(
                f"helper `{name_node.value}`: parameter `{param}` is declared twice",
                declaration.line,
            )
        params.append(param)
        sorts.append(declaration.items[1])
    return _Definition(name_node.value, tuple(params), tuple(sorts), body, node.line)


def _assertion(node: _List) -> _Assertion:
    if len(node.items) != 2:
        raise _BlockError("expected `(assert <term>)`", node.line)
    term = node.items[1]
    names: list[str] = []
    if _head(term) == "!":
        assert isinstance(term, _List)
        if len(term.items) < 2:
            raise _BlockError("malformed annotation `(! term ...)`", term.line)
        attributes = term.items[2:]
        for index, attribute in enumerate(attributes):
            if isinstance(attribute, _Atom) and attribute.value == ":named":
                value = attributes[index + 1] if index + 1 < len(attributes) else None
                if not (isinstance(value, _Atom) and _is_symbol(value)):
                    raise _BlockError("`:named` needs a symbol", term.line)
                names.append(value.value)
        term = term.items[1]
    return _Assertion(term, names[0] if names else None, node.line, tuple(names))


def _set_info_parts(node: _List) -> tuple[str, _SExpr | None]:
    items = node.items
    if len(items) not in (2, 3) or not (
        isinstance(items[1], _Atom) and items[1].kind is _AtomKind.KEYWORD
    ):
        raise _BlockError("expected `(set-info :<attribute> <value>)`", node.line)
    return items[1].value, items[2] if len(items) == 3 else None


def _parse_bounds(value: _SExpr | None, line: int) -> list[tuple[str, int, int]]:
    if not (isinstance(value, _Atom) and value.kind is _AtomKind.STRING):
        raise _BlockError(
            f'`{_DOMAIN_BOUNDS_ATTRIBUTE}` needs a string such as "n 0 100; m -5 5"', line
        )
    bounds: list[tuple[str, int, int]] = []
    for part in value.value.split(";"):
        if not part.strip():
            continue
        match = _DOMAIN_BOUND.fullmatch(part)
        if match is None:
            raise _BlockError(
                f"invalid domain bound `{part.strip()}`: expected `<name> <lo> <hi>` "
                "with integer bounds",
                line,
            )
        name = match.group(1)
        if name.startswith("|"):
            name = name[1:-1]
        try:
            lo, hi = int(match.group(2)), int(match.group(3))
        except ValueError as exc:  # beyond Python's int/str digit limit
            raise _BlockError(
                f"domain bound for `{name}` has more digits than Custodes can encode "
                f"or report: {exc}",
                line,
            ) from exc
        if lo > hi:
            raise _BlockError(f"domain bound for `{name}` has lo > hi ({lo} > {hi})", line)
        bounds.append((name, lo, hi))
    return bounds


def _parse_flag(value: _SExpr | None, line: int) -> bool:
    if isinstance(value, _Atom) and value.kind in (_AtomKind.STRING, _AtomKind.SYMBOL):
        if value.value == "true":
            return True
        if value.value == "false":
            return False
    raise _BlockError(f'`{_NONDETERMINISTIC_ATTRIBUTE}` must be "true" or "false"', line)


def _marker_name(node: _SExpr) -> tuple[bool, str | None]:
    """(is a function marker, its name or None if the name is invalid)."""
    if _head(node) != "set-info" or not isinstance(node, _List) or len(node.items) < 2:
        return False, None
    keyword = node.items[1]
    if not (
        isinstance(keyword, _Atom)
        and keyword.kind is _AtomKind.KEYWORD
        and keyword.value == _FUNCTION_ATTRIBUTE
    ):
        return False, None
    if len(node.items) != 3:
        return True, None
    value = node.items[2]
    if (
        isinstance(value, _Atom)
        and value.kind in (_AtomKind.STRING, _AtomKind.SYMBOL)
        and value.value.strip()
    ):
        return True, value.value
    return True, None


def _is_substantive(command: _Command) -> bool:
    """True for commands that make a marker-less file a spec (declarations, clauses, ...)."""
    head = _head(command.node)
    if head in ("declare-const", "declare-fun", "define-fun", "define-const", "assert"):
        return True
    if head == "set-info" and isinstance(command.node, _List) and len(command.node.items) >= 2:
        keyword = command.node.items[1]
        return isinstance(keyword, _Atom) and keyword.value.startswith(_CUSTODES_ATTRIBUTE_PREFIX)
    return head is None or (head not in IGNORED_COMMANDS and head != "set-info")


# ---------------------------------------------------------------------------
# Z3 validation of the block as written
# ---------------------------------------------------------------------------


def _z3_text(chunk: str) -> str:
    """``chunk`` with every non-ASCII character of its string literals as ``\\u{..}``.

    Z3 reads the raw text of a literal as UTF-8 *bytes*; the clauses are passed
    to Z3 with code-point escapes (:func:`_string_text`), so Z3's reading of the
    block must use the same convention.  Quoted symbols and comments are left
    alone.
    """
    if chunk.isascii():
        return chunk
    out: list[str] = []
    in_string = in_symbol = in_comment = False
    for char in chunk:
        if in_string and ord(char) > 0x7E:
            out.append(f"\\u{{{ord(char):x}}}")
            continue
        out.append(char)
        if in_comment:
            in_comment = char != "\n"
        elif in_symbol:
            in_symbol = char != "|"
        elif in_string:
            in_string = char != '"'
        elif char == '"':
            in_string = True
        elif char == "|":
            in_symbol = True
        elif char == ";":
            in_comment = True
    return "".join(out)


def _script(text: str, commands: Sequence[_Command]) -> str:
    """The commands' source text, laid out so every command keeps its line number."""
    parts: list[str] = []
    line = 1
    for command in commands:
        if command.line > line:
            parts.append("\n" * (command.line - line))
            line = command.line
        else:
            parts.append(" ")
        chunk = _z3_text(text[command.start : command.end])
        parts.append(chunk)
        line += chunk.count("\n")
    return "".join(parts)


def _z3_error(exc: z3.Z3Exception) -> tuple[str, int | None]:
    raw = getattr(exc, "value", None)
    message = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(exc)
    match = _Z3_ERROR.search(message)
    if match is None:
        return " ".join(message.split()), None
    return " ".join(match.group(2).split()), int(match.group(1))


def _check_with_z3(text: str, commands: Sequence[_Command], fallback_line: int) -> list[z3.ExprRef]:
    """Parse the commands with Z3 exactly as written (sorts, scoping, arities).

    The parse runs in a new private context (ADR 0019).  Z3 keeps the
    ``define-fun`` helpers and ``:named`` names of the text in the context
    that parses it, and translating any term out of that context copies them
    into the target.  Every engine query is built in the main context and
    translated into a fresh one, so a parse in the main context would add these
    definitions to every later query, and Z3 would return other models.  The
    returned terms therefore stay in the private context: compare them there
    (:func:`_check_meaning` translates the encoding in), never translate them
    out.

    Returns:
        Z3's reading of the assertions among ``commands``, in order (Z3 inlines
        the ``define-fun`` helpers and ``:named`` abbreviations itself), in a
        private context.
    """
    try:
        return list(z3.parse_smt2_string(_script(text, commands), ctx=z3.Context()))
    except z3.Z3Exception as exc:
        message, line = _z3_error(exc)
        raise _BlockError(f"invalid SMT-LIB2: {message}", line or fallback_line) from exc


def _same_term(a: z3.ExprRef, b: z3.ExprRef) -> bool:
    """``a`` and ``b`` are the same term up to the names of bound variables.

    Quantifier ids, patterns and weights are ignored too: they guide Z3's
    instantiation but do not change what a formula means.  Iterative, and
    memoised per pair of subterms (Z3 terms are shared DAGs).
    """
    stack = [(a, b)]
    seen: set[tuple[int, int]] = set()
    while stack:
        x, y = stack.pop()
        if z3.eq(x, y):
            continue
        key = (x.get_id(), y.get_id())
        if key in seen:
            continue
        seen.add(key)
        if isinstance(x, z3.QuantifierRef) and isinstance(y, z3.QuantifierRef):
            kinds = (x.is_forall(), x.is_exists(), x.is_lambda())
            if (
                kinds != (y.is_forall(), y.is_exists(), y.is_lambda())
                or x.num_vars() != y.num_vars()
                or any(not z3.eq(x.var_sort(i), y.var_sort(i)) for i in range(x.num_vars()))
            ):
                return False
            stack.append((x.body(), y.body()))
        elif z3.is_app(x) and z3.is_app(y) and x.num_args() > 0:
            if x.num_args() != y.num_args() or not z3.eq(x.decl(), y.decl()):
                return False
            stack.extend((x.arg(i), y.arg(i)) for i in range(x.num_args()))
        else:  # different leaves (constants, numerals, variables)
            return False
    return True


def _check_meaning(
    reference: Sequence[z3.ExprRef],
    clauses: Sequence[tuple[Clause, int]],
    encoding: SpecEncoding,
    line: int,
) -> None:
    """Every encoded clause is Z3's own reading of its assertion.

    The expansion re-implements Z3's inlining of helpers (argument conversions,
    ``:named`` abbreviations, capture avoidance); this guard makes a divergence
    a load error instead of a verdict about a different formula.  ``reference``
    is in the private context of :func:`_check_with_z3`; each encoded clause is
    translated into it for the comparison (never the other way round).
    """
    if len(reference) != len(clauses):
        raise _BlockError(
            f"internal error: Z3 reads {len(reference)} "
            f"{'assertion' if len(reference) == 1 else 'assertions'} but Custodes "
            f"expanded {len(clauses)}; please report this bug",
            line,
        )
    for original, (clause, index) in zip(reference, clauses, strict=True):
        encoded = encoding.pre if clause.kind is ClauseKind.REQUIRES else encoding.post
        if not _same_term(original, encoded[index].value.translate(original.ctx)):
            raise _BlockError(
                f"internal error: the expanded clause `{_shorten(clause.source)}` does not mean "
                "what Z3 reads from the assertion (inlining the helpers changed it), so it is "
                "not analysed; please report this bug",
                clause.location.line if clause.location and clause.location.line else line,
            )


def _shorten(text: str, limit: int = 80) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def _normalize(source: str) -> str:
    text = source.removeprefix("﻿")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _load(source: str, origin: str | None) -> AdapterResult:
    text = _normalize(source)
    try:
        commands = _read(text)
    except _ReadError as exc:
        return AdapterResult(
            units=[], errors=[SpecParseError(exc.message, path=origin, line=exc.line)]
        )
    taken = _all_symbols(c.node for c in commands)
    file_errors: list[SpecParseError] = []
    blocks: list[_Block] = []
    shared = _Shared()
    marker_positions = [i for i, c in enumerate(commands) if _marker_name(c.node)[0]]
    if not marker_positions:
        if any(_is_substantive(c) for c in commands):
            stem = Path(origin).stem if origin else ""
            first_line = commands[0].line if commands else 1
            blocks.append(_Block(stem or _DEFAULT_BLOCK_NAME, first_line, commands))
    else:
        file_errors.extend(
            _read_shared(text, commands[: marker_positions[0]], shared, taken, origin)
        )
        bounds = [*marker_positions, len(commands)]
        for start, stop in itertools.pairwise(bounds):
            marker = commands[start]
            _, name = _marker_name(marker.node)
            blocks.append(
                _Block(
                    name or f"<block at line {marker.line}>",
                    marker.line,
                    commands[start + 1 : stop],
                    None
                    if name is not None
                    else f'`(set-info {_FUNCTION_ATTRIBUTE} "<name>")` needs a non-empty '
                    "function name",
                )
            )
    units: list[FunctionUnit] = []
    block_errors: list[SpecParseError] = []
    seen: dict[str, int] = {}
    for block in blocks:
        try:
            if block.marker_error is not None:
                raise _BlockError(block.marker_error, block.line)
            if block.name in seen:
                raise _BlockError(
                    f"function `{block.name}` is already defined at line {seen[block.name]}",
                    block.line,
                )
            seen[block.name] = block.line
            units.append(_load_block(text, block, shared, set(taken), origin))
        except _BlockError as exc:
            block_errors.append(
                SpecParseError(f"`{block.name}`: {exc.message}", path=origin, line=exc.line)
            )
        except SpecParseError as exc:
            block_errors.append(exc)
        except (RecursionError, MemoryError) as exc:
            reason = (
                "the clauses are nested too deeply to analyse"
                if isinstance(exc, RecursionError)
                else "the block is too large to analyse (out of memory)"
            )
            block_errors.append(
                SpecParseError(f"`{block.name}`: {reason}", path=origin, line=block.line)
            )
    return AdapterResult(units=units, errors=[*file_errors, *block_errors])


def _read_shared(
    text: str,
    commands: Sequence[_Command],
    shared: _Shared,
    taken: set[str],
    origin: str | None,
) -> list[SpecParseError]:
    """Read the commands before the first block marker: shared helpers only."""
    errors: list[SpecParseError] = []
    expander = _Expander(taken, shared.sorts)
    # One entry per `push`: (number of helpers, number of commands) and open levels.
    scopes: list[tuple[tuple[int, int], int]] = []
    open_levels = 0
    for command in commands:
        node = command.node
        head = _head(node)
        helpers_before = len(shared.helpers)
        try:
            if head in IGNORED_COMMANDS:
                continue
            if head in _SCOPE_COMMANDS and isinstance(node, _List):
                levels = _scope_levels(node, head)
                if head == "push":
                    if levels:
                        scopes.append(((len(shared.helpers), len(shared.commands)), levels))
                        open_levels += levels
                elif levels:
                    if levels > open_levels:
                        raise _BlockError(
                            f"`(pop {levels})` has no matching `push` before the first "
                            f"`(set-info {_FUNCTION_ATTRIBUTE} ...)`",
                            node.line,
                        )
                    helper_count, command_count = _close_levels(scopes, levels)
                    open_levels -= levels
                    _drop_helpers(shared.helpers, helper_count)
                    del shared.commands[command_count:]
                continue
            if head == "set-info" and isinstance(node, _List):
                keyword, _ = _set_info_parts(node)
                if keyword.startswith(_CUSTODES_ATTRIBUTE_PREFIX):
                    raise _BlockError(
                        f"`{keyword}` must follow `(set-info {_FUNCTION_ATTRIBUTE} ...)`",
                        node.line,
                    )
                continue
            if head in ("define-fun", "define-const") and isinstance(node, _List):
                definition = _definition(node, head)
                if definition.name in shared.helpers or definition.name == RESULT_NAME:
                    raise _BlockError(f"`{definition.name}` is declared twice", node.line)
                # Expand first: the bounded expansion rejects helper chains whose
                # inlining explodes, before Z3 (whose own expansion would) sees them.
                helper = expander.define(definition, shared.helpers)
                _check_with_z3(text, [*shared.commands, command], node.line)
                shared.helpers[definition.name] = helper
                shared.commands.append(command)
                continue
            raise _BlockError(
                f"`{head or _preview(node)}` must follow `(set-info {_FUNCTION_ATTRIBUTE} ...)`;"
                " only `define-fun` helpers can be shared by all blocks",
                node.line,
            )
        except _BlockError as exc:
            # A failed definition leaves nothing behind (not even its `:named` terms).
            _drop_helpers(shared.helpers, helpers_before)
            errors.append(SpecParseError(exc.message, path=origin, line=exc.line))
        except (RecursionError, MemoryError) as exc:
            _drop_helpers(shared.helpers, helpers_before)
            reason = (
                "helper is nested too deeply to analyse"
                if isinstance(exc, RecursionError)
                else "helper is too large to analyse (out of memory)"
            )
            errors.append(SpecParseError(reason, path=origin, line=command.line))
    return errors


def _drop_helpers(helpers: dict[str, _Helper], count: int) -> None:
    """Remove every helper but the first ``count`` (in definition order)."""
    for name in list(itertools.islice(helpers, count, None)):
        del helpers[name]


def _load_block(
    text: str, block: _Block, shared: _Shared, taken: set[str], origin: str | None
) -> FunctionUnit:
    reader = _BlockReader(shared_names=frozenset(shared.helpers))
    for command in block.commands:
        reader.read(command)
    if reader.result_type is None:
        raise _BlockError(
            f"no `(declare-const {RESULT_NAME} <sort>)`: the return value must be declared",
            block.line,
        )
    domain_bounds = reader.domain_bounds()

    # 1. Inline the helpers and `:named` abbreviations (bounded work and output
    #    size), converting helper arguments between Int and Real as Z3 does.
    #    This runs before Z3 reads the block, because Z3's own expansion of
    #    nested helpers is exponential and unbounded.
    declared = {param.name: sort_of(param.type) for param in reader.params}
    declared[RESULT_NAME] = sort_of(reader.result_type)
    expander = _Expander(taken, _Sorts(declared, shared.sorts), frozenset(declared))
    helpers: dict[str, _Helper] = dict(shared.helpers)
    expanded: list[tuple[_Assertion, _SExpr, str]] = []
    for item in reader.items:
        if isinstance(item, _Definition):
            helpers[item.name] = expander.define(item, helpers)
        else:
            term = expander.rewrite(item.term, {}, helpers)
            for name in item.names:
                expander.name(name, term, helpers)
            expanded.append((item, term, _clause_text(term, item.line)))
    # 2. Z3 reads the block as written: sorts, arities, declare-before-use.
    reference = _check_with_z3(text, [*shared.commands, *reader.checked], block.line)
    # 3. Classify the clauses.
    preconditions: list[Clause] = []
    postconditions: list[Clause] = []
    placed: list[tuple[Clause, int]] = []
    for assertion, term, source in expanded:
        clause = _clause(assertion, source, RESULT_NAME in expander.free(term), origin)
        target = preconditions if clause.kind is ClauseKind.REQUIRES else postconditions
        placed.append((clause, len(target)))
        target.append(clause)

    spec = SpecIR(
        name=block.name,
        params=reader.params,
        return_type=reader.result_type,
        preconditions=preconditions,
        postconditions=postconditions,
        meta=SpecMeta(nondeterministic=reader.nondeterministic, domain_bounds=domain_bounds),
        location=SourceSpan(path=origin, line=block.line),
    )
    # 4. The expanded clauses must encode exactly as the engines will encode them,
    #    and each encoding must be Z3's own reading of its assertion.
    try:
        encoding = encode_spec(spec)
    except SpecParseError:
        raise
    except (CustodesError, z3.Z3Exception, ValueError) as exc:
        raise _BlockError(f"cannot encode the spec: {exc}", block.line) from exc
    _check_meaning(reference, placed, encoding, block.line)
    return FunctionUnit(spec=spec, implementation=None)


def _clause_text(term: _SExpr, line: int) -> str:
    try:
        return _render(term)
    except _TooLargeError:
        raise _BlockError(
            f"the clause is longer than {MAX_CLAUSE_LENGTH} characters after inlining "
            "the `define-fun` helpers",
            line,
        ) from None


def _clause(
    assertion: _Assertion, source: str, mentions_result: bool, origin: str | None
) -> Clause:
    label = assertion.label
    if label is not None and label.startswith(PRECONDITION_PREFIXES):
        if mentions_result:
            raise _BlockError(
                f"precondition `{label}` mentions `{RESULT_NAME}`; preconditions may only "
                "constrain the parameters",
                assertion.line,
            )
        kind = ClauseKind.REQUIRES
    elif label is not None and label.startswith(POSTCONDITION_PREFIXES):
        kind = ClauseKind.ENSURES
    else:
        kind = ClauseKind.ENSURES if mentions_result else ClauseKind.REQUIRES
    return Clause(
        kind=kind,
        source=source,
        language=ClauseLanguage.SMTLIB,
        expr=None,
        label=label,
        location=SourceSpan(path=origin, line=assertion.line),
    )
