"""
Shared geospatial utilities and kinematics calculations for RentSearch.
Provides Haversine formulas, walking distance/time modeling, coordinate normalization,
and city center landmarks.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

EARTH_RADIUS_M = 6371000.0  # Mean WGS84 Earth radius in meters
DEFAULT_WALKING_FACTOR = 1.20  # Circuity factor for urban pedestrian paths
DEFAULT_WALKING_SPEED_MPS = 1.33  # Standard urban walking speed (4.8 km/h / ~80 m/min)

# Standard Landmark Coordinates (Lat, Lon)
WARSAW_PKIN: Tuple[float, float] = (52.2318, 21.0060)          # Pałac Kultury i Nauki, Warsaw
MESTRE_FERRETTO: Tuple[float, float] = (45.4938, 12.2412)      # Piazza Erminio Ferretto, Mestre
VENICE_PIAZZALE_ROMA: Tuple[float, float] = (45.4380, 12.3189) # Piazzale Roma, Venice Island gateway


def get_polygon_bounding_box(
    polygon: Sequence[Sequence[float]],
) -> Optional[Tuple[float, float, float, float]]:
    """
    Computes the bounding box of a polygon defined as a sequence of [lat, lon] coordinates.
    Returns (min_lat, max_lat, min_lon, max_lon) or None if invalid.
    """
    if not polygon or len(polygon) < 3:
        return None
    try:
        lats = [float(pt[0]) for pt in polygon]
        lons = [float(pt[1]) for pt in polygon]
        if any(math.isnan(x) or math.isinf(x) for x in lats + lons):
            return None
        return min(lats), max(lats), min(lons), max(lons)
    except (IndexError, TypeError, ValueError):
        return None


def is_point_in_polygon(
    lat: float,
    lon: float,
    polygon: Sequence[Sequence[float]],
) -> bool:
    """
    Evaluates whether point (lat, lon) lies inside or on the boundary of an arbitrary polygon.
    polygon: Sequence of [lat, lon] coordinate pairs.
    Pre-filters with bounding box, then applies Ray Casting (Jordan curve theorem).
    Zero external dependencies.
    """
    try:
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
            return False
        if math.isnan(lat) or math.isnan(lon) or math.isinf(lat) or math.isinf(lon):
            return False
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            return False
        if not polygon or len(polygon) < 3:
            return False

        # Parse and sanitize coordinates
        poly: List[Tuple[float, float]] = []
        for pt in polygon:
            if not isinstance(pt, (list, tuple)) or len(pt) < 2:
                return False
            plat, plon = float(pt[0]), float(pt[1])
            if math.isnan(plat) or math.isnan(plon) or math.isinf(plat) or math.isinf(plon):
                return False
            poly.append((plat, plon))

        # Auto-handle closed polygons: strip redundant closing vertex
        if len(poly) >= 4:
            if math.isclose(poly[0][0], poly[-1][0], abs_tol=1e-9) and \
               math.isclose(poly[0][1], poly[-1][1], abs_tol=1e-9):
                poly.pop()

        n = len(poly)
        if n < 3:
            return False

        # 1. Bounding box pre-filtering
        min_lat = min(pt[0] for pt in poly)
        max_lat = max(pt[0] for pt in poly)
        min_lon = min(pt[1] for pt in poly)
        max_lon = max(pt[1] for pt in poly)

        tol = 1e-9
        if lat < min_lat - tol or lat > max_lat + tol or lon < min_lon - tol or lon > max_lon + tol:
            return False

        # 2. Check if point lies exactly on an edge or vertex
        for i in range(n):
            y1, x1 = poly[i]            # y = lat, x = lon
            y2, x2 = poly[(i + 1) % n]

            # Segment bounding box
            if min(x1, x2) - tol <= lon <= max(x1, x2) + tol and \
               min(y1, y2) - tol <= lat <= max(y1, y2) + tol:
                cross = (lon - x1) * (y2 - y1) - (lat - y1) * (x2 - x1)
                dx = x2 - x1
                dy = y2 - y1
                seg_len = math.hypot(dx, dy)
                if seg_len == 0:
                    if math.isclose(lon, x1, abs_tol=tol) and math.isclose(lat, y1, abs_tol=tol):
                        return True
                elif abs(cross) / seg_len <= tol:
                    return True

        # 3. Ray casting algorithm (Jordan curve theorem)
        # Cast horizontal semi-infinite ray along positive longitude (eastward)
        inside = False
        j = n - 1
        for i in range(n):
            yi, xi = poly[i]
            yj, xj = poly[j]

            if (yi > lat) != (yj > lat):
                x_inters = (xj - xi) * (lat - yi) / (yj - yi) + xi
                if lon < x_inters:
                    inside = not inside
            j = i

        return inside
    except Exception:
        return False


def haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """
    Calculate great-circle distance between two WGS84 coordinate pairs in meters.
    Clamps internal sine values to [0.0, 1.0] to guarantee numerical stability on antipodal points.
    """
    if lat1 == lat2 and lon1 == lon2:
        return 0.0

    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)

    a = (math.sin(dphi / 2.0) ** 2) + (math.cos(phi1) * math.cos(phi2) * (math.sin(dlambda / 2.0) ** 2))
    a_clamped = min(1.0, max(0.0, a))
    c = 2.0 * math.atan2(math.sqrt(a_clamped), math.sqrt(1.0 - a_clamped))
    return round(EARTH_RADIUS_M * c, 1)


# Interoperability aliases
haversine_distance_meters = haversine_distance
haversine_distance_m = haversine_distance


def format_osrm_coords(lat: float, lon: float) -> str:
    """
    Format coordinates for OSRM URL path in strict '{longitude},{latitude}' order.
    Validates WGS84 coordinate bounds.
    """
    if not (-90.0 <= lat <= 90.0):
        raise ValueError(f"Latitude {lat} out of bounds [-90, 90]")
    if not (-180.0 <= lon <= 180.0):
        raise ValueError(f"Longitude {lon} out of bounds [-180, 180]")
    return f"{lon:.6f},{lat:.6f}"


def calculate_walking_metrics(
    straight_distance_m: float,
    walking_factor: float = DEFAULT_WALKING_FACTOR,
    speed_mps: float = DEFAULT_WALKING_SPEED_MPS,
) -> Tuple[float, float]:
    """
    Convert straight-line distance (m) into estimated walking distance (m)
    and walking duration (minutes).
    Returns (walking_distance_m, walking_time_min).
    """
    if straight_distance_m <= 0:
        return 0.0, 0.0
    walk_dist_m = round(straight_distance_m * walking_factor, 1)
    walk_time_min = round(walk_dist_m / (speed_mps * 60.0), 1)
    return walk_dist_m, walk_time_min


def extract_element_coordinates(element: Dict[str, Any]) -> Optional[Tuple[float, float]]:
    """
    Extract (latitude, longitude) from an OSM element (node, or way/relation with 'center').
    """
    if not isinstance(element, dict):
        return None
    try:
        if element.get("lat") is not None and element.get("lon") is not None:
            return float(element["lat"]), float(element["lon"])
        center = element.get("center")
        if isinstance(center, dict) and center.get("lat") is not None and center.get("lon") is not None:
            return float(center["lat"]), float(center["lon"])
    except (ValueError, TypeError):
        return None
    return None


def clean_brand_name(element: Dict[str, Any], fallback: str = "Supermarket") -> str:
    """Extract and format clean supermarket or amenity brand name from OSM tags."""
    if not isinstance(element, dict):
        return fallback
    tags = element.get("tags") or {}
    name = tags.get("name") if tags.get("name") is not None else (tags.get("brand") if tags.get("brand") is not None else tags.get("operator"))
    if name is not None:
        clean = str(name).strip()
        if clean:
            return clean
    return fallback
