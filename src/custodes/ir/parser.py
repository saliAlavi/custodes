"""Safe translation of Python ``ast`` expressions into typed SpecIR.

Nothing here executes code: text is parsed with :func:`ast.parse` and every node
is checked against the grammar below.  Anything else raises
:class:`~custodes.errors.UnsupportedExpressionError` (or its subclass
:class:`~custodes.errors.SpecTypeError` for ill-typed but well-formed input).

Grammar (see ``docs/ARCHITECTURE.md`` for the full typing table):

* literals ``int``, ``float``, ``bool``, ``str``; names of parameters, ``result``
  (postconditions only), quantifier variables and module constants;
* ``+ - * / // %``, unary ``- +``, ``**`` with a literal exponent ``0..16`` (kept as
  a ``pow`` node so the evaluator computes Python's ``**``);
* ``== != < <= > >= in not in`` including chains such as ``0 <= i < n``;
* ``and``, ``or``, ``not``, ``implies(a, b)``, ``iff(a, b)``, ``xor(a, b)``;
* ``a if c else b``; ``abs``, ``min``, ``max``, ``len``, ``int``, ``float``, ``bool``;
* subscripts ``xs[i]`` / ``s[i]``; bounded quantifiers
  ``forall("i", lo, hi, body)`` and ``exists("i", lo, hi, body)``.

Python truthiness is made explicit: in a condition position (a whole clause, an
``if``/ternary test, an operand of ``not``/``and``/``or`` in condition position,
an argument of ``implies``/``iff``/``xor``) a non-``bool`` value ``v`` becomes
``v != 0`` (numbers) or ``len(v) != 0`` (``str``/``list``).

Expressions nested more than :data:`MAX_EXPRESSION_DEPTH` levels (in the Python
syntax tree or in the typed IR) are rejected.  The limit is fixed, so whether an
expression is accepted does not depend on how deep the caller's stack is, and it
is low enough that every recursive consumer (encoder, evaluator) and pydantic's
JSON serialisation handle any accepted expression.
"""

from __future__ import annotations

import ast
import keyword
import re
import sys
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from typing import Literal, NamedTuple

from custodes.errors import SpecParseError, SpecTypeError, UnsupportedExpressionError
from custodes.ir.schema import (
    BOOL,
    INT,
    REAL,
    STR,
    BinOp,
    BinOpName,
    BoolOp,
    Call,
    Clause,
    ClauseKind,
    Compare,
    CompareOpName,
    Const,
    ConstValue,
    Expr,
    IfExp,
    LogicOp,
    Name,
    Param,
    Quantifier,
    SourceSpan,
    SpecIR,
    SpecMeta,
    Subscript,
    TypeInfo,
    TypeKind,
    UnaryOp,
    expr_depth,
    seq_of,
)

RESULT_NAME = "result"
LOGIC_FUNCTIONS = frozenset({"implies", "iff", "xor"})
QUANTIFIER_FUNCTIONS = frozenset({"forall", "exists"})
BUILTIN_FUNCTIONS = frozenset({"abs", "min", "max", "len", "int", "float", "bool"})
RESERVED_NAMES = (
    frozenset({RESULT_NAME}) | LOGIC_FUNCTIONS | QUANTIFIER_FUNCTIONS | BUILTIN_FUNCTIONS
)
MAX_POW_EXPONENT = 16
TOO_DEEPLY_NESTED = "expression is too deeply nested to analyse"

MAX_EXPRESSION_DEPTH = 32
"""Deepest expression (nodes on the longest root-to-leaf path) the parser accepts.

Checked on the Python syntax tree before translation and on the typed IR after
it.  The binding limit is pydantic-core's serialiser, which stops at 255 nested
values on Linux and macOS but at 99 on Windows (``RECURSION_GUARD_LIMIT``, to
protect the smaller stack there).  An IR level costs it at most two of those
(comparisons and ``and``/``or`` hold their operands in a list), and a
``FunctionUnit`` adds 5, so the deepest accepted unit uses 2 * 32 + 5 = 69 on
every platform and leaves 30 for the models around it.  The same limit applies
on every platform, so whether a clause is accepted never depends on where
Custodes runs (ADR 0028).  The shipped benchmark's deepest clause is 6 deep.
JSON reading (200 levels), the recursive translation, encoding and evaluation
are all far from their limits at this depth.
"""

_UNSHOWABLE = "<expression too deeply nested to show>"
_LINE_BREAK = re.compile(r"\r\n|\r|\n")

