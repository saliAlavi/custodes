"""Mutation testing of ``custodes audit-tests`` (ADR 0022 §5-6).

Everything runs for real: mutants come from the mutation engine, pytest runs in fresh
interpreter processes, and nothing in the user's files is changed.  The small projects are
written into temporary directories; the fixture project ``tests/fixtures/audit_tests`` is the
end-to-end case.
"""

from __future__ import annotations

import ast
import getpass
import hashlib
import os
import signal
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from custodes.api import audit_tests
from custodes.config import AuditConfig
from custodes.engines.mutants import generate_mutants, spliced_module_source
from custodes.errors import ExecutionError
from custodes.ir.schema import INT
from custodes.reporting.models import AuditTestsReport, FindingKind, MutantStatus, Severity
from custodes.runtime.base import ServedModule, SuiteRunJob
from custodes.runtime.pytest_runner import PytestRunner
from custodes.testaudit.discovery import ImportTable, package_of
from custodes.testaudit.mapping import map_tests, read_targets
from custodes.testaudit.mutation import MutationOptions
from custodes.testaudit.suite import SuiteAuditRequest, audit_test_suite

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "audit_tests"


def write_project(root: Path, files: dict[str, str]) -> Path:
    """Write ``files`` (relative path -> text) below ``root``, with a ``pyproject.toml``."""
    files = {"pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['src']\n", **files}
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8")
    return root


def digest(root: Path) -> dict[str, str]:
    """SHA-256 of every file below ``root`` (to show that nothing was changed)."""
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }


# ---------------------------------------------------------------------------
# Splicing mutants into the module's own text
# ---------------------------------------------------------------------------

TRICKY_MODULE = '''\
"""Module docstring."""
import math  # a comment that must survive

RATE = 3  # so must this one


def total(prices: list[int], tax: int = 0) -> int:
    """Sum."""
    subtotal = sum(prices)  # comment
    if subtotal > 100 and tax:
        subtotal -= 1
    elif subtotal < 0: subtotal = 0
    result = (subtotal +
              subtotal * tax)
    label = f"{result + 1}"
    é = "ü"; z = result if é else -1
    return result


class Cart:
    def add(self, n: int) -> bool:
        return not n > 2
'''


@pytest.mark.parametrize(("name", "return_type"), [("total", INT), ("Cart.add", None)])
def test_every_mutant_is_spliced_without_moving_a_line_or_losing_a_comment(
    name: str, return_type: object
) -> None:
    module = ast.parse(TRICKY_MODULE)
    owner, _, method = name.rpartition(".")
    if owner:
        (cls,) = [s for s in module.body if isinstance(s, ast.ClassDef)]
        function = next(s for s in cls.body if isinstance(s, ast.FunctionDef) and s.name == method)
    else:
        function = next(s for s in module.body if isinstance(s, ast.FunctionDef))
    mutants = generate_mutants(function, return_type, max_mutants=100).mutants  # type: ignore[arg-type]
    assert len(mutants) > 5
    for mutant in mutants:
        text = spliced_module_source(TRICKY_MODULE, name, mutant)
        assert text.count("\n") == TRICKY_MODULE.count("\n"), mutant.description
        assert "# a comment that must survive" in text
        assert "# so must this one" in text
        # The spliced text means exactly the original module with the mutant in place.
        spliced = ast.parse(text)
        expected = ast.parse(TRICKY_MODULE)
        if owner:
            (cls,) = [s for s in expected.body if isinstance(s, ast.ClassDef)]
            cls.body[0] = mutant.tree
        else:
            index = next(i for i, s in enumerate(expected.body) if isinstance(s, ast.FunctionDef))
            expected.body[index] = mutant.tree
        assert ast.dump(spliced) == ast.dump(expected), mutant.description


BLOCKS_MODULE = """\
\"\"\"Blocks whose bodies hold the mutated code.\"\"\"

DEFAULTS = {
    "a": 1,  # a comment that must survive
}


def blocks(text: str, x: int) -> int:
    y = 0
    try:
        y = int(text) * 2
    except ValueError:
        return len(text) + 1  # fall back
    with open(text) if x > 100 else _null() as handle:
        y += handle is None
    match x:
        case 1:
            y += 3  # so must this one
        case _:
            y -= x + 1
    y += (x +
          1)
    return y
"""


def test_mutants_inside_handlers_cases_and_with_blocks_keep_every_line() -> None:
    function = next(s for s in ast.parse(BLOCKS_MODULE).body if isinstance(s, ast.FunctionDef))
    mutants = generate_mutants(function, INT, max_mutants=200).mutants
    assert len(mutants) > 20
    for mutant in mutants:
        text = spliced_module_source(BLOCKS_MODULE, "blocks", mutant)
        assert text.count("\n") == BLOCKS_MODULE.count("\n"), mutant.description
        assert "# a comment that must survive" in text, mutant.description
        assert "# so must this one" in text, mutant.description
        assert "# fall back" in text, mutant.description
        changed = [
            number
            for number, (a, b) in enumerate(
                zip(BLOCKS_MODULE.splitlines(), text.splitlines(), strict=True), 1
            )
            if a != b
        ]
        assert changed, mutant.description
        assert mutant.line is not None
        assert min(changed) <= mutant.line <= max(changed), mutant.description


def test_a_one_line_change_is_spliced_as_written_without_extra_parentheses() -> None:
    source = (
        "def f(x: int) -> int:\n    if x < 0 or x > 100:  # range\n        return 0\n    return x\n"
    )
    function = ast.parse(source).body[0]
    assert isinstance(function, ast.FunctionDef)
    texts = {
        m.description: spliced_module_source(source, "f", m)
        for m in generate_mutants(function, INT).mutants
    }
    relational = next(t for d, t in texts.items() if "`x < 0` -> `x <= 0`" in d)
    assert relational.splitlines()[1] == "    if x <= 0 or x > 100:  # range"
    # Where precedence needs them, the parentheses stay (`x < 0 or x > 100` -> `and`).
    assert all(ast.parse(t) for t in texts.values())


def test_a_multi_line_statement_followed_by_a_semicolon_keeps_the_lines_below() -> None:
    source = (
        "def f(a: int, b: int) -> int:\n"
        "    a += (b +\n"
        "          1); c = 2\n"
        "    return a + c\n"
        "\n\n"
        "def g() -> int:\n"
        "    return 1\n"
    )
    function = ast.parse(source).body[0]
    assert isinstance(function, ast.FunctionDef)
    mutants = [
        m
        for m in generate_mutants(function, None, max_mutants=100).mutants
        if m.mutated.startswith("a -=")
    ]
    assert mutants
    for mutant in mutants:
        text = spliced_module_source(source, "f", mutant, line=function.lineno)
        assert text.count("\n") == source.count("\n"), text
        assert [n.lineno for n in ast.parse(text).body] == [1, 7], text


def test_a_mutant_of_an_unknown_function_is_an_error() -> None:
    module = ast.parse(TRICKY_MODULE)
    function = next(s for s in module.body if isinstance(s, ast.FunctionDef))
    mutant = generate_mutants(function, INT).mutants[0]
    with pytest.raises(ValueError, match="no definition `missing`"):
        spliced_module_source(TRICKY_MODULE, "missing", mutant)


def test_without_a_return_type_there_are_no_return_mutants() -> None:
    function = ast.parse("def f(x):\n    return x + 1\n").body[0]
    assert isinstance(function, ast.FunctionDef)
    operators = {m.operator.value for m in generate_mutants(function, None).mutants}
    assert "return" not in operators
    assert operators  # the arithmetic and constant mutants remain


# ---------------------------------------------------------------------------
# Mapping tests to target functions by their imports
# ---------------------------------------------------------------------------

