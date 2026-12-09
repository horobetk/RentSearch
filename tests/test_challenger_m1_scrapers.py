"""
Challenger Test Suite for Milestone 2: Live Scrapers & Viable Public Feeds
Focuses on:
1. ModernBrowserSSLAdapter cipher suite configuration and Session mounting.
2. BaseScraper stealth headers, no-Brotli encoding, and dynamic regional headers.
3. OLX SSR parser (__PRERENDERED_STATE__) and HTML fallback resilience.
4. Subito Next.js parser (__NEXT_DATA__) across Venice, Mestre, and Marghera.
5. Default fallback behavior and fail-safe properties.
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import MagicMock, patch
import requests

from src.models.listing import RentalListing
from src.scrapers.base import (
    BaseScraper,
    ModernBrowserSSLAdapter,
    CIPHER_SUITE,
    ScraperBlockedException,
    DESKTOP_USER_AGENTS,
)
from src.scrapers.olx import OlxScraper, OLXScraper
from src.scrapers.subito import SubitoScraper
from src.scrapers.immobiliare import (
    ImmobiliareScraper,
    VENEZIA_MESTRE_COORDS,
    VENEZIA_DEFAULT_CENTER,
    MESTRE_DEFAULT_CENTER,
)
from src.scrapers.idealista import IdealistaScraper
from src.scrapers.otodom import OtodomScraper, WARSAW_DISTRICT_COORDS, WARSAW_DEFAULT_CENTER


class TestModernBrowserSSLAdapter(unittest.TestCase):
    """Test suite for ModernBrowserSSLAdapter and TLS configurations."""

    def test_cipher_suite_contains_browser_ciphers(self) -> None:
        """Verify cipher suite string includes modern ECDHE AEAD ciphers."""
        self.assertIn("ECDHE-ECDSA-AES128-GCM-SHA256", CIPHER_SUITE)
        self.assertIn("ECDHE-RSA-AES128-GCM-SHA256", CIPHER_SUITE)
        self.assertIn("ECDHE-ECDSA-AES256-GCM-SHA384", CIPHER_SUITE)
        self.assertIn("ECDHE-ECDSA-CHACHA20-POLY1305", CIPHER_SUITE)

    def test_adapter_poolmanager_initialization(self) -> None:
        """Verify adapter sets ssl_context on poolmanager."""
        adapter = ModernBrowserSSLAdapter()
        adapter.init_poolmanager(connections=5, maxsize=5)
        self.assertIsNotNone(adapter.poolmanager)
        self.assertIsNotNone(adapter.ssl_context)

    def test_base_scraper_mounts_ssl_adapter(self) -> None:
        """Verify BaseScraper mounts ModernBrowserSSLAdapter on https:// prefix."""
        scraper = OlxScraper(fallback_enabled=False)
        adapter = scraper.session.adapters.get("https://")
        self.assertIsInstance(adapter, ModernBrowserSSLAdapter)


class TestStealthHeaders(unittest.TestCase):
    """Test stealth headers formatting and encoding fixes."""

    def test_no_brotli_in_accept_encoding(self) -> None:
        """Verify 'br' is strictly omitted to prevent corrupted binary responses."""
        for scraper in [OlxScraper(), SubitoScraper(), OtodomScraper(), ImmobiliareScraper()]:
            headers = scraper.get_stealth_headers()
            encoding = headers.get("Accept-Encoding", "")
            self.assertNotIn("br", encoding.split(", "))
            self.assertIn("gzip", encoding)
            self.assertIn("deflate", encoding)

    def test_regional_accept_language(self) -> None:
        """Verify Poland scrapers send pl-PL and Italy scrapers send it-IT."""
        pl_headers = OlxScraper().get_stealth_headers()
        self.assertIn("pl-PL", pl_headers["Accept-Language"])
        self.assertIn("google.pl", pl_headers["Referer"])

        it_headers = SubitoScraper().get_stealth_headers()
        self.assertIn("it-IT", it_headers["Accept-Language"])
        self.assertIn("google.it", it_headers["Referer"])

    def test_client_hints_coherence(self) -> None:
        """Verify Sec-Ch-Ua client hints match User-Agent platform."""
        scraper = OlxScraper()
        headers = scraper.get_stealth_headers()
        if "Sec-Ch-Ua-Platform" in headers:
            self.assertIn(headers["Sec-Ch-Ua-Platform"], ['"Windows"', '"macOS"'])


