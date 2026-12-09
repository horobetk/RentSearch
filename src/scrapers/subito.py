"""
Subito.it Scraper for Venezia / Mestre Rental Listings and Property Sales.
Parses Next.js __NEXT_DATA__ state and HTML cards with EUR prices,
coordinates (Venezia Centro, Mestre, Marghera), deal/property parameterization, and high-resolution photos.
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
from src.scrapers.immobiliare import (
    VENEZIA_MESTRE_COORDS,
    VENEZIA_DEFAULT_CENTER,
    MESTRE_DEFAULT_CENTER,
)

logger = logging.getLogger(__name__)


class SubitoScraper(BaseScraper):
    """Live web scraper for Subito.it Venezia & Mestre rentals and property sales."""

    def __init__(self, timeout: int = 15, fallback_enabled: bool = False, session=None) -> None:
        super().__init__(
            name="subito",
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
        location_path: str = "venezia/venezia",
        max_price: Optional[float] = None,
    ) -> str:
        """
        Builds search URL for Subito.it parameterized by deal_type, property_type,
        location_path ('venezia/venezia', 'venezia', 'treviso'), and optional max_price.
        """
        deal_part = "vendita" if (deal_type or "").lower() == "buy" else "affitto"
        prop_part = "case" if (property_type or "").lower() == "house" else "appartamenti"
        price_q = f"?pe={int(max_price)}" if max_price and max_price > 0 else ""
        return f"https://www.subito.it/annunci-veneto/{deal_part}/{prop_part}/{location_path}/{price_q}"

    def _scrape_live(
        self,
        limit: int = 10,
        deal_type: str = "rent",
        property_type: str = "apartment",
        city: Optional[str] = None,
        max_price: Optional[float] = None,
    ) -> List[RentalListing]:
        """Scrape live listings from Subito.it (supports Treviso-Mestre airport corridor)."""
        c_norm = (city or "").strip().lower()
        if c_norm in ("treviso_mestre", "treviso"):
            targets = [("venezia", "Venezia"), ("treviso", "Treviso")]
        else:
            targets = [("venezia/venezia", "Venezia")]

        all_listings: List[RentalListing] = []
        per_target = max(1, (limit + len(targets) - 1) // len(targets))
        for loc_path, fallback_city in targets:
            if len(all_listings) >= limit:
                break
            url = self.build_url(
                deal_type=deal_type,
                property_type=property_type,
                location_path=loc_path,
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
        """Extract listings from __NEXT_DATA__ JSON script tag."""
        clean_deal = "buy" if (deal_type or "").lower() == "buy" else "rent"
        clean_prop = "house" if (property_type or "").lower() == "house" else "apartment"

        soup = BeautifulSoup(html, "html.parser")
        next_tag = soup.find("script", id="__NEXT_DATA__")
        if not next_tag or not next_tag.string:
            return []

        try:
            data = json.loads(next_tag.string)
            items_state = (
                data.get("props", {}).get("pageProps", {}).get("initialState", {}).get("items", {})
            )
            orig_list = items_state.get("originalList", []) or items_state.get("galleryList", [])
            if not orig_list:
                return []
        except Exception as exc:
            logger.debug("[subito] Failed to parse __NEXT_DATA__: %s", exc)
            return []

        listings: List[RentalListing] = []
        for item in orig_list:
            if len(listings) >= limit:
                break
            try:
                urn = str(item.get("urn", ""))
                id_match = re.search(r":(\d+)$", urn) or re.search(
                    r"(\d+)\.htm", str(item.get("urls", {}).get("default", ""))
                )
                ad_id = id_match.group(1) if id_match else str(item.get("id", len(listings)))

                title = item.get("subject", "Immobile a Venezia")
                url = item.get("urls", {}).get("default") or f"https://www.subito.it/annunci/{ad_id}.htm"

                features = item.get("features", {})
                price_feat = features.get("/price", {})
                price_val: Optional[float] = None
                if price_feat and price_feat.get("values"):
                    try:
                        price_val = float(price_feat["values"][0].get("key", 0))
                    except (ValueError, TypeError):
                        pass

                if not price_val:
                    raw_p = item.get("price")
                    if raw_p:
                        try:
                            price_val = float(raw_p)
                        except (ValueError, TypeError):
                            pass

                if not price_val or price_val <= 0:
                    continue

                size_feat = features.get("/size", {})
                area_sqm = 50.0
                if size_feat and size_feat.get("values"):
                    try:
                        val = float(size_feat["values"][0].get("key", 50))
                        if val > 0:
                            area_sqm = val
                    except (ValueError, TypeError):
                        pass

                room_feat = features.get("/room", {})
                rooms = 2
                if room_feat and room_feat.get("values"):
                    try:
                        val = int(room_feat["values"][0].get("key", 2))
                        if val > 0:
                            rooms = val
                    except (ValueError, TypeError):
                        pass

                # Coordinates determination
                geo = item.get("geo", {})
                map_info = geo.get("map", {})
                lat = map_info.get("latitude")
                lon = map_info.get("longitude")

                town_val = str(geo.get("town", {}).get("value", "")).lower()
                title_lower = title.lower()

                if lat and lon:
                    coords = (float(lat), float(lon))
                elif "mestre" in town_val or "mestre" in title_lower:
                    coords = MESTRE_DEFAULT_CENTER
                elif "marghera" in town_val or "marghera" in title_lower:
                    coords = VENEZIA_MESTRE_COORDS.get("marghera", MESTRE_DEFAULT_CENTER)
                else:
                    matched = False
                    for dist, d_coords in VENEZIA_MESTRE_COORDS.items():
                        if dist in title_lower or dist in town_val:
                            coords = d_coords
                            matched = True
                            break
                    if not matched:
                        coords = VENEZIA_DEFAULT_CENTER

                # Images
                photos: List[str] = []
                for img in item.get("images", []):
                    cdn = img.get("cdnBaseUrl") or img.get("url")
                    if cdn:
                        if "rule=" not in cdn and "?" not in cdn:
                            photos.append(f"{cdn}?rule=gallery-desktop-2x-auto")
                        else:
                            photos.append(str(cdn))

                town_display = geo.get("town", {}).get("value", default_city) or default_city
                body_text = str(item.get("body") or "").strip()
                desc_str = f"{title}. {town_display}" + (f". {body_text[:1400]}" if body_text else "")
                listing = RentalListing(
                    id=f"subito_{ad_id}",
                    source="subito",
                    country="Italy",
                    city=default_city,
                    title=title,
                    url=url,
                    price_pln=None,
                    price_eur=price_val,
                    admin_fee=None,
                    area_sqm=area_sqm,
                    rooms=rooms,
                    latitude=coords[0],
                    longitude=coords[1],
                    description=desc_str,
                    photos=photos,
                    deal_type=clean_deal,
                    property_type=clean_prop,
                )
                listings.append(listing)
            except Exception as exc:
                logger.debug("[subito] Error parsing item: %s", exc)

        return listings

    def _parse_html(
        self,
        html: str,
        limit: int,
        deal_type: str = "rent",
        property_type: str = "apartment",
        default_city: str = "Venezia",
    ) -> List[RentalListing]:
        """Parse HTML cards from Subito search results (fallback parser)."""
        clean_deal = "buy" if (deal_type or "").lower() == "buy" else "rent"
        clean_prop = "house" if (property_type or "").lower() == "house" else "apartment"

        soup = BeautifulSoup(html, "html.parser")
        cards = (
            soup.select('div[class*="SmallCard-module_card"]')
            or soup.select('div[class*="items__item"]')
            or soup.select("article")
        )

        listings: List[RentalListing] = []
        for idx, card in enumerate(cards):
            if len(listings) >= limit:
                break
            try:
                link_elem = card.select_one('a[href*="/annunci/"]') or card.find("a", href=True)
                if not link_elem:
                    continue
                href = link_elem["href"]
                url = href if href.startswith("http") else f"https://www.subito.it{href}"

                id_match = re.search(r"(\d+)\.htm", url)
                ad_id = id_match.group(1) if id_match else hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]

                title_elem = card.select_one('h2, h3, [class*="title"]') or link_elem
                title = title_elem.get_text(strip=True) if title_elem else "Immobile a Venezia"

                price_elem = card.select_one('[class*="price"]') or card.find(string=re.compile(r"€"))
                price_text = (
                    price_elem.get_text(strip=True)
                    if hasattr(price_elem, "get_text")
                    else str(price_elem or "")
                )
                price_match = re.search(r"([\d\.]+)(?:,\d{1,2})?\s*€", price_text.replace("\xa0", " "))
                if not price_match:
                    continue
                price_eur = float(price_match.group(1).replace(".", ""))

                card_text = card.get_text()
                area = 50.0
                area_match = re.search(r"(\d+)\s*m[²q]", card_text)
                if area_match:
                    area = float(area_match.group(1))

                rooms = 2
                rooms_match = re.search(r"(\d+)\s*loc", card_text.lower())
                if rooms_match:
                    rooms = int(rooms_match.group(1))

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
                    id=f"subito_{ad_id}",
                    source="subito",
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
                    description=f"{title}. {card_text[:120]}",
                    photos=photos,
                    deal_type=clean_deal,
                    property_type=clean_prop,
                )
                listings.append(listing)
            except Exception as exc:
                logger.debug("[subito] Error parsing card %d: %s", idx, exc)

        return listings


__all__ = ["SubitoScraper"]
