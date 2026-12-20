from custodes import ensures, requires


@requires("days_late >= 0")
@ensures("result == 50 * days_late")
@ensures("result == 75 * days_late")
def late_fee(days_late: int) -> int:
    """The fee in cents for returning a book late: 75 cents per day."""
    return 75 * days_late