_BINOPS: dict[type[ast.operator], BinOpName] = {
    ast.Add: "add",
    ast.Sub: "sub",
    ast.Mult: "mul",
    ast.Div: "div",
    ast.FloorDiv: "floordiv",
    ast.Mod: "mod",
}
_CMPOPS: dict[type[ast.cmpop], CompareOpName] = {
    ast.Eq: "eq",
    ast.NotEq: "ne",
    ast.Lt: "lt",
    ast.LtE: "le",
    ast.Gt: "gt",
    ast.GtE: "ge",
    ast.In: "in",
    ast.NotIn: "notin",
}
_ORDERING = frozenset({"lt", "le", "gt", "ge"})
_EQUALITY = frozenset({"eq", "ne"})
_SCALAR_ANNOTATIONS: dict[str, TypeInfo] = {"int": INT, "float": REAL, "bool": BOOL, "str": STR}


# ---------------------------------------------------------------------------
# Expression parsing
# ---------------------------------------------------------------------------


def has_too_many_digits(value: int) -> bool:
    """Whether ``value`` has more decimal digits than Python converts to text.

    Python refuses ``str(int)`` beyond ``sys.get_int_max_str_digits()`` digits
    (4300 by default), so such a number can be neither encoded for Z3 (which
    takes numerals as text) nor printed in a report.  Hex literals reach it
    without any digit limit.
    """
    limit = sys.get_int_max_str_digits()
    magnitude = abs(value)
    # Below 2**(3 * limit) < 10**limit no power of ten needs to be computed.
    return bool(limit) and magnitude.bit_length() > 3 * limit and magnitude >= 10**limit


def too_many_digits_message(value: int) -> str:
    """The error text for an integer :func:`has_too_many_digits` rejects."""
    limit = sys.get_int_max_str_digits()
    return (
        f"integer with about {int(abs(value).bit_length() * 0.30103)} decimal digits is "
        f"longer than Custodes can encode or report (at most {limit} digits)"
    )


def parse_expression(
    text: str,
    scope: Mapping[str, TypeInfo],
    *,
    constants: Mapping[str, ConstValue] | None = None,
    as_condition: bool = True,
) -> Expr:
    """Parse expression text into typed IR.

    Args:
        text: A single Python expression, e.g. ``"implies(a > 0, result == a)"``.
        scope: Types of the names the expression may reference.
        constants: Module-level literal constants, inlined as :class:`Const`.
        as_condition: Parse in condition position (truthiness made explicit, result
            type ``bool``).  With ``False`` the natural type of the value is kept.

    Returns:
        The typed expression.

    Raises:
        UnsupportedExpressionError: on syntax outside the grammar or a syntax error.
        SpecTypeError: on an ill-typed expression.

    Example:
        >>> parse_expression("x > 0", {"x": INT}).type == BOOL
        True
    """
    stripped = text.strip()
    leading = text[: len(text) - len(text.lstrip())]
    # Columns are reported against `text`: on the first line of the stripped text
    # they shift by the indentation that `strip` removed.
    shift = len(leading) - (max(leading.rfind("\n"), leading.rfind("\r")) + 1)
    try:
        tree = ast.parse(stripped, mode="eval")
    except SyntaxError as exc:
        column = _syntax_error_column(exc, stripped, shift)
        raise UnsupportedExpressionError(
            f"invalid Python syntax: {exc.msg}", source=text, col_offset=column
        ) from exc
    except (ValueError, RecursionError, MemoryError) as exc:
        raise UnsupportedExpressionError(_parse_failure(exc), source=text) from exc
    assert isinstance(tree, ast.Expression)
    return _parse_node(
        tree.body,
        scope,
        constants=constants,
        as_condition=as_condition,
        source=text,
        column=_column_mapper(stripped, shift),
    )


_LONE_SURROGATE = (
    "contains a lone surrogate (U+D800..U+DFFF), which is not valid Unicode text and "
    "cannot be analysed or reported"
)


def has_lone_surrogate(text: str) -> bool:
    """True if ``text`` contains a surrogate code point (U+D800..U+DFFF).

    Such a string is not valid Unicode: it cannot be encoded as UTF-8, so it can
    be neither reported (JSON) nor encoded for Z3.
    """
    return any("\ud800" <= char <= "\udfff" for char in text)


def _parse_failure(exc: BaseException) -> str:
    """Why :func:`ast.parse` failed with something other than a ``SyntaxError``."""
    if isinstance(exc, (RecursionError, MemoryError)):  # CPython's parser stack limits
        return TOO_DEEPLY_NESTED
    if isinstance(exc, UnicodeError):
        return "the text contains a character that is not valid Unicode (a lone surrogate)"
    return f"invalid text: {exc}"


