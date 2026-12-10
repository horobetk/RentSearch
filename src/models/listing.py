"""
Domain models for RentSearch automated rental tracking system.
Provides validated Pydantic v2 models for rental listings, geospatial enrichment,
multimodal AI analysis, and enriched export payloads.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field, field_validator, model_validator


# City synonym mappings to standardize cross-portal variations
CITY_SYNONYMS = {
    "warszawa": "warsaw",
    "warsaw": "warsaw",
    "venezia": "venezia",
    "venice": "venezia",
    "mestre": "venezia",
    "venezia (mestre)": "venezia",
    "venezia mestre": "venezia",
    "treviso": "treviso_mestre",
    "treviso_mestre": "treviso_mestre",
    "tessera": "treviso_mestre",
    "favaro veneto": "treviso_mestre",
    "favaro-veneto": "treviso_mestre",
    "quinto di treviso": "treviso_mestre",
    "mogliano veneto": "treviso_mestre",
    "preganziol": "treviso_mestre",
    "marcon": "treviso_mestre",
    "spinea": "treviso_mestre",
    "casier": "treviso_mestre",
    "paese": "treviso_mestre",
    "campalto": "treviso_mestre",
    "zelarino": "treviso_mestre",
    "carpenedo": "treviso_mestre",
    "chirignago": "treviso_mestre",
    "quarto d'altino": "treviso_mestre",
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


class RenovationGrade(str, Enum):
    """Assessed renovation and condition rating."""
    LUXURY = "Luxury"              # High-end finishes, new luxury development
    MODERN = "Modern"              # Recently renovated, modern furniture
    GOOD = "Good"                  # Well-maintained, clean, ready to move in
    DATED = "Dated"                # Older furniture (e.g. PRL/90s), habitable
    NEEDS_RENOVATION = "Needs Renovation"  # Heavily worn, damaged, requires major work


class PetPolicy(str, Enum):
    """Listing pet friendliness policy."""
    ALLOWED = "Allowed"            # Explicitly permitted (zwierzęta akceptowane / animali ammessi)
    FORBIDDEN = "Forbidden"        # Explicitly forbidden (brak zgody / non ammessi)
    NEGOTIABLE = "Negotiable"      # Allowed upon request or with additional deposit
    UNKNOWN = "Unknown"            # Not specified in listing description


class CostBreakdown(BaseModel):
    """Detailed monthly cost breakdown extracted by AI or scrapers."""
    base_rent: float = Field(..., ge=0, description="Base monthly rent requested by landlord")
    admin_fee: float = Field(0.0, ge=0, description="Administrative fee (czynsz in PL, spese condominiali in IT)")
    estimated_utilities: float = Field(0.0, ge=0, description="Estimated monthly utilities (electricity, gas, water, internet)")
    true_total_monthly_cost: float = Field(..., ge=0, description="Total monthly out-of-pocket cost (base + admin + utilities)")
    currency: str = Field(..., description="Currency code: 'PLN' or 'EUR'")
    deposit: Optional[float] = Field(None, ge=0, description="Security deposit (kaucja / cauzione) if stated")
    cost_notes: Optional[str] = Field(None, description="Notes on billing rules and split utilities")


class GeoEnrichment(BaseModel):
    """Geospatial context derived from OpenStreetMap Overpass and OSRM routing."""
    city_center_distance_km: float = Field(..., ge=0, description="Driving/road distance to primary city center in km")
    city_center_duration_min: float = Field(..., ge=0, description="Commute duration to primary city center in minutes")
    secondary_center_distance_km: Optional[float] = Field(None, ge=0, description="Distance to secondary landmark (e.g. Venice Piazzale Roma)")
    secondary_center_duration_min: Optional[float] = Field(None, ge=0, description="Duration to secondary landmark in minutes")
    nearest_supermarket_name: str = Field(..., description="Name/brand of nearest target supermarket")
    nearest_supermarket_distance_m: float = Field(..., ge=0, description="Walking distance to nearest supermarket in meters")
    nearest_supermarket_walk_min: float = Field(..., ge=0, description="Walking duration to nearest supermarket in minutes")
    parks_count_within_1km: int = Field(0, ge=0, description="Number of parks within 1000m radius")
    schools_count_within_1km: int = Field(0, ge=0, description="Number of schools within 1000m radius")
    transit_distance_m: float = Field(..., ge=0, description="Distance to nearest public transit stop/station in meters")
    transit_duration_min: Optional[float] = Field(None, ge=0, description="Estimated public transit commute duration in minutes")
    hazard_flags: List[str] = Field(default_factory=list, description="List of detected environmental hazard alerts")
    hazard_count: int = Field(0, ge=0, description="Total count of triggered hazard alerts")


class MultimodalAnalysis(BaseModel):
    """Multimodal intelligence extracted via Google Gemini Flash or offline mock."""
    base_rent: float = Field(..., ge=0, description="Base monthly rent")
    admin_fee: float = Field(0.0, ge=0, description="Monthly administrative fee")
    estimated_utilities: float = Field(0.0, ge=0, description="Estimated monthly utilities")
    true_total_monthly_cost: float = Field(..., ge=0, description="Sum of base + admin + utilities")
    renovation_grade: str = Field(..., description="Assessed renovation grade: Luxury, Modern, Good, Dated, Needs Renovation")
    pet_policy: str = Field(..., description="Pet policy: Allowed, Forbidden, Negotiable, Unknown")
    lease_terms: str = Field(..., description="Lease duration, contract type, deposit requirements")
    red_flags: List[str] = Field(default_factory=list, description="Detected landlord restrictions, notary requirements, hidden clauses")
    suitability_score: int = Field(..., ge=0, le=100, description="Composite suitability score from 0 to 100")
    summary: str = Field(..., description="2-3 sentence analytical summary of property condition, value, and fit")
    cost_breakdown: Optional[CostBreakdown] = Field(None, description="Detailed submodel breakdown if available")
    photo_evidence: Optional[str] = Field(None, description="Visual observations from listing photos")


class RentalListing(BaseModel):
    """Standardized representation of a rental property listing."""
    id: str = Field(..., description="Unique listing identifier from source portal or sample id")
    source: str = Field(..., description="Portal name: 'otodom', 'olx', 'immobiliare', 'idealista', 'sample'")
    country: str = Field(..., description="Country name: 'Poland' or 'Italy'")
    city: str = Field(..., description="City name: 'Warsaw', 'Warszawa', 'Venezia', 'Mestre'")
    title: str = Field(..., description="Listing title or headline")
    url: str = Field(..., description="Direct canonical URL to the listing")
    price_pln: Optional[float] = Field(None, ge=0, description="Monthly rent in Polish Złoty (PLN)")
    price_eur: Optional[float] = Field(None, ge=0, description="Monthly rent in Euro (EUR)")
    admin_fee: Optional[float] = Field(None, ge=0, description="Separate administrative fee if specified in source")
    area_sqm: float = Field(..., gt=0, description="Floor area in square meters")
    rooms: int = Field(..., ge=1, description="Number of habitable rooms")
    latitude: float = Field(..., ge=-90.0, le=90.0, description="WGS84 latitude coordinate")
    longitude: float = Field(..., ge=-180.0, le=180.0, description="WGS84 longitude coordinate")
    description: str = Field(default="", description="Full text description of the rental listing")
    photos: List[str] = Field(default_factory=list, description="List of image URLs for the property")
    deal_type: str = Field(default="rent", description="Deal type: 'rent' or 'buy'")
    property_type: str = Field(default="apartment", description="Property type: 'apartment' or 'house'")
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="Ingestion timestamp in UTC"
    )

    @field_validator("id", "source", "country", "city", "title", "url")
    @classmethod
    def validate_non_empty_strings(cls, v: str, info) -> str:
        s = v.strip()
        if not s:
            raise ValueError(f"Field '{info.field_name}' must not be empty or whitespace only.")
        return s

    @field_validator("deal_type", "property_type")
    @classmethod
    def validate_deal_and_property_type(cls, v: str, info) -> str:
        s = v.strip().lower() if isinstance(v, str) else ""
        if info.field_name == "deal_type":
            if s in ("rent", "buy"):
                return s
            return "rent"  # Safe fallback for scraping variations
        elif info.field_name == "property_type":
            if s in ("apartment", "house"):
                return s
            return "apartment"  # Safe fallback
        return s

    @model_validator(mode="after")
    def validate_pricing_and_country(self) -> RentalListing:
        """Ensure appropriate price is populated according to country."""
        country_norm = self.country.strip().lower()
        if country_norm in ("poland", "polska", "pl"):
            if self.price_pln is None and self.price_eur is not None:
                # Convenience fallback: convert EUR to approximate PLN (4.30) if only EUR supplied
                self.price_pln = round(self.price_eur * 4.30, 2)
            elif self.price_pln is None:
                raise ValueError("Listing in Poland must provide 'price_pln'.")
        elif country_norm in ("italy", "italia", "it"):
            if self.price_eur is None and self.price_pln is not None:
                # Convenience fallback: convert PLN to approximate EUR (/ 4.30) if only PLN supplied
                self.price_eur = round(self.price_pln / 4.30, 2)
            elif self.price_eur is None:
                raise ValueError("Listing in Italy must provide 'price_eur'.")
        else:
            if self.price_pln is None and self.price_eur is None:
                raise ValueError("Listing must have at least one valid price (price_pln or price_eur).")
        return self

    @property
    def composite_id(self) -> str:
        """Global composite ID formatted as '{source}:{id}'."""
        s_norm = self.source.strip().lower()
        id_norm = self.id.strip()
        if id_norm.lower().startswith(f"{s_norm}:"):
            return id_norm.lower()
        return f"{s_norm}:{id_norm}"

    @property
    def effective_price(self) -> float:
        """
        Effective numeric price in local currency (PLN for Poland, EUR for Italy).
        Prioritizes price_eur for Italy and price_pln for Poland.
        """
        c_raw = self.country.strip().lower()
        c_norm = COUNTRY_SYNONYMS.get(c_raw, c_raw)
        if c_norm == "italy":
            if self.price_eur is not None:
                return float(self.price_eur)
            if self.price_pln is not None:
                return float(self.price_pln)
        elif c_norm == "poland":
            if self.price_pln is not None:
                return float(self.price_pln)
            if self.price_eur is not None:
                return float(self.price_eur)
        else:
            if self.price_pln is not None:
                return float(self.price_pln)
            if self.price_eur is not None:
                return float(self.price_eur)
        return 0.0

    @property
    def currency(self) -> str:
        """
        Currency code: 'EUR' for Italy, 'PLN' for Poland.
        Prioritizes EUR for Italy and PLN for Poland based on country and available prices.
        """
        c_raw = self.country.strip().lower()
        c_norm = COUNTRY_SYNONYMS.get(c_raw, c_raw)
        if c_norm == "italy":
            if self.price_eur is not None:
                return "EUR"
            if self.price_pln is not None:
                return "PLN"
            return "EUR"
        elif c_norm == "poland":
            if self.price_pln is not None:
                return "PLN"
            if self.price_eur is not None:
                return "EUR"
            return "PLN"
        else:
            return "PLN" if self.price_pln is not None else ("EUR" if self.price_eur is not None else "PLN")

    @property
    def effective_admin_fee(self) -> float:
        """
        Effective administrative fee (czynsz in Poland, spese condominiali in Italy)
        in local currency, defaulting to 0.0 if not specified.
        """
        if self.admin_fee is not None:
            return float(self.admin_fee)
        return 0.0

    @property
    def content_fingerprint(self) -> str:
        """
        Deterministic SHA-256 content fingerprint used for cross-portal deduplication.
        Normalized format: f"{country}:{city}:{round(lat, 4)}:{round(lon, 4)}:{round(price, 2)}:{round(area, 1)}"
        Matches DeduplicationEngine specification with country and city synonym normalization.
        """
        c_raw = self.country.strip().lower()
        c_norm = COUNTRY_SYNONYMS.get(c_raw, c_raw)
        city_raw = self.city.strip().lower()
        city_norm = CITY_SYNONYMS.get(city_raw, city_raw)
        lat_r = round(float(self.latitude), 4)
        lon_r = round(float(self.longitude), 4)
        price_r = round(self.effective_price, 2)
        area_r = round(float(self.area_sqm), 1)
        raw_key = f"{c_norm}:{city_norm}:{lat_r}:{lon_r}:{price_r}:{area_r}"
        return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()

    @property
    def price_per_sqm(self) -> Optional[float]:
        """
        Calculates effective price per square meter rounded to 2 decimal places.
        Returns None if area is missing/non-positive or effective_price is missing/zero.
        """
        if self.area_sqm and self.area_sqm > 0 and self.effective_price:
            return round(self.effective_price / self.area_sqm, 2)
        return None

    @property
    def scam_warnings(self) -> List[str]:
        """Returns list of detected scam or anomalous price warnings for user safety."""
        return detect_scam_warnings(self)

    @classmethod
    def from_db_row(cls, row: Union[Dict[str, Any], Any]) -> RentalListing:
        """Constructs a RentalListing from a SQLite row or dictionary."""
        import json
        d = dict(row) if not isinstance(row, dict) else dict(row)
        if "photos_json" in d and "photos" not in d:
            try:
                d["photos"] = json.loads(d["photos_json"]) if d["photos_json"] else []
            except Exception:
                d["photos"] = []
        return cls.model_validate(d)

    def to_flat_dict(self) -> Dict[str, Any]:
        """Convert listing to a flat dictionary representation for tabular display."""
        return {
            "id": self.id,
            "source": self.source,
            "country": self.country,
            "city": self.city,
            "title": self.title,
            "url": self.url,
            "price_pln": self.price_pln,
            "price_eur": self.price_eur,
            "effective_price": self.effective_price,
            "currency": self.currency,
            "admin_fee": self.admin_fee,
            "area_sqm": self.area_sqm,
            "rooms": self.rooms,
            "latitude": self.latitude,
            "longitude": self.longitude,
            "photos_count": len(self.photos),
            "created_at": self.created_at.isoformat() if hasattr(self.created_at, "isoformat") else str(self.created_at),
            "deal_type": self.deal_type,
            "property_type": self.property_type,
            "price_per_sqm": self.price_per_sqm,
        }


class ExportRow(dict):
    """
    Standard export row dictionary maintaining backwards compatibility with the
    35-column tabular export schema while exposing transit_duration_min and extra metrics.
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._extra: Dict[str, Any] = {}
        for extra_key in ("transit_duration_min", "deal_type", "property_type", "price_per_sqm"):
            if extra_key in self:
                self._extra[extra_key] = super().pop(extra_key)

    def __getitem__(self, key: str) -> Any:
        if key in self._extra:
            return self._extra[key]
        return super().__getitem__(key)

    def __setitem__(self, key: str, value: Any) -> None:
        if key in ("transit_duration_min", "deal_type", "property_type", "price_per_sqm"):
            self._extra[key] = value
        else:
            super().__setitem__(key, value)

    def __contains__(self, key: object) -> bool:
        return key in self._extra or super().__contains__(key)

    def get(self, key: str, default: Any = None) -> Any:
        if key in self._extra:
            return self._extra[key]
        return super().get(key, default)

    def pop(self, key: str, *args) -> Any:
        if key in self._extra:
            return self._extra.pop(key)
        return super().pop(key, *args)

    def to_dict(self, include_extra: bool = True) -> Dict[str, Any]:
        """Convert to standard dict including or excluding extra fields."""
        d = dict(self)
        if include_extra:
            d.update(self._extra)
        return d


