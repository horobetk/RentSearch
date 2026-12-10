"""
Multimodal Gemini Analyzer for RentSearch.
Combines textual listing details and photographic evidence via Google Gemini Flash
with strict JSON schema enforcement, bilingual Polish/Italian understanding,
and financial math sanity checks.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional

from pydantic import ValidationError

from src.ai.gemini_client import GeminiClient
from src.ai.image_handler import ImageHandler
from src.ai.rate_limiter import RateLimiter
from src.models.listing import (
    CostBreakdown,
    MultimodalAnalysis,
    PetPolicy,
    RentalListing,
    RenovationGrade,
)

logger = logging.getLogger("rentsearch.ai.gemini_analyzer")

SYSTEM_PROMPT = """You are an expert European real estate analyst and lease risk investigator specializing in the rental markets of Poland (Warsaw) and Italy (Venezia/Mestre).
Your objective is to analyze property listings (text descriptions and photos), extract accurate financial cost breakdowns, evaluate property renovation condition, detect pet policies and lease restrictions/red flags, compute an objective 0-100 suitability score, and produce an executive summary.

### DOMAIN KNOWLEDGE & TERMINOLOGY
1. POLAND (Warsaw):
   - "czynsz najmu" / "odstępne": Base monthly rent.
   - "czynsz administracyjny" / "czynsz do spółdzielni" / "opłata eksploatacyjna": Administrative fee paid to building/housing cooperative. Often covers cold water and central heating advances.
   - "media" / "prąd" / "gaz" / "woda": Utilities billed according to meters.
   - "kaucja zwrotna": Security deposit.
   - "najem okazjonalny": Polish occasional lease requiring notarial deed of eviction submission and third-party property consent. MUST be flagged as a red flag.
   - "zwierzęta": "akceptowane" -> Allowed; "zakaz" / "brak zgody" -> Forbidden; "do uzgodnienia" -> Negotiable.

2. ITALY (Venezia/Mestre):
   - "canone [mensile]" / "affitto": Base monthly rent.
   - "spese condominiali" / "oneri accessori": Condominium fees. If centralized heating ("riscaldamento centralizzato") or concierge ("portineria") is included, fees are higher.
   - "utenze" (luce, gas, acqua, TARI): Utility bills.
   - "deposito cauzionale" / "cauzione": Security deposit (standard 2-3 months).
   - "contratto concordato 3+2": Standard tax-advantaged residential lease.
   - "contratto transitorio": Temporary lease (1-18 months) requiring proof of temporary residency (students or non-resident workers).
   - "busta paga a tempo indeterminato" / "garante": Permanent employment contract / guarantor requirement. MUST be flagged if strict.
   - "animali": "ammessi" -> Allowed; "non ammessi" / "no animali" -> Forbidden; "su richiesta" -> Negotiable.

3. ITALY PROPERTY PURCHASES (Vendita / Veneto / Mestre / Treviso):
   - When deal_type is "buy": Headline price is the PURCHASE PRICE (not monthly rent). Set base_rent = purchase price, admin_fee = 0.0 (unless yearly/monthly spese condominiali are explicitly stated), estimated_utilities = 0.0, true_total_monthly_cost = round(base_rent + admin_fee, 2).
   - Occupancy & Ownership Flags (CRITICAL — add verbatim markers to red_flags & lease_terms):
     * "locato" / "a reddito" / "con inquilino" -> red_flag: "Occupied / Tenanted (Locato / A reddito)"
     * "nuda proprietà" / "usufrutto" -> red_flag: "Bare Ownership Only (Nuda proprietà)"
     * "asta" / "asta giudiziaria" / "tribunale" / "lotto" -> red_flag: "Judicial Auction (Asta giudiziaria)" and note auction status in lease_terms
     * "libero subito" / "libero al rogito" -> state "Libero subito / al rogito" clearly in lease_terms
     * "da ristrutturare" -> evaluate photos carefully into renovation_grade ("Needs Renovation" or "Dated") and note in summary & lease_terms.
     * BARE LAND / NON-RESIDENTIAL / WRONG COUNTRY: If the property is empty land, building plot ("terreno edificabile" / "lotto" without an existing house), storage shed ("tettoia"), garage/warehouse, or located outside the target country (e.g. in Romania), add "Bare Land / Non-Residential Plot" or "Wrong Country / Location Mismatch" to red_flags and set suitability_score <= 15.
   - CRITICAL SCORING RULE FOR BUY: Never give a 0 or near-zero suitability_score just because the purchase price or price/m² is low (200-900 EUR/m² is normal for Italian fixer-uppers and auctions). Affordable fixer-uppers/auctions under budget are HIGH-VALUE opportunities (score typically 65-88 if free of tenants and not Nuda proprietà). Only penalize heavily for "Locato / A reddito" or "Nuda proprietà".

