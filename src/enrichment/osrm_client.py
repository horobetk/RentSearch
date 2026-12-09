"""
OSRM (Open Source Routing Machine) routing client and commute engine.
Provides high-performance driving/walking route calculations via the public
OSRM demo API with automatic retry, timeout protection, caching hooks,
and deterministic kinematic Haversine fallback.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional, Tuple, Union
import requests
from pydantic import BaseModel, Field

from src.enrichment.geo_utils import (
    EARTH_RADIUS_M,
    MESTRE_FERRETTO,
    VENICE_PIAZZALE_ROMA,
    WARSAW_PKIN,
    format_osrm_coords,
    haversine_distance,
    haversine_distance_meters,
)

logger = logging.getLogger(__name__)

CITY_LANDMARK_REGISTRY: Dict[str, Dict[str, Any]] = {
    "poland": {
        "primary": {"name": "Warszawa Pałac Kultury i Nauki (PKiN)", "coords": WARSAW_PKIN},
        "secondary": None,
    },
    "italy": {
        "primary": {"name": "Mestre Piazza Ferretto", "coords": MESTRE_FERRETTO},
        "secondary": {"name": "Venezia Piazzale Roma", "coords": VENICE_PIAZZALE_ROMA},
    },
}

SYNONYMS: Dict[str, str] = {
    "warszawa": "poland",
    "warsaw": "poland",
    "polska": "poland",
    "pl": "poland",
    "poland": "poland",
    "venezia": "italy",
    "venice": "italy",
    "mestre": "italy",
    "venezia mestre": "italy",
    "venezia (mestre)": "italy",
    "italia": "italy",
    "italy": "italy",
    "it": "italy",
}


class RouteResult(BaseModel):
    """Normalized routing response returned by OSRM or Haversine fallback."""
    distance_km: float = Field(..., ge=0.0, description="Road distance in kilometers (rounded to 2 decimal places)")
    duration_min: float = Field(..., ge=0.0, description="Duration in minutes (rounded to 1 decimal place)")
    distance_meters: float = Field(..., ge=0.0, description="Raw distance in meters")
    duration_seconds: float = Field(..., ge=0.0, description="Raw duration in seconds")
    source: str = Field(..., description="Calculation origin: 'osrm', 'cache', 'haversine_fallback', 'exact_match'")
    success: bool = Field(True, description="Whether route was successfully computed")

    @property
    def distance_m(self) -> float:
        """Alias for distance_meters."""
        return self.distance_meters

    @property
    def duration_s(self) -> float:
        """Alias for duration_seconds."""
        return self.duration_seconds


class CityCommute(BaseModel):
    """Commute metrics to primary and optional secondary city centers."""
    city_center_distance_km: float = Field(..., ge=0.0, description="Distance to primary city center in km")
    city_center_duration_min: float = Field(..., ge=0.0, description="Commute duration to primary city center in minutes")
    secondary_center_distance_km: Optional[float] = Field(None, ge=0.0, description="Distance to secondary landmark in km")
    secondary_center_duration_min: Optional[float] = Field(None, ge=0.0, description="Duration to secondary landmark in minutes")
    primary_landmark_name: str = Field(..., description="Human-readable name of primary landmark")
    secondary_landmark_name: Optional[str] = Field(None, description="Human-readable name of secondary landmark if applicable")
    source: str = Field(..., description="Routing source ('osrm', 'haversine_fallback', 'mixed')")


class OSRMClient:
    """
    Client for Open Source Routing Machine (OSRM) with resilient fallback.
    Supports caching, connection reuse, automated retry with backoff, and
    deterministic kinematic Haversine fallback for zero-flake execution.
    """

    def __init__(
        self,
        base_url: str = "http://router.project-osrm.org",
        timeout_sec: float = 4.0,
        max_retries: int = 2,
        driving_speed_kmh: float = 35.0,
        driving_circuity: float = 1.30,
        walking_speed_kmh: float = 4.8,
        walking_circuity: float = 1.20,
        cache: Optional[Any] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_sec = timeout_sec
        self.max_retries = max_retries
        self.driving_speed_kmh = driving_speed_kmh
        self.driving_circuity = driving_circuity
        self.walking_speed_kmh = walking_speed_kmh
        self.walking_circuity = walking_circuity
        self.cache = cache

        self._requests = requests
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "RentSearch/1.0 (https://github.com/rentsearch; automated-rental-tracker)",
            "Accept": "application/json",
        })

    def _generate_cache_key(self, profile: str, lat1: float, lon1: float, lat2: float, lon2: float) -> str:
        """Generate cache key using 4-decimal place coordinates (~11m spatial resolution)."""
        return f"osrm:{profile}:{round(lat1, 4):.4f}:{round(lon1, 4):.4f}:{round(lat2, 4):.4f}:{round(lon2, 4):.4f}"

    def fallback_haversine_route(
        self,
        lat1: float,
        lon1: float,
        lat2: float,
        lon2: float,
        profile: str = "driving",
    ) -> RouteResult:
        """
        Pure mathematical fallback calculating straight-line distance adjusted by
        empirical circuity factors and urban velocity models.
        """
        straight_m = haversine_distance(lat1, lon1, lat2, lon2)

        if profile == "walking":
            circuity = self.walking_circuity
            speed_kmh = self.walking_speed_kmh
        else:
            circuity = self.driving_circuity
            speed_kmh = self.driving_speed_kmh

        est_dist_m = straight_m * circuity
        est_dist_km = est_dist_m / 1000.0

        if est_dist_km <= 0.0:
            est_dur_min = 0.0
        else:
            est_dur_min = (est_dist_km / speed_kmh) * 60.0

        return RouteResult(
            distance_km=round(est_dist_km, 2),
            duration_min=round(est_dur_min, 1),
            distance_meters=round(est_dist_m, 1),
            duration_seconds=round(est_dur_min * 60.0, 1),
            source="haversine_fallback",
            success=True,
        )

    def route(
        self,
        lat1: float,
        lon1: float,
        lat2: float,
        lon2: float,
        profile: str = "driving",
    ) -> RouteResult:
        """
        Calculates route distance and duration between two coordinates.
        Checks spatial cache, queries OSRM with retry, and falls back to Haversine.
        """
        if lat1 == lat2 and lon1 == lon2:
            return RouteResult(
                distance_km=0.0,
                duration_min=0.0,
                distance_meters=0.0,
                duration_seconds=0.0,
                source="exact_match",
                success=True,
            )

        cache_key = self._generate_cache_key(profile, lat1, lon1, lat2, lon2)
        if self.cache is not None:
            try:
                cached_data = self.cache.get(cache_key) if hasattr(self.cache, "get") else self.cache[cache_key]
                if cached_data is not None:
                    if isinstance(cached_data, dict):
                        res = RouteResult(**cached_data)
                    elif isinstance(cached_data, RouteResult):
                        res = cached_data
                    else:
                        res = RouteResult.model_validate(cached_data)
                    res.source = "cache"
                    return res
            except Exception as e:
                logger.debug("Cache lookup failed for key %s: %s", cache_key, e)

        # Enforce {lon},{lat} ordering
        coords_str = f"{format_osrm_coords(lat1, lon1)};{format_osrm_coords(lat2, lon2)}"
        url = f"{self.base_url}/route/v1/{profile}/{coords_str}?overview=false&steps=false"

        for attempt in range(self.max_retries + 1):
            try:
                resp = self.session.get(url, timeout=self.timeout_sec)
                if resp.status_code == 200:
                    data = resp.json()
                    if data.get("code") == "Ok" and data.get("routes"):
                        r = data["routes"][0]
                        dist_m = float(r.get("distance", 0.0))
                        dur_s = float(r.get("duration", 0.0))

                        result = RouteResult(
                            distance_km=round(dist_m / 1000.0, 2),
                            duration_min=round(dur_s / 60.0, 1),
                            distance_meters=round(dist_m, 1),
                            duration_seconds=round(dur_s, 1),
                            source="osrm",
                            success=True,
                        )
                        if self.cache is not None:
                            try:
                                dump = result.model_dump()
                                if hasattr(self.cache, "set"):
                                    self.cache.set(cache_key, dump, query_type="osrm_route", lat=lat1, lon=lon1)
                                else:
                                    self.cache[cache_key] = dump
                            except Exception:
                                pass
                        return result
                    else:
                        logger.warning("OSRM returned non-OK payload (attempt %d): %s", attempt + 1, data.get("code"))
                else:
                    logger.warning("OSRM returned status %d on attempt %d", resp.status_code, attempt + 1)
            except (self._requests.exceptions.RequestException, Exception) as exc:
                logger.debug("OSRM query failed attempt %d: %s", attempt + 1, exc)
                if attempt < self.max_retries:
                    time.sleep(0.3 * (attempt + 1))

        # Graceful kinematic fallback on failure
        logger.info("Failing over to kinematic Haversine fallback for (%s, %s) -> (%s, %s)", lat1, lon1, lat2, lon2)
        fallback = self.fallback_haversine_route(lat1, lon1, lat2, lon2, profile=profile)
        if self.cache is not None:
            try:
                dump = fallback.model_dump()
                if hasattr(self.cache, "set"):
                    self.cache.set(cache_key, dump, query_type="osrm_route", lat=lat1, lon=lon1)
                else:
                    self.cache[cache_key] = dump
            except Exception:
                pass
        return fallback

    def get_route(
        self,
        lon1: float,
        lat1: float,
        lon2: float,
        lat2: float,
        profile: str = "driving",
    ) -> Dict[str, Any]:
        """
        Helper taking (lon1, lat1, lon2, lat2) and returning dictionary with
        distance_m and duration_s metrics for cross-module compatibility.
        """
        res = self.route(lat1, lon1, lat2, lon2, profile=profile)
        return {
            "distance_m": res.distance_meters,
            "duration_s": res.duration_seconds,
            "distance_km": res.distance_km,
            "duration_min": res.duration_min,
            "source": res.source,
            "success": res.success,
        }

    def estimate_walking(
        self,
        lat1: float,
        lon1: float,
        lat2: float,
        lon2: float,
    ) -> Tuple[float, float]:
        """
        Estimate walking distance (meters) and walking duration (minutes)
        using pedestrian kinematics (4.8 km/h, 1.20 circuity).
        """
        res = self.fallback_haversine_route(lat1, lon1, lat2, lon2, profile="walking")
        return res.distance_meters, res.duration_min

    def calculate_city_commute(
        self,
        latitude: float,
        longitude: float,
        country: str,
        city: Optional[str] = None,
    ) -> CityCommute:
        """
        Calculate commute metrics to target landmarks based on country/city.
        Warsaw listings route to PKiN. Venice/Mestre listings route to both
        Piazza Ferretto (primary) and Piazzale Roma (secondary).
        """
        c_norm = country.strip().lower() if country else ""
        city_norm = city.strip().lower() if city else ""

        region_key = SYNONYMS.get(city_norm, SYNONYMS.get(c_norm, c_norm if c_norm in CITY_LANDMARK_REGISTRY else "poland"))
        target_spec = CITY_LANDMARK_REGISTRY.get(region_key, CITY_LANDMARK_REGISTRY["poland"])

        primary = target_spec["primary"]
        p_name = primary["name"]
        p_lat, p_lon = primary["coords"]

        prim_route = self.route(latitude, longitude, p_lat, p_lon, profile="driving")

        sec_dist = None
        sec_dur = None
        sec_name = None

        if target_spec.get("secondary"):
            secondary = target_spec["secondary"]
            sec_name = secondary["name"]
            s_lat, s_lon = secondary["coords"]
            sec_route = self.route(latitude, longitude, s_lat, s_lon, profile="driving")
            sec_dist = sec_route.distance_km
            sec_dur = sec_route.duration_min

        return CityCommute(
            city_center_distance_km=prim_route.distance_km,
            city_center_duration_min=prim_route.duration_min,
            secondary_center_distance_km=sec_dist,
            secondary_center_duration_min=sec_dur,
            primary_landmark_name=p_name,
            secondary_landmark_name=sec_name,
            source=prim_route.source,
        )
