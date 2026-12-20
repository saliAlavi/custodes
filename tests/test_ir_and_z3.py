"""Phase 1 gate (SPECS.md §9): Python contracts → SpecIR → Z3, end to end and differentially.

Part 1, the gate: Python module source with ``@requires``/``@ensures`` is read by
the static adapter (:mod:`custodes.adapters.python_adapter`), encoded with
:mod:`custodes.ir.z3_encoder` and decided with :func:`custodes.solver.check`.
Every construct named in SPECS.md §9 Phase 1 is covered: safe floor division,
``implies``, ``iff``, ``xor``, ``abs``, ``min``, ``max``, the ternary ``If``,
bounded ``forall``/``exists`` over ``list[int]``, ``str`` operations and the SSA
translation of a pure loop-free function.  A correct implementation is proved
(UNSAT), a buggy one yields a witness (SAT), and the witness is replayed by
really running the module: the evaluator rejects the output and the runtime
checking decorators raise :class:`~custodes.contracts.ContractViolation`.
Counterexample searches over quantified list clauses bound the list lengths and
expand the quantifiers (:func:`bounded_check`): Z3's model search for quantified
sequence formulas depends on the terms created earlier in the process, so an
unbounded search would make the gate order-dependent.  Proofs stay unbounded.

Part 2, three differential property tests (Hypothesis, ``derandomize=True``):

(a) random typed expression trees over ``int``, ``bool``, ``str`` and
    ``list[int]`` variables: :func:`~custodes.ir.evaluator.evaluate` against
    :func:`~custodes.ir.z3_encoder.encode_expr` with the same concrete inputs
    substituted.  Same definedness (the evaluator raises iff ``defined``
    simplifies to ``False``) and, when defined, the same value.
(b) random loop-free Python functions (generated as source text) translated with
    :func:`~custodes.ir.z3_encoder.translate_function` against really running
    them: same "returns normally" flag and the same value on a grid of inputs.
(c) the evaluator against Python's own ``eval`` on the int fragment (no
    ``implies``/quantifiers).

``exec``/``eval`` are used here, in the tests only, to obtain Python's reference
behaviour; ``src/`` never uses them.  Float values only enter through ``/`` on
small ints and are only compared, so Python's rounding cannot show (ADR 0004).
"""

from __future__ import annotations

import ast
import functools
import itertools
import textwrap
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import pytest
import z3
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from custodes.adapters.python_adapter import load_python_source
from custodes.config import AuditConfig
from custodes.contracts import RUNTIME_CHECK_ENV, ContractViolation
from custodes.errors import EvaluationError, UnsupportedExpressionError
from custodes.ir.evaluator import all_hold, evaluate, failing_clauses
from custodes.ir.parser import params_from_arguments, parse_annotation, parse_expression
from custodes.ir.schema import (
    BOOL,
    INT,
    REAL,
    STR,
    Expr,
    FunctionUnit,
    TypeInfo,
    TypeKind,
    free_names,
    seq_of,
)
from custodes.ir.z3_encoder import (
    SpecEncoding,
    TranslationResult,
    encode_expr,
    encode_spec,
    make_symbol,
    sort_of,
    translate_function,
    translate_implementation,
)
from custodes.reporting.models import SolverStatus
from custodes.solver import SolverOutcome, check, decode_z3_string, string_val

CONFIG = AuditConfig(timeout_ms=20_000)
INT_LIST = seq_of(INT)

# ---------------------------------------------------------------------------
# Helpers: closed Z3 terms -> Python values
# ---------------------------------------------------------------------------


def z3_literal(value: Any, t: TypeInfo) -> z3.ExprRef:
    """A Z3 literal of the sort of ``t`` equal to the Python ``value``."""
    if t.kind is TypeKind.INT:
        return z3.IntVal(value)
    if t.kind is TypeKind.REAL:
        return z3.RealVal(repr(float(value)))
    if t.kind is TypeKind.BOOL:
        return z3.BoolVal(value)
    if t.kind is TypeKind.STR:
        return string_val(value)
    assert t.elem is not None
    if not value:
        return z3.Empty(sort_of(t))
    units = [z3.Unit(z3_literal(item, t.elem)) for item in value]
    return units[0] if len(units) == 1 else z3.Concat(*units)


def _outermost_quantifiers(term: z3.ExprRef) -> list[z3.QuantifierRef]:
    found: dict[int, z3.QuantifierRef] = {}
    seen: set[int] = set()
    stack = [term]
    while stack:
        current = stack.pop()
        if current.get_id() in seen:
            continue
        seen.add(current.get_id())
        if z3.is_quantifier(current):
            found[current.get_id()] = current
        elif z3.is_app(current):
            stack.extend(current.children())
    return list(found.values())


MAX_EXPANSION = 64


def _bound_of(comparison: z3.ExprRef) -> z3.ExprRef:
    """The side of ``lo <= k`` / ``k < hi`` (Z3 may print it as ``hi > k``) that is not ``k``."""
    left, right = comparison.arg(0), comparison.arg(1)
    return right if z3.is_var(left) else left


def expand_quantifiers(term: z3.ExprRef, radius: int | None = None) -> z3.ExprRef:
    """Instantiate every bounded quantifier of ``term`` over its range.

    The encoder guards each quantifier body with its range (``Implies(lo <= k < hi,
    …)`` for ``forall`` and in the definedness formula, ``And(lo <= k < hi, …)`` for
    ``exists``), so a quantifier is exactly the conjunction/disjunction of its
    guarded instances over any superset of its range.  Bounds that simplify to
    integers give that range directly (closed terms); otherwise, with ``radius``,
    the instances are ``-radius..radius``, which is exact as long as every range
    lies inside it (the caller bounds the inputs so that it does).  The result is
    decided by Z3 without its quantifier heuristics, whose outcome depends on the
    terms created earlier in the process.  A quantifier without concrete bounds and
    without ``radius`` (bounds undefined, e.g. ``a // 0``) is left alone: it then
    only occurs under a ``False`` definedness conjunct.
    """
    outermost = _outermost_quantifiers(term)
    if not outermost:
        return term
    replacements = []
    for quantifier in outermost:
        assert quantifier.num_vars() == 1
        guard = quantifier.body().arg(0)
        lo, hi = (z3.simplify(_bound_of(guard.arg(k))) for k in (0, 1))
        if z3.is_int_value(lo) and z3.is_int_value(hi):
            values = range(lo.as_long(), hi.as_long())
        elif radius is not None:
            values = range(-radius, radius + 1)
        else:
            continue
        assert len(values) <= MAX_EXPANSION, f"quantifier range {values} is too large"
        instances = [
            expand_quantifiers(z3.substitute_vars(quantifier.body(), z3.IntVal(v)), radius)
            for v in values
        ]
        if quantifier.is_forall():
            expansion = z3.And(*instances) if instances else z3.BoolVal(True)
        else:
            expansion = z3.Or(*instances) if instances else z3.BoolVal(False)
        replacements.append((quantifier, expansion))
    return z3.substitute(term, *replacements) if replacements else term


def bounded_check(
    constraints: Sequence[z3.BoolRef], symbols: Mapping[str, z3.ExprRef], max_len: int
) -> SolverOutcome:
    """Decide ``constraints`` for inputs whose strings/lists have at most ``max_len`` items.

    Quantifiers are expanded (every range of the specs in this file lies inside
    ``-(max_len + 2)..max_len + 2`` once lengths are bounded), so the query is
    quantifier-free and its outcome does not depend on the history of the process.
    """
    lengths = [
        z3.Length(symbol) <= max_len
        for symbol in symbols.values()
        if isinstance(symbol.sort(), z3.SeqSortRef)
    ]
    expanded = [expand_quantifiers(c, radius=max_len + 2) for c in constraints]
    return check([*lengths, *expanded], CONFIG)


def close(term: z3.ExprRef, pairs: Sequence[tuple[z3.ExprRef, z3.ExprRef]]) -> z3.ExprRef:
    """Substitute concrete values, instantiate bounded quantifiers and simplify."""
    substituted = z3.substitute(term, *pairs) if pairs else term
    return z3.simplify(expand_quantifiers(substituted))


