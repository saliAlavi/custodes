"""Tests for the SMT-LIB2 spec adapter (:mod:`custodes.adapters.smtlib_adapter`).

Covered: the convention of ARCHITECTURE.md §4.4 (blocks, parameters in
declaration order, ``result`` sort as return type, ``pre_``/``post_`` names,
classification of unnamed assertions, domain bounds, non-determinism, ignored
commands); semantic equality of the SMT-LIB2 ``withdraw`` with the Python
``withdraw`` of SPECS.md §4 (proved with real Z3 queries); ``define-fun``
macro expansion, checked against Z3's own reading of the same text (Z3 expands
helpers with de Bruijn indices, so it is a capture-free oracle) including
nested helpers, shadowing and capture avoidance, the ``to_real`` / ``to_int``
conversions Z3 applies to helper arguments of the other numeric sort, and
``:named`` abbreviations; the load-time guard that every clause is Z3's
reading of its assertion; ``push``/``pop`` level counts (one snapshot per
``push``); the s-expression reader
(comments, ``""`` escapes, quoted symbols, line tracking); errors with correct
lines; per-block error collection; the registry and fixture files on disk.
"""

from __future__ import annotations

import textwrap
import tracemalloc
from dataclasses import dataclass
from pathlib import Path

import pytest
import z3
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from custodes.adapters import smtlib_adapter
from custodes.adapters.base import ADAPTER_REGISTRY, SpecAdapter, adapter_for, load_path
from custodes.adapters.python_adapter import load_python_source
from custodes.adapters.smtlib_adapter import (
    MAX_CLAUSE_LENGTH,
    MAX_EXPANSION_STEPS,
    MAX_NESTING_DEPTH,
    SmtLibAdapter,
    load_smtlib_source,
)
from custodes.config import AuditConfig
from custodes.engines.equivalence import check_equivalence
from custodes.engines.vacuity import audit_vacuity
from custodes.errors import AdapterError, SpecParseError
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
from custodes.ir.z3_encoder import SpecEncoding, encode_spec
from custodes.reporting.models import EquivalenceStatus, FindingKind, SolverStatus
from custodes.solver import check, model_values, string_val

FIXTURES = Path(__file__).parent / "fixtures"
CONFIG = AuditConfig(timeout_ms=20_000)
ORIGIN = "specs/bank.smt2"


def smt(text: str) -> str:
    """Dedent a fixture source and drop the leading newline."""
    return textwrap.dedent(text).lstrip("\n")


def line_of(source: str, needle: str, occurrence: int = 1) -> int:
    """1-based line of the ``occurrence``-th line of ``source`` containing ``needle``."""
    seen = 0
    for number, line in enumerate(source.splitlines(), start=1):
        if needle in line:
            seen += 1
            if seen == occurrence:
                return number
    raise AssertionError(f"{needle!r} not found")


def load(
    source: str, origin: str | None = ORIGIN
) -> tuple[list[FunctionUnit], list[SpecParseError]]:
    result = SmtLibAdapter().load_source(source, origin=origin)
    return result.units, result.errors


def only_unit(source: str, origin: str | None = ORIGIN) -> FunctionUnit:
    units, errors = load(source, origin)
    assert errors == []
    assert len(units) == 1
    return units[0]


def only_error(source: str, origin: str | None = ORIGIN) -> SpecParseError:
    units, errors = load(source, origin)
    assert units == []
    assert len(errors) == 1, errors
    return errors[0]


def sources(unit: FunctionUnit) -> tuple[list[str], list[str]]:
    return (
        [c.source for c in unit.spec.preconditions],
        [c.source for c in unit.spec.postconditions],
    )


def prove(formula: z3.BoolRef) -> None:
    """Assert that ``formula`` is valid (a real Z3 query; UNKNOWN fails the test)."""
    outcome = check([z3.Not(formula)], CONFIG)
    assert outcome.status is SolverStatus.UNSAT, f"not valid: {formula}\nmodel: {outcome.model}"


def clause_terms(unit: FunctionUnit) -> list[z3.BoolRef]:
    """The encoded clauses of ``unit`` in source order, over unprefixed symbols."""
    encoding = encode_spec(unit.spec)
    pairs = [
        *zip(unit.spec.preconditions, encoding.pre, strict=True),
        *zip(unit.spec.postconditions, encoding.post, strict=True),
    ]
    ordered = sorted(pairs, key=lambda pair: pair[0].location.line if pair[0].location else 0)
    return [encoded.value for _, encoded in ordered]


def z3_reading(source: str, mine: list[z3.BoolRef]) -> tuple[list[z3.ExprRef], list[z3.ExprRef]]:
    """Z3's own reading of the assertions of ``source``, and ``mine`` beside it.

    Z3 parses in a private context and ``mine`` (the adapter's clauses, built in the
    main context) is translated into it.  Parsing in the main context would leave the
    ``define-fun`` helpers and ``:named`` names of ``source`` there, and every later
    query of the test session would carry them (ADR 0019).
    """
    context = z3.Context()
    reference = list(z3.parse_smt2_string(source, ctx=context))
    return reference, [term.translate(context) for term in mine]


def alpha_normal(term: z3.ExprRef, depth: int = 0) -> z3.ExprRef:
    """``term`` with every bound variable renamed canonically (by nesting depth and position).

    Two alpha-equivalent formulas become the same Z3 AST, so the oracle does not
    depend on Z3 proving equivalences between quantified formulas (such queries
    are often UNKNOWN).
    """
    if z3.is_quantifier(term):
        names = [z3.Const(f"bound!{depth}!{k}", term.var_sort(k)) for k in range(term.num_vars())]
        body = alpha_normal(z3.substitute_vars(term.body(), *reversed(names)), depth + 1)
        if term.is_forall():
            return z3.ForAll(names, body)
        if term.is_exists():
            return z3.Exists(names, body)
        return z3.Lambda(names, body)
    if z3.is_app(term) and term.num_args() > 0:
        return term.decl()(*[alpha_normal(child, depth) for child in term.children()])
    return term


def assert_matches_z3(source: str) -> FunctionUnit:
    """Load a one-block ``source`` and prove each expanded clause equal to Z3's reading.

    Z3 parses the original text (declarations, ``define-fun`` and all), so its
    assertions are over the same constants as the unprefixed encoding.
    """
    unit = only_unit(source)
    reference, mine = z3_reading(source, clause_terms(unit))
    assert len(reference) == len(mine)
    for expected, actual in zip(reference, mine, strict=True):
        if not z3.eq(alpha_normal(expected), alpha_normal(actual)):
            prove(expected == actual)
    return unit


SMT_WITHDRAW = smt(
    """
    ; withdraw from SPECS.md section 4
    (set-logic ALL)
    (set-info :custodes-function "withdraw")     ; starts a new function block
    (declare-const balance Int)                  ; parameters
    (declare-const amount Int)
    (declare-const result Int)                   ; return value
    (assert (! (>= balance 0) :named pre_balance_nonneg))
    (assert (! (> amount 0) :named pre_amount_pos))
    (assert (! (>= result 0) :named post_nonneg))
    (assert (! (=> (<= amount balance) (= result (- balance amount))) :named post_debit))
    (assert (! (=> (> amount balance) (= result balance)) :named post_refuse))
    (set-info :custodes-domain-bounds "balance 0 1000")
    (check-sat)
    """
)

PY_WITHDRAW = smt(
    """
    from custodes import ensures, requires


    @requires("balance >= 0")
    @requires("amount > 0")
    @ensures("result >= 0")
    @ensures("implies(amount <= balance, result == balance - amount)")
    @ensures("implies(amount > balance, result == balance)")
    def withdraw(balance: int, amount: int) -> int:
        if amount <= balance:
            return balance - amount
        return balance
    """
)


# ---------------------------------------------------------------------------
# The convention, on the withdraw example
# ---------------------------------------------------------------------------


def test_withdraw_reads_signature_clauses_labels_and_locations() -> None:
    unit = only_unit(SMT_WITHDRAW)
    spec = unit.spec
    assert unit.implementation is None
    assert spec.name == "withdraw"
    assert spec.params == [Param(name="balance", type=INT), Param(name="amount", type=INT)]
    assert spec.return_type == INT
    assert spec.location == SourceSpan(
        path=ORIGIN, line=line_of(SMT_WITHDRAW, "set-info :custodes-function")
    )
    assert spec.meta == SpecMeta(domain_bounds={"balance": (0, 1000)})
    assert spec.preconditions == [
        Clause(
            kind=ClauseKind.REQUIRES,
            source="(>= balance 0)",
            language=ClauseLanguage.SMTLIB,
            label="pre_balance_nonneg",
            location=SourceSpan(path=ORIGIN, line=line_of(SMT_WITHDRAW, "pre_balance_nonneg")),
        ),
        Clause(
            kind=ClauseKind.REQUIRES,
            source="(> amount 0)",
            language=ClauseLanguage.SMTLIB,
            label="pre_amount_pos",
            location=SourceSpan(path=ORIGIN, line=line_of(SMT_WITHDRAW, "pre_amount_pos")),
        ),
    ]
    assert [(c.kind, c.label, c.source) for c in spec.postconditions] == [
        (ClauseKind.ENSURES, "post_nonneg", "(>= result 0)"),
        (
            ClauseKind.ENSURES,
            "post_debit",
            "(=> (<= amount balance) (= result (- balance amount)))",
        ),
        (ClauseKind.ENSURES, "post_refuse", "(=> (> amount balance) (= result balance))"),
    ]
    assert all(c.expr is None and c.language is ClauseLanguage.SMTLIB for c in spec.postconditions)
    assert [c.location.line for c in spec.postconditions if c.location] == [
        line_of(SMT_WITHDRAW, name) for name in ("post_nonneg", "post_debit", "post_refuse")
    ]


def _shared_encodings(a: SpecIR, b: SpecIR) -> tuple[SpecEncoding, SpecEncoding]:
    first = encode_spec(a, prefix="a_")
    return first, encode_spec(b, prefix="b_", inputs=first.inputs)


def test_withdraw_in_smtlib_is_equivalent_to_the_python_withdraw_spec() -> None:
    (smt_unit,) = load_smtlib_source(SMT_WITHDRAW, origin="withdraw.smt2")
    (py_unit,) = load_python_source(PY_WITHDRAW, origin="withdraw.py")
    assert smt_unit.spec.params == py_unit.spec.params
    assert smt_unit.spec.return_type == py_unit.spec.return_type
    py, sm = _shared_encodings(py_unit.spec, smt_unit.spec)
    r = py.fresh_result("r")
    prove(py.precondition() == sm.precondition())
    prove(py.postcondition(r) == sm.postcondition(r))
    for j in range(3):  # clause by clause, too
        prove(py.post_holds(j, r) == sm.post_holds(j, r))


def test_the_equivalence_check_has_teeth_a_weaker_smtlib_withdraw_differs() -> None:
    weaker = SMT_WITHDRAW.replace(
        "(assert (! (=> (> amount balance) (= result balance)) :named post_refuse))\n", ""
    )
    (smt_unit,) = load_smtlib_source(weaker)
    (py_unit,) = load_python_source(PY_WITHDRAW)
    py, sm = _shared_encodings(py_unit.spec, smt_unit.spec)
    r = py.fresh_result("r")
    outcome = check(
        [py.precondition(), sm.precondition(), z3.Not(py.postcondition(r) == sm.postcondition(r))],
        CONFIG,
    )
    assert outcome.status is SolverStatus.SAT
    assert outcome.model is not None
    values = model_values(outcome.model, {**py.inputs, "r": r})
    assert isinstance(values["amount"], int)
    assert isinstance(values["balance"], int)
    assert values["amount"] > values["balance"]  # only the refusal case is unconstrained


