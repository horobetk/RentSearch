"""
Unit Test Suite: Live Scrapers with Stealth and Fallback (src/scrapers/)
Tests live extraction parsers for Otodom, OLX, Immobiliare, and Idealista,
stealth header generation, anti-bot challenge detection, and offline sample fallbacks.
Hermetic execution using unittest.mock without network requests.
"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch
import requests

from src.models.listing import RentalListing
from src.scrapers.base import BaseScraper, ScraperBlockedException, ModernBrowserSSLAdapter
from src.scrapers.idealista import IdealistaScraper
from src.scrapers.immobiliare import (
    ImmobiliareScraper,
    VENEZIA_MESTRE_COORDS,
    MESTRE_DEFAULT_CENTER,
    VENEZIA_DEFAULT_CENTER,
)
from src.scrapers.olx import OlxScraper, OLXScraper
from src.scrapers.otodom import OtodomScraper, WARSAW_DISTRICT_COORDS
from src.scrapers.subito import SubitoScraper


MOCK_OTODOM_NEXT_DATA_HTML = """
<!DOCTYPE html>
<html>
<head>
<script id="__NEXT_DATA__" type="application/json">
{
  "props": {
    "pageProps": {
      "data": {
        "searchAds": {
          "items": [
            {
              "id": 849201,
              "title": "Nowoczesne mieszkanie Mokotów",
              "slug": "nowoczesne-mieszkanie-mokotow-849201",
              "totalPrice": {"value": 3500, "currency": "PLN"},
              "rentPrice": {"value": 500, "currency": "PLN"},
              "areaInSquareMeters": 48.5,
              "roomsNumber": "TWO",
              "images": [{"large": "https://example.com/photo1.jpg"}],
              "location": {
                "coordinates": {"latitude": 52.1939, "longitude": 21.0315},
                "reverseGeocoding": {"locations": [{"name": "Mokotów"}]}
              }
            }
          ]
        }
      }
    }
  }
}
</script>
</head>
<body></body>
</html>
"""

MOCK_OLX_HTML = """
<!DOCTYPE html>
<html>
<body>
<div data-cy="l-card">
  <a href="/d/oferta/piekne-mieszkanie-srodmiescie-ID998877.html">
    <h4>Piękne mieszkanie Śródmieście</h4>
  </a>
  <p data-testid="ad-price">3 200 zł</p>
  <p data-testid="location-date">Warszawa, Śródmieście - Dzisiaj o 10:00</p>
  <img src="https://example.com/olx_photo.jpg" />
</div>
</body>
</html>
"""

MOCK_IMMOBILIARE_HTML = """
<!DOCTYPE html>
<html>
<body>
<div class="in-reListCard">
  <a class="in-reListCard__title" href="/annunci/98765432/">Appartamento arredato Mestre centro</a>
  <li class="in-reListCard__item--main">€ 850 /mese</li>
  <div>65 m² | 3 locali</div>
  <div>Zona Mestre centro</div>
  <img src="https://example.com/immo_photo.jpg" />
</div>
</body>
</html>
"""

MOCK_IDEALISTA_HTML = """
<!DOCTYPE html>
<html>
<body>
<article class="item" data-adid="55443322">
  <a class="item-link" href="/immobile/55443322/">Luminoso bilocale Cannaregio</a>
  <span class="item-price">1.100 €/mese</span>
  <span class="item-detail">52 m²</span>
  <span class="item-detail">2 loc.</span>
  <div>Venezia sestiere Cannaregio</div>
  <img src="https://example.com/idealista_photo.jpg" />
