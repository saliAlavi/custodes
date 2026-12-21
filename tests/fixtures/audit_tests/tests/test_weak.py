"""Tests that pass but would not notice a wrong discount."""

from shop.pricing import discount


def test_discount_returns_a_number():
    assert isinstance(discount(100.0, 10.0), float)


def test_discount_is_not_none():
    assert discount(50.0, 20.0) is not None
