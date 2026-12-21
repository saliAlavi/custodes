"""Stock levels."""


class Stock:
    """How many items of one product are in stock."""

    def __init__(self, quantity: int = 0) -> None:
        if quantity < 0:
            raise ValueError("quantity must not be negative")
        self.quantity = quantity

    def add(self, amount: int) -> int:
        """Add ``amount`` items; return the new quantity."""
        self.quantity += amount
        return self.quantity

    def remove(self, amount: int) -> bool:
        """Take ``amount`` items out if there are enough; return whether it did."""
        if amount > self.quantity:
            return False
        self.quantity -= amount
        return True