</article>
</body>
</html>
"""

MOCK_SUBITO_NEXT_DATA_HTML = """
<!DOCTYPE html>
<html>
<head>
<script id="__NEXT_DATA__" type="application/json">
{
  "props": {
    "pageProps": {
      "initialState": {
        "items": {
          "originalList": [
            {
              "id": "667414569",
              "urn": "urn:item:667414569",
              "subject": "Appartamento Mestre Centro",
              "urls": {"default": "https://www.subito.it/appartamenti/mestre-667414569.htm"},
              "features": {
                "/price": {"values": [{"key": "850", "value": "850 €"}]},
                "/size": {"values": [{"key": "65", "value": "65 m²"}]},
                "/room": {"values": [{"key": "3", "value": "3 locali"}]}
              },
              "geo": {
                "map": {"latitude": 45.4925, "longitude": 12.2422},
                "town": {"value": "Venezia - Mestre"}
              },
              "images": [{"cdnBaseUrl": "https://images.sbito.it/api/v1/subito-ads/images/12345"}]
            }
          ]
        }
      }
    }
  }
}
</script>
</head>
<body></body>
</html>
"""

MOCK_OLX_SSR_HTML = """
<!DOCTYPE html>
<html>
<head>
<script>
window.__PRERENDERED_STATE__= "{\\"listing\\":{\\"listing\\":{\\"ads\\":[{\\"id\\":112233,\\"title\\":\\"Mieszkanie Mokot\\u00f3w\\",\\"url\\":\\"https://www.olx.pl/d/oferta/mokotow-112233\\",\\"price\\":{\\"regularPrice\\":{\\"value\\":3600}},\\"params\\":[{\\"key\\":\\"m\\",\\"value\\":{\\"key\\":\\"50\\"}},{\\"key\\":\\"rooms\\",\\"value\\":{\\"key\\":\\"two\\"}}],\\"location\\":{\\"districtName\\":\\"Mokot\\u00f3w\\"},\\"photos\\":[\\"https://example.com/olx1.jpg\\"]}]}}}";
</script>
</head>
<body></body>
</html>
"""


class TestScrapers(unittest.TestCase):
    """Test suite for BaseScraper and concrete portal scrapers."""

    @patch("requests.Session.get")
    def test_otodom_scrape_live_success(self, mock_get) -> None:
        """Test Otodom extraction from Next.js payload."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = MOCK_OTODOM_NEXT_DATA_HTML
        mock_get.return_value = mock_resp

        scraper = OtodomScraper(fallback_enabled=False)
        listings = scraper.fetch_listings(limit=5)
        self.assertEqual(len(listings), 1)

        listing = listings[0]
        self.assertIsInstance(listing, RentalListing)
        self.assertEqual(listing.id, "otodom_849201")
        self.assertEqual(listing.source, "otodom")
        self.assertEqual(listing.country, "Poland")
        self.assertEqual(listing.city, "Warsaw")
        self.assertEqual(listing.price_pln, 3500.0)
        self.assertEqual(listing.admin_fee, 500.0)
        self.assertEqual(listing.area_sqm, 48.5)
        self.assertEqual(listing.rooms, 2)
        self.assertEqual(listing.latitude, 52.1939)
        self.assertEqual(listing.longitude, 21.0315)
        self.assertIn("https://example.com/photo1.jpg", listing.photos)

    @patch("requests.Session.get")
    def test_olx_scrape_live_success(self, mock_get) -> None:
        """Test OLX HTML card extraction."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = MOCK_OLX_HTML
        mock_get.return_value = mock_resp

        scraper = OlxScraper(fallback_enabled=False)
        listings = scraper.fetch_listings(limit=5)
        self.assertEqual(len(listings), 1)

        listing = listings[0]
        self.assertIsInstance(listing, RentalListing)
        self.assertEqual(listing.source, "olx")
        self.assertEqual(listing.price_pln, 3200.0)
        self.assertEqual(listing.latitude, WARSAW_DISTRICT_COORDS["Śródmieście"][0])
        self.assertEqual(listing.longitude, WARSAW_DISTRICT_COORDS["Śródmieście"][1])

    @patch("requests.Session.get")
    def test_immobiliare_scrape_live_success(self, mock_get) -> None:
        """Test Immobiliare.it HTML card extraction."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = MOCK_IMMOBILIARE_HTML
        mock_get.return_value = mock_resp

        scraper = ImmobiliareScraper(fallback_enabled=False)
        listings = scraper.fetch_listings(limit=5)
        self.assertEqual(len(listings), 1)

        listing = listings[0]
        self.assertIsInstance(listing, RentalListing)
        self.assertEqual(listing.source, "immobiliare")
        self.assertEqual(listing.price_eur, 850.0)
        self.assertEqual(listing.area_sqm, 65.0)
        self.assertEqual(listing.rooms, 3)

    @patch("requests.Session.get")
    def test_idealista_scrape_live_success(self, mock_get) -> None:
        """Test Idealista.it HTML card extraction."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = MOCK_IDEALISTA_HTML
        mock_get.return_value = mock_resp

        scraper = IdealistaScraper(fallback_enabled=False)
        listings = scraper.fetch_listings(limit=5)
        self.assertEqual(len(listings), 1)

        listing = listings[0]
        self.assertIsInstance(listing, RentalListing)
        self.assertEqual(listing.source, "idealista")
        self.assertEqual(listing.price_eur, 1100.0)
        self.assertEqual(listing.area_sqm, 52.0)
        self.assertEqual(listing.rooms, 2)

    @patch("requests.Session.get")
    @patch("src.scrapers.sample_loader.load_sample_listings")
    def test_scraper_fallback_on_403(self, mock_sample_loader, mock_get) -> None:
        """Test graceful fallback to sample loader when scraper receives HTTP 403."""
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_get.return_value = mock_resp

        mock_sample_listing = MagicMock(spec=RentalListing)
        mock_sample_listing.id = "sample_wa_01"
        mock_sample_loader.return_value = [mock_sample_listing]

        scraper = OtodomScraper(fallback_enabled=True)
        listings = scraper.fetch_listings(limit=5)
        self.assertEqual(len(listings), 1)
        self.assertEqual(listings[0].id, "sample_wa_01")
        mock_sample_loader.assert_called_once_with(city="Warsaw")

    @patch("requests.Session.get")
    @patch("src.scrapers.sample_loader.load_sample_listings")
    def test_scraper_fallback_on_cloudflare_challenge(self, mock_sample_loader, mock_get) -> None:
        """Test graceful fallback when HTML body contains anti-bot challenge signature."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
        mock_get.return_value = mock_resp

        mock_sample_listing = MagicMock(spec=RentalListing)
        mock_sample_listing.id = "sample_wa_01"
        mock_sample_loader.return_value = [mock_sample_listing]

        scraper = OlxScraper(fallback_enabled=True)
        listings = scraper.fetch_listings(limit=5)
        self.assertEqual(len(listings), 1)
        self.assertEqual(listings[0].id, "sample_wa_01")

    @patch("requests.Session.get")
    @patch("src.scrapers.sample_loader.load_sample_listings")
    def test_scraper_fallback_on_network_timeout(self, mock_sample_loader, mock_get) -> None:
        """Test graceful fallback on network timeout."""
        mock_get.side_effect = requests.exceptions.Timeout("Connection timed out")

        mock_sample_listing = MagicMock(spec=RentalListing)
        mock_sample_listing.id = "sample_ve_01"
        mock_sample_loader.return_value = [mock_sample_listing]

        scraper = ImmobiliareScraper(fallback_enabled=True)
        listings = scraper.fetch_listings(limit=5)
        self.assertEqual(len(listings), 1)
        self.assertEqual(listings[0].id, "sample_ve_01")
        mock_sample_loader.assert_called_once_with(city="Venezia")

    @patch("requests.Session.get")
    def test_scraper_strict_mode_no_fallback(self, mock_get) -> None:
        """Test that scraper raises ScraperBlockedException when fallback is disabled."""
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_get.return_value = mock_resp

        scraper = IdealistaScraper(fallback_enabled=False)
        with self.assertRaises(ScraperBlockedException):
            scraper.fetch_listings(limit=5)

    def test_stealth_headers_generation(self) -> None:
        """Test stealth headers format and regional language matching."""
        scraper_pl = OtodomScraper()
        headers_pl = scraper_pl.get_stealth_headers()
        self.assertIn("User-Agent", headers_pl)
        self.assertIn("Accept-Language", headers_pl)
        self.assertIn("pl-PL", headers_pl["Accept-Language"])
        self.assertIn("google.pl", headers_pl["Referer"])

        scraper_it = ImmobiliareScraper()
        headers_it = scraper_it.get_stealth_headers()
        self.assertIn("it-IT", headers_it["Accept-Language"])
        self.assertIn("google.it", headers_it["Referer"])

    @patch("requests.Session.get")
    def test_warsaw_district_coord_fallback(self, mock_get) -> None:
        """Test that missing coordinates fallback to Warsaw district centroid."""
        html_without_coords = """
        <!DOCTYPE html>
        <html>
        <head>
        <script id="__NEXT_DATA__" type="application/json">
        {
          "props": {
            "pageProps": {
              "data": {
                "searchAds": {
                  "items": [
                    {
                      "id": 99991,
                      "title": "Mieszkanie Wola",
                      "slug": "mieszkanie-wola-99991",
                      "totalPrice": {"value": 3100, "currency": "PLN"},
                      "areaInSquareMeters": 42.0,
                      "roomsNumber": "TWO",
                      "location": {
                        "reverseGeocoding": {"locations": [{"name": "Wola"}]}
                      }
                    }
                  ]
                }
              }
            }
          }
        }
        </script>
        </head>
        <body></body>
        </html>
        """
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html_without_coords
        mock_get.return_value = mock_resp

        scraper = OtodomScraper(fallback_enabled=False)
        listings = scraper.fetch_listings(limit=5)
        self.assertEqual(len(listings), 1)
        listing = listings[0]
        self.assertEqual(listing.latitude, WARSAW_DISTRICT_COORDS["Wola"][0])
        self.assertEqual(listing.longitude, WARSAW_DISTRICT_COORDS["Wola"][1])

    @patch("requests.Session.get")
    def test_subito_scrape_live_success(self, mock_get) -> None:
        """Test Subito extraction from Next.js payload."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = MOCK_SUBITO_NEXT_DATA_HTML
        mock_get.return_value = mock_resp

        scraper = SubitoScraper(fallback_enabled=False)
        listings = scraper.fetch_listings(limit=5)
        self.assertEqual(len(listings), 1)

        listing = listings[0]
        self.assertIsInstance(listing, RentalListing)
        self.assertEqual(listing.id, "subito_667414569")
        self.assertEqual(listing.source, "subito")
        self.assertEqual(listing.country, "Italy")
        self.assertEqual(listing.city, "Venezia")
        self.assertEqual(listing.price_eur, 850.0)
        self.assertIsNone(listing.price_pln)
        self.assertEqual(listing.area_sqm, 65.0)
        self.assertEqual(listing.rooms, 3)
        self.assertEqual(listing.latitude, 45.4925)
        self.assertEqual(listing.longitude, 12.2422)
        self.assertEqual(len(listing.photos), 1)
        self.assertIn("gallery-desktop-2x-auto", listing.photos[0])

    @patch("requests.Session.get")
    def test_olx_scrape_ssr_success(self, mock_get) -> None:
        """Test OLX extraction from __PRERENDERED_STATE__ payload."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = MOCK_OLX_SSR_HTML
        mock_get.return_value = mock_resp

        scraper = OLXScraper(fallback_enabled=False)
        listings = scraper.fetch_listings(limit=5)
        self.assertEqual(len(listings), 1)

        listing = listings[0]
        self.assertIsInstance(listing, RentalListing)
        self.assertEqual(listing.id, "olx_112233")
        self.assertEqual(listing.source, "olx")
        self.assertEqual(listing.price_pln, 3600.0)
        self.assertEqual(listing.area_sqm, 50.0)
        self.assertEqual(listing.rooms, 2)
        self.assertEqual(listing.latitude, WARSAW_DISTRICT_COORDS["Mokotów"][0])
        self.assertEqual(listing.longitude, WARSAW_DISTRICT_COORDS["Mokotów"][1])
        self.assertIn("https://example.com/olx1.jpg", listing.photos)

    def test_stealth_headers_no_brotli(self) -> None:
        """Verify Accept-Encoding does not contain 'br' to prevent Brotli decompression errors."""
        scraper = OtodomScraper()
        headers = scraper.get_stealth_headers()
        self.assertNotIn("br", headers["Accept-Encoding"])
        self.assertIn("gzip", headers["Accept-Encoding"])

    def test_scraper_alias_and_default_fallbacks(self) -> None:
        """Verify OLXScraper is OlxScraper and scrapers default fallback settings."""
        self.assertIs(OLXScraper, OlxScraper)
        immo = ImmobiliareScraper()
        self.assertFalse(immo.fallback_enabled)
        ideal = IdealistaScraper()
        self.assertFalse(ideal.fallback_enabled)
        subito = SubitoScraper()
        self.assertFalse(subito.fallback_enabled)
        olx = OlxScraper()
        self.assertFalse(olx.fallback_enabled)

    def test_modern_browser_ssl_adapter(self) -> None:
        """Verify ModernBrowserSSLAdapter initializes with browser ciphers."""
        adapter = ModernBrowserSSLAdapter()
        self.assertIsNotNone(adapter)
        # Should create poolmanager with ssl_context when initialized
        adapter.init_poolmanager(10, 10)
        self.assertIsNotNone(adapter.ssl_context)


if __name__ == "__main__":

    unittest.main()