class EnrichedListing(RentalListing):
    """Enriched listing combining raw property data, geospatial metrics, and multimodal AI."""
    geo: Optional[GeoEnrichment] = Field(None, description="Geospatial and routing enrichment context")
    ai: Optional[MultimodalAnalysis] = Field(None, description="Multimodal AI analysis and scoring")
    processed_at: Optional[datetime] = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="Pipeline completion timestamp in UTC"
    )

    def to_export_row(self, include_transit_duration: bool = False) -> Dict[str, Any]:
        """
        Flattens the enriched listing into a dictionary matching
        Google Sheets ('Poland (Warszawa)' / 'Italy (Venezia)') and local CSV export (utf-8-sig).
        By default returns an ExportRow preserving the 35-column export schema while
        supporting seamless access to transit_duration_min.
        """
        d = ExportRow(self.to_flat_dict())

        # Geospatial fields
        if self.geo:
            d["center_dist_km"] = self.geo.city_center_distance_km
            d["center_duration_min"] = self.geo.city_center_duration_min
            d["sec_center_dist_km"] = self.geo.secondary_center_distance_km
            d["sec_center_duration_min"] = self.geo.secondary_center_duration_min
            d["supermarket_name"] = self.geo.nearest_supermarket_name
            d["supermarket_walk_min"] = self.geo.nearest_supermarket_walk_min
            d["parks_count"] = self.geo.parks_count_within_1km
            d["transit_dist_m"] = self.geo.transit_distance_m
            d["transit_duration_min"] = self.geo.transit_duration_min
            d["hazard_flags"] = "; ".join(self.geo.hazard_flags) if self.geo.hazard_flags else "None"
            d["hazard_count"] = self.geo.hazard_count
        else:
            d["center_dist_km"] = None
            d["center_duration_min"] = None
            d["sec_center_dist_km"] = None
            d["sec_center_duration_min"] = None
            d["supermarket_name"] = None
            d["supermarket_walk_min"] = None
            d["parks_count"] = None
            d["transit_dist_m"] = None
            d["transit_duration_min"] = None
            d["hazard_flags"] = "Not Evaluated"
            d["hazard_count"] = 0

        # AI Analysis fields
        if self.ai:
            d["true_monthly_cost"] = self.ai.true_total_monthly_cost
            d["renovation_grade"] = self.ai.renovation_grade
            d["pet_policy"] = self.ai.pet_policy
            d["lease_terms"] = self.ai.lease_terms
            d["red_flags"] = "; ".join(self.ai.red_flags) if self.ai.red_flags else "None"
            d["suitability_score"] = self.ai.suitability_score
            d["ai_summary"] = self.ai.summary
        else:
            d["true_monthly_cost"] = None
            d["renovation_grade"] = None
            d["pet_policy"] = None
            d["lease_terms"] = None
            d["red_flags"] = "Not Evaluated"
            d["suitability_score"] = None
            d["ai_summary"] = None

        d["processed_at"] = self.processed_at.isoformat() if self.processed_at else None
        if include_transit_duration:
            row_dict = dict(d)
            row_dict["transit_duration_min"] = d.get("transit_duration_min")
            return row_dict
        return d