def _parse_python(text: str, mode: Literal["eval", "exec"], what: str) -> ast.AST:
    """:func:`ast.parse` with every failure turned into UnsupportedExpressionError."""
    try:
        return ast.parse(text, mode=mode)
    except SyntaxError as exc:
        raise UnsupportedExpressionError(f"invalid {what}: {exc.msg}") from exc
    except (ValueError, RecursionError, MemoryError) as exc:
        raise UnsupportedExpressionError(f"invalid {what}: {_parse_failure(exc)}") from exc


def _syntax_error_column(exc: SyntaxError, stripped: str, shift: int) -> int | None:
    """The 0-based column of a syntax error in the original clause text.

    ``exc`` comes from parsing ``stripped`` (the text without the ``shift``
    leading characters of its first line).  Python reports an error at the end of
    the input (``x >``) with offset 0; that error is placed just past the last
    character of its line, never at a negative column.
    """
    if exc.offset is None:
        return None
    lineno = exc.lineno or 1
    offset = exc.offset - 1
    if offset < 0:
        lines = stripped.splitlines() or [""]
        offset = len(lines[min(max(lineno, 1), len(lines)) - 1])
    return offset + (shift if lineno == 1 else 0)


def _column_mapper(text: str, shift: int) -> Callable[[ast.AST], int | None]:
    """Map a node's UTF-8 byte column in ``text`` to a character column in the original."""
    lines = _LINE_BREAK.split(text)

    def column(node: ast.AST) -> int | None:
        """0-based character column of ``node`` in the caller's original text."""
        offset: int | None = getattr(node, "col_offset", None)
        line: int | None = getattr(node, "lineno", None)
        if offset is None or line is None or not 1 <= line <= len(lines):
            return offset
        prefix = lines[line - 1].encode("utf-8")[:offset].decode("utf-8", errors="ignore")
        return len(prefix) + (shift if line == 1 else 0)

    return column


def _raw_column(node: ast.AST) -> int | None:
    return getattr(node, "col_offset", None)


def ast_depth(node: ast.AST) -> int:
    """Expression nodes on the longest root-to-leaf path below ``node`` (iterative)."""
    deepest = 0
    stack: list[tuple[ast.AST, int]] = [(node, 1 if isinstance(node, ast.expr) else 0)]
    while stack:
        current, depth = stack.pop()
        deepest = max(deepest, depth)
        for child in ast.iter_child_nodes(current):
            stack.append((child, depth + 1 if isinstance(child, ast.expr) else depth))
    return deepest


def safe_unparse(node: ast.AST, *, max_depth: int = 4 * MAX_EXPRESSION_DEPTH) -> str:
    """``ast.unparse(node)`` for messages; a placeholder if it is too deep to unparse safely."""
    if ast_depth(node) > max_depth:
        return _UNSHOWABLE
    try:
        return ast.unparse(node)
    except (RecursionError, MemoryError, ValueError):
        return _UNSHOWABLE


def parse_expr_node(
    node: ast.expr,
    scope: Mapping[str, TypeInfo],
    *,
    constants: Mapping[str, ConstValue] | None = None,
    as_condition: bool = False,
    source: str | None = None,
) -> Expr:
    """Translate an already-parsed ``ast.expr`` into typed IR.

    Used by the spec parser and by the symbolic function translator (where
    ``scope`` holds parameter and local-variable types).

    Args:
        node: The expression node.
        scope: Types of the names the expression may reference.
        constants: Module-level literal constants, inlined as :class:`Const`.
        as_condition: Parse in condition position (see module docstring).
        source: Text used in error messages (defaults to ``ast.unparse(node)``).

    Raises:
        UnsupportedExpressionError, SpecTypeError: as for :func:`parse_expression`;
            also for an expression nested more than :data:`MAX_EXPRESSION_DEPTH`
            levels deep (e.g. a sum of more than 64 terms).
    """
    return _parse_node(
        node,
        scope,
        constants=constants,
        as_condition=as_condition,
        source=source,
        column=_raw_column,
    )


def _parse_node(
    node: ast.expr,
    scope: Mapping[str, TypeInfo],
    *,
    constants: Mapping[str, ConstValue] | None,
    as_condition: bool,
    source: str | None,
    column: Callable[[ast.AST], int | None],
) -> Expr:
    if ast_depth(node) > MAX_EXPRESSION_DEPTH:
        raise UnsupportedExpressionError(TOO_DEEPLY_NESTED, source=source)
    try:
        shown = source if source is not None else ast.unparse(node)
        parser = _ExprParser(scope, constants or {}, shown, column)
        expr = parser.condition(node) if as_condition else parser.value(node)
    except RecursionError as exc:  # only reachable from an already very deep stack
        raise UnsupportedExpressionError(TOO_DEEPLY_NESTED, source=source) from exc
    if expr_depth(expr) > MAX_EXPRESSION_DEPTH:  # truthiness adds IR levels
        raise UnsupportedExpressionError(TOO_DEEPLY_NESTED, source=source)
    return expr


