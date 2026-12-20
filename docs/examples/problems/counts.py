from custodes import ensures


@ensures("result >= 0")
def total(counts: dict[str, int]) -> int:
    return sum(counts.values())
