"""
Unit test suite for RentSearch geospatial enrichment, hazard detection, and spatial cache.
Hermetic, offline-capable, and verifies zero-network fallback execution.
"""

import os
import shutil
import tempfile
import threading
import unittest
from datetime import datetime, timezone, timedelta
from typing import Any, Dict

from src.enrichment.geo_enricher import (
    FLAG_HEAVY_RAIL,
    FLAG_INDUSTRIAL,
    FLAG_MOTORWAY,
    FLAG_WASTEWATER,
    GeoEnricher,
    HazardDetector,
    haversine_distance_m,
)
from src.enrichment.spatial_cache import (
    SpatialCache,
    build_cache_key,
    build_route_cache_key,
    normalize_coordinates,
)
from src.models.listing import GeoEnrichment, RentalListing


class TestSpatialCache(unittest.TestCase):
    """Test suite for persistent SQLite spatial cache."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test_cache.db")
        self.cache = SpatialCache(db_path=self.db_path, default_ttl_days=30)

    def tearDown(self) -> None:
        self.cache.close()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_cache_set_and_get(self) -> None:
        key = build_cache_key("test", 52.2318, 21.0060)
        payload = {"distance_km": 1.25, "name": "Test Place"}

        self.cache.set(key, payload, query_type="test", lat=52.2318, lon=21.0060)
        retrieved = self.cache.get(key)

        self.assertIsNotNone(retrieved)
        self.assertEqual(retrieved["distance_km"], 1.25)
        self.assertEqual(retrieved["name"], "Test Place")

    def test_cache_miss_returns_none(self) -> None:
        retrieved = self.cache.get("non_existent_key_12345")
        self.assertIsNone(retrieved)

    def test_coordinate_normalization_deduplication(self) -> None:
        # Two points separated by ~4 meters (differing at 5th decimal place)
        lat1, lon1 = 52.23181, 21.00601
        lat2, lon2 = 52.23184, 21.00604

        norm1 = normalize_coordinates(lat1, lon1, precision=4)
        norm2 = normalize_coordinates(lat2, lon2, precision=4)
        self.assertEqual(norm1, norm2)

        key1 = build_cache_key("amenities", lat1, lon1)
        key2 = build_cache_key("amenities", lat2, lon2)
        self.assertEqual(key1, key2)

        self.cache.set(key1, {"supermarket": "Biedronka"}, lat=lat1, lon=lon1)
        hit = self.cache.get(key2)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["supermarket"], "Biedronka")

    def test_route_cache_key_generation(self) -> None:
        key1 = build_route_cache_key(52.23181, 21.00601, 52.20851, 21.01821)
        key2 = build_route_cache_key(52.23184, 21.00604, 52.20854, 21.01824)
        self.assertEqual(key1, key2)

    def test_cache_ttl_expiration(self) -> None:
        key = "expiring_key"
        # Set with negative TTL so it is already expired
        self.cache.set(key, {"value": "expired"}, ttl_days=-1)

        result = self.cache.get(key)
        self.assertIsNone(result)

    def test_purge_expired_entries(self) -> None:
        self.cache.set("active_1", {"v": 1}, ttl_days=10)
        self.cache.set("expired_1", {"v": 2}, ttl_days=-2)
        self.cache.set("expired_2", {"v": 3}, ttl_days=-5)

        purged_count = self.cache.purge_expired()
        self.assertEqual(purged_count, 2)
        self.assertIsNotNone(self.cache.get("active_1"))
        self.assertIsNone(self.cache.get("expired_1"))

    def test_concurrent_access_thread_safety(self) -> None:
        num_threads = 6
        items_per_thread = 15
        errors = []

        def worker(thread_id: int):
            try:
                for i in range(items_per_thread):
                    lat = 52.20 + (thread_id * 0.01) + (i * 0.0001)
                    lon = 21.00 + (thread_id * 0.01) + (i * 0.0001)
                    k = build_cache_key("thread", lat, lon)
                    self.cache.set(k, {"val": f"{thread_id}_{i}"}, lat=lat, lon=lon)
                    fetched = self.cache.get(k)
                    if not fetched or fetched["val"] != f"{thread_id}_{i}":
                        errors.append(f"Mismatch at {thread_id}_{i}")
            except Exception as e:
                errors.append(str(e))

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(errors), 0, f"Thread errors encountered: {errors}")

    def test_corrupt_database_recovery(self) -> None:
        self.cache.close()
        # Overwrite SQLite file with invalid non-SQLite garbage bytes
        with open(self.db_path, "wb") as f:
            f.write(b"NOT_A_VALID_SQLITE_DATABASE_HEADER_GARBAGE_BYTES")

        # Reopen cache: should quarantine corrupted file and recreate fresh DB
        recovered_cache = SpatialCache(db_path=self.db_path)
        recovered_cache.set("fresh_key", {"status": "ok"})
        self.assertEqual(recovered_cache.get("fresh_key"), {"status": "ok"})
        recovered_cache.close()

    def test_in_memory_cache(self) -> None:
        mem_cache = SpatialCache(db_path=":memory:")
        mem_cache.set("k1", {"foo": "bar"})
        self.assertEqual(mem_cache.get("k1"), {"foo": "bar"})
        mem_cache.close()


class TestHazardDetection(unittest.TestCase):
    """Test suite for environmental hazard detection algorithms and thresholds."""

    def setUp(self) -> None:
        self.detector = HazardDetector()

    def test_wastewater_detection_within_1000m(self) -> None:
        # 250m away from Czajka wastewater plant in Warsaw
        lat, lon = 52.3520, 20.9610
        flags, count = self.detector.detect_hazards(lat, lon)
        self.assertIn(FLAG_WASTEWATER, flags)
        self.assertGreaterEqual(count, 1)

    def test_wastewater_detection_beyond_1000m(self) -> None:
        # 1600m away from Czajka
        lat, lon = 52.3400, 20.9610
        flags, count = self.detector.detect_hazards(lat, lon)
        self.assertNotIn(FLAG_WASTEWATER, flags)

    def test_industrial_detection_within_300m(self) -> None:
        # ~100m away from Porto Marghera petrochemical zone in Venice
        lat, lon = 45.4460, 12.2360
        flags, count = self.detector.detect_hazards(lat, lon)
        self.assertIn(FLAG_INDUSTRIAL, flags)
        self.assertGreaterEqual(count, 1)

    def test_industrial_detection_beyond_300m(self) -> None:
        # ~700m away from Porto Marghera
        lat, lon = 45.4520, 12.2460
        flags, count = self.detector.detect_hazards(lat, lon)
        self.assertNotIn(FLAG_INDUSTRIAL, flags)

    def test_railway_detection_within_150m(self) -> None:
        # ~60m away from Warszawa Centralna mainline rail tracks
        lat, lon = 52.2285, 21.0020
        flags, count = self.detector.detect_hazards(lat, lon)
        self.assertIn(FLAG_HEAVY_RAIL, flags)

    def test_railway_service_track_filtering(self) -> None:
        # OSM element with railway=rail but service=yard/spur must be ignored
        osm_elements = [
            {
                "lat": 52.2100,
                "lon": 21.0200,
                "tags": {"railway": "rail", "service": "yard"},
            },
            {
                "lat": 52.2100,
                "lon": 21.0200,
                "tags": {"railway": "rail", "service": "spur"},
            },
        ]
        flags, count = self.detector.detect_hazards(52.2100, 21.0200, osm_elements=osm_elements)
        self.assertNotIn(FLAG_HEAVY_RAIL, flags)

    def test_motorway_detection_within_150m(self) -> None:
        # ~70m away from Warsaw Expressway S8 (Trasa Toruńska)
        lat, lon = 52.2895, 20.9760
        flags, count = self.detector.detect_hazards(lat, lon)
        self.assertIn(FLAG_MOTORWAY, flags)

    def test_motorway_classification_tags(self) -> None:
        # Verify trunk and motorway links are classified as motorway
        self.assertEqual(HazardDetector.classify_osm_element({"highway": "motorway"}), "motorway")
        self.assertEqual(HazardDetector.classify_osm_element({"highway": "trunk"}), "motorway")
        self.assertEqual(HazardDetector.classify_osm_element({"highway": "motorway_link"}), "motorway")
        self.assertIsNone(HazardDetector.classify_osm_element({"highway": "residential"}))

    def test_clean_residential_area_no_hazards(self) -> None:
        # Quiet residential Stary Mokotów (Warsaw)
        lat, lon = 52.2085, 21.0182
        flags, count = self.detector.detect_hazards(lat, lon)
        self.assertEqual(flags, [])
        self.assertEqual(count, 0)

    def test_hazard_deduplication(self) -> None:
        # If multiple rail segments are within 150m, exactly one unique flag is output
        osm_elements = [
            {"lat": 52.2288, "lon": 21.0028, "tags": {"railway": "rail"}},
            {"lat": 52.2289, "lon": 21.0029, "tags": {"railway": "rail"}},
            {"lat": 52.2287, "lon": 21.0027, "tags": {"railway": "rail"}},
        ]
        flags, count = self.detector.detect_hazards(52.2288, 21.0028, osm_elements=osm_elements)
        self.assertEqual(flags.count(FLAG_HEAVY_RAIL), 1)
        self.assertEqual(count, 1)


class TestGeoEnricherFacade(unittest.TestCase):
    """Test suite for unified GeoEnricher facade."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.mkdtemp()
        self.cache_db = os.path.join(self.temp_dir, "enricher_test.db")
        self.cache = SpatialCache(db_path=self.cache_db)
        self.enricher = GeoEnricher(cache=self.cache, offline_mode=True)

    def tearDown(self) -> None:
        self.cache.close()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _create_sample_listing(
        self,
        country: str = "Poland",
        city: str = "Warsaw",
        lat: float = 52.2325,
        lon: float = 21.0115,
    ) -> RentalListing:
        return RentalListing(
            id="test_01",
            source="sample",
            country=country,
            city=city,
            title="Test Listing Title",
            url="https://rentsearch.local/test_01",
            price_pln=3500.0 if country.lower() == "poland" else None,
            price_eur=800.0 if country.lower() == "italy" else None,
            area_sqm=45.0,
            rooms=2,
            latitude=lat,
            longitude=lon,
            description="Test property description",
            photos=["https://rentsearch.local/photo.jpg"],
        )

    def test_enrich_listing_warsaw_pkin_commute(self) -> None:
        listing = self._create_sample_listing(country="Poland", city="Warsaw", lat=52.2325, lon=21.0115)
        geo = self.enricher.enrich_listing(listing)

        self.assertIsInstance(geo, GeoEnrichment)
        self.assertGreater(geo.city_center_distance_km, 0.0)
        self.assertGreater(geo.city_center_duration_min, 0.0)
        # Warsaw listings have no secondary center
        self.assertIsNone(geo.secondary_center_distance_km)
        self.assertIsNone(geo.secondary_center_duration_min)
        self.assertIn("Biedronka", geo.nearest_supermarket_name)
        self.assertGreater(geo.nearest_supermarket_walk_min, 0.0)

    def test_enrich_listing_venice_dual_centers(self) -> None:
        listing = self._create_sample_listing(country="Italy", city="Venezia", lat=45.4920, lon=12.2405)
        geo = self.enricher.enrich_listing(listing)

        self.assertIsInstance(geo, GeoEnrichment)
        # Primary center: Mestre Piazza Ferretto
        self.assertGreater(geo.city_center_distance_km, 0.0)
        self.assertGreater(geo.city_center_duration_min, 0.0)
        # Secondary center: Piazzale Roma (Venice entrance)
        self.assertIsNotNone(geo.secondary_center_distance_km)
        self.assertIsNotNone(geo.secondary_center_duration_min)
        self.assertGreater(geo.secondary_center_distance_km, 5.0)

    def test_enrich_listing_caching_behavior(self) -> None:
        listing1 = self._create_sample_listing(lat=52.23251, lon=21.01151)
        listing2 = self._create_sample_listing(lat=52.23254, lon=21.01154)

        geo1 = self.enricher.enrich_listing(listing1)
        # Verify stored in cache
        stats = self.cache.stats()
        self.assertEqual(stats["active_entries"], 1)

        # Second listing within ~4 meters must hit the cache
        geo2 = self.enricher.enrich_listing(listing2)
        self.assertEqual(geo1.city_center_distance_km, geo2.city_center_distance_km)
        self.assertEqual(geo1.nearest_supermarket_name, geo2.nearest_supermarket_name)

    def test_enrich_listings_batch(self) -> None:
        listings = [
            self._create_sample_listing(country="Poland", city="Warsaw", lat=52.2325, lon=21.0115),
            self._create_sample_listing(country="Italy", city="Venezia", lat=45.4920, lon=12.2405),
        ]
        enriched = self.enricher.enrich_listings(listings)
        self.assertEqual(len(enriched), 2)
        self.assertIsNotNone(enriched[0].geo)
        self.assertIsNotNone(enriched[1].geo)

        # Verify export row flattening matches 35 columns
        row = enriched[0].to_export_row()
        self.assertEqual(len(row), 35)
        self.assertIsNotNone(row["center_dist_km"])
        self.assertIsNotNone(row["supermarket_name"])

    def test_haversine_formula_accuracy(self) -> None:
        # Distance between PKiN (52.2318, 21.0060) and Warsaw Centralna (52.2288, 21.0028)
        # Verified map straight-line distance is ~395 meters
        dist = haversine_distance_m(52.2318, 21.0060, 52.2288, 21.0028)
        self.assertAlmostEqual(dist, 395.0, delta=25.0)

    def test_offline_fallback_zero_network_requirement(self) -> None:
        # Completely isolated enricher with no clients must succeed cleanly
        offline_enricher = GeoEnricher(cache=SpatialCache(db_path=":memory:"), offline_mode=True)
        listing = self._create_sample_listing()
        geo = offline_enricher.enrich_listing(listing)

        self.assertIsNotNone(geo)
        self.assertGreater(geo.city_center_duration_min, 0.0)
        self.assertGreater(geo.transit_distance_m, 0.0)
        self.assertIsInstance(geo.hazard_flags, list)

    def test_tier3_deterministic_spatial_estimation_hazards(self) -> None:
        """Verify Tier 3 local spatial estimation detects static ground-truth hazards with zero network."""
        offline_enricher = GeoEnricher(cache=SpatialCache(db_path=":memory:"), offline_mode=True)

        # 1. Warsaw Czajka wastewater (< 1000m)
        listing_czajka = self._create_sample_listing(
            country="Poland", city="Warsaw", lat=52.3530, lon=20.9610
        )
        geo_czajka = offline_enricher.enrich_listing(listing_czajka)
        self.assertIn(FLAG_WASTEWATER, geo_czajka.hazard_flags)
        self.assertGreaterEqual(geo_czajka.hazard_count, 1)

        # 2. Venice Porto Marghera industrial (< 300m)
        listing_marghera = self._create_sample_listing(
            country="Italy", city="Venezia", lat=45.4460, lon=12.2360
        )
        geo_marghera = offline_enricher.enrich_listing(listing_marghera)
        self.assertIn(FLAG_INDUSTRIAL, geo_marghera.hazard_flags)

        # 3. Warszawa Centralna railway (< 150m)
        listing_rail = self._create_sample_listing(
            country="Poland", city="Warsaw", lat=52.2285, lon=21.0025
        )
        geo_rail = offline_enricher.enrich_listing(listing_rail)
        self.assertIn(FLAG_HEAVY_RAIL, geo_rail.hazard_flags)

        # 4. Warsaw S8 expressway (< 150m)
        listing_s8 = self._create_sample_listing(
            country="Poland", city="Warsaw", lat=52.2892, lon=20.9755
        )
        geo_s8 = offline_enricher.enrich_listing(listing_s8)
        self.assertIn(FLAG_MOTORWAY, geo_s8.hazard_flags)

    def test_enrich_listings_parallel_execution(self) -> None:
        """Verify enrich_listings executes concurrently across workers and preserves order."""
        import time
        listings = [
            self._create_sample_listing(
                country="Poland",
                city="Warsaw",
                lat=52.2300 + (i * 0.005),
                lon=21.0000 + (i * 0.005),
            )
            for i in range(10)
        ]
        start_time = time.monotonic()
        enriched = self.enricher.enrich_listings(listings, max_workers=5)
        duration = time.monotonic() - start_time

        self.assertEqual(len(enriched), 10)
        # Order must be preserved
        for i, item in enumerate(enriched):
            self.assertEqual(item.id, f"test_01")
            self.assertIsNotNone(item.geo)
            self.assertAlmostEqual(item.latitude, 52.2300 + (i * 0.005), places=4)
        # 10 offline listings should enrich in under 0.25 seconds
        self.assertLess(duration, 0.25)

    def test_consolidated_single_pass_query_integration(self) -> None:
        """Verify enrich_listing calls query_all_context exactly once on overpass client."""
        from unittest.mock import MagicMock
        from src.enrichment.overpass_client import OverpassAmenitiesResult, SupermarketInfo

        mock_overpass = MagicMock()
        mock_amenities = OverpassAmenitiesResult(
            nearest_supermarket=SupermarketInfo(
                name="Biedronka SinglePass",
                straight_distance_m=120.0,
                walking_distance_m=144.0,
                walking_time_min=1.8,
                latitude=52.2320,
                longitude=21.0110,
            ),
            parks_count_within_1km=4,
            schools_count_within_1km=5,
            transit_distance_m=90.0,
            total_elements=10,
        )
        mock_hazards = [
            {"lat": 52.2320, "lon": 21.0110, "tags": {"railway": "rail"}}
        ]
        mock_overpass.query_all_context.return_value = (mock_amenities, mock_hazards)

        custom_enricher = GeoEnricher(
            cache=SpatialCache(db_path=":memory:"),
            overpass_client=mock_overpass,
            offline_mode=False,
        )
        listing = self._create_sample_listing()
        geo = custom_enricher.enrich_listing(listing)

        self.assertEqual(mock_overpass.query_all_context.call_count, 1)
        self.assertEqual(geo.nearest_supermarket_name, "Biedronka SinglePass")
        self.assertEqual(geo.parks_count_within_1km, 4)
        self.assertEqual(geo.schools_count_within_1km, 5)
        self.assertEqual(geo.transit_distance_m, 90.0)
        self.assertIn(FLAG_HEAVY_RAIL, geo.hazard_flags)


if __name__ == "__main__":
    unittest.main()
