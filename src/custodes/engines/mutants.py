"""Deterministic single-point AST mutants of a function body (Engine 2, step 1).

:func:`generate_mutants` produces the mutants that Engine 2
(:mod:`custodes.engines.mutation`) classifies; :func:`mutant_module_source`
puts a mutant back into its module so that the sandbox can run it, and
:func:`mutant_rebinding_source` defines the mutant only after the original
module has loaded (for modules whose top-level code calls the function).  All
work on Python :mod:`ast` trees only; nothing here executes code.

**Families** (SPECS.md §6 Engine 2 step 1, ARCHITECTURE.md §4.6).  Each mutant
changes exactly one place of the function *body*.  Never changed: the
function's own decorators, parameter defaults and annotations, its docstring,
the annotations of annotated assignments and of nested functions, the
decorators of nested functions, and ``match`` patterns.  (Default values of
nested functions and lambdas are evaluated in the body, so they are mutated.)

* ``ARITHMETIC`` -- the operator of a binary operation or an augmented
  assignment: ``+`` → ``-``, ``+`` → ``*``, ``-`` → ``+``, ``*`` → ``//``,
  ``//`` → ``*``.
* ``RELATIONAL`` -- each operator of a (possibly chained) comparison on its own:
  ``<`` → ``<=``, ``<`` → ``>``, ``<=`` → ``<``, ``>`` → ``>=``, ``>`` → ``<``,
  ``>=`` → ``>``, ``==`` → ``!=``, ``!=`` → ``==``.
* ``CONSTANT`` -- an ``int`` literal ``c`` (never a ``bool``) → ``c + 1``,
  ``c - 1``, ``0``.  A negative result is written as unary minus applied to a
  literal (``-(1)``), so that the unparsed source means the same as the tree
  (a negative ``Constant`` unparses as ``-1 ** 2``, which Python reads as
  ``-(1 ** 2)``).
* ``BRANCH`` -- the test of every ``if``/``elif`` statement and of every
  conditional expression → ``True``, then → ``False``.
* ``BOOLEAN`` -- ``and`` ↔ ``or`` (one ``and``/``or`` expression at a time),
  and ``not x`` → ``x``.
* ``RETURN`` -- each ``return e`` of the function itself (not of nested
  functions or lambdas), by declared return type: ``int`` → ``return 0`` and
  ``return e + 1``; ``float`` → ``return 0.0`` and ``return e + 1``; ``bool`` →
  ``return not e``; ``str`` and ``list`` → none.

**Order.**  Candidates are enumerated in source order of their *site*: the
operator (its position is taken as the end of its left operand), the literal,
the ``if``/``elif`` keyword (for a conditional expression: the end of its first
branch), the ``not``, or the ``return`` keyword.  Ties are broken by family
(:data:`FAMILY_ORDER`), then by pre-order position in the tree, then by the
operator's index in a comparison chain, then by the variant order listed
above.  A candidate whose ``ast.unparse`` equals the original function's, or
an earlier candidate's, is dropped (no-ops such as ``0`` → ``0`` and
duplicates such as ``1 - 1`` and ``0``).

**Selection.**  When more than ``max_mutants`` candidates remain, mutants are
taken round-robin over the families in :data:`SELECTION_ORDER` (each family in
source order) until ``max_mutants`` are chosen; the selection is then put back
in source order.  :attr:`MutantSet.total_candidates` is the number of
candidates before the selection.  Mutant ids are ``M001``, ``M002``, ... in the
final order.

Every mutant carries its own deep-copied tree (positions of the original kept,
new nodes placed at the node they replace), its source (``ast.unparse``) and a
unified diff (one line of context) against the unparsed original.
"""

from __future__ import annotations

import ast
import copy
import difflib
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, TypeVar

from custodes.ir.schema import TypeInfo, TypeKind
from custodes.reporting.models import MutationOperator

__all__ = [
    "ARITHMETIC_SWAPS",
    "FAMILY_ORDER",
    "RELATIONAL_SWAPS",
    "SELECTION_ORDER",
    "GeneratedMutant",
    "MutantSet",
    "generate_mutants",
    "mutant_module_source",
    "mutant_rebinding_source",
]

ARITHMETIC_SWAPS: Final[dict[type[ast.operator], tuple[type[ast.operator], ...]]] = {
    ast.Add: (ast.Sub, ast.Mult),
    ast.Sub: (ast.Add,),
    ast.Mult: (ast.FloorDiv,),
    ast.FloorDiv: (ast.Mult,),
}
"""Replacement operators of the ``ARITHMETIC`` family, in variant order."""

