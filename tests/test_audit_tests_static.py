"""The static checks of ``custodes audit-tests`` (ADR 0022 §4).

The fixture project ``tests/fixtures/audit_tests`` has one file per check plus clean files;
each test here compares the complete set of findings of a file with the expected set, so a
false positive fails as surely as a missed finding.  The Z3-backed checks use the real
solver.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from custodes.config import AuditConfig
from custodes.reporting.models import FindingKind, Severity
from custodes.testaudit.checks import FileAudit, audit_test_file

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_TESTS = REPO_ROOT / "tests" / "fixtures" / "audit_tests" / "tests"
CONFIG = AuditConfig()

CRITICAL, HIGH, WARNING = Severity.CRITICAL, Severity.HIGH, Severity.WARNING
NO_ASSERTIONS = FindingKind.NO_ASSERTIONS
TAUTOLOGY = FindingKind.TAUTOLOGICAL_ASSERTION
SWALLOW = FindingKind.BROAD_EXCEPTION_SWALLOW
OVER_MOCKED = FindingKind.OVER_MOCKED_TEST
ASSUME = FindingKind.TRIVIAL_HYPOTHESIS_ASSUME


def audit_fixture(name: str) -> FileAudit:
    path = FIXTURE_TESTS / name
    return audit_test_file(str(path), path.read_text(encoding="utf-8"), CONFIG)


def audit_text(source: str) -> FileAudit:
    return audit_test_file("test_snippet.py", textwrap.dedent(source), CONFIG)


def summary(audit: FileAudit) -> set[tuple[str, FindingKind, Severity]]:
    """``(test name below the file, kind, severity)`` of every finding."""
    return {(f.function.split("::", 1)[1], f.kind, f.severity) for f in audit.findings}


# ---------------------------------------------------------------------------
# The fixture files
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["test_clean.py", "test_weak.py", "inventory/test_stock.py"])
def test_good_tests_have_no_findings(name: str) -> None:
    audit = audit_fixture(name)
    assert audit.tests, "the fixture has tests"
    assert audit.findings == []
    assert audit.suppressed == []


def test_tests_without_a_reachable_assertion_are_critical() -> None:
    audit = audit_fixture("test_no_assertions.py")
    assert summary(audit) == {
        ("test_prints_the_total", NO_ASSERTIONS, CRITICAL),
        ("test_assertion_after_return", NO_ASSERTIONS, CRITICAL),
        ("test_assertion_in_a_dead_branch", NO_ASSERTIONS, CRITICAL),
    }
    unreachable = {f.function.split("::")[1]: f.details for f in audit.findings}
    assert unreachable["test_assertion_after_return"] == {
        "unreachable": "after `return` on line 14"
    }
    # A suppressed smoke test is reported separately, not dropped; a test skipped at run
    # time before its assertion is no finding at all.
    assert [f.function.split("::")[1] for f in audit.suppressed] == ["test_smoke_run"]


def test_assertions_that_cannot_fail_are_tautologies() -> None:
    audit = audit_fixture("test_tautologies.py")
    assert summary(audit) == {
        ("test_constant", TAUTOLOGY, CRITICAL),
        ("test_tuple_with_a_message", TAUTOLOGY, CRITICAL),
        ("test_length_is_never_negative", TAUTOLOGY, CRITICAL),
        ("test_sum_is_stable", TAUTOLOGY, CRITICAL),
        ("test_identity", TAUTOLOGY, CRITICAL),
        ("test_isinstance_of_object", TAUTOLOGY, CRITICAL),
        ("test_excluded_middle", TAUTOLOGY, CRITICAL),
        ("test_mock_typo", TAUTOLOGY, CRITICAL),
        ("test_mock_typo", OVER_MOCKED, HIGH),
        # Tests about NaN or equality: a self-comparison is a warning there.
        ("test_nan_handling", TAUTOLOGY, WARNING),
        ("EqualityTestCase::test_same_value", TAUTOLOGY, WARNING),
    }
    holds_for = {
        f.function.split("::", 1)[1]: f.details.get("holds_for")
        for f in audit.findings
        if f.kind is TAUTOLOGY
    }
    assert holds_for["test_length_is_never_negative"] == "all values"
    assert holds_for["test_identity"] == "all values"
    assert holds_for["test_sum_is_stable"] == "numbers"  # fails for NaN
    assert holds_for["test_excluded_middle"] == "numbers"


def test_swallowed_errors_are_high() -> None:
    audit = audit_fixture("test_swallow.py")
    assert summary(audit) == {
        ("test_errors_are_swallowed", SWALLOW, HIGH),
        ("test_bare_except", SWALLOW, HIGH),
        ("test_bare_except", NO_ASSERTIONS, CRITICAL),
        ("test_raises_anything", SWALLOW, HIGH),
        ("test_assertion_error_swallowed", SWALLOW, HIGH),
        ("DiscountTestCase::test_negative_percent", SWALLOW, HIGH),
    }


def test_over_mocked_tests_say_whether_the_evidence_is_proven_or_heuristic() -> None:
    audit = audit_fixture("test_over_mocked.py")
    assert summary(audit) == {
        ("test_gateway_returns_what_it_was_told", OVER_MOCKED, HIGH),
        ("test_discount", OVER_MOCKED, HIGH),
        ("test_discount_with_rounding", OVER_MOCKED, WARNING),
    }
    evidence = {f.function.split("::")[1]: f.details["evidence"] for f in audit.findings}
    assert evidence == {
        "test_gateway_returns_what_it_was_told": "proven",
        "test_discount": "proven",
        "test_discount_with_rounding": "heuristic",
    }


def test_assumptions_that_reject_every_input_are_high() -> None:
    audit = audit_fixture("test_assume.py")
    assert summary(audit) == {
        ("test_assume_false", ASSUME, HIGH),
        ("test_contradictory_assumptions", ASSUME, HIGH),
        ("test_assumption_outside_the_strategy", ASSUME, HIGH),
    }
    clauses = {f.function.split("::")[1]: f.clause for f in audit.findings}
    assert clauses["test_contradictory_assumptions"] == "assume(x > 10); assume(x < 5)"


def test_custodes_own_test_suite_has_no_unsuppressed_findings() -> None:
    """Zero false positives on a large real suite (1,600+ tests, this repository's own)."""
    findings = []
    tests = 0
    for path in sorted((REPO_ROOT / "tests").glob("test_*.py")):
        audit = audit_test_file(str(path), path.read_text(encoding="utf-8"), CONFIG)
        tests += len(audit.tests)
        findings.extend(audit.findings)
    assert tests > 1000
    assert findings == []


# ---------------------------------------------------------------------------
# Edge cases, one rule at a time
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "assertion",
    [
        "assert result == 7",
        "assert result.total == 7",
        "assert 0.1 + 0.2 == 0.3",  # false in Python: the solver must not call it a tautology
        "assert x + 1 > x",  # false for float('inf'): not proved in either tier
        "assert compute() == compute()",  # two calls may differ
        "assert a < b < a",
        "assert len(items) > 0",
        "assert x > 0",
    ],
)
def test_assertions_that_can_fail_are_not_tautologies(assertion: str) -> None:
    audit = audit_text(
        f"""
        def test_value(result, x, items, a, b, compute):
            {assertion}
        """
    )
    assert audit.findings == []