MAPPING_PROJECT = {
    "src/shop/__init__.py": "from .stock import Stock\n",
    "src/shop/stock.py": """\
        class Stock:
            def __init__(self, n: int) -> None:
                self.n = n

            def add(self, k: int) -> int:
                self.n += k
                return self.n

            def unused(self) -> int:
                return 0
        """,
    "src/shop/prices.py": """\
        def discount(p: float) -> float:
            return p * 0.9

        def tax(p: float) -> float:
            return p * 0.2

        def never(p: float) -> float:
            return p
        """,
    "src/helpers.py": "def helper() -> int:\n    return 1\n",
    "tests/conftest.py": """\
        import pytest
        from shop.prices import tax

        @pytest.fixture
        def taxed():
            return tax(10.0)
        """,
    "tests/helpers.py": "VALUE = 1\n",
    "tests/test_stock.py": """\
        from shop import Stock

        def test_add():
            stock = Stock(1)
            assert stock.add(2) == 3
        """,
    "tests/test_prices.py": """\
        import shop.prices
        from shop.prices import never  # imported, never used
        import helpers  # the test directory's own helpers.py

        def test_discount():
            assert shop.prices.discount(10.0) == 9.0
            assert helpers.VALUE == 1
        """,
}


def mapping_of(root: Path) -> dict[str, list[str]]:
    tests = sorted((root / "tests").glob("test_*.py"))
    parsed = []
    for path in tests:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parsed.append((path, tree, ImportTable.of(tree)))
    targets = read_targets(
        root / "src", test_paths=[root / "tests"], test_directories=[root / "tests"]
    )

    def read_conftest(path: Path) -> tuple[ast.Module, ImportTable]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        return tree, ImportTable.of(tree)

    mapping = map_tests(parsed, targets, project_root=root, read_conftest=read_conftest)
    result = {m.function.full_name: [p.name for p in m.test_files] for m in mapping.mapped}
    result["<unmapped>"] = mapping.unmapped
    return result


def test_tests_map_to_the_functions_they_import_and_use(tmp_path: Path) -> None:
    root = write_project(tmp_path, MAPPING_PROJECT)
    assert mapping_of(root) == {
        # Re-exported by shop/__init__.py; __init__ because the class is used, add because
        # the file names it.
        "shop.stock.Stock.__init__": ["test_stock.py"],
        "shop.stock.Stock.add": ["test_stock.py"],
        # Through `import shop.prices` and `shop.prices.discount(...)`.
        "shop.prices.discount": ["test_prices.py"],
        # Used by conftest.py, so by every test file below it.
        "shop.prices.tax": ["test_prices.py", "test_stock.py"],
        # src/helpers.py, which the tests' own helpers.py shadows (so it is known only as
        # `src.helpers`, which no test imports), imported but never used, and the unused method.
        "<unmapped>": ["src.helpers.helper", "shop.prices.never", "shop.stock.Stock.unused"],
    }


def test_a_target_file_beside_its_tests_is_served(tmp_path: Path) -> None:
    """The test directory is on ``sys.path``; its module of the same name *is* the target."""
    write_project(
        tmp_path,
        {
            "pricing.py": "def half(x: int) -> int:\n    return x // 2\n",
            "test_pricing.py": "from pricing import half\n\n"
            "def test_half():\n    assert half(4) == 2\n",
        },
    )
    targets = read_targets(
        tmp_path / "pricing.py",
        test_paths=[tmp_path / "test_pricing.py"],
        test_directories=[tmp_path],
    )
    assert targets.by_name["pricing"].path == tmp_path / "pricing.py"
    # A different `pricing.py` in the test directory would be imported instead: not served.
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "pricing.py").write_text("def half(x: int) -> int:\n    return 0\n")
    shadowed = read_targets(
        tmp_path / "src", test_paths=[tmp_path / "test_pricing.py"], test_directories=[tmp_path]
    )
    assert "pricing" not in shadowed.by_name
    assert shadowed.by_name["src.pricing"].path == tmp_path / "src" / "pricing.py"


# ---------------------------------------------------------------------------
# The pytest runner
# ---------------------------------------------------------------------------


def test_the_runner_serves_a_mutant_under_the_original_path_and_changes_no_file(
    tmp_path: Path,
) -> None:
    root = write_project(
        tmp_path,
        {
            "src/calc.py": "def double(x: int) -> int:\n    return x * 2\n",
            "tests/test_calc.py": """\
                import calc

                def test_double():
                    assert calc.double(3) == 6

                def test_file():
                    assert calc.__file__.endswith("calc.py")
                """,
        },
    )
    before = digest(root)
    module = ServedModule(path=str(root / "src" / "calc.py"))
    mutant = module.model_copy(update={"source": "def double(x: int) -> int:\n    return x * 3\n"})
    job = SuiteRunJob(
        test_files=[str(root / "tests" / "test_calc.py")],
        cwd=str(root),
        served=[module],
        timeout_s=120,
    )
    original, mutated = PytestRunner(jobs=2).run([job, job.model_copy(update={"served": [mutant]})])
    assert (original.status, original.passed, original.imported) == ("passed", 2, [module.path])
    assert mutated.status == "failed"
    assert mutated.failed == ["tests/test_calc.py::test_double"]
    assert digest(root) == before  # no file changed, no bytecode written


def test_a_run_that_exceeds_its_time_limit_is_a_timeout(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {"tests/test_slow.py": "import time\n\ndef test_slow():\n    time.sleep(60)\n"},
    )
    job = SuiteRunJob(test_files=[str(root / "tests" / "test_slow.py")], cwd=str(root), timeout_s=3)
    (outcome,) = PytestRunner().run([job])
    assert outcome.status == "timeout"
    assert outcome.exit_code is None


def test_a_missing_interpreter_is_an_execution_error(tmp_path: Path) -> None:
    root = write_project(tmp_path, {"tests/test_a.py": "def test_a():\n    assert 1\n"})
    job = SuiteRunJob(test_files=[str(root / "tests" / "test_a.py")], cwd=str(root), timeout_s=30)
    with pytest.raises(ExecutionError, match="cannot start the test run"):
        PytestRunner(python=str(tmp_path / "no-such-python")).run([job])


def test_the_bootstrap_imports_nothing_from_custodes() -> None:
    """It runs in the project's interpreter, which need not have Custodes installed."""
    source = (REPO_ROOT / "src" / "custodes" / "runtime" / "pytest_bootstrap.py").read_text()
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "custodes" not in imported
    assert imported <= {
        "__future__",
        "collections",
        "importlib",
        "io",
        "json",
        "linecache",
        "operator",
        "os",
        "pytest",
        "resource",
        "signal",
        "sys",
        "threading",
        "tokenize",
        "types",
        "typing",
    }


# ---------------------------------------------------------------------------
# End to end: the fixture project
# ---------------------------------------------------------------------------


FIXTURE_DIGESTS: dict[str, dict[str, str]] = {}
"""The fixture project's file digests before and after :func:`fixture_report` ran."""


@pytest.fixture(scope="module")
def fixture_report() -> AuditTestsReport:
    cwd = os.getcwd()
    FIXTURE_DIGESTS["before"] = digest(FIXTURE)
    os.chdir(FIXTURE)
    try:
        return audit_tests(["tests"], target="src", jobs=4)
    finally:
        os.chdir(cwd)
        FIXTURE_DIGESTS["after"] = digest(FIXTURE)