RELATIONAL_SWAPS: Final[dict[type[ast.cmpop], tuple[type[ast.cmpop], ...]]] = {
    ast.Lt: (ast.LtE, ast.Gt),
    ast.LtE: (ast.Lt,),
    ast.Gt: (ast.GtE, ast.Lt),
    ast.GtE: (ast.Gt,),
    ast.Eq: (ast.NotEq,),
    ast.NotEq: (ast.Eq,),
}
"""Replacement operators of the ``RELATIONAL`` family, in variant order."""

FAMILY_ORDER: Final[tuple[MutationOperator, ...]] = (
    MutationOperator.ARITHMETIC,
    MutationOperator.RELATIONAL,
    MutationOperator.CONSTANT,
    MutationOperator.BRANCH,
    MutationOperator.BOOLEAN,
    MutationOperator.RETURN,
)
"""Family order used to break ties between candidates at the same source position."""

SELECTION_ORDER: Final[tuple[MutationOperator, ...]] = (
    MutationOperator.RELATIONAL,
    MutationOperator.ARITHMETIC,
    MutationOperator.CONSTANT,
    MutationOperator.BRANCH,
    MutationOperator.BOOLEAN,
    MutationOperator.RETURN,
)
"""Round-robin order of the families when ``max_mutants`` forces a selection."""

_SNIPPET_LIMIT = 80
"""Longest code snippet shown in a mutant description (longer ones are cut with ``...``)."""


@dataclass(frozen=True)
class GeneratedMutant:
    """One single-point mutant of a function.

    Attributes:
        mutant_id: ``M001``, ``M002``, ... in source order.
        operator: The mutation family.
        description: ``"line 3: `amount <= balance` -> `amount < balance`"``.
        line: Line of the mutated site in the coordinates of the input tree
            (``None`` if the tree has no positions).
        tree: The mutated function (a deep copy; the input tree is unchanged).
        source: ``ast.unparse(tree)``.
        diff: Unified diff (one line of context) from the unparsed original to
            :attr:`source`.
        original: The code around the site before the mutation (as quoted in
            :attr:`description`).
        mutated: The same code after the mutation.
    """

    mutant_id: str
    operator: MutationOperator
    description: str
    line: int | None
    tree: ast.FunctionDef
    source: str
    diff: str
    original: str = ""
    mutated: str = ""


@dataclass(frozen=True)
class MutantSet:
    """The mutants of one function.

    Attributes:
        mutants: The selected mutants in source order.
        total_candidates: Distinct candidates before the ``max_mutants`` selection.
        original_source: ``ast.unparse`` of the original function.
    """

    mutants: list[GeneratedMutant]
    total_candidates: int
    original_source: str


# ---------------------------------------------------------------------------
# Public functions
# ---------------------------------------------------------------------------


def generate_mutants(
    fn: ast.FunctionDef, return_type: TypeInfo, *, max_mutants: int = 50
) -> MutantSet:
    """Generate the deterministic single-point mutants of ``fn``'s body.

    See the module docstring for the families, the order and the selection.

    Args:
        fn: The function definition.  It is not modified; line numbers in the
            descriptions are those of ``fn`` (shift it first to get module lines).
        return_type: The declared return type (selects the ``RETURN`` variants).
        max_mutants: Most mutants returned (``0`` returns none, but still counts
            the candidates).

    Returns:
        The selected mutants in source order, the number of distinct candidates
        and the unparsed original function.

    Raises:
        ValueError: if ``max_mutants`` is negative.
        RecursionError: for a tree too deep for :func:`ast.unparse`.

    Example:
        >>> import ast
        >>> from custodes.ir.schema import INT
        >>> fn = ast.parse("def f(x: int) -> int:\\n    return x + 1\\n").body[0]
        >>> [m.description for m in generate_mutants(fn, INT).mutants]  # doctest: +NORMALIZE_WHITESPACE
        ['line 2: `return x + 1` -> `return 0`', 'line 2: `return x + 1` -> `return x + 1 + 1`',
         'line 2: `x + 1` -> `x - 1`', 'line 2: `x + 1` -> `x * 1`', 'line 2: `x + 1` -> `x + 2`',
         'line 2: `x + 1` -> `x + 0`']
    """
    if max_mutants < 0:
        raise ValueError(f"max_mutants must be >= 0, got {max_mutants}")
    work = copy.deepcopy(fn)
    original = ast.unparse(work)
    candidates = sorted(_candidates(_sites(work), return_type), key=lambda c: c.key)
    seen = {original}
    kept: list[_Kept] = []
    for candidate in candidates:
        before = candidate.context()
        undo = candidate.edit.apply()
        try:
            source = ast.unparse(work)
            after = candidate.context()
        finally:
            undo()
        if source in seen:
            continue
        seen.add(source)
        kept.append(_Kept(candidate, before, after, source))
    selected = _select(kept, max_mutants)
    mutants = [
        _materialise(work, item, f"M{number:03d}", original)
        for number, item in enumerate(selected, start=1)
    ]
    return MutantSet(mutants=mutants, total_candidates=len(kept), original_source=original)


