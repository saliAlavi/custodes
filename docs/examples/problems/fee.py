from custodes import ensures, requires


@requires("amount >= 0")
@ensures("result == amount // 20")
def fee(amount: int) -> int:
    """A 5% fee in cents, rounded down."""
    return amount // 20
