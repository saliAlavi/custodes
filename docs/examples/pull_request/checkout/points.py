from custodes import ensures, requires


@requires("total >= 0")
@ensures("implies(total > 10000, result == total // 100 * 2)")
@ensures("implies(total <= 10000, result == total // 100)")
def loyalty_points(total: int) -> int:
    """One point per full 1.00 spent. Orders of 100.00 or more earn double points."""
    if total > 10000:
        return total // 100 * 2
    return total // 100