@pytest.mark.slow
def test_strong_tests_kill_every_mutant_and_weak_tests_do_not(
    fixture_report: AuditTestsReport,
) -> None:
    mutation = fixture_report.mutation
    assert mutation.requested
    assert mutation.skipped_reason is None
    counts = {f.function: (f.killed, f.survived, f.unknown) for f in mutation.functions}
    assert counts == {
        "shop.cart.total": (5, 0, 0),
        "shop.cart.item_count": (2, 0, 0),
        "shop.inventory.Stock.__init__": (6, 0, 0),
        "shop.inventory.Stock.add": (4, 0, 0),
        "shop.inventory.Stock.remove": (7, 0, 0),
        "shop.pricing.discount": (7, 12, 0),  # test_weak.py checks one easy case only
    }
    scores = {f.function: f.mks for f in mutation.functions}
    assert scores.pop("shop.pricing.discount") == 7 / 19
    assert scores == {
        "shop.cart.total": 1.0,
        "shop.cart.item_count": 1.0,
        "shop.inventory.Stock.__init__": 1.0,
        "shop.inventory.Stock.add": 1.0,
        "shop.inventory.Stock.remove": 1.0,
    }
    assert mutation.unmapped == ["shop.pricing.apply_coupon"]
    (discount,) = [f for f in mutation.functions if f.function == "shop.pricing.discount"]
    assert discount.test_files == [
        "tests/test_over_mocked.py",
        "tests/test_swallow.py",
        "tests/test_weak.py",
    ]
    assert discount.unknown == 0
    (finding,) = discount.findings
    assert (finding.kind, finding.severity) == (FindingKind.WEAK_TEST_SUITE, Severity.HIGH)
    assert finding.location is not None
    assert (finding.location.path, finding.location.line) == ("src/shop/pricing.py", 4)
    killed = [m for m in discount.mutants if m.status is MutantStatus.KILLED]
    assert killed
    assert all(m.killed_by and m.killed_by.startswith("tests/") for m in killed)
    survivor = next(m for m in discount.mutants if m.status is MutantStatus.SURVIVED)
    assert survivor.diff.startswith("--- src/shop/pricing.py\n+++ src/shop/pricing.py (mutant)")
    assert not fixture_report.passed
    assert "`shop.pricing.discount`: mutation kill score" in fixture_report.failure_reasons[-1]


@pytest.mark.slow
def test_mutation_results_do_not_depend_on_parallel_runs(
    fixture_report: AuditTestsReport,
) -> None:
    cwd = os.getcwd()
    os.chdir(FIXTURE)
    try:
        sequential = audit_tests(["tests"], target="src", jobs=1)
    finally:
        os.chdir(cwd)
    assert sequential.model_dump() == fixture_report.model_dump()


def test_the_fixture_project_is_unchanged_after_mutation_testing(
    fixture_report: AuditTestsReport,
) -> None:
    assert fixture_report.mutation.functions
    assert FIXTURE_DIGESTS["after"] == FIXTURE_DIGESTS["before"]


# ---------------------------------------------------------------------------
# UNKNOWN is never a kill; runs that cannot be used fail the gate
# ---------------------------------------------------------------------------


def suite_report(root: Path, **options: float) -> AuditTestsReport:
    request = SuiteAuditRequest(
        paths=[root / "tests"],
        target=root / "src",
        config=AuditConfig(),
        options=MutationOptions(**options),  # type: ignore[arg-type]
        project_root=root,
    )
    return audit_test_suite(request, lambda: PytestRunner(jobs=2))


def test_a_mutant_that_hangs_or_breaks_the_import_is_unknown(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            "src/count.py": """\
                def countdown(n: int) -> int:
                    steps = 0
                    while n > 0:
                        n -= 1
                        steps += 1
                    return steps


                def checked(n: int) -> int:
                    if n < 0:
                        raise ValueError("negative")
                    return n


                LIMIT = checked(5)
                """,
            "tests/test_count.py": """\
                from count import checked, countdown

                def test_countdown():
                    assert countdown(3) == 3

                def test_checked():
                    assert checked(2) == 2
                """,
        },
    )
    report = suite_report(root, mutant_timeout_floor_s=3, test_timeout_s=120)
    functions = {f.function: f for f in report.mutation.functions}
    countdown = functions["count.countdown"]
    hangs = [m for m in countdown.mutants if m.description.endswith("`n += 1`")]
    assert [m.status for m in hangs] == [MutantStatus.UNKNOWN]
    assert hangs[0].reason is not None
    assert "not counted as a kill" in hangs[0].reason
    checked = functions["count.checked"]
    # `if True: raise` runs at import time (LIMIT = checked(5)): the tests cannot even be
    # collected, which is no evidence that they would notice the change.
    broken = [m for m in checked.mutants if "`if True`" in m.description]
    assert [m.status for m in broken] == [MutantStatus.UNKNOWN]
    assert broken[0].reason is not None
    assert "pytest ended with" in broken[0].reason
    for function in (countdown, checked):
        assert function.unknown >= 1
        assert all(m.status is not MutantStatus.KILLED or m.killed_by for m in function.mutants)
        assert function.killed + function.survived + function.unknown == function.evaluated


def test_tests_that_fail_on_the_original_code_are_not_mutation_tested(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            "src/calc.py": "def double(x: int) -> int:\n    return x * 2\n",
            "tests/test_calc.py": "from calc import double\n\n"
            "def test_double():\n    assert double(3) == 7\n",
        },
    )
    report = suite_report(root)
    (function,) = report.mutation.functions
    assert not function.tested
    assert function.not_tested_reason == (
        "the tests fail on the original code (first failure: `tests/test_calc.py::test_double`)"
    )
    assert function.mutants == []
    assert not report.passed
    assert report.failure_reasons == [
        "`calc.double`: not mutation-tested: the tests fail on the original code (first "
        "failure: `tests/test_calc.py::test_double`); not a pass"
    ]


def test_a_target_that_no_test_uses_fails_the_gate(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            "src/calc.py": "def double(x: int) -> int:\n    return x * 2\n",
            "tests/test_other.py": "def test_other():\n    assert sum([1, 2]) == 3\n",
        },
    )
    report = suite_report(root)
    assert report.mutation.functions == []
    assert report.mutation.unmapped == ["calc.double"]
    assert report.failure_reasons == [
        f"mutation testing of `{root / 'src'}` found no target function that a test file "
        "imports and uses, so nothing was mutation-tested"
    ]


def test_without_a_target_only_the_static_checks_run(tmp_path: Path) -> None:
    root = write_project(
        tmp_path, {"tests/test_a.py": "def test_a():\n    assert sorted([2, 1]) == [1, 2]\n"}
    )
    report = audit_tests([root / "tests"])
    assert report.passed
    assert not report.mutation.requested
    assert report.mutation.skipped_reason == "no --target was given, so only the static checks ran"
    no_mutation = audit_tests([root / "tests"], target=root / "tests", mutation=False)
    assert no_mutation.mutation.skipped_reason == "--no-mutation: only the static checks ran"
    assert no_mutation.passed


# ---------------------------------------------------------------------------
# Regressions found by review: verdict integrity
# ---------------------------------------------------------------------------


def test_a_failure_of_tests_that_are_not_repeatable_is_no_kill(tmp_path: Path) -> None:
    """The first test fails on any run after the first one (it leaves a file behind), before
    the module is even imported: no mutant may count as killed by it."""
    root = write_project(
        tmp_path,
        {
            "src/calc.py": "def scale(x: int, k: int) -> int:\n    return x * k\n",
            "tests/test_calc.py": """\
                import os

                def test_first_run_only():
                    assert not os.path.exists("state.flag")
                    open("state.flag", "w").close()

                def test_scale():
                    from calc import scale
                    assert scale(2, 3) >= 0
                """,
        },
    )
    report = suite_report(root, max_mutants=4)
    (function,) = report.mutation.functions
    assert function.killed == 0
    assert not function.tested
    assert function.not_tested_reason is not None
    assert function.not_tested_reason.startswith("the tests are not repeatable")
    assert not report.passed


