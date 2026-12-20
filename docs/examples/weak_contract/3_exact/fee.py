from custodes import ensures, requires


@requires("amount >= 0")
@ensures("implies(premium, result == 0)")
@ensures("implies(not premium and amount < 100, result == 5)")
@ensures("implies(not premium and amount >= 100, result == amount // 20)")
def fee(amount: int, premium: bool) -> int:
    """The fee in cents for a payment of `amount` cents.

    Premium customers pay nothing. Payments under 100 cents pay a flat 5 cents.
    Larger payments pay 5%, rounded down.
    """
    if premium:
        return 0
    if amount < 100:
        return 5
    return amount // 20
