"""
Unit Test Suite: Deduplication Engine (src/deduplication/deduplicator.py)
Tests multi-tier deduplication (Composite ID, Canonical URL, SHA-256 Content Fingerprint),
atomic persistence, recovery from corruption, boundary edge cases, and thread safety.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from src.deduplication.deduplicator import (
    DeduplicationEngine,
    compute_content_fingerprint,
    make_composite_id,
    normalize_url,
)
from src.models.listing import RentalListing


class TestDeduplicator(unittest.TestCase):
    """Test suite for DeduplicationEngine."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.mkdtemp()
        self.storage_file = os.path.join(self.temp_dir, "seen_listings.json")
        self.engine = DeduplicationEngine(storage_path=self.storage_file)

        self.sample_pl_1 = {
            "id": "1001",
            "source": "otodom",
            "country": "Poland",
            "city": "Warsaw",
            "title": "Apartament Śródmieście",
            "url": "https://www.otodom.pl/pl/oferta/apartament-1001?utm_source=fb&utm_medium=cpc#gallery",
            "price_pln": 4000.0,
            "area_sqm": 50.0,
            "rooms": 2,
            "latitude": 52.2319,
            "longitude": 21.0067,
            "description": "Opis mieszkania",
            "photos": [],
        }

        self.sample_pl_syndicated = {
            "id": "olx_9999",
            "source": "olx",
            "country": "Poland",
            "city": "Warszawa",  # Synonym of Warsaw
            "title": "To samo mieszkanie na OLX",
            "url": "https://www.olx.pl/d/oferta/inna-oferta-9999.html",
            "price_pln": 4000.0,
            "area_sqm": 50.0,
            "rooms": 2,
            "latitude": 52.2319,
            "longitude": 21.0067,
            "description": "Ogłoszenie agencyjne",
            "photos": [],
        }

    def tearDown(self) -> None:
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_tier1_composite_id_match(self) -> None:
        """Test exact duplicate matching on Composite ID (Tier 1)."""
        listing = RentalListing(**self.sample_pl_1)
        self.assertFalse(self.engine.is_seen(listing))

        self.engine.mark_seen(listing)
        self.assertTrue(self.engine.is_seen(listing))

        reason = self.engine.get_duplicate_reason(listing)
        self.assertIsNotNone(reason)
        self.assertIn("Tier 1", reason)
        self.assertIn("otodom:1001", reason)

    def test_tier2_canonical_url_tracking_strip(self) -> None:
        """Test URL normalization and duplicate matching on Canonical URL (Tier 2)."""
        listing_1 = RentalListing(**self.sample_pl_1)
        self.engine.mark_seen(listing_1)

        # Different listing ID on same portal, but identical canonical URL (different tracking query)
        alt_data = dict(self.sample_pl_1)
        alt_data["id"] = "1002_different_id"
        alt_data["url"] = "https://www.otodom.pl/pl/oferta/apartament-1001?utm_campaign=winter&fbclid=XYZ123#description"
        alt_data["latitude"] = 52.2500  # Different coords so Tier 3 doesn't match
        alt_listing = RentalListing(**alt_data)

        self.assertTrue(self.engine.is_seen(alt_listing))
        reason = self.engine.get_duplicate_reason(alt_listing)
        self.assertIsNotNone(reason)
        self.assertIn("Tier 2", reason)

    def test_tier3_content_fingerprint_cross_portal(self) -> None:
        """Test cross-portal syndicate matching on SHA-256 content fingerprint (Tier 3)."""
        otodom_listing = RentalListing(**self.sample_pl_1)
        self.engine.mark_seen(otodom_listing)

        # Same apartment syndicated on OLX with different ID, different URL, but matching location and price
        olx_listing = RentalListing(**self.sample_pl_syndicated)

        self.assertTrue(self.engine.is_seen(olx_listing))
        reason = self.engine.get_duplicate_reason(olx_listing)
        self.assertIsNotNone(reason)
        self.assertIn("Tier 3", reason)

    def test_filter_new_batch_and_intra_batch(self) -> None:
        """Test batch filtering and intra-batch duplicate rejection."""
        listing_1 = RentalListing(**self.sample_pl_1)
        self.engine.mark_seen(listing_1)

        new_item = dict(self.sample_pl_1)
        new_item["id"] = "unique_item_2"
        new_item["url"] = "https://www.otodom.pl/pl/oferta/item2"
        new_item["latitude"] = 52.2000
        listing_2 = RentalListing(**new_item)

        # Create duplicate of listing_2 in the same batch
        listing_2_duplicate = RentalListing(**new_item)

        batch = [listing_1, listing_2, listing_2_duplicate]
        filtered = self.engine.filter_new(batch, auto_mark=True)

        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0].id, "unique_item_2")
        self.assertTrue(self.engine.is_seen(listing_2))

    def test_persistence_atomic_save_and_reload(self) -> None:
        """Test atomic file saving and reloading in a fresh engine instance."""
        listing = RentalListing(**self.sample_pl_1)
        self.engine.mark_seen(listing)
        self.engine.save()

        self.assertTrue(os.path.exists(self.storage_file))

        # Fresh engine instance loading the file
        new_engine = DeduplicationEngine(storage_path=self.storage_file)
        self.assertEqual(len(new_engine), 1)
        self.assertTrue(new_engine.is_seen(listing))

        stats = new_engine.get_stats()
        self.assertEqual(stats["total_seen"], 1)
        self.assertEqual(stats["canonical_urls_count"], 1)
        self.assertEqual(stats["content_hashes_count"], 1)

    def test_boundary_zero_coordinates_no_false_positive(self) -> None:
        """Test that zero coordinates skip Tier 3 to prevent false cross-portal collisions."""
        item_a = {
            "id": "a_1",
            "source": "otodom",
            "country": "Poland",
            "city": "Warsaw",
            "title": "Mieszkanie A",
            "url": "https://example.com/a",
            "price_pln": 3000.0,
            "area_sqm": 50.0,
            "rooms": 2,
            "latitude": 0.0,
            "longitude": 0.0,
            "description": "A",
            "photos": [],
        }
        item_b = {
            "id": "b_2",
            "source": "olx",
            "country": "Poland",
            "city": "Warsaw",
            "title": "Mieszkanie B",
            "url": "https://example.com/b",
            "price_pln": 3000.0,
            "area_sqm": 50.0,
            "rooms": 2,
            "latitude": 0.0,
            "longitude": 0.0,
            "description": "B",
            "photos": [],
        }
        listing_a = RentalListing(**item_a)
        listing_b = RentalListing(**item_b)

        self.engine.mark_seen(listing_a)
        # Listing B must NOT be seen because coordinates are 0.0 and IDs/URLs differ
        self.assertFalse(self.engine.is_seen(listing_b))

    def test_boundary_missing_or_empty_url(self) -> None:
        """Test handling of empty or None URLs."""
        url_norm = normalize_url("")
        self.assertEqual(url_norm, "")

        url_none = normalize_url(None)
        self.assertEqual(url_none, "")

    def test_boundary_corrupt_json_graceful_recovery(self) -> None:
        """Test graceful recovery when seen_listings.json is corrupted."""
        with open(self.storage_file, "w", encoding="utf-8") as f:
            f.write("CORRUPTED NOT JSON {{{")

        corrupt_engine = DeduplicationEngine(storage_path=self.storage_file)
        self.assertEqual(len(corrupt_engine), 0)

        # Check that backup file was created
        dir_files = os.listdir(self.temp_dir)
        backup_files = [f for f in dir_files if "corrupt" in f]
        self.assertEqual(len(backup_files), 1)

    def test_boundary_url_case_and_port_normalization(self) -> None:
        """Test scheme/host lowercasing, port stripping, and path canonicalization."""
        url1 = "HTTPS://WWW.Example.com:443/apartments//unit1/?b=2&a=1#section"
        url2 = "https://www.example.com/apartments/unit1?a=1&b=2"
        self.assertEqual(normalize_url(url1), normalize_url(url2))

    def test_boundary_thread_safety_concurrent_access(self) -> None:
        """Test thread safety under concurrent reads and writes."""
        num_threads = 10
        items_per_thread = 20

        def worker(thread_idx: int) -> None:
            for i in range(items_per_thread):
                item = {
                    "id": f"t_{thread_idx}_item_{i}",
                    "source": "test",
                    "country": "Poland",
                    "city": "Warsaw",
                    "title": f"Title {thread_idx}_{i}",
                    "url": f"https://example.com/t{thread_idx}/item{i}",
                    "price_pln": 2000.0 + i,
                    "area_sqm": 40.0,
                    "rooms": 1,
                    "latitude": 52.20 + (i * 0.001),
                    "longitude": 21.00 + (thread_idx * 0.001),
                    "description": "Test",
                    "photos": [],
                }
                listing = RentalListing(**item)
                self.engine.mark_seen(listing)
                self.assertTrue(self.engine.is_seen(listing))

        with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as executor:
            futures = [executor.submit(worker, idx) for idx in range(num_threads)]
            for future in concurrent.futures.as_completed(futures):
                future.result()

        self.assertEqual(len(self.engine), num_threads * items_per_thread)

    def test_reset_atomic_save_and_reload(self) -> None:
        """Test reset(save=True) clears in-memory state and atomically saves empty store to disk."""
        listing = RentalListing(**self.sample_pl_1)
        self.engine.mark_seen(listing)
        self.engine.save()
        self.assertEqual(len(self.engine), 1)

        # Reset with save=True
        self.engine.reset(save=True)
        self.assertEqual(len(self.engine), 0)
        self.assertFalse(self.engine.is_seen(listing))

        # Inspect disk file directly
        with open(self.storage_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["total_seen"], 0)
        self.assertEqual(data["listings"], {})
        self.assertIsNotNone(data["last_updated"])

        # Reload in a new engine instance
        reloaded_engine = DeduplicationEngine(storage_path=self.storage_file)
        self.assertEqual(len(reloaded_engine), 0)
        self.assertFalse(reloaded_engine.is_seen(listing))

    def test_reset_in_memory_only_when_save_false(self) -> None:
        """Test reset(save=False) clears in-memory sets but leaves disk unchanged."""
        listing = RentalListing(**self.sample_pl_1)
        self.engine.mark_seen(listing)
        self.engine.save()

        # Reset with save=False
        self.engine.reset(save=False)
        self.assertEqual(len(self.engine), 0)
        self.assertFalse(self.engine.is_seen(listing))

        # Disk file should still have the old listing
        reloaded_engine = DeduplicationEngine(storage_path=self.storage_file)
        self.assertEqual(len(reloaded_engine), 1)
        self.assertTrue(reloaded_engine.is_seen(listing))

    def test_filter_new_ignore_historical_bypasses_persisted(self) -> None:
        """Test filter_new with ignore_historical=True returns historically seen listings."""
        listing = RentalListing(**self.sample_pl_1)
        self.engine.mark_seen(listing)
        self.engine.save()

        # Default filter_new suppresses listing because it is in persisted store
        filtered_default = self.engine.filter_new([listing], ignore_historical=False)
        self.assertEqual(len(filtered_default), 0)

        # ignore_historical=True bypasses persisted store and returns listing
        filtered_force = self.engine.filter_new([listing], ignore_historical=True)
        self.assertEqual(len(filtered_force), 1)
        self.assertEqual(filtered_force[0].id, listing.id)

    def test_filter_new_ignore_historical_strictly_enforces_intra_batch_composite_id(self) -> None:
        """Test filter_new with ignore_historical=True still drops duplicate composite IDs within batch."""
        listing_1 = RentalListing(**self.sample_pl_1)
        listing_1_dup = RentalListing(**self.sample_pl_1)

        batch = [listing_1, listing_1_dup]
        filtered = self.engine.filter_new(batch, ignore_historical=True)
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0].id, "1001")

    def test_filter_new_ignore_historical_strictly_enforces_intra_batch_canonical_url(self) -> None:
        """Test filter_new with ignore_historical=True drops duplicate canonical URLs within batch."""
        listing_1 = RentalListing(**self.sample_pl_1)
        alt_data = dict(self.sample_pl_1)
        alt_data["id"] = "different_id_2"
        # Same canonical URL after tracking stripping, different coordinates
        alt_data["url"] = "https://www.otodom.pl/pl/oferta/apartament-1001?utm_medium=email"
        alt_data["latitude"] = 52.3000
        listing_alt = RentalListing(**alt_data)

        batch = [listing_1, listing_alt]
        filtered = self.engine.filter_new(batch, ignore_historical=True)
        self.assertEqual(len(filtered), 1)

    def test_filter_new_ignore_historical_strictly_enforces_intra_batch_content_fingerprint(self) -> None:
        """Test filter_new with ignore_historical=True drops cross-portal duplicates within batch."""
        listing_otodom = RentalListing(**self.sample_pl_1)
        listing_olx = RentalListing(**self.sample_pl_syndicated)

        batch = [listing_otodom, listing_olx]
        filtered = self.engine.filter_new(batch, ignore_historical=True)
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0].id, "1001")


if __name__ == "__main__":
    unittest.main()