def test_a_collection_error_is_never_a_kill_even_when_pytest_goes_on(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['src']\n"
            'addopts = "--continue-on-collection-errors"\n',
            "src/count.py": """\
                def checked(n: int) -> int:
                    if n < 0:
                        raise ValueError("negative")
                    return n


                LIMIT = checked(5)
                """,
            "tests/test_count.py": """\
                from count import checked

                def test_checked():
                    assert checked(2) == 2
                """,
        },
    )
    report = suite_report(root, mutant_timeout_floor_s=3, test_timeout_s=120)
    (checked,) = report.mutation.functions
    broken = [m for m in checked.mutants if "`if True`" in m.description]
    assert [m.status for m in broken] == [MutantStatus.UNKNOWN]
    assert broken[0].reason is not None
    assert "collect" in broken[0].reason


def _runner_job(root: Path, test: str, module: ServedModule, **update: object) -> SuiteRunJob:
    job = SuiteRunJob(test_files=[str(root / test)], cwd=str(root), served=[module], timeout_s=120)
    return job.model_copy(update=update)


def test_mutant_text_is_compiled_in_the_files_declared_encoding(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            "tests/test_label.py": "from label import label\n\ndef test_label():\n"
            '    assert label() == "caf\\u00e9"\n'
        },
    )
    source = '# -*- coding: latin-1 -*-\ndef label() -> str:\n    return "caf\u00e9"\n'
    (root / "src").mkdir()
    (root / "src" / "label.py").write_bytes(source.encode("latin-1"))
    served = ServedModule(path=str(root / "src" / "label.py"), source=source)
    (outcome,) = PytestRunner().run([_runner_job(root, "tests/test_label.py", served)])
    assert (outcome.status, outcome.passed) == ("passed", 1), outcome.detail


def test_a_mutated_package_can_read_its_data_files(tmp_path: Path) -> None:
    init = (
        "import pkgutil\n\n"
        "def greeting() -> str:\n"
        '    return pkgutil.get_data(__name__, "data.txt").decode().strip()\n'
    )
    root = write_project(
        tmp_path,
        {
            "src/pkg/__init__.py": init,
            "src/pkg/data.txt": "hello\n",
            "tests/test_pkg.py": "from pkg import greeting\n\ndef test_greeting():\n"
            '    assert greeting() == "hello"\n',
        },
    )
    served = ServedModule(path=str(root / "src" / "pkg" / "__init__.py"), source=init)
    (outcome,) = PytestRunner().run([_runner_job(root, "tests/test_pkg.py", served)])
    assert (outcome.status, outcome.passed) == ("passed", 1), outcome.detail


def test_report_and_log_files_the_project_configures_are_not_written(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['src']\n"
            'addopts = "--junitxml=reports/junit.xml"\nlog_file = "pytest.log"\n',
            "reports/junit.xml": "my own report\n",
            "pytest.log": "my own log\n",
            "src/calc.py": "def double(x: int) -> int:\n    return x * 2\n",
            "tests/test_calc.py": "from calc import double\n\ndef test_double():\n"
            "    assert double(3) == 6\n",
        },
    )
    before = digest(root)
    report = suite_report(root, max_mutants=3)
    (function,) = report.mutation.functions
    assert function.tested, function.not_tested_reason
    assert digest(root) == before


def test_runs_work_when_plugin_autoloading_is_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    root = write_project(tmp_path, {"tests/test_a.py": "def test_a():\n    assert 1 + 1 == 2\n"})
    job = SuiteRunJob(test_files=[str(root / "tests" / "test_a.py")], cwd=str(root), timeout_s=60)
    (outcome,) = PytestRunner().run([job])
    assert (outcome.status, outcome.passed) == ("passed", 1), outcome.detail


def test_a_relative_interpreter_path_is_resolved_from_the_callers_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = write_project(tmp_path / "project", {"tests/test_a.py": "def test_a():\n    pass\n"})
    monkeypatch.chdir(tmp_path)
    # The project's runs start in `root`, where this relative path leads nowhere.
    relative = os.path.relpath(sys.executable, tmp_path)
    assert not (root / relative).exists()
    job = SuiteRunJob(test_files=[str(root / "tests" / "test_a.py")], cwd=str(root), timeout_s=60)
    runner = PytestRunner(python=relative)
    assert runner.python == os.path.abspath(relative)
    (outcome,) = runner.run([job])
    assert outcome.status == "passed", outcome.detail


def test_runs_do_not_touch_the_users_pytest_temporary_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    temporary = tmp_path / "tmproot"
    kept = temporary / f"pytest-of-{getpass.getuser()}" / "pytest-0"
    kept.mkdir(parents=True)
    (kept / "my_debug_output").write_text("keep me\n")
    monkeypatch.setenv("TMPDIR", str(temporary))
    root = write_project(
        tmp_path / "project",
        {"tests/test_t.py": "def test_t(tmp_path):\n    (tmp_path / 'x').write_text('1')\n"},
    )
    job = SuiteRunJob(test_files=[str(root / "tests" / "test_t.py")], cwd=str(root), timeout_s=60)
    outcomes = PytestRunner(jobs=2).run([job] * 5)
    assert [o.status for o in outcomes] == ["passed"] * 5
    assert (kept / "my_debug_output").read_text() == "keep me\n"


@pytest.mark.skipif(sys.platform == "win32", reason="SIGINT to oneself is POSIX")
def test_ctrl_c_stops_a_batch_of_runs_at_once(tmp_path: Path) -> None:
    root = write_project(
        tmp_path, {"tests/test_slow.py": "import time\n\ndef test_slow():\n    time.sleep(40)\n"}
    )
    job = SuiteRunJob(
        test_files=[str(root / "tests" / "test_slow.py")], cwd=str(root), timeout_s=90
    )
    timer = threading.Timer(2.0, os.kill, (os.getpid(), signal.SIGINT))
    started = time.monotonic()
    timer.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            PytestRunner(jobs=2).run([job] * 4)
    finally:
        timer.cancel()
    assert time.monotonic() - started < 20


def test_a_timed_out_mutant_is_reported_without_the_measured_limit(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            "src/count.py": """\
                def countdown(n: int) -> int:
                    steps = 0
                    while n > 0:
                        n -= 1
                        steps += 1
                    return steps
                """,
            "tests/test_count.py": "from count import countdown\n\ndef test_countdown():\n"
            "    assert countdown(3) == 3\n",
        },
    )
    report = suite_report(root, mutant_timeout_floor_s=3, test_timeout_s=120)
    (countdown,) = report.mutation.functions
    hangs = [m for m in countdown.mutants if m.description.endswith("`n += 1`")]
    assert [m.reason for m in hangs] == [
        "the tests did not finish within the time limit (a time-out is not counted as a kill)"
    ]


# ---------------------------------------------------------------------------
# Regressions found by review: mapping
# ---------------------------------------------------------------------------


def mapped_names(
    root: Path, *, tests: str = "tests", target: str = "src"
) -> tuple[list[str], list[str]]:
    """``(mapped, unmapped)`` full names for the test files below ``root / tests``."""
    test_root = root / tests
    files = sorted(p for p in test_root.rglob("*.py") if p.name.startswith("test_") and p.is_file())
    parsed = []
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parsed.append((path, tree, ImportTable.of(tree, package=package_of(path))))
    targets = read_targets(
        root / target,
        test_paths=[test_root],
        test_directories=sorted({p.parent for p in files}),
        project_root=root,
    )

    def read_conftest(path: Path) -> tuple[ast.Module, ImportTable]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        return tree, ImportTable.of(tree, package=package_of(path))

    mapping = map_tests(parsed, targets, project_root=root, read_conftest=read_conftest)
    return sorted(m.function.full_name for m in mapping.mapped), sorted(mapping.unmapped)


