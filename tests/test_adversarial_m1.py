"""
Empirical Adversarial Test Suite for Milestone 1 (M1.2)
Stress-testing Domain Models, SampleListingLoader, and Scraper Fallback Subsystems.
Tests boundary conditions, malformed payloads, network faults (HTTP 403/429/500),
timeouts, and anti-bot challenge evasion.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
import requests
from pydantic import ValidationError

from src.models.listing import (
    CostBreakdown,
    EnrichedListing,
    GeoEnrichment,
    MultimodalAnalysis,
    RentalListing,
    RenovationGrade,
    PetPolicy,
)
from src.scrapers.base import BaseScraper, ScraperBlockedException
from src.scrapers.idealista import IdealistaScraper
from src.scrapers.immobiliare import ImmobiliareScraper
from src.scrapers.olx import OlxScraper
from src.scrapers.otodom import OtodomScraper
from src.scrapers.sample_loader import SampleListingLoader, load_sample_listings


class TestDomainModelsAdversarial(unittest.TestCase):
    """Adversarial stress-testing of Pydantic domain models."""

    def setUp(self) -> None:
        self.base_warsaw_data = {
            "id": "wa_adv_01",
            "source": "otodom",
            "country": "Poland",
            "city": "Warsaw",
            "title": "Adversarial Warsaw Test Flat",
            "url": "https://www.otodom.pl/pl/oferta/adv_01",
            "price_pln": 3200.0,
            "area_sqm": 45.0,
            "rooms": 2,
            "latitude": 52.23,
            "longitude": 21.01,
            "description": "Standard test description",
            "photos": ["https://example.com/photo1.jpg"],
        }

        self.base_venezia_data = {
            "id": "ve_adv_01",
            "source": "immobiliare",
            "country": "Italy",
            "city": "Venezia",
            "title": "Adversarial Venezia Test Flat",
            "url": "https://www.immobiliare.it/annunci/adv_01",
            "price_eur": 950.0,
            "area_sqm": 60.0,
            "rooms": 3,
            "latitude": 45.49,
            "longitude": 12.24,
            "description": "Standard test description",
            "photos": ["https://example.com/photo2.jpg"],
        }

    # 1. Negative Prices
    def test_negative_price_pln_rejected(self) -> None:
        """Ensure negative price_pln is rejected by Pydantic validation."""
        for bad_price in [-0.01, -1.0, -100.0, -999999.0]:
            payload = dict(self.base_warsaw_data, price_pln=bad_price)
            with self.assertRaises(ValidationError, msg=f"Should reject price_pln={bad_price}"):
                RentalListing(**payload)

    def test_negative_price_eur_rejected(self) -> None:
        """Ensure negative price_eur is rejected by Pydantic validation."""
        for bad_price in [-0.01, -1.0, -500.0, -10000.0]:
            payload = dict(self.base_venezia_data, price_eur=bad_price)
            with self.assertRaises(ValidationError, msg=f"Should reject price_eur={bad_price}"):
                RentalListing(**payload)

    def test_negative_admin_fee_rejected(self) -> None:
        """Ensure negative admin_fee is rejected."""
        for bad_fee in [-0.01, -10.0, -500.0]:
            payload = dict(self.base_warsaw_data, admin_fee=bad_fee)
            with self.assertRaises(ValidationError, msg=f"Should reject admin_fee={bad_fee}"):
                RentalListing(**payload)

    # 2. Area and Room Boundaries
    def test_zero_and_negative_area_rejected(self) -> None:
        """Ensure area_sqm <= 0 is strictly rejected (gt=0 requirement)."""
        for bad_area in [0.0, -0.001, -10.0, -100.0]:
            payload = dict(self.base_warsaw_data, area_sqm=bad_area)
            with self.assertRaises(ValidationError, msg=f"Should reject area_sqm={bad_area}"):
                RentalListing(**payload)

    def test_zero_and_negative_rooms_rejected(self) -> None:
        """Ensure rooms < 1 is strictly rejected (ge=1 requirement)."""
        for bad_rooms in [0, -1, -5]:
            payload = dict(self.base_warsaw_data, rooms=bad_rooms)
            with self.assertRaises(ValidationError, msg=f"Should reject rooms={bad_rooms}"):
                RentalListing(**payload)

    # 3. Coordinate Boundaries
    def test_latitude_out_of_bounds_rejected(self) -> None:
        """Ensure latitude outside [-90.0, 90.0] is rejected."""
        for bad_lat in [90.0001, 91.0, 150.0, -90.0001, -91.0, -120.0]:
            payload = dict(self.base_warsaw_data, latitude=bad_lat)
            with self.assertRaises(ValidationError, msg=f"Should reject latitude={bad_lat}"):
                RentalListing(**payload)

    def test_longitude_out_of_bounds_rejected(self) -> None:
        """Ensure longitude outside [-180.0, 180.0] is rejected."""
        for bad_lon in [180.0001, 181.0, 300.0, -180.0001, -181.0, -250.0]:
            payload = dict(self.base_warsaw_data, longitude=bad_lon)
            with self.assertRaises(ValidationError, msg=f"Should reject longitude={bad_lon}"):
                RentalListing(**payload)

    # 4. Mandatory String Fields Strict Validation
    def test_mandatory_string_fields_cannot_be_empty_or_whitespace(self) -> None:
        """Ensure mandatory string fields reject empty or whitespace-only inputs."""
        mandatory_fields = ["id", "source", "country", "city", "title", "url"]
        whitespace_variants = ["", " ", "   ", "\t", "\n", " \t \n "]

        for field in mandatory_fields:
            for variant in whitespace_variants:
                payload = dict(self.base_warsaw_data, **{field: variant})
                with self.assertRaises(ValidationError, msg=f"Field '{field}' with value '{repr(variant)}' must fail"):
                    RentalListing(**payload)

    def test_none_for_required_fields_rejected(self) -> None:
        """Ensure None passed to required fields triggers ValidationError."""
        for field in ["id", "source", "country", "city", "title", "url", "area_sqm", "rooms", "latitude", "longitude", "description"]:
            payload = dict(self.base_warsaw_data, **{field: None})
            with self.assertRaises(ValidationError, msg=f"Field '{field}' as None must fail"):
                RentalListing(**payload)

    # 5. Currency and Country Cross-Validation
    def test_poland_requires_pln_price(self) -> None:
        """Poland listing without price_pln and without price_eur must fail."""
        payload = dict(self.base_warsaw_data, price_pln=None, price_eur=None)
        with self.assertRaises(ValidationError):
            RentalListing(**payload)

    def test_italy_requires_eur_price(self) -> None:
        """Italy listing without price_eur and without price_pln must fail."""
        payload = dict(self.base_venezia_data, price_eur=None, price_pln=None)
        with self.assertRaises(ValidationError):
            RentalListing(**payload)

    def test_cross_currency_automatic_conversion(self) -> None:
        """Poland listing with EUR price converts cleanly to approximate PLN."""
        payload_pl = dict(self.base_warsaw_data, price_pln=None, price_eur=1000.0)
        listing_pl = RentalListing(**payload_pl)
        self.assertEqual(listing_pl.price_pln, 4300.0)
        self.assertEqual(listing_pl.currency, "PLN")
        self.assertEqual(listing_pl.effective_price, 4300.0)

        payload_it = dict(self.base_venezia_data, price_eur=None, price_pln=4300.0)
        listing_it = RentalListing(**payload_it)
        self.assertEqual(listing_it.price_eur, 1000.0)
        self.assertEqual(listing_it.currency, "EUR")
        self.assertEqual(listing_it.effective_price, 1000.0)

    def test_italy_with_both_prices_must_prioritize_eur(self) -> None:
        """Listing in Italy with both price_eur and price_pln must have currency EUR and effective_price price_eur."""
        payload = dict(self.base_venezia_data, price_eur=1200.0, price_pln=5160.0)
        listing = RentalListing(**payload)
        self.assertEqual(listing.currency, "EUR")
        self.assertEqual(listing.effective_price, 1200.0)

    # 6. Composite ID Normalization
    def test_composite_id_idempotence(self) -> None:
        """Composite ID does not double prefix if source already present."""
        data1 = dict(self.base_warsaw_data, id="wa_123", source="otodom")
        self.assertEqual(RentalListing(**data1).composite_id, "otodom:wa_123")

        data2 = dict(self.base_warsaw_data, id="otodom:wa_123", source="otodom")
        self.assertEqual(RentalListing(**data2).composite_id, "otodom:wa_123")

        data3 = dict(self.base_warsaw_data, id="OTODOM:wa_123", source="otodom")
        self.assertEqual(RentalListing(**data3).composite_id, "otodom:wa_123")

    # 7. Sub-model Stress: CostBreakdown, GeoEnrichment, MultimodalAnalysis
    def test_cost_breakdown_adversarial(self) -> None:
        """Ensure CostBreakdown enforces ge=0 across all numeric attributes."""
        valid_cost = {
            "base_rent": 3000.0,
            "admin_fee": 500.0,
            "estimated_utilities": 200.0,
            "true_total_monthly_cost": 3700.0,
            "currency": "PLN",
            "deposit": 3000.0,
        }
        for field in ["base_rent", "admin_fee", "estimated_utilities", "true_total_monthly_cost", "deposit"]:
            bad = dict(valid_cost, **{field: -5.0})
            with self.assertRaises(ValidationError, msg=f"CostBreakdown should reject negative {field}"):
                CostBreakdown(**bad)

    def test_multimodal_analysis_suitability_score_bounds(self) -> None:
        """Ensure MultimodalAnalysis rejects score outside 0-100."""
        valid_ai = {
            "base_rent": 3000.0,
            "admin_fee": 500.0,
            "estimated_utilities": 200.0,
            "true_total_monthly_cost": 3700.0,
            "renovation_grade": "Modern",
            "pet_policy": "Allowed",
            "lease_terms": "Standard 1 year",
            "red_flags": [],
            "suitability_score": 85,
            "summary": "Nice flat",
        }
        for bad_score in [-1, -100, 101, 150, 999]:
            bad = dict(valid_ai, suitability_score=bad_score)
            with self.assertRaises(ValidationError, msg=f"Should reject suitability_score={bad_score}"):
                MultimodalAnalysis(**bad)

    def test_enriched_listing_to_export_row_robustness(self) -> None:
        """Ensure EnrichedListing to_export_row handles None geo/ai gracefully."""
        listing = RentalListing(**self.base_warsaw_data)
        enriched = EnrichedListing(**listing.model_dump(), geo=None, ai=None)
        row = enriched.to_export_row()

        self.assertIsInstance(row, dict)
        self.assertEqual(len(row), 35)
        self.assertEqual(row["id"], "wa_adv_01")
        self.assertEqual(row["hazard_flags"], "Not Evaluated")
        self.assertEqual(row["hazard_count"], 0)
        self.assertEqual(row["red_flags"], "Not Evaluated")
        self.assertIsNone(row["true_monthly_cost"])
        self.assertIsNone(row["suitability_score"])


class TestSampleListingLoaderAdversarial(unittest.TestCase):
    """Adversarial stress-testing of SampleListingLoader."""

    def test_missing_data_directory_raises_filenotfound(self) -> None:
        """Non-existent directory must raise FileNotFoundError on loading."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            non_existent = Path(tmp_dir) / "ghost_folder"
            loader = SampleListingLoader(data_dir=non_existent)
            with self.assertRaises(FileNotFoundError):
                loader.load_warsaw()
            with self.assertRaises(FileNotFoundError):
                loader.load_venezia()

    def test_missing_individual_file_raises_filenotfound(self) -> None:
        """Missing specific city json file must raise FileNotFoundError."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            # Create only warsaw file
            (tmp_path / "sample_listings_warsaw.json").write_text("[]", encoding="utf-8")
            loader = SampleListingLoader(data_dir=tmp_path)
            # Warsaw loads empty list
            self.assertEqual(loader.load_warsaw(), [])
            # Venezia raises FileNotFoundError
            with self.assertRaises(FileNotFoundError):
                loader.load_venezia()

    def test_zero_byte_empty_file_returns_empty_list_without_crash(self) -> None:
        """Completely empty (0 byte) file must return empty list without crashing."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            (tmp_path / "sample_listings_warsaw.json").write_text("", encoding="utf-8")
            (tmp_path / "sample_listings_venezia.json").write_text("", encoding="utf-8")

            loader = SampleListingLoader(data_dir=tmp_path)
            self.assertEqual(loader.load_warsaw(), [])
            self.assertEqual(loader.load_venezia(), [])
            self.assertEqual(loader.load_all(), [])

    def test_whitespace_only_file_returns_empty_list_without_crash(self) -> None:
        """File containing only whitespace/newlines returns empty list without crashing."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            (tmp_path / "sample_listings_warsaw.json").write_text("   \n\t  \r\n   ", encoding="utf-8")
            loader = SampleListingLoader(data_dir=tmp_path)
            self.assertEqual(loader.load_warsaw(), [])

    def test_corrupt_malformed_json_raises_value_error(self) -> None:
        """Syntax errors in JSON file raise descriptive ValueError."""
        corrupt_payloads = [
            "{ unclosed json",
            "[ {'single_quote': 1} ]",
            "[ {\"id\": 1, ",
            "<xml>not json</xml>",
            "NaN",
            "undefined",
        ]
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            warsaw_path = tmp_path / "sample_listings_warsaw.json"
            loader = SampleListingLoader(data_dir=tmp_path)

            for bad_content in corrupt_payloads:
                warsaw_path.write_text(bad_content, encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"Should raise ValueError on: {bad_content}"):
                    loader.load_warsaw()

    def test_non_array_json_root_raises_value_error(self) -> None:
        """JSON where root is not an array (e.g. dict, int, str) raises ValueError."""
        invalid_roots = [
            {"id": "wa_01", "title": "single object"},
            "just a string",
            12345,
            True,
        ]
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            warsaw_path = tmp_path / "sample_listings_warsaw.json"
            loader = SampleListingLoader(data_dir=tmp_path)

            for bad_root in invalid_roots:
                warsaw_path.write_text(json.dumps(bad_root), encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"Should raise ValueError on non-array root: {bad_root}"):
                    loader.load_warsaw()

    def test_partially_corrupted_array_graceful_recovery(self) -> None:
        """
        Adversarial array with 10 elements containing only 2 valid items and 8 malformed items:
        valid items must survive, corrupt items must be discarded without terminating execution.
        """
        mixed_items = [
            # Item 0: VALID Warsaw
            {
                "id": "valid_wa_01",
                "source": "sample",
                "country": "Poland",
                "city": "Warsaw",
                "title": "Valid Warsaw Flat",
                "url": "https://example.com/wa1",
                "price_pln": 3500.0,
                "area_sqm": 50.0,
                "rooms": 2,
                "latitude": 52.23,
                "longitude": 21.01,
                "description": "Good condition",
                "photos": ["https://example.com/1.jpg"],
            },
            # Item 1: Corrupt: None
            None,
            # Item 2: Corrupt: Primitive string
            "Not a dict",
            # Item 3: Corrupt: Missing ID
            {
                "source": "sample",
                "country": "Poland",
                "city": "Warsaw",
                "title": "Missing ID",
                "url": "https://example.com/wa3",
                "price_pln": 3000.0,
                "area_sqm": 40.0,
                "rooms": 2,
                "latitude": 52.23,
                "longitude": 21.01,
                "description": "Desc",
            },
            # Item 4: Corrupt: Negative price
            {
                "id": "bad_price",
                "source": "sample",
                "country": "Poland",
                "city": "Warsaw",
                "title": "Bad Price",
                "url": "https://example.com/wa4",
                "price_pln": -500.0,
                "area_sqm": 40.0,
                "rooms": 2,
                "latitude": 52.23,
                "longitude": 21.01,
                "description": "Desc",
            },
            # Item 5: Corrupt: Invalid Latitude (999.0)
            {
                "id": "bad_lat",
                "source": "sample",
                "country": "Poland",
                "city": "Warsaw",
                "title": "Bad Lat",
                "url": "https://example.com/wa5",
                "price_pln": 3000.0,
                "area_sqm": 40.0,
                "rooms": 2,
                "latitude": 999.0,
                "longitude": 21.01,
                "description": "Desc",
            },
            # Item 6: VALID Warsaw
            {
                "id": "valid_wa_02",
                "source": "sample",
                "country": "Poland",
                "city": "Warsaw",
                "title": "Second Valid Flat",
                "url": "https://example.com/wa6",
                "price_pln": 4200.0,
                "area_sqm": 65.0,
                "rooms": 3,
                "latitude": 52.21,
                "longitude": 20.98,
                "description": "Second good condition",
                "photos": [],
            },
            # Item 7: Corrupt: Zero Area
            {
                "id": "zero_area",
                "source": "sample",
                "country": "Poland",
                "city": "Warsaw",
                "title": "Zero Area",
                "url": "https://example.com/wa7",
                "price_pln": 3000.0,
                "area_sqm": 0.0,
                "rooms": 2,
                "latitude": 52.23,
                "longitude": 21.01,
                "description": "Desc",
            },
            # Item 8: Corrupt: Empty whitespace title
            {
                "id": "empty_title",
                "source": "sample",
                "country": "Poland",
                "city": "Warsaw",
                "title": "    ",
                "url": "https://example.com/wa8",
                "price_pln": 3000.0,
                "area_sqm": 45.0,
                "rooms": 2,
                "latitude": 52.23,
                "longitude": 21.01,
                "description": "Desc",
            },
            # Item 9: Corrupt: Poland with EUR price missing and PLN price None
            {
                "id": "missing_price",
                "source": "sample",
                "country": "Poland",
                "city": "Warsaw",
                "title": "No Price",
                "url": "https://example.com/wa9",
                "price_pln": None,
                "price_eur": None,
                "area_sqm": 45.0,
                "rooms": 2,
                "latitude": 52.23,
                "longitude": 21.01,
                "description": "Desc",
            },
        ]

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            (tmp_path / "sample_listings_warsaw.json").write_text(json.dumps(mixed_items), encoding="utf-8")
            loader = SampleListingLoader(data_dir=tmp_path)

            loaded = loader.load_warsaw()
            self.assertEqual(len(loaded), 2)
            self.assertEqual(loaded[0].id, "valid_wa_01")
            self.assertEqual(loaded[1].id, "valid_wa_02")

    def test_city_alias_and_unknown_city_handling(self) -> None:
        """Verify city normalization resilience and fallback on unknown city."""
        loader = SampleListingLoader()
        # Known aliases
        self.assertGreaterEqual(len(loader.fetch_listings(city="WARSZAWA")), 3)
        self.assertGreaterEqual(len(loader.fetch_listings(city="mestre")), 3)
        self.assertGreaterEqual(len(loader.fetch_listings(city="all")), 6)
        self.assertGreaterEqual(len(loader.fetch_listings(city="")), 6)

        # Completely unknown city should fallback to all without crashing
        unknown_res = loader.fetch_listings(city="RandomUnknownCity12345")
        self.assertGreaterEqual(len(unknown_res), 6)


class TestScraperFallbackAdversarial(unittest.TestCase):
    """Adversarial stress-testing of Scraper Fallbacks across HTTP 403, 429, 500, timeouts, and network faults."""

    def setUp(self) -> None:
        self.sleep_patcher = patch("time.sleep", return_value=None)
        self.sleep_patcher.start()
        self.scrapers = [
            OtodomScraper(fallback_enabled=True),
            OlxScraper(fallback_enabled=True),
            ImmobiliareScraper(fallback_enabled=True),
            IdealistaScraper(fallback_enabled=True),
        ]

    def tearDown(self) -> None:
        self.sleep_patcher.stop()

    # 1. HTTP 403 Forbidden on all scrapers
    @patch("requests.Session.get")
    def test_all_scrapers_fallback_on_http_403(self, mock_get) -> None:
        """Simulate HTTP 403 Forbidden across all scrapers; must return verified sample listings."""
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_get.return_value = mock_resp

        for scraper in self.scrapers:
            with self.subTest(scraper=scraper.name):
                listings = scraper.fetch_listings(limit=3)
                self.assertGreaterEqual(len(listings), 1, f"Scraper {scraper.name} failed to return fallback listings")
                for item in listings:
                    self.assertIsInstance(item, RentalListing)
                    self.assertIn(item.country, ["Poland", "Italy"])

    # 2. HTTP 429 Too Many Requests on all scrapers
    @patch("requests.Session.get")
    def test_all_scrapers_fallback_on_http_429(self, mock_get) -> None:
        """Simulate HTTP 429 Rate Limited; must return verified sample listings."""
        mock_resp = MagicMock()
        mock_resp.status_code = 429
        mock_get.return_value = mock_resp

        for scraper in self.scrapers:
            with self.subTest(scraper=scraper.name):
                listings = scraper.fetch_listings(limit=2)
                self.assertGreaterEqual(len(listings), 1)
                self.assertIsInstance(listings[0], RentalListing)

    # 3. HTTP 500 Internal Server Error
    @patch("requests.Session.get")
    def test_all_scrapers_fallback_on_http_500(self, mock_get) -> None:
        """Simulate HTTP 500 Server Error; must return verified sample listings."""
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        http_error = requests.exceptions.HTTPError("500 Server Error: Internal Server Error")
        mock_resp.raise_for_status.side_effect = http_error
        mock_get.return_value = mock_resp

        for scraper in self.scrapers:
            with self.subTest(scraper=scraper.name):
                listings = scraper.fetch_listings(limit=2)
                self.assertGreaterEqual(len(listings), 1)
                self.assertIsInstance(listings[0], RentalListing)

    # 4. HTTP 502, 503, 504 Gateway & Service Errors
    @patch("requests.Session.get")
    def test_all_scrapers_fallback_on_gateway_errors(self, mock_get) -> None:
        """Simulate 502, 503, 504 status codes; must return sample listings."""
        for status in [502, 503, 504]:
            mock_resp = MagicMock()
            mock_resp.status_code = status
            mock_resp.raise_for_status.side_effect = requests.exceptions.HTTPError(f"{status} Error")
            mock_get.return_value = mock_resp

            for scraper in self.scrapers:
                with self.subTest(scraper=scraper.name, status=status):
                    listings = scraper.fetch_listings(limit=2)
                    self.assertGreaterEqual(len(listings), 1)

    # 5. Connection Timeout
    @patch("requests.Session.get")
    def test_all_scrapers_fallback_on_connect_timeout(self, mock_get) -> None:
        """Simulate ConnectTimeout; must gracefully fallback."""
        mock_get.side_effect = requests.exceptions.ConnectTimeout("HTTPSConnectionPool: Connect timed out")

        for scraper in self.scrapers:
            with self.subTest(scraper=scraper.name):
                listings = scraper.fetch_listings(limit=2)
                self.assertGreaterEqual(len(listings), 1)

    # 6. Read Timeout
    @patch("requests.Session.get")
    def test_all_scrapers_fallback_on_read_timeout(self, mock_get) -> None:
        """Simulate ReadTimeout; must gracefully fallback."""
        mock_get.side_effect = requests.exceptions.ReadTimeout("Read timed out (15s)")

        for scraper in self.scrapers:
            with self.subTest(scraper=scraper.name):
                listings = scraper.fetch_listings(limit=2)
                self.assertGreaterEqual(len(listings), 1)

    # 7. Network Connection & SSL Errors
    @patch("requests.Session.get")
    def test_all_scrapers_fallback_on_connection_and_ssl_errors(self, mock_get) -> None:
        """Simulate ConnectionError and SSLError; must gracefully fallback."""
        for error in [
            requests.exceptions.ConnectionError("Failed to establish a new connection: [Errno 11001] getaddrinfo failed"),
            requests.exceptions.SSLError("SSL: CERTIFICATE_VERIFY_FAILED certificate verify failed"),
        ]:
            mock_get.side_effect = error
            for scraper in self.scrapers:
                with self.subTest(scraper=scraper.name, error=type(error).__name__):
                    listings = scraper.fetch_listings(limit=2)
                    self.assertGreaterEqual(len(listings), 1)

    # 8. Anti-Bot Challenge Signatures in HTTP 200 Body
    @patch("requests.Session.get")
    def test_anti_bot_challenge_signatures_in_200_body(self, mock_get) -> None:
        """Simulate 200 OK responses with Cloudflare, DataDome, and CAPTCHA challenge pages."""
        challenge_bodies = [
            "<html><head><title>Just a moment...</title></head><body>challenges.cloudflare.com</body></html>",
            "<html><body><div>attention required! | cloudflare</div></body></html>",
            "<html><body><script src='https://geo.captcha-delivery.com/captcha/captcha.js'></script></body></html>",
            "<html><body><h1>Protected by DataDome</h1><p>Access to this page has been denied.</p></body></html>",
            "<html><body><p>Unusual traffic from your computer network detected.</p></body></html>",
        ]

        for body in challenge_bodies:
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.text = body
            mock_get.return_value = mock_resp

            for scraper in self.scrapers:
                with self.subTest(scraper=scraper.name, challenge=body[:30]):
                    listings = scraper.fetch_listings(limit=2)
                    self.assertGreaterEqual(len(listings), 1, f"{scraper.name} failed on challenge body {body[:30]}")

    # 9. Scraper Parsing Crash Resilience
    @patch("requests.Session.get")
    def test_unhandled_parser_exception_triggers_fallback(self, mock_get) -> None:
        """Ensure that unexpected parsing exceptions in live extractors trigger fallback safely."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "<html><body>Some completely broken HTML that crashes parsers</body></html>"
        mock_get.return_value = mock_resp

        # Patch _scrape_live to simulate an unexpected crash
        for scraper in self.scrapers:
            with patch.object(scraper, "_scrape_live", side_effect=RuntimeError("Unexpected parsing failure")):
                with self.subTest(scraper=scraper.name):
                    listings = scraper.fetch_listings(limit=2)
                    self.assertGreaterEqual(len(listings), 1)

    # 10. Fallback Failure Safety (Both Live and Sample Loader Fail)
    @patch("requests.Session.get")
    @patch("src.scrapers.sample_loader.load_sample_listings", side_effect=Exception("Disk failure loading samples"))
    def test_sample_loader_failure_returns_empty_list_never_crashes(self, mock_load, mock_get) -> None:
        """Even if sample loading fails, fetch_listings must return empty list without terminating caller."""
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_get.return_value = mock_resp

        for scraper in self.scrapers:
            with self.subTest(scraper=scraper.name):
                listings = scraper.fetch_listings(limit=2)
                self.assertEqual(listings, [], "Should return [] when fallback also fails")


if __name__ == "__main__":
    unittest.main()
