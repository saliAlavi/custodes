"""Good tests: `custodes audit-tests` must report nothing in this file."""

import contextlib
import math
import unittest
from unittest import mock

import pytest
from hypothesis import given
from hypothesis import strategies as st

from shop.cart import item_count, total


def test_total_adds_tax():
    assert total([10.0, 20.0], tax_rate=0.1) == pytest.approx(33.0)


def test_total_without_tax():
    assert total([1.5, 2.5]) == 4.0


def test_total_of_nothing_is_zero():
    assert total([], tax_rate=0.5) == 0


def test_item_count():
    assert item_count([1, 2, 3]) == 6


def check_count(quantities, expected):
    assert item_count(quantities) == expected


def test_item_count_through_a_helper():
    check_count([4, 5], 9)


@pytest.mark.parametrize(
    ("prices", "expectation"),
    [([1.0], contextlib.nullcontext()), (None, pytest.raises(TypeError))],
)
def test_total_accepts_only_lists(prices, expectation):
    with expectation:
        total(prices)


def test_total_rejects_text():
    with pytest.raises(TypeError, match="unsupported operand"):
        total(["a"], tax_rate=0.5)


def test_broad_raises_that_inspects_the_error():
    with pytest.raises(Exception) as caught:
        total(None)
    assert caught.type is TypeError


def test_nan_is_not_equal_to_itself():
    value = math.nan
    assert value != value


@given(st.lists(st.floats(min_value=0, max_value=1000), max_size=5))
def test_total_never_raises(prices):
    total(prices)


@given(st.integers(min_value=0, max_value=100))
def test_count_of_one_line(n):
    assert item_count([n]) == n


class TestCart:
    def test_count_of_two_lines(self):
        assert item_count([2, 2]) == 4


class CartTestCase(unittest.TestCase):
    def test_total(self):
        self.assertAlmostEqual(total([1.0, 1.0], tax_rate=0.5), 3.0)

    def test_error_message(self):
        with self.assertRaises(TypeError) as context:
            total(None)
        self.assertIn("NoneType", str(context.exception))


def test_interaction_with_a_mocked_dependency():
    log = mock.Mock()
    result = total([1.0, 2.0])
    log.info(result)
    log.info.assert_called_once_with(3.0)
    assert result == 3.0


@pytest.mark.skip(reason="placeholder for a future feature")
def test_future_feature():
    pass


def test_with_a_nested_checker():
    def check(value):
        assert value == 3

    check(item_count([1, 2]))
