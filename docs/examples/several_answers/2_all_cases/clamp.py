from custodes import ensures, requires


@requires("lo <= hi")
@ensures("implies(x < lo, result == lo)")
@ensures("implies(lo <= x <= hi, result == x)")
@ensures("implies(x > hi, result == hi)")
def clamp(x: int, lo: int, hi: int) -> int:
    """x, moved into the range lo..hi if it is outside."""
    if x < lo:
        return lo
    if x > hi:
        return hi
    return x