def test_a_property_getter_and_setter_are_separate_functions(tmp_path: Path) -> None:
    source = """\
        class Temperature:
            def __init__(self, celsius: float) -> None:
                self._c = celsius

            @property
            def fahrenheit(self) -> float:
                return self._c * 9 / 5 + 32

            @fahrenheit.setter
            def fahrenheit(self, value: float) -> None:
                self._c = (value - 32) * 5 / 9
        """
    root = write_project(
        tmp_path,
        {
            "src/temp.py": source,
            "tests/test_temp.py": """\
                from temp import Temperature

                def test_reads():
                    assert Temperature(100).fahrenheit == 212
                """,
        },
    )
    assert mapped_names(root) == (
        ["temp.Temperature.__init__", "temp.Temperature.fahrenheit"],
        ["temp.Temperature.fahrenheit.setter"],
    )
    targets = read_targets(root / "src", test_paths=[root / "tests"], test_directories=[])
    getter = next(
        f for f in targets.by_name["temp"].definitions() if f.full_name.endswith("fahrenheit")
    )
    assert getter.node.lineno == 6
    mutant = generate_mutants(getter.node, None).mutants[0]
    spliced = spliced_module_source(
        textwrap.dedent(source), "Temperature.fahrenheit", mutant, line=getter.node.lineno
    )
    changed = [
        number
        for number, (a, b) in enumerate(
            zip(textwrap.dedent(source).splitlines(), spliced.splitlines(), strict=True), 1
        )
        if a != b
    ]
    assert changed
    assert all(6 <= n <= 7 for n in changed)


def test_namespace_directories_map_under_the_names_the_tests_import(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            "src/ns/utils.py": "def double(x: int) -> int:\n    return x * 2\n",
            "src/app/calc.py": "def inc(x: int) -> int:\n    return x + 1\n",
            "src/nsa/utils.py": "def half(x: int) -> int:\n    return x // 2\n",
            "tests/utils.py": "VALUE = 1\n",
            "tests/test_ns.py": """\
                from app.calc import inc
                from ns.utils import double
                from nsa.utils import half

                def test_all():
                    assert (inc(1), double(2), half(4)) == (2, 4, 2)
                """,
        },
    )
    assert mapped_names(root) == (["app.calc.inc", "ns.utils.double", "nsa.utils.half"], [])


def test_a_test_package_does_not_shadow_a_target_of_the_same_name(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            "src/utils.py": "def double(x: int) -> int:\n    return x * 2\n",
            "tests/__init__.py": "",
            "tests/utils.py": "VALUE = 1\n",
            "tests/test_utils.py": "import utils\n\ndef test_double():\n"
            "    assert utils.double(2) == 4\n",
        },
    )
    assert mapped_names(root) == (["utils.double"], [])


def test_fixture_classes_from_conftest_map_the_methods_a_test_calls(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            "src/shop/__init__.py": "",
            "src/shop/cart.py": """\
                class Cart:
                    def __init__(self) -> None:
                        self.items: list[int] = []

                    def add(self, price: int) -> None:
                        self.items.append(price)

                    def total(self) -> int:
                        return sum(self.items)

                    def clear(self) -> None:
                        self.items = []
                """,
            "tests/conftest.py": """\
                import pytest
                from shop.cart import Cart

                @pytest.fixture
                def cart():
                    return Cart()
                """,
            "tests/test_cart.py": """\
                def test_total(cart):
                    cart.add(3)
                    assert cart.total() == 3
                """,
        },
    )
    assert mapped_names(root) == (
        ["shop.cart.Cart.__init__", "shop.cart.Cart.add", "shop.cart.Cart.total"],
        ["shop.cart.Cart.clear"],
    )


def test_re_exports_through_a_star_import_or_above_a_single_file_target_are_followed(
    tmp_path: Path,
) -> None:
    root = write_project(
        tmp_path,
        {
            "src/pkg/__init__.py": "from .core import *\nfrom .extra import half\n",
            "src/pkg/core.py": "def inc(x: int) -> int:\n    return x + 1\n",
            "src/pkg/extra.py": "def half(x: int) -> int:\n    return x // 2\n",
            "tests/test_pkg.py": "from pkg import half, inc\n\ndef test_pkg():\n"
            "    assert (inc(1), half(4)) == (2, 2)\n",
        },
    )
    assert mapped_names(root) == (["pkg.core.inc", "pkg.extra.half"], [])
    assert mapped_names(root, target="src/pkg/extra.py") == (["pkg.extra.half"], [])


def test_a_flat_project_audited_as_a_whole_is_mutation_tested(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            "pyproject.toml": "[project]\nname = 'flat'\n",
            "calc.py": "def inc(x: int) -> int:\n    return x + 1\n",
            "test_calc.py": "from calc import inc\n\ndef test_inc():\n"
            "    assert inc(3) == 4\n    assert inc(-1) == 0\n",
        },
    )
    request = SuiteAuditRequest(paths=[root], target=root, project_root=root)
    report = audit_test_suite(request, lambda: PytestRunner(jobs=2))
    (function,) = report.mutation.functions
    assert function.function == "calc.inc"
    assert function.tested, function.not_tested_reason
    assert function.killed > 0
    # A helper inside a test directory that lies within the target is not production code.
    (root / "tests").mkdir()
    (root / "tests" / "helpers.py").write_text("def make() -> int:\n    return 1\n")
    (root / "test_calc.py").rename(root / "tests" / "test_calc.py")
    assert mapped_names(root, tests="tests", target=".") == (["calc.inc"], [])


def test_a_module_named_like_the_standard_library_shadows_nothing(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            "src/myapp/inspect.py": "def describe() -> str:\n    return 'x'\n",
            "src/myapp/calc.py": "def inc(x: int) -> int:\n    return x + 1\n",
            "tests/test_calc.py": "from myapp.calc import inc\n\ndef test_inc():\n"
            "    assert inc(3) == 4\n",
        },
    )
    report = suite_report(root, max_mutants=3)
    (function,) = report.mutation.functions
    assert function.function == "myapp.calc.inc"
    assert function.tested, function.not_tested_reason


def test_mapped_functions_that_cannot_be_mutated_have_their_own_gate_reason(
    tmp_path: Path,
) -> None:
    root = write_project(
        tmp_path,
        {
            "src/box.py": "class Box:\n    def __init__(self) -> None:\n        pass\n",
            "tests/test_box.py": "from box import Box\n\ndef test_box():\n"
            "    assert isinstance(Box(), Box)\n",
        },
    )
    report = suite_report(root)
    assert report.mutation.not_mutated == [
        "box.Box.__init__: the function has no code Custodes can mutate"
    ]
    assert report.failure_reasons == [
        f"mutation testing of `{root / 'src'}` mapped 1 function, but none could be "
        "mutated (see `not_mutated`), so nothing was mutation-tested"
    ]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_mutants", 0),
        ("max_mutants", -1),
        ("min_mks", 1.5),
        ("min_mks", float("nan")),
        ("test_timeout_s", 0),
        ("test_timeout_s", float("inf")),
        ("test_timeout_s", float("nan")),
        ("mutant_timeout_floor_s", float("inf")),
    ],
)
def test_limits_that_cannot_work_are_rejected(field: str, value: float) -> None:
    with pytest.raises(ValueError, match=field):
        MutationOptions(**{field: value})


# ---------------------------------------------------------------------------
# Regressions found by the second review: how the runs treat the project's pytest setup
# ---------------------------------------------------------------------------