def truthy(expr: Expr) -> Expr:
    """Return a ``bool`` expression equal to Python's ``bool(expr)``.

    Raises:
        SpecTypeError: never for supported types (all have a truthiness rule).
    """
    kind = expr.type.kind
    if kind is TypeKind.BOOL:
        return expr
    if kind is TypeKind.INT:
        return Compare(type=BOOL, ops=["ne"], operands=[expr, Const(type=INT, value=0)])
    if kind is TypeKind.REAL:
        return Compare(type=BOOL, ops=["ne"], operands=[expr, Const(type=REAL, value=0.0)])
    length = Call(type=INT, func="len", args=[expr])
    return Compare(type=BOOL, ops=["ne"], operands=[length, Const(type=INT, value=0)])


def _numeric_join(a: TypeInfo, b: TypeInfo) -> TypeInfo:
    return INT if a.kind is TypeKind.INT and b.kind is TypeKind.INT else REAL


class _ExprParser:
    """Recursive translator for one expression; holds scope and bound variables."""

    def __init__(
        self,
        scope: Mapping[str, TypeInfo],
        constants: Mapping[str, ConstValue],
        source: str,
        column: Callable[[ast.AST], int | None] = _raw_column,
    ):
        self.scope = scope
        self.constants = constants
        self.source = source
        self.column = column
        self.bound: dict[str, TypeInfo] = {}

    # -- errors ------------------------------------------------------------

    def _unsupported(self, node: ast.AST, reason: str) -> UnsupportedExpressionError:
        return UnsupportedExpressionError(
            reason,
            source=self.source,
            node_type=type(node).__name__,
            col_offset=self.column(node),
        )

    def _type_error(self, node: ast.AST, reason: str) -> SpecTypeError:
        return SpecTypeError(
            reason,
            source=self.source,
            node_type=type(node).__name__,
            col_offset=self.column(node),
        )

    # -- entry points ------------------------------------------------------

    def condition(self, node: ast.expr) -> Expr:
        """Parse ``node`` in condition position; the result has type ``bool``."""
        if isinstance(node, ast.BoolOp):
            op = "and" if isinstance(node.op, ast.And) else "or"
            return BoolOp(type=BOOL, op=op, values=[self.condition(v) for v in node.values])
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return UnaryOp(type=BOOL, op="not", operand=self.condition(node.operand))
        return truthy(self.value(node))

    def value(self, node: ast.expr) -> Expr:
        """Parse ``node`` in value position, keeping its natural type."""
        match node:
            case ast.Constant():
                return self._constant(node)
            case ast.Name():
                return self._name(node)
            case ast.UnaryOp():
                return self._unary(node)
            case ast.BinOp():
                return self._binop(node)
            case ast.Compare():
                return self._compare(node)
            case ast.BoolOp():
                return self._boolop_value(node)
            case ast.IfExp():
                return self._ifexp(node)
            case ast.Call():
                return self._call(node)
            case ast.Subscript():
                return self._subscript(node)
            case _:
                raise self._unsupported(node, f"unsupported expression `{ast.unparse(node)}`")

    # -- leaves ------------------------------------------------------------

    def _constant(self, node: ast.Constant) -> Expr:
        value = node.value
        if isinstance(value, bool):
            return Const(type=BOOL, value=value)
        if isinstance(value, int):
            if has_too_many_digits(value):
                raise self._unsupported(node, too_many_digits_message(value))
            return Const(type=INT, value=value)
        if isinstance(value, float):
            return Const(type=REAL, value=value)
        if isinstance(value, str):
            if has_lone_surrogate(value):
                raise self._unsupported(node, f"the string {_LONE_SURROGATE}")
            return Const(type=STR, value=value)
        raise self._unsupported(node, f"unsupported literal {value!r}")

    def _name(self, node: ast.Name) -> Expr:
        name = node.id
        if name in self.bound:
            return Name(type=self.bound[name], id=name)
        if name in self.scope:
            return Name(type=self.scope[name], id=name)
        if name in self.constants:
            value = self.constants[name]
            if isinstance(value, str) and has_lone_surrogate(value):
                raise self._unsupported(node, f"the module constant `{name}` {_LONE_SURROGATE}")
            return self._constant(ast.Constant(value=value))
        if name == RESULT_NAME:
            raise self._unsupported(node, "`result` may only be used in postconditions")
        raise self._unsupported(node, f"unknown name `{name}`")

    # -- operators ---------------------------------------------------------

    def _unary(self, node: ast.UnaryOp) -> Expr:
        if isinstance(node.op, ast.Not):
            return UnaryOp(type=BOOL, op="not", operand=self.condition(node.operand))
        if isinstance(node.op, (ast.USub, ast.UAdd)):
            operand = self.value(node.operand)
            if not operand.type.is_numeric:
                raise self._type_error(node, f"unary minus/plus needs a number, got {operand.type}")
            if isinstance(node.op, ast.UAdd):
                return operand
            if isinstance(operand, Const) and not isinstance(operand.value, (bool, str)):
                return Const(type=operand.type, value=-operand.value)
            return UnaryOp(type=operand.type, op="neg", operand=operand)
        raise self._unsupported(node, f"unsupported unary operator `{ast.unparse(node)}`")

    def _binop(self, node: ast.BinOp) -> Expr:
        if isinstance(node.op, ast.Pow):
            return self._power(node)
        op = _BINOPS.get(type(node.op))
        if op is None:
            raise self._unsupported(node, f"unsupported operator in `{ast.unparse(node)}`")
        left = self.value(node.left)
        right = self.value(node.right)
        lt, rt = left.type, right.type
        if op == "add" and lt == rt and lt.kind in (TypeKind.STR, TypeKind.SEQ):
            return BinOp(type=lt, op="add", left=left, right=right)
        if not (lt.is_numeric and rt.is_numeric):
            raise self._type_error(node, f"operator `{op}` is not defined for {lt} and {rt}")
        result_type = REAL if op == "div" else _numeric_join(lt, rt)
        return BinOp(type=result_type, op=op, left=left, right=right)

    def _power(self, node: ast.BinOp) -> Expr:
        base = self.value(node.left)
        exponent = self.value(node.right)
        if not base.type.is_numeric:
            raise self._type_error(node, f"`**` needs a numeric base, got {base.type}")
        if not (
            isinstance(exponent, Const)
            and type(exponent.value) is int
            and 0 <= exponent.value <= MAX_POW_EXPONENT
        ):
            raise self._unsupported(
                node,
                f"`**` is supported only with a literal integer exponent 0..{MAX_POW_EXPONENT}",
            )
        if exponent.value == 1:  # exact for int and float (x ** 1 == x, never overflows)
            return base
        # Kept as a node: Python's float `**` rounds differently from repeated
        # multiplication and raises OverflowError where `x * x` gives inf.  The base
        # is always evaluated (`e ** 0` raises wherever `e` does).
        return BinOp(type=base.type, op="pow", left=base, right=exponent)

    def _compare(self, node: ast.Compare) -> Expr:
        operands = [self.value(node.left), *(self.value(c) for c in node.comparators)]
        ops: list[CompareOpName] = []
        for index, cmp in enumerate(node.ops):
            op = _CMPOPS.get(type(cmp))
            if op is None:
                raise self._unsupported(node, f"unsupported comparison in `{ast.unparse(node)}`")
            self._check_comparable(node, op, operands[index].type, operands[index + 1].type)
            ops.append(op)
        return Compare(type=BOOL, ops=ops, operands=operands)

    def _check_comparable(
        self, node: ast.AST, op: CompareOpName, left: TypeInfo, right: TypeInfo
    ) -> None:
        if op in ("in", "notin"):
            if left.kind is TypeKind.STR and right.kind is TypeKind.STR:
                return
            if right.kind is TypeKind.SEQ and right.elem == left:
                return
            raise self._type_error(node, f"`in` is not defined for {left} in {right}")
        if left.is_numeric and right.is_numeric:
            return
        if left == right and left.kind is TypeKind.STR:
            return
        if left == right and op in _EQUALITY:
            return
        raise self._type_error(node, f"cannot compare {left} with {right} using `{op}`")

    def _boolop_value(self, node: ast.BoolOp) -> Expr:
        values = [self.value(v) for v in node.values]
        if any(v.type != BOOL for v in values):
            raise self._type_error(
                node,
                "`and`/`or` operands must be bool here (in value position Python returns an operand)",
            )
        op = "and" if isinstance(node.op, ast.And) else "or"
        return BoolOp(type=BOOL, op=op, values=values)

    def _ifexp(self, node: ast.IfExp) -> Expr:
        cond = self.condition(node.test)
        body = self.value(node.body)
        orelse = self.value(node.orelse)
        if body.type == orelse.type:
            result_type = body.type
        elif body.type.is_numeric and orelse.type.is_numeric:
            result_type = REAL
        else:
            raise self._type_error(
                node, f"conditional branches have types {body.type} and {orelse.type}"
            )
        return IfExp(type=result_type, cond=cond, body=body, orelse=orelse)

    def _subscript(self, node: ast.Subscript) -> Expr:
        if isinstance(node.slice, ast.Slice):
            raise self._unsupported(node, "slices are not supported")
        value = self.value(node.value)
        index = self.value(node.slice)
        if index.type != INT:
            raise self._type_error(node, f"index must be int, got {index.type}")
        if value.type.kind is TypeKind.SEQ and value.type.elem is not None:
            return Subscript(type=value.type.elem, value=value, index=index)
        if value.type.kind is TypeKind.STR:
            return Subscript(type=STR, value=value, index=index)
        raise self._type_error(node, f"cannot index a value of type {value.type}")

    # -- calls -------------------------------------------------------------

    def _call(self, node: ast.Call) -> Expr:
        if not isinstance(node.func, ast.Name):
            raise self._unsupported(node, f"unsupported call `{ast.unparse(node.func)}`")
        if node.keywords or any(isinstance(a, ast.Starred) for a in node.args):
            raise self._unsupported(node, "keyword and starred arguments are not supported")
        name = node.func.id
        if name in self.scope or name in self.bound:
            raise self._unsupported(node, f"`{name}` is a variable, not a function")
        if name in LOGIC_FUNCTIONS:
            return self._logic(node, name)
        if name in QUANTIFIER_FUNCTIONS:
            return self._quantifier(node, name)
        if name in BUILTIN_FUNCTIONS:
            return self._builtin(node, name)
        raise self._unsupported(node, f"unsupported function `{name}`")

    def _expect_args(self, node: ast.Call, name: str, count: int) -> None:
        if len(node.args) != count:
            noun = "argument" if count == 1 else "arguments"
            raise self._type_error(node, f"`{name}` takes {count} {noun}, got {len(node.args)}")

    def _logic(self, node: ast.Call, name: str) -> Expr:
        self._expect_args(node, name, 2)
        left = self.condition(node.args[0])
        right = self.condition(node.args[1])
        op = "implies" if name == "implies" else "iff" if name == "iff" else "xor"
        return LogicOp(type=BOOL, op=op, left=left, right=right)

    def _quantifier(self, node: ast.Call, name: str) -> Expr:
        self._expect_args(node, name, 4)
        var_node = node.args[0]
        if not (isinstance(var_node, ast.Constant) and isinstance(var_node.value, str)):
            raise self._type_error(
                node, f"first argument of `{name}` must be a string literal variable name"
            )
        # Python NFKC-normalises identifiers (`ℌ` is read as `H`), so the body's
        # references are normalised; the variable name must be too.
        var = unicodedata.normalize("NFKC", var_node.value)
        if not var.isidentifier() or keyword.iskeyword(var):
            raise self._type_error(node, f"`{var}` is not a valid variable name")
        # A module constant of the same name is shadowed inside the body, as by the
        # variable of a Python generator expression (`_name` reads bound names
        # first); the runtime check reads the contract the same way.  Parameters,
        # reserved names and enclosing quantifier variables cannot be shadowed.
        if var in self.scope or var in self.bound or var in RESERVED_NAMES:
            raise self._type_error(node, f"quantifier variable `{var}` shadows an existing name")
        lo = self.value(node.args[1])
        hi = self.value(node.args[2])
        if lo.type != INT or hi.type != INT:
            raise self._type_error(node, f"`{name}` bounds must be int")
        self.bound[var] = INT
        try:
            body = self.condition(node.args[3])
        finally:
            del self.bound[var]
        kind = "forall" if name == "forall" else "exists"
        return Quantifier(type=BOOL, kind=kind, var=var, lo=lo, hi=hi, body=body)

    def _builtin(self, node: ast.Call, name: str) -> Expr:
        if name in ("min", "max"):
            if len(node.args) < 2:
                raise self._type_error(node, f"`{name}` needs at least two arguments")
            args = [self.value(a) for a in node.args]
            if not all(a.type.is_numeric for a in args):
                raise self._type_error(node, f"`{name}` arguments must be numbers")
            result_type = INT if all(a.type == INT for a in args) else REAL
            return Call(type=result_type, func="min" if name == "min" else "max", args=args)
        self._expect_args(node, name, 1)
        if name == "bool":
            return truthy(self.value(node.args[0]))
        arg = self.value(node.args[0])
        if name == "abs":
            if not arg.type.is_numeric:
                raise self._type_error(node, f"`abs` needs a number, got {arg.type}")
            return Call(type=arg.type, func="abs", args=[arg])
        if name == "len":
            if not arg.type.is_sized:
                raise self._type_error(node, f"`len` needs str or list, got {arg.type}")
            return Call(type=INT, func="len", args=[arg])
        if not arg.type.is_numeric:
            raise self._type_error(node, f"`{name}` needs a number, got {arg.type}")
        if name == "int":
            return arg if arg.type == INT else Call(type=INT, func="int", args=[arg])
        # `float(e)` may be dropped only for a float literal.  Any other float-typed
        # value, a float-declared name included, can hold a native `int` at run time
        # (Python's typing accepts `int` for `float`, and so do the engines and the
        # runtime checks), and converting it rounds beyond 2**53 and raises
        # OverflowError from about 2**1024.  The evaluator must do that conversion; the
        # encoder reads `float` of a Real term as the identity (the Real abstraction).
        if arg.type == REAL and isinstance(arg, Const):
            return arg
        return Call(type=REAL, func="float", args=[arg])


