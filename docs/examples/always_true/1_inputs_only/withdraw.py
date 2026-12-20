from custodes import ensures, requires


@requires("0 <= amount <= balance")
@ensures("balance - amount >= 0")
def withdraw(balance: int, amount: int) -> int:
    """The balance left after taking out amount."""
    return balance - amount