def test_a_true_or_clause_is_found_inside_a_disjunction() -> None:
    audit = audit_text(
        """
        def test_value(a, b):
            assert a < b < a or True is not False
        """
    )
    assert summary(audit) == {("test_value", TAUTOLOGY, CRITICAL)}


def test_a_shadowed_builtin_is_not_the_builtin() -> None:
    audit = audit_text(
        """
        def len(items):
            return -1

        def test_custom_length(items):
            assert len(items) >= 0
        """
    )
    assert audit.findings == []


def test_hypothesis_bounds_make_comparisons_provable() -> None:
    audit = audit_text(
        """
        from hypothesis import given, strategies as st

        @given(st.integers(min_value=0, max_value=10))
        def test_bounded(n):
            assert n <= 10
        """
    )
    assert summary(audit) == {("test_bounded", TAUTOLOGY, CRITICAL)}


def test_a_reassigned_parameter_loses_its_strategy_bounds() -> None:
    audit = audit_text(
        """
        from hypothesis import given, strategies as st

        @given(st.integers(min_value=0, max_value=10))
        def test_bounded(n):
            n = n * 100
            assert n <= 10
        """
    )
    assert audit.findings == []


def test_hypothesis_tests_without_assert_check_that_nothing_raises() -> None:
    audit = audit_text(
        """
        from hypothesis import given, strategies as st

        @given(st.text())
        def test_parse_never_raises(text):
            parse(text)
        """
    )
    assert audit.findings == []


