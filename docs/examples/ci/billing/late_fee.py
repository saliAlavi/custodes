from custodes import ensures, requires


@requires("amount >= 0")
@requires("days_late >= 0")
@ensures("result >= 0")
def late_fee(amount: int, days_late: int) -> int:
    """5 cents per day late, but never more than 10% of the amount (all in cents)."""
    return min(5 * days_late, amount // 10)
