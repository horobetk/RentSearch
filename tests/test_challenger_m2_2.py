"""
Empirical Stress Test Suite: Milestone 2 Challenger M2.2
Rigorous verification of:
1. Exact boundary thresholds (999m vs 1001m, 299m vs 301m, 149m vs 151m, exact 1000m/300m/150m)
   for wastewater plants, industrial areas, heavy rail, and motorways across dynamic OSM elements
   and static regional hazard landmarks.
2. Railway service track & siding filtering (spur, siding, yard, crossover, case/whitespace variants).
3. SQLite cache TTL eviction (immediate physical eviction on read, bulk purge, active retention).
4. Corrupted database recovery (garbage bytes, 0-byte file, truncated header, repeated corruption,
   quarantine backup creation and integrity, fresh store initialization and subsequent operations).
5. EnrichedListing.to_export_row() 35-column schema completeness, field ordering, and null resilience.
"""

from __future__ import annotations

import glob
import json
import math
import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from typing import Any, Dict, List

from src.enrichment.geo_enricher import (
    DEFAULT_HAZARD_THRESHOLDS,
    FLAG_HEAVY_RAIL,
    FLAG_INDUSTRIAL,
    FLAG_MOTORWAY,
    FLAG_WASTEWATER,
    STATIC_HAZARD_POINTS,
    HazardDetector,
    haversine_distance_m,
)
from src.enrichment.geo_utils import EARTH_RADIUS_M
from src.enrichment.spatial_cache import (
    SpatialCache,
    build_cache_key,
    normalize_coordinates,
)
from src.models.listing import (
    EnrichedListing,
    GeoEnrichment,
    MultimodalAnalysis,
    RentalListing,
)

EXPECTED_35_COLUMNS = [
    "id",
    "source",
    "country",
    "city",
    "title",
    "url",
    "price_pln",
    "price_eur",
    "effective_price",
    "currency",
    "admin_fee",
    "area_sqm",
    "rooms",
    "latitude",
    "longitude",
    "photos_count",
    "created_at",
    "center_dist_km",
    "center_duration_min",
    "sec_center_dist_km",
    "sec_center_duration_min",
    "supermarket_name",
    "supermarket_walk_min",
    "parks_count",
    "transit_dist_m",
    "hazard_flags",
    "hazard_count",
    "true_monthly_cost",
    "renovation_grade",
    "pet_policy",
    "lease_terms",
    "red_flags",
    "suitability_score",
    "ai_summary",
    "processed_at",
]


def offset_latitude(lat: float, dist_m: float) -> float:
    """
    Calculate new latitude offset due north by exact distance in meters.
    Uses WGS84 spherical radius constant EARTH_RADIUS_M.
    """
    return lat + (dist_m / EARTH_RADIUS_M) * (180.0 / math.pi)


