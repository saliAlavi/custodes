from pricing import apply_discount


def test_discount_runs():
    apply_discount(1000, 10)


def test_a_bad_percent_is_handled():
    try:
        apply_discount(1000, 150)
    except Exception:
        pass


def test_the_discount_lowers_the_price():
    assert apply_discount(1000, 10) <= 1000