def test_encoding_with_a_prefix_uses_parameter_names_in_clause_sources() -> None:
    unit = only_unit(SMT_WITHDRAW)
    encoding = encode_spec(unit.spec, prefix="a_")
    assert {str(s) for s in encoding.inputs.values()} == {"a_balance", "a_amount"}
    b, a = encoding.inputs["balance"], encoding.inputs["amount"]
    prove(encoding.precondition() == z3.And(b >= 0, a > 0))
    prove(z3.Implies(encoding.precondition(), encoding.postcondition(z3.If(a <= b, b - a, b))))
    assert encoding.domain is not None
    prove(encoding.domain == z3.And(b >= 0, b <= 1000))


def test_unnamed_assertions_are_preconditions_unless_result_occurs_free() -> None:
    unit = only_unit(
        smt(
            """
            (declare-const x Int)
            (declare-const result Int)
            (assert (> x 0))
            (assert (> result x))
            (assert (forall ((result Int)) (=> (> result x) (> result 0))))
            (assert (exists ((y Int)) (= result (* 2 y))))
            """
        )
    )
    assert sources(unit) == (
        ["(> x 0)", "(forall ((result Int)) (=> (> result x) (> result 0)))"],
        ["(> result x)", "(exists ((y Int)) (= result (* 2 y)))"],
    )
    assert all(c.label is None for c in [*unit.spec.preconditions, *unit.spec.postconditions])


def test_name_prefixes_decide_the_kind_and_other_names_are_labels() -> None:
    unit = only_unit(
        smt(
            """
            (declare-const x Int)
            (declare-const result Int)
            (assert (! (> x 0) :named requires_positive))
            (assert (! (< x 100) :named post_input_small))
            (assert (! (>= result x) :named ensures_upper))
            (assert (! (< x 50) :named sanity))
            (assert (! (<= result 200) :named bound))
            """
        )
    )
    spec = unit.spec
    assert [(c.label, c.kind) for c in spec.preconditions] == [
        ("requires_positive", ClauseKind.REQUIRES),
        ("sanity", ClauseKind.REQUIRES),
    ]
    assert [(c.label, c.kind) for c in spec.postconditions] == [
        ("post_input_small", ClauseKind.ENSURES),
        ("ensures_upper", ClauseKind.ENSURES),
        ("bound", ClauseKind.ENSURES),
    ]


def test_quoted_names_are_labels_and_the_top_level_annotation_is_dropped() -> None:
    unit = only_unit(
        smt(
            """
            (declare-const x Int)
            (declare-const result Int)
            (assert (! (> x 0) :named |requires positive|))
            (assert (! (= result x) :named |ensures same|))
            """
        )
    )
    assert sources(unit) == (["(> x 0)"], ["(= result x)"])
    assert [c.label for c in unit.spec.preconditions] == ["requires positive"]
    assert [c.label for c in unit.spec.postconditions] == ["ensures same"]


def test_other_top_level_attributes_are_rejected_by_z3_at_their_line() -> None:
    source = smt(
        """
        (declare-const x Int)
        (declare-const result Int)
        (assert (! (> x 0) :weight 3))
        """
    )
    error = only_error(source)
    assert error.line == 3
    assert "not in the scope of a quantifier" in str(error)


def test_precondition_name_mentioning_result_is_an_error_at_its_line() -> None:
    source = smt(
        """
        (set-info :custodes-function "f")
        (declare-const x Int)
        (declare-const result Int)
        (assert (! (> x 0) :named pre_ok))
        (assert (! (> result x) :named pre_bad))
        """
    )
    error = only_error(source)
    assert error.line == line_of(source, "pre_bad")
    assert error.path == ORIGIN
    assert "`f`" in str(error)
    assert "pre_bad" in str(error)
    assert "result" in str(error)


def test_precondition_name_may_bind_result_in_a_quantifier() -> None:
    unit = only_unit(
        smt(
            """
            (declare-const x Int)
            (declare-const result Int)
            (assert (! (exists ((result Int)) (= x (* 2 result))) :named pre_even))
            """
        )
    )
    assert [c.label for c in unit.spec.preconditions] == ["pre_even"]


def test_spec_without_clauses_and_without_parameters_loads() -> None:
    unit = only_unit("(declare-const result Bool)\n", origin="flag.smt2")
    assert unit.spec == SpecIR(
        name="flag",
        params=[],
        return_type=BOOL,
        location=SourceSpan(path="flag.smt2", line=1),
    )


# ---------------------------------------------------------------------------
# Sorts
# ---------------------------------------------------------------------------

SORTS: list[tuple[str, TypeInfo]] = [
    ("Int", INT),
    ("Real", REAL),
    ("Bool", BOOL),
    ("String", STR),
    ("(Seq Int)", seq_of(INT)),
    ("(Seq Real)", seq_of(REAL)),
    ("(Seq Bool)", seq_of(BOOL)),
    ("(Seq String)", seq_of(STR)),
]


@pytest.mark.parametrize(("sort", "expected"), SORTS, ids=[s for s, _ in SORTS])
def test_supported_sorts_map_to_types_for_parameters_and_result(
    sort: str, expected: TypeInfo
) -> None:
    unit = only_unit(
        smt(
            f"""
            (declare-const v {sort})
            (declare-fun w () {sort})
            (declare-const result {sort})
            (assert (distinct v w))
            (assert (= result v))
            """
        )
    )
    assert unit.spec.params == [Param(name="v", type=expected), Param(name="w", type=expected)]
    assert unit.spec.return_type == expected
    encoding = encode_spec(unit.spec)
    prove(encoding.postcondition(encoding.inputs["v"]))


def test_declare_const_and_nullary_declare_fun_keep_declaration_order() -> None:
    unit = only_unit(
        smt(
            """
            (declare-fun c () Bool)
            (declare-const a Int)
            (declare-const result Real)
            (declare-fun b () (Seq Real))
            (assert (=> c (> a 0)))
            (assert (= result (seq.len b)))
            """
        )
    )
    assert [p.name for p in unit.spec.params] == ["c", "a", "b"]
    assert unit.spec.return_type == REAL
    assert unit.spec.uses_real_abstraction


def test_real_bool_string_and_sequence_clauses_encode_with_z3_semantics() -> None:
    unit = only_unit(
        smt(
            """
            (declare-const x Real)
            (declare-const ok Bool)
            (declare-const s String)
            (declare-const xs (Seq Int))
            (declare-const result String)
            (assert (and ok (> x 0.5) (> (seq.len xs) 1)))
            (assert (= result (str.++ s (str.from_int (seq.nth xs 1)))))
            """
        )
    )
    encoding = encode_spec(unit.spec)
    inputs = encoding.inputs
    prove(
        encoding.precondition()
        == z3.And(inputs["ok"], inputs["x"] > z3.RealVal("1/2"), z3.Length(inputs["xs"]) > 1)
    )
    expected = z3.Concat(inputs["s"], z3.IntToStr(inputs["xs"][1]))
    prove(encoding.postcondition(expected))


@pytest.mark.parametrize(
    ("sort", "shown"),
    [
        ("(Array Int Int)", "(Array Int Int)"),
        ("(_ BitVec 8)", "(_ BitVec 8)"),
        ("(Seq (Seq Int))", "(Seq (Seq Int))"),
        ("RegLan", "RegLan"),
        ("Float64", "Float64"),
        ("(Seq Int Int)", "(Seq Int Int)"),
    ],
)
def test_unsupported_sort_is_an_error_at_the_sort_line(sort: str, shown: str) -> None:
    source = smt(
        f"""
        (set-info :custodes-function "f")
        (declare-const x Int)
        (declare-const y
           {sort})
        (declare-const result Int)
        """
    )
    error = only_error(source)
    assert error.line == line_of(source, sort)
    assert f"`{shown}`" in str(error)
    assert "unsupported sort" in str(error)


def test_unsupported_result_sort_is_an_error() -> None:
    source = "(declare-const x Int)\n(declare-const result (Array Int Bool))\n"
    error = only_error(source)
    assert error.line == 2


# ---------------------------------------------------------------------------
# Blocks
# ---------------------------------------------------------------------------

THREE_BLOCKS = smt(
    """
    (set-info :custodes-function "inc")
    (declare-const x Int)
    (declare-const result Int)
    (assert (= result (+ x 1)))

    (set-info :custodes-function "dec")
    (declare-const x Int)          ; the same name again: blocks are independent
    (declare-const result Int)
    (assert (= result (- x 1)))

    (set-info :custodes-function neg)   ; a symbol works as a name, too
    (declare-const b Bool)
    (declare-const result Bool)
    (assert (= result (not b)))
    """
)


def test_multiple_blocks_per_file_load_in_source_order() -> None:
    units, errors = load(THREE_BLOCKS)
    assert errors == []
    assert [u.spec.name for u in units] == ["inc", "dec", "neg"]
    assert [u.spec.params for u in units] == [
        [Param(name="x", type=INT)],
        [Param(name="x", type=INT)],
        [Param(name="b", type=BOOL)],
    ]
    assert [sources(u) for u in units] == [
        ([], ["(= result (+ x 1))"]),
        ([], ["(= result (- x 1))"]),
        ([], ["(= result (not b))"]),
    ]
    assert [u.spec.location for u in units] == [
        SourceSpan(path=ORIGIN, line=line_of(THREE_BLOCKS, "set-info", k)) for k in (1, 2, 3)
    ]


def test_an_error_in_one_block_does_not_stop_the_others() -> None:
    broken = THREE_BLOCKS.replace("(assert (= result (- x 1)))", "(assert (= result (- y 1)))")
    units, errors = load(broken)
    assert [u.spec.name for u in units] == ["inc", "neg"]
    (error,) = errors
    assert error.line == line_of(broken, "(- y 1)")
    assert "`dec`" in str(error)
    assert "unknown constant y" in str(error)


def test_errors_of_several_blocks_are_all_reported_in_order() -> None:
    source = smt(
        """
        (set-info :custodes-function "a")
        (declare-const x Int)

        (set-info :custodes-function "b")
        (declare-const result Int)
        (assert (> result 0))

        (set-info :custodes-function "c")
        (declare-const result Int)
        (frobnicate)
        """
    )
    units, errors = load(source)
    assert [u.spec.name for u in units] == ["b"]
    assert [(e.line, e.path) for e in errors] == [
        (line_of(source, '"a"'), ORIGIN),
        (line_of(source, "frobnicate"), ORIGIN),
    ]
    assert "result" in str(errors[0])
    assert "unknown SMT-LIB2 command `frobnicate`" in str(errors[1])


def test_a_function_defined_twice_is_an_error_for_the_second_block() -> None:
    source = THREE_BLOCKS.replace('"dec"', '"inc"')
    units, errors = load(source)
    assert [u.spec.name for u in units] == ["inc", "neg"]
    (error,) = errors
    assert error.line == line_of(source, "set-info", 2)
    assert f"already defined at line {line_of(source, 'set-info')}" in str(error)


@pytest.mark.parametrize(
    "marker",
    [
        "(set-info :custodes-function)",
        '(set-info :custodes-function "")',
        '(set-info :custodes-function "   ")',
        "(set-info :custodes-function 42)",
        "(set-info :custodes-function (f))",
        '(set-info :custodes-function "f" "g")',
    ],
)
def test_a_marker_without_a_valid_name_fails_its_block_only(marker: str) -> None:
    source = smt(
        f"""
        {marker}
        (declare-const result Int)

        (set-info :custodes-function "good")
        (declare-const result Int)
        """
    )
    units, errors = load(source)
    assert [u.spec.name for u in units] == ["good"]
    (error,) = errors
    assert error.line == 1
    assert "non-empty function name" in str(error)


