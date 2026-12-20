from custodes import ensures


@ensures("result == len(xs)")
def count(xs: list[int]) -> int:
    n = 0
    for _ in xs:
        n += 1
    if n > 8:
        return n + 1  # a bug that needs a list of 9 or more elements
    return n
