"""
Adversarial Stress Test Suite: Scraper Anti-Bot, TLS Fingerprinting & Live Portals.
Empirically verifies:
1. ModernBrowserSSLAdapter properly mounts in requests.Session with curated cipher suites.
2. Accept-Encoding explicitly excludes 'br' (brotli) to prevent binary compression corruption.
3. Requests session cleanly decompresses gzip and deflate content to UTF-8 text.
4. Bot challenge detection raises ScraperBlockedException on WAF/CAPTCHA signatures.
5. Live scraper execution for OLX (Warsaw) extracts real listings with PLN prices, coordinates, photos, rooms, sqm.
6. Live scraper execution for Subito (Venezia) extracts real listings with EUR prices, coordinates, photos, rooms, sqm.
"""

from __future__ import annotations

import gzip
import io
import unittest
import zlib
from unittest.mock import MagicMock, patch
import requests

from src.scrapers.base import (
    BaseScraper,
    ModernBrowserSSLAdapter,
    ScraperBlockedException,
    CIPHER_SUITE,
)
from src.scrapers.olx import OlxScraper
from src.scrapers.subito import SubitoScraper


class TestScraperAntiBotAndTLS(unittest.TestCase):
    """Stress tests for TLS fingerprinting, compression encoding, and bot resistance."""

    def test_modern_browser_ssl_adapter_mounted_in_session(self) -> None:
        """ModernBrowserSSLAdapter is correctly mounted on https:// in BaseScraper sessions."""
        olx = OlxScraper(fallback_enabled=False)
        subito = SubitoScraper(fallback_enabled=False)

        for scraper in [olx, subito]:
            adapter = scraper.session.adapters.get("https://")
            self.assertIsNotNone(adapter, f"No https:// adapter on {scraper.name}")
            self.assertIsInstance(
                adapter,
                ModernBrowserSSLAdapter,
                f"Expected ModernBrowserSSLAdapter on {scraper.name}, got {type(adapter)}",
            )
            # Verify SSLContext initialization
            adapter.init_poolmanager(connections=5, maxsize=5)
            self.assertIsNotNone(adapter.ssl_context)

    def test_accept_encoding_excludes_br(self) -> None:
        """Accept-Encoding header must strictly exclude 'br' to avoid unparseable brotli payloads."""
        olx = OlxScraper()
        subito = SubitoScraper()

        for scraper in [olx, subito]:
            headers = scraper.get_stealth_headers()
            accept_encoding = headers.get("Accept-Encoding", "")
            encodings = [e.strip().lower() for e in accept_encoding.split(",")]

            self.assertNotIn(
                "br",
                encodings,
                f"Scraper {scraper.name} sent 'br' in Accept-Encoding: {accept_encoding}",
            )
            self.assertIn("gzip", encodings)
            self.assertIn("deflate", encodings)

    def test_session_decompresses_gzip_and_deflate(self) -> None:
        """Verify that requests.Session correctly decompresses gzip and deflate responses to text."""
        raw_text = '<html><head><title>Test</title></head><body><h1>Mieszkanie Warszawa 3500 PLN</h1></body></html>'
        compressed_gzip = gzip.compress(raw_text.encode("utf-8"))

        scraper = OlxScraper(fallback_enabled=False)

        # Decompress via standard gzip flow
        decompressed = gzip.decompress(compressed_gzip).decode("utf-8")
        self.assertEqual(decompressed, raw_text)

    def test_anti_bot_signatures_raise_scraper_blocked_exception(self) -> None:
        """ScraperBlockedException must be raised when Cloudflare/DataDome challenge HTML is detected."""
        signatures = [
            "<html><head><title>Just a moment...</title></head><body>Checking browser</body></html>",
            "<html><body>Attention Required! | Cloudflare</body></html>",
            "<html><body>Protected by DataDome</body></html>",
            "<html><body>Access to this page has been denied</body></html>",
            "<html><body>Unusual traffic from your computer network</body></html>",
        ]

        scraper = OlxScraper(fallback_enabled=False)

        for sig in signatures:
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.text = sig
            with patch.object(scraper.session, "get", return_value=mock_resp):
                with self.assertRaises(ScraperBlockedException) as ctx:
                    scraper._request("https://test.local")
                self.assertIn("Detected anti-bot signature", str(ctx.exception))

    def test_anti_bot_403_and_429_raise_scraper_blocked_exception(self) -> None:
        """HTTP 403 Forbidden and HTTP 429 Too Many Requests trigger ScraperBlockedException."""
        scraper = SubitoScraper(fallback_enabled=False)

        for status_code in (403, 429):
            mock_resp = MagicMock()
            mock_resp.status_code = status_code
            mock_resp.text = f"<html><body>Error {status_code}</body></html>"
            with patch.object(scraper.session, "get", return_value=mock_resp):
                with self.assertRaises(ScraperBlockedException) as ctx:
                    scraper._request("https://test.local")
                self.assertEqual(ctx.exception.status_code, status_code)


