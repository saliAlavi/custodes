import deal


@deal.pre(lambda weight_kg, distance_km: weight_kg > 0 and distance_km > 0)
@deal.post(lambda cost: cost >= 300)
def shipping_cost(weight_kg: int, distance_km: int) -> int:
    """300 cents, plus 2 cents per kg and 1 cent per km beyond the first 100 km."""
    return 300 + 2 * weight_kg + max(0, distance_km - 100)