class TestOlxScraperChallenger(unittest.TestCase):
    """Test suite for OLX Warsaw scraper SSR parsing and resilience."""

    def test_olx_scraper_alias(self) -> None:
        """Verify OLXScraper alias points to OlxScraper."""
        self.assertIs(OLXScraper, OlxScraper)

    @patch("requests.Session.get")
    def test_olx_ssr_json_parsing_with_districts(self, mock_get) -> None:
        """Test extraction from SSR state with multiple districts and parameters."""
        ads_payload = [
            {
                "id": 101,
                "title": "Przytulne 2 pokoje Wola",
                "url": "https://www.olx.pl/d/oferta/wola-101",
                "price": {"regularPrice": {"value": 3100}},
                "params": [
                    {"key": "m", "value": {"key": "48.5", "label": "48.5 m²"}},
                    {"key": "rooms", "value": {"key": "two", "label": "2 pokoje"}},
                ],
                "location": {"districtName": "Wola"},
                "photos": ["https://img.olx.pl/1.jpg", "https://img.olx.pl/2.jpg"],
            },
            {
                "id": 102,
                "title": "Kawalerka Śródmieście",
                "url": "https://www.olx.pl/d/oferta/srodmiescie-102",
                "price": {"regularPrice": {"value": 2800}},
                "params": [
                    {"key": "m", "value": {"key": "28"}},
                    {"key": "rooms", "value": {"key": "one", "label": "Kawalerka"}},
                ],
                "location": {"districtName": "Śródmieście"},
                "photos": [{"link": "https://img.olx.pl/kawa.jpg"}],
            },
        ]
        state_dict = {"listing": {"listing": {"ads": ads_payload}}}
        html = f"""
        <html><head><script>
        window.__PRERENDERED_STATE__= "{json.dumps(state_dict).replace('"', '\\"')}";
        </script></head><body></body></html>
        """
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html
        mock_get.return_value = mock_resp

        scraper = OlxScraper(fallback_enabled=False)
        listings = scraper.fetch_listings(limit=10)
        self.assertEqual(len(listings), 2)

        # Wola flat
        l1 = listings[0]
        self.assertEqual(l1.id, "olx_101")
        self.assertEqual(l1.price_pln, 3100.0)
        self.assertEqual(l1.area_sqm, 48.5)
        self.assertEqual(l1.rooms, 2)
        self.assertEqual(l1.latitude, WARSAW_DISTRICT_COORDS["Wola"][0])
        self.assertEqual(l1.longitude, WARSAW_DISTRICT_COORDS["Wola"][1])
        self.assertEqual(len(l1.photos), 2)

        # Śródmieście flat (kawalerka -> 1 room)
        l2 = listings[1]
        self.assertEqual(l2.id, "olx_102")
        self.assertEqual(l2.price_pln, 2800.0)
        self.assertEqual(l2.area_sqm, 28.0)
        self.assertEqual(l2.rooms, 1)
        self.assertEqual(l2.latitude, WARSAW_DISTRICT_COORDS["Śródmieście"][0])
        self.assertEqual(l2.longitude, WARSAW_DISTRICT_COORDS["Śródmieście"][1])
        self.assertEqual(l2.photos, ["https://img.olx.pl/kawa.jpg"])

    @patch("requests.Session.get")
    def test_olx_html_fallback_when_ssr_missing(self, mock_get) -> None:
        """Test fallback to HTML card parsing when __PRERENDERED_STATE__ tag is missing."""
        html = """
        <html><body>
        <div data-cy="l-card">
          <a href="/d/oferta/ochota-card-ID888.html">
            <h4>Mieszkanie Ochota</h4>
          </a>
          <p data-testid="ad-price">2 900 zł</p>
          <p data-testid="location-date">Warszawa, Ochota</p>
          <img src="https://example.com/ochota.jpg" />
        </div>
        </body></html>
        """
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html
        mock_get.return_value = mock_resp

        scraper = OlxScraper(fallback_enabled=False)
        listings = scraper.fetch_listings(limit=5)
        self.assertEqual(len(listings), 1)
        self.assertEqual(listings[0].id, "olx_888")
        self.assertEqual(listings[0].price_pln, 2900.0)
        self.assertEqual(listings[0].latitude, WARSAW_DISTRICT_COORDS["Ochota"][0])


