from custodes import ensures, requires


@requires("quantity >= 0")
@requires("unit_price >= 0")
@ensures("result >= 0")
@ensures("result <= quantity * unit_price")
def order_total(quantity: int, unit_price: int) -> int:
    """The order total in cents. Orders of 10 items or more get 10% off, rounded down."""
    total = quantity * unit_price
    if quantity >= 10:
        return total * 90 // 100
    return total