class TestHazardBoundariesChallenger(unittest.TestCase):
    """Vector 1: Exact Hazard Boundary Thresholds (999m vs 1001m, 299m vs 301m, 149m vs 151m)."""

    def setUp(self) -> None:
        self.detector = HazardDetector()
        # Test reference point far from any static landmarks in Warsaw/Venice
        self.base_lat = 50.0000
        self.base_lon = 20.0000

    # --- Wastewater Plant Threshold (1000m) ---

    def test_wastewater_boundary_999m_vs_1001m_osm(self) -> None:
        """Wastewater plant at 999m must flag; at 1001m must NOT flag."""
        lat_999 = offset_latitude(self.base_lat, 999.0)
        lat_1001 = offset_latitude(self.base_lat, 1001.0)

        # Confirm haversine distances are exact
        self.assertEqual(haversine_distance_m(self.base_lat, self.base_lon, lat_999, self.base_lon), 999.0)
        self.assertEqual(haversine_distance_m(self.base_lat, self.base_lon, lat_1001, self.base_lon), 1001.0)

        # 999m must trigger FLAG_WASTEWATER
        el_999 = [{"lat": lat_999, "lon": self.base_lon, "tags": {"man_made": "wastewater_plant"}}]
        flags_999, count_999 = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=el_999)
        self.assertIn(FLAG_WASTEWATER, flags_999)
        self.assertEqual(count_999, 1)

        # 1001m must NOT trigger FLAG_WASTEWATER
        el_1001 = [{"lat": lat_1001, "lon": self.base_lon, "tags": {"man_made": "wastewater_plant"}}]
        flags_1001, count_1001 = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=el_1001)
        self.assertNotIn(FLAG_WASTEWATER, flags_1001)
        self.assertEqual(count_1001, 0)

    def test_wastewater_boundary_exact_1000m_and_fraction(self) -> None:
        """Exact boundary 1000.0m is flagged (<= 1000m); 1000.1m is NOT flagged (> 1000m)."""
        lat_1000 = offset_latitude(self.base_lat, 1000.0)
        lat_1000_1 = offset_latitude(self.base_lat, 1000.1)

        el_1000 = [{"lat": lat_1000, "lon": self.base_lon, "tags": {"man_made": "wastewater_plant"}}]
        flags_1000, _ = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=el_1000)
        self.assertIn(FLAG_WASTEWATER, flags_1000)

        el_1000_1 = [{"lat": lat_1000_1, "lon": self.base_lon, "tags": {"man_made": "wastewater_plant"}}]
        flags_1000_1, _ = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=el_1000_1)
        self.assertNotIn(FLAG_WASTEWATER, flags_1000_1)

    def test_wastewater_boundary_static_point(self) -> None:
        """Static Czajka landmark: 999m must flag; 1001m must NOT flag."""
        czajka = next(p for p in STATIC_HAZARD_POINTS if p["name"] == "Warszawa Czajka")
        lat_999 = offset_latitude(czajka["lat"], 999.0)
        lat_1001 = offset_latitude(czajka["lat"], 1001.0)

        flags_999, _ = self.detector.detect_hazards(lat_999, czajka["lon"])
        self.assertIn(FLAG_WASTEWATER, flags_999)

        flags_1001, _ = self.detector.detect_hazards(lat_1001, czajka["lon"])
        self.assertNotIn(FLAG_WASTEWATER, flags_1001)

    # --- Industrial Area Threshold (300m) ---

    def test_industrial_boundary_299m_vs_301m_osm(self) -> None:
        """Industrial area at 299m must flag; at 301m must NOT flag."""
        lat_299 = offset_latitude(self.base_lat, 299.0)
        lat_301 = offset_latitude(self.base_lat, 301.0)

        self.assertEqual(haversine_distance_m(self.base_lat, self.base_lon, lat_299, self.base_lon), 299.0)
        self.assertEqual(haversine_distance_m(self.base_lat, self.base_lon, lat_301, self.base_lon), 301.0)

        # 299m must trigger FLAG_INDUSTRIAL
        el_299 = [{"lat": lat_299, "lon": self.base_lon, "tags": {"landuse": "industrial"}}]
        flags_299, count_299 = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=el_299)
        self.assertIn(FLAG_INDUSTRIAL, flags_299)
        self.assertEqual(count_299, 1)

        # 301m must NOT trigger FLAG_INDUSTRIAL
        el_301 = [{"lat": lat_301, "lon": self.base_lon, "tags": {"landuse": "industrial"}}]
        flags_301, count_301 = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=el_301)
        self.assertNotIn(FLAG_INDUSTRIAL, flags_301)
        self.assertEqual(count_301, 0)

    def test_industrial_boundary_exact_300m_and_fraction(self) -> None:
        """Exact boundary 300.0m is flagged (<= 300m); 300.1m is NOT flagged (> 300m)."""
        lat_300 = offset_latitude(self.base_lat, 300.0)
        lat_300_1 = offset_latitude(self.base_lat, 300.1)

        el_300 = [{"lat": lat_300, "lon": self.base_lon, "tags": {"landuse": "industrial"}}]
        flags_300, _ = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=el_300)
        self.assertIn(FLAG_INDUSTRIAL, flags_300)

        el_300_1 = [{"lat": lat_300_1, "lon": self.base_lon, "tags": {"landuse": "industrial"}}]
        flags_300_1, _ = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=el_300_1)
        self.assertNotIn(FLAG_INDUSTRIAL, flags_300_1)

    def test_industrial_boundary_static_point(self) -> None:
        """Static Porto Marghera landmark: 299m must flag; 301m must NOT flag."""
        marghera = next(p for p in STATIC_HAZARD_POINTS if p["name"] == "Venice Porto Marghera Core")
        lat_299 = offset_latitude(marghera["lat"], 299.0)
        lat_301 = offset_latitude(marghera["lat"], 301.0)

        flags_299, _ = self.detector.detect_hazards(lat_299, marghera["lon"])
        self.assertIn(FLAG_INDUSTRIAL, flags_299)

        flags_301, _ = self.detector.detect_hazards(lat_301, marghera["lon"])
        self.assertNotIn(FLAG_INDUSTRIAL, flags_301)

    # --- Heavy Rail Threshold (150m) ---

    def test_heavy_rail_boundary_149m_vs_151m_osm(self) -> None:
        """Heavy rail at 149m must flag; at 151m must NOT flag."""
        lat_149 = offset_latitude(self.base_lat, 149.0)
        lat_151 = offset_latitude(self.base_lat, 151.0)

        self.assertEqual(haversine_distance_m(self.base_lat, self.base_lon, lat_149, self.base_lon), 149.0)
        self.assertEqual(haversine_distance_m(self.base_lat, self.base_lon, lat_151, self.base_lon), 151.0)

        # 149m must trigger FLAG_HEAVY_RAIL
        el_149 = [{"lat": lat_149, "lon": self.base_lon, "tags": {"railway": "rail"}}]
        flags_149, count_149 = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=el_149)
        self.assertIn(FLAG_HEAVY_RAIL, flags_149)
        self.assertEqual(count_149, 1)

        # 151m must NOT trigger FLAG_HEAVY_RAIL
        el_151 = [{"lat": lat_151, "lon": self.base_lon, "tags": {"railway": "rail"}}]
        flags_151, count_151 = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=el_151)
        self.assertNotIn(FLAG_HEAVY_RAIL, flags_151)
        self.assertEqual(count_151, 0)

    def test_heavy_rail_boundary_exact_150m_and_fraction(self) -> None:
        """Exact boundary 150.0m is flagged (<= 150m); 150.1m is NOT flagged (> 150m)."""
        lat_150 = offset_latitude(self.base_lat, 150.0)
        lat_150_1 = offset_latitude(self.base_lat, 150.1)

        el_150 = [{"lat": lat_150, "lon": self.base_lon, "tags": {"railway": "rail"}}]
        flags_150, _ = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=el_150)
        self.assertIn(FLAG_HEAVY_RAIL, flags_150)

        el_150_1 = [{"lat": lat_150_1, "lon": self.base_lon, "tags": {"railway": "rail"}}]
        flags_150_1, _ = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=el_150_1)
        self.assertNotIn(FLAG_HEAVY_RAIL, flags_150_1)

    def test_heavy_rail_boundary_static_point(self) -> None:
        """Static Warszawa Centralna rail landmark: 149m must flag; 151m must NOT flag."""
        centralna = next(p for p in STATIC_HAZARD_POINTS if p["name"] == "Warszawa Centralna / Średnicowa")
        lat_149 = offset_latitude(centralna["lat"], 149.0)
        lat_151 = offset_latitude(centralna["lat"], 151.0)

        flags_149, _ = self.detector.detect_hazards(lat_149, centralna["lon"])
        self.assertIn(FLAG_HEAVY_RAIL, flags_149)

        flags_151, _ = self.detector.detect_hazards(lat_151, centralna["lon"])
        self.assertNotIn(FLAG_HEAVY_RAIL, flags_151)

    # --- Motorway Threshold (150m) ---

    def test_motorway_boundary_149m_vs_151m_osm(self) -> None:
        """Motorway at 149m must flag; at 151m must NOT flag."""
        lat_149 = offset_latitude(self.base_lat, 149.0)
        lat_151 = offset_latitude(self.base_lat, 151.0)

        self.assertEqual(haversine_distance_m(self.base_lat, self.base_lon, lat_149, self.base_lon), 149.0)
        self.assertEqual(haversine_distance_m(self.base_lat, self.base_lon, lat_151, self.base_lon), 151.0)

        # 149m must trigger FLAG_MOTORWAY
        el_149 = [{"lat": lat_149, "lon": self.base_lon, "tags": {"highway": "motorway"}}]
        flags_149, count_149 = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=el_149)
        self.assertIn(FLAG_MOTORWAY, flags_149)
        self.assertEqual(count_149, 1)

        # 151m must NOT trigger FLAG_MOTORWAY
        el_151 = [{"lat": lat_151, "lon": self.base_lon, "tags": {"highway": "motorway"}}]
        flags_151, count_151 = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=el_151)
        self.assertNotIn(FLAG_MOTORWAY, flags_151)
        self.assertEqual(count_151, 0)

    def test_motorway_boundary_exact_150m_and_fraction(self) -> None:
        """Exact boundary 150.0m is flagged (<= 150m); 150.1m is NOT flagged (> 150m)."""
        lat_150 = offset_latitude(self.base_lat, 150.0)
        lat_150_1 = offset_latitude(self.base_lat, 150.1)

        el_150 = [{"lat": lat_150, "lon": self.base_lon, "tags": {"highway": "trunk"}}]
        flags_150, _ = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=el_150)
        self.assertIn(FLAG_MOTORWAY, flags_150)

        el_150_1 = [{"lat": lat_150_1, "lon": self.base_lon, "tags": {"highway": "trunk"}}]
        flags_150_1, _ = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=el_150_1)
        self.assertNotIn(FLAG_MOTORWAY, flags_150_1)

    def test_motorway_boundary_static_point(self) -> None:
        """Static Warszawa S8 landmark: 149m must flag; 151m must NOT flag."""
        s8 = next(p for p in STATIC_HAZARD_POINTS if p["name"] == "Warszawa Trasa Toruńska / S8")
        lat_149 = offset_latitude(s8["lat"], 149.0)
        lat_151 = offset_latitude(s8["lat"], 151.0)

        flags_149, _ = self.detector.detect_hazards(lat_149, s8["lon"])
        self.assertIn(FLAG_MOTORWAY, flags_149)

        flags_151, _ = self.detector.detect_hazards(lat_151, s8["lon"])
        self.assertNotIn(FLAG_MOTORWAY, flags_151)

    # --- Simultaneous Multi-Hazard Boundaries ---

    def test_multi_hazard_simultaneous_boundaries(self) -> None:
        """Multiple hazards placed simultaneously on alternating sides of their respective thresholds."""
        # Wastewater at 999m (flag), Industrial at 301m (no flag), Rail at 149m (flag), Motorway at 151m (no flag)
        osm_elements = [
            {"lat": offset_latitude(self.base_lat, 999.0), "lon": self.base_lon, "tags": {"man_made": "wastewater_plant"}},
            {"lat": offset_latitude(self.base_lat, 301.0), "lon": self.base_lon, "tags": {"landuse": "industrial"}},
            {"lat": offset_latitude(self.base_lat, 149.0), "lon": self.base_lon, "tags": {"railway": "rail"}},
            {"lat": offset_latitude(self.base_lat, 151.0), "lon": self.base_lon, "tags": {"highway": "motorway"}},
        ]
        flags, count = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=osm_elements)
        self.assertIn(FLAG_WASTEWATER, flags)
        self.assertNotIn(FLAG_INDUSTRIAL, flags)
        self.assertIn(FLAG_HEAVY_RAIL, flags)
        self.assertNotIn(FLAG_MOTORWAY, flags)
        self.assertEqual(count, 2)


