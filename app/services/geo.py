"""Geographic helpers. Distances are straight-line (great-circle) and approximate."""
import math

EARTH_RADIUS_MILES = 3958.7613
MILES_TO_METERS = 1609.344


def haversine_miles(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_MILES * math.asin(min(1.0, math.sqrt(a)))


def bounding_box(lat: float, lng: float, radius_miles: float) -> dict:
    """Rectangle enclosing a circle — used as Places `locationRestriction`.
    Results are then filtered precisely with haversine."""
    dlat = radius_miles / 69.0
    dlng = radius_miles / (69.0 * max(0.01, math.cos(math.radians(lat))))
    return {
        "low": {"latitude": max(-90.0, lat - dlat), "longitude": max(-180.0, lng - dlng)},
        "high": {"latitude": min(90.0, lat + dlat), "longitude": min(180.0, lng + dlng)},
    }


def valid_coords(lat, lng) -> bool:
    try:
        lat, lng = float(lat), float(lng)
    except (TypeError, ValueError):
        return False
    return -90 <= lat <= 90 and -180 <= lng <= 180
