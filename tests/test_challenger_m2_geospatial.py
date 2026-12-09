"""
Empirical Adversarial Test Suite for Milestone 2 (Challenger M2.1).
Stress-tests OSRM client, Overpass client, GeoUtils kinematics, and SpatialCache.
Focuses on:
1. Adversarial coordinates: zero coordinates (0.0, 0.0), antipodal coordinates, poles, bounds.
2. Network failure resilience: timeouts, HTTP 429 rate limits, HTTP 500/502/503/504 errors, malformed payloads.
3. Multi-threaded high concurrency access to SpatialCache and GeoEnricher facade.
4. Boundary and hazard screening robustness.
"""

from __future__ import annotations

import concurrent.futures
import json
import math
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import requests

from src.models.listing import RentalListing, GeoEnrichment
from src.enrichment.geo_utils import (
    EARTH_RADIUS_M,
    WARSAW_PKIN,
    MESTRE_FERRETTO,
    VENICE_PIAZZALE_ROMA,
    haversine_distance,
    haversine_distance_m,
    format_osrm_coords,
    calculate_walking_metrics,
    extract_element_coordinates,
    clean_brand_name,
)
from src.enrichment.osrm_client import OSRMClient, RouteResult, CityCommute
from src.enrichment.overpass_client import (
    OverpassClient,
    OverpassError,
    SupermarketInfo,
    OverpassAmenitiesResult,
)
from src.enrichment.spatial_cache import (
    SpatialCache,
    build_cache_key,
    build_route_cache_key,
    normalize_coordinates,
)
from src.enrichment.geo_enricher import (
    GeoEnricher,
    HazardDetector,
    FLAG_WASTEWATER,
    FLAG_INDUSTRIAL,
    FLAG_HEAVY_RAIL,
    FLAG_MOTORWAY,
)