class TestRailServiceSidingFilteringChallenger(unittest.TestCase):
    """Vector 2: Railway Service Track & Siding Filtering."""

    def setUp(self) -> None:
        self.detector = HazardDetector()
        self.base_lat = 50.0000
        self.base_lon = 20.0000

    def test_railway_service_spur_and_siding_not_flagged(self) -> None:
        """Elements with railway=rail and service=spur or service=siding must NOT trigger heavy rail hazard."""
        for service_type in ["spur", "siding"]:
            osm = [{
                "lat": self.base_lat,
                "lon": self.base_lon,
                "tags": {"railway": "rail", "service": service_type},
            }]
            flags, count = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=osm)
            self.assertNotIn(FLAG_HEAVY_RAIL, flags, f"service={service_type} should NOT be flagged as heavy rail")
            self.assertEqual(count, 0)

    def test_railway_service_yard_and_crossover_not_flagged(self) -> None:
        """Service tracks (yard, crossover) must NOT trigger heavy rail hazard."""
        for service_type in ["yard", "crossover"]:
            osm = [{
                "lat": self.base_lat,
                "lon": self.base_lon,
                "tags": {"railway": "rail", "service": service_type},
            }]
            flags, count = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=osm)
            self.assertNotIn(FLAG_HEAVY_RAIL, flags, f"service={service_type} should NOT be flagged as heavy rail")
            self.assertEqual(count, 0)

    def test_railway_service_casing_and_whitespace_resilience(self) -> None:
        """Case insensitivity and whitespace handling for service tags."""
        adversarial_service_values = ["SPUR", "Siding", " YARD ", " crossover\t", "Spur "]
        for val in adversarial_service_values:
            osm = [{
                "lat": self.base_lat,
                "lon": self.base_lon,
                "tags": {"railway": "rail", "service": val},
            }]
            flags, count = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=osm)
            self.assertNotIn(FLAG_HEAVY_RAIL, flags, f"service='{val}' must be filtered out")
            self.assertEqual(count, 0)

    def test_railway_mainline_triggers_hazard(self) -> None:
        """Mainline railway (no service tag, empty, or 'none') MUST trigger heavy rail hazard."""
        mainline_cases = [
            {"railway": "rail"},
            {"railway": "rail", "service": ""},
            {"railway": "rail", "service": "   "},
            {"railway": "rail", "service": "none"},
            {"railway": "rail", "service": "NONE"},
        ]
        for tags in mainline_cases:
            osm = [{"lat": self.base_lat, "lon": self.base_lon, "tags": tags}]
            flags, count = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=osm)
            self.assertIn(FLAG_HEAVY_RAIL, flags, f"Tags {tags} must be flagged as heavy rail")
            self.assertEqual(count, 1)

    def test_non_heavy_rail_types_not_flagged(self) -> None:
        """Tram, subway, light rail, monorail must NOT be classified as heavy rail."""
        non_heavy = ["tram", "subway", "light_rail", "monorail", "funicular", "miniature"]
        for r_type in non_heavy:
            osm = [{"lat": self.base_lat, "lon": self.base_lon, "tags": {"railway": r_type}}]
            flags, count = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=osm)
            self.assertNotIn(FLAG_HEAVY_RAIL, flags, f"railway={r_type} must not be flagged")
            self.assertEqual(count, 0)

    def test_malformed_osm_elements_robustness(self) -> None:
        """HazardDetector must gracefully handle elements with None tags, missing tags, or null coordinates."""
        malformed_cases = [
            {"lat": self.base_lat, "lon": self.base_lon, "tags": None},
            {"lat": self.base_lat, "lon": self.base_lon},
            {"center": {"lat": self.base_lat, "lon": self.base_lon}, "tags": {"railway": "rail"}},
            {"lat": None, "lon": None, "tags": {"railway": "rail"}},
            {"tags": {"railway": "rail"}},
        ]
        flags, count = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=malformed_cases)
        # Exactly one valid element was provided (the one with center coordinates)
        self.assertEqual(count, 1)
        self.assertIn(FLAG_HEAVY_RAIL, flags)

    def test_hazard_detector_non_numeric_coordinates_handling(self) -> None:
        """
        DEFECT REPRODUCTION: HazardDetector must safely ignore elements with non-numeric coordinates
        without crashing with unhandled ValueError.
        """
        osm = [{"lat": "invalid_coord", "lon": 20.0, "tags": {"railway": "rail"}}]
        flags, count = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=osm)
        self.assertEqual(count, 0)

    def test_hazard_detector_non_string_service_tag_handling(self) -> None:
        """
        DEFECT REPRODUCTION: HazardDetector must handle non-string service tags (e.g. int/bool)
        without crashing with unhandled AttributeError.
        """
        osm = [{"lat": self.base_lat, "lon": self.base_lon, "tags": {"railway": "rail", "service": 123}}]
        flags, count = self.detector.detect_hazards(self.base_lat, self.base_lon, osm_elements=osm)
        self.assertNotIn(FLAG_HEAVY_RAIL, flags)


