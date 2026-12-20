from custodes import ensures, requires


@requires("price >= 0")
@requires("0 <= percent <= 100")
@ensures("result == price * (100 - percent) // 100")
def apply_discount(price: int, percent: int) -> int:
    """The price in cents after a percentage discount, rounded down to whole cents."""
    return price * (100 - percent) // 100


@requires("weight_g > 0")
@ensures("result > 0")
def shipping_cost(weight_g: int) -> int:
    """499 cents up to 1 kg, plus 100 cents for each started kilogram above that."""
    if weight_g <= 1000:
        return 499
    return 499 + 100 * ((weight_g - 1) // 1000)
