from custodes import ensures, requires


@requires("price >= 0")
@requires("0 <= percent <= 100")
@ensures("result == price - price * percent // 100")
def apply_discount(price: int, percent: int) -> int:
    """The price in cents after a percentage discount, rounded down to whole cents."""
    return price - price * percent // 100