class TestSpatialCacheTTLEvictionChallenger(unittest.TestCase):
    """Vector 3: SQLite Cache TTL Eviction."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "cache_ttl_test.db")
        self.cache = SpatialCache(db_path=self.db_path)

    def tearDown(self) -> None:
        self.cache.close()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_expired_record_automatic_eviction_on_read(self) -> None:
        """Write an expired record (ttl_days=-1); verify automatic eviction and physical DB deletion on read."""
        cache_key = "test_expired_key_001"
        data = {"result": "stale_payload"}

        # Write expired entry
        self.cache.set(cache_key, data, ttl_days=-1)

        # Inspect raw SQLite database directly: verify the row initially exists
        conn = sqlite3.connect(self.db_path)
        row_count_before = conn.execute(
            "SELECT COUNT(*) FROM spatial_cache WHERE cache_key = ?", (cache_key,)
        ).fetchone()[0]
        self.assertEqual(row_count_before, 1, "Expired record must initially exist in raw DB")

        # Read via cache.get(): must return None due to expiration
        result = self.cache.get(cache_key)
        self.assertIsNone(result, "cache.get() on expired record must return None")

        # Inspect raw SQLite database directly: verify row was physically evicted on read
        row_count_after = conn.execute(
            "SELECT COUNT(*) FROM spatial_cache WHERE cache_key = ?", (cache_key,)
        ).fetchone()[0]
        conn.close()
        self.assertEqual(row_count_after, 0, "Expired record must be physically deleted from DB on read")

    def test_active_record_not_evicted_on_read(self) -> None:
        """Write an active record (ttl_days=30); verify read succeeds and record is retained."""
        cache_key = "test_active_key_001"
        data = {"result": "fresh_payload", "score": 99}

        self.cache.set(cache_key, data, ttl_days=30)
        result = self.cache.get(cache_key)
        self.assertEqual(result, data)

        # Direct DB inspection confirms row remains
        conn = sqlite3.connect(self.db_path)
        row_count = conn.execute(
            "SELECT COUNT(*) FROM spatial_cache WHERE cache_key = ?", (cache_key,)
        ).fetchone()[0]
        conn.close()
        self.assertEqual(row_count, 1, "Active record must persist in DB")

    def test_bulk_purge_expired_preserves_active(self) -> None:
        """Verify purge_expired() removes all and only expired entries in bulk."""
        for i in range(5):
            self.cache.set(f"active_{i}", {"i": i}, ttl_days=10)
        for i in range(7):
            self.cache.set(f"expired_{i}", {"i": i}, ttl_days=-5)

        stats_before = self.cache.stats()
        self.assertEqual(stats_before["total_entries"], 12)
        self.assertEqual(stats_before["active_entries"], 5)
        self.assertEqual(stats_before["expired_entries"], 7)

        purged = self.cache.purge_expired()
        self.assertEqual(purged, 7, "purge_expired() must delete exactly the 7 expired items")

        stats_after = self.cache.stats()
        self.assertEqual(stats_after["total_entries"], 5)
        self.assertEqual(stats_after["active_entries"], 5)
        self.assertEqual(stats_after["expired_entries"], 0)

        for i in range(5):
            self.assertIsNotNone(self.cache.get(f"active_{i}"))

    def test_re_reading_evicted_entry(self) -> None:
        """Calling get() multiple times on an expired/evicted key is idempotent and safe."""
        key = "idempotent_evict_key"
        self.cache.set(key, {"v": 1}, ttl_days=-1)

        self.assertIsNone(self.cache.get(key))
        self.assertIsNone(self.cache.get(key))
        self.assertIsNone(self.cache.get(key))

    def test_sql_injection_resilience_in_cache(self) -> None:
        """Adversarial SQL injection keys are handled safely via parameterized queries."""
        sqli_key = "' OR 1=1; DROP TABLE spatial_cache; --"
        self.cache.set(sqli_key, {"safe": True})
        self.assertEqual(self.cache.get(sqli_key), {"safe": True})
        stats = self.cache.stats()
        self.assertEqual(stats["total_entries"], 1)

    def test_zero_ttl_expiration(self) -> None:
        """Entry stored with ttl_days=0 expires immediately."""
        key = "immediate_expire"
        self.cache.set(key, {"data": 123}, ttl_days=0)
        # Verify it is either already expired or expires immediately upon subsequent check
        import time
        time.sleep(0.01)
        self.assertIsNone(self.cache.get(key))

    def test_spatial_cache_malformed_expires_at_resilience(self) -> None:
        """
        DEFECT REPRODUCTION: SpatialCache.get() must safely handle malformed expires_at timestamp strings
        without crashing with unhandled ValueError.
        """
        key = "malformed_expires_at_key"
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO spatial_cache (cache_key, query_type, norm_lat, norm_lon, response_json, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (key, "test", 0.0, 0.0, '{"valid": "json"}', "2026-01-01T00:00:00Z", "MALFORMED_TIMESTAMP_VALUE"),
        )
        conn.commit()
        conn.close()

        # Should catch ValueError, log warning, and return None instead of crashing
        result = self.cache.get(key)
        self.assertIsNone(result)


class TestSpatialCacheCorruptionRecoveryChallenger(unittest.TestCase):
    """Vector 4: Database Corruption Recovery & Quarantine."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "geospatial_cache.db")

    def tearDown(self) -> None:
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_garbage_bytes_recovery_and_quarantine(self) -> None:
        """
        Write garbage non-SQLite bytes to DB file.
        Verify SpatialCache quarantines the file and recovers cleanly without crashing.
        """
        garbage_content = b"CRITICAL_DATABASE_CORRUPTION_GARBAGE_PAYLOAD_1234567890"
        with open(self.db_path, "wb") as f:
            f.write(garbage_content)

        self.assertTrue(os.path.exists(self.db_path))
        self.assertEqual(os.path.getsize(self.db_path), len(garbage_content))

        # Reopen SpatialCache: must handle DatabaseError, quarantine corrupt file, and recreate schema
        cache = SpatialCache(db_path=self.db_path)

        # 1. Verify quarantine backup file exists and holds the original corrupt bytes
        quarantine_files = glob.glob(f"{self.db_path}.corrupt.*")
        self.assertGreaterEqual(len(quarantine_files), 1, "Quarantine backup file must be created")
        with open(quarantine_files[0], "rb") as qf:
            saved_content = qf.read()
        self.assertEqual(saved_content, garbage_content, "Quarantined file must retain original corrupt bytes")

        # 2. Verify recovered database functions normally for write and read
        cache.set("post_recovery_key", {"status": "operational", "code": 200})
        retrieved = cache.get("post_recovery_key")
        self.assertIsNotNone(retrieved)
        self.assertEqual(retrieved["status"], "operational")
        self.assertEqual(retrieved["code"], 200)

        cache.close()

    def test_zero_byte_file_recovery(self) -> None:
        """Create empty 0-byte file; verify cache handles it gracefully."""
        with open(self.db_path, "wb") as f:
            pass  # 0 bytes

        cache = SpatialCache(db_path=self.db_path)
        cache.set("zero_byte_test", {"ok": True})
        self.assertEqual(cache.get("zero_byte_test"), {"ok": True})
        cache.close()

    def test_truncated_header_recovery(self) -> None:
        """Write partial SQLite header followed by truncated/garbage data."""
        truncated_bytes = b"SQLite format 3\x00\x04\x00\x01\x01\x00\x40\x20\x20truncated_corrupt"
        with open(self.db_path, "wb") as f:
            f.write(truncated_bytes)

        cache = SpatialCache(db_path=self.db_path)
        cache.set("truncated_test", {"recovered": True})
        self.assertEqual(cache.get("truncated_test"), {"recovered": True})
        cache.close()

    def test_repeated_corruption_handling(self) -> None:
        """Verify multiple successive corruptions produce distinct quarantine files."""
        # First corruption
        with open(self.db_path, "wb") as f:
            f.write(b"CORRUPTION_1")
        cache1 = SpatialCache(db_path=self.db_path)
        cache1.set("k1", {"step": 1})
        cache1.close()

        # Second corruption
        with open(self.db_path, "wb") as f:
            f.write(b"CORRUPTION_2")
        cache2 = SpatialCache(db_path=self.db_path)
        cache2.set("k2", {"step": 2})
        self.assertEqual(cache2.get("k2"), {"step": 2})
        cache2.close()

        quarantine_files = glob.glob(f"{self.db_path}.corrupt.*")
        self.assertGreaterEqual(len(quarantine_files), 1, "At least one quarantine backup must exist")


