"""Tests for the static Python spec adapter and the adapter registry.

:mod:`custodes.adapters.python_adapter` reads contracts with ``ast`` only; it
never imports or executes the module.  Covered: every decorator spelling
(bare, ``custodes.x``, module aliases, renamed imports, ``custodes.contracts``),
foreign decorators of the same name, docstring contracts, ``@spec_meta``
literal reading, module constants, source locations, ``Implementation``
exactness, skipping of uncontracted / nested / method functions, per-function
error collection with correct lines, the strict loader and the registry in
:mod:`custodes.adapters.base`.
"""

from __future__ import annotations

import ast
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest

from custodes.adapters.base import (
    ADAPTER_REGISTRY,
    AdapterResult,
    SpecAdapter,
    adapter_for,
    load_path,
    read_text,
)
from custodes.adapters.python_adapter import PythonAdapter, load_python_source
from custodes.errors import AdapterError, SpecParseError
from custodes.ir.evaluator import all_hold
from custodes.ir.schema import (
    BOOL,
    INT,
    REAL,
    STR,
    ClauseKind,
    Const,
    FunctionUnit,
    Param,
    SpecMeta,
    iter_subexpressions,
    seq_of,
)

ORIGIN = "pkg/bank.py"


def src(text: str) -> str:
    """Dedent a fixture module and drop the leading newline."""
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


def load(source: str, origin: str | None = ORIGIN) -> AdapterResult:
    return PythonAdapter().load_source(source, origin=origin)


def only_unit(source: str) -> FunctionUnit:
    result = load(source)
    assert result.errors == []
    assert len(result.units) == 1
    return result.units[0]


def texts(unit: FunctionUnit) -> tuple[list[str], list[str]]:
    return (
        [c.source for c in unit.spec.preconditions],
        [c.source for c in unit.spec.postconditions],
    )


WITHDRAW = src(
    '''
    from custodes import ensures, requires


    @requires("balance >= 0")
    @requires("amount > 0")
    @ensures("result >= 0")
    @ensures("implies(amount <= balance, result == balance - amount)")
    @ensures("implies(amount > balance, result == balance)")
    def withdraw(balance: int, amount: int) -> int:
        """Withdraw if the balance allows it."""
        if amount <= balance:
            return balance - amount
        return balance
    '''
)


# ---------------------------------------------------------------------------
# Decorator contracts
# ---------------------------------------------------------------------------


def test_reads_the_specs_md_example_with_clauses_in_source_order() -> None:
    unit = only_unit(WITHDRAW)
    spec = unit.spec
    assert spec.name == "withdraw"
    assert spec.params == [Param(name="balance", type=INT), Param(name="amount", type=INT)]
    assert spec.return_type == INT
    assert texts(unit) == (
        ["balance >= 0", "amount > 0"],
        [
            "result >= 0",
            "implies(amount <= balance, result == balance - amount)",
            "implies(amount > balance, result == balance)",
        ],
    )
    assert {c.kind for c in spec.preconditions} == {ClauseKind.REQUIRES}
    assert {c.kind for c in spec.postconditions} == {ClauseKind.ENSURES}
    assert all(c.expr is not None and c.expr.type == BOOL for c in spec.postconditions)


def test_loaded_clauses_evaluate_like_the_contract() -> None:
    spec = only_unit(WITHDRAW).spec
    assert all_hold(spec.preconditions, {"balance": 5, "amount": 2})
    assert not all_hold(spec.preconditions, {"balance": 5, "amount": 0})
    assert all_hold(spec.postconditions, {"balance": 5, "amount": 2, "result": 3})
    assert not all_hold(spec.postconditions, {"balance": 5, "amount": 9, "result": 0})


@pytest.mark.parametrize(
    ("imports", "pre", "post"),
    [
        ("from custodes import requires, ensures", "requires", "ensures"),
        ("import custodes", "custodes.requires", "custodes.ensures"),
        ("import custodes as sa", "sa.requires", "sa.ensures"),
        ("from custodes import requires as pre, ensures as post", "pre", "post"),
        ("from custodes.contracts import requires, ensures", "requires", "ensures"),
        (
            "import custodes.contracts",
            "custodes.contracts.requires",
            "custodes.contracts.ensures",
        ),
        ("import custodes.contracts as c", "c.requires", "c.ensures"),
        ("from custodes import contracts", "contracts.requires", "contracts.ensures"),
        ("from custodes import contracts as k", "k.requires", "k.ensures"),
        ("from custodes import *", "requires", "ensures"),
        ("", "requires", "ensures"),  # no import: canonical names are still recognised
    ],
)
def test_recognises_every_decorator_spelling(imports: str, pre: str, post: str) -> None:
    source = (
        f"{imports}\n\n"
        f"@{pre}('x > 0')\n"
        f"@{post}('result > x')\n"
        "def inc(x: int) -> int:\n"
        "    return x + 1\n"
    )
    unit = only_unit(source)
    assert texts(unit) == (["x > 0"], ["result > x"])


def test_invariant_decorator_becomes_postcondition_after_ensures() -> None:
    unit = only_unit(
        src(
            """
            import custodes as sa

            @sa.invariant("result >= 0")
            @sa.ensures("result == abs(x)")
            def absolute(x: int) -> int:
                return abs(x)
            """
        )
    )
    kinds = [(c.kind, c.source) for c in unit.spec.postconditions]
    assert kinds == [
        (ClauseKind.ENSURES, "result == abs(x)"),
        (ClauseKind.INVARIANT, "result >= 0"),
    ]


def test_clause_given_as_expr_keyword_and_implicit_concatenation() -> None:
    unit = only_unit(
        src(
            """
            from custodes import requires, ensures

            @requires(expr="x > 0")
            @ensures(
                "result > x "
                "and result < x + 2"
            )
            def inc(x: int) -> int:
                return x + 1
            """
        )
    )
    assert texts(unit) == (["x > 0"], ["result > x and result < x + 2"])


def test_foreign_decorators_with_contract_names_are_not_contracts() -> None:
    result = load(
        src(
            """
            from icontract import ensures, require
            from deal import pre as requires

            @requires(lambda x: x > 0)
            @ensures(lambda result: result > 0)
            def f(x: int) -> int:
                return x
            """
        )
    )
    assert result.units == []
    assert result.errors == []


def test_other_decorators_are_kept_in_source_but_ignored_for_the_spec() -> None:
    source = src(
        """
        import functools
        from custodes import ensures

        @functools.lru_cache(maxsize=None)
        @ensures("result == x * x")
        def square(x: int) -> int:
            return x * x
        """
    )
    unit = only_unit(source)
    assert texts(unit) == ([], ["result == x * x"])
    assert unit.implementation is not None
    assert unit.implementation.function_source.startswith("@functools.lru_cache")