def test_a_block_without_result_is_an_error_at_the_marker_line() -> None:
    source = smt(
        """
        ; comment

        (set-info :custodes-function "f")
        (declare-const x Int)
        (assert (> x 0))
        """
    )
    error = only_error(source)
    assert error.line == 3
    assert "`f`" in str(error)
    assert "(declare-const result <sort>)" in str(error)


def test_a_file_without_marker_is_one_block_named_after_the_file_stem() -> None:
    source = "(declare-const x Int)\n(declare-const result Int)\n(assert (> result x))\n"
    assert only_unit(source, origin="dir/inc_spec.smt2").spec.name == "inc_spec"
    assert only_unit(source, origin=None).spec.name == "spec"
    unit = only_unit(source, origin=None)
    assert unit.spec.location == SourceSpan(path=None, line=1)
    assert unit.spec.postconditions[0].location == SourceSpan(path=None, line=3)


def test_files_without_any_spec_content_yield_nothing() -> None:
    assert load("") == ([], [])
    assert load("; only a comment\n\n") == ([], [])
    assert load("(set-logic ALL)\n(set-option :produce-models true)\n(check-sat)\n(exit)\n") == (
        [],
        [],
    )
    assert load("(set-info :status sat)\n(set-info :source |a source|)\n") == ([], [])


def test_a_marker_less_file_with_only_helpers_still_needs_result() -> None:
    error = only_error("(define-fun one () Int 1)\n")
    assert error.line == 1
    assert "result" in str(error)


def test_helpers_before_the_first_marker_are_shared_by_all_blocks() -> None:
    source = smt(
        """
        (set-logic ALL)
        (define-fun sq ((v Int)) Int (* v v))
        (define-fun nonneg ((v Int)) Bool (>= v 0))

        (set-info :custodes-function "square")
        (declare-const x Int)
        (declare-const result Int)
        (assert (and (= result (sq x)) (nonneg result)))

        (set-info :custodes-function "sum_squares")
        (declare-const a Int)
        (declare-const b Int)
        (declare-const result Int)
        (assert (= result (+ (sq a) (sq b))))
        """
    )
    units, errors = load(source)
    assert errors == []
    assert [sources(u)[1] for u in units] == [
        ["(and (= result (* x x)) (>= result 0))"],
        ["(= result (+ (* a a) (* b b)))"],
    ]


def test_declarations_before_the_first_marker_are_file_errors_and_blocks_still_load() -> None:
    source = smt(
        """
        (declare-const stray Int)
        (assert (> stray 0))
        (set-info :custodes-domain-bounds "stray 0 1")
        (define-fun uses_global () Bool (> stray 0))

        (set-info :custodes-function "f")
        (declare-const result Int)
        (assert (= result 1))
        """
    )
    units, errors = load(source)
    assert [u.spec.name for u in units] == ["f"]
    assert [e.line for e in errors] == [1, 2, 3, 4]
    assert "must follow `(set-info :custodes-function ...)`" in str(errors[0])
    assert "unknown constant stray" in str(errors[3])


def test_a_shared_helper_that_fails_is_not_available_to_blocks() -> None:
    source = smt(
        """
        (define-fun broken ((v Int)) Bool (+ v 1))
        (set-info :custodes-function "f")
        (declare-const result Int)
        (assert (broken result))
        """
    )
    units, errors = load(source)
    assert units == []
    assert [e.line for e in errors] == [1, 4]
    assert "sort mismatch" in str(errors[0])
    assert "`f`" in str(errors[1])
    assert "broken" in str(errors[1])


# ---------------------------------------------------------------------------
# define-fun expansion
# ---------------------------------------------------------------------------


def test_define_fun_is_inlined_into_a_self_contained_clause() -> None:
    unit = assert_matches_z3(
        smt(
            """
            (declare-const x Int)
            (declare-const result Int)
            (define-fun inc ((v Int)) Int (+ v 1))
            (assert (> x 0))
            (assert (= result (inc x)))
            """
        )
    )
    assert sources(unit) == (["(> x 0)"], ["(= result (+ x 1))"])


def test_nested_helper_calls_and_helpers_calling_helpers_are_inlined() -> None:
    unit = assert_matches_z3(
        smt(
            """
            (declare-const x Int)
            (declare-const y Int)
            (declare-const result Int)
            (define-fun inc ((v Int)) Int (+ v 1))
            (define-fun twice ((v Int)) Int (inc (inc v)))
            (define-fun add ((a Int) (b Int)) Int (+ a b))
            (assert (= result (add (twice x) (inc (add y 2)))))
            """
        )
    )
    assert sources(unit)[1] == ["(= result (+ (+ (+ x 1) 1) (+ (+ y 2) 1)))"]


def test_helper_bodies_may_mention_parameters_and_result() -> None:
    unit = assert_matches_z3(
        smt(
            """
            (declare-const lo Int)
            (declare-const hi Int)
            (declare-const result Int)
            (define-fun in_range ((v Int)) Bool (and (<= lo v) (<= v hi)))
            (define-fun ok () Bool (in_range result))
            (assert (<= lo hi))
            (assert ok)
            """
        )
    )
    assert sources(unit) == (["(<= lo hi)"], ["(and (<= lo result) (<= result hi))"])
    assert unit.spec.postconditions[0].kind is ClauseKind.ENSURES  # result comes from the helper


def test_nullary_helpers_and_define_const_are_constants() -> None:
    unit = assert_matches_z3(
        smt(
            """
            (declare-const x Int)
            (declare-const result Int)
            (define-fun limit () Int 100)
            (define-const half Int (div limit 2))
            (assert (< x limit))
            (assert (<= result half))
            """
        )
    )
    assert sources(unit) == (["(< x 100)"], ["(<= result (div 100 2))"])


def test_binders_in_a_helper_body_shadow_its_parameters() -> None:
    unit = assert_matches_z3(
        smt(
            """
            (declare-const x Int)
            (declare-const xs (Seq Int))
            (declare-const result Int)
            (define-fun f ((v Int)) Bool (and (> v 0) (let ((v (+ v 1))) (> v 1))))
            (define-fun g ((v Int)) Bool (forall ((v Int)) (=> (> v 0) (>= (* v v) v))))
            (define-fun h ((v Int)) Bool (exists ((v Int)) (and (<= 0 v) (< v (seq.len xs)))))
            (define-fun k ((v Int)) Bool (let ((w v) (v 7)) (< w v)))
            (assert (f x))
            (assert (g x))
            (assert (h x))
            (assert (k x))
            (assert (= result x))
            """
        )
    )
    assert sources(unit)[0] == [
        "(and (> x 0) (let ((v (+ x 1))) (> v 1)))",
        "(forall ((v Int)) (=> (> v 0) (>= (* v v) v)))",
        "(exists ((v Int)) (and (<= 0 v) (< v (seq.len xs))))",
        "(let ((w x) (v 7)) (< w v))",
    ]


def test_a_helper_binder_is_renamed_instead_of_capturing_an_argument() -> None:
    unit = assert_matches_z3(
        smt(
            """
            (declare-const xs (Seq Int))
            (declare-const i Int)
            (declare-const result Int)
            (define-fun positive_before ((m Int)) Bool
              (forall ((i Int)) (=> (and (<= 0 i) (< i m)) (> (seq.nth xs i) 0))))
            (assert (positive_before i))
            (assert (forall ((i Int)) (=> (> i 0) (positive_before (- i 1)))))
            (assert (= result i))
            """
        )
    )
    assert sources(unit)[0] == [
        "(forall ((i!1 Int)) (=> (and (<= 0 i!1) (< i!1 i)) (> (seq.nth xs i!1) 0)))",
        "(forall ((i Int)) (=> (> i 0) (forall ((i!2 Int)) "
        "(=> (and (<= 0 i!2) (< i!2 (- i 1))) (> (seq.nth xs i!2) 0)))))",
    ]


def test_a_call_site_binder_is_renamed_instead_of_capturing_a_helper_global() -> None:
    source = smt(
        """
        (declare-const n Int)
        (declare-const result Int)
        (define-fun above_n ((k Int)) Bool (> k n))
        (assert (forall ((n Int)) (=> (= n 0) (above_n 5))))
        (assert (let ((n 3)) (above_n n)))
        (assert (forall ((m Int)) (=> (= m 0) (above_n 5))))
        (assert (= result n))
        """
    )
    unit = assert_matches_z3(source)
    assert sources(unit)[0] == [
        "(forall ((n!1 Int)) (=> (= n!1 0) (> 5 n)))",
        "(let ((n!2 3)) (> n!2 n))",
        "(forall ((m Int)) (=> (= m 0) (> 5 n)))",  # no clash, no renaming
    ]
    # The meaning is "5 > n" (the global), not the always-true captured reading.
    encoding = encode_spec(unit.spec)
    prove(encoding.pre_holds(0) == (encoding.inputs["n"] < 5))


def test_a_helper_parameter_does_not_capture_a_global_of_an_inlined_helper() -> None:
    # Found by the differential property test below: `h1`'s parameter `result`
    # must not capture the global `result` that `h0` mentions.
    unit = assert_matches_z3(
        smt(
            """
            (declare-const n Int)
            (declare-const result Int)
            (define-fun h0 () Bool (> n result))
            (define-fun h1 ((result Int)) Bool (and h0 (> result 0)))
            (define-fun h2 ((n Int) (k Int)) Bool (h1 (+ n k)))
            (assert (h1 n))
            (assert (h2 1 2))
            """
        )
    )
    assert sources(unit)[1] == [
        "(and (> n result) (> n 0))",
        "(and (> n result) (> (+ 1 2) 0))",
    ]


def test_fresh_names_avoid_every_symbol_of_the_file() -> None:
    unit = assert_matches_z3(
        smt(
            """
            (declare-const i Int)
            (declare-const |i!1| Int)
            (declare-const result Int)
            (define-fun all_gt ((m Int)) Bool (forall ((i Int)) (=> (> i m) (> i 0))))
            (assert (all_gt i))
            (assert (= result |i!1|))
            """
        )
    )
    assert sources(unit)[0] == ["(forall ((i!2 Int)) (=> (> i!2 i) (> i!2 0)))"]


def test_a_quantifier_variable_named_like_a_helper_is_the_variable() -> None:
    unit = assert_matches_z3(
        smt(
            """
            (declare-const x Int)
            (declare-const result Int)
            (define-fun bump () Int 1)
            (define-fun plus ((v Int)) Int (+ v bump))
            (assert (forall ((bump Int)) (=> (= bump 2) (> (plus x) bump))))
            (assert (= result x))
            """
        )
    )
    assert sources(unit)[0] == ["(forall ((bump Int)) (=> (= bump 2) (> (+ x 1) bump)))"]


def test_nested_names_are_dropped_so_a_helper_can_be_called_twice() -> None:
    unit = assert_matches_z3(
        smt(
            """
            (declare-const x Int)
            (declare-const y Int)
            (declare-const result Int)
            (define-fun x_pos () Bool (! (> x 0) :named inner))
            (assert (and x_pos (=> x_pos (> y 0))))
            (assert (! (= result (+ x y)) :named post_sum))
            """
        )
    )
    assert sources(unit) == (["(and (> x 0) (=> (> x 0) (> y 0)))"], ["(= result (+ x y))"])


