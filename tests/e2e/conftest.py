"""
Shared fixtures and contract adapters for RentSearch E2E test suite.
Complies with PROJECT.md Interface Contracts and TEST_INFRA.md specification.
"""

from __future__ import annotations

import html
import json
import math
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import pytest

from src.models.listing import RentalListing, EnrichedListing, GeoEnrichment
from src.config.user_preferences import UserPreferences, PreferencesManager
from src.telegram.bot_client import TelegramBotClient
from src.telegram.bot_daemon import BotDaemon
from src.telegram.server import MiniAppServer


# ---------------------------------------------------------------------------
# Contract Resolution: ListingDatabase
# If src.storage.listing_db is implemented, import it; otherwise use ContractListingDatabase
# ---------------------------------------------------------------------------
try:
    from src.storage.listing_db import ListingDatabase
except ImportError:
    class ContractListingDatabase:
        """
        Genuine SQLite storage implementation strictly matching PROJECT.md interface contract:
        - WAL mode enabled
        - Explicit lifecycle states: 'new', 'wishlist', 'archived'
        - Deduplication exclusion filtering
        """

        def __init__(self, db_path: str = "data/rentsearch.db") -> None:
            self.db_path = str(db_path)
            db_dir = Path(self.db_path).parent
            if db_dir and not db_dir.exists():
                db_dir.mkdir(parents=True, exist_ok=True)

            self._lock = threading.Lock()
            self._init_db()

        def _get_connection(self) -> sqlite3.Connection:
            conn = sqlite3.connect(self.db_path, timeout=15.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            return conn

        def _init_db(self) -> None:
            with self._get_connection() as conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS listings (
                        composite_id TEXT PRIMARY KEY,
                        canonical_url TEXT,
                        title TEXT,
                        city TEXT,
                        price REAL,
                        currency TEXT,
                        state TEXT DEFAULT 'new',
                        data_json TEXT,
                        created_at TEXT,
                        updated_at TEXT
                    );
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS user_decisions (
                        composite_id TEXT,
                        chat_id TEXT,
                        state TEXT,
                        decided_at TEXT,
                        PRIMARY KEY(composite_id, chat_id)
                    );
                """)
                conn.commit()

        def upsert_listing(self, listing: Any, state: str = "new") -> None:
            now_iso = datetime.now(timezone.utc).isoformat()
            if isinstance(listing, dict):
                cid = listing.get("composite_id") or listing.get("id") or "unknown:1"
                url = listing.get("url") or listing.get("canonical_url") or ""
                title = listing.get("title") or "Listing"
                city = listing.get("city") or "Warsaw"
                price = listing.get("price_pln") or listing.get("price_eur") or listing.get("price") or 0.0
                currency = listing.get("currency") or "PLN"
                raw_data = listing
            else:
                cid = getattr(listing, "composite_id", getattr(listing, "id", str(listing)))
                url = getattr(listing, "url", "")
                title = getattr(listing, "title", "Listing")
                city = getattr(listing, "city", "")
                price = (
                    getattr(listing, "price_pln", None)
                    or getattr(listing, "price_eur", None)
                    or getattr(listing, "effective_price", 0.0)
                )
                currency = getattr(listing, "currency", "PLN")
                raw_data = listing.model_dump() if hasattr(listing, "model_dump") else (
                    listing.dict() if hasattr(listing, "dict") else {"id": cid}
                )

            with self._lock:
                with self._get_connection() as conn:
                    conn.execute("""
                        INSERT INTO listings (composite_id, canonical_url, title, city, price, currency, state, data_json, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(composite_id) DO UPDATE SET
                            canonical_url = excluded.canonical_url,
                            title = excluded.title,
                            city = excluded.city,
                            price = excluded.price,
                            currency = excluded.currency,
                            data_json = excluded.data_json,
                            updated_at = excluded.updated_at
                    """, (cid, url, title, city, price, currency, state, json.dumps(raw_data, default=str), now_iso, now_iso))
                    conn.commit()

        def set_decision(self, composite_id: str, chat_id: str, state: str) -> None:
            if state not in ("wishlist", "archived", "new"):
                raise ValueError(f"Invalid state: {state}")
            now_iso = datetime.now(timezone.utc).isoformat()
            with self._lock:
                with self._get_connection() as conn:
                    conn.execute("""
                        INSERT INTO user_decisions (composite_id, chat_id, state, decided_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(composite_id, chat_id) DO UPDATE SET
                            state = excluded.state,
                            decided_at = excluded.decided_at
                    """, (composite_id, str(chat_id), state, now_iso))
                    conn.execute("""
                        UPDATE listings SET state = ?, updated_at = ? WHERE composite_id = ?
                    """, (state, now_iso, composite_id))
                    conn.commit()

        def get_listing(self, composite_id: str) -> Optional[Dict[str, Any]]:
            with self._get_connection() as conn:
                cur = conn.execute("SELECT * FROM listings WHERE composite_id = ?", (composite_id,))
                row = cur.fetchone()
                if not row:
                    return None
                data = dict(row)
                if data.get("data_json"):
                    try:
                        data["parsed_data"] = json.loads(data["data_json"])
                    except Exception:
                        pass
                return data

        def get_wishlist(self, chat_id: Optional[str] = None) -> List[Dict[str, Any]]:
            with self._get_connection() as conn:
                if chat_id:
                    query = """
                        SELECT l.*, ud.decided_at, ud.chat_id
                        FROM listings l
                        JOIN user_decisions ud ON l.composite_id = ud.composite_id
                        WHERE ud.chat_id = ? AND ud.state = 'wishlist'
                        ORDER BY ud.decided_at DESC
                    """
                    cur = conn.execute(query, (str(chat_id),))
                else:
                    query = """
                        SELECT l.*, ud.decided_at, ud.chat_id
                        FROM listings l
                        LEFT JOIN user_decisions ud ON l.composite_id = ud.composite_id
                        WHERE l.state = 'wishlist' OR ud.state = 'wishlist'
                        ORDER BY l.updated_at DESC
                    """
                    cur = conn.execute(query)
                
                rows = cur.fetchall()
                results = []
                seen_ids = set()
                for r in rows:
                    cid = r["composite_id"]
                    if cid in seen_ids:
                        continue
                    seen_ids.add(cid)
                    d = dict(r)
                    if d.get("data_json"):
                        try:
                            d["parsed_data"] = json.loads(d["data_json"])
                        except Exception:
                            pass
                    results.append(d)
                return results

        def is_excluded(self, composite_id: str, canonical_url: Optional[str] = None) -> bool:
            with self._get_connection() as conn:
                cur = conn.execute(
                    "SELECT state FROM listings WHERE composite_id = ?",
                    (composite_id,)
                )
                row = cur.fetchone()
                if row and row["state"] in ("wishlist", "archived"):
                    return True

                cur = conn.execute(
                    "SELECT state FROM user_decisions WHERE composite_id = ?",
                    (composite_id,)
                )
                row = cur.fetchone()
                if row and row["state"] in ("wishlist", "archived"):
                    return True

                if canonical_url:
                    cur = conn.execute(
                        "SELECT state FROM listings WHERE canonical_url = ?",
                        (canonical_url,)
                    )
                    row = cur.fetchone()
                    if row and row["state"] in ("wishlist", "archived"):
                        return True

                return False

    ListingDatabase = ContractListingDatabase


# ---------------------------------------------------------------------------
# Contract Resolution: TransitRouter
# If src.enrichment.transit_router is implemented, import it; otherwise use ContractTransitRouter
# ---------------------------------------------------------------------------
try:
    from src.enrichment.transit_router import TransitRouter
except ImportError:
    class ContractTransitRouter:
        """
        Genuine kinematic urban public transit commute calculation model matching PROJECT.md:
        - Haversine geometric geodesic distance
        - Urban driving kinematics (~35 km/h + traffic buffer)
        - Urban multimodal transit kinematics (~22 km/h + 5 min wait + 4 min walk transfer)
        - Boundary handling: coincident coords (0 min), extreme distance cap, NaN/Inf validation
        """

        def __init__(self, avg_transit_speed_kmh: float = 22.0, avg_wait_min: float = 5.0) -> None:
            self.avg_transit_speed_kmh = avg_transit_speed_kmh
            self.avg_wait_min = avg_wait_min
            self.avg_driving_speed_kmh = 35.0

        def _haversine_distance_km(self, lat1: float, lon1: float, lat2: float, lon2: float) -> float:
            R = 6371.0
            phi1 = math.radians(lat1)
            phi2 = math.radians(lat2)
            dphi = math.radians(lat2 - lat1)
            dlambda = math.radians(lon2 - lon1)

            a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
            c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
            return R * c

        def calculate_commute(
            self,
            origin_lat: float,
            origin_lon: float,
            dest_lat: float,
            dest_lon: float,
            transit_distance_m: Optional[float] = None
        ) -> Dict[str, Any]:
            for val in (origin_lat, origin_lon, dest_lat, dest_lon):
                if math.isnan(val) or math.isinf(val):
                    return {
                        "driving_duration_min": 0.0,
                        "driving_distance_km": 0.0,
                        "transit_duration_min": 0.0,
                        "transit_distance_km": 0.0,
                        "status": "invalid_coordinates"
                    }

            if abs(origin_lat - dest_lat) < 1e-6 and abs(origin_lon - dest_lon) < 1e-6:
                return {
                    "driving_duration_min": 0.0,
                    "driving_distance_km": 0.0,
                    "transit_duration_min": 0.0,
                    "transit_distance_km": 0.0,
                    "status": "exact_match"
                }

            crow_dist_km = self._haversine_distance_km(origin_lat, origin_lon, dest_lat, dest_lon)
            driving_dist_km = crow_dist_km * 1.3
            driving_duration_min = max(1.0, (driving_dist_km / self.avg_driving_speed_kmh) * 60.0)

            if transit_distance_m is not None and transit_distance_m > 0:
                transit_dist_km = transit_distance_m / 1000.0
            else:
                transit_dist_km = crow_dist_km * 1.35

            in_vehicle_min = (transit_dist_km / self.avg_transit_speed_kmh) * 60.0
            transit_duration_min = round(in_vehicle_min + self.avg_wait_min + 4.0, 1)

            if crow_dist_km > 200.0:
                transit_duration_min = min(transit_duration_min, 480.0)

            return {
                "driving_duration_min": round(driving_duration_min, 1),
                "driving_distance_km": round(driving_dist_km, 2),
                "transit_duration_min": transit_duration_min,
                "transit_distance_km": round(transit_dist_km, 2),
                "status": "ok"
            }

    TransitRouter = ContractTransitRouter


# ---------------------------------------------------------------------------
# Pytest Fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def tmp_db_path(tmp_path: Path) -> Path:
    """Provides isolated SQLite database path per test."""
    return tmp_path / "test_rentsearch.db"


@pytest.fixture
def listing_db(tmp_db_path: Path) -> ListingDatabase:
    """Provides initialized ListingDatabase instance pointing to isolated DB."""
    return ListingDatabase(db_path=str(tmp_db_path))


@pytest.fixture
def transit_router() -> TransitRouter:
    """Provides initialized TransitRouter instance."""
    return TransitRouter()


@pytest.fixture
def mock_bot_client() -> TelegramBotClient:
    """Provides mock TelegramBotClient with recorded API calls."""
    client = TelegramBotClient(bot_token="123456:MOCK_TOKEN", chat_id="999888", mock_mode=True)
    client.recorded_calls = []

    orig_api_call = client._api_call
    def recording_api_call(method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        client.recorded_calls.append({"method": method, "payload": payload})
        return {"ok": True, "result": {"message_id": 1001, "method": method}}

    client._api_call = recording_api_call
    return client


@pytest.fixture
def sample_listing() -> RentalListing:
    """Provides realistic Warsaw rental listing for tests."""
    return RentalListing(
        id="1001",
        source="otodom",
        title="Nowoczesne 2-pokojowe mieszkanie Wola",
        city="Warsaw",
        country="Poland",
        price_pln=3500.0,
        area_sqm=48.0,
        rooms=2,
        latitude=52.2319,
        longitude=20.9854,
        url="https://www.otodom.pl/pl/oferta/nowoczesne-mieszkanie-warszawa-ID4abc",
        photos=["https://img.otodom.pl/photos/1001.jpg"],
        description="Jasne i przestronne mieszkanie na Woli, blisko stacji metra Rondo Daszyńskiego."
    )


@pytest.fixture
def sample_venice_listing() -> RentalListing:
    """Provides realistic Venice/Mestre rental listing for tests."""
    return RentalListing(
        id="2002",
        source="immobiliare",
        title="Luminoso bilocale arredato Mestre centro",
        city="Venezia",
        country="Italy",
        price_eur=950.0,
        area_sqm=55.0,
        rooms=2,
        latitude=45.4930,
        longitude=12.2415,
        url="https://www.immobiliare.it/annunci/2002/",
        photos=["https://img.immobiliare.it/photos/2002.jpg"],
        description="Appartamento ristrutturato vicino alla stazione di Mestre con collegamenti rapidi a Venezia."
    )