def test_supported_parameter_types_are_read_from_annotations() -> None:
    unit = only_unit(
        src(
            """
            from typing import List
            from custodes import ensures

            @ensures("len(result) == len(name)")
            def f(xs: list[int], ys: List[float], flag: bool, ratio: float, name: str) -> "str":
                return name
            """
        )
    )
    assert unit.spec.param_types == {
        "xs": seq_of(INT),
        "ys": seq_of(REAL),
        "flag": BOOL,
        "ratio": REAL,
        "name": STR,
    }
    assert unit.spec.return_type == STR


# ---------------------------------------------------------------------------
# Docstring contracts
# ---------------------------------------------------------------------------


DOCSTRING_MODULE = src(
    '''
    from custodes import ensures

    @ensures("result >= 0")
    def clamp(x: int, lo: int, hi: int) -> int:
        """Clamp x into [lo, hi].

        requires: lo <= hi
        :requires: lo >= 0
        ensures: lo <= result <= hi
        :invariant: result >= lo
        Requires: this capitalised prose line is not a contract
        Prose that mentions requires: in the middle is not a contract either.
        """
        return max(lo, min(x, hi))
    '''
)


def test_reads_docstring_contracts_with_and_without_leading_colon() -> None:
    unit = only_unit(DOCSTRING_MODULE)
    pre, post = texts(unit)
    assert pre == ["lo <= hi", "lo >= 0"]
    assert post == ["result >= 0", "lo <= result <= hi", "result >= lo"]
    assert [c.kind for c in unit.spec.postconditions] == [
        ClauseKind.ENSURES,
        ClauseKind.ENSURES,
        ClauseKind.INVARIANT,
    ]


def test_docstring_clauses_carry_their_own_line_numbers() -> None:
    unit = only_unit(DOCSTRING_MODULE)
    lines = {c.source: c.location.line for c in unit.spec.preconditions if c.location}
    assert lines == {
        "lo <= hi": line_of(DOCSTRING_MODULE, "requires: lo <= hi"),
        "lo >= 0": line_of(DOCSTRING_MODULE, ":requires: lo >= 0"),
    }
    invariant = unit.spec.postconditions[-1]
    assert invariant.location is not None
    assert invariant.location.line == line_of(DOCSTRING_MODULE, ":invariant:")
    assert invariant.location.path == ORIGIN


def test_docstring_only_function_is_spec_d() -> None:
    source = src(
        '''
        def half(n: int) -> int:
            """requires: n % 2 == 0
            ensures: result * 2 == n"""
            return n // 2
        '''
    )
    unit = only_unit(source)
    assert texts(unit) == (["n % 2 == 0"], ["result * 2 == n"])
    assert unit.spec.preconditions[0].location is not None
    assert unit.spec.preconditions[0].location.line == line_of(source, "requires: n % 2")
    assert unit.spec.postconditions[0].location is not None
    assert unit.spec.postconditions[0].location.line == line_of(source, "ensures: result")


def test_docstring_with_escaped_newline_still_locates_clause_lines() -> None:
    source = src(
        '''
        def f(x: int) -> int:
            """First line.\\nStill the first source line.

            ensures: result == x
            """
            return x
        '''
    )
    unit = only_unit(source)
    location = unit.spec.postconditions[0].location
    assert location is not None
    assert location.line == line_of(source, "ensures: result == x")


def test_empty_docstring_clause_is_an_error_on_its_line() -> None:
    source = src(
        '''
        def f(x: int) -> int:
            """
            requires:
            """
            return x
        '''
    )
    result = load(source)
    assert result.units == []
    assert len(result.errors) == 1
    assert result.errors[0].line == line_of(source, "requires:")


# ---------------------------------------------------------------------------
# @spec_meta
# ---------------------------------------------------------------------------


def test_reads_spec_meta_literals_including_negative_bounds_and_lists() -> None:
    unit = only_unit(
        src(
            """
            from custodes import ensures, spec_meta

            @spec_meta(nondeterministic=True, domain_bounds={"n": (-10, 10), "m": [0, +5]})
            @ensures("result >= n - m")
            def pick(n: int, m: int) -> int:
                return n
            """
        )
    )
    assert unit.spec.meta == SpecMeta(
        nondeterministic=True, domain_bounds={"n": (-10, 10), "m": (0, 5)}
    )


def test_spec_meta_defaults_and_explicit_none() -> None:
    unit = only_unit(
        src(
            """
            import custodes

            @custodes.spec_meta(domain_bounds=None)
            @custodes.ensures("result == n")
            def ident(n: int) -> int:
                return n
            """
        )
    )
    assert unit.spec.meta == SpecMeta()


def test_stacked_spec_meta_is_merged() -> None:
    unit = only_unit(
        src(
            """
            from custodes import ensures, spec_meta

            @spec_meta(domain_bounds={"a": (0, 1)})
            @ensures("result == a")
            @spec_meta(nondeterministic=True, domain_bounds={"b": (2, 3)})
            def f(a: int, b: int) -> int:
                return a
            """
        )
    )
    assert unit.spec.meta == SpecMeta(
        nondeterministic=True, domain_bounds={"a": (0, 1), "b": (2, 3)}
    )


@pytest.mark.parametrize(
    "arguments",
    [
        "domain_bounds={'n': (0, LIMIT)}",
        "domain_bounds=dict(n=(0, 1))",
        "nondeterministic=flag()",
        "nondeterministic='yes'",
        "domain_bounds={'n': (0, 1, 2)}",
        "domain_bounds={'n': (0.5, 1)}",
        "domain_bounds={'n': (True, 1)}",
        "domain_bounds={**other}",
        "unknown=True",
        "True",
        "domain_bounds={'n': (0, 1)}, nondeterministic=-True",
    ],
)
def test_bad_spec_meta_argument_is_an_error_on_the_decorator_line(arguments: str) -> None:
    source = (
        "from custodes import ensures, spec_meta\n"
        "LIMIT = 9\n"
        "\n"
        f"@spec_meta({arguments})\n"
        "@ensures('result == n')\n"
        "def f(n: int) -> int:\n"
        "    return n\n"
    )
    result = load(source)
    assert result.units == []
    assert len(result.errors) == 1
    assert result.errors[0].line == 4
    assert result.errors[0].path == ORIGIN


def test_domain_bounds_on_a_non_int_parameter_is_an_error_on_the_spec_meta_line() -> None:
    source = src(
        """
        from custodes import ensures, spec_meta

        @ensures("result == s")
        @spec_meta(domain_bounds={"s": (0, 1)})
        def f(s: str) -> str:
            return s
        """
    )
    result = load(source)
    assert len(result.errors) == 1
    assert result.errors[0].line == line_of(source, "@spec_meta")
    assert "`s`" in str(result.errors[0])


def test_domain_bound_error_points_at_the_spec_meta_that_introduced_it() -> None:
    source = src(
        """
        from custodes import ensures, spec_meta

        @spec_meta(domain_bounds={"a": (0, 1)})
        @ensures("result == a")
        @spec_meta(domain_bounds={"s": (0, 1)})
        def f(a: int, s: str) -> int:
            return a
        """
    )
    (error,) = load(source).errors
    assert error.line == line_of(source, "@spec_meta", occurrence=2)


