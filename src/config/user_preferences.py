"""
User Preferences & Token Budget Pre-Filtering Engine for RentSearch.
Manages user-specific search filters, onboarding state, update schedules,
and strict pre-filtering to protect Gemini API Free Tier quotas.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union
from pydantic import BaseModel, Field, field_validator, model_validator

from src.models.listing import CITY_SYNONYMS, RentalListing

logger = logging.getLogger("rentsearch.config.preferences")


class UserPreferences(BaseModel):
    """User-specific rental filters and automation schedule."""

    chat_id: str
    username: Optional[str] = None
    city: str = "warsaw"
    country: str = "poland"
    min_price: Optional[float] = None
    max_price: Optional[float] = 5000.0
    currency: str = "PLN"
    deal_type: str = "rent"  # "rent", "buy", "all"
    property_type: str = "apartment"  # "apartment", "house", "all"
    boundary_polygon: Optional[List[List[float]]] = None
    max_commute_min: Optional[float] = 35.0
    max_supermarket_walk_min: Optional[float] = 10.0
    pets_required: bool = False
    min_renovation_grade: str = "Any"  # Any, Standard, Modern, Luxury
    tenant_name: str = "Kirill"
    people_count: int = 1
    has_pets: bool = False
    move_in_date: str = "w najbliższym czasie / il prima possibile"
    schedule_interval_hours: int = 2  # 0 = Manual only, 1, 2, 4, 24 = Daily
    is_onboarded: bool = True
    onboarding_step: Optional[str] = None
    commute_target_name: Optional[str] = None
    commute_target_lat: Optional[float] = Field(None, ge=-90.0, le=90.0)
    commute_target_lon: Optional[float] = Field(None, ge=-180.0, le=180.0)
    commute_target_address: Optional[str] = None
    custom_dest_name: Optional[str] = Field(None, description="Name or landmark of custom commute destination")
    custom_dest_lat: Optional[float] = Field(None, ge=-90.0, le=90.0, description="Latitude of custom commute destination")
    custom_dest_lon: Optional[float] = Field(None, ge=-180.0, le=180.0, description="Longitude of custom commute destination")
    last_scan_at: Optional[str] = None
    daily_ai_calls: int = 0
    daily_ai_reset_date: Optional[str] = None

    @field_validator("deal_type", "property_type")
    @classmethod
    def validate_filter_types(cls, v: str, info) -> str:
        s = v.strip().lower() if isinstance(v, str) else ""
        if info.field_name == "deal_type":
            if s in ("rent", "buy", "all"):
                return s
            return "rent"
        elif info.field_name == "property_type":
            if s in ("apartment", "house", "all"):
                return s
            return "apartment"
        return s

    @model_validator(mode="after")
    def sync_commute_target_and_custom_dest(self) -> UserPreferences:
        """Keep commute_target_* and custom_dest_* synchronized."""
        if self.commute_target_name and not self.custom_dest_name:
            self.custom_dest_name = self.commute_target_name
        elif self.custom_dest_name and not self.commute_target_name:
            self.commute_target_name = self.custom_dest_name

        if self.commute_target_lat is not None and self.custom_dest_lat is None:
            self.custom_dest_lat = self.commute_target_lat
        elif self.custom_dest_lat is not None and self.commute_target_lat is None:
            self.commute_target_lat = self.custom_dest_lat

        if self.commute_target_lon is not None and self.custom_dest_lon is None:
            self.custom_dest_lon = self.commute_target_lon
        elif self.custom_dest_lon is not None and self.commute_target_lon is None:
            self.commute_target_lon = self.custom_dest_lon

        return self

    def get_schedule_desc(self) -> str:
        """Human-readable schedule description."""
        if self.schedule_interval_hours == 0:
            return "Только по кнопке (Ручной поиск)"
        elif self.schedule_interval_hours == 1:
            return "Каждый 1 час"
        elif self.schedule_interval_hours == 2:
            return "Каждые 2 часа"
        elif self.schedule_interval_hours == 4:
            return "Каждые 4 часа"
        elif self.schedule_interval_hours == 24:
            return "Раз в сутки (Утром в 9:00)"
        return f"Каждые {self.schedule_interval_hours} ч."

    def matches_pre_filter(self, listing: Union[RentalListing, Dict[str, Any]]) -> bool:
        """
        Stage 1 Pre-Filter:
        Filters out listings BEFORE calling Gemini AI to preserve free tier tokens.
        Checks:
        1. Deal type ('rent', 'buy', 'all')
        2. Property type ('apartment', 'house', 'all')
        3. Boundary polygon containment (via is_point_in_polygon)
        4. Base price exceeding budget (with 15% negotiation margin) or below min_price
        5. City mismatch
        """
        if isinstance(listing, dict):
            price = (
                listing.get("price_pln")
                or listing.get("price_eur")
                or listing.get("effective_price")
            )
            city_val = listing.get("city")
            deal_val = listing.get("deal_type")
            prop_val = listing.get("property_type")
            lat_val = listing.get("latitude")
            lon_val = listing.get("longitude")
            # Fallback defaults for legacy dictionary test payloads
            if deal_val is None:
                deal_val = "rent"
            if prop_val is None:
                prop_val = "apartment"
        else:
            price = (
                getattr(listing, "effective_price", None)
                or getattr(listing, "price_pln", None)
                or getattr(listing, "price_eur", None)
            )
            city_val = getattr(listing, "city", None)
            deal_val = getattr(listing, "deal_type", None) or "rent"
            prop_val = getattr(listing, "property_type", None) or "apartment"
            lat_val = getattr(listing, "latitude", None)
            lon_val = getattr(listing, "longitude", None)

        # 1. Deal type check
        if self.deal_type and self.deal_type.lower() != "all":
            if not deal_val or str(deal_val).lower() != self.deal_type.lower():
                return False

        # 2. Property type check
        if self.property_type and self.property_type.lower() != "all":
            if not prop_val or str(prop_val).lower() != self.property_type.lower():
                return False

        # 3. Boundary polygon check
        if self.boundary_polygon is not None:
            if lat_val is None or lon_val is None:
                return False
            try:
                from src.enrichment.geo_utils import is_point_in_polygon
                if not is_point_in_polygon(float(lat_val), float(lon_val), self.boundary_polygon):
                    return False
            except Exception:
                return False

        # 4. Price check
        if price is not None:
            if self.max_price is not None and price > self.max_price * 1.15:
                # Give a 15% margin for negotiation, but reject anything significantly above budget
                return False
            if self.min_price is not None and price < self.min_price:
                return False

        # 5. City check (if specified)
        if self.city and self.city.lower() != "all":
            user_city_norm = CITY_SYNONYMS.get(self.city.lower().strip(), self.city.lower().strip())
            listing_city_raw = str(city_val or "").lower().strip()
            listing_city_norm = CITY_SYNONYMS.get(listing_city_raw, listing_city_raw)
            if user_city_norm != listing_city_norm and user_city_norm not in listing_city_norm and listing_city_norm not in user_city_norm:
                return False

        return True


class PreferencesManager:
    """Manages reading and writing user preferences to data/user_preferences.json."""

    _lock = threading.RLock()

    def __init__(self, storage_path: Optional[Path] = None) -> None:
        if storage_path is None:
            from src.config.settings import get_settings

            settings = get_settings()
            self.storage_path = settings.general.storage_dir / "user_preferences.json"
        else:
            self.storage_path = Path(storage_path)

        self.storage_path.parent.mkdir(parents=True, exist_ok=True)

    def load_all(self) -> Dict[str, UserPreferences]:
        """Load all user preferences keyed by chat_id."""
        with self._lock:
            if not self.storage_path.exists():
                return {}
            try:
                with open(self.storage_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return {k: UserPreferences(**v) for k, v in data.items() if isinstance(v, dict)}
            except Exception as e:
                logger.warning("Failed to load user preferences from %s: %s", self.storage_path, e)
                return {}

    def get_user_preferences(
        self, chat_id: str, default_username: Optional[str] = None
    ) -> UserPreferences:
        """Get or initialize preferences for a specific user."""
        with self._lock:
            all_prefs = self.load_all()
            cid = str(chat_id)
            if cid in all_prefs:
                return all_prefs[cid]

            # Initialize defaults
            new_prefs = UserPreferences(
                chat_id=cid,
                username=default_username,
                city="warsaw",
                country="poland",
                max_price=5000.0,
                currency="PLN",
                deal_type="rent",
                property_type="apartment",
                is_onboarded=False,  # Needs onboarding setup
            )
            self.save_user_preferences(new_prefs)
            return new_prefs

    def save_user_preferences(self, prefs: UserPreferences) -> None:
        """Persist user preferences atomically."""
        with self._lock:
            all_prefs = self.load_all()
            all_prefs[str(prefs.chat_id)] = prefs

            temp_path = self.storage_path.with_name(f"{self.storage_path.stem}_{uuid.uuid4().hex}.tmp")
            try:
                serialized = {k: v.model_dump() for k, v in all_prefs.items()}
                with open(temp_path, "w", encoding="utf-8") as f:
                    json.dump(serialized, f, ensure_ascii=False, indent=2)

                # Retry replacement on Windows to mitigate transient file system lock contention
                for attempt in range(5):
                    try:
                        temp_path.replace(self.storage_path)
                        break
                    except OSError:
                        if attempt == 4:
                            raise
                        time.sleep(0.02 * (attempt + 1))

                logger.info("Saved preferences for user %s to %s", prefs.chat_id, self.storage_path)
            except Exception as e:
                logger.error("Failed saving preferences to %s: %s", self.storage_path, e)
                if temp_path.exists():
                    try:
                        temp_path.unlink()
                    except OSError:
                        pass
                raise