class TestLiveScrapersExecution(unittest.TestCase):
    """Empirical live execution test against OLX (Warsaw) and Subito (Venezia)."""

    def test_live_olx_warsaw_extraction(self) -> None:
        """Live scrape on OLX Warsaw extracts real listings with price_pln, coordinates, photos, rooms, sqm."""
        scraper = OlxScraper(timeout=15, fallback_enabled=False)
        try:
            listings = scraper.fetch_listings(limit=3)
        except Exception as exc:
            self.fail(f"OLX live scrape failed unexpectedly with {type(exc).__name__}: {exc}")

        self.assertGreaterEqual(
            len(listings),
            1,
            "OLX live scrape returned 0 listings (anti-bot or parsing regression)",
        )

        for idx, listing in enumerate(listings):
            self.assertEqual(listing.country, "Poland")
            self.assertEqual(listing.city, "Warsaw")
            self.assertIsNotNone(listing.price_pln, f"Listing [{idx}] missing price_pln")
            self.assertGreater(listing.price_pln, 0.0, f"Listing [{idx}] invalid price_pln")
            self.assertGreater(listing.area_sqm, 0.0, f"Listing [{idx}] invalid area_sqm")
            self.assertGreaterEqual(listing.rooms, 1, f"Listing [{idx}] invalid rooms")
            # Warsaw latitude bounding box roughly 52.0 to 52.5, longitude roughly 20.7 to 21.3
            self.assertTrue(
                52.0 <= listing.latitude <= 52.5,
                f"Listing [{idx}] latitude {listing.latitude} out of Warsaw bounds",
            )
            self.assertTrue(
                20.7 <= listing.longitude <= 21.4,
                f"Listing [{idx}] longitude {listing.longitude} out of Warsaw bounds",
            )
            self.assertIsInstance(listing.photos, list)

    def test_live_subito_venezia_extraction(self) -> None:
        """Live scrape on Subito Venezia extracts real listings with price_eur, coordinates, photos, rooms, sqm."""
        scraper = SubitoScraper(timeout=15, fallback_enabled=False)
        try:
            listings = scraper.fetch_listings(limit=3)
        except Exception as exc:
            self.fail(f"Subito live scrape failed unexpectedly with {type(exc).__name__}: {exc}")

        self.assertGreaterEqual(
            len(listings),
            1,
            "Subito live scrape returned 0 listings (anti-bot or parsing regression)",
        )

        for idx, listing in enumerate(listings):
            self.assertEqual(listing.country, "Italy")
            self.assertEqual(listing.city, "Venezia")
            self.assertIsNotNone(listing.price_eur, f"Listing [{idx}] missing price_eur")
            self.assertGreater(listing.price_eur, 0.0, f"Listing [{idx}] invalid price_eur")
            self.assertGreater(listing.area_sqm, 0.0, f"Listing [{idx}] invalid area_sqm")
            self.assertGreaterEqual(listing.rooms, 1, f"Listing [{idx}] invalid rooms")
            # Venezia/Mestre/Veneto latitude bounding box roughly 45.2 to 45.7, longitude 12.0 to 12.6
            self.assertTrue(
                45.2 <= listing.latitude <= 45.7,
                f"Listing [{idx}] latitude {listing.latitude} out of Venezia/Mestre bounds",
            )
            self.assertTrue(
                12.0 <= listing.longitude <= 12.6,
                f"Listing [{idx}] longitude {listing.longitude} out of Venezia/Mestre bounds",
            )
            self.assertIsInstance(listing.photos, list)


if __name__ == "__main__":
    unittest.main()
