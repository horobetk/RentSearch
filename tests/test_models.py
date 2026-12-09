"""
Unit Test Suite: Domain Models (src/models/listing.py)
Tests Pydantic validation, boundary conditions, composite identifiers,
content fingerprinting, and export row flattening.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from pydantic import ValidationError

from src.models.listing import (
    RenovationGrade,
    PetPolicy,
    CostBreakdown,
    GeoEnrichment,
    MultimodalAnalysis,
    RentalListing,
    EnrichedListing,
)


class TestDomainModels(unittest.TestCase):
    """Test suite for RentalListing, EnrichedListing, and associated domain models."""

    def setUp(self) -> None:
        self.valid_warsaw_data = {
            "id": "wa_101",
            "source": "otodom",
            "country": "Poland",
            "city": "Warsaw",
            "title": "Apartament Śródmieście",
            "url": "https://www.otodom.pl/pl/oferta/wa_101",
            "price_pln": 3500.0,
            "price_eur": None,
            "admin_fee": 600.0,
            "area_sqm": 48.5,
            "rooms": 2,
            "latitude": 52.2319,
            "longitude": 21.0067,
            "description": "Piękne mieszkanie w centrum",
            "photos": ["https://example.com/p1.jpg"],
        }

        self.valid_venezia_data = {
            "id": "ve_202",
            "source": "immobiliare",
            "country": "Italy",
            "city": "Venezia",
            "title": "Luminoso trilocale Mestre",
            "url": "https://www.immobiliare.it/annunci/ve_202",
            "price_pln": None,
            "price_eur": 850.0,
            "admin_fee": 100.0,
            "area_sqm": 65.0,
            "rooms": 3,
            "latitude": 45.4925,
            "longitude": 12.2422,
            "description": "Appartamento ristrutturato vicino stazione",
            "photos": ["https://example.com/p2.jpg"],
        }

    def test_valid_warsaw_listing(self) -> None:
        """Test instantiation and attributes of a valid Poland listing."""
        listing = RentalListing(**self.valid_warsaw_data)
        self.assertEqual(listing.id, "wa_101")
        self.assertEqual(listing.source, "otodom")
        self.assertEqual(listing.composite_id, "otodom:wa_101")
        self.assertEqual(listing.effective_price, 3500.0)
        self.assertEqual(listing.currency, "PLN")
        self.assertIsInstance(listing.content_fingerprint, str)
        self.assertEqual(len(listing.content_fingerprint), 64)

    def test_valid_venezia_listing(self) -> None:
        """Test instantiation and attributes of a valid Italy listing."""
        listing = RentalListing(**self.valid_venezia_data)
        self.assertEqual(listing.id, "ve_202")
        self.assertEqual(listing.source, "immobiliare")
        self.assertEqual(listing.composite_id, "immobiliare:ve_202")
        self.assertEqual(listing.effective_price, 850.0)
        self.assertEqual(listing.currency, "EUR")
        self.assertIsInstance(listing.content_fingerprint, str)
        self.assertEqual(len(listing.content_fingerprint), 64)

    def test_currency_conversion_fallback(self) -> None:
        """Test fallback conversion when opposite currency is supplied."""
        # Polish listing with EUR price converts to approximate PLN
        data_pl = dict(self.valid_warsaw_data)
        data_pl["price_pln"] = None
        data_pl["price_eur"] = 1000.0
        listing_pl = RentalListing(**data_pl)
        self.assertAlmostEqual(listing_pl.price_pln, 4300.0, places=1)

        # Italian listing with PLN price converts to approximate EUR
        data_it = dict(self.valid_venezia_data)
        data_it["price_eur"] = None
        data_it["price_pln"] = 4300.0
        listing_it = RentalListing(**data_it)
        self.assertAlmostEqual(listing_it.price_eur, 1000.0, places=1)

    def test_missing_pricing_raises_validation_error(self) -> None:
        """Test that a listing with no price raises a ValidationError."""
        data = dict(self.valid_warsaw_data)
        data["price_pln"] = None
        data["price_eur"] = None
        with self.assertRaises(ValidationError):
            RentalListing(**data)

    def test_empty_string_fields_raise_validation_error(self) -> None:
        """Test that empty or whitespace-only string fields raise ValidationError."""
        for field in ["id", "source", "country", "city", "title", "url"]:
            data = dict(self.valid_warsaw_data)
            data[field] = "   "
            with self.assertRaises(ValidationError, msg=f"Field {field} should fail"):
                RentalListing(**data)

    def test_invalid_coordinates_raise_validation_error(self) -> None:
        """Test out-of-range coordinates."""
        data_lat = dict(self.valid_warsaw_data)
        data_lat["latitude"] = 95.0
        with self.assertRaises(ValidationError):
            RentalListing(**data_lat)

        data_lon = dict(self.valid_warsaw_data)
        data_lon["longitude"] = -190.0
        with self.assertRaises(ValidationError):
            RentalListing(**data_lon)

    def test_invalid_area_and_rooms_raise_validation_error(self) -> None:
        """Test area <= 0 or rooms < 1 raise ValidationError."""
        data_area = dict(self.valid_warsaw_data)
        data_area["area_sqm"] = 0.0
        with self.assertRaises(ValidationError):
            RentalListing(**data_area)

        data_rooms = dict(self.valid_warsaw_data)
        data_rooms["rooms"] = 0
        with self.assertRaises(ValidationError):
            RentalListing(**data_rooms)

    def test_to_flat_dict(self) -> None:
        """Test flat dictionary serialization."""
        listing = RentalListing(**self.valid_warsaw_data)
        flat = listing.to_flat_dict()
        self.assertIsInstance(flat, dict)
        self.assertEqual(flat["id"], "wa_101")
        self.assertEqual(flat["effective_price"], 3500.0)
        self.assertEqual(flat["photos_count"], 1)

    def test_enriched_listing_to_export_row(self) -> None:
        """Test EnrichedListing to_export_row flattening."""
        listing = RentalListing(**self.valid_warsaw_data)

        geo = GeoEnrichment(
            city_center_distance_km=2.5,
            city_center_duration_min=8.0,
            secondary_center_distance_km=None,
            secondary_center_duration_min=None,
            nearest_supermarket_name="Biedronka",
            nearest_supermarket_distance_m=180.0,
            nearest_supermarket_walk_min=2.5,
            parks_count_within_1km=3,
            schools_count_within_1km=2,
            transit_distance_m=120.0,
            hazard_flags=["Wastewater Plant (<1000m)"],
            hazard_count=1,
        )

        cost = CostBreakdown(
            base_rent=3500.0,
            admin_fee=600.0,
            estimated_utilities=150.0,
            true_total_monthly_cost=4250.0,
            currency="PLN",
            deposit=4000.0,
        )

        ai = MultimodalAnalysis(
            base_rent=3500.0,
            admin_fee=600.0,
            estimated_utilities=150.0,
            true_total_monthly_cost=4250.0,
            renovation_grade=RenovationGrade.MODERN.value,
            pet_policy=PetPolicy.ALLOWED.value,
            lease_terms="12 months minimum",
            red_flags=["Najem okazjonalny required"],
            suitability_score=88,
            summary="Doskonała lokalizacja w centrum Warszawy.",
            cost_breakdown=cost,
        )

        enriched = EnrichedListing(
            **listing.model_dump(),
            geo=geo,
            ai=ai,
            processed_at=datetime.now(timezone.utc),
        )

        row = enriched.to_export_row()
        self.assertIsInstance(row, dict)
        self.assertEqual(row["id"], "wa_101")
        self.assertEqual(row["center_dist_km"], 2.5)
        self.assertEqual(row["supermarket_name"], "Biedronka")
        self.assertEqual(row["hazard_count"], 1)
        self.assertEqual(row["hazard_flags"], "Wastewater Plant (<1000m)")
        self.assertEqual(row["true_monthly_cost"], 4250.0)
        self.assertEqual(row["renovation_grade"], "Modern")
        self.assertEqual(row["pet_policy"], "Allowed")
        self.assertEqual(row["suitability_score"], 88)
        self.assertEqual(row["red_flags"], "Najem okazjonalny required")

    def test_enriched_listing_defaults_when_geo_ai_none(self) -> None:
        """Test export row fallback values when geo and ai are None."""
        listing = RentalListing(**self.valid_venezia_data)
        enriched = EnrichedListing(**listing.model_dump())
        row = enriched.to_export_row()
        self.assertIsNone(row["center_dist_km"])
        self.assertEqual(row["hazard_flags"], "Not Evaluated")
        self.assertEqual(row["hazard_count"], 0)
        self.assertIsNone(row["true_monthly_cost"])
        self.assertEqual(row["red_flags"], "Not Evaluated")

    def test_deal_and_property_type_defaults_and_normalization(self) -> None:
        """Test defaults, custom values, and case-insensitive normalization for deal and property types."""
        listing_default = RentalListing(**self.valid_warsaw_data)
        self.assertEqual(listing_default.deal_type, "rent")
        self.assertEqual(listing_default.property_type, "apartment")

        custom_data = dict(self.valid_warsaw_data, deal_type="  BUY  ", property_type="  HOUSE  ")
        listing_custom = RentalListing(**custom_data)
        self.assertEqual(listing_custom.deal_type, "buy")
        self.assertEqual(listing_custom.property_type, "house")

        invalid_data = dict(self.valid_warsaw_data, deal_type="unknown_deal", property_type="castle")
        listing_fallback = RentalListing(**invalid_data)
        self.assertEqual(listing_fallback.deal_type, "rent")
        self.assertEqual(listing_fallback.property_type, "apartment")

    def test_price_per_sqm_calculation(self) -> None:
        """Test effective price per square meter calculation and rounding."""
        # Warsaw: 3500.0 / 48.5 = 72.1649 -> 72.16
        warsaw = RentalListing(**self.valid_warsaw_data)
        self.assertEqual(warsaw.price_per_sqm, 72.16)

        # Venice: 850.0 / 65.0 = 13.0769 -> 13.08
        venezia = RentalListing(**self.valid_venezia_data)
        self.assertEqual(venezia.price_per_sqm, 13.08)

    def test_enriched_listing_inheritance(self) -> None:
        """Test EnrichedListing inherits deal_type, property_type, and price_per_sqm."""
        enriched = EnrichedListing(
            **self.valid_warsaw_data,
            deal_type="buy",
            property_type="house",
        )
        self.assertEqual(enriched.deal_type, "buy")
        self.assertEqual(enriched.property_type, "house")
        self.assertEqual(enriched.price_per_sqm, 72.16)

        export_row = enriched.to_export_row()
        self.assertEqual(len(export_row), 35)
        self.assertEqual(export_row["deal_type"], "buy")
        self.assertEqual(export_row["property_type"], "house")
        self.assertEqual(export_row["price_per_sqm"], 72.16)

    def test_from_db_row(self) -> None:
        """Test constructing RentalListing from sqlite dictionary or row."""
        db_row = {
            "id": "db_row_01",
            "source": "otodom",
            "country": "Poland",
            "city": "Warszawa",
            "title": "Apartment in city center",
            "url": "https://example.com/db_01",
            "price_pln": 3200.0,
            "area_sqm": 40.0,
            "rooms": 2,
            "latitude": 52.23,
            "longitude": 21.01,
            "description": "Lovely flat",
            "photos_json": '["https://example.com/p1.jpg", "https://example.com/p2.jpg"]',
            "deal_type": "rent",
            "property_type": "apartment",
        }
        listing = RentalListing.from_db_row(db_row)
        self.assertEqual(listing.id, "db_row_01")
        self.assertEqual(listing.effective_price, 3200.0)
        self.assertEqual(len(listing.photos), 2)
        self.assertEqual(listing.price_per_sqm, 80.0)


if __name__ == "__main__":
    unittest.main()