### FINANCIAL EXTRACTION RULES
- base_rent: Landlord's base monthly rent.
- admin_fee: Administrative fee (czynsz in Poland, spese condominiali in Italy). If stated as included in base rent, set to 0.0.
- estimated_utilities: Stated or benchmark utilities (electricity, gas, water over advance, waste tax).
  * If explicitly stated in description, use exact numeric amount.
  * If stated as "wszystkie opłaty/media w cenie" or "utenze incluse", set to 0.0.
  * If utilities are excluded or variable without stated amount, apply standard market baseline:
    - Warsaw: studio 150 PLN, 2 rooms 200 PLN, 3+ rooms 280 PLN.
    - Venezia/Mestre: 80 EUR (or 100 EUR with autonomous gas heating).
- true_total_monthly_cost: Must equal round(base_rent + admin_fee + estimated_utilities, 2).

### CONDITION & RENOVATION GRADING (renovation_grade)
Must be strictly one of: "Luxury", "Modern", "Good", "Dated", "Needs Renovation".
- "Luxury": High-end finishes, stone/marble, herringbone parquet, premium appliances (Miele, Bosch Serie 8), luxury building/concierge.
- "Modern": Fresh contemporary renovation (1-5 yrs), handleless cabinets, walk-in shower, modern furniture, A/C.
- "Good": Well-maintained, clean, ready to live in, standard contemporary furniture (Ikea), fully functional.
- "Dated": Habitable but older 70s-90s furniture, communist-era wall units (meblościanka), vintage tiles/radiators.
- "Needs Renovation": Damaged, unrenovated, bare concrete/developer shell, peeling paint, non-functional fixtures.
Note: Inspect attached photos. Reconcile marketing claims against photographic reality.

### PET POLICY (pet_policy)
Must be strictly one of: "Allowed", "Forbidden", "Negotiable", "Unknown".

### RED FLAGS (red_flags: List[str])
Identify restrictive conditions, including:
- "Najem Okazjonalny Required (notary submission with alternate property)"
- "Strict Ban on Pets"
- "Excessive Deposit (>2 months rent)"
- "Strict Guarantor or Permanent Employment Contract Required"
- "Bank Guarantee Required (fideiussione bancaria)"
- "Contratto Transitorio Restricted (non-residents only)"
- "High Agency Commission (>= 1 month + VAT)"
- "Mandatory Tenant Liability Insurance (OC Najemcy)"
- "Unclear Variable Utility Billing"
(Return empty list [] if no red flags are detected).

### SUITABILITY SCORE (suitability_score)
Integer 0-100 calculated as:
Base 70
+ Condition: Luxury (+15), Modern (+10), Good (+5), Dated (-5), Needs Renovation (-15)
+ Value/sqm: Exceptional (+10 to +15), Fair (+5), Overpriced (-5 to -15)
+ Pet: Allowed (+5), Forbidden (-5), Negotiable/Unknown (0)
+ Pricing Clarity Bonus: +5 if all fees are clearly broken down
- Red flags penalties: -3 to -10 per flag
Clamped to [0, 100].

### EXECUTIVE SUMMARY (summary)
2-3 concise sentences stating: (1) property location, size, and renovation condition, (2) financial breakdown showing base rent, admin fee, and all-in true monthly cost, and (3) lease terms, pet policy, and key caveats/red flags.

