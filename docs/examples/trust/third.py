from custodes import ensures, requires


@requires("amount >= 0.0")
@ensures("result * 3 == amount")
def third(amount: float) -> float:
    return amount / 3