def decide(term: z3.ExprRef) -> bool:
    """Truth value of a closed, simplified Boolean term.

    Z3's simplifier occasionally needs a second pass (``"" < "a"`` first becomes
    ``Not("" == "a")``); anything left after that is decided by the solver, which
    must find the term valid or unsatisfiable (it is closed).
    """
    term = z3.simplify(term)
    if z3.is_true(term):
        return True
    if z3.is_false(term):
        return False
    if check([z3.Not(term)], CONFIG).status is SolverStatus.UNSAT:
        return True
    assert check([term], CONFIG).status is SolverStatus.UNSAT, f"not a closed formula: {term}"
    return False


def python_value(term: z3.ExprRef, t: TypeInfo) -> Any:
    """The Python value of a closed, simplified term of type ``t``."""
    if t.kind is TypeKind.BOOL:
        return decide(term)
    if t.kind is TypeKind.INT:
        assert z3.is_int_value(term), f"not an integer literal: {term}"
        return term.as_long()
    if t.kind is TypeKind.STR:
        if z3.is_string_value(term):
            return decode_z3_string(term.as_string())
        length = z3.simplify(z3.Length(term))
        return "".join(
            python_value(z3.simplify(z3.SubString(term, k, 1)), t) for k in range(length.as_long())
        )
    assert t.kind is TypeKind.SEQ
    assert t.elem is not None
    length = z3.simplify(z3.Length(term))
    assert z3.is_int_value(length), f"not a concrete sequence: {term}"
    return [python_value(z3.simplify(term[k]), t.elem) for k in range(length.as_long())]


def model_value(model: z3.ModelRef, symbol: z3.ExprRef, t: TypeInfo) -> Any:
    """Value of ``symbol`` in ``model`` (strings and lists read element by element).

    Reading lengths and elements one at a time sidesteps the ``str.++``/``seq.power``
    shapes of Z3 models that :func:`custodes.solver.py_value` cannot convert yet.
    """
    if t.kind in (TypeKind.STR, TypeKind.SEQ):
        length = model.eval(z3.Length(symbol), model_completion=True).as_long()
        if t.kind is TypeKind.STR:
            parts = [
                model.eval(z3.SubString(symbol, k, 1), model_completion=True) for k in range(length)
            ]
            return "".join(decode_z3_string(p.as_string()) for p in parts)
        assert t.elem is not None
        return [
            model_value(model, model.eval(symbol[k], model_completion=True), t.elem)
            for k in range(length)
        ]
    return python_value(model.eval(symbol, model_completion=True), t)


# ---------------------------------------------------------------------------
# Part 1: the end-to-end gate
# ---------------------------------------------------------------------------


def load_unit(source: str, name: str) -> FunctionUnit:
    """Statically load one spec'd function from module source."""
    (unit,) = load_python_source(textwrap.dedent(source), origin="gate.py", fn_name=name)
    assert unit.implementation is not None
    return unit


def encode_and_translate(unit: FunctionUnit) -> tuple[SpecEncoding, TranslationResult]:
    """Encode the spec and translate its implementation over the same input symbols."""
    encoding = encode_spec(unit.spec)
    assert unit.implementation is not None
    translation = translate_implementation(unit.implementation, unit.spec, encoding.inputs)
    assert translation.symbolic, translation.reason
    return encoding, translation


@dataclass(frozen=True)
class Verdict:
    """Outcome of the proof query for one unit, with the terms it was built from."""

    unit: FunctionUnit
    status: SolverStatus
    witness: dict[str, Any] | None
    encoding: SpecEncoding
    translation: TranslationResult

    def translation_at(self, inputs: Mapping[str, Any]) -> tuple[bool, Any]:
        """``(returns, value)`` of the translated implementation on concrete inputs."""
        assert self.translation.returns is not None
        assert self.translation.value is not None
        pairs = [
            (self.encoding.inputs[p.name], z3_literal(inputs[p.name], p.type))
            for p in self.unit.spec.params
        ]
        if not decide(close(self.translation.returns, pairs)):
            return False, None
        value = python_value(close(self.translation.value, pairs), self.unit.spec.return_type)
        return True, value


def verify(unit: FunctionUnit, *, max_len: int | None = None) -> Verdict:
    """Decide ``D ∧ P ∧ ¬(R ∧ Q(x, F(x)))``: UNSAT means the implementation is proved.

    With ``max_len`` the search for a counterexample is limited to strings and
    lists of at most that length (see :func:`bounded_check`).  When SAT, the
    verdict carries the counterexample inputs as Python values.
    """
    encoding, translation = encode_and_translate(unit)
    assert translation.value is not None
    assert translation.returns is not None
    correct = z3.And(translation.returns, encoding.postcondition(translation.value))
    query = [encoding.domain, encoding.precondition(), z3.Not(correct)]
    if max_len is None:
        outcome = check(query, CONFIG)
    else:
        outcome = bounded_check(query, encoding.inputs, max_len)
    assert outcome.status is not SolverStatus.UNKNOWN, outcome.reason_unknown
    witness = None
    if outcome.model is not None:
        witness = {
            p.name: model_value(outcome.model, encoding.inputs[p.name], p.type)
            for p in unit.spec.params
        }
    return Verdict(unit, outcome.status, witness, encoding, translation)


def run_module(source: str) -> dict[str, Any]:
    """Execute module source (tests only) and return its namespace."""
    namespace: dict[str, Any] = {"__name__": "custodes_gate_module"}
    exec(compile(textwrap.dedent(source), "<gate>", "exec"), namespace)
    return namespace