def test_function_with_only_spec_meta_is_not_spec_d() -> None:
    result = load(
        src(
            """
            from custodes import spec_meta

            @spec_meta(nondeterministic=True)
            def f(n: int) -> int:
                return n
            """
        )
    )
    assert result.units == []
    assert result.errors == []


# ---------------------------------------------------------------------------
# Module constants
# ---------------------------------------------------------------------------


CONSTANTS_MODULE = src(
    """
    from custodes import ensures, requires

    MAX_BALANCE = 1_000
    MIN_BALANCE = -50
    RATE: float = 0.25
    NEG_RATE = -1.5
    ENABLED = True
    CURRENCY: str = "EUR"
    A = B = 7
    POSITIVE = +3
    BIG = 1e400
    COUNTER = 0
    COUNTER += 1
    CHANGED = 1
    CHANGED = compute()
    LATE = 1
    LATE = 2
    BUMPED = 5
    NOT_LITERAL = [1, 2]
    NAME_COPY = MAX_BALANCE
    result = 3
    if True:
        CONDITIONAL = 4


    def bump() -> None:
        global BUMPED
        BUMPED = 6


    @requires("MIN_BALANCE <= balance <= MAX_BALANCE")
    @ensures("result == balance")
    def keep(balance: int) -> int:
        return balance
    """
)


def test_module_literal_constants_are_collected() -> None:
    unit = only_unit(CONSTANTS_MODULE)
    assert unit.implementation is not None
    assert unit.implementation.constants == {
        "MAX_BALANCE": 1000,
        "MIN_BALANCE": -50,
        "RATE": 0.25,
        "NEG_RATE": -1.5,
        "ENABLED": True,
        "CURRENCY": "EUR",
        "A": 7,
        "B": 7,
        "POSITIVE": 3,
        "LATE": 2,
    }


def test_constants_are_inlined_into_clauses() -> None:
    unit = only_unit(CONSTANTS_MODULE)
    pre = unit.spec.preconditions[0]
    assert pre.expr is not None
    consts = [n.value for n in iter_subexpressions(pre.expr) if isinstance(n, Const)]
    assert consts == [-50, 1000]
    assert all_hold(unit.spec.preconditions, {"balance": 1000})
    assert not all_hold(unit.spec.preconditions, {"balance": 1001})


def test_clause_referencing_a_non_constant_name_is_an_error() -> None:
    source = src(
        """
        from custodes import requires

        LIMITS = [1, 2]

        @requires("x < LIMITS")
        def f(x: int) -> int:
            return x
        """
    )
    result = load(source)
    assert result.units == []
    assert result.errors[0].line == line_of(source, "@requires")
    assert "LIMITS" in str(result.errors[0])


# ---------------------------------------------------------------------------
# Locations and implementation
# ---------------------------------------------------------------------------


def test_clause_locations_point_at_their_decorator_lines() -> None:
    unit = only_unit(WITHDRAW)
    pre_lines = [c.location.line for c in unit.spec.preconditions if c.location]
    post_lines = [c.location.line for c in unit.spec.postconditions if c.location]
    assert pre_lines == [
        line_of(WITHDRAW, '"balance >= 0"'),
        line_of(WITHDRAW, '"amount > 0"'),
    ]
    assert post_lines == [
        line_of(WITHDRAW, '"result >= 0"'),
        line_of(WITHDRAW, "amount <= balance, result"),
        line_of(WITHDRAW, "amount > balance, result"),
    ]
    assert all(c.location and c.location.path == ORIGIN for c in unit.spec.preconditions)
    assert unit.spec.location is not None
    assert unit.spec.location.line == line_of(WITHDRAW, "def withdraw")
    assert unit.spec.location.path == ORIGIN


def test_implementation_has_exact_function_source_and_def_line() -> None:
    unit = only_unit(WITHDRAW)
    impl = unit.implementation
    assert impl is not None
    assert impl.function_name == "withdraw"
    assert impl.module_source == WITHDRAW
    assert impl.module_path == ORIGIN
    assert impl.lineno == line_of(WITHDRAW, "def withdraw")
    first = line_of(WITHDRAW, "@requires")
    expected = "".join(WITHDRAW.splitlines(keepends=True)[first - 1 :])
    assert impl.function_source == expected
    assert impl.function_ast().name == "withdraw"


def test_function_source_keeps_comments_between_decorators_and_stops_at_the_body_end() -> None:
    source = src(
        """
        from custodes import ensures, requires

        @requires("x > 0")
        # a comment between decorators
        @ensures("result > 0")
        def f(x: int) -> int:
            y = x  # body
            return y
        # trailing comment, not part of f


        def g(x: int) -> int:
            return x
        """
    )
    impl = only_unit(source).implementation
    assert impl is not None
    assert impl.function_source == (
        '@requires("x > 0")\n'
        "# a comment between decorators\n"
        '@ensures("result > 0")\n'
        "def f(x: int) -> int:\n"
        "    y = x  # body\n"
        "    return y\n"
    )


def test_units_come_in_source_order_and_uncontracted_functions_are_skipped() -> None:
    source = src(
        """
        from custodes import ensures

        def helper(x: int) -> int:
            return x

        @ensures("result == 1")
        def one() -> int:
            return 1

        class Account:
            @ensures("result == 0")
            def method(self) -> int:
                return 0

        def outer() -> int:
            @ensures("result == 2")
            def nested() -> int:
                return 2
            return nested()

        @ensures("result == 3")
        def three() -> int:
            return 3
        """
    )
    result = load(source)
    assert [u.spec.name for u in result.units] == ["one", "three"]
    assert result.units[0].spec.params == []
    # ADAPTER-SILENT-DROP: contracts on a method or a nested function are not audited,
    # but they are reported (one error each, in source order), never dropped silently.
    assert [(e.line, str(e).partition(": ")[2].partition(":")[0]) for e in result.errors] == [
        (line_of(source, "def method"), "`Account.method`"),
        (line_of(source, "def nested"), "`outer.<locals>.nested`"),
    ]


def test_crlf_sources_keep_line_numbers_and_function_source() -> None:
    source = WITHDRAW.replace("\n", "\r\n")
    unit = only_unit(source)
    impl = unit.implementation
    assert impl is not None
    assert impl.lineno == line_of(WITHDRAW, "def withdraw")
    assert impl.function_source.startswith('@requires("balance >= 0")\r\n')
    assert impl.function_ast().name == "withdraw"


# ---------------------------------------------------------------------------
# Error collection
# ---------------------------------------------------------------------------