class TestAdversarialCoordinates(unittest.TestCase):
    """Empirical challenge of coordinate calculations under edge and extreme values."""

    def test_null_island_zero_coordinates_haversine(self):
        """Zero coordinates (0.0, 0.0) must not cause divide-by-zero, NaN, or errors."""
        # 1. Self distance
        dist_self = haversine_distance(0.0, 0.0, 0.0, 0.0)
        self.assertEqual(dist_self, 0.0)
        self.assertFalse(math.isnan(dist_self))

        # 2. Distance from Null Island to Warsaw PKiN
        dist_wa = haversine_distance(0.0, 0.0, WARSAW_PKIN[0], WARSAW_PKIN[1])
        # Warsaw is ~52 deg North, 21 deg East -> ~6,000 km
        self.assertGreater(dist_wa, 5800000.0)
        self.assertLess(dist_wa, 6200000.0)
        self.assertFalse(math.isnan(dist_wa))

        # 3. Distance from Null Island to Venice
        dist_ve = haversine_distance(0.0, 0.0, MESTRE_FERRETTO[0], MESTRE_FERRETTO[1])
        self.assertGreater(dist_ve, 5000000.0)
        self.assertLess(dist_ve, 5500000.0)

    def test_null_island_osrm_formatting(self):
        """format_osrm_coords must output strict {lon},{lat} with 6 decimals for (0.0, 0.0)."""
        formatted = format_osrm_coords(0.0, 0.0)
        self.assertEqual(formatted, "0.000000,0.000000")

    def test_null_island_osrm_routing_fallback(self):
        """OSRM client routing from or to (0.0, 0.0) must produce valid RouteResult."""
        client = OSRMClient()
        route = client.fallback_haversine_route(0.0, 0.0, WARSAW_PKIN[0], WARSAW_PKIN[1])
        self.assertIsInstance(route, RouteResult)
        self.assertTrue(route.success)
        self.assertGreater(route.distance_km, 7000.0)  # ~6,000km * 1.30 circuity
        self.assertGreater(route.duration_min, 10000.0)
        self.assertEqual(route.source, "haversine_fallback")

    def test_null_island_exact_match(self):
        """Routing from (0.0, 0.0) to (0.0, 0.0) must return exact match with 0 distance."""
        client = OSRMClient()
        route = client.route(0.0, 0.0, 0.0, 0.0)
        self.assertEqual(route.distance_km, 0.0)
        self.assertEqual(route.duration_min, 0.0)
        self.assertEqual(route.source, "exact_match")

    def test_antipodal_coordinates_numerical_stability(self):
        """Antipodal points must calculate without math domain error in sqrt(1.0 - a)."""
        antipodal_pairs = [
            # (lat1, lon1, lat2, lon2, description)
            (0.0, 0.0, 0.0, 180.0, "Equatorial Null Island vs 180E"),
            (0.0, 0.0, 0.0, -180.0, "Equatorial Null Island vs 180W"),
            (90.0, 0.0, -90.0, 0.0, "North Pole vs South Pole"),
            (45.0, 10.0, -45.0, -170.0, "Northern vs Southern Hemisphere antipodes"),
            (-33.8688, 151.2093, 33.8688, -28.7907, "Sydney vs North Atlantic antipode"),
            (52.2318, 21.0060, -52.2318, -158.9940, "Warsaw vs Pacific antipode"),
        ]

        expected_antipodal_dist = math.pi * EARTH_RADIUS_M  # ~20,015,087 m

        for lat1, lon1, lat2, lon2, desc in antipodal_pairs:
            with self.subTest(pair=desc):
                dist = haversine_distance(lat1, lon1, lat2, lon2)
                self.assertFalse(math.isnan(dist), f"Distance is NaN for {desc}")
                # Half-circumference of earth is ~20,015 km; allow +/- 100 meters
                self.assertAlmostEqual(dist, expected_antipodal_dist, delta=100.0)

    def test_antipodal_osrm_fallback_route(self):
        """OSRM fallback routing over antipodal distance must produce valid RouteResult."""
        client = OSRMClient()
        route = client.fallback_haversine_route(45.0, 10.0, -45.0, -170.0, profile="driving")
        self.assertTrue(route.success)
        # 20,015 km * 1.30 circuity = ~26,020 km
        self.assertGreater(route.distance_km, 25000.0)
        self.assertLess(route.distance_km, 27000.0)

    def test_boundary_coordinate_validation(self):
        """format_osrm_coords must accept exact boundary values and reject out-of-bounds."""
        valid_bounds = [
            (90.0, 180.0, "180.000000,90.000000"),
            (-90.0, -180.0, "-180.000000,-90.000000"),
            (90.0, -180.0, "-180.000000,90.000000"),
            (-90.0, 180.0, "180.000000,-90.000000"),
            (0.0, 0.0, "0.000000,0.000000"),
        ]
        for lat, lon, expected in valid_bounds:
            self.assertEqual(format_osrm_coords(lat, lon), expected)

        invalid_coordinates = [
            (90.000001, 0.0),
            (-90.000001, 0.0),
            (0.0, 180.000001),
            (0.0, -180.000001),
            (float("nan"), 0.0),
            (0.0, float("nan")),
            (float("inf"), 0.0),
            (0.0, float("-inf")),
        ]
        for lat, lon in invalid_coordinates:
            with self.subTest(lat=lat, lon=lon):
                with self.assertRaises(ValueError):
                    format_osrm_coords(lat, lon)

    def test_micro_distances(self):
        """Sub-meter coordinate differences should calculate accurate distances without negative values."""
        lat1, lon1 = 52.231800, 21.006000
        lat2, lon2 = 52.231801, 21.006001  # approx 10cm offset
        dist = haversine_distance(lat1, lon1, lat2, lon2)
        self.assertGreater(dist, 0.0)
        self.assertLess(dist, 1.0)

        walk_m, walk_min = calculate_walking_metrics(dist)
        self.assertGreater(walk_m, 0.0)
        self.assertGreaterEqual(walk_min, 0.0)

    def test_null_island_overpass_synthetic_amenities(self):
        """Overpass client mock/synthetic fallback for (0.0, 0.0) must produce valid result."""
        client = OverpassClient(mock_mode=True)
        amenities = client.get_amenities(0.0, 0.0, "poland")
        self.assertIsInstance(amenities, OverpassAmenitiesResult)
        self.assertIsNotNone(amenities.nearest_supermarket)
        self.assertGreater(amenities.nearest_supermarket.walking_distance_m, 0.0)
        self.assertGreater(amenities.nearest_supermarket.walking_time_min, 0.0)
        self.assertGreaterEqual(amenities.parks_count_within_1km, 0)
        self.assertGreaterEqual(amenities.schools_count_within_1km, 0)
        self.assertGreater(amenities.transit_distance_m, 0.0)

    def test_null_island_geo_enricher_full_pipeline(self):
        """GeoEnricher must enrich a listing located at (0.0, 0.0) cleanly."""
        temp_dir = tempfile.mkdtemp()
        db_path = os.path.join(temp_dir, "test_null_island.db")
        try:
            cache = SpatialCache(db_path=db_path)
            enricher = GeoEnricher(cache=cache, offline_mode=True)
            listing = RentalListing(
                id="null_island_01",
                source="sample",
                country="Poland",
                city="Warsaw",
                title="Null Island Test Property",
                url="https://example.com/null_island",
                price_pln=2500.0,
                area_sqm=50.0,
                rooms=2,
                latitude=0.0,
                longitude=0.0,
                description="Test rental at 0, 0",
                photos=["https://example.com/p1.jpg"],
            )
            geo = enricher.enrich_listing(listing)
            self.assertIsInstance(geo, GeoEnrichment)
            self.assertGreater(geo.city_center_distance_km, 7000.0)
            self.assertGreater(geo.city_center_duration_min, 10000.0)
            self.assertIsNotNone(geo.nearest_supermarket_name)
            self.assertGreater(geo.nearest_supermarket_distance_m, 0.0)
            self.assertIsInstance(geo.hazard_flags, list)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