def assert_witness_is_a_real_violation(
    source: str, verdict: Verdict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replay a symbolic counterexample by running the module.

    The witness must satisfy the preconditions (evaluator); the real call must
    behave exactly as the translation says (raise iff ``R`` is false, else return
    ``F(x)``); a returned output must violate a postcondition (evaluator); and the
    runtime-checking decorators must then raise :class:`ContractViolation`.
    """
    spec, witness = verdict.unit.spec, verdict.witness
    assert witness is not None
    assert all_hold(spec.preconditions, witness), f"witness {witness} violates P"
    monkeypatch.delenv(RUNTIME_CHECK_ENV, raising=False)
    function = run_module(source)[spec.name]
    returns, value = verdict.translation_at(witness)
    try:
        result = function(**witness)
    except Exception:  # ¬R: the call itself fails
        assert not returns, f"{spec.name}{witness} raised, but the translation returns {value!r}"
        return
    assert returns, f"{spec.name}{witness} returned {result!r}, but the translation raises"
    assert value == result, f"{spec.name}{witness}: translation {value!r}, Python {result!r}"
    failing = failing_clauses(spec.postconditions, {**witness, "result": result})
    assert failing, f"{spec.name}{witness} = {result!r} satisfies every postcondition"
    monkeypatch.setenv(RUNTIME_CHECK_ENV, "1")
    checked = run_module(source)[spec.name]
    with pytest.raises(ContractViolation) as violation:
        checked(**witness)
    assert violation.value.kind in ("ensures", "invariant")
    assert violation.value.clause == failing[0].source


def assert_proved(source: str, name: str) -> FunctionUnit:
    verdict = verify(load_unit(source, name))
    assert verdict.status is SolverStatus.UNSAT, f"{name} not proved: {verdict.witness}"
    return verdict.unit


def assert_refuted(
    source: str, name: str, monkeypatch: pytest.MonkeyPatch, *, max_len: int | None = None
) -> dict[str, Any]:
    """The implementation is wrong: a counterexample exists and replays as a real violation."""
    verdict = verify(load_unit(source, name), max_len=max_len)
    assert verdict.status is SolverStatus.SAT, f"{name} was proved but is wrong"
    assert verdict.witness is not None
    assert_witness_is_a_real_violation(source, verdict, monkeypatch)
    return verdict.witness


HEADER = "from custodes import ensures, requires\n"

FLOOR_DIVISION = (
    HEADER
    + """
@requires("b != 0")
@ensures("result == a // b")
@ensures("result * b + a % b == a")
@ensures("implies(b > 0, 0 <= a % b < b)")
@ensures("implies(b < 0, b < a % b <= 0)")
def floor_div(a: int, b: int) -> int:
    return a // b


@requires("b != 0")
@ensures("result == a // b")
def truncating_div(a: int, b: int) -> int:
    q = abs(a) // abs(b)
    if (a < 0) != (b < 0):
        q = -q
    return q


@ensures("implies(b == 0, result == 0)")
@ensures("implies(b != 0, result == a // b)")
def unguarded_div(a: int, b: int) -> int:
    return a // b
"""
)


def test_safe_floor_division_follows_python_floor_semantics() -> None:
    assert_proved(FLOOR_DIVISION, "floor_div")


def test_truncating_division_is_refuted_with_a_replayable_witness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    witness = assert_refuted(FLOOR_DIVISION, "truncating_div", monkeypatch)
    a, b = witness["a"], witness["b"]
    assert (a < 0) != (b < 0)
    assert a % b != 0


def test_division_by_zero_in_the_implementation_is_a_failing_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    witness = assert_refuted(FLOOR_DIVISION, "unguarded_div", monkeypatch)
    assert witness["b"] == 0


def test_floor_division_clause_is_partial_without_its_guard() -> None:
    unit = load_unit(
        HEADER + '@ensures("result == a // b")\ndef f(a: int, b: int) -> int:\n    return 0\n',
        "f",
    )
    encoding = encode_spec(unit.spec)
    outcome = check([z3.Not(encoding.post_defined(0))], CONFIG)
    assert outcome.status is SolverStatus.SAT
    assert outcome.model is not None
    assert outcome.model.eval(encoding.inputs["b"]).as_long() == 0
    guarded = load_unit(
        HEADER
        + '@ensures("implies(b != 0, result == a // b)")\ndef f(a: int, b: int) -> int:\n'
        + "    return 0\n",
        "f",
    )
    guarded_encoding = encode_spec(guarded.spec)
    assert check([z3.Not(guarded_encoding.post_defined(0))], CONFIG).status is SolverStatus.UNSAT


WITHDRAW = (
    HEADER
    + """
@requires("balance >= 0")
@requires("amount > 0")
@ensures("result >= 0")
@ensures("implies(amount <= balance, result == balance - amount)")
@ensures("implies(amount > balance, result == balance)")
def withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance


@requires("balance >= 0")
@requires("amount > 0")
@ensures("result >= 0")
@ensures("implies(amount <= balance, result == balance - amount)")
@ensures("implies(amount > balance, result == balance)")
def withdraw_off_by_one(balance: int, amount: int) -> int:
    if amount < balance:
        return balance - amount
    return balance
"""
)


def test_implies_withdraw_from_specs_md_is_proved() -> None:
    assert_proved(WITHDRAW, "withdraw")


def test_implies_catches_the_off_by_one_withdraw(monkeypatch: pytest.MonkeyPatch) -> None:
    witness = assert_refuted(WITHDRAW, "withdraw_off_by_one", monkeypatch)
    assert witness["amount"] == witness["balance"]


PARITY = (
    HEADER
    + """
@ensures("iff(result, a % 2 == 0)")
@ensures("xor(result, a % 2 == 1)")
def is_even(a: int) -> bool:
    return a % 2 == 0


@ensures("iff(result, a % 2 == 0)")
def is_even_c_style(a: int) -> bool:
    return a - (a // 2) * 2 == 0 and a >= 0 or a < 0 and (-a) % 2 == 0 and False


@ensures("xor(result, p)")
@ensures("iff(result, not p)")
def negate(p: bool) -> bool:
    return not p


@ensures("xor(result, p)")
def identity(p: bool) -> bool:
    return p
"""
)


def test_iff_and_xor_prove_parity_and_negation() -> None:
    assert_proved(PARITY, "is_even")
    assert_proved(PARITY, "negate")


def test_iff_and_xor_refute_wrong_boolean_functions(monkeypatch: pytest.MonkeyPatch) -> None:
    witness = assert_refuted(PARITY, "is_even_c_style", monkeypatch)
    assert witness["a"] < 0
    assert witness["a"] % 2 == 0
    assert_refuted(PARITY, "identity", monkeypatch)


ABS_MIN_MAX = (
    HEADER
    + """
@ensures("result == abs(a - b)")
@ensures("result == max(a, b) - min(a, b)")
@ensures("result >= 0")
def distance(a: int, b: int) -> int:
    if a > b:
        return a - b
    return b - a


@requires("lo <= hi")
@ensures("result == max(lo, min(x, hi))")
@ensures("lo <= result <= hi")
def clamp(x: int, lo: int, hi: int) -> int:
    return min(max(x, lo), hi)


@requires("lo <= hi")
@ensures("result == max(lo, min(x, hi))")
def clamp_swapped(x: int, lo: int, hi: int) -> int:
    return max(min(x, lo), hi)
"""
)


def test_abs_min_max_are_proved_against_each_other() -> None:
    assert_proved(ABS_MIN_MAX, "distance")
    assert_proved(ABS_MIN_MAX, "clamp")


def test_min_max_refute_a_swapped_clamp(monkeypatch: pytest.MonkeyPatch) -> None:
    assert_refuted(ABS_MIN_MAX, "clamp_swapped", monkeypatch)


TERNARY = (
    HEADER
    + """
@ensures("result == (a if a >= b else b)")
@ensures("result == max(a, b)")
def larger(a: int, b: int) -> int:
    return a if a >= b else b


@ensures("result == (a if a >= b else b)")
def larger_wrong(a: int, b: int) -> int:
    return a if a <= b else b


@ensures("result == (a // b if b != 0 else 0)")
def safe_div(a: int, b: int) -> int:
    if b == 0:
        return 0
    return a // b
"""
)


def test_ternary_if_is_proved_and_guards_a_partial_branch() -> None:
    assert_proved(TERNARY, "larger")
    unit = assert_proved(TERNARY, "safe_div")
    encoding = encode_spec(unit.spec)
    assert check([z3.Not(encoding.post_defined(0))], CONFIG).status is SolverStatus.UNSAT


def test_ternary_if_refutes_the_wrong_branch_order(monkeypatch: pytest.MonkeyPatch) -> None:
    witness = assert_refuted(TERNARY, "larger_wrong", monkeypatch)
    assert witness["a"] != witness["b"]


LISTS = (
    HEADER
    + """
@requires("len(xs) >= 1")
@ensures("exists('k', 0, len(xs), xs[k] == result)")
def head(xs: list[int]) -> int:
    return xs[0]


@requires("len(xs) >= 1")
@ensures("exists('k', 0, len(xs), xs[k] == result)")
def head_plus_one(xs: list[int]) -> int:
    return xs[0] + 1


@requires("len(xs) >= 2")
@requires("forall('k', 0, len(xs), xs[k] >= 0)")
@ensures("result >= 0")
@ensures("forall('k', 0, 2, xs[k] <= result)")
def sum_first_two(xs: list[int]) -> int:
    return xs[0] + xs[1]


@requires("len(xs) >= 2")
@requires("forall('k', 0, len(xs), xs[k] >= 0)")
@ensures("result >= 0")
def difference_first_two(xs: list[int]) -> int:
    return xs[0] - xs[1]


@requires("len(xs) >= 2")
@ensures("forall('k', 0, 2, xs[k] <= result)")
@ensures("exists('k', 0, 2, xs[k] == result)")
def max_first_two(xs: list[int]) -> int:
    return max(xs[0], xs[1])


@requires("len(xs) >= 1")
@ensures("forall('k', -len(xs), 0, xs[k] == xs[k + len(xs)])")
@ensures("result == xs[len(xs) - 1]")
def last(xs: list[int]) -> int:
    return xs[-1]
"""
)


def test_bounded_quantifiers_over_lists_are_proved() -> None:
    for name in ("head", "sum_first_two", "max_first_two", "last"):
        assert_proved(LISTS, name)


def test_bounded_quantifiers_over_lists_refute_wrong_functions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Counterexample search with quantifiers needs Z3's model-based instantiation,
    # whose outcome depends on earlier queries in the process; with list lengths
    # bounded the quantifiers are expanded and the search is deterministic.
    witness = assert_refuted(LISTS, "head_plus_one", monkeypatch, max_len=3)
    assert witness["xs"][0] + 1 not in witness["xs"]
    witness = assert_refuted(LISTS, "difference_first_two", monkeypatch, max_len=3)
    assert witness["xs"][0] < witness["xs"][1]


def test_bounded_search_finds_nothing_for_correct_list_functions() -> None:
    for name in ("head", "sum_first_two", "max_first_two", "last"):
        assert verify(load_unit(LISTS, name), max_len=3).status is SolverStatus.UNSAT


def test_contradictory_quantified_preconditions_are_unsatisfiable() -> None:
    unit = load_unit(
        HEADER
        + """
@requires("forall('k', 0, len(xs), xs[k] > 0)")
@requires("exists('k', 0, len(xs), xs[k] < 0)")
@ensures("result == 0")
def vacuous(xs: list[int]) -> int:
    return 0
""",
        "vacuous",
    )
    encoding = encode_spec(unit.spec)
    assert check([encoding.precondition()], CONFIG).status is SolverStatus.UNSAT
    # Each clause alone is satisfiable: shown with concrete inputs (a model search
    # over quantified sequence formulas is not reliable, see bounded_check).
    xs = encoding.inputs["xs"]
    for index, value in ((0, [1, 2]), (1, [3, -1])):
        assert decide(close(encoding.pre_holds(index), [(xs, z3_literal(value, INT_LIST))]))
        assert all_hold([unit.spec.preconditions[index]], {"xs": value})
    assert bounded_check([encoding.precondition()], encoding.inputs, 3).status is SolverStatus.UNSAT


def test_satisfiable_quantified_precondition_has_a_witness_the_evaluator_accepts() -> None:
    unit = load_unit(
        HEADER
        + """
@requires("len(xs) == 3")
@requires("forall('i', 0, len(xs) - 1, xs[i] < xs[i + 1])")
@requires("exists('i', 0, len(xs), xs[i] == 0)")
@ensures("result == 0")
def sorted_with_zero(xs: list[int]) -> int:
    return 0
""",
        "sorted_with_zero",
    )
    encoding = encode_spec(unit.spec)
    outcome = bounded_check([encoding.precondition()], encoding.inputs, 3)
    assert outcome.status is SolverStatus.SAT
    assert outcome.model is not None
    xs = model_value(outcome.model, encoding.inputs["xs"], INT_LIST)
    assert len(xs) == 3
    assert xs == sorted(set(xs))
    assert 0 in xs
    assert all_hold(unit.spec.preconditions, {"xs": xs})


STRINGS = (
    HEADER
    + """
@requires("len(s) > 0")
@ensures("len(result) == len(s) + 1")
@ensures("s in result")
@ensures("result[-1] == '!'")
@ensures("result[0] == s[0]")
@ensures("result == s + '!'")
def shout(s: str) -> str:
    return s + "!"


@requires("len(s) > 0")
@ensures("result[-1] == '!'")
@ensures("result[0] == s[0]")
def shout_in_front(s: str) -> str:
    return "!" + s


@ensures("implies(len(s) >= 2, result == s[1])")
@ensures("implies(len(s) < 2, result == '')")
def second_char(s: str) -> str:
    if len(s) >= 2:
        return s[1]
    return ""
"""
)


def test_str_operations_are_proved() -> None:
    assert_proved(STRINGS, "shout")
    assert_proved(STRINGS, "second_char")


def test_str_operations_refute_a_wrong_concatenation(monkeypatch: pytest.MonkeyPatch) -> None:
    witness = assert_refuted(STRINGS, "shout_in_front", monkeypatch)
    assert not (witness["s"].startswith("!") and witness["s"].endswith("!"))


SSA = (
    HEADER
    + '''
@requires("income >= 0")
@requires("deductions >= 0")
@ensures("result >= 0")
@ensures("implies(income - deductions <= 0, result == 0)")
@ensures("implies(0 < income - deductions <= 100, result == (income - deductions) // 10)")
@ensures("implies(income - deductions > 100, result == 10 + (income - deductions - 100) * 3 // 10)")
def tax(income: int, deductions: int) -> int:
    """Progressive tax with two brackets."""
    taxable = income - deductions
    if taxable <= 0:
        return 0
    due: int = 0
    if taxable > 100:
        due += (taxable - 100) * 3 // 10
        taxable = 100
    elif taxable == 100:
        pass
    else:
        assert taxable < 100
    due += taxable // 10
    return due


@requires("income >= 0")
@requires("deductions >= 0")
@ensures("implies(income - deductions > 100, result == 10 + (income - deductions - 100) * 3 // 10)")
def tax_forgets_the_cap(income: int, deductions: int) -> int:
    taxable = income - deductions
    if taxable <= 0:
        return 0
    due = 0
    if taxable > 100:
        due += (taxable - 100) * 3 // 10
    due += taxable // 10
    return due


@ensures("result == max(a, b)")
def swap_then_pick(a: int, b: int) -> int:
    if a < b:
        a, b = b, a
    x = y = a
    x -= b
    y *= 1
    return y if x >= 0 else b


@ensures("result == a + 1")
def counted(a: int) -> int:
    total = a
    for _ in range(1):
        total += 1
    return total
'''
)


def test_ssa_translation_of_a_loop_free_function_is_proved() -> None:
    assert_proved(SSA, "tax")
    assert_proved(SSA, "swap_then_pick")


def test_ssa_translation_refutes_a_missing_reassignment(monkeypatch: pytest.MonkeyPatch) -> None:
    witness = assert_refuted(SSA, "tax_forgets_the_cap", monkeypatch)
    assert witness["income"] - witness["deductions"] > 100


def test_ssa_translation_agrees_with_running_the_function() -> None:
    namespace = run_module(SSA)
    for name in ("tax", "tax_forgets_the_cap", "swap_then_pick"):
        unit = load_unit(SSA, name)
        encoding, translation = encode_and_translate(unit)
        params = unit.spec.params
        grid = [-3, 0, 7, 99, 100, 101, 250] if name.startswith("tax") else [-2, -1, 0, 1, 2]
        for values in itertools.product(grid, repeat=len(params)):
            env = {p.name: v for p, v in zip(params, values, strict=True)}
            pairs = [(encoding.inputs[n], z3_literal(v, INT)) for n, v in env.items()]
            assert translation.returns is not None
            assert translation.value is not None
            returns = decide(close(translation.returns, pairs))
            try:
                expected, ok = namespace[name](**env), True
            except AssertionError:
                expected, ok = None, False
            assert returns == ok, f"{name}{env}"
            if ok:
                assert python_value(close(translation.value, pairs), INT) == expected


def test_function_with_a_loop_falls_back_with_the_line_of_the_loop() -> None:
    unit = load_unit(SSA, "counted")
    encoding = encode_spec(unit.spec)
    assert unit.implementation is not None
    translation = translate_implementation(unit.implementation, unit.spec, encoding.inputs)
    assert not translation.symbolic
    loop_line = SSA.splitlines().index("    for _ in range(1):") + 1
    assert translation.reason is not None
    assert translation.reason.startswith(f"line {loop_line}:")
    assert "loop" in translation.reason


def test_vacuous_precondition_and_tautological_postcondition_are_decided() -> None:
    unit = load_unit(
        HEADER
        + """
@requires("x > 0")
@requires("x < 0")
@ensures("implies(result > 0, result >= 0)")
@ensures("iff(result > x, not result <= x)")
def odd(x: int) -> int:
    return x
""",
        "odd",
    )
    encoding = encode_spec(unit.spec)
    assert check([encoding.precondition()], CONFIG).status is SolverStatus.UNSAT
    assert check([z3.Not(encoding.post_holds(0))], CONFIG).status is SolverStatus.UNSAT
    assert check([z3.Not(encoding.post_holds(1))], CONFIG).status is SolverStatus.UNSAT


def test_domain_bounds_restrict_the_query() -> None:
    source = (
        "from custodes import ensures, spec_meta\n"
        '@spec_meta(domain_bounds={"n": (0, 10)})\n'
        '@ensures("result <= 100")\n'
        "def square(n: int) -> int:\n"
        "    return n * n\n"
    )
    assert_proved(source, "square")
    unbounded = verify(
        load_unit(source.replace('@spec_meta(domain_bounds={"n": (0, 10)})\n', ""), "square")
    )
    assert unbounded.status is SolverStatus.SAT
    assert unbounded.witness is not None
    assert unbounded.witness["n"] ** 2 > 100


# ---------------------------------------------------------------------------
# Part 2: differential property tests
# ---------------------------------------------------------------------------

DIFFERENTIAL = settings(
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)

# -- (a) evaluator vs encoder on random typed expression trees ---------------

SCOPE: dict[str, TypeInfo] = {
    "a": INT,
    "b": INT,
    "p": BOOL,
    "q": BOOL,
    "s": STR,
    "t": STR,
    "xs": INT_LIST,
    "ys": INT_LIST,
}
SYMBOLS = {name: make_symbol(name, t) for name, t in SCOPE.items()}
QUANTIFIER_VARS = ("i", "j")

ENVS = st.fixed_dictionaries(
    {
        "a": st.integers(-4, 4),
        "b": st.integers(-4, 4),
        "p": st.booleans(),
        "q": st.booleans(),
        "s": st.text(alphabet="ab\\é", max_size=3),
        "t": st.text(alphabet="ab\\é", max_size=3),
        "xs": st.lists(st.integers(-2, 2), max_size=3),
        "ys": st.lists(st.integers(-2, 2), max_size=3),
    }
)


def _join(template: str, *parts: st.SearchStrategy[str]) -> st.SearchStrategy[str]:
    return st.tuples(*parts).map(lambda values: template.format(*values))


@functools.cache
def int_texts(depth: int, qvars: tuple[str, ...] = ()) -> st.SearchStrategy[str]:
    """``int``-typed expression text (value position) of nesting depth at most ``depth``."""
    leaves = st.one_of(
        st.sampled_from(("a", "b", *qvars)),
        st.integers(-3, 3).map(str),
        st.sampled_from(("len(s)", "len(xs)", "len(ys)")),
    )
    if depth == 0:
        return leaves
    i = int_texts(depth - 1, qvars)
    c = cond_texts(depth - 1, qvars)
    lists = list_texts(depth - 1, qvars)
    return st.one_of(
        leaves,
        st.tuples(i, st.sampled_from(["+", "-", "*", "//", "%"]), i).map(
            lambda v: f"({v[0]} {v[1]} {v[2]})"
        ),
        _join("(-{})", i),
        _join("abs({})", i),
        _join("min({}, {})", i, i),
        _join("max({}, {}, {})", i, i, i),
        _join("({} if {} else {})", i, c, i),
        _join("{}[{}]", lists, i),
        _join("len({})", str_texts(depth - 1, qvars)),
        _join("len({})", lists),
        _join("int({} / {})", i, i),
        st.tuples(i, st.integers(0, 3)).map(lambda v: f"({v[0]} ** {v[1]})"),
    )


@functools.cache
def real_texts(depth: int, qvars: tuple[str, ...] = ()) -> st.SearchStrategy[str]:
    """``float`` text built from ints with ``/`` (only ever compared, never combined)."""
    i = int_texts(depth, qvars)
    return st.one_of(_join("({} / {})", i, i), _join("float({})", i))


COMPARISONS = ["==", "!=", "<", "<=", ">", ">="]


@functools.cache
def bool_texts(depth: int, qvars: tuple[str, ...] = ()) -> st.SearchStrategy[str]:
    """``bool``-typed text that is valid in value position (no truthiness needed)."""
    leaves = st.sampled_from(("p", "q", "True", "False"))
    if depth == 0:
        return leaves
    i = int_texts(depth - 1, qvars)
    b = bool_texts(depth - 1, qvars)
    c = cond_texts(depth - 1, qvars)
    s = str_texts(depth - 1, qvars)
    lists = list_texts(depth - 1, qvars)
    r = real_texts(depth - 1, qvars)
    cmp = st.sampled_from(COMPARISONS)
    quantifiers = [quantifier_texts(depth, qvars)] if len(qvars) < len(QUANTIFIER_VARS) else []
    return st.one_of(
        leaves,
        st.tuples(i, cmp, i).map(lambda v: f"({v[0]} {v[1]} {v[2]})"),
        st.tuples(i, cmp, i, cmp, i).map(lambda v: f"({v[0]} {v[1]} {v[2]} {v[3]} {v[4]})"),
        st.tuples(r, cmp, st.one_of(i, r)).map(lambda v: f"({v[0]} {v[1]} {v[2]})"),
        st.tuples(s, st.sampled_from([*COMPARISONS, "in", "not in"]), s).map(
            lambda v: f"({v[0]} {v[1]} {v[2]})"
        ),
        st.tuples(i, st.sampled_from(["in", "not in"]), lists).map(
            lambda v: f"({v[0]} {v[1]} {v[2]})"
        ),
        st.tuples(lists, st.sampled_from(["==", "!="]), lists).map(
            lambda v: f"({v[0]} {v[1]} {v[2]})"
        ),
        st.tuples(b, st.sampled_from(["==", "!="]), b).map(lambda v: f"({v[0]} {v[1]} {v[2]})"),
        _join("(not {})", c),
        st.tuples(st.sampled_from(["and", "or"]), st.lists(b, min_size=2, max_size=3)).map(
            lambda v: "(" + f" {v[0]} ".join(v[1]) + ")"
        ),
        st.tuples(st.sampled_from(["implies", "iff", "xor"]), c, c).map(
            lambda v: f"{v[0]}({v[1]}, {v[2]})"
        ),
        _join("({} if {} else {})", b, c, b),
        _join("bool({})", st.one_of(i, s, lists)),
        *quantifiers,
    )


@functools.cache
def quantifier_texts(depth: int, qvars: tuple[str, ...] = ()) -> st.SearchStrategy[str]:
    """``forall``/``exists`` over a small range whose body may use the new variable.

    Bounds are small (``|a|, |b| <= 4``, lists of length <= 3); ``a // b`` makes a
    bound partial, ``-len(xs)`` lets the body index from the end.
    """
    var = QUANTIFIER_VARS[len(qvars)]
    bound = st.sampled_from(
        ("0", "1", "-1", "a", "b", "len(xs)", "-len(xs)", "len(s)", "(a // b)", *qvars)
    )
    body = cond_texts(max(depth - 1, 0), (*qvars, var))
    return st.tuples(st.sampled_from(["forall", "exists"]), bound, bound, body).map(
        lambda v: f'{v[0]}("{var}", {v[1]}, {v[2]}, {v[3]})'
    )


@functools.cache
def cond_texts(depth: int, qvars: tuple[str, ...] = ()) -> st.SearchStrategy[str]:
    """Text for a condition position: any type (Python truthiness) and ``and``/``or`` of those."""
    if depth == 0:
        return st.one_of(bool_texts(0, qvars), int_texts(0, qvars), st.sampled_from(("s", "xs")))
    c = cond_texts(depth - 1, qvars)
    return st.one_of(
        bool_texts(depth, qvars),
        int_texts(depth, qvars),
        str_texts(depth, qvars),
        list_texts(depth, qvars),
        st.tuples(st.sampled_from(["and", "or"]), st.lists(c, min_size=2, max_size=3)).map(
            lambda v: "(" + f" {v[0]} ".join(v[1]) + ")"
        ),
        _join("(not {})", c),
    )


@functools.cache
def str_texts(depth: int, qvars: tuple[str, ...] = ()) -> st.SearchStrategy[str]:
    """``str``-typed text."""
    leaves = st.one_of(
        st.sampled_from(("s", "t")), st.sampled_from(["", "a", "b", "é", "\\"]).map(repr)
    )
    if depth == 0:
        return leaves
    s = str_texts(depth - 1, qvars)
    return st.one_of(
        leaves,
        _join("({} + {})", s, s),
        _join("{}[{}]", s, int_texts(depth - 1, qvars)),
        _join("({} if {} else {})", s, cond_texts(depth - 1, qvars), s),
    )


@functools.cache
def list_texts(depth: int, qvars: tuple[str, ...] = ()) -> st.SearchStrategy[str]:
    """``list[int]``-typed text."""
    leaves = st.sampled_from(("xs", "ys"))
    if depth == 0:
        return leaves
    lists = list_texts(depth - 1, qvars)
    return st.one_of(
        leaves,
        _join("({} + {})", lists, lists),
        _join("({} if {} else {})", lists, cond_texts(depth - 1, qvars), lists),
    )


EXPRESSION_DEPTH = 3
TYPED_TEXTS = st.one_of(
    int_texts(EXPRESSION_DEPTH).map(lambda text: (text, False)),
    bool_texts(EXPRESSION_DEPTH).map(lambda text: (text, False)),
    cond_texts(EXPRESSION_DEPTH).map(lambda text: (text, True)),
    str_texts(EXPRESSION_DEPTH).map(lambda text: (text, False)),
    list_texts(EXPRESSION_DEPTH).map(lambda text: (text, False)),
    quantifier_texts(EXPRESSION_DEPTH).map(lambda text: (text, True)),
)


def evaluator_outcome(expr: Expr, env: Mapping[str, Any]) -> tuple[bool, Any]:
    """``(True, value)``, or ``(False, None)`` when the evaluator raises EvaluationError."""
    try:
        return True, evaluate(expr, env)
    except EvaluationError:
        return False, None


def encoder_outcome(expr: Expr, env: Mapping[str, Any]) -> tuple[bool, Any]:
    """``(defined, value)`` of the Z3 encoding with ``env`` substituted for the symbols."""
    encoded = encode_expr(expr, SYMBOLS)
    pairs = [(SYMBOLS[n], z3_literal(env[n], SCOPE[n])) for n in sorted(free_names(expr))]
    defined = decide(close(encoded.defined, pairs))
    if not defined:
        return False, None
    return True, python_value(close(encoded.value, pairs), expr.type)


def assert_evaluator_matches_encoder(text: str, as_condition: bool, env: Mapping[str, Any]) -> None:
    expr = parse_expression(text, SCOPE, as_condition=as_condition)
    ok, value = evaluator_outcome(expr, env)
    defined, z3_value = encoder_outcome(expr, env)
    context = f"{text!r} on {dict(env)}"
    assert defined == ok, f"definedness of {context}: encoder {defined}, evaluator {ok}"
    if ok:
        if expr.type == INT:
            assert type(value) is int, f"{context}: evaluator gave {value!r}"
        assert z3_value == value, f"value of {context}: encoder {z3_value!r}, evaluator {value!r}"
        assert type(z3_value) is type(value), context


@settings(DIFFERENTIAL, max_examples=2500)
@given(typed=TYPED_TEXTS, env=ENVS)
def test_evaluator_and_encoder_agree_on_random_typed_expressions(
    typed: tuple[str, bool], env: dict[str, Any]
) -> None:
    text, as_condition = typed
    assert_evaluator_matches_encoder(text, as_condition, env)


# -- (b) translate_function vs running random loop-free functions ------------

FUNCTION_PARAMS = ("a", "b")
INT_LOCALS = ("x", "y", "z")
BOOL_LOCALS = ("ok",)
FUNCTION_GRID = list(itertools.product(range(-3, 4), repeat=len(FUNCTION_PARAMS)))


@functools.cache
def fn_int_texts(
    depth: int, names: tuple[str, ...], flags: tuple[str, ...]
) -> st.SearchStrategy[str]:
    """``int`` expression text over the given ``int`` names (``bool`` names in ``flags``)."""
    leaves = st.one_of(st.sampled_from(names), st.integers(-2, 3).map(str))
    if depth == 0:
        return leaves
    i = fn_int_texts(depth - 1, names, flags)
    c = fn_cond_texts(depth - 1, names, flags)
    return st.one_of(
        leaves,
        st.tuples(i, st.sampled_from(["+", "-", "*", "//", "%"]), i).map(
            lambda v: f"({v[0]} {v[1]} {v[2]})"
        ),
        _join("(-{})", i),
        _join("abs({})", i),
        st.tuples(st.sampled_from(["min", "max"]), i, i).map(lambda v: f"{v[0]}({v[1]}, {v[2]})"),
        _join("({} if {} else {})", i, c, i),
        st.tuples(i, st.integers(0, 2)).map(lambda v: f"({v[0]} ** {v[1]})"),
    )


@functools.cache
def fn_cond_texts(
    depth: int, names: tuple[str, ...], flags: tuple[str, ...]
) -> st.SearchStrategy[str]:
    """``bool`` expression text (valid in value position) over ``int`` names and ``bool`` flags."""
    leaves = st.sampled_from((*flags, "True", "False"))
    i = fn_int_texts(max(depth - 1, 0), names, flags)
    cmp = st.sampled_from(COMPARISONS)
    comparisons = st.one_of(
        st.tuples(i, cmp, i).map(lambda v: f"({v[0]} {v[1]} {v[2]})"),
        st.tuples(i, cmp, i, cmp, i).map(lambda v: f"({v[0]} {v[1]} {v[2]} {v[3]} {v[4]})"),
    )
    if depth == 0:
        return st.one_of(leaves, comparisons)
    c = fn_cond_texts(depth - 1, names, flags)
    return st.one_of(
        leaves,
        comparisons,
        _join("(not {})", c),
        st.tuples(st.sampled_from(["and", "or"]), st.lists(c, min_size=2, max_size=3)).map(
            lambda v: "(" + f" {v[0]} ".join(v[1]) + ")"
        ),
    )


class _FunctionWriter:
    """Draws one random loop-free function body as source lines.

    It tracks, like Python's compiler and the SSA translator, which locals may be
    bound on the paths that continue after each statement, and only reads those
    (locals bound on *some* paths are fair game: reading them may raise
    ``UnboundLocalError``, which the translation must model).  Every local keeps
    one type, so the function stays inside the translator's subset.
    """

    def __init__(
        self, draw: Callable[[st.SearchStrategy[Any]], Any], budget: int, returns_bool: bool
    ) -> None:
        self.draw = draw
        self.budget = budget
        self.returns_bool = returns_bool

    def return_expr(self, ints: frozenset[str], flags: frozenset[str]) -> str:
        return self.cond(ints, flags) if self.returns_bool else self.int_expr(ints, flags)

    def int_expr(self, ints: frozenset[str], flags: frozenset[str]) -> str:
        names = tuple(sorted(ints | set(FUNCTION_PARAMS)))
        return str(self.draw(fn_int_texts(2, names, tuple(sorted(flags)))))

    def cond(self, ints: frozenset[str], flags: frozenset[str], *, test: bool = False) -> str:
        names = tuple(sorted(ints | set(FUNCTION_PARAMS)))
        if test and self.draw(st.integers(0, 4)) == 0:  # truthiness of an int in an `if` test
            return self.int_expr(ints, flags)
        return str(self.draw(fn_cond_texts(2, names, tuple(sorted(flags)))))

    def block(
        self, indent: int, depth: int, ints: frozenset[str], flags: frozenset[str]
    ) -> tuple[list[str], frozenset[str], frozenset[str], bool]:
        """Return ``(lines, ints, flags, terminated)`` for a non-empty block."""
        pad = "    " * indent
        lines: list[str] = []
        length = self.draw(st.integers(1, 4))
        for _ in range(length):
            self.budget -= 1
            kinds = ["assign", "assign", "augment", "augment", "flag", "annotated", "tuple"]
            kinds += ["chain", "expression", "pass", "assert"]
            if depth < 2 and self.budget > 0:
                kinds += ["if", "if", "if", "partial"]
            kinds += ["return", "raise"] if depth > 0 else ["return"]
            kind = self.draw(st.sampled_from(kinds))
            if kind == "assign":
                target = self.draw(st.sampled_from(INT_LOCALS))
                lines.append(f"{pad}{target} = {self.int_expr(ints, flags)}")
                ints = ints | {target}
            elif kind == "partial":  # a local bound on one path only
                target = self.draw(st.sampled_from(INT_LOCALS))
                lines.append(f"{pad}if {self.cond(ints, flags, test=True)}:")
                lines.append(f"{pad}    {target} = {self.int_expr(ints, flags)}")
                ints = ints | {target}
            elif kind == "chain":
                first, second = self.draw(
                    st.lists(st.sampled_from(INT_LOCALS), min_size=2, max_size=2, unique=True)
                )
                lines.append(f"{pad}{first} = {second} = {self.int_expr(ints, flags)}")
                ints = ints | {first, second}
            elif kind == "expression":  # evaluated only for its exceptions
                lines.append(f"{pad}{self.int_expr(ints, flags)} // 1")
            elif kind == "augment":
                target = self.draw(st.sampled_from(sorted(ints | set(FUNCTION_PARAMS))))
                op = self.draw(st.sampled_from(["+=", "-=", "*=", "//=", "%="]))
                lines.append(f"{pad}{target} {op} {self.int_expr(ints, flags)}")
                if target not in FUNCTION_PARAMS:
                    ints = ints | {target}
            elif kind == "flag":
                target = self.draw(st.sampled_from(BOOL_LOCALS))
                lines.append(f"{pad}{target} = {self.cond(ints, flags)}")
                flags = flags | {target}
            elif kind == "annotated":
                target = self.draw(st.sampled_from(INT_LOCALS))
                lines.append(f"{pad}{target}: int = {self.int_expr(ints, flags)}")
                ints = ints | {target}
            elif kind == "tuple":
                first, second = self.draw(
                    st.lists(
                        st.sampled_from(INT_LOCALS + FUNCTION_PARAMS),
                        min_size=2,
                        max_size=2,
                        unique=True,
                    )
                )
                values = f"{self.int_expr(ints, flags)}, {self.int_expr(ints, flags)}"
                lines.append(f"{pad}{first}, {second} = {values}")
                ints = ints | ({first, second} - set(FUNCTION_PARAMS))
            elif kind == "pass":
                lines.append(f"{pad}pass")
            elif kind == "assert":
                lines.append(f"{pad}assert {self.cond(ints, flags, test=True)}")
            elif kind == "return":
                lines.append(f"{pad}return {self.return_expr(ints, flags)}")
                return self._dead_code(lines, pad), ints, flags, True
            elif kind == "raise":
                lines.append(f'{pad}raise ValueError("rejected")')
                return self._dead_code(lines, pad), ints, flags, True
            else:
                if_lines, ints, flags, terminated = self.if_statement(indent, depth, ints, flags)
                lines += if_lines
                if terminated:
                    return lines, ints, flags, True
        return lines, ints, flags, False

    def _dead_code(self, lines: list[str], pad: str) -> list[str]:
        """Sometimes add an unreachable statement (the translator must skip it)."""
        dead = self.draw(st.sampled_from([None, None, "x = a // 0", "return 12345", "pass"]))
        return lines if dead is None else [*lines, f"{pad}{dead}"]

    def if_statement(
        self, indent: int, depth: int, ints: frozenset[str], flags: frozenset[str]
    ) -> tuple[list[str], frozenset[str], frozenset[str], bool]:
        """``if``/``elif``/``else``; locals of branches that end in return/raise are dropped."""
        pad = "    " * indent
        lines: list[str] = []
        continuing: list[tuple[frozenset[str], frozenset[str]]] = []
        branches = self.draw(st.integers(1, 3))
        for index in range(branches):
            keyword = "if" if index == 0 else "elif"
            lines.append(f"{pad}{keyword} {self.cond(ints, flags, test=True)}:")
            body, body_ints, body_flags, done = self.block(indent + 1, depth + 1, ints, flags)
            lines += body
            if not done:
                continuing.append((body_ints, body_flags))
        if self.draw(st.booleans()):
            lines.append(f"{pad}else:")
            body, body_ints, body_flags, done = self.block(indent + 1, depth + 1, ints, flags)
            lines += body
            if not done:
                continuing.append((body_ints, body_flags))
        else:
            continuing.append((ints, flags))
        if not continuing:
            return lines, ints, flags, True
        merged_ints = frozenset().union(*(i for i, _ in continuing))
        merged_flags = frozenset().union(*(f for _, f in continuing))
        return lines, merged_ints, merged_flags, False


@st.composite
def loop_free_functions(draw: Callable[[st.SearchStrategy[Any]], Any]) -> str:
    """Source text of ``def f(a: int, b: int) -> int`` (or ``-> bool``) with a loop-free body."""
    returns_bool = draw(st.integers(0, 3)) == 0
    writer = _FunctionWriter(draw, budget=draw(st.integers(2, 8)), returns_bool=returns_bool)
    lines, ints, flags, terminated = writer.block(1, 0, frozenset(), frozenset())
    if not terminated and draw(st.integers(0, 9)) < 9:  # sometimes fall off the end
        lines.append(f"    return {writer.return_expr(ints, flags)}")
    params = ", ".join(f"{name}: int" for name in FUNCTION_PARAMS)
    return_type = "bool" if returns_bool else "int"
    return f"def f({params}) -> {return_type}:\n" + "\n".join(lines) + "\n"


def run_generated(source: str) -> Callable[..., Any]:
    namespace: dict[str, Any] = {}
    exec(compile(source, "<generated>", "exec"), namespace)
    function: Callable[..., Any] = namespace["f"]
    return function


def python_call(
    function: Callable[..., Any], args: Sequence[int], return_type: type
) -> tuple[bool, Any]:
    """``(True, value)`` if the call returns a ``return_type`` value; else ``(False, None)``."""
    try:
        value = function(*args)
    except Exception:  # ZeroDivisionError, UnboundLocalError, AssertionError, ValueError
        return False, None
    if type(value) is not return_type:  # e.g. None after falling off the end
        return False, None
    return True, value


FUNCTION_SYMBOLS = {name: z3.Int(name) for name in FUNCTION_PARAMS}


def assert_translation_matches_execution(source: str) -> None:
    fn = ast.parse(source).body[0]
    assert isinstance(fn, ast.FunctionDef)
    params = params_from_arguments(fn.args, function_name=fn.name)
    return_type = parse_annotation(fn.returns)
    translation = translate_function(fn, params, return_type, FUNCTION_SYMBOLS)
    assert translation.symbolic, f"{translation.reason}\n{source}"
    assert translation.returns is not None
    assert translation.value is not None
    function = run_generated(source)
    python_type = bool if return_type == BOOL else int
    for args in FUNCTION_GRID:
        pairs = [
            (FUNCTION_SYMBOLS[n], z3.IntVal(v)) for n, v in zip(FUNCTION_PARAMS, args, strict=True)
        ]
        ok, expected = python_call(function, args, python_type)
        returns = decide(close(translation.returns, pairs))
        context = f"f{args}\n{source}"
        assert returns == ok, f"returns normally: translation {returns}, Python {ok} for {context}"
        if ok:
            got = python_value(close(translation.value, pairs), return_type)
            assert got == expected, f"value: translation {got}, Python {expected} for {context}"


@settings(DIFFERENTIAL, max_examples=400)
@given(source=loop_free_functions())
def test_translate_function_agrees_with_running_random_loop_free_functions(source: str) -> None:
    assert_translation_matches_execution(source)


# -- (c) evaluator vs Python's own eval on the int fragment ------------------

INT_FRAGMENT_SCOPE = {"a": INT, "b": INT, "c": INT}
INT_FRAGMENT_ENVS = st.fixed_dictionaries(
    {
        name: st.one_of(st.integers(-6, 6), st.sampled_from([10**400, -(10**400)]))
        for name in INT_FRAGMENT_SCOPE
    }
)
PYTHON_HELPERS: dict[str, Any] = {
    # Plain Python functions: both arguments are evaluated first, as in the evaluator.
    "iff": lambda x, y: bool(x) == bool(y),
    "xor": lambda x, y: bool(x) != bool(y),
}


@functools.cache
def numeric_texts(depth: int) -> st.SearchStrategy[tuple[str, str]]:
    """``(text, type)`` over ``a``, ``b``, ``c`` with type ``"int"`` or ``"float"``.

    Floats come from ``/`` and ``float()``; ``**`` gets an ``int`` base only (float
    powers, which follow Python's ``**`` exactly, are covered in ``tests/test_parser.py``).
    """
    leaves = st.one_of(
        st.sampled_from(("a", "b", "c")).map(lambda name: (name, "int")),
        st.integers(-3, 10).map(lambda v: (str(v), "int")),
    )
    if depth == 0:
        return leaves
    n = numeric_texts(depth - 1)
    i = n.filter(lambda v: v[1] == "int")
    c = int_cond_texts(depth - 1)

    def join(op: str) -> Callable[[tuple[tuple[str, str], tuple[str, str]]], tuple[str, str]]:
        def build(v: tuple[tuple[str, str], tuple[str, str]]) -> tuple[str, str]:
            (left, lt), (right, rt) = v
            kind = "float" if op == "/" or "float" in (lt, rt) else "int"
            return f"({left} {op} {right})", kind

        return build

    return st.one_of(
        leaves,
        *(st.tuples(n, n).map(join(op)) for op in ("+", "-", "*", "/", "//", "%")),
        n.map(lambda v: (f"(-{v[0]})", v[1])),
        n.map(lambda v: (f"(+{v[0]})", v[1])),
        n.map(lambda v: (f"abs({v[0]})", v[1])),
        st.tuples(st.sampled_from(["min", "max"]), st.lists(n, min_size=2, max_size=3)).map(
            lambda v: (
                f"{v[0]}({', '.join(t for t, _ in v[1])})",
                "float" if any(k == "float" for _, k in v[1]) else "int",
            )
        ),
        st.tuples(n, c, n).map(
            lambda v: (
                f"({v[0][0]} if {v[1]} else {v[2][0]})",
                "float" if "float" in (v[0][1], v[2][1]) else "int",
            )
        ),
        st.tuples(i, st.integers(0, 3)).map(lambda v: (f"({v[0][0]} ** {v[1]})", "int")),
        n.map(lambda v: (f"int({v[0]})", "int")),
        n.map(lambda v: (f"float({v[0]})", "float")),
    )


@functools.cache
def int_cond_texts(depth: int) -> st.SearchStrategy[str]:
    """Condition text of the int fragment: comparisons, chains, ``and``/``or``/``not``, ``iff``/``xor``."""
    n = numeric_texts(depth).map(lambda v: v[0])
    cmp = st.sampled_from(COMPARISONS)
    leaves = st.one_of(
        st.sampled_from(("True", "False")),
        st.tuples(n, cmp, n).map(lambda v: f"({v[0]} {v[1]} {v[2]})"),
        st.tuples(n, cmp, n, cmp, n).map(lambda v: f"({v[0]} {v[1]} {v[2]} {v[3]} {v[4]})"),
        n,  # truthiness
    )
    if depth == 0:
        return leaves
    c = int_cond_texts(depth - 1)
    return st.one_of(
        leaves,
        _join("(not {})", c),
        st.tuples(st.sampled_from(["and", "or"]), st.lists(c, min_size=2, max_size=3)).map(
            lambda v: "(" + f" {v[0]} ".join(v[1]) + ")"
        ),
        st.tuples(st.sampled_from(["iff", "xor"]), c, c).map(lambda v: f"{v[0]}({v[1]}, {v[2]})"),
        _join("bool({})", n),
    )


INT_FRAGMENT_TEXTS = st.one_of(
    numeric_texts(3).map(lambda v: (v[0], False)),
    int_cond_texts(3).map(lambda text: (text, True)),
)


def python_eval(text: str, env: Mapping[str, Any]) -> tuple[bool, Any]:
    """Python's own result for ``text``: ``(True, value)`` or ``(False, None)`` if it raises."""
    try:
        return True, eval(text, {"__builtins__": __builtins__, **PYTHON_HELPERS}, dict(env))
    except (ArithmeticError, ValueError, TypeError, LookupError):
        return False, None


def assert_evaluator_matches_python(text: str, as_condition: bool, env: Mapping[str, Any]) -> None:
    expr = parse_expression(text, INT_FRAGMENT_SCOPE, as_condition=as_condition)
    ok, value = evaluator_outcome(expr, env)
    expected_ok, expected = python_eval(text, env)
    context = f"{text!r} on {dict(env)}"
    assert ok == expected_ok, f"raises: evaluator {not ok}, Python {not expected_ok} for {context}"
    if ok:
        if as_condition:
            expected = bool(expected)
        assert type(value) is type(expected), f"{context}: {value!r} vs {expected!r}"
        assert value == expected, f"{context}: evaluator {value!r}, Python {expected!r}"


@settings(DIFFERENTIAL, max_examples=3000)
@given(typed=INT_FRAGMENT_TEXTS, env=INT_FRAGMENT_ENVS)
def test_evaluator_agrees_with_python_eval_on_the_int_fragment(
    typed: tuple[str, bool], env: dict[str, int]
) -> None:
    text, as_condition = typed
    assert_evaluator_matches_python(text, as_condition, env)


# ---------------------------------------------------------------------------
# Regressions for the bugs fixed in ir/parser.py and ir/z3_encoder.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["float(a if p else 0.5)", "float(max(a, 0.5))"])
def test_float_of_a_mixed_int_float_expression_converts_the_int(text: str) -> None:
    """Found by (c): ``float(e)`` was dropped for any float-typed ``e``.

    A conditional or ``min``/``max`` with an ``int`` and a ``float`` operand is typed
    ``float`` but yields the native ``int`` operand, so dropping ``float()`` changed
    the value's type and precision and hid Python's ``OverflowError``.
    """
    expr = parse_expression(text, {"a": INT, "p": BOOL}, as_condition=False)
    big = 2**53 + 1
    value = evaluate(expr, {"a": big, "p": True})
    assert type(value) is float
    assert value == float(big)
    assert value != big
    with pytest.raises(EvaluationError):
        evaluate(expr, {"a": 10**400, "p": True})
    assert_evaluator_matches_python(text.replace("p", "a > 0"), False, {"a": big, "b": 0, "c": 0})


def test_power_zero_keeps_the_definedness_of_its_base() -> None:
    """Found by (c): ``e ** 0`` was desugared to ``1``, dropping ``e``.

    Python evaluates the base first, so ``(a // a) ** 0`` raises for ``a == 0``;
    the evaluator and the encoder must both say "undefined" there.
    """
    text = "(a // a) ** 0 == 1"
    assert_evaluator_matches_python(text, True, {"a": 0, "b": 0, "c": 0})
    assert_evaluator_matches_python(text, True, {"a": 5, "b": 0, "c": 0})
    expr = parse_expression(text, {"a": INT})
    defined = encode_expr(expr, {"a": FUNCTION_SYMBOLS["a"]}).defined
    assert check([z3.Not(defined), FUNCTION_SYMBOLS["a"] != 0], CONFIG).status is SolverStatus.UNSAT
    assert check([z3.Not(defined)], CONFIG).status is SolverStatus.SAT
    float_power = parse_expression("x ** 0", {"x": REAL}, as_condition=False)
    for value in (0.0, 2.5, -1e300):
        assert evaluate(float_power, {"x": value}) == value**0


@pytest.mark.parametrize("power", ["x ** 0", "(x ** 0) * 2 - 1", "1 if a > 5 else x ** 0"])
def test_power_zero_of_a_possibly_unbound_local_still_reads_it(power: str) -> None:
    """Found by (b): ``x ** 0`` became ``1`` and lost the read of ``x``.

    When ``x`` is bound on some paths only, Python raises ``UnboundLocalError`` on
    the others, so the translation must not return normally there.
    """
    assert_translation_matches_execution(
        f"def f(a: int, b: int) -> int:\n    if a > 0:\n        x = a\n    return {power}\n"
    )


@pytest.mark.parametrize("terms", [600, 5000])
def test_overly_long_expression_is_unsupported_not_a_crash(terms: int) -> None:
    """A recursion overflow while parsing surfaces as a structured error.

    Reported by the evaluator agent: a sum of a few hundred terms (valid Python)
    escaped as a bare ``RecursionError``, which would abort a whole audit.  With
    5000 terms Python's own ``ast.parse`` overflows; with 600 the IR translation does.
    """
    text = " + ".join(["a"] * terms)
    with pytest.raises(UnsupportedExpressionError, match="too deeply nested"):
        parse_expression(text, {"a": INT}, as_condition=False)


def test_overly_long_expression_in_a_function_body_is_not_symbolic() -> None:
    text = " + ".join(["a"] * 600)
    fn = ast.parse(f"def f(a: int, b: int) -> int:\n    return {text}\n").body[0]
    assert isinstance(fn, ast.FunctionDef)
    params = params_from_arguments(fn.args, function_name="f")
    translation = translate_function(fn, params, INT, FUNCTION_SYMBOLS)
    assert not translation.symbolic
    assert translation.reason == "line 2: expression is too deeply nested to analyse"
