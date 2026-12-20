from custodes import ensures, requires


@requires("len(xs) > 0")
@ensures("forall('i', 0, len(xs), result >= xs[i])")
@ensures("exists('i', 0, len(xs), result == xs[i])")
def largest(xs: list[int]) -> int:
    """The largest number in a non-empty list."""
    best = xs[0]
    for x in xs:
        if x > best:
            best = x
    return best
