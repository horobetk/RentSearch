"""
Tests for Milestone 2: SQLite Persistence & Lifecycle State Management.
Validates schema creation, WAL mode, upsert idempotency, state protection invariants,
3-tier exclusion matching, DeduplicationEngine integration, multi-threaded concurrency,
and legacy JSON migration.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path

from src.deduplication.deduplicator import DeduplicationEngine, compute_content_fingerprint, normalize_url
from src.models.listing import EnrichedListing, GeoEnrichment, MultimodalAnalysis, RentalListing
from src.storage.listing_db import ListingDatabase


class TestListingDatabase(unittest.TestCase):
    """Unit and integration tests for ListingDatabase."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.mkdtemp(prefix="rentsearch_test_m2_")
        self.db_path = os.path.join(self.temp_dir, "test_rentsearch.db")
        self.db = ListingDatabase(db_path=self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _make_sample_listing(
        self,
        listing_id: str = "wa_01",
        source: str = "sample",
        city: str = "Warsaw",
        country: str = "Poland",
        price_pln: Optional[float] = None,
        area_sqm: Optional[float] = None,
        rooms: int = 2,
        lat: Optional[float] = None,
        lon: Optional[float] = None,
        url: Optional[str] = None,
    ) -> RentalListing:
        """Helper to create a valid RentalListing model with unique defaults per listing_id."""
        offset = (abs(hash(listing_id)) % 1000)
        final_price = price_pln if price_pln is not None else float(3500.0 + offset)
        final_area = area_sqm if area_sqm is not None else float(45.0 + (offset % 50))
        final_lat = lat if lat is not None else float(52.2297 + offset * 0.0001)
        final_lon = lon if lon is not None else float(21.0122 + offset * 0.0001)
        final_url = url if url is not None else f"https://rentsearch.local/listings/{listing_id}"

        return RentalListing(
            id=listing_id,
            source=source,
            country=country,
            city=city,
            title=f"Sample flat {listing_id} in {city}",
            url=final_url,
            price_pln=final_price,
            area_sqm=final_area,
            rooms=rooms,
            latitude=final_lat,
            longitude=final_lon,
            description="Lovely quiet flat with balcony",
            photos=["https://img.local/1.jpg", "https://img.local/2.jpg"],
        )

    def test_schema_creation_and_wal_mode(self) -> None:
        """Verifies tables, indexes, WAL journal mode, and foreign keys."""
        # 1. Journal mode must be WAL on disk database
        cursor = self.db._conn.cursor()
        cursor.execute("PRAGMA journal_mode;")
        journal_mode = cursor.fetchone()[0]
        self.assertEqual(journal_mode.lower(), "wal")

        # 2. Foreign keys must be enabled
        cursor.execute("PRAGMA foreign_keys;")
        fk_enabled = cursor.fetchone()[0]
        self.assertEqual(fk_enabled, 1)

        # 3. Tables exist
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
        tables = {row[0] for row in cursor.fetchall()}
        self.assertIn("listings", tables)
        self.assertIn("user_decisions", tables)

        # 4. Indexes exist
        cursor.execute("SELECT name FROM sqlite_master WHERE type='index';")
        indexes = {row[0] for row in cursor.fetchall()}
        self.assertIn("idx_listings_state", indexes)
        self.assertIn("idx_listings_canonical_url", indexes)
        self.assertIn("idx_listings_content_hash", indexes)
        self.assertIn("idx_listings_city_price", indexes)
        self.assertIn("idx_listings_wishlist_date", indexes)
        self.assertIn("idx_user_decisions_lookup", indexes)

    def test_in_memory_database(self) -> None:
        """Verifies in-memory (:memory:) initialization and operations."""
        mem_db = ListingDatabase(db_path=":memory:")
        self.assertEqual(mem_db.count_listings(), 0)
        listing = self._make_sample_listing("mem_01")
        mem_db.upsert_listing(listing)
        self.assertEqual(mem_db.count_listings(), 1)
        row = mem_db.get_listing("sample:mem_01")
        self.assertIsNotNone(row)
        self.assertEqual(row["id"], "mem_01")
        mem_db.close()

    def test_upsert_listing_idempotency_and_fields(self) -> None:
        """Verifies upserting a listing records all fields and is idempotent."""
        listing = self._make_sample_listing(
            listing_id="wa_02",
            price_pln=4200.0,
            area_sqm=50.0,
            url="https://otodom.pl/offer/wa02?utm_source=ad",
        )
        self.db.upsert_listing(listing, state="new")

        # Query back
        row = self.db.get_listing("sample:wa_02")
        self.assertIsNotNone(row)
        self.assertEqual(row["composite_id"], "sample:wa_02")
        self.assertEqual(row["id"], "wa_02")
        self.assertEqual(row["source"], "sample")
        self.assertEqual(row["price_pln"], 4200.0)
        self.assertEqual(row["effective_price"], 4200.0)
        self.assertEqual(row["currency"], "PLN")
        self.assertEqual(row["area_sqm"], 50.0)
        self.assertEqual(row["state"], "new")
        self.assertEqual(row["canonical_url"], "https://otodom.pl/offer/wa02")
        self.assertEqual(len(row["photos"]), 2)
        self.assertIn("https://img.local/1.jpg", row["photos"])
        self.assertIsNotNone(row["raw_json"])
        self.assertIn("wa_02", row["raw_json"])

        first_seen = row["first_seen_at"]
        last_seen = row["last_seen_at"]

        # Re-upsert with updated price
        listing.price_pln = 4300.0
        self.db.upsert_listing(listing, state="new")

        row2 = self.db.get_listing("sample:wa_02")
        self.assertEqual(self.db.count_listings(), 1)
        self.assertEqual(row2["price_pln"], 4300.0)
        self.assertEqual(row2["effective_price"], 4300.0)
        # first_seen_at preserved
        self.assertEqual(row2["first_seen_at"], first_seen)

    def test_state_protection_invariant_wishlist_and_archived(self) -> None:
        """
        CRITICAL INVARIANT TEST:
        If a listing already exists in 'wishlist' or 'archived' state, its state
        is NEVER overwritten back to 'new' when re-scraped/upserted.
        """
        listing = self._make_sample_listing("wa_inv")
        comp_id = listing.composite_id

        # 1. Initially upsert as 'new'
        self.db.upsert_listing(listing, state="new")
        row = self.db.get_listing(comp_id)
        self.assertEqual(row["state"], "new")

        # 2. User marks as 'wishlist'
        ok = self.db.set_state(comp_id, "wishlist")
        self.assertTrue(ok)
        row = self.db.get_listing(comp_id)
        self.assertEqual(row["state"], "wishlist")
        wishlist_timestamp = row["state_updated_at"]
        self.assertIsNotNone(wishlist_timestamp)

        # 3. Pipeline re-scrapes listing and calls upsert_listing(..., state="new")
        self.db.upsert_listing(listing, state="new")

        # 4. Invariant check: state MUST still be 'wishlist'
        row_after = self.db.get_listing(comp_id)
        self.assertEqual(row_after["state"], "wishlist")
        self.assertEqual(row_after["state_updated_at"], wishlist_timestamp)

        # 5. User marks as 'archived'
        ok = self.db.set_state(comp_id, "archived")
        self.assertTrue(ok)
        row_arch = self.db.get_listing(comp_id)
        self.assertEqual(row_arch["state"], "archived")
        archived_timestamp = row_arch["state_updated_at"]

        # 6. Pipeline re-scrapes listing again with state="new"
        self.db.upsert_listing(listing, state="new")

        # 7. Invariant check: state MUST still be 'archived'
        row_arch_after = self.db.get_listing(comp_id)
        self.assertEqual(row_arch_after["state"], "archived")
        self.assertEqual(row_arch_after["state_updated_at"], archived_timestamp)

    def test_set_decision_and_user_decisions(self) -> None:
        """Verifies recording user decisions updates both listings and user_decisions tables."""
        listing = self._make_sample_listing("dec_01")
        self.db.upsert_listing(listing, state="new")
        comp_id = listing.composite_id

        # Record decision
        success = self.db.set_decision(
            composite_id=comp_id,
            chat_id="chat_777",
            state="wishlist",
            notes="Sunny, close to metro",
        )
        self.assertTrue(success)

        # Verify listings table
        row = self.db.get_listing(comp_id)
        self.assertEqual(row["state"], "wishlist")

        # Verify user_decisions table directly
        cursor = self.db._conn.cursor()
        cursor.execute(
            "SELECT chat_id, composite_id, state, notes FROM user_decisions WHERE chat_id = ? AND composite_id = ?",
            ("chat_777", comp_id),
        )
        decision = cursor.fetchone()
        self.assertIsNotNone(decision)
        self.assertEqual(decision["chat_id"], "chat_777")
        self.assertEqual(decision["composite_id"], comp_id)
        self.assertEqual(decision["state"], "wishlist")
        self.assertEqual(decision["notes"], "Sunny, close to metro")

        # Non-existent composite_id returns False
        self.assertFalse(self.db.set_decision("invalid:id", "chat_777", "wishlist"))

        # Invalid state raises ValueError
        with self.assertRaises(ValueError):
            self.db.set_decision(comp_id, "chat_777", "invalid_state")

    def test_get_listing_by_composite_or_id(self) -> None:
        """Verifies get_listing retrieves listing by either composite_id or raw ID."""
        listing = self._make_sample_listing("lookup_01", source="otodom")
        self.db.upsert_listing(listing)

        # Look up by composite_id "otodom:lookup_01"
        by_comp = self.db.get_listing("otodom:lookup_01")
        self.assertIsNotNone(by_comp)
        self.assertEqual(by_comp["id"], "lookup_01")

        # Look up by raw id "lookup_01"
        by_id = self.db.get_listing("lookup_01")
        self.assertIsNotNone(by_id)
        self.assertEqual(by_id["composite_id"], "otodom:lookup_01")

        # Non-existent returns None
        self.assertIsNone(self.db.get_listing("non_existent"))

    def test_get_wishlist_ordering_and_filtering(self) -> None:
        """Verifies get_wishlist returns only wishlist items filtered by city/chat and sorted DESC."""
        l1 = self._make_sample_listing("w1", city="Warsaw")
        l2 = self._make_sample_listing("w2", city="Warsaw")
        l3 = self._make_sample_listing("v1", city="Venezia", country="Italy")
        l4 = self._make_sample_listing("w3", city="Warsaw")  # Will remain 'new'
        l5 = self._make_sample_listing("w4", city="Warsaw")  # Will be 'archived'

        self.db.upsert_listing(l1)
        self.db.upsert_listing(l2)
        self.db.upsert_listing(l3)
        self.db.upsert_listing(l4)
        self.db.upsert_listing(l5)

        # Set states
        self.db.set_decision(l1.composite_id, "user_1", "wishlist")
        self.db.set_decision(l2.composite_id, "user_1", "wishlist")
        self.db.set_decision(l3.composite_id, "user_2", "wishlist")
        self.db.set_state(l5.composite_id, "archived")

        # Global wishlist
        all_wish = self.db.get_wishlist()
        self.assertEqual(len(all_wish), 3)
        self.assertNotIn(l4.composite_id, [x["composite_id"] for x in all_wish])
        self.assertNotIn(l5.composite_id, [x["composite_id"] for x in all_wish])

        # City filtered wishlist
        warsaw_wish = self.db.get_wishlist(city="Warsaw")
        self.assertEqual(len(warsaw_wish), 2)
        self.assertTrue(all(x["city"] == "Warsaw" for x in warsaw_wish))

        # Chat ID filtered wishlist
        user1_wish = self.db.get_wishlist(chat_id="user_1")
        self.assertEqual(len(user1_wish), 2)
        self.assertIn(l1.composite_id, [x["composite_id"] for x in user1_wish])
        self.assertIn(l2.composite_id, [x["composite_id"] for x in user1_wish])

        user2_wish = self.db.get_wishlist(chat_id="user_2")
        self.assertEqual(len(user2_wish), 1)
        self.assertEqual(user2_wish[0]["composite_id"], l3.composite_id)

    def test_is_excluded_across_all_3_tiers(self) -> None:
        """Verifies is_excluded catches listings in wishlist/archived across all 3 tiers."""
        l1 = self._make_sample_listing("tier1", source="sample")
        l2 = self._make_sample_listing("tier2", source="otodom", url="https://otodom.pl/tier2_offer?p=1")
        l3 = self._make_sample_listing("tier3", source="olx", lat=52.2000, lon=21.0000, price_pln=3000.0, area_sqm=40.0)
        l_new = self._make_sample_listing("tier_new", source="subito")

        self.db.upsert_listing(l1)
        self.db.upsert_listing(l2)
        self.db.upsert_listing(l3)
        self.db.upsert_listing(l_new)

        self.db.set_state(l1.composite_id, "wishlist")
        self.db.set_state(l2.composite_id, "archived")
        self.db.set_state(l3.composite_id, "archived")

        # Tier 1 match (by composite_id or raw ID)
        self.assertTrue(self.db.is_excluded(l1.composite_id))
        self.assertTrue(self.db.is_excluded("tier1"))

        # Tier 2 match (by canonical URL even if composite_id is unknown or different)
        canon_url_l2 = normalize_url(l2.url)
        self.assertTrue(self.db.is_excluded(composite_id="fresh:unseen_id", canonical_url=canon_url_l2))

        # Tier 3 match (by content hash even if composite_id and URL are different)
        content_hash_l3 = l3.content_fingerprint
        self.assertTrue(
            self.db.is_excluded(
                composite_id="completely:different_id",
                canonical_url="https://different.pl/ad/999",
                content_hash=content_hash_l3,
            )
        )

        # Listing in 'new' state must NOT be excluded
        self.assertFalse(self.db.is_excluded(l_new.composite_id))
        self.assertFalse(self.db.is_excluded("tier_new"))

        # Completely unseen listing must NOT be excluded
        self.assertFalse(
            self.db.is_excluded(
                composite_id="unknown:999",
                canonical_url="https://unknown.com/999",
                content_hash="0000000000000000000000000000000000000000000000000000000000000000",
            )
        )

    def test_deduplicator_integration_and_force_flag_invariant(self) -> None:
        """
        CRITICAL TEST:
        When DeduplicationEngine has db attached, filter_new() drops any listing
        in 'wishlist' or 'archived' UNCONDITIONALLY, even when ignore_historical=True (--force).
        """
        seen_json = os.path.join(self.temp_dir, "test_seen.json")
        dedup = DeduplicationEngine(storage_path=seen_json, db=self.db)

        # Prepare 4 listings
        l_new = self._make_sample_listing("flat_new")
        l_wish = self._make_sample_listing("flat_wish")
        l_arch = self._make_sample_listing("flat_arch")
        l_unseen = self._make_sample_listing("flat_unseen")

        # Save to DB and mark states
        self.db.upsert_listing(l_new, state="new")
        self.db.upsert_listing(l_wish, state="new")
        self.db.upsert_listing(l_arch, state="new")

        self.db.set_state(l_wish.composite_id, "wishlist")
        self.db.set_state(l_arch.composite_id, "archived")

        # Also mark l_new in seen_listings.json
        dedup.mark_seen(l_new)
        dedup.save()

        batch = [l_new, l_wish, l_arch, l_unseen]

        # Standard scan (ignore_historical=False):
        # l_wish and l_arch dropped by DB; l_new dropped by seen JSON; only l_unseen passes
        res1 = dedup.filter_new(batch, ignore_historical=False)
        self.assertEqual(len(res1), 1)
        self.assertEqual(res1[0].composite_id, l_unseen.composite_id)

        # Force scan (ignore_historical=True, e.g. main.py --force or background check):
        # l_new passes (historical seen bypassed for 'new'), but l_wish and l_arch
        # MUST BE UNCONDITIONALLY DROPPED!
        res_force = dedup.filter_new(batch, ignore_historical=True)
        res_comp_ids = {x.composite_id for x in res_force}

        self.assertIn(l_unseen.composite_id, res_comp_ids)
        self.assertIn(l_new.composite_id, res_comp_ids)
        self.assertNotIn(l_wish.composite_id, res_comp_ids, "Wishlisted listing must be excluded even with --force!")
        self.assertNotIn(l_arch.composite_id, res_comp_ids, "Archived listing must be excluded even with --force!")

    def test_concurrent_multi_threaded_stress(self) -> None:
        """Tests concurrent read/write operations from multiple worker threads."""
        errors: list[Exception] = []

        def worker_task(thread_id: int) -> None:
            try:
                for i in range(25):
                    lid = f"stress_{thread_id}_{i}"
                    listing = self._make_sample_listing(lid, price_pln=3000.0 + i * 10)

                    # Upsert
                    self.db.upsert_listing(listing, state="new")

                    # Transition some to wishlist or archived
                    if i % 3 == 0:
                        self.db.set_decision(listing.composite_id, f"chat_{thread_id}", "wishlist")
                    elif i % 3 == 1:
                        self.db.set_state(listing.composite_id, "archived")

                    # Read operations
                    _ = self.db.is_excluded(listing.composite_id)
                    _ = self.db.get_listing(listing.composite_id)
                    _ = self.db.get_wishlist(limit=5)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker_task, args=(tid,)) for tid in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [], f"Concurrent stress test produced errors: {errors}")
        total = self.db.count_listings()
        self.assertEqual(total, 8 * 25)

    def test_migration_from_json(self) -> None:
        """Verifies migration of legacy seen_listings.json into SQLite."""
        legacy_data = {
            "version": "1.0",
            "last_updated": "2026-11-15T21:00:00+00:00",
            "total_seen": 3,
            "listings": {
                "sample:mig_01": {
                    "id": "mig_01",
                    "source": "sample",
                    "composite_id": "sample:mig_01",
                    "canonical_url": "https://rentsearch.local/listings/mig_01",
                    "content_hash": "hash_mig_01",
                    "country": "Poland",
                    "city": "Warsaw",
                    "price": 3900.0,
                    "area_sqm": 48.0,
                    "title": "Migrated Warsaw Flat",
                    "first_seen": "2026-11-10T10:00:00+00:00",
                    "last_seen": "2026-11-15T21:00:00+00:00",
                },
                "subito:mig_02": {
                    "id": "mig_02",
                    "source": "subito",
                    "composite_id": "subito:mig_02",
                    "canonical_url": "https://subito.it/appartamento/mig_02",
                    "content_hash": "hash_mig_02",
                    "country": "Italy",
                    "city": "Venezia",
                    "price": 1200.0,
                    "area_sqm": 60.0,
                    "title": "Migrated Venice Flat",
                    "first_seen": "2026-11-12T12:00:00+00:00",
                    "last_seen": "2026-11-15T21:00:00+00:00",
                },
            },
        }

        json_file = os.path.join(self.temp_dir, "legacy_seen.json")
        with open(json_file, "w", encoding="utf-8") as f:
            json.dump(legacy_data, f)

        # Run migration
        migrated = self.db.migrate_from_json(json_file)
        self.assertEqual(migrated, 2)
        self.assertEqual(self.db.count_listings(), 2)

        row1 = self.db.get_listing("sample:mig_01")
        self.assertIsNotNone(row1)
        self.assertEqual(row1["title"], "Migrated Warsaw Flat")
        self.assertEqual(row1["price_pln"], 3900.0)
        self.assertEqual(row1["effective_price"], 3900.0)
        self.assertEqual(row1["currency"], "PLN")
        self.assertEqual(row1["state"], "new")

        row2 = self.db.get_listing("subito:mig_02")
        self.assertIsNotNone(row2)
        self.assertEqual(row2["price_eur"], 1200.0)
        self.assertEqual(row2["effective_price"], 1200.0)
        self.assertEqual(row2["currency"], "EUR")

        # Running migration again is idempotent and returns 0 new
        migrated_again = self.db.migrate_from_json(json_file)
        self.assertEqual(migrated_again, 0)
        self.assertEqual(self.db.count_listings(), 2)

    def test_migrate_from_json_boundary_formats(self) -> None:
        """
        Verifies migration handles boundary formats safely:
        1. Empty JSON array '[]' returns 0 without raising AttributeError.
        2. Top-level list of listing dictionaries imports them correctly.
        3. Non-dict/list primitives ('null', string, number, boolean) log warning and return 0 safely.
        4. Top-level dictionary without 'listings' key (mapping of listing objects directly) imports correctly.
        """
        # 1. Empty JSON array
        empty_array_file = os.path.join(self.temp_dir, "empty_array.json")
        with open(empty_array_file, "w", encoding="utf-8") as f:
            f.write("[]")
        migrated_empty = self.db.migrate_from_json(empty_array_file)
        self.assertEqual(migrated_empty, 0)

        # 2. Top-level list of listing dictionaries
        list_data = [
            {
                "id": "list_mig_01",
                "source": "otodom",
                "composite_id": "otodom:list_mig_01",
                "title": "Top-level list flat 1",
                "price": 3200.0,
                "city": "Warsaw",
                "country": "Poland",
            },
            {
                "id": "list_mig_02",
                "source": "idealista",
                "composite_id": "idealista:list_mig_02",
                "title": "Top-level list flat 2",
                "price": 950.0,
                "city": "Venice",
                "country": "Italy",
            },
        ]
        list_file = os.path.join(self.temp_dir, "top_level_list.json")
        with open(list_file, "w", encoding="utf-8") as f:
            json.dump(list_data, f)
        migrated_list = self.db.migrate_from_json(list_file)
        self.assertEqual(migrated_list, 2)

        rec1 = self.db.get_listing("otodom:list_mig_01")
        self.assertIsNotNone(rec1)
        self.assertEqual(rec1["title"], "Top-level list flat 1")
        self.assertEqual(rec1["city"], "Warsaw")
        self.assertEqual(rec1["state"], "new")

        rec2 = self.db.get_listing("idealista:list_mig_02")
        self.assertIsNotNone(rec2)
        self.assertEqual(rec2["title"], "Top-level list flat 2")
        self.assertEqual(rec2["city"], "Venice")

        # 3. Non-dict/list primitives (null, string, int, boolean)
        primitives = [
            ("null.json", "null"),
            ("string.json", '"plain string"'),
            ("number.json", "12345"),
            ("boolean.json", "true"),
        ]
        for fname, content in primitives:
            p_file = os.path.join(self.temp_dir, fname)
            with open(p_file, "w", encoding="utf-8") as f:
                f.write(content)
            res = self.db.migrate_from_json(p_file)
            self.assertEqual(res, 0, f"Expected 0 for primitive in {fname}, got {res}")

        # 4. Top-level dictionary without 'listings' key
        direct_dict = {
            "olx:direct_01": {
                "id": "direct_01",
                "source": "olx",
                "composite_id": "olx:direct_01",
                "title": "Direct Dict Flat",
                "price": 2800.0,
                "city": "Warsaw",
                "country": "Poland",
            }
        }
        direct_file = os.path.join(self.temp_dir, "direct_dict.json")
        with open(direct_file, "w", encoding="utf-8") as f:
            json.dump(direct_dict, f)
        migrated_direct = self.db.migrate_from_json(direct_file)
        self.assertEqual(migrated_direct, 1)
        rec3 = self.db.get_listing("olx:direct_01")
        self.assertIsNotNone(rec3)
        self.assertEqual(rec3["title"], "Direct Dict Flat")

    def test_enriched_listing_upsert(self) -> None:
        """Verifies EnrichedListing with GeoEnrichment and MultimodalAnalysis fields."""
        raw_listing = self._make_sample_listing("enriched_01")
        geo = GeoEnrichment(
            city_center_distance_km=3.5,
            city_center_duration_min=12.0,
            secondary_center_distance_km=4.0,
            secondary_center_duration_min=15.0,
            transit_distance_m=180.0,
            nearest_supermarket_name="Biedronka",
            nearest_supermarket_distance_m=350.0,
            nearest_supermarket_walk_min=4.0,
            parks_count_within_1km=3,
            hazard_flags=["FloodRiskLow"],
            hazard_count=1,
        )
        ai = MultimodalAnalysis(
            base_rent=3500.0,
            true_total_monthly_cost=4100.0,
            renovation_grade="High",
            pet_policy="Allowed",
            lease_terms="12 months, 1 month deposit",
            red_flags=["None"],
            suitability_score=88,
            summary="High quality modern apartment in quiet green neighborhood.",
        )
        enriched = EnrichedListing(
            **raw_listing.model_dump(),
            geo=geo,
            ai=ai,
            processed_at=datetime.now(timezone.utc),
        )

        self.db.upsert_listing(enriched, state="new")

        row = self.db.get_listing("sample:enriched_01")
        self.assertIsNotNone(row)
        self.assertEqual(row["center_dist_km"], 3.5)
        self.assertEqual(row["center_duration_min"], 12.0)
        self.assertEqual(row["supermarket_name"], "Biedronka")
        self.assertEqual(row["supermarket_walk_min"], 4.0)
        self.assertEqual(row["parks_count"], 3)
        self.assertEqual(row["transit_dist_m"], 180.0)
        self.assertEqual(row["hazard_flags"], "FloodRiskLow")
        self.assertEqual(row["hazard_count"], 1)

        self.assertEqual(row["true_monthly_cost"], 4100.0)
        self.assertEqual(row["renovation_grade"], "High")
        self.assertEqual(row["pet_policy"], "Allowed")
        self.assertEqual(row["lease_terms"], "12 months, 1 month deposit")
        self.assertEqual(row["suitability_score"], 88)
        self.assertEqual(row["ai_summary"], "High quality modern apartment in quiet green neighborhood.")


if __name__ == "__main__":
    unittest.main()
