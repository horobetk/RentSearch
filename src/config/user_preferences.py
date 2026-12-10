"""
User Preferences & Token Budget Pre-Filtering Engine for RentSearch.
Manages user-specific search filters, onboarding state, update schedules,
and strict pre-filtering to protect Gemini API Free Tier quotas.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Union
from pydantic import BaseModel, Field, field_validator, model_validator

from src.models.listing import CITY_SYNONYMS, RentalListing

logger = logging.getLogger("rentsearch.config.preferences")

VENETO_CORRIDOR_TOKENS = (
    "venezia",
    "venice",
    "mestre",
    "treviso",
    "tessera",
    "favaro",
    "quinto",
    "mogliano",
    "preganziol",
    "marcon",
    "spinea",
    "casier",
    "paese",
    "campalto",
    "zelarino",
    "carpenedo",
    "chirignago",
    "quarto d'altino",
    "martellago",
    "marghera",
    "zero branco",
    "casale sul sile",
    "silea",
)

HOUSE_SUBTYPE_PATTERNS: Dict[str, tuple[str, ...]] = {
    "casa_indipendente": (
        "casa indipendente",
        "villa singola",
        "casa singola",
        "villetta indipendente",
    ),
    "rustico": ("rustico", "casale", "colonica", "cascina"),
    "porzione": (
        "porzione di casa",
        "porzione indipendente",
        "porzione",
        "bifamiliare",
        "trifamiliare",
    ),
    "terratetto": (
        "terratetto",
        "terra-tetto",
        "terra tetto",
        "villetta a schiera",
        "a schiera",
        "cielo-terra",
        "cielo terra",
    ),
}


def classify_listing_flags(title: str = "", description: str = "", url: str = "") -> Dict[str, Any]:
    """
    Classifies Italian/Polish property listing text into investment, occupancy,
    renovation, auction, bare-land, and foreign-mismatch flags for zero-token pre-filtering.
    """
    title_low = re.sub(r"\s+", " ", (title or "").lower()).strip()
    desc_low = re.sub(r"\s+", " ", (description or "").lower()).strip()
    url_low = (url or "").lower()
    text = f"{title_low} {desc_low}".strip()

    negated_occupied = bool(re.search(r"\b(?:non\s+locat|libero\s+da\s+inquilin)", text))
    is_occupied = (
        not negated_occupied
        and bool(
            re.search(
                r"\b(?:locat[oia]|a\s+reddito|con\s+inquilin[oi]|affittat[oia]|occupat[oia]|messo\s+a\s+reddito|wynajmowane\s+z\s+najemc)\b",
                text,
            )
        )
    )
    is_nuda_proprieta = bool(re.search(r"\b(?:nuda\s+propriet[aà]|usufrutt[oi]|usufruttuari[oa])\b", text))
    is_auction = bool(
        re.search(
            r"\b(?:ast[ae]|asta\s+giudiziaria|in\s+asta|tribunale|lotto\s+unico|offerta\s+minima|esecuzione\s+immobiliare|licytacja\s+komornicza)\b",
            text,
        )
    )
    is_needs_renovation = bool(
        re.search(
            r"\b(?:da\s+ristrutturare|ristrutturare|da\s+riammodernare|da\s+sistemare|da\s+riattare|grezzo|do\s+remontu|stan\s+surowy)\b",
            text,
        )
    )
    is_turnkey_new = (
        not is_needs_renovation
        and bool(
            re.search(
                r"\b(?:nuova\s+costruzione|appena\s+ristrutturat[oa]|completamente\s+ristrutturat[oa]|chiavi\s+in\s+mano|pari\s+al\s+nuovo|deweloperski)\b",
                text,
            )
        )
    )
    is_explicitly_free = bool(
        re.search(
            r"\b(?:libero\s+subito|libero\s+al\s+rogito|libero\s+da\s+subito|disponibile\s+subito)\b",
            text,
        )
    )

    matched_subtypes: Set[str] = set()
    for subtype_key, keywords in HOUSE_SUBTYPE_PATTERNS.items():
        if any(kw in text for kw in keywords):
            matched_subtypes.add(subtype_key)

    has_general_house_kw = bool(matched_subtypes) or bool(
        re.search(r"\b(?:villa|villetta|casa\s+singola|dom|segment|bliźniak)\b", text)
    )
    has_existing_house_in_title = bool(
        re.search(
            r"\b(?:con\s+(?:rustic[oi]|cas[ae]|casal[ei]|abitazione|vill[ae]|villett[ae]|fabbricat[oi])|"
            r"porzione\s+di\s+(?:casa|rustico|bifamiliare)|casa\s+(?:indipendente|singola|di\s+testa|a\s+schiera)|"
            r"vill[ae]\s+(?:singol|a\s+schiera|bifamiliare)|rustic[oi]\s+[aà]|lotto\s+con\s+rustico)\b",
            title_low,
        )
    )
    is_build_plot_slogan = bool(re.search(r"\bcostruisci\s+la\s+tua\b", title_low))
    has_plot_title = bool(
        re.search(
            r"(?:\bterreno\b|\bter\.?\s*(?:residenziale|edificabile|agricol[oa])|"
            r"\blotto\s+(?:edificabile|residenziale|agricolo)\b|\barea\s+(?:edificabile|residenziale|agricola)\b|"
            r"\bterra\s+agricola\b|\bappezzamento\b|\btettoi[ae]\b|\bcapannone\b|\bmagazzino\b|\bgarage\b|"
            r"\bdziałka\b|\bgrunt\b)",
            title_low,
        )
    )
    has_rustici_url_without_house = (
        "/terreni-e-rustici/" in url_low
        and not re.search(
            r"\b(?:rustic[oi]|casal[ei]|casa|villett[ae]|villa|porzione|colonica|cascina|terratetto|bifamiliare|abitazione|rudere)\b",
            title_low,
        )
    )
    is_bare_land = (
        is_build_plot_slogan
        or (has_plot_title and not has_existing_house_in_title)
        or has_rustici_url_without_house
        or (
            bool(
                re.search(
                    r"\b(?:terreno\s+(?:agricolo|edificabile|residenziale)|lotto\s+edificabile|area\s+edificabile|terra\s+agricola)\b",
                    desc_low,
                )
            )
            and not has_existing_house_in_title
            and not re.search(r"\b(?:rustic[oi]|casal[ei]|casa|villett[ae]|villa|porzione|abitazione|terratetto)\b", title_low)
        )
    )
    is_foreign_mismatch = bool(
        re.search(
            r"\bin\s+(?:romania|albania|bulgaria|moldavia|ucraina|croazia|grecia|spagna|francia|germania)\b",
            title_low,
        )
    )
    is_apartment_only = (not has_general_house_kw) and bool(
        re.search(
            r"\b(?:appartamento|bilocale|trilocale|quadrilocale|monolocale|attico|mansarda|loft|mieszkanie|kawalerka)\b",
            text,
        )
    )

    return {
        "is_occupied": is_occupied,
        "is_nuda_proprieta": is_nuda_proprieta,
        "is_auction": is_auction,
        "is_needs_renovation": is_needs_renovation,
        "is_turnkey_new": is_turnkey_new,
        "is_explicitly_free": is_explicitly_free,
        "house_subtypes": matched_subtypes,
        "is_bare_land": is_bare_land,
        "is_foreign_mismatch": is_foreign_mismatch,
        "is_apartment_only": is_apartment_only,
    }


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
    negotiation_buffer_pct: float = Field(default=0.0, ge=0.0, le=50.0)
    property_subtypes: List[str] = Field(default_factory=list)
    condition_filter: str = "any"  # "any", "needs_renovation", "ready"
    free_only: bool = False
    exclude_occupied: bool = False
    exclude_nuda_proprieta: bool = False
    include_auctions: bool = True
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
    saved_filters: List[Dict[str, Any]] = Field(default_factory=list)
    active_preset_id: Optional[str] = None
    updated_at: Optional[str] = None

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

        # Auto-harmonize: selecting house subtypes means the user wants houses, not apartments-only
        if self.property_subtypes and (self.property_type or "").lower() == "apartment":
            self.property_type = "house"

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

    def matches_pre_filter(self, listing: Union[RentalListing, Dict[str, Any]], strict: bool = False) -> bool:
        """
        Stage 1 Pre-Filter:
        Filters out listings BEFORE calling Geo/Gemini AI to preserve free tier tokens.
        Checks:
        1. Deal type ('rent', 'buy', 'all')
        2. Property type ('apartment', 'house', 'all')
        3. Boundary polygon containment (via is_point_in_polygon)
        4. Base price vs min_price / max_price (strict=True enforces exact max_price ceiling; strict=False allows 15% margin)
        5. City mismatch
        """
        if isinstance(listing, dict):
            country_raw = str(listing.get("country") or "").strip().lower()
            is_eur_listing = country_raw in ("italy", "italia", "it") or str(listing.get("currency") or "").upper() == "EUR"
            if is_eur_listing and listing.get("price_eur") is not None:
                price = listing.get("price_eur")
            elif listing.get("price_pln") is not None:
                price = listing.get("price_pln")
            elif listing.get("price_eur") is not None:
                price = listing.get("price_eur")
            else:
                price = listing.get("effective_price")
            listing_currency = str(listing.get("currency") or ("EUR" if listing.get("price_eur") is not None or country_raw in ("italy", "italia", "it") else "PLN")).upper()
            city_val = listing.get("city")
            deal_val = listing.get("deal_type")
            prop_val = listing.get("property_type")
            lat_val = listing.get("latitude")
            lon_val = listing.get("longitude")
            title_val = listing.get("title") or ""
            desc_val = listing.get("description") or ""
            url_val = listing.get("url") or ""
            # Fallback defaults for legacy dictionary test payloads
            if deal_val is None:
                deal_val = "rent"
            if prop_val is None:
                prop_val = "apartment"
        else:
            p_eff = getattr(listing, "effective_price", None)
            p_pln = getattr(listing, "price_pln", None)
            p_eur = getattr(listing, "price_eur", None)
            price = p_eff if p_eff is not None else (p_pln if p_pln is not None else p_eur)
            listing_currency = str(getattr(listing, "currency", None) or ("EUR" if p_eur is not None else "PLN")).upper()
            city_val = getattr(listing, "city", None)
            deal_val = getattr(listing, "deal_type", None) or "rent"
            prop_val = getattr(listing, "property_type", None) or "apartment"
            lat_val = getattr(listing, "latitude", None)
            lon_val = getattr(listing, "longitude", None)
            title_val = getattr(listing, "title", "") or ""
            desc_val = getattr(listing, "description", "") or ""
            url_val = getattr(listing, "url", "") or ""

        # 1. Deal type check
        if self.deal_type and self.deal_type.lower() != "all":
            if not deal_val or str(deal_val).lower() != self.deal_type.lower():
                return False

        # 2. Property type & house subtypes check
        flags = classify_listing_flags(str(title_val), str(desc_val), str(url_val))
        if flags["is_bare_land"] or flags["is_foreign_mismatch"]:
            return False
        if self.property_type and self.property_type.lower() != "all":
            if not prop_val or str(prop_val).lower() != self.property_type.lower():
                return False

        if self.property_type == "house" or self.property_subtypes:
            if flags["is_apartment_only"]:
                return False
            if self.property_subtypes and flags["house_subtypes"]:
                if flags["house_subtypes"].isdisjoint(set(self.property_subtypes)):
                    return False

        # 2b. Italian investment / occupancy / auction / condition pre-filters (zero tokens)
        if (self.exclude_occupied or self.free_only) and flags["is_occupied"]:
            return False
        if self.exclude_nuda_proprieta and flags["is_nuda_proprieta"]:
            return False
        if (not self.include_auctions) and flags["is_auction"]:
            return False
        cond_mode = (self.condition_filter or "any").strip().lower()
        if cond_mode == "needs_renovation" and flags["is_turnkey_new"]:
            return False

        # 3. Boundary polygon check
        if self.boundary_polygon and len(self.boundary_polygon) >= 3:
            if lat_val is None or lon_val is None:
                return False
            try:
                from src.enrichment.geo_utils import is_point_in_polygon
                if not is_point_in_polygon(float(lat_val), float(lon_val), self.boundary_polygon):
                    return False
            except Exception:
                return False

        # 4. Price check (with PLN <-> EUR conversion + optional negotiation buffer)
        if price is not None:
            pref_curr = str(self.currency or "PLN").upper()
            cmp_price = float(price)
            if pref_curr == "PLN" and listing_currency == "EUR":
                cmp_price = cmp_price * 4.30
            elif pref_curr == "EUR" and listing_currency == "PLN":
                cmp_price = cmp_price / 4.30
            if self.max_price is not None:
                buf_mult = 1.0 + max(0.0, float(self.negotiation_buffer_pct or 0.0)) / 100.0
                budget_ceiling = float(self.max_price) * buf_mult if strict else max(float(self.max_price) * 1.15, float(self.max_price) * buf_mult)
                if cmp_price > budget_ceiling:
                    return False
            if self.min_price is not None and cmp_price < float(self.min_price):
                return False

        # 5. City check (including Veneto / Mestre / Treviso airport corridor)
        if self.city and self.city.lower() != "all":
            user_city_raw = self.city.lower().strip()
            user_city_norm = CITY_SYNONYMS.get(user_city_raw, user_city_raw)
            listing_city_raw = str(city_val or "").lower().strip()
            listing_city_norm = CITY_SYNONYMS.get(listing_city_raw, listing_city_raw)
            if user_city_norm == "treviso_mestre":
                text_loc = f"{listing_city_raw} {title_val} {desc_val}".lower()
                in_corridor = listing_city_norm in ("venezia", "treviso_mestre") or any(
                    tok in text_loc for tok in VENETO_CORRIDOR_TOKENS
                )
                if not in_corridor and lat_val is not None and lon_val is not None:
                    try:
                        in_corridor = 45.35 <= float(lat_val) <= 45.75 and 12.05 <= float(lon_val) <= 12.45
                    except (TypeError, ValueError):
                        in_corridor = False
                if not in_corridor:
                    return False
            elif user_city_norm != listing_city_norm and user_city_norm not in listing_city_norm and listing_city_norm not in user_city_norm:
                return False

        return True

    def matches_post_geo_filter(self, geo_ctx: Any) -> bool:
        """
        Stage 2 Post-Geo Filter (runs BEFORE AI analysis):
        Drops listings whose commute duration or supermarket walk exceeds user's limits.
        If geo_ctx is None (external Geo APIs unavailable), allows the listing through.
        """
        if geo_ctx is None:
            return True

        commute_val = getattr(geo_ctx, "city_center_duration_min", None)
        if self.max_commute_min is not None and float(self.max_commute_min) < 900:
            if commute_val is not None and float(commute_val) > float(self.max_commute_min):
                return False

        walk_val = getattr(geo_ctx, "nearest_supermarket_walk_min", None)
        if self.max_supermarket_walk_min is not None and float(self.max_supermarket_walk_min) < 900:
            if walk_val is not None and float(walk_val) > float(self.max_supermarket_walk_min):
                return False

        return True

    def matches_post_ai_filter(self, listing: Any, ai_ctx: Any) -> bool:
        """
        Stage 3 Post-AI Filter:
        Enforces pet policy, renovation condition, occupied/nuda proprieta/auction red flags
        using Vision/Text AI output + listing text.
        """
        title_val = listing.get("title", "") if isinstance(listing, dict) else getattr(listing, "title", "")
        desc_val = listing.get("description", "") if isinstance(listing, dict) else getattr(listing, "description", "")
        url_val = listing.get("url", "") if isinstance(listing, dict) else getattr(listing, "url", "")
        flags = classify_listing_flags(str(title_val or ""), str(desc_val or ""), str(url_val or ""))
        if flags["is_bare_land"] or flags["is_foreign_mismatch"]:
            return False

        if ai_ctx is None:
            cond_mode = (self.condition_filter or "any").strip().lower()
            if cond_mode == "needs_renovation" and flags["is_turnkey_new"]:
                return False
            return True

        summary_low = str(getattr(ai_ctx, "summary", "") or "").lower()
        red_flags_val = getattr(ai_ctx, "red_flags", None) or []
        ai_verdict = f"{summary_low} {' '.join(str(x) for x in red_flags_val).lower()}"
        if re.search(
            r"\b(?:building\s+plot|agricultural\s+plot|land\s+plot|bare\s+land|empty\s+plot|"
            r"storage\s+shed|open\s+shed|residential\s+subdivision|located\s+in\s+romania|"
            r"wrong\s+country|location\s+mismatch|non-residential\s+plot)\b",
            ai_verdict,
        ):
            return False

        # 1. Pet policy
        if self.pets_required:
            pet_val = str(getattr(ai_ctx, "pet_policy", "") or "").strip().lower()
            if pet_val == "forbidden":
                return False

        # 2. Condition filter (Needs Renovation vs Ready)
        cond_mode = (self.condition_filter or "any").strip().lower()
        grade = str(getattr(ai_ctx, "renovation_grade", "") or "").strip().lower()
        if cond_mode == "needs_renovation":
            if grade in ("luxury", "modern"):
                return False
            if grade == "good" and not flags["is_needs_renovation"]:
                return False
        elif cond_mode == "ready":
            if grade == "needs renovation":
                return False

        # 3. AI-detected lease/red_flag safety net (Locato, Nuda proprietà, Aste)
        lease_txt = str(getattr(ai_ctx, "lease_terms", "") or "")
        red_flags_val = getattr(ai_ctx, "red_flags", None) or []
        ai_text = f"{lease_txt} {' '.join(str(x) for x in red_flags_val)}".lower()
        ai_flags = classify_listing_flags("", ai_text)
        if (self.exclude_occupied or self.free_only) and (flags["is_occupied"] or ai_flags["is_occupied"]):
            return False
        if self.exclude_nuda_proprieta and (flags["is_nuda_proprieta"] or ai_flags["is_nuda_proprieta"]):
            return False
        if (not self.include_auctions) and (flags["is_auction"] or ai_flags["is_auction"]):
            return False

        return True

    def is_due_for_scheduled_scan(self, now_utc: Optional[datetime] = None) -> bool:
        """
        Return True if this user's schedule_interval_hours cadence makes them due
        for an automated scan right now (includes a 5-minute cron jitter grace window).
        """
        interval_h = int(self.schedule_interval_hours or 0)
        if interval_h <= 0:
            return False
        if not self.last_scan_at:
            return True
        try:
            raw = str(self.last_scan_at).strip()
            if raw.endswith("Z"):
                raw = raw[:-1] + "+00:00"
            last_dt = datetime.fromisoformat(raw)
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
        except Exception:
            return True
        now = now_utc or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        elapsed_sec = (now - last_dt).total_seconds()
        required_sec = max(0, interval_h * 3600 - 300)
        return elapsed_sec >= required_sec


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

    def update_from_webapp_payload(self, chat_id: str, data: Dict[str, Any]) -> UserPreferences:
        """Updates and persists UserPreferences from Mini App / Google Sheets payload."""
        with self._lock:
            prefs = self.get_user_preferences(chat_id)
            if "city" in data and data["city"] is not None:
                prefs.city = str(data["city"]).lower().strip()
            if "country" in data and data["country"] is not None:
                prefs.country = str(data["country"]).lower().strip()
            elif prefs.city in ("venezia", "treviso_mestre"):
                prefs.country = "italy"
            elif prefs.city == "warsaw":
                prefs.country = "poland"
            if "deal_type" in data and data["deal_type"] is not None:
                prefs.deal_type = str(data["deal_type"]).lower().strip()
            if "property_type" in data and data["property_type"] is not None:
                prefs.property_type = str(data["property_type"]).lower().strip()
            if "min_price" in data:
                prefs.min_price = float(data["min_price"]) if data["min_price"] is not None else None
            if "max_price" in data:
                prefs.max_price = float(data["max_price"]) if data["max_price"] is not None else None
            if "currency" in data and data["currency"] is not None:
                prefs.currency = str(data["currency"]).strip()
            elif prefs.city in ("venezia", "treviso_mestre"):
                prefs.currency = "EUR"
            elif prefs.city == "warsaw":
                prefs.currency = "PLN"
            if "max_commute_min" in data and data["max_commute_min"] is not None:
                prefs.max_commute_min = float(data["max_commute_min"])
            if "max_supermarket_walk_min" in data and data["max_supermarket_walk_min"] is not None:
                prefs.max_supermarket_walk_min = float(data["max_supermarket_walk_min"])
            if "pets_required" in data and data["pets_required"] is not None:
                prefs.pets_required = bool(data["pets_required"])
            if "negotiation_buffer_pct" in data and data["negotiation_buffer_pct"] is not None:
                prefs.negotiation_buffer_pct = max(0.0, min(50.0, float(data["negotiation_buffer_pct"])))
            if "property_subtypes" in data and isinstance(data["property_subtypes"], list):
                prefs.property_subtypes = [str(x).strip().lower() for x in data["property_subtypes"] if x]
            if "condition_filter" in data and data["condition_filter"] is not None:
                cf = str(data["condition_filter"]).strip().lower()
                prefs.condition_filter = cf if cf in ("any", "needs_renovation", "ready") else "any"
            if "free_only" in data and data["free_only"] is not None:
                prefs.free_only = bool(data["free_only"])
            if "exclude_occupied" in data and data["exclude_occupied"] is not None:
                prefs.exclude_occupied = bool(data["exclude_occupied"])
            if "exclude_nuda_proprieta" in data and data["exclude_nuda_proprieta"] is not None:
                prefs.exclude_nuda_proprieta = bool(data["exclude_nuda_proprieta"])
            if "include_auctions" in data and data["include_auctions"] is not None:
                prefs.include_auctions = bool(data["include_auctions"])
            if "schedule_interval_hours" in data and data["schedule_interval_hours"] is not None:
                prefs.schedule_interval_hours = int(data["schedule_interval_hours"])
            if "tenant_name" in data and data["tenant_name"] is not None:
                prefs.tenant_name = str(data["tenant_name"])[:80]
            if "people_count" in data and data["people_count"] is not None:
                prefs.people_count = max(1, min(20, int(data["people_count"])))
            if "move_in_date" in data and data["move_in_date"] is not None:
                prefs.move_in_date = str(data["move_in_date"])[:100]
            if "saved_filters" in data and isinstance(data["saved_filters"], list):
                prefs.saved_filters = [x for x in data["saved_filters"][:10] if isinstance(x, dict)]
            if "active_preset_id" in data:
                prefs.active_preset_id = str(data["active_preset_id"]) if data["active_preset_id"] else None
            if "updated_at" in data and data["updated_at"] is not None:
                prefs.updated_at = str(data["updated_at"])
            if "last_scan_at" in data and data["last_scan_at"] is not None:
                prefs.last_scan_at = str(data["last_scan_at"])
            if "boundary_polygon" in data:
                poly = data["boundary_polygon"]
                if isinstance(poly, list) and len(poly) >= 3:
                    prefs.boundary_polygon = [
                        [float(pt[0]), float(pt[1])]
                        for pt in poly[:200]
                        if isinstance(pt, (list, tuple)) and len(pt) >= 2
                    ]
                else:
                    prefs.boundary_polygon = None

            if prefs.property_subtypes and (prefs.property_type or "").lower() == "apartment":
                prefs.property_type = "house"

            prefs.is_onboarded = True
            self.save_user_preferences(prefs)
            return prefs
