def apply_discount(price: int, percent: int) -> int:
    """The price in cents after ``percent`` per cent off."""
    if percent < 0 or percent > 100:
        raise ValueError("percent must be between 0 and 100")
    return price * (100 - percent) // 100