# ---------------------------------------------------------------------------
# Types and signatures
# ---------------------------------------------------------------------------


def parse_annotation(node: ast.expr | None, *, context: str = "annotation") -> TypeInfo:
    """Translate a type annotation node into :class:`TypeInfo`.

    Supports ``int``, ``float``, ``bool``, ``str``, ``list[T]``, ``List[T]`` and
    ``typing.List[T]`` for scalar ``T``, and the same spelled as string literals.

    Raises:
        UnsupportedExpressionError: for a missing or unsupported annotation.
    """
    if node is None:
        raise UnsupportedExpressionError(f"missing type annotation for {context}")
    if ast_depth(node) > MAX_EXPRESSION_DEPTH:
        raise UnsupportedExpressionError(f"unsupported type for {context}: {TOO_DEEPLY_NESTED}")
    text = safe_unparse(node)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return parse_annotation_text(node.value, context=context)
    if isinstance(node, ast.Name) and node.id in _SCALAR_ANNOTATIONS:
        return _SCALAR_ANNOTATIONS[node.id]
    if isinstance(node, ast.Subscript):
        container = node.value
        container_name = (
            container.id
            if isinstance(container, ast.Name)
            else container.attr
            if isinstance(container, ast.Attribute)
            else None
        )
        if container_name in ("list", "List"):
            elem = parse_annotation(node.slice, context=context)
            if elem.kind is TypeKind.SEQ:
                raise UnsupportedExpressionError(
                    f"nested lists are not supported ({context}: {text})"
                )
            return seq_of(elem)
    raise UnsupportedExpressionError(f"unsupported type `{text}` for {context}")