def test_patterns_inside_annotations_are_rewritten_with_the_binder() -> None:
    unit = assert_matches_z3(
        smt(
            """
            (declare-const xs (Seq Int))
            (declare-const i Int)
            (declare-const result Int)
            (define-fun all_pos ((m Int)) Bool
              (forall ((i Int)) (! (=> (< i m) (> (seq.nth xs i) 0)) :pattern ((seq.nth xs i)))))
            (assert (all_pos i))
            (assert (= result i))
            """
        )
    )
    assert sources(unit)[0] == [
        "(forall ((i!1 Int)) (! (=> (< i!1 i) (> (seq.nth xs i!1) 0)) :pattern ((seq.nth xs i!1))))"
    ]


def test_indexed_and_qualified_identifiers_are_left_alone() -> None:
    unit = assert_matches_z3(
        smt(
            """
            (declare-const xs (Seq Int))
            (declare-const s String)
            (declare-const result (Seq Int))
            (define-fun empty () (Seq Int) (as seq.empty (Seq Int)))
            (define-fun few_as ((t String)) Bool (str.in_re t ((_ re.loop 1 3) (str.to_re "a"))))
            (assert (distinct xs empty))
            (assert (few_as s))
            (assert (= result (seq.++ xs empty)))
            """
        )
    )
    assert sources(unit) == (
        [
            "(distinct xs (as seq.empty (Seq Int)))",
            '(str.in_re s ((_ re.loop 1 3) (str.to_re "a")))',
        ],
        ["(= result (seq.++ xs (as seq.empty (Seq Int))))"],
    )


def test_helper_used_before_its_definition_is_an_error_at_the_use() -> None:
    source = smt(
        """
        (declare-const x Int)
        (declare-const result Int)
        (assert (late x))
        (define-fun late ((v Int)) Bool (> v 0))
        """
    )
    error = only_error(source)
    assert error.line == 3
    assert "unknown constant late" in str(error)


def test_helper_mentioning_a_later_parameter_is_an_error_at_the_helper() -> None:
    source = smt(
        """
        (declare-const result Int)
        (define-fun positive () Bool (> x 0))
        (declare-const x Int)
        (assert positive)
        """
    )
    assert only_error(source).line == 2


@pytest.mark.parametrize(
    ("assertion", "message"),
    [
        ("(assert (inc x x))", "helper `inc` expects 1 argument, got 2"),
        ("(assert (> (inc) 0))", "helper `inc` expects 1 argument, got 0"),
        ("(assert (> (one) 0))", "helper `one` takes no arguments: write `one`, not `(one)`"),
        ("(assert (> one 0))\n(assert (> inc 0))", "helper `inc` expects 1 argument"),
    ],
)
def test_helper_arity_errors_point_at_the_call(assertion: str, message: str) -> None:
    source = (
        smt(
            """
        (declare-const x Int)
        (declare-const result Int)
        (define-fun inc ((v Int)) Int (+ v 1))
        (define-fun one () Int 1)
        """
        )
        + assertion
        + "\n"
    )
    error = only_error(source)
    assert error.line == line_of(source, "inc" if "`inc`" in message else "one", 2)
    assert message in str(error)


def test_helper_body_with_the_wrong_sort_is_an_error_at_the_definition() -> None:
    source = smt(
        """
        (declare-const x Int)
        (declare-const result Int)
        (define-fun positive ((v Int)) Bool
          (+ v 1))
        (assert (positive x))
        """
    )
    error = only_error(source)
    assert error.line in (3, 4)
    assert "sort mismatch" in str(error)


@pytest.mark.parametrize(
    ("definition", "message"),
    [
        (
            "(define-fun-rec f ((v Int)) Int (f v))",
            "recursive helper definitions are not supported",
        ),
        ("(define-funs-rec ((f ((v Int)) Int)) ((f v)))", "recursive helper definitions"),
        ("(define-fun f ((v Int)) Int (f v))", "unknown constant f"),
        ("(define-fun f ((v Int) (v Int)) Int v)", "parameter `v` is declared twice"),
        ("(define-fun f (v Int) Int v)", "`(<name> <sort>)` pairs"),
        ("(define-fun f ((v Int)) Int)", "expected `(define-fun"),
        ("(define-const f Int)", "expected `(define-const"),
        ('(define-fun "f" () Int 1)', "needs a symbol name"),
        ("(define-fun x () Int 1)", "`x` is declared twice"),
        ("(define-fun result () Int 1)", "cannot be a helper"),
        ("(define-fun g () Int 1)\n(define-fun g () Int 2)", "`g` is declared twice"),
    ],
)
def test_bad_helper_definitions_are_errors_at_their_line(definition: str, message: str) -> None:
    source = "(declare-const x Int)\n(declare-const result Int)\n" + definition + "\n"
    error = only_error(source)
    assert message in str(error)
    assert error.line == source.count("\n")  # the last definition line


def test_match_is_rejected() -> None:
    source = smt(
        """
        (declare-const xs (Seq Int))
        (declare-const result Int)
        (assert (= result (match xs ((seq.empty 0) (x 1)))))
        """
    )
    error = only_error(source)
    assert error.line == 3


def test_exponential_helper_expansion_is_stopped() -> None:
    lines = ["(declare-const x Int)", "(declare-const result Int)"]
    lines.append("(define-fun f0 ((a Int)) Int (+ a a))")
    lines.extend(f"(define-fun f{k} ((a Int)) Int (f{k - 1} (f{k - 1} a)))" for k in range(1, 40))
    lines.append("(assert (> (f39 x) result))")
    error = only_error("\n".join(lines) + "\n")
    assert "too large" in str(error)
    assert str(MAX_EXPANSION_STEPS) in str(error)


def test_a_clause_too_long_after_expansion_is_stopped() -> None:
    args = " ".join(["a"] * 10)
    source = smt(
        f"""
        (declare-const x Int)
        (declare-const result Int)
        (define-fun f ((a Int)) Int (+ {args}))
        (assert (= result (f (f (f (f (f (f (f x)))))))))
        """
    )
    error = only_error(source)
    assert error.line == 4
    assert f"longer than {MAX_CLAUSE_LENGTH} characters" in str(error)


def test_helpers_of_one_block_are_not_visible_in_the_next() -> None:
    source = smt(
        """
        (set-info :custodes-function "a")
        (declare-const result Int)
        (define-fun one () Int 1)
        (assert (= result one))
        (set-info :custodes-function "b")
        (declare-const result Int)
        (assert (= result one))
        """
    )
    units, errors = load(source)
    assert [u.spec.name for u in units] == ["a"]
    (error,) = errors
    assert error.line == 7
    assert "unknown constant one" in str(error)


# -- helper arguments are converted between Int and Real as Z3 converts them --

TWICE_FLOOR = smt(
    """
    (set-info :custodes-function "twice_floor")
    (declare-const y Real)
    (declare-const result Real)
    (define-fun twice ((a Int)) Int (* 2 a))
    (assert (! (= result (twice y)) :named post_twice))
    """
)

PY_TWICE = smt(
    """
    from custodes import ensures


    @ensures("result == 2 * y")
    def twice_floor(y: float) -> float:
        return 2 * y
    """
)

RECIP_POS = smt(
    """
    (set-info :custodes-function "recip_pos")
    (declare-const x Int)
    (declare-const result Real)
    (define-fun inv ((a Real)) Real (^ a (- 1)))
    (assert (! (>= x 2) :named pre_big))
    (assert (! (= result (inv x)) :named post_inv))
    (assert (! (> result 0.0) :named post_pos))
    (set-info :custodes-domain-bounds "x 2 8")
    """
)


def test_a_real_argument_of_an_int_helper_parameter_is_truncated_as_z3_reads_it() -> None:
    """SMT-COERCE-1: Z3 reads `(twice y)` with `y` Real as `2 * to_int(y)`; so must the clause."""
    unit = assert_matches_z3(TWICE_FLOOR)
    assert sources(unit) == ([], ["(= result (* 2 (to_int y)))"])
    encoding = encode_spec(unit.spec)
    y, result = encoding.inputs["y"], encoding.result
    # At y = 3/2 the file allows exactly result = 2 (not 3).
    prove(z3.Implies(y == z3.Q(3, 2), encoding.postcondition() == (result == 2)))


def test_diff_of_a_truncating_helper_and_exact_doubling_is_inequivalent() -> None:
    (smt_unit,) = load_smtlib_source(TWICE_FLOOR, origin="twice_floor.smt2")
    (py_unit,) = load_python_source(PY_TWICE, origin="twice_floor.py")
    report = check_equivalence(py_unit.spec, smt_unit.spec, CONFIG)
    assert report.status is EquivalenceStatus.INEQUIVALENT
    assert report.postcondition_status is SolverStatus.SAT


def test_a_spec_unsatisfiable_under_z3s_reading_of_a_helper_fails_engine_1() -> None:
    source = TWICE_FLOOR + smt(
        """
        (assert (! (= y 1.5) :named pre_y))
        (assert (! (= result 3.0) :named post_three))
        """
    )
    unit = assert_matches_z3(source)
    report = audit_vacuity(unit.spec, CONFIG)
    assert FindingKind.UNSATISFIABLE_SPEC in [f.kind for f in report.findings]


def test_an_int_argument_of_a_real_helper_parameter_is_converted_before_the_power() -> None:
    unit = assert_matches_z3(RECIP_POS)
    assert sources(unit) == (["(>= x 2)"], ["(= result (^ (to_real x) (- 1)))", "(> result 0.0)"])
    report = audit_vacuity(unit.spec, CONFIG)
    assert FindingKind.UNSATISFIABLE_SPEC not in [f.kind for f in report.findings]
    encoding = encode_spec(unit.spec)
    x, result = encoding.inputs["x"], encoding.result
    prove(z3.Implies(x == 2, encoding.postcondition() == (result == z3.Q(1, 2))))


def test_a_sequence_built_from_a_converted_argument_loads() -> None:
    unit = assert_matches_z3(
        smt(
            """
            (declare-const n Int)
            (declare-const result (Seq Real))
            (define-fun single ((a Real)) (Seq Real) (seq.unit a))
            (assert (! (= result (single n)) :named post_unit))
            """
        )
    )
    assert sources(unit)[1] == ["(= result (seq.unit (to_real n)))"]


def test_conversions_follow_bound_variables_lets_nested_and_shared_helpers() -> None:
    source = smt(
        """
        (define-fun half ((h Real)) Real (/ h 2))
        (set-info :custodes-function "mixed")
        (declare-const n Int)
        (declare-const z Real)
        (declare-const result Real)
        (define-fun twice ((a Int)) Int (* 2 a))
        (define-fun via ((b Real)) Int (twice b))
        (assert (forall ((r Real)) (=> (> r 0.5) (> (twice r) (- n)))))
        (assert (let ((k (* z 2))) (> (twice k) n)))
        (assert (= result (half (twice z))))
        (assert (! (> (via n) (half n)) :named post_shared))
        (assert (= (twice n) (twice (to_int z))))
        """
    )
    units, errors = load(source)
    assert errors == []
    (unit,) = units
    assert sources(unit) == (
        [
            "(forall ((r Real)) (=> (> r 0.5) (> (* 2 (to_int r)) (- n))))",
            "(let ((k (* z 2))) (> (* 2 (to_int k)) n))",
            "(= (* 2 n) (* 2 (to_int z)))",
        ],
        [
            "(= result (/ (to_real (* 2 (to_int z))) 2))",
            "(> (* 2 (to_int (to_real n))) (/ (to_real n) 2))",
        ],
    )
    reference, mine = z3_reading(source, clause_terms(unit))
    for expected, actual in zip(reference, mine, strict=True):
        assert z3.eq(alpha_normal(expected), alpha_normal(actual)), (expected, actual)


