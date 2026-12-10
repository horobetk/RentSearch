"""
Deterministic offline mock AI analyzer for RentSearch.
Provides rule-based and regex-driven MultimodalAnalysis for Polish (Warsaw)
and Italian (Venezia/Mestre) listings without external API calls or network dependencies.
"""

from __future__ import annotations

import re
from typing import List, Optional

from src.models.listing import (
    CostBreakdown,
    MultimodalAnalysis,
    PetPolicy,
    RentalListing,
    RenovationGrade,
)


class MockAIAnalyzer:
    """
    Deterministic rule-based mock analyzer matching MultimodalAnalysis schema.
    100% reproducible, zero external I/O, zero flakes.
    """

    def analyze_listing(self, listing: RentalListing) -> MultimodalAnalysis:
        country_norm = (listing.country or "").strip().lower()
        is_poland = country_norm in ("poland", "polska", "pl")
        is_buy = str(getattr(listing, "deal_type", "rent") or "rent").strip().lower() == "buy"
        text = f"{listing.title or ''} {listing.description or ''}"

        base_rent = max(0.0, float(listing.effective_price))

        # 1. Admin fee extraction
        admin_fee = self._extract_admin_fee(text, listing, is_poland, is_buy=is_buy)

        # 2. Estimated utilities extraction
        utilities = self._extract_utilities(text, listing, is_poland, is_buy=is_buy)

        # 3. Security deposit extraction
        deposit = None if is_buy else self._extract_deposit(text, base_rent, is_poland)

        # 4. True total cost (purchase price for BUY; all-in monthly cost for RENT)
        true_total_monthly_cost = round(base_rent + admin_fee + utilities, 2)

        # 5. Pet policy detection
        pet_policy = self._detect_pet_policy(text, is_poland)

        # 6. Red flags & legal restrictions detection
        red_flags = self._detect_red_flags(text, base_rent, deposit, pet_policy, is_poland, is_buy=is_buy)

        # 7. Renovation grade evaluation
        renovation_grade = self._evaluate_renovation_grade(text, is_poland)

        # 8. Suitability score calculation (0 - 100)
        suitability_score = self._compute_suitability_score(
            base_rent=base_rent,
            area_sqm=listing.area_sqm,
            is_poland=is_poland,
            renovation_grade=renovation_grade,
            pet_policy=pet_policy,
            red_flags=red_flags,
            admin_fee=admin_fee,
            utilities=utilities,
            is_buy=is_buy,
        )

        # 9. Lease / deal terms string
        lease_terms = self._extract_lease_terms(text, deposit, listing.currency, is_poland, is_buy=is_buy)

        # 10. Summary construction
        summary = self._build_summary(
            city=listing.city,
            rooms=listing.rooms,
            area_sqm=listing.area_sqm,
            renovation_grade=renovation_grade,
            true_cost=true_total_monthly_cost,
            currency=listing.currency,
            pet_policy=pet_policy,
            red_flags=red_flags,
            is_buy=is_buy,
        )

        # 11. Photo evidence
        photo_evidence = self._build_photo_evidence(listing.photos, renovation_grade)

        # 12. Detailed cost breakdown submodel
        cost_breakdown = CostBreakdown(
            base_rent=base_rent,
            admin_fee=admin_fee,
            estimated_utilities=utilities,
            true_total_monthly_cost=true_total_monthly_cost,
            currency=listing.currency,
            deposit=deposit,
            cost_notes=f"Base: {base_rent:.0f} {listing.currency}, Admin: {admin_fee:.0f} {listing.currency}, Utilities: {utilities:.0f} {listing.currency}",
        )

        return MultimodalAnalysis(
            base_rent=base_rent,
            admin_fee=admin_fee,
            estimated_utilities=utilities,
            true_total_monthly_cost=true_total_monthly_cost,
            renovation_grade=renovation_grade,
            pet_policy=pet_policy,
            lease_terms=lease_terms,
            red_flags=red_flags,
            suitability_score=suitability_score,
            summary=summary,
            cost_breakdown=cost_breakdown,
            photo_evidence=photo_evidence,
        )

    def analyze_batch(self, listings: List[RentalListing]) -> List[MultimodalAnalysis]:
        return [self.analyze_listing(l) for l in listings]

    # --- Private Helper Methods ---

    def _extract_admin_fee(self, text: str, listing: RentalListing, is_poland: bool, is_buy: bool = False) -> float:
        if is_buy:
            if listing.admin_fee is not None and listing.admin_fee > 0:
                return float(listing.admin_fee)
            return 0.0
        if is_poland:
            patterns = [
                r"(?:czynsz\s+(?:administracyjny|do\s+sp[oó]łdzielni|dodatkow[yo])|opłaty\s+administracyjne)[:\s]+(\d+(?:[.,]\d+)?)\s*(?:zł|pln)",
                r"\+\s*(?:czynsz\s+administracyjny|czynsz\s+do\s+sp[oó]łdzielni|czynsz)\s*(\d+(?:[.,]\d+)?)\s*(?:zł|pln)",
                r"(\d+(?:[.,]\d+)?)\s*(?:zł|pln)\s*(?:czynszu\s+administracyjnego|opłat\s+administracyjnych)",
            ]
            for pat in patterns:
                m = re.search(pat, text, re.IGNORECASE)
                if m:
                    return float(m.group(1).replace(",", "."))
            if listing.admin_fee is not None and listing.admin_fee > 0:
                return float(listing.admin_fee)
            # Default fallback for Warsaw
            area = listing.area_sqm if listing.area_sqm and listing.area_sqm > 0 else 45.0
            return round(max(300.0, area * 14.0), 1)
        else:
            patterns = [
                r"(?:spese\s+condominiali|condominio)[:\s]+(?:circa\s+)?(\d+(?:[.,]\d+)?)\s*(?:€|euro)",
                r"\+\s*(\d+(?:[.,]\d+)?)\s*(?:€|euro)\s*(?:di\s+)?spese\s+condominiali",
                r"(\d+(?:[.,]\d+)?)\s*(?:€|euro)\s*(?:al\s+mese\s+)?(?:di\s+)?spese\s+condominiali",
            ]
            for pat in patterns:
                m = re.search(pat, text, re.IGNORECASE)
                if m:
                    return float(m.group(1).replace(",", "."))
            if listing.admin_fee is not None and listing.admin_fee > 0:
                return float(listing.admin_fee)
            # Default fallback for Italy
            area = listing.area_sqm if listing.area_sqm and listing.area_sqm > 0 else 55.0
            return round(max(50.0, area * 1.5), 1)

    def _extract_utilities(self, text: str, listing: RentalListing, is_poland: bool, is_buy: bool = False) -> float:
        if is_buy:
            return 0.0
        if is_poland:
            patterns = [
                r"(?:media|prąd|gaz|zaliczka\s+na\s+(?:media|prąd)|prąd\s+wg\s+zużycia|opłaty\s+licznikowe)[^0-9\n\r]{0,60}(?:ok\.?|circa|około)?\s*(\d+(?:[.,]\d+)?)\s*(?:zł|pln)",
                r"(\d+(?:[.,]\d+)?)\s*(?:zł|pln)\s*(?:za\s+media|na\s+media|za\s+prąd|zaliczki\s+na\s+prąd)",
            ]
            for pat in patterns:
                m = re.search(pat, text, re.IGNORECASE)
                if m:
                    return float(m.group(1).replace(",", "."))
            rooms = listing.rooms if listing.rooms and listing.rooms > 0 else 1
            return round(120.0 + max(0, rooms - 1) * 40.0, 1)
        else:
            patterns = [
                r"(?:utenze|luce(?:\s+e\s+gas)?|gas|bollette|spese\s+utenze)[^0-9\n\r]{0,60}(?:stimate\s+a\s+)?(?:circa|około)?\s*(\d+(?:[.,]\d+)?)\s*(?:€|euro)",
                r"(\d+(?:[.,]\d+)?)\s*(?:€|euro)\s*(?:al\s+mese\s+)?(?:per\s+le\s+utenze|di\s+utenze|per\s+utenze|escluse)",
            ]
            for pat in patterns:
                m = re.search(pat, text, re.IGNORECASE)
                if m:
                    return float(m.group(1).replace(",", "."))
            rooms = listing.rooms if listing.rooms and listing.rooms > 0 else 1
            return round(60.0 + max(0, rooms - 1) * 20.0, 1)

    def _extract_deposit(self, text: str, base_rent: float, is_poland: bool) -> Optional[float]:
        if is_poland:
            patterns = [
                r"(?:kaucja(?:\s+zwrotna)?(?:\s+w\s+wysokości)?|depozyt)[^0-9\n\r]{0,30}(\d+(?:[.,]\d+)?)\s*(?:zł|pln)",
                r"kaucja[:\s]+(\d+(?:[.,]\d+)?)",
            ]
            for pat in patterns:
                m = re.search(pat, text, re.IGNORECASE)
                if m:
                    return float(m.group(1).replace(",", "."))
            return round(base_rent, 1) if base_rent > 0 else None
        else:
            m_months = re.search(r"(?:cauzione|deposito\s+cauzionale)[^0-9\n\r]{0,30}(\d+)\s+mensilit[aà]", text, re.IGNORECASE)
            if m_months:
                return round(float(m_months.group(1)) * base_rent, 1)
            m_eur = re.search(r"(?:cauzione|deposito\s+cauzionale)[^0-9\n\r]{0,30}(\d+(?:[.,]\d+)?)\s*(?:€|euro)", text, re.IGNORECASE)
            if m_eur:
                return float(m_eur.group(1).replace(",", "."))
            return round(base_rent * 2.0, 1) if base_rent > 0 else None

    def _detect_pet_policy(self, text: str, is_poland: bool) -> str:
        if is_poland:
            if re.search(r"(?:zakaz\s+trzymania\s+zwierząt|zakaz\s+zwierząt|bez\s+zwierząt|zwierzęta\s+(?:nie\s+są\s+akceptowane|niedozwolone|wykluczone)|nie\s+akceptujemy\s+zwierząt)", text, re.IGNORECASE):
                return PetPolicy.FORBIDDEN.value
            if re.search(r"(?:zwierzęta\s*(?::\s*)?(?:do\s+uzgodnienia|po\s+uzgodnieniu|na\s+zapytanie)|małe\s+(?:psy|koty|zwierzęta)\s+po\s+uzgodnieniu)", text, re.IGNORECASE):
                return PetPolicy.NEGOTIABLE.value
            if re.search(r"(?:zwierzęta\s+(?:są\s+)?akceptowane|zwierzęta\s+mile\s+widziane|przyjazne\s+zwierzętom|akceptacja\s+zwierząt)", text, re.IGNORECASE):
                return PetPolicy.ALLOWED.value
        else:
            if re.search(r"(?:animali\s+non\s+ammessi|no\s+animali|vietati\s+animali|non\s+sono\s+ammessi\s+animali|divieto\s+animali)", text, re.IGNORECASE):
                return PetPolicy.FORBIDDEN.value
            if re.search(r"(?:animali\s+ammessi\s+su\s+richiesta|previo\s+accordo|da\s+concordare)", text, re.IGNORECASE):
                return PetPolicy.NEGOTIABLE.value
            if re.search(r"(?:animali\s+(?:di\s+piccola\s+taglia\s+)?ammessi|animali\s+benvenuti|ammessi\s+animali|pet\s+friendly)", text, re.IGNORECASE):
                return PetPolicy.ALLOWED.value
        return PetPolicy.UNKNOWN.value

    def _detect_red_flags(
        self,
        text: str,
        base_rent: float,
        deposit: Optional[float],
        pet_policy: str,
        is_poland: bool,
        is_buy: bool = False,
    ) -> List[str]:
        flags: List[str] = []
        if is_buy:
            if re.search(r"\b(?:nuda\s+propriet[aà]|usufrutt[oi])\b", text, re.IGNORECASE):
                flags.append("Bare Ownership Only (Nuda proprietà)")
            if not re.search(r"\b(?:non\s+locat|libero\s+da\s+inquilin)", text, re.IGNORECASE):
                if re.search(r"\b(?:locat[oia]|a\s+reddito|con\s+inquilin[oi]|messo\s+a\s+reddito)\b", text, re.IGNORECASE):
                    flags.append("Occupied / Tenanted (Locato / A reddito)")
            if re.search(r"\b(?:ast[ae]|asta\s+giudiziaria|in\s+asta|tribunale|lotto\s+unico)\b", text, re.IGNORECASE):
                flags.append("Judicial Auction (Asta giudiziaria)")
            return flags
        if is_poland:
            if re.search(r"(?:najm[u]?\s+okazjonaln(?:y|ego)|oświadczeni[ae]\s+notarialn[ey]|wskazani(?:e|em)\s+innego\s+lokalu)", text, re.IGNORECASE):
                flags.append("Wymóg umowy najmu okazjonalnego (oświadczenie notarialne ze wskazaniem lokalu zastępczego)")
            if re.search(r"ubezpieczeni[ea]\s+oc\s+najemcy", text, re.IGNORECASE):
                flags.append("Wymóg dodatkowego ubezpieczenia OC najemcy")
            if deposit is not None and base_rent > 0 and deposit >= 2.0 * base_rent:
                flags.append(f"Wysoka kaucja ({deposit:.0f} PLN, >= dwukrotność czynszu)")
            if pet_policy == PetPolicy.FORBIDDEN.value:
                flags.append("Bezwzględny zakaz trzymania zwierząt w lokalu")
            if re.search(r"(?:dla\s+(?:osób\s+)?niepalących|zakaz\s+palenia)", text, re.IGNORECASE):
                flags.append("Rygorystyczny zakaz palenia w lokalu")
            if re.search(r"(?:nie\s+dla\s+studentów|brak\s+zgody\s+na\s+studentów|tylko\s+dla\s+pracujących)", text, re.IGNORECASE):
                flags.append("Wykluczenie studentów (wymóg statusu osoby pracującej)")
        else:
            if re.search(r"(?:contratto\s+transitorio|busta\s+paga\s+a\s+tempo\s+indeterminato|richieste\s+garanzie|garante)", text, re.IGNORECASE):
                flags.append("Vincolo contratto transitorio con obbligo busta paga tempo indeterminato o garante")
            if deposit is not None and base_rent > 0 and deposit >= 3.0 * base_rent:
                flags.append(f"Cauzione elevata ({deposit:.0f} EUR, >= 3 mensilità)")
            if pet_policy == PetPolicy.FORBIDDEN.value:
                flags.append("Divieto assoluto di tenere animali")
            if re.search(r"(?:solo\s+studenti|solo\s+lavoratori\s+trasfertisti|non\s+residenti)", text, re.IGNORECASE):
                flags.append("Locazione riservata esclusivamente a non residenti / studenti")
            if re.search(r"(?:solo\s+referenziati|richieste\s+referenze)", text, re.IGNORECASE):
                flags.append("Richieste referenze lavorative documentate")
        return flags

    def _evaluate_renovation_grade(self, text: str, is_poland: bool) -> str:
        if is_poland:
            if re.search(r"(?:do\s+(?:generalnego\s+)?remontu|stan\s+surowy|wymaga\s+remontu|do\s+rozbiórki)", text, re.IGNORECASE):
                return RenovationGrade.NEEDS_RENOVATION.value
            if re.search(r"(?:starsze\s+meble|do\s+odświeżenia|prl|boazeria|meblościanka|lata\s+90)", text, re.IGNORECASE):
                return RenovationGrade.DATED.value
            if re.search(r"(?:apartamentowiec|luksusow[yae]|standard\s+premium|wysoki[m]?\s+standard(?:zie)?|miele|dębowy\s+parkiet|ochrona\s+24/7|klimatyzacj[ae]|penthouse|recepcj[aą])", text, re.IGNORECASE):
                return RenovationGrade.LUXURY.value
            if re.search(r"(?:nowoczesn[yae]|nowy|nowe|nowa\s+inwestycja|po\s+(?:generalnym\s+)?remoncie|rok(?:u)?\s+202[0-9]|nowy\s+sprzęt|indukcyjn[ya])", text, re.IGNORECASE):
                return RenovationGrade.MODERN.value
        else:
            if re.search(r"(?:da\s+demolire|completamente\s+da\s+ristrutturare|da\s+ristrutturare|rudere|da\s+riattare|da\s+sistemare|grezzo|stato\s+originario|non\s+abitabile)", text, re.IGNORECASE):
                return RenovationGrade.NEEDS_RENOVATION.value
            if re.search(r"(?:da\s+rimodernare|da\s+riammodernare|anni\s+70|anni\s+60|anni\s+80|arredo\s+classico|da\s+rinfrescare)", text, re.IGNORECASE):
                return RenovationGrade.DATED.value
            if re.search(r"(?:lusso|lussuoso|signorile|finiture\s+di\s+pregio|travi\s+a\s+vista|piano\s+nobile|palazzo\s+storico|vista\s+canale|attico)", text, re.IGNORECASE):
                return RenovationGrade.LUXURY.value
            if re.search(r"(?:recentemente\s+ristrutturato|appena\s+ristrutturat[oa]|\bristrutturato\b|\bmoderno\b|pompa\s+di\s+calore|aria\s+condizionata|classe\s+a\b|chiavi\s+in\s+mano)", text, re.IGNORECASE):
                return RenovationGrade.MODERN.value
            if re.search(r"(?<!per\s)\bnuov[oa]\b", text, re.IGNORECASE):
                return RenovationGrade.MODERN.value
        return RenovationGrade.GOOD.value

    def _compute_suitability_score(
        self,
        base_rent: float,
        area_sqm: float,
        is_poland: bool,
        renovation_grade: str,
        pet_policy: str,
        red_flags: List[str],
        admin_fee: float = 0.0,
        utilities: float = 0.0,
        is_buy: bool = False,
    ) -> int:
        if is_buy:
            score = 72
            buy_grade_deltas = {
                RenovationGrade.LUXURY.value: 12,
                RenovationGrade.MODERN.value: 10,
                RenovationGrade.GOOD.value: 6,
                RenovationGrade.DATED.value: 0,
                RenovationGrade.NEEDS_RENOVATION.value: -2,
            }
            score += buy_grade_deltas.get(renovation_grade, 0)

            if area_sqm > 0 and base_rent > 0:
                rate = base_rent / area_sqm
                if is_poland:
                    if rate <= 11000.0:
                        score += 10
                    elif rate <= 15000.0:
                        score += 5
                    elif rate > 19000.0:
                        score -= 8
                else:
                    if rate <= 900.0:
                        score += 12
                    elif rate <= 1400.0:
                        score += 8
                    elif rate <= 2200.0:
                        score += 3
                    elif rate <= 3000.0:
                        score -= 4
                    else:
                        score -= 10

            for rf in red_flags:
                rf_l = rf.lower()
                if "nuda" in rf_l:
                    score -= 30
                elif "locato" in rf_l or "reddito" in rf_l:
                    score -= 25
                elif "asta" in rf_l:
                    score -= 4
                else:
                    score -= 6

            has_severe = any("nuda" in r.lower() or "locato" in r.lower() for r in red_flags)
            min_floor = 10 if has_severe else 40
            return max(min_floor, min(98, score))

        score = 70
        grade_deltas = {
            RenovationGrade.LUXURY.value: 15,
            RenovationGrade.MODERN.value: 10,
            RenovationGrade.GOOD.value: 5,
            RenovationGrade.DATED.value: -5,
            RenovationGrade.NEEDS_RENOVATION.value: -15,
        }
        score += grade_deltas.get(renovation_grade, 0)

        pet_deltas = {
            PetPolicy.ALLOWED.value: 5,
            PetPolicy.NEGOTIABLE.value: 0,
            PetPolicy.UNKNOWN.value: 0,
            PetPolicy.FORBIDDEN.value: -5,
        }
        score += pet_deltas.get(pet_policy, 0)

        # Transparency bonus
        if admin_fee > 0 and utilities > 0:
            score += 5

        # Red flags penalties
        score -= len(red_flags) * 6

        # Value for money
        if area_sqm > 0 and base_rent > 0:
            rate = base_rent / area_sqm
            if is_poland:
                if rate < 65.0:
                    score += 10
                elif rate <= 85.0:
                    score += 5
                elif rate <= 105.0:
                    score -= 5
                else:
                    score -= 12
            else:
                if rate < 14.0:
                    score += 10
                elif rate <= 18.0:
                    score += 5
                elif rate <= 24.0:
                    score -= 5
                else:
                    score -= 12

        return max(0, min(100, score))

    def _extract_lease_terms(self, text: str, deposit: Optional[float], currency: str, is_poland: bool, is_buy: bool = False) -> str:
        if is_buy:
            if re.search(r"\b(?:ast[ae]|asta\s+giudiziaria|tribunale)\b", text, re.IGNORECASE):
                return "Vendita (Asta giudiziaria)"
            if re.search(r"\b(?:libero\s+subito|libero\s+al\s+rogito)\b", text, re.IGNORECASE):
                return "Vendita — Libero al rogito"
            return "Sprzedaż (Własność)" if is_poland else "Vendita (Libero / Da verificare)"
        dep_str = f"kaucja: {deposit:.0f} {currency}" if deposit is not None else "kaucja standardowa"
        if is_poland:
            m = re.search(r"umowa\s+na\s+minimum\s+(\d+)\s+miesięcy", text, re.IGNORECASE)
            dur = f"Min. {m.group(1)} mies." if m else "Min. 12 mies."
            return f"Umowa standardowa ({dur}), {dep_str}"
        else:
            m = re.search(r"contratto\s+(?:concordato\s+)?(\d\+\d|\d+[-–]\d+\s+mesi)", text, re.IGNORECASE)
            dur = m.group(1) if m else "12-18 mesi"
            return f"Contratto {dur}, {dep_str}"

    def _build_summary(
        self,
        city: str,
        rooms: int,
        area_sqm: float,
        renovation_grade: str,
        true_cost: float,
        currency: str,
        pet_policy: str,
        red_flags: List[str],
        is_buy: bool = False,
    ) -> str:
        r = rooms if rooms and rooms > 0 else 1
        a = area_sqm if area_sqm and area_sqm > 0 else 0.0
        c = city or "Unknown"
        if is_buy:
            flags_text = f"Примечания: {'; '.join(red_flags)}." if red_flags else "Без обременений Locato/Nuda."
            return (
                f"{c}: объект на продажу ({r} комн., {a:.0f} m²), состояние: {renovation_grade}. "
                f"Цена объекта: {true_cost:,.0f} {currency}. {flags_text}"
            )
        flags_text = f"Uwagi: {'; '.join(red_flags)}." if red_flags else "Brak istotnych obostrzeń."
        return (
            f"{c}: lokal {r}-pokojowy ({a:.1f} m²), standard {renovation_grade}. "
            f"Szacowany całkowity koszt miesięczny: {true_cost:.0f} {currency}. "
            f"Zwierzęta: {pet_policy}. {flags_text}"
        )

    def _build_photo_evidence(self, photos: List[str], renovation_grade: str) -> str:
        if photos:
            return f"Wizualna weryfikacja na podstawie {len(photos)} zdjęć: stan wykończenia zgodny ze standardem {renovation_grade}."
        return "Brak załączonych zdjęć w ofercie; standard oszacowany wyłącznie na podstawie parametrów i opisu oferty."
