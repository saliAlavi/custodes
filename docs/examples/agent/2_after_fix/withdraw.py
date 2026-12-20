from custodes import ensures, requires


@requires("balance >= 0")
@requires("amount > 0")
@ensures("implies(amount <= balance, result == balance - amount)")
@ensures("implies(amount > balance, result == balance)")
def withdraw(balance: int, amount: int) -> int:
    """Take amount out of the account; refuse (keep the balance) if it is too much."""
    if amount <= balance:
        return balance - amount
    return balance