BROKEN_MODULE = src(
    """
    from custodes import ensures, requires

    @requires("x > 0")
    @ensures("result >")
    def bad_clause(x: int) -> int:
        return x

    @ensures("result == x")
    def bad_annotation(x: int,
                       d: dict[str, int]) -> int:
        return x

    @requires("x > 0")
    def ok(x: int) -> int:
        return x

    @ensures("result > 0")
    def no_return_type(x: int):
        return x

    @requires(some_variable)
    def non_literal(x: int) -> int:
        return x

    @requires
    def not_called(x: int) -> int:
        return x

    @requires("result > 0")
    def result_in_precondition(x: int) -> int:
        return x

    @ensures("result > 0")
    async def asynchronous(x: int) -> int:
        return x

    @requires("x > 0")
    def star_args(*x: int) -> int:
        return 1

    @requires("x > 0")
    def ok_too(x: int) -> int:
        return x
    """
)


def test_errors_are_collected_per_function_while_other_functions_load() -> None:
    result = load(BROKEN_MODULE)
    assert [u.spec.name for u in result.units] == ["ok", "ok_too"]
    assert all(isinstance(e, SpecParseError) for e in result.errors)
    assert all(e.path == ORIGIN for e in result.errors)
    assert [e.line for e in result.errors] == [
        line_of(BROKEN_MODULE, '@ensures("result >")'),
        line_of(BROKEN_MODULE, "d: dict[str, int]"),
        line_of(BROKEN_MODULE, "def no_return_type"),
        line_of(BROKEN_MODULE, "@requires(some_variable)"),
        line_of(BROKEN_MODULE, "def not_called") - 1,  # the bare `@requires` line
        line_of(BROKEN_MODULE, '@requires("result > 0")'),
        line_of(BROKEN_MODULE, "async def asynchronous"),
        line_of(BROKEN_MODULE, "def star_args"),
    ]


def test_error_messages_name_the_function() -> None:
    result = load(BROKEN_MODULE)
    names = [
        "bad_clause",
        "bad_annotation",
        "no_return_type",
        "non_literal",
        "not_called",
        "result_in_precondition",
        "asynchronous",
        "star_args",
    ]
    for error, name in zip(result.errors, names, strict=True):
        assert str(error).count(f"`{name}`:") == 1, str(error)


def test_syntax_error_is_one_file_level_error() -> None:
    source = (
        "from custodes import requires\n\n@requires('x > 0')\ndef f(x: int) -> int\n    return x\n"
    )
    result = load(source)
    assert result.units == []
    assert len(result.errors) == 1
    assert result.errors[0].line == 4
    assert result.errors[0].path == ORIGIN


def test_redefined_function_reports_the_shadowed_definition() -> None:
    source = src(
        """
        from custodes import ensures

        @ensures("result == 1")
        def f() -> int:
            return 1

        @ensures("result == 2")
        def f() -> int:
            return 2
        """
    )
    result = load(source)
    assert len(result.units) == 1
    assert texts(result.units[0]) == ([], ["result == 2"])
    assert len(result.errors) == 1
    assert result.errors[0].line == line_of(source, "def f", occurrence=1)
    assert "redefined" in str(result.errors[0])


# ---------------------------------------------------------------------------
# No execution
# ---------------------------------------------------------------------------


def test_module_is_never_imported_or_executed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "executed.txt"
    source = src(
        f"""
        import module_that_does_not_exist_anywhere
        from custodes import ensures

        print("side effect at import")
        open({str(marker)!r}, "w").write("ran")
        raise SystemExit("this module must not run")

        @ensures("result == x + 1")
        def inc(x: int) -> int:
            return x + 1
        """
    )
    unit = only_unit(source)
    assert unit.spec.name == "inc"
    assert not marker.exists()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


# ---------------------------------------------------------------------------
# Strict loader
# ---------------------------------------------------------------------------


def test_strict_loader_returns_all_units() -> None:
    units = load_python_source(WITHDRAW)
    assert [u.spec.name for u in units] == ["withdraw"]
    assert units[0].implementation is not None
    assert units[0].implementation.module_path is None


def test_strict_loader_raises_the_first_error() -> None:
    with pytest.raises(SpecParseError) as info:
        load_python_source(BROKEN_MODULE, origin=ORIGIN)
    assert info.value.line == line_of(BROKEN_MODULE, '@ensures("result >")')
    assert info.value.path == ORIGIN


def test_strict_loader_filters_by_function_name() -> None:
    units = load_python_source(BROKEN_MODULE, fn_name="ok_too")
    assert [u.spec.name for u in units] == ["ok_too"]


def test_strict_loader_raises_the_error_of_the_requested_function() -> None:
    with pytest.raises(SpecParseError, match="non_literal") as info:
        load_python_source(BROKEN_MODULE, origin=ORIGIN, fn_name="non_literal")
    assert info.value.line == line_of(BROKEN_MODULE, "@requires(some_variable)")


@pytest.mark.parametrize("missing", ["nope", "helper"])
def test_strict_loader_unknown_or_uncontracted_function_is_an_error(missing: str) -> None:
    source = WITHDRAW + "\n\ndef helper(x: int) -> int:\n    return x\n"
    with pytest.raises(SpecParseError, match=f"`{missing}`"):
        load_python_source(source, fn_name=missing)


def test_strict_loader_raises_file_level_syntax_errors_even_with_a_filter() -> None:
    with pytest.raises(SpecParseError, match="syntax"):
        load_python_source("def f(:\n", fn_name="f")


# ---------------------------------------------------------------------------
# Paths and registry
# ---------------------------------------------------------------------------


def test_python_adapter_satisfies_the_protocol() -> None:
    adapter: SpecAdapter = PythonAdapter()
    assert adapter.suffixes == (".py",)


def test_registry_maps_py_suffix_to_python_adapter() -> None:
    assert ".py" in ADAPTER_REGISTRY
    assert isinstance(adapter_for(Path("module.py")), PythonAdapter)
    assert isinstance(adapter_for(Path("MODULE.PY")), PythonAdapter)


def test_unknown_suffix_has_no_adapter() -> None:
    with pytest.raises(AdapterError, match=r"\.txt"):
        adapter_for(Path("notes.txt"))


def test_load_path_reads_a_file_with_path_in_locations(tmp_path: Path) -> None:
    file = tmp_path / "bank.py"
    file.write_text(WITHDRAW, encoding="utf-8")
    result = load_path(file)
    assert result.errors == []
    (unit,) = result.units
    assert unit.implementation is not None
    assert unit.implementation.module_path == str(file.resolve())
    assert unit.spec.location is not None
    assert unit.spec.location.path == str(file)
    assert all(c.location and c.location.path == str(file) for c in unit.spec.postconditions)


def test_load_path_honours_a_coding_cookie(tmp_path: Path) -> None:
    file = tmp_path / "latin.py"
    body = '# -*- coding: latin-1 -*-\nfrom custodes import ensures\n\n@ensures("result == \'é\'")\ndef e() -> str:\n    return "é"\n'
    file.write_bytes(body.encode("latin-1"))
    (unit,) = load_path(file).units
    assert unit.spec.postconditions[0].source == "result == 'é'"


def test_load_path_of_missing_file_is_an_adapter_error(tmp_path: Path) -> None:
    with pytest.raises(AdapterError, match=r"missing\.py"):
        load_path(tmp_path / "missing.py")