def test_a_reasonable_assumption_is_not_flagged() -> None:
    audit = audit_text(
        """
        from hypothesis import assume, given, strategies as st

        @given(st.integers(min_value=-5, max_value=5))
        def test_division(x):
            assume(x != 0)
            assert (x * 2) // x == 2
        """
    )
    assert audit.findings == []


def test_unittest_assertion_methods_count_as_assertions() -> None:
    audit = audit_text(
        """
        import unittest

        class PriceTestCase(unittest.TestCase):
            def test_total(self):
                self.assertEqual(total([1]), 1)

            def test_raises(self):
                with self.assertRaises(ValueError):
                    total(None)

            def test_nothing(self):
                total([1])
        """
    )
    assert summary(audit) == {("PriceTestCase::test_nothing", NO_ASSERTIONS, CRITICAL)}


def test_fixtures_helpers_and_disabled_classes_are_not_tests() -> None:
    audit = audit_text(
        """
        import pytest

        @pytest.fixture
        def test_data():
            return [1, 2]

        class TestHelpers:
            __test__ = False

            def test_not_collected(self):
                pass

        def check(value):
            assert value == 3

        def test_uses_a_helper():
            check(1 + 2)
        """
    )
    assert [t.test_id for t in audit.tests] == ["test_snippet.py::test_uses_a_helper"]
    assert audit.findings == []


def test_a_named_specific_exception_is_not_a_swallow() -> None:
    audit = audit_text(
        """
        import pytest

        def test_specific():
            with pytest.raises(ValueError):
                parse("x")

        def test_broad_with_match():
            with pytest.raises(Exception, match="bad input"):
                parse("x")

        def test_handler_that_asserts():
            try:
                parse("x")
            except Exception as error:
                assert "bad" in str(error)
        """
    )
    assert audit.findings == []


def test_a_mock_with_wraps_runs_the_real_code() -> None:
    audit = audit_text(
        """
        from unittest import mock

        from shop import pricing

        def test_spy():
            spy = mock.Mock(wraps=pricing.discount)
            assert spy(100.0, 10.0) == 90.0
        """
    )
    assert audit.findings == []


def test_suppression_comments_name_kinds() -> None:
    audit = audit_text(
        """
        def test_smoke():  # custodes: ignore[TAUTOLOGICAL_ASSERTION]
            run()

        def test_ignored_everything():  # custodes: ignore
            run()

        def test_ignored_by_line():
            assert True  # custodes: ignore[TAUTOLOGICAL_ASSERTION]
        """
    )
    assert summary(audit) == {("test_smoke", NO_ASSERTIONS, CRITICAL)}
    assert {(f.function.split("::")[1], f.kind) for f in audit.suppressed} == {
        ("test_ignored_everything", NO_ASSERTIONS),
        ("test_ignored_by_line", TAUTOLOGY),
    }


def test_findings_point_at_the_assertion() -> None:
    audit = audit_text(
        """
        def test_constant():
            value = 1
            assert True
        """
    )
    (finding,) = audit.findings
    assert finding.location is not None
    assert (finding.location.path, finding.location.line, finding.location.column) == (
        "test_snippet.py",
        4,
        5,
    )
    assert finding.clause == "assert True"
    assert finding.function == "test_snippet.py::test_constant"


def test_a_file_that_does_not_parse_raises_a_syntax_error() -> None:
    with pytest.raises(SyntaxError):
        audit_text("def test_broken(:\n    pass\n")


# ---------------------------------------------------------------------------
# Regressions found by review: each case was a false finding (or a missed exemption)
# ---------------------------------------------------------------------------


def ids(audit: FileAudit) -> list[str]:
    return [t.test_id.split("::", 1)[1] for t in audit.tests]


def test_collection_follows_pytest_for_constructors_bases_and_rebinding() -> None:
    audit = audit_text(
        """
        import dataclasses

        class Base:
            def __init__(self):
                self.ready = True

        class TestInheritsInit(Base):
            def test_a(self):
                pass

        @dataclasses.dataclass
        class TestDataclass:
            def test_b(self):
                pass

        class TestNew:
            def __new__(cls):
                return super().__new__(cls)

            def test_c(self):
                pass

        class Disabled:
            __test__ = False

        class TestStillDisabled(Disabled):
            def test_d(self):
                pass

        class TestAnnotatedOff:
            __test__: bool = False

            def test_e(self):
                pass

        class SharedChecks:
            __test__ = False

            def test_shared(self):
                assert self.value() > 0

        class TestConcrete(SharedChecks):
            __test__ = True

            def value(self):
                return 1

        class Mixin:
            def test_from_mixin(self):
                assert compute() == 2

        class TestWithMixin(Mixin):
            pass

        def test_dup():
            pass

        def test_dup():
            assert len("ab") == 2
        """
    )
    # What `pytest --collect-only` collects for this file.
    assert ids(audit) == [
        "TestConcrete::test_shared",
        "TestWithMixin::test_from_mixin",
        "test_dup",
    ]
    assert audit.findings == []