CALC_PROJECT = {
    "src/calc.py": "def double(x: int) -> int:\n    return x * 2\n",
    "tests/test_calc.py": "from calc import double\n\ndef test_double():\n"
    "    assert double(3) == 6\n    assert double(-2) == -4\n",
}


def calc_job(root: Path, source: str | None = None, **update: object) -> SuiteRunJob:
    served = ServedModule(path=str(root / "src" / "calc.py"), source=source)
    return _runner_job(root, "tests/test_calc.py", served, **update)


def test_plugins_loaded_by_name_never_run_tests_in_workers_or_write_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With autoloading off, `-p` loads xdist and pytest-cov anyway: the tests must still run
    # in the process that serves the mutant, and no coverage file may land in the project.
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    root = write_project(
        tmp_path,
        {
            **CALC_PROJECT,
            "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['src']\n"
            'addopts = "-p xdist -n 2 -p pytest_cov --cov=calc --cov-report=xml"\n',
            "conftest.py": "import calc  # imported in the controlling process\n",
        },
    )
    before = digest(root)
    report = suite_report(root, max_mutants=5)
    (function,) = report.mutation.functions
    assert function.tested, function.not_tested_reason
    assert function.survived == 0
    assert function.killed >= 1
    assert digest(root) == before


@pytest.mark.parametrize(
    "addopts",
    ["-p no:cov", "-p no:xdist", "-p no:hypothesispytest", "--ff --strict-config", "--sw --lf"],
)
def test_valid_project_options_still_run(tmp_path: Path, addopts: str) -> None:
    root = write_project(
        tmp_path,
        {
            **CALC_PROJECT,
            "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['src']\n"
            f'addopts = "{addopts}"\ncache_dir = ".cache/pytest"\n',
        },
    )
    before = digest(root)
    (outcome,) = PytestRunner().run([calc_job(root)])
    assert (outcome.status, outcome.passed) == ("passed", 1), outcome.detail
    assert digest(root) == before  # no cache written into the project


def test_the_cache_of_one_run_never_selects_the_tests_of_the_next(tmp_path: Path) -> None:
    # `--lf` reads the failures that the cache remembers: a mutant's failure must not make the
    # next run (another mutant) pick its tests from it.
    root = write_project(
        tmp_path,
        {
            **CALC_PROJECT,
            "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['src']\n"
            'addopts = "--lf"\n',
            "tests/test_other.py": "def test_other():\n    assert True\n",
        },
    )
    files = [str(root / "tests" / "test_calc.py"), str(root / "tests" / "test_other.py")]
    broken = "def double(x: int) -> int:\n    return x * 3\n"
    jobs = [calc_job(root, broken, test_files=files), calc_job(root, test_files=files)]
    first, second = PytestRunner().run(jobs)
    assert first.status == "failed"
    assert (second.status, second.passed) == ("passed", 2), second.detail


def test_a_pytest_timeout_expiry_is_a_time_out_not_a_failure(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            **CALC_PROJECT,
            "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['src']\ntimeout = 1\n",
        },
    )
    hangs = "def double(x: int) -> int:\n    while True:\n        pass\n"
    (outcome,) = PytestRunner().run([calc_job(root, hangs)])
    assert outcome.status == "timeout", outcome.detail
    assert outcome.detail is not None
    assert "pytest-timeout" in outcome.detail
    assert "tests/test_calc.py::test_double" in outcome.detail


def test_a_debug_option_of_the_project_changes_no_file(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            **CALC_PROJECT,
            "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['src']\n"
            'addopts = "--debug"\n',
        },
    )
    before = digest(root)
    (outcome,) = PytestRunner().run([calc_job(root)])
    assert (outcome.status, outcome.passed) == ("passed", 1), outcome.detail
    assert digest(root) == before


def test_no_test_output_is_sent_to_a_pastebin(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            **CALC_PROJECT,
            "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['src']\n"
            'addopts = "--pastebin=all"\n',
            # The network is never used: a test that sends anything fails the run.
            "conftest.py": "import socket\n\n"
            "def _no_network(*args, **kwargs):\n"
            "    raise RuntimeError('network used')\n\n"
            "socket.create_connection = _no_network\n",
        },
    )
    (outcome,) = PytestRunner().run([calc_job(root)])
    assert (outcome.status, outcome.passed) == ("passed", 1), outcome.detail


@pytest.mark.parametrize(
    "setup",
    [
        {"tests/conftest.py": "import pytest\n\npytest.register_assert_rewrite('calc')\n"},
        {
            "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['src']\n"
            "python_files = ['*.py']\n"
        },
    ],
    ids=["register_assert_rewrite", "python_files"],
)
def test_targets_whose_asserts_pytest_rewrites_are_watched(
    tmp_path: Path, setup: dict[str, str]
) -> None:
    root = write_project(tmp_path, {**CALC_PROJECT, **setup})
    report = suite_report(root, max_mutants=5)
    (function,) = report.mutation.functions
    assert function.tested, function.not_tested_reason
    assert function.killed >= 1


HOOK_CONFTEST = """\
import ast
import os
import sys
from importlib.machinery import SOURCE_SUFFIXES, FileFinder, SourceFileLoader
from pathlib import Path

SOURCES = os.path.realpath(Path(__file__).parents[1] / "src")


class Hooked(SourceFileLoader):
    def source_to_code(self, data, path, *args, **kwargs):
        tree = ast.parse(data)
        tree.body.append(ast.parse("HOOKED = True").body[0])
        return compile(tree, path, "exec", dont_inherit=True)


_finder_for = FileFinder.path_hook((Hooked, SOURCE_SUFFIXES))


def hook(path):
    # Only the project's own sources, as beartype.claw hooks the packages it is given.
    if os.path.realpath(path) != SOURCES:
        raise ImportError(path)
    return _finder_for(path)


sys.path_hooks.insert(0, hook)
sys.path_importer_cache.clear()
"""


def test_a_mutant_goes_through_the_projects_own_import_hook(tmp_path: Path) -> None:
    # The project's loader adds `HOOKED` to every module (as beartype.claw adds checks).  A
    # mutant served without it would fail the test for the wrong reason (a false kill).
    root = write_project(
        tmp_path,
        {
            "src/calc.py": CALC_PROJECT["src/calc.py"],
            "tests/conftest.py": HOOK_CONFTEST,
            "tests/test_calc.py": "import calc\n\ndef test_hooked():\n"
            "    assert calc.HOOKED\n    assert calc.double(3) is not None\n",
        },
    )
    report = suite_report(root, max_mutants=5)
    (function,) = report.mutation.functions
    assert function.tested, function.not_tested_reason
    assert function.killed == 0
    assert function.survived >= 1


def test_a_mutant_that_only_a_foreign_loader_can_import_is_unknown(tmp_path: Path) -> None:
    conftest = """\
        import importlib.abc
        import importlib.util
        import sys
        from pathlib import Path

        SOURCE = Path(__file__).parents[1] / "src" / "calc.py"


        class Loader(importlib.abc.Loader):
            def create_module(self, spec):
                return None

            def exec_module(self, module):
                code = compile(SOURCE.read_text(), str(SOURCE), "exec")
                exec(code, module.__dict__)


        class Finder(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path, target=None):
                if name != "calc":
                    return None
                return importlib.util.spec_from_file_location(name, SOURCE, loader=Loader())


        sys.meta_path.insert(0, Finder())
        """
    root = write_project(tmp_path, {**CALC_PROJECT, "tests/conftest.py": conftest})
    report = suite_report(root, max_mutants=5)
    (function,) = report.mutation.functions
    assert function.tested, function.not_tested_reason
    assert function.evaluated >= 1
    assert function.unknown == function.evaluated
    reasons = {m.reason for m in function.mutants}
    assert len(reasons) == 1
    (reason,) = reasons
    assert reason is not None
    assert "conftest.Loader" in reason


