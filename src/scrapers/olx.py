"""
OLX Scraper for Warsaw Rental Listings and Property Sales.
Parses server-side rendered __PRERENDERED_STATE__ JSON payloads and HTML cards
with regex price/district extraction, deal/property parameterization, and graceful fallback.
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
from src.scrapers.otodom import WARSAW_DISTRICT_COORDS, WARSAW_DEFAULT_CENTER

logger = logging.getLogger(__name__)


class OlxScraper(BaseScraper):
    """Live web scraper for OLX Warsaw rentals and property sales."""

    def __init__(self, timeout: int = 15, fallback_enabled: bool = False, session=None) -> None:
        super().__init__(
            name="olx",
            country="Poland",
            city="Warsaw",
            timeout=timeout,
            fallback_enabled=fallback_enabled,
            session=session,
        )
        self.search_url = self.build_url(deal_type="rent", property_type="apartment")

    def build_url(self, deal_type: str = "rent", property_type: str = "apartment") -> str:
        """
        Builds search URL for OLX parameterized by deal_type and property_type.
        deal_type: 'rent' (/wynajem/) vs 'buy' (/sprzedaz/)
        property_type: 'apartment' (/mieszkania/) vs 'house' (/domy/)
        """
        deal_part = "sprzedaz" if (deal_type or "").lower() == "buy" else "wynajem"
        prop_part = "domy" if (property_type or "").lower() == "house" else "mieszkania"
        return f"https://www.olx.pl/nieruchomosci/{prop_part}/{deal_part}/warszawa/"

    def _scrape_live(
        self,
        limit: int = 10,
        deal_type: str = "rent",
        property_type: str = "apartment",
    ) -> List[RentalListing]:
        """Scrape live listings from OLX Warsaw using SSR state payload with HTML fallback."""
        url = self.build_url(deal_type=deal_type, property_type=property_type)
        response = self._request(url)
        listings = self._parse_prerendered_state(response.text, limit, deal_type=deal_type, property_type=property_type)
        if not listings:
            listings = self._parse_html(response.text, limit, deal_type=deal_type, property_type=property_type)
        return listings

    def _parse_prerendered_state(
        self,
        html: str,
        limit: int,
        deal_type: str = "rent",
        property_type: str = "apartment",
    ) -> List[RentalListing]:
        """
        Extract listings from window.__PRERENDERED_STATE__ embedded JSON script tag.
        OLX embeds server-side rendered state containing all search result ads.
        """
        clean_deal = "buy" if (deal_type or "").lower() == "buy" else "rent"
        clean_prop = "house" if (property_type or "").lower() == "house" else "apartment"

        soup = BeautifulSoup(html, "html.parser")
        for s in soup.find_all("script"):
            content = s.string or ""
            if "__PRERENDERED_STATE__" in content:
                idx = content.find("__PRERENDERED_STATE__")
                sub = content[idx:]
                eq_idx = sub.find("=")
                if eq_idx == -1:
                    continue
                rest = sub[eq_idx + 1:].strip()
                try:
                    decoded, _ = json.JSONDecoder().raw_decode(rest)
                    data = json.loads(decoded) if isinstance(decoded, str) else decoded
                    ads = (
                        data.get("listing", {}).get("listing", {}).get("ads", [])
                        or data.get("listing", {}).get("ads", [])
                    )
                    if not ads:
                        continue

                    listings: List[RentalListing] = []
                    for ad in ads:
                        if len(listings) >= limit:
                            break
                        ad_id = str(ad.get("id"))
                        title = ad.get("title", "Mieszkanie Warszawa")
                        url = ad.get("url") or f"https://www.olx.pl/d/oferta/{ad_id}"

                        # Price parsing
                        price_val = (
                            ad.get("price", {}).get("regularPrice", {}).get("value")
                            or ad.get("price", {}).get("value")
                        )
                        if not price_val:
                            continue

                        # Params: sqm, rooms
                        params: Dict[str, str] = {}
                        for p in ad.get("params", []):
                            if isinstance(p, dict):
                                k = p.get("key")
                                v = p.get("value")
                                if isinstance(v, dict):
                                    params[k] = str(v.get("key") or v.get("label") or "")
                                elif v is not None:
                                    params[k] = str(v)

                        # Area in sqm
                        area_raw = params.get("m", "45")
                        area_match = re.search(r"(\d+[\.,]?\d*)", str(area_raw))
                        area_sqm = float(area_match.group(1).replace(",", ".")) if area_match else 45.0

                        # Rooms
                        rooms_raw = str(params.get("rooms", "2"))
                        rooms = 1 if "kawalerka" in rooms_raw.lower() or "one" in rooms_raw.lower() else 2
                        m_rooms = re.search(r"(\d+)", rooms_raw)
                        if m_rooms:
                            rooms = int(m_rooms.group(1))

                        # District & Coordinates
                        loc = ad.get("location", {})
                        district = loc.get("districtName") or loc.get("cityName") or ""
                        coords = WARSAW_DEFAULT_CENTER
                        for d_name, d_coords in WARSAW_DISTRICT_COORDS.items():
                            if d_name.lower() in district.lower():
                                coords = d_coords
                                break

                        # Photos
                        raw_photos = ad.get("photos", [])
                        photos: List[str] = []
                        for ph in raw_photos:
                            if isinstance(ph, str):
                                photos.append(ph)
                            elif isinstance(ph, dict):
                                p_link = ph.get("link") or ph.get("url") or ph.get("large")
                                if p_link:
                                    photos.append(str(p_link))

                        listing = RentalListing(
                            id=f"olx_{ad_id}",
                            source="olx",
                            country="Poland",
                            city="Warsaw",
                            title=title,
                            url=url,
                            price_pln=float(price_val),
                            price_eur=None,
                            admin_fee=None,
                            area_sqm=area_sqm,
                            rooms=rooms,
                            latitude=coords[0],
                            longitude=coords[1],
                            description=f"{title}. {district}".strip(),
                            photos=photos,
                            deal_type=clean_deal,
                            property_type=clean_prop,
                        )
                        listings.append(listing)

                    if listings:
                        return listings
                except Exception as exc:
                    logger.debug("[olx] Failed to parse __PRERENDERED_STATE__: %s", exc)
        return []

    def _parse_html(
        self,
        html: str,
        limit: int,
        deal_type: str = "rent",
        property_type: str = "apartment",
    ) -> List[RentalListing]:
        """Parse HTML cards from OLX search results (fallback parser)."""
        clean_deal = "buy" if (deal_type or "").lower() == "buy" else "rent"
        clean_prop = "house" if (property_type or "").lower() == "house" else "apartment"

        soup = BeautifulSoup(html, "html.parser")
        cards = (
            soup.select('div[data-cy="l-card"]')
            or soup.select('div[data-testid="l-card"]')
            or soup.select('div[data-cy="ad-card-title"]')
        )

        listings: List[RentalListing] = []
        for idx, card in enumerate(cards):
            if len(listings) >= limit:
                break
            try:
                link_elem = card.select_one('a[href*="/d/oferta/"]') or card.find("a", href=True)
                if not link_elem:
                    continue
                href = link_elem["href"]
                url = href if href.startswith("http") else f"https://www.olx.pl{href}"

                id_match = re.search(r"-ID([a-zA-Z0-9]+)\.html", url) or re.search(r"/oferta/([a-zA-Z0-9\-]+)", url)
                ad_id = id_match.group(1) if id_match else hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]

                title_elem = card.find(["h4", "h6", "p"])
                title = title_elem.get_text(strip=True) if title_elem else "Mieszkanie Warszawa"

                price_elem = card.select_one('[data-testid="ad-price"]') or card.find(string=re.compile(r"zł"))
                if price_elem:
                    price_text = price_elem.get_text(strip=True) if hasattr(price_elem, "get_text") else str(price_elem)
                else:
                    price_text = ""

                price_match = re.search(r"([\d\s]+)\s*zł", price_text.replace("\xa0", " "))
                if not price_match:
                    continue
                price_pln = float(price_match.group(1).replace(" ", ""))

                # District extraction
                loc_elem = card.select_one('[data-testid="location-date"]')
                loc_text = loc_elem.get_text(strip=True) if loc_elem else ""
                coords = WARSAW_DEFAULT_CENTER
                for district, dist_coords in WARSAW_DISTRICT_COORDS.items():
                    if district.lower() in loc_text.lower():
                        coords = dist_coords
                        break

                img_elem = card.find("img")
                photos = [img_elem["src"]] if img_elem and img_elem.get("src") else []

                listing = RentalListing(
                    id=f"olx_{ad_id}",
                    source="olx",
                    country="Poland",
                    city="Warsaw",
                    title=title,
                    url=url,
                    price_pln=price_pln,
                    price_eur=None,
                    admin_fee=None,
                    area_sqm=45.0,
                    rooms=2,
                    latitude=coords[0],
                    longitude=coords[1],
                    description=f"{title}. {loc_text}",
                    photos=photos,
                    deal_type=clean_deal,
                    property_type=clean_prop,
                )
                listings.append(listing)
            except Exception as exc:
                logger.debug("[olx] Error parsing card %d: %s", idx, exc)

        return listings


# Export OLXScraper alias for compatibility
OLXScraper = OlxScraper

__all__ = ["OlxScraper", "OLXScraper"]
