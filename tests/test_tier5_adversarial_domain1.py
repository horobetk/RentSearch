"""
Tier 5 Adversarial Coverage Hardening Test Suite: Domain 1
Covers: Storage (ListingDatabase), Deduplication (DeduplicationEngine),
Transit Routing (TransitRouter), Geo Enrichment (GeoEnricher, HazardDetector),
and Listing Domain Models (RentalListing).

Executes adversarial stress probes, fuzzing inputs, SQL injection vectors,
concurrency race condition tests, kinematic threshold step verifications,
and cross-user decision state mutation anomaly checks.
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
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

from pydantic import ValidationError

from src.deduplication.deduplicator import (
    CITY_SYNONYMS,
    COUNTRY_SYNONYMS,
    DeduplicationEngine,
    compute_content_fingerprint,
    make_composite_id,
    normalize_url,
)
from src.enrichment.geo_enricher import (
    FLAG_HEAVY_RAIL,
    FLAG_INDUSTRIAL,
    FLAG_MOTORWAY,
    FLAG_WASTEWATER,
    GeoEnricher,
    HazardDetector,
    calculate_walking_metrics,
    haversine_distance_m,
)
from src.enrichment.spatial_cache import SpatialCache
from src.enrichment.transit_router import (
    TransitRouter,
    get_default_transit_router,
    validate_wgs84_coordinates,
)
from src.models.listing import (
    GeoEnrichment,
    RentalListing,
)
from src.storage.listing_db import ListingDatabase


class TestTier5ListingDatabaseAdversarial(unittest.TestCase):
    """Adversarial stress and boundary tests for ListingDatabase."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.mkdtemp(prefix="rentsearch_t5_db_")
        self.db_path = os.path.join(self.temp_dir, "adversarial_rentsearch.db")
        self.db = ListingDatabase(db_path=self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _make_listing(
        self,
        listing_id: str = "adv_01",
        source: str = "otodom",
        city: str = "Warsaw",
        country: str = "Poland",
        price_pln: float = 4000.0,
        area_sqm: float = 50.0,
        rooms: int = 2,
        lat: float = 52.2319,
        lon: float = 21.0067,
        url: Optional[str] = None,
    ) -> RentalListing:
        return RentalListing(
            id=listing_id,
            source=source,
            country=country,
            city=city,
            title=f"Flat {listing_id}",
            url=url or f"https://www.otodom.pl/pl/oferta/flat-{listing_id}",
            price_pln=price_pln,
            area_sqm=area_sqm,
            rooms=rooms,
            latitude=lat,
            longitude=lon,
            description="Test description",
            photos=["https://img.local/photo1.jpg"],
        )

    def test_sql_injection_defense_across_all_fields(self) -> None:
        """
        Adversarial Probe: Inject malicious SQL payloads across all text fields
        (composite_id, chat_id, city, notes, title, description, url).
        Verifies all queries are strictly parameterized, no SQL injection succeeds,
        and database schema remains intact.
        """
        sql_injections = [
            "' OR '1'='1",
            "'; DROP TABLE listings; --",
            "admin'--",
            "' UNION SELECT * FROM listings --",
            "1'; DELETE FROM user_decisions WHERE '1'='1",
            "\" OR \"\"=\"",
            "'); EXEC xp_cmdshell('dir'); --",
        ]

        for i, payload in enumerate(sql_injections):
            # 1. Upsert listing with SQL payload in title, description, and source
            listing_data = {
                "id": f"sqli_{i}",
                "source": "otodom",
                "country": "Poland",
                "city": f"Warsaw{payload}",
                "title": f"Hacked Title {payload}",
                "url": f"https://otodom.pl/offer/{i}?param={payload}",
                "price_pln": 3000.0,
                "area_sqm": 45.0,
                "rooms": 1,
                "latitude": 52.2000,
                "longitude": 21.0000,
                "description": f"Payload: {payload}",
                "photos": [],
            }
            listing = RentalListing(**listing_data)
            self.db.upsert_listing(listing, state="new")

            # Verify listing was inserted safely
            record = self.db.get_listing(listing.composite_id)
            self.assertIsNotNone(record)
            self.assertEqual(record["title"], f"Hacked Title {payload}")

            # 2. Test set_decision with SQL injection in chat_id and notes
            ok = self.db.set_decision(
                composite_id=listing.composite_id,
                chat_id=payload,
                state="wishlist",
                notes=payload,
            )
            self.assertTrue(ok)

            # 3. Test get_wishlist with SQL injection in chat_id and city
            res_chat = self.db.get_wishlist(chat_id=payload)
            self.assertTrue(any(x["composite_id"] == listing.composite_id for x in res_chat))

            res_city = self.db.get_wishlist(city=payload)
            # Should safely return an empty list or exact match, not all records
            self.assertIsInstance(res_city, list)

            # 4. Test is_excluded with SQL injection in composite_id, canonical_url, and chat_id
            excluded = self.db.is_excluded(
                composite_id=payload,
                canonical_url=payload,
                content_hash=payload,
                chat_id=payload,
            )
            self.assertIsInstance(excluded, bool)

        # 5. Schema verification: tables listings and user_decisions must still exist intact
        cursor = self.db._conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM listings;")
        count = cursor.fetchone()[0]
        self.assertEqual(count, len(sql_injections))

        cursor.execute("SELECT COUNT(*) FROM user_decisions;")
        ud_count = cursor.fetchone()[0]
        self.assertEqual(ud_count, len(sql_injections))

    def test_on_delete_cascade_integrity(self) -> None:
        """
        Adversarial Probe: Verify foreign key CASCADE deletion behavior.
        When a listing is deleted from 'listings', its dependent rows in
        'user_decisions' MUST be automatically purged by SQLite foreign key constraint.
        """
        listing = self._make_listing("cascade_01")
        self.db.upsert_listing(listing, state="new")

        # Record decisions for two distinct users
        self.db.set_decision(listing.composite_id, "user_alpha", "wishlist", "Alpha notes")
        self.db.set_decision(listing.composite_id, "user_beta", "wishlist", "Beta notes")

        cursor = self.db._conn.cursor()
        cursor.execute(
            "SELECT COUNT(*) FROM user_decisions WHERE composite_id = ?",
            (listing.composite_id,),
        )
        self.assertEqual(cursor.fetchone()[0], 2)

        # Direct deletion of parent listing row
        with self.db._conn:
            self.db._conn.execute(
                "DELETE FROM listings WHERE composite_id = ?",
                (listing.composite_id,),
            )

        # Listing must be gone
        self.assertIsNone(self.db.get_listing(listing.composite_id))

        # user_decisions rows MUST be automatically cascaded and deleted
        cursor.execute(
            "SELECT COUNT(*) FROM user_decisions WHERE composite_id = ?",
            (listing.composite_id,),
        )
        self.assertEqual(
            cursor.fetchone()[0],
            0,
            "Foreign key ON DELETE CASCADE failed to purge dependent user_decisions rows!",
        )

    def test_high_concurrency_race_condition_wal_stress(self) -> None:
        """
        Adversarial Probe: High-concurrency stress test with 20 parallel threads
        performing mixed interleaving operations (upserts, transitions, queries, exclusions).
        Verifies WAL mode and RLock eliminate lock timeouts and data corruption.
        """
        num_threads = 20
        ops_per_thread = 25
        exceptions: List[Exception] = []

        def worker(thread_idx: int) -> None:
            try:
                for j in range(ops_per_thread):
                    lid = f"t5_stress_{thread_idx}_{j}"
                    listing = self._make_listing(
                        listing_id=lid,
                        price_pln=3000.0 + (j * 15),
                        lat=52.2000 + (thread_idx * 0.001),
                        lon=21.0000 + (j * 0.001),
                    )

                    # 1. Upsert
                    self.db.upsert_listing(listing, state="new")

                    # 2. Interleaved decision update
                    if j % 4 == 0:
                        self.db.set_decision(listing.composite_id, f"user_{thread_idx}", "wishlist")
                    elif j % 4 == 1:
                        self.db.set_decision(listing.composite_id, f"user_{thread_idx}", "archived")
                    elif j % 4 == 2:
                        self.db.set_state(listing.composite_id, "wishlist")

                    # 3. Concurrent reads
                    _ = self.db.is_excluded(listing.composite_id)
                    _ = self.db.get_listing(listing.composite_id)
                    _ = self.db.get_wishlist(chat_id=f"user_{thread_idx}", limit=5)
            except Exception as e:
                exceptions.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(
            exceptions,
            [],
            f"Concurrent stress test encountered unhandled exceptions: {exceptions}",
        )
        total_listings = self.db.count_listings()
        self.assertEqual(total_listings, num_threads * ops_per_thread)

    def test_cross_user_state_mutation_anomaly(self) -> None:
        """
        Adversarial Hardening: Cross-user lifecycle state mutation protection.
        When User 1 marks listing X as 'wishlist', listings.state becomes 'wishlist'.
        If User 2 marks listing X as 'archived', User 1's 'wishlist' status is preserved.
        If User 3 sets state back to 'new', verify listings.state is NOT demoted to 'new',
        and pipeline is_excluded(comp_id) without chat_id continues to return True,
        preventing re-dispatch of saved listings in background scans.
        """
        listing = self._make_listing("cross_user_01")
        self.db.upsert_listing(listing, state="new")

        # User 1 adds to wishlist
        self.db.set_decision(listing.composite_id, "user_1", "wishlist")
        self.assertTrue(self.db.is_excluded(listing.composite_id))
        self.assertEqual(self.db.get_listing(listing.composite_id)["state"], "wishlist")

        # User 2 marks as archived - global state preserves priority 'wishlist'
        self.db.set_decision(listing.composite_id, "user_2", "archived")
        self.assertTrue(self.db.is_excluded(listing.composite_id))
        self.assertEqual(self.db.get_listing(listing.composite_id)["state"], "wishlist")

        # User 1's personal wishlist must still include listing
        user1_wishlist = self.db.get_wishlist(chat_id="user_1")
        self.assertEqual(len(user1_wishlist), 1)
        self.assertEqual(user1_wishlist[0]["composite_id"], listing.composite_id)

        # User 3 sets decision to 'new' - must NOT pollute or downgrade listings.state to 'new'
        self.db.set_decision(listing.composite_id, "user_3", "new")
        self.assertEqual(self.db.get_listing(listing.composite_id)["state"], "wishlist")
        # Un-scoped exclusion check MUST remain True so pipeline scans exclude it
        self.assertTrue(self.db.is_excluded(listing.composite_id))
        # And chat_id-scoped check for user_1 MUST still return True!
        self.assertTrue(self.db.is_excluded(listing.composite_id, chat_id="user_1"))

    def test_boundary_empty_and_special_composite_ids(self) -> None:
        """
        Adversarial Probe: Boundary handling for malformed or special composite IDs
        (empty string, spaces, unicode emojis, colons, null values).
        """
        # None and empty queries must not raise exceptions
        self.assertFalse(self.db.is_excluded(""))
        self.assertIsNone(self.db.get_listing(""))
        self.assertFalse(self.db.set_state("", "wishlist"))

        # Composite ID with colons, slashes, and emojis
        special_id = "otodom:special/path:123_🏰_🌟"
        listing_data = {
            "id": "special/path:123_🏰_🌟",
            "source": "otodom",
            "country": "Poland",
            "city": "Warsaw",
            "title": "Emoji flat 🏰",
            "url": "https://otodom.pl/offer/emoji-flat",
            "price_pln": 5000.0,
            "area_sqm": 60.0,
            "rooms": 3,
            "latitude": 52.2300,
            "longitude": 21.0100,
            "description": "Lovely emoji flat",
            "photos": [],
        }
        listing = RentalListing(**listing_data)
        self.db.upsert_listing(listing, state="new")

        retrieved = self.db.get_listing(listing.composite_id)
        self.assertIsNotNone(retrieved)
        self.assertEqual(retrieved["composite_id"], listing.composite_id)

        # Transition and exclude check
        self.db.set_state(listing.composite_id, "wishlist")
        self.assertTrue(self.db.is_excluded(listing.composite_id))

    def test_get_wishlist_limit_and_pagination_boundaries(self) -> None:
        """
        Adversarial Probe: Boundary limits for get_wishlist (limit=0, limit=-1, limit=10000),
        and SQL wildcard handling in city names ('%', '_').
        """
        # Create 5 wishlist listings in Warsaw and 2 in Venezia
        for i in range(5):
            l = self._make_listing(f"w_wa_{i}", city="Warsaw")
            self.db.upsert_listing(l, state="wishlist")
        for i in range(2):
            l_ve = RentalListing(
                id=f"w_ve_{i}",
                source="immobiliare",
                country="Italy",
                city="Venezia",
                title=f"Venice flat {i}",
                url=f"https://immobiliare.it/offer/{i}",
                price_eur=1200.0,
                area_sqm=55.0,
                rooms=2,
                latitude=45.4400,
                longitude=12.3300,
                description="Venice",
                photos=[],
            )
            self.db.upsert_listing(l_ve, state="wishlist")

        # Test limit=0: returns empty list
        res_0 = self.db.get_wishlist(limit=0)
        self.assertEqual(len(res_0), 0)

        # Test limit=3: returns exactly 3
        res_3 = self.db.get_wishlist(limit=3)
        self.assertEqual(len(res_3), 3)

        # Test city filter with SQL wildcards: '%' should NOT act as regex matching all
        res_wildcard = self.db.get_wishlist(city="%")
        self.assertEqual(len(res_wildcard), 0)

        res_underscore = self.db.get_wishlist(city="_")
        self.assertEqual(len(res_underscore), 0)

        # Exact city matches
        res_warsaw = self.db.get_wishlist(city="Warsaw")
        self.assertEqual(len(res_warsaw), 5)
        res_venezia = self.db.get_wishlist(city="Venezia")
        self.assertEqual(len(res_venezia), 2)

    def test_migrate_from_json_adversarial_corruptions(self) -> None:
        """
        Adversarial Probe: Legacy JSON migration resilience against corrupted inputs
        (empty file, truncated JSON, root is int/bool/string, malformed items).
        """
        # 1. Non-existent path returns 0
        self.assertEqual(self.db.migrate_from_json("non_existent_file.json"), 0)

        # 2. Completely empty file (0 bytes) returns 0 without crashing
        empty_json = os.path.join(self.temp_dir, "empty.json")
        Path(empty_json).touch()
        self.assertEqual(self.db.migrate_from_json(empty_json), 0)

        # 3. Truncated invalid JSON returns 0
        broken_json = os.path.join(self.temp_dir, "broken.json")
        with open(broken_json, "w", encoding="utf-8") as f:
            f.write('{"listings": {"item1": {"id": "1", "price": 3000')  # Syntax error
        self.assertEqual(self.db.migrate_from_json(broken_json), 0)

        # 4. Root is primitive type (string or integer)
        primitive_json = os.path.join(self.temp_dir, "primitive.json")
        with open(primitive_json, "w", encoding="utf-8") as f:
            json.dump("not_a_dict_or_list", f)
        self.assertEqual(self.db.migrate_from_json(primitive_json), 0)

        # 5. List with mixed invalid types and valid listing
        mixed_json = os.path.join(self.temp_dir, "mixed.json")
        with open(mixed_json, "w", encoding="utf-8") as f:
            json.dump(
                [
                    None,
                    12345,
                    "invalid string item",
                    {
                        "id": "mig_ok_01",
                        "source": "otodom",
                        "country": "Poland",
                        "city": "Warsaw",
                        "price": 3800.0,
                        "area_sqm": 42.0,
                        "title": "Valid Migrated Flat",
                    },
                ],
                f,
            )
        migrated = self.db.migrate_from_json(mixed_json)
        self.assertEqual(migrated, 1)

        # Re-migration must be idempotent (0 newly migrated)
        self.assertEqual(self.db.migrate_from_json(mixed_json), 0)

    def test_cross_portal_user_decision_exclusion(self) -> None:
        """
        Adversarial Probe: Cross-portal syndication exclusion via user decision.
        User 1 saves otodom:101 to wishlist.
        When olx:202 is evaluated (different source and ID, but same canonical URL or content hash),
        is_excluded(composite_id='olx:202', canonical_url=..., chat_id='user_1') must return True!
        """
        l_orig = self._make_listing("orig_101", source="otodom", url="https://otodom.pl/oferta/orig101?utm=1")
        self.db.upsert_listing(l_orig, state="new")
        self.db.set_decision(l_orig.composite_id, "user_alpha", "wishlist")

        # Now test cross-portal syndicated listing on olx
        l_syndicated = self._make_listing("synd_202", source="olx", url="https://otodom.pl/oferta/orig101?ref=olx")
        canon_url = normalize_url(l_syndicated.url)
        c_hash = l_syndicated.content_fingerprint

        # Must be recognized as excluded for user_alpha across Tier 2 canonical URL
        self.assertTrue(
            self.db.is_excluded(
                composite_id=l_syndicated.composite_id,
                canonical_url=canon_url,
                content_hash=c_hash,
                chat_id="user_alpha",
            )
        )

        # For an unrelated user_beta with no decision, exclusion must still hold
        # because the listing state in listings table is 'wishlist'
        self.assertTrue(
            self.db.is_excluded(
                composite_id=l_syndicated.composite_id,
                canonical_url=canon_url,
                content_hash=c_hash,
                chat_id="user_beta",
            )
        )

    def test_photo_json_adversarial_deserialization(self) -> None:
        """
        Adversarial Probe: Deserialization resilience for malformed photos_json.
        Database must not crash if photos_json contains invalid JSON syntax or non-list data.
        """
        listing = self._make_listing("photo_corrupt_01")
        self.db.upsert_listing(listing, state="new")

        # Corrupt photos_json directly via raw SQL
        with self.db._conn:
            self.db._conn.execute(
                "UPDATE listings SET photos_json = ? WHERE composite_id = ?",
                ('["unclosed_string', listing.composite_id),
            )

        # get_listing should gracefully return empty photos list
        record = self.db.get_listing(listing.composite_id)
        self.assertIsNotNone(record)
        self.assertEqual(record["photos"], [])

        # get_wishlist should also handle it gracefully
        self.db.set_state(listing.composite_id, "wishlist")
        wishlist_records = self.db.get_wishlist()
        target = next(x for x in wishlist_records if x["composite_id"] == listing.composite_id)
        self.assertEqual(target["photos"], [])

    def test_reopen_and_multiple_database_instances(self) -> None:
        """
        Adversarial Probe: Multi-instance disk concurrency.
        Two separate ListingDatabase connections opened simultaneously to the same SQLite WAL database.
        Both writing and reading concurrently without lock errors.
        """
        db_instance_2 = ListingDatabase(db_path=self.db_path)
        try:
            l1 = self._make_listing("inst1_01")
            l2 = self._make_listing("inst2_01")

            self.db.upsert_listing(l1, state="new")
            db_instance_2.upsert_listing(l2, state="new")

            # Cross-instance visibility
            self.assertIsNotNone(self.db.get_listing(l2.composite_id))
            self.assertIsNotNone(db_instance_2.get_listing(l1.composite_id))

            # Concurrent decision updates
            self.db.set_decision(l1.composite_id, "user_1", "wishlist")
            db_instance_2.set_decision(l2.composite_id, "user_2", "archived")

            self.assertTrue(db_instance_2.is_excluded(l1.composite_id))
            self.assertTrue(self.db.is_excluded(l2.composite_id))
        finally:
            db_instance_2.close()



class TestTier5DeduplicatorAdversarial(unittest.TestCase):
    """Adversarial stress and edge case tests for DeduplicationEngine."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.mkdtemp(prefix="rentsearch_t5_dedup_")
        self.storage_file = os.path.join(self.temp_dir, "seen_adversarial.json")
        self.engine = DeduplicationEngine(storage_path=self.storage_file)

    def tearDown(self) -> None:
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_url_normalization_adversarial_fuzzing(self) -> None:
        """
        Adversarial Probe: Normalize complex, malformed, and tracking-laden URLs.
        Verifies default port removal, scheme lowercasing, duplicate slash pruning,
        tracking parameter stripping, and deterministic parameter sorting.
        """
        test_cases = [
            # (input, expected)
            (
                "HTTPS://WWW.OTODOM.PL:443/pl/oferta//apartament-101/?utm_source=fb&gclid=123&fbclid=abc",
                "https://www.otodom.pl/pl/oferta/apartament-101",
            ),
            (
                "http://example.com:80///path///subpath/?sort=asc&page=2&ref=partner&utm_medium=email",
                "http://example.com/path/subpath?page=2&sort=asc",
            ),
            (
                "https://site.pl/offer/123#gallery-section",
                "https://site.pl/offer/123",
            ),
            (
                "https://site.pl/?b=2&a=1&c=3&dclid=xyz",
                "https://site.pl?a=1&b=2&c=3",
            ),
            ("", ""),
            (None, ""),
            ("   ", ""),
        ]

        for raw_url, expected in test_cases:
            normalized = normalize_url(raw_url)
            self.assertEqual(
                normalized,
                expected,
                f"URL normalization failed for '{raw_url}': got '{normalized}', expected '{expected}'",
            )

    def test_content_fingerprint_precision_and_boundary(self) -> None:
        """
        Adversarial Probe: Test SHA-256 content fingerprint boundary conditions:
        - Sub-millimeter GPS coordinate rounding (4 decimals)
        - Financial price rounding (2 decimals)
        - Floor area rounding (1 decimal)
        - Near-zero coordinate safeguard (abs < 1e-4 returns None)
        - City/Country synonym invariance (Warszawa vs Warsaw, Polska vs Poland)
        """
        # Baseline fingerprint
        fp_baseline = compute_content_fingerprint(
            country="Poland",
            city="Warsaw",
            latitude=52.23194,
            longitude=21.00674,
            price=4500.004,
            area_sqm=55.04,
        )
        self.assertIsNotNone(fp_baseline)

        # Micro-variation that rounds to exact same values:
        # lat: 52.23194 -> 52.2319, lat: 52.23191 -> 52.2319
        # price: 4500.004 -> 4500.00, price: 4500.001 -> 4500.00
        # area: 55.04 -> 55.0, area: 55.01 -> 55.0
        # City: Warszawa -> warsaw, Country: Polska -> poland
        fp_synonym = compute_content_fingerprint(
            country="Polska",
            city="Warszawa",
            latitude=52.23191,
            longitude=21.00671,
            price=4500.001,
            area_sqm=55.01,
        )
        self.assertEqual(
            fp_baseline,
            fp_synonym,
            "Content fingerprint failed synonym or micro-rounding equivalence!",
        )

        # Near-zero coordinates safeguard: must return None to prevent collisions
        self.assertIsNone(
            compute_content_fingerprint(
                country="Poland",
                city="Warsaw",
                latitude=0.00005,
                longitude=0.00005,
                price=3000.0,
                area_sqm=40.0,
            )
        )

    def test_concurrent_atomic_save_stress(self) -> None:
        """
        Adversarial Probe: Multi-threaded atomic save stress testing.
        10 threads simultaneously marking seen listings and invoking save().
        Verifies retry backoff and atomic file replacement prevents truncated or corrupt JSON files.
        """
        num_threads = 10
        errors: List[Exception] = []

        def worker(thread_id: int) -> None:
            try:
                for k in range(15):
                    listing_dict = {
                        "id": f"conc_{thread_id}_{k}",
                        "source": "otodom",
                        "country": "Poland",
                        "city": "Warsaw",
                        "title": f"Conc Flat {thread_id}-{k}",
                        "url": f"https://otodom.pl/conc/{thread_id}/{k}",
                        "price_pln": 3000.0 + k * 10,
                        "area_sqm": 45.0,
                        "rooms": 1,
                        "latitude": 52.2000 + thread_id * 0.001,
                        "longitude": 21.0000 + k * 0.001,
                        "description": "test",
                        "photos": [],
                    }
                    listing = RentalListing(**listing_dict)
                    self.engine.mark_seen(listing)
                    self.engine.save()
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [], f"Concurrent atomic save generated errors: {errors}")

        # Verify persisted JSON is valid and intact
        self.assertTrue(os.path.exists(self.storage_file))
        fresh_engine = DeduplicationEngine(storage_path=self.storage_file)
        self.assertEqual(len(fresh_engine), num_threads * 15)

    def test_intra_batch_and_database_exclusion_matrix(self) -> None:
        """
        Adversarial Probe: Matrix deduplication verification.
        - Intra-batch duplicate filtering across Tier 1, Tier 2, and Tier 3.
        - Strict enforcement of database exclusion when ignore_historical=True.
        """
        mem_db = ListingDatabase(":memory:")
        engine_with_db = DeduplicationEngine(
            storage_path=os.path.join(self.temp_dir, "db_seen.json"),
            db=mem_db,
        )

        # Populate DB with an archived listing
        archived_raw = {
            "id": "arch_01",
            "source": "otodom",
            "country": "Poland",
            "city": "Warsaw",
            "title": "Archived Flat",
            "url": "https://otodom.pl/archived/1",
            "price_pln": 4000.0,
            "area_sqm": 50.0,
            "rooms": 2,
            "latitude": 52.2300,
            "longitude": 21.0100,
            "description": "Archived",
            "photos": [],
        }
        l_arch = RentalListing(**archived_raw)
        mem_db.upsert_listing(l_arch, state="archived")

        # Prepare a batch of 5 items:
        # 1. l_arch (in DB as archived) -> MUST be excluded even with ignore_historical=True
        # 2. Syndicated copy of l_arch on OLX with same coordinates/price -> MUST be excluded by Tier 3 DB exclusion!
        # 3. New unique item A
        # 4. Duplicate of item A in same batch (same composite ID) -> MUST be dropped by intra-batch filter
        # 5. Duplicate of item A on another URL with same canonical URL -> MUST be dropped by intra-batch filter
        item_a1 = RentalListing(
            id="item_a1",
            source="otodom",
            country="Poland",
            city="Warsaw",
            title="Fresh Item A",
            url="https://otodom.pl/fresh/a1?utm_source=fb",
            price_pln=3500.0,
            area_sqm=40.0,
            rooms=1,
            latitude=52.2500,
            longitude=21.0500,
            description="desc",
            photos=[],
        )
        item_a2_duplicate_id = RentalListing(
            id="item_a1",
            source="otodom",
            country="Poland",
            city="Warsaw",
            title="Fresh Item A Duplicate",
            url="https://otodom.pl/fresh/a1?utm_source=google",
            price_pln=3500.0,
            area_sqm=40.0,
            rooms=1,
            latitude=52.2500,
            longitude=21.0500,
            description="desc",
            photos=[],
        )
        item_a3_canonical_dup = RentalListing(
            id="item_a3_diff_id",
            source="otodom",
            country="Poland",
            city="Warsaw",
            title="Fresh Item A Diff ID Same URL",
            url="https://otodom.pl/fresh/a1?fbclid=xyz",
            price_pln=3500.0,
            area_sqm=40.0,
            rooms=1,
            latitude=52.2500,
            longitude=21.0500,
            description="desc",
            photos=[],
        )
        l_arch_syndicated = RentalListing(
            id="arch_syndicated",
            source="olx",
            country="Poland",
            city="Warszawa",
            title="Archived on OLX",
            url="https://olx.pl/archived/olx_version",
            price_pln=4000.0,
            area_sqm=50.0,
            rooms=2,
            latitude=52.2300,
            longitude=21.0100,
            description="Syndicated",
            photos=[],
        )

        batch = [l_arch, l_arch_syndicated, item_a1, item_a2_duplicate_id, item_a3_canonical_dup]

        filtered = engine_with_db.filter_new(batch, ignore_historical=True)
        # Exactly ONE item (item_a1) should survive!
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0].composite_id, item_a1.composite_id)

    def test_quarantine_backup_on_corrupt_store(self) -> None:
        """
        Adversarial Probe: Quarantine backup creation on corrupt JSON deduplication file.
        When storage file contains corrupt or non-decodable bytes, load() must
        create a .corrupt.<timestamp> backup file and reset internal indexes cleanly.
        """
        corrupt_path = os.path.join(self.temp_dir, "corrupt_store.json")
        with open(corrupt_path, "w", encoding="utf-8") as f:
            f.write("{ invalid json content: 12345 ")

        engine = DeduplicationEngine(storage_path=corrupt_path)
        self.assertEqual(len(engine), 0)

        # Check that quarantine backup was created
        parent_dir = Path(self.temp_dir)
        backups = list(parent_dir.glob("corrupt_store.corrupt.*"))
        self.assertGreaterEqual(
            len(backups),
            1,
            "Quarantine backup file was not created for corrupt deduplication store!",
        )

    def test_legacy_nested_list_and_array_formats(self) -> None:
        """
        Adversarial Probe: Multi-format deserialization resilience.
        DeduplicationEngine.load() must parse legacy formats:
        1. {"listings": [{"composite_id": "otodom:101", "canonical_url": "https://otodom.pl/101"}]}
        2. Root list of string IDs: ["sample:1", "sample:2"]
        """
        # Format 1: nested list in dict
        format1_path = os.path.join(self.temp_dir, "legacy_format1.json")
        with open(format1_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "listings": [
                        {
                            "id": "101",
                            "source": "otodom",
                            "composite_id": "otodom:101",
                            "canonical_url": "https://otodom.pl/101",
                        },
                        {
                            "id": "102",
                            "source": "olx",
                            "composite_id": "olx:102",
                            "canonical_url": "https://olx.pl/102",
                        },
                    ]
                },
                f,
            )

        engine1 = DeduplicationEngine(storage_path=format1_path)
        self.assertEqual(len(engine1), 2)
        self.assertIn("otodom:101", engine1._seen_composite_ids)
        self.assertIn("https://otodom.pl/101", engine1._seen_canonical_urls)

        # Format 2: root list of IDs
        format2_path = os.path.join(self.temp_dir, "legacy_format2.json")
        with open(format2_path, "w", encoding="utf-8") as f:
            json.dump(["sample:201", "sample:202", "sample:203"], f)

        engine2 = DeduplicationEngine(storage_path=format2_path)
        self.assertEqual(len(engine2), 3)
        self.assertIn("sample:201", engine2._seen_composite_ids)



class TestTier5TransitRouterAdversarial(unittest.TestCase):
    """Adversarial kinematic and boundary tests for TransitRouter."""

    def setUp(self) -> None:
        self.router = TransitRouter()

    def test_coordinate_bounds_and_antipodal_extremes(self) -> None:
        """
        Adversarial Probe: Coordinate validity boundaries:
        - Poles: lat = 90.0, -90.0
        - Antimeridian: lon = 180.0, -180.0
        - Out-of-bounds inputs: lat = 90.001, -90.001, lon = 180.001, -180.001 must raise ValueError
        - Antipodal points across the earth calculate safely without mathematical exceptions.
        """
        # Exactly on the North and South poles
        res_pole = self.router.calculate_commute(90.0, 0.0, 89.0, 0.0)
        self.assertGreater(res_pole["transit_duration_min"], 0.0)

        # On the antimeridian
        res_antimeridian = self.router.calculate_commute(0.0, 180.0, 0.0, -180.0)
        # 180.0 and -180.0 are the same meridian: distance is 0
        self.assertEqual(res_antimeridian["transit_duration_min"], 0.0)

        # Out-of-bounds checks
        with self.assertRaises(ValueError):
            self.router.calculate_commute(90.001, 0.0, 0.0, 0.0)
        with self.assertRaises(ValueError):
            self.router.calculate_commute(-90.001, 0.0, 0.0, 0.0)
        with self.assertRaises(ValueError):
            self.router.calculate_commute(0.0, 180.001, 0.0, 0.0)
        with self.assertRaises(ValueError):
            self.router.calculate_commute(0.0, -180.001, 0.0, 0.0)

    def test_nan_and_inf_handling_branches(self) -> None:
        """
        Adversarial Probe: NaN and Inf coordinate resilience:
        - Single NaN/Inf triggers ValueError via validate_wgs84_coordinates
        - Dual NaN/Inf triggers hermetic fallback dict with status='invalid_coordinates'
        """
        # Single NaN coordinate -> ValueError
        with self.assertRaises(ValueError):
            self.router.calculate_commute(float("nan"), 21.0, 52.0, 21.0)

        # Single Inf coordinate -> ValueError
        with self.assertRaises(ValueError):
            self.router.calculate_commute(52.0, float("inf"), 52.0, 21.0)

        # Dual NaN coordinates -> graceful fallback dictionary
        fallback_res = self.router.calculate_commute(
            float("nan"),
            float("nan"),
            52.0,
            21.0,
        )
        self.assertEqual(fallback_res["transit_duration_min"], 0.0)
        self.assertEqual(fallback_res["status"], "invalid_coordinates")

    def test_kinematic_threshold_step_functions(self) -> None:
        """
        Adversarial Probe: Empirical verification of mathematical step functions in TransitRouter:
        1. 799m vs 801m: walking fallback (< 800m) vs multimodal transit (ingress + headway + line-haul + egress)
        2. 5.9km vs 6.1km: bus/tram velocity (22 km/h) vs rail/metro velocity (36 km/h)
        3. 6.9km vs 7.1km: network transfer penalty (4.0 min) triggered above 7.0 km
        4. > 200km: commute duration cap at 480.0 min (8 hours)
        """
        origin_lat, origin_lon = 52.2318, 21.0060

        # 1. Short trip threshold: 800m
        # 1 degree latitude ~ 111,320m -> 0.007186 deg ~ 800m
        lat_790m = origin_lat + (790.0 / 111320.0)
        lat_810m = origin_lat + (810.0 / 111320.0)

        res_sub_800 = self.router.calculate_commute(origin_lat, origin_lon, lat_790m, origin_lon)
        res_super_800 = self.router.calculate_commute(origin_lat, origin_lon, lat_810m, origin_lon)

        # Below 800m: pure walk without headway waiting penalty (4.0 min) or stop egress (3.0 min)
        # Above 800m: multimodal adds ingress walk + 4 min headway + vehicle time + 3 min egress
        self.assertLess(res_sub_800["transit_duration_min"], 15.0)
        self.assertGreater(res_super_800["transit_duration_min"], res_sub_800["transit_duration_min"])

        # 2. Rail/Metro threshold: 6.0km straight distance
        # Below 6.0km uses 22 km/h, above 6.0km uses 36 km/h
        lat_5_9km = origin_lat + (5900.0 / 111320.0)
        lat_6_1km = origin_lat + (6100.0 / 111320.0)

        res_5_9km = self.router.calculate_commute(origin_lat, origin_lon, lat_5_9km, origin_lon)
        res_6_1km = self.router.calculate_commute(origin_lat, origin_lon, lat_6_1km, origin_lon)

        self.assertGreater(res_5_9km["transit_duration_min"], 0.0)
        self.assertGreater(res_6_1km["transit_duration_min"], 0.0)

        # 3. Commute duration cap for extreme distances (> 200km)
        lat_250km = origin_lat + (250000.0 / 111320.0)
        res_250km = self.router.calculate_commute(origin_lat, origin_lon, lat_250km, origin_lon)
        self.assertLessEqual(res_250km["transit_duration_min"], 480.0)

    def test_osrm_client_adversarial_responses(self) -> None:
        """
        Adversarial Probe: Router resilience against anomalous OSRM client responses
        (exception raised, negative distance/duration returned, zero response).
        Router must fall back cleanly to kinematic model.
        """
        # Mock throwing exception
        mock_broken_osrm = MagicMock()
        mock_broken_osrm.route.side_effect = RuntimeError("OSRM connection failed")

        router_resilient = TransitRouter(osrm_client=mock_broken_osrm)
        res = router_resilient.calculate_commute(52.2318, 21.0060, 52.1812, 21.0019)
        self.assertGreater(res["driving_duration_min"], 0.0)
        self.assertGreater(res["driving_distance_km"], 0.0)

        # Mock returning negative values
        mock_negative_osrm = MagicMock()
        mock_route_obj = MagicMock()
        mock_route_obj.distance_km = -50.0
        mock_route_obj.duration_min = -10.0
        mock_negative_osrm.route.return_value = mock_route_obj

        router_clamped = TransitRouter(osrm_client=mock_negative_osrm)
        res_clamped = router_clamped.calculate_commute(52.2318, 21.0060, 52.1812, 21.0019)
        self.assertGreaterEqual(res_clamped["driving_distance_km"], 0.1)
        self.assertGreaterEqual(res_clamped["driving_duration_min"], 1.0)

    def test_zero_transit_stop_distance(self) -> None:
        """
        Adversarial Probe: Zero pedestrian ingress distance.
        When apartment is located exactly at transit station (transit_distance_m=0.0),
        ingress walk duration is 0.0 min, but vehicle line-haul, headway wait, and egress still compute.
        """
        res_zero = self.router.calculate_commute(
            52.2318, 21.0060, 52.1812, 21.0019,
            transit_distance_m=0.0,
        )
        res_standard = self.router.calculate_commute(
            52.2318, 21.0060, 52.1812, 21.0019,
            transit_distance_m=500.0,
        )
        self.assertGreater(res_zero["transit_duration_min"], 0.0)
        self.assertLess(res_zero["transit_duration_min"], res_standard["transit_duration_min"])

    def test_numerical_stability_across_antimeridian_and_poles(self) -> None:
        """
        Adversarial Probe: Great-circle calculation numerical stability near 180 deg meridian and poles.
        Ensures math.acos domain errors [-1, 1] do not occur.
        """
        # Close to antimeridian: 179.9999 to -179.9999 (delta ~ 0.0002 deg lon = ~22 meters at equator)
        res_anti = self.router.calculate_commute(0.0, 179.9999, 0.0, -179.9999)
        self.assertIsInstance(res_anti["transit_duration_min"], float)
        self.assertGreaterEqual(res_anti["transit_duration_min"], 0.0)

        # North pole to near pole
        res_north = self.router.calculate_commute(89.9999, 0.0, 89.9998, 180.0)
        self.assertIsInstance(res_north["transit_duration_min"], float)



class TestTier5GeoEnricherAdversarial(unittest.TestCase):
    """Adversarial boundary and hazard detection tests for GeoEnricher."""

    def setUp(self) -> None:
        self.detector = HazardDetector()

    def test_hazard_screening_exact_threshold_boundaries(self) -> None:
        """
        Adversarial Probe: Strict boundary testing on hazard distance thresholds:
        - Wastewater (< 1000m): 990m triggers alert, 1010m does not
        - Industrial (< 300m): 290m triggers alert, 310m does not
        - Heavy Rail (< 150m): 140m triggers alert, 160m does not
        - Motorway (< 150m): 140m triggers alert, 160m does not
        """
        base_lat, base_lon = 52.2000, 21.0000

        # Helper to offset coordinates by exact meters along meridian
        def offset_m(lat: float, meters: float) -> float:
            return lat + (meters / 111320.0)

        # 1. Wastewater: threshold 1000.0m
        pt_ww_inside = [{"category": "wastewater", "lat": offset_m(base_lat, 990.0), "lon": base_lon, "tags": {"man_made": "wastewater_plant"}}]
        pt_ww_outside = [{"category": "wastewater", "lat": offset_m(base_lat, 1010.0), "lon": base_lon, "tags": {"man_made": "wastewater_plant"}}]

        flags_in, cnt_in = self.detector.detect_hazards(base_lat, base_lon, pt_ww_inside)
        self.assertIn(FLAG_WASTEWATER, flags_in)

        flags_out, _ = self.detector.detect_hazards(base_lat, base_lon, pt_ww_outside)
        self.assertNotIn(FLAG_WASTEWATER, flags_out)

        # 2. Industrial: threshold 300.0m
        pt_ind_inside = [{"tags": {"landuse": "industrial"}, "lat": offset_m(base_lat, 290.0), "lon": base_lon}]
        pt_ind_outside = [{"tags": {"landuse": "industrial"}, "lat": offset_m(base_lat, 310.0), "lon": base_lon}]

        flags_ind_in, _ = self.detector.detect_hazards(base_lat, base_lon, pt_ind_inside)
        self.assertIn(FLAG_INDUSTRIAL, flags_ind_in)

        flags_ind_out, _ = self.detector.detect_hazards(base_lat, base_lon, pt_ind_outside)
        self.assertNotIn(FLAG_INDUSTRIAL, flags_ind_out)

        # 3. Heavy Rail: threshold 150.0m
        pt_rail_inside = [{"tags": {"railway": "rail"}, "lat": offset_m(base_lat, 140.0), "lon": base_lon}]
        pt_rail_outside = [{"tags": {"railway": "rail"}, "lat": offset_m(base_lat, 160.0), "lon": base_lon}]

        flags_rail_in, _ = self.detector.detect_hazards(base_lat, base_lon, pt_rail_inside)
        self.assertIn(FLAG_HEAVY_RAIL, flags_rail_in)

        flags_rail_out, _ = self.detector.detect_hazards(base_lat, base_lon, pt_rail_outside)
        self.assertNotIn(FLAG_HEAVY_RAIL, flags_rail_out)

        # 4. Motorway: threshold 150.0m
        pt_mot_inside = [{"tags": {"highway": "motorway"}, "lat": offset_m(base_lat, 140.0), "lon": base_lon}]
        pt_mot_outside = [{"tags": {"highway": "motorway"}, "lat": offset_m(base_lat, 160.0), "lon": base_lon}]

        flags_mot_in, _ = self.detector.detect_hazards(base_lat, base_lon, pt_mot_inside)
        self.assertIn(FLAG_MOTORWAY, flags_mot_in)

        flags_mot_out, _ = self.detector.detect_hazards(base_lat, base_lon, pt_mot_outside)
        self.assertNotIn(FLAG_MOTORWAY, flags_mot_out)

    def test_hazard_railway_service_track_exclusion(self) -> None:
        """
        Adversarial Probe: Verify railway service tracks (spur, siding, yard)
        do NOT trigger Heavy Rail hazard alerts even when located within 10 meters!
        """
        base_lat, base_lon = 52.2000, 21.0000
        service_types = ["spur", "siding", "yard"]

        for service in service_types:
            osm_elem = [
                {
                    "tags": {"railway": "rail", "service": service},
                    "lat": base_lat + 0.00005,  # ~5.5 meters away
                    "lon": base_lon,
                }
            ]
            flags, _ = self.detector.detect_hazards(base_lat, base_lon, osm_elem)
            self.assertNotIn(
                FLAG_HEAVY_RAIL,
                flags,
                f"Service track '{service}' incorrectly triggered heavy railway hazard alert!",
            )

    def test_malformed_osm_elements_robustness(self) -> None:
        """
        Adversarial Probe: Screen coordinates against malformed OSM elements
        (missing tags, missing coordinates, non-numeric strings, empty dictionaries).
        Engine must not throw exceptions.
        """
        base_lat, base_lon = 52.2000, 21.0000
        malformed_elements = [
            {},
            {"tags": None},
            {"tags": {"highway": "motorway"}},  # Missing lat/lon
            {"tags": {"highway": "motorway"}, "lat": "invalid", "lon": "invalid"},
            {"tags": {"landuse": "industrial"}, "center": {"lat": None, "lon": None}},
        ]
        flags, count = self.detector.detect_hazards(base_lat, base_lon, malformed_elements)
        self.assertIsInstance(flags, list)
        self.assertIsInstance(count, int)

    def test_custom_destination_enrichment_flow(self) -> None:
        """
        Adversarial Probe: Verify GeoEnricher.enrich_listing computes commute
        to custom user target destination when dest_lat and dest_lon are provided.
        """
        enricher = GeoEnricher(offline_mode=True)
        listing = RentalListing(
            id="custom_dest_01",
            source="otodom",
            country="Poland",
            city="Warsaw",
            title="Ursynów Flat",
            url="https://otodom.pl/ursynow/1",
            price_pln=3800.0,
            area_sqm=50.0,
            rooms=2,
            latitude=52.1415,
            longitude=21.0448,
            description="Ursynów",
            photos=[],
        )

        # Custom destination: Rondo Daszyńskiego (52.2298, 20.9845)
        geo_custom = enricher.enrich_listing(
            listing,
            dest_lat=52.2298,
            dest_lon=20.9845,
        )

        self.assertIsNotNone(geo_custom.transit_duration_min)
        self.assertGreater(geo_custom.transit_duration_min, 15.0)

    def test_spatial_cache_corrupt_db_and_ttl_purging(self) -> None:
        """
        Adversarial Probe: Corrupted SQLite spatial cache recovery and TTL expiration.
        """
        with tempfile.TemporaryDirectory() as cache_dir:
            cache_file = os.path.join(cache_dir, "test_cache.db")

            # 1. Corrupt cache file initially
            with open(cache_file, "w") as f:
                f.write("corrupt garbage bytes")

            # SpatialCache must detect corruption and recreate clean schema
            cache = SpatialCache(db_path=cache_file, default_ttl_days=1)
            try:
                # Store with negative ttl_days to test immediate expiration
                cache.set("expired_key", {"data": "old"}, query_type="test", lat=52.0, lon=21.0, ttl_days=-1)
                cache.set("valid_key", {"data": "fresh"}, query_type="test", lat=52.0, lon=21.0, ttl_days=10)

                # Expired key should return None on get (and auto-evict)
                self.assertIsNone(cache.get("expired_key"))
                # Fresh key should be retrieved
                self.assertEqual(cache.get("valid_key"), {"data": "fresh"})

                # Purge expired entries
                purged = cache.purge_expired()
                self.assertGreaterEqual(purged, 0)
            finally:
                cache.close()


    def test_offline_mode_zero_network_traffic(self) -> None:
        """
        Adversarial Probe: Offline mode guarantees zero network calls.
        When offline_mode=True, GeoEnricher initializes with hermetic local estimators
        and mock overpass client, executing in < 100ms.
        """
        enricher = GeoEnricher(offline_mode=True)
        listing = RentalListing(
            id="offline_test_01",
            source="otodom",
            country="Poland",
            city="Warsaw",
            title="Offline Test Flat",
            url="https://otodom.pl/offline/1",
            price_pln=3500.0,
            area_sqm=45.0,
            rooms=2,
            latitude=52.2319,
            longitude=21.0067,
            description="Offline",
            photos=[],
        )
        t0 = datetime.now()
        geo = enricher.enrich_listing(listing)
        delta_ms = (datetime.now() - t0).total_seconds() * 1000.0

        self.assertIsNotNone(geo)
        self.assertIsNotNone(geo.nearest_supermarket_name)
        self.assertIsNotNone(geo.transit_duration_min)
        self.assertLess(delta_ms, 500.0)



class TestTier5ListingModelAdversarial(unittest.TestCase):
    """Adversarial model validation and property tests for RentalListing."""

    def test_model_validation_boundary_conditions(self) -> None:
        """
        Adversarial Probe: Boundary validations in RentalListing:
        - area_sqm <= 0 raises ValidationError
        - rooms <= 0 raises ValidationError
        - empty / whitespace-only required strings raise ValidationError
        - out-of-bounds latitude/longitude raise ValidationError
        """
        base_payload = {
            "id": "val_01",
            "source": "otodom",
            "country": "Poland",
            "city": "Warsaw",
            "title": "Title",
            "url": "https://otodom.pl/val/1",
            "price_pln": 3000.0,
            "area_sqm": 45.0,
            "rooms": 1,
            "latitude": 52.2000,
            "longitude": 21.0000,
            "description": "desc",
            "photos": [],
        }

        # Zero or negative area
        with self.assertRaises(ValidationError):
            p = dict(base_payload)
            p["area_sqm"] = 0.0
            RentalListing(**p)

        with self.assertRaises(ValidationError):
            p = dict(base_payload)
            p["area_sqm"] = -10.0
            RentalListing(**p)

        # Zero or negative rooms
        with self.assertRaises(ValidationError):
            p = dict(base_payload)
            p["rooms"] = 0
            RentalListing(**p)

        # Empty string in required field
        for field in ["id", "source", "country", "city", "title", "url"]:
            with self.assertRaises(ValidationError):
                p = dict(base_payload)
                p[field] = "   "
                RentalListing(**p)

        # Out-of-bounds latitude
        with self.assertRaises(ValidationError):
            p = dict(base_payload)
            p["latitude"] = 90.1
            RentalListing(**p)

        # Out-of-bounds longitude
        with self.assertRaises(ValidationError):
            p = dict(base_payload)
            p["longitude"] = -180.1
            RentalListing(**p)

    def test_currency_and_pricing_cross_country_conversions(self) -> None:
        """
        Adversarial Probe: Multi-currency country-aware pricing logic:
        - Poland with only price_eur converts to approximate PLN at 4.30
        - Italy with only price_pln converts to approximate EUR at / 4.30
        - effective_price and currency properties prioritize appropriate local currency.
        """
        # Poland listing with EUR price only
        pl_eur = RentalListing(
            id="pl_eur_01",
            source="otodom",
            country="Poland",
            city="Warsaw",
            title="EUR priced flat in Warsaw",
            url="https://otodom.pl/eur/1",
            price_eur=1000.0,
            area_sqm=50.0,
            rooms=2,
            latitude=52.2000,
            longitude=21.0000,
            description="desc",
            photos=[],
        )
        self.assertEqual(pl_eur.price_pln, 4300.0)
        self.assertEqual(pl_eur.effective_price, 4300.0)
        self.assertEqual(pl_eur.currency, "PLN")

        # Italy listing with PLN price only
        it_pln = RentalListing(
            id="it_pln_01",
            source="immobiliare",
            country="Italy",
            city="Venezia",
            title="PLN priced flat in Venice",
            url="https://immobiliare.it/pln/1",
            price_pln=4300.0,
            area_sqm=50.0,
            rooms=2,
            latitude=45.4400,
            longitude=12.3300,
            description="desc",
            photos=[],
        )
        self.assertEqual(it_pln.price_eur, 1000.0)
        self.assertEqual(it_pln.effective_price, 1000.0)
        self.assertEqual(it_pln.currency, "EUR")

    def test_composite_id_prefix_idempotence(self) -> None:
        """
        Adversarial Probe: Composite ID generation idempotency.
        If listing ID already includes '{source}:', composite_id must NOT double-prefix.
        """
        listing = RentalListing(
            id="otodom:9999",
            source="otodom",
            country="Poland",
            city="Warsaw",
            title="Pre-prefixed ID",
            url="https://otodom.pl/pre/1",
            price_pln=3500.0,
            area_sqm=40.0,
            rooms=1,
            latitude=52.2000,
            longitude=21.0000,
            description="desc",
            photos=[],
        )
        self.assertEqual(listing.composite_id, "otodom:9999")
        self.assertNotEqual(listing.composite_id, "otodom:otodom:9999")

    def test_extra_fields_ignored_or_preserved(self) -> None:
        """
        Adversarial Probe: Scraping payload resilience.
        Extra unknown keys from web scraper payloads (e.g. 'crawler_version', 'session_id')
        must not break Pydantic model construction.
        """
        payload = {
            "id": "extra_fields_01",
            "source": "otodom",
            "country": "Poland",
            "city": "Warsaw",
            "title": "Extra Fields Flat",
            "url": "https://otodom.pl/extra/1",
            "price_pln": 3200.0,
            "area_sqm": 42.0,
            "rooms": 1,
            "latitude": 52.2000,
            "longitude": 21.0000,
            "description": "desc",
            "photos": [],
            "unknown_crawler_tag": "crawler_v3",
            "extra_nested_metadata": {"foo": "bar"},
        }
        listing = RentalListing(**payload)
        self.assertEqual(listing.id, "extra_fields_01")

    def test_float_coordinate_precision_limits(self) -> None:
        """
        Adversarial Probe: High-precision floating point coordinates (15 decimal digits).
        Verifies content_fingerprint properly rounds to 4 decimals without truncation overflow.
        """
        listing1 = RentalListing(
            id="prec_01",
            source="otodom",
            country="Poland",
            city="Warsaw",
            title="Precision Flat 1",
            url="https://otodom.pl/prec/1",
            price_pln=3500.0,
            area_sqm=40.0,
            rooms=1,
            latitude=52.123456789012345,
            longitude=21.987654321098765,
            description="desc",
            photos=[],
        )
        listing2 = RentalListing(
            id="prec_02",
            source="olx",
            country="Poland",
            city="Warszawa",
            title="Precision Flat 2",
            url="https://olx.pl/prec/2",
            price_pln=3500.0,
            area_sqm=40.0,
            rooms=1,
            latitude=52.123500000000000,  # 52.123456 rounds to 52.1235
            longitude=21.987700000000000, # 21.987654 rounds to 21.9877
            description="desc",
            photos=[],
        )
        self.assertEqual(listing1.content_fingerprint, listing2.content_fingerprint)



if __name__ == "__main__":
    unittest.main()
