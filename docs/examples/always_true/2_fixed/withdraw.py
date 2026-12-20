from custodes import ensures, requires


@requires("0 <= amount <= balance")
@ensures("result == balance - amount")
def withdraw(balance: int, amount: int) -> int:
    """The balance left after taking out amount."""
    return balance - amount
