"""SpecIR: the typed intermediate representation shared by every engine.

The IR has three layers:

* :class:`TypeInfo` — the supported value types (``int``, ``float``, ``bool``,
  ``str`` and ``list[T]`` of a scalar ``T``).
* :data:`Expr` — a typed expression tree produced by :mod:`custodes.ir.parser`
  from Python ``ast`` nodes.  Every node carries its inferred ``type``.  Python
  sugar (truthiness, chained comparisons) is normalised by the parser, so the
  encoder and the evaluator see a small, fixed set of node kinds.  The parser
  bounds the nesting depth of every expression (``MAX_EXPRESSION_DEPTH``), which
  keeps recursive consumers and JSON serialisation within their limits.
* :class:`SpecIR` / :class:`FunctionUnit` — a function's signature, contract
  clauses, metadata and (optionally) its implementation source.

All models are immutable pydantic models, so a SpecIR can be serialised to JSON
(and read back) and compared structurally.  This module has no dependency on Z3.
"""

from __future__ import annotations

import ast
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr

from custodes.ir.module_scope import ContractLibrary

# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------


class TypeKind(StrEnum):
    """Kinds of values Custodes can reason about, with their Z3 sort."""

    INT = "int"  # z3.IntSort()
    REAL = "float"  # z3.RealSort()  (floating-point rounding is abstracted away)
    BOOL = "bool"  # z3.BoolSort()
    STR = "str"  # z3.StringSort()
    SEQ = "list"  # z3.SeqSort(elem)


SCALAR_KINDS = frozenset({TypeKind.INT, TypeKind.REAL, TypeKind.BOOL, TypeKind.STR})


class TypeInfo(BaseModel):
    """A value type.

    ``elem`` is set only for ``SEQ`` and must be a scalar type (no nested lists).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: TypeKind
    elem: TypeInfo | None = None

    def __str__(self) -> str:
        if self.kind is TypeKind.SEQ:
            return f"list[{self.elem}]"
        return self.kind.value

    @property
    def is_numeric(self) -> bool:
        """True for ``int`` and ``float``."""
        return self.kind in (TypeKind.INT, TypeKind.REAL)

    @property
    def is_sized(self) -> bool:
        """True for types that support ``len``: ``str`` and ``list[T]``."""
        return self.kind in (TypeKind.STR, TypeKind.SEQ)

    @property
    def uses_real(self) -> bool:
        """True if the type involves ``float`` (and therefore the Real abstraction)."""
        return self.kind is TypeKind.REAL or (self.elem is not None and self.elem.uses_real)

    @property
    def uses_str(self) -> bool:
        """True if the type involves ``str`` (whose Z3 alphabet ends at U+2FFFF)."""
        return self.kind is TypeKind.STR or (self.elem is not None and self.elem.uses_str)


INT = TypeInfo(kind=TypeKind.INT)
REAL = TypeInfo(kind=TypeKind.REAL)
BOOL = TypeInfo(kind=TypeKind.BOOL)
STR = TypeInfo(kind=TypeKind.STR)


def seq_of(elem: TypeInfo) -> TypeInfo:
    """Return the type ``list[elem]``.

    Raises:
        ValueError: if ``elem`` is not a scalar type.
    """
    if elem.kind not in SCALAR_KINDS:
        raise ValueError(f"list element type must be scalar, got {elem}")
    return TypeInfo(kind=TypeKind.SEQ, elem=elem)


# ---------------------------------------------------------------------------
# Expressions
# ---------------------------------------------------------------------------

ConstValue = StrictBool | StrictInt | StrictFloat | StrictStr
"""Python literal values allowed in expressions (``bool`` is checked before ``int``)."""

UnaryOpName = Literal["neg", "pos", "not"]
BinOpName = Literal["add", "sub", "mul", "div", "floordiv", "mod", "pow"]
CompareOpName = Literal["eq", "ne", "lt", "le", "gt", "ge", "in", "notin"]
BoolOpName = Literal["and", "or"]
LogicOpName = Literal["implies", "iff", "xor"]
BuiltinName = Literal["abs", "min", "max", "len", "int", "float"]
QuantifierKind = Literal["forall", "exists"]


class _Node(BaseModel):
    """Common base: immutable, typed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: TypeInfo


