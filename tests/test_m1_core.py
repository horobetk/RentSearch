"""
Unit and integration tests for Milestone 1: Core Data Layer, Schema Migration & Geometry.
Covers:
- Pure Python Ray-Casting & Point-in-Polygon (geo_utils.py)
- Domain Model Deal & Property Types, Price/sqm (listing.py)
- SQLite Migration, Users table, Price History, and Spatial Search (listing_db.py)
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from typing import List

from src.enrichment.geo_utils import (
    get_polygon_bounding_box,
    is_point_in_polygon,
)
from src.models.listing import EnrichedListing, ExportRow, RentalListing
from src.storage.listing_db import ListingDatabase

# -------------------------------------------------------------------------
# Test Polygons
# -------------------------------------------------------------------------

WARSAW_SRODMIESCIE_POLYGON = [
    [52.2570, 20.9950],  # V0: North-West (Dworzec Gdański / Stawki)
    [52.2570, 21.0120],  # V1: North-East (Most Gdański bank)
    [52.2420, 21.0330],  # V2: East (Most Świętokrzyski / Powiśle)
    [52.2190, 21.0420],  # V3: South-East (Most Łazienkowski / Solec)
    [52.2150, 21.0210],  # V4: South (Plac Unii Lubelskiej)
    [52.2245, 20.9880],  # V5: South-West (Plac Zawiszy / Towarowa)
    [52.2300, 20.9840],  # V6: West (Rondo Daszyńskiego)
    [52.2540, 20.9820],  # V7: North-North-West (Rondo Radosława / Arkadia)
]

WARSAW_MOKOTOW_POLYGON = [
    [52.2150, 21.0000],  # M0: North-West (Pole Mokotowskie)
    [52.2150, 21.0350],  # M1: North-East (Łazienki / Belwederska)
    [52.1800, 21.0500],  # M2: East (Sadyba / Czerniakowska)
    [52.1650, 21.0250],  # M3: South-East (Ursynów boundary)
    [52.1650, 20.9850],  # M4: South-West (Chopin Airport boundary)
    [52.1950, 20.9850],  # M5: West (Żwirki i Wigury)
]

CONCAVE_C_POLYGON = [
    [52.0, 21.0],
    [52.0, 21.4],
    [52.4, 21.4],
    [52.4, 21.3],
    [52.1, 21.3],
    [52.1, 21.1],
    [52.4, 21.1],
    [52.4, 21.0],
]


class TestGeoUtilsGeometry(unittest.TestCase):
    """Verifies bounding box calculation and pure Python ray casting point-in-polygon."""

    def test_bounding_box_calculation(self) -> None:
        """Bounding box helper returns correct min/max latitude and longitude."""
        bbox = get_polygon_bounding_box(WARSAW_SRODMIESCIE_POLYGON)
        self.assertIsNotNone(bbox)
        min_lat, max_lat, min_lon, max_lon = bbox
        self.assertAlmostEqual(min_lat, 52.2150)
        self.assertAlmostEqual(max_lat, 52.2570)
        self.assertAlmostEqual(min_lon, 20.9820)
        self.assertAlmostEqual(max_lon, 21.0420)

    def test_bounding_box_invalid_polygon(self) -> None:
        """Invalid or small polygon returns None."""
        self.assertIsNone(get_polygon_bounding_box([]))
        self.assertIsNone(get_polygon_bounding_box([[52.0, 21.0], [52.1, 21.1]]))
        self.assertIsNone(get_polygon_bounding_box([[52.0, "bad"], [52.1, 21.1], [52.2, 21.2]]))

    def test_warsaw_srodmiescie_inside_points(self) -> None:
        """Known landmark points inside Warsaw Śródmieście evaluate to True."""
        # Pałac Kultury i Nauki
        self.assertTrue(is_point_in_polygon(52.2318, 21.0060, WARSAW_SRODMIESCIE_POLYGON))
        # Old Town Market Square
        self.assertTrue(is_point_in_polygon(52.2497, 21.0122, WARSAW_SRODMIESCIE_POLYGON))
        # Warszawa Centralna Station
        self.assertTrue(is_point_in_polygon(52.2288, 21.0032, WARSAW_SRODMIESCIE_POLYGON))
        # Nowy Świat / Chmielna
        self.assertTrue(is_point_in_polygon(52.2330, 21.0180, WARSAW_SRODMIESCIE_POLYGON))

    def test_warsaw_srodmiescie_outside_points(self) -> None:
        """Known points outside Warsaw Śródmieście evaluate to False."""
        # Galeria Mokotów (South)
        self.assertFalse(is_point_in_polygon(52.1798, 21.0044, WARSAW_SRODMIESCIE_POLYGON))
        # Praga Koneser (East across Vistula river)
        self.assertFalse(is_point_in_polygon(52.2545, 21.0450, WARSAW_SRODMIESCIE_POLYGON))
        # Wola Park (West)
        self.assertFalse(is_point_in_polygon(52.2410, 20.9320, WARSAW_SRODMIESCIE_POLYGON))

    def test_warsaw_srodmiescie_boundary_points(self) -> None:
        """Points exactly on vertices or edges evaluate to True."""
        # Vertex V0 (52.2570, 20.9950)
        self.assertTrue(is_point_in_polygon(52.2570, 20.9950, WARSAW_SRODMIESCIE_POLYGON))
        # Northern horizontal edge between V0 and V1
        self.assertTrue(is_point_in_polygon(52.2570, 21.0050, WARSAW_SRODMIESCIE_POLYGON))

    def test_warsaw_mokotow_polygon(self) -> None:
        """Second polygon correctly evaluates Mokotów landmarks."""
        # Galeria Mokotów (inside Mokotów)
        self.assertTrue(is_point_in_polygon(52.1798, 21.0044, WARSAW_MOKOTOW_POLYGON))
        # Metro Wilanowska (inside Mokotów)
        self.assertTrue(is_point_in_polygon(52.1808, 21.0227, WARSAW_MOKOTOW_POLYGON))
        # PKiN (outside Mokotów)
        self.assertFalse(is_point_in_polygon(52.2318, 21.0060, WARSAW_MOKOTOW_POLYGON))
        # Wilanów Palace (outside Mokotów, to the east)
        self.assertFalse(is_point_in_polygon(52.1651, 21.0905, WARSAW_MOKOTOW_POLYGON))

    def test_concave_c_polygon_spine_arms_and_inlet(self) -> None:
        """Concave C-shape handles reflex vertices and excluded inlet bay."""
        # Central spine (inside)
        self.assertTrue(is_point_in_polygon(52.05, 21.2, CONCAVE_C_POLYGON))
        # Left arm (inside)
        self.assertTrue(is_point_in_polygon(52.25, 21.05, CONCAVE_C_POLYGON))
        # Right arm (inside)
        self.assertTrue(is_point_in_polygon(52.25, 21.35, CONCAVE_C_POLYGON))
        # Inlet bay: inside bounding box [52.0, 52.4] x [21.0, 21.4] but OUTSIDE polygon
        self.assertFalse(is_point_in_polygon(52.25, 21.2, CONCAVE_C_POLYGON))
        # Boundary edge on inlet floor
        self.assertTrue(is_point_in_polygon(52.1, 21.2, CONCAVE_C_POLYGON))
        # Reflex vertex [52.1, 21.1]
        self.assertTrue(is_point_in_polygon(52.1, 21.1, CONCAVE_C_POLYGON))

    def test_open_vs_closed_polygon_equivalence(self) -> None:
        """Auto-closing or explicit closing vertex produces identical results."""
        closed_srodmiescie = list(WARSAW_SRODMIESCIE_POLYGON) + [WARSAW_SRODMIESCIE_POLYGON[0]]
        test_points = [
            (52.2318, 21.0060),  # inside
            (52.1798, 21.0044),  # outside
            (52.2570, 20.9950),  # vertex
            (52.2570, 21.0050),  # edge
        ]
        for lat, lon in test_points:
            open_res = is_point_in_polygon(lat, lon, WARSAW_SRODMIESCIE_POLYGON)
            closed_res = is_point_in_polygon(lat, lon, closed_srodmiescie)
            self.assertEqual(open_res, closed_res, f"Discrepancy at ({lat}, {lon})")

    def test_invalid_and_boundary_coordinates(self) -> None:
        """Malformed or out-of-bounds inputs return False without throwing exceptions."""
        self.assertFalse(is_point_in_polygon(float("nan"), 21.0, WARSAW_SRODMIESCIE_POLYGON))
        self.assertFalse(is_point_in_polygon(52.0, float("inf"), WARSAW_SRODMIESCIE_POLYGON))
        self.assertFalse(is_point_in_polygon(95.0, 21.0, WARSAW_SRODMIESCIE_POLYGON))
        self.assertFalse(is_point_in_polygon(52.0, -190.0, WARSAW_SRODMIESCIE_POLYGON))
        self.assertFalse(is_point_in_polygon(52.0, 21.0, []))
        self.assertFalse(is_point_in_polygon(52.0, 21.0, [[52.0, 21.0], [52.1, 21.1]]))


class TestSQLiteMigration(unittest.TestCase):
    """Verifies backward compatibility and idempotent migration of legacy SQLite schema."""

    def test_idempotent_migration_on_legacy_database(self) -> None:
        """Legacy database without M1 columns is successfully migrated on initialization."""
        import shutil

        temp_dir = tempfile.mkdtemp(prefix="rentsearch_test_m1_")
        db_path = os.path.join(temp_dir, "legacy_rentsearch.db")

        try:
            # Create a legacy schema without M1 columns
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE listings (
                    composite_id TEXT NOT NULL PRIMARY KEY,
                    id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    canonical_url TEXT,
                    content_hash TEXT,
                    country TEXT NOT NULL,
                    city TEXT NOT NULL,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    price_pln REAL,
                    price_eur REAL,
                    effective_price REAL NOT NULL DEFAULT 0.0,
                    currency TEXT NOT NULL DEFAULT 'PLN',
                    admin_fee REAL DEFAULT 0.0,
                    area_sqm REAL NOT NULL DEFAULT 0.0,
                    rooms INTEGER NOT NULL DEFAULT 1,
                    latitude REAL NOT NULL DEFAULT 0.0,
                    longitude REAL NOT NULL DEFAULT 0.0,
                    description TEXT,
                    photos_json TEXT,
                    center_dist_km REAL,
                    center_duration_min REAL,
                    transit_duration_min REAL,
                    supermarket_name TEXT,
                    supermarket_walk_min REAL,
                    parks_count INTEGER DEFAULT 0,
                    transit_dist_m REAL,
                    hazard_flags TEXT,
                    hazard_count INTEGER DEFAULT 0,
                    true_monthly_cost REAL,
                    renovation_grade TEXT,
                    pet_policy TEXT,
                    lease_terms TEXT,
                    red_flags TEXT,
                    suitability_score INTEGER,
                    ai_summary TEXT,
                    raw_json TEXT,
                    state TEXT NOT NULL DEFAULT 'new',
                    state_updated_at TEXT,
                    created_at TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    dispatched_at TEXT
                );
                """
            )
            # Insert a legacy listing
            conn.execute(
                """
                INSERT INTO listings (
                    composite_id, id, source, country, city, title, url, price_pln,
                    effective_price, area_sqm, rooms, latitude, longitude,
                    created_at, first_seen_at, last_seen_at
                ) VALUES (
                    'legacy:1', '1', 'legacy', 'Poland', 'Warsaw', 'Old Flat',
                    'https://example.com/1', 3000.0, 3000.0, 50.0, 2, 52.23, 21.01,
                    '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
                );
                """
            )
            conn.commit()
            conn.close()

            # Now open with ListingDatabase which should trigger _migrate_schema()
            with ListingDatabase(db_path=db_path) as db:
                cursor = db._conn.cursor()
                cursor.execute("PRAGMA table_info(listings);")
                cols = {row["name"] for row in cursor.fetchall()}
                expected_new_cols = {
                    "deal_type",
                    "property_type",
                    "price_per_sqm",
                    "previous_price",
                    "price_drop",
                    "price_drop_percent",
                }
                self.assertTrue(expected_new_cols.issubset(cols))

                # Verify legacy listing retained data and has defaults
                row = db.get_listing("legacy:1")
                self.assertIsNotNone(row)
                self.assertEqual(row["deal_type"], "rent")
                self.assertEqual(row["property_type"], "apartment")
                self.assertEqual(row["title"], "Old Flat")

                # Verify users and price_history tables were created
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
                tables = {row["name"] for row in cursor.fetchall()}
                self.assertIn("users", tables)
                self.assertIn("price_history", tables)

        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