class TestNetworkFaultsAndFallbacks(unittest.TestCase):
    """Empirical challenge of network resilience: timeouts, HTTP 429, 500, 502, 504, bad payloads."""

    def test_osrm_simulated_connection_timeout(self):
        """OSRM client must retry on ConnectTimeout and fall back to Haversine route."""
        client = OSRMClient(timeout_sec=0.1, max_retries=2)
        with patch.object(client.session, "get", side_effect=requests.exceptions.ConnectTimeout("Connection timed out")):
            route = client.route(52.23, 21.01, 52.25, 21.05)
            self.assertIsInstance(route, RouteResult)
            self.assertTrue(route.success)
            self.assertEqual(route.source, "haversine_fallback")
            self.assertGreater(route.distance_km, 0.0)
            self.assertGreater(route.duration_min, 0.0)

    def test_osrm_simulated_read_timeout(self):
        """OSRM client must handle ReadTimeout and fall back cleanly."""
        client = OSRMClient(timeout_sec=0.1, max_retries=1)
        with patch.object(client.session, "get", side_effect=requests.exceptions.ReadTimeout("Read timed out")):
            route = client.route(45.49, 12.24, 45.44, 12.32)
            self.assertEqual(route.source, "haversine_fallback")
            self.assertTrue(route.success)

    def test_osrm_http_429_rate_limit(self):
        """OSRM client encountering HTTP 429 must not raise exception and must fallback to Haversine."""
        client = OSRMClient(max_retries=1)
        mock_resp = MagicMock()
        mock_resp.status_code = 429
        mock_resp.text = "Too Many Requests"

        with patch.object(client.session, "get", return_value=mock_resp):
            route = client.route(52.23, 21.01, 52.25, 21.05)
            self.assertEqual(route.source, "haversine_fallback")
            self.assertTrue(route.success)

    def test_osrm_http_500_502_504_gateway_errors(self):
        """OSRM client encountering 500, 502, 503, 504 status codes must gracefully fallback."""
        client = OSRMClient(max_retries=1)
        for code in [500, 502, 503, 504]:
            with self.subTest(status_code=code):
                mock_resp = MagicMock()
                mock_resp.status_code = code
                mock_resp.text = f"Server Error {code}"

                with patch.object(client.session, "get", return_value=mock_resp):
                    route = client.route(52.23, 21.01, 52.25, 21.05)
                    self.assertEqual(route.source, "haversine_fallback")
                    self.assertTrue(route.success)

    def test_osrm_malformed_html_instead_of_json(self):
        """OSRM client receiving HTML error page with 200 OK must fall back to Haversine."""
        client = OSRMClient(max_retries=1)
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.side_effect = json.JSONDecodeError("Expecting value", "<html>error</html>", 0)

        with patch.object(client.session, "get", return_value=mock_resp):
            route = client.route(52.23, 21.01, 52.25, 21.05)
            self.assertEqual(route.source, "haversine_fallback")
            self.assertTrue(route.success)

    def test_osrm_no_route_payload(self):
        """OSRM client receiving NoRoute response must fall back to Haversine."""
        client = OSRMClient(max_retries=1)
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"code": "NoRoute", "routes": []}

        with patch.object(client.session, "get", return_value=mock_resp):
            route = client.route(52.23, 21.01, 52.25, 21.05)
            self.assertEqual(route.source, "haversine_fallback")
            self.assertTrue(route.success)

    def test_overpass_mirror_rotation_on_429_and_502(self):
        """Overpass client must fail over from mirror 1 (429) and mirror 2 (502) to mirror 3 (200)."""
        client = OverpassClient(
            mirrors=["http://m1.local", "http://m2.local", "http://m3.local"],
            timeout=1.0,
            mock_mode=False,
            min_delay_seconds=0.0,
        )

        resp_429 = MagicMock()
        resp_429.status_code = 429

        resp_502 = MagicMock()
        resp_502.status_code = 502

        resp_200 = MagicMock()
        resp_200.status_code = 200
        resp_200.json.return_value = {
            "elements": [
                {
                    "type": "node",
                    "id": 101,
                    "lat": 52.2325,
                    "lon": 21.0115,
                    "tags": {"shop": "supermarket", "name": "Biedronka"},
                }
            ]
        }

        with patch("requests.post", side_effect=[resp_429, resp_502, resp_200]) as mock_post:
            data = client.query("[out:json];")
            self.assertIn("elements", data)
            self.assertEqual(len(data["elements"]), 1)
            self.assertEqual(mock_post.call_count, 3)

    def test_overpass_total_network_failure_fallback_to_mock(self):
        """When all Overpass mirrors fail (500/timeout), get_amenities must fall back to hermetic mock."""
        client = OverpassClient(
            mirrors=["http://m1.local", "http://m2.local"],
            timeout=0.1,
            mock_mode=False,
            min_delay_seconds=0.0,
        )

        with patch("requests.post", side_effect=requests.exceptions.ConnectTimeout("Mirror dead")):
            amenities = client.get_amenities(52.2325, 21.0115, "poland")
            self.assertIsInstance(amenities, OverpassAmenitiesResult)
            self.assertIsNotNone(amenities.nearest_supermarket)
            # Sample fixture matches 52.2325, 21.0115 -> Biedronka (Chmielna)
            self.assertIn("Biedronka", amenities.nearest_supermarket.name)
            self.assertGreater(amenities.parks_count_within_1km, 0)
            self.assertGreater(amenities.schools_count_within_1km, 0)
            self.assertGreater(amenities.transit_distance_m, 0.0)

    def test_overpass_query_all_mirrors_exhausted_raises_overpass_error(self):
        """Raw client.query() must raise OverpassError when all mirrors fail, allowing callers to handle it."""
        client = OverpassClient(
            mirrors=["http://m1.local"],
            timeout=0.1,
            mock_mode=False,
            min_delay_seconds=0.0,
        )

        with patch("requests.post", side_effect=requests.exceptions.ConnectionError("Down")):
            with self.assertRaises(OverpassError):
                client.query("[out:json];")

    def test_overpass_malformed_elements_handling(self):
        """Overpass element parser must safely skip corrupt/malformed elements without throwing."""
        client = OverpassClient(mock_mode=False)
        malformed_elements = [
            {},  # completely empty
            {"type": "node"},  # no tags, no coords
            {"type": "node", "lat": 52.23, "lon": 21.01},  # coords, no tags
            {"type": "node", "lat": 52.23, "lon": 21.01, "tags": None},  # tags is None
            {"type": "way", "tags": {"shop": "supermarket"}},  # shop with no center and no coords
            {"type": "node", "lat": 52.23, "lon": 21.01, "tags": {"shop": "supermarket", "name": "   "}},  # empty whitespace name
            {"type": "node", "lat": 52.23, "lon": 21.01, "tags": {"shop": "supermarket", "brand": None}},  # brand is None
            {"type": "node", "lat": 52.23, "lon": 21.01, "tags": {"leisure": "park", "name": None}},  # park with None name
            {"type": "node", "lat": 52.23, "lon": 21.01, "tags": {"amenity": "school", "name": None}},  # school with None name
            {"type": "node", "lat": "invalid_lat", "lon": 21.01, "tags": {"shop": "supermarket"}},  # invalid lat
        ]

        result = client._parse_amenities_elements(52.23, 21.01, "poland", malformed_elements)
        self.assertIsInstance(result, OverpassAmenitiesResult)
        self.assertIsNotNone(result.nearest_supermarket)
        self.assertGreater(result.nearest_supermarket.walking_distance_m, 0.0)

    def test_geo_utils_malformed_inputs(self):
        """extract_element_coordinates and clean_brand_name must not crash on malformed/null inputs."""
        # clean_brand_name
        self.assertEqual(clean_brand_name({}), "Supermarket")
        self.assertEqual(clean_brand_name({"tags": None}), "Supermarket")
        self.assertEqual(clean_brand_name({"tags": {"name": None}}), "Supermarket")
        self.assertEqual(clean_brand_name({"tags": {"name": 123}}), "123")
        self.assertEqual(clean_brand_name({"tags": {"name": "  Lidl  "}}), "Lidl")

        # extract_element_coordinates
        self.assertIsNone(extract_element_coordinates({}))
        self.assertIsNone(extract_element_coordinates({"lat": None, "lon": 21.0}))
        self.assertIsNone(extract_element_coordinates({"lat": "invalid", "lon": 21.0}))
        self.assertIsNone(extract_element_coordinates({"center": None}))
        self.assertIsNone(extract_element_coordinates({"center": {"lat": None, "lon": 21.0}}))
        self.assertIsNone(extract_element_coordinates({"center": {"lat": "abc", "lon": 21.0}}))


