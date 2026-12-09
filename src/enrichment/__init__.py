"""
RentSearch Geospatial & Infrastructure Enrichment Subsystem.
Provides routing commute calculations, Overpass POI queries,
environmental hazard screening, and thread-safe spatial caching.
"""

from src.enrichment.geo_utils import (
    DEFAULT_WALKING_FACTOR,
    DEFAULT_WALKING_SPEED_MPS,
    EARTH_RADIUS_M,
    MESTRE_FERRETTO,
    VENICE_PIAZZALE_ROMA,
    WARSAW_PKIN,
    calculate_walking_metrics,
    clean_brand_name,
    extract_element_coordinates,
    format_osrm_coords,
    haversine_distance,
    haversine_distance_m,
    haversine_distance_meters,
)
from src.enrichment.osrm_client import (
    CityCommute,
    OSRMClient,
    RouteResult,
)
from src.enrichment.overpass_client import (
    OverpassAmenitiesResult,
    OverpassClient,
    OverpassError,
    SupermarketInfo,
)
from src.enrichment.spatial_cache import (
    SpatialCache,
    build_cache_key,
    build_route_cache_key,
    normalize_coordinates,
)
from src.enrichment.geo_enricher import (
    FLAG_HEAVY_RAIL,
    FLAG_INDUSTRIAL,
    FLAG_MOTORWAY,
    FLAG_WASTEWATER,
    GeoEnricher,
    HazardDetector,
    enrich_listing,
    enrich_listings,
    get_default_enricher,
)

__all__ = [
    # Geo utils
    "EARTH_RADIUS_M",
    "WARSAW_PKIN",
    "MESTRE_FERRETTO",
    "VENICE_PIAZZALE_ROMA",
    "haversine_distance",
    "haversine_distance_m",
    "haversine_distance_meters",
    "calculate_walking_metrics",
    "format_osrm_coords",
    "extract_element_coordinates",
    "clean_brand_name",
    # OSRM
    "OSRMClient",
    "RouteResult",
    "CityCommute",
    # Overpass
    "OverpassClient",
    "OverpassError",
    "OverpassAmenitiesResult",
    "SupermarketInfo",
    # Spatial Cache
    "SpatialCache",
    "build_cache_key",
    "build_route_cache_key",
    "normalize_coordinates",
    # Geo Enricher & Hazards
    "GeoEnricher",
    "HazardDetector",
    "enrich_listing",
    "enrich_listings",
    "get_default_enricher",
    "FLAG_WASTEWATER",
    "FLAG_INDUSTRIAL",
    "FLAG_HEAVY_RAIL",
    "FLAG_MOTORWAY",
]
