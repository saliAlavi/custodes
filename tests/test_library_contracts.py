"""Reading the contracts of icontract and deal (ADR 0026).

The libraries are real (dev dependencies): the differential tests check, on a grid
of inputs, that a clause Custodes reads from a lambda holds exactly when the
library itself accepts the call.
"""

from __future__ import annotations

import functools
import importlib.util
import itertools
import json
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import deal
import icontract
import pytest
from typer.testing import CliRunner

from custodes.adapters.base import AdapterOptions
from custodes.adapters.python_adapter import PythonAdapter, load_python_source
from custodes.api import audit_paths, diff_paths
from custodes.cli import app
from custodes.config import AuditConfig
from custodes.errors import SpecParseError
from custodes.ir.evaluator import all_hold
from custodes.ir.module_scope import ContractLibrary
from custodes.ir.schema import FunctionUnit
from custodes.reporting.models import AnalysisMode, EquivalenceStatus, FindingKind

FIXTURES = Path(__file__).parent / "fixtures" / "libraries"
BOTH: frozenset[ContractLibrary] = frozenset({"deal", "icontract"})
CONFIG = AuditConfig(contract_libraries=("deal", "icontract"), max_mutants=20)


def load(source: str, libraries: frozenset[ContractLibrary] = BOTH) -> list[FunctionUnit]:
    """The units of ``source`` read with ``libraries`` enabled (strict)."""
    return load_python_source(textwrap.dedent(source), contract_libraries=libraries)


def clauses(source: str) -> tuple[list[str], list[str]]:
    """The precondition and postcondition texts of the one function in ``source``."""
    (unit,) = load(source)
    return [c.source for c in unit.spec.preconditions], [c.source for c in unit.spec.postconditions]


def load_error(source: str, libraries: frozenset[ContractLibrary] = BOTH) -> SpecParseError:
    """The error loading ``source`` raises."""
    with pytest.raises(SpecParseError) as raised:
        load(source, libraries)
    return raised.value


# ---------------------------------------------------------------------------
# What is read
# ---------------------------------------------------------------------------


def test_icontract_conditions_take_any_parameters_by_name() -> None:
    assert clauses(
        """
        import icontract

        @icontract.require(lambda b: b > 0, "b is positive", enabled=False)
        @icontract.require(condition=lambda a, b: a < b)
        @icontract.ensure(lambda result, a: result >= a, description="grows")
        def f(a: int, b: int) -> int:
            return a + b
        """
    ) == (["b > 0", "a < b"], ["result >= a"])


def test_deal_conditions_follow_deals_calling_convention() -> None:
    assert clauses(
        """
        import deal

        @deal.pre(lambda a, b: a < b, message="ordered")
        @deal.pre(lambda _: _.b > 0)
        @deal.post(lambda value: value > 0)
        @deal.ensure(lambda a, b, result: result > a)
        @deal.ensure(lambda _: _.result < _.b + 100)
        def f(a: int, b: int) -> int:
            return a + b
        """
    ) == (["a < b", "b > 0"], ["result > 0", "result > a", "result < b + 100"])


def test_deal_implies_is_read_as_the_implies_helper() -> None:
    assert clauses(
        """
        import deal
        from deal import implies

        @deal.post(lambda r: deal.implies(r > 0, r > 1))
        @deal.post(lambda r: implies(r < 0, r < -1))
        def f(x: int) -> int:
            return x
        """
    ) == ([], ["implies(result > 0, result > 1)", "implies(result < 0, result < -1)"])


@pytest.mark.parametrize(
    ("imports", "decorator"),
    [
        ("import icontract as ic", "@ic.require(lambda x: x > 0)"),
        ("from icontract import require", "@require(lambda x: x > 0)"),
        ("from icontract import require as pre", "@pre(lambda x: x > 0)"),
        ("from deal import *", "@pre(lambda x: x > 0)"),
        ("import deal\npositive = deal.pre(lambda x: x > 0)", "@positive"),
    ],
)
def test_every_way_of_naming_a_library_decorator_is_read(imports: str, decorator: str) -> None:
    source = f"{imports}\n\n{decorator}\ndef f(x: int) -> int:\n    return x\n"
    assert clauses(source) == (["x > 0"], [])


