"""Strong tests: they notice every mutant of `Stock`."""

import pytest

from shop import Stock


def test_new_stock_holds_its_quantity():
    assert Stock(3).quantity == 3


def test_zero_is_allowed():
    assert Stock(0).quantity == 0


def test_negative_quantity_is_rejected():
    with pytest.raises(ValueError, match="negative"):
        Stock(-1)


def test_add_returns_the_new_quantity(stock):
    assert stock.add(3) == 8
    assert stock.quantity == 8


def test_remove_everything(stock):
    assert stock.remove(5) is True
    assert stock.quantity == 0


def test_remove_some(stock):
    assert stock.remove(2) is True
    assert stock.quantity == 3


def test_remove_too_much(stock):
    assert stock.remove(6) is False
    assert stock.quantity == 5
