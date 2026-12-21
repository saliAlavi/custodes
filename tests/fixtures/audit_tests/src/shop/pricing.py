"""Prices and coupons."""


def discount(price: float, percent: float) -> float:
    """``price`` reduced by ``percent`` per cent."""
    if percent < 0 or percent > 100:
        raise ValueError("percent must be between 0 and 100")
    return price - price * percent / 100


def apply_coupon(price: float, code: str) -> float:
    """``price`` after the coupon ``code`` (no test imports this function)."""
    if code == "HALF":
        return price / 2
    return price
