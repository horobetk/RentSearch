"""
Spatial disk cache for RentSearch geospatial enrichment operations.
Provides thread-safe, SQLite-backed caching with 4-decimal place spatial
normalization (~11m resolution), TTL expiration, and corruption recovery.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import threading
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("rentsearch.spatial_cache")


def normalize_coordinates(lat: float, lon: float, precision: int = 4) -> Tuple[float, float]:
    """
    Normalize latitude and longitude to fixed decimal precision.
    Precision 4 corresponds to ~11.1 meters resolution.
    """
    return round(float(lat), precision), round(float(lon), precision)


def build_cache_key(query_type: str, lat: float, lon: float, **kwargs: Any) -> str:
    """
    Generate a deterministic SHA-256 cache key from normalized coordinates and parameters.
    """
    norm_lat, norm_lon = normalize_coordinates(lat, lon, precision=4)
    sorted_params = ":".join(f"{k}={v}" for k, v in sorted(kwargs.items()) if v is not None)
    raw_key = f"{query_type}:{norm_lat:.4f}:{norm_lon:.4f}:{sorted_params}"
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def build_route_cache_key(
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
    profile: str = "driving",
) -> str:
    """
    Generate a deterministic cache key for two-point routing calculations.
    """
    n_lat1, n_lon1 = normalize_coordinates(lat1, lon1, precision=4)
    n_lat2, n_lon2 = normalize_coordinates(lat2, lon2, precision=4)
    raw_key = f"osrm:{profile}:{n_lat1:.4f},{n_lon1:.4f}->{n_lat2:.4f},{n_lon2:.4f}"
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


class SpatialCache:
    """
    Thread-safe SQLite persistent disk cache for geospatial and routing queries.
    """

    def __init__(
        self,
        db_path: str = "data/cache/geospatial_cache.db",
        default_ttl_days: int = 30,
    ) -> None:
        self.db_path = db_path
        self.default_ttl_days = default_ttl_days
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._init_db()

    def _init_db(self) -> None:
        """Initialize SQLite database, directory structure, and schema."""
        with self._lock:
            if self.db_path != ":memory:":
                db_dir = os.path.dirname(self.db_path)
                if db_dir:
                    os.makedirs(db_dir, exist_ok=True)

            try:
                self._conn = sqlite3.connect(
                    self.db_path,
                    timeout=15.0,
                    check_same_thread=False,
                )
                self._conn.row_factory = sqlite3.Row
                if self.db_path != ":memory:":
                    self._conn.execute("PRAGMA journal_mode = WAL;")
                    self._conn.execute("PRAGMA synchronous = NORMAL;")

                self._create_schema()
            except sqlite3.DatabaseError as e:
                logger.warning("Corrupt spatial cache database at %s: %s. Reinitializing.", self.db_path, e)
                self._handle_corrupt_db()

    def _create_schema(self) -> None:
        """Create cache table and indexes."""
        if self._conn is None:
            return
        query = """
        CREATE TABLE IF NOT EXISTS spatial_cache (
            cache_key TEXT PRIMARY KEY,
            query_type TEXT NOT NULL,
            norm_lat REAL NOT NULL,
            norm_lon REAL NOT NULL,
            response_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_spatial_cache_expires ON spatial_cache(expires_at);
        """
        self._conn.executescript(query)
        self._conn.commit()

    def _handle_corrupt_db(self) -> None:
        """Quarantine corrupted database and initialize a fresh store."""
        if self._conn:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

        if self.db_path != ":memory:" and os.path.exists(self.db_path):
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            backup_path = f"{self.db_path}.corrupt.{timestamp}"
            try:
                shutil.move(self.db_path, backup_path)
                logger.info("Quarantined corrupt cache DB to %s", backup_path)
            except Exception as ex:
                logger.error("Failed to move corrupt cache DB %s: %s", self.db_path, ex)

        self._conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._create_schema()

    def get(self, cache_key: str) -> Optional[Dict[str, Any]]:
        """
        Retrieve cached JSON data by key.
        Returns None if missing or expired.
        """
        with self._lock:
            if not self._conn:
                return None
            try:
                cursor = self._conn.execute(
                    "SELECT response_json, expires_at FROM spatial_cache WHERE cache_key = ?",
                    (cache_key,),
                )
                row = cursor.fetchone()
                if not row:
                    return None

                expires_at_str = row["expires_at"]
                expires_at = datetime.fromisoformat(expires_at_str)
                now = datetime.now(timezone.utc)

                if expires_at < now:
                    # Expired entry: evict immediately
                    self._conn.execute("DELETE FROM spatial_cache WHERE cache_key = ?", (cache_key,))
                    self._conn.commit()
                    return None

                return json.loads(row["response_json"])
            except (sqlite3.DatabaseError, json.JSONDecodeError, ValueError) as e:
                logger.warning("Cache read failed for key %s: %s", cache_key, e)
                return None

    def set(
        self,
        cache_key: str,
        data: Dict[str, Any],
        query_type: str = "general",
        lat: float = 0.0,
        lon: float = 0.0,
        ttl_days: Optional[int] = None,
    ) -> None:
        """
        Store JSON data with coordinate metadata and expiration TTL.
        """
        with self._lock:
            if not self._conn:
                return
            days = ttl_days if ttl_days is not None else self.default_ttl_days
            now = datetime.now(timezone.utc)
            expires_at = now + timedelta(days=days)
            norm_lat, norm_lon = normalize_coordinates(lat, lon, precision=4)

            try:
                response_json = json.dumps(data, ensure_ascii=False)
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO spatial_cache (
                        cache_key, query_type, norm_lat, norm_lon, response_json, created_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cache_key,
                        query_type,
                        norm_lat,
                        norm_lon,
                        response_json,
                        now.isoformat(),
                        expires_at.isoformat(),
                    ),
                )
                self._conn.commit()
            except sqlite3.DatabaseError as e:
                logger.warning("Cache write failed for key %s: %s", cache_key, e)

    def delete(self, cache_key: str) -> bool:
        """Delete an individual entry by key."""
        with self._lock:
            if not self._conn:
                return False
            cursor = self._conn.execute("DELETE FROM spatial_cache WHERE cache_key = ?", (cache_key,))
            self._conn.commit()
            return cursor.rowcount > 0

    def purge_expired(self) -> int:
        """Evict all expired entries from cache table. Returns count of deleted entries."""
        with self._lock:
            if not self._conn:
                return 0
            now_iso = datetime.now(timezone.utc).isoformat()
            cursor = self._conn.execute("DELETE FROM spatial_cache WHERE expires_at < ?", (now_iso,))
            self._conn.commit()
            return cursor.rowcount

    def clear(self) -> None:
        """Clear all entries from cache table."""
        with self._lock:
            if self._conn:
                self._conn.execute("DELETE FROM spatial_cache")
                self._conn.commit()

    def stats(self) -> Dict[str, Any]:
        """Return cache health metrics."""
        with self._lock:
            if not self._conn:
                return {"total_entries": 0, "active_entries": 0, "expired_entries": 0}
            now_iso = datetime.now(timezone.utc).isoformat()
            total = self._conn.execute("SELECT COUNT(*) FROM spatial_cache").fetchone()[0]
            expired = self._conn.execute(
                "SELECT COUNT(*) FROM spatial_cache WHERE expires_at < ?", (now_iso,)
            ).fetchone()[0]
            return {
                "total_entries": total,
                "active_entries": total - expired,
                "expired_entries": expired,
                "db_path": self.db_path,
            }

    def close(self) -> None:
        """Close SQLite database connection."""
        with self._lock:
            if self._conn:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def __enter__(self) -> SpatialCache:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()
