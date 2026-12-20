"""User-facing contract decorators: ``@requires``, ``@ensures``, ``@invariant``, ``@spec_meta``.

The decorators attach a :class:`ContractMetadata` record to the function in the
attribute ``__custodes__``.  Custodes itself reads contracts *statically*
(:mod:`custodes.adapters.python_adapter`); this module only matters when user
code runs.

Two modes, chosen when a decorator is applied:

* **Metadata only** (default).  The decorator returns the original function
  object unchanged, so contracts cost nothing at call time and clause text is
  not even parsed.
* **Runtime checking**, when the environment variable ``CUSTODES_RUNTIME_CHECK``
  is ``1`` (also ``true``/``yes``/``on``) at decoration time.  The function is
  wrapped exactly once (later decorators add clauses to the same wrapper).  On
  the first call the clauses are parsed with :mod:`custodes.ir.parser` against
  the function's annotations; every call then checks the preconditions, calls
  the function and checks the postconditions and invariants (with ``result``
  bound to the return value) using :mod:`custodes.ir.evaluator`.  A failed
  check raises :class:`ContractViolation`.  A clause that raises during
  evaluation counts as violated (ADR 0002).  A clause whose quantifiers are too
  expensive to evaluate is neither: the call raises
  :class:`~custodes.ir.evaluator.EvaluationLimitError`.

Decorators apply bottom-up, so each one *prepends* its clause: the recorded
order is always the source (top-to-bottom) order, whatever the interleaving of
``@requires``, ``@ensures``, ``@invariant`` and ``@spec_meta``.

This module must stay cheap to import: it does not import Z3, pydantic or the
Custodes IR at module level (they are loaded lazily, only in runtime-checking
mode).

Example:
    >>> from custodes import ensures, requires
    >>> @requires("amount > 0")
    ... @ensures("result >= 0")
    ... def withdraw(balance: int, amount: int) -> int:
    ...     return balance - amount if amount <= balance else balance
    >>> get_contracts(withdraw).requires
    ('amount > 0',)
"""

from __future__ import annotations

import functools
import inspect
import math
import os
import reprlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, TypeVar

from custodes.errors import CustodesError, SpecParseError, UnsupportedExpressionError

if TYPE_CHECKING:
    from custodes.ir.schema import Clause, ConstValue, Param, SpecIR, SpecMeta, TypeInfo

__all__ = [
    "METADATA_ATTRIBUTE",
    "RUNTIME_CHECK_ENV",
    "ContractMetadata",
    "ContractViolation",
    "ensures",
    "get_contracts",
    "invariant",
    "normalize_domain_bounds",
    "requires",
    "runtime_check_enabled",
    "spec_meta",
]

F = TypeVar("F", bound=Callable[..., Any])

RUNTIME_CHECK_ENV = "CUSTODES_RUNTIME_CHECK"
"""Environment variable that enables runtime contract checks (read at decoration time)."""

METADATA_ATTRIBUTE = "__custodes__"
"""Attribute of a decorated function that holds its :class:`ContractMetadata`."""

_CHECKED_WRAPPER_ATTRIBUTE = "__custodes_checked_wrapper__"
"""Set on a runtime-checking wrapper to itself.

``functools.wraps`` copies ``__dict__`` into foreign outer wrappers, so the
identity test ``getattr(fn, attr) is fn`` distinguishes our own wrapper from a
foreign decorator wrapped around it.
"""

_ENABLED_VALUES = frozenset({"1", "true", "yes", "on"})
_CONSTANT_TYPES = (bool, int, float, str)
_KIND_LABELS = {"requires": "precondition", "ensures": "postcondition", "invariant": "invariant"}


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ContractMetadata:
    """The contracts attached to one function, in source order.

    Attributes:
        requires: Precondition texts (may reference the parameters).
        ensures: Postcondition texts (may also reference ``result``).
        invariants: ``@invariant`` texts; postconditions labelled as invariants
            (ADR 0003).
        nondeterministic: From ``@spec_meta``: several outputs are intentionally allowed.
        domain_bounds: From ``@spec_meta``: inclusive ``(lo, hi)`` per ``int`` parameter.
    """

    requires: tuple[str, ...] = ()
    ensures: tuple[str, ...] = ()
    invariants: tuple[str, ...] = ()
    nondeterministic: bool = False
    domain_bounds: Mapping[str, tuple[int, int]] = field(default_factory=dict)

    @property
    def has_clauses(self) -> bool:
        """True if at least one ``requires``/``ensures``/``invariant`` clause is attached."""
        return bool(self.requires or self.ensures or self.invariants)

    @property
    def meta(self) -> SpecMeta:
        """The ``@spec_meta`` part as a :class:`~custodes.ir.schema.SpecMeta`.

        Imports the IR schema (and therefore pydantic) on first use.
        """
        from custodes.ir.schema import SpecMeta

        return SpecMeta(
            nondeterministic=self.nondeterministic, domain_bounds=dict(self.domain_bounds)
        )


