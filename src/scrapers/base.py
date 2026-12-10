"""
Abstract Base Scraper for RentSearch.
Provides standardized interface, stealth headers, anti-bot detection, and graceful fallback.
"""

from __future__ import annotations

import inspect
import logging
import random
import ssl
import time
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional
import requests
from requests.adapters import HTTPAdapter
from urllib3.poolmanager import PoolManager
from urllib3.util.retry import Retry

from src.models.listing import RentalListing

logger = logging.getLogger(__name__)


class ScraperException(Exception):
    """Base exception for scraper operations."""
    pass


class ScraperBlockedException(ScraperException):
    """Raised when anti-bot protection (403, Cloudflare, DataDome) blocks the scraper."""

    def __init__(self, portal: str, status_code: int, message: str = "") -> None:
        self.portal = portal
        self.status_code = status_code
        super().__init__(f"[{portal}] Anti-bot challenge or block encountered (HTTP {status_code}): {message}")


# Curated modern browser TLS cipher suite to bypass CloudFront, Akamai, and WAF fingerprinting
CIPHER_SUITE = (
    "ECDHE-ECDSA-AES128-GCM-SHA256:"
    "ECDHE-RSA-AES128-GCM-SHA256:"
    "ECDHE-ECDSA-AES256-GCM-SHA384:"
    "ECDHE-RSA-AES256-GCM-SHA384:"
    "ECDHE-ECDSA-CHACHA20-POLY1305:"
    "ECDHE-RSA-CHACHA20-POLY1305:"
    "DHE-RSA-AES128-GCM-SHA256:"
    "DHE-RSA-AES256-GCM-SHA384"
)


class ModernBrowserSSLAdapter(HTTPAdapter):
    """
    Custom HTTPAdapter configuring SSLContext with modern browser cipher suites
    so that CloudFront, Akamai, and edge WAFs do not reject requests with HTTP 403.
    """

    def __init__(self, *args, **kwargs) -> None:
        self.ssl_context = kwargs.pop("ssl_context", None)
        super().__init__(*args, **kwargs)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        if self.ssl_context is None:
            context = ssl.create_default_context()
            context.set_ciphers(CIPHER_SUITE)
            self.ssl_context = context
        self.poolmanager = PoolManager(
            num_pools=connections,
            maxsize=maxsize,
            block=block,
            ssl_context=self.ssl_context,
            **pool_kwargs,
        )


# Curated high-reputation desktop User-Agents
DESKTOP_USER_AGENTS = [
    {
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "ch_ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
        "platform": '"Windows"',
    },
    {
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
        "ch_ua": '"Chromium";v="123", "Google Chrome";v="123", "Not-A.Brand";v="99"',
        "platform": '"Windows"',
    },
    {
        "ua": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "ch_ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
        "platform": '"macOS"',
    },
    {
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) Gecko/20100101 Firefox/125.0",
        "ch_ua": None,
        "platform": '"Windows"',
    },
]

CHALLENGE_SIGNATURES = [
    "challenges.cloudflare.com",
    "attention required! | cloudflare",
    "<title>just a moment...</title>",
    "cf-browser-verification",
    "geo.captcha-delivery.com",
    "protected by datadome",
    "access to this page has been denied",
    "_pxappid",
    "unusual traffic from your computer network",
]


