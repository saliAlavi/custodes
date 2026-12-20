from custodes import ensures, requires, spec_meta


@spec_meta(nondeterministic=True)
@requires("1.0 <= route_km <= 1000.0")
@ensures("abs(result * 3 - route_km) <= 1e-9 * route_km")
def leg_length(route_km: float) -> float:
    """The length of each leg when a route is split into three equal legs."""
    return route_km / 3
