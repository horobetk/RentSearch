"""
RentSearch SQLite Persistence Layer & Lifecycle State Store.
Provides ACID-compliant, thread-safe persistence for rental listings and user decision states,
with WAL mode, 3-tier exclusion indexing, and decision lifecycle tracking.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

from src.deduplication.deduplicator import (
    CITY_SYNONYMS,
    COUNTRY_SYNONYMS,
    compute_content_fingerprint,
    make_composite_id,
    normalize_url,
)

logger = logging.getLogger(__name__)

# Valid listing and user decision states
VALID_STATES = ("new", "wishlist", "archived")


class ListingDatabase:
    """
    Thread-safe SQLite persistent store for listings and user decision states.
    Supports WAL mode, foreign keys, concurrent reads/writes with threading.RLock,
    and 3-tier exclusion queries.
    """

    def __init__(self, db_path: str = "data/rentsearch.db") -> None:
        self.db_path = str(db_path)
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        """Returns the active SQLite connection, initializing if necessary."""
        with self._lock:
            if self._conn is None:
                self._init_db()
            return self._conn

    def _init_db(self) -> None:
        """Initializes connection, pragmas (WAL mode, foreign keys), and schema."""
        with self._lock:
            if self.db_path != ":memory:":
                db_dir = os.path.dirname(os.path.abspath(self.db_path))
                if db_dir:
                    os.makedirs(db_dir, exist_ok=True)

            self._conn = sqlite3.connect(
                self.db_path,
                timeout=30.0,
                check_same_thread=False,
            )
            self._conn.row_factory = sqlite3.Row

            with self._conn:
                self._conn.execute("PRAGMA journal_mode=WAL;")
                self._conn.execute("PRAGMA foreign_keys=ON;")
                self._conn.execute("PRAGMA synchronous=NORMAL;")
                self._create_schema()
                self._migrate_schema()

    def _create_schema(self) -> None:
        """Creates listings and user_decisions tables with high-performance indexes."""
        cursor = self._conn.cursor()

        # Listings table
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS listings (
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
                latitude REAL DEFAULT 0.0,
                longitude REAL DEFAULT 0.0,
                description TEXT,
                photos_json TEXT,
                -- Geospatial enrichment fields
                center_dist_km REAL,
                center_duration_min REAL,
                transit_duration_min REAL,
                supermarket_name TEXT,
                supermarket_walk_min REAL,
                parks_count INTEGER DEFAULT 0,
                transit_dist_m REAL,
                hazard_flags TEXT,
                hazard_count INTEGER DEFAULT 0,
                -- AI Multimodal fields
                true_monthly_cost REAL,
                renovation_grade TEXT,
                pet_policy TEXT,
                lease_terms TEXT,
                red_flags TEXT,
                suitability_score INTEGER,
                ai_summary TEXT,
                raw_json TEXT,
                -- Milestone 1 additions: Deal/Property filters and price analytics
                deal_type TEXT DEFAULT 'rent',
                property_type TEXT DEFAULT 'apartment',
                price_per_sqm REAL,
                previous_price REAL,
                price_drop REAL,
                price_drop_percent REAL,
                -- Decision State Lifecycle (R3)
                state TEXT NOT NULL DEFAULT 'new' CHECK(state IN ('new', 'wishlist', 'archived')),
                state_updated_at TEXT,
                -- Audit & Dispatch Timestamps
                created_at TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                dispatched_at TEXT
            );
            """
        )

        # User Decisions Table
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS user_decisions (
                chat_id TEXT NOT NULL,
                composite_id TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('new', 'wishlist', 'archived')),
                updated_at TEXT NOT NULL,
                notes TEXT,
                PRIMARY KEY (chat_id, composite_id),
                FOREIGN KEY (composite_id) REFERENCES listings(composite_id) ON DELETE CASCADE
            );
            """
        )

        # Users Table (Milestone 1)
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                chat_id TEXT NOT NULL PRIMARY KEY,
                username TEXT,
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'active', 'banned')),
                registered_at TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT '',
                last_active_at TEXT NOT NULL,
                request_count INTEGER NOT NULL DEFAULT 0
            );
            """
        )

        # Price History Table (Milestone 1)
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS price_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                composite_id TEXT NOT NULL,
                price REAL NOT NULL,
                currency TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                FOREIGN KEY (composite_id) REFERENCES listings(composite_id) ON DELETE CASCADE
            );
            """
        )

        # Distributed Scheduler Locks Table (Milestone 1 / R1)
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS scheduler_locks (
                lock_name TEXT PRIMARY KEY,
                holder_id TEXT NOT NULL,
                acquired_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );
            """
        )

        # Ensure missing columns are added to existing tables before indexes are created
        self._migrate_schema()

        # High-performance indexes
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_listings_state ON listings(state);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_listings_canonical_url ON listings(canonical_url);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_listings_content_hash ON listings(content_hash);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_listings_city_price ON listings(city, effective_price);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_listings_wishlist_date ON listings(state, state_updated_at DESC);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_user_decisions_lookup ON user_decisions(chat_id, state);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_status ON users(status);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_username ON users(username);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_price_history_composite_time ON price_history(composite_id, recorded_at DESC);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_scheduler_locks_expires ON scheduler_locks(expires_at);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_listings_deal_property ON listings(deal_type, property_type);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_listings_lat_lon ON listings(latitude, longitude);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_listings_city_deal_prop ON listings(city, deal_type, property_type, effective_price);")

    def _migrate_schema(self) -> None:
        """Idempotently adds missing columns to existing tables."""
        cursor = self._conn.cursor()
        cursor.execute("PRAGMA table_info(listings);")
        raw_cols = cursor.fetchall()
        existing_cols = {row["name"] for row in raw_cols}

        new_columns = [
            ("deal_type", "TEXT DEFAULT 'rent'"),
            ("property_type", "TEXT DEFAULT 'apartment'"),
            ("price_per_sqm", "REAL"),
            ("previous_price", "REAL"),
            ("price_drop", "REAL"),
            ("price_drop_percent", "REAL"),
        ]

        for col_name, col_def in new_columns:
            if col_name not in existing_cols:
                cursor.execute(f"ALTER TABLE listings ADD COLUMN {col_name} {col_def};")
                logger.info("Migrated schema: added column %s to listings table", col_name)

        # Relax NOT NULL on latitude / longitude if present from older schemas
        col_map = {row["name"]: dict(row) for row in raw_cols}
        lat_info = col_map.get("latitude")
        lon_info = col_map.get("longitude")
        if (lat_info and lat_info.get("notnull") == 1) or (lon_info and lon_info.get("notnull") == 1):
            try:
                cursor.execute("PRAGMA foreign_keys=OFF;")
                cursor.execute("PRAGMA legacy_alter_table=ON;")
                cursor.execute("ALTER TABLE listings RENAME TO _listings_old_coords;")
                self._create_schema()
                cursor.execute("PRAGMA table_info(_listings_old_coords);")
                old_cols = [r["name"] for r in cursor.fetchall()]
                cursor.execute("PRAGMA table_info(listings);")
                curr_cols = [r["name"] for r in cursor.fetchall()]
                common_cols = [c for c in old_cols if c in curr_cols]
                cols_str = ", ".join(common_cols)
                cursor.execute(f"INSERT INTO listings ({cols_str}) SELECT {cols_str} FROM _listings_old_coords;")
                cursor.execute("DROP TABLE _listings_old_coords;")
                cursor.execute("PRAGMA legacy_alter_table=OFF;")
                cursor.execute("PRAGMA foreign_keys=ON;")
                logger.info("Migrated schema: relaxed NOT NULL on latitude/longitude in listings table")
            except Exception as e:
                try:
                    cursor.execute("PRAGMA legacy_alter_table=OFF;")
                    cursor.execute("PRAGMA foreign_keys=ON;")
                except Exception:
                    pass
                logger.warning("Could not relax coordinates NOT NULL constraint: %s", e)

        # Repair broken foreign keys left by earlier ALTER TABLE listings RENAME migrations
        self._repair_legacy_fk_references(cursor)

        # Migrate users table columns if existing from older schema
        cursor.execute("PRAGMA table_info(users);")
        existing_user_cols = {row["name"] for row in cursor.fetchall()}
        user_columns = [
            ("username", "TEXT"),
            ("status", "TEXT NOT NULL DEFAULT 'pending'"),
            ("registered_at", "TEXT NOT NULL DEFAULT ''"),
            ("updated_at", "TEXT NOT NULL DEFAULT ''"),
            ("last_active_at", "TEXT NOT NULL DEFAULT ''"),
            ("request_count", "INTEGER NOT NULL DEFAULT 0"),
        ]
        for col_name, col_def in user_columns:
            if col_name not in existing_user_cols:
                cursor.execute(f"ALTER TABLE users ADD COLUMN {col_name} {col_def};")
                logger.info("Migrated schema: added column %s to users table", col_name)

    def _repair_legacy_fk_references(self, cursor: sqlite3.Cursor) -> None:
        """Rebuilds child tables if SQLite ALTER RENAME rewrote their FK target to _listings_old_coords."""
        legacy_specs = [
            (
                "user_decisions",
                """
                CREATE TABLE user_decisions (
                    chat_id TEXT NOT NULL,
                    composite_id TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('new', 'wishlist', 'archived')),
                    updated_at TEXT NOT NULL,
                    notes TEXT,
                    PRIMARY KEY (chat_id, composite_id),
                    FOREIGN KEY (composite_id) REFERENCES listings(composite_id) ON DELETE CASCADE
                );
                """,
                "chat_id, composite_id, state, updated_at, notes",
                "CREATE INDEX IF NOT EXISTS idx_user_decisions_lookup ON user_decisions(chat_id, state);",
            ),
            (
                "price_history",
                """
                CREATE TABLE price_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    composite_id TEXT NOT NULL,
                    price REAL NOT NULL,
                    currency TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    FOREIGN KEY (composite_id) REFERENCES listings(composite_id) ON DELETE CASCADE
                );
                """,
                "id, composite_id, price, currency, recorded_at",
                "CREATE INDEX IF NOT EXISTS idx_price_history_composite_time ON price_history(composite_id, recorded_at DESC);",
            ),
        ]

        repaired_any = False
        for table_name, create_sql, cols, index_sql in legacy_specs:
            row = cursor.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?;",
                (table_name,),
            ).fetchone()
            if not row or not row[0] or "_listings_old_coords" not in row[0]:
                continue
            if not repaired_any:
                cursor.execute("PRAGMA foreign_keys=OFF;")
                repaired_any = True
            backup_name = f"_{table_name}_broken_fk"
            cursor.execute(f"DROP TABLE IF EXISTS {backup_name};")
            cursor.execute(f"ALTER TABLE {table_name} RENAME TO {backup_name};")
            cursor.execute(create_sql)
            cursor.execute(f"INSERT INTO {table_name} ({cols}) SELECT {cols} FROM {backup_name};")
            cursor.execute(f"DROP TABLE {backup_name};")
            cursor.execute(index_sql)
            logger.info("Repaired legacy _listings_old_coords FK reference on %s", table_name)

        if repaired_any:
            cursor.execute("PRAGMA foreign_keys=ON;")
            self._conn.commit()

    def close(self) -> None:
        """Closes the underlying SQLite connection safely."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> ListingDatabase:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def _extract_record(
        self,
        listing: Union[Any, Dict[str, Any]],
        state: str = "new",
    ) -> Dict[str, Any]:
        """Extracts and normalizes all fields into a flat dictionary matching listings schema."""
        now_iso = datetime.now(timezone.utc).isoformat()

        # Handle Pydantic model vs dictionary
        if hasattr(listing, "model_dump"):
            raw_dict = listing.model_dump()
        elif isinstance(listing, dict):
            raw_dict = dict(listing)
        else:
            raw_dict = {
                k: getattr(listing, k, None)
                for k in [
                    "id", "source", "country", "city", "title", "url",
                    "price_pln", "price_eur", "effective_price", "currency",
                    "admin_fee", "area_sqm", "rooms", "latitude", "longitude",
                    "description", "photos", "created_at"
                ]
            }

        listing_id = str(raw_dict.get("id") or "")

        # Composite ID resolution
        if hasattr(listing, "composite_id"):
            comp_id = str(listing.composite_id)
        elif raw_dict.get("composite_id"):
            comp_id = str(raw_dict["composite_id"])
        else:
            comp_id = None

        raw_source = raw_dict.get("source") or getattr(listing, "source", None)
        if raw_source and str(raw_source).strip():
            source = str(raw_source).strip().lower()
        elif comp_id and ":" in comp_id:
            source = comp_id.split(":", 1)[0].strip().lower()
        else:
            source = "sample"

        if not comp_id:
            comp_id = make_composite_id(source, listing_id)

        # URL and Canonical URL
        url = str(raw_dict.get("url") or raw_dict.get("canonical_url") or "")
        canonical_url = str(raw_dict.get("canonical_url") or normalize_url(url))

        # Country and City
        country = str(raw_dict.get("country") or "Poland").strip()
        city = str(raw_dict.get("city") or "Warsaw").strip()

        # Price, Effective Price, Currency
        price_pln = raw_dict.get("price_pln")
        price_eur = raw_dict.get("price_eur")
        c_norm = COUNTRY_SYNONYMS.get(country.lower(), country.lower())

        # If only legacy 'price' is provided, assign to price_pln or price_eur by country
        if price_pln is None and price_eur is None and raw_dict.get("price") is not None:
            try:
                base_price = float(raw_dict["price"])
                if c_norm == "italy":
                    price_eur = base_price
                else:
                    price_pln = base_price
            except (ValueError, TypeError):
                pass

        if hasattr(listing, "effective_price"):
            effective_price = float(listing.effective_price)
        elif raw_dict.get("effective_price") is not None:
            effective_price = float(raw_dict["effective_price"])
        else:
            c_norm = COUNTRY_SYNONYMS.get(country.lower(), country.lower())
            if c_norm == "italy":
                val = price_eur if price_eur is not None else price_pln
            else:
                val = price_pln if price_pln is not None else price_eur
            if val is None:
                val = raw_dict.get("price")
            try:
                effective_price = float(val or 0.0)
            except (ValueError, TypeError):
                effective_price = 0.0

        if hasattr(listing, "currency"):
            currency = str(listing.currency)
        elif raw_dict.get("currency"):
            currency = str(raw_dict["currency"])
        else:
            c_norm = COUNTRY_SYNONYMS.get(country.lower(), country.lower())
            currency = "EUR" if c_norm == "italy" else "PLN"

        # Admin fee
        if hasattr(listing, "effective_admin_fee"):
            admin_fee = float(listing.effective_admin_fee)
        else:
            admin_fee = float(raw_dict.get("admin_fee") or 0.0)

        area_sqm = float(raw_dict.get("area_sqm") or 0.0)
        rooms = int(raw_dict.get("rooms") or 1)
        lat = float(raw_dict.get("latitude") or 0.0)
        lon = float(raw_dict.get("longitude") or 0.0)
        title = str(raw_dict.get("title") or "")
        description = str(raw_dict.get("description") or "")

        # Content fingerprint
        if hasattr(listing, "content_fingerprint"):
            content_hash = str(listing.content_fingerprint)
        elif raw_dict.get("content_hash"):
            content_hash = str(raw_dict["content_hash"])
        else:
            content_hash = compute_content_fingerprint(
                country=country,
                city=city,
                latitude=lat,
                longitude=lon,
                price=effective_price,
                area_sqm=area_sqm,
            )

        # Photos JSON
        photos_val = raw_dict.get("photos")
        photos_json = raw_dict.get("photos_json")
        if photos_json is None:
            if isinstance(photos_val, (list, tuple)):
                photos_json = json.dumps(list(photos_val))
            elif isinstance(photos_val, str):
                photos_json = photos_val
            else:
                photos_json = "[]"
        elif not isinstance(photos_json, str):
            photos_json = json.dumps(photos_json)

        # Geospatial fields
        geo_obj = getattr(listing, "geo", None)
        geo_dict = raw_dict.get("geo") if isinstance(raw_dict.get("geo"), dict) else {}

        if geo_obj is not None:
            center_dist_km = getattr(geo_obj, "city_center_distance_km", None)
            center_duration_min = getattr(geo_obj, "city_center_duration_min", None)
            transit_duration_min = getattr(geo_obj, "transit_duration_min", None)
            supermarket_name = getattr(geo_obj, "nearest_supermarket_name", None)
            supermarket_walk_min = getattr(geo_obj, "nearest_supermarket_walk_min", None)
            parks_count = getattr(geo_obj, "parks_count_within_1km", 0)
            transit_dist_m = getattr(geo_obj, "transit_distance_m", None)
            hazard_flags_raw = getattr(geo_obj, "hazard_flags", None)
            if isinstance(hazard_flags_raw, list):
                hazard_flags = "; ".join(hazard_flags_raw) if hazard_flags_raw else None
            else:
                hazard_flags = str(hazard_flags_raw) if hazard_flags_raw else None
            hazard_count = getattr(geo_obj, "hazard_count", 0)
        else:
            center_dist_km = raw_dict.get("center_dist_km", geo_dict.get("city_center_distance_km"))
            center_duration_min = raw_dict.get("center_duration_min", geo_dict.get("city_center_duration_min"))
            transit_duration_min = raw_dict.get("transit_duration_min", geo_dict.get("transit_duration_min"))
            supermarket_name = raw_dict.get("supermarket_name", geo_dict.get("nearest_supermarket_name"))
            supermarket_walk_min = raw_dict.get("supermarket_walk_min", geo_dict.get("nearest_supermarket_walk_min"))
            parks_count = raw_dict.get("parks_count", geo_dict.get("parks_count_within_1km", 0)) or 0
            transit_dist_m = raw_dict.get("transit_dist_m", geo_dict.get("transit_distance_m"))
            hazard_raw = raw_dict.get("hazard_flags", geo_dict.get("hazard_flags"))
            if isinstance(hazard_raw, list):
                hazard_flags = "; ".join(hazard_raw) if hazard_raw else None
            else:
                hazard_flags = str(hazard_raw) if hazard_raw else None
            hazard_count = raw_dict.get("hazard_count", geo_dict.get("hazard_count", 0)) or 0

        # AI Multimodal fields
        ai_obj = getattr(listing, "ai", None)
        ai_dict = raw_dict.get("ai") if isinstance(raw_dict.get("ai"), dict) else {}

        if ai_obj is not None:
            true_monthly_cost = getattr(ai_obj, "true_total_monthly_cost", None)
            renovation_grade = getattr(ai_obj, "renovation_grade", None)
            pet_policy = getattr(ai_obj, "pet_policy", None)
            lease_terms = getattr(ai_obj, "lease_terms", None)
            red_flags_raw = getattr(ai_obj, "red_flags", None)
            if isinstance(red_flags_raw, list):
                red_flags = "; ".join(red_flags_raw) if red_flags_raw else None
            else:
                red_flags = str(red_flags_raw) if red_flags_raw else None
            suitability_score = getattr(ai_obj, "suitability_score", None)
            ai_summary = getattr(ai_obj, "summary", None)
        else:
            true_monthly_cost = raw_dict.get("true_monthly_cost", ai_dict.get("true_total_monthly_cost"))
            renovation_grade = raw_dict.get("renovation_grade", ai_dict.get("renovation_grade"))
            pet_policy = raw_dict.get("pet_policy", ai_dict.get("pet_policy"))
            lease_terms = raw_dict.get("lease_terms", ai_dict.get("lease_terms"))
            red_flags_raw = raw_dict.get("red_flags", ai_dict.get("red_flags"))
            if isinstance(red_flags_raw, list):
                red_flags = "; ".join(red_flags_raw) if red_flags_raw else None
            else:
                red_flags = str(red_flags_raw) if red_flags_raw else None
            suitability_score = raw_dict.get("suitability_score", ai_dict.get("suitability_score"))
            ai_summary = raw_dict.get("ai_summary", raw_dict.get("summary", ai_dict.get("summary")))

        # Raw JSON payload
        raw_json_val = raw_dict.get("raw_json")
        if raw_json_val is None:
            try:
                raw_json = json.dumps(raw_dict, default=str)
            except Exception:
                raw_json = "{}"
        elif isinstance(raw_json_val, str):
            raw_json = raw_json_val
        else:
            try:
                raw_json = json.dumps(raw_json_val, default=str)
            except Exception:
                raw_json = "{}"

        # State and Timestamps
        norm_state = state.lower().strip() if state else "new"
        if norm_state not in VALID_STATES:
            raise ValueError(f"Invalid state: '{state}'. Must be one of {VALID_STATES}.")

        state_updated_at = (
            raw_dict.get("state_updated_at")
            or (now_iso if norm_state != "new" else None)
        )

        created_at_raw = raw_dict.get("created_at")
        if created_at_raw:
            created_at = created_at_raw.isoformat() if hasattr(created_at_raw, "isoformat") else str(created_at_raw)
        else:
            created_at = now_iso

        first_seen_at = str(raw_dict.get("first_seen_at") or raw_dict.get("first_seen") or now_iso)
        last_seen_at = str(raw_dict.get("last_seen_at") or raw_dict.get("last_seen") or now_iso)
        dispatched_at = str(raw_dict["dispatched_at"]) if raw_dict.get("dispatched_at") else None

        deal_type_raw = str(raw_dict.get("deal_type") or getattr(listing, "deal_type", "rent") or "rent").strip().lower()
        deal_type = deal_type_raw if deal_type_raw in ("rent", "buy") else "rent"

        property_type_raw = str(raw_dict.get("property_type") or getattr(listing, "property_type", "apartment") or "apartment").strip().lower()
        property_type = property_type_raw if property_type_raw in ("apartment", "house") else "apartment"

        price_per_sqm_raw = getattr(listing, "price_per_sqm", None) or raw_dict.get("price_per_sqm")
        if price_per_sqm_raw is not None:
            try:
                price_per_sqm = round(float(price_per_sqm_raw), 2)
            except (ValueError, TypeError):
                price_per_sqm = None
        elif area_sqm > 0 and effective_price > 0:
            price_per_sqm = round(effective_price / area_sqm, 2)
        else:
            price_per_sqm = None

        prev_price_val = raw_dict.get("previous_price")
        previous_price = float(prev_price_val) if prev_price_val is not None else None
        price_drop = float(raw_dict.get("price_drop") or 0.0)
        price_drop_percent = float(raw_dict.get("price_drop_percent") or 0.0)

        return {
            "composite_id": comp_id,
            "id": listing_id,
            "source": source,
            "canonical_url": canonical_url,
            "content_hash": content_hash,
            "country": country,
            "city": city,
            "title": title,
            "url": url,
            "price_pln": price_pln,
            "price_eur": price_eur,
            "effective_price": effective_price,
            "currency": currency,
            "admin_fee": admin_fee,
            "area_sqm": area_sqm,
            "rooms": rooms,
            "latitude": lat,
            "longitude": lon,
            "description": description,
            "photos_json": photos_json,
            "center_dist_km": center_dist_km,
            "center_duration_min": center_duration_min,
            "transit_duration_min": transit_duration_min,
            "supermarket_name": supermarket_name,
            "supermarket_walk_min": supermarket_walk_min,
            "parks_count": parks_count,
            "transit_dist_m": transit_dist_m,
            "hazard_flags": hazard_flags,
            "hazard_count": hazard_count,
            "true_monthly_cost": true_monthly_cost,
            "renovation_grade": renovation_grade,
            "pet_policy": pet_policy,
            "lease_terms": lease_terms,
            "red_flags": red_flags,
            "suitability_score": suitability_score,
            "ai_summary": ai_summary,
            "raw_json": raw_json,
            "deal_type": deal_type,
            "property_type": property_type,
            "price_per_sqm": price_per_sqm,
            "previous_price": previous_price,
            "price_drop": price_drop,
            "price_drop_percent": price_drop_percent,
            "state": norm_state,
            "state_updated_at": state_updated_at,
            "created_at": created_at,
            "first_seen_at": first_seen_at,
            "last_seen_at": last_seen_at,
            "dispatched_at": dispatched_at,
        }

    def upsert_listing(
        self,
        listing: Union[Any, Dict[str, Any]],
        state: str = "new",
        chat_id: Optional[str] = None,
    ) -> None:
        """
        Idempotently inserts or updates listing data.

        CRITICAL INVARIANT:
        If a listing already exists in state 'wishlist' or 'archived', its state is
        NEVER overwritten back to 'new' on re-scraping/upserting!
        """
        record = self._extract_record(listing, state=state)

        upsert_query = """
        INSERT INTO listings (
            composite_id, id, source, canonical_url, content_hash,
            country, city, title, url, price_pln, price_eur,
            effective_price, currency, admin_fee, area_sqm, rooms,
            latitude, longitude, description, photos_json,
            center_dist_km, center_duration_min, transit_duration_min,
            supermarket_name, supermarket_walk_min, parks_count, transit_dist_m,
            hazard_flags, hazard_count, true_monthly_cost, renovation_grade,
            pet_policy, lease_terms, red_flags, suitability_score, ai_summary, raw_json,
            deal_type, property_type, price_per_sqm, previous_price, price_drop, price_drop_percent,
            state, state_updated_at, created_at, first_seen_at, last_seen_at, dispatched_at
        ) VALUES (
            :composite_id, :id, :source, :canonical_url, :content_hash,
            :country, :city, :title, :url, :price_pln, :price_eur,
            :effective_price, :currency, :admin_fee, :area_sqm, :rooms,
            :latitude, :longitude, :description, :photos_json,
            :center_dist_km, :center_duration_min, :transit_duration_min,
            :supermarket_name, :supermarket_walk_min, :parks_count, :transit_dist_m,
            :hazard_flags, :hazard_count, :true_monthly_cost, :renovation_grade,
            :pet_policy, :lease_terms, :red_flags, :suitability_score, :ai_summary, :raw_json,
            :deal_type, :property_type, :price_per_sqm, :previous_price, :price_drop, :price_drop_percent,
            :state, :state_updated_at, :created_at, :first_seen_at, :last_seen_at, :dispatched_at
        )
        ON CONFLICT(composite_id) DO UPDATE SET
            id = excluded.id,
            source = excluded.source,
            canonical_url = excluded.canonical_url,
            content_hash = excluded.content_hash,
            country = excluded.country,
            city = excluded.city,
            title = excluded.title,
            url = excluded.url,
            price_pln = excluded.price_pln,
            price_eur = excluded.price_eur,
            effective_price = excluded.effective_price,
            currency = excluded.currency,
            admin_fee = excluded.admin_fee,
            area_sqm = excluded.area_sqm,
            rooms = excluded.rooms,
            latitude = excluded.latitude,
            longitude = excluded.longitude,
            description = excluded.description,
            photos_json = excluded.photos_json,
            center_dist_km = COALESCE(excluded.center_dist_km, listings.center_dist_km),
            center_duration_min = COALESCE(excluded.center_duration_min, listings.center_duration_min),
            transit_duration_min = COALESCE(excluded.transit_duration_min, listings.transit_duration_min),
            supermarket_name = COALESCE(excluded.supermarket_name, listings.supermarket_name),
            supermarket_walk_min = COALESCE(excluded.supermarket_walk_min, listings.supermarket_walk_min),
            parks_count = COALESCE(excluded.parks_count, listings.parks_count),
            transit_dist_m = COALESCE(excluded.transit_dist_m, listings.transit_dist_m),
            hazard_flags = COALESCE(excluded.hazard_flags, listings.hazard_flags),
            hazard_count = COALESCE(excluded.hazard_count, listings.hazard_count),
            true_monthly_cost = COALESCE(excluded.true_monthly_cost, listings.true_monthly_cost),
            renovation_grade = COALESCE(excluded.renovation_grade, listings.renovation_grade),
            pet_policy = COALESCE(excluded.pet_policy, listings.pet_policy),
            lease_terms = COALESCE(excluded.lease_terms, listings.lease_terms),
            red_flags = COALESCE(excluded.red_flags, listings.red_flags),
            suitability_score = COALESCE(excluded.suitability_score, listings.suitability_score),
            ai_summary = COALESCE(excluded.ai_summary, listings.ai_summary),
            raw_json = COALESCE(excluded.raw_json, listings.raw_json),
            deal_type = excluded.deal_type,
            property_type = excluded.property_type,
            price_per_sqm = excluded.price_per_sqm,
            previous_price = excluded.previous_price,
            price_drop = excluded.price_drop,
            price_drop_percent = excluded.price_drop_percent,
            state = CASE
                WHEN listings.state IN ('wishlist', 'archived') AND excluded.state = 'new'
                THEN listings.state
                ELSE excluded.state
            END,
            state_updated_at = CASE
                WHEN listings.state IN ('wishlist', 'archived') AND excluded.state = 'new'
                THEN listings.state_updated_at
                WHEN excluded.state != listings.state
                THEN excluded.state_updated_at
                ELSE listings.state_updated_at
            END,
            last_seen_at = excluded.last_seen_at,
            dispatched_at = COALESCE(excluded.dispatched_at, listings.dispatched_at);
        """

        with self._lock:
            with self._conn:
                cursor = self._conn.cursor()
                cursor.execute(
                    """
                    SELECT effective_price, currency, price_per_sqm, previous_price, price_drop, price_drop_percent
                    FROM listings WHERE composite_id = ? LIMIT 1
                    """,
                    (record["composite_id"],),
                )
                existing = cursor.fetchone()

                new_price = float(record["effective_price"] or 0.0)
                now_iso = datetime.now(timezone.utc).isoformat()
                price_history_to_insert = None

                if existing is not None:
                    old_price = float(existing["effective_price"] or 0.0)
                    old_curr = str(existing["currency"] or "PLN")
                    new_curr = str(record["currency"] or "PLN")

                    if old_curr != new_curr:
                        record["previous_price"] = old_price
                        record["price_drop"] = 0.0
                        record["price_drop_percent"] = 0.0
                    elif old_price > 0 and new_price < old_price:
                        drop_amount = round(old_price - new_price, 2)
                        drop_pct = round((drop_amount / old_price) * 100.0, 1)
                        record["previous_price"] = old_price
                        record["price_drop"] = drop_amount
                        record["price_drop_percent"] = drop_pct
                        price_history_to_insert = (record["composite_id"], new_price, record["currency"], now_iso)
                    elif new_price == old_price:
                        record["previous_price"] = existing["previous_price"]
                        record["price_drop"] = existing["price_drop"]
                        record["price_drop_percent"] = existing["price_drop_percent"]
                    else:  # new_price > old_price
                        record["previous_price"] = old_price
                        record["price_drop"] = 0.0
                        record["price_drop_percent"] = 0.0
                else:
                    record["previous_price"] = None
                    record["price_drop"] = 0.0
                    record["price_drop_percent"] = 0.0
                    if isinstance(listing, dict):
                        price_history_to_insert = (record["composite_id"], new_price, record["currency"], now_iso)

                self._conn.execute(upsert_query, record)

                if price_history_to_insert is not None:
                    self._conn.execute(
                        """
                        INSERT INTO price_history (composite_id, price, currency, recorded_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        price_history_to_insert,
                    )

                if chat_id is not None and record["state"] in ("wishlist", "archived"):
                    self._conn.execute(
                        """
                        INSERT INTO user_decisions (chat_id, composite_id, state, updated_at, notes)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(chat_id, composite_id) DO UPDATE SET
                            state = excluded.state,
                            updated_at = excluded.updated_at,
                            notes = excluded.notes
                        """,
                        (str(chat_id), record["composite_id"], record["state"], record["state_updated_at"], None),
                    )

                if chat_id is not None and record["state"] in ("wishlist", "archived"):
                    self._conn.execute(
                        """
                        INSERT INTO user_decisions (chat_id, composite_id, state, updated_at, notes)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(chat_id, composite_id) DO UPDATE SET
                            state = excluded.state,
                            updated_at = excluded.updated_at,
                            notes = excluded.notes
                        """,
                        (str(chat_id), record["composite_id"], record["state"], record["state_updated_at"], None),
                    )

    def set_decision(
        self,
        composite_id: str,
        chat_id: str,
        state: str,
        notes: Optional[str] = None,
    ) -> bool:
        """
        Records user decision in `user_decisions` table and updates `listings.state`.
        Returns True if listing exists and state updated, False if listing not found.
        """
        norm_state = state.lower().strip()
        if norm_state not in VALID_STATES:
            raise ValueError(f"Invalid state: '{state}'. Must be one of {VALID_STATES}.")

        with self._lock:
            cursor = self._conn.cursor()
            cursor.execute(
                "SELECT composite_id FROM listings WHERE composite_id = ? OR id = ? LIMIT 1",
                (composite_id, composite_id),
            )
            row = cursor.fetchone()
            if not row:
                return False

            real_comp_id = row[0]
            now_iso = datetime.now(timezone.utc).isoformat()

            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO user_decisions (chat_id, composite_id, state, updated_at, notes)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(chat_id, composite_id) DO UPDATE SET
                        state = excluded.state,
                        updated_at = excluded.updated_at,
                        notes = excluded.notes
                    """,
                    (str(chat_id), real_comp_id, norm_state, now_iso, notes),
                )

                # Determine effective global state without cross-user pollution:
                # 'wishlist' > 'archived' > 'new' across all users
                cursor.execute(
                    "SELECT state FROM user_decisions WHERE composite_id = ?",
                    (real_comp_id,),
                )
                user_states = {r[0] for r in cursor.fetchall()}
                if "wishlist" in user_states:
                    target_state = "wishlist"
                elif "archived" in user_states:
                    target_state = "archived"
                else:
                    target_state = norm_state

                self._conn.execute(
                    "UPDATE listings SET state = ?, state_updated_at = ? WHERE composite_id = ?",
                    (target_state, now_iso, real_comp_id),
                )
            return True

    def set_state(
        self,
        composite_id: str,
        state: str,
        chat_id: Optional[str] = None,
    ) -> bool:
        """
        Transitions listing state to 'new', 'wishlist', or 'archived'.
        If chat_id is provided, also updates user_decisions.
        Returns True if listing row was updated, False otherwise.
        """
        if chat_id is not None:
            return self.set_decision(composite_id, chat_id, state)

        norm_state = state.lower().strip()
        if norm_state not in VALID_STATES:
            raise ValueError(f"Invalid state: '{state}'. Must be one of {VALID_STATES}.")

        with self._lock:
            now_iso = datetime.now(timezone.utc).isoformat()
            with self._conn:
                cursor = self._conn.execute(
                    "UPDATE listings SET state = ?, state_updated_at = ? WHERE composite_id = ? OR id = ?",
                    (norm_state, now_iso, composite_id, composite_id),
                )
                return cursor.rowcount > 0

    def get_listing(self, composite_or_id: str) -> Optional[Dict[str, Any]]:
        """Retrieves full listing row as a dictionary with photos list deserialized."""
        with self._lock:
            cursor = self._conn.cursor()
            cursor.execute(
                "SELECT * FROM listings WHERE composite_id = ? OR id = ? LIMIT 1",
                (composite_or_id, composite_or_id),
            )
            row = cursor.fetchone()
            if not row:
                return None

            d = dict(row)
            if d.get("photos_json"):
                try:
                    d["photos"] = json.loads(d["photos_json"])
                except Exception:
                    d["photos"] = []
            else:
                d["photos"] = []
            return d

    def get_wishlist(
        self,
        chat_id: Optional[str] = None,
        city: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """
        Returns wishlist listings sorted by state_updated_at DESC (or decision updated_at DESC).
        Filters by user decision when chat_id is provided, and optionally by city.
        """
        with self._lock:
            cursor = self._conn.cursor()
            params: List[Any] = []

            if chat_id is not None:
                query = """
                SELECT l.*, ud.updated_at AS decision_updated_at, ud.notes AS decision_notes
                FROM listings l
                LEFT JOIN user_decisions ud ON l.composite_id = ud.composite_id AND ud.chat_id = ?
                WHERE (ud.state = 'wishlist')
                   OR (l.state = 'wishlist' AND NOT EXISTS (SELECT 1 FROM user_decisions ud_any WHERE ud_any.composite_id = l.composite_id))
                """
                params.append(str(chat_id))
                if city:
                    c_raw = city.strip().lower()
                    c_norm = CITY_SYNONYMS.get(c_raw, c_raw)
                    city_variants = sorted({c_raw, c_norm} | {k for k, v in CITY_SYNONYMS.items() if v == c_norm})
                    placeholders = ", ".join(["?"] * len(city_variants))
                    query += f" AND LOWER(l.city) IN ({placeholders})"
                    params.extend(city_variants)
                query += " ORDER BY COALESCE(ud.updated_at, l.state_updated_at, l.created_at) DESC LIMIT ?"
                params.append(limit)
            else:
                query = "SELECT * FROM listings WHERE state = 'wishlist'"
                if city:
                    c_raw = city.strip().lower()
                    c_norm = CITY_SYNONYMS.get(c_raw, c_raw)
                    city_variants = sorted({c_raw, c_norm} | {k for k, v in CITY_SYNONYMS.items() if v == c_norm})
                    placeholders = ", ".join(["?"] * len(city_variants))
                    query += f" AND LOWER(city) IN ({placeholders})"
                    params.extend(city_variants)
                query += " ORDER BY COALESCE(state_updated_at, created_at) DESC LIMIT ?"
                params.append(limit)

            cursor.execute(query, params)
            rows = cursor.fetchall()
            results: List[Dict[str, Any]] = []
            for row in rows:
                d = dict(row)
                if "price" not in d or d["price"] is None:
                    d["price"] = d.get("effective_price") or d.get("price_pln") or d.get("price_eur") or 0.0
                if d.get("photos_json"):
                    try:
                        d["photos"] = json.loads(d["photos_json"])
                    except Exception:
                        d["photos"] = []
                else:
                    d["photos"] = []
                results.append(d)
            return results

    def is_excluded(
        self,
        composite_id: str,
        canonical_url: Optional[str] = None,
        content_hash: Optional[str] = None,
        chat_id: Optional[str] = None,
    ) -> bool:
        """
        Returns True if the listing matches any existing listing in 'wishlist' or 'archived' state
        across Tier 1 (composite_id / id), Tier 2 (canonical_url), or Tier 3 (content_hash).
        Also checks user_decisions if chat_id is provided.
        """
        with self._lock:
            cursor = self._conn.cursor()

            # Check listings table directly
            query = """
            SELECT 1 FROM listings
            WHERE state IN ('wishlist', 'archived')
              AND (
                composite_id = ?
                OR id = ?
                OR (? IS NOT NULL AND ? != '' AND canonical_url = ?)
                OR (? IS NOT NULL AND ? != '' AND content_hash = ?)
              )
            LIMIT 1;
            """
            cursor.execute(
                query,
                (
                    composite_id,
                    composite_id,
                    canonical_url, canonical_url, canonical_url,
                    content_hash, content_hash, content_hash,
                ),
            )
            if cursor.fetchone():
                return True

            # If chat_id is provided, check user_decisions for this user; otherwise check all user decisions
            if chat_id is not None:
                ud_query = """
                SELECT 1 FROM user_decisions ud
                JOIN listings l ON ud.composite_id = l.composite_id
                WHERE ud.chat_id = ?
                  AND ud.state IN ('wishlist', 'archived')
                  AND (
                    l.composite_id = ?
                    OR l.id = ?
                    OR (? IS NOT NULL AND ? != '' AND l.canonical_url = ?)
                    OR (? IS NOT NULL AND ? != '' AND l.content_hash = ?)
                  )
                LIMIT 1;
                """
                cursor.execute(
                    ud_query,
                    (
                        str(chat_id),
                        composite_id,
                        composite_id,
                        canonical_url, canonical_url, canonical_url,
                        content_hash, content_hash, content_hash,
                    ),
                )
                if cursor.fetchone():
                    return True
            else:
                ud_any_query = """
                SELECT 1 FROM user_decisions ud
                JOIN listings l ON ud.composite_id = l.composite_id
                WHERE ud.state IN ('wishlist', 'archived')
                  AND (
                    l.composite_id = ?
                    OR l.id = ?
                    OR (? IS NOT NULL AND ? != '' AND l.canonical_url = ?)
                    OR (? IS NOT NULL AND ? != '' AND l.content_hash = ?)
                  )
                LIMIT 1;
                """
                cursor.execute(
                    ud_any_query,
                    (
                        composite_id,
                        composite_id,
                        canonical_url, canonical_url, canonical_url,
                        content_hash, content_hash, content_hash,
                    ),
                )
                if cursor.fetchone():
                    return True

            return False

    def migrate_from_json(self, json_path: str = "data/seen_listings.json") -> int:
        """
        One-time seamless migration of existing seen_listings.json into SQLite.
        Inserts legacy records with state 'new' if not already present.
        Returns count of listings migrated.
        """
        p = Path(json_path)
        if not p.exists():
            logger.info("Migration source %s does not exist, skipping.", json_path)
            return 0

        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as exc:
            logger.warning("Failed to read JSON for migration from %s: %s", json_path, exc)
            return 0

        if isinstance(data, dict):
            if "listings" in data:
                listings_data = data["listings"]
                if isinstance(listings_data, dict):
                    items = list(listings_data.values())
                elif isinstance(listings_data, list):
                    items = listings_data
                else:
                    items = []
            else:
                items = list(data.values())
        elif isinstance(data, list):
            items = data
        else:
            logger.warning(
                "Unrecognized JSON root format in %s: expected dict or list, got %s",
                json_path,
                type(data).__name__,
            )
            return 0

        migrated_count = 0
        with self._lock:
            for item in items:
                if not isinstance(item, dict):
                    continue
                comp_id = item.get("composite_id") or make_composite_id(
                    item.get("source", "unknown"),
                    item.get("id", ""),
                )
                # Check if already present
                existing = self.get_listing(comp_id)
                if existing is None:
                    try:
                        self.upsert_listing(item, state="new")
                        migrated_count += 1
                    except Exception as exc:
                        logger.warning("Failed migrating item %s: %s", comp_id, exc)

        logger.info("Migrated %d listings from %s to SQLite.", migrated_count, json_path)
        return migrated_count

    def count_listings(self, state: Optional[str] = None) -> int:
        """Utility helper to count listings, optionally filtered by state."""
        with self._lock:
            cursor = self._conn.cursor()
            if state:
                cursor.execute("SELECT COUNT(*) FROM listings WHERE state = ?", (state,))
            else:
                cursor.execute("SELECT COUNT(*) FROM listings")
            row = cursor.fetchone()
            return int(row[0]) if row else 0

    # -------------------------------------------------------------------------
    # User Management & Access Control (Milestone 1 / R2)
    # -------------------------------------------------------------------------

    def get_user_status(self, chat_id: str) -> Optional[str]:
        """Returns authorization status ('pending', 'active', 'banned') or None if not registered."""
        with self._lock:
            cursor = self._conn.cursor()
            cursor.execute("SELECT status FROM users WHERE chat_id = ? LIMIT 1;", (str(chat_id).strip(),))
            row = cursor.fetchone()
            return str(row["status"]) if row else None

    def register_user(self, chat_id: str, username: Optional[str] = None) -> str:
        """Registers a new user in 'pending' status or updates last_active_at/username if already registered."""
        cid = str(chat_id).strip()
        u_name = "" if username == "" else (username.strip() if username is not None else None)
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._conn:
                cursor = self._conn.cursor()
                cursor.execute("SELECT status, username FROM users WHERE chat_id = ? LIMIT 1;", (cid,))
                existing = cursor.fetchone()
                if existing:
                    if u_name is not None and u_name != existing["username"]:
                        cursor.execute("UPDATE users SET last_active_at = ?, updated_at = ?, username = ? WHERE chat_id = ?;", (now_iso, now_iso, u_name, cid))
                    else:
                        cursor.execute("UPDATE users SET last_active_at = ?, updated_at = ? WHERE chat_id = ?;", (now_iso, now_iso, cid))
                    return str(existing["status"])
                else:
                    cursor.execute(
                        """
                        INSERT INTO users (chat_id, username, status, registered_at, updated_at, last_active_at, request_count)
                        VALUES (?, ?, 'pending', ?, ?, ?, 0)
                        """,
                        (cid, u_name, now_iso, now_iso, now_iso),
                    )
                    return "pending"

    def set_user_status(self, chat_id: str, status: str) -> None:
        """Sets user status ('pending', 'active', 'banned'). Inserts record if user does not exist yet."""
        cid = str(chat_id).strip()
        norm_status = status.lower().strip()
        if norm_status not in ("pending", "active", "banned"):
            raise ValueError(f"Invalid status '{status}'. Must be one of: 'pending', 'active', 'banned'")
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._conn:
                cursor = self._conn.cursor()
                cursor.execute("UPDATE users SET status = ?, last_active_at = ?, updated_at = ? WHERE chat_id = ?;", (norm_status, now_iso, now_iso, cid))
                if cursor.rowcount == 0:
                    cursor.execute(
                        """
                        INSERT INTO users (chat_id, username, status, registered_at, updated_at, last_active_at, request_count)
                        VALUES (?, NULL, ?, ?, ?, ?, 0)
                        """,
                        (cid, norm_status, now_iso, now_iso, now_iso),
                    )

    def increment_user_request_count(self, chat_id: str) -> int:
        """Increments request count for user and returns the new count."""
        cid = str(chat_id).strip()
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._conn:
                cursor = self._conn.cursor()
                cursor.execute("UPDATE users SET request_count = request_count + 1, last_active_at = ?, updated_at = ? WHERE chat_id = ?;", (now_iso, now_iso, cid))
                if cursor.rowcount == 0:
                    cursor.execute(
                        """
                        INSERT INTO users (chat_id, username, status, registered_at, updated_at, last_active_at, request_count)
                        VALUES (?, NULL, 'pending', ?, ?, ?, 1)
                        """,
                        (cid, now_iso, now_iso, now_iso),
                    )
                    return 1
                cursor.execute("SELECT request_count FROM users WHERE chat_id = ? LIMIT 1;", (cid,))
                row = cursor.fetchone()
                return int(row["request_count"]) if row else 1

    def get_all_users(self) -> List[Dict[str, Any]]:
        """Returns all registered users ordered by registration timestamp."""
        with self._lock:
            cursor = self._conn.cursor()
            cursor.execute("SELECT * FROM users ORDER BY registered_at ASC;")
            return [dict(row) for row in cursor.fetchall()]

    # -------------------------------------------------------------------------
    # Spatial & Attribute Search (Milestone 1 / R3, R4)
    # -------------------------------------------------------------------------

    def search_listings(
        self,
        city: Optional[str] = None,
        deal_type: Optional[str] = None,
        property_type: Optional[str] = None,
        min_price: Optional[float] = None,
        max_price: Optional[float] = None,
        polygon: Optional[Sequence[Sequence[float]]] = None,
        limit: int = 50,
    ) -> List[sqlite3.Row]:
        """
        Searches listings with two-stage spatial filter (bounding-box SQL + Python ray-casting)
        and exact matching for deal_type and property_type.
        """
        from src.enrichment.geo_utils import get_polygon_bounding_box, is_point_in_polygon

        where_clauses: List[str] = []
        params: List[Any] = []

        if city and city.strip().lower() not in ("all", "*"):
            c_raw = city.strip().lower()
            c_norm = CITY_SYNONYMS.get(c_raw, c_raw)
            city_variants = sorted({c_raw, c_norm} | {k for k, v in CITY_SYNONYMS.items() if v == c_norm})
            placeholders = ", ".join(["?"] * len(city_variants))
            where_clauses.append(f"LOWER(city) IN ({placeholders})")
            params.extend(city_variants)

        if deal_type and deal_type.strip().lower() not in ("all", "*"):
            where_clauses.append("deal_type = ?")
            params.append(deal_type.strip().lower())

        if property_type and property_type.strip().lower() not in ("all", "*"):
            where_clauses.append("property_type = ?")
            params.append(property_type.strip().lower())

        if min_price is not None:
            where_clauses.append("effective_price >= ?")
            params.append(float(min_price))

        if max_price is not None:
            where_clauses.append("effective_price <= ?")
            params.append(float(max_price))

        has_polygon = polygon is not None
        if has_polygon:
            if not polygon or len(polygon) < 3:
                return []
            bbox = get_polygon_bounding_box(polygon)
            if bbox is None:
                return []
            min_lat, max_lat, min_lon, max_lon = bbox
            where_clauses.append("latitude BETWEEN ? AND ?")
            where_clauses.append("longitude BETWEEN ? AND ?")
            params.extend([min_lat, max_lat, min_lon, max_lon])

        query = "SELECT * FROM listings"
        if where_clauses:
            query += " WHERE " + " AND ".join(where_clauses)
        query += " ORDER BY created_at DESC"

        with self._lock:
            cursor = self._conn.cursor()
            if not has_polygon:
                query += " LIMIT ?"
                params.append(limit)
                cursor.execute(query, params)
                return list(cursor.fetchall())
            else:
                cursor.execute(query, params)
                rows = cursor.fetchall()
                filtered: List[sqlite3.Row] = []
                for row in rows:
                    if row["latitude"] is None or row["longitude"] is None:
                        continue
                    try:
                        lat = float(row["latitude"])
                        lon = float(row["longitude"])
                    except (ValueError, TypeError):
                        continue
                    if lat == 0.0 and lon == 0.0:
                        continue
                    if is_point_in_polygon(lat, lon, polygon):
                        filtered.append(row)
                        if len(filtered) >= limit:
                            break
                return filtered

    # -------------------------------------------------------------------------
    # Distributed Scheduler Lease Locks (Milestone 1 / R1)
    # -------------------------------------------------------------------------

    def acquire_scheduler_lock(
        self,
        lock_name: str,
        holder_id: str,
        ttl_seconds: float = 300,
    ) -> bool:
        """
        Attempts to acquire a named lease lock for distributed multi-instance execution.
        Returns True if acquired or renewed, False if held by another active holder.
        """
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        expires_iso = (now_dt + timedelta(seconds=float(ttl_seconds))).isoformat()

        with self._lock, self._conn:
            cursor = self._conn.cursor()
            cursor.execute(
                "SELECT holder_id, expires_at FROM scheduler_locks WHERE lock_name = ?;",
                (lock_name,),
            )
            row = cursor.fetchone()

            if row is None:
                try:
                    cursor.execute(
                        "INSERT INTO scheduler_locks (lock_name, holder_id, acquired_at, expires_at) VALUES (?, ?, ?, ?);",
                        (lock_name, holder_id, now_iso, expires_iso),
                    )
                    return True
                except sqlite3.IntegrityError:
                    return False

            if row["holder_id"] == holder_id or str(row["expires_at"]) <= now_iso:
                cursor.execute(
                    """
                    UPDATE scheduler_locks
                    SET holder_id = ?, acquired_at = ?, expires_at = ?
                    WHERE lock_name = ? AND (holder_id = ? OR expires_at <= ?);
                    """,
                    (holder_id, now_iso, expires_iso, lock_name, row["holder_id"], now_iso),
                )
                return cursor.rowcount > 0

            return False

    def release_scheduler_lock(
        self,
        lock_name: str,
        holder_id: str,
    ) -> bool:
        """
        Releases a named lease lock if currently held by the specified holder.
        Returns True if released, False if not held or held by another holder.
        """
        with self._lock, self._conn:
            cursor = self._conn.cursor()
            cursor.execute(
                "DELETE FROM scheduler_locks WHERE lock_name = ? AND holder_id = ?;",
                (lock_name, holder_id),
            )
            return cursor.rowcount > 0

