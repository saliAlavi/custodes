"""Tests for the user-facing contract decorators (:mod:`custodes.contracts`).

Covers metadata recording (source order, stacking-order independence,
``@spec_meta`` merging and validation), the zero-overhead default (the
decorated object *is* the original function), runtime checking when
``CUSTODES_RUNTIME_CHECK=1`` is set at decoration time (one wrapper, lazy
parsing, precondition / postcondition / invariant violations, evaluation errors
counted as violations, module constants, string annotations) and the
lightweight-import guarantee of ``import custodes``.

The annotations in this file are deliberately *not* postponed (no
``from __future__ import annotations``), so runtime checks see real type
objects; string annotations are exercised with explicit quotes.
"""

import enum
import functools
import pathlib
import pickle
import re
import runpy
import subprocess
import sys
from collections.abc import Callable
from typing import Any, List  # noqa: UP035  (typing.List is a supported annotation spelling)

import pytest

import custodes
from custodes import (
    ContractViolation,
    ensures,
    get_contracts,
    invariant,
    requires,
    spec_meta,
)
from custodes.contracts import RUNTIME_CHECK_ENV, ContractMetadata
from custodes.errors import SpecParseError
from custodes.ir.schema import SpecMeta

LIMIT = 10
"""Module constant referenced by runtime-checked clauses."""

LIMITS = [1, 2]
"""Not a literal constant: clauses cannot reference it."""


class Level(enum.IntEnum):
    """An ``int`` subclass: its members are not literal constants."""

    HIGH = 5


HIGH = Level.HIGH


@pytest.fixture
def runtime_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable runtime contract checks for functions decorated inside the test."""
    monkeypatch.setenv(RUNTIME_CHECK_ENV, "1")


@pytest.fixture
def no_runtime_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make sure runtime contract checks are off for functions decorated inside the test."""
    monkeypatch.delenv(RUNTIME_CHECK_ENV, raising=False)


# ---------------------------------------------------------------------------
# Package surface
# ---------------------------------------------------------------------------


def test_package_exports_version_and_contract_api() -> None:
    # A PEP 440 release number; tests/test_packaging.py ties it to the package metadata,
    # the plugin, the citation, the changelog and the documents.
    assert re.fullmatch(r"\d+\.\d+\.\d+((a|b|rc)\d+)?", custodes.__version__)
    for name in (
        "requires",
        "ensures",
        "invariant",
        "spec_meta",
        "get_contracts",
        "ContractViolation",
    ):
        assert name in custodes.__all__
        assert hasattr(custodes, name)


def test_importing_custodes_and_decorating_loads_neither_z3_nor_pydantic() -> None:
    script = (
        "import sys\n"
        "from custodes import requires, ensures\n"
        "@requires('x > 0')\n"
        "@ensures('result > x')\n"
        "def f(x: int) -> int:\n"
        "    return x + 1\n"
        "assert f(1) == 2\n"
        "heavy = sorted(m for m in ('z3', 'pydantic', 'custodes.ir.parser') if m in sys.modules)\n"
        "print(','.join(heavy))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
        env={"PATH": "", "CUSTODES_RUNTIME_CHECK": "0"},
        timeout=30,
    )
    assert completed.stdout.strip() == ""


def test_contract_violation_is_an_assertion_error() -> None:
    assert issubclass(ContractViolation, AssertionError)


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------


def test_get_contracts_of_undecorated_function_is_empty() -> None:
    def plain(x: int) -> int:
        return x

    assert get_contracts(plain) == ContractMetadata()


@pytest.mark.usefixtures("no_runtime_checks")
def test_clauses_are_recorded_in_source_order() -> None:
    @requires("balance >= 0")
    @requires("amount > 0")
    @ensures("result >= 0")
    @ensures("implies(amount <= balance, result == balance - amount)")
    @invariant("result <= balance")
    @invariant("result != -1")
    def withdraw(balance: int, amount: int) -> int:
        return balance - amount if amount <= balance else balance

    contracts = get_contracts(withdraw)
    assert contracts.requires == ("balance >= 0", "amount > 0")
    assert contracts.ensures == (
        "result >= 0",
        "implies(amount <= balance, result == balance - amount)",
    )
    assert contracts.invariants == ("result <= balance", "result != -1")


