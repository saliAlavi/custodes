"""A weak contract: ``result >= 0`` alone does not pin down what withdraw returns.

``custodes audit examples/weak_withdraw.py`` fails (exit code 1): the
implementation satisfies the contract, but mutants such as ``return 0`` satisfy
it too, so the mutation kill score is far below the 0.85 minimum and the report
shows a ``WEAK_SPEC`` finding with a concrete witness input.
"""

from custodes import ensures, requires


@requires("balance >= 0")
@requires("amount > 0")
@ensures("result >= 0")
def withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance
