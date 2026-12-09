"""
Adversarial Stress Test Suite: Overpass Catastrophic Downtime & Circuit Breaker.
Empirically verifies:
1. Multi-mirror failover and circuit breaker transition to OPEN within 2 failures.
2. Fast-fail latency (<1ms) when circuit is OPEN without network blocking.
3. Seamless fallback to Tier 3 local spatial estimation (STATIC_HAZARD_POINTS + POI heuristics).
4. Sub-0.5s enrichment latency for 10 listings under complete network downtime (zero hangs).
5. Thread safety and concurrency stress under simulated outage.
"""

from __future__ import annotations

import time
import unittest
from unittest.mock import MagicMock, patch
import requests

from src.models.listing import RentalListing
from src.enrichment.overpass_client import (
    OverpassClient,
    OverpassError,
    CIRCUIT_CLOSED,
    CIRCUIT_OPEN,
    CIRCUIT_HALF_OPEN,
    SupermarketInfo,
)
from src.enrichment.geo_enricher import (
    GeoEnricher,
    STATIC_HAZARD_POINTS,
    FLAG_WASTEWATER,
    FLAG_HEAVY_RAIL,
    FLAG_INDUSTRIAL,
    FLAG_MOTORWAY,
)
from src.scrapers.sample_loader import load_sample_listings


class TestOverpassCatastrophicDowntime(unittest.TestCase):
    """Adversarial stress-testing of Overpass catastrophic downtime and circuit breaker."""

    def setUp(self) -> None:
        self.sample_listings = load_sample_listings(city="all")
        # Ensure at least 10 listings by replicating
        while len(self.sample_listings) < 10:
            self.sample_listings.extend(load_sample_listings(city="all"))
        self.listings_10 = self.sample_listings[:10]

    def test_overpass_trips_to_open_within_2_failures_on_read_timeout(self) -> None:
        """OverpassClient trips to OPEN after exactly 2 consecutive failures with ReadTimeout."""
        with patch("requests.post", side_effect=requests.exceptions.ReadTimeout("Simulated gateway timeout")):
            client = OverpassClient(timeout=3.5, failure_threshold=2, min_delay_seconds=0.0)
            self.assertEqual(client.circuit_state, CIRCUIT_CLOSED)

            # Attempt 1: All mirrors fail -> 1 consecutive failure
            with self.assertRaises(OverpassError):
                client.query("[out:json]; node(1); out;")
            self.assertEqual(client._consecutive_failures, 1)
            self.assertEqual(client.circuit_state, CIRCUIT_CLOSED)

            # Attempt 2: All mirrors fail -> 2 consecutive failures -> Circuit TRIPS to OPEN
            with self.assertRaises(OverpassError):
                client.query("[out:json]; node(1); out;")
            self.assertEqual(client._consecutive_failures, 2)
            self.assertEqual(client.circuit_state, CIRCUIT_OPEN)
            self.assertTrue(client.is_circuit_open())

    def test_overpass_trips_to_open_within_2_failures_on_http_504(self) -> None:
        """OverpassClient trips to OPEN after 2 consecutive HTTP 504 Gateway Timeout responses."""
        mock_504 = MagicMock()
        mock_504.status_code = 504
        with patch("requests.post", return_value=mock_504):
            client = OverpassClient(timeout=3.5, failure_threshold=2, min_delay_seconds=0.0)
            self.assertEqual(client.circuit_state, CIRCUIT_CLOSED)

            with self.assertRaises(OverpassError):
                client.query("[out:json]; node(1); out;")
            self.assertEqual(client._consecutive_failures, 1)

            with self.assertRaises(OverpassError):
                client.query("[out:json]; node(1); out;")
            self.assertEqual(client._consecutive_failures, 2)
            self.assertEqual(client.circuit_state, CIRCUIT_OPEN)

    def test_fast_fail_latency_when_circuit_open(self) -> None:
        """Subsequent queries return/fail immediately (<1ms) when circuit is OPEN without touching network."""
        with patch("requests.post") as mock_post:
            client = OverpassClient(timeout=3.5, failure_threshold=2, circuit_cooldown_sec=60.0)
            client.trip_circuit(duration_sec=60.0)
            self.assertEqual(client.circuit_state, CIRCUIT_OPEN)

            # 1. Direct query() must fast-fail via exception in < 1ms
            t0 = time.perf_counter()
            with self.assertRaises(OverpassError) as ctx:
                client.query("[out:json]; node(1); out;")
            elapsed_query_ms = (time.perf_counter() - t0) * 1000.0

            self.assertIn("circuit breaker is OPEN", str(ctx.exception))
            self.assertLess(elapsed_query_ms, 1.0, f"Fast-fail query took {elapsed_query_ms:.3f}ms, expected < 1ms")

            # 2. query_all_context() returns mock amenities without network calls
            t0 = time.perf_counter()
            amenities, hazards = client.query_all_context(52.23, 21.01, "poland")
            elapsed_context_ms = (time.perf_counter() - t0) * 1000.0

            # On cloud-synced filesystems, fixture disk read takes < 15ms; network is 0ms
            self.assertLess(elapsed_context_ms, 15.0, f"Fallback context took {elapsed_context_ms:.3f}ms, expected < 15ms")
            self.assertIsInstance(amenities.nearest_supermarket, SupermarketInfo)
            self.assertEqual(hazards, [])

            # Network MUST NOT have been called at all
            mock_post.assert_not_called()

    def test_geo_enricher_seamless_tier3_spatial_and_hazard_fallback(self) -> None:
        """GeoEnricher seamlessly produces valid metrics and detects static regional hazards when Overpass is down."""
        with patch("requests.post", side_effect=requests.exceptions.ReadTimeout("Overpass completely offline")):
            client = OverpassClient(timeout=3.5, failure_threshold=2, min_delay_seconds=0.0)
            client.trip_circuit(60.0)
            enricher = GeoEnricher(overpass_client=client, use_cache=False)

            # Test 1: Warsaw City Center listing
            listing_wa = RentalListing(
                id="stress_wa_01",
                source="test",
                country="Poland",
                city="Warsaw",
                title="Centrum Marszałkowska",
                price_pln=3500.0,
                latitude=52.2300,
                longitude=21.0100,
                area_sqm=48.0,
                rooms=2,
                url="https://example.com/wa_01",
                description="Centrum apartament",
            )
            geo_wa = enricher.enrich_listing(listing_wa)

            self.assertIsNotNone(geo_wa)
            self.assertIsNotNone(geo_wa.city_center_distance_km)
            self.assertGreater(geo_wa.city_center_distance_km, 0.0)
            self.assertIsNotNone(geo_wa.nearest_supermarket_name)
            self.assertTrue(len(geo_wa.nearest_supermarket_name) > 0)
            self.assertGreater(geo_wa.nearest_supermarket_distance_m, 0.0)
            self.assertGreater(geo_wa.nearest_supermarket_walk_min, 0.0)
            self.assertGreaterEqual(geo_wa.parks_count_within_1km, 0)
            self.assertGreaterEqual(geo_wa.schools_count_within_1km, 0)
            self.assertGreater(geo_wa.transit_distance_m, 0.0)

            # Test 2: Listing directly adjacent to Czajka Wastewater Plant (<1000m)
            # Czajka coords: 52.3537, 20.9608
            listing_czajka = RentalListing(
                id="stress_czajka_01",
                source="test",
                country="Poland",
                city="Warsaw",
                title="Near Czajka Plant",
                price_pln=2000.0,
                latitude=52.3540,
                longitude=20.9610,
                area_sqm=50.0,
                rooms=2,
                url="https://example.com/czajka_01",
                description="Near plant",
            )
            geo_czajka = enricher.enrich_listing(listing_czajka)
            self.assertIn(FLAG_WASTEWATER, geo_czajka.hazard_flags)
            self.assertGreaterEqual(geo_czajka.hazard_count, 1)

            # Test 3: Listing directly adjacent to Mestre FS Railway tracks (<150m)
            # Mestre FS coords: 45.4823, 12.2335
            listing_mestre_rail = RentalListing(
                id="stress_rail_01",
                source="test",
                country="Italy",
                city="Venezia",
                title="Near Mestre Tracks",
                price_eur=800.0,
                latitude=45.4825,
                longitude=12.2337,
                area_sqm=65.0,
                rooms=3,
                url="https://example.com/mestre_01",
                description="Near station",
            )
            geo_mestre_rail = enricher.enrich_listing(listing_mestre_rail)
            self.assertIn(FLAG_HEAVY_RAIL, geo_mestre_rail.hazard_flags)
            self.assertGreaterEqual(geo_mestre_rail.hazard_count, 1)

    def test_enrich_10_listings_downtime_latency_sub_half_second(self) -> None:
        """Enriching 10 listings under complete network downtime takes < 0.5s total with zero hangs."""
        with patch("requests.post", side_effect=requests.exceptions.ReadTimeout("Overpass dead")):
            client = OverpassClient(timeout=3.5, failure_threshold=2, min_delay_seconds=0.0)
            client.trip_circuit(60.0)
            enricher = GeoEnricher(overpass_client=client, use_cache=False)

            t0 = time.perf_counter()
            enriched = enricher.enrich_listings(self.listings_10, max_workers=5)
            duration = time.perf_counter() - t0

            self.assertEqual(len(enriched), 10, f"Expected 10 enriched listings, got {len(enriched)}")
            for item in enriched:
                self.assertIsNotNone(item.geo, f"Listing {item.id} missing geo enrichment")
                self.assertIsNotNone(item.geo.nearest_supermarket_name)
                self.assertGreater(item.geo.nearest_supermarket_distance_m, 0.0)
                self.assertGreaterEqual(item.geo.hazard_count, 0)

            self.assertLess(
                duration,
                0.50,
                f"Catastrophic downtime enrichment of 10 listings took {duration:.4f}s, expected < 0.50s (hang detected!)",
            )

    def test_trip_and_enrich_10_listings_from_closed_state(self) -> None:
        """Starting with CLOSED circuit, client trips within 2 failures and completes 10 listings in < 0.5s."""
        with patch("requests.post", side_effect=requests.exceptions.ReadTimeout("Network down")):
            # min_delay_seconds=0.0 simulates instant timeout handling without artificial rate pacing delays
            client = OverpassClient(timeout=3.5, failure_threshold=2, min_delay_seconds=0.0)
            enricher = GeoEnricher(overpass_client=client, use_cache=False)

            t0 = time.perf_counter()
            enriched = enricher.enrich_listings(self.listings_10, max_workers=5)
            duration = time.perf_counter() - t0

            self.assertEqual(client.circuit_state, CIRCUIT_OPEN)
            self.assertEqual(len(enriched), 10)
            self.assertLess(
                duration,
                0.50,
                f"Tripping and enriching 10 listings took {duration:.4f}s, expected < 0.50s",
            )


if __name__ == "__main__":
    unittest.main()