@pytest.mark.usefixtures("no_runtime_checks")
def test_interleaved_decorators_record_the_same_metadata_as_grouped_ones() -> None:
    @requires("a > 0")
    @requires("b > 0")
    @ensures("result > a")
    @ensures("result > b")
    @spec_meta(domain_bounds={"a": (0, 9)})
    def grouped(a: int, b: int) -> int:
        return a + b

    @ensures("result > a")
    @requires("a > 0")
    @spec_meta(domain_bounds={"a": (0, 9)})
    @ensures("result > b")
    @requires("b > 0")
    def interleaved(a: int, b: int) -> int:
        return a + b

    assert get_contracts(grouped) == get_contracts(interleaved)


@pytest.mark.usefixtures("no_runtime_checks")
def test_clause_text_is_stripped_but_otherwise_kept_verbatim() -> None:
    @requires("  x   >  0 ")
    def f(x: int) -> int:
        return x

    assert get_contracts(f).requires == ("x   >  0",)


@pytest.mark.usefixtures("no_runtime_checks")
def test_spec_meta_records_nondeterminism_and_domain_bounds() -> None:
    @spec_meta(nondeterministic=True, domain_bounds={"n": (-5, 5), "m": [0, 3]})  # type: ignore[dict-item]
    @ensures("result >= 0")
    def pick(n: int, m: int) -> int:
        return abs(n) + m

    contracts = get_contracts(pick)
    assert contracts.nondeterministic is True
    assert contracts.domain_bounds == {"n": (-5, 5), "m": (0, 3)}
    assert contracts.meta == SpecMeta(
        nondeterministic=True, domain_bounds={"n": (-5, 5), "m": (0, 3)}
    )


@pytest.mark.usefixtures("no_runtime_checks")
def test_stacked_spec_meta_merges() -> None:
    @spec_meta(domain_bounds={"a": (0, 1)})
    @spec_meta(nondeterministic=True, domain_bounds={"b": (2, 3)})
    def f(a: int, b: int) -> int:
        return a

    contracts = get_contracts(f)
    assert contracts.nondeterministic is True
    assert contracts.domain_bounds == {"a": (0, 1), "b": (2, 3)}


def test_stacked_spec_meta_bounding_one_parameter_twice_is_rejected() -> None:
    with pytest.raises(ValueError, match="`a`"):

        @spec_meta(domain_bounds={"a": (0, 1)})
        @spec_meta(domain_bounds={"a": (0, 2)})
        def f(a: int) -> int:
            return a


@pytest.mark.parametrize("bad", [123, None, b"x > 0"])
def test_non_string_clause_is_a_type_error(bad: Any) -> None:
    with pytest.raises(TypeError, match="string"):
        requires(bad)


@pytest.mark.parametrize("decorator", [requires, ensures, invariant])
def test_blank_clause_is_rejected(decorator: Callable[[str], Any]) -> None:
    with pytest.raises(ValueError, match="empty"):
        decorator("   ")


@pytest.mark.parametrize(
    "bounds",
    [
        {"n": (1,)},
        {"n": (1, 2, 3)},
        {"n": (1.0, 2)},
        {"n": (True, 2)},
        {"n": "0..9"},
        {3: (0, 1)},
        {"n": (5, 1)},
    ],
)
def test_invalid_domain_bounds_are_rejected(bounds: Any) -> None:
    with pytest.raises((TypeError, ValueError)):
        spec_meta(domain_bounds=bounds)


def test_non_bool_nondeterministic_is_rejected() -> None:
    with pytest.raises(TypeError, match="nondeterministic"):
        spec_meta(nondeterministic="yes")  # type: ignore[arg-type]


