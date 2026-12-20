from cart import cart_total


def test_one_coupon() -> None:
    assert cart_total([1000, 500], [10]) == 1350


def test_two_coupons_never_cost_more() -> None:
    assert cart_total([1000], [60, 50]) <= 1000
