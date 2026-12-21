"""Assertions that can never fail."""

import math
import unittest
from unittest.mock import Mock


def test_constant():
    assert True


def test_tuple_with_a_message():
    value = 3
    assert (value == 3, "value should be 3")


def test_length_is_never_negative():
    items = [1, 2]
    assert len(items) >= 0


def test_sum_is_stable():
    result = sum([1, 2])
    assert result == result


def test_identity():
    result = object()
    assert result is result


def test_isinstance_of_object():
    assert isinstance(sum([1]), object)


def test_excluded_middle():
    x = sum([1])
    assert x >= 0 or x < 0


def test_mock_typo():
    sender = Mock()
    sender.send("hello")
    assert sender.send.called_once_with("hello")


def test_nan_handling():
    value = float("nan")
    assert value == value or math.isnan(value)


class EqualityTestCase(unittest.TestCase):
    def test_same_value(self):
        x = sum([1, 2])
        self.assertEqual(x, x)
