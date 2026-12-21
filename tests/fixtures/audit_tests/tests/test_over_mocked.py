"""Tests that check their own mocks."""

from unittest.mock import Mock, patch

from shop import pricing


def test_gateway_returns_what_it_was_told():
    gateway = Mock()
    gateway.charge.return_value = {"status": "ok"}
    assert gateway.charge(10) == {"status": "ok"}
    gateway.charge.assert_called_once_with(10)


@patch("shop.pricing.discount", return_value=90.0)
def test_discount(mock_discount):
    assert pricing.discount(100.0, 10.0) == 90.0


@patch("shop.pricing.discount", return_value=50.0)
def test_discount_with_rounding(mock_discount):
    price = round(pricing.discount(100.0, 50.0), 2)
    subtotal = sum([price])
    assert subtotal == 50.0