def test_decorating_a_non_callable_is_a_type_error() -> None:
    with pytest.raises(TypeError, match="callable"):
        requires("x > 0")(42)  # type: ignore[type-var]


# ---------------------------------------------------------------------------
# Zero overhead (runtime checks off)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("env_value", [None, "0", "", "false"])
def test_without_runtime_check_the_original_function_is_returned(
    monkeypatch: pytest.MonkeyPatch, env_value: str | None
) -> None:
    if env_value is None:
        monkeypatch.delenv(RUNTIME_CHECK_ENV, raising=False)
    else:
        monkeypatch.setenv(RUNTIME_CHECK_ENV, env_value)

    def withdraw(balance: int, amount: int) -> int:
        return balance - amount

    decorated = spec_meta(nondeterministic=False)(
        invariant("result <= balance")(ensures("result >= 0")(requires("amount > 0")(withdraw)))
    )
    assert decorated is withdraw
    assert not hasattr(withdraw, "__wrapped__")
    # No checks: a call violating every clause just runs.
    assert withdraw(1, -5) == 6


@pytest.mark.usefixtures("no_runtime_checks")
def test_metadata_mode_does_not_parse_clauses() -> None:
    @requires("this is not ( python")
    def f(x: int) -> int:
        return x

    assert f(3) == 3
    assert get_contracts(f).requires == ("this is not ( python",)


