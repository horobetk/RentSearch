"""
Idealista Scraper for Venezia / Mestre Rental Listings and Property Sales.
Parses listing cards with deal/property parameterization and graceful DataDome anti-bot fallback.
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import List, Optional
from bs4 import BeautifulSoup

from src.models.listing import RentalListing
from src.scrapers.base import BaseScraper
from src.scrapers.immobiliare import VENEZIA_MESTRE_COORDS, VENEZIA_DEFAULT_CENTER

logger = logging.getLogger(__name__)


class IdealistaScraper(BaseScraper):
    """Live web scraper for Idealista.it Venezia/Mestre rentals and property sales."""

    def __init__(self, timeout: int = 15, fallback_enabled: bool = False, session=None) -> None:
        super().__init__(
            name="idealista",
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
        location_slug: str = "venezia-venezia",
        max_price: Optional[float] = None,
    ) -> str:
        """
        Builds search URL for Idealista.it parameterized by deal_type, property_type,
        location_slug ('venezia-venezia', 'venezia-provincia', 'treviso-provincia'), and optional max_price.
        """
        deal_part = "vendita-case" if (deal_type or "").lower() == "buy" else "affitto-case"
        prop_suffix = "case-indipendenti/" if (property_type or "").lower() == "house" else ""
        price_suffix = f"con-prezzo_{int(max_price)}/" if max_price and max_price > 0 else ""
        return f"https://www.idealista.it/{deal_part}/{location_slug}/{prop_suffix}{price_suffix}"

    def _scrape_live(
        self,
        limit: int = 10,
        deal_type: str = "rent",
        property_type: str = "apartment",
        city: Optional[str] = None,
        max_price: Optional[float] = None,
    ) -> List[RentalListing]:
        """Scrape live listings from Idealista.it (supports Treviso-Mestre airport corridor)."""
        c_norm = (city or "").strip().lower()
        if c_norm in ("treviso_mestre", "treviso"):
            targets = [("venezia-provincia", "Venezia"), ("treviso-provincia", "Treviso")]
        else:
            targets = [("venezia-venezia", "Venezia")]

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
            batch = self._parse_html(
                response.text, per_target, deal_type=deal_type, property_type=property_type, default_city=fallback_city
            )
            all_listings.extend(batch)
        return all_listings[:limit]

    def _parse_html(
        self,
        html: str,
        limit: int,
        deal_type: str = "rent",
        property_type: str = "apartment",
        default_city: str = "Venezia",
    ) -> List[RentalListing]:
        """Parse HTML cards from Idealista search results."""
        clean_deal = "buy" if (deal_type or "").lower() == "buy" else "rent"
        clean_prop = "house" if (property_type or "").lower() == "house" else "apartment"

        soup = BeautifulSoup(html, "html.parser")
        cards = (
            soup.select("article.item")
            or soup.select('div[class*="item-info-container"]')
            or soup.select("article")
        )

        listings: List[RentalListing] = []
        for idx, card in enumerate(cards):
            if len(listings) >= limit:
                break
            try:
                ad_id = card.get("data-adid")
                link_elem = card.select_one("a.item-link") or card.find("a", href=True)
                if not link_elem:
                    continue
                href = link_elem["href"]
                url = href if href.startswith("http") else f"https://www.idealista.it{href}"

                if not ad_id:
                    id_match = re.search(r"/immobile/(\d+)", url) or re.search(r"/(\d+)/", url)
                    ad_id = id_match.group(1) if id_match else hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]

                title = link_elem.get_text(strip=True) or "Immobile in affitto a Venezia"

                # Price parsing: e.g. "950 €/mese", "850,00 €" or "1.200 €"
                price_elem = card.select_one("span.item-price") or card.find(string=re.compile(r"€"))
                price_text = price_elem.get_text(strip=True) if hasattr(price_elem, "get_text") else str(price_elem or "")
                price_match = re.search(r"([\d\.]+)(?:,\d{1,2})?\s*€", price_text.replace("\xa0", " "))
                if not price_match:
                    continue
                price_str = price_match.group(1).replace(".", "")
                price_eur = float(price_str)

                # Area & Rooms extraction from details
                card_text = card.get_text()
                area = 55.0
                area_match = re.search(r"(\d+)\s*m²", card_text)
                if area_match:
                    area = float(area_match.group(1))

                rooms = 2
                rooms_match = re.search(r"(\d+)\s*loc", card_text.lower())
                if rooms_match:
                    rooms = int(rooms_match.group(1))

                # Coordinates from district match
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
                    id=f"idealista_{ad_id}",
                    source="idealista",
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
                logger.debug("[idealista] Error parsing card %d: %s", idx, exc)

        return listings