class TestUserManagementAndAccess(unittest.TestCase):
    """Verifies SQLite user persistence, authorization lifecycle, and request counters."""

    def setUp(self) -> None:
        self.db = ListingDatabase(":memory:")

    def tearDown(self) -> None:
        self.db.close()

    def test_user_lifecycle(self) -> None:
        """User registration defaults to pending, updates status, and increments request counts."""
        # Unrecognized user status is None
        self.assertIsNone(self.db.get_user_status("123456"))

        # Registration sets pending
        status = self.db.register_user("123456", "john_doe")
        self.assertEqual(status, "pending")
        self.assertEqual(self.db.get_user_status("123456"), "pending")

        # Second registration preserves status
        status_repeat = self.db.register_user("123456", "john_doe_updated")
        self.assertEqual(status_repeat, "pending")

        # Admin activates user
        self.db.set_user_status("123456", "active")
        self.assertEqual(self.db.get_user_status("123456"), "active")

        # Admin bans user
        self.db.set_user_status("123456", "banned")
        self.assertEqual(self.db.get_user_status("123456"), "banned")

        # Invalid status raises ValueError
        with self.assertRaises(ValueError):
            self.db.set_user_status("123456", "superuser")

        # Request count incrementing
        count1 = self.db.increment_user_request_count("123456")
        self.assertEqual(count1, 1)
        count2 = self.db.increment_user_request_count("123456")
        self.assertEqual(count2, 2)

        # Increment for new unrecognized user creates user in pending state with count 1
        count_new = self.db.increment_user_request_count("999999")
        self.assertEqual(count_new, 1)
        self.assertEqual(self.db.get_user_status("999999"), "pending")

        # get_all_users returns registered users
        all_users = self.db.get_all_users()
        self.assertEqual(len(all_users), 2)
        chat_ids = [u["chat_id"] for u in all_users]
        self.assertIn("123456", chat_ids)
        self.assertIn("999999", chat_ids)