def mutant_module_source(module_source: str, function_name: str, mutant: GeneratedMutant) -> str:
    """The module text with the body of ``function_name`` replaced by the mutant's body.

    The module is parsed, the last module-level ``def function_name`` (the one
    bound when the module finishes loading) gets the mutant's body, and the
    module is unparsed with :func:`ast.unparse`.  The ``def`` line itself
    (decorators, parameters, defaults, annotations) is the module's own;
    mutants never change it, so this equals replacing the whole definition with
    the mutant tree.  Everything else in the module is kept (comments and
    formatting are not: the text is regenerated from the tree).

    Raises:
        SyntaxError: if ``module_source`` does not parse.
        ValueError: if the module has no module-level ``def function_name``.
        RecursionError: for a module too deep for :func:`ast.unparse`.
    """
    module = ast.parse(module_source)
    target = _last_definition(module, function_name)
    target.body = copy.deepcopy(mutant.tree.body)
    return ast.unparse(module)


def mutant_rebinding_source(module_source: str, function_name: str, mutant: GeneratedMutant) -> str:
    """The module text unchanged, followed by a second ``def function_name`` with the mutant's body.

    The module's own top-level code runs with the original function (a
    module-level self-check such as ``assert f(3) == 3`` passes, constants
    computed with ``f`` keep their values), and then the name is rebound to the
    mutant: what the sandbox calls is the mutant in the original module's
    globals.  The appended ``def`` copies the header of the last module-level
    ``def function_name`` (decorators, parameters, defaults, annotations), so
    its decorators run a second time.  Engine 2 uses this form only for a
    mutant whose module fails to load with :func:`mutant_module_source`.

    Raises:
        SyntaxError: if ``module_source`` does not parse.
        ValueError: if the module has no module-level ``def function_name``.
        RecursionError: for a module too deep for :func:`ast.unparse`.
    """
    module = ast.parse(module_source)
    rebound = copy.deepcopy(_last_definition(module, function_name))
    rebound.body = copy.deepcopy(mutant.tree.body)
    module.body.append(rebound)
    return ast.unparse(module)


def _last_definition(module: ast.Module, function_name: str) -> ast.FunctionDef:
    """The last module-level ``def function_name`` (the one bound when the module has loaded)."""
    targets = [
        stmt
        for stmt in module.body
        if isinstance(stmt, ast.FunctionDef) and stmt.name == function_name
    ]
    if not targets:
        raise ValueError(f"the module has no module-level function `{function_name}`")
    return targets[-1]


# ---------------------------------------------------------------------------
# Edits: one assignment to an attribute or a list item of the working tree
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Edit:
    """``holder.key = value`` (``holder`` a node) or ``holder[key] = value`` (a list)."""

    holder: object
    key: str | int
    value: ast.AST

    def _get(self) -> object:
        if isinstance(self.holder, list):
            return self.holder[int(self.key)]
        return getattr(self.holder, str(self.key))

    def _set(self, value: object) -> None:
        if isinstance(self.holder, list):
            self.holder[int(self.key)] = value
        else:
            setattr(self.holder, str(self.key), value)

    def apply(self) -> Callable[[], None]:
        """Make the assignment; return the function that undoes it."""
        old = self._get()
        self._set(self.value)
        return lambda: self._set(old)


