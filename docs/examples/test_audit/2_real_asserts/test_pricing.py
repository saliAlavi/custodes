import pytest

from pricing import apply_discount


def test_ten_percent_off():
    assert apply_discount(1000, 10) == 900


def test_a_percent_over_100_is_refused():
    with pytest.raises(ValueError, match="between 0 and 100"):
        apply_discount(1000, 150)


def test_the_discount_lowers_the_price():
    assert apply_discount(1000, 10) <= 1000