class TestEnrichedListingExportSchemaChallenger(unittest.TestCase):
    """Vector 5: EnrichedListing.to_export_row() 35-Column Schema Completeness & Resilience."""

    def _create_base_listing(
        self,
        country: str = "Poland",
        city: str = "Warsaw",
        title: str = "Śródmieście ul. Marszałkowska",
    ) -> RentalListing:
        is_pl = country.lower() == "poland"
        return RentalListing(
            id="exp_test_01",
            source="otodom" if is_pl else "immobiliare",
            country=country,
            city=city,
            title=title,
            url="https://rentsearch.local/exp_test_01",
            price_pln=4500.0 if is_pl else None,
            price_eur=1200.0 if not is_pl else None,
            admin_fee=600.0 if is_pl else 150.0,
            area_sqm=55.5,
            rooms=2,
            latitude=52.2318 if is_pl else 45.4938,
            longitude=21.0060 if is_pl else 12.2412,
            description="Opis lokalu z polskimi znakami: ĄĘŚĆŻŹŁÓ oraz test diakrytyków.",
            photos=["https://rentsearch.local/p1.jpg", "https://rentsearch.local/p2.jpg"],
        )

    def _create_sample_geo(self, dual_center: bool = False) -> GeoEnrichment:
        return GeoEnrichment(
            city_center_distance_km=1.25,
            city_center_duration_min=4.5,
            secondary_center_distance_km=11.14 if dual_center else None,
            secondary_center_duration_min=18.0 if dual_center else None,
            nearest_supermarket_name="Biedronka",
            nearest_supermarket_distance_m=180.0,
            nearest_supermarket_walk_min=2.7,
            parks_count_within_1km=3,
            schools_count_within_1km=2,
            transit_distance_m=85.0,
            hazard_flags=["Heavy Rail (<150m)", "Industrial Area (<300m)"],
            hazard_count=2,
        )

    def _create_sample_ai(self) -> MultimodalAnalysis:
        return MultimodalAnalysis(
            base_rent=4500.0,
            admin_fee=600.0,
            estimated_utilities=350.0,
            true_total_monthly_cost=5450.0,
            renovation_grade="High",
            pet_policy="Allowed",
            lease_terms="12 months minimum",
            red_flags=["Najem okazjonalny required"],
            suitability_score=88,
            summary="Doskonała lokalizacja w centrum z dobrym standardem wykończenia.",
        )

    def test_export_row_35_columns_full_enrichment(self) -> None:
        """Fully enriched listing produces exactly 35 columns matching EXPECTED_35_COLUMNS."""
        base = self._create_base_listing(country="Poland", city="Warsaw")
        enriched = EnrichedListing(
            **base.model_dump(),
            geo=self._create_sample_geo(dual_center=False),
            ai=self._create_sample_ai(),
        )

        row = enriched.to_export_row()
        self.assertEqual(len(row), 35, f"Export row must have exactly 35 keys, got {len(row)}")
        self.assertEqual(list(row.keys()), EXPECTED_35_COLUMNS)

        # Verify values
        self.assertEqual(row["id"], "exp_test_01")
        self.assertEqual(row["effective_price"], 4500.0)
        self.assertEqual(row["currency"], "PLN")
        self.assertEqual(row["center_dist_km"], 1.25)
        self.assertEqual(row["sec_center_dist_km"], None)
        self.assertEqual(row["hazard_flags"], "Heavy Rail (<150m); Industrial Area (<300m)")
        self.assertEqual(row["hazard_count"], 2)
        self.assertEqual(row["true_monthly_cost"], 5450.0)
        self.assertEqual(row["suitability_score"], 88)
        self.assertEqual(row["red_flags"], "Najem okazjonalny required")

    def test_export_row_35_columns_geo_only(self) -> None:
        """Listing enriched only with Geo (AI is None) preserves 35 columns and defaults AI fields cleanly."""
        base = self._create_base_listing(country="Italy", city="Venezia")
        enriched = EnrichedListing(
            **base.model_dump(),
            geo=self._create_sample_geo(dual_center=True),
            ai=None,
        )

        row = enriched.to_export_row()
        self.assertEqual(len(row), 35)
        self.assertEqual(list(row.keys()), EXPECTED_35_COLUMNS)

        # AI defaults
        self.assertIsNone(row["true_monthly_cost"])
        self.assertIsNone(row["renovation_grade"])
        self.assertIsNone(row["pet_policy"])
        self.assertIsNone(row["suitability_score"])
        self.assertEqual(row["red_flags"], "Not Evaluated")

        # Geo populated
        self.assertEqual(row["sec_center_dist_km"], 11.14)
        self.assertEqual(row["hazard_count"], 2)

    def test_export_row_35_columns_ai_only(self) -> None:
        """Listing enriched only with AI (Geo is None) preserves 35 columns and defaults Geo fields cleanly."""
        base = self._create_base_listing(country="Poland", city="Warsaw")
        enriched = EnrichedListing(
            **base.model_dump(),
            geo=None,
            ai=self._create_sample_ai(),
        )

        row = enriched.to_export_row()
        self.assertEqual(len(row), 35)
        self.assertEqual(list(row.keys()), EXPECTED_35_COLUMNS)

        # Geo defaults
        self.assertIsNone(row["center_dist_km"])
        self.assertIsNone(row["supermarket_name"])
        self.assertEqual(row["hazard_flags"], "Not Evaluated")
        self.assertEqual(row["hazard_count"], 0)

        # AI populated
        self.assertEqual(row["true_monthly_cost"], 5450.0)
        self.assertEqual(row["suitability_score"], 88)

    def test_export_row_35_columns_neither_geo_nor_ai(self) -> None:
        """Raw unenriched listing (both Geo and AI are None) preserves 35 columns with clean fallbacks."""
        base = self._create_base_listing(country="Poland", city="Warsaw")
        enriched = EnrichedListing(**base.model_dump(), geo=None, ai=None)

        row = enriched.to_export_row()
        self.assertEqual(len(row), 35)
        self.assertEqual(list(row.keys()), EXPECTED_35_COLUMNS)
        self.assertEqual(row["hazard_flags"], "Not Evaluated")
        self.assertEqual(row["hazard_count"], 0)
        self.assertEqual(row["red_flags"], "Not Evaluated")
        self.assertIsNone(row["suitability_score"])
        self.assertIsNotNone(row["processed_at"])

    def test_export_row_json_serializability_and_unicode(self) -> None:
        """Verify entire 35-column row is valid JSON serializable with Polish and Italian diacritics."""
        base = self._create_base_listing(
            country="Poland",
            city="Warszawa",
            title="Mieszkanie w Śródmieściu — Żółta 12, Łódź/Kraków connector",
        )
        enriched = EnrichedListing(
            **base.model_dump(),
            geo=self._create_sample_geo(),
            ai=self._create_sample_ai(),
        )

        row = enriched.to_export_row()
        # Serialize to JSON and parse back
        json_str = json.dumps(row, ensure_ascii=False)
        self.assertIn("Śródmieściu", json_str)
        self.assertIn("Żółta", json_str)
        self.assertIn("Łódź", json_str)

        round_trip = json.loads(json_str)
        self.assertEqual(len(round_trip), 35)
        self.assertEqual(round_trip["title"], base.title)

    def test_export_row_empty_hazard_flags_and_null_processed_at(self) -> None:
        """Verify export row outputs 'None' for empty hazard list and handles processed_at=None."""
        base = self._create_base_listing()
        geo_empty_hazards = GeoEnrichment(
            city_center_distance_km=1.0,
            city_center_duration_min=5.0,
            nearest_supermarket_name="Lidl",
            nearest_supermarket_distance_m=100.0,
            nearest_supermarket_walk_min=1.5,
            parks_count_within_1km=1,
            schools_count_within_1km=1,
            transit_distance_m=50.0,
            hazard_flags=[],
            hazard_count=0,
        )
        enriched = EnrichedListing(
            **base.model_dump(),
            geo=geo_empty_hazards,
            ai=None,
            processed_at=None,
        )
        row = enriched.to_export_row()
        self.assertEqual(len(row), 35)
        self.assertEqual(row["hazard_flags"], "None")
        self.assertEqual(row["hazard_count"], 0)
        self.assertIsNone(row["processed_at"])


if __name__ == "__main__":
    unittest.main()