def test_library_and_custodes_clauses_keep_the_decorator_order() -> None:
    assert clauses(
        """
        import deal
        from custodes import ensures, requires

        @requires("x > 1")
        @deal.pre(lambda x: x > 2)
        @ensures("result > 3")
        @deal.post(lambda r: r > 4)
        def f(x: int) -> int:
            '''requires: x > 5'''
            return x
        """
    ) == (["x > 1", "x > 2", "x > 5"], ["result > 3", "result > 4"])


def test_value_free_deal_markers_add_nothing_and_contract_nothing_alone() -> None:
    source = """
        import deal

        @deal.safe
        @deal.pure
        @deal.has()
        @deal.example(lambda: f(1) == 1)
        def f(x: int) -> int:
            return x

        @deal.safe
        @deal.pre(lambda x: x > 0)
        def g(x: int) -> int:
            return x
        """
    (unit,) = load(source)
    assert unit.spec.name == "g"
    assert [c.source for c in unit.spec.preconditions] == ["x > 0"]
    assert unit.implementation is not None
    assert unit.implementation.contract_libraries == ("deal",)


# ---------------------------------------------------------------------------
# What is not read: the function is not audited, never partly
# ---------------------------------------------------------------------------

_DEF = "def f(x: int, y: int) -> int:\n    return x\n"


@pytest.mark.parametrize(
    ("decorator", "message"),
    [
        ("@icontract.require(is_positive)", "is not a lambda"),
        ("@icontract.require(lambda z: z > 0)", "lambda parameter `z` is not a parameter"),
        ("@icontract.require(lambda result: result > 0)", "only `@icontract.ensure` sees"),
        ("@icontract.ensure(lambda OLD, x: x > OLD.x)", "uses `OLD`"),
        ("@icontract.snapshot(lambda x: x)", "captures `OLD` values"),
        ("@icontract.require(lambda x=1: x > 0)", "default values"),
        ("@icontract.require(lambda *args: True)", "`*args`"),
        ("@icontract.require(lambda x: x > y)", "uses `y` without taking it"),
        ("@icontract.ensure(lambda x: x > result)", "uses `result` without taking it"),
        ("@icontract.require(lambda x: forall('i', 0, x, i >= 0))", "Custodes clause helper"),
        ("@icontract.require(lambda x: x > 0, *extra)", "`*` or `**`"),
        ("@icontract.require(lambda x: x > 0, colour='red')", "argument `colour`"),
        ("@deal.pre(lambda y, x: x > 0)", "are not the function's"),
        ("@deal.pre(lambda x: x > 0)", "are not the function's"),
        ("@deal.pre(lambda _: _.z > 0)", "`_.z`, which deal does not pass"),
        ("@deal.pre(lambda _: len(_) > 0)", "other than as `_.<name>`"),
        ("@deal.pre(lambda x, y: x > 0, 'message')", "takes one condition"),
        ("@deal.post(lambda a, b: a > b)", "one parameter, the return value"),
        ("@deal.post(lambda _: _.x > 0)", "not its result"),
        ("@deal.post(lambda r: r > result)", "uses `result` without taking it"),
        ("@deal.post(lambda r: r > x)", "uses `x` without taking it"),
        ("@deal.ensure(lambda x, y: x > 0)", "are not the function's"),
        ("@deal.ensure(lambda result, x, y: x > 0)", "are not the function's"),
        ("@deal.pre(lambda x, y: any(v > 0 for v in [x, y]))", "a comprehension"),
        ("@deal.pre", "must be called with a condition"),
        ("@deal.raises(ValueError)", "allows exceptions"),
        ("@deal.reason(ValueError, lambda x, y: x < 0)", "exceptions the function raises"),
        ("@deal.chain(deal.pre(lambda x, y: x > 0))", "bundles contracts"),
        ("@deal.inv(lambda obj: True)", "class invariant"),
        ("@deal.cases", "is not a contract decorator Custodes reads"),
    ],
)
def test_a_contract_custodes_cannot_read_stops_the_function_with_the_reason(
    decorator: str, message: str
) -> None:
    source = f"import deal\nimport icontract\n\n{decorator}\n{_DEF}"
    error = load_error(source)
    assert message in str(error)
    assert error.line == 4
    assert str(error).startswith("`f`: ")


