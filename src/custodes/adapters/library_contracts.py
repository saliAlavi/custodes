"""The contracts of icontract and deal, read as Custodes clauses (ADR 0026).

A decorator of a contract library holds its condition in a ``lambda``.  This
module turns that lambda into the text of a Custodes clause, statically: the
library is never imported, and nothing is run.  It reads the decorators whose
meaning on a function's arguments and result is a plain condition, with each
library's own calling convention (checked against icontract 2.7 and deal 4.24):

* ``@icontract.require(lambda x: ...)``: a precondition.  icontract passes the
  arguments by name, so the lambda takes any of the function's parameters.
* ``@icontract.ensure(lambda result, x: ...)``: a postcondition; ``result`` is the
  return value.
* ``@deal.pre(lambda x, y: ...)``: a precondition.  deal passes the call's
  arguments as they were given, by position or by name, so the lambda's
  parameters must be the function's, in the same order.  The short form
  ``lambda _: _.x > 0`` reads the arguments by name.
* ``@deal.post(lambda r: ...)``: a postcondition on the return value alone (the
  lambda's one parameter, whatever its name).
* ``@deal.ensure(lambda x, y, result: ...)``: a postcondition; the function's
  parameters in order, then ``result``, or the short form ``_.x``/``_.result``.

``deal.implies(a, b)`` in a lambda is Custodes' ``implies(a, b)``.  The other
arguments of the decorators (``description``, ``error``, ``enabled`` for
icontract; ``message``, ``exception`` for deal) do not change what the condition
says and are ignored.  A contract with ``enabled=False`` is still read: it is the
function's stated contract, whether or not it is checked at run time.

``@deal.has(...)``, ``@deal.pure``, ``@deal.safe`` and ``@deal.example(...)`` add
no condition on values: Custodes accepts them and reads nothing from them
(``safe`` says that the function never raises, which Custodes requires of every
function anyway).

Anything else is not read, and the function is not audited (a
:class:`~custodes.errors.SpecParseError`, which the audit reports as a CRITICAL
``UNSUPPORTED_SPEC`` finding).  This covers:

* a condition that is not a lambda (a named function);
* ``OLD`` and ``@icontract.snapshot``;
* lambdas with defaults or ``*args``;
* a lambda whose parameters do not follow the library's convention;
* a free name in the lambda that names a parameter of the function (at run time
  it is a global, not the argument);
* ``@deal.raises``, ``@deal.reason`` (exceptions a contract allows, which Custodes
  does not model), ``@deal.chain``, ``@deal.inherit``, ``@deal.dispatch``, and
  invariants.

A clause is never dropped silently: a function whose contract Custodes cannot
read completely is not audited at all.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from custodes.errors import SpecParseError
from custodes.ir.module_scope import ContractLibrary, LibraryDecorator, ModuleScope
from custodes.ir.parser import (
    BUILTIN_FUNCTIONS,
    LOGIC_FUNCTIONS,
    QUANTIFIER_FUNCTIONS,
    RESULT_NAME,
    safe_unparse,
)
from custodes.ir.schema import ClauseKind

__all__ = ["ACCEPTED_DECORATORS", "READ_DECORATORS", "LibraryClause", "library_clause"]

READ_DECORATORS: dict[tuple[ContractLibrary, str], ClauseKind] = {
    ("icontract", "require"): ClauseKind.REQUIRES,
    ("icontract", "ensure"): ClauseKind.ENSURES,
    ("deal", "pre"): ClauseKind.REQUIRES,
    ("deal", "post"): ClauseKind.ENSURES,
    ("deal", "ensure"): ClauseKind.ENSURES,
}
"""The library decorators read as clauses, and the kind of clause each one is."""

ACCEPTED_DECORATORS: frozenset[tuple[ContractLibrary, str]] = frozenset(
    {("deal", "has"), ("deal", "pure"), ("deal", "safe"), ("deal", "example")}
)
"""Library decorators that say nothing about values: accepted, nothing is read."""

_CONDITION_KEYWORD: dict[ContractLibrary, str] = {"icontract": "condition", "deal": "validator"}
_OTHER_ARGUMENTS: dict[ContractLibrary, tuple[str, ...]] = {
    # The parameters after the condition, in order (positional use allowed for icontract).
    "icontract": ("description", "a_repr", "enabled", "error"),
    "deal": ("message", "exception"),
}
_SHORT_FORM = "_"
_SNAPSHOT = "OLD"
_SPEC_HELPERS = LOGIC_FUNCTIONS | QUANTIFIER_FUNCTIONS
_NESTED_SCOPES = (
    ast.Lambda,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
    ast.NamedExpr,
)

_NOT_READ: dict[tuple[ContractLibrary, str], str] = {
    ("deal", "raises"): (
        "allows exceptions, which Custodes does not model (to Custodes, a function that "
        "raises on a valid input breaks its contract)"
    ),
    ("deal", "reason"): (
        "is a condition on the exceptions the function raises, which Custodes does not model"
    ),
    ("deal", "chain"): (
        "bundles contracts that Custodes does not read one by one; write them as "
        "separate decorators"
    ),
    ("deal", "inherit"): "takes contracts from elsewhere, which Custodes does not follow",
    ("deal", "dispatch"): "chooses between implementations, which Custodes does not follow",
    ("deal", "inv"): "is a class invariant; Custodes audits module-level functions only",
    ("icontract", "invariant"): (
        "is a class invariant; Custodes audits module-level functions only"
    ),
    ("icontract", "snapshot"): ("captures `OLD` values, which Custodes does not support yet"),
}


@dataclass(frozen=True)
class LibraryClause:
    """A library decorator read as a Custodes clause.

    Attributes:
        kind: ``REQUIRES`` or ``ENSURES``.
        text: The clause, as Custodes clause text (``x > 0``, ``result >= x``).
        line: Line of the decorator.
    """

    kind: ClauseKind
    text: str
    line: int


def library_clause(
    decorator: LibraryDecorator, parameters: Sequence[str], scope: ModuleScope
) -> LibraryClause | None:
    """The clause ``decorator`` adds to a function with ``parameters`` (``None``: adds none).

    Args:
        decorator: A decorator of a contract library on the function.
        parameters: The function's parameter names, in order.
        scope: The scope of the module (to resolve ``deal.implies`` and to tell
            whether the module rebinds a builtin the lambda calls).

    Returns:
        The clause, or ``None`` for a decorator in :data:`ACCEPTED_DECORATORS`.

    Raises:
        SpecParseError: (``line`` set, no path) if Custodes does not read this
            decorator or its lambda.

    Example:
        >>> import ast
        >>> tree = ast.parse("import deal\\n@deal.pre(lambda x: x > 0)\\ndef f(x: int) -> int: ...")
        >>> scope = ModuleScope.from_tree(tree)
        >>> found = scope.library_decorator(tree.body[1].decorator_list[0])
        >>> library_clause(found, ["x"], scope).text
        'x > 0'
    """
    return _Reader(decorator, tuple(parameters), scope).clause()


class _Reader:
    """Reads one library decorator."""

    def __init__(
        self, decorator: LibraryDecorator, parameters: tuple[str, ...], scope: ModuleScope
    ) -> None:
        self.decorator = decorator
        self.parameters = parameters
        self.scope = scope
        self.key = (decorator.library, decorator.name)
        self.shown = f"@{decorator.library}.{decorator.name}"

    def _error(self, message: str) -> SpecParseError:
        return SpecParseError(f"`{self.shown}` {message}", line=self.decorator.line)

    def clause(self) -> LibraryClause | None:
        if self.key in ACCEPTED_DECORATORS:
            return None
        kind = READ_DECORATORS.get(self.key)
        if kind is None:
            reason = _NOT_READ.get(self.key)
            if reason is None:
                read = ", ".join(f"`@{lib}.{name}`" for lib, name in READ_DECORATORS)
                reason = f"is not a contract decorator Custodes reads (it reads {read})"
            raise self._error(f"{reason}, so this function is not audited")
        call = self.decorator.call
        if call is None:
            raise self._error("must be called with a condition: `(lambda ...: ...)`")
        condition = self._condition(call)
        if not isinstance(condition, ast.Lambda):
            raise self._error(
                f"condition `{safe_unparse(condition)}` is not a lambda; Custodes reads the "
                "condition from the source and never runs code, so write it as "
                "`lambda <parameters>: <condition>`"
            )
        names = self._lambda_parameters(condition)
        renames, visible, short_form = self._convention(names)
        self._check_free_names(condition.body, set(names), short_form)
        rewriter = _Rewriter(renames, short_form, visible, self.scope, self._error)
        body = rewriter.visit(condition.body)
        return LibraryClause(kind, ast.unparse(body), self.decorator.line)

    # -- arguments ------------------------------------------------------------

    def _condition(self, call: ast.Call) -> ast.expr:
        library = self.decorator.library
        if any(isinstance(arg, ast.Starred) for arg in call.args) or any(
            keyword.arg is None for keyword in call.keywords
        ):
            raise self._error("arguments with `*` or `**` cannot be read")
        others = _OTHER_ARGUMENTS[library]
        keyword_names = [k.arg for k in call.keywords]
        allowed = {_CONDITION_KEYWORD[library], *others}
        for name in keyword_names:
            if name not in allowed:
                raise self._error(f"does not take the argument `{name}`")
        positional = list(call.args)
        most = 1 + (len(others) if library == "icontract" else 0)
        if len(positional) > most:
            raise self._error(
                "takes one condition" if most == 1 else f"takes at most {most} positional arguments"
            )
        by_keyword = [k.value for k in call.keywords if k.arg == _CONDITION_KEYWORD[library]]
        conditions = positional[:1] + by_keyword
        if len(conditions) != 1:
            raise self._error("takes exactly one condition")
        return conditions[0]

    def _lambda_parameters(self, condition: ast.Lambda) -> list[str]:
        args = condition.args
        if args.posonlyargs or args.vararg or args.kwonlyargs or args.kwarg:
            raise self._error(
                "lambda has `*args`, `**kwargs`, keyword-only or positional-only "
                "parameters, which cannot be read"
            )
        if args.defaults:
            raise self._error("lambda has default values, which cannot be read")
        names = [arg.arg for arg in args.args]
        if _SNAPSHOT in names:
            raise self._error(
                "uses `OLD` (values captured with `@icontract.snapshot`), which Custodes "
                "does not support yet, so this function is not audited"
            )
        return names

    def _convention(self, names: list[str]) -> tuple[dict[str, str], frozenset[str], bool]:
        """``(renames, visible, short_form)`` for the lambda's parameters, per library.

        ``renames`` maps a lambda parameter to the clause name it stands for;
        ``visible`` are the clause names the lambda may use (through ``_.name`` in
        the short form).
        """
        params = list(self.parameters)
        own = ", ".join(params) or "no parameters"
        key = self.key
        if key in {("icontract", "require"), ("icontract", "ensure")}:
            allowed = set(params) | ({RESULT_NAME} if key[1] == "ensure" else set())
            for name in names:
                if name not in allowed:
                    hint = (
                        "`result` is the return value, which only `@icontract.ensure` sees"
                        if name == RESULT_NAME
                        else f"the function's parameters are: {own}"
                    )
                    raise self._error(
                        f"lambda parameter `{name}` is not a parameter of the function "
                        f"(icontract passes arguments by name; {hint})"
                    )
            return {}, frozenset(names), False
        if key == ("deal", "post"):
            if names == [_SHORT_FORM]:
                raise self._error(
                    "lambda takes `_`, which deal fills with the function's arguments, not "
                    "its result; write `lambda result: ...`"
                )
            if len(names) != 1:
                raise self._error(
                    "lambda must take one parameter, the return value (deal passes only "
                    "the result to `post`); use `@deal.ensure` to see the arguments too"
                )
            return {names[0]: RESULT_NAME}, frozenset({RESULT_NAME}), False
        expected = params + ([RESULT_NAME] if key == ("deal", "ensure") else [])
        if names == [_SHORT_FORM]:
            return {}, frozenset(expected), True
        if names != expected:
            shown = ", ".join(expected) or "no parameters"
            raise self._error(
                f"lambda parameters ({', '.join(names) or 'none'}) are not the function's: "
                "deal passes the call's arguments to the condition as they are given, by "
                f"position or by name, so it must take ({shown}), in this order, or `_` "
                "(`lambda _: _.x > 0`)"
            )
        return {}, frozenset(expected), False

    # -- names ----------------------------------------------------------------

    def _check_free_names(self, body: ast.expr, bound: set[str], short_form: bool) -> None:
        """Refuse a free name whose meaning in Python differs from its meaning in a clause."""
        for node in ast.walk(body):
            if isinstance(node, _NESTED_SCOPES):
                raise self._error(
                    "lambda contains a nested lambda, a comprehension or `:=`, which cannot be read"
                )
        for node in ast.walk(body):
            if not isinstance(node, ast.Name) or node.id in bound:
                continue
            name = node.id
            if short_form and name == _SHORT_FORM:
                continue
            if name in self.parameters or name == RESULT_NAME:
                raise self._error(
                    f"lambda uses `{name}` without taking it as a parameter: when the "
                    f"contract runs, `{name}` there is a module global, not the "
                    f"function's {'result' if name == RESULT_NAME else 'argument'}; add it "
                    "to the lambda's parameters"
                )
            if name in _SPEC_HELPERS:
                if self.scope.library_member(node) == ("deal", "implies"):
                    continue
                raise self._error(
                    f"lambda calls `{name}`, which is a Custodes clause helper; in a lambda "
                    "it is whatever the module defines"
                )
            if name in BUILTIN_FUNCTIONS and self.scope.shadowing_line(name) is not None:
                raise self._error(
                    f"lambda calls `{name}`, which the module binds at line "
                    f"{self.scope.shadowing_line(name)}, so it may not be the builtin"
                )


class _Rewriter(ast.NodeTransformer):
    """Rewrites a lambda body into clause text: renames, ``_.name``, ``deal.implies``."""

    def __init__(
        self,
        renames: dict[str, str],
        short_form: bool,
        visible: frozenset[str],
        scope: ModuleScope,
        error: Callable[[str], SpecParseError],
    ) -> None:
        self.renames = renames
        self.short_form = short_form
        self.visible = visible
        self.scope = scope
        self._fail = error

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if self.short_form and node.id == _SHORT_FORM:
            raise self._fail("lambda uses `_` other than as `_.<name>`, which cannot be read")
        new = self.renames.get(node.id)
        if new is None:
            return node
        return ast.copy_location(ast.Name(id=new, ctx=node.ctx), node)

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        if self.short_form and isinstance(node.value, ast.Name) and node.value.id == _SHORT_FORM:
            if node.attr not in self.visible:
                shown = ", ".join(sorted(self.visible)) or "none"
                raise self._fail(
                    f"lambda reads `_.{node.attr}`, which deal does not pass (it passes: {shown})"
                )
            return ast.copy_location(ast.Name(id=node.attr, ctx=ast.Load()), node)
        return self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> ast.AST:
        if self.scope.library_member(node.func) == ("deal", "implies"):
            node = ast.copy_location(
                ast.Call(
                    func=ast.Name(id="implies", ctx=ast.Load()),
                    args=node.args,
                    keywords=node.keywords,
                ),
                node,
            )
        return self.generic_visit(node)