def test_skips_are_found_through_imports_classes_and_pytestmark() -> None:
    skipped = audit_text(
        """
        import unittest
        import pytest
        import pytest as pt
        from pytest import mark, skip

        def test_imported_skip():
            skip("not yet")
            assert False

        def test_aliased_skip():
            pt.skip("not yet")
            assert False

        def test_skip_exception():
            raise unittest.SkipTest("not yet")

        @mark.skip(reason="wip")
        def test_imported_mark():
            pass

        @pytest.mark.skip(reason="wip")
        class TestSkippedClass:
            def test_a(self):
                pass

        @unittest.skip("wip")
        class SkippedCase(unittest.TestCase):
            def test_b(self):
                pass

        class TestMarkedClass:
            pytestmark = [pytest.mark.slow, pytest.mark.skip(reason="wip")]

            def test_c(self):
                pass
        """
    )
    assert len(skipped.tests) == 7
    assert skipped.findings == []
    module_mark = audit_text(
        """
        import pytest

        pytestmark = pytest.mark.skip(reason="wip")

        def test_c():
            pass
        """
    )
    assert module_mark.findings == []
    # A conditional skip may run the test, so it is no exemption.
    conditional = audit_text(
        """
        import sys
        import pytest

        @pytest.mark.skipif(sys.platform == "win32", reason="posix only")
        def test_runs_elsewhere():
            pass
        """
    )
    assert summary(conditional) == {("test_runs_elsewhere", NO_ASSERTIONS, CRITICAL)}


def test_identity_of_repeated_attribute_or_item_reads_is_not_a_tautology() -> None:
    audit = audit_text(
        """
        def test_cached_property(box):
            assert box.prop is box.prop

        def test_cached_item(cache):
            assert cache["k"] is cache["k"]

        def test_same_name():
            value = object()
            assert value is value
        """
    )
    assert summary(audit) == {("test_same_name", TAUTOLOGY, CRITICAL)}


def test_a_proof_that_needs_two_reads_to_agree_is_a_warning() -> None:
    audit = audit_text(
        """
        def test_status_code(response):
            assert response.status_code == response.status_code

        def test_order(r):
            assert r.a <= 5 or r.a > 5

        def test_length(r):
            assert len(r.items) >= 0
        """
    )
    assert summary(audit) == {
        ("test_status_code", TAUTOLOGY, WARNING),
        ("test_order", TAUTOLOGY, WARNING),
        ("test_length", TAUTOLOGY, CRITICAL),
    }
    details = {f.function.split("::")[1]: f.details for f in audit.findings}
    assert details["test_status_code"] == {"holds_for": "numbers", "assumes": "stable reads"}
    assert details["test_length"] == {"holds_for": "all values"}
    by_test = {f.function.split("::")[1]: f.message for f in audit.findings}
    assert "reading the same attribute or item twice" in by_test["test_order"]


def test_unpacked_literal_containers_may_be_empty() -> None:
    audit = audit_text(
        """
        def test_tuple(xs):
            assert (*xs,)

        def test_list(xs):
            assert [*xs]

        def test_dict(config):
            assert {**config}

        def test_tuple_with_an_element(xs):
            assert (*xs, 1)

        def test_dict_with_a_key(config):
            assert {**config, "k": 1}
        """
    )
    assert summary(audit) == {
        ("test_tuple_with_an_element", TAUTOLOGY, CRITICAL),
        ("test_dict_with_a_key", TAUTOLOGY, CRITICAL),
    }