def test_a_lambda_calling_a_builtin_the_module_rebinds_is_not_read() -> None:
    error = load_error(
        """
        import deal

        def abs(x: int) -> int:
            return 0

        @deal.pre(lambda x: abs(x) > 1)
        def f(x: int) -> int:
            return x
        """
    )
    assert "`abs`, which the module binds at line 4" in str(error)


def test_a_library_name_also_bound_otherwise_is_not_read() -> None:
    error = load_error(
        """
        import icontract
        icontract = None

        @icontract.require(lambda x: x > 0)
        def f(x: int) -> int:
            return x
        """
    )
    assert "also bound otherwise at line 3" in str(error)


def test_library_contracts_outside_module_level_functions_are_reported_not_dropped() -> None:
    result = PythonAdapter(AdapterOptions(contract_libraries=BOTH)).load_source(
        textwrap.dedent(
            """
            import deal
            import icontract

            class Account:
                @icontract.require(lambda self, amount: amount > 0)
                def withdraw(self, amount: int) -> int:
                    return amount

            def g(x: int) -> int:
                return x

            checked = deal.pre(lambda x: x > 0)(g)
            """
        ),
        origin="m.py",
    )
    method, stray = sorted(result.errors, key=lambda error: error.line or 0)
    assert method.line == 7  # the def line, as for Custodes contracts on methods
    assert "`Account.withdraw`: has a contract" in str(method)
    assert "contracts on methods are not audited" in str(method)
    assert stray.line == 13
    assert "`checked`: line 13 applies deal's `pre` outside a decorator" in str(stray)


# ---------------------------------------------------------------------------
# Opt-in: without the library, nothing changes, and nothing is read partly
# ---------------------------------------------------------------------------


def test_without_the_library_its_contracts_are_counted_not_read() -> None:
    source = (FIXTURES / "icontract_contracts.py").read_text(encoding="utf-8")
    result = PythonAdapter().load_source(source, origin="icontract_contracts.py")
    assert (result.units, result.errors) == ([], [])
    assert result.unread_contracts == {"icontract": 4}
    deal_only = PythonAdapter(AdapterOptions(contract_libraries=frozenset({"deal"})))
    assert deal_only.load_source(source).unread_contracts == {"icontract": 4}


def test_a_custodes_contract_with_an_unread_library_contract_is_not_audited_partly() -> None:
    error = load_error(
        """
        import icontract
        from custodes import ensures

        @ensures("result > 0")
        @icontract.require(lambda x: x > 0)
        def f(x: int) -> int:
            return x
        """,
        libraries=frozenset(),
    )
    assert "read only with `--libraries icontract`" in str(error)
    assert error.line == 6


def test_without_the_library_methods_with_its_contracts_are_left_alone_as_before() -> None:
    source = "import icontract\n\nclass A:\n    @icontract.require(lambda self: True)\n    def m(self) -> int:\n        return 1\n"
    assert PythonAdapter().load_source(source).errors == []