def test_code_that_reads_its_own_source_sees_the_mutant(tmp_path: Path) -> None:
    # A decorator that rebuilds the function from `inspect.getsource` (as typeguard's
    # @typechecked does) must rebuild the mutant, not the file on disk.
    module = """\
        import inspect
        import textwrap


        def rebuilt(function):
            lines = textwrap.dedent(inspect.getsource(function)).splitlines()
            namespace = {}
            exec("\\n".join(lines[1:]), namespace)
            return namespace[function.__name__]


        @rebuilt
        def area(w: int, h: int) -> int:
            return w * h + 1
        """
    root = write_project(
        tmp_path,
        {
            "src/geo.py": module,
            "tests/test_geo.py": "from geo import area\n\ndef test_area():\n"
            "    assert area(2, 3) == 7\n    assert area(0, 5) == 1\n",
        },
    )
    report = suite_report(root, max_mutants=6)
    (function,) = report.mutation.functions
    assert function.tested, function.not_tested_reason
    assert function.survived == 0
    assert function.killed >= 1


# The real packages, for the two tests above.  A test that passes only with the package's
# checks in place fails on a mutant served without them: a false kill.

TEXT_IS_REJECTED = """\
    import pytest
    from {module} import {error}

    from {target} import double


    def test_text_is_rejected():
        with pytest.raises({error}):
            double("3")
    """


def assert_every_mutant_survived(report: AuditTestsReport) -> None:
    (function,) = report.mutation.functions
    assert function.tested, function.not_tested_reason
    assert function.evaluated >= 1
    assert (function.killed, function.unknown) == (0, 0), [m.reason for m in function.mutants]
    assert function.survived == function.evaluated


def test_a_mutant_runs_under_beartype_claw(tmp_path: Path) -> None:
    # beartype.claw's path hook adds type checks to every module of the package it is given.
    root = write_project(
        tmp_path,
        {
            "src/shop/__init__.py": "",
            "src/shop/pricing.py": CALC_PROJECT["src/calc.py"],
            "tests/conftest.py": "from beartype.claw import beartype_package\n\n"
            "beartype_package('shop')\n",
            "tests/test_pricing.py": TEXT_IS_REJECTED.format(
                module="beartype.roar",
                error="BeartypeCallHintParamViolation",
                target="shop.pricing",
            ),
        },
    )
    assert_every_mutant_survived(suite_report(root, max_mutants=5))


def test_a_mutant_runs_under_typeguards_import_hook(tmp_path: Path) -> None:
    # typeguard's meta path finder swaps in its own loader, which adds type checks.
    root = write_project(
        tmp_path,
        {
            "src/calc.py": CALC_PROJECT["src/calc.py"],
            "tests/conftest.py": "from typeguard import install_import_hook\n\n"
            "install_import_hook('calc')\n",
            "tests/test_calc.py": TEXT_IS_REJECTED.format(
                module="typeguard", error="TypeCheckError", target="calc"
            ),
        },
    )
    assert_every_mutant_survived(suite_report(root, max_mutants=5))


def test_a_mutant_runs_under_typeguards_typechecked(tmp_path: Path) -> None:
    # @typechecked compiles the function again from the module's source (inspect.getsource):
    # from the file on disk, every mutant would behave as the original and survive.
    root = write_project(
        tmp_path,
        {
            "src/geo.py": """\
                from typeguard import typechecked


                @typechecked
                def area(w: int, h: int) -> int:
                    return w * h + 1
                """,
            "tests/test_geo.py": "from geo import area\n\ndef test_area():\n"
            "    assert area(2, 3) == 7\n    assert area(0, 5) == 1\n",
        },
    )
    report = suite_report(root, max_mutants=6)
    (function,) = report.mutation.functions
    assert function.tested, function.not_tested_reason
    assert function.survived == 0
    assert function.killed >= 1


def test_code_found_through_pythonpath_runs_under_safe_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = write_project(
        tmp_path, {**CALC_PROJECT, "pyproject.toml": "[tool.pytest.ini_options]\n"}
    )
    monkeypatch.setenv("PYTHONSAFEPATH", "1")
    monkeypatch.setenv("PYTHONPATH", str(root / "src"))
    (outcome,) = PytestRunner().run([calc_job(root)])
    assert (outcome.status, outcome.passed) == ("passed", 1), outcome.detail
    assert outcome.imported == [str(root / "src" / "calc.py")]


SLOW_PROJECT = {
    "src/calc.py": CALC_PROJECT["src/calc.py"],
    "tests/test_slow.py": """\
        import os
        import time
        from pathlib import Path

        from calc import double


        def test_slow():
            Path(os.environ["CUSTODES_TEST_PID_FILE"]).write_text(str(os.getpid()))
            time.sleep(60)
            assert double(1) == 2
        """,
}


def _wait_for_file(path: Path, limit_s: float) -> str:
    deadline = time.monotonic() + limit_s
    while time.monotonic() < deadline:
        if path.exists() and path.read_text():
            return path.read_text()
        time.sleep(0.1)
    raise AssertionError(f"{path} was not written within {limit_s} s")


def _wait_until_gone(pid: int, limit_s: float) -> bool:
    deadline = time.monotonic() + limit_s
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.1)
    return False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_sigterm_stops_the_runs_and_removes_their_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    root = write_project(tmp_path / "project", SLOW_PROJECT)
    temporary = tmp_path / "tmp"
    temporary.mkdir()
    pid_file = tmp_path / "pid"
    env = {**os.environ, "TMPDIR": str(temporary), "CUSTODES_TEST_PID_FILE": str(pid_file)}
    command = [
        str(Path(sys.executable).with_name("custodes")),
        "audit-tests",
        str(root / "tests"),
        "--target",
        str(root / "src"),
        "--max-mutants",
        "1",
    ]
    process = subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        test_pid = int(_wait_for_file(pid_file, 60))
        process.send_signal(signal.SIGTERM)
        _, error = process.communicate(timeout=20)
    finally:
        process.kill()
        process.wait()
    assert process.returncode == 128 + signal.SIGTERM, error
    assert _wait_until_gone(test_pid, 10)
    assert list(temporary.iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_the_runs_end_when_custodes_is_killed(tmp_path: Path) -> None:
    import subprocess

    root = write_project(tmp_path / "project", SLOW_PROJECT)
    pid_file = tmp_path / "pid"
    script = (
        "import sys\n"
        "from custodes.runtime.base import SuiteRunJob\n"
        "from custodes.runtime.pytest_runner import PytestRunner\n"
        f"job = SuiteRunJob(test_files=[{str(root / 'tests' / 'test_slow.py')!r}], "
        f"cwd={str(root)!r}, timeout_s=120)\n"
        "PytestRunner().run([job])\n"
    )
    env = {**os.environ, "CUSTODES_TEST_PID_FILE": str(pid_file)}
    process = subprocess.Popen([sys.executable, "-c", script], env=env)
    try:
        test_pid = int(_wait_for_file(pid_file, 60))
        process.send_signal(signal.SIGKILL)
        process.wait(timeout=10)
    finally:
        process.kill()
        process.wait()
    assert _wait_until_gone(test_pid, 10)


# ---------------------------------------------------------------------------
# Regressions found by the second review: mapping
# ---------------------------------------------------------------------------

DISCOUNT = "def discount(price: int) -> int:\n    return price - 1 if price > 1 else price\n"


def test_relative_imports_in_tests_inside_a_package_are_mapped(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            "src/shop/__init__.py": "",
            "src/shop/pricing.py": DISCOUNT,
            "src/shop/tests/__init__.py": "",
            "src/shop/tests/conftest.py": "from .. import pricing\n\nPRICE = pricing.discount\n",
            "src/shop/tests/test_pricing.py": """\
                from ..pricing import discount

                def test_discount():
                    assert discount(5) == 4
                """,
        },
    )
    assert mapped_names(root, tests="src/shop/tests") == (["shop.pricing.discount"], [])