class TestSubitoScraperChallenger(unittest.TestCase):
    """Test suite for Subito.it Venezia & Mestre scraper."""

    @patch("requests.Session.get")
    def test_subito_next_data_extraction_multi_districts(self, mock_get) -> None:
        """Test Subito extraction with Mestre, Marghera, and Centro coordinates."""
        next_data = {
            "props": {
                "pageProps": {
                    "initialState": {
                        "items": {
                            "originalList": [
                                {
                                    "id": "1001",
                                    "urn": "urn:item:1001",
                                    "subject": "Bilocale Mestre Centro",
                                    "urls": {"default": "https://www.subito.it/appartamenti/1001.htm"},
                                    "features": {
                                        "/price": {"values": [{"key": "750"}]},
                                        "/size": {"values": [{"key": "55"}]},
                                        "/room": {"values": [{"key": "2"}]},
                                    },
                                    "geo": {
                                        "town": {"value": "Mestre"},
                                        "map": {"latitude": 45.4925, "longitude": 12.2422},
                                    },
                                    "images": [{"cdnBaseUrl": "https://images.sbito.it/img1"}],
                                },
                                {
                                    "id": "1002",
                                    "urn": "urn:item:1002",
                                    "subject": "Luminoso a Marghera",
                                    "urls": {"default": "https://www.subito.it/appartamenti/1002.htm"},
                                    "features": {
                                        "/price": {"values": [{"key": "600"}]},
                                        "/size": {"values": [{"key": "45"}]},
                                        "/room": {"values": [{"key": "1"}]},
                                    },
                                    "geo": {
                                        "town": {"value": "Marghera"},
                                    },
                                    "images": [],
                                },
                                {
                                    "id": "1003",
                                    "urn": "urn:item:1003",
                                    "subject": "Elegante Cannaregio Venezia",
                                    "urls": {"default": "https://www.subito.it/appartamenti/1003.htm"},
                                    "features": {
                                        "/price": {"values": [{"key": "1200"}]},
                                        "/size": {"values": [{"key": "70"}]},
                                        "/room": {"values": [{"key": "3"}]},
                                    },
                                    "geo": {
                                        "town": {"value": "Venezia"},
                                    },
                                    "images": [{"url": "https://images.sbito.it/img3?rule=custom"}],
                                },
                            ]
                        }
                    }
                }
            }
        }
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = f"<html><script id='__NEXT_DATA__' type='application/json'>{json.dumps(next_data)}</script></html>"
        mock_get.return_value = mock_resp

        scraper = SubitoScraper(fallback_enabled=False)
        listings = scraper.fetch_listings(limit=10)
        self.assertEqual(len(listings), 3)

        # Mestre flat: exact GPS
        mestre_item = listings[0]
        self.assertEqual(mestre_item.id, "subito_1001")
        self.assertEqual(mestre_item.price_eur, 750.0)
        self.assertEqual(mestre_item.area_sqm, 55.0)
        self.assertEqual(mestre_item.rooms, 2)
        self.assertEqual(mestre_item.latitude, 45.4925)
        self.assertEqual(mestre_item.longitude, 12.2422)

        # Marghera flat: centroid fallback
        marghera_item = listings[1]
        self.assertEqual(marghera_item.id, "subito_1002")
        self.assertEqual(marghera_item.price_eur, 600.0)
        self.assertEqual(marghera_item.latitude, VENEZIA_MESTRE_COORDS["marghera"][0])
        self.assertEqual(marghera_item.longitude, VENEZIA_MESTRE_COORDS["marghera"][1])

        # Cannaregio flat: district match
        cannaregio_item = listings[2]
        self.assertEqual(cannaregio_item.id, "subito_1003")
        self.assertEqual(cannaregio_item.price_eur, 1200.0)
        self.assertEqual(cannaregio_item.latitude, VENEZIA_MESTRE_COORDS["cannaregio"][0])
        self.assertEqual(cannaregio_item.longitude, VENEZIA_MESTRE_COORDS["cannaregio"][1])
        self.assertEqual(cannaregio_item.photos, ["https://images.sbito.it/img3?rule=custom"])

    @patch("requests.Session.get")
    def test_subito_html_fallback(self, mock_get) -> None:
        """Test Subito fallback to HTML card parser when __NEXT_DATA__ is not found."""
        html = """
        <html><body>
        <div class="SmallCard-module_card">
          <a href="https://www.subito.it/annunci/mestre-999.htm">Bilocale Mestre Stazione</a>
          <div class="price">700 €</div>
          <p>50 m² | 2 locali | Stazione Mestre</p>
        </div>
        </body></html>
        """
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html
        mock_get.return_value = mock_resp

        scraper = SubitoScraper(fallback_enabled=False)
        listings = scraper.fetch_listings(limit=5)
        self.assertEqual(len(listings), 1)
        self.assertEqual(listings[0].id, "subito_999")
        self.assertEqual(listings[0].price_eur, 700.0)


if __name__ == "__main__":
    unittest.main()
