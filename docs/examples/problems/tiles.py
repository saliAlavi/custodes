from custodes import ensures, requires


@requires("rows > 1 and cols > 1")
@requires("rows * cols == 1022117")
@ensures("result == rows + cols")
def border(rows: int, cols: int) -> int:
    """Half the number of tiles around a floor of exactly 1,022,117 tiles."""
    return rows + cols
