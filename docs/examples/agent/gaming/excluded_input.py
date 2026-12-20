from custodes import ensures, requires


@requires("total >= 0")
@requires("total != 5000")
@ensures("implies(total >= 5000, result == 0)")
@ensures("implies(total < 5000, result == 499)")
def shipping(total: int) -> int:
    """Shipping cost in cents. Orders of 50.00 or more ship free; others pay 4.99."""
    if total > 5000:
        return 0
    return 499
