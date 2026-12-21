import pytest

from pricing import apply_discount


@pytest.mark.parametrize(
    ("price", "percent", "expected"),
    [(1000, 10, 900), (999, 10, 899), (1000, 0, 1000), (1000, 100, 0)],
)
def test_the_discounted_price(price, percent, expected):
    assert apply_discount(price, percent) == expected


@pytest.mark.parametrize("percent", [-1, 101])
def test_a_percent_outside_0_to_100_is_refused(percent):
    with pytest.raises(ValueError, match="between 0 and 100"):
        apply_discount(1000, percent)
