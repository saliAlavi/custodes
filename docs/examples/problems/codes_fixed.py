from custodes import ensures


@ensures("result == (len(code) > 0 and code[0] == 'X')")
def is_internal(code: str) -> bool:
    return code[:1] == "X"