def parse_annotation_text(text: str, *, context: str = "annotation") -> TypeInfo:
    """Parse a type written as text, e.g. ``"list[int]"``.

    Raises:
        UnsupportedExpressionError: for invalid text or an unsupported type.
    """
    tree = _parse_python(text.strip(), "eval", f"type for {context}")
    assert isinstance(tree, ast.Expression)
    return parse_annotation(tree.body, context=context)


def params_from_arguments(args: ast.arguments, *, function_name: str) -> list[Param]:
    """Build typed parameters from a function's ``ast.arguments``.

    Only plain positional-or-keyword parameters with annotations are supported.

    Raises:
        UnsupportedExpressionError: for ``*args``, ``**kwargs``, keyword-only or
            positional-only parameters, missing annotations, reserved or
            duplicate names.
    """
    if args.vararg or args.kwarg or args.kwonlyargs or args.posonlyargs:
        raise UnsupportedExpressionError(
            f"`{function_name}`: only plain positional parameters are supported"
        )
    params: list[Param] = []
    seen: set[str] = set()
    for arg in args.args:
        if arg.arg in seen:
            raise UnsupportedExpressionError(
                f"`{function_name}`: duplicate parameter name `{arg.arg}`"
            )
        seen.add(arg.arg)
        if arg.arg in RESERVED_NAMES:
            raise UnsupportedExpressionError(
                f"`{function_name}`: parameter name `{arg.arg}` is reserved"
            )
        params.append(
            Param(
                name=arg.arg,
                type=parse_annotation(arg.annotation, context=f"parameter `{arg.arg}`"),
            )
        )
    return params