def test_qualified_and_quoted_helper_references_are_inlined() -> None:
    """`(as a Int)` names the helper parameter `a` (not the global `a`), as in Z3."""
    unit = assert_matches_z3(
        smt(
            """
            (declare-const a Int)
            (declare-const result Int)
            (define-fun f ((a Int)) Int (as a Int))
            (define-fun inc ((v Int)) Int (+ v 1))
            (define-fun one () Int 1)
            (assert (= result (f 3)))
            (assert (= (|inc| a) ((as inc Int) (as one Int))))
            """
        )
    )
    assert sources(unit) == (["(= (+ a 1) (+ 1 1))"], ["(= result 3)"])


def test_a_clause_that_does_not_mean_what_z3_reads_fails_the_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The load-time guard: re-introduce SMT-COERCE-1 (no argument conversions) and
    the block fails to load instead of yielding a clause Z3 reads differently."""
    monkeypatch.setattr(smtlib_adapter, "_CONVERSIONS", {})
    units, errors = load(TWICE_FLOOR)
    assert units == []
    (error,) = errors
    assert error.line == line_of(TWICE_FLOOR, "post_twice")
    assert "`(= result (* 2 y))` does not mean what Z3 reads" in str(error)
    # Well-sorted calls do not depend on conversions and still load.
    assert sources(only_unit(TWICE_FLOOR.replace("Real", "Int"))) == ([], ["(= result (* 2 y))"])


def test_result_under_a_qualified_identifier_makes_a_postcondition() -> None:
    unit = only_unit("(declare-const result Int)\n(assert (> (as result Int) 0))\n")
    assert sources(unit) == ([], ["(> (as result Int) 0)"])


# -- :named terms are abbreviations, as in SMT-LIB2 and Z3 --------------------


def test_a_named_assertion_can_be_referenced_by_later_assertions() -> None:
    """SMT-NAMED-3: `(! t :named f)` defines `f` as `t` for the commands that follow."""
    unit = assert_matches_z3(
        smt(
            """
            (declare-const x Int)
            (declare-const result Int)
            (assert (! (> x 0) :named pre_pos))
            (assert (! (=> pre_pos (= result x)) :named post_a))
            """
        )
    )
    assert sources(unit) == (["(> x 0)"], ["(=> (> x 0) (= result x))"])
    assert [c.label for c in unit.spec.postconditions] == ["post_a"]


def test_nested_named_terms_are_abbreviations_in_the_same_and_later_assertions() -> None:
    unit = assert_matches_z3(
        smt(
            """
            (declare-const x Int)
            (declare-const result Real)
            (define-fun half ((h Real)) Real (/ h 2))
            (assert (and (! (> x 0) :named pos) (=> pos (> x (- 1)))))
            (assert (= result (! (+ x 1) :named next)))
            (assert (> next 0))
            (assert (=> pos (>= result (half next))))
            (assert (let ((k (* x 3))) (! (> k 6) :named big)))
            (assert (or big pos))
            """
        )
    )
    assert sources(unit) == (
        [
            "(and (> x 0) (=> (> x 0) (> x (- 1))))",
            "(> (+ x 1) 0)",
            "(let ((k (* x 3))) (> k 6))",
            "(or (let ((k (* x 3))) (> k 6)) (> x 0))",
        ],
        ["(= result (+ x 1))", "(=> (> x 0) (>= result (/ (to_real (+ x 1)) 2)))"],
    )


def test_a_name_defined_in_a_helper_body_or_shared_prefix_is_an_abbreviation() -> None:
    source = smt(
        """
        (define-fun always () Bool (! (> 1 0) :named truth))
        (set-info :custodes-function "f")
        (declare-const x Int)
        (declare-const result Int)
        (define-fun x_pos () Bool (! (> x 0) :named inner))
        (assert (and truth x_pos))
        (assert (=> inner (= result x)))
        """
    )
    units, errors = load(source)
    assert errors == []
    assert sources(units[0]) == (["(and (> 1 0) (> x 0))"], ["(=> (> x 0) (= result x))"])


def test_a_name_used_before_its_definition_or_after_its_pop_is_unknown() -> None:
    error = only_error(
        "(declare-const x Int)\n(declare-const result Int)\n"
        "(assert (and p (! (> x 0) :named p)))\n(assert (= result x))\n"
    )
    assert error.line == 3
    assert "unknown constant p" in str(error)
    error = only_error(
        smt(
            """
            (declare-const x Int)
            (declare-const result Int)
            (push 1)
            (assert (! (> x 1) :named q))
            (pop 1)
            (assert (=> q (= result x)))
            """
        )
    )
    assert error.line == 6
    assert "unknown constant q" in str(error)


# -- differential: random helpers and binders vs Z3's own reading -----------

DIFFERENTIAL = settings(
    derandomize=True,
    database=None,
    deadline=None,
    max_examples=300,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)

BINDER_NAMES = ("i", "j", "n", "result")
"""Bound-variable and helper-parameter names; they collide with the globals on purpose."""

GLOBALS = ("n", "result", "x")


@dataclass(frozen=True)
class _RandomHelper:
    name: str
    params: tuple[str, ...]
    sort: str  # "Int" or "Bool"
    body: str


@st.composite
def _term(
    draw: st.DrawFn,
    sort: str,
    scope: tuple[str, ...],
    recent: tuple[str, ...],
    helpers: tuple[_RandomHelper, ...],
    depth: int,
) -> str:
    """A random well-sorted term of ``sort`` over ``scope`` that may call ``helpers``.

    Leaves prefer the ``recent`` names (the innermost binders, or the
    helper's parameters), so bindings are live and a wrong capture or a missed
    shadowing changes the meaning.
    """
    callable_helpers = [h for h in helpers if h.sort == sort]
    kinds = ["leaf"]
    if depth > 0:
        kinds += ["op", "let", "let"] + (["quantifier"] * 3 if sort == "Bool" else [])
        kinds += ["call"] * 3 if callable_helpers else []
    kind = draw(st.sampled_from(kinds))
    pool = [*recent, *recent, *scope]
    if kind == "leaf":
        left = draw(st.sampled_from(pool))
        if sort == "Bool":
            return f"(> {left} {draw(st.sampled_from([*pool, '0']))})"
        return draw(st.sampled_from([left, left, "1"]))
    if kind == "op":
        left = draw(_term("Int", scope, recent, helpers, depth - 1))
        right = draw(_term(sort, scope, recent, helpers, depth - 1))
        if sort == "Int":
            return f"(+ {left} {right})"
        return f"(and (>= {left} 0) {right})"
    if kind in ("let", "quantifier"):
        name = draw(st.sampled_from(BINDER_NAMES))
        inner = tuple(sorted({*scope, name}))
        inner_recent = (*recent[-1:], name)
        if kind == "let":
            value = draw(_term("Int", scope, recent, helpers, depth - 1))
            body = draw(_term(sort, inner, inner_recent, helpers, depth - 1))
            return f"(let (({name} {value})) {body})"
        quantifier = draw(st.sampled_from(["forall", "exists"]))
        body = draw(_term("Bool", inner, inner_recent, helpers, depth - 1))
        return f"({quantifier} (({name} Int)) (=> (>= {name} 0) {body}))"
    helper = draw(st.sampled_from(callable_helpers))
    if not helper.params:
        return helper.name
    args = [draw(_term("Int", scope, recent, helpers, depth - 1)) for _ in helper.params]
    return f"({helper.name} {' '.join(args)})"


@st.composite
def _random_block(draw: st.DrawFn) -> str:
    helpers: list[_RandomHelper] = []
    for index in range(draw(st.integers(1, 3))):
        params = tuple(draw(st.lists(st.sampled_from(BINDER_NAMES), max_size=2, unique=True)))
        sort = draw(st.sampled_from(["Int", "Bool"]))
        scope = tuple(sorted({*GLOBALS, *params}))
        body = draw(_term(sort, scope, params, tuple(helpers), 3))
        helpers.append(_RandomHelper(f"h{index}", params, sort, body))
    lines = ["(declare-const x Int)", "(declare-const n Int)", "(declare-const result Int)"]
    for helper in helpers:
        params = " ".join(f"({p} Int)" for p in helper.params)
        lines.append(f"(define-fun {helper.name} ({params}) {helper.sort} {helper.body})")
    for _ in range(draw(st.integers(1, 2))):
        lines.append(f"(assert {draw(_term('Bool', GLOBALS, (), tuple(helpers), 3))})")
    return "\n".join(lines) + "\n"


@DIFFERENTIAL
@given(_random_block())
def test_expansion_agrees_with_z3_on_random_helpers_and_binders(source: str) -> None:
    unit = assert_matches_z3(source)
    for clause in [*unit.spec.preconditions, *unit.spec.postconditions]:
        # Expanded clauses are self-contained: no helper name survives.
        assert not any(f"(h{k} " in clause.source or f" h{k})" in clause.source for k in range(3))


# -- differential: helpers called with Int and Real arguments of either sort --

NUMERIC_SORTS = ("Int", "Real")
MIXED_BINDERS = ("i", "n", "z")
"""Binder and helper-parameter names; ``n`` and ``z`` shadow the globals on purpose."""

MIXED_GLOBALS = {"n": "Int", "z": "Real", "result": "Real"}


@dataclass(frozen=True)
class _TypedHelper:
    name: str
    params: tuple[tuple[str, str], ...]
    sort: str  # "Int", "Real" or "Bool"
    body: str


@st.composite
def _typed_term(
    draw: st.DrawFn,
    sort: str,
    scope: tuple[tuple[str, str], ...],
    helpers: tuple[_TypedHelper, ...],
    depth: int,
) -> str:
    """A random term of exactly ``sort`` over ``scope`` (later entries shadow earlier ones).

    Helper arguments, comparison operands and ``let`` values get either numeric
    sort, so Z3 converts many of them with ``to_real`` / ``to_int``.
    """
    visible = dict(scope)
    callable_helpers = [h for h in helpers if h.sort == sort]
    kinds = ["leaf"]
    if depth > 0:
        kinds += ["op", "op", "let"] + (["call"] * 3 if callable_helpers else [])
        kinds += ["quantifier"] if sort == "Bool" else ["convert"]
    kind = draw(st.sampled_from(kinds))

    def sub(sub_sort: str, inner: tuple[tuple[str, str], ...] = scope) -> str:
        return draw(_typed_term(sub_sort, inner, helpers, depth - 1 if depth > 0 else 0))

    def numeric() -> str:
        return draw(st.sampled_from(NUMERIC_SORTS))

    if kind == "leaf":
        if sort == "Bool":
            names = [name for name, s in visible.items() if s in NUMERIC_SORTS]
            return (
                f"(> {draw(st.sampled_from(names))} {draw(st.sampled_from([*names, '0', '0.5']))})"
            )
        names = [name for name, s in visible.items() if s == sort]
        literals = ["2", "(- 3)"] if sort == "Int" else ["1.5", "0.25"]
        return draw(st.sampled_from([*names, *names, *literals]))
    if kind == "op":
        if sort == "Int":
            return f"({draw(st.sampled_from(['+', '*']))} {sub('Int')} {sub('Int')})"
        if sort == "Real":
            operator = draw(st.sampled_from(["+", "*", "/", "^"]))
            first = sub("Real") if operator != "/" else sub(numeric())
            return f"({operator} {first} {sub(numeric())})"
        return draw(
            st.sampled_from(
                [
                    f"(> {sub(numeric())} {sub(numeric())})",
                    f"(= {sub(numeric())} {sub(numeric())})",
                    f"(and {sub('Bool')} {sub('Bool')})",
                ]
            )
        )
    if kind == "convert":
        return f"(to_real {sub('Int')})" if sort == "Real" else f"(to_int {sub('Real')})"
    if kind in ("let", "quantifier"):
        name, bound_sort = draw(st.sampled_from(MIXED_BINDERS)), numeric()
        inner = (*scope, (name, bound_sort))
        if kind == "let":
            return f"(let (({name} {sub(bound_sort)})) {sub(sort, inner)})"
        return f"(forall (({name} {bound_sort})) (=> (> {name} 0) {sub('Bool', inner)}))"
    helper = draw(st.sampled_from(callable_helpers))
    if not helper.params:
        return helper.name
    return f"({helper.name} {' '.join(sub(numeric()) for _ in helper.params)})"


@st.composite
def _mixed_block(draw: st.DrawFn) -> str:
    helpers: list[_TypedHelper] = []
    for index in range(draw(st.integers(1, 3))):
        names = draw(st.lists(st.sampled_from(MIXED_BINDERS), max_size=2, unique=True))
        params = tuple((name, draw(st.sampled_from(NUMERIC_SORTS))) for name in names)
        sort = draw(st.sampled_from(["Int", "Real", "Bool"]))
        scope = (*MIXED_GLOBALS.items(), *params)
        body = draw(_typed_term(sort, scope, tuple(helpers), 3))
        helpers.append(_TypedHelper(f"h{index}", params, sort, body))
    lines = [f"(declare-const {name} {sort})" for name, sort in MIXED_GLOBALS.items()]
    for helper in helpers:
        params_text = " ".join(f"({name} {sort})" for name, sort in helper.params)
        lines.append(f"(define-fun {helper.name} ({params_text}) {helper.sort} {helper.body})")
    scope = tuple(MIXED_GLOBALS.items())
    for _ in range(draw(st.integers(1, 2))):
        lines.append(f"(assert {draw(_typed_term('Bool', scope, tuple(helpers), 3))})")
    for helper in helpers:  # every helper is called, with arguments of random sorts
        args = [
            draw(_typed_term(draw(st.sampled_from(NUMERIC_SORTS)), scope, (), 1))
            for _ in helper.params
        ]
        call = f"({helper.name} {' '.join(args)})" if args else helper.name
        lines.append(f"(assert {call if helper.sort == 'Bool' else f'(> {call} result)'})")
    return "\n".join(lines) + "\n"


@settings(
    derandomize=True,
    database=None,
    deadline=None,
    max_examples=200,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
@given(_mixed_block())
def test_expansion_agrees_with_z3_when_helper_arguments_mix_int_and_real(source: str) -> None:
    """SMT-COERCE-1, randomised: each clause is Z3's own reading of the assertion."""
    unit = only_unit(source)
    reference, mine = z3_reading(source, clause_terms(unit))
    assert len(reference) == len(mine)
    for expected, actual in zip(reference, mine, strict=True):
        assert z3.eq(alpha_normal(expected), alpha_normal(actual)), (source, expected, actual)


# ---------------------------------------------------------------------------
# Reader: quoted symbols, comments, strings, lines
# ---------------------------------------------------------------------------


def test_quoted_symbols_are_names_and_stay_quoted_only_when_needed() -> None:
    unit = only_unit(
        smt(
            """
            (declare-const |my var| Int)
            (declare-const |x| Int)
            (declare-const |let| Int)
            (declare-const |a
            b| Int)
            (declare-const result Int)
            (assert (! (> |my var| x) :named |pre spaced|))
            (assert (= |result| (+ |my var| |x| |let| |a
            b|)))
            """
        )
    )
    spec = unit.spec
    assert [p.name for p in spec.params] == ["my var", "x", "let", "a\nb"]
    assert sources(unit) == (
        ["(> |my var| x)"],
        ["(= result (+ |my var| x |let| |a\nb|))"],
    )
    assert spec.preconditions[0].label == "pre spaced"
    encoding = encode_spec(spec, prefix="p_")
    v, x, let, ab = (encoding.inputs[n] for n in ("my var", "x", "let", "a\nb"))
    prove(encoding.precondition() == (v > x))
    prove(encoding.postcondition(v + x + let + ab))


def test_comments_are_skipped_but_not_inside_strings_or_quoted_symbols() -> None:
    source = smt(
        """
        ; header comment with (unbalanced parens and "quotes
        (declare-const |semi;colon| Int)   ; trailing comment )))
        (declare-const s String)
        (declare-const result String)
        (assert (= s "a;b"))  ; (assert false)
        ;(assert false)
        (assert (= result (str.++ s
          ; a comment inside a term
          "|")))
        """
    )
    unit = only_unit(source)
    assert [p.name for p in unit.spec.params] == ["semi;colon", "s"]
    assert sources(unit) == (['(= s "a;b")'], ['(= result (str.++ s "|"))'])
    assert unit.spec.postconditions[0].location == SourceSpan(
        path=ORIGIN, line=line_of(source, "(assert (= result")
    )


def test_doubled_quotes_in_strings_mean_one_quote_character() -> None:
    source = smt(
        '''
        (declare-const s String)
        (declare-const result Int)
        (assert (= s "say ""hi"""))
        (assert (= result (str.len s)))
        '''
    )
    unit = only_unit(source)
    assert sources(unit)[0] == ['(= s "say ""hi""")']
    encoding = encode_spec(unit.spec)
    prove(encoding.precondition() == (encoding.inputs["s"] == string_val('say "hi"')))
    prove(z3.Implies(encoding.precondition(), encoding.postcondition(z3.IntVal(8))))


def test_non_ascii_string_characters_are_code_points() -> None:
    source = '(declare-const s String)\n(declare-const result Int)\n(assert (= s "é😀\t"))\n'
    unit = only_unit(source)
    assert sources(unit)[0] == ['(= s "\\u{e9}\\u{1f600}\\u{9}")']
    encoding = encode_spec(unit.spec)
    prove(encoding.precondition() == (encoding.inputs["s"] == string_val("é😀\t")))


def test_backslash_escapes_in_strings_are_passed_to_z3() -> None:
    source = r'(declare-const s String)(declare-const result Int)(assert (= s "\u{48}i"))'
    unit = only_unit(source)
    encoding = encode_spec(unit.spec)
    prove(encoding.precondition() == (encoding.inputs["s"] == string_val("Hi")))


def test_multi_line_strings_and_symbols_keep_later_lines_right() -> None:
    source = smt(
        """
        (declare-const s String)
        (declare-const result Int)
        (assert (distinct s "line one
        line two
        line three"))
        (assert (> result 0))
        """
    )
    unit = only_unit(source)
    assert unit.spec.preconditions[0].location == SourceSpan(path=ORIGIN, line=3)
    assert unit.spec.postconditions[0].location == SourceSpan(path=ORIGIN, line=6)


def test_crlf_line_endings_and_a_byte_order_mark_are_handled() -> None:
    source = SMT_WITHDRAW.replace("\n", "\r\n")
    assert only_unit("﻿" + source) == only_unit(SMT_WITHDRAW)
    old_mac = SMT_WITHDRAW.replace("\n", "\r")
    assert only_unit(old_mac) == only_unit(SMT_WITHDRAW)


def test_numerals_decimals_and_negative_literals_pass_through() -> None:
    unit = only_unit(
        smt(
            """
            (declare-const x Real)
            (declare-const result Real)
            (assert (and (> x 2.5) (> x (- 3)) (> x -4)))
            (assert (= result (* x 0.10)))
            """
        )
    )
    assert sources(unit) == (["(and (> x 2.5) (> x (- 3)) (> x -4))"], ["(= result (* x 0.10))"])
    encoding = encode_spec(unit.spec)
    prove(encoding.precondition() == (encoding.inputs["x"] > z3.RealVal("5/2")))


# ---------------------------------------------------------------------------
# Errors and their lines
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "line", "message"),
    [
        ("(declare-const x Int)\n\n(assert (> x 0)))\n", 3, "unexpected `)`"),
        ("(declare-const x Int)\n(assert (> x\n 0)\n(check-sat)\n", 2, "never closed"),
        ('(declare-const s String)\n(assert (= s "abc))\n', 2, "unterminated string"),
        ("(declare-const |abc Int)\n", 1, "unterminated quoted symbol"),
        ("(declare-const x Int)\n(assert (> x 0{))\n", 2, "invalid token `0{`"),
        ("(declare-const x Int)\n(assert (> x #z1))\n", 2, "invalid token `#z1`"),
        ("(declare-const x Int)\n(assert (> x 1e5))\n", 2, "invalid token `1e5`"),
        ("(declare-const café Int)\n", 1, "invalid token `café`"),
        ("(set-info :ab{c 1)\n", 1, "invalid token `:ab{c`"),
        ("(declare-const |a\\b| Int)\n", 1, "must not contain `\\`"),
        ("(declare-const x Int)\n; \x00\n", 2, "U+0000"),
        ("(declare-const x Int)\n(assert (= x \ud800))\n", 2, "U+D800"),
        ('(declare-const s String)\n\n(assert (= s "\U000e0001"))\n', 3, "U+E0001"),
    ],
)
def test_reader_errors_are_one_file_level_error_with_the_line(
    source: str, line: int, message: str
) -> None:
    units, errors = load(
        '(set-info :custodes-function "ok")\n(declare-const result Int)\n' + source
    )
    assert units == []
    (error,) = errors
    assert error.line == line + 2
    assert message in str(error)
    assert error.path == ORIGIN


