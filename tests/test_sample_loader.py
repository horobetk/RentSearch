"""
Unit Test Suite: Offline Sample Loader (src/scrapers/sample_loader.py)
Tests dataset loading, city filtering, limit slicing, custom directories,
and error handling.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from src.models.listing import RentalListing
from src.scrapers.sample_loader import SampleListingLoader, load_sample_listings


class TestSampleLoader(unittest.TestCase):
    """Test suite for SampleListingLoader."""

    def setUp(self) -> None:
        self.loader = SampleListingLoader()

    def test_load_warsaw_listings(self) -> None:
        """Test loading verified Warsaw sample dataset."""
        listings = self.loader.load_warsaw()
        self.assertGreaterEqual(len(listings), 3)
        for listing in listings:
            self.assertIsInstance(listing, RentalListing)
            self.assertEqual(listing.country, "Poland")
            self.assertEqual(listing.currency, "PLN")
            self.assertGreater(listing.price_pln, 0)
            self.assertGreater(listing.area_sqm, 0)
            self.assertGreaterEqual(listing.rooms, 1)
            self.assertTrue(listing.description)
            self.assertTrue(listing.photos)

    def test_load_venezia_listings(self) -> None:
        """Test loading verified Venezia/Mestre sample dataset."""
        listings = self.loader.load_venezia()
        self.assertGreaterEqual(len(listings), 3)
        for listing in listings:
            self.assertIsInstance(listing, RentalListing)
            self.assertEqual(listing.country, "Italy")
            self.assertEqual(listing.currency, "EUR")
            self.assertGreater(listing.price_eur, 0)
            self.assertGreater(listing.area_sqm, 0)
            self.assertGreaterEqual(listing.rooms, 1)
            self.assertTrue(listing.description)
            self.assertTrue(listing.photos)

    def test_load_all_listings(self) -> None:
        """Test loading combined Warsaw and Venezia datasets."""
        all_listings = self.loader.load_all()
        warsaw_count = len(self.loader.load_warsaw())
        venezia_count = len(self.loader.load_venezia())
        self.assertEqual(len(all_listings), warsaw_count + venezia_count)

    def test_limit_parameter(self) -> None:
        """Test limit parameter slicing."""
        limited_warsaw = self.loader.load_warsaw(limit=2)
        self.assertEqual(len(limited_warsaw), 2)

        limited_all = self.loader.load_all(limit=1)
        self.assertEqual(len(limited_all), 1)

    def test_fetch_listings_city_aliases(self) -> None:
        """Test city alias normalization in fetch_listings and load_sample_listings."""
        # Warsaw aliases
        for alias in ["warsaw", "Warszawa", "pl", "POLAND"]:
            res = self.loader.fetch_listings(city=alias)
            self.assertGreaterEqual(len(res), 3)
            self.assertEqual(res[0].country, "Poland")

        # Venezia aliases
        for alias in ["venezia", "Venice", "mestre", "it", "ITALY"]:
            res = self.loader.fetch_listings(city=alias)
            self.assertGreaterEqual(len(res), 3)
            self.assertEqual(res[0].country, "Italy")

        # All aliases
        for alias in ["all", "", "both"]:
            res = self.loader.fetch_listings(city=alias)
            self.assertGreaterEqual(len(res), 6)

    def test_module_level_load_sample_listings(self) -> None:
        """Test load_sample_listings convenience function."""
        listings = load_sample_listings(city="Warsaw", limit=2)
        self.assertEqual(len(listings), 2)
        self.assertEqual(listings[0].country, "Poland")

    def test_missing_data_directory_raises_error(self) -> None:
        """Test that a non-existent directory raises FileNotFoundError."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            empty_path = Path(tmp_dir) / "non_existent_subdir"
            loader = SampleListingLoader(data_dir=empty_path)
            with self.assertRaises(FileNotFoundError):
                loader.load_warsaw()

    def test_corrupt_json_raises_error(self) -> None:
        """Test that malformed JSON syntax raises ValueError."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            corrupt_file = tmp_path / "sample_listings_warsaw.json"
            corrupt_file.write_text("{ unclosed json: ", encoding="utf-8")

            loader = SampleListingLoader(data_dir=tmp_path)
            with self.assertRaises(ValueError):
                loader.load_warsaw()

    def test_partial_invalid_items_skipped_gracefully(self) -> None:
        """Test that invalid items in the array are skipped while valid ones are loaded."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            test_file = tmp_path / "sample_listings_warsaw.json"

            items = [
                {
                    "id": "valid_01",
                    "source": "sample",
                    "country": "Poland",
                    "city": "Warsaw",
                    "title": "Dobre mieszkanie",
                    "url": "https://example.com/1",
                    "price_pln": 3000.0,
                    "area_sqm": 40.0,
                    "rooms": 2,
                    "latitude": 52.23,
                    "longitude": 21.01,
                    "description": "Opis",
                    "photos": [],
                },
                {
                    "id": "invalid_02_missing_price",
                    "source": "sample",
                    "country": "Poland",
                    "city": "Warsaw",
                    "title": "Brak ceny",
                    "url": "https://example.com/2",
                    "area_sqm": 40.0,
                    "rooms": 2,
                    "latitude": 52.23,
                    "longitude": 21.01,
                    "description": "Brak",
                    "photos": [],
                },
            ]
            test_file.write_text(json.dumps(items), encoding="utf-8")

            loader = SampleListingLoader(data_dir=tmp_path)
            loaded = loader.load_warsaw()
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].id, "valid_01")


if __name__ == "__main__":
    unittest.main()
