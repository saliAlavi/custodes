import yaml_settings_xyz  # installed on your laptop, but not where the audit runs

from custodes import ensures


@ensures("result == len(xs)")
def count(xs: list[int]) -> int:
    n = 0
    for _ in xs:
        n += 1
    return n