def test_nesting_deeper_than_the_limit_is_a_reader_error() -> None:
    depth = MAX_NESTING_DEPTH + 10
    source = (
        "(declare-const result Bool)\n(assert " + "(not " * depth + "true" + ")" * depth + ")\n"
    )
    error = only_error(source)
    assert error.line == 2
    assert f"deeper than {MAX_NESTING_DEPTH}" in str(error)


def test_nesting_within_the_limit_is_fine() -> None:
    depth = MAX_NESTING_DEPTH - 5
    source = (
        "(declare-const result Bool)\n(assert " + "(not " * depth + "result" + ")" * depth + ")\n"
    )
    unit = only_unit(source)
    assert len(unit.spec.postconditions) == 1


@pytest.mark.parametrize(
    ("command", "message"),
    [
        ("(frobnicate 1)", "unknown SMT-LIB2 command `frobnicate`"),
        ("(declare-sort U 0)", "user-declared sorts are not supported"),
        ("(define-sort S () Int)", "sort definitions are not supported"),
        ("(declare-datatypes ((P 0)) (((mk (fst Int)))))", "datatypes are not supported"),
        ("(declare-datatype P ((mk (fst Int))))", "datatypes are not supported"),
        ("(reset)", "`reset`"),
        ("(reset-assertions)", "`reset-assertions`"),
        ("(declare-fun f (Int) Int)", "uninterpreted function `f` is not supported"),
        ("(declare-fun f Int)", "expected `(declare-fun"),
        ("(declare-const y)", "expected `(declare-const"),
        ('(declare-const "y" Int)', "needs a symbol name"),
        ("(declare-const x Bool)", "`x` is declared twice"),
        ("(declare-fun result () Int)", "`result` is declared twice"),
        ("(assert)", "expected `(assert <term>)`"),
        ("(assert true false)", "expected `(assert <term>)`"),
        ("(assert (! (> x 0) :named))", "`:named` needs a symbol"),
        ("(assert (!))", "malformed annotation"),
        ("(assert ())", "empty application"),
        ("stray", "expected a command such as `(assert ...)`, found `stray`"),
        ("()", "expected a command"),
        ("((assert true))", "expected a command"),
        ("(|assert| true)", "expected a command"),
        ("(set-info)", "expected `(set-info :<attribute> <value>)`"),
        ("(set-info status sat)", "expected `(set-info :<attribute> <value>)`"),
        ('(set-info :custodes-domain-bound "x 0 1")', "unknown Custodes attribute"),
        ("(assert (> y 0))", "unknown constant y"),
        ("(assert (+ x 1))", "term is not Boolean"),
        ("(assert (! (> x 0) :named a))\n(assert (! (> x 1) :named a))", "named expression"),
        ("(assert (forall (x) true))", "malformed `forall` binder"),
        ("(assert (exists () true))", "malformed `exists` binder"),
        ("(assert (let (x) true))", "malformed `let`"),
    ],
)
def test_command_errors_name_the_block_and_the_line(command: str, message: str) -> None:
    source = (
        '(set-info :custodes-function "f")\n(declare-const x Int)\n(declare-const result Int)\n'
        + command
        + "\n"
    )
    error = only_error(source)
    assert message in str(error)
    assert error.line == source.count("\n")
    assert str(error).startswith(f"{ORIGIN}:{error.line}: `f`: ")