def get_contracts(fn: Callable[..., Any]) -> ContractMetadata:
    """Return the contracts attached to ``fn`` (empty metadata if it has none).

    Works for the original function (metadata-only mode), for the runtime-checking
    wrapper, and for foreign wrappers built with :func:`functools.wraps`.
    """
    metadata = getattr(fn, METADATA_ATTRIBUTE, None)
    return metadata if isinstance(metadata, ContractMetadata) else ContractMetadata()


def runtime_check_enabled() -> bool:
    """True if ``CUSTODES_RUNTIME_CHECK`` currently enables runtime contract checks."""
    return os.environ.get(RUNTIME_CHECK_ENV, "").strip().lower() in _ENABLED_VALUES


# ---------------------------------------------------------------------------
# Decorators
# ---------------------------------------------------------------------------


def requires(expr: str) -> Callable[[F], F]:
    """Add a precondition over the function's parameters.

    Args:
        expr: A clause in the Custodes expression language, e.g. ``"amount > 0"``.

    Raises:
        TypeError: if ``expr`` is not a string, or (when applied) the target is
            not a callable that accepts attributes.
        ValueError: if ``expr`` is blank.
    """
    text = _clause_text(expr, "requires")
    return _clause_decorator(lambda m: replace(m, requires=(text, *m.requires)))


def ensures(expr: str) -> Callable[[F], F]:
    """Add a postcondition over the parameters and the reserved name ``result``.

    Raises:
        TypeError, ValueError: as for :func:`requires`.
    """
    text = _clause_text(expr, "ensures")
    return _clause_decorator(lambda m: replace(m, ensures=(text, *m.ensures)))


def invariant(expr: str) -> Callable[[F], F]:
    """Add an invariant: a postcondition labelled ``invariant`` (see ADR 0003).

    Raises:
        TypeError, ValueError: as for :func:`requires`.
    """
    text = _clause_text(expr, "invariant")
    return _clause_decorator(lambda m: replace(m, invariants=(text, *m.invariants)))


def spec_meta(
    *,
    nondeterministic: bool = False,
    domain_bounds: Mapping[str, tuple[int, int]] | None = None,
) -> Callable[[F], F]:
    """Attach optional spec metadata.

    Several ``@spec_meta`` decorators on one function are merged:
    ``nondeterministic`` is true if any of them says so, and the
    ``domain_bounds`` are united.

    Args:
        nondeterministic: Several outputs are intentionally allowed (silences
            the under-specified-output finding).
        domain_bounds: Inclusive ``(lo, hi)`` integer bounds per ``int``
            parameter; they restrict the input universe of every query.

    Raises:
        TypeError: if ``nondeterministic`` is not a ``bool`` or a bound is not a
            pair of ``int``.
        ValueError: if a bound has ``lo > hi`` or the wrong length, or (when
            applied) a parameter is bounded by two ``@spec_meta`` decorators.
    """
    if not isinstance(nondeterministic, bool):
        raise TypeError(f"`nondeterministic` must be a bool, got {type(nondeterministic).__name__}")
    bounds = normalize_domain_bounds(domain_bounds)

    def update(metadata: ContractMetadata) -> ContractMetadata:
        duplicated = sorted(set(bounds) & set(metadata.domain_bounds))
        if duplicated:
            raise ValueError(
                f"domain bounds for `{duplicated[0]}` are given by two @spec_meta decorators"
            )
        return replace(
            metadata,
            nondeterministic=metadata.nondeterministic or nondeterministic,
            domain_bounds={**bounds, **metadata.domain_bounds},
        )

    return _clause_decorator(update)