# ---------------------------------------------------------------------------
# Auditing: the checks see the clauses as if they were written with Custodes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("library", ["icontract", "deal"])
def test_the_audit_catches_vacuous_tautological_and_weak_library_contracts(library: str) -> None:
    report = audit_paths([FIXTURES / f"{library}_contracts.py"], config=CONFIG)
    assert report.errors == []
    found = {fn.function: {f.kind for f in fn.findings} for fn in report.functions}
    assert set(found) == {"withdraw", "vacuous", "tautological", "weak"}
    assert FindingKind.VACUOUS_PRECONDITION in found["vacuous"]
    assert FindingKind.TAUTOLOGICAL_POSTCONDITION in found["tautological"]
    assert FindingKind.WEAK_SPEC in found["weak"]
    (withdraw,) = [fn for fn in report.functions if fn.function == "withdraw"]
    assert withdraw.findings == []
    # The decorators read are no obstacle to the symbolic translation.
    assert withdraw.mutation is not None
    assert (withdraw.mutation.mode, withdraw.mutation.mks) == (AnalysisMode.SYMBOLIC, 1.0)
    assert not report.passed
    assert report.unread_contracts == {}


def test_a_library_contract_breaks_the_gate_when_the_body_breaks_it(tmp_path: Path) -> None:
    module = tmp_path / "broken.py"
    module.write_text(
        "import deal\n\n@deal.post(lambda r: r > 0)\ndef f(x: int) -> int:\n    return x\n",
        encoding="utf-8",
    )
    report = audit_paths([module], config=CONFIG)
    (fn,) = report.functions
    assert FindingKind.IMPL_VIOLATION in {f.kind for f in fn.findings}


def test_diff_compares_a_library_contract_with_a_custodes_one(tmp_path: Path) -> None:
    custodes_spec = tmp_path / "ours.py"
    custodes_spec.write_text(
        'from custodes import requires\n\n@requires("x > 0")\n'
        "def f(x: int) -> int:\n    return x\n",
        encoding="utf-8",
    )
    library_spec = tmp_path / "theirs.py"
    library_spec.write_text(
        "import icontract\n\n@icontract.require(lambda x: x >= 1)\n"
        "def f(x: int) -> int:\n    return x\n",
        encoding="utf-8",
    )
    report = diff_paths(custodes_spec, library_spec, config=CONFIG)
    assert report.status is EquivalenceStatus.EQUIVALENT


# ---------------------------------------------------------------------------
# Differential: Custodes' reading agrees with the libraries at run time
# ---------------------------------------------------------------------------

_DIFFERENTIAL = """
import deal
import icontract

RESULT = 0

@icontract.require(lambda b, a: a <= b and b - a < 3)
def ic_pre(a: int, b: int) -> int:
    return RESULT

@icontract.ensure(lambda result, a: result > a or result == -a)
def ic_post(a: int, b: int) -> int:
    return RESULT

@deal.pre(lambda a, b: (a + b) % 2 == 0 or a > b)
def deal_pre(a: int, b: int) -> int:
    return RESULT

@deal.post(lambda value: value != 2)
def deal_post(a: int, b: int) -> int:
    return RESULT

@deal.pre(lambda _: _.a * 2 > _.b - 1)
def short_pre(a: int, b: int) -> int:
    return RESULT

@deal.ensure(lambda _: deal.implies(_.result > _.a, _.result < _.b + 2))
def short_post(a: int, b: int) -> int:
    return RESULT

@deal.ensure(lambda a, b, result: max(a, b) - min(a, b) <= abs(result))
def deal_ensure(a: int, b: int) -> int:
    return RESULT
"""
"""Each function has preconditions only or postconditions only, so a contract error
of the library is unambiguous (icontract raises one error type for both)."""

_CONTRACT_ERRORS = (icontract.ViolationError, deal.PreContractError, deal.PostContractError)