class Const(_Node):
    """A literal.  ``type`` agrees with the Python type of ``value``."""

    node: Literal["const"] = "const"
    value: ConstValue


class Name(_Node):
    """A reference to a parameter, ``result``, a local variable or a quantifier variable."""

    node: Literal["name"] = "name"
    id: str


class UnaryOp(_Node):
    """``-x`` / ``+x`` on numbers, or ``not x`` on a ``bool`` operand.

    The parser coerces a non-bool operand of ``not`` with explicit truthiness first.
    """

    node: Literal["unary"] = "unary"
    op: UnaryOpName
    operand: Expr


class BinOp(_Node):
    """Arithmetic with Python semantics.

    * ``add`` also concatenates ``str`` and ``list[T]``.
    * ``div`` is true division and always has type ``float``.
    * ``floordiv`` / ``mod`` follow Python's floor semantics (sign of the divisor),
      for both ``int`` and ``float`` operands.
    * Mixed ``int``/``float`` operands are promoted to ``float``.
    * ``div``, ``floordiv`` and ``mod`` raise ``ZeroDivisionError`` on a zero divisor.
    * ``pow`` is ``left ** right`` where ``right`` is an ``int`` literal ``0..16``
      and the type is the type of ``left``: exact for ``int``; for ``float`` it is
      Python's float ``**`` (which rounds differently from repeated
      multiplication and raises ``OverflowError`` on overflow).
    """

    node: Literal["binop"] = "binop"
    op: BinOpName
    left: Expr
    right: Expr


class Compare(_Node):
    """A (possibly chained) comparison; ``type`` is ``bool``.

    ``len(operands) == len(ops) + 1``.  ``a < b <= c`` means ``a < b and b <= c``
    with short-circuit evaluation.  ``in`` / ``notin`` test substring
    (``str in str``) or element membership (``T in list[T]``).
    """

    node: Literal["compare"] = "compare"
    ops: list[CompareOpName]
    operands: list[Expr]


class BoolOp(_Node):
    """Short-circuit ``and`` / ``or`` over two or more ``bool`` operands."""

    node: Literal["boolop"] = "boolop"
    op: BoolOpName
    values: list[Expr]


class LogicOp(_Node):
    """``implies(a, b)``, ``iff(a, b)``, ``xor(a, b)`` over ``bool`` operands.

    ``implies`` is short-circuit: ``b`` is only evaluated when ``a`` is true, so
    ``implies(d != 0, n // d > 0)`` is well defined.  ``iff`` and ``xor`` evaluate
    both operands.
    """

    node: Literal["logic"] = "logic"
    op: LogicOpName
    left: Expr
    right: Expr


class IfExp(_Node):
    """``body if cond else orelse``; only the selected branch is evaluated."""

    node: Literal["ifexp"] = "ifexp"
    cond: Expr
    body: Expr
    orelse: Expr


class Call(_Node):
    """A call to a pure built-in.

    * ``abs(x)`` — numeric.
    * ``min(a, b, ...)`` / ``max(a, b, ...)`` — two or more numeric arguments;
      ties return the first such argument (Python semantics).
    * ``len(s)`` — ``str`` or ``list[T]``.
    * ``int(x)`` — truncation toward zero of a ``float`` (identity on ``int``).
    * ``float(x)`` — conversion of an ``int`` to ``float``.
    """

    node: Literal["call"] = "call"
    func: BuiltinName
    args: list[Expr]


class Subscript(_Node):
    """``value[index]`` on ``list[T]`` (element) or ``str`` (one-character string).

    Negative indices count from the end, as in Python.  An index outside
    ``[-len, len)`` raises ``IndexError``.
    """

    node: Literal["subscript"] = "subscript"
    value: Expr
    index: Expr


class Quantifier(_Node):
    """``forall("i", lo, hi, body)`` / ``exists("i", lo, hi, body)``; ``type`` is ``bool``.

    The bound variable ``var`` is an ``int`` ranging over ``lo <= var < hi``.
    ``body`` is a ``bool`` expression that may reference ``var``.
    """

    node: Literal["quantifier"] = "quantifier"
    kind: QuantifierKind
    var: str
    lo: Expr
    hi: Expr
    body: Expr