def parse_signature(text: str) -> tuple[str, list[Param], TypeInfo]:
    """Parse a signature such as ``"def withdraw(balance: int, amount: int) -> int"``.

    The leading ``def`` and trailing ``:`` are optional.

    Returns:
        ``(function_name, params, return_type)``.

    Raises:
        UnsupportedExpressionError: on a malformed or unsupported signature.
    """
    sig = text.strip().rstrip(":").strip()
    if not sig.startswith("def "):
        sig = "def " + sig
    module = _parse_python(sig + ":\n    pass\n", "exec", f"signature `{text}`")
    assert isinstance(module, ast.Module)
    fn = module.body[0] if module.body else None
    if not isinstance(fn, ast.FunctionDef) or len(module.body) != 1:
        raise UnsupportedExpressionError(f"invalid signature `{text}`")
    params = params_from_arguments(fn.args, function_name=fn.name)
    return_type = parse_annotation(fn.returns, context=f"return type of `{fn.name}`")
    return fn.name, params, return_type


# ---------------------------------------------------------------------------
# Clauses and specs
# ---------------------------------------------------------------------------


class ClauseSource(NamedTuple):
    """Clause text plus where it was written."""

    text: str
    location: SourceSpan | None = None


def parse_clause(
    text: str,
    kind: ClauseKind,
    params: Sequence[Param],
    return_type: TypeInfo,
    *,
    constants: Mapping[str, ConstValue] | None = None,
    location: SourceSpan | None = None,
) -> Clause:
    """Parse one Python contract clause into a :class:`Clause`.

    Preconditions see the parameters; postconditions and invariants also see
    ``result`` (typed as ``return_type``).

    Raises:
        UnsupportedExpressionError, SpecTypeError: on an unsupported or ill-typed clause.
    """
    scope: dict[str, TypeInfo] = {p.name: p.type for p in params}
    if kind is not ClauseKind.REQUIRES:
        scope[RESULT_NAME] = return_type
    expr = parse_expression(text, scope, constants=constants, as_condition=True)
    return Clause(kind=kind, source=text.strip(), expr=expr, location=location)