@dataclass(frozen=True)
class _Slot:
    """Where a node sits in its parent: ``parent.field`` or ``parent.field[index]``."""

    parent: ast.AST
    field: str
    index: int | None

    def edit(self, value: ast.AST) -> _Edit:
        """The edit that puts ``value`` where the node is."""
        if self.index is None:
            return _Edit(self.parent, self.field, value)
        return _Edit(getattr(self.parent, self.field), self.index, value)

    def current(self) -> ast.AST:
        """The node currently in this slot."""
        node = getattr(self.parent, self.field)
        if self.index is not None:
            node = node[self.index]
        assert isinstance(node, ast.AST)
        return node


@dataclass(frozen=True)
class _Site:
    """A body node, where it sits, its pre-order index, and whether it is in a nested scope."""

    node: ast.AST
    slot: _Slot
    order: int
    nested: bool


@dataclass(frozen=True)
class _Candidate:
    """A possible mutant before it is checked for duplicates and materialised."""

    family: MutationOperator
    key: tuple[int, int, int, int, int, int]
    line: int | None
    edit: _Edit
    context: Callable[[], str]


@dataclass(frozen=True)
class _Kept:
    """A distinct candidate with its texts (computed while its edit was applied)."""

    candidate: _Candidate
    original: str
    mutated: str
    source: str


# ---------------------------------------------------------------------------
# Walking the body
# ---------------------------------------------------------------------------

_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_OPERATOR_NODES = (ast.expr_context, ast.operator, ast.cmpop, ast.boolop, ast.unaryop)
_SIMPLE_STATEMENTS = (
    ast.Return,
    ast.Assign,
    ast.AugAssign,
    ast.AnnAssign,
    ast.Expr,
    ast.Assert,
    ast.Raise,
)


def _has_docstring(fn: ast.FunctionDef) -> bool:
    first = fn.body[0] if fn.body else None
    return (
        isinstance(first, ast.Expr)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, str)
    )


def _skipped_field(node: ast.AST, field: str) -> bool:
    """Fields that hold no code a mutant may change (annotations, nested decorators)."""
    if field == "annotation" and isinstance(node, (ast.AnnAssign, ast.arg)):
        return True
    if field == "returns" and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return True
    return field in ("decorator_list", "type_params") and isinstance(node, _DEFINITIONS)


def _children(node: ast.AST, inner: bool) -> list[tuple[ast.AST, _Slot, bool]]:
    """The mutable child nodes of ``node`` in field order."""
    children: list[tuple[ast.AST, _Slot, bool]] = []
    for field, value in ast.iter_fields(node):
        if _skipped_field(node, field):
            continue
        items: list[tuple[object, int | None]] = (
            list(zip(value, range(len(value)), strict=True))
            if isinstance(value, list)
            else [(value, None)]
        )
        for item, index in items:
            if isinstance(item, ast.AST) and not isinstance(item, (*_OPERATOR_NODES, ast.pattern)):
                children.append((item, _Slot(node, field, index), inner))
    return children


def _sites(fn: ast.FunctionDef) -> list[_Site]:
    """Every mutable node of ``fn``'s body (docstring excluded) in pre-order (iterative)."""
    start = 1 if _has_docstring(fn) else 0
    stack: list[tuple[ast.AST, _Slot, bool]] = [
        (fn.body[index], _Slot(fn, "body", index), False)
        for index in reversed(range(start, len(fn.body)))
    ]
    sites: list[_Site] = []
    while stack:
        node, slot, nested = stack.pop()
        sites.append(_Site(node, slot, len(sites), nested))
        children = _children(node, nested or isinstance(node, _SCOPES))
        stack.extend(reversed(children))
    return sites


# ---------------------------------------------------------------------------
# Candidates per family
# ---------------------------------------------------------------------------

_Position = tuple[int, int] | None
_NodeT = TypeVar("_NodeT", bound=ast.AST)


def _start(node: ast.AST) -> _Position:
    line = getattr(node, "lineno", None)
    column = getattr(node, "col_offset", None)
    return (line, column) if isinstance(line, int) and isinstance(column, int) else None


def _end(node: ast.AST) -> _Position:
    line = getattr(node, "end_lineno", None)
    column = getattr(node, "end_col_offset", None)
    if isinstance(line, int) and isinstance(column, int):
        return line, column
    return _start(node)


def _snippet(text: str) -> str:
    """One line of code for a description, cut at :data:`_SNIPPET_LIMIT` characters."""
    flat = " ".join(text.split())
    if len(flat) <= _SNIPPET_LIMIT:
        return flat
    return flat[: _SNIPPET_LIMIT - 3] + "..."


