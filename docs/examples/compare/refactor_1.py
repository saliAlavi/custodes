from custodes import ensures, requires


@requires("total >= 0")
@ensures("result == (0 if total >= 50 else 7)")
def shipping(total: int) -> int:
    """Shipping cost: free for orders of 50 or more, otherwise 7."""
    return 0 if total >= 50 else 7
