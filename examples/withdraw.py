"""The SPECS.md section 4 example: a withdrawal with a complete contract.

``custodes audit examples/withdraw.py`` passes: Engine 1 finds the contract
satisfiable and non-trivial, Engine 4 proves the implementation correct for all
inputs, and every behaviourally distinct mutant of the body is killed (MKS 1.0).
The one finding is a warning: ``result >= 0`` is redundant, because the other two
postconditions already imply it.
"""

from custodes import ensures, requires


@requires("balance >= 0")
@requires("amount > 0")
@ensures("result >= 0")
@ensures("implies(amount <= balance, result == balance - amount)")
@ensures("implies(amount > balance, result == balance)")
def withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance
