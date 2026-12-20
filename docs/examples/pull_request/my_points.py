from custodes import ensures, requires


@requires("total >= 0")
@ensures("implies(total >= 10000, result == total // 100 * 2)")
@ensures("implies(total < 10000, result == total // 100)")
def loyalty_points(total: int) -> int:
    """The contract I wrote from the requirement, before reading the agent's code."""
    return total // 100 * 2 if total >= 10000 else total // 100
