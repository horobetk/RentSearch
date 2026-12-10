"""
Google Sheets Webhook Synchronization Client for RentSearch.
Provides country/tab partitioning, HTTP 302 redirect following for Google Apps Script,
resilient retry policies with exponential backoff, and offline degradation.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import requests

from src.models.listing import (
    COUNTRY_SYNONYMS,
    CostBreakdown,
    EnrichedListing,
    GeoEnrichment,
    MultimodalAnalysis,
    PetPolicy,
    RentalListing,
    RenovationGrade,
)

logger = logging.getLogger("rentsearch.export.sheets_client")

# Tab and Currency Constants
TAB_POLAND = "Poland (Warszawa)"
CURRENCY_POLAND = "PLN"
TAB_ITALY = "Italy (Venezia)"
CURRENCY_ITALY = "EUR"
TAB_OTHER = "Other Listings"

# Default Network Configuration
DEFAULT_TIMEOUT_SEC = 45.0
DEFAULT_BATCH_SIZE = 15
DEFAULT_MAX_RETRIES = 3
DEFAULT_BACKOFF_FACTOR = 1.0
RETRIABLE_STATUS_CODES = {429, 500, 502, 503, 504}


def _reconstruct_enriched_listing(item: Dict[str, Any]) -> EnrichedListing:
    """Reconstruct EnrichedListing from flat DB/export dicts without dropping Geo/AI metrics."""
    data = dict(item)
    if (not data.get("photos")) and data.get("photos_json"):
        try:
            parsed_photos = json.loads(str(data["photos_json"]))
            if isinstance(parsed_photos, list):
                data["photos"] = [str(p) for p in parsed_photos if p]
        except Exception:
            pass

    if data.get("geo") is None:
        c_dur = float(data.get("center_duration_min") or 0.0)
        c_dist = float(data.get("center_dist_km") or 0.0)
        sm_name = str(data.get("supermarket_name") or "").strip()
        sm_walk = float(data.get("supermarket_walk_min") or 0.0)
        parks_c = int(data.get("parks_count") or 0)
        schools_c = int(data.get("schools_count") or 0)
        transit_m = float(data.get("transit_dist_m") or 0.0)
        transit_dur_raw = data.get("transit_duration_min") or data.get("commute_transit_minutes")
        transit_dur = float(transit_dur_raw) if transit_dur_raw is not None and float(transit_dur_raw) > 0 else (
            round(c_dur * 1.35 + 3.0, 1) if c_dur > 0 else None
        )
        raw_hazards = str(data.get("hazard_flags") or "").strip()
        has_geo_data = (
            c_dur > 0
            or c_dist > 0
            or (sm_name and sm_name.upper() != "N/A")
            or sm_walk > 0
            or parks_c > 0
            or transit_m > 0
        )
        if has_geo_data:
            hazards_list = (
                [h.strip() for h in raw_hazards.split(";") if h.strip()]
                if raw_hazards and raw_hazards not in ("None", "Clean Area", "Not Evaluated")
                else []
            )
            data["geo"] = GeoEnrichment(
                city_center_distance_km=max(0.0, c_dist),
                city_center_duration_min=max(0.0, c_dur),
                secondary_center_distance_km=float(data["sec_center_dist_km"]) if data.get("sec_center_dist_km") is not None else None,
                secondary_center_duration_min=float(data["sec_center_duration_min"]) if data.get("sec_center_duration_min") is not None else None,
                nearest_supermarket_name=sm_name or "Supermarket",
                nearest_supermarket_distance_m=round(max(0.0, sm_walk) * 75.0, 1),
                nearest_supermarket_walk_min=max(0.0, sm_walk),
                parks_count_within_1km=max(0, parks_c),
                schools_count_within_1km=max(0, schools_c),
                transit_distance_m=max(0.0, transit_m),
                transit_duration_min=transit_dur,
                hazard_flags=hazards_list,
                hazard_count=len(hazards_list),
            )

    if data.get("ai") is None:
        raw_score = data.get("suitability_score") or data.get("ai_fit_score")
        raw_rg = str(data.get("renovation_grade") or data.get("renovation_quality") or "").strip()
        raw_summary = str(data.get("ai_summary") or "").strip()
        raw_true_cost = data.get("true_monthly_cost") or data.get("total_real_price")
        has_ai_data = (
            (raw_score is not None and int(round(float(raw_score))) > 0)
            or (raw_rg and raw_rg.lower() != "unknown")
            or bool(raw_summary)
            or (raw_true_cost is not None and float(raw_true_cost) > 0)
        )
        if has_ai_data:
            rg_lookup = {g.value.lower(): g.value for g in RenovationGrade}
            pp_lookup = {p.value.lower(): p.value for p in PetPolicy}
            norm_rg = rg_lookup.get(raw_rg.lower(), RenovationGrade.GOOD.value)
            norm_pp = pp_lookup.get(str(data.get("pet_policy") or "Unknown").strip().lower(), PetPolicy.UNKNOWN.value)
            base_val = max(
                0.0,
                float(
                    data.get("effective_price")
                    or data.get("price_pln")
                    or data.get("price_eur")
                    or data.get("base_rent")
                    or 0.0
                ),
            )
            admin_val = max(0.0, float(data.get("admin_fee") or 0.0))
            util_val = max(0.0, float(data.get("estimated_utilities") or 0.0))
            true_val = max(0.0, float(raw_true_cost if raw_true_cost is not None else (base_val + admin_val + util_val)))
            curr_val = str(
                data.get("currency")
                or ("EUR" if str(data.get("country") or "").strip().lower() in ("italy", "italia", "it") else "PLN")
            )
            rf_raw = data.get("red_flags")
            if isinstance(rf_raw, list):
                rf_list = [str(x).strip() for x in rf_raw if str(x).strip()]
            elif isinstance(rf_raw, str) and rf_raw.strip() and rf_raw.strip().lower() != "none":
                rf_list = [x.strip() for x in rf_raw.split(";") if x.strip()]
            else:
                rf_list = []
            score_int = max(0, min(100, int(round(float(raw_score or 0)))))
            data["ai"] = MultimodalAnalysis(
                base_rent=base_val,
                admin_fee=admin_val,
                estimated_utilities=util_val,
                true_total_monthly_cost=true_val,
                renovation_grade=norm_rg,
                pet_policy=norm_pp,
                lease_terms=str(data.get("lease_terms") or "Standard terms"),
                red_flags=rf_list,
                suitability_score=score_int,
                summary=raw_summary or f"{data.get('city', '')}: {norm_rg}, {true_val:.0f} {curr_val}.",
                cost_breakdown=CostBreakdown(
                    base_rent=base_val,
                    admin_fee=admin_val,
                    estimated_utilities=util_val,
                    true_total_monthly_cost=true_val,
                    currency=curr_val,
                ),
            )

    return EnrichedListing(**data)


class SheetsClient:
    """Client for synchronizing rental listings to Google Sheets via Apps Script Webhook."""

    def __init__(
        self,
        webhook_url: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT_SEC,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_factor: float = DEFAULT_BACKOFF_FACTOR,
        session: Optional[requests.Session] = None,
    ):
        if webhook_url is not None:
            raw_url = webhook_url
        else:
            raw_url = os.environ.get("GOOGLE_SHEETS_WEBHOOK_URL", "")
        self.webhook_url = raw_url.strip() if raw_url else ""
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_factor = backoff_factor
        self._session = session or requests.Session()

    def is_configured(self) -> bool:
        """Checks whether a non-empty, non-placeholder webhook URL is configured."""
        if not self.webhook_url:
            return False
        placeholders = [
            "YOUR_DEPLOYMENT_ID",
            "your_gemini_api_key",
            "YOUR_KEY",
            "example.com",
            "your_sheets_webhook_here",
        ]
        return not any(ph in self.webhook_url for ph in placeholders)

    def is_valid_url(self) -> bool:
        """Validates that the configured URL has http/https scheme and netloc."""
        if not self.webhook_url:
            return False
        try:
            parsed = urlparse(self.webhook_url)
            return bool(parsed.scheme in ("http", "https") and parsed.netloc)
        except Exception:
            return False

    def partition_listings(
        self, listings: Sequence[Any]
    ) -> Dict[str, Tuple[str, List[EnrichedListing]]]:
        """
        Partitions listings into target sheets:
        - Poland (Warszawa) -> currency PLN
        - Italy (Venezia) -> currency EUR
        - Other -> fallback currency
        """
        partitions: Dict[str, Tuple[str, List[EnrichedListing]]] = {}

        for item in listings:
            if isinstance(item, EnrichedListing):
                listing = item
            elif isinstance(item, RentalListing):
                listing = EnrichedListing(**item.model_dump())
            elif isinstance(item, dict):
                try:
                    listing = _reconstruct_enriched_listing(item)
                except Exception:
                    continue
            else:
                continue

            raw_country = (listing.country or "").strip().lower()
            norm_country = COUNTRY_SYNONYMS.get(raw_country, raw_country)

            if norm_country in ("poland", "pl"):
                tab_name = TAB_POLAND
                currency = CURRENCY_POLAND
            elif norm_country in ("italy", "it"):
                tab_name = TAB_ITALY
                currency = CURRENCY_ITALY
            else:
                city_name = (listing.city or "General").capitalize()
                tab_name = f"{listing.country.capitalize() if listing.country else 'Other'} ({city_name})"
                currency = listing.currency or "EUR"

            if tab_name not in partitions:
                partitions[tab_name] = (currency, [])
            partitions[tab_name][1].append(listing)

        return partitions

    def serialize_listing(self, listing: EnrichedListing) -> Dict[str, Any]:
        """
        Serialize EnrichedListing into a sanitized dictionary compatible with
        both canonical 35-field export schema and legacy code.gs handlers.
        """
        row = dict(listing.to_export_row())
        exported = listing.to_export_row()
        for extra_key in ("transit_duration_min", "deal_type", "property_type", "price_per_sqm"):
            if extra_key in exported and extra_key not in row:
                row[extra_key] = exported[extra_key]

        # Sanitize text fields to mitigate formula injection and quoting bugs in =HYPERLINK()
        raw_title = str(row.get("title", "") or "")
        title_clean = raw_title.replace('"', '""')
        if title_clean.lstrip().startswith(("=", "+", "-", "@")):
            title_clean = "'" + title_clean
        row["title"] = title_clean

        for key in ("ai_summary", "lease_terms", "red_flags", "hazard_flags", "supermarket_name", "city"):
            val = row.get(key)
            if isinstance(val, str) and val.lstrip().startswith(("=", "+", "-", "@")):
                row[key] = "'" + val

        # Add backward-compatible aliases for legacy code.gs handlers & Cloud Mini App metadata
        row["district"] = row.get("city", "")
        row["total_real_price"] = row.get("true_monthly_cost") or row.get("effective_price", 0.0)
        row["base_rent"] = row.get("effective_price", 0.0)
        row["estimated_utilities"] = (
            listing.ai.estimated_utilities if getattr(listing, "ai", None) else 0.0
        )
        row["utilities_estimate"] = row["estimated_utilities"]
        car_min = float(row.get("center_duration_min") or 0.0)
        est_transit = round(car_min * 1.35 + 3.0, 1) if car_min > 0 else 0.0
        row["commute_car_minutes"] = car_min
        row["commute_transit_minutes"] = (
            row.get("transit_duration_min") or row.get("sec_center_duration_min") or est_transit
        )
        row["transit_duration_min"] = row.get("transit_duration_min") or row["commute_transit_minutes"]
        row["nearest_supermarket"] = row.get("supermarket_name") or "N/A"
        row["supermarket_distance_meters"] = (
            listing.geo.nearest_supermarket_distance_m if getattr(listing, "geo", None) else 0.0
        )
        row["environmental_hazards"] = row.get("hazard_flags") or "None"
        row["renovation_quality"] = row.get("renovation_grade") or "Unknown"
        row["pets_allowed"] = row.get("pet_policy") or "Unknown"
        row["year_built"] = "N/A"
        row["ai_fit_score"] = row.get("suitability_score") or 0
        row["photos"] = list(getattr(listing, "photos", []) or [])[:8]
        row["scam_warnings"] = list(getattr(listing, "scam_warnings", []) or [])

        return row

    def format_payload(
        self, tab_name: str, currency: str, listings: List[EnrichedListing]
    ) -> Dict[str, Any]:
        """Format partition into JSON payload expected by Google Apps Script doPost()."""
        return {
            "sheet_tab": tab_name,
            "currency": currency,
            "items": [self.serialize_listing(l) for l in listings],
        }

    def _post_with_retries(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Send POST request to Apps Script webhook with 302 following and exponential backoff."""
        last_exc: Optional[Exception] = None

        for attempt in range(1, self.max_retries + 1):
            try:
                # Crucial: allow_redirects=True automatically follows HTTP 302 to echo endpoint
                resp = self._session.post(
                    self.webhook_url,
                    json=payload,
                    allow_redirects=True,
                    timeout=self.timeout,
                    headers={"Content-Type": "application/json"},
                )

                if resp.status_code in RETRIABLE_STATUS_CODES:
                    raise requests.exceptions.HTTPError(
                        f"Server error HTTP {resp.status_code}", response=resp
                    )

                resp.raise_for_status()

                # Parse JSON response from Apps Script ContentService
                data = resp.json()
                if data.get("status") == "error":
                    raise RuntimeError(f"Apps Script error: {data.get('message', 'Unknown error')}")

                return data

            except requests.exceptions.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else None
                if status not in RETRIABLE_STATUS_CODES:
                    logger.error(
                        "Non-retriable HTTP %s error during Google Sheets webhook post: %s",
                        status,
                        exc,
                    )
                    raise
                last_exc = exc
                if attempt == self.max_retries:
                    logger.error(
                        "Google Sheets webhook failed after %d attempts: %s",
                        self.max_retries,
                        exc,
                    )
                    raise
                delay = self.backoff_factor * (2 ** (attempt - 1))
                logger.warning(
                    "Google Sheets webhook attempt %d failed (%s). Retrying in %.1fs...",
                    attempt,
                    exc,
                    delay,
                )
                time.sleep(delay)

            except (
                requests.exceptions.Timeout,
                requests.exceptions.ConnectionError,
            ) as exc:
                last_exc = exc
                if attempt == self.max_retries:
                    logger.error(
                        "Google Sheets webhook failed after %d attempts: %s",
                        self.max_retries,
                        exc,
                    )
                    raise
                delay = self.backoff_factor * (2 ** (attempt - 1))
                logger.warning(
                    "Google Sheets webhook attempt %d failed (%s). Retrying in %.1fs...",
                    attempt,
                    exc,
                    delay,
                )
                time.sleep(delay)

            except Exception as exc:
                # Non-retriable error
                logger.error("Non-retriable error during Google Sheets webhook post: %s", exc)
                raise

        raise RuntimeError(f"Unexpected retry termination: {last_exc}")

    def _get_with_retries(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Send GET request to Apps Script webhook with 302 redirect following and exponential backoff."""
        last_exc: Optional[Exception] = None

        for attempt in range(1, self.max_retries + 1):
            try:
                resp = self._session.get(
                    self.webhook_url,
                    params=params,
                    allow_redirects=True,
                    timeout=self.timeout,
                    headers={"Accept": "application/json"},
                )

                if resp.status_code in RETRIABLE_STATUS_CODES:
                    raise requests.exceptions.HTTPError(
                        f"Server error HTTP {resp.status_code}", response=resp
                    )

                resp.raise_for_status()
                data = resp.json()
                if data.get("status") == "error":
                    raise RuntimeError(f"Apps Script error: {data.get('message', 'Unknown error')}")

                return data

            except requests.exceptions.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else None
                if status not in RETRIABLE_STATUS_CODES:
                    logger.error("Non-retriable HTTP %s error during Google Sheets GET: %s", status, exc)
                    raise
                last_exc = exc
                if attempt == self.max_retries:
                    logger.error("Google Sheets GET failed after %d attempts: %s", self.max_retries, exc)
                    raise
                delay = self.backoff_factor * (2 ** (attempt - 1))
                time.sleep(delay)

            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
                last_exc = exc
                if attempt == self.max_retries:
                    logger.error("Google Sheets GET failed after %d attempts: %s", self.max_retries, exc)
                    raise
                delay = self.backoff_factor * (2 ** (attempt - 1))
                time.sleep(delay)

            except Exception as exc:
                logger.error("Non-retriable error during Google Sheets GET: %s", exc)
                raise

        raise RuntimeError(f"Unexpected retry termination: {last_exc}")

    def register_user(
        self,
        chat_id: str,
        username: Optional[str] = None,
        status: str = "pending",
        request_count: int = 0,
    ) -> bool:
        """Pushes new user registration to Google Sheets 'Users & Access' tab."""
        if not self.is_configured() or not self.is_valid_url():
            logger.info("Google Sheets webhook not configured; skipping user registration push.")
            return False

        payload = {
            "action": "register_user",
            "sheet_tab": "Users & Access",
            "items": [
                {
                    "chat_id": str(chat_id),
                    "user_id": str(chat_id),
                    "username": username or "",
                    "status": status,
                    "registration_timestamp": datetime.now(timezone.utc).isoformat(),
                    "request_count": int(request_count),
                }
            ],
        }
        try:
            res = self._post_with_retries(payload)
            return res.get("status") == "success"
        except Exception as exc:
            logger.warning("Failed pushing user registration to Google Sheets: %s", exc)
            return False

    def update_user_request_count(self, chat_id: str, request_count: int) -> bool:
        """Updates user's request count in Google Sheets 'Users & Access' tab."""
        if not self.is_configured() or not self.is_valid_url():
            return False

        payload = {
            "action": "update_request_count",
            "sheet_tab": "Users & Access",
            "items": [
                {
                    "chat_id": str(chat_id),
                    "user_id": str(chat_id),
                    "request_count": int(request_count),
                }
            ],
        }
        try:
            res = self._post_with_retries(payload)
            return res.get("status") == "success"
        except Exception as exc:
            logger.warning("Failed updating user request count in Google Sheets: %s", exc)
            return False

    update_request_count = update_user_request_count

    def sync_users(self, users: Sequence[Dict[str, Any]]) -> bool:
        """Batch synchronizes a collection of users to 'Users & Access' tab."""
        if not self.is_configured() or not self.is_valid_url():
            logger.info("Google Sheets webhook not configured; skipping user sync.")
            return False
        if not users:
            return True

        items = [
            {
                "chat_id": str(u.get("chat_id") or u.get("user_id")),
                "user_id": str(u.get("chat_id") or u.get("user_id")),
                "username": u.get("username") or "",
                "status": u.get("status", "pending"),
                "registration_timestamp": u.get("registered_at") or datetime.now(timezone.utc).isoformat(),
                "request_count": int(u.get("request_count", 0)),
            }
            for u in users
        ]
        payload = {
            "action": "sync_users",
            "sheet_tab": "Users & Access",
            "items": items,
        }
        try:
            res = self._post_with_retries(payload)
            return res.get("status") == "success"
        except Exception as exc:
            logger.warning("Failed syncing users batch to Google Sheets: %s", exc)
            return False

    def fetch_user_statuses(self) -> Optional[Dict[str, str]]:
        """
        Pulls latest user status dictionary {chat_id: status} from 'Users & Access' tab.
        Returns None on offline/unconfigured state or network error (graceful fallback).
        """
        if not self.is_configured() or not self.is_valid_url():
            return None

        try:
            # Attempt GET ?action=get_users first
            res = self._get_with_retries(params={"action": "get_users"})
            users = res.get("users")
            if isinstance(users, dict):
                return users
            return None
        except Exception as exc:
            # Fallback to POST action: "get_users"
            try:
                res = self._post_with_retries({"action": "get_users", "sheet_tab": "Users & Access"})
                users = res.get("users")
                if isinstance(users, dict):
                    return users
            except Exception:
                pass
            logger.warning("Failed pulling user statuses from Google Sheets: %s", exc)
            return None

    def pull_preferences(self, chat_id: str) -> Optional[Dict[str, Any]]:
        """
        Pulls latest user preferences (budget, deal_type, property_type, boundary_polygon, etc.)
        from Google Apps Script (?action=get_preferences).
        Returns None if unconfigured, offline, or only server defaults exist.
        """
        if not self.is_configured() or not self.is_valid_url():
            return None
        cid = str(chat_id or "").strip()
        if not cid:
            return None
        try:
            res = self._get_with_retries(params={"action": "get_preferences", "chat_id": cid})
            prefs = res.get("preferences") if isinstance(res, dict) else None
            if (
                isinstance(res, dict)
                and res.get("status") == "ok"
                and isinstance(prefs, dict)
                and not prefs.get("is_default")
            ):
                return prefs
            return None
        except Exception as exc:
            logger.warning("Failed pulling preferences from Google Sheets for chat %s: %s", cid, exc)
            return None

    def pull_all_preferences(self) -> List[Dict[str, Any]]:
        """
        Pulls all active users' saved preferences from Google Apps Script (?action=get_all_preferences)
        so the scheduled cloud pipeline scrapes & filters for every authorized user.
        """
        if not self.is_configured() or not self.is_valid_url():
            return []
        try:
            res = self._get_with_retries(params={"action": "get_all_preferences"})
            if (
                isinstance(res, dict)
                and res.get("status") == "ok"
                and isinstance(res.get("preferences_list"), list)
            ):
                return [
                    dict(item)
                    for item in res["preferences_list"]
                    if isinstance(item, dict) and not item.get("is_default") and item.get("chat_id")
                ]
            return []
        except Exception as exc:
            logger.warning("Failed pulling all user preferences from Google Sheets: %s", exc)
            return []

    def sync_from_db(self, db: Any) -> int:
        """Syncs all users from local DB to Google Sheets 'Users & Access' tab."""
        if db is None:
            return 0
        all_users = db.get_all_users()
        if not all_users:
            return 0
        ok = self.sync_users(all_users)
        return len(all_users) if ok else 0

    def sync_to_db(self, db: Any) -> int:
        """Pulls user statuses from Google Sheets and updates local SQLite database."""
        if db is None:
            return 0
        statuses = self.fetch_user_statuses()
        if not statuses:
            return 0
        count = 0
        for cid, status in statuses.items():
            db.set_user_status(cid, status)
            count += 1
        return count

    def sync(
        self,
        listings: Sequence[Any],
        webhook_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Synchronize enriched listings to Google Sheets.
        Handles offline degradation, tab partitioning, and retry logic.
        """
        if webhook_url is not None:
            raw_url = webhook_url.strip() if webhook_url else ""
            self.webhook_url = raw_url

        # Check offline / unconfigured state
        if not self.is_configured():
            logger.info("Google Sheets webhook URL not configured. Skipping sync.")
            return {
                "status": "skipped",
                "total_synced": 0,
                "reason": "Google Sheets webhook URL not configured",
                "partitions": {},
            }

        # Check URL validity
        if not self.is_valid_url():
            logger.warning("Invalid Google Sheets webhook URL: '%s'. Skipping sync.", self.webhook_url)
            return {
                "status": "skipped",
                "total_synced": 0,
                "reason": f"Invalid webhook URL: {self.webhook_url}",
                "partitions": {},
            }

        # Check empty listing set
        if not listings:
            logger.info("No listings provided for Google Sheets synchronization.")
            return {
                "status": "success",
                "total_synced": 0,
                "reason": "No listings provided",
                "partitions": {},
            }

        partitions = self.partition_listings(listings)
        partition_results: Dict[str, Dict[str, Any]] = {}
        total_synced = 0
        has_failure = False

        for tab_name, (currency, tab_listings) in partitions.items():
            tab_rows_added = 0
            try:
                for start in range(0, len(tab_listings), DEFAULT_BATCH_SIZE):
                    chunk = tab_listings[start : start + DEFAULT_BATCH_SIZE]
                    payload = self.format_payload(tab_name, currency, chunk)
                    res = self._post_with_retries(payload)
                    tab_rows_added += int(res.get("rows_added", len(chunk)))
                total_synced += tab_rows_added
                partition_results[tab_name] = {
                    "status": "success",
                    "rows_added": tab_rows_added,
                    "currency": currency,
                }
                logger.info(
                    "Successfully synced %d listings to Google Sheets tab '%s'.",
                    tab_rows_added,
                    tab_name,
                )
            except Exception as exc:
                has_failure = True
                total_synced += tab_rows_added
                partition_results[tab_name] = {
                    "status": "error",
                    "error": str(exc),
                    "rows_added": tab_rows_added,
                    "attempted_rows": len(tab_listings),
                }
                logger.error("Failed to sync tab '%s': %s", tab_name, exc)

        overall_status = (
            "success" if not has_failure else ("partial_failure" if total_synced > 0 else "error")
        )

        return {
            "status": overall_status,
            "total_synced": total_synced,
            "partitions": partition_results,
        }

    def test_webhook_connection(self) -> Dict[str, Any]:
        """Sends a synthetic ping row to verify Google Sheets Webhook accessibility and tab creation."""
        if not self.is_configured():
            return {
                "ok": False,
                "error": "Webhook URL is not configured. Please set GOOGLE_SHEETS_WEBHOOK_URL in .env.",
            }
        if not self.is_valid_url():
            return {
                "ok": False,
                "error": f"Invalid Webhook URL: '{self.webhook_url}'. Must start with https://script.google.com/...",
            }

        test_payload = {
            "sheet_tab": "Test Connection",
            "currency": "PLN",
            "items": [
                {
                    "id": "test_ping_01",
                    "title": "✅ RentSearch Webhook Connection Test",
                    "url": "https://github.com/rentsearch",
                    "city": "Warszawa",
                    "district": "Test District",
                    "total_real_price": 4500,
                    "base_rent": 3800,
                    "admin_fee": 700,
                    "estimated_utilities": 150,
                    "currency": "PLN",
                    "commute_car_minutes": 5,
                    "commute_transit_minutes": 10,
                    "nearest_supermarket": "Biedronka (Test)",
                    "supermarket_distance_meters": 250,
                    "environmental_hazards": "None (Clean Area)",
                    "renovation_quality": "Modern",
                    "pets_allowed": "Allowed",
                    "year_built": 2022,
                    "ai_fit_score": 95,
                    "ai_summary": "Test connection successful! RentSearch pipeline is connected to Google Sheets.",
                }
            ],
        }

        try:
            res = self._post_with_retries(test_payload)
            return {"ok": True, "result": res}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


def sync_listings(
    listings: Sequence[Any],
    webhook_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Module-level facade adhering to PROJECT.md M4 contract."""
    client = SheetsClient(webhook_url=webhook_url)
    return client.sync(listings)