def test_a_conftest_directory_on_sys_path_keeps_its_own_modules(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            "src/shop/__init__.py": "",
            "src/shop/pricing.py": DISCOUNT,
            "src/helpers.py": "def money(x: int) -> int:\n    return x * 100\n",
            "tests/conftest.py": "import pytest\n",
            "tests/helpers.py": "def money(x):\n    return x\n",
            "tests/unit/test_pricing.py": """\
                import helpers
                from shop.pricing import discount

                def test_discount():
                    assert discount(helpers.money(5)) == 4
                """,
        },
    )
    assert mapped_names(root) == (["shop.pricing.discount"], ["src.helpers.money"])


def test_a_namespace_directory_inside_a_package_keeps_the_package_name(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            "src/shop/__init__.py": "",
            "src/shop/pricing.py": DISCOUNT,
            "src/shop/utils/money.py": "from ..pricing import discount\n\n"
            "def cents(x: int) -> int:\n    return x * 100 if x > 0 else 0\n",
            "tests/test_money.py": """\
                from shop.utils.money import cents, discount

                def test_money():
                    assert cents(discount(5)) == 400
                """,
        },
    )
    assert mapped_names(root, target="src/shop/utils") == (["shop.utils.money.cents"], [])
    assert mapped_names(root, target="src/shop") == (
        ["shop.pricing.discount", "shop.utils.money.cents"],
        [],
    )


def test_a_target_inside_a_namespace_package_maps_under_the_full_name(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            "src/acme/shop/__init__.py": "",
            "src/acme/shop/pricing.py": DISCOUNT,
            "tests/test_pricing.py": """\
                from acme.shop.pricing import discount

                def test_discount():
                    assert discount(5) == 4
                """,
        },
    )
    expected = (["acme.shop.pricing.discount"], [])
    assert mapped_names(root, target="src/acme/shop") == expected
    assert mapped_names(root, target="src/acme/shop/pricing.py") == expected


def test_the_project_directorys_own_name_is_no_module_name(tmp_path: Path) -> None:
    root = write_project(
        tmp_path / "shop",
        {
            "shop/__init__.py": "",
            "shop/main.py": "def run(n: int) -> int:\n    return n * 2 if n > 0 else 0\n",
            "main.py": "from shop.main import run\n\ndef cli() -> int:\n    return run(1)\n",
            "tests/test_main.py": """\
                from shop.main import run

                def test_run():
                    assert run(2) == 4
                """,
        },
    )
    assert mapped_names(root, target=".") == (["shop.main.run"], ["main.cli"])


def test_a_single_target_file_named_like_a_test_file_is_read(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            "src/shop/__init__.py": "",
            "src/shop/ab_test.py": "def variant(user: int) -> str:\n"
            "    return 'a' if user % 2 else 'b'\n",
            "tests/test_ab.py": """\
                from shop.ab_test import variant

                def test_variant():
                    assert variant(1) == "a"
                """,
        },
    )
    assert mapped_names(root, target="src/shop/ab_test.py") == (["shop.ab_test.variant"], [])


def test_the_same_file_through_a_symlink_is_no_name_clash(tmp_path: Path) -> None:
    real = write_project(
        tmp_path / "real",
        {
            "pyproject.toml": "[tool.pytest.ini_options]\n",
            "pricing.py": DISCOUNT,
            "test_pricing.py": "from pricing import discount\n\n"
            "def test_discount():\n    assert discount(5) == 4\n",
        },
    )
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    test_file = real / "test_pricing.py"
    tree = ast.parse(test_file.read_text(encoding="utf-8"))
    targets = read_targets(
        link / "pricing.py",
        test_paths=[test_file],
        test_directories=[real],
        project_root=real,
    )
    mapping = map_tests(
        [(test_file, tree, ImportTable.of(tree))],
        targets,
        project_root=real,
        read_conftest=lambda path: None,
    )
    assert [m.function.full_name for m in mapping.mapped] == ["pricing.discount"]
    assert targets.ambiguous == []


def test_every_import_of_a_name_and_every_scope_counts(tmp_path: Path) -> None:
    root = write_project(
        tmp_path,
        {
            "src/shop/__init__.py": "",
            "src/shop/v1.py": "def price(x: int) -> int:\n    return x + 1\n",
            "src/shop/v2.py": "def price(x: int) -> int:\n    return x + 2\n",
            "src/shop/pricing.py": DISCOUNT
            + "\n\ndef final_price(price: int, cut: int) -> int:\n    return price - cut\n",
            "tests/test_compat.py": """\
                def test_v1():
                    from shop.v1 import price
                    assert price(1) == 2

                def test_v2():
                    from shop.v2 import price
                    assert price(1) == 3
                """,
            "tests/test_star.py": """\
                import pytest
                from shop.pricing import *

                def test_discount():
                    assert discount(200) == 199

                @pytest.mark.parametrize(("price", "discount"), [(10, 1)])
                def test_final_price(price, discount):
                    assert final_price(price, discount) == 9
                """,
        },
    )
    assert mapped_names(root) == (
        ["shop.pricing.discount", "shop.pricing.final_price", "shop.v1.price", "shop.v2.price"],
        [],
    )


def test_relative_re_exports_are_followed_and_absolute_imports_stay_absolute(
    tmp_path: Path,
) -> None:
    # `code` is a standard-library name, so `code.shop.pricing` is no name a test can import,
    # but the package's relative re-export still leads to `pricing.discount`.  `report.py`'s
    # absolute `from inspect import getsource` is the standard library's, not `lib/inspect.py`.
    root = write_project(
        tmp_path,
        {
            "code/shop/__init__.py": "from .pricing import discount\n",
            "code/shop/pricing.py": DISCOUNT,
            "code/inspect.py": "def getsource(x: object) -> str:\n    return 'x'\n",
            "code/report.py": "from inspect import getsource\n\n"
            "def title(name: str) -> str:\n    return name.upper() if name else '-'\n",
            "tests/test_shop.py": """\
                from report import getsource, title
                from shop import discount

                def test_all():
                    assert discount(5) == 4
                    assert title("a") == "A"
                    assert getsource(title)
                """,
        },
    )
    assert mapped_names(root, target="code") == (
        ["report.title", "shop.pricing.discount"],
        ["inspect.getsource"],
    )


def test_decorators_and_class_bodies_use_the_enclosing_scope(tmp_path: Path) -> None:
    # A decorator's arguments are evaluated outside the function (its parameter `discount` is
    # not bound there), and a name a class body binds is not visible in its methods.
    root = write_project(
        tmp_path,
        {
            "src/shop/__init__.py": "",
            "src/shop/pricing.py": DISCOUNT
            + "\n\ndef tax(price: int) -> int:\n    return price // 10 if price > 9 else 0\n",
            "tests/test_star.py": """\
                import pytest
                from shop.pricing import *

                @pytest.mark.parametrize("discount", [discount(5)])
                def test_parametrized(discount):
                    assert discount == 4

                class TestTax:
                    tax = 3

                    def test_tax(self):
                        assert tax(100) == 10
                """,
        },
    )
    assert mapped_names(root) == (["shop.pricing.discount", "shop.pricing.tax"], [])
