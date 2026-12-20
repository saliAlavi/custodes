"""Five specs a model might write for `withdraw`, scored by a naive reward and by Custodes."""

from custodes.api import score_sources, verify_source

CODE = """
def withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance
"""

# The gold spec, written and checked by a person: (preconditions, postconditions).
GOLD = (
    ["balance >= 0", "amount > 0"],
    [
        "implies(amount <= balance, result == balance - amount)",
        "implies(amount > balance, result == balance)",
    ],
)
# Specs a model might write for the same function.
CANDIDATES = {
    "correct, reworded": (
        ["balance >= 0 and amount > 0"],
        ["result == (balance - amount if amount <= balance else balance)"],
    ),
    "too weak": (["balance >= 0", "amount > 0"], ["result >= 0"]),
    "one input only": (["balance == 0", "amount == 1"], ["result == 0"]),
    "always true": (["balance >= 0", "amount > 0"], ["result == result"]),
    "no valid input": (["amount > 0", "amount < 0"], ["result == 0"]),
}


def module(spec: tuple[list[str], list[str]]) -> str:
    """The source of `withdraw` with this contract on it."""
    requires, ensures = spec
    lines = ["from custodes import ensures, requires"]
    lines += [f"@requires({clause!r})" for clause in requires]
    lines += [f"@ensures({clause!r})" for clause in ensures]
    return "\n".join(lines) + CODE


print(f"{'candidate':18} {'code verifies':13} {'reward':6}  gate")
for label, spec in CANDIDATES.items():
    [check] = verify_source(module(spec))
    verifies = check.status.value.startswith("verified")
    reward = score_sources(module(spec), module(GOLD), "withdraw")
    print(f"{label:18} {verifies!s:13} {reward.total_reward:6.2f}  {reward.gate_failure or '-'}")
