"""
Adversarial Stress Test Suite: DeduplicationEngine
Challenger M1.1 empirical verification and stress testing across:
- Vector 1: Adversarial URLs, tracking tags, scheme/port normalization, query ordering, unicode
- Vector 2: Cross-portal coordinate jitter (sub-meter, 3m, 5m, >50m, rounding boundary analysis)
- Vector 3: Zero-coordinate and missing coordinate collision immunity
- Vector 4: Concurrency, multi-threading race conditions, and thread safety under heavy load
- Vector 5: File persistence, corruption recovery (syntax error, non-dict root types, empty, truncated), atomic save
- Vector 6: Reload consistency, intra-batch deduplication, mixed input types (dict vs Pydantic)
"""

from __future__ import annotations

import concurrent.futures
import json
import math
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import List, Dict, Any

from src.deduplication.deduplicator import (
    DeduplicationEngine,
    compute_content_fingerprint,
    make_composite_id,
    normalize_url,
)
from src.models.listing import RentalListing


class ChallengerDeduplicationStressTest(unittest.TestCase):
    """Rigorous empirical stress test suite for DeduplicationEngine."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.mkdtemp()
        self.storage_file = os.path.join(self.temp_dir, "seen_listings.json")
        self.engine = DeduplicationEngine(storage_path=self.storage_file)

    def tearDown(self) -> None:
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    # =========================================================================
    # VECTOR 1: Adversarial URLs & Tracking Parameters
    # =========================================================================

    def test_url_tracking_parameters_stripping(self) -> None:
        """Verify comprehensive stripping of known tracking tags."""
        base = "https://www.otodom.pl/pl/oferta/mieszkanie-ID123"
        tracking_queries = [
            "?utm_source=google&utm_medium=cpc&utm_campaign=winter2026",
            "?fbclid=IwAR2xyz123abc_LONG_TRACKER",
            "?gclid=Cj0KCQiA_test_gclid",
            "?gbraid=0AAAAAD_test",
            "?wbraid=0AAAAAD_wbraid",
            "?msclkid=ms_click_12345",
            "?dclid=dclid_tracker",
            "?_ga=GA1.2.12345678.12345678&_gl=1*abc",
            "?yclid=yandex_click_id",
            "?ref=facebook_feed&referrer=google.com",
            "?session_id=sess_999&sessionId=sess_888&token=secret_tok",
            "?search[order]=created_at_first:desc&search[page]=1&preview=true&from_search=1",
            "?spm=a2g0o.home.0.0&mc_cid=mailchimp123&mc_eid=user456",
        ]

        expected_canonical = base
        for tq in tracking_queries:
            raw_url = base + tq
            norm = normalize_url(raw_url)
            self.assertEqual(norm, expected_canonical, f"Failed to strip tracking parameters from: {raw_url} -> got: {norm}")

    def test_url_tracking_case_insensitivity(self) -> None:
        """Verify tracking parameters with uppercase keys are stripped."""
        url = "https://www.otodom.pl/pl/oferta/flat-1?UTM_SOURCE=google&FBCLID=ABC123XYZ&GCLID=999"
        norm = normalize_url(url)
        self.assertEqual(norm, "https://www.otodom.pl/pl/oferta/flat-1")

    def test_url_meaningful_query_params_preserved_and_sorted(self) -> None:
        """Verify legitimate non-tracking parameters are retained and sorted deterministically."""
        url1 = "https://example.com/property?b=second&a=first&z=last&utm_source=tracker"
        url2 = "https://example.com/property?z=last&a=first&b=second#section"
        self.assertEqual(normalize_url(url1), "https://example.com/property?a=first&b=second&z=last")
        self.assertEqual(normalize_url(url2), "https://example.com/property?a=first&b=second&z=last")
        self.assertEqual(normalize_url(url1), normalize_url(url2))

    def test_url_scheme_host_and_port_normalization(self) -> None:
        """Verify scheme, host lowercasing and default port removal."""
        urls = [
            "HTTP://WWW.OTODOM.PL:80/oferta/100",
            "https://www.otodom.pl:443/oferta/100",
            "HTTPS://www.otodom.pl/oferta/100",
            "https://WWW.Otodom.Pl/oferta/100/",
            "https://www.otodom.pl//oferta///100",
        ]
        expected = "https://www.otodom.pl/oferta/100"
        for u in urls:
            norm = normalize_url(u)
            if u.startswith("HTTP://"):
                self.assertEqual(norm, "http://www.otodom.pl/oferta/100")
            else:
                self.assertEqual(norm, expected, f"Failed normalizing {u} -> {norm}")

    def test_url_non_default_ports_preserved(self) -> None:
        """Verify non-standard ports (e.g. 8080, 8443) are preserved."""
        url = "https://internal.realestate.local:8080/listing/42"
        self.assertEqual(normalize_url(url), "https://internal.realestate.local:8080/listing/42")

    def test_url_adversarial_malformed_inputs(self) -> None:
        """Verify graceful handling of malformed or extreme URL strings without exceptions."""
        malformed = [
            "",
            "   ",
            None,
            "not_a_url",
            "http://",
            "https:///",
            "http://:80",
            "http://example.com:notaport/path",
            "https://example.com/path with spaces?param=val ue",
            "https://www.otodom.pl/oferta/mieszkanie-w-śródmieściu-żółw-ID1",
        ]
        for m in malformed:
            try:
                res = normalize_url(m)
                self.assertIsInstance(res, str)
            except Exception as e:
                self.fail(f"normalize_url raised exception on input {m!r}: {e}")

    # =========================================================================
    # VECTOR 2: Cross-Portal Duplicate Detection & Coordinate Jitter
    # =========================================================================

    def test_cross_portal_exact_match_with_synonyms(self) -> None:
        """Verify Tier 3 detects cross-portal duplicates with city synonyms."""
        otodom_item = {
            "id": "otodom_waw_01",
            "source": "otodom",
            "country": "Poland",
            "city": "Warszawa",
            "title": "Nowoczesne mieszkanie Centrum",
            "url": "https://www.otodom.pl/pl/oferta/waw-01",
            "price_pln": 4500.0,
            "area_sqm": 54.2,
            "rooms": 2,
            "latitude": 52.2325,
            "longitude": 21.0115,
            "description": "Świetna lokalizacja",
            "photos": [],
        }
        olx_item = {
            "id": "olx_waw_01_diff",
            "source": "olx",
            "country": "Poland",
            "city": "Warsaw",  # Synonym of Warszawa
            "title": "Apartament w Śródmieściu bezpośrednio",
            "url": "https://www.olx.pl/d/oferta/inna-waw-99",
            "price_pln": 4500.0,
            "area_sqm": 54.2,
            "rooms": 2,
            "latitude": 52.2325,
            "longitude": 21.0115,
            "description": "Ogłoszenie z innego portalu",
            "photos": [],
        }

        self.engine.mark_seen(RentalListing(**otodom_item))
        self.assertTrue(self.engine.is_seen(RentalListing(**olx_item)))
        self.assertIn("Tier 3", self.engine.get_duplicate_reason(RentalListing(**olx_item)))

    def test_coordinate_jitter_analysis(self) -> None:
        """
        Empirically assess coordinate jitter tolerances:
        At 52N (Warsaw):
        - 0.0001 deg lat ~= 11.1 meters
        - 0.0001 deg lon ~= 6.8 meters
        Examine when jitter preserves the 4-decimal round vs crosses round boundary.
        """
        base_lat = 52.23190
        base_lon = 21.00670

        # Sub-meter jitter: 52.231904, 21.006703 (within 0.5m)
        h1 = compute_content_fingerprint("Poland", "Warsaw", base_lat, base_lon, 3500.0, 50.0)
        h_submeter = compute_content_fingerprint("Poland", "Warsaw", 52.231904, 21.006703, 3500.0, 50.0)
        self.assertEqual(h1, h_submeter, "Sub-meter jitter should produce identical fingerprint")

        # Jitter ~3 meters within same rounding bracket: 52.23192, 21.00671
        h_3m = compute_content_fingerprint("Poland", "Warsaw", 52.23192, 21.00671, 3500.0, 50.0)
        self.assertEqual(h1, h_3m, "3m jitter within same 4-decimal cell should produce identical fingerprint")

        # Distinct apartment >50 meters away: 52.23250, 21.00670 (diff = 0.0006 deg lat ~= 67 meters)
        h_distinct = compute_content_fingerprint("Poland", "Warsaw", 52.23250, 21.00670, 3500.0, 50.0)
        self.assertNotEqual(h1, h_distinct, "Listings >50m apart must produce different fingerprints")

    def test_coordinate_rounding_boundary_behavior(self) -> None:
        """
        Document empirical boundary sensitivity:
        When a tiny jitter (e.g. 0.00002 deg ~= 2m) straddles a rounding threshold (.xxx49 vs .xxx51),
        4-decimal rounding partitions them into different buckets.
        """
        lat_below = 52.231949
        lat_above = 52.231951
        h_below = compute_content_fingerprint("Poland", "Warsaw", lat_below, 21.0067, 3000.0, 45.0)
        h_above = compute_content_fingerprint("Poland", "Warsaw", lat_above, 21.0067, 3000.0, 45.0)
        # Deterministic hashing on rounded coordinates partitions across the threshold boundary
        self.assertNotEqual(h_below, h_above)

    # =========================================================================
    # VECTOR 3: Zero-Coordinate and Missing Coordinate Collision Immunity
    # =========================================================================

    def test_zero_coordinates_multiple_distinct_listings_do_not_collide(self) -> None:
        """Verify that multiple listings with 0.0, 0.0 do NOT collide under Tier 3."""
        listings = [
            RentalListing(
                id=f"zero_id_{i}",
                source=f"portal_{i}",
                country="Poland",
                city="Warsaw",
                title=f"Apartment {i}",
                url=f"https://portal{i}.com/listing/{i}",
                price_pln=3000.0,  # Exact same price
                area_sqm=50.0,      # Exact same area
                rooms=2,
                latitude=0.0,       # Zero coordinates
                longitude=0.0,
                description="Sample",
                photos=[]
            )
            for i in range(5)
        ]

        # First listing marked seen
        self.engine.mark_seen(listings[0])
        self.assertTrue(self.engine.is_seen(listings[0]))

        # The other 4 listings must NOT be marked seen (zero coordinates bypass Tier 3)
        for i in range(1, 5):
            self.assertFalse(
                self.engine.is_seen(listings[i]),
                f"Listing {i} with 0.0, 0.0 erroneously collided with listing 0!"
            )

        # Batch filter must retain all 4 remaining listings
        filtered = self.engine.filter_new(listings[1:])
        self.assertEqual(len(filtered), 4)

    def test_near_zero_coordinates_treated_as_zero(self) -> None:
        """Verify coordinates within 1e-4 (< 11 meters from 0,0) bypass Tier 3."""
        fp = compute_content_fingerprint("Poland", "Warsaw", 0.00005, -0.00005, 3000.0, 50.0)
        self.assertIsNone(fp)

    # =========================================================================
    # VECTOR 4: Concurrency & Multi-Threaded Stress
    # =========================================================================

    def test_high_concurrency_mark_and_check(self) -> None:
        """Stress test thread safety under concurrent writes and reads."""
        num_threads = 16
        items_per_thread = 50
        errors: List[Exception] = []

        def worker(thread_id: int) -> None:
            try:
                for i in range(items_per_thread):
                    item = {
                        "id": f"th_{thread_id}_item_{i}",
                        "source": f"portal_{thread_id}",
                        "country": "Poland",
                        "city": "Warsaw",
                        "title": f"Title {thread_id}_{i}",
                        "url": f"https://example.com/{thread_id}/{i}",
                        "price_pln": 2000.0 + i,
                        "area_sqm": 40.0 + (i % 10),
                        "rooms": 1,
                        "latitude": 52.20 + (thread_id * 0.05) + (i * 0.0001),
                        "longitude": 21.00 + (thread_id * 0.05) + (i * 0.0001),
                        "description": "Desc",
                        "photos": [],
                    }
                    listing = RentalListing(**item)
                    self.engine.mark_seen(listing)
                    if not self.engine.is_seen(listing):
                        raise RuntimeError(f"Listing {listing.id} was marked but not seen immediately!")
            except Exception as e:
                errors.append(e)

        with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as executor:
            futures = [executor.submit(worker, tid) for tid in range(num_threads)]
            concurrent.futures.wait(futures)

        self.assertEqual(len(errors), 0, f"Encountered thread errors: {errors}")
        self.assertEqual(len(self.engine), num_threads * items_per_thread)

    def test_concurrent_filter_new_auto_mark(self) -> None:
        """Verify intra-batch and cross-thread deduplication under concurrent filter_new calls."""
        num_threads = 8
        batch_size = 20

        # Construct 5 shared identical items across all batches
        shared_identical = [
            RentalListing(
                id=f"shared_{i}",
                source="otodom",
                country="Poland",
                city="Warsaw",
                title=f"Shared {i}",
                url=f"https://otodom.pl/shared/{i}",
                price_pln=3000.0,
                area_sqm=50.0,
                rooms=2,
                latitude=52.23 + (i * 0.001),
                longitude=21.01,
                description="desc",
                photos=[]
            )
            for i in range(5)
        ]

        def worker(thread_id: int) -> List[Any]:
            # Each thread generates 15 unique items in guaranteed disjoint coordinate bands
            unique_items = [
                RentalListing(
                    id=f"t_{thread_id}_u_{i}",
                    source=f"src_{thread_id}",
                    country="Poland",
                    city="Warsaw",
                    title=f"Unique {thread_id}_{i}",
                    url=f"https://unique.com/{thread_id}/{i}",
                    price_pln=4000.0,
                    area_sqm=60.0,
                    rooms=3,
                    latitude=round(52.30 + (thread_id * 0.1) + (i * 0.001), 4),
                    longitude=round(21.05 + (thread_id * 0.1) + (i * 0.001), 4),
                    description="desc",
                    photos=[]
                )
                for i in range(batch_size - 5)
            ]
            batch = shared_identical + unique_items
            return self.engine.filter_new(batch, auto_mark=True)

        results = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as executor:
            futures = [executor.submit(worker, tid) for tid in range(num_threads)]
            for f in concurrent.futures.as_completed(futures):
                results.append(f.result())

        # Total seen in engine should be: 5 shared + 8 * 15 unique = 5 + 120 = 125
        self.assertEqual(len(self.engine), 5 + (num_threads * (batch_size - 5)))

    # =========================================================================
    # VECTOR 5: File Persistence, Corruption Recovery & Atomic Replacement
    # =========================================================================

    def test_atomic_persistence_and_reload_identity(self) -> None:
        """Verify save() produces valid JSON and load() reconstructs state with 100% fidelity."""
        test_listing = RentalListing(
            id="persist_01",
            source="immobiliare",
            country="Italy",
            city="Venezia",
            title="Appartamento vista canale",
            url="https://www.immobiliare.it/annunci/12345/?utm_source=test",
            price_eur=1200.0,
            area_sqm=65.0,
            rooms=3,
            latitude=45.4380,
            longitude=12.3189,
            description="Bellissimo appartamento",
            photos=["https://img.example.com/1.jpg"]
        )

        self.engine.mark_seen(test_listing)
        self.engine.save()

        # Check file exists and is valid JSON
        self.assertTrue(os.path.exists(self.storage_file))
        with open(self.storage_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["version"], "1.0")
        self.assertEqual(data["total_seen"], 1)
        self.assertIn("immobiliare:persist_01", data["listings"])

        # Reload in a new engine instance
        reloaded_engine = DeduplicationEngine(storage_path=self.storage_file)
        self.assertEqual(len(reloaded_engine), 1)
        self.assertTrue(reloaded_engine.is_seen(test_listing))
        self.assertTrue(reloaded_engine.is_seen({
            "id": "persist_01",
            "source": "immobiliare"
        }))

    def test_corrupt_file_recovery_syntax_error(self) -> None:
        """Verify unparseable syntax error creates backup and initializes empty without crashing."""
        with open(self.storage_file, "w", encoding="utf-8") as f:
            f.write("<<< INVALID CORRUPTED DATA NOT JSON >>>")

        eng = DeduplicationEngine(storage_path=self.storage_file)
        self.assertEqual(len(eng), 0)

        # Verify corrupt backup was created
        backups = [f for f in os.listdir(self.temp_dir) if "corrupt" in f]
        self.assertEqual(len(backups), 1)

    def test_empty_file_corruption_recovery(self) -> None:
        """Verify 0-byte empty file triggers corruption backup and graceful initialization."""
        with open(self.storage_file, "w", encoding="utf-8") as f:
            f.write("")

        eng = DeduplicationEngine(storage_path=self.storage_file)
        self.assertEqual(len(eng), 0)
        backups = [f for f in os.listdir(self.temp_dir) if "corrupt" in f]
        self.assertEqual(len(backups), 1)

    def test_truncated_json_corruption_recovery(self) -> None:
        """Verify truncated JSON triggers corruption backup and recovers gracefully."""
        with open(self.storage_file, "w", encoding="utf-8") as f:
            f.write('{"version": "1.0", "total_seen": 10, "listings": {"otodom:1": {"id": ')

        eng = DeduplicationEngine(storage_path=self.storage_file)
        self.assertEqual(len(eng), 0)
        backups = [f for f in os.listdir(self.temp_dir) if "corrupt" in f]
        self.assertEqual(len(backups), 1)

    def test_atomic_save_failure_cleans_tmp_and_preserves_target(self) -> None:
        """Verify simulated disk error during save() leaves target intact and deletes .tmp file."""
        from unittest.mock import patch

        self.engine.mark_seen(RentalListing(
            id="base_1",
            source="otodom",
            country="Poland",
            city="Warsaw",
            title="Base",
            url="https://otodom.pl/base",
            price_pln=3000.0,
            area_sqm=40.0,
            rooms=1,
            latitude=52.2,
            longitude=21.0,
            description="Base",
            photos=[]
        ))
        self.engine.save()
        self.assertEqual(len(self.engine), 1)

        # Mark second item, then fail during json.dump
        self.engine.mark_seen(RentalListing(
            id="base_2",
            source="otodom",
            country="Poland",
            city="Warsaw",
            title="Base 2",
            url="https://otodom.pl/base2",
            price_pln=3200.0,
            area_sqm=42.0,
            rooms=1,
            latitude=52.21,
            longitude=21.01,
            description="Base 2",
            photos=[]
        ))

        with patch("json.dump", side_effect=IOError("Simulated disk full")):
            with self.assertRaises(IOError):
                self.engine.save()

        # Target file must still be valid with exactly 1 listing from prior save
        eng_reload = DeduplicationEngine(storage_path=self.storage_file)
        self.assertEqual(len(eng_reload), 1)

        # Temp file must have been unlinked
        tmp_file = self.storage_file + ".tmp"
        self.assertFalse(os.path.exists(tmp_file), "Temporary save file was left behind after failure!")


if __name__ == "__main__":
    unittest.main()
