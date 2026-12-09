"""Unit tests for ScraperRegistry."""

import unittest
from src.scrapers.base import BaseScraper
from src.scrapers.registry import ScraperRegistry, register_scraper


class DummyScraper(BaseScraper):
    def __init__(self, timeout: int = 15, fallback_enabled: bool = False, session=None):
        super().__init__(name="dummy", country="Germany", city="Berlin", timeout=timeout, fallback_enabled=fallback_enabled, session=session)

    def _scrape_live(self, limit: int = 10):
        return []


class TestScraperRegistry(unittest.TestCase):
    def setUp(self):
        # Register a test dummy scraper for Germany
        ScraperRegistry.register("de", "dummy_portal")(DummyScraper)

    def test_registered_scrapers_lookup(self):
        scraper_cls = ScraperRegistry.get_scraper_class("de", "dummy_portal")
        self.assertIs(scraper_cls, DummyScraper)

    def test_get_scrapers_for_country(self):
        scrapers = ScraperRegistry.get_scrapers_for_country("de")
        self.assertTrue(len(scrapers) >= 1)
        self.assertEqual(scrapers[0].name, "dummy")
        self.assertEqual(scrapers[0].city, "Berlin")

    def test_poland_scrapers_registered(self):
        portals = ScraperRegistry.get_portals_for_country("pl")
        self.assertIn("otodom", portals)
        self.assertIn("olx", portals)

    def test_italy_scrapers_registered(self):
        portals = ScraperRegistry.get_portals_for_country("it")
        self.assertIn("subito", portals)
        self.assertIn("immobiliare", portals)
        self.assertIn("idealista", portals)

    def test_unknown_country(self):
        scrapers = ScraperRegistry.get_scrapers_for_country("xyz_unknown")
        self.assertEqual(scrapers, [])


if __name__ == "__main__":
    unittest.main()