# ---------------------------------------------------------------------------
# Runtime checks
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_wraps_exactly_once_and_preserves_identity_attributes() -> None:
    def withdraw(balance: int, amount: int) -> int:
        """Withdraw if possible."""
        return balance - amount if amount <= balance else balance

    decorated = requires("balance >= 0")(
        requires("amount > 0")(ensures("result >= 0")(spec_meta()(withdraw)))
    )
    assert decorated is not withdraw
    assert decorated.__wrapped__ is withdraw  # type: ignore[attr-defined]
    assert decorated.__name__ == "withdraw"
    assert decorated.__doc__ == "Withdraw if possible."
    assert get_contracts(decorated).requires == ("balance >= 0", "amount > 0")
    assert get_contracts(decorated).ensures == ("result >= 0",)


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_passing_call_returns_the_value() -> None:
    @requires("balance >= 0")
    @requires("amount > 0")
    @ensures("result >= 0")
    @ensures("implies(amount <= balance, result == balance - amount)")
    def withdraw(balance: int, amount: int) -> int:
        return balance - amount if amount <= balance else balance

    assert withdraw(10, 3) == 7
    assert withdraw(balance=2, amount=5) == 2


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_precondition_violation_names_function_and_clause() -> None:
    calls: list[int] = []

    @requires("balance >= 0")
    @requires("amount > 0")
    def withdraw(balance: int, amount: int) -> int:
        calls.append(amount)
        return balance - amount

    with pytest.raises(ContractViolation) as info:
        withdraw(10, 0)

    violation = info.value
    assert violation.clause == "amount > 0"
    assert violation.kind == "requires"
    assert violation.function.endswith("withdraw")
    assert violation.values == {"balance": 10, "amount": 0}
    assert "withdraw" in str(violation)
    assert "amount > 0" in str(violation)
    assert "precondition" in str(violation)
    assert calls == [], "the function body must not run when a precondition fails"


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_postcondition_violation_names_clause_and_result() -> None:
    @requires("amount > 0")
    @ensures("result >= 0")
    def buggy_withdraw(balance: int, amount: int) -> int:
        return balance - amount

    with pytest.raises(ContractViolation) as info:
        buggy_withdraw(1, 5)

    violation = info.value
    assert violation.clause == "result >= 0"
    assert violation.kind == "ensures"
    assert violation.values == {"balance": 1, "amount": 5, "result": -4}
    assert "postcondition" in str(violation)
    assert "buggy_withdraw" in str(violation)


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_invariant_violation_is_reported_as_invariant() -> None:
    @invariant("result <= balance")
    def deposit(balance: int, amount: int) -> int:
        return balance + amount

    assert deposit(5, 0) == 5
    with pytest.raises(ContractViolation) as info:
        deposit(5, 1)
    assert info.value.kind == "invariant"
    assert info.value.clause == "result <= balance"
    assert "invariant" in str(info.value)


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_reports_every_failing_clause_and_names_the_first() -> None:
    @requires("x > 0")
    @requires("x > 5")
    def f(x: int) -> int:
        return x

    with pytest.raises(ContractViolation) as info:
        f(-1)
    assert info.value.clause == "x > 0"
    assert info.value.failing == ("x > 0", "x > 5")


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_evaluation_error_counts_as_violation() -> None:
    @requires("100 // d > 1")
    def f(d: int) -> int:
        return d

    with pytest.raises(ContractViolation, match=r"100 // d > 1"):
        f(0)
    assert f(3) == 3


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_uses_module_constants() -> None:
    @requires("x <= LIMIT")
    @ensures("result <= 2 * LIMIT")
    def double(x: int) -> int:
        return 2 * x

    assert double(LIMIT) == 2 * LIMIT
    with pytest.raises(ContractViolation, match="x <= LIMIT"):
        double(LIMIT + 1)


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_rejects_clauses_over_non_literal_globals() -> None:
    @requires("x < LIMITS")
    def f(x: int) -> int:
        return x

    @requires("x < HIGH")
    def g(x: int) -> int:
        return x

    with pytest.raises(SpecParseError, match="LIMITS"):
        f(1)
    with pytest.raises(SpecParseError, match="HIGH"):
        g(1)


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_with_string_and_list_annotations() -> None:
    @requires("len(xs) > 0")
    @ensures("forall('i', 0, len(xs), xs[i] <= result)")
    @ensures("result in xs")
    def maximum(xs: "list[int]") -> "int":
        return max(xs)

    @requires("len(ys) > 0")
    @ensures("result == ys[0]")
    def first(ys: List[float]) -> float:  # noqa: UP006
        return ys[0]

    assert maximum([3, 9, 2]) == 9
    with pytest.raises(ContractViolation, match="len"):
        maximum([])
    assert first([1.5, 2.0]) == 1.5


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_postconditions_see_arguments_as_passed_in() -> None:
    @ensures("len(xs) == result")
    def drain(xs: list[int]) -> int:
        size = len(xs)
        xs.clear()
        return size

    assert drain([1, 2, 3]) == 3


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_applies_defaults() -> None:
    @requires("step > 0")
    @ensures("result == x + step")
    def bump(x: int, step: int = 1) -> int:
        return x + step

    assert bump(4) == 5
    with pytest.raises(ContractViolation):
        bump(4, step=0)


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_recursive_function_checks_every_call() -> None:
    @requires("n >= 0")
    @ensures("result >= 1")
    def factorial(n: int) -> int:
        return 1 if n == 0 else n * factorial(n - 1)

    assert factorial(5) == 120
    with pytest.raises(ContractViolation):
        factorial(-1)


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_parses_clauses_lazily_and_reports_bad_clauses_on_call() -> None:
    @requires("x >")
    def f(x: int) -> int:
        return x

    with pytest.raises(SpecParseError, match="`x >`") as info:
        f(1)
    assert "f" in str(info.value)
    assert info.value.path is not None
    assert info.value.line is not None


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_unsupported_annotation_is_a_spec_parse_error_on_call() -> None:
    @requires("len(d) > 0")
    def f(d: dict[str, int]) -> int:
        return len(d)

    with pytest.raises(SpecParseError, match="parameter `d`"):
        f({"a": 1})


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_missing_return_annotation_is_a_spec_parse_error() -> None:
    @ensures("result > 0")
    def f(x: int):  # type: ignore[no-untyped-def]
        return x

    with pytest.raises(SpecParseError, match="return"):
        f(1)


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_wrong_call_signature_raises_python_type_error() -> None:
    @requires("x > 0")
    def f(x: int) -> int:
        return x

    with pytest.raises(TypeError):
        f(1, 2)  # type: ignore[call-arg]


