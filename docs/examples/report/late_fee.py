from custodes import ensures, requires


@requires("days >= 0")
@ensures("result <= 20")
@ensures("result == min(2 * days, 20)")
def late_fee(days: int) -> int:
    """The late fee in dollars: 2 dollars per day late, at most 20 dollars."""
    if days > 10:
        return 20
    return 2 * days