def test_an_undeclared_symbol_deep_in_a_multi_line_assertion_has_its_own_line() -> None:
    source = smt(
        """
        (declare-const x Int)
        (declare-const result Int)
        (assert (and (> x 0)
                     (< x 10)
                     (< y 10)))
        """
    )
    error = only_error(source)
    assert error.line == line_of(source, "(< y 10)")
    assert "unknown constant y" in str(error)


def test_an_assertion_before_its_declaration_is_an_error() -> None:
    source = "(declare-const result Int)\n(assert (> x 0))\n(declare-const x Int)\n"
    error = only_error(source)
    assert error.line == 2
    assert "unknown constant x" in str(error)


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------


def test_domain_bounds_accept_several_parts_negative_numbers_and_several_set_infos() -> None:
    unit = only_unit(
        smt(
            """
            (set-info :custodes-domain-bounds "a -5 5;  b 0 10 ;")
            (declare-const a Int)
            (declare-const b Int)
            (declare-const |c d| Int)
            (declare-const result Int)
            (set-info :custodes-domain-bounds "|c d| 1 1")
            """
        )
    )
    assert unit.spec.meta.domain_bounds == {"a": (-5, 5), "b": (0, 10), "c d": (1, 1)}
    encoding = encode_spec(unit.spec)
    a, b, cd = (encoding.inputs[n] for n in ("a", "b", "c d"))
    prove(encoding.domain == z3.And(a >= -5, a <= 5, b >= 0, b <= 10, cd >= 1, cd <= 1))


@pytest.mark.parametrize(
    ("bounds", "message"),
    [
        ('"z 0 1"', "unknown parameter `z`"),
        ('"r 0 1"', "only Int parameters can be bounded"),
        ('"n 0"', "expected `<name> <lo> <hi>`"),
        ('"n 0 1 2"', "expected `<name> <lo> <hi>`"),
        ('"n zero 1"', "expected `<name> <lo> <hi>`"),
        ('"n 0.5 1"', "expected `<name> <lo> <hi>`"),
        ('"n 5 1"', "lo > hi"),
        (f'"n 0 {"9" * 5000}"', "digits"),
        ('"n 0 1; n 0 2"', "given twice"),
        ("n", "needs a string"),
        ("", "needs a string"),
    ],
)
def test_bad_domain_bounds_are_errors_at_the_set_info_line(bounds: str, message: str) -> None:
    source = (
        "(declare-const n Int)\n(declare-const r Real)\n(declare-const result Int)\n"
        f"(set-info :custodes-domain-bounds {bounds})\n(assert (> n 0))\n"
    )
    error = only_error(source)
    assert error.line == 4
    assert message in str(error)


def test_domain_bounds_given_twice_across_set_infos_are_an_error() -> None:
    source = (
        "(declare-const n Int)\n(declare-const result Int)\n"
        '(set-info :custodes-domain-bounds "n 0 1")\n(set-info :custodes-domain-bounds "n 0 2")\n'
    )
    error = only_error(source)
    assert error.line == 4
    assert "given twice" in str(error)


@pytest.mark.parametrize(
    ("value", "expected"),
    [('"true"', True), ('"false"', False), ("true", True), ("false", False)],
)
def test_nondeterministic_flag(value: str, expected: bool) -> None:
    unit = only_unit(f"(declare-const result Int)\n(set-info :custodes-nondeterministic {value})\n")
    assert unit.spec.meta.nondeterministic is expected


@pytest.mark.parametrize("value", ['"yes"', "1", '"True"', ""])
def test_bad_nondeterministic_value_is_an_error(value: str) -> None:
    source = f"(declare-const result Int)\n(set-info :custodes-nondeterministic {value})\n"
    error = only_error(source)
    assert error.line == 2
    assert "must be" in str(error)


def test_ignored_commands_and_foreign_set_info_do_not_change_the_spec() -> None:
    noisy = smt(
        """
        (set-option :produce-models true)
        (set-logic QF_LIA)
        (set-info :smt-lib-version 2.6)
        (set-info :status sat)
        (set-info :custodes-function "withdraw")
        (declare-const balance Int)
        (echo "hello")
        (declare-const amount Int)
        (declare-const result Int)
        (assert (! (>= balance 0) :named pre_balance_nonneg))
        (assert (! (> amount 0) :named pre_amount_pos))
        (push 1)
        (check-sat)
        (get-model)
        (get-value (balance amount))
        (get-info :reason-unknown)
        (get-unsat-core)
        (pop 1)
        (assert (! (>= result 0) :named post_nonneg))
        (assert (! (=> (<= amount balance) (= result (- balance amount))) :named post_debit))
        (assert (! (=> (> amount balance) (= result balance)) :named post_refuse))
        (set-info :custodes-domain-bounds "balance 0 1000")
        (check-sat-assuming (true))
        (exit)
        """
    )

    def without_locations(unit: FunctionUnit) -> SpecIR:
        spec = unit.spec
        strip = [c.model_copy(update={"location": None}) for c in spec.preconditions]
        post = [c.model_copy(update={"location": None}) for c in spec.postconditions]
        return spec.model_copy(
            update={"preconditions": strip, "postconditions": post, "location": None}
        )

    assert without_locations(only_unit(noisy)) == without_locations(only_unit(SMT_WITHDRAW))


def test_assertions_in_a_popped_scope_are_not_clauses() -> None:
    """SMTLIB-PUSH-POP-IGNORED: `pop` retracts what was asserted since the `push`."""
    unit = only_unit(
        smt(
            """
            (declare-const x Int)
            (declare-const result Int)
            (assert (! (> x 0) :named pre_pos))
            (push 1)
            (assert (! (< x 0) :named pre_neg))
            (check-sat)
            (pop 1)
            (assert (! (= result (+ x 1)) :named post_inc))
            """
        )
    )
    assert [c.source for c in unit.spec.preconditions] == ["(> x 0)"]
    assert [c.source for c in unit.spec.postconditions] == ["(= result (+ x 1))"]
    report = audit_vacuity(unit.spec, AuditConfig())
    assert FindingKind.VACUOUS_PRECONDITION not in [f.kind for f in report.findings]


def test_push_and_pop_with_levels_follow_the_smtlib_stack() -> None:
    unit = only_unit(
        smt(
            """
            (declare-const x Int)
            (declare-const result Int)
            (push 2)
            (assert (! (> x 1) :named pre_level2))
            (pop 1)
            (assert (! (> x 2) :named pre_level1))
            (push)
            (assert (! (> x 3) :named pre_level2_again))
            (pop)
            (assert (! (= result x) :named post_id))
            """
        )
    )
    # `(push 2)` opens levels 1 and 2 at once; `pre_level2` is asserted in level 2,
    # which `(pop 1)` drops (Z3 agrees); level 1 stays open until the end.
    assert [c.label for c in unit.spec.preconditions] == ["pre_level1"]
    script = "(declare-const x Int)\n(push 2)\n(assert (> x 1))\n(pop 1)\n(assert (> x 2))\n"
    assert [str(f) for f in z3.parse_smt2_string(script)] == ["x > 2"]


def test_declarations_and_helpers_in_a_popped_scope_are_gone() -> None:
    error = only_error(
        smt(
            """
            (declare-const result Int)
            (push 1)
            (declare-const x Int)
            (define-fun twice ((v Int)) Int (* 2 v))
            (assert (> (twice x) 0))
            (pop 1)
            (assert (= result x))
            """
        )
    )
    assert error.line == 7
    assert "unknown constant" in str(error) or "`x`" in str(error)
    unit = only_unit(
        smt(
            """
            (declare-const result Int)
            (push 1)
            (define-fun twice ((v Int)) Int (* 2 v))
            (pop 1)
            (define-fun twice ((v Int)) Int (+ v v))
            (assert (= result (twice 3)))
            """
        )
    )
    assert [c.source for c in unit.spec.postconditions] == ["(= result (+ 3 3))"]


@pytest.mark.parametrize(
    ("command", "message"),
    [
        ("(pop 1)", "no matching `push`"),
        ("(push 1)\n(pop 2)", "no matching `push`"),
        ("(push -1)", "push"),
        ("(pop x)", "pop"),
        ("(push 1 2)", "push"),
    ],
)
def test_invalid_push_and_pop_are_errors(command: str, message: str) -> None:
    source = f"(declare-const result Int)\n{command}\n(assert (= result 1))\n"
    error = only_error(source)
    assert message in str(error)


def test_a_scope_left_open_keeps_its_assertions() -> None:
    unit = only_unit("(declare-const result Int)\n(push 1)\n(assert (= result 1))\n")
    assert [c.source for c in unit.spec.postconditions] == ["(= result 1)"]


def test_a_push_with_many_levels_costs_one_snapshot_not_one_per_level() -> None:
    """SMT-PUSH-2: `(push N)` must not copy the block state N times."""
    lines = ["(declare-const x Int)", "(declare-const result Int)"]
    lines += [f"(assert (> x (- {i})))" for i in range(300)]
    lines += ["(push 20000)", "(assert (< x 0))", "(pop 19999)", "(assert (= result x))"]
    tracemalloc.start()
    try:
        unit = only_unit("\n".join(lines) + "\n")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(unit.spec.preconditions) == 300
    assert sources(unit)[1] == ["(= result x)"]
    assert peak < 20_000_000, f"loading allocated {peak} bytes at its peak"


def test_partial_pops_of_multi_level_pushes_follow_z3() -> None:
    script = smt(
        """
        (declare-const x Int)
        (declare-const result Int)
        (push 3)
        (assert (> x 1))
        (pop 1)
        (assert (> x 2))
        (push 2)
        (assert (> x 3))
        (pop 3)
        (assert (> x 4))
        (pop 1)
        (assert (= result x))
        """
    )
    unit = assert_matches_z3(script)
    assert sources(unit) == ([], ["(= result x)"])
    error = only_error("(declare-const result Int)\n(push 2)\n(push 3)\n(pop 6)\n")
    assert "`(pop 6)` has no matching `push` in this block (5 scopes open)" in str(error)
    assert error.line == 4


def test_huge_push_and_pop_level_counts_are_exact_and_cheap() -> None:
    huge = "9" * 30
    unit = only_unit(
        smt(
            f"""
            (declare-const x Int)
            (declare-const result Int)
            (push {huge})
            (assert (< x 0))
            (pop 1)
            (assert (> x 1))
            (pop {"9" * 29}7)
            (assert (> x 2))
            (assert (= result x))
            """
        )
    )
    assert sources(unit) == (["(> x 2)"], ["(= result x)"])
    error = only_error(f"(declare-const result Int)\n(push 1)\n(pop {'9' * 5000})\n")
    assert "too many digits" in str(error)
    assert error.line == 3