class BaseScraper(ABC):
    """
    Abstract base scraper defining the standard ingestion interface:
    fetch_listings(city: str, limit: int = 20, deal_type: str = "rent", property_type: str = "apartment") -> List[RentalListing]
    """

    def __init__(
        self,
        name: str,
        country: str,
        city: str,
        timeout: int = 15,
        fallback_enabled: bool = True,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.name = name
        self.country = country
        self.city = city
        self.timeout = timeout
        self.fallback_enabled = fallback_enabled

        if session is not None:
            self.session = session
        else:
            self.session = requests.Session()
            retries = Retry(
                total=2,
                backoff_factor=0.5,
                status_forcelist=[500, 502, 504],
                raise_on_status=False,
            )
            ssl_adapter = ModernBrowserSSLAdapter(max_retries=retries)
            self.session.mount("https://", ssl_adapter)
            self.session.mount("http://", HTTPAdapter(max_retries=retries))

    def get_stealth_headers(self) -> Dict[str, str]:
        """Generate dynamic browser headers with coherent User-Agent and Client Hints."""
        profile = random.choice(DESKTOP_USER_AGENTS)
        headers = {
            "User-Agent": profile["ua"],
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Encoding": "gzip, deflate",
            "DNT": "1",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-User": "?1",
        }

        if self.country.lower() == "poland":
            headers["Accept-Language"] = "pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7"
            headers["Referer"] = "https://www.google.pl/"
        else:
            headers["Accept-Language"] = "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7"
            headers["Referer"] = "https://www.google.it/"

        if profile["ch_ua"]:
            headers["Sec-Ch-Ua"] = profile["ch_ua"]
            headers["Sec-Ch-Ua-Mobile"] = "?0"
            headers["Sec-Ch-Ua-Platform"] = profile["platform"]

        return headers

    def _request(self, url: str, **kwargs) -> requests.Response:
        """
        Execute an HTTP GET request with stealth headers, jitter delay, and challenge detection.
        """
        headers = self.get_stealth_headers()
        if "headers" in kwargs:
            headers.update(kwargs.pop("headers"))

        # Jitter delay: 0.1 to 0.3 seconds to avoid instant burst triggers
        time.sleep(random.uniform(0.1, 0.3))

        response = self.session.get(url, headers=headers, timeout=self.timeout, **kwargs)

        if response.status_code in (403, 429):
            raise ScraperBlockedException(
                portal=self.name,
                status_code=response.status_code,
                message=f"Access blocked (status {response.status_code})",
            )

        # Inspect body for CAPTCHA / bot challenge
        lower_text = response.text.lower()
        for signature in CHALLENGE_SIGNATURES:
            if signature in lower_text:
                raise ScraperBlockedException(
                    portal=self.name,
                    status_code=response.status_code,
                    message=f"Detected anti-bot signature: {signature}",
                )

        response.raise_for_status()
        return response

    def _fallback_to_sample(
        self,
        limit: int,
        reason: str,
        city: Optional[str] = None,
        deal_type: str = "rent",
        property_type: str = "apartment",
    ) -> List[RentalListing]:
        """
        Gracefully fall back to offline sample listings when live scraping fails or is blocked.
        """
        target_city = city or getattr(self, "city", "warsaw")
        logger.warning(
            "[%s] Live scraping unavailable (%s). Gracefully falling back to sample listings for %s (deal_type=%s, property_type=%s).",
            self.name,
            reason,
            target_city,
            deal_type,
            property_type,
        )
        try:
            from src.scrapers.sample_loader import load_sample_listings
            if (not deal_type or deal_type.lower() == "rent") and (not property_type or property_type.lower() == "apartment"):
                listings = load_sample_listings(city=target_city)
            else:
                listings = load_sample_listings(
                    city=target_city,
                    limit=limit,
                    deal_type=deal_type,
                    property_type=property_type,
                )
            return listings[:limit]
        except Exception as exc:
            logger.error("[%s] Fallback to sample listings failed: %s", self.name, exc)
            return []

    def fetch_listings(
        self,
        city: Optional[str] = None,
        limit: int = 20,
        deal_type: str = "rent",
        property_type: str = "apartment",
        max_price: Optional[float] = None,
    ) -> List[RentalListing]:
        """
        Public template method: attempts live scrape, falls back gracefully on block or failure.
        Supports deal_type ('rent', 'buy', 'all'), property_type ('apartment', 'house', 'all'), and optional max_price.
        """
        if isinstance(city, int):
            limit = city
            city = None

        target_city = city or getattr(self, "city", "warsaw")

        # If deal_type or property_type is "all", handle combinations if needed
        deal_types = ["rent", "buy"] if (deal_type and deal_type.lower() == "all") else [deal_type]
        property_types = ["apartment", "house"] if (property_type and property_type.lower() == "all") else [property_type]
        combos = [(dt, pt) for dt in deal_types for pt in property_types]
        per_combo_limit = max(3, limit // len(combos)) if len(combos) > 1 else limit

        all_collected: List[RentalListing] = []
        for dt, pt in combos:
            sub_limit = min(per_combo_limit, max(1, limit - len(all_collected)))
            try:
                sig = inspect.signature(self._scrape_live)
                params = sig.parameters
                has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                call_kwargs: Dict[str, Any] = {"limit": sub_limit}
                if has_varkw or "deal_type" in params:
                    call_kwargs["deal_type"] = dt
                if has_varkw or "property_type" in params:
                    call_kwargs["property_type"] = pt
                if has_varkw or "city" in params:
                    call_kwargs["city"] = target_city
                if (has_varkw or "max_price" in params) and max_price is not None:
                    call_kwargs["max_price"] = max_price
                batch = self._scrape_live(**call_kwargs)

                if not batch:
                    if self.fallback_enabled:
                        logger.warning("[%s] Live scraping returned 0 listings for deal_type=%s, property_type=%s. Invoking fallback.", self.name, dt, pt)
                        batch = self._fallback_to_sample(
                            limit=sub_limit,
                            reason="0 listings extracted",
                            city=target_city,
                            deal_type=dt,
                            property_type=pt,
                        )
                all_collected.extend(batch)
            except (ScraperBlockedException, requests.RequestException, Exception) as exc:
                if self.fallback_enabled:
                    batch = self._fallback_to_sample(
                        limit=sub_limit,
                        reason=str(exc),
                        city=target_city,
                        deal_type=dt,
                        property_type=pt,
                    )
                    all_collected.extend(batch)
                elif len(combos) > 1:
                    logger.warning("[%s] Combo (%s, %s) failed: %s", self.name, dt, pt, exc)
                else:
                    raise

            if len(all_collected) >= limit:
                break

        return all_collected[:limit]

    @abstractmethod
    def _scrape_live(
        self,
        limit: int = 20,
        deal_type: str = "rent",
        property_type: str = "apartment",
    ) -> List[RentalListing]:
        """Specific portal scraping logic to be implemented by subclasses."""
        pass
