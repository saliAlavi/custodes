"""Group five hand-written contracts for one requirement and print the questions (no LLM)."""

from rich.console import Console

from custodes.api import disambiguate
from custodes.llm import GeneratedSpec
from custodes.reporting.terminal import render_disambiguation

REQUIREMENT = "Withdraw amount from balance; refuse (return the balance) when it is not covered."
SIGNATURE = "def withdraw(balance: int, amount: int) -> int"
REQUIRES = ["balance >= 0", "amount > 0"]

# The contracts five readers wrote for the requirement: (requires, ensures).
READINGS = [
    (REQUIRES, ["result == (balance - amount if amount <= balance else balance)"]),
    (REQUIRES, ["result == (balance if amount > balance else balance - amount)"]),
    (REQUIRES, ["result == (balance - amount if amount < balance else balance)"]),
    (
        ["balance >= 0", "amount >= 0"],
        ["result == (balance - amount if amount <= balance else balance)"],
    ),
    (REQUIRES, ["result == balance - amount", "result == balance"]),
]


class HandWritten:
    """Gives the readings above to Custodes in place of an LLM."""

    model = "hand-written"

    def generate(self, requirement: str, signature: str, n: int) -> list[GeneratedSpec]:
        return [GeneratedSpec(requires=r, ensures=e, raw="") for r, e in READINGS[:n]]


report = disambiguate(REQUIREMENT, SIGNATURE, generator=HandWritten(), samples=len(READINGS))
render_disambiguation(report, Console(width=80))
