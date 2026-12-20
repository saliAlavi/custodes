from custodes import ensures, requires


@requires("balance >= 0")
@requires("amount > 0")
@ensures("implies(amount <= balance, result == balance - amount)")
@ensures("implies(amount > balance, result == balance)")
def withdraw(balance: int, amount: int) -> int:
    """Take `amount` out of `balance`, or keep the balance if it does not cover the amount."""
    if amount <= balance:
        return balance - amount
    return balance
