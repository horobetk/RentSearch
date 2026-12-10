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
import unicodedata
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


def _norm_place(text: str) -> str:
    s = unicodedata.normalize("NFKD", str(text or ""))
    s = s.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"\s+", " ", s.replace("'", " ").replace("-", " ")).strip()


_SORTED_VENETO_COORDS = sorted(
    [(_norm_place(k), v) for k, v in VENEZIA_MESTRE_COORDS.items()],
    key=lambda kv: len(kv[0]),
    reverse=True,
)


def _is_non_residential_or_land(title: str, body: str, url: str, clean_prop: str) -> bool:
    """
    Return True when a Subito listing is bare land, an empty building plot,
    a shed/garage/commercial unit, or located in a foreign country outside Italy.
    """
    t = re.sub(r"\s+", " ", str(title or "").lower()).strip()
    b = re.sub(r"\s+", " ", str(body or "").lower()).strip()
    u = str(url or "").lower()

    # 1. Foreign-country ads mistakenly posted under Veneto
    if re.search(
        r"\bin\s+(?:romania|albania|bulgaria|moldavia|ucraina|croazia|grecia|spagna|francia|germania)\b",
        t,
    ):
        return True

    # 2. Explicit existing-house companion phrase in title (e.g. "terreno con rustico", "lotto con casa")
    has_existing_building_phrase = bool(
        re.search(
            r"\b(?:con\s+(?:rustic[oi]|cas[ae]|casal[ei]|abitazione|vill[ae]|villett[ae]|fabbricat[oi]|annesso)|"
            r"porzione\s+di\s+(?:casa|rustico|bifamiliare)|casa\s+(?:indipendente|singola|di\s+testa|a\s+schiera)|"
            r"vill[ae]\s+(?:singol|a\s+schiera|bifamiliare|ottocentesca)|rustic[oi]\s+[aà]|lotto\s+con\s+rustico)\b",
            t,
        )
    )

    if clean_prop == "house":
        # 2a. Explicit plot-to-build titles ("costruisci la tua...", "terreno...", "ter. residenziale...", "lotto edificabile", "area edificabile")
        if re.search(r"\bcostruisci\s+la\s+tua\b", t):
            return True
        if re.search(
            r"(?:\bterreno\b|\bter\.?\s*(?:residenziale|edificabile|agricol[oa])|"
            r"\blotto\s+(?:edificabile|residenziale|agricolo)\b|\barea\s+(?:edificabile|residenziale|agricola)\b|"
            r"\bterra\s+agricola\b|\bappezzamento\b|\bvigneto\b|\bbosco\b)",
            t,
        ) and not has_existing_building_phrase:
            return True

        # 2b. Non-residential structures in title (sheds, warehouses, garages, shops, offices)
        if re.search(
            r"\b(?:tettoi[ae]|capannone|magazzino|deposito|garage|box\s+auto|posto\s+auto|"
            r"negozio|ufficio|locale\s+commerciale)\b",
            t,
        ) and not has_existing_building_phrase:
            return True

        # 2c. Anything from /terreni-e-rustici/ MUST prove an existing residential structure in the TITLE
        if "/terreni-e-rustici/" in u:
            has_title_structure = bool(
                re.search(
                    r"\b(?:rustic[oi]|casal[ei]|casa|villett[ae]|villa|porzione|colonica|cascina|"
                    r"terratetto|bifamiliare|abitazione|fabbricat[oi]|rudere)\b",
                    t,
                )
            )
            if not has_title_structure:
                return True

        # 2d. Fallback body check when title is generic
        if (
            re.search(
                r"\b(?:terreno\s+(?:agricolo|edificabile|residenziale)|lotto\s+edificabile|area\s+edificabile)\b",
                b,
            )
            and not has_existing_building_phrase
            and not re.search(
                r"\b(?:rustic[oi]|casal[ei]|casa|villett[ae]|villa|porzione|abitazione|terratetto)\b",
                t,
            )
        ):
            return True

    return False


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
        category_override: Optional[str] = None,
    ) -> str:
        """
        Builds search URL for Subito.it parameterized by deal_type, property_type,
        location_path ('venezia/venezia', 'treviso/quinto-di-treviso', etc.), and optional max_price.
        Uses live Subito category slugs ('ville-singole-e-a-schiera' for houses, 'appartamenti' for flats).
        """
        deal_part = "vendita" if (deal_type or "").lower() == "buy" else "affitto"
        if category_override:
            prop_part = category_override
        elif (property_type or "").lower() == "house":
            prop_part = "ville-singole-e-a-schiera"
        else:
            prop_part = "appartamenti"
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
        """Scrape live listings from Subito.it (supports Treviso-Mestre airport corridor & rural rustici)."""
        c_norm = (city or "").strip().lower()
        clean_deal = (deal_type or "rent").strip().lower()
        clean_prop = (property_type or "apartment").strip().lower()

        queries: List[tuple[str, str, Optional[str]]] = []
        if c_norm in ("treviso_mestre", "treviso"):
            corridor_towns = [
                ("venezia/venezia", "Venezia"),
                ("treviso/quinto-di-treviso", "Quinto di Treviso"),
                ("treviso/mogliano-veneto", "Mogliano Veneto"),
                ("treviso/treviso", "Treviso"),
                ("treviso/preganziol", "Preganziol"),
                ("venezia/marcon", "Marcon"),
                ("venezia/spinea", "Spinea"),
                ("venezia/martellago", "Martellago"),
                ("treviso/casier", "Casier"),
                ("treviso/paese", "Paese"),
                ("treviso/zero-branco", "Zero Branco"),
                ("venezia/quarto-d-altino", "Quarto d'Altino"),
                ("treviso/casale-sul-sile", "Casale sul Sile"),
                ("treviso/silea", "Silea"),
            ]
            for loc_path, disp_city in corridor_towns:
                queries.append((loc_path, disp_city, None))
            if clean_prop == "house" and clean_deal == "buy":
                for loc_path, disp_city in corridor_towns[:8]:
                    queries.append((loc_path, disp_city, "terreni-e-rustici"))
        else:
            queries.append(("venezia/venezia", "Venezia", None))

        seen_ids: set[str] = set()
        all_listings: List[RentalListing] = []
        per_target = max(10, limit) if len(queries) > 1 else limit
        for idx_q, (loc_path, fallback_city, cat_override) in enumerate(queries):
            if len(all_listings) >= limit:
                break
            url = self.build_url(
                deal_type=deal_type,
                property_type=property_type,
                location_path=loc_path,
                max_price=max_price,
                category_override=cat_override,
            )
            try:
                response = self._request(url)
            except Exception as exc:
                if len(queries) == 1 and idx_q == 0:
                    raise
                logger.debug("[subito] Sub-query skipped (%s): %s", url, exc)
                continue

            batch = self._parse_next_data(
                response.text, per_target, deal_type=deal_type, property_type=property_type, default_city=fallback_city
            )
            if not batch:
                batch = self._parse_html(
                    response.text, per_target, deal_type=deal_type, property_type=property_type, default_city=fallback_city
                )
            for item in batch:
                if item.id not in seen_ids:
                    seen_ids.add(item.id)
                    all_listings.append(item)
                    if len(all_listings) >= limit:
                        break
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
                if clean_deal == "buy" and price_val < 10000:
                    continue

                body_text = str(item.get("body") or "").strip()
                if _is_non_residential_or_land(title, body_text, url, clean_prop):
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

                town_val_raw = str(geo.get("town", {}).get("value", ""))
                town_val = _norm_place(town_val_raw)
                title_norm = _norm_place(title)

                if lat and lon:
                    coords = (float(lat), float(lon))
                else:
                    matched = False
                    for dist_key, d_coords in _SORTED_VENETO_COORDS:
                        if re.search(rf"\b{re.escape(dist_key)}\b", town_val) or re.search(
                            rf"\b{re.escape(dist_key)}\b", title_norm
                        ):
                            coords = d_coords
                            matched = True
                            break
                    if not matched:
                        def_key = _norm_place(default_city)
                        if def_key in VENEZIA_MESTRE_COORDS:
                            coords = VENEZIA_MESTRE_COORDS[def_key]
                        elif default_city != "Venezia" or (town_val and "venezia" not in town_val):
                            coords = MESTRE_DEFAULT_CENTER
                        else:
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
                resolved_city = default_city
                if default_city == "Venezia" and town_val and "venezia" not in town_val:
                    resolved_city = town_display.split("-")[0].strip().title() if "-" in town_display else town_display
                desc_str = f"{title}. {town_display}" + (f". {body_text[:1400]}" if body_text else "")
                listing = RentalListing(
                    id=f"subito_{ad_id}",
                    source="subito",
                    country="Italy",
                    city=resolved_city,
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
                if _is_non_residential_or_land(title, card_text, url, clean_prop):
                    continue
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