def test_load_path_of_undecodable_file_is_an_adapter_error(tmp_path: Path) -> None:
    file = tmp_path / "binary.py"
    file.write_bytes(b"x = '\xff\xfe\xfa'\n")
    with pytest.raises(AdapterError, match=r"binary\.py"):
        load_path(file)


def test_read_text_helper_for_adapters(tmp_path: Path) -> None:
    good = tmp_path / "spec.smt2"
    good.write_bytes(b"(assert true)\n")  # write_text would write \r\n on Windows
    assert read_text(good) == "(assert true)\n"
    bad = tmp_path / "bad.smt2"
    bad.write_bytes(b"\xff\xfe")
    with pytest.raises(AdapterError, match=r"bad\.smt2"):
        read_text(bad)
    with pytest.raises(AdapterError, match=r"absent\.smt2"):
        read_text(tmp_path / "absent.smt2")


def test_adapters_package_exposes_the_registry_api() -> None:
    import custodes.adapters as adapters

    assert adapters.adapter_for is adapter_for
    assert adapters.load_path is load_path
    assert adapters.ADAPTER_REGISTRY is ADAPTER_REGISTRY


# ---------------------------------------------------------------------------
# Regressions: hostile sources, walrus rebinding, locally defined decorator
# names, docstring continuation lines
# ---------------------------------------------------------------------------

GOOD_FUNCTION = (
    "from custodes import requires\n@requires('x > 0')\ndef f(x: int) -> int:\n    return x\n"
)


@pytest.mark.parametrize(
    "tail",
    [
        pytest.param("Y = " + "-" * 3000 + "1\n", id="deep-expression-3000"),
        pytest.param("Y = " + "-" * 7000 + "1\n", id="deep-expression-7000"),
        pytest.param("Y = '\ud800'\n", id="lone-surrogate-in-source"),
        pytest.param("Y = 1\x00\n", id="null-byte"),
    ],
)
def test_an_unparseable_module_is_one_file_level_error(tail: str) -> None:
    result = load(GOOD_FUNCTION + tail)
    assert result.units == []
    assert len(result.errors) == 1
    assert result.errors[0].path == ORIGIN


@pytest.mark.parametrize(
    ("function", "needle"),
    [
        pytest.param(
            "@requires('" + "-" * 7000 + "x > 0')\ndef g(x: int) -> int:\n    return x\n",
            "@requires('---",
            id="deep-clause-string",
        ),
        pytest.param(
            "@requires(" + "-" * 900 + "x)\ndef g(x: int) -> int:\n    return x\n",
            "@requires(---",
            id="deep-non-literal-decorator-argument",
        ),
        pytest.param(
            "@requires(\"x > 0 or '\\ud800' != 'a'\")\ndef g(x: int) -> int:\n    return x\n",
            '@requires("x > 0 or',
            id="clause-with-lone-surrogate",
        ),
        pytest.param(
            # (CPython's tokenizer allows at most 200 nested brackets)
            "@spec_meta(domain_bounds=" + "[" * 150 + "]" * 150 + ")\n"
            "@requires('x > 0')\ndef g(x: int) -> int:\n    return x\n",
            "@spec_meta",
            id="deep-spec-meta-literal",
        ),
        pytest.param(
            "@requires('x > 0')\ndef g(x: " + "-" * 900 + "int) -> int:\n    return x\n",
            "def g",
            id="deep-annotation",
        ),
    ],
)
def test_a_hostile_function_is_one_error_and_other_functions_still_load(
    function: str, needle: str
) -> None:
    source = "from custodes import requires, spec_meta\n" + GOOD_FUNCTION.split("\n", 1)[1]
    source += function
    result = load(source)
    assert [u.spec.name for u in result.units] == ["f"]
    assert len(result.errors) == 1
    error = result.errors[0]
    assert "`g`" in str(error)
    assert error.line == line_of(source, needle)


def test_a_deeply_nested_literal_constant_is_not_a_constant_but_the_file_loads() -> None:
    source = GOOD_FUNCTION + "DEEP = " + "[" * 150 + "]" * 150 + "\nLIMIT = 3\n"
    source += "@requires('x < LIMIT')\ndef g(x: int) -> int:\n    return x\n"
    result = load(source)
    assert result.errors == []
    assert [u.spec.name for u in result.units] == ["f", "g"]
    implementation = result.units[1].implementation
    assert implementation is not None
    assert implementation.constants == {"LIMIT": 3}


def test_a_walrus_in_a_module_level_comprehension_rebinds_a_constant() -> None:
    source = src(
        """
        from custodes import requires
        LIMIT = 10
        _ = [(LIMIT := i) for i in range(3)]

        @requires('x < LIMIT')
        def f(x: int) -> int:
            return LIMIT - x
        """
    )
    result = load(source)
    assert result.units == []
    assert len(result.errors) == 1
    assert "unknown name `LIMIT`" in str(result.errors[0])


@pytest.mark.parametrize(
    ("layout", "constants"),
    [
        pytest.param("LIMIT = 10\nfrom math import *\n", {}, id="star-import-after"),
        pytest.param(
            "LIMIT = 10\ntry:\n    from math import *\nexcept ImportError:\n    pass\n",
            {},
            id="nested-star-import-after",
        ),
        pytest.param("from math import *\nLIMIT = 10\n", {"LIMIT": 10}, id="star-import-before"),
        pytest.param(
            "LIMIT = 10\nfrom custodes import *\n", {"LIMIT": 10}, id="custodes-star-import"
        ),
    ],
)
def test_a_later_star_import_may_rebind_a_constant(layout: str, constants: dict[str, int]) -> None:
    """E4-STAR-IMPORT-REBIND: a star import after `LIMIT = 10` may rebind `LIMIT`."""
    source = layout + "from custodes import ensures\n\n"
    source += "@ensures('result == x')\ndef f(x: int) -> int:\n    return x\n"
    unit = only_unit(source)
    assert unit.implementation is not None
    assert unit.implementation.constants == constants


def test_comprehension_loop_variables_do_not_rebind_module_constants() -> None:
    source = src(
        """
        from custodes import requires
        LIMIT = 10
        _ = [LIMIT for LIMIT in range(3)]

        @requires('x < LIMIT')
        def f(x: int) -> int:
            return x
        """
    )
    unit = only_unit(source)
    assert unit.implementation is not None
    assert unit.implementation.constants == {"LIMIT": 10}


@pytest.mark.parametrize(
    "definition",
    [
        "def requires(role):\n    def deco(fn):\n        return fn\n    return deco\n",
        "requires = lambda role: (lambda fn: fn)\n",
        "class requires:\n    def __init__(self, role): ...\n    def __call__(self, fn): return fn\n",
    ],
)
def test_a_module_s_own_requires_is_not_a_custodes_contract(definition: str) -> None:
    source = definition + '\n@requires("admin")\ndef handler(x: int) -> int:\n    return x\n'
    result = load(source)
    assert result.units == []
    assert result.errors == []