class TestSpatialCacheConcurrencyAndIntegrity(unittest.TestCase):
    """Empirical multi-threaded concurrency and stress testing for SpatialCache and GeoEnricher."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "concurrency_test.db")
        self.cache = SpatialCache(db_path=self.db_path)

    def tearDown(self):
        self.cache.close()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_high_concurrency_multi_threaded_rw(self):
        """20 concurrent threads performing 1000 total mixed operations must not corrupt DB or deadlock."""
        num_threads = 20
        ops_per_thread = 50
        errors: list[Exception] = []

        def worker_task(thread_id: int):
            try:
                for i in range(ops_per_thread):
                    key = f"thread_{thread_id}_key_{i % 10}"
                    data = {"val": i, "thread": thread_id, "timestamp": time.time()}

                    # 1. Write
                    self.cache.set(key, data, query_type="stress", lat=52.0 + (i * 0.001), lon=21.0 + (i * 0.001))

                    # 2. Read
                    val = self.cache.get(key)
                    if val is not None:
                        assert isinstance(val, dict)

                    # 3. Occasional delete or stats
                    if i % 15 == 0:
                        self.cache.stats()
                    elif i % 25 == 0:
                        self.cache.delete(key)
            except Exception as e:
                errors.append(e)

        with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as executor:
            futures = [executor.submit(worker_task, tid) for tid in range(num_threads)]
            concurrent.futures.wait(futures)

        self.assertEqual(len(errors), 0, f"Thread errors occurred: {errors}")

        # Check SQLite integrity
        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("PRAGMA integrity_check;")
        row = cur.fetchone()
        conn.close()
        self.assertEqual(row[0], "ok", f"Integrity check failed: {row[0]}")

    def test_concurrent_geo_enricher_batch(self):
        """Concurrent GeoEnricher.enrich_listing execution from 10 threads must complete safely."""
        enricher = GeoEnricher(cache=self.cache, offline_mode=True)
        num_listings = 60
        errors: list[Exception] = []
        enriched_results: list[GeoEnrichment] = []
        results_lock = threading.Lock()

        sample_coords = [
            (52.2318, 21.0060, "Poland", "Warsaw"),
            (52.2085, 21.0182, "Poland", "Warsaw"),
            (45.4938, 12.2412, "Italy", "Venezia"),
            (45.4380, 12.3189, "Italy", "Venezia"),
            (52.2500, 21.0300, "Poland", "Warsaw"),
            (45.4800, 12.2300, "Italy", "Mestre"),
        ]

        def enrich_task(idx: int):
            try:
                lat, lon, country, city = sample_coords[idx % len(sample_coords)]
                listing = RentalListing(
                    id=f"concurrent_{idx}",
                    source="sample",
                    country=country,
                    city=city,
                    title=f"Concurrent Listing #{idx}",
                    url=f"https://example.com/item/{idx}",
                    price_pln=3000.0 if country == "Poland" else None,
                    price_eur=1200.0 if country == "Italy" else None,
                    area_sqm=45.0,
                    rooms=2,
                    latitude=lat,
                    longitude=lon,
                    description="Concurrent stress test property",
                    photos=["https://example.com/photo.jpg"],
                )
                geo = enricher.enrich_listing(listing)
                with results_lock:
                    enriched_results.append(geo)
            except Exception as e:
                with results_lock:
                    errors.append(e)

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            futures = [executor.submit(enrich_task, i) for i in range(num_listings)]
            concurrent.futures.wait(futures)

        self.assertEqual(len(errors), 0, f"Enrichment errors occurred: {errors}")
        self.assertEqual(len(enriched_results), num_listings)

        # Check that cache actually stored and reduced redundant queries
        stats = self.cache.stats()
        self.assertGreater(stats["total_entries"], 0)
        self.assertLessEqual(stats["total_entries"], len(sample_coords))

    def test_corrupt_database_quarantine_recovery(self):
        """If SQLite DB is corrupt or partially overwritten, SpatialCache must quarantine and recover."""
        self.cache.close()

        # Overwrite DB with garbage bytes
        with open(self.db_path, "wb") as f:
            f.write(b"GARBAGE_NOT_A_SQLITE_DATABASE_1234567890\x00\xFF\xAA")

        # Open fresh SpatialCache on same path
        recovered_cache = SpatialCache(db_path=self.db_path)
        try:
            # Set and get should now work seamlessly on the newly recovered schema
            recovered_cache.set("recovered_key", {"status": "alive"}, lat=52.23, lon=21.01)
            val = recovered_cache.get("recovered_key")
            self.assertEqual(val, {"status": "alive"})

            # Check that quarantine file was created
            corrupt_files = [f for f in os.listdir(self.temp_dir) if "corrupt" in f]
            self.assertGreaterEqual(len(corrupt_files), 1, "Quarantine file was not created!")
        finally:
            recovered_cache.close()

    def test_ttl_expiration_and_purge_race(self):
        """Concurrent reading of expired items while purge_expired is running."""
        # Insert 10 expired keys and 10 valid keys
        for i in range(10):
            self.cache.set(f"expired_{i}", {"val": i}, ttl_days=-1)
            self.cache.set(f"valid_{i}", {"val": i}, ttl_days=30)

        errors: list[Exception] = []

        def reader_task():
            try:
                for i in range(10):
                    val_exp = self.cache.get(f"expired_{i}")
                    # Expired entry should return None
                    assert val_exp is None
                    val_val = self.cache.get(f"valid_{i}")
                    assert val_val is not None
            except Exception as e:
                errors.append(e)

        def purger_task():
            try:
                for _ in range(5):
                    self.cache.purge_expired()
                    time.sleep(0.01)
            except Exception as e:
                errors.append(e)

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
            f1 = [executor.submit(reader_task) for _ in range(4)]
            f2 = [executor.submit(purger_task) for _ in range(2)]
            concurrent.futures.wait(f1 + f2)

        self.assertEqual(len(errors), 0, f"Errors during purge/read race: {errors}")


class TestHazardDetectorBoundaries(unittest.TestCase):
    """Empirical challenge of environmental hazard detector exact boundary thresholds and filters."""

    def test_exact_threshold_boundary_detection(self):
        """Test exact boundary points: slightly inside vs slightly outside threshold."""
        detector = HazardDetector()
        # Reference point: Czajka wastewater plant (52.3537, 20.9608)
        c_lat, c_lon = 52.3537, 20.9608

        # 1. Coordinate inside wastewater threshold (< 1000m)
        # 1 deg latitude = ~111,000m. 0.005 deg = ~555m
        inside_lat = c_lat + 0.005
        flags, count = detector.detect_hazards(inside_lat, c_lon)
        self.assertIn(FLAG_WASTEWATER, flags)
        self.assertGreaterEqual(count, 1)

        # 2. Coordinate well outside wastewater threshold (> 1000m)
        # 0.05 deg latitude = ~5,550m
        outside_lat = c_lat + 0.05
        flags_out, _ = detector.detect_hazards(outside_lat, c_lon)
        self.assertNotIn(FLAG_WASTEWATER, flags_out)

    def test_railway_service_track_exclusion(self):
        """Mainline rail must trigger hazard, but spur/siding/yard service tracks must be excluded."""
        # Mainline rail
        mainline_elem = {"railway": "rail"}
        self.assertEqual(HazardDetector.classify_osm_element(mainline_elem), "railway")

        # Explicit main / regular
        mainline_none = {"railway": "rail", "service": "none"}
        self.assertEqual(HazardDetector.classify_osm_element(mainline_none), "railway")

        # Excluded service tracks
        for s_type in ["yard", "spur", "siding", "crossover"]:
            with self.subTest(service=s_type):
                service_elem = {"railway": "rail", "service": s_type}
                self.assertIsNone(
                    HazardDetector.classify_osm_element(service_elem),
                    f"Service track {s_type} should not be classified as railway hazard",
                )


if __name__ == "__main__":
    unittest.main()
