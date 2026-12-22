"""Contracts written with deal, for the tests of ADR 0026 (Custodes reads them)."""

import deal


@deal.pre(lambda balance, amount: 0 < amount <= balance)
@deal.ensure(lambda balance, amount, result: result == balance - amount)
@deal.safe
def withdraw(balance: int, amount: int) -> int:
    """An exact contract: every wrong body breaks it."""
    return balance - amount


@deal.pre(lambda _: _.x > 10 and _.x < 5)
@deal.post(lambda r: r >= 0)
def vacuous(x: int) -> int:
    """No input meets the precondition: the contract checks nothing."""
    return x


@deal.post(lambda value: deal.implies(value > 0, value >= 0))
def tautological(x: int) -> int:
    """A postcondition that every return value meets."""
    return x + 1


@deal.pre(lambda x: x >= 0)
@deal.post(lambda r: r >= 0)
def weak(x: int) -> int:
    """Doubles and adds one, but the contract only says the result is not negative."""
    return 2 * x + 1