Expr = Annotated[
    Const
    | Name
    | UnaryOp
    | BinOp
    | Compare
    | BoolOp
    | LogicOp
    | IfExp
    | Call
    | Subscript
    | Quantifier,
    Field(discriminator="node"),
]
"""Any typed expression node."""

for _model in (UnaryOp, BinOp, Compare, BoolOp, LogicOp, IfExp, Call, Subscript, Quantifier):
    _model.model_rebuild()


def direct_children(expr: Expr) -> list[Expr]:
    """Return the immediate sub-expressions of ``expr`` in evaluation order."""
    match expr:
        case UnaryOp():
            return [expr.operand]
        case BinOp() | LogicOp():
            return [expr.left, expr.right]
        case Compare():
            return list(expr.operands)
        case BoolOp():
            return list(expr.values)
        case IfExp():
            return [expr.cond, expr.body, expr.orelse]
        case Call():
            return list(expr.args)
        case Subscript():
            return [expr.value, expr.index]
        case Quantifier():
            return [expr.lo, expr.hi, expr.body]
        case _:
            return []


def iter_subexpressions(expr: Expr) -> list[Expr]:
    """Return ``expr`` and all of its descendants in pre-order."""
    out: list[Expr] = []
    stack: list[Expr] = [expr]
    while stack:
        node = stack.pop()
        out.append(node)
        stack.extend(reversed(direct_children(node)))
    return out


def expr_depth(expr: Expr) -> int:
    """Number of nodes on the longest root-to-leaf path of ``expr`` (iterative)."""
    deepest = 0
    stack: list[tuple[Expr, int]] = [(expr, 1)]
    while stack:
        node, depth = stack.pop()
        deepest = max(deepest, depth)
        stack.extend((child, depth + 1) for child in direct_children(node))
    return deepest


def free_names(expr: Expr) -> set[str]:
    """Return the names referenced by ``expr`` that are not bound by a quantifier inside it."""
    if isinstance(expr, Name):
        return {expr.id}
    if isinstance(expr, Quantifier):
        return free_names(expr.lo) | free_names(expr.hi) | (free_names(expr.body) - {expr.var})
    names: set[str] = set()
    for child in direct_children(expr):
        names |= free_names(child)
    return names


def uses_real(expr: Expr) -> bool:
    """True if any node of ``expr`` has a ``float``-involving type."""
    return any(node.type.uses_real for node in iter_subexpressions(expr))


def uses_str(expr: Expr) -> bool:
    """True if any node of ``expr`` has a ``str``-involving type."""
    return any(node.type.uses_str for node in iter_subexpressions(expr))


# ---------------------------------------------------------------------------
# Specs
# ---------------------------------------------------------------------------


class SourceSpan(BaseModel):
    """A location in a source file (1-based line, 0-based column)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str | None = None
    line: int | None = None
    column: int | None = None
    end_line: int | None = None


class Param(BaseModel):
    """A typed function parameter."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    type: TypeInfo


class ClauseKind(StrEnum):
    """Where a clause came from."""

    REQUIRES = "requires"
    ENSURES = "ensures"
    INVARIANT = "invariant"  # treated as a postcondition; see docs/adr/0003


class ClauseLanguage(StrEnum):
    """The language the clause text is written in."""

    PYTHON = "python"
    SMTLIB = "smtlib"


class Clause(BaseModel):
    """One precondition or postcondition.

    For ``PYTHON`` clauses ``expr`` holds the typed IR (always ``bool``-typed) and
    ``source`` the original text.  For ``SMTLIB`` clauses ``expr`` is ``None`` and
    ``source`` holds an SMT-LIB2 term over the parameter names (and ``result``).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: ClauseKind
    source: str
    language: ClauseLanguage = ClauseLanguage.PYTHON
    expr: Expr | None = None
    label: str | None = None
    location: SourceSpan | None = None


class SpecMeta(BaseModel):
    """Optional metadata from ``@spec_meta``.

    Attributes:
        nondeterministic: Several outputs are intentionally allowed; silences
            ``UNDERSPECIFIED_OUTPUT``.
        domain_bounds: Inclusive ``(lo, hi)`` bounds per ``int`` parameter.  They
            restrict the input universe of *every* query and of sampling.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    nondeterministic: bool = False
    domain_bounds: dict[str, tuple[int, int]] = Field(default_factory=dict)


