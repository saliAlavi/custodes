from custodes import ensures, requires


@requires("len(prices) > 0")
@ensures("forall('i', 0, len(prices), result >= prices[i])")
@ensures("exists('i', 0, len(prices), result == prices[i])")
def priciest(prices: list[int]) -> int:
    """The highest price in a non-empty cart."""
    best = prices[0]
    for price in prices:
        if price > best:
            best = price
    return best
