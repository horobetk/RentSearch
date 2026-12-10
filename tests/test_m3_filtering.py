"""
Test Suite for Milestone 3: Scraper Pipelines & Query Filters.
Validates:
1. Scraper URL parameterization across portals (Otodom, OLX, Immobiliare, Subito, Idealista)
   for deal_type ('rent', 'buy') and property_type ('apartment', 'house').
2. Scraped RentalListing tagging with deal_type and property_type.
3. SampleListingLoader filtering behavior for all combinations of deal_type and property_type.
4. UserPreferences.matches_pre_filter logic for deal_type, property_type, and boundary_polygon.
"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from src.config.user_preferences import UserPreferences
from src.models.listing import RentalListing
from src.scrapers.base import BaseScraper
from src.scrapers.idealista import IdealistaScraper
from src.scrapers.immobiliare import ImmobiliareScraper
from src.scrapers.olx import OlxScraper
from src.scrapers.otodom import OtodomScraper
from src.scrapers.sample_loader import SampleListingLoader, load_sample_listings
from src.scrapers.subito import SubitoScraper


class TestScraperURLParameterization(unittest.TestCase):
    """Verifies URL generation logic across all scrapers for deal_type and property_type."""

    def test_otodom_url_builder(self) -> None:
        scraper = OtodomScraper(fallback_enabled=False)

        # Rent / Apartment
        url_rent_apt = scraper.build_url(deal_type="rent", property_type="apartment")
        self.assertIn("/wynajem/", url_rent_apt)
        self.assertIn("/mieszkanie/", url_rent_apt)

        # Buy / Apartment
        url_buy_apt = scraper.build_url(deal_type="buy", property_type="apartment")
        self.assertIn("/sprzedaz/", url_buy_apt)
        self.assertIn("/mieszkanie/", url_buy_apt)

        # Rent / House
        url_rent_house = scraper.build_url(deal_type="rent", property_type="house")
        self.assertIn("/wynajem/", url_rent_house)
        self.assertIn("/dom/", url_rent_house)

        # Buy / House
        url_buy_house = scraper.build_url(deal_type="buy", property_type="house")
        self.assertIn("/sprzedaz/", url_buy_house)
        self.assertIn("/dom/", url_buy_house)

    def test_olx_url_builder(self) -> None:
        scraper = OlxScraper(fallback_enabled=False)

        # Rent / Apartment
        url_rent_apt = scraper.build_url(deal_type="rent", property_type="apartment")
        self.assertIn("/mieszkania/", url_rent_apt)
        self.assertIn("/wynajem/", url_rent_apt)

        # Buy / Apartment
        url_buy_apt = scraper.build_url(deal_type="buy", property_type="apartment")
        self.assertIn("/mieszkania/", url_buy_apt)
        self.assertIn("/sprzedaz/", url_buy_apt)

        # Rent / House
        url_rent_house = scraper.build_url(deal_type="rent", property_type="house")
        self.assertIn("/domy/", url_rent_house)
        self.assertIn("/wynajem/", url_rent_house)

        # Buy / House
        url_buy_house = scraper.build_url(deal_type="buy", property_type="house")
        self.assertIn("/domy/", url_buy_house)
        self.assertIn("/sprzedaz/", url_buy_house)

    def test_immobiliare_url_builder(self) -> None:
        scraper = ImmobiliareScraper(fallback_enabled=False)

        # Rent
        url_rent = scraper.build_url(deal_type="rent", property_type="apartment")
        self.assertIn("/affitto-case/", url_rent)

        # Buy
        url_buy = scraper.build_url(deal_type="buy", property_type="apartment")
        self.assertIn("/vendita-case/", url_buy)

        # Rent / House
        url_rent_house = scraper.build_url(deal_type="rent", property_type="house")
        self.assertIn("/affitto-case/", url_rent_house)
        self.assertIn("tipoProprieta=case", url_rent_house)

        # Buy / House
        url_buy_house = scraper.build_url(deal_type="buy", property_type="house")
        self.assertIn("/vendita-case/", url_buy_house)
        self.assertIn("tipoProprieta=case", url_buy_house)

    def test_subito_url_builder(self) -> None:
        scraper = SubitoScraper(fallback_enabled=False)

        # Rent / Apartment
        url_rent_apt = scraper.build_url(deal_type="rent", property_type="apartment")
        self.assertIn("/affitto/", url_rent_apt)
        self.assertIn("/appartamenti/", url_rent_apt)

        # Buy / Apartment
        url_buy_apt = scraper.build_url(deal_type="buy", property_type="apartment")
        self.assertIn("/vendita/", url_buy_apt)
        self.assertIn("/appartamenti/", url_buy_apt)

        # Rent / House
        url_rent_house = scraper.build_url(deal_type="rent", property_type="house")
        self.assertIn("/affitto/", url_rent_house)
        self.assertIn("/ville-singole-e-a-schiera/", url_rent_house)

        # Buy / House
        url_buy_house = scraper.build_url(deal_type="buy", property_type="house")
        self.assertIn("/vendita/", url_buy_house)
        self.assertIn("/ville-singole-e-a-schiera/", url_buy_house)

    def test_idealista_url_builder(self) -> None:
        scraper = IdealistaScraper(fallback_enabled=False)

        # Rent / Apartment
        url_rent_apt = scraper.build_url(deal_type="rent", property_type="apartment")
        self.assertIn("/affitto-case/", url_rent_apt)

        # Buy / Apartment
        url_buy_apt = scraper.build_url(deal_type="buy", property_type="apartment")
        self.assertIn("/vendita-case/", url_buy_apt)

        # Rent / House
        url_rent_house = scraper.build_url(deal_type="rent", property_type="house")
        self.assertIn("/affitto-case/", url_rent_house)
        self.assertIn("case-indipendenti", url_rent_house)

        # Buy / House
        url_buy_house = scraper.build_url(deal_type="buy", property_type="house")
        self.assertIn("/vendita-case/", url_buy_house)
        self.assertIn("case-indipendenti", url_buy_house)


class TestScraperParsedListingTagging(unittest.TestCase):
    """Verifies that parsed listings are correctly tagged with deal_type and property_type."""

    @patch("requests.Session.get")
    def test_otodom_listing_tagging(self, mock_get) -> None:
        html = """
        <html><body>
        <script id="__NEXT_DATA__" type="application/json">
        {
          "props": {
            "pageProps": {
              "data": {
                "searchAds": {
                  "items": [
                    {
                      "id": 9991,
                      "title": "Dom na sprzedaż Warszawa",
                      "slug": "dom-na-sprzedaz-9991",
                      "totalPrice": {"value": 2500000},
                      "areaInSquareMeters": 180,
                      "roomsNumber": "FOUR",
                      "location": {"coordinates": {"latitude": 52.20, "longitude": 21.05}}
                    }
                  ]
                }
              }
            }
          }
        }
        </script>
        </body></html>
        """
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html
        mock_get.return_value = mock_resp

        scraper = OtodomScraper(fallback_enabled=False)
        listings = scraper.fetch_listings(deal_type="buy", property_type="house", limit=1)
        self.assertEqual(len(listings), 1)
        self.assertEqual(listings[0].deal_type, "buy")
        self.assertEqual(listings[0].property_type, "house")

    @patch("requests.Session.get")
    def test_subito_listing_tagging(self, mock_get) -> None:
        html = """
        <html><body>
        <script id="__NEXT_DATA__" type="application/json">
        {
          "props": {
            "pageProps": {
              "initialState": {
                "items": {
                  "originalList": [
                    {
                      "id": 8881,
                      "urn": "subito:ad:8881",
                      "subject": "Villa con parco a Mestre",
                      "features": {
                        "/price": {"values": [{"key": "650000"}]},
                        "/size": {"values": [{"key": "240"}]},
                        "/room": {"values": [{"key": "5"}]}
                      },
                      "geo": {"map": {"latitude": 45.50, "longitude": 12.25}}
                    }
                  ]
                }
              }
            }
          }
        }
        </script>
        </body></html>
        """
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html
        mock_get.return_value = mock_resp

        scraper = SubitoScraper(fallback_enabled=False)
        listings = scraper.fetch_listings(deal_type="buy", property_type="house", limit=1)
        self.assertEqual(len(listings), 1)
        self.assertEqual(listings[0].deal_type, "buy")
        self.assertEqual(listings[0].property_type, "house")


class TestSampleListingLoaderFiltering(unittest.TestCase):
    """Verifies SampleListingLoader filtering across deal_type and property_type combinations."""

    def setUp(self) -> None:
        self.loader = SampleListingLoader()

    def test_load_all_rent_apartments(self) -> None:
        listings = self.loader.load_all(deal_type="rent", property_type="apartment")
        self.assertGreaterEqual(len(listings), 6)  # 3 in Warsaw, 3 in Venezia
        for l in listings:
            self.assertEqual(l.deal_type, "rent")
            self.assertEqual(l.property_type, "apartment")

    def test_load_all_buy_apartments(self) -> None:
        listings = self.loader.load_all(deal_type="buy", property_type="apartment")
        self.assertGreaterEqual(len(listings), 2)  # 1 in Warsaw, 1 in Venezia
        for l in listings:
            self.assertEqual(l.deal_type, "buy")
            self.assertEqual(l.property_type, "apartment")

    def test_load_all_rent_houses(self) -> None:
        listings = self.loader.load_all(deal_type="rent", property_type="house")
        self.assertGreaterEqual(len(listings), 2)  # 1 in Warsaw, 1 in Venezia
        for l in listings:
            self.assertEqual(l.deal_type, "rent")
            self.assertEqual(l.property_type, "house")

    def test_load_all_buy_houses(self) -> None:
        listings = self.loader.load_all(deal_type="buy", property_type="house")
        self.assertGreaterEqual(len(listings), 2)  # 1 in Warsaw, 1 in Venezia
        for l in listings:
            self.assertEqual(l.deal_type, "buy")
            self.assertEqual(l.property_type, "house")

    def test_load_all_combinations_with_all(self) -> None:
        listings = self.loader.load_all(deal_type="all", property_type="all")
        self.assertGreaterEqual(len(listings), 12)  # 6 Warsaw + 6 Venezia
        deal_types = {l.deal_type for l in listings}
        prop_types = {l.property_type for l in listings}
        self.assertEqual(deal_types, {"rent", "buy"})
        self.assertEqual(prop_types, {"apartment", "house"})

    def test_fetch_listings_city_and_type_filters(self) -> None:
        warsaw_buy = self.loader.fetch_listings(city="warsaw", deal_type="buy", property_type="all")
        self.assertGreaterEqual(len(warsaw_buy), 2)
        for l in warsaw_buy:
            self.assertEqual(l.country, "Poland")
            self.assertEqual(l.deal_type, "buy")

        venezia_house = self.loader.fetch_listings(city="venezia", deal_type="all", property_type="house")
        self.assertGreaterEqual(len(venezia_house), 2)
        for l in venezia_house:
            self.assertEqual(l.country, "Italy")
            self.assertEqual(l.property_type, "house")


class TestUserPreferencesPreFilter(unittest.TestCase):
    """Verifies UserPreferences.matches_pre_filter with deal_type, property_type, and boundary_polygon."""

    def test_deal_type_filter(self) -> None:
        # Default prefs is "rent"
        prefs_rent = UserPreferences(chat_id="u1", deal_type="rent")
        listing_rent = {"city": "warsaw", "deal_type": "rent", "property_type": "apartment", "price_pln": 3000.0}
        listing_buy = {"city": "warsaw", "deal_type": "buy", "property_type": "apartment", "price_pln": 1000000.0}

        self.assertTrue(prefs_rent.matches_pre_filter(listing_rent))
        self.assertFalse(prefs_rent.matches_pre_filter(listing_buy))

        # Prefs set to "buy"
        prefs_buy = UserPreferences(chat_id="u2", deal_type="buy", max_price=2000000.0)
        self.assertFalse(prefs_buy.matches_pre_filter(listing_rent))
        self.assertTrue(prefs_buy.matches_pre_filter(listing_buy))

        # Prefs set to "all"
        prefs_all = UserPreferences(chat_id="u3", deal_type="all", max_price=2000000.0)
        self.assertTrue(prefs_all.matches_pre_filter(listing_rent))
        self.assertTrue(prefs_all.matches_pre_filter(listing_buy))

    def test_property_type_filter(self) -> None:
        prefs_apt = UserPreferences(chat_id="u1", property_type="apartment")
        listing_apt = {"city": "warsaw", "deal_type": "rent", "property_type": "apartment", "price_pln": 3000.0}
        listing_house = {"city": "warsaw", "deal_type": "rent", "property_type": "house", "price_pln": 4000.0}

        self.assertTrue(prefs_apt.matches_pre_filter(listing_apt))
        self.assertFalse(prefs_apt.matches_pre_filter(listing_house))

        prefs_house = UserPreferences(chat_id="u2", property_type="house")
        self.assertFalse(prefs_house.matches_pre_filter(listing_apt))
        self.assertTrue(prefs_house.matches_pre_filter(listing_house))

        prefs_all = UserPreferences(chat_id="u3", property_type="all")
        self.assertTrue(prefs_all.matches_pre_filter(listing_apt))
        self.assertTrue(prefs_all.matches_pre_filter(listing_house))

    def test_boundary_polygon_filter(self) -> None:
        # Polygon roughly enclosing Warsaw Śródmieście
        srodmiescie_poly = [
            [52.215, 20.995],
            [52.245, 20.995],
            [52.245, 21.035],
            [52.215, 21.035],
        ]
        prefs_poly = UserPreferences(
            chat_id="u_poly",
            city="warsaw",
            boundary_polygon=srodmiescie_poly,
        )

        # Center point inside polygon (PKiN area: 52.2318, 21.0060)
        inside_listing = {
            "city": "warsaw",
            "latitude": 52.2318,
            "longitude": 21.0060,
            "deal_type": "rent",
            "property_type": "apartment",
            "price_pln": 3500.0,
        }
        self.assertTrue(prefs_poly.matches_pre_filter(inside_listing))

        # Outside point (Wilanów area: 52.1645, 21.0850)
        outside_listing = {
            "city": "warsaw",
            "latitude": 52.1645,
            "longitude": 21.0850,
            "deal_type": "rent",
            "property_type": "apartment",
            "price_pln": 3500.0,
        }
        self.assertFalse(prefs_poly.matches_pre_filter(outside_listing))

        # Missing coordinates
        no_coord_listing = {
            "city": "warsaw",
            "latitude": None,
            "longitude": None,
            "deal_type": "rent",
            "property_type": "apartment",
            "price_pln": 3500.0,
        }
        self.assertFalse(prefs_poly.matches_pre_filter(no_coord_listing))

        # When boundary_polygon is None, coordinates are ignored
        prefs_no_poly = UserPreferences(chat_id="u_no_poly", city="warsaw", boundary_polygon=None)
        self.assertTrue(prefs_no_poly.matches_pre_filter(inside_listing))
        self.assertTrue(prefs_no_poly.matches_pre_filter(outside_listing))
        self.assertTrue(prefs_no_poly.matches_pre_filter(no_coord_listing))

    def test_combined_pre_filters_with_rentallisting_model(self) -> None:
        poly = [
            [52.20, 20.95],
            [52.26, 20.95],
            [52.26, 21.05],
            [52.20, 21.05],
        ]
        prefs = UserPreferences(
            chat_id="u_combo",
            city="warsaw",
            max_price=6000.0,
            deal_type="rent",
            property_type="apartment",
            boundary_polygon=poly,
        )

        # Fully matching listing
        matching_listing = RentalListing(
            id="wa_match",
            source="otodom",
            country="Poland",
            city="Warsaw",
            title="Apartament Centrum",
            url="https://example.com/match",
            price_pln=4500.0,
            area_sqm=50.0,
            rooms=2,
            latitude=52.23,
            longitude=21.00,
            description="Opis",
            deal_type="rent",
            property_type="apartment",
        )
        self.assertTrue(prefs.matches_pre_filter(matching_listing))

        # Mismatch deal_type
        buy_listing = matching_listing.model_copy(update={"deal_type": "buy"})
        self.assertFalse(prefs.matches_pre_filter(buy_listing))

        # Mismatch property_type
        house_listing = matching_listing.model_copy(update={"property_type": "house"})
        self.assertFalse(prefs.matches_pre_filter(house_listing))

        # Mismatch polygon (far away)
        far_listing = matching_listing.model_copy(update={"latitude": 52.35, "longitude": 21.15})
        self.assertFalse(prefs.matches_pre_filter(far_listing))

        # Over budget
        expensive_listing = matching_listing.model_copy(update={"price_pln": 8000.0})
        self.assertFalse(prefs.matches_pre_filter(expensive_listing))


if __name__ == "__main__":
    unittest.main()