SCAM_KEYWORD_PATTERNS = [
    ("zaliczka przed obejrzeniem", "Требование предоплаты до осмотра (риск мошенничества)"),
    ("przedpłata przed", "Требование аванса до показа"),
    ("opłata za rezerwację przed", "Плата за бронирование до показа"),
    ("western union", "Подозрительный перевод (Western Union)"),
    ("moneygram", "Подозрительный перевод (MoneyGram)"),
    ("caparra prima della visita", "Требование залога до осмотра (caparra prima della visita)"),
    ("bonifico anticipato prima", "Перевод до просмотра (bonifico anticipato)"),
    ("wysyłka kluczy kurierem", "Отправка ключей курьером (классическая схема обмана)"),
    ("spedizione chiavi", "Отправка ключей курьером (схема обмана)"),
]


def detect_scam_warnings(listing: Any) -> List[str]:
    """
    Analyzes a listing (RentalListing, EnrichedListing, or dict) for fraud indicators:
    1. Advance-fee / key-courier scam phrases in title or description.
    2. Anomalously low dumping price per m² relative to Warsaw / Venice market baselines.
    """
    if isinstance(listing, dict):
        title = str(listing.get("title") or "")
        desc = str(listing.get("description") or "")
        inferred_country = "Italy" if str(listing.get("currency") or "").upper() == "EUR" else "Poland"
        country = str(listing.get("country") or inferred_country).lower()
        deal_type = str(listing.get("deal_type") or "rent").lower()
        area = float(listing.get("area_sqm") or 0.0)
        price = float(
            listing.get("effective_price")
            or listing.get("price_pln")
            or listing.get("price_eur")
            or 0.0
        )
    else:
        title = str(getattr(listing, "title", "") or "")
        desc = str(getattr(listing, "description", "") or "")
        inferred_country = "Italy" if str(getattr(listing, "currency", "") or "").upper() == "EUR" else "Poland"
        country = str(getattr(listing, "country", None) or inferred_country).lower()
        deal_type = str(getattr(listing, "deal_type", "rent") or "rent").lower()
        area = float(getattr(listing, "area_sqm", 0.0) or 0.0)
        price = float(
            getattr(listing, "effective_price", None)
            or getattr(listing, "price_pln", None)
            or getattr(listing, "price_eur", None)
            or 0.0
        )

    warnings: List[str] = []
    combined_text = f"{title} {desc}".lower()

    for phrase, reason in SCAM_KEYWORD_PATTERNS:
        if phrase in combined_text:
            warnings.append(reason)

    if area >= 25.0 and price > 0:
        sqm = price / area
        is_italy = country in ("italy", "italia", "it")
        if deal_type == "rent":
            if not is_italy and sqm < 30.0:
                warnings.append(f"Аномально низкая цена аренды ({sqm:.1f} zł/m² < 30 zł/m²) — проверьте подлинность")
            elif is_italy and sqm < 7.0:
                warnings.append(f"Аномально низкая цена аренды ({sqm:.1f} EUR/m² < 7 EUR/m²) — проверьте подлинность")
        elif deal_type == "buy":
            if not is_italy and sqm < 4500.0:
                warnings.append(f"Аномально низкая цена продажи ({sqm:.0f} zł/m²) — проверьте юридический статус")
            elif is_italy:
                is_fixer_or_auction = any(
                    k in combined_text
                    for k in (
                        "da ristrutturare",
                        "da demolire",
                        "rudere",
                        "rustico",
                        "casale",
                        "da riattare",
                        "grezzo",
                        "asta",
                        "tribunale",
                        "lotto",
                        "porzione",
                        "casa indipendente",
                        "villetta",
                        "villa",
                    )
                )
                min_buy_sqm = 80.0 if is_fixer_or_auction else 250.0
                # On Italian rural/rustico listings, portals often store total plot/land m² (>500 m²) in area_sqm
                is_large_plot = area >= 500.0
                if sqm < min_buy_sqm and not is_large_plot:
                    warnings.append(f"Аномально низкая цена продажи ({sqm:.0f} EUR/m²) — проверьте юридический статус")

    return warnings