def _unparsed(node: ast.AST) -> Callable[[], str]:
    return lambda: _snippet(ast.unparse(node))


class _Builder:
    """Collects the candidates of one site."""

    def __init__(self, site: _Site, family: MutationOperator, position: _Position) -> None:
        self._site = site
        self._family = family
        self._position = position
        self.candidates: list[_Candidate] = []

    def add(self, edit: _Edit, context: Callable[[], str], *, variant: int, sub: int = 0) -> None:
        line, column = self._position if self._position is not None else (0, 0)
        key = (line, column, FAMILY_ORDER.index(self._family), self._site.order, sub, variant)
        self.candidates.append(
            _Candidate(
                family=self._family,
                key=key,
                line=self._position[0] if self._position is not None else None,
                edit=edit,
                context=context,
            )
        )


def _located(new: _NodeT, like: ast.AST) -> _NodeT:
    """``new`` (and its children without a position) placed at the position of ``like``."""
    for node in ast.walk(new):
        if not hasattr(node, "lineno") or getattr(node, "lineno", None) is None:
            ast.copy_location(node, like)
    return new


def _int_node(value: int, like: ast.AST) -> ast.expr:
    """An ``int`` literal; negative values as unary minus, so that unparsing keeps the meaning."""
    node: ast.expr = ast.Constant(value=abs(value))
    if value < 0:
        node = ast.UnaryOp(op=ast.USub(), operand=node)
    _located(node, like)
    return node


def _arithmetic(site: _Site, node: ast.BinOp | ast.AugAssign) -> list[_Candidate]:
    left = node.left if isinstance(node, ast.BinOp) else node.target
    builder = _Builder(site, MutationOperator.ARITHMETIC, _end(left))
    for variant, replacement in enumerate(ARITHMETIC_SWAPS.get(type(node.op), ())):
        builder.add(_Edit(node, "op", replacement()), _unparsed(node), variant=variant)
    return builder.candidates


def _relational(site: _Site, node: ast.Compare) -> list[_Candidate]:
    operands = [node.left, *node.comparators]
    candidates: list[_Candidate] = []
    for index, op in enumerate(node.ops):
        builder = _Builder(site, MutationOperator.RELATIONAL, _end(operands[index]))
        for variant, replacement in enumerate(RELATIONAL_SWAPS.get(type(op), ())):
            builder.add(
                _Edit(node.ops, index, replacement()),
                _unparsed(node),
                variant=variant,
                sub=index,
            )
        candidates.extend(builder.candidates)
    return candidates


def _constant(site: _Site, node: ast.Constant) -> list[_Candidate]:
    value = node.value
    if type(value) is not int:  # bool, float, str, ... are left alone
        return []
    parent = site.slot.parent
    context = (
        _unparsed(parent)
        if isinstance(parent, (ast.expr, *_SIMPLE_STATEMENTS))
        else (lambda: _snippet(ast.unparse(site.slot.current())))
    )
    builder = _Builder(site, MutationOperator.CONSTANT, _start(node))
    for variant, replacement in enumerate((value + 1, value - 1, 0)):
        if replacement != value:
            builder.add(site.slot.edit(_int_node(replacement, node)), context, variant=variant)
    return builder.candidates


def _is_elif(site: _Site, node: ast.If) -> bool:
    """``node`` is written as ``elif`` (the only statement of its parent's ``else``, same column)."""
    parent = site.slot.parent
    return (
        isinstance(parent, ast.If)
        and site.slot.field == "orelse"
        and len(parent.orelse) == 1
        and _start(node) is not None
        and _start(parent) is not None
        and node.col_offset == parent.col_offset
        and node.lineno != parent.lineno
    )


def _branch(site: _Site, node: ast.If | ast.IfExp) -> list[_Candidate]:
    if isinstance(node, ast.If):
        keyword = "elif" if _is_elif(site, node) else "if"
        position = _start(node)

        def context() -> str:
            return _snippet(f"{keyword} {ast.unparse(node.test)}")

    else:
        position = _end(node.body)
        context = _unparsed(node)
    builder = _Builder(site, MutationOperator.BRANCH, position)
    for variant, value in enumerate((True, False)):
        test = _located(ast.Constant(value=value), node.test)
        builder.add(_Edit(node, "test", test), context, variant=variant)
    return builder.candidates


