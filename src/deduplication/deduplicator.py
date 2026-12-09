"""
RentSearch Deduplication Engine
Provides multi-tier deduplication (Composite ID, Canonical URL, SHA-256 Content Fingerprint)
with atomic file persistence to data/seen_listings.json.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Set, Union

if TYPE_CHECKING:
    from src.storage.listing_db import ListingDatabase

logger = logging.getLogger(__name__)

# Tracking query parameters to strip during URL normalization
TRACKING_QUERY_PREFIXES = ("utm_", "ref_", "spm", "mc_")
TRACKING_QUERY_PARAMS = {
    "fbclid", "gclid", "gbraid", "wbraid", "msclkid", "dclid",
    "_ga", "_gl", "yclid", "ref", "referrer", "session_id",
    "sessionid", "sessionId", "token", "search[order]", "search[page]",
    "preview", "from_search"
}

# City synonym mappings to standardize cross-portal variations
CITY_SYNONYMS = {
    "warszawa": "warsaw",
    "warsaw": "warsaw",
    "venezia": "venezia",
    "venice": "venezia",
    "mestre": "venezia",
    "venezia (mestre)": "venezia",
    "venezia mestre": "venezia",
}

# Country synonym mappings to standardize cross-portal variations
COUNTRY_SYNONYMS = {
    "poland": "poland",
    "polska": "poland",
    "pl": "poland",
    "italy": "italy",
    "italia": "italy",
    "it": "italy",
}


def normalize_url(url: Optional[str]) -> str:
    """
    Normalizes a rental listing URL by stripping tracking parameters, fragments,
    redundant slashes, default ports, and sorting remaining query parameters.
    Returns empty string if URL is empty or None.
    """
    if not url or not isinstance(url, str):
        return ""

    url = url.strip()
    if not url:
        return ""

    try:
        parsed = urllib.parse.urlsplit(url)
    except Exception:
        return url

    # Lowercase scheme and hostname
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()

    # Strip default ports (:80 for http, :443 for https)
    if ":" in netloc:
        host, port = netloc.split(":", 1)
        if (scheme == "http" and port == "80") or (scheme == "https" and port == "443"):
            netloc = host

    # Normalize path (remove consecutive slashes and trailing slash on non-root)
    path = parsed.path
    while "//" in path:
        path = path.replace("//", "/")
    if path in ("", "/"):
        path = ""
    elif len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")

    # Filter and sort query parameters
    query_tuples = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    filtered = [
        (k, v) for k, v in query_tuples
        if k.lower() not in TRACKING_QUERY_PARAMS
        and not any(k.lower().startswith(p) for p in TRACKING_QUERY_PREFIXES)
    ]
    filtered.sort(key=lambda item: (item[0], item[1]))
    new_query = urllib.parse.urlencode(filtered)

    # Reassemble without fragment
    return urllib.parse.urlunsplit((scheme, netloc, path, new_query, ""))


def compute_content_fingerprint(
    country: str,
    city: str,
    latitude: Optional[float],
    longitude: Optional[float],
    price: Optional[float],
    area_sqm: Optional[float],
) -> Optional[str]:
    """
    Computes a SHA-256 content fingerprint for cross-portal duplicate detection.
    Returns None if valid coordinates are missing or zero (to prevent false collisions).
    """
    try:
        lat = float(latitude or 0.0)
    except (ValueError, TypeError):
        lat = 0.0
    try:
        lon = float(longitude or 0.0)
    except (ValueError, TypeError):
        lon = 0.0

    # Safeguard: Do not compute spatial fingerprint without valid GPS coordinates
    if abs(lat) < 1e-4 and abs(lon) < 1e-4:
        return None

    # Normalize country and city
    c_raw = (country or "").strip().lower()
    c_norm = COUNTRY_SYNONYMS.get(c_raw, c_raw)
    city_raw = (city or "").strip().lower()
    city_norm = CITY_SYNONYMS.get(city_raw, city_raw)

    lat_r = round(lat, 4)
    lon_r = round(lon, 4)
    try:
        price_val = float(price or 0.0)
    except (ValueError, TypeError):
        price_val = 0.0
    try:
        area_val = float(area_sqm or 0.0)
    except (ValueError, TypeError):
        area_val = 0.0
    price_r = round(price_val, 2)
    area_r = round(area_val, 1)

    payload = f"{c_norm}:{city_norm}:{lat_r}:{lon_r}:{price_r}:{area_r}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def make_composite_id(source: str, listing_id: str) -> str:
    """Creates a normalized composite ID `{source}:{id}`."""
    s_norm = (source or "unknown").strip().lower()
    id_norm = str(listing_id or "").strip()
    if id_norm.lower().startswith(f"{s_norm}:"):
        return id_norm.lower()
    return f"{s_norm}:{id_norm}"


class DeduplicationEngine:
    """
    High-performance, multi-tier deduplication engine with atomic JSON persistence.
    Operates three tiers of duplicate checks:
    - Tier 1: Composite ID ({source}:{id})
    - Tier 2: Canonical URL (stripped tracking params and normalized host/path)
    - Tier 3: SHA-256 Content Fingerprint (spatial-financial cross-portal matching)
    """

    def __init__(
        self,
        storage_path: str = "data/seen_listings.json",
        db: Optional[ListingDatabase] = None,
    ) -> None:
        self.storage_path = storage_path
        self.db = db
        self._lock = threading.RLock()

        # Fast in-memory sets for O(1) checks
        self._seen_composite_ids: Set[str] = set()
        self._seen_canonical_urls: Set[str] = set()
        self._seen_content_hashes: Set[str] = set()

        # In-memory listing records
        self._records: Dict[str, Dict[str, Any]] = {}

        # Load existing state if file exists
        self.load()

    def _extract_listing_fields(self, listing: Any) -> Dict[str, Any]:
        """Extracts required fields from either a RentalListing model or dictionary."""
        if hasattr(listing, "model_dump"):
            data = listing.model_dump()
        elif isinstance(listing, dict):
            data = listing
        else:
            data = {
                k: getattr(listing, k, None)
                for k in [
                    "id", "source", "country", "city", "url", "latitude",
                    "longitude", "price_pln", "price_eur", "price", "area_sqm", "title"
                ]
            }

        listing_id = str(data.get("id") or "")
        source = str(data.get("source") or "unknown")
        composite_id = make_composite_id(source, listing_id)

        url = str(data.get("url") or "")
        canonical_url = normalize_url(url)

        # Price extraction: prioritize country-aware effective_price if available
        if hasattr(listing, "effective_price"):
            price = float(listing.effective_price)
        elif data.get("effective_price") is not None:
            price = float(data["effective_price"])
        else:
            c_raw = str(data.get("country") or "").strip().lower()
            c_norm = COUNTRY_SYNONYMS.get(c_raw, c_raw)
            if c_norm == "italy":
                price = data.get("price_eur") if data.get("price_eur") is not None else data.get("price_pln")
            else:
                price = data.get("price_pln") if data.get("price_pln") is not None else data.get("price_eur")
            if price is None:
                price = data.get("price")
            try:
                price = float(price or 0.0)
            except (ValueError, TypeError):
                price = 0.0

        lat = data.get("latitude")
        lon = data.get("longitude")
        area = data.get("area_sqm")

        content_hash = compute_content_fingerprint(
            country=str(data.get("country") or ""),
            city=str(data.get("city") or ""),
            latitude=lat,
            longitude=lon,
            price=price,
            area_sqm=area,
        )

        return {
            "id": listing_id,
            "source": source,
            "composite_id": composite_id,
            "canonical_url": canonical_url,
            "content_hash": content_hash,
            "country": str(data.get("country") or ""),
            "city": str(data.get("city") or ""),
            "price": price,
            "area_sqm": float(area or 0.0) if area is not None else 0.0,
            "title": str(data.get("title") or ""),
        }

    def is_seen(self, listing: Any) -> bool:
        """
        Evaluates whether a listing has already been seen across any of the 3 tiers:
        - Tier 1: Composite ID match
        - Tier 2: Canonical URL match
        - Tier 3: SHA-256 Content Fingerprint match
        Also checks database exclusion if database backing is configured.
        """
        with self._lock:
            fields = self._extract_listing_fields(listing)

            # Check database exclusion if DB is injected
            if self.db is not None:
                try:
                    if self.db.is_excluded(
                        fields["composite_id"],
                        canonical_url=fields["canonical_url"],
                        content_hash=fields["content_hash"],
                    ):
                        return True
                except Exception as exc:
                    logger.warning("Error checking db exclusion in is_seen: %s", exc)

            # Tier 1: Composite ID
            if fields["composite_id"] in self._seen_composite_ids:
                return True

            # Tier 2: Canonical URL
            if fields["canonical_url"] and fields["canonical_url"] in self._seen_canonical_urls:
                return True

            # Tier 3: Content Fingerprint
            if fields["content_hash"] and fields["content_hash"] in self._seen_content_hashes:
                return True

            return False

    def get_duplicate_reason(self, listing: Any) -> Optional[str]:
        """Returns a descriptive string explaining which tier matched, or None."""
        with self._lock:
            fields = self._extract_listing_fields(listing)
            if self.db is not None:
                try:
                    if self.db.is_excluded(
                        fields["composite_id"],
                        canonical_url=fields["canonical_url"],
                        content_hash=fields["content_hash"],
                    ):
                        return f"Database exclusion match (archived or wishlisted: {fields['composite_id']})"
                except Exception:
                    pass
            if fields["composite_id"] in self._seen_composite_ids:
                return f"Tier 1 match (Composite ID: {fields['composite_id']})"
            if fields["canonical_url"] and fields["canonical_url"] in self._seen_canonical_urls:
                return f"Tier 2 match (Canonical URL: {fields['canonical_url']})"
            if fields["content_hash"] and fields["content_hash"] in self._seen_content_hashes:
                return f"Tier 3 match (Content Fingerprint: {fields['content_hash']})"
            return None

    def mark_seen(self, listing: Any) -> None:
        """Registers a listing as seen in all memory indexes."""
        with self._lock:
            fields = self._extract_listing_fields(listing)
            comp_id = fields["composite_id"]
            now_iso = datetime.now(timezone.utc).isoformat()

            self._seen_composite_ids.add(comp_id)
            if fields["canonical_url"]:
                self._seen_canonical_urls.add(fields["canonical_url"])
            if fields["content_hash"]:
                self._seen_content_hashes.add(fields["content_hash"])

            if comp_id in self._records:
                self._records[comp_id]["last_seen"] = now_iso
            else:
                self._records[comp_id] = {
                    "id": fields["id"],
                    "source": fields["source"],
                    "composite_id": comp_id,
                    "canonical_url": fields["canonical_url"],
                    "content_hash": fields["content_hash"],
                    "country": fields["country"],
                    "city": fields["city"],
                    "price": fields["price"],
                    "area_sqm": fields["area_sqm"],
                    "title": fields["title"],
                    "first_seen": now_iso,
                    "last_seen": now_iso,
                }

    def filter_new(
        self,
        listings: Iterable[Any],
        auto_mark: bool = False,
        ignore_historical: bool = False,
    ) -> List[Any]:
        """
        Filters a collection of listings, returning only new (unseen) listings.
        Internal batch deduplication is applied so duplicates within the input batch are dropped.
        When ignore_historical=True, bypasses checking against persisted JSON store,
        but strictly enforces intra-batch deduplication and unconditional database exclusion
        (any listing in 'wishlist' or 'archived' state is dropped).
        """
        with self._lock:
            new_listings: List[Any] = []
            # Transient sets to filter intra-batch duplicates
            batch_comp_ids: Set[str] = set()
            batch_urls: Set[str] = set()
            batch_hashes: Set[str] = set()

            for listing in listings:
                fields = self._extract_listing_fields(listing)
                comp_id = fields["composite_id"]
                url = fields["canonical_url"]
                c_hash = fields["content_hash"]

                # CRITICAL INVARIANT: Query self.db.is_excluded(...).
                # Any listing with state in 'wishlist' or 'archived' MUST be
                # unconditionally dropped, even when ignore_historical=True (e.g. --force).
                if self.db is not None:
                    try:
                        if self.db.is_excluded(comp_id, canonical_url=url, content_hash=c_hash):
                            logger.debug("Listing %s excluded: previously archived or wishlisted in database.", comp_id)
                            continue
                    except Exception as exc:
                        logger.warning("Error checking database exclusion for %s: %s", comp_id, exc)

                is_duplicate = False
                # Check against persisted store (bypassed if ignore_historical=True)
                if not ignore_historical:
                    is_duplicate = (
                        comp_id in self._seen_composite_ids
                        or (url and url in self._seen_canonical_urls)
                        or (c_hash and c_hash in self._seen_content_hashes)
                    )

                # Check against intra-batch duplicates
                if not is_duplicate:
                    is_duplicate = (
                        comp_id in batch_comp_ids
                        or (url and url in batch_urls)
                        or (c_hash and c_hash in batch_hashes)
                    )

                if not is_duplicate:
                    new_listings.append(listing)
                    batch_comp_ids.add(comp_id)
                    if url:
                        batch_urls.add(url)
                    if c_hash:
                        batch_hashes.add(c_hash)

                    if auto_mark:
                        self.mark_seen(listing)

            return new_listings

    def save(self) -> None:
        """
        Persists seen listings state atomically to data/seen_listings.json.
        Uses a sibling temporary file, flushes/fsyncs, closes, then executes os.replace.
        """
        self._atomic_save()

    def _atomic_save(self) -> None:
        """
        Internal implementation of atomic file persistence.
        """
        with self._lock:
            target_path = Path(self.storage_path)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = target_path.parent / f"{target_path.stem}_{uuid.uuid4().hex[:8]}{target_path.suffix}.tmp"

            payload = {
                "version": "1.0",
                "last_updated": datetime.now(timezone.utc).isoformat(),
                "total_seen": len(self._records),
                "listings": self._records,
            }

            try:
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(payload, f, indent=2, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                # Atomic swap on Windows and POSIX with retry backoff for transient file locks
                max_retries = 3
                for attempt in range(max_retries):
                    try:
                        os.replace(tmp_path, target_path)
                        break
                    except OSError:
                        if attempt < max_retries - 1:
                            time.sleep(0.05 * (2 ** attempt))
                        else:
                            raise
                logger.info("Deduplication state saved: %d listings -> %s", len(self._records), self.storage_path)
            except Exception as e:
                logger.error("Failed to persist deduplication store to %s: %s", self.storage_path, e)
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                raise

    def _populate_from_list(self, items: List[Any]) -> None:
        """
        Helper to populate in-memory indexes and records from a list of records or IDs.
        Supports empty lists, list of string IDs, and list of dictionary records.
        """
        for item in items:
            if item is None:
                continue
            if isinstance(item, dict):
                comp_id = item.get("composite_id")
                if not comp_id:
                    source = item.get("source")
                    lid = item.get("id")
                    if source and lid:
                        comp_id = make_composite_id(str(source), str(lid))
                    elif lid:
                        comp_id = str(lid)
                if not comp_id:
                    continue
                comp_id_str = str(comp_id).strip()
                self._records[comp_id_str] = item
                self._seen_composite_ids.add(comp_id_str)
                c_url = item.get("canonical_url")
                if c_url:
                    self._seen_canonical_urls.add(str(c_url))
                c_hash = item.get("content_hash")
                if c_hash:
                    self._seen_content_hashes.add(str(c_hash))
            else:
                comp_id_str = str(item).strip()
                if comp_id_str:
                    self._seen_composite_ids.add(comp_id_str)
                    self._records[comp_id_str] = {"composite_id": comp_id_str}

    def load(self) -> None:
        """
        Loads seen listings from disk. Handles missing, corrupted, or legacy formats gracefully.
        Supports:
        - Version 1.0 JSON format ({"version": "1.0", "listings": {...}})
        - Legacy direct dictionary format ({comp_id: {...}})
        - Legacy nested list format ({"listings": [...]})
        - Root JSON arrays ([], ["id1", "id2"], [{...}])
        - Primitive/corrupted formats (null, int, str, bool) via automated quarantine backup
        """
        with self._lock:
            self._seen_composite_ids.clear()
            self._seen_canonical_urls.clear()
            self._seen_content_hashes.clear()
            self._records.clear()

            target_path = Path(self.storage_path)
            if not target_path.exists():
                logger.info("No existing deduplication store found at %s. Initializing empty.", self.storage_path)
                return

            try:
                with open(target_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except (json.JSONDecodeError, UnicodeDecodeError, OSError) as err:
                timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                backup_path = target_path.with_suffix(f".corrupt.{timestamp}")
                logger.warning("Corrupt deduplication store at %s: %s. Backing up to %s.", target_path, err, backup_path)
                try:
                    shutil.copy2(target_path, backup_path)
                except Exception as copy_err:
                    logger.error("Failed to backup corrupt store: %s", copy_err)
                return

            try:
                # Handle root structure types resiliently
                if isinstance(data, dict):
                    listings_map = data.get("listings")
                    if listings_map is None and "version" not in data:
                        # Direct mapping of {comp_id: record}
                        listings_map = data
                    elif listings_map is None:
                        listings_map = {}

                    if isinstance(listings_map, dict):
                        for comp_id, rec in listings_map.items():
                            comp_id_str = str(comp_id).strip()
                            if not comp_id_str:
                                continue
                            if isinstance(rec, dict):
                                self._records[comp_id_str] = rec
                                self._seen_composite_ids.add(comp_id_str)
                                c_url = rec.get("canonical_url")
                                if c_url:
                                    self._seen_canonical_urls.add(str(c_url))
                                c_hash = rec.get("content_hash")
                                if c_hash:
                                    self._seen_content_hashes.add(str(c_hash))
                            else:
                                self._seen_composite_ids.add(comp_id_str)
                                self._records[comp_id_str] = {"composite_id": comp_id_str}
                    elif isinstance(listings_map, list):
                        # Nested list under "listings" key
                        self._populate_from_list(listings_map)
                    else:
                        logger.warning(
                            "Unrecognized 'listings' type (%s) in %s. Initializing empty.",
                            type(listings_map).__name__,
                            target_path,
                        )

                elif isinstance(data, list):
                    # Root JSON array: e.g. [], ["otodom:1", "olx:2"], or [{...}]
                    self._populate_from_list(data)

                else:
                    # Primitive root types: None (null), int, float, str, bool -> corrupt
                    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                    backup_path = target_path.with_suffix(f".corrupt.{timestamp}")
                    logger.warning(
                        "Invalid JSON root type (%s) at %s. Backing up to %s and initializing empty.",
                        type(data).__name__,
                        target_path,
                        backup_path,
                    )
                    try:
                        shutil.copy2(target_path, backup_path)
                    except Exception as copy_err:
                        logger.error("Failed to backup corrupt store: %s", copy_err)
                    return

            except Exception as e:
                logger.error("Unexpected error populating deduplication store from %s: %s", target_path, e)
                return

    def clear(self) -> None:
        """Resets in-memory state (useful for hermetic test execution)."""
        with self._lock:
            self._seen_composite_ids.clear()
            self._seen_canonical_urls.clear()
            self._seen_content_hashes.clear()
            self._records.clear()

    def reset(self, save: bool = True) -> None:
        """
        Atomically clears in-memory sets (_seen_composite_ids, _seen_canonical_urls,
        _seen_content_hashes) and dict _records, resets total_seen=0, updates timestamp,
        and if save=True, calls _atomic_save().
        """
        with self._lock:
            self._seen_composite_ids.clear()
            self._seen_canonical_urls.clear()
            self._seen_content_hashes.clear()
            self._records.clear()
            if save:
                self._atomic_save()

    def __len__(self) -> int:
        with self._lock:
            return len(self._seen_composite_ids)

    def get_stats(self) -> Dict[str, Any]:
        """Returns diagnostic statistics about current deduplicator state."""
        with self._lock:
            return {
                "total_seen": len(self._seen_composite_ids),
                "canonical_urls_count": len(self._seen_canonical_urls),
                "content_hashes_count": len(self._seen_content_hashes),
                "storage_path": self.storage_path,
            }


# Alias for compatibility
Deduplicator = DeduplicationEngine