class SpecIR(BaseModel):
    """A function contract: signature, preconditions ``P`` and postconditions ``Q``.

    ``P(x)`` is the conjunction of ``preconditions`` (``True`` when empty) and
    ``Q(x, result)`` the conjunction of ``postconditions`` (``True`` when empty).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    params: list[Param]
    return_type: TypeInfo
    preconditions: list[Clause] = Field(default_factory=list)
    postconditions: list[Clause] = Field(default_factory=list)
    meta: SpecMeta = Field(default_factory=SpecMeta)
    location: SourceSpan | None = None

    @property
    def param_types(self) -> dict[str, TypeInfo]:
        """Mapping from parameter name to type, in declaration order."""
        return {p.name: p.type for p in self.params}

    @property
    def uses_real_abstraction(self) -> bool:
        """True if any parameter, the result or a clause involves ``float``.

        Reports must state that floating-point rounding is abstracted as exact
        real arithmetic whenever this is true.
        """
        if self.return_type.uses_real or any(p.type.uses_real for p in self.params):
            return True
        clauses = [*self.preconditions, *self.postconditions]
        return any(c.expr is not None and uses_real(c.expr) for c in clauses)

    @property
    def uses_string_abstraction(self) -> bool:
        """True if any parameter, the result or a clause involves ``str``.

        Z3 strings hold only characters up to U+2FFFF while Python's go up to
        U+10FFFF (ADR 0008), so reports must say so whenever this is true.
        """
        if self.return_type.uses_str or any(p.type.uses_str for p in self.params):
            return True
        clauses = [*self.preconditions, *self.postconditions]
        return any(c.expr is not None and uses_str(c.expr) for c in clauses)


class Implementation(BaseModel):
    """The source of a Python implementation of a spec'd function.

    Attributes:
        function_name: Name of the ``def``.
        function_source: Source text of the ``def`` (decorators included), exactly as
            it appears in ``module_source`` (never dedented: that would change string
            literals with whitespace-only lines).
        module_source: Full text of the enclosing module (needed to execute it).
        module_path: File the module came from, if any (its directory is put on
            ``sys.path`` during sandboxed execution).
        lineno: 1-based line of the ``def`` in ``module_source``.
        constants: Module-level ``NAME = <literal>`` constants visible to the body.
        contract_libraries: The contract libraries (``icontract``, ``deal``) whose
            decorators on the ``def`` were read into its spec (ADR 0026).  The
            symbolic translator treats those decorators as it treats Custodes' own:
            on a valid input, they return what the body returns or raise when the
            body breaks the contract, which the engines count as breaking it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    function_name: str
    function_source: str
    module_source: str
    module_path: str | None = None
    lineno: int = 1
    constants: dict[str, ConstValue] = Field(default_factory=dict)
    contract_libraries: tuple[ContractLibrary, ...] = ()

    def function_ast(self) -> ast.FunctionDef:
        """The module-level ``def function_name`` at line ``lineno`` of ``module_source``.

        The node comes from parsing the whole module, so it is exactly the code
        that runs (string literals included) and carries module line numbers.  A
        fresh tree is parsed on every call: callers may modify the node.

        Raises:
            SyntaxError, RecursionError, MemoryError: if ``module_source`` cannot be parsed.
            ValueError: if ``module_source`` cannot be parsed (null bytes), or has
                no module-level ``def function_name`` at line ``lineno``.
        """
        tree = ast.parse(self.module_source)
        for node in tree.body:
            if (
                isinstance(node, ast.FunctionDef)
                and node.name == self.function_name
                and node.lineno == self.lineno
            ):
                return node
        raise ValueError(
            f"the module has no module-level `def {self.function_name}` at line {self.lineno}"
        )


class FunctionUnit(BaseModel):
    """A spec plus its implementation (``None`` for spec-only inputs such as SMT-LIB2)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    spec: SpecIR
    implementation: Implementation | None = None
