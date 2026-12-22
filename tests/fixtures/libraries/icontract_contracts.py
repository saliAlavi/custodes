"""Contracts written with icontract, for the tests of ADR 0026 (Custodes reads them)."""

import icontract


@icontract.require(lambda balance, amount: 0 < amount <= balance, "enough money")
@icontract.ensure(lambda result, balance, amount: result == balance - amount)
def withdraw(balance: int, amount: int) -> int:
    """An exact contract: every wrong body breaks it."""
    return balance - amount


@icontract.require(lambda x: x > 10)
@icontract.require(lambda x: x < 5)
@icontract.ensure(lambda result, x: result == x)
def vacuous(x: int) -> int:
    """No input meets both preconditions: the contract checks nothing."""
    return x


@icontract.ensure(lambda result: result == result)
def tautological(x: int) -> int:
    """A postcondition that every return value meets."""
    return x + 1


@icontract.require(lambda x: x >= 0)
@icontract.ensure(lambda result: result >= 0)
def weak(x: int) -> int:
    """Doubles and adds one, but the contract only says the result is not negative."""
    return 2 * x + 1