def test_runtime_check_is_decided_at_decoration_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(RUNTIME_CHECK_ENV, raising=False)

    @requires("x > 0")
    def unchecked(x: int) -> int:
        return x

    monkeypatch.setenv(RUNTIME_CHECK_ENV, "1")

    @requires("x > 0")
    def checked(x: int) -> int:
        return x

    assert unchecked(-1) == -1  # decorated while checks were off
    with pytest.raises(ContractViolation):
        checked(-1)

    monkeypatch.setenv(RUNTIME_CHECK_ENV, "0")
    with pytest.raises(ContractViolation):
        checked(-1)  # decorated while checks were on


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_wrapper_composes_with_other_decorators() -> None:
    @functools.lru_cache(maxsize=None)  # noqa: UP033  (explicitly an outer, foreign decorator)
    @requires("n >= 0")
    @ensures("result >= n")
    def square(n: int) -> int:
        return n * n

    assert square(3) == 9
    with pytest.raises(ContractViolation):
        square(-2)


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_rejects_async_functions_at_decoration() -> None:
    with pytest.raises(TypeError, match="async"):

        @requires("x > 0")
        async def f(x: int) -> int:
            return x


def test_contract_violation_survives_pickling() -> None:
    violation = ContractViolation(
        "precondition `x > 0` of `f` violated",
        function="f",
        clause="x > 0",
        kind="requires",
        values={"x": -1},
        failing=("x > 0",),
    )
    clone = pickle.loads(pickle.dumps(violation))
    assert isinstance(clone, ContractViolation)
    assert str(clone) == str(violation)
    assert clone.clause == "x > 0"
    assert clone.values == {"x": -1}


# ---------------------------------------------------------------------------
# Regressions: non-ASCII constant names, unprintable values, resource limits
# ---------------------------------------------------------------------------

ÉCART = 5
"""A module constant with a non-ASCII (valid Python) identifier."""


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_finds_module_constants_with_non_ascii_names() -> None:
    @requires("x < ÉCART")
    def f(x: int) -> int:
        return x

    assert f(1) == 1
    with pytest.raises(ContractViolation):
        f(7)


LOOP_VARIABLE_MODULE = """\
from custodes import ensures, requires

TABLE = []
for i in range(3):
    TABLE.append(i)


@requires('forall("i", 0, len(xs), xs[i] > 0)')
@ensures("result >= 0")
@ensures('exists("ℌ", 0, len(xs), xs[H] == result) or len(xs) != 1')
def total(xs: list[int]) -> int:
    return sum(xs)


H = len(TABLE)
"""


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_ignores_globals_named_like_quantifier_variables(
    tmp_path: pathlib.Path,
) -> None:
    """CS-2: a module-level `i` (a loop index) is not a constant of `forall("i", ...)`.

    The quantifier binds its own variable (also when written in another Unicode
    form, which Python NFKC-normalises), so the static audit and the runtime check
    read the same contract.
    """
    path = tmp_path / "rt_loopvar.py"
    path.write_text(LOOP_VARIABLE_MODULE, encoding="utf-8")
    namespace = runpy.run_path(str(path))
    total = namespace["total"]
    assert namespace["i"] == 2
    assert total([1, 2, 3]) == 6
    assert total([4]) == 4
    with pytest.raises(ContractViolation, match="forall"):
        total([1, -2])


LITERAL_CONSTANT_MODULE = """\
from custodes import ensures, requires

i = 0
k = 4


@requires('forall("i", 0, len(xs), xs[i] >= i)')
@requires('exists("k", 0, len(xs), xs[k] > k) or len(xs) < k')
@ensures("result >= 0")
def total(xs: list[int]) -> int:
    return sum(xs)
"""


