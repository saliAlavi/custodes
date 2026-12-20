from custodes import ensures


@ensures("result == code.startswith('X')")
def is_internal(code: str) -> bool:
    return code[:1] == "X"
