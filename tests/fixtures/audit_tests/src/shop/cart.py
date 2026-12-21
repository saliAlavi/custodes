"""Cart arithmetic."""


def total(prices: list[float], tax_rate: float = 0.0) -> float:
    """The sum of the prices plus tax."""
    subtotal = sum(prices)
    return subtotal + subtotal * tax_rate


def item_count(quantities: list[int]) -> int:
    """How many items the cart holds."""
    return sum(quantities)