@pytest.fixture(scope="module")
def differential(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[ModuleType, list[FunctionUnit]]:
    """The differential module, imported (real libraries), and its units as Custodes reads them."""
    path = tmp_path_factory.mktemp("differential") / "differential_contracts.py"
    path.write_text(_DIFFERENTIAL, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("differential_contracts", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    units = load_python_source(_DIFFERENTIAL, contract_libraries=BOTH)
    assert len(units) == 7
    return module, units


def _accepted(call: Callable[[], object]) -> bool:
    """Whether the library lets the call through (no contract error)."""
    try:
        call()
    except _CONTRACT_ERRORS:
        return False
    return True


def test_each_precondition_holds_exactly_when_the_library_accepts_the_call(
    differential: tuple[ModuleType, list[FunctionUnit]],
) -> None:
    module, units = differential
    checked = 0
    for unit in (u for u in units if u.spec.preconditions):
        function = getattr(module, unit.spec.name)
        for a, b in itertools.product(range(-4, 5), repeat=2):
            expected = all_hold(unit.spec.preconditions, {"a": a, "b": b})
            # deal passes the arguments as they are given: both ways must agree.
            positional = functools.partial(function, a, b)
            by_name = functools.partial(function, a=a, b=b)
            assert _accepted(positional) == expected, (unit.spec.name, a, b)
            assert _accepted(by_name) == expected, (unit.spec.name, a, b)
            checked += 1
    assert checked == 3 * 81


def test_each_postcondition_holds_exactly_when_the_library_accepts_the_result(
    differential: tuple[ModuleType, list[FunctionUnit]],
) -> None:
    module, units = differential
    checked = 0
    for unit in (u for u in units if u.spec.postconditions):
        function = getattr(module, unit.spec.name)
        for a, b, result in itertools.product(range(-3, 4), range(-3, 4), range(-4, 5)):
            module.RESULT = result
            expected = all_hold(unit.spec.postconditions, {"a": a, "b": b, "result": result})
            call = functools.partial(function, a, b)
            assert _accepted(call) == expected, (unit.spec.name, a, b, result)
            checked += 1
    assert checked == 4 * 7 * 7 * 9


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def test_the_cli_reads_libraries_only_when_asked() -> None:
    runner = CliRunner()
    paths = [str(FIXTURES / "icontract_contracts.py"), str(FIXTURES / "deal_contracts.py")]
    without = runner.invoke(app, ["audit", *paths, "--format", "json"])
    assert without.exit_code == 0, without.output
    assert json.loads(without.stdout)["unread_contracts"] == {"deal": 4, "icontract": 4}
    assert (
        "not audited: 4 functions with deal contracts and 4 functions with icontract "
        "contracts, which are read only with `--libraries deal,icontract`"
    ) in without.stderr
    with_libraries = runner.invoke(
        app,
        ["audit", *paths, "--libraries", "icontract, deal", "--max-mutants", "10", "-f", "json"],
    )
    assert with_libraries.exit_code == 1, with_libraries.output
    data = json.loads(with_libraries.stdout)
    assert len(data["functions"]) == 8
    assert data["unread_contracts"] == {}
    assert "not audited" not in with_libraries.stderr


def test_the_terminal_report_names_the_unread_library_contracts() -> None:
    result = CliRunner().invoke(app, ["audit", str(FIXTURES / "deal_contracts.py")])
    assert result.exit_code == 0
    assert (
        "Not audited: 4 functions with deal contracts, which are read only with "
        "`--libraries deal`." in " ".join(result.stdout.split())
    )


def test_an_unknown_library_is_a_usage_error() -> None:
    result = CliRunner().invoke(app, ["audit", str(FIXTURES), "--libraries", "icontract,pydantic"])
    assert result.exit_code == 2
    assert "unknown contract library `pydantic`; Custodes reads: deal, icontract" in result.output


def test_custodes_never_imports_the_libraries() -> None:
    # Reading is static: loading a library fixture imports neither library.
    code = (
        "import sys\n"
        "from custodes.adapters.python_adapter import PythonAdapter\n"
        "from custodes.adapters.base import AdapterOptions\n"
        f"from pathlib import Path\n"
        "adapter = PythonAdapter(AdapterOptions(contract_libraries=frozenset({'deal', 'icontract'})))\n"
        f"units = adapter.load_path(Path({str(FIXTURES / 'deal_contracts.py')!r})).units\n"
        "print(len(units), 'deal' in sys.modules, 'icontract' in sys.modules)\n"
    )
    import subprocess

    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=120
    )
    assert completed.stdout.split() == ["4", "False", "False"]
