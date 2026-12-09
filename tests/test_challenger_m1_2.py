"""
Adversarial Challenger Test Suite for Milestone 2 (Challenger M1.2).
Stress-tests scraper edge cases, anti-bot challenge evasion, strict vs fallback modes,
malformed JSON payloads, and network error resilience across all scrapers.
"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch
import requests

from src.models.listing import RentalListing
from src.scrapers.base import BaseScraper, ScraperBlockedException
from src.scrapers.olx import OlxScraper, OLXScraper
from src.scrapers.subito import SubitoScraper
from src.scrapers.otodom import OtodomScraper
from src.scrapers.immobiliare import ImmobiliareScraper
from src.scrapers.idealista import IdealistaScraper


class TestScraperNetworkAdversarial(unittest.TestCase):
    """Adversarial testing of scraper network error handling and challenge detection."""

    def setUp(self) -> None:
        self.sleep_patcher = patch("time.sleep", return_value=None)
        self.sleep_patcher.start()

    def tearDown(self) -> None:
        self.sleep_patcher.stop()

    @patch("requests.Session.get")
    def test_strict_mode_raises_on_403(self, mock_get) -> None:
        """When fallback_enabled=False, scrapers must raise ScraperBlockedException on 403."""
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_get.return_value = mock_resp

        scrapers = [
            OlxScraper(fallback_enabled=False),
            SubitoScraper(fallback_enabled=False),
            ImmobiliareScraper(fallback_enabled=False),
            IdealistaScraper(fallback_enabled=False),
        ]
        for scraper in scrapers:
            with self.subTest(scraper=scraper.name):
                with self.assertRaises(ScraperBlockedException):
                    scraper.fetch_listings(limit=5)

    @patch("requests.Session.get")
    def test_strict_mode_raises_on_429(self, mock_get) -> None:
        """When fallback_enabled=False, scrapers must raise ScraperBlockedException on 429."""
        mock_resp = MagicMock()
        mock_resp.status_code = 429
        mock_get.return_value = mock_resp

        scrapers = [
            OlxScraper(fallback_enabled=False),
            SubitoScraper(fallback_enabled=False),
        ]
        for scraper in scrapers:
            with self.subTest(scraper=scraper.name):
                with self.assertRaises(ScraperBlockedException):
                    scraper.fetch_listings(limit=5)

    @patch("requests.Session.get")
    def test_challenge_signature_detection_strict(self, mock_get) -> None:
        """When response body contains challenge signature, strict mode raises ScraperBlockedException."""
        signatures = [
            "challenges.cloudflare.com",
            "geo.captcha-delivery.com",
            "protected by datadome",
            "<title>just a moment...</title>",
        ]
        for sig in signatures:
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.text = f"<html><body><p>{sig}</p></body></html>"
            mock_get.return_value = mock_resp

            scraper = SubitoScraper(fallback_enabled=False)
            with self.subTest(signature=sig):
                with self.assertRaises(ScraperBlockedException):
                    scraper.fetch_listings(limit=5)

    @patch("requests.Session.get")
    @patch("src.scrapers.sample_loader.load_sample_listings")
    def test_fallback_mode_returns_sample_on_block(self, mock_sample_loader, mock_get) -> None:
        """When fallback_enabled=True, scrapers fall back gracefully to sample loader."""
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_get.return_value = mock_resp

        sample_dummy = MagicMock(spec=RentalListing)
        sample_dummy.id = "sample_test_01"
        mock_sample_loader.return_value = [sample_dummy]

        scraper = SubitoScraper(fallback_enabled=True)
        res = scraper.fetch_listings(limit=5)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].id, "sample_test_01")
        mock_sample_loader.assert_called_with(city="Venezia")


class TestScraperMalformedPayloadAdversarial(unittest.TestCase):
    """Adversarial testing of malformed, corrupt, or incomplete payloads."""

    def setUp(self) -> None:
        self.sleep_patcher = patch("time.sleep", return_value=None)
        self.sleep_patcher.start()

    def tearDown(self) -> None:
        self.sleep_patcher.stop()

    @patch("requests.Session.get")
    def test_olx_corrupt_json_fallback(self, mock_get) -> None:
        """When OLX SSR payload contains corrupted JSON, scraper safely falls back to HTML parsing."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "<html><script>window.__PRERENDERED_STATE__ = {CORRUPT_NOT_JSON}</script></html>"
        mock_get.return_value = mock_resp

        scraper = OlxScraper(fallback_enabled=False)
        listings = scraper.fetch_listings(limit=5)
        self.assertEqual(listings, [])

    @patch("requests.Session.get")
    def test_subito_corrupt_next_data_fallback(self, mock_get) -> None:
        """When Subito NEXT_DATA contains broken JSON, scraper returns empty list or falls back to HTML."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "<html><script id='__NEXT_DATA__' type='application/json'>{broken_json</script></html>"
        mock_get.return_value = mock_resp

        scraper = SubitoScraper(fallback_enabled=False)
        listings = scraper.fetch_listings(limit=5)
        self.assertEqual(listings, [])

    @patch("requests.Session.get")
    def test_olx_skips_ads_without_price(self, mock_get) -> None:
        """OLX scraper must skip ads with missing or zero price."""
        ads_payload = [
            {"id": 201, "title": "Brak ceny", "price": {}},
            {"id": 202, "title": "Prawidłowa cena", "price": {"regularPrice": {"value": 2500}}, "location": {}},
        ]
        html = f"""
        <html><head><script>
        window.__PRERENDERED_STATE__= "{str(ads_payload).replace("'", '"')}";
        </script></head><body></body></html>
        """
        # Proper JSON format for state
        import json
        state = {"listing": {"listing": {"ads": ads_payload}}}
        html = f"<html><script>window.__PRERENDERED_STATE__= \"{json.dumps(state).replace('\"', '\\\"')}\"</script></html>"

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html
        mock_get.return_value = mock_resp

        scraper = OlxScraper(fallback_enabled=False)
        listings = scraper.fetch_listings(limit=5)
        self.assertEqual(len(listings), 1)
        self.assertEqual(listings[0].id, "olx_202")
        self.assertEqual(listings[0].price_pln, 2500.0)

    @patch("requests.Session.get")
    def test_limit_enforcement(self, mock_get) -> None:
        """Verify scraper strictly enforces the limit parameter."""
        import json
        ads = [
            {"id": i, "title": f"Mieszkanie {i}", "price": {"value": 2000 + i * 100}, "location": {}}
            for i in range(10)
        ]
        state = {"listing": {"ads": ads}}
        html = f"<html><script>window.__PRERENDERED_STATE__= \"{json.dumps(state).replace('\"', '\\\"')}\"</script></html>"

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html
        mock_get.return_value = mock_resp

        scraper = OlxScraper(fallback_enabled=False)
        self.assertEqual(len(scraper.fetch_listings(limit=1)), 1)
        self.assertEqual(len(scraper.fetch_listings(limit=3)), 3)


if __name__ == "__main__":
    unittest.main()
