from custodes import ensures, requires


@requires("lo <= hi")
@ensures("lo <= result <= hi")
@ensures("implies(lo <= x <= hi, result == x)")
def clamp(x: int, lo: int, hi: int) -> int:
    """x, moved into the range lo..hi if it is outside."""
    if x < lo:
        return lo
    if x > hi:
        return hi
    return x