def build_spec(
    name: str,
    params: Sequence[Param],
    return_type: TypeInfo,
    *,
    requires: Sequence[str | ClauseSource] = (),
    ensures: Sequence[str | ClauseSource] = (),
    invariants: Sequence[str | ClauseSource] = (),
    meta: SpecMeta | None = None,
    constants: Mapping[str, ConstValue] | None = None,
    location: SourceSpan | None = None,
) -> SpecIR:
    """Build a validated :class:`SpecIR` from clause texts.

    Invariants become postconditions with kind ``INVARIANT`` (after the
    ``ensures`` clauses).

    Raises:
        SpecParseError: on duplicate/reserved parameter names or invalid ``domain_bounds``.
        UnsupportedExpressionError, SpecTypeError: on a bad clause.

    Example:
        >>> spec = build_spec("inc", [Param(name="x", type=INT)], INT, ensures=["result == x + 1"])
        >>> len(spec.postconditions)
        1
    """
    names = [p.name for p in params]
    if len(set(names)) != len(names):
        raise SpecParseError(f"`{name}`: duplicate parameter names {names}")
    for param in params:
        if param.name in RESERVED_NAMES:
            raise SpecParseError(f"`{name}`: parameter name `{param.name}` is reserved")
    meta = meta or SpecMeta()
    types = {p.name: p.type for p in params}
    for bound_name, (lo, hi) in meta.domain_bounds.items():
        if types.get(bound_name) != INT:
            raise SpecParseError(
                f"`{name}`: domain_bounds key `{bound_name}` is not an int parameter"
            )
        if lo > hi:
            raise SpecParseError(f"`{name}`: domain_bounds for `{bound_name}` has lo > hi")
        for bound in (lo, hi):
            if has_too_many_digits(bound):
                raise SpecParseError(
                    f"`{name}`: domain_bounds for `{bound_name}`: {too_many_digits_message(bound)}"
                )

    def parse_all(items: Sequence[str | ClauseSource], kind: ClauseKind) -> list[Clause]:
        clauses = []
        for item in items:
            source = item if isinstance(item, ClauseSource) else ClauseSource(item)
            clauses.append(
                parse_clause(
                    source.text,
                    kind,
                    params,
                    return_type,
                    constants=constants,
                    location=source.location,
                )
            )
        return clauses

    return SpecIR(
        name=name,
        params=list(params),
        return_type=return_type,
        preconditions=parse_all(requires, ClauseKind.REQUIRES),
        postconditions=parse_all(ensures, ClauseKind.ENSURES)
        + parse_all(invariants, ClauseKind.INVARIANT),
        meta=meta,
        location=location,
    )