def test_shared_prefix_scopes_take_one_snapshot_per_push_and_follow_z3() -> None:
    helpers = [f"(define-fun h{i} ((a Int)) Int (+ a {i}))" for i in range(100)]
    prefix = [
        *helpers,
        "(push 20000)",
        "(define-fun gone ((a Int)) Int a)",
        "(pop 1)",
        "(define-fun kept ((a Int)) Int (* a 2))",
        "(push 2)",
        "(define-fun also_gone ((a Int)) Int a)",
        "(pop 3)",
        "(define-fun last ((a Int)) Int (- a))",
    ]
    block = ['(set-info :custodes-function "f")', "(declare-const x Int)"]
    block += ["(declare-const result Int)", "(assert (= result (last (h7 x))))"]
    tracemalloc.start()
    try:
        units, errors = load("\n".join([*prefix, *block]) + "\n")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert errors == []
    assert sources(units[0]) == ([], ["(= result (- (+ x 7)))"])
    assert peak < 30_000_000, f"loading allocated {peak} bytes at its peak"
    for name in ("gone", "kept", "also_gone"):  # `(pop 3)` also closed the `(push 20000)`
        source = "\n".join([*prefix, *block[:-1], f"(assert (= result ({name} x)))"]) + "\n"
        units, errors = load(source)
        assert units == [], name
        assert len(errors) == 1, name
        assert f"unknown constant {name}" in str(errors[0])


def test_a_shared_helper_that_fails_leaves_no_named_term_behind() -> None:
    source = smt(
        """
        (define-fun bad () Int (! (> 1 0) :named p))
        (set-info :custodes-function "f")
        (declare-const p Bool)
        (declare-const result Bool)
        (assert (= result p))
        """
    )
    units, errors = load(source)
    (error,) = errors
    assert error.line == 1
    assert "sort mismatch" in str(error)
    # `p` was not left behind as a shared name, so the block may declare it.
    assert [param.name for param in units[0].spec.params] == ["p"]
    assert sources(units[0]) == ([], ["(= result p)"])


def test_push_and_pop_are_scoped_per_block() -> None:
    units, errors = load(
        smt(
            """
            (set-info :custodes-function "a")
            (declare-const result Int)
            (push 1)
            (assert (= result 1))
            (set-info :custodes-function "b")
            (declare-const result Int)
            (pop 1)
            (assert (= result 2))
            """
        )
    )
    assert [u.spec.name for u in units] == ["a"]
    assert len(errors) == 1
    assert "`b`" in str(errors[0])
    assert "no matching `push`" in str(errors[0])


# ---------------------------------------------------------------------------
# Strict loader, determinism, serialisation
# ---------------------------------------------------------------------------


def test_strict_loader_returns_units_or_raises_the_first_error() -> None:
    assert [u.spec.name for u in load_smtlib_source(THREE_BLOCKS)] == ["inc", "dec", "neg"]
    broken = THREE_BLOCKS.replace("(declare-const b Bool)", "(declare-const b (Array Int Int))")
    with pytest.raises(SpecParseError, match="unsupported sort") as info:
        load_smtlib_source(broken, origin="x.smt2")
    assert info.value.line == line_of(broken, "Array")
    assert info.value.path == "x.smt2"
    with pytest.raises(SpecParseError, match="never closed"):
        load_smtlib_source("(assert (> x 0)")
    assert load_smtlib_source("") == []


def test_loading_is_deterministic_and_specs_round_trip_through_json() -> None:
    source = (FIXTURES / "smt_lists.smt2").read_text(encoding="utf-8")
    first = [u.model_dump_json() for u in load_smtlib_source(source, origin="lists.smt2")]
    second = [u.model_dump_json() for u in load_smtlib_source(source, origin="lists.smt2")]
    assert first == second
    for unit in load_smtlib_source(source):
        assert FunctionUnit.model_validate_json(unit.model_dump_json()) == unit


# ---------------------------------------------------------------------------
# Registry, paths and fixture files
# ---------------------------------------------------------------------------


def test_smtlib_adapter_satisfies_the_protocol() -> None:
    adapter: SpecAdapter = SmtLibAdapter()
    assert adapter.suffixes == (".smt2", ".smt")


def test_registry_maps_smt_suffixes_to_the_smtlib_adapter() -> None:
    assert ADAPTER_REGISTRY[".smt2"] == "custodes.adapters.smtlib_adapter:SmtLibAdapter"
    assert ADAPTER_REGISTRY[".smt"] == "custodes.adapters.smtlib_adapter:SmtLibAdapter"
    for name in ("x.smt2", "x.smt", "X.SMT2", "dir/y.Smt"):
        assert isinstance(adapter_for(Path(name)), SmtLibAdapter)
    assert ADAPTER_REGISTRY[".py"] == "custodes.adapters.python_adapter:PythonAdapter"


def test_withdraw_fixture_loads_from_disk_and_matches_the_python_spec() -> None:
    path = FIXTURES / "smt_withdraw.smt2"
    result = load_path(path)
    assert result.errors == []
    (unit,) = result.units
    assert unit.spec.name == "withdraw"
    assert unit.spec.location == SourceSpan(path=str(path), line=3)
    assert all(c.location and c.location.path == str(path) for c in unit.spec.preconditions)
    assert unit.spec.meta.domain_bounds == {"balance": (0, 1000), "amount": (1, 1000)}
    (py_unit,) = load_python_source(PY_WITHDRAW)
    py, sm = _shared_encodings(py_unit.spec, unit.spec)
    r = py.fresh_result("r")
    prove(py.precondition() == sm.precondition())
    prove(py.postcondition(r) == sm.postcondition(r))


def test_lists_fixture_has_three_blocks_with_shared_and_local_helpers() -> None:
    path = FIXTURES / "smt_lists.smt2"
    result = SmtLibAdapter().load_path(path)
    assert result.errors == []
    list_max, is_sorted, greet = result.units
    assert [u.spec.name for u in result.units] == ["list_max", "is_sorted", "greet"]
    assert list_max.spec.params == [Param(name="xs", type=seq_of(INT))]
    assert [c.label for c in list_max.spec.postconditions] == ["post_upper_bound", "post_attained"]
    assert list_max.spec.postconditions[0].source == (
        "(forall ((i Int)) (=> (and (<= 0 i) (< i (seq.len xs))) (>= result (seq.nth xs i))))"
    )
    assert is_sorted.spec.return_type == BOOL
    assert is_sorted.spec.postconditions[0].source == (
        "(= result (forall ((i Int)) (=> (and (<= 0 i) (and (<= 0 (+ i 1)) "
        "(< (+ i 1) (seq.len xs)))) (<= (seq.nth xs i) (seq.nth xs (+ i 1))))))"
    )
    assert greet.spec.params == [Param(name="name", type=STR)]
    assert [c.label for c in greet.spec.preconditions] == ["requires_name"]
    assert greet.spec.meta.nondeterministic is False

    # The specs mean what they say (real Z3 queries over the loaded clauses).
    enc = encode_spec(list_max.spec)
    xs = enc.inputs["xs"]
    prove(z3.Implies(z3.And(enc.precondition(), enc.postcondition()), enc.result >= xs[0]))
    enc = encode_spec(greet.spec)
    prove(
        z3.Implies(
            z3.And(enc.precondition(), enc.postcondition()),
            z3.Length(enc.result) == z3.Length(enc.inputs["name"]) + 8,
        )
    )
    # is_sorted never reads xs[-1] (unspecified in Z3): a one-element list is sorted.
    enc = encode_spec(is_sorted.spec)
    xs = enc.inputs["xs"]
    for values, expected in (([5], True), ([1, 2, 2], True), ([], True), ([2, 1], False)):
        literal = z3.Empty(z3.SeqSort(z3.IntSort()))
        for value in values:
            literal = z3.Concat(literal, z3.Unit(z3.IntVal(value)))
        prove(z3.Implies(z3.And(xs == literal, enc.postcondition()), enc.result == expected))


def test_marker_less_fixture_is_named_after_the_file_and_uses_reals() -> None:
    path = FIXTURES / "smt_clamp.smt2"
    (unit,) = load_path(path).units
    assert unit.spec.name == "smt_clamp"
    assert [p.name for p in unit.spec.params] == ["x", "lo", "hi"]
    assert unit.spec.return_type == REAL
    assert unit.spec.uses_real_abstraction
    enc = encode_spec(unit.spec)
    x, lo, hi = (enc.inputs[n] for n in ("x", "lo", "hi"))
    assumptions = z3.And(enc.precondition(), enc.postcondition(), lo == 0, hi == 10, x == 4)
    prove(z3.Implies(assumptions, enc.result == 4))


def test_fixture_with_a_broken_block_loads_the_others() -> None:
    path = FIXTURES / "smt_partial_errors.smt2"
    result = load_path(path)
    assert [u.spec.name for u in result.units] == ["double", "negate"]
    (error,) = result.errors
    source = path.read_text(encoding="utf-8")
    assert error.path == str(path)
    assert error.line == line_of(source, "(Array Int Int)")
    assert "`lookup`" in str(error)


def test_unreadable_files_are_adapter_errors(tmp_path: Path) -> None:
    with pytest.raises(AdapterError, match=r"missing\.smt2"):
        SmtLibAdapter().load_path(tmp_path / "missing.smt2")
    binary = tmp_path / "binary.smt2"
    binary.write_bytes(b"(declare-const x Int)\n\xff\xfe\n")
    with pytest.raises(AdapterError, match=r"binary\.smt2"):
        load_path(binary)


def test_load_path_accepts_strings_and_reports_the_path_as_given(tmp_path: Path) -> None:
    file = tmp_path / "abs_spec.smt"
    file.write_text("(declare-const x Int)\n(declare-const result Int)\n(assert (>= result 0))\n")
    (unit,) = SmtLibAdapter().load_path(str(file)).units
    assert unit.spec.name == "abs_spec"
    assert unit.spec.postconditions[0].location == SourceSpan(path=str(file), line=3)


@pytest.mark.fresh_process
def test_loading_leaves_no_definitions_in_z3s_main_context() -> None:
    """A later query's model holds only its own symbols, whatever was loaded before (ADR 0019).

    Z3 stores the ``define-fun`` helpers and ``:named`` names of the text it parses in the
    context that parses it, and translating any term out of that context copies them into the
    target.  Every query is built in the main context and solved in a fresh one, so a parse
    there gave every later query (and its model) these definitions.  The adapter parses in a
    private context and compares Z3's reading there.  Runs in a fresh interpreter: other tests
    may parse in the main context themselves.
    """
    source = (
        "(define-fun nonneg ((a Int)) Bool (>= a 0))\n"  # a helper shared by all blocks
        + SMT_WITHDRAW
        + smt(
            """
            (set-info :custodes-function "double")
            (declare-const v Int)
            (declare-const result Int)
            (define-fun twice ((a Int)) Int (* 2 a))
            (assert (! (nonneg v) :named pre_v))
            (assert (! (= result (twice v)) :named post_twice))
            """
        )
    )
    units, errors = load(source)
    assert errors == []
    assert [unit.spec.name for unit in units] == ["withdraw", "double"]
    x, y = z3.Ints("x y")
    s = z3.String("s")
    printable = z3.Star(z3.Range(" ", "~"))
    outcome = check([x - y == 1, z3.InRe(s, printable)], CONFIG)
    assert outcome.status is SolverStatus.SAT
    assert outcome.model is not None
    assert sorted(str(d) for d in outcome.model.decls()) == ["s", "x", "y"]