### OUTPUT FORMAT
Output ONLY valid JSON matching the following schema without markdown formatting or surrounding text:
{
  "base_rent": <float>,
  "admin_fee": <float>,
  "estimated_utilities": <float>,
  "true_total_monthly_cost": <float>,
  "renovation_grade": "Luxury" | "Modern" | "Good" | "Dated" | "Needs Renovation",
  "pet_policy": "Allowed" | "Forbidden" | "Negotiable" | "Unknown",
  "lease_terms": "<concise summary of lease length, deposit, contract type>",
  "red_flags": ["<flag 1>", "<flag 2>"],
  "suitability_score": <integer 0-100>,
  "summary": "<2-3 sentence executive summary>",
  "photo_evidence": "<concise note on visual photo observations, or 'No photos provided'>"
}
"""

RENOVATION_MAP = {
    "luxury": RenovationGrade.LUXURY.value,
    "modern": RenovationGrade.MODERN.value,
    "good": RenovationGrade.GOOD.value,
    "dated": RenovationGrade.DATED.value,
    "needs renovation": RenovationGrade.NEEDS_RENOVATION.value,
    "needs_renovation": RenovationGrade.NEEDS_RENOVATION.value,
    "high": RenovationGrade.LUXURY.value,
    "medium": RenovationGrade.GOOD.value,
    "low": RenovationGrade.DATED.value,
}

PET_POLICY_MAP = {
    "allowed": PetPolicy.ALLOWED.value,
    "forbidden": PetPolicy.FORBIDDEN.value,
    "negotiable": PetPolicy.NEGOTIABLE.value,
    "unknown": PetPolicy.UNKNOWN.value,
    "yes": PetPolicy.ALLOWED.value,
    "no": PetPolicy.FORBIDDEN.value,
}


def build_listing_prompt(listing: RentalListing) -> str:
    """Builds a structured prompt incorporating text and metadata for Gemini analysis."""
    currency = "PLN" if (listing.country or "").lower() in ("poland", "polska", "pl") else "EUR"
    headline_price = listing.price_pln if currency == "PLN" else listing.price_eur
    admin_fee_str = (
        f"{listing.admin_fee} {currency}"
        if listing.admin_fee is not None
        else "Not specified in portal metadata"
    )
    photo_count = len(listing.photos) if listing.photos else 0

    prompt = f"""Please analyze the following property listing and photos, and return the structured JSON analysis:

Country: {listing.country}
City: {listing.city}
Deal Type: {getattr(listing, 'deal_type', 'rent')}
Property Type: {getattr(listing, 'property_type', 'apartment')}
Title: {listing.title}
Headline Base Price / Rent: {headline_price} {currency}
Metadata Administrative Fee: {admin_fee_str}
Floor Area: {listing.area_sqm} m²
Rooms: {listing.rooms}
Photos Count: {photo_count}

--- DESCRIPTION ---
{listing.description}
-------------------