def test_custodes_contracts_still_resolve_next_to_a_foreign_requires() -> None:
    source = src(
        """
        import custodes as sa

        def requires(role):
            return lambda fn: fn

        @requires("admin")
        @sa.requires("x > 0")
        def handler(x: int) -> int:
            return x
        """
    )
    unit = only_unit(source)
    assert texts(unit) == (["x > 0"], [])


def test_docstring_clause_continuation_lines_are_joined() -> None:
    source = src(
        '''
        def get(xs: list[int], i: int) -> int:
            """Return xs[i].

            requires: 0 <= i
                and i < len(xs)
            ensures: result == xs[i]
            """
            return xs[i]
        '''
    )
    unit = only_unit(source)
    assert texts(unit) == (["0 <= i and i < len(xs)"], ["result == xs[i]"])
    (clause,) = unit.spec.preconditions
    assert clause.location is not None
    assert clause.location.line == line_of(source, "requires: 0 <= i")
    assert clause.location.end_line == line_of(source, "and i < len(xs)")
    assert all_hold(unit.spec.preconditions, {"xs": [1, 2], "i": 1})
    assert not all_hold(unit.spec.preconditions, {"xs": [1, 2], "i": 2})


def test_docstring_clause_on_the_first_docstring_line_takes_continuations() -> None:
    source = src(
        '''
        def get(xs: list[int], i: int) -> int:
            """requires: 0 <= i
                and i < len(xs)
            """
            return xs[i]
        '''
    )
    assert texts(only_unit(source)) == (["0 <= i and i < len(xs)"], [])


def test_prose_after_a_docstring_clause_at_the_same_indentation_is_not_a_continuation() -> None:
    source = src(
        '''
        def f(x: int) -> int:
            """Do things.

            requires: x > 0
            The amount must be positive.
            """
            return x
        '''
    )
    assert texts(only_unit(source)) == (["x > 0"], [])


def test_an_invalid_continuation_is_reported_not_dropped() -> None:
    source = src(
        '''
        def f(x: int) -> int:
            """Do things.

            :requires: x > 0
                because negative amounts are invalid
            """
            return x
        '''
    )
    result = load(source)
    assert result.units == []
    assert len(result.errors) == 1
    assert result.errors[0].line == line_of(source, ":requires: x > 0")


def test_a_domain_bound_python_cannot_print_is_an_error_not_a_crash() -> None:
    """F8: a hex bound has no digit limit, but its value cannot be encoded or reported."""
    source = src(
        f"""
        from custodes import ensures, spec_meta

        @spec_meta(domain_bounds={{"n": (0, 0x{"f" * 4000})}})
        @ensures("result >= n")
        def inc(n: int) -> int:
            return n + 1
        """
    )
    (error,) = load(source).errors
    assert error.line == line_of(source, "@spec_meta")
    assert "digits" in str(error)


# ---------------------------------------------------------------------------
# Docstring continuation follows Python's docstring rules (tabs, comments)
# ---------------------------------------------------------------------------


def test_a_tab_indented_continuation_under_a_space_indented_clause_continues_it() -> None:
    """ADAPTER-DOCSTRING-TAB-CONTINUATION: tabs expand to 8 columns, as inspect.cleandoc does."""
    source = (
        "LIMIT = 10\n\n\n"
        "def clamp_up(x: int) -> int:\n"
        '    """Clamp.\n\n'
        "    requires: x >= -100 and x <= 100\n"
        "    ensures: result == max(x, 0)\n"
        "\t\tand result <= LIMIT\n"
        '    """\n'
        "    return max(x, 0)\n"
    )
    unit = only_unit(source)
    assert texts(unit) == (["x >= -100 and x <= 100"], ["result == max(x, 0) and result <= LIMIT"])
    (post,) = unit.spec.postconditions
    assert post.location is not None
    assert post.location.end_line == line_of(source, "and result <= LIMIT")
    assert not all_hold(unit.spec.postconditions, {"x": 50, "result": 50})


def test_docstring_indentation_counts_a_tab_as_up_to_eight_columns() -> None:
    # The clause line is indented by a tab (8 columns): a line with 5 spaces is
    # shallower (prose), one with a tab and 4 spaces (12 columns) is deeper.
    source = (
        "def f(x: int) -> int:\n"
        '\t"""Doc.\n\n'
        "\trequires: x > 0\n"
        "\t    and x < 10\n"
        "\tensures: result == x\n"
        "     Prose that is not part of the clause.\n"
        '\t"""\n'
        "\treturn x\n"
    )
    assert texts(only_unit(source)) == (["x > 0 and x < 10"], ["result == x"])


def test_a_comment_in_a_docstring_clause_ends_at_its_own_line() -> None:
    """CS-3: the continuation after a `#` comment is part of the clause, not commented out."""
    source = src(
        '''
        def clamp_small(x: int) -> int:
            """Clamp into the open interval (0, 10).

            ensures: result > 0  # strictly positive
                and result < 10  # and small
            requires: x != 0  # not zero
            """
            return 50
        '''
    )
    unit = only_unit(source)
    assert texts(unit) == (["x != 0  # not zero"], ["result > 0 and result < 10"])
    assert not all_hold(unit.spec.postconditions, {"x": 1, "result": 50})
    assert all_hold(unit.spec.postconditions, {"x": 1, "result": 5})


def test_a_hash_inside_a_string_in_a_docstring_clause_is_not_a_comment() -> None:
    source = src(
        '''
        def tag(s: str) -> str:
            """ensures: result != "#"
                and len(result) > 0  # never empty
            """
            return s + "!"
        '''
    )
    assert texts(only_unit(source)) == ([], ['result != "#" and len(result) > 0'])


# ---------------------------------------------------------------------------
# A string constant Python can hold but UTF-8 cannot (lone surrogate)
# ---------------------------------------------------------------------------


def test_a_clause_using_a_lone_surrogate_constant_is_an_error_not_a_crash() -> None:
    """SURROGATE-CONSTANT-CRASH: rejected like a lone-surrogate literal in the clause."""
    source = src(
        """
        from custodes import ensures, requires

        MARK = "\\ud800"

        @requires("len(s) <= len(MARK) + 2")
        @ensures("result == len(s)")
        def size(s: str) -> int:
            return len(s)

        @ensures('result != "\\\\ud800"')
        def other(s: str) -> str:
            return s
        """
    )
    result = load(source)
    assert result.units == []
    first, second = result.errors
    assert first.line == line_of(source, "@requires")
    assert "module constant `MARK`" in str(first)
    assert "lone surrogate" in str(first)
    assert second.line == line_of(source, "@ensures('result")
    assert "lone surrogate" in str(second)