def _clause_text(expr: object, decorator: str) -> str:
    """Validate a clause argument and return it stripped."""
    if not isinstance(expr, str):
        raise TypeError(f"@{decorator} expects the clause as a string, got {type(expr).__name__}")
    text = expr.strip()
    if not text:
        raise ValueError(f"@{decorator} clause is empty")
    return text


def normalize_domain_bounds(domain_bounds: object) -> dict[str, tuple[int, int]]:
    """Validate ``@spec_meta`` domain bounds and normalise each bound to a ``(lo, hi)`` tuple.

    Shared by the runtime decorator and the static Python adapter, so both accept
    exactly the same values: ``None`` or a mapping from parameter name to a pair
    (tuple or list) of two ``int`` (not ``bool``) with ``lo <= hi``.

    Raises:
        TypeError: on a value of the wrong type.
        ValueError: on a pair of the wrong length or with ``lo > hi``.
    """
    if domain_bounds is None:
        return {}
    if not isinstance(domain_bounds, Mapping):
        raise TypeError("`domain_bounds` must be a dict of name -> (lo, hi)")
    bounds: dict[str, tuple[int, int]] = {}
    for name, bound in domain_bounds.items():
        if not isinstance(name, str):
            raise TypeError(f"`domain_bounds` keys must be parameter names, got {name!r}")
        if not isinstance(bound, (tuple, list)):
            raise TypeError(f"domain bound for `{name}` must be a (lo, hi) pair, got {bound!r}")
        if len(bound) != 2:
            raise ValueError(f"domain bound for `{name}` must have two elements, got {bound!r}")
        lo, hi = bound
        if type(lo) is not int or type(hi) is not int:
            raise TypeError(f"domain bound for `{name}` must be two ints, got {bound!r}")
        if lo > hi:
            raise ValueError(f"domain bound for `{name}` has lo > hi: {bound!r}")
        bounds[name] = (lo, hi)
    return bounds


def _clause_decorator(
    update: Callable[[ContractMetadata], ContractMetadata],
) -> Callable[[F], F]:
    """Build a decorator that applies ``update`` to the target's metadata."""

    def decorate(fn: F) -> F:
        return _attach(fn, update)

    return decorate


def _attach(fn: F, update: Callable[[ContractMetadata], ContractMetadata]) -> F:
    """Record updated metadata on ``fn`` (wrapping it first in runtime-checking mode)."""
    if not callable(fn):
        raise TypeError(f"contract decorators apply to callables, got {type(fn).__name__}")
    target = fn
    if runtime_check_enabled() and not _is_checked_wrapper(fn):
        target = _checked_wrapper(fn)
    metadata = update(get_contracts(target))
    try:
        setattr(target, METADATA_ATTRIBUTE, metadata)
    except (AttributeError, TypeError) as exc:
        raise TypeError(
            f"cannot attach contracts to {fn!r}: it does not accept attributes"
        ) from exc
    return target


def _is_checked_wrapper(fn: Callable[..., Any]) -> bool:
    return getattr(fn, _CHECKED_WRAPPER_ATTRIBUTE, None) is fn


# ---------------------------------------------------------------------------
# Runtime checking
# ---------------------------------------------------------------------------


