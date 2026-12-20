from custodes import ensures, requires


@requires("0 <= used <= paid")
@ensures("result == paid - used")
def refund(paid: int, used: int) -> int:
    """The amount to give back, in cents, when a customer used part of what they paid."""
    return paid - used