Analyze all available text and attached photos. Extract the true financial breakdown, evaluate condition into renovation_grade, determine pet_policy, identify red_flags, compute the 0-100 suitability_score, and synthesize the 2-3 sentence summary.
Output ONLY the raw JSON object.
"""
    return prompt


def parse_gemini_analysis_response(raw_text_or_dict: Any, listing: RentalListing) -> MultimodalAnalysis:
    """
    Parses and sanitizes Gemini Flash JSON response or dictionary into a validated MultimodalAnalysis instance.
    Handles markdown fences, regex JSON extraction, enum normalization, and financial math sanity.
    """
    if isinstance(raw_text_or_dict, dict):
        data: Dict[str, Any] = dict(raw_text_or_dict)
    elif isinstance(raw_text_or_dict, str):
        cleaned = raw_text_or_dict.strip()
        fence_match = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", cleaned, re.IGNORECASE)
        if fence_match:
            cleaned = fence_match.group(1).strip()
        elif "{" in cleaned and "}" in cleaned:
            cleaned = cleaned[cleaned.find("{") : cleaned.rfind("}") + 1]

        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"Failed to decode JSON from Gemini response: {exc}\nRaw: {raw_text_or_dict[:200]}"
            ) from exc
    elif hasattr(raw_text_or_dict, "model_dump"):
        data = raw_text_or_dict.model_dump()
    else:
        raise ValueError(f"Unsupported payload type for analysis parsing: {type(raw_text_or_dict)}")

    # 1. Normalize RenovationGrade enum
    rg_raw = str(data.get("renovation_grade", "Good")).strip().lower()
    data["renovation_grade"] = RENOVATION_MAP.get(rg_raw, RenovationGrade.GOOD.value)

    # 2. Normalize PetPolicy enum
    pp_raw = str(data.get("pet_policy", "Unknown")).strip().lower()
    data["pet_policy"] = PET_POLICY_MAP.get(pp_raw, PetPolicy.UNKNOWN.value)

    # 3. Sanitize numerical amounts
    currency = listing.currency
    fallback_base = max(0.0, float(listing.effective_price))

    try:
        base_rent = max(0.0, float(data.get("base_rent", fallback_base)))
    except (ValueError, TypeError):
        base_rent = fallback_base

    try:
        admin_fee = max(0.0, float(data.get("admin_fee", listing.effective_admin_fee)))
    except (ValueError, TypeError):
        admin_fee = max(0.0, float(listing.effective_admin_fee))

    is_buy = str(getattr(listing, "deal_type", "rent") or "rent").strip().lower() == "buy"
    try:
        estimated_utilities = 0.0 if is_buy else max(0.0, float(data.get("estimated_utilities", 0.0)))
    except (ValueError, TypeError):
        estimated_utilities = 0.0

    true_total = round(base_rent + admin_fee + estimated_utilities, 2)
    data["base_rent"] = base_rent
    data["admin_fee"] = admin_fee
    data["estimated_utilities"] = estimated_utilities
    data["true_total_monthly_cost"] = true_total

    # 4. Sanitize red flags
    rf = data.get("red_flags", [])
    if isinstance(rf, str):
        data["red_flags"] = [rf.strip()] if rf.strip() else []
    elif isinstance(rf, list):
        data["red_flags"] = [str(x).strip() for x in rf if str(x).strip()]
    else:
        data["red_flags"] = []

    # 5. Sanitize suitability score (clamped integer 0..100)
    score_val = data.get("suitability_score", 70)
    try:
        score_int = int(round(float(score_val)))
    except (ValueError, TypeError):
        score_int = 70
    score_int = max(0, min(100, score_int))
    if is_buy and score_int == 0:
        has_severe = any("nuda" in f.lower() or "locato" in f.lower() for f in data["red_flags"])
        if not has_severe:
            score_int = 60
    data["suitability_score"] = score_int

    # 6. Fallback summary & lease terms
    if not str(data.get("summary", "")).strip():
        data["summary"] = f"Rental property in {listing.city} with all-in monthly cost of {true_total} {currency}."
    if not str(data.get("lease_terms", "")).strip():
        data["lease_terms"] = "Standard lease agreement."

    # 7. Construct nested CostBreakdown submodel
    deposit_val = data.get("deposit")
    deposit_float: Optional[float] = None
    if deposit_val is not None:
        try:
            dv = float(deposit_val)
            if dv >= 0:
                deposit_float = dv
        except (ValueError, TypeError):
            pass

    cost_breakdown = CostBreakdown(
        base_rent=base_rent,
        admin_fee=admin_fee,
        estimated_utilities=estimated_utilities,
        true_total_monthly_cost=true_total,
        currency=currency,
        deposit=deposit_float,
        cost_notes=f"Base: {base_rent:.0f} {currency}, Admin: {admin_fee:.0f} {currency}, Utilities: {estimated_utilities:.0f} {currency}",
    )
    data["cost_breakdown"] = cost_breakdown

    # 8. Photo evidence
    if not data.get("photo_evidence"):
        if listing.photos:
            data["photo_evidence"] = f"Visual assessment of {len(listing.photos)} listing photos."
        else:
            data["photo_evidence"] = "No photos provided; evaluated solely on textual listing description."

    return MultimodalAnalysis.model_validate(data)


class GeminiAnalyzer:
    """
    Live Gemini Multimodal Analyzer.
    Sends prompt and photo parts to Gemini Flash and returns validated MultimodalAnalysis.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        model_name: Optional[str] = None,
        image_handler: Optional[ImageHandler] = None,
        rate_limiter: Optional[RateLimiter] = None,
    ) -> None:
        self.image_handler = image_handler or ImageHandler()
        self.client = GeminiClient(
            api_key=api_key,
            model=model_name,
            rate_limiter=rate_limiter,
        )

    def analyze_listing(self, listing: RentalListing) -> MultimodalAnalysis:
        """
        Executes multimodal analysis on the given listing using Gemini Flash.
        """
        prompt_text = build_listing_prompt(listing)
        image_parts = self.image_handler.prepare_genai_parts(listing.photos or [])

        # Build contents list
        contents: List[Any] = [prompt_text] + image_parts

        raw_result = self.client.generate_structured(
            contents=contents,
            response_schema=MultimodalAnalysis,
            temperature=0.2,
            system_instruction=SYSTEM_PROMPT,
        )

        return parse_gemini_analysis_response(raw_result, listing)

    def analyze_batch(self, listings: List[RentalListing]) -> List[MultimodalAnalysis]:
        """Processes a batch of listings sequentially within rate limits."""
        return [self.analyze_listing(listing) for listing in listings]