class ContractViolation(AssertionError):  # noqa: N818  (public name fixed by the architecture)
    """A contract failed during a runtime-checked call.

    Raised only when ``CUSTODES_RUNTIME_CHECK=1`` was set at decoration time.

    Attributes:
        function: Qualified name of the checked function.
        clause: Text of the first failing clause (source order).
        kind: ``"requires"``, ``"ensures"`` or ``"invariant"``.
        values: Argument values (and ``result`` for postconditions) the clause saw.
        failing: Texts of all failing clauses of that check, in source order.
    """

    def __init__(
        self,
        message: str,
        *,
        function: str = "",
        clause: str = "",
        kind: str = "",
        values: Mapping[str, Any] | None = None,
        failing: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.function = function
        self.clause = clause
        self.kind = kind
        self.values: dict[str, Any] = dict(values or {})
        self.failing = failing


@dataclass(frozen=True)
class _CompiledContracts:
    """Parsed contracts of one function, ready for evaluation."""

    signature: inspect.Signature
    spec: SpecIR


class _RuntimeChecker:
    """Checks the contracts of one function around each call.

    Clauses are parsed on the first call (and again only if the metadata object
    changes, e.g. a decorator is applied after a call).
    """

    def __init__(self, fn: Callable[..., Any]) -> None:
        self._function = fn
        self._name = getattr(fn, "__qualname__", getattr(fn, "__name__", repr(fn)))
        code = getattr(inspect.unwrap(fn), "__code__", None)
        self._path: str | None = code.co_filename if code is not None else None
        self._line: int | None = code.co_firstlineno if code is not None else None
        self._compiled: tuple[ContractMetadata, _CompiledContracts] | None = None

    def call(
        self, metadata: ContractMetadata, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> Any:
        """Check preconditions, call the function, check postconditions; return its value."""
        compiled = self._compile(metadata)
        try:
            bound = compiled.signature.bind(*args, **kwargs)
        except TypeError:
            # Wrong call shape: let Python raise its own TypeError from the real call.
            return self._function(*args, **kwargs)
        bound.apply_defaults()
        inputs = {name: _snapshot(value) for name, value in bound.arguments.items()}
        self._check(compiled.spec.preconditions, inputs)
        result = self._function(*args, **kwargs)
        self._check(compiled.spec.postconditions, {**inputs, "result": result})
        return result

    def _check(self, clauses: Sequence[Clause], env: dict[str, Any]) -> None:
        from custodes.ir.evaluator import failing_clauses

        failing = failing_clauses(clauses, env)
        if not failing:
            return
        first = failing[0]
        kind = first.kind.value
        shown = ", ".join(f"{name}={_show(value)}" for name, value in env.items())
        message = f"{_KIND_LABELS[kind]} `{first.source}` of `{self._name}` violated ({shown})"
        if len(failing) > 1:
            message += "; also violated: " + ", ".join(f"`{c.source}`" for c in failing[1:])
        raise ContractViolation(
            message,
            function=self._name,
            clause=first.source,
            kind=kind,
            values=env,
            failing=tuple(c.source for c in failing),
        )

    def _compile(self, metadata: ContractMetadata) -> _CompiledContracts:
        cached = self._compiled
        if cached is not None and cached[0] is metadata:
            return cached[1]
        try:
            compiled = self._build(metadata)
        except CustodesError as exc:
            raise SpecParseError(
                f"invalid contract on `{self._name}`: {exc}", path=self._path, line=self._line
            ) from exc
        self._compiled = (metadata, compiled)
        return compiled

    def _build(self, metadata: ContractMetadata) -> _CompiledContracts:
        from custodes.ir.parser import build_spec
        from custodes.ir.schema import SourceSpan

        signature = inspect.signature(self._function)
        params, return_type = _signature_types(signature, self._name)
        spec = build_spec(
            self._name,
            params,
            return_type,
            requires=metadata.requires,
            ensures=metadata.ensures,
            invariants=metadata.invariants,
            meta=metadata.meta,
            constants=self._constants(metadata),
            location=SourceSpan(path=self._path, line=self._line),
        )
        return _CompiledContracts(signature=signature, spec=spec)

    def _constants(self, metadata: ContractMetadata) -> dict[str, ConstValue]:
        """Module-level literal constants referenced by the clauses (read on first call).

        Only names that occur *free* in a clause are looked up: the variable of a
        ``forall``/``exists`` is the quantifier's own inside its body, so a module
        global of the same name (a loop index, say) is not a constant there.
        """
        from custodes.ir.parser import RESERVED_NAMES

        module_globals: Mapping[str, Any] = getattr(
            inspect.unwrap(self._function), "__globals__", {}
        )
        texts = (*metadata.requires, *metadata.ensures, *metadata.invariants)
        referenced = _referenced_names(texts)
        constants: dict[str, ConstValue] = {}
        for name in sorted(referenced - RESERVED_NAMES):
            value: object = module_globals.get(name)
            # Exact types only: an IntEnum member or a str subclass is not a literal constant.
            if isinstance(value, (bool, int, float, str)) and type(value) in _CONSTANT_TYPES:
                if isinstance(value, float) and not math.isfinite(value):
                    continue
                constants[name] = value
        return constants


def _referenced_names(texts: Sequence[str]) -> set[str]:
    """Names the clause texts reference free, as Python reads them (NFKC-normalised, any script).

    The variable of ``forall("i", lo, hi, body)`` / ``exists(...)`` (a string
    literal, NFKC-normalised like an identifier) is bound in ``body`` only, so a
    reference to it there is not free; ``lo`` and ``hi`` are outside its scope.
    A text that does not parse contributes nothing; :func:`build_spec` reports it.
    """
    import ast
    import unicodedata

    from custodes.ir.parser import QUANTIFIER_FUNCTIONS

    names: set[str] = set()
    for text in texts:
        try:
            tree = ast.parse(text.strip(), mode="eval")
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            continue
        stack: list[tuple[ast.AST, frozenset[str]]] = [(tree, frozenset())]
        while stack:
            node, bound = stack.pop()
            if isinstance(node, ast.Name):
                if node.id not in bound:
                    names.add(node.id)
                continue
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in QUANTIFIER_FUNCTIONS
                and len(node.args) == 4
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                variable = unicodedata.normalize("NFKC", node.args[0].value)
                stack.append((node.func, bound))
                stack.extend((arg, bound) for arg in node.args[1:3])
                stack.extend((kw.value, bound) for kw in node.keywords)
                stack.append((node.args[3], bound | {variable}))
                continue
            stack.extend((child, bound) for child in ast.iter_child_nodes(node))
    return names


def _show(value: Any) -> str:
    """A short ``repr`` for a violation message that never raises.

    An integer with more digits than ``sys.get_int_max_str_digits()`` allows is
    shown as ``<int with about N digits>``. This is checked here, not left to
    :mod:`reprlib`, because Python 3.13 made :mod:`reprlib` print such integers
    itself, with a memory address in the text, and the message must be the same
    on every Python version.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        try:
            int.__repr__(value)
        except ValueError:  # too many digits to convert to text
            digits = int(abs(value).bit_length() * math.log10(2)) + 1
            return f"<int with about {digits} digits>"
    try:
        return reprlib.repr(value)
    except Exception:  # any user __repr__ may raise; the message must not
        return f"<unprintable {type(value).__name__}>"


def _signature_types(signature: inspect.Signature, name: str) -> tuple[list[Param], TypeInfo]:
    """Translate a runtime signature into typed parameters and a return type."""
    from custodes.ir.parser import parse_annotation_text
    from custodes.ir.schema import Param

    params: list[Param] = []
    for parameter in signature.parameters.values():
        if parameter.kind is not inspect.Parameter.POSITIONAL_OR_KEYWORD:
            raise UnsupportedExpressionError(
                f"`{name}`: only plain positional parameters are supported "
                f"(`{parameter}` is {parameter.kind.description})"
            )
        context = f"parameter `{parameter.name}`"
        if parameter.annotation is inspect.Parameter.empty:
            raise UnsupportedExpressionError(f"missing type annotation for {context}")
        params.append(
            Param(
                name=parameter.name,
                type=parse_annotation_text(_annotation_text(parameter.annotation), context=context),
            )
        )
    context = f"return type of `{name}`"
    if signature.return_annotation is inspect.Signature.empty:
        raise UnsupportedExpressionError(f"missing type annotation for {context}")
    return_type = parse_annotation_text(
        _annotation_text(signature.return_annotation), context=context
    )
    return params, return_type


def _annotation_text(annotation: object) -> str:
    """Spell a runtime annotation as source text for :func:`parse_annotation_text`.

    Strings (postponed annotations) are kept; plain classes use their name;
    generic aliases such as ``list[int]`` / ``typing.List[int]`` use their
    ``str`` form.  Nothing is evaluated.
    """
    if isinstance(annotation, str):
        return annotation
    if isinstance(annotation, type) and not hasattr(annotation, "__origin__"):
        return annotation.__qualname__
    return str(annotation)


def _snapshot(value: Any) -> Any:
    """Copy list arguments so postconditions see the values the caller passed in."""
    return list(value) if isinstance(value, list) else value


def _checked_wrapper(fn: F) -> F:
    """Wrap ``fn`` so every call checks the contracts recorded on the wrapper."""
    if inspect.iscoroutinefunction(fn) or inspect.isasyncgenfunction(fn):
        raise TypeError(f"async function `{fn.__qualname__}` cannot be runtime-checked")
    if inspect.isgeneratorfunction(fn):
        raise TypeError(f"generator function `{fn.__qualname__}` cannot be runtime-checked")
    checker = _RuntimeChecker(fn)

    @functools.wraps(fn)
    def checked(*args: Any, **kwargs: Any) -> Any:
        return checker.call(get_contracts(checked), args, kwargs)

    setattr(checked, _CHECKED_WRAPPER_ATTRIBUTE, checked)
    return checked  # type: ignore[return-value]