def test_a_lone_surrogate_constant_no_clause_uses_stays_out_of_the_implementation() -> None:
    source = src(
        """
        from custodes import ensures

        MARK = "\\ud800"
        LIMIT = 3

        @ensures("result <= LIMIT")
        def f(x: int) -> int:
            return min(x, LIMIT)
        """
    )
    unit = only_unit(source)
    assert unit.implementation is not None
    assert unit.implementation.constants == {"LIMIT": 3}
    unit.implementation.model_dump_json()  # serialisable (it raised before)
    unit.model_dump_json()


# ---------------------------------------------------------------------------
# The analysed function is exactly the code that runs
# ---------------------------------------------------------------------------


def test_function_source_and_ast_keep_whitespace_only_lines_inside_string_literals() -> None:
    """ENG4-DEDENT-LITERAL: dedenting emptied a whitespace-only line inside a literal."""
    source = (
        "from custodes import ensures\n\n"
        '@ensures("result == 8")\n'
        "def f(x: int) -> int:\n"
        '    s = """a\n'
        "    \n"
        'b"""\n'
        "    return len(s)\n"
    )
    unit = only_unit(source)
    impl = unit.implementation
    assert impl is not None
    assert impl.function_source == source[source.index("@ensures") :]
    fn = impl.function_ast()
    assert fn.lineno == impl.lineno == line_of(source, "def f")
    assign = fn.body[0]
    assert isinstance(assign, ast.Assign)
    assert isinstance(assign.value, ast.Constant)
    assert assign.value.value == "a\n    \nb"


# ---------------------------------------------------------------------------
# A `global f` declaration may rebind `f` whenever its function runs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "layout",
    [
        pytest.param(
            "def _install():\n    global inc\n    inc = _decrement\n\n{target}\n_install()\n",
            id="global-before-the-def",
        ),
        pytest.param(
            "def override(fn):\n    global inc\n    inc = fn\n    return fn\n\n{target}\n"
            "@override\ndef inc_fast(x: int) -> int:\n    return x - 1\n",
            id="registry-decorator",
        ),
    ],
)
def test_a_contracted_function_declared_global_elsewhere_is_an_error(layout: str) -> None:
    """ADAPTER-GLOBAL-REBIND: the line of the `global` statement does not matter."""
    target = (
        "def _decrement(x: int) -> int:\n    return x - 1\n\n"
        '@ensures("result == x + 1")\ndef inc(x: int) -> int:\n    return x + 1\n'
    )
    source = "from custodes import ensures\n\n" + layout.format(target=target)
    result = load(source)
    assert result.units == []
    (error,) = result.errors
    assert error.line == line_of(source, "def inc(")
    message = str(error)
    assert "`inc`" in message
    assert f"declared `global` at line {line_of(source, 'global inc')}" in message


# ---------------------------------------------------------------------------
# No contract Python attaches is dropped silently (ADAPTER-SILENT-DROP)
# ---------------------------------------------------------------------------

GOOD = """

@ensures("result == x + 1")
def ok(x: int) -> int:
    return x + 1
"""


def _error_names(result: AdapterResult) -> list[str]:
    return [str(e).partition(": ")[2].partition(":")[0].strip("`") for e in result.errors]


@pytest.mark.parametrize(
    ("layout", "name", "needle", "why"),
    [
        pytest.param(
            "class Counter:\n    @ensures('result > x')\n    def bad(self, x: int) -> int:\n"
            "        return x - 1\n",
            "Counter.bad",
            "def bad",
            "methods",
            id="method",
        ),
        pytest.param(
            'class Counter:\n    def bad(self, x: int) -> int:\n        """ensures: result > x"""\n'
            "        return x - 1\n",
            "Counter.bad",
            "def bad",
            "methods",
            id="method-docstring",
        ),
        pytest.param(
            "class Outer:\n    class Inner:\n        @ensures('result > x')\n"
            "        def bad(self, x: int) -> int:\n            return x - 1\n",
            "Outer.Inner.bad",
            "def bad",
            "methods",
            id="nested-class",
        ),
        pytest.param(
            "import sys\nif sys.version_info >= (3, 8):\n    @ensures('result > x')\n"
            "    def bad(x: int) -> int:\n        return x - 1\n",
            "bad",
            "def bad",
            "module-level `if` block",
            id="inside-if",
        ),
        pytest.param(
            "try:\n    import math\nexcept ImportError:\n    pass\nelse:\n"
            "    @ensures('result > x')\n    def bad(x: int) -> int:\n        return x - 1\n",
            "bad",
            "def bad",
            "module-level `try` block",
            id="inside-try-else",
        ),
        pytest.param(
            "for _ in range(1):\n    def bad(x: int) -> int:\n"
            '        """requires: x > 0"""\n        return x - 1\n',
            "bad",
            "def bad",
            "module-level `for` block",
            id="inside-for-docstring",
        ),
        pytest.param(
            "def outer() -> int:\n    @ensures('result > x')\n    def bad(x: int) -> int:\n"
            "        return x - 1\n    return bad(1)\n",
            "outer.<locals>.bad",
            "def bad",
            "nested functions",
            id="nested-function",
        ),
        pytest.param(
            "def _impl(x: int) -> int:\n    return x - 1\n\nbad = ensures('result > x')(_impl)\n",
            "bad",
            "bad = ensures",
            "outside a decorator",
            id="direct-application",
        ),
        pytest.param(
            "def positive(name: str):\n    return ensures(name + ' > 0')\n",
            "positive",
            "return ensures",
            "outside a decorator",
            id="decorator-factory",
        ),
        pytest.param(
            "increases = ensures('result > x')\nchecked = increases(lambda x: x - 1)\n",
            "checked",
            "checked = increases",
            "outside a decorator",
            id="variable-applied-by-a-call",
        ),
        pytest.param(
            "increases = ensures('result > x')\nclass Counter:\n    @increases\n"
            "    def bad(self, x: int) -> int:\n        return x - 1\n",
            "Counter.bad",
            "def bad",
            "methods",
            id="bare-decorator-variable-on-a-method",
        ),
        pytest.param(
            "import custodes as sa\nclass Counter:\n    @sa.ensures('result > x')\n"
            "    def bad(self, x: int) -> int:\n        return x - 1\n",
            "Counter.bad",
            "def bad",
            "methods",
            id="module-alias-on-a-method",
        ),
        pytest.param(
            "post = ensures\nchecked = post('result > 0')(lambda x: x)\n",
            "checked",
            "checked = post",
            "outside a decorator",
            id="alias-applied-by-a-call",
        ),
        pytest.param(
            "import custodes\nclass Box:\n    wrap = custodes.contracts.ensures('result > 0')\n",
            "Box",
            "wrap = custodes",
            "outside a decorator",
            id="dotted-module-call-in-a-class",
        ),
    ],
)
def test_a_contract_outside_a_module_level_def_is_reported(
    layout: str, name: str, needle: str, why: str
) -> None:
    source = "from custodes import ensures\n" + GOOD + "\n\n" + layout
    result = load(source)
    assert [u.spec.name for u in result.units] == ["ok"]
    assert _error_names(result) == [name]
    (error,) = result.errors
    assert error.line == line_of(source, needle)
    assert why in str(error)