def test_callbacks_checkers_and_raises_count_as_assertions() -> None:
    audit = audit_text(
        """
        import unittest

        def check_positive(value):
            assert value > 0

        def apply_all(items, checker):
            for item in items:
                checker(item)

        def test_module_helper_as_callback():
            apply_all([compute()], check_positive)

        def test_helpers_in_a_loop():
            for check in (check_positive,):
                check(compute())

        def test_helper_mapped():
            list(map(check_positive, [compute()]))

        def test_fixture_checker(data_regression):
            data_regression.check({"total": compute()})

        def test_conditional_raise():
            result = compute()
            if result != 4:
                raise ValueError(f"bad result {result}")

        class TestCallbacks(unittest.TestCase):
            def _check(self, value):
                self.assertGreater(value, 0)

            def test_method_as_callback(self):
                list(map(self._check, [compute()]))

        def test_checkout_is_no_checker(cart):
            cart.checkout()

        def test_reraise_is_no_assertion():
            try:
                compute()
            except KeyError:
                raise
        """
    )
    assert summary(audit) == {
        ("test_checkout_is_no_checker", NO_ASSERTIONS, CRITICAL),
        ("test_reraise_is_no_assertion", NO_ASSERTIONS, CRITICAL),
    }


def test_code_under_test_that_raises_is_no_assertion_helper(tmp_path: Path) -> None:
    """A test that only calls the code under test checks nothing, even when that code raises
    an error for bad input (the manual's `test_discount_runs`)."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    (tmp_path / "pricing.py").write_text(
        "def apply_discount(price, percent):\n"
        "    if not 0 <= percent <= 100:\n"
        "        raise ValueError('percent must be between 0 and 100')\n"
        "    return price - price * percent // 100\n",
        encoding="utf-8",
    )
    test_file = tmp_path / "test_pricing.py"
    test_file.write_text(
        textwrap.dedent(
            """
            from pricing import apply_discount

            def test_discount_runs():
                apply_discount(1000, 10)
            """
        ),
        encoding="utf-8",
    )
    audit = audit_test_file(str(test_file), test_file.read_text(encoding="utf-8"), CONFIG)
    assert summary(audit) == {("test_discount_runs", NO_ASSERTIONS, CRITICAL)}


def test_helpers_imported_from_local_files_are_read(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    support = tmp_path / "support"
    support.mkdir()
    (support / "__init__.py").write_text("", encoding="utf-8")
    (support / "totals.py").write_text(
        "def same_total(value):\n"
        "    if value != 10:\n"
        "        raise AssertionError(value)\n"
        "\n"
        "def build_cart():\n"
        "    return []\n",
        encoding="utf-8",
    )
    tests = tmp_path / "tests"
    tests.mkdir()
    test_file = tests / "test_totals.py"
    test_file.write_text(
        textwrap.dedent(
            """
            from support import totals
            from support.totals import build_cart, same_total

            def test_imported_helper():
                same_total(sum([3, 7]))

            def test_helper_through_the_module():
                totals.same_total(sum([3, 7]))

            def test_imported_function_without_an_assertion():
                build_cart()
            """
        ),
        encoding="utf-8",
    )
    audit = audit_test_file(str(test_file), test_file.read_text(encoding="utf-8"), CONFIG)
    assert summary(audit) == {
        ("test_imported_function_without_an_assertion", NO_ASSERTIONS, CRITICAL)
    }


def test_a_swallow_that_a_later_assertion_or_retry_loop_catches_is_no_finding() -> None:
    audit = audit_text(
        """
        import pytest

        def test_retry_until_ready():
            for attempt in range(3):
                try:
                    assert ready()
                    break
                except Exception:
                    continue
            else:
                pytest.fail("never became ready")

        def test_result_checked_after():
            result = None
            try:
                result = parse("3")
            except Exception:
                pass
            assert result == 3

        def test_checked_in_finally():
            result = None
            try:
                result = parse("3")
            except Exception:
                pass
            finally:
                assert result == 3

        def test_unrelated_assertion_after():
            try:
                parse("3")
            except Exception:
                pass
            assert ready()
        """
    )
    assert summary(audit) == {("test_unrelated_assertion_after", SWALLOW, HIGH)}


def test_production_reads_and_callbacks_are_not_proven_over_mocked() -> None:
    audit = audit_text(
        """
        import unittest
        from unittest import mock

        import pytest

        import shop

        class TestShop(unittest.TestCase):
            def test_process_rejects_negative(self):
                order = mock.Mock()
                order.amount = -1
                self.assertRaises(ValueError, shop.process, order)

        def test_process_rejects_negative_pytest():
            order = mock.Mock()
            order.amount = -1
            pytest.raises(ValueError, shop.process, order)

        def test_rank_orders_by_score():
            a = mock.Mock(score=1)
            b = mock.Mock(score=2)
            assert sorted([b, a], key=shop.rank) == [a, b]

        def test_rate():
            m = mock.Mock()
            assert shop.RATE == 0.3

        @mock.patch.dict("os.environ", {"MODE": "prod"})
        def test_settings_mode():
            import settings
            assert settings.MODE == "prod"

        def test_gateway_returns_what_it_was_told():
            gateway = mock.Mock()
            gateway.charge.return_value = {"status": "ok"}
            assert gateway.charge(10) == {"status": "ok"}
        """
    )
    assert summary(audit) == {("test_gateway_returns_what_it_was_told", OVER_MOCKED, HIGH)}


def test_explicit_examples_widen_the_strategy_bounds() -> None:
    audit = audit_text(
        """
        from hypothesis import example, given, strategies as st

        @given(x=st.integers(min_value=0))
        @example(x=-1)
        def test_keyword_example(x):
            assert x >= 0

        @given(st.integers(min_value=0, max_value=10))
        @example(20)
        def test_positional_example(n):
            assert n <= 10

        @given(st.integers(min_value=0, max_value=10))
        @example(5)
        def test_example_inside_the_bounds(n):
            assert n <= 10
        """
    )
    assert summary(audit) == {("test_example_inside_the_bounds", TAUTOLOGY, CRITICAL)}


def test_an_assume_after_an_early_return_is_not_unconditional() -> None:
    audit = audit_text(
        """
        from hypothesis import assume, given, strategies as st

        @given(st.integers(min_value=0, max_value=10))
        def test_early_return(n):
            if n < 5:
                assert n * 2 < 10
                return
            assume(n > 10)
            assert n > 10
        """
    )
    assert audit.findings == []


def test_the_mock_typo_message_describes_both_python_behaviours() -> None:
    audit = audit_text(
        """
        from unittest import mock

        def test_notify(notifier):
            m = mock.Mock()
            notifier.send(m)
            assert m.called_once_with(2)
        """
    )
    (finding,) = audit.findings
    assert (finding.kind, finding.severity) == (TAUTOLOGY, CRITICAL)
    assert "Python 3.11" in finding.message
    assert "3.12 and later raise `AttributeError`" in finding.message


def test_a_malformed_suppression_suppresses_nothing() -> None:
    audit = audit_text(
        """
        def test_hyphen():
            assert True  # custodes: ignore[TAUTOLOGICAL-ASSERTION]

        def test_unclosed():
            assert True  # custodes: ignore[TAUTOLOGICAL_ASSERTION

        def test_other_word():
            assert True  # custodes: ignored for now

        def test_multiline():
            assert (
                True
            )  # custodes: ignore[TAUTOLOGICAL_ASSERTION]
        """
    )
    assert summary(audit) == {
        ("test_hyphen", TAUTOLOGY, CRITICAL),
        ("test_unclosed", TAUTOLOGY, CRITICAL),
        ("test_other_word", TAUTOLOGY, CRITICAL),
    }
    assert [f.function.split("::")[1] for f in audit.suppressed] == ["test_multiline"]


# ---------------------------------------------------------------------------
# Regressions found by the second review
# ---------------------------------------------------------------------------


def write_files(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8")


def audit_file(path: Path) -> FileAudit:
    return audit_test_file(str(path), path.read_text(encoding="utf-8"), CONFIG)


def test_a_checker_named_function_in_the_code_under_test_is_no_assertion(
    tmp_path: Path,
) -> None:
    write_files(
        tmp_path,
        {
            "pyproject.toml": "[project]\nname = 'x'\n",
            "pricing.py": """\
                def check_percent(percent):
                    if percent < 0 or percent > 100:
                        raise ValueError("percent must be between 0 and 100")


                def apply_discount(price, percent):
                    check_percent(percent)
                    return price - price * percent // 100
                """,
            "test_pricing.py": """\
                from pricing import apply_discount

                def test_discount_runs():
                    apply_discount(1000, 10)
                """,
        },
    )
    audit = audit_file(tmp_path / "test_pricing.py")
    assert summary(audit) == {("test_discount_runs", NO_ASSERTIONS, CRITICAL)}


def test_a_spy_or_a_name_bound_before_the_patch_runs_production_code(tmp_path: Path) -> None:
    write_files(
        tmp_path,
        {
            "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['src']\n",
            "src/shop/__init__.py": "",
            "src/shop/pricing.py": "def compute(x):\n    return x * 2\n",
            "tests/test_spy.py": """\
                from unittest.mock import patch

                from shop import pricing
                from shop.pricing import compute


                def test_compute_is_called_with_wraps():
                    with patch.object(pricing, "compute", wraps=pricing.compute) as spy:
                        assert pricing.compute(2) == 4
                    spy.assert_called_once_with(2)


                def test_patch_string_wraps():
                    with patch("shop.pricing.compute", wraps=pricing.compute):
                        assert pricing.compute(2) == 4


                def test_patch_side_effect_runs_the_real_function():
                    with patch("shop.pricing.compute", side_effect=pricing.compute):
                        assert pricing.compute(2) == 4


                def test_doubling():
                    with patch("shop.pricing.compute", return_value=99):
                        assert compute(2) == 4
                """,
        },
    )
    audit = audit_file(tmp_path / "tests" / "test_spy.py")
    assert summary(audit) == set()


def test_assertions_reached_through_super_or_a_base_class_count(tmp_path: Path) -> None:
    write_files(
        tmp_path,
        {
            "pyproject.toml": "[project]\nname = 'x'\n",
            "pricing.py": "def apply_discount(price, percent):\n"
            "    return price - price * percent // 100\n",
            "test_super.py": """\
                import unittest

                from hypothesis import strategies as st
                from hypothesis.stateful import (
                    RuleBasedStateMachine,
                    invariant,
                    rule,
                    run_state_machine_as_test,
                )

                from pricing import apply_discount


                class TestDiscount(unittest.TestCase):
                    percent = 10

                    def test_discount(self):
                        self.assertEqual(
                            apply_discount(1000, self.percent), 1000 - 10 * self.percent
                        )


                class TestBigDiscount(TestDiscount):
                    percent = 50

                    def test_discount(self):
                        self.addCleanup(print, "done")
                        super().test_discount()


                class TestNamedBase(TestDiscount):
                    def test_discount(self):
                        TestDiscount.test_discount(self)


                class TestPlainBase:
                    def _run(self):
                        assert apply_discount(1000, 0) == 1000


                class TestPlainChild(TestPlainBase):
                    def test_zero(self):
                        super()._run()


                class DiscountMachine(RuleBasedStateMachine):
                    def __init__(self):
                        super().__init__()
                        self.price = 1000

                    @rule(percent=st.integers(min_value=0, max_value=100))
                    def discount(self, percent):
                        self.price = apply_discount(self.price, percent)

                    @invariant()
                    def never_negative(self):
                        assert self.price >= 0


                def test_discount_machine():
                    run_state_machine_as_test(DiscountMachine)


                class QuietMachine(RuleBasedStateMachine):
                    @rule()
                    def step(self):
                        apply_discount(1000, 10)


                def test_quiet_machine():
                    run_state_machine_as_test(QuietMachine)
                """,
        },
    )
    audit = audit_file(tmp_path / "test_super.py")
    assert summary(audit) == {("test_quiet_machine", NO_ASSERTIONS, CRITICAL)}


def test_tests_that_skip_themselves_are_no_finding_and_a_skip_is_no_assertion() -> None:
    audit = audit_text(
        """
        import sys
        import unittest

        import pytest

        from pricing import apply_discount


        def test_skip_call_placeholder():
            pytest.skip("not written yet")


        def test_skip_then_call():
            pytest.skip("flaky on CI")
            apply_discount(1000, 10)


        class TestDiscount(unittest.TestCase):
            def test_skiptest_placeholder(self):
                self.skipTest("not written yet")

            def test_raise_skiptest(self):
                raise unittest.SkipTest("todo")

            def test_runs(self):
                if not hasattr(sys, "getrefcount"):
                    raise unittest.SkipTest("needs refcounts")
                apply_discount(1000, 10)


        def test_discount_on_posix():
            if sys.platform == "win32":
                raise unittest.SkipTest("posix only")
            apply_discount(1000, 10)


        def test_discount_pytest_skip_exception():
            if sys.platform == "win32":
                raise pytest.skip.Exception("posix only")
            apply_discount(1000, 10)
        """
    )
    assert summary(audit) == {
        ("TestDiscount::test_runs", NO_ASSERTIONS, CRITICAL),
        ("test_discount_on_posix", NO_ASSERTIONS, CRITICAL),
        ("test_discount_pytest_skip_exception", NO_ASSERTIONS, CRITICAL),
    }


def test_a_swallow_checked_by_the_try_else_or_cleanup_in_finally_is_no_finding(
    tmp_path: Path,
) -> None:
    write_files(
        tmp_path,
        {
            "pyproject.toml": "[project]\nname = 'x'\n",
            "helpers.py": "def assert_valid_percent(p):\n    assert 0 <= p <= 100\n",
            "pricing.py": "def apply_discount(price, percent):\n"
            "    if not 0 <= percent <= 100:\n        raise ValueError(percent)\n"
            "    return price - price * percent // 100\n",
            "test_swallow.py": """\
                import os

                import pytest

                from helpers import assert_valid_percent
                from pricing import apply_discount


                def test_helper_rejects_150():
                    try:
                        assert_valid_percent(150)
                    except AssertionError:
                        pass
                    else:
                        raise AssertionError("assert_valid_percent accepted 150")


                def test_bad_percent_raises():
                    try:
                        apply_discount(1000, 150)
                    except Exception:
                        pass
                    else:
                        pytest.fail("no error for 150")


                def test_discount_written_and_cleaned_up(tmp_path):
                    path = tmp_path / "out.txt"
                    path.write_text(str(apply_discount(1000, 10)))
                    try:
                        assert path.read_text() == "900"
                    finally:
                        try:
                            os.remove(path)
                        except Exception:
                            pass


                def test_cleanup_before_the_check_still_swallows(tmp_path):
                    try:
                        assert apply_discount(1000, 10) == 900
                    except Exception:
                        pass
                """,
        },
    )
    audit = audit_file(tmp_path / "test_swallow.py")
    # `except Exception` with an `else` that fails is `pytest.raises(Exception)` written out:
    # it passes for any error, a TypeError from a typo too (the same HIGH finding).
    assert summary(audit) == {
        ("test_bad_percent_raises", SWALLOW, HIGH),
        ("test_cleanup_before_the_check_still_swallows", SWALLOW, HIGH),
    }
    messages = {f.function.split("::")[1]: f.message for f in audit.findings}
    assert "passes for any error" in messages["test_bad_percent_raises"]
    assert "whatever happens" not in messages["test_bad_percent_raises"]


def test_tests_are_collected_as_pytest_collects_them() -> None:
    audit = audit_text(
        """
        import sys

        from pricing import apply_discount


        def test_data(price=1000):
            return {"price": price, "percent": 10}


        test_data.__test__ = False


        def test_discount_from_data():
            data = test_data()
            assert apply_discount(data["price"], data["percent"]) == 900


        class TestDiscount:
            def test_rounding(self):
                apply_discount(999, 10)


        class TestDiscountNoRounding(TestDiscount):
            test_rounding = None

            def test_zero(self):
                assert apply_discount(1000, 0) == 1000


        def test_replaced():
            apply_discount(1, 1)


        test_replaced = None


        if sys.platform != "win32":
            def test_posix_only():
                apply_discount(1000, 10)
        else:
            def test_windows_only():
                assert apply_discount(1000, 10) == 900

        try:
            import numpy  # noqa: F401
        except ImportError:
            pass
        else:
            def test_with_numpy():
                apply_discount(1000, 10)
        """
    )
    assert summary(audit) == {
        ("TestDiscount::test_rounding", NO_ASSERTIONS, CRITICAL),
        ("test_posix_only", NO_ASSERTIONS, CRITICAL),
        ("test_with_numpy", NO_ASSERTIONS, CRITICAL),
    }
    names = {t.test_id.split("::", 1)[1] for t in audit.tests}
    assert "test_data" not in names
    assert "TestDiscountNoRounding::test_rounding" not in names
    assert "test_replaced" not in names
    assert {"test_windows_only", "test_discount_from_data"} <= names


def test_an_assertion_on_a_mock_attribute_typo_is_a_tautology() -> None:
    audit = audit_text(
        """
        from unittest.mock import patch

        from shop import pricing


        def test_typo_attribute():
            with patch("shop.pricing.compute", return_value=1) as compute:
                pricing.total([1, 2])
            assert compute.called_once


        def test_real_attribute():
            with patch("shop.pricing.compute", return_value=1) as compute:
                pricing.total([1, 2])
            assert compute.called
        """
    )
    assert summary(audit) == {("test_typo_attribute", TAUTOLOGY, CRITICAL)}
    (finding,) = audit.findings
    assert "assert_called_once()" in finding.message


def test_a_space_before_the_kind_list_suppresses_nothing() -> None:
    audit = audit_text(
        """
        from pricing import apply_discount

        def test_discount_runs():  # custodes: ignore [TAUTOLOGICAL_ASSERTION]
            apply_discount(1000, 10)
        """
    )
    assert summary(audit) == {("test_discount_runs", NO_ASSERTIONS, CRITICAL)}
    assert audit.suppressed == []
