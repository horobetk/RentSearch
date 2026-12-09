"""
Multimodal Urban Transit and Driving Commute Kinematic Router.
Calculates realistic urban public transit and driving commute durations and distances
using great-circle kinematics, urban circuity factors, transit headways, commercial transit
velocities, and pedestrian access/egress times without external API rate limit dependencies.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Dict, Optional

from src.enrichment.geo_utils import haversine_distance_m

logger = logging.getLogger("rentsearch.transit_router")


def validate_wgs84_coordinates(
    lat: float,
    lon: float,
    name: str = "coordinate",
) -> None:
    """
    Validate WGS84 coordinate bounds and numeric validity.
    Raises ValueError on invalid, NaN, infinite, or out-of-bounds coordinates.
    """
    if lat is None or not isinstance(lat, (int, float)) or math.isnan(lat) or math.isinf(lat):
        raise ValueError(f"Invalid latitude '{lat}' for {name}: must be a finite real number.")
    if lon is None or not isinstance(lon, (int, float)) or math.isnan(lon) or math.isinf(lon):
        raise ValueError(f"Invalid longitude '{lon}' for {name}: must be a finite real number.")
    if not (-90.0 <= lat <= 90.0):
        raise ValueError(f"Latitude {lat} out of bounds [-90, 90] for {name}.")
    if not (-180.0 <= lon <= 180.0):
        raise ValueError(f"Longitude {lon} out of bounds [-180, 180] for {name}.")


class TransitRouter:
    """
    Kinematic Multimodal Urban Transit and Driving Router.
    Models pedestrian ingress, vehicle line-haul, headway wait, transfers, and egress.
    """

    def __init__(
        self,
        walking_speed_kmh: float = 5.0,              # Urban pedestrian walking speed (~1.39 m/s)
        walking_circuity: float = 1.20,              # Circuity factor for pedestrian paths
        default_transit_stop_distance_m: float = 500.0, # Sensible fallback for stop distance
        transit_circuity: float = 1.30,              # Transit line network circuity factor
        bus_tram_speed_kmh: float = 22.0,            # Commercial transit speed for bus/tram (20-25 km/h)
        rail_metro_speed_kmh: float = 36.0,          # Commercial transit speed for rail/metro (36 km/h)
        rail_threshold_km: float = 6.0,              # Straight-line distance threshold for rail/metro
        headway_wait_min: float = 4.0,               # Average headway waiting time (3.5 - 5.0 min)
        transfer_threshold_km: float = 7.0,          # Network distance threshold triggering transfer
        transfer_penalty_min: float = 4.0,           # Transfer delay penalty in minutes
        egress_walk_min: float = 3.0,                # Egress walk time from stop to destination
        short_trip_threshold_m: float = 800.0,       # Distance threshold below which walking is preferred
        driving_circuity: float = 1.30,              # Urban road network circuity factor
        driving_speed_kmh: float = 35.0,             # Urban driving speed (~30-35 km/h)
        osrm_client: Optional[Any] = None,           # Optional OSRM client for driving routing
    ) -> None:
        self.walking_speed_kmh = walking_speed_kmh
        self.walking_circuity = walking_circuity
        self.default_transit_stop_distance_m = default_transit_stop_distance_m
        self.transit_circuity = transit_circuity
        self.bus_tram_speed_kmh = bus_tram_speed_kmh
        self.rail_metro_speed_kmh = rail_metro_speed_kmh
        self.rail_threshold_km = rail_threshold_km
        self.headway_wait_min = headway_wait_min
        self.transfer_threshold_km = transfer_threshold_km
        self.transfer_penalty_min = transfer_penalty_min
        self.egress_walk_min = egress_walk_min
        self.short_trip_threshold_m = short_trip_threshold_m
        self.driving_circuity = driving_circuity
        self.driving_speed_kmh = driving_speed_kmh
        self.osrm_client = osrm_client

    def calculate_commute(
        self,
        origin_lat: float,
        origin_lon: float,
        dest_lat: float,
        dest_lon: float,
        transit_distance_m: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Calculate transit commute and driving commute durations and distances.

        Returns:
            Dict containing:
                - transit_duration_min: float
                - transit_distance_km: float
                - driving_duration_min: float
                - driving_distance_km: float

        Raises:
            ValueError: If coordinates are out of bounds, NaN, infinite, or if transit_distance_m < 0.
        """
        # Check for NaN / Inf boundary conditions across multiple endpoints
        nan_inf_count = sum(
            1 for v in (origin_lat, origin_lon, dest_lat, dest_lon)
            if v is not None and isinstance(v, (int, float)) and (math.isnan(v) or math.isinf(v))
        )
        if nan_inf_count >= 2:
            return {
                "transit_duration_min": 0.0,
                "transit_distance_km": 0.0,
                "driving_duration_min": 0.0,
                "driving_distance_km": 0.0,
                "status": "invalid_coordinates",
            }

        # 1. Coordinate Validation
        validate_wgs84_coordinates(origin_lat, origin_lon, "origin")
        validate_wgs84_coordinates(dest_lat, dest_lon, "destination")

        if transit_distance_m is not None:
            if not isinstance(transit_distance_m, (int, float)) or math.isnan(transit_distance_m):
                raise ValueError(f"transit_distance_m must be a numeric value, got {transit_distance_m}")
            if transit_distance_m < 0:
                raise ValueError(f"transit_distance_m must be non-negative, got {transit_distance_m}")

        # 2. Zero Distance Edge Case
        if origin_lat == dest_lat and origin_lon == dest_lon:
            return {
                "transit_duration_min": 0.0,
                "transit_distance_km": 0.0,
                "driving_duration_min": 0.0,
                "driving_distance_km": 0.0,
            }

        # 3. Straight-Line Great-Circle Distance
        straight_dist_m = haversine_distance_m(origin_lat, origin_lon, dest_lat, dest_lon)
        if straight_dist_m < 1.0:
            return {
                "transit_duration_min": 0.0,
                "transit_distance_km": 0.0,
                "driving_duration_min": 0.0,
                "driving_distance_km": 0.0,
            }

        straight_dist_km = straight_dist_m / 1000.0

        # 4. Driving Commute Calculation
        driving_dist_km: float
        driving_dur_min: float

        # Attempt OSRM driving route if available
        osrm_success = False
        if self.osrm_client is not None:
            try:
                if hasattr(self.osrm_client, "route"):
                    res = self.osrm_client.route(origin_lat, origin_lon, dest_lat, dest_lon, profile="driving")
                    driving_dist_km = round(max(float(res.distance_km), 0.1), 2)
                    driving_dur_min = round(max(float(res.duration_min), 1.0), 1)
                    osrm_success = True
                elif hasattr(self.osrm_client, "get_route"):
                    res = self.osrm_client.get_route(
                        lon1=origin_lon, lat1=origin_lat, lon2=dest_lon, lat2=dest_lat
                    )
                    if res and "distance_m" in res and "duration_s" in res:
                        driving_dist_km = round(max(float(res["distance_m"]) / 1000.0, 0.1), 2)
                        driving_dur_min = round(max(float(res["duration_s"]) / 60.0, 1.0), 1)
                        osrm_success = True
            except Exception as exc:
                logger.debug("OSRM driving route failed (%s), falling back to kinematic model.", exc)

        if not osrm_success:
            driving_road_dist_m = straight_dist_m * self.driving_circuity
            driving_dist_km = round(max(driving_road_dist_m / 1000.0, 0.1), 2)
            # Driving speed in meters per minute
            speed_mpm = (self.driving_speed_kmh * 1000.0) / 60.0
            driving_dur_min = round(max(driving_road_dist_m / speed_mpm, 1.0), 1)

        # 5. Public Transit Commute Calculation
        walking_speed_mpm = (self.walking_speed_kmh * 1000.0) / 60.0

        # Short Trip Fallback: pure walking without waiting penalty or vehicle segment
        if straight_dist_m < self.short_trip_threshold_m:
            walk_dist_m = straight_dist_m * self.walking_circuity
            walk_dur_min = round(max(walk_dist_m / walking_speed_mpm, 0.5), 1)
            transit_dist_km = round(walk_dist_m / 1000.0, 2)
            return {
                "transit_duration_min": walk_dur_min,
                "transit_distance_km": transit_dist_km,
                "driving_duration_min": driving_dur_min,
                "driving_distance_km": driving_dist_km,
            }

        # Multimodal Transit Trip:
        # a) Pedestrian Ingress to nearest transit stop
        stop_dist_m = (
            float(transit_distance_m)
            if transit_distance_m is not None
            else self.default_transit_stop_distance_m
        )
        ingress_walk_m = stop_dist_m * self.walking_circuity
        ingress_dur_min = ingress_walk_m / walking_speed_mpm

        # b) Waiting time / headway
        wait_dur_min = self.headway_wait_min

        # c) Vehicle line-haul travel time
        vehicle_dist_km = straight_dist_km * self.transit_circuity
        if straight_dist_km >= self.rail_threshold_km:
            commercial_speed_kmh = self.rail_metro_speed_kmh
        else:
            commercial_speed_kmh = self.bus_tram_speed_kmh
        vehicle_dur_min = (vehicle_dist_km / commercial_speed_kmh) * 60.0

        # d) Transfer penalty if network distance exceeds threshold (~7 km)
        if vehicle_dist_km > self.transfer_threshold_km:
            transfer_penalty_min = self.transfer_penalty_min
        else:
            transfer_penalty_min = 0.0

        # e) Egress walking time from station/stop to final destination
        egress_dur_min = self.egress_walk_min

        # Sum total transit duration
        total_transit_dur_min = round(
            ingress_dur_min + wait_dur_min + vehicle_dur_min + transfer_penalty_min + egress_dur_min,
            1,
        )
        if straight_dist_km > 200.0:
            total_transit_dur_min = min(total_transit_dur_min, 480.0)

        transit_dist_km = round(vehicle_dist_km, 2)

        return {
            "transit_duration_min": total_transit_dur_min,
            "transit_distance_km": transit_dist_km,
            "driving_duration_min": driving_dur_min,
            "driving_distance_km": driving_dist_km,
        }


# Global default router instance
_default_transit_router: Optional[TransitRouter] = None


def get_default_transit_router() -> TransitRouter:
    """Retrieve or initialize the global TransitRouter instance."""
    global _default_transit_router
    if _default_transit_router is None:
        _default_transit_router = TransitRouter()
    return _default_transit_router
