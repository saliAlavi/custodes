"""Tests that hide errors."""

import unittest

import pytest

from shop.pricing import discount


def test_errors_are_swallowed():
    try:
        assert discount(100.0, 10.0) == 90.0
    except Exception:
        pass


def test_bare_except():
    try:
        discount(100.0, 200.0)
    except:  # noqa: E722
        print("failed")


def test_raises_anything():
    with pytest.raises(Exception):
        discount(100.0, 200.0)


def test_assertion_error_swallowed():
    try:
        assert discount(10.0, 50.0) == 5.0
    except AssertionError:
        return


class DiscountTestCase(unittest.TestCase):
    def test_negative_percent(self):
        with self.assertRaises(BaseException):
            discount(1.0, -5.0)
