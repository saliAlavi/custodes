from custodes import ensures, requires


@requires("stars >= 0")
@requires("votes >= 0")
@ensures("result >= 0")
@ensures("implies(votes > 0, result == stars // votes)")
@ensures("implies(votes == 0, result == 0)")
def average_rating(stars: int, votes: int) -> int:
    """The average rating, rounded down; 0 when nobody has voted yet."""
    if votes == 0:
        return 0
    return stars // votes
