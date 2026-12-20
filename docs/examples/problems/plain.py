def fee(amount: int) -> int:
    """A 5% fee in cents, rounded down."""
    return amount // 20
