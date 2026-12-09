"""
Landlord Outreach Message Generator for RentSearch.
Generates localized, polite viewing request templates for landlords
tailored to the property, city, country, and tenant profile.
"""

from __future__ import annotations

from typing import Any, Dict, Optional


# Default templates per language
DEFAULT_TEMPLATES = {
    "pl": (
        "Dzień dobry!\n\n"
        "Zauważyłem Państwa ogłoszenie dot. wynajmu lokalu: \"{title}\".\n"
        "Szukam mieszkania dla {people_desc} ({pets_desc}), termin wprowadzenia: {move_in_date}.\n"
        "Czy byłaby możliwość umówienia się na obejrzenie mieszkania w najbliższych dniach?\n\n"
        "Pozdrawiam serdecznie,\n"
        "{tenant_name}"
    ),
    "it": (
        "Buongiorno!\n\n"
        "Ho visto il Suo annuncio per l'affitto dell'immobile: \"{title}\".\n"
        "Siamo in cerca di un alloggio per {people_desc} ({pets_desc}) con ingresso previsto da {move_in_date}.\n"
        "Sarebbe possibile concordare una visita dell'immobile nei prossimi giorni?\n\n"
        "Cordiali saluti,\n"
        "{tenant_name}"
    ),
    "en": (
        "Hello!\n\n"
        "I saw your rental listing: \"{title}\".\n"
        "I am looking for an apartment for {people_desc} ({pets_desc}), with move-in planned around {move_in_date}.\n"
        "Would it be possible to arrange an in-person or virtual viewing in the coming days?\n\n"
        "Best regards,\n"
        "{tenant_name}"
    ),
}


class OutreachGenerator:
    """Generates localized landlord outreach messages with tenant personalizations."""

    def __init__(
        self,
        tenant_name: str = "Kirill",
        people_count: int = 1,
        has_pets: bool = False,
        move_in_date: str = "w najbliższym czasie / il prima possibile",
        custom_templates: Optional[Dict[str, str]] = None,
    ) -> None:
        self.tenant_name = tenant_name
        self.people_count = people_count
        self.has_pets = has_pets
        self.move_in_date = move_in_date
        self.templates = dict(DEFAULT_TEMPLATES)
        if custom_templates:
            self.templates.update(custom_templates)

    def _normalize_lang(self, country: str, city: Optional[str] = None) -> str:
        c = (country or "").strip().lower()
        if c in ("poland", "polska", "pl"):
            return "pl"
        if c in ("italy", "italia", "it"):
            return "it"
        ci = (city or "").strip().lower()
        if ci in ("warsaw", "warszawa", "krakow", "kraków", "wroclaw", "wrocław"):
            return "pl"
        if ci in ("venezia", "venice", "mestre", "milano", "milan", "roma", "rome"):
            return "it"
        return "en"

    def _get_people_desc(self, lang: str) -> str:
        if lang == "pl":
            return f"{self.people_count} osoby" if self.people_count > 1 else "1 osoby"
        elif lang == "it":
            return f"{self.people_count} persone" if self.people_count > 1 else "1 persona"
        return f"{self.people_count} people" if self.people_count > 1 else "1 person"

    def _get_pets_desc(self, lang: str) -> str:
        if lang == "pl":
            return "ze zwierzętami" if self.has_pets else "bez zwierząt"
        elif lang == "it":
            return "con animali domestici" if self.has_pets else "senza animali"
        return "with pets" if self.has_pets else "no pets"

    def generate_message(
        self,
        title: str,
        country: str,
        city: Optional[str] = None,
        custom_params: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        Generates a complete, ready-to-send outreach message for the listing landlord.
        """
        lang = self._normalize_lang(country, city)
        template = self.templates.get(lang, self.templates["en"])

        params = {
            "title": title or "Mieszkanie / Appartamento",
            "tenant_name": self.tenant_name,
            "people_desc": self._get_people_desc(lang),
            "pets_desc": self._get_pets_desc(lang),
            "move_in_date": self.move_in_date,
        }
        if custom_params:
            params.update(custom_params)

        try:
            return template.format(**params)
        except KeyError:
            # Fallback if unknown placeholder
            return template