class TestPriceDropTracking(unittest.TestCase):
    """Verifies price-per-square-meter analytics, price reduction tracking, and history logging."""

    def setUp(self) -> None:
        self.db = ListingDatabase(":memory:")

    def tearDown(self) -> None:
        self.db.close()

    def _make_listing(self, listing_id: str, price: float, area: float = 50.0) -> RentalListing:
        return RentalListing(
            id=listing_id,
            source="sample",
            country="Poland",
            city="Warszawa",
            title=f"Sample Listing {listing_id}",
            url=f"https://example.com/{listing_id}",
            price_pln=price,
            area_sqm=area,
            rooms=2,
            latitude=52.23,
            longitude=21.01,
            description="Nice flat",
        )

    def test_initial_upsert_price_per_sqm(self) -> None:
        """Initial listing upsert calculates price_per_sqm without price drop."""
        listing = self._make_listing("p1", price=4000.0, area=50.0)
        self.db.upsert_listing(listing)

        row = self.db.get_listing(listing.composite_id)
        self.assertIsNotNone(row)
        self.assertEqual(row["effective_price"], 4000.0)
        self.assertEqual(row["price_per_sqm"], 80.0)
        self.assertIsNone(row["previous_price"])
        self.assertEqual(row["price_drop"], 0.0)
        self.assertEqual(row["price_drop_percent"], 0.0)

    def test_price_reduction_records_drop_and_history(self) -> None:
        """Price reduction calculates drop metrics and logs to price_history."""
        listing = self._make_listing("p1", price=4000.0, area=50.0)
        self.db.upsert_listing(listing)

        # Re-scrape with price drop: 4000 -> 3600 (400 drop, 10%)
        listing_reduced = self._make_listing("p1", price=3600.0, area=50.0)
        self.db.upsert_listing(listing_reduced)

        row = self.db.get_listing(listing.composite_id)
        self.assertIsNotNone(row)
        self.assertEqual(row["effective_price"], 3600.0)
        self.assertEqual(row["previous_price"], 4000.0)
        self.assertEqual(row["price_drop"], 400.0)
        self.assertEqual(row["price_drop_percent"], 10.0)
        self.assertEqual(row["price_per_sqm"], 72.0)

        # Inspect price_history table
        cursor = self.db._conn.cursor()
        cursor.execute("SELECT * FROM price_history WHERE composite_id = ?", (listing.composite_id,))
        history = cursor.fetchall()
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["price"], 3600.0)
        self.assertEqual(history[0]["currency"], "PLN")

    def test_identical_price_preserves_previous_drop_invariant(self) -> None:
        """Subsequent scrape with identical price preserves existing drop info."""
        listing = self._make_listing("p1", price=4000.0, area=50.0)
        self.db.upsert_listing(listing)

        # Drop price
        listing_reduced = self._make_listing("p1", price=3600.0, area=50.0)
        self.db.upsert_listing(listing_reduced)

        # Re-scrape with SAME reduced price (3600.0)
        listing_same = self._make_listing("p1", price=3600.0, area=50.0)
        self.db.upsert_listing(listing_same)

        row = self.db.get_listing(listing.composite_id)
        self.assertEqual(row["effective_price"], 3600.0)
        self.assertEqual(row["previous_price"], 4000.0)
        self.assertEqual(row["price_drop"], 400.0)
        self.assertEqual(row["price_drop_percent"], 10.0)