def _contract_free_module(copies: int) -> str:
    """A module with classes, methods, nested functions, lambdas and comprehensions, no contract."""
    block = """
class C{i}:
    \"\"\"A class whose docstring mentions requires and ensures, but has no clause.\"\"\"
    limit = {i}

    def method(self, xs: list[int]) -> int:
        total = 0
        for x in xs:
            if x > self.limit and (y := x * 2) < 100:
                total += y
            else:
                total -= [v for v in range(x) if v % 2][0] if x else 0
        return total

def helper{i}(a: int, b: int = {i}) -> int:
    def inner(c: int) -> int:
        return c + a * b
    return inner(a) if a else sorted([b, a], key=lambda k: -k)[0]
"""
    return "import os\n" + "".join(block.format(i=i) for i in range(copies))


def test_a_module_without_contracts_is_read_in_a_bounded_number_of_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REG-AUDIT-SLOWDOWN: scanning a large code base for contracts had become ~2.5x
    slower (9.3 s instead of 3.9 s for 734 stdlib modules): every module was walked
    node by node about six times (twice for `global` declarations, twice for the
    dynamic-code screen, once by the stray-contract scan, which also collected the
    local names of every function).  The work is measured in visits of AST nodes,
    which does not depend on the speed of the machine."""
    source = _contract_free_module(40)
    nodes = sum(1 for _ in ast.walk(ast.parse(source)))
    visits = 0
    real = ast.iter_child_nodes

    def counted(node: ast.AST) -> Iterator[ast.AST]:
        nonlocal visits
        visits += 1
        return real(node)

    monkeypatch.setattr(ast, "iter_child_nodes", counted)
    result = load(source)
    monkeypatch.undo()
    assert result.units == []
    assert result.errors == []
    # One walk for the module scope, one for the contract scan's pre-pass, and the
    # module-level statements (the original adapter needed about two).
    assert visits <= 2.5 * nodes, (visits, nodes)


def test_decorator_variables_and_aliases_are_resolved_and_audited() -> None:
    source = src(
        """
        from custodes import ensures, requires, spec_meta

        increases = ensures("result > x")
        pre = requires
        bounded = spec_meta(domain_bounds={"x": (0, 10)})

        @increases
        def bad(x: int) -> int:
            return x - 1

        @pre("x >= 0")
        @increases
        @bounded
        def good(x: int) -> int:
            return x + 1
        """
    )
    result = load(source)
    assert result.errors == []
    bad, good = result.units
    assert texts(bad) == ([], ["result > x"])
    assert texts(good) == (["x >= 0"], ["result > x"])
    assert good.spec.meta.domain_bounds == {"x": (0, 10)}
    (post,) = bad.spec.postconditions
    assert post.location is not None
    assert post.location.line == line_of(source, "increases = ensures")
    assert not all_hold(bad.spec.postconditions, {"x": 5, "result": 4})


@pytest.mark.parametrize(
    ("definition", "reason"),
    [
        pytest.param(
            "increases = ensures('result > x')\nincreases = ensures('result >= x')\n",
            "also bound at line",
            id="bound-twice",
        ),
        pytest.param(
            "import sys\nif sys.platform:\n    increases = ensures('result > x')\n",
            "not by a plain assignment",
            id="inside-a-block",
        ),
    ],
)
def test_an_unresolvable_decorator_variable_is_an_error(definition: str, reason: str) -> None:
    source = (
        "from custodes import ensures\n"
        + definition
        + "\n\n@increases\ndef bad(x: int) -> int:\n    return x - 1\n"
    )
    result = load(source)
    assert result.units == []
    (error,) = result.errors
    assert error.line == line_of(source, "@increases")
    assert reason in str(error)


def test_the_optional_import_fallback_idiom_resolves_to_custodes() -> None:
    source = src(
        """
        try:
            from custodes import ensures, requires
        except ImportError:  # Custodes is an optional dependency
            def ensures(expr):
                return lambda f: f

            requires = ensures

        @requires("x >= 0")
        @ensures("result > x")
        def bad(x: int) -> int:
            return x - 1
        """
    )
    unit = only_unit(source)
    assert texts(unit) == (["x >= 0"], ["result > x"])


@pytest.mark.parametrize(
    "layout",
    [
        pytest.param(
            "try:\n    from custodes import ensures\nexcept ImportError:\n"
            "    def ensures(expr):\n        return lambda f: f\n{fn}\nensures = None\n",
            id="rebound-after-the-fallback",
        ),
        pytest.param("from custodes import ensures\n{fn}\nensures = None\n", id="rebound-later"),
        pytest.param(
            "try:\n    from custodes import ensures\n    import numpy\nexcept ImportError:\n"
            "    def ensures(expr):\n        return lambda f: f\n{fn}",
            id="fallback-after-another-import",
        ),
        pytest.param(
            "from custodes import ensures\n\ndef _reset():\n    global ensures\n"
            "    ensures = None\n{fn}",
            id="global-declaration",
        ),
    ],
)
def test_a_decorator_name_bound_to_custodes_and_otherwise_is_an_error(layout: str) -> None:
    fn = '\n@ensures("result > x")\ndef bad(x: int) -> int:\n    return x - 1\n'
    source = layout.format(fn=fn)
    result = load(source)
    assert result.units == []
    (error,) = result.errors
    assert error.line == line_of(source, "@ensures")
    assert "`bad`" in str(error)
    assert "imported from Custodes" in str(error)


def test_names_bound_only_to_another_library_stay_foreign() -> None:
    source = src(
        """
        from icontract import ensure as ensures
        import icontract as sa

        @ensures(lambda result, x: result > x)
        def bad(x: int) -> int:
            return x - 1

        @sa.ensures(lambda result: result > 0)
        def other(x: int) -> int:
            return x - 1

        class Account:
            @ensures(lambda self, result: result > 0)
            def balance(self) -> int:
                return -1
        """
    )
    result = load(source)
    assert result.units == []
    assert result.errors == []


def test_local_names_that_shadow_contract_decorators_are_not_contracts() -> None:
    source = src(
        """
        from custodes import ensures, requires

        def make(requires):
            @requires
            def g() -> int:
                return 1
            return g

        def check(ensures: bool) -> bool:
            return bool(ensures)

        class Box:
            requires = staticmethod(len)

            def size(self, xs: list[int]) -> int:
                return self.requires(xs)
        """
    )
    result = load(source)
    assert result.units == []
    assert result.errors == []


def test_strict_loading_of_one_function_ignores_errors_reported_for_others() -> None:
    source = (
        "from custodes import ensures\n"
        + GOOD
        + (
            "\n\nclass Counter:\n    @ensures('result > x')\n    def bad(self, x: int) -> int:\n"
            "        return x - 1\n"
        )
    )
    (unit,) = load_python_source(source, fn_name="ok")
    assert unit.spec.name == "ok"
    with pytest.raises(SpecParseError, match=r"Counter\.bad"):
        load_python_source(source)
