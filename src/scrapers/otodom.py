"""
Otodom Scraper for Warsaw Rental Listings.
Extracts rental listings using Next.js __NEXT_DATA__ payload with HTML fallback.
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

WARSAW_DISTRICT_COORDS: Dict[str, tuple[float, float]] = {
    "Śródmieście": (52.2297, 21.0122),
    "srodmiescie": (52.2297, 21.0122),
    "Mokotów": (52.1939, 21.0315),
    "mokotow": (52.1939, 21.0315),
    "Wola": (52.2382, 20.9858),
    "wola": (52.2382, 20.9858),
    "Ochota": (52.2155, 20.9790),
    "ochota": (52.2155, 20.9790),
    "Żoliborz": (52.2685, 20.9794),
    "zoliborz": (52.2685, 20.9794),
    "Praga-Północ": (52.2530, 21.0360),
    "praga-polnoc": (52.2530, 21.0360),
    "Praga-Południe": (52.2345, 21.0850),
    "praga-poludnie": (52.2345, 21.0850),
    "Ursynów": (52.1484, 21.0475),
    "ursynow": (52.1484, 21.0475),
    "Bielany": (52.2825, 20.9325),
    "bielany": (52.2825, 20.9325),
    "Targówek": (52.2875, 21.0542),
    "targowek": (52.2875, 21.0542),
    "Bemowo": (52.2392, 20.9125),
    "bemowo": (52.2392, 20.9125),
    "Włochy": (52.1925, 20.9385),
    "wlochy": (52.1925, 20.9385),
    "Ursus": (52.1975, 20.8875),
    "ursus": (52.1975, 20.8875),
    "Wilanów": (52.1645, 21.0850),
    "wilanow": (52.1645, 21.0850),
    "Białołęka": (52.3250, 21.0150),
    "bialoleka": (52.3250, 21.0150),
    "Rembertów": (52.2580, 21.1650),
    "rembertow": (52.2580, 21.1650),
    "Wesoła": (52.2450, 21.2250),
    "wesola": (52.2450, 21.2250),
}

WARSAW_DEFAULT_CENTER = (52.231958, 21.006725)

ROOM_MAP = {
    "ONE": 1,
    "TWO": 2,
    "THREE": 3,
    "FOUR": 4,
    "FIVE": 5,
    "MORE": 6,
}


class OtodomScraper(BaseScraper):
    """Live web scraper for Otodom Warsaw rentals and sales."""

    def __init__(self, timeout: int = 15, fallback_enabled: bool = True, session=None) -> None:
        super().__init__(
            name="otodom",
            country="Poland",
            city="Warsaw",
            timeout=timeout,
            fallback_enabled=fallback_enabled,
            session=session,
        )
        self.search_url = self.build_url(deal_type="rent", property_type="apartment")

    def build_url(self, deal_type: str = "rent", property_type: str = "apartment") -> str:
        """
        Builds search URL for Otodom parameterized by deal_type and property_type.
        deal_type: 'rent' (/wynajem/) vs 'buy' (/sprzedaz/)
        property_type: 'apartment' (/mieszkanie/) vs 'house' (/dom/)
        """
        deal_segment = "sprzedaz" if (deal_type or "").lower() == "buy" else "wynajem"
        prop_segment = "dom" if (property_type or "").lower() == "house" else "mieszkanie"
        return f"https://www.otodom.pl/pl/wyniki/{deal_segment}/{prop_segment}/mazowieckie/warszawa/warszawa/warszawa"

    def _scrape_live(
        self,
        limit: int = 10,
        deal_type: str = "rent",
        property_type: str = "apartment",
    ) -> List[RentalListing]:
        """Scrape live listings from Otodom."""
        url = self.build_url(deal_type=deal_type, property_type=property_type)
        response = self._request(url)
        listings = self._parse_next_data(response.text, limit, deal_type=deal_type, property_type=property_type)
        if not listings:
            listings = self._parse_html_fallback(response.text, limit, deal_type=deal_type, property_type=property_type)
        return listings

    def _parse_next_data(
        self,
        html: str,
        limit: int,
        deal_type: str = "rent",
        property_type: str = "apartment",
    ) -> List[RentalListing]:
        """Extract listings from __NEXT_DATA__ JSON script tag."""
        soup = BeautifulSoup(html, "html.parser")
        script_tag = soup.find("script", id="__NEXT_DATA__")
        if not script_tag or not script_tag.string:
            return []

        try:
            data = json.loads(script_tag.string)
            props = data.get("props", {}).get("pageProps", {})
            search_ads = props.get("data", {}).get("searchAds", {})
            items = search_ads.get("items", [])
            if not items:
                items = props.get("searchAds", {}).get("items", [])
        except Exception as exc:
            logger.warning("[otodom] Failed to parse __NEXT_DATA__ JSON: %s", exc)
            return []

        clean_deal = "buy" if (deal_type or "").lower() == "buy" else "rent"
        clean_prop = "house" if (property_type or "").lower() == "house" else "apartment"

        listings: List[RentalListing] = []
        for item in items:
            if len(listings) >= limit:
                break
            try:
                ad_id = str(item.get("id"))
                slug = item.get("slug") or ""
                url = f"https://www.otodom.pl/pl/oferta/{slug}" if slug else f"https://www.otodom.pl/pl/oferta/{ad_id}"
                title = item.get("title") or "Mieszkanie w Warszawie"

                total_price_obj = item.get("totalPrice") or {}
                price_val = total_price_obj.get("value")
                if price_val is None:
                    continue
                price_pln = float(price_val)
                if price_pln <= 0:
                    continue

                rent_price_obj = item.get("rentPrice") or {}
                admin_fee = float(rent_price_obj.get("value")) if rent_price_obj.get("value") is not None else None

                area = float(item.get("areaInSquareMeters") or 40.0)
                rooms_raw = str(item.get("roomsNumber") or "TWO").upper()
                rooms = ROOM_MAP.get(rooms_raw, 2)
                if isinstance(item.get("roomsNumber"), int):
                    rooms = item.get("roomsNumber")

                # Extract coordinates
                loc_obj = item.get("location") or {}
                coords_obj = loc_obj.get("coordinates") or {}
                lat = coords_obj.get("latitude")
                lon = coords_obj.get("longitude")

                if lat is None or lon is None:
                    district = ""
                    locations = loc_obj.get("reverseGeocoding", {}).get("locations", [])
                    if locations and isinstance(locations, list):
                        district = locations[0].get("name", "")
                    coords = WARSAW_DISTRICT_COORDS.get(district, WARSAW_DISTRICT_COORDS.get(district.lower(), WARSAW_DEFAULT_CENTER))
                    lat, lon = coords

                photos: List[str] = []
                images = item.get("images") or []
                for img in images:
                    if isinstance(img, dict):
                        img_url = img.get("large") or img.get("medium") or img.get("small") or img.get("url") or img.get("src")
                        if img_url:
                            photos.append(str(img_url))
                    elif isinstance(img, str) and img.startswith("http"):
                        photos.append(img)

                listing = RentalListing(
                    id=f"otodom_{ad_id}",
                    source="otodom",
                    country="Poland",
                    city="Warsaw",
                    title=title,
                    url=url,
                    price_pln=price_pln,
                    price_eur=None,
                    admin_fee=admin_fee,
                    area_sqm=area,
                    rooms=rooms,
                    latitude=float(lat),
                    longitude=float(lon),
                    description=title,
                    photos=photos,
                    deal_type=clean_deal,
                    property_type=clean_prop,
                )
                listings.append(listing)
            except Exception as exc:
                logger.debug("[otodom] Error parsing item %s: %s", item.get("id"), exc)

        return listings

    def _parse_html_fallback(
        self,
        html: str,
        limit: int,
        deal_type: str = "rent",
        property_type: str = "apartment",
    ) -> List[RentalListing]:
        """Fallback HTML card parsing for Otodom."""
        soup = BeautifulSoup(html, "html.parser")
        cards = soup.select("article[data-cy='listing-item']") or soup.select("article")
        listings: List[RentalListing] = []

        clean_deal = "buy" if (deal_type or "").lower() == "buy" else "rent"
        clean_prop = "house" if (property_type or "").lower() == "house" else "apartment"

        for idx, card in enumerate(cards):
            if len(listings) >= limit:
                break
            try:
                title_elem = card.select_one("[data-cy='listing-item-title']") or card.find(["h2", "h3", "h4"])
                title = title_elem.get_text(strip=True) if title_elem else "Mieszkanie Warszawa"

                link_elem = card.select_one("a[href*='/pl/oferta/']") or card.find("a", href=True)
                href = link_elem["href"] if link_elem else f"/pl/oferta/card_{idx}"
                url = href if href.startswith("http") else f"https://www.otodom.pl{href}"
                id_match = re.search(r"-ID([a-zA-Z0-9]+)", url)
                fallback_id = id_match.group(1) if id_match else hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]

                price_elem = card.select_one("[data-cy='listing-item-price']")
                price_text = price_elem.get_text(strip=True) if price_elem else ""
                match = re.search(r"([\d\s]+)\s*zł", price_text.replace("\xa0", " "))
                if not match:
                    continue
                price_pln = float(match.group(1).replace(" ", ""))
                if price_pln <= 0:
                    continue

                card_photos: List[str] = []
                for img_el in card.select("img"):
                    src = img_el.get("src") or img_el.get("data-src") or ""
                    if isinstance(src, str) and src.startswith("http") and "placeholder" not in src.lower():
                        card_photos.append(src)

                listing = RentalListing(
                    id=f"otodom_{fallback_id}",
                    source="otodom",
                    country="Poland",
                    city="Warsaw",
                    title=title,
                    url=url,
                    price_pln=price_pln,
                    price_eur=None,
                    admin_fee=None,
                    area_sqm=40.0,
                    rooms=2,
                    latitude=WARSAW_DEFAULT_CENTER[0],
                    longitude=WARSAW_DEFAULT_CENTER[1],
                    description=title,
                    photos=card_photos[:8],
                    deal_type=clean_deal,
                    property_type=clean_prop,
                )
                listings.append(listing)
            except Exception as exc:
                logger.debug("[otodom] Error parsing fallback card %d: %s", idx, exc)

        return listings