@pytest.mark.usefixtures("runtime_checks")
def test_the_static_audit_and_the_runtime_check_agree_on_a_constant_named_like_a_quantifier(
    tmp_path: pathlib.Path,
) -> None:
    """REG-CS2-SHADOW-DIVERGENCE: with literal module constants ``i = 0`` and ``k = 4``,
    ``forall("i", ...)`` and ``exists("k", ...)`` bind their own variables in both readings
    (Python's generator semantics), and ``k`` outside the quantifier is the constant 4."""
    from custodes.adapters.python_adapter import load_python_source
    from custodes.ir.evaluator import all_hold

    path = tmp_path / "lit_i.py"
    path.write_text(LITERAL_CONSTANT_MODULE, encoding="utf-8")
    [unit] = load_python_source(LITERAL_CONSTANT_MODULE, origin=str(path))
    total = runpy.run_path(str(path))["total"]
    cases: list[tuple[list[int], bool]] = [
        ([0, 1, 2], True),  # every xs[i] >= i; 3 elements, fewer than the constant k = 4
        ([0, 0, 2], False),  # xs[1] < 1 (read with the constant i = 0 it would hold)
        ([0, 1, 2, 3], False),  # 4 elements and no xs[k] > k
        ([0, 1, 2, 4], True),  # xs[3] > 3 (read with the constant k = 4 it would raise)
    ]
    for xs, valid in cases:
        assert all_hold(unit.spec.preconditions, {"xs": xs}) is valid, xs
        if valid:
            assert total(xs) == sum(xs)
        else:
            with pytest.raises(ContractViolation):
                total(xs)


@pytest.mark.usefixtures("runtime_checks")
def test_runtime_check_still_reads_a_constant_used_outside_the_quantifier(
    tmp_path: pathlib.Path,
) -> None:
    source = (
        "from custodes import requires\n\nK = 3\n\n"
        "@requires('forall(\"i\", 0, K, i < K) and x < K')\n"
        "def f(x: int) -> int:\n    return x\n"
    )
    path = tmp_path / "rt_constant.py"
    path.write_text(source, encoding="utf-8")
    f = runpy.run_path(str(path))["f"]
    assert f(2) == 2
    with pytest.raises(ContractViolation, match="x < K"):
        f(3)


@pytest.mark.usefixtures("runtime_checks")
def test_violation_message_survives_an_int_too_large_to_print() -> None:
    @requires("x < 0")
    def neg(x: int) -> int:
        return x

    with pytest.raises(ContractViolation) as info:
        neg(10**5000)
    # The same text on every Python: 3.13's reprlib would print the value itself,
    # with a memory address in it.
    assert "(x=<int with about 5001 digits>)" in str(info.value)
    assert info.value.values == {"x": 10**5000}


class _Unprintable:
    def __repr__(self) -> str:
        raise RuntimeError("no repr")


@pytest.mark.usefixtures("runtime_checks")
def test_violation_message_survives_a_value_whose_repr_raises() -> None:
    @ensures("result > 0")
    def f(x: int) -> int:
        return x

    with pytest.raises(ContractViolation) as info:
        f(_Unprintable())  # type: ignore[arg-type]
    assert "x=<_Unprintable" in str(info.value)  # reprlib's fallback for a raising __repr__


@pytest.mark.usefixtures("runtime_checks")
def test_a_quantifier_too_expensive_to_check_is_not_reported_as_a_violation() -> None:
    from custodes.ir.evaluator import MAX_QUANTIFIER_RANGE, EvaluationLimitError

    @requires("forall('i', 0, n, i >= 0)")
    def f(n: int) -> int:
        return n

    assert f(3) == 3
    with pytest.raises(EvaluationLimitError):
        f(MAX_QUANTIFIER_RANGE + 1)