def _boolean(site: _Site, node: ast.BoolOp | ast.UnaryOp) -> list[_Candidate]:
    if isinstance(node, ast.BoolOp):
        builder = _Builder(site, MutationOperator.BOOLEAN, _end(node.values[0]))
        swapped = ast.Or() if isinstance(node.op, ast.And) else ast.And()
        builder.add(_Edit(node, "op", swapped), _unparsed(node), variant=0)
        return builder.candidates
    if not isinstance(node.op, ast.Not):
        return []
    builder = _Builder(site, MutationOperator.BOOLEAN, _start(node))
    builder.add(
        site.slot.edit(node.operand),
        lambda: _snippet(ast.unparse(site.slot.current())),
        variant=0,
    )
    return builder.candidates


def _return(site: _Site, node: ast.Return, return_type: TypeInfo) -> list[_Candidate]:
    value = node.value
    if site.nested or value is None:
        return []
    replacements: list[ast.expr] = []
    if return_type.kind in (TypeKind.INT, TypeKind.REAL):
        zero: int | float = 0 if return_type.kind is TypeKind.INT else 0.0
        already_zero = (
            isinstance(value, ast.Constant)
            and type(value.value) is type(zero)
            and value.value == zero
        )
        if not already_zero:
            replacements.append(_located(ast.Constant(value=zero), value))
        plus_one = ast.BinOp(left=value, op=ast.Add(), right=ast.Constant(value=1))
        replacements.append(_located(plus_one, value))
    elif return_type.kind is TypeKind.BOOL:
        replacements.append(_located(ast.UnaryOp(op=ast.Not(), operand=value), value))
    builder = _Builder(site, MutationOperator.RETURN, _start(node))
    for variant, replacement in enumerate(replacements):
        builder.add(_Edit(node, "value", replacement), _unparsed(node), variant=variant)
    return builder.candidates


def _candidates(sites: list[_Site], return_type: TypeInfo) -> list[_Candidate]:
    """All candidates of all sites (unsorted)."""
    found: list[_Candidate] = []
    for site in sites:
        node = site.node
        if isinstance(node, (ast.BinOp, ast.AugAssign)):
            found.extend(_arithmetic(site, node))
        elif isinstance(node, ast.Compare):
            found.extend(_relational(site, node))
        elif isinstance(node, ast.Constant):
            found.extend(_constant(site, node))
        elif isinstance(node, (ast.If, ast.IfExp)):
            found.extend(_branch(site, node))
        elif isinstance(node, (ast.BoolOp, ast.UnaryOp)):
            found.extend(_boolean(site, node))
        elif isinstance(node, ast.Return):
            found.extend(_return(site, node, return_type))
    return found


# ---------------------------------------------------------------------------
# Selection and materialisation
# ---------------------------------------------------------------------------


def _select(kept: list[_Kept], max_mutants: int) -> list[_Kept]:
    """At most ``max_mutants`` candidates: round-robin over :data:`SELECTION_ORDER`, source order."""
    if len(kept) <= max_mutants:
        return list(kept)
    queues = {
        family: deque(i for i, item in enumerate(kept) if item.candidate.family is family)
        for family in SELECTION_ORDER
    }
    chosen: list[int] = []
    while len(chosen) < max_mutants:
        for family in SELECTION_ORDER:
            if len(chosen) < max_mutants and queues[family]:
                chosen.append(queues[family].popleft())
    return [kept[index] for index in sorted(chosen)]


def _diff(original: str, mutated: str) -> str:
    lines = difflib.unified_diff(
        original.splitlines(),
        mutated.splitlines(),
        fromfile="original",
        tofile="mutant",
        n=1,
        lineterm="",
    )
    return "\n".join(lines)


def _materialise(
    work: ast.FunctionDef, item: _Kept, mutant_id: str, original: str
) -> GeneratedMutant:
    """Apply ``item``'s edit to ``work``, copy the tree, undo; describe the mutant."""
    candidate = item.candidate
    undo = candidate.edit.apply()
    try:
        tree = copy.deepcopy(work)
    finally:
        undo()
    ast.fix_missing_locations(tree)
    where = f"line {candidate.line}: " if candidate.line is not None else ""
    return GeneratedMutant(
        mutant_id=mutant_id,
        operator=candidate.family,
        description=f"{where}`{item.original}` -> `{item.mutated}`",
        line=candidate.line,
        tree=tree,
        source=item.source,
        diff=_diff(original, item.source),
        original=item.original,
        mutated=item.mutated,
    )
