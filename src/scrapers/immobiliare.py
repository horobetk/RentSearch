"""
Immobiliare.it Scraper for Venezia / Mestre Rental Listings and Property Sales.
Parses listing cards and Next.js state with deal/property parameterization and graceful DataDome anti-bot fallback.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any, Dict, List, Optional
from bs4 import BeautifulSoup

from src.models.listing import RentalListing
from src.scrapers.base import BaseScraper

logger = logging.getLogger(__name__)

VENEZIA_MESTRE_COORDS: Dict[str, tuple[float, float]] = {
    "mestre": (45.4925, 12.2422),
    "mestre centro": (45.4938, 12.2412),
    "piazza ferretto": (45.4938, 12.2412),
    "stazione mestre": (45.4828, 12.2325),
    "marghera": (45.4740, 12.2180),
    "tessera": (45.5042, 12.3328),
    "favaro veneto": (45.5067, 12.2856),
    "favaro": (45.5067, 12.2856),
    "campalto": (45.4900, 12.2860),
    "carpenedo": (45.5020, 12.2470),
    "zelarino": (45.5050, 12.2030),
    "chirignago": (45.4940, 12.1980),
    "mogliano veneto": (45.5614, 12.2356),
    "mogliano": (45.5614, 12.2356),
    "preganziol": (45.6010, 12.2340),
    "quinto di treviso": (45.6470, 12.1640),
    "quinto": (45.6470, 12.1640),
    "treviso": (45.6669, 12.2430),
    "casier": (45.6430, 12.2970),
    "paese": (45.6730, 12.1630),
    "marcon": (45.5570, 12.2990),
    "spinea": (45.4960, 12.1590),
    "martellago": (45.5450, 12.1580),
    "quarto d'altino": (45.5760, 12.3710),
    "quarto d altino": (45.5760, 12.3710),
    "zero branco": (45.6003, 12.1642),
    "casale sul sile": (45.5990, 12.3240),
    "roncade": (45.6250, 12.3760),
    "silea": (45.6540, 12.2990),
    "carbonera": (45.6850, 12.2900),
    "villorba": (45.7360, 12.2380),
    "ponzano veneto": (45.7100, 12.2120),
    "istrana": (45.6800, 12.1000),
    "morgano": (45.6350, 12.0880),
    "scorze": (45.5730, 12.1090),
    "noale": (45.5500, 12.0710),
    "mirano": (45.4930, 12.1100),
    "mira": (45.4370, 12.1320),
    "dolo": (45.4250, 12.0770),
    "salzano": (45.5330, 12.1160),
    "santa maria di sala": (45.5080, 12.0370),
    "cavarzere": (45.1360, 12.0820),
    "annone veneto": (45.8030, 12.6870),
    "chioggia": (45.2200, 12.2790),
    "jesolo": (45.5330, 12.6440),
    "san dona": (45.6330, 12.5640),
    "portogruaro": (45.7760, 12.8380),
    "conegliano": (45.8870, 12.2970),
    "castelfranco": (45.6710, 11.9270),
    "montebelluna": (45.7760, 12.0440),
    "oderzo": (45.7810, 12.4930),
    "meolo": (45.6200, 12.4560),
    "musile": (45.6170, 12.5640),
    "cannaregio": (45.4450, 12.3280),
    "san marco": (45.4340, 12.3380),
    "dorsoduro": (45.4310, 12.3250),
    "castello": (45.4360, 12.3550),
    "santa croce": (45.4390, 12.3200),
    "san polo": (45.4370, 12.3300),
    "giudecca": (45.4260, 12.3320),
    "lido": (45.4150, 12.3680),
}

VENEZIA_DEFAULT_CENTER = (45.441900, 12.319700)
MESTRE_DEFAULT_CENTER = (45.492500, 12.242200)


class ImmobiliareScraper(BaseScraper):
    """Live web scraper for Immobiliare.it Venezia/Mestre rentals and sales."""

    def __init__(self, timeout: int = 15, fallback_enabled: bool = False, session=None) -> None:
        super().__init__(
            name="immobiliare",
            country="Italy",
            city="Venezia",
            timeout=timeout,
            fallback_enabled=fallback_enabled,
            session=session,
        )
        self.search_url = self.build_url(deal_type="rent", property_type="apartment")

    def build_url(
        self,
        deal_type: str = "rent",
        property_type: str = "apartment",
        location_slug: str = "venezia",
        max_price: Optional[float] = None,
    ) -> str:
        """
        Builds search URL for Immobiliare.it parameterized by deal_type, property_type,
        location_slug ('venezia' or 'treviso-provincia'), and optional max_price.
        """
        deal_part = "vendita-case" if (deal_type or "").lower() == "buy" else "affitto-case"
        prop_param = "&tipoProprieta=case" if (property_type or "").lower() == "house" else ""
        price_param = f"&prezzoMassimo={int(max_price)}" if max_price and max_price > 0 else ""
        return f"https://www.immobiliare.it/{deal_part}/{location_slug}/?criterio=rilevanza{prop_param}{price_param}"

    def _scrape_live(
        self,
        limit: int = 10,
        deal_type: str = "rent",
        property_type: str = "apartment",
        city: Optional[str] = None,
        max_price: Optional[float] = None,
    ) -> List[RentalListing]:
        """Scrape live listings from Immobiliare.it (supports Treviso-Mestre airport corridor)."""
        c_norm = (city or "").strip().lower()
        if c_norm in ("treviso_mestre", "treviso"):
            targets = [("venezia", "Venezia"), ("treviso-provincia", "Treviso")]
        else:
            targets = [("venezia", "Venezia")]

        all_listings: List[RentalListing] = []
        per_target = max(1, (limit + len(targets) - 1) // len(targets))
        for slug, fallback_city in targets:
            if len(all_listings) >= limit:
                break
            url = self.build_url(
                deal_type=deal_type,
                property_type=property_type,
                location_slug=slug,
                max_price=max_price,
            )
            response = self._request(url)
            batch = self._parse_next_data(
                response.text, per_target, deal_type=deal_type, property_type=property_type, default_city=fallback_city
            )
            if not batch:
                batch = self._parse_html(
                    response.text, per_target, deal_type=deal_type, property_type=property_type, default_city=fallback_city
                )
            all_listings.extend(batch)
        return all_listings[:limit]

    def _parse_next_data(
        self,
        html: str,
        limit: int,
        deal_type: str = "rent",
        property_type: str = "apartment",
        default_city: str = "Venezia",
    ) -> List[RentalListing]:
        """Extract listings from __NEXT_DATA__ JSON script tag if available."""
        clean_deal = "buy" if (deal_type or "").lower() == "buy" else "rent"
        clean_prop = "house" if (property_type or "").lower() == "house" else "apartment"

        soup = BeautifulSoup(html, "html.parser")
        script_tag = soup.find("script", id="__NEXT_DATA__")
        if not script_tag or not script_tag.string:
            return []

        try:
            data = json.loads(script_tag.string)
            props = data.get("props", {}).get("pageProps", {})
            results = props.get("results", []) or props.get("dehydratedState", {}).get("queries", [{}])[0].get("state", {}).get("data", {}).get("results", [])
        except Exception:
            return []

        listings: List[RentalListing] = []
        for item in results:
            if len(listings) >= limit:
                break
            try:
                real_estate = item.get("realEstate", item)
                ad_id = str(real_estate.get("id"))
                price_eur = float(real_estate.get("price", {}).get("price", 0))
                if price_eur <= 0:
                    continue

                title = real_estate.get("title") or "Immobile a Venezia"
                properties = real_estate.get("properties", [{}])[0]
                area = float(properties.get("surfaceValue", 50))
                rooms = int(properties.get("rooms", 2) or 2)
                location = properties.get("location", {})
                lat = location.get("latitude")
                lon = location.get("longitude")
                loc_city = str(
                    location.get("city")
                    or location.get("province")
                    or default_city
                ).strip() or default_city

                coords = (float(lat), float(lon)) if (lat and lon) else VENEZIA_MESTRE_COORDS.get(loc_city.lower(), VENEZIA_DEFAULT_CENTER)

                url = f"https://www.immobiliare.it/annunci/{ad_id}/"

                listing = RentalListing(
                    id=f"immobiliare_{ad_id}",
                    source="immobiliare",
                    country="Italy",
                    city=loc_city,
                    title=title,
                    url=url,
                    price_pln=None,
                    price_eur=price_eur,
                    admin_fee=None,
                    area_sqm=area,
                    rooms=rooms,
                    latitude=coords[0],
                    longitude=coords[1],
                    description=title,
                    photos=[],
                    deal_type=clean_deal,
                    property_type=clean_prop,
                )
                listings.append(listing)
            except Exception:
                pass

        return listings

    def _parse_html(
        self,
        html: str,
        limit: int,
        deal_type: str = "rent",
        property_type: str = "apartment",
        default_city: str = "Venezia",
    ) -> List[RentalListing]:
        """Parse HTML cards from Immobiliare search results."""
        clean_deal = "buy" if (deal_type or "").lower() == "buy" else "rent"
        clean_prop = "house" if (property_type or "").lower() == "house" else "apartment"

        soup = BeautifulSoup(html, "html.parser")
        cards = (
            soup.select("div.in-reListCard")
            or soup.select("article.nd-mediaObject")
            or soup.select('div[class*="in-reListCard"]')
            or soup.select("article")
        )

        listings: List[RentalListing] = []
        for idx, card in enumerate(cards):
            if len(listings) >= limit:
                break
            try:
                link_elem = card.select_one("a.in-reListCard__title") or card.select_one('a[href*="/annunci/"]') or card.find("a", href=True)
                if not link_elem:
                    continue
                href = link_elem["href"]
                url = href if href.startswith("http") else f"https://www.immobiliare.it{href}"

                id_match = re.search(r"/annunci/(\d+)", url)
                ad_id = id_match.group(1) if id_match else hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]

                title = link_elem.get_text(strip=True) or "Immobile a Venezia"

                # Price parsing (e.g. "€ 850", "€ 850,00" or "€ 1.200")
                price_elem = card.select_one("li.in-reListCard__item--main") or card.find(string=re.compile(r"€"))
                price_text = price_elem.get_text(strip=True) if hasattr(price_elem, "get_text") else str(price_elem or "")
                price_match = re.search(r"€\s*([\d\.]+)(?:,\d{1,2})?", price_text.replace("\xa0", " "))
                if not price_match:
                    continue
                price_str = price_match.group(1).replace(".", "")
                price_eur = float(price_str)

                # Surface area parsing
                area = 50.0
                card_text = card.get_text()
                area_match = re.search(r"(\d+)\s*m²", card_text)
                if area_match:
                    area = float(area_match.group(1))

                # Rooms parsing
                rooms = 2
                rooms_match = re.search(r"(\d+)\s*locali", card_text.lower())
                if rooms_match:
                    rooms = int(rooms_match.group(1))

                # Location coordinate matching
                coords = VENEZIA_MESTRE_COORDS.get(default_city.lower(), VENEZIA_DEFAULT_CENTER)
                matched_city = default_city
                card_lower = card_text.lower()
                for district, dist_coords in VENEZIA_MESTRE_COORDS.items():
                    if district in card_lower:
                        coords = dist_coords
                        matched_city = district.title()
                        break

                img_elem = card.find("img")
                photos = [img_elem["src"]] if img_elem and img_elem.get("src") else []

                listing = RentalListing(
                    id=f"immobiliare_{ad_id}",
                    source="immobiliare",
                    country="Italy",
                    city=matched_city,
                    title=title,
                    url=url,
                    price_pln=None,
                    price_eur=price_eur,
                    admin_fee=None,
                    area_sqm=area,
                    rooms=rooms,
                    latitude=coords[0],
                    longitude=coords[1],
                    description=f"{title}. {card_text[:150]}",
                    photos=photos,
                    deal_type=clean_deal,
                    property_type=clean_prop,
                )
                listings.append(listing)
            except Exception as exc:
                logger.debug("[immobiliare] Error parsing card %d: %s", idx, exc)

        return listings