class TestSpatialAndAttributeSearch(unittest.TestCase):
    """Verifies search_listings with deal_type, property_type, price range, and polygon filter."""

    def setUp(self) -> None:
        self.db = ListingDatabase(":memory:")

        # 1. Warsaw Śródmieście: rent apartment
        self.l1 = RentalListing(
            id="s1", source="sample", country="Poland", city="Warsaw",
            title="Srodmiescie Rent Flat", url="https://example.com/s1",
            price_pln=3500.0, area_sqm=50.0, rooms=2,
            latitude=52.2318, longitude=21.0060,  # PKiN (inside Śródmieście)
            description="Centrum", deal_type="rent", property_type="apartment",
        )
        # 2. Warsaw Śródmieście: buy apartment
        self.l2 = RentalListing(
            id="s2", source="sample", country="Poland", city="Warsaw",
            title="Srodmiescie Buy Flat", url="https://example.com/s2",
            price_pln=800000.0, area_sqm=60.0, rooms=3,
            latitude=52.2497, longitude=21.0122,  # Old Town (inside Śródmieście)
            description="Old Town buy", deal_type="buy", property_type="apartment",
        )
        # 3. Warsaw Śródmieście: rent house
        self.l3 = RentalListing(
            id="s3", source="sample", country="Poland", city="Warsaw",
            title="Srodmiescie Rent House", url="https://example.com/s3",
            price_pln=9000.0, area_sqm=120.0, rooms=5,
            latitude=52.2288, longitude=21.0032,  # Centralna (inside Śródmieście)
            description="Townhouse", deal_type="rent", property_type="house",
        )
        # 4. Warsaw Mokotów: rent apartment (outside Śródmieście polygon)
        self.l4 = RentalListing(
            id="s4", source="sample", country="Poland", city="Warsaw",
            title="Mokotow Rent Flat", url="https://example.com/s4",
            price_pln=3200.0, area_sqm=45.0, rooms=2,
            latitude=52.1798, longitude=21.0044,  # Galeria Mokotów
            description="Mokotow flat", deal_type="rent", property_type="apartment",
        )
        # 5. Kraków: rent apartment (different city)
        self.l5 = RentalListing(
            id="s5", source="sample", country="Poland", city="Krakow",
            title="Krakow Rent Flat", url="https://example.com/s5",
            price_pln=2800.0, area_sqm=42.0, rooms=2,
            latitude=50.0647, longitude=19.9450,
            description="Krakow flat", deal_type="rent", property_type="apartment",
        )

        for item in [self.l1, self.l2, self.l3, self.l4, self.l5]:
            self.db.upsert_listing(item)

    def tearDown(self) -> None:
        self.db.close()

    def test_search_by_deal_and_property_type(self) -> None:
        """Filters listings by exact deal_type and property_type."""
        # Rent apartments in Warsaw
        results = self.db.search_listings(city="Warsaw", deal_type="rent", property_type="apartment")
        result_ids = {r["id"] for r in results}
        self.assertEqual(result_ids, {"s1", "s4"})

        # Buy apartments in Warsaw
        buy_results = self.db.search_listings(city="Warsaw", deal_type="buy", property_type="apartment")
        self.assertEqual(len(buy_results), 1)
        self.assertEqual(buy_results[0]["id"], "s2")

        # Rent houses in Warsaw
        house_results = self.db.search_listings(city="Warsaw", deal_type="rent", property_type="house")
        self.assertEqual(len(house_results), 1)
        self.assertEqual(house_results[0]["id"], "s3")

    def test_search_by_price_range(self) -> None:
        """Filters listings within min_price and max_price."""
        results = self.db.search_listings(city="Warsaw", min_price=3000.0, max_price=4000.0)
        result_ids = {r["id"] for r in results}
        self.assertEqual(result_ids, {"s1", "s4"})

    def test_search_by_polygon_boundary(self) -> None:
        """Filters listings using two-stage spatial polygon boundary."""
        # Query rent apartments strictly within Warsaw Śródmieście polygon
        results = self.db.search_listings(
            city="Warsaw",
            deal_type="rent",
            property_type="apartment",
            polygon=WARSAW_SRODMIESCIE_POLYGON,
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], "s1")  # s4 (Mokotów) excluded by polygon

    def test_search_with_all_filters_combined(self) -> None:
        """Query with city, deal_type, property_type, price range, and polygon together."""
        results = self.db.search_listings(
            city="Warsaw",
            deal_type="rent",
            property_type="apartment",
            min_price=3000.0,
            max_price=4000.0,
            polygon=WARSAW_SRODMIESCIE_POLYGON,
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], "s1")


if __name__ == "__main__":
    unittest.main()
