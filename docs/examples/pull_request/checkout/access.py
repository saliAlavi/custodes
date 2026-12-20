from custodes import ensures, requires

ADMIN = 3


@requires("0 <= role <= 3")
@ensures("result == (is_owner or role == ADMIN)")
def can_refund(role: int, is_owner: bool) -> bool:
    """The owner of an order and admins (role 3) may refund it."""
    return is_owner and role == ADMIN
