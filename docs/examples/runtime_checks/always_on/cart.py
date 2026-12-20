from discount import apply_discount


def cart_total(prices: list[int], coupons: list[int]) -> int:
    """The total in cents after every coupon (each a percentage) is applied."""
    percent = sum(coupons)
    return sum(apply_discount(price, percent) for price in prices)
